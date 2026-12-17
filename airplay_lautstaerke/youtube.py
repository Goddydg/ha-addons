#!/opt/venv/bin/python3
"""
YouTube auf den Küchen-Apple-TV – ohne Spiegeln, ohne Werbung.

Home Assistant schickt einen YouTube-Link per MQTT an <topic>/youtube/play – entweder nur den Link
(dann Küche) oder {"url": "...", "ziel": "wohnzimmer"} für einen anderen Raum.
Dieser Dienst
  1. holt mit yt-dlp die Adressen von Bild (H.264) und Ton (AAC),
  2. setzt beides mit ffmpeg ohne Umrechnen zu einem HLS-Videostrom zusammen
     (läuft schneller als Echtzeit, Vorspulen geht im schon geladenen Teil),
  3. lässt ihn per AirPlay (pyatv, Kopplung aus Home Assistant) auf dem Apple TV abspielen.
Der Ton läuft dabei über die Tonausgabe des Apple TV („Küche Ton“ → Yamaha).
Steuern (Pause, Spulen, Beenden) mit der Apple-Fernbedienung, oder per MQTT <topic>/youtube/stop.
Zustand unter <topic>/youtube/status, Titel unter <topic>/youtube/titel.
"""
import asyncio, json, os, shutil, signal, socket, subprocess, sys, time

from aiohttp import web
import pyatv
from pyatv.const import Protocol
from pyatv.protocols.airplay import player as ap_player

HLS_DIR = "/tmp/youtube"
INFO_JSON = "/tmp/youtube_info.json"
HTTP_PORT = int(os.environ.get("YOUTUBE_HTTP_PORT", "8098"))
MAX_HOEHE = int(os.environ.get("YOUTUBE_MAX_HOEHE", "1080"))
ATV_IP = os.environ.get("SPIEGEL_APPLE_TV_IP", "").strip()
HA_STORAGE = "/homeassistant/.storage/core.config_entries"
DEBUG = os.environ.get("RAOP_DEBUG", "0") not in ("", "0")
_ERR = sys.__stderr__


def log(*a):
    print("[YouTube]", *a, file=_ERR, flush=True)


def mqtt_env():
    env = {}
    with open("/tmp/mqtt.env") as f:
        for line in f:
            if "=" in line:
                k, v = line.strip().split("=", 1)
                env[k] = v.strip("'")
    return env


ENV = mqtt_env()
TOPIC = ENV["TOPIC"]


def mqtt_args():
    return ["-h", "127.0.0.1", "-p", ENV["MQTT_PORT"], "-u", ENV["MQTT_USER"], "-P", ENV["MQTT_PASS"]]


def pub(topic, msg, retain=True):
    cmd = ["mosquitto_pub", *mqtt_args(), "-t", topic, "-m", str(msg)]
    if retain:
        cmd.insert(1, "-r")
    try:
        subprocess.run(cmd, timeout=5, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception as e:
        log("MQTT fehlgeschlagen:", e)


def status(text):
    log("Status:", text)
    pub(f"{TOPIC}/youtube/status", text)


def discovery():
    """Statusanzeige als Sensor in Home Assistant (MQTT-Discovery)."""
    dev = {"identifiers": ["airplay_lautstaerke_kueche"], "name": "Küche AirPlay-Empfänger",
           "manufacturer": "Goddydg/ha-addons"}
    for key, name, icon in (("status", "YouTube Küche Status", "mdi:youtube"),
                            ("titel", "YouTube Küche Titel", "mdi:filmstrip")):
        cfg = {"name": name, "unique_id": f"kueche_youtube_{key}", "object_id": f"youtube_kueche_{key}",
               "state_topic": f"{TOPIC}/youtube/{key}", "icon": icon, "device": dev}
        pub(f"homeassistant/sensor/kueche_youtube_{key}/config", json.dumps(cfg))


# ---------- yt-dlp ----------
def hole_adressen(url, versuch=0):
    import yt_dlp
    fmt = (f"bv*[vcodec^=avc1][height<={MAX_HOEHE}]+ba[acodec^=mp4a]"
           f"/b[vcodec^=avc1][acodec^=mp4a][height<={MAX_HOEHE}]"
           f"/bv*[vcodec^=avc1]+ba[acodec^=mp4a]/b")
    opts = {"format": fmt, "quiet": not DEBUG, "no_warnings": not DEBUG, "noplaylist": True,
            "js_runtimes": {"node": {}}, "skip_download": True}
    # bei wiederholtem Versuch andere YouTube-Zugänge nehmen (403 kommt je nach Zugang mal vor)
    clients = [None, ["tv", "web_safari"], ["web_safari", "mweb"], ["ios", "tv_simply"]]
    if versuch and clients[versuch % len(clients)]:
        opts["extractor_args"] = {"youtube": {"player_client": clients[versuch % len(clients)]}}
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=False)
    if info.get("_type") == "playlist" and info.get("entries"):
        info = next(e for e in info["entries"] if e)
    teile = info.get("requested_formats") or [info]
    quellen = [f["format_id"] for f in teile]
    with open(INFO_JSON, "w") as fh:
        json.dump(ydl.sanitize_info(info), fh)
    v = teile[0]
    log(f"„{info.get('title')}“ – {v.get('format_id')} {v.get('width')}x{v.get('height')} "
        f"{v.get('vcodec')} / {teile[-1].get('acodec')}")
    return info.get("title") or url, quellen


