# Force fresh build - 2026-11-28-v3
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    BUILD_VERSION=2026112803

# Instala dependências do sistema (ffmpeg para converter, espeak para TTS)
RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg espeak-ng curl ca-certificates \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Copia requirements e instala
COPY server/api/requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt

# Copia código
COPY audioflow /app/audioflow
COPY server /app/server

# Railway injeta PORT (normalmente 8080). O Render usa 10000. O padrão é 8000.
ENV PORT=8000
EXPOSE 8000

CMD ["sh", "-c", "exec uvicorn server.api.app:app --host 0.0.0.0 --port ${PORT:-8000}"]
