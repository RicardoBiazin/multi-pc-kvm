"""Testa o agente em Rust (rust/kvm-agente.exe) contra o protocolo e a geometria
DO PROGRAMA EM PYTHON -- e' o Python que serve de gabarito.

    .venv\\Scripts\\python.exe teste_agente_rust.py [--exe caminho\\kvm-agente.exe]

O agente roda em `--simular`: nao injeta nada, so' escreve no log o que
injetaria. Nada aqui mexe no mouse nem no teclado, nem usa a porta 24810, nem
toca no KVM que esteja no ar nesta maquina: o "servidor" e' um soquete local
numa porta livre, falando pelo `protocolo.aceitar` REAL do Python.

Cobre:
  * handshake e hello (papel, nome, tela, monitores);
  * chave errada recusada com a mensagem certa;
  * ping/pong, config, opcoes, entrar/soltar, btn/whl/key, bloquear;
  * teste DIFERENCIAL: milhares de movimentos aleatorios dao exatamente o mesmo
    cursor e a mesma saida de borda no `alvo.Alvo` do Python e no agente (com e
    sem "buracos" entre monitores);
  * regras da troca (troca desligada, canto) e a espera pelo servidor;
  * area de transferencia (texto e imagem) nos dois sentidos, com o DIB igual ao do Pillow;
  * arquivos pela area de transferencia (remetente e Recepcao do Python como gabarito);
  * troca de desktop: a tela bloqueia -> codigo de saida 20 + bilhete (o contrato com o supervisor);
  * descoberta: servidor que mudou de IP e' achado pelo anuncio UDP (e anuncio falso nao vale);
  * MACs do hello iguais aos do `redes.py`;
  * queda e reconexao; servidor mudo (watchdog de 10 s); recusa do servidor.
"""

from __future__ import annotations

import argparse
import json
import os
import pathlib
import random
import re
import socket
import subprocess
import sys
import tempfile
import time

import base64
import hashlib
import io

import alvo as alv
import arquivos
import clipboard_win
import descoberta
import protocolo
import redes

RAIZ = pathlib.Path(__file__).resolve().parent
EXE_PADRAO = RAIZ / "rust" / "target" / "debug" / "kvm-agente.exe"
CHAVE = "chave-de-teste-do-agente-rust"

falhas: list[str] = []


def checar(nome: str, condicao: bool, detalhe: str = "") -> None:
    print(f"  {'ok  ' if condicao else 'FALHOU'} {nome}" + (f"  [{detalhe}]" if detalhe and not condicao else ""))
    if not condicao:
        falhas.append(nome)


# -- infraestrutura ----------------------------------------------------------


