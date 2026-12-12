#!/bin/sh
# Startet Shairport Sync als AirPlay-2-Lautsprecher. Der Ton geht per AirPlay (cliraop) an den Yamaha,
# die Lautstärke wird per MQTT an Home Assistant gemeldet.
set -e

OPTS=/data/options.json
json_str()  { sed -n "s/.*\"$1\" *: *\"\([^\"]*\)\".*/\1/p" "$2" | head -n1; }
json_raw()  { sed -n "s/.*\"$1\" *: *\([^,}]*\).*/\1/p" "$2" | head -n1 | tr -d ' "'; }

NAME="$(json_str airplay_name "$OPTS")";            [ -n "$NAME" ]  || NAME="Küche"
TOPIC="$(json_str mqtt_topic "$OPTS")";             [ -n "$TOPIC" ] || TOPIC="kueche_lautstaerke"
FORWARD="$(json_raw weiterleitung "$OPTS")";        [ -n "$FORWARD" ] || FORWARD=true
YAMAHA_IP="$(json_str yamaha_ip "$OPTS")"
RAOP_MS="$(json_raw weiterleitung_latenz_ms "$OPTS")"; [ -n "$RAOP_MS" ] || RAOP_MS=1000
ADVANCE="$(json_raw ton_vorziehen_sekunden "$OPTS")";  [ -n "$ADVANCE" ] || ADVANCE=1.0
VERBOSE="$(json_raw protokoll_ausfuehrlich "$OPTS")"

# MQTT-Zugangsdaten vom Supervisor holen (Mosquitto-App)
SVC=/tmp/mqtt.json
curl -fsS -H "Authorization: Bearer ${SUPERVISOR_TOKEN}" http://supervisor/services/mqtt -o "$SVC" 2>/dev/null \
  || curl -fsS -H "Authorization: Bearer ${SUPERVISOR_TOKEN}" http://172.30.32.2/services/mqtt -o "$SVC"
MQTT_USER="$(json_str username "$SVC")"
MQTT_PASS="$(json_str password "$SVC")"
MQTT_PORT="$(sed -n 's/.*"port" *: *\([0-9]*\).*/\1/p' "$SVC" | head -n1)"; [ -n "$MQTT_PORT" ] || MQTT_PORT=1883
rm -f "$SVC"
if [ -z "$MQTT_USER" ]; then
  echo "FEHLER: Keine MQTT-Zugangsdaten vom Supervisor erhalten. Läuft die Mosquitto-App?"
  exit 1
fi

LOGV=0; [ "$VERBOSE" = "true" ] && LOGV=1

if [ "$FORWARD" = "true" ] && [ -n "$YAMAHA_IP" ]; then
  BACKEND_BLOCK="  output_backend = \"pipe\";
  audio_backend_latency_offset_in_seconds = -${ADVANCE};"
  PIPE_BLOCK="pipe = {
  name = \"/tmp/raop.fifo\";
  output_rate = 44100;
  output_format = \"S16_LE\";
  output_channels = 2;
  audio_backend_latency_offset_in_seconds = -${ADVANCE};
};
sessioncontrol = {
  run_this_before_play_begins = \"/raop_start.sh\";
  run_this_after_play_ends = \"/raop_stop.sh\";
  wait_for_completion = \"no\";
};"
  RAOP_FRAMES=$(( RAOP_MS * 441 / 10 ))
  cat > /tmp/raop.env <<ENV
YAMAHA_IP=${YAMAHA_IP}
RAOP_FRAMES=${RAOP_FRAMES}
RAOP_DEBUG=$(( LOGV * 2 ))
ENV
  MODE="Weiterleitung an ${YAMAHA_IP} (Latenz ${RAOP_MS} ms, Ton ${ADVANCE} s vorgezogen)"
else
  BACKEND_BLOCK="  output_backend = \"dummy\";"
  PIPE_BLOCK=""
  MODE="nur Lautstärke (keine Tonausgabe)"
fi

cat > /etc/shairport-sync.conf <<CONF
general = {
  name = "${NAME}";
${BACKEND_BLOCK}
  ignore_volume_control = "yes";
  six_channel_mode = "off";
  eight_channel_mode = "off";
};
${PIPE_BLOCK}
metadata = {
  enabled = "yes";
  include_cover_art = "no";
  pipe_name = "/tmp/shairport-sync-metadata";
};
mqtt = {
  enabled = "yes";
  hostname = "127.0.0.1";
  port = ${MQTT_PORT};
  username = "${MQTT_USER}";
  password = "${MQTT_PASS}";
  topic = "${TOPIC}";
  publish_parsed = "yes";
  publish_raw = "no";
  publish_cover = "no";
  publish_retain = "no";
  enable_autodiscovery = "no";
};
diagnostics = {
  log_verbosity = ${LOGV};
};
CONF

echo "AirPlay-Name: ${NAME} | ${MODE} | MQTT: 127.0.0.1:${MQTT_PORT}, Topic ${TOPIC}/volume"
if [ "$FORWARD" = "true" ] && [ -n "$YAMAHA_IP" ]; then
  /raop_watch.sh &
fi
cd /
exec /run.sh
