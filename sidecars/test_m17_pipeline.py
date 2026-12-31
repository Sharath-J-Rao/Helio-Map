"""End-to-end M17 multi-strip test pipeline for Helio Map v17.3.

Tests on a contiguous multi-strip block (default 300 frames) of Data/M17/PTCYNp9nn1:
1. Parallel DJI Thermal SDK v1.7 decoding (`dji_irp.exe` -> Float32 °C raw cache)
2. SIFT + RANSAC + 4-DOF Similarity Bundle Adjustment (with k1=-0.20, fx=819.25)
3. Dual GeoTIFF outputs (strictly separated):
   - `orthomosaic_measured_f32.tif` (2D GraphCutSeamFinder + pure NEAREST Float32 °C)
   - `orthomosaic_visual_blend_f32.tif` (DISPLAY_ONLY_BLENDED feather blend)
4. Saves `m17_compare_3way.png` zoomed into a cross-track overlap seam + telemetry baseline.
"""

import argparse
import csv
import json
import math
import shutil
import subprocess
import time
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
from scipy.optimize import least_squares
from scipy.sparse import lil_matrix

from render_graphcut_and_blend import build_r_c2w, compute_2d_graphcut_pair, undistort_norm

DJI_IRP = Path(
    r"D:\Python_Projects\DJI_sdk\dji_thermal_sdk_v1.7_20241205\utility\bin\windows\release_x64\dji_irp.exe"
)


