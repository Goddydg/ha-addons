#!/usr/bin/env python3
"""Raise3D-Brücke: holt eine verschlüsselte Druckdatei ab und legt sie auf dem Drucker ab.

Ein Druck startet nur über POST /starten mit ausdrücklicher Bestätigung und nur für
Dateien, die über diese Brücke kamen und geprüft wurden.
Bewusst NICHT enthalten: Achsen, Temperaturen, Löschen, Umbenennen.
"""
import asyncio, base64, hashlib, html, ipaddress, json, lzma, os, re, tempfile, time

import aiohttp
from aiohttp import web
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

OPTIONEN = os.environ.get("OPTIONEN", "/data/options.json")
MERKER = os.environ.get("MERKER", "/data/uebertragen.json")
QUELLE = os.environ.get(
    "QUELLE", "https://raw.githubusercontent.com/Goddydg/ha-addons/druckdateien/")
API_PORT = int(os.environ.get("API_PORT", "10800"))
PORT = int(os.environ.get("PORT", "8099"))
# Nur Home Assistant selbst (Core und Ingress) darf die Brücke ansprechen.
ERLAUBT = set(os.environ.get("ERLAUBT", "172.30.32.1,172.30.32.2").split(","))
MAX_PAKET = 100 * 1024 * 1024
MAX_GCODE = 500 * 1024 * 1024
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}\.gcode")
PAKET = re.compile(r"[a-f0-9]{32}\.bin")
# Befehle, die Grundwerte des Druckers verändern oder speichern
VERBOTEN = re.compile(
    rb"(?mi)^[ \t]*(?:N\d+[ \t]*)?"
    rb"(M(?:92|20[1-6]|30[14]|42[08]|50[0-2]|66[5-6]|851|900|906|913|914|997))(?![0-9])")
LAEUFT = {"running", "printing", "paused", "pausing", "resuming", "busy", "tuning"}

auftrag = {"zustand": "leer"}
aufgaben = []  # Verweis halten, damit die laufende Aufgabe nicht verschwindet
sperre = asyncio.Lock()
startsperre = asyncio.Lock()
BEREIT = {"idle", "completed", "complete", "stopped"}


class Fehler(Exception):
    pass


def optionen():
    with open(OPTIONEN, encoding="utf-8") as f:
        return json.load(f)


def log(text):
    print(time.strftime("%d.%m. %H:%M:%S"), text, flush=True)


class Drucker:
    def __init__(self, sitzung):
        o = optionen()
        self.ip = (o.get("drucker_ip") or "").strip()
        self.passwort = o.get("zugangspasswort") or ""
        if not self.ip:
            raise Fehler("Drucker-IP ist noch nicht eingetragen")
        if not ipaddress.ip_address(self.ip).is_private:
            raise Fehler("Drucker-IP liegt nicht im Heimnetz")
        self.basis = f"http://{self.ip}:{API_PORT}"
        self.s, self.token = sitzung, None

    async def _antwort(self, r):
        text = await r.text()
        try:
            d = json.loads(text)
        except ValueError:
            raise Fehler(f"Drucker antwortet mit HTTP {r.status}: {text[:200]}")
        if r.status != 200 or d.get("status") != 1:
            raise Fehler(f"Drucker meldet HTTP {r.status}: {d.get('error')}")
        return d.get("data")

    async def anmelden(self):
        if not self.passwort:
            raise Fehler("Zugangspasswort ist noch nicht eingetragen")
        t = int(time.time() * 1000)
        h = hashlib.sha1(f"password={self.passwort}&timestamp={t}".encode()).hexdigest()
        sign = hashlib.md5(h.encode()).hexdigest()
        async with self.s.get(self.basis + "/v1/login",
                              params={"sign": sign, "timestamp": t}) as r:
            self.token = (await self._antwort(r))["token"]

    async def lesen(self, pfad, **parameter):
        if not self.token:
            await self.anmelden()
        async with self.s.get(self.basis + "/v1" + pfad,
                              params={"token": self.token, **parameter}) as r:
            return await self._antwort(r)

    async def liste(self, ordner):
        alle = []
        while len(alle) < 5000:
            d = await self.lesen("/fileops/list", dir=ordner,
                                 start_pos=len(alle), max_num=24)
            teil = (d or {}).get("files") or []
            alle += teil
            if len(teil) < 24:
                break
        return alle

    async def hochladen(self, datei, name, ordner):
        with open(datei, "rb") as f:
            form = aiohttp.FormData()
            form.add_field("desc", json.dumps({"dir_path": ordner}),
                           content_type="application/json")
            form.add_field("file", f, filename=name,
                           content_type="application/octet-stream")
            async with self.s.post(self.basis + "/v1/fileops/upload",
                                   params={"token": self.token}, data=form) as r:
                return await self._antwort(r)


    async def starten(self, pfad):
        async with self.s.post(self.basis + "/v1/job/newjob/set",
                               params={"token": self.token}, json={"file_path": pfad}) as r:
            return await self._antwort(r)


