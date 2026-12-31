"""Lightweight zero-dependency local HTTP server for the Helio Map GUI.

Fixed for Python 3.10–3.14+ (no deprecated `cgi`), streaming downloads (no RAM spikes
on large COGs), dataset discovery (`files/inputs/`, `Data/M17/PTCYNp9nn1`, `Data/IR`),
and full wiring to the unified v17.3 pipeline (`sidecars/heliomap_pipeline.py`).
"""

import datetime
import json
import math
import mimetypes
import os
import re
import secrets
import shutil
import subprocess
import sys
import threading
import uuid
import urllib.parse
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path, PurePosixPath

ROOT = Path(__file__).resolve().parent.parent
WORKSPACE_PARENT = ROOT.parent
GUI_DIR = ROOT / "gui"
FILES_DIR = ROOT / "files"
OUTPUTS_DIR = FILES_DIR / "outputs"
INPUTS_DIR = FILES_DIR / "inputs"
QUAR_FILE = FILES_DIR / "quarantine" / "quarantined_frames.json"
CACHE_DIR = FILES_DIR / "cache"
SETTINGS_FILE = FILES_DIR / "settings.json"
HELIOMAP_EXE = ROOT / "target" / "release" / "heliomap.exe"
PIPELINE_PY = ROOT / "sidecars" / "heliomap_pipeline.py"
PARITY_PY = ROOT / "scripts" / "run_sensor_parity.py"
REFLECTION_PY = ROOT / "sidecars" / "reflection_sidecar.py"

DEFAULT_SETTINGS = {
    "emissivity": 0.95,
    "reflected_temp_c": 25.0,
    "humidity_pct": 50.0,
    "distance_m": 25.0,
    "correct_offsets": False,
    "fx_nominal": 758.33,
    "k1": -0.20,
    "gps_gate_m": 2.2,
    "workers": 8,
    "seam_blend_px": 5,
    "gsd_default": 0.10,
    "dji_irp_exe": "",
    "dji_sdk_auto_install": True,
    "sensor_vendor": "auto",
    "tiff_unit": "auto",
    "tiff_scale": 1.0,
    "tiff_offset": 0.0,
    "altitude_agl_fallback_m": 0.0,
    "fallback_gimbal_yaw_deg": 0.0,
    "fallback_gimbal_pitch_deg": -90.0,
    "fallback_gimbal_roll_deg": 0.0,
    "input_dir": "files/inputs",
    "output_dir": "files/outputs",
    "cache_dir": "files/cache/decoded_hashed",
    "profiles_dir": "files/calibration_profiles",
    "models_dir": "files/models",
    "parity_samples_dir": "files/parity_samples",
    "allowed_origins": "",
    "webhook_url": "",
    "default_run_mode": "production",
    "developer_mode": False,
    "cross_strip_gate_m": 2.2,
    "max_features": 450,
    "ties_per_pair": 8,
    "matcher": "sift",
    "geometry_backend": "internal",
    "camera_model": "auto",
    "fx_source": "auto",
    "surface_model": "sparse-3d",
    "surface_resolution_m": 2.0,
    "surface_support_radius_m": 4.0,
    "surface_min_ray_angle_deg": 2.0,
    "surface_max_ray_gap_m": 0.75,
    "surface_max_ties": 12000,
    "debug_layers": False,
    "use_calibration_memory": True,
    "auto_tune_enabled": True,
}

API_CATALOG = [
    ("GET", "/api/v1/heliorise/health", "Service version, engine readiness, sensor count, active job flag"),
    ("GET", "/api/v1/heliorise/runs", "List completed runs with COG, quality report, calibration tables, and debug bundle URLs"),
    ("GET", "/api/v1/heliorise/runs/<run_id>/artifacts/<file>", "Stream any run artifact including PDF/HTML report, diagnostics, CSV evidence, debug ZIP, COGs, and previews"),
    ("POST", "/api/v1/heliorise/jobs", "Start orthomosaic pipeline using saved settings + overrides"),
    ("POST", "/api/v1/heliorise/jobs/cancel", "Request cancellation of the active job"),
    ("GET", "/api/v1/heliorise/jobs/current", "Poll active/last job status, stage, progress, and log"),
    ("GET", "/api/v1/settings", "Read persistent plug-and-play settings + folders + live backend probes"),
    ("POST", "/api/v1/settings", "Validate and persist settings & developer controls to files/settings.json"),
    ("GET", "/api/v1/calibration", "List learned camera profiles + quality gate report for a run"),
    ("POST", "/api/v1/calibration/approve", "Approve a run to update its learned camera profile via EMA"),
    ("POST", "/api/v1/calibration/suggest", "Run closed-loop adaptive tuner on a run (optionally auto-apply)"),
    ("POST", "/api/v1/tools/open-folder", "Open a configured folder in the OS file explorer"),
    ("POST", "/api/v1/tools/browse-folder", "Choose a configured folder with a native OS dialog"),
    ("POST", "/api/v1/tools/browse-file", "Choose a DJI SDK executable with a native OS dialog"),
    ("POST", "/api/v1/sdk/install", "Install or repair the DJI Thermal SDK under files/runtime"),
    ("GET", "/api/v1/apis", "Self-describing catalog of all exposed Helio Map APIs"),
    ("POST", "/api/v1/tools/parity", "Run DJI/FLIR sensor parity harness on files/parity_samples/"),
    ("POST", "/api/v1/tools/benchmark", "Run Rust 512x512 tiled renderer determinism & throughput bench"),
    ("POST", "/api/v1/tools/reflection", "Run geometry-only solar glare probability check"),
    ("POST", "/api/upload/start", "Create an isolated folder upload session"),
    ("POST", "/api/upload/file", "Stream one image file to disk while preserving its folder-relative path"),
    ("POST", "/api/upload/finish", "Finish an upload session and return file counts"),
    ("POST", "/api/cameras/detect", "Identify camera model, resolution and GPS/attitude metadata from uploaded XMP"),
]


def _load_settings() -> dict:
    s = dict(DEFAULT_SETTINGS)
    if SETTINGS_FILE.exists():
        try:
            saved = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
            if isinstance(saved, dict):
                for k, v in saved.items():
                    if k in s:
                        s[k] = v
        except Exception:
            pass
    return s


