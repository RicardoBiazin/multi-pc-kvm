"""Papel servidor: o PC onde o teclado e o mouse estao fisicamente ligados.

E' ele quem manda: guarda o layout, sabe quem esta' conectado, decide de quem e'
o cursor a cada instante e retransmite a area de transferencia para todos.
"""

from __future__ import annotations

import logging
import queue
import socket
import threading
import time

import audio
import borda
import clipboard_win
import energia
import entrada_win as ew
import layout as lay
import politica as pol
import protocolo
import wol

log = logging.getLogger("servidor")


def ip_na_mesma_subrede(ip: str) -> bool:
    """O IP esta' numa das sub-redes (reais) desta maquina?"""
    import redes
    return redes.alcanca(ip) is not None


def dns_reverso_confere(ip: str, nome: str, resolver=socket.gethostbyaddr,
                        prazo: float = 3.0, host: str = "") -> str:
    """O DNS reverso do IP bate com o PC? "confere", "diferente" ou "sem resposta".

    Vale o primeiro rotulo ("pc-esq.casa.lan" vale "pc-esq"), contra o NOME do PC
    no layout OU o nome de rede dele (`host`, que o cliente informa): "PC-esq" e'
    um rotulo do layout, e o nome real da maquina costuma ser outro
    (BIAZIN-PC-ESQ). So' "diferente" recusa: sem resposta nao ha' o que validar,
    e recusar trancou a esquerda na tela de senha em 28/11/2026 (a rede nao tinha
    registro reverso para o IP).
    """
    achado: list[str] = []

    def buscar() -> None:
        try:
            achado.append(resolver(ip)[0])
        except OSError:
            pass

    t = threading.Thread(target=buscar, name="dns-reverso", daemon=True)
    t.start()
    t.join(prazo)
    if not achado:
        return "sem resposta"
    rotulo = achado[0].split(".")[0].strip().lower()
    aceitos = {nome.strip().lower(), host.split(".")[0].strip().lower()} - {""}
    return "confere" if rotulo in aceitos else "diferente"


def ip_local_da_conexao(sock) -> str:
    """O IP DESTE PC pelo qual o outro lado chegou; "" se nao serve para a rede."""
    try:
        aqui = sock.getsockname()[0]
    except (OSError, AttributeError):  # fechada, ou sem socket (testes)
        return ""
    return "" if not aqui or aqui.startswith("127.") or ":" in aqui else aqui


def layout_para_cliente(pcs: list[dict], eu: str, sock) -> list[dict]:
    """O layout que vai para o cliente, com o IP do servidor que FUNCIONOU.

    Se o IP gravado do servidor nao e' mais o dele (DHCP: PC-dir passou de .25
    para .12), o cliente tentava ali primeiro e perdia ~2 s em CADA reconexao
    (tela de bloqueio, senha) ate' o farol dizer o endereco certo. O endereco
    local do proprio socket e' justamente o IP pelo qual o cliente chegou.
    """
    aqui = ip_local_da_conexao(sock)
    if not aqui:
        return pcs
    return [{**p, "ip": aqui} if p.get("nome") == eu and p.get("ip") != aqui else p
            for p in pcs]


# O DNS reverso sem resposta custava ~3 s EM TODA conexao: a cada troca de desktop
# (tela de bloqueio, senha) o agente reconecta, e o servidor ficava esperando o
# mesmo DNS mudo de novo antes de aceitar. Lembra o veredito por um tempo; so'
# "diferente" (que recusa) nunca fica guardado.
DNS_CACHE_VALE = 600.0
_dns_cache: dict[tuple[str, str, str], tuple[str, float]] = {}


def dns_reverso_com_cache(ip: str, nome: str, host: str = "",
                          resolver=socket.gethostbyaddr, prazo: float = 3.0,
                          agora=time.monotonic) -> str:
    chave = (ip, nome.strip().lower(), host.strip().lower())
    t = agora()
    guardado = _dns_cache.get(chave)
    if guardado is not None and t - guardado[1] < DNS_CACHE_VALE:
        return guardado[0]
    veredito = dns_reverso_confere(ip, nome, resolver, prazo, host)
    if veredito == "diferente":
        _dns_cache.pop(chave, None)
    else:
        _dns_cache[chave] = (veredito, t)
    return veredito


