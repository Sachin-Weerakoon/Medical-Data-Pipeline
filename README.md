---
title: Mini Clinical Data Platform
emoji: 🏥
colorFrom: blue
colorTo: green
sdk: docker
app_port: 7860
pinned: false
---
# Mini Clinical Data Platform

A single-command, privacy-preserving clinical data pipeline built with **Python 3.11+**, **DuckDB**, **FastAPI**, and **pytest**.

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
- `--work-db PATH` (default: `work.duckdb` â€” holds Bronze & Silver with PII)
- `--db-path PATH` (default: `gold.duckdb` â€” holds de-identified Gold layer only)
- `--report PATH` (optional: write an aggregate-only JSON run report)
- `--manifest PATH` (default: `run_manifest.json`) / `--no-manifest` â€” signed tamper-evident run manifest (input hashes, accounting, schema hash, previous manifest hash; aggregate-only, no PII)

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

Endpoints (all count endpoints return HTTP `403` with no number when matching count `< 10`):
- `GET /` â€” research console dashboard
- `GET /health`
- `GET /meta/summary` â€” aggregate-only row accounting, transformation log, and gold counts
- `GET /meta/manifest` â€” signed tamper-evident run manifest
- `GET /research/t2d-metformin-hba1c`
- `GET /count/condition?code=44054006`
- `GET /count/medication?drug=metformin`
- `GET /count/lab?code=4548-4&gt=5.7`

## Production Deployment

### Runtime configuration

| Environment variable | Default | Purpose |
| --- | --- | --- |
| `GOLD_DB_PATH` | `gold.duckdb` | Path to the de-identified Gold database (opened read-only) |
| `PSEUDONYM_KEY` | gitignored `.pseudonym_key` | HMAC key for stable patient tokens and date shifts |
| `API_KEY` | unset | When set, data endpoints require `X-API-Key` (health/dashboard remain open) |
| `API_RATE_LIMIT_PER_MINUTE` | `120` | Per-client request limit for data endpoints (`0` disables) |
| `PRIVACY_MODE` | `strict` | `strict` = exact k-suppressed counts; `hardened` = deterministic bucketed counts + sticky noise for `/count/*` (certified `/research/*` stays exact) |
| `QUERY_BUDGET_PER_MINUTE` | `60` | Composition-attack firewall budget per principal (`0` disables) |
| `QUERY_MAX_DISTINCT_SHAPES` | `30` | Distinct hashed query shapes per principal per window (`0` disables) |
| `LOG_LEVEL` | `INFO` | Python logging level |

Production behavior includes atomic database publishing (a failed pipeline run leaves prior DBs untouched), signed tamper-evident run manifests, per-row audit trails in `audit_removed_rows`, a composition-attack firewall with hashed-shape audit logs, request IDs/timing, security headers with strict script CSP, readiness checks that verify Gold schema and row accounting, and a CI-enforced privacy contract (`privacy_contract.json`, `scripts/check_privacy_contract.py`).

### Container run

Build the API image and mount a prepared Gold database at `/data/gold.duckdb`:

```powershell
docker build -t mini-clinical-platform .
docker run --rm -p 8000:8000 -v "${PWD}:/data:ro" mini-clinical-platform
```

Run the pipeline first on the host (or in a pipeline container) to create `gold.duckdb`; the API container only needs read access to that file. Put TLS and authentication at your ingress/reverse proxy for internet-facing deployments.

## Run Automated Tests (Synthetic Bad-Input Suite)

No real CSVs are required:

```powershell
pytest -v
```

## Project Layout

- `run_pipeline.py` â€” single-command CLI entry point
- `src/ingest.py` â€” Bronze raw ingestion (`all_varchar=true`, `store_rejects=true`)
- `src/normalize.py` â€” Silver cleaning, audit logging, and strict row accounting
- `src/privacy.py` â€” Gold de-identification, HMAC-SHA256 tokens, pre-shift age, optional date shifting
- `src/queries.py` â€” parameterized count-only queries and `enforce_k_anonymity(k=10)`
- `src/manifest.py` â€” tamper-evident aggregate-only run manifest builder/verifier
- `src/privacy_firewall.py` â€” composition/differencing-attack budget, hashed-shape audit, and sticky-noise bucketing
- `src/api.py` â€” FastAPI server (read-only over `gold.duckdb`, auth/rate-limit/firewall/security headers)
- `src/static/` â€” zero-dependency research console dashboard (`index.html`, `app.css`, `app.js`)
- `privacy_contract.json` â€” machine-checkable Gold allow-list and privacy control contract
- `Dockerfile` & `.dockerignore` â€” non-root API container image
- `.github/workflows/ci.yml` â€” Python 3.11â€“3.13 test matrix, contract gate, and tracked-data safety check
- `scripts/profile.py` â€” aggregate-only CSV profiler
- `scripts/verify_answer.py` â€” independent pure-pandas verifier
- `scripts/check_privacy_contract.py` â€” privacy contract checker
- `tests/generate_bad_data.py` & `tests/test_pipeline.py` â€” synthetic bad-input & privacy tests
- `DESIGN.md` â€” 1-page design summary, differencing-attack mitigation, and AI log
- `AGENTS.md` â€” architectural rules & privacy constraints