def _save_settings(incoming: dict) -> dict:
    s = _load_settings()
    for k in DEFAULT_SETTINGS:
        if k in incoming:
            s[k] = incoming[k]

    def finite_number(key: str) -> float:
        value = float(s[key])
        if not math.isfinite(value):
            raise ValueError(f"{key} must be a finite number")
        return value

    # Defaults are starting points, not locked values. Validate domains and
    # preserve accepted operator values rather than silently clipping them.
    s["emissivity"] = finite_number("emissivity")
    if not 0.0 < s["emissivity"] <= 1.0:
        raise ValueError("emissivity must be greater than 0 and at most 1")
    s["reflected_temp_c"] = finite_number("reflected_temp_c")
    s["humidity_pct"] = finite_number("humidity_pct")
    if not 0.0 <= s["humidity_pct"] <= 100.0:
        raise ValueError("humidity_pct must be between 0 and 100")
    s["distance_m"] = finite_number("distance_m")
    if s["distance_m"] <= 0:
        raise ValueError("distance_m must be positive")
    s["correct_offsets"] = bool(s["correct_offsets"])
    s["fx_nominal"] = finite_number("fx_nominal")
    if s["fx_nominal"] <= 0:
        raise ValueError("fx_nominal must be positive")
    s["k1"] = finite_number("k1")
    s["gps_gate_m"] = finite_number("gps_gate_m")
    if s["gps_gate_m"] <= 0:
        raise ValueError("gps_gate_m must be positive")
    s["workers"] = int(s["workers"])
    if s["workers"] < 1:
        raise ValueError("workers must be at least 1")
    s["seam_blend_px"] = int(s["seam_blend_px"])
    if s["seam_blend_px"] < 0:
        raise ValueError("seam_blend_px cannot be negative")
    s["gsd_default"] = finite_number("gsd_default")
    if s["gsd_default"] <= 0:
        raise ValueError("gsd_default must be positive")
    s["dji_irp_exe"] = str(s["dji_irp_exe"]).strip()
    s["dji_sdk_auto_install"] = bool(s.get("dji_sdk_auto_install", True))
    for fk in ("input_dir", "output_dir", "cache_dir", "profiles_dir", "models_dir", "parity_samples_dir"):
        s[fk] = str(s.get(fk, DEFAULT_SETTINGS[fk])).strip() or DEFAULT_SETTINGS[fk]
    s["developer_mode"] = bool(s.get("developer_mode", False))
    for key in ("cross_strip_gate_m", "surface_resolution_m", "surface_support_radius_m",
                "surface_min_ray_angle_deg", "surface_max_ray_gap_m"):
        s[key] = finite_number(key)
        if s[key] <= 0:
            raise ValueError(f"{key} must be positive")
    s["max_features"] = int(s["max_features"])
    s["ties_per_pair"] = int(s["ties_per_pair"])
    s["surface_max_ties"] = int(s["surface_max_ties"])
    if min(s["max_features"], s["ties_per_pair"], s["surface_max_ties"]) <= 0:
        raise ValueError("Feature, tie, and surface caps must be positive integers")
    s["matcher"] = str(s.get("matcher", "sift")).strip().lower()
    if s["matcher"] not in ("sift", "hybrid", "eloftr"):
        raise ValueError("matcher must be sift, hybrid, or eloftr")
    s["geometry_backend"] = str(s.get("geometry_backend", "internal")).strip().lower()
    if s["geometry_backend"] not in ("internal", "colmap"):
        raise ValueError("geometry_backend must be internal or colmap")
    s["camera_model"] = str(s.get("camera_model", "auto")).strip() or "auto"
    s["camera_model"] = re.sub(r"[^A-Za-z0-9 _.-]", "", s["camera_model"]).strip() or "auto"
    s["sensor_vendor"] = str(s.get("sensor_vendor", "auto")).strip().lower()
    if s["sensor_vendor"] not in ("auto", "dji", "flir", "tiff"):
        raise ValueError("sensor_vendor must be auto, dji, flir, or tiff")
    s["tiff_unit"] = str(s.get("tiff_unit", "auto")).strip().lower()
    if s["tiff_unit"] not in ("auto", "celsius", "kelvin", "raw"):
        raise ValueError("tiff_unit must be auto, celsius, kelvin, or raw")
    s["tiff_scale"] = finite_number("tiff_scale")
    s["tiff_offset"] = finite_number("tiff_offset")
    s["altitude_agl_fallback_m"] = finite_number("altitude_agl_fallback_m")
    if s["altitude_agl_fallback_m"] < 0:
        raise ValueError("altitude_agl_fallback_m cannot be negative")
    for key in ("fallback_gimbal_yaw_deg", "fallback_gimbal_pitch_deg", "fallback_gimbal_roll_deg"):
        s[key] = finite_number(key)
    s["fx_source"] = str(s.get("fx_source", "auto")).strip().lower()
    if s["fx_source"] not in ("auto", "spec", "manual"):
        raise ValueError("fx_source must be auto, spec, or manual")
    s["surface_model"] = str(s.get("surface_model", "sparse-3d")).strip().lower()
    if s["surface_model"] not in ("sparse-3d", "flat"):
        raise ValueError("surface_model must be sparse-3d or flat")
    for key in ("debug_layers", "use_calibration_memory", "auto_tune_enabled"):
        s[key] = bool(s.get(key, DEFAULT_SETTINGS[key]))
    s["allowed_origins"] = str(s["allowed_origins"]).strip()
    s["webhook_url"] = str(s["webhook_url"]).strip()
    s["default_run_mode"] = str(s["default_run_mode"]).strip().lower()
    if s["default_run_mode"] not in ("production", "preview", "experimental"):
        s["default_run_mode"] = "production"
    SETTINGS_FILE.parent.mkdir(parents=True, exist_ok=True)
    SETTINGS_FILE.write_text(json.dumps(s, indent=2), encoding="utf-8")
    _refresh_allowed_origins(s)
    return s


def _refresh_allowed_origins(settings: dict) -> None:
    global ALLOWED_ORIGINS
    extras = [
        o.strip().rstrip("/").lower()
        for o in (
            os.environ.get("HELIOMAP_ALLOWED_ORIGINS", "") + "," + str(settings.get("allowed_origins", ""))
        ).split(",")
        if o.strip()
    ]
    ALLOWED_ORIGINS = {"http://127.0.0.1:8765", "http://localhost:8765", *extras}


def _probe_capabilities(settings: dict) -> dict:
    sdk_cfg = str(settings.get("dji_irp_exe") or "").strip() or os.environ.get("DJI_IRP_EXE", "").strip()
    sdk_path = sdk_cfg or shutil.which("dji_irp") or shutil.which("dji_irp.exe") or ""
    sdk_ready = bool(sdk_path and Path(sdk_path).exists())
    gdal_ready = bool(shutil.which("gdal_translate") and shutil.which("gdalinfo"))
    try:
        import importlib.util
        rio_ready = importlib.util.find_spec("rio_cogeo") is not None
    except Exception:
        rio_ready = False
    models_p = ROOT / str(settings.get("models_dir", "files/models"))
    models_found = len(list(models_p.glob("*.onnx"))) if models_p.exists() else 0
    return {
        "engine_ready": HELIOMAP_EXE.exists() and PIPELINE_PY.exists(),
        "dji_sdk_ready": sdk_ready,
        "dji_sdk_path": sdk_path if sdk_ready else "",
        "gdal_ready": gdal_ready,
        "rio_cogeo_ready": rio_ready,
        "onnx_models_found": models_found,
    }

_extra_origins = [
    o.strip().rstrip("/").lower()
    for o in os.environ.get("HELIOMAP_ALLOWED_ORIGINS", "").split(",")
    if o.strip()
]
ALLOWED_HOSTS = {"127.0.0.1:8765", "localhost:8765"}
ALLOWED_ORIGINS = {"http://127.0.0.1:8765", "http://localhost:8765", *_extra_origins}
API_TOKEN = secrets.token_urlsafe(24)

STATE_LOCK = threading.Lock()
ACTIVE_PROC: subprocess.Popen | None = None
CANCEL_REQUESTED = False
JOB_STATE = {
    "running": False,
    "stage": "Idle",
    "progress": 0,
    "log": [],
    "last_exit": None,
}