class Agente:
    """O processo do agente + o servidor de mentira que ele enxerga."""

    def __init__(self, exe: pathlib.Path, chave: str = CHAVE, chave_do_servidor: str | None = None,
                 telas: str | None = None, opcoes: dict | None = None, ip_do_servidor: str = "127.0.0.1",
                 extra: list[str] | None = None):
        self.exe = exe
        self.chave_do_servidor = chave if chave_do_servidor is None else chave_do_servidor
        self.pasta = pathlib.Path(tempfile.mkdtemp(prefix="agente-rust-"))
        self.ouvinte = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.ouvinte.bind(("127.0.0.1", 0))
        self.ouvinte.listen(4)
        self.porta = self.ouvinte.getsockname()[1]
        cfg = {"este_pc": "esq", "porta": self.porta, "chave": chave,
               "pcs": [{"nome": "dir", "ip": ip_do_servidor, "coluna": 2, "linha": 1, "servidor": True},
                       {"nome": "esq", "ip": "127.0.0.2", "coluna": 1, "linha": 1}]}
        if opcoes:
            cfg["opcoes"] = opcoes
        self.config = self.pasta / "config.json"
        self.config.write_text(json.dumps(cfg), encoding="utf-8")
        self.log = self.pasta / "agente.log"
        # Porta do farol propria: nunca a 24811 do KVM que esteja no ar nesta maquina.
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as u:
            u.bind(("127.0.0.1", 0))
            self.porta_farol = u.getsockname()[1]
        # Area de transferencia de mentira: nunca o clipboard de quem usa a maquina.
        self.prancheta = self.pasta / "prancheta"
        self.prancheta.mkdir()
        comando = [str(exe), "--simular", "--config", str(self.config), "--log", str(self.log),
                   "--porta-farol", str(self.porta_farol), "--prancheta-simulada", str(self.prancheta),
                   "--pasta-recebidos", str(self.pasta / "recebidos")]
        if telas:
            comando += ["--telas", telas]
        comando += extra or []
        self.proc = subprocess.Popen(comando, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                     creationflags=0x08000000)  # CREATE_NO_WINDOW
        self.conn: protocolo.Conexao | None = None
        self.ola: dict = {}
        self._lido = 0

    def aceitar(self, prazo: float = 8.0) -> bool:
        """Espera o agente conectar e faz o handshake do lado do servidor."""
        self.ouvinte.settimeout(prazo)
        try:
            sock, _ = self.ouvinte.accept()
        except socket.timeout:
            return False
        try:
            self.conn, self.ola = protocolo.aceitar(
                sock, self.chave_do_servidor, {"papel": "servidor", "nome": "dir"})
        except Exception as exc:  # chave errada, por exemplo
            self.erro_do_handshake = str(exc)
            return False
        self.conn.sock.settimeout(0.05)
        return True

    def enviar(self, msg: dict) -> None:
        assert self.conn is not None
        self.conn.enviar(msg)

    def receber(self, prazo: float = 1.0) -> dict | None:
        """Uma mensagem do agente, ou None se nada chegar no prazo."""
        assert self.conn is not None
        fim = time.monotonic() + prazo
        while time.monotonic() < fim:
            try:
                self.conn.sock.settimeout(0.05)
                return self.conn.receber()
            except socket.timeout:
                continue
            except (ConnectionError, OSError, protocolo.ErroProtocolo):
                return None
        return None

    def texto_do_log(self) -> str:
        try:
            return self.log.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return ""

    def linhas_novas(self) -> list[str]:
        linhas = self.texto_do_log().splitlines()
        novas, self._lido = linhas[self._lido:], len(linhas)
        return novas

    def esperar_log(self, padrao: str, prazo: float = 5.0) -> str | None:
        fim = time.monotonic() + prazo
        while time.monotonic() < fim:
            achou = re.search(padrao, self.texto_do_log())
            if achou:
                return achou.group(0)
            time.sleep(0.05)
        return None

    def encerrar(self) -> None:
        for x in (self.conn,):
            if x is not None:
                x.fechar()
        self.ouvinte.close()
        if self.proc.poll() is None:
            self.proc.terminate()  # por PID: nunca por nome
            try:
                self.proc.wait(5)
            except subprocess.TimeoutExpired:
                self.proc.kill()


def simulados(linhas: list[str]) -> list[str]:
    return [l.split(" simulado ", 1)[1].strip() for l in linhas if " simulado " in l]


# -- cenarios ----------------------------------------------------------------


def teste_handshake_e_hello(exe) -> None:
    print("handshake e hello")
    a = Agente(exe, telas="0,0,1920,1080;1920,0,1280,720")
    try:
        checar("o agente conecta e o handshake do protocolo.py aceita", a.aceitar())
        o = a.ola
        checar("hello: papel e nome", o.get("papel") == "cliente" and o.get("nome") == "esq", str(o))
        checar("hello: tela e' o desktop virtual", o.get("tela") == [3200, 1080], str(o.get("tela")))
        checar("hello: monitores como no Python", o.get("monitores") == [[0, 0, 1920, 1080], [1920, 0, 1280, 720]],
               str(o.get("monitores")))
        checar("hello: tem host", "host" in o, str(o))
        checar("hello: MACs iguais aos que o redes.py do Python acha",
               sorted(o.get("macs") or []) == sorted(redes.macs_das_placas()),
               f"rust={o.get('macs')} python={redes.macs_das_placas()}")
        a.enviar({"t": "ping", "ts": 123.456})
        r = a.receber(2)
        checar("ping vira pong com o mesmo ts", r == {"t": "pong", "ts": 123.456}, str(r))
    finally:
        a.encerrar()


def teste_chave_errada(exe) -> None:
    print("chave errada")
    a = Agente(exe, chave_do_servidor="outra-chave")
    try:
        checar("o handshake do servidor recusa", not a.aceitar())
        checar("o servidor diz que a CHAVE difere", "CHAVE" in getattr(a, "erro_do_handshake", ""))
        checar("o agente diz que a CHAVE difere", a.esperar_log(r"CHAVE", 6) is not None, a.texto_do_log()[-300:])
        checar("o agente continua vivo, tentando de novo", a.proc.poll() is None)
    finally:
        a.encerrar()


