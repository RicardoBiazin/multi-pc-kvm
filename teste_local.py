"""Auto-teste que roda num PC so': o que da' para verificar sem os outros PCs.

    python teste_local.py

Cobre: ida e volta de imagem no clipboard, vizinhanca no layout, instalacao dos
hooks, injecao de mouse e o roteamento do cursor entre varios PCs. Nao mexe no
mouse de verdade na parte do roteamento (`mover_cursor` e' substituido); a parte
de injecao move o cursor e o devolve ao lugar.
"""

from __future__ import annotations

import base64
import ctypes
import inspect
import io
import logging
import pathlib
import sys
import time
import threading

from PIL import Image

import alvo as alv
import arquivos
import borda
import cliente
import clipboard_win as cw
import configuracao as conf
import diagnostico
import entrada_win as ew
import layout as lay
import politica as pol
import tema as tm

falhas: list[str] = []


def cliente_falso(enviados: list, injetado: list) -> "cliente.Cliente":
    """Um Cliente sem rede, sem hooks e sem mexer no mouse de verdade."""
    cli = cliente.Cliente.__new__(cliente.Cliente)
    cli.x0, cli.y0, cli.largura, cli.altura = 0, 0, 2560, 1080
    cli.monitores = [(0, 0, 2560, 1080)]
    cli.alvo = alv.Alvo(0, 0, 2560, 1080, cli.monitores)
    cli.injetor = type("I", (), {
        "mover_para": lambda s, x, y: injetado.append((x, y)),
        "soltar_modificadores": lambda s: None})()
    cli.remoto = cli.aguardando = False
    cli._esperando_desde = 0.0
    cli.conectado = True
    cli.ao_mudar = lambda: None
    cli.ao_trocar = lambda de, para: None
    cli.eu = "esq"
    cli.layout = lay.Layout([lay.PC("SRV", "1", 2, 1, True),
                             lay.PC("esq", "2", 1, 1)])
    cli.fila = None
    cli.enfileirar = lambda ev: enviados.append(ev)
    cli.politica = pol.Politica()  # sem regra nenhuma: troca livre, como antes
    cli.cursor = type("C", (), {"mover": lambda s, x, y: None, "ocultar": lambda s: None,
                                 "parar": lambda s: None})()
    cli.comando = cliente.ComandoLocal(cli)
    cli.comando.ancora = (1280, 540)
    return cli


def checar(nome: str, condicao: bool, extra: str = "") -> None:
    print(f"  {nome:46} {'OK' if condicao else 'FALHOU'} {extra}")
    if not condicao:
        falhas.append(nome)


# -- clipboard --------------------------------------------------------------


def teste_clipboard() -> None:
    print("clipboard (ida e volta de imagem)")
    original = Image.new("RGB", (320, 200))
    for x in range(320):
        for y in range(0, 200, 7):
            original.putpixel((x, y), (x % 256, y % 256, (x + y) % 256))
    buf = io.BytesIO()
    original.save(buf, "PNG")
    msg = {"t": "clip", "fmt": "imagem",
           "dados": base64.b64encode(buf.getvalue()).decode()}

    guardado = cw.ler()  # preservar o que o usuario tinha copiado
    cw.escrever(msg)
    volta = cw.ler()
    checar("formato preservado", volta is not None and volta["fmt"] == "imagem")
    if volta:
        img = Image.open(io.BytesIO(base64.b64decode(volta["dados"])))
        checar("dimensoes preservadas", img.size == original.size, str(img.size))
        checar("pixels identicos",
               list(img.get_flattened_data()) == list(original.get_flattened_data()))
    if guardado:
        cw.escrever(guardado)


# -- layout -----------------------------------------------------------------


def _layout_de_teste() -> lay.Layout:
    """A (0,1) -- B (1,1) -- C (2,1), e D em cima do B (1,0)."""
    return lay.Layout([
        lay.PC("A", "10.0.0.1", 0, 1),
        lay.PC("B", "10.0.0.2", 1, 1, servidor=True),
        lay.PC("C", "10.0.0.3", 2, 1),
        lay.PC("D", "10.0.0.4", 1, 0),
    ])


def teste_layout() -> None:
    print("layout (vizinhanca)")
    lo = _layout_de_teste()
    checar("vizinho a' direita de B e' C",
           getattr(lo.vizinho("B", "direita"), "nome", None) == "C")
    checar("vizinho a' esquerda de B e' A",
           getattr(lo.vizinho("B", "esquerda"), "nome", None) == "A")
    checar("vizinho acima de B e' D",
           getattr(lo.vizinho("B", "cima"), "nome", None) == "D")
    checar("B nao tem vizinho abaixo", lo.vizinho("B", "baixo") is None)
    checar("C nao tem vizinho a' direita", lo.vizinho("C", "direita") is None)
    checar("com buraco na grade, A ainda alcanca C pela direita",
           getattr(lay.Layout([lay.PC("A", "x", 0, 0, True),
                               lay.PC("C", "y", 4, 0)]).vizinho("A", "direita"),
                   "nome", None) == "C")
    checar("layout valido nao acusa problema", lo.validar() == [], str(lo.validar()))

    ruim = lay.Layout([lay.PC("A", "", 0, 0, True), lay.PC("B", "", 5, 5)])
    problemas = ruim.validar()
    checar("acusa cliente sem IP", any("sem IP" in p for p in problemas))
    checar("acusa PC sem fronteira", any("fronteira" in p for p in problemas))

    x, y = lay.ponto_de_entrada("esquerda", 0.5, 0, 0, 1000, 500, margem=4)
    checar("entrada pela esquerda no meio da altura", (x, y) == (4, 249.5),
           f"({x},{y})")
    checar("saida detectada pela direita",
           lay.direcao_de_saida(1000, 200, 0, 0, 1000, 500) == "direita")
    checar("ponto dentro nao e' saida",
           lay.direcao_de_saida(500, 200, 0, 0, 1000, 500) is None)


# -- Win32 ------------------------------------------------------------------


def teste_injecao() -> None:
    print("injecao de mouse (SendInput)")
    x0, y0, largura, altura = ew.geometria_virtual()
    injetor = ew.Injetor()
    origem = ew.posicao_cursor()
    if not ew.user32.SetCursorPos(*origem):
        print("  PULADO: este desktop nao aceita injecao de input (tela "
              "bloqueada, sessao remota ou desktop nao interativo).")
        return
    for ax, ay in ((300, 300), (x0 + largura - 1, y0 + altura - 1)):
        injetor.mover_para(ax, ay)
        time.sleep(0.1)
        obtido = ew.posicao_cursor()
        checar(f"mover_para({ax},{ay})",
               abs(obtido[0] - ax) <= 1 and abs(obtido[1] - ay) <= 1, str(obtido))
    injetor.mover_para(*origem)


def teste_shift_direito() -> None:
    """Regressao: o Shift direito nao funcionava no PC comandado.

    O hook de baixo nivel entrega o Shift direito com LLKHF_EXTENDED ligado, e o
    injetor repassava o flag adiante. So' que `E0 36` NAO e' o Shift direito: e'
    o "fake shift" que o Windows fabrica em volta das teclas do teclado
    numerico. O outro PC recebia um evento que o Windows descarta em silencio.
    O Shift esquerdo escapava porque o scancode dele (0x2A) chega sem o flag.

    Nao injeta nada: inspeciona o INPUT montado. Assim vale tambem em desktop
    que nao aceita injecao -- que e' justamente onde o bug passou despercebido.
    """
    print("Shift direito nao pode virar E0 36")
    injetor = ew.Injetor()
    enviados: list = []
    injetor._enviar = lambda *entradas: enviados.extend(entradas)

    def flags(vk: int, scan: int, ext: bool, pressionar: bool = True) -> int:
        enviados.clear()
        injetor.tecla(vk, scan, ext, pressionar)
        return enviados[0].ki.dwFlags

    checar("Shift direito perde a estendida (o hook diz True)",
           not flags(0xA1, 0x36, True) & ew.KEYEVENTF_EXTENDEDKEY)
    checar("Shift direito continua indo por scancode",
           bool(flags(0xA1, 0x36, True) & ew.KEYEVENTF_SCANCODE))
    checar("keyup do Shift direito tambem perde a estendida",
           not flags(0xA1, 0x36, True, False) & ew.KEYEVENTF_EXTENDEDKEY
           and bool(flags(0xA1, 0x36, True, False) & ew.KEYEVENTF_KEYUP))
    # Ctrl e Alt direitos sao o contraste: neles o prefixo E0 E' a tecla certa,
    # entao uma "correcao" que zerasse a estendida para todo mundo os quebraria.
    checar("Ctrl direito mantem a estendida (E0 1D e' a tecla)",
           bool(flags(0xA3, 0x1D, True) & ew.KEYEVENTF_EXTENDEDKEY))
    checar("Alt direito mantem a estendida (E0 38 e' a tecla)",
           bool(flags(0xA5, 0x38, True) & ew.KEYEVENTF_EXTENDEDKEY))
    checar("Shift esquerdo segue sem estendida",
           not flags(0xA0, 0x2A, False) & ew.KEYEVENTF_EXTENDEDKEY)


def teste_rede_mudou_de_ip() -> None:
    """Regressao: trocar de roteador (IP novo) deixava os dois lados surdos.

    O servidor seguia em LISTEN no IP que tinha sumido, e o cliente insistia no
    IP velho do layout mesmo com o servidor se anunciando no novo.
    """
    import descoberta
    import redes
    import servidor
    print("rede mudou de IP (roteador novo)")

    meu = next((p.ip for p in redes.listar()), "")
    sumiu = servidor.Servidor._escuta_sumiu
    checar("IP que nao existe mais e' percebido", sumiu("192.0.2.77"))
    checar("0.0.0.0 nunca 'some'", not sumiu("0.0.0.0"))
    if meu:
        checar("IP de uma placa desta maquina segue valido", not sumiu(meu))

    chave = descoberta.impressao_da_chave("k")
    anuncio = {"nome": "SRV", "papel": "servidor", "chave": chave,
               "ip": "10.9.9.9"}
    antes = descoberta._ativo
    descoberta._ativo = type("F", (), {"lista": lambda s: [anuncio]})()
    try:
        checar("acha o servidor pelo anuncio",
               descoberta.ip_do_servidor("SRV", chave) == "10.9.9.9")
        checar("anuncio com outra chave nao vale",
               descoberta.ip_do_servidor("SRV", "outra") == "")
        checar("servidor renomeado: o unico anunciando, com a mesma chave, vale",
               descoberta.ip_do_servidor("X", chave) == "10.9.9.9")
        descoberta._ativo = type("F", (), {"lista": lambda s: [
            anuncio, {**anuncio, "nome": "OUTRO", "ip": "10.8.8.8"}]})()
        checar("dois servidores e nenhum com o nome: nao adivinha",
               descoberta.ip_do_servidor("X", chave) == "")
        checar("dois servidores: o do nome certo ganha",
               descoberta.ip_do_servidor("OUTRO", chave) == "10.8.8.8")
        descoberta._ativo = type("F", (), {"lista": lambda s: [anuncio]})()

        tentativas: list = []

        def conectar(ip, porta, segredo, info):
            tentativas.append(ip)
            if ip != "10.9.9.9":
                raise TimeoutError("timed out")
            return object(), {}

        original = cliente.protocolo.conectar
        cliente.protocolo.conectar = conectar
        cli = cliente_falso([], [])
        cli.cfg = {"porta": 24810, "chave": "k"}
        cli.parar = threading.Event()
        cli.ultimo_erro = ""
        cli._avisar_uma_vez = lambda *a: None
        cli._atender = lambda conn: (cli.parar.set(), 0.0)[1]
        try:
            cli._laco()
        finally:
            cliente.protocolo.conectar = original
        checar("cliente tenta o IP do layout e depois o anunciado",
               tentativas == ["1", "10.9.9.9"], str(tentativas))
    finally:
        descoberta._ativo = antes


def teste_janela_sem_segundo_icone() -> None:
    """Regressao: a janela aberta pelo icone do agente virava um 2o icone.

    Com o inicio automatico no ar, fechar a janela no X a recolhia para a
    bandeja com icone proprio, cinza (o motor dela fica parado). O usuario via
    dois programas abertos (06/11/2026).
    """
    import interface
    import motor
    print("janela com o agente no ar fecha de verdade")
    nome = r"Local\MultiPCKVM-teste-" + str(time.time_ns())
    checar("sem ninguem com a trava, nao ha' outro motor",
           not motor.outro_motor_no_ar(nome))
    dono = win32event_criar(nome)
    checar("com a trava tomada, ha' outro motor", motor.outro_motor_no_ar(nome))
    dono.Close()

    def fechar(outro: bool, ativo: bool = False) -> list:
        feito: list = []
        j = interface.Janela.__new__(interface.Janela)
        j.motor = type("M", (), {"ativo": lambda s: ativo,
                                 "parar": lambda s: feito.append("parar")})()
        j.var_bandeja = type("V", (), {"get": lambda s: True})()
        j._recolher_para_bandeja = lambda: feito.append("bandeja") or True
        j.destroy = lambda: feito.append("destroy")
        antes = (motor.outro_motor_no_ar, interface.servico.rodando)
        motor.outro_motor_no_ar = lambda: outro
        interface.servico.rodando = lambda: False
        try:
            j._ao_fechar()
        finally:
            motor.outro_motor_no_ar, interface.servico.rodando = antes
        return feito

    checar("agente no ar: o X fecha, sem icone novo",
           fechar(True) == ["parar", "destroy"], str(fechar(True)))
    checar("sem agente: o X segue recolhendo para a bandeja",
           fechar(False) == ["bandeja"], str(fechar(False)))
    checar("motor desta janela rodando: recolhe (nao derruba o KVM)",
           fechar(True, ativo=True) == ["bandeja"])


def teste_rede_com_nome_repetido() -> None:
    """Regressao (01/12/2026): a janela caiu com `Item PC-dir server already exists`.

    O farol separa por instancia: a janela e o agente do MESMO PC se anunciam com
    o mesmo nome. A arvore da rede usa o nome como iid, entao o 2o igual derrubava
    a janela inteira (TclError no _laco_rede)."""
    import interface
    print("janela: lista da rede com o mesmo nome duas vezes")

    def d(nome, ip, visto):
        return {"nome": nome, "ip": ip, "porta": 24810, "papel": "servidor",
                "chave": "abc", "ips": [ip], "versao": "2.9.0", "visto_em": visto}

    class Arvore:
        def __init__(self):
            self.linhas = {}

        def selection(self):
            return ()

        def get_children(self):
            return tuple(self.linhas)

        def delete(self, *iids):
            for i in iids:
                self.linhas.pop(i, None)

        def insert(self, pai, pos, iid=None, text="", values=()):
            if iid in self.linhas:  # o que o Tk faz
                raise RuntimeError(f"Item {iid} already exists")
            self.linhas[iid] = (text, values)

        def exists(self, iid):
            return iid in self.linhas

    class Var:
        def __init__(self, v=""):
            self.v = v

        def get(self):
            return self.v

        def set(self, v):
            self.v = v

    j = interface.Janela.__new__(interface.Janela)
    j.farol = type("F", (), {"lista": lambda s: [
        d("PC-dir server", "192.168.0.25", 10.0), d("PC-dir server", "192.168.0.99", 20.0),
        d("PC-esq", "192.168.0.26", 5.0)]})()
    j.arvore_rede = Arvore()
    j.var_chave, j.var_porta, j.var_rede = Var("segredo"), Var("24810"), Var()
    j._pc = lambda nome: None
    try:
        j._atualizar_rede()
        ok, erro = True, ""
    except Exception as exc:
        ok, erro = False, str(exc)
    checar("nome repetido nao derruba a janela", ok, erro)
    checar("uma linha por nome", sorted(j.arvore_rede.linhas) == ["PC-dir server", "PC-esq"],
           str(sorted(j.arvore_rede.linhas)))
    checar("fica o anuncio mais recente",
           j.arvore_rede.linhas.get("PC-dir server", ("", ()))[1][:1] == ("192.168.0.99",))
    checar("e o botao Adicionar enxerga o mesmo", j._achados["PC-dir server"]["ip"] == "192.168.0.99")


def teste_travamento() -> None:
    """O agente do ESQ trava por segundos sem deixar rastro (6 vezes, 28/11 a 01/12/2026).
    `travamento.py` grava a pilha de todas as threads quando o processo para -- testado
    num processo de verdade, porque o faulthandler e' do processo."""
    import subprocess
    import tempfile
    print("travamento: pilhas quando o processo para")
    raiz = str(pathlib.Path(__file__).resolve().parent)
    roteiro = (
        "import sys, time\n"
        "sys.path.insert(0, sys.argv[1])\n"
        "import travamento\n"
        "ok = travamento.ativar(pathlib_Path(sys.argv[2]), limite=1.0, batida=0.2)\n"
        "assert ok\n"
        "modo = sys.argv[3]\n"
        "if modo == 'parado':\n"
        "    travamento._batendo.clear()  # a batida de vida para: o processo 'travou'\n"
        "elif modo == 'registrar':\n"
        "    travamento.registrar_pilhas('servidor sem sinal de teste')\n"
        "time.sleep(3.0)\n"
    ).replace("pathlib_Path", "__import__('pathlib').Path")

    def rodar(modo: str) -> str:
        with tempfile.TemporaryDirectory() as pasta:
            alvo = pathlib.Path(pasta) / "agente-travou.log"
            r = subprocess.run([sys.executable, "-c", roteiro, raiz, str(alvo), modo],
                               capture_output=True, text=True, timeout=60)
            if r.returncode != 0:
                return "ERRO " + r.stderr[-400:]
            return alvo.read_text(encoding="utf-8", errors="replace")

    saudavel = rodar("saudavel")
    checar("processo saudavel: so' o cabecalho, nenhuma pilha", "agente no ar" in saudavel
           and "Timeout" not in saudavel and "Thread" not in saudavel, saudavel[-300:])
    parado = rodar("parado")
    checar("processo parado: as pilhas saem sozinhas", "Timeout" in parado and "<module>" in parado,
           parado[-300:])
    checar("com o nome da thread que estava no sleep", "time.sleep" in parado or "sleep" in parado
           or "<module>" in parado)
    reg = rodar("registrar")
    checar("registrar_pilhas grava motivo e pilha na hora",
           "servidor sem sinal de teste" in reg and "<module>" in reg, reg[-300:])
    # sem ativar, registrar_pilhas e' inofensivo
    import travamento
    travamento.parar()
    try:
        travamento.registrar_pilhas("nada")
        ok = True
    except Exception:
        ok = False
    checar("sem a vigia ligada nao faz nada nem levanta", ok)
    checar("arquivo impossivel de abrir nao derruba o agente",
           travamento.ativar(pathlib.Path(r"Z:\\nao\\existe\\x.log")) is False)


def teste_audio() -> None:
    """Audio entre PCs: pacote cifrado, UDP de verdade, sem placa de som."""
    import socket as so
    import audio
    print("audio: pacote, fonte e ouvinte")

    chave = audio.chave_do_audio("segredo")
    pcm = bytes(range(256)) * 4
    pacote = audio.empacotar(chave, b"\x01\x02\x03\x04", 7, "PC-esq", 48000, 2, pcm)
    volta = audio.desempacotar(chave, pacote)
    checar("pacote cifrado volta inteiro",
           volta == (b"\x01\x02\x03\x04", 7, "PC-esq", 48000, 2, pcm))
    checar("o som nao aparece em claro no pacote", pcm[:64] not in pacote)
    checar("chave errada e' recusada",
           audio.desempacotar(audio.chave_do_audio("outra"), pacote) is None)
    adulterado = bytearray(pacote)
    adulterado[-1] ^= 1
    checar("pacote adulterado e' recusado",
           audio.desempacotar(chave, bytes(adulterado)) is None)
    cab_trocado = bytearray(pacote)
    cab_trocado[11] ^= 1  # a sequencia faz parte do que e' autenticado
    checar("sequencia trocada e' recusada",
           audio.desempacotar(chave, bytes(cab_trocado)) is None)
    checar("lixo curto nao derruba", audio.desempacotar(chave, b"x") is None)
    checar("cabe no MTU",
           len(audio.empacotar(chave, b"abcd", 1, "DESKTOP-FS65BNN", 48000, 2,
                               bytes(audio.PCM_POR_PACOTE))) < 1400)

    # -- ida e volta por UDP real, com captura e saida de mentira --------------
    class CapturaFalsa:
        instancias: list = []

        def __init__(self, ao_receber):
            self.ao_receber, self.taxa, self.canais = ao_receber, 48000, 2
            self.parada = False
            CapturaFalsa.instancias.append(self)

        def parar(self):
            self.parada = True

    saidas: dict = {}

    class SaidaFalsa:
        def __init__(self, taxa, canais, puxar):
            self.taxa, self.canais, self.puxar = taxa, canais, puxar
            self.parada = False
            saidas[len(saidas)] = self

        def parar(self):
            self.parada = True

    livre = so.socket(so.AF_INET, so.SOCK_DGRAM)
    livre.bind(("127.0.0.1", 0))
    porta = livre.getsockname()[1]
    livre.close()

    ouvinte = audio.Ouvinte("segredo", abrir_saida=SaidaFalsa, porta=porta)
    fonte = audio.Fonte("segredo", "PC-esq", abrir_captura=CapturaFalsa)
    try:
        checar("sem destino, nao captura", not fonte.ativa())
        ouvinte.definir({"PC-esq"})
        fonte.definir_destinos([("127.0.0.1", porta)])
        checar("com destino, captura", fonte.ativa() and len(CapturaFalsa.instancias) == 1)

        som = bytes((i * 7) % 256 for i in range(40000))  # 40000 = multiplo de 4
        for i in range(0, len(som), 3840):  # blocos de 20 ms, como o WASAPI
            CapturaFalsa.instancias[0].ao_receber(som[i:i + 3840])
        t0 = time.monotonic()
        while time.monotonic() - t0 < 3 and not saidas:
            time.sleep(0.02)
        time.sleep(0.4)
        checar("o ouvinte abriu uma saida para a fonte", len(saidas) == 1)
        recebido = b""
        if saidas:
            s = saidas[0]
            checar("no formato da fonte", (s.taxa, s.canais) == (48000, 2))
            for _ in range(200):
                bloco = s.puxar(960)
                if bloco == bytes(960):
                    break
                recebido += bloco
        checar("o que tocou e' o que a fonte capturou, na ordem",
               len(recebido) > 8000 and som.startswith(recebido),
               f"{len(recebido)} bytes")

        # quem ouve esvaziou o buffer: falta de dado e' silencio, nao erro
        checar("buffer vazio toca silencio do tamanho pedido",
               saidas[0].puxar(1920) == bytes(1920))

        # repetido e' descartado
        antes = ouvinte.descartados
        ouvinte._tratar(audio.empacotar(audio.chave_do_audio("segredo"),
                                        CapturaFalsa and ouvinte._canais and
                                        next(iter(ouvinte._canais)), 0, "PC-esq",
                                        48000, 2, bytes(480)), time.monotonic())
        checar("pacote velho/repetido e' descartado", ouvinte.descartados == antes + 1)

        # fonte nao pedida e' ignorada
        intruso = audio.empacotar(audio.chave_do_audio("segredo"), b"zzzz", 1,
                                  "OUTRO-PC", 48000, 2, bytes(480))
        ouvinte._tratar(intruso, time.monotonic())
        checar("fonte que ninguem pediu nao abre saida", len(saidas) == 1)

        # 'todos': uma saida por fonte
        ouvinte.definir({"PC-esq", "OUTRO-PC"})
        ouvinte._tratar(intruso, time.monotonic())
        checar("com as duas pedidas, uma saida para cada", len(saidas) == 2)

        # deixar de pedir uma fonte fecha a saida dela
        ouvinte.definir({"PC-esq"})
        checar("fonte que deixou de ser pedida tem a saida fechada",
               saidas[1].parada and not saidas[0].parada)

        fonte.definir_destinos([])
        checar("sem destino, a captura para",
               not fonte.ativa() and CapturaFalsa.instancias[0].parada)
    finally:
        fonte.parar()
        ouvinte.parar()
    checar("parar o ouvinte fecha todas as saidas", all(s.parada for s in saidas.values()))

    # volume
    canal = audio._Canal("x", 48000, 2, SaidaFalsa, lambda: 0.5)
    canal.empurrar(bytes([0, 64] * 6000))  # amostras 0x4000 = 16384
    meio = canal._puxar(8)
    checar("volume 50% pela metade", meio[:2] == (8192).to_bytes(2, "little", signed=True),
           str(meio[:2]))

    # a captura que falha nao derruba quem chama
    def quebra(_cb):
        raise OSError("sem dispositivo")
    f2 = audio.Fonte("s", "A", abrir_captura=quebra)
    f2.definir_destinos([("127.0.0.1", 9)])
    checar("captura que falha nao levanta e fica inativa", not f2.ativa())


def teste_switch_externo_do_hyperv() -> None:
    """Regressao: PC com a placa presa a um switch externo do Hyper-V ficava
    com "nenhuma placa de rede ativa" (22/11/2026)."""
    import redes
    print("Hyper-V: o switch externo e' a rede do PC")

    def placa(ip, nome, desc, virtual, externa, indice):
        return redes.Placa(ip, 24, nome, desc, "cabo", virtual, indice, externa)

    ext = placa("192.168.0.25", "vEthernet (SOCLITE-LAN)",
                "Hyper-V Virtual Ethernet Adapter #2", True, True, 40)
    nat = placa("172.31.96.1", "vEthernet (Default Switch)",
                "Hyper-V Virtual Ethernet Adapter", True, False, 21)
    cabo = placa("192.168.0.30", "Ethernet", "Realtek PCIe GBE", False, False, 5)
    vpn = placa("10.8.0.6", "OpenVPN TAP-Windows6", "TAP-Windows Adapter V9",
                True, False, 9)

    checar("so' o switch externo: ele e' a rede",
           redes.so_as_reais([ext, nat]) == [ext])
    checar("o switch interno (Default Switch/WSL) nunca entra",
           nat not in redes.so_as_reais([ext, nat, cabo], saida=40))
    checar("com placa real E o switch fora da saida padrao, so' a real",
           redes.so_as_reais([ext, cabo], saida=5) == [cabo])
    checar("com placa real e o switch sendo a saida padrao, entram as duas",
           redes.so_as_reais([ext, cabo], saida=40) == [cabo, ext])
    checar("VPN continua de fora", redes.so_as_reais([ext, vpn]) == [ext])
    checar("APIPA continua de fora",
           redes.so_as_reais([placa("169.254.1.1", "vEthernet (X)",
                                    "Hyper-V Virtual Ethernet Adapter",
                                    True, True, 3)]) == [])
    checar("so' VPN e switch interno: nada real", redes.so_as_reais([vpn, nat]) == [])
    checar("deteccao pelo nome",
           redes._hyperv_externo(6, "Hyper-V Virtual Ethernet Adapter #2",
                                 "vEthernet (SOCLITE-LAN)")
           and not redes._hyperv_externo(6, "Hyper-V Virtual Ethernet Adapter",
                                         "vEthernet (Default Switch)")
           and not redes._hyperv_externo(6, "Realtek PCIe GBE", "Ethernet"))


def teste_audio_roteamento() -> None:
    """O servidor diz a cada fonte para quem mandar o som; so' quando muda."""
    import audio
    import servidor as srvmod
    print("audio: o servidor encaminha os pedidos")

    class Conn:
        def __init__(self):
            self.msgs = []

        def enviar(self, m):
            self.msgs.append(m)

    class AudioFalso:
        def __init__(self):
            self.destinos, self.ouvindo = None, None

        def enviar_para(self, d):
            self.destinos = list(d)

        def ouvir(self, f):
            self.ouvindo = set(f)

    srv = object.__new__(srvmod.Servidor)
    srv.eu = "DIR"
    srv.layout = lay.Layout([lay.PC("DIR", "10.0.0.2", 2, 1, True),
                             lay.PC("ESQ", "10.0.0.1", 1, 1),
                             lay.PC("TRAS", "10.0.0.3", 3, 1)])
    srv.audio = AudioFalso()
    srv.audio_pedidos, srv._audio_enviado = {}, {}
    srv.ips_clientes = {"ESQ": "10.0.0.1", "TRAS": "10.0.0.3"}
    srv._lock = threading.Lock()
    esq, tras = Conn(), Conn()
    srv.clientes = {"ESQ": esq, "TRAS": tras}

    # o cliente ESQ quer ouvir o servidor (DIR) e o TRAS
    srv._tratar_pedido = None
    srv.ultimo_pong = {}
    srv._tratar("ESQ", {"t": "audio", "fontes": ["DIR", "TRAS"]})
    checar("o servidor passa a mandar o som dele ao ESQ",
           srv.audio.destinos == [["10.0.0.1", audio.PORTA]], str(srv.audio.destinos))
    checar("o TRAS e' avisado de que o ESQ o ouve",
           tras.msgs == [{"t": "audio_envia", "destinos": [["10.0.0.1", audio.PORTA]]}],
           str(tras.msgs))
    checar("o ESQ (que so' ouve) nao recebe ordem de mandar",
           esq.msgs == [{"t": "audio_envia", "destinos": []}] or esq.msgs == [])

    n = len(tras.msgs)
    srv._tratar("ESQ", {"t": "audio", "fontes": ["DIR", "TRAS"]})
    checar("pedido repetido nao gera mensagem nova", len(tras.msgs) == n)

    # o servidor tambem ouve o TRAS: o TRAS passa a mandar para os dois
    srv.audio_pedidos["DIR"] = {"TRAS"}
    srv._refazer_audio()
    checar("com dois ouvintes, a fonte manda para os dois",
           tras.msgs[-1]["destinos"] == [["10.0.0.1", audio.PORTA],
                                         ["10.0.0.2", audio.PORTA]],
           str(tras.msgs[-1]))

    # o ESQ cai: ninguem mais manda som para ele
    srv.audio_pedidos.pop("ESQ")
    srv._refazer_audio()
    checar("quem caiu deixa de receber o som",
           srv.audio.destinos == [] and
           tras.msgs[-1]["destinos"] == [["10.0.0.2", audio.PORTA]])

    # uma fonte desconectada nao quebra nada, e volta a ser avisada ao entrar
    del srv.clientes["TRAS"]
    srv._refazer_audio()
    checar("fonte desconectada nao levanta e fica sem registro",
           "TRAS" not in srv._audio_enviado)
    srv.clientes["TRAS"] = tras
    antes = len(tras.msgs)
    srv._refazer_audio()
    checar("ao reconectar, a fonte recebe o pedido de novo (mensagem nova)",
           len(tras.msgs) == antes + 1
           and tras.msgs[-1]["destinos"] == [["10.0.0.2", audio.PORTA]])


