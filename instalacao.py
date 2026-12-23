"""Poe o programa em `C:\\Program Files\\MultiPC-KVM` (`--instalar`).

O inicio automatico roda o .exe como SYSTEM. Se a pasta dele aceita escrita de um
usuario comum (`C:\\Dev`, a area de trabalho, uma pasta compartilhada), qualquer
programa desse usuario pode trocar o .exe e virar SYSTEM no proximo boot. Em
Arquivos de Programas so' Administrador altera.

Serve para MUDAR uma instalacao que ja' funciona, sem reconfigurar nada:

1. acha onde o programa esta' hoje pela propria tarefa agendada;
2. copia o .exe novo e o confere (`--conferir-pacote`) ANTES de parar o antigo;
3. para o antigo, traz o config.json deste PC (com a permissao fechada), a contagem
   de uso e o agente em Rust;
4. refaz as regras do Firewall, que sao presas ao caminho do .exe, e aponta a tarefa
   para o lugar novo;
5. espera o motor ficar de pe'. Se nao ficar, volta tudo como estava.

A pasta antiga fica intacta: e' dela que se volta atras. Roda-se de novo por cima
de uma instalacao em Arquivos de Programas para trocar o .exe por um mais novo.
"""

from __future__ import annotations

import ctypes
import logging
import os
import pathlib
import shutil
import sys
import time

import atualizacao
import configuracao as conf
import diagnostico
import servico

log = logging.getLogger("instalacao")

NOME_DO_EXE = f"{conf.APP_ARQUIVO}.exe"
# So' da instalacao em uso: sao deste PC (o config carrega a identidade dele).
DADOS = ("uso.json", "uso-historico.jsonl")
# Vem de onde o instalador esta' (o Release baixado) ou, faltando, da pasta antiga.
ACOMPANHANTES = (servico.NOME_DO_AGENTE_RUST, "ligar-inicio-automatico.bat",
                 "ativar-agente-rust.bat", "desativar-agente-rust.bat")

ESPERA_DO_ANTIGO = 15.0   # s ate' os processos antigos sairem; depois sao mortos
PRAZO_PARA_SUBIR = 90.0   # s ate' o motor novo estar no ar
TEMPO_DE_PE = 10.0        # s seguidos no ar para dizer que deu certo

CSIDL_PROGRAM_FILES = 0x26
SID_TRUSTEDINSTALLER = ("S-1-5-80-956008885-3418522649-1831038044-1853292631-"
                        "2271478464")
SID_CRIADOR = "S-1-3-0"  # so' vale para quem criar algo la' dentro: Administrador
# Escrever, criar, apagar, mudar permissao ou dono; GENERIC_WRITE e GENERIC_ALL.
DIREITOS_DE_ALTERAR = (0x2 | 0x4 | 0x10 | 0x40 | 0x100 | 0x10000 | 0x40000
                       | 0x80000 | 0x40000000 | 0x10000000)


class ErroDeInstalacao(Exception):
    """A instalacao nao foi feita. O texto diz como o PC ficou."""


def pasta_de_programas() -> pathlib.Path:
    """`C:\\Program Files`, perguntado ao Windows (a variavel de ambiente e' do
    usuario, e isto roda como Administrador)."""
    buf = ctypes.create_unicode_buffer(260)
    if ctypes.windll.shell32.SHGetFolderPathW(None, CSIDL_PROGRAM_FILES, None, 0,
                                              buf) != 0 or not buf.value:
        raise ErroDeInstalacao("o Windows nao disse onde fica Arquivos de Programas")
    return pathlib.Path(buf.value)


def quem_pode_alterar(pasta: pathlib.Path) -> set[str]:
    """SIDs, alem de SYSTEM e Administradores, que podem mudar o que ha' na pasta."""
    import win32security as ws
    confiaveis = {*conf.SIDS_PERMITIDOS, SID_TRUSTEDINSTALLER}
    sd = ws.GetFileSecurity(str(pasta), ws.DACL_SECURITY_INFORMATION
                            | ws.OWNER_SECURITY_INFORMATION)
    achados = {ws.ConvertSidToStringSid(sd.GetSecurityDescriptorOwner())}
    dacl = sd.GetSecurityDescriptorDacl()
    if dacl is None:
        return {"(sem DACL: acesso livre)"}
    for i in range(dacl.GetAceCount()):
        (tipo, _), mascara, sid = dacl.GetAce(i)[:3]
        if tipo == ws.ACCESS_ALLOWED_ACE_TYPE and mascara & DIREITOS_DE_ALTERAR:
            achados.add(ws.ConvertSidToStringSid(sid))
    return achados - confiaveis - {SID_CRIADOR}


# -- os passos ---------------------------------------------------------------


def _processos(exes: set[pathlib.Path]) -> list[int]:
    """PIDs do programa nestes caminhos, menos o deste instalador."""
    return [p for exe in exes
            for p in atualizacao.processos_antigos(exe, time.time() + 1)]


