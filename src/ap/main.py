# main.py - ESP32 padrao (MicroPython)
# Access Point Wi-Fi + pagina web (roda de cores e intensidade) + transmissor Art-Net.
#
# Arquivos que precisam estar na flash desta placa, na raiz:
#     main.py   index.html   site.js
#
# Rotas HTTP:
#     /                  -> index.html
#     /site.js           -> site.js
#     /set?r=&g=&b=&d=&f=&demo=
#                        -> atualiza o estado (cor base em brilho maximo, intensidade,
#                           ventoinha 0/1, modo demo 0/1), 204
#     /state             -> estado atual em JSON
#     /favicon.ico       -> 204
#
# Art-Net: ArtDmx para o broadcast da rede do AP (192.168.4.255:6454), a ~10 Hz
# (~40 Hz durante o demo), com 6 slots a partir do endereco DMX:
#     R, G, B, Intensidade, Ventoinha (0/255), Sem fade (0/255)
# O ESP32-C3 (c3/main.py) faz a mistura da intensidade, o gamma e o fade.

import asyncio
import json
import machine
import network
import os
import socket
import struct
import time
from machine import WDT

# ======================= CONFIGURACAO =======================
AP_SSID = "Bralight_AP"
AP_PASS = "bralight123"          # minimo 8 caracteres
AP_CHANNEL = 6
AP_MAX_CLIENTS = 4

HTTP_PORT = 80

ARTNET_PORT = 6454
UNIVERSO = 0
ENDERECO_DMX = 1                 # 1-based; tem que ser o mesmo do c3/main.py
ENVIOS_POR_SEGUNDO = 10
ENVIOS_POR_SEGUNDO_DEMO = 40     # mais quadros durante o demo para fades lisos

ARQUIVO_ESTADO = "rgb_state.json"
SALVAR_APOS_MS = 2000            # so grava na flash depois de 2 s sem mudancas

TIMEOUT_HTTP_S = 5
USAR_WDT = True                  # em desenvolvimento, ponha False (o WDT nao pode ser parado)
WDT_MS = 8000
WDT_SEM_ENVIO_MS = 3000          # se o Art-Net parar por mais que isso, deixa o WDT resetar

PASSO_DEMO_MS = 25

# ======================= ESTADO =======================
CHAVES_BYTE = ("r", "g", "b", "d")     # 0..255
CHAVES_BOOL = ("f", "demo")             # 0/1
PERSISTIR = ("r", "g", "b", "d", "f")   # o demo sempre volta desligado apos o boot
estado = {"r": 255, "g": 0, "b": 0, "d": 255, "f": 0, "demo": 0}
# Quadro gerado pelo demo (s = 1: o C3 pula o fade, para flashes secos)
saida = {"r": 0, "g": 0, "b": 0, "d": 0, "s": 0}
meta = {"t_alteracao": 0, "t_envio": 0, "demo_task": None}


def _byte(valor):
    return max(0, min(255, int(valor)))


def _bool(valor):
    return 1 if int(valor) else 0


def _persistente():
    return {k: estado[k] for k in PERSISTIR}


def carregar_estado():
    try:
        with open(ARQUIVO_ESTADO) as f:
            salvo = json.load(f)
        for k in PERSISTIR:
            if k in salvo:
                estado[k] = _bool(salvo[k]) if k in CHAVES_BOOL else _byte(salvo[k])
    except (OSError, ValueError, TypeError):
        pass


async def tarefa_salvar_estado():
    ultimo_salvo = _persistente()
    while True:
        await asyncio.sleep_ms(500)
        parado = time.ticks_diff(time.ticks_ms(), meta["t_alteracao"]) > SALVAR_APOS_MS
        atual = _persistente()
        if parado and atual != ultimo_salvo:
            try:
                with open(ARQUIVO_ESTADO, "w") as f:
                    json.dump(atual, f)
                ultimo_salvo = atual
            except OSError as e:
                print("Falha ao salvar estado:", e)


# ======================= ACCESS POINT =======================
def iniciar_ap():
    ap = network.WLAN(network.AP_IF)
    ap.active(True)
    ap.config(
        essid=AP_SSID,
        password=AP_PASS,
        authmode=network.AUTH_WPA_WPA2_PSK,
        channel=AP_CHANNEL,
        max_clients=AP_MAX_CLIENTS,
    )
    while not ap.active():
        time.sleep_ms(100)
    ip, mascara = ap.ifconfig()[0], ap.ifconfig()[1]
    print("--- Bralight AP ---")
    print("SSID:", AP_SSID, "| canal:", AP_CHANNEL, "| IP:", ip)
    return ip, mascara


def calcular_broadcast(ip, mascara):
    i = [int(x) for x in ip.split(".")]
    m = [int(x) for x in mascara.split(".")]
    return ".".join(str(i[k] | (255 - m[k])) for k in range(4))