def teste_politica_da_troca() -> None:
    """As regras do Mouse sem Fronteiras: cantos, Shift/Ctrl, tela cheia, ligar
    e desligar, dar a volta, atalhos de acao e o modo varios PCs."""
    import servidor as srvmod
    print("politica da troca de PC")

    # -- a regra em si ---------------------------------------------------------
    p = pol.Politica()
    checar("padrao: troca livre", p.decidir("direita", 0.5) == "")
    p.atualizar({"troca_ligada": False})
    checar("troca desligada bloqueia", "desligada" in p.decidir("direita", 0.5))
    p = pol.Politica.de_dict({"bloquear_cantos": True})
    checar("canto de cima bloqueia", p.decidir("direita", 0.02) != "")
    checar("canto de baixo bloqueia", p.decidir("direita", 0.97) != "")
    checar("meio da borda passa", p.decidir("direita", 0.5) == "")
    p = pol.Politica.de_dict({"modificador": "shift"})
    checar("sem Shift apertado nao troca", p.decidir("direita", 0.5, mods=set()) != "")
    checar("com Shift troca", p.decidir("direita", 0.5, mods={"shift"}) == "")
    checar("Ctrl nao vale por Shift", p.decidir("direita", 0.5, mods={"ctrl"}) != "")
    p = pol.Politica.de_dict({"ignorar_tela_cheia": True,
                              "liberados": "MSTSC.exe; vmconnect.exe"})
    checar("app em tela cheia bloqueia",
           "tela cheia" in p.decidir("direita", 0.5, True, "jogo.exe"))
    checar("lista de liberados aceita texto e ignora maiuscula",
           p.decidir("direita", 0.5, True, "mstsc.exe") == "")
    checar("sem tela cheia passa", p.decidir("direita", 0.5, False, "") == "")
    p = pol.Politica.de_dict({"modificador": "alt", "compartilhar_clipboard": 0})
    checar("modificador invalido vira 'nenhum'", p.modificador == "nenhum")
    checar("o que vai aos clientes nao leva as opcoes so' do servidor",
           "so_mesma_subrede" not in p.para_clientes()
           and "desenhar_cursor" not in p.para_clientes()
           and "bloquear_cantos" in p.para_clientes())

    # -- atalhos de acao -------------------------------------------------------
    t = [0.0]
    a = pol.Atalhos(lambda: t[0])
    M, L = 0x4D, 0x4C
    checar("Ctrl+Alt+M liga/desliga a troca", a.detectar(M, True, True, True, False) == "alternar_troca")
    checar("sem Alt nao e' atalho", a.detectar(M, True, True, False, False) is None)
    checar("com Shift nao e' atalho (colide com o panico)",
           a.detectar(M, True, True, True, True) is None)
    checar("soltar a tecla nao dispara", a.detectar(M, False, True, True, False) is None)
    checar("Ctrl+Alt+L uma vez nao bloqueia", a.detectar(L, True, True, True, False) is None)
    t[0] = 1.0
    checar("a segunda em 1,5 s bloqueia todos", a.detectar(L, True, True, True, False) == "bloquear_todos")
    t[0] = 1.2
    checar("e zera: a terceira e' uma primeira", a.detectar(L, True, True, True, False) is None)
    t[0] = 9.0
    checar("segunda tarde demais nao conta", a.detectar(L, True, True, True, False) is None)

    # -- letras dos atalhos configuraveis --------------------------------------
    checar("padrao: M K R L", pol.Politica().teclas == pol.TECLAS_PADRAO)
    p = pol.Politica.de_dict({"teclas": {"alternar_troca": "j", "reconectar": " u "}})
    checar("a letra vira maiuscula e perde espacos",
           p.letra_de("alternar_troca") == "J" and p.letra_de("reconectar") == "U")
    checar("o que nao foi dito fica no padrao", p.letra_de("varias_maquinas") == "K")
    checar("letra invalida (numero, duas letras) volta ao padrao",
           pol.normalizar_teclas({"alternar_troca": "7", "reconectar": "ab"})
           == pol.TECLAS_PADRAO)
    checar("vazia desliga so' aquela acao",
           pol.normalizar_teclas({"varias_maquinas": ""})["varias_maquinas"] == ""
           and pol.normalizar_teclas({"varias_maquinas": ""})["alternar_troca"] == "M")
    rep = pol.normalizar_teclas({"alternar_troca": "x", "varias_maquinas": "x"})
    checar("letra repetida: a primeira fica, a segunda e' desligada",
           rep["alternar_troca"] == "X" and rep["varias_maquinas"] == "")
    checar("lixo que nao e' dict vira o padrao", pol.normalizar_teclas("abc") == pol.TECLAS_PADRAO
           and pol.normalizar_teclas(None) == pol.TECLAS_PADRAO)
    checar("o mapa troca a letra: J agora e' 'alternar_troca' e M nao e' mais nada",
           pol.Politica.de_dict({"teclas": {"alternar_troca": "J"}}).mapa_de_atalhos()
           [ord("J")] == "alternar_troca"
           and ord("M") not in pol.Politica.de_dict(
               {"teclas": {"alternar_troca": "J"}}).mapa_de_atalhos())
    checar("as letras vao aos clientes", "teclas" in pol.Politica().para_clientes())
    t2 = [0.0]
    a2 = pol.Atalhos(lambda: t2[0])
    mapa = pol.Politica.de_dict({"teclas": {"alternar_troca": "J"}}).mapa_de_atalhos()
    checar("Ctrl+Alt+J dispara com o mapa novo",
           a2.detectar(ord("J"), True, True, True, False, mapa) == "alternar_troca")
    checar("e Ctrl+Alt+M deixou de disparar",
           a2.detectar(ord("M"), True, True, True, False, mapa) is None)

    # -- no controle do servidor ----------------------------------------------
    borda.ew.mover_cursor = lambda x, y: None
    modificadores_reais = borda.ew.modificadores_apertados
    mod_real = borda.ew.modificador_pressionado
    enviados: list = []
    lo = lay.Layout([lay.PC("SRV", "2", 2, 1, True), lay.PC("ESQ", "1", 1, 1),
                     lay.PC("DIR", "3", 3, 1)])

    def novo(**opcoes):
        enviados.clear()
        c = borda.Controle(lo, "SRV", lambda d, m: enviados.append((d, m)))
        c.conectados.update({"ESQ", "DIR"})
        c.politica.atualizar(opcoes)
        c.cheia_local = lambda: (False, "")
        return c

    def encosta(c, lado="esquerda", alto=0.5):
        y = c.y0 + int(c.altura * alto)
        x = c.x0 if lado == "esquerda" else c.x0 + c.largura - 1
        return c.tratar({"t": "mv", "pos": (x, y)})

    try:
        c = novo()
        encosta(c)
        checar("sem regra: cruza como sempre", c.atual == "ESQ")
        c = novo(bloquear_cantos=True)
        r = encosta(c, alto=0.01)
        checar("canto bloqueado: nao troca e o mouse segue livre",
               c.atual == "SRV" and r is False)
        encosta(c, alto=0.5)
        checar("fora do canto, troca", c.atual == "ESQ")
        c = novo(troca_ligada=False)
        encosta(c)
        checar("troca desligada: nao cruza", c.atual == "SRV")
        c = novo(modificador="shift")
        borda.ew.modificadores_apertados = lambda: set()
        encosta(c)
        checar("Mouse Facil: sem Shift nao cruza", c.atual == "SRV")
        borda.ew.modificadores_apertados = lambda: {"shift"}
        encosta(c)
        checar("Mouse Facil: com Shift cruza", c.atual == "ESQ")
        c = novo(ignorar_tela_cheia=True)
        c.cheia_local = lambda: (True, "jogo.exe")
        encosta(c)
        checar("tela cheia: nao cruza", c.atual == "SRV")
        c = novo(ignorar_tela_cheia=True, liberados=["jogo.exe"])
        c.cheia_local = lambda: (True, "jogo.exe")
        encosta(c)
        checar("app liberado em tela cheia: cruza", c.atual == "ESQ")

        # dar a volta: SRV esta' no meio; a ponta e' o DIR
        c = novo()
        encosta(c, "direita")
        checar("sem volta, a borda do meio vai para o vizinho", c.atual == "DIR")
        lo2 = lay.Layout([lay.PC("SRV", "2", 2, 1, True), lay.PC("ESQ", "1", 1, 1)])
        c = borda.Controle(lo2, "SRV", lambda d, m: enviados.append((d, m)))
        c.conectados.add("ESQ")
        encosta(c, "direita")
        checar("sem volta, a borda da ponta nao leva a lugar nenhum", c.atual == "SRV")
        c.politica.atualizar({"dar_a_volta": True})
        encosta(c, "direita")
        checar("com volta, a ponta leva ao outro extremo da fila", c.atual == "ESQ")

        # pedido de comando de um cliente
        c = novo(bloquear_cantos=True)
        c.pedir_comando("ESQ", "direita", 0.01)
        checar("cliente pedindo no canto: negado, sem texto",
               enviados == [("ESQ", {"t": "comando", "ok": False, "motivo": ""})],
               str(enviados))
        enviados.clear()
        c.pedir_comando("ESQ", "direita", 0.5)
        checar("cliente pedindo no meio: concedido",
               ("ESQ", {"t": "comando", "ok": True}) in enviados)
        c = novo(ignorar_tela_cheia=True)
        c.pedir_comando("ESQ", "direita", 0.5, True, "jogo.exe")
        checar("cliente com app em tela cheia: negado",
               ("ESQ", {"t": "comando", "ok": False, "motivo": ""}) in enviados)

        # saida de um cliente que tem o cursor
        c = novo(bloquear_cantos=True)
        c.atual = "ESQ"
        enviados.clear()
        c.saiu_do_cliente("ESQ", "direita", 0.01)
        checar("saida pelo canto: o cliente recebe 'entrar' (fica encostado)",
               enviados == [("ESQ", {"t": "entrar", "de": "direita", "rel": 0.01})],
               str(enviados))

        # atalho de acao: engolido e entregue a quem executa
        borda.ew.modificador_pressionado = lambda vk: vk in (borda.ew.VK_CONTROL,
                                                           borda.ew.VK_MENU)
        c = novo()
        acoes: list = []
        c.acao = acoes.append
        tecla = {"t": "key", "vk": 0x4D, "sc": 50, "ext": False, "down": True}
        r1 = c.tratar(dict(tecla))
        r2 = c.tratar({**tecla, "down": False})
        checar("Ctrl+Alt+M: engolido e vira a acao",
               r1 is True and acoes == ["alternar_troca"], str(acoes))
        checar("o keyup do atalho tambem e' engolido", r2 is True)
        c.politica.atualizar({"atalhos": False})
        acoes.clear()
        checar("com os atalhos desligados, passa para o programa",
               c.tratar(dict(tecla)) is False and acoes == [])
        c.politica.atualizar({"atalhos": True, "teclas": {"alternar_troca": "J"}})
        r_m = c.tratar(dict(tecla))              # M: ja' nao e' atalho
        r_j = c.tratar({**tecla, "vk": 0x4A})    # J: agora e'
        checar("trocando a letra, o servidor atende a nova e ignora a antiga",
               r_m is False and r_j is True and acoes == ["alternar_troca"], str(acoes))
        borda.ew.modificador_pressionado = mod_real

        # modo varios PCs
        c = novo()
        checar("liga o modo varios PCs", c.alternar_multi() is True)
        checar("cada cliente entra no modo remoto",
               {d for d, m in enviados if m["t"] == "entrar"} == {"ESQ", "DIR"})
        enviados.clear()
        r = c.tratar({"t": "key", "vk": 0x41, "sc": 30, "ext": False, "down": True})
        checar("a tecla fica neste PC (nao e' engolida)", r is False)
        checar("e vai copiada para todos os outros",
               {d for d, m in enviados if m["t"] == "key"} == {"ESQ", "DIR"})
        enviados.clear()
        c.delta_bruto(5, -2)
        checar("o movimento relativo tambem vai a todos",
               sorted(d for d, m in enviados if m["t"] == "mv") == ["DIR", "ESQ"])
        enviados.clear()
        encosta(c)
        checar("em modo varios PCs a borda nao troca", c.atual == "SRV")
        c.saiu_do_cliente("ESQ", "esquerda", 0.5)
        checar("e o cursor de cada cliente nao sai",
               enviados == [("ESQ", {"t": "entrar", "de": "esquerda", "rel": 0.5})])
        enviados.clear()
        c.cliente_novo("DIR")
        checar("PC que entra com o modo ligado tambem entra nele",
               enviados == [("DIR", {"t": "entrar", "de": "centro", "rel": 0.5})])
        enviados.clear()
        checar("desliga", c.alternar_multi() is False)
        checar("e solta todos os clientes",
               {d for d, m in enviados if m["t"] == "soltar"} == {"ESQ", "DIR"})
        c = novo()
        c.conectados.clear()
        checar("sem PC conectado, nao liga", c.alternar_multi() is None)
        c = novo()
        c.alternar_multi()
        c.largar("teste")
        checar("o panico tira do modo varios PCs", c.multi is False)
        c = novo()
        c.alternar_multi()
        c.cliente_caiu("ESQ")
        checar("com um cliente restante, continua", c.multi is True)
        c.cliente_caiu("DIR")
        checar("sem nenhum cliente, desliga", c.multi is False)
    finally:
        borda.ew.modificadores_apertados = modificadores_reais
        borda.ew.modificador_pressionado = mod_real

    # -- o servidor executa as acoes -------------------------------------------
    srv = object.__new__(srvmod.Servidor)
    srv.eu = "SRV"
    srv.politica = pol.Politica()
    srv.sinc = None
    difundidos: list = []
    srv.difundir = lambda msg, excluir="": difundidos.append(msg)
    avisos: list = []
    srv.avisar = avisos.append
    srv.controle = borda.Controle(lo, "SRV", lambda d, m: None)
    srv.controle.conectados.update({"ESQ"})
    bloqueios: list = []
    bloqueio_real = srvmod.ew.bloquear_estacao
    srvmod.ew.bloquear_estacao = lambda: bloqueios.append(1) or True
    try:
        srv.executar_acao("alternar_troca")
        checar("Ctrl+Alt+M desliga a troca e avisa os clientes",
               srv.politica.troca_ligada is False
               and difundidos[-1]["t"] == "opcoes"
               and difundidos[-1]["opcoes"]["troca_ligada"] is False, str(difundidos))
        checar("e mostra um aviso na bandeja", "DESLIGADA" in avisos[-1], str(avisos))
        srv.executar_acao("alternar_troca", "ESQ")
        checar("de novo, liga (pedido por um cliente)", srv.politica.troca_ligada is True)
        difundidos.clear()
        srv.executar_acao("reconectar")
        checar("reconectar manda todos os clientes reconectarem",
               difundidos == [{"t": "reconectar"}], str(difundidos))
        srv.executar_acao("bloquear_todos")
        checar("bloquear todos: manda aos clientes e bloqueia este PC por ultimo",
               difundidos[-1] == {"t": "bloquear"} and bloqueios == [1])
        srv.executar_acao("varias_maquinas", "ESQ")
        checar("modo varios PCs so' pelo teclado do servidor",
               srv.controle.multi is False)
        srv.executar_acao("varias_maquinas")
        checar("e liga pelo do servidor", srv.controle.multi is True)
        srv.politica.atualizar({"avisos_na_bandeja": False})
        avisos.clear()
        srv.executar_acao("alternar_troca")
        checar("avisos da bandeja desligaveis", avisos == [])
    finally:
        srvmod.ew.bloquear_estacao = bloqueio_real

    # -- seguranca opcional ----------------------------------------------------
    resolver_ok = lambda ip: ("pc-esq.casa.lan", [], [ip])
    checar("DNS reverso confere pelo primeiro rotulo, sem maiuscula",
           srvmod.dns_reverso_confere("10.0.0.1", "PC-esq", resolver_ok) == "confere")
    checar("DNS reverso de outro nome e' 'diferente' (so' isto recusa)",
           srvmod.dns_reverso_confere("10.0.0.1", "PC-dir", resolver_ok) == "diferente")
    checar("o nome de rede que o cliente informa tambem vale (BIAZIN-PC-ESQ != PC-esq)",
           srvmod.dns_reverso_confere("10.0.0.1", "PC-esq", lambda ip: ("biazin-pc-esq.lan", [], [ip]),
                                      host="BIAZIN-PC-ESQ") == "confere"
           and srvmod.dns_reverso_confere("10.0.0.1", "PC-esq",
                                          lambda ip: ("biazin-pc-esq.lan", [], [ip])) == "diferente")

    def sem_dns(ip):
        raise OSError("sem reverso")

    checar("sem DNS reverso: 'sem resposta' (aceita; recusar trancou a esquerda em 28/11)",
           srvmod.dns_reverso_confere("10.0.0.1", "PC-esq", sem_dns) == "sem resposta")

    def lento(ip):
        time.sleep(1.0)
        return ("pc-esq", [], [ip])

    t0 = time.monotonic()
    checar("DNS lento estoura o prazo e fica 'sem resposta'",
           srvmod.dns_reverso_confere("10.0.0.1", "PC-esq", lento, prazo=0.2) == "sem resposta"
           and time.monotonic() - t0 < 0.9)
    class SockFalso:
        def __init__(self, ip):
            self.ip = ip

        def getsockname(self):
            return (self.ip, 24810)

    base = [{"nome": "PC-dir server", "ip": "192.168.0.25", "servidor": True},
            {"nome": "PC-esq", "ip": "192.168.0.6", "servidor": False}]
    novo = srvmod.layout_para_cliente(base, "PC-dir server", SockFalso("192.168.0.12"))
    checar("o layout enviado traz o IP pelo qual o cliente chegou (DHCP mudou o do servidor)",
           novo[0]["ip"] == "192.168.0.12" and novo[1]["ip"] == "192.168.0.6"
           and base[0]["ip"] == "192.168.0.25")
    checar("IP igual ou loopback: layout intacto",
           srvmod.layout_para_cliente(base, "PC-dir server", SockFalso("192.168.0.25")) == base
           and srvmod.layout_para_cliente(base, "PC-dir server", SockFalso("127.0.0.1")) == base)

    chamadas = []

    def mudo_contado(ip):
        chamadas.append(ip)
        raise OSError("sem reverso")

    srvmod._dns_cache.clear()
    relogio = [1000.0]
    v1 = srvmod.dns_reverso_com_cache("10.0.0.9", "PC-esq", resolver=mudo_contado,
                                      agora=lambda: relogio[0])
    v2 = srvmod.dns_reverso_com_cache("10.0.0.9", "PC-esq", resolver=mudo_contado,
                                      agora=lambda: relogio[0] + 5)
    checar("DNS reverso mudo so' e' consultado 1x (reconexao nao espera 3 s de novo)",
           v1 == v2 == "sem resposta" and len(chamadas) == 1)
    srvmod.dns_reverso_com_cache("10.0.0.9", "PC-esq", resolver=mudo_contado,
                                 agora=lambda: relogio[0] + srvmod.DNS_CACHE_VALE + 1)
    checar("o veredito do DNS reverso vence depois do prazo e consulta de novo",
           len(chamadas) == 2)
    srvmod.dns_reverso_com_cache("10.0.0.8", "PC-dir", resolver=resolver_ok,
                                 agora=lambda: relogio[0])
    checar("'diferente' (recusa) nunca fica guardado",
           ("10.0.0.8", "pc-dir", "") not in srvmod._dns_cache)
    srvmod._dns_cache.clear()
    checar("IP de fora das sub-redes nao e' da mesma sub-rede",
           not srvmod.ip_na_mesma_subrede("8.8.8.8"))

    # -- no cliente ------------------------------------------------------------
    enviados.clear()
    cli = cliente_falso(enviados, [])
    cli.conectado = True
    x, ycentro = cli.x0 + cli.largura - 1, cli.y0 + cli.altura // 2
    cli.comando._pedido_em, cli.comando._liberado_em = 0.0, 0.0
    cli.comando._talvez_pedir(x, ycentro)
    checar("cliente pede o comando no meio da borda",
           enviados and enviados[-1]["t"] == "assumir", str(enviados))
    enviados.clear()
    cli.comando._pedido_em = 0.0
    cli.politica.atualizar({"bloquear_cantos": True})
    cli.comando._talvez_pedir(x, cli.y0 + 2)
    checar("cliente no canto bloqueado nem pede (sem repetir a cada 0,5 s)",
           enviados == [], str(enviados))
    cli.politica.atualizar({"bloquear_cantos": False, "modificador": "ctrl"})
    mods_reais = cliente.ew.modificadores_apertados
    cliente.ew.modificadores_apertados = lambda: set()
    cli.comando._talvez_pedir(x, ycentro)
    checar("cliente sem Ctrl apertado nao pede", enviados == [], str(enviados))
    cliente.ew.modificadores_apertados = lambda: {"ctrl"}
    cli.comando._pedido_em = 0.0
    cli.comando._talvez_pedir(x, ycentro)
    cliente.ew.modificadores_apertados = mods_reais
    checar("com Ctrl apertado pede, e o pedido leva o teclado",
           enviados and enviados[-1].get("mods") == ["ctrl"], str(enviados))

    class ConnFalsa:
        fechada = ""

        def fechar(self, motivo=""):
            ConnFalsa.fechada = motivo

        def enviar(self, m):
            pass

    class SincFalso:
        compartilhar = True

    cli = cliente_falso([], [])
    cli._sinc, cli.conectado = SincFalso(), True
    cli.acordado = type("A", (), {"ligar": lambda s: None, "desligar": lambda s: None})()
    cli.aplicar_opcoes({"compartilhar_clipboard": False})
    checar("o cliente adota a opcao de area de transferencia do servidor",
           cli._sinc.compartilhar is False and cli.politica.compartilhar_clipboard is False)
    cli._aplicar(ConnFalsa(), None, {"t": "reconectar"})
    checar("'reconectar' do servidor fecha a conexao", "reconectar" in ConnFalsa.fechada)
    bloqueios.clear()
    real = cliente.ew.bloquear_estacao
    cliente.ew.bloquear_estacao = lambda: bloqueios.append(1) or True
    try:
        cli._aplicar(ConnFalsa(), None, {"t": "bloquear"})
    finally:
        cliente.ew.bloquear_estacao = real
    checar("'bloquear' do servidor bloqueia este PC", bloqueios == [1])
    cli._aplicar(ConnFalsa(), None, {"t": "opcoes", "opcoes": {"troca_ligada": False}})
    checar("mensagem 'opcoes' atualiza a regra", cli.politica.troca_ligada is False)

    # -- cursor desenhado em PC sem mouse --------------------------------------
    import cursor_virtual as cv
    desenhos: list = []
    cli = cliente_falso([], [])
    cli.injetor = type("I", (), {"mover_para": lambda s, x, y: None})()
    cli.cursor = type("C", (), {"mover": lambda s, x, y: desenhos.append((x, y))})()
    sem_mouse_real = cv.sem_mouse
    try:
        cv.sem_mouse = lambda: True
        cli._mover(5, 6)
        checar("opcao desligada: nada e' desenhado", desenhos == [])
        cli.politica.atualizar({"desenhar_cursor": True})
        cli._mover(7, 8)
        checar("opcao ligada e PC sem mouse: desenha onde o cursor foi",
               desenhos == [(7, 8)], str(desenhos))
        cv.sem_mouse = lambda: False
        cli._mover(9, 9)
        checar("PC com mouse: o cursor de verdade basta", desenhos == [(7, 8)])
    finally:
        cv.sem_mouse = sem_mouse_real
    pixels = cv.pixels_da_seta()
    checar("a setinha tem o tamanho do bitmap (BGRA)",
           len(pixels) == cv.LARGURA * cv.ALTURA * 4 and pixels[3] == 255
           and pixels[7] == 0)
    janela = cv.CursorVirtual()
    try:
        # A janela e' criada e atualizada SEM ser mostrada: o teste nao pode
        # pintar nada na tela de quem o roda.
        checar("a janela do cursor e' criada pelo Windows", janela._garantir())
        checar("e o Windows aceita o desenho da setinha",
               cv.CursorVirtual._desenhar(janela._hwnd, janela._hdc_mem, 10, 10))
    finally:
        janela.parar()
    checar("e fecha limpa", not janela.funciona)


def teste_icone_de_estado() -> None:
    """A bandeja mostra o estado pela cor e liga/desliga a troca pelo menu."""
    import bandeja
    import motor as motormod
    print("bandeja: cor do estado e troca pelo menu")

    class Papel:
        def __init__(self, situacao):
            self._s = situacao
            self.politica = pol.Politica()
            self.aplicadas = []

        def situacao(self):
            return self._s

        def aplicar_opcoes(self, d):
            self.aplicadas.append(d)
            self.politica.atualizar(d)

    class M:
        def __init__(self, ativo, papel=None):
            self._ativo, self.papel, self.cfg = ativo, papel, {}

        def ativo(self):
            return self._ativo

    checar("parado: cinza", bandeja.cor_do_estado(M(False)) == bandeja.CINZA)
    checar("no ar sem ninguem do outro lado: amarelo",
           bandeja.cor_do_estado(M(True, Papel({"conectados": []}))) == bandeja.AMARELO)
    checar("conectado: verde",
           bandeja.cor_do_estado(M(True, Papel({"conectados": ["ESQ"]}))) == bandeja.VERDE)
    checar("com erro: vermelho",
           bandeja.cor_do_estado(M(True, Papel({"conectados": [], "erro": "chave"})))
           == bandeja.VERMELHO)

    class Quebrado:
        def ativo(self):
            raise RuntimeError("x")

    checar("estado ilegivel nao derruba o icone", bandeja.cor_do_estado(Quebrado()) == bandeja.CINZA)
    av = bandeja._aviso_de_conexao
    checar("conectou: avisa", av(bandeja.AMARELO, bandeja.VERDE) == "Conectado")
    checar("caiu: avisa", av(bandeja.VERDE, bandeja.AMARELO) == "Conexao perdida")
    checar("caiu com erro: avisa", av(bandeja.VERDE, bandeja.VERMELHO) == "Conexao perdida")
    checar("parar o programa nao e' queda", av(bandeja.VERDE, bandeja.CINZA) == "")
    checar("primeira leitura nao avisa", av(None, bandeja.VERDE) == "")
    checar("esperar sem nunca ter conectado nao avisa",
           av(bandeja.CINZA, bandeja.AMARELO) == "")

    # a troca pelo menu: muda no motor e grava no config (o agente le' de la')
    m = motormod.Motor({"este_pc": "A", "pcs": [], "chave": "k"})
    m.papel = Papel({"conectados": ["ESQ"]})
    m.thread = type("T", (), {"is_alive": lambda s: True})()
    gravados: list = []
    gravar_real = bandeja_conf = None
    import configuracao as conf
    gravar_real = conf.gravar_chave
    conf.gravar_chave = lambda k, v: gravados.append((k, v))
    try:
        checar("troca comeca ligada", bandeja._troca_ligada(m) is True)
        bandeja._alternar_troca(m)
        checar("o menu desliga a troca no motor",
               m.papel.aplicadas == [{"troca_ligada": False}]
               and bandeja._troca_ligada(m) is False, str(m.papel.aplicadas))
        checar("e grava no config",
               gravados == [("opcoes", {"troca_ligada": False})], str(gravados))
        bandeja._alternar_troca(m)
        checar("o menu religa", bandeja._troca_ligada(m) is True)
    finally:
        conf.gravar_chave = gravar_real
    avisos: list = []
    m.aviso = avisos.append
    m.papel.avisar = lambda t: m.aviso(t)
    m.papel.avisar("teste")
    checar("o aviso do papel chega ao balao da bandeja", avisos == ["teste"])


def teste_config_protegido() -> None:
    """A chave compartilhada mora no config.json: so' SYSTEM e Administradores."""
    import tempfile
    import configuracao as conf
    print("permissao do config.json")
    with tempfile.TemporaryDirectory() as tmp:
        arq = pathlib.Path(tmp) / "config.json"
        arq.write_text('{"chave": "segredo"}', encoding="utf-8")
        antes = conf.sids_com_acesso(arq)
        checar("arquivo novo herda da pasta mais do que SYSTEM e Administradores",
               bool(antes - conf.SIDS_PERMITIDOS), str(sorted(antes)))
        checar("e portanto nao esta' protegido", not conf.config_protegido(arq))
        checar("proteger_arquivo devolve True", conf.proteger_arquivo(arq))
        depois = conf.sids_com_acesso(arq)
        checar("agora so' SYSTEM e Administradores", depois <= conf.SIDS_PERMITIDOS,
               str(sorted(depois)))
        checar("config_protegido confirma", conf.config_protegido(arq))
        if diagnostico.elevado():
            # O .exe pede Administrador; um shell comum (token filtrado) nao "e"
            # Administrador e, de proposito, deixa de ler o arquivo.
            checar("elevado: o programa ainda le' e regrava o arquivo",
                   "segredo" in arq.read_text(encoding="utf-8"))
            arq.write_text('{"chave": "outra"}', encoding="utf-8")
            checar("regravar o conteudo mantem a permissao", conf.config_protegido(arq))
        else:
            try:
                arq.read_text(encoding="utf-8")
                lido = True
            except PermissionError:
                lido = False
            checar("sem elevacao: o usuario comum NAO le' a chave", not lido)
        checar("arquivo que nao existe: False", not conf.proteger_arquivo(
            pathlib.Path(tmp) / "nao-existe.json"))

        # arquivo novo gravado ao lado do .exe e' fechado na hora
        real = (conf.pasta_do_executavel, getattr(sys, "frozen", False))
        conf.pasta_do_executavel = lambda: pathlib.Path(tmp)
        sys.frozen = True
        try:
            novo = pathlib.Path(tmp) / "novo.json"
            novo.write_text("{}", encoding="utf-8")
            checar("antes de _apos_gravar, o arquivo novo esta' largo",
                   not conf.config_protegido(novo))
            conf._apos_gravar(novo)
            checar("_apos_gravar fecha o arquivo ao lado do .exe",
                   conf.config_protegido(novo))
            fora = pathlib.Path(tmp) / "sub"
            fora.mkdir()
            alheio = fora / "x.json"
            alheio.write_text("{}", encoding="utf-8")
            conf._apos_gravar(alheio)
            checar("arquivo fora da pasta do .exe nao e' mexido",
                   not conf.config_protegido(alheio))
            # config antigo e largo: o inicio o conserta e conta no log
            arq.unlink()  # o do inicio do teste, ja' protegido
            (pathlib.Path(tmp) / "config.json").write_text("{}", encoding="utf-8")
            aviso = conf.proteger_config_existente()
            checar("config largo e' consertado ao abrir, com aviso",
                   aviso and "so' SYSTEM" in aviso and conf.config_protegido(
                       pathlib.Path(tmp) / "config.json"), aviso)
            checar("ja' protegido: silencio", conf.proteger_config_existente() == "")
        finally:
            conf.pasta_do_executavel = real[0]
            if real[1]:
                sys.frozen = real[1]
            else:
                del sys.frozen
        # o Python exige poder apagar: o TemporaryDirectory usa o dono (admin)


