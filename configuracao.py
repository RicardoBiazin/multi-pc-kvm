"""Carga e gravacao do config.json, e o registro de inicio automatico.

O config fica em %APPDATA%\\MultiPC-KVM\\config.json, e nao ao lado do .exe: assim
sobrevive a troca do executavel e nao esbarra em permissao de Program Files.
Se houver um config.json ao lado do .exe, ele ganha -- e' a forma de levar a
mesma configuracao pronta para o outro PC num pendrive.
"""

from __future__ import annotations

import json
import logging
import os
import pathlib
import secrets
import socket
import sys
import threading
import time
import uuid

log = logging.getLogger("config")

# Nome de EXIBICAO: janela, bandeja, rodape, relatorio, regra de firewall.
APP = "Multi PC - KVM"
# Nome usado em ARQUIVO e PASTA. Sem espacos de proposito: espaco em nome de
# executavel obriga aspas em todo caminho que o referencia -- script, regra de
# firewall e, principalmente, a chave de inicio automatico do Windows, que e'
# onde isso costuma quebrar em silencio.
APP_ARQUIVO = "MultiPC-KVM"
# Nome anterior do programa. Fica aqui so' para achar a configuracao gravada
# antes da renomeacao (v1.3): dentro dela esta' a CHAVE COMPARTILHADA, e perde-la
# obrigaria a reconfigurar os dois PCs. Ver `pasta_de_dados`.
APP_ANTIGO = "2pc_1Kit"
# Fonte unica da versao: janela, log, relatorio e o anuncio na rede leem daqui.
# O `empacotar.py` tambem gera o versao.txt do executavel a partir dela.
VERSAO = "2.11.0"
AUTOR = "Ricardo Biazin"
LINKEDIN = "https://www.linkedin.com/in/ricardo-biazin/"

PORTA_PADRAO = 24810
CHAVE_REGISTRO = r"Software\Microsoft\Windows\CurrentVersion\Run"


def pasta_do_executavel() -> pathlib.Path:
    if getattr(sys, "frozen", False):
        return pathlib.Path(sys.executable).parent
    return pathlib.Path(__file__).resolve().parent


def pasta_de_dados() -> pathlib.Path:
    base = os.environ.get("APPDATA") or str(pathlib.Path.home())
    destino = pathlib.Path(base) / APP_ARQUIVO
    destino.mkdir(parents=True, exist_ok=True)
    _herdar_config_antigo(pathlib.Path(base) / APP_ANTIGO, destino)
    return destino


def _herdar_config_antigo(antiga: pathlib.Path, nova: pathlib.Path) -> None:
    """Traz o config.json da pasta usada antes da renomeacao (v1.3).

    Sem isto, atualizar o programa apagaria a configuracao do ponto de vista do
    usuario: o arquivo continuaria no disco, mas numa pasta que ninguem mais le'.
    Dentro dele esta' a CHAVE COMPARTILHADA -- e uma chave nova de um lado so'
    faz o handshake falhar sem explicacao obvia.

    Copia, nao move: se o usuario voltar para a versao anterior por algum motivo,
    ela ainda encontra a configuracao dela onde esperava.
    """
    novo = nova / "config.json"
    antigo = antiga / "config.json"
    if novo.exists() or not antigo.is_file():
        return
    try:
        novo.write_bytes(antigo.read_bytes())
    except OSError:
        pass  # sem permissao ou disco cheio: segue com a configuracao padrao


def caminho_config() -> pathlib.Path:
    ao_lado = pasta_do_executavel() / "config.json"
    if ao_lado.exists():
        return ao_lado
    return pasta_de_dados() / "config.json"


# -- permissoes do config.json -----------------------------------------------
#
# O config guarda a CHAVE COMPARTILHADA, e ao lado do .exe ele herda as
# permissoes da pasta: em `C:\Dev` (e no compartilhamento `Dev-esquerdo` que
# aponta para ela) qualquer usuario do PC -- e da rede, conforme o
# compartilhamento -- consegue le'-lo. Quem le' a chave entra na rede do KVM e
# passa a injetar teclas e cliques. Quem precisa do arquivo e' so' o programa,
# que roda como Administrador (a janela) ou SYSTEM (o inicio automatico).

