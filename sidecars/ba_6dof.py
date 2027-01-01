"""Internal sparse per-frame 6-DOF Bundle Adjustment over GPS/IMU priors & surface heights.

Honest scope:
- Optimizes all 6 degrees of freedom per frame: `(e, n, z, yaw, pitch, roll)` using
  sparse `scipy.optimize.least_squares` with robust `soft_l1` loss, GPS/altitude/gimbal
  priors, and sequential flight-strip smoothness constraints.
- Uses the exact same camera-to-ENU rotation convention as `heliomap_pipeline.build_r_c2w`
  and `crates/ortho-core/src/raycast.rs`:
      R_c2w = Rz(yaw) @ diag(1, -1, -1) @ Ry(roll) @ Rx(pitch + 90 deg)
- This is GPS/gimbal-regularized 6-DOF pose BA over tie points and a terrain/surface model.
  For completely uninitialized imagery without GPS/IMU priors, use `--geometry-backend colmap`
  via `sidecars/sfm_backend.py`.
"""

from __future__ import annotations

import math
from typing import Optional


def project_ray_enu_scalar(
    e: float,
    n: float,
    z_cam: float,
    yaw_rad: float,
    pitch_deg: float,
    roll_deg: float,
    rx: float,
    ry: float,
    z_ground: float = 0.0,
) -> tuple[float, float]:
    """Pure-Python exact scalar reference for camera ray -> ENU ground intersection."""
    dp = math.radians(pitch_deg + 90.0)
    dr = math.radians(roll_deg)
    cp, sp = math.cos(dp), math.sin(dp)
    cr, sr = math.cos(dr), math.sin(dr)
    x1 = rx
    y1 = ry * cp - sp
    z1 = ry * sp + cp
    x2 = x1 * cr + z1 * sr
    y2 = y1
    z2 = -x1 * sr + z1 * cr
    e2, n2, u2 = x2, -y2, -z2
    cy, sy = math.cos(yaw_rad), math.sin(yaw_rad)
    de = cy * e2 + sy * n2
    dn = -sy * e2 + cy * n2
    denom = u2 if u2 < -1e-4 else -1e-4
    t = (z_ground - z_cam) / denom
    return e + de * t, n + dn * t


def _project_6dof_np(params, idx, pts, z_ground=None):
    import numpy as np

    base = 6 * idx
    dp = params[base + 4] + (math.pi * 0.5)
    dr = params[base + 5]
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
    yw = params[base + 3]
    cy, sy = np.cos(yw), np.sin(yw)
    de = cy * e2 + sy * n2
    dn = -sy * e2 + cy * n2
    zg = 0.0 if z_ground is None else z_ground
    t = (zg - params[base + 2]) / np.minimum(u2, -1e-4)
    return params[base] + de * t, params[base + 1] + dn * t


