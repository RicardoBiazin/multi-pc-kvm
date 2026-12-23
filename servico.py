"""Inicio automatico: sobe o motor no boot e o mantem no desktop de entrada.

O que isto resolve, e que o `Run` do registro nunca resolveu:

  1. **Nao subia ao reiniciar.** O executavel pede elevacao (manifest
     `requireAdministrator`, ver MultiPC-KVM.spec). O Windows ignora em
     silencio entrada de `HKCU\\...\\Run` que pede elevacao -- nao ha' como
     mostrar o prompt de UAC no logon.
  2. **Nao funcionava na tela de bloqueio.** O `Run` so' dispara depois do
     login, e um processo de usuario nao alcanca o desktop seguro.

Quem sobe o programa agora e' uma **tarefa agendada** disparada no boot, rodando
como SYSTEM (`S-1-5-18`). Nao ha' prompt de UAC a mostrar para SYSTEM, e ela
comeca antes de qualquer login.

Por que tarefa e nao um servico de verdade, ja' que a conta e o gatilho seriam
os mesmos: o `.exe` e' `--onefile`, e nesse modo o bootloader do PyInstaller
extrai o pacote e roda o Python num processo FILHO. O SCM vigia o processo que
ele criou -- o pai --, que nunca chama `StartServiceCtrlDispatcher`, e derruba o
servico em 30s com o erro 1053. Uma tarefa agendada nao exige que o processo se
apresente a ninguem, entao o modelo de dois processos deixa de importar. A
alternativa seria abandonar o `--onefile` e passar a distribuir uma pasta em vez
de um arquivo -- e copiar UM .exe para cada PC e' o jeito de instalar isto.

O supervisor nao captura nem injeta nada: ele vive na sessao 0, isolada do
teclado e da tela desde o Vista, onde um hook nunca dispara e um SendInput nao
chega a lugar nenhum. Ele lanca o **agente** na sessao do console, como SYSTEM,
no desktop que esta' recebendo o teclado, e o relanca toda vez que o agente sai
-- por troca de desktop (a tela bloqueou), por troca de usuario ou por erro.

    supervisor (sessao 0, SYSTEM)
      |
      +-- agente (sessao do console, SYSTEM, desktop Default)   <- area de trabalho
      +-- agente (sessao do console, SYSTEM, desktop Winlogon)  <- tela de bloqueio

Instalar e remover exigem Administrador; quem chama e' a janela de
configuracao, que ja' roda elevada.
"""

from __future__ import annotations

import ctypes
import logging
import os
import pathlib
import subprocess
import sys
import threading
import time
from xml.sax.saxutils import escape as escapar_xml

import win32api
import win32con
import win32event
import win32job

import configuracao as conf
import sessao_win

log = logging.getLogger("servico")

NOME = "MultiPCKVM"
DESCRICAO = ("Sobe o Multi PC - KVM no boot e o mantem no desktop de entrada, "
             "para que teclado e mouse compartilhados funcionem antes do login "
             "e na tela de bloqueio.")

# Estado da tarefa, do Agendador (TASK_STATE_RUNNING). O numero e' o mesmo em
# qualquer idioma do Windows -- ler "Em execucao" da saida do schtasks nao seria.
TAREFA_RODANDO = 4

DESKTOP_PADRAO = "Default"
SAIDA_JA_RODANDO = 3  # o agente (Python ou Rust) achou outro motor no ar
# Se o agente morrer antes disto, tratamos como falha e esperamos antes de
# tentar de novo: sem essa pausa, um config quebrado vira um lanca-e-morre em
# laco fechado, comendo CPU e enchendo o log.
VIDA_CURTA = 10.0
PAUSA_APOS_FALHA = 5.0
INTERVALO_DE_VIGIA = 0.3
# Recado entre o instalador e o agente que ele acabou de por no ar (instalacao.py):
# o primeiro arquivo pede, o segundo responde com a versao depois de TEMPO_DE_PE
# segundos com o motor ativo.
ARQ_INSTALADOR_ESPERA = "instalacao-espera.txt"
ARQ_AGENTE_DE_PE = "instalacao-ok.txt"
TEMPO_DE_PE = 10.0


# -- onde o agente avisa em que desktop quer nascer --------------------------


def _arquivo_do_desktop() -> pathlib.Path:
    """Bilhete do agente para o supervisor: o nome do desktop de entrada novo.

    Nao da' para mandar isso pelo codigo de saida (o nome e' texto, e alem de
    Default e Winlogon existe Screen-saver e o que mais o Windows criar), e o
    supervisor nao pode ler o desktop de entrada sozinho: da sessao 0 ele so'
    enxerga a propria sessao 0.
    """
    return conf.pasta_de_saida() / "servico-desktop.txt"


def _gravar_desktop(nome: str) -> None:
    try:
        _arquivo_do_desktop().write_text(nome, encoding="utf-8")
    except OSError:
        log.warning("nao consegui gravar o desktop alvo", exc_info=True)


