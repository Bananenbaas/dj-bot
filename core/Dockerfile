# syntax=docker/dockerfile:1
FROM python:3.12-slim

RUN apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/*

RUN useradd --create-home --uid 1000 djbot && mkdir -p /data && chown djbot:djbot /data

WORKDIR /app
COPY requirements.lock .
RUN pip install --no-cache-dir -r requirements.lock
COPY djbot ./djbot
RUN python -m compileall -q djbot

USER djbot
ENV DJBOT_DATA_DIR=/data \
    PYTHONUNBUFFERED=1 \
    TZ=Europe/Amsterdam

VOLUME /data
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s \
    CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8080/healthz', timeout=4).status == 200 else 1)"
CMD ["python", "-m", "djbot.main"]
