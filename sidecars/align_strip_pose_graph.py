"""Phase 3 Tie-Point & Sparse Pose-Graph Aligner for HelioMap v17.3.

Uses raw calibrated Float32 temperatures (immune to per-frame p2-p98 contrast
shifts from hot HVAC units), exact nadir projection matching Rust,
`cv2.matchTemplate(TM_CCOEFF_NORMED)` within a bounded GPS-prior search window,
and two-pass robust IRLS sparse least squares (`scipy.sparse.linalg.lsqr`).

Only reads Float32 frames to solve frame poses; never alters source temperatures.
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


def solve_pose_graph(
    metadata_csv: Path,
    cache_dir: Path,
    out_csv: Path,
    epsg: int = 32610,
    gsd: float = 0.12,
    max_search_m: float = 3.0,
    min_overlap: float = 0.25,
    min_ncc: float = 0.45,
    w_gps: float = 0.20,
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
        footprints.append((e - be, nr - bn, e + be, nr + bn, be, bn))

    # Candidate overlap edges (both along-track and cross-track, top-12 per frame).
    cand_edges = []
    for i in range(n):
        ei0, ni0, ei1, ni1, _, _ = footprints[i]
        ai = (ei1 - ei0) * (ni1 - ni0)
        nbrs = []
        for j in range(i + 1, n):
            ej0, nj0, ej1, nj1, _, _ = footprints[j]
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
            cand_edges.append((i, j, ov))

    # Pre-warp raw Float32 frames into north-up local grids centered on GPS pose.
    proxies = []
    for i, r in enumerate(rows):
        stem = Path(r["FileName"]).stem
        raw = np.fromfile(cache_dir / f"{stem}_f32.raw", dtype=np.float32).reshape((fh, fw))
        # Soft clamp extreme outliers (hot vents) only for alignment correlation stability
        raw_c = np.clip(raw, -5.0, 55.0).astype(np.float32)

        _, _, _, _, be, bn = footprints[i]
        gw = int(math.ceil(2.0 * be / gsd))
        gh = int(math.ceil(2.0 * bn / gsd))
        rad = math.radians(yaw_deg[i])
        cyaw, syaw = math.cos(rad), math.sin(rad)
        s_fx = (gsd / alt[i]) * fx
        s_fy = (gsd / alt[i]) * fy
        a00, a01 = cyaw * s_fx, syaw * s_fx
        a10, a11 = -syaw * s_fy, cyaw * s_fy
        tx = cx - a00 * (gw * 0.5) - a01 * (gh * 0.5)
        ty = cy - a10 * (gw * 0.5) - a11 * (gh * 0.5)
        M = np.array([[a00, a01, tx], [a10, a11, ty]], dtype=np.float32)
        warped = cv2.warpAffine(raw_c, M, (gw, gh), flags=cv2.INTER_LINEAR, borderValue=0.0)
        mask = cv2.warpAffine(
            np.ones((fh, fw), dtype=np.uint8), M, (gw, gh), flags=cv2.INTER_NEAREST, borderValue=0
        )
        proxies.append((warped, mask, be, bn))

    # Match every overlapping pair using exact overlap crop (no clipping of valid edge pairs).
    # Use ORB/AKAZE? On repeating thermal solar rows, direct bounded masked NCC on the FULL
    # overlap region avoids periodic mismatches AND never skips boundary-adjacent pairs.
    search_px = int(math.ceil(max_search_m / gsd))
    good_edges = []
    # Precompute coarse step (2 px) + fine step (1 px) shift search using integral/direct masked correlation
    def best_overlap_shift(i, j):
        wi, mi, bei, bni = proxies[i]
        wj, mj, bej, bnj = proxies[j]
        oe0 = max(e_gps[i] - bei, e_gps[j] - bej)
        oe1 = min(e_gps[i] + bei, e_gps[j] + bej)
        on0 = max(n_gps[i] - bni, n_gps[j] - bnj)
        on1 = min(n_gps[i] + bni, n_gps[j] + bnj)
        cw = int((oe1 - oe0) / gsd)
        ch = int((on1 - on0) / gsd)
        if cw < 32 or ch < 32:
            return None
        def crop(arr, ec, nc, be, bn):
            x0 = max(0, int(round((oe0 - (ec - be)) / gsd)))
            y0 = max(0, int(round(((nc + bn) - on1) / gsd)))
            return arr[y0 : y0 + ch, x0 : x0 + cw]
        ai = crop(wi, e_gps[i], n_gps[i], bei, bni)
        bi = crop(mi, e_gps[i], n_gps[i], bei, bni)
        aj = crop(wj, e_gps[j], n_gps[j], bej, bnj)
        bj = crop(mj, e_gps[j], n_gps[j], bej, bnj)
        if ai.shape != (ch, cw) or aj.shape != (ch, cw):
            return None
        # Compute masked zero-mean NCC for a pixel shift (dx, dy) of j onto i
        def eval_ncc(dx, dy):
            ix0, ix1 = max(0, dx), min(cw, cw + dx)
            iy0, iy1 = max(0, dy), min(ch, ch + dy)
            jx0, jx1 = max(0, -dx), min(cw, cw - dx)
            jy0, jy1 = max(0, -dy), min(ch, ch - dy)
            if ix1 - ix0 < 20 or iy1 - iy0 < 20:
                return -1.0
            m = (bi[iy0:iy1, ix0:ix1] > 0) & (bj[jy0:jy1, jx0:jx1] > 0)
            cnt = int(m.sum())
            if cnt < 600:
                return -1.0
            va = ai[iy0:iy1, ix0:ix1][m]
            vb = aj[jy0:jy1, jx0:jx1][m]
            va = va - va.mean()
            vb = vb - vb.mean()
            den = float(np.sqrt(np.dot(va, va) * np.dot(vb, vb)))
            if den < 1e-4:
                return -1.0
            return float(np.dot(va, vb) / den)

        # Coarse 3-px grid search over +/- max_search_m
        best = (-1.0, 0, 0)
        for dy in range(-search_px, search_px + 1, 3):
            for dx in range(-search_px, search_px + 1, 3):
                sc = eval_ncc(dx, dy)
                if sc > best[0]:
                    best = (sc, dx, dy)
        if best[0] < min_ncc - 0.12:
            return None
        # Fine 1-px search around coarse peak
        b_sc, b_dx, b_dy = best
        for dy in range(b_dy - 3, b_dy + 4):
            for dx in range(b_dx - 3, b_dx + 4):
                if abs(dx) > search_px or abs(dy) > search_px:
                    continue
                sc = eval_ncc(dx, dy)
                if sc > b_sc:
                    b_sc, b_dx, b_dy = sc, dx, dy
        if b_sc < min_ncc or abs(b_dx) >= search_px or abs(b_dy) >= search_px:
            return None
        # Shifting j by (+dx, +dy) aligns onto i => pose_j correction is (+dx*gsd, -dy*gsd)
        return (b_dx * gsd, -b_dy * gsd, b_sc)

    for (i, j, _ov) in cand_edges:
        r = best_overlap_shift(i, j)
        if r is not None:
            good_edges.append((i, j, r[0], r[1], r[2]))

    def run_lsqr(edge_list):
        m = n + len(edge_list)
        A = lil_matrix((m, n), dtype=np.float64)
        bx = np.zeros(m, dtype=np.float64)
        by = np.zeros(m, dtype=np.float64)
        for i in range(n):
            A[i, i] = w_gps
        for k, (i, j, de_c, dn_c, ncc) in enumerate(edge_list):
            w = 1.0 + 4.0 * max(0.0, ncc - min_ncc) / max(1.0 - min_ncc, 1e-3)
            ri = n + k
            A[ri, j] = w
            A[ri, i] = -w
            bx[ri] = w * de_c
            by[ri] = w * dn_c
        A_csr = A.tocsr()
        return lsqr(A_csr, bx)[0], lsqr(A_csr, by)[0]

    # Two-pass IRLS: reject edges inconsistent with global pose graph (> 0.35 m)
    se, sn = run_lsqr(good_edges)
    inliers = [
        e for e in good_edges
        if math.hypot((se[e[1]] - se[e[0]]) - e[2], (sn[e[1]] - sn[e[0]]) - e[3]) <= 0.35
    ]
    se, sn = run_lsqr(inliers)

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
        "ncc_edges": len(good_edges),
        "inlier_edges": len(inliers),
        "connected_frames": len({x for e in inliers for x in (e[0], e[1])}),
        "correction_median_m": round(float(np.median(corr)), 3),
        "correction_p90_m": round(float(np.percentile(corr, 90)), 3),
        "correction_max_m": round(float(corr.max()), 3),
        "residual_before_median_m": round(float(np.median(res_before)), 3),
        "residual_after_median_m": round(float(np.median(res_after)), 3),
        "residual_after_p90_m": round(float(np.percentile(res_after, 90)), 3),
        "elapsed_s": round(time.time() - t0, 2),
    }


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--metadata-csv", required=True)
    p.add_argument("--cache-dir", required=True)
    p.add_argument("--out-csv", required=True)
    args = p.parse_args()
    stats = solve_pose_graph(Path(args.metadata_csv), Path(args.cache_dir), Path(args.out_csv))
    print(json.dumps(stats, indent=2))
