# Raise3D-Brücke

Lädt fertige Druckdateien in die RaiseCloud hoch und startet sie auf Wunsch. Der Drucker muss nur in der
RaiseCloud online sein, das Netz ist egal. Löscht nichts und ändert keine Grundwerte.

**Einrichten:** In der Konfiguration E-Mail und Passwort der RaiseCloud eintragen, App neu starten.

## Hochladen
`werkzeug/druckdatei_packen.py` verschlüsselt die Datei mit einem Einmal-Schlüssel. Das Paket kommt auf den Branch
`druckdateien`, der Schlüssel geht nur über Home Assistant an `POST /senden`. `GET /stand` zeigt den Verlauf.
Danach das Paket vom Branch löschen. Jede Datei braucht einen neuen Namen.
Abgelehnt werden Dateien mit M201/M203/M204/M205/M500 und ähnlichen Befehlen und alles über 200 MB.

## Vorlage ansehen
`POST /vorlage` mit `name` öffnet eine vorhandene Druckdatei in der RaiseCloud und lädt sie herunter, `GET /vorlage`
listet die geholten Dateien und gibt sie stückweise aus. Ändert in der RaiseCloud nichts.

## Zusatzdatei (.data) mit Vorschaubild
`POST /zusatz` mit `name` (Druckdatei), `paket` und `schluessel` (gepackt wie die Druckdatei) lädt sie über „Upload .data
File“ zur schon übertragenen Druckdatei hoch. Die Druckzeit liest die RaiseCloud aus `;Print Time:` in der Druckdatei.

## Druck starten
`POST /starten` mit `name`, `sha256` (aus `/stand`) und `bestaetigt: true`. Nur nach dem Ja des Besitzers zu genau
diesem Druck (Platte frei und sauber, Material geladen). Drucker muss auf „Standby“ stehen.
`probe: true` statt `bestaetigt` geht alles durch, drückt den Startknopf aber nicht. Kein automatischer zweiter Versuch.
„Receive Job“ schaltet die App danach selbst ein, aber nur, wenn der Drucker bereit ist und allein dieser Auftrag wartet
(Ergebnis in `/stand` unter `receive_job`). `GET /status` zeigt die Druckerübersicht samt Schalterstand.

## Status und Kamera in Home Assistant
Die App liest beim Drucken alle 3 Minuten, sonst einmal pro Stunde Status und Kamerabild und meldet beides per MQTT
(Gerät „3D-Drucker“). Der Knopf „Live-Bild“ überträgt 5 Minuten lang laufend Bilder. Die Fertigzeit kommt aus den
M73-Zeilen der Druckdatei; fehlt sie, trägt `POST /dauer` (`name`, `dauer_min`) die Druckdauer nach.

## Überwachung
- **Messwerte** (waechter.py): meldet einmal je Druck fertig, fehler, abbruch, pause, stillstand (60 Min.), kalt, bett,
  offline auf `raise3d_bruecke/ereignis`. Die Automation „3D-Druck: Meldungen“ schickt daraus die Handy-Meldung.
- **Sichtprüfung**: `camera.3d_drucker_bildserie` zeigt Beginn, vor 2 Std., vor 1 Std. und jetzt. Die geplante
  Claude-Aufgabe „3D-Druck ansehen“ beurteilt sie stündlich und trägt das Ergebnis über `POST /pruefung`
  (`urteil`: gut, unklar, fehlgeschlagen; `text`) ein. Sie schaltet sich nach dem Druck selbst ab und muss nach jedem
  Druckstart wieder eingeschaltet werden. Beides hält den Druck nie selbst an.

**Licht im Druckraum:** `switch.3d_drucker_licht`. Bei ausgeschaltetem Licht bleibt das letzte helle Kamerabild stehen.
`POST /foto` (nur während eines Drucks) macht ein frisches Foto für die Bildserie und schaltet das Licht dafür kurz ein,
falls es aus war, danach wieder aus.