def _ler_desktop() -> str:
    try:
        nome = _arquivo_do_desktop().read_text(encoding="utf-8").strip()
    except OSError:
        return DESKTOP_PADRAO
    return nome or DESKTOP_PADRAO


# -- a tarefa agendada -------------------------------------------------------


def _binario() -> tuple[str, str]:
    """(executavel, argumentos) que o Windows vai rodar no boot."""
    if getattr(sys, "frozen", False):
        return sys.executable, "--servico"
    script = conf.pasta_do_executavel() / "app.py"
    return sys.executable, f'"{script}" --servico'


def linha_do_agente(desktop: str) -> tuple[str, str]:
    """(executavel, linha de comando completa) do agente num dado desktop."""
    executavel, _ = _binario()
    if getattr(sys, "frozen", False):
        return executavel, f'"{executavel}" --agente --desktop "{desktop}"'
    script = conf.pasta_do_executavel() / "app.py"
    return executavel, (f'"{executavel}" "{script}" --agente '
                        f'--desktop "{desktop}"')


# -- o agente em Rust (opcional) ---------------------------------------------

NOME_DO_AGENTE_RUST = "kvm-agente.exe"


def agente_rust_ao_lado() -> pathlib.Path | None:
    """`kvm-agente.exe` na pasta deste executavel, se estiver la'."""
    achado = conf.pasta_do_executavel() / NOME_DO_AGENTE_RUST
    return achado if achado.is_file() else None


def quer_agente_rust(cfg: dict, desktop: str, rust: pathlib.Path | None) -> bool:
    """O agente em Rust atende este desktop?

    So' quando TUDO isto vale -- na duvida, o de sempre (Python):

      * `agente_rust` ligado no config.json (nasce DESLIGADO);
      * o `kvm-agente.exe` esta' ao lado deste executavel;
      * o desktop NAO e' o Default: o agente em Rust ainda nao tem os hooks do
        teclado e do mouse, entao na area de trabalho este PC nao conseguiria
        comandar os outros. Na tela de bloqueio (Winlogon) so' se recebe, e ai' o
        Rust nasce em ~40 ms em vez de ~10 s;
      * este PC nao e' o servidor (o papel de servidor so' existe em Python).
    """
    if not cfg.get("agente_rust") or rust is None:
        return False
    if desktop.lower() == DESKTOP_PADRAO.lower():
        return False
    eu = cfg.get("este_pc")
    return not any(p.get("nome") == eu and p.get("servidor")
                   for p in cfg.get("pcs") or [])


def linha_do_agente_rust(rust: pathlib.Path, desktop: str,
                         cfg: dict) -> tuple[str, str]:
    """(executavel, linha de comando) do agente em Rust num desktop.

    O `--bilhete` e' o mesmo arquivo que o agente em Python usa para dizer ao
    supervisor onde nascer depois da troca de desktop (ver `_gravar_desktop`).
    """
    log_do_agente = conf.pasta_de_saida() / (
        f"multipc-kvm-{cfg.get('este_pc', 'pc')}-agente-rust.log")
    return str(rust), (f'"{rust}" --config "{conf.caminho_config()}" '
                       f'--desktop "{desktop}" '
                       f'--bilhete "{_arquivo_do_desktop()}" '
                       f'--log "{log_do_agente}"')


_firewall_do_rust_feito: set[str] = set()


def _liberar_firewall_do_rust(exe: str) -> None:
    """Garante a regra de entrada do `kvm-agente.exe`, uma vez por processo.

    Em segundo plano: o `netsh` leva de centenas de ms a segundos, e o agente da tela
    de bloqueio nao espera por ele para nascer. A regra vale para os pacotes que
    chegarem depois, e a busca do servidor so' importa quando a conexao falha.
    """
    if exe in _firewall_do_rust_feito:
        return
    _firewall_do_rust_feito.add(exe)

    def trabalho() -> None:
        try:
            import descoberta
            import diagnostico
            ok, texto = diagnostico.liberar_agente_rust(exe, descoberta.PORTA)
            (log.info if ok else log.warning)(
                "firewall do agente em Rust (busca na rede): %s", texto)
        except Exception:
            log.warning("nao consegui liberar o firewall do agente em Rust",
                        exc_info=True)

    threading.Thread(target=trabalho, name="firewall-rust", daemon=True).start()


def escolher_agente(desktop: str, permitir_rust: bool = True,
                    cfg: dict | None = None) -> tuple[str, str, bool]:
    """(executavel, linha de comando, e_rust) do agente a lancar neste desktop.

    Qualquer tropeco aqui cai no agente em Python: a tela de bloqueio nao pode
    depender de uma otimizacao.
    """
    try:
        if permitir_rust:
            cfg = cfg if cfg is not None else conf.carregar()
            rust = agente_rust_ao_lado()
            if quer_agente_rust(cfg, desktop, rust):
                executavel, comando = linha_do_agente_rust(rust, desktop, cfg)
                _liberar_firewall_do_rust(str(rust))
                return executavel, comando, True
    except Exception:
        log.warning("nao consegui decidir pelo agente em Rust; usando o de "
                    "sempre", exc_info=True)
    executavel, comando = linha_do_agente(desktop)
    return executavel, comando, False


