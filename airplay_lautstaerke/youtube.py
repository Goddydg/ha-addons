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
import asyncio, json, os, shutil, signal, socket, struct, subprocess, sys, threading, time

from aiohttp import web
import pyatv
from pyatv.const import Protocol
from pyatv.protocols.airplay import player as ap_player

HLS_DIR = "/tmp/youtube"
INFO_JSON = "/tmp/youtube_info.json"
CACHE_DIR = "/data/yt-dlp-cache"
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
            "js_runtimes": {"node": {}}, "skip_download": True, "cachedir": CACHE_DIR}
    # bei wiederholtem Versuch andere YouTube-Zugänge nehmen (403 kommt je nach Zugang mal vor)
    # nach einem 403 zuerst mit frischen Adressen über denselben Zugang (klappt meist, bleibt in Full HD),
    # erst danach andere Zugänge – der letzte liefert oft nur noch 360p
    clients = [None, None, None, None, ["web_safari", "mweb"], ["ios", "tv_simply"]]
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
    return info.get("title") or url, quellen, teile


def frische_adresse(url, fid, versuch=0):
    """Neue Download-Adresse für genau dieses Format (gleiche Datei, gleiche Bytes) holen."""
    import yt_dlp
    opts = {"format": fid, "quiet": True, "no_warnings": True, "noplaylist": True,
            "js_runtimes": {"node": {}}, "skip_download": True, "cachedir": CACHE_DIR}
    clients = [None, None, ["web_safari", "mweb"], ["ios", "tv_simply"]]
    c = clients[versuch % len(clients)]
    if c:
        opts["extractor_args"] = {"youtube": {"player_client": c}}
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=False)
    if info.get("_type") == "playlist" and info.get("entries"):
        info = next(e for e in info["entries"] if e)
    teile = info.get("requested_formats") or [info]
    for f in teile:
        if str(f.get("format_id")) == str(fid):
            return f
    return None


def _clen(fmt):
    """Dateigröße eines Formats: aus yt-dlp oder aus dem clen-Parameter der Adresse."""
    if fmt.get("filesize"):
        return int(fmt["filesize"])
    from urllib.parse import urlparse, parse_qs
    try:
        return int(parse_qs(urlparse(fmt.get("url", "")).query)["clen"][0])
    except Exception:
        return None


