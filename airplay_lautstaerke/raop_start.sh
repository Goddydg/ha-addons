#!/bin/sh
# Wird von Shairport Sync vor Wiedergabebeginn (und bei Senderwechseln) aufgerufen:
# startet die AirPlay-Weiterleitung zum Yamaha.
# Ablauf ohne Rückstau, damit der Versatz bei jedem Start gleich ist:
#  1. cliraop verbindet sich mit dem Yamaha und wartet auf Ton (Zwischen-FIFO, ohne Daten)
#  2. erst danach wird Shairport angehängt -> frischer Ton ohne Rückstau
. /tmp/raop.env
/raop_stop.sh
[ -p /tmp/raop2.fifo ] || mkfifo -m 666 /tmp/raop2.fifo
echo "Weiterleitung startet -> ${YAMAHA_IP}" > /proc/1/fd/1
( exec 3<>/tmp/raop2.fifo
  exec /usr/local/bin/cliraop -v 100 -l "${RAOP_FRAMES}" -d "${RAOP_DEBUG}" "${YAMAHA_IP}" - 0<&3
) > /proc/1/fd/1 2>&1 &
echo $! > /tmp/raop.pid
sleep 1.5
cat /tmp/raop.fifo > /tmp/raop2.fifo &
echo $! > /tmp/raop_cat.pid
