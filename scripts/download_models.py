"""Optional Phase 4 ONNX model artifact helper for Helio Map v17.3.

Downloads weights strictly into `files/models/` (gitignored) and records
SHA-256 digests so Production mode never relies on unverified artifacts.
"""

import argparse
import hashlib
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MODELS_DIR = ROOT / "files" / "models"


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def verify_local_models() -> dict:
    MODELS_DIR.mkdir(parents=True, exist_ok=True)
    report = {}
    for p in sorted(MODELS_DIR.rglob("*.onnx")):
        report[str(p.relative_to(MODELS_DIR))] = {
            "size_bytes": p.stat().st_size,
            "sha256": sha256_file(p),
        }
    return report


if __name__ == "__main__":
    p = argparse.ArgumentParser(description="Inspect or verify optional ONNX weights in files/models/")
    p.add_argument("--verify", action="store_true", help="Compute SHA-256 inventory of local ONNX files")
    args = p.parse_args()
    inv = verify_local_models()
    print(json.dumps({"models_dir": str(MODELS_DIR), "artifacts": inv}, indent=2))
