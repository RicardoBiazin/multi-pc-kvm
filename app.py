"""Multi PC - KVM -- um teclado e um mouse para varios PCs Windows na mesma rede.

Sem argumentos abre a janela de configuracao. O mesmo executavel serve para
todos os PCs: quem e' servidor e quem e' cliente sai do layout, e cada maquina
so' precisa saber qual da lista e' ela ("Este PC e'").

    MultiPC-KVM.exe                 janela de configuracao
    MultiPC-KVM.exe --sem-janela    sobe direto pelo config gravado
    MultiPC-KVM.exe --sem-captura   servidor so' com area de transferencia (teste)
    MultiPC-KVM.exe --instalar      poe o programa em Arquivos de Programas

Os dois modos abaixo sao chamados pelo Windows, nao por gente (ver servico.py):

    MultiPC-KVM.exe --servico       o supervisor do inicio automatico (sessao 0)
    MultiPC-KVM.exe --agente        o motor num desktop, lancado pelo supervisor

Atalho de panico: Ctrl+Alt+Shift+Esc devolve teclado e mouse ao servidor.
"""

from __future__ import annotations

import argparse
import logging
import os
import pathlib
import sys
import threading

import configuracao as conf
import entrada_win as ew


def configurar_log(nome_do_pc: str, verboso: bool, parte: str = "") -> None:
    manipuladores: list[logging.Handler] = [
        logging.FileHandler(conf.caminho_log(nome_do_pc, parte), encoding="utf-8")
    ]
    if sys.stdout is not None:  # no .exe sem console, stdout nao existe
        manipuladores.append(logging.StreamHandler(sys.stdout))
    logging.basicConfig(
        level=logging.DEBUG if verboso else logging.INFO,
        format="%(asctime)s %(levelname)-7s %(name)-10s %(message)s",
        # Com data: o programa agora fica dias no ar como tarefa de boot, e sem
        # ela duas linhas do mesmo horario em dias diferentes sao
        # indistinguiveis. Custou caro uma vez: comparando o log dos dois PCs
        # para achar uma falha de clipboard, linhas de dias diferentes pareciam
        # a mesma tarde e a conclusao saiu errada.
        datefmt="%Y-%m-%d %H:%M:%S",
        handlers=manipuladores,
    )
    logging.getLogger("PIL").setLevel(logging.WARNING)


def conferir_o_proprio_pacote() -> str:
    """Avisa quando o pacote do `--onefile` sumiu por baixo de nos.

    Em 28/09/2026 a pasta de extracao (%TEMP%\\_MEIxxxxx) foi apagada com o
    programa RODANDO: sobraram so' os 28 DLL que o Windows mantem travados
    enquanto carregados, e todo o resto -- base_library.zip inclusive -- se foi.
    A partir dali qualquer import tardio morre, e morreu: FileNotFoundError no
    meio de uma copia de arquivo.

    Um limpador de temporarios (Limpeza de Disco, Sensor de Armazenamento,
    antivirus) faz isso sem avisar em programa que fica dias no ar -- e este
    fica. Detectar e' barato e a saida e' simples: reabrir.
    """
    if not getattr(sys, "frozen", False):
        return ""
    pasta = getattr(sys, "_MEIPASS", "")
    if not pasta:
        return ""
    import pathlib
    faltando = [n for n in ("base_library.zip",)
                if not (pathlib.Path(pasta) / n).exists()]
    if not faltando:
        return ""
    return (f"o pacote deste executavel sumiu de {pasta} enquanto ele rodava "
            f"(falta {', '.join(faltando)}). Alguma limpeza de temporarios "
            f"passou por cima. FECHE E ABRA o programa: ele se extrai de novo")


MODULOS_DO_PROGRAMA = (
    "alvo", "arquivos", "atualizacao", "audio", "aviso", "bandeja", "borda", "cliente", "cursor_virtual", "politica",
    "clipboard_win", "configuracao", "contador", "descoberta", "diagnostico",
    "energia", "entrada_win", "instalacao", "interface", "layout", "motor", "protocolo", "redes",
    "relatorio", "servico", "servidor", "sessao_win", "tema", "wol",
)


