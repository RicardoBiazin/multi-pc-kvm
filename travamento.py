"""Pilha de todas as threads quando o agente trava ou morre de vez.

O agente do ESQ ja' parou de responder seis vezes (28/11 a 01/12/2026): o servidor o
derruba por "parou de responder", o proprio agente so' nota 15-25 s depois e, uma
vez, o processo morreu com violacao de acesso (codigo -1073741819). O log comum nao
diz ONDE ele estava preso, porque a thread que escreve o log tambem estava.

Aqui entra o `faulthandler`, que roda numa thread de C e funciona mesmo com o GIL
preso ou todas as threads de Python paradas:

* `enable`: um crash nativo grava as pilhas antes de o processo morrer;
* batida de vida: uma thread de Python renova um prazo a cada poucos segundos; se o
  processo todo parar por mais de `LIMITE`, o prazo vence e as pilhas saem sozinhas;
* `registrar_pilhas`: o vigia do cliente chama quando a conexao fica muda.

Tudo vai para `<log do agente>-travou.log`, ao lado do log normal.
"""

from __future__ import annotations

import datetime
import faulthandler
import logging
import threading

import configuracao as conf

log = logging.getLogger("travamento")

LIMITE = 12.0  # s sem a batida de vida: o processo todo esta' parado
BATIDA = 3.0  # s entre uma renovacao e outra
TAMANHO_MAXIMO = 1_000_000  # B: acima disso o arquivo recomeca

_arquivo = None
_batendo = threading.Event()


def _caminho():
    base = conf.caminho_log()
    return base.with_name(base.stem + "-travou.log")


def ativar(caminho=None, limite: float = LIMITE, batida: float = BATIDA) -> bool:
    """Liga a vigia. Falhar aqui nunca pode derrubar o agente."""
    global _arquivo
    if _arquivo is not None:
        return True
    try:
        destino = caminho or _caminho()
        modo = "wb" if destino.exists() and destino.stat().st_size > TAMANHO_MAXIMO else "ab"
        _arquivo = open(destino, modo, buffering=0)
        _escrever(f"=== agente no ar {datetime.datetime.now():%Y-%m-%d %H:%M:%S} "
                  f"(pilhas se parar por mais de {limite:.0f} s) ===\n")
        faulthandler.enable(file=_arquivo, all_threads=True)
        _batendo.set()
        threading.Thread(target=_bater, args=(limite, batida), name="batida-de-vida",
                         daemon=True).start()
        return True
    except Exception:
        log.warning("nao consegui ligar a vigia de travamento", exc_info=True)
        return False


def _escrever(texto: str) -> None:
    try:
        _arquivo.write(texto.encode("utf-8"))
    except Exception:
        pass


def _bater(limite: float, batida: float) -> None:
    while _batendo.is_set():
        try:
            # Chamar de novo SUBSTITUI o prazo anterior: so' vence se ninguem renovar.
            faulthandler.dump_traceback_later(limite, repeat=False, file=_arquivo)
        except Exception:
            return
        threading.Event().wait(batida)


def parar() -> None:
    """So' para teste: solta a batida e o arquivo."""
    global _arquivo
    _batendo.clear()
    try:
        faulthandler.cancel_dump_traceback_later()
        faulthandler.disable()
    except Exception:
        pass
    if _arquivo is not None:
        try:
            _arquivo.close()
        except Exception:
            pass
    _arquivo = None


def registrar_pilhas(motivo: str) -> None:
    """Grava agora a pilha de todas as threads (a conexao ficou muda, por exemplo)."""
    if _arquivo is None:
        return
    try:
        _escrever(f"\n--- {datetime.datetime.now():%Y-%m-%d %H:%M:%S} {motivo} ---\n")
        faulthandler.dump_traceback(file=_arquivo, all_threads=True)
    except Exception:
        pass
