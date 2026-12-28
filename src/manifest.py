"""Manifest generation/verification for tamper-evident pipeline runs.

The manifest contains aggregate-only metadata (no PII, no raw row values).
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

MANIFEST_VERSION = 1


def _utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def hash_file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def canonical_json(payload: dict[str, Any]) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def compute_manifest_hash(payload: dict[str, Any]) -> str:
    body = {k: v for k, v in payload.items() if k not in {"manifest_hash", "manifest_hmac"}}
    return sha256_bytes(canonical_json(body).encode("utf-8"))


def sign_manifest_hash(manifest_hash: str, key: bytes) -> str:
    return hmac.new(key, f"manifest:{manifest_hash}".encode("utf-8"), hashlib.sha256).hexdigest()


def gold_schema_fingerprint(conn) -> str:
    """Hash Gold table/column names and types (schema metadata only, never row data)."""
    rows = conn.execute(
        """
        SELECT table_name, column_name, data_type, ordinal_position
        FROM information_schema.columns
        WHERE table_catalog = current_database() AND table_schema = 'main'
        ORDER BY table_name, ordinal_position
        """
    ).fetchall()
    payload = [
        {"table": r[0], "column": r[1], "type": r[2], "position": int(r[3])}
        for r in rows
    ]
    return sha256_bytes(canonical_json({"columns": payload}).encode("utf-8"))


def build_manifest(
    *,
    data_dir_name: str,
    input_files: list[dict[str, Any]],
    accounting: dict[str, dict[str, int]],
    transformation_log: list[dict[str, Any]],
    gold_counts: dict[str, int],
    shift_dates: bool,
    research_answer: int | str,
    suppressed: bool,
    key: bytes | None,
    previous_manifest_hash: str | None,
    gold_schema_hash: str,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "manifest_version": MANIFEST_VERSION,
        "created_at_utc": _utc_now(),
        "data_dir_name": data_dir_name,
        "input_files": sorted(input_files, key=lambda x: x["filename"]),
        "accounting": accounting,
        "transformation_log": sorted(
            transformation_log,
            key=lambda x: (str(x.get("file", "")), str(x.get("rule", ""))),
        ),
        "gold_counts": gold_counts,
        "shift_dates": shift_dates,
        "research_answer": research_answer,
        "suppressed": suppressed,
        "gold_schema_hash": gold_schema_hash,
        "previous_manifest_hash": previous_manifest_hash,
        "signed": bool(key),
    }
    manifest_hash = compute_manifest_hash(payload)
    payload["manifest_hash"] = manifest_hash
    payload["manifest_hmac"] = sign_manifest_hash(manifest_hash, key) if key else None
    return payload


def write_manifest_atomic(path: Path, manifest: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        tmp.write_text(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def read_manifest(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


def verify_manifest(manifest: dict[str, Any], key: bytes | None = None) -> dict[str, Any]:
    expected_hash = compute_manifest_hash(manifest)
    hash_ok = manifest.get("manifest_hash") == expected_hash
    hmac_ok: bool | None = None
    if key is not None and manifest.get("manifest_hmac"):
        expected_hmac = sign_manifest_hash(expected_hash, key)
        hmac_ok = hmac.compare_digest(str(manifest.get("manifest_hmac")), expected_hmac)
    return {
        "hash_ok": hash_ok,
        "hmac_ok": hmac_ok,
        "signed": bool(manifest.get("manifest_hmac")),
    }
