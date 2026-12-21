#!/usr/bin/env python3
"""
Zeitgenauer AirPlay-Sender für den Yamaha.

Liest den "blockaudio"-Ausgang von Shairport Sync. Jeder Block trägt den genauen Zeitpunkt,
zu dem er hörbar sein soll (Uhr: CLOCK_MONOTONIC_RAW). Dieser Sender gibt den Ton per
AirPlay 1 (RAOP) an den Yamaha weiter und legt die RTP-Zeitstempel so, dass der Yamaha
jeden Block genau zu diesem Zeitpunkt abspielt. Zeitbasis für den Yamaha ist dieselbe Uhr
(der Yamaha gleicht seine Uhr über unsere Timing-Antworten ab).

Folgt der Apple TV einer neuen Zeitbasis (Live-TV, Sprünge), wird sofort neu ausgerichtet;
kleine Abweichungen werden unhörbar (1 Frame je Paket) nachgezogen.
"""
import os, sys, socket, struct, time, zlib, threading, random, select, array, collections, ctypes, math

RATE = 44100
CHUNK = 352                     # Frames je RTP-Paket
FRAME_BYTES = 4                 # S16_LE, Stereo
LATENCY_MIN = 11025             # AirPlay-Geräte spielen bei "latency + 11025" Frames
FIFO = "/tmp/blockaudio"
VERSATZ_FILE = "/data/versatz"

YAMAHA_IP = os.environ.get("YAMAHA_IP", "192.168.178.70")
YAMAHA_PORT = int(os.environ.get("YAMAHA_PORT", "5000"))
REQ_LATENCY = int(float(os.environ.get("RAOP_LATENCY_MS", "200")) * RATE / 1000)
DEBUG = os.environ.get("RAOP_DEBUG", "0") not in ("", "0")

RESYNC_FRAMES = int(0.015 * RATE)   # ab 15 ms Abweichung: hart neu ausrichten
TRIM_FRAMES = 2                     # ab 2 Frames: sanft nachziehen

def log(*a):
    print("[Sender]", *a, flush=True)

def dbg(*a):
    if DEBUG:
        log(*a)

def now_ns():
    return time.clock_gettime_ns(time.CLOCK_MONOTONIC_RAW)

def ns_to_ntp(ns):
    sec = ns // 1_000_000_000
    frac = ((ns % 1_000_000_000) << 32) // 1_000_000_000
    return sec & 0xffffffff, frac & 0xffffffff

def ts_to_ns(ts):
    return ts * 1_000_000_000 // RATE

def ns_to_ts(ns):
    return ns * RATE // 1_000_000_000

def read_versatz_ns():
    try:
        with open(VERSATZ_FILE) as f:
            return int(float(f.read().strip()) * 1_000_000_000)
    except Exception:
        return 0


