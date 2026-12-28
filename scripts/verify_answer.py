"""Independent pandas verification of the research question (no imports from src/)."""

from __future__ import annotations

import argparse
from datetime import date
from pathlib import Path

import pandas as pd

K_THRESHOLD = 10


def _parse_iso_date(val: object) -> date | None:
    if pd.isna(val):
        return None
    s = str(val).strip()[:10]
    if len(s) != 10:
        return None
    try:
        return date.fromisoformat(s)
    except ValueError:
        return None


def _completed_years(birth: date, event: date) -> int:
    years = event.year - birth.year
    if (event.month, event.day) < (birth.month, birth.day):
        years -= 1
    return years


def verify(data_dir: Path) -> int:
    today = date.today()

    # Read all CSVs as text to avoid silent type coercion
    patients = pd.read_csv(data_dir / "patients.csv", dtype=str, keep_default_na=False)
    conditions = pd.read_csv(data_dir / "conditions.csv", dtype=str, keep_default_na=False)
    medications = pd.read_csv(data_dir / "medications.csv", dtype=str, keep_default_na=False)
    try:
        observations = pd.read_csv(
            data_dir / "observations.csv",
            dtype=str,
            keep_default_na=False,
            on_bad_lines="skip",
        )
    except pd.errors.ParserError:
        import csv

        rows: list[list[str]] = []
        with (data_dir / "observations.csv").open("r", encoding="utf-8", errors="replace", newline="") as f:
            reader = csv.reader(f)
            headers = next(reader)
            ncols = len(headers)
            for row in reader:
                if len(row) == ncols:
                    rows.append(row)
        observations = pd.DataFrame(rows, columns=headers)

    # Deduplicate exact rows
    patients = patients.drop_duplicates()
    conditions = conditions.drop_duplicates()
    medications = medications.drop_duplicates()
    observations = observations.drop_duplicates()

    # Valid patients (non-conflicting IDs, valid non-future birthdates)
    patients["Id"] = patients["Id"].str.strip()
    patients = patients[patients["Id"] != ""]
    dup_ids = patients["Id"].value_counts()
    conflicting = set(dup_ids[dup_ids > 1].index)
    patients = patients[~patients["Id"].isin(conflicting)]
    patients["bdate"] = patients["BIRTHDATE"].map(_parse_iso_date)
    patients = patients[patients["bdate"].notna() & (patients["bdate"] <= today)]
    bdate_map = dict(zip(patients["Id"], patients["bdate"]))

    # T2D patients (SNOMED 44054006, valid non-future START >= birthdate)
    conditions["PATIENT"] = conditions["PATIENT"].str.strip()
    conditions["CODE"] = conditions["CODE"].str.strip()
    conditions["sdate"] = conditions["START"].map(_parse_iso_date)
    cond_valid = conditions[
        (conditions["PATIENT"].isin(bdate_map))
        & (conditions["sdate"].notna())
        & (conditions["sdate"] <= today)
        & (conditions["CODE"] == "44054006")
    ].copy()
    cond_valid = cond_valid[
        cond_valid.apply(lambda r: r["sdate"] >= bdate_map[r["PATIENT"]], axis=1)
    ]
    t2d_ids = set(cond_valid["PATIENT"])

    # Earliest metformin START per patient
    medications["PATIENT"] = medications["PATIENT"].str.strip()
    medications["DESCRIPTION"] = medications["DESCRIPTION"].str.strip()
    medications["sdate"] = medications["START"].map(_parse_iso_date)
    met = medications[
        (medications["PATIENT"].isin(bdate_map))
        & (medications["sdate"].notna())
        & (medications["sdate"] <= today)
        & (medications["DESCRIPTION"].str.lower().str.contains("metformin", na=False))
    ].copy()
    met = met[met.apply(lambda r: r["sdate"] >= bdate_map[r["PATIENT"]], axis=1)]
    first_met = met.groupby("PATIENT")["sdate"].min().to_dict()

    eligible_adults: dict[str, date] = {}
    for pid, start_d in first_met.items():
        if pid in t2d_ids and _completed_years(bdate_map[pid], start_d) >= 18:
            eligible_adults[pid] = start_d

    # HbA1c 4548-4 in % (or mmol/mol converted via value / 10.929 + 2.15)
    unit_col = "UNITS" if "UNITS" in observations.columns else "UNIT"
    observations["PATIENT"] = observations["PATIENT"].str.strip()
    observations["CODE"] = observations["CODE"].str.strip()
    observations["odate"] = observations["DATE"].map(_parse_iso_date)
    obs_hba1c = observations[
        (observations["PATIENT"].isin(eligible_adults))
        & (observations["CODE"] == "4548-4")
        & (observations["odate"].notna())
        & (observations["odate"] <= today)
    ].copy()

    matched: set[str] = set()
    for _, row in obs_hba1c.iterrows():
        pid = row["PATIENT"]
        odate = row["odate"]
        if odate <= eligible_adults[pid]:
            continue
        raw_val = str(row["VALUE"]).strip()
        if not raw_val:
            continue
        try:
            val = float(raw_val)
        except ValueError:
            continue
        unit = str(row[unit_col]).strip().lower()
        if unit in {"%", "percent"}:
            pct = val
        elif unit == "mmol/mol":
            pct = val / 10.929 + 2.15
        else:
            continue
        if pct > 5.7:
            matched.add(pid)

    return len(matched)


def main() -> None:
    parser = argparse.ArgumentParser(description="Independent pandas verifier for the research count.")
    parser.add_argument("--data-dir", required=True, type=Path, help="Folder containing the 4 CSV files")
    args = parser.parse_args()

    count = verify(args.data_dir)
    if count < K_THRESHOLD:
        print(f"SUPPRESSED (fewer than {K_THRESHOLD} patients)")
    else:
        print(count)


if __name__ == "__main__":
    main()
