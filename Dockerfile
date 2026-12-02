FROM python:3.12-slim

WORKDIR /app

COPY pyproject.toml README.md ./
COPY src ./src

RUN pip install --no-cache-dir ".[server]"

ENV FANQIE_INGEST_HOST=0.0.0.0 \
    FANQIE_INGEST_PORT=8775 \
    FANQIE_INGEST_DB_PATH=/data/fanqie-ingestor.sqlite3

EXPOSE 8775

CMD ["fanqie-ingestor", "serve"]
