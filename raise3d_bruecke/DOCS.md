# Raise3D-Brücke

Legt fertige Druckdateien auf dem Raise3D-Drucker ab. Startet nichts, löscht nichts, ändert keine Druckerwerte.

1. Drucker: Setting → More Settings → Developer → Remote Access API einschalten, Zugangspasswort setzen.
2. App-Einstellungen: `drucker_ip` und `zugangspasswort` eintragen.

## Ablauf
`werkzeug/druckdatei_packen.py` verschlüsselt die Datei mit einem Einmal-Schlüssel. Das Paket kommt auf den
Branch `druckdateien`, der Schlüssel geht nur über Home Assistant an `POST /senden`. `GET /stand` zeigt den Verlauf.
Nach der Übertragung kann das Paket vom Branch gelöscht werden.

Weitere Abfragen (nur lesend): `/status`, `/dateien`, `/doku`, `/suchen`.

Abgelehnt wird: laufender Druck, vorhandener Dateiname, Dateien mit M201/M203/M204/M205/M500 und ähnlichen Befehlen.
