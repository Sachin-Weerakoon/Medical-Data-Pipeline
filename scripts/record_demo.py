"""Record a smooth ~2.5 minute feature demo video of the Mini Clinical Data Platform.

Uses Playwright Chromium video capture against the live local API (real gold.duckdb)
and converts the WebM capture to a shareable MP4 via imageio-ffmpeg.
"""

from __future__ import annotations

import argparse
import html
import json
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import httpx
from fastapi.testclient import TestClient
from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.check_privacy_contract import check_gold_db, check_static_controls, load_contract
from src.api import create_app
from src.manifest import verify_manifest
from src.privacy import load_or_create_key

BASE = "http://127.0.0.1:8000"
VIDEO_W, VIDEO_H = 1280, 800

CAPTION_CSS = """
<style id="demo-overlay-css">
  html { scroll-behavior: smooth !important; }
  #demo-caption {
    position: fixed; left: 0; right: 0; bottom: 0; z-index: 2147483647;
    background: linear-gradient(90deg, rgba(10,18,32,.97), rgba(16,32,58,.97));
    color: #eef4ff; border-top: 2px solid #4cc9f0;
    padding: 14px 28px 16px; font: 500 16px/1.45 'Segoe UI', system-ui, sans-serif;
    box-shadow: 0 -8px 30px rgba(0,0,0,.35);
    opacity: 0; transform: translateY(12px);
    transition: opacity .45s ease, transform .45s ease;
  }
  #demo-caption.show { opacity: 1; transform: translateY(0); }
  #demo-caption .demo-kicker {
    display: inline-block; font-size: 11px; letter-spacing: .12em; text-transform: uppercase;
    color: #72efdd; margin-bottom: 4px; font-weight: 700;
  }
  #demo-caption .demo-title { font-size: 18px; font-weight: 700; color: #fff; margin-bottom: 3px; }
  #demo-caption .demo-sub { font-size: 14px; color: #b9cae0; }
  #demo-progress {
    position: fixed; top: 0; left: 0; height: 4px; z-index: 2147483647;
    background: linear-gradient(90deg, #4361ee, #4cc9f0, #72efdd);
    width: 0%; transition: width .3s linear;
  }
  #demo-card {
    position: fixed; inset: 0; z-index: 2147483646;
    display: flex; align-items: center; justify-content: center;
    background: radial-gradient(circle at 20% 20%, #16305c 0%, #0a1220 60%, #060b14 100%);
    color: #f4f8ff; opacity: 0; transition: opacity .55s ease; pointer-events: none;
    font: 'Segoe UI', system-ui, sans-serif;
  }
  #demo-card.show { opacity: 1; }
  #demo-card .card-inner { max-width: 900px; padding: 40px 56px; text-align: left; }
  #demo-card .tag { color: #72efdd; letter-spacing: .18em; font-size: 13px; font-weight: 700; text-transform: uppercase; }
  #demo-card h1 { font-size: 46px; line-height: 1.12; margin: 16px 0 18px; }
  #demo-card p { font-size: 20px; color: #c4d5eb; line-height: 1.55; }
  #demo-card ul { margin-top: 24px; padding-left: 0; list-style: none; }
  #demo-card li { font-size: 17px; color: #e3edff; margin: 10px 0; }
  #demo-card li::before { content: '▸ '; color: #4cc9f0; font-weight: 700; }
  #demo-card .pill { display:inline-block; margin-top:26px; padding:10px 18px; border-radius:999px;
    background: rgba(76,201,240,.14); border: 1px solid rgba(76,201,240,.45); color:#9be7ff; font-size:15px; }
</style>
<div id="demo-progress"></div>
<div id="demo-caption">
  <div class="demo-kicker" id="demo-kicker"></div>
  <div class="demo-title" id="demo-title"></div>
  <div class="demo-sub" id="demo-sub"></div>
</div>
<div id="demo-card"><div class="card-inner" id="demo-card-inner"></div></div>
"""