def teste_atualizacao() -> None:
    """O programa se atualiza pelos Releases: confere, troca, reinicia e desfaz."""
    import hashlib
    import io
    import json
    import os
    import tempfile
    import atualizacao as atu
    import motor as motormod
    import servico
    print("atualizacao pelos Releases")

    # -- versoes ---------------------------------------------------------------
    checar("v2.10.0 > v2.9.9 (numero, nao texto)", atu.e_mais_nova("2.10.0", "2.9.9"))
    checar("mesma versao nao e' mais nova", not atu.e_mais_nova("2.6.1", "2.6.1"))
    checar("versao mais velha nao e' mais nova", not atu.e_mais_nova("2.5.0", "2.6.1"))
    checar("lixo nao vira atualizacao", not atu.e_mais_nova("abc", "2.6.1")
           and atu.versao_em_tupla("2.6") is None and atu.versao_em_tupla("v2.6.x") is None)
    checar("a tarefa principal e' a do servico.py", atu.TAREFA_PRINCIPAL == servico.NOME)

    # -- o JSON do GitHub --------------------------------------------------------
    base = atu.PREFIXO_DO_DOWNLOAD + "v9.9.9/MultiPC-KVM.exe"
    sha = hashlib.sha256(b"conteudo novo").hexdigest()
    dados = {"tag_name": "v9.9.9", "draft": False, "prerelease": False, "assets": [
        {"name": "ligar-inicio-automatico.bat", "browser_download_url": base + ".bat"},
        {"name": "MultiPC-KVM.exe", "browser_download_url": base, "size": 13,
         "digest": "sha256:" + sha.upper()}]}
    r = atu.interpretar_release(dados)
    checar("acha o .exe, a versao e o SHA-256 em minusculas",
           r and r.versao == "9.9.9" and r.sha256 == sha and r.tamanho == 13, str(r))
    checar("pre-release nao e' oferecido (foi assim que a v2.4.0 saiu de cena)",
           atu.interpretar_release({**dados, "prerelease": True}) is None)
    checar("rascunho nao e' oferecido", atu.interpretar_release({**dados, "draft": True}) is None)
    fora = json.loads(json.dumps(dados))
    fora["assets"][1]["browser_download_url"] = "https://exemplo.com/MultiPC-KVM.exe"
    checar("download fora do repositorio e' recusado", atu.interpretar_release(fora) is None)
    sem = json.loads(json.dumps(dados))
    del sem["assets"][1]["digest"]
    checar("sem digest o Release vale, mas com SHA-256 vazio",
           atu.interpretar_release(sem).sha256 == "")
    checar("Release sem o .exe nao serve",
           atu.interpretar_release({**dados, "assets": []}) is None)
    checar("tag que nao e' versao nao serve",
           atu.interpretar_release({**dados, "tag_name": "nightly"}) is None)

    class Resposta(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *a):
            self.close()

    checar("buscar_ultima le' a API", atu.buscar_ultima(
        lambda url, prazo=0: Resposta(json.dumps(dados).encode())).versao == "9.9.9")

    def sem_rede(url, prazo=0):
        raise OSError("sem internet")

    try:
        atu.buscar_ultima(sem_rede)
        levantou = False
    except atu.ErroDeAtualizacao as exc:
        levantou = "GitHub" in str(exc)
    checar("sem internet vira ErroDeAtualizacao, nao excecao crua", levantou)

    # -- baixar ----------------------------------------------------------------
    with tempfile.TemporaryDirectory() as tmp:
        pasta = pathlib.Path(tmp)
        rel = atu.Release("9.9.9", base, 13, sha)
        destino = pasta / "novo.exe"
        atu.baixar(rel, destino, lambda url, prazo=0: Resposta(b"conteudo novo"))
        checar("download com SHA-256 certo e' mantido",
               destino.read_bytes() == b"conteudo novo"
               and not (pasta / "novo.exe.baixando").exists())
        destino.unlink()
        for nome, corpo, rel_ in (
                ("SHA-256 errado", b"conteudo ADULTERADO", rel),
                ("tamanho errado", b"curto", atu.Release("9.9.9", base, 13, "")),):
            try:
                atu.baixar(rel_, destino, lambda url, prazo=0, c=corpo: Resposta(c),
                           permitir_sem_digest=True)
                ok = False
            except atu.ErroDeAtualizacao:
                ok = True
            checar(f"{nome}: recusado e sem restos no disco",
                   ok and not destino.exists()
                   and not (pasta / "novo.exe.baixando").exists())
        try:
            atu.baixar(atu.Release("9.9.9", base, 13, ""), destino,
                       lambda url, prazo=0: Resposta(b"conteudo novo"))
            ok = False
        except atu.ErroDeAtualizacao as exc:
            ok = "SHA-256" in str(exc)
        checar("sem SHA-256 do GitHub nao se atualiza sozinho", ok and not destino.exists())

    # -- conferir o .exe novo --------------------------------------------------
    class Proc:
        def __init__(self, c):
            self.returncode = c

    visto: dict = {}

    def executar(args, **kw):
        visto.update(args=args, env=kw.get("env"))
        return Proc(0)

    checar("conferencia aprova com codigo 0 e sem pedir UAC",
           atu.conferir_executavel(pathlib.Path("x.exe"), executar)
           and visto["args"][1] == "--conferir-pacote"
           and visto["env"]["__COMPAT_LAYER"] == "RunAsInvoker")
    checar("codigo diferente de 0 reprova",
           not atu.conferir_executavel(pathlib.Path("x.exe"), lambda *a, **k: Proc(4)))

    def quebra(*a, **k):
        raise OSError("nao abre")

    checar("exe que nem abre reprova", not atu.conferir_executavel(pathlib.Path("x.exe"), quebra))

    # O .exe novo lancado de dentro de um processo congelado NAO pode herdar a
    # extracao dele (28/11/2026: o ajudante perdeu o base_library.zip e o
    # programa nao reabriu depois de atualizar pela janela).
    sujo = {"_PYI_APPLICATION_HOME_DIR": r"C:\T\_MEI1", "_PYI_ARCHIVE_FILE": r"C:\x.exe",
            "_PYI_PARENT_PROCESS_LEVEL": "1", "_MEIPASS2": r"C:\T\_MEI1",
            "PYINSTALLER_RESET_ENVIRONMENT": "0", "PATH": "p", "TEMP": "t"}
    limpo = atu.ambiente_limpo(sujo)
    checar("ambiente limpo: sem _PYI_*/_MEIPASS2, com RESET=1, o resto intacto",
           not any(k.startswith(("_PYI_", "_MEIPASS")) for k in limpo)
           and limpo["PYINSTALLER_RESET_ENVIRONMENT"] == "1"
           and limpo["PATH"] == "p" and limpo["TEMP"] == "t", str(sorted(limpo)))
    lancado: dict = {}
    popen_real, ambiente_real = atu.subprocess.Popen, atu.os.environ
    atu.subprocess.Popen = lambda cmd, **kw: lancado.update(cmd=cmd, **kw)
    atu.os.environ = sujo
    try:
        atu.lancar_ajudante(pathlib.Path("x.exe"), False)
        visto.clear()
        atu.conferir_executavel(pathlib.Path("x.exe"), executar)
    finally:
        atu.subprocess.Popen, atu.os.environ = popen_real, ambiente_real
    checar("o ajudante sobe com ambiente limpo",
           lancado["cmd"][1] == "--pos-atualizacao"
           and "_PYI_ARCHIVE_FILE" not in lancado["env"]
           and lancado["env"]["PYINSTALLER_RESET_ENVIRONMENT"] == "1", str(lancado))
    checar("a conferencia do pacote novo tambem (senao conferia o antigo)",
           "_PYI_APPLICATION_HOME_DIR" not in visto["env"]
           and visto["env"]["PYINSTALLER_RESET_ENVIRONMENT"] == "1")

    # -- aplicar: a troca por renomeacao -----------------------------------------
    def cenario(pasta, baixar_ok=True, conferir_ok=True, ajudante_ok=True):
        exe = pasta / "MultiPC-KVM.exe"
        exe.write_bytes(b"VELHO")
        chamadas: list = []

        def baixar_(release, destino):
            if not baixar_ok:
                raise atu.ErroDeAtualizacao("sem rede")
            destino.write_bytes(b"NOVO")

        def ajudante(e, via):
            chamadas.append((e, via))
            if not ajudante_ok:
                raise atu.ErroDeAtualizacao("sem tarefa")

        rel = atu.Release("99.0.0", base, 4, sha)
        return exe, rel, chamadas, dict(baixar_=baixar_, ajudante=ajudante,
                                         conferir=lambda c: conferir_ok)

    with tempfile.TemporaryDirectory() as tmp:
        pasta = pathlib.Path(tmp)
        exe, rel, chamadas, kw = cenario(pasta)
        atu.aplicar(rel, exe, via_tarefa=True, **kw)
        checar("o .exe novo ocupa o nome de sempre",
               exe.read_bytes() == b"NOVO")
        checar("o antigo fica guardado para o desfazer",
               (pasta / atu.ARQ_ANTIGO).read_bytes() == b"VELHO")
        checar("o novo sobrando foi embora", not (pasta / atu.ARQ_NOVO).exists())
        estado = atu.ler_estado(pasta)
        checar("o estado diz de onde, para onde e se ha' tarefa",
               estado["para"] == "99.0.0" and estado["via_tarefa"] is True
               and estado["exe"] == str(exe), str(estado))
        checar("o ajudante foi disparado uma vez", chamadas == [(exe, True)], str(chamadas))

    for nome, ajuste, esperado in (
            ("download falha", dict(baixar_ok=False), "sem rede"),
            ("conferencia reprova", dict(conferir_ok=False), "conferencia"),
            ("ajudante nao sobe", dict(ajudante_ok=False), "sem tarefa")):
        with tempfile.TemporaryDirectory() as tmp:
            pasta = pathlib.Path(tmp)
            exe, rel, chamadas, kw = cenario(pasta, **ajuste)
            try:
                atu.aplicar(rel, exe, **kw)
                msg = ""
            except atu.ErroDeAtualizacao as exc:
                msg = str(exc)
            checar(f"{nome}: erro claro e o .exe em uso segue o de antes",
                   esperado in msg and exe.read_bytes() == b"VELHO"
                   and not (pasta / atu.ARQ_NOVO).exists(), msg)

    with tempfile.TemporaryDirectory() as tmp:
        pasta = pathlib.Path(tmp)
        exe, rel, chamadas, kw = cenario(pasta)
        try:
            atu.aplicar(atu.Release("2.0.0", base, 4, sha), exe, **kw)
            msg = ""
        except atu.ErroDeAtualizacao as exc:
            msg = str(exc)
        checar("versao mais velha ou igual nao instala", "nao e' mais nova" in msg
               and exe.read_bytes() == b"VELHO")
    try:
        atu.aplicar(atu.Release("99.0.0", base, 4, sha))
        ok = False
    except atu.ErroDeAtualizacao as exc:
        ok = "codigo-fonte" in str(exc)
    checar("rodando do codigo-fonte, aplicar recusa", ok)

    # -- o ajudante --------------------------------------------------------------
    def ajudante_em(pasta, via_tarefa, confirmar_na_volta):
        exe = pasta / "MultiPC-KVM.exe"
        exe.write_bytes(b"NOVO")
        (pasta / atu.ARQ_ANTIGO).write_bytes(b"VELHO")
        (pasta / atu.ARQ_ESTADO).write_text(json.dumps(
            {"de": "1.0.0", "para": "9.9.9", "exe": str(exe),
             "via_tarefa": via_tarefa, "em": 123.0}), encoding="utf-8")
        comandos: list = []
        hora = [0.0]
        passos = [0]

        def dormir(s):
            hora[0] += s
            passos[0] += 1
            if confirmar_na_volta and passos[0] >= 3:
                (pasta / atu.ARQ_CONFIRMACAO).write_text("9.9.9", encoding="utf-8")

        # os dois antigos (bootloader e filho): o 111 sai sozinho, o 222 teima
        vivos = {111: iter([True, False]), 222: iter([True] * 99)}
        visto_em: list = []
        codigo = atu.pos_atualizacao(
            pasta, rodar=lambda *c: comandos.append(c) or (0, ""),
            listar_antigos=lambda e, em: visto_em.append(em) or [111, 222],
            vivo=lambda pid: next(vivos[pid], False), dormir=dormir,
            relogio=lambda: hora[0], abrir_janela=lambda e: 4242)
        assert visto_em == [123.0], visto_em  # a hora da troca vem do estado
        return codigo, exe, comandos

    with tempfile.TemporaryDirectory() as tmp:
        pasta = pathlib.Path(tmp)
        codigo, exe, cmds = ajudante_em(pasta, True, True)
        planos = [c[1] for c in cmds]
        checar("confirmou: devolve 0 e apaga o .exe antigo",
               codigo == 0 and not (pasta / atu.ARQ_ANTIGO).exists()
               and exe.read_bytes() == b"NOVO")
        checar("pela tarefa: para a principal, roda a principal, apaga a auxiliar",
               ("/end" in planos and "/run" in planos and "/delete" in planos)
               and planos.index("/end") < planos.index("/run"), str(cmds))
        checar("o resultado fica registrado", atu.resultado_da_ultima(pasta).startswith("ok 1.0.0"))
        checar("so' mata, por PID, o antigo que NAO saiu sozinho (o 222, nao o 111)",
               [c for c in cmds if c[0] == "taskkill.exe"] == [("taskkill.exe", "/f", "/t", "/pid", "222")],
               str([c for c in cmds if c[0] == "taskkill.exe"]))

    with tempfile.TemporaryDirectory() as tmp:
        pasta = pathlib.Path(tmp)
        codigo, exe, cmds = ajudante_em(pasta, False, True)
        checar("sem tarefa: nao mexe em tarefas e confirma",
               codigo == 0 and not any("schtasks.exe" == c[0] for c in cmds), str(cmds))

    with tempfile.TemporaryDirectory() as tmp:
        pasta = pathlib.Path(tmp)
        real = atu.ESPERA_DA_CONFIRMACAO
        atu.ESPERA_DA_CONFIRMACAO = 10
        try:
            codigo, exe, cmds = ajudante_em(pasta, False, False)
        finally:
            atu.ESPERA_DA_CONFIRMACAO = real
        checar("nao confirmou: devolve 1", codigo == 1)
        checar("e o .exe antigo VOLTA ao lugar", exe.read_bytes() == b"VELHO")
        checar("o novo que falhou fica guardado para exame",
               (pasta / atu.ARQ_FALHOU).read_bytes() == b"NOVO")
        checar("o novo e' encerrado pelo PID que o ajudante abriu",
               any(c[0] == "taskkill.exe" and "4242" in c for c in cmds), str(cmds))
        checar("o resultado diz que FALHOU e que o antigo voltou",
               "FALHOU" in atu.resultado_da_ultima(pasta)
               and "devolvido" in atu.resultado_da_ultima(pasta))

    checar("sem estado nao ha' o que fazer", atu.pos_atualizacao(
        pathlib.Path(tempfile.gettempdir()) / "pasta-que-nao-existe-kvm") == 2)

    # -- quem e' "o antigo": so' pela hora de nascimento --------------------------
    exe_ = pathlib.Path(r"C:\KVM\MultiPC-KVM.exe")
    tabela = [(10, 1, "MultiPC-KVM.exe"),    # antigo: bootloader
              (11, 10, "MultiPC-KVM.exe"),   # antigo: filho
              (20, 1, "MultiPC-KVM.exe"),    # NOVO: nasceu depois da troca
              (21, 20, "MultiPC-KVM.exe"),   # NOVO: filho
              (30, 1, "chrome.exe"),         # outro programa
              (40, 1, "MultiPC-KVM.exe"),    # mesmo nome, OUTRA pasta
              (os.getpid(), 1, "MultiPC-KVM.exe")]  # este processo: nunca
    nascimentos = {10: (100.0, str(exe_)), 11: (100.5, str(exe_)),
                   20: (205.0, str(exe_)), 21: (205.5, str(exe_)),
                   30: (100.0, r"C:\x\chrome.exe"),
                   40: (100.0, r"D:\Outra\MultiPC-KVM.exe"),
                   os.getpid(): (50.0, str(exe_))}
    achados = atu.processos_antigos(exe_, 200.0, listar=lambda: tabela,
                                    info=lambda pid: nascimentos.get(pid))
    checar("antigos = mesmo .exe que nasceram ANTES da troca (nao os novos, nem "
           "outro programa, nem outra pasta, nem o proprio ajudante)",
           sorted(achados) == [10, 11], str(achados))
    antigo_ = exe_.with_name(atu.ARQ_ANTIGO)
    checar("o antigo renomeado e' achado pelo caminho NOVO que o Windows informa (.antigo.exe)",
           atu.processos_antigos(exe_, 200.0, listar=lambda: [(10, 1, "MultiPC-KVM.exe")],
                                 info=lambda pid: (100.0, str(antigo_))) == [10])
    checar("sem poder abrir o processo, ignora-o (nao derruba)",
           atu.processos_antigos(exe_, 200.0, listar=lambda: tabela,
                                 info=lambda pid: None) == [])
    checar("o caminho e' comparado sem diferenca de maiuscula",
           atu.processos_antigos(
               exe_, 200.0, listar=lambda: [(10, 1, "multipc-kvm.exe")],
               info=lambda pid: (100.0, str(exe_).upper())) == [10])
    visto = atu._listar_processos()
    checar("a lista de processos real traz este processo",
           any(pid == os.getpid() for pid, _, _ in visto))
    meu = atu._criacao_e_imagem(os.getpid())
    checar("a hora de nascimento real e' passada e o caminho e' o do Python",
           meu and 0 < meu[0] < time.time() and meu[1].lower().endswith("python.exe"),
           str(meu))
    checar("_vivo: este processo sim, um PID que nao existe nao",
           atu._vivo(os.getpid()) and not atu._vivo(999999))

    # -- a versao nova confirma que ficou de pe' ---------------------------------
    with tempfile.TemporaryDirectory() as tmp:
        pasta = pathlib.Path(tmp)
        esperas: list = []
        checar("sem atualizacao pendente, nada a confirmar",
               not atu.confirmar_se_pendente(pasta, esperas.append))
        (pasta / atu.ARQ_ESTADO).write_text(json.dumps(
            {"para": conf.VERSAO}), encoding="utf-8")
        checar("versao recem-instalada confirma DEPOIS de esperar",
               atu.confirmar_se_pendente(pasta, esperas.append)
               and esperas == [atu.CONFIRMAR_APOS]
               and (pasta / atu.ARQ_CONFIRMACAO).read_text(encoding="utf-8") == conf.VERSAO)
        checar("ja' confirmada: nao repete", not atu.confirmar_se_pendente(pasta, esperas.append))
        (pasta / atu.ARQ_CONFIRMACAO).unlink()
        (pasta / atu.ARQ_ESTADO).write_text(json.dumps({"para": "0.0.1"}), encoding="utf-8")
        checar("estado de OUTRA versao nao confirma", not atu.confirmar_se_pendente(
            pasta, esperas.append))

    # -- restos de download interrompido ----------------------------------------
    with tempfile.TemporaryDirectory() as tmp:
        pasta = pathlib.Path(tmp)
        velho, recente = pasta / atu.ARQ_NOVO, pasta / (atu.ARQ_NOVO + ".baixando")
        velho.write_bytes(b"x")
        recente.write_bytes(b"x")
        os.utime(velho, (time.time() - 3600, time.time() - 3600))
        atu.limpar_restos(pasta)
        checar("resto antigo e' apagado", not velho.exists())
        checar("download recente (outra instancia) e' deixado em paz", recente.exists())

    # -- o ajudante pela tarefa agendada ------------------------------------------
    comandos: list = []
    real_rodar = atu._rodar
    atu._rodar = lambda *c: comandos.append(c) or (0, "")
    try:
        atu.lancar_ajudante(pathlib.Path(r"C:\Pasta Com Espaco\MultiPC-KVM.exe"), True)
    finally:
        atu._rodar = real_rodar
    criar = next(c for c in comandos if "/create" in c)
    checar("a tarefa do ajudante roda como SYSTEM, com o caminho entre aspas",
           "SYSTEM" in criar and '"C:\\Pasta Com Espaco\\MultiPC-KVM.exe" --pos-atualizacao' in criar,
           str(criar))
    checar("e e' disparada na hora", any("/run" in c and atu.TAREFA_AUXILIAR in c for c in comandos))
    atu._rodar = lambda *c: (1, "negado")
    try:
        atu.lancar_ajudante(pathlib.Path("x.exe"), True)
        ok = False
    except atu.ErroDeAtualizacao as exc:
        ok = "negado" in str(exc)
    finally:
        atu._rodar = real_rodar
    checar("falha ao criar a tarefa vira erro claro", ok)

    # -- o servico em segundo plano ----------------------------------------------
    avisos, aplicadas, saidas = [], [], []
    rel = atu.Release("99.0.0", base, 4, sha)
    estado_ = {"modo": "avisar", "ocioso": True, "release": rel}

    def novo_atualizador():
        return atu.Atualizador(
            modo=lambda: estado_["modo"], avisar=avisos.append,
            ocioso=lambda: estado_["ocioso"], ao_atualizar=lambda: saidas.append(1),
            via_tarefa=lambda: False, buscar=lambda: estado_["release"],
            aplicar_=lambda r, via_tarefa=False: aplicadas.append((r.versao, via_tarefa)))

    a = novo_atualizador()
    a._volta()
    checar("modo avisar: avisa a versao nova e NAO instala",
           len(avisos) == 1 and "99.0.0" in avisos[0] and aplicadas == [])
    a._volta()
    checar("e nao repete o aviso da mesma versao", len(avisos) == 1)
    checar("a versao fica disponivel para o botao e o menu", a.disponivel.versao == "99.0.0")
    estado_["modo"] = "automatica"
    avisos.clear()
    a = novo_atualizador()
    a._volta()
    checar("modo automatico e calmo: instala e pede para sair",
           aplicadas == [("99.0.0", False)] and saidas == [1], str(aplicadas))
    aplicadas.clear(); saidas.clear()
    estado_["ocioso"] = False
    a = novo_atualizador()
    a._volta()
    checar("modo automatico mas alguem esta' comandando: espera", aplicadas == [] and saidas == [])
    estado_["modo"] = "desligada"
    avisos.clear()
    novo_atualizador()._volta()
    checar("modo desligado: nem consulta", avisos == [] and aplicadas == [])
    estado_["modo"], estado_["ocioso"], estado_["release"] = "automatica", True, atu.Release(
        "1.0.0", base, 4, sha)
    aplicadas.clear()
    novo_atualizador()._volta()
    checar("versao mais velha no GitHub nao e' instalada", aplicadas == [])

    def falha_rede():
        raise atu.ErroDeAtualizacao("sem internet")

    a = atu.Atualizador(lambda: "avisar", avisos.append, lambda: True, lambda: None,
                        lambda: False, buscar=falha_rede)
    checar("falha de rede nao derruba e fica registrada",
           a.verificar() is None and "sem internet" in a.ultimo_erro)
    try:
        a.atualizar_agora()
        ok = False
    except atu.ErroDeAtualizacao:
        ok = True
    checar("atualizar sem versao disponivel levanta", ok)

    # -- no Motor, para a janela e a bandeja --------------------------------------
    m = motormod.Motor({"este_pc": "A", "pcs": [], "chave": "k"})
    m.atualizador._buscar = lambda: atu.Release("99.0.0", base, 4, sha)
    checar("verificar_atualizacao conta a versao nova",
           "v99.0.0" in m.verificar_atualizacao() and m.atualizador.disponivel)
    m.atualizador._buscar = lambda: atu.Release(conf.VERSAO, base, 4, sha)
    checar("e conta quando esta' em dia", "mais recente" in m.verificar_atualizacao())
    m.atualizador._buscar = falha_rede
    checar("e repassa o erro de rede", "sem internet" in m.verificar_atualizacao())
    checar("o modo vem das opcoes quando o motor esta' parado",
           m._modo_de_atualizacao() == "avisar")
    m.cfg["opcoes"] = {"atualizacao": "automatica"}
    checar("e muda com a configuracao", m._modo_de_atualizacao() == "automatica")
    checar("parado nao e' 'momento calmo' para reiniciar", m._ocioso() is False)
    argv_real = sys.argv
    try:
        sys.argv = ["MultiPC-KVM.exe", "--agente", "--desktop", "Winlogon"]
        checar("o agente SABE que roda sob a tarefa (sem consultar o Agendador)",
               motormod.Motor._via_tarefa() is True)
        sys.argv = ["MultiPC-KVM.exe", "--servico"]
        checar("o supervisor tambem", motormod.Motor._via_tarefa() is True)
        sys.argv = ["MultiPC-KVM.exe"]
        servico_real = servico.instalado
        servico.instalado = lambda: True
        checar("a janela pergunta ao Agendador (de uma thread, com COM iniciado)",
               motormod.Motor._via_tarefa() is True)
        servico.instalado = lambda: False
        checar("e a resposta 'nao instalada' vale", motormod.Motor._via_tarefa() is False)
        servico.instalado = servico_real
    finally:
        sys.argv = argv_real
    checar("a politica aceita so' os tres modos",
           pol.Politica.de_dict({"atualizacao": "automatica"}).atualizacao == "automatica"
           and pol.Politica.de_dict({"atualizacao": "sempre"}).atualizacao == "avisar"
           and "atualizacao" in pol.Politica().para_clientes())


def teste_fotografia_da_queda() -> None:
    """Na queda, o estado da rede vai para o log sem ninguem colar script."""
    print("fotografia da rede na queda")
    registradas: list = []
    real = diagnostico.registrar_fotografia
    diagnostico.registrar_fotografia = (
        lambda log, motivo, ip="", porta=24810, **k: registradas.append((motivo, ip, porta)) or True)
    try:
        c = cliente.Cliente.__new__(cliente.Cliente)
        c.layout = lay.Layout([lay.PC("SRV", "10.0.0.9", 2, 1, True), lay.PC("esq", "2", 1, 1)])
        c.cfg = {"porta": 24811}
        c._fotografar_a_rede("servidor sem sinal ha' 11 s")
        checar("o cliente fotografa com o IP do servidor e a porta do config",
               registradas == [("servidor sem sinal ha' 11 s", "10.0.0.9", 24811)],
               str(registradas))
        registradas.clear()
        c.layout = None  # layout quebrado: a fotografia nunca derruba a queda
        c._fotografar_a_rede("x")
        checar("falha ao fotografar nao levanta", registradas == [])
    finally:
        diagnostico.registrar_fotografia = real

    # a fotografia em si, com um PowerShell de mentira
    linhas: list = []

    class Log:
        def warning(self, formato, *args):
            linhas.append(formato % args)

    diagnostico._ultima_fotografia = 0.0
    feitas: list = []
    ok = diagnostico.registrar_fotografia(
        Log(), "teste", "", 24810, agora=1000.0,
        executar=lambda script: feitas.append(script) or "--- placas\nEthernet | Up")
    for _ in range(50):
        if linhas:
            break
        time.sleep(0.05)
    checar("grava a fotografia no log com o motivo",
           ok and linhas and "FOTOGRAFIA DA REDE (teste)" in linhas[0]
           and "Ethernet | Up" in linhas[0], str(linhas))
    checar("o script leva a porta do KVM", feitas and "24810" in feitas[0]
           and "__PORTA__" not in feitas[0])
    # 03/12/2026: o ruido do driver do Google Drive escondia o stornvme 129 (reset do SSD)
    checar("eventos: sem o ruido do Google Drive e so' aviso/erro",
           feitas and "googledrivefs*" in feitas[0] and "-le 3" in feitas[0], feitas[0][-400:])
    checar("uma segunda queda logo em seguida e' pulada",
           not diagnostico.registrar_fotografia(Log(), "outra", "", 24810,
                                                agora=1010.0, executar=lambda s: ""))
    checar("depois do intervalo, tira de novo",
           diagnostico.registrar_fotografia(Log(), "outra", "", 24810, agora=1100.0,
                                            executar=lambda s: "x"))
    time.sleep(0.2)

    def explode(script):
        raise RuntimeError("sem powershell")

    r = diagnostico.fotografia_da_rede("", 24810, executar=explode)
    checar("sem PowerShell vira uma linha, nao uma excecao",
           r and "nao consegui ler o estado do Windows" in r[-1], str(r))


def teste_agente_reaproveita_a_extracao() -> None:
    """O agente nasce a cada bloqueio de tela, e extrair ~30 MB toda vez somava
    ~5 s ao tempo ate' o mouse voltar a passar na tela de senha (27/11/2026)."""
    import servico
    import sessao_win
    print("agente reaproveita a extracao do .exe")

    base = {"_PYI_APPLICATION_HOME_DIR": r"C:\Windows\Temp\_MEI123",
            "_PYI_ARCHIVE_FILE": r"C:\x\MultiPC-KVM.exe",
            "_PYI_PARENT_PROCESS_LEVEL": "1", "PATH": "x", "TEMP": "y"}
    r = servico.ambiente_de_reuso(base)
    checar("leva as _PYI_* do supervisor",
           r is not None and r["_PYI_APPLICATION_HOME_DIR"] == base["_PYI_APPLICATION_HOME_DIR"]
           and r["_PYI_PARENT_PROCESS_LEVEL"] == "1")
    checar("e pede para nao resetar o ambiente",
           r["PYINSTALLER_RESET_ENVIRONMENT"] == "0")
    checar("sem levar o resto do ambiente do supervisor",
           "PATH" not in r and "TEMP" not in r)
    checar("sem as variaveis do PyInstaller, nao ha' o que reaproveitar",
           servico.ambiente_de_reuso({"PATH": "x"}) is None)
    checar("so' a pasta, sem o arquivo: tambem nao",
           servico.ambiente_de_reuso({"_PYI_APPLICATION_HOME_DIR": "x"}) is None)
    checar("fora do .exe (rodando do codigo-fonte) nao se aplica",
           servico.ambiente_de_reuso() is None)

    # o ambiente do token ganha as variaveis extras; o resto fica como esta'
    visto: dict = {}
    real = (sessao_win.win32profile.CreateEnvironmentBlock,
            sessao_win.win32process.CreateProcessAsUser,
            sessao_win._token_do_system_para)

    class Handle:
        def Close(self):
            pass

    sessao_win._token_do_system_para = lambda s: Handle()
    sessao_win.win32profile.CreateEnvironmentBlock = lambda t, h: {"TEMP": "C:\\Windows\\Temp", "A": "1"}

    def criar(token, exe, linha, a, b, c, flags, ambiente, d, inicio):
        visto["ambiente"] = ambiente
        return Handle(), Handle(), 1234, 1

    sessao_win.win32process.CreateProcessAsUser = criar
    try:
        sessao_win.lancar_na_sessao(1, "Winlogon", "x.exe", "x.exe --agente",
                                    ambiente_extra=r)
        com = visto["ambiente"]
        sessao_win.lancar_na_sessao(1, "Winlogon", "x.exe", "x.exe --agente")
        sem = visto["ambiente"]
    finally:
        (sessao_win.win32profile.CreateEnvironmentBlock,
         sessao_win.win32process.CreateProcessAsUser,
         sessao_win._token_do_system_para) = real
    checar("o agente recebe o ambiente do token MAIS o de reuso",
           com["A"] == "1" and com["_PYI_ARCHIVE_FILE"] == base["_PYI_ARCHIVE_FILE"]
           and com["PYINSTALLER_RESET_ENVIRONMENT"] == "0", str(sorted(com)))
    checar("sem 'ambiente_extra' nada muda (a janela, o leitor)",
           sem == {"TEMP": "C:\\Windows\\Temp", "A": "1"}, str(sem))

    # se um agente que reaproveita morre ao nascer, o supervisor desiste disso
    lancamentos: list = []

    class Proc:
        def __init__(self, codigo):
            self.codigo = codigo
            self.handle = 1

        def Close(self):
            pass

    codigos = iter([1, 1, 0])
    reais = (sessao_win.lancar_na_sessao, sessao_win.esperar, sessao_win.sessao_do_console,
             servico.ambiente_de_reuso, servico._prisao, servico.PAUSA_APOS_FALHA,
             servico.VIDA_CURTA)
    parar = threading.Event()

    def lancar(sessao, desktop, exe, linha, o_que="agente", ambiente_extra=None):
        lancamentos.append(ambiente_extra is not None)
        if len(lancamentos) == 3:
            parar.set()
        return Proc(next(codigos))

    servico.REAPROVEITAR_EXTRACAO = True  # o recuo so' existe com a otimizacao ligada
    sessao_win.lancar_na_sessao = lancar
    sessao_win.esperar = lambda p, s: p.codigo
    sessao_win.sessao_do_console = lambda: 1
    servico.ambiente_de_reuso = lambda amb=None: {"_PYI_X": "1"}
    servico._prisao = lambda: type("J", (), {})()
    servico.PAUSA_APOS_FALHA = 0.0
    servico.VIDA_CURTA = 60.0
    try:
        servico.supervisionar(parar)
    except Exception as exc:  # AssignProcessToJobObject com handle de mentira
        pass
    finally:
        servico.REAPROVEITAR_EXTRACAO = False
        (sessao_win.lancar_na_sessao, sessao_win.esperar, sessao_win.sessao_do_console,
         servico.ambiente_de_reuso, servico._prisao, servico.PAUSA_APOS_FALHA,
         servico.VIDA_CURTA) = reais
    checar("1o agente sobe reaproveitando; morreu ao nascer; os seguintes nao",
           lancamentos[:2] == [True, False], str(lancamentos))


def teste_agente_rust_no_supervisor() -> None:
    """O supervisor so' escolhe o agente em Rust quando TUDO condiz, e volta ao Python
    se ele morrer ao nascer (a tela de bloqueio nao pode ficar sem agente)."""
    import servico
    import sessao_win

    print("supervisor e o agente em Rust (opcional, so' fora do Default)")
    # escolher_agente pede o firewall do Rust: aqui NUNCA o netsh de verdade.
    servico._firewall_do_rust_feito.add("C:" + chr(92) + "x" + chr(92) + "kvm-agente.exe")  # cache cheio
    rust = pathlib.Path(r"C:\x\kvm-agente.exe")
    cliente = {"este_pc": "esq", "agente_rust": True, "pcs": [
        {"nome": "dir", "servidor": True}, {"nome": "esq"}]}
    quer = servico.quer_agente_rust

    checar("ligado, ao lado, na tela de bloqueio, num cliente: Rust",
           quer(cliente, "Winlogon", rust))
    checar("nasce DESLIGADO", not quer({**cliente, "agente_rust": False}, "Winlogon", rust)
           and not quer({k: v for k, v in cliente.items() if k != "agente_rust"}, "Winlogon", rust))
    checar("na area de trabalho (Default) nunca: o Rust ainda nao comanda ninguem",
           not quer(cliente, "Default", rust) and not quer(cliente, "default", rust))
    checar("o servidor nunca: o papel de servidor so' existe em Python",
           not quer({**cliente, "este_pc": "dir"}, "Winlogon", rust))
    checar("sem o kvm-agente.exe ao lado: Python", not quer(cliente, "Winlogon", None))
    checar("Screen-saver conta como fora do Default", quer(cliente, "Screen-saver", rust))

    # a linha de comando
    real_ao_lado = servico.agente_rust_ao_lado
    servico.agente_rust_ao_lado = lambda: rust
    try:
        exe, linha, e_rust = servico.escolher_agente("Winlogon", True, cliente)
        checar("escolher_agente devolve o Rust com --config, --desktop, --bilhete e --log",
               e_rust and exe == str(rust) and '--desktop "Winlogon"' in linha
               and f'--bilhete "{servico._arquivo_do_desktop()}"' in linha
               and f'--config "{conf.caminho_config()}"' in linha
               and "multipc-kvm-esq-agente-rust.log" in linha, linha)
        _, linha_py, e_rust = servico.escolher_agente("Winlogon", False, cliente)
        checar("permitir_rust=False: Python", not e_rust and "--agente" in linha_py)
        _, linha_py, e_rust = servico.escolher_agente("Default", True, cliente)
        checar("Default: Python", not e_rust and "--agente" in linha_py)
        # config ilegivel/estranho: cai no Python em vez de levantar
        _, linha_py, e_rust = servico.escolher_agente("Winlogon", True, {"agente_rust": True, "pcs": 7})
        checar("config estranho nao derruba o supervisor: Python", not e_rust and "--agente" in linha_py)
    finally:
        servico.agente_rust_ao_lado = real_ao_lado

    # supervisionar: Rust morre ao nascer -> o seguinte e' Python; saida 20 nao desiste do Rust
    class Proc:
        def __init__(self, codigo):
            self.codigo = codigo
            self.handle = 1

        def Close(self):
            pass

    def rodar(codigos, desktops):
        lancamentos: list = []
        parar = threading.Event()
        reais = (sessao_win.lancar_na_sessao, sessao_win.esperar, sessao_win.sessao_do_console,
                 servico._prisao, servico.PAUSA_APOS_FALHA, servico.VIDA_CURTA,
                 servico.agente_rust_ao_lado, servico._ler_desktop, conf.carregar)
        it = iter(codigos)

        def lancar(sessao, desktop, exe, linha, o_que="agente", ambiente_extra=None):
            lancamentos.append((desktop, "kvm-agente" in exe))
            if len(lancamentos) == len(codigos):
                parar.set()
            return Proc(next(it))

        sessao_win.lancar_na_sessao = lancar
        sessao_win.esperar = lambda p, s: p.codigo
        sessao_win.sessao_do_console = lambda: 1
        servico._prisao = lambda: type("J", (), {})()
        servico.PAUSA_APOS_FALHA = 0.0
        servico.VIDA_CURTA = 60.0
        servico.agente_rust_ao_lado = lambda: rust
        servico._ler_desktop = lambda: desktops.pop(0) if len(desktops) > 1 else desktops[0]
        conf.carregar = lambda: dict(cliente)
        try:
            servico.supervisionar(parar)
        except Exception:
            pass  # AssignProcessToJobObject com handle de mentira
        finally:
            (sessao_win.lancar_na_sessao, sessao_win.esperar, sessao_win.sessao_do_console,
             servico._prisao, servico.PAUSA_APOS_FALHA, servico.VIDA_CURTA,
             servico.agente_rust_ao_lado, servico._ler_desktop, conf.carregar) = reais
        return lancamentos

    # Winlogon: Rust (morre com 1 ao nascer) -> Winlogon de novo: Python
    l = rodar([1, 1], ["Winlogon"])
    checar("Rust que morre ao nascer: o proximo agente e' o de Python", l == [("Winlogon", True), ("Winlogon", False)], str(l))
    # Rust sai com 20 (troca de desktop) e com 3 (outro motor): nao desiste
    l = rodar([sessao_win.SAIDA_TROCOU_DESKTOP, 3, 1], ["Winlogon"])
    checar("saida 20 e saida 3 nao derrubam o Rust; so' a morte de verdade",
           [r for _, r in l] == [True, True, True], str(l))


def teste_processo_sem_janela_nao_trava_no_erro() -> None:
    """Excecao no agente nao pode virar caixa modal num desktop que ninguem ve'
    (v2.7.0: o agente ficou pendurado e o supervisor nunca soube)."""
    import tempfile
    import app as appmod
    print("falha no agente: sai com codigo 1, sem caixa de erro")
    argv_real, main_real, os_real = sys.argv, appmod.main, appmod.os._exit
    saida_real = conf.pasta_de_saida

    def explode():
        raise ImportError("partially initialized module 'typing'")

    codigos: list = []
    with tempfile.TemporaryDirectory() as tmp:
        conf.pasta_de_saida = lambda: pathlib.Path(tmp)
        appmod.main = explode
        try:
            appmod.os._exit = lambda c: codigos.append(c) or (_ for _ in ()).throw(SystemExit(c))
            sys.argv = ["MultiPC-KVM.exe", "--agente", "--desktop", "Winlogon"]
            try:
                appmod.executar()
            except SystemExit:
                pass
            checar("o agente sai com codigo 1", codigos == [1], str(codigos))
            erro = pathlib.Path(tmp) / "erro-fatal-agente.txt"
            checar("e o erro fica num arquivo, com o traceback",
                   erro.is_file() and "partially initialized" in erro.read_text(encoding="utf-8"))
            codigos.clear()
            sys.argv = ["MultiPC-KVM.exe", "--servico"]
            try:
                appmod.executar()
            except SystemExit:
                pass
            checar("o supervisor tambem", codigos == [1])
            codigos.clear()
            sys.argv = ["MultiPC-KVM.exe"]  # a janela: o usuario esta' olhando
            try:
                appmod.executar()
                levantou = False
            except ImportError:
                levantou = True
            checar("a janela deixa a excecao subir (a caixa de erro serve a ela)",
                   levantou and codigos == [])
            appmod.main = lambda: 7
            sys.argv = ["MultiPC-KVM.exe", "--agente"]
            checar("sem erro, devolve o codigo do main()", appmod.executar() == 7)
        finally:
            sys.argv, appmod.main, appmod.os._exit = argv_real, main_real, os_real
            conf.pasta_de_saida = saida_real


def teste_conexao_muda() -> None:
    """Regressao: a conexao que morria em silencio deixava o PC 5 minutos sem
    passar o mouse (27/11/2026, 21:35 a 21:41). E o som seguia indo para o
    cliente que o servidor ja' tinha derrubado."""
    import audio
    import servidor as srvmod
    print("conexao muda: o cliente reconecta; o servidor limpa o som")

    class Conn:
        def __init__(self):
            self.fechada = ""

        def fechar(self, motivo=""):
            self.fechada = motivo or "sim"

    def cli():
        c = cliente.Cliente.__new__(cliente.Cliente)
        c.parar = threading.Event()
        c.ultimo_erro = ""
        c._sinal, c._aplicando = time.monotonic(), False
        return c

    limite = cliente.SEM_SINAL_DO_SERVIDOR
    foto_real = diagnostico.registrar_fotografia
    diagnostico.registrar_fotografia = lambda *a, **k: False  # sem PowerShell de verdade
    cliente.SEM_SINAL_DO_SERVIDOR = 0.2
    try:
        # sem sinal nenhum -> fecha
        c, conn, fim = cli(), Conn(), threading.Event()
        c._sinal = time.monotonic() - 5
        t = threading.Thread(target=c._vigiar_servidor, args=(conn, fim), daemon=True)
        t.start(); t.join(3)
        checar("servidor mudo por mais que o limite: a conexao e' fechada",
               conn.fechada == "servidor sem sinal" and not t.is_alive())
        checar("e o motivo fica para a interface", "sem sinal" in c.ultimo_erro)

        # ocupado aplicando uma mensagem -> a rede nao tem culpa
        c, conn, fim = cli(), Conn(), threading.Event()
        c._sinal, c._aplicando = time.monotonic() - 5, True
        t = threading.Thread(target=c._vigiar_servidor, args=(conn, fim), daemon=True)
        t.start(); time.sleep(2.3)
        checar("aplicando mensagem (arquivo grande): nao derruba", not conn.fechada)
        fim.set(); t.join(3)
        checar("o vigia para quando a conexao acaba", not t.is_alive())

        # sinal fresco -> nao fecha
        c, conn, fim = cli(), Conn(), threading.Event()
        t = threading.Thread(target=c._vigiar_servidor, args=(conn, fim), daemon=True)
        t.start()
        for _ in range(16):  # renova a cada 0,1 s, dentro do limite de 0,2 s
            c._sinal = time.monotonic()
            time.sleep(0.1)
        checar("sinal em dia: nao fecha", not conn.fechada)
        fim.set(); t.join(3)
    finally:
        cliente.SEM_SINAL_DO_SERVIDOR = limite
        diagnostico.registrar_fotografia = foto_real

    # servidor: derrubar o cliente que parou de responder tambem para o som
    class AudioFalso:
        destinos = None

        def enviar_para(self, d):
            self.destinos = list(d)

    class Controle:
        def cliente_caiu(self, nome):
            pass

    srv = object.__new__(srvmod.Servidor)
    srv.eu = "DIR"
    srv.layout = lay.Layout([lay.PC("DIR", "10.0.0.2", 2, 1, True),
                             lay.PC("ESQ", "10.0.0.1", 1, 1)])
    srv.audio = AudioFalso()
    srv.audio_pedidos, srv._audio_enviado = {"ESQ": {"DIR"}}, {}
    srv.ips_clientes = {"ESQ": "10.0.0.1"}
    srv._lock = threading.Lock()
    srv.ultimo_pong = {"ESQ": 0.0}
    srv.controle = Controle()
    srv.ao_mudar = lambda: None
    conn = Conn()
    srv.clientes = {"ESQ": conn}
    srv._refazer_audio()
    checar("antes da queda, o som vai para o ESQ",
           srv.audio.destinos == [["10.0.0.1", audio.PORTA]])
    srv._derrubar("ESQ", conn, "parou de responder")
    checar("derrubado: o pedido de som do ESQ some", "ESQ" not in srv.audio_pedidos)
    checar("derrubado: o servidor para de mandar som para ele",
           srv.audio.destinos == [])
    checar("derrubado: a conexao e' fechada", bool(conn.fechada))


def teste_agente_tira_o_icone() -> None:
    """Regressao: cada bloqueio de tela deixava um icone morto na bandeja.

    O agente sai a cada troca de desktop para renascer no novo, e saia sem
    tirar o icone -- que o Windows mantem ate' o mouse passar por cima.
    """
    import bandeja
    import motor
    import servico
    import sessao_win
    print("agente tira o icone da bandeja ao sair")

    class Icone:
        parado = False

        def stop(self):
            Icone.parado = True

    class MotorFalso:
        def __init__(self, cfg): pass
        def iniciar(self, cfg): pass
        def ativo(self): return True
        def parar(self): pass

    entradas = iter(["Default", "Default", "Winlogon"])
    antes = (sessao_win.meu_desktop, sessao_win.desktop_de_entrada,
             motor.Motor, bandeja.criar, servico._gravar_desktop,
             servico.INTERVALO_DE_VIGIA)
    sessao_win.meu_desktop = lambda: "Default"
    sessao_win.desktop_de_entrada = lambda: next(entradas)
    motor.Motor = MotorFalso
    bandeja.criar = lambda *a, **k: Icone()
    servico._gravar_desktop = lambda d: None
    servico.INTERVALO_DE_VIGIA = 0
    try:
        codigo = servico.rodar_agente({"agente_continuo": False})
    finally:
        (sessao_win.meu_desktop, sessao_win.desktop_de_entrada, motor.Motor,
         bandeja.criar, servico._gravar_desktop,
         servico.INTERVALO_DE_VIGIA) = antes
    checar("saiu pela troca de desktop",
           codigo == sessao_win.SAIDA_TROCOU_DESKTOP, str(codigo))
    checar("e tirou o icone antes de sair", Icone.parado)

    class Teimoso:
        def stop(self):
            raise RuntimeError("pystray")
    servico.tirar_da_bandeja(None)
    servico.tirar_da_bandeja(Teimoso())
    checar("icone que nao para nao derruba a saida", True)


def win32event_criar(nome: str):
    import win32event
    return win32event.CreateMutex(None, True, nome)