SID_SYSTEM = "S-1-5-18"
SID_ADMINISTRADORES = "S-1-5-32-544"
SIDS_PERMITIDOS = {SID_SYSTEM, SID_ADMINISTRADORES}
# Usuarios, Todos, Usuarios autenticados: o que uma pasta comum concede.
SIDS_LARGOS = ("S-1-5-32-545", "S-1-1-0", "S-1-5-11")


def sids_com_acesso(caminho: pathlib.Path) -> set[str]:
    """SIDs que a DACL do arquivo MENCIONA (concedendo ou negando)."""
    import win32security
    sd = win32security.GetFileSecurity(
        str(caminho), win32security.DACL_SECURITY_INFORMATION)
    dacl = sd.GetSecurityDescriptorDacl()
    achados: set[str] = set()
    if dacl is None:
        return {"(sem DACL: acesso livre)"}
    for i in range(dacl.GetAceCount()):
        sid = dacl.GetAce(i)[2]
        achados.add(win32security.ConvertSidToStringSid(sid))
    return achados


def proteger_arquivo(caminho: pathlib.Path) -> bool:
    """Deixa o arquivo acessivel so' a SYSTEM e aos Administradores.

    Corta a heranca da pasta e concede controle total aos dois. Usa os SIDs
    (`*S-1-5-18`) e nao os nomes, que mudam com o idioma do Windows. Devolve
    True se, no fim, a DACL so' menciona esses dois.
    """
    import subprocess
    if not caminho.is_file():
        return False
    argumentos = ["icacls", str(caminho), "/inheritance:r", "/grant:r",
                  f"*{SID_SYSTEM}:F", f"*{SID_ADMINISTRADORES}:F"]
    try:
        subprocess.run(argumentos, capture_output=True, check=False,
                       creationflags=0x08000000)  # CREATE_NO_WINDOW
        # Sobra de ACE explicita dada a grupos largos (raro, mas barato tirar).
        subprocess.run(["icacls", str(caminho), "/remove:g",
                        *[f"*{s}" for s in SIDS_LARGOS]],
                       capture_output=True, check=False, creationflags=0x08000000)
        return sids_com_acesso(caminho) <= SIDS_PERMITIDOS
    except Exception:
        return False


def config_protegido(caminho: pathlib.Path | None = None) -> bool:
    """A DACL do config.json so' menciona SYSTEM e Administradores?"""
    caminho = caminho or caminho_config()
    try:
        return sids_com_acesso(caminho) <= SIDS_PERMITIDOS
    except Exception:
        return False


def _ao_lado_do_executavel(destino: pathlib.Path) -> bool:
    return (getattr(sys, "frozen", False)
            and destino.parent.resolve() == pasta_do_executavel().resolve())


def proteger_config_existente() -> str:
    """Chamado ao abrir: fecha a permissao de um config.json antigo.

    So' no .exe e so' no arquivo AO LADO dele (o de %APPDATA% ja' e' do usuario).
    Devolve uma linha para o log, ou "" se nao havia o que fazer.
    """
    destino = pasta_do_executavel() / "config.json"
    if not _ao_lado_do_executavel(destino) or not destino.is_file():
        return ""
    if config_protegido(destino):
        return ""
    if proteger_arquivo(destino):
        return ("config.json tinha permissao larga (a chave compartilhada estava "
                "legivel por outros usuarios): agora so' SYSTEM e Administradores")
    return ("ATENCAO: nao consegui restringir a permissao do config.json; a "
            "chave compartilhada pode estar legivel por outros usuarios")


_pasta_de_saida: pathlib.Path | None = None
_caminho_log: pathlib.Path | None = None


