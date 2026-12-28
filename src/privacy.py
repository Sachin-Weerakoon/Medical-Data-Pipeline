"""Stage 3: Gold de-identification, HMAC-SHA256 tokenization, and deterministic date shifting."""

from __future__ import annotations

import hashlib
import hmac
import os
import secrets
from datetime import date, timedelta
from pathlib import Path

import duckdb

DEFAULT_KEY_FILE = Path(".pseudonym_key")


def load_or_create_key(key_path: Path = DEFAULT_KEY_FILE) -> bytes:
    """Read HMAC key from PSEUDONYM_KEY env var, else .pseudonym_key (creating once if absent)."""
    env_key = os.environ.get("PSEUDONYM_KEY")
    if env_key:
        return env_key.encode("utf-8")

    if key_path.is_file():
        key_text = key_path.read_text(encoding="utf-8").strip()
        if not key_text:
            raise ValueError(f"Key file exists but is empty: {key_path}")
        return key_text.encode("utf-8")

    key_text = secrets.token_hex(32)
    key_path.write_text(key_text, encoding="utf-8")
    try:
        os.chmod(key_path, 0o600)
    except OSError:
        pass
    return key_text.encode("utf-8")


def make_patient_token(key: bytes, original_id: str) -> str:
    """Stable 16-hex-char HMAC-SHA256 pseudonym for a patient ID."""
    return hmac.new(key, original_id.encode("utf-8"), hashlib.sha256).hexdigest()[:16]


def make_date_shift_days(key: bytes, original_id: str) -> int:
    """Deterministic per-patient shift offset in [-180, +180] days."""
    digest = hmac.new(key, f"shift:{original_id}".encode("utf-8"), hashlib.sha256).digest()
    return (int.from_bytes(digest[:4], "big") % 361) - 180


def completed_years(birthdate: date, event_date: date) -> int:
    """Exact completed years between birthdate and event_date (never uses date_diff('year'))."""
    years = event_date.year - birthdate.year
    if (event_date.month, event_date.day) < (birthdate.month, birthdate.day):
        years -= 1
    return years


