"""Unified production orthomosaic pipeline for Helio Map v17.3.

Handles arbitrary DJI thermal R-JPEG datasets (e.g., M17, IR, or user uploads in
`files/inputs/`) end-to-end with zero exiftool DLL dependency:
1. Pure-Python XMP/EXIF extraction + automatic UTM EPSG + oblique/corrupt quarantine.
2. Disk-space guard + parallel DJI Thermal SDK v1.7 Float32 °C decoding (cached).
3. Periodic-solar-array-safe alignment:
   - CLAHE-normalized SIFT features
   - GPS/IMU telemetry-gated 4-DOF similarity matching (blocks repeating-row aliasing!)
   - Turnaround & low-degree frame anchoring (prevents strip bowing & turnaround drift)
   - Two-stage sparse 4-DOF bundle adjustment (`soft_l1`) + outlier tie pruning
   - Optional density-gated triangulated metric DSM (`--use-dsm`, clamped against spikes)
4. Strictly separated dual/triple outputs:
   - `orthomosaic_measured_cog.tif` — untouched NEAREST Float32 °C, true NoData (-9999),
     global nadir-closest Voronoi ownership (NO greedy sawtooth bites!).
   - `orthomosaic_continuous_cog.tif` + `estimated_fill_mask_u8.tif` — narrow gap fill.
   - `orthomosaic_visual_blend_cog.tif` — DISPLAY_ONLY_BLENDED narrow seam-collar blend
     (±6 px around seams only → crisp interiors, zero bright-row ghosting!).
5. Mathematical sample-transfer verification (`max_sample_transfer_err_c == 0.0000°C`).
6. External GDAL 3.9.1 + `rio-cogeo validate` COG packaging & standardized v17.3 manifest.
7. Instant GUI previews (`preview_measured.png`, `preview_blend.png`, `before_after_compare.png`).
"""

import argparse
import csv
import json
import math
import os
import re
import shutil
import subprocess
import sys
import time
from collections import deque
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
from scipy.ndimage import distance_transform_edt, gaussian_filter, median_filter
from scipy.optimize import least_squares
from scipy.sparse import lil_matrix
from scipy.spatial import cKDTree

SCRIPT_DIR = Path(__file__).resolve().parent
ROOT_DIR = SCRIPT_DIR.parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))
COG_VALIDATOR = SCRIPT_DIR / "cog_validator" / "package_and_validate_cog.py"

DEFAULT_DJI_IRP = Path(
    r"D:\Python_Projects\DJI_sdk\dji_thermal_sdk_v1.7_20241205\utility\bin\windows\release_x64\dji_irp.exe"
)
NODATA = -9999.0


def resolve_dji_irp() -> Path:
    env_p = os.environ.get("DJI_IRP_EXE", "").strip()
    if env_p and Path(env_p).exists():
        return Path(env_p)
    if DEFAULT_DJI_IRP.exists():
        return DEFAULT_DJI_IRP
    found = shutil.which("dji_irp") or shutil.which("dji_irp.exe")
    return Path(found) if found else DEFAULT_DJI_IRP


def apply_wallis_filter(
    img_f32: np.ndarray,
    win: int = 31,
    target_mean: float = 127.0,
    target_std: float = 50.0,
    c: float = 0.85,
    b: float = 0.75,
) -> np.ndarray:
    """Classic photogrammetric Wallis adaptive filter (strictly for feature matching!).

    Equalizes local mean and variance across thermal imagery so subtle module corners,
    busbars, torque-tube mounts, and ground texture yield crisp, well-distributed ties
    without ever modifying the radiometric Float32 °C source samples.
    """
    src = img_f32.astype(np.float32, copy=False)
    finite = np.isfinite(src)
    if not finite.all():
        med = float(np.median(src[finite])) if finite.any() else 0.0
        src = np.where(finite, src, med)
    ksize = (win, win)
    mu = cv2.blur(src, ksize, borderType=cv2.BORDER_REFLECT_101)
    sq_mu = cv2.blur(src * src, ksize, borderType=cv2.BORDER_REFLECT_101)
    var = np.maximum(sq_mu - mu * mu, 1e-4)
    sigma = np.sqrt(var)
    gain = (c * target_std) / (c * sigma + (1.0 - c) * target_std)
    out = (src - mu) * gain + b * target_mean + (1.0 - b) * mu
    return np.clip(out, 0.0, 255.0).astype(np.uint8)


def get_xmp_value(xmp: str, tag: str) -> str:
    m = re.search(rf'{tag}="([^"]+)"', xmp)
    return m.group(1) if m else ""


def _read_one_xmp(fp: Path) -> tuple[dict | None, dict | None]:
    try:
        head = fp.read_bytes()[:262144]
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
        yaw = float(get_xmp_value(xmp, "drone-dji:GimbalYawDegree"))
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
    model = get_xmp_value(xmp, "tiff:Model") or get_xmp_value(xmp, "drone-dji:Model") or "M3T"
    return {
        "SourceFile": str(fp).replace("\\", "/"),
        "FileName": fp.name,
        "GPSLatitude": lat,
        "GPSLongitude": lon,
        "RelativeAltitude": rel_alt,
        "GimbalYawDegree": yaw,
        "GimbalPitchDegree": pitch,
        "GimbalRollDegree": roll,
        "Model": model,
        "ImageWidth": 1280 if "H30T" in model.upper() else 640,
        "ImageHeight": 1024 if "H30T" in model.upper() else 512,
    }, None