FILA_MAXIMA = 2000  # eventos pendentes antes de comecar a descartar movimento
INTERVALO_PING = 2.5
# Sem NENHUMA resposta do cliente por este tempo, ele e' dado como travado e o
# comando volta para o servidor. Precisa de folga acima de INTERVALO_PING para o
# watchdog nao derrubar um cliente saudavel numa oscilacao curta da rede.
TIMEOUT_SEM_RESPOSTA = 8.0
INTERVALO_WATCHDOG = 1.0  # de quanto em quanto o watchdog confere os clientes
CONFERIR_ESCUTA = 5.0  # s entre conferencias de que o IP da porta ainda existe
# Wake-on-LAN automatico (wol.py): ao subir, espera os clientes conectarem sozinhos
# e acorda so' quem faltar; depois, acorda quem estiver fora quando o dono volta a
# mexer no teclado/mouse apos OCIOSO_MINIMO s parado, ou quando este PC acorda.
ESPERA_DO_PRIMEIRO_WOL = 20.0
OCIOSO_MINIMO = 120.0
RETORNO_DO_OCIOSO = 5.0   # ocioso abaixo disto = acabou de mexer
PULO_DO_RELOGIO = 15.0    # o relogio andou mais que isto num ciclo de 1 s: o PC dormiu
INTERVALO_ENTRE_WOL = 60.0
CICLO_DO_ACORDAR = 1.0    # s entre olhadas no relogio e no tempo ocioso
ESPERA_ANTES_DE_HIBERNAR = 1.5  # s para a ordem chegar aos clientes antes deste PC cair


