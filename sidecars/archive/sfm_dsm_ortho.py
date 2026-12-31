"""3D SfM Triangulation + Metric DSM + Ray-DSM Orthorectification sidecar.

Uses the existing CPU stack (numpy, scipy, cv2, rasterio, pyproj) with zero extra
dependencies. Strictly preserves untouched NEAREST Float32 thermal samples in
`orthomosaic_measured_f32.tif` and writes the triangulated metric surface model
separately to `dsm_metric_f32.tif` (NOT relative monocular depth).
"""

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
from scipy.ndimage import gaussian_filter


def build_r_c2w(yaw_deg: float, pitch_deg: float = -90.0, roll_deg: float = 0.0) -> np.ndarray:
    """Camera-to-world rotation matrix in local ENU coordinates.

    For nadir (pitch=-90, roll=0), matches the verified Helio Map convention:
      e = e_i + z_c * ( cos(yaw) * x_u - sin(yaw) * y_u )
      n = n_i + z_c * (-sin(yaw) * x_u - cos(yaw) * y_u )
      z = z_i - z_c
    """
    rad = math.radians(yaw_deg)
    cy, sy = math.cos(rad), math.sin(rad)
    r_nadir = np.array(
        [
            [cy, -sy, 0.0],
            [-sy, -cy, 0.0],
            [0.0, 0.0, -1.0],
        ],
        dtype=np.float64,
    )
    # Apply small residual pitch/roll deviation from pure nadir (-90, 0)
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