def xml_da_tarefa(executavel: str = "") -> str:
    """Definicao da tarefa. `executavel` vazio = este mesmo programa.

    Os ajustes que nao sao obvios, e sem os quais isto nao serviria:

      * `UserId` S-1-5-18 e `LogonType` 5 -- SYSTEM, sem senha e sem sessao.
        SID em vez de "SYSTEM" porque o nome da conta e' traduzido.
      * `ExecutionTimeLimit` PT0S -- sem limite. O padrao mata a tarefa em 3
        dias, e este programa e' para ficar no ar.
      * `DisallowStartIfOnBatteries` false -- senao um notebook na bateria
        simplesmente nao subiria.
      * `MultipleInstancesPolicy` IgnoreNew -- o Run da instalacao nao pode
        criar um segundo supervisor ao lado do que ja' esta' no ar. E' tambem o
        que deixa somar gatilhos sem risco: o segundo a disparar nao duplica
        nada.
      * DOIS gatilhos, boot E logon. So' com o de boot, um supervisor que
        morresse ficava morto ate' a maquina ser reiniciada DE VERDADE -- e
        maquina que dorme e acorda, ou que desliga com o Inicio Rapido do
        Windows, pode passar dias sem um boot que conte. Aconteceu no PC da
        esquerda em 25/09/2026: o supervisor caiu, a tarefa o levantou uma vez,
        ele caiu de novo e ninguem mais o chamou. O logon cobre todo caminho
        que termina com alguem na frente da maquina.
    """
    este, argumentos = _binario()
    executavel = executavel or este
    return f"""<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo>
    <Author>{escapar_xml(conf.AUTOR)}</Author>
    <Description>{escapar_xml(DESCRICAO)}</Description>
  </RegistrationInfo>
  <Triggers>
    <BootTrigger>
      <Enabled>true</Enabled>
    </BootTrigger>
    <LogonTrigger>
      <Enabled>true</Enabled>
    </LogonTrigger>
  </Triggers>
  <Principals>
    <Principal id="Author">
      <UserId>S-1-5-18</UserId>
      <RunLevel>HighestAvailable</RunLevel>
    </Principal>
  </Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <AllowHardTerminate>true</AllowHardTerminate>
    <StartWhenAvailable>false</StartWhenAvailable>
    <RunOnlyIfNetworkAvailable>false</RunOnlyIfNetworkAvailable>
    <IdleSettings>
      <StopOnIdleEnd>false</StopOnIdleEnd>
      <RestartOnIdle>false</RestartOnIdle>
    </IdleSettings>
    <AllowStartOnDemand>true</AllowStartOnDemand>
    <Enabled>true</Enabled>
    <Hidden>false</Hidden>
    <RunOnlyIfIdle>false</RunOnlyIfIdle>
    <WakeToRun>false</WakeToRun>
    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>
    <Priority>5</Priority>
    <RestartOnFailure>
      <Interval>PT1M</Interval>
      <Count>999</Count>
    </RestartOnFailure>
  </Settings>
  <Actions Context="Author">
    <Exec>
      <Command>{escapar_xml(executavel)}</Command>
      <Arguments>{escapar_xml(argumentos)}</Arguments>
    </Exec>
  </Actions>
</Task>
"""


def _agendador():
    import win32com.client
    agendador = win32com.client.Dispatch("Schedule.Service")
    agendador.Connect()
    return agendador.GetFolder("\\")


def _tarefa():
    """A tarefa registrada, ou None."""
    try:
        return _agendador().GetTask(NOME)
    except Exception as exc:
        log.debug("o Agendador nao entregou a tarefa %s: %s", NOME, exc)
        return None


def instalado() -> bool:
    return _tarefa() is not None


def rodando() -> bool:
    tarefa = _tarefa()
    try:
        return tarefa is not None and tarefa.State == TAREFA_RODANDO
    except Exception:
        return False


def registrada() -> tuple[str, pathlib.Path] | None:
    """(definicao em XML, executavel) da tarefa como esta' registrada, ou None."""
    tarefa = _tarefa()
    if tarefa is None:
        return None
    # O caminho pode vir entre aspas, se quem registrou foi o schtasks.
    executavel = str(tarefa.Definition.Actions.Item(1).Path).strip().strip('"')
    return str(tarefa.Xml), pathlib.Path(executavel)


def registrar(xml: str, rodar: bool) -> None:
    """Registra (ou atualiza) a tarefa com esta definicao. Exige Administrador."""
    pasta = _agendador()
    # 6 = TASK_CREATE_OR_UPDATE, 5 = TASK_LOGON_SERVICE_ACCOUNT.
    pasta.RegisterTask(NOME, xml, 6, None, None, 5)
    log.info("tarefa %s registrada", NOME)
    if rodar and not rodando():
        pasta.GetTask(NOME).Run(None)