def teste_config_e_eventos(exe) -> None:
    print("config, entrar/soltar e eventos")
    a = Agente(exe, telas="0,0,1920,1080")
    try:
        assert a.aceitar()
        layout = [{"nome": "dir", "ip": "127.0.0.1", "coluna": 2, "linha": 1, "servidor": True},
                  {"nome": "PC-ESQ", "ip": "127.0.0.2", "coluna": 1, "linha": 1, "servidor": False}]
        a.enviar({"t": "config", "seu_nome": "PC-ESQ", "servidor": "dir", "layout": layout,
                  "opcoes": {"troca_ligada": True}})
        checar("config: o agente adota o layout do servidor", a.esperar_log(r"layout adotado .* aqui eu sou 'PC-ESQ'") is not None)
        a.linhas_novas()

        a.enviar({"t": "mv", "dx": 5, "dy": 5})
        time.sleep(0.3)
        checar("mv antes de 'entrar' e' evento atrasado: ignorado", simulados(a.linhas_novas()) == [])

        a.enviar({"t": "entrar", "de": "esquerda", "rel": 0.5})
        a.esperar_log(r"controle recebido")
        sim = simulados(a.linhas_novas())
        # Python: ponto_de_entrada('esquerda', .5) = (4, 539.5) -> round half even
        checar("entrar: cursor aparece onde o Python poria", sim == [f"mover {round(4.0)} {round(539.5)} abs {round(4*65535/1919)} {round(539.5*65535/1079)}"], str(sim))

        a.enviar({"t": "btn", "b": "esq", "down": True})
        a.enviar({"t": "btn", "b": "esq", "down": False})
        a.enviar({"t": "btn", "b": "x2", "down": True})
        a.enviar({"t": "btn", "b": "bobagem", "down": True})
        a.enviar({"t": "whl", "d": -120, "h": False})
        a.enviar({"t": "whl", "d": 120, "h": True})
        a.enviar({"t": "key", "vk": 0x41, "sc": 0x1E, "ext": False, "down": True})
        a.enviar({"t": "key", "vk": 0xA1, "sc": 0x36, "ext": True, "down": True})   # Shift direito
        a.enviar({"t": "key", "vk": 0xA3, "sc": 0x1D, "ext": True, "down": False})  # Ctrl direito
        a.enviar({"t": "key", "vk": 0x61, "sc": 0x4F, "ext": False, "down": True})  # numpad 1
        time.sleep(0.4)
        sim = simulados(a.linhas_novas())
        esperado = [
            "botao esq baixo", "botao esq alto", "botao x2 baixo",
            "roda -120 v", "roda 120 h",
            "tecla vk=65 sc=30 flags=0x8 usa_vk=false baixo",
            "tecla vk=161 sc=54 flags=0x8 usa_vk=false baixo",   # sem prefixo estendido
            "tecla vk=163 sc=29 flags=0x9 usa_vk=false alto",    # Ctrl direito mantem E0
            "tecla vk=97 sc=79 flags=0x0 usa_vk=true baixo",     # numpad por virtual-key
        ]
        checar("btn/whl/key viram as mesmas chamadas do Injetor do Python", sim == esperado, f"{sim}")

        a.enviar({"t": "soltar"})
        checar("soltar devolve o controle", a.esperar_log(r"controle devolvido") is not None)

        a.enviar({"t": "bloquear"})
        checar("bloquear chama o bloqueio da estacao", a.esperar_log(r"simulado\s+bloquear_estacao") is not None)

        a.enviar({"t": "clip", "x": 1})
        a.enviar({"t": "audio_envia", "destinos": []})
        a.enviar({"t": "ping", "ts": 1.0})
        checar("clip malformado e audio sao ignorados sem derrubar a conexao", a.receber(2) == {"t": "pong", "ts": 1.0})

        # energia: em --simular o agente SO' registra a linha de comando; nada e' desligado
        a.enviar({"t": "energia", "acao": "desligar"})
        a.enviar({"t": "energia", "acao": "hibernar"})
        a.enviar({"t": "energia", "acao": "cancelar"})
        a.enviar({"t": "energia", "acao": "formatar"})
        a.enviar({"t": "energia"})
        a.enviar({"t": "ping", "ts": 2.0})
        checar("energia desconhecida nao derruba a conexao", a.receber(2) == {"t": "pong", "ts": 2.0})
        a.esperar_log(r"simulado\s+energia shutdown.exe /a", 3)
        t = a.texto_do_log()
        checar("desligar: o servidor pediu e o comando e' o do Python (so' no log)",
               "o servidor pediu: desligando este PC" in t
               and "energia shutdown.exe /s /t 20 /c Multi PC - KVM: desligando todos os PCs em 20 s. Para cancelar: shutdown /a" in t, t[-500:])
        checar("hibernar e cancelar: comandos do Python",
               "energia shutdown.exe /h" in t and "energia shutdown.exe /a" in t and "cancelando o desligamento de este PC" in t)
        checar("acao desconhecida: nenhum comando extra", len(re.findall(r"simulado\s+energia", t)) == 3, t[-400:])
    finally:
        a.encerrar()