def pasta_de_saida() -> pathlib.Path:
    """Onde ficam o log e os relatorios: **ao lado do executavel**.

    E' onde o usuario vai procurar. Se a pasta nao aceitar escrita (o .exe numa
    pasta protegida, ou num pendrive travado), cai para %APPDATA% em vez de
    impedir o programa de abrir.
    """
    global _pasta_de_saida
    if _pasta_de_saida is not None:
        return _pasta_de_saida
    destino = pasta_do_executavel()
    sonda = destino / f".{APP_ARQUIVO.lower()}-teste-de-escrita"
    try:
        sonda.write_bytes(b"")
        sonda.unlink()
        _pasta_de_saida = destino
    except OSError:
        _pasta_de_saida = pasta_de_dados()
    return _pasta_de_saida


def nome_de_arquivo(texto: str) -> str:
    """Deixa `texto` usavel em nome de arquivo."""
    return "".join(c if c.isalnum() or c in "-_" else "-" for c in texto)


def caminho_log(nome_do_pc: str = "", parte: str = "") -> pathlib.Path:
    """Caminho do log. O nome do PC entra no arquivo na primeira chamada.

    Fica fixo depois disso, para o relatorio ler exatamente o log que esta'
    sendo escrito.

    `parte` separa quem escreve: a janela, o `servico` e o `agente` podem estar
    no ar ao mesmo tempo, e tres processos gravando o mesmo arquivo embaralham
    justamente o que se vai ler para entender uma falha de inicio.
    """
    global _caminho_log
    if _caminho_log is None:
        sufixo = f"-{nome_de_arquivo(nome_do_pc)}" if nome_do_pc else ""
        if parte:
            sufixo += f"-{parte}"
        _caminho_log = pasta_de_saida() / f"{APP_ARQUIVO.lower()}{sufixo}.log"
    return _caminho_log


def padrao() -> dict:
    """Configuracao de primeira execucao: so' este PC, ja' como servidor."""
    eu = socket.gethostname()
    return {
        "este_pc": eu,
        "porta": PORTA_PADRAO,
        "chave": secrets.token_urlsafe(32),
        "iniciar_ao_abrir": True,
        "usar_bandeja": True,
        "descoberta": True,
        "avisar_troca": True,
        # Contagem de teclas e cliques por PC (ver contador.py). Opcional, mas
        # nasce ligada: quem nao quiser desmarca "Contar" no painel Uso.
        "contar_uso": True,
        # "sistema" segue o tema do Windows; "claro" e "escuro" mandam nele.
        "tema": "sistema",
        "pcs": [
            {"nome": eu, "ip": ip_local(), "coluna": 2, "linha": 1,
             "servidor": True},
        ],
    }


# A chave que o botao Gerar cria tem 43 caracteres sorteados. Abaixo disto aqui, e'
# palavra, data ou sequencia -- e o anuncio na rede leva um pedaco do hash dela, que
# da' para comparar com uma lista de senhas sem tocar em nenhum dos PCs.
TAMANHO_MINIMO_DA_CHAVE = 16
LETRAS_DIFERENTES_NA_CHAVE = 8


def chave_fraca(chave: str) -> bool:
    """A chave da' para adivinhar? Vazia nao conta: isso ja' e' outro aviso."""
    chave = (chave or "").strip()
    return bool(chave) and (len(chave) < TAMANHO_MINIMO_DA_CHAVE
                            or len(set(chave)) < LETRAS_DIFERENTES_NA_CHAVE)


def ip_local() -> str:
    """IP a sugerir para esta maquina.

    Delega ao `redes`, que enumera as placas de verdade: o truque antigo do
    "socket UDP para fora" devolvia so' a placa da rota padrao, e numa maquina
    com Wi-Fi e cabo em redes diferentes isso escondia metade das opcoes.
    """
    import redes
    return redes.ip_padrao()


def _apos_gravar(destino: pathlib.Path) -> None:
    """Arquivo novo herda a permissao da pasta: fecha-a de novo se preciso."""
    try:
        if _ao_lado_do_executavel(destino) and not config_protegido(destino):
            proteger_arquivo(destino)
    except Exception:
        pass  # proteger e' reforco; nunca pode impedir de gravar