def instalar() -> None:
    """Registra (ou atualiza) a tarefa e a poe no ar. Exige Administrador."""
    registrar(xml_da_tarefa(), rodar=True)
    log.info("inicio automatico: %s %s", *_binario())


def remover() -> None:
    """Para e apaga a tarefa. Exige Administrador."""
    tarefa = _tarefa()
    if tarefa is not None:
        try:
            tarefa.Stop(0)
            for _ in range(20):
                if not rodando():
                    break
                time.sleep(0.25)
        except Exception:
            log.warning("a tarefa nao parou no pedido", exc_info=True)
        _agendador().DeleteTask(NOME, 0)
    log.info("tarefa %s removida", NOME)


# -- o supervisor (sessao 0) -------------------------------------------------


def _prisao():
    """Job que leva os agentes junto quando o supervisor morre.

    Parar a tarefa MATA o supervisor -- nenhum `finally` dele roda. Sem isto,
    desligar o inicio automatico deixaria para tras um agente SYSTEM com os
    hooks instalados, vivo ate' o proximo boot e invisivel para quem so' olha o
    Agendador de Tarefas.
    """
    job = win32job.CreateJobObject(None, "")
    info = win32job.QueryInformationJobObject(
        job, win32job.JobObjectExtendedLimitInformation)
    info["BasicLimitInformation"]["LimitFlags"] |= \
        win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    win32job.SetInformationJobObject(
        job, win32job.JobObjectExtendedLimitInformation, info)
    return job


# DESLIGADO desde a v2.7.1. Na v2.7.0 o agente (SYSTEM) nasceu reaproveitando a
# pasta do supervisor e morreu no primeiro import ("partially initialized module
# 'typing' from C:\Windows\TEMP\_MEI..."): a sonda do PyInstaller, que so' importava
# modulos simples, nao pegou. Ate' alguem provar isto com o agente de verdade, o
# agente extrai a propria pasta, como sempre. A funcao fica para essa prova.
REAPROVEITAR_EXTRACAO = False


def ambiente_de_reuso(ambiente: dict | None = None) -> dict | None:
    """Variaveis que fazem o agente REAPROVEITAR a extracao do supervisor.

    O .exe e' `--onefile`: cada processo seu comeca desembrulhando ~30 MB numa
    pasta temporaria (`_MEIxxxx`), e o agente nasce a cada bloqueio e
    desbloqueio da tela -- em 27/11/2026 foram ~5 s so' disso no PC da esquerda
    (antivirus incluso), de ~10 s entre bloquear e o mouse voltar a passar. Um
    processo filho que herda as `_PYI_*` do pai e `PYINSTALLER_RESET_ENVIRONMENT=0`
    usa a pasta que o pai ja' extraiu: medido, 0,06 s em vez de extrair de novo.
    O ambiente do token (CreateEnvironmentBlock) nao as traz, entao o supervisor
    as repassa.

    None fora do .exe, ou se o supervisor nao tiver as variaveis.
    """
    if ambiente is None:
        if not getattr(sys, "frozen", False):
            return None
        ambiente = os.environ
    reuso = {k: v for k, v in ambiente.items() if k.startswith("_PYI_")}
    if "_PYI_APPLICATION_HOME_DIR" not in reuso or "_PYI_ARCHIVE_FILE" not in reuso:
        return None
    reuso["PYINSTALLER_RESET_ENVIRONMENT"] = "0"
    return reuso


