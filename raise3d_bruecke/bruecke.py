#!/usr/bin/env python3
"""Raise3D-Brücke: holt eine verschlüsselte Druckdatei ab, prüft sie und lädt sie in die
RaiseCloud des Besitzers hoch – mit einem eigenen Browser, so wie man es von Hand macht.

Ein Druck startet nur über POST /starten mit ausdrücklicher Bestätigung und nur für Dateien,
die über diese Brücke kamen und geprüft wurden. Löschen, Umbenennen und Druckerwerte: nicht enthalten.
"""
import asyncio, base64, hashlib, html, json, lzma, os, re, shutil, tempfile, threading, time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from contextlib import asynccontextmanager
from urllib.parse import urlsplit

import aiohttp
from aiohttp import web
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
import meldungen, waechter
from playwright.async_api import Error as BrowserFehler, async_playwright

OPTIONEN = os.environ.get("OPTIONEN", "/data/options.json")
MERKER = os.environ.get("MERKER", "/data/uebertragen.json")
PROFIL = os.environ.get("PROFIL", "/data/profil")
QUELLE = os.environ.get(
    "QUELLE", "https://raw.githubusercontent.com/Goddydg/ha-addons/druckdateien/")
CLOUD = os.environ.get("CLOUD", "https://cloud.raise3d.com")
CHROMIUM = os.environ.get("CHROMIUM", "/usr/bin/chromium")
PORT = int(os.environ.get("PORT", "8099"))
# Nur Home Assistant selbst (Core und Ingress) darf die Brücke ansprechen.
ERLAUBT = set(os.environ.get("ERLAUBT", "172.30.32.1,172.30.32.2").split(","))
MAX_PAKET = 100 * 1024 * 1024
MAX_GCODE = 200 * 1000 * 1000  # Grenze der RaiseCloud
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}\.gcode")
PAKET = re.compile(r"[a-f0-9]{32}\.bin")
# Befehle, die Grundwerte des Druckers verändern oder speichern
VERBOTEN = re.compile(
    rb"(?mi)^[ \t]*(?:N\d+[ \t]*)?"
    rb"(M(?:92|20[1-6]|30[14]|42[08]|50[0-2]|66[5-6]|851|900|906|913|914|997))(?![0-9])")

auftrag = {"zustand": "leer"}
aufgaben = []  # Verweis halten, damit die laufende Aufgabe nicht verschwindet
sperre = asyncio.Lock()
browsersperre = asyncio.Lock()
wache = None  # Wächter über den laufenden Druck
licht_wunsch = None  # "an"/"aus", vom Schalter in Home Assistant
foto_wunsch = False  # die Sichtprüfung möchte ein frisches, beleuchtetes Foto
bald_bis = 0.0  # nach einem Druckstart erst einmal eng nachsehen
wartend = 0  # Aufträge, für die die Beobachtung den Browser freimachen soll
live_bis = 0.0  # bis wann das Kamerabild laufend übertragen wird
weckruf = asyncio.Event()
ZONE = ZoneInfo("Europe/Berlin")
abgelehnt = None  # Zugangsdaten, die die RaiseCloud nicht angenommen hat


class Fehler(Exception):
    pass


def optionen():
    with open(OPTIONEN, encoding="utf-8") as f:
        return json.load(f)


def log(text):
    print(time.strftime("%d.%m. %H:%M:%S"), text, flush=True)


@asynccontextmanager
async def raisecloud(vorrang=True):
    """Browser öffnen, bei Bedarf anmelden, auf der Dateiliste landen."""
    global wartend
    wartend += vorrang
    try:
        await browsersperre.acquire()
    finally:
        wartend -= vorrang
    try:
        async with browser() as seite:
            yield seite
    finally:
        browsersperre.release()


@asynccontextmanager
async def browser():
    async with async_playwright() as pw:
        for n in ("SingletonLock", "SingletonCookie", "SingletonSocket"):
            try:
                os.unlink(os.path.join(PROFIL, n))
            except OSError:
                pass
        ctx = await pw.chromium.launch_persistent_context(
            PROFIL, executable_path=CHROMIUM, headless=True, locale="en-US",
            timezone_id="Europe/Berlin",
            viewport={"width": 1400, "height": 1000},
            args=["--no-sandbox", "--disable-dev-shm-usage", "--disable-gpu"])
        try:
            seite = ctx.pages[0] if ctx.pages else await ctx.new_page()
            seite.set_default_timeout(30000)
            await oeffnen(seite)
            yield seite
        finally:
            await ctx.close()


async def oeffnen(seite):
    global abgelehnt
    # Die Seite enthält zusätzlich versteckte Felder, daher nur sichtbare nehmen
    liste = seite.get_by_text("Upload new file").filter(visible=True)
    mail = seite.get_by_placeholder("Email").filter(visible=True)
    await seite.goto(CLOUD + "/#/file/fileList", timeout=60000)
    await liste.or_(mail).first.wait_for(timeout=60000)
    await seite.wait_for_timeout(2500)  # die Seite leitet Abgemeldete erst nachträglich um
    if await mail.count():
        if await mail.count() != 1:
            raise Fehler("Anmeldeseite sieht anders aus als erwartet")
        o = optionen()
        zugang = (o.get("raisecloud_email") or "", o.get("raisecloud_passwort") or "")
        if not all(zugang):
            raise Fehler("RaiseCloud-Zugangsdaten sind noch nicht eingetragen")
        marke = hashlib.sha256(repr(zugang).encode()).hexdigest()
        if marke == abgelehnt:
            raise Fehler("RaiseCloud hat diese Zugangsdaten schon abgelehnt, bitte prüfen")
        if urlsplit(seite.url).netloc != urlsplit(CLOUD).netloc:
            raise Fehler("Anmeldeseite liegt nicht bei der RaiseCloud")
        await mail.fill(zugang[0])
        feld = seite.get_by_placeholder("Password").filter(visible=True)
        await feld.fill(zugang[1])
        await feld.press("Enter")
        try:
            await seite.wait_for_url(re.compile(r"#/"), timeout=30000)
        except BrowserFehler:
            abgelehnt = marke
            raise Fehler("Anmeldung bei der RaiseCloud hat nicht geklappt")
        log("Bei der RaiseCloud angemeldet")
        await seite.goto(CLOUD + "/#/file/fileList")
        await liste.first.wait_for()
        await seite.wait_for_timeout(2500)
    spaeter = seite.get_by_text("Update Later", exact=True).filter(visible=True)
    if await spaeter.count():
        await spaeter.first.click()


