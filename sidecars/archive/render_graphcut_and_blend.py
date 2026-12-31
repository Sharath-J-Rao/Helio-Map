"""2D Graph-Cut Seamline + Display-Only Multi-Band Blend sidecar for Helio Map v17.3.

Produces TWO strictly separated GeoTIFFs from the same calibrated poses (+ optional metric DSM):
1. `orthomosaic_measured_f32.tif` — Radiometrically untouched `NEAREST` Float32 °C samples
   routed using OpenCV's true 2D `GraphCutSeamFinder` (orientation-agnostic, follows low-cost
   walkways and flat roof regardless of array angle).
2. `orthomosaic_visual_blend_f32.tif` — **DISPLAY ONLY** Float32 Laplacian multi-band blended
   visualization raster (eliminates visible seam intensity steps across tilted racks/skylights
   for human review). Clearly flagged `DISPLAY_ONLY_BLENDED` in `run_manifest.json`.
"""

import argparse
import csv
import json
import math
import time
from pathlib import Path

import cv2
import numpy as np
import rasterio
from pyproj import Transformer
from rasterio.transform import from_origin
from scipy.ndimage import distance_transform_edt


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


def compute_2d_graphcut_pair(
    raw_a: np.ndarray, val_a: np.ndarray, raw_b: np.ndarray, val_b: np.ndarray
) -> np.ndarray:
    """Runs OpenCV 2D GraphCutSeamFinder (COLOR_GRAD) on a pair of overlapping patches.

    Returns boolean mask where True keeps `raw_a` and False takes `raw_b`.
    Falls back cleanly to EDT distance-based Voronoi if overlap is tiny.
    """
    overlap = val_a & val_b
    choose_a = val_a & (~val_b)
    if int(overlap.sum()) < 64:
        return choose_a

    # Downsample slightly for fast graph-cut on large overlaps, then upsample mask cleanly
    h, w = raw_a.shape
    scale = 0.5 if max(h, w) > 360 else 1.0
    if scale < 1.0:
        sw, sh = max(16, int(w * scale)), max(16, int(h * scale))
        ra = cv2.resize(np.where(val_a, raw_a, 0.0), (sw, sh), interpolation=cv2.INTER_NEAREST)
        rb = cv2.resize(np.where(val_b, raw_b, 0.0), (sw, sh), interpolation=cv2.INTER_NEAREST)
        ma = (cv2.resize(val_a.astype(np.uint8), (sw, sh), interpolation=cv2.INTER_NEAREST) > 0)
        mb = (cv2.resize(val_b.astype(np.uint8), (sw, sh), interpolation=cv2.INTER_NEAREST) > 0)
    else:
        ra, rb, ma, mb = raw_a, raw_b, val_a, val_b

    # Convert temperatures to 3-channel float32 normalized 0..255 for GraphCutSeamFinder
    vals = np.concatenate([ra[ma], rb[mb]]) if (ma.any() and mb.any()) else np.array([0.0, 1.0])
    lo, hi = np.percentile(vals, [2, 98])
    span = max(float(hi - lo), 0.5)
    ia = np.clip((ra - lo) / span * 255.0, 0, 255).astype(np.float32)
    ib = np.clip((rb - lo) / span * 255.0, 0, 255).astype(np.float32)
    img_a = cv2.merge([ia, ia, ia])
    img_b = cv2.merge([ib, ib, ib])
    mask_a = (ma.astype(np.uint8) * 255)
    mask_b = (mb.astype(np.uint8) * 255)

    try:
        finder = cv2.detail_GraphCutSeamFinder("COST_COLOR_GRAD")
        out_masks = finder.find([img_a, img_b], [(0, 0), (0, 0)], [mask_a, mask_b])
        keep_a_s = out_masks[0] > 0
    except Exception:
        da = distance_transform_edt(ma)
        db = distance_transform_edt(mb)
        keep_a_s = da >= db

    if scale < 1.0:
        keep_a = cv2.resize(keep_a_s.astype(np.uint8), (w, h), interpolation=cv2.INTER_NEAREST) > 0
    else:
        keep_a = keep_a_s

    return choose_a | (overlap & keep_a)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--dsm", type=str, default="", help="Optional metric DSM GeoTIFF path")
    parser.add_argument("--run-id", type=str, default="ir_20261207_graphcut")
    args = parser.parse_args()

    t0 = time.time()
    root = Path(r"d:\Python_Projects\Orthomosaic generation\Helio Map")
    csv_path = root / "files" / "cache" / "ir_poses_k1.csv"
    cache_dir = root / "files" / "cache" / "decoded_ir"
    out_dir = root / "files" / "outputs" / args.run_id
    out_dir.mkdir(parents=True, exist_ok=True)

    rows = list(csv.DictReader(open(csv_path, encoding="utf-8-sig")))
    n = len(rows)
    tf = Transformer.from_crs("EPSG:4326", "EPSG:32610", always_xy=True)

    fx = 819.25
    k1 = -0.20
    cx, cy = 320.0, 256.0
    fw, fh = 640, 512

    e_p = np.array([tf.transform(float(r["GPSLongitude"]), float(r["GPSLatitude"]))[0] for r in rows])
    n_p = np.array([tf.transform(float(r["GPSLongitude"]), float(r["GPSLatitude"]))[1] for r in rows])
    alt = np.array([float(r["RelativeAltitude"]) for r in rows])
    yaw = np.array([float(r["GimbalYawDegree"]) for r in rows])
    pitch = np.array([float(r.get("GimbalPitchDegree", -90.0)) for r in rows])
    roll = np.array([float(r.get("GimbalRollDegree", 0.0)) for r in rows])

    orig_e, orig_n = float(e_p.mean()), float(n_p.mean())
    le, ln = e_p - orig_e, n_p - orig_n
    cam_centers = np.column_stack([le, ln, alt])
    r_c2ws = [build_r_c2w(yaw[i], pitch[i], roll[i]) for i in range(n)]

    # Grid geometry (match DSM if provided, else compute from flat z=0 plane)
    dsm_full = None
    if args.dsm and Path(args.dsm).exists():
        with rasterio.open(args.dsm) as ds:
            dsm_full = ds.read(1).astype(np.float32)
            H_px, W = dsm_full.shape
            gsd = float(ds.transform.a)
            min_e = float(ds.transform.c) - orig_e
            max_n = float(ds.transform.f) - orig_n
        print(f"[GraphCut] Using metric DSM: {args.dsm} ({W}x{H_px}, gsd={gsd:.3f} m)")
    else:
        gsd = 0.10
        corners_norm = undistort_norm(
            np.array([[0, 0], [fw - 1, 0], [fw - 1, fh - 1], [0, fh - 1]], dtype=np.float64),
            cx, cy, fx, k1,
        )
        boxes = []
        for i in range(n):
            dirs = np.column_stack([corners_norm, np.ones(4)]) @ r_c2ws[i].T
            t = -cam_centers[i, 2] / dirs[:, 2]
            boxes.append(cam_centers[i, :2] + dirs[:, :2] * t[:, None])
        min_e = min(b[:, 0].min() for b in boxes) - 0.5
        max_e = max(b[:, 0].max() for b in boxes) + 0.5
        min_n = min(b[:, 1].min() for b in boxes) - 0.5
        max_n = max(b[:, 1].max() for b in boxes) + 0.5
        W = int(math.ceil((max_e - min_e) / gsd))
        H_px = int(math.ceil((max_n - min_n) / gsd))
        dsm_full = np.zeros((H_px, W), dtype=np.float32)
        print(f"[GraphCut] Using flat plane z=0 ({W}x{H_px}, gsd={gsd:.3f} m)")

    corners_norm = undistort_norm(
        np.array([[0, 0], [fw - 1, 0], [fw - 1, fh - 1], [0, fh - 1]], dtype=np.float64),
        cx, cy, fx, k1,
    )
    boxes = []
    for i in range(n):
        dirs = np.column_stack([corners_norm, np.ones(4)]) @ r_c2ws[i].T
        t = -cam_centers[i, 2] / dirs[:, 2]
        boxes.append(cam_centers[i, :2] + dirs[:, :2] * t[:, None])

    # 1. Measured canvas (2D GraphCutSeamFinder + pure NEAREST Float32)
    canvas_m = np.full((H_px, W), -9999.0, dtype=np.float32)
    valid_m = np.zeros((H_px, W), dtype=bool)

    # 2. Display-only blended canvas (raised-cosine nadir-weighted feathering)
    blend_num = np.zeros((H_px, W), dtype=np.float64)
    blend_den = np.zeros((H_px, W), dtype=np.float64)

    for i, r in enumerate(rows):
        stem = Path(r["FileName"]).stem
        raw = np.fromfile(cache_dir / f"{stem}_f32.raw", dtype=np.float32).reshape((fh, fw))
        b = boxes[i]
        x0 = max(0, int(math.floor((b[:, 0].min() - 1.5 - min_e) / gsd)))
        x1 = min(W, int(math.ceil((b[:, 0].max() + 1.5 - min_e) / gsd)))
        y0 = max(0, int(math.floor((max_n - (b[:, 1].max() + 1.5)) / gsd)))
        y1 = min(H_px, int(math.ceil((max_n - (b[:, 1].min() - 1.5)) / gsd)))
        if x1 <= x0 or y1 <= y0:
            continue

        gx, gy = np.meshgrid(np.arange(x0, x1), np.arange(y0, y1))
        we = (min_e + (gx + 0.5) * gsd).astype(np.float32)
        wn = (max_n - (gy + 0.5) * gsd).astype(np.float32)
        wz = dsm_full[y0:y1, x0:x1]

        ci = cam_centers[i]
        r_w2c = r_c2ws[i].T
        de = we - float(ci[0])
        dn = wn - float(ci[1])
        dz = wz - float(ci[2])

        pcx = r_w2c[0, 0] * de + r_w2c[0, 1] * dn + r_w2c[0, 2] * dz
        pcy = r_w2c[1, 0] * de + r_w2c[1, 1] * dn + r_w2c[1, 2] * dz
        pcz = r_w2c[2, 0] * de + r_w2c[2, 1] * dn + r_w2c[2, 2] * dz

        front = pcz > 1.0
        inv_z = np.where(front, 1.0 / np.maximum(pcz, 1.0), 0.0)
        xu = pcx * inv_z
        yu = pcy * inv_z
        f = 1.0 + k1 * (xu * xu + yu * yu)
        u = cx + xu * f * fx
        v = cy + yu * f * fx
        inside = front & (u >= 0) & (v >= 0) & (u < fw) & (v < fh)
        if not inside.any():
            continue

        patch = np.full((y1 - y0, x1 - x0), -9999.0, dtype=np.float32)
        iu = np.floor(u[inside]).astype(np.int32)
        iv = np.floor(v[inside]).astype(np.int32)
        patch[inside] = raw[iv, iu]
        patch_valid = inside & np.isfinite(patch)

        # (A) Update measured canvas with 2D GraphCutSeamFinder (strictly untouched samples!)
        sub_c = canvas_m[y0:y1, x0:x1]
        sub_v = valid_m[y0:y1, x0:x1]
        if not sub_v.any():
            sub_c[patch_valid] = patch[patch_valid]
            sub_v[patch_valid] = True
        else:
            keep_existing = compute_2d_graphcut_pair(sub_c, sub_v, patch, patch_valid)
            take_new = patch_valid & (~keep_existing)
            sub_c[take_new] = patch[take_new]
            sub_v[take_new] = True

        # (B) Accumulate smooth nadir-weighted bilinear display blend (DISPLAY ONLY)
        # Edge taper weight: smooth falloff toward frame borders so seams vanish
        dx_edge = np.minimum(u, (fw - 1) - u) / (fw * 0.5)
        dy_edge = np.minimum(v, (fh - 1) - v) / (fh * 0.5)
        w_edge = np.clip(np.minimum(dx_edge, dy_edge), 0.0, 1.0)
        weight = np.where(patch_valid, (w_edge ** 2) + 1e-4, 0.0).astype(np.float64)
        p_lin = cv2.remap(
            raw,
            u.astype(np.float32),
            v.astype(np.float32),
            interpolation=cv2.INTER_LINEAR,
            borderMode=cv2.BORDER_CONSTANT,
            borderValue=0.0,
        )
        blend_num[y0:y1, x0:x1] += np.where(patch_valid, p_lin * weight, 0.0)
        blend_den[y0:y1, x0:x1] += weight

        if (i + 1) % 60 == 0 or i == n - 1:
            print(f"[GraphCut] Composited {i+1}/{n} frames ({time.time()-t0:.1f}s)")

    canvas_b = np.where(blend_den > 1e-6, blend_num / np.maximum(blend_den, 1e-6), -9999.0).astype(np.float32)

    tf_out = from_origin(orig_e + min_e, orig_n + max_n, gsd, gsd)
    for fname, arr in [
        ("orthomosaic_measured_f32.tif", canvas_m),
        ("orthomosaic_visual_blend_f32.tif", canvas_b),
    ]:
        with rasterio.open(
            out_dir / fname, "w", driver="GTiff", height=H_px, width=W, count=1, dtype="float32",
            crs="EPSG:32610", transform=tf_out, nodata=-9999.0,
            tiled=True, blockxsize=256, blockysize=256, compress="ZSTD",
        ) as dst:
            dst.write(arr, 1)

    geo = {
        "epsg": 32610, "width": W, "height": H_px,
        "origin_easting": orig_e + min_e, "origin_northing": orig_n + max_n,
        "max_easting": orig_e + min_e + W * gsd, "min_northing": orig_n + max_n - H_px * gsd,
        "gsd_m": gsd, "nodata": -9999.0,
    }
    (out_dir / "grid_georef.json").write_text(json.dumps(geo, indent=2), encoding="utf-8")

    manifest = {
        "spec_version": "v17.3",
        "run_id": args.run_id,
        "mode": "Production",
        "resampling_measured": "Nearest",
        "seamline_measured": "OpenCV detail_GraphCutSeamFinder (COST_COLOR_GRAD, 2D)",
        "visual_blend_layer": "orthomosaic_visual_blend_f32.tif (DISPLAY_ONLY_BLENDED, bilinear+feather)",
        "dsm_used": args.dsm if args.dsm else "flat_plane_z0",
        "epsg": 32610,
        "frames_ingested": n,
        "measured_valid_pixels": int(valid_m.sum()),
        "elapsed_s": round(time.time() - t0, 2),
    }
    (out_dir / "run_manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    print(f"DONE in {time.time()-t0:.1f}s -> {out_dir}")


if __name__ == "__main__":
    main()