def teste_regras_e_espera(exe) -> None:
    print("regras da troca e espera pelo servidor")
    a = Agente(exe, telas="0,0,1920,1080")
    try:
        assert a.aceitar()
        a.enviar({"t": "entrar", "de": "esquerda", "rel": 0.5})
        a.esperar_log(r"controle recebido")
        a.enviar({"t": "mv", "dx": 0, "dy": -5000})
        r = a.receber(2)
        checar("sair pela aresta de cima: agente avisa o servidor", r is not None and r.get("t") == "sair" and r.get("dir") == "cima", str(r))
        checar("o 'rel' do sair e' o do Python", r is not None and abs(r["rel"] - 4 / 1919) < 1e-9, str(r))
        a.linhas_novas()
        a.enviar({"t": "mv", "dx": 10, "dy": 10})
        time.sleep(0.3)
        checar("aguardando a decisao do servidor: movimento nao e' injetado", simulados(a.linhas_novas()) == [])
        a.enviar({"t": "entrar", "de": "baixo", "rel": 0.25})
        a.esperar_log(r"mover .* abs", 2)
        a.linhas_novas()
        a.enviar({"t": "mv", "dx": 1, "dy": 0})
        time.sleep(0.3)
        checar("'entrar' encerra a espera e o movimento volta", len(simulados(a.linhas_novas())) == 1)

        # troca desligada: encosta e nao pergunta nada ao servidor
        a.enviar({"t": "opcoes", "opcoes": {"troca_ligada": False}})
        a.enviar({"t": "entrar", "de": "esquerda", "rel": 0.5})
        a.enviar({"t": "mv", "dx": 0, "dy": -5000})
        checar("troca desligada: nenhum 'sair' vai ao servidor", a.receber(0.8) is None)
        a.linhas_novas()
        a.enviar({"t": "mv", "dx": 0, "dy": 3})
        time.sleep(0.3)
        checar("troca desligada: o cursor segue encostado e injetando", len(simulados(a.linhas_novas())) == 1)

        # canto bloqueado
        a.enviar({"t": "opcoes", "opcoes": {"troca_ligada": True, "bloquear_cantos": True}})
        a.enviar({"t": "entrar", "de": "esquerda", "rel": 0.0})
        a.enviar({"t": "mv", "dx": 0, "dy": -5000})
        checar("canto bloqueado: nao pede para sair", a.receber(0.8) is None)
        # (entra pelo centro: saindo por cima a partir de x=4 o 'rel' tambem seria canto)
        a.enviar({"t": "entrar", "de": "centro", "rel": 0.5})
        a.enviar({"t": "mv", "dx": 0, "dy": -5000})
        r = a.receber(2)
        checar("fora do canto volta a pedir", r is not None and r.get("t") == "sair", str(r))
    finally:
        a.encerrar()


def teste_diferencial(exe, rodadas: int, semente: int) -> None:
    """Mesmas entradas no `Alvo` do Python e no agente: tem de dar o mesmo."""
    for nome, telas in (("um monitor", [(0, 0, 2560, 1080)]),
                        ("dois monitores com buraco", [(0, 0, 1920, 1080), (1920, 0, 1280, 720)]),
                        ("monitor a esquerda do principal", [(0, 0, 1920, 1080), (-1280, 100, 1280, 720)])):
        print(f"diferencial: {nome} ({rodadas} rodadas, semente {semente})")
        arg = ";".join(",".join(map(str, t)) for t in telas)
        a = Agente(exe, telas=arg)
        rng = random.Random(semente)
        try:
            assert a.aceitar()
            x0 = min(t[0] for t in telas)
            y0 = min(t[1] for t in telas)
            l = max(t[0] + t[2] for t in telas) - x0
            h = max(t[1] + t[3] for t in telas) - y0
            diverg: list[str] = []
            saidas = movimentos = 0
            for i in range(rodadas):
                py = alv.Alvo(x0, y0, l, h, list(telas))
                de = rng.choice(["esquerda", "direita", "cima", "baixo", "centro"])
                rel = rng.random()
                a.linhas_novas()
                a.enviar({"t": "entrar", "de": de, "rel": rel})
                px, pyy = py.entrar(de, rel)
                if not espera_mover(a, px, pyy, diverg, f"r{i} entrar({de},{rel:.3f})"):
                    break
                for k in range(rng.randint(1, 8)):
                    escala = rng.choice([3, 30, 300, 3000])
                    dx, dy = rng.gauss(0, escala), rng.gauss(0, escala)
                    dx, dy = float(round(dx, 2)), float(round(dy, 2))
                    a.enviar({"t": "mv", "dx": dx, "dy": dy})
                    py.mover(dx, dy)
                    saida = py.saida()
                    if saida is not None:
                        saidas += 1
                        r = a.receber(2)
                        if r is None or r.get("t") != "sair" or r.get("dir") != saida[0] \
                                or abs(r.get("rel", -9) - saida[1]) > 1e-9:
                            diverg.append(f"r{i} k{k} sair esperado {saida}, veio {r}")
                        a.enviar({"t": "soltar"})
                        a.esperar_log(r"controle devolvido", 2)
                        break
                    movimentos += 1
                    ponto = py.ponto()
                    if not espera_mover(a, ponto[0], ponto[1], diverg, f"r{i} k{k} mv({dx},{dy})"):
                        break
                if len(diverg) > 5:
                    break
                a.enviar({"t": "soltar"})
            checar(f"{nome}: agente == Python em {rodadas} rodadas ({movimentos} movimentos, {saidas} saidas)",
                   not diverg, "; ".join(diverg[:3]))
        finally:
            a.encerrar()


