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
import asyncio, json, struct, os, plistlib, shutil, signal, socket, statistics, subprocess, sys, time

from aiohttp import web
import pyatv
from pyatv.const import Protocol
from pyatv import exceptions as atv_exc
from pyatv.protocols.airplay import player as ap_player

HLS_DIR = "/tmp/hls"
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


def log(*a):
    print("[Spiegel]", *a, flush=True)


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
    e = atvs[0]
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


async def _warten(self):
    """Ersetzt pyatv's Warteschleife: Verbindung offen halten, Zustand und Position mitschreiben."""
    w = AKTUELL
    proto = self.stream_protocol
    zustand = None
    info_geloggt = False
    while w is not None and not w.stop.is_set():
        try:
            neu = proto.playbackState() if hasattr(proto, "playbackState") else None
        except Exception:
            neu = None
        if neu != zustand:
            log(f"Apple TV: {neu}")
            zustand = neu
            if neu == "stopped":
                break
        if w.info_ok is not False and hasattr(proto, "playbackInfo"):
            try:
                t_vor = now_ns()
                info = await asyncio.wait_for(proto.playbackInfo(), 2)
                t = (t_vor + now_ns()) // 2
                if not info_geloggt:
                    log("Abspiel-Info vom Apple TV:", str(info)[:600])
                    info_geloggt = True
                pos, rate = _finde_position(info)
                if pos is not None:
                    w.info_ok = True
                    w.positions.append((t, pos, rate if rate is not None else 1.0))
                    w.positions = w.positions[-20:]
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
        self.sps = None
        self.pps = None
        self.fu = None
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

    # ----- Bild-Empfang (RTP von UxPlay) -----
    def video_packet(self, data):
        """RTP (H.264, RFC 6184) entpacken und als Bytestrom an ffmpeg geben (Pipe: kein Paketverlust)."""
        self.last_video = time.monotonic()
        nals = self._depay(data)
        if not nals:
            return
        for nal in nals:
            t = nal[0] & 0x1f
            if t == 7:
                self.sps = nal
            elif t == 8:
                self.pps = nal
        if not self.active:
            self.start_session()
        out = b"".join(b"\x00\x00\x00\x01" + n for n in nals)
        if self.ffmpeg_ready and self.ffmpeg is not None:
            self._write(out)
        else:
            self.buffer.append(out)

    def _write(self, chunk):
        try:
            self.ffmpeg.stdin.write(chunk)
            self.ffmpeg.stdin.flush()
        except Exception as e:
            dbg("ffmpeg-Eingang:", e)

    def _depay(self, data):
        if len(data) < 13:
            return []
        cc = data[0] & 0x0f
        off = 12 + 4 * cc
        if data[0] & 0x10:
            if len(data) < off + 4:
                return []
            off += 4 + 4 * struct.unpack(">H", data[off + 2:off + 4])[0]
        pl = data[off:]
        if not pl:
            return []
        t = pl[0] & 0x1f
        if 1 <= t <= 23:
            return [bytes(pl)]
        if t == 24:                                   # STAP-A
            res, i = [], 1
            while i + 2 <= len(pl):
                n = struct.unpack(">H", pl[i:i + 2])[0]
                i += 2
                res.append(bytes(pl[i:i + n]))
                i += n
            return res
        if t == 28 and len(pl) > 2:                   # FU-A
            fu = pl[1]
            if fu & 0x80:                             # Anfang
                self.fu = bytearray([(pl[0] & 0xe0) | (fu & 0x1f)]) + pl[2:]
            elif self.fu is not None:
                self.fu += pl[2:]
            if fu & 0x40 and self.fu is not None:     # Ende
                nal, self.fu = bytes(self.fu), None
                return [nal]
        return []

    def start_session(self):
        ANFRAGEN[0] = 0
        self.active = True
        self.t0 = now_ns()
        self.buffer = []
        self.ffmpeg_ready = False
        self.delay = STANDARD_DELAY
        log("Spiegelung beginnt")
        mqtt_pub("status", "an")
        self._write_delay(self.delay)
        self.loop.create_task(self._session())

    async def _session(self):
        shutil.rmtree(HLS_DIR, ignore_errors=True)
        os.makedirs(HLS_DIR, exist_ok=True)
        w, h = GROESSE.lower().split("x")
        vf = (f"scale={w}:{h}:force_original_aspect_ratio=decrease,"
              f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,fps=30,format=yuv420p")
        cmd = ["ffmpeg", "-hide_banner", "-loglevel", "warning" if not DEBUG else "info",
               "-fflags", "+nobuffer+genpts", "-flags", "low_delay",
               # das iPhone schickt kaum echte Schlüsselbilder: alle Bilder ausgeben, nicht auf ein IDR warten
               "-flags2", "+showall", "-err_detect", "ignore_err", "-ec", "favor_inter+guess_mvs+deblock",
               "-use_wallclock_as_timestamps", "1",
               "-probesize", "200000", "-analyzeduration", "0",
               "-f", "h264", "-i", "pipe:0", "-an", "-vf", vf,
               "-c:v", "libx264", "-preset", "superfast", "-tune", "zerolatency",
               "-profile:v", "high", "-level", "4.1",
               "-b:v", "4500k", "-maxrate", "6000k", "-bufsize", "6000k",
               "-g", "30", "-keyint_min", "30", "-sc_threshold", "0",
               "-force_key_frames", "expr:gte(t,n_forced*1)",
               "-f", "hls", "-hls_time", "1", "-hls_list_size", "0",
               "-hls_playlist_type", "event",
               "-hls_flags", "independent_segments+temp_file",
               "-hls_segment_filename", f"{HLS_DIR}/s%05d.ts",
               f"{HLS_DIR}/live.m3u8"]
        self.ffmpeg = subprocess.Popen(cmd, stdin=subprocess.PIPE)
        vorspann = b""
        if self.sps and self.pps:
            vorspann = b"\x00\x00\x00\x01" + self.sps + b"\x00\x00\x00\x01" + self.pps
        self._write(vorspann + b"".join(self.buffer))
        self.buffer = []
        self.ffmpeg_ready = True

        # warten, bis zwei Abschnitte fertig sind
        gewartet = 0
        while self._segment_count() < 2:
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
        """Verzögerung des Bildes messen (Abspielposition vom Apple TV) und an den Ton weitergeben."""
        gemeldet = None
        while self.active:
            await asyncio.sleep(1.0)
            w = self.wiedergabe
            if w is None or not w.positions:
                continue
            werte = []
            for t, pos, rate in w.positions[-8:]:
                if rate > 0.5:
                    werte.append((t - self.t0) / 1e9 - pos)
            if len(werte) < 3:
                continue
            neu = statistics.median(werte)
            if abs(neu - self.delay) > 0.03:
                log(f"Bild läuft {neu:.3f} s hinterher – Ton wird angepasst (vorher {self.delay:.3f} s)")
                self.delay = neu
                self._write_delay(self.delay)
            if gemeldet is None or abs(gemeldet - self.delay) > 0.01:
                gemeldet = self.delay
                mqtt_pub("verzoegerung", f"{self.delay:.3f}")

    async def stop_session(self):
        global AKTUELL
        if not self.active:
            return
        self.active = False
        self.ffmpeg_ready = False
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


class VideoIn(asyncio.DatagramProtocol):
    def __init__(self, sp):
        self.sp = sp

    def datagram_received(self, data, addr):
        self.sp.video_packet(data)


async def uxplay_log(sp):
    """UxPlay starten und an seinen Meldungen erkennen, wann das iPhone verbunden ist."""
    name = os.environ.get("SPIEGEL_NAME", "Küche Fernsehen")
    port = os.environ.get("SPIEGEL_PORT", "7300")
    # eigene, feste Geräte-Adresse: sonst meldet sich UxPlay mit derselben Kennung wie
    # „Küche Ton“ (Shairport Sync) an, und das iPhone zeigt nur einen der beiden an
    mac = os.environ.get("SPIEGEL_MAC", "02:6b:75:65:63:68")
    cmd = ["uxplay", "-n", name, "-nh", "-p", port, "-nohold", "-d", "-m", mac,
           "-vs", "fakesink", "-reset", "5",
           "-vrtp", f"config-interval=-1 ! udpsink host=127.0.0.1 port={VIDEO_IN} sync=false",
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
                print("[UxPlay]", line, flush=True)
            elif DEBUG:
                print("[UxPlay]", line, flush=True)
        await proc.wait()
        log(f"UxPlay beendet (Code {proc.returncode}), Neustart in 5 s")
        sp.connections = 0
        await asyncio.sleep(5)


ANFRAGEN = [0]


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
        # immer am Anfang beginnen: dann ist Position 0 = erstes Bild vom iPhone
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
    vsock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    vsock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 8 * 1024 * 1024)
    vsock.bind(("127.0.0.1", VIDEO_IN))
    await loop.create_datagram_endpoint(lambda: VideoIn(sp), sock=vsock)
    loop.create_task(sp.watchdog())
    await uxplay_log(sp)


if __name__ == "__main__":
    asyncio.run(main())
