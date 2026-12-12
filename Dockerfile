# Alternativa a systemd: el bot en un contenedor.
#   docker compose up -d --build
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    TZ=Europe/Madrid \
    DB_PATH=/data/espaciador.db

RUN apt-get update \
 && apt-get install -y --no-install-recommends tzdata ca-certificates \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY bot.py ./
COPY espaciador ./espaciador

RUN useradd --system --uid 10001 --home /app bot \
 && mkdir -p /data && chown -R bot:bot /data /app
USER bot

VOLUME ["/data"]

# Diagnóstico: docker compose run --rm espaciador --doctor
ENTRYPOINT ["python", "bot.py"]
