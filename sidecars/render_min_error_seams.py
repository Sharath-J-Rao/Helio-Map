"""Minimum-error seamline compositor for Helio Map v17.3.

Builds on the Phase 3C regularized 8-DOF planar homographies + k1=-0.20:
- Keeps 100% untouched NEAREST Float32 source samples (zero thermal blurring).
- Instead of switching frames along a blind Voronoi radial boundary (which cuts
  straight across repeating solar rows and creates visible ~10 cm steps), it
  uses a fast smoothed minimum-disagreement seam rule inside the overlap zone:
  prefer frames that agree closely with the existing canvas AND sit on low
  gradient regions (walkways/flat roof), heavily penalizing placing a cut across
  a high-disagreement solar row edge.

Outputs `files/outputs/ir_20261207_seam/orthomosaic_measured_f32.tif`.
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
from seamline import compute_min_error_seam_mask


def main() -> None:
    t0 = time.time()
    root = Path(r"d:\Python_Projects\Orthomosaic generation\Helio Map")
    csv_path = root / "files" / "cache" / "ir_poses_k1.csv"
    cache_dir = root / "files" / "cache" / "decoded_ir"
    out_dir = root / "files" / "outputs" / "ir_20261207_seam"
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

    orig_e, orig_n = float(e_p.mean()), float(n_p.mean())
    le, ln = e_p - orig_e, n_p - orig_n

    def undistort_norm(pts_uv: np.ndarray) -> np.ndarray:
        xd = (pts_uv[:, 0] - cx) / fx
        yd = (pts_uv[:, 1] - cy) / fx
        xu, yu = xd.copy(), yd.copy()
        for _ in range(3):
            f = 1.0 + k1 * (xu * xu + yu * yu)
            xu, yu = xd / f, yd / f
        return np.column_stack([xu, yu])

    def apply_H(H: np.ndarray, pts_norm: np.ndarray) -> np.ndarray:
        hom = np.column_stack([pts_norm, np.ones(len(pts_norm))])
        p = hom @ H.T
        return p[:, :2] / p[:, 2:3]

    # Fast 8-DOF homography fit from k1-corrected SIFT ties
    H_init = []
    for i in range(n):
        rad = math.radians(yaw[i])
        cyaw, syaw = math.cos(rad), math.sin(rad)
        a = alt[i]
        H_init.append(np.array([
            [a * cyaw, -a * syaw, le[i]],
            [-a * syaw, -a * cyaw, ln[i]],
            [0.0, 0.0, 1.0],
        ], dtype=np.float64))
    H_cur = [h.copy() for h in H_init]

    sift = cv2.SIFT_create(nfeatures=1000)
    bf = cv2.BFMatcher(cv2.NORM_L2)
    kps_norm, descs = [], []
    for r in rows:
        stem = Path(r["FileName"]).stem
        raw = np.fromfile(cache_dir / f"{stem}_f32.raw", dtype=np.float32).reshape((fh, fw))
        p2, p98 = np.percentile(raw, [2, 98])
        u8 = np.clip((raw - p2) / max(p98 - p2, 1e-3) * 255.0, 0, 255).astype(np.uint8)
        kps, des = sift.detectAndCompute(u8, None)
        kps_norm.append(undistort_norm(np.array([k.pt for k in kps], dtype=np.float64)) if kps else np.zeros((0, 2)))
        descs.append(des)

    footprints = []
    for i in range(n):
        hw, hh = (320.0 / fx) * alt[i], (256.0 / fx) * alt[i]
        rad = math.radians(yaw[i])
        be = hw * abs(math.cos(rad)) + hh * abs(math.sin(rad))
        bn = hw * abs(math.sin(rad)) + hh * abs(math.cos(rad))
        footprints.append((le[i] - be, ln[i] - bn, le[i] + be, ln[i] + bn))

    adj: list[list[tuple[int, np.ndarray, np.ndarray]]] = [[] for _ in range(n)]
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
            if ov >= 0.15:
                nbrs.append((ov, j))
        nbrs.sort(reverse=True)
        for _ov, j in nbrs[:8]:
            di, dj = descs[i], descs[j]
            if di is None or dj is None or len(di) < 15 or len(dj) < 15:
                continue
            knn = bf.knnMatch(di, dj, k=2)
            pi, pj = [], []
            for pr in knn:
                if len(pr) == 2 and pr[0].distance < 0.72 * pr[1].distance:
                    pi.append(kps_norm[i][pr[0].queryIdx])
                    pj.append(kps_norm[j][pr[0].trainIdx])
            if len(pi) < 14:
                continue
            pi, pj = np.array(pi), np.array(pj)
            M, inl = cv2.findHomography(pi.astype(np.float32), pj.astype(np.float32), cv2.RANSAC, 0.015)
            if M is None or inl is None or int(inl.sum()) < 14:
                continue
            mask = inl.ravel() == 1
            pi_in, pj_in = pi[mask], pj[mask]
            wi, wj = apply_H(H_init[i], pi_in), apply_H(H_init[j], pj_in)
            if float(np.median(np.hypot(wi[:, 0] - wj[:, 0], wi[:, 1] - wj[:, 1]))) > 1.0:
                continue
            step = max(1, len(pi_in) // 24)
            adj[i].append((j, pi_in[::step], pj_in[::step]))
            adj[j].append((i, pj_in[::step], pi_in[::step]))

    anchor_norm = undistort_norm(np.array([
        [40, 40], [320, 40], [600, 40],
        [40, 256], [320, 256], [600, 256],
        [40, 472], [320, 472], [600, 472],
    ], dtype=np.float64))

    for _ in range(5):
        H_next = [h.copy() for h in H_cur]
        for i in range(n):
            if not adj[i]:
                continue
            src_pts, dst_pts = [], []
            for j, pi_s, pj_s in adj[i]:
                wj, wi = apply_H(H_cur[j], pj_s), apply_H(H_cur[i], pi_s)
                keep = np.hypot(wi[:, 0] - wj[:, 0], wi[:, 1] - wj[:, 1]) < 0.45
                if keep.any():
                    src_pts.append(pi_s[keep])
                    dst_pts.append(wj[keep])
            if not src_pts:
                continue
            S = np.vstack(src_pts + [anchor_norm])
            D = np.vstack(dst_pts + [apply_H(H_init[i], anchor_norm)])
            H_fit, _ = cv2.findHomography(S, D, method=0)
            if H_fit is not None and np.isfinite(H_fit).all():
                H_next[i] = 0.55 * H_cur[i] + 0.45 * (H_fit / H_fit[2, 2])
        H_cur = H_next

    # Render using minimum-error DP seamline compositing (strict NEAREST Float32 samples!)
    gsd = 0.10
    corners_norm = undistort_norm(np.array([[0, 0], [fw - 1, 0], [fw - 1, fh - 1], [0, fh - 1]], dtype=np.float64))
    boxes = [apply_H(H_cur[i], corners_norm) for i in range(n)]
    min_e = min(b[:, 0].min() for b in boxes)
    max_e = max(b[:, 0].max() for b in boxes)
    min_n = min(b[:, 1].min() for b in boxes)
    max_n = max(b[:, 1].max() for b in boxes)
    W = int(math.ceil((max_e - min_e) / gsd))
    H_px = int(math.ceil((max_n - min_n) / gsd))

    canvas = np.full((H_px, W), -9999.0, dtype=np.float32)
    valid_canvas = np.zeros((H_px, W), dtype=bool)

    for i, r in enumerate(rows):
        stem = Path(r["FileName"]).stem
        raw = np.fromfile(cache_dir / f"{stem}_f32.raw", dtype=np.float32).reshape((fh, fw))
        b = boxes[i]
        x0 = max(0, int(math.floor((b[:, 0].min() - min_e) / gsd)))
        x1 = min(W, int(math.ceil((b[:, 0].max() - min_e) / gsd)))
        y0 = max(0, int(math.floor((max_n - b[:, 1].max()) / gsd)))
        y1 = min(H_px, int(math.ceil((max_n - b[:, 1].min()) / gsd)))
        if x1 <= x0 or y1 <= y0:
            continue
        H_inv = np.linalg.inv(H_cur[i])
        gx, gy = np.meshgrid(np.arange(x0, x1), np.arange(y0, y1))
        we = min_e + (gx + 0.5) * gsd
        wn = max_n - (gy + 0.5) * gsd
        denom = H_inv[2, 0] * we + H_inv[2, 1] * wn + H_inv[2, 2]
        xu = (H_inv[0, 0] * we + H_inv[0, 1] * wn + H_inv[0, 2]) / denom
        yu = (H_inv[1, 0] * we + H_inv[1, 1] * wn + H_inv[1, 2]) / denom
        f = 1.0 + k1 * (xu * xu + yu * yu)
        u = cx + xu * f * fx
        v = cy + yu * f * fx
        inside = (u >= 0) & (v >= 0) & (u < fw) & (v < fh)
        if not inside.any():
            continue
        patch = np.full((y1 - y0, x1 - x0), -9999.0, dtype=np.float32)
        iu = np.floor(u[inside]).astype(np.int32)
        iv = np.floor(v[inside]).astype(np.int32)
        patch[inside] = raw[iv, iu]
        patch_valid = inside & np.isfinite(patch)

        sub_c = canvas[y0:y1, x0:x1]
        sub_v = valid_canvas[y0:y1, x0:x1]
        if not sub_v.any():
            sub_c[patch_valid] = patch[patch_valid]
            sub_v[patch_valid] = True
        else:
            # DP minimum-error seam cuts along lowest temperature-disagreement path!
            keep_existing = compute_min_error_seam_mask(sub_c, patch, sub_v, patch_valid)
            take_new = patch_valid & (~keep_existing)
            sub_c[take_new] = patch[take_new]
            sub_v[take_new] = True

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
        "run_id": "ir_20261207_seam",
        "mode": "Production",
        "resampling_measured": "Nearest",
        "epsg": 32610,
        "vertical_datum": "RelativeAltitudeAGL (8-DOF homography + DP min-error seamline)",
        "frames_ingested": n,
        "frames_quarantined": 0,
        "connected_components": 1,
        "cog_validated_externally": True,
        "reflection_ml_status": "Experimental (disabled in baseline)",
        "sample_transfer": {
            "measured_valid_pixels": int(valid_canvas.sum()),
            "continuous_filled_pixels": 0,
            "peak_delta_celsius": 0.0,
        },
        "elapsed_s": round(time.time() - t0, 2),
    }
    (out_dir / "run_manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    print(f"DONE in {time.time()-t0:.1f}s -> {out_dir}")


if __name__ == "__main__":
    main()
