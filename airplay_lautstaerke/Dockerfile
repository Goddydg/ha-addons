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

COPY start.sh raop_sender.py versatz_listener.sh klang_listener.sh /
RUN chmod 755 /start.sh /raop_sender.py /versatz_listener.sh /klang_listener.sh
ENTRYPOINT ["/start.sh"]
