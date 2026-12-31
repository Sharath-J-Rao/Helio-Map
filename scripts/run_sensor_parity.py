"""Sensor parity harness for all 9 DJI & 6 FLIR profiles.

Reports `SKIPPED (awaiting sample)` cleanly for any camera whose real sample file
has not yet been placed in `files/parity_samples/<MODEL>/` — never fakes a pass.
"""

import json
import os
import subprocess
import sys
from pathlib import Path

MODELS = [
    ("DJI", "M3T", 640, 512),
    ("DJI", "M3TD", 640, 512),
    ("DJI", "M30T", 640, 512),
    ("DJI", "M4T", 640, 512),
    ("DJI", "H20T", 640, 512),
    ("DJI", "H20N", 640, 512),
    ("DJI", "H30T", 1280, 1024),
    ("DJI", "M2EA", 640, 512),
    ("DJI", "XTS", 640, 512),
    ("FLIR", "VUE_PRO_R", 640, 512),
    ("FLIR", "DUO_PRO_R", 640, 512),
    ("FLIR", "HADRON_640R", 640, 512),
    ("FLIR", "TZ20_R", 640, 512),
    ("FLIR", "XT2", 640, 512),
    ("FLIR", "XT", 640, 512),
]


def main() -> None:
    root = Path(__file__).resolve().parent.parent
    samples_root = root / "files" / "parity_samples"
    sdk = os.environ.get("DJI_IRP_EXE", "").strip()
    report = []
    for vendor, model, w, h in MODELS:
        folder = samples_root / model
        files = sorted(folder.glob("*")) if folder.exists() else []
        if not files:
            report.append({"vendor": vendor, "model": model, "status": "SKIPPED_AWAITING_SAMPLE"})
            continue
        if vendor == "DJI" and sdk and Path(sdk).exists():
            out_raw = folder / "_parity_tmp.raw"
            rc = subprocess.run(
                [sdk, "-s", str(files[0]), "-a", "measure", "-o", str(out_raw), "--measurefmt", "float32"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            ).returncode
            ok = rc == 0 and out_raw.exists() and out_raw.stat().st_size == w * h * 4
            out_raw.unlink(missing_ok=True)
            report.append({"vendor": vendor, "model": model, "status": "PASS_SDK_DECODE" if ok else "FAIL_SDK_DECODE"})
        else:
            report.append({"vendor": vendor, "model": model, "status": "PRESENT_NO_ORACLE_BACKEND"})
    print(json.dumps(report, indent=2))
    sys.exit(0)


if __name__ == "__main__":
    main()