def conferir_pacote() -> int:
    """Importa todos os modulos e usa a cifra, sem abrir janela nem rede.

    Prova de que o .exe tem tudo o que precisa. Devolve 0, ou 4 com o erro
    em `conferir-pacote.txt` ao lado do .exe (no --windowed nao ha' console).
    """
    import importlib
    import traceback
    try:
        for nome in MODULOS_DO_PROGRAMA:
            importlib.import_module(nome)
        import pyaudiowpatch  # o som: tem de estar no pacote (PortAudio dentro)
        from cryptography.fernet import Fernet
        Fernet(Fernet.generate_key()).encrypt(b"ok")
        return 0
    except BaseException:
        erro = traceback.format_exc()
        try:
            destino = pathlib.Path(sys.executable).with_name("conferir-pacote.txt")
            destino.write_text(erro, encoding="utf-8")
        except OSError:
            pass
        if sys.stderr:
            sys.stderr.write(erro)
        return 4


def mostrar_caixa(texto: str, icone: int) -> int:
    """Caixa de mensagem na frente de tudo, para os modos sem janela."""
    import ctypes
    FRENTE = 0x10000 | 0x40000  # MB_SETFOREGROUND | MB_TOPMOST
    return ctypes.windll.user32.MessageBoxW(None, texto, conf.APP, icone | FRENTE)


def instalar(silencioso: bool) -> int:
    """`--instalar`: devolve 0 se instalou, 5 se nao (o log e a caixa dizem por que)."""
    import instalacao
    try:
        texto, codigo = instalacao.instalar(), 0
    except instalacao.ErroDeInstalacao as exc:
        texto, codigo = f"Nao instalei: {exc}", 5
        logging.getLogger("app").error("%s", texto)
    if not silencioso:
        mostrar_caixa(texto, 0x10 if codigo else 0x40)
    return codigo


def abrir_a_instalada() -> bool:
    """Esta e' outra copia do programa instalado? Oferece abrir a certa.

    Devolve True se abriu a outra, e esta deve sair.
    """
    import subprocess
    import atualizacao
    import instalacao
    exe = instalacao.copia_instalada()
    if exe is None:
        return False
    SIM_OU_NAO, SIM = 0x4 | 0x20, 6
    if mostrar_caixa(
            f"O programa em uso neste PC esta' em\n{exe.parent}\n\nEsta e' outra "
            f"copia, em\n{conf.pasta_do_executavel()}\n\nO que voce mudar aqui nao "
            f"vale para o programa em uso. Abrir o que esta' em uso?",
            SIM_OU_NAO) != SIM:
        return False
    subprocess.Popen([str(exe)], close_fds=True, env=atualizacao.ambiente_limpo())
    return True


def precarregar_modulos() -> None:
    """Importa, na thread principal, o que as threads de partida vao precisar."""
    import descoberta  # noqa: F401
    import diagnostico  # noqa: F401
    import motor  # noqa: F401
    import redes  # noqa: F401
    import servico  # noqa: F401


