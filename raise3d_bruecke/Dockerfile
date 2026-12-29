FROM python:3.13-slim-bookworm
ENV TZ=Europe/Berlin
RUN apt-get update \
 && apt-get install -y --no-install-recommends chromium fonts-liberation libatomic1 \
 && rm -rf /var/lib/apt/lists/* \
 && pip install --no-cache-dir "aiohttp==3.*" "paho-mqtt==2.*" tzdata pillow cryptography "playwright==1.66.*"
RUN "$(python3 -c "import playwright,os;print(os.path.join(os.path.dirname(playwright.__file__),'driver','node'))")" --version && chromium --version
COPY bruecke.py meldungen.py waechter.py /
CMD ["python3", "-u", "/bruecke.py"]
