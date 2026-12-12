#!/bin/sh
# Wird von Shairport Sync vor Wiedergabebeginn aufgerufen: startet die AirPlay-Weiterleitung zum Yamaha.
. /tmp/raop.env
/raop_stop.sh
echo "Weiterleitung startet -> ${YAMAHA_IP}" > /proc/1/fd/1
nohup /usr/local/bin/cliraop -v 100 -l "${RAOP_FRAMES}" -d "${RAOP_DEBUG}" "${YAMAHA_IP}" /tmp/raop.fifo \
  > /proc/1/fd/1 2>&1 &
echo $! > /tmp/raop.pid
