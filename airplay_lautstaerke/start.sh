#!/bin/sh
# Startet Shairport Sync als AirPlay-2-Lautsprecher. Der Ton geht per AirPlay (cliraop) an den Yamaha,
# die Lautstärke wird per MQTT an Home Assistant gemeldet.
# Der Versatz (Ton vorziehen) lässt sich live per MQTT ändern: <topic>/versatz/set
set -e

OPTS=/data/options.json
json_str()  { sed -n "s/.*\"$1\" *: *\"\([^\"]*\)\".*/\1/p" "$2" | head -n1; }
json_raw()  { sed -n "s/.*\"$1\" *: *\([^,}]*\).*/\1/p" "$2" | head -n1 | tr -d ' "'; }

NAME="$(json_str airplay_name "$OPTS")";            [ -n "$NAME" ]  || NAME="Küche"
TOPIC="$(json_str mqtt_topic "$OPTS")";             [ -n "$TOPIC" ] || TOPIC="kueche_lautstaerke"
FORWARD="$(json_raw weiterleitung "$OPTS")";        [ -n "$FORWARD" ] || FORWARD=true
YAMAHA_IP="$(json_str yamaha_ip "$OPTS")"
RAOP_MS="$(json_raw weiterleitung_latenz_ms "$OPTS")"; [ -n "$RAOP_MS" ] || RAOP_MS=1000
OPT_ADVANCE="$(json_raw ton_vorziehen_sekunden "$OPTS")"; [ -n "$OPT_ADVANCE" ] || OPT_ADVANCE=1.0
VERBOSE="$(json_raw protokoll_ausfuehrlich "$OPTS")"
# Neue Geräte-Kennung für „Küche Ton“ (zählt hoch): der Apple TV meldet ihn dann als neues Gerät an
KENNUNG="$(json_raw airplay_kennung "$OPTS")";     [ -n "$KENNUNG" ] || KENNUNG=0
SPIEGEL="$(json_raw spiegel "$OPTS")";              [ -n "$SPIEGEL" ] || SPIEGEL=true
SPIEGEL_NAME="$(json_str spiegel_name "$OPTS")";    [ -n "$SPIEGEL_NAME" ] || SPIEGEL_NAME="Küche Fernsehen"
SPIEGEL_GROESSE="$(json_str spiegel_aufloesung "$OPTS")"; [ -n "$SPIEGEL_GROESSE" ] || SPIEGEL_GROESSE="1280x720"
SPIEGEL_STANDARD_VERZOEGERUNG="$(json_raw spiegel_standard_verzoegerung "$OPTS")"; [ -n "$SPIEGEL_STANDARD_VERZOEGERUNG" ] || SPIEGEL_STANDARD_VERZOEGERUNG=4.0
SPIEGEL_APPLE_TV_IP="$(json_str spiegel_apple_tv_ip "$OPTS")"
YOUTUBE="$(json_raw youtube "$OPTS")";              [ -n "$YOUTUBE" ] || YOUTUBE=true
YOUTUBE_MAX_HOEHE="$(json_str youtube_max_hoehe "$OPTS")"; [ -n "$YOUTUBE_MAX_HOEHE" ] || YOUTUBE_MAX_HOEHE="$(json_raw youtube_max_hoehe "$OPTS")"; [ -n "$YOUTUBE_MAX_HOEHE" ] || YOUTUBE_MAX_HOEHE=1080
export YOUTUBE_MAX_HOEHE
export SPIEGEL_NAME SPIEGEL_GROESSE SPIEGEL_STANDARD_VERZOEGERUNG SPIEGEL_APPLE_TV_IP

# Versatz: zuletzt per Schieberegler gesetzter Wert hat Vorrang vor der Option.
# Wird die Option geändert, gilt wieder die Option.
if [ -f /data/versatz ] && [ "$(cat /data/versatz_option 2>/dev/null)" = "$OPT_ADVANCE" ]; then
  :
else
  echo "$OPT_ADVANCE" > /data/versatz
  echo "$OPT_ADVANCE" > /data/versatz_option
fi