# ======================= ART-NET =======================
def artdmx(seq, universo, slots):
    if len(slots) % 2:
        slots += b"\x00"
    return (
        b"Art-Net\x00\x00\x50\x00\x0e"
        + bytes([seq & 255, 0, universo & 255, (universo >> 8) & 127])
        + struct.pack(">H", len(slots))
        + slots
    )


async def tarefa_artnet(destino_ip):
    udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        udp.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    except Exception:
        pass    # nem todo build do MicroPython expoe SO_BROADCAST; o envio costuma funcionar assim mesmo
    seq = 0
    erro_anterior = None
    while True:
        seq = (seq % 255) + 1
        demo = estado["demo"]
        fonte = saida if demo else estado
        slots = bytes(ENDERECO_DMX - 1) + bytes((
            fonte["r"], fonte["g"], fonte["b"], fonte["d"],
            255 if estado["f"] else 0,
            255 if (demo and saida["s"]) else 0,
        ))
        try:
            udp.sendto(artdmx(seq, UNIVERSO, slots), (destino_ip, ARTNET_PORT))
            erro_anterior = None
        except OSError as e:
            if str(e) != erro_anterior:       # nao inunda o console
                print("Falha ao enviar Art-Net:", e)
                erro_anterior = str(e)
        meta["t_envio"] = time.ticks_ms()     # batimento para o WDT
        await asyncio.sleep_ms(1000 // (ENVIOS_POR_SEGUNDO_DEMO if demo else ENVIOS_POR_SEGUNDO))


# ======================= DEMO =======================
VERMELHO = (255, 0, 0)
VERDE = (0, 255, 0)
AZUL = (0, 0, 255)
BRANCO = (255, 255, 255)
AMARELO = (255, 255, 0)     # R + G
CIANO = (0, 255, 255)       # G + B
MAGENTA = (255, 0, 255)     # R + B

PALETA_DEMO = (
    VERMELHO, (255, 80, 0), (255, 160, 0), AMARELO, (150, 255, 0), VERDE,
    (0, 255, 120), CIANO, (0, 150, 255), AZUL, (120, 0, 255), MAGENTA,
    (255, 0, 120), (255, 100, 150), (255, 180, 100), BRANCO,
)


def quadro(cor, d, s=0):
    saida["r"], saida["g"], saida["b"] = cor
    saida["d"] = _byte(d)
    saida["s"] = s


async def rampa(ms, passo):
    """Chama passo(p) com p de 0 a 1 ao longo de ms milissegundos."""
    t0 = time.ticks_ms()
    while True:
        p = time.ticks_diff(time.ticks_ms(), t0) / ms
        if p >= 1:
            passo(1)
            return
        passo(p)
        await asyncio.sleep_ms(PASSO_DEMO_MS)


async def fade(cor, ms_sobe=1200, ms_desce=1200, pausa=200):
    # Rampa linear na intensidade; o gamma do C3 a deixa visualmente uniforme
    await rampa(ms_sobe, lambda p: quadro(cor, 255 * p))
    await rampa(ms_desce, lambda p: quadro(cor, 255 * (1 - p)))
    await asyncio.sleep_ms(pausa)


async def flash(cor, vezes=2, on=250, off=250):
    for _ in range(vezes):
        quadro(cor, 255, 1)
        await asyncio.sleep_ms(on)
        quadro(cor, 0, 1)
        await asyncio.sleep_ms(off)


def _misturar(a, b, p):
    return tuple(int(a[i] + (b[i] - a[i]) * p) for i in range(3))


async def transicao(a, b, ms=1500):
    await rampa(ms, lambda p: quadro(_misturar(a, b, p), 255))


async def tarefa_demo():
    try:
        while True:
            for cor in (VERMELHO, VERDE, AZUL, BRANCO):
                await fade(cor)
            for cor in (VERMELHO, VERDE, AZUL, BRANCO):
                await flash(cor)
            for cor in (AMARELO, CIANO, MAGENTA):
                await fade(cor)
            for cor in (AMARELO, CIANO, MAGENTA):
                await flash(cor)
            await asyncio.sleep_ms(300)

            primeira = PALETA_DEMO[0]
            await rampa(1000, lambda p: quadro(primeira, 255 * p))
            anterior = primeira
            for cor in PALETA_DEMO[1:] + (primeira,):
                await transicao(anterior, cor)
                anterior = cor
            await rampa(1000, lambda p: quadro(primeira, 255 * (1 - p)))
            await asyncio.sleep_ms(500)
    except asyncio.CancelledError:
        pass
    except Exception as e:
        print("Erro no demo:", repr(e))
        estado["demo"] = 0
        meta["demo_task"] = None
    finally:
        saida["s"] = 0


def sincronizar_demo():
    """Liga/desliga a tarefa do demo conforme estado["demo"]."""
    tarefa = meta["demo_task"]
    if estado["demo"] and tarefa is None:
        quadro((0, 0, 0), 0)
        meta["demo_task"] = asyncio.create_task(tarefa_demo())
    elif not estado["demo"] and tarefa is not None:
        meta["demo_task"] = None
        tarefa.cancel()


# ======================= SERVIDOR HTTP =======================
STATUS = {200: "OK", 204: "No Content", 400: "Bad Request", 404: "Not Found"}


def cabecalho(codigo, tipo=None, tamanho=0):
    h = "HTTP/1.1 %d %s\r\n" % (codigo, STATUS[codigo])
    if tipo:
        h += "Content-Type: %s\r\n" % tipo
    h += "Content-Length: %d\r\nCache-Control: no-cache\r\nConnection: close\r\n\r\n" % tamanho
    return h.encode()


async def responder(writer, codigo, tipo=None, corpo=b""):
    writer.write(cabecalho(codigo, tipo, len(corpo)))
    if corpo:
        writer.write(corpo)
    await writer.drain()


async def enviar_arquivo(writer, caminho, tipo):
    try:
        tamanho = os.stat(caminho)[6]
        f = open(caminho, "rb")
    except OSError:
        await responder(writer, 404, "text/plain", b"arquivo nao encontrado")
        return
    try:
        writer.write(cabecalho(200, tipo, tamanho))
        await writer.drain()
        while True:
            bloco = f.read(1024)
            if not bloco:
                break
            writer.write(bloco)
            await writer.drain()
    finally:
        f.close()


def parse_query(alvo):
    params = {}
    if "?" in alvo:
        for parte in alvo.split("?", 1)[1].split("&"):
            if "=" in parte:
                k, v = parte.split("=", 1)
                params[k] = v
    return params


async def tratar_cliente(reader, writer):
    try:
        linha = await asyncio.wait_for(reader.readline(), TIMEOUT_HTTP_S)
        partes = linha.split()
        if len(partes) < 2:
            return                      # conexao vazia (preconnect do navegador)
        while True:                     # descarta os cabecalhos
            h = await asyncio.wait_for(reader.readline(), TIMEOUT_HTTP_S)
            if not h or h == b"\r\n" or h == b"\n":
                break

        alvo = partes[1].decode()
        caminho = alvo.split("?", 1)[0]

        if caminho == "/" or caminho == "/index.html":
            await enviar_arquivo(writer, "index.html", "text/html; charset=utf-8")
        elif caminho == "/site.js":
            await enviar_arquivo(writer, "site.js", "application/javascript; charset=utf-8")
        elif caminho == "/set":
            params = parse_query(alvo)
            novo = dict(estado)
            try:
                for k in CHAVES_BYTE:
                    if k in params:
                        novo[k] = _byte(params[k])
                for k in CHAVES_BOOL:
                    if k in params:
                        novo[k] = _bool(params[k])
            except ValueError:
                await responder(writer, 400, "text/plain", b"parametros invalidos")
                return
            if novo != estado:
                estado.update(novo)
                meta["t_alteracao"] = time.ticks_ms()
                sincronizar_demo()
            await responder(writer, 204)
        elif caminho == "/state":
            await responder(writer, 200, "application/json", json.dumps(estado).encode())
        elif caminho == "/favicon.ico":
            await responder(writer, 204)
        else:
            await responder(writer, 404, "text/plain", b"nao encontrado")
    except Exception as e:              # inclui timeout e cliente que desconectou
        if not isinstance(e, OSError):
            print("Erro HTTP:", repr(e))
    finally:
        try:
            writer.close()
            await writer.wait_closed()
        except Exception:
            pass


# ======================= PRINCIPAL =======================
async def tarefa_wdt(wdt):
    # So alimenta o WDT enquanto o Art-Net estiver saindo: se a tarefa de envio
    # morrer, a placa reinicia em vez de ficar com a pagina viva e a luz parada.
    while True:
        if time.ticks_diff(time.ticks_ms(), meta["t_envio"]) < WDT_SEM_ENVIO_MS:
            wdt.feed()
        await asyncio.sleep_ms(1000)


async def principal():
    carregar_estado()
    ip, mascara = iniciar_ap()
    broadcast = calcular_broadcast(ip, mascara)

    await asyncio.start_server(tratar_cliente, "0.0.0.0", HTTP_PORT)
    print("Pagina: http://%s/  | Art-Net ->" % ip, broadcast, ARTNET_PORT)

    meta["t_envio"] = time.ticks_ms()
    asyncio.create_task(tarefa_artnet(broadcast))
    asyncio.create_task(tarefa_salvar_estado())
    if USAR_WDT:
        asyncio.create_task(tarefa_wdt(WDT(timeout=WDT_MS)))

    while True:
        await asyncio.sleep(3600)


if __name__ == "__main__":
    try:
        asyncio.run(principal())
    except Exception as e:
        print("Erro fatal:", e)
        time.sleep(2)
        machine.reset()