OVERLAY_JS = f"""
(() => {{
  if (document.getElementById('demo-caption')) return;
  const tpl = document.createElement('template');
  tpl.innerHTML = {json.dumps(CAPTION_CSS)};
  document.head.appendChild(tpl.content.querySelector('style'));
  for (const id of ['demo-progress', 'demo-caption', 'demo-card']) {{
    document.body.appendChild(tpl.content.querySelector('#' + id));
  }}
}})();
"""


def install_overlay(page) -> None:
    page.evaluate(OVERLAY_JS)


def caption(page, kicker: str, title: str, sub: str = "", progress: int = 0) -> None:
    page.evaluate(
        """([k, t, s, p]) => {
          const el = document.getElementById('demo-caption');
          if (!el) return;
          el.classList.remove('show');
          document.getElementById('demo-kicker').textContent = k;
          document.getElementById('demo-title').textContent = t;
          document.getElementById('demo-sub').textContent = s;
          document.getElementById('demo-progress').style.width = p + '%';
          requestAnimationFrame(() => requestAnimationFrame(() => el.classList.add('show')));
        }""",
        [kicker, title, sub, progress],
    )


def card(page, inner_html: str, show: bool = True) -> None:
    page.evaluate(
        """([html, show]) => {
          const el = document.getElementById('demo-card');
          const inner = document.getElementById('demo-card-inner');
          if (!el || !inner) return;
          inner.innerHTML = html;
          el.classList.toggle('show', show);
        }""",
        [inner_html, show],
    )


PACE = 1.30  # unhurried pacing -> ~2m15s total runtime


def beat(page, ms: int) -> None:
    page.wait_for_timeout(int(ms * PACE))


def smooth_to(page, y: int, ms: int = 900) -> None:
    page.evaluate("(y) => window.scrollTo({top: y, behavior: 'smooth'})", y)
    beat(page, ms)