def espera_mover(a: Agente, x: float, y: float, diverg: list, rotulo: str) -> bool:
    """Espera a linha `mover X Y` do agente e compara com o Python (round)."""
    esperado = f"mover {round(x)} {round(y)} "
    fim = time.monotonic() + 3
    while time.monotonic() < fim:
        for linha in simulados(a.linhas_novas()):
            if linha.startswith("mover "):
                if not linha.startswith(esperado):
                    diverg.append(f"{rotulo}: esperado '{esperado.strip()}', agente '{linha}'")
                return True
        time.sleep(0.01)
    diverg.append(f"{rotulo}: o agente nao injetou nada")
    return False


def anuncio(nome: str, papel: str, chave: str, id_: str = "teste") -> bytes:
    return json.dumps({"app": descoberta.MARCA, "id": id_, "nome": nome, "papel": papel,
                       "chave": descoberta.impressao_da_chave(chave), "porta": 0,
                       "ip": "9.9.9.9", "ips": [], "versao": "teste"}).encode("utf-8")


def teste_descoberta(exe) -> None:
    print("descoberta do servidor pelo farol")
    # O layout manda para 127.0.0.9, onde ninguem escuta (recusa na hora). O servidor
    # de mentira esta' em 127.0.0.1 e se anuncia por UDP como o Farol do Python faria.
    a = Agente(exe, ip_do_servidor="127.0.0.9")
    try:
        checar("sem anuncio nenhum: nao conecta", not a.aceitar(4))
        env = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        env.bind(("127.0.0.1", 0))
        alvo_udp = ("127.0.0.1", a.porta_farol)

        # anuncios que NAO devem valer: chave outra, papel cliente, marca errada, lixo
        env.sendto(anuncio("dir", "servidor", "outra-chave", "a"), alvo_udp)
        env.sendto(anuncio("dir", "cliente", CHAVE, "b"), alvo_udp)
        env.sendto(b'{"app": "outra", "id": "c", "nome": "dir", "papel": "servidor"}', alvo_udp)
        env.sendto(b"lixo", alvo_udp)
        checar("anuncio de outra chave, de cliente, de outro app e lixo nao valem", not a.aceitar(4))

        env.sendto(anuncio("dir", "servidor", CHAVE, "d"), alvo_udp)
        checar("anuncio valido: o agente conecta no IP de onde veio o pacote", a.aceitar(8), a.texto_do_log()[-400:])
        checar("o log conta que usou o IP anunciado", "esta' se anunciando em 127.0.0.1" in a.texto_do_log())
        env.close()
    finally:
        a.encerrar()


def png_de(pixels: list[tuple[int, int, int]], largura: int, altura: int) -> bytes:
    from PIL import Image
    im = Image.new("RGB", (largura, altura))
    im.putdata(pixels)
    b = io.BytesIO()
    im.save(b, "PNG")
    return b.getvalue()


def escritas(a: Agente) -> list[str]:
    try:
        return (a.prancheta / "escritas.log").read_text(encoding="utf-8").splitlines()
    except OSError:
        return []


def esperar_escritas(a: Agente, n: int, prazo: float = 4.0) -> list[str]:
    fim = time.monotonic() + prazo
    while time.monotonic() < fim:
        e = escritas(a)
        if len(e) >= n:
            return e
        time.sleep(0.05)
    return escritas(a)


def receber_clip(a: Agente, prazo: float = 4.0) -> dict | None:
    """Proxima mensagem `clip` do agente (ignora pong e afins)."""
    fim = time.monotonic() + prazo
    while time.monotonic() < fim:
        m = a.receber(0.3)
        if m and m.get("t") == "clip":
            return m
    return None