def gemerkt():
    try:
        with open(MERKER, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def merken(a):
    alle = gemerkt()
    alle[f"{a['ordner']}/{a['name']}"] = {"bytes": a["bytes"], "sha256": a["sha256"]}
    with open(MERKER + ".neu", "w", encoding="utf-8") as f:
        json.dump(alle, f)
    os.replace(MERKER + ".neu", MERKER)


def sitzung(gesamt=60):
    return aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=gesamt, connect=8))


def dateiname(e):
    return e.get("name") or e.get("file_name") or ""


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


async def ausfuehren(a, schluessel):
    pfad = None
    try:
        async with sitzung(1800) as s:
            a["zustand"] = "prüfe Drucker"
            d = Drucker(s)
            status = await d.lesen("/printer/runningstatus")
            st = str((status or {}).get("running_status", "unbekannt")).lower()
            a["drucker"] = st
            if st in LAEUFT:
                raise Fehler(f"Drucker ist beschäftigt ({st}), Übertragung nicht gestartet")
            if a["name"] in {dateiname(e) for e in await d.liste(a["ordner"])}:
                raise Fehler("Eine Datei mit diesem Namen liegt schon auf dem Drucker")
            a["zustand"] = "hole Datei"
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
            a["bytes"] = len(gcode)
            a["sha256"] = hashlib.sha256(gcode).hexdigest()
            with tempfile.NamedTemporaryFile(delete=False) as f:
                pfad = f.name
                f.write(gcode)
            del gcode, paket
            a["zustand"] = "übertrage zum Drucker"
            a["antwort"] = await d.hochladen(pfad, a["name"], a["ordner"])
            a["zustand"] = "kontrolliere"
            da = [e for e in await d.liste(a["ordner"]) if dateiname(e) == a["name"]]
            if not da:
                raise Fehler("Übertragen, aber die Datei fehlt in der Dateiliste des Druckers")
            a["auf_drucker"] = da[0]
            groesse = da[0].get("size")
            if isinstance(groesse, int) and groesse != a["bytes"]:
                raise Fehler(f"Größe stimmt nicht: {groesse} statt {a['bytes']} Bytes")
            merken(a)
            a["zustand"] = "fertig"
    except (Fehler, aiohttp.ClientError, asyncio.TimeoutError, OSError, ValueError, KeyError) as e:
        a["zustand"], a["fehler"] = "fehler", str(e) or type(e).__name__
    except Exception as e:
        a["zustand"], a["fehler"] = "fehler", f"Unerwartet: {type(e).__name__}"
    finally:
        if pfad:
            os.unlink(pfad)
        a["ende"] = time.strftime("%Y-%m-%d %H:%M:%S")
        log(f"{a['name']}: {a['zustand']} {a.get('fehler', '')}")


async def senden(req):
    global auftrag
    try:
        b = await req.json()
        name, paket = b["name"], b["paket"]
        schluessel = base64.b64decode(b["schluessel"], validate=True)
        assert NAME.fullmatch(name) and PAKET.fullmatch(paket) and len(schluessel) == 32
    except Exception:
        return web.json_response({"fehler": "name, paket oder schluessel ungültig"}, status=400)
    async with sperre:
        if auftrag["zustand"] not in ("leer", "fertig", "fehler"):
            return web.json_response({"fehler": "Es läuft schon eine Übertragung"}, status=409)
        auftrag = {"zustand": "angenommen", "name": name, "paket": paket,
                   "ordner": optionen().get("zielordner") or "Local"}
        aufgaben.append(asyncio.create_task(ausfuehren(auftrag, schluessel)))
        del aufgaben[:-1]
    return web.json_response(auftrag, status=202)


async def starten(req):
    """Druck starten: {"name": ..., "sha256": ..., "bestaetigt": true}. Genau ein Versuch."""
    try:
        b = await req.json()
        name, pruefsumme = b["name"], b["sha256"]
        assert NAME.fullmatch(name) and b["bestaetigt"] is True
    except Exception:
        return web.json_response({"fehler": "name, sha256 und bestaetigt=true nötig"}, status=400)
    if startsperre.locked():
        return web.json_response({"fehler": "Es wird gerade schon gestartet"}, status=409)
    async with startsperre:
        try:
            ordner = optionen().get("zielordner") or "Local"
            pfad = f"{ordner}/{name}"
            bekannt = gemerkt().get(pfad)
            if not bekannt or bekannt["sha256"] != pruefsumme:
                raise Fehler("Diese Datei kam nicht (so) über die Brücke, kein Start")
            if auftrag["zustand"] not in ("leer", "fertig", "fehler"):
                raise Fehler("Es läuft noch eine Übertragung, kein Start")
            async with sitzung(60) as s:
                d = Drucker(s)
                st = str((await d.lesen("/printer/runningstatus") or {})
                         .get("running_status", "unbekannt")).lower()
                if st not in BEREIT:
                    raise Fehler(f"Drucker ist nicht bereit ({st}), kein Start")
                da = [e for e in await d.liste(ordner) if dateiname(e) == name]
                if not da:
                    raise Fehler("Datei liegt nicht mehr auf dem Drucker")
                if isinstance(da[0].get("size"), int) and da[0]["size"] != bekannt["bytes"]:
                    raise Fehler("Datei auf dem Drucker wurde verändert, kein Start")
                log(f"Druckstart: {pfad}")
                antwort = await d.starten(pfad)
                return web.json_response({"gestartet": pfad, "antwort": antwort})
        except asyncio.TimeoutError:
            return web.json_response(
                {"fehler": "Keine Antwort. Vor einem neuen Versuch /status prüfen!"}, status=504)
        except (Fehler, aiohttp.ClientError, OSError, ValueError, KeyError) as e:
            return web.json_response({"fehler": str(e) or type(e).__name__}, status=409)