def _copiar_permissao(de: pathlib.Path, para: pathlib.Path) -> None:
    """Da' a `para` a mesma DACL de `de` (inclusive a heranca cortada)."""
    import win32security as ws
    sd = ws.GetFileSecurity(str(de), ws.DACL_SECURITY_INFORMATION)
    controle, _ = sd.GetSecurityDescriptorControl()
    partes = ws.DACL_SECURITY_INFORMATION | (
        ws.PROTECTED_DACL_SECURITY_INFORMATION if controle & ws.SE_DACL_PROTECTED
        else ws.UNPROTECTED_DACL_SECURITY_INFORMATION)
    ws.SetNamedSecurityInfo(str(para), ws.SE_FILE_OBJECT, partes, None, None,
                            sd.GetSecurityDescriptorDacl(), None)


TENTATIVAS_DE_TROCA = 10       # o outro processo pode estar lendo o arquivo agora
ESPERA_ENTRE_TROCAS = 0.05     # s


def _escrever(destino: pathlib.Path, dados: dict) -> None:
    """Grava o config INTEIRO de uma vez: num arquivo ao lado, e troca no fim.

    Escrever por cima deixava, se o PC caisse no meio, um JSON pela metade -- e
    com ele a chave e o layout. A permissao do arquivo antigo passa para o novo
    ANTES de o conteudo (a chave) entrar nele.
    """
    texto = json.dumps(dados, indent=2, ensure_ascii=False)
    destino.parent.mkdir(parents=True, exist_ok=True)
    novo = destino.with_name(
        f"{destino.name}.{os.getpid()}-{threading.get_ident()}.tmp")
    try:
        with open(novo, "x", encoding="utf-8"):
            pass
        if destino.exists():
            _copiar_permissao(destino, novo)
        with open(novo, "w", encoding="utf-8") as f:
            f.write(texto)
            f.flush()
            os.fsync(f.fileno())
        for n in range(TENTATIVAS_DE_TROCA):
            try:
                os.replace(novo, destino)
                return
            except PermissionError:
                if n == TENTATIVAS_DE_TROCA - 1:
                    raise
                time.sleep(ESPERA_ENTRE_TROCAS)
    except Exception:
        # Pasta que nao aceita arquivo novo, permissao que nao da' para copiar:
        # grava por cima, como sempre foi. Nao gravar seria pior.
        log.debug("troca do config.json falhou; gravando por cima", exc_info=True)
        destino.write_text(texto, encoding="utf-8")
    finally:
        try:
            novo.unlink(missing_ok=True)
        except OSError:
            pass


def _ler(caminho: pathlib.Path, tentativas: int = 1) -> dict | None:
    """O config gravado; {} se nao ha' arquivo; None se ha' e nao deu para ler."""
    for n in range(tentativas):
        try:
            lido = json.loads(caminho.read_text(encoding="utf-8"))
            return lido if isinstance(lido, dict) else None
        except FileNotFoundError:
            return {}
        except (OSError, ValueError):  # ValueError: JSON ou UTF-8 invalido
            if n < tentativas - 1:
                time.sleep(0.1)
    return None


def carregar() -> dict:
    caminho = caminho_config()
    cfg = padrao()
    # Config corrompido (None): segue com o padrao, o usuario reconfigura.
    cfg.update(_ler(caminho) or {})
    cfg.setdefault("capturar", True)
    return cfg


def _com_macs_do_arquivo(gravavel: dict, caminho: pathlib.Path) -> dict:
    """Mantem os MACs do Wake-on-LAN que o servidor aprendeu.

    Quem aprende e' o agente; a janela salva o config INTEIRO a partir do que
    leu ao abrir, e sem isto apagaria os MACs -- e sem MAC nao ha' como acordar um
    PC que ja' desligou.
    """
    try:
        no_arquivo = json.loads(caminho.read_text(encoding="utf-8")).get("macs")
    except (OSError, ValueError, AttributeError):
        return gravavel
    if isinstance(no_arquivo, dict) and no_arquivo:
        gravavel["macs"] = {**(gravavel.get("macs") or {}), **no_arquivo}
    return gravavel


