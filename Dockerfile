# Bookdozer — CPU image (Kokoro-82M ONNX narration). Runs on any x86-64/arm64 Linux host.
# For the NVIDIA Qwen3-TTS engine see deploy/docker/Dockerfile.gpu.
FROM python:3.12-slim

RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg libsndfile1 tini \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.lock ./
RUN pip install --no-cache-dir -r requirements.lock
COPY pyproject.toml README.md LICENSE ./
COPY bookdozer ./bookdozer
COPY deploy/docker/entrypoint.sh /usr/local/bin/bookdozer-entrypoint
RUN pip install --no-cache-dir --no-deps . \
 && chmod 0755 /usr/local/bin/bookdozer-entrypoint \
 && mkdir -p /data /books /audiobooks

# Container defaults live in a defaults file, so the in-app setup (/data/config.json) and BOOKDOZER_<KEY>
# variables can override them. The service runs as PUID:PGID (default 1000:1000).
COPY deploy/docker/defaults.json /app/container-defaults.json
ENV BOOKDOZER_DEFAULTS_FILE=/app/container-defaults.json \
    HOME=/data \
    PYTHONUNBUFFERED=1

VOLUME ["/data"]
EXPOSE 8787
HEALTHCHECK --interval=60s --timeout=5s --start-period=180s \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8787/healthz', timeout=4).status == 200 else 1)"
ENTRYPOINT ["tini", "--", "bookdozer-entrypoint", "bookdozer"]
CMD ["serve", "--log-stdout"]