def zeile(seite, name):
    return seite.locator("tr").filter(has=seite.get_by_title(name, exact=True))


async def hochladen(seite, pfad, name):
    if await zeile(seite, name).count():
        raise Fehler("Eine Datei mit diesem Namen liegt schon in der RaiseCloud")
    feld = seite.locator(":has(> input[type=file])").filter(
        has_text="Upload new file").locator("input[type=file]")
    if await feld.count() != 1:
        raise Fehler("Upload-Feld nicht eindeutig gefunden, Seite hat sich geändert")
    await feld.set_input_files(pfad)
    fertig = seite.get_by_text("Complete", exact=True).filter(visible=True)
    ende = time.monotonic() + 1500
    while time.monotonic() < ende:
        await seite.wait_for_timeout(3000)
        if await fertig.count() == 1 and await fertig.is_enabled():
            await fertig.click()
        if await zeile(seite, name).count():
            break
    # Zählt erst, wenn die Datei auch nach neuem Laden der Seite da ist
    await seite.reload()
    await seite.get_by_text("Upload new file").filter(visible=True).first.wait_for()
    try:
        await zeile(seite, name).first.wait_for(timeout=20000)
    except BrowserFehler:
        raise Fehler("Hochgeladen, aber die Datei fehlt in der Dateiliste der RaiseCloud")
    return " ".join((await zeile(seite, name).first.inner_text()).split())


async def druck_starten(seite, name, drucker, probe):
    """Bis zum Startknopf gehen. Mit probe=True wird er nicht gedrückt."""
    if await zeile(seite, name).count() != 1:
        raise Fehler("Datei nicht eindeutig in der RaiseCloud gefunden")
    await zeile(seite, name).get_by_title(name, exact=True).click()
    fenster = seite.get_by_role("dialog").filter(has_text="File Detail")
    await fenster.get_by_text("Print", exact=True).click()
    await seite.wait_for_url(re.compile(r"#/file/print"))
    knopf = seite.get_by_role("button", name=re.compile("Start Print Now"))
    await knopf.wait_for()
    await seite.wait_for_timeout(3000)
    if not await seite.get_by_title(name, exact=True).first.is_visible():
        raise Fehler("Druckseite zeigt nicht die gewünschte Datei, kein Start")
    # Druckerkarte: kleinstes Element mit Druckertyp und Mengenfeld
    karte = seite.locator(":has(input)").filter(
        has=seite.get_by_title("Printer Type")).filter(has_text=drucker).filter(
        has_text="Total :").last
    text = " ".join((await karte.inner_text()).split())
    if not re.search(r"\bStandby\b", text):
        raise Fehler("Drucker ist nicht bereit, kein Start: " + text[:200])
    menge = karte.locator("input")
    if await menge.count() != 1:
        raise Fehler("Mengenfeld nicht eindeutig, kein Start")
    await karte.get_by_text("Standby", exact=True).click()
    if await menge.input_value() == "0":
        await menge.locator("xpath=following-sibling::*[1]").click()
    await seite.wait_for_timeout(500)
    if await menge.input_value() != "1":
        raise Fehler("Anzahl steht nicht auf 1, kein Start")
    if probe:
        return {"probe": True, "drucker": text}
    log(f"Druckstart: {name}")
    await knopf.click()
    await seite.wait_for_timeout(6000)
    meldung = " ".join((await seite.locator("body").inner_text()).split())
    return {"geklickt": True,
            "hinweis": "Jetzt die geplante Aufgabe „3D-Druck ansehen“ einschalten (stündliche Sichtprüfung).",
             "drucker": text, "meldung": meldung[:1500]}


ZUSTAENDE = {
    "Printing": "Druckt", "Standby": "Bereit", "Idle": "Bereit", "Done": "Fertig",
    "Completed": "Fertig", "Pending Pickup": "Fertig", "Paused": "Pausiert",
    "Pausing": "Pausiert", "Resuming": "Druckt", "Preparing": "Bereitet vor",
    "Heating": "Heizt auf", "Downloading": "Lädt Datei", "Busy": "Beschäftigt", "Tuning": "Druckt",
    "Stopping": "Stoppt", "Canceled": "Abgebrochen", "Error": "Fehler", "Offline": "Offline"}
AKTIV = waechter.AKTIV


def auswerten(text, drucker):
    """Werte aus dem Text der Druckerseite lesen. Fehlendes bleibt None."""
    text = " ".join(text.split())
    w = dict.fromkeys(("fortschritt", "datei", "hoehe", "hoehe_gesamt", "rest_min", "fertig_um",
                       "duese_l", "duese_l_soll", "duese_r", "duese_r_soll", "bett", "bett_soll",
                       "filament_l", "filament_r", "beginn"))
    m = re.search(r"\b(" + "|".join(ZUSTAENDE) + r")\s+\S+\s+" + re.escape(drucker), text)
    w["status"] = ZUSTAENDE[m[1]] if m else None
    m = re.search(r"Temperature\D*?" + r"\D+?".join([r"(\d+)"] * 6), text)
    if m:
        for k, v in zip(("duese_l", "duese_l_soll", "duese_r", "duese_r_soll", "bett", "bett_soll"),
                        m.groups()):
            w[k] = int(v)
    f = re.findall(r"([\d,]+)\s*g\s*/\s*[\d,]+\s*g", text)
    if len(f) >= 2:
        w["filament_l"], w["filament_r"] = (int(x.replace(",", "")) for x in f[:2])
    if w["status"] in AKTIV:
        if m := re.search(r"(\d+(?:\.\d+)?)\s*%", text):
            w["fortschritt"] = float(m[1])
        if m := re.search(r"Height:\s*([\d.]+)\s*/\s*([\d.]+)", text):
            w["hoehe"], w["hoehe_gesamt"] = float(m[1]), float(m[2])
        if m := re.search(r"%\s*\S?\s*(?:(\d+)\s*d\w*\s*)?(?:(\d+)\s*h\s*)?(\d+)\s*m\b", text):
            w["rest_min"] = int(m[1] or 0) * 1440 + int(m[2] or 0) * 60 + int(m[3])
        if m := re.search(r"Current Job.*?(\d{4}-\d\d-\d\d \d\d:\d\d)", text):
            w["beginn"] = m[1]
        if m := (re.search(r"ETC:.*?\d\d:\d\d\s+(\S.*?\.gcode)", text)
                 or re.search(r"Current Job.*?\d\d:\d\d\s+(\S.*?\.gcode)", text)):
            w["datei"] = m[1]
    return w