SENSOR_REGISTRY = [
    ("DJI", "M3T", "640x512", "DJI Thermal SDK v1.7", "Verified (Bench + IR + M17 Real Frames)"),
    ("DJI", "M3TD", "640x512", "DJI Thermal SDK v1.7", "Candidate (Awaiting Parity)"),
    ("DJI", "M30T", "640x512", "DJI Thermal SDK v1.7", "Candidate (Awaiting Parity)"),
    ("DJI", "M4T", "640x512", "DJI Thermal SDK v1.7", "Candidate (Awaiting Parity)"),
    ("DJI", "H20T", "640x512", "DJI Thermal SDK v1.7", "Candidate (Awaiting Parity)"),
    ("DJI", "H20N", "640x512", "DJI Thermal SDK v1.7", "Candidate (Awaiting Parity)"),
    ("DJI", "H30T", "1280x1024", "DJI Thermal SDK v1.7", "Candidate (Awaiting Parity)"),
    ("DJI", "M2EA", "640x512", "DJI Thermal SDK v1.7", "Candidate (Awaiting Parity)"),
    ("DJI", "XTS", "640x512", "DJI Thermal SDK v1.7", "Candidate (Awaiting Parity)"),
    ("FLIR", "Vue Pro R", "640x512", "Planck FFF", "Candidate (Awaiting Parity)"),
    ("FLIR", "Duo Pro R", "640x512", "Planck FFF", "Candidate (Awaiting Parity)"),
    ("FLIR", "Hadron 640R", "640x512", "Radiometric TIFF", "Candidate (Awaiting Parity)"),
    ("FLIR", "TZ20-R", "640x512", "Radiometric TIFF", "Candidate (Awaiting Parity)"),
    ("FLIR", "XT2", "640x512", "Planck FFF", "Candidate (Awaiting Parity)"),
    ("FLIR", "XT", "640x512", "Planck FFF", "Candidate (Awaiting Parity)"),
]


def _append_log(msg: str, stage: str | None = None, progress: int | None = None) -> None:
    with STATE_LOCK:
        for line in msg.splitlines():
            clean = line.strip()
            if clean:
                JOB_STATE["log"].append(clean)
        JOB_STATE["log"] = JOB_STATE["log"][-100:]
        if stage is not None:
            JOB_STATE["stage"] = stage
        if progress is not None:
            JOB_STATE["progress"] = progress


def _count_jpegs(folder: Path) -> int:
    if not folder.exists() or not folder.is_dir():
        return 0
    return sum(
        1 for p in folder.rglob("*")
        if p.is_file() and p.suffix.lower() in (".jpg", ".jpeg", ".tif", ".tiff")
    )


def _discover_datasets() -> list[dict]:
    items = []
    # List each uploaded flight subfolder separately so old and new flights never mix
    if INPUTS_DIR.exists():
        for sub in sorted((p for p in INPUTS_DIR.iterdir() if p.is_dir()), key=lambda p: p.name, reverse=True):
            n = _count_jpegs(sub)
            if n > 0:
                upload_label = sub.name
                metadata_file = sub / ".upload_meta.json"
                if metadata_file.exists():
                    try:
                        upload_label = str(json.loads(metadata_file.read_text(encoding="utf-8")).get("requested_folder_name") or upload_label)
                    except Exception:
                        pass
                items.append({
                    "id": f"upload_{sub.name}",
                    "label": f"Upload: {upload_label} ({n} frames)",
                    "path": str(sub),
                    "count": n,
                    "cache_dir": "",
                })
        direct_n = sum(
            1 for p in INPUTS_DIR.iterdir()
            if p.is_file() and p.suffix.lower() in (".jpg", ".jpeg", ".tif", ".tiff")
        )
        if direct_n > 0:
            items.append({
                "id": "uploads",
                "label": f"Uploaded Frames — files/inputs/ ({direct_n})",
                "path": str(INPUTS_DIR),
                "count": direct_n,
                "cache_dir": "",
            })
    m17_dir = WORKSPACE_PARENT / "Data" / "M17" / "PTCYNp9nn1"
    if m17_dir.exists():
        n = _count_jpegs(m17_dir)
        items.append({
            "id": "m17",
            "label": f"M17 Solar Plant — Data/M17/PTCYNp9nn1 ({n} frames)",
            "path": str(m17_dir),
            "count": n,
            "cache_dir": "",
        })
    ir_dir = WORKSPACE_PARENT / "Data" / "IR"
    if ir_dir.exists():
        n = _count_jpegs(ir_dir)
        items.append({
            "id": "ir",
            "label": f"IR Rooftop — Data/IR ({n} frames)",
            "path": str(ir_dir),
            "count": n,
            "cache_dir": "",
        })
    return items


def _find_compare_image(run_dir: Path) -> Path | None:
    for name in (
        "before_after_compare.png",
        "m17_compare_3way.png",
        "compare_3way.png",
        "before_after_sfm_dsm.png",
        "before_after_ba_zoom.png",
        "before_after_sift_zoom.png",
    ):
        p = run_dir / name
        if p.exists():
            return p
    return None


def _render_preview_if_missing(run_dir: Path, layer: str = "measured") -> Path | None:
    if layer == "blend":
        preview = run_dir / "preview_blend.png"
        candidates = ["orthomosaic_visual_blend_cog.tif", "orthomosaic_visual_blend_f32.tif"]
        label_suffix = "display blend, isolated"
    else:
        preview = run_dir / "preview_measured.png"
        candidates = ["orthomosaic_measured_cog.tif", "orthomosaic_measured_f32.tif"]
        label_suffix = "measured, NEAREST"

    if preview.exists():
        return preview
    tif = next((run_dir / c for c in candidates if (run_dir / c).exists()), None)
    if tif is None:
        return None
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
        import numpy as np
        import rasterio

        with rasterio.open(tif) as src:
            a = src.read(1)
        vis = np.where(a == -9999.0, np.nan, a)
        valid = vis[np.isfinite(vis)]
        if valid.size == 0:
            return None
        p2, p98 = np.percentile(valid, [2, 98])
        fig, ax = plt.subplots(figsize=(8.5, 7), dpi=130)
        fig.patch.set_facecolor("#151821")
        ax.set_facecolor("#151821")
        cmap = plt.get_cmap("inferno").copy()
        cmap.set_bad(color="#151821")
        im = ax.imshow(vis, cmap=cmap, vmin=p2, vmax=p98)
        cb = plt.colorbar(im, ax=ax, shrink=0.78)
        cb.set_label("Temperature (°C, p2–p98 stretch)", color="#edf1f7")
        cb.ax.yaxis.set_tick_params(color="#edf1f7")
        plt.setp(plt.getp(cb.ax.axes, "yticklabels"), color="#edf1f7")
        ax.set_title(f"Helio Map v1.0 — {run_dir.name} ({label_suffix})", color="#edf1f7")
        ax.axis("off")
        plt.tight_layout()
        plt.savefig(preview, bbox_inches="tight", facecolor="#151821")
        plt.close(fig)
        return preview
    except Exception:
        return None


def _parse_multipart_files(content_type: str, body: bytes) -> list[tuple[str, bytes]]:
    """Minimal stdlib RFC 2046 multipart/form-data parser (replaces deprecated `cgi`)."""
    m = re.search(r'boundary=(?:"([^"]+)"|([^;\s]+))', content_type)
    if not m:
        return []
    boundary = (m.group(1) or m.group(2)).encode("latin-1")
    parts = body.split(b"--" + boundary)
    saved = []
    for part in parts[1:]:
        if part.startswith(b"--"):
            break
        part = part.lstrip(b"\r\n")
        if b"\r\n\r\n" not in part:
            continue
        header_raw, content = part.split(b"\r\n\r\n", 1)
        if content.endswith(b"\r\n"):
            content = content[:-2]
        headers = header_raw.decode("utf-8", errors="replace")
        fn_m = re.search(r'filename="([^"]+)"', headers)
        if fn_m:
            safe_name = Path(fn_m.group(1)).name
            if safe_name:
                saved.append((safe_name, content))
    return saved


