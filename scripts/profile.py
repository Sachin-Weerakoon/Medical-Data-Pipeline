"""Profile raw clinical CSV files using aggregates only (never prints patient rows)."""

from __future__ import annotations

import argparse
import csv
import re
from collections import Counter, defaultdict
from pathlib import Path

EXPECTED_FILES = ("patients.csv", "conditions.csv", "medications.csv", "observations.csv")

DATE_PATTERNS = [
    ("YYYY-MM-DD", re.compile(r"^\d{4}-\d{2}-\d{2}$")),
    ("YYYY-MM-DDTHH:MM:SSZ", re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")),
    ("YYYY-MM-DD HH:MM:SS", re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$")),
    ("YYYY-MM-DDTHH:MM:SS±HH:MM", re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}[+-]\d{2}:\d{2}$")),
]


def classify_date_format(value: str) -> str:
    val = value.strip()
    if not val:
        return "BLANK"
    for label, pattern in DATE_PATTERNS:
        if pattern.match(val):
            return label
    return f"OTHER(len={len(val)})"


def find_col(headers: list[str], candidates: tuple[str, ...]) -> str | None:
    upper_map = {h.upper(): h for h in headers}
    for cand in candidates:
        if cand.upper() in upper_map:
            return upper_map[cand.upper()]
    return None


def profile_directory(data_dir: Path) -> None:
    if not data_dir.is_dir():
        raise FileNotFoundError(f"Data directory not found: {data_dir}")

    patient_ids: set[str] = set()
    patients_path = data_dir / "patients.csv"
    if patients_path.is_file():
        with patients_path.open("r", encoding="utf-8", errors="replace", newline="") as f:
            reader = csv.DictReader(f)
            headers = reader.fieldnames or []
            id_col = find_col(headers, ("Id", "ID", "PATIENT_ID"))
            if id_col:
                for row in reader:
                    pid = (row.get(id_col) or "").strip()
                    if pid:
                        patient_ids.add(pid)

    print(f"=== Clinical CSV Profile: {data_dir} ===")
    print(f"Known non-blank patient IDs loaded for FK check: {len(patient_ids)}")

    for filename in EXPECTED_FILES:
        path = data_dir / filename
        print(f"\n--- {filename} ---")
        if not path.is_file():
            print("  [MISSING]")
            continue

        row_count = 0
        blank_counts: Counter[str] = Counter()
        date_formats: dict[str, Counter[str]] = defaultdict(Counter)
        seen_rows: set[tuple[str, ...]] = set()
        exact_duplicates = 0
        unknown_patient_rows = 0
        units_by_code: dict[str, Counter[str]] = defaultdict(Counter)
        metformin_descriptions: Counter[str] = Counter()

        with path.open("r", encoding="utf-8", errors="replace", newline="") as f:
            reader = csv.reader(f)
            try:
                headers = next(reader)
            except StopIteration:
                print("  [EMPTY FILE]")
                continue

            print(f"  Columns ({len(headers)}): {headers}")

            idx_patient = (
                headers.index(find_col(headers, ("PATIENT",)))
                if find_col(headers, ("PATIENT",))
                else None
            )
            idx_code = (
                headers.index(find_col(headers, ("CODE",)))
                if find_col(headers, ("CODE",))
                else None
            )
            idx_units = (
                headers.index(find_col(headers, ("UNITS", "UNIT")))
                if find_col(headers, ("UNITS", "UNIT"))
                else None
            )
            idx_desc = (
                headers.index(find_col(headers, ("DESCRIPTION",)))
                if find_col(headers, ("DESCRIPTION",))
                else None
            )
            date_cols = [
                (i, h)
                for i, h in enumerate(headers)
                if h.upper() in {"BIRTHDATE", "DEATHDATE", "START", "STOP", "DATE"}
            ]

            for row in reader:
                row_count += 1
                row_tuple = tuple(row)
                if row_tuple in seen_rows:
                    exact_duplicates += 1
                else:
                    seen_rows.add(row_tuple)

                for i, h in enumerate(headers):
                    val = row[i] if i < len(row) else ""
                    if val.strip() == "":
                        blank_counts[h] += 1

                for i, h in date_cols:
                    val = row[i] if i < len(row) else ""
                    date_formats[h][classify_date_format(val)] += 1

                if idx_patient is not None and patient_ids:
                    pid = (row[idx_patient] if idx_patient < len(row) else "").strip()
                    if pid not in patient_ids:
                        unknown_patient_rows += 1

                if filename == "observations.csv" and idx_code is not None and idx_units is not None:
                    code = (row[idx_code] if idx_code < len(row) else "").strip()
                    unit = (row[idx_units] if idx_units < len(row) else "").strip() or "<BLANK>"
                    units_by_code[code][unit] += 1

                if filename == "medications.csv" and idx_desc is not None:
                    desc = (row[idx_desc] if idx_desc < len(row) else "").strip()
                    if "metformin" in desc.lower():
                        metformin_descriptions[desc] += 1

        print(f"  Row count: {row_count:,}")
        print(f"  Exact duplicate rows: {exact_duplicates:,}")
        if idx_patient is not None:
            print(f"  Rows with PATIENT not in patients.Id: {unknown_patient_rows:,}")

        nonzero_blanks = {h: blank_counts[h] for h in headers if blank_counts[h] > 0}
        print(f"  Blank counts (non-zero): {nonzero_blanks}")

        if date_formats:
            print("  Date/timestamp formats:")
            for col, counter in date_formats.items():
                print(f"    {col}: {dict(counter)}")

        if filename == "observations.csv" and units_by_code:
            multi_unit = {c: dict(u) for c, u in units_by_code.items() if len(u) > 1}
            print(f"  Distinct observation codes: {len(units_by_code)}")
            if "4548-4" in units_by_code:
                print(f"  HbA1c (4548-4) units: {dict(units_by_code['4548-4'])}")
            print(f"  Codes with >1 distinct unit: {len(multi_unit)}")
            for c, u in list(multi_unit.items())[:15]:
                print(f"    {c}: {u}")

        if filename == "medications.csv":
            print(f"  Distinct metformin descriptions ({len(metformin_descriptions)}):")
            for desc, cnt in metformin_descriptions.most_common():
                print(f"    {cnt:>6}x  {desc}")


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Profile clinical CSV files (aggregates only, zero PII output)."
    )
    parser.add_argument("--data-dir", required=True, type=Path, help="Folder containing the 4 CSV files")
    args = parser.parse_args()
    profile_directory(args.data_dir)


if __name__ == "__main__":
    main()
