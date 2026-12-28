FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    GOLD_DB_PATH=/data/gold.duckdb \
    PORT=7860

WORKDIR /app

RUN useradd --create-home --uid 10001 appuser \
    && mkdir -p /data \
    && chown -R appuser:appuser /data

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY --chown=appuser:appuser run_pipeline.py ./
COPY --chown=appuser:appuser src ./src
COPY --chown=appuser:appuser scripts/build_demo_db.py ./scripts/build_demo_db.py
COPY --chown=appuser:appuser tests/generate_bad_data.py ./tests/generate_bad_data.py

# Build a self-contained de-identified demo DB (synthetic data only; no real CSVs/PII).
RUN python scripts/build_demo_db.py --out /data/gold.duckdb --work-db /tmp/work.duckdb --key-path /tmp/.pseudonym_key \
    && rm -f /tmp/work.duckdb /tmp/.pseudonym_key \
    && chown appuser:appuser /data/gold.duckdb

USER appuser

EXPOSE 7860

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD python -c "import os, urllib.request; urllib.request.urlopen(f'http://127.0.0.1:{os.environ.get(\"PORT\",\"7860\")}/health', timeout=3)"

CMD ["sh", "-c", "uvicorn src.api:app --host 0.0.0.0 --port ${PORT:-7860} --proxy-headers"]