def _run_subprocess_stream(cmd: list[str], cwd: str) -> int:
    global ACTIVE_PROC
    with STATE_LOCK:
        if CANCEL_REQUESTED:
            return -1
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            cwd=cwd,
            bufsize=1,
        )
        ACTIVE_PROC = proc

    assert proc.stdout is not None
    for line in proc.stdout:
        clean = line.strip()
        if not clean:
            continue
        stage = None
        pct = None
        if "[1/6]" in clean:
            stage, pct = "Ingesting metadata", 10
        elif "[2/6]" in clean:
            stage, pct = "Decoding thermal SDK", 25
        elif "[3/6]" in clean:
            stage, pct = "Matching features", 45
        elif "[4/6]" in clean:
            stage, pct = "Bundle adjusting", 65
        elif "[5/6]" in clean:
            stage, pct = "Rendering mosaics", 80
        elif "[6/6]" in clean:
            stage, pct = "Validating COGs", 92
        _append_log(clean, stage, pct)

    rc = proc.wait()
    with STATE_LOCK:
        if ACTIVE_PROC is proc:
            ACTIVE_PROC = None
    return rc


def _write_failure_diagnostics(run_id: str, return_code: int) -> None:
    """Keep actionable logs/environment evidence when a pipeline run exits early."""
    if not run_id:
        return
    candidates = []
    if OUTPUTS_DIR.exists():
        candidates = [p for p in OUTPUTS_DIR.iterdir() if p.is_dir() and (p.name == run_id or p.name.startswith(run_id + "_") or p.name.startswith(run_id + "-"))]
    run_dir = max(candidates, key=lambda p: p.stat().st_mtime) if candidates else (OUTPUTS_DIR / run_id)
    log_path = run_dir / "pipeline.log"
    try:
        sys.path.insert(0, str(ROOT / "sidecars"))
        import diagnostics_report
        diagnostics_report.write_failure_bundle(run_dir, run_dir.name, return_code, log_path)
    except Exception as exc:
        _append_log(f"Could not package failure diagnostics: {type(exc).__name__}: {exc}", "Warning")


