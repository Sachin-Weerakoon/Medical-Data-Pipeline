# Project Rules & Architectural Contract

Follow these rules in every task and modification:

1. **Stack & Layout**
   - Python 3.10+, DuckDB, FastAPI, Uvicorn, pytest, pandas (only for `scripts/verify_answer.py`).
   - Small, focused modules in `src/`:
     - `src/ingest.py` — Bronze raw ingestion (`all_varchar=true`, `store_rejects=true`)
     - `src/normalize.py` — Silver cleaning, audit logging, and strict row accounting
     - `src/privacy.py` — Gold de-identification, HMAC-SHA256 tokenization, pre-shift age calculation, optional deterministic date shifting
     - `src/queries.py` — Parameterized count-only DuckDB queries and `enforce_k_anonymity(k=10)`
     - `src/api.py` — FastAPI server opening ONLY `gold.duckdb` in `read_only=True` mode
   - Single CLI entry point: `run_pipeline.py`

2. **Single-Command Reusability**
   - Run with: `python run_pipeline.py --data-dir PATH [--db-dir PATH] [--shift-dates]`
   - No hardcoded file paths, patient IDs, or pre-computed answers.
   - Must work on any dataset folder with the same CSV layout.

3. **Physical Database Isolation**
   - `work.duckdb` holds Bronze and Silver tables (contains PII).
   - `gold.duckdb` holds ONLY de-identified, allow-listed columns.
   - The FastAPI app (`src/api.py`) opens ONLY `gold.duckdb` with `read_only=True`.

4. **Privacy & Zero-Leakage**
   - Never print, log, or return names, addresses, SSNs, driver's license, passport numbers, ZIP codes, coordinates, or original patient IDs.
   - `audit_rejected_rows` records `(source_file, row_num, reason, safe_detail)` only — no raw CSV lines or PII.
   - All API endpoints return counts only, routed through a single suppression function (`k >= 10`). Counts `< 10` (including `0`) return HTTP `403` with no numeric value.

5. **Data Integrity**
   - Never silently drop a row. Every file must satisfy:
     `source_rows == silver_rows + rejected_rows + duplicate_rows + excluded_text_rows`
   - Use parameterized SQL (`?`) for all user/query inputs.
   - Keep calendar dates as written (first 10 chars, validated `YYYY-MM-DD`). No timezone conversion.
   - Compute `age_at_start` in completed years BEFORE any date shifting. Do not use `date_diff('year')`.

6. **Git Hygiene**
   - Never commit CSV files, `*.duckdb`, `.pseudonym_key`, `.env`, or zip archives.
