"""Stage 4: Read-only FastAPI server over gold.duckdb with strict k >= 10 suppression."""

from __future__ import annotations

import hmac
import json
import logging
import math
import os
import secrets
import threading
import time
import uuid
from collections import deque
from datetime import datetime, timezone
from pathlib import Path

import duckdb
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from src import queries
from src.privacy_firewall import DEFAULT_BUCKET_SIZE, QueryFirewall, VALID_MODES, canonical_shape

DEFAULT_GOLD_DB = Path(os.environ.get("GOLD_DB_PATH", "gold.duckdb"))
STATIC_DIR = Path(__file__).parent / "static"
STATIC_INDEX = STATIC_DIR / "index.html"
REQUIRED_TABLES = {
    "gold_patients",
    "gold_conditions",
    "gold_medications",
    "gold_observations",
    "file_accounting",
    "transformation_log",
    "audit_rejected_rows",
    "audit_removed_rows",
    "run_manifest",
}
RATE_LIMIT_WINDOW_SECONDS = 60.0
PROTECTED_PREFIXES = ("/count/", "/research/", "/meta/")

LOGGER = logging.getLogger("mini_clinical.api")


def _configure_logging() -> None:
    logger = logging.getLogger("mini_clinical")
    if logger.handlers:
        return
    level = os.environ.get("LOG_LEVEL", "INFO").upper()
    handler = logging.StreamHandler()
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s"))
    logger.addHandler(handler)
    logger.setLevel(level)
    logger.propagate = False


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise ValueError(f"{name} must be an integer") from exc
    if value < 0:
        raise ValueError(f"{name} must be non-negative")
    return value


