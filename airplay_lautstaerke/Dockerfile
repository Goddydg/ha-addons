# Offizielles Shairport-Sync-Image (AirPlay 2, MQTT, Pipe-Ausgabe, NQPTP, Avahi)
FROM mikebrady/shairport-sync:latest
ARG BUILD_ARCH

# cliraop (AirPlay-Sender aus philippe44/libraop) ist für glibc gebaut -> Kompatibilitätsschicht
RUN apk add --no-cache gcompat libstdc++ libatomic libgcc mosquitto-clients \
 || (apk update && apk add --no-cache gcompat libstdc++ libatomic libgcc mosquitto-clients)

ARG LIBRAOP_REV=cf7da9e912f5f0de46886a1bf9f27121eda1dbc1
RUN case "${BUILD_ARCH}" in \
      aarch64) RAOP_ARCH=aarch64 ;; \
      amd64) RAOP_ARCH=x86_64 ;; \
      *) RAOP_ARCH=aarch64 ;; \
    esac \
 && curl -fsSL -o /usr/local/bin/cliraop \
      "https://raw.githubusercontent.com/philippe44/libraop/${LIBRAOP_REV}/bin/cliraop-linux-${RAOP_ARCH}" \
 && chmod 755 /usr/local/bin/cliraop

COPY start.sh raop_start.sh raop_stop.sh raop_watch.sh versatz_listener.sh /
RUN chmod 755 /start.sh /raop_start.sh /raop_stop.sh /raop_watch.sh /versatz_listener.sh
ENTRYPOINT ["/start.sh"]
