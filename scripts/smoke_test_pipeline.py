"""Sanitized synthetic end-to-end smoke test (zero private GPS or proprietary frames).

Exercises Wallis filtering, SIFT feature detection, geometry rotation SO(3), and
reflection sidecar math cleanly for CI.
"""

import json
import subprocess
import sys
from pathlib import Path

import cv2
import numpy as np

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "sidecars"))

from heliomap_pipeline import apply_wallis_filter, build_r_c2w, detect_periodic_shift_risk


def main() -> None:
    rng = np.random.default_rng(42)
    # Build two overlapping synthetic thermal panel frames (640x512, Float32 °C)
    base = np.full((512, 640), 28.0, dtype=np.float32)
    for r in range(60, 450, 90):
        base[r : r + 55, 40:600] = 44.0
    base[120:130, 180:190] = 72.5  # injected synthetic hotspot
    noise_a = rng.normal(0.0, 0.3, base.shape).astype(np.float32)
    frame_a = base + noise_a

    # Verify Wallis + SIFT detects keypoints cleanly on synthetic thermal panels
    u8_a = np.clip((frame_a - 25.0) / 50.0 * 255.0, 0, 255).astype(np.float32)
    w_a = apply_wallis_filter(u8_a)
    kps, des = cv2.SIFT_create(nfeatures=200).detectAndCompute(w_a, None)
    assert len(kps) >= 20 and des is not None, f"Too few keypoints: {len(kps)}"

    # Verify SO(3) camera rotation & periodic-shift guard
    r = build_r_c2w(30.0, -88.0, 1.0)
    assert abs(float(np.linalg.det(r)) - 1.0) < 1e-10
    assert detect_periodic_shift_risk(np.array([0.0] * 8 + [1.2, 1.2]), np.zeros(10))

    # Verify reflection sidecar CLI
    out = subprocess.check_output(
        [
            sys.executable, str(ROOT / "sidecars" / "reflection_sidecar.py"),
            "--lat", "0.0", "--lon", "0.0", "--day-of-year", "172", "--utc-hour", "12.0",
        ],
        text=True,
    )
    rep = json.loads(out)
    assert "solar_glare_probability" in rep and rep["ml_model_status"] == "disabled_no_labeled_data"
    print(json.dumps({"ok": True, "wallis_keypoints": len(kps), "reflection_class": rep["class"]}))


if __name__ == "__main__":
    main()
