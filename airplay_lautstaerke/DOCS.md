# AirPlay Lautstärke-Empfänger

AirPlay-2-Lautsprecher (Name einstellbar, Standard „Küche Ton“) für den Apple TV.

- **Weiterleitung an** (`weiterleitung: true`): Shairport Sync gibt den Ton über den `blockaudio`-Ausgang
  mit genauem Abspielzeitpunkt je Block aus. Der eigene Sender (`raop_sender.py`) reicht ihn per AirPlay 1
  an den Yamaha (`yamaha_ip`) weiter und legt die Zeitstempel so, dass der Yamaha jeden Block genau
  zum vorgesehenen Zeitpunkt abspielt. Folgt der Apple TV einer neuen Zeitbasis, wird sofort neu ausgerichtet.
- `weiterleitung_latenz_ms`: Puffer im Yamaha.
- `ton_vorziehen_sekunden` / MQTT `<topic>/versatz/set`: Feinausgleich (positiv = Ton früher). Wird live übernommen.
- **Weiterleitung aus**: stummer Lautsprecher, der nur die Lautstärke meldet.

Lautstärke der Apple-Fernbedienung per MQTT unter `<topic>/volume`.

## Klangregelung (ab 4.2.0)

Bass und Höhen für den weitergeleiteten Ton (Zone 2 des Yamaha hat selbst keine Klangregelung):

- MQTT `<topic>/bass/set` und `<topic>/hoehen/set`: Wert in dB von −10 bis +10 (0 = unverändert).
- Aktuelle Werte (gespeichert, bleiben über Neustarts erhalten) unter `<topic>/bass` und `<topic>/hoehen`.
- Bass wirkt ab etwa 250 Hz abwärts, Höhen ab etwa 3,5 kHz aufwärts. Bei Anhebung wird der Pegel vorab
  um die halbe Anhebung abgesenkt, Spitzen fängt ein weicher Begrenzer ab. Änderungen werden ohne Neustart übernommen.

## Spiegel-Empfänger fürs iPhone (ab 5.0.0)

Ein zweiter AirPlay-Empfänger (`spiegel_name`, Standard „Küche Fernsehen“) nimmt die
Bildschirmsynchronisierung vom iPhone an (UxPlay):

- **Bild**: wird als Videostrom (HLS, nur Bild) per AirPlay auf dem Küchen-Apple-TV abgespielt.
  Die Kopplungsdaten kommen aus der Apple-TV-Integration von Home Assistant (nur lesend).
- **Ton**: geht über den zeitgenauen Sender an den Yamaha, genau um die Zeit verzögert, die das
  Bild auf dem Fernseher hinterherläuft. Liefert der Apple TV seine Abspielposition, wird diese
  Verzögerung laufend gemessen, sonst gilt `spiegel_standard_verzoegerung`.
- Feinausgleich per MQTT `<topic>/spiegel_versatz/set` (Sekunden, positiv = Ton früher).
- Zustand per MQTT: `<topic>/spiegel/status` (an/aus), gemessene Verzögerung unter `<topic>/spiegel/verzoegerung`.
- Während der Spiegelung hat ihr Ton Vorrang vor dem Apple-TV-Ton.

## YouTube direkt auf den Apple TV (ab 5.4.0)

YouTube-Link per MQTT an `<topic>/youtube/play` schicken: Die App holt Bild und Ton mit yt-dlp
(H.264 bis `youtube_max_hoehe`, AAC), setzt sie ohne Umrechnen zu einem Videostrom zusammen und lässt
ihn per AirPlay auf dem Küchen-Apple-TV abspielen. Das iPhone ist danach frei, Werbung gibt es keine.

- Ton über die Tonausgabe des Apple TV („Küche Ton“ → Yamaha), Pause/Spulen mit der Apple-Fernbedienung.
- Beenden: Fernbedienung oder MQTT `<topic>/youtube/stop`.
- Zustand unter `<topic>/youtube/status` (aus / lädt / läuft / Fehler: …), Titel unter `<topic>/youtube/titel`
  (beide auch als Sensoren per MQTT-Discovery).
- yt-dlp wird bei jedem Start der App aktualisiert.

Ab 5.5.0 auch für andere Räume: `{"url": "...", "ziel": "wohnzimmer"}` an `<topic>/youtube/play`.
Apple TVs werden über den Namen ihrer Apple-TV-Integration gefunden (z. B. „terrasse“, „schlafzimmer“),
das Wohnzimmer über den Samsung (eingebautes AirPlay). Ohne `ziel` gilt die Küche.

Kopplung mit Fernsehern, die einen Code verlangen (ab 5.6.0): Raum an `<topic>/youtube/koppeln` schicken
(z. B. `wohnzimmer`), der Fernseher zeigt einen Code, diesen an `<topic>/youtube/code` schicken.
Die Kopplung wird in der App gespeichert.

## Eigener Ton für YouTube in der Küche (ab 5.7.0)