# ---------- Wiedergabe auf dem Apple TV ----------
class Lauf:
    def __init__(self):
        self.stop = asyncio.Event()
        self.segmente_geholt = 0


AKTUELL = None
KOPPLUNG = None


async def _warten(self):
    """Verbindung zum Apple TV offen halten, bis er die Wiedergabe beendet."""
    w = AKTUELL
    proto = self.stream_protocol
    zustand = None
    beginn = time.monotonic()
    gespielt = False
    while w is not None and not w.stop.is_set():
        if w.segmente_geholt == 0 and time.monotonic() - beginn > 20:
            log("Apple TV holt nach 20 s noch keine Videodaten")
            break
        try:
            neu = proto.playbackState() if hasattr(proto, "playbackState") else None
        except Exception:
            neu = None
        if neu != zustand:
            log(f"Apple TV: {neu}")
            zustand = neu
        if neu in ("playing", "paused"):
            gespielt = True
        if neu == "stopped" and (gespielt or time.monotonic() - beginn > 10):
            break
        try:
            await asyncio.wait_for(w.stop.wait(), 0.5)
        except asyncio.TimeoutError:
            pass


ap_player.AirPlayPlayer._wait_for_media_to_end = _warten


def _norm(t):
    t = (t or "").lower().strip()
    for a, b in (("ä", "ae"), ("ö", "oe"), ("ü", "ue"), ("ß", "ss"), (" ", ""), ("-", "")):
        t = t.replace(a, b)
    return t


# Räume, die kein Apple TV haben, sondern einen Fernseher mit eingebautem AirPlay
AIRPLAY_TV = {"wohnzimmer": "samsungtv"}
# so heißen sie in der AirPlay-Liste (falls die Adresse aus Home Assistant nicht passt)
AIRPLAY_NAME = {"wohnzimmer": "samsung"}


KOPPLUNG_DATEI = "/data/airplay_kopplungen.json"


def kopplungen():
    try:
        with open(KOPPLUNG_DATEI) as f:
            return json.load(f)
    except Exception:
        return {}


def kopplung_speichern(ziel, cred):
    k = kopplungen()
    k[_norm(ziel)] = cred
    with open(KOPPLUNG_DATEI, "w") as f:
        json.dump(k, f)


def wecken(mac, host=None):
    """Wake-on-LAN-Paket (wie das iPhone es schickt, wenn man einen schlafenden Fernseher antippt)."""
    m = bytes.fromhex(mac.replace(":", "").replace("-", ""))
    paket = b"\xff" * 6 + m * 16
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    for ziel in ["255.255.255.255"] + ([host.rsplit(".", 1)[0] + ".255"] if host else []):
        for port in (9, 7):
            try:
                s.sendto(paket, (ziel, port))
            except OSError:
                pass
    s.close()


