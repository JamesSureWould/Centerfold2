FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    MEDIA_DIR=/data/media \
    DB_PATH=/data/db/catalog.db \
    APP_HOST=0.0.0.0 \
    APP_PORT=8000

WORKDIR /app

# Install ffmpeg for video thumbnails/metadata and ca-certificates for HTTPS downloads
RUN apt-get update && apt-get install -y --no-install-recommends \
        ffmpeg \
        ca-certificates \
        curl \
    && rm -rf /var/lib/apt/lists/*

# Install Python runtime dependencies (including yt-dlp and gallery-dl)
COPY requirements.txt /app/requirements.txt
RUN pip install --upgrade pip && pip install -r /app/requirements.txt

# Copy application source and frontend assets
COPY app /app/app
COPY templates /app/templates
COPY static /app/static

# Prepare persistent volume mount points
RUN mkdir -p /data/media/originals /data/media/thumbs /data/media/staging /data/db

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD curl -fsS http://127.0.0.1:8000/health || exit 1

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