def fertigstellung(w, jetzt):
    """Fertigzeit aus der Druckdatei, denn die Restzeit der RaiseCloud stimmt bei fremden Dateien nicht."""
    if w["status"] not in AKTIV:
        return
    m = gemerkt().get(w["datei"] or "") or {}
    tafel = m.get("tafel")
    if tafel and w["fortschritt"]:
        w["rest_min"] = tafel[min(int(w["fortschritt"]), len(tafel) - 1)]
        w["quelle"] = "Druckdatei"
    elif m.get("dauer_min") and w["beginn"]:
        ende = datetime.strptime(w["beginn"], "%Y-%m-%d %H:%M").replace(tzinfo=ZONE) + timedelta(
            minutes=m["dauer_min"])
        w["rest_min"] = max(0, round((ende - jetzt).total_seconds() / 60))
        w["quelle"] = "Druckdatei"
    else:
        w["quelle"] = "RaiseCloud"
    if w["rest_min"] is not None:
        w["fertig_um"] = (jetzt + timedelta(minutes=w["rest_min"])).replace(
            second=0, microsecond=0).isoformat()


def zeittafel(gcode):
    """Restminuten je Prozent der Dateigröße aus den M73-Zeilen, dazu die Gesamtdauer."""
    punkte = [(m.start(), int(m[1])) for m in re.finditer(rb"(?m)^M73 P\d+ R(\d+)", gcode)]
    if not punkte:
        return None, None
    tafel, i = [], 0
    for p in range(101):
        while i + 1 < len(punkte) and punkte[i + 1][0] <= len(gcode) * p / 100:
            i += 1
        tafel.append(punkte[i][1])
    return tafel, max(r for _, r in punkte)


BILD_JS = """async () => {
  const titel = [...document.querySelectorAll('*')].filter(
    e => !e.children.length ? e.textContent.includes('Photo live')
       : [...e.childNodes].some(n => n.nodeType === 3 && n.textContent.includes('Photo live')))[0];
  if (!titel) return null;
  let k = titel;
  for (let i = 0; i < 4 && k.parentElement; i++) {
    k = k.parentElement;
    const b = [...k.querySelectorAll('img')].filter(
      x => x.title !== 'Time-Lapse' && x.alt !== 'Time-Lapse' && x.offsetWidth > 100);
    if (!b.length) continue;
    if (b.length > 1 || b[0].naturalWidth < 300) return null;   // noch „Connecting“
    const c = document.createElement('canvas');
    c.width = b[0].naturalWidth; c.height = b[0].naturalHeight;
    c.getContext('2d').drawImage(b[0], 0, 0);
    try { return c.toDataURL('image/jpeg', 0.85); }
    catch (e) {
      try {
        const o = await (await fetch(b[0].src)).blob();
        return await new Promise(f => { const l = new FileReader(); l.onload = () => f(l.result); l.readAsDataURL(o); });
      } catch (e2) { b[0].setAttribute('data-bruecke', '1'); return 'foto'; }
    }
  }
  return null;
}"""


class Fotostrom:
    """Greift jedes Foto ab, das die Seite von der RaiseCloud lädt, und merkt sich den Takt."""
    zeiten = []  # Ankunft neuer Fotos, für GET /bildtakt
    antworten = []  # Zeit, Status, Aufnahmezeit laut Server – zeigt, wo es klemmt
    ersatz = []  # Bilder über das Auffangnetz
    abrufe = []  # alle Abrufe der Seite, auch mit unverändertem Foto

    def __init__(self, seite):
        self.neu, self.letztes, self.da, self.erkannt = None, None, asyncio.Event(), False
        seite.on("response", lambda a: asyncio.ensure_future(self._antwort(a)))

    async def _antwort(self, a):
        if not re.search(r"/printer/\d+\.jpg(\?|$)", a.url):
            return
        self.erkannt = True
        k = a.headers
        self.antworten[:] = self.antworten[-39:] + [
            [round(time.time() % 1000, 1), a.status, k.get("last-modified"), k.get("age"), k.get("cache-control"),
             a.from_service_worker]]
        if a.status != 200:
            return
        try:
            b = await a.body()
        except BrowserFehler:
            return
        if not b.startswith(b"\xff\xd8"):
            return
        self.abrufe[:] = self.abrufe[-199:] + [time.time()]
        if b != self.letztes:
            self.letztes = self.neu = b
            self.zeiten[:] = self.zeiten[-199:] + [time.time()]
            self.da.set()

    async def warten(self, sekunden):
        """Nächstes neues Foto oder None."""
        try:
            await asyncio.wait_for(self.da.wait(), sekunden)
        except asyncio.TimeoutError:
            return None
        self.da.clear()
        b, self.neu = self.neu, None
        return b

    def von_seite(self, b):
        """Auffangnetz: Bild aus der Seite, falls kein Abruf erkannt wurde. Nur neue Bilder."""
        if not b or b == self.letztes:
            return None
        self.letztes = b
        self.ersatz[:] = self.ersatz[-199:] + [time.time()]
        return b