def create_app(
    gold_db_path: Path | None = None,
    *,
    api_key: str | None = None,
    rate_limit_per_minute: int | None = None,
    privacy_mode: str | None = None,
    query_budget_per_minute: int | None = None,
    query_max_distinct_shapes: int | None = None,
) -> FastAPI:
    """Create a FastAPI app bound read-only to gold.duckdb.

    Production controls:
      - API_KEY env var (or api_key arg): require X-API-Key on data endpoints.
      - API_RATE_LIMIT_PER_MINUTE env var (default 120, 0 disables): per-client limit.
      - PRIVACY_MODE env var (strict|hardened, default strict): composition-attack defense.
      - QUERY_BUDGET_PER_MINUTE (default 60) / QUERY_MAX_DISTINCT_SHAPES (default 30).
      - GOLD_DB_PATH env var: path to the de-identified Gold DuckDB file.
    """
    _configure_logging()
    db_path = Path(gold_db_path) if gold_db_path is not None else DEFAULT_GOLD_DB

    resolved_api_key = api_key if api_key is not None else os.environ.get("API_KEY")
    if resolved_api_key is not None and not resolved_api_key.strip():
        resolved_api_key = None
    if rate_limit_per_minute is None:
        rate_limit_per_minute = _env_int("API_RATE_LIMIT_PER_MINUTE", 120)
    if rate_limit_per_minute < 0:
        raise ValueError("rate_limit_per_minute must be non-negative")

    resolved_privacy_mode = (
        privacy_mode if privacy_mode is not None else os.environ.get("PRIVACY_MODE", "strict")
    ).strip().lower()
    if resolved_privacy_mode not in VALID_MODES:
        raise ValueError(f"PRIVACY_MODE must be one of {sorted(VALID_MODES)}")
    if query_budget_per_minute is None:
        query_budget_per_minute = _env_int("QUERY_BUDGET_PER_MINUTE", 60)
    if query_max_distinct_shapes is None:
        query_max_distinct_shapes = _env_int("QUERY_MAX_DISTINCT_SHAPES", 30)

    firewall_secret = (
        os.environ.get("PSEUDONYM_KEY") or resolved_api_key or secrets.token_hex(32)
    ).encode("utf-8")
    firewall = QueryFirewall(
        firewall_secret,
        mode=resolved_privacy_mode,
        budget_per_minute=query_budget_per_minute,
        max_distinct_shapes=query_max_distinct_shapes,
    )

    rate_hits: dict[str, deque[float]] = {}
    rate_lock = threading.Lock()

    def _is_rate_limited(client_id: str) -> int | None:
        """Record a request and return Retry-After seconds when the limit is exceeded."""
        if rate_limit_per_minute == 0:
            return None
        now = time.monotonic()
        with rate_lock:
            hits = rate_hits.get(client_id)
            if hits is None:
                hits = deque()
                rate_hits[client_id] = hits
            cutoff = now - RATE_LIMIT_WINDOW_SECONDS
            while hits and hits[0] <= cutoff:
                hits.popleft()
            if len(hits) >= rate_limit_per_minute:
                retry_after = max(1, math.ceil(hits[0] + RATE_LIMIT_WINDOW_SECONDS - now))
                return retry_after
            hits.append(now)
            return None

    app = FastAPI(
        title="Mini Clinical Data Platform API",
        description=(
            "Count-only privacy-preserving research API over de-identified gold.duckdb "
            "(k >= 10 suppression, composition-attack firewall, rate limiting, optional API key)."
        ),
        version="1.2.0",
    )
    app.state.gold_db_path = db_path
    app.state.api_key_enabled = bool(resolved_api_key)
    app.state.rate_limit_per_minute = rate_limit_per_minute
    app.state.privacy_mode = resolved_privacy_mode

    if STATIC_DIR.is_dir():
        app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    @app.middleware("http")
    async def production_middleware(request: Request, call_next):
        request_id = uuid.uuid4().hex
        request.state.request_id = request_id
        started = time.perf_counter()
        path = request.url.path

        response: JSONResponse | object | None = None
        if any(path.startswith(prefix) for prefix in PROTECTED_PREFIXES):
            if resolved_api_key is not None:
                provided = request.headers.get("X-API-Key", "")
                if not provided or not hmac.compare_digest(provided, resolved_api_key):
                    response = JSONResponse(
                        status_code=401,
                        content={"detail": "Invalid or missing API key."},
                        headers={"WWW-Authenticate": "ApiKey"},
                    )
            if response is None:
                client_id = request.client.host if request.client and request.client.host else "unknown"
                retry_after = _is_rate_limited(client_id)
                if retry_after is not None:
                    response = JSONResponse(
                        status_code=429,
                        content={"detail": "Rate limit exceeded. Try again later."},
                        headers={"Retry-After": str(retry_after)},
                    )

        if response is None:
            try:
                response = await call_next(request)
            except Exception:
                LOGGER.exception(
                    "Unhandled request error request_id=%s method=%s path=%s",
                    request_id,
                    request.method,
                    path,
                )
                response = JSONResponse(status_code=500, content={"detail": "Internal server error."})

        elapsed_ms = (time.perf_counter() - started) * 1000.0
        response.headers["X-Request-ID"] = request_id
        response.headers["X-Process-Time-Ms"] = f"{elapsed_ms:.2f}"
        response.headers["X-Privacy-Mode"] = resolved_privacy_mode
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Cache-Control"] = "no-store"
        response.headers["Permissions-Policy"] = "geolocation=(), camera=(), microphone=()"
        response.headers["Cross-Origin-Opener-Policy"] = "same-origin"
        response.headers["X-Permitted-Cross-Domain-Policies"] = "none"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; "
            "style-src 'self' 'unsafe-inline'; "
            "script-src 'self'; "
            "connect-src 'self'; "
            "img-src 'self' data:; "
            "object-src 'none'; "
            "frame-ancestors 'none'; "
            "base-uri 'self'; "
            "form-action 'self'"
        )
        LOGGER.info(
            "request_id=%s method=%s path=%s status=%s duration_ms=%.2f",
            request_id,
            request.method,
            path,
            response.status_code,
            elapsed_ms,
        )
        return response

    def _open_gold_readonly() -> duckdb.DuckDBPyConnection:
        target: Path = app.state.gold_db_path
        if not target.is_file():
            raise HTTPException(
                status_code=503,
                detail="Gold database not found. Run run_pipeline.py first.",
            )
        try:
            return duckdb.connect(str(target), read_only=True)
        except (duckdb.Error, OSError) as exc:
            LOGGER.exception("Unable to open Gold database")
            raise HTTPException(status_code=503, detail="Gold database unavailable.") from exc

    def _run_suppressed(fn, *args, **kwargs) -> dict[str, int]:
        conn = _open_gold_readonly()
        try:
            count = fn(conn, *args, **kwargs)
        except queries.SuppressedResultError as exc:
            # HTTP 403 with zero numeric count leaked
            raise HTTPException(status_code=403, detail="Suppressed by k-anonymity policy.") from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except (duckdb.Error, OSError) as exc:
            LOGGER.exception("Gold query failed")
            raise HTTPException(status_code=503, detail="Gold database unavailable.") from exc
        finally:
            conn.close()
        return {"count": count}

    def _run_count(
        request: Request,
        endpoint: str,
        params: dict[str, str],
        fn,
        *args,
        **kwargs,
    ) -> dict[str, object]:
        """Firewall-guarded count query with k-suppression and optional bucketed responses."""
        principal_id = (
            request.headers.get("X-API-Key")
            or (request.client.host if request.client and request.client.host else "unknown")
        )
        decision = firewall.check(principal_id, canonical_shape(endpoint, params))
        request_id = getattr(request.state, "request_id", "")

        if not decision.allowed:
            LOGGER.info(
                "firewall decision=%s request_id=%s principal=%s endpoint=%s shape=%s",
                decision.reason,
                request_id,
                decision.principal_token,
                endpoint,
                decision.shape_token,
            )
            raise HTTPException(
                status_code=429,
                detail="Query privacy budget exceeded. Try again later.",
                headers={"Retry-After": str(decision.retry_after or 1)},
            )

        conn = _open_gold_readonly()
        try:
            count = fn(conn, *args, **kwargs)
        except queries.SuppressedResultError as exc:
            LOGGER.info(
                "firewall decision=suppressed request_id=%s principal=%s endpoint=%s shape=%s",
                request_id,
                decision.principal_token,
                endpoint,
                decision.shape_token,
            )
            raise HTTPException(status_code=403, detail="Suppressed by k-anonymity policy.") from exc
        except ValueError as exc:
            LOGGER.info(
                "firewall decision=invalid_input request_id=%s principal=%s endpoint=%s shape=%s",
                request_id,
                decision.principal_token,
                endpoint,
                decision.shape_token,
            )
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except (duckdb.Error, OSError) as exc:
            LOGGER.exception("Gold query failed")
            raise HTTPException(status_code=503, detail="Gold database unavailable.") from exc
        finally:
            conn.close()

        day_bucket = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        final_count, bucketed = firewall.count_for_decision(
            count, decision.shape_token, day_bucket=day_bucket
        )
        LOGGER.info(
            "firewall decision=allowed bucketed=%s request_id=%s principal=%s endpoint=%s shape=%s",
            bucketed,
            request_id,
            decision.principal_token,
            endpoint,
            decision.shape_token,
        )
        if bucketed:
            return {
                "count": final_count,
                "privacy": {
                    "mode": firewall.mode,
                    "k": queries.K_ANONYMITY_THRESHOLD,
                    "bucketed": True,
                    "bucket_size": DEFAULT_BUCKET_SIZE,
                },
            }
        return {"count": final_count}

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
            tables = {
                r[0]
                for r in conn.execute(
                    "SELECT table_name FROM information_schema.tables WHERE table_schema = 'main'"
                ).fetchall()
            }
            missing = REQUIRED_TABLES - tables
            if missing:
                raise HTTPException(status_code=503, detail="Gold database schema is incomplete.")
            unbalanced = conn.execute(
                "SELECT COUNT(*) FROM file_accounting WHERE NOT balanced"
            ).fetchone()[0]
            if unbalanced:
                raise HTTPException(status_code=503, detail="Gold database failed row-accounting validation.")
        except HTTPException:
            raise
        except (duckdb.Error, OSError) as exc:
            LOGGER.exception("Gold health check failed")
            raise HTTPException(status_code=503, detail="Gold database unavailable.") from exc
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
            removed_rows = conn.execute(
                """
                SELECT source_file, reason, COUNT(*)
                FROM audit_removed_rows
                GROUP BY source_file, reason
                ORDER BY source_file, reason
                """
            ).fetchall()
        except (duckdb.Error, OSError) as exc:
            LOGGER.exception("Gold metadata query failed")
            raise HTTPException(status_code=503, detail="Gold database unavailable.") from exc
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
            "removed_row_audit": [
                {"source_file": r[0], "reason": r[1], "rows": int(r[2])}
                for r in removed_rows
            ],
        }

    @app.get("/meta/manifest")
    def meta_manifest() -> dict[str, object]:
        """Return the signed aggregate-only run manifest stored in gold.duckdb."""
        conn = _open_gold_readonly()
        try:
            row = conn.execute(
                "SELECT manifest_hash, manifest_hmac, created_at_utc, manifest_json "
                "FROM run_manifest ORDER BY created_at_utc DESC LIMIT 1"
            ).fetchone()
        except (duckdb.Error, OSError) as exc:
            LOGGER.exception("Gold manifest query failed")
            raise HTTPException(status_code=503, detail="Gold database unavailable.") from exc
        finally:
            conn.close()
        if row is None or not row[3]:
            raise HTTPException(status_code=404, detail="No run manifest recorded.")
        try:
            manifest = json.loads(row[3])
        except json.JSONDecodeError as exc:
            raise HTTPException(status_code=503, detail="Run manifest is invalid.") from exc
        return manifest

    @app.get("/research/t2d-metformin-hba1c")
    def research_t2d_metformin_hba1c() -> dict[str, int]:
        """Count adult T2D patients with HbA1c > 5.7% after first metformin start."""
        return _run_suppressed(queries.count_t2d_metformin_hba1c)

    @app.get("/count/condition")
    def count_condition(
        request: Request,
        code: str = Query(..., min_length=1, max_length=64, description="SNOMED condition code"),
    ) -> dict[str, object]:
        return _run_count(request, "/count/condition", {"code": code}, queries.count_by_condition, code)

    @app.get("/count/medication")
    def count_medication(
        request: Request,
        drug: str = Query(..., min_length=1, max_length=128, description="Generic drug ingredient name"),
    ) -> dict[str, object]:
        return _run_count(request, "/count/medication", {"drug": drug}, queries.count_by_medication, drug)

    @app.get("/count/lab")
    def count_lab(
        request: Request,
        code: str = Query(..., min_length=1, max_length=64, description="LOINC lab code"),
        gt: float | None = Query(None, description="Optional strict lower bound on numeric value"),
    ) -> dict[str, object]:
        params: dict[str, str] = {"code": code}
        if gt is not None:
            params["gt"] = str(gt)
        return _run_count(request, "/count/lab", params, queries.count_by_lab, code, gt=gt)

    return app


app = create_app()