class Lader(threading.Thread):
    """Lädt ein Format (Bild oder Ton) in 10-MB-Stücken und schreibt es lückenlos in eine Pipe zu ffmpeg.
    Bricht die Verbindung ab oder sperrt YouTube die Adresse (403), holt er frische Adressen und
    macht genau an der Abbruchstelle weiter – ffmpeg und der Apple TV merken davon nichts."""
    STUECK = 10 * 1024 * 1024
    MAX_FEHLER = 12

    def __init__(self, seiten_url, fmt, fd, art):
        super().__init__(daemon=True)
        self.seiten_url = seiten_url
        self.fid = str(fmt.get("format_id"))
        self.adresse = fmt["url"]
        self.kopf = dict(fmt.get("http_headers") or {})
        self.gesamt = _clen(fmt)
        self.fd = fd
        self.art = art
        self.frei_ab = float(fmt.get("available_at") or 0)
        self.pos = 0
        self.stop = threading.Event()
        self.fertig = False
        self.aufgegeben = False

    def _mb(self, n):
        return f"{n / 1048576:.0f} MB"

    def _stand(self):
        if self.gesamt:
            return f"{self._mb(self.pos)} von {self._mb(self.gesamt)} ({100 * self.pos / self.gesamt:.0f} %)"
        return self._mb(self.pos)

    def _erneuern(self, versuch):
        try:
            neu = frische_adresse(self.seiten_url, self.fid, versuch)
        except Exception as e:
            log(f"Download {self.art}: neue Adresse fehlgeschlagen: {str(e)[:150]}")
            return False
        if neu is None or not neu.get("url"):
            log(f"Download {self.art}: Format {self.fid} nicht mehr angeboten")
            return False
        g = _clen(neu)
        if self.gesamt and g and g != self.gesamt:
            log(f"Download {self.art}: neue Adresse hat andere Dateigröße ({g} statt {self.gesamt}) – nicht nutzbar")
            return False
        self.adresse = neu["url"]
        self.kopf = dict(neu.get("http_headers") or {})
        self.frei_ab = float(neu.get("available_at") or 0)
        log(f"Download {self.art}: frische Adresse geholt, weiter ab {self._stand()}")
        return True

    def run(self):
        import urllib.request, urllib.error
        t0 = time.monotonic()
        fehler = 0
        erneuert = 0
        try:
            out = os.fdopen(self.fd, "wb", buffering=0)
        except Exception:
            return
        try:
            while not self.stop.is_set():
                if self.gesamt and self.pos >= self.gesamt:
                    break
                ende = self.pos + self.STUECK - 1
                if self.gesamt:
                    ende = min(ende, self.gesamt - 1)
                # YouTube gibt frische Adressen erst nach ein paar Sekunden frei, vorher kommt HTTP 403
                warten = self.frei_ab - time.time()
                self.frei_ab = 0
                if warten > 0:
                    warten = min(warten + 0.3, 30)
                    log(f"Download {self.art}: YouTube gibt die Adresse in {warten:.1f} s frei")
                    if self.stop.wait(warten):
                        return
                try:
                    req = urllib.request.Request(self.adresse,
                                                 headers={**self.kopf, "Range": f"bytes={self.pos}-{ende}"})
                    with urllib.request.urlopen(req, timeout=20) as r:
                        if r.status == 200 and self.pos > 0:
                            raise IOError("Server ignoriert die Bereichsanfrage")
                        if self.gesamt is None:
                            cr = r.headers.get("Content-Range", "")
                            if "/" in cr and cr.rsplit("/", 1)[1].isdigit():
                                self.gesamt = int(cr.rsplit("/", 1)[1])
                        bekommen = 0
                        while not self.stop.is_set():
                            b = r.read(262144)
                            if not b:
                                break
                            out.write(b)
                            self.pos += len(b)
                            bekommen += len(b)
                    if bekommen == 0:
                        if self.gesamt is None:
                            break          # Größe unbekannt und nichts mehr gekommen = Ende
                        raise IOError("leere Antwort")
                    fehler = 0
                except (BrokenPipeError, ValueError):
                    return                 # ffmpeg ist beendet (Video gestoppt)
                except Exception as e:
                    if self.stop.is_set():
                        return
                    fehler += 1
                    code = getattr(e, "code", None)
                    grund = f"HTTP {code}" if code else (str(e)[:120] or type(e).__name__)
                    log(f"Download {self.art} abgebrochen bei {self._stand()}: {grund} – Versuch {fehler}")
                    if fehler > self.MAX_FEHLER:
                        self.aufgegeben = True
                        log(f"Download {self.art}: aufgegeben bei {self._stand()}")
                        return
                    time.sleep(min(2 * fehler, 10))
                    # gesperrte/abgelaufene Adresse sofort erneuern, sonst ab dem zweiten Fehler
                    if code in (403, 404, 410) or fehler >= 2:
                        self._erneuern(erneuert)
                        erneuert += 1
            if not self.stop.is_set():
                self.fertig = True
                log(f"Download {self.art} fertig: {self._mb(self.pos)} in {time.monotonic() - t0:.0f} s")
        finally:
            try:
                out.close()
            except Exception:
                pass


# ---------- Wiedergabe auf dem Apple TV ----------
class Lauf:
    def __init__(self):
        self.stop = asyncio.Event()
        self.segmente_geholt = 0
        self.proto = None
        self.position = None        # zuletzt gemeldete Abspielposition (s)
        self.haenger = False        # Bild steht, obwohl weiter Video da ist → selbst neu ansetzen
        self.liste_bis = 0.0        # bis zu dieser Stelle (s) kennt der Apple TV das Video
        self.liste_ganz = False     # Apple TV hat die vollständige Liste bekommen
        self.liste_zeit = 0.0       # wann er die Liste zuletzt geholt hat
        self.letztes_segment = ""
        self.unterbrochen = False   # per „unterbrechen“ beendet → zum Weiterschauen bereithalten


AKTUELL = None
KOPPLUNG = None


async def position_holen(proto):
    """Aktuelle Abspielposition (s) vom Apple TV, oder None."""
    try:
        info = await asyncio.wait_for(proto.playbackInfo(), 1.5)
    except Exception:
        return None
    inner = info.get("info", info) if isinstance(info, dict) else {}
    datum = inner.get("estimatedDate") if isinstance(inner, dict) else None
    start = _startdatum()
    if datum is not None and start is not None and hasattr(datum, "timestamp"):
        import datetime as _dt
        if datum.tzinfo is None:
            datum = datum.replace(tzinfo=_dt.timezone.utc)
        p = datum.timestamp() - start
        if p >= -1.0:
            return max(p, 0.0)
    pos, _ = _finde_position(info)
    return pos


def liste_info(text):
    """(Länge in s, vollständig?) einer HLS-Liste."""
    laenge = 0.0
    for l in text.splitlines():
        if l.startswith("#EXTINF:"):
            try:
                laenge += float(l[8:].split(",")[0])
            except ValueError:
                pass
    return laenge, "#EXT-X-ENDLIST" in text


