"""Confidence-gated, shared-camera self-calibration from an image tie network.

The routine estimates a shared focal-scale correction from a nadir/weakly convergent
network. Radial k1 is released only when attitude diversity and sensor-radius
coverage make it observable. Every proposal is checked on held-out image pairs.
"""
from __future__ import annotations

import math
import numpy as np
from scipy.optimize import least_squares

try:
    from .camera_distortion import BrownConradyCoeffs, distort_norm_np, undistort_norm_np
    from .ba_6dof import _project_6dof_np
except ImportError:  # direct script execution on Windows
    from camera_distortion import BrownConradyCoeffs, distort_norm_np, undistort_norm_np
    from ba_6dof import _project_6dof_np


def _pixels_from_rays(rays, fx, fy, cx, cy, coeffs):
    xd, yd, valid = distort_norm_np(rays[:, 0], rays[:, 1], coeffs)
    pixels = np.column_stack((cx + xd * fx, cy + yd * fy))
    return pixels, valid & np.isfinite(pixels).all(axis=1)


def _make_poses(centers, yaws_deg, pitch_deg, roll_deg):
    n = len(centers)
    params = np.empty(6 * n, dtype=np.float64)
    params[0::6] = centers[:, 0]
    params[1::6] = centers[:, 1]
    params[2::6] = centers[:, 2]
    params[3::6] = np.radians(yaws_deg)
    params[4::6] = np.radians(pitch_deg)
    params[5::6] = np.radians(roll_deg)
    return params


def _tie_residuals(poses, tie_i, tie_j, rays_i, rays_j):
    ei, ni = _project_6dof_np(poses, tie_i, rays_i)
    ej, nj = _project_6dof_np(poses, tie_j, rays_j)
    return np.column_stack((ei - ej, ni - nj))


def _summary(residuals):
    e = np.linalg.norm(np.asarray(residuals, dtype=np.float64), axis=1)
    return {"median_m": float(np.median(e)) if len(e) else float("inf"),
            "p90_m": float(np.percentile(e, 90)) if len(e) else float("inf")}