def _parar(exes: set[pathlib.Path]) -> None:
    """Para a tarefa e as janelas do programa que rodam destes caminhos."""
    if servico.rodando():
        servico.parar_tarefa()
    limite = time.monotonic() + ESPERA_DO_ANTIGO
    # Espera tambem o Agendador dar a tarefa por parada: com ela "em execucao" ele
    # ignora o pedido de subir a nova (IgnoreNew).
    while (_processos(exes) or servico.rodando()) and time.monotonic() < limite:
        time.sleep(0.5)
    for pid in _processos(exes):
        log.info("encerrando o processo %d, que nao saiu sozinho", pid)
        servico._rodar("taskkill.exe", "/f", "/t", "/pid", str(pid))
    for _ in range(10):
        if not _processos(exes):
            return
        time.sleep(0.5)
    raise ErroDeInstalacao("o programa antigo nao fechou")


def _copiar_config(de: pathlib.Path, para: pathlib.Path) -> None:
    """Copia o config.json com a permissao fechada ANTES de a chave entrar nele."""
    if not de.is_file():
        return
    conteudo = de.read_bytes()
    para.write_bytes(b"")
    if not conf.proteger_arquivo(para):
        raise ErroDeInstalacao("nao consegui restringir a permissao do config.json")
    para.write_bytes(conteudo)


def _copiar_arquivos(origem: pathlib.Path, dados: pathlib.Path | None,
                     destino: pathlib.Path) -> None:
    if dados is not None:
        _copiar_config(dados / "config.json", destino / "config.json")
        for nome in DADOS:
            if (dados / nome).is_file():
                shutil.copyfile(dados / nome, destino / nome)
    for nome in ACOMPANHANTES:
        for pasta in (origem, dados):
            if pasta is not None and (pasta / nome).is_file():
                shutil.copyfile(pasta / nome, destino / nome)
                break


def _liberar_firewall(exe: pathlib.Path) -> str:
    """Regras de entrada para este .exe. Devolve "" ou o que nao deu certo."""
    import descoberta
    cfg = conf._ler(exe.parent / "config.json") or conf.carregar()
    ok, texto = diagnostico.liberar(int(cfg.get("porta") or conf.PORTA_PADRAO),
                                    descoberta.PORTA, str(exe))
    (log.info if ok else log.warning)("firewall: %s", texto)
    return "" if ok else texto


def _ficou_de_pe(exe: pathlib.Path, com_motor: bool) -> bool:
    """A tarefa, um processo deste .exe e o motor no ar por TEMPO_DE_PE seguidos?

    `com_motor` False: antes da mudanca o motor ja' nao rodava (layout incompleto,
    por exemplo); exigi-lo agora desfaria uma instalacao boa.
    """
    import motor
    limite = time.monotonic() + PRAZO_PARA_SUBIR
    desde = None
    while time.monotonic() < limite:
        bem = (servico.rodando() and bool(_processos({exe}))
               and (motor.outro_motor_no_ar() or not com_motor))
        if not bem:
            desde = None
        elif desde is None:
            desde = time.monotonic()
        elif time.monotonic() - desde >= TEMPO_DE_PE:
            return True
        time.sleep(0.5)
    return False


def _criar_atalho(exe: pathlib.Path) -> None:
    """Atalho no menu Iniciar de todos os usuarios. E' conforto: falhar nao importa."""
    try:
        import win32com.client
        casca = win32com.client.Dispatch("WScript.Shell")
        pasta = pathlib.Path(casca.SpecialFolders("AllUsersPrograms"))
        atalho = casca.CreateShortcut(str(pasta / f"{conf.APP}.lnk"))
        atalho.TargetPath = str(exe)
        atalho.WorkingDirectory = str(exe.parent)
        atalho.Save()
    except Exception:
        log.warning("nao consegui criar o atalho no menu Iniciar", exc_info=True)


def _desfazer(exe: pathlib.Path, trocou: bool, havia_exe: bool,
              tarefa: tuple[str, pathlib.Path] | None, no_ar: bool) -> bool:
    """Volta ao que era. Cada passo tenta, mesmo que o anterior falhe."""
    tudo_certo = True

    def passo(o_que: str, fazer) -> None:
        nonlocal tudo_certo
        try:
            fazer()
        except Exception:
            tudo_certo = False
            log.error("ao desfazer: %s falhou", o_que, exc_info=True)

    passo("parar o novo", lambda: _parar({exe}))
    if trocou and havia_exe:
        passo("devolver o .exe anterior",
              lambda: os.replace(exe.with_name(atualizacao.ARQ_ANTIGO), exe))
    if tarefa is not None:
        xml, exe_antigo = tarefa
        passo("refazer o firewall", lambda: _liberar_firewall(exe_antigo))
        passo("devolver a tarefa", lambda: servico.registrar(xml, rodar=no_ar))
    return tudo_certo


# -- a instalacao ------------------------------------------------------------


