"""Helio Map v1.0 production thermal orthomosaic pipeline.

Single clear production path (Python + OpenCV + SciPy + GDAL):
1. Parallel XMP metadata scan, auto UTM EPSG, oblique/corrupt quarantine.
2. Content + settings hashed decode cache (SHA-256 of image bytes + radiometry params)
   with explicit emissivity, reflected temperature, humidity, and distance passed to
   the DJI Thermal SDK (`DJI_IRP_EXE` env var or `dji_irp` on `PATH`).
3. Parallel Wallis-filtered SIFT + `cKDTree` telemetry-gated matching (no CLAHE).
4. Two-stage sparse 3-DOF Pose Graph + 1 shared global scale BA + outlier pruning.
5. Inter-frame tie-point temperature difference reporting (median / p90 / abs max °C).
6. Default lightweight dual outputs:
   - `orthomosaic_measured_cog.tif` (`NEAREST`, true NoData `-9999.0`)
   - `orthomosaic_visual_blend_cog.tif` (display-only narrow seam-collar blend)
   Optional `--debug-layers` emits continuous fill, fill mask, coverage, source_index,
   telemetry baseline, DSM, and 3-way comparison image.
7. Independent reprojection sample-transfer check (not index-reuse) + hard failure if
   COG packaging or `rio-cogeo validate` fails.
8. Explicit per-stage timing breakdown (`timings_s`) in `run_manifest.json`.
"""

import argparse
import atexit
import datetime
import gc
import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from collections import deque
from functools import lru_cache
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import cv2
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import rasterio
from pyproj import Transformer
from rasterio.transform import from_origin
from scipy.ndimage import distance_transform_edt
from scipy.optimize import least_squares
from scipy.sparse import lil_matrix
from scipy.spatial import cKDTree

try:
    from .camera_profiles import normalize_model, PROFILES as CAMERA_PROFILES, nominal_fx_px
except ImportError:  # direct Windows script execution
    from camera_profiles import normalize_model, PROFILES as CAMERA_PROFILES, nominal_fx_px

try:
    from .diagnostics_report import generate_quality_report, refresh_debug_bundle
except ImportError:  # direct Windows script execution
    from diagnostics_report import generate_quality_report, refresh_debug_bundle


class _TeeStream:
    """Duplicate pipeline output to the console and its per-run persistent log."""
    def __init__(self, *streams):
        self.streams = streams
    def write(self, value):
        for stream in self.streams:
            stream.write(value)
        return len(value)
    def flush(self):
        for stream in self.streams:
            stream.flush()
    def isatty(self):
        return any(getattr(stream, "isatty", lambda: False)() for stream in self.streams)

try:
    from .geometry3d import (build_sparse_height_grid, intersect_rays_with_surface,
                             sample_surface_height, triangulate_tie_points)
    from .camera_distortion import (BrownConradyCoeffs, distort_norm_np, parse_dji_dewarp_data,
                                    undistort_norm_np)
    from .thermal_qc import (ContaminationFlag, QcStatus, SelectionReason,
                             estimate_solar_position_meeus, export_defects_geojson,
                             panel_normal_enu, score_view_reflection,
                             specular_reflection_enu, sun_vector_enu)
    from .geo_qa import (build_continuous_aoi_mosaic, evaluate_checkpoints_rmse,
                         evaluate_pair_spatial_distribution, load_external_dem,
                         load_gcps_csv, sample_dem_height, suggest_bridge_pairs)
    from .compute_backend import (build_tile_grid, configure_cpu_threads,
                                  project_and_distort_gpu_optional, select_compute_backend)
    from .ba_6dof import solve_6dof_bundle_adjustment, _project_6dof_np
    from .camera_self_calibration import estimate_shared_camera_calibration
    from .overlap_graph import build_footprint_candidates, spatially_distributed_indices
except ImportError:  # direct Windows script execution
    from geometry3d import (build_sparse_height_grid, intersect_rays_with_surface,
                            sample_surface_height, triangulate_tie_points)
    from camera_distortion import (BrownConradyCoeffs, distort_norm_np, parse_dji_dewarp_data,
                                   undistort_norm_np)
    from thermal_qc import (ContaminationFlag, QcStatus, SelectionReason,
                            estimate_solar_position_meeus, export_defects_geojson,
                            panel_normal_enu, score_view_reflection,
                            specular_reflection_enu, sun_vector_enu)
    from geo_qa import (build_continuous_aoi_mosaic, evaluate_checkpoints_rmse,
                        evaluate_pair_spatial_distribution, load_external_dem,
                        load_gcps_csv, sample_dem_height, suggest_bridge_pairs)
    from compute_backend import (build_tile_grid, configure_cpu_threads,
                                 project_and_distort_gpu_optional, select_compute_backend)
    from ba_6dof import solve_6dof_bundle_adjustment, _project_6dof_np
    from camera_self_calibration import estimate_shared_camera_calibration
    from overlap_graph import build_footprint_candidates, spatially_distributed_indices

SCRIPT_DIR = Path(__file__).resolve().parent
ROOT_DIR = SCRIPT_DIR.parent
COG_VALIDATOR = SCRIPT_DIR / "cog_validator" / "package_and_validate_cog.py"
NODATA = -9999.0


def resolve_dji_irp() -> Path | None:
    env_p = os.environ.get("DJI_IRP_EXE", "").strip()
    if env_p and Path(env_p).exists():
        return Path(env_p)
    found = shutil.which("dji_irp") or shutil.which("dji_irp.exe")
    if found:
        return Path(found)
    return None


def file_sha256_short(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 16), b""):
            h.update(chunk)
    return h.hexdigest()[:16]




def decoded_frame_path(row: dict, raw_paths: dict[str, Path]) -> Path:
    """Resolve a decoded frame by its unique full source path, never basename."""
    source_file = row.get("SourceFile")
    if not source_file:
        raise KeyError("Frame metadata is missing SourceFile; cannot resolve decoded cache entry.")
    try:
        return raw_paths[source_file]
    except KeyError as exc:
        raise KeyError(
            f"Decoded cache has no entry for source frame {source_file!r}; "
            "cache keys must be full source paths."
        ) from exc


def settings_hash(emissivity: float, reflected_temp: float, humidity: float, distance: float) -> str:
    payload = f"e={emissivity:.4f}|r={reflected_temp:.2f}|h={humidity:.2f}|d={distance:.2f}|fmt=float32"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:8]


def apply_wallis_filter(
    img_f32: np.ndarray,
    win: int = 31,
    target_mean: float = 127.0,
    target_std: float = 50.0,
    c: float = 0.85,
    b: float = 0.75,
) -> np.ndarray:
    """Wallis adaptive local mean/variance normalization (strictly for feature matching)."""
    src = img_f32.astype(np.float32, copy=False)
    finite = np.isfinite(src)
    if not finite.all():
        med = float(np.median(src[finite])) if finite.any() else 0.0
        src = np.where(finite, src, med)
    ksize = (win, win)
    mu = cv2.blur(src, ksize, borderType=cv2.BORDER_REFLECT_101)
    sq_mu = cv2.blur(src * src, ksize, borderType=cv2.BORDER_REFLECT_101)
    sigma = np.sqrt(np.maximum(sq_mu - mu * mu, 1e-4))
    gain = (c * target_std) / (c * sigma + (1.0 - c) * target_std)
    out = (src - mu) * gain + b * target_mean + (1.0 - b) * mu
    return np.clip(out, 0.0, 255.0).astype(np.uint8)


def get_xmp_value(xmp: str, tag: str) -> str:
    m = re.search(rf'{tag}="([^"]+)"', xmp)
    return m.group(1) if m else ""


def _read_one_xmp(fp: Path) -> tuple[dict | None, dict | None]:
    try:
        with fp.open("rb") as stream:
            head = stream.read(262144)
    except OSError as exc:
        return None, {"file_name": fp.name, "reason": f"read_error: {exc}"}
    m = re.search(rb"<x:xmpmeta.*?</x:xmpmeta>", head, re.DOTALL)
    if not m:
        return None, {"file_name": fp.name, "reason": "missing_dji_xmp_metadata"}
    xmp = m.group(0).decode("utf-8", errors="replace")
    try:
        lat = float(get_xmp_value(xmp, "drone-dji:GpsLatitude"))
        lon = float(get_xmp_value(xmp, "drone-dji:GpsLongitude"))
        rel_alt = float(get_xmp_value(xmp, "drone-dji:RelativeAltitude"))
        gimbal_yaw = get_xmp_value(xmp, "drone-dji:GimbalYawDegree")
        flight_yaw = get_xmp_value(xmp, "drone-dji:FlightYawDegree")
        yaw = float(gimbal_yaw if gimbal_yaw else flight_yaw)
        pitch = float(get_xmp_value(xmp, "drone-dji:GimbalPitchDegree") or -90.0)
        roll = float(get_xmp_value(xmp, "drone-dji:GimbalRollDegree") or 0.0)
    except ValueError:
        return None, {"file_name": fp.name, "reason": "non_numeric_gps_or_attitude"}
    if not all(math.isfinite(v) for v in (lat, lon, rel_alt, yaw, pitch, roll)):
        return None, {"file_name": fp.name, "reason": "non_finite_gps_or_attitude"}
    if not (-80.0 <= lat <= 84.0 and -180.0 <= lon <= 180.0):
        return None, {"file_name": fp.name, "reason": f"out_of_utm_domain: {lat},{lon}"}
    if rel_alt <= 1.0:
        return None, {"file_name": fp.name, "reason": f"low_altitude={rel_alt:.2f}m"}
    if pitch > -85.0:
        return None, {"file_name": fp.name, "reason": f"oblique_pitch={pitch:.2f}deg, rel_alt={rel_alt:.2f}m"}
    model_raw = (get_xmp_value(xmp, "tiff:Model") or get_xmp_value(xmp, "drone-dji:Model")
                 or get_xmp_value(xmp, "exif:Model") or get_xmp_value(xmp, "Camera:Model"))
    model = normalize_model(model_raw)
    profile = CAMERA_PROFILES.get(model, {})
    width_raw = (get_xmp_value(xmp, "tiff:ImageWidth") or get_xmp_value(xmp, "exif:PixelXDimension")
                 or get_xmp_value(xmp, "drone-dji:ImageWidth"))
    height_raw = (get_xmp_value(xmp, "tiff:ImageLength") or get_xmp_value(xmp, "exif:PixelYDimension")
                  or get_xmp_value(xmp, "drone-dji:ImageHeight"))
    try:
        image_width = int(width_raw) if width_raw else int(profile.get("width") or 0)
        image_height = int(height_raw) if height_raw else int(profile.get("height") or 0)
    except (TypeError, ValueError):
        image_width, image_height = int(profile.get("width") or 0), int(profile.get("height") or 0)
    dewarp_raw = get_xmp_value(xmp, "drone-dji:DewarpData") or ""
    capture_time = (get_xmp_value(xmp, "exif:DateTimeOriginal") or get_xmp_value(xmp, "xmp:CreateDate")
                    or get_xmp_value(xmp, "drone-dji:CreateDate") or "")
    return {
        "SourceFile": str(fp).replace("\\", "/"),
        "FileName": fp.name,
        "GPSLatitude": lat,
        "GPSLongitude": lon,
        "RelativeAltitude": rel_alt,
        "GimbalYawDegree": yaw,
        "FlightYawDegree": float(get_xmp_value(xmp, "drone-dji:FlightYawDegree") or yaw),
        "GimbalPitchDegree": pitch,
        "GimbalRollDegree": roll,
        "Model": model,
        "ModelRaw": model_raw or "unknown",
        "ImageWidth": image_width,
        "ImageHeight": image_height,
        "DewarpData": dewarp_raw,
        "CaptureTime": capture_time,
    }, None


def extract_metadata(input_dir: Path, start: int, limit: int, workers: int) -> tuple[list[dict], list[dict]]:
    files = sorted(
        p for p in input_dir.rglob("*")
        if p.is_file() and p.suffix.lower() in (".jpg", ".jpeg") and (
            "_T." in p.name.upper() or "_T_" in p.name.upper() or not any(
                s in p.name.upper() for s in ("_V.", "_W.", "_Z.", "_S.")
            )
        )
    )
    if start > 0:
        files = files[start:]
    if limit > 0:
        files = files[:limit]
    valid_rows, quarantine = [], []
    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        for row, q in pool.map(_read_one_xmp, files):
            if row is not None:
                valid_rows.append(row)
            elif q is not None:
                quarantine.append(q)
    return valid_rows, quarantine


def decode_one(
    sdk_exe: Path | None,
    src: Path,
    cache_dir: Path,
    set_hash: str,
    emissivity: float,
    reflected_temp: float,
    humidity: float,
    distance: float,
) -> tuple[bool, Path, int]:
    digest = file_sha256_short(src)
    dst = cache_dir / f"{digest}_{set_hash}.raw"
    if dst.exists() and dst.stat().st_size in (640 * 512 * 4, 1280 * 1024 * 4):
        return True, dst, dst.stat().st_size
    if sdk_exe is None or not sdk_exe.exists():
        return False, dst, 0
    cmd = [
        str(sdk_exe), "-s", str(src), "-a", "measure", "-o", str(dst),
        "--measurefmt", "float32",
        "--emissivity", f"{emissivity:.4f}",
        "--reflection", f"{reflected_temp:.2f}",
        "--humidity", f"{humidity:.2f}",
        "--distance", f"{distance:.2f}",
    ]
    res = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if res.returncode == 0 and dst.exists() and dst.stat().st_size in (640 * 512 * 4, 1280 * 1024 * 4):
        return True, dst, dst.stat().st_size
    return False, dst, 0


def build_pitch_roll_matrix(pitch_deg: float = -90.0, roll_deg: float = 0.0) -> np.ndarray:
    """Exact `diag(1,-1,-1) @ Ry(roll) @ Rx(pitch+90)` prefix shared by BA and renderer."""
    nadir_flip = np.diag([1.0, -1.0, -1.0])
    dp = math.radians(pitch_deg + 90.0)
    dr = math.radians(roll_deg)
    if abs(dp) > 1e-4 or abs(dr) > 1e-4:
        cp, sp = math.cos(dp), math.sin(dp)
        cr, sr = math.cos(dr), math.sin(dr)
        rx = np.array([[1.0, 0.0, 0.0], [0.0, cp, -sp], [0.0, sp, cp]], dtype=np.float64)
        ry = np.array([[cr, 0.0, sr], [0.0, 1.0, 0.0], [-sr, 0.0, cr]], dtype=np.float64)
        return nadir_flip @ ry @ rx
    return nadir_flip


def build_r_c2w(yaw_deg: float, pitch_deg: float = -90.0, roll_deg: float = 0.0) -> np.ndarray:
    rad = math.radians(yaw_deg)
    cy, sy = math.cos(rad), math.sin(rad)
    rz = np.array([[cy, sy, 0.0], [-sy, cy, 0.0], [0.0, 0.0, 1.0]], dtype=np.float64)
    return rz @ build_pitch_roll_matrix(pitch_deg, roll_deg)


def resolve_eloftr_model() -> Path | None:
    p = ROOT_DIR / "files" / "models" / "eloftr.onnx"
    return p if p.exists() else None


def match_pair_eloftr(sess, img_i_u8: np.ndarray, img_j_u8: np.ndarray, max_matches: int = 128):
    """Run eLoFTR ONNX on a Wallis-filtered grayscale pair (returns pixel coords ui, uj)."""
    im0 = (img_i_u8.astype(np.float32) / 255.0)[None, None, :, :]
    im1 = (img_j_u8.astype(np.float32) / 255.0)[None, None, :, :]
    mk0, mk1, mconf = sess.run(None, {"image0": im0, "image1": im1})
    if len(mconf) == 0:
        return np.zeros((0, 2), dtype=np.float64), np.zeros((0, 2), dtype=np.float64)
    order = np.argsort(mconf)[::-1][:max_matches]
    return mk0[order].astype(np.float64), mk1[order].astype(np.float64)


def undistort_norm(pts_uv: np.ndarray, cx: float, cy: float, fx: float, k1: float) -> np.ndarray:
    xd = (pts_uv[:, 0] - cx) / fx
    yd = (pts_uv[:, 1] - cy) / fx
    if k1 == 0.0:
        return np.column_stack([xd, yd])
    xu, yu = xd.copy(), yd.copy()
    for _ in range(5):
        f = 1.0 + k1 * (xu * xu + yu * yu)
        valid = np.abs(f) >= 1e-4
        if not valid.any():
            break
        nxu = np.where(valid, xd / np.where(valid, f, 1.0), xu)
        nyu = np.where(valid, yd / np.where(valid, f, 1.0), yu)
        delta = max(float(np.max(np.abs(nxu - xu))), float(np.max(np.abs(nyu - yu)))) if len(xu) else 0.0
        xu, yu = nxu, nyu
        if delta < 1e-10:
            break
    return np.column_stack([xu, yu])


def count_connected_components(n: int, edges: list[tuple[int, int]]) -> int:
    adj = [[] for _ in range(n)]
    for u, v in edges:
        adj[u].append(v)
        adj[v].append(u)
    seen = [False] * n
    comps = 0
    for s in range(n):
        if seen[s]:
            continue
        comps += 1
        q = deque([s])
        seen[s] = True
        while q:
            cur = q.popleft()
            for nb in adj[cur]:
                if not seen[nb]:
                    seen[nb] = True
                    q.append(nb)
    return comps


def compute_unit_headings(
    le: np.ndarray,
    ln: np.ndarray,
    yaw: np.ndarray,
    is_turnaround: np.ndarray,
) -> tuple[np.ndarray, np.ndarray]:
    """Compute unit along-track flight direction vector (E, N) for each frame."""
    n_f = len(le)
    uh_e = np.zeros(n_f, dtype=np.float64)
    uh_n = np.zeros(n_f, dtype=np.float64)
    for i in range(n_f):
        if 0 < i < n_f - 1 and not is_turnaround[i - 1] and not is_turnaround[i + 1]:
            ve, vn = float(le[i + 1] - le[i - 1]), float(ln[i + 1] - ln[i - 1])
        elif i < n_f - 1 and not is_turnaround[i + 1]:
            ve, vn = float(le[i + 1] - le[i]), float(ln[i + 1] - ln[i])
        elif i > 0 and not is_turnaround[i - 1]:
            ve, vn = float(le[i] - le[i - 1]), float(ln[i] - ln[i - 1])
        else:
            yr = math.radians(float(yaw[i]))
            ve, vn = math.sin(yr), math.cos(yr)
        mag = math.hypot(ve, vn)
        if mag > 1e-3:
            uh_e[i], uh_n[i] = ve / mag, vn / mag
    return uh_e, uh_n


