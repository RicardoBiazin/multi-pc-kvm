"""Transporte do Multi PC - KVM: frames com prefixo de tamanho, handshake e cifra.

Protocolo de linha
------------------
Cada frame e' `>I` (4 bytes, big-endian, tamanho do payload) seguido do payload.
Depois do handshake todo payload e' um token Fernet contendo JSON UTF-8.

Handshake
---------
1. servidor -> cliente: frame *em claro* com um nonce de 32 bytes.
2. cliente -> servidor: frame cifrado com JSON {"hmac": <hex>, ...}.
   Conseguir decifrar ja' prova conhecimento da chave; o HMAC sobre o nonce
   prova que a resposta e' fresca (impede replay de uma sessao gravada).
3. servidor -> cliente: frame cifrado {"ok": true}.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import socket
import struct
import threading
import time

from cryptography.fernet import Fernet, InvalidToken

PORTA_PADRAO = 24810
TEMPO_PARA_ABRIR = 2.0  # s: teto para abrir a conexao TCP (o outro PC fora do ar nao pode segurar a tentativa)
TAMANHO_MAXIMO = 32 * 1024 * 1024  # teto de sanidade por frame
_CABECALHO = struct.Struct(">I")
# Teto de ENVIO (ms). Um par travado enche o buffer TCP e faria o `sendall`
# pendurar para sempre — prendendo a thread de envio/ping do servidor, o que
# faria os pings pararem para TODO MUNDO e o watchdog derrubar ate' clientes
# saudaveis. Com este teto, o envio a um par travado levanta em vez de travar; o
# recv continua bloqueante de proposito (a thread dele so' vive esperando).
TIMEOUT_ENVIO_MS = 2000
# O teto acima vale por chamada: um frame grande (bloco de arquivo, ~2,7 MB) num
# Wi-Fi lento estouraria os 2 s mesmo ANDANDO. Em pedacos, estourar quer dizer que
# nada passou em 2 s.
PEDACO_DE_ENVIO = 64 * 1024
# Teto do handshake INTEIRO. Quem aceita o TCP e nao fala (processo travado, outra
# coisa ouvindo na porta) prendia o cliente para sempre: o vigia da conexao so' existe
# depois do handshake, e desde o agente continuo (v2.10.0) nada mais o reinicia.
PRAZO_DO_HANDSHAKE = 5.0
# Antes de provar a chave, ninguem precisa de um frame maior que isto.
TETO_NO_HANDSHAKE = 64 * 1024


class ErroProtocolo(Exception):
    """Falha de handshake, de cifra ou frame malformado."""


def chave_fernet(segredo: str) -> Fernet:
    """Deriva a chave Fernet do segredo compartilhado do config.json."""
    digest = hashlib.sha256(segredo.encode("utf-8")).digest()
    return Fernet(base64.urlsafe_b64encode(digest))


class Conexao:
    """Socket TCP com frames JSON cifrados. Seguro para um leitor + N escritores."""

    def __init__(self, sock: socket.socket, fernet: Fernet):
        self.sock = sock
        self.fernet = fernet
        self._lock_envio = threading.Lock()
        self._fechada = False
        self.motivo_do_fecho = ""
        self._limite: float | None = None  # so' durante o handshake
        self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        # Só o ENVIO ganha teto (ver TIMEOUT_ENVIO_MS). No Windows o SO_SNDTIMEO
        # e' um DWORD em milissegundos; best-effort para nao quebrar em outros SO.
        try:
            self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDTIMEO, TIMEOUT_ENVIO_MS)
        except OSError:
            pass

    # -- prazo do handshake --------------------------------------------------

    def _comecar_handshake(self) -> None:
        self._limite = time.monotonic() + PRAZO_DO_HANDSHAKE

    def _terminar_handshake(self) -> None:
        """Daqui em diante o recv volta a esperar o quanto for preciso."""
        self._limite = None
        self.sock.settimeout(None)

    # -- frames crus ---------------------------------------------------------

    def _enviar_bruto(self, payload: bytes) -> None:
        quadro = memoryview(_CABECALHO.pack(len(payload)) + payload)
        with self._lock_envio:
            try:
                for i in range(0, len(quadro), PEDACO_DE_ENVIO):
                    self.sock.sendall(quadro[i:i + PEDACO_DE_ENVIO])
            except OSError as exc:
                # O frame pode ter ido pela METADE: o outro lado leria o proximo a
                # partir do meio deste. A conexao nao serve mais, e quem chamou
                # (`difundir`, por exemplo) pode ignorar a excecao.
                self.fechar(f"o envio falhou ({exc})")
                raise

    def _receber_exato(self, n: int) -> bytes:
        partes = []
        faltam = n
        while faltam:
            if self._limite is not None:
                resta = self._limite - time.monotonic()
                if resta <= 0:
                    raise TimeoutError("prazo do handshake esgotado")
                self.sock.settimeout(resta)
            pedaco = self.sock.recv(faltam)
            if not pedaco:
                raise ConnectionError("conexao encerrada pelo outro lado")
            partes.append(pedaco)
            faltam -= len(pedaco)
        return b"".join(partes)

    def _receber_bruto(self) -> bytes:
        (tamanho,) = _CABECALHO.unpack(self._receber_exato(4))
        teto = TAMANHO_MAXIMO if self._limite is None else TETO_NO_HANDSHAKE
        if tamanho > teto:
            raise ErroProtocolo(f"frame de {tamanho} bytes excede o teto")
        return self._receber_exato(tamanho)

    # -- frames cifrados ----------------------------------------------------

    def enviar(self, msg: dict) -> None:
        dados = json.dumps(msg, separators=(",", ":")).encode("utf-8")
        self._enviar_bruto(self.fernet.encrypt(dados))

    def receber(self) -> dict:
        bruto = self._receber_bruto()
        try:
            dados = self.fernet.decrypt(bruto)
        except InvalidToken as exc:
            raise ErroProtocolo("frame com chave invalida ou corrompido") from exc
        return json.loads(dados)

    def fechar(self, motivo: str = "") -> None:
        """Fecha a conexao. `motivo` fica registrado para quem for relatar.

        Fechar o socket e' tambem como se ACORDA um `receber` pendurado -- e o
        despertar chega na outra thread como WinError 10038 ("operacao num item
        que nao e' um socket"). Sem saber que o fecho foi nosso, quem relata
        registra esse 10038 como se fosse uma falha inexplicada de rede. Ja'
        custou diagnostico duas vezes neste projeto.
        """
        if self._fechada:
            return
        self.motivo_do_fecho = motivo
        self._fechada = True
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        self.sock.close()


# -- handshake --------------------------------------------------------------


def _assinar(segredo: str, nonce: bytes) -> str:
    return hmac.new(segredo.encode("utf-8"), nonce, hashlib.sha256).hexdigest()


def aceitar(sock: socket.socket, segredo: str, info: dict) -> tuple[Conexao, dict]:
    """Lado servidor do handshake. Devolve (conexao, hello do cliente)."""
    conn = Conexao(sock, chave_fernet(segredo))
    conn._comecar_handshake()
    nonce = secrets.token_bytes(32)
    conn._enviar_bruto(nonce)

    try:
        resposta = conn.receber()
    except ErroProtocolo:
        conn.fechar()
        raise ErroProtocolo(
            "a CHAVE deste PC e' diferente da do outro -- compare as duas e "
            "use a mesma nos dois") from None
    except TimeoutError:
        conn.fechar()
        raise ErroProtocolo(
            f"quem conectou nao se apresentou em {PRAZO_DO_HANDSHAKE:.0f} s"
        ) from None
    except (ConnectionError, OSError) as exc:
        conn.fechar()
        raise ErroProtocolo(
            f"o outro PC fechou a conexao durante o handshake ({exc}). Pode ser "
            f"chave diferente do lado de la', ou versao diferente do programa"
        ) from None

    if not hmac.compare_digest(resposta.get("hmac", ""), _assinar(segredo, nonce)):
        conn.fechar()
        raise ErroProtocolo("a CHAVE deste PC e' diferente da do outro -- "
                            "compare as duas e use a mesma nos dois")

    conn.enviar({"ok": True, **info})
    conn._terminar_handshake()
    return conn, resposta


def conectar(ip: str, porta: int, segredo: str, info: dict) -> tuple[Conexao, dict]:
    """Lado cliente do handshake. Devolve (conexao, hello do servidor)."""
    # Na LAN a conexao abre em milissegundos. Com o outro PC fora do ar (ou o IP do
    # layout velho) o SYN fica sem resposta e a tentativa durava 10 s: a "espera de
    # 0,5 s" entre tentativas nunca valia. 2 s ainda sobra para uma rede lenta.
    sock = socket.create_connection((ip, porta), timeout=TEMPO_PARA_ABRIR)
    conn = Conexao(sock, chave_fernet(segredo))
    conn._comecar_handshake()
    try:
        return conn, _apresentar(conn, segredo, info)
    except TimeoutError:
        conn.fechar()
        # OSError de proposito: o cliente trata como "este endereco nao respondeu" e
        # procura o servidor pelo anuncio na rede.
        raise TimeoutError(
            f"o outro PC aceitou a conexao mas nao respondeu em "
            f"{PRAZO_DO_HANDSHAKE:.0f} s") from None
    except Exception:
        conn.fechar()
        raise


def _apresentar(conn: Conexao, segredo: str, info: dict) -> dict:
    """O miolo do handshake do cliente. Devolve o hello do servidor."""
    nonce = conn._receber_bruto()
    if len(nonce) != 32:
        raise ErroProtocolo("nonce do servidor com tamanho inesperado")

    conn.enviar({"hmac": _assinar(segredo, nonce), **info})
    try:
        ola = conn.receber()
    except TimeoutError:
        raise  # silencio nao e' recusa: a chave nao tem culpa
    except (ErroProtocolo, ConnectionError, OSError):
        # O servidor fecha sem responder justamente quando a chave nao confere.
        raise ErroProtocolo(
            "o servidor recusou a conexao: a CHAVE deste PC provavelmente e' "
            "diferente da dele -- compare as duas e use a mesma nos dois"
        ) from None
    if not ola.get("ok"):
        raise ErroProtocolo("servidor recusou o handshake")
    conn._terminar_handshake()
    return ola