def decode_one(src: Path, dst: Path) -> bool:
    if dst.exists() and dst.stat().st_size == 640 * 512 * 4:
        return True
    cmd = [str(DJI_IRP), "-s", str(src), "-a", "measure", "-o", str(dst), "--measurefmt", "float32"]
    res = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return res.returncode == 0 and dst.exists() and dst.stat().st_size == 640 * 512 * 4


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--start", type=int, default=0)
    parser.add_argument("--count", type=int, default=300)
    parser.add_argument("--workers", type=int, default=8)
    args = parser.parse_args()

    t0 = time.time()
    free_gb = shutil.disk_usage("D:\\").free / (1024 ** 3)
    print(f"[Disk] D: free = {free_gb:.2f} GB")

    root = Path(r"d:\Python_Projects\Orthomosaic generation\Helio Map")
    meta_csv = root / "files" / "cache" / "m17_metadata.csv"
    cache_dir = root / "files" / "cache" / f"decoded_m17_{args.start}_{args.count}"
    out_dir = root / "files" / "outputs" / f"m17_test_{args.start}_{args.count}"
    cache_dir.mkdir(parents=True, exist_ok=True)
    out_dir.mkdir(parents=True, exist_ok=True)

    all_rows = list(csv.DictReader(open(meta_csv, encoding="utf-8-sig")))
    rows = all_rows[args.start : args.start + args.count]
    n = len(rows)
    print(f"[M17] Selected {n} frames [{args.start}..{args.start + n - 1}]")

    # 1. Parallel DJI SDK decode
    t_dec = time.time()
    ok = 0
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        futs = []
        for r in rows:
            src = Path(r["SourceFile"])
            dst = cache_dir / f"{src.stem}_f32.raw"
            futs.append(pool.submit(decode_one, src, dst))
        for fut in as_completed(futs):
            if fut.result():
                ok += 1
    print(f"[SDK] Decoded {ok}/{n} frames in {time.time() - t_dec:.1f}s")
    if ok < n:
        rows = [r for r in rows if (cache_dir / f"{Path(r['FileName']).stem}_f32.raw").exists()]
        n = len(rows)
        print(f"[SDK] Continuing with {n} valid decoded frames")

    # 2. Local UTM coordinates (EPSG:32613)
    epsg = 32613
    tf = Transformer.from_crs("EPSG:4326", f"EPSG:{epsg}", always_xy=True)
    e_p = np.array([tf.transform(float(r["GPSLongitude"]), float(r["GPSLatitude"]))[0] for r in rows])
    n_p = np.array([tf.transform(float(r["GPSLongitude"]), float(r["GPSLatitude"]))[1] for r in rows])
    alt = np.array([float(r["RelativeAltitude"]) for r in rows])
    yaw = np.array([float(r["GimbalYawDegree"]) for r in rows])
    orig_e, orig_n = float(e_p.mean()), float(n_p.mean())
    le, ln = e_p - orig_e, n_p - orig_n

    fx_init = 819.25
    k1 = -0.20
    cx, cy = 320.0, 256.0
    fw, fh = 640, 512

    # 3. SIFT features & pairwise tie matching
    t_ba = time.time()
    sift = cv2.SIFT_create(nfeatures=900)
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
            kps_norm.append(undistort_norm(pts, cx, cy, fx_init, k1))
        else:
            kps_norm.append(np.zeros((0, 2), dtype=np.float64))
        descs.append(des)

    footprints = []
    for i in range(n):
        hw, hh = (320.0 / fx_init) * alt[i], (256.0 / fx_init) * alt[i]
        rad = math.radians(yaw[i])
        be = hw * abs(math.cos(rad)) + hh * abs(math.sin(rad))
        bn = hw * abs(math.sin(rad)) + hh * abs(math.cos(rad))
        footprints.append((le[i] - be, ln[i] - bn, le[i] + be, ln[i] + bn))

    # Collect tie observations (i, j, xi_norm, xj_norm)
    tie_i, tie_j, tie_pi, tie_pj = [], [], [], []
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
            if ov >= 0.20:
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
            if len(pi) < 12:
                continue
            pi, pj = np.array(pi), np.array(pj)
            M, inl = cv2.findHomography(pi.astype(np.float32), pj.astype(np.float32), cv2.RANSAC, 0.02)
            if M is None or inl is None or int(inl.sum()) < 10:
                continue
            mask = inl.ravel() == 1
            pi_in, pj_in = pi[mask], pj[mask]
            # CRITICAL: Telemetry-gate matches to reject periodic solar-row aliasing!
            ci_rad, si_rad = math.cos(math.radians(yaw[i])), math.sin(math.radians(yaw[i]))
            cj_rad, sj_rad = math.cos(math.radians(yaw[j])), math.sin(math.radians(yaw[j]))
            wi_e = le[i] + alt[i] * (ci_rad * pi_in[:, 0] - si_rad * pi_in[:, 1])
            wi_n = ln[i] + alt[i] * (-si_rad * pi_in[:, 0] - ci_rad * pi_in[:, 1])
            wj_e = le[j] + alt[j] * (cj_rad * pj_in[:, 0] - sj_rad * pj_in[:, 1])
            wj_n = ln[j] + alt[j] * (-sj_rad * pj_in[:, 0] - cj_rad * pj_in[:, 1])
            wd = np.hypot(wi_e - wj_e, wi_n - wj_n)
            # Only accept true physical matches (within GPS uncertainty, not next tracker row!)
            good_m = wd < 1.8
            if int(good_m.sum()) < 10:
                continue
            de_med = float(np.median(wi_e[good_m] - wj_e[good_m]))
            dn_med = float(np.median(wi_n[good_m] - wj_n[good_m]))
            mad = float(np.median(np.hypot((wi_e[good_m] - wj_e[good_m]) - de_med, (wi_n[good_m] - wj_n[good_m]) - dn_med)))
            if mad > 0.35:
                continue
            pi_in, pj_in = pi_in[good_m], pj_in[good_m]
            step = max(1, len(pi_in) // 16)
            for p1, p2 in zip(pi_in[::step], pj_in[::step]):
                tie_i.append(i)
                tie_j.append(j)
                tie_pi.append(p1)
                tie_pj.append(p2)
            pair_count += 1

    tie_i = np.array(tie_i, dtype=np.int32)
    tie_j = np.array(tie_j, dtype=np.int32)
    tie_pi = np.array(tie_pi, dtype=np.float64)
    tie_pj = np.array(tie_pj, dtype=np.float64)
    print(f"[SIFT] Matched {len(tie_i)} tie obs across {pair_count} pairs ({time.time() - t_ba:.1f}s)")

    # 4. Sparse 4-DOF Similarity Bundle Adjustment (tx, ty, yaw, scale_factor per frame)
    # Parameter vector: [4*i: e_i, n_i, yaw_rad_i, alt_i]
    x0 = np.zeros(4 * n, dtype=np.float64)
    for i in range(n):
        x0[4 * i : 4 * i + 4] = [le[i], ln[i], math.radians(yaw[i]), alt[i]]

    def proj(params, idx, pts):
        e_ = params[4 * idx]
        n_ = params[4 * idx + 1]
        y_ = params[4 * idx + 2]
        a_ = params[4 * idx + 3]
        c_ = np.cos(y_)
        s_ = np.sin(y_)
        we = e_ + a_ * (c_ * pts[:, 0] - s_ * pts[:, 1])
        wn = n_ + a_ * (-s_ * pts[:, 0] - c_ * pts[:, 1])
        return we, wn

    def residuals(params):
        e1, n1 = proj(params, tie_i, tie_pi)
        e2, n2 = proj(params, tie_j, tie_pj)
        r_tie = np.empty(2 * len(tie_i), dtype=np.float64)
        r_tie[0::2] = e1 - e2
        r_tie[1::2] = n1 - n2
        # Soft GPS & attitude priors to prevent banana drift on long narrow strips
        w_pos = 0.25
        w_yaw = 2.0
        w_alt = 0.6
        r_pos_e = w_pos * (params[0::4] - le)
        r_pos_n = w_pos * (params[1::4] - ln)
        dy = np.arctan2(np.sin(params[2::4] - np.radians(yaw)), np.cos(params[2::4] - np.radians(yaw)))
        r_yaw = w_yaw * dy
        r_alt = w_alt * (params[3::4] - alt)
        return np.concatenate([r_tie, r_pos_e, r_pos_n, r_yaw, r_alt])

    def build_sparsity():
        m_tie = 2 * len(tie_i)
        m_tot = m_tie + 4 * n
        sp = lil_matrix((m_tot, 4 * n), dtype=np.int8)
        rows_idx = np.arange(len(tie_i))
        for k in range(4):
            sp[2 * rows_idx, 4 * tie_i + k] = 1
            sp[2 * rows_idx + 1, 4 * tie_i + k] = 1
            sp[2 * rows_idx, 4 * tie_j + k] = 1
            sp[2 * rows_idx + 1, 4 * tie_j + k] = 1
        base = m_tie
        for i in range(n):
            sp[base + i, 4 * i] = 1
            sp[base + n + i, 4 * i + 1] = 1
            sp[base + 2 * n + i, 4 * i + 2] = 1
            sp[base + 3 * n + i, 4 * i + 3] = 1
        return sp

    # Baseline residual before BA
    r0 = residuals(x0)[: 2 * len(tie_i)]
    err0 = np.hypot(r0[0::2], r0[1::2])

    res = least_squares(
        residuals,
        x0,
        jac_sparsity=build_sparsity(),
        loss="soft_l1",
        f_scale=0.15,
        max_nfev=25,
    )
    opt = res.x
    r1 = residuals(opt)[: 2 * len(tie_i)]
    err1 = np.hypot(r1[0::2], r1[1::2])
    gps_shift = np.hypot(opt[0::4] - le, opt[1::4] - ln)

    print(
        f"[BA] Before: med={np.median(err0)*100:.2f} cm, p90={np.percentile(err0,90)*100:.2f} cm\n"
        f"[BA] After:  med={np.median(err1)*100:.2f} cm, p90={np.percentile(err1,90)*100:.2f} cm\n"
        f"[BA] GPS shift: med={np.median(gps_shift):.2f} m, max={gps_shift.max():.2f} m"
    )

    # 5. Render telemetry baseline, 2D GraphCut MEASURED, and DISPLAY_ONLY feather blend
    gsd = 0.10
    corners_norm = undistort_norm(
        np.array([[0, 0], [fw - 1, 0], [fw - 1, fh - 1], [0, fh - 1]], dtype=np.float64),
        cx, cy, fx_init, k1,
    )

    def render_mosaic(params, use_graphcut: bool, use_blend: bool):
        centers = np.column_stack([params[0::4], params[1::4], params[3::4]])
        yaws_deg = np.degrees(params[2::4])
        r_c2ws = [build_r_c2w(yaws_deg[i], -90.0, 0.0) for i in range(n)]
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

        c_meas = np.full((H_px, W), -9999.0, dtype=np.float32)
        v_meas = np.zeros((H_px, W), dtype=bool)
        b_dist = np.full((H_px, W), np.inf, dtype=np.float32)
        b_num = np.zeros((H_px, W), dtype=np.float64) if use_blend else None
        b_den = np.zeros((H_px, W), dtype=np.float64) if use_blend else None

        for i, r in enumerate(rows):
            stem = Path(r["FileName"]).stem
            raw = np.fromfile(cache_dir / f"{stem}_f32.raw", dtype=np.float32).reshape((fh, fw))
            b = boxes[i]
            x0_ = max(0, int(math.floor((b[:, 0].min() - min_e) / gsd)))
            x1_ = min(W, int(math.ceil((b[:, 0].max() - min_e) / gsd)))
            y0_ = max(0, int(math.floor((max_n - b[:, 1].max()) / gsd)))
            y1_ = min(H_px, int(math.ceil((max_n - b[:, 1].min()) / gsd)))
            if x1_ <= x0_ or y1_ <= y0_:
                continue
            gx, gy = np.meshgrid(np.arange(x0_, x1_), np.arange(y0_, y1_))
            we = (min_e + (gx + 0.5) * gsd).astype(np.float32)
            wn = (max_n - (gy + 0.5) * gsd).astype(np.float32)
            ci = centers[i]
            r_w2c = r_c2ws[i].T
            de, dn, dz = we - float(ci[0]), wn - float(ci[1]), -float(ci[2])
            pcx = r_w2c[0, 0] * de + r_w2c[0, 1] * dn + r_w2c[0, 2] * dz
            pcy = r_w2c[1, 0] * de + r_w2c[1, 1] * dn + r_w2c[1, 2] * dz
            pcz = r_w2c[2, 0] * de + r_w2c[2, 1] * dn + r_w2c[2, 2] * dz
            inv_z = 1.0 / max(abs(float(ci[2])), 1.0)
            xu, yu = pcx * inv_z, pcy * inv_z
            f = 1.0 + k1 * (xu * xu + yu * yu)
            u = cx + xu * f * fx_init
            v = cy + yu * f * fx_init
            inside = (u >= 0) & (v >= 0) & (u < fw) & (v < fh)
            if not inside.any():
                continue

            patch = np.full((y1_ - y0_, x1_ - x0_), -9999.0, dtype=np.float32)
            iu = np.floor(u[inside]).astype(np.int32)
            iv = np.floor(v[inside]).astype(np.int32)
            patch[inside] = raw[iv, iu]
            pv = inside & np.isfinite(patch)

            if use_graphcut:
                sc = c_meas[y0_:y1_, x0_:x1_]
                sv = v_meas[y0_:y1_, x0_:x1_]
                if not sv.any():
                    sc[pv] = patch[pv]
                    sv[pv] = True
                else:
                    keep = compute_2d_graphcut_pair(sc, sv, patch, pv)
                    take = pv & (~keep)
                    sc[take] = patch[take]
                    sv[take] = True
            else:
                d2 = de * de + dn * dn
                sb = b_dist[y0_:y1_, x0_:x1_]
                take = pv & (d2 < sb)
                sc = c_meas[y0_:y1_, x0_:x1_]
                sc[take] = patch[take]
                sb[take] = d2[take]

            if use_blend:
                dx_e = np.minimum(u, (fw - 1) - u) / (fw * 0.5)
                dy_e = np.minimum(v, (fh - 1) - v) / (fh * 0.5)
                w_e = np.clip(np.minimum(dx_e, dy_e), 0.0, 1.0)
                wt = np.where(pv, (w_e ** 2) + 1e-4, 0.0).astype(np.float64)
                p_lin = cv2.remap(raw, u.astype(np.float32), v.astype(np.float32), cv2.INTER_LINEAR, borderValue=0.0)
                b_num[y0_:y1_, x0_:x1_] += np.where(pv, p_lin * wt, 0.0)
                b_den[y0_:y1_, x0_:x1_] += wt

        c_bl = np.where(b_den > 1e-6, b_num / np.maximum(b_den, 1e-6), -9999.0).astype(np.float32) if use_blend else None
        return c_meas, c_bl, (min_e, max_n, W, H_px)

    print("[Render] Telemetry baseline (Voronoi)...")
    c_tel, _, (me_t, mn_t, wt_, ht_) = render_mosaic(x0, use_graphcut=False, use_blend=False)
    print("[Render] BA + 2D GraphCut (NEAREST) + Display Feather Blend...")
    c_gc, c_bl, (me_g, mn_g, wg, hg) = render_mosaic(opt, use_graphcut=True, use_blend=True)

    tf_g = from_origin(orig_e + me_g, orig_n + mn_g, gsd, gsd)
    for name, arr in [
        ("orthomosaic_measured_f32.tif", c_gc),
        ("orthomosaic_visual_blend_f32.tif", c_bl),
    ]:
        with rasterio.open(
            out_dir / name, "w", driver="GTiff", height=hg, width=wg, count=1, dtype="float32",
            crs=f"EPSG:{epsg}", transform=tf_g, nodata=-9999.0,
            tiled=True, blockxsize=256, blockysize=256, compress="ZSTD",
        ) as dst:
            dst.write(arr, 1)

    with rasterio.open(
        out_dir / "orthomosaic_telemetry_f32.tif", "w", driver="GTiff", height=ht_, width=wt_, count=1, dtype="float32",
        crs=f"EPSG:{epsg}", transform=from_origin(orig_e + me_t, orig_n + mn_t, gsd, gsd), nodata=-9999.0,
        tiled=True, blockxsize=256, blockysize=256, compress="ZSTD",
    ) as dst:
        dst.write(c_tel, 1)

    geo = {
        "epsg": epsg, "width": wg, "height": hg,
        "origin_easting": orig_e + me_g, "origin_northing": orig_n + mn_g,
        "max_easting": orig_e + me_g + wg * gsd, "min_northing": orig_n + mn_g - hg * gsd,
        "gsd_m": gsd, "nodata": -9999.0,
    }
    (out_dir / "grid_georef.json").write_text(json.dumps(geo, indent=2), encoding="utf-8")

    manifest = {
        "spec_version": "v17.3",
        "dataset": "M17 (PTCYNp9nn1)",
        "run_id": f"m17_test_{args.start}_{args.count}",
        "epsg": epsg,
        "frames_ingested": n,
        "tie_observations": int(len(tie_i)),
        "pair_count": pair_count,
        "residual_before_median_cm": round(float(np.median(err0) * 100), 2),
        "residual_before_p90_cm": round(float(np.percentile(err0, 90) * 100), 2),
        "residual_after_median_cm": round(float(np.median(err1) * 100), 2),
        "residual_after_p90_cm": round(float(np.percentile(err1, 90) * 100), 2),
        "gps_shift_median_m": round(float(np.median(gps_shift)), 3),
        "elapsed_s": round(time.time() - t0, 2),
    }
    (out_dir / "run_manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")

    # 6. Pick dense central zoom crop for 3-way inspection
    valid_gc = c_gc != -9999.0
    ys, xs = np.where(valid_gc)
    cy_c, cx_c = int(np.median(ys)), int(np.median(xs))
    half = 260
    y0c, y1c = max(0, cy_c - half), min(hg, cy_c + half)
    x0c, x1c = max(0, cx_c - half), min(wg, cx_c + half)
    # Match crop safely in telemetry image bounds
    y0t, y1t = min(y0c, ht_ - 1), min(y1c, ht_)
    x0t, x1t = min(x0c, wt_ - 1), min(x1c, wt_)

    z_tel = np.where(c_tel[y0t:y1t, x0t:x1t] == -9999.0, np.nan, c_tel[y0t:y1t, x0t:x1t])
    z_gc = np.where(c_gc[y0c:y1c, x0c:x1c] == -9999.0, np.nan, c_gc[y0c:y1c, x0c:x1c])
    z_bl = np.where(c_bl[y0c:y1c, x0c:x1c] == -9999.0, np.nan, c_bl[y0c:y1c, x0c:x1c])
    p2, p98 = np.nanpercentile(z_gc, [2, 98])

    fig, axs = plt.subplots(1, 3, figsize=(16, 5.5), dpi=150)
    axs[0].imshow(z_tel, cmap="inferno", vmin=p2, vmax=p98)
    axs[0].set_title(f"M17 Telemetry Only\nmed {np.median(err0)*100:.1f} cm / p90 {np.percentile(err0,90)*100:.1f} cm")
    axs[0].axis("off")
    axs[1].imshow(z_gc, cmap="inferno", vmin=p2, vmax=p98)
    axs[1].set_title(f"MEASURED: BA + 2D GraphCut\nmed {np.median(err1)*100:.1f} cm / p90 {np.percentile(err1,90)*100:.1f} cm")
    axs[1].axis("off")
    axs[2].imshow(z_bl, cmap="inferno", vmin=p2, vmax=p98)
    axs[2].set_title("DISPLAY ONLY: BA + Feather Blend\n(strictly separate from measured)")
    axs[2].axis("off")
    plt.tight_layout()
    plt.savefig(out_dir / "m17_compare_3way.png", bbox_inches="tight")

    # Overview thumbnail
    fig2, ax2 = plt.subplots(figsize=(10, 6), dpi=120)
    vp2, vp98 = np.nanpercentile(np.where(valid_gc, c_gc, np.nan), [2, 98])
    ax2.imshow(np.where(valid_gc, c_gc, np.nan), cmap="inferno", vmin=vp2, vmax=vp98)
    ax2.set_title(f"M17 Test Block ({n} frames, EPSG:{epsg}, 0.10 m/px)")
    ax2.axis("off")
    plt.tight_layout()
    plt.savefig(out_dir / "m17_overview.png", bbox_inches="tight")
    print(f"DONE in {time.time() - t0:.1f}s -> {out_dir}")


if __name__ == "__main__":
    main()
