"""Container entrypoint: ensure gold.duckdb exists, then start the API."""

from __future__ import annotations

import os
import subprocess
import sys
import urllib.request
from pathlib import Path


def ensure_gold_db(path: Path) -> None:
    if path.is_file():
        print(f"[entrypoint] Using existing Gold DB: {path}", flush=True)
        return

    path.parent.mkdir(parents=True, exist_ok=True)
    url = os.environ.get("GOLD_DB_URL", "").strip()
    if url:
        print("[entrypoint] Downloading Gold DB from GOLD_DB_URL...", flush=True)
        headers = {"User-Agent": "mini-clinical-platform"}
        auth = os.environ.get("GOLD_DB_URL_AUTH", "").strip()
        if auth:
            headers["Authorization"] = auth
        token = os.environ.get("HF_TOKEN", "").strip()
        if token and "huggingface.co" in url and "Authorization" not in headers:
            headers["Authorization"] = f"Bearer {token}"
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=120) as resp, path.open("wb") as f:
            while True:
                chunk = resp.read(1024 * 1024)
                if not chunk:
                    break
                f.write(chunk)
        print(f"[entrypoint] Downloaded Gold DB to {path} ({path.stat().st_size} bytes)", flush=True)
        return

    if os.environ.get("BUILD_DEMO_DB", "").strip() == "1":
        print("[entrypoint] BUILD_DEMO_DB=1: building synthetic demo Gold DB...", flush=True)
        subprocess.run(
            [
                sys.executable,
                "scripts/build_demo_db.py",
                "--out",
                str(path),
                "--work-db",
                "/tmp/work.duckdb",
                "--key-path",
                "/tmp/.pseudonym_key",
            ],
            check=True,
        )
        return

    raise SystemExit(
        f"Gold DB not found at {path}. Provide GOLD_DB_URL, mount a real gold.duckdb, "
        "or set BUILD_DEMO_DB=1 for a synthetic demo."
    )


def main() -> None:
    gold_path = Path(os.environ.get("GOLD_DB_PATH", "/data/gold.duckdb"))
    ensure_gold_db(gold_path)

    port = os.environ.get("PORT", "7860")
    cmd = [
        "uvicorn",
        "src.api:app",
        "--host",
        "0.0.0.0",
        "--port",
        port,
        "--proxy-headers",
    ]
    os.execvp(cmd[0], cmd)


if __name__ == "__main__":
    main()
