#!/bin/sh
# Wird von Shairport Sync vor Wiedergabebeginn (und bei Senderwechseln) aufgerufen:
# startet die AirPlay-Weiterleitung zum Yamaha.
# Ablauf ohne Rückstau, damit der Versatz bei jedem Start gleich ist:
#  1. cliraop verbindet sich mit dem Yamaha (liest aus einem Zwischen-FIFO)
#  2. sobald verbunden: 0,05 s Stille als Polster, dann frischer Ton von Shairport
. /tmp/raop.env
MODUS="$1"
/raop_stop.sh
[ -p /tmp/raop2.fifo ] || mkfifo -m 666 /tmp/raop2.fifo
: > /tmp/raop.log
echo "Weiterleitung startet -> ${YAMAHA_IP} ${MODUS}" > /proc/1/fd/1
( exec 3<>/tmp/raop2.fifo
  exec /usr/local/bin/cliraop -v 100 -l "${RAOP_FRAMES}" -d 2 "${YAMAHA_IP}" - 0<&3
) > /tmp/raop.log 2>&1 &
echo $! > /tmp/raop.pid

# warten, bis die Verbindung zum Yamaha steht (max. 5 s)
i=0
while [ $i -lt 50 ]; do
  grep -q "connected to" /tmp/raop.log 2>/dev/null && break
  sleep 0.1 2>/dev/null || sleep 1
  i=$((i + 1))
done
grep -m1 "connected to" /tmp/raop.log > /proc/1/fd/1 2>/dev/null

# Polster aus Stille (0,05 s bei 44,1 kHz, 16 Bit, Stereo), dann frischer Ton
head -c 8820 /dev/zero > /tmp/raop2.fifo
cat /tmp/raop.fifo > /tmp/raop2.fifo &
echo $! > /tmp/raop_cat.pid

# Beim Wiedergabestart richtet der Apple TV die Zeitbasis in den ersten Sekunden oft noch einmal neu aus.
# Deshalb die Weiterleitung nach 5 s und nach 15 s noch einmal frisch synchronisieren
# (Live-TV wie waipu braucht dafür manchmal länger als YouTube).
if [ "$MODUS" != "nachjustieren" ]; then
  echo $$ > /tmp/raop_session
  ( sleep 5;  [ "$(cat /tmp/raop_session 2>/dev/null)" = "$$" ] && [ -f /tmp/raop.pid ] && /raop_start.sh nachjustieren ) &
  ( sleep 15; [ "$(cat /tmp/raop_session 2>/dev/null)" = "$$" ] && [ -f /tmp/raop.pid ] && /raop_start.sh nachjustieren ) &
fi

# Protokoll klein halten
( while kill -0 "$(cat /tmp/raop.pid 2>/dev/null)" 2>/dev/null; do
    sleep 60; : > /tmp/raop.log
  done ) &
