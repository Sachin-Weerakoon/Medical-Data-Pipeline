"""End-to-end and bad-input pytest suite for the Mini Clinical Data Platform."""

from __future__ import annotations

from pathlib import Path

import duckdb
import pytest
from fastapi.testclient import TestClient

from run_pipeline import run_pipeline
from src.api import create_app
from tests.generate_bad_data import generate_synthetic_dataset


@pytest.fixture
def synth_env(tmp_path: Path):
    data_dir = tmp_path / "data"
    meta = generate_synthetic_dataset(data_dir)
    key_path = tmp_path / ".pseudonym_key"
    work_db = tmp_path / "work.duckdb"
    gold_db = tmp_path / "gold.duckdb"

    result = run_pipeline(
        data_dir=data_dir,
        work_db_path=work_db,
        gold_db_path=gold_db,
        shift_dates=False,
        key_path=key_path,
    )
    return {
        "data_dir": data_dir,
        "key_path": key_path,
        "work_db": work_db,
        "gold_db": gold_db,
        "result": result,
        "meta": meta,
    }


def test_research_answer_exact_with_edge_cases(synth_env) -> None:
    """12 valid patients counted; same-day, under-18, and child-refill excluded."""
    assert synth_env["result"]["research_answer"] == synth_env["meta"]["expected_research_count"]


def test_bad_inputs_rejected_and_logged(synth_env) -> None:
    """Wrong unit, impossible date, unknown patient, malformed line, and duplicate handled cleanly."""
    conn = duckdb.connect(str(synth_env["work_db"]), read_only=True)
    try:
        reasons = {
            r[0]: r[1]
            for r in conn.execute(
                "SELECT reason, COUNT(*) FROM audit_rejected_rows GROUP BY reason"
            ).fetchall()
        }
        assert reasons.get("invalid_unit", 0) >= 1
        assert reasons.get("invalid_date", 0) >= 1
        assert reasons.get("unknown_patient", 0) >= 1
        assert reasons.get("malformed_csv_line", 0) >= 1

        # Exact duplicate accounted for
        cond_acct = conn.execute(
            "SELECT duplicate_rows, balanced FROM file_accounting WHERE source_file = 'conditions.csv'"
        ).fetchone()
        assert cond_acct[0] == 1
        assert cond_acct[1] is True

        # Non-numeric observation excluded from Gold, NOT in audit_rejected_rows
        obs_acct = conn.execute(
            "SELECT excluded_text_rows, balanced FROM file_accounting WHERE source_file = 'observations.csv'"
        ).fetchone()
        assert obs_acct[0] == 1
        assert obs_acct[1] is True

        # All files balanced
        unbalanced = conn.execute(
            "SELECT COUNT(*) FROM file_accounting WHERE NOT balanced"
        ).fetchone()[0]
        assert unbalanced == 0

        # Malformed raw line PII text must NOT appear in audit_rejected_rows
        leaked_raw = conn.execute(
            "SELECT COUNT(*) FROM audit_rejected_rows WHERE safe_detail LIKE '%BAD-RAW-PII-NAME%'"
        ).fetchone()[0]
        assert leaked_raw == 0
    finally:
        conn.close()


def test_api_endpoints_and_k_anonymity_suppression(synth_env) -> None:
    """Count endpoints succeed for >= 10 and return HTTP 403 with NO number for < 10."""
    app = create_app(synth_env["gold_db"])
    client = TestClient(app)

    r_health = client.get("/health")
    assert r_health.status_code == 200

    r_res = client.get("/research/t2d-metformin-hba1c")
    assert r_res.status_code == 200
    assert r_res.json() == {"count": 12}

    r_cond = client.get("/count/condition", params={"code": "44054006"})
    assert r_cond.status_code == 200
    assert r_cond.json()["count"] >= 10

    r_med = client.get("/count/medication", params={"drug": "metformin"})
    assert r_med.status_code == 200
    assert r_med.json()["count"] >= 10

    r_lab = client.get("/count/lab", params={"code": "4548-4", "gt": 5.7})
    assert r_lab.status_code == 200
    assert r_lab.json()["count"] >= 10

    # Single-patient rare condition -> HTTP 403 with no numeric count
    r_rare = client.get("/count/condition", params={"code": synth_env["meta"]["rare_condition_code"]})
    assert r_rare.status_code == 403
    assert "1" not in r_rare.text

    # Zero-match query -> HTTP 403 with no "0" leaked
    r_zero = client.get("/count/condition", params={"code": "DOES-NOT-EXIST"})
    assert r_zero.status_code == 403
    assert "0" not in r_zero.text


