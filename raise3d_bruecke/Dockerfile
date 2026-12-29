FROM alpine:3.23
RUN apk add --no-cache python3 py3-aiohttp py3-cryptography ca-certificates
COPY bruecke.py /bruecke.py
CMD ["python3", "-u", "/bruecke.py"]