def triangulate_rays(
    c1: np.ndarray, d1: np.ndarray, c2: np.ndarray, d2: np.ndarray
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Vectorized closest-point midpoint triangulation for skew rays.

    Returns (pts_3d [M,3], ray_gap_m [M], parallax_deg [M]).
    """
    d1 = d1 / np.linalg.norm(d1, axis=1, keepdims=True)
    d2 = d2 / np.linalg.norm(d2, axis=1, keepdims=True)
    w0 = c1 - c2  # [M, 3] or [3]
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
    gap[~valid] = 1e9
    cos_ang = np.clip(b, -1.0, 1.0)
    parallax_deg = np.degrees(np.arccos(np.abs(cos_ang)))
    # Require points in front of both cameras (sc > 0, tc > 0)
    gap[(sc <= 0.5) | (tc <= 0.5)] = 1e9
    return mid, gap, parallax_deg


def main() -> None:
    t0 = time.time()
    root = Path(r"d:\Python_Projects\Orthomosaic generation\Helio Map")
    csv_path = root / "files" / "cache" / "ir_poses_k1.csv"
    cache_dir = root / "files" / "cache" / "decoded_ir"
    out_dir = root / "files" / "outputs" / "ir_20261207_sfm_dsm"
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

    print(f"[SfM] Loaded {n} frames. Alt range: {alt.min():.2f}..{alt.max():.2f} m")

    # 1. Detect SIFT features on decoded Float32 frames
    sift = cv2.SIFT_create(nfeatures=1200)
    bf = cv2.BFMatcher(cv2.NORM_L2)
    kps_norm, descs = [], []
    for r in rows:
        stem = Path(r["FileName"]).stem
        raw = np.fromfile(cache_dir / f"{stem}_f32.raw", dtype=np.float32).reshape((fh, fw))
        p2, p98 = np.percentile(raw, [2, 98])
        u8 = np.clip((raw - p2) / max(p98 - p2, 1e-3) * 255.0, 0, 255).astype(np.uint8)
        kps, des = sift.detectAndCompute(u8, None)
        if kps:
            pts = np.array([k.pt for k in kps], dtype=np.float64)
            kps_norm.append(undistort_norm(pts, cx, cy, fx, k1))
        else:
            kps_norm.append(np.zeros((0, 2), dtype=np.float64))
        descs.append(des)

    # 2. Match overlapping pairs & triangulate 3D tie points
    footprints = []
    for i in range(n):
        hw, hh = (320.0 / fx) * alt[i], (256.0 / fx) * alt[i]
        rad = math.radians(yaw[i])
        be = hw * abs(math.cos(rad)) + hh * abs(math.sin(rad))
        bn = hw * abs(math.sin(rad)) + hh * abs(math.cos(rad))
        footprints.append((le[i] - be, ln[i] - bn, le[i] + be, ln[i] + bn))

    pts_3d_list = []
    gaps_list = []
    angles_list = []
    pair_count = 0

    for i in range(n):
        ei0, ni0, ei1, ni1 = footprints[i]
        ai = (ei1 - ei0) * (ni1 - ni0)
        nbrs = []
        for j in range(i + 1, n):
            ej0, nj0, ej1, nj1 = footprints[j]
            iw = min(ei1, ej1) - max(ei0, ej0)
            ih = min(ni1, nj1) - max(ni0, nj0)
            if iw <= 0 or ih <= 0:
                continue
            ov = (iw * ih) / min(ai, (ej1 - ej0) * (nj1 - nj0))
            if ov >= 0.25:
                nbrs.append((ov, j))
        nbrs.sort(reverse=True)
        for _ov, j in nbrs[:8]:
            di, dj = descs[i], descs[j]
            if di is None or dj is None or len(di) < 20 or len(dj) < 20:
                continue
            # Require at least 0.8 m camera baseline for stable height triangulation
            if float(np.linalg.norm(cam_centers[i] - cam_centers[j])) < 0.8:
                continue
            knn = bf.knnMatch(di, dj, k=2)
            pi, pj = [], []
            for pr in knn:
                if len(pr) == 2 and pr[0].distance < 0.72 * pr[1].distance:
                    pi.append(kps_norm[i][pr[0].queryIdx])
                    pj.append(kps_norm[j][pr[0].trainIdx])
            if len(pi) < 16:
                continue
            pi = np.array(pi, dtype=np.float64)
            pj = np.array(pj, dtype=np.float64)
            _, mask = cv2.findFundamentalMat(pi, pj, cv2.FM_RANSAC, 0.012, 0.99)
            if mask is None or int(mask.sum()) < 14:
                continue
            inl = mask.ravel() == 1
            pi_in, pj_in = pi[inl], pj[inl]
            vi = np.column_stack([pi_in, np.ones(len(pi_in))]) @ r_c2ws[i].T
            vj = np.column_stack([pj_in, np.ones(len(pj_in))]) @ r_c2ws[j].T
            mid, gap, ang = triangulate_rays(cam_centers[i], vi, cam_centers[j], vj)
            good = (gap <= 0.35) & (ang >= 2.5) & (mid[:, 2] >= -8.0) & (mid[:, 2] <= 14.0)
            if good.any():
                pts_3d_list.append(mid[good])
                gaps_list.append(gap[good])
                angles_list.append(ang[good])
                pair_count += 1

    if not pts_3d_list:
        raise RuntimeError("No valid 3D tie points triangulated!")

    pts_3d = np.vstack(pts_3d_list)
    gaps = np.concatenate(gaps_list)
    angles = np.concatenate(angles_list)

    z_p = np.percentile(pts_3d[:, 2], [2, 10, 25, 50, 75, 90, 98])
    print(
        f"[SfM] Triangulated {len(pts_3d)} 3D points across {pair_count} pairs.\n"
        f"      Ray gap median: {np.median(gaps)*100:.2f} cm, p90: {np.percentile(gaps, 90)*100:.2f} cm\n"
        f"      Parallax median: {np.median(angles):.2f} deg\n"
        f"      Z percentiles (m): p2={z_p[0]:.2f}, p10={z_p[1]:.2f}, p25={z_p[2]:.2f}, "
        f"p50={z_p[3]:.2f}, p75={z_p[4]:.2f}, p90={z_p[5]:.2f}, p98={z_p[6]:.2f}"
    )

    # 3. Compute output ortho grid bounds from z=0 plane corners (with small margin)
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

    # 4. Build robust binned metric DSM (cell=0.5 m) with inpainting for gaps
    cell = 0.5
    dw = int(math.ceil((max_e - min_e) / cell))
    dh = int(math.ceil((max_n - min_n) / cell))
    gx_i = np.floor((pts_3d[:, 0] - min_e) / cell).astype(np.int32)
    gy_i = np.floor((max_n - pts_3d[:, 1]) / cell).astype(np.int32)
    in_b = (gx_i >= 0) & (gx_i < dw) & (gy_i >= 0) & (gy_i < dh)
    gx_i, gy_i, zv = gx_i[in_b], gy_i[in_b], pts_3d[in_b, 2]

    # Collect cell buckets -> median Z (robust against skylight/thermal outlier spikes)
    z_med_global = float(np.median(zv))
    # Sort by cell id for fast vectorized median
    cid = gy_i * dw + gx_i
    order = np.argsort(cid)
    cid_s = cid[order]
    z_s = zv[order]
    uniq_c, starts, counts = np.unique(cid_s, return_index=True, return_counts=True)

    dsm_coarse = np.zeros((dh, dw), dtype=np.float32)
    dsm_mask = np.zeros((dh, dw), dtype=np.uint8)
    for uc, st, cnt in zip(uniq_c, starts, counts):
        if cnt >= 2:
            val = float(np.median(z_s[st : st + cnt]))
        else:
            val = float(z_s[st])
        # Clamp extreme outliers relative to global median
        val = max(z_med_global - 6.0, min(z_med_global + 8.0, val))
        dsm_coarse[uc // dw, uc % dw] = val
        dsm_mask[uc // dw, uc % dw] = 1

    # Inpaint missing cells smoothly using cv2.inpaint (Telea) initialized from global median
    fill_seed = np.where(dsm_mask == 1, dsm_coarse, z_med_global).astype(np.float32)
    inv_mask = (dsm_mask == 0).astype(np.uint8)
    # Normalize to float32 range safe for Telea via distance-weighted Gaussian normalized convolution
    num = gaussian_filter(np.where(dsm_mask == 1, dsm_coarse, 0.0).astype(np.float32), sigma=2.5)
    den = gaussian_filter(dsm_mask.astype(np.float32), sigma=2.5)
    dsm_filled = np.where(den > 1e-4, num / np.maximum(den, 1e-4), z_med_global).astype(np.float32)
    # Blend raw median cells strongly with smoothed surface to preserve sharp skylight steps without noise
    dsm_blend = np.where(dsm_mask == 1, 0.65 * dsm_coarse + 0.35 * dsm_filled, dsm_filled)
    dsm_blend = gaussian_filter(dsm_blend, sigma=1.0).astype(np.float32)
    # Remove unused variable warning cleanly
    _ = fill_seed, inv_mask

    # Upsample metric DSM onto 0.10 m/px ortho grid
    dsm_full = cv2.resize(dsm_blend, (W, H_px), interpolation=cv2.INTER_LINEAR).astype(np.float32)

    dsm_tif = out_dir / "dsm_metric_f32.tif"
    with rasterio.open(
        dsm_tif, "w", driver="GTiff", height=H_px, width=W, count=1, dtype="float32",
        crs="EPSG:32610", transform=from_origin(orig_e + min_e, orig_n + max_n, gsd, gsd),
        nodata=-9999.0, tiled=True, blockxsize=256, blockysize=256, compress="ZSTD",
    ) as dst:
        dst.write(dsm_full, 1)
    print(f"[DSM] Wrote {dsm_tif} (filled cells: {int(dsm_mask.sum())}/{dh*dw}, median Z={z_med_global:.2f} m)")

    # 5. Ray-DSM Orthorectification (nadir-closest Voronoi ownership + strict NEAREST Float32)
    canvas = np.full((H_px, W), -9999.0, dtype=np.float32)
    best_dist2 = np.full((H_px, W), np.inf, dtype=np.float32)

    for i, r in enumerate(rows):
        stem = Path(r["FileName"]).stem
        raw = np.fromfile(cache_dir / f"{stem}_f32.raw", dtype=np.float32).reshape((fh, fw))
        b = boxes[i]
        # Pad bbox by 1.5 m to account for elevated roof/skylight projection shift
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

        # World-to-camera projection P_c = R_w2c * (P_w - C_i)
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

        dist2 = de * de + dn * dn
        sub_best = best_dist2[y0:y1, x0:x1]
        take = inside & (dist2 < sub_best)
        if not take.any():
            continue

        iu = np.floor(u[take]).astype(np.int32)
        iv = np.floor(v[take]).astype(np.int32)
        vals = raw[iv, iu]
        sub_c = canvas[y0:y1, x0:x1]
        sub_c[take] = vals
        sub_best[take] = dist2[take]

    valid = canvas != -9999.0
    raw_tif = out_dir / "orthomosaic_measured_f32.tif"
    with rasterio.open(
        raw_tif, "w", driver="GTiff", height=H_px, width=W, count=1, dtype="float32",
        crs="EPSG:32610", transform=from_origin(orig_e + min_e, orig_n + max_n, gsd, gsd),
        nodata=-9999.0, tiled=True, blockxsize=256, blockysize=256, compress="ZSTD",
    ) as dst:
        dst.write(canvas, 1)

    geo = {
        "epsg": 32610, "width": W, "height": H_px,
        "origin_easting": orig_e + min_e, "origin_northing": orig_n + max_n,
        "max_easting": orig_e + min_e + W * gsd, "min_northing": orig_n + max_n - H_px * gsd,
        "gsd_m": gsd, "nodata": -9999.0,
    }
    (out_dir / "grid_georef.json").write_text(json.dumps(geo, indent=2), encoding="utf-8")

    manifest = {
        "spec_version": "v17.3",
        "run_id": "ir_20261207_sfm_dsm",
        "mode": "Production",
        "resampling_measured": "Nearest",
        "epsg": 32610,
        "vertical_datum": "RelativeAltitudeAGL (triangulated SfM metric DSM)",
        "frames_ingested": n,
        "triangulated_points_3d": int(len(pts_3d)),
        "ray_gap_median_m": round(float(np.median(gaps)), 4),
        "ray_gap_p90_m": round(float(np.percentile(gaps, 90)), 4),
        "dsm_z_p10_m": round(float(z_p[1]), 3),
        "dsm_z_p50_m": round(float(z_p[3]), 3),
        "dsm_z_p90_m": round(float(z_p[5]), 3),
        "dsm_relief_p90_p10_m": round(float(z_p[5] - z_p[1]), 3),
        "measured_valid_pixels": int(valid.sum()),
        "continuous_filled_pixels": 0,
        "peak_delta_celsius": None,
        "elapsed_s": round(time.time() - t0, 2),
    }
    (out_dir / "run_manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    print(f"DONE in {time.time()-t0:.1f}s -> {out_dir}")


if __name__ == "__main__":
    main()