def test_date_shifting_preserves_exact_answer(synth_env, tmp_path: Path) -> None:
    """Deterministic --shift-dates yields the exact same cohort count."""
    shifted_work = tmp_path / "work_shifted.duckdb"
    shifted_gold = tmp_path / "gold_shifted.duckdb"
    shifted = run_pipeline(
        data_dir=synth_env["data_dir"],
        work_db_path=shifted_work,
        gold_db_path=shifted_gold,
        shift_dates=True,
        key_path=synth_env["key_path"],
    )
    assert shifted["research_answer"] == synth_env["result"]["research_answer"]


def test_stable_tokens_across_runs(synth_env, tmp_path: Path) -> None:
    """Two runs with the same key produce identical patient_tokens."""
    def _get_tokens(db_path: Path) -> set[str]:
        conn = duckdb.connect(str(db_path), read_only=True)
        try:
            return {r[0] for r in conn.execute("SELECT patient_token FROM gold_patients").fetchall()}
        finally:
            conn.close()

    tokens_1 = _get_tokens(synth_env["gold_db"])

    gold_2 = tmp_path / "gold_run2.duckdb"
    work_2 = tmp_path / "work_run2.duckdb"
    run_pipeline(
        data_dir=synth_env["data_dir"],
        work_db_path=work_2,
        gold_db_path=gold_2,
        shift_dates=False,
        key_path=synth_env["key_path"],
    )
    tokens_2 = _get_tokens(gold_2)
    assert tokens_1 == tokens_2
    assert len(tokens_1) >= 12


def test_no_pii_or_original_ids_in_gold_or_api(synth_env) -> None:
    """No original patient ID, name, or birthdate column exists in gold.duckdb or API responses."""
    conn = duckdb.connect(str(synth_env["gold_db"]), read_only=True)
    try:
        tables = [r[0] for r in conn.execute("SHOW TABLES").fetchall()]
        dump_parts: list[str] = []
        for tbl in tables:
            cols = [r[0].upper() for r in conn.execute(f"DESCRIBE {tbl}").fetchall()]
            for forbidden in ("FIRST", "LAST", "SSN", "ADDRESS", "BIRTHDATE", "DEATHDATE", "PASSPORT", "DRIVERS", "ZIP"):
                assert forbidden not in cols, f"Forbidden column {forbidden} found in {tbl}"
            rows = conn.execute(f"SELECT * FROM {tbl}").fetchall()
            dump_parts.extend(str(val) for row in rows for val in row if val is not None)
    finally:
        conn.close()

    gold_text = " ".join(dump_parts)
    for sid in synth_env["meta"]["sentinel_ids"]:
        assert sid not in gold_text, f"Original patient ID leaked into gold.duckdb: {sid}"
    for sname in synth_env["meta"]["sentinel_names"]:
        assert sname not in gold_text, f"Patient name leaked into gold.duckdb: {sname}"

    app = create_app(synth_env["gold_db"])
    client = TestClient(app)
    resp = client.get("/research/t2d-metformin-hba1c").text
    for sid in synth_env["meta"]["sentinel_ids"]:
        assert sid not in resp
    for sname in synth_env["meta"]["sentinel_names"]:
        assert sname not in resp
