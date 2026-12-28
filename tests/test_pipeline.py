"""End-to-end and bad-input pytest suite for the Mini Clinical Data Platform."""

from __future__ import annotations

import json
import re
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


def test_extended_edge_cases_and_unit_recovery(synth_env) -> None:
    """Conflicting IDs, future dates, pre-birth dates, bad STOP, and recoverable units handled accurately."""
    work_conn = duckdb.connect(str(synth_env["work_db"]), read_only=True)
    try:
        reasons = {
            r[0]: r[1]
            for r in work_conn.execute(
                "SELECT reason, COUNT(*) FROM audit_rejected_rows GROUP BY reason"
            ).fetchall()
        }
        assert reasons.get("conflicting_duplicate_patient_id", 0) == 2
        assert reasons.get("future_date", 0) >= 1
        assert reasons.get("date_before_birth", 0) >= 1

        bad_stop_logged = work_conn.execute(
            "SELECT rows_affected FROM transformation_log WHERE file = 'conditions.csv' AND rule = 'invalid_stop_cleared_to_null'"
        ).fetchone()
        assert bad_stop_logged is not None and bad_stop_logged[0] == 1

        # Row retained with stop_date cleared to NULL
        bad_stop_row = work_conn.execute(
            "SELECT stop_date FROM silver_conditions WHERE code = '123458'"
        ).fetchone()
        assert bad_stop_row is not None and bad_stop_row[0] is None
    finally:
        work_conn.close()

    gold_conn = duckdb.connect(str(synth_env["gold_db"]), read_only=True)
    try:
        # 10834-0 g/dL (3.2) converted to g/L (32.0)
        glob_vals = sorted(
            r[0] for r in gold_conn.execute(
                "SELECT value FROM gold_observations WHERE code = '10834-0' AND unit = 'g/L'"
            ).fetchall()
        )
        assert glob_vals == pytest.approx([30.0, 32.0])

        # 6768-6 [iU]/L normalized to U/L synonym
        alp_vals = sorted(
            r[0] for r in gold_conn.execute(
                "SELECT value FROM gold_observations WHERE code = '6768-6' AND unit = 'U/L'"
            ).fetchall()
        )
        assert alp_vals == pytest.approx([70.0, 75.0])
    finally:
        gold_conn.close()


def test_audit_log_contains_no_pii_patterns(synth_env) -> None:
    """Regex scan ensures audit_rejected_rows never contains SSNs, names, or original IDs."""
    conn = duckdb.connect(str(synth_env["work_db"]), read_only=True)
    try:
        details = " ".join(
            str(r[0]) for r in conn.execute("SELECT safe_detail FROM audit_rejected_rows").fetchall()
            if r[0] is not None
        )
    finally:
        conn.close()

    assert re.search(r"\b\d{3}-\d{2}-\d{4}\b", details) is None
    for sid in synth_env["meta"]["sentinel_ids"]:
        assert sid not in details
    for sname in synth_env["meta"]["sentinel_names"]:
        assert sname not in details


def test_json_report_export_is_aggregate_only(tmp_path: Path) -> None:
    """--report writes aggregate-only JSON with zero PII or original IDs."""
    data_dir = tmp_path / "data"
    meta = generate_synthetic_dataset(data_dir)
    report_path = tmp_path / "run_report.json"

    run_pipeline(
        data_dir=data_dir,
        work_db_path=tmp_path / "work.duckdb",
        gold_db_path=tmp_path / "gold.duckdb",
        key_path=tmp_path / ".pseudonym_key",
        report_path=report_path,
    )
    assert report_path.is_file()
    raw_text = report_path.read_text(encoding="utf-8")
    parsed = json.loads(raw_text)
    assert parsed["research_answer"] == meta["expected_research_count"]
    assert parsed["suppressed"] is False

    for sid in meta["sentinel_ids"]:
        assert sid not in raw_text
    for sname in meta["sentinel_names"]:
        assert sname not in raw_text


def test_dashboard_and_meta_summary_endpoints(synth_env) -> None:
    """Dashboard HTML renders cleanly and /meta/summary returns balanced aggregates with zero PII."""
    app = create_app(synth_env["gold_db"])
    client = TestClient(app)

    r_html = client.get("/")
    assert r_html.status_code == 200
    assert "text/html" in r_html.headers.get("content-type", "")
    assert "Mini Clinical Data Platform" in r_html.text

    r_meta = client.get("/meta/summary")
    assert r_meta.status_code == 200
    payload = r_meta.json()
    assert len(payload["accounting"]) == 4
    assert all(row["balanced"] for row in payload["accounting"])

    meta_text = json.dumps(payload)
    for sid in synth_env["meta"]["sentinel_ids"]:
        assert sid not in meta_text
    for sname in synth_env["meta"]["sentinel_names"]:
        assert sname not in meta_text


def test_security_headers_and_injection_hardening(synth_env, tmp_path: Path) -> None:
    """Security headers present; SQLi, LIKE wildcards, non-finite floats, and missing DB handled safely."""
    app = create_app(synth_env["gold_db"])
    client = TestClient(app)

    r_html = client.get("/")
    assert r_html.status_code == 200
    assert r_html.headers.get("x-content-type-options") == "nosniff"
    assert r_html.headers.get("x-frame-options") == "DENY"
    assert r_html.headers.get("referrer-policy") == "no-referrer"
    assert r_html.headers.get("cache-control") == "no-store"
    assert "frame-ancestors 'none'" in r_html.headers.get("content-security-policy", "")

    # SQL injection attempt returns 403 (parameterized SQL matches 0 rows, suppressed)
    r_sqli = client.get("/count/condition", params={"code": "' OR 1=1 --"})
    assert r_sqli.status_code == 403

    # LIKE wildcard abuse must NOT match all patients
    assert client.get("/count/medication", params={"drug": "%"}).status_code == 403
    assert client.get("/count/medication", params={"drug": "_"}).status_code == 403

    # Non-finite floats rejected cleanly
    assert client.get("/count/lab", params={"code": "4548-4", "gt": "nan"}).status_code == 400
    assert client.get("/count/lab", params={"code": "4548-4", "gt": "inf"}).status_code == 400

    # Oversized input rejected by query validator
    assert client.get("/count/condition", params={"code": "A" * 100}).status_code == 422

    # Missing gold.duckdb causes /health readiness check to return 503
    missing_app = create_app(tmp_path / "does_not_exist.duckdb")
    missing_client = TestClient(missing_app)
    assert missing_client.get("/health").status_code == 503
