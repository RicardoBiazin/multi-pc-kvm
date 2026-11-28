"""Desligar, hibernar e cancelar: as acoes de energia que o KVM pede ao Windows.

Sempre pelo `shutdown.exe`, que o Windows entende de qualquer processo (inclusive
o agente SYSTEM). Desligar leva um prazo -- o aviso na tela de cada PC --, e da'
tempo de cancelar com `shutdown /a`; hibernar e' imediato, e nao perde nada (o
Windows volta ao ponto onde estava).

Hibernar exige a hibernacao LIGADA (`powercfg /hibernate on`, como
Administrador). Sem ela o shutdown responde com erro e nada acontece; o erro vai
para o log, e o texto devolvido aqui diz o que fazer.
"""

from __future__ import annotations

import logging
import subprocess

log = logging.getLogger("energia")

PRAZO_DE_DESLIGAR = 20  # s entre o aviso e o desligamento
SEM_JANELA = 0x08000000  # CREATE_NO_WINDOW


def _rodar(*comando: str) -> tuple[int, str]:
    r = subprocess.run(list(comando), capture_output=True, creationflags=SEM_JANELA)
    return r.returncode, (r.stdout + r.stderr).decode("oem", "replace").strip()


def desligar(prazo: int = PRAZO_DE_DESLIGAR, rodar=_rodar) -> tuple[bool, str]:
    codigo, saida = rodar(
        "shutdown.exe", "/s", "/t", str(int(prazo)), "/c",
        f"Multi PC - KVM: desligando todos os PCs em {int(prazo)} s. "
        f"Para cancelar: shutdown /a")
    return codigo == 0, saida


def hibernar(rodar=_rodar) -> tuple[bool, str]:
    codigo, saida = rodar("shutdown.exe", "/h")
    if codigo != 0:
        saida = (saida + " | A hibernacao pode estar desligada neste PC: rode "
                 "'powercfg /hibernate on' como Administrador.").strip(" |")
    return codigo == 0, saida


def cancelar(rodar=_rodar) -> tuple[bool, str]:
    codigo, saida = rodar("shutdown.exe", "/a")
    return codigo == 0, saida
