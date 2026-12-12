# Offizielles Shairport-Sync-Image (AirPlay 2, MQTT, Dummy-Ausgabe, NQPTP, Avahi)
ARG BUILD_FROM
FROM mikebrady/shairport-sync:latest
COPY start.sh /start.sh
RUN chmod 755 /start.sh
ENTRYPOINT ["/start.sh"]