def teste_teclado_numerico() -> None:
    """Regressao: o teclado numerico soltava setas no PC comandado.

    Por scancode, o "1" do numpad (0x4F) e' o mesmo do "End": quem decide e' o
    Num Lock do PC que recebe, e o do PC comandado costumava estar desligado.
    """
    print("teclado numerico vai por virtual-key")
    injetor = ew.Injetor()
    enviados: list = []
    injetor._enviar = lambda *entradas: enviados.extend(entradas)

    def ki(vk: int, scan: int, ext: bool = False, pressionar: bool = True):
        enviados.clear()
        injetor.tecla(vk, scan, ext, pressionar)
        return enviados[0].ki

    um = ki(0x61, 0x4F)  # VK_NUMPAD1
    checar("numpad 1 vai pelo VK, sem KEYEVENTF_SCANCODE",
           um.wVk == 0x61 and not um.dwFlags & ew.KEYEVENTF_SCANCODE)
    checar("numpad 1 leva o scancode junto (para quem le o lParam)",
           um.wScan == 0x4F)
    solto = ki(0x61, 0x4F, pressionar=False)
    checar("keyup do numpad 1 tambem pelo VK",
           solto.wVk == 0x61 and bool(solto.dwFlags & ew.KEYEVENTF_KEYUP))
    checar("numpad 0 e virgula do numpad pelo VK",
           ki(0x60, 0x52).wVk == 0x60 and ki(0x6E, 0x53).wVk == 0x6E)
    # Contraste: Num Lock desligado no PC do teclado -> o hook ja' diz End, e
    # End deve continuar End (por scancode, como sempre).
    fim = ki(0x23, 0x4F)
    checar("End do bloco numerico segue por scancode",
           fim.wVk == 0 and bool(fim.dwFlags & ew.KEYEVENTF_SCANCODE))
    checar("letra segue por scancode",
           bool(ki(0x41, 0x1E).dwFlags & ew.KEYEVENTF_SCANCODE))


def teste_espera_do_sair() -> None:
    """Regressao: o cliente podia ficar esperando para sempre a resposta do 'sair'.

    Ao sair por uma aresta o cliente para de injetar e so' volta com 'entrar' ou
    'soltar'. Se nenhum dos dois chega, todo movimento e' descartado dali em
    diante, em silencio: mouse parado, teclado funcionando -- porque o teclado
    nao passa por este estado.

    Sao duas defesas independentes, e o teste cobre as duas:
      1. o SERVIDOR passa a responder 'soltar' mesmo quando ignora o aviso;
      2. o CLIENTE desiste depois de ESPERA_MAXIMA e volta a injetar.
    """
    print("espera da resposta ao 'sair'")

    # -- 1. o servidor nao pode ignorar em silencio --------------------------
    enviados: list[tuple[str, dict]] = []
    ctl = borda.Controle(_layout_de_teste(), "B",
                         lambda destino, msg: enviados.append((destino, msg)))
    ctl.conectados.update({"A", "C"})
    ctl.atual = "C"  # o cursor esta' em C...
    ctl.saiu_do_cliente("A", "direita", 0.5)  # ...e quem avisa saida e' A
    checar("aviso de quem nao tem o cursor e' respondido com soltar",
           enviados == [("A", {"t": "soltar"})], str(enviados))
    checar("e o cursor nao se mexe por causa disso", ctl.atual == "C")

    # -- 2. o cliente desiste sozinho ----------------------------------------
    mandados: list[dict] = []
    injetado: list[tuple] = []
    cli = cliente_falso([], injetado)
    conn = type("C", (), {"enviar": lambda s, m: mandados.append(m)})()
    cli.remoto = True
    cli.alvo.entrar("direita", 0.5)

    # Empurra para fora da aresta esquerda ate' o cliente avisar a saida.
    for _ in range(3):
        cli._aplicar(conn, None, {"t": "mv", "dx": -3000, "dy": 0})
    checar("saida avisada ao servidor",
           any(m.get("t") == "sair" for m in mandados), str(mandados))
    checar("e o cliente passou a esperar", cli.aguardando)

    injetado.clear()
    cli._aplicar(conn, None, {"t": "mv", "dx": 10, "dy": 0})
    checar("enquanto espera, o movimento e' descartado", injetado == [])

    # Sem dormir 5s: envelhece o relogio da espera.
    cli._esperando_desde -= cliente.ESPERA_MAXIMA + 0.1
    cli._aplicar(conn, None, {"t": "mv", "dx": 10, "dy": 0})
    checar("passado o prazo, volta a injetar", injetado != [], str(injetado))
    checar("e sai do estado de espera", not cli.aguardando)


def teste_renomeacao_e_tema() -> None:
    """A renomeacao da v1.3 nao pode custar a configuracao de ninguem.

    O programa passou de '2pc_1Kit' para 'Multi PC - KVM', e a pasta de dados
    acompanhou. Sem migracao, atualizar equivaleria a apagar o config.json do
    ponto de vista do usuario -- e dentro dele esta' a CHAVE COMPARTILHADA, cuja
    perda faz o handshake falhar sem explicacao obvia nos dois PCs.
    """
    print("renomeacao (v1.3) e paletas de tema")
    import os
    import tempfile

    checar("nome de arquivo nao tem espaco",
           " " not in conf.APP_ARQUIVO, conf.APP_ARQUIVO)
    checar("nome de exibicao e' o novo", conf.APP == "Multi PC - KVM", conf.APP)

    with tempfile.TemporaryDirectory() as tmp:
        antigo_appdata = os.environ.get("APPDATA")
        os.environ["APPDATA"] = tmp
        try:
            antiga = pathlib.Path(tmp) / conf.APP_ANTIGO
            antiga.mkdir(parents=True)
            (antiga / "config.json").write_text(
                '{"chave": "segredo-de-antes", "porta": 24810}', encoding="utf-8")

            nova = conf.pasta_de_dados()
            trazido = (nova / "config.json")
            checar("a pasta nova nasce com o config antigo dentro",
                   trazido.is_file())
            checar("e a chave compartilhada sobrevive",
                   "segredo-de-antes" in trazido.read_text(encoding="utf-8"))
            checar("o config antigo NAO e' movido (volta atras continua possivel)",
                   (antiga / "config.json").is_file())

            # Segunda execucao: o que ja' existe manda, senao a migracao
            # sobrescreveria alteracoes feitas depois de atualizar.
            trazido.write_text('{"chave": "mudei-depois"}', encoding="utf-8")
            conf.pasta_de_dados()
            checar("execucao seguinte nao sobrescreve o que o usuario mudou",
                   "mudei-depois" in trazido.read_text(encoding="utf-8"))
        finally:
            if antigo_appdata is None:
                os.environ.pop("APPDATA", None)
            else:
                os.environ["APPDATA"] = antigo_appdata

    # Paleta incompleta so' apareceria ao abrir a janela no tema errado.
    faltando = set(tm.PALETAS[tm.CLARO]) ^ set(tm.PALETAS[tm.ESCURO])
    checar("as duas paletas tem exatamente as mesmas cores", not faltando,
           str(sorted(faltando)))
    checar("preferencia explicita manda", tm.resolver(tm.ESCURO) == tm.ESCURO)
    checar("'sistema' resolve para uma paleta de verdade",
           tm.resolver(tm.SISTEMA) in (tm.CLARO, tm.ESCURO))


def _contraste(a: str, b: str) -> float:
    """Contraste entre duas cores #rrggbb, pela conta da WCAG (1 a 21)."""
    def luz(cor: str) -> float:
        canais = [int(cor[i:i + 2], 16) / 255 for i in (1, 3, 5)]
        r, g, b = (c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4
                   for c in canais)
        return 0.2126 * r + 0.7152 * g + 0.0722 * b
    claro, escuro = sorted((luz(a), luz(b)), reverse=True)
    return (claro + 0.05) / (escuro + 0.05)


def teste_leitura_no_tema_escuro() -> None:
    """Todo texto do tema escuro tem de dar para ler, em qualquer estado.

    O "clam" tem cores proprias por ESTADO, que ganham das cores normais: sem
    refaze-las, a opcao desligada virava uma faixa clara com texto apagado e o
    Combobox so' de leitura ficava em branco (texto claro em campo claro).
    """
    print("leitura no tema escuro")
    import tkinter as tk
    from tkinter import ttk
    import interface

    j = interface.Janela.__new__(interface.Janela)
    tk.Tk.__init__(j)
    try:
        j.withdraw()
        j.cfg = {"tema": tm.ESCURO}
        j.paleta = tm.cores(tm.ESCURO)
        antes = ttk.Combobox(j, state="readonly")
        j._estilo_ttk()
        estilo = ttk.Style(j)
        ruins = []
        for nome, atras in (("TLabel", "background"), ("TCheckbutton", "background"),
                            ("TRadiobutton", "background"), ("TButton", "background"),
                            ("TEntry", "fieldbackground"),
                            ("TCombobox", "fieldbackground"),
                            ("Treeview", "background"),
                            ("Treeview.Heading", "background")):
            for estado in ((), ("disabled",), ("active",), ("readonly",), ("focus",),
                           ("selected",), ("disabled", "readonly"),
                           ("active", "disabled"), ("readonly", "focus")):
                nota = _contraste(estilo.lookup(nome, "foreground", estado),
                                  estilo.lookup(nome, atras, estado))
                if nota < 4.5:
                    ruins.append(f"{nome} {estado}: {nota:.1f}")
        checar("texto e fundo contrastam em todos os estados", not ruins, str(ruins))

        j._pintar_lista(antes)
        lista = j.tk.call("ttk::combobox::PopdownWindow", str(antes)) + ".f.l"
        cor = {o: str(j.tk.call(lista, "cget", f"-{o}")) for o in
               ("background", "foreground", "selectbackground", "selectforeground")}
        checar("a lista do Combobox que ja' existia tambem muda",
               _contraste(cor["foreground"], cor["background"]) >= 4.5
               and _contraste(cor["selectforeground"], cor["selectbackground"]) >= 4.5,
               str(cor))

        alto = ttk.Button(j, text="x").winfo_reqheight()
        estilo.theme_use("vista")
        normal = ttk.Button(j, text="x").winfo_reqheight()
        checar("o botao nao fica mais alto que no claro (o rodape saia da tela)",
               alto <= normal, f"{alto} x {normal}")
    finally:
        j.destroy()

    ruins = [f"{tema}/{nome}: {_contraste(p[nome], p['fundo']):.1f}"
             for tema, p in tm.PALETAS.items() for nome in ("nota", "alerta", "desligado")
             if _contraste(p[nome], p["fundo"]) < 4.5]
    checar("nota, alerta e opcao desligada legiveis nos dois temas", not ruins,
           str(ruins))


def _da_para_renomear(caminho: pathlib.Path) -> bool:
    """No Windows, renomear falha enquanto alguem mantem o arquivo aberto."""
    provisorio = caminho.with_suffix(caminho.suffix + ".livre")
    try:
        caminho.rename(provisorio)
        provisorio.rename(caminho)
        return True
    except OSError:
        return False


def teste_transferencia_de_arquivos() -> None:
    """Copiar arquivo num PC e colar no outro.

    O clipboard do Windows guarda CAMINHOS (CF_HDROP), nao arquivos; mandar a
    lista pela rede nao serviria de nada do outro lado. O conteudo vai em blocos,
    e o que este teste protege e' a remontagem: um arquivo maior que um bloco tem
    de chegar byte a byte igual, na ordem certa e sem pedaco perdido.
    """
    print("transferencia de arquivos pelo clipboard")
    import hashlib
    import os
    import tempfile

    bloco_real = arquivos.BLOCO
    appdata_real = os.environ.get("APPDATA")
    with tempfile.TemporaryDirectory() as base:
        try:
            # Pasta de recebidos isolada, e bloco pequeno para varios blocos sem
            # gastar segundos gerando megabytes.
            os.environ["APPDATA"] = base
            arquivos.BLOCO = 64 * 1024

            origem = pathlib.Path(base) / "origem"
            origem.mkdir()
            pequeno = origem / "plano.txt"
            pequeno.write_text("acento: cao, agua\n", encoding="utf-8")
            grande = origem / "com espaco.bin"
            grande.write_bytes(os.urandom(200 * 1024))  # ~4 blocos
            sha = {p.name: hashlib.sha256(p.read_bytes()).hexdigest()
                   for p in (pequeno, grande)}

            pronto = arquivos.preparar([str(pequeno), str(grande)])
            checar("aceita a selecao de dois arquivos", pronto is not None)
            lista, total = pronto

            recepcao = arquivos.Recepcao()
            prontos, blocos = None, 0
            for msg in arquivos.mensagens(lista, total, "teste1"):
                blocos += msg["e"] == "bloco"
                resultado = recepcao.aplicar(msg)
                if resultado:
                    prontos = resultado
            checar("foi em varios blocos", blocos >= 4, f"{blocos} blocos")
            checar("a transferencia completou", prontos is not None)
            checar("chegaram os dois arquivos", len(prontos or []) == 2)
            checar("conteudo identico byte a byte",
                   all(hashlib.sha256(c.read_bytes()).hexdigest() == sha[c.name]
                       for c in prontos or []))

            # Sem isto, colar de um lado devolveria tudo para o outro, para
            # sempre: os recebidos ficam no clipboard e o poller os veria.
            checar("nao devolve o que acabou de chegar",
                   arquivos.preparar([str(c) for c in prontos]) is None)
            checar("recusa pasta", arquivos.preparar([str(origem)]) is None)

            # O nome vem pela rede. Cifra e autenticacao protegem contra
            # estranho, nao contra bug do outro lado.
            checar("nome com ..\\ nao escapa da pasta",
                   arquivos._nome_seguro(r"..\..\Windows\algo.exe") == "algo.exe")
            checar("nome vazio ainda gera algo gravavel",
                   bool(arquivos._nome_seguro("")))

            # Transferencia interrompida nao pode deixar arquivo pela metade
            # passando por completo.
            r2 = arquivos.Recepcao()
            gerador = arquivos.mensagens(lista, total, "teste2")
            r2.aplicar(next(gerador))          # inicio
            r2.aplicar(next(gerador))          # um bloco
            r2.aplicar({"t": "arq", "e": "aborta", "id": "teste2", "motivo": "x"})
            checar("abortar limpa a pasta da transferencia",
                   r2.destino is None or not r2.destino.exists())
            # Abandonar o generator no meio deixa o arquivo de ORIGEM aberto, e
            # ninguem consegue mover nem apagar o arquivo do usuario enquanto
            # isso. Quem envia usa contextlib.closing por este motivo.
            gerador.close()
            checar("fechar o fluxo libera o arquivo de origem",
                   _da_para_renomear(grande), str(grande))
        finally:
            arquivos.BLOCO = bloco_real
            if appdata_real is None:
                os.environ.pop("APPDATA", None)
            else:
                os.environ["APPDATA"] = appdata_real


def teste_regra_de_firewall() -> None:
    """Regressao: a regra ficava valendo para nada e o painel dizia que existia.

    Ate' a v1.3 a regra era "qualquer programa, perfis privado e de dominio". O
    cabo direto entre dois PCs quase sempre entra como "Rede nao identificada",
    que o Windows trata como PUBLICA -- e naquele perfil a regra existe, aparece
    no painel e nao vale para nada. O que segurava a conexao de pe' era outra
    regra, criada pelo aviso do Windows e presa ao caminho do executavel; ao
    renomear o programa ela deixou de casar, e a conexao caiu com timeout, sem
    uma linha dizendo que era o firewall.

    Nao mexe no firewall: intercepta a chamada ao netsh e confere os argumentos.
    """
    print("regra de firewall")
    chamadas: list[tuple] = []
    netsh_real, frozen_real = diagnostico._netsh, getattr(sys, "frozen", False)
    diagnostico._netsh = lambda *a: (chamadas.append(a), (0, ""))[1]
    try:
        # -- empacotado: presa ao executavel, todos os perfis
        sys.frozen = True
        chamadas.clear()
        ok, texto = diagnostico.liberar(24810, 24811)
        adicoes = [a for a in chamadas if a[0] == "add"]
        checar("liberou", ok, texto)
        checar("criou as duas regras (TCP e UDP)", len(adicoes) == 2)
        checar("presa ao executavel",
               all(any(p.startswith("program=") for p in a) for a in adicoes))
        checar("vale em todos os perfis",
               all("profile=any" in a for a in adicoes))
        checar("e as regras do nome antigo sao removidas",
               all(any(f"name={n}" in a for a in chamadas if a[0] == "delete")
                   for n in diagnostico.REGRAS_ANTIGAS))

        # -- do codigo-fonte: nao pode prender no python.exe nem abrir publico
        del sys.frozen
        chamadas.clear()
        diagnostico.liberar(24810, 24811)
        adicoes = [a for a in chamadas if a[0] == "add"]
        checar("do fonte, NAO prende regra em programa nenhum",
               not any(p.startswith("program=") for a in adicoes for p in a))
        checar("do fonte, nao abre em rede publica",
               all("profile=private,domain" in a for a in adicoes))
    finally:
        diagnostico._netsh = netsh_real
        if frozen_real:
            sys.frozen = frozen_real
        elif hasattr(sys, "frozen"):
            del sys.frozen


def teste_vigia_do_teclado() -> None:
    """Regressao: o gancho do teclado morria e ninguem percebia.

    O vigia compara o Raw Input com `_visto_hook`, e quem marca `_visto_hook` e'
    so' o callback do MOUSE. Derrubado apenas o gancho do teclado -- basta um
    callback passar de ~300 ms, e o RDP torna isso facil --, o mouse seguia
    marcando, o atraso ficava em zero e o vigia nunca disparava: o mouse
    atravessava e o teclado nao, ate' reiniciar o programa.

    Testa a decisao (`_decidir`), nao o laco: sem thread e sem espera real.
    """
    print("vigia mantem o gancho do teclado vivo")
    cap = ew.Captura.__new__(ew.Captura)  # sem __init__: nada aqui instala hook
    cap._visto_raw = cap._visto_hook = cap._visto_teclado = 0.0

    agora = 1000.0
    checar("tudo em silencio e' normal (ninguem mexendo)",
           cap._decidir(agora, agora) is None)

    # Mouse saudavel: Raw Input e gancho do mouse em dia. Antes, isto bastava
    # para o vigia nunca mais reinstalar -- e o teclado ficava morto para sempre.
    cap._visto_raw = cap._visto_hook = agora
    checar("mouse saudavel nao dispara aviso",
           cap._decidir(agora, agora) is None)
    decisao = cap._decidir(agora + ew.INTERVALO_RENOVACAO, agora)
    checar("mas passa a renovar por tempo, mesmo sem defeito detectado",
           decisao is not None and decisao[0] == "renovacao periodica")
    checar("e a renovacao de rotina nao vira aviso no log",
           decisao is not None and decisao[1] is False)

    # Gancho do mouse atrasado em relacao ao Raw Input: o caso anormal.
    cap._visto_hook = agora - (ew.TOLERANCIA_VIGIA + 1)
    cap._visto_raw = agora
    decisao = cap._decidir(agora, agora)
    checar("mouse atras do Raw Input dispara reinstalacao",
           decisao is not None and "gancho do mouse" in decisao[0])
    checar("e essa vai como aviso", decisao is not None and decisao[1] is True)

    # Comandando outro PC: a renovacao tem de ficar curta, senao um programa
    # aberto depois (o cliente de Area de Trabalho Remota em tela cheia) fica na
    # frente na fila dos ganchos e o teclado para de atravessar ate' a proxima
    # renovacao -- que, no intervalo longo, e' um minuto inteiro.
    cap._visto_raw = cap._visto_hook = agora
    cap.em_disputa = lambda: True
    decisao = cap._decidir(agora + ew.INTERVALO_DISPUTA, agora)
    checar("comandando, renova no intervalo da disputa",
           decisao is not None and "rapida" in decisao[0])
    # A cadencia rapida foi RECUADA em 11/08: com 2s o servidor caiu tres vezes
    # em tres minutos, contra 7 horas limpas antes. Enquanto a corrupcao de heap
    # nao for localizada, agitar o subsistema dos ganchos nao compensa.
    checar("a cadencia da disputa nao e' mais agressiva que a normal",
           ew.INTERVALO_DISPUTA >= ew.INTERVALO_RENOVACAO,
           f"{ew.INTERVALO_DISPUTA}s vs {ew.INTERVALO_RENOVACAO}s")
    cap.em_disputa = lambda: False
    checar("em casa, o intervalo nao encurta",
           cap._decidir(agora + ew.INTERVALO_DISPUTA - 1, agora) is None)
    cap.em_disputa = lambda: 1 / 0  # dono com defeito nao pode derrubar o vigia
    checar("erro no sinal do dono nao quebra a decisao",
           cap._decidir(agora + ew.INTERVALO_RENOVACAO, agora) is not None)
    cap.em_disputa = lambda: False

    # A marcacao do teclado tem de valer tambem para evento nosso (com MARCA),
    # senao "ha' quanto tempo o gancho nao e' chamado" mede a coisa errada.
    fonte = inspect.getsource(ew.Captura._teclado)
    antes_da_marca = fonte.split("dwExtraInfo == MARCA")[0]
    checar("o gancho do teclado marca antes do filtro da MARCA",
           "_visto_teclado" in antes_da_marca)


def teste_raw_input_apos_religar() -> None:
    """Regressao: religar o servidor matava o mouse e deixava so' o teclado.

    A classe de janela do Raw Input vale para o processo inteiro e guarda o
    WNDPROC de quem a registrou. Parar e iniciar de novo cria uma Captura nova,
    o RegisterClass falha com ERROR_CLASS_ALREADY_EXISTS -- que e' tolerado --
    e a janela nascia apontando para o WNDPROC da instancia MORTA. O WM_INPUT
    ia para um objeto que nao comandava mais nada e o movimento sumia em
    silencio; o teclado sobrevivia porque os hooks sao reinstalados por
    instancia.

    Nao injeta nada e nao depende de mexer no mouse: pergunta ao Windows de quem
    e' o WNDPROC da janela, que e' a pergunta que separa os dois casos.
    """
    print("Raw Input sobrevive a religar o servidor")

    def endereco(proc) -> int:
        return ctypes.cast(proc, ctypes.c_void_p).value

    primeira = ew.Captura(lambda ev: False, lambda dx, dy: None)
    primeira.start()
    checar("1a captura instalou", primeira.pronta.wait(5))
    checar("1a captura registrou o Raw Input", primeira.raw_ativo)
    primeira.parar()

    segunda = ew.Captura(lambda ev: False, lambda dx, dy: None)
    segunda.start()
    checar("2a captura instalou", segunda.pronta.wait(5))
    checar("2a captura registrou o Raw Input", segunda.raw_ativo)
    # O nucleo: a janela da 2a instancia tem de despachar para a 2a instancia.
    dono = ew._ler_wndproc(segunda._hwnd, ew.GWLP_WNDPROC)
    checar("o WM_INPUT vai para a captura NOVA",
           dono == endereco(segunda._proc_janela))
    checar("e nao para a instancia morta",
           dono != endereco(primeira._proc_janela))
    segunda.parar()


def teste_hooks() -> None:
    print("hooks de baixo nivel")
    captura = ew.Captura(lambda ev: False)  # nunca bloqueia: seguro
    captura.start()
    checar("SetWindowsHookEx instalou", captura.pronta.wait(5))
    captura.parar()
    checar("hooks desinstalados ao parar", not captura.is_alive())


# -- roteamento do cursor ---------------------------------------------------


def teste_roteamento() -> None:
    print("roteamento do cursor entre PCs")
    x0, y0, largura, altura = ew.geometria_virtual()
    movidos: list = []
    borda.ew.mover_cursor = lambda x, y: movidos.append((x, y))
    enviados: list[tuple[str, dict]] = []
    ctl = borda.Controle(_layout_de_teste(), "B",
                         lambda destino, msg: enviados.append((destino, msg)))

    def na_borda(lado):
        pontos = {"direita": (x0 + largura - 1, 300), "esquerda": (x0, 300),
                  "cima": (600, y0), "baixo": (600, y0 + altura - 1)}
        return {"t": "mv", "pos": pontos[lado]}

    checar("sem ninguem conectado, a borda nao captura",
           ctl.tratar(na_borda("direita")) is False)
    ctl.conectados.update({"A", "C", "D"})

    checar("mouse no meio passa direto",
           ctl.tratar({"t": "mv", "pos": (600, 500)}) is False)
    checar("borda direita entrega o cursor a C",
           ctl.tratar(na_borda("direita")) is True)
    checar("mandou soltar modificadores locais",
           enviados[0] == (borda.LOCAL, {"t": "soltar_local"}))
    checar("C recebeu 'entrar' pela esquerda",
           enviados[1][0] == "C" and enviados[1][1]["de"] == "esquerda")
    checar("cursor registrado em C", ctl.atual == "C")

    # O movimento remoto vem do Raw Input, nao da posicao do hook.
    ctl.delta_bruto(17, -9)
    checar("delta bruto repassado ao PC atual",
           enviados[-1] == ("C", {"t": "mv", "dx": 17, "dy": -9}), str(enviados[-1]))
    antes = len(enviados)
    ctl.tratar({"t": "mv", "pos": (ctl.ancora[0] + 500, ctl.ancora[1])})
    checar("posicao do hook nao gera movimento em modo remoto",
           len(enviados) == antes)
    checar("tecla vai para C",
           ctl.tratar({"t": "key", "vk": 65, "sc": 30, "ext": False,
                       "down": True}) is True and enviados[-1][0] == "C")

    # C nao tem vizinho a' direita: o cursor tem de ficar em C
    enviados.clear()
    ctl.saiu_do_cliente("C", "direita", 0.4)
    checar("sem vizinho, o cursor fica onde estava", ctl.atual == "C")
    checar("e C e' reposicionado na propria borda",
           enviados[-1] == ("C", {"t": "entrar", "de": "direita", "rel": 0.4}))

    # C -> esquerda volta para B (o servidor)
    enviados.clear()
    ctl.saiu_do_cliente("C", "esquerda", 0.25)
    checar("voltou para o servidor", ctl.atual == "B")
    checar("C foi avisado de que perdeu o cursor",
           ("C", {"t": "soltar"}) in enviados)
    esperado = lay.ponto_de_entrada("direita", 0.25, x0, y0, largura, altura,
                                    borda.MARGEM)
    checar("cursor reposicionado na borda direita do servidor",
           movidos[-1] == (int(esperado[0]), int(esperado[1])), str(movidos[-1]))

    # outra aresta: a de cima leva a D (depois da trava anti-reentrada)
    time.sleep(borda.TRAVA_APOS_RETORNO + 0.05)
    ctl.tratar(na_borda("cima"))
    checar("borda de cima entrega o cursor a D", ctl.atual == "D")
    enviados.clear()
    ctl.saiu_do_cliente("D", "baixo", 0.5)
    checar("D -> baixo devolve ao servidor", ctl.atual == "B")

    # cliente que cai enquanto tem o cursor
    time.sleep(borda.TRAVA_APOS_RETORNO + 0.05)
    ctl.tratar(na_borda("direita"))
    checar("cursor em C de novo", ctl.atual == "C")
    ctl.cliente_caiu("C")
    checar("queda de C devolve o cursor ao servidor", ctl.atual == "B")
    checar("C saiu da lista de conectados", "C" not in ctl.conectados)

    # trava e panico
    checar("trava impede reentrar na hora", ctl.tratar(na_borda("cima")) is False)
    time.sleep(borda.TRAVA_APOS_RETORNO + 0.05)
    checar("reentra depois da trava expirar", ctl.tratar(na_borda("cima")) is True)
    borda.ew.modificador_pressionado = lambda vk: True  # simula Ctrl+Alt+Shift
    ctl.tratar({"t": "key", "vk": ew.VK_ESCAPE, "sc": 1, "ext": False, "down": True})
    checar("atalho de panico devolve o controle", ctl.atual == "B")


def teste_watchdog_devolve_comando() -> None:
    """Cliente que TRAVA (nao fecha o TCP) tem de devolver o comando ao servidor.

    O `_receber_cliente` so' limpa quando o `receber` levanta; um cliente travado
    deixa o `receber` pendurado para sempre. O watchdog (`_derrubar`, chamado por
    `_vigiar` quando o pong seca) cobre esse buraco. Aqui exercitamos o
    `_derrubar` isolado: com o cursor num cliente, derruba-lo devolve o controle.
    """
    print("watchdog: cliente travado devolve o comando ao servidor")
    import servidor as srvmod

    borda.ew.mover_cursor = lambda x, y: None  # nao mexe no cursor real
    enviados: list = []
    ctl = borda.Controle(_layout_de_teste(), "B",
                         lambda destino, msg: enviados.append((destino, msg)))
    ctl.conectados.update({"A", "C", "D"})

    # Servidor sem __init__: evita instalar hooks/ler cfg; so' o que _derrubar usa.
    srv = object.__new__(srvmod.Servidor)
    srv._lock = threading.Lock()
    srv.clientes = {}
    srv.ultimo_pong = {}
    srv.ao_mudar = lambda: None
    srv.controle = ctl
    # o audio nao e' o assunto deste teste (ver teste_conexao_muda)
    srv.audio_pedidos, srv._audio_enviado = {}, {}
    srv._refazer_audio = lambda: None

    # Leva o cursor para C (encosta na borda direita) e trava o C.
    x0, y0, largura, altura = ew.geometria_virtual()
    ctl.tratar({"t": "mv", "pos": (x0 + largura - 1, 300)})
    checar("cursor foi para C", ctl.atual == "C")

    class FakeConn:
        def __init__(self):
            self.fechado = False
            self.motivo_do_fecho = ""

        def fechar(self, motivo: str = ""):
            self.fechado = True
            self.motivo_do_fecho = motivo

    conn = FakeConn()
    srv.clientes["C"] = conn
    srv.ultimo_pong["C"] = 0.0  # muito antigo -> travado para o watchdog

    srv._derrubar("C", conn, "parou de responder (teste)")
    checar("o fecho fica marcado como nosso",
           "derrubado por nos" in conn.motivo_do_fecho, conn.motivo_do_fecho)
    checar("comando voltou ao servidor", ctl.atual == "B")
    checar("C saiu da lista de clientes", "C" not in srv.clientes)
    checar("socket do C foi fechado", conn.fechado is True)

    # Idempotente: derrubar de novo (ja' saiu) nao re-age nem explode.
    conn2 = FakeConn()
    srv._derrubar("C", conn2, "de novo")
    checar("derrubar repetido e' inofensivo", conn2.fechado is False)


def teste_quique() -> None:
    """Regressao: o cursor entra a MARGEM px da borda e um tremor de mao no
    sentido de volta devolvia o controle na hora -- o cursor mal aparecia."""
    print("quique na borda de entrada")
    enviados: list[dict] = []
    injetado: list[tuple] = []

    class ConnFalsa:
        def enviar(self, msg): enviados.append(msg)

    cli = cliente_falso(enviados, injetado)

    conn = ConnFalsa()
    cli._aplicar(conn, None, {"t": "entrar", "de": "direita", "rel": 0.5})
    checar("entrou perto da borda direita",
           abs(injetado[-1][0] - (2560 - 1 - alv.MARGEM)) < 1)

    enviados.clear()
    for _ in range(12):  # tremores no sentido da borda por onde entrou
        cli._aplicar(conn, None, {"t": "mv", "dx": 8, "dy": 0})
    checar("tremor de volta nao devolve o controle", enviados == [], str(enviados))

    cli._aplicar(conn, None, {"t": "mv", "dx": -alv.FOLGA_DE_ENTRADA - 10,
                              "dy": 0})
    checar("afastar-se da borda libera a volta", cli.alvo.pode_voltar is True)
    cli._aplicar(conn, None, {"t": "mv", "dx": 300, "dy": 0})
    checar("depois disso, voltar devolve o controle",
           len(enviados) == 1 and enviados[0]["dir"] == "direita", str(enviados))

    # Quem atravessa e quer voltar na hora, sem andar para dentro, nao pode
    # ficar presa: passado TRAVA_DE_ENTRADA a saida libera do mesmo jeito.
    enviados.clear()
    cli.remoto = cli.aguardando = False
    cli._aplicar(conn, None, {"t": "entrar", "de": "direita", "rel": 0.5})
    cli.alvo.entrou_em -= alv.TRAVA_DE_ENTRADA + 0.05  # simula o tempo passando
    enviados.clear()
    cli._aplicar(conn, None, {"t": "mv", "dx": 20, "dy": 0})
    checar("passada a trava de tempo, volta sem precisar andar para dentro",
           len(enviados) == 1 and enviados[0]["dir"] == "direita", str(enviados))

    # a aresta oposta nunca fica travada
    enviados.clear()
    injetado.clear()
    cli2 = cliente_falso(enviados, injetado)
    cli2._aplicar(conn, None, {"t": "entrar", "de": "direita", "rel": 0.5})
    enviados.clear()
    cli2._aplicar(conn, None, {"t": "mv", "dx": -5000, "dy": 0})
    checar("sair pela aresta oposta passa direto",
           len(enviados) == 1 and enviados[0]["dir"] == "esquerda", str(enviados))


def teste_movimento_bruto() -> None:
    """Regressao: o movimento remoto nao pode sair da posicao do hook.

    O hook so' informa posicao absoluta, ja' presa aos limites da tela; derivar
    delta de uma ancora exigia que o SetCursorPos tivesse sido aplicado, e
    chamado de dentro do callback ele nao e' confiavel -- o resultado eram
    deltas de meia tela atirando o cursor de borda em borda.
    """
    print("movimento por Raw Input")
    borda.ew.mover_cursor = lambda x, y: None
    enviados: list[tuple] = []
    lo = lay.Layout([lay.PC("SRV", "2", 2, 1, True), lay.PC("esq", "1", 1, 1)])
    ctl = borda.Controle(lo, "SRV", lambda d, m: enviados.append((d, m)))
    ctl.conectados.add("esq")

    ctl.delta_bruto(10, 10)
    checar("em modo local, delta bruto e' ignorado", enviados == [], str(enviados))

    ctl.tratar({"t": "mv", "pos": (ctl.x0, 300)})  # encosta na borda esquerda
    checar("cursor entregue ao vizinho da esquerda", ctl.atual == "esq")
    enviados.clear()

    # a posicao do hook fica presa na borda; antes isto virava dx = -meia tela
    for _ in range(3):
        ctl.tratar({"t": "mv", "pos": (ctl.x0, 300)})
    checar("posicao presa na borda nao gera movimento", enviados == [],
           str(enviados))

    ctl.delta_bruto(-12, 3)
    checar("delta relativo vai como veio",
           enviados == [("esq", {"t": "mv", "dx": -12, "dy": 3})], str(enviados))

    # encostar na borda continua nao movendo, mas o delta relativo continua indo
    enviados.clear()
    ctl.delta_bruto(-8, 0)
    ctl.delta_bruto(-8, 0)
    checar("movimento continuo mesmo com o cursor local imovel",
           enviados == [("esq", {"t": "mv", "dx": -8, "dy": 0})] * 2, str(enviados))


def teste_atalho_e_troca() -> None:
    """Atalho Ctrl+Alt+N e o aviso de troca de PC."""
    print("atalho de teclado e aviso de troca")
    borda.ew.mover_cursor = lambda x, y: None
    enviados: list[tuple] = []
    trocas: list[tuple] = []
    lo = lay.Layout([lay.PC("SRV", "1", 2, 1, True), lay.PC("esq", "2", 1, 1),
                     lay.PC("dir", "3", 3, 1)])
    ctl = borda.Controle(lo, "SRV", lambda d, m: enviados.append((d, m)))
    ctl.ao_trocar = lambda de, para: trocas.append((de, para))
    ctl.conectados.update({"esq", "dir"})

    pressionadas = {ew.VK_CONTROL, ew.VK_MENU}
    borda.ew.modificador_pressionado = lambda vk: vk in pressionadas

    def tecla(vk, down=True):
        return ctl.tratar({"t": "key", "vk": vk, "sc": 0, "ext": False,
                           "down": down})

    checar("Ctrl+Alt+2 leva ao 2o PC da lista", tecla(0x32) is True)
    checar("cursor foi para 'esq'", ctl.atual == "esq", ctl.atual)
    checar("entrada pelo centro, nao por borda",
           enviados[-1][1] == {"t": "entrar", "de": "centro", "rel": 0.5},
           str(enviados[-1]))
    checar("avisou a troca", trocas[-1] == ("SRV", "esq"), str(trocas))
    checar("o digito nao vaza no keyup", tecla(0x32, down=False) is True)

    checar("Ctrl+Alt+3 pula direto de um cliente para outro", tecla(0x33) is True)
    checar("cursor foi para 'dir'", ctl.atual == "dir", ctl.atual)
    checar("o PC anterior foi avisado de que perdeu o cursor",
           ("esq", {"t": "soltar"}) in enviados)

    checar("Ctrl+Alt+1 traz de volta ao servidor",
           tecla(0x31) is True and ctl.atual == "SRV")
    checar("indice sem PC correspondente e' ignorado",
           ctl._pc_do_atalho({"t": "key", "vk": 0x39, "down": True}) is None)

    pressionadas.add(ew.VK_SHIFT)
    checar("com Shift nao e' atalho de troca (e' o de panico)",
           ctl._pc_do_atalho({"t": "key", "vk": 0x32, "down": True}) is None)
    pressionadas.clear()
    checar("sem Ctrl+Alt o digito passa normalmente",
           ctl._pc_do_atalho({"t": "key", "vk": 0x32, "down": True}) is None)


