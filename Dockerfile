FROM python:3.12-slim-bookworm

# System deps: tesseract (+ Hebrew/English language data), Ghostscript (PDF->PNG), ImageMagick (preprocess/crop).
RUN apt-get update && apt-get install -y --no-install-recommends \
        tesseract-ocr tesseract-ocr-heb tesseract-ocr-eng \
        ghostscript \
        imagemagick \
    && rm -rf /var/lib/apt/lists/*

# Debian's imagemagick package ships "convert"/"identify" as separate binaries, not the
# IM7-style "magick" dispatcher this app's engine.py shells out to. Shim it so "magick <sub> ..."
# dispatches to the matching binary (and bare "magick <options>..." behaves like "convert").
RUN printf '%s\n' '#!/bin/sh' \
        'case "$1" in' \
        '  identify|convert|mogrify|compare|composite|montage|display|animate|stream)' \
        '    cmd="$1"; shift; exec "$cmd" "$@" ;;' \
        '  *) exec convert "$@" ;;' \
        'esac' > /usr/local/bin/magick \
    && chmod +x /usr/local/bin/magick

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .

# Persisted outside the image, shared across API + worker replicas:
#   .data/     SQLite document library + OCR result cache (ocr_app/storage.py)
#   .uploads/  files waiting to be picked up by a worker (ocr_app/queue.py)
#   .knowledge/ per-role knowledge added from the UI
VOLUME ["/app/.data", "/app/.uploads", "/app/.knowledge"]

ENV OCR_HOST=0.0.0.0 \
    OCR_PORT=8765 \
    PYTHONUNBUFFERED=1
EXPOSE 8765

# docker-compose overrides this with ["python3", "worker.py"] for worker containers.
CMD ["python3", "server.py"]
