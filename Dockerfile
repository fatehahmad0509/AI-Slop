# Single stage on purpose: every dependency in requirements.txt ships a manylinux wheel,
# so no compiler is needed and a builder stage would not shrink the image.
FROM python:3.12.8-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_NO_CACHE_DIR=1

# Same layout as the repo: backend/config.py derives BASE_DIR (/app) from its own location and
# main.py serves BASE_DIR/frontend, so both directories must sit side by side under WORKDIR.
WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY backend ./backend
COPY frontend ./frontend

# Unprivileged user; the app writes nothing to disk (uploads are processed in memory).
RUN useradd --system --uid 10001 --no-create-home --shell /usr/sbin/nologin appuser
USER appuser

EXPOSE 8000

# GET /health never calls Groq and is not rate limited.
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD ["python", "-c", "import os,urllib.request; urllib.request.urlopen('http://127.0.0.1:%s/health' % os.environ.get('PORT', '8000'), timeout=3)"]

# BEHIND_CLOUDFLARE is unset here, so the default false applies (CF-Connecting-IP is ignored; correct when
# the container is reached directly). Set it to true only behind Cloudflare.
# --workers 1: rate-limit counters live in memory. "exec" lets uvicorn receive SIGTERM directly.
CMD ["sh", "-c", "exec uvicorn backend.main:app --host 0.0.0.0 --port ${PORT:-8000} --workers 1 --timeout-keep-alive 5"]