def estimate_along_track_lag_m(
    le: np.ndarray,
    ln: np.ndarray,
    alt: np.ndarray,
    yaw: np.ndarray,
    pitch: np.ndarray,
    roll: np.ndarray,
    is_turnaround: np.ndarray,
    uh_e: np.ndarray,
    uh_n: np.ndarray,
    rows: list[dict],
    raw_paths: dict[str, Path],
    fw: int,
    fh: int,
    cx: float,
    cy: float,
    fx: float,
    k1: float,
    max_lag_m: float = 2.5,
    step_m: float = 0.25,
) -> tuple[float, float, float]:
    """Auto-estimate constant along-track GPS-to-shutter lag (m) from opposing passes."""
    straight = np.where(~is_turnaround)[0]
    if len(straight) < 20:
        return 0.0, 0.0, 0.0
    ang2 = np.arctan2(uh_n[straight], uh_e[straight]) * 2.0
    dom_ang = 0.5 * math.atan2(float(np.mean(np.sin(ang2))), float(np.mean(np.cos(ang2))))
    ae, an = math.cos(dom_ang), math.sin(dom_ang)
    proj_dir = uh_e * ae + uh_n * an
    pos_idx = straight[proj_dir[straight] > 0.7]
    neg_idx = straight[proj_dir[straight] < -0.7]
    if len(pos_idx) < 8 or len(neg_idx) < 8:
        return 0.0, 0.0, 0.0

    cross_coord = -le * an + ln * ae
    mid_c = float(np.median(cross_coord[np.concatenate([pos_idx, neg_idx])]))
    pos_near = pos_idx[np.abs(cross_coord[pos_idx] - mid_c) <= 32.0]
    neg_near = neg_idx[np.abs(cross_coord[neg_idx] - mid_c) <= 32.0]
    if len(pos_near) < 4 or len(neg_near) < 4:
        return 0.0, 0.0, 0.0
    pos_sel = pos_near[np.linspace(0, len(pos_near) - 1, min(35, len(pos_near))).astype(int)]
    neg_sel = neg_near[np.linspace(0, len(neg_near) - 1, min(35, len(neg_near))).astype(int)]
    sel = np.concatenate([pos_sel, neg_sel])

    frames_raw = {
        int(i): np.fromfile(decoded_frame_path(rows[int(i)], raw_paths), dtype=np.float32).reshape((fh, fw))  # avoid collisions
        for i in sel
    }
    frames_r = {int(i): build_r_c2w(yaw[int(i)], pitch[int(i)], roll[int(i)]) for i in sel}
    e_min, e_max = float(le[sel].min()) - 14.0, float(le[sel].max()) + 14.0
    n_min, n_max = float(ln[sel].min()) - 14.0, float(ln[sel].max()) + 14.0
    gsd_lag = 0.14
    w_l = max(16, int((e_max - e_min) / gsd_lag))
    h_l = max(16, int((n_max - n_min) / gsd_lag))
    corners_n = undistort_norm(
        np.array([[0, 0], [fw - 1, 0], [fw - 1, fh - 1], [0, fh - 1]], dtype=np.float64),
        cx, cy, fx, k1,
    )

    def _splat(group_idx: np.ndarray, lag_m: float) -> np.ndarray:
        mos = np.full((h_l, w_l), NODATA, dtype=np.float32)
        best_d2 = np.full((h_l, w_l), np.inf, dtype=np.float32)
        for idx_np in group_idx:
            i = int(idx_np)
            ei = float(le[i] + lag_m * uh_e[i])
            ni = float(ln[i] + lag_m * uh_n[i])
            r_c2w = frames_r[i]
            dirs = np.column_stack([corners_n, np.ones(4)]) @ r_c2w.T
            t = -float(alt[i]) / np.minimum(dirs[:, 2], -1e-4)
            ge = ei + dirs[:, 0] * t
            gn = ni + dirs[:, 1] * t
            c0 = max(0, int((ge.min() - e_min) / gsd_lag))
            c1 = min(w_l, int((ge.max() - e_min) / gsd_lag) + 1)
            r0 = max(0, int((n_max - gn.max()) / gsd_lag))
            r1 = min(h_l, int((n_max - gn.min()) / gsd_lag) + 1)
            if c1 <= c0 or r1 <= r0:
                continue
            gg_c, gg_r = np.meshgrid(np.arange(c0, c1), np.arange(r0, r1))
            pe = e_min + (gg_c + 0.5) * gsd_lag - ei
            pn = n_max - (gg_r + 0.5) * gsd_lag - ni
            pu = np.full_like(pe, -float(alt[i]), dtype=np.float64)
            ray = np.stack([pe, pn, pu], axis=-1) @ r_c2w
            z = ray[..., 2]
            ok = z > 1e-3
            xn = np.where(ok, ray[..., 0] / np.where(ok, z, 1.0), 99.0)
            yn = np.where(ok, ray[..., 1] / np.where(ok, z, 1.0), 99.0)
            r2 = xn * xn + yn * yn
            monotonic = (k1 >= 0.0) | ((1.0 + 3.0 * k1 * r2) > 0.0)
            rad = 1.0 + k1 * r2
            u = np.rint(cx + fx * xn * rad).astype(np.int32)
            v = np.rint(cy + fx * yn * rad).astype(np.int32)
            inside = ok & monotonic & (u >= 0) & (u < fw) & (v >= 0) & (v < fh)
            if not inside.any():
                continue
            rr, cc = gg_r[inside], gg_c[inside]
            d2 = (pe[inside] * pe[inside] + pn[inside] * pn[inside]).astype(np.float32)
            better = d2 < best_d2[rr, cc]
            if better.any():
                rb, cb = rr[better], cc[better]
                best_d2[rb, cb] = d2[better]
                mos[rb, cb] = frames_raw[i][v[inside][better], u[inside][better]]
        return mos

    best_lag, best_mad, zero_mad = 0.0, float("inf"), float("inf")
    for lag in np.arange(-max_lag_m, max_lag_m + 1e-6, step_m):
        lf = float(round(lag, 3))
        m1 = _splat(pos_sel, lf)
        m2 = _splat(neg_sel, lf)
        ov = (m1 != NODATA) & (m2 != NODATA) & np.isfinite(m1) & np.isfinite(m2)
        if int(ov.sum()) < 2000:
            continue
        mad = float(np.median(np.abs(m1[ov] - m2[ov])))
        if abs(lf) < 1e-6:
            zero_mad = mad
        if mad < best_mad:
            best_mad, best_lag = mad, lf
    if not math.isfinite(zero_mad) or best_mad > 0.98 * zero_mad:
        return 0.0, (zero_mad if math.isfinite(zero_mad) else 0.0), (best_mad if math.isfinite(best_mad) else 0.0)
    return best_lag, zero_mad, best_mad


def detect_periodic_shift_risk(de_vals: np.ndarray, dn_vals: np.ndarray, min_jump_m: float = 0.8) -> bool:
    """Detects bimodal / one-module periodic shift jumps within matched tie-point shifts."""
    if len(de_vals) < 6:
        return False
    mags = np.hypot(de_vals - np.median(de_vals), dn_vals - np.median(dn_vals))
    return bool(np.percentile(mags, 90) >= min_jump_m and np.median(mags) <= 0.35)


def ang_diff_deg(a: float, b: float) -> float:
    return abs(((a - b + 180.0) % 360.0) - 180.0)


def fill_continuous_narrow(measured: np.ndarray, max_dist_px: int = 6) -> tuple[np.ndarray, np.ndarray]:
    valid = measured != NODATA
    cont = measured.copy()
    mask = np.zeros(measured.shape, dtype=np.uint8)
    if valid.all() or not valid.any():
        return cont, mask
    dist, indices = distance_transform_edt(~valid, return_indices=True)
    fill_here = (~valid) & (dist <= max_dist_px)
    cont[fill_here] = measured[indices[0][fill_here], indices[1][fill_here]]
    mask[fill_here] = 1
    return cont, mask


def run_cog_validation(src: Path, dst: Path, geo_path: Path, overview_resamp: str, manifest_path: Path | None) -> bool:
    cmd = [
        sys.executable, str(COG_VALIDATOR),
        str(src), str(dst),
        "--georef", str(geo_path),
        "--overview-resampling", overview_resamp,
    ]
    if manifest_path is not None:
        cmd += ["--update-manifest", str(manifest_path)]
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0:
        sys.stderr.write(f"COG validation failed for {dst.name}: {res.stderr or res.stdout}\n")
        return False
    return True


def save_preview(arr: np.ndarray, path: Path, title: str, cmap_name: str = "inferno") -> None:
    """Save previews on a fixed canvas so products share the same pixel grid and crop."""
    vis = np.where(arr == NODATA, np.nan, arr)
    valid = vis[np.isfinite(vis)]
    if valid.size == 0:
        return
    p2, p98 = np.percentile(valid, [2, 98])
    fig = plt.figure(figsize=(8.5, 7), dpi=130, facecolor="#151821")
    # Fixed axes avoid title length / tight-bbox changes shifting the orthomosaic
    # between measured and display-blended previews of the same raster grid.
    ax = fig.add_axes([0.055, 0.075, 0.70, 0.835])
    cax = fig.add_axes([0.805, 0.16, 0.035, 0.68])
    ax.set_facecolor("#151821")
    cmap = plt.get_cmap(cmap_name).copy()
    cmap.set_bad(color="#151821")
    im = ax.imshow(vis, cmap=cmap, vmin=p2, vmax=p98, interpolation="nearest")
    cb = fig.colorbar(im, cax=cax)
    cb.set_label("Temperature (°C, p2–p98 stretch)", color="#edf1f7")
    cb.ax.yaxis.set_tick_params(color="#edf1f7")
    plt.setp(cb.ax.get_yticklabels(), color="#edf1f7")
    ax.set_title(title, color="#edf1f7", fontsize=10, pad=8)
    ax.axis("off")
    fig.savefig(path, facecolor=fig.get_facecolor())
    plt.close(fig)


def save_preview_from_raster(raster_path: Path, path: Path, title: str, cmap_name: str = "inferno", max_side: int = 1200) -> None:
    """Read a bounded raster overview for PNG previews instead of retaining full mosaics in RAM."""
    with rasterio.open(raster_path) as ds:
        scale = min(1.0, float(max_side) / max(ds.width, ds.height))
        out_w = max(1, int(round(ds.width * scale)))
        out_h = max(1, int(round(ds.height * scale)))
        arr = ds.read(1, out_shape=(out_h, out_w), resampling=rasterio.enums.Resampling.nearest)
        nodata = ds.nodata
    if nodata is not None:
        arr = np.where(arr == nodata, NODATA, arr)
    save_preview(arr, path, title, cmap_name=cmap_name)
    del arr


def resolve_unique_run_dir(outputs_root: Path, run_id: str, overwrite: bool) -> tuple[str, Path]:
    safe_id = run_id.strip()
    if not safe_id or any(c in safe_id for c in ("/", "\\", "..", ":")):
        raise SystemExit(f"Invalid run_id: {run_id}")
    candidate = outputs_root / safe_id
    if candidate.exists() and any(candidate.iterdir()) and not overwrite:
        ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
        safe_id = f"{safe_id}_{ts}"
        candidate = outputs_root / safe_id
    candidate.mkdir(parents=True, exist_ok=True)
    return safe_id, candidate


