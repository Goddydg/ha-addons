#!/bin/sh
# Beobachtet die Metadaten von Shairport Sync:
#  - meldet den Stream-Typ (Realtime/Buffered) ins Protokoll
#  - bei einem "Flush" (z. B. Senderwechsel) wird die Weiterleitung frisch gestartet
F=/tmp/shairport-sync-metadata
while true; do
  if [ ! -p "$F" ]; then sleep 1; continue; fi
  want=""
  while IFS= read -r line; do
    case "$line" in
      *"<code>70666c73</code>"*|*"<code>70646973</code>"*)   # 'pfls' = Flush, 'pdis' = Zeitsprung
        [ -f /tmp/raop.pid ] && /raop_start.sh nachjustieren
        ;;
      *"<code>73747970</code>"*)   # 'styp' = Stream-Typ
        want="styp" ;;
      *"<code>"*)
        want="" ;;
      *"</data>"*)
        if [ "$want" = "styp" ]; then
          b64="$(echo "$line" | sed 's/<[^>]*>//g')"
          typ="$(echo "$b64" | base64 -d 2>/dev/null)"
          echo "Stream-Typ: ${typ}" > /proc/1/fd/1
          echo "$typ" > /tmp/stream_typ
          want=""
        fi
        ;;
    esac
  done < "$F"
  sleep 1
done