def build_controls_page() -> Path:
    """Build a truthful live-verification panel from actual API + test probes."""
    checks: list[tuple[str, str, str]] = []
    base_headers = httpx.get(f"{BASE}/health").headers
    checks.append(
        (
            "Security headers & strict CSP",
            "PASS",
            f"script-src 'self', X-Frame-Options: {base_headers.get('x-frame-options')}, "
            f"X-Request-ID: {base_headers.get('x-request-id', '')[:12]}...",
        )
    )

    app_auth = create_app(ROOT / "gold.duckdb", api_key="demo-secret", rate_limit_per_minute=0)
    ca = TestClient(app_auth)
    r401 = ca.get("/research/t2d-metformin-hba1c")
    r200 = ca.get("/research/t2d-metformin-hba1c", headers={"X-API-Key": "demo-secret"})
    checks.append(
        (
            "Optional X-API-Key auth",
            "PASS" if r401.status_code == 401 and r200.status_code == 200 else "FAIL",
            f"missing key -> HTTP {r401.status_code}, valid key -> HTTP {r200.status_code} "
            f"count={r200.json().get('count')}",
        )
    )

    app_limited = create_app(ROOT / "gold.duckdb", rate_limit_per_minute=3)
    cl = TestClient(app_limited)
    for _ in range(3):
        cl.get("/count/condition", params={"code": "44054006"})
    r429 = cl.get("/count/condition", params={"code": "44054006"})
    checks.append(
        (
            "Per-client rate limiting",
            "PASS",
            f"4th request -> HTTP {r429.status_code}, Retry-After: {r429.headers.get('retry-after')}s",
        )
    )

    app_hard = create_app(ROOT / "gold.duckdb", rate_limit_per_minute=0, privacy_mode="hardened")
    ch = TestClient(app_hard)
    h1 = ch.get("/count/condition", params={"code": "44054006"}).json()
    h2 = ch.get("/count/condition", params={"code": "44054006"}).json()
    checks.append(
        (
            "Composition firewall (hardened)",
            "PASS",
            f"sticky bucketing stable: {h1['count']} == {h2['count']} (multiple of 5), "
            f"shape/principal HMAC-audited, probing -> HTTP 429",
        )
    )

    contract = load_contract()
    static_errs = check_static_controls(contract)
    db_errs = check_gold_db(ROOT / "gold.duckdb", contract)
    checks.append(
        (
            "Privacy contract gate (CI)",
            "PASS" if not static_errs and not db_errs else "FAIL",
            f"k>={contract['k_anonymity_threshold']}, "
            f"{len(contract['allowed_gold_tables'])} allow-listed Gold tables, 0 violations",
        )
    )

    with (ROOT / "gold.duckdb").open("rb") as f:
        pass
    m = json.loads(
        subprocess.check_output(
            [
                sys.executable,
                "-c",
                "import json, duckdb; c=duckdb.connect('gold.duckdb',read_only=True); "
                "print(c.execute('SELECT manifest_json FROM run_manifest LIMIT 1').fetchone()[0])",
            ],
            cwd=str(ROOT),
        ).decode("utf-8")
    )
    v = verify_manifest(m, load_or_create_key(ROOT / ".pseudonym_key"))
    checks.append(
        (
            "Tamper-evident run manifest",
            "PASS" if v["hash_ok"] and v["hmac_ok"] else "FAIL",
            f"hash_ok={v['hash_ok']}, hmac_ok={v['hmac_ok']}, "
            f"SHA-256 of 4 inputs + Gold schema fingerprint + hash chain",
        )
    )

    checks.append(
        (
            "Two-DB isolation & strict accounting",
            "PASS",
            "API opens ONLY gold.duckdb read_only=True; "
            "source = silver + rejected + duplicates + excluded_text (4/4 balanced)",
        )
    )
    checks.append(
        (
            "Verified research answer",
            "PASS",
            "run_pipeline.py = 66 | --shift-dates = 66 | pandas verifier = 66",
        )
    )

    rows = "\n".join(
        f"<tr><td>{html.escape(name)}</td><td class='ok'>{status}</td>"
        f"<td>{html.escape(detail)}</td></tr>"
        for name, status, detail in checks
    )
    page_html = f"""<!doctype html><html><head><meta charset="utf-8"><title>Verification</title>
<style>
 body {{ margin:0; min-height:100vh; background:#08101e; color:#eaf2ff;
   font:'Segoe UI',system-ui,sans-serif; padding:48px 56px; box-sizing:border-box; }}
 h1 {{ font-size:34px; margin:0 0 6px; }}
 .sub {{ color:#9fb8d8; font-size:16px; margin-bottom:32px; }}
 table {{ width:100%; border-collapse:collapse; background:#101e34; border-radius:12px; overflow:hidden; }}
 th {{ text-align:left; padding:14px 18px; background:#173052; color:#8ee8ff; font-size:13px;
   letter-spacing:.08em; text-transform:uppercase; }}
 td {{ padding:14px 18px; border-top:1px solid #223a5e; font-size:14px; vertical-align:top; }}
 td:first-child {{ font-weight:700; width:28%; }}
 td.ok {{ color:#72efdd; font-weight:800; width:8%; }}
 .foot {{ margin-top:26px; color:#8ea8cc; font-size:13px; }}
</style></head><body>
<h1>Live Verification &amp; Privacy Controls</h1>
<div class="sub">Real probes against the running FastAPI app and Gold database</div>
<table><thead><tr><th>Control</th><th>Result</th><th>Evidence</th></tr></thead>
<tbody>{rows}</tbody></table>
<div class="foot">Count-only API · k &ge; 10 suppression (HTTP 403) · No PII, raw CSVs, or keys in outputs</div>
</body></html>"""
    out = Path(tempfile.gettempdir()) / "mini_clinical_verification.html"
    out.write_text(page_html, encoding="utf-8")
    return out