async def kamerabild(seite):
    d = await seite.evaluate(BILD_JS)
    if not d:
        return None
    if d == "foto":
        return await seite.locator("img[data-bruecke]").first.screenshot(type="jpeg", quality=85)
    return base64.b64decode(d.split(",", 1)[1])


LAMPE_JS = """() => {
  const k = [...document.querySelectorAll('button')].filter(
    b => [...b.attributes].some(a => /led lamp/i.test(a.value)));
  if (k.length !== 1) return null;
  const b = [...k[0].querySelectorAll('img')].filter(x => x.offsetWidth > 0);
  if (b.length !== 1) return null;
  k[0].setAttribute('data-licht', '1');
  return /lightoff/i.test(b[0].src) ? 'aus' : /led\\.png/i.test(b[0].src) ? 'an' : null;
}"""


async def licht_schalten(seite, soll):
    """Licht im Druckraum schalten. Drückt nur, wenn der Zustand sicher bekannt und falsch ist."""
    ist = await seite.evaluate(LAMPE_JS)
    if ist is None:
        raise Fehler("Lichtknopf nicht eindeutig gefunden")
    if ist == soll:
        return
    await seite.locator("button[data-licht]").click()
    for _ in range(20):
        await seite.wait_for_timeout(500)
        if await seite.evaluate(LAMPE_JS) == soll:
            log(f"Licht im Druckraum: {soll}")
            return
    raise Fehler("Licht im Druckraum hat nicht reagiert")


# Schalter „Receive Job“ auf der Druckerseite: "an", "aus" oder null, wenn nicht eindeutig.
# Kleinstes Element mit der Beschriftung und genau einem Umschalter (bootstrap-switch).
EMPFANG_JS = r"""() => {
  document.querySelectorAll('[data-empfang]').forEach(e => e.removeAttribute('data-empfang'));
  const sichtbar = e => e.getClientRects().length > 0;
  const k = [...document.querySelectorAll('div,section,li')].filter(e => sichtbar(e) &&
    /Receive Job/.test(e.textContent) && e.querySelector('input[type=checkbox]'));
  if (!k.length) return null;
  const f = k.filter(e => !k.some(x => x !== e && e.contains(x)));
  if (f.length !== 1) return null;
  const i = f[0].querySelectorAll('input[type=checkbox]');
  if (i.length !== 1) return null;
  const h = i[0].closest('.bootstrap-switch') || i[0].parentElement;
  const an = h.classList.contains('bootstrap-switch-on'), aus = h.classList.contains('bootstrap-switch-off');
  if ((an || aus) && (an === aus || an !== i[0].checked)) return null;
  if (!sichtbar(h)) return null;
  h.setAttribute('data-empfang', '1');
  return i[0].checked ? 'an' : 'aus';
}"""


async def empfang_einschalten(seite, name, drucker):
    """„Receive Job“ für genau den eben angelegten Auftrag einschalten. Klickt höchstens einmal."""
    await druckerseite(seite, drucker)
    # Beim Wechsel von „bereit“ auf „druckt“ fehlt der Status kurz: bis zu 15 s lang erneut nachsehen.
    for versuch in range(16):
        text = " ".join((await seite.locator("body").inner_text()).split())
        stand = auswerten(text, drucker)["status"]
        if stand:
            break
        if versuch < 15:
            await seite.wait_for_timeout(1000)
    if stand in AKTIV:
        return "war schon an" if name in text else "Drucker arbeitet bereits, nichts geschaltet"
    if stand != "Bereit":
        raise Fehler(f"Auftrag angelegt, aber der Drucker meldet „{stand}“: Receive Job nicht geschaltet")
    # Wartet noch ein anderer Auftrag, könnte der falsche losfahren. Die Liste lädt etwas nach.
    for _ in range(10):
        anzahl = re.search(r"Total records:\s*(\d+)", text)
        if anzahl and name in text:
            break
        await seite.wait_for_timeout(1000)
        text = " ".join((await seite.locator("body").inner_text()).split())
    if name not in text or not anzahl or anzahl[1] != "1":
        raise Fehler("Auftrag angelegt, aber die Warteschlange ist nicht eindeutig: Receive Job nicht geschaltet")
    ist = await seite.evaluate(EMPFANG_JS)
    if ist is None:
        raise Fehler("Auftrag angelegt, aber der Schalter Receive Job wurde nicht eindeutig gefunden")
    if ist == "an":
        return "war schon an"
    await seite.locator("[data-empfang]").click()
    for _ in range(20):
        await seite.wait_for_timeout(500)
        if await seite.evaluate(EMPFANG_JS) == "an":
            log(f"Receive Job eingeschaltet für {name}")
            return "eingeschaltet"
    raise Fehler("Auftrag angelegt, aber Receive Job hat nicht reagiert")


async def beleuchtetes_foto(seite, mqtt):
    """Foto für die Sichtprüfung. War das Licht aus, ist es danach wieder aus."""
    war = await seite.evaluate(LAMPE_JS)
    try:
        if war == "aus":
            await licht_schalten(seite, "an")
        ende = time.monotonic() + 90
        while time.monotonic() < ende:
            await seite.wait_for_timeout(3000)
            bild = await kamerabild(seite)
            if bild and waechter.hell(bild):
                mqtt.bild(bild, await asyncio.to_thread(wache.bild, bild), sofort=True)
                return True
        return False
    finally:
        if war == "aus" and licht_wunsch != "an":
            await licht_schalten(seite, "aus")


async def druckerseite(seite, drucker):
    await seite.goto(CLOUD + "/#/printer/printerList")
    await seite.get_by_text(drucker, exact=True).filter(visible=True).first.click()
    await seite.wait_for_url(re.compile(r"printerDetail"))
    await seite.get_by_text("Printer Info").first.wait_for()
    await seite.wait_for_timeout(3000)