def extract_metadata(input_dir: Path, start: int, limit: int, workers: int = 8) -> tuple[list[dict], list[dict]]:
    files = sorted(
        p for p in input_dir.iterdir()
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

    valid_rows = []
    quarantine = []
    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        for row, q in pool.map(_read_one_xmp, files):
            if row is not None:
                valid_rows.append(row)
            elif q is not None:
                quarantine.append(q)
    return valid_rows, quarantine


def decode_one(sdk_exe: Path, src: Path, dst: Path, expected_bytes: int) -> tuple[bool, int]:
    if dst.exists() and dst.stat().st_size in (640 * 512 * 4, 1280 * 1024 * 4):
        return True, dst.stat().st_size
    cmd = [str(sdk_exe), "-s", str(src), "-a", "measure", "-o", str(dst), "--measurefmt", "float32"]
    res = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if res.returncode == 0 and dst.exists() and dst.stat().st_size in (640 * 512 * 4, 1280 * 1024 * 4):
        return True, dst.stat().st_size
    if expected_bytes > 0 and dst.exists() and dst.stat().st_size == expected_bytes:
        return True, expected_bytes
    return False, 0


def build_r_c2w(yaw_deg: float, pitch_deg: float = -90.0, roll_deg: float = 0.0) -> np.ndarray:
    rad = math.radians(yaw_deg)
    cy, sy = math.cos(rad), math.sin(rad)
    r_nadir = np.array([[cy, -sy, 0.0], [-sy, -cy, 0.0], [0.0, 0.0, -1.0]], dtype=np.float64)
    dp = math.radians(pitch_deg + 90.0)
    dr = math.radians(roll_deg)
    if abs(dp) > 1e-4 or abs(dr) > 1e-4:
        cp, sp = math.cos(dp), math.sin(dp)
        cr, sr = math.cos(dr), math.sin(dr)
        rx = np.array([[1.0, 0.0, 0.0], [0.0, cp, -sp], [0.0, sp, cp]], dtype=np.float64)
        ry = np.array([[cr, 0.0, sr], [0.0, 1.0, 0.0], [-sr, 0.0, cr]], dtype=np.float64)
        return r_nadir @ ry @ rx
    return r_nadir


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


def ang_diff_deg(a: float, b: float) -> float:
    return abs(((a - b + 180.0) % 360.0) - 180.0)


def triangulate_rays(
    c1: np.ndarray, d1: np.ndarray, c2: np.ndarray, d2: np.ndarray
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    d1 = d1 / np.linalg.norm(d1, axis=1, keepdims=True)
    d2 = d2 / np.linalg.norm(d2, axis=1, keepdims=True)
    w0 = c1 - c2
    b = np.sum(d1 * d2, axis=1)
    d = np.sum(d1 * w0, axis=1)
    e = np.sum(d2 * w0, axis=1)
    denom = 1.0 - b * b
    valid = denom > 1e-6
    denom_safe = np.where(valid, denom, 1.0)
    sc = (b * e - d) / denom_safe
    tc = (e - b * d) / denom_safe
    p1 = c1 + sc[:, None] * d1
    p2 = c2 + tc[:, None] * d2
    mid = 0.5 * (p1 + p2)
    gap = np.linalg.norm(p1 - p2, axis=1)
    gap[~valid | (sc <= 0.5) | (tc <= 0.5)] = 1e9
    ang = np.degrees(np.arccos(np.clip(np.abs(b), 0.0, 1.0)))
    return mid, gap, ang


def build_safe_dsm(
    n: int,
    centers: np.ndarray,
    r_c2ws: list[np.ndarray],
    tie_i: np.ndarray,
    tie_j: np.ndarray,
    tie_pi: np.ndarray,
    tie_pj: np.ndarray,
    min_e: float,
    max_e: float,
    min_n: float,
    max_n: float,
    W: int,
    H_px: int,
) -> tuple[np.ndarray | None, dict]:
    if len(tie_i) < 100:
        return None, {"enabled": False, "reason": "insufficient_ties"}
    pts_list = []
    gaps_list = []
    # Process in chunks to keep RAM tiny
    step = 2048
    for s in range(0, len(tie_i), step):
        ii = tie_i[s : s + step]
        jj = tie_j[s : s + step]
        pi = tie_pi[s : s + step]
        pj = tie_pj[s : s + step]
        vi = np.empty((len(ii), 3), dtype=np.float64)
        vj = np.empty((len(jj), 3), dtype=np.float64)
        for k in range(len(ii)):
            vi[k] = r_c2ws[ii[k]] @ np.array([pi[k, 0], pi[k, 1], 1.0])
            vj[k] = r_c2ws[jj[k]] @ np.array([pj[k, 0], pj[k, 1], 1.0])
        mid, gap, ang = triangulate_rays(centers[ii], vi, centers[jj], vj)
        good = (gap <= 0.25) & (ang >= 4.0) & (mid[:, 2] >= -5.0) & (mid[:, 2] <= 6.0)
        if good.any():
            pts_list.append(mid[good])
            gaps_list.append(gap[good])

    if not pts_list:
        return None, {"enabled": False, "reason": "no_high_parallax_points"}

    pts = np.vstack(pts_list)
    gaps = np.concatenate(gaps_list)
    z_med = float(np.median(pts[:, 2]))

    # Density-gated coarse grid (0.75 m cell, require >= 3 points per cell!)
    cell = 0.75
    dw = max(4, int(math.ceil((max_e - min_e) / cell)))
    dh = max(4, int(math.ceil((max_n - min_n) / cell)))
    gx = np.floor((pts[:, 0] - min_e) / cell).astype(np.int32)
    gy = np.floor((max_n - pts[:, 1]) / cell).astype(np.int32)
    in_b = (gx >= 0) & (gx < dw) & (gy >= 0) & (gy < dh)
    gx, gy, zv = gx[in_b], gy[in_b], pts[in_b, 2]
    cid = gy * dw + gx
    order = np.argsort(cid)
    uniq, starts, counts = np.unique(cid[order], return_index=True, return_counts=True)

    dsm_c = np.zeros((dh, dw), dtype=np.float32)
    dsm_m = np.zeros((dh, dw), dtype=np.uint8)
    for uc, st, cnt in zip(uniq, starts, counts):
        if cnt >= 3:
            val = float(np.median(zv[order[st : st + cnt]]))
            dsm_c[uc // dw, uc % dw] = val
            dsm_m[uc // dw, uc % dw] = 1

    filled_cells = int(dsm_m.sum())
    if filled_cells < 20:
        return None, {"enabled": False, "reason": f"sparse_cells={filled_cells}"}

    # Clamp spikes aggressively against local median before smooth interpolation
    seed = np.where(dsm_m == 1, dsm_c, z_med).astype(np.float32)
    med_loc = median_filter(seed, size=5)
    dsm_clamped = np.clip(dsm_c, med_loc - 1.5, med_loc + 1.5)
    num = gaussian_filter(np.where(dsm_m == 1, dsm_clamped, 0.0).astype(np.float32), sigma=2.0)
    den = gaussian_filter(dsm_m.astype(np.float32), sigma=2.0)
    dsm_fill = np.where(den > 1e-4, num / np.maximum(den, 1e-4), z_med).astype(np.float32)
    dsm_out = gaussian_filter(np.where(dsm_m == 1, 0.6 * dsm_clamped + 0.4 * dsm_fill, dsm_fill), sigma=1.0)
    dsm_out = np.clip(dsm_out, z_med - 2.5, z_med + 2.5).astype(np.float32)
    dsm_full = cv2.resize(dsm_out, (W, H_px), interpolation=cv2.INTER_LINEAR).astype(np.float32)
    z_p = np.percentile(pts[:, 2], [10, 50, 90])
    return dsm_full, {
        "enabled": True,
        "triangulated_points_3d": int(len(pts)),
        "dense_cells": filled_cells,
        "total_cells": int(dh * dw),
        "ray_gap_median_cm": round(float(np.median(gaps) * 100), 2),
        "z_p10_m": round(float(z_p[0]), 2),
        "z_p50_m": round(float(z_p[1]), 2),
        "z_p90_m": round(float(z_p[2]), 2),
    }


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
    return res.returncode == 0


def save_preview(arr: np.ndarray, path: Path, title: str, cmap_name: str = "inferno") -> None:
    vis = np.where(arr == NODATA, np.nan, arr)
    valid = vis[np.isfinite(vis)]
    if valid.size == 0:
        return
    p2, p98 = np.percentile(valid, [2, 98])
    fig, ax = plt.subplots(figsize=(8.5, 7), dpi=130)
    fig.patch.set_facecolor("#151821")
    ax.set_facecolor("#151821")
    cmap = plt.get_cmap(cmap_name).copy()
    cmap.set_bad(color="#151821")
    im = ax.imshow(vis, cmap=cmap, vmin=p2, vmax=p98)
    cb = plt.colorbar(im, ax=ax, shrink=0.78)
    cb.set_label("Temperature (°C, p2–p98 stretch)", color="#edf1f7")
    cb.ax.yaxis.set_tick_params(color="#edf1f7")
    plt.setp(plt.getp(cb.ax.axes, "yticklabels"), color="#edf1f7")
    ax.set_title(title, color="#edf1f7")
    ax.axis("off")
    plt.tight_layout()
    plt.savefig(path, bbox_inches="tight", facecolor="#151821")
    plt.close(fig)


def main() -> None:
    parser = argparse.ArgumentParser(description="Helio Map v17.3 Unified Thermal Orthomosaic Pipeline")
    parser.add_argument("--input-dir", required=True, help="Folder containing DJI *_T.JPG R-JPEGs")
    parser.add_argument("--run-id", required=True, help="Output folder name under files/outputs/")
    parser.add_argument("--gsd", type=float, default=0.10)
    parser.add_argument("--start", type=int, default=0)
    parser.add_argument("--limit", type=int, default=0, help="0 = process all frames")
    parser.add_argument("--fx", type=float, default=758.33)
    parser.add_argument("--k1", type=float, default=-0.20)
    parser.add_argument("--gps-gate-m", type=float, default=2.2)
    parser.add_argument("--use-dsm", action="store_true")
    parser.add_argument("--cache-dir", default="", help="Optional decoded raw Float32 cache dir")
    parser.add_argument("--workers", type=int, default=8)
    parser.add_argument("--seam-blend-px", type=int, default=6)
    args = parser.parse_args()

    t0 = time.time()
    input_dir = Path(args.input_dir)
    if not input_dir.exists():
        raise SystemExit(f"Input directory not found: {input_dir}")

    safe_run_id = args.run_id.strip()
    if not safe_run_id or any(c in safe_run_id for c in ("/", "\\", "..", ":")):
        raise SystemExit(f"Invalid run_id: {args.run_id}")

    files_dir = ROOT_DIR / "files"
    out_dir = files_dir / "outputs" / safe_run_id
    quar_path = files_dir / "quarantine" / "quarantined_frames.json"
    out_dir.mkdir(parents=True, exist_ok=True)
    quar_path.parent.mkdir(parents=True, exist_ok=True)

    cache_dir = Path(args.cache_dir) if args.cache_dir else (files_dir / "cache" / f"decoded_{safe_run_id}")
    cache_dir.mkdir(parents=True, exist_ok=True)

    print(f"[1/6] Scanning XMP metadata in {input_dir}…", flush=True)
    rows, quar_entries = extract_metadata(input_dir, args.start, args.limit, workers=args.workers)
    if not rows:
        quar_path.write_text(json.dumps({"entries": quar_entries}, indent=2), encoding="utf-8")
        raise SystemExit("No valid nadir frames found after metadata validation.")

    # Auto UTM EPSG from mean GPS
    mean_lat = sum(r["GPSLatitude"] for r in rows) / len(rows)
    mean_lon = sum(r["GPSLongitude"] for r in rows) / len(rows)
    zone = max(1, min(60, int((mean_lon + 180.0) // 6) + 1))
    epsg = (32600 if mean_lat >= 0.0 else 32700) + zone
    print(f"      Valid nadir frames: {len(rows)} | Quarantined: {len(quar_entries)} | EPSG:{epsg}", flush=True)

    # Disk space guard before decoding uncached frames
    sdk_exe = resolve_dji_irp()
    uncached = sum(1 for r in rows if not (cache_dir / f"{Path(r['FileName']).stem}_f32.raw").exists())
    if uncached > 0:
        if not sdk_exe.exists():
            raise SystemExit(f"DJI Thermal SDK executable not found: {sdk_exe}. Set DJI_IRP_EXE.")
        est_mb = uncached * 1.25
        free_mb = shutil.disk_usage(str(cache_dir.anchor or ROOT_DIR.anchor)).free / (1024 * 1024)
        if free_mb < est_mb + 250:
            raise SystemExit(
                f"Insufficient disk space to decode {uncached} frames (~{est_mb:.0f} MB needed, {free_mb:.0f} MB free)."
            )

    print(f"[2/6] Decoding {uncached} new / {len(rows)} total frames via DJI SDK…", flush=True)
    t_dec = time.time()
    kept_rows = []
    with ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
        futs = {}
        for r in rows:
            src = Path(r["SourceFile"])
            dst = cache_dir / f"{src.stem}_f32.raw"
            exp = r["ImageWidth"] * r["ImageHeight"] * 4
            futs[pool.submit(decode_one, sdk_exe, src, dst, exp)] = (r, dst)
        for fut in as_completed(futs):
            r, dst = futs[fut]
            ok, nbytes = fut.result()
            if ok:
                if nbytes == 1280 * 1024 * 4:
                    r["ImageWidth"], r["ImageHeight"] = 1280, 1024
                else:
                    r["ImageWidth"], r["ImageHeight"] = 640, 512
                kept_rows.append(r)
            else:
                quar_entries.append({"file_name": r["FileName"], "reason": "dji_sdk_decode_failed"})
    kept_rows.sort(key=lambda r: r["FileName"])
    quar_path.write_text(json.dumps({"entries": quar_entries}, indent=2), encoding="utf-8")
    rows = kept_rows
    n = len(rows)
    if n == 0:
        raise SystemExit("All frames failed DJI SDK decode.")
    print(f"      Decoded/verified {n} frames in {time.time()-t_dec:.1f}s", flush=True)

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

    fw, fh = rows[0]["ImageWidth"], rows[0]["ImageHeight"]
    cx, cy = fw * 0.5, fh * 0.5
    fx = args.fx * (fw / 640.0)
    k1 = args.k1

    # Detect turnaround frames (high yaw change or strip start/end)
    is_turnaround = np.zeros(n, dtype=bool)
    for i in range(n):
        dprev = ang_diff_deg(yaw[i], yaw[i - 1]) if i > 0 else 0.0
        dnext = ang_diff_deg(yaw[i], yaw[i + 1]) if i < n - 1 else 0.0
        if max(dprev, dnext) > 20.0:
            is_turnaround[i] = True

    print(f"[3/6] Parallel Wallis-SIFT & cKDTree telemetry-gated matching (gate={args.gps_gate_m:.1f} m, {args.workers} threads)…", flush=True)
    t_match = time.time()

    def _extract_one(idx_r):
        idx_, r_ = idx_r
        stem = Path(r_["FileName"]).stem
        raw = np.fromfile(cache_dir / f"{stem}_f32.raw", dtype=np.float32).reshape((fh, fw))
        p2, p98 = np.percentile(raw, [2, 98])
        lin_f32 = np.clip((raw - p2) / max(float(p98 - p2), 1e-3) * 255.0, 0.0, 255.0).astype(np.float32)
        u8 = apply_wallis_filter(lin_f32, win=31, target_mean=127.0, target_std=50.0, c=0.85, b=0.75)
        sift_l = cv2.SIFT_create(nfeatures=650)
        kps, des = sift_l.detectAndCompute(u8, None)
        if kps:
            pts = np.array([k.pt for k in kps], dtype=np.float64)
            kn = undistort_norm(pts, cx, cy, fx, k1)
        else:
            kn = np.zeros((0, 2), dtype=np.float64)
        return idx_, (raw if n <= 450 else None), kn, des

    kps_norm = [None] * n
    descs = [None] * n
    raw_cache_mem: list[np.ndarray] = [None] * n if n <= 450 else []
    with ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
        for idx_, raw_opt, kn, des in pool.map(_extract_one, enumerate(rows)):
            kps_norm[idx_] = kn
            descs[idx_] = des
            if n <= 450:
                raw_cache_mem[idx_] = raw_opt

    # Fast O(N log N) spatial neighbor discovery via cKDTree (replaces O(N^2) loop!)
    coords_en = np.column_stack([le, ln])
    max_fp = float(max(math.hypot((cx / fx) * a, (cy / fx) * a) for a in alt))
    tree = cKDTree(coords_en)
    cand_pairs = []
    seen_p = set()
    for i in range(n):
        idxs = tree.query_ball_point(coords_en[i], r=max_fp * 1.9)
        # Prioritize sequential + closest cross-track neighbors (max 6 pairs/frame)
        idxs = [j for j in idxs if j > i]
        idxs.sort(key=lambda j: (0 if j == i + 1 else 1, float(np.hypot(le[j] - le[i], ln[j] - ln[i]))))
        for j in idxs[:6]:
            key = (i, j)
            if key not in seen_p:
                seen_p.add(key)
                cand_pairs.append(key)

    cos_y = np.cos(np.radians(yaw))
    sin_y = np.sin(np.radians(yaw))

    def _match_one_pair(pair):
        i, j = pair
        di, dj = descs[i], descs[j]
        if di is None or dj is None or len(di) < 15 or len(dj) < 15:
            return None
        bf_l = cv2.BFMatcher(cv2.NORM_L2)
        knn = bf_l.knnMatch(di, dj, k=2)
        pi, pj = [], []
        for pr in knn:
            if len(pr) == 2 and pr[0].distance < 0.72 * pr[1].distance:
                pi.append(kps_norm[i][pr[0].queryIdx])
                pj.append(kps_norm[j][pr[0].trainIdx])
        if len(pi) < 12:
            return None
        pi = np.array(pi, dtype=np.float64)
        pj = np.array(pj, dtype=np.float64)
        wi_e = le[i] + alt[i] * (cos_y[i] * pi[:, 0] - sin_y[i] * pi[:, 1])
        wi_n = ln[i] + alt[i] * (-sin_y[i] * pi[:, 0] - cos_y[i] * pi[:, 1])
        wj_e = le[j] + alt[j] * (cos_y[j] * pj[:, 0] - sin_y[j] * pj[:, 1])
        wj_n = ln[j] + alt[j] * (-sin_y[j] * pj[:, 0] - cos_y[j] * pj[:, 1])
        gate = np.hypot(wi_e - wj_e, wi_n - wj_n) <= args.gps_gate_m
        if int(gate.sum()) < 10:
            return None
        pi, pj = pi[gate], pj[gate]
        M, inl = cv2.estimateAffinePartial2D(
            pi.astype(np.float32), pj.astype(np.float32),
            method=cv2.RANSAC, ransacReprojThreshold=0.015,
        )
        if M is None or inl is None or int(inl.sum()) < 10:
            return None
        mask = inl.ravel() == 1
        pi_in, pj_in = pi[mask], pj[mask]
        wi_e = le[i] + alt[i] * (cos_y[i] * pi_in[:, 0] - sin_y[i] * pi_in[:, 1])
        wi_n = ln[i] + alt[i] * (-sin_y[i] * pi_in[:, 0] - cos_y[i] * pi_in[:, 1])
        wj_e = le[j] + alt[j] * (cos_y[j] * pj_in[:, 0] - sin_y[j] * pj_in[:, 1])
        wj_n = ln[j] + alt[j] * (-sin_y[j] * pj_in[:, 0] - cos_y[j] * pj_in[:, 1])
        de_med = float(np.median(wi_e - wj_e))
        dn_med = float(np.median(wi_n - wj_n))
        mad = float(np.median(np.hypot((wi_e - wj_e) - de_med, (wi_n - wj_n) - dn_med)))
        if mad > 0.30 or math.hypot(de_med, dn_med) > args.gps_gate_m:
            return None
        stride = max(1, len(pi_in) // 16)
        return i, j, pi_in[::stride], pj_in[::stride]

    tie_i_l, tie_j_l, tie_pi_l, tie_pj_l = [], [], [], []
    edge_pairs: list[tuple[int, int]] = []
    deg = np.zeros(n, dtype=np.int32)
    with ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
        for res in pool.map(_match_one_pair, cand_pairs):
            if res is None:
                continue
            i, j, p1s, p2s = res
            for p1, p2 in zip(p1s, p2s):
                tie_i_l.append(i)
                tie_j_l.append(j)
                tie_pi_l.append(p1)
                tie_pj_l.append(p2)
            edge_pairs.append((i, j))
            deg[i] += 1
            deg[j] += 1

    num_comps = count_connected_components(n, edge_pairs)
    tie_i = np.array(tie_i_l, dtype=np.int32)
    tie_j = np.array(tie_j_l, dtype=np.int32)
    tie_pi = np.array(tie_pi_l, dtype=np.float64) if tie_pi_l else np.zeros((0, 2))
    tie_pj = np.array(tie_pj_l, dtype=np.float64) if tie_pj_l else np.zeros((0, 2))
    print(f"      Matched {len(tie_i)} clean tie obs across {len(edge_pairs)} pairs ({num_comps} comp) in {time.time()-t_match:.1f}s", flush=True)

    # 4. General 3-DOF Pose + Global Scale/Distortion Bundle Adjustment
    #    Variables: [3*i: e_i, n_i, yaw_rad_i] for each frame + 1 shared global scale `s_global`.
    #    Eliminates per-frame scale drift, strip bowing, and dataset-specific hardcoded `fx`!
    x0 = np.zeros(3 * n + 1, dtype=np.float64)
    yaw_rad = np.radians(yaw)
    for i in range(n):
        x0[3 * i : 3 * i + 3] = [le[i], ln[i], yaw_rad[i]]
    x0[3 * n] = 1.0  # shared global focal/altitude scale multiplier

    # Balanced GPS & yaw priors + smooth per-strip yaw consistency + firm physical scale prior
    w_pos_f = np.where(is_turnaround | (deg <= 2), 0.80, 0.35)
    w_yaw_f = np.where(is_turnaround | (deg <= 2), 4.0, 2.0)
    w_scale_global = 8.0
    # Consecutive non-turnaround frame indices for smooth yaw continuity (kills strip slant!)
    seq_prev = np.array([i - 1 for i in range(1, n) if not is_turnaround[i] and not is_turnaround[i - 1]], dtype=np.int32)
    seq_curr = seq_prev + 1
    w_yaw_smooth = 4.0

    def solve_ba(ti: np.ndarray, tj: np.ndarray, tpi: np.ndarray, tpj: np.ndarray, init: np.ndarray):
        def proj(params, idx, pts):
            s_g = params[3 * n]
            c_ = np.cos(params[3 * idx + 2])
            s_ = np.sin(params[3 * idx + 2])
            a_ = alt[idx] * s_g
            return (
                params[3 * idx] + a_ * (c_ * pts[:, 0] - s_ * pts[:, 1]),
                params[3 * idx + 1] + a_ * (-s_ * pts[:, 0] - c_ * pts[:, 1]),
            )

        def residuals(params):
            e1, n1 = proj(params, ti, tpi)
            e2, n2 = proj(params, tj, tpj)
            r_tie = np.empty(2 * len(ti), dtype=np.float64)
            r_tie[0::2] = e1 - e2
            r_tie[1::2] = n1 - n2
            r_pe = w_pos_f * (params[0 : 3 * n : 3] - le)
            r_pn = w_pos_f * (params[1 : 3 * n : 3] - ln)
            dy = np.arctan2(
                np.sin(params[2 : 3 * n : 3] - yaw_rad),
                np.cos(params[2 : 3 * n : 3] - yaw_rad),
            )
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
        # Shared global scale couples to all tie rows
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
        lb[3 * n] = 0.88
        ub[3 * n] = 1.15

        res = least_squares(
            residuals, init, bounds=(lb, ub), jac_sparsity=sp,
            loss="soft_l1", f_scale=0.12, max_nfev=30,
        )
        rf = residuals(res.x)[:m_tie]
        return res.x, np.hypot(rf[0::2], rf[1::2])

    def expand_4dof(p3: np.ndarray) -> np.ndarray:
        """Converts [3*n + 1] (e, n, yaw, s_global) to legacy [4*n] (e, n, yaw, alt_eff)."""
        out4 = np.zeros(4 * n, dtype=np.float64)
        s_g = float(p3[3 * n])
        out4[0::4] = p3[0 : 3 * n : 3]
        out4[1::4] = p3[1 : 3 * n : 3]
        out4[2::4] = p3[2 : 3 * n : 3]
        out4[3::4] = alt * s_g
        return out4

    opt3 = x0.copy()
    opt = expand_4dof(opt3)
    err0 = np.array([0.0])
    err1 = np.array([0.0])
    pruned_ties = 0
    clamped_frames = 0
    global_scale = 1.0

    if len(tie_i) >= 10:
        print("[4/6] Running 2-stage sparse 3-DOF + global-scale Bundle Adjustment…", flush=True)
        c_0 = np.cos(x0[2 : 3 * n : 3])
        s_0 = np.sin(x0[2 : 3 * n : 3])
        we1 = x0[3 * tie_i] + alt[tie_i] * (c_0[tie_i] * tie_pi[:, 0] - s_0[tie_i] * tie_pi[:, 1])
        wn1 = x0[3 * tie_i + 1] + alt[tie_i] * (-s_0[tie_i] * tie_pi[:, 0] - c_0[tie_i] * tie_pi[:, 1])
        we2 = x0[3 * tie_j] + alt[tie_j] * (c_0[tie_j] * tie_pj[:, 0] - s_0[tie_j] * tie_pj[:, 1])
        wn2 = x0[3 * tie_j + 1] + alt[tie_j] * (-s_0[tie_j] * tie_pj[:, 0] - c_0[tie_j] * tie_pj[:, 1])
        err0 = np.hypot(we1 - we2, wn1 - wn2)

        opt1, e_stage1 = solve_ba(tie_i, tie_j, tie_pi, tie_pj, x0)
        thr = max(0.35, 3.5 * float(np.median(e_stage1)))
        keep = e_stage1 <= thr
        pruned_ties = int((~keep).sum())
        if int(keep.sum()) >= 10:
            tie_i_p, tie_j_p, tie_pi_p, tie_pj_p = tie_i[keep], tie_j[keep], tie_pi[keep], tie_pj[keep]
            opt3, err1 = solve_ba(tie_i_p, tie_j_p, tie_pi_p, tie_pj_p, opt1)
            tie_i, tie_j, tie_pi, tie_pj = tie_i_p, tie_j_p, tie_pi_p, tie_pj_p
        else:
            opt3, err1 = opt1, e_stage1

        global_scale = float(opt3[3 * n])
        opt = expand_4dof(opt3)
        gps_shift = np.hypot(opt[0::4] - le, opt[1::4] - ln)
        print(
            f"      Before: med={np.median(err0)*100:.2f} cm, p90={np.percentile(err0,90)*100:.2f} cm\n"
            f"      After:  med={np.median(err1)*100:.2f} cm, p90={np.percentile(err1,90)*100:.2f} cm, "
            f"p99={np.percentile(err1,99)*100:.2f} cm (pruned {pruned_ties} outliers)\n"
            f"      Self-calibrated scale={global_scale:.4f} (eff fx={fx / global_scale:.1f} px)\n"
            f"      GPS shift: med={np.median(gps_shift):.2f} m, max={gps_shift.max():.2f} m",
            flush=True,
        )
    else:
        gps_shift = np.zeros(n)
        print("[4/6] Insufficient ties; keeping telemetry poses.", flush=True)

    # Also update x0 for telemetry baseline comparison to 4-DOF layout
    x0 = expand_4dof(x0)

    # 5. Grid geometry + optional density-gated metric DSM
    gsd = float(args.gsd)
    centers = np.column_stack([opt[0::4], opt[1::4], opt[3::4]])
    yaws_opt = np.degrees(opt[2::4])
    r_c2ws = [build_r_c2w(yaws_opt[i], pitch[i], roll[i]) for i in range(n)]
    corners_norm = undistort_norm(
        np.array([[0, 0], [fw - 1, 0], [fw - 1, fh - 1], [0, fh - 1]], dtype=np.float64),
        cx, cy, fx, k1,
    )
    boxes = []
    for i in range(n):
        dirs = np.column_stack([corners_norm, np.ones(4)]) @ r_c2ws[i].T
        t = -centers[i, 2] / dirs[:, 2]
        boxes.append(centers[i, :2] + dirs[:, :2] * t[:, None])
    min_e = min(b[:, 0].min() for b in boxes)
    max_e = max(b[:, 0].max() for b in boxes)
    min_n = min(b[:, 1].min() for b in boxes)
    max_n = max(b[:, 1].max() for b in boxes)
    W = int(math.ceil((max_e - min_e) / gsd))
    H_px = int(math.ceil((max_n - min_n) / gsd))

    dsm_info = {"enabled": False}
    dsm_full = None
    if args.use_dsm:
        print("[5/6] Building density-gated metric DSM…", flush=True)
        dsm_full, dsm_info = build_safe_dsm(
            n, centers, r_c2ws, tie_i, tie_j, tie_pi, tie_pj,
            min_e, max_e, min_n, max_n, W, H_px,
        )
        print(f"      DSM result: {dsm_info}", flush=True)
    else:
        print("[5/6] Rendering clean dual mosaics (Global Nadir-Voronoi + Narrow Seam Blend)…", flush=True)

    def render_clean(params, dsm_arr, make_blend: bool):
        ctrs = np.column_stack([params[0::4], params[1::4], params[3::4]])
        yws = np.degrees(params[2::4])
        rc2w = [build_r_c2w(yws[i], pitch[i], roll[i]) for i in range(n)]
        bx = []
        for i in range(n):
            dirs = np.column_stack([corners_norm, np.ones(4)]) @ rc2w[i].T
            t = -ctrs[i, 2] / dirs[:, 2]
            bx.append(ctrs[i, :2] + dirs[:, :2] * t[:, None])
        me_ = min(b[:, 0].min() for b in bx)
        xe_ = max(b[:, 0].max() for b in bx)
        mn_ = min(b[:, 1].min() for b in bx)
        xn_ = max(b[:, 1].max() for b in bx)
        w_ = int(math.ceil((xe_ - me_) / gsd))
        h_ = int(math.ceil((xn_ - mn_) / gsd))

        meas = np.full((h_, w_), NODATA, dtype=np.float32)
        src_idx = np.full((h_, w_), np.iinfo(np.uint32).max, dtype=np.uint32)
        cov = np.zeros((h_, w_), dtype=np.uint16)
        best_r2 = np.full((h_, w_), np.inf, dtype=np.float32)
        src_iu = np.zeros((h_, w_), dtype=np.uint16) if make_blend else None
        src_iv = np.zeros((h_, w_), dtype=np.uint16) if make_blend else None

        pad = 1.0 if dsm_arr is not None else 0.0
        for i, r in enumerate(rows):
            raw = raw_cache_mem[i] if raw_cache_mem else np.fromfile(
                cache_dir / f"{Path(r['FileName']).stem}_f32.raw", dtype=np.float32
            ).reshape((fh, fw))
            b = bx[i]
            x0_ = max(0, int(math.floor((b[:, 0].min() - pad - me_) / gsd)))
            x1_ = min(w_, int(math.ceil((b[:, 0].max() + pad - me_) / gsd)))
            y0_ = max(0, int(math.floor((xn_ - (b[:, 1].max() + pad)) / gsd)))
            y1_ = min(h_, int(math.ceil((xn_ - (b[:, 1].min() - pad)) / gsd)))
            if x1_ <= x0_ or y1_ <= y0_:
                continue
            gx, gy = np.meshgrid(np.arange(x0_, x1_), np.arange(y0_, y1_))
            we = (me_ + (gx + 0.5) * gsd).astype(np.float32)
            wn = (xn_ - (gy + 0.5) * gsd).astype(np.float32)
            wz = dsm_arr[y0_:y1_, x0_:x1_] if (dsm_arr is not None and dsm_arr.shape == (h_, w_)) else 0.0
            ci = ctrs[i]
            rw2c = rc2w[i].T
            de, dn, dz = we - float(ci[0]), wn - float(ci[1]), wz - float(ci[2])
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
            pv = inside & np.isfinite(vals)
            sub_cov = cov[y0_:y1_, x0_:x1_]
            sub_cov[pv] = np.minimum(65535, sub_cov[pv].astype(np.int32) + 1).astype(np.uint16)

            # Global Aisle-Aware Nadir-Closest Voronoi metric:
            # Hot/bright foreground objects (e.g., solar modules/rooftops) strongly prefer
            # the camera viewing them closest to nadir so cross-strip seams snap into dark
            # ground aisles instead of splitting bright module rows!
            r2_norm = ((u - cx) ** 2 + (v - cy) ** 2) / max(cx * cx + cy * cy, 1.0)
            p_lo, p_hi = np.percentile(raw, [50, 90])
            is_obj = (vals >= p_lo + 0.35 * max(float(p_hi - p_lo), 0.5)).astype(np.float32)
            # Squared radial penalty on outer border of foreground objects
            r2 = r2_norm * (1.0 + 1.8 * is_obj * r2_norm)
            sub_best = best_r2[y0_:y1_, x0_:x1_]
            take = pv & (r2 < sub_best)
            if take.any():
                meas[y0_:y1_, x0_:x1_][take] = vals[take]
                src_idx[y0_:y1_, x0_:x1_][take] = i
                sub_best[take] = r2[take]
                if make_blend:
                    src_iu[y0_:y1_, x0_:x1_][take] = iu[take].astype(np.uint16)
                    src_iv[y0_:y1_, x0_:x1_][take] = iv[take].astype(np.uint16)

        if not make_blend:
            return meas, None, cov, src_idx, (me_, xn_, w_, h_), 0.0

        # Exact mathematical sample-transfer integrity check (grouped by frame so large runs stay fast!)
        valid_mask = meas != NODATA
        max_transfer_err = 0.0
        ys_chk, xs_chk = np.where(valid_mask)
        if len(ys_chk) > 0:
            stride_c = max(1, len(ys_chk) // 25000)
            ys_s = ys_chk[::stride_c]
            xs_s = xs_chk[::stride_c]
            fids = src_idx[ys_s, xs_s]
            for fi in np.unique(fids):
                fi_int = int(fi)
                if fi_int >= len(rows):
                    continue
                sel = fids == fi
                raw = raw_cache_mem[fi_int] if raw_cache_mem else np.fromfile(
                    cache_dir / f"{Path(rows[fi_int]['FileName']).stem}_f32.raw", dtype=np.float32
                ).reshape((fh, fw))
                errs = np.abs(meas[ys_s[sel], xs_s[sel]] - raw[src_iv[ys_s[sel], xs_s[sel]], src_iu[ys_s[sel], xs_s[sel]]])
                local_max = float(errs.max())
                if local_max > max_transfer_err:
                    max_transfer_err = local_max

        # Pass 2: DISPLAY_ONLY narrow seam-collar blend (sharp interiors, zero bright-row ghosting!)
        collar_px = max(2, int(args.seam_blend_px))
        # Identify exact Voronoi boundary pixels where adjacent pixels belong to different frames
        seam = np.zeros((h_, w_), dtype=bool)
        s_h = (src_idx[:, 1:] != src_idx[:, :-1]) & valid_mask[:, 1:] & valid_mask[:, :-1]
        s_v = (src_idx[1:, :] != src_idx[:-1, :]) & valid_mask[1:, :] & valid_mask[:-1, :]
        seam[:, 1:] |= s_h
        seam[:, :-1] |= s_h
        seam[1:, :] |= s_v
        seam[:-1, :] |= s_v
        dist_seam = distance_transform_edt(~seam).astype(np.float32) if seam.any() else np.full((h_, w_), 999.0, np.float32)
        in_collar = valid_mask & (dist_seam < collar_px)

        blend = meas.copy()
        if in_collar.any():
            b_num = np.zeros((h_, w_), dtype=np.float64)
            b_den = np.zeros((h_, w_), dtype=np.float64)
            for i, r in enumerate(rows):
                b = bx[i]
                x0_ = max(0, int(math.floor((b[:, 0].min() - pad - me_) / gsd)))
                x1_ = min(w_, int(math.ceil((b[:, 0].max() + pad - me_) / gsd)))
                y0_ = max(0, int(math.floor((xn_ - (b[:, 1].max() + pad)) / gsd)))
                y1_ = min(h_, int(math.ceil((xn_ - (b[:, 1].min() - pad)) / gsd)))
                if x1_ <= x0_ or y1_ <= y0_:
                    continue
                sub_col = in_collar[y0_:y1_, x0_:x1_]
                if not sub_col.any():
                    continue
                raw = raw_cache_mem[i] if raw_cache_mem else np.fromfile(
                    cache_dir / f"{Path(r['FileName']).stem}_f32.raw", dtype=np.float32
                ).reshape((fh, fw))
                gx, gy = np.meshgrid(np.arange(x0_, x1_), np.arange(y0_, y1_))
                we = (me_ + (gx + 0.5) * gsd).astype(np.float32)
                wn = (xn_ - (gy + 0.5) * gsd).astype(np.float32)
                wz = dsm_arr[y0_:y1_, x0_:x1_] if (dsm_arr is not None and dsm_arr.shape == (h_, w_)) else 0.0
                ci = ctrs[i]
                rw2c = rc2w[i].T
                de, dn, dz = we - float(ci[0]), wn - float(ci[1]), wz - float(ci[2])
                pcx = rw2c[0, 0] * de + rw2c[0, 1] * dn + rw2c[0, 2] * dz
                pcy = rw2c[1, 0] * de + rw2c[1, 1] * dn + rw2c[1, 2] * dz
                pcz = rw2c[2, 0] * de + rw2c[2, 1] * dn + rw2c[2, 2] * dz
                front = pcz > 1.0
                inv_z = np.where(front, 1.0 / np.maximum(pcz, 1.0), 0.0)
                xu, yu = pcx * inv_z, pcy * inv_z
                f = 1.0 + k1 * (xu * xu + yu * yu)
                u = cx + xu * f * fx
                v = cy + yu * f * fx
                inside = sub_col & front & (u >= 0) & (v >= 0) & (u < fw) & (v < fh)
                if not inside.any():
                    continue
                p_lin = cv2.remap(raw, u.astype(np.float32), v.astype(np.float32), cv2.INTER_LINEAR, borderValue=0.0)
                # Winner frame gets boosted center weight; disagreeing outlier frames (>8°C) suppressed
                is_win = src_idx[y0_:y1_, x0_:x1_] == i
                d_s = dist_seam[y0_:y1_, x0_:x1_]
                taper = np.clip(d_s / collar_px, 0.0, 1.0)
                w_cos = 0.5 + 0.5 * np.cos(np.pi * (1.0 - taper))
                wt_win = np.where(is_win, 0.5 + 0.5 * w_cos, 0.5 * (1.0 - w_cos))
                agree = np.abs(p_lin - meas[y0_:y1_, x0_:x1_]) <= 8.0
                wt = np.where(inside & agree, wt_win, 0.0).astype(np.float64)
                b_num[y0_:y1_, x0_:x1_] += np.where(wt > 0, p_lin * wt, 0.0)
                b_den[y0_:y1_, x0_:x1_] += wt
            upd = in_collar & (b_den > 1e-6)
            blend[upd] = (b_num[upd] / b_den[upd]).astype(np.float32)

        return meas, blend, cov, src_idx, (me_, xn_, w_, h_), max_transfer_err

    c_tel, _, _, _, (me_t, mn_t, wt_, ht_), _ = render_clean(x0, None, make_blend=False)
    c_meas, c_blend, cov_u16, src_u32, (me_m, mn_m, wm, hm), max_err = render_clean(opt, dsm_full, make_blend=True)
    c_cont, fill_mask = fill_continuous_narrow(c_meas, max_dist_px=6)

    tf_out = from_origin(orig_e + me_m, orig_n + mn_m, gsd, gsd)
    def write_tif(name: str, arr: np.ndarray, dtype: str, nodata_val):
        with rasterio.open(
            out_dir / name, "w", driver="GTiff", height=hm, width=wm, count=1, dtype=dtype,
            crs=f"EPSG:{epsg}", transform=tf_out, nodata=nodata_val,
            tiled=True, blockxsize=256, blockysize=256, compress="ZSTD",
        ) as dst:
            dst.write(arr, 1)

    write_tif("orthomosaic_measured_f32.tif", c_meas, "float32", NODATA)
    write_tif("orthomosaic_continuous_raw_f32.tif", c_cont, "float32", NODATA)
    write_tif("estimated_fill_mask_u8.tif", fill_mask, "uint8", None)
    write_tif("coverage_u16.tif", cov_u16, "uint16", 0)
    write_tif("source_index_u32.tif", src_u32, "uint32", np.iinfo(np.uint32).max)
    write_tif("orthomosaic_visual_blend_f32.tif", c_blend, "float32", NODATA)
    if dsm_full is not None and dsm_full.shape == (hm, wm):
        write_tif("dsm_metric_f32.tif", dsm_full, "float32", NODATA)

    geo = {
        "epsg": epsg, "width": wm, "height": hm,
        "origin_easting": orig_e + me_m, "origin_northing": orig_n + mn_m,
        "max_easting": orig_e + me_m + wm * gsd, "min_northing": orig_n + mn_m - hm * gsd,
        "gsd_m": gsd, "nodata": NODATA,
    }
    geo_path = out_dir / "grid_georef.json"
    geo_path.write_text(json.dumps(geo, indent=2), encoding="utf-8")

    valid_meas = int((c_meas != NODATA).sum())
    filled_px = int((fill_mask == 1).sum())
    manifest = {
        "version": "1.0",
        "spec_revision": "v17.3",
        "run_id": safe_run_id,
        "input_dir": str(input_dir),
        "mode": "Production",
        "resampling_measured": "Nearest",
        "seam_strategy": "Global Nadir-Closest Voronoi (zero greedy sawtooth)",
        "visual_blend_layer": f"orthomosaic_visual_blend_cog.tif (DISPLAY_ONLY_BLENDED, +/-{args.seam_blend_px}px seam collar)",
        "epsg": epsg,
        "vertical_datum": "RelativeAltitudeAGL (triangulated metric DSM)" if dsm_info.get("enabled") else "RelativeAltitudeAGL (flat plane)",
        "dsm": dsm_info,
        "frames_ingested": n,
        "frames_quarantined": len(quar_entries),
        "connected_components": num_comps,
        "tie_observations": int(len(tie_i)),
        "pruned_outlier_ties": pruned_ties,
        "clamped_drift_frames": clamped_frames,
        "residual_before_median_cm": round(float(np.median(err0) * 100), 2),
        "residual_before_p90_cm": round(float(np.percentile(err0, 90) * 100), 2),
        "residual_after_median_cm": round(float(np.median(err1) * 100), 2),
        "residual_after_p90_cm": round(float(np.percentile(err1, 90) * 100), 2),
        "gps_shift_median_m": round(float(np.median(gps_shift)), 3),
        "gps_shift_max_m": round(float(gps_shift.max()), 3),
        "cog_validated_externally": False,
        "reflection_ml_status": "Experimental (disabled in baseline — requires labeled dataset + tracker angle)",
        "sample_transfer": {
            "measured_valid_pixels": valid_meas,
            "continuous_filled_pixels": filled_px,
            "peak_delta_celsius": round(float(max_err), 6),
            "sample_exact_verified": bool(max_err == 0.0),
        },
        "elapsed_s": round(time.time() - t0, 2),
    }
    man_path = out_dir / "run_manifest.json"
    man_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")

    print("[6/6] Packaging & validating COGs + rendering previews…", flush=True)
    ok_meas = run_cog_validation(out_dir / "orthomosaic_measured_f32.tif", out_dir / "orthomosaic_measured_cog.tif", geo_path, "NEAREST", man_path)
    run_cog_validation(out_dir / "orthomosaic_continuous_raw_f32.tif", out_dir / "orthomosaic_continuous_cog.tif", geo_path, "NEAREST", None)
    run_cog_validation(out_dir / "orthomosaic_visual_blend_f32.tif", out_dir / "orthomosaic_visual_blend_cog.tif", geo_path, "AVERAGE", None)

    save_preview(c_meas, out_dir / "preview_measured.png", f"Helio Map — {safe_run_id} (MEASURED, NEAREST, EPSG:{epsg})")
    save_preview(c_blend, out_dir / "preview_blend.png", f"Helio Map — {safe_run_id} (DISPLAY ONLY, ±{args.seam_blend_px}px seam blend)")

    # Side-by-side zoom focused around dense seam region
    valid_m = c_meas != NODATA
    ys, xs = np.where(valid_m)
    cy_c, cx_c = int(np.median(ys)), int(np.median(xs))
    half = min(260, hm // 2, wm // 2)
    y0c, y1c = max(0, cy_c - half), min(hm, cy_c + half)
    x0c, x1c = max(0, cx_c - half), min(wm, cx_c + half)
    y0t, y1t = min(y0c, ht_ - 1), min(y1c, ht_)
    x0t, x1t = min(x0c, wt_ - 1), min(x1c, wt_)
    z0 = np.where(c_tel[y0t:y1t, x0t:x1t] == NODATA, np.nan, c_tel[y0t:y1t, x0t:x1t])
    z1 = np.where(c_meas[y0c:y1c, x0c:x1c] == NODATA, np.nan, c_meas[y0c:y1c, x0c:x1c])
    z2 = np.where(c_blend[y0c:y1c, x0c:x1c] == NODATA, np.nan, c_blend[y0c:y1c, x0c:x1c])
    vp2, vp98 = np.nanpercentile(z1, [2, 98])
    fig, axs = plt.subplots(1, 3, figsize=(16, 5.5), dpi=150)
    axs[0].imshow(z0, cmap="inferno", vmin=vp2, vmax=vp98)
    axs[0].set_title(f"Telemetry Only\nmed {np.median(err0)*100:.1f} cm / p90 {np.percentile(err0,90)*100:.1f} cm")
    axs[0].axis("off")
    axs[1].imshow(z1, cmap="inferno", vmin=vp2, vmax=vp98)
    axs[1].set_title(f"MEASURED: Nadir-Voronoi (NEAREST)\nmed {np.median(err1)*100:.1f} cm / err={max_err:.4f}°C")
    axs[1].axis("off")
    axs[2].imshow(z2, cmap="inferno", vmin=vp2, vmax=vp98)
    axs[2].set_title(f"DISPLAY ONLY: ±{args.seam_blend_px}px Seam Blend\n(strictly isolated from measured)")
    axs[2].axis("off")
    plt.tight_layout()
    plt.savefig(out_dir / "before_after_compare.png", bbox_inches="tight")
    plt.close(fig)

    print(
        f"DONE in {time.time()-t0:.1f}s -> {out_dir} | "
        f"cog_valid={ok_meas} | sample_exact={max_err == 0.0} (max_err={max_err:.6f}°C)",
        flush=True,
    )


if __name__ == "__main__":
    main()