class Klang:
    """Bass- und Höhenregelung (Kuhschwanz-Filter wie bei einer Klangregelung am Verstärker) plus Balance.

    Werte in dB (-10 bis +10) aus /data/klang_bass und /data/klang_hoehen (per MQTT gesetzt), werden laufend
    übernommen. Bei 0/0 wird der Ton unverändert durchgereicht. Bei Anhebung wird vorab um die halbe
    Anhebung abgesenkt; was dann noch über die Grenze ginge, fängt ein weicher Begrenzer ab. Rechnet in C (libklang.so), damit die Zeitgenauigkeit bleibt.
    """
    BASS_HZ = 250.0       # wirkt auch auf kleinen Lautsprechern hörbar
    HOEHEN_HZ = 3500.0    # Sprachverständlichkeit / Brillanz
    FILES = ("/data/klang_bass", "/data/klang_hoehen")
    BALANCE_FILE = "/data/klang_balance"   # dB: -10 (rechts 10 dB leiser) .. 0 (Mitte) .. +10 (links 10 dB leiser)
    TAUSCHEN_FILE = "/data/klang_tauschen"  # 1 = linken und rechten Kanal tauschen

    def __init__(self):
        self.lib = None
        try:
            self.lib = ctypes.CDLL("/usr/local/lib/libklang.so")
            self.lib.klang_process.restype = None
            self.lib.klang_process.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p,
                                               ctypes.c_void_p, ctypes.c_double,
                                               ctypes.c_double, ctypes.c_double, ctypes.c_int]
        except Exception as e:
            log("Klangregelung nicht verfügbar:", e)
        self.gains = (0.0, 0.0)
        self.balance = 0.0
        self.gl = self.gr = 1.0
        self.tauschen = 0
        self.coefs = (ctypes.c_double * 10)()
        self.state = (ctypes.c_double * 8)()
        self.pre = 1.0
        self.next_check = 0.0
        self._reload(force=True)

    @staticmethod
    def _read(path):
        try:
            with open(path) as f:
                v = float(f.read().strip().replace(",", "."))
            return max(-10.0, min(10.0, v))
        except Exception:
            return 0.0

    @staticmethod
    def _shelf(gain_db, freq, high):
        a = 10 ** (gain_db / 40.0)
        w0 = 2 * math.pi * freq / RATE
        cw, sw = math.cos(w0), math.sin(w0)
        alpha = sw / 2 * math.sqrt(2.0)          # Flankensteilheit S = 1
        k = 2 * math.sqrt(a) * alpha
        if high:
            b0 = a * ((a + 1) + (a - 1) * cw + k)
            b1 = -2 * a * ((a - 1) + (a + 1) * cw)
            b2 = a * ((a + 1) + (a - 1) * cw - k)
            a0 = (a + 1) - (a - 1) * cw + k
            a1 = 2 * ((a - 1) - (a + 1) * cw)
            a2 = (a + 1) - (a - 1) * cw - k
        else:
            b0 = a * ((a + 1) - (a - 1) * cw + k)
            b1 = 2 * a * ((a - 1) - (a + 1) * cw)
            b2 = a * ((a + 1) - (a - 1) * cw - k)
            a0 = (a + 1) + (a - 1) * cw + k
            a1 = -2 * ((a - 1) + (a + 1) * cw)
            a2 = (a + 1) + (a - 1) * cw - k
        return [b0 / a0, b1 / a0, b2 / a0, a1 / a0, a2 / a0]

    def _reload(self, force=False):
        bal = self._read(self.BALANCE_FILE)
        tausch = 1 if self._read(self.TAUSCHEN_FILE) >= 0.5 else 0
        if bal != self.balance or tausch != self.tauschen or force:
            # Wert in dB: die Seite, zu der geschoben wird, bleibt unverändert; die andere wird um
            # so viele dB leiser. So bleibt nichts übersteuert.
            self.gl = 10 ** (-max(0.0, bal) / 20.0)
            self.gr = 10 ** (-max(0.0, -bal) / 20.0)
            if not force or bal != 0.0 or tausch:
                log(f"Balance: {bal:+.1f} dB (links {20 * math.log10(self.gl):+.1f} dB, "
                    f"rechts {20 * math.log10(self.gr):+.1f} dB), Kanäle {'getauscht' if tausch else 'normal'}")
            self.balance = bal
            self.tauschen = tausch
        gains = tuple(self._read(p) for p in self.FILES)
        if gains == self.gains and not force:
            return
        bass, hoehen = gains
        c = self._shelf(bass, self.BASS_HZ, False) + self._shelf(hoehen, self.HOEHEN_HZ, True)
        for i, v in enumerate(c):
            self.coefs[i] = v
        self.pre = 10 ** (-max(0.0, bass, hoehen) / 2 / 20.0)   # halbe Anhebung als Reserve
        if gains == (0.0, 0.0):
            for i in range(8):
                self.state[i] = 0.0
        if not force or gains != (0.0, 0.0):
            log(f"Klang: Bass {bass:+.1f} dB, Höhen {hoehen:+.1f} dB")
        self.gains = gains

    def process(self, pcm):
        t = time.monotonic()
        if t >= self.next_check:
            self.next_check = t + 0.5
            self._reload()
        if self.lib is None or (self.gains == (0.0, 0.0) and self.balance == 0.0 and not self.tauschen):
            return pcm
        buf = bytearray(pcm)
        frames = len(buf) // FRAME_BYTES
        if frames:
            cbuf = (ctypes.c_char * len(buf)).from_buffer(buf)
            self.lib.klang_process(ctypes.addressof(cbuf), frames, self.coefs, self.state, self.pre,
                                   self.gl, self.gr, self.tauschen)
            del cbuf
        return bytes(buf)


