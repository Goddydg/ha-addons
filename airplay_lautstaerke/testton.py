#!/usr/bin/env python3
"""
Testton für die Balance der Küchen-Boxen (Zone 2).

Rosa Rauschen abwechselnd links und rechts, über denselben Weg wie der YouTube-Ton
(UDP an raop_sender.py) – Bass, Höhen und Balance der App wirken also mit.

Ablauf je Durchgang (5 s):  links 1,5 s · Pause 0,5 s · rechts 2,5 s · Pause 0,5 s
Links ist bewusst kürzer als rechts, damit eine Messung mit dem Handy-Mikrofon die Seiten
auseinanderhalten kann.

MQTT: <topic>/testton/set  –  "start" (60 s) oder Sekundenzahl, "stop"
      <topic>/testton       –  Rückmeldung "läuft" / "aus"
"""
import array, math, os, random, socket, struct, subprocess, sys, threading, time

RATE = 44100
PORT = 5612                 # YouTube-Eingang des Senders
VORLAUF = 1.5               # so viele Sekunden liegen beim Sender bereit
START = 1.0                 # erster Ton nach dem Start (Puffer des Yamaha)
PEGEL_DB = -16.0            # Rausch-Pegel (RMS, dBFS)
ABLAUF = [("L", 1.5), (None, 0.5), ("R", 2.5), (None, 0.5)]


def log(*a):
    print("[Testton]", *a, flush=True)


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
MQTT = ["-h", "127.0.0.1", "-p", ENV["MQTT_PORT"], "-u", ENV["MQTT_USER"], "-P", ENV["MQTT_PASS"]]


def pub(sub, msg):
    subprocess.run(["mosquitto_pub", *MQTT, "-r", "-t", f"{TOPIC}/{sub}", "-m", msg],
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def now_ns():
    return time.clock_gettime_ns(time.CLOCK_MONOTONIC_RAW)


def rosa_rauschen(n):
    """Rosa Rauschen (Filter nach Paul Kellet), auf PEGEL_DB normiert."""
    rnd = random.Random(1)
    b0 = b1 = b2 = b3 = b4 = b5 = b6 = 0.0
    out = []
    for _ in range(n):
        w = rnd.uniform(-1.0, 1.0)
        b0 = 0.99886 * b0 + w * 0.0555179
        b1 = 0.99332 * b1 + w * 0.0750759
        b2 = 0.96900 * b2 + w * 0.1538520
        b3 = 0.86650 * b3 + w * 0.3104856
        b4 = 0.55000 * b4 + w * 0.5329522
        b5 = -0.7616 * b5 - w * 0.0168980
        out.append(b0 + b1 + b2 + b3 + b4 + b5 + b6 + w * 0.5362)
        b6 = w * 0.115926
    rms = math.sqrt(sum(x * x for x in out) / n)
    f = 32767 * 10 ** (PEGEL_DB / 20) / rms
    return [max(-32767, min(32767, x * f)) for x in out]


def durchgang():
    """Ein Durchgang (L, Pause, R, Pause) als S16_LE-Stereo-Bytes."""
    lang = int(max(d for s, d in ABLAUF if s) * RATE)
    rausch = rosa_rauschen(lang)
    blende = int(0.02 * RATE)
    a = array.array("h")
    for seite, dauer in ABLAUF:
        n = int(dauer * RATE)
        for i in range(n):
            if seite is None:
                a.extend((0, 0))
                continue
            g = min(1.0, i / blende, (n - 1 - i) / blende)
            v = int(rausch[i] * g)
            a.extend((v, 0) if seite == "L" else (0, v))
    if sys.byteorder != "little":
        a.byteswap()
    return a.tobytes()


class Testton:
    def __init__(self):
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.pcm = durchgang()
        self.stopp = threading.Event()
        self.thread = None
        log(f"bereit (Durchgang {len(self.pcm) / 4 / RATE:.1f} s: links 1,5 s · rechts 2,5 s)")

    def senden(self, data):
        try:
            self.sock.sendto(data, ("127.0.0.1", PORT))
        except OSError:
            pass

    def starten(self, sekunden):
        self.stoppen(melden=False)
        self.stopp = threading.Event()
        self.thread = threading.Thread(target=self._lauf, args=(sekunden, self.stopp), daemon=True)
        self.thread.start()

    def stoppen(self, melden=True):
        if self.thread is not None and self.thread.is_alive():
            self.stopp.set()
            self.thread.join(3)
        self.thread = None
        if melden:
            pub("testton", "aus")

    def _lauf(self, sekunden, stopp):
        log(f"Testton startet ({sekunden:.0f} s)")
        pub("testton", "läuft")
        self.senden(b"F")
        self.senden(b"A")
        frames_ges = int(sekunden * RATE)
        frames_ges -= frames_ges % (len(self.pcm) // 4)          # nur volle Durchgänge
        frames_ges = max(frames_ges, len(self.pcm) // 4)
        beginn = now_ns() + int(START * 1e9)
        gesendet = 0
        n_pcm = len(self.pcm) // 4
        while gesendet < frames_ges and not stopp.is_set():
            bis = min(frames_ges, int((now_ns() + VORLAUF * 1e9 - beginn) / 1e9 * RATE))
            while gesendet < bis:
                n = min(1024, bis - gesendet)
                pos = gesendet % n_pcm
                n = min(n, n_pcm - pos)
                play = beginn + gesendet * 1_000_000_000 // RATE
                self.senden(b"P" + struct.pack("=Q", play) + self.pcm[pos * 4:(pos + n) * 4])
                gesendet += n
            time.sleep(0.02)
        if stopp.is_set():
            self.senden(b"F")
            log("Testton abgebrochen")
        else:
            # warten, bis der letzte Ton gespielt ist; Lebenszeichen halten den Apple-TV-Ton so lange fern
            ende = beginn + frames_ges * 1_000_000_000 // RATE
            while now_ns() < ende and not stopp.is_set():
                self.senden(b"A")
                time.sleep(0.5)
            log("Testton fertig")
        pub("testton", "aus")


def main():
    t = Testton()
    pub("testton", "aus")
    while True:
        proc = subprocess.Popen(["mosquitto_sub", *MQTT, "-t", f"{TOPIC}/testton/set"],
                                stdout=subprocess.PIPE, text=True)
        for line in proc.stdout:
            cmd = line.strip().lower()
            if cmd in ("stop", "stopp", "aus", "0"):
                t.stoppen()
            else:
                try:
                    sek = float(cmd.replace(",", "."))
                except ValueError:
                    sek = 60.0
                t.starten(max(5.0, min(300.0, sek)))
        proc.wait()
        time.sleep(5)


if __name__ == "__main__":
    main()
