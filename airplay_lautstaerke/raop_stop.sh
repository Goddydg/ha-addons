#!/bin/sh
# Beendet die AirPlay-Weiterleitung zum Yamaha (nach Wiedergabeende).
if [ -f /tmp/raop.pid ]; then
  PID="$(cat /tmp/raop.pid)"
  if kill "$PID" 2>/dev/null; then
    echo "Weiterleitung beendet" > /proc/1/fd/1
  fi
  rm -f /tmp/raop.pid
fi
