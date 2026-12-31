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
import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import sys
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
    from .radiometric_decoder import (
        inspect_file_metadata, decode_flir_jpeg, decode_tiff, write_float32_cache,
    )
except ImportError:  # direct Windows script execution
    from camera_profiles import normalize_model, PROFILES as CAMERA_PROFILES, nominal_fx_px
    from radiometric_decoder import (
        inspect_file_metadata, decode_flir_jpeg, decode_tiff, write_float32_cache,
    )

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
except ImportError:  # direct Windows script execution
    from geometry3d import (build_sparse_height_grid, intersect_rays_with_surface,
                            sample_surface_height, triangulate_tie_points)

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


def settings_hash(
    emissivity: float, reflected_temp: float, humidity: float, distance: float,
    sensor_vendor: str = "auto", tiff_unit: str = "auto",
    tiff_scale: float = 1.0, tiff_offset: float = 0.0,
) -> str:
    payload = (
        f"e={emissivity:.6f}|r={reflected_temp:.4f}|h={humidity:.4f}|d={distance:.4f}|"
        f"vendor={sensor_vendor}|tiff_unit={tiff_unit}|tiff_scale={tiff_scale:.9g}|"
        f"tiff_offset={tiff_offset:.9g}|fmt=float32-celsius"
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:12]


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