def diagnostico_de_partida(cfg: dict, log) -> None:
    """Linhas de diagnostico do inicio: so' escrevem no log, nada decide por elas."""
    import descoberta as _desc
    import diagnostico
    # O hash da chave e' o jeito de conferir se os dois PCs tem a mesma sem
    # mostrar a chave: se estes 8 digitos diferem, o handshake vai falhar.
    log.info("chave (hash): %s", _desc.impressao_da_chave(cfg.get("chave", ""))
             or "NAO DEFINIDA")
    if conf.chave_fraca(cfg.get("chave", "")):
        log.warning("CHAVE FRACA: quem estiver na mesma rede pode adivinha-la, "
                    "controlar estes PCs e ler o que se digita. Abra a janela, "
                    "clique em Gerar e use a chave nova em todos os PCs")
    log.info("administrador: %s | placas de rede: %s",
             "sim" if diagnostico.elevado() else "NAO",
             diagnostico.resumo_das_placas())
    conflitos = diagnostico.programas_conflitantes()
    if conflitos:
        log.error("CONFLITO: %s esta' rodando e faz a mesma coisa que este "
                  "programa. Os dois disputam os hooks de mouse e teclado e "
                  "nenhum funciona direito -- feche um dos dois.",
                  ", ".join(conflitos))
    publicas = diagnostico.redes_publicas()
    if publicas:
        log.warning("rede '%s' marcada como Publica: o Windows bloqueia a busca "
                    "na rede e as conexoes de entrada nesse modo",
                    ", ".join(sorted(set(publicas))))


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--sem-janela", action="store_true",
                   help="roda pelo config gravado, sem abrir janela "
                        "(o log vai so' para o arquivo)")
    p.add_argument("--sem-captura", action="store_true",
                   help="servidor sem hooks: so' area de transferencia (teste)")
    p.add_argument("--servico", action="store_true",
                   help=argparse.SUPPRESS)  # a tarefa chama; ver servico.py
    p.add_argument("--agente", action="store_true",
                   help=argparse.SUPPRESS)  # o supervisor chama; ver servico.py
    p.add_argument("--desktop", default="",
                   help=argparse.SUPPRESS)  # em que desktop nos puseram
    p.add_argument("--relatorio", action="store_true",
                   help="gera o relatorio de diagnostico e sai")
    p.add_argument("-v", "--verboso", action="store_true")
    p.add_argument("--conferir-pacote", action="store_true",
                   help=argparse.SUPPRESS)  # o empacotar.py chama; ver la'
    p.add_argument("--pos-atualizacao", action="store_true",
                   help=argparse.SUPPRESS)  # o ajudante da atualizacao; ver atualizacao.py
    p.add_argument("--instalar", action="store_true",
                   help="instala em Arquivos de Programas, levando a configuracao "
                        "e o inicio automatico deste PC (pede Administrador)")
    p.add_argument("--silencioso", action="store_true",
                   help="com --instalar: sem caixa de mensagem, so' log e codigo de saida")
    args = p.parse_args()

    if args.conferir_pacote:
        return conferir_pacote()

    if args.pos_atualizacao:
        # O ajudante: nao abre janela nem motor. Para o antigo, abre o novo e
        # espera a confirmacao; senao, desfaz a troca do .exe.
        configurar_log("", args.verboso, "atualizacao")
        import atualizacao
        return atualizacao.pos_atualizacao()

    if args.instalar:
        configurar_log("", args.verboso, "instalacao")
        return instalar(args.silencioso)

    # Versao recem-instalada pela atualizacao: avisa o ajudante que ficou de pe'.
    import atualizacao
    atualizacao.limpar_restos()
    threading.Thread(target=atualizacao.confirmar_se_pendente,
                     name="confirma-atualizacao", daemon=True).start()

    # A config vem antes do log: e' dela que sai o nome do PC no arquivo.
    if args.servico:
        # Antes de qualquer outra coisa: nada aqui embaixo -- DPI, monitores,
        # placas de rede -- diz respeito a quem vive na sessao 0.
        configurar_log("", args.verboso, "servico")
        import servico
        return servico.rodar_como_servico()

    cfg = conf.carregar()
    # Antes do log: se a identidade estiver errada, o proprio NOME DO ARQUIVO
    # de log sai errado, e ficam dois PCs escrevendo com o mesmo nome.
    aviso_de_identidade = conf.corrigir_identidade(cfg)
    configurar_log(cfg.get("este_pc", ""), args.verboso,
                   "agente" if args.agente else "")
    ew.ativar_dpi()  # antes de qualquer leitura de coordenada

    cfg["capturar"] = not args.sem_captura
    log = logging.getLogger("app")
    x0, y0, largura, altura = ew.geometria_virtual()
    telas = ew.monitores()
    log.info("%s v%s (por %s) | este PC: '%s' | desktop virtual %dx%d em "
             "(%d,%d) | %d monitor(es): %s", conf.APP, conf.VERSAO, conf.AUTOR,
             cfg.get("este_pc"), largura, altura, x0, y0, len(telas),
             ", ".join(f"{w}x{h} em ({x},{y})" + ("*" if p else "")
                       for x, y, w, h, p in telas))
    area = sum(w * h for _, _, w, h, _ in telas)
    if len(telas) > 1 and area < largura * altura:
        log.info("%.0f%% do retangulo do desktop nao esta' em tela nenhuma; o "
                 "cursor sera' puxado para a tela mais proxima nesses pedacos",
                 100 * (1 - area / (largura * altura)))
    pacote = conferir_o_proprio_pacote()
    if pacote:
        log.error("PACOTE INCOMPLETO: %s", pacote)
    if aviso_de_identidade:
        log.error("IDENTIDADE: %s", aviso_de_identidade)
    log.info("configuracao: %s", conf.caminho_config())
    log.info("log e relatorios: %s", conf.pasta_de_saida())
    aviso_de_permissao = conf.proteger_config_existente()
    if aviso_de_permissao:
        (log.warning if aviso_de_permissao.startswith("ATENCAO") else log.info)(
            "%s", aviso_de_permissao)
    if conf.migrar_inicio_automatico():
        log.info("inicio automatico apontava para a versao anterior "
                 "(2pc_1Kit.exe); passou a apontar para este executavel")

    import servico
    # So' a janela faz essa limpeza: o agente roda como SYSTEM e nao tem nada
    # que consultar o Agendador de Tarefas por COM a cada nascimento.
    if not args.agente and servico.instalado() and conf.inicio_automatico():
        # Sobra da epoca do registro. Nunca chegou a rodar (o Windows descarta
        # entrada de Run que pede UAC), mas se um dia rodasse seriam dois
        # motores brigando pelos mesmos hooks depois do login.
        conf.definir_inicio_automatico(False)
        log.info("apaguei a entrada antiga de inicio automatico no registro: "
                 "quem sobe o programa agora e' a tarefa agendada")

    if args.agente:
        # O agente nasce a cada bloqueio e desbloqueio da tela, e quem esta' na
        # frente do PC espera ele conectar para poder digitar a senha (medido
        # em 27/11/2026: ~10 s). O diagnostico so' escreve no log -- consulta
        # rede publica e processos, que levou ate' 4 s -- e nao pode ficar no
        # caminho: roda ao lado, e o agente conecta enquanto ele termina.
        #
        # ANTES de a thread nascer, a principal importa tudo o que as duas vao
        # usar. Duas threads importando ao mesmo tempo (a do diagnostico: redes ->
        # dataclasses -> typing; a principal: motor -> layout -> dataclasses) caem
        # numa corrida do importador e uma delas ve' `typing` pela metade:
        # "partially initialized module 'typing' ... no attribute 'ClassVar'". Foi
        # isso que matou o agente na v2.7.0 e, duas vezes seguidas, ao acordar o
        # PC em 28/11/2026 -- eu havia culpado o reaproveitamento da extracao.
        precarregar_modulos()
        import travamento
        travamento.ativar()  # pilhas de todas as threads se o agente parar de vez
        threading.Thread(target=diagnostico_de_partida, args=(cfg, log),
                         name="diagnostico", daemon=True).start()
    else:
        diagnostico_de_partida(cfg, log)

    if args.relatorio:
        import relatorio
        caminho = relatorio.gerar(cfg)
        log.info("relatorio gravado em %s", caminho)
        print(caminho)
        return 0

    # O farol fica no ar enquanto o programa estiver aberto, mesmo antes de
    # Iniciar: e' assim que os outros PCs conseguem enxergar este aqui.
    farol = None
    if cfg.get("descoberta", True):
        import descoberta
        farol = descoberta.Farol(descoberta.descritor(cfg))
        farol.start()

    if args.agente:
        import servico
        log.info("modo agente, desktop pedido: %s", args.desktop or "?")
        return servico.rodar_agente(cfg)

    if not args.sem_janela:
        if abrir_a_instalada():
            return 0
        import interface
        interface.abrir(cfg, farol)
        return 0

    import motor
    m = motor.Motor(cfg)
    try:
        m.iniciar(cfg)
    except motor.JaRodando as exc:
        log.error("%s", exc)
        return 3
    except ValueError as exc:
        log.error("configuracao incompleta: %s", exc)
        log.error("abra o programa sem --sem-janela para configurar")
        return 2
    try:
        while m.ativo():
            threading.Event().wait(0.5)
    except KeyboardInterrupt:
        log.info("encerrado pelo usuario")
    finally:
        m.parar()
    return 0