def solve_6dof_bundle_adjustment(
    le,
    ln,
    alt,
    yaw_deg,
    pitch_deg,
    roll_deg,
    tie_i,
    tie_j,
    tie_pi,
    tie_pj,
    near_turn,
    is_turnaround,
    deg,
    z_ground=None,
    init_centers=None,
    init_yaws_deg=None,
    init_pitch_deg=None,
    init_roll_deg=None,
    max_nfev: int = 25,
    prune_outliers: bool = True,
    max_position_adjustment_m: float | None = None,
    max_yaw_adjustment_deg: float | None = None,
) -> dict:
    """Solve sparse per-frame 6-DOF BA `(e, n, z, yaw, pitch, roll)` with robust soft-L1 loss."""
    import numpy as np
    from scipy.optimize import least_squares
    from scipy.sparse import lil_matrix

    n = len(le)
    n_params = 6 * n
    yaw_rad = np.radians(np.asarray(yaw_deg, dtype=np.float64))
    pitch_rad = np.radians(np.asarray(pitch_deg, dtype=np.float64))
    roll_rad = np.radians(np.asarray(roll_deg, dtype=np.float64))
    le = np.asarray(le, dtype=np.float64)
    ln = np.asarray(ln, dtype=np.float64)
    alt = np.asarray(alt, dtype=np.float64)

    x0 = np.empty(n_params, dtype=np.float64)
    x0[0::6] = init_centers[:, 0] if init_centers is not None else le
    x0[1::6] = init_centers[:, 1] if init_centers is not None else ln
    x0[2::6] = init_centers[:, 2] if init_centers is not None else alt
    x0[3::6] = np.radians(init_yaws_deg) if init_yaws_deg is not None else yaw_rad
    x0[4::6] = np.radians(init_pitch_deg) if init_pitch_deg is not None else pitch_rad
    x0[5::6] = np.radians(init_roll_deg) if init_roll_deg is not None else roll_rad

    # Tighter anchors on turnaround/low-degree edge frames prevent periodic-row drift
    edge_frame = np.asarray(near_turn, dtype=bool) | (np.asarray(deg) <= 3)
    w_xy = np.where(edge_frame, 1.20, 0.65)
    w_z = np.where(edge_frame, 2.8, 1.4)
    w_yaw = np.where(edge_frame, 4.0, 2.5)
    w_att = np.where(edge_frame, 24.0, 14.0)

    seq_prev = np.array(
        [i - 1 for i in range(1, n) if not near_turn[i] and not near_turn[i - 1]],
        dtype=np.int32,
    )
    seq_curr = seq_prev + 1
    seq_triplets = np.asarray(
        [(i - 1, i, i + 1) for i in range(1, n - 1)
         if not (near_turn[i - 1] or near_turn[i] or near_turn[i + 1])],
        dtype=np.int32,
    ).reshape(-1, 3)
    d_gps_yaw = np.arctan2(
        np.sin(yaw_rad[seq_curr] - yaw_rad[seq_prev]),
        np.cos(yaw_rad[seq_curr] - yaw_rad[seq_prev]),
    ) if len(seq_prev) else np.zeros(0, dtype=np.float64)
    d_gps_pitch = (pitch_rad[seq_curr] - pitch_rad[seq_prev]) if len(seq_prev) else np.zeros(0, dtype=np.float64)
    d_gps_roll = (roll_rad[seq_curr] - roll_rad[seq_prev]) if len(seq_prev) else np.zeros(0, dtype=np.float64)
    d_gps_z = (alt[seq_curr] - alt[seq_prev]) if len(seq_prev) else np.zeros(0, dtype=np.float64)

    w_sm_z = 3.0
    w_sm_yaw = 4.0
    w_sm_att = 18.0
    w_sm_xy_rate = 0.45
    w_sm_xy_curve = 10.0

    def _robust_sigma(values) -> float:
        values = np.asarray(values, dtype=np.float64)
        if values.size == 0:
            return float("nan")
        med = float(np.median(values))
        return float(1.4826 * np.median(np.abs(values - med)))

    if len(seq_triplets) >= 20:
        tri_a, tri_b, tri_c = seq_triplets.T
        d2_e = le[tri_a] - 2.0 * le[tri_b] + le[tri_c]
        d2_n = ln[tri_a] - 2.0 * ln[tri_b] + ln[tri_c]
        gps_sigma_xy = float(math.hypot(
            _robust_sigma(d2_e) / math.sqrt(6.0),
            _robust_sigma(d2_n) / math.sqrt(6.0),
        ))
        d2_yaw = np.arctan2(
            np.sin(yaw_rad[tri_a] - 2.0 * yaw_rad[tri_b] + yaw_rad[tri_c]),
            np.cos(yaw_rad[tri_a] - 2.0 * yaw_rad[tri_b] + yaw_rad[tri_c]),
        )
        heading_sigma_deg = math.degrees(_robust_sigma(d2_yaw) / math.sqrt(6.0))
    else:
        gps_sigma_xy, heading_sigma_deg = 0.75, 0.5
    median_agl_m = max(1.0, float(np.median(np.abs(alt))))
    if max_position_adjustment_m is None:
        # Backward-compatible fallback when called without camera intrinsics.
        footprint_proxy_m = 0.60 * median_agl_m
        max_position_adjustment_m = float(np.clip(
            max(0.03 * footprint_proxy_m, 0.35 + 3.0 * gps_sigma_xy),
            0.75, max(1.5, min(8.0, 0.12 * median_agl_m)),
        ))
    if max_yaw_adjustment_deg is None:
        max_yaw_adjustment_deg = float(np.clip(0.50 + 3.0 * heading_sigma_deg, 2.0, 5.0))

    # Safe physical bounds around telemetry priors (prevents gimbal flip / underground cameras)
    lb = np.full(n_params, -np.inf, dtype=np.float64)
    ub = np.full(n_params, np.inf, dtype=np.float64)
    alt_margin = np.maximum(1.5, 0.15 * np.abs(alt))
    lb[0::6] = le - max_position_adjustment_m
    ub[0::6] = le + max_position_adjustment_m
    lb[1::6] = ln - max_position_adjustment_m
    ub[1::6] = ln + max_position_adjustment_m
    yaw_margin = math.radians(max_yaw_adjustment_deg)
    lb[3::6] = yaw_rad - yaw_margin
    ub[3::6] = yaw_rad + yaw_margin
    lb[2::6] = np.maximum(1.5, alt - alt_margin)
    ub[2::6] = np.maximum(lb[2::6] + 1.0, alt + alt_margin)
    att_tol = math.radians(6.0)
    lb[4::6] = pitch_rad - att_tol
    ub[4::6] = pitch_rad + att_tol
    lb[5::6] = roll_rad - att_tol
    ub[5::6] = roll_rad + att_tol
    x0 = np.clip(x0, lb + 1e-9, ub - 1e-9)

    def _run_stage(ti, tj, tpi, tpj, init_vec, zg, nfev):
        m_tie = 2 * len(ti)
        m_seq = len(seq_prev)
        m_trip = len(seq_triplets)
        m_total = m_tie + 6 * n + 6 * m_seq + 2 * m_trip

        def residuals(params):
            e1, n1 = _project_6dof_np(params, ti, tpi, z_ground=zg)
            e2, n2 = _project_6dof_np(params, tj, tpj, z_ground=zg)
            r_tie = np.empty(m_tie, dtype=np.float64)
            r_tie[0::2] = e1 - e2
            r_tie[1::2] = n1 - n2

            r_e = w_xy * (params[0::6] - le)
            r_n = w_xy * (params[1::6] - ln)
            r_z = w_z * (params[2::6] - alt)
            dy = params[3::6] - yaw_rad
            r_y = w_yaw * np.arctan2(np.sin(dy), np.cos(dy))
            r_p = w_att * (params[4::6] - pitch_rad)
            r_r = w_att * (params[5::6] - roll_rad)

            if m_seq > 0:
                dy_s = params[6 * seq_curr + 3] - params[6 * seq_prev + 3]
                d_opt_y = np.arctan2(np.sin(dy_s), np.cos(dy_s))
                r_sy = w_sm_yaw * np.arctan2(np.sin(d_opt_y - d_gps_yaw), np.cos(d_opt_y - d_gps_yaw))
                r_sz = w_sm_z * ((params[6 * seq_curr + 2] - params[6 * seq_prev + 2]) - d_gps_z)
                r_sp = w_sm_att * ((params[6 * seq_curr + 4] - params[6 * seq_prev + 4]) - d_gps_pitch)
                r_sr = w_sm_att * ((params[6 * seq_curr + 5] - params[6 * seq_prev + 5]) - d_gps_roll)
            else:
                r_sz = r_sy = r_sp = r_sr = np.zeros(0, dtype=np.float64)

            corr_e = params[0::6] - le
            corr_n = params[1::6] - ln
            r_erate = w_sm_xy_rate * (corr_e[seq_curr] - corr_e[seq_prev])
            r_nrate = w_sm_xy_rate * (corr_n[seq_curr] - corr_n[seq_prev])
            tri_a, tri_b, tri_c = seq_triplets.T if m_trip else (np.zeros(0, dtype=np.int32),) * 3
            r_ecurve = w_sm_xy_curve * (corr_e[tri_a] - 2.0 * corr_e[tri_b] + corr_e[tri_c])
            r_ncurve = w_sm_xy_curve * (corr_n[tri_a] - 2.0 * corr_n[tri_b] + corr_n[tri_c])
            return np.concatenate([
                r_tie, r_e, r_n, r_z, r_y, r_p, r_r,
                r_sz, r_sy, r_sp, r_sr, r_erate, r_nrate, r_ecurve, r_ncurve,
            ])

        # Pure sparse graph-colored Jacobian (no dense global columns!)
        sp = lil_matrix((m_total, n_params), dtype=np.int8)
        rows_idx = np.arange(len(ti))
        for k in range(6):
            sp[2 * rows_idx, 6 * ti + k] = 1
            sp[2 * rows_idx + 1, 6 * ti + k] = 1
            sp[2 * rows_idx, 6 * tj + k] = 1
            sp[2 * rows_idx + 1, 6 * tj + k] = 1
        frame_idx = np.arange(n)
        for k in range(6):
            sp[m_tie + k * n + frame_idx, 6 * frame_idx + k] = 1
        base_s = m_tie + 6 * n
        if m_seq > 0:
            s_rows = np.arange(m_seq)
            for slot, dof in enumerate((2, 3, 4, 5)):
                sp[base_s + slot * m_seq + s_rows, 6 * seq_prev + dof] = 1
                sp[base_s + slot * m_seq + s_rows, 6 * seq_curr + dof] = 1
        base_xy_rate = base_s + 4 * m_seq
        if m_seq > 0:
            s_rows = np.arange(m_seq)
            sp[base_xy_rate + s_rows, 6 * seq_prev] = 1
            sp[base_xy_rate + s_rows, 6 * seq_curr] = 1
            sp[base_xy_rate + m_seq + s_rows, 6 * seq_prev + 1] = 1
            sp[base_xy_rate + m_seq + s_rows, 6 * seq_curr + 1] = 1
        base_xy_curve = base_xy_rate + 2 * m_seq
        if m_trip > 0:
            s_rows = np.arange(m_trip)
            tri_a, tri_b, tri_c = seq_triplets.T
            for row_offset, dof in ((0, 0), (m_trip, 1)):
                sp[base_xy_curve + row_offset + s_rows, 6 * tri_a + dof] = 1
                sp[base_xy_curve + row_offset + s_rows, 6 * tri_b + dof] = 1
                sp[base_xy_curve + row_offset + s_rows, 6 * tri_c + dof] = 1

        res = least_squares(
            residuals,
            init_vec,
            bounds=(lb, ub),
            jac_sparsity=sp,
            loss="soft_l1",
            f_scale=0.12,
            ftol=1e-4,
            xtol=1e-4,
            max_nfev=nfev,
        )
        rf = residuals(res.x)[:m_tie]
        return res.x, np.hypot(rf[0::2], rf[1::2]), int(res.nfev)

    e0_i, n0_i = _project_6dof_np(x0, tie_i, tie_pi, z_ground=z_ground)
    e0_j, n0_j = _project_6dof_np(x0, tie_j, tie_pj, z_ground=z_ground)
    err0 = np.hypot(e0_i - e0_j, n0_i - n0_j)

    sol1, err1, nfev1 = _run_stage(tie_i, tie_j, tie_pi, tie_pj, x0, z_ground, max_nfev)
    pruned = 0
    keep = np.ones(len(tie_i), dtype=bool)
    sol_final, err_final, nfev_total = sol1, err1, nfev1
    if prune_outliers and len(err1) >= 20:
        keep = err1 <= max(0.35, 3.5 * float(np.median(err1)))
        pruned = int((~keep).sum())
        if int(keep.sum()) >= 10 and pruned > 0:
            zg_k = z_ground[keep] if (z_ground is not None and hasattr(z_ground, "__len__")) else z_ground
            sol_final, err_final, nfev2 = _run_stage(
                tie_i[keep], tie_j[keep], tie_pi[keep], tie_pj[keep], sol1, zg_k, max(12, max_nfev - 5),
            )
            nfev_total += nfev2

    centers = np.column_stack([sol_final[0::6], sol_final[1::6], sol_final[2::6]])
    return {
        "centers": centers,
        "yaws_deg": np.degrees(sol_final[3::6]),
        "pitch_deg": np.degrees(sol_final[4::6]),
        "roll_deg": np.degrees(sol_final[5::6]),
        "err0": err0,
        "err1": err_final,
        "keep_mask": keep,
        "pruned_ties": pruned,
        "nfev": nfev_total,
    }
