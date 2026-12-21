#!/opt/venv/bin/python3
"""
Nur „Küche Ton“ als Tonausgabe am Küchen-Apple-TV.

Wählt man am Apple TV „Küche Ton“, während noch der Fernseher als Lautsprecher eingestellt ist,
spielt tvOS auf beiden (Fernseher + Küche Ton). Sobald Shairport Sync eine neue Verbindung
meldet (MQTT <topic>/active_start bzw. play_start), verbindet sich dieser Dienst mit dem
Apple TV (Kopplung aus Home Assistant) und stellt die Tonausgabe auf „Küche Ton“ allein.
"""
import asyncio, os, sys, time

import pyatv
from pyatv.const import Protocol

import youtube as yt   # Kopplungsdaten, Adresse, MQTT-Zugang (startet selbst nichts)

NAME = os.environ.get("AUSGABE_NAME", "Küche Ton")
TOPIC = yt.TOPIC
SPERRE_S = 8.0          # mehrere Meldungen derselben Verbindung nur einmal prüfen


def log(*a):
    print("[Ausgabe]", *a, flush=True)


async def verbinden(loop):
    info = yt.finde_ziel("kueche")
    host = yt.ATV_IP or info["address"]
    confs = await pyatv.scan(loop, hosts=[host], timeout=5) if host else []
    if not confs:
        raise RuntimeError(f"Apple TV Küche ({host}) nicht gefunden")
    conf = confs[0]
    for proto, cred in info["credentials"].items():
        try:
            svc = conf.get_service(Protocol(proto))
            if svc is not None:
                svc.credentials = cred
        except ValueError:
            pass
    return await pyatv.connect(conf, loop)


async def nur_kueche_ton(loop):
    atv = await verbinden(loop)
    try:
        ziel = None
        geraete = []
        ende = time.monotonic() + 10
        while time.monotonic() < ende:
            geraete = list(atv.audio.output_devices or [])
            ziel = next((g for g in geraete if yt._norm(g.name) == yt._norm(NAME)), None)
            if ziel is not None:
                break
            await asyncio.sleep(0.5)
        namen = ", ".join(g.name or g.identifier for g in geraete) or "–"
        if ziel is None:
            log(f"„{NAME}“ ist (noch) nicht als Tonausgabe gewählt (aktuell: {namen})")
            return
        if len(geraete) == 1:
            log(f"Tonausgabe passt: nur „{ziel.name}“")
            return
        log(f"Tonausgabe war: {namen} → stelle auf nur „{ziel.name}“")
        await atv.audio.set_output_devices(ziel.identifier)
        await asyncio.sleep(1)
        neu = ", ".join(g.name or g.identifier for g in (atv.audio.output_devices or [])) or "–"
        log(f"Tonausgabe jetzt: {neu}")
    finally:
        atv.close()


async def main():
    loop = asyncio.get_running_loop()
    log(f"bereit – sorgt dafür, dass am Apple TV Küche nur „{NAME}“ spielt")
    zuletzt = 0.0
    while True:
        proc = await asyncio.create_subprocess_exec(
            "mosquitto_sub", *yt.mqtt_args(), "-v",
            "-t", f"{TOPIC}/active_start", "-t", f"{TOPIC}/play_start",
            stdout=asyncio.subprocess.PIPE)
        while True:
            line = await proc.stdout.readline()
            if not line:
                break
            if time.monotonic() - zuletzt < SPERRE_S:
                continue
            zuletzt = time.monotonic()
            await asyncio.sleep(1.5)   # Apple TV die Verbindung fertig aufbauen lassen
            try:
                await asyncio.wait_for(nur_kueche_ton(loop), 30)
            except Exception as e:
                log("Fehler:", repr(e)[:200])
            zuletzt = time.monotonic()
        await proc.wait()
        await asyncio.sleep(5)


if __name__ == "__main__":
    asyncio.run(main())