class Raop:
    def __init__(self):
        self.lock = threading.RLock()
        self.connected = False
        self.streaming = False
        self.rtsp = None
        self.cseq = 0
        self.session = None
        self.seq = random.randint(0, 0xffff)
        self.ssrc = random.getrandbits(32)
        self.next_ts = None          # RTP-Zeitstempel des nächsten Frames (64 bit)
        self.first = True
        self.latency_frames = REQ_LATENCY
        self.backlog = {}
        self.threads_running = False
        self.last_audio = 0
        self.last_sent = 0
        self.pending = bytearray()   # Frames, die noch kein volles Paket ergeben
        self.queue = collections.deque()   # (Sendezeit ns, Paket, erstes Paket?, ts)
        self.qcond = threading.Condition(self.lock)
        threading.Thread(target=self._pacer_loop, daemon=True).start()

    # ---------- RTSP ----------
    def _request(self, cmd, headers=None, body=None, ctype=None):
        self.step = cmd
        dbg("->", cmd)
        self.cseq += 1
        lines = [f"{cmd} {self.url} RTSP/1.0"]
        for k, v in (headers or {}).items():
            lines.append(f"{k}: {v}")
        if body is not None:
            lines.append(f"Content-Type: {ctype}")
            lines.append(f"Content-Length: {len(body)}")
        lines.append(f"CSeq: {self.cseq}")
        lines.append("User-Agent: iTunes/7.6.2 (Windows; N;)")
        lines.append(f"Client-Instance: {self.client_instance}")
        if self.session:
            lines.append(f"Session: {self.session}")
        req = ("\r\n".join(lines) + "\r\n\r\n").encode()
        if body is not None:
            req += body.encode() if isinstance(body, str) else body
        self.rtsp.sendall(req)
        return self._response()

    def _response(self):
        data = b""
        while b"\r\n\r\n" not in data:
            chunk = self.rtsp.recv(4096)
            if not chunk:
                raise ConnectionError("RTSP-Verbindung geschlossen")
            data += chunk
        head, _, rest = data.partition(b"\r\n\r\n")
        lines = head.decode(errors="replace").split("\r\n")
        status = lines[0]
        hdrs = {}
        for l in lines[1:]:
            if ":" in l:
                k, v = l.split(":", 1)
                hdrs[k.strip().lower()] = v.strip()
        clen = int(hdrs.get("content-length", "0"))
        while len(rest) < clen:
            rest += self.rtsp.recv(4096)
        if " 200 " not in status + " ":
            raise ConnectionError(f"RTSP-Fehler: {status}")
        return hdrs

    def connect(self):
        with self.lock:
            self.rtsp = socket.create_connection((YAMAHA_IP, YAMAHA_PORT), timeout=15)
            local_ip = self.rtsp.getsockname()[0]
            sid = str(random.randint(1000000000, 4000000000))
            self.client_instance = "%016x" % random.getrandbits(64)
            self.url = f"rtsp://{YAMAHA_IP}/{sid}"
            self.cseq = 0
            self.session = None

            # UDP-Sockets: Timing muss vor SETUP offen sein
            self.time_sock = self._udp()
            self.ctrl_sock = self._udp()
            self.audio_sock = self._udp()
            if not self.threads_running:
                self.threads_running = True
                threading.Thread(target=self._timing_loop, daemon=True).start()
                threading.Thread(target=self._control_loop, daemon=True).start()
                threading.Thread(target=self._sync_loop, daemon=True).start()

            sdp = ("v=0\r\n"
                   f"o=iTunes {sid} 0 IN IP4 {local_ip}\r\n"
                   "s=iTunes\r\n"
                   f"c=IN IP4 {YAMAHA_IP}\r\n"
                   "t=0 0\r\n"
                   "m=audio 0 RTP/AVP 96\r\n"
                   f"a=rtpmap:96 L16/{RATE}/2\r\n")
            self._request("ANNOUNCE", body=sdp, ctype="application/sdp")
            transport = ("RTP/AVP/UDP;unicast;interleaved=0-1;mode=record;"
                         f"control_port={self.ctrl_sock.getsockname()[1]};"
                         f"timing_port={self.time_sock.getsockname()[1]}")
            h = self._request("SETUP", headers={"Transport": transport})
            self.session = h.get("session", "").split(";")[0]
            ports = {}
            for part in h.get("transport", "").split(";"):
                if "=" in part:
                    k, v = part.split("=", 1)
                    ports[k] = v
            self.audio_port = int(ports["server_port"])
            self.ctrl_port = int(ports["control_port"])
            self.timing_port = int(ports.get("timing_port", "0")) or None

            start_ts = ns_to_ts(now_ns())
            h = self._request("RECORD", headers={"Range": "npt=0-",
                                                 "RTP-Info": f"seq={(self.seq + 1) & 0xffff};rtptime={start_ts & 0xffffffff}"})
            if "audio-latency" in h:
                self.latency_frames = max(REQ_LATENCY, int(h["audio-latency"]))
            else:
                self.latency_frames = REQ_LATENCY
            self._request("SET_PARAMETER", body="volume: 0.000000\r\n", ctype="text/parameters")
            self.connected = True
            self.streaming = False
            self.first = True
            self.next_ts = None
            self.backlog = {}
            self.pending = bytearray()
            self.queue.clear()
            self.last_keepalive = time.monotonic()
            total = (self.latency_frames + LATENCY_MIN) * 1000 // RATE
            log(f"verbunden mit {YAMAHA_IP}, Yamaha-Verzögerung {total} ms")

    def _udp(self):
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.bind(("0.0.0.0", 0))
        return s

    def disconnect(self):
        with self.lock:
            if not self.connected:
                return
            try:
                self._request("TEARDOWN")
            except Exception:
                pass
            for s in (self.rtsp, self.time_sock, self.ctrl_sock, self.audio_sock):
                try:
                    s.close()
                except Exception:
                    pass
            self.connected = False
            self.streaming = False
            self.next_ts = None
            self.queue.clear()
            log("Verbindung zum Yamaha beendet")

    def flush(self):
        with self.lock:
            if self.connected and self.next_ts is not None:
                try:
                    self._request("FLUSH", headers={
                        "RTP-Info": f"seq={(self.seq + 1) & 0xffff};rtptime={(self.next_ts + 1) & 0xffffffff}"})
                except Exception as e:
                    log("Flush fehlgeschlagen:", e)
            self.next_ts = None
            self.first = True
            self.pending = bytearray()
            self.queue.clear()

    # ---------- UDP-Helfer ----------
    def _timing_loop(self):
        while True:
            try:
                sock = self.time_sock
                r, _, _ = select.select([sock], [], [], 1.0)
                if not r:
                    continue
                data, addr = sock.recvfrom(128)
                if len(data) < 32:
                    continue
                sec, frac = ns_to_ntp(now_ns())
                rsp = struct.pack(">BBH", data[0], 0xd3, struct.unpack(">H", data[2:4])[0]) \
                      + b"\x00\x00\x00\x00" + data[24:32] + struct.pack(">IIII", sec, frac, sec, frac)
                sock.sendto(rsp, addr)
            except Exception:
                time.sleep(0.2)

    def _control_loop(self):
        while True:
            try:
                sock = self.ctrl_sock
                r, _, _ = select.select([sock], [], [], 1.0)
                if not r:
                    continue
                data, addr = sock.recvfrom(256)
                if len(data) >= 8 and (data[1] & 0x7f) == 0x55:      # Paket-Wiederholung angefordert
                    first_seq, count = struct.unpack(">HH", data[4:8])
                    self.wiederholt = getattr(self, "wiederholt", 0) + count
                    if time.monotonic() - getattr(self, "wdh_gemeldet", 0) > 10:
                        self.wdh_gemeldet = time.monotonic()
                        log(f"Yamaha fordert Pakete nach (bisher {self.wiederholt})")
                    with self.lock:
                        for i in range(count):
                            pkt = self.backlog.get((first_seq + i) & 0xffff)
                            if pkt:
                                self.ctrl_sock.sendto(struct.pack(">BBH", 0x80, 0xd6, 1) + pkt,
                                                      (YAMAHA_IP, self.ctrl_port))
            except Exception:
                time.sleep(0.2)

    def _sync_loop(self):
        while True:
            time.sleep(1.0)
            try:
                with self.lock:
                    if self.connected and self.streaming and time.monotonic() - self.last_sent < 2.0:
                        self.send_sync(False)          # in der Pause keine veralteten Sync-Pakete
                    if self.connected and time.monotonic() - self.last_keepalive > 25:
                        self.last_keepalive = time.monotonic()
                        self._request("OPTIONS")
            except Exception as e:
                log("Verbindung gestört:", e)
                self.disconnect()

    def send_sync(self, first):
        ts = getattr(self, "sent_ts", None)
        if ts is None:
            return
        sec, frac = ns_to_ntp(ts_to_ns(ts))
        pkt = struct.pack(">BBHIIII", 0x80 | (0x10 if first else 0), 0xd4, 7,
                          (ts - self.latency_frames) & 0xffffffff, sec, frac, ts & 0xffffffff)
        self.ctrl_sock.sendto(pkt, (YAMAHA_IP, self.ctrl_port))

    # ---------- Audio ----------
    def target_ts(self, play_ns, versatz_ns=None):
        """RTP-Zeitstempel, damit ein Frame mit Soll-Zeit play_ns genau dann hörbar wird."""
        delay = self.latency_frames + LATENCY_MIN
        if versatz_ns is None:
            versatz_ns = read_versatz_ns()
        return ns_to_ts(play_ns - versatz_ns) - delay

    def audio(self, pcm, play_ns, versatz_ns=None):
        """pcm: S16_LE Stereo; play_ns: Soll-Zeit des ersten Frames (None = direkt anschließen).
        versatz_ns: eigener Feinausgleich (Spiegelung), sonst der Wert für den Apple TV."""
        with self.lock:
            if not self.connected:
                if play_ns is None:
                    return
                self.connect()
            pause_s = time.monotonic() - self.last_audio if self.last_audio else 0
            if pause_s > 1.0 and play_ns is not None:
                dbg(f"Ton nach {pause_s:.1f} s Pause, Vorlauf {(play_ns - now_ns()) / 1e6:.0f} ms, "
                    f"Yamaha-Puffer {(self.latency_frames + LATENCY_MIN) * 1000 // RATE} ms")
            self.last_audio = time.monotonic()
            if play_ns is not None:
                want = self.target_ts(play_ns, versatz_ns) - len(self.pending) // FRAME_BYTES
                if self.next_ts is None:
                    self.next_ts = want
                    self.first = True
                else:
                    diff = want - self.next_ts
                    if abs(diff) > RESYNC_FRAMES:
                        log(f"neu ausgerichtet ({diff * 1000 // RATE:+d} ms)")
                        self.flush()
                        self.next_ts = self.target_ts(play_ns, versatz_ns)
                        self.first = True
                    elif diff > TRIM_FRAMES:
                        pcm = pcm[:FRAME_BYTES] + pcm            # 1 Frame einfügen
                    elif diff < -TRIM_FRAMES and len(pcm) > FRAME_BYTES * 2:
                        pcm = pcm[FRAME_BYTES:]                  # 1 Frame weglassen
            elif self.next_ts is None:
                return                                           # Stille ohne Zeitbezug verwerfen
            self.pending += pcm
            while len(self.pending) >= CHUNK * FRAME_BYTES:
                block = bytes(self.pending[:CHUNK * FRAME_BYTES])
                del self.pending[:CHUNK * FRAME_BYTES]
                self._send_packet(block)

    def _send_packet(self, block):
        """Paket bauen und zum richtigen Zeitpunkt versenden lassen (wie iTunes: RTP-Zeit = jetzt)."""
        a = array.array("h")
        a.frombytes(block)
        if sys.byteorder == "little":
            a.byteswap()                                         # L16 = Big Endian
        self.seq = (self.seq + 1) & 0xffff
        first = self.first
        self.first = False
        hdr = struct.pack(">BBHII", 0x80, 0x60 | (0x80 if first else 0), self.seq,
                          self.next_ts & 0xffffffff, self.ssrc)
        pkt = hdr + a.tobytes()
        self.backlog[self.seq] = pkt
        if len(self.backlog) > 1000:
            self.backlog.pop(next(iter(self.backlog)))
        self.queue.append((ts_to_ns(self.next_ts), pkt, first, self.next_ts))
        self.qcond.notify()
        self.next_ts += CHUNK

    def _pacer_loop(self):
        while True:
            with self.lock:
                while not self.queue:
                    self.qcond.wait(0.5)
                send_at, pkt, first, ts = self.queue[0]
                wait = (send_at - now_ns()) / 1e9
                if wait > 0:
                    self.qcond.wait(min(wait, 0.05))
                    continue
                self.queue.popleft()
                if not self.connected:
                    continue
                spaet = -wait
                if spaet > 0.1 and time.monotonic() - getattr(self, "spaet_gemeldet", 0) > 10:
                    self.spaet_gemeldet = time.monotonic()
                    log(f"Paket {spaet * 1000:.0f} ms zu spät gesendet")
                try:
                    self.sent_ts = ts
                    self.last_sent = time.monotonic()
                    self.streaming = True
                    if first:
                        self.send_sync(True)
                    self.audio_sock.sendto(pkt, (YAMAHA_IP, self.audio_port))
                except Exception as e:
                    log("Senden fehlgeschlagen:", e)


