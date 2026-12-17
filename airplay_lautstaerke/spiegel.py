#!/opt/venv/bin/python3
"""
Spiegel-Empfänger „Küche Fernsehen“.

UxPlay nimmt die Bildschirmsynchronisierung vom iPhone an und reicht
  - das Bild (H.264 per RTP) an diesen Dienst weiter (UDP 5600),
  - den Ton (PCM per RTP) direkt an den Yamaha-Sender (raop_sender.py, UDP 5610).

Dieser Dienst
  1. wandelt das Bild mit ffmpeg in einen HLS-Videostrom (nur Bild, 1-s-Abschnitte),
  2. stellt ihn per HTTP bereit und lässt ihn per AirPlay (pyatv, Kopplung aus Home Assistant)
     auf dem Küchen-Apple-TV abspielen,
  3. ermittelt, wie weit das Bild auf dem Fernseher hinterherläuft, und schreibt diese
     Verzögerung nach /tmp/spiegel_delay – der Ton wird dann genau so viel später abgespielt.
"""
import asyncio, json, struct, threading, os, plistlib, shutil, signal, socket, statistics, subprocess, sys, time

from aiohttp import web
import pyatv
from pyatv.const import Protocol
from pyatv import exceptions as atv_exc
from pyatv.protocols.airplay import player as ap_player

HLS_DIR = "/tmp/hls"
VIDEO_FIFO = "/tmp/spiegel_bild.ts"
VIDEO_IN = 5600
VIDEO_FFMPEG = 5602
HTTP_PORT = int(os.environ.get("SPIEGEL_HTTP_PORT", "8099"))
DELAY_FILE = "/tmp/spiegel_delay"
STATE_FILE = "/tmp/spiegel_aktiv"
GROESSE = os.environ.get("SPIEGEL_GROESSE", "1280x720")
STANDARD_DELAY = float(os.environ.get("SPIEGEL_STANDARD_VERZOEGERUNG", "4.0"))
ATV_IP = os.environ.get("SPIEGEL_APPLE_TV_IP", "").strip()
HA_STORAGE = "/homeassistant/.storage/core.config_entries"
DEBUG = os.environ.get("RAOP_DEBUG", "0") not in ("", "0")


# Ausgaben gehen auf stderr; stdout wird stillgelegt, weil die pyatv-Testversion jede
# AirPlay-Anfrage ausgibt und das Protokoll sonst überläuft
_ERR = sys.__stderr__


def out(*a):
    print(*a, file=_ERR, flush=True)


def log(*a):
    out("[Spiegel]", *a)


def dbg(*a):
    if DEBUG:
        log(*a)


def now_ns():
    return time.clock_gettime_ns(time.CLOCK_MONOTONIC_RAW)