async def druck(_):
    """Fortschritt des laufenden Drucks."""
    try:
        async with sitzung(20) as s:
            return web.json_response(await Drucker(s).lesen("/job/currentjob"))
    except (Fehler, aiohttp.ClientError, asyncio.TimeoutError, OSError, ValueError) as e:
        return web.json_response({"fehler": str(e) or type(e).__name__}, status=502)


async def stand(_):
    return web.json_response(auftrag)


async def status(_):
    aus = {}
    try:
        async with sitzung(20) as s:
            d = Drucker(s)
            aus["ip"] = d.ip
            for k, p in (("system", "/printer/system"), ("lauf", "/printer/runningstatus")):
                aus[k] = await d.lesen(p)
    except (Fehler, aiohttp.ClientError, asyncio.TimeoutError, OSError, ValueError) as e:
        aus["fehler"] = str(e) or type(e).__name__
    return web.json_response(aus)


async def dateien(req):
    try:
        async with sitzung(30) as s:
            return web.json_response(
                await Drucker(s).liste(req.query.get("ordner", optionen().get("zielordner") or "Local")))
    except (Fehler, aiohttp.ClientError, asyncio.TimeoutError, OSError, ValueError) as e:
        return web.json_response({"fehler": str(e) or type(e).__name__}, status=502)


async def doku(req):
    """Eingebaute Anleitung des Druckers lesen (ohne Anmeldung, nur Lesen)."""
    pfad = req.query.get("pfad", "/")
    if not re.fullmatch(r"/[A-Za-z0-9._/-]*", pfad) or pfad.startswith("/v1") or ".." in pfad:
        return web.json_response({"fehler": "Pfad nicht erlaubt"}, status=400)
    try:
        async with sitzung(20) as s:
            async with s.get(Drucker(s).basis + pfad) as r:
                roh = await r.content.read(400_000)
                return web.Response(text=roh.decode("utf-8", "replace"), status=r.status)
    except (Fehler, aiohttp.ClientError, asyncio.TimeoutError, OSError, ValueError) as e:
        return web.json_response({"fehler": str(e) or type(e).__name__}, status=502)


async def suchen(req):
    """Im Heimnetz den Drucker an seinen bekannten Raise3D-Ports erkennen."""
    try:
        netz = ipaddress.ip_network(req.query.get("netz", "192.168.178.0/24"))
        assert netz.is_private and netz.num_addresses <= 256
    except Exception:
        return web.json_response({"fehler": "Netz ungültig"}, status=400)
    grenze = asyncio.Semaphore(40)

    async def probe(ip, port):
        async with grenze:
            try:
                _, w = await asyncio.wait_for(asyncio.open_connection(str(ip), port), 2)
                w.close()
                return str(ip), port
            except (OSError, asyncio.TimeoutError):
                return None
    treffer = {}
    for t in await asyncio.gather(*(probe(ip, p) for ip in netz.hosts()
                                    for p in (API_PORT, 31625, 31626, 30216))):
        if t:
            treffer.setdefault(t[0], []).append(t[1])
    return web.json_response({"gefunden": treffer})


async def seite(_):
    zeilen = "".join(f"<tr><th>{html.escape(k)}</th><td>{html.escape(str(v))}</td></tr>"
                     for k, v in auftrag.items() if k != "paket")
    return web.Response(content_type="text/html", text=(
        "<!doctype html><html lang=de><meta charset=utf-8>"
        "<meta name=viewport content='width=device-width'><meta http-equiv=refresh content=5>"
        "<title>Raise3D-Brücke</title><style>body{font:18px system-ui;margin:24px;"
        "background:#111;color:#eee}th{text-align:left;padding:6px 16px 6px 0}</style>"
        f"<h1>Raise3D-Brücke</h1><h2>Letzte Übertragung</h2><table>{zeilen}</table>"))


@web.middleware
async def nur_ha(req, handler):
    if req.remote not in ERLAUBT:
        return web.json_response({"fehler": "nicht erlaubt"}, status=403)
    return await handler(req)


def app():
    a = web.Application(middlewares=[nur_ha])
    a.add_routes([web.get("/", seite), web.get("/status", status), web.get("/dateien", dateien),
                  web.get("/doku", doku), web.get("/suchen", suchen),
                  web.get("/stand", stand), web.post("/senden", senden),
                  web.post("/starten", starten), web.get("/druck", druck)])
    return a


if __name__ == "__main__":
    log("Raise3D-Brücke gestartet")
    web.run_app(app(), port=PORT, print=None)
