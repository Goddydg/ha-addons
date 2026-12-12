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