def mqtt_pub(sub, msg, retain=True):
    """Meldet Zustände an Home Assistant (<topic>/spiegel/...)."""
    try:
        env = {}
        with open("/tmp/mqtt.env") as f:
            for line in f:
                if "=" in line:
                    k, v = line.strip().split("=", 1)
                    env[k] = v.strip("'")
        cmd = ["mosquitto_pub", "-h", "127.0.0.1", "-p", env["MQTT_PORT"], "-u", env["MQTT_USER"],
               "-P", env["MQTT_PASS"], "-t", f"{env['TOPIC']}/spiegel/{sub}", "-m", str(msg)]
        if retain:
            cmd.insert(1, "-r")
        subprocess.run(cmd, timeout=5, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception as e:
        dbg("MQTT fehlgeschlagen:", e)


# ---------- Apple TV: Zugangsdaten aus Home Assistant ----------
def ha_apple_tv():
    """Adresse und Kopplungsdaten des Apple TV aus der Home-Assistant-Integration."""
    with open(HA_STORAGE) as f:
        entries = json.load(f)["data"]["entries"]
    atvs = [e for e in entries if e.get("domain") == "apple_tv" and not e.get("disabled_by")]
    if not atvs:
        raise RuntimeError("Keine Apple-TV-Integration in Home Assistant gefunden")
    # bei mehreren Apple TVs immer das in der Küche (Titel beginnt mit „Küche“)
    kueche = [e for e in atvs if (e.get("title") or "").lower().startswith("küche")]
    e = (kueche or atvs)[0]
    data = e.get("data", {})
    return {
        "address": data.get("address"),
        "identifier": e.get("unique_id"),
        "credentials": {int(k): v for k, v in (data.get("credentials") or {}).items()},
        "name": e.get("title"),
    }


# ---------- AirPlay-Wiedergabe mit Positionsrückmeldung ----------
class Wiedergabe:
    def __init__(self):
        self.positions = []          # (Zeit ns, Position s, Rate)
        self.info_ok = None          # None = unbekannt, False = Apple TV gibt keine Auskunft
        self.stop = asyncio.Event()


AKTUELL = None


def _finde_position(obj):
    """Sucht in der Antwort des Apple TV nach der Abspielposition (Sekunden) und der Rate."""
    pos = rate = None
    if isinstance(obj, dict):
        for k, v in obj.items():
            kl = str(k).lower()
            if kl in ("position", "currenttime", "elapsedtime", "position-seconds") and isinstance(v, (int, float)):
                pos = float(v)
            elif kl == "rate" and isinstance(v, (int, float)):
                rate = float(v)
            elif isinstance(v, dict) and {"value", "timescale"} <= set(v) and kl in ("position", "currenttime"):
                try:
                    pos = float(v["value"]) / float(v["timescale"])
                except Exception:
                    pass
            elif isinstance(v, (dict, list)):
                p2, r2 = _finde_position(v)
                pos = pos if pos is not None else p2
                rate = rate if rate is not None else r2
    elif isinstance(obj, list):
        for v in obj:
            p2, r2 = _finde_position(v)
            pos = pos if pos is not None else p2
            rate = rate if rate is not None else r2
    return pos, rate


def _finde_datum(obj):
    """Sucht ein Datum (Programmzeit des gerade gezeigten Bildes) in der Antwort des Apple TV."""
    import datetime as _dt
    if isinstance(obj, _dt.datetime):
        return obj
    if isinstance(obj, dict):
        for k, v in obj.items():
            if isinstance(v, _dt.datetime) and "date" in str(k).lower():
                return v
        for v in obj.values():
            d = _finde_datum(v)
            if d is not None:
                return d
    if isinstance(obj, list):
        for v in obj:
            d = _finde_datum(v)
            if d is not None:
                return d
    return None


async def _warten(self):
    """Ersetzt pyatv's Warteschleife: Verbindung offen halten, Zustand und Position mitschreiben."""
    w = AKTUELL
    proto = self.stream_protocol
    zustand = None
    info_geloggt = 0
    beginn = time.monotonic()
    while w is not None and not w.stop.is_set():
        if SEGMENTE[0] == 0 and time.monotonic() - beginn > 10:
            log("Apple TV holt nach 10 s noch keine Bilddaten")
            break
        try:
            neu = proto.playbackState() if hasattr(proto, "playbackState") else None
        except Exception:
            neu = None
        if neu != zustand:
            log(f"Apple TV: {neu}")
            zustand = neu
            if neu == "stopped":
                break
        w.versuche = getattr(w, "versuche", 0) + 1
        if hasattr(proto, "playbackInfo") and (w.info_ok is not False or w.versuche % 4 == 0):
            try:
                t_vor = now_ns()
                info = await asyncio.wait_for(proto.playbackInfo(), 2)
                t = (t_vor + now_ns()) // 2
                if info_geloggt < 4 and (zustand == "playing" or not info_geloggt):
                    if w.versuche % 20 == 1 or not info_geloggt:
                        log("Abspiel-Info vom Apple TV:", str(info)[:900])
                        info_geloggt += 1
                pos, rate = _finde_position(info)
                inner = info.get("info", {}) if isinstance(info, dict) else {}
                datum = inner.get("date") if isinstance(inner.get("date"), __import__("datetime").datetime) else None
                stalls = inner.get("stallCount")
                if inner.get("playbackState") == "playing" and (pos is not None or datum is not None):
                    w.info_ok = True
                    w.positions.append((t, pos, rate if rate is not None else 1.0, datum, time.time(), stalls))
                    w.positions = w.positions[-30:]
            except Exception as e:
                if w.info_ok is None:
                    log("Apple TV liefert keine Abspielposition:", repr(e)[:200])
                w.info_ok = False
        try:
            await asyncio.wait_for(w.stop.wait(), 0.5)
        except asyncio.TimeoutError:
            pass


ap_player.AirPlayPlayer._wait_for_media_to_end = _warten


class Spiegel:
    def __init__(self, loop):
        self.loop = loop
        self.active = False
        self.ffmpeg = None
        self.ffmpeg_ready = False
        self.buffer = []
        self.t0 = None
        self.last_video = 0.0
        self.connections = 0
        self.atv = None
        self.play_task = None
        self.wiedergabe = None
        self.local_ip = None
        self.lock = threading.RLock()
        self.delay = STANDARD_DELAY
        self._write_delay(None)

    # ----- Verzögerung für den Ton -----
    def _write_delay(self, value):
        if value is None:
            for p in (DELAY_FILE, STATE_FILE):
                try:
                    os.remove(p)
                except FileNotFoundError:
                    pass
            return
        tmp = DELAY_FILE + ".tmp"
        with open(tmp, "w") as f:
            f.write(f"{value:.4f}\n")
        os.replace(tmp, DELAY_FILE)
        with open(STATE_FILE, "w") as f:
            f.write("1\n")

    # ----- Bild-Empfang: UxPlay schreibt den entschlüsselten H.264-Strom in eine Pipe -----
    def video_reader(self):
        """Läuft in eigenem Thread: liest den Bildstrom verlustfrei und reicht ihn an ffmpeg."""
        if not os.path.exists(VIDEO_FIFO):
            os.mkfifo(VIDEO_FIFO)
        while True:
            try:
                with open(VIDEO_FIFO, "rb", buffering=0) as f:
                    while True:
                        chunk = f.read(65536)
                        if not chunk:
                            break
                        self.video_data(chunk)
                # UxPlay hat den Bildstrom geschlossen: Spiegelung zu Ende
                self.loop.call_soon_threadsafe(lambda: self.loop.create_task(self.stop_session()))
            except Exception as e:
                log("Bild-Pipe:", e)
                time.sleep(1)

    def video_data(self, chunk):
        with self.lock:
            self.last_video = time.monotonic()
            if not self.active:
                self.active = True
                self.buffer = [chunk]
                self.loop.call_soon_threadsafe(self.start_session)
                return
            if self.ffmpeg_ready and self.ffmpeg is not None:
                self._write(chunk)
            else:
                self.buffer.append(chunk)

    def _write(self, chunk):
        try:
            self.ffmpeg.stdin.write(chunk)
            self.ffmpeg.stdin.flush()
        except Exception as e:
            dbg("ffmpeg-Eingang:", e)

    def start_session(self):
        ANFRAGEN[0] = 0
        self.active = True
        self.t0 = now_ns()
        self.ffmpeg_ready = False
        self.delay = STANDARD_DELAY
        log("Spiegelung beginnt")
        mqtt_pub("status", "an")
        self._write_delay(self.delay)
        self.loop.create_task(self._session())

    async def _session(self):
        shutil.rmtree(HLS_DIR, ignore_errors=True)
        os.makedirs(HLS_DIR, exist_ok=True)
        cmd = ["ffmpeg", "-hide_banner", "-loglevel", "warning" if not DEBUG else "info",
               "-fflags", "+nobuffer", "-probesize", "300000", "-analyzeduration", "300000",
               "-f", "mpegts", "-i", "pipe:0", "-an", "-c:v", "copy",
               "-f", "hls", "-hls_time", "1", "-hls_list_size", "0",
               "-hls_playlist_type", "event",
               "-hls_flags", "independent_segments+temp_file+program_date_time",
               "-hls_segment_filename", f"{HLS_DIR}/s%05d.ts",
               f"{HLS_DIR}/live.m3u8"]
        self.ffmpeg = subprocess.Popen(cmd, stdin=subprocess.PIPE)
        with self.lock:
            self._write(b"".join(self.buffer))
            self.buffer = []
            self.ffmpeg_ready = True

        # warten, bis zwei Abschnitte fertig sind
        gewartet = 0
        while self._segment_count() < 3:
            if not self.active:
                return
            await asyncio.sleep(0.1)
            gewartet += 1
            if gewartet == 150:
                log("noch kein Bild vom iPhone umgewandelt – warte weiter (Bildschirm still?)")
        log(f"{self._segment_count()} Abschnitte bereit, starte Wiedergabe auf dem Apple TV")
        self.loop.create_task(self._status())
        self.play_task = self.loop.create_task(self._play())
        self.loop.create_task(self._sync())

    def _segment_count(self):
        try:
            with open(f"{HLS_DIR}/live.m3u8") as f:
                return sum(1 for l in f if l.startswith("#EXTINF"))
        except FileNotFoundError:
            return 0

    async def _play(self):
        """Wiedergabe starten; hängt das Apple TV (holt keine Abschnitte), neu versuchen."""
        for versuch in range(1, 5):
            if not self.active:
                return
            SEGMENTE[0] = 0
            await self._play_once()
            if not self.active or SEGMENTE[0] > 0:
                return
            log(f"Apple TV hat keine Bilddaten geholt – neuer Versuch ({versuch + 1})")
            await asyncio.sleep(1.0)

    async def _play_once(self):
        global AKTUELL
        try:
            info = ha_apple_tv()
            host = ATV_IP or info["address"]
            confs = await pyatv.scan(self.loop, hosts=[host], timeout=5)
            if not confs:
                log(f"Apple TV unter {host} nicht gefunden")
                return
            conf = confs[0]
            for proto, cred in info["credentials"].items():
                try:
                    svc = conf.get_service(Protocol(proto))
                    if svc is not None:
                        svc.credentials = cred
                except ValueError:
                    pass
            # nur AirPlay verbinden – die übrigen Kanäle braucht es hier nicht (und sie stören)
            for svc in conf.services:
                if svc.protocol != Protocol.AirPlay:
                    try:
                        svc.enabled = False
                    except Exception:
                        pass
            self.atv = await pyatv.connect(conf, self.loop)
            if self.local_ip is None:
                s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                s.connect((host, 7000))
                self.local_ip = s.getsockname()[0]
                s.close()
            url = f"http://{self.local_ip}:{HTTP_PORT}/live.m3u8"
            self.wiedergabe = Wiedergabe()
            AKTUELL = self.wiedergabe
            log(f"Bild wird an {info['name']} ({host}) geschickt: {url}")
            await self.atv.stream.play_url(url)
            log("Wiedergabe auf dem Apple TV beendet")
        except asyncio.CancelledError:
            pass
        except Exception as e:
            log("Wiedergabe auf dem Apple TV fehlgeschlagen:", repr(e))
        finally:
            if self.atv is not None:
                try:
                    self.atv.close()
                except Exception:
                    pass
                self.atv = None

    async def _status(self):
        n = 0
        while self.active and n < 12:
            await asyncio.sleep(10)
            n += 1
            log(f"Status: {self._segment_count()} Abschnitte, {ANFRAGEN[0]} Anfragen vom Apple TV")

    async def _sync(self):
        """Verzögerung des Bildes bestimmen und an den Ton weitergeben.

        Am Anfang wird sie einmal genau gemessen (Programmzeit des gezeigten Bildes gegen die Uhr).
        Danach wird sie nur noch geändert, wenn das Bild wirklich stockt (Position bleibt hinter der
        Uhr zurück) – jede Änderung bedeutet einen kurzen Ton-Neuansatz, deshalb so selten wie möglich."""
        gemeldet = None
        basis = None             # (Zeit ns, Position s) nach dem Einrasten
        stock = 0.0
        while self.active:
            await asyncio.sleep(1.0)
            w = self.wiedergabe
            if w is None:
                continue
            proben = w.positions
            if basis is None:
                mit_datum = [wand - d.replace(tzinfo=__import__("datetime").timezone.utc).timestamp()
                             for (_, _, _, d, wand, _) in proben[-6:] if d is not None]
                if len(mit_datum) < 5:
                    continue
                neu = statistics.median(mit_datum)
                if not (0.5 < neu < 30):
                    continue
                letzte = [(t, p) for (t, p, *_r) in proben if p is not None]
                if not letzte:
                    continue
                basis = letzte[-1]
                log(f"Bild läuft {neu:.2f} s hinterher – Ton eingestellt")
                self.delay = neu
                self._write_delay(self.delay)
            else:
                letzte = [(t, p) for (t, p, *_r) in proben if p is not None]
                if not letzte:
                    continue
                t, p = letzte[-1]
                rueckstand = (t - basis[0]) / 1e9 - (p - basis[1])
                if rueckstand - stock > 0.3:              # Bild hat gestockt
                    self.delay += rueckstand - stock
                    stock = rueckstand
                    log(f"Bild hat gestockt – Ton wird nachgezogen auf {self.delay:.2f} s")
                    self._write_delay(self.delay)
            if gemeldet is None or abs(gemeldet - self.delay) > 0.01:
                gemeldet = self.delay
                mqtt_pub("verzoegerung", f"{self.delay:.3f}")

    async def stop_session(self):
        global AKTUELL
        if not self.active:
            return
        with self.lock:
            self.active = False
            self.ffmpeg_ready = False
            self.buffer = []
        log("Spiegelung beendet")
        mqtt_pub("status", "aus")
        self._write_delay(None)
        if self.wiedergabe is not None:
            self.wiedergabe.stop.set()
        if self.atv is not None:
            try:
                self.atv.stream.stop()
            except Exception:
                pass
        if self.play_task is not None:
            try:
                await asyncio.wait_for(asyncio.shield(self.play_task), 3)
            except Exception:
                self.play_task.cancel()
            self.play_task = None
        AKTUELL = None
        self.wiedergabe = None
        if self.ffmpeg is not None:
            try:
                self.ffmpeg.stdin.close()
            except Exception:
                pass
            self.ffmpeg.terminate()
            try:
                self.ffmpeg.wait(3)
            except Exception:
                self.ffmpeg.kill()
            self.ffmpeg = None
        shutil.rmtree(HLS_DIR, ignore_errors=True)

    async def watchdog(self):
        while True:
            await asyncio.sleep(0.5)
            if not self.active:
                continue
            still = time.monotonic() - self.last_video
            # Verbindung vom iPhone beendet (UxPlay meldet 0 Verbindungen) oder lange kein Bild
            if (self.connections == 0 and still > 2) or still > 120:
                await self.stop_session()
            elif self.ffmpeg is not None and self.ffmpeg.poll() is not None and self.ffmpeg_ready:
                log("ffmpeg unerwartet beendet – Spiegelung wird neu aufgebaut")
                await self.stop_session()


async def uxplay_log(sp):
    """UxPlay starten und an seinen Meldungen erkennen, wann das iPhone verbunden ist."""
    name = os.environ.get("SPIEGEL_NAME", "Küche Fernsehen")
    port = os.environ.get("SPIEGEL_PORT", "7300")
    # eigene, feste Geräte-Adresse: sonst meldet sich UxPlay mit derselben Kennung wie
    # „Küche Ton“ (Shairport Sync) an, und das iPhone zeigt nur einen der beiden an
    mac = os.environ.get("SPIEGEL_MAC", "02:6b:75:65:63:68")
    w, h = GROESSE.lower().split("x")
    VIDEO_SINK = (f"queue ! videoscale add-borders=true ! "
                  f"video/x-raw,width={w},height={h},pixel-aspect-ratio=1/1 ! videorate ! "
                  f"video/x-raw,framerate=60/1 ! videoconvert ! video/x-raw,format=I420 ! "
                  f"x264enc tune=zerolatency speed-preset=superfast key-int-max=60 bitrate=6000 ! "
                  f"video/x-h264,profile=high ! h264parse config-interval=-1 ! mpegtsmux ! "
                  f"filesink location={VIDEO_FIFO} buffer-mode=unbuffered")
    cmd = ["uxplay", "-n", name, "-nh", "-p", port, "-nohold", "-d", "-m", mac,
           "-db", "-0.01:0",
           "-vs", "fakesink", "-reset", "5",
           # UxPlay dekodiert das Bild selbst (bewährt), skaliert, wandelt es in festes 30-fps-H.264
           # mit einem Schlüsselbild je Sekunde (60 fps) und schreibt es als MPEG-TS in die Pipe
           "-avdec", "-vsync", "-vs", VIDEO_SINK,
           "-artp", "! udpsink host=127.0.0.1 port=5610 sync=false"]
    while True:
        log(f"Starte Spiegel-Empfänger „{name}“")
        proc = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.PIPE,
                                                    stderr=asyncio.subprocess.STDOUT)
        async for raw in proc.stdout:
            line = raw.decode(errors="replace").rstrip()
            if "Open connections:" in line:
                try:
                    sp.connections = int(line.rsplit(":", 1)[1].strip())
                except ValueError:
                    pass
                dbg(line)
            elif ("connection request from" in line or "ERROR" in line or "***" in line
                  or "Initialized server" in line or "Using " in line or "using " in line
                  or "MAC" in line or "dnssd" in line.lower() or "register" in line.lower()):
                out("[UxPlay]", line)
            elif "AirPlay volume" in line:
                # Lautstärke vom iPhone: sofort an den Yamaha (Zone 2) melden statt den Ton zu dämpfen,
                # sonst würde jede Änderung erst nach der Bild-Verzögerung hörbar
                try:
                    pct = float(line.split("slider", 1)[1].split("%", 1)[0])
                    if "-144" in line:
                        pct = 0.0
                    mqtt_pub("lautstaerke", f"{pct / 100:.3f}", retain=False)
                    dbg(line)
                except Exception:
                    pass
            elif DEBUG:
                out("[UxPlay]", line)
        await proc.wait()
        log(f"UxPlay beendet (Code {proc.returncode}), Neustart in 5 s")
        sp.connections = 0
        await asyncio.sleep(5)


