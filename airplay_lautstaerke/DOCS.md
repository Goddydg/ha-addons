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