def matching_image_from_temperature(raw: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Build a feature image without letting nodata sentinels contaminate contrast or keypoints."""
    source = np.asarray(raw, dtype=np.float32)
    valid = np.isfinite(source) & (source > -273.15) & (source != NODATA)
    if not valid.any():
        raise ValueError("Decoded thermal frame contains no valid temperature pixels.")
    values = source[valid]
    p2, p98 = np.percentile(values, [2, 98])
    safe = np.where(valid, source, float(np.median(values))).astype(np.float32, copy=False)
    stretched = np.clip((safe - p2) / max(float(p98 - p2), 1e-3) * 255.0, 0.0, 255.0)
    image = apply_wallis_filter(stretched.astype(np.float32))
    mask = valid.astype(np.uint8) * 255
    return image, mask, valid


def get_xmp_value(xmp: str, tag: str) -> str:
    m = re.search(rf'{tag}="([^"]+)"', xmp)
    return m.group(1) if m else ""


def _read_one_xmp(
    fp: Path,
    sensor_vendor: str = "auto",
    altitude_agl_fallback_m: float = 0.0,
    fallback_yaw_deg: float = 0.0,
    fallback_pitch_deg: float = -90.0,
    fallback_roll_deg: float = 0.0,
) -> tuple[dict | None, dict | None]:
    """Compatibility name for the unified DJI/FLIR/TIFF metadata reader."""
    try:
        row = inspect_file_metadata(
            fp,
            sensor_vendor=sensor_vendor,
            altitude_agl_fallback_m=altitude_agl_fallback_m,
            fallback_yaw_deg=fallback_yaw_deg,
            fallback_pitch_deg=fallback_pitch_deg,
            fallback_roll_deg=fallback_roll_deg,
        )
        return row, None
    except Exception as exc:
        return None, {
            "file_name": fp.name,
            "source_file": str(fp).replace("\\", "/"),
            "reason": f"{type(exc).__name__}: {exc}",
        }


def extract_metadata(
    input_dir: Path, start: int, limit: int, workers: int,
    sensor_vendor: str = "auto",
    altitude_agl_fallback_m: float = 0.0,
    fallback_yaw_deg: float = 0.0,
    fallback_pitch_deg: float = -90.0,
    fallback_roll_deg: float = 0.0,
) -> tuple[list[dict], list[dict]]:
    files = sorted(
        p for p in input_dir.rglob("*")
        if p.is_file() and p.suffix.lower() in (".jpg", ".jpeg", ".tif", ".tiff") and (
            p.suffix.lower() in (".tif", ".tiff") or
            "_T." in p.name.upper() or "_T_" in p.name.upper() or
            not any(s in p.name.upper() for s in ("_V.", "_W.", "_Z.", "_S."))
        )
    )
    if start > 0:
        files = files[start:]
    if limit > 0:
        files = files[:limit]
    valid_rows, quarantine = [], []
    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        futures = [
            pool.submit(
                _read_one_xmp, path, sensor_vendor, altitude_agl_fallback_m,
                fallback_yaw_deg, fallback_pitch_deg, fallback_roll_deg,
            )
            for path in files
        ]
        for future in futures:
            row, reason = future.result()
            if row is not None:
                valid_rows.append(row)
            elif reason is not None:
                quarantine.append(reason)
    return valid_rows, quarantine


def decode_frame(
    sdk_exe: Path | None,
    row: dict,
    cache_dir: Path,
    set_hash: str,
    emissivity: float,
    reflected_temp: float,
    humidity: float,
    distance: float,
    tiff_unit: str,
    tiff_scale: float,
    tiff_offset: float,
) -> tuple[bool, Path, int, int, int, str | None]:
    """Decode one image into the shared float32 Celsius cache."""
    src = Path(row["SourceFile"])
    vendor = str(row.get("SensorVendor", "DJI")).upper()
    width, height = int(row.get("ImageWidth") or 0), int(row.get("ImageHeight") or 0)
    digest = file_sha256_short(src)
    dst = cache_dir / f"{digest}_{set_hash}.raw"

    if width > 0 and height > 0 and dst.exists() and dst.stat().st_size == width * height * 4:
        return True, dst, dst.stat().st_size, width, height, None

    try:
        if vendor == "DJI":
            ok, decoded, nbytes = decode_one(
                sdk_exe, src, cache_dir, set_hash,
                emissivity, reflected_temp, humidity, distance,
            )
            if not ok:
                return False, decoded, 0, width, height, "DJI Thermal SDK decode failed or SDK executable is missing."
            if width <= 0 or height <= 0 or width * height * 4 != nbytes:
                if nbytes == 640 * 512 * 4:
                    width, height = 640, 512
                elif nbytes == 1280 * 1024 * 4:
                    width, height = 1280, 1024
                else:
                    return False, decoded, nbytes, width, height, f"DJI decoder returned unexpected float32 byte count: {nbytes}."
            return True, decoded, nbytes, width, height, None

        if vendor == "FLIR":
            array = decode_flir_jpeg(
                src, emissivity=emissivity, reflected_temp_c=reflected_temp,
                humidity_pct=humidity, distance_m=distance,
            )
        elif vendor == "TIFF":
            array = decode_tiff(
                src, unit=tiff_unit, scale=tiff_scale, offset=tiff_offset,
                emissivity=emissivity, reflected_temp_c=reflected_temp,
                humidity_pct=humidity, distance_m=distance,
            )
        else:
            return False, dst, 0, width, height, f"Unsupported sensor vendor: {vendor}"
        if array.shape != (height, width):
            height, width = int(array.shape[0]), int(array.shape[1])
        decoded, width, height = write_float32_cache(array, dst)
        return True, decoded, decoded.stat().st_size, width, height, None
    except Exception as exc:
        return False, dst, 0, width, height, f"{type(exc).__name__}: {exc}"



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
    xu, yu = xd.copy(), yd.copy()
    for _ in range(4):
        f = 1.0 + k1 * (xu * xu + yu * yu)
        xu, yu = xd / f, yd / f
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
            rad = 1.0 + k1 * (xn * xn + yn * yn)
            u = np.rint(cx + fx * xn * rad).astype(np.int32)
            v = np.rint(cy + fx * yn * rad).astype(np.int32)
            inside = ok & (u >= 0) & (u < fw) & (v >= 0) & (v < fh)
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
        ov = (m1 != NODATA) & (m2 != NODATA)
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
    parser.add_argument("--camera-model", default="auto", help="Auto-detect model or enter an explicit model override")
    parser.add_argument("--sensor-vendor", choices=("auto", "dji", "flir", "tiff"), default="auto")
    parser.add_argument("--tiff-unit", choices=("auto", "celsius", "kelvin", "raw"), default="auto")
    parser.add_argument("--tiff-scale", type=float, default=1.0, help="Explicit TIFF measurement scale; applies when unit is set manually")
    parser.add_argument("--tiff-offset", type=float, default=0.0, help="Explicit TIFF measurement offset; output unit is °C")
    parser.add_argument("--altitude-agl-fallback-m", type=float, default=0.0, help="Known fallback AGL for FLIR/TIFF sources without relative altitude metadata; 0 disables fallback")
    parser.add_argument("--fallback-gimbal-yaw-deg", type=float, default=0.0)
    parser.add_argument("--fallback-gimbal-pitch-deg", type=float, default=-90.0)
    parser.add_argument("--fallback-gimbal-roll-deg", type=float, default=0.0)
    parser.add_argument("--profiles-dir", default="files/calibration_profiles")
    parser.add_argument("--use-calibration-memory", action="store_true")
    parser.add_argument("--k1", type=float, default=-0.20)
    parser.add_argument("--gps-gate-m", type=float, default=2.2)
    parser.add_argument("--emissivity", type=float, default=0.95)
    parser.add_argument("--reflected-temp", type=float, default=25.0)
    parser.add_argument("--humidity", type=float, default=50.0)
    parser.add_argument("--distance", type=float, default=25.0)
    parser.add_argument("--seam-blend-px", type=int, default=5)
    parser.add_argument("--max-features", type=int, default=450, help="Max SIFT features per frame")
    parser.add_argument("--ties-per-pair", type=int, default=8, help="Max tie points sampled per matched pair for BA")
    parser.add_argument("--matcher", choices=("hybrid", "sift", "eloftr"), default="hybrid", help="Feature matcher: hybrid runs fast Wallis-SIFT + eLoFTR ONNX fallback on weak/disconnected frames")
    parser.add_argument("--workers", type=int, default=8)
    parser.add_argument("--correct-offsets", action="store_true", help="Solve zero-mean per-frame thermal offsets and save separate corrected COG")
    parser.add_argument("--debug-layers", action="store_true", help="Also emit continuous/mask/coverage/source_index layers")
    parser.add_argument("--cache-dir", default="", help="Optional shared decoded raw cache dir (content-hashed)")
    args = parser.parse_args()
    if args.surface_resolution_m <= 0 or args.surface_support_radius_m <= 0 or args.surface_max_ties <= 0:
        raise SystemExit("Surface resolution, support radius, and tie cap must be positive.")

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
    # Treat visible settings as operator inputs, not silently clipped constants.
    if not math.isfinite(args.emissivity) or not 0.0 < args.emissivity <= 1.0:
        raise SystemExit("Emissivity must be greater than 0 and at most 1.")
    if not math.isfinite(args.humidity) or not 0.0 <= args.humidity <= 100.0:
        raise SystemExit("Humidity must be between 0 and 100%.")
    if not math.isfinite(args.distance) or args.distance <= 0:
        raise SystemExit("Object distance must be a positive number of metres.")
    if not all(math.isfinite(v) for v in (
        args.reflected_temp, args.tiff_scale, args.tiff_offset,
        args.altitude_agl_fallback_m, args.fallback_gimbal_yaw_deg,
        args.fallback_gimbal_pitch_deg, args.fallback_gimbal_roll_deg,
    )):
        raise SystemExit("Temperature, TIFF calibration and pose settings must be finite numbers.")
    if args.altitude_agl_fallback_m < 0:
        raise SystemExit("Fallback AGL altitude cannot be negative.")
    set_h = settings_hash(
        args.emissivity, args.reflected_temp, args.humidity, args.distance,
        args.sensor_vendor, args.tiff_unit, args.tiff_scale, args.tiff_offset,
    )

    # 1. Metadata scan
    t1 = time.time()
    print(f"[1/6] Scanning XMP metadata in {input_dir}…", flush=True)
    rows, quar_entries = extract_metadata(
        input_dir, args.start, args.limit, args.workers,
        sensor_vendor=args.sensor_vendor,
        altitude_agl_fallback_m=args.altitude_agl_fallback_m,
        fallback_yaw_deg=args.fallback_gimbal_yaw_deg,
        fallback_pitch_deg=args.fallback_gimbal_pitch_deg,
        fallback_roll_deg=args.fallback_gimbal_roll_deg,
    )
    timings["metadata_s"] = round(time.time() - t1, 2)
    if not rows:
        quar_path.write_text(json.dumps({"entries": quar_entries}, indent=2), encoding="utf-8")
        raise SystemExit("No valid nadir frames found after metadata validation.")

    mean_lat = sum(r["GPSLatitude"] for r in rows) / len(rows)
    mean_lon = sum(r["GPSLongitude"] for r in rows) / len(rows)
    zone = max(1, min(60, int((mean_lon + 180.0) // 6) + 1))
    epsg = (32600 if mean_lat >= 0.0 else 32700) + zone
    print(f"      Valid nadir frames: {len(rows)} | Quarantined: {len(quar_entries)} | EPSG:{epsg} ({timings['metadata_s']}s)", flush=True)

    # 2. Format-aware radiometric decode; every cache stores float32 Celsius.
    t2 = time.time()
    required_vendors = sorted({str(row.get("SensorVendor", "UNKNOWN")).upper() for row in rows})
    if len(required_vendors) > 1:
        raise SystemExit(
            f"Mixed sensor vendors/formats detected in one flight: {required_vendors}. "
            "Split into separate datasets so each sensor uses its own calibration and optics."
        )
    needs_dji = "DJI" in required_vendors
    sdk_exe = resolve_dji_irp() if needs_dji else None
    print(
        f"[2/6] Decoding {len(rows)} frames as {required_vendors[0]} "
        f"(cache key={set_h}, DJI SDK={'found' if sdk_exe else ('not needed' if not needs_dji else 'MISSING')})…",
        flush=True,
    )
    kept_rows = []
    raw_paths: dict[str, Path] = {}
    with ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
        futs = {
            pool.submit(
                decode_frame, sdk_exe, row, cache_dir, set_h,
                args.emissivity, args.reflected_temp, args.humidity, args.distance,
                args.tiff_unit, args.tiff_scale, args.tiff_offset,
            ): row
            for row in rows
        }
        for fut in as_completed(futs):
            row = futs[fut]
            ok, dst, nbytes, dec_w, dec_h, error = fut.result()
            if ok:
                row["ImageWidth"], row["ImageHeight"] = dec_w, dec_h
                raw_paths[row["SourceFile"]] = dst
                kept_rows.append(row)
            else:
                quar_entries.append({
                    "file_name": row["FileName"],
                    "reason": error or "radiometric_decode_failed",
                })
    kept_rows.sort(key=lambda row: row["FileName"])
    quar_path.write_text(json.dumps({"entries": quar_entries}, indent=2), encoding="utf-8")
    rows = kept_rows
    n = len(rows)
    timings["decode_s"] = round(time.time() - t2, 2)
    if n == 0:
        reasons = "; ".join(entry.get("reason", "unknown decode failure") for entry in quar_entries[-8:])
        raise SystemExit(f"All thermal frames failed radiometric decoding. Last reasons: {reasons}")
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
    normalized_models = sorted({normalize_model(row.get("Model")) for row in rows} - {"UNKNOWN"})
    raw_models = sorted({
        str(row.get("ModelRaw") or row.get("Model") or "").strip()
        for row in rows
        if str(row.get("ModelRaw") or row.get("Model") or "").strip().upper() not in ("UNKNOWN", "FLIR UNKNOWN")
    })
    camera_override_text = str(args.camera_model or "auto").strip()
    camera_override = normalize_model(camera_override_text) if camera_override_text.lower() != "auto" else "UNKNOWN"
    if camera_override_text.lower() != "auto":
        camera_model = camera_override if camera_override != "UNKNOWN" else camera_override_text
        camera_model_source = "explicit GUI/CLI override"
    elif len(normalized_models) == 1:
        camera_model = normalized_models[0]
        camera_model_source = "recognized image metadata"
    elif len(normalized_models) > 1 or len(raw_models) > 1:
        raise SystemExit(
            f"Mixed camera models detected in one flight: {normalized_models or raw_models}. "
            "Split by camera before processing."
        )
    elif raw_models:
        camera_model = raw_models[0]
        camera_model_source = "camera name in image metadata; manual optics calibration required"
    else:
        camera_model = "UNKNOWN"
        camera_model_source = "unknown; manual optics fallback required"
    profiles_dir = Path(args.profiles_dir)
    if not profiles_dir.is_absolute():
        profiles_dir = (Path(__file__).resolve().parent.parent / profiles_dir).resolve()
    learned_profile = None
    if args.use_calibration_memory and camera_model != "UNKNOWN":
        try:
            from calibration_memory import load_profile
            learned_profile = load_profile(camera_model, profiles_dir)
        except Exception as exc:
            print(f"      [warn] Learned camera profile unavailable: {type(exc).__name__}: {exc}", flush=True)
    spec_fx, spec_fx_source = nominal_fx_px(camera_model, fw, fh)
    if args.fx_source == "manual":
        fx = float(args.fx) * (fw / 640.0)
        fx_source = "manual fallback value scaled to decoded image width"
    elif spec_fx is not None:
        fx = float(spec_fx)
        fx_source = spec_fx_source
    else:
        fx = float(args.fx) * (fw / 640.0)
        fx_source = "manual fallback; no manufacturer thermal DFOV available for this model"
        if args.fx_source == "spec":
            print(f"      [warn] No documented thermal DFOV for {camera_model}; using configured manual fx fallback.", flush=True)
    cx, cy = fw * 0.5, fh * 0.5
    k1 = float(learned_profile.get("k1", args.k1)) if learned_profile else float(args.k1)
    print(f"      Camera: {camera_model} ({camera_model_source}); optics fx={fx:.3f}px ({fx_source}); k1={k1:.5f}" +
          (f"; approved profile learned from {learned_profile.get('runs_learned', 0)} run(s)" if learned_profile else ""), flush=True)

    is_turnaround = np.zeros(n, dtype=bool)
    for i in range(n):
        dp = ang_diff_deg(yaw[i], yaw[i - 1]) if i > 0 else 0.0
        dn = ang_diff_deg(yaw[i], yaw[i + 1]) if i < n - 1 else 0.0
        if max(dp, dn) > 20.0:
            is_turnaround[i] = True

    # 1-frame buffer around every turnaround marks end-of-strip transition frames
    near_turn = is_turnaround.copy()
    if n > 1:
        near_turn[1:] |= is_turnaround[:-1]
        near_turn[:-1] |= is_turnaround[1:]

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

    def _extract_one(idx_r):
        idx_, r_ = idx_r
        raw_path = decoded_frame_path(r_, raw_paths)
        raw = (np.memmap(raw_path, dtype=np.float32, mode="r", shape=(fh, fw))
               if n > 450 else np.fromfile(raw_path, dtype=np.float32).reshape((fh, fw)))
        u8, feature_mask, _ = matching_image_from_temperature(raw)
        kps, des = cv2.SIFT_create(nfeatures=max(150, int(args.max_features))).detectAndCompute(u8, feature_mask)
        if kps:
            pts = np.array([k.pt for k in kps], dtype=np.float64)
            kn = undistort_norm(pts, cx, cy, fx, k1)
        else:
            pts = np.zeros((0, 2), dtype=np.float64)
            kn = np.zeros((0, 2), dtype=np.float64)
        return idx_, (raw if n <= 450 else None), (u8 if n <= 450 else None), pts, kn, des

    kps_px = [None] * n
    kps_norm = [None] * n
    descs = [None] * n
    raw_cache_mem: list[np.ndarray | None] = [None] * n if n <= 450 else []
    wallis_cache_mem: list[np.ndarray | None] = [None] * n if n <= 450 else []

    @lru_cache(maxsize=128)
    def _raw_memmap_for_frame(frame_index: int) -> np.ndarray:
        """Keep at most 128 file-backed thermal rasters open during large runs."""
        raw_path = decoded_frame_path(rows[int(frame_index)], raw_paths)
        expected_bytes = fw * fh * np.dtype(np.float32).itemsize
        if raw_path.stat().st_size != expected_bytes:
            raise ValueError(f"Decoded frame has unexpected size: {raw_path}")
        return np.memmap(raw_path, dtype=np.float32, mode="r", shape=(fh, fw))

    def get_raw_frame(frame_index: int) -> np.ndarray:
        if raw_cache_mem:
            return raw_cache_mem[int(frame_index)]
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
    max_fp = float(max(math.hypot((cx / fx) * a, (cy / fx) * a) for a in alt))
    tree = cKDTree(coords_en)
    cand_pairs = []
    seen_p = set()
    for i in range(n):
        idxs = [j for j in tree.query_ball_point(coords_en[i], r=max_fp * 1.9) if j > i]
        idxs.sort(key=lambda j: (0 if j == i + 1 else 1, float(np.hypot(le[j] - le[i], ln[j] - ln[i]))))
        for j in idxs[:6]:
            key = (i, j)
            if key not in seen_p:
                seen_p.add(key)
                cand_pairs.append(key)

    r_c2ws_init = [build_r_c2w(yaw[i], pitch[i], roll[i]) for i in range(n)]

    def _proj_norm_world(i_idx: int, pts_n: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
        dirs = np.column_stack([pts_n, np.ones(len(pts_n))]) @ r_c2ws_init[i_idx].T
        t = -alt[i_idx] / np.minimum(dirs[:, 2], -1e-4)
        return le[i_idx] + dirs[:, 0] * t, ln[i_idx] + dirs[:, 1] * t

    def _match_one_pair(pair):
        i, j = pair
        di, dj = descs[i], descs[j]
        if di is None or dj is None or len(di) < 15 or len(dj) < 15:
            return None
        knn = cv2.BFMatcher(cv2.NORM_L2).knnMatch(di, dj, k=2)
        pi, pj, ui, uj = [], [], [], []
        for pr in knn:
            if len(pr) == 2 and pr[0].distance < 0.72 * pr[1].distance:
                pi.append(kps_norm[i][pr[0].queryIdx])
                pj.append(kps_norm[j][pr[0].trainIdx])
                ui.append(kps_px[i][pr[0].queryIdx])
                uj.append(kps_px[j][pr[0].trainIdx])
        if len(pi) < 12:
            return None
        pi, pj = np.array(pi, dtype=np.float64), np.array(pj, dtype=np.float64)
        ui, uj = np.array(ui, dtype=np.float64), np.array(uj, dtype=np.float64)
        wi_e, wi_n = _proj_norm_world(i, pi)
        wj_e, wj_n = _proj_norm_world(j, pj)
        gate = np.hypot(wi_e - wj_e, wi_n - wj_n) <= args.gps_gate_m
        if int(gate.sum()) < 10:
            return None
        pi, pj, ui, uj = pi[gate], pj[gate], ui[gate], uj[gate]
        M, inl = cv2.estimateAffinePartial2D(
            pi.astype(np.float32), pj.astype(np.float32),
            method=cv2.RANSAC, ransacReprojThreshold=0.015,
        )
        if M is None or inl is None or int(inl.sum()) < 10:
            return None
        mask = inl.ravel() == 1
        pi_in, pj_in, ui_in, uj_in = pi[mask], pj[mask], ui[mask], uj[mask]
        wi_e, wi_n = _proj_norm_world(i, pi_in)
        wj_e, wj_n = _proj_norm_world(j, pj_in)
        de_m, dn_m = float(np.median(wi_e - wj_e)), float(np.median(wi_n - wj_n))
        mad = float(np.median(np.hypot((wi_e - wj_e) - de_m, (wi_n - wj_n) - dn_m)))
        periodic_risk = detect_periodic_shift_risk(wi_e - wj_e, wi_n - wj_n)
        if periodic_risk or mad > 0.30 or math.hypot(de_m, dn_m) > args.gps_gate_m:
            return None
        # Compute inter-frame temperature differences at matched tie points (Section 2)
        ri, rj = get_raw_frame(i), get_raw_frame(j)
        ti_vals = ri[np.clip(np.round(ui_in[:, 1]).astype(np.int32), 0, fh - 1), np.clip(np.round(ui_in[:, 0]).astype(np.int32), 0, fw - 1)]
        tj_vals = rj[np.clip(np.round(uj_in[:, 1]).astype(np.int32), 0, fh - 1), np.clip(np.round(uj_in[:, 0]).astype(np.int32), 0, fw - 1)]
        valid_ties = (np.isfinite(ti_vals) & np.isfinite(tj_vals) &
                      (ti_vals > -273.15) & (tj_vals > -273.15) &
                      (ti_vals != NODATA) & (tj_vals != NODATA))
        if int(valid_ties.sum()) < 10:
            return None
        pi_in, pj_in = pi_in[valid_ties], pj_in[valid_ties]
        ti_vals, tj_vals = ti_vals[valid_ties], tj_vals[valid_ties]
        tdiffs = np.abs(ti_vals - tj_vals)
        stride = max(1, len(pi_in) // max(4, int(args.ties_per_pair)))
        ti_s = ti_vals[::stride].astype(np.float64)
        tj_s = tj_vals[::stride].astype(np.float64)
        return i, j, pi_in[::stride], pj_in[::stride], tdiffs, (ti_s - tj_s)

    tie_i_l, tie_j_l, tie_pi_l, tie_pj_l, tdiff_l, tsigned_l = [], [], [], [], [], []
    edge_pairs: list[tuple[int, int]] = []
    deg = np.zeros(n, dtype=np.int32)
    with ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
        for res in pool.map(_match_one_pair, cand_pairs):
            if res is None:
                continue
            i, j, p1s, p2s, td, ts = res
            for p1, p2 in zip(p1s, p2s):
                tie_i_l.append(i)
                tie_j_l.append(j)
                tie_pi_l.append(p1)
                tie_pj_l.append(p2)
            tdiff_l.append(td)
            tsigned_l.append(ts)
            edge_pairs.append((i, j))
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
            sess = ort.InferenceSession(str(eloftr_model), providers=["CPUExecutionProvider"])
            for i, j in weak_pairs[:24]:
                ui_e = wallis_cache_mem[i] if wallis_cache_mem else None
                uj_e = wallis_cache_mem[j] if wallis_cache_mem else None
                if ui_e is None:
                    r_tmp = get_raw_frame(i)
                    ui_e, _, _ = matching_image_from_temperature(r_tmp)
                if uj_e is None:
                    r_tmp = get_raw_frame(j)
                    uj_e, _, _ = matching_image_from_temperature(r_tmp)
                mk0, mk1 = match_pair_eloftr(sess, ui_e, uj_e, max_matches=128)
                if len(mk0) < 12:
                    continue
                pi = undistort_norm(mk0, cx, cy, fx, k1)
                pj = undistort_norm(mk1, cx, cy, fx, k1)
                wi_e, wi_n = _proj_norm_world(i, pi)
                wj_e, wj_n = _proj_norm_world(j, pj)
                gate = np.hypot(wi_e - wj_e, wi_n - wj_n) <= args.gps_gate_m
                if int(gate.sum()) < 10:
                    continue
                pi, pj, ui_in, uj_in = pi[gate], pj[gate], mk0[gate], mk1[gate]
                M, inl = cv2.estimateAffinePartial2D(
                    pi.astype(np.float32), pj.astype(np.float32),
                    method=cv2.RANSAC, ransacReprojThreshold=0.015,
                )
                if M is None or inl is None or int(inl.sum()) < 10:
                    continue
                mask = inl.ravel() == 1
                pi_in, pj_in, ui_in, uj_in = pi[mask], pj[mask], ui_in[mask], uj_in[mask]
                wi_e, wi_n = _proj_norm_world(i, pi_in)
                wj_e, wj_n = _proj_norm_world(j, pj_in)
                de_m, dn_m = float(np.median(wi_e - wj_e)), float(np.median(wi_n - wj_n))
                mad = float(np.median(np.hypot((wi_e - wj_e) - de_m, (wi_n - wj_n) - dn_m)))
                if detect_periodic_shift_risk(wi_e - wj_e, wi_n - wj_n) or mad > 0.30:
                    continue
                ri, rj = get_raw_frame(i), get_raw_frame(j)
                ti_vals = ri[np.clip(np.round(ui_in[:, 1]).astype(np.int32), 0, fh - 1), np.clip(np.round(ui_in[:, 0]).astype(np.int32), 0, fw - 1)]
                tj_vals = rj[np.clip(np.round(uj_in[:, 1]).astype(np.int32), 0, fh - 1), np.clip(np.round(uj_in[:, 0]).astype(np.int32), 0, fw - 1)]
                valid_ties = (np.isfinite(ti_vals) & np.isfinite(tj_vals) &
                              (ti_vals > -273.15) & (tj_vals > -273.15) &
                              (ti_vals != NODATA) & (tj_vals != NODATA))
                if int(valid_ties.sum()) < 10:
                    continue
                pi_in, pj_in = pi_in[valid_ties], pj_in[valid_ties]
                ti_vals, tj_vals = ti_vals[valid_ties], tj_vals[valid_ties]
                stride = max(1, len(pi_in) // max(4, int(args.ties_per_pair)))
                for p1, p2 in zip(pi_in[::stride], pj_in[::stride]):
                    tie_i_l.append(i)
                    tie_j_l.append(j)
                    tie_pi_l.append(p1)
                    tie_pj_l.append(p2)
                tdiff_l.append(np.abs(ti_vals - tj_vals))
                tsigned_l.append(ti_vals[::stride].astype(np.float64) - tj_vals[::stride].astype(np.float64))
                edge_pairs.append((i, j))
                deg[i] += 1
                deg[j] += 1
                eloftr_fallback_pairs += 1
        except Exception as exc:
            print(f"      [warn] eLoFTR fallback skipped: {exc}", flush=True)

    num_comps = count_connected_components(n, edge_pairs)
    tie_i = np.array(tie_i_l, dtype=np.int32)
    tie_j = np.array(tie_j_l, dtype=np.int32)
    tie_pi = np.array(tie_pi_l, dtype=np.float64) if tie_pi_l else np.zeros((0, 2))
    tie_pj = np.array(tie_pj_l, dtype=np.float64) if tie_pj_l else np.zeros((0, 2))
    all_tdiff = np.concatenate(tdiff_l) if tdiff_l else np.array([0.0], dtype=np.float32)
    all_tsigned = np.concatenate(tsigned_l) if tsigned_l else np.array([0.0], dtype=np.float64)
    timings["matching_s"] = round(time.time() - t3, 2)
    print(
        f"      Matched {len(tie_i)} ties across {len(edge_pairs)} pairs ({num_comps} comp, eLoFTR fallback={eloftr_fallback_pairs}) in {timings['matching_s']}s\n"
        f"      Tie temp diff: med={np.median(all_tdiff):.2f}°C, p90={np.percentile(all_tdiff, 90):.2f}°C, max={all_tdiff.max():.2f}°C",
        flush=True,
    )

    # 4. Sparse 3-DOF Pose Graph + 1 shared global scale BA (uses same R_c2w as renderer)
    t4 = time.time()
    x0 = np.zeros(3 * n + 1, dtype=np.float64)
    yaw_rad = np.radians(yaw)
    for i in range(n):
        x0[3 * i : 3 * i + 3] = [le[i], ln[i], yaw_rad[i]]
    x0[3 * n] = 1.0

    w_pos_f = np.where(near_turn | (deg <= 3), 3.20, 1.20)
    w_yaw_f = np.where(near_turn | (deg <= 3), 6.5, 3.0)
    w_scale_global = 8.0
    seq_prev = np.array([i - 1 for i in range(1, n) if not is_turnaround[i] and not is_turnaround[i - 1]], dtype=np.int32)
    seq_curr = seq_prev + 1
    w_yaw_smooth = 4.0

    m_pr = np.array([build_pitch_roll_matrix(pitch[i], roll[i]) for i in range(n)], dtype=np.float64)

    def solve_ba(ti: np.ndarray, tj: np.ndarray, tpi: np.ndarray, tpj: np.ndarray, init: np.ndarray):
        def proj(params, idx, pts):
            """Vectorized exact match to `build_r_c2w(yaw, pitch, roll)` used by the renderer."""
            s_g = params[3 * n]
            rx, ry = pts[:, 0], pts[:, 1]
            m = m_pr[idx]
            e2 = m[:, 0, 0] * rx + m[:, 0, 1] * ry + m[:, 0, 2]
            n2 = m[:, 1, 0] * rx + m[:, 1, 1] * ry + m[:, 1, 2]
            u2 = m[:, 2, 0] * rx + m[:, 2, 1] * ry + m[:, 2, 2]
            yaw_i = params[3 * idx + 2]
            cy, sy = np.cos(yaw_i), np.sin(yaw_i)
            de = cy * e2 + sy * n2
            dn = -sy * e2 + cy * n2
            t = -(alt[idx] * s_g) / np.minimum(u2, -1e-4)
            return params[3 * idx] + de * t, params[3 * idx + 1] + dn * t

        def residuals(params):
            e1, n1 = proj(params, ti, tpi)
            e2, n2 = proj(params, tj, tpj)
            r_tie = np.empty(2 * len(ti), dtype=np.float64)
            r_tie[0::2] = e1 - e2
            r_tie[1::2] = n1 - n2
            r_pe = w_pos_f * (params[0 : 3 * n : 3] - le)
            r_pn = w_pos_f * (params[1 : 3 * n : 3] - ln)
            dy = np.arctan2(np.sin(params[2 : 3 * n : 3] - yaw_rad), np.cos(params[2 : 3 * n : 3] - yaw_rad))
            r_yw = w_yaw_f * dy
            r_sg = np.array([w_scale_global * (params[3 * n] - 1.0)])
            if len(seq_prev) > 0:
                d_opt = np.arctan2(
                    np.sin(params[3 * seq_curr + 2] - params[3 * seq_prev + 2]),
                    np.cos(params[3 * seq_curr + 2] - params[3 * seq_prev + 2]),
                )
                d_gps = np.arctan2(
                    np.sin(yaw_rad[seq_curr] - yaw_rad[seq_prev]),
                    np.cos(yaw_rad[seq_curr] - yaw_rad[seq_prev]),
                )
                r_ys = w_yaw_smooth * np.arctan2(np.sin(d_opt - d_gps), np.cos(d_opt - d_gps))
                return np.concatenate([r_tie, r_pe, r_pn, r_yw, r_sg, r_ys])
            return np.concatenate([r_tie, r_pe, r_pn, r_yw, r_sg])

        m_tie = 2 * len(ti)
        m_ys = len(seq_prev)
        sp = lil_matrix((m_tie + 3 * n + 1 + m_ys, 3 * n + 1), dtype=np.int8)
        rows_idx = np.arange(len(ti))
        for k in range(3):
            sp[2 * rows_idx, 3 * ti + k] = 1
            sp[2 * rows_idx + 1, 3 * ti + k] = 1
            sp[2 * rows_idx, 3 * tj + k] = 1
            sp[2 * rows_idx + 1, 3 * tj + k] = 1
        sp[0:m_tie, 3 * n] = 1
        for i in range(n):
            sp[m_tie + i, 3 * i] = 1
            sp[m_tie + n + i, 3 * i + 1] = 1
            sp[m_tie + 2 * n + i, 3 * i + 2] = 1
        sp[m_tie + 3 * n, 3 * n] = 1
        base_ys = m_tie + 3 * n + 1
        for k_s in range(m_ys):
            sp[base_ys + k_s, 3 * seq_prev[k_s] + 2] = 1
            sp[base_ys + k_s, 3 * seq_curr[k_s] + 2] = 1
        lb = np.full(3 * n + 1, -np.inf)
        ub = np.full(3 * n + 1, np.inf)
        lb[3 * n], ub[3 * n] = 0.88, 1.15
        res = least_squares(residuals, init, bounds=(lb, ub), jac_sparsity=sp, loss="soft_l1", f_scale=0.12, max_nfev=30)
        rf = residuals(res.x)[:m_tie]
        return res.x, np.hypot(rf[0::2], rf[1::2])

    opt3 = x0.copy()
    err0 = np.array([], dtype=np.float64)
    err1 = np.array([], dtype=np.float64)
    pruned_ties = 0
    ba_tie_i, ba_tie_j = tie_i, tie_j
    if len(tie_i) >= 10:
        print("[4/6] Running 2-stage 3-DOF + global-scale Bundle Adjustment…", flush=True)
        c0, s0 = np.cos(x0[2 : 3 * n : 3]), np.sin(x0[2 : 3 * n : 3])
        err0 = np.hypot(
            (x0[3 * tie_i] + alt[tie_i] * (c0[tie_i] * tie_pi[:, 0] - s0[tie_i] * tie_pi[:, 1]))
            - (x0[3 * tie_j] + alt[tie_j] * (c0[tie_j] * tie_pj[:, 0] - s0[tie_j] * tie_pj[:, 1])),
            (x0[3 * tie_i + 1] + alt[tie_i] * (-s0[tie_i] * tie_pi[:, 0] - c0[tie_i] * tie_pi[:, 1]))
            - (x0[3 * tie_j + 1] + alt[tie_j] * (-s0[tie_j] * tie_pj[:, 0] - c0[tie_j] * tie_pj[:, 1])),
        )
        opt1, e1 = solve_ba(tie_i, tie_j, tie_pi, tie_pj, x0)
        keep = e1 <= max(0.35, 3.5 * float(np.median(e1)))
        pruned_ties = int((~keep).sum())
        if int(keep.sum()) >= 10:
            ba_tie_i, ba_tie_j = tie_i[keep], tie_j[keep]
            opt3, err1 = solve_ba(ba_tie_i, ba_tie_j, tie_pi[keep], tie_pj[keep], opt1)
        else:
            opt3, err1 = opt1, e1
    else:
        print(f"[warn] Only {len(tie_i)} tie point(s) (< 10); skipping BA — alignment error not measured.", flush=True)  # no false accuracy
    global_scale = float(opt3[3 * n])
    centers = np.column_stack([opt3[0 : 3 * n : 3], opt3[1 : 3 * n : 3], alt * global_scale])
    yaws_opt = np.degrees(opt3[2 : 3 * n : 3])
    r_c2ws = [build_r_c2w(yaws_opt[i], pitch[i], roll[i]) for i in range(n)]
    gps_shift = np.hypot(centers[:, 0] - le, centers[:, 1] - ln)

    # Capture row/frame diagnostics while all matching and calibration arrays are resident.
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
            "pitch_deg": float(pitch[frame_idx]), "roll_deg": float(roll[frame_idx]),
            "gps_shift_m": float(gps_shift[frame_idx]),
            "keypoint_count": int(len(kps_px[frame_idx])) if kps_px[frame_idx] is not None else 0,
            "matched_pair_degree": int(deg[frame_idx]),
            "accepted_tie_count": int(tie_incidence[frame_idx]),
            "rendered": bool(not (bool((~near_turn).any()) and near_turn[frame_idx])),
        })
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

    # Reuse accepted ties/solved poses; no extra image decoding or feature matching.
    t_surface = time.time()
    sparse_surface = None
    surface_diagnostics = {"requested": args.surface_model, "candidate_ties": int(len(tie_i)),
                           "sampled_ties": 0, "accepted_points": 0, "observed_cells": 0, "supported_cells": 0}
    if args.surface_model == "sparse-3d" and len(tie_i) >= 20:
        xyz_sparse, tri_diag = triangulate_tie_points(
            centers, r_c2ws, tie_i, tie_j, tie_pi, tie_pj,
            min_ray_angle_deg=args.surface_min_ray_angle_deg,
            max_ray_gap_m=args.surface_max_ray_gap_m, max_points=args.surface_max_ties,
        )
        surface_diagnostics.update(tri_diag)
        sparse_surface = build_sparse_height_grid(
            xyz_sparse, resolution_m=args.surface_resolution_m,
            support_radius_m=args.surface_support_radius_m,
        )
        if sparse_surface is not None:
            surface_diagnostics.update({"status": "active", "observed_cells": sparse_surface["observed_cells"],
                                        "supported_cells": sparse_surface["supported_cells"]})
            print(f"      Sparse 3D surface: {len(xyz_sparse)}/{surface_diagnostics['sampled_ties']} "
                  f"triangulated ties, {sparse_surface['observed_cells']} observed cells "
                  f"({time.time() - t_surface:.2f}s; no additional image matching)", flush=True)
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
    timings["bundle_adjust_s"] = round(time.time() - t4, 2)
    if len(err1) > 0:
        print(
            f"      Before: med={np.median(err0)*100:.2f} cm | After: med={np.median(err1)*100:.2f} cm, "
            f"p90={np.percentile(err1, 90)*100:.2f} cm, p99={np.percentile(err1, 99)*100:.2f} cm "
            f"(scale={global_scale:.4f}, pruned={pruned_ties}, {timings['bundle_adjust_s']}s)",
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

    # 5. Lightweight dual render (NO telemetry-only render unless --debug-layers)
    t5 = time.time()
    print("[5/6] Rendering temperature map + display-only seam blend…", flush=True)
    gsd = float(args.gsd)
    corners_norm = undistort_norm(
        np.array([[0, 0], [fw - 1, 0], [fw - 1, fh - 1], [0, fh - 1]], dtype=np.float64),
        cx, cy, fx, k1,
    )
    has_straight = bool((~near_turn).any())
    render_indices = [i for i in range(n) if not (has_straight and near_turn[i])]
    skipped_turnarounds = n - len(render_indices)
    if skipped_turnarounds > 0:
        print(f"      Skipping {skipped_turnarounds} turnaround/transition frame(s) in render for clean borders.", flush=True)
    boxes = []
    for i in range(n):
        dirs = np.column_stack([corners_norm, np.ones(4)]) @ r_c2ws[i].T
        t = intersect_rays_with_surface(centers[i], dirs, sparse_surface)
        boxes.append(centers[i, :2] + dirs[:, :2] * t[:, None])
    min_e = min(boxes[i][:, 0].min() for i in render_indices)
    max_e = max(boxes[i][:, 0].max() for i in render_indices)
    min_n = min(boxes[i][:, 1].min() for i in render_indices)
    max_n = max(boxes[i][:, 1].max() for i in render_indices)
    W = int(math.ceil((max_e - min_e) / gsd))
    H_px = int(math.ceil((max_n - min_n) / gsd))

    meas = np.full((H_px, W), NODATA, dtype=np.float32)
    meas_corr = np.full((H_px, W), NODATA, dtype=np.float32) if args.correct_offsets else None
    src_idx = np.full((H_px, W), np.iinfo(np.uint32).max, dtype=np.uint32)
    best_cost = np.full((H_px, W), np.inf, dtype=np.float32)
    cov = np.zeros((H_px, W), dtype=np.uint16) if args.debug_layers else None

    for i in render_indices:
        r = rows[i]
        raw = get_raw_frame(i)
        b = boxes[i]
        x0_ = max(0, int(math.floor((b[:, 0].min() - min_e) / gsd)))
        x1_ = min(W, int(math.ceil((b[:, 0].max() - min_e) / gsd)))
        y0_ = max(0, int(math.floor((max_n - b[:, 1].max()) / gsd)))
        y1_ = min(H_px, int(math.ceil((max_n - b[:, 1].min()) / gsd)))
        if x1_ <= x0_ or y1_ <= y0_:
            continue
        gx, gy = np.meshgrid(np.arange(x0_, x1_), np.arange(y0_, y1_))
        we = min_e + (gx + 0.5) * gsd
        wn = max_n - (gy + 0.5) * gsd
        ci = centers[i]
        rw2c = r_c2ws[i].T
        surface_z = sample_surface_height(sparse_surface, we, wn)
        de, dn, dz = we - float(ci[0]), wn - float(ci[1]), surface_z - float(ci[2])
        pcx = rw2c[0, 0] * de + rw2c[0, 1] * dn + rw2c[0, 2] * dz
        pcy = rw2c[1, 0] * de + rw2c[1, 1] * dn + rw2c[1, 2] * dz
        pcz = rw2c[2, 0] * de + rw2c[2, 1] * dn + rw2c[2, 2] * dz
        front = pcz > 1.0
        inv_z = np.where(front, 1.0 / np.maximum(pcz, 1.0), 0.0)
        xu, yu = pcx * inv_z, pcy * inv_z
        f = 1.0 + k1 * (xu * xu + yu * yu)
        u = cx + xu * f * fx
        v = cy + yu * f * fx
        inside = front & (u >= 0) & (v >= 0) & (u < fw) & (v < fh)
        if not inside.any():
            continue
        iu = np.clip(np.floor(u), 0, fw - 1).astype(np.int32)
        iv = np.clip(np.floor(v), 0, fh - 1).astype(np.int32)
        vals = raw[iv, iu]
        valid_input = np.isfinite(raw) & (raw > -273.15) & (raw != NODATA)
        pv = inside & valid_input[iv, iu] & np.isfinite(vals)
        if cov is not None:
            sc = cov[y0_:y1_, x0_:x1_]
            sc[pv] = np.minimum(65535, sc[pv].astype(np.int32) + 1).astype(np.uint16)

        # Pure geometry-only nadir selection with aisle-aware edge-avoidance weighting:
        # nudges the strip seam smoothly into low-gradient ground aisles (never depends on
        # whether pixel temperature is hot or cold -> zero hotspot-suppression bias!)
        valid_values = raw[valid_input]
        edge_source = np.where(valid_input, raw, float(np.median(valid_values))).astype(np.float32, copy=False)
        gx_e = cv2.Sobel(edge_source, cv2.CV_32F, 1, 0, ksize=3)
        gy_e = cv2.Sobel(edge_source, cv2.CV_32F, 0, 1, ksize=3)
        edge_mag = np.hypot(gx_e, gy_e)
        e_norm = edge_mag[iv, iu] / max(float(np.percentile(edge_mag, 90)), 1.0)
        geom_d2 = (u - cx) ** 2 + (v - cy) ** 2
        cost = (geom_d2 * (1.0 + 0.18 * np.clip(e_norm, 0.0, 2.0))).astype(np.float32)
        sb = best_cost[y0_:y1_, x0_:x1_]
        take = pv & (cost < sb)
        if take.any():
            meas[y0_:y1_, x0_:x1_][take] = vals[take]
            if meas_corr is not None:
                meas_corr[y0_:y1_, x0_:x1_][take] = vals[take] + frame_offsets[i]
            src_idx[y0_:y1_, x0_:x1_][take] = i
            sb[take] = cost[take]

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
            surface_z = sample_surface_height(sparse_surface, we, wn)
            de, dn, dz = we - ci[0], wn - ci[1], surface_z - ci[2]
            pcx = rw2c[0, 0] * de + rw2c[0, 1] * dn + rw2c[0, 2] * dz
            pcy = rw2c[1, 0] * de + rw2c[1, 1] * dn + rw2c[1, 2] * dz
            pcz = rw2c[2, 0] * de + rw2c[2, 1] * dn + rw2c[2, 2] * dz
            xu, yu = pcx / pcz, pcy / pcz
            f = 1.0 + k1 * (xu * xu + yu * yu)
            iu = np.floor(cx + xu * f * fx).astype(np.int32)
            iv = np.floor(cy + yu * f * fx).astype(np.int32)
            ok_b = (iu >= 0) & (iv >= 0) & (iu < fw) & (iv < fh)
            if ok_b.any():
                raw = get_raw_frame(fi_int)
                errs = np.abs(meas[yk[ok_b], xk[ok_b]] - raw[iv[ok_b], iu[ok_b]])
                indep_max_err = max(indep_max_err, float(errs.max()))
                indep_checked += int(ok_b.sum())

    # Narrow seam-collar display-only blend
    collar_px = max(2, int(args.seam_blend_px))
    seam = np.zeros((H_px, W), dtype=bool)
    sh = (src_idx[:, 1:] != src_idx[:, :-1]) & valid_mask[:, 1:] & valid_mask[:, :-1]
    sv = (src_idx[1:, :] != src_idx[:-1, :]) & valid_mask[1:, :] & valid_mask[:-1, :]
    seam[:, 1:] |= sh
    seam[:, :-1] |= sh
    seam[1:, :] |= sv
    seam[:-1, :] |= sv
    dist_seam = distance_transform_edt(~seam).astype(np.float32) if seam.any() else np.full((H_px, W), 999.0, np.float32)
    in_collar = valid_mask & (dist_seam < collar_px)
    blend = meas.copy()
    if in_collar.any():
        b_num = np.zeros((H_px, W), dtype=np.float64)
        b_den = np.zeros((H_px, W), dtype=np.float64)
        for i in render_indices:  # same frames as render
            r = rows[i]
            b = boxes[i]
            x0_ = max(0, int(math.floor((b[:, 0].min() - min_e) / gsd)))
            x1_ = min(W, int(math.ceil((b[:, 0].max() - min_e) / gsd)))
            y0_ = max(0, int(math.floor((max_n - b[:, 1].max()) / gsd)))
            y1_ = min(H_px, int(math.ceil((max_n - b[:, 1].min()) / gsd)))
            if x1_ <= x0_ or y1_ <= y0_ or not in_collar[y0_:y1_, x0_:x1_].any():
                continue
            raw = raw_cache_mem[i] if raw_cache_mem else np.fromfile(decoded_frame_path(r, raw_paths), dtype=np.float32).reshape((fh, fw))
            gx, gy = np.meshgrid(np.arange(x0_, x1_), np.arange(y0_, y1_))
            we = (min_e + (gx + 0.5) * gsd).astype(np.float32)
            wn = (max_n - (gy + 0.5) * gsd).astype(np.float32)
            ci = centers[i]
            rw2c = r_c2ws[i].T
            surface_z = sample_surface_height(sparse_surface, we, wn)
            de, dn, dz = we - float(ci[0]), wn - float(ci[1]), surface_z - float(ci[2])
            pcx = rw2c[0, 0] * de + rw2c[0, 1] * dn + rw2c[0, 2] * dz
            pcy = rw2c[1, 0] * de + rw2c[1, 1] * dn + rw2c[1, 2] * dz
            pcz = rw2c[2, 0] * de + rw2c[2, 1] * dn + rw2c[2, 2] * dz
            front = pcz > 1.0
            inv_z = np.where(front, 1.0 / np.maximum(pcz, 1.0), 0.0)
            xu, yu = pcx * inv_z, pcy * inv_z
            f = 1.0 + k1 * (xu * xu + yu * yu)
            u = cx + xu * f * fx
            v = cy + yu * f * fx
            inside = in_collar[y0_:y1_, x0_:x1_] & front & (u >= 0) & (v >= 0) & (u < fw) & (v < fh)
            if not inside.any():
                continue
            p_lin = cv2.remap(raw, u.astype(np.float32), v.astype(np.float32), cv2.INTER_LINEAR, borderValue=0.0)
            taper = np.clip(dist_seam[y0_:y1_, x0_:x1_] / collar_px, 0.0, 1.0)
            w_cos = 0.5 + 0.5 * np.cos(np.pi * (1.0 - taper))
            wt_win = np.where(src_idx[y0_:y1_, x0_:x1_] == i, 0.5 + 0.5 * w_cos, 0.5 * (1.0 - w_cos))
            agree = np.abs(p_lin - meas[y0_:y1_, x0_:x1_]) <= 8.0
            wt = np.where(inside & agree, wt_win, 0.0).astype(np.float64)
            b_num[y0_:y1_, x0_:x1_] += np.where(wt > 0, p_lin * wt, 0.0)
            b_den[y0_:y1_, x0_:x1_] += wt
        upd = in_collar & (b_den > 1e-6)
        blend[upd] = (b_num[upd] / b_den[upd]).astype(np.float32)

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
    if args.debug_layers:
        c_cont, fill_mask = fill_continuous_narrow(meas, max_dist_px=6)
        filled_px = int((fill_mask == 1).sum())
        write_tif("orthomosaic_continuous_raw_f32.tif", c_cont, "float32", NODATA)
        write_tif("estimated_fill_mask_u8.tif", fill_mask, "uint8", None)
        write_tif("coverage_u16.tif", cov, "uint16", 0)
        write_tif("source_index_u32.tif", src_idx, "uint32", np.iinfo(np.uint32).max)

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
        "solver": "3-DOF per frame (e, n, yaw) + 1 shared global scale",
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
        "vertical_datum": "RelativeAltitudeAGL with sparse reconstructed surface" if sparse_surface is not None else "RelativeAltitudeAGL (flat-plane fallback)",
        "surface_3d": surface_diagnostics,
        "frames_ingested": n,
        "sensor_models": sorted({str(row.get("Model", "unknown")) for row in rows}),
        "camera_model_selected": camera_model,
        "sensor_vendors": required_vendors,
        "radiometric_temperature_unit": "°C (Float32)",
        "radiometric_decoder": {"DJI": "DJI Thermal SDK", "FLIR": "Flyr", "TIFF": "Rasterio tagged units/scale/offset or FLIR Planck tags"}.get(required_vendors[0], "unknown"),
        "camera_model_source": camera_model_source,
        "camera_optics_source": fx_source,
        "learned_camera_profile": learned_profile,
        "image_width": int(fw), "image_height": int(fh),
        "camera_intrinsics": {"fx_px": float(fx), "cx_px": float(cx), "cy_px": float(cy), "k1": float(k1)},
        "source_code_sha256": {
            name: hashlib.sha256(path.read_bytes()).hexdigest()
            for name, path in {
                "heliomap_pipeline.py": Path(__file__),
                "geometry3d.py": Path(__file__).with_name("geometry3d.py"),
                "diagnostics_report.py": Path(__file__).with_name("diagnostics_report.py"),
                "radiometric_decoder.py": Path(__file__).with_name("radiometric_decoder.py"),
            }.items() if path.exists()
        },
        "run_input_context": {"input_dir": str(input_dir), "cache_dir": str(cache_dir),
                              "run_id_requested": args.run_id, "run_id_actual": safe_run_id},
        "processing_settings": {"workers": int(args.workers), "max_features": int(args.max_features),
                                "ties_per_pair": int(args.ties_per_pair), "gps_gate_m": float(args.gps_gate_m),
                                "matcher": args.matcher, "gsd_m": float(gsd),
                                "surface_model": args.surface_model, "surface_max_ties": int(args.surface_max_ties),
                                "surface_resolution_m": float(args.surface_resolution_m),
                                "surface_support_radius_m": float(args.surface_support_radius_m),
                                "debug_layers": bool(args.debug_layers),
                                "sensor_vendor": args.sensor_vendor, "tiff_unit": args.tiff_unit,
                                "tiff_scale": float(args.tiff_scale), "tiff_offset": float(args.tiff_offset),
                                "altitude_agl_fallback_m": float(args.altitude_agl_fallback_m),
                                "fallback_pose_deg": {"yaw": args.fallback_gimbal_yaw_deg, "pitch": args.fallback_gimbal_pitch_deg, "roll": args.fallback_gimbal_roll_deg}},
        "frame_diagnostics_rows": len(report_frame_records),
        "tie_network_edges": len(report_tie_records),
        "frames_quarantined": len(quar_entries),
        "connected_components": num_comps,
        "tie_observations": int(len(tie_i)),
        "pruned_outlier_ties": pruned_ties,
        "global_scale": round(global_scale, 5),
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

    ok_meas = run_cog_validation(tmp_meas, out_dir / "orthomosaic_measured_cog.tif", geo_path, "NEAREST", man_path)
    ok_blend = run_cog_validation(tmp_blend, out_dir / "orthomosaic_visual_blend_cog.tif", geo_path, "AVERAGE", None)
    ok_corr = True
    if tmp_corr is not None:
        ok_corr = run_cog_validation(tmp_corr, out_dir / "orthomosaic_offset_corrected_cog.tif", geo_path, "NEAREST", None)
        tmp_corr.unlink(missing_ok=True)
    tmp_meas.unlink(missing_ok=True)
    tmp_blend.unlink(missing_ok=True)
    if not (ok_meas and ok_blend and ok_corr):
        raise SystemExit(1)

    save_preview(meas, out_dir / "preview_measured.png", f"Helio Map v1.0 — {safe_run_id} (temperature, NEAREST, EPSG:{epsg})")
    save_preview(blend, out_dir / "preview_blend.png", f"Helio Map v1.0 — {safe_run_id} (viewable ortho, ±{collar_px}px seam blend)")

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
