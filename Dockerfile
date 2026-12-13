FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PORT=8765 \
    CLIPDOCK_HOST=0.0.0.0 \
    CLIPDOCK_TMP_DIR=/tmp/clipdock_downloads

# Install ffmpeg + ca-certificates for 1080P/4K merging & MP3 conversion
RUN apt-get update && \
    apt-get install -y --no-install-recommends ffmpeg ca-certificates && \
    rm -rf /var/lib/apt/lists/* && \
    pip install --no-cache-dir --upgrade pip yt-dlp

# Run as non-root user for security
RUN useradd -m -u 10001 clipdock && \
    mkdir -p /app /tmp/clipdock_downloads && \
    chown -R clipdock:clipdock /app /tmp/clipdock_downloads

WORKDIR /app
COPY --chown=clipdock:clipdock server.py ./
COPY --chown=clipdock:clipdock static ./static

USER clipdock

EXPOSE 8765

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD python3 -c "import os, urllib.request; urllib.request.urlopen(f'http://127.0.0.1:{os.environ.get(\"PORT\", \"8765\")}/api/health', timeout=3)" || exit 1

CMD ["python3", "server.py"]
