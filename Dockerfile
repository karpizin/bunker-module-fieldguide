FROM python:3.12-alpine

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    FIELDGUIDE_LISTEN_HOST=0.0.0.0 \
    FIELDGUIDE_LISTEN_PORT=8099

RUN addgroup -S fieldguide && adduser -S -G fieldguide fieldguide
WORKDIR /app
COPY fieldguide /app/fieldguide
USER fieldguide
EXPOSE 8099
HEALTHCHECK --interval=30s --timeout=3s --start-period=5s \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8099/health/ready', timeout=2)" || exit 1
CMD ["python", "-m", "fieldguide.app"]
