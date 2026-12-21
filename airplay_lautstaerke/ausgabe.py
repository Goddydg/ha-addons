#!/opt/venv/bin/python3
"""
Nur „Küche Ton“ als Tonausgabe am Küchen-Apple-TV.

Wählt man am Apple TV „Küche Ton“, während noch der Fernseher als Lautsprecher eingestellt ist,
spielt tvOS auf beiden (Fernseher + Küche Ton). Dieser Dienst bleibt dauerhaft mit dem Apple TV
verbunden (Kopplung aus Home Assistant) und bekommt jede Änderung der Tonausgabe sofort gemeldet.
Ist „Küche Ton“ zusammen mit weiteren Lautsprechern gewählt, stellt er auf „Küche Ton“ allein.
Zusätzlich prüft er bei jeder neuen Verbindung zu Shairport Sync (MQTT <topic>/active_start bzw.
play_start) den Stand noch einmal; reißt die Verbindung ab, wird sie selbst wieder aufgebaut.
"""
import asyncio, os, time

import pyatv
from pyatv.const import Protocol
from pyatv.interface import AudioListener, DeviceListener

import youtube as yt   # Kopplungsdaten, Adresse, MQTT-Zugang (startet selbst nichts)

NAME = os.environ.get("AUSGABE_NAME", "Küche Ton")
TOPIC = yt.TOPIC


def log(*a):
    print("[Ausgabe]", *a, flush=True)


def namen(geraete):
    return ", ".join(g.name or g.identifier for g in geraete) or "–"


class Waechter(AudioListener, DeviceListener):
    def __init__(self, loop):
        self.loop = loop
        self.atv = None
        self.getrennt = asyncio.Event()
        self.lock = asyncio.Lock()
        self.zuletzt = 0.0

    # ---------- Verbindung ----------
    async def verbinden(self):
        info = yt.finde_ziel("kueche")
        host = yt.ATV_IP or info["address"]
        confs = await pyatv.scan(self.loop, hosts=[host], timeout=5) if host else []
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
        atv = await pyatv.connect(conf, self.loop)
        self.getrennt.clear()
        atv.listener = self
        atv.audio.listener = self
        self.atv = atv
        log(f"dauerhaft verbunden mit {conf.name} ({conf.address})")

    def trennen(self):
        if self.atv is not None:
            try:
                self.atv.close()
            except Exception:
                pass
        self.atv = None
        self.getrennt.set()

    async def dauerlauf(self):
        warte = 5
        while True:
            try:
                await self.verbinden()
                warte = 5
                await self.pruefen()
                await self.getrennt.wait()
                log("Verbindung zum Apple TV getrennt – verbinde neu")
            except Exception as e:
                log("Verbindung fehlgeschlagen:", repr(e)[:160], f"– neuer Versuch in {warte} s")
            self.trennen()
            await asyncio.sleep(warte)
            warte = min(warte * 2, 60)

    # ---------- Meldungen von pyatv ----------
    def connection_lost(self, exception):
        self.getrennt.set()

    def connection_closed(self):
        self.getrennt.set()

    def volume_update(self, old_level, new_level):
        pass

    def volume_device_update(self, output_device, old_level, new_level):
        pass

    def outputdevices_update(self, old_devices, new_devices):
        self.loop.create_task(self.pruefen(list(new_devices)))

    # ---------- eigentliche Arbeit ----------
    async def pruefen(self, geraete=None):
        async with self.lock:
            atv = self.atv
            if atv is None:
                return
            if geraete is None:
                geraete = list(atv.audio.output_devices or [])
            ziel = next((g for g in geraete if yt._norm(g.name) == yt._norm(NAME)), None)
            if ziel is None or len(geraete) <= 1:
                return
            if time.monotonic() - self.zuletzt < 2:
                return          # eben erst umgestellt, Rückmeldung des Apple TV abwarten
            self.zuletzt = time.monotonic()
            log(f"Tonausgabe war: {namen(geraete)} → stelle auf nur „{ziel.name}“")
            try:
                await atv.audio.set_output_devices(ziel.identifier)
                log(f"Tonausgabe jetzt: {namen(atv.audio.output_devices or [])}")
            except Exception as e:
                log("Umstellen fehlgeschlagen:", repr(e)[:160])

    async def mqtt_ersatz(self):
        """Bei neuer AirPlay-Verbindung den Stand zusätzlich prüfen (falls eine Meldung des Apple TV fehlt)."""
        while True:
            proc = await asyncio.create_subprocess_exec(
                "mosquitto_sub", *yt.mqtt_args(), "-v",
                "-t", f"{TOPIC}/active_start", "-t", f"{TOPIC}/play_start",
                stdout=asyncio.subprocess.PIPE)
            while True:
                line = await proc.stdout.readline()
                if not line:
                    break
                await asyncio.sleep(1.0)
                if self.atv is not None:
                    await self.pruefen()      # Dauerverbindung steht: Stand nochmal ansehen
            await proc.wait()
            await asyncio.sleep(5)


async def main():
    loop = asyncio.get_running_loop()
    log(f"bereit – sorgt dafür, dass am Apple TV Küche nur „{NAME}“ spielt")
    w = Waechter(loop)
    await asyncio.gather(w.dauerlauf(), w.mqtt_ersatz())


if __name__ == "__main__":
    asyncio.run(main())