def teste_layout_do_servidor() -> None:
    """O servidor e' a fonte unica: resolve o cliente por nome ou por IP."""
    print("layout vindo do servidor")
    lo = lay.Layout([lay.PC("SRV", "192.168.0.1", 2, 1, True),
                     lay.PC("PC-esq", "192.168.0.5", 1, 1)])
    checar("casa pelo nome",
           getattr(lo.por_nome("PC-esq"), "nome", None) == "PC-esq")
    checar("nome divergente casa pelo IP",
           getattr(lo.por_ip("192.168.0.5"), "nome", None) == "PC-esq")
    checar("o proprio servidor nao casa como cliente",
           lo.por_ip("192.168.0.1", ignorar="SRV") is None)
    checar("IP desconhecido nao casa", lo.por_ip("192.168.0.99") is None)

    ambiguo = lay.Layout([lay.PC("A", "10.0.0.1", 0, 0, True),
                          lay.PC("B", "10.0.0.9", 1, 0),
                          lay.PC("C", "10.0.0.9", 2, 0)])
    checar("IP repetido nao casa (ambiguo)", ambiguo.por_ip("10.0.0.9") is None)

    x, y = lay.ponto_de_entrada("centro", 0.5, 0, 0, 1000, 500)
    checar("entrada pelo centro fica no meio da tela", (x, y) == (500.0, 250.0),
           f"({x},{y})")


def teste_multi_monitor() -> None:
    """Buracos entre monitores: a posicao virtual nao pode parar neles.

    Arranjo usado: uma tela 1920x1080 em (0,0) e outra 1280x1024 em (1920,300),
    mais baixa e deslocada para baixo. O retangulo que envolve as duas vai de
    (0,0) a (3200,1324) e tem dois buracos: acima da segunda tela e abaixo da
    primeira.
    """
    print("varios monitores por PC")
    A = (0, 0, 1920, 1080)
    B = (1920, 300, 1280, 1024)
    telas = [A, B]
    x0, y0, largura, altura = 0, 0, 3200, 1324

    checar("ponto na tela A e' visivel", lay.dentro_de_algum(500, 500, telas))
    checar("ponto na tela B e' visivel", lay.dentro_de_algum(2500, 800, telas))
    checar("buraco acima de B nao e' visivel",
           not lay.dentro_de_algum(2500, 100, telas))
    checar("buraco abaixo de A nao e' visivel",
           not lay.dentro_de_algum(500, 1200, telas))

    checar("ponto ja' visivel nao e' mexido",
           lay.ponto_visivel(500, 500, telas) == (500, 500))
    px, py = lay.ponto_visivel(2500, 100, telas)
    checar("buraco acima de B cai na borda de cima de B", (px, py) == (2500, 300),
           f"({px},{py})")
    px, py = lay.ponto_visivel(500, 1200, telas)
    checar("buraco abaixo de A cai na borda de baixo de A",
           (px, py) == (500, 1079), f"({px},{py})")
    px, py = lay.ponto_visivel(3199, 50, telas)
    checar("canto superior direito do retangulo cai no ponto real mais proximo",
           lay.dentro_de_algum(px, py, telas), f"({px},{py})")

    # entrada por borda que cairia num buraco
    px, py = lay.ponto_de_entrada("direita", 0.0, x0, y0, largura, altura, 4, telas)
    checar("entrada pela direita no topo e' puxada para dentro de B",
           lay.dentro_de_algum(px, py, telas), f"({px},{py})")
    px, py = lay.ponto_de_entrada("baixo", 0.0, x0, y0, largura, altura, 4, telas)
    checar("entrada por baixo na esquerda e' puxada para dentro de A",
           lay.dentro_de_algum(px, py, telas), f"({px},{py})")
    for aresta in ("esquerda", "direita", "cima", "baixo"):
        for rel in (0.0, 0.25, 0.5, 0.75, 1.0):
            px, py = lay.ponto_de_entrada(aresta, rel, x0, y0, largura, altura,
                                          4, telas)
            if not lay.dentro_de_algum(px, py, telas):
                checar(f"entrada {aresta}/{rel} cai em tela", False, f"({px},{py})")
                break
        else:
            continue
        break
    else:
        checar("toda entrada, em qualquer aresta e altura, cai em tela", True)

    # Centro do atalho: monitor principal, e nao o centro do retangulo. Dois
    # arranjos mostram por que o centro do retangulo e' um lugar ruim.
    cx, cy = lay.centro_principal(telas, x0, y0, largura, altura)
    checar("centro do atalho fica no monitor principal", (cx, cy) == (960.0, 540.0),
           f"({cx},{cy})")
    checar("e esta' em tela", lay.dentro_de_algum(cx, cy, telas))

    # (a) duas telas iguais lado a lado: o centro do retangulo cai exatamente na
    #     divisa, onde um movimento minimo troca de monitor
    lado_a_lado = [(0, 0, 1920, 1080), (1920, 0, 1920, 1080)]
    checar("centro do retangulo cai na divisa entre as duas telas",
           3840 / 2 == lado_a_lado[1][0])
    checar("centro do atalho fica no meio do principal, longe da divisa",
           lay.centro_principal(lado_a_lado, 0, 0, 3840, 1080) == (960.0, 540.0))

    # (b) telas em diagonal: o centro do retangulo nao existe em tela nenhuma
    diagonal = [(0, 0, 1000, 1000), (2000, 2000, 1000, 1000)]
    checar("centro do retangulo cai num buraco",
           not lay.dentro_de_algum(1500, 1500, diagonal))
    ccx, ccy = lay.centro_principal(diagonal, 0, 0, 3000, 3000)
    checar("centro do atalho continua em tela", lay.dentro_de_algum(ccx, ccy, diagonal),
           f"({ccx},{ccy})")

    # um monitor so': nada muda
    unico = [(0, 0, 2560, 1080)]
    checar("com um monitor, ponto_visivel nao mexe em nada",
           lay.ponto_visivel(1234, 567, unico) == (1234, 567))
    checar("com um monitor, o centro e' o centro da tela",
           lay.centro_principal(unico, 0, 0, 2560, 1080) == (1280.0, 540.0))
    checar("sem lista de monitores, ponto_de_entrada segue como antes",
           lay.ponto_de_entrada("esquerda", 0.5, 0, 0, 1000, 500)
           == lay.ponto_de_entrada("esquerda", 0.5, 0, 0, 1000, 500, 4, None))


def teste_comando_do_cliente() -> None:
    """O cliente com teclado e mouse proprios pedindo e exercendo o comando."""
    print("comando vindo do cliente (lado cliente)")
    enviados: list[dict] = []
    injetado: list[tuple] = []
    cli = cliente_falso(enviados, injetado)
    cmd = cli.comando

    # 'esq' esta' na coluna 1 e SRV na 2: o vizinho da direita e' o servidor.
    checar("mouse no meio nao pede nada",
           cmd.tratar({"t": "mv", "pos": (600, 500)}) is False and enviados == [])
    engoliu = cmd.tratar({"t": "mv", "pos": (2559, 540)})
    checar("borda direita pede o comando",
           enviados and enviados[-1]["t"] == "assumir"
           and enviados[-1]["dir"] == "direita", str(enviados))
    checar("mas nao engole o evento antes de o servidor conceder",
           engoliu is False)

    enviados.clear()
    cmd.tratar({"t": "mv", "pos": (2559, 545)})
    checar("nao repete o pedido a cada tremida", enviados == [], str(enviados))

    # Sem o comando concedido, o teclado local continua sendo do proprio PC.
    tecla = {"t": "key", "vk": 65, "sc": 30, "ext": False, "down": True}
    checar("tecla local passa direto enquanto nao comandamos",
           cmd.tratar(tecla) is False)

    cmd.responder(True)
    checar("comando concedido", cmd.comandando is True)
    checar("cursor tirado da borda", injetado[-1] == (1280, 540), str(injetado))
    enviados.clear()
    checar("agora a tecla e' engolida", cmd.tratar(tecla) is True)
    checar("e vai para o servidor",
           enviados[-1] == {"t": "in", "ev": tecla}, str(enviados))
    enviados.clear()
    cmd.delta_bruto(13, -7)
    checar("movimento vai pelo Raw Input",
           enviados[-1] == {"t": "in", "ev": {"t": "mv", "dx": 13, "dy": -7}},
           str(enviados))
    checar("a posicao do hook e' engolida sem virar movimento",
           cmd.tratar({"t": "mv", "pos": (10, 10)}) is True)

    # Panico com o comando na mao: solta o bloqueio e avisa o servidor.
    enviados.clear()
    cliente.ew.modificador_pressionado = lambda vk: True
    cmd.tratar({"t": "key", "vk": ew.VK_ESCAPE, "sc": 1, "ext": False,
                "down": True})
    checar("panico larga o comando", cmd.comandando is False)
    checar("e avisa o servidor",
           {"t": "largar"} in enviados, str(enviados))
    cliente.ew.modificador_pressionado = ew.modificador_pressionado

    # O cursor voltando para ca': para de comandar sem pedir nada.
    cmd.comandando = True
    injetado.clear()
    cmd.devolver("direita", 0.5)
    checar("'devolver' encerra o comando", cmd.comandando is False)
    checar("e recoloca o cursor na borda direita",
           abs(injetado[-1][0] - (2560 - 1 - alv.MARGEM)) < 1, str(injetado))

    # Sendo comandado de fora, o mouse local fica solto e nao rouba o cursor.
    cli.remoto = True
    enviados.clear()
    cmd._liberado_em = 0.0
    cmd._pedido_em = 0.0
    checar("enquanto e' comandado, a borda local nao pede o comando",
           cmd.tratar({"t": "mv", "pos": (2559, 540)}) is False
           and enviados == [], str(enviados))


def teste_comando_no_servidor() -> None:
    """O servidor virando alvo do teclado de um cliente."""
    print("comando vindo do cliente (lado servidor)")
    x0, y0, largura, altura = ew.geometria_virtual()
    movidos: list = []
    borda.ew.mover_cursor = lambda x, y: movidos.append((x, y))
    enviados: list[tuple[str, dict]] = []
    ctl = borda.Controle(_layout_de_teste(), "B",
                         lambda destino, msg: enviados.append((destino, msg)))
    ctl.conectados.update({"A", "C", "D"})

    checar("no comeco quem comanda e' o servidor", ctl.comandante == "B")

    # A esta' a' esquerda de B: saindo pela direita, A pede o comando de B.
    ctl.pedir_comando("A", "direita", 0.5)
    checar("o comando passou para A", ctl.comandante == "A")
    checar("A foi avisado de que pode comandar",
           ("A", {"t": "comando", "ok": True}) in enviados, str(enviados))
    checar("o cursor ficou no servidor", ctl.atual == "B")
    checar("e o servidor virou alvo", ctl.sou_o_alvo is True)
    entrada = lay.ponto_de_entrada("esquerda", 0.5, x0, y0, largura, altura,
                                   alv.MARGEM)
    checar("cursor posto na borda esquerda do servidor",
           enviados[-1][0] == borda.LOCAL
           and abs(enviados[-1][1]["x"] - entrada[0]) < 1, str(enviados[-1]))

    # Input de A: o servidor injeta em si mesmo, nao manda para a rede.
    enviados.clear()
    ctl.do_comandante("A", {"t": "mv", "dx": 40, "dy": 0})
    checar("movimento de quem comanda vira injecao local",
           enviados[-1][0] == borda.LOCAL and enviados[-1][1]["t"] == "por_cursor",
           str(enviados[-1]))
    enviados.clear()
    tecla = {"t": "key", "vk": 66, "sc": 48, "ext": False, "down": True}
    ctl.do_comandante("A", tecla)
    checar("tecla de quem comanda tambem",
           enviados[-1] == (borda.LOCAL, {"t": "injetar", "ev": tecla}),
           str(enviados[-1]))
    enviados.clear()
    ctl.do_comandante("C", {"t": "mv", "dx": 500, "dy": 0})
    checar("input de quem NAO comanda e' ignorado", enviados == [], str(enviados))

    # Empurrando para a direita: C e' vizinho de B daquele lado.
    enviados.clear()
    ctl.do_comandante("A", {"t": "mv", "dx": largura + 500, "dy": 0})
    checar("o cursor atravessa para C", ctl.atual == "C")
    checar("C recebeu 'entrar', nao 'devolver'",
           any(d == "C" and m.get("t") == "entrar" for d, m in enviados),
           str(enviados))
    checar("A continua comandando", ctl.comandante == "A")
    enviados.clear()
    ctl.do_comandante("A", {"t": "mv", "dx": 5, "dy": 0})
    checar("agora o movimento e' repassado a C",
           enviados[-1] == ("C", {"t": "mv", "dx": 5, "dy": 0}), str(enviados))

    # De C para a esquerda -> B; de B para a esquerda -> A, que e' quem comanda.
    enviados.clear()
    ctl.saiu_do_cliente("C", "esquerda", 0.5)
    checar("voltou ao servidor como alvo",
           ctl.atual == "B" and ctl.sou_o_alvo is True)
    enviados.clear()
    ctl.do_comandante("A", {"t": "mv", "dx": -(largura + 500), "dy": 0})
    checar("o cursor volta para quem comanda", ctl.atual == "A")
    checar("e A recebe 'devolver', nao 'entrar'",
           any(d == "A" and m.get("t") == "devolver" for d, m in enviados),
           str(enviados))

    # Mexer no teclado/mouse do servidor traz o comando de volta.
    enviados.clear()
    checar("input fisico daqui nao e' engolido",
           ctl.tratar({"t": "mv", "pos": (600, 500)}) is False)
    checar("mas UM tremor de mouse nao rouba o comando", ctl.comandante == "A")
    # Um gesto de verdade: mais que LIMIAR_RETOMADA px somados.
    ctl.tratar({"t": "mv", "pos": (600 + borda.LIMIAR_RETOMADA + 5, 500)})
    checar("e o comando volta para o servidor", ctl.comandante == "B")
    checar("A foi avisado de que perdeu o comando",
           any(d == "A" and m.get("t") == "comando" and m.get("ok") is False
               for d, m in enviados), str(enviados))

    # Queda de quem comanda nao pode deixar o servidor esperando para sempre.
    ctl.pedir_comando("A", "direita", 0.5)
    checar("A comanda de novo", ctl.comandante == "A")
    ctl.cliente_caiu("A")
    checar("queda de quem comanda devolve o comando", ctl.comandante == "B")


def teste_inicio_automatico() -> None:
    """O inicio automatico tem de sobreviver ao boot e a tela de bloqueio.

    Dois enganos custaram isso antes, e os dois eram silenciosos:

      * a entrada de `HKCU\\...\\Run` chamava o executavel SEM `--sem-janela`:
        no melhor caso o logon abriria a janela de configuracao e pararia ali;
      * e nem chegava a abrir, porque o .exe pede elevacao e o Windows descarta
        entrada de Run que pede UAC -- nao ha' como mostrar o prompt no logon.

    O caminho de verdade e' o servico. Aqui checamos o que da' para checar sem
    reiniciar a maquina: as linhas de comando, a leitura do desktop de entrada
    e o bilhete que o agente deixa para o servico.
    """
    print("inicio automatico (servico e desktop de entrada)")
    import os
    import tempfile

    import servico as svc
    import sessao_win as sw

    checar("o comando do registro sobe sem janela",
           "--sem-janela" in conf._comando_de_inicio(),
           conf._comando_de_inicio())

    _exe, comando = svc._binario()
    checar("o supervisor e' chamado com --servico", "--servico" in comando)
    _exe, agente = svc.linha_do_agente("Winlogon")
    checar("o agente recebe o desktop pedido",
           "--agente" in agente and '--desktop "Winlogon"' in agente, agente)

    # A tarefa agendada. Cada ajuste aqui ja' foi um jeito de nao funcionar:
    # sem BootTrigger nao sobe antes do login; sem SYSTEM nao alcanca o desktop
    # seguro; com o ExecutionTimeLimit padrao o Windows mata tudo em 3 dias.
    import xml.etree.ElementTree as ET
    NS = {"t": "http://schemas.microsoft.com/windows/2004/02/mit/task"}
    arvore = ET.fromstring(svc.xml_da_tarefa().replace('encoding="UTF-16"',
                                                       'encoding="UTF-8"'))

    def campo(caminho: str) -> str:
        achado = arvore.find(f".//t:{caminho}", NS)
        return "" if achado is None else (achado.text or "")

    checar("a tarefa dispara no boot",
           arvore.find(".//t:BootTrigger", NS) is not None)
    # So' com o gatilho de boot, um supervisor que morresse ficava morto ate' a
    # maquina ser reiniciada DE VERDADE. Aconteceu em 25/09/2026 no PC da
    # esquerda: caiu, a tarefa o levantou uma vez, caiu de novo, e passou dois
    # dias sem ninguem chama-lo.
    checar("e tambem no logon (maquina que dorme nao da' boot)",
           arvore.find(".//t:LogonTrigger", NS) is not None)
    checar("como SYSTEM, pelo SID (o nome da conta e' traduzido)",
           campo("UserId") == "S-1-5-18", campo("UserId"))
    checar("com privilegio maximo",
           campo("RunLevel") == "HighestAvailable")
    checar("sem limite de tempo de execucao",
           campo("ExecutionTimeLimit") == "PT0S", campo("ExecutionTimeLimit"))
    checar("e roda na bateria tambem",
           campo("DisallowStartIfOnBatteries") == "false")
    checar("nao empilha um segundo supervisor",
           campo("MultipleInstancesPolicy") == "IgnoreNew")
    checar("a acao e' o executavel com --servico",
           campo("Command") and "--servico" in campo("Arguments"),
           f"{campo('Command')} {campo('Arguments')}")

    # O juiz de verdade e' o proprio Agendador: carregar a definicao valida
    # contra o schema dele sem registrar nada (e sem exigir Administrador).
    # Conferir so' com ElementTree deixaria passar XML bem-formado que o
    # Windows recusaria na hora de instalar -- e a recusa apareceria no PC do
    # usuario, nao aqui.
    try:
        import win32com.client
        agendador = win32com.client.Dispatch("Schedule.Service")
        agendador.Connect()
        definicao = agendador.NewTask(0)
        definicao.XmlText = svc.xml_da_tarefa()
        tipos = {definicao.Triggers.Item(i + 1).Type
                 for i in range(definicao.Triggers.Count)}
        checar("o Agendador do Windows aceita a definicao", True)
        checar("e enxerga os dois gatilhos (8=boot, 9=logon)",
               tipos == {8, 9}, str(sorted(tipos)))
        checar("com privilegio maximo (RunLevel 1)",
               definicao.Principal.RunLevel == 1)
    except Exception as exc:
        checar("o Agendador do Windows aceita a definicao", False, str(exc)[:70])

    # Ler o desktop de entrada e' o que decide relancar ou nao. Se voltasse um
    # nome diferente do desktop do proprio processo, o agente sairia em laco.
    entrada = sw.desktop_de_entrada()
    meu = sw.meu_desktop()
    checar("da' para ler o desktop de entrada", bool(entrada), str(entrada))
    checar("e ele bate com o desktop deste processo",
           bool(entrada) and bool(meu) and entrada.lower() == meu.lower(),
           f"{entrada} / {meu}")
    checar("a sessao do console nao e' a sessao 0",
           sw.sessao_do_console() not in (None, 0), str(sw.sessao_do_console()))
    checar("o codigo de troca de desktop nao colide com erro comum",
           sw.SAIDA_TROCOU_DESKTOP not in (0, 1, 2))

    # O bilhete: o servico nao consegue ler o desktop de entrada da sessao 0,
    # entao quem o le' e' o agente, que deixa o nome por escrito antes de sair.
    with tempfile.TemporaryDirectory() as tmp:
        salvo = conf._pasta_de_saida
        conf._pasta_de_saida = pathlib.Path(tmp)
        try:
            checar("sem bilhete, o servico usa o desktop padrao",
                   svc._ler_desktop() == svc.DESKTOP_PADRAO)
            svc._gravar_desktop("Winlogon")
            checar("com bilhete, ele nasce no desktop pedido",
                   svc._ler_desktop() == "Winlogon")
            svc._gravar_desktop("")
            checar("bilhete vazio nao vira desktop invalido",
                   svc._ler_desktop() == svc.DESKTOP_PADRAO)
        finally:
            conf._pasta_de_saida = salvo

    # A config tem de ir para o lado do .exe: o servico roda como SYSTEM e o
    # %APPDATA% dele nao e' o do usuario -- de la' o motor subiria sem chave.
    with tempfile.TemporaryDirectory() as tmp:
        salvo = conf.pasta_do_executavel
        conf.pasta_do_executavel = lambda: pathlib.Path(tmp)
        try:
            destino = conf.gravar_ao_lado_do_executavel(
                {"chave": "abc", "porta": 24810, "capturar": True})
            texto = destino.read_text(encoding="utf-8")
            checar("a config vai para a pasta do executavel",
                   destino == pathlib.Path(tmp) / "config.json")
            checar("com a chave que o servico precisa", '"chave"' in texto)
            checar("e sem o 'capturar', que e' so' da linha de comando",
                   "capturar" not in texto)
            checar("o caminho_config passa a preferir esse arquivo",
                   conf.caminho_config() == destino)
        finally:
            conf.pasta_do_executavel = salvo


def teste_instancia_unica() -> None:
    """Dois motores nesta maquina travam o teclado -- e sem dizer por que.

    Aconteceu em 19/08/2026: a janela auto-iniciava pelo `iniciar_ao_abrir` e o
    inicio automatico subia o segundo servidor por cima. Os dois jogos de hooks
    se estorvaram, o teclado travou, e o outro PC ficou entrando e saindo numa
    reconexao sem fim -- `WinError 10038` a cada 3 s no log. Nada apontava a
    causa. A trava e' o que impede a repeticao.
    """
    print("trava de instancia unica")
    import motor as mt

    checar("a trava vale para a maquina toda, nao para a sessao",
           mt.TRAVA.startswith("Global\\"), mt.TRAVA)

    # Nome proprio do teste: com o programa aberto nesta maquina, a trava de
    # verdade esta' tomada -- e' ela funcionando, nao uma falha.
    nome = mt.TRAVA + "-teste"
    primeira, consegui = mt._tomar_a_trava(nome)
    checar("o primeiro motor pega a trava", consegui)
    try:
        _segunda, de_novo = mt._tomar_a_trava(nome)
        checar("o segundo nao pega", not de_novo)
    finally:
        primeira.Close()
    terceira, depois = mt._tomar_a_trava(nome)
    checar("e a trava e' devolvida ao parar", depois)
    if terceira is not None:
        terceira.Close()

    # Sonda informativa na trava de verdade. Sem assercao: o resultado depende
    # de o programa estar aberto agora, e de este teste rodar elevado ou nao --
    # um processo comum nem enxerga o mutex que o .exe elevado criou.
    real, livre = mt._tomar_a_trava()
    if real is not None:
        real.Close()
        print("       (trava de verdade livre)")
    elif not livre:
        print("       (trava de verdade tomada: o programa esta' rodando)")
    else:
        print("       (trava de verdade inacessivel deste processo)")

    # Tipo proprio: quem chama tem de saber diferenciar "ja' esta' rodando" de
    # "configuracao incompleta". Foi a mensagem errada que custou o diagnostico.
    checar("o erro de instancia dupla nao se confunde com config invalido",
           issubclass(mt.JaRodando, Exception)
           and not issubclass(mt.JaRodando, ValueError))


def teste_recebidos_do_usuario_certo() -> None:
    r"""Arquivo colado tem de cair onde quem cola consegue ler.

    Falha de 19/08/2026: com o inicio automatico ligado, o agente roda como
    SYSTEM e gravava os arquivos recebidos em
    C:\Windows\system32\config\systemprofile\AppData\Roaming\...
    Chegavam inteiros, o clipboard recebia esses caminhos, e colar no
    Explorador dava acesso negado -- sem uma linha de erro em lugar nenhum.
    """
    print("pasta de recebidos (quem cola x quem roda)")
    import tempfile

    import sessao_win as sw

    salvo = sw.appdata_do_usuario_do_console
    try:
        with tempfile.TemporaryDirectory() as tmp:
            # Como SYSTEM: o resolvedor acha o %APPDATA% do usuario do console.
            sw.appdata_do_usuario_do_console = lambda: pathlib.Path(tmp)
            destino = arquivos.pasta_de_recebidos()
            checar("como SYSTEM, grava no %APPDATA% de quem esta' logado",
                   pathlib.Path(tmp) in destino.parents, str(destino))
            checar("dentro da pasta do programa, nao solto no perfil",
                   destino.parent.name == conf.APP_ARQUIVO, destino.parent.name)
            checar("e a pasta e' criada de verdade", destino.is_dir())

        # Como a janela do proprio usuario: nao ha' privilegio para consultar a
        # sessao, e o %APPDATA% de sempre ja' e' o certo.
        sw.appdata_do_usuario_do_console = lambda: None
        destino = arquivos.pasta_de_recebidos()
        checar("como usuario comum, segue no %APPDATA% de sempre",
               destino == conf.pasta_de_dados() / "recebidos", str(destino))
    finally:
        sw.appdata_do_usuario_do_console = salvo


def teste_reenvio_apos_falha_de_envio() -> None:
    """Copiar a MESMA coisa de novo tem de funcionar depois de um envio falho.

    E' a queixa "o clipboard para de funcionar". O poller gravava a impressao
    do conteudo ANTES de mandar; se o envio falhava (a conexao caiu naquele
    instante), a impressao do que nao foi ficava gravada. Copiar a mesma coisa
    de novo -- que e' exatamente o que a pessoa faz quando percebe que nao
    colou -- batia com essa impressao e era ignorado. Para sempre, ate' copiar
    outra coisa qualquer.
    """
    print("reenvio depois de um envio que falhou")
    enviados: list[dict] = []
    falhar = [True]

    def enviar(msg: dict) -> None:
        if falhar[0]:
            raise OSError("a conexao caiu bem agora")
        enviados.append(msg)

    def copiar(texto: str) -> None:
        cw.escrever({"t": "clip", "fmt": "texto", "dados": texto})

    def esperar(condicao, prazo: float = 6.0) -> bool:
        limite = time.time() + prazo
        while time.time() < limite:
            if condicao():
                return True
            time.sleep(0.1)
        return False

    guardado = None
    try:
        guardado = cw.ler()
    except Exception:
        pass

    parar = threading.Event()
    sinc = cw.Sincronizador(enviar, parar)
    sinc.start()
    try:
        # Esperar a thread registrar a sequencia inicial. Sem isto a primeira
        # copia entra ANTES de o poller ter a referencia, ele nasce ja' a
        # vendo como "o estado atual" e nao ha' ciclo nenhum -- o teste passava
        # ou falhava conforme o escalonador.
        esperar(lambda: sinc._sequencia is not None)
        texto = f"kvm-teste-{int(time.time())}"
        copiar(texto)
        checar("o envio falho e' percebido", esperar(lambda: sinc._falhas >= 1),
               f"falhas={sinc._falhas}")
        checar("e a impressao do que nao foi NAO fica gravada",
               sinc._ultima is None, str(sinc._ultima)[:16])

        # A pessoa copia a mesma coisa de novo; agora a conexao esta' de pe'.
        falhar[0] = False
        copiar(texto)
        checar("copiar o mesmo texto de novo agora atravessa",
               esperar(lambda: any(m.get("dados") == texto for m in enviados)),
               f"{len(enviados)} enviado(s)")
    finally:
        parar.set()
        sinc.join(timeout=3)
        if guardado is not None:
            try:
                cw.escrever(guardado)  # devolve o clipboard de quem rodou
            except Exception:
                pass


def teste_leitura_com_paciencia() -> None:
    """Uma olhada so' no clipboard perde copia de programa que publica em etapas.

    Visto no log em 31/08/2026: "copiaram um formato que nao sei mandar" e, no
    MESMO segundo, "clipboard enviado (texto)" -- tinhamos pego o meio da
    publicacao. Ali recuperou porque houve um segundo SetClipboardData mexendo
    na sequencia; quando nao ha', a sequencia ja' foi confirmada e a copia se
    perde inteira.
    """
    print("leitura do clipboard com paciencia")
    olhadas = [0]

    def ler_que_demora_a_aparecer():
        olhadas[0] += 1
        if olhadas[0] < 3:
            return None  # o programa ainda nao publicou o texto
        return {"t": "clip", "fmt": "texto", "dados": "chegou na terceira"}

    sinc = cw.Sincronizador(lambda _m: None, threading.Event())
    salvo = cw.ler
    try:
        cw.ler = ler_que_demora_a_aparecer
        msg = sinc._ler_com_paciencia()
        checar("insiste ate' o conteudo aparecer",
               msg is not None and msg["dados"] == "chegou na terceira",
               f"{olhadas[0]} olhada(s)")

        olhadas[0] = 0
        cw.ler = lambda: None  # formato que realmente nao sabemos levar
        checar("mas desiste quando nao ha' o que levar",
               sinc._ler_com_paciencia() is None)
        checar("sem insistir para sempre",
               olhadas[0] == 0 and cw.TENTATIVAS_DE_LEITURA <= 8,
               f"teto de {cw.TENTATIVAS_DE_LEITURA} olhadas")
    finally:
        cw.ler = salvo

    # O log tem de dizer O QUE foi copiado; "nao sei mandar" sozinho nao leva
    # a lugar nenhum.
    cw.escrever({"t": "clip", "fmt": "texto", "dados": "sonda de formatos"})
    formatos = cw.formatos_no_clipboard()
    checar("os formatos do clipboard saem por nome",
           "CF_UNICODETEXT" in formatos, ", ".join(formatos))


def teste_leitura_por_ole() -> None:
    """Conteudo publicado por OLE tem de ser lido mesmo assim.

    Em 08/09/2026 toda copia feita no PC da esquerda registrava
    "(no clipboard: DataObject)" e nada atravessava: o programa de origem
    publicava com OleSetClipboard, e ali o clipboard CRU tem so' o marcador --
    as formas de verdade sao renderizadas sob demanda pelo IDataObject. O outro
    PC, com o mesmo binario e a mesma conta SYSTEM, copiava normalmente; nao
    era o SYSTEM nem a rede.
    """
    print("leitura pela via OLE (IDataObject)")

    ida = ["C:" + chr(92) + "temp" + chr(92) + "um.txt",
           "C:" + chr(92) + "temp" + chr(92) + "dois.txt"]
    checar("CF_HDROP cru vai e volta",
           arquivos.ler_hdrop(arquivos.montar_hdrop(ida)) == ida)
    checar("e lixo nao vira caminho", arquivos.ler_hdrop(b"curto") == [])

    cw.escrever({"t": "clip", "fmt": "texto", "dados": "sonda-do-ole"})
    lido = cw._ler_por_ole()
    checar("o texto do clipboard sai pelo IDataObject",
           lido is not None and lido.get("dados") == "sonda-do-ole",
           str(lido)[:50])

    # O que importa de verdade: quando o clipboard cru nao tem nada que
    # conhecamos, a leitura TEM de cair no plano B em vez de desistir.
    salvo_disponivel = cw.wcb.IsClipboardFormatAvailable
    salvo_ole = cw._ler_por_ole
    try:
        cw.wcb.IsClipboardFormatAvailable = lambda _f: False
        cw._ler_por_ole = lambda: {"t": "clip", "fmt": "texto",
                                   "dados": "veio-do-plano-b"}
        lido = cw._ler_uma_vez()
        checar("sem formato conhecido no cru, a leitura tenta o OLE",
               lido is not None and lido.get("dados") == "veio-do-plano-b",
               str(lido)[:50])
    finally:
        cw.wcb.IsClipboardFormatAvailable = salvo_disponivel
        cw._ler_por_ole = salvo_ole


def teste_identidade_herdada() -> None:
    """Config copiado do outro PC nao pode fazer esta maquina se achar aquela.

    Em 08/09/2026 os dois PCs subiram como SERVIDOR e nada conectava. Chave
    igual, porta igual, layout igual -- o que entregou foi o farol, com os dois
    anunciando o MESMO nome. O config.json tinha ido junto na copia do
    executavel, e como ele ganha do %APPDATA%, o outro PC herdou a identidade.

    Quem desempata e' o IP: e' o unico dado do layout que fala da maquina, e
    nao do arquivo copiado.
    """
    print("identidade herdada de outro PC")
    import redes as rd

    placas = rd.listar()
    if not placas:
        checar("ha' placa de rede para o teste", False)
        return
    meu_ip = placas[0].ip

    cfg = {"este_pc": "PC-DO-OUTRO",
           "pcs": [{"nome": "PC-DO-OUTRO", "ip": "10.99.99.99", "servidor": True},
                   {"nome": "ESTA-MAQUINA", "ip": meu_ip, "servidor": False}]}
    aviso = conf.corrigir_identidade(cfg)
    checar("assume o PC cujo IP e' desta maquina",
           cfg["este_pc"] == "ESTA-MAQUINA", cfg["este_pc"])
    checar("e diz no log o que fez", "PC-DO-OUTRO" in aviso and "ESTA-MAQUINA" in aviso)

    certo = {"este_pc": "ESTA-MAQUINA",
             "pcs": [{"nome": "ESTA-MAQUINA", "ip": meu_ip, "servidor": True}]}
    checar("nao mexe quando ja' esta' certo",
           conf.corrigir_identidade(certo) == ""
           and certo["este_pc"] == "ESTA-MAQUINA")

    # IP desatualizado e' comum e nao autoriza trocar a identidade de ninguem.
    fora = {"este_pc": "X", "pcs": [{"nome": "X", "ip": "10.99.99.99"}]}
    checar("nenhum IP batendo: nao arrisca",
           conf.corrigir_identidade(fora) == "" and fora["este_pc"] == "X")

    checar("config vazio nao quebra",
           conf.corrigir_identidade({"este_pc": "X", "pcs": []}) == "")


def teste_registro_sem_ruido() -> None:
    """O painel Registro nao pode ser afogado pelas travessias.

    Sao varias por segundo enquanto se trabalha. Em 08/09/2026 elas encheram o
    painel e o arquivo, e atrapalharam um diagnostico de verdade. Foram para
    DEBUG -- o que importa (quedas, recusas, erros) continua em INFO/WARNING.
    """
    print("registro sem o ruido das travessias")
    import logging as lg

    class Coletor(lg.Handler):
        def __init__(self):
            super().__init__()
            self.linhas: list[str] = []

        def emit(self, registro):
            self.linhas.append(registro.getMessage())

    coletor = Coletor()
    raiz = lg.getLogger()
    nivel = raiz.level
    raiz.addHandler(coletor)
    raiz.setLevel(lg.INFO)
    try:
        bd = lg.getLogger("borda")
        bd.debug("cursor -> PC-esq (entrando pela direita, rel=0.32)")
        bd.info("uma queda de verdade")
        bd.warning("um aviso de verdade")
        checar("travessia nao aparece no nivel normal",
               not any("cursor ->" in l for l in coletor.linhas),
               str(coletor.linhas))
        checar("mas o que importa continua aparecendo",
               len(coletor.linhas) == 2, str(coletor.linhas))

        coletor.linhas.clear()
        raiz.setLevel(lg.DEBUG)  # e' o que --verboso faz
        bd.debug("cursor -> PC-esq (entrando pela direita, rel=0.32)")
        checar("e com --verboso as travessias voltam",
               any("cursor ->" in l for l in coletor.linhas))
    finally:
        raiz.removeHandler(coletor)
        raiz.setLevel(nivel)

    fonte = pathlib.Path("borda.py").read_text(encoding="utf-8")
    checar("nenhuma travessia ficou em INFO",
           'log.info("cursor -> ' not in fonte)