async def lesen(seite, drucker):
    w = auswerten(await seite.locator("body").inner_text(), drucker)
    if w["status"] is None:
        raise Fehler("Druckerstatus auf der Seite nicht gefunden")
    fertigstellung(w, datetime.now(ZONE))
    w["licht"] = await seite.evaluate(LAMPE_JS)
    return w


async def rundgang(mqtt):
    """Einmal nachsehen: Status sofort melden, dann aufs Kamerabild warten. Gibt aktiv zurück."""
    global licht_wunsch, foto_wunsch
    drucker = optionen().get("drucker") or "Raise3D Pro3"
    async with raisecloud(vorrang=False) as seite:
        strom = Fotostrom(seite)
        await druckerseite(seite, drucker)
        w, ende, naechster, serie_um = None, time.monotonic() + 90, 0, -99.0
        foto_um = time.monotonic()
        while True:
            if licht_wunsch:
                soll = licht_wunsch
                try:
                    await licht_schalten(seite, soll)
                finally:
                    if licht_wunsch == soll:
                        licht_wunsch = None
                    naechster = 0
            if time.monotonic() >= naechster:
                w = await lesen(seite, drucker)
                wache.werte(w)
                mqtt.status(w, wache.d)
                naechster = time.monotonic() + 20
            if foto_wunsch:
                foto_wunsch = False
                if w["status"] in AKTIV and await beleuchtetes_foto(seite, mqtt):
                    ende, naechster = 0, 0
                    continue
            live = time.time() < live_bis
            if wartend or not live and (time.monotonic() > ende or w["status"] == "Offline"
                                        or w["licht"] == "aus"):
                break  # im Dunkeln bleibt das letzte helle Bild stehen
            bild = await strom.warten(0.5)
            if bild:
                foto_um = time.monotonic()
            elif not strom.erkannt and time.monotonic() - foto_um > 5:
                bild = strom.von_seite(await kamerabild(seite))
            if bild and (live or waechter.hell(bild)):
                serie = None
                if time.monotonic() - serie_um > 60 and waechter.hell(bild):
                    serie_um = time.monotonic()
                    serie = await asyncio.to_thread(wache.bild, bild)
                mqtt.bild(bild, serie)
                if not live:
                    break
        return w["status"] in AKTIV


async def beobachten():
    """Dauerhaft: beim Drucken alle 3 Minuten nachsehen, sonst nur stündlich. Nur lesend."""
    global wache
    schleife = asyncio.get_running_loop()

    def live():
        global live_bis
        live_bis = time.time() + 300
        schleife.call_soon_threadsafe(weckruf.set)

    def licht(soll):
        global licht_wunsch
        licht_wunsch = soll
        schleife.call_soon_threadsafe(weckruf.set)
    mqtt = await asyncio.to_thread(meldungen.Meldungen, live, licht, log)
    wache = waechter.Waechter(os.path.dirname(MERKER), mqtt.ereignis)
    fehler = 0
    while True:
        pause = 3600
        if weckruf.is_set() and wartend:
            await asyncio.sleep(1)
        weckruf.clear()
        try:
            aktiv = await rundgang(mqtt)
            fehler = 0
            pause = 180 if aktiv or time.time() < bald_bis else 3600
        except Exception as e:
            fehler += 1
            log("Beobachtung: " + kurz(e))
            pause = 20 if fehler == 1 else 180 if fehler < 3 else 900
            if fehler >= 3:
                mqtt.erreichbar(False)
        if wartend:
            pause = 60
        try:
            await asyncio.wait_for(weckruf.wait(), pause)
        except asyncio.TimeoutError:
            pass


def kurz(e):
    return (str(e) or type(e).__name__).splitlines()[0][:300]


def auspacken(paket, schluessel, name):
    """Entschlüsseln, entpacken und den Inhalt prüfen."""
    try:
        roh = AESGCM(schluessel).decrypt(paket[:12], paket[12:], name.encode())
    except Exception:
        raise Fehler("Schlüssel passt nicht oder Datei ist beschädigt")
    d = lzma.LZMADecompressor()
    gcode = d.decompress(roh, MAX_GCODE + 1)
    if len(gcode) > MAX_GCODE or not d.eof:
        raise Fehler("Druckdatei ist zu groß oder unvollständig")
    treffer = sorted({t.decode().upper() for t in VERBOTEN.findall(gcode)})
    if treffer:
        raise Fehler("Abgelehnt, die Datei würde Druckerwerte ändern: " + ", ".join(treffer))
    return gcode