def supervisionar(parar: threading.Event) -> None:
    """Mantem um agente vivo na sessao do console, no desktop de entrada."""
    job = _prisao()
    desktop = _ler_desktop()
    # Se um agente que reaproveita a extracao morrer ao nascer, volta-se ao modo
    # de sempre: a tela de bloqueio nao pode depender de uma otimizacao.
    reaproveitar = REAPROVEITAR_EXTRACAO and ambiente_de_reuso() is not None
    # O agente em Rust (opcional, so' fora do Default): se morrer ao nascer, volta-se
    # ao Python para sempre -- a tela de bloqueio nao pode ficar sem agente.
    usar_rust = True
    while not parar.is_set():
        sessao = sessao_win.sessao_do_console()
        if sessao is None:  # entre o boot e o Winlogon, ou troca de usuario
            parar.wait(2)
            continue
        executavel, comando, e_rust = escolher_agente(desktop, usar_rust)
        try:
            processo = sessao_win.lancar_na_sessao(
                sessao, desktop, executavel, comando,
                ambiente_extra=(ambiente_de_reuso()
                                if reaproveitar and not e_rust else None))
        except Exception:
            log.error("nao consegui lancar o agente na sessao %d, desktop %s",
                      sessao, desktop, exc_info=True)
            desktop = DESKTOP_PADRAO  # o desktop anotado pode nem existir mais
            parar.wait(PAUSA_APOS_FALHA)
            continue
        try:
            win32job.AssignProcessToJobObject(job, processo)
        except Exception:
            log.warning("o agente ficou fora do job; se me matarem a forca ele "
                        "sobrevive", exc_info=True)

        nasceu = time.monotonic()
        codigo = None
        try:
            while not parar.is_set():
                codigo = sessao_win.esperar(processo, 1.0)
                if codigo is not None:
                    break
                if sessao_win.sessao_do_console() != sessao:
                    log.info("a sessao do console mudou; encerrando o agente")
                    sessao_win.encerrar(processo)
                    codigo = sessao_win.esperar(processo, 5.0)
                    break
            if parar.is_set():
                sessao_win.encerrar(processo)
                sessao_win.esperar(processo, 5.0)
                return
        finally:
            processo.Close()

        if codigo == sessao_win.SAIDA_TROCOU_DESKTOP:
            desktop = _ler_desktop()
            log.info("o desktop de entrada virou %s; relancando", desktop)
            continue
        log.info("o agente%s saiu com codigo %s", " (Rust)" if e_rust else "",
                 codigo)
        desktop = _ler_desktop()
        if time.monotonic() - nasceu < VIDA_CURTA:
            if e_rust:
                if codigo != SAIDA_JA_RODANDO:
                    usar_rust = False
                    log.warning("o agente em Rust morreu ao nascer (codigo %s); "
                                "daqui em diante so' o de Python", codigo)
            elif reaproveitar:
                reaproveitar = False
                log.warning("o agente morreu ao nascer reaproveitando a "
                            "extracao do supervisor; daqui em diante cada "
                            "agente extrai a propria (mais lento, mais seguro)")
            parar.wait(PAUSA_APOS_FALHA)


def _imagem_do_processo(handle) -> str:
    """Caminho do executavel de um processo, so' com acesso LIMITADO."""
    buf = ctypes.create_unicode_buffer(1024)
    tamanho = ctypes.c_ulong(len(buf))
    if ctypes.windll.kernel32.QueryFullProcessImageNameW(
            int(handle), 0, buf, ctypes.byref(tamanho)):
        return buf.value
    return ""


def processo_pai_do_onefile():
    """Handle do processo pai, SE ele for o bootloader deste mesmo .exe.

    Com `--onefile` o programa sao dois processos: o pai desembrulha e espera;
    o filho e' quem roda o Python. O Agendador so' conhece o PAI. Confere-se a
    imagem para nao ficar vigiando um processo alheio que tenha herdado o PID
    de um pai que ja' morreu. None fora do .exe, ou se o pai nao for o nosso.
    """
    if not getattr(sys, "frozen", False):
        return None
    acesso = win32con.SYNCHRONIZE | 0x1000  # PROCESS_QUERY_LIMITED_INFORMATION
    try:
        handle = win32api.OpenProcess(acesso, False, os.getppid())
    except Exception:
        return None
    if not _mesmo_executavel(_imagem_do_processo(handle), sys.executable):
        handle.Close()
        return None
    return handle


def _mesmo_executavel(a: str, b: str) -> bool:
    """Compara pelo ARQUIVO, nao pelo texto do caminho.

    Texto engana: nome curto 8.3 (GRRR03~1), atalho de execucao da Loja, caixa
    diferente. O teste deste modulo caiu exatamente nisso -- no Python da Loja,
    `sys.executable` e' um atalho e o Windows devolve o caminho real.
    """
    if not a or not b:
        return False
    try:
        return os.path.samefile(a, b)
    except OSError:
        return os.path.normcase(a) == os.path.normcase(b)


def vigiar_o_pai(parar: threading.Event, pai) -> None:
    """Quando o processo pai morrer, o supervisor encerra junto.

    Sem isto, `schtasks /end` -- e o "Finalizar" do Agendador, e o "Sair" do
    icone -- respondiam "ÊXITO" e nao paravam NADA. Visto em 04/10/2026 no PC
    da esquerda: a lista de processos depois do /end era identica a' de antes.
    O Agendador matava o pai do --onefile, que e' o unico que ele conhece; o
    supervisor de verdade, o filho, seguia no ar segurando os agentes.

    `parar` faz o laco do supervisor encerrar o agente e voltar; o processo
    sai, o job object fecha, e o que sobrou cai junto.
    """
    if pai is None:
        return

    def esperar() -> None:
        win32event.WaitForSingleObject(pai, win32event.INFINITE)
        log.info("o processo pai (o que o Agendador conhece) terminou; o "
                 "supervisor encerra junto")
        parar.set()

    threading.Thread(target=esperar, name="vigia-do-pai", daemon=True).start()


def rodar_como_servico() -> int:
    """O processo que a tarefa agendada roda no boot. So' sai se o matarem."""
    log.info("supervisor no ar (sessao do console: %s)",
             sessao_win.sessao_do_console() or "nenhuma ainda")
    parar = threading.Event()
    pai = processo_pai_do_onefile()
    if pai is None:
        log.info("sem processo pai do --onefile para vigiar")
    vigiar_o_pai(parar, pai)
    supervisionar(parar)
    return 0


