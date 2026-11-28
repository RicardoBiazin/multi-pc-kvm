"""Wake-on-LAN: acordar os outros PCs com o "pacote magico".

Quando o servidor acorda (alguem mexe no mouse dele) ou o programa sobe, os
clientes que estiverem desligados ou hibernados recebem o pacote e ligam. Para
isso o servidor precisa do MAC de cada um -- que ele aprende na CONEXAO (o
cliente informa as placas reais) e guarda no config, porque com o cliente
desligado ja' e' tarde para perguntar.

O pacote e' 6 bytes 0xFF seguidos de 16 repeticoes do MAC, em UDP de difusao
(portas 9 e 7). So' funciona se o PC de destino aceitar: BIOS/UEFI com Wake on
LAN ligado e a placa de rede com "Despertar por pacote magico" (Gerenciador de
Dispositivos > placa > Gerenciamento de energia). Ver README.
"""

from __future__ import annotations

import logging
import re
import socket
import time

import redes

log = logging.getLogger("wol")

PORTAS = (9, 7)
REPETICOES = 3          # o pacote e' UDP: repetir cobre uma perda
ESPERA_ENTRE_ENVIOS = 0.25  # s


def normalizar_mac(texto: str) -> str | None:
    """"aa:bb:cc:dd:ee:ff" / "AA-BB-..." / "aabb.ccdd.eeff" -> "AA-BB-CC-DD-EE-FF"."""
    limpo = re.sub(r"[^0-9A-Fa-f]", "", str(texto or ""))
    if len(limpo) != 12:
        return None
    pares = [limpo[i:i + 2].upper() for i in range(0, 12, 2)]
    if set(pares) <= {"00"} or set(pares) <= {"FF"}:
        return None  # MAC zerado ou de difusao: nao e' de placa nenhuma
    return "-".join(pares)


def pacote_magico(mac: str) -> bytes:
    normal = normalizar_mac(mac)
    if normal is None:
        raise ValueError(f"MAC invalido: {mac!r}")
    return b"\xff" * 6 + bytes.fromhex(normal.replace("-", "")) * 16


def destinos_de_difusao(placas=None) -> list[tuple[str, str]]:
    """[(IP da placa, endereco de difusao)] de cada rede real, mais o geral."""
    placas = redes.listar() if placas is None else placas
    return [(p.ip, p.broadcast) for p in placas]


def enviar(macs, placas=None, criar_socket=socket.socket, dormir=time.sleep) -> int:
    """Manda o pacote magico de cada MAC por TODAS as redes. Devolve quantos
    datagramas saíram (0 se nada foi enviado)."""
    pacotes = []
    for mac in macs:
        try:
            pacotes.append(pacote_magico(mac))
        except ValueError:
            log.debug("MAC ignorado: %r", mac)
    destinos = destinos_de_difusao(placas)
    if not pacotes or not destinos:
        return 0
    enviados = 0
    for rodada in range(REPETICOES):
        for ip_placa, difusao in destinos:
            try:
                s = criar_socket(socket.AF_INET, socket.SOCK_DGRAM)
            except OSError:
                continue
            try:
                s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
                s.bind((ip_placa, 0))  # sai por ESTA placa, nao pela rota padrao
                for pacote in pacotes:
                    for porta in PORTAS:
                        for alvo in {difusao, "255.255.255.255"}:
                            try:
                                s.sendto(pacote, (alvo, porta))
                                enviados += 1
                            except OSError:
                                pass
            except OSError as exc:
                log.debug("sem Wake-on-LAN por %s: %s", ip_placa, exc)
            finally:
                s.close()
        if rodada < REPETICOES - 1:
            dormir(ESPERA_ENTRE_ENVIOS)
    return enviados