def finde_ziel(ziel):
    """Adresse und Kopplungsdaten des Ziel-Fernsehers aus Home Assistant.
    Apple TVs werden über den Namen ihrer Apple-TV-Integration gefunden (Küche, Terrasse, Schlafzimmer …),
    Fernseher mit eingebautem AirPlay über ihre eigene Integration (Wohnzimmer → Samsung)."""
    with open(HA_STORAGE) as f:
        entries = [e for e in json.load(f)["data"]["entries"] if not e.get("disabled_by")]
    z = _norm(ziel) or "kueche"
    atvs = [e for e in entries if e.get("domain") == "apple_tv"]
    for e in atvs:
        if _norm(e.get("title")).startswith(z):
            data = e.get("data", {})
            return {"address": data.get("address"), "name": e.get("title"),
                    "credentials": {int(k): v for k, v in (data.get("credentials") or {}).items()}}
    if z in AIRPLAY_TV:
        for e in entries:
            if e.get("domain") == AIRPLAY_TV[z]:
                host = e.get("data", {}).get("host")
                if host:
                    return {"address": host, "name": e.get("title") or ziel, "credentials": {},
                            "mac": e.get("data", {}).get("mac")}
    if z in AIRPLAY_NAME:
        return {"address": "", "name": ziel, "credentials": {}}
    raise RuntimeError(f"Kein Fernseher für „{ziel}“ in Home Assistant gefunden")