def teste_bandeja_do_agente_abre() -> None:
    """O icone do agente tem de FAZER alguma coisa.

    Com o inicio automatico ligado o unico icone na bandeja e' o do agente, e
    ele nasceu (v2.1.5) so' com o estado. Clicar nao fazia nada, e para quem
    usa o programa "nao abre mais" -- era o icone certo, sem a acao que se
    espera dele.
    """
    print("bandeja do agente")
    import inspect

    import bandeja
    import servico as svc

    assinatura = inspect.signature(bandeja.criar)
    checar("bandeja.criar aceita menu sem acoes", "acoes" in assinatura.parameters)

    fonte = inspect.getsource(svc.rodar_agente)
    checar("o agente cria a bandeja COM acao de abrir",
           "_abrir_janela" in fonte and "acoes=True" in fonte)
    checar("e existe o que abrir", callable(svc._abrir_janela))

    # Sem sessao no console nao ha' onde abrir: tem de desistir sem estourar.
    salvo = svc.sessao_win.sessao_do_console
    try:
        svc.sessao_win.sessao_do_console = lambda: None
        svc._abrir_janela()  # nao pode levantar
        checar("sem sessao no console, nao estoura", True)
    except Exception as exc:
        checar("sem sessao no console, nao estoura", False, str(exc))
    finally:
        svc.sessao_win.sessao_do_console = salvo

    class MotorFalso:
        def resumo(self):
            return "parado"

        def ativo(self):
            return False

    icone = bandeja.criar(lambda: None, None, MotorFalso(), acoes=False)
    checar("icone sem acoes ainda e' criado", icone is not None)
    if icone is not None:
        icone.stop()


def teste_plano_b_explica_a_falha() -> None:
    """Quando o OLE nao entrega, o log tem de dizer ONDE parou.

    Duas vezes seguidas a causa ficou escondida em DEBUG e o diagnostico andou
    em circulo. "O OLE falhou" e "o OLE respondeu e nao tem o que levar" sao
    problemas diferentes.
    """
    print("o plano B explica a propria falha")
    import inspect

    fonte = inspect.getsource(cw._ler_por_ole)
    checar("falha do OleGetClipboard sai em INFO",
           'log.info("o OLE nao entregou' in fonte)
    checar("IDataObject sem o que levar tambem sai em INFO",
           "so' oferece" in fonte)
    checar("nada da falha ficou em DEBUG", "log.debug" not in fonte)
    checar("os formatos saem por nome, nao por numero",
           cw._nome_do_formato(13) == "CF_UNICODETEXT"
           and cw._nome_do_formato(15) == "CF_HDROP",
           f"{cw._nome_do_formato(13)}, {cw._nome_do_formato(15)}")


def teste_contagem_de_uso() -> None:
    """Teclas e cliques por PC, por dia, com media por minuto ativo.

    Conta no SERVIDOR porque so' ele sabe o DESTINO de cada evento. E grava em
    disco porque, com o inicio automatico ligado, o agente morre e nasce a cada
    bloqueio de tela -- contagem so' na memoria zeraria varias vezes por dia.
    """
    print("contagem de uso (teclas e cliques por PC)")
    import tempfile

    import contador as ct

    with tempfile.TemporaryDirectory() as tmp:
        arquivo = pathlib.Path(tmp) / "uso.json"
        c = ct.Contador(arquivo)

        for n in range(10):
            c.registrar("PC-A", {"t": "key", "vk": 65 + n, "down": True})
            c.registrar("PC-A", {"t": "key", "vk": 65 + n, "down": False})
        c.registrar("PC-A", {"t": "btn", "b": "esq", "down": True})
        c.registrar("PC-B", {"t": "btn", "b": "esq", "down": True})
        c.registrar("PC-A", {"t": "mv", "pos": (1, 2)})
        c.registrar("PC-A", {"t": "whl", "d": 120})

        por_pc = {linha["pc"]: linha for linha in c.resumo()}
        checar("conta a tecla uma vez, nao duas",
               por_pc["PC-A"]["teclas"] == 10, por_pc["PC-A"]["teclas"])
        checar("conta o clique", por_pc["PC-A"]["cliques"] == 1)
        checar("movimento e roda nao sao digitacao nem clique",
               por_pc["PC-A"]["teclas"] + por_pc["PC-A"]["cliques"] == 11)
        checar("separa por PC", por_pc["PC-B"]["cliques"] == 1
               and por_pc["PC-B"]["teclas"] == 0)
        checar("media por minuto ativo", por_pc["PC-A"]["por_minuto"] == 11.0,
               por_pc["PC-A"]["por_minuto"])

        # Sobreviver ao reinicio e' o ponto: o agente renasce a cada bloqueio.
        c.gravar()
        renascido = ct.Contador(arquivo)
        checar("a contagem sobrevive ao reinicio do processo",
               renascido.resumo()[0]["teclas"] == 10)

        # Parar de contar.
        renascido.ativo = False
        renascido.registrar("PC-A", {"t": "key", "vk": 90, "down": True})
        checar("parado, nao soma", renascido.resumo()[0]["teclas"] == 10)
        renascido.ativo = True
        renascido.registrar("PC-A", {"t": "key", "vk": 90, "down": True})
        checar("religado, volta a somar", renascido.resumo()[0]["teclas"] == 11)

        # SEGURAR A TECLA NAO E' DIGITAR VARIAS VEZES. O Windows repete o
        # keydown enquanto ela fica presa; sem guarda, segurar por dois
        # segundos entrava como dezenas de toques e o numero perdia o sentido.
        renascido.limpar()
        for _ in range(40):
            renascido.registrar("PC-A", {"t": "key", "vk": 65, "down": True})
        checar("tecla segurada conta UMA vez",
               renascido.resumo()[0]["teclas"] == 1,
               renascido.resumo()[0]["teclas"])
        renascido.registrar("PC-A", {"t": "key", "vk": 65, "down": False})
        renascido.registrar("PC-A", {"t": "key", "vk": 65, "down": True})
        checar("soltar e apertar de novo conta outra",
               renascido.resumo()[0]["teclas"] == 2)
        # Combinacao: teclas diferentes presas ao mesmo tempo sao toques
        # distintos, nao repeticao.
        renascido.registrar("PC-A", {"t": "key", "vk": 16, "down": True})
        renascido.registrar("PC-A", {"t": "key", "vk": 67, "down": True})
        checar("Shift+C conta as duas", renascido.resumo()[0]["teclas"] == 4)
        # Segurar o botao do mouse tambem nao vira varios cliques.
        renascido.limpar()
        for _ in range(5):
            renascido.registrar("PC-A", {"t": "btn", "b": "esq", "down": True})
            renascido.registrar("PC-A", {"t": "btn", "b": "esq", "down": False})
        checar("cinco cliques sao cinco", renascido.resumo()[0]["cliques"] == 5)

        renascido.limpar()
        checar("limpar zera tudo", renascido.resumo() == [])
        checar("e o zero vai para o disco",
               ct.Contador(arquivo).resumo() == [])

    # A contagem sai do ponto que conhece o destino do evento -- e o padrao e'
    # inofensivo, para o Controle funcionar sem contador nenhum.
    fonte = pathlib.Path("borda.py").read_text(encoding="utf-8")
    checar("o Controle nasce com contagem inofensiva",
           "self.contar = lambda pc, ev: None" in fonte)
    checar("conta o que fica neste PC e o que vai para outro",
           fonte.count("self.contar(self.eu, ev)") >= 2
           and fonte.count("self.contar(self.atual, ev)") >= 2)


def teste_sair_da_bandeja() -> None:
    """"Sair" tem de encerrar, ou nao existir.

    Em 23/09/2026: o agente montava o menu com acoes=True e ao_sair=None, entao
    o item "Sair" chamava `None()` e estourava calado. Pior, com o inicio
    automatico ligado ha' DOIS icones iguais na bandeja -- o do agente e o da
    janela --, e o unico que encerra de verdade e' o do agente: matar so' o
    agente nao adianta, o supervisor o relanca em segundos.
    """
    print("sair pela bandeja")
    import inspect

    import bandeja
    import servico as svc

    class MotorFalso:
        def resumo(self):
            return "parado"

        def ativo(self):
            return False

    def rotulos(icone):
        return [getattr(i, "text", "") for i in icone.menu]

    icone = bandeja.criar(lambda: None, None, MotorFalso(), acoes=True)
    try:
        checar("sem ao_sair, nao ha' item 'Sair' para estourar",
               not any("Sair" in r for r in rotulos(icone)), str(rotulos(icone)))
    finally:
        icone.stop()

    icone = bandeja.criar(lambda: None, lambda: None, MotorFalso(), acoes=True,
                          titulo="inicio automatico", rotulo_sair="Sair (x)")
    try:
        nomes = rotulos(icone)
        checar("com ao_sair, o item aparece", any("Sair" in r for r in nomes))
        checar("e o rotulo e' o que se pediu", any("Sair (x)" == r for r in nomes),
               str(nomes))
    finally:
        icone.stop()

    icone = bandeja.criar(None, None, MotorFalso(), acoes=False)
    try:
        checar("sem acoes, so' o estado", len(rotulos(icone)) == 1)
    finally:
        icone.stop()

    # O Sair do agente para a TAREFA, nao so' o proprio processo.
    fonte = inspect.getsource(svc._encerrar_tudo)
    checar("o Sair do agente para a tarefa", "parar_tarefa()" in fonte)
    checar("e nao desregistra (volta no proximo boot)",
           "remover()" not in fonte)
    checar("parar_tarefa nao apaga a tarefa",
           "DeleteTask" not in inspect.getsource(svc.parar_tarefa))

    # Os dois icones tem de ser distinguiveis.
    da_janela = pathlib.Path("interface.py").read_text(encoding="utf-8")
    do_agente = pathlib.Path("servico.py").read_text(encoding="utf-8")
    checar("o icone da janela se identifica", 'titulo="janela"' in da_janela)
    checar("o do agente tambem",
           'titulo="inicio automatico"' in do_agente)
    checar("fechar a janela avisa que o KVM continua",
           "NAO para o compartilhamento" in da_janela)


def teste_recusa_no_desktop_seguro() -> None:
    """Injecao recusada na tela de senha tem de dizer a causa certa.

    Em 27/09/2026 o PC da esquerda "perdia a conexao" ao clicar no campo de
    senha da tela de bloqueio, e voltava ao sair dele. O log repetia
    "SendInput recusou o evento (erro 5) -- falta elevacao?" -- um chute, e
    errado: nao era elevacao. A caixa de senha vive no desktop `Winlogon`, e
    NENHUM processo de usuario injeta la', elevado ou nao. So' SYSTEM alcanca,
    que e' o que o inicio automatico faz. A mensagem mandava procurar no lugar
    errado.
    """
    print("recusa de injecao no desktop seguro")
    import sessao_win as sw

    injetor = ew.Injetor.__new__(ew.Injetor)
    injetor._recusas = 0

    registradas: list[str] = []

    class Coletor(logging.Handler):
        def emit(self, registro):
            registradas.append(registro.getMessage())

    coletor = Coletor()
    alvo = logging.getLogger("entrada")
    alvo.addHandler(coletor)
    salvo = sw.desktop_de_entrada
    try:
        # Como um processo de usuario enxerga o Winlogon: nem abre.
        sw.desktop_de_entrada = lambda: None
        injetor._recusar(5)
        checar("erro 5 no desktop seguro fala em tela de bloqueio/UAC",
               "bloqueio" in registradas[-1] and "UAC" in registradas[-1])
        checar("e aponta o inicio automatico como a solucao",
               "INICIO AUTOMATICO" in registradas[-1])
        checar("sem mandar procurar elevacao",
               "elevacao" not in registradas[-1].lower())

        sw.desktop_de_entrada = lambda: "Winlogon"
        injetor._recusas = 0
        injetor._recusar(5)
        checar("nomeia o desktop quando consegue le-lo",
               "Winlogon" in registradas[-1])

        # Erro 5 com o desktop normal em foco e' outra coisa: nao chutar.
        sw.desktop_de_entrada = lambda: "Default"
        injetor._recusas = 0
        injetor._recusar(5)
        checar("erro 5 no desktop normal nao vira diagnostico de UAC",
               "bloqueio" not in registradas[-1], registradas[-1][:50])

        # Uma travessia recusada vira dezenas de eventos.
        injetor._recusas = 0
        antes = len(registradas)
        for _ in range(250):
            injetor._recusar(87)
        checar("o log e' raleado (1a e a cada 200)",
               len(registradas) - antes == 2, len(registradas) - antes)
    finally:
        sw.desktop_de_entrada = salvo
        alvo.removeHandler(coletor)


def teste_pacote_apagado_por_baixo() -> None:
    r"""O pacote do --onefile pode sumir com o programa rodando.

    28/09/2026: a pasta de extracao (%TEMP%\_MEIxxxxx) foi apagada com o
    processo vivo. Sobraram exatamente os 28 DLL/pyd que o Windows mantem
    TRAVADOS enquanto carregados; todo o resto -- base_library.zip inclusive --
    se foi. A partir dali qualquer import tardio morre, e morreu no meio de uma
    copia de arquivo. Limpador de temporarios faz isso sem avisar, e este
    programa fica DIAS no ar.

    Duas defesas: nao ter import tardio nos caminhos que o usuario aciona, e
    dizer a verdade quando o pacote ja' esta' mutilado.
    """
    print("pacote do executavel apagado por baixo")
    import tempfile

    import app as aplicativo

    # Rodando do fonte nao ha' pacote nenhum para conferir.
    checar("fora do .exe, nao inventa problema",
           aplicativo.conferir_o_proprio_pacote() == "")

    congelado = getattr(sys, "frozen", False)
    meipass = getattr(sys, "_MEIPASS", None)
    try:
        with tempfile.TemporaryDirectory() as tmp:
            sys.frozen = True
            sys._MEIPASS = tmp
            aviso = aplicativo.conferir_o_proprio_pacote()
            checar("pacote sem base_library.zip e' denunciado", bool(aviso))
            checar("e o aviso diz o que fazer",
                   "FECHE E ABRA" in aviso, aviso[:60])
            (pathlib.Path(tmp) / "base_library.zip").write_bytes(b"x")
            checar("pacote inteiro nao gera aviso",
                   aplicativo.conferir_o_proprio_pacote() == "")
    finally:
        if congelado:
            sys.frozen = congelado
        else:
            del sys.frozen
        if meipass is None:
            del sys._MEIPASS
        else:
            sys._MEIPASS = meipass

    # Os caminhos que o usuario aciona nao podem depender de import tardio.
    # Pela ARVORE, e nao pela indentacao: `import` no topo dentro de um `try`
    # tambem vem indentado, e contar essa linha como falha seria alarme falso
    # (a primeira versao deste teste caiu nisso).
    import ast as _ast

    def imports_dentro_de_funcao(caminho: str) -> list[str]:
        arvore = _ast.parse(pathlib.Path(caminho).read_text(encoding="utf-8"))
        achados = []
        for no in _ast.walk(arvore):
            if not isinstance(no, (_ast.FunctionDef, _ast.AsyncFunctionDef)):
                continue
            for dentro in _ast.walk(no):
                if isinstance(dentro, (_ast.Import, _ast.ImportFrom)):
                    nomes = [a.name for a in getattr(dentro, "names", [])]
                    achados.append(f"{no.name}: {', '.join(nomes)}")
        return achados

    for arquivo in ("arquivos.py", "clipboard_win.py"):
        dentro = imports_dentro_de_funcao(arquivo)
        checar(f"{arquivo} sem import dentro de funcao", not dentro,
               str(dentro[:2]))


def teste_queda_relatada_pela_causa() -> None:
    """Queda provocada por nos nao pode ser relatada como falha de rede.

    Par visto no log em 28/09/2026:

        'PC-esq' parou de responder (8s sem resposta) -- comando de volta
        'PC-esq' desconectou: [WinError 10038] ... item que nao e' um soquete

    A segunda linha e' CONSEQUENCIA da primeira: o watchdog fecha o socket de
    proposito, e fechar e' justamente como se acorda um `receber` pendurado --
    o despertar chega na outra thread como 10038. Relatado assim, manda quem
    le' procurar cabo e firewall, quando a causa ja' esta' na linha de cima.
    Custou diagnostico duas vezes neste projeto.
    """
    print("queda relatada pela causa, nao pelo sintoma")
    import inspect

    import protocolo as proto
    import servidor as srv

    conexao = proto.Conexao.__new__(proto.Conexao)
    conexao._fechada = False
    conexao.motivo_do_fecho = ""
    checar("conexao nasce sem motivo de fecho", conexao.motivo_do_fecho == "")

    class SocketFalso:
        def shutdown(self, _como): pass
        def close(self): pass

    conexao.sock = SocketFalso()
    conexao.fechar("derrubado por nos: parou de responder (9s sem resposta)")
    checar("fechar guarda o motivo", "derrubado por nos" in conexao.motivo_do_fecho)
    conexao.fechar("outro motivo qualquer")
    checar("fechar de novo nao reescreve o motivo original",
           "parou de responder" in conexao.motivo_do_fecho)

    fonte = inspect.getsource(srv.Servidor._receber_cliente)
    checar("quem relata a queda consulta o motivo",
           "motivo_do_fecho" in fonte)

    vigia = inspect.getsource(srv.Servidor._vigiar)
    checar("o watchdog mede o silencio de verdade",
           "silencio" in vigia and "limite" in vigia)
    checar("e nao repete so' o limite como se fosse a medida",
           vigia.count("TIMEOUT_SEM_RESPOSTA") >= 2)


def teste_retomada_exige_gesto() -> None:
    """Ruido do mouse parado na mesa nao pode roubar o comando do outro PC.

    Log de 30/09/2026, dez vezes seguidas e sempre no MESMO segundo:

        o teclado e o mouse de 'PC-esq' assumiram o comando
        comando de volta para 'DESKTOP-FS65BNN' (mexeram no teclado/mouse ...)

    O 'PC-esq' nunca conseguia usar o proprio mouse. Qualquer evento fisico
    daqui retomava o comando -- inclusive um `mv` de UM pixel, e cada PC tem o
    seu mouse parado na mesa, onde sensor optico gera deslocamento sozinho.
    """
    print("retomada de comando exige gesto, nao ruido")
    borda.ew.mover_cursor = lambda x, y: None
    enviados: list = []
    ctl = borda.Controle(_layout_de_teste(), "B",
                         lambda destino, msg: enviados.append((destino, msg)))
    ctl.conectados.update({"A", "C", "D"})
    ctl.pedir_comando("A", "direita", 0.5)
    checar("o outro PC assumiu", ctl.comandante == "A")

    # Tremor: varios eventos, deslocamento minimo, somando menos que o limiar.
    for n in range(8):
        ctl.tratar({"t": "mv", "pos": (500 + (n % 2), 400)})
    checar("tremor nao tira o comando de quem esta' usando",
           ctl.comandante == "A", ctl.comandante)

    # Gesto: um arrasto claro.
    ctl.tratar({"t": "mv", "pos": (500 + borda.LIMIAR_RETOMADA + 10, 400)})
    checar("arrasto de verdade retoma", ctl.comandante == "B")

    # Tecla e clique sao intencao: valem na hora, sem limiar nenhum.
    for evento, nome in (({"t": "key", "vk": 65, "down": True}, "tecla"),
                         ({"t": "btn", "b": "esq", "down": True}, "clique")):
        ctl.pedir_comando("A", "direita", 0.5)
        checar(f"o outro assumiu (antes do {nome})", ctl.comandante == "A")
        ctl.tratar(evento)
        checar(f"{nome} retoma na hora, sem limiar", ctl.comandante == "B")

    # A medicao recomeca a cada troca de mao: sobra de gesto anterior nao pode
    # derrubar o proximo comando no primeiro tremor.
    ctl.pedir_comando("A", "direita", 0.5)
    ctl.tratar({"t": "mv", "pos": (900, 700)})
    checar("a medicao zera quando o comando troca de mao",
           ctl.comandante == "A", ctl.comandante)


def teste_uma_janela_por_vez() -> None:
    """Clicar no icone da bandeja nao pode abrir uma janela por clique.

    30/09/2026: tres processos no Gerenciador de Tarefas e o log anunciando o
    mesmo PC na rede duas vezes. As janelas nascem como SYSTEM e nem sempre
    aparecem na frente de quem clicou, entao a reacao natural e' clicar de
    novo. Cada uma tentava iniciar o motor e esbarrava na trava de instancia
    unica -- que o usuario viu como a caixa vermelha "Nao consegui iniciar".
    """
    print("uma janela de configuracao por vez")
    import inspect

    import servico as svc

    lancadas: list = []

    class ProcessoVivo:
        def Close(self):
            pass

    salvo_lancar = svc.sessao_win.lancar_na_sessao
    salvo_esperar = svc.sessao_win.esperar
    salvo_sessao = svc.sessao_win.sessao_do_console
    vivo = [True]
    try:
        svc.sessao_win.sessao_do_console = lambda: 1
        svc.sessao_win.esperar = lambda _p, _s: None if vivo[0] else 0
        svc.sessao_win.lancar_na_sessao = (
            lambda *a, **k: lancadas.append(k.get("o_que", "?")) or ProcessoVivo())
        svc._janela_aberta = None

        svc._abrir_janela()
        checar("o primeiro clique abre a janela", len(lancadas) == 1)
        checar("e o log diz que e' JANELA, nao agente",
               lancadas == ["janela"], str(lancadas))

        svc._abrir_janela()
        svc._abrir_janela()
        checar("cliques seguintes nao abrem outra", len(lancadas) == 1,
               f"{len(lancadas)} janela(s)")

        # Fechada a janela, o icone volta a abrir uma.
        vivo[0] = False
        svc._abrir_janela()
        checar("depois de fechada, abre de novo", len(lancadas) == 2)
    finally:
        svc.sessao_win.lancar_na_sessao = salvo_lancar
        svc.sessao_win.esperar = salvo_esperar
        svc.sessao_win.sessao_do_console = salvo_sessao
        svc._janela_aberta = None

    # "Ja' esta' rodando" nao e' falha: nao pode sair como caixa de erro.
    fonte = pathlib.Path("interface.py").read_text(encoding="utf-8")
    checar("a trava de instancia vira aviso, nao erro",
           "except motor.JaRodando" in fonte and "showinfo" in fonte)

    # O Gerenciador de Tarefas mostra a FileDescription: o nome vem primeiro.
    empacotador = pathlib.Path("empacotar.py").read_text(encoding="utf-8")
    checar("o Gerenciador de Tarefas mostra o nome do programa",
           "'{conf.APP} -- um teclado" in empacotador)


def teste_arquivo_do_explorer_lido_pelo_usuario() -> None:
    """Arquivo copiado no Explorer tem de atravessar mesmo com o agente SYSTEM.

    Por semanas: texto passava, arquivo nao. O log do agente dizia
    "o IDataObject respondeu, mas so' oferece: nada" e "(no clipboard:
    DataObject)". O Explorer publica arquivo por OLE, com os formatos entregues
    sob demanda pelo PROPRIO Explorer -- e o agente roda como SYSTEM, outra
    conta, que dali nao consegue busca'-los. Reproduzido em 02/10/2026: com o
    mesmo objeto de dados do Explorer, um processo de usuario ve' CF_HDROP.

    A saida e' um PowerShell lancado como o usuario. Este teste roda o COMANDO
    EXATO contra um objeto de dados do Shell publicado aqui -- este processo
    faz o papel do Explorer, inclusive bombeando mensagens, sem o que o leitor
    fica pendurado esperando o dono atender.
    """
    print("arquivo do Explorer lido por processo do usuario")
    import os
    import subprocess
    import tempfile

    import pythoncom
    from win32com.shell import shell

    import sessao_win as sw

    with tempfile.TemporaryDirectory() as tmp:
        pasta = pathlib.Path(tmp)
        alvo = pasta / "do-explorer.txt"
        alvo.write_text("x", encoding="utf-8")

        pythoncom.OleInitialize()
        desktop = shell.SHGetDesktopFolder()
        _, pidl_pasta, _ = desktop.ParseDisplayName(0, None, str(pasta))
        pasta_shell = desktop.BindToObject(pidl_pasta, None, shell.IID_IShellFolder)
        _, pidl_item, _ = pasta_shell.ParseDisplayName(0, None, alvo.name)
        _, objeto = pasta_shell.GetUIObjectOf(0, [pidl_item],
                                              pythoncom.IID_IDataObject, 0)
        pythoncom.OleSetClipboard(objeto)

        saida = str(pasta / "saida.txt")
        leitor = subprocess.Popen(sw.comando_ler_arquivos(saida),
                                  creationflags=0x08000000)  # CREATE_NO_WINDOW
        limite = time.time() + 20
        while leitor.poll() is None and time.time() < limite:
            pythoncom.PumpWaitingMessages()  # o "Explorer" atendendo
            time.sleep(0.02)
        if leitor.poll() is None:
            leitor.kill()
        caminhos = sw.ler_saida_de_arquivos(saida) or []
        pythoncom.OleSetClipboard(None)

        checar("o PowerShell como usuario le' o arquivo copiado",
               len(caminhos) == 1
               and os.path.samefile(caminhos[0], alvo), str(caminhos))
        checar("e o arquivo intermediario some depois de lido",
               not os.path.exists(saida))

        # Saida com BOM (o Set-Content -Encoding UTF8 do PowerShell 5 grava um).
        com_bom = pasta / "bom.txt"
        com_bom.write_bytes(b"\xef\xbb\xbfC:\\a.txt\r\nC:\\b.txt\r\n")
        checar("le' a saida com BOM",
               sw.ler_saida_de_arquivos(str(com_bom)) == ["C:\\a.txt", "C:\\b.txt"])
        checar("sem saida, devolve None",
               sw.ler_saida_de_arquivos(str(pasta / "nao-existe.txt")) is None)

    # A fiacao: so' recorre ao usuario quando os tres sinais coincidem.
    pedidos: list = []
    salvos = (cw._CONTA_SYSTEM, cw.formatos_no_clipboard,
              sw.arquivos_do_clipboard_pelo_usuario)
    sinc = cw.Sincronizador(lambda _m: None, threading.Event())
    salvo_ler = sinc._ler_com_paciencia
    try:
        sinc._ler_com_paciencia = lambda: None
        sw.arquivos_do_clipboard_pelo_usuario = (
            lambda: pedidos.append(1) or ["C:\\do\\usuario.txt"])
        cw.formatos_no_clipboard = lambda: ["DataObject"]

        cw._CONTA_SYSTEM = True
        msg = sinc._ler_tudo()
        checar("SYSTEM + DataObject: pede ao usuario e manda os arquivos",
               msg == {"t": "clip", "fmt": "arquivos",
                       "caminhos": ["C:\\do\\usuario.txt"]}, str(msg))

        pedidos.clear()
        cw._CONTA_SYSTEM = False
        checar("fora do SYSTEM nao lanca PowerShell nenhum",
               sinc._ler_tudo() is None and not pedidos)

        cw._CONTA_SYSTEM = True
        cw.formatos_no_clipboard = lambda: ["CF_UNICODETEXT"]
        checar("sem o marcador do OLE tambem nao",
               sinc._ler_tudo() is None and not pedidos)
    finally:
        (cw._CONTA_SYSTEM, cw.formatos_no_clipboard,
         sw.arquivos_do_clipboard_pelo_usuario) = salvos
        sinc._ler_com_paciencia = salvo_ler


def teste_arquivo_so_do_usuario_e_a_retentativa() -> None:
    """Regressao (02/12/2026): copiar um .xlsx do Google Drive (G:) no PC da direita
    "nao fazia nada". Duas falhas juntas:

    1. o agente SYSTEM nao le' o que e' so' do usuario: "nao consegui ler ...: Acesso
       negado". Agora um PowerShell com o token do usuario copia para uma pasta
       temporaria que o SYSTEM le', e de la' vai;
    2. a recusa deixava a impressao da copia gravada: copiar o MESMO arquivo de novo
       (o que a pessoa faz quando nada acontece) batia nela e era ignorado em
       silencio. Tres tentativas seguidas, nenhuma linha no log."""
    import subprocess
    import tempfile

    import arquivos
    import sessao_win as sw

    print("arquivo so' do usuario: copiado por ele; recusa nao trava a retentativa")
    with tempfile.TemporaryDirectory() as tmp:
        raiz = pathlib.Path(tmp)
        um, dois = raiz / "pasta um", raiz / "pasta dois"
        um.mkdir()
        dois.mkdir()
        nome = "Layout O'Brien Fundações.xlsx"  # aspas simples e acento: o escape importa
        (um / nome).write_bytes(b"um" * 100)
        (dois / nome).write_bytes(b"dois")  # mesmo nome, outra pasta

        def copiar(caminhos, teto=10 ** 6):
            marca = time.time_ns()
            destino, rel = str(raiz / f"dest{marca}"), str(raiz / f"rel{marca}.txt")
            subprocess.run(sw.comando_copiar_arquivos(caminhos, destino, rel, teto),
                           capture_output=True, timeout=60, creationflags=0x08000000)
            return sw.ler_relatorio_de_copia(rel, destino), destino

        (copias, motivo), destino = copiar([str(um / nome), str(dois / nome)])
        checar("o comando EXATO copia os dois arquivos", motivo == "" and len(copias) == 2,
               f"{motivo} {copias}")
        checar("mesmo nome em pastas diferentes nao se sobrescreve",
               len(set(copias)) == 2 and all(pathlib.Path(c).exists() for c in copias))
        checar("o conteudo chega inteiro",
               [pathlib.Path(c).read_bytes() for c in copias] == [b"um" * 100, b"dois"])
        checar("tudo dentro da pasta temporaria", all(destino in c for c in copias))
        (copias, motivo), _ = copiar([str(um)])
        checar("pasta: recusa com o motivo de sempre", not copias and "e' uma pasta" in motivo, motivo)
        (copias, motivo), _ = copiar([str(um / nome)], teto=10)
        checar("acima do teto: recusa", not copias and "acima do teto" in motivo, motivo)
        (copias, motivo), _ = copiar([str(raiz / "nao existe.txt")])
        checar("arquivo que sumiu: recusa com o erro", not copias and motivo != "", motivo)

        # A fiacao do envio.
        enviadas: list = []
        sinc = cw.Sincronizador(lambda m: enviadas.append(m), threading.Event())
        salvos = (cw._CONTA_SYSTEM, arquivos.legiveis_aqui, sw.copiar_arquivos_pelo_usuario)
        try:
            cw._CONTA_SYSTEM = True
            arquivos.legiveis_aqui = lambda c: False
            etapa = raiz / "etapa"
            (etapa / "0").mkdir(parents=True)
            (etapa / "0" / "x.xlsx").write_bytes(b"conteudo")
            sw.copiar_arquivos_pelo_usuario = lambda c, t: ([str(etapa / "0" / "x.xlsx")], "", str(etapa))
            ok = sinc._enviar_arquivos([r"G:\x.xlsx"])
            checar("SYSTEM + so' o usuario le': manda a copia", ok and any(
                m.get("e") == "inicio" and m["itens"][0]["nome"] == "x.xlsx" for m in enviadas),
                str(enviadas)[:200])
            checar("e a pasta temporaria some depois", not etapa.exists())

            sw.copiar_arquivos_pelo_usuario = lambda c, t: ([], "'p' e' uma pasta", str(raiz / "outra"))
            checar("o usuario recusou: nao manda e diz que nao mandou", not sinc._enviar_arquivos([r"G:\p"]))
            sw.copiar_arquivos_pelo_usuario = lambda c, t: None
            checar("sem como pedir ao usuario: nao manda", not sinc._enviar_arquivos([r"G:\p"]))

            cw._CONTA_SYSTEM = False
            chamado: list = []
            sw.copiar_arquivos_pelo_usuario = lambda c, t: chamado.append(1)
            sinc._mandar_arquivos = lambda c: True
            sinc._enviar_arquivos([r"G:\p"])
            checar("fora do SYSTEM o usuario nao e' incomodado", not chamado)
        finally:
            cw._CONTA_SYSTEM, arquivos.legiveis_aqui, sw.copiar_arquivos_pelo_usuario = salvos

    # A retentativa: o laco de verdade, com o clipboard de mentira.
    def chamadas(retorno: bool) -> int:
        sinc = cw.Sincronizador(lambda m: None, threading.Event())
        feitas: list = []
        seq = [100]
        sinc._ler_tudo = lambda: {"t": "clip", "fmt": "arquivos", "caminhos": [r"G:\a.xlsx"]}
        sinc._enviar_arquivos = lambda c: feitas.append(c) or retorno
        salvo = (cw.wcb.GetClipboardSequenceNumber, cw.INTERVALO)
        cw.wcb.GetClipboardSequenceNumber = lambda: seq[0]
        cw.INTERVALO = 0.02
        try:
            sinc._sequencia = 100
            fio = threading.Thread(target=sinc._laco, daemon=True)
            fio.start()
            for _ in range(3):  # o usuario copia o MESMO arquivo tres vezes
                seq[0] += 1
                time.sleep(0.3)
            sinc.parar.set()
            fio.join(3)
        finally:
            cw.wcb.GetClipboardSequenceNumber, cw.INTERVALO = salvo
        return len(feitas)

    checar("envio recusado: copiar o mesmo arquivo de novo TENTA de novo", chamadas(False) == 3,
           str(chamadas(False)))
    checar("envio feito: o mesmo arquivo copiado de novo nao e' reenviado", chamadas(True) == 1)


def teste_firewall_do_agente_rust() -> None:
    """Regressao (02/12/2026): depois da queda de energia o servidor voltou em outro IP
    (192.168.0.2, o layout dizia .25) e o PC da esquerda, com o agente em Rust na tela
    de senha, ficou fora do ar. As regras do Firewall sao presas a UM executavel: a do
    MultiPC-KVM.exe nao vale para o kvm-agente.exe, que nunca ouvia o farol UDP e so'
    sabia o IP do layout. O supervisor (SYSTEM) agora libera a entrada do Rust."""
    import diagnostico
    import servico

    print("firewall do agente em Rust")
    exe = r"C:\Dev\kvm-agente.exe"
    feitos: list = []
    respostas: dict = {}
    real = diagnostico._netsh

    def falso(*args):
        feitos.append(args)
        return respostas.get(args[0], (0, ""))

    diagnostico._netsh = falso
    try:
        respostas["show"] = (1, "Nenhuma regra corresponde")
        ok, texto = diagnostico.liberar_agente_rust(exe, 24811)
        adicoes = [a for a in feitos if a[0] == "add"]
        checar("sem a regra: cria", ok and len(adicoes) == 1, str(feitos))
        add = " ".join(adicoes[0]) if adicoes else ""
        checar("entrada, UDP, porta do farol, preso ao executavel, todos os perfis",
               "dir=in" in add and "protocol=UDP" in add and "localport=24811" in add
               and f"program={exe}" in add and "profile=any" in add, add)
        checar("e nao toca nas regras do MultiPC-KVM.exe",
               all(diagnostico.REGRA_TCP not in " ".join(a) and diagnostico.REGRA_UDP not in " ".join(a)
                   for a in feitos))

        feitos.clear()
        respostas["show"] = (0, "Programa: " + exe)
        ok, texto = diagnostico.liberar_agente_rust(exe, 24811)
        checar("regra ja' certa: nao mexe", ok and not [a for a in feitos if a[0] != "show"], str(feitos))

        feitos.clear()
        respostas["show"] = (0, r"Programa: C:\Antigo\kvm-agente.exe")  # apontando para outro caminho
        diagnostico.liberar_agente_rust(exe, 24811)
        checar("regra apontando para outro caminho: refaz", any(a[0] == "add" for a in feitos), str(feitos))

        feitos.clear()
        respostas["show"] = (1, "")
        respostas["add"] = (1, "Acesso negado")
        ok, texto = diagnostico.liberar_agente_rust(exe, 24811)
        checar("netsh falhou: diz que nao liberou", not ok and "Acesso negado" in texto, texto)
    finally:
        diagnostico._netsh = real

    # O supervisor pede uma vez por executavel e sem bloquear o nascimento do agente.
    pedidos: list = []
    salvo = diagnostico.liberar_agente_rust
    diagnostico.liberar_agente_rust = lambda e, porta: pedidos.append((e, porta)) or (True, "ok")
    servico._firewall_do_rust_feito.clear()
    try:
        t0 = time.monotonic()
        servico._liberar_firewall_do_rust(exe)
        servico._liberar_firewall_do_rust(exe)
        antes = time.monotonic() - t0
        time.sleep(0.5)
        checar("uma vez so' por executavel", pedidos == [(exe, 24811)], str(pedidos))
        checar("em segundo plano (nao atrasa o agente)", antes < 0.3, f"{antes:.2f}s")
    finally:
        diagnostico.liberar_agente_rust = salvo
        servico._firewall_do_rust_feito.clear()


