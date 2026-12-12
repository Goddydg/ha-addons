#!/bin/sh
# Beendet die AirPlay-Weiterleitung zum Yamaha (nach Wiedergabeende oder vor einem Neustart).
# Räumt auch übrig gebliebene Prozesse auf, damit nie zwei Weiterleitungen gleichzeitig laufen.
STOPPED=0
for f in /tmp/raop_cat.pid /tmp/raop.pid; do
  if [ -f "$f" ]; then
    kill "$(cat "$f")" 2>/dev/null && STOPPED=1
    rm -f "$f"
  fi
done
pkill -x cliraop 2>/dev/null && STOPPED=1
pkill -f "cat /tmp/raop.fifo" 2>/dev/null
[ "$STOPPED" = 1 ] && echo "Weiterleitung beendet" > /proc/1/fd/1
exit 0