class Servidor:
    def __init__(self, cfg: dict, parar: threading.Event | None = None):
        self.cfg = cfg
        self.layout = lay.Layout.de_config(cfg)
        self.eu = cfg["este_pc"]
        self.parar = parar or threading.Event()
        self.fila: queue.Queue[tuple[str, dict]] = queue.Queue(maxsize=FILA_MAXIMA)
        self.injetor = ew.Injetor()
        self.controle = borda.Controle(self.layout, self.eu, self._enfileirar)
        self.captura = ew.Captura(self.controle.tratar, self.controle.delta_bruto)
        # Enquanto o cursor esta' em outro PC, as teclas tem de ser engolidas
        # aqui -- e e' justamente ai' que um programa aberto depois (o cliente de
        # Area de Trabalho Remota em tela cheia, por exemplo) pode ter passado a
        # nossa frente na fila dos ganchos. Ver INTERVALO_DISPUTA.
        self.captura.em_disputa = lambda: self.controle.remoto
        self.clientes: dict[str, protocolo.Conexao] = {}
        # Ultima vez (monotonic) que chegou QUALQUER mensagem de cada cliente. O
        # watchdog usa isto para detectar quem travou: um cliente vivo pelo menos
        # responde os pings, um travado nao manda mais nada.
        self.ultimo_pong: dict[str, float] = {}
        self.sinc: clipboard_win.Sincronizador | None = None
        # Audio. O servidor e' o eixo: cada PC diz a ELE o que quer ouvir, e ele
        # diz a cada fonte para quem mandar. Os pacotes de som vao direto da
        # fonte ao ouvinte, por UDP (audio.py); aqui passa so' a combinacao.
        self.audio = audio.Audio(cfg, self.eu)
        self.audio_pedidos: dict[str, set[str]] = {}  # ouvinte -> fontes
        self.ips_clientes: dict[str, str] = {}
        self._audio_enviado: dict[str, list] = {}     # ultima lista mandada a cada fonte
        self._lock = threading.Lock()
        self._avisos: dict[str, float] = {}
        self.ultimo_erro = ""
        self.ao_mudar = lambda: None  # a interface liga aqui para atualizar o estado
        # Regras da troca de PC e opcoes da sessao (politica.py). O servidor e'
        # a fonte: os clientes recebem estas opcoes no `config` e em `opcoes`.
        self.politica = pol.Politica.de_dict(cfg.get("opcoes"))
        self.controle.politica = self.politica
        self.controle.acao = self._pedir_acao
        self.avisar = lambda texto: None  # a bandeja liga aqui (balao de aviso)
        # Grava uma chave no config.json (o motor liga em configuracao.gravar_chave).
        # Fica de fora por padrao: teste com cliente real nao pode mexer no config.
        self.persistir = lambda chave, valor: None
        self._wol_em = -1e9
        # Rodam as acoes de energia; trocados nos testes.
        self._energia = energia
        self._wol = wol

    # -- opcoes e atalhos de acao -------------------------------------------

    def aplicar_opcoes(self, d: dict) -> None:
        """Muda as opcoes agora e as repassa aos clientes."""
        self.politica.atualizar(d)
        if self.sinc is not None:
            self.sinc.compartilhar = self.politica.compartilhar_clipboard
        self.difundir({"t": "opcoes", "opcoes": self.politica.para_clientes()})

    def _pedir_acao(self, nome: str) -> None:
        """Atalho apertado NESTE teclado. Vem de dentro do hook: so' enfileira."""
        self._enfileirar(borda.LOCAL, {"t": "acao", "nome": nome})

    def executar_acao(self, nome: str, origem: str = "") -> None:
        """Roda uma acao de atalho. `origem` e' o PC cujo teclado a pediu."""
        quem = f" (pedido por '{origem}')" if origem else ""
        if nome == "alternar_troca":
            ligada = not self.politica.troca_ligada
            self.aplicar_opcoes({"troca_ligada": ligada})
            texto = "Troca pela borda " + ("LIGADA" if ligada else "DESLIGADA")
            log.info("%s%s", texto, quem)
            self._avisar_bandeja(texto)
        elif nome == "varias_maquinas":
            if origem and origem != self.eu:
                log.info("modo varios PCs so' pode ser ligado no teclado do servidor")
                return
            r = self.controle.alternar_multi()
            if r is None:
                self._avisar_bandeja("Modo varios PCs indisponivel agora")
            else:
                self._avisar_bandeja("Modo varios PCs " + ("LIGADO" if r else "desligado"))
        elif nome == "reconectar":
            self.atualizar_conexoes()
            self._avisar_bandeja("Atualizando as conexoes")
        elif nome == "bloquear_todos":
            self.bloquear_todos()
        elif nome == "desligar_todos":
            self.desligar_todos(origem)
        elif nome == "hibernar_todos":
            self.hibernar_todos(origem)
        elif nome == "cancelar_desligamento":
            self.cancelar_desligamento()
        elif nome == "acordar_todos":
            self.acordar_ausentes("pedido do usuario", forcar=True, avisar=True)
        else:
            log.debug("acao de atalho desconhecida: %r", nome)

    # -- energia: desligar, hibernar, acordar ---------------------------------

    def desligar_todos(self, origem: str = "") -> None:
        """Desliga TODOS os PCs, este por ultimo, com um prazo para desistir."""
        quem = f" (pedido por '{origem}')" if origem else ""
        log.warning("desligando todos os PCs%s", quem)
        self.difundir({"t": "energia", "acao": "desligar"})
        ok, texto = self._energia.desligar()
        if not ok:
            log.warning("o Windows recusou desligar este PC: %s", texto)
        self._avisar_bandeja(
            f"Desligando todos os PCs em {energia.PRAZO_DE_DESLIGAR} s. Para "
            f"desistir: menu do icone > Cancelar desligamento")

    def hibernar_todos(self, origem: str = "") -> None:
        """Hiberna TODOS os PCs. Este espera um instante: se caisse primeiro, a
        ordem poderia nao ter saido pela rede."""
        quem = f" (pedido por '{origem}')" if origem else ""
        log.warning("hibernando todos os PCs%s", quem)
        self.difundir({"t": "energia", "acao": "hibernar"})

        def depois() -> None:
            time.sleep(ESPERA_ANTES_DE_HIBERNAR)
            ok, texto = self._energia.hibernar()
            if not ok:
                log.warning("o Windows recusou hibernar este PC: %s", texto)
        threading.Thread(target=depois, name="hibernar", daemon=True).start()

    def cancelar_desligamento(self) -> None:
        """Cancela o desligamento pedido (`shutdown /a`) em TODOS os PCs."""
        log.info("cancelando o desligamento de todos os PCs")
        self.difundir({"t": "energia", "acao": "cancelar"})
        ok, texto = self._energia.cancelar()
        self._avisar_bandeja("Desligamento cancelado" if ok
                             else "Nao havia desligamento para cancelar")

    def macs_de(self, nome: str) -> list[str]:
        return list((self.cfg.get("macs") or {}).get(nome) or [])

    def _aprender_macs(self, nome: str, macs) -> None:
        """Guarda os MACs que o cliente informou: sem eles nao ha' como acordar o
        PC depois que ele desliga (desligado nao responde nada)."""
        novos = sorted({m for m in (wol.normalizar_mac(x) for x in macs or []) if m})
        if not novos:
            return
        guardados = self.cfg.setdefault("macs", {})
        if sorted(guardados.get(nome, [])) == novos:
            return
        guardados[nome] = novos
        log.info("MAC de '%s' guardado para o Wake-on-LAN: %s", nome, ", ".join(novos))
        try:
            self.persistir("macs", dict(guardados))
        except Exception:
            log.warning("nao consegui gravar os MACs no config.json", exc_info=True)

    def acordar_ausentes(self, motivo: str, forcar: bool = False,
                         avisar: bool = False) -> int:
        """Manda o Wake-on-LAN aos PCs do layout que NAO estao conectados.

        `forcar` pula o intervalo minimo entre envios. Devolve quantos PCs
        receberam o pacote.
        """
        agora = time.monotonic()
        if not forcar and agora - self._wol_em < INTERVALO_ENTRE_WOL:
            return 0
        with self._lock:
            conectados = set(self.clientes)
        ausentes = [p.nome for p in self.layout.pcs
                    if p.nome != self.eu and p.nome not in conectados]
        alvos = {n: self.macs_de(n) for n in ausentes}
        com_mac = {n: m for n, m in alvos.items() if m}
        sem_mac = [n for n, m in alvos.items() if not m]
        if sem_mac and (forcar or avisar):
            self._avisar_uma_vez(
                "wol-sem-mac", "sem MAC de %s: so' da' para acordar um PC que ja' "
                "se conectou a este servidor uma vez", ", ".join(sem_mac))
        if not com_mac:
            if avisar:
                self._avisar_bandeja("Ninguem fora do ar para acordar" if not ausentes
                                     else "Nao sei o MAC de " + ", ".join(sem_mac))
            return 0
        self._wol_em = agora
        enviados = self._wol.enviar([m for macs in com_mac.values() for m in macs])
        log.info("Wake-on-LAN para %s (%s): %d pacote(s)", ", ".join(com_mac),
                 motivo, enviados)
        if avisar:
            self._avisar_bandeja("Acordando " + ", ".join(com_mac))
        return len(com_mac) if enviados else 0

    def _vigiar_acordar(self) -> None:
        """Acorda os clientes fora do ar quando o programa sobe, quando este PC
        acorda de um sono e quando o dono volta a mexer depois de um tempo parado."""
        if self.parar.wait(ESPERA_DO_PRIMEIRO_WOL):
            return
        if self.politica.acordar_ao_mexer:
            self.acordar_ausentes("o programa subiu")
        relogio = time.time()
        ocioso_antes = 0.0
        while not self.parar.wait(CICLO_DO_ACORDAR):
            agora = time.time()
            pulo, relogio = agora - relogio, agora
            ocioso = ew.segundos_ocioso()
            motivo = ""
            if pulo > PULO_DO_RELOGIO:
                motivo = "este PC acordou"
            elif (ocioso is not None and ocioso_antes >= OCIOSO_MINIMO
                  and ocioso < RETORNO_DO_OCIOSO):
                motivo = "mexeram no mouse/teclado depois de um tempo parado"
            ocioso_antes = ocioso if ocioso is not None else 0.0
            if motivo and self.politica.acordar_ao_mexer:
                try:
                    self.acordar_ausentes(motivo)
                except Exception:
                    log.warning("falha ao acordar os outros PCs", exc_info=True)

    def atualizar_conexoes(self) -> None:
        """Manda os clientes fecharem a conexao e reconectarem agora."""
        log.info("atualizando as conexoes: os clientes vao reconectar")
        self.difundir({"t": "reconectar"})

    def bloquear_todos(self) -> None:
        """Bloqueia a sessao de TODOS os PCs, este por ultimo."""
        log.info("bloqueando todos os PCs")
        self.difundir({"t": "bloquear"})
        if not ew.bloquear_estacao():
            log.warning("o Windows recusou bloquear este PC")

    def _avisar_bandeja(self, texto: str) -> None:
        if self.politica.avisos_na_bandeja:
            try:
                self.avisar(texto)
            except Exception:
                log.debug("falha ao avisar na bandeja", exc_info=True)

    # -- fila de eventos ----------------------------------------------------

    def _enfileirar(self, destino: str, ev: dict) -> None:
        """Chamado de dentro do callback do hook: nunca pode bloquear."""
        try:
            self.fila.put_nowait((destino, ev))
        except queue.Full:
            if ev["t"] == "mv":
                return  # movimento e' descartavel; clique e tecla nao sao
            try:
                self.fila.get_nowait()  # abre espaco jogando fora o mais antigo
                self.fila.put_nowait((destino, ev))
            except (queue.Empty, queue.Full):
                pass

    def _avisar_uma_vez(self, chave: str, formato: str, *args) -> None:
        """Evita encher o log: o cliente reconecta a cada 1s e repetiria sempre."""
        agora = time.monotonic()
        if agora - self._avisos.get(chave, 0.0) < 30:
            return
        self._avisos[chave] = agora
        log.warning(formato, *args)

    # -- estado para a interface -------------------------------------------

    def situacao(self) -> dict:
        with self._lock:
            conectados = sorted(self.clientes)
        return {"papel": "servidor", "eu": self.eu, "conectados": conectados,
                "cursor_em": self.controle.atual,
                "comandante": self.controle.comandante,
                "erro": "" if conectados else self.ultimo_erro,
                "esperados": [p.nome for p in self.layout.pcs
                              if p.nome != self.eu]}

    # -- audio --------------------------------------------------------------

    def ouvir(self, fontes) -> None:
        """De quais PCs ESTE (o servidor) toca o som."""
        fontes = set(fontes)
        self.audio.ouvir(fontes)
        with self._lock:
            self.audio_pedidos[self.eu] = fontes
        self._refazer_audio()

    def _ip_de(self, nome: str, fonte=None) -> str:
        """IP pelo qual a `fonte` (a conexao dela) alcanca `nome`.

        Para ESTE PC vale o endereco em que a fonte ja' esta' conectada: o do layout
        envelhece (DHCP), e o som ia para um IP que nao existia mais.
        """
        if nome == self.eu:
            real = ip_local_da_conexao(getattr(fonte, "sock", None))
            if real:
                return real
            pc = self.layout.por_nome(self.eu)
            return pc.ip if pc is not None else ""
        return self.ips_clientes.get(nome, "")

    def _refazer_audio(self) -> None:
        """Diz a cada fonte para quem mandar o som. So' fala se mudou."""
        with self._lock:
            pedidos = {o: set(f) for o, f in self.audio_pedidos.items()}
            conectados = dict(self.clientes)
        for pc in self.layout.pcs:
            fonte = pc.nome
            conn = conectados.get(fonte)
            ips = [self._ip_de(o, conn) for o, f in pedidos.items()
                   if fonte in f and o != fonte]
            destinos = sorted([ip, audio.PORTA] for ip in ips if ip)
            if fonte != self.eu and conn is None:
                self._audio_enviado.pop(fonte, None)  # volta a falar quando entrar
                continue
            if self._audio_enviado.get(fonte) == destinos:
                continue
            if fonte == self.eu:
                self._audio_enviado[fonte] = destinos
                self.audio.enviar_para(destinos)
                continue
            try:
                conn.enviar({"t": "audio_envia", "destinos": destinos})
                self._audio_enviado[fonte] = destinos
            except Exception:
                log.debug("falha ao avisar '%s' do audio", fonte)

    # -- ciclo de vida ------------------------------------------------------

    def _endereco_de_escuta(self) -> str:
        """IP em que o servidor abre a porta.

        Escutar em 0.0.0.0 aceita conexao de QUALQUER rede da maquina, inclusive
        o Wi-Fi de um cafe'. Como este programa injeta teclas e cliques no PC, a
        porta merece ficar restrita a' placa que a configuracao ja' escolheu -- o
        handshake HMAC impede o uso sem a chave, e isto reduz quem consegue
        sequer tentar.

        O IP vem da propria entrada deste PC no layout, a mesma que os clientes
        usam para conectar. Se ele nao existe mais aqui (DHCP mudou, cabo saiu),
        volta para 0.0.0.0 com AVISO no log: nao escutar seria pior, e a
        protecao nao pode desaparecer em silencio.
        """
        entrada = next((p for p in self.cfg.get("pcs", [])
                        if p.get("nome") == self.eu), None)
        ip = (entrada or {}).get("ip", "").strip()
        if not ip:
            log.warning("este PC nao tem IP no layout - escutando em todas as "
                        "placas (0.0.0.0)")
            return "0.0.0.0"
        try:
            import redes
            if redes.placa_de(ip) is None:
                log.warning("o IP configurado (%s) nao existe nesta maquina - "
                            "escutando em todas as placas (0.0.0.0). Corrija o "
                            "IP na janela para restringir a porta.", ip)
                return "0.0.0.0"
        except Exception as e:                      # pragma: sem cobertura
            log.warning("nao foi possivel conferir as placas (%s) - escutando "
                        "em todas (0.0.0.0)", e)
            return "0.0.0.0"
        return ip

    def _abrir_ouvinte(self) -> tuple[str, socket.socket]:
        endereco = self._endereco_de_escuta()
        ouvinte = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        ouvinte.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        ouvinte.bind((endereco, self.cfg["porta"]))
        ouvinte.listen(8)
        ouvinte.settimeout(0.5)
        log.info("servidor '%s' ouvindo em %s:%d | panico: Ctrl+Alt+Shift+Esc",
                 self.eu, endereco, self.cfg["porta"])
        return endereco, ouvinte

    @staticmethod
    def _escuta_sumiu(endereco: str) -> bool:
        """O IP em que a porta foi aberta deixou de existir nesta maquina?

        Um socket preso a um IP que sumiu continua em LISTEN para sempre, sem
        erro nenhum -- e nenhum cliente o alcanca mais. Visto em 15/10/2026: a
        rede trocou de 192.168.10.x para 192.168.27.x (roteador novo) com o
        programa aberto, e o servidor seguiu "ouvindo em 192.168.10.2".
        """
        if endereco == "0.0.0.0":
            return False
        try:
            import redes
            if redes.placa_de(endereco) is not None:
                return False
        except Exception:
            return False
        log.warning("o IP %s em que a porta estava aberta nao existe mais "
                    "nesta maquina (a rede mudou?) - reabrindo a porta", endereco)
        return True

    def executar(self) -> None:
        if self.cfg.get("capturar", True):
            self.captura.start()
            self.captura.pronta.wait(5)
        else:
            log.warning("--sem-captura: so' a area de transferencia sera' "
                        "sincronizada")

        endereco_escuta, ouvinte = self._abrir_ouvinte()
        conferir_em = time.monotonic() + CONFERIR_ESCUTA

        threading.Thread(target=self._enviar, name="rede-tx", daemon=True).start()
        threading.Thread(target=self._pingar, name="ping", daemon=True).start()
        threading.Thread(target=self._vigiar, name="watchdog", daemon=True).start()
        threading.Thread(target=self._vigiar_acordar, name="acordar",
                         daemon=True).start()
        sinc =clipboard_win.Sincronizador(self.difundir, self.parar)
        sinc.start()
        sinc.compartilhar = self.politica.compartilhar_clipboard
        self.sinc = sinc
        self.ouvir(self.cfg.get("ouvir") or [])  # o que a configuracao pede

        try:
            while not self.parar.is_set():
                if time.monotonic() >= conferir_em:
                    conferir_em = time.monotonic() + CONFERIR_ESCUTA
                    if self._escuta_sumiu(endereco_escuta):
                        ouvinte.close()
                        endereco_escuta, ouvinte = self._abrir_ouvinte()
                try:
                    sock, endereco = ouvinte.accept()
                except socket.timeout:
                    continue
                threading.Thread(target=self._receber_cliente,
                                 args=(sock, endereco), daemon=True).start()
        finally:
            ouvinte.close()
            self.parar.set()
            self.captura.parar()  # desinstala os hooks
            self.audio.parar()
            with self._lock:
                conexoes = list(self.clientes.values())
            for conn in conexoes:
                conn.fechar()
            log.info("servidor encerrado")

    # -- clientes -----------------------------------------------------------

    def _receber_cliente(self, sock: socket.socket, endereco) -> None:
        if self.politica.so_mesma_subrede and not ip_na_mesma_subrede(endereco[0]):
            log.warning("conexao de %s recusada: fora das sub-redes deste PC "
                        "('so' a mesma sub-rede' esta' ligado)", endereco[0])
            sock.close()
            return
        try:
            conn, ola = protocolo.aceitar(
                sock, self.cfg["chave"], {"papel": "servidor", "nome": self.eu})
        except Exception as exc:
            log.warning("handshake recusado de %s:%d: %s", *endereco, exc)
            sock.close()
            return

        anunciado = str(ola.get("nome", "")).strip()
        # Nome primeiro; se nao casar, o IP resolve e o cliente adota o nome
        # daqui. E' o que impede o layout dos dois lados de divergir.
        pc = (self.layout.por_nome(anunciado)
              or self.layout.por_ip(endereco[0], ignorar=self.eu))
        if pc is not None and pc.nome == self.eu:
            pc = None  # um cliente nao pode se apresentar como o servidor
        if pc is None:
            conhecidos = ", ".join(f"'{p.nome}' ({p.ip})" for p in self.layout.pcs)
            motivo = (f"nao achei este PC no layout do servidor '{self.eu}': ele se "
                      f"anunciou como '{anunciado}' vindo de {endereco[0]}, e aqui "
                      f"os PCs sao {conhecidos}. Adicione-o no servidor (o painel "
                      f"'Encontrados na rede' preenche nome e IP), ou corrija o IP.")
            # Avisar antes de fechar: sem isto o cliente so' ve 'conexao
            # encerrada' e nao tem como descobrir o que esta' errado.
            try:
                conn.enviar({"t": "recusado", "motivo": motivo})
            except Exception:
                pass
            self._avisar_uma_vez(f"recusa:{anunciado}", "recusei %s (%s): %s",
                                 anunciado, endereco[0], motivo)
            self.ultimo_erro = f"recusei '{anunciado}' ({endereco[0]}): fora do layout"
            self.ao_mudar()
            conn.fechar()
            return

        nome = pc.nome
        if nome != anunciado:
            log.info("'%s' (%s) foi reconhecido pelo IP como '%s'; mandando o "
                     "layout deste servidor", anunciado, endereco[0], nome)
        veredito = "confere"
        if self.politica.validar_dns_reverso:
            veredito = dns_reverso_com_cache(endereco[0], nome,
                                             host=str(ola.get("host") or ""))
            if veredito == "sem resposta":
                self._avisar_uma_vez(
                    f"dns-sem:{nome}", "o DNS reverso de %s nao respondeu: nao ha' "
                    "como validar o IP de '%s', e ele foi aceito", endereco[0], nome)
        if veredito == "diferente":
            motivo = (f"o DNS reverso de {endereco[0]} diz outro nome que "
                      f"'{nome}' ('validar o IP pelo DNS reverso' esta' ligado "
                      f"no servidor)")
            try:
                conn.enviar({"t": "recusado", "motivo": motivo})
            except Exception:
                pass
            self._avisar_uma_vez(f"dns:{nome}", "recusei '%s': %s", nome, motivo)
            self.ultimo_erro = f"recusei '{nome}' ({endereco[0]}): DNS reverso"
            self.ao_mudar()
            conn.fechar()
            return
        # O servidor e' a fonte unica do layout: o cliente adota o que vem daqui.
        try:
            conn.enviar({"t": "config", "seu_nome": nome, "servidor": self.eu,
                         "layout": layout_para_cliente(self.layout.para_config(),
                                                       self.eu, sock),
                         "opcoes": self.politica.para_clientes()})
        except Exception as exc:
            log.warning("nao consegui mandar o layout para '%s': %s", nome, exc)
            conn.fechar()
            return

        with self._lock:
            antiga = self.clientes.pop(nome, None)
            self.clientes[nome] = conn
            self.ultimo_pong[nome] = time.monotonic()  # nasce vivo
            self.ips_clientes[nome] = endereco[0]
        self._audio_enviado.pop(nome, None)  # cliente novo: ainda nao sabe de nada
        self._aprender_macs(nome, ola.get("macs"))
        if antiga is not None:
            antiga.fechar()  # reconexao: derruba a sessao velha
        self.controle.conectados.add(nome)
        self.controle.cliente_novo(nome)  # no modo varios PCs, entra nele tambem
        self._refazer_audio()
        telas = ola.get("monitores") or []
        log.info("'%s' conectado de %s (tela %s, %d monitor(es)%s)", nome,
                 endereco[0], ola.get("tela"), len(telas) or 1,
                 "".join(f" [{m[2]}x{m[3]} em {m[0]},{m[1]}]" for m in telas))
        self.ao_mudar()

        try:
            while not self.parar.is_set():
                msg = conn.receber()
                self._tratar(nome, msg)
        except Exception as exc:
            # Quando fomos NOS que fechamos (watchdog, encerramento), o erro que
            # sobe aqui e' so' o `receber` sendo acordado -- tipicamente
            # WinError 10038. Relatar isso como falha de rede manda quem le' o
            # log procurar cabo e firewall, quando a causa ja' foi registrada
            # na linha de cima.
            motivo = getattr(conn, "motivo_do_fecho", "")
            if motivo:
                log.info("'%s' desconectou: %s", nome, motivo)
            else:
                log.info("'%s' desconectou: %s", nome, exc)
        finally:
            with self._lock:
                if self.clientes.get(nome) is conn:
                    del self.clientes[nome]
                    self.ultimo_pong.pop(nome, None)
                    self.audio_pedidos.pop(nome, None)  # quem caiu nao ouve mais
                    self.controle.cliente_caiu(nome)
                    caiu = True
                else:
                    caiu = False
            conn.fechar()
            if caiu:
                self._audio_enviado.pop(nome, None)
                self._refazer_audio()
            self.ao_mudar()

    def _tratar(self, nome: str, msg: dict) -> None:
        # Qualquer mensagem prova que o cliente esta' vivo — inclusive o pong.
        self.ultimo_pong[nome] = time.monotonic()
        tipo = msg.get("t")
        if tipo == "sair":
            self.controle.saiu_do_cliente(nome, msg["dir"], msg["rel"],
                                          bool(msg.get("cheia")),
                                          str(msg.get("exe") or ""))
            self.ao_mudar()
        elif tipo == "assumir":
            # O cliente tem teclado e mouse proprios e encostou o cursor dele
            # numa borda: quer comandar o vizinho daquele lado.
            self.controle.pedir_comando(nome, msg["dir"], msg["rel"],
                                        bool(msg.get("cheia")),
                                        str(msg.get("exe") or ""),
                                        msg.get("mods") or ())
            self.ao_mudar()
        elif tipo == "atalho":
            self.executar_acao(str(msg.get("acao") or ""), nome)
        elif tipo == "in":
            self.controle.do_comandante(nome, msg.get("ev") or {})
        elif tipo == "largar":
            self.controle.devolveu_o_comando(nome)
            self.ao_mudar()
        elif tipo == "panico":
            # Panico apertado no teclado do cliente: ele quer o proprio PC de
            # volta, e so' o servidor pode soltar o cursor.
            self.controle.largar(f"panico no teclado de '{nome}'")
            self.ao_mudar()
        elif tipo == "clip":
            if not self.politica.compartilhar_clipboard:
                return  # area de transferencia desligada: nem aplica nem repassa
            if self.sinc is not None:
                self.sinc.aplicar(msg)
            self.difundir(msg, excluir=nome)  # repassa aos demais
        elif tipo == "arq":
            # Transferencia de arquivo: sao muitas mensagens e o clipboard so' e'
            # tocado na ultima. O repasse aos demais mantem o comportamento do
            # clipboard comum -- quem esta' na sala inteira recebe.
            if not self.politica.compartilhar_clipboard:
                return
            if self.sinc is not None:
                self.sinc.aplicar_arquivo(msg)
            self.difundir(msg, excluir=nome)
        elif tipo == "audio":
            with self._lock:
                self.audio_pedidos[nome] = {str(f) for f in msg.get("fontes") or []}
            self._refazer_audio()
        elif tipo == "pong":
            ida_volta = (time.perf_counter() - msg["ts"]) * 1000
            if ida_volta > 30:
                log.info("latencia alta com '%s': %.1f ms", nome, ida_volta)

    # -- envio --------------------------------------------------------------

    def difundir(self, msg: dict, excluir: str = "") -> None:
        """Manda a mesma mensagem a todos os clientes conectados."""
        with self._lock:
            alvos = [(n, c) for n, c in self.clientes.items() if n != excluir]
        for nome, conn in alvos:
            try:
                conn.enviar(msg)
            except Exception:
                # `Conexao` ja' se fechou sozinha: um frame pela metade embaralharia
                # os seguintes. A thread que recebe deste cliente limpa o resto.
                log.debug("falha ao enviar '%s' para '%s'", msg.get("t"), nome)

    def _enviar(self) -> None:
        while not self.parar.is_set():
            try:
                destino, ev = self.fila.get(timeout=0.5)
            except queue.Empty:
                continue
            if destino == borda.LOCAL:
                self._agir_aqui(ev)
                continue
            with self._lock:
                conn = self.clientes.get(destino)
            if conn is None:
                continue
            ev.pop("pos", None)  # 'pos' e' interno, o cliente usa dx/dy
            try:
                conn.enviar(ev)
            except Exception as exc:
                log.warning("falha ao enviar para '%s': %s", destino, exc)
                conn.fechar()

    def _agir_aqui(self, ev: dict) -> None:
        """Acoes no proprio servidor, fora do callback do hook.

        Tudo o que mexe no input local passa por aqui: chamar SendInput de dentro
        do callback de um hook e' re-entrar na pilha de input, e o Windows
        desinstala o hook em silencio se o callback demorar.
        """
        tipo = ev.get("t")
        if tipo == "acao":
            self.executar_acao(ev["nome"])
        elif tipo == "soltar_local":
            self.injetor.soltar_modificadores()
        elif tipo == "por_cursor":
            # Este PC e' o alvo: quem comanda e' o teclado de outra maquina.
            self.injetor.mover_para(ev["x"], ev["y"])
        elif tipo == "injetar":
            interno = ev.get("ev") or {}
            if interno.get("t") == "btn":
                self.injetor.botao(interno["b"], interno["down"])
            elif interno.get("t") == "whl":
                self.injetor.roda(interno["d"], interno["h"])
            elif interno.get("t") == "key":
                self.injetor.tecla(interno["vk"], interno["sc"],
                                   interno["ext"], interno["down"])

    def _pingar(self) -> None:
        while not self.parar.wait(INTERVALO_PING):
            self.difundir({"t": "ping", "ts": time.perf_counter()})

    def _derrubar(self, nome: str, conn: "protocolo.Conexao", motivo: str) -> None:
        """Tira o cliente da sessao e DEVOLVE o comando ao servidor.

        `cliente_caiu` ja' faz o retorno: se o cursor estava neste cliente,
        `largar` solta o bloqueio e o teclado/mouse voltam para ca'. Fechar o
        socket destrava qualquer `receber`/`sendall` pendurado nele.
        """
        caiu = False
        with self._lock:
            if self.clientes.get(nome) is conn:
                del self.clientes[nome]
                self.ultimo_pong.pop(nome, None)
                self.audio_pedidos.pop(nome, None)  # quem caiu nao ouve mais
                self.controle.cliente_caiu(nome)
                caiu = True
        if caiu:
            log.warning("'%s' %s -- comando de volta ao servidor", nome, motivo)
            try:
                import diagnostico
                diagnostico.registrar_fotografia(
                    log, f"'{nome}' {motivo}", self.ips_clientes.get(nome, ""),
                    int(self.cfg.get("porta", 24810)))
            except Exception:
                log.debug("nao consegui fotografar a rede", exc_info=True)
            conn.fechar(f"derrubado por nos: {motivo}")
            # Sem isto o som seguia indo para quem ja' foi derrubado: o
            # `finally` de `_receber_cliente` so' limpa quando e' ELE que tira
            # o cliente da lista (visto em 27/11/2026: "tocando o som" na
            # esquerda 9 s depois de derrubada).
            self._audio_enviado.pop(nome, None)
            self._refazer_audio()
            self.ao_mudar()

    def _vigiar(self) -> None:
        """Watchdog: derruba o cliente que parou de responder.

        POR QUE EXISTE. Cliente que trava (travamento, tela azul, cabo puxado sem
        FIN) nao fecha o TCP: o `receber` do lado do servidor fica bloqueado sem
        erro, entao a limpeza normal — que so' roda quando `receber` levanta —
        nunca acontece. Sem isto, o cursor comandado ficava preso no PC morto e o
        operador perdia o proprio teclado e mouse ate' reiniciar. O watchdog
        transforma o silencio (sem pong) num retorno automatico ao servidor.
        """
        while not self.parar.wait(INTERVALO_WATCHDOG):
            agora = time.monotonic()
            with self._lock:
                mortos = [(nome, conn, agora - self.ultimo_pong.get(nome, agora))
                          for nome, conn in self.clientes.items()
                          if agora - self.ultimo_pong.get(nome, agora) > TIMEOUT_SEM_RESPOSTA]
            for nome, conn, silencio in mortos:
                # O SILENCIO MEDIDO, e nao o limite: "8s sem resposta" era o
                # mesmo texto para um cliente que sumiu por 9s e para um que
                # sumiu por 300s, e a diferenca entre os dois e' exatamente o
                # que se quer saber depois.
                self._derrubar(nome, conn,
                               f"parou de responder ({silencio:.0f}s sem "
                               f"resposta; limite {TIMEOUT_SEM_RESPOSTA:.0f}s)")