# -- o agente (sessao do console, num desktop) -------------------------------


_SEM_JANELA = 0x08000000  # CREATE_NO_WINDOW


def _rodar(*comando: str) -> tuple[int, str]:
    """Roda um utilitario do Windows sem janela. Devolve (codigo, saida)."""
    r = subprocess.run(list(comando), capture_output=True,
                       creationflags=_SEM_JANELA)
    # Os utilitarios de console escrevem na pagina OEM (cp850 aqui), nao na
    # ANSI: decodificado como ANSI, "nao" vira "n�o" no log.
    saida = (r.stdout + r.stderr).decode("oem", "replace").strip()
    return r.returncode, saida


def parar_tarefa() -> None:
    """Para a tarefa AGORA, sem desregistrar: ela volta no proximo boot/logon.

    Pelo `schtasks /end`, e nao pelo COM do Agendador. A versao anterior pedia
    a tarefa por COM, e `_tarefa()` engole qualquer erro devolvendo None --
    entao, chamada da thread do icone da bandeja, ela via None e voltava sem
    fazer NADA e sem dizer nada. O log do PC da esquerda mostra o resultado
    duas vezes: "Sair pedido pela bandeja" e a vida seguindo, sem uma linha de
    erro. Um utilitario de linha de comando nao depende do estado de COM da
    thread que o chama. Levanta RuntimeError com a saida dele se falhar.
    """
    codigo, saida = _rodar("schtasks.exe", "/end", "/tn", NOME)
    if codigo != 0:
        raise RuntimeError(f"schtasks /end devolveu {codigo}: {saida}")


def _encerrar_tudo() -> None:
    """O "Sair" do icone do agente, e o unico que encerra de verdade.

    Matar so' o agente nao adianta: o supervisor o relanca em segundos, e para
    quem clicou o programa "nao fecha". Quem precisa parar e' a TAREFA -- e o
    agente roda como SYSTEM, entao para a propria tarefa sem pedir UAC a
    ninguem. O job object leva o agente junto quando o supervisor morre.

    Nao desregistra a tarefa: fechar hoje nao deve significar nunca mais
    ligar sozinho. Ela volta no proximo boot ou logon -- e' o que o rotulo do
    menu promete. Para desligar de vez, a janela tem "Iniciar com o Windows".
    """
    log.info("Sair pedido pela bandeja: parando a tarefa de inicio automatico")
    # Primeiro o /end: com ele o Agendador da' a tarefa por encerrada A PEDIDO
    # e nao a "ressuscita" pelo RestartOnFailure um minuto depois.
    try:
        parar_tarefa()
    except Exception as exc:
        log.warning("schtasks /end falhou (%s); seguindo para derrubar o "
                    "supervisor direto", exc)
    # E depois o supervisor, SEMPRE -- nao so' quando o /end falha. O /end
    # responde "ÊXITO" e mata so' o pai do --onefile; o supervisor de verdade
    # e' o filho. Era o que fazia esta mesma funcao, na v2.3.4, parecer certa
    # e nao fechar nada. Derrubado o supervisor (unico MultiPC-KVM na sessao
    # 0), o job object leva este agente junto.
    codigo, saida = _rodar("taskkill.exe", "/f", "/fi", "SESSION eq 0",
                           "/im", "MultiPC-KVM.exe")
    log.info("taskkill do supervisor devolveu %d: %s", codigo, saida)
    _, resta = _rodar("tasklist.exe", "/fi", "SESSION eq 0",
                      "/fi", "IMAGENAME eq MultiPC-KVM.exe")
    if "MultiPC-KVM.exe" in resta:
        log.error("o Sair nao conseguiu encerrar o supervisor. Pare como "
                  "Administrador: schtasks /end /tn %s e depois "
                  "taskkill /f /im MultiPC-KVM.exe", NOME)


_janela_aberta = None  # processo da janela que a bandeja abriu, se viva


def _abrir_janela() -> None:
    """Abre a janela de configuracao a partir do icone da bandeja.

    Com o inicio automatico ligado, o unico icone na bandeja e' o do agente --
    nao ha' janela nenhuma no ar. Ele nasceu so' com o estado, e clicar nele
    nao fazia nada: para quem usa, o programa "nao abre mais". Era o icone
    certo, sem a acao que se espera dele.

    A janela sobe como SYSTEM, no mesmo desktop; ela nao vai iniciar motor
    nenhum, porque a trava de instancia unica e o proprio aviso da janela
    cuidam disso (ver motor.JaRodando e interface._iniciar).
    """
    global _janela_aberta
    sessao = sessao_win.sessao_do_console()
    if sessao is None:
        log.warning("sem sessao no console; nao da' para abrir a janela")
        return
    # UMA janela por vez. Sem isto, cada clique no icone abria mais uma -- e
    # como elas nascem como SYSTEM, nem sempre aparecem na frente de quem
    # clicou, entao a reacao natural e' clicar de novo. Em 30/09/2026 isso
    # rendeu tres processos e duas janelas anunciando o mesmo PC na rede, cada
    # uma tentando iniciar o motor e esbarrando na trava de instancia unica --
    # que o usuario viu como "Nao consegui iniciar".
    if _janela_aberta is not None:
        if sessao_win.esperar(_janela_aberta, 0) is None:
            log.info("a janela de configuracao ja' esta' aberta")
            return
        _janela_aberta.Close()
        _janela_aberta = None
    executavel, _ = _binario()
    desktop = sessao_win.meu_desktop() or DESKTOP_PADRAO
    try:
        _janela_aberta = sessao_win.lancar_na_sessao(
            sessao, desktop, executavel, f'"{executavel}"', o_que="janela")
        log.info("janela de configuracao aberta pela bandeja")
    except Exception:
        log.warning("nao consegui abrir a janela pela bandeja", exc_info=True)


