FROM python:3.13-slim-bookworm
RUN apt-get update \
 && apt-get install -y --no-install-recommends chromium fonts-liberation \
 && rm -rf /var/lib/apt/lists/* \
 && pip install --no-cache-dir "aiohttp==3.*" cryptography "playwright==1.66.*"
COPY bruecke.py /bruecke.py
CMD ["python3", "-u", "/bruecke.py"]
