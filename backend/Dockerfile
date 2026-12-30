# MusicDL Web 2.5 — Python 后端 + WebUI 静态页
# 构建（在 app/backend 目录下）：
#   docker build --platform linux/amd64 -t musicdl-web:2.5 .
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    MUSICDL_HOST=0.0.0.0 \
    MUSICDL_PORT=3000 \
    MUSICDL_OUTPUT=/app/downloads \
    MUSICDL_CACHE=/app/.cache \
    MUSICDL_SEARCH_TIMEOUT=180 \
    MUSICDL_NETEASE_SEARCH_TIMEOUT=300 \
    MUSICDL_PLAYLIST_TRACK_TIMEOUT=180 \
    MUSICDL_PLAYLIST_SEARCH_WORKERS=4 \
    MUSICDL_PLAYLIST_DOWNLOAD_WORKERS=3 \
    MUSICDL_PLAYLIST_DOWNLOAD_QUEUE=6 \
    SOULSEEK_ENABLED=0

RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg ca-certificates \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt
COPY . /app/backend

RUN mkdir -p /app/downloads /app/.cache
VOLUME ["/app/downloads", "/app/.cache"]
EXPOSE 3000

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:3000/api/health',timeout=4).status==200 else 1)" || exit 1

CMD ["python", "/app/backend/server.py"]