def deve_sair_por_troca(meu: str | None, entrada: str | None, continuo: bool,
                        seguir_falhou: bool) -> bool:
    """O agente deve sair para o supervisor relanca-lo no desktop de entrada?

    Nao, se o desktop e' o mesmo (ou ainda nao da' para saber). Tambem nao se
    for o agente CONTINUO -- nasceu no Default e a thread que injeta acompanha o
    desktop (entrada_win.acompanhar_desktop): assim a conexao com o servidor
    sobrevive ao bloqueio e a' senha. Se acompanhar falhou, volta ao modo antigo.
    """
    if entrada is None or meu is None:
        return False
    if entrada.lower() == meu.lower():
        return False
    return not (continuo and not seguir_falhou)


def tela_foi_para_o_winlogon(antes: str | None, agora: str | None) -> bool:
    """A tela acabou de ir para o desktop seguro (bloqueio, UAC, Ctrl+Alt+Del)?

    A protecao de tela (`Screen-saver`) nao conta: ela some no primeiro toque, e
    devolver o comando ali tiraria o cursor do PC onde a pessoa estava.
    """
    return (agora is not None and agora.lower() == "winlogon"
            and (antes is None or antes.lower() != "winlogon"))


def rodar_agente(cfg: dict) -> int:
    """Sobe o motor e vigia o desktop de entrada. Devolve o codigo de saida.

    Sai com SAIDA_TROCOU_DESKTOP quando a tela bloqueia (ou desbloqueia): hook
    e SendInput valem para um desktop so', entao quem atende o desktop novo tem
    de ser um processo novo -- o supervisor o lanca. EXCETO o agente "continuo"
    (v2.10.0): quem nasceu no Default fica e a thread que injeta acompanha o
    desktop, para a conexao nao cair no bloqueio nem na senha (ver
    `deve_sair_por_troca`).
    """
    import motor

    meu = sessao_win.meu_desktop()
    log.info("agente no desktop %s (entrada: %s)", meu,
             sessao_win.desktop_de_entrada())

    import entrada_win as ew
    continuo = (bool(cfg.get("agente_continuo", True)) and meu is not None
                and meu.lower() == DESKTOP_PADRAO.lower())
    if continuo:
        ew.SEGUIR_DESKTOP = True
        log.info("agente continuo: fica no ar na tela de bloqueio e na senha "
                 "(a conexao nao cai); \"agente_continuo\": false no config.json "
                 "volta a reiniciar a cada troca de desktop")

    def trocou() -> str | None:
        entrada = sessao_win.desktop_de_entrada()
        if not deve_sair_por_troca(meu, entrada, continuo,
                                   ew.seguir_desktop_falhou.is_set()):
            return None
        return entrada

    alvo = trocou()
    if alvo:  # nasceu no desktop errado -- a tela mudou entre o lance e o start
        _gravar_desktop(alvo)
        return sessao_win.SAIDA_TROCOU_DESKTOP

    m = motor.Motor(cfg)
    try:
        m.iniciar(cfg)
    except motor.JaRodando as exc:
        # A janela esta' com o motor no ar. Nao e' erro de configuracao: o
        # supervisor tenta de novo daqui a pouco, e quando a janela parar o
        # agente assume.
        log.error("%s", exc)
        return SAIDA_JA_RODANDO
    except ValueError as exc:
        log.error("configuracao incompleta: %s", exc)
        log.error("o inicio automatico le' o config.json ao lado do "
                  "executavel; abra a janela de configuracao e marque "
                  "'Iniciar com o Windows' de novo para grava-lo la'")
        return 2
    # A bandeja tambem no agente: sem isto, ligar o inicio automatico fazia o
    # icone sumir de vez, porque quem o criava era so' a janela -- e com a
    # tarefa no ar nao ha' janela nenhuma. O icone nasce e morre a cada troca
    # de desktop, junto com o agente.
    icone = None
    try:
        import bandeja
        icone = bandeja.criar(_abrir_janela, _encerrar_tudo, m, acoes=True,
                              titulo="inicio automatico",
                              rotulo_abrir="Abrir configuracao",
                              rotulo_sair="Sair (volta no proximo logon)")
        if icone is None:
            log.info("sem icone na bandeja (pystray indisponivel)")
    except Exception:
        log.warning("nao consegui por o icone na bandeja", exc_info=True)

    nasceu = time.monotonic()
    instalador_espera = (conf.pasta_do_executavel() / ARQ_INSTALADOR_ESPERA).is_file()
    config_visto = _mtime_do_config()
    # O que ja' estava pedido no config antes de nascer este agente NUNCA roda: o
    # agente renasce a cada bloqueio de tela, e repetir um "desligar todos" velho
    # desligaria os PCs de novo.
    try:
        m.comando_visto = conf.id_do_comando(conf.carregar())
    except Exception:
        m.comando_visto = None
    proxima_leitura = time.monotonic() + INTERVALO_DO_CONFIG
    visto = meu
    try:
        while True:
            time.sleep(INTERVALO_DE_VIGIA)
            if continuo:
                entrada = sessao_win.desktop_de_entrada()
                if tela_foi_para_o_winlogon(visto, entrada):
                    try:
                        m.tela_bloqueou(entrada)
                    except Exception:
                        log.warning("falha ao soltar o outro PC no bloqueio",
                                    exc_info=True)
                visto = entrada or visto
            if time.monotonic() >= proxima_leitura:
                proxima_leitura = time.monotonic() + INTERVALO_DO_CONFIG
                config_visto = _reler_audio(m, config_visto)
            alvo = trocou()
            if alvo:
                log.info("o desktop de entrada virou %s; saindo para nascer la'",
                         alvo)
                _gravar_desktop(alvo)
                return sessao_win.SAIDA_TROCOU_DESKTOP
            if not m.ativo():
                log.error("o motor parou sozinho")
                return 1
            if instalador_espera and time.monotonic() - nasceu >= TEMPO_DE_PE:
                instalador_espera = False
                _responder_ao_instalador()
    finally:
        m.parar()
        tirar_da_bandeja(icone)


