FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    DATA_DIR=/data \
    TZ=Europe/Berlin \
    XDG_CACHE_HOME=/tmp/.cache

# WeasyPrint needs Pango/HarfBuzz; fonts-dejavu-core gives the PDFs a real font; tzdata gives
# the OS zoneinfo for TZ (XDG_CACHE_HOME: fontconfig needs a writable cache as user 568).
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        libpango-1.0-0 libpangoft2-1.0-0 libharfbuzz0b fonts-dejavu-core tzdata \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Pinned versions from requirements.lock. Editable install keeps templates, static files and
# alembic/ next to the code (db.py locates alembic/ relative to the app package).
COPY pyproject.toml requirements.lock ./
COPY app ./app
RUN pip install -c requirements.lock -e .

COPY alembic.ini ./
COPY alembic ./alembic
COPY docker/entrypoint.sh /entrypoint.sh
RUN chmod 0755 /entrypoint.sh \
    && mkdir -p /data \
    && chown 568:568 /data

USER 568:568
EXPOSE 8000
VOLUME ["/data"]

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD ["python", "-c", "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=4).status == 200 else 1)"]

ENTRYPOINT ["/entrypoint.sh"]