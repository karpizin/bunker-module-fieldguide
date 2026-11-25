FROM python:3.12-alpine@sha256:e064671ca452259bab50e8e2c7bd896e39e9a343bb06ca25234adf6fe18d0fc7

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    FIELDGUIDE_LISTEN_HOST=0.0.0.0 \
    FIELDGUIDE_LISTEN_PORT=8099 \
    TESSDATA_PREFIX=/usr/share/tessdata

RUN addgroup -S fieldguide && adduser -S -G fieldguide fieldguide
RUN apk add --no-cache \
    djvulibre=3.5.30-r0 \
    poppler-utils=25.12.0-r1 \
    tesseract-ocr=5.5.2-r0
COPY scripts/install-tessdata.py /tmp/install-tessdata.py
RUN python /tmp/install-tessdata.py && rm /tmp/install-tessdata.py
WORKDIR /app
COPY requirements-ingest.txt /app/requirements-ingest.txt
RUN pip install --no-cache-dir --require-hashes --only-binary=:all: -r /app/requirements-ingest.txt
COPY fieldguide /app/fieldguide
USER fieldguide
EXPOSE 8099
HEALTHCHECK --interval=30s --timeout=3s --start-period=5s \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8099/health/ready', timeout=2)" || exit 1
CMD ["python", "-m", "fieldguide.app"]