def _responder_ao_instalador() -> None:
    try:
        (conf.pasta_do_executavel() / ARQ_AGENTE_DE_PE).write_text(
            conf.VERSAO, encoding="utf-8")
        log.info("avisei o instalador que o motor esta' de pe'")
    except OSError:
        log.warning("nao consegui avisar o instalador", exc_info=True)


INTERVALO_DO_CONFIG = 2.0  # s entre olhadas no config.json por mudanca de audio


def _mtime_do_config() -> float:
    try:
        return conf.caminho_config().stat().st_mtime
    except OSError:
        return 0.0


def _reler_audio(m, visto: float) -> float:
    """A janela de configuracao e' OUTRO processo: o que ela grava em `ouvir` e
    `volume_audio` chega ao agente pelo arquivo. Devolve o mtime visto."""
    agora = _mtime_do_config()
    if agora == visto:
        return visto
    try:
        cfg = conf.carregar()
        quer = sorted(set(cfg.get("ouvir") or []))
        if quer != sorted(set(m.cfg.get("ouvir") or [])):
            log.info("audio: a configuracao mudou, ouvindo agora: %s",
                     ", ".join(quer) or "ninguem")
            m.ouvir(quer)
        volume = int(cfg.get("volume_audio", 100))
        if volume != int(m.cfg.get("volume_audio", 100)):
            m.volume(volume / 100)
        opcoes = dict(cfg.get("opcoes") or {})
        if opcoes != dict(m.cfg.get("opcoes") or {}):
            log.info("opcoes da troca de PC mudaram no config.json; aplicando")
            m.opcoes(opcoes)
        _obedecer_a_janela(m, cfg)
    except Exception:
        log.debug("nao consegui reler o audio do config.json", exc_info=True)
    return agora


def _obedecer_a_janela(m, cfg: dict) -> None:
    """A janela e' OUTRO processo e nao tem o motor: um botao dela ("desligar
    todos") chega aqui pelo config.json (chave `comando`)."""
    acao, id_ = conf.comando_pendente(cfg, getattr(m, "comando_visto", None))
    if not acao:
        return
    m.comando_visto = id_
    log.warning("a janela pediu: %s", acao)
    if not m.executar_acao(acao):
        log.warning("o motor nao esta' no ar: %s nao foi feito", acao)


def tirar_da_bandeja(icone) -> None:
    """Remove o icone ANTES de o agente sair.

    O agente sai a cada bloqueio/desbloqueio da tela para renascer no desktop
    novo. Saindo sem tirar o icone, o Windows o deixava la' -- um icone morto,
    que so' some quando o mouse passa por cima. A cada bloqueio, mais um: o
    usuario via a bandeja cheia de copias do KVM (16/11/2026).
    """
    if icone is None:
        return
    try:
        icone.stop()
    except Exception:
        log.debug("nao consegui tirar o icone da bandeja", exc_info=True)