def teste_area_de_transferencia(exe) -> None:
    print("area de transferencia (texto e imagem)")
    a = Agente(exe)
    try:
        assert a.aceitar()
        a.esperar_log(r"sincronizador da area de transferencia no ar")
        time.sleep(0.5)

        # rede -> PC: texto, com acento e emoji
        texto = "olá, mundo — ação 👍\nsegunda linha"
        a.enviar({"t": "clip", "fmt": "texto", "dados": texto})
        e = esperar_escritas(a, 1)
        esperado = f"texto {len(texto.encode('utf-8'))} {hashlib.sha256(texto.encode('utf-8')).hexdigest()}"
        checar("texto da rede e' gravado na area local, byte a byte", e[:1] == [esperado], str(e))
        checar("o que chegou da rede nao volta como eco", receber_clip(a, 1.5) is None)

        # rede -> PC: imagem. O DIB tem de ser IDENTICO ao que o Pillow/clipboard_win.py faz.
        pixels = [(i * 7 % 256, i * 13 % 256, i * 29 % 256) for i in range(5 * 3)]
        png = png_de(pixels, 5, 3)  # 5 de largura: a linha precisa de enchimento
        a.enviar({"t": "clip", "fmt": "imagem", "dados": base64.b64encode(png).decode()})
        e = esperar_escritas(a, 2)
        dib = clipboard_win._png_para_dib(png)
        esperado = f"dib {len(dib)} {hashlib.sha256(dib).hexdigest()}"
        checar("imagem da rede vira o MESMO DIB do clipboard_win.py", e[1:2] == [esperado], f"{e[1:2]} != {esperado}")

        # PC -> rede: uma copia local de texto sai pela rede
        (a.prancheta / "copiar.json").write_text(json.dumps({"fmt": "texto", "dados": "copiado no PC da esquerda"}), encoding="utf-8")
        m = receber_clip(a)
        checar("copia local de texto sai como `clip`", m == {"t": "clip", "fmt": "texto", "dados": "copiado no PC da esquerda"}, str(m))

        # PC -> rede: imagem. DIB feito pelo Python, PNG decodificado pelo Pillow aqui.
        from PIL import Image
        origem = png_de([(255, 0, 0), (0, 255, 0), (0, 0, 255), (10, 20, 30), (200, 100, 50), (1, 2, 3)], 3, 2)
        (a.prancheta / "x.dib").write_bytes(clipboard_win._png_para_dib(origem))
        (a.prancheta / "copiar.json").write_text(json.dumps({"fmt": "imagem", "arquivo": "x.dib"}), encoding="utf-8")
        m = receber_clip(a)
        ok = False
        if m and m.get("fmt") == "imagem":
            volta = Image.open(io.BytesIO(base64.b64decode(m["dados"]))).convert("RGB")
            ok = list(volta.getdata()) == list(Image.open(io.BytesIO(origem)).convert("RGB").getdata()) and volta.size == (3, 2)
        checar("copia local de imagem sai como PNG com os mesmos pixels", ok, str(m)[:120])

        # compartilhar desligado: nada entra, nada sai
        a.enviar({"t": "opcoes", "opcoes": {"compartilhar_clipboard": False}})
        time.sleep(0.5)
        antes = len(escritas(a))
        a.enviar({"t": "clip", "fmt": "texto", "dados": "nao deve entrar"})
        (a.prancheta / "copiar.json").write_text(json.dumps({"fmt": "texto", "dados": "nao deve sair"}), encoding="utf-8")
        checar("compartilhar desligado: nada e' enviado", receber_clip(a, 1.5) is None)
        checar("compartilhar desligado: nada e' gravado", len(escritas(a)) == antes)
        checar("o agente nao reclamou de nada", " ERRO " not in a.texto_do_log(), a.texto_do_log()[-300:])
    finally:
        a.encerrar()


