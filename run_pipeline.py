"""Single-command CLI runner for the Mini Clinical Data Platform pipeline."""

from __future__ import annotations

import argparse
import json
from datetime import date
from pathlib import Path

import duckdb

from src.ingest import ingest_bronze
from src.normalize import normalize_silver
from src.privacy import DEFAULT_KEY_FILE, build_gold
from src.queries import SuppressedResultError, count_t2d_metformin_hba1c


def run_pipeline(
    data_dir: Path,
    work_db_path: Path = Path("work.duckdb"),
    gold_db_path: Path = Path("gold.duckdb"),
    shift_dates: bool = False,
    key_path: Path = DEFAULT_KEY_FILE,
    reference_date: date | None = None,
    report_path: Path | None = None,
) -> dict[str, object]:
    """Rebuild work.duckdb (Bronze + Silver) and gold.duckdb (de-identified) from scratch."""
    # Delete and rebuild databases on each run for deterministic reruns
    for db_file in (work_db_path, gold_db_path):
        if db_file.exists():
            db_file.unlink()
        wal_file = Path(f"{db_file}.wal")
        if wal_file.exists():
            wal_file.unlink()

    work_db_path.parent.mkdir(parents=True, exist_ok=True)
    gold_db_path.parent.mkdir(parents=True, exist_ok=True)

    work_conn = duckdb.connect(str(work_db_path))
    try:
        print(f"[1/3] Ingesting Bronze CSVs from: {data_dir}")
        source_counts = ingest_bronze(work_conn, data_dir)

        print("[2/3] Normalizing Silver tables & verifying strict row accounting...")
        accounting = normalize_silver(work_conn, reference_date=reference_date)

        print(f"[3/3] Building Gold database (shift_dates={shift_dates}): {gold_db_path}")
        gold_counts = build_gold(
            work_conn,
            gold_db_path=gold_db_path,
            shift_dates=shift_dates,
            key_path=key_path,
        )

        rules = work_conn.execute(
            "SELECT file, rule, rows_affected FROM transformation_log ORDER BY file, rule"
        ).fetchall()
    finally:
        work_conn.close()

    # Query research answer read-only from gold.duckdb with k >= 10 suppression
    gold_conn = duckdb.connect(str(gold_db_path), read_only=True)
    try:
        try:
            answer: int | str = count_t2d_metformin_hba1c(gold_conn)
            suppressed = False
        except SuppressedResultError:
            answer = "SUPPRESSED (HTTP 403 — fewer than 10 patients)"
            suppressed = True
    finally:
        gold_conn.close()

    print("\n=== Row Accounting (source = silver + rejected + duplicates + excluded_text) ===")
    for filename, row in accounting.items():
        print(
            f"  {filename:18s}  source={row['source_rows']:>9,}  silver={row['silver_rows']:>9,}  "
            f"rejected={row['rejected_rows']:>7,}  dups={row['duplicate_rows']:>6,}  "
            f"text_excl={row['excluded_text_rows']:>7,}"
        )

    print("\n=== Transformation Log ===")
    for f, rule, cnt in rules:
        print(f"  {f:18s}  {rule:40s}  {cnt:>9,}")

    print("\n=== Gold Layer Counts ===")
    for tbl, cnt in gold_counts.items():
        print(f"  {tbl:20s}  {cnt:>9,}")

    print(f"\n=== Research Answer (T2D + first metformin age>=18 + HbA1c>5.7% after start, shift_dates={shift_dates}) ===")
    print(f"  Result: {answer}")

    report = {
        "source_counts": source_counts,
        "accounting": accounting,
        "transformation_log": [
            {"file": f, "rule": rule, "rows_affected": int(cnt)} for f, rule, cnt in rules
        ],
        "gold_counts": gold_counts,
        "shift_dates": shift_dates,
        "research_answer": answer,
        "suppressed": suppressed,
    }
    if report_path is not None:
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_text(json.dumps(report, indent=2), encoding="utf-8")
        print(f"\nWrote aggregate-only report to: {report_path}")

    return report


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Run the Mini Clinical Data Platform pipeline end-to-end."
    )
    parser.add_argument("--data-dir", required=True, type=Path, help="Folder containing the 4 CSV files")
    parser.add_argument("--db-path", default=Path("gold.duckdb"), type=Path, help="Path for gold.duckdb output")
    parser.add_argument("--work-db", default=Path("work.duckdb"), type=Path, help="Path for work.duckdb (Bronze/Silver)")
    parser.add_argument("--shift-dates", action="store_true", help="Apply deterministic per-patient date shifting (-180..+180 days)")
    parser.add_argument("--report", default=None, type=Path, help="Optional path to write aggregate-only JSON run report")
    args = parser.parse_args()

    run_pipeline(
        data_dir=args.data_dir,
        work_db_path=args.work_db,
        gold_db_path=args.db_path,
        shift_dates=args.shift_dates,
        report_path=args.report,
    )


if __name__ == "__main__":
    main()
