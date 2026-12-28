"""Build a free Static Space bundle with REAL aggregate-only results from gold.duckdb.

No raw CSVs, PII, or live DB are published: only k-suppressed count responses,
row accounting, transformation/removed-row audit, and the signed run manifest.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import duckdb

from src.queries import K_ANONYMITY_THRESHOLD, SuppressedResultError


def _safe_response(fn, *args, **kwargs) -> dict[str, object]:
    try:
        return {"status": 200, "body": {"count": fn(*args, **kwargs)}}
    except SuppressedResultError:
        return {"status": 403, "body": {"detail": "Suppressed by k-anonymity policy."}}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--gold-db", type=Path, default=Path("gold.duckdb"))
    parser.add_argument("--out", type=Path, default=Path("hf_static_real"))
    args = parser.parse_args()

    conn = duckdb.connect(str(args.gold_db), read_only=True)
    try:
        from src import queries

        responses: dict[str, dict[str, object]] = {
            "/health": {"status": 200, "body": {"status": "ok"}},
            "/research/t2d-metformin-hba1c": _safe_response(
                queries.count_t2d_metformin_hba1c, conn
            ),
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

        condition_codes = [
            r[0]
            for r in conn.execute(
                "SELECT code FROM gold_conditions GROUP BY code ORDER BY COUNT(*) DESC LIMIT 10"
            ).fetchall()
        ]
        for extra in ("44054006", "DOES-NOT-EXIST"):
            if extra not in condition_codes:
                condition_codes.append(extra)
        for code in condition_codes:
            responses[f"/count/condition?code={code}"] = _safe_response(
                queries.count_by_condition, conn, code
            )

        drug_terms = ["metformin", "aspirin", "atorvastatin", "lisinopril", "unknown-drug-xyz"]
        for term in drug_terms:
            responses[f"/count/medication?drug={term}"] = _safe_response(
                queries.count_by_medication, conn, term
            )

        lab_codes = [
            r[0]
            for r in conn.execute(
                "SELECT code FROM gold_observations GROUP BY code ORDER BY COUNT(*) DESC LIMIT 10"
            ).fetchall()
        ]
        if "4548-4" not in lab_codes:
            lab_codes.append("4548-4")
        for code in lab_codes:
            responses[f"/count/lab?code={code}"] = _safe_response(
                queries.count_by_lab, conn, code
            )
        for gt in (5.7, 7.0, 99.0):
            responses[f"/count/lab?code=4548-4&gt={gt:g}"] = _safe_response(
                queries.count_by_lab, conn, "4548-4", gt=gt
            )
    finally:
        conn.close()

    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "demo-responses.json").write_text(
        json.dumps(responses, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )

    html = (ROOT / "src" / "static" / "index.html").read_text(encoding="utf-8")
    html = html.replace("/static/app.css", "./app.css").replace("/static/app.js", "./app.js")
    html = html.replace('href="/docs"', 'href="https://github.com/Sachin-Weerakoon/Medical-Data-Pipeline"')
    html = html.replace("Checking API", "Real Data Snapshot")
    html = html.replace(
        "<script src=./app.js defer></script>",
        "<script src=./demo-fetch.js defer></script>\n  <script src=./app.js defer></script>",
    )
    (out_dir / "index.html").write_text(html, encoding="utf-8")
    (out_dir / "app.css").write_text(
        (ROOT / "src" / "static" / "app.css").read_text(encoding="utf-8"), encoding="utf-8"
    )
    (out_dir / "app.js").write_text(
        (ROOT / "src" / "static" / "app.js").read_text(encoding="utf-8"), encoding="utf-8"
    )
    (out_dir / "demo-fetch.js").write_text(
        """// Static snapshot adapter: serves real, k-suppressed aggregate responses.
(function () {
  const originalFetch = window.fetch.bind(window);
  let responses = {};
  const load = originalFetch('./demo-responses.json').then((r) => r.json()).then((d) => { responses = d; });
  window.fetch = async function (input) {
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
    answer = responses["/research/t2d-metformin-hba1c"]["body"].get("count", "SUPPRESSED")
    (out_dir / "README.md").write_text(
        f"""---
title: Mini Clinical Data Platform - Real Data
emoji: "\U0001F3E5"
colorFrom: blue
colorTo: green
sdk: static
pinned: false
---

# Mini Clinical Data Platform - Real Data Snapshot

Interactive, aggregate-only research console built from the **real de-identified `gold.duckdb`**.

- Certified research cohort: **{answer}** (same as `run_pipeline.py` and `scripts/verify_answer.py`)
- Strict `k >= {K_ANONYMITY_THRESHOLD}` suppression: counts below 10 (including 0) return HTTP 403 with no number.
- Real row accounting, transformation log, removed-row audit, and signed run manifest.
- Only precomputed aggregate responses are hosted here: no raw CSVs, no DuckDB file, no PII, no keys.

Source code: https://github.com/Sachin-Weerakoon/Medical-Data-Pipeline
""",
        encoding="utf-8",
    )
    print("Wrote real-data static bundle to", out_dir, "| research answer:", answer, "| responses:", len(responses))


if __name__ == "__main__":
    main()
