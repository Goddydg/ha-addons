#!/bin/sh
# Feinausgleich für den Ton der iPhone-Spiegelung (positiv = Ton früher), per MQTT <topic>/spiegel_versatz/set.
# Wird laufend vom Sender gelesen, kein Neustart nötig. Aktueller Wert unter <topic>/spiegel_versatz.
. /tmp/mqtt.env
FILE=/data/spiegel_versatz
[ -f "$FILE" ] || echo "0.000" > "$FILE"
pub() { mosquitto_pub -h 127.0.0.1 -p "$MQTT_PORT" -u "$MQTT_USER" -P "$MQTT_PASS" -r -t "${TOPIC}/spiegel_versatz" -m "$1"; }
sleep 3
pub "$(cat "$FILE")"
while true; do
  mosquitto_sub -h 127.0.0.1 -p "$MQTT_PORT" -u "$MQTT_USER" -P "$MQTT_PASS" -t "${TOPIC}/spiegel_versatz/set" | \
  while IFS= read -r val; do
    val="$(echo "$val" | tr ',' '.' | tr -d ' ')"
    case "$val" in
      ''|*[!0-9.-]*) echo "Spiegel-Versatz ignoriert (kein Zahlenwert): $val"; continue ;;
    esac
    ok="$(awk -v v="$val" 'BEGIN { print (v >= -5 && v <= 5) ? 1 : 0 }')"
    [ "$ok" = 1 ] || { echo "Spiegel-Versatz ignoriert (außerhalb -5 bis 5 s): $val"; continue; }
    val="$(awk -v v="$val" 'BEGIN { printf "%.3f", v }')"
    echo "$val" > "$FILE"
    echo "Neuer Spiegel-Versatz: ${val} s"
    pub "$val"
  done
  sleep 5
done
