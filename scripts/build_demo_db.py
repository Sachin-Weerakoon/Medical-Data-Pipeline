"""Build a self-contained demo Gold database from synthetic (non-PII) data.

Used by the Hugging Face Space / demo Docker image so the app runs without
shipping real clinical CSVs.
"""

from __future__ import annotations

import argparse
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from run_pipeline import run_pipeline

try:
    from tests.generate_bad_data import generate_synthetic_dataset
except ModuleNotFoundError:  # pragma: no cover - demo image may copy only this script
    import importlib.util
    import sys

    script_dir = Path(__file__).resolve().parent
    candidate = script_dir.parent / "tests" / "generate_bad_data.py"
    spec = importlib.util.spec_from_file_location("generate_bad_data", candidate)
    if spec is None or spec.loader is None:
        raise
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    generate_synthetic_dataset = module.generate_synthetic_dataset


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, default=Path("/data/gold.duckdb"))
    parser.add_argument("--work-db", type=Path, default=Path("/tmp/work.duckdb"))
    parser.add_argument("--key-path", type=Path, default=Path("/tmp/.pseudonym_key"))
    args = parser.parse_args()

    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.work_db.parent.mkdir(parents=True, exist_ok=True)
    args.key_path.parent.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory() as tmp:
        data_dir = Path(tmp) / "data"
        generate_synthetic_dataset(data_dir)
        run_pipeline(
            data_dir=data_dir,
            work_db_path=args.work_db,
            gold_db_path=args.out,
            shift_dates=False,
            key_path=args.key_path,
            manifest_path=None,
        )


if __name__ == "__main__":
    main()
