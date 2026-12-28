"""Stage 1: Bronze raw ingestion using DuckDB with all_varchar=true and store_rejects=true."""

from __future__ import annotations

import csv
from pathlib import Path

import duckdb

TABLE_SPECS: dict[str, dict[str, object]] = {
    "patients": {
        "filename": "patients.csv",
        "required": ("ID", "BIRTHDATE"),
    },
    "conditions": {
        "filename": "conditions.csv",
        "required": ("PATIENT", "CODE", "START"),
    },
    "medications": {
        "filename": "medications.csv",
        "required": ("PATIENT", "CODE", "DESCRIPTION", "START"),
    },
    "observations": {
        "filename": "observations.csv",
        "required": ("PATIENT", "CODE", "VALUE", "DATE"),
        "required_any": (("UNITS", "UNIT"),),
    },
}


def _sql_str(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _read_csv_header(path: Path) -> list[str]:
    with path.open("r", encoding="utf-8", errors="replace", newline="") as f:
        reader = csv.reader(f)
        try:
            header = next(reader)
        except StopIteration as exc:
            raise ValueError(f"CSV file is empty: {path}") from exc
    return [col.strip() for col in header]


def validate_data_dir(data_dir: Path) -> dict[str, list[str]]:
    """Verify required CSV files and columns exist before loading."""
    if not data_dir.is_dir():
        raise FileNotFoundError(f"Data directory not found: {data_dir}")

    headers_by_table: dict[str, list[str]] = {}
    for table_name, spec in TABLE_SPECS.items():
        filename = str(spec["filename"])
        path = data_dir / filename
        if not path.is_file():
            raise FileNotFoundError(f"Required CSV file missing: {path}")

        headers = _read_csv_header(path)
        upper_headers = {h.upper() for h in headers}

        missing: list[str] = [
            col for col in spec["required"] if col not in upper_headers  # type: ignore[union-attr]
        ]
        for any_group in spec.get("required_any", ()):  # type: ignore[union-attr]
            if not any(col in upper_headers for col in any_group):
                missing.append(" or ".join(any_group))

        if missing:
            raise ValueError(
                f"File {filename} is missing required column(s): {', '.join(missing)}"
            )

        headers_by_table[table_name] = headers

    return headers_by_table


def init_audit_tables(conn: duckdb.DuckDBPyConnection) -> None:
    """Create empty audit and accounting tables in work.duckdb."""
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS audit_rejected_rows (
            source_file VARCHAR,
            row_num BIGINT,
            reason VARCHAR,
            safe_detail VARCHAR
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS transformation_log (
            file VARCHAR,
            rule VARCHAR,
            rows_affected BIGINT
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS audit_removed_rows (
            source_file VARCHAR,
            row_num BIGINT,
            reason VARCHAR,
            safe_detail VARCHAR
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS source_file_counts (
            source_file VARCHAR PRIMARY KEY,
            bronze_rows BIGINT,
            malformed_rows BIGINT,
            source_rows BIGINT
        )
        """
    )


def ingest_bronze(conn: duckdb.DuckDBPyConnection, data_dir: Path) -> dict[str, int]:
    """Load all 4 CSVs as raw strings into bronze_* tables and record malformed lines.

    Returns a mapping of filename -> total source_rows (loaded + malformed).
    """
    validate_data_dir(data_dir)
    init_audit_tables(conn)

    source_counts: dict[str, int] = {}

    for table_name, spec in TABLE_SPECS.items():
        filename = str(spec["filename"])
        csv_path = (data_dir / filename).resolve().as_posix()
        bronze_table = f"bronze_{table_name}"
        rejects_table = f"_reject_errors_{table_name}"
        scans_table = f"_reject_scans_{table_name}"

        conn.execute(f"DROP TABLE IF EXISTS {bronze_table}")
        conn.execute(f"DROP TABLE IF EXISTS {rejects_table}")
        conn.execute(f"DROP TABLE IF EXISTS {scans_table}")

        # DuckDB requires store_rejects + ignore_errors to capture malformed lines without halting.
        conn.execute(
            f"""
            CREATE TABLE {bronze_table} AS
            SELECT
                {_sql_str(filename)} AS source_file,
                ROW_NUMBER() OVER () AS row_num,
                *
            FROM read_csv(
                {_sql_str(csv_path)},
                all_varchar=true,
                header=true,
                ignore_errors=true,
                store_rejects=true,
                rejects_table={_sql_str(rejects_table)},
                rejects_scan={_sql_str(scans_table)},
                strict_mode=false
            )
            """
        )

        bronze_rows = conn.execute(f"SELECT COUNT(*) FROM {bronze_table}").fetchone()[0]

        # Copy malformed line errors WITHOUT raw csv_line text (prevents PII leakage).
        malformed_rows = 0
        table_exists = conn.execute(
            "SELECT COUNT(*) FROM information_schema.tables WHERE table_name = ?",
            [rejects_table],
        ).fetchone()[0]

        if table_exists:
            malformed_rows = conn.execute(
                f"SELECT COUNT(*) FROM {rejects_table}"
            ).fetchone()[0]
            if malformed_rows > 0:
                conn.execute(
                    f"""
                    INSERT INTO audit_rejected_rows (source_file, row_num, reason, safe_detail)
                    SELECT
                        {_sql_str(filename)},
                        line,
                        'malformed_csv_line',
                        COALESCE(CAST(error_type AS VARCHAR), 'parse_error')
                    FROM {rejects_table}
                    """
                )
            conn.execute(f"DROP TABLE IF EXISTS {rejects_table}")
            conn.execute(f"DROP TABLE IF EXISTS {scans_table}")

        if malformed_rows > 0:
            conn.execute(
                "INSERT INTO transformation_log VALUES (?, ?, ?)",
                [filename, "malformed_csv_line_rejected", malformed_rows],
            )

        total_source = bronze_rows + malformed_rows
        conn.execute(
            "INSERT INTO source_file_counts VALUES (?, ?, ?, ?)",
            [filename, bronze_rows, malformed_rows, total_source],
        )
        source_counts[filename] = total_source

    return source_counts