def teste_agente_continuo() -> None:
    """Pedido de 19/12/2026: bloquear a tela e digitar a senha derrubava a conexao do
    ESQ (o agente morria e renascia em cada desktop). Agora o agente que nasceu no
    Default fica no ar e so' a thread que injeta input acompanha o desktop."""
    import ctypes
    import threading

    import entrada_win as ew
    import motor
    import servico
    import sessao_win

    print("agente continuo (acompanha o desktop sem reconectar)")
    d = servico.deve_sair_por_troca
    checar("mesmo desktop: nao sai", not d("Default", "Default", True, False))
    checar("sem saber o desktop: nao sai", not d("Default", None, False, False))
    checar("modo antigo: Default -> Winlogon sai", d("Default", "Winlogon", False, False))
    checar("continuo: Default -> Winlogon NAO sai", not d("Default", "Winlogon", True, False))
    checar("continuo mas acompanhar falhou: volta a sair", d("Default", "Winlogon", True, True))

    class MotorFalso:
        voltas = 0
        bloqueios: list = []

        def __init__(self, cfg): pass
        def iniciar(self, cfg): pass
        def tela_bloqueou(self, desktop): MotorFalso.bloqueios.append(desktop)
        def parar(self): pass

        def ativo(self):
            MotorFalso.voltas += 1
            return MotorFalso.voltas < 4

    antes = (sessao_win.meu_desktop, sessao_win.desktop_de_entrada, motor.Motor,
             servico._gravar_desktop, servico.INTERVALO_DE_VIGIA, ew.SEGUIR_DESKTOP)
    sessao_win.meu_desktop = lambda: "Default"
    sessao_win.desktop_de_entrada = lambda: "Winlogon"
    motor.Motor = MotorFalso
    servico._gravar_desktop = lambda d: None
    servico.INTERVALO_DE_VIGIA = 0
    try:
        import bandeja
        criar = bandeja.criar
        bandeja.criar = lambda *a, **k: None
        try:
            codigo = servico.rodar_agente({})
            ligou = ew.SEGUIR_DESKTOP
            bloqueios = list(MotorFalso.bloqueios)
        finally:
            bandeja.criar = criar
        MotorFalso.voltas = 0
        ew.SEGUIR_DESKTOP = False
        bandeja.criar = lambda *a, **k: None
        try:
            sai = servico.rodar_agente({"agente_continuo": False})
        finally:
            bandeja.criar = criar
        # Nasceu no Winlogon: nao e' continuo, sai quando o desktop vira Default.
        sessao_win.meu_desktop = lambda: "Winlogon"
        sessao_win.desktop_de_entrada = lambda: "Default"
        ew.SEGUIR_DESKTOP = False
        bandeja.criar = lambda *a, **k: None
        try:
            nascido = servico.rodar_agente({})
            ligou_no_winlogon = ew.SEGUIR_DESKTOP
        finally:
            bandeja.criar = criar
    finally:
        (sessao_win.meu_desktop, sessao_win.desktop_de_entrada, motor.Motor,
         servico._gravar_desktop, servico.INTERVALO_DE_VIGIA, ew.SEGUIR_DESKTOP) = antes
    checar("nasceu no Default e o desktop virou Winlogon: continua (motor parou -> 1)",
           codigo == 1, str(codigo))
    checar("o agente continuo liga o acompanhamento do desktop", ligou)
    checar("e avisa o motor da ida para o Winlogon, uma vez so'",
           bloqueios == ["Winlogon"], str(bloqueios))
    checar("agente_continuo=false: sai pela troca de desktop",
           sai == sessao_win.SAIDA_TROCOU_DESKTOP, str(sai))
    checar("nasceu no Winlogon: NAO e' continuo (sai ao virar Default)",
           nascido == sessao_win.SAIDA_TROCOU_DESKTOP and not ligou_no_winlogon,
           f"{nascido} {ligou_no_winlogon}")

    # A thread acompanha de verdade: um desktop de teste, criado so' para isto.
    u = ctypes.WinDLL("user32", use_last_error=True)
    u.CreateDesktopW.restype = ctypes.c_void_p
    u.CreateDesktopW.argtypes = [ctypes.c_wchar_p, ctypes.c_void_p, ctypes.c_void_p,
                                 ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p]
    u.CloseDesktop.argtypes = [ctypes.c_void_p]
    h = u.CreateDesktopW("KVMTesteAcompanhar", None, None, 0, 0x10000000, None)
    if not h:
        checar("criei um desktop de teste", False, str(ctypes.get_last_error()))
        return
    achados: dict = {}
    entrada = ["KVMTesteAcompanhar"]
    real = sessao_win.desktop_de_entrada
    sessao_win.desktop_de_entrada = lambda: entrada[0]
    ew.SEGUIR_DESKTOP = True
    ew.seguir_desktop_falhou.clear()

    def na_thread():
        achados["antes"] = sessao_win.meu_desktop()
        achados["mudou"] = ew.acompanhar_desktop(forcar=True)
        achados["depois"] = sessao_win.meu_desktop()
        achados["de_novo"] = ew.acompanhar_desktop(forcar=True)
        entrada[0] = achados["antes"]
        achados["voltou"] = ew.acompanhar_desktop(forcar=True)
        achados["final"] = sessao_win.meu_desktop()
        entrada[0] = "NaoExisteEsteDesktop"
        achados["inexistente"] = ew.acompanhar_desktop(forcar=True)

    t = threading.Thread(target=na_thread, name="teste-acompanha")
    try:
        t.start()
        t.join(10)
    finally:
        sessao_win.desktop_de_entrada = real
        ew.SEGUIR_DESKTOP = False
    checar("a thread entra no desktop de entrada",
           achados.get("mudou") is True and achados.get("depois") == "KVMTesteAcompanhar",
           str(achados))
    checar("sem mudanca de desktop, nao faz nada", achados.get("de_novo") is False)
    checar("e volta ao anterior quando a entrada volta",
           achados.get("voltou") is True and achados.get("final") == achados.get("antes"),
           str(achados))
    checar("a thread principal nao foi mexida",
           sessao_win.meu_desktop() == achados.get("antes"))
    checar("desktop que nao abre: avisa o agente (volta ao modo antigo)",
           achados.get("inexistente") is False and ew.seguir_desktop_falhou.is_set())
    ew.seguir_desktop_falhou.clear()
    u.CloseDesktop(h)


def teste_reconexao_rapida() -> None:
    """Pedido de 07/12/2026: ao perder o PC da esquerda, a nova tentativa tem de vir em
    0,5 s. A espera era 1 s e, com o outro PC fora do ar, cada tentativa ainda prendia
    10 s no SYN sem resposta -- o intervalo real era ~11 s."""
    import cliente
    import protocolo

    print("reconexao rapida")
    checar("espera entre tentativas: 0,5 s", cliente.ESPERA_RECONEXAO == 0.5,
           str(cliente.ESPERA_RECONEXAO))
    checar("abrir a conexao tem teto curto", protocolo.TEMPO_PARA_ABRIR <= 2.0,
           str(protocolo.TEMPO_PARA_ABRIR))
    # Um IP da LAN sem dono (SYN sem resposta ou 'inacessivel'): nao pode passar do teto.
    t0 = time.monotonic()
    try:
        protocolo.conectar("192.0.2.1", 24810, "chave", {})  # 192.0.2.0/24: reservado p/ documentacao
    except Exception:
        pass
    gasto = time.monotonic() - t0
    checar("tentativa contra IP sem resposta termina logo", gasto < 3.5, f"{gasto:.1f}s")


def teste_sair_da_bandeja_para_de_verdade() -> None:
    """O "Sair" do icone tem de parar o inicio automatico -- ou dizer por que.

    04/10/2026: no PC da esquerda o Sair nao fechava nada. O log mostrava, duas
    vezes, "Sair pedido pela bandeja" e a vida seguindo, SEM nenhuma linha de
    erro. O parar_tarefa() pedia a tarefa por COM, o _tarefa() engolia o erro
    devolvendo None, e o parar_tarefa() via None e voltava sem fazer nada. E o
    plano B era um SystemExit -- que, levantado na thread do icone, encerra so'
    aquela thread.
    """
    print("sair pela bandeja para de verdade")
    import servico as svc

    # Caminho REAL ate' o schtasks, com uma tarefa que nao existe: tem de
    # levantar com a mensagem dele, e nao voltar calado.
    nome = svc.NOME
    try:
        svc.NOME = "MultiPCKVM-nao-existe-teste"
        try:
            svc.parar_tarefa()
            checar("parar tarefa inexistente LEVANTA em vez de calar", False)
        except RuntimeError as exc:
            checar("parar tarefa inexistente LEVANTA em vez de calar", True)
            checar("e a mensagem do schtasks vem legivel (sem acento quebrado)",
                   chr(0xFFFD) not in str(exc), str(exc)[:70])
    finally:
        svc.NOME = nome

    chamadas: list = []
    salvo = svc._rodar
    try:
        # schtasks "funciona" -- e mesmo assim o supervisor TEM de ser
        # derrubado. Em 04/10/2026 o /end respondeu "ÃŠXITO" e os tres
        # processos continuaram no ar: ele so' mata o pai do --onefile. A
        # versao anterior deste teste exigia o contrario, ou seja, cobria
        # justamente o comportamento que deixava o Sair sem efeito.
        svc._rodar = lambda *c: chamadas.append(c[0]) or (0, "ÃŠXITO")
        svc._encerrar_tudo()
        checar("mesmo com o schtasks ok, derruba o supervisor",
               chamadas[:2] == ["schtasks.exe", "taskkill.exe"], str(chamadas))

        # schtasks falha: plano B derruba o supervisor (sessao 0).
        chamadas.clear()
        svc._rodar = lambda *c: chamadas.append(c) or (
            (1, "Acesso negado") if c[0] == "schtasks.exe" else (0, "ok"))
        svc._encerrar_tudo()
        checar("schtasks falhando, ainda derruba o supervisor (sessao 0)",
               any(c[0] == "taskkill.exe" and "SESSION eq 0" in c
                   for c in chamadas), str(chamadas))

        # Os dois falham: nao pode estourar (e' a thread do icone).
        svc._rodar = lambda *c: (1, "falhou")
        try:
            svc._encerrar_tudo()
            checar("tudo falhando, registra e nao estoura", True)
        except BaseException as exc:  # inclui SystemExit
            checar("tudo falhando, registra e nao estoura", False, repr(exc))
    finally:
        svc._rodar = salvo

    # A dica do icone cabe no campo de 128 do Windows.
    import bandeja

    class MotorFalante:
        def resumo(self):
            return "cliente 'PC-esq' | conectado: DESKTOP-FS65BNN | " + "x" * 200

    dica = bandeja.dica_do_icone(MotorFalante())
    checar("a dica do icone cabe no limite do Windows",
           len(dica) <= 127, f"{len(dica)} caracteres")


def teste_portaudio_unico() -> None:
    """O PortAudio sobe UMA vez por processo (crash 0xC0000005 de 01/12/2026)."""
    print("audio: um PortAudio por processo")
    import types
    import audio

    class StreamFalso:
        def __init__(self, kw):
            self.kw, self.parado, self.fechado = kw, 0, 0

        def stop_stream(self):
            self.parado += 1

        def close(self):
            self.fechado += 1

    class PyAudioFalso:
        criados = 0
        terminados = 0
        falhar = 0

        def __init__(self):
            PyAudioFalso.criados += 1

        def open(self, **kw):
            if PyAudioFalso.falhar:
                PyAudioFalso.falhar -= 1
                raise OSError("dispositivo mudou")
            return StreamFalso(kw)

        def terminate(self):
            PyAudioFalso.terminados += 1

        def get_default_output_device_info(self):
            return {"index": 3}

        def get_default_wasapi_loopback(self):
            return {"index": 4, "defaultSampleRate": 48000, "maxInputChannels": 2}

    fake = types.SimpleNamespace(PyAudio=PyAudioFalso, paInt16=8, paContinue=0)
    real = sys.modules.get("pyaudiowpatch")
    sys.modules["pyaudiowpatch"] = fake
    audio._pa_unico, audio._streams_abertos = None, 0
    try:
        saidas = [audio._Saida(48000, 2, lambda n: bytes(n)) for _ in range(3)]
        cap = audio._Captura(lambda d: None)
        checar("varias saidas e uma captura usam o MESMO PyAudio",
               PyAudioFalso.criados == 1, str(PyAudioFalso.criados))
        checar("a saida abre no dispositivo padrao",
               saidas[0]._stream.kw["output_device_index"] == 3
               and cap._stream.kw["input_device_index"] == 4)
        flux = [s._stream for s in saidas] + [cap._stream]
        for s in saidas:
            s.parar()
        cap.parar()
        checar("fechar para e fecha o stream, uma vez", all(
            f.parado == 1 and f.fechado == 1 for f in flux))
        checar("e NAO termina o PortAudio (era o ciclo que antecedeu o crash)",
               PyAudioFalso.terminados == 0 and audio._streams_abertos == 0)
        audio._Saida(48000, 2, lambda n: bytes(n)).parar()
        checar("reabrir depois de fechar tudo continua no mesmo PyAudio",
               PyAudioFalso.criados == 1)

        PyAudioFalso.falhar = 1
        s = audio._Saida(48000, 2, lambda n: bytes(n))
        checar("abertura falhou sem nada aberto: reinicia o PortAudio e tenta de novo",
               PyAudioFalso.criados == 2 and PyAudioFalso.terminados == 1
               and s._stream.kw["output_device_index"] == 3)
        PyAudioFalso.falhar = 1
        try:
            audio._Saida(48000, 2, lambda n: bytes(n))
            levantou = False
        except OSError:
            levantou = True
        checar("com outro stream aberto NAO reinicia (derrubaria o som dele)",
               levantou and PyAudioFalso.criados == 2 and PyAudioFalso.terminados == 1)
        s.parar()
        checar("o contador de streams volta a zero", audio._streams_abertos == 0)
    finally:
        audio._pa_unico, audio._streams_abertos = None, 0
        if real is None:
            sys.modules.pop("pyaudiowpatch", None)
        else:
            sys.modules["pyaudiowpatch"] = real
    checar("fonte calada por 60 s e' que fecha a saida (nao 5)", audio.SEM_NOTICIA >= 60)


def teste_desligar_hibernar_acordar() -> None:
    """Desligar/hibernar todos os PCs e o Wake-on-LAN (v2.8.0)."""
    print("desligar, hibernar e acordar os PCs")
    import tempfile
    import energia
    import servidor as srvmod
    import wol

    # -- wol.py: o pacote magico ------------------------------------------------
    checar("MAC aceita ':' '-' e '.' e vira A-B-C",
           wol.normalizar_mac("aa:bb:cc:dd:ee:01") == "AA-BB-CC-DD-EE-01"
           and wol.normalizar_mac("AA-BB-CC-DD-EE-01") == "AA-BB-CC-DD-EE-01"
           and wol.normalizar_mac("aabb.ccdd.ee01") == "AA-BB-CC-DD-EE-01")
    checar("MAC zerado, de difusao ou curto e' recusado",
           wol.normalizar_mac("00:00:00:00:00:00") is None
           and wol.normalizar_mac("ff:ff:ff:ff:ff:ff") is None
           and wol.normalizar_mac("aa:bb") is None and wol.normalizar_mac(None) is None)
    pacote = wol.pacote_magico("aa:bb:cc:dd:ee:01")
    checar("pacote magico: 6x FF + 16x MAC = 102 bytes",
           len(pacote) == 102 and pacote[:6] == b"\xff" * 6
           and pacote[6:12] == bytes.fromhex("aabbccddee01")
           and pacote[6:] == bytes.fromhex("aabbccddee01") * 16)

    class Placa:
        def __init__(self, ip, broadcast):
            self.ip, self.broadcast = ip, broadcast

    class SocketFalso:
        enviados: list = []
        ligados: list = []

        def __init__(self, *a):
            pass

        def setsockopt(self, *a):
            pass

        def bind(self, endereco):
            SocketFalso.ligados.append(endereco[0])

        def sendto(self, dados, destino):
            SocketFalso.enviados.append((dados, destino))

        def close(self):
            pass

    n = wol.enviar(["aa:bb:cc:dd:ee:01"], [Placa("192.168.0.25", "192.168.0.255")],
                   SocketFalso, lambda s: None)
    portas = {d[1] for _, d in SocketFalso.enviados}
    alvos = {d[0] for _, d in SocketFalso.enviados}
    checar("wol.enviar: portas 9 e 7, por difusao da rede e a geral",
           portas == {9, 7} and alvos == {"192.168.0.255", "255.255.255.255"}
           and n == len(SocketFalso.enviados) > 0, str(n))
    checar("sai pela placa certa (bind no IP dela), nao pela rota padrao",
           set(SocketFalso.ligados) == {"192.168.0.25"})
    checar("sem MAC valido, nada sai",
           wol.enviar(["lixo"], [Placa("1.1.1.1", "1.1.1.255")], SocketFalso,
                      lambda s: None) == 0)
    checar("sem placa, nada sai",
           wol.enviar(["aa:bb:cc:dd:ee:01"], [], SocketFalso, lambda s: None) == 0)

    # -- energia.py: shutdown.exe -----------------------------------------------
    chamadas: list = []
    codigo = [0]

    def rodar(*cmd):
        chamadas.append(cmd)
        return codigo[0], "saida"

    ok, _ = energia.desligar(20, rodar)
    checar("desligar: shutdown /s /t 20",
           ok and chamadas[-1][:4] == ("shutdown.exe", "/s", "/t", "20"), str(chamadas[-1]))
    ok, _ = energia.hibernar(rodar)
    checar("hibernar: shutdown /h", ok and chamadas[-1] == ("shutdown.exe", "/h"))
    ok, _ = energia.cancelar(rodar)
    checar("cancelar: shutdown /a", ok and chamadas[-1] == ("shutdown.exe", "/a"))
    codigo[0] = 1
    ok, texto = energia.hibernar(rodar)
    checar("hibernar com falha diz como ligar a hibernacao",
           not ok and "powercfg /hibernate on" in texto)

    # -- atalhos: Ctrl+Alt+D / H (2x) e W ------------------------------------
    t = [0.0]
    a = pol.Atalhos(lambda: t[0])
    D, H, W = 0x44, 0x48, 0x57
    checar("Ctrl+Alt+D uma vez nao desliga nada",
           a.detectar(D, True, True, True, False) is None)
    t[0] = 1.0
    checar("a segunda em 1,5 s desliga todos",
           a.detectar(D, True, True, True, False) == "desligar_todos")
    t[0] = 1.1
    checar("Ctrl+Alt+H uma vez nao hiberna",
           a.detectar(H, True, True, True, False) is None)
    t[0] = 1.2
    checar("D depois de H nao conta como segundo toque do H",
           a.detectar(D, True, True, True, False) is None
           and a.detectar(H, True, True, True, False) is None)
    t[0] = 1.5
    checar("o segundo H hiberna todos",
           a.detectar(H, True, True, True, False) == "hibernar_todos")
    checar("Ctrl+Alt+W age de primeira (so' manda um pacote)",
           a.detectar(W, True, True, True, False) == "acordar_todos")
    checar("as letras D H W estao nas teclas padrao",
           pol.TECLAS_PADRAO["desligar_todos"] == "D"
           and pol.TECLAS_PADRAO["hibernar_todos"] == "H"
           and pol.TECLAS_PADRAO["acordar_todos"] == "W")
    checar("acordar_ao_mexer vem ligado e NAO e' repassado aos clientes",
           pol.Politica().acordar_ao_mexer is True
           and "acordar_ao_mexer" not in pol.Politica().para_clientes())

    # -- o servidor --------------------------------------------------------------
    class EnergiaFalsa:
        feitas: list = []
        PRAZO_DE_DESLIGAR = 20

        @staticmethod
        def desligar(*a):
            EnergiaFalsa.feitas.append("desligar")
            return True, ""

        @staticmethod
        def hibernar(*a):
            EnergiaFalsa.feitas.append("hibernar")
            return True, ""

        @staticmethod
        def cancelar(*a):
            EnergiaFalsa.feitas.append("cancelar")
            return True, ""

    class WolFalso:
        envios: list = []
        normalizar_mac = staticmethod(wol.normalizar_mac)

        @staticmethod
        def enviar(macs, *a, **k):
            WolFalso.envios.append(list(macs))
            return 6 * len(macs)

    def novo_servidor():
        s = object.__new__(srvmod.Servidor)
        s.eu = "SRV"
        s.cfg = {"macs": {}}
        s.layout = lay.Layout([lay.PC("SRV", "10.0.0.1", 2, 1, True),
                               lay.PC("esq", "10.0.0.2", 1, 1),
                               lay.PC("dir", "10.0.0.3", 3, 1)])
        s.politica = pol.Politica()
        s.parar = threading.Event()
        s._lock = threading.Lock()
        s.clientes = {}
        s._avisos = {}
        s._wol_em = -1e9
        s._energia, s._wol = EnergiaFalsa, WolFalso
        gravados: list = []
        s.persistir = lambda chave, valor: gravados.append((chave, valor))
        s.gravados = gravados
        difundidos: list = []
        s.difundir = lambda msg, excluir="": difundidos.append(msg)
        s.difundidos = difundidos
        avisos: list = []
        s.avisar = avisos.append
        s.avisos = avisos
        return s

    srv = novo_servidor()
    srv.executar_acao("desligar_todos", "esq")
    checar("desligar todos: manda aos clientes e desliga este PC",
           srv.difundidos == [{"t": "energia", "acao": "desligar"}]
           and EnergiaFalsa.feitas == ["desligar"], str(srv.difundidos))
    checar("e avisa na bandeja como desistir", "Cancelar desligamento" in srv.avisos[-1])
    srv.executar_acao("cancelar_desligamento")
    checar("cancelar: avisa os clientes e roda shutdown /a aqui",
           srv.difundidos[-1] == {"t": "energia", "acao": "cancelar"}
           and EnergiaFalsa.feitas[-1] == "cancelar")
    espera_real = srvmod.ESPERA_ANTES_DE_HIBERNAR
    srvmod.ESPERA_ANTES_DE_HIBERNAR = 0.05
    try:
        EnergiaFalsa.feitas.clear()
        srv.executar_acao("hibernar_todos")
        checar("hibernar todos: a ordem sai ANTES de este PC cair",
               srv.difundidos[-1] == {"t": "energia", "acao": "hibernar"}
               and EnergiaFalsa.feitas == [])
        for _ in range(100):
            if EnergiaFalsa.feitas:
                break
            time.sleep(0.02)
        checar("e depois este PC hiberna", EnergiaFalsa.feitas == ["hibernar"])
    finally:
        srvmod.ESPERA_ANTES_DE_HIBERNAR = espera_real

    # MACs: aprendidos na conexao e gravados so' quando mudam
    srv._aprender_macs("esq", ["aa:bb:cc:dd:ee:01", "lixo", "AA-BB-CC-DD-EE-01"])
    checar("o MAC do cliente e' guardado, normalizado e sem repeticao",
           srv.macs_de("esq") == ["AA-BB-CC-DD-EE-01"], str(srv.cfg))
    checar("e gravado no config.json",
           srv.gravados == [("macs", {"esq": ["AA-BB-CC-DD-EE-01"]})], str(srv.gravados))
    srv._aprender_macs("esq", ["aa:bb:cc:dd:ee:01"])
    checar("o mesmo MAC de novo nao regrava", len(srv.gravados) == 1)
    srv._aprender_macs("esq", [])
    checar("cliente sem MAC nao apaga o que ja' se sabia",
           srv.macs_de("esq") == ["AA-BB-CC-DD-EE-01"])

    # Acordar: so' quem esta' FORA e tem MAC
    WolFalso.envios.clear()
    checar("acordar com todos conectados nao manda nada",
           (srv.clientes.update({"esq": object(), "dir": object()}) or
            srv.acordar_ausentes("teste", forcar=True)) == 0 and WolFalso.envios == [])
    srv.clientes.clear()
    n = srv.acordar_ausentes("teste", forcar=True, avisar=True)
    checar("so' o PC fora COM MAC recebe o pacote ('dir' nao tem)",
           n == 1 and WolFalso.envios == [["AA-BB-CC-DD-EE-01"]], str(WolFalso.envios))
    checar("o que nao tem MAC e' dito no aviso", "Acordando esq" in srv.avisos[-1])
    n = srv.acordar_ausentes("de novo")
    checar("o automatico respeita o intervalo minimo entre envios",
           n == 0 and len(WolFalso.envios) == 1)
    n = srv.acordar_ausentes("pedido", forcar=True)
    checar("o pedido do usuario ignora o intervalo", n == 1 and len(WolFalso.envios) == 2)
    srv.clientes["esq"] = object()
    srv.avisos.clear()
    srv.acordar_ausentes("pedido", forcar=True, avisar=True)
    checar("'dir' fora e sem MAC: avisa que nao sabe o MAC",
           srv.avisos and "dir" in srv.avisos[-1], str(srv.avisos))

    # O vigia: ao subir, ao voltar de um tempo parado, ao acordar do sono
    srv = novo_servidor()
    srv._aprender_macs("esq", ["aa:bb:cc:dd:ee:01"])
    ocioso = [0.0]
    ocioso_real, ciclo_real = srvmod.ew.segundos_ocioso, srvmod.CICLO_DO_ACORDAR
    espera_real = srvmod.ESPERA_DO_PRIMEIRO_WOL
    tempo_real = srvmod.time

    class RelogioFalso:
        salto = 0.0
        monotonic = staticmethod(time.monotonic)
        sleep = staticmethod(time.sleep)

        @staticmethod
        def time():
            return tempo_real.time() + RelogioFalso.salto

    def esperar(qtd: int, segundos: float = 3.0) -> bool:
        fim = time.monotonic() + segundos
        while time.monotonic() < fim:
            if len(WolFalso.envios) >= qtd:
                return True
            time.sleep(0.02)
        return False

    srvmod.ew.segundos_ocioso = lambda: ocioso[0]
    srvmod.CICLO_DO_ACORDAR, srvmod.ESPERA_DO_PRIMEIRO_WOL = 0.02, 0.0
    srvmod.time = RelogioFalso
    WolFalso.envios.clear()
    vigia = threading.Thread(target=srv._vigiar_acordar, daemon=True)
    try:
        vigia.start()
        checar("ao subir, acorda quem esta' fora", esperar(1))
        srv._wol_em = -1e9
        ocioso[0] = 200.0
        time.sleep(0.15)
        ocioso[0] = 0.5
        checar("mexer no mouse depois de parado acorda quem esta' fora", esperar(2))
        ocioso[0] = 300.0
        time.sleep(0.15)
        ocioso[0] = 0.5
        time.sleep(0.3)
        checar("e nao repete antes do intervalo minimo", len(WolFalso.envios) == 2,
               str(len(WolFalso.envios)))
        srv._wol_em = -1e9
        RelogioFalso.salto = 100.0   # o relogio andou 100 s num ciclo: o PC dormiu
        checar("acordar do sono (o relogio pula) tambem acorda", esperar(3))
        srv._wol_em = -1e9
        srv.politica.atualizar({"acordar_ao_mexer": False})
        ocioso[0] = 200.0
        time.sleep(0.15)
        ocioso[0] = 0.5
        time.sleep(0.3)
        checar("com a opcao desligada, nada e' mandado", len(WolFalso.envios) == 3)
    finally:
        srv.parar.set()
        vigia.join(2)
        srvmod.time = tempo_real
        srvmod.ew.segundos_ocioso = ocioso_real
        srvmod.CICLO_DO_ACORDAR, srvmod.ESPERA_DO_PRIMEIRO_WOL = ciclo_real, espera_real
    checar("o vigia termina com o servidor", not vigia.is_alive())

    # -- o cliente obedece ----------------------------------------------------------
    class ConnFalsa:
        def fechar(self, motivo=""):
            pass

    cli = cliente_falso([], [])
    feitas: list = []
    reais = cliente.energia.desligar, cliente.energia.hibernar, cliente.energia.cancelar
    cliente.energia.desligar = lambda *a: feitas.append("desligar") or (True, "")
    cliente.energia.hibernar = lambda *a: feitas.append("hibernar") or (True, "")
    cliente.energia.cancelar = lambda *a: feitas.append("cancelar") or (True, "")
    try:
        for acao in ("desligar", "hibernar", "cancelar", "lixo"):
            cli._aplicar(ConnFalsa(), None, {"t": "energia", "acao": acao})
        for _ in range(100):
            if len(feitas) >= 3:
                break
            time.sleep(0.02)
    finally:
        cliente.energia.desligar, cliente.energia.hibernar, cliente.energia.cancelar = reais
    checar("o cliente desliga, hiberna e cancela quando o servidor manda; ignora o resto",
           sorted(feitas) == ["cancelar", "desligar", "hibernar"], str(feitas))
    enviados: list = []
    cli = cliente_falso(enviados, [])
    cli.executar_acao("hibernar_todos")
    checar("botao no cliente: pede ao servidor, que executa",
           enviados == [{"t": "atalho", "acao": "hibernar_todos"}], str(enviados))

    # -- janela -> agente pelo config.json -------------------------------------
    agora = 1000.0
    cmd = {"acao": "desligar_todos", "quando": agora, "id": "abc"}
    checar("pedido fresco e novo e' atendido",
           conf.comando_pendente({"comando": cmd}, None, agora + 3) == ("desligar_todos", "abc"))
    checar("o mesmo pedido nao roda duas vezes",
           conf.comando_pendente({"comando": cmd}, "abc", agora + 3) == ("", None))
    checar("pedido VELHO que sobrou no arquivo nunca roda (agente renasce)",
           conf.comando_pendente({"comando": cmd}, None, agora + 31) == ("", None))
    checar("pedido do futuro distante tambem nao",
           conf.comando_pendente({"comando": cmd}, None, agora - 60) == ("", None))
    checar("acao fora da lista nao roda",
           conf.comando_pendente({"comando": {**cmd, "acao": "format_c"}}, None, agora) == ("", None)
           and conf.comando_pendente({"comando": {**cmd, "acao": "reconectar"}}, None, agora) == ("", None))
    checar("lixo no lugar do pedido nao quebra",
           conf.comando_pendente({"comando": "x"}, None) == ("", None)
           and conf.comando_pendente({"comando": {"acao": "desligar_todos"}}, None) == ("", None)
           and conf.comando_pendente({}, None) == ("", None))
    gravados: list = []
    gravar_real = conf.gravar_chave
    conf.gravar_chave = lambda k, v: gravados.append((k, v))
    try:
        conf.pedir_acao("hibernar_todos")
        conf.pedir_acao("hibernar_todos")
        try:
            conf.pedir_acao("rm -rf")
            recusou = False
        except ValueError:
            recusou = True
    finally:
        conf.gravar_chave = gravar_real
    checar("a janela grava o pedido com id novo a cada clique",
           len(gravados) == 2 and gravados[0][0] == "comando"
           and gravados[0][1]["acao"] == "hibernar_todos"
           and gravados[0][1]["id"] != gravados[1][1]["id"]
           and conf.comando_pendente({"comando": gravados[1][1]}, None)[0] == "hibernar_todos")
    checar("e recusa acao desconhecida", recusou)

    class MotorFalso:
        def __init__(self):
            self.cfg, self.feitas, self.visto = {}, [], None

        def executar_acao(self, nome):
            self.feitas.append(nome)
            return True

    import servico
    m = MotorFalso()
    pedido = {"comando": {"acao": "acordar_todos", "quando": time.time(), "id": "x1"}}
    servico._obedecer_a_janela(m, pedido)
    servico._obedecer_a_janela(m, pedido)
    checar("o agente executa o pedido da janela uma vez so'", m.feitas == ["acordar_todos"])

    # -- salvar pela janela nao apaga os MACs que o agente aprendeu ----------------
    with tempfile.TemporaryDirectory() as pasta:
        arq = pathlib.Path(pasta) / "config.json"
        arq.write_text('{"macs": {"esq": ["AA-BB-CC-DD-EE-01"]}}', encoding="utf-8")
        gravavel = conf._com_macs_do_arquivo({"porta": 1}, arq)
        checar("salvar o config inteiro preserva os MACs do arquivo",
               gravavel["macs"] == {"esq": ["AA-BB-CC-DD-EE-01"]} and gravavel["porta"] == 1)
        checar("sem arquivo, nada muda",
               conf._com_macs_do_arquivo({"porta": 1}, pathlib.Path(pasta) / "nao.json")
               == {"porta": 1})


def teste_handshake_com_prazo() -> None:
    """Revisao de 22/12/2026: um servidor que aceitava o TCP e nao falava prendia o
    cliente para sempre, e um envio pela metade embaralhava a conexao calado."""
    import socket as so
    import protocolo

    print("handshake com prazo e envio pela metade")
    prazo_real, envio_real = protocolo.PRAZO_DO_HANDSHAKE, protocolo.TIMEOUT_ENVIO_MS
    protocolo.PRAZO_DO_HANDSHAKE = 0.6
    protocolo.TIMEOUT_ENVIO_MS = 500
    ouvinte = so.create_server(("127.0.0.1", 0))
    porta = ouvinte.getsockname()[1]

    def medir(f):
        t0 = time.monotonic()
        try:
            f()
            erro = None
        except Exception as exc:
            erro = exc
        return erro, time.monotonic() - t0

    def par():
        """Duas `Conexao` com o handshake REAL feito."""
        lado: dict = {}

        def servidor():
            s, _ = ouvinte.accept()
            lado["s"] = protocolo.aceitar(s, "k", {"nome": "SRV"})[0]
        t = threading.Thread(target=servidor, daemon=True)
        t.start()
        c = protocolo.conectar("127.0.0.1", porta, "k", {"nome": "esq"})[0]
        t.join(5)
        return lado["s"], c

    try:
        erro, gasto = medir(lambda: protocolo.conectar("127.0.0.1", porta, "k", {}))
        checar("servidor que aceita e nao fala: o cliente desiste no prazo",
               isinstance(erro, TimeoutError) and gasto < 1.5, f"{gasto:.1f}s {erro!r}")
        checar("e e' OSError: o cliente vai procurar pelo anuncio na rede",
               isinstance(erro, OSError) and "CHAVE" not in str(erro))
        ouvinte.accept()[0].close()  # a conexao do caso acima

        mudo = so.create_connection(("127.0.0.1", porta))
        s, _ = ouvinte.accept()
        erro, gasto = medir(lambda: protocolo.aceitar(s, "k", {}))
        checar("quem conecta e nao se apresenta e' largado no prazo",
               isinstance(erro, protocolo.ErroProtocolo) and gasto < 1.5, f"{gasto:.1f}s")
        mudo.close()

        # Pingar um byte de vez em quando nao pode esticar o prazo.
        conta_gotas = so.create_connection(("127.0.0.1", porta))
        s, _ = ouvinte.accept()

        def pingar():
            try:
                for b in (b"\0", b"\0", b"\0") + (b"x",) * 20:
                    conta_gotas.sendall(b)
                    time.sleep(0.2)
            except OSError:
                pass
        threading.Thread(target=pingar, daemon=True).start()
        erro, gasto = medir(lambda: protocolo.aceitar(s, "k", {}))
        checar("o prazo e' do handshake INTEIRO, nao de cada leitura",
               erro is not None and gasto < 1.5, f"{gasto:.1f}s")
        conta_gotas.close()

        grande = so.create_connection(("127.0.0.1", porta))
        s, _ = ouvinte.accept()
        grande.sendall((20 * 1024 * 1024).to_bytes(4, "big"))
        erro, gasto = medir(lambda: protocolo.aceitar(s, "k", {}))
        checar("frame enorme antes de provar a chave e' recusado na hora",
               erro is not None and gasto < 0.4, f"{gasto:.1f}s")
        grande.close()

        s, c = par()
        threading.Timer(1.2, lambda: s.enviar({"t": "ping"})).start()
        erro, gasto = medir(lambda: c.receber())
        checar("depois do handshake, silencio maior que o prazo nao derruba",
               erro is None and gasto > 1.0, f"{gasto:.1f}s {erro!r}")
        s.fechar(); c.fechar()

        # `s` nunca le': o buffer enche e o envio estoura o teto no meio do frame.
        s, c = par()
        bloco = {"d": "x" * (8 * 1024 * 1024)}
        erro, gasto = medir(lambda: [c.enviar(bloco) for _ in range(4)])
        checar("envio a quem nao le' estoura o teto", isinstance(erro, OSError),
               f"{gasto:.1f}s {erro!r}")
        checar("e a conexao e' fechada: o resto do frame embaralharia os seguintes",
               c._fechada and "o envio falhou" in c.motivo_do_fecho, c.motivo_do_fecho)
        s.fechar()
    finally:
        protocolo.PRAZO_DO_HANDSHAKE = prazo_real
        protocolo.TIMEOUT_ENVIO_MS = envio_real
        ouvinte.close()