def _sql_str(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def build_gold(
    work_conn: duckdb.DuckDBPyConnection,
    gold_db_path: Path,
    shift_dates: bool = False,
    key_path: Path = DEFAULT_KEY_FILE,
) -> dict[str, int]:
    """Build de-identified gold.duckdb from silver_* tables using an explicit column allow-list."""
    key = load_or_create_key(key_path)

    # Fetch all known silver patient IDs and birthdates to construct token + shift map
    pat_rows = work_conn.execute(
        "SELECT id, birthdate FROM silver_patients"
    ).fetchall()

    token_to_orig: dict[str, str] = {}
    map_rows: list[tuple[str, str, date, int]] = []
    for orig_id, bdate in pat_rows:
        tok = make_patient_token(key, orig_id)
        if tok in token_to_orig and token_to_orig[tok] != orig_id:
            raise RuntimeError("HMAC patient token collision detected! Aborting pipeline.")
        token_to_orig[tok] = orig_id
        offset = make_date_shift_days(key, orig_id) if shift_dates else 0
        map_rows.append((orig_id, tok, bdate, offset))

    work_conn.execute("DROP TABLE IF EXISTS _patient_token_map")
    work_conn.execute(
        """
        CREATE TABLE _patient_token_map (
            original_id VARCHAR PRIMARY KEY,
            patient_token VARCHAR UNIQUE,
            birthdate DATE,
            shift_days INTEGER
        )
        """
    )
    if map_rows:
        work_conn.executemany(
            "INSERT INTO _patient_token_map VALUES (?, ?, ?, ?)",
            map_rows,
        )

    # Compute de-identified tables inside a fresh gold.duckdb using ATTACH
    if gold_db_path.exists():
        gold_db_path.unlink()
    gold_db_path.parent.mkdir(parents=True, exist_ok=True)

    work_conn.execute(f"ATTACH {_sql_str(gold_db_path.resolve().as_posix())} AS gold_out")
    work_conn.execute("CREATE OR REPLACE TABLE gold_out.gold_patients AS SELECT patient_token FROM _patient_token_map")

    work_conn.execute(
        """
        CREATE OR REPLACE TABLE gold_out.gold_conditions AS
        SELECT
            m.patient_token,
            c.code,
            c.description,
            (c.start_date + m.shift_days * INTERVAL 1 DAY)::DATE AS start_date,
            CASE
                WHEN c.stop_date IS NULL THEN NULL
                ELSE (c.stop_date + m.shift_days * INTERVAL 1 DAY)::DATE
            END AS stop_date
        FROM silver_conditions c
        JOIN _patient_token_map m ON c.patient_id = m.original_id
        """
    )

    # Calculate age_at_start BEFORE shifting using exact completed years:
    # start_date >= birthdate + INTERVAL n YEAR
    work_conn.execute(
        """
        CREATE OR REPLACE TABLE gold_out.gold_medications AS
        SELECT
            m.patient_token,
            med.code,
            med.generic_ingredients,
            (med.start_date + m.shift_days * INTERVAL 1 DAY)::DATE AS start_date,
            CASE
                WHEN med.stop_date IS NULL THEN NULL
                ELSE (med.stop_date + m.shift_days * INTERVAL 1 DAY)::DATE
            END AS stop_date,
            CAST(
                (EXTRACT(YEAR FROM med.start_date) - EXTRACT(YEAR FROM m.birthdate))
                - CASE
                    WHEN (EXTRACT(MONTH FROM med.start_date), EXTRACT(DAY FROM med.start_date))
                       < (EXTRACT(MONTH FROM m.birthdate), EXTRACT(DAY FROM m.birthdate))
                    THEN 1
                    ELSE 0
                  END
                AS INTEGER
            ) AS age_at_start
        FROM silver_medications med
        JOIN _patient_token_map m ON med.patient_id = m.original_id
        """
    )

    work_conn.execute(
        """
        CREATE OR REPLACE TABLE gold_out.gold_observations AS
        SELECT
            m.patient_token,
            o.code,
            o.description,
            (o.obs_date + m.shift_days * INTERVAL 1 DAY)::DATE AS obs_date,
            o.value,
            o.unit
        FROM silver_observations o
        JOIN _patient_token_map m ON o.patient_id = m.original_id
        """
    )

    # Copy safe aggregate/audit metadata tables (no PII, no raw lines, no original IDs)
    work_conn.execute(
        """
        CREATE OR REPLACE TABLE gold_out.transformation_log AS
        SELECT file, rule, rows_affected FROM transformation_log
        """
    )
    work_conn.execute(
        """
        CREATE OR REPLACE TABLE gold_out.file_accounting AS
        SELECT source_file, source_rows, silver_rows, rejected_rows, duplicate_rows, excluded_text_rows, balanced
        FROM file_accounting
        """
    )
    work_conn.execute(
        """
        CREATE OR REPLACE TABLE gold_out.audit_rejected_rows AS
        SELECT source_file, row_num, reason, safe_detail
        FROM audit_rejected_rows
        """
    )
    work_conn.execute(
        """
        CREATE OR REPLACE TABLE gold_out.audit_removed_rows AS
        SELECT source_file, row_num, reason, safe_detail
        FROM audit_removed_rows
        """
    )
    work_conn.execute(
        """
        CREATE OR REPLACE TABLE gold_out.run_manifest (
            manifest_json VARCHAR,
            manifest_hash VARCHAR,
            manifest_hmac VARCHAR,
            created_at_utc VARCHAR
        )
        """
    )
    counts = {
        "gold_patients": work_conn.execute("SELECT COUNT(*) FROM gold_out.gold_patients").fetchone()[0],
        "gold_conditions": work_conn.execute("SELECT COUNT(*) FROM gold_out.gold_conditions").fetchone()[0],
        "gold_medications": work_conn.execute("SELECT COUNT(*) FROM gold_out.gold_medications").fetchone()[0],
        "gold_observations": work_conn.execute("SELECT COUNT(*) FROM gold_out.gold_observations").fetchone()[0],
    }

    work_conn.execute("DETACH gold_out")
    work_conn.execute("DROP TABLE IF EXISTS _patient_token_map")
    return counts
