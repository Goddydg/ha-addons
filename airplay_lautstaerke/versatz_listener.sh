#!/bin/sh
# Empfängt neue Versatz-Werte per MQTT (<topic>/versatz/set), speichert sie und startet
# Shairport Sync mit dem neuen Wert neu. Der aktuelle Wert wird unter <topic>/versatz gemeldet.
. /tmp/mqtt.env
pub() { mosquitto_pub -h 127.0.0.1 -p "$MQTT_PORT" -u "$MQTT_USER" -P "$MQTT_PASS" -r -t "${TOPIC}/versatz" -m "$1"; }
sleep 3
pub "$(cat /data/versatz)"
while true; do
  mosquitto_sub -h 127.0.0.1 -p "$MQTT_PORT" -u "$MQTT_USER" -P "$MQTT_PASS" -t "${TOPIC}/versatz/set" | \
  while IFS= read -r val; do
    val="$(echo "$val" | tr ',' '.' | tr -d ' ')"
    case "$val" in
      ''|*[!0-9.-]*) echo "Versatz ignoriert (kein Zahlenwert): $val"; continue ;;
    esac
    ok="$(awk -v v="$val" 'BEGIN { print (v >= -1 && v <= 3) ? 1 : 0 }')"
    [ "$ok" = 1 ] || { echo "Versatz ignoriert (außerhalb -1 bis 3 s): $val"; continue; }
    val="$(awk -v v="$val" 'BEGIN { printf "%.3f", v }')"
    old="$(awk -v v="$(cat /data/versatz)" 'BEGIN { printf "%.3f", v }')"
    if [ "$val" = "$old" ]; then pub "$val"; continue; fi
    echo "$val" > /data/versatz
    echo "Neuer Versatz: ${val} s"
    pub "$val"
    # der Sender liest den Wert laufend selbst ein – kein Neustart nötig
  done
  sleep 5
done
