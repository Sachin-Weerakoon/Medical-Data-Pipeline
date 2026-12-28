"""Single-command CLI runner for the Mini Clinical Data Platform pipeline."""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import uuid
from datetime import date
from pathlib import Path

import duckdb

from src.ingest import TABLE_SPECS, ingest_bronze
from src.manifest import (
    build_manifest,
    gold_schema_fingerprint,
    hash_file_sha256,
    read_manifest,
    write_manifest_atomic,
)
from src.normalize import normalize_silver
from src.privacy import DEFAULT_KEY_FILE, build_gold, load_or_create_key
from src.queries import SuppressedResultError, count_t2d_metformin_hba1c

LOGGER = logging.getLogger(__name__)


def _temp_db_path(target: Path) -> Path:
    """Create a sibling temporary database path so final publish is an atomic rename."""
    return target.with_name(f".{target.stem}.{uuid.uuid4().hex}.tmp{target.suffix or '.duckdb'}")


def _cleanup_files(*paths: Path) -> None:
    for path in paths:
        for candidate in (path, Path(f"{path}.wal")):
            try:
                candidate.unlink(missing_ok=True)
            except OSError:
                LOGGER.warning("Could not remove temporary file: %s", candidate)


def _write_report(report_path: Path, report: dict[str, object]) -> None:
    report_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = report_path.with_name(f".{report_path.name}.{uuid.uuid4().hex}.tmp")
    try:
        tmp_path.write_text(json.dumps(report, indent=2), encoding="utf-8")
        os.replace(tmp_path, report_path)
    finally:
        tmp_path.unlink(missing_ok=True)


def _collect_input_files(data_dir: Path) -> list[dict[str, object]]:
    files: list[dict[str, object]] = []
    for spec in TABLE_SPECS.values():
        filename = str(spec["filename"])
        path = data_dir / filename
        files.append(
            {
                "filename": filename,
                "size_bytes": path.stat().st_size,
                "sha256": hash_file_sha256(path),
            }
        )
    return files


