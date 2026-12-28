# Design Summary — Mini Clinical Data Platform

## 1. Architecture (Two-Database Isolation)

`CSVs → Bronze (work.duckdb) → Silver (work.duckdb) → Gold (gold.duckdb) → Read-Only FastAPI`

- **Physical isolation:** `work.duckdb` holds raw/cleaned data containing PII; `gold.duckdb` contains only an explicit allow-list of de-identified columns (`patient_token`, codes, descriptions, shifted dates, `age_at_start`, numeric lab values/units). The API opens **only** `gold.duckdb` with `read_only=True`.
- **Bronze (`src/ingest.py`):** Loads all columns strictly as strings (`all_varchar=true`, `store_rejects=true`) with `source_file` and `row_num`. Malformed CSV lines are logged to `audit_rejected_rows` **without** raw line text to avoid leaking PII.
- **Silver (`src/normalize.py`):** Deduplicates exact rows (excluding `row_num`), enforces FK integrity against `patients.Id`, parses calendar dates as written (`YYYY-MM-DD`, no timezone conversion), rejects blank/unknown patients and invalid/future `START`/`DATE` or dates before birth, clears invalid `STOP` to `NULL` (blank = ongoing), normalizes generic drug ingredients (preserving combinations like `metformin / sitagliptin`), excludes non-numeric text observations as non-errors, and enforces one canonical unit per numeric lab code (`4548-4` HbA1c in `%`; `mmol/mol` converted via `value / 10.929 + 2.15`; `mg/dL`, `mmol/L`, and blank rejected).
- **Original feature — Strict Row Accounting:** Every run enforces `source_rows == silver_rows + rejected_rows + duplicate_rows + excluded_text_rows` per file in `file_accounting` and fails loudly if any file does not balance. This came from a common real-world ETL reconciliation problem in clinical data pipelines: rows routinely vanish silently during CSV parsing, type coercion, or joins, and checking the equation makes every source row provably accounted for.
- **Gold (`src/privacy.py`):** Replaces `Id`/`PATIENT` with stable `HMAC-SHA256(key, original_id)[:16]` tokens (failing on any collision), using `PSEUDONYM_KEY` env var or gitignored `.pseudonym_key`. Computes `age_at_start` in exact completed years **before** any date shifting (never `date_diff('year')`). Drops all names, SSNs, licenses, passports, addresses, ZIPs, coordinates, and birth/death dates. With `--shift-dates`, applies a deterministic per-patient offset in `[-180, +180]` days derived from `HMAC(key, "shift:" + original_id)` identically across all tables.

## 2. Row Counts & Reconciliation (Verified on `coherent-clinical-data-csv`)

| File | Source Rows | Silver Rows | Rejected | Duplicates | Text Excluded | Balanced |
| --- | ---: | ---: | ---: | ---: | ---: | --- |
| `patients.csv` | 3,539 | 3,539 | 0 | 0 | 0 | Yes |
| `conditions.csv` | 35,874 | 35,874 | 0 | 0 | 0 | Yes |
| `medications.csv` | 371,210 | 371,210 | 0 | 0 | 0 | Yes |
| `observations.csv` | 1,480,409 | 1,356,212 | 14,640 | 1,249 | 108,308 | Yes |

Transformation log highlights:
- `medications.csv`: `70` invalid/out-of-order `STOP` dates cleared to `NULL` (rows retained).
- `observations.csv`: `1,249` exact duplicates removed; `108,308` non-numeric text observations excluded from numeric Gold (not errors); `10` `10834-0` rows converted `g/dL → g/L` (×10) and `30` `[iU]/L → U/L` synonyms normalized (`6768-6`/`1742-6`/`1920-8`); `14,640` `33914-3` rows in `mL/min` rejected rather than silently mixed with BSA-normalized `mL/min/{1.73_m2}`. HbA1c (`4548-4`) was `31,234` rows, all in `%`.

Research answer reconciliation (`T2D 44054006` + earliest `metformin` `age_at_start >= 18` + `HbA1c > 5.7%` strictly after first metformin date):
- `run_pipeline.py` (no shift): **`66`**
- `run_pipeline.py --shift-dates`: **`66`**
- `scripts/verify_answer.py` (independent pure-pandas check): **`66`**

## 3. Privacy Guardrails & Differencing-Attack Mitigation

Every API endpoint passes through a single `enforce_k_anonymity(count, k=10)` function. Any count `< 10` (including `0`) returns **HTTP 403** with no numeric value leaked.

A single `k >= 10` check does not stop **differencing or composition attacks** (e.g., querying `condition=A` and `condition=A AND NOT condition=B` to isolate one patient). In production, this would be mitigated by:
1. **Query auditing & rate limiting:** Log query shapes per authenticated caller and block repeated overlapping predicates or high-volume probing.
2. **Output rounding / bucketing:** Snap counts to multiples of 5 or 10 so a single-patient delta is hidden inside a bin.
3. **Differential privacy noise:** Add calibrated Laplace/Gaussian noise within a per-user privacy budget (`ε`), rejecting queries once the budget is exhausted.

## 4. Known Limits & What Was Left Out

- Differential privacy noise, auth/rate limiting, and query-history differencing checks are documented only (not implemented for the 24-hour scope).
- Non-numeric text observations are excluded from the numeric Gold lab table (tracked in `transformation_log` and `file_accounting`).
- Generic drug parsing uses regex/keyword stripping rather than an external RxNorm API lookup, so the pipeline runs 100% offline and deterministically.

## 5. AI Log

| Task | What AI Produced | What It Got Wrong | What Was Changed / Rejected |
| --- | --- | --- | --- |
| Silver observation normalization (`src/normalize.py`) | Created temp table `_obs_unit_map` with column name `offset DOUBLE` | DuckDB rejected `offset` as a reserved SQL keyword (`ParserException`) | Renamed column to `conv_offset` and removed redundant pre-CTE `_obs_stage` query |
| Independent verifier (`scripts/verify_answer.py`) | Read `observations.csv` with pandas C parser `on_bad_lines="skip"` | C parser raised `ParserError: EOF inside string` on unterminated quote in malformed test line | Added fallback to stdlib `csv.reader` filtering malformed column counts |
