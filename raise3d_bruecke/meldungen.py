"""Meldet Druckerstatus und Kamerabild per MQTT an Home Assistant (nur lesend, ein Knopf fürs Live-Bild)."""
import json, os, time, urllib.request

import paho.mqtt.client as paho

T = "raise3d_bruecke"
GERAET = {"identifiers": [T], "name": "3D-Drucker", "manufacturer": "Raise3D", "model": "Pro3"}
SENSOREN = [  # Schlüssel, Name, Einheit, Icon, Geräteklasse, Statistik
    ("status", "Status", None, "mdi:printer-3d", None, False),
    ("fortschritt", "Fortschritt", "%", "mdi:progress-clock", None, False),
    ("datei", "Datei", None, "mdi:file-cube-outline", None, False),
    ("hoehe", "Höhe", "mm", "mdi:arrow-expand-vertical", None, False),
    ("hoehe_gesamt", "Höhe gesamt", "mm", "mdi:arrow-expand-vertical", None, False),
    ("rest_min", "Restzeit", "min", "mdi:timer-sand", "duration", False),
    ("fertig_um", "Fertig um", None, "mdi:flag-checkered", "timestamp", False),
    ("duese_l", "Düse links", "°C", None, "temperature", True),
    ("duese_l_soll", "Düse links Soll", "°C", None, "temperature", False),
    ("duese_r", "Düse rechts", "°C", None, "temperature", True),
    ("duese_r_soll", "Düse rechts Soll", "°C", None, "temperature", False),
    ("bett", "Bett", "°C", None, "temperature", True),
    ("bett_soll", "Bett Soll", "°C", None, "temperature", False),
    ("filament_l", "Filament links", "g", "mdi:weight-gram", None, False),
    ("filament_r", "Filament rechts", "g", "mdi:weight-gram", None, False),
    ("stand", "Zuletzt gelesen", None, "mdi:clock-check-outline", "timestamp", False),
    ("bild_stand", "Kamerabild von", None, "mdi:camera-timer", "timestamp", False),
]


def zugang():
    if "MQTT_TEST" in os.environ:
        return json.loads(os.environ["MQTT_TEST"])
    anfrage = urllib.request.Request("http://supervisor/services/mqtt", headers={
        "Authorization": "Bearer " + os.environ["SUPERVISOR_TOKEN"]})
    with urllib.request.urlopen(anfrage, timeout=15) as a:
        return json.load(a)["data"]


def jetzt():
    return time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime())


class Meldungen:
    def __init__(self, live, log):
        z = zugang()
        self.live, self.log = live, log
        self.werte = {}
        self.bild_zuletzt = -99.0
        self.c = paho.Client(paho.CallbackAPIVersion.VERSION2, client_id=T)
        if z.get("username"):
            self.c.username_pw_set(z["username"], z["password"])
        self.c.will_set(T + "/verfuegbar", "offline", retain=True)
        self.c.on_connect = self._verbunden
        self.c.on_message = lambda *_: self.live()
        self.c.connect_async(z["host"], int(z.get("port", 1883)), 60)
        self.c.loop_start()

    def _verbunden(self, c, _u, _f, grund, _e):
        if grund.is_failure:
            self.log(f"MQTT: {grund}")
            return
        gemeinsam = {"device": GERAET, "availability_topic": T + "/verfuegbar"}
        for k, name, einheit, icon, klasse, statistik in SENSOREN:
            cfg = {**gemeinsam, "name": name, "unique_id": f"{T}_{k}",
                   "default_entity_id": f"sensor.3d_drucker_{k}", "state_topic": T + "/werte",
                   "value_template": "{{ value_json.%s }}" % k}
            for schluessel, wert in (("unit_of_measurement", einheit), ("icon", icon),
                                     ("device_class", klasse),
                                     ("state_class", "measurement" if statistik else None)):
                if wert:
                    cfg[schluessel] = wert
            c.publish(f"homeassistant/sensor/{T}/{k}/config", json.dumps(cfg), retain=True)
        c.publish(f"homeassistant/camera/{T}/kamera/config", json.dumps({
            **gemeinsam, "name": "Kamera", "unique_id": T + "_kamera", "topic": T + "/kamera",
            "default_entity_id": "camera.3d_drucker_kamera"}), retain=True)
        c.publish(f"homeassistant/button/{T}/live/config", json.dumps({
            **gemeinsam, "name": "Live-Bild", "unique_id": T + "_live", "icon": "mdi:video",
            "default_entity_id": "button.3d_drucker_live_bild",
            "command_topic": T + "/live/set"}), retain=True)
        c.subscribe(T + "/live/set")

    def erreichbar(self, ja):
        self.c.publish(T + "/verfuegbar", "online" if ja else "offline", retain=True)

    def _senden(self):
        self.c.publish(T + "/werte", json.dumps(self.werte), retain=True)
        self.erreichbar(True)

    def status(self, w):
        self.werte = {**w, "stand": jetzt(), "bild_stand": self.werte.get("bild_stand")}
        self._senden()

    def bild(self, jpeg):
        self.c.publish(T + "/kamera", jpeg, retain=True)
        if time.monotonic() - self.bild_zuletzt > 30:  # im Live-Betrieb nicht jede Sekunde melden
            self.bild_zuletzt = time.monotonic()
            self.werte["bild_stand"] = jetzt()
            self._senden()
