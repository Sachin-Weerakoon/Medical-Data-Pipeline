"""Generate a self-contained, aggregate-only static demo bundle for Hugging Face Spaces."""

from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import duckdb

from run_pipeline import run_pipeline
from tests.generate_bad_data import generate_synthetic_dataset

K = 10


def _suppressed_or_count(conn, sql: str, params: list) -> dict:
    count = int(conn.execute(sql, params).fetchone()[0])
    if count < K:
        return {"status": 403, "body": {"detail": "Suppressed by k-anonymity policy."}}
    return {"status": 200, "body": {"count": count}}


def main() -> None:
    out_dir = ROOT / "hf_static_demo"
    out_dir.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory() as tmp:
        base = Path(tmp)
        data_dir = base / "data"
        generate_synthetic_dataset(data_dir)
        gold_db = base / "gold.duckdb"
        report = run_pipeline(
            data_dir=data_dir,
            work_db_path=base / "work.duckdb",
            gold_db_path=gold_db,
            key_path=base / ".pseudonym_key",
            manifest_path=base / "run_manifest.json",
        )
        conn = duckdb.connect(str(gold_db), read_only=True)
        try:
            responses = {
                "/health": {"status": 200, "body": {"status": "ok"}},
                "/research/t2d-metformin-hba1c": {
                    "status": 200,
                    "body": {"count": int(report["research_answer"])},
                },
                "/meta/summary": {
                    "status": 200,
                    "body": {
                        "accounting": [
                            {
                                "source_file": r[0],
                                "source_rows": int(r[1]),
                                "silver_rows": int(r[2]),
                                "rejected_rows": int(r[3]),
                                "duplicate_rows": int(r[4]),
                                "excluded_text_rows": int(r[5]),
                                "balanced": bool(r[6]),
                            }
                            for r in conn.execute(
                                "SELECT source_file, source_rows, silver_rows, rejected_rows, "
                                "duplicate_rows, excluded_text_rows, balanced FROM file_accounting "
                                "ORDER BY source_file"
                            ).fetchall()
                        ],
                        "transformation_log": [
                            {"file": r[0], "rule": r[1], "rows_affected": int(r[2])}
                            for r in conn.execute(
                                "SELECT file, rule, rows_affected FROM transformation_log "
                                "ORDER BY file, rule"
                            ).fetchall()
                        ],
                        "removed_row_audit": [
                            {"source_file": r[0], "reason": r[1], "rows": int(r[2])}
                            for r in conn.execute(
                                "SELECT source_file, reason, COUNT(*) FROM audit_removed_rows "
                                "GROUP BY 1,2 ORDER BY 1,2"
                            ).fetchall()
                        ],
                    },
                },
            }
            manifest_row = conn.execute("SELECT manifest_json FROM run_manifest LIMIT 1").fetchone()
            responses["/meta/manifest"] = (
                {"status": 200, "body": json.loads(manifest_row[0])}
                if manifest_row and manifest_row[0]
                else {"status": 404, "body": {"detail": "No run manifest recorded."}}
            )

            # Precompute exact k-suppressed responses for known demo predicates.
            known = {
                "condition": ["44054006", "123458", "999999999", "DOES-NOT-EXIST"],
                "medication": ["metformin", "aspirin", "unknown-drug-xyz"],
                "lab": [
                    ("4548-4", None),
                    ("4548-4", 5.7),
                    ("4548-4", 99.0),
                    ("6768-6", None),
                ],
            }
            for code in known["condition"]:
                responses[f"/count/condition?code={code}"] = _suppressed_or_count(
                    conn,
                    "SELECT COUNT(DISTINCT patient_token) FROM gold_conditions WHERE code = ?",
                    [code],
                )
            for drug in known["medication"]:
                pattern = "%" + drug.strip().lower().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
                responses[f"/count/medication?drug={drug}"] = _suppressed_or_count(
                    conn,
                    "SELECT COUNT(DISTINCT patient_token) FROM gold_medications "
                    "WHERE lower(generic_ingredients) LIKE ? ESCAPE '\\'",
                    [pattern],
                )
            for code, gt in known["lab"]:
                key = f"/count/lab?code={code}" + (f"&gt={gt:g}" if gt is not None else "")
                if gt is None:
                    responses[key] = _suppressed_or_count(
                        conn,
                        "SELECT COUNT(DISTINCT patient_token) FROM gold_observations WHERE code = ?",
                        [code],
                    )
                else:
                    responses[key] = _suppressed_or_count(
                        conn,
                        "SELECT COUNT(DISTINCT patient_token) FROM gold_observations "
                        "WHERE code = ? AND value > ?",
                        [code, float(gt)],
                    )
        finally:
            conn.close()

    (out_dir / "demo-responses.json").write_text(
        json.dumps(responses, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )

    # Static Spaces serve files from the repo root (no /static prefix).
    html = (ROOT / "src" / "static" / "index.html").read_text(encoding="utf-8")
    html = html.replace("/static/app.css", "./app.css").replace("/static/app.js", "./app.js")
    html = html.replace('href="/docs"', 'href="https://github.com/Sachin-Weerakoon/Medical-Data-Pipeline"')
    html = html.replace('Checking API', 'Static Demo')
    (out_dir / "index.html").write_text(html, encoding="utf-8")
    (out_dir / "app.css").write_text(
        (ROOT / "src" / "static" / "app.css").read_text(encoding="utf-8"), encoding="utf-8"
    )
    (out_dir / "app.js").write_text(
        (ROOT / "src" / "static" / "app.js").read_text(encoding="utf-8"), encoding="utf-8"
    )
    (out_dir / "demo-fetch.js").write_text(
        """// Offline adapter for the static HF Space demo: serves precomputed aggregate responses.
(function () {
  const originalFetch = window.fetch.bind(window);
  let responses = {};
  const load = originalFetch('./demo-responses.json').then((r) => r.json()).then((d) => { responses = d; });
  window.fetch = async function (input, init) {
    await load;
    const raw = typeof input === 'string' ? input : input.url;
    const url = new URL(raw, window.location.origin);
    const key = url.pathname + (url.search || '');
    const entry = responses[key] || {
      status: 403,
      body: { detail: 'Suppressed by k-anonymity policy.' },
    };
    return new Response(JSON.stringify(entry.body), {
      status: entry.status,
      headers: { 'Content-Type': 'application/json' },
    });
  };
})();
""",
        encoding="utf-8",
    )
    html = html.replace(
        "<script src=./app.js defer></script>",
        "<script src=./demo-fetch.js defer></script>\n  <script src=./app.js defer></script>",
    )
    (out_dir / "index.html").write_text(html, encoding="utf-8")

    (out_dir / "README.md").write_text(
        """---
title: Mini Clinical Data Platform
emoji: "\U0001F3E5"
colorFrom: blue
colorTo: green
sdk: static
pinned: false
---

# Mini Clinical Data Platform — Interactive Static Demo

A self-contained, aggregate-only demo of the privacy-preserving clinical data pipeline.

- Runs the same research console UI with precomputed responses from **synthetic data** (no real patient records, CSVs, DuckDB files, or keys are included).
- Demonstrates strict `k >= 10` suppression (HTTP 403 for small cells), row accounting, transformation/removed-row audit trails, composition-firewall metadata, and a signed run manifest.
- Certified research cohort on the synthetic demo dataset: **12** (the real dataset's answer is **66**).

Source code: https://github.com/Sachin-Weerakoon/Medical-Data-Pipeline
""",
        encoding="utf-8",
    )

    print("Wrote static demo bundle to", out_dir)


if __name__ == "__main__":
    main()