def liste_aufbereiten(text, start_pos):
    """Startstelle eintragen und die Abschnitts-Höchstdauer festschreiben.
    ffmpeg erhöht TARGETDURATION, während das Video noch lädt – laut HLS-Regeln darf sie sich nie ändern."""
    zeilen = []
    for l in text.splitlines():
        if l.startswith("#EXT-X-TARGETDURATION:"):
            l = f"#EXT-X-TARGETDURATION:{max(ZIELDAUER, int(l.split(':', 1)[1]))}"
        zeilen.append(l)
        # von vorne beginnen, nicht am „Live“-Ende des noch wachsenden Stroms;
        # beim Weiterschauen an der gemerkten Stelle
        if l == "#EXTM3U" and "#EXT-X-START" not in text:
            zeilen.append(f"#EXT-X-START:TIME-OFFSET={start_pos:.1f},PRECISE=YES")
    return "\n".join(zeilen) + "\n"


def liste_lesen():
    try:
        with open(f"{HLS_DIR}/live.m3u8") as f:
            return f.read()
    except OSError:
        return ""


def zeit_text(s):
    s = int(max(s, 0))
    return f"{s // 3600}:{s % 3600 // 60:02d}:{s % 60:02d}" if s >= 3600 else f"{s // 60}:{s % 60:02d}"


async def _warten(self):
    """Verbindung zum Apple TV offen halten, bis er die Wiedergabe beendet."""
    w = AKTUELL
    proto = self.stream_protocol
    if w is not None:
        w.proto = proto
    zustand = None
    beginn = time.monotonic()
    gespielt = False
    letzte_abfrage = 0.0
    steht_seit = None               # seit wann das Bild beim Nachladen steht
    steht_pos = None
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
            if time.monotonic() - letzte_abfrage > 2:
                letzte_abfrage = time.monotonic()
                p = await position_holen(proto)
                if p is not None:
                    w.position = p
        if neu == "loading" and gespielt:
            if time.monotonic() - letzte_abfrage > 1:
                letzte_abfrage = time.monotonic()
                p = await position_holen(proto)
                if p is not None:
                    if steht_pos is None or abs(p - steht_pos) > 0.3:
                        steht_pos, steht_seit = p, time.monotonic()
                    w.position = p
            if steht_seit is None:
                steht_seit = time.monotonic()
            pos = w.position
            if pos is not None and time.monotonic() - steht_seit > (HAENGER_NEU if not w.liste_ganz else HAENGER_NEU_GANZ):
                da, ganz = liste_info(liste_lesen())
                # nur wenn wirklich noch Video da ist (sonst lädt der Download noch oder es ist zu Ende)
                if da - pos > (3 if ganz else 15):
                    log(f"Bild steht bei {zeit_text(pos)}, geladen bis {zeit_text(da)}. Apple TV kennt die Liste bis "
                        f"{zeit_text(w.liste_bis)}{' (vollständig)' if w.liste_ganz else ''}, zuletzt geholt vor "
                        f"{time.monotonic() - w.liste_zeit:.0f} s, letzter Abschnitt {w.letztes_segment} – setze neu an")
                    w.haenger = True
                    break
        else:
            steht_seit = steht_pos = None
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



# ---------- Eigener Ton für die Küche ----------
TON_DATEI = f"{HLS_DIR}/ton.raw"
TON_PORT = 5612
TON_RATE = 44100
TON_BYTES = 4                       # S16_LE Stereo
VERSATZ_DATEI = "/data/youtube_versatz"
BEREIT_MIN = 10                     # so lange bleibt ein vorzeitig beendetes Video zum Weiterschauen bereit
VORLAUF = 2.5                       # so viele Sekunden Ton liegen beim Sender bereit
VOLL_LADEN = 40                     # so lange höchstens auf das vollständig geladene Video warten (s)
ZIELDAUER = 10                      # feste TARGETDURATION der HLS-Liste (s)
HAENGER_TON = 1.5                   # steht das Bild so lange, hält auch der Ton an
HAENGER_NEU = 8.0                   # steht es so lange, obwohl weiter Video da ist: neu ansetzen
HAENGER_NEU_GANZ = 4.0              # … wenn der Apple TV die ganze Liste kennt (dann kommt von allein nichts mehr)
START_VORLAUF = 0.85                # frühester hörbarer Einsatz nach Play (Puffer des Yamaha)


def now_ns():
    return time.clock_gettime_ns(time.CLOCK_MONOTONIC_RAW)