class Player:
    def __init__(self, loop):
        self.loop = loop
        self.ffmpeg = None
        self.task = None
        self.lauf = None
        self.atv = None
        self.lader = []

    async def suche(self, ziel):
        """Ziel aus Home Assistant holen, ggf. wecken und im Netz finden."""
        info = finde_ziel(ziel)
        host = (ATV_IP if _norm(ziel) == "kueche" else "") or info["address"]
        confs = await pyatv.scan(self.loop, hosts=[host], timeout=5) if host else []
        if not confs and info.get("mac"):
            # schlafenden Fernseher wecken und warten, bis er sich im Netz meldet
            log(f"Wecke {info['name']} ({info['mac']})")
            status("weckt Fernseher")
            for _ in range(6):
                wecken(info["mac"], host)
                await asyncio.sleep(2)
                confs = await pyatv.scan(self.loop, hosts=[host], timeout=3)
                if confs:
                    break
            status("lädt")
        if not confs:
            # manche Fernseher (z. B. Samsung) antworten nur auf die normale Netzwerk-Suche
            alle = await pyatv.scan(self.loop, timeout=12)
            confs = [c for c in alle if str(c.address) == host]
            if not confs and _norm(ziel) in AIRPLAY_NAME:
                confs = [c for c in alle if AIRPLAY_NAME[_norm(ziel)] in (c.name or "").lower()]
            if not confs:
                log("Gefundene AirPlay-Geräte:", ", ".join(f"{c.name} ({c.address})" for c in alle))
        if not confs:
            status(f"Fehler: Fernseher unter {host} nicht gefunden")
            return info, None
        conf = confs[0]
        return info, conf

    async def koppeln(self, ziel):
        """Kopplung starten: der Fernseher zeigt einen Code, der per MQTT <topic>/youtube/code kommt."""
        global KOPPLUNG
        try:
            info, conf = await self.suche(ziel)
            if conf is None:
                return
            KOPPLUNG = await pyatv.pair(conf, Protocol.AirPlay, self.loop)
            await KOPPLUNG.begin()
            self.kopplung_ziel = ziel
            status(f"Kopplung: Code vom Fernseher ({info['name']}) eingeben")
        except Exception as e:
            log("Kopplung:", repr(e))
            status(f"Fehler beim Koppeln: {repr(e)[:150]}")

    async def code(self, pin):
        global KOPPLUNG
        if KOPPLUNG is None:
            status("Fehler: keine Kopplung gestartet")
            return
        try:
            KOPPLUNG.pin(int(pin))
            await KOPPLUNG.finish()
            if KOPPLUNG.has_paired:
                kopplung_speichern(self.kopplung_ziel, KOPPLUNG.service.credentials)
                status(f"gekoppelt ({self.kopplung_ziel})")
            else:
                status("Fehler: Kopplung fehlgeschlagen")
        except Exception as e:
            log("Kopplung:", repr(e))
            status(f"Fehler beim Koppeln: {repr(e)[:150]}")
        finally:
            try:
                await KOPPLUNG.close()
            except Exception:
                pass
            KOPPLUNG = None

    def segmente(self):
        try:
            with open(f"{HLS_DIR}/live.m3u8") as f:
                return sum(1 for l in f if l.startswith("#EXTINF"))
        except FileNotFoundError:
            return 0

    async def starten(self, url, ziel="kueche"):
        await self.beenden(melden=False)
        if _norm(ziel) == "kueche" and os.path.exists("/tmp/spiegel_aktiv"):
            status("Fehler: iPhone-Spiegelung läuft gerade")
            return
        self.task = self.loop.create_task(self._ablauf(url, ziel))

    async def _laden(self, url, versuch):
        """Adressen holen und Videostrom bauen. True = bereit, False = nochmal versuchen, None = aufgeben."""
        try:
            titel, quellen = await self.loop.run_in_executor(None, hole_adressen, url, versuch)
        except Exception as e:
            msg = str(e).replace("\n", " ")[:180]
            log("yt-dlp:", msg)
            if versuch < 3:
                return False
            status(f"Fehler: Video nicht abrufbar ({msg})")
            return None
        pub(f"{TOPIC}/youtube/titel", titel[:250])

        shutil.rmtree(HLS_DIR, ignore_errors=True)
        os.makedirs(HLS_DIR, exist_ok=True)
        # yt-dlp lädt Bild und Ton selbst (gleiche Verbindung wie beim Abrufen, Drosselung umgangen)
        # und schreibt sie in Pipes, aus denen ffmpeg den HLS-Strom baut
        self.lader = []
        cmd = ["ffmpeg", "-hide_banner", "-loglevel", "info" if DEBUG else "error", "-nostdin"]
        lesen = []
        for fid in quellen:
            r, w = os.pipe()
            self.lader.append(subprocess.Popen(
                ["/opt/venv/bin/yt-dlp", "--load-info-json", INFO_JSON, "-f", fid, "-o", "-",
                 "--quiet", "--no-warnings", "--js-runtimes", "node",
                 "--http-chunk-size", "10M", "--retries", "10", "--fragment-retries", "10"],
                stdin=subprocess.DEVNULL, stdout=w))
            os.close(w)
            lesen.append(r)
            cmd += ["-i", f"pipe:{r}"]
        if len(quellen) > 1:
            cmd += ["-map", "0:v:0", "-map", "1:a:0"]
        cmd += ["-c", "copy", "-f", "hls", "-hls_time", "4", "-hls_list_size", "0",
                "-hls_playlist_type", "event", "-hls_flags", "independent_segments+temp_file",
                "-hls_segment_filename", f"{HLS_DIR}/s%05d.ts", f"{HLS_DIR}/live.m3u8"]
        self.ffmpeg = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, pass_fds=lesen)
        for r in lesen:
            os.close(r)

        beginn = time.monotonic()
        while self.segmente() < 2:
            if self.ffmpeg.poll() is not None and self.segmente() == 0:
                return False
            if time.monotonic() - beginn > 60:
                return False
            await asyncio.sleep(0.2)
        return True

    async def _ablauf(self, url, ziel="kueche"):
        global AKTUELL
        try:
            status("lädt")
            pub(f"{TOPIC}/youtube/titel", "–")
            for versuch in range(4):
                ok = await self._laden(url, versuch)
                if ok:
                    break
                if ok is None:
                    return
                log(f"Laden fehlgeschlagen – neuer Versuch ({versuch + 2})")
                await self._aufraeumen()
            else:
                await self._aufraeumen()
                status("Fehler: Video ließ sich nicht laden")
                return
            log(f"{self.segmente()} Abschnitte bereit")

            info, conf = await self.suche(ziel)
            if conf is None:
                return
            host = str(conf.address)
            for proto, cred in info["credentials"].items():
                try:
                    svc = conf.get_service(Protocol(proto))
                    if svc is not None:
                        svc.credentials = cred
                except ValueError:
                    pass
            eigene = kopplungen().get(_norm(ziel))
            if eigene and conf.get_service(Protocol.AirPlay) is not None:
                conf.get_service(Protocol.AirPlay).credentials = eigene
            for svc in conf.services:
                if svc.protocol != Protocol.AirPlay:
                    try:
                        svc.enabled = False
                    except Exception:
                        pass
            log(f"Gefunden: {conf.name} ({conf.address})")
            self.atv = await pyatv.connect(conf, self.loop)
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.connect((str(conf.address), 7000))
            ip = s.getsockname()[0]
            s.close()
            self.lauf = Lauf()
            AKTUELL = self.lauf
            status("läuft" if _norm(ziel) == "kueche" else f"läuft ({info['name']})")
            log(f"Video an {info['name']} ({host}): http://{ip}:{HTTP_PORT}/live.m3u8")
            await self.atv.stream.play_url(f"http://{ip}:{HTTP_PORT}/live.m3u8")
            log("Wiedergabe auf dem Apple TV beendet")
        except asyncio.CancelledError:
            pass
        except Exception as e:
            log("Fehler:", repr(e))
            status(f"Fehler: {repr(e)[:180]}")
            await self._aufraeumen()
            return
        await self._aufraeumen()
        status("aus")

    async def _aufraeumen(self):
        global AKTUELL
        if self.lauf is not None:
            self.lauf.stop.set()
        if self.atv is not None:
            try:
                self.atv.close()
            except Exception:
                pass
            self.atv = None
        if self.ffmpeg is not None:
            if self.ffmpeg.poll() is None:
                self.ffmpeg.terminate()
                try:
                    self.ffmpeg.wait(3)
                except Exception:
                    self.ffmpeg.kill()
            self.ffmpeg = None
        for p in self.lader:
            if p.poll() is None:
                p.kill()
        self.lader = []
        AKTUELL = None
        self.lauf = None
        shutil.rmtree(HLS_DIR, ignore_errors=True)

    async def beenden(self, melden=True):
        t = self.task
        self.task = None
        if self.lauf is not None:
            self.lauf.stop.set()
        if self.atv is not None:
            try:
                self.atv.stream.stop()
            except Exception:
                pass
        if t is not None and not t.done():
            try:
                await asyncio.wait_for(asyncio.shield(t), 4)
            except Exception:
                t.cancel()
        await self._aufraeumen()
        if melden:
            status("aus")


