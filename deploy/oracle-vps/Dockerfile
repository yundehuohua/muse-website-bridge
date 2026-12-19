FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    HOST=0.0.0.0 \
    PORT=8765 \
    MUSE_SERVER_DATA_DIR=/data

WORKDIR /app
COPY server /app/server

RUN useradd --create-home --uid 10001 muse \
    && mkdir -p /data \
    && chown -R muse:muse /app /data

USER muse
EXPOSE 8765
VOLUME ["/data"]

HEALTHCHECK --interval=30s --timeout=5s --start-period=5s --retries=3 \
  CMD python3 -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8765/healthz', timeout=3)"

ENTRYPOINT ["python3", "-m", "server", "serve"]