def estimate_shared_camera_calibration(
    tie_i, tie_j, tie_pi, tie_pj, *,
    fx: float, fy: float, cx: float, cy: float,
    coeffs: BrownConradyCoeffs, centers, yaws_deg, pitch_deg, roll_deg,
    image_width: int, image_height: int,
    observability_pitch_deg=None, observability_roll_deg=None,
) -> dict:
    """Estimate shared focal scale and, only if observable, radial k1.

    Tie observations are mapped back to raw pixels before testing candidate
    intrinsics. The deterministic validation split is by image pair, preventing
    matches from the same pair appearing in both fit and holdout sets.
    """
    ti = np.asarray(tie_i, dtype=np.int32).reshape(-1)
    tj = np.asarray(tie_j, dtype=np.int32).reshape(-1)
    pi = np.asarray(tie_pi, dtype=np.float64).reshape(-1, 2)
    pj = np.asarray(tie_pj, dtype=np.float64).reshape(-1, 2)
    n = len(ti)
    base = {"attempted": True, "accepted": False,
            "method": "shared_focal_scale_plus_observable_radial_k1"}
    if n < 500 or len(tj) != n or len(pi) != n or len(pj) != n:
        return {**base, "status": "insufficient_ties", "tie_observations": n}
    if not np.isfinite(pi).all() or not np.isfinite(pj).all():
        return {**base, "status": "nonfinite_tie_observations", "tie_observations": n}

    raw_i, ok_i = _pixels_from_rays(pi, fx, fy, cx, cy, coeffs)
    raw_j, ok_j = _pixels_from_rays(pj, fx, fy, cx, cy, coeffs)
    valid = ok_i & ok_j
    if not bool(valid.all()):
        return {**base, "status": "invalid_raw_observations", "tie_observations": n,
                "invalid_observations": int((~valid).sum())}

    xy = np.vstack((raw_i, raw_j))
    xd = (xy[:, 0] - cx) / max(float(fx), 1.0)
    yd = (xy[:, 1] - cy) / max(float(fy), 1.0)
    radius = np.hypot(xd, yd)
    radius_p95 = float(np.percentile(radius, 95))
    radial_coverage = float(np.percentile(radius, 90) - np.percentile(radius, 10))
    if radius_p95 < 0.40 or radial_coverage < 0.18:
        return {**base, "status": "insufficient_sensor_radius_coverage",
                "tie_observations": n, "sensor_radius_p95": radius_p95,
                "sensor_radius_spread_p10_p90": radial_coverage}

    # Use acquisition telemetry/known view angles, not BA-adjusted poses:
    # bundle adjustment can invent tilt to absorb radial distortion on nadir flights.
    obs_pitch = pitch_deg if observability_pitch_deg is None else observability_pitch_deg
    obs_roll = roll_deg if observability_roll_deg is None else observability_roll_deg
    pitch_span = float(np.ptp(np.asarray(obs_pitch, dtype=np.float64)))
    roll_span = float(np.ptp(np.asarray(obs_roll, dtype=np.float64)))
    k1_observable = max(pitch_span, roll_span) >= 8.0

    pair_code = (ti.astype(np.int64) * 73856093) ^ (tj.astype(np.int64) * 19349663)
    validation = (pair_code % 5) == 0
    if int(validation.sum()) < 50 or int((~validation).sum()) < 200:
        return {**base, "status": "insufficient_pair_holdout", "tie_observations": n}

    poses = _make_poses(np.asarray(centers), yaws_deg, pitch_deg, roll_deg)
    base_rays_i = undistort_norm_np(raw_i, cx, cy, fx, fy, coeffs)
    base_rays_j = undistort_norm_np(raw_j, cx, cy, fx, fy, coeffs)
    base_val = _summary(_tie_residuals(
        poses, ti[validation], tj[validation],
        base_rays_i[validation], base_rays_j[validation]))
    base_train = _summary(_tie_residuals(
        poses, ti[~validation], tj[~validation],
        base_rays_i[~validation], base_rays_j[~validation]))

    if k1_observable:
        x0 = np.array([0.0, float(coeffs.k1)], dtype=np.float64)
        lower = np.array([math.log(0.92), max(-0.25, coeffs.k1 - 0.12)])
        upper = np.array([math.log(1.08), min(0.25, coeffs.k1 + 0.12)])
    else:
        x0 = np.array([0.0], dtype=np.float64)
        lower = np.array([math.log(0.92)])
        upper = np.array([math.log(1.08)])

    def candidate_rays(x, pixels):
        scale = math.exp(float(x[0]))
        k1 = float(x[1]) if k1_observable else float(coeffs.k1)
        candidate_coeffs = BrownConradyCoeffs(
            k1=k1, k2=coeffs.k2, p1=coeffs.p1, p2=coeffs.p2, k3=coeffs.k3)
        return undistort_norm_np(pixels, cx, cy, fx * scale, fy * scale,
                                 candidate_coeffs)

    def objective(x):
        ri = candidate_rays(x, raw_i[~validation])
        rj = candidate_rays(x, raw_j[~validation])
        residual = _tie_residuals(poses, ti[~validation], tj[~validation], ri, rj)
        priors = [float(x[0]) / 0.04]
        if k1_observable:
            priors.append((float(x[1]) - float(coeffs.k1)) / 0.06)
        return np.concatenate((residual.reshape(-1), np.asarray(priors)))

    try:
        fit = least_squares(objective, x0, bounds=(lower, upper), loss="soft_l1",
                            f_scale=0.12, max_nfev=28, ftol=1e-5, xtol=1e-5)
    except Exception as exc:
        return {**base, "status": "optimizer_error",
                "error": f"{type(exc).__name__}: {exc}",
                "baseline_validation": base_val}

    candidate_scale = math.exp(float(fit.x[0]))
    candidate_k1 = float(fit.x[1]) if k1_observable else float(coeffs.k1)
    near_bound = bool(np.any((fit.x - lower) < 0.005) or
                      np.any((upper - fit.x) < 0.005))
    cand_ri = candidate_rays(fit.x, raw_i)
    cand_rj = candidate_rays(fit.x, raw_j)
    cand_train = _summary(_tie_residuals(
        poses, ti[~validation], tj[~validation],
        cand_ri[~validation], cand_rj[~validation]))
    cand_val = _summary(_tie_residuals(
        poses, ti[validation], tj[validation],
        cand_ri[validation], cand_rj[validation]))

    median_gain = ((base_val["median_m"] - cand_val["median_m"]) /
                   max(base_val["median_m"], 1e-9))
    p90_gain = ((base_val["p90_m"] - cand_val["p90_m"]) /
                max(base_val["p90_m"], 1e-9))
    accepted = (not near_bound and (median_gain >= 0.01 or p90_gain >= 0.015)
                and cand_val["median_m"] <= base_val["median_m"] * 1.01
                and cand_val["p90_m"] <= base_val["p90_m"] * 1.01)
    common = {
        "tie_observations": n, "sensor_radius_p95": radius_p95,
        "sensor_radius_spread_p10_p90": radial_coverage,
        "pitch_span_deg": pitch_span, "roll_span_deg": roll_span,
        "k1_released": k1_observable, "baseline_train": base_train,
        "candidate_train": cand_train, "baseline_validation": base_val,
        "candidate_validation": cand_val,
        "focal_scale_candidate": candidate_scale,
        "k1_candidate": candidate_k1, "optimizer_evaluations": int(fit.nfev),
    }
    if not accepted:
        status = ("candidate_reached_parameter_bound" if near_bound
                  else "candidate_failed_holdout")
        return {**base, **common, "status": status}

    return {
        **base, **common, "accepted": True, "status": "accepted_on_pair_holdout",
        "focal_scale": candidate_scale,
        "fx_px": float(fx * candidate_scale), "fy_px": float(fy * candidate_scale),
        "cx_px": float(cx), "cy_px": float(cy),
        "coeffs": {"k1": candidate_k1, "k2": float(coeffs.k2),
                   "p1": float(coeffs.p1), "p2": float(coeffs.p2),
                   "k3": float(coeffs.k3)},
        "median_gain_fraction": median_gain, "p90_gain_fraction": p90_gain,
        "tie_pi": cand_ri, "tie_pj": cand_rj,
    }
