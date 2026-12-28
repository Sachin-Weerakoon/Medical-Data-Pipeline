"""Enforce the machine-readable privacy contract against code and (optionally) Gold."""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

import duckdb

ROOT = Path(__file__).resolve().parent.parent
CONTRACT_PATH = ROOT / "privacy_contract.json"


def load_contract(path: Path = CONTRACT_PATH) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def check_static_controls(contract: dict, root: Path = ROOT) -> list[str]:
    errors: list[str] = []
    allowed_columns = {
        col for cols in contract["allowed_gold_tables"].values() for col in cols
    }
    patterns = [re.compile(p, re.I) for p in contract["forbidden_column_patterns"]]
    for col in sorted(allowed_columns):
        for pat in patterns:
            if pat.search(col):
                errors.append(f"Forbidden column name in allow-list: {col} (pattern {pat.pattern})")

    api_src = (root / "src" / "api.py").read_text(encoding="utf-8")
    if contract["api_read_only"] and "read_only=True" not in api_src:
        errors.append("src/api.py must open Gold with read_only=True")
    if "work.duckdb" in api_src:
        errors.append("src/api.py must never reference work.duckdb")

    queries_src = (root / "src" / "queries.py").read_text(encoding="utf-8")
    m = re.search(r"K_ANONYMITY_THRESHOLD\s*=\s*(\d+)", queries_src)
    if not m or int(m.group(1)) < int(contract["k_anonymity_threshold"]):
        errors.append(
            f"K_ANONYMITY_THRESHOLD must be >= {contract['k_anonymity_threshold']}"
        )
    if "enforce_k_anonymity" not in queries_src:
        errors.append("Single suppression function enforce_k_anonymity is missing")

    ingest_src = (root / "src" / "ingest.py").read_text(encoding="utf-8")
    if "store_rejects=true" not in ingest_src.lower():
        errors.append("src/ingest.py must enable store_rejects=true")
    if "all_varchar=true" not in ingest_src.lower():
        errors.append("src/ingest.py must enable all_varchar=true")
    return errors


def check_gold_db(gold_db: Path, contract: dict) -> list[str]:
    errors: list[str] = []
    allowed = contract["allowed_gold_tables"]
    patterns = [re.compile(p, re.I) for p in contract["forbidden_column_patterns"]]

    conn = duckdb.connect(str(gold_db), read_only=True)
    try:
        tables = {
            r[0]
            for r in conn.execute(
                "SELECT table_name FROM information_schema.tables "
                "WHERE table_catalog = current_database() AND table_schema = 'main'"
            ).fetchall()
        }
        extra_tables = tables - set(allowed)
        missing_tables = set(allowed) - tables
        if extra_tables:
            errors.append(f"Unexpected tables in Gold: {sorted(extra_tables)}")
        if missing_tables:
            errors.append(f"Missing required tables in Gold: {sorted(missing_tables)}")

        for table in sorted(tables & set(allowed)):
            cols = [
                r[0]
                for r in conn.execute(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_catalog = current_database() AND table_schema = 'main' "
                    "AND table_name = ? ORDER BY ordinal_position",
                    [table],
                ).fetchall()
            ]
            unexpected_cols = set(cols) - set(allowed[table])
            if unexpected_cols:
                errors.append(f"Unexpected columns in {table}: {sorted(unexpected_cols)}")
            for col in cols:
                for pat in patterns:
                    if pat.search(col):
                        errors.append(f"Forbidden column in Gold: {table}.{col}")

        if "file_accounting" in tables:
            unbalanced = conn.execute(
                "SELECT COUNT(*) FROM file_accounting WHERE NOT balanced"
            ).fetchone()[0]
            if unbalanced:
                errors.append("Gold file_accounting contains unbalanced rows")
    finally:
        conn.close()
    return errors


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--contract", type=Path, default=CONTRACT_PATH)
    parser.add_argument("--gold-db", type=Path, default=None, help="Optional Gold DB to validate")
    args = parser.parse_args()

    contract = load_contract(args.contract)
    errors = check_static_controls(contract)
    if args.gold_db is not None:
        errors.extend(check_gold_db(args.gold_db, contract))

    if errors:
        for err in errors:
            print(f"PRIVACY CONTRACT VIOLATION: {err}", file=sys.stderr)
        return 1
    print(
        "Privacy contract OK "
        f"(k>={contract['k_anonymity_threshold']}, "
        f"{len(contract['allowed_gold_tables'])} allow-listed Gold tables)"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
