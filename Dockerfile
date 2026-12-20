# Hucha para Umbrel (linux/amd64). Solo entra app/ y requirements.txt (ver .dockerignore):
# ni datos, ni claves, ni pruebas.
FROM python:3.12-slim

LABEL org.opencontainers.image.source="https://github.com/Ismaeloul/hucha" \
      org.opencontainers.image.description="Hucha: ahorro y gastos personales" 

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    HUCHA_DB=/data/hucha.db \
    HUCHA_HOST=0.0.0.0 \
    HUCHA_PORT=8000 \
    HUCHA_TZ=Europe/Paris \
    TZ=Europe/Paris \
    HOME=/tmp

RUN apt-get update \
    && apt-get install -y --no-install-recommends tzdata \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /srv
COPY requirements.txt .
RUN pip install -r requirements.txt
COPY app/ app/

# Sin root. 1000:1000 es el dueño de la carpeta de datos en Umbrel.
RUN mkdir -p /data && chown 1000:1000 /data
USER 1000:1000
VOLUME /data
EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/static/icon.svg', timeout=4).status == 200 else 1)"

CMD ["python", "-m", "app"]