def instalar(origem: pathlib.Path | None = None,
             destino: pathlib.Path | None = None) -> str:
    """Instala e devolve o texto para o usuario. Levanta ErroDeInstalacao."""
    if origem is None:
        if not getattr(sys, "frozen", False):
            raise ErroDeInstalacao("so' o .exe se instala; rode o "
                                   f"{NOME_DO_EXE} --instalar")
        origem = pathlib.Path(sys.executable)
    if not diagnostico.elevado():
        raise ErroDeInstalacao("instalar exige Administrador. Nada foi alterado.")
    destino = destino or pasta_de_programas() / conf.APP_ARQUIVO
    exe = destino / NOME_DO_EXE
    if exe.is_file() and os.path.samefile(origem, exe):
        raise ErroDeInstalacao(f"este programa ja' e' o instalado em {destino}. "
                               "Nada foi alterado.")

    import motor
    tarefa = servico.registrada()
    no_ar, com_motor = servico.rodando(), motor.outro_motor_no_ar()
    exe_antigo = tarefa[1] if tarefa else None
    if exe_antigo is not None and exe_antigo.name.casefold() == NOME_DO_EXE.casefold():
        dados = exe_antigo.parent
    else:  # sem tarefa, ou tarefa do codigo-fonte (python.exe)
        dados = origem.parent
    if exe_antigo is not None and not exe_antigo.is_file():
        log.warning("a tarefa aponta para %s, que nao existe mais", exe_antigo)
    log.info("instalando a v%s em %s | hoje: %s | dados de: %s", conf.VERSAO, destino,
             exe_antigo or "sem inicio automatico", dados)

    # 1. Tudo o que da' para conferir com o programa antigo ainda no ar.
    novo = destino / atualizacao.ARQ_NOVO
    try:
        destino.mkdir(exist_ok=True)
        estranhos = quem_pode_alterar(destino)
        if estranhos:
            raise ErroDeInstalacao(f"{destino} pode ser alterada por quem nao e' "
                                   f"Administrador ({', '.join(sorted(estranhos))})")
        shutil.copyfile(origem, novo)
        if not atualizacao.conferir_executavel(novo):
            raise ErroDeInstalacao("a copia do programa nao passou na conferencia "
                                   "(--conferir-pacote)")
    except (OSError, ErroDeInstalacao) as exc:
        novo.unlink(missing_ok=True)
        raise ErroDeInstalacao(f"{exc}. Nada foi alterado.") from exc

    # 2. A troca. Daqui em diante, qualquer falha volta ao que era.
    trocou, havia_exe = False, exe.is_file()
    aviso = ""
    try:
        _parar({p for p in (exe_antigo, dados / NOME_DO_EXE, origem, exe)
                if p is not None and p.name.casefold() == NOME_DO_EXE.casefold()})
        if dados.resolve() == destino.resolve():
            dados = None  # ja' mora aqui: so' o .exe muda
        _copiar_arquivos(origem.parent, dados, destino)
        if havia_exe:
            os.replace(exe, exe.with_name(atualizacao.ARQ_ANTIGO))
            trocou = True
        os.replace(novo, exe)
        aviso = _liberar_firewall(exe)
        if tarefa is not None:
            servico.registrar(servico.xml_da_tarefa(str(exe)), rodar=True)
            if not _ficou_de_pe(exe, com_motor):
                raise ErroDeInstalacao("o programa nao ficou no ar no lugar novo")
    except Exception as exc:
        log.error("a instalacao falhou; desfazendo", exc_info=True)
        novo.unlink(missing_ok=True)
        voltou = _desfazer(exe, trocou, havia_exe, tarefa, no_ar)
        raise ErroDeInstalacao(
            f"{exc}. " + ("Voltou tudo como estava." if voltou else
                          "NAO consegui voltar tudo como estava: abra o programa da "
                          "pasta antiga e marque 'Iniciar com o Windows'.")) from exc

    exe.with_name(atualizacao.ARQ_ANTIGO).unlink(missing_ok=True)
    _criar_atalho(exe)
    texto = f"Versao {conf.VERSAO} instalada em {destino}."
    if tarefa is None:
        texto += ("\n\nAbra pelo menu Iniciar e marque 'Iniciar com o Windows' para "
                  "ele subir sozinho.")
    else:
        texto += " O inicio automatico ja' roda de la'."
        if dados is not None:
            texto += (f"\n\nA pasta antiga, {dados}, ficou como estava. O config.json "
                      "dela ainda tem a chave: quando estiver tudo certo, apague-o "
                      f"junto com o {NOME_DO_EXE}.")
    if aviso:
        texto += (f"\n\nFalta o Firewall ({aviso}): abra o programa e clique em "
                  "Liberar no Firewall.")
    log.info("%s", texto.replace("\n", " "))
    return texto


# -- outra copia aberta por engano -------------------------------------------


def copia_instalada() -> pathlib.Path | None:
    """O .exe do inicio automatico, se este processo for OUTRA copia dele.

    Depois da mudanca a pasta antiga continua no disco. Aberta dali, a janela le' e
    grava o config.json antigo, que ninguem mais usa: o usuario salva e nada muda.
    """
    if not getattr(sys, "frozen", False):
        return None
    tarefa = servico.registrada()
    if tarefa is None:
        return None
    exe = tarefa[1]
    if (exe.name.casefold() != NOME_DO_EXE.casefold() or not exe.is_file()
            or servico._mesmo_executavel(str(exe), sys.executable)):
        return None
    return exe