In der Küche spielt die App den Ton eines YouTube-Videos selbst zum Yamaha, statt ihn über den
Apple TV laufen zu lassen. Der Apple TV würde nach einer Pause den Ton erst nach 4–5 Sekunden
wieder einplanen; so setzt er nach knapp einer Sekunde wieder ein.

- Der Ton wird beim Laden zusätzlich entpackt (`/tmp/youtube/ton.raw`) und passend zur
  Abspielposition des Apple TV (Abfrage per AirPlay) an den Sender gegeben (UDP 127.0.0.1:5612).
- Pause/Play/Spulen meldet der Apple TV über seinen Ereigniskanal; der Ton hält sofort an.
- Weicht das Bild um mehr als 60 ms ab, wird der Ton neu angelegt.
- Feinausgleich per MQTT `<topic>/youtube/versatz/set` (Sekunden, positiv = Ton früher),
  gespeichert in `/data/youtube_versatz`.
- Während eine YouTube-Sitzung in der Küche läuft, wird der Ton des Apple TV ignoriert;
  die Lautstärke regelt weiterhin die Apple-Fernbedienung.

## „Küche Ton“ neu anmelden (ab 5.7.8)

Verbindet sich der Apple TV nicht mehr mit „Küche Ton“ (Ton kommt aus dem Fernseher, im Protokoll
kein Verbindungsversuch), Option `airplay_kennung` um 1 erhöhen und die App neu starten. „Küche Ton“
bekommt dann eine neue Geräte-Kennung, und der Apple TV meldet ihn als neues Gerät an.

## Balance links/rechts (ab 5.8.0)

Neben Bass und Höhen regelt die App auch die Balance des Küchen-Tons (Fernsehen, YouTube,
Handy-Spiegeln). MQTT `<topic>/balance/set`, Wert in dB von -10 (rechts 10 dB leiser) über 0 (Mitte)
bis +10 (links 10 dB leiser), gespeichert in `/data/klang_balance`, Rückmeldung unter `<topic>/balance`.
Die Seite, zu der geschoben wird, bleibt unverändert; die andere wird um so viele dB leiser
(ab 5.11.0 in dB, vorher in 10-%-Stufen). Wirkt sofort, ohne Neustart.

Kanäle tauschen (ab 5.11.0): `<topic>/tauschen/set` = 1 tauscht links und rechts (Boxen vertauscht
angeschlossen), 0 = normal; gespeichert in `/data/klang_tauschen`. Die Balance gilt dann für die Box,
auf der der Kanal tatsächlich ankommt.

## Nur „Küche Ton“ als Tonausgabe (ab 5.9.0)

Wird am Küchen-Apple-TV „Küche Ton“ gewählt, während noch der Fernseher als Lautsprecher aktiv ist,
spielt tvOS auf beiden. Der Dienst `ausgabe.py` bleibt (ab 5.9.1) mit der Kopplung aus Home Assistant dauerhaft mit dem Apple TV
verbunden, bekommt jede Änderung der Tonausgabe sofort gemeldet und stellt auf „Küche Ton“ allein, sobald
weitere Lautsprecher mit gewählt sind. Zusätzlich prüft er bei den Verbindungsmeldungen von Shairport Sync
(`<topic>/active_start`, `<topic>/play_start`). Im Protokoll mit `[Ausgabe]` markiert.

## Testton für die Balance (ab 5.10.0)

`<topic>/testton/set` = `start` (60 s), eine Sekundenzahl (5–300) oder `stop`. Spielt rosa Rauschen
abwechselnd links (1,5 s) und rechts (2,5 s) mit 0,5 s Pause über denselben Weg wie den YouTube-Ton –
Bass, Höhen und Balance wirken mit. Solange der Testton läuft, wird der Ton des Apple TV ignoriert.
Rückmeldung unter `<topic>/testton` (`läuft` / `aus`). Links ist kürzer als rechts, damit eine Messseite
mit dem Handy-Mikrofon die Seiten auseinanderhalten kann.

## Download-Wächter und Weiterschauen (ab 5.12.0)
- YouTube-Videos werden in 10-MB-Stücken geladen. Bricht der Download mittendrin ab (Verbindung weg oder
  Adresse von YouTube gesperrt), holt die App frische Adressen und lädt genau an der Abbruchstelle weiter.
  Jeder Abbruch steht mit Grund und Stand im Protokoll.
- Wird ein Video vorzeitig beendet (z. B. aus Versehen „Zurück“ gedrückt), bleibt es 10 Minuten bereit.
  Die App meldet das per MQTT an `<topic>/youtube/unterbrochen` (JSON mit Position, Zeit, Titel, Raum).
  `<topic>/youtube/fortsetzen` spielt es an dieser Stelle weiter, `<topic>/youtube/unterbrechen`
  beendet die Wiedergabe so, dass sie fortgesetzt werden kann (`stop` verwirft das Video wie bisher).
- Das Protokoll wird nicht mehr alle 2 Sekunden mit AirPlay-Anfragen („/feedback“) gefüllt.