async def http_server(player):
    async def playlist(request):
        try:
            with open(f"{HLS_DIR}/live.m3u8") as f:
                text = f.read()
        except FileNotFoundError:
            raise web.HTTPNotFound()
        # von vorne beginnen, nicht am „Live“-Ende des noch wachsenden Stroms
        if "#EXT-X-START" not in text:
            text = text.replace("#EXTM3U\n", "#EXTM3U\n#EXT-X-START:TIME-OFFSET=0,PRECISE=YES\n", 1)
        return web.Response(text=text, content_type="application/vnd.apple.mpegurl",
                            headers={"Cache-Control": "no-cache"})

    async def segment(request):
        name = request.match_info["name"]
        if "/" in name or not name.endswith(".ts"):
            raise web.HTTPNotFound()
        path = f"{HLS_DIR}/{name}"
        if not os.path.exists(path):
            raise web.HTTPNotFound()
        if player.lauf is not None:
            player.lauf.segmente_geholt += 1
        return web.FileResponse(path, headers={"Content-Type": "video/mp2t", "Cache-Control": "no-cache"})

    app = web.Application()
    app.router.add_get("/live.m3u8", playlist)
    app.router.add_get("/{name}", segment)
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", HTTP_PORT).start()
    log(f"Videostrom-Server auf Port {HTTP_PORT}")


async def mqtt_befehle(player):
    while True:
        proc = await asyncio.create_subprocess_exec(
            "mosquitto_sub", *mqtt_args(), "-v", "-t", f"{TOPIC}/youtube/play", "-t", f"{TOPIC}/youtube/stop",
            "-t", f"{TOPIC}/youtube/koppeln", "-t", f"{TOPIC}/youtube/code",
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
        async for raw in proc.stdout:
            line = raw.decode(errors="replace").strip()
            if " " in line:
                topic, msg = line.split(" ", 1)
            else:
                topic, msg = line, ""
            msg = msg.strip()
            if topic.endswith("/koppeln"):
                log("Kopplung für", msg or "wohnzimmer")
                await player.koppeln(msg or "wohnzimmer")
                continue
            if topic.endswith("/code"):
                await player.code(msg.strip())
                continue
            if topic.endswith("/stop"):
                log("Stopp per MQTT")
                await player.beenden()
            elif msg.startswith("{"):
                try:
                    d = json.loads(msg)
                    url, ziel = str(d.get("url", "")).strip(), str(d.get("ziel") or "kueche")
                except Exception:
                    url, ziel = "", ""
                if url.startswith("http"):
                    log(f"Neuer Link für {ziel}:", url)
                    await player.starten(url, ziel)
                else:
                    log("Ignoriert (kein Link):", msg[:100])
            elif msg.startswith("http"):
                log("Neuer Link:", msg)
                await player.starten(msg)
            elif msg:
                log("Ignoriert (kein Link):", msg[:100])
        await proc.wait()
        await asyncio.sleep(5)


async def main():
    loop = asyncio.get_running_loop()
    player = Player(loop)
    discovery()
    status("aus")
    pub(f"{TOPIC}/youtube/titel", "–")
    await http_server(player)
    await mqtt_befehle(player)


if __name__ == "__main__":
    sys.stdout = open(os.devnull, "w")
    asyncio.run(main())
