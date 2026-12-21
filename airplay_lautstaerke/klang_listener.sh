#!/bin/sh
# Empfängt Bass/Höhen per MQTT (<topic>/bass/set, <topic>/hoehen/set, Werte in dB, -10 bis +10)
# und die Balance (<topic>/balance/set, -10 = ganz links, 0 = Mitte, +10 = ganz rechts),
# speichert sie in /data/klang_<name> und meldet sie unter <topic>/<name> zurück. Der Sender übernimmt die Werte ohne Neustart.
. /tmp/mqtt.env
pub() { mosquitto_pub -h 127.0.0.1 -p "$MQTT_PORT" -u "$MQTT_USER" -P "$MQTT_PASS" -r -t "${TOPIC}/$1" -m "$2"; }
sleep 3
pub bass "$(cat /data/klang_bass)"
pub hoehen "$(cat /data/klang_hoehen)"
pub balance "$(cat /data/klang_balance)"
while true; do
  mosquitto_sub -h 127.0.0.1 -p "$MQTT_PORT" -u "$MQTT_USER" -P "$MQTT_PASS" -v \
    -t "${TOPIC}/bass/set" -t "${TOPIC}/hoehen/set" -t "${TOPIC}/balance/set" | \
  while IFS=' ' read -r topic val; do
    case "$topic" in
      */bass/set)   name=bass ;;
      */hoehen/set) name=hoehen ;;
      */balance/set) name=balance ;;
      *) continue ;;
    esac
    val="$(echo "$val" | tr ',' '.' | tr -d ' ')"
    case "$val" in
      ''|*[!0-9.-]*) echo "Klang ignoriert (kein Zahlenwert): $val"; continue ;;
    esac
    ok="$(awk -v v="$val" 'BEGIN { print (v >= -10 && v <= 10) ? 1 : 0 }')"
    [ "$ok" = 1 ] || { echo "Klang ignoriert (außerhalb -10 bis +10): $val"; continue; }
    val="$(awk -v v="$val" 'BEGIN { printf "%.1f", v }')"
    echo "$val" > "/data/klang_${name}"
    pub "$name" "$val"
  done
  sleep 5
done