# Klangregelung (Bass/Höhen in dB, Balance -10..+10), bleibt über Neustarts erhalten
[ -f /data/klang_bass ]   || echo "0.0" > /data/klang_bass
[ -f /data/klang_hoehen ] || echo "0.0" > /data/klang_hoehen
[ -f /data/klang_balance ] || echo "0.0" > /data/klang_balance
[ -f /data/klang_tauschen ] || echo "0" > /data/klang_tauschen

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
cat > /tmp/mqtt.env <<ENV
MQTT_PORT=${MQTT_PORT}
MQTT_USER='${MQTT_USER}'
MQTT_PASS='${MQTT_PASS}'
TOPIC='${TOPIC}'
ENV

LOGV=0; [ "$VERBOSE" = "true" ] && LOGV=1
FWD=0; [ "$FORWARD" = "true" ] && [ -n "$YAMAHA_IP" ] && FWD=1

export YAMAHA_IP RAOP_LATENCY_MS="$RAOP_MS" RAOP_DEBUG="$LOGV"

write_config() {
  ADVANCE="$(cat /data/versatz)"
  if [ "$FWD" = 1 ]; then
    BACKEND_BLOCK="  output_backend = \"blockaudio\";"
    PIPE_BLOCK="blockaudio = {
  name = \"/tmp/blockaudio\";
  output_rate = 44100;
  output_format = \"S16_LE\";
  output_channels = 2;
  audio_backend_buffer_desired_length_in_seconds = 1.2;
};"
    MODE="zeitgenaue Weiterleitung an ${YAMAHA_IP} (Puffer ${RAOP_MS} ms, Ausgleich ${ADVANCE} s)"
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
  airplay_device_id_offset = ${KENNUNG};
  audio_backend_buffer_desired_length_in_seconds = 1.2;
  audio_decoded_buffer_desired_length_in_seconds = 4.0;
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
  echo "AirPlay-Name: ${NAME} | ${MODE} | MQTT: 127.0.0.1:${MQTT_PORT}, Topic ${TOPIC}"
}

# Hintergrunddienste einmalig starten (wie run.sh des Shairport-Sync-Images)
rm -rf /run/dbus/dbus.pid /run/avahi-daemon/pid
dbus-uuidgen --ensure
dbus-daemon --system
avahi-daemon --daemonize --no-chroot
echo "Starte NQPTP"
(/usr/local/bin/nqptp > /dev/null 2>&1) &
while [ ! -f /var/run/avahi-daemon/pid ]; do sleep 1; done

if [ "$FWD" = 1 ]; then
  ( while true; do python3 -u /raop_sender.py; echo "Sender neu gestartet"; sleep 2; done ) &
fi
/versatz_listener.sh &
/klang_listener.sh &
if [ "$FWD" = 1 ]; then
  # Wird „Küche Ton“ gewählt, Fernseher-Lautsprecher am Apple TV abwählen (nur „Küche Ton“)
  ( while true; do AUSGABE_NAME="$NAME" /ausgabe.py; echo "Ausgabe-Wächter neu gestartet"; sleep 5; done ) &
  # Testton für die Balance (MQTT <topic>/testton/set)
  ( while true; do python3 -u /testton.py; echo "Testton-Dienst neu gestartet"; sleep 5; done ) &
fi
if [ "$SPIEGEL" = "true" ] && [ "$FWD" = 1 ]; then
  /spiegel_versatz_listener.sh &
  ( while true; do /spiegel.py; echo "Spiegel-Empfänger neu gestartet"; sleep 3; done ) &
fi
if [ "$YOUTUBE" = "true" ]; then
  (
    # yt-dlp aktuell halten (YouTube ändert öfter etwas) – schlägt das fehl, läuft die eingebaute Version
    echo "Aktualisiere yt-dlp …"
    /opt/venv/bin/pip install -q --no-cache-dir -U "yt-dlp[default]" >/dev/null 2>&1 \
      && echo "yt-dlp $(/opt/venv/bin/python3 -c 'import yt_dlp; print(yt_dlp.version.__version__)')" \
      || echo "yt-dlp-Aktualisierung fehlgeschlagen, nutze eingebaute Version"
    while true; do /youtube.py; echo "YouTube-Dienst neu gestartet"; sleep 3; done
  ) &
fi

set +e
cd /
while true; do
  write_config
  /usr/local/bin/shairport-sync &
  echo $! > /tmp/sps.pid
  wait $!
  echo "Shairport Sync wird neu gestartet"
  # warten, bis die alte AirPlay-Anmeldung im Netz verschwunden ist (sonst taucht "Name (2)" auf)
  sleep 6
done
