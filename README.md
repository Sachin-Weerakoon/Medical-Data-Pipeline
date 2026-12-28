# Mini Clinical Data Platform

A single-command, privacy-preserving clinical data pipeline built with **Python 3.10+**, **DuckDB**, **FastAPI**, and **pytest**.

It ingests raw clinical CSVs (`patients.csv`, `conditions.csv`, `medications.csv`, `observations.csv`), normalizes and audits every row with strict mathematical accounting, isolates PII from de-identified data in two separate DuckDB databases, and serves count-only research queries guarded by `k >= 10` anonymity suppression.

## Setup

```powershell
python -m venv .venv
.\.venv\Scripts\activate
pip install -r requirements.txt
```

*(On macOS/Linux, use `source .venv/bin/activate`.)*

## Single-Command Run

```powershell
python run_pipeline.py --data-dir /path/to/coherent-clinical-data-csv
```

With deterministic per-patient date shifting (`-180` to `+180` days, preserving age at start and relative event order):

```powershell
python run_pipeline.py --data-dir /path/to/coherent-clinical-data-csv --shift-dates
```

Optional flags:
- `--work-db PATH` (default: `work.duckdb` — holds Bronze & Silver with PII)
- `--db-path PATH` (default: `gold.duckdb` — holds de-identified Gold layer only)
- `--report PATH` (optional: write an aggregate-only JSON run report)

## Safe Zip Packaging (No Data, DBs, or Keys)

```powershell
git archive -o submission.zip HEAD
```

## Profile Raw CSVs (Aggregates Only, Zero PII)

```powershell
python scripts/profile.py --data-dir /path/to/coherent-clinical-data-csv
```

## Independent Pandas Cross-Check

```powershell
python scripts/verify_answer.py --data-dir /path/to/coherent-clinical-data-csv
```

## Start the Count-Only Query API

Opens **only** `gold.duckdb` in `read_only=True` mode:

```powershell
uvicorn src.api:app --reload
```

- Research Console Dashboard: `http://127.0.0.1:8000/`
- Interactive Swagger docs: `http://127.0.0.1:8000/docs`

Endpoints (all return HTTP `403` with no number when matching count `< 10`):
- `GET /health`
- `GET /research/t2d-metformin-hba1c`
- `GET /count/condition?code=44054006`
- `GET /count/medication?drug=metformin`
- `GET /count/lab?code=4548-4&gt=5.7`

## Run Automated Tests (Synthetic Bad-Input Suite)

No real CSVs are required:

```powershell
pytest -v
```

## Project Layout

- `run_pipeline.py` — single-command CLI entry point
- `src/ingest.py` — Bronze raw ingestion (`all_varchar=true`, `store_rejects=true`)
- `src/normalize.py` — Silver cleaning, audit logging, and strict row accounting
- `src/privacy.py` — Gold de-identification, HMAC-SHA256 tokens, pre-shift age, optional date shifting
- `src/queries.py` — parameterized count-only queries and `enforce_k_anonymity(k=10)`
- `src/api.py` — FastAPI server (read-only over `gold.duckdb`)
- `scripts/profile.py` — aggregate-only CSV profiler
- `scripts/verify_answer.py` — independent pure-pandas verifier
- `tests/generate_bad_data.py` & `tests/test_pipeline.py` — synthetic bad-input & privacy tests
- `DESIGN.md` — 1-page design summary, differencing-attack mitigation, and AI log
- `AGENTS.md` — architectural rules & privacy constraints