def main() -> None:
    parser = argparse.ArgumentParser(description="Helio Map v1.0 Thermal Orthomosaic Pipeline")
    parser.add_argument("--input-dir", required=True)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--overwrite", action="store_true", help="Allow overwriting an existing run folder")
    parser.add_argument("--gsd", type=float, default=0.10)
    parser.add_argument("--surface-model", choices=("sparse-3d", "flat"), default="sparse-3d",
                        help="Triangulate a bounded sparse height field from accepted ties, or use flat ground.")
    parser.add_argument("--surface-resolution-m", type=float, default=2.0)
    parser.add_argument("--surface-support-radius-m", type=float, default=4.0)
    parser.add_argument("--surface-min-ray-angle-deg", type=float, default=2.0)
    parser.add_argument("--surface-max-ray-gap-m", type=float, default=0.75)
    parser.add_argument("--surface-max-ties", type=int, default=12000)
    parser.add_argument("--start", type=int, default=0)
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--fx", type=float, default=758.33, help="Manual fallback focal length in pixels at 640-pixel thermal width")
    parser.add_argument("--fx-source", choices=("auto", "spec", "manual"), default="auto")
    parser.add_argument("--camera-model", default="auto", help="Use auto to detect the thermal camera from XMP; otherwise explicit override")
    parser.add_argument("--profiles-dir", default="files/calibration_profiles")
    parser.add_argument("--use-calibration-memory", dest="use_calibration_memory", action="store_true", help="Use approved camera profiles (enabled by default)")
    parser.add_argument("--no-calibration-memory", dest="use_calibration_memory", action="store_false", help="Disable approved camera profiles")
    parser.set_defaults(use_calibration_memory=True)
    parser.add_argument("--no-self-calibration", dest="self_calibration", action="store_false", help="Disable confidence-gated per-flight camera self-calibration")
    parser.set_defaults(self_calibration=True)
    parser.add_argument("--k1", type=float, default=0.0, help="Radial k1 fallback only when no embedded or stored camera calibration exists; defaults to zero rather than inventing distortion.")
    parser.add_argument("--gps-gate-m", type=float, default=2.2)
    parser.add_argument("--emissivity", type=float, default=0.95)
    parser.add_argument("--reflected-temp", type=float, default=25.0)
    parser.add_argument("--humidity", type=float, default=50.0)
    parser.add_argument("--distance", type=float, default=25.0)
    parser.add_argument("--seam-blend-px", type=int, default=5)
    parser.add_argument("--max-features", type=int, default=600, help="Max SIFT features per frame")
    parser.add_argument("--ties-per-pair", type=int, default=12, help="Max spatially distributed tie points sampled per matched pair for BA")
    parser.add_argument("--max-pairs-per-image", type=int, default=10, help="Maximum footprint-ranked candidate overlaps retained per image")
    parser.add_argument("--min-footprint-overlap", type=float, default=0.02, help="Minimum shared fraction of the smaller projected image footprint; supports overlaps below 50 percent")
    parser.add_argument("--matcher", choices=("hybrid", "sift", "eloftr"), default="hybrid", help="Feature matcher: hybrid runs fast Wallis-SIFT + eLoFTR ONNX fallback on weak/disconnected frames")
    parser.add_argument("--workers", type=int, default=8)
    parser.add_argument("--correct-offsets", action="store_true", help="Solve zero-mean per-frame thermal offsets and save separate corrected COG")
    parser.add_argument("--debug-layers", action="store_true", help="Also emit extra debug layers (continuous raw, coverage, source_index)")
    parser.add_argument("--emit-qa-layers", action="store_true", default=True, help="Emit v17.3 QA/provenance rasters (qc_status, selection_reason, valid_obs_count, uncertainty_std, reflection_prob, contamination_mask, estimated_fill_mask)")
    parser.add_argument("--no-qa-layers", dest="emit_qa_layers", action="store_false")
    parser.add_argument("--export-defects", action="store_true", default=True, help="Export candidate anomaly polygons to defects.geojson from measured Float32 raster")
    parser.add_argument("--no-defects", dest="export_defects", action="store_false")
    parser.add_argument("--dem", default="", help="Optional external georeferenced GeoTIFF DEM/DSM path")
    parser.add_argument("--gcps", default="", help="Optional surveyed GCP/checkpoint CSV path")
    parser.add_argument("--reflection-mode", choices=("off", "geometry"), default="geometry", help="Physics-based specular glare/platform reflection scoring (never alters source Float32 values)")
    parser.add_argument("--panel-tilt-deg", type=float, default=20.0, help="Assumed PV module tilt from horizontal (deg) for reflection geometry")
    parser.add_argument("--panel-azimuth-deg", type=float, default=180.0, help="Assumed PV module face azimuth CW from North (deg) for reflection geometry")
    parser.add_argument("--ba-mode", choices=("auto", "3dof", "6dof"), default="auto", help="Auto runs sparse per-frame 6-DOF refinement when the 3-DOF result retains geometric residual distortion; 3dof forces the fast model")
    parser.add_argument("--geometry-backend", choices=("internal", "colmap"), default="internal", help="Pose solver backend: internal BA (default) or precomputed COLMAP 6-DOF poses")
    parser.add_argument("--colmap-dir", default="", help="Directory containing COLMAP cameras.txt and images.txt when --geometry-backend colmap")
    parser.add_argument("--device", choices=("auto", "cpu", "gpu", "cuda", "directml"), default="auto", help="Compute backend (CPU is primary focus; auto uses GPU only when available)")
    parser.add_argument("--tile-size", type=int, default=512, help="Spatial tile size (px) for lock-free parallel rendering and blending")
    parser.add_argument("--cache-dir", default="", help="Optional shared decoded raw cache dir (content-hashed)")
    args = parser.parse_args()
    if args.surface_resolution_m <= 0 or args.surface_support_radius_m <= 0 or args.surface_max_ties <= 0:
        raise SystemExit("Surface resolution, support radius, and tie cap must be positive.")
    if args.tile_size < 128:
        raise SystemExit("--tile-size must be >= 128.")

    compute_backend = select_compute_backend(args.device, args.workers)
    effective_workers = compute_backend.recommended_workers
    args.workers = effective_workers
    configure_cpu_threads(effective_workers)
    print(f"[cfg] Compute={compute_backend.active_device} (req={compute_backend.requested}, cores={compute_backend.cpu_cores}, workers={effective_workers}, ba={args.ba_mode}, tile={args.tile_size})", flush=True)

    t_all = time.time()
    timings: dict[str, float] = {}
    input_dir = Path(args.input_dir)
    if not input_dir.exists():
        raise SystemExit(f"Input directory not found: {input_dir}")

    files_dir = ROOT_DIR / "files"
    safe_run_id, out_dir = resolve_unique_run_dir(files_dir / "outputs", args.run_id, args.overwrite)
    quar_path = out_dir / "quarantined_frames.json"
    log_handle = (out_dir / "pipeline.log").open("a", encoding="utf-8", buffering=1)
    console_stdout, console_stderr = sys.stdout, sys.stderr
    sys.stdout = _TeeStream(console_stdout, log_handle)
    sys.stderr = _TeeStream(console_stderr, log_handle)
    def _restore_run_log():
        sys.stdout, sys.stderr = console_stdout, console_stderr
        log_handle.close()
    atexit.register(_restore_run_log)
    cache_dir = Path(args.cache_dir) if args.cache_dir else (files_dir / "cache" / "decoded_hashed")
    cache_dir.mkdir(parents=True, exist_ok=True)
    # Validate/clamp radiometry parameters to DJI Thermal SDK v1.7 supported bounds
    if args.distance > 25.0 or args.distance < 1.0:
        print(f"[warn] DJI Thermal SDK --distance supports [1.0, 25.0] m; clamping {args.distance:.2f} -> {max(1.0, min(25.0, args.distance)):.2f}", flush=True)
    args.distance = max(1.0, min(25.0, args.distance))
    args.humidity = max(20.0, min(100.0, args.humidity))
    args.emissivity = max(0.10, min(1.00, args.emissivity))
    args.reflected_temp = max(-40.0, min(500.0, args.reflected_temp))
    set_h = settings_hash(args.emissivity, args.reflected_temp, args.humidity, args.distance)

    # 1. Metadata scan
    t1 = time.time()
    print(f"[1/6] Scanning XMP metadata in {input_dir}…", flush=True)
    rows, quar_entries = extract_metadata(input_dir, args.start, args.limit, args.workers)
    timings["metadata_s"] = round(time.time() - t1, 2)
    if not rows:
        quar_path.write_text(json.dumps({"entries": quar_entries}, indent=2), encoding="utf-8")
        raise SystemExit("No valid nadir frames found after metadata validation.")

    mean_lat = sum(r["GPSLatitude"] for r in rows) / len(rows)
    mean_lon = sum(r["GPSLongitude"] for r in rows) / len(rows)
    zone = max(1, min(60, int((mean_lon + 180.0) // 6) + 1))
    epsg = (32600 if mean_lat >= 0.0 else 32700) + zone
    print(f"      Valid nadir frames: {len(rows)} | Quarantined: {len(quar_entries)} | EPSG:{epsg} ({timings['metadata_s']}s)", flush=True)

    # 2. Content-hashed SDK decode
    t2 = time.time()
    sdk_exe = resolve_dji_irp()
    print(f"[2/6] Decoding/checking {len(rows)} frames (cache key={set_h}, SDK={'found' if sdk_exe else 'MISSING'})…", flush=True)
    kept_rows = []
    raw_paths: dict[str, Path] = {}
    with ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
        futs = {
            pool.submit(
                decode_one, sdk_exe, Path(r["SourceFile"]), cache_dir, set_h,
                args.emissivity, args.reflected_temp, args.humidity, args.distance,
            ): r
            for r in rows
        }
        for fut in as_completed(futs):
            r = futs[fut]
            ok, dst, nbytes = fut.result()
            if ok:
                r["ImageWidth"], r["ImageHeight"] = (1280, 1024) if nbytes == 1280 * 1024 * 4 else (640, 512)
                raw_paths[r["SourceFile"]] = dst  # unique full-path cache key
                kept_rows.append(r)
            else:
                quar_entries.append({"file_name": r["FileName"], "reason": "dji_sdk_decode_failed_or_missing"})
    kept_rows.sort(key=lambda r: r["FileName"])
    quar_path.write_text(json.dumps({"entries": quar_entries}, indent=2), encoding="utf-8")
    rows = kept_rows
    n = len(rows)
    timings["decode_s"] = round(time.time() - t2, 2)
    if n == 0:
        raise SystemExit("All frames failed DJI SDK decode. Set DJI_IRP_EXE or add dji_irp to PATH.")
    print(f"      Ready: {n} frames ({timings['decode_s']}s)", flush=True)

    # Local ENU coordinates
    tf = Transformer.from_crs("EPSG:4326", f"EPSG:{epsg}", always_xy=True)
    e_p = np.array([tf.transform(r["GPSLongitude"], r["GPSLatitude"])[0] for r in rows])
    n_p = np.array([tf.transform(r["GPSLongitude"], r["GPSLatitude"])[1] for r in rows])
    alt = np.array([r["RelativeAltitude"] for r in rows])
    yaw = np.array([r["GimbalYawDegree"] for r in rows])
    pitch = np.array([r["GimbalPitchDegree"] for r in rows])
    roll = np.array([r["GimbalRollDegree"] for r in rows])
    orig_e, orig_n = float(e_p.mean()), float(n_p.mean())
    le, ln = e_p - orig_e, n_p - orig_n

    frame_dimensions = {(int(r["ImageWidth"]), int(r["ImageHeight"])) for r in rows}
    if len(frame_dimensions) != 1:
        raise SystemExit(f"Mixed thermal resolutions in one flight are not supported safely: {sorted(frame_dimensions)}. Split the flight by sensor/resolution.")
    fw, fh = next(iter(frame_dimensions))
    detected_models = sorted({normalize_model(r.get("Model")) for r in rows})
    detected_models = [m for m in detected_models if m != "UNKNOWN"]
    camera_override = normalize_model(args.camera_model) if args.camera_model and args.camera_model.lower() != "auto" else "UNKNOWN"
    if camera_override != "UNKNOWN":
        camera_model = camera_override
        camera_model_source = "explicit GUI/CLI override"
    elif len(detected_models) == 1:
        camera_model = detected_models[0]
        camera_model_source = "XMP majority (all known frames agree)"
    elif len(detected_models) > 1:
        raise SystemExit(f"Mixed camera models detected in one flight: {detected_models}. Split by camera or select an explicit override.")
    else:
        camera_model = "UNKNOWN"
        camera_model_source = "unknown; manual optics fallback required"
    profiles_dir = Path(args.profiles_dir)
    if not profiles_dir.is_absolute():
        profiles_dir = (Path(__file__).resolve().parent.parent / profiles_dir).resolve()
    learned_profile = None
    if args.use_calibration_memory and camera_model != "UNKNOWN":
        try:
            try:
                from .calibration_memory import load_profile
            except ImportError:  # direct Windows script execution
                from calibration_memory import load_profile
            learned_profile = load_profile(camera_model, profiles_dir)
        except Exception as exc:
            print(f"      [warn] Learned camera profile unavailable: {type(exc).__name__}: {exc}", flush=True)
    dewarp_cal = None
    if args.fx_source == "auto":
        for _r in rows:
            dewarp_cal = parse_dji_dewarp_data(_r.get("DewarpData", ""), fw, fh)
            if dewarp_cal is not None:
                break
    spec_fx, spec_fx_source = nominal_fx_px(camera_model, fw, fh)
    if args.fx_source == "manual":
        fx = float(args.fx) * (fw / 640.0)
        fy = fx
        cx, cy = fw * 0.5, fh * 0.5
        learned_scale = float(learned_profile.get("fx_scale", 1.0)) if learned_profile else 1.0
        fx *= learned_scale
        fy *= learned_scale
        bc = BrownConradyCoeffs(
            k1=float(learned_profile.get("k1", args.k1)) if learned_profile else float(args.k1),
            k2=float(learned_profile.get("k2", 0.0)) if learned_profile else 0.0,
            p1=float(learned_profile.get("p1", 0.0)) if learned_profile else 0.0,
            p2=float(learned_profile.get("p2", 0.0)) if learned_profile else 0.0,
            k3=float(learned_profile.get("k3", 0.0)) if learned_profile else 0.0,
        )
        fx_source = "manual fallback value scaled to decoded image width" + (" + approved camera profile" if learned_profile else "")
        cal_date = None
    elif dewarp_cal is not None:
        fx, fy, cx, cy = dewarp_cal.fx, dewarp_cal.fy, dewarp_cal.cx, dewarp_cal.cy
        bc = dewarp_cal.coeffs
        fx_source = f"dji_xmp_dewarp_data ({dewarp_cal.calibration_date or 'undated'})"
        cal_date = dewarp_cal.calibration_date
    elif spec_fx is not None:
        learned_scale = float(learned_profile.get("fx_scale", 1.0)) if learned_profile else 1.0
        fx = float(spec_fx) * learned_scale
        fy = fx
        cx, cy = fw * 0.5, fh * 0.5
        bc = BrownConradyCoeffs(
            k1=float(learned_profile.get("k1", args.k1)) if learned_profile else float(args.k1),
            k2=float(learned_profile.get("k2", 0.0)) if learned_profile else 0.0,
            p1=float(learned_profile.get("p1", 0.0)) if learned_profile else 0.0,
            p2=float(learned_profile.get("p2", 0.0)) if learned_profile else 0.0,
            k3=float(learned_profile.get("k3", 0.0)) if learned_profile else 0.0,
        )
        fx_source = spec_fx_source + (" + approved camera profile" if learned_profile else "")
        cal_date = None
    else:
        learned_scale = float(learned_profile.get("fx_scale", 1.0)) if learned_profile else 1.0
        fx = float(args.fx) * (fw / 640.0) * learned_scale
        fy = fx
        cx, cy = fw * 0.5, fh * 0.5
        bc = BrownConradyCoeffs(
            k1=float(learned_profile.get("k1", args.k1)) if learned_profile else float(args.k1),
            k2=float(learned_profile.get("k2", 0.0)) if learned_profile else 0.0,
            p1=float(learned_profile.get("p1", 0.0)) if learned_profile else 0.0,
            p2=float(learned_profile.get("p2", 0.0)) if learned_profile else 0.0,
            k3=float(learned_profile.get("k3", 0.0)) if learned_profile else 0.0,
        )
        fx_source = "manual fallback; no manufacturer thermal DFOV available for this model" + (" + approved camera profile" if learned_profile else "")
        cal_date = None
        if args.fx_source == "spec":
            print(f"      [warn] No documented thermal DFOV for {camera_model}; using configured manual fx fallback.", flush=True)
    k1 = float(bc.k1)
    if dewarp_cal is None and learned_profile is None and abs(k1) < 1e-12:
        print(
            "      [calibration] No embedded/stored distortion calibration; using neutral k1=0. "
            "This avoids forcing a guessed lens model onto weakly convergent imagery.",
            flush=True,
        )
    print(f"      Camera: {camera_model} ({camera_model_source}); fx={fx:.3f}px, fy={fy:.3f}px, cx={cx:.2f}, cy={cy:.2f} ({fx_source}); "
          f"bc=({bc.k1:.5f},{bc.k2:.5f},{bc.p1:.5f},{bc.p2:.5f},{bc.k3:.5f})" +
          (f"; approved profile learned from {learned_profile.get('runs_learned', 0)} run(s)" if learned_profile else ""), flush=True)

    is_turnaround = np.zeros(n, dtype=bool)
    for i in range(n):
        dp = ang_diff_deg(yaw[i], yaw[i - 1]) if i > 0 else 0.0
        dn = ang_diff_deg(yaw[i], yaw[i + 1]) if i < n - 1 else 0.0
        if max(dp, dn) > 20.0:
            is_turnaround[i] = True

    # Keep only the actual yaw-detected turn frames out of rendering; the broader
    # GPS manoeuvre window below is a smoothness boundary, not a reason to discard
    # potentially useful thermal coverage.
    render_exclude_mask = is_turnaround.copy()

    # Detect gradual U-turns from the GPS course across a short adaptive window.
    # This complements per-frame gimbal-yaw jumps and avoids assuming a particular
    # sensor, line count, or frame count per pass.
    turn_window = min(10, max(3, int(round(n * 0.01))))
    gps_turn_centers = []
    gps_turn_candidate_mask = np.zeros(n, dtype=bool)
    for i in range(turn_window, n - turn_window):
        before = np.array([le[i] - le[i - turn_window], ln[i] - ln[i - turn_window]], dtype=np.float64)
        after = np.array([le[i + turn_window] - le[i], ln[i + turn_window] - ln[i]], dtype=np.float64)
        nb, na = float(np.linalg.norm(before)), float(np.linalg.norm(after))
        if nb > 0.5 and na > 0.5 and float(np.dot(before, after) / (nb * na)) < math.cos(math.radians(110.0)):
            gps_turn_centers.append(i)
            gps_turn_candidate_mask[i] = True
            is_turnaround[max(0, i - turn_window - 1):min(n, i + turn_window + 2)] = True

    # Collapse contiguous course-reversal candidates to their local centre and
    # exclude only that tiny core from rendering. Keep the wider region solely for
    # segmentation/lag/smoothness boundaries.
    reversal_idx = np.flatnonzero(gps_turn_candidate_mask)
    if len(reversal_idx):
        groups = np.split(reversal_idx, np.where(np.diff(reversal_idx) > 1)[0] + 1)
        for group in groups:
            center = int(round(float(np.median(group))))
            render_exclude_mask[max(0, center - 1):min(n, center + 2)] = True

    # 1-frame buffer around both yaw-detected and GPS-detected turnaround regions.
    near_turn = is_turnaround.copy()
    if n > 1:
        near_turn[1:] |= is_turnaround[:-1]
        near_turn[:-1] |= is_turnaround[1:]
    print(
        f"      Trajectory segmentation: {len(gps_turn_centers)} GPS course reversal(s), "
        f"{int(near_turn.sum())} turnaround/transition frame(s) excluded from smoothness priors.",
        flush=True,
    )

    uh_e, uh_n = compute_unit_headings(le, ln, yaw, is_turnaround)
    along_track_lag_m, lag_mad_zero, lag_mad_best = estimate_along_track_lag_m(
        le, ln, alt, yaw, pitch, roll, is_turnaround, uh_e, uh_n, rows, raw_paths, fw, fh, cx, cy, fx, k1
    )
    if abs(along_track_lag_m) > 1e-6:
        le = le + along_track_lag_m * uh_e
        ln = ln + along_track_lag_m * uh_n
        print(
            f"      Auto GPS-lag compensation: {along_track_lag_m:+.2f} m along-track "
            f"(opposing-pass MAD {lag_mad_zero:.3f}°C -> {lag_mad_best:.3f}°C)",
            flush=True,
        )
    else:
        print("      Auto GPS-lag check: 0.00 m (no opposing-pass shift detected)", flush=True)

    # 3. Parallel Wallis-SIFT + cKDTree telemetry-gated matching
    t3 = time.time()
    print(f"[3/6] Parallel Wallis-SIFT & cKDTree matching (gate={args.gps_gate_m:.1f} m, {args.workers} threads)…", flush=True)

    _tls = threading.local()
    _memmap_lock = threading.Lock()
    _sift_nfeatures = max(150, int(args.max_features))

    def _get_thread_sift():
        sift_inst = getattr(_tls, "sift", None)
        if sift_inst is None:
            sift_inst = cv2.SIFT_create(nfeatures=_sift_nfeatures)
            _tls.sift = sift_inst
        return sift_inst

    def _get_thread_bf():
        bf_inst = getattr(_tls, "bf", None)
        if bf_inst is None:
            bf_inst = cv2.BFMatcher(cv2.NORM_L2)
            _tls.bf = bf_inst
        return bf_inst

    def _extract_one(idx_r):
        idx_, r_ = idx_r
        raw_path = decoded_frame_path(r_, raw_paths)
        raw = (np.memmap(raw_path, dtype=np.float32, mode="r", shape=(fh, fw))
               if n > 450 else np.fromfile(raw_path, dtype=np.float32).reshape((fh, fw)))
        finite_raw = np.isfinite(raw) & (raw > NODATA + 1.0)
        if not finite_raw.any():
            return idx_, raw, np.zeros((fh, fw), dtype=np.uint8), np.zeros((0, 2)), np.zeros((0, 2)), None
        p2, p98 = np.percentile(raw[finite_raw], [2, 98])
        raw_clean = raw if finite_raw.all() else np.where(finite_raw, raw, float(p2))
        lin_f32 = np.clip((raw_clean - p2) / max(float(p98 - p2), 1e-3) * 255.0, 0.0, 255.0).astype(np.float32)
        u8 = apply_wallis_filter(lin_f32, win=31, target_mean=127.0, target_std=50.0, c=0.85, b=0.75)
        kps, des = _get_thread_sift().detectAndCompute(u8, None)
        if kps:
            pts = np.array([k.pt for k in kps], dtype=np.float64)
            kn = undistort_norm_np(pts, cx, cy, fx, fy, bc)
        else:
            pts = np.zeros((0, 2), dtype=np.float64)
            kn = np.zeros((0, 2), dtype=np.float64)
        return idx_, (raw if n <= 450 else None), (u8 if n <= 450 else None), pts, kn, des

    kps_px = [None] * n
    kps_norm = [None] * n
    descs = [None] * n
    raw_cache_mem: list[np.ndarray | None] = [None] * n if n <= 450 else []
    wallis_cache_mem: list[np.ndarray | None] = [None] * n if n <= 450 else []

    @lru_cache(maxsize=256)
    def _raw_memmap_for_frame(frame_index: int) -> np.ndarray:
        """Keep at most 256 file-backed thermal rasters open during large runs."""
        raw_path = decoded_frame_path(rows[int(frame_index)], raw_paths)
        expected_bytes = fw * fh * np.dtype(np.float32).itemsize
        if raw_path.stat().st_size != expected_bytes:
            raise ValueError(f"Decoded frame has unexpected size: {raw_path}")
        return np.memmap(raw_path, dtype=np.float32, mode="r", shape=(fh, fw))

    def get_raw_frame(frame_index: int) -> np.ndarray:
        if raw_cache_mem:
            return raw_cache_mem[int(frame_index)]
        with _memmap_lock:
            return _raw_memmap_for_frame(int(frame_index))
    with ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
        for idx_, raw_opt, u8_opt, pts, kn, des in pool.map(_extract_one, enumerate(rows)):
            kps_px[idx_] = pts
            kps_norm[idx_] = kn
            descs[idx_] = des
            if n <= 450:
                raw_cache_mem[idx_] = raw_opt
                wallis_cache_mem[idx_] = u8_opt

    coords_en = np.column_stack([le, ln])
    r_c2ws_init = [build_r_c2w(yaw[i], pitch[i], roll[i]) for i in range(n)]

    def _proj_norm_world(i_idx: int, pts_n: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
        dirs = np.column_stack([pts_n, np.ones(len(pts_n))]) @ r_c2ws_init[i_idx].T
        t = -alt[i_idx] / np.minimum(dirs[:, 2], -1e-4)
        return le[i_idx] + dirs[:, 0] * t, ln[i_idx] + dirs[:, 1] * t

    # Project each image's undistorted sensor boundary to the local ground plane.
    # This gives a sensor/altitude/attitude-aware candidate graph instead of a fixed
    # GPS-centre radius and six-neighbour truncation.
    corners_norm_match = undistort_norm_np(
        np.array([[0, 0], [fw - 1, 0], [fw - 1, fh - 1], [0, fh - 1]], dtype=np.float64),
        cx, cy, fx, fy, bc,
    )
    footprints = []
    for frame_idx in range(n):
        f_e, f_n = _proj_norm_world(frame_idx, corners_norm_match)
        footprints.append(np.column_stack([f_e, f_n]))
    cand_pairs, candidate_graph_metrics = build_footprint_candidates(
        footprints, coords_en,
        max_neighbors=args.max_pairs_per_image,
        min_overlap_fraction=args.min_footprint_overlap,
    )
    footprint_diagonals = np.asarray([
        max(float(np.linalg.norm(p[0] - p[2])), float(np.linalg.norm(p[1] - p[3])))
        for p in footprints
    ], dtype=np.float64)
    median_footprint_diagonal_m = float(np.median(footprint_diagonals))
    # Adapt the coarse world-coordinate gate to sensor footprint and measured GPS
    # jitter. This gate only keeps plausible matches; robust image geometry and
    # pairwise world residual checks remain the actual acceptance tests.
    if n >= 3:
        triplet_idx = np.arange(1, n - 1)
        triplet_idx = triplet_idx[
            ~(is_turnaround[triplet_idx - 1] | is_turnaround[triplet_idx] | is_turnaround[triplet_idx + 1])
        ]
        if len(triplet_idx) >= 20:
            gps_dd = coords_en[triplet_idx - 1] - 2.0 * coords_en[triplet_idx] + coords_en[triplet_idx + 1]
            gps_dd_center = np.median(gps_dd, axis=0)
            gps_sigma_xy_match = float(
                1.4826 * np.median(np.linalg.norm(gps_dd - gps_dd_center, axis=1)) / math.sqrt(6.0)
            )
        else:
            gps_sigma_xy_match = 0.5
    else:
        gps_sigma_xy_match = 0.5
    effective_gps_gate_m = float(min(
        12.0,
        max(args.gps_gate_m, 0.08 * median_footprint_diagonal_m, 0.5 + 3.0 * gps_sigma_xy_match),
    ))
    pair_mad_limit_m = float(min(1.0, max(0.30, 0.015 * median_footprint_diagonal_m)))
    print(
        f"      Footprint graph: {len(cand_pairs)} candidate pairs "
        f"({candidate_graph_metrics['projected_overlap_pairs']} projected overlaps, "
        f"{candidate_graph_metrics['fallback_pairs']} telemetry fallbacks); "
        f"min overlap={args.min_footprint_overlap:.1%}, adaptive world gate={effective_gps_gate_m:.2f} m.",
        flush=True,
    )

    def _match_one_pair(pair):
        i, j = pair
        di, dj = descs[i], descs[j]
        if di is None or dj is None or len(di) < 15 or len(dj) < 15:
            return None
        bf = _get_thread_bf()
        knn = bf.knnMatch(di, dj, k=2)
        # Mutual nearest-neighbour agreement reduces one-way repeated-row aliases.
        reverse_best = {int(m.queryIdx): int(m.trainIdx) for m in bf.match(dj, di)}
        pi, pj, ui, uj, match_quality = [], [], [], [], []
        for pr in knn:
            if (
                len(pr) == 2 and pr[0].distance < 0.72 * pr[1].distance and
                reverse_best.get(int(pr[0].trainIdx)) == int(pr[0].queryIdx)
            ):
                pi.append(kps_norm[i][pr[0].queryIdx])
                pj.append(kps_norm[j][pr[0].trainIdx])
                ui.append(kps_px[i][pr[0].queryIdx])
                uj.append(kps_px[j][pr[0].trainIdx])
                match_quality.append(float(pr[0].distance))
        if len(pi) < 12:
            return None
        pi, pj = np.asarray(pi, dtype=np.float64), np.asarray(pj, dtype=np.float64)
        ui, uj = np.asarray(ui, dtype=np.float64), np.asarray(uj, dtype=np.float64)
        match_quality = np.asarray(match_quality, dtype=np.float64)
        wi_e, wi_n = _proj_norm_world(i, pi)
        wj_e, wj_n = _proj_norm_world(j, pj)
        gate = np.hypot(wi_e - wj_e, wi_n - wj_n) <= effective_gps_gate_m
        if int(gate.sum()) < 12:
            return None
        pi, pj, ui, uj, match_quality = pi[gate], pj[gate], ui[gate], uj[gate], match_quality[gate]
        # Perspective-aware planar verification with a pixel-scaled MAGSAC threshold.
        # Fall back to RANSAC on OpenCV builds lacking USAC/MAGSAC support.
        homography_method = getattr(cv2, "USAC_MAGSAC", cv2.RANSAC)
        homography_threshold = 3.0 / max(1.0, 0.5 * (fx + fy))
        try:
            M, inl = cv2.findHomography(
                pi.astype(np.float32), pj.astype(np.float32),
                method=homography_method, ransacReprojThreshold=homography_threshold,
                maxIters=3000, confidence=0.999,
            )
        except (cv2.error, TypeError):
            M, inl = cv2.findHomography(
                pi.astype(np.float32), pj.astype(np.float32),
                method=cv2.RANSAC, ransacReprojThreshold=homography_threshold,
                maxIters=3000, confidence=0.999,
            )
        if M is None or inl is None or int(inl.sum()) < 12:
            return None
        mask = inl.ravel() == 1
        if int(mask.sum()) < 12 or float(mask.mean()) < 0.12:
            return None
        pi_in, pj_in = pi[mask], pj[mask]
        ui_in, uj_in = ui[mask], uj[mask]
        q_in = match_quality[mask]
        if min(float(np.ptp(ui_in[:, 0])), float(np.ptp(ui_in[:, 1]))) < 8.0:
            return None
        # Check the fitted homography itself in pixel units before ground projection.
        h_pred = cv2.perspectiveTransform(pi_in.reshape(-1, 1, 2).astype(np.float32), M).reshape(-1, 2)
        h_err_px = np.hypot((h_pred[:, 0] - pj_in[:, 0]) * fx, (h_pred[:, 1] - pj_in[:, 1]) * fy)
        if float(np.median(h_err_px)) > 2.5 or float(np.percentile(h_err_px, 90)) > 5.0:
            return None
        wi_e, wi_n = _proj_norm_world(i, pi_in)
        wj_e, wj_n = _proj_norm_world(j, pj_in)
        de_m, dn_m = float(np.median(wi_e - wj_e)), float(np.median(wi_n - wj_n))
        mad = float(np.median(np.hypot((wi_e - wj_e) - de_m, (wi_n - wj_n) - dn_m)))
        periodic_risk = detect_periodic_shift_risk(wi_e - wj_e, wi_n - wj_n)
        if periodic_risk or mad > pair_mad_limit_m or math.hypot(de_m, dn_m) > effective_gps_gate_m:
            return None
        # Compute inter-frame temperature differences at matched tie points (Section 2)
        ri, rj = get_raw_frame(i), get_raw_frame(j)
        ti_vals = ri[np.clip(np.round(ui_in[:, 1]).astype(np.int32), 0, fh - 1), np.clip(np.round(ui_in[:, 0]).astype(np.int32), 0, fw - 1)]
        tj_vals = rj[np.clip(np.round(uj_in[:, 1]).astype(np.int32), 0, fh - 1), np.clip(np.round(uj_in[:, 0]).astype(np.int32), 0, fw - 1)]
        t_ok = np.isfinite(ti_vals) & np.isfinite(tj_vals) & (ti_vals > NODATA + 1.0) & (tj_vals > NODATA + 1.0)
        tdiffs = np.abs(ti_vals[t_ok] - tj_vals[t_ok]) if t_ok.any() else np.zeros(0, dtype=np.float32)
        sample_uv = 0.5 * (
            np.column_stack([ui_in[:, 0] / max(fw, 1), ui_in[:, 1] / max(fh, 1)]) +
            np.column_stack([uj_in[:, 0] / max(fw, 1), uj_in[:, 1] / max(fh, 1)])
        )
        sample_idx = spatially_distributed_indices(
            sample_uv, q_in, max_points=max(4, int(args.ties_per_pair))
        )
        ti_s = ti_vals[sample_idx].astype(np.float64)
        tj_s = tj_vals[sample_idx].astype(np.float64)
        ts_ok = np.isfinite(ti_s) & np.isfinite(tj_s) & (ti_s > NODATA + 1.0) & (tj_s > NODATA + 1.0)
        ts_diff = np.where(ts_ok, ti_s - tj_s, 0.0)
        sp_dist_i = evaluate_pair_spatial_distribution(ui_in, fw, fh)
        sp_dist_j = evaluate_pair_spatial_distribution(uj_in, fw, fh)
        # Accept genuinely narrow overlap, but reject point clusters and one-dimensional
        # repeated-row aliases. Both image coordinate systems must show support.
        if (
            min(sp_dist_i["grid_cells_covered"], sp_dist_j["grid_cells_covered"]) < 3 or
            min(sp_dist_i["quadrants_covered"], sp_dist_j["quadrants_covered"]) < 2 or
            min(sp_dist_i["collinearity_ratio"], sp_dist_j["collinearity_ratio"]) < 0.015
        ):
            return None
        sp_dist = {
            "image_i": sp_dist_i,
            "image_j": sp_dist_j,
            "quadrants_covered": int(min(sp_dist_i["quadrants_covered"], sp_dist_j["quadrants_covered"])),
            "grid_cells_covered": int(min(sp_dist_i["grid_cells_covered"], sp_dist_j["grid_cells_covered"])),
            "collinearity_ratio": float(min(sp_dist_i["collinearity_ratio"], sp_dist_j["collinearity_ratio"])),
            "well_distributed": bool(sp_dist_i["well_distributed"] and sp_dist_j["well_distributed"]),
        }
        return i, j, pi_in[sample_idx], pj_in[sample_idx], tdiffs, ts_diff, sp_dist

    tie_i_l, tie_j_l, tie_pi_l, tie_pj_l, tdiff_l, tsigned_l = [], [], [], [], [], []
    edge_pairs: list[tuple[int, int]] = []
    pair_spatial_stats: list[dict] = []
    deg = np.zeros(n, dtype=np.int32)
    with ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
        for res in pool.map(_match_one_pair, cand_pairs):
            if res is None:
                continue
            i, j, p1s, p2s, td, ts, sp_dist = res
            for p1, p2 in zip(p1s, p2s):
                tie_i_l.append(i)
                tie_j_l.append(j)
                tie_pi_l.append(p1)
                tie_pj_l.append(p2)
            tdiff_l.append(td)
            tsigned_l.append(ts)
            edge_pairs.append((i, j))
            pair_spatial_stats.append(sp_dist)
            deg[i] += 1
            deg[j] += 1

    eloftr_fallback_pairs = 0
    matched_set = set(edge_pairs)
    eloftr_model = resolve_eloftr_model()
    weak_pairs = []
    if args.matcher == "eloftr" and eloftr_model is not None:
        weak_pairs = [p for p in cand_pairs if p not in matched_set]
    elif args.matcher == "hybrid" and eloftr_model is not None:
        weak_pairs = [p for p in cand_pairs if p not in matched_set and (deg[p[0]] <= 1 or deg[p[1]] <= 1)]
    if weak_pairs:
        try:
            import onnxruntime as ort
            sess = ort.InferenceSession(str(eloftr_model), providers=list(compute_backend.ort_providers))
            for i, j in weak_pairs[:24]:
                ui_e = wallis_cache_mem[i] if wallis_cache_mem else None
                uj_e = wallis_cache_mem[j] if wallis_cache_mem else None
                if ui_e is None:
                    r_tmp = get_raw_frame(i)
                    fin_t = np.isfinite(r_tmp) & (r_tmp > NODATA + 1.0)
                    if not fin_t.any():
                        continue
                    p2, p98 = np.percentile(r_tmp[fin_t], [2, 98])
                    rc = r_tmp if fin_t.all() else np.where(fin_t, r_tmp, float(p2))
                    ui_e = apply_wallis_filter(np.clip((rc - p2) / max(float(p98 - p2), 1e-3) * 255.0, 0.0, 255.0).astype(np.float32))
                if uj_e is None:
                    r_tmp = get_raw_frame(j)
                    fin_t = np.isfinite(r_tmp) & (r_tmp > NODATA + 1.0)
                    if not fin_t.any():
                        continue
                    p2, p98 = np.percentile(r_tmp[fin_t], [2, 98])
                    rc = r_tmp if fin_t.all() else np.where(fin_t, r_tmp, float(p2))
                    uj_e = apply_wallis_filter(np.clip((rc - p2) / max(float(p98 - p2), 1e-3) * 255.0, 0.0, 255.0).astype(np.float32))
                mk0, mk1 = match_pair_eloftr(sess, ui_e, uj_e, max_matches=128)
                if len(mk0) < 12:
                    continue
                pi = undistort_norm_np(mk0, cx, cy, fx, fy, bc)
                pj = undistort_norm_np(mk1, cx, cy, fx, fy, bc)
                wi_e, wi_n = _proj_norm_world(i, pi)
                wj_e, wj_n = _proj_norm_world(j, pj)
                gate = np.hypot(wi_e - wj_e, wi_n - wj_n) <= effective_gps_gate_m
                if int(gate.sum()) < 10:
                    continue
                pi, pj, ui_in, uj_in = pi[gate], pj[gate], mk0[gate], mk1[gate]
                homography_method = getattr(cv2, "USAC_MAGSAC", cv2.RANSAC)
                homography_threshold = 3.0 / max(1.0, 0.5 * (fx + fy))
                try:
                    M, inl = cv2.findHomography(
                        pi.astype(np.float32), pj.astype(np.float32),
                        method=homography_method, ransacReprojThreshold=homography_threshold,
                        maxIters=3000, confidence=0.999,
                    )
                except (cv2.error, TypeError):
                    M, inl = cv2.findHomography(
                        pi.astype(np.float32), pj.astype(np.float32),
                        method=cv2.RANSAC, ransacReprojThreshold=homography_threshold,
                        maxIters=3000, confidence=0.999,
                    )
                if M is None or inl is None or int(inl.sum()) < 12:
                    continue
                mask = inl.ravel() == 1
                if int(mask.sum()) < 12 or float(mask.mean()) < 0.12:
                    continue
                pi_in, pj_in, ui_in, uj_in = pi[mask], pj[mask], ui_in[mask], uj_in[mask]
                h_pred = cv2.perspectiveTransform(pi_in.reshape(-1, 1, 2).astype(np.float32), M).reshape(-1, 2)
                h_err_px = np.hypot((h_pred[:, 0] - pj_in[:, 0]) * fx, (h_pred[:, 1] - pj_in[:, 1]) * fy)
                if float(np.median(h_err_px)) > 2.5 or float(np.percentile(h_err_px, 90)) > 5.0:
                    continue
                wi_e, wi_n = _proj_norm_world(i, pi_in)
                wj_e, wj_n = _proj_norm_world(j, pj_in)
                de_m, dn_m = float(np.median(wi_e - wj_e)), float(np.median(wi_n - wj_n))
                mad = float(np.median(np.hypot((wi_e - wj_e) - de_m, (wi_n - wj_n) - dn_m)))
                if (
                    detect_periodic_shift_risk(wi_e - wj_e, wi_n - wj_n) or
                    mad > pair_mad_limit_m or math.hypot(de_m, dn_m) > effective_gps_gate_m
                ):
                    continue
                ri, rj = get_raw_frame(i), get_raw_frame(j)
                ti_vals = ri[np.clip(np.round(ui_in[:, 1]).astype(np.int32), 0, fh - 1), np.clip(np.round(ui_in[:, 0]).astype(np.int32), 0, fw - 1)]
                tj_vals = rj[np.clip(np.round(uj_in[:, 1]).astype(np.int32), 0, fh - 1), np.clip(np.round(uj_in[:, 0]).astype(np.int32), 0, fw - 1)]
                sample_idx = spatially_distributed_indices(
                    ui_in, np.zeros(len(ui_in), dtype=np.float64),
                    max_points=max(4, int(args.ties_per_pair))
                )
                for p1, p2 in zip(pi_in[sample_idx], pj_in[sample_idx]):
                    tie_i_l.append(i)
                    tie_j_l.append(j)
                    tie_pi_l.append(p1)
                    tie_pj_l.append(p2)
                t_ok = np.isfinite(ti_vals) & np.isfinite(tj_vals) & (ti_vals > NODATA + 1.0) & (tj_vals > NODATA + 1.0)
                tdiff_l.append(np.abs(ti_vals[t_ok] - tj_vals[t_ok]) if t_ok.any() else np.zeros(0, dtype=np.float32))
                ti_s = ti_vals[sample_idx].astype(np.float64)
                tj_s = tj_vals[sample_idx].astype(np.float64)
                ts_ok = np.isfinite(ti_s) & np.isfinite(tj_s) & (ti_s > NODATA + 1.0) & (tj_s > NODATA + 1.0)
                tsigned_l.append(np.where(ts_ok, ti_s - tj_s, 0.0))
                edge_pairs.append((i, j))
                pair_spatial_stats.append(evaluate_pair_spatial_distribution(ui_in, fw, fh))
                deg[i] += 1
                deg[j] += 1
                eloftr_fallback_pairs += 1
        except Exception as exc:
            print(f"      [warn] eLoFTR fallback skipped: {exc}", flush=True)

    num_comps = count_connected_components(n, edge_pairs)
    bridge_candidates = suggest_bridge_pairs(np.column_stack([le, ln]), edge_pairs) if num_comps > 1 else []
    if pair_spatial_stats:
        well_dist_cnt = sum(1 for s in pair_spatial_stats if s["well_distributed"])
        spatial_distribution_summary = {
            "pairs_evaluated": len(pair_spatial_stats),
            "well_distributed_pairs": well_dist_cnt,
            "low_distribution_pairs": len(pair_spatial_stats) - well_dist_cnt,
            "mean_quadrants_covered": round(sum(s["quadrants_covered"] for s in pair_spatial_stats) / len(pair_spatial_stats), 2),
            "mean_grid_cells_covered": round(sum(s["grid_cells_covered"] for s in pair_spatial_stats) / len(pair_spatial_stats), 2),
            "min_collinearity_ratio": round(min(s["collinearity_ratio"] for s in pair_spatial_stats), 4),
        }
    else:
        spatial_distribution_summary = {
            "pairs_evaluated": 0, "well_distributed_pairs": 0, "low_distribution_pairs": 0,
            "mean_quadrants_covered": 0.0, "mean_grid_cells_covered": 0.0, "min_collinearity_ratio": 0.0,
        }
    tie_i = np.array(tie_i_l, dtype=np.int32)
    tie_j = np.array(tie_j_l, dtype=np.int32)
    tie_pi = np.array(tie_pi_l, dtype=np.float64) if tie_pi_l else np.zeros((0, 2))
    tie_pj = np.array(tie_pj_l, dtype=np.float64) if tie_pj_l else np.zeros((0, 2))
    all_tdiff = np.concatenate(tdiff_l) if tdiff_l else np.array([0.0], dtype=np.float32)
    all_tsigned = np.concatenate(tsigned_l) if tsigned_l else np.array([0.0], dtype=np.float64)
    timings["matching_s"] = round(time.time() - t3, 2)
    print(
        f"      Matched {len(tie_i)} ties across {len(edge_pairs)} pairs ({num_comps} comp, bridges={len(bridge_candidates)}, "
        f"well_dist={spatial_distribution_summary['well_distributed_pairs']}/{spatial_distribution_summary['pairs_evaluated']}, "
        f"eLoFTR fallback={eloftr_fallback_pairs}) in {timings['matching_s']}s\n"
        f"      Tie temp diff: med={np.median(all_tdiff):.2f}°C, p90={np.percentile(all_tdiff, 90):.2f}°C, max={all_tdiff.max():.2f}°C",
        flush=True,
    )

    # Optional external georeferenced DEM/DSM (§4.1) & surveyed GCP/checkpoint CSV (§4.8)
    ext_dem = None
    ext_dem_info: dict = {"requested": False, "path": None, "status": "not_provided"}
    ext_dem_base_m = 0.0
    if args.dem and str(args.dem).strip():
        dem_p = Path(args.dem)
        ext_dem = load_external_dem(dem_p, epsg)
        ext_dem_base_m = float(ext_dem["datum_median_m"])
        ext_dem_info = {
            "requested": True, "path": str(dem_p), "status": "active",
            "crs": ext_dem["crs"], "epsg": ext_dem["epsg"],
            "width": ext_dem["width"], "height": ext_dem["height"],
            "datum_median_m": round(ext_dem_base_m, 3),
        }
        print(f"      External DEM loaded: {dem_p.name} ({ext_dem['crs']}, {ext_dem['width']}x{ext_dem['height']}, base={ext_dem_base_m:.2f} m)", flush=True)

    gcp_records: list[dict] = []
    gcp_info: dict = {"requested": False, "path": None, "total_records": 0, "withheld_checkpoints": 0, "evaluation": None}
    if args.gcps and str(args.gcps).strip():
        gcp_p = Path(args.gcps)
        gcp_records = load_gcps_csv(gcp_p)
        gcp_info = {
            "requested": True, "path": str(gcp_p),
            "total_records": len(gcp_records),
            "withheld_checkpoints": sum(1 for g in gcp_records if g["is_checkpoint"]),
            "evaluation": None,
        }
        print(f"      GCP CSV loaded: {len(gcp_records)} point(s) ({gcp_info['withheld_checkpoints']} withheld checkpoint(s))", flush=True)

    # 4. Sparse 3-DOF Pose Graph + global scale + baro drift + shared pitch/roll boresight BA
    #    (Stage 1: flat z=0 + prune, Stage 2: refine flat, Stage 3: surface-coupled against sparse 3D heights)
    t4 = time.time()
    idx_sg, idx_dalt, idx_pb, idx_rb = 3 * n, 3 * n + 1, 3 * n + 2, 3 * n + 3
    n_params = 3 * n + 4
    init_pb_rad = float(np.clip(math.radians(float(learned_profile.get("pitch_bias_deg", 0.0))), math.radians(-6.0), math.radians(6.0))) if learned_profile else 0.0
    init_rb_rad = float(np.clip(math.radians(float(learned_profile.get("roll_bias_deg", 0.0))), math.radians(-6.0), math.radians(6.0))) if learned_profile else 0.0
    u_time = (np.arange(n, dtype=np.float64) - 0.5 * (n - 1)) / max(n - 1, 1)

    x0 = np.zeros(n_params, dtype=np.float64)
    yaw_rad = np.radians(yaw)
    pitch_nadir_rad = np.radians(pitch + 90.0)
    roll_rad = np.radians(roll)
    for i in range(n):
        x0[3 * i : 3 * i + 3] = [le[i], ln[i], yaw_rad[i]]
    x0[idx_sg] = 1.0
    x0[idx_dalt] = 0.0
    x0[idx_pb] = init_pb_rad
    x0[idx_rb] = init_rb_rad

    # Trust the telemetry enough to prevent tie-point overfit, while allowing a
    # smooth correction where the image network provides stronger local evidence.
    # Coarse GPS anchors: image ties refine the track, while the local correction
    # smoothness and adaptive trust region prevent it from bending between frames.
    w_pos_f = np.where(near_turn | (deg <= 3), 1.20, 0.65)
    w_yaw_f = np.where(near_turn | (deg <= 3), 4.0, 2.5)
    w_scale_global = 12.0
    w_alt_drift = 18.0
    w_boresight = 24.0
    seq_prev = np.array([i - 1 for i in range(1, n) if not is_turnaround[i] and not is_turnaround[i - 1]], dtype=np.int32)
    seq_curr = seq_prev + 1
    # Smooth only the *corrections relative to the source trajectory*. This preserves
    # genuine curved flight paths while suppressing frame-to-frame pose bending. near_turn
    # is derived from the current dataset's telemetry; no line count or frames-per-line
    # assumptions are made, and constraints never bridge detected turnarounds.
    smooth_triplets = np.asarray(
        [(i - 1, i, i + 1) for i in range(1, n - 1)
         if not (near_turn[i - 1] or near_turn[i] or near_turn[i + 1])],
        dtype=np.int32,
    ).reshape(-1, 3)
    w_yaw_smooth = 6.0
    w_xy_curve_smooth = 10.0
    w_xy_rate_smooth = 0.45

    def _robust_sigma(values: np.ndarray) -> float:
        values = np.asarray(values, dtype=np.float64)
        if values.size == 0:
            return float("nan")
        med = float(np.median(values))
        return float(1.4826 * np.median(np.abs(values - med)))

    if len(smooth_triplets) >= 20:
        tri_a, tri_b, tri_c = smooth_triplets.T
        d2_gps_e = le[tri_a] - 2.0 * le[tri_b] + le[tri_c]
        d2_gps_n = ln[tri_a] - 2.0 * ln[tri_b] + ln[tri_c]
        gps_sigma_e = _robust_sigma(d2_gps_e) / math.sqrt(6.0)
        gps_sigma_n = _robust_sigma(d2_gps_n) / math.sqrt(6.0)
        gps_sigma_xy = float(math.hypot(gps_sigma_e, gps_sigma_n))
        d2_heading = np.arctan2(
            np.sin(yaw_rad[tri_a] - 2.0 * yaw_rad[tri_b] + yaw_rad[tri_c]),
            np.cos(yaw_rad[tri_a] - 2.0 * yaw_rad[tri_b] + yaw_rad[tri_c]),
        )
        heading_sigma_deg = math.degrees(_robust_sigma(d2_heading) / math.sqrt(6.0))
    else:
        gps_sigma_xy, heading_sigma_deg = 0.75, 0.5
    median_agl_m = max(1.0, float(np.median(np.abs(alt))))
    # Estimate the image's ground-footprint diagonal from this run's calibrated /
    # nominal intrinsics. This scales the correction trust region across sensor sizes,
    # lens FOVs and flight altitudes rather than using an M17-specific metre limit.
    camera_footprint_diagonal_m = 2.0 * median_agl_m * math.hypot(
        fw / (2.0 * max(float(fx), 1.0)), fh / (2.0 * max(float(fy), 1.0))
    )
    position_limit_ceiling_m = max(1.5, min(8.0, 0.12 * median_agl_m))
    max_position_adjustment_m = float(np.clip(
        max(0.03 * camera_footprint_diagonal_m, 0.35 + 3.0 * gps_sigma_xy),
        0.75, position_limit_ceiling_m,
    ))
    max_yaw_adjustment_deg = float(np.clip(0.50 + 3.0 * heading_sigma_deg, 2.0, 5.0))
    d_gps_yaw = np.arctan2(
        np.sin(yaw_rad[seq_curr] - yaw_rad[seq_prev]),
        np.cos(yaw_rad[seq_curr] - yaw_rad[seq_prev]),
    ) if len(seq_prev) > 0 else np.zeros(0, dtype=np.float64)

    def project_enu(params, idx, pts, z_ground=None):
        """Vectorized exact match to `build_r_c2w(yaw, pitch+pb, roll+rb)` used by the renderer."""
        dp = pitch_nadir_rad[idx] + params[idx_pb]
        dr = roll_rad[idx] + params[idx_rb]
        cp, sp = np.cos(dp), np.sin(dp)
        cr, sr = np.cos(dr), np.sin(dr)
        rx, ry = pts[:, 0], pts[:, 1]
        x1 = rx
        y1 = ry * cp - sp
        z1 = ry * sp + cp
        x2 = x1 * cr + z1 * sr
        y2 = y1
        z2 = -x1 * sr + z1 * cr
        e2, n2, u2 = x2, -y2, -z2
        yaw_i = params[3 * idx + 2]
        cy, sy = np.cos(yaw_i), np.sin(yaw_i)
        de = cy * e2 + sy * n2
        dn = -sy * e2 + cy * n2
        z_cam = alt[idx] * (params[idx_sg] + params[idx_dalt] * u_time[idx])
        zg = 0.0 if z_ground is None else z_ground
        t = (zg - z_cam) / np.minimum(u2, -1e-4)
        return params[3 * idx] + de * t, params[3 * idx + 1] + dn * t

    def solve_ba(ti: np.ndarray, tj: np.ndarray, tpi: np.ndarray, tpj: np.ndarray, init: np.ndarray,
                 z_ground=None, max_nfev: int = 30):
        def residuals(params):
            e1, n1 = project_enu(params, ti, tpi, z_ground=z_ground)
            e2, n2 = project_enu(params, tj, tpj, z_ground=z_ground)
            r_tie = np.empty(2 * len(ti), dtype=np.float64)
            r_tie[0::2] = e1 - e2
            r_tie[1::2] = n1 - n2
            r_pe = w_pos_f * (params[0 : 3 * n : 3] - le)
            r_pn = w_pos_f * (params[1 : 3 * n : 3] - ln)
            dy = params[2 : 3 * n : 3] - yaw_rad
            r_yw = w_yaw_f * np.arctan2(np.sin(dy), np.cos(dy))
            r_glob = np.array([
                w_scale_global * (params[idx_sg] - 1.0),
                w_alt_drift * params[idx_dalt],
                w_boresight * (params[idx_pb] - init_pb_rad),
                w_boresight * (params[idx_rb] - init_rb_rad),
            ], dtype=np.float64)
            if len(seq_prev) > 0:
                dy_s = params[3 * seq_curr + 2] - params[3 * seq_prev + 2]
                d_opt = np.arctan2(np.sin(dy_s), np.cos(dy_s))
                r_ys = w_yaw_smooth * np.arctan2(np.sin(d_opt - d_gps_yaw), np.cos(d_opt - d_gps_yaw))
            else:
                r_ys = np.zeros(0, dtype=np.float64)

            # Second-difference regularisation acts on pose corrections, not the
            # GPS path itself; adjacent-difference regularisation limits slow drift.
            corr_e = params[0 : 3 * n : 3] - le
            corr_n = params[1 : 3 * n : 3] - ln
            tri_a, tri_b, tri_c = smooth_triplets.T if len(smooth_triplets) else (np.zeros(0, dtype=np.int32),) * 3
            r_es = w_xy_curve_smooth * (corr_e[tri_a] - 2.0 * corr_e[tri_b] + corr_e[tri_c])
            r_ns = w_xy_curve_smooth * (corr_n[tri_a] - 2.0 * corr_n[tri_b] + corr_n[tri_c])
            r_erate = w_xy_rate_smooth * (corr_e[seq_curr] - corr_e[seq_prev])
            r_nrate = w_xy_rate_smooth * (corr_n[seq_curr] - corr_n[seq_prev])
            return np.concatenate([r_tie, r_pe, r_pn, r_yw, r_glob, r_ys, r_es, r_ns, r_erate, r_nrate])

        m_tie = 2 * len(ti)
        m_ys = len(seq_prev)
        m_trip = len(smooth_triplets)
        sp = lil_matrix((m_tie + 3 * n + 4 + m_ys + 2 * m_trip + 2 * m_ys, n_params), dtype=np.int8)
        rows_idx = np.arange(len(ti))
        for k in range(3):
            sp[2 * rows_idx, 3 * ti + k] = 1
            sp[2 * rows_idx + 1, 3 * ti + k] = 1
            sp[2 * rows_idx, 3 * tj + k] = 1
            sp[2 * rows_idx + 1, 3 * tj + k] = 1
        sp[0:m_tie, idx_sg:n_params] = 1
        for i in range(n):
            sp[m_tie + i, 3 * i] = 1
            sp[m_tie + n + i, 3 * i + 1] = 1
            sp[m_tie + 2 * n + i, 3 * i + 2] = 1
        for k_g in range(4):
            sp[m_tie + 3 * n + k_g, idx_sg + k_g] = 1
        base_ys = m_tie + 3 * n + 4
        for k_s in range(m_ys):
            sp[base_ys + k_s, 3 * seq_prev[k_s] + 2] = 1
            sp[base_ys + k_s, 3 * seq_curr[k_s] + 2] = 1
        base_xy_curve = base_ys + m_ys
        for k_s, (a, b, c) in enumerate(smooth_triplets):
            sp[base_xy_curve + k_s, 3 * a] = 1
            sp[base_xy_curve + k_s, 3 * b] = 1
            sp[base_xy_curve + k_s, 3 * c] = 1
            sp[base_xy_curve + m_trip + k_s, 3 * a + 1] = 1
            sp[base_xy_curve + m_trip + k_s, 3 * b + 1] = 1
            sp[base_xy_curve + m_trip + k_s, 3 * c + 1] = 1
        base_xy_rate = base_xy_curve + 2 * m_trip
        for k_s in range(m_ys):
            sp[base_xy_rate + k_s, 3 * seq_prev[k_s]] = 1
            sp[base_xy_rate + k_s, 3 * seq_curr[k_s]] = 1
            sp[base_xy_rate + m_ys + k_s, 3 * seq_prev[k_s] + 1] = 1
            sp[base_xy_rate + m_ys + k_s, 3 * seq_curr[k_s] + 1] = 1
        lb = np.full(n_params, -np.inf)
        ub = np.full(n_params, np.inf)
        lb[0 : 3 * n : 3] = le - max_position_adjustment_m
        ub[0 : 3 * n : 3] = le + max_position_adjustment_m
        lb[1 : 3 * n : 3] = ln - max_position_adjustment_m
        ub[1 : 3 * n : 3] = ln + max_position_adjustment_m
        yaw_adjustment_rad = math.radians(max_yaw_adjustment_deg)
        lb[2 : 3 * n : 3] = yaw_rad - yaw_adjustment_rad
        ub[2 : 3 * n : 3] = yaw_rad + yaw_adjustment_rad
        lb[idx_sg], ub[idx_sg] = 0.88, 1.15
        lb[idx_dalt], ub[idx_dalt] = -0.12, 0.12
        lb[idx_pb], ub[idx_pb] = math.radians(-6.0), math.radians(6.0)
        lb[idx_rb], ub[idx_rb] = math.radians(-6.0), math.radians(6.0)
        res = least_squares(residuals, init, bounds=(lb, ub), jac_sparsity=sp, loss="soft_l1", f_scale=0.12, ftol=1e-4, xtol=1e-4, max_nfev=max_nfev)
        rf = residuals(res.x)[:m_tie]
        return res.x, np.hypot(rf[0::2], rf[1::2])

    def _unpack_poses(sol):
        sg_ = float(sol[idx_sg])
        da_ = float(sol[idx_dalt])
        pb_deg_ = float(math.degrees(sol[idx_pb]))
        rb_deg_ = float(math.degrees(sol[idx_rb]))
        alt_eff_ = alt * (sg_ + da_ * u_time)
        cnt_ = np.column_stack([sol[0 : 3 * n : 3], sol[1 : 3 * n : 3], alt_eff_])
        yw_ = np.degrees(sol[2 : 3 * n : 3])
        pt_ = pitch + pb_deg_
        rl_ = roll + rb_deg_
        mats_ = [build_r_c2w(yw_[i], pt_[i], rl_[i]) for i in range(n)]
        return sg_, da_, pb_deg_, rb_deg_, cnt_, yw_, pt_, rl_, mats_

    opt3 = x0.copy()
    err0 = np.array([], dtype=np.float64)
    err1 = np.array([], dtype=np.float64)
    pruned_ties = 0
    surface_coupled_ba = False
    ba_6dof_used = False
    colmap_poses_imported = 0
    ba_tie_i, ba_tie_j = tie_i, tie_j
    ba_tie_pi, ba_tie_pj = tie_pi, tie_pj
    if args.geometry_backend == "colmap":
        colmap_path = Path(args.colmap_dir) if args.colmap_dir else None
        if colmap_path is None or not (colmap_path / "cameras.txt").exists() or not (colmap_path / "images.txt").exists():
            raise SystemExit("COLMAP backend requested (--geometry-backend colmap) but --colmap-dir is missing cameras.txt or images.txt.")
        try:
            from .sfm_backend import parse_colmap_cameras_txt, parse_colmap_images_txt
        except ImportError:
            from sfm_backend import parse_colmap_cameras_txt, parse_colmap_images_txt
        cm_cams = parse_colmap_cameras_txt(colmap_path / "cameras.txt")
        cm_imgs = parse_colmap_images_txt(colmap_path / "images.txt")
        centers = np.column_stack([le, ln, alt])
        yaws_opt, pitch_opt, roll_opt = yaw.copy(), pitch.copy(), roll.copy()
        r_c2ws = [build_r_c2w(yaws_opt[i], pitch_opt[i], roll_opt[i]) for i in range(n)]
        for idx_c, r_c in enumerate(rows):
            cp = cm_imgs.get(r_c["FileName"])
            if cp is None:
                continue
            r_w2c = cp.rotation_w2c()
            r_c2ws[idx_c] = r_w2c.T
            c_w = cp.camera_center_world()
            centers[idx_c] = c_w
            colmap_poses_imported += 1
        if colmap_poses_imported == 0:
            raise SystemExit(f"COLMAP images.txt contained zero matching frame names from {input_dir}.")
        global_scale, altitude_drift_frac, pitch_boresight_deg, roll_boresight_deg = 1.0, 0.0, 0.0, 0.0
        print(f"[4/6] Imported {colmap_poses_imported}/{n} calibrated 6-DOF poses from COLMAP ({len(cm_cams)} camera model(s)).", flush=True)
    else:
        if len(tie_i) >= 10:
            print(f"[4/6] Running BA ({args.ba_mode} mode + scale + baro drift + pitch/roll boresight)…", flush=True)
            e0_i, n0_i = project_enu(x0, tie_i, tie_pi)
            e0_j, n0_j = project_enu(x0, tie_j, tie_pj)
            err0 = np.hypot(e0_i - e0_j, n0_i - n0_j)
            opt1, e1 = solve_ba(tie_i, tie_j, tie_pi, tie_pj, x0)
            keep = e1 <= max(0.35, 3.5 * float(np.median(e1)))
            pruned_ties = int((~keep).sum())
            if int(keep.sum()) >= 10:
                ba_tie_i, ba_tie_j = tie_i[keep], tie_j[keep]
                ba_tie_pi, ba_tie_pj = tie_pi[keep], tie_pj[keep]
                opt3, err1 = solve_ba(ba_tie_i, ba_tie_j, ba_tie_pi, ba_tie_pj, opt1)
            else:
                opt3, err1 = opt1, e1
        else:
            print(f"[warn] Only {len(tie_i)} tie point(s) (< 10); skipping BA — alignment error not measured.", flush=True)  # no false accuracy
        global_scale, altitude_drift_frac, pitch_boresight_deg, roll_boresight_deg, centers, yaws_opt, pitch_opt, roll_opt, r_c2ws = _unpack_poses(opt3)
        base_ba_median = float(np.median(err1)) if len(err1) else float("inf")
        base_ba_p90 = float(np.percentile(err1, 90)) if len(err1) else float("inf")
        auto_needs_6dof = (
            args.ba_mode == "auto" and len(ba_tie_i) >= 10 and
            np.isfinite(base_ba_p90) and base_ba_p90 > max(0.10, 1.5 * args.gsd)
        )
        run_6dof = args.ba_mode == "6dof" or auto_needs_6dof
        if run_6dof and len(ba_tie_i) >= 10:
            print(
                f"      6-DOF refinement requested (mode={args.ba_mode}, "
                f"3-DOF p90={base_ba_p90:.3f} m).",
                flush=True,
            )
            res6 = solve_6dof_bundle_adjustment(
                le, ln, alt, yaw, pitch, roll,
                ba_tie_i, ba_tie_j, ba_tie_pi, ba_tie_pj,
                near_turn, is_turnaround, deg,
                init_centers=centers, init_yaws_deg=yaws_opt,
                init_pitch_deg=pitch_opt, init_roll_deg=roll_opt,
                max_nfev=20, prune_outliers=False,
                max_position_adjustment_m=max_position_adjustment_m,
                max_yaw_adjustment_deg=max_yaw_adjustment_deg,
            )
            candidate6 = np.asarray(res6["err1"], dtype=np.float64)
            candidate6_median = float(np.median(candidate6)) if len(candidate6) else float("inf")
            candidate6_p90 = float(np.percentile(candidate6, 90)) if len(candidate6) else float("inf")
            finite6 = len(candidate6) == len(ba_tie_i) and np.isfinite(candidate6).all()
            # Reject a lower median obtained by damaging the long tail. The 6-DOF
            # result is accepted only when both robust median and p90 remain bounded
            # and at least one improves materially.
            median_bounded = candidate6_median <= max(base_ba_median * 1.05, base_ba_median + 0.01)
            p90_bounded = candidate6_p90 <= max(base_ba_p90 * 1.08, base_ba_p90 + 0.02)
            materially_better = (
                candidate6_median < base_ba_median * 0.99 or
                candidate6_p90 < base_ba_p90 * 0.95
            )
            if finite6 and median_bounded and p90_bounded and materially_better:
                centers = res6["centers"]
                yaws_opt, pitch_opt, roll_opt = res6["yaws_deg"], res6["pitch_deg"], res6["roll_deg"]
                r_c2ws = [build_r_c2w(yaws_opt[i], pitch_opt[i], roll_opt[i]) for i in range(n)]
                err1 = candidate6
                ba_6dof_used = True
                print(
                    f"      Accepted per-frame 6-DOF BA ({res6['nfev']} evals): "
                    f"med={candidate6_median*100:.2f} cm, p90={candidate6_p90*100:.2f} cm.",
                    flush=True,
                )
            else:
                print(
                    f"      Rejected 6-DOF update; retained 3-DOF solution "
                    f"(candidate med={candidate6_median*100:.2f} cm, "
                    f"p90={candidate6_p90*100:.2f} cm).",
                    flush=True,
                )

    # Reuse accepted ties/solved poses for external DEM or sparse 3D surface; then run Stage-3 surface-coupled BA refinement.
    t_surface = time.time()
    sparse_surface = None
    surface_diagnostics = {"requested": "external-dem" if ext_dem is not None else args.surface_model,
                           "candidate_ties": int(len(tie_i)), "sampled_ties": 0,
                           "accepted_points": 0, "observed_cells": 0, "supported_cells": 0}
    def _project_current_poses_enu(idx, pts):
        if ba_6dof_used:
            p6 = np.empty(6 * n, dtype=np.float64)
            p6[0::6] = centers[:, 0]
            p6[1::6] = centers[:, 1]
            p6[2::6] = centers[:, 2]
            p6[3::6] = np.radians(yaws_opt)
            p6[4::6] = np.radians(pitch_opt)
            p6[5::6] = np.radians(roll_opt)
            return _project_6dof_np(p6, idx, pts)
        return project_enu(opt3, idx, pts)

    # Metashape-style confidence-gated shared-camera self-calibration.
    self_calibration_info = {"attempted": False, "accepted": False, "status": "not_requested"}
    if args.self_calibration and args.geometry_backend != "colmap" and dewarp_cal is None and len(tie_i) >= 500 and args.ba_mode != "3dof":
        self_calibration_info = estimate_shared_camera_calibration(
            tie_i, tie_j, tie_pi, tie_pj, fx=fx, fy=fy, cx=cx, cy=cy, coeffs=bc,
            centers=centers, yaws_deg=yaws_opt, pitch_deg=pitch_opt, roll_deg=roll_opt,
            image_width=fw, image_height=fh,
            observability_pitch_deg=pitch, observability_roll_deg=roll)
        print("      Camera self-calibration: " + str(self_calibration_info.get("status")), flush=True)
        if self_calibration_info.get("accepted"):
            old_intrinsics = (fx, fy, cx, cy, bc)
            old_poses = (centers.copy(), yaws_opt.copy(), pitch_opt.copy(), roll_opt.copy(), list(r_c2ws))
            old_err = np.asarray(err1, dtype=np.float64).copy()
            old_ba_ties = (ba_tie_pi.copy(), ba_tie_pj.copy())
            old_all_ties = (tie_pi.copy(), tie_pj.copy())
            calibrated_pi = np.asarray(self_calibration_info.pop("tie_pi"), dtype=np.float64)
            calibrated_pj = np.asarray(self_calibration_info.pop("tie_pj"), dtype=np.float64)
            fx, fy = float(self_calibration_info["fx_px"]), float(self_calibration_info["fy_px"])
            cx, cy = float(self_calibration_info["cx_px"]), float(self_calibration_info["cy_px"])
            bc = BrownConradyCoeffs(**self_calibration_info["coeffs"])
            tie_pi, tie_pj = calibrated_pi, calibrated_pj
            if len(ba_tie_i) == len(tie_i):
                ba_tie_pi, ba_tie_pj = tie_pi, tie_pj
            else:
                ba_tie_pi, ba_tie_pj = tie_pi[keep], tie_pj[keep]
            res_cal = solve_6dof_bundle_adjustment(
                le, ln, alt, yaw, pitch, roll, ba_tie_i, ba_tie_j, ba_tie_pi, ba_tie_pj,
                near_turn, is_turnaround, deg, init_centers=centers, init_yaws_deg=yaws_opt,
                init_pitch_deg=pitch_opt, init_roll_deg=roll_opt, max_nfev=16, prune_outliers=False,
                max_position_adjustment_m=max_position_adjustment_m, max_yaw_adjustment_deg=max_yaw_adjustment_deg)
            new_err = np.asarray(res_cal["err1"], dtype=np.float64)
            new_med = float(np.median(new_err)) if len(new_err) else float("inf")
            new_p90 = float(np.percentile(new_err, 90)) if len(new_err) else float("inf")
            old_med = float(np.median(old_err)) if len(old_err) else float("inf")
            old_p90 = float(np.percentile(old_err, 90)) if len(old_err) else float("inf")
            if len(new_err) == len(ba_tie_i) and np.isfinite(new_err).all() and new_med <= max(old_med * 1.01, old_med + 0.005) and new_p90 <= max(old_p90 * 1.02, old_p90 + 0.01):
                centers = res_cal["centers"]
                yaws_opt, pitch_opt, roll_opt = res_cal["yaws_deg"], res_cal["pitch_deg"], res_cal["roll_deg"]
                r_c2ws = [build_r_c2w(yaws_opt[i], pitch_opt[i], roll_opt[i]) for i in range(n)]
                err1 = new_err
                ba_6dof_used = True
                fx_source += " + per-flight self-calibration"
                self_calibration_info.update({"pose_refinement_accepted": True, "pose_refinement_median_m": new_med, "pose_refinement_p90_m": new_p90})
            else:
                fx, fy, cx, cy, bc = old_intrinsics
                centers, yaws_opt, pitch_opt, roll_opt, r_c2ws = old_poses
                err1 = old_err
                ba_tie_pi, ba_tie_pj = old_ba_ties
                tie_pi, tie_pj = old_all_ties
                self_calibration_info.update({"accepted": False, "status": "pose_refinement_rejected", "pose_refinement_candidate_median_m": new_med, "pose_refinement_candidate_p90_m": new_p90})

    if ext_dem is not None:
        if args.geometry_backend != "colmap" and len(err1) > 0 and len(ba_tie_i) >= 10:
            em_i, nm_i = _project_current_poses_enu(ba_tie_i, ba_tie_pi)
            em_j, nm_j = _project_current_poses_enu(ba_tie_j, ba_tie_pj)
            z_tie, z_ok = sample_dem_height(ext_dem, orig_e + 0.5 * (em_i + em_j), orig_n + 0.5 * (nm_i + nm_j), zero_base_m=ext_dem_base_m)
            if z_ok.any():
                if ba_6dof_used:
                    res_s3 = solve_6dof_bundle_adjustment(
                        le, ln, alt, yaw, pitch, roll, ba_tie_i, ba_tie_j, ba_tie_pi, ba_tie_pj,
                        near_turn, is_turnaround, deg, z_ground=z_tie,
                        init_centers=centers, init_yaws_deg=yaws_opt, init_pitch_deg=pitch_opt, init_roll_deg=roll_opt,
                        max_nfev=14, prune_outliers=False,
                        max_position_adjustment_m=max_position_adjustment_m,
                        max_yaw_adjustment_deg=max_yaw_adjustment_deg,
                    )
                    if np.isfinite(res_s3["err1"]).all() and float(np.median(res_s3["err1"])) <= float(np.median(err1)) * 1.05:
                        centers, yaws_opt, pitch_opt, roll_opt = res_s3["centers"], res_s3["yaws_deg"], res_s3["pitch_deg"], res_s3["roll_deg"]
                        r_c2ws = [build_r_c2w(yaws_opt[i], pitch_opt[i], roll_opt[i]) for i in range(n)]
                        err1 = res_s3["err1"]
                        surface_coupled_ba = True
                else:
                    opt_s3, err_s3 = solve_ba(ba_tie_i, ba_tie_j, ba_tie_pi, ba_tie_pj, opt3, z_ground=z_tie, max_nfev=18)
                    if np.isfinite(err_s3).all() and float(np.median(err_s3)) <= float(np.median(err1)) * 1.05:
                        opt3, err1 = opt_s3, err_s3
                        surface_coupled_ba = True
                        global_scale, altitude_drift_frac, pitch_boresight_deg, roll_boresight_deg, centers, yaws_opt, pitch_opt, roll_opt, r_c2ws = _unpack_poses(opt3)
        surface_diagnostics.update({"status": "external_dem_active", "surface_coupled_ba": surface_coupled_ba,
                                    "external_dem_epsg": ext_dem["epsg"], "datum_median_m": round(ext_dem_base_m, 3)})
    elif args.surface_model == "sparse-3d" and len(ba_tie_i) >= 20:
        xyz_sparse, tri_diag = triangulate_tie_points(
            centers, r_c2ws, ba_tie_i, ba_tie_j, ba_tie_pi, ba_tie_pj,
            min_ray_angle_deg=args.surface_min_ray_angle_deg,
            max_ray_gap_m=args.surface_max_ray_gap_m, max_points=args.surface_max_ties,
        )
        surface_diagnostics.update(tri_diag)
        sparse_surface = build_sparse_height_grid(
            xyz_sparse, resolution_m=args.surface_resolution_m,
            support_radius_m=args.surface_support_radius_m,
        )
        if sparse_surface is not None:
            # Stage 3: re-solve poses against sampled surface heights so BA and renderer share one geometry.
            if args.geometry_backend != "colmap" and len(err1) > 0:
                em_i, nm_i = _project_current_poses_enu(ba_tie_i, ba_tie_pi)
                em_j, nm_j = _project_current_poses_enu(ba_tie_j, ba_tie_pj)
                z_tie = np.clip(sample_surface_height(sparse_surface, 0.5 * (em_i + em_j), 0.5 * (nm_i + nm_j)), -15.0, 15.0)
                if np.any(np.abs(z_tie) > 0.05):
                    updated_s3 = False
                    if ba_6dof_used:
                        res_s3 = solve_6dof_bundle_adjustment(
                            le, ln, alt, yaw, pitch, roll, ba_tie_i, ba_tie_j, ba_tie_pi, ba_tie_pj,
                            near_turn, is_turnaround, deg, z_ground=z_tie,
                            init_centers=centers, init_yaws_deg=yaws_opt, init_pitch_deg=pitch_opt, init_roll_deg=roll_opt,
                            max_nfev=14, prune_outliers=False,
                        max_position_adjustment_m=max_position_adjustment_m,
                        max_yaw_adjustment_deg=max_yaw_adjustment_deg,
                        )
                        if np.isfinite(res_s3["err1"]).all() and float(np.median(res_s3["err1"])) <= float(np.median(err1)) * 1.05:
                            centers, yaws_opt, pitch_opt, roll_opt = res_s3["centers"], res_s3["yaws_deg"], res_s3["pitch_deg"], res_s3["roll_deg"]
                            r_c2ws = [build_r_c2w(yaws_opt[i], pitch_opt[i], roll_opt[i]) for i in range(n)]
                            err1 = res_s3["err1"]
                            updated_s3 = True
                    else:
                        opt_s3, err_s3 = solve_ba(ba_tie_i, ba_tie_j, ba_tie_pi, ba_tie_pj, opt3, z_ground=z_tie, max_nfev=18)
                        if np.isfinite(err_s3).all() and float(np.median(err_s3)) <= float(np.median(err1)) * 1.05:
                            opt3, err1 = opt_s3, err_s3
                            global_scale, altitude_drift_frac, pitch_boresight_deg, roll_boresight_deg, centers, yaws_opt, pitch_opt, roll_opt, r_c2ws = _unpack_poses(opt3)
                            updated_s3 = True
                    if updated_s3:
                        surface_coupled_ba = True
                        xyz_sparse, tri_diag = triangulate_tie_points(
                            centers, r_c2ws, ba_tie_i, ba_tie_j, ba_tie_pi, ba_tie_pj,
                            min_ray_angle_deg=args.surface_min_ray_angle_deg,
                            max_ray_gap_m=args.surface_max_ray_gap_m, max_points=args.surface_max_ties,
                        )
                        rebuilt_surface = build_sparse_height_grid(
                            xyz_sparse, resolution_m=args.surface_resolution_m,
                            support_radius_m=args.surface_support_radius_m,
                        )
                        if rebuilt_surface is not None:
                            sparse_surface = rebuilt_surface
                            surface_diagnostics.update(tri_diag)
            surface_diagnostics.update({"status": "active", "observed_cells": sparse_surface["observed_cells"],
                                        "supported_cells": sparse_surface["supported_cells"],
                                        "surface_coupled_ba": surface_coupled_ba})
            print(f"      Sparse 3D surface: {len(xyz_sparse)}/{surface_diagnostics['sampled_ties']} "
                  f"triangulated ties, {sparse_surface['observed_cells']} observed cells, "
                  f"surface_coupled_ba={surface_coupled_ba} ({time.time() - t_surface:.2f}s)", flush=True)
        else:
            surface_diagnostics["status"] = "flat_fallback_insufficient_3d_support"
            print("      Sparse 3D surface: insufficient support; using flat fallback.", flush=True)
    else:
        surface_diagnostics["status"] = "flat_fallback_disabled_or_insufficient_ties"
    timings["surface3d_s"] = round(time.time() - t_surface, 2)
    if sparse_surface is not None:
        z_supported = sparse_surface["height_m"][sparse_surface["support"]]
        surface_diagnostics["height_min_m"] = round(float(np.min(z_supported)), 3) if len(z_supported) else None
        surface_diagnostics["height_median_m"] = round(float(np.median(z_supported)), 3) if len(z_supported) else None
        surface_diagnostics["height_max_m"] = round(float(np.max(z_supported)), 3) if len(z_supported) else None

    def _sample_elev_rel(east_rel, north_rel):
        if ext_dem is not None:
            zr, _ = sample_dem_height(ext_dem, orig_e + east_rel, orig_n + north_rel, zero_base_m=ext_dem_base_m)
            return zr
        return sample_surface_height(sparse_surface, east_rel, north_rel)

    # Evaluate withheld GCP checkpoints strictly after pose optimization (§4.8, §8.7)
    if gcp_records:
        file_to_idx = {r["FileName"]: idx_f for idx_f, r in enumerate(rows)}
        pred_en_by_id: dict[str, tuple[float, float]] = {}
        for gcp in gcp_records:
            if not gcp.get("is_checkpoint"):
                continue
            fname = gcp.get("frame_name")
            if fname and fname in file_to_idx and gcp.get("u") is not None and gcp.get("v") is not None:
                fi_g = file_to_idx[fname]
                kn_g = undistort_norm_np(np.array([[gcp["u"], gcp["v"]]], dtype=np.float64), cx, cy, fx, fy, bc)
                ray_g = np.array([kn_g[0, 0], kn_g[0, 1], 1.0], dtype=np.float64) @ r_c2ws[fi_g].T
                if abs(ray_g[2]) > 1e-6:
                    t_g = -float(centers[fi_g, 2]) / float(ray_g[2])
                    for _ in range(3):
                        eg = float(centers[fi_g, 0]) + t_g * float(ray_g[0])
                        ng = float(centers[fi_g, 1]) + t_g * float(ray_g[1])
                        zg = float(np.asarray(_sample_elev_rel(eg, ng)).reshape(-1)[0])
                        t_g = (zg - float(centers[fi_g, 2])) / float(ray_g[2])
                    pred_en_by_id[gcp["id"]] = (
                        orig_e + float(centers[fi_g, 0]) + t_g * float(ray_g[0]),
                        orig_n + float(centers[fi_g, 1]) + t_g * float(ray_g[1]),
                    )
        gcp_info["evaluation"] = evaluate_checkpoints_rmse(gcp_records, pred_en_by_id, epsg)

    gps_shift = np.hypot(centers[:, 0] - le, centers[:, 1] - ln)
    # Capture row/frame diagnostics from the final poses used by rendering.
    tie_incidence = np.bincount(np.concatenate([ba_tie_i, ba_tie_j]), minlength=n) if len(ba_tie_i) else np.zeros(n, dtype=np.int64)
    report_frame_records = []
    for frame_idx, row in enumerate(rows):
        report_frame_records.append({
            "frame_index": frame_idx, "file_name": row["FileName"],
            "decoded_content_sha256_prefix": Path(raw_paths[row["SourceFile"]]).name.split("_", 1)[0],
            "latitude": row.get("GPSLatitude"), "longitude": row.get("GPSLongitude"),
            "relative_altitude_m": row.get("RelativeAltitude"),
            "gps_easting_m": float(orig_e + le[frame_idx]),
            "gps_northing_m": float(orig_n + ln[frame_idx]),
            "optimized_easting_m": float(orig_e + centers[frame_idx, 0]),
            "optimized_northing_m": float(orig_n + centers[frame_idx, 1]),
            "optimized_altitude_m": float(centers[frame_idx, 2]),
            "yaw_deg": float(yaw[frame_idx]), "optimized_yaw_deg": float(yaws_opt[frame_idx]),
            "pitch_deg": float(pitch[frame_idx]), "optimized_pitch_deg": float(pitch_opt[frame_idx]),
            "roll_deg": float(roll[frame_idx]), "optimized_roll_deg": float(roll_opt[frame_idx]),
            "gps_shift_m": float(gps_shift[frame_idx]),
            "keypoint_count": int(len(kps_px[frame_idx])) if kps_px[frame_idx] is not None else 0,
            "matched_pair_degree": int(deg[frame_idx]),
            "accepted_tie_count": int(tie_incidence[frame_idx]),
            "rendered": bool(not (bool((~near_turn).any()) and near_turn[frame_idx])),
        })
    # Feature descriptors/keypoint arrays are no longer needed after their counts
    # have been copied into the report rows. Release them before raster rendering.
    descs.clear()
    kps_norm.clear()
    kps_px.clear()
    del descs, kps_norm, kps_px
    gc.collect()

    residual_for_ties = err1 if len(err1) == len(ba_tie_i) else np.array([], dtype=np.float64)
    report_tie_records = []
    if len(ba_tie_i):
        pair_keys = sorted(set(zip(ba_tie_i.tolist(), ba_tie_j.tolist())))
        for frame_i, frame_j in pair_keys:
            mask_pair = (ba_tie_i == frame_i) & (ba_tie_j == frame_j)
            pair_residual = residual_for_ties[mask_pair] if len(residual_for_ties) == len(ba_tie_i) else np.array([])
            report_tie_records.append({
                "frame_i": int(frame_i), "file_i": rows[int(frame_i)]["FileName"],
                "frame_j": int(frame_j), "file_j": rows[int(frame_j)]["FileName"],
                "accepted_ties": int(mask_pair.sum()),
                "residual_median_cm": round(float(np.median(pair_residual) * 100), 3) if len(pair_residual) else None,
                "residual_p90_cm": round(float(np.percentile(pair_residual, 90) * 100), 3) if len(pair_residual) else None,
                "residual_max_cm": round(float(np.max(pair_residual) * 100), 3) if len(pair_residual) else None,
            })

    timings["bundle_adjust_s"] = round(time.time() - t4, 2)
    if len(err1) > 0:
        print(
            f"      Before: med={np.median(err0)*100:.2f} cm | After: med={np.median(err1)*100:.2f} cm, "
            f"p90={np.percentile(err1, 90)*100:.2f} cm, p99={np.percentile(err1, 99)*100:.2f} cm "
            f"(scale={global_scale:.4f}, alt_drift={altitude_drift_frac:+.4f}, "
            f"boresight=p{pitch_boresight_deg:+.2f}°/r{roll_boresight_deg:+.2f}°, "
            f"pruned={pruned_ties}, {timings['bundle_adjust_s']}s)",
            flush=True,
        )

    # Optional zero-mean per-frame thermal offset solver (never alters uncorrected output)
    frame_offsets = np.zeros(n, dtype=np.float32)
    tie_temp_post_med = None
    tie_temp_post_p90 = None
    if args.correct_offsets and len(tie_i) >= 10:
        m_o = len(tie_i)
        dt_vec = all_tsigned[:m_o]
        # Reject extreme edge/glare thermal outliers before solving per-frame offsets
        keep_o = np.abs(dt_vec) <= max(2.0, 2.5 * float(np.median(np.abs(dt_vec))))
        if int(keep_o.sum()) >= 10:
            ti_o, tj_o, dt_o = tie_i[keep_o], tie_j[keep_o], dt_vec[keep_o]
            a_sp = lil_matrix((len(ti_o) + 1, n), dtype=np.float64)
            rhs = np.zeros(len(ti_o) + 1, dtype=np.float64)
            rows_o = np.arange(len(ti_o))
            a_sp[rows_o, ti_o] = 1.0
            a_sp[rows_o, tj_o] = -1.0
            rhs[: len(ti_o)] = -dt_o
            a_sp[len(ti_o), :] = 10.0  # strong zero-mean gauge constraint
            from scipy.sparse.linalg import lsqr
            sol_b = lsqr(a_sp.tocsr(), rhs)[0]
            frame_offsets = np.clip(sol_b, -2.5, 2.5).astype(np.float32)
            post = np.abs(dt_vec + frame_offsets[tie_i] - frame_offsets[tie_j])
            tie_temp_post_med = round(float(np.median(post)), 3)
            tie_temp_post_p90 = round(float(np.percentile(post, 90)), 3)
            print(
                f"      Offset correction: med {np.median(np.abs(dt_vec)):.2f}°C -> {tie_temp_post_med:.2f}°C, "
                f"p90 {np.percentile(np.abs(dt_vec), 90):.2f}°C -> {tie_temp_post_p90:.2f}°C "
                f"(max |offset|={float(np.max(np.abs(frame_offsets))):.2f}°C, kept {int(keep_o.sum())}/{m_o} ties)",
                flush=True,
            )

    # 5. Lightweight dual render + v17.3 thermal-QC QA layers
    t5 = time.time()
    print("[5/6] Rendering temperature map + QA layers + display-only seam blend…", flush=True)
    gsd = float(args.gsd)
    corners_norm = undistort_norm_np(
        np.array([[0, 0], [fw - 1, 0], [fw - 1, fh - 1], [0, fh - 1]], dtype=np.float64),
        cx, cy, fx, fy, bc,
    )
    has_straight = bool((~near_turn).any())
    render_indices = [i for i in range(n) if not render_exclude_mask[i]]
    skipped_turnarounds = n - len(render_indices)
    if skipped_turnarounds > 0:
        print(
            f"      Excluding only {skipped_turnarounds} central turn frame(s) from rendering; "
            "the wider transition zone remains available for coverage.",
            flush=True,
        )

    boxes = []
    for i in range(n):
        dirs = np.column_stack([corners_norm, np.ones(4)]) @ r_c2ws[i].T
        if ext_dem is not None:
            dz_b = dirs[:, 2]
            ok_b = np.abs(dz_b) > 1e-8
            t = np.divide(-centers[i, 2], dz_b, out=np.zeros_like(dz_b), where=ok_b)
            for _ in range(3):
                zb = _sample_elev_rel(centers[i, 0] + t * dirs[:, 0], centers[i, 1] + t * dirs[:, 1])
                t = np.divide(zb - centers[i, 2], dz_b, out=np.zeros_like(dz_b), where=ok_b)
        else:
            t = intersect_rays_with_surface(centers[i], dirs, sparse_surface)
        boxes.append(centers[i, :2] + dirs[:, :2] * t[:, None])
    min_e = min(boxes[i][:, 0].min() for i in render_indices)
    max_e = max(boxes[i][:, 0].max() for i in render_indices)
    min_n = min(boxes[i][:, 1].min() for i in render_indices)
    max_n = max(boxes[i][:, 1].max() for i in render_indices)
    W = int(math.ceil((max_e - min_e) / gsd))
    H_px = int(math.ceil((max_n - min_n) / gsd))

    # Precompute solar positions & ENU panel normal for physics-based reflection scoring (§4.4)
    panel_n_enu = panel_normal_enu(float(args.panel_tilt_deg), float(args.panel_azimuth_deg))
    frame_sun_pos: list[tuple[float, float] | None] = [None] * n
    sun_frames_ok = 0
    if args.reflection_mode == "geometry":
        for i in render_indices:
            ct = str(rows[i].get("CaptureTime") or "").strip()
            if len(ct) >= 19 and ct[4:5] == ":" and ct[7:8] == ":":
                ct = ct[:4] + "-" + ct[5:7] + "-" + ct[8:10] + "T" + ct[11:]
            sp_i = estimate_solar_position_meeus(rows[i]["GPSLatitude"], rows[i]["GPSLongitude"], ct) if ct else None
            if sp_i is not None:
                frame_sun_pos[i] = sp_i
                sun_frames_ok += 1

    emit_qa = bool(args.emit_qa_layers or args.debug_layers)
    meas = np.full((H_px, W), NODATA, dtype=np.float32)
    meas_corr = np.full((H_px, W), NODATA, dtype=np.float32) if args.correct_offsets else None
    src_idx = np.full((H_px, W), np.iinfo(np.uint32).max, dtype=np.uint32)
    best_cost = np.full((H_px, W), np.inf, dtype=np.float32)
    best_tier = np.full((H_px, W), 9, dtype=np.uint8)  # 0=clean, 1=contaminated
    cov = np.zeros((H_px, W), dtype=np.uint16) if emit_qa else None
    qc_status = np.full((H_px, W), int(QcStatus.NO_DATA_OUTSIDE_AOI), dtype=np.uint8) if emit_qa else None
    sel_reason = np.full((H_px, W), int(SelectionReason.NONE), dtype=np.uint8) if emit_qa else None
    refl_prob_best = np.zeros((H_px, W), dtype=np.float32) if emit_qa else None
    contam_mask = np.zeros((H_px, W), dtype=np.uint8) if emit_qa else None
    had_refl_reject = np.zeros((H_px, W), dtype=bool) if emit_qa else None
    valid_obs = np.zeros((H_px, W), dtype=np.uint16) if emit_qa else None
    last_cam_e = np.full((H_px, W), np.nan, dtype=np.float32) if emit_qa else None
    last_cam_n = np.full((H_px, W), np.nan, dtype=np.float32) if emit_qa else None
    w_cnt = np.zeros((H_px, W), dtype=np.uint16) if emit_qa else None
    w_mean = np.zeros((H_px, W), dtype=np.float32) if emit_qa else None
    w_m2 = np.zeros((H_px, W), dtype=np.float32) if emit_qa else None
    REFL_CLEAN_THRESH = 0.15
    INDEP_BASELINE_M = 1.0
    COS_GLARE_NEAR = math.cos(math.radians(21.6))
    COS_PLATFORM_7 = math.cos(math.radians(7.0))
    use_cupy_gpu = bool(compute_backend.cupy_available and compute_backend.active_device == "cuda")

    # Precompute frame pixel bounds and reflection center summary once
    frame_px_bounds: dict[int, tuple[int, int, int, int]] = {}
    frame_center_refl_flagged = 0
    for i in render_indices:
        b = boxes[i]
        fx0 = max(0, int(math.floor((b[:, 0].min() - min_e) / gsd)))
        fx1 = min(W, int(math.ceil((b[:, 0].max() - min_e) / gsd)))
        fy0 = max(0, int(math.floor((max_n - b[:, 1].max()) / gsd)))
        fy1 = min(H_px, int(math.ceil((max_n - b[:, 1].min()) / gsd)))
        if fx1 > fx0 and fy1 > fy0:
            frame_px_bounds[i] = (fx0, fy0, fx1, fy1)
        if args.reflection_mode == "geometry":
            sp_i = frame_sun_pos[i]
            gc_e, gc_n = float(b[:, 0].mean()), float(b[:, 1].mean())
            gc_z = float(np.asarray(_sample_elev_rel(gc_e, gc_n)).reshape(-1)[0])
            fc_p, _ = score_view_reflection(
                (float(centers[i, 0]), float(centers[i, 1]), float(centers[i, 2])), (gc_e, gc_n, gc_z),
                sun_elev_deg=(sp_i[0] if sp_i else None), sun_azim_deg=(sp_i[1] if sp_i else None),
                panel_tilt_deg=float(args.panel_tilt_deg), panel_azimuth_deg=float(args.panel_azimuth_deg),
            )
            if fc_p >= REFL_CLEAN_THRESH:
                frame_center_refl_flagged += 1

    # Bounded LRU cache for per-frame Sobel edge map (avoids redundant Sobel across adjacent tiles)
    _edge_lock = threading.Lock()
    @lru_cache(maxsize=256)
    def _frame_edge_map(fi: int):
        raw_f = get_raw_frame(fi)
        finite_raw = np.isfinite(raw_f)
        if finite_raw.all():
            raw_proxy = raw_f
        elif finite_raw.any():
            fill_v = float(np.mean(raw_f[::4, ::4][finite_raw[::4, ::4]])) if finite_raw[::4, ::4].any() else float(np.mean(raw_f[finite_raw]))
            raw_proxy = np.where(finite_raw, raw_f, fill_v)
        else:
            return np.zeros_like(raw_f, dtype=np.float32), 1.0
        gx_e = cv2.Sobel(raw_proxy, cv2.CV_32F, 1, 0, ksize=3)
        gy_e = cv2.Sobel(raw_proxy, cv2.CV_32F, 0, 1, ksize=3)
        edge_mag = np.hypot(gx_e, gy_e)
        sub_mask = finite_raw[::2, ::2]
        edge_sub = edge_mag[::2, ::2][sub_mask]
        if edge_sub.size == 0 and finite_raw.any():
            edge_sub = edge_mag[finite_raw]
        edge_scale = max(float(np.percentile(edge_sub, 90)), 1.0) if edge_sub.size > 0 else 1.0
        return edge_mag, edge_scale

    def _get_edge_map(fi: int):
        with _edge_lock:
            return _frame_edge_map(fi)

    # Deterministic spatial tile partition (matches `ortho_core::tiler`)
    render_tiles = build_tile_grid(W, H_px, tile_size=int(args.tile_size))
    tile_frames: list[list[int]] = [[] for _ in render_tiles]
    t_sz = int(args.tile_size)
    tiles_x = (W + t_sz - 1) // t_sz
    tiles_y = (H_px + t_sz - 1) // t_sz
    for i in render_indices:
        fb = frame_px_bounds.get(i)
        if fb is None:
            continue
        fx0, fy0, fx1, fy1 = fb
        tx0, tx1 = max(0, fx0 // t_sz), min(tiles_x - 1, (fx1 - 1) // t_sz)
        ty0, ty1 = max(0, fy0 // t_sz), min(tiles_y - 1, (fy1 - 1) // t_sz)
        for ty in range(ty0, ty1 + 1):
            row_base = ty * tiles_x
            for tx in range(tx0, tx1 + 1):
                tile_frames[row_base + tx].append(i)

    def _render_tile(tile_idx: int) -> None:
        f_list = tile_frames[tile_idx]
        if not f_list:
            return
        tr = render_tiles[tile_idx]
        tx0, ty0, tx1, ty1 = tr.x0, tr.y0, tr.x1, tr.y1
        # Disjoint tile views — zero race conditions across worker threads!
        t_meas = meas[ty0:ty1, tx0:tx1]
        t_corr = meas_corr[ty0:ty1, tx0:tx1] if meas_corr is not None else None
        t_src = src_idx[ty0:ty1, tx0:tx1]
        t_cost = best_cost[ty0:ty1, tx0:tx1]
        t_tier = best_tier[ty0:ty1, tx0:tx1]
        t_cov = cov[ty0:ty1, tx0:tx1] if emit_qa else None
        t_vo = valid_obs[ty0:ty1, tx0:tx1] if emit_qa else None
        t_le = last_cam_e[ty0:ty1, tx0:tx1] if emit_qa else None
        t_ln = last_cam_n[ty0:ty1, tx0:tx1] if emit_qa else None
        t_wc = w_cnt[ty0:ty1, tx0:tx1] if emit_qa else None
        t_wm = w_mean[ty0:ty1, tx0:tx1] if emit_qa else None
        t_ws = w_m2[ty0:ty1, tx0:tx1] if emit_qa else None
        t_hrr = had_refl_reject[ty0:ty1, tx0:tx1] if emit_qa else None
        t_rp = refl_prob_best[ty0:ty1, tx0:tx1] if emit_qa else None
        t_cm = contam_mask[ty0:ty1, tx0:tx1] if emit_qa else None

        for i in f_list:
            fx0, fy0, fx1, fy1 = frame_px_bounds[i]
            x0_, y0_ = max(tx0, fx0), max(ty0, fy0)
            x1_, y1_ = min(tx1, fx1), min(ty1, fy1)
            if x1_ <= x0_ or y1_ <= y0_:
                continue
            lx0, ly0, lx1, ly1 = x0_ - tx0, y0_ - ty0, x1_ - tx0, y1_ - ty0
            gx, gy = np.meshgrid(np.arange(x0_, x1_), np.arange(y0_, y1_))
            we = min_e + (gx + 0.5) * gsd
            wn = max_n - (gy + 0.5) * gsd
            ci = centers[i]
            rw2c = r_c2ws[i].T
            surface_z = _sample_elev_rel(we, wn)
            u, v, proj_ok = project_and_distort_gpu_optional(
                we, wn, surface_z, ci, rw2c, cx, cy, fx, fy,
                bc.k1, bc.k2, bc.p1, bc.p2, bc.k3, use_gpu=use_cupy_gpu,
            )
            inside = proj_ok & (u >= 0) & (v >= 0) & (u < fw) & (v < fh)
            if not inside.any():
                continue
            raw = get_raw_frame(i)
            iu = np.clip(np.floor(u), 0, fw - 1).astype(np.int32)
            iv = np.clip(np.floor(v), 0, fh - 1).astype(np.int32)
            vals = raw[iv, iu]
            pv = inside & np.isfinite(vals) & (vals > NODATA + 1.0)
            if not pv.any():
                continue

            # Cosine-gated ENU reflection/glare risk (skips arccos on 95-99% of pixels!)
            if args.reflection_mode == "geometry":
                de, dn, dz = we - float(ci[0]), wn - float(ci[1]), surface_z - float(ci[2])
                inv_vlen = 1.0 / np.maximum(np.sqrt(de * de + dn * dn + dz * dz), 1e-6)
                ve, vn, vu = -de * inv_vlen, -dn * inv_vlen, -dz * inv_vlen
                rp = np.zeros(we.shape, dtype=np.float32)
                cf_px = np.zeros(we.shape, dtype=np.uint8)
                sp_i = frame_sun_pos[i]
                if sp_i is not None and sp_i[0] > 2.0:
                    s_enu = sun_vector_enu(sp_i[0], sp_i[1])
                    if s_enu[0] * panel_n_enu[0] + s_enu[1] * panel_n_enu[1] + s_enu[2] * panel_n_enu[2] > 0.0:
                        r_sun = specular_reflection_enu(s_enu, panel_n_enu)
                        dot_rv = r_sun[0] * ve + r_sun[1] * vn + r_sun[2] * vu
                        g_near = dot_rv >= COS_GLARE_NEAR
                        if g_near.any():
                            ang_sub = np.degrees(np.arccos(np.clip(dot_rv[g_near], -1.0, 1.0)))
                            g_hit_sub = ang_sub <= 12.0
                            rp_sub = np.where(g_hit_sub, 1.0 - ang_sub / 12.0, 0.25 * (1.0 - (ang_sub - 12.0) / 9.6)).astype(np.float32)
                            rp[g_near] = np.maximum(rp[g_near], rp_sub)
                            cf_sub = cf_px[g_near]
                            cf_px[g_near] = np.where(g_hit_sub, cf_sub | int(ContaminationFlag.SOLAR_SPECULAR_GLARE), cf_sub)
                vn_cos = ve * panel_n_enu[0] + vn * panel_n_enu[1] + vu * panel_n_enu[2]
                p_hit = vn_cos >= COS_PLATFORM_7
                if p_hit.any():
                    p_ang = np.degrees(np.arccos(np.clip(vn_cos[p_hit], -1.0, 1.0)))
                    rp[p_hit] = np.maximum(rp[p_hit], (0.45 * (1.0 - p_ang / 7.0)).astype(np.float32))
                    cf_px[p_hit] |= int(ContaminationFlag.DRONE_PLATFORM_REFLECTION)
            else:
                rp = np.zeros(we.shape, dtype=np.float32)
                cf_px = np.zeros(we.shape, dtype=np.uint8)

            tier = (rp >= REFL_CLEAN_THRESH).astype(np.uint8)

            if emit_qa:
                sc = t_cov[ly0:ly1, lx0:lx1]
                sc[pv] = np.minimum(65535, sc[pv].astype(np.int32) + 1).astype(np.uint16)
                sl_e = t_le[ly0:ly1, lx0:lx1]
                sl_n = t_ln[ly0:ly1, lx0:lx1]
                ci_e, ci_n = np.float32(ci[0]), np.float32(ci[1])
                first_or_far = pv & ((~np.isfinite(sl_e)) | (np.hypot(ci_e - sl_e, ci_n - sl_n) >= INDEP_BASELINE_M))
                if first_or_far.any():
                    svo = t_vo[ly0:ly1, lx0:lx1]
                    svo[first_or_far] = np.minimum(65535, svo[first_or_far].astype(np.int32) + 1).astype(np.uint16)
                    sl_e[first_or_far] = ci_e
                    sl_n[first_or_far] = ci_n
                sw_c = t_wc[ly0:ly1, lx0:lx1]
                sw_m = t_wm[ly0:ly1, lx0:lx1]
                sw_s = t_ws[ly0:ly1, lx0:lx1]
                new_c = sw_c[pv].astype(np.int32) + 1
                v_pv = vals[pv]
                delta = v_pv - sw_m[pv]
                new_m = sw_m[pv] + delta / np.maximum(new_c, 1).astype(np.float32)
                sw_s[pv] = sw_s[pv] + delta * (v_pv - new_m)
                sw_m[pv] = new_m
                sw_c[pv] = np.minimum(65535, new_c).astype(np.uint16)
                t_hrr[ly0:ly1, lx0:lx1] |= pv & (tier == 1)

            edge_mag, edge_scale = _get_edge_map(i)
            e_norm = edge_mag[iv, iu] / edge_scale
            geom_d2 = (u - cx) ** 2 + (v - cy) ** 2
            cost = (geom_d2 * (1.0 + 0.18 * np.clip(e_norm, 0.0, 2.0)) * (1.0 + 1.5 * rp)).astype(np.float32)

            sb = t_cost[ly0:ly1, lx0:lx1]
            st = t_tier[ly0:ly1, lx0:lx1]
            take = pv & ((tier < st) | ((tier == st) & (cost < sb)))
            if take.any():
                t_meas[ly0:ly1, lx0:lx1][take] = vals[take]
                if t_corr is not None:
                    t_corr[ly0:ly1, lx0:lx1][take] = vals[take] + frame_offsets[i]
                t_src[ly0:ly1, lx0:lx1][take] = i
                sb[take] = cost[take]
                st[take] = tier[take]
                if emit_qa:
                    t_rp[ly0:ly1, lx0:lx1][take] = rp[take]
                    t_cm[ly0:ly1, lx0:lx1][take] = cf_px[take]

    non_empty_tiles = [idx_t for idx_t, fl in enumerate(tile_frames) if fl]
    if len(non_empty_tiles) > 1 and args.workers > 1:
        with ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
            list(pool.map(_render_tile, non_empty_tiles))
    else:
        for idx_t in non_empty_tiles:
            _render_tile(idx_t)

    # Independent reprojection sample-transfer check (does NOT reuse saved iu/iv!)
    valid_mask = meas != NODATA
    ys_v, xs_v = np.where(valid_mask)
    indep_max_err = 0.0
    indep_checked = 0
    if len(ys_v) > 0:
        stride_c = max(1, len(ys_v) // 5000)
        ys_s, xs_s = ys_v[::stride_c], xs_v[::stride_c]
        fids = src_idx[ys_s, xs_s]
        for fi in np.unique(fids):
            fi_int = int(fi)
            if fi_int >= n:
                continue
            sel = fids == fi
            yk, xk = ys_s[sel], xs_s[sel]
            we = min_e + (xk + 0.5) * gsd
            wn = max_n - (yk + 0.5) * gsd
            ci = centers[fi_int]
            rw2c = r_c2ws[fi_int].T
            surface_z = _sample_elev_rel(we, wn)
            u_c, v_c, ok_c = project_and_distort_gpu_optional(
                we, wn, surface_z, ci, rw2c, cx, cy, fx, fy,
                bc.k1, bc.k2, bc.p1, bc.p2, bc.k3, use_gpu=False,
            )
            iu = np.floor(u_c).astype(np.int32)
            iv = np.floor(v_c).astype(np.int32)
            ok_b = ok_c & (iu >= 0) & (iv >= 0) & (iu < fw) & (iv < fh)
            if ok_b.any():
                raw = get_raw_frame(fi_int)
                errs = np.abs(meas[yk[ok_b], xk[ok_b]] - raw[iv[ok_b], iu[ok_b]])
                indep_max_err = max(indep_max_err, float(errs.max()))
                indep_checked += int(ok_b.sum())
    del ys_v, xs_v
    try:
        del ys_s, xs_s, fids
    except UnboundLocalError:
        pass

    # Narrow seam-collar display-only blend (fast OpenCV L2 DT + lock-free parallel tiles)
    collar_px = max(2, int(args.seam_blend_px))
    seam = np.zeros((H_px, W), dtype=bool)
    sh = (src_idx[:, 1:] != src_idx[:, :-1]) & valid_mask[:, 1:] & valid_mask[:, :-1]
    sv = (src_idx[1:, :] != src_idx[:-1, :]) & valid_mask[1:, :] & valid_mask[:-1, :]
    seam[:, 1:] |= sh
    seam[:, :-1] |= sh
    seam[1:, :] |= sv
    seam[:-1, :] |= sv
    if seam.any():
        dist_seam = cv2.distanceTransform((~seam).astype(np.uint8), cv2.DIST_L2, 5).astype(np.float32)
    else:
        dist_seam = np.full((H_px, W), 999.0, np.float32)
    in_collar = valid_mask & (dist_seam < collar_px)
    blend = meas.copy()
    if in_collar.any():
        def _blend_tile(tile_idx: int) -> None:
            f_list = tile_frames[tile_idx]
            if not f_list:
                return
            tr = render_tiles[tile_idx]
            tx0, ty0, tx1, ty1 = tr.x0, tr.y0, tr.x1, tr.y1
            t_in = in_collar[ty0:ty1, tx0:tx1]
            if not t_in.any():
                return
            t_dist = dist_seam[ty0:ty1, tx0:tx1]
            t_src = src_idx[ty0:ty1, tx0:tx1]
            t_meas = meas[ty0:ty1, tx0:tx1]
            b_num = np.zeros((ty1 - ty0, tx1 - tx0), dtype=np.float64)
            b_den = np.zeros((ty1 - ty0, tx1 - tx0), dtype=np.float64)
            for i in f_list:
                fx0, fy0, fx1, fy1 = frame_px_bounds[i]
                x0_, y0_ = max(tx0, fx0), max(ty0, fy0)
                x1_, y1_ = min(tx1, fx1), min(ty1, fy1)
                if x1_ <= x0_ or y1_ <= y0_:
                    continue
                lx0, ly0, lx1, ly1 = x0_ - tx0, y0_ - ty0, x1_ - tx0, y1_ - ty0
                sub_in = t_in[ly0:ly1, lx0:lx1]
                if not sub_in.any():
                    continue
                gx, gy = np.meshgrid(np.arange(x0_, x1_), np.arange(y0_, y1_))
                we = min_e + (gx + 0.5) * gsd
                wn = max_n - (gy + 0.5) * gsd
                ci = centers[i]
                rw2c = r_c2ws[i].T
                surface_z = _sample_elev_rel(we, wn)
                u, v, proj_ok = project_and_distort_gpu_optional(
                    we, wn, surface_z, ci, rw2c, cx, cy, fx, fy,
                    bc.k1, bc.k2, bc.p1, bc.p2, bc.k3, use_gpu=use_cupy_gpu,
                )
                inside = sub_in & proj_ok & (u >= 0.0) & (v >= 0.0) & (u <= fw - 1.0) & (v <= fh - 1.0)
                if not inside.any():
                    continue
                raw = get_raw_frame(i)
                p_lin = cv2.remap(raw, u.astype(np.float32), v.astype(np.float32), cv2.INTER_LINEAR,
                                  borderMode=cv2.BORDER_CONSTANT, borderValue=NODATA)
                p_valid = np.isfinite(p_lin) & (p_lin > NODATA + 1.0)
                taper = np.clip(t_dist[ly0:ly1, lx0:lx1] / collar_px, 0.0, 1.0)
                w_cos = 0.5 + 0.5 * np.cos(np.pi * (1.0 - taper))
                wt_win = np.where(t_src[ly0:ly1, lx0:lx1] == i, 0.5 + 0.5 * w_cos, 0.5 * (1.0 - w_cos))
                agree = p_valid & (np.abs(p_lin - t_meas[ly0:ly1, lx0:lx1]) <= 8.0)
                wt = np.where(inside & agree, wt_win, 0.0).astype(np.float64)
                b_num[ly0:ly1, lx0:lx1] += np.where(wt > 0, p_lin * wt, 0.0)
                b_den[ly0:ly1, lx0:lx1] += wt
            upd = t_in & (b_den > 1e-6)
            if upd.any():
                blend[ty0:ty1, tx0:tx1][upd] = (b_num[upd] / b_den[upd]).astype(np.float32)

        if len(non_empty_tiles) > 1 and args.workers > 1:
            with ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
                list(pool.map(_blend_tile, non_empty_tiles))
        else:
            for idx_t in non_empty_tiles:
                _blend_tile(idx_t)

    tf_out = from_origin(orig_e + min_e, orig_n + max_n, gsd, gsd)

    def write_tif(name: str, arr: np.ndarray, dtype: str, nodata_val):
        with rasterio.open(
            out_dir / name, "w", driver="GTiff", height=H_px, width=W, count=1, dtype=dtype,
            crs=f"EPSG:{epsg}", transform=tf_out, nodata=nodata_val,
            tiled=True, blockxsize=256, blockysize=256, compress="ZSTD",
        ) as dst:
            dst.write(arr, 1)

    tmp_meas = out_dir / "_tmp_measured_f32.tif"
    tmp_blend = out_dir / "_tmp_visual_blend_f32.tif"
    write_tif(tmp_meas.name, meas, "float32", NODATA)
    write_tif(tmp_blend.name, blend, "float32", NODATA)
    tmp_corr = None
    if meas_corr is not None:
        tmp_corr = out_dir / "_tmp_offset_corrected_f32.tif"
        write_tif(tmp_corr.name, meas_corr, "float32", NODATA)

    filled_px = 0
    qa_layers_written: list[str] = []
    tmp_cont = None
    if emit_qa:
        clean_ok = valid_mask & (best_tier == 0)
        replaced_clean = clean_ok & had_refl_reject
        provisional = valid_mask & (best_tier == 1)
        qc_status[clean_ok & (valid_obs >= 2)] = int(QcStatus.ACCEPTED_MULTI_VIEW)
        qc_status[clean_ok & (valid_obs < 2)] = int(QcStatus.ACCEPTED_SINGLE_VIEW)
        qc_status[replaced_clean] = int(QcStatus.REPLACED_FROM_CLEAN_VIEW)
        qc_status[provisional] = int(QcStatus.PROVISIONAL_LEAST_AFFECTED)
        sel_reason[clean_ok] = int(SelectionReason.BEST_GEOMETRY_NADIR)
        sel_reason[replaced_clean] = int(SelectionReason.CLEAN_ALTERNATE_REPLACEMENT)
        sel_reason[provisional] = int(SelectionReason.LOWEST_REFLECTION_SCORE)

        c_cont, fill_mask = build_continuous_aoi_mosaic(meas, nodata=NODATA, max_fill_px=24)
        filled_px = int((fill_mask == 1).sum())
        if filled_px > 0:
            qc_status[fill_mask == 1] = int(QcStatus.ESTIMATED_FILL)
            sel_reason[fill_mask == 1] = int(SelectionReason.ESTIMATED_FILL_CONSTRAINED)

        unc_std = np.full((H_px, W), NODATA, dtype=np.float32)
        multi_w = w_cnt >= 2
        if multi_w.any():
            unc_std[multi_w] = np.sqrt(np.maximum(w_m2[multi_w], 0.0) / (w_cnt[multi_w].astype(np.float32) - 1.0))

        tmp_cont = out_dir / "_tmp_continuous_f32.tif"
        write_tif(tmp_cont.name, c_cont, "float32", NODATA)
        write_tif("orthomosaic_continuous_raw_f32.tif", c_cont, "float32", NODATA)
        write_tif("estimated_fill_mask_u8.tif", fill_mask, "uint8", None)
        write_tif("qc_status_u8.tif", qc_status, "uint8", None)
        write_tif("selection_reason_u8.tif", sel_reason, "uint8", None)
        write_tif("valid_observation_count_u16.tif", valid_obs, "uint16", 0)
        write_tif("uncertainty_std_f32.tif", unc_std, "float32", NODATA)
        write_tif("reflection_probability_f32.tif", refl_prob_best, "float32", None)
        write_tif("contamination_mask_u8.tif", contam_mask, "uint8", None)
        write_tif("coverage_u16.tif", cov, "uint16", 0)
        write_tif("source_index_u32.tif", src_idx, "uint32", np.iinfo(np.uint32).max)
        qa_layers_written = [
            "orthomosaic_continuous_raw_f32.tif", "estimated_fill_mask_u8.tif",
            "qc_status_u8.tif", "selection_reason_u8.tif",
            "valid_observation_count_u16.tif", "uncertainty_std_f32.tif",
            "reflection_probability_f32.tif", "contamination_mask_u8.tif",
            "coverage_u16.tif", "source_index_u32.tif",
        ]

    defects_count = 0
    if args.export_defects:
        defects_count = export_defects_geojson(
            meas, qc_status, orig_e + min_e, orig_n + max_n, gsd, epsg, out_dir / "defects.geojson", nodata=NODATA,
        )
        print(f"      Exported {defects_count} candidate anomaly polygon(s) -> defects.geojson", flush=True)

    geo = {
        "epsg": epsg, "width": W, "height": H_px,
        "origin_easting": orig_e + min_e, "origin_northing": orig_n + max_n,
        "max_easting": orig_e + min_e + W * gsd, "min_northing": orig_n + max_n - H_px * gsd,
        "gsd_m": gsd, "nodata": NODATA,
    }
    geo_path = out_dir / "grid_georef.json"
    geo_path.write_text(json.dumps(geo, indent=2), encoding="utf-8")
    timings["render_s"] = round(time.time() - t5, 2)

    # 6. Mandatory COG packaging & validation (exits non-zero if validation fails!)
    t6 = time.time()
    print("[6/6] Packaging & validating COGs + previews…", flush=True)
    manifest = {
        "version": "1.0",
        "run_id": safe_run_id,
        "input_dir": str(input_dir),
        "mode": "Production",
        "resampling_measured": "Nearest",
        "feature_enhancement": "Wallis filter (win=31, target_mean=127, target_std=50)",
        "matcher": args.matcher,
        "eloftr_fallback_pairs": eloftr_fallback_pairs,
        "solver": "3-DOF per frame (e, n, yaw) + global scale + linear altitude drift + shared pitch/roll boresight + surface-coupled refinement",
        "radiometry": {
            "emissivity": args.emissivity,
            "reflected_temp_c": args.reflected_temp,
            "humidity_pct": args.humidity,
            "distance_m": args.distance,
            "decode_settings_hash": set_h,
            "temperature_accuracy_verified_vs_reference_targets": False,
            "tie_temp_diff_median_c": round(float(np.median(all_tdiff)), 3),
            "tie_temp_diff_p90_c": round(float(np.percentile(all_tdiff, 90)), 3),
            "tie_temp_diff_abs_max_c": round(float(all_tdiff.max()), 3),
            "offset_correction_applied": bool(args.correct_offsets),
            "tie_temp_diff_post_offset_median_c": tie_temp_post_med,
            "tie_temp_diff_post_offset_p90_c": tie_temp_post_p90,
        },
        "epsg": epsg,
        "vertical_datum": (
            f"ExternalDEM ({ext_dem['crs']}, relative to median {ext_dem_base_m:.2f} m)" if ext_dem is not None
            else ("RelativeAltitudeAGL with sparse reconstructed surface" if sparse_surface is not None else "RelativeAltitudeAGL (flat-plane fallback)")
        ),
        "surface_3d": surface_diagnostics,
        "external_dem": ext_dem_info,
        "gcp_checkpoints": gcp_info,
        "frames_ingested": n,
        "sensor_models": sorted({str(row.get("Model", "unknown")) for row in rows}),
        "camera_model_selected": camera_model,
        "camera_model_source": camera_model_source,
        "camera_optics_source": fx_source,
        "learned_camera_profile": learned_profile,
        "image_width": int(fw), "image_height": int(fh),
        "camera_intrinsics": {
            "fx_px": float(fx), "fy_px": float(fy), "cx_px": float(cx), "cy_px": float(cy),
            "k1": float(bc.k1), "k2": float(bc.k2), "p1": float(bc.p1), "p2": float(bc.p2), "k3": float(bc.k3),
            "calibration_date": cal_date,
        },
        "camera_calibration_policy": {
            "intrinsics_source": fx_source,
            "dji_dewarp_data_present": bool(dewarp_cal is not None),
            "stored_camera_profile_used": bool(learned_profile is not None),
            "distortion_source": (
                "DJI XMP DewarpData" if dewarp_cal is not None
                else ("stored per-camera calibration profile" if learned_profile is not None and "k1" in learned_profile
                      else ("per-flight self-calibrated radial k1" if self_calibration_info.get("accepted") and self_calibration_info.get("k1_released")
                            else ("explicit manual k1" if abs(float(args.k1)) > 1e-12
                                  else "conservative zero-distortion fallback")))
            ),
            "distortion_model": "Brown-Conrady k1,k2,p1,p2,k3",
            "per_flight_intrinsics_self_calibration": bool(self_calibration_info.get("accepted")),
            "per_flight_radial_self_calibration": bool(self_calibration_info.get("accepted") and self_calibration_info.get("k1_released")),
            "per_flight_self_calibration": self_calibration_info,
            "learned_focal_scale": float((learned_profile.get("fx_scale", 1.0) if learned_profile else 1.0) * self_calibration_info.get("focal_scale", 1.0)),
            "self_calibration_note": (
                "Shared focal scale and radial k1 are estimated from tie points only when held-out image pairs validate the change. "
                "Unobservable distortion terms remain fixed rather than being guessed."
            ),
            "nominal_focal_length_warning": (
                "Focal length derived from published diagonal FOV is nominal, not a measured camera calibration."
                if dewarp_cal is None and spec_fx is not None else None
            ),
        },
        "source_code_sha256": {
            name: hashlib.sha256(path.read_bytes()).hexdigest()
            for name, path in {
                "heliomap_pipeline.py": Path(__file__),
                "geometry3d.py": Path(__file__).with_name("geometry3d.py"),
                "camera_distortion.py": Path(__file__).with_name("camera_distortion.py"),
                "camera_self_calibration.py": Path(__file__).with_name("camera_self_calibration.py"),
                "thermal_qc.py": Path(__file__).with_name("thermal_qc.py"),
                "geo_qa.py": Path(__file__).with_name("geo_qa.py"),
                "compute_backend.py": Path(__file__).with_name("compute_backend.py"),
                "ba_6dof.py": Path(__file__).with_name("ba_6dof.py"),
                "diagnostics_report.py": Path(__file__).with_name("diagnostics_report.py"),
            }.items() if path.exists()
        },
        "compute_backend": compute_backend.to_dict(),
        "geometry_backend": args.geometry_backend,
        "ba_mode_requested": args.ba_mode,
        "ba_6dof_applied": bool(ba_6dof_used),
        "colmap_poses_imported": int(colmap_poses_imported),
        "render_tiles": {"tile_size_px": int(args.tile_size), "total_tiles": len(render_tiles), "non_empty_tiles": len(non_empty_tiles)},
        "run_input_context": {"input_dir": str(input_dir), "cache_dir": str(cache_dir),
                              "run_id_requested": args.run_id, "run_id_actual": safe_run_id},
        "processing_settings": {"workers": int(args.workers), "max_features": int(args.max_features),
                                "ties_per_pair": int(args.ties_per_pair), "gps_gate_m": float(args.gps_gate_m),
                                "matcher": args.matcher, "gsd_m": float(gsd),
                                "ba_mode": args.ba_mode, "geometry_backend": args.geometry_backend,
                                "device": args.device, "tile_size": int(args.tile_size),
                                "surface_model": args.surface_model, "surface_max_ties": int(args.surface_max_ties),
                                "surface_resolution_m": float(args.surface_resolution_m),
                                "surface_support_radius_m": float(args.surface_support_radius_m),
                                "reflection_mode": args.reflection_mode,
                                "panel_tilt_deg": float(args.panel_tilt_deg),
                                "panel_azimuth_deg": float(args.panel_azimuth_deg),
                                "emit_qa_layers": bool(emit_qa),
                                "export_defects": bool(args.export_defects),
                                "debug_layers": bool(args.debug_layers)},
        "reflection_qc": {
            "mode": args.reflection_mode,
            "frames_with_solar_ephemeris": sun_frames_ok,
            "frames_with_center_risk_flagged": frame_center_refl_flagged,
            "note": "Physics-based view geometry scoring only; unvalidated against labeled PV glare dataset; never alters source Float32 temperatures.",
            "timestamp_caveat": "Naive EXIF timestamps are interpreted as UTC when no timezone offset is present.",
        },
        "uncertainty_layer_semantics": "Inter-image sample standard deviation (Welford online across >=2 views), NOT total measurement uncertainty.",
        "qc_status_codes": {m.name: int(m.value) for m in QcStatus},
        "selection_reason_codes": {m.name: int(m.value) for m in SelectionReason},
        "contamination_flag_bits": {m.name: int(m.value) for m in ContaminationFlag},
        "qa_layers": qa_layers_written,
        "defects_count": int(defects_count),
        "spatial_distribution_summary": spatial_distribution_summary,
        "bridge_candidates": bridge_candidates,
        "frame_diagnostics_rows": len(report_frame_records),
        "tie_network_edges": len(report_tie_records),
        "frames_quarantined": len(quar_entries),
        "connected_components": num_comps,
        "overlap_candidate_graph": candidate_graph_metrics,
        "effective_gps_gate_m": round(float(effective_gps_gate_m), 3),
        "pair_world_residual_mad_limit_m": round(float(pair_mad_limit_m), 3),
        "tie_observations": int(len(tie_i)),
        "pruned_outlier_ties": pruned_ties,
        "adaptive_pose_trust_region": {
            "gps_sigma_xy_m": round(float(gps_sigma_xy), 4),
            "heading_sigma_deg": round(float(heading_sigma_deg), 4),
            "max_position_adjustment_m": round(float(max_position_adjustment_m), 3),
            "max_yaw_adjustment_deg": round(float(max_yaw_adjustment_deg), 3),
            "median_agl_m": round(float(median_agl_m), 2),
            "camera_footprint_diagonal_m": round(float(camera_footprint_diagonal_m), 3),
            "estimation_method": "robust MAD of non-turnaround GPS/heading second differences; camera-footprint-scaled floor and altitude-scaled ceiling",
        },
        "global_scale": round(global_scale, 5),
        "altitude_drift_frac": round(altitude_drift_frac, 5),
        "pitch_boresight_deg": round(pitch_boresight_deg, 4),
        "roll_boresight_deg": round(roll_boresight_deg, 4),
        "surface_coupled_ba": bool(surface_coupled_ba),
        "residual_before_median_cm": round(float(np.median(err0) * 100), 2) if len(err0) > 0 else None,
        "residual_after_median_cm": round(float(np.median(err1) * 100), 2) if len(err1) > 0 else None,
        "residual_after_p90_cm": round(float(np.percentile(err1, 90) * 100), 2) if len(err1) > 0 else None,
        "residual_after_p99_cm": round(float(np.percentile(err1, 99) * 100), 2) if len(err1) > 0 else None,
        "gps_shift_median_m": round(float(np.median(gps_shift)), 3),
        "gps_shift_p90_m": round(float(np.percentile(gps_shift, 90)), 3),
        "gps_shift_p99_m": round(float(np.percentile(gps_shift, 99)), 3),
        "gps_shift_max_m": round(float(gps_shift.max()), 3),
        "cog_validated_externally": False,
        "sample_transfer": {
            "measured_valid_pixels": int(valid_mask.sum()),
            "continuous_filled_pixels": filled_px,
            "reproj_consistency_checked_px": indep_checked,
            "reproj_consistency_max_err_c": round(indep_max_err, 6),
            "note": "Reprojection consistency uses the same poses and surface; does NOT independently measure absolute alignment or temperature accuracy.",
        },
        "timings_s": timings,
    }
    man_path = out_dir / "run_manifest.json"
    man_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")

    # TIFFs and QA layers are now on disk. Release full-resolution rasters before
    # COG conversion; otherwise several simultaneous float32/uint arrays can
    # dominate peak memory for large orthomosaics.
    del _render_tile
    try:
        del _blend_tile
    except UnboundLocalError:
        pass
    del meas, blend, meas_corr, valid_mask, src_idx, cov
    del valid_obs, unc_std, refl_prob_best, contam_mask, qc_status, sel_reason
    del seam, dist_seam, in_collar
    del best_cost, best_tier, had_refl_reject, last_cam_e, last_cam_n
    del w_cnt, w_mean, w_m2, raw_cache_mem, wallis_cache_mem
    try:
        del c_cont, fill_mask
    except UnboundLocalError:
        pass
    gc.collect()
    try:
        import ctypes
        trim = getattr(ctypes.CDLL(None), "malloc_trim", None)
        if trim is not None:
            trim(0)
    except Exception:
        pass

    ok_meas = run_cog_validation(tmp_meas, out_dir / "orthomosaic_measured_cog.tif", geo_path, "NEAREST", man_path)
    ok_blend = run_cog_validation(tmp_blend, out_dir / "orthomosaic_visual_blend_cog.tif", geo_path, "AVERAGE", None)
    ok_cont = True
    if tmp_cont is not None:
        ok_cont = run_cog_validation(tmp_cont, out_dir / "orthomosaic_continuous_cog.tif", geo_path, "NEAREST", None)
        tmp_cont.unlink(missing_ok=True)
    ok_corr = True
    if tmp_corr is not None:
        ok_corr = run_cog_validation(tmp_corr, out_dir / "orthomosaic_offset_corrected_cog.tif", geo_path, "NEAREST", None)
        tmp_corr.unlink(missing_ok=True)
    tmp_meas.unlink(missing_ok=True)
    tmp_blend.unlink(missing_ok=True)
    if not (ok_meas and ok_blend and ok_cont and ok_corr):
        raise SystemExit(1)

    save_preview_from_raster(
        out_dir / "orthomosaic_measured_cog.tif", out_dir / "preview_measured.png",
        f"Helio Map v1.0 — {safe_run_id} (temperature, NEAREST, EPSG:{epsg})")
    save_preview_from_raster(
        out_dir / "orthomosaic_visual_blend_cog.tif", out_dir / "preview_blend.png",
        f"Helio Map v1.0 — {safe_run_id} (viewable ortho, ±{collar_px}px seam blend)")

    timings["cog_package_s"] = round(time.time() - t6, 2)
    memmap_stats = _raw_memmap_for_frame.cache_info()
    manifest = json.loads(man_path.read_text(encoding="utf-8"))
    manifest["raw_memmap_cache"] = {
        "hits": int(memmap_stats.hits), "misses": int(memmap_stats.misses),
        "max_open_frames": int(memmap_stats.maxsize or 0),
        "currently_cached_frames": int(memmap_stats.currsize),
    }
    manifest["timings_s"] = timings
    man_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")

    t_report = time.time()
    report_artifacts = generate_quality_report(
        out_dir, manifest, frame_records=report_frame_records,
        tie_records=report_tie_records, log_path=out_dir / "pipeline.log",
    )
    timings["report_generation_s"] = round(time.time() - t_report, 2)
    timings["total_s"] = round(time.time() - t_all, 2)
    manifest["timings_s"] = timings
    manifest["report_artifacts"] = report_artifacts
    manifest["raw_memmap_cache"] = {
        "hits": int(memmap_stats.hits), "misses": int(memmap_stats.misses),
        "max_open_frames": int(memmap_stats.maxsize or 0),
        "currently_cached_frames": int(memmap_stats.currsize),
    }
    man_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    (out_dir / "diagnostics.json").write_text(
        json.dumps({**json.loads((out_dir / "diagnostics.json").read_text(encoding="utf-8")),
                    "manifest": manifest}, indent=2), encoding="utf-8")
    refresh_debug_bundle(out_dir, out_dir / "pipeline.log")

    print(
        f"DONE in {timings['total_s']}s -> {out_dir} | cog_valid=True | "
        f"reproj_consistency_max_err={indep_max_err:.6f}°C ({indep_checked} px checked)",
        flush=True,
    )


if __name__ == "__main__":
    main()