def sha(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def teste_arquivos(exe) -> None:
    print("arquivos pela area de transferencia")
    a = Agente(exe)
    origem = a.pasta / "origem"
    origem.mkdir()
    recebidos = a.pasta / "recebidos"
    try:
        assert a.aceitar()
        a.esperar_log(r"sincronizador da area de transferencia no ar")
        time.sleep(0.5)

        # rede -> PC, usando o REMETENTE do Python (arquivos.mensagens): 2 blocos + vazio + acento
        grande = bytes((i * 7) % 256 for i in range(arquivos.BLOCO + 54321))
        conteudo = {"grande.bin": grande, "vazio.txt": b"", "ação — 👍.txt": "olá".encode("utf-8")}
        caminhos = []
        for nome, dados in conteudo.items():
            (origem / nome).write_bytes(dados)
            caminhos.append(origem / nome)
        total = sum(len(d) for d in conteudo.values())
        for m in arquivos.mensagens(caminhos, total, "teste1"):
            a.enviar(m)
        e = esperar_escritas(a, 1, 6)
        esperado = "arquivos 3 " + " ".join(f"{n}:{len(d)}:{sha(d)}" for n, d in conteudo.items())
        checar("arquivos do remetente do Python chegam inteiros (varios blocos, vazio, acento)", e[:1] == [esperado], str(e)[:300])
        checar("gravados na pasta de recebidos, numa subpasta com o id", (recebidos / "teste1" / "grande.bin").is_file())

        # o que chegou nao volta (ping-pong)
        (a.prancheta / "copiar.json").write_text(json.dumps(
            {"fmt": "arquivos", "caminhos": [str(recebidos / "teste1" / "grande.bin")]}), encoding="utf-8")
        checar("arquivos que acabaram de chegar nao sao devolvidos", receber_arq(a, 1.5) == [])

        # nome e id maliciosos nao escapam da pasta de recebidos
        a.enviar({"t": "arq", "e": "inicio", "id": r"..\..\fugiu", "total": 3, "itens": [{"nome": r"..\..\ruim.txt", "tam": 3}]})
        a.enviar({"t": "arq", "e": "bloco", "id": r"..\..\fugiu", "i": 0, "dados": base64.b64encode(b"abc").decode()})
        a.enviar({"t": "arq", "e": "fim", "id": r"..\..\fugiu"})
        esperar_escritas(a, 2, 4)
        checar("id e nome com ..\ ficam dentro da pasta de recebidos",
               (recebidos / "fugiu" / "ruim.txt").read_bytes() == b"abc" if (recebidos / "fugiu" / "ruim.txt").exists() else False)
        checar("e nada foi gravado fora dela", not (a.pasta / "ruim.txt").exists() and not (a.pasta.parent / "ruim.txt").exists())

        # PC -> rede: uma selecao local sai em blocos, e o Recepcao DO PYTHON a remonta
        saida = a.pasta / "saida"
        saida.mkdir()
        envio = {"um.bin": bytes((i * 13) % 256 for i in range(arquivos.BLOCO + 100)), "dois.txt": "segundo ação".encode("utf-8")}
        for nome, dados in envio.items():
            (saida / nome).write_bytes(dados)
        (a.prancheta / "copiar.json").write_text(json.dumps(
            {"fmt": "arquivos", "caminhos": [str(saida / n) for n in envio]}), encoding="utf-8")
        msgs = receber_arq(a, 6, fim=True)
        checar("selecao local sai como inicio + blocos + fim", bool(msgs) and msgs[0]["e"] == "inicio" and msgs[-1]["e"] == "fim",
               str([m.get("e") for m in msgs]))
        destino = a.pasta / "recebidos-do-python"
        original = arquivos.pasta_de_recebidos
        arquivos.pasta_de_recebidos = lambda: destino.mkdir(exist_ok=True) or destino  # nunca o %APPDATA% de verdade
        try:
            r = arquivos.Recepcao()
            prontos = None
            for m in msgs:
                prontos = r.aplicar(m) or prontos
        finally:
            arquivos.pasta_de_recebidos = original
        ok = prontos is not None and {c.name: c.read_bytes() for c in prontos} == envio
        checar("o Recepcao do Python remonta os mesmos bytes", ok, str(prontos))

        # pasta e' recusada, sem derrubar nada
        (a.prancheta / "copiar.json").write_text(json.dumps({"fmt": "arquivos", "caminhos": [str(saida)]}), encoding="utf-8")
        checar("pasta selecionada: nada e' enviado", receber_arq(a, 1.5) == [])
        checar("pasta selecionada: o motivo vai para o log", a.esperar_log(r"e' uma pasta", 2) is not None)
        checar("o agente nao reclamou de erro", " ERRO " not in a.texto_do_log(), a.texto_do_log()[-300:])
    finally:
        a.encerrar()


def receber_arq(a: Agente, prazo: float, fim: bool = False) -> list[dict]:
    """Mensagens `arq` do agente; com `fim`, para ao ver o fim da transferencia."""
    achadas = []
    limite = time.monotonic() + prazo
    while time.monotonic() < limite:
        m = a.receber(0.3)
        if m and m.get("t") == "arq":
            achadas.append(m)
            if fim and m.get("e") in ("fim", "aborta"):
                break
    return achadas


def teste_troca_de_desktop(exe) -> None:
    print("troca de desktop (tela de bloqueio)")
    # O "desktop de entrada" e' um arquivo: nada aqui bloqueia a tela de ninguem.
    pasta = pathlib.Path(tempfile.mkdtemp(prefix="agente-desk-"))
    entrada, bilhete = pasta / "entrada.txt", pasta / "servico-desktop.txt"
    entrada.write_text("Default", encoding="utf-8")
    a = Agente(exe, extra=["--desktop", "Default", "--bilhete", str(bilhete), "--desktop-de-entrada-em", str(entrada)])
    try:
        checar("conecta normalmente no desktop certo", a.aceitar())
        time.sleep(1.0)
        checar("mesmo desktop: segue vivo e sem bilhete", a.proc.poll() is None and not bilhete.exists())
        entrada.write_text("Winlogon", encoding="utf-8")
        try:
            codigo = a.proc.wait(5)
        except subprocess.TimeoutExpired:
            codigo = None
        checar("a tela bloqueou: o agente sai com o codigo 20 (SAIDA_TROCOU_DESKTOP)", codigo == 20, str(codigo))
        checar("e anota o desktop novo no bilhete", bilhete.exists() and bilhete.read_text(encoding="utf-8") == "Winlogon")
    finally:
        a.encerrar()

    # nasceu no desktop errado: sai na hora, sem nem conectar a vida toda
    entrada.write_text("Winlogon", encoding="utf-8")
    bilhete.unlink(missing_ok=True)
    b = Agente(exe, extra=["--desktop", "Default", "--bilhete", str(bilhete), "--desktop-de-entrada-em", str(entrada)])
    try:
        try:
            codigo = b.proc.wait(5)
        except subprocess.TimeoutExpired:
            codigo = None
        checar("nasceu no desktop errado: sai com 20 logo", codigo == 20, str(codigo))
        checar("e deixa o bilhete", bilhete.exists() and bilhete.read_text(encoding="utf-8") == "Winlogon")
    finally:
        b.encerrar()


def teste_queda_e_reconexao(exe) -> None:
    print("queda, reconexao, servidor mudo e recusa")
    a = Agente(exe)
    try:
        assert a.aceitar()
        a.enviar({"t": "entrar", "de": "esquerda", "rel": 0.5})
        a.esperar_log(r"controle recebido")
        a.conn.fechar()
        checar("servidor cai: agente devolve o controle", a.esperar_log(r"controle devolvido", 5) is not None)
        t0 = time.monotonic()
        checar("e reconecta sozinho", a.aceitar(8), a.texto_do_log()[-300:])
        checar("reconexao em ate' ~1,5 s (espera de 0,5 s)", time.monotonic() - t0 < 1.8, f"{time.monotonic() - t0:.1f}s")

        # servidor mudo: nem ping. O watchdog fecha apos ~10 s.
        t0 = time.monotonic()
        checar("servidor mudo: agente fecha a conexao (watchdog)", a.esperar_log(r"sem dar sinal", 15) is not None)
        checar("o watchdog vale ~10 s", 8 < time.monotonic() - t0 < 14, f"{time.monotonic() - t0:.1f}s")
        checar("e reconecta depois do watchdog", a.aceitar(8))

        a.enviar({"t": "recusado", "motivo": "nao achei este PC no layout"})
        checar("recusado: o agente registra o motivo", a.esperar_log(r"O SERVIDOR RECUSOU ESTE PC: nao achei este PC") is not None)
        t0 = time.monotonic()
        checar("recusado: nao reconecta em 5 s (espera longa)", not a.aceitar(5), f"{time.monotonic() - t0:.1f}s")
    finally:
        a.encerrar()


def teste_encerra_limpo(exe) -> None:
    print("encerramento")
    a = Agente(exe)
    try:
        assert a.aceitar()
        a.proc.terminate()
        try:
            a.proc.wait(5)
            saiu = True
        except subprocess.TimeoutExpired:
            saiu = False
        checar("o processo sai ao ser encerrado", saiu)
    finally:
        a.encerrar()


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--exe", default=str(EXE_PADRAO))
    p.add_argument("--rodadas", type=int, default=400)
    p.add_argument("--semente", type=int, default=20261201)
    p.add_argument("--rapido", action="store_true", help="pula os cenarios que esperam o watchdog (~30 s)")
    args = p.parse_args()
    exe = pathlib.Path(args.exe)
    if not exe.exists():
        print(f"nao achei {exe}: rode `cargo build` em rust\\", file=sys.stderr)
        return 2
    versao = subprocess.run([str(exe), "--versao"], capture_output=True, text=True).stdout.strip()
    print(f"agente: {exe} ({versao})\n")

    teste_handshake_e_hello(exe)
    teste_chave_errada(exe)
    teste_config_e_eventos(exe)
    teste_regras_e_espera(exe)
    teste_diferencial(exe, args.rodadas, args.semente)
    teste_descoberta(exe)
    teste_area_de_transferencia(exe)
    teste_arquivos(exe)
    teste_troca_de_desktop(exe)
    if not args.rapido:
        teste_queda_e_reconexao(exe)
    teste_encerra_limpo(exe)
    print()
    if falhas:
        print(f"{len(falhas)} FALHA(S): {', '.join(falhas)}")
        return 1
    print("tudo OK")
    return 0


if __name__ == "__main__":
    os.chdir(RAIZ)
    sys.exit(main())
