FROM python:3.12-slim

RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg curl \
 && rm -rf /var/lib/apt/lists/* \
 && pip install --no-cache-dir yt-dlp

WORKDIR /app
COPY catrave_sonos.py config.json ./
COPY sonos-assets/service-logo.svg ./sonos-assets/
RUN useradd --create-home radio && mkdir -p /app/data && chown -R radio /app
USER radio

EXPOSE 8765
HEALTHCHECK --interval=60s --timeout=5s --retries=3 \
  CMD curl -fs http://127.0.0.1:8765/healthz || exit 1

CMD ["python3", "catrave_sonos.py", "--config", "/app/config.json"]