def salvar(cfg: dict) -> pathlib.Path:
    caminho = caminho_config()
    gravavel = _com_macs_do_arquivo(
        {k: v for k, v in cfg.items() if k != "capturar"}, caminho)
    _escrever(caminho, gravavel)
    _apos_gravar(caminho)
    return caminho


def gravar_chave(chave: str, valor) -> bool:
    """Muda UMA chave do config.json em uso, sem tocar no resto.

    Para o que a tela grava na hora (o que ouvir, o volume): salvar o config
    inteiro levaria junto edicoes ainda pela metade. O agente do inicio
    automatico, noutro processo, le' estas chaves do mesmo arquivo.

    Arquivo que existe e nao da' para ler NAO e' tocado (devolve False): gravar so'
    esta chave apagaria a chave compartilhada e o layout.
    """
    caminho = caminho_config()
    atual = _ler(caminho, tentativas=4)
    if atual is None:
        log.warning("nao gravei '%s': o config.json existe mas nao consegui le'-lo, "
                    "e gravar por cima apagaria o resto (%s)", chave, caminho)
        return False
    atual[chave] = valor
    _escrever(caminho, atual)
    _apos_gravar(caminho)
    return True


# Pedidos que a janela faz ao agente (outro processo) pelo config.json: so' estes,
# e so' se frescos. Um pedido velho que sobrou no arquivo nunca pode rodar.
ACOES_DA_JANELA = ("desligar_todos", "hibernar_todos", "acordar_todos",
                   "cancelar_desligamento", "bloquear_todos")
VALIDADE_DO_COMANDO = 30.0  # s


def id_do_comando(cfg: dict) -> str | None:
    c = cfg.get("comando")
    return str(c.get("id")) if isinstance(c, dict) and c.get("id") else None


def comando_pendente(cfg: dict, visto: str | None,
                     agora: float | None = None) -> tuple[str, str | None]:
    """(acao, id) do pedido da janela ainda nao atendido; ("", None) se nao ha'."""
    c = cfg.get("comando")
    if not isinstance(c, dict):
        return "", None
    id_ = id_do_comando(cfg)
    acao = str(c.get("acao") or "")
    try:
        idade = (time.time() if agora is None else agora) - float(c.get("quando"))
    except (TypeError, ValueError):
        return "", None
    if id_ is None or id_ == visto or acao not in ACOES_DA_JANELA \
            or not (-5.0 <= idade <= VALIDADE_DO_COMANDO):
        return "", None
    return acao, id_


def pedir_acao(acao: str) -> None:
    """A janela pede `acao` ao agente: grava no config.json, e ele le' em ate' 2 s."""
    if acao not in ACOES_DA_JANELA:
        raise ValueError(f"acao desconhecida: {acao!r}")
    gravar_chave("comando", {"acao": acao, "quando": time.time(),
                             "id": uuid.uuid4().hex})


def gravar_ao_lado_do_executavel(cfg: dict) -> pathlib.Path:
    """Grava o config.json na pasta do executavel e passa a usar so' ele.

    E' o que faz o inicio automatico enxergar a configuracao: ele roda como
    SYSTEM, e o %APPDATA% de SYSTEM nao e' o do usuario -- de la' o motor
    subiria sem layout e sem chave. Como `caminho_config` prefere o arquivo ao
    lado do executavel, a janela e o supervisor leem o mesmo arquivo.

    O arquivo contem a CHAVE COMPARTILHADA: depois de gravado, a permissao dele
    e' fechada para SYSTEM e Administradores (proteger_arquivo); sem isso ele
    herdaria a da pasta, legivel por qualquer usuario.
    """
    destino = pasta_do_executavel() / "config.json"
    gravavel = _com_macs_do_arquivo(
        {k: v for k, v in cfg.items() if k != "capturar"}, destino)
    _escrever(destino, gravavel)
    _apos_gravar(destino)
    return destino


