"""Generate a small synthetic clinical CSV dataset with valid edge cases and bad inputs."""

from __future__ import annotations

import csv
from pathlib import Path

PATIENT_HEADERS = [
    "Id", "BIRTHDATE", "DEATHDATE", "SSN", "DRIVERS", "PASSPORT",
    "PREFIX", "FIRST", "LAST", "ADDRESS", "CITY", "STATE", "ZIP", "LAT", "LON",
]
CONDITION_HEADERS = ["START", "STOP", "PATIENT", "ENCOUNTER", "CODE", "DESCRIPTION"]
MEDICATION_HEADERS = [
    "START", "STOP", "PATIENT", "PAYER", "ENCOUNTER", "CODE", "DESCRIPTION",
]
OBSERVATION_HEADERS = [
    "DATE", "PATIENT", "ENCOUNTER", "CODE", "DESCRIPTION", "VALUE", "UNITS", "TYPE",
]


def _write_csv(path: Path, headers: list[str], rows: list[list[str]]) -> None:
    with path.open("w", encoding="utf-8", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(headers)
        writer.writerows(rows)


def generate_synthetic_dataset(target_dir: Path) -> dict[str, object]:
    """Create 4 synthetic CSVs in target_dir with 12 qualifying patients and injected bad rows.

    Returns metadata describing expected counts and sentinel PII strings for leak checks.
    """
    target_dir.mkdir(parents=True, exist_ok=True)

    patients: list[list[str]] = []
    conditions: list[list[str]] = []
    medications: list[list[str]] = []
    observations: list[list[str]] = []

    sentinel_ids: list[str] = []
    sentinel_names: list[str] = []

    # 12 qualifying adult T2D + metformin + HbA1c > 5.7% patients
    for i in range(1, 13):
        pid = f"SYNTH-VALID-{i:03d}"
        first = f"SecretFirst{i:03d}"
        last = f"SecretLast{i:03d}"
        sentinel_ids.append(pid)
        sentinel_names.extend([first, last])

        patients.append([
            pid, "1980-05-10", "", f"999-00-{i:04d}", f"S{i:07d}", f"P{i:07d}",
            "Mx.", first, last, f"{i}00 Private Lane", "Boston", "MA", "02101", "42.36", "-71.05",
        ])
        conditions.append([
            "2019-01-15", "", pid, f"ENC-C-{i}", "44054006", "Diabetes",
        ])

        if i == 11:
            # Combination drug containing metformin must count as metformin
            med_desc = "metformin hydrochloride 500 MG / sitagliptin 50 MG Oral Tablet"
        else:
            med_desc = "metformin hydrochloride 500 MG Oral Tablet [Glucophage]"

        medications.append([
            "2020-03-01T14:30:00Z", "", pid, "PAY-1", f"ENC-M-{i}", "860975", med_desc,
        ])

        if i == 12:
            # HbA1c in mmol/mol: 53 / 10.929 + 2.15 ≈ 6.999% (> 5.7%)
            observations.append([
                "2020-06-15T09:00:00Z", pid, f"ENC-O-{i}", "4548-4",
                "Hemoglobin A1c/Hemoglobin.total in Blood", "53", "mmol/mol", "numeric",
            ])
        else:
            observations.append([
                "2020-06-15T09:00:00Z", pid, f"ENC-O-{i}", "4548-4",
                "Hemoglobin A1c/Hemoglobin.total in Blood", "6.8", "%", "numeric",
            ])

    # Edge case A: HbA1c on the SAME DAY as first metformin -> NOT counted
    pid_same = "SYNTH-EDGE-SAMEDAY"
    sentinel_ids.append(pid_same)
    sentinel_names.extend(["SameDayFirst", "SameDayLast"])
    patients.append([
        pid_same, "1985-01-01", "", "999-11-0001", "S111", "P111",
        "Mx.", "SameDayFirst", "SameDayLast", "1 Edge St", "Boston", "MA", "02101", "42.3", "-71.0",
    ])
    conditions.append(["2019-01-01", "", pid_same, "ENC-SD-C", "44054006", "Diabetes"])
    medications.append(["2021-04-10T08:00:00Z", "", pid_same, "PAY-1", "ENC-SD-M", "860975", "metformin 500 MG Oral Tablet"])
    observations.append(["2021-04-10T23:59:00Z", pid_same, "ENC-SD-O", "4548-4", "HbA1c", "7.5", "%", "numeric"])

    # Edge case B: Age ONE DAY UNDER 18 at first metformin -> NOT counted
    pid_u18 = "SYNTH-EDGE-UNDER18"
    sentinel_ids.append(pid_u18)
    sentinel_names.extend(["UnderEighteenFirst", "UnderEighteenLast"])
    patients.append([
        pid_u18, "2002-06-15", "", "999-11-0002", "S112", "P112",
        "Mx.", "UnderEighteenFirst", "UnderEighteenLast", "2 Edge St", "Boston", "MA", "02101", "42.3", "-71.0",
    ])
    conditions.append(["2019-05-01", "", pid_u18, "ENC-U18-C", "44054006", "Diabetes"])
    medications.append(["2020-06-14T10:00:00Z", "", pid_u18, "PAY-1", "ENC-U18-M", "860975", "metformin 500 MG Oral Tablet"])
    observations.append(["2021-01-10T10:00:00Z", pid_u18, "ENC-U18-O", "4548-4", "HbA1c", "7.2", "%", "numeric"])

    # Edge case C: First metformin as a child, later adult refill -> NOT counted
    pid_child = "SYNTH-EDGE-CHILDREFILL"
    sentinel_ids.append(pid_child)
    sentinel_names.extend(["ChildRefillFirst", "ChildRefillLast"])
    patients.append([
        pid_child, "2000-01-01", "", "999-11-0003", "S113", "P113",
        "Mx.", "ChildRefillFirst", "ChildRefillLast", "3 Edge St", "Boston", "MA", "02101", "42.3", "-71.0",
    ])
    conditions.append(["2015-01-01", "", pid_child, "ENC-CR-C", "44054006", "Diabetes"])
    medications.append(["2016-03-01", "", pid_child, "PAY-1", "ENC-CR-M1", "860975", "metformin 500 MG Oral Tablet"])
    medications.append(["2019-03-01", "", pid_child, "PAY-1", "ENC-CR-M2", "860975", "metformin 500 MG Oral Tablet"])
    observations.append(["2020-03-01", pid_child, "ENC-CR-O", "4548-4", "HbA1c", "8.1", "%", "numeric"])

    # Single-patient rare condition (for k-anonymity HTTP 403 test)
    conditions.append(["2021-01-01", "", "SYNTH-VALID-001", "ENC-RARE", "999999999", "Rare Condition"])

    # Bad input 1: HbA1c in mg/dL (invalid_unit)
    observations.append([
        "2021-08-01", "SYNTH-VALID-001", "ENC-BAD-UNIT", "4548-4", "HbA1c", "150", "mg/dL", "numeric",
    ])

    # Bad input 2: Impossible medication START date 2025-02-30 (invalid_date)
    medications.append([
        "2025-02-30", "", "SYNTH-VALID-002", "PAY-1", "ENC-BAD-DATE", "860975", "metformin 500 MG Oral Tablet",
    ])

    # Bad input 3: Condition with unknown patient ID (unknown_patient)
    conditions.append([
        "2021-01-01", "", "UNKNOWN-ID-999", "ENC-BAD-PAT", "44054006", "Diabetes",
    ])

    # Bad input 4: Exact duplicate condition row
    conditions.append([
        "2019-01-15", "", "SYNTH-VALID-001", "ENC-C-1", "44054006", "Diabetes",
    ])

    # Valid non-numeric text observation (excluded from numeric Gold, NOT an error)
    observations.append([
        "2021-05-01", "SYNTH-VALID-003", "ENC-TXT", "9999-9", "Smoking Status", "Never smoker", "", "text",
    ])

    # Conflicting duplicate patient ID (two rows, different birthdates -> both rejected)
    sentinel_ids.append("SYNTH-CONFLICT-001")
    sentinel_names.extend(["ConflictFirstA", "ConflictLastA", "ConflictFirstB", "ConflictLastB"])
    patients.append([
        "SYNTH-CONFLICT-001", "1970-01-01", "", "999-22-0001", "S221", "P221",
        "Mx.", "ConflictFirstA", "ConflictLastA", "1 Conflict St", "Boston", "MA", "02101", "42.3", "-71.0",
    ])
    patients.append([
        "SYNTH-CONFLICT-001", "1975-06-15", "", "999-22-0002", "S222", "P222",
        "Mx.", "ConflictFirstB", "ConflictLastB", "2 Conflict St", "Boston", "MA", "02101", "42.3", "-71.0",
    ])

    # Future START date (rejected as future_date)
    conditions.append([
        "2099-01-01", "", "SYNTH-VALID-001", "ENC-FUTURE", "123456", "Future Condition",
    ])

    # Date before birth (rejected as date_before_birth)
    conditions.append([
        "1950-01-01", "", "SYNTH-VALID-001", "ENC-BEFORE-BIRTH", "123457", "Before Birth Condition",
    ])

    # Invalid STOP before START (cleared to NULL, row retained in Silver)
    conditions.append([
        "2020-01-10", "2019-01-10", "SYNTH-VALID-002", "ENC-BAD-STOP", "123458", "Bad Stop Condition",
    ])

    # Recoverable unit conversions/synonyms: 10834-0 g/dL -> g/L (x10), 6768-6 [iU]/L -> U/L
    observations.append([
        "2021-06-01", "SYNTH-VALID-001", "ENC-GLOB-1", "10834-0", "Globulin", "30.0", "g/L", "numeric",
    ])
    observations.append([
        "2021-06-02", "SYNTH-VALID-001", "ENC-GLOB-2", "10834-0", "Globulin", "3.2", "g/dL", "numeric",
    ])
    observations.append([
        "2021-06-01", "SYNTH-VALID-001", "ENC-ALP-1", "6768-6", "ALP", "70.0", "U/L", "numeric",
    ])
    observations.append([
        "2021-06-02", "SYNTH-VALID-001", "ENC-ALP-2", "6768-6", "ALP", "75.0", "[iU]/L", "numeric",
    ])

    _write_csv(target_dir / "patients.csv", PATIENT_HEADERS, patients)
    _write_csv(target_dir / "conditions.csv", CONDITION_HEADERS, conditions)
    _write_csv(target_dir / "medications.csv", MEDICATION_HEADERS, medications)
    _write_csv(target_dir / "observations.csv", OBSERVATION_HEADERS, observations)

    # Bad input 5: Malformed CSV line appended directly to observations.csv
    with (target_dir / "observations.csv").open("a", encoding="utf-8", newline="") as f:
        f.write('"unterminated_quote,BAD-RAW-PII-NAME,extra,columns\n')

    return {
        "expected_research_count": 12,
        "sentinel_ids": sentinel_ids,
        "sentinel_names": sentinel_names,
        "rare_condition_code": "999999999",
    }
