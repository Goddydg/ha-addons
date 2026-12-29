#!/usr/bin/env python3
"""Druckdatei packen und verschlüsseln: druckdatei_packen.py DATEI.gcode ZIELORDNER
Gibt den Auftrag für POST /senden der Raise3D-Brücke aus. Der Schlüssel gilt nur für
diese Datei und gehört NICHT ins Repository."""
import base64, json, lzma, os, sys
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

quelle, ziel = sys.argv[1:3]
name = os.path.basename(quelle)
key, nonce, paket = os.urandom(32), os.urandom(12), os.urandom(16).hex() + ".bin"
with open(quelle, "rb") as f:
    daten = lzma.compress(f.read(), preset=6)
with open(os.path.join(ziel, paket), "wb") as f:
    f.write(nonce + AESGCM(key).encrypt(nonce, daten, name.encode()))
print(json.dumps({"name": name, "paket": paket, "schluessel": base64.b64encode(key).decode()}))
