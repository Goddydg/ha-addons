# Eigener Build von Shairport Sync (AirPlay 2, MQTT, Pipe) mit einer Erweiterung:
# Der Lautsprecher meldet dem Apple TV seine Ausgabe-Verzögerung (audioLatencies),
# damit der Apple TV das Bild selbst passend zurückhält – wie bei einem echten AirPlay-Lautsprecher.
FROM alpine:3.23
ARG BUILD_ARCH
ARG SPS_VERSION=5.8.2
ARG NQPTP_BRANCH=main
# gemeldete Ausgabe-Verzögerung in Mikrosekunden
ARG AP2_OUTPUT_LATENCY_US=100000

RUN apk add --no-cache \
      build-base autoconf automake libtool pkgconf git linux-headers xxd \
      avahi avahi-dev dbus libconfig-dev libgcrypt-dev libplist-dev libplist-util openssl-dev \
      libsodium-dev mosquitto-dev popt-dev soxr-dev ffmpeg-dev util-linux-dev \
      curl mosquitto-clients python3

# NQPTP (Zeitgeber für AirPlay 2)
RUN git clone --depth=1 -b "${NQPTP_BRANCH}" https://github.com/mikebrady/nqptp /src/nqptp \
 && cd /src/nqptp && autoreconf -i && ./configure && make && cp nqptp /usr/local/bin/nqptp

# Shairport Sync mit gemeldeter Verzögerung
COPY audio_latencies.xml /src/audio_latencies.xml
RUN git clone --depth=1 -b "${SPS_VERSION}" https://github.com/mikebrady/shairport-sync /src/sps \
 && cd /src/sps \
 && sed "s/OUTPUT_LATENCY_US/${AP2_OUTPUT_LATENCY_US}/g" /src/audio_latencies.xml > /tmp/lat.xml \
 && awk 'FNR==NR { ins = ins $0 "\n"; next } /key values for initialVolume/ && !done { printf "%s", ins; done=1 } { print }' \
      /tmp/lat.xml plists/get_info_response.xml > /tmp/info.xml \
 && mv /tmp/info.xml plists/get_info_response.xml \
 && grep -q outputLatencyMicros plists/get_info_response.xml \
 && autoreconf -i \
 && ./configure --sysconfdir=/etc --with-avahi --with-ssl=openssl --with-airplay-2 \
      --with-metadata --with-metadata-pipe --with-pipe --with-blockaudio --with-dummy --with-mqtt-client --with-soxr \
 && make -j4 && make install \
 && rm -rf /src/sps/.git

RUN rm -f /etc/avahi/services/*.service && mkdir -p /run/dbus

# Klangregelung (Bass/Höhen) als kleine C-Bibliothek für den Sender
COPY klang.c /src/klang.c
RUN gcc -O2 -shared -fPIC -o /usr/local/lib/libklang.so /src/klang.c -lm

# ---------- Spiegel-Empfänger (iPhone-Bildschirmsynchronisierung) ----------
# UxPlay: AirPlay-Spiegel-Empfänger; Bild und Ton werden per RTP lokal weitergereicht
ARG UXPLAY_REF=master
RUN apk add --no-cache cmake gstreamer-dev gst-plugins-base-dev gst-plugins-base gst-plugins-good \
      gst-plugins-bad gst-plugins-ugly gst-libav avahi-compat-libdns_sd ffmpeg py3-pip \
 && git clone --depth=1 -b "${UXPLAY_REF}" https://github.com/FDH2/UxPlay /src/uxplay \
 && cd /src/uxplay && mkdir build && cd build \
 && cmake .. -DUSE_DNS_SD=ON -DNO_X11_DEPS=ON -DCMAKE_BUILD_TYPE=Release \
 && make -j4 && make install \
 && rm -rf /src/uxplay

# pyatv zum Abspielen des Bildes auf dem Apple TV – Stand aus Pull-Request #2846,
# der das Abspielen per URL auf tvOS 26/27 repariert (in pyatv 0.18.0 noch defekt)
ARG PYATV_REF=8848ad3fd9ae46b8eb733bfc667b536a28f04c5a
RUN python3 -m venv /opt/venv \
 && /opt/venv/bin/pip install --no-cache-dir "https://github.com/postlund/pyatv/archive/${PYATV_REF}.tar.gz" \
 && /opt/venv/bin/pip install --no-cache-dir "srptools==1.0.1" \
 && F="$(/opt/venv/bin/python3 -c 'import pyatv.support.http as h; print(h.__file__)')" \
 && sed -i 's/^\([[:space:]]*\)print(/\1pass  # print(/' "$F" \
 && ! grep -q '^[[:space:]]*print(' "$F"
# (der Pull-Request-Stand gibt jede AirPlay-Anfrage per print aus – alle 2 s „/feedback“, flutet das Protokoll)

# ---------- YouTube direkt auf den Apple TV (ab 5.4.0) ----------
# yt-dlp braucht für YouTube eine JavaScript-Laufzeit (Node.js); wird beim Start der App aktualisiert
RUN apk add --no-cache nodejs \
 && /opt/venv/bin/pip install --no-cache-dir "yt-dlp[default]"

COPY start.sh raop_sender.py versatz_listener.sh klang_listener.sh spiegel.py spiegel_versatz_listener.sh youtube.py ausgabe.py testton.py /
RUN chmod 755 /start.sh /raop_sender.py /versatz_listener.sh /klang_listener.sh /spiegel.py /spiegel_versatz_listener.sh /youtube.py /ausgabe.py /testton.py
ENTRYPOINT ["/start.sh"]