def read_exact(f, n):
    buf = b""
    while len(buf) < n:
        chunk = f.read(n - len(buf))
        if not chunk:
            return None
        buf += chunk
    return buf


SPIEGEL_PORT = 5610
SPIEGEL_DELAY_FILE = "/tmp/spiegel_delay"
SPIEGEL_VERSATZ_FILE = "/data/spiegel_versatz"
spiegel_last = 0.0          # letzter Ton von der Spiegelung (monotonic)


def read_float(path, default):
    try:
        with open(path) as f:
            return float(f.read().strip().replace(",", "."))
    except Exception:
        return default


def spiegel_loop(raop, klang):
    """Ton der iPhone-Spiegelung (UxPlay, RTP L16 Big Endian, 44,1 kHz Stereo).

    Jedes Paket wird um genau die Zeit verzögert abgespielt, die das Bild auf dem Fernseher
    hinterherläuft (/tmp/spiegel_delay, von spiegel.py gemessen) – plus Feinausgleich."""
    global spiegel_last
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 2 * 1024 * 1024)
    sock.bind(("127.0.0.1", SPIEGEL_PORT))
    base = None          # Ankunftszeit (ns) des RTP-Zeitpunkts 0, laufend auf das frühestmögliche korrigiert
    ext = None           # fortlaufender RTP-Zeitstempel
    last_rtp = None
    late_count = 0
    delay_cache = (0.0, 0.5, 0.0)
    log("Spiegel-Ton bereit")
    while True:
        try:
            data = sock.recv(4096)
        except Exception:
            time.sleep(0.1)
            continue
        arrival = now_ns()
        if len(data) < 12:
            continue
        cc = data[0] & 0x0f
        off = 12 + 4 * cc
        if data[0] & 0x10 and len(data) >= off + 4:
            off += 4 + 4 * struct.unpack(">H", data[off + 2:off + 4])[0]
        payload = data[off:]
        if not payload:
            continue
        rtp = struct.unpack(">I", data[4:8])[0]
        if last_rtp is None or ext is None:
            ext = rtp
        else:
            d = (rtp - last_rtp) & 0xffffffff
            if d >= 0x80000000:
                d -= 0x100000000
            if abs(d) > RATE * 2:          # neuer Strom
                base = None
                ext = rtp
            else:
                ext += d
        last_rtp = rtp
        rel = arrival - ts_to_ns(ext)
        if base is None or rel < base:
            base = rel
            late_count = 0
        elif rel - base > 250_000_000:      # dauerhaft später (Unterbrechung) -> neu verankern
            late_count += 1
            if late_count > 20:
                base = rel
                late_count = 0
        else:
            late_count = 0
        t = time.monotonic()
        if t - delay_cache[0] > 0.25:
            aktiv = os.path.exists(SPIEGEL_DELAY_FILE)
            delay = read_float(SPIEGEL_DELAY_FILE, 0.5) if aktiv else 0.5
            versatz = read_float(SPIEGEL_VERSATZ_FILE, 0.0)
            delay_cache = (t, delay, versatz)
        _, delay, versatz = delay_cache
        play_ns = base + ts_to_ns(ext) + int(delay * 1e9)
        a = array.array("h")
        a.frombytes(payload[:len(payload) // 2 * 2])
        if sys.byteorder == "little":
            a.byteswap()
        pcm = a.tobytes()
        spiegel_last = t
        try:
            pcm = klang.process(pcm)
            raop.audio(pcm, play_ns, int(versatz * 1e9))
        except Exception as e:
            log(f"Fehler beim Senden (Spiegel, {getattr(raop, 'step', '?')}):", e)
            raop.disconnect()


YOUTUBE_PORT = 5612
YOUTUBE_VERSATZ_FILE = "/data/youtube_versatz"
youtube_aktiv = 0.0         # letztes Lebenszeichen der YouTube-Tonausgabe (monotonic)


def youtube_loop(raop, klang):
    """Ton für YouTube in der Küche, direkt von youtube.py (nicht über den Apple TV).

    Pakete über UDP (localhost):
      b"P" + Soll-Zeit (8 Byte, ns, CLOCK_MONOTONIC_RAW) + PCM (S16_LE Stereo 44,1 kHz)
      b"F" = sofort verwerfen (Pause/Spulen), b"A" = Lebenszeichen (Sitzung läuft)
    Solange Lebenszeichen kommen, wird der Ton des Apple TV ignoriert."""
    global youtube_aktiv
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4 * 1024 * 1024)
    sock.bind(("127.0.0.1", YOUTUBE_PORT))
    versatz_cache = (0.0, 0)
    log("YouTube-Ton bereit")
    while True:
        try:
            data = sock.recv(65536)
        except Exception:
            time.sleep(0.1)
            continue
        if not data:
            continue
        t = time.monotonic()
        youtube_aktiv = t
        art = data[:1]
        try:
            if art == b"T":                         # Yamaha-Zone wurde ausgeschaltet: Verbindung ist ungültig
                youtube_aktiv = 0.0
                with raop.lock:
                    if raop.connected:
                        log("Zone aus – Verbindung zum Yamaha getrennt")
                        raop.disconnect()
            elif art == b"F":
                raop.flush()
            elif art == b"P" and len(data) > 9:
                if t - versatz_cache[0] > 0.5:
                    versatz_cache = (t, int(read_float(YOUTUBE_VERSATZ_FILE, 0.0) * 1e9))
                play_ns = struct.unpack("=Q", data[1:9])[0]
                pcm = klang.process(data[9:])
                raop.audio(pcm, play_ns, versatz_cache[1])
        except Exception as e:
            log(f"Fehler beim Senden (YouTube, {getattr(raop, 'step', '?')}):", e)
            raop.disconnect()


def main():
    raop = Raop()
    klang = Klang()
    threading.Thread(target=spiegel_loop, args=(raop, Klang()), daemon=True).start()
    threading.Thread(target=youtube_loop, args=(raop, Klang()), daemon=True).start()

    # Nach dem letzten Ton (z. B. Pause) bleibt die Verbindung zum Yamaha noch eine Weile offen.
    # So kommt der Ton beim Weiterspielen sofort, statt erst nach dem Neuaufbau der Verbindung.
    halten_s = float(os.environ.get("RAOP_HALTEN_S", "900"))

    def idle_watch():
        while True:
            time.sleep(1)
            with raop.lock:
                if raop.connected and time.monotonic() - raop.last_audio > halten_s:
                    raop.disconnect()
    threading.Thread(target=idle_watch, daemon=True).start()

    while not os.path.exists(FIFO):
        time.sleep(0.5)
    log("bereit, warte auf Ton")
    while True:
        with open(FIFO, "rb", buffering=0) as f:
            while True:
                hdr = read_exact(f, 40)
                if hdr is None:
                    break
                if hdr[0:4] != b"SSBA":
                    # neu synchronisieren: bis zum nächsten gültigen Kopf suchen
                    buf = hdr
                    while True:
                        b = f.read(1)
                        if not b:
                            break
                        buf = buf[1:] + b
                        if buf[0:4] == b"SSBA":
                            h2 = bytearray(buf)
                            crc = struct.unpack("=I", h2[16:20])[0]
                            h2[16:20] = b"\x00\x00\x00\x00"
                            if zlib.crc32(bytes(h2[:40])) & 0xffffffff == crc:
                                hdr = buf
                                break
                    if hdr[0:4] != b"SSBA":
                        break
                (magic, version, hlen, plen, seqno, crc, flags, _res, fmt, rtp,
                 play) = struct.unpack("=4sHHIIIHHIIQ", hdr)
                if hlen > 40:
                    read_exact(f, hlen - 40)
                payload = read_exact(f, plen) if plen else b""
                if plen and payload is None:
                    raop.flush()
                    break
                if time.monotonic() - youtube_aktiv < 2.0:
                    continue                             # YouTube-Ton kommt direkt, Apple-TV-Ton ignorieren
                if flags & 0x2 or flags & 0x4:          # Flush / Stopp
                    dbg(f"Pause/Flush vom Apple TV (Kennung {flags:#x})")
                    raop.flush()
                    continue
                if not plen:
                    continue
                if (fmt & 0x3f) != 3 or ((fmt >> 6) & 0x7ffff) * 2 != RATE or ((fmt >> 25) & 0x7f) != 2:
                    continue                             # nur 44,1 kHz / S16_LE / Stereo
                if time.monotonic() - spiegel_last < 2.0:
                    continue                             # Spiegelung hat Vorrang
                try:
                    payload = klang.process(payload)
                    raop.audio(payload, play if flags & 0x1 else None)
                except Exception as e:
                    log(f"Fehler beim Senden ({getattr(raop, 'step', '?')}):", e)
                    raop.disconnect()
        time.sleep(0.2)


if __name__ == "__main__":
    main()