def _run_job(kind: str, gsd: float, dataset_id: str, limit: int) -> None:
    rc = 1
    run_id = ""
    try:
        if kind == "test":
            _append_log("Running synthetic vertical-slice check…", "Synthetic Test", 25)
            rc = _run_subprocess_stream(
                [str(HELIOMAP_EXE), "--workspace-root", str(ROOT), "--mode", "test", "--run-id", "latest"],
                str(ROOT),
            )
            with STATE_LOCK:
                cancelled = CANCEL_REQUESTED
            _append_log(
                "Job cancelled by user." if cancelled else ("Synthetic self-test passed." if rc == 0 else f"Failed (exit {rc})."),
                "Cancelled" if cancelled else ("Done" if rc == 0 else "Failed"),
                0 if cancelled else 100,
            )
            return

        datasets = {d["id"]: d for d in _discover_datasets()}
        ds = datasets.get(dataset_id)
        if ds is None or ds["count"] == 0:
            _append_log(f"No frames found in dataset '{dataset_id}'. Upload frames to files/inputs/ first.", "Failed", 0)
            return

        s = _load_settings()
        lim_tag = f"{limit}" if limit > 0 else "all"
        run_id = f"{ds['id']}_{lim_tag}_{int(round(gsd * 100)):02d}cm"
        cmd = [
            sys.executable, str(PIPELINE_PY),
            "--input-dir", ds["path"],
            "--run-id", run_id,
            "--gsd", str(gsd),
            "--limit", str(max(0, limit)),
            "--fx", str(s["fx_nominal"]),
            f"--k1={s['k1']}",
            "--gps-gate-m", str(s["gps_gate_m"]),
            "--max-features", str(s["max_features"]),
            "--ties-per-pair", str(s["ties_per_pair"]),
            "--emissivity", str(s["emissivity"]),
            "--reflected-temp", str(s["reflected_temp_c"]),
            "--humidity", str(s["humidity_pct"]),
            "--distance", str(s["distance_m"]),
            "--seam-blend-px", str(s["seam_blend_px"]),
            "--workers", str(s["workers"]),
            "--matcher", str(s["matcher"]),
            "--camera-model", str(s.get("camera_model", "auto")),
            "--sensor-vendor", str(s.get("sensor_vendor", "auto")),
            "--tiff-unit", str(s.get("tiff_unit", "auto")),
            "--tiff-scale", str(s.get("tiff_scale", 1.0)),
            "--tiff-offset", str(s.get("tiff_offset", 0.0)),
            "--altitude-agl-fallback-m", str(s.get("altitude_agl_fallback_m", 0.0)),
            "--fallback-gimbal-yaw-deg", str(s.get("fallback_gimbal_yaw_deg", 0.0)),
            "--fallback-gimbal-pitch-deg", str(s.get("fallback_gimbal_pitch_deg", -90.0)),
            "--fallback-gimbal-roll-deg", str(s.get("fallback_gimbal_roll_deg", 0.0)),
            "--fx-source", str(s.get("fx_source", "auto")),
            "--surface-model", str(s.get("surface_model", "sparse-3d")),
            "--surface-resolution-m", str(s.get("surface_resolution_m", 2.0)),
            "--surface-support-radius-m", str(s.get("surface_support_radius_m", 4.0)),
            "--surface-min-ray-angle-deg", str(s.get("surface_min_ray_angle_deg", 2.0)),
            "--surface-max-ray-gap-m", str(s.get("surface_max_ray_gap_m", 0.75)),
            "--surface-max-ties", str(s.get("surface_max_ties", 12000)),
            "--profiles-dir", str(ROOT / s["profiles_dir"]) if not Path(s["profiles_dir"]).is_absolute() else s["profiles_dir"],
        ]  # match pipeline CLI
        if s.get("use_calibration_memory", True):
            cmd.append("--use-calibration-memory")
        if s.get("cache_dir"):
            cmd += ["--cache-dir", str(ROOT / s["cache_dir"]) if not Path(s["cache_dir"]).is_absolute() else s["cache_dir"]]
        if s.get("correct_offsets"):
            cmd.append("--correct-offsets")
        if s.get("debug_layers"):
            cmd.append("--debug-layers")
        if s.get("dji_irp_exe"):
            os.environ["DJI_IRP_EXE"] = str(s["dji_irp_exe"])

        _append_log(f"Starting unified pipeline -> run_id={run_id}", "Ingesting metadata", 5)
        rc = _run_subprocess_stream(cmd, str(ROOT))
        with STATE_LOCK:
            cancelled = CANCEL_REQUESTED
        if cancelled:
            _append_log("Job cancelled by user.", "Cancelled", 0)
        elif rc == 0:
            _append_log(f"Complete -> files/outputs/{run_id}/", "Done", 100)
        else:
            _append_log(f"Pipeline exited with code {rc}.", "Failed", 0)
    except Exception as exc:
        _append_log(f"Error: {exc}", "Failed", 0)
        rc = 1
    finally:
        if kind != "test" and rc != 0 and run_id:
            _write_failure_diagnostics(run_id, rc)
        with STATE_LOCK:
            JOB_STATE["last_exit"] = rc
            JOB_STATE["running"] = False


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt: str, *args) -> None:
        return

    def _check_local_host_and_origin(self) -> bool:
        host = (self.headers.get("Host") or "").strip().lower()
        if host and host not in ALLOWED_HOSTS:
            self.send_error(HTTPStatus.FORBIDDEN, "Invalid Host header")
            return False
        origin = (self.headers.get("Origin") or "").strip().lower()
        if origin and origin not in ALLOWED_ORIGINS:
            self.send_error(HTTPStatus.FORBIDDEN, "Cross-origin requests are not allowed")
            return False
        return True

    def _check_token(self, parsed: urllib.parse.ParseResult) -> bool:
        hdr = (self.headers.get("X-HelioMap-Token") or "").strip()
        qs = urllib.parse.parse_qs(parsed.query)
        qtok = (qs.get("token") or [""])[0].strip()
        provided = hdr or qtok
        if not provided or not secrets.compare_digest(provided, API_TOKEN):
            self.send_error(HTTPStatus.UNAUTHORIZED, "Missing or invalid session token")
            return False
        return True

    def _allowed_origin(self) -> str | None:
        origin = (self.headers.get("Origin") or "").strip().rstrip("/")
        if origin and origin.lower() in ALLOWED_ORIGINS:
            return origin
        return None

    def _send_cors_if_allowed(self) -> None:
        origin = self._allowed_origin()
        if origin:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")

    def _send_json(self, payload: object, code: int = 200) -> None:
        body = json.dumps(payload, indent=2).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self._send_cors_if_allowed()
        self.end_headers()
        self.wfile.write(body)

    def _send_file(self, path: Path) -> None:
        if not path.exists() or not path.is_file():
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        mime, _ = mimetypes.guess_type(str(path))
        size = path.stat().st_size
        self.send_response(200)
        self.send_header("Content-Type", mime or "application/octet-stream")
        self.send_header("Content-Length", str(size))
        self._send_cors_if_allowed()
        self.end_headers()
        with open(path, "rb") as f:
            shutil.copyfileobj(f, self.wfile, length=1024 * 1024)

    def do_OPTIONS(self) -> None:
        origin = self._allowed_origin()
        if not origin:
            self.send_error(HTTPStatus.FORBIDDEN, "Origin not allowlisted")
            return
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", origin)
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, X-HelioMap-Token")
        self.send_header("Vary", "Origin")
        self.end_headers()

    def _connector_runs_payload(self) -> list[dict]:
        runs = []
        if not OUTPUTS_DIR.exists():
            return runs
        for d in sorted(OUTPUTS_DIR.iterdir(), key=lambda p: p.stat().st_mtime, reverse=True):
            if not d.is_dir():
                continue
            man_p = d / "run_manifest.json"
            geo_p = d / "grid_georef.json"
            manifest = json.loads(man_p.read_text(encoding="utf-8")) if man_p.exists() else None
            georef = json.loads(geo_p.read_text(encoding="utf-8")) if geo_p.exists() else None
            base = f"/api/v1/heliorise/runs/{d.name}/artifacts"
            files = {f.name: f"{base}/{f.name}" for f in d.iterdir() if f.is_file()}
            runs.append({
                "run_id": d.name,
                "epsg": georef.get("epsg") if georef else (manifest.get("epsg") if manifest else None),
                "gsd_m": georef.get("gsd_m") if georef else None,
                "nodata": georef.get("nodata", -9999.0) if georef else -9999.0,
                "primary_measurement_url": files.get("orthomosaic_measured_cog.tif"),
                "continuous_display_url": files.get("orthomosaic_continuous_cog.tif"),
                "visual_blend_display_url": files.get("orthomosaic_visual_blend_cog.tif"),
                "estimated_fill_mask_url": files.get("estimated_fill_mask_u8.tif"),
                "dsm_metric_url": files.get("dsm_metric_f32.tif"),
                "manifest": manifest,
                "artifacts": files,
            })
        return runs

    def do_GET(self) -> None:
        if not self._check_local_host_and_origin():
            return
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path

        if path == "/" or path == "/index.html":
            html = (GUI_DIR / "index.html").read_text(encoding="utf-8")
            meta = f'<meta name="heliomap-token" content="{API_TOKEN}">'
            body = html.replace("</head>", f"  {meta}\n</head>", 1).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
            return
        if path in ("/styles.css", "/app.js"):
            return self._send_file(GUI_DIR / path.lstrip("/"))

        # All API actions, previews, and artifact downloads require the session token
        if not self._check_token(parsed):
            return

        if path == "/api/v1/settings":
            s = _load_settings()
            return self._send_json({
                "settings": s,
                "capabilities": _probe_capabilities(s),
                "session_token": API_TOKEN,
            })

        if path == "/api/v1/calibration":
            sys.path.insert(0, str(ROOT / "sidecars"))
            import calibration_memory
            s = _load_settings()
            pdir = Path(s["profiles_dir"]) if Path(s["profiles_dir"]).is_absolute() else (ROOT / s["profiles_dir"])
            profiles = []
            if pdir.exists():
                for fp in sorted(pdir.glob("*.json")):
                    try:
                        profiles.append(json.loads(fp.read_text(encoding="utf-8")))
                    except Exception:
                        pass
            qs = urllib.parse.parse_qs(parsed.query)
            req_run = (qs.get("run_id") or [""])[0].strip()
            run_eval = None
            if req_run:
                mp = (OUTPUTS_DIR / req_run / "run_manifest.json").resolve()
                if OUTPUTS_DIR.resolve() in mp.parents and mp.exists():
                    man = json.loads(mp.read_text(encoding="utf-8"))
                    run_eval = calibration_memory.suggest_next_settings(man, s)
            return self._send_json({"profiles": profiles, "profiles_dir": str(pdir), "run_evaluation": run_eval})

        if path == "/api/v1/apis":
            return self._send_json({
                "base_url": "http://127.0.0.1:8765",
                "auth_header": "X-HelioMap-Token",
                "query_token_param": "token",
                "endpoints": [
                    {"method": m, "path": p, "description": d, "auth_required": True}
                    for m, p, d in API_CATALOG
                ],
            })

        if path == "/api/v1/heliorise/health":
            with STATE_LOCK:
                running = JOB_STATE["running"]
            return self._send_json({
                "service": "helio-map",
                "version": "1.0",
                "connector_version": "1.1",
                "spec_revision": "v17.3",
                "engine_ready": HELIOMAP_EXE.exists() and PIPELINE_PY.exists(),
                "supported_sensors": len(SENSOR_REGISTRY),
                "job_running": running,
                "stats_policy": "Use primary_measurement_url (true NoData) or mask estimated_fill_mask_u8 == 0. Never run radiometric stats on visual_blend_display_url.",
            })

        if path == "/api/v1/heliorise/runs":
            return self._send_json({"runs": self._connector_runs_payload()})

        if path.startswith("/api/v1/heliorise/runs/") and "/artifacts/" in path:
            rest = path[len("/api/v1/heliorise/runs/"):]
            run_id, _, filename = rest.partition("/artifacts/")
            target = (OUTPUTS_DIR / run_id / Path(filename).name).resolve()
            if OUTPUTS_DIR.resolve() not in target.parents:
                return self.send_error(HTTPStatus.FORBIDDEN)
            return self._send_file(target)

        if path == "/api/v1/heliorise/jobs/current":
            with STATE_LOCK:
                return self._send_json(dict(JOB_STATE))

        if path == "/api/state":
            runs = []
            if OUTPUTS_DIR.exists():
                for d in sorted(OUTPUTS_DIR.iterdir(), key=lambda p: p.stat().st_mtime, reverse=True):
                    if not d.is_dir():
                        continue
                    man_p = d / "run_manifest.json"
                    manifest = json.loads(man_p.read_text(encoding="utf-8")) if man_p.exists() else None
                    has_blend = (d / "preview_blend.png").exists() or (d / "orthomosaic_visual_blend_cog.tif").exists() or (d / "orthomosaic_visual_blend_f32.tif").exists()
                    runs.append({
                        "id": d.name,
                        "manifest": manifest,
                        "has_preview": (d / "preview_measured.png").exists() or (d / "orthomosaic_measured_cog.tif").exists() or (d / "orthomosaic_measured_f32.tif").exists(),
                        "has_blend": has_blend,
                        "has_zoom": _find_compare_image(d) is not None,
                        "files": sorted(f.name for f in d.iterdir() if f.is_file()),
                    })
            inputs = sorted(f.name for f in INPUTS_DIR.glob("*") if f.is_file()) if INPUTS_DIR.exists() else []
            quar = json.loads(QUAR_FILE.read_text(encoding="utf-8")) if QUAR_FILE.exists() else {"entries": []}
            datasets = _discover_datasets()
            with STATE_LOCK:
                job = dict(JOB_STATE)
            return self._send_json({
                "runs": runs,
                "datasets": datasets,
                "inputs_count": len(inputs),
                "inputs_sample": inputs[:12],
                "quarantine": quar,
                "sensors": [
                    {"vendor": v, "model": m, "resolution": r, "decoder": d, "support": s}
                    for v, m, r, d, s in SENSOR_REGISTRY
                ],
                "job": job,
                "has_runnable_data": any(d["count"] > 0 for d in datasets),
            })

        if path.startswith("/api/preview/"):
            parts = path.strip("/").split("/")
            if len(parts) >= 3:
                run_id = parts[2]
                kind = parts[3] if len(parts) >= 4 else "measured"
                run_dir = (OUTPUTS_DIR / run_id).resolve()
                if OUTPUTS_DIR.resolve() not in run_dir.parents:
                    return self.send_error(HTTPStatus.FORBIDDEN)
                if kind == "zoom":
                    cmp_p = _find_compare_image(run_dir)
                    return self._send_file(cmp_p) if cmp_p else self.send_error(HTTPStatus.NOT_FOUND)
                if kind == "blend":
                    img = _render_preview_if_missing(run_dir, layer="blend")
                    return self._send_file(img) if img else self.send_error(HTTPStatus.NOT_FOUND)
                img = _render_preview_if_missing(run_dir, layer="measured")
                return self._send_file(img) if img else self.send_error(HTTPStatus.NOT_FOUND)

        self.send_error(HTTPStatus.NOT_FOUND)

    def do_POST(self) -> None:
        if not self._check_local_host_and_origin():
            return
        global CANCEL_REQUESTED
        parsed = urllib.parse.urlparse(self.path)
        if not self._check_token(parsed):
            return
        if parsed.path == "/api/v1/settings":
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length) or b"{}")
            try:
                saved = _save_settings(body)
            except Exception as exc:
                return self._send_json({"error": str(exc)}, 400)
            return self._send_json({"settings": saved, "capabilities": _probe_capabilities(saved)})

        if parsed.path == "/api/v1/calibration/approve":
            sys.path.insert(0, str(ROOT / "sidecars"))
            import calibration_memory
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length) or b"{}")
            run_id = str(body.get("run_id", "")).strip()
            s = _load_settings()
            mp = (OUTPUTS_DIR / run_id / "run_manifest.json").resolve()
            if OUTPUTS_DIR.resolve() not in mp.parents or not mp.exists():
                return self._send_json({"ok": False, "error": f"Manifest not found for run '{run_id}'"}, 404)
            man = json.loads(mp.read_text(encoding="utf-8"))
            requested_camera = str(body.get("camera_model") or s.get("camera_model") or "auto").strip()
            cam = requested_camera
            if not cam or cam.lower() == "auto" or cam.upper() in ("UNKNOWN", "FLIR UNKNOWN"):
                cam = str(man.get("camera_model_selected") or "").strip()
            if not cam or cam.lower() == "auto" or cam.upper() in ("UNKNOWN", "FLIR UNKNOWN"):
                return self._send_json({
                    "ok": False,
                    "error": "This run has no identified camera model. Select the actual camera model in Settings before approving a learned profile; Helio Map will not assume M3T.",
                }, 400)
            pdir = Path(s["profiles_dir"]) if Path(s["profiles_dir"]).is_absolute() else (ROOT / s["profiles_dir"])
            ok, msg, prof = calibration_memory.update_profile_from_manifest(
                cam, man, approved=True, k1=man.get("k1", s.get("k1")), profiles_dir=pdir
            )
            return self._send_json({"ok": ok, "message": msg, "profile": prof}, 200 if ok else 400)

        if parsed.path == "/api/v1/calibration/suggest":
            sys.path.insert(0, str(ROOT / "sidecars"))
            import calibration_memory
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length) or b"{}")
            run_id = str(body.get("run_id", "")).strip()
            apply_now = bool(body.get("apply", False))
            s = _load_settings()
            mp = (OUTPUTS_DIR / run_id / "run_manifest.json").resolve()
            if OUTPUTS_DIR.resolve() not in mp.parents or not mp.exists():
                return self._send_json({"ok": False, "error": f"Manifest not found for run '{run_id}'"}, 404)
            man = json.loads(mp.read_text(encoding="utf-8"))
            res = calibration_memory.suggest_next_settings(man, s)
            if apply_now and res["suggested_settings"]:
                res["applied_settings"] = _save_settings(res["suggested_settings"])
            return self._send_json({"ok": True, **res})

        if parsed.path in ("/api/v1/tools/browse-folder", "/api/v1/tools/browse-file"):
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length) or b"{}")
            key = str(body.get("key", "")).strip()
            settings = _load_settings()
            if parsed.path.endswith("browse-folder"):
                allowed = ("input_dir", "output_dir", "cache_dir", "profiles_dir", "models_dir", "parity_samples_dir")
                if key not in allowed:
                    return self._send_json({"ok": False, "error": f"Unknown folder key: {key}"}, 400)
            elif key != "dji_irp_exe":
                return self._send_json({"ok": False, "error": f"Unknown file key: {key}"}, 400)
            try:
                import tkinter as tk
                from tkinter import filedialog
                root = tk.Tk()
                root.withdraw()
                root.attributes("-topmost", True)
                try:
                    if parsed.path.endswith("browse-folder"):
                        current = Path(settings[key])
                        initial = current if current.is_absolute() else ROOT / current
                        selected = filedialog.askdirectory(
                            title=f"Select {key.replace('_', ' ')}",
                            initialdir=str(initial if initial.exists() else ROOT),
                            mustexist=False,
                        )
                    else:
                        selected = filedialog.askopenfilename(
                            title="Select DJI Thermal SDK executable",
                            initialdir=str(Path(settings.get("dji_irp_exe") or ROOT).parent),
                            filetypes=[("DJI Thermal SDK", "dji_irp.exe"), ("Executable", "*.exe")],
                        )
                finally:
                    root.destroy()
                if not selected:
                    return self._send_json({"ok": True, "cancelled": True})
                target = str(Path(selected).expanduser().resolve())
                if key == "dji_irp_exe":
                    settings["dji_irp_exe"] = target
                    SETTINGS_FILE.write_text(json.dumps(settings, indent=2), encoding="utf-8")
                    os.environ["DJI_IRP_EXE"] = target
                else:
                    settings[key] = target
                    SETTINGS_FILE.write_text(json.dumps(settings, indent=2), encoding="utf-8")
                return self._send_json({"ok": True, "path": target})
            except Exception as exc:
                return self._send_json({"ok": False, "error": f"Native browse dialog failed: {type(exc).__name__}: {exc}"}, 500)

        if parsed.path == "/api/v1/sdk/install":
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length) or b"{}")
            settings = _load_settings()
            try:
                sys.path.insert(0, str(ROOT / "scripts"))
                from dji_sdk_manager import ensure_dji_sdk
                sdk_exe, message = ensure_dji_sdk(
                    ROOT,
                    override=str(settings.get("dji_irp_exe") or ""),
                    force=bool(body.get("force", False)),
                )
                if sdk_exe is None:
                    return self._send_json({"ok": False, "message": message}, 501)
                settings["dji_irp_exe"] = str(sdk_exe)
                settings["dji_sdk_auto_install"] = True
                SETTINGS_FILE.write_text(json.dumps(settings, indent=2), encoding="utf-8")
                os.environ["DJI_IRP_EXE"] = str(sdk_exe)
                return self._send_json({"ok": True, "path": str(sdk_exe), "message": message})
            except Exception as exc:
                return self._send_json({"ok": False, "error": f"{type(exc).__name__}: {exc}"}, 500)

        if parsed.path == "/api/v1/tools/open-folder":
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length) or b"{}")
            key = str(body.get("key", "")).strip()
            s = _load_settings()
            if key not in ("input_dir", "output_dir", "cache_dir", "profiles_dir", "models_dir", "parity_samples_dir"):
                return self._send_json({"ok": False, "error": f"Unknown folder key: {key}"}, 400)
            raw_p = Path(s[key])
            target = (raw_p if raw_p.is_absolute() else (ROOT / raw_p)).resolve()
            target.mkdir(parents=True, exist_ok=True)
            try:
                if sys.platform == "win32":
                    os.startfile(str(target))  # type: ignore[attr-defined]
                elif sys.platform == "darwin":
                    subprocess.Popen(["open", str(target)])
                else:
                    subprocess.Popen(["xdg-open", str(target)])
                return self._send_json({"ok": True, "opened": str(target)})
            except Exception as exc:
                return self._send_json({"ok": False, "error": str(exc)}, 500)

        if parsed.path == "/api/v1/tools/parity":
            s = _load_settings()
            env = os.environ.copy()
            if s.get("dji_irp_exe"):
                env["DJI_IRP_EXE"] = str(s["dji_irp_exe"])
            res = subprocess.run([sys.executable, str(PARITY_PY)], capture_output=True, text=True, cwd=str(ROOT), env=env)
            try:
                return self._send_json({"ok": res.returncode == 0, "report": json.loads(res.stdout)})
            except Exception:
                return self._send_json({"ok": False, "stdout": res.stdout, "stderr": res.stderr}, 500)

        if parsed.path == "/api/v1/tools/benchmark":
            if not HELIOMAP_EXE.exists():
                return self._send_json({"ok": False, "error": "heliomap.exe not built"}, 404)
            res = subprocess.run(
                [str(HELIOMAP_EXE), "--workspace-root", str(ROOT), "--mode", "test", "--run-id", "latest"],
                capture_output=True, text=True, cwd=str(ROOT),
            )
            return self._send_json({"ok": res.returncode == 0, "output": (res.stdout + res.stderr).strip()})

        if parsed.path == "/api/v1/tools/reflection":
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length) or b"{}")
            cmd = [
                sys.executable, str(REFLECTION_PY),
                "--lat", str(float(body.get("lat", 21.22))),
                "--lon", str(float(body.get("lon", -102.06))),
                "--day-of-year", str(int(body.get("day_of_year", 172))),
                "--utc-hour", str(float(body.get("utc_hour", 18.0))),
                "--panel-tilt-deg", str(float(body.get("panel_tilt_deg", 15.0))),
                "--panel-azimuth-deg", str(float(body.get("panel_azimuth_deg", 180.0))),
            ]
            res = subprocess.run(cmd, capture_output=True, text=True, cwd=str(ROOT))
            try:
                return self._send_json({"ok": res.returncode == 0, "report": json.loads(res.stdout)})
            except Exception:
                return self._send_json({"ok": False, "stdout": res.stdout, "stderr": res.stderr}, 500)

        if parsed.path in ("/api/cancel", "/api/v1/heliorise/jobs/cancel"):
            with STATE_LOCK:
                CANCEL_REQUESTED = True
                proc = ACTIVE_PROC
                JOB_STATE["stage"] = "Cancelling"
            if proc is not None:
                try:
                    proc.terminate()
                except Exception:
                    pass
            return self._send_json({"cancelling": True})

        if parsed.path in ("/api/run", "/api/v1/heliorise/jobs"):
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length) or b"{}")
            kind = body.get("kind", "test")
            try:
                gsd = float(body.get("gsd", 0.10))
            except (TypeError, ValueError):
                return self._send_json({"error": "Output GSD must be a positive numeric value."}, 400)
            if not math.isfinite(gsd) or gsd <= 0:
                return self._send_json({"error": "Output GSD must be a finite positive numeric value."}, 400)
            dataset_id = str(body.get("dataset", "m17"))
            limit = int(body.get("limit", 300))
            with STATE_LOCK:
                if JOB_STATE["running"]:
                    return self._send_json({"error": "A job is already running"}, 409)
                CANCEL_REQUESTED = False
                JOB_STATE.update({"running": True, "stage": "Starting", "progress": 5, "log": [], "last_exit": None})
            threading.Thread(target=_run_job, args=(kind, gsd, dataset_id, limit), daemon=True).start()
            return self._send_json({"started": True, "kind": kind, "gsd": gsd, "dataset": dataset_id, "limit": limit})

        if parsed.path == "/api/upload/start":
            length = int(self.headers.get("Content-Length", "0"))
            if length <= 0 or length > 64 * 1024:
                return self._send_json({"error": "Invalid upload-session request"}, 400)
            try:
                body = json.loads(self.rfile.read(length) or b"{}")
            except json.JSONDecodeError:
                return self._send_json({"error": "Invalid JSON in upload-session request"}, 400)
            requested_name = str(body.get("folder_name") or "flight").strip()[:120] or "flight"
            upload_id = f"flight_{datetime.datetime.now().strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:12]}"
            flight_dir = (INPUTS_DIR / upload_id).resolve()
            if INPUTS_DIR.resolve() not in flight_dir.parents:
                return self._send_json({"error": "Invalid upload folder"}, 400)
            flight_dir.mkdir(parents=True, exist_ok=False)
            (flight_dir / ".upload_session.json").write_text(json.dumps({
                "upload_id": upload_id, "requested_folder_name": requested_name,
                "created_utc": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                "expected_files": int(body.get("file_count") or 0),
            }, indent=2), encoding="utf-8")
            return self._send_json({"upload_id": upload_id, "folder": str(flight_dir), "folder_name": flight_dir.name})

        if parsed.path == "/api/upload/file":
            qs = urllib.parse.parse_qs(parsed.query)
            upload_id = (qs.get("upload_id") or [""])[0]
            relative_name = (qs.get("path") or [""])[0]
            if not re.fullmatch(r"flight_\d{8}_\d{6}_[a-f0-9]{12}", upload_id):
                return self._send_json({"error": "Invalid upload session ID"}, 400)
            rel = PurePosixPath(relative_name.replace("\\", "/"))
            if rel.is_absolute() or not rel.parts or any(part in ("", ".", "..") for part in rel.parts):
                return self._send_json({"error": "Invalid relative file path"}, 400)
            if any(":" in part or part.startswith(".") for part in rel.parts):
                return self._send_json({"error": "Invalid path component"}, 400)
            if rel.suffix.lower() not in (".jpg", ".jpeg", ".tif", ".tiff"):
                return self._send_json({"error": f"Unsupported thermal image extension: {rel.suffix}"}, 415)
            length = int(self.headers.get("Content-Length", "0"))
            if length <= 0:
                return self._send_json({"error": "Empty upload file"}, 400)
            available_bytes = shutil.disk_usage(INPUTS_DIR).free
            if length > available_bytes:
                return self._send_json({"error": f"Not enough free disk space for this file ({length:,} bytes requested; {available_bytes:,} bytes available)"}, 413)
            flight_dir = (INPUTS_DIR / upload_id).resolve()
            if (INPUTS_DIR.resolve() not in flight_dir.parents or not flight_dir.is_dir()
                    or not (flight_dir / ".upload_session.json").is_file()):
                return self._send_json({"error": "Upload session is missing, expired, or already finished"}, 404)
            target = (flight_dir.joinpath(*rel.parts)).resolve()
            if flight_dir not in target.parents:
                return self._send_json({"error": "Upload path escapes the selected flight folder"}, 400)
            target.parent.mkdir(parents=True, exist_ok=True)
            temporary = target.with_name(target.name + ".uploading")
            remaining = length
            try:
                with temporary.open("wb") as stream:
                    while remaining:
                        chunk = self.rfile.read(min(1024 * 1024, remaining))
                        if not chunk:
                            raise ConnectionError("Upload connection ended before file was complete")
                        stream.write(chunk)
                        remaining -= len(chunk)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(temporary, target)
            except Exception as exc:
                try:
                    temporary.unlink(missing_ok=True)
                except OSError:
                    pass
                return self._send_json({"error": f"Could not save {rel.as_posix()}: {type(exc).__name__}: {exc}"}, 500)
            return self._send_json({"saved": rel.as_posix(), "bytes": length, "upload_id": upload_id})

        if parsed.path == "/api/upload/finish":
            length = int(self.headers.get("Content-Length", "0"))
            if length <= 0 or length > 64 * 1024:
                return self._send_json({"error": "Invalid upload completion request"}, 400)
            body = json.loads(self.rfile.read(length) or b"{}")
            upload_id = str(body.get("upload_id") or "")
            if not re.fullmatch(r"flight_\d{8}_\d{6}_[a-f0-9]{12}", upload_id):
                return self._send_json({"error": "Invalid upload session ID"}, 400)
            flight_dir = (INPUTS_DIR / upload_id).resolve()
            session_meta = flight_dir / ".upload_session.json"
            if INPUTS_DIR.resolve() not in flight_dir.parents or not flight_dir.is_dir() or not session_meta.is_file():
                return self._send_json({"error": "Upload session not found or already finished"}, 404)
            valid_files = [p for p in flight_dir.rglob("*") if p.is_file() and p.suffix.lower() in (".jpg", ".jpeg", ".tif", ".tiff")]
            total_bytes = sum(p.stat().st_size for p in valid_files)
            os.replace(session_meta, flight_dir / ".upload_meta.json")
            return self._send_json({"upload_id": upload_id, "folder_name": upload_id,
                                    "count": len(valid_files), "bytes": total_bytes})

        if parsed.path == "/api/cameras/detect":
            length = int(self.headers.get("Content-Length", "0"))
            if length <= 0 or length > 64 * 1024:
                return self._send_json({"error": "Invalid camera detection request"}, 400)
            body = json.loads(self.rfile.read(length) or b"{}")
            dataset_id = str(body.get("dataset_id") or "")
            dataset = next((item for item in _discover_datasets() if item["id"] == dataset_id), None)
            if dataset is None:
                return self._send_json({"error": f"Dataset not found: {dataset_id}"}, 404)
            try:
                sys.path.insert(0, str(ROOT / "sidecars"))
                from radiometric_decoder import inspect_file_metadata
                settings = _load_settings()
                folder = Path(dataset["path"])
                all_paths = sorted(
                    p for p in folder.rglob("*")
                    if p.is_file() and p.suffix.lower() in (".jpg", ".jpeg", ".tif", ".tiff")
                )
                # Spread samples across the flight rather than inspecting only the first run of frames.
                sample_count = min(32, len(all_paths))
                indices = sorted({round(i * (len(all_paths) - 1) / max(1, sample_count - 1)) for i in range(sample_count)})
                image_paths = [all_paths[i] for i in indices]
                inspected, errors = [], []
                for image_path in image_paths:
                    try:
                        inspected.append(inspect_file_metadata(
                            image_path,
                            sensor_vendor=settings.get("sensor_vendor", "auto"),
                            altitude_agl_fallback_m=float(settings.get("altitude_agl_fallback_m", 0.0)),
                            fallback_yaw_deg=float(settings.get("fallback_gimbal_yaw_deg", 0.0)),
                            fallback_pitch_deg=float(settings.get("fallback_gimbal_pitch_deg", -90.0)),
                            fallback_roll_deg=float(settings.get("fallback_gimbal_roll_deg", 0.0)),
                            require_agl=False,
                        ))
                    except Exception as exc:
                        errors.append({"file": image_path.name, "reason": f"{type(exc).__name__}: {exc}"})
                model_counts, dimensions, vendor_counts = {}, {}, {}
                gps_count = attitude_count = agl_count = 0
                representative = []
                for item in inspected:
                    raw_model = str(item.get("ModelRaw") or item.get("Model") or "UNKNOWN")
                    model = raw_model.strip() or "UNKNOWN"
                    vendor = str(item.get("SensorVendor") or "UNKNOWN").upper()
                    model_counts[model] = model_counts.get(model, 0) + 1
                    vendor_counts[vendor] = vendor_counts.get(vendor, 0) + 1
                    if item.get("ImageWidth") and item.get("ImageHeight"):
                        size = f"{item['ImageWidth']}x{item['ImageHeight']}"
                        dimensions[size] = dimensions.get(size, 0) + 1
                    pose_meta = item.get("PoseMetadata") or {}
                    gps_count += int(bool(pose_meta.get("gps_tags")))
                    attitude_count += int(bool(pose_meta.get("yaw_tag") and pose_meta.get("pitch_tag")))
                    agl_count += int(bool(pose_meta.get("relative_altitude_tag")))
                    if len(representative) < 5:
                        representative.append({
                            "file": item.get("FileName"), "model": raw_model, "vendor": vendor,
                            "width": item.get("ImageWidth"), "height": item.get("ImageHeight"),
                            "latitude": item.get("GPSLatitude"), "longitude": item.get("GPSLongitude"),
                            "relative_altitude_m": item.get("RelativeAltitude"),
                            "gimbal_yaw_deg": item.get("GimbalYawDegree"),
                            "gimbal_pitch_deg": item.get("GimbalPitchDegree"),
                            "gimbal_roll_deg": item.get("GimbalRollDegree"),
                        })
                known_models = {key: value for key, value in model_counts.items() if key.upper() not in ("UNKNOWN", "FLIR UNKNOWN")}
                return self._send_json({
                    "dataset_id": dataset_id, "folder": dataset["path"],
                    "sampled_files": len(image_paths), "inspected_files": len(inspected),
                    "model_counts": model_counts, "sensor_vendor_counts": vendor_counts,
                    "dimensions": dimensions, "unknown_model_count": sum(value for key, value in model_counts.items() if key.upper() in ("UNKNOWN", "FLIR UNKNOWN")) + max(0, len(image_paths) - len(inspected)),
                    "mixed_camera_models": len(known_models) > 1 or len(vendor_counts) > 1 or len(dimensions) > 1,
                    "gps_tagged_files": gps_count, "attitude_tagged_files": attitude_count,
                    "agl_tagged_files": agl_count, "metadata_errors": errors[:8],
                    "representative_frames": representative,
                    "recommendation": next(iter(known_models)) if len(known_models) == 1 else (
                        "Mixed sensor/model/resolution metadata: split this flight before processing."
                        if len(known_models) > 1 or len(vendor_counts) > 1 or len(dimensions) > 1
                        else ("Unknown camera model; set model and optics manually." if inspected else "No supported thermal camera metadata was identified.")
                    ),
                })
            except Exception as exc:
                return self._send_json({"error": f"Camera metadata inspection failed: {type(exc).__name__}: {exc}"}, 500)

        self.send_error(HTTPStatus.NOT_FOUND)


def main() -> None:
    for sub in ("inputs", "outputs", "cache", "quarantine", "logs", "runtime", "models", "parity_samples"):
        (FILES_DIR / sub).mkdir(parents=True, exist_ok=True)
    _refresh_allowed_origins(_load_settings())
    port = 8765
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    print(f"Helio Map GUI running at http://127.0.0.1:{port}/", flush=True)
    if _extra_origins:
        print(f"Allowlisted origins: {', '.join(_extra_origins)} | X-HelioMap-Token: {API_TOKEN}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
