# AirPlay Lautstärke-Empfänger

AirPlay-2-Lautsprecher (Standardname „Küche“) für den Apple TV.

- **Weiterleitung an** (`weiterleitung: true`): Der Ton wird per AirPlay (cliraop aus philippe44/libraop) an den Yamaha (`yamaha_ip`) weitergereicht.
  `weiterleitung_latenz_ms` ist die Pufferzeit der Strecke zum Yamaha, `ton_vorziehen_sekunden` gibt den Ton so viel früher an die Weiterleitung, damit Bild und Ton synchron bleiben.
- **Weiterleitung aus**: stummer Lautsprecher, der nur die Lautstärke meldet.

Die Lautstärke der Apple-Fernbedienung wird per MQTT unter `<mqtt_topic>/volume` gemeldet:
`airplay_volume,volume,lowest_volume,highest_volume` (dB, `airplay_volume` -30 = leise bis 0 = laut, -144 = stumm).

Voraussetzung: Mosquitto-App (Port 1883 auf dem Host).
