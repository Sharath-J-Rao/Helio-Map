"""Phase 3B Global 4-DOF Similarity Bundle Adjustment for Helio Map v17.3.

Self-calibrates effective focal length (fx = fy) from real flight SIFT inliers,
matches ALL overlapping along-track & cross-track pairs via 4-DOF RANSAC
(`cv2.estimateAffinePartial2D`), and solves joint per-frame
`(easting, northing, yaw_deg, rel_alt)` to eliminate scale, yaw, and GPS steps.

Only reads Float32 frames to extract normalized u8 feature proxies; source
Float32 temperatures are NEVER modified.
"""

import argparse
import csv
import json
import math
import time
from pathlib import Path

import cv2
import numpy as np
from pyproj import Transformer
from scipy.sparse import lil_matrix
from scipy.sparse.linalg import lsqr


def run_bundle_adjust(
    metadata_csv: Path,
    cache_dir: Path,
    out_csv: Path,
    epsg: int = 32610,
    min_overlap: float = 0.15,
    min_inliers: int = 12,
    k1: float = -0.20,
) -> dict:
    t0 = time.time()
    rows = [
        r for r in csv.DictReader(open(metadata_csv, encoding="utf-8-sig"))
        if float(r["GimbalPitchDegree"]) <= -85.0
    ]
    n = len(rows)
    tf = Transformer.from_crs("EPSG:4326", f"EPSG:{epsg}", always_xy=True)
    tf_inv = Transformer.from_crs(f"EPSG:{epsg}", "EPSG:4326", always_xy=True)

    cx, cy = 320.0, 256.0
    fw, fh = 640, 512

    e_gps = np.zeros(n)
    n_gps = np.zeros(n)
    alt = np.zeros(n)
    yaw_deg = np.zeros(n)
    for i, r in enumerate(rows):
        e, nr = tf.transform(float(r["GPSLongitude"]), float(r["GPSLatitude"]))
        e_gps[i], n_gps[i] = e, nr
        alt[i] = max(float(r["RelativeAltitude"]), 1.0)
        yaw_deg[i] = float(r["GimbalYawDegree"])

    # Step 1: Extract SIFT keypoints ONCE per frame.
    sift = cv2.SIFT_create(nfeatures=1200)
    bf = cv2.BFMatcher(cv2.NORM_L2)
    kps_list = []
    descs = []
    for i, r in enumerate(rows):
        stem = Path(r["FileName"]).stem
        raw = np.fromfile(cache_dir / f"{stem}_f32.raw", dtype=np.float32).reshape((fh, fw))
        p2, p98 = np.percentile(raw, [2, 98])
        u8 = np.clip((raw - p2) / max(p98 - p2, 1e-3) * 255.0, 0, 255).astype(np.uint8)
        kps, des = sift.detectAndCompute(u8, None)
        kps_list.append(np.array([k.pt for k in kps], dtype=np.float64) if kps else np.zeros((0, 2)))
        descs.append(des)

    # Step 2: Self-calibrate effective focal length fx from consecutive frames.
    fx_samples = []
    for i in range(0, min(n - 1, 240), 4):
        step_m = math.hypot(e_gps[i + 1] - e_gps[i], n_gps[i + 1] - n_gps[i])
        if step_m < 2.0 or step_m > 8.0:
            continue
        di, dj = descs[i], descs[i + 1]
        if di is None or dj is None or len(di) < 30 or len(dj) < 30:
            continue
        knn = bf.knnMatch(di, dj, k=2)
        p0, p1 = [], []
        for pair in knn:
            if len(pair) == 2 and pair[0].distance < 0.72 * pair[1].distance:
                p0.append(kps_list[i][pair[0].queryIdx])
                p1.append(kps_list[i + 1][pair[0].trainIdx])
        if len(p0) < 25:
            continue
        p0 = np.array(p0, np.float32)
        p1 = np.array(p1, np.float32)
        M, inl = cv2.estimateAffinePartial2D(p0, p1, method=cv2.RANSAC, ransacReprojThreshold=1.5)
        if M is None or inl is None or inl.sum() < 20:
            continue
        dp = np.linalg.norm(p1[inl.ravel() == 1] - p0[inl.ravel() == 1], axis=1)
        med_px = float(np.median(dp))
        if med_px > 40:
            fx_samples.append(med_px * 0.5 * (alt[i] + alt[i + 1]) / step_m)
    fx_cal = float(np.median(fx_samples)) if fx_samples else 758.3333

    # Step 3: Candidate overlap pairs using calibrated fx.
    footprints = []
    for i in range(n):
        hw = (320.0 / fx_cal) * alt[i]
        hh = (256.0 / fx_cal) * alt[i]
        rad = math.radians(yaw_deg[i])
        be = hw * abs(math.cos(rad)) + hh * abs(math.sin(rad))
        bn = hw * abs(math.sin(rad)) + hh * abs(math.cos(rad))
        footprints.append((e_gps[i] - be, n_gps[i] - bn, e_gps[i] + be, n_gps[i] + bn))

    cand_edges = []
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
            aj = (ej1 - ej0) * (nj1 - nj0)
            ov = (iw * ih) / min(ai, aj)
            if ov >= min_overlap:
                nbrs.append((ov, j))
        nbrs.sort(reverse=True)
        for _ov, j in nbrs[:12]:
            cand_edges.append((i, j))

    # Step 4: Match ALL pairs via 4-DOF RANSAC (`estimateAffinePartial2D`) -> keep pairwise tie-points!
    def undistort_norm(pts_uv):
        xd = (pts_uv[:, 0] - cx) / fx_cal
        yd = (pts_uv[:, 1] - cy) / fx_cal
        xu, yu = xd.copy(), yd.copy()
        if abs(k1) > 1e-9:
            for _ in range(3):
                f = 1.0 + k1 * (xu * xu + yu * yu)
                xu = xd / f
                yu = yd / f
        return xu, yu

    def cam_to_world(pts_uv, e_c, n_c, a_c, y_deg):
        rad = math.radians(y_deg)
        cyaw, syaw = math.cos(rad), math.sin(rad)
        xu, yu = undistort_norm(pts_uv)
        e0 = xu * a_c
        n0 = -yu * a_c
        return np.column_stack([e_c + e0 * cyaw + n0 * syaw, n_c - e0 * syaw + n0 * cyaw])

    def cam_offsets(pts_uv, a_c, y_deg):
        rad = math.radians(y_deg)
        cyaw, syaw = math.cos(rad), math.sin(rad)
        xu, yu = undistort_norm(pts_uv)
        e0 = xu * a_c
        n0 = -yu * a_c
        return e0 * cyaw + n0 * syaw, -e0 * syaw + n0 * cyaw

    edge_matches = []  # (i, j, pts_i_uv, pts_j_uv)
    for (i, j) in cand_edges:
        di, dj = descs[i], descs[j]
        if di is None or dj is None or len(di) < 15 or len(dj) < 15:
            continue
        knn = bf.knnMatch(di, dj, k=2)
        p0, p1 = [], []
        for pair in knn:
            if len(pair) == 2 and pair[0].distance < 0.72 * pair[1].distance:
                p0.append(kps_list[i][pair[0].queryIdx])
                p1.append(kps_list[j][pair[0].trainIdx])
        if len(p0) < min_inliers:
            continue
        p0 = np.array(p0, np.float64)
        p1 = np.array(p1, np.float64)
        M, inl = cv2.estimateAffinePartial2D(
            p0.astype(np.float32), p1.astype(np.float32),
            method=cv2.RANSAC, ransacReprojThreshold=1.5
        )
        if M is None or inl is None or int(inl.sum()) < min_inliers:
            continue
        mask = inl.ravel() == 1
        pi_in = p0[mask]
        pj_in = p1[mask]
        # Reject wild false-positives far from GPS prior (> 6 m median world discrepancy)
        wi = cam_to_world(pi_in, e_gps[i], n_gps[i], alt[i], yaw_deg[i])
        wj = cam_to_world(pj_in, e_gps[j], n_gps[j], alt[j], yaw_deg[j])
        diff = wi - wj
        if float(np.median(np.hypot(diff[:, 0], diff[:, 1]))) > 6.0:
            continue
        # Subsample up to 24 evenly spaced tie-points per edge for fast sparse solve
        step = max(1, len(pi_in) // 24)
        edge_matches.append((i, j, pi_in[::step], pj_in[::step]))

    # Step 5: Iterative linearized 4-DOF Bundle Adjustment over (e, n, yaw_rad, log_alt).
    cur_e = e_gps.copy()
    cur_n = n_gps.copy()
    cur_y = yaw_deg.copy()
    cur_a = alt.copy()

    def build_and_solve(matches_list, iters=5, w_gps_pos=0.45, w_yaw=18.0, w_alt=10.0, huber_m=0.25):
        nonlocal cur_e, cur_n, cur_y, cur_a
        nvars = 4 * n
        for it in range(iters):
            num_ties = sum(len(m[2]) for m in matches_list)
            A = lil_matrix((2 * num_ties + 4 * n, nvars), dtype=np.float64)
            b = np.zeros(2 * num_ties + 4 * n, dtype=np.float64)
            row = 0
            # Priors keep global position pinned to EPSG:32610 without warping the roof
            for i in range(n):
                base = 4 * i
                A[row, base + 0] = w_gps_pos
                b[row] = w_gps_pos * (e_gps[i] - cur_e[i])
                row += 1
                A[row, base + 1] = w_gps_pos
                b[row] = w_gps_pos * (n_gps[i] - cur_n[i])
                row += 1
                dy_rad = math.radians(((yaw_deg[i] - cur_y[i] + 180.0) % 360.0) - 180.0)
                A[row, base + 2] = w_yaw
                b[row] = w_yaw * dy_rad
                row += 1
                A[row, base + 3] = w_alt
                b[row] = w_alt * math.log(alt[i] / cur_a[i])
                row += 1

            # Tie-point reprojection residuals:
            #   W_i(e_i, n_i, y_i, a_i) - W_j(e_j, n_j, y_j, a_j) = 0
            # Derivatives wrt y (radians, CW): d(de)/dy = dn, d(dn)/dy = -de
            # Derivatives wrt log(a):          d(de)/d(ln a) = de, d(dn)/d(ln a) = dn
            for (i, j, pi_uv, pj_uv) in matches_list:
                dei, dni = cam_offsets(pi_uv, cur_a[i], cur_y[i])
                dej, dnj = cam_offsets(pj_uv, cur_a[j], cur_y[j])
                res_e = (cur_e[j] + dej) - (cur_e[i] + dei)
                res_n = (cur_n[j] + dnj) - (cur_n[i] + dni)
                dist = np.hypot(res_e, res_n)
                bi, bj = 4 * i, 4 * j
                for k in range(len(pi_uv)):
                    w = 1.0 if dist[k] <= huber_m else math.sqrt(huber_m / max(dist[k], 1e-6))
                    # Easting equation
                    A[row, bi + 0] = w
                    A[row, bi + 2] = w * dni[k]
                    A[row, bi + 3] = w * dei[k]
                    A[row, bj + 0] = -w
                    A[row, bj + 2] = -w * dnj[k]
                    A[row, bj + 3] = -w * dej[k]
                    b[row] = w * res_e[k]
                    row += 1
                    # Northing equation
                    A[row, bi + 1] = w
                    A[row, bi + 2] = -w * dei[k]
                    A[row, bi + 3] = w * dni[k]
                    A[row, bj + 1] = -w
                    A[row, bj + 2] = w * dej[k]
                    A[row, bj + 3] = -w * dnj[k]
                    b[row] = w * res_n[k]
                    row += 1

            dx = lsqr(A[:row].tocsr(), b[:row], atol=1e-7, btol=1e-7)[0]
            cur_e += dx[0::4]
            cur_n += dx[1::4]
            cur_y += np.degrees(dx[2::4])
            cur_a *= np.exp(np.clip(dx[3::4], -0.15, 0.15))

    def compute_residuals():
        rs = []
        for (i, j, pi_uv, pj_uv) in edge_matches:
            wi = cam_to_world(pi_uv, cur_e[i], cur_n[i], cur_a[i], cur_y[i])
            wj = cam_to_world(pj_uv, cur_e[j], cur_n[j], cur_a[j], cur_y[j])
            rs.extend(np.hypot(wi[:, 0] - wj[:, 0], wi[:, 1] - wj[:, 1]).tolist())
        return np.array(rs) if rs else np.array([0.0])

    r_before = compute_residuals()
    build_and_solve(edge_matches, iters=6)
    r_after = compute_residuals()

    corr = np.hypot(cur_e - e_gps, cur_n - n_gps)
    dyaw = np.abs(((cur_y - yaw_deg + 180.0) % 360.0) - 180.0)

    fieldnames = list(rows[0].keys())
    with open(out_csv, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fieldnames)
        w.writeheader()
        for i, r in enumerate(rows):
            lon_new, lat_new = tf_inv.transform(cur_e[i], cur_n[i])
            r2 = dict(r)
            r2["GPSLongitude"] = f"{lon_new:.9f}"
            r2["GPSLatitude"] = f"{lat_new:.9f}"
            r2["RelativeAltitude"] = f"{cur_a[i]:.4f}"
            r2["GimbalYawDegree"] = f"{cur_y[i]:.4f}"
            w.writerow(r2)

    return {
        "frames": n,
        "calibrated_fx_px": round(fx_cal, 2),
        "k1": k1,
        "matched_edges": len(edge_matches),
        "connected_frames": len({x for m in edge_matches for x in (m[0], m[1])}),
        "total_tie_points": int(sum(len(m[2]) for m in edge_matches)),
        "tie_residual_before_median_m": round(float(np.median(r_before)), 4),
        "tie_residual_after_median_m": round(float(np.median(r_after)), 4),
        "tie_residual_after_p90_m": round(float(np.percentile(r_after, 90)), 4),
        "gps_correction_median_m": round(float(np.median(corr)), 3),
        "gps_correction_p90_m": round(float(np.percentile(corr, 90)), 3),
        "yaw_correction_median_deg": round(float(np.median(dyaw)), 3),
        "yaw_correction_p90_deg": round(float(np.percentile(dyaw, 90)), 3),
        "elapsed_s": round(time.time() - t0, 2),
    }


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--metadata-csv", required=True)
    p.add_argument("--cache-dir", required=True)
    p.add_argument("--out-csv", required=True)
    p.add_argument("--k1", type=float, default=-0.20)
    args = p.parse_args()
    stats = run_bundle_adjust(Path(args.metadata_csv), Path(args.cache_dir), Path(args.out_csv), k1=args.k1)
    print(json.dumps(stats, indent=2))
