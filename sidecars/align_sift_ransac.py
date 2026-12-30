"""Phase 3 SIFT + RANSAC Geometric Tie-Point Aligner for Helio Map v17.3.

Exact sign contract:
  For a verified tie-point seen at world coords (e_i, n_i) in frame i and
  (e_j, n_j) in frame j, moving frame j by (+de, +dn) where:
      de = e_i - e_j,   dn = n_i - n_j
  places the physical feature at the exact same ground point in both frames.

Only reads Float32 frames to build normalized u8 feature-detection proxies;
source Float32 temperatures are NEVER modified.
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


def align_with_sift(
    metadata_csv: Path,
    cache_dir: Path,
    out_csv: Path,
    epsg: int = 32610,
    max_shift_m: float = 4.0,
    inlier_thresh_m: float = 0.35,
    min_inliers: int = 8,
    min_overlap: float = 0.15,
    w_gps: float = 0.08,
) -> dict:
    t0 = time.time()
    rows = [
        r for r in csv.DictReader(open(metadata_csv, encoding="utf-8-sig"))
        if float(r["GimbalPitchDegree"]) <= -85.0
    ]
    n = len(rows)
    tf = Transformer.from_crs("EPSG:4326", f"EPSG:{epsg}", always_xy=True)
    tf_inv = Transformer.from_crs(f"EPSG:{epsg}", "EPSG:4326", always_xy=True)

    # Nominal M3T intrinsics (9.1 mm / 12 um).
    fx = fy = 758.3333
    cx, cy = 320.0, 256.0
    fw, fh = 640, 512

    e_gps = np.zeros(n)
    n_gps = np.zeros(n)
    alt = np.zeros(n)
    yaw_deg = np.zeros(n)
    footprints = []

    for i, r in enumerate(rows):
        e, nr = tf.transform(float(r["GPSLongitude"]), float(r["GPSLatitude"]))
        e_gps[i], n_gps[i] = e, nr
        alt[i] = max(float(r["RelativeAltitude"]), 1.0)
        yaw_deg[i] = float(r["GimbalYawDegree"])
        hw = (320.0 / fx) * alt[i]
        hh = (256.0 / fy) * alt[i]
        rad = math.radians(yaw_deg[i])
        be = hw * abs(math.cos(rad)) + hh * abs(math.sin(rad))
        bn = hw * abs(math.sin(rad)) + hh * abs(math.cos(rad))
        footprints.append((e - be, nr - bn, e + be, nr + bn))

    # Extract SIFT keypoints ONCE per frame and project every keypoint to world (e, n).
    sift = cv2.SIFT_create(nfeatures=1000)
    kps_world = []
    descs = []
    for i, r in enumerate(rows):
        stem = Path(r["FileName"]).stem
        raw = np.fromfile(cache_dir / f"{stem}_f32.raw", dtype=np.float32).reshape((fh, fw))
        p2, p98 = np.percentile(raw, [2, 98])
        u8 = np.clip((raw - p2) / max(p98 - p2, 1e-3) * 255.0, 0, 255).astype(np.uint8)
        kps, des = sift.detectAndCompute(u8, None)
        if des is None or len(kps) == 0:
            kps_world.append(np.zeros((0, 2), dtype=np.float64))
            descs.append(None)
            continue
        pts = np.array([k.pt for k in kps], dtype=np.float64)
        # Camera -> ENU forward projection (exact inverse of Rust `warp_frame_nearest_nadir`):
        #   e0 = ((u - cx) / fx) * alt,   n0 = -((v - cy) / fy) * alt
        #   de =  e0 * cos(yaw) + n0 * sin(yaw)
        #   dn = -e0 * sin(yaw) + n0 * cos(yaw)
        rad = math.radians(yaw_deg[i])
        cyaw, syaw = math.cos(rad), math.sin(rad)
        e0 = ((pts[:, 0] - cx) / fx) * alt[i]
        n0 = -((pts[:, 1] - cy) / fy) * alt[i]
        ew = e_gps[i] + e0 * cyaw + n0 * syaw
        nw = n_gps[i] - e0 * syaw + n0 * cyaw
        kps_world.append(np.column_stack([ew, nw]))
        descs.append(des)

    # Candidate overlap pairs (top-12 overlapping neighbors per frame, both along & cross-track).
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
        for ov, j in nbrs[:12]:
            cand_edges.append((i, j))

    # Match with Lowe ratio + exact world-coordinate displacement RANSAC.
    bf = cv2.BFMatcher(cv2.NORM_L2)
    good_edges = []
    for (i, j) in cand_edges:
        di, dj = descs[i], descs[j]
        if di is None or dj is None or len(di) < 10 or len(dj) < 10:
            continue
        knn = bf.knnMatch(di, dj, k=2)
        deltas = []
        for pair in knn:
            if len(pair) < 2:
                continue
            m, nn = pair
            if m.distance < 0.72 * nn.distance:
                pi = kps_world[i][m.queryIdx]
                pj = kps_world[j][m.trainIdx]
                # Moving frame j by (pi - pj) aligns pj onto pi!
                de = float(pi[0] - pj[0])
                dn = float(pi[1] - pj[1])
                if math.hypot(de, dn) <= max_shift_m:
                    deltas.append((de, dn))
        if len(deltas) < min_inliers:
            continue
        d_arr = np.array(deltas, dtype=np.float64)
        # Fast exact 2D translation consensus (evaluate every candidate vector as model).
        best_inliers = None
        best_cnt = 0
        for k in range(len(d_arr)):
            dist = np.hypot(d_arr[:, 0] - d_arr[k, 0], d_arr[:, 1] - d_arr[k, 1])
            mask = dist <= inlier_thresh_m
            cnt = int(mask.sum())
            if cnt > best_cnt:
                best_cnt = cnt
                best_inliers = mask
        if best_cnt < min_inliers or best_inliers is None:
            continue
        in_pts = d_arr[best_inliers]
        med_de, med_dn = float(np.median(in_pts[:, 0])), float(np.median(in_pts[:, 1]))
        good_edges.append((i, j, med_de, med_dn, best_cnt))

    def solve_lsqr(edge_list):
        m = n + len(edge_list)
        A = lil_matrix((m, n), dtype=np.float64)
        bx = np.zeros(m, dtype=np.float64)
        by = np.zeros(m, dtype=np.float64)
        for i in range(n):
            A[i, i] = w_gps
        for k, (i, j, de_c, dn_c, nin) in enumerate(edge_list):
            w = math.sqrt(float(nin))
            ri = n + k
            A[ri, j] = w
            A[ri, i] = -w
            bx[ri] = w * de_c
            by[ri] = w * dn_c
        A_csr = A.tocsr()
        return lsqr(A_csr, bx)[0], lsqr(A_csr, by)[0]

    # Two-pass IRLS: drop loop-closing outlier edges (> 0.35 m residual).
    se, sn = solve_lsqr(good_edges)
    inliers = [
        e for e in good_edges
        if math.hypot((se[e[1]] - se[e[0]]) - e[2], (sn[e[1]] - sn[e[0]]) - e[3]) <= 0.35
    ]
    se, sn = solve_lsqr(inliers)

    res_before = np.array([math.hypot(e[2], e[3]) for e in inliers]) if inliers else np.array([0.0])
    res_after = np.array([
        math.hypot((se[e[1]] - se[e[0]]) - e[2], (sn[e[1]] - sn[e[0]]) - e[3])
        for e in inliers
    ]) if inliers else np.array([0.0])
    corr = np.hypot(se, sn)

    fieldnames = list(rows[0].keys())
    with open(out_csv, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fieldnames)
        w.writeheader()
        for i, r in enumerate(rows):
            lon_new, lat_new = tf_inv.transform(e_gps[i] + se[i], n_gps[i] + sn[i])
            r2 = dict(r)
            r2["GPSLongitude"] = f"{lon_new:.9f}"
            r2["GPSLatitude"] = f"{lat_new:.9f}"
            w.writerow(r2)

    return {
        "frames": n,
        "candidate_edges": len(cand_edges),
        "sift_edges": len(good_edges),
        "inlier_edges": len(inliers),
        "connected_frames": len({x for e in inliers for x in (e[0], e[1])}),
        "correction_median_m": round(float(np.median(corr)), 3),
        "correction_p90_m": round(float(np.percentile(corr, 90)), 3),
        "correction_max_m": round(float(corr.max()), 3),
        "pairwise_residual_before_median_m": round(float(np.median(res_before)), 3),
        "pairwise_residual_after_median_m": round(float(np.median(res_after)), 3),
        "pairwise_residual_after_p90_m": round(float(np.percentile(res_after, 90)), 3),
        "elapsed_s": round(time.time() - t0, 2),
    }


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--metadata-csv", required=True)
    p.add_argument("--cache-dir", required=True)
    p.add_argument("--out-csv", required=True)
    args = p.parse_args()
    stats = align_with_sift(Path(args.metadata_csv), Path(args.cache_dir), Path(args.out_csv))
    print(json.dumps(stats, indent=2))