ANFRAGEN = [0]
SEGMENTE = [0]


def anfrage_log(text):
    ANFRAGEN[0] += 1
    if ANFRAGEN[0] <= 12 or ANFRAGEN[0] % 60 == 0:
        log(f"Apple TV holt {text} (Anfrage {ANFRAGEN[0]})")


async def http_server():
    async def playlist(request):
        anfrage_log(f"Liste von {request.remote}")
        try:
            with open(f"{HLS_DIR}/live.m3u8") as f:
                text = f.read()
        except FileNotFoundError:
            raise web.HTTPNotFound()
        # Einstieg wie bei Live-Sendungen üblich (3 Abschnitte vor dem Ende) – so lief es stabil und synchron
        return web.Response(text=text, content_type="application/vnd.apple.mpegurl",
                            headers={"Cache-Control": "no-cache"})

    async def segment(request):
        name = request.match_info["name"]
        if "/" in name or not name.endswith(".ts"):
            raise web.HTTPNotFound()
        path = f"{HLS_DIR}/{name}"
        if not os.path.exists(path):
            raise web.HTTPNotFound()
        SEGMENTE[0] += 1
        anfrage_log(name)
        return web.FileResponse(path, headers={"Content-Type": "video/mp2t", "Cache-Control": "no-cache"})

    app = web.Application()
    app.router.add_get("/live.m3u8", playlist)
    app.router.add_get("/{name}", segment)
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", HTTP_PORT).start()
    log(f"Videostrom-Server auf Port {HTTP_PORT}")


async def main():
    loop = asyncio.get_running_loop()
    sp = Spiegel(loop)
    mqtt_pub("status", "aus")
    await http_server()
    if not os.path.exists(VIDEO_FIFO):
        os.mkfifo(VIDEO_FIFO)
    threading.Thread(target=sp.video_reader, daemon=True).start()
    loop.create_task(sp.watchdog())
    await uxplay_log(sp)


if __name__ == "__main__":
    sys.stdout = open(os.devnull, "w")
    asyncio.run(main())
