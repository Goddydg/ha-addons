#!/bin/sh
# Beobachtet die Metadaten von Shairport Sync. Bei einem "Flush" (z. B. Senderwechsel, Vorspulen)
# wird die Weiterleitung zum Yamaha frisch gestartet, damit Bild und Ton synchron bleiben.
F=/tmp/shairport-sync-metadata
while true; do
  if [ ! -p "$F" ]; then sleep 1; continue; fi
  while IFS= read -r line; do
    case "$line" in
      *"<code>70666c73</code>"*)   # 'pfls' = Flush
        [ -f /tmp/raop.pid ] && /raop_start.sh
        ;;
    esac
  done < "$F"
  sleep 1
done
