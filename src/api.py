"""Stage 4: Read-only FastAPI server over gold.duckdb with strict k >= 10 suppression."""

from __future__ import annotations

import os
from pathlib import Path

import duckdb
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse

from src import queries

DEFAULT_GOLD_DB = Path(os.environ.get("GOLD_DB_PATH", "gold.duckdb"))
STATIC_INDEX = Path(__file__).parent / "static" / "index.html"


def create_app(gold_db_path: Path | None = None) -> FastAPI:
    """Create a FastAPI app bound read-only to gold.duckdb."""
    db_path = Path(gold_db_path) if gold_db_path is not None else DEFAULT_GOLD_DB

    app = FastAPI(
        title="Mini Clinical Data Platform API",
        description="Count-only privacy-preserving research API over de-identified gold.duckdb (k >= 10).",
        version="1.0.0",
    )
    app.state.gold_db_path = db_path

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Cache-Control"] = "no-store"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; "
            "style-src 'self' 'unsafe-inline'; "
            "script-src 'self' 'unsafe-inline'; "
            "connect-src 'self'; "
            "frame-ancestors 'none'; "
            "base-uri 'self'"
        )
        return response

    @app.exception_handler(Exception)
    async def unhandled_exception_handler(request: Request, exc: Exception) -> JSONResponse:
        return JSONResponse(status_code=500, content={"detail": "Internal server error."})

    def _open_gold_readonly() -> duckdb.DuckDBPyConnection:
        target: Path = app.state.gold_db_path
        if not target.is_file():
            raise HTTPException(
                status_code=503,
                detail="Gold database not found. Run run_pipeline.py first.",
            )
        return duckdb.connect(str(target), read_only=True)

    def _run_suppressed(fn, *args, **kwargs) -> dict[str, int]:
        conn = _open_gold_readonly()
        try:
            count = fn(conn, *args, **kwargs)
        except queries.SuppressedResultError as exc:
            # HTTP 403 with zero numeric count leaked
            raise HTTPException(status_code=403, detail="Suppressed by k-anonymity policy.") from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        finally:
            conn.close()
        return {"count": count}

    @app.get("/", response_class=HTMLResponse, include_in_schema=False)
    def dashboard() -> HTMLResponse:
        """Serve the zero-dependency clinical research query dashboard."""
        if not STATIC_INDEX.is_file():
            raise HTTPException(status_code=404, detail="Dashboard UI not found.")
        return HTMLResponse(STATIC_INDEX.read_text(encoding="utf-8"))

    @app.get("/health")
    def health() -> dict[str, str]:
        conn = _open_gold_readonly()
        try:
            conn.execute("SELECT 1").fetchone()
        finally:
            conn.close()
        return {"status": "ok"}

    @app.get("/meta/summary")
    def meta_summary() -> dict[str, object]:
        """Return aggregate-only row accounting and transformation log (zero PII)."""
        conn = _open_gold_readonly()
        try:
            acct_rows = conn.execute(
                """
                SELECT source_file, source_rows, silver_rows, rejected_rows,
                       duplicate_rows, excluded_text_rows, balanced
                FROM file_accounting
                ORDER BY source_file
                """
            ).fetchall()
            log_rows = conn.execute(
                """
                SELECT file, rule, rows_affected
                FROM transformation_log
                ORDER BY file, rule
                """
            ).fetchall()
        finally:
            conn.close()

        return {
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
                for r in acct_rows
            ],
            "transformation_log": [
                {"file": r[0], "rule": r[1], "rows_affected": int(r[2])}
                for r in log_rows
            ],
        }

    @app.get("/research/t2d-metformin-hba1c")
    def research_t2d_metformin_hba1c() -> dict[str, int]:
        """Count adult T2D patients with HbA1c > 5.7% after first metformin start."""
        return _run_suppressed(queries.count_t2d_metformin_hba1c)

    @app.get("/count/condition")
    def count_condition(
        code: str = Query(..., min_length=1, max_length=64, description="SNOMED condition code"),
    ) -> dict[str, int]:
        return _run_suppressed(queries.count_by_condition, code)

    @app.get("/count/medication")
    def count_medication(
        drug: str = Query(..., min_length=1, max_length=128, description="Generic drug ingredient name"),
    ) -> dict[str, int]:
        return _run_suppressed(queries.count_by_medication, drug)

    @app.get("/count/lab")
    def count_lab(
        code: str = Query(..., min_length=1, max_length=64, description="LOINC lab code"),
        gt: float | None = Query(None, description="Optional strict lower bound on numeric value"),
    ) -> dict[str, int]:
        return _run_suppressed(queries.count_by_lab, code, gt=gt)

    return app


app = create_app()