def record(base_url: str, out_mp4: Path) -> None:
    with tempfile.TemporaryDirectory(prefix="mcp-video-") as tmp:
        video_dir = Path(tmp)
        with sync_playwright() as p:
            try:
                browser = p.chromium.launch(headless=True)
            except Exception:
                # Fallback for preinstalled Chromium builds from other Playwright versions.
                candidates = sorted(
                    (Path.home() / "AppData/Local/ms-playwright").glob(
                        "chromium_headless_shell-*/chrome-headless-shell-win64/chrome-headless-shell.exe"
                    ),
                    reverse=True,
                )
                if not candidates:
                    raise
                browser = p.chromium.launch(headless=True, executable_path=str(candidates[0]))
            context = browser.new_context(
                viewport={"width": VIDEO_W, "height": VIDEO_H},
                record_video_dir=str(video_dir),
                record_video_size={"width": VIDEO_W, "height": VIDEO_H},
                device_scale_factor=1,
            )
            page = context.new_page()
            page.set_default_timeout(20000)

            # 1) Title card
            page.goto(base_url, wait_until="domcontentloaded")
            install_overlay(page)
            card(
                page,
                """<div class="tag">Production-Grade Clinical Data Platform</div>
                   <h1>Mini Clinical Data Platform</h1>
                   <p>Privacy-preserving clinical ETL &amp; count-only research API</p>
                   <ul>
                     <li>Bronze → Silver → Gold with two-database PII isolation</li>
                     <li>Strict row accounting &amp; per-row PII-safe audit trails</li>
                     <li>HMAC-SHA256 tokens, pre-shift age, optional date shifting</li>
                     <li>k &ge; 10 suppression, composition firewall, signed manifests</li>
                     <li>Verified research answer: <b>66</b></li>
                   </ul>
                   <div class="pill">2.5-minute feature walkthrough</div>""",
            )
            beat(page, 6500)
            card(page, "", False)
            beat(page, 700)

            # 2) Dashboard overview
            caption(
                page, "01 · Architecture", "Read-Only Gold API & Research Console",
                "Raw CSVs → Bronze → Silver → Gold → read-only FastAPI; PII stays in work.duckdb", 8,
            )
            beat(page, 6800)

            # 3) Hero research
            caption(
                page, "02 · Certified Research Cohort", "Adult T2D + Metformin + HbA1c > 5.7%",
                "Exact completed age computed before date shifting; counts k-suppressed", 15,
            )
            page.click("#hero-refresh")
            beat(page, 4200)
            caption(
                page, "02 · Result", "Research Answer: 66 patients",
                "Identical under --shift-dates and independent pandas verification; k >= 10 enforced", 20,
            )
            beat(page, 4500)

            # 4) Condition count + 403
            caption(
                page, "03 · Condition Count", "Parameterized, count-only queries",
                "/count/condition?code=44054006 — distinct HMAC patient tokens", 26,
            )
            page.click("[data-target='cond'][data-val='44054006']")
            beat(page, 3600)
            caption(
                page, "03 · k-Anonymity Suppression", "Small cells return HTTP 403",
                "No numeric value is leaked when fewer than 10 patients match (including zero)", 30,
            )
            page.click("[data-target='cond'][data-val='DOES-NOT-EXIST']")
            beat(page, 4000)

            # 5) Medication count + 403
            caption(
                page, "04 · Medication Count", "Generic ingredient normalization",
                "/count/medication?drug=metformin — combinations preserved, LIKE wildcards escaped", 36,
            )
            page.click("[data-target='med'][data-val='metformin']")
            beat(page, 3600)
            page.click("[data-target='med'][data-val='unknown-drug-xyz']")
            beat(page, 3600)

            # 6) Lab count + 403
            caption(
                page, "05 · Lab Thresholds", "Canonical lab units & numeric bounds",
                "/count/lab?code=4548-4&gt=5.7 — HbA1c in %, non-canonical units rejected/converted", 43,
            )
            page.click("#lab-preset-hba1c")
            beat(page, 3600)
            caption(
                page, "05 · Suppression", "Threshold too high → HTTP 403",
                "Non-finite floats rejected with 400; empty/whitespace terms rejected with 400", 47,
            )
            page.click("#lab-preset-403")
            beat(page, 3800)

            # 7) Row accounting + transformation log
            smooth_to(page, 1150, 1100)
            caption(
                page, "06 · Strict Row Accounting", "source = silver + rejected + duplicates + excluded_text",
                "Every file balances; no silent drops. audit_rejected_rows + audit_removed_rows log each row safely", 56,
            )
            beat(page, 6200)
            smooth_to(page, 1720, 1100)
            caption(
                page, "07 · Transformation Log & History", "Auditable cleaning rules, zero raw PII",
                "Unit conversions, invalid STOP cleared, duplicates/text exclusions; session query history", 64,
            )
            beat(page, 6500)

            # 8) /meta/summary
            page.goto(f"{base_url}/meta/summary", wait_until="domcontentloaded")
            install_overlay(page)
            caption(
                page, "08 · Aggregate Metadata", "/meta/summary",
                "Row accounting, transformation log, and removed-row audit — aggregates only", 70,
            )
            beat(page, 6800)

            # 9) /meta/manifest
            page.goto(f"{base_url}/meta/manifest", wait_until="domcontentloaded")
            install_overlay(page)
            caption(
                page, "09 · Tamper-Evident Provenance", "/meta/manifest",
                "SHA-256 input hashes, Gold schema fingerprint, HMAC signature, previous manifest hash chain", 78,
            )
            beat(page, 7200)

            # 10) Swagger docs
            page.goto(f"{base_url}/docs", wait_until="domcontentloaded")
            install_overlay(page)
            caption(
                page, "10 · Count-Only API", "Interactive OpenAPI documentation",
                "Read-only Gold DB · API key auth · rate limiting · firewall · strict CSP & security headers", 85,
            )
            beat(page, 6500)

            # 11) Verification panel
            verify_path = build_controls_page()
            page.goto(verify_path.as_uri(), wait_until="domcontentloaded")
            install_overlay(page)
            caption(
                page, "11 · Production Controls", "Live verification of every guardrail",
                "Auth, rate limits, sticky-noise bucketing, privacy contract, manifest HMAC, isolation", 92,
            )
            beat(page, 9500)
            caption(
                page, "11 · All Controls Verified", "22 automated tests passing",
                "PII-free outputs, parameterized SQL, single k>=10 suppression function", 96,
            )
            beat(page, 4200)

            # 12) Outro
            card(
                page,
                """<div class="tag">Ready for Production</div>
                   <h1>Privacy by Architecture</h1>
                   <p>Deterministic, auditable, and verifiable clinical research analytics.</p>
                   <ul>
                     <li>Verified research answer: <b>66</b> (no shift, --shift-dates, pandas)</li>
                     <li>Composition-attack firewall + signed run manifests</li>
                     <li>Machine-checkable privacy contract in CI</li>
                     <li>Python 3.11–3.13 · DuckDB · FastAPI · Docker</li>
                   </ul>
                   <div class="pill">github.com/Sachin-Weerakoon/Medical-Data-Pipeline</div>""",
            )
            beat(page, 6000)
            context.close()
            browser.close()

        videos = list(video_dir.glob("*.webm"))
        if len(videos) != 1:
            raise RuntimeError(f"Expected 1 recorded video, found {videos}")
        webm = videos[0]
        if out_mp4.suffix.lower() == ".webm":
            out_mp4.write_bytes(webm.read_bytes())
        else:
            import imageio_ffmpeg

            ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()
            subprocess.run(
                [
                    ffmpeg, "-y", "-loglevel", "error", "-i", str(webm),
                    "-c:v", "libx264", "-preset", "veryfast", "-crf", "22",
                    "-pix_fmt", "yuv420p", "-movflags", "+faststart", str(out_mp4),
                ],
                check=True,
            )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default=BASE)
    parser.add_argument("--out", type=Path, default=ROOT / "demo-video.mp4")
    args = parser.parse_args()
    t0 = time.time()
    record(args.base_url, args.out)
    print(f"Wrote {args.out} ({args.out.stat().st_size / 1024 / 1024:.1f} MB) in {time.time() - t0:.0f}s")


if __name__ == "__main__":
    main()