def gemerkt():
    try:
        with open(MERKER, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def merken(a):
    alle = gemerkt()
    alle[a["name"]] = {k: a[k] for k in ("bytes", "sha256", "dauer_min", "tafel") if a.get(k)}
    with open(MERKER + ".neu", "w", encoding="utf-8") as f:
        json.dump(alle, f)
    os.replace(MERKER + ".neu", MERKER)



async def ausfuehren(a, schluessel):
    ordner = tempfile.mkdtemp()
    try:
        if a["name"] in gemerkt():
            raise Fehler("Dieser Dateiname wurde schon übertragen, bitte neuen Namen nehmen")
        a["zustand"] = "hole Datei"
        zeit = aiohttp.ClientTimeout(total=900, connect=10)
        async with aiohttp.ClientSession(timeout=zeit) as s:
            async with s.get(QUELLE + a["paket"], allow_redirects=False) as r:
                if r.status != 200:
                    raise Fehler(f"Datei nicht abholbar (HTTP {r.status})")
                paket = bytearray()
                async for teil in r.content.iter_chunked(1 << 16):
                    paket += teil
                    if len(paket) > MAX_PAKET:
                        raise Fehler("Paket ist zu groß")
        a["zustand"] = "prüfe Datei"
        gcode = await asyncio.to_thread(auspacken, bytes(paket), schluessel, a["name"])
        a["bytes"], a["sha256"] = len(gcode), hashlib.sha256(gcode).hexdigest()
        tafel, a["dauer_min"] = await asyncio.to_thread(zeittafel, gcode)
        pfad = os.path.join(ordner, a["name"])
        with open(pfad, "wb") as f:
            f.write(gcode)
        del gcode, paket
        a["zustand"] = "lade in die RaiseCloud"
        async with raisecloud() as seite:
            a["in_raisecloud"] = await hochladen(seite, pfad, a["name"])
        merken({**a, "tafel": tafel})
        a["zustand"] = "fertig"
    except (Fehler, BrowserFehler, aiohttp.ClientError, asyncio.TimeoutError, OSError, ValueError) as e:
        a["zustand"], a["fehler"] = "fehler", kurz(e)
    except Exception as e:
        a["zustand"], a["fehler"] = "fehler", f"Unerwartet: {type(e).__name__}"
    finally:
        shutil.rmtree(ordner, ignore_errors=True)
        a["ende"] = time.strftime("%Y-%m-%d %H:%M:%S")
        log(f"{a['name']}: {a['zustand']} {a.get('fehler', '')}")


async def starten_ausfuehren(a, probe):
    global bald_bis
    drucker = optionen().get("drucker") or "Raise3D Pro3"
    try:
        async with raisecloud() as seite:
            a["ergebnis"] = await druck_starten(
                seite, a["name"], drucker, probe)
            if not probe:
                a["ergebnis"]["receive_job"] = await empfang_einschalten(seite, a["name"], drucker)
        a["zustand"] = "fertig"
        if not probe:
            bald_bis = time.time() + 1800
            weckruf.set()
    except (Fehler, BrowserFehler, OSError, ValueError) as e:
        a["zustand"], a["fehler"] = "fehler", kurz(e)
    except Exception as e:
        a["zustand"], a["fehler"] = "fehler", f"Unerwartet: {type(e).__name__}"
    log(f"Start {a['name']} (Probe: {probe}): {a['zustand']} {a.get('fehler', '')}")


def beginne(neu, aufgabe):
    """Genau ein Auftrag gleichzeitig."""
    global auftrag
    if auftrag["zustand"] not in ("leer", "fertig", "fehler"):
        return web.json_response({"fehler": "Es läuft schon ein Auftrag"}, status=409)
    auftrag = neu
    aufgaben[:] = [asyncio.create_task(aufgabe(neu))]
    return web.json_response(neu, status=202)


VORLAGE = os.environ.get("VORLAGE", "/data/vorlage")


async def vorlage_lesen(seite, name):
    """Details einer vorhandenen Druckdatei ansehen und sie herunterladen. Ändert nichts."""
    if await zeile(seite, name).count() < 1:
        raise Fehler("Datei nicht in der RaiseCloud gefunden")
    shutil.rmtree(VORLAGE, ignore_errors=True)
    os.makedirs(VORLAGE)
    antworten, downloads, dateien = [], [], []

    def merke(r):
        if r.request.resource_type in ("xhr", "fetch"):
            antworten.append(r)
    seite.on("response", merke)
    seite.on("download", downloads.append)
    await zeile(seite, name).first.get_by_title(name, exact=True).first.click()
    fenster = seite.get_by_role("dialog").filter(has_text="File Detail")
    await fenster.wait_for()
    await seite.wait_for_timeout(6000)
    text = await fenster.inner_text()
    with open(os.path.join(VORLAGE, "fenster.html"), "w", encoding="utf-8") as f:
        f.write(await fenster.inner_html())
    knoepfe = fenster.get_by_text(re.compile(r"^\s*Download", re.I)).filter(visible=True)
    for i in range(min(await knoepfe.count(), 3)):
        vorher = len(downloads)
        await knoepfe.nth(i).click()
        for _ in range(20):
            await seite.wait_for_timeout(1000)
            if len(downloads) > vorher:
                break
    await seite.wait_for_timeout(4000)
    for n, d in enumerate(downloads):
        ziel = f"{n}_" + re.sub(r"[^A-Za-z0-9._-]", "_", d.suggested_filename)[-80:]
        await d.save_as(os.path.join(VORLAGE, ziel))
        dateien.append(ziel)
    netz = []
    for r in antworten:
        try:
            netz.append({"adresse": urlsplit(r.url).path, "status": r.status, "text": (await r.text())[:20000]})
        except BrowserFehler:
            pass
    with open(os.path.join(VORLAGE, "netz.json"), "w", encoding="utf-8") as f:
        json.dump(netz, f, ensure_ascii=False)
    # Druckdatei über den Link, den die RaiseCloud für die eigene Datei selbst ausgibt
    for n in netz:
        if n["adresse"].endswith("/file/find"):
            link = (json.loads(n["text"]).get("data") or {}).get("aws_url") or ""
            if urlsplit(link).scheme == "https" and urlsplit(link).netloc.endswith("amazonaws.com"):
                async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=300)) as s:
                    async with s.get(link) as r:
                        if r.status == 200:
                            with open(os.path.join(VORLAGE, "vorlage.gcode"), "wb") as f:
                                async for teil in r.content.iter_chunked(1 << 16):
                                    f.write(teil)
                            dateien.append("vorlage.gcode")
            break
    # Wie die Seite eine .data-Datei hochlädt (Ausschnitte aus ihrem eigenen Skript)
    stellen = await seite.evaluate("""async () => {
        const aus = [];
        for (const e of document.querySelectorAll('script[src]')) {
            if (new URL(e.src).host !== location.host) continue;
            const t = await (await fetch(e.src)).text();
            let i = -1;
            while ((i = t.indexOf('uploadData', i + 1)) >= 0 && aus.length < 12)
                aus.push({skript: new URL(e.src).pathname, text: t.slice(Math.max(0, i - 300), i + 3500)});
        }
        return aus;
    }""")
    with open(os.path.join(VORLAGE, "skript.json"), "w", encoding="utf-8") as f:
        json.dump(stellen, f, ensure_ascii=False)
    return {"text": " ".join(text.split())[:1500], "knoepfe": await knoepfe.count(), "dateien": dateien}


