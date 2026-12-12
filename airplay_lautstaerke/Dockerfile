# Eigener Build von Shairport Sync (AirPlay 2, MQTT, Pipe) mit einer Erweiterung:
# Der Lautsprecher meldet dem Apple TV seine Ausgabe-Verzögerung (audioLatencies),
# damit der Apple TV das Bild selbst passend zurückhält – wie bei einem echten AirPlay-Lautsprecher.
FROM alpine:3.23
ARG BUILD_ARCH
ARG SPS_VERSION=5.8.2
ARG NQPTP_BRANCH=main
ARG LIBRAOP_REV=cf7da9e912f5f0de46886a1bf9f27121eda1dbc1
# gemeldete Ausgabe-Verzögerung in Mikrosekunden
ARG AP2_OUTPUT_LATENCY_US=1450000

RUN apk add --no-cache \
      build-base autoconf automake libtool pkgconf git linux-headers xxd \
      avahi avahi-dev dbus libconfig-dev libgcrypt-dev libplist-dev libplist-util openssl-dev \
      libsodium-dev mosquitto-dev popt-dev soxr-dev ffmpeg-dev util-linux-dev \
      curl gcompat libstdc++ libatomic libgcc mosquitto-clients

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
      --with-metadata --with-metadata-pipe --with-pipe --with-dummy --with-mqtt-client --with-soxr \
 && make -j4 && make install \
 && rm -rf /src/sps/.git

# AirPlay-Sender für die Weiterleitung zum Yamaha (cliraop aus philippe44/libraop, glibc -> gcompat)
RUN case "${BUILD_ARCH}" in \
      amd64) RAOP_ARCH=x86_64 ;; \
      *) RAOP_ARCH=aarch64 ;; \
    esac \
 && curl -fsSL -o /usr/local/bin/cliraop \
      "https://raw.githubusercontent.com/philippe44/libraop/${LIBRAOP_REV}/bin/cliraop-linux-${RAOP_ARCH}" \
 && chmod 755 /usr/local/bin/cliraop

RUN rm -f /etc/avahi/services/*.service && mkdir -p /run/dbus

COPY start.sh raop_start.sh raop_stop.sh raop_watch.sh versatz_listener.sh /
RUN chmod 755 /start.sh /raop_start.sh /raop_stop.sh /raop_watch.sh /versatz_listener.sh
ENTRYPOINT ["/start.sh"]