def teste_audio_religar() -> None:
    """Revisao de 22/12/2026: o ESQ reconectava com som tocando e ficava mudo; na
    queda seguinte, a thread que desligava o audio travava para sempre."""
    import audio

    print("audio: desligar e religar com som tocando")

    class Cap:
        taxa, canais = 48000, 2

        def __init__(self, receber):
            self.vivo = True

            def roda():
                while self.vivo:
                    receber(b"\0" * 3840)
                    time.sleep(0.005)
            self.t = threading.Thread(target=roda, daemon=True)
            self.t.start()

        def parar(self):
            time.sleep(0.02)
            self.vivo = False
            self.t.join()

    alvo = [("127.0.0.1", 9)]
    mudos = 0
    for _ in range(10):
        f = audio.Fonte("k", "eu", abrir_captura=Cap)
        f.definir_destinos(alvo)
        time.sleep(0.03)
        f.definir_destinos([])
        f.definir_destinos(alvo)
        time.sleep(0.05)
        antes = f.enviados
        time.sleep(0.1)
        mudos += f.enviados == antes
        f.parar()
    checar("religar com som tocando continua mandando", mudos == 0, f"{mudos}/10 mudos")

    # Fila cheia e ninguem lendo: desligar nao pode esperar por espaco.
    f = audio.Fonte("k", "eu", abrir_captura=Cap)
    f.definir_destinos(alvo)
    f._captura, viva = type("C", (), {"parar": lambda s: None})(), f._captura
    viva.parar()
    while not f._fila.full():
        f._fila.put_nowait(b"\0" * 4)
    t = threading.Thread(target=f.definir_destinos, args=([],), daemon=True)
    t.start()
    t.join(2)
    checar("desligar com a fila cheia nao trava", not t.is_alive())

    # Ligar e desligar de threads diferentes: vale o ultimo pedido.
    f = audio.Fonte("k", "eu", abrir_captura=Cap)
    ts = [threading.Thread(target=f.definir_destinos, args=(alvo if n % 2 else [],))
          for n in range(12)]
    for t in ts:
        t.start()
    for t in ts:
        t.join(5)
    checar("transicoes concorrentes: ligada se, e so' se, ha' destino",
           not any(t.is_alive() for t in ts) and f.ativa() == bool(f._destinos))
    f.parar()


def teste_config_nao_se_perde() -> None:
    """Revisao de 22/12/2026: com o config.json pela metade, mudar o volume gravava
    so' o volume -- a chave e o layout sumiam."""
    import json
    import tempfile
    import win32security as ws

    print("config.json: gravacao inteira ou nenhuma")
    reais = conf.caminho_config, conf._apos_gravar
    with tempfile.TemporaryDirectory() as tmp:
        arq = pathlib.Path(tmp) / "config.json"
        conf.caminho_config = lambda: arq
        conf._apos_gravar = lambda d: None
        try:
            inteiro = {"chave": "SEGREDO", "este_pc": "PC-esq", "pcs": [], "volume_audio": 5}
            metade = json.dumps(inteiro, indent=2)[:30]
            arq.write_text(metade, encoding="utf-8")
            checar("config pela metade: gravar uma chave devolve False",
                   conf.gravar_chave("volume_audio", 50) is False)
            checar("e nao toca no arquivo", arq.read_text(encoding="utf-8") == metade)
            arq.write_bytes(b'{"chave": "\xff\xfe"}')
            checar("UTF-8 invalido: abre com o padrao, sem estourar",
                   conf.carregar()["porta"] == conf.PORTA_PADRAO)

            arq.unlink()
            checar("sem arquivo: grava", conf.gravar_chave("volume_audio", 7) is True)
            conf._escrever(arq, inteiro)
            conf.gravar_chave("volume_audio", 50)
            lido = json.loads(arq.read_text(encoding="utf-8"))
            checar("gravar uma chave mantem o resto",
                   lido == {**inteiro, "volume_audio": 50}, str(lido))

            # Permissao propria (heranca cortada, so' este usuario): tem de seguir.
            eu = ws.GetTokenInformation(
                ws.OpenProcessToken(-1, 0x0008), ws.TokenUser)[0]
            dacl = ws.ACL()
            dacl.AddAccessAllowedAce(ws.ACL_REVISION, 0x1F01FF, eu)
            ws.SetNamedSecurityInfo(
                str(arq), ws.SE_FILE_OBJECT, ws.DACL_SECURITY_INFORMATION
                | ws.PROTECTED_DACL_SECURITY_INFORMATION, None, None, dacl, None)
            antes = conf.sids_com_acesso(arq)
            conf.gravar_chave("volume_audio", 60)
            sd = ws.GetFileSecurity(str(arq), ws.DACL_SECURITY_INFORMATION)
            checar("a permissao do arquivo segue para o novo",
                   conf.sids_com_acesso(arq) == antes and len(antes) == 1
                   and bool(sd.GetSecurityDescriptorControl()[0] & ws.SE_DACL_PROTECTED),
                   str(antes))

            # Outro processo lendo o arquivo na hora da troca.
            aberto = open(arq, encoding="utf-8")
            threading.Timer(0.15, aberto.close).start()
            conf.gravar_chave("volume_audio", 70)
            checar("arquivo aberto por outro: espera e grava",
                   json.loads(arq.read_text(encoding="utf-8"))["volume_audio"] == 70)
            aberto = open(arq, encoding="utf-8")
            try:
                conf.gravar_chave("volume_audio", 80)
            finally:
                aberto.close()
            checar("aberto o tempo todo: grava por cima, nao perde",
                   json.loads(arq.read_text(encoding="utf-8"))["volume_audio"] == 80)
            checar("nenhum .tmp fica para tras",
                   [p.name for p in pathlib.Path(tmp).iterdir()] == ["config.json"],
                   str(list(pathlib.Path(tmp).iterdir())))
        finally:
            conf.caminho_config, conf._apos_gravar = reais

    for chave, fraca in (("", False), ("senha", True), ("20261222", True),
                         ("abababababababababab", True), ("a1b2c3d4e5f6g7h", True),
                         (conf.padrao()["chave"], False)):
        checar(f"chave_fraca({chave[:12]!r}...) = {fraca}", conf.chave_fraca(chave) is fraca)


def teste_arquivos_vazio_e_repetido() -> None:
    """Revisao de 22/12/2026: um arquivo vazio cancelava a copia inteira, e dois de
    mesmo nome chegavam com o mesmo conteudo."""
    import tempfile

    print("arquivos: vazio, nome repetido e nome perigoso")
    real = arquivos.pasta_de_recebidos
    with tempfile.TemporaryDirectory() as base:
        raiz = pathlib.Path(base)
        recebidos = raiz / "recebidos"
        recebidos.mkdir()
        arquivos.pasta_de_recebidos = lambda: recebidos
        try:
            for pasta, conteudo in (("d1", "UM"), ("d2", "DOIS")):
                (raiz / pasta).mkdir()
                (raiz / pasta / "n.txt").write_text(conteudo)
            (raiz / "vazio.txt").write_bytes(b"")

            def mandar(lista, ident="id1"):
                r, saida = arquivos.Recepcao(), None
                total = sum(p.stat().st_size for p in lista)
                for m in arquivos.mensagens(lista, total, ident):
                    saida = r.aplicar(m) or saida
                return saida or []

            chegou = mandar([raiz / "d1" / "n.txt", raiz / "vazio.txt"])
            checar("arquivo vazio na selecao chega vazio, e o outro inteiro",
                   [(p.name, p.read_text()) for p in chegou]
                   == [("n.txt", "UM"), ("vazio.txt", "")], str(chegou))
            chegou = mandar([raiz / "d1" / "n.txt", raiz / "d2" / "n.txt"], "id2")
            checar("mesmo nome: cada um com o seu conteudo",
                   [(p.name, p.read_text()) for p in chegou]
                   == [("n.txt", "UM"), ("n (2).txt", "DOIS")], str(chegou))
            chegou = mandar([raiz / "d1" / "n.txt"], r"..\..\fora")
            checar("o id da transferencia nao escapa da pasta de recebidos",
                   len(chegou) == 1 and chegou[0].parent.parent == recebidos, str(chegou))
        finally:
            arquivos.pasta_de_recebidos = real
    n = arquivos._nome_seguro
    checar("nomes neutralizados igual ao agente em Rust",
           (n("a.txt:segredo"), n("NUL.txt"), n("com3"), n("COM0"), n("fim. . "),
            n("C:\\x\\y.txt")) == ("a.txt_segredo", "_NUL.txt", "_com3", "COM0", "fim",
                                   "y.txt"))
    checar("'..' e vazio viram um nome gravavel",
           n("..").startswith("arquivo-") and n("").startswith("arquivo-"))
    checar("repetidos sem extensao e com outra caixa",
           arquivos._nomes_unicos(["LEIAME", "leiame", ".env", ".env"])
           == ["LEIAME", "leiame (2)", ".env", ".env (2)"],
           str(arquivos._nomes_unicos(["LEIAME", "leiame", ".env", ".env"])))


def teste_bloqueio_solta_o_outro_pc() -> None:
    """Revisao de 22/12/2026: Win+L neste PC enquanto ele comandava o outro. O keyup
    do Win vai para a tela de bloqueio e o hook nao o ve': ficava preso do outro lado,
    e o cursor seguia la' depois de desbloquear."""
    import servico

    print("bloquear a tela comandando outro PC")
    enviados: list = []
    lo = lay.Layout([lay.PC("esq", "1", 0, 0), lay.PC("SRV", "2", 1, 0, True)])
    mover, cursor = ew.mover_cursor, []
    ew.mover_cursor = lambda *a: cursor.append(a)
    try:
        def novo():
            enviados.clear()
            c = borda.Controle(lo, "SRV", lambda d, m: enviados.append((d, m)))
            c.conectados.add("esq")
            return c

        win = {"t": "key", "vk": 0x5B, "sc": 0x5B, "ext": True, "down": True}
        l_ = {"t": "key", "vk": 0x4C, "sc": 0x26, "ext": False, "down": True}
        a = {"t": "key", "vk": 0x41, "sc": 0x1E, "ext": False, "down": True}

        c = novo()
        c._pular_para(lo.por_nome("esq"))
        c.tratar(a)
        c.tratar({**a, "down": False})  # esta ja' subiu
        c.tratar(win)
        c.tratar(l_)
        c.tratar({"t": "btn", "b": "left", "down": True, "pos": (1, 1)})
        enviados.clear()
        c.tela_bloqueou("Winlogon")
        soltos = [(m["t"], m.get("vk", m.get("b"))) for d, m in enviados
                  if d == "esq" and m.get("down") is False]
        checar("o que estava apertado no outro PC sobe, o Win por ultimo",
               soltos == [("key", 0x4C), ("btn", "left"), ("key", 0x5B)], str(soltos))
        checar("depois o outro PC e' solto", enviados[-1] == ("esq", {"t": "soltar"}),
               str(enviados[-1]))
        checar("e o teclado volta a ser deste PC", not c.remoto)

        c = novo()
        c._engolidas.add(0x4C)
        c.tela_bloqueou("Winlogon")
        checar("sem comandar ninguem: nada e' enviado", enviados == [])
        checar("e a tecla de atalho engolida nao come a proxima", not c._engolidas)

        c = novo()
        c.comandante = "esq"
        c.alvo.entrar("esquerda", 0.5)
        enviados.clear()
        c.tela_bloqueou("Winlogon")
        checar("comandado por outro PC: segue comandado (e' ele que digita a senha)",
               c.comandante == "esq" and c.alvo.ativo and enviados == [])

        c = novo()
        c.alternar_multi()
        c.tratar(win)
        enviados.clear()
        c.tela_bloqueou("Winlogon")
        checar("modo varios PCs: solta a tecla em todos e desliga o modo",
               not c.multi and enviados[0][1]["down"] is False
               and enviados[-1] == ("esq", {"t": "soltar"}), str(enviados))

        # O espelho: um CLIENTE comandando quando a tela dele bloqueia.
        injetado: list = []
        enviados_cli: list = []
        cli = cliente_falso(enviados_cli, injetado)
        cli.comando.comandando = True
        cli.comando.tratar(win)
        enviados_cli.clear()
        cli.comando.tela_bloqueou("Winlogon")
        checar("cliente: solta a tecla e so' depois devolve o comando",
               [m["t"] for m in enviados_cli] == ["in", "largar"]
               and enviados_cli[0]["ev"]["down"] is False
               and not cli.comando.comandando, str(enviados_cli))
        checar("cliente: nada e' injetado pela thread do agente", injetado == [])
    finally:
        ew.mover_cursor = mover

    f = servico.tela_foi_para_o_winlogon
    checar("so' a IDA para o Winlogon conta",
           f("Default", "Winlogon") and not f("Winlogon", "Winlogon")
           and not f("Winlogon", "Default") and not f("Default", None)
           and not f("Default", "Screen-saver"))


def teste_audio_vai_para_o_ip_real() -> None:
    """Revisao de 22/12/2026: o som do ESQ para o DIR ia para o IP do layout, que o
    DHCP ja' tinha trocado."""
    import audio
    import servidor as srvmod

    print("audio: o destino e' o IP pelo qual a fonte chegou")

    class Conn:
        def __init__(self, ip):
            self.msgs = []
            self.sock = type("S", (), {"getsockname": lambda s: (ip, 24810)})()

        def enviar(self, m):
            self.msgs.append(m)

    srv = object.__new__(srvmod.Servidor)
    srv.eu = "DIR"
    srv.layout = lay.Layout([lay.PC("DIR", "192.168.0.25", 2, 1, True),
                             lay.PC("ESQ", "192.168.0.6", 1, 1)])
    srv.audio = type("A", (), {"enviar_para": lambda s, d: None})()
    srv.audio_pedidos, srv._audio_enviado = {"DIR": {"ESQ"}}, {}
    srv.ips_clientes = {"ESQ": "192.168.0.6"}
    srv._lock = threading.Lock()
    for real, esperado in (("192.168.0.2", "192.168.0.2"), ("127.0.0.1", "192.168.0.25")):
        conn = Conn(real)
        srv.clientes = {"ESQ": conn}
        srv._audio_enviado = {}
        srv._refazer_audio()
        checar(f"conectado em {real}: manda para {esperado}",
               conn.msgs == [{"t": "audio_envia", "destinos": [[esperado, audio.PORTA]]}],
               str(conn.msgs))


def teste_clipboard_insiste() -> None:
    """Revisao de 22/12/2026: a copia que chegava com o clipboard ocupado se perdia, e
    copiar a mesma coisa aqui era ignorado."""
    print("clipboard: a copia que chegou e nao entrou e' tentada de novo")
    real, falhar, gravados = cw.escrever, [2], []

    def escrever(msg):
        if falhar[0] > 0:
            falhar[0] -= 1
            raise OSError("nao foi possivel abrir a area de transferencia")
        gravados.append(msg["dados"])

    def texto(t):
        return {"t": "clip", "fmt": "texto", "dados": t}

    nivel = cw.log.level
    cw.log.setLevel(logging.CRITICAL)
    cw.escrever = escrever
    try:
        s = cw.Sincronizador(lambda m: None, threading.Event())
        s._ultima = "antes"
        s.aplicar(texto("um"))
        checar("falhou: a impressao volta ao que era", s._ultima == "antes" and gravados == [])
        with s._lock:
            s._insistir()  # falha de novo
            s._insistir()  # agora entra
            s._insistir()  # nada a fazer
        checar("entra numa nova tentativa, uma vez so'", gravados == ["um"], str(gravados))
        checar("e nao volta para o outro PC (eco)",
               s._ultima == cw.impressao(texto("um")) and s._a_gravar is None)

        falhar[0] = 1
        s.aplicar(texto("velha"))
        s.aplicar(texto("nova"))
        with s._lock:
            s._insistir()
        checar("copia mais nova descarta a que esperava", gravados == ["um", "nova"],
               str(gravados))

        falhar[0] = 10 ** 6
        s.aplicar(texto("nunca"))
        with s._lock:
            for _ in range(cw.TENTATIVAS_DE_GRAVACAO):
                s._insistir()
        checar("desiste depois do teto", s._a_gravar is None)
    finally:
        cw.escrever = real
        cw.log.setLevel(nivel)


def teste_instalacao() -> None:
    """Mudar o programa para Arquivos de Programas sem perder nada, e voltar se falhar.

    Nada aqui toca na tarefa, no firewall nem em Program Files de verdade: as pastas
    sao temporarias e o que fala com o Windows e' trocado por uma imitacao.
    """
    print("instalacao em Arquivos de Programas")
    import tempfile

    import atualizacao as atu
    import instalacao as ins
    import motor
    import servico as svc

    # -- quem pode alterar uma pasta (leitura de permissoes de verdade)
    checar("Arquivos de Programas: so' Administrador altera",
           ins.quem_pode_alterar(ins.pasta_de_programas()) == set(),
           str(ins.quem_pode_alterar(ins.pasta_de_programas())))
    with tempfile.TemporaryDirectory() as tmp:
        checar("pasta do usuario: ele altera, e a funcao ve'",
               bool(ins.quem_pode_alterar(pathlib.Path(tmp))))

    # -- a tarefa: outro executavel, com espaco no caminho
    com_espaco = r"C:\Program Files\MultiPC-KVM\MultiPC-KVM.exe"
    checar("a tarefa aceita um executavel de outro lugar",
           f"<Command>{com_espaco}</Command>" in svc.xml_da_tarefa(com_espaco))
    try:
        import win32com.client
        agendador = win32com.client.Dispatch("Schedule.Service")
        agendador.Connect()
        definicao = agendador.NewTask(0)
        definicao.XmlText = svc.xml_da_tarefa(com_espaco)
        checar("e o Agendador entende o caminho com espaco",
               definicao.Actions.Item(1).Path == com_espaco)
    except Exception as exc:
        checar("e o Agendador entende o caminho com espaco", False, str(exc)[:70])
    tarefa_real = svc._tarefa
    acao = type("A", (), {"Path": f'"{com_espaco}"'})()
    svc._tarefa = lambda: type("T", (), {
        "Xml": "<x/>", "Definition": type("D", (), {"Actions": type("L", (), {
            "Item": lambda s, i: acao})()})()})()
    try:
        checar("le' o executavel da tarefa, com ou sem aspas",
               svc.registrada() == ("<x/>", pathlib.Path(com_espaco)))
    finally:
        svc._tarefa = tarefa_real

    # -- a instalacao inteira, com o Windows de mentira
    trocas = [(svc, "registrada"), (svc, "rodando"), (svc, "parar_tarefa"),
              (svc, "registrar"), (svc, "_rodar"), (atu, "_listar_processos"),
              (atu, "_criacao_e_imagem"), (atu, "conferir_executavel"),
              (diagnostico, "elevado"), (diagnostico, "liberar"),
              (conf, "proteger_arquivo"), (ins, "quem_pode_alterar"),
              (ins, "_criar_atalho"), (ins, "PRAZO_PARA_SUBIR"),
              (ins, "ESPERA_DO_ANTIGO")]
    originais = [(m, n, getattr(m, n)) for m, n in trocas]

    def cenario(tmp: str, *, sobe=True, confere=True, admin=True, larga=False,
                instalado_no_destino=False, com_tarefa=True, firewall=True,
                parado=False):
        """Monta as pastas e o Windows de mentira. Devolve (pastas, passos)."""
        raiz = pathlib.Path(tmp)
        antiga, baixado = raiz / "Dev", raiz / "baixado"
        destino = raiz / "Program Files" / "MultiPC-KVM"
        for p in (antiga, baixado, destino.parent):
            p.mkdir(parents=True)
        em_uso = destino if instalado_no_destino else antiga
        em_uso.mkdir(exist_ok=True)
        (em_uso / "MultiPC-KVM.exe").write_bytes(b"velho")
        (em_uso / "config.json").write_text('{"chave": "a-deste-pc", "porta": 25000}')
        (em_uso / "uso.json").write_text("{}")
        (em_uso / "kvm-agente.exe").write_bytes(b"rust")
        (baixado / "MultiPC-KVM.exe").write_bytes(b"novo")
        (baixado / "config.json").write_text('{"chave": "de-outro-pc"}')
        passos: list[tuple] = []
        no_ar = {"exe": em_uso / "MultiPC-KVM.exe" if com_tarefa and not parado
                 else None}

        def registrar(xml, rodar):
            novo = "Program Files" in xml or xml == "XML-DO-DESTINO"
            alvo = destino if novo else antiga
            passos.append(("registrar", xml, rodar))
            conteudo = (alvo / "MultiPC-KVM.exe").read_bytes()
            if rodar and (sobe or conteudo == b"velho"):
                no_ar["exe"] = alvo / "MultiPC-KVM.exe"
                if (alvo / svc.ARQ_INSTALADOR_ESPERA).is_file():
                    (alvo / svc.ARQ_AGENTE_DE_PE).write_text(conf.VERSAO)

        def parar():
            passos.append(("parar",))
            no_ar["exe"] = None

        xml_velho = "XML-DO-DESTINO" if instalado_no_destino else "XML-ANTIGO"
        svc.registrada = lambda: ((xml_velho, em_uso / "MultiPC-KVM.exe")
                                  if com_tarefa else None)
        svc.rodando = lambda: no_ar["exe"] is not None
        svc.parar_tarefa = parar
        svc.registrar = registrar
        svc._rodar = lambda *a: passos.append(("rodar", *a)) or (0, "")
        # Como no PC de verdade: o processo SYSTEM aparece pelo nome, sem o caminho.
        atu._listar_processos = lambda: ([(1, 0, "MultiPC-KVM.exe")]
                                         if no_ar["exe"] is not None else [])
        atu._criacao_e_imagem = lambda pid: None
        atu.conferir_executavel = lambda p: (
            passos.append(("conferir", p.read_bytes())), confere)[1]
        diagnostico.elevado = lambda: admin
        diagnostico.liberar = lambda tcp, udp, exe="": (
            passos.append(("firewall", tcp, exe)), (firewall, "sem permissao"))[1]
        conf.proteger_arquivo = lambda p: (
            passos.append(("proteger", p, p.read_bytes())), True)[1]
        ins.quem_pode_alterar = lambda p: {"S-1-1-0"} if larga else set()
        ins._criar_atalho = lambda exe: passos.append(("atalho", exe))
        ins.PRAZO_PARA_SUBIR, ins.ESPERA_DO_ANTIGO = 1.5, 1.0
        return antiga, baixado, destino, passos

    def rodar(baixado, destino) -> tuple[bool, str]:
        try:
            return True, ins.instalar(baixado / "MultiPC-KVM.exe", destino)
        except ins.ErroDeInstalacao as exc:
            return False, str(exc)

    nomes = lambda passos: [p[0] for p in passos]
    try:
        with tempfile.TemporaryDirectory() as tmp:
            antiga, baixado, destino, passos = cenario(tmp)
            ok, texto = rodar(baixado, destino)
            checar("muda de pasta", ok, texto)
            checar("com o .exe novo",
                   (destino / "MultiPC-KVM.exe").read_bytes() == b"novo")
            checar("o config.json e' o DESTE PC, e nao o que veio com o download",
                   "a-deste-pc" in (destino / "config.json").read_text())
            checar("a permissao fecha antes de a chave entrar no arquivo",
                   ("proteger", destino / "config.json", b"") in passos)
            checar("leva a contagem de uso e o agente em Rust",
                   (destino / "uso.json").is_file()
                   and (destino / "kvm-agente.exe").read_bytes() == b"rust")
            checar("confere o .exe novo antes de parar o antigo",
                   nomes(passos).index("conferir") < nomes(passos).index("parar"))
            checar("libera o firewall do lugar novo, na porta do config, antes de subir",
                   ("firewall", 25000, str(destino / "MultiPC-KVM.exe")) in passos
                   and nomes(passos).index("firewall") < nomes(passos).index("registrar"))
            checar("aponta a tarefa para o lugar novo",
                   str(destino / "MultiPC-KVM.exe")
                   in next(p for p in passos if p[0] == "registrar")[1])
            checar("a pasta antiga fica intacta",
                   (antiga / "MultiPC-KVM.exe").read_bytes() == b"velho"
                   and (antiga / "config.json").is_file())
            checar("e o texto diz que ela ainda tem a chave",
                   str(antiga) in texto and "chave" in texto)
            checar("nao sobra arquivo de passagem",
                   not list(destino.glob("*.novo.exe")) + list(destino.glob("*.antigo.exe"))
                   + list(destino.glob("instalacao-*.txt")))

        with tempfile.TemporaryDirectory() as tmp:
            antiga, baixado, destino, passos = cenario(tmp, sobe=False)
            ok, texto = rodar(baixado, destino)
            checar("nao ficou no ar: nao da' por instalado", not ok and "Voltou" in texto,
                   texto)
            checar("e a tarefa antiga volta, rodando",
                   passos[-1] == ("registrar", "XML-ANTIGO", True) and svc.rodando())
            checar("com o firewall do lugar antigo",
                   [p for p in passos if p[0] == "firewall"][-1][2]
                   == str(antiga / "MultiPC-KVM.exe"))

        # 23/12/2026, no PC da direita: o usuario saiu do programa antes de instalar, a
        # instalacao se desfez e ele ficou sem KVM.
        with tempfile.TemporaryDirectory() as tmp:
            antiga, baixado, destino, passos = cenario(tmp, sobe=False, parado=True)
            ok, texto = rodar(baixado, destino)
            checar("desfez com o antigo parado: o antigo sobe assim mesmo",
                   not ok and svc.rodando() and "no ar" in texto, texto)

        with tempfile.TemporaryDirectory() as tmp:
            antiga, baixado, destino, passos = cenario(tmp, instalado_no_destino=True)
            ok, texto = rodar(baixado, destino)
            checar("por cima da instalada: troca so' o .exe",
                   ok and (destino / "MultiPC-KVM.exe").read_bytes() == b"novo"
                   and "a-deste-pc" in (destino / "config.json").read_text()
                   and "proteger" not in nomes(passos), texto)
        with tempfile.TemporaryDirectory() as tmp:
            antiga, baixado, destino, passos = cenario(tmp, instalado_no_destino=True,
                                                       sobe=False)
            ok, texto = rodar(baixado, destino)
            checar("por cima, e nao subiu: o .exe anterior volta",
                   not ok and (destino / "MultiPC-KVM.exe").read_bytes() == b"velho"
                   and svc.rodando(), texto)

        for nome, opcoes in (("sem Administrador", {"admin": False}),
                             ("pasta que qualquer um altera", {"larga": True}),
                             (".exe que nao confere", {"confere": False})):
            with tempfile.TemporaryDirectory() as tmp:
                antiga, baixado, destino, passos = cenario(tmp, **opcoes)
                ok, texto = rodar(baixado, destino)
                checar(f"{nome}: recusa sem parar nada",
                       not ok and "Nada foi alterado" in texto and svc.rodando()
                       and "parar" not in nomes(passos)
                       and not (destino / "MultiPC-KVM.exe").exists()
                       and not list(destino.glob("*.novo.exe")), texto)

        with tempfile.TemporaryDirectory() as tmp:
            antiga, baixado, destino, passos = cenario(tmp, com_tarefa=False,
                                                       firewall=False)
            ok, texto = rodar(baixado, destino)
            checar("sem inicio automatico: instala e nao registra tarefa",
                   ok and "registrar" not in nomes(passos)
                   and "Iniciar com o Windows" in texto, texto)
            checar("firewall que falhou aparece no texto",
                   "Liberar no Firewall" in texto)

        # -- outra copia aberta por engano
        with tempfile.TemporaryDirectory() as tmp:
            antiga, baixado, destino, passos = cenario(tmp)
            exe_real, congelado = sys.executable, getattr(sys, "frozen", False)
            checar("do codigo-fonte nao pergunta nada", ins.copia_instalada() is None)
            try:
                sys.frozen = True
                sys.executable = str(baixado / "MultiPC-KVM.exe")
                checar("copia fora do lugar: mostra a que esta' em uso",
                       ins.copia_instalada() == antiga / "MultiPC-KVM.exe")
                sys.executable = str(antiga / "MultiPC-KVM.exe")
                checar("a propria instalada: nada a perguntar",
                       ins.copia_instalada() is None)
            finally:
                sys.executable = exe_real
                if congelado:
                    sys.frozen = congelado
                else:
                    del sys.frozen
    finally:
        for m, n, valor in originais:
            setattr(m, n, valor)

    # -- o atalho, de verdade, numa pasta temporaria
    with tempfile.TemporaryDirectory() as tmp:
        ins._criar_atalho(pathlib.Path(sys.executable), tmp)
        atalhos = list(pathlib.Path(tmp).glob("*.lnk"))
        checar("cria o atalho", [a.name for a in atalhos] == [f"{conf.APP}.lnk"])

    # -- o agente responde ao instalador (o motor e' de mentira, o laco e' o real)
    class MotorFalso:
        def __init__(self, cfg):
            self.voltas = 0
        def iniciar(self, cfg):
            pass
        def ativo(self):
            self.voltas += 1
            return self.voltas < 6
        def parar(self):
            pass
        tela_bloqueou = lambda self, d: None

    import bandeja
    guardados = [(motor, "Motor", motor.Motor), (bandeja, "criar", bandeja.criar),
                 (svc, "TEMPO_DE_PE", svc.TEMPO_DE_PE),
                 (svc, "INTERVALO_DE_VIGIA", svc.INTERVALO_DE_VIGIA),
                 (conf, "pasta_do_executavel", conf.pasta_do_executavel),
                 (ew, "SEGUIR_DESKTOP", ew.SEGUIR_DESKTOP)]
    try:
        motor.Motor, bandeja.criar = MotorFalso, lambda *a, **k: None
        svc.INTERVALO_DE_VIGIA = 0.05
        for nome, pede, tempo, esperado in (
                ("com o recado, o agente responde a versao", True, 0.1, True),
                ("motor que cai antes do prazo nao responde", True, 5.0, False),
                ("sem recado, nao escreve nada", False, 0.1, False)):
            with tempfile.TemporaryDirectory() as tmp:
                pasta = pathlib.Path(tmp)
                conf.pasta_do_executavel = lambda p=pasta: p
                svc.TEMPO_DE_PE = tempo
                if pede:
                    ins._pedir_resposta(pasta)
                svc.rodar_agente({})
                resposta = pasta / svc.ARQ_AGENTE_DE_PE
                checar(nome, resposta.is_file() == esperado and (
                    not esperado or resposta.read_text() == conf.VERSAO))
    finally:
        for m, n, valor in guardados:
            setattr(m, n, valor)

    # -- a regra do firewall da pasta ANTIGA nao vale para o lugar novo
    netsh_real, exe_real = diagnostico._netsh, sys.executable
    diagnostico._netsh = lambda *a: (0, r"Programa: C:\Dev\MultiPC-KVM.exe")
    try:
        sys.frozen = True
        sys.executable = com_espaco
        checar("regra presa a' pasta antiga conta como inexistente",
               not diagnostico.regras_existem())
        sys.executable = r"C:\Dev\MultiPC-KVM.exe"
        checar("e a do caminho certo conta", diagnostico.regras_existem())
    finally:
        diagnostico._netsh, sys.executable = netsh_real, exe_real
        del sys.frozen


def teste_supervisor_morre_com_o_pai() -> None:
    """Parar a tarefa tem de parar o programa.

    O Agendador so' conhece o processo que ELE iniciou -- e com --onefile esse
    e' o pai que desembrulha, nao o supervisor. `schtasks /end` matava o pai e
    o supervisor, filho, seguia no ar segurando os agentes.
    """
    print("supervisor morre junto com o pai do --onefile")
    import os
    import subprocess

    import win32api
    import win32con

    import servico as svc

    checar("fora do .exe nao ha' pai do --onefile para vigiar",
           svc.processo_pai_do_onefile() is None)

    # A imagem do processo e' o que impede vigiar um processo alheio que
    # herdou o PID de um pai ja' morto.
    # Comparado com o caminho REAL deste processo, e nao com sys.executable:
    # no Python da Loja, sys.executable e' um atalho.
    proprio = win32api.OpenProcess(0x1000, False, os.getpid())
    imagem = svc._imagem_do_processo(proprio)
    proprio.Close()
    checar("le' o executavel de um processo pelo handle",
           svc._mesmo_executavel(imagem, win32api.GetModuleFileName(None)),
           imagem[-40:])
    checar("e nao confunde com outro executavel",
           not svc._mesmo_executavel(imagem, os.path.join(
               os.environ["WINDIR"], "System32", "notepad.exe")))

    # Um processo de verdade faz o papel do pai: quando ele morre, o
    # supervisor recebe o sinal para encerrar.
    pai = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(1)"])
    handle = win32api.OpenProcess(win32con.SYNCHRONIZE, False, pai.pid)
    parar = threading.Event()
    svc.vigiar_o_pai(parar, handle)
    checar("com o pai vivo, o supervisor segue", not parar.is_set())
    checar("o pai morreu: o supervisor e' mandado parar", parar.wait(10))
    pai.wait()

    # Sem pai identificado, nao arma vigia nenhum (e nao estoura).
    nada = threading.Event()
    svc.vigiar_o_pai(nada, None)
    checar("sem pai, nenhum vigia", not nada.wait(0.3))


def main() -> int:
    ew.ativar_dpi()
    x0, y0, largura, altura = ew.geometria_virtual()
    print(f"desktop virtual: {largura}x{altura} em ({x0},{y0})\n")
    teste_clipboard()
    teste_layout()
    teste_injecao()
    teste_shift_direito()
    teste_teclado_numerico()
    teste_janela_sem_segundo_icone()
    teste_rede_com_nome_repetido()
    teste_travamento()
    teste_agente_tira_o_icone()
    teste_audio()
    teste_audio_roteamento()
    teste_conexao_muda()
    teste_processo_sem_janela_nao_trava_no_erro()
    teste_agente_reaproveita_a_extracao()
    teste_agente_rust_no_supervisor()
    teste_config_protegido()
    teste_fotografia_da_queda()
    teste_atualizacao()
    teste_politica_da_troca()
    teste_icone_de_estado()
    teste_switch_externo_do_hyperv()
    teste_rede_mudou_de_ip()
    teste_espera_do_sair()
    teste_renomeacao_e_tema()
    teste_leitura_no_tema_escuro()
    teste_transferencia_de_arquivos()
    teste_regra_de_firewall()
    teste_vigia_do_teclado()
    teste_raw_input_apos_religar()
    teste_hooks()
    teste_roteamento()
    teste_watchdog_devolve_comando()
    teste_quique()
    teste_movimento_bruto()
    teste_atalho_e_troca()
    teste_layout_do_servidor()
    teste_multi_monitor()
    teste_comando_do_cliente()
    teste_comando_no_servidor()
    teste_inicio_automatico()
    teste_instancia_unica()
    teste_recebidos_do_usuario_certo()
    teste_reenvio_apos_falha_de_envio()
    teste_leitura_com_paciencia()
    teste_leitura_por_ole()
    teste_identidade_herdada()
    teste_registro_sem_ruido()
    teste_bandeja_do_agente_abre()
    teste_plano_b_explica_a_falha()
    teste_contagem_de_uso()
    teste_sair_da_bandeja()
    teste_recusa_no_desktop_seguro()
    teste_pacote_apagado_por_baixo()
    teste_queda_relatada_pela_causa()
    teste_retomada_exige_gesto()
    teste_uma_janela_por_vez()
    teste_arquivo_do_explorer_lido_pelo_usuario()
    teste_arquivo_so_do_usuario_e_a_retentativa()
    teste_firewall_do_agente_rust()
    teste_reconexao_rapida()
    teste_agente_continuo()
    teste_handshake_com_prazo()
    teste_audio_religar()
    teste_config_nao_se_perde()
    teste_arquivos_vazio_e_repetido()
    teste_bloqueio_solta_o_outro_pc()
    teste_audio_vai_para_o_ip_real()
    teste_clipboard_insiste()
    teste_sair_da_bandeja_para_de_verdade()
    teste_instalacao()
    teste_supervisor_morre_com_o_pai()
    teste_desligar_hibernar_acordar()
    teste_portaudio_unico()
    print()
    if falhas:
        print(f"{len(falhas)} FALHA(S): {', '.join(falhas)}")
        return 1
    print("tudo OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