async def vorlage_ausfuehren(a):
    try:
        async with raisecloud() as seite:
            a["ergebnis"] = await vorlage_lesen(seite, a["name"])
        a["zustand"] = "fertig"
    except (Fehler, BrowserFehler, aiohttp.ClientError, asyncio.TimeoutError, OSError, ValueError) as e:
        a["zustand"], a["fehler"] = "fehler", kurz(e)
    except Exception as e:
        a["zustand"], a["fehler"] = "fehler", f"Unerwartet: {type(e).__name__}"
    log(f"Vorlage {a['name']}: {a['zustand']} {a.get('fehler', '')}")


async def vorlage(req):
    """POST {"name"}: Details und Dateien eines eigenen Drucks aus der RaiseCloud holen (nur lesen)."""
    try:
        name = (await req.json())["name"]
        assert isinstance(name, str) and 0 < len(name) < 200
    except Exception:
        return web.json_response({"fehler": "name fehlt"}, status=400)
    return beginne({"art": "vorlage", "zustand": "läuft", "name": name}, vorlage_ausfuehren)


async def vorlage_datei(req):
    """GET ?datei=NAME&ab=0&anzahl=60000: Stück einer geholten Datei, ohne datei die Liste."""
    alle = sorted(os.listdir(VORLAGE)) if os.path.isdir(VORLAGE) else []
    datei = req.query.get("datei")
    if datei is None:
        return web.json_response({n: os.path.getsize(os.path.join(VORLAGE, n)) for n in alle})
    try:
        ab, anzahl = max(0, int(req.query.get("ab", 0))), min(400000, int(req.query.get("anzahl", 60000)))
        assert datei in alle
    except (ValueError, AssertionError):
        return web.json_response({"fehler": "datei, ab oder anzahl ungültig"}, status=400)
    with open(os.path.join(VORLAGE, datei), "rb") as f:
        f.seek(ab)
        return web.json_response({"ab": ab, "b64": base64.b64encode(f.read(anzahl)).decode()})


async def zusatz_hochladen(seite, name, pfad):
    """Zusatzdatei (.data mit Vorschaubild) zu einer vorhandenen Druckdatei hochladen."""
    if await zeile(seite, name).count() != 1:
        raise Fehler("Druckdatei nicht eindeutig in der RaiseCloud gefunden")
    await zeile(seite, name).get_by_title(name, exact=True).click()
    fenster = seite.get_by_role("dialog").filter(has_text="File Detail")
    await fenster.wait_for()
    await fenster.get_by_title(name, exact=True).first.wait_for()
    await seite.wait_for_timeout(3000)
    feld = fenster.locator("input[type=file][accept='.data']")
    if await feld.count() != 1:
        raise Fehler("Feld für die Zusatzdatei nicht eindeutig gefunden")
    async with seite.expect_response(lambda r: urlsplit(r.url).path.endswith("/file/uploadData"),
                                     timeout=180000) as warte:
        await feld.set_input_files(pfad)
    antwort = await (await warte.value).text()
    await seite.wait_for_timeout(6000)
    bild = await fenster.locator("img[ng-src]").evaluate_all("l => l.map(e => e.getAttribute('ng-src'))")
    return {"antwort": antwort[:500], "bild": bild, "text": " ".join((await fenster.inner_text()).split())[:600]}


async def zusatz_ausfuehren(a, schluessel):
    ordner = tempfile.mkdtemp()
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=300)) as s:
            async with s.get(QUELLE + a["paket"], allow_redirects=False) as r:
                if r.status != 200:
                    raise Fehler(f"Datei nicht abholbar (HTTP {r.status})")
                roh = await r.read()
        dname = a["name"][:-6] + ".data"
        try:
            daten = lzma.decompress(AESGCM(schluessel).decrypt(roh[:12], roh[12:], dname.encode()))
        except Exception:
            raise Fehler("Schlüssel passt nicht oder Datei ist beschädigt")
        if not daten.startswith(b"IDEA - PRINTDATA") or len(daten) > 20_000_000:
            raise Fehler("Keine gültige Zusatzdatei")
        pfad = os.path.join(ordner, dname)
        with open(pfad, "wb") as f:
            f.write(daten)
        async with raisecloud() as seite:
            a["ergebnis"] = await zusatz_hochladen(seite, a["name"], pfad)
        a["zustand"] = "fertig"
    except (Fehler, BrowserFehler, aiohttp.ClientError, asyncio.TimeoutError, OSError, ValueError) as e:
        a["zustand"], a["fehler"] = "fehler", kurz(e)
    except Exception as e:
        a["zustand"], a["fehler"] = "fehler", f"Unerwartet: {type(e).__name__}"
    finally:
        shutil.rmtree(ordner, ignore_errors=True)
    log(f"Zusatzdatei {a['name']}: {a['zustand']} {a.get('fehler', '')}")


async def zusatz(req):
    """{"name": Druckdatei, "paket", "schluessel"}: Zusatzdatei zu einer Datei dieser Brücke."""
    try:
        b = await req.json()
        name, paket = b["name"], b["paket"]
        schluessel = base64.b64decode(b["schluessel"], validate=True)
        assert name in gemerkt() and PAKET.fullmatch(paket) and len(schluessel) == 32
    except Exception:
        return web.json_response({"fehler": "name, paket oder schluessel ungültig"}, status=400)
    return beginne({"art": "zusatz", "zustand": "läuft", "name": name, "paket": paket},
                   lambda a: zusatz_ausfuehren(a, schluessel))


async def senden(req):
    try:
        b = await req.json()
        name, paket = b["name"], b["paket"]
        schluessel = base64.b64decode(b["schluessel"], validate=True)
        assert NAME.fullmatch(name) and PAKET.fullmatch(paket) and len(schluessel) == 32
    except Exception:
        return web.json_response({"fehler": "name, paket oder schluessel ungültig"}, status=400)
    return beginne({"art": "senden", "zustand": "angenommen", "name": name, "paket": paket},
                   lambda a: ausfuehren(a, schluessel))


