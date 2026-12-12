#!/bin/sh
# Startet Shairport Sync als stummen AirPlay-2-Lautsprecher, der die Lautstärke per MQTT meldet.
set -e

OPTS=/data/options.json
json_get() { sed -n "s/.*\"$1\" *: *\"\([^\"]*\)\".*/\1/p" "$2" | head -n1; }

NAME="$(json_get airplay_name "$OPTS")"
TOPIC="$(json_get mqtt_topic "$OPTS")"
[ -n "$NAME" ] || NAME="Küche Lautstärke"
[ -n "$TOPIC" ] || TOPIC="kueche_lautstaerke"

# MQTT-Zugangsdaten vom Supervisor holen (Mosquitto-Add-on)
SVC=/tmp/mqtt.json
curl -fsS -H "Authorization: Bearer ${SUPERVISOR_TOKEN}" http://supervisor/services/mqtt -o "$SVC" 2>/dev/null \
  || curl -fsS -H "Authorization: Bearer ${SUPERVISOR_TOKEN}" http://172.30.32.2/services/mqtt -o "$SVC"
MQTT_USER="$(json_get username "$SVC")"
MQTT_PASS="$(json_get password "$SVC")"
MQTT_PORT="$(sed -n 's/.*"port" *: *\([0-9]*\).*/\1/p' "$SVC" | head -n1)"
[ -n "$MQTT_PORT" ] || MQTT_PORT=1883
rm -f "$SVC"
if [ -z "$MQTT_USER" ]; then
  echo "FEHLER: Keine MQTT-Zugangsdaten vom Supervisor erhalten. Läuft das Mosquitto-Add-on?"
  exit 1
fi

cat > /etc/shairport-sync.conf <<CONF
general = {
  name = "${NAME}";
  output_backend = "dummy";
  six_channel_mode = "off";
  eight_channel_mode = "off";
};
metadata = {
  enabled = "yes";
  include_cover_art = "no";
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
CONF

echo "AirPlay-Name: ${NAME} | MQTT: 127.0.0.1:${MQTT_PORT}, Topic ${TOPIC}/volume"
cd /
exec /run.sh
