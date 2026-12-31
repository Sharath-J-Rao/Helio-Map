"""Per-camera self-learning calibration memory for Helio Map v1.0.

Learns physical camera/flight priors (NOT site pixels) via Exponential Moving Average
from verified, explicitly approved runs:
  - `k1` distortion prior
  - `global_scale` prior
  - `pitch_bias_deg`, `roll_bias_deg` gimbal-to-camera boresight
  - `gps_lag_s` (optional heading-opposite GPS-to-shutter latency prior)

Safety rule: NEVER updates automatically from an unapproved or failed run.
"""

from __future__ import annotations

import argparse
import datetime
import json
import re
from pathlib import Path

DEFAULT_PROFILES_DIR = Path(__file__).resolve().parent.parent / "files" / "calibration_profiles"

# Conservative automated quality gates matching Helio Map acceptance criteria
QUALITY_GATES = {
    "connected_components_eq": 1,
    "residual_after_median_cm_max": 12.0,
    "residual_after_p90_cm_max": 30.0,
    "gps_shift_median_m_max": 2.5,
    "global_scale_min": 0.92,
    "global_scale_max": 1.08,
    "reproj_consistency_max_err_c_max": 1e-6,
    "tie_temp_diff_median_c_max": 1.5,
}


def sanitize_camera_model(name: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", (name or "unknown").strip()).strip("_")
    return cleaned or "unknown"


def profile_path(camera_model: str, profiles_dir: Path = DEFAULT_PROFILES_DIR) -> Path:
    return profiles_dir / f"{sanitize_camera_model(camera_model)}.json"


def evaluate_quality_gates(manifest: dict) -> tuple[bool, dict[str, dict]]:
    """Evaluate all automated acceptance gates against a run manifest."""
    checks: dict[str, dict] = {}

    def _add(key: str, actual, threshold: str, passed: bool) -> None:
        checks[key] = {"actual": actual, "threshold": threshold, "passed": bool(passed)}

    comps = manifest.get("connected_components")
    _add("connected_components", comps, "== 1", comps == QUALITY_GATES["connected_components_eq"])

    cog_ok = bool(manifest.get("cog_validated_externally") and manifest.get("rio_cogeo_valid"))
    _add("cog_valid", cog_ok, "== True", cog_ok)

    res_med = manifest.get("residual_after_median_cm")
    _add(
        "residual_after_median_cm",
        res_med,
        f"<= {QUALITY_GATES['residual_after_median_cm_max']}",
        res_med is not None and float(res_med) <= QUALITY_GATES["residual_after_median_cm_max"],
    )

    res_p90 = manifest.get("residual_after_p90_cm")
    _add(
        "residual_after_p90_cm",
        res_p90,
        f"<= {QUALITY_GATES['residual_after_p90_cm_max']}",
        res_p90 is not None and float(res_p90) <= QUALITY_GATES["residual_after_p90_cm_max"],
    )

    gps_med = manifest.get("gps_shift_median_m")
    _add(
        "gps_shift_median_m",
        gps_med,
        f"<= {QUALITY_GATES['gps_shift_median_m_max']}",
        gps_med is not None and float(gps_med) <= QUALITY_GATES["gps_shift_median_m_max"],
    )

    scale = manifest.get("global_scale")
    _add(
        "global_scale",
        scale,
        f"[{QUALITY_GATES['global_scale_min']}, {QUALITY_GATES['global_scale_max']}]",
        scale is not None
        and QUALITY_GATES["global_scale_min"] <= float(scale) <= QUALITY_GATES["global_scale_max"],
    )

    st = manifest.get("sample_transfer") or {}
    err_c = st.get("reproj_consistency_max_err_c")
    _add(
        "reproj_consistency_max_err_c",
        err_c,
        f"<= {QUALITY_GATES['reproj_consistency_max_err_c_max']}",
        err_c is not None and float(err_c) <= QUALITY_GATES["reproj_consistency_max_err_c_max"],
    )

    rad = manifest.get("radiometry") or {}
    t_med = rad.get("tie_temp_diff_median_c")
    _add(
        "tie_temp_diff_median_c",
        t_med,
        f"<= {QUALITY_GATES['tie_temp_diff_median_c_max']}",
        t_med is not None and float(t_med) <= QUALITY_GATES["tie_temp_diff_median_c_max"],
    )

    all_passed = all(c["passed"] for c in checks.values())
    return all_passed, checks


def load_profile(camera_model: str, profiles_dir: Path = DEFAULT_PROFILES_DIR) -> dict | None:
    p = profile_path(camera_model, profiles_dir)
    if not p.exists():
        return None
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def update_profile_from_manifest(
    camera_model: str,
    manifest: dict,
    approved: bool = False,
    k1: float | None = None,
    alpha: float = 0.35,
    profiles_dir: Path = DEFAULT_PROFILES_DIR,
) -> tuple[bool, str, dict | None]:
    """Update a camera's calibration profile via EMA if approved and quality gates pass."""
    if not approved:
        return False, "Run not approved; calibration profile unchanged.", None
    passed, checks = evaluate_quality_gates(manifest)
    if not passed:
        failed = [k for k, v in checks.items() if not v["passed"]]
        return False, f"Quality gate failed ({', '.join(failed)}); calibration profile unchanged.", None

    profiles_dir.mkdir(parents=True, exist_ok=True)
    cam_key = sanitize_camera_model(camera_model)
    p = profile_path(cam_key, profiles_dir)
    existing = load_profile(cam_key, profiles_dir) or {}
    runs = int(existing.get("runs_learned", 0))

    new_obs = {
        "pitch_bias_deg": float(manifest.get("pitch_boresight_deg", 0.0)),
        "roll_bias_deg": float(manifest.get("roll_boresight_deg", 0.0)),
        "global_scale": float(manifest.get("global_scale", 1.0)),
        "k1": float(k1 if k1 is not None else manifest.get("k1", existing.get("k1", -0.20))),
    }
    w = 1.0 if runs == 0 else max(0.05, min(0.95, float(alpha)))
    merged = {}
    for field, val in new_obs.items():
        prev = existing.get(field)
        merged[field] = round(val if prev is None or runs == 0 else (1.0 - w) * float(prev) + w * val, 5)

    history = list(existing.get("approved_runs", []))
    run_id = manifest.get("run_id", "unknown")
    if run_id not in history:
        history.append(run_id)
    history = history[-25:]

    profile = {
        "camera_model": cam_key,
        "runs_learned": runs + 1,
        "ema_alpha": round(w, 3),
        "updated_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "last_run_id": run_id,
        "last_residual_median_cm": manifest.get("residual_after_median_cm"),
        "approved_runs": history,
        **merged,
    }
    p.write_text(json.dumps(profile, indent=2), encoding="utf-8")
    return True, f"Updated calibration profile '{cam_key}' ({profile['runs_learned']} run(s) learned).", profile


def _cli() -> None:
    parser = argparse.ArgumentParser(description="Helio Map calibration memory manager")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_stat = sub.add_parser("status", help="List learned camera profiles")
    p_stat.add_argument("--profiles-dir", default=str(DEFAULT_PROFILES_DIR))

    p_app = sub.add_parser("approve", help="Approve a finished run and update its camera profile")
    p_app.add_argument("run_id", help="Run folder name inside files/outputs/")
    p_app.add_argument("--camera-model", default="M3T")
    p_app.add_argument("--outputs-dir", default=str(DEFAULT_PROFILES_DIR.parent / "outputs"))
    p_app.add_argument("--profiles-dir", default=str(DEFAULT_PROFILES_DIR))
    p_app.add_argument("--alpha", type=float, default=0.35)

    args = parser.parse_args()
    if args.cmd == "status":
        pdir = Path(args.profiles_dir)
        files = sorted(pdir.glob("*.json")) if pdir.exists() else []
        if not files:
            print("No learned calibration profiles yet.")
            return
        for fp in files:
            print(fp.read_text(encoding="utf-8"))
    elif args.cmd == "approve":
        mpath = Path(args.outputs_dir) / args.run_id / "run_manifest.json"
        if not mpath.exists():
            raise SystemExit(f"Manifest not found: {mpath}")
        manifest = json.loads(mpath.read_text(encoding="utf-8"))
        ok, msg, prof = update_profile_from_manifest(
            args.camera_model, manifest, approved=True, alpha=args.alpha, profiles_dir=Path(args.profiles_dir)
        )
        print(msg)
        if prof:
            print(json.dumps(prof, indent=2))
        if not ok:
            raise SystemExit(1)


if __name__ == "__main__":
    _cli()
