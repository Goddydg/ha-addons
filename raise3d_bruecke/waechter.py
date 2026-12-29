"""Wacht über den laufenden Druck: erkennt Ende und Störungen an den Messwerten,
sammelt eine Bildserie für die Sichtprüfung und meldet jedes Problem nur einmal je Druck."""
import io, json, os, time

from PIL import Image, ImageDraw, ImageFont, ImageStat

AKTIV = {"Druckt", "Pausiert", "Bereitet vor", "Heizt auf", "Lädt Datei", "Stoppt", "Beschäftigt"}
STILLSTAND = 60 * 60
OFFLINE = 9 * 60
KALT = 5 * 60
BILDABSTAND = 14 * 60


def hell(jpeg):
    """Ohne Licht ist das Kamerabild fast schwarz und für die Beurteilung wertlos."""
    try:
        return ImageStat.Stat(Image.open(io.BytesIO(jpeg)).convert("L")).mean[0] > 25
    except OSError:
        return False


class Waechter:
    def __init__(self, ordner, melden, uhr=time.time):
        self.ordner, self.melden, self.uhr = ordner, melden, uhr
        self.datei = os.path.join(ordner, "druck.json")
        self.bilder = os.path.join(ordner, "bilder")
        os.makedirs(self.bilder, exist_ok=True)
        try:
            with open(self.datei, encoding="utf-8") as f:
                self.d = json.load(f)
        except (OSError, ValueError):
            self.d = None

    def _sichern(self):
        with open(self.datei + ".neu", "w", encoding="utf-8") as f:
            json.dump(self.d, f)
        os.replace(self.datei + ".neu", self.datei)

    def _einmal(self, art, text):
        if art not in self.d["gemeldet"]:
            self.d["gemeldet"].append(art)
            self.melden(art, self.d["name"], text)

    def _dauerhaft(self, schluessel, zustand, dauer):
        """True, wenn der Zustand schon mindestens so lange anhält."""
        seit = self.d["seit"]
        if not zustand:
            seit.pop(schluessel, None)
            return False
        return self.uhr() - seit.setdefault(schluessel, self.uhr()) >= dauer

    def werte(self, w):
        jetzt, st = self.uhr(), w["status"]
        if st in AKTIV:
            kennung = [w.get("datei"), w.get("beginn")]
            if w.get("datei") and (not self.d or not self.d["laeuft"] or self.d["kennung"] != kennung):
                if self.d and self.d["laeuft"]:
                    self._ende("Bereit")
                for n in os.listdir(self.bilder):
                    os.unlink(os.path.join(self.bilder, n))
                self.d = {"kennung": kennung, "name": w["datei"].removesuffix(".gcode"), "laeuft": True,
                          "gemeldet": [], "seit": {}, "fortschritt": 0, "stand": None,
                          "stand_seit": jetzt, "pruefung": None}
            if self.d and self.d["laeuft"]:
                self._laufend(w, jetzt)
        elif self.d and self.d["laeuft"]:
            if st == "Offline":
                if self._dauerhaft("offline", True, OFFLINE):
                    self._einmal("offline", "Der Drucker ist mitten im Druck seit etwa 10 Minuten nicht "
                                 "mehr erreichbar. Strom oder WLAN prüfen.")
            else:
                self._ende(st)
        if self.d:
            self._sichern()

    def _laufend(self, w, jetzt):
        d, st = self.d, w["status"]
        d["seit"].pop("offline", None)
        if "offline" in d["gemeldet"]:
            d["gemeldet"].remove("offline")
        if w["fortschritt"]:
            d["fortschritt"] = w["fortschritt"]
        stand = [w["fortschritt"], w["hoehe"]]
        if stand != d["stand"] or st != "Druckt":
            d["stand"], d["stand_seit"] = stand, jetzt
        elif jetzt - d["stand_seit"] >= STILLSTAND:
            self._einmal("stillstand", "Seit einer Stunde kommt der Druck nicht mehr voran. Bitte nachsehen.")
        if st == "Pausiert":
            self._einmal("pause", "Der Druck ist pausiert. Vielleicht ist das Filament leer oder verklemmt.")
        elif "pause" in d["gemeldet"]:
            d["gemeldet"].remove("pause")
        druckt = st == "Druckt" and (w["hoehe"] or 0) > 0.5
        duesen = [(w["duese_l"], w["duese_l_soll"]), (w["duese_r"], w["duese_r_soll"])]
        bekannt = all(x is not None for p in duesen for x in p)
        kalt = druckt and bekannt and (all(s == 0 for _, s in duesen)
                                       or any(s > 0 and i < s - 20 for i, s in duesen)
                                       and not any(s > 150 and i >= s - 20 for i, s in duesen))
        if self._dauerhaft("kalt", kalt, KALT):
            self._einmal("kalt", "Die Düse ist beim Drucken zu kalt. Bitte nachsehen.")
        bett = druckt and w["bett"] is not None and (w["bett_soll"] or 0) > 40 and w["bett"] < w["bett_soll"] - 15
        if self._dauerhaft("bett", bett, KALT):
            self._einmal("bett", f"Das Druckbett hat nur {w['bett']} statt {w['bett_soll']} °C. "
                         "Das Teil kann sich lösen.")

    def _ende(self, st):
        d, p = self.d, self.d["fortschritt"]
        d["laeuft"] = False
        if st == "Fehler":
            self._einmal("fehler", f"Der Drucker meldet einen Fehler (bei {p:.0f} %).")
        elif st == "Abgebrochen" or p < 90:
            self._einmal("abbruch", f"Der Druck wurde vorzeitig beendet (zuletzt {p:.0f} %).")
        else:
            self._einmal("fertig", "Der Druck ist fertig. Vor dem Abnehmen abkühlen lassen.")

    def pruefung(self, urteil, text):
        if not (self.d and self.d["laeuft"]):
            return False
        self.d["pruefung"] = {"urteil": urteil, "text": text, "um": self.uhr()}
        if urteil == "fehlgeschlagen":
            self._einmal("sichtbar", text)
        self._sichern()
        return True

    # ---- Bildserie ----
    def bild(self, jpeg):
        if not (self.d and self.d["laeuft"]):
            return None
        namen = sorted(int(n[:-4]) for n in os.listdir(self.bilder))
        jetzt = int(self.uhr())
        if not namen or jetzt - namen[-1] >= BILDABSTAND:
            with open(os.path.join(self.bilder, f"{jetzt}.jpg"), "wb") as f:
                f.write(jpeg)
        return self.serie(jpeg, namen, jetzt)

    def serie(self, jpeg, namen, jetzt):
        """2x2: Beginn der Aufzeichnung, vor ca. 2 Std., vor ca. 1 Std., jetzt."""
        def nah(vor):
            return min(namen, key=lambda n: abs(jetzt - vor - n)) if namen else None
        felder = [(namen[0] if namen else None, "Beginn"), (nah(7200), "vorher"), (nah(3600), "vorher"),
                  (jetzt, "jetzt")]
        blatt = Image.new("RGB", (1280, 960))
        stift, schrift = ImageDraw.Draw(blatt), ImageFont.load_default(26)
        for i, (n, titel) in enumerate(felder):
            if n is None:
                continue
            try:
                quelle = io.BytesIO(jpeg) if i == 3 else os.path.join(self.bilder, f"{n}.jpg")
                b = Image.open(quelle).convert("RGB").resize((640, 480))
            except OSError:
                continue
            x, y = i % 2 * 640, i // 2 * 480
            blatt.paste(b, (x, y))
            text = f"{titel} {time.strftime('%d.%m. %H:%M', time.localtime(n))}"
            stift.rectangle((x, y, x + 20 + stift.textlength(text, schrift), y + 38), fill="black")
            stift.text((x + 10, y + 4), text, fill="white", font=schrift)
        aus = io.BytesIO()
        blatt.save(aus, "JPEG", quality=82)
        return aus.getvalue()