def run_pipeline(
    data_dir: Path,
    work_db_path: Path = Path("work.duckdb"),
    gold_db_path: Path = Path("gold.duckdb"),
    shift_dates: bool = False,
    key_path: Path = DEFAULT_KEY_FILE,
    reference_date: date | None = None,
    report_path: Path | None = None,
    manifest_path: Path | None = None,
) -> dict[str, object]:
    """Build work.duckdb and gold.duckdb in temporary files, then publish atomically.

    Existing databases are left untouched if ingestion, normalization, routing, or
    Gold construction fails at any stage.
    """
    work_target = Path(work_db_path)
    gold_target = Path(gold_db_path)
    if work_target.resolve() == gold_target.resolve():
        raise ValueError("--work-db and --db-path must point to different files")

    work_tmp = _temp_db_path(work_target)
    gold_tmp = _temp_db_path(gold_target)
    report: dict[str, object]
    manifest: dict[str, object] | None = None

    try:
        work_target.parent.mkdir(parents=True, exist_ok=True)
        gold_target.parent.mkdir(parents=True, exist_ok=True)

        LOGGER.info("Pipeline started: data_dir=%s shift_dates=%s", data_dir, shift_dates)
        key = load_or_create_key(key_path)
        previous_manifest = read_manifest(manifest_path) if manifest_path is not None else None
        previous_manifest_hash = (
            str(previous_manifest.get("manifest_hash"))
            if previous_manifest and previous_manifest.get("manifest_hash")
            else None
        )

        work_conn = duckdb.connect(str(work_tmp))
        try:
            print(f"[1/3] Ingesting Bronze CSVs from: {data_dir}")
            source_counts = ingest_bronze(work_conn, data_dir)
            input_files = _collect_input_files(data_dir)

            print("[2/3] Normalizing Silver tables & verifying strict row accounting...")
            accounting = normalize_silver(work_conn, reference_date=reference_date)

            print(f"[3/3] Building Gold database (shift_dates={shift_dates}): {gold_target}")
            gold_counts = build_gold(
                work_conn,
                gold_db_path=gold_tmp,
                shift_dates=shift_dates,
                key_path=key_path,
            )

            rules = work_conn.execute(
                "SELECT file, rule, rows_affected FROM transformation_log ORDER BY file, rule"
            ).fetchall()
        finally:
            work_conn.close()

        # Query research answer read-only from the staged Gold database with k >= 10 suppression
        gold_conn = duckdb.connect(str(gold_tmp), read_only=True)
        try:
            try:
                answer: int | str = count_t2d_metformin_hba1c(gold_conn)
                suppressed = False
            except SuppressedResultError:
                answer = "SUPPRESSED (HTTP 403 — fewer than 10 patients)"
                suppressed = True
            gold_schema_hash = gold_schema_fingerprint(gold_conn)
        finally:
            gold_conn.close()

        manifest = build_manifest(
            data_dir_name=data_dir.name,
            input_files=input_files,
            accounting=accounting,
            transformation_log=[
                {"file": f, "rule": rule, "rows_affected": int(cnt)} for f, rule, cnt in rules
            ],
            gold_counts=gold_counts,
            shift_dates=shift_dates,
            research_answer=answer,
            suppressed=suppressed,
            key=key,
            previous_manifest_hash=previous_manifest_hash,
            gold_schema_hash=gold_schema_hash,
        )

        # Embed manifest in the staged Gold DB before publish (aggregate-only, no PII).
        gold_conn = duckdb.connect(str(gold_tmp))
        try:
            gold_conn.execute(
                "CREATE OR REPLACE TABLE run_manifest (manifest_json VARCHAR, manifest_hash VARCHAR, manifest_hmac VARCHAR, created_at_utc VARCHAR)"
            )
            gold_conn.execute(
                "INSERT INTO run_manifest VALUES (?, ?, ?, ?)",
                [
                    json.dumps(manifest, sort_keys=True, separators=(",", ":"), ensure_ascii=False),
                    str(manifest.get("manifest_hash", "")),
                    manifest.get("manifest_hmac"),
                    str(manifest.get("created_at_utc", "")),
                ],
            )
        finally:
            gold_conn.close()

        # Publish both completed databases atomically via same-directory renames.
        for target, tmp_path in ((work_target, work_tmp), (gold_target, gold_tmp)):
            target_wal = Path(f"{target}.wal")
            if target_wal.exists():
                target_wal.unlink(missing_ok=True)
            os.replace(tmp_path, target)

        if manifest_path is not None:
            write_manifest_atomic(Path(manifest_path), manifest)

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
            "manifest_hash": manifest.get("manifest_hash"),
            "manifest_path": str(manifest_path) if manifest_path is not None else None,
        }
        if report_path is not None:
            _write_report(Path(report_path), report)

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

        print(
            f"\n=== Research Answer (T2D + first metformin age>=18 + HbA1c>5.7% after start, "
            f"shift_dates={shift_dates}) ==="
        )
        print(f"  Result: {answer}")
        if manifest_path is not None:
            print(f"\nWrote tamper-evident manifest to: {manifest_path}")
        if report_path is not None:
            print(f"Wrote aggregate-only report to: {report_path}")

        LOGGER.info(
            "Pipeline completed successfully: answer=%s shift_dates=%s manifest_hash=%s",
            answer,
            shift_dates,
            manifest.get("manifest_hash"),
        )
        return report
    except Exception:
        LOGGER.exception("Pipeline failed; temporary build files were cleaned up.")
        raise
    finally:
        _cleanup_files(work_tmp, gold_tmp)


def main() -> None:
    logging.basicConfig(
        level=os.environ.get("LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
        stream=sys.stdout,
    )
    parser = argparse.ArgumentParser(
        description="Run the Mini Clinical Data Platform pipeline end-to-end."
    )
    parser.add_argument("--data-dir", required=True, type=Path, help="Folder containing the 4 CSV files")
    parser.add_argument("--db-path", default=Path("gold.duckdb"), type=Path, help="Path for gold.duckdb output")
    parser.add_argument("--work-db", default=Path("work.duckdb"), type=Path, help="Path for work.duckdb (Bronze/Silver)")
    parser.add_argument("--shift-dates", action="store_true", help="Apply deterministic per-patient date shifting (-180..+180 days)")
    parser.add_argument("--report", default=None, type=Path, help="Optional path to write aggregate-only JSON run report")
    parser.add_argument("--manifest", default=Path("run_manifest.json"), type=Path, help="Optional path for tamper-evident JSON manifest")
    parser.add_argument("--no-manifest", action="store_true", help="Do not write a run manifest file")
    args = parser.parse_args()

    run_pipeline(
        data_dir=args.data_dir,
        work_db_path=args.work_db,
        gold_db_path=args.db_path,
        shift_dates=args.shift_dates,
        report_path=args.report,
        manifest_path=None if args.no_manifest else args.manifest,
    )


if __name__ == "__main__":
    main()