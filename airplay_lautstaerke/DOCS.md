# AirPlay Lautstärke-Empfänger

Meldet sich im Netz als AirPlay-2-Lautsprecher (Standardname „Küche Lautstärke“), gibt aber keinen Ton aus.
Wird er am Apple TV zusätzlich zum echten Lautsprecher als Tonausgabe gewählt, meldet er jede Lautstärkeänderung
der Apple-Fernbedienung per MQTT unter `<mqtt_topic>/volume`.

Inhalt der Meldung: `airplay_volume,volume,lowest_volume,highest_volume` (dB). `airplay_volume` reicht von -30 (leise) bis 0 (laut), -144 bedeutet stumm.

Voraussetzung: Mosquitto-Add-on (Port 1883 auf dem Host).