def executar() -> int:
    """`main()` com rede de seguranca para os processos SEM ninguem olhando.

    O .exe e' `--windowed`: uma excecao que escapa vira uma caixa "Unhandled
    exception in script", modal. No agente do inicio automatico (SYSTEM, num
    desktop que ninguem ve') ela fica la' para sempre: o processo nao morre, o
    supervisor nunca percebe a falha e o recuo dele nunca roda (v2.7.0, a esquerda
    ficou sem teclado e mouse na tela de senha). Aqui a falha vai para um arquivo
    e o processo SAI com codigo 1, que o supervisor enxerga.
    """
    try:
        return main()
    except SystemExit:
        raise
    except BaseException:
        import traceback
        parte = next((a.lstrip("-") for a in sys.argv
                      if a in ("--agente", "--servico", "--pos-atualizacao")), "")
        if not parte:
            raise  # a janela: o usuario esta' olhando, a caixa de erro serve
        texto = traceback.format_exc()
        try:
            logging.getLogger("app").critical("o processo '%s' morreu:\n%s",
                                              parte, texto)
        except Exception:
            pass
        try:
            destino = conf.pasta_de_saida() / f"erro-fatal-{parte}.txt"
            destino.write_text(texto, encoding="utf-8")
        except Exception:
            pass
        os._exit(1)


if __name__ == "__main__":
    sys.exit(executar())
