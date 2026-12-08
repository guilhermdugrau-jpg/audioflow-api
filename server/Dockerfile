# Force fresh build - 2026-11-30-v4
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    BUILD_VERSION=2026113004

# Instala dependências do sistema (ffmpeg para converter, espeak para TTS)
RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg espeak-ng curl ca-certificates unzip \
    && rm -rf /var/lib/apt/lists/*

# Deno: runtime JS exigido pelo yt-dlp para resolver desafios do YouTube
RUN curl -fsSL https://deno.land/install.sh | DENO_INSTALL=/usr/local sh \
    && deno --version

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