def _startdatum():
    """Programmzeit des ersten Abschnitts (EXT-X-PROGRAM-DATE-TIME) als UTC-Zeitstempel."""
    import datetime as _dt
    try:
        with open(f"{HLS_DIR}/live.m3u8") as f:
            for line in f:
                if line.startswith("#EXT-X-PROGRAM-DATE-TIME:"):
                    d = _dt.datetime.fromisoformat(line.split(":", 1)[1].strip().replace("Z", "+00:00"))
                    if d.tzinfo is None:
                        d = d.replace(tzinfo=_dt.timezone.utc)
                    return d.timestamp()
    except Exception:
        pass
    return None


def _finde_position(obj):
    pos = rate = None
    if isinstance(obj, dict):
        for k, v in obj.items():
            kl = str(k).lower()
            if kl in ("position", "currenttime", "elapsedtime", "position-seconds") and isinstance(v, (int, float)):
                pos = float(v)
            elif kl in ("position", "currenttime") and isinstance(v, dict) and {"value", "timescale"} <= set(v):
                try:
                    if float(v["timescale"]) > 0:
                        pos = float(v["value"]) / float(v["timescale"])
                except Exception:
                    pass
            elif kl == "rate" and isinstance(v, (int, float)):
                rate = float(v)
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


class TonSync:
    """Spielt den YouTube-Ton selbst zum Yamaha (über raop_sender) – passend zur Position des Apple TV.

    Pause/Play meldet der Apple TV sofort (Ereigniskanal); die Position wird regelmäßig abgefragt.
    Anker = Zeitpunkt (ns), zu dem Position 0 auf dem Bildschirm wäre."""

    def __init__(self, lauf):
        self.lauf = lauf
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.anker = None
        self.naechste = None         # nächste zu sendende Position (Frames)
        self.abw = []                # letzte Abweichungen vom Anker (ns)
        self.info_gelogged = False
        self.start = None            # Programmzeit des ersten Abschnitts
        self.je_angelegt = False
        self.proben = []             # (Zeit ns, Position s) seit dem letzten Neuansatz
        self.vorlaeufig = False      # Ton läuft auf Schätzung (Apple TV meldet noch stehende Position)
        self.play_ns = None          # Zeitpunkt des letzten Play
        self.steht_seit = None       # Rate 0 beim Nachladen: Bild steht

    def _send(self, data):
        try:
            self.sock.sendto(data, ("127.0.0.1", TON_PORT))
        except OSError:
            pass

    def verwerfen(self, grund):
        if self.anker is not None:
            log(f"Ton angehalten ({grund})")
        self.anker = None
        self.naechste = None
        self.abw = []
        self.proben = []
        self.vorlaeufig = False
        self._send(b"F")

    def laeuft_gleichmaessig(self):
        """True, wenn die letzten zwei Positionen im normalen Tempo vorangehen.
        (Nach Play meldet der Apple TV noch kurz die stehende Position.)"""
        if len(self.proben) < 2:
            return False
        (t1, p1), (t2, p2) = self.proben[-2:]
        dt = (t2 - t1) / 1e9
        return dt >= 0.08 and p2 > p1 and abs((p2 - p1) - dt) < 0.03

    def versatz_ns(self):
        try:
            with open(VERSATZ_DATEI) as f:
                return int(float(f.read().strip().replace(",", ".")) * 1e9)
        except Exception:
            return 0

    async def probe(self, proto):
        """Position vom Apple TV: (Zeitpunkt ns, Position s, Rate, Zustand) oder None."""
        try:
            t0 = now_ns()
            info = await asyncio.wait_for(proto.playbackInfo(), 1.5)
            t1 = now_ns()
            t = (t0 + t1) // 2
        except Exception:
            return None
        if t1 - t0 > 150_000_000:
            return None                  # zu langsame Antwort – Zeitpunkt zu ungenau
        if not self.info_gelogged:
            log("Abspiel-Info vom Apple TV:", str(info)[:1500])
            self.info_gelogged = True
        inner = info.get("info", info) if isinstance(info, dict) else {}
        pos, rate = _finde_position(info)
        roh = inner.get("position")
        if not getattr(self, "pos_gelogged", False) and isinstance(roh, dict) and roh.get("value"):
            self.pos_gelogged = True
            log(f"Position vom Apple TV: {roh}")
            if roh.get("timescale") == 1:
                log("Achtung: Apple TV meldet die Position nur in ganzen Sekunden")
        # genauer: Programmzeit des gerade gezeigten Bildes gegen die Programmzeit des ersten Abschnitts
        datum = inner.get("estimatedDate")
        if self.start is None:
            self.start = _startdatum()
        if datum is not None and self.start is not None and hasattr(datum, "timestamp"):
            import datetime as _dt
            if datum.tzinfo is None:
                datum = datum.replace(tzinfo=_dt.timezone.utc)
            p2 = datum.timestamp() - self.start
            if p2 >= -1.0:
                pos = max(p2, 0.0)
        if pos is None:
            return None
        return t, pos, (rate if rate is not None else 1.0), inner.get("playbackState")

    def anlegen(self, t, pos, vorlaeufig=False):
        self.vorlaeufig = vorlaeufig
        self.anker = t - int(pos * 1e9)
        self.abw = []
        # erster Ton so früh wie möglich, aber mit genug Vorlauf für den Yamaha
        start = (now_ns() + int(START_VORLAUF * 1e9) - self.anker) / 1e9
        self.naechste = max(0, int(start * TON_RATE))
        if not self.je_angelegt:
            self._send(b"A")             # ab jetzt hat der eigene Ton Vorrang
        self.je_angelegt = True
        log(f"Ton läuft ab {pos:.2f} s" + (" (geschätzt)" if vorlaeufig else ""))

    def fuettern(self):
        if self.anker is None:
            return
        try:
            groesse = os.path.getsize(TON_DATEI)
        except OSError:
            return
        versatz = 0     # wird im Sender angewendet
        bis = int(((now_ns() + int(VORLAUF * 1e9)) - self.anker) / 1e9 * TON_RATE)
        with open(TON_DATEI, "rb") as f:
            while self.naechste < bis:
                n = min(1024, bis - self.naechste)
                f.seek(self.naechste * TON_BYTES)
                pcm = f.read(n * TON_BYTES)
                if len(pcm) < TON_BYTES:
                    rest = (self.anker + self.naechste * 1_000_000_000 // TON_RATE - now_ns()) / 1e9
                    if rest < 1.0 and time.monotonic() - getattr(self, "leer_gemeldet", 0) > 10:
                        self.leer_gemeldet = time.monotonic()
                        log(f"Ton noch nicht geladen – Vorrat nur {rest:.2f} s")
                    return                       # noch nicht geladen
                n = len(pcm) // TON_BYTES
                play = self.anker + self.naechste * 1_000_000_000 // TON_RATE + versatz
                self._send(b"P" + struct.pack("=Q", play) + pcm[:n * TON_BYTES])
                self.naechste += n

    async def futter_schleife(self):
        """Hält den Sender unabhängig von der Positionsabfrage (die bis zu 1,5 s dauern kann) gefüllt."""
        w = self.lauf
        while not w.stop.is_set():
            try:
                self.fuettern()
            except Exception as e:
                log("Ton füttern:", repr(e)[:150])
            try:
                await asyncio.wait_for(w.stop.wait(), 0.02)
            except asyncio.TimeoutError:
                pass

    async def laufen(self):
        futter = asyncio.get_running_loop().create_task(self.futter_schleife())
        try:
            await self._laufen()
        finally:
            futter.cancel()

    async def _laufen(self):
        w = self.lauf
        letzter_zustand = None
        letzte_probe = 0.0
        letztes_lebenszeichen = 0.0
        while not w.stop.is_set():
            jetzt = time.monotonic()
            # erst wenn die eigene Tonausgabe einmal geklappt hat, den Ton des Apple TV abschalten
            # (sonst bleibt wenigstens der bisherige Weg über den Apple TV hörbar)
            if self.je_angelegt and jetzt - letztes_lebenszeichen > 0.5:
                self._send(b"A")
                letztes_lebenszeichen = jetzt
            proto = w.proto
            zustand = None
            if proto is not None:
                try:
                    zustand = proto.playbackState()
                except Exception:
                    zustand = None
            if zustand != letzter_zustand:
                # "loading" kommt auch beim normalen Nachladen – dann läuft der Ton weiter
                if zustand not in ("playing", "loading"):
                    self.verwerfen(zustand or "unbekannt")
                letzte_probe = 0.0               # sofort neue Position holen
                self.proben = []
                self.steht_seit = None
                if zustand == "playing" and letzter_zustand != "loading":
                    self.play_ns = now_ns()
                letzter_zustand = zustand
            if proto is not None and (zustand == "playing" or (zustand == "loading" and self.anker is not None)):
                abstand = 0.1 if self.anker is None or len(self.abw) < 3 else 0.5
                if jetzt - letzte_probe > abstand:
                    letzte_probe = jetzt
                    p = await self.probe(proto)
                    if p is not None:
                        t, pos, rate, st = p
                        if zustand == "loading" and rate == 0.0:
                            self.steht_seit = self.steht_seit or jetzt
                            if jetzt - self.steht_seit > HAENGER_TON:
                                self.verwerfen("Bild steht")
                        else:
                            self.steht_seit = None
                        if abs(rate - 1.0) > 0.01:
                            if rate != 0.0 or zustand == "playing":
                                self.verwerfen(f"Rate {rate}")
                        elif self.anker is None:
                            self.proben = (self.proben + [(t, pos)])[-4:]
                            if zustand == "playing" and self.laeuft_gleichmaessig():
                                self.anlegen(t, pos)
                            elif (zustand == "playing" and self.play_ns is not None
                                  and now_ns() - self.play_ns > 300_000_000):
                                # Apple TV meldet nach Play noch die stehende Position, das Bild läuft aber
                                # schon: Ton sofort ab der Pausenstelle, später einmal genau nachziehen
                                self.anlegen(self.play_ns + 200_000_000, self.proben[0][1], vorlaeufig=True)
                        elif self.vorlaeufig:
                            self.proben = (self.proben + [(t, pos)])[-4:]
                            if self.laeuft_gleichmaessig():
                                d = (t - int(pos * 1e9)) - self.anker
                                if abs(d) > 40_000_000:
                                    log(f"Ton genau ausgerichtet ({d / 1e6:+.0f} ms)")
                                    self.verwerfen("ausrichten")
                                    self.anlegen(t, pos)
                                else:
                                    self.vorlaeufig = False
                        else:
                            d = (t - int(pos * 1e9)) - self.anker
                            self.abw = (self.abw + [d])[-5:]
                            if abs(d) > 1_000_000_000:           # gespult
                                self.verwerfen("gespult")
                            elif len(self.abw) >= 3:
                                mitte = sorted(self.abw[-3:])[1]
                                if abs(mitte) > 60_000_000:      # Bild ist davongelaufen/zurückgefallen
                                    log(f"Ton nachgezogen ({mitte / 1e6:+.0f} ms)")
                                    self.verwerfen("nachziehen")
            try:
                await asyncio.wait_for(w.stop.wait(), 0.02)
            except asyncio.TimeoutError:
                pass
        self._send(b"F")


class Player:
    def __init__(self, loop):
        self.loop = loop
        self.ffmpeg = None
        self.task = None
        self.lauf = None
        self.atv = None
        self.lader = []
        self.ton = None
        self.start_pos = 0.0
        self.fortsetzen_ev = None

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

    async def _laden(self, url, versuch, eigener_ton=False):
        """Adressen holen und Videostrom bauen. True = bereit, False = nochmal versuchen, None = aufgeben."""
        try:
            t0 = time.monotonic()
            titel, quellen, teile = await self.loop.run_in_executor(None, hole_adressen, url, versuch)
            log(f"Adressen geholt in {time.monotonic() - t0:.1f} s")
        except Exception as e:
            msg = str(e).replace("\n", " ")[:180]
            log("yt-dlp:", msg)
            if versuch < 5:
                return False
            status(f"Fehler: Video nicht abrufbar ({msg})")
            return None
        pub(f"{TOPIC}/youtube/titel", titel[:250])

        shutil.rmtree(HLS_DIR, ignore_errors=True)
        os.makedirs(HLS_DIR, exist_ok=True)
        # Bild und Ton werden in 10-MB-Stücken geladen und in Pipes geschrieben, aus denen ffmpeg den
        # HLS-Strom baut. Eigener Lader mit Wächter: bricht der Download mittendrin ab (Verbindung weg,
        # Adresse gesperrt), holt er frische Adressen und macht an der Abbruchstelle weiter.
        # Nur bei Formaten, die nicht als einfache Datei kommen, lädt wie bisher yt-dlp selbst.
        self.lader = []
        cmd = ["ffmpeg", "-hide_banner", "-loglevel", "info" if DEBUG else "error", "-nostdin"]
        lesen = []
        for i, fid in enumerate(quellen):
            fmt = teile[i] if i < len(teile) else {}
            art = "Bild" if i == 0 and len(quellen) > 1 else ("Ton" if len(quellen) > 1 else "Video")
            r, w = os.pipe()
            if fmt.get("url") and str(fmt.get("protocol", "https")) in ("https", "http"):
                ld = Lader(url, fmt, w, art)
                ld.start()
                self.lader.append(ld)
            else:
                log(f"Download {art}: Format {fid} ({fmt.get('protocol')}) über yt-dlp")
                self.lader.append(subprocess.Popen(
                    ["/opt/venv/bin/yt-dlp", "--load-info-json", INFO_JSON, "-f", fid, "-o", "-",
                     "--quiet", "--no-warnings", "--js-runtimes", "node", "--cache-dir", CACHE_DIR,
                     "--http-chunk-size", "10M", "--retries", "10", "--fragment-retries", "10"],
                    stdin=subprocess.DEVNULL, stdout=w))
                os.close(w)
            lesen.append(r)
            cmd += ["-i", f"pipe:{r}"]
        if len(quellen) > 1:
            cmd += ["-map", "0:v:0", "-map", "1:a:0"]
        cmd += ["-c", "copy", "-f", "hls", "-hls_time", "2", "-hls_list_size", "0",
                "-hls_playlist_type", "event", "-hls_flags", "independent_segments+temp_file",
                "-hls_segment_filename", f"{HLS_DIR}/s%05d.ts", f"{HLS_DIR}/live.m3u8"]
        if eigener_ton:
            # Ton zusätzlich entpackt ablegen – den spielt die App selbst zum Yamaha
            cmd += ["-map", f"{1 if len(quellen) > 1 else 0}:a:0", "-vn", "-c:a", "pcm_s16le",
                    "-ac", "2", "-ar", str(TON_RATE), "-f", "s16le", TON_DATEI]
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
        # Erst starten, wenn das Video ganz geladen ist: Bekommt der Apple TV eine noch wachsende Liste, lädt er
        # nur den ersten Puffer (gut 3 Min.) und holt danach nichts mehr – das Bild bleibt dort stehen.
        # Nur bei sehr langem Laden geht es vorher los; dann greift bei Bedarf der Bild-Wächter.
        while time.monotonic() - beginn < VOLL_LADEN and self.ffmpeg.poll() is None:
            if liste_info(liste_lesen())[1]:
                break
            await asyncio.sleep(0.1)
        laenge, ganz = liste_info(liste_lesen())
        log(f"Geladen: {zeit_text(laenge)}" + (" (vollständig)" if ganz else " – lädt beim Abspielen weiter"))
        return True

    async def _ablauf(self, url, ziel="kueche"):
        global AKTUELL
        try:
            status("lädt")
            pub(f"{TOPIC}/youtube/titel", "–")
            beginn = time.monotonic()
            suche = self.loop.create_task(self.suche(ziel))     # Fernseher schon mal suchen
            for versuch in range(6):
                ok = await self._laden(url, versuch, _norm(ziel) == "kueche")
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
            log(f"{self.segmente()} Abschnitte bereit nach {time.monotonic() - beginn:.1f} s")

            try:
                info, conf = await suche
            except Exception:
                info, conf = None, None
            try:
                with open(INFO_JSON) as fh:
                    dauer = float(json.load(fh).get("duration") or 0)
            except Exception:
                dauer = 0.0
            self.start_pos = 0.0
            neu_angesetzt = 0
            haenger_pos = None
            while True:
                if conf is None:
                    info, conf = await self.suche(ziel)
                if conf is None:
                    return
                await self._abspielen(info, conf, ziel)
                log("Wiedergabe auf dem Apple TV beendet")
                # Mittendrin beendet (z. B. aus Versehen „Zurück“ gedrückt)? Dann Video bereithalten.
                lauf = self.lauf
                pos = lauf.position if lauf is not None else None
                if lauf is not None and lauf.haenger and not lauf.stop.is_set() and pos is not None:
                    # höchstens dreimal an derselben Stelle, danach wie „vorzeitig beendet“ behandeln
                    neu_angesetzt = neu_angesetzt + 1 if haenger_pos is not None and abs(pos - haenger_pos) < 20 else 1
                    haenger_pos = pos
                    if neu_angesetzt <= 3:
                        await self._verbindung_trennen()
                        self.start_pos = max(pos - 2, 0.0)
                        log(f"Neu ansetzen ab {zeit_text(self.start_pos)} (Versuch {neu_angesetzt})")
                        status("lädt")
                        conf = None
                        await asyncio.sleep(0.3)
                        continue
                if (lauf is None or (lauf.stop.is_set() and not lauf.unterbrochen) or pos is None
                        or pos < 20 or (dauer and pos > dauer - 20)):
                    break
                await self._verbindung_trennen()
                conf = None
                titel = ""
                try:
                    with open(INFO_JSON) as fh:
                        titel = json.load(fh).get("title") or ""
                except Exception:
                    pass
                log(f"Vorzeitig beendet bei {zeit_text(pos)} – Video bleibt {BEREIT_MIN} Min. zum Weiterschauen bereit")
                status(f"beendet bei {zeit_text(pos)}")
                pub(f"{TOPIC}/youtube/unterbrochen", json.dumps(
                    {"position": round(pos), "zeit": zeit_text(pos), "titel": titel, "ziel": _norm(ziel)},
                    ensure_ascii=False), retain=False)
                self.fortsetzen_ev = asyncio.Event()
                try:
                    await asyncio.wait_for(self.fortsetzen_ev.wait(), BEREIT_MIN * 60)
                except asyncio.TimeoutError:
                    log("Nicht weitergeschaut – Video wird verworfen")
                    break
                finally:
                    self.fortsetzen_ev = None
                self.start_pos = max(pos - 6, 0.0)   # ein paar Sekunden zurück (Apple TV lief nach „Zurück“ kurz unsichtbar weiter)
                log(f"Weiterschauen ab {zeit_text(self.start_pos)}")
                status("lädt")
        except asyncio.CancelledError:
            pass
        except Exception as e:
            log("Fehler:", repr(e))
            status(f"Fehler: {repr(e)[:180]}")
            await self._aufraeumen()
            return
        await self._aufraeumen()
        status("aus")

    async def _abspielen(self, info, conf, ziel):
        global AKTUELL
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
        if _norm(ziel) == "kueche":
            self.ton = self.loop.create_task(TonSync(self.lauf).laufen())
        status("läuft" if _norm(ziel) == "kueche" else f"läuft ({info['name']})")
        log(f"Video an {info['name']} ({host}): http://{ip}:{HTTP_PORT}/live.m3u8"
            + (f" ab {zeit_text(self.start_pos)}" if self.start_pos else ""))
        await self.atv.stream.play_url(f"http://{ip}:{HTTP_PORT}/live.m3u8")

    async def _verbindung_trennen(self):
        """Nur die Verbindung zum Apple TV und den Ton beenden – Videostrom und Download laufen weiter."""
        global AKTUELL
        if self.lauf is not None:
            self.lauf.stop.set()
        if self.ton is not None:
            try:
                await asyncio.wait_for(self.ton, 2)
            except Exception:
                self.ton.cancel()
            self.ton = None
        if self.atv is not None:
            try:
                self.atv.close()
            except Exception:
                pass
            self.atv = None
        AKTUELL = None
        self.lauf = None

    def unterbrechen(self):
        """Wiedergabe beenden, Video aber zum Weiterschauen bereithalten (z. B. nach „Zurück“)."""
        if self.lauf is None:
            return False
        self.lauf.unterbrochen = True
        self.lauf.stop.set()          # beendet das Warten in play_url → Verbindung zum Apple TV wird geschlossen
        return True

    def fortsetzen(self):
        if self.fortsetzen_ev is None:
            log("Weiterschauen: kein unterbrochenes Video bereit")
            return False
        self.fortsetzen_ev.set()
        return True

    async def _aufraeumen(self):
        global AKTUELL
        if self.lauf is not None:
            self.lauf.stop.set()
        if self.ton is not None:
            try:
                await asyncio.wait_for(self.ton, 2)
            except Exception:
                self.ton.cancel()
            self.ton = None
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
            if isinstance(p, Lader):
                p.stop.set()
            elif p.poll() is None:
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
        text = liste_lesen()
        if not text:
            raise web.HTTPNotFound()
        if player.lauf is not None:
            player.lauf.liste_bis, player.lauf.liste_ganz = liste_info(text)
            player.lauf.liste_zeit = time.monotonic()
        text = liste_aufbereiten(text, player.start_pos)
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
            player.lauf.letztes_segment = name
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
            "-t", f"{TOPIC}/youtube/koppeln", "-t", f"{TOPIC}/youtube/code", "-t", f"{TOPIC}/youtube/fortsetzen", "-t", f"{TOPIC}/youtube/unterbrechen",
            "-t", f"{TOPIC}/youtube/versatz/set", "-t", f"{TOPIC}/sender/trennen",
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
            if topic.endswith("/sender/trennen"):
                try:
                    socket.socket(socket.AF_INET, socket.SOCK_DGRAM).sendto(b"T", ("127.0.0.1", TON_PORT))
                except OSError:
                    pass
                continue
            if topic.endswith("/versatz/set"):
                try:
                    wert = float(msg.replace(",", "."))
                    with open(VERSATZ_DATEI, "w") as f:
                        f.write(f"{wert:.3f}\n")
                    log(f"Ton-Versatz YouTube Küche: {wert:+.3f} s")
                    pub(f"{TOPIC}/youtube/versatz", f"{wert:.3f}")
                except ValueError:
                    pass
                continue
            if topic.endswith("/unterbrechen"):
                log("Unterbrechen per MQTT")
                if not player.unterbrechen():
                    await player.beenden()
                continue
            if topic.endswith("/fortsetzen"):
                log("Weiterschauen per MQTT")
                player.fortsetzen()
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