def corrigir_identidade(cfg: dict) -> str:
    """Conserta `este_pc` quando o config.json veio de OUTRA maquina.

    Desde que o inicio automatico passou a gravar o config AO LADO DO EXE (o
    servico roda como SYSTEM e nao le' o %APPDATA% do usuario), copiar a pasta
    para o outro PC leva a IDENTIDADE junto. O outro PC passa a se achar o
    servidor, e ficam dois servidores na rede: cada um recusando o handshake do
    outro, nenhum conectando, e nada no programa apontando a causa.

    Aconteceu em 08/09/2026. Chave igual, porta igual, layout igual -- o que
    entregou foi o farol, com os DOIS PCs anunciando o mesmo nome.

    Quem decide e' o IP: e' o unico dado do layout que fala desta maquina e nao
    do arquivo copiado. Devolve o aviso a registrar, ou "" se nao houve o que
    corrigir.
    """
    eu = cfg.get("este_pc", "")
    pcs = cfg.get("pcs") or []
    if not pcs:
        return ""
    try:
        import redes
        meus = {p.ip for p in redes.listar()}
    except Exception:
        return ""
    combinam = [p for p in pcs if p.get("ip") in meus]
    if not combinam:
        # Nenhum IP do layout e' desta maquina. Pode ser so' IP desatualizado --
        # arriscado demais para trocar a identidade por conta propria.
        return ""
    if any(p.get("nome") == eu for p in combinam):
        return ""
    novo = combinam[0]["nome"]
    cfg["este_pc"] = novo
    return (f"o config diz que este PC e' '{eu}', mas o IP desta maquina e' o "
            f"de '{novo}' no layout. O config.json provavelmente veio junto na "
            f"copia do executavel do outro PC. Assumindo '{novo}' -- confira e "
            f"salve na janela para gravar a correcao")


# -- inicio automatico com o Windows ----------------------------------------


def _comando_de_inicio() -> str:
    """Como o Windows chamaria o programa pelo registro.

    O `--sem-janela` nao e' detalhe: sem ele o logon abriria a JANELA DE
    CONFIGURACAO e ficaria por isso mesmo -- ninguem conectaria nada.

    Vale so' como plano B. O caminho bom e' a tarefa agendada de boot (ver
    servico.py): este executavel pede elevacao, e o Windows descarta em
    silencio entrada de Run que pede elevacao, porque nao ha' como mostrar UAC
    no logon.
    """
    if getattr(sys, "frozen", False):
        return f'"{sys.executable}" --sem-janela'
    return (f'"{sys.executable}" "{pasta_do_executavel() / "app.py"}" '
            f'--sem-janela')


def inicio_automatico() -> bool:
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, CHAVE_REGISTRO) as chave:
            winreg.QueryValueEx(chave, APP)
        return True
    except OSError:
        return False


def migrar_inicio_automatico() -> bool:
    """Passa o inicio automatico do nome antigo para o novo (v1.3).

    Sem isto o Windows continuaria abrindo o EXECUTAVEL ANTIGO a cada login: a
    entrada velha aponta para o 2pc_1Kit.exe, que sobrevive ao lado do novo na
    mesma pasta. Dois programas destes no ar disputam os hooks de mouse e
    teclado e nenhum funciona direito -- e a causa seria dificil de achar,
    porque nada no programa novo denuncia o velho.

    Devolve True se havia entrada antiga (para o chamador registrar no log).
    """
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, CHAVE_REGISTRO, 0,
                            winreg.KEY_SET_VALUE | winreg.KEY_QUERY_VALUE) as chave:
            try:
                winreg.QueryValueEx(chave, APP_ANTIGO)
            except FileNotFoundError:
                return False
            winreg.DeleteValue(chave, APP_ANTIGO)
            winreg.SetValueEx(chave, APP, 0, winreg.REG_SZ, _comando_de_inicio())
            return True
    except OSError:
        return False


def definir_inicio_automatico(ligado: bool) -> None:
    import winreg
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, CHAVE_REGISTRO, 0,
                        winreg.KEY_SET_VALUE) as chave:
        if ligado:
            winreg.SetValueEx(chave, APP, 0, winreg.REG_SZ, _comando_de_inicio())
        else:
            try:
                winreg.DeleteValue(chave, APP)
            except FileNotFoundError:
                pass