async def starten(req):
    """{"name", "sha256", "bestaetigt": true} startet, {"name", "sha256", "probe": true} übt nur."""
    try:
        b = await req.json()
        name, pruefsumme, probe = b["name"], b["sha256"], b.get("probe") is True
        assert NAME.fullmatch(name) and (probe or b.get("bestaetigt") is True)
    except Exception:
        return web.json_response({"fehler": "name, sha256 und bestaetigt=true nötig"}, status=400)
    bekannt = gemerkt().get(name)
    if not bekannt or bekannt["sha256"] != pruefsumme:
        return web.json_response(
            {"fehler": "Diese Datei kam nicht (so) über die Brücke, kein Start"}, status=409)
    return beginne({"art": "probe" if probe else "starten", "zustand": "läuft", "name": name},
                   lambda a: starten_ausfuehren(a, probe))


async def stand(_):
    return web.json_response(auftrag)


async def status(_):
    """Aktueller Druckerstatus, frisch gelesen."""
    if auftrag["zustand"] not in ("leer", "fertig", "fehler"):
        return web.json_response({"fehler": "Es läuft gerade ein Auftrag"}, status=409)
    drucker = optionen().get("drucker") or "Raise3D Pro3"
    try:
        async with raisecloud() as seite:
            await druckerseite(seite, drucker)
            text = " ".join((await seite.locator("body").inner_text()).split())
            w = auswerten(text, drucker)
            fertigstellung(w, datetime.now(ZONE))
            return web.json_response({"werte": w, "licht": await seite.evaluate(LAMPE_JS),
                                      "receive_job": await seite.evaluate(EMPFANG_JS), "text": text[:2500]})
    except (Fehler, BrowserFehler, OSError, ValueError) as e:
        return web.json_response({"fehler": kurz(e)}, status=502)


async def bildtakt(_):
    """Wie schnell die RaiseCloud neue Fotos liefert (Sekunden zwischen den letzten Fotos)."""
    def abstand(z):
        return [round(b - a, 1) for a, b in zip(z, z[1:])][-40:]
    return web.json_response({"neue_fotos": abstand(Fotostrom.zeiten), "abrufe": abstand(Fotostrom.abrufe),
                              "ersatz": abstand(Fotostrom.ersatz), "antworten": Fotostrom.antworten,
                              "live_noch": max(0, round(live_bis - time.time()))})


async def foto(_):
    """Frisches Foto für die Sichtprüfung anfordern (nach etwa 1 Minute in der Bildserie)."""
    global foto_wunsch
    if not wache or not (wache.d and wache.d["laeuft"]):
        return web.json_response({"fehler": "Es läuft gerade kein Druck"}, status=409)
    foto_wunsch = True
    weckruf.set()
    return web.json_response({"angefordert": True}, status=202)


async def pruefung(req):
    """Ergebnis der Sichtprüfung: {"urteil": "gut"|"unklar"|"fehlgeschlagen", "text"}.
    Bei „fehlgeschlagen“ geht einmal je Druck eine Meldung raus. Hält nichts an."""
    try:
        b = await req.json()
        urteil, text = b["urteil"], " ".join(str(b["text"]).split())[:200]
        assert urteil in ("gut", "unklar", "fehlgeschlagen") and text
    except Exception:
        return web.json_response({"fehler": "urteil oder text ungültig"}, status=400)
    if not wache or not wache.pruefung(urteil, text):
        return web.json_response({"fehler": "Es läuft gerade kein Druck"}, status=409)
    weckruf.set()
    return web.json_response({"eingetragen": urteil})


async def dauer(req):
    """{"name", "dauer_min"}: Druckdauer nachtragen, falls sie beim Übertragen fehlte."""
    try:
        b = await req.json()
        alle, minuten = gemerkt(), int(b["dauer_min"])
        assert b["name"] in alle and 0 < minuten < 20000
    except Exception:
        return web.json_response({"fehler": "name unbekannt oder dauer_min ungültig"}, status=400)
    alle[b["name"]]["dauer_min"] = minuten
    with open(MERKER + ".neu", "w", encoding="utf-8") as f:
        json.dump(alle, f)
    os.replace(MERKER + ".neu", MERKER)
    weckruf.set()
    return web.json_response({"name": b["name"], "dauer_min": minuten})


async def uebersicht(_):
    zeilen = "".join(f"<tr><th>{html.escape(k)}</th><td>{html.escape(str(v))}</td></tr>"
                     for k, v in auftrag.items() if k != "paket")
    return web.Response(content_type="text/html", text=(
        "<!doctype html><html lang=de><meta charset=utf-8>"
        "<meta name=viewport content='width=device-width'><meta http-equiv=refresh content=5>"
        "<title>Raise3D-Brücke</title><style>body{font:18px system-ui;margin:24px;"
        "background:#111;color:#eee}th{text-align:left;padding:6px 16px 6px 0}</style>"
        f"<h1>Raise3D-Brücke</h1><h2>Letzter Auftrag</h2><table>{zeilen}</table>"))


@web.middleware
async def nur_ha(req, handler):
    if req.remote not in ERLAUBT:
        return web.json_response({"fehler": "nicht erlaubt"}, status=403)
    return await handler(req)


async def beobachter(_):
    aufgabe = asyncio.create_task(beobachten())
    yield
    # Ein laufender Browser darf das Beenden der App nicht aufhalten
    wecker = threading.Timer(6, os._exit, (0,))
    wecker.daemon = True
    wecker.start()
    aufgabe.cancel()


def app():
    a = web.Application(middlewares=[nur_ha])
    a.add_routes([web.get("/", uebersicht), web.get("/status", status), web.get("/stand", stand),
                  web.post("/senden", senden), web.post("/starten", starten),
                  web.post("/zusatz", zusatz), web.post("/vorlage", vorlage), web.get("/vorlage", vorlage_datei),
                  web.post("/dauer", dauer), web.post("/pruefung", pruefung),
                  web.post("/foto", foto), web.get("/bildtakt", bildtakt)])
    a.cleanup_ctx.append(beobachter)
    return a


if __name__ == "__main__":
    log("Raise3D-Brücke gestartet")
    web.run_app(app(), port=PORT, print=None)
