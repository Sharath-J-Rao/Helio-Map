"""Authoritative OpenCV / DJI DewarpData Brown-Conrady distortion model (k1, k2, p1, p2, k3).

Matches OpenCV `projectPoints` / `calibrateCamera` and DJI XMP `DewarpData`:
  "YYYY-MM-DD;fx,fy,cx,cy,k1,k2,p1,p2,k3"
where DJI's `(cx, cy)` are offsets from the image center `(width/2, height/2)`.
Forward formula:
  r^2 = x^2 + y^2
  L(r) = 1 + k1*r^2 + k2*r^4 + k3*r^6
  xd = x*L + 2*p1*x*y + p2*(r^2 + 2*x^2)
  yd = y*L + p1*(r^2 + 2*y^2) + 2*p2*x*y
Undistortion uses the exact analytic 2x2 Jacobian Newton-Raphson solver.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Optional


@dataclass(frozen=True)
class BrownConradyCoeffs:
    k1: float = 0.0
    k2: float = 0.0
    p1: float = 0.0
    p2: float = 0.0
    k3: float = 0.0

    def is_zero(self) -> bool:
        return (
            self.k1 == 0.0
            and self.k2 == 0.0
            and self.p1 == 0.0
            and self.p2 == 0.0
            and self.k3 == 0.0
        )

    def as_dict(self) -> dict[str, float]:
        return {
            "k1": float(self.k1),
            "k2": float(self.k2),
            "p1": float(self.p1),
            "p2": float(self.p2),
            "k3": float(self.k3),
        }


@dataclass(frozen=True)
class CameraCalibration:
    fx: float
    fy: float
    cx: float
    cy: float
    coeffs: BrownConradyCoeffs
    calibration_date: Optional[str] = None
    source: str = "manual"


def parse_dji_dewarp_data(
    dewarp_str: str,
    image_width: int,
    image_height: int,
) -> Optional[CameraCalibration]:
    """Parse DJI XMP `DewarpData` into top-left pixel-origin intrinsics + Brown-Conrady coeffs."""
    if (
        not dewarp_str
        or not isinstance(dewarp_str, str)
        or not isinstance(image_width, int)
        or not isinstance(image_height, int)
        or image_width <= 0
        or image_height <= 0
    ):
        return None
    raw = dewarp_str.strip()
    date_part: Optional[str] = None
    nums_part = raw
    if ";" in raw:
        left, right = raw.split(";", 1)
        date_part = left.strip() or None
        nums_part = right.strip()
    parts = [p.strip() for p in nums_part.split(",") if p.strip()]
    if len(parts) < 9:
        return None
    try:
        vals = [float(p) for p in parts[:9]]
    except ValueError:
        return None
    if not all(math.isfinite(v) for v in vals):
        return None
    fx, fy, cx_off, cy_off, k1, k2, p1, p2, k3 = vals
    if fx <= 1.0 or fy <= 1.0:
        return None
    cx = float(image_width) * 0.5 + cx_off
    cy = float(image_height) * 0.5 + cy_off
    return CameraCalibration(
        fx=fx,
        fy=fy,
        cx=cx,
        cy=cy,
        coeffs=BrownConradyCoeffs(k1=k1, k2=k2, p1=p1, p2=p2, k3=k3),
        calibration_date=date_part,
        source="dji_xmp_dewarp_data",
    )


def distort_scalar(xu: float, yu: float, c: BrownConradyCoeffs) -> Optional[tuple[float, float]]:
    """Forward OpenCV Brown-Conrady distortion with radial monotonicity fold-back guard."""
    if not (math.isfinite(xu) and math.isfinite(yu)):
        return None
    r2 = xu * xu + yu * yu
    r4 = r2 * r2
    r6 = r4 * r2
    deriv = 1.0 + 3.0 * c.k1 * r2 + 5.0 * c.k2 * r4 + 7.0 * c.k3 * r6
    if not math.isfinite(deriv) or deriv <= 0.0:
        return None
    radial = 1.0 + c.k1 * r2 + c.k2 * r4 + c.k3 * r6
    xd = xu * radial + 2.0 * c.p1 * xu * yu + c.p2 * (r2 + 2.0 * xu * xu)
    yd = yu * radial + c.p1 * (r2 + 2.0 * yu * yu) + 2.0 * c.p2 * xu * yu
    if not (math.isfinite(xd) and math.isfinite(yd)):
        return None
    return xd, yd


def undistort_scalar(
    xd: float,
    yd: float,
    c: BrownConradyCoeffs,
    max_iter: int = 12,
    tol: float = 1e-10,
) -> Optional[tuple[float, float]]:
    """Exact analytic 2x2 Jacobian Newton-Raphson undistortion."""
    if not (math.isfinite(xd) and math.isfinite(yd)) or max_iter < 1 or not math.isfinite(tol) or tol <= 0:
        return None
    if c.is_zero():
        return xd, yd
    xu, yu = xd, yd
    for _ in range(max_iter):
        res = distort_scalar(xu, yu, c)
        if res is None:
            return None
        fx, fy = res
        ex, ey = fx - xd, fy - yd
        if math.hypot(ex, ey) < tol:
            return xu, yu
        r2 = xu * xu + yu * yu
        r4 = r2 * r2
        radial = 1.0 + c.k1 * r2 + c.k2 * r4 + c.k3 * r4 * r2
        drad = 2.0 * c.k1 + 4.0 * c.k2 * r2 + 6.0 * c.k3 * r4
        j00 = radial + xu * xu * drad + 2.0 * c.p1 * yu + 6.0 * c.p2 * xu
        j01 = xu * yu * drad + 2.0 * c.p1 * xu + 2.0 * c.p2 * yu
        j11 = radial + yu * yu * drad + 6.0 * c.p1 * yu + 2.0 * c.p2 * xu
        det = j00 * j11 - j01 * j01
        if not math.isfinite(det) or abs(det) < 1e-12:
            return None
        xu -= (j11 * ex - j01 * ey) / det
        yu -= (-j01 * ex + j00 * ey) / det
        if not (math.isfinite(xu) and math.isfinite(yu)) or math.hypot(xu, yu) > 10.0:
            return None
    check = distort_scalar(xu, yu, c)
    if check is not None and math.hypot(check[0] - xd, check[1] - yd) < 1e-6:
        return xu, yu
    return None


def distort_norm_np(xu, yu, c: BrownConradyCoeffs):
    """Vectorized OpenCV Brown-Conrady forward distortion -> (xd, yd, valid_mask)."""
    import numpy as np

    xu = np.asarray(xu, dtype=np.float64)
    yu = np.asarray(yu, dtype=np.float64)
    if c.is_zero():
        return xu, yu, np.isfinite(xu) & np.isfinite(yu)
    r2 = xu * xu + yu * yu
    r4 = r2 * r2
    r6 = r4 * r2
    deriv = 1.0 + 3.0 * c.k1 * r2 + 5.0 * c.k2 * r4 + 7.0 * c.k3 * r6
    radial = 1.0 + c.k1 * r2 + c.k2 * r4 + c.k3 * r6
    xd = xu * radial + 2.0 * c.p1 * xu * yu + c.p2 * (r2 + 2.0 * xu * xu)
    yd = yu * radial + c.p1 * (r2 + 2.0 * yu * yu) + 2.0 * c.p2 * xu * yu
    valid = (deriv > 0.0) & np.isfinite(deriv) & np.isfinite(xd) & np.isfinite(yd)
    return xd, yd, valid


def undistort_norm_np(
    pts_uv,
    cx: float,
    cy: float,
    fx: float,
    fy: float,
    c: BrownConradyCoeffs,
    max_iter: int = 12,
):
    """Vectorized Newton undistortion. Non-converged/invalid points are returned as NaN.

    The solver uses the analytic Brown-Conrady Jacobian and per-point convergence
    masks; it never leaks an unconverged iterate into matching or GCP projection.
    """
    import numpy as np

    pts = np.asarray(pts_uv, dtype=np.float64).reshape(-1, 2)
    out = np.full((len(pts), 2), np.nan, dtype=np.float64)
    if (
        not (math.isfinite(cx) and math.isfinite(cy) and math.isfinite(fx) and math.isfinite(fy))
        or fx <= 0.0 or fy <= 0.0 or max_iter < 1
    ):
        return out

    xd = (pts[:, 0] - cx) / fx
    yd = (pts[:, 1] - cy) / fy
    finite = np.isfinite(xd) & np.isfinite(yd)
    if not finite.any():
        return out
    if c.is_zero():
        out[finite, 0] = xd[finite]
        out[finite, 1] = yd[finite]
        return out

    xu, yu = xd.copy(), yd.copy()
    active = finite.copy()
    tol = 1e-10
    for _ in range(min(int(max_iter), 30)):
        r2 = xu * xu + yu * yu
        r4 = r2 * r2
        r6 = r4 * r2
        deriv = 1.0 + 3.0 * c.k1 * r2 + 5.0 * c.k2 * r4 + 7.0 * c.k3 * r6
        radial = 1.0 + c.k1 * r2 + c.k2 * r4 + c.k3 * r6
        fx_d = xu * radial + 2.0 * c.p1 * xu * yu + c.p2 * (r2 + 2.0 * xu * xu)
        fy_d = yu * radial + c.p1 * (r2 + 2.0 * yu * yu) + 2.0 * c.p2 * xu * yu
        ex = fx_d - xd
        ey = fy_d - yd
        residual = np.hypot(ex, ey)
        good_now = active & np.isfinite(residual) & (residual <= tol)
        active[good_now] = False
        if not active.any():
            break

        drad = 2.0 * c.k1 + 4.0 * c.k2 * r2 + 6.0 * c.k3 * r4
        j00 = radial + xu * xu * drad + 2.0 * c.p1 * yu + 6.0 * c.p2 * xu
        j01 = xu * yu * drad + 2.0 * c.p1 * xu + 2.0 * c.p2 * yu
        j11 = radial + yu * yu * drad + 6.0 * c.p1 * yu + 2.0 * c.p2 * xu
        det = j00 * j11 - j01 * j01
        step_ok = (
            active & (deriv > 0.0) & np.isfinite(deriv)
            & np.isfinite(det) & (np.abs(det) >= 1e-12)
            & np.isfinite(ex) & np.isfinite(ey)
        )
        active &= step_ok
        if not active.any():
            break

        safe_det = np.where(active, det, 1.0)
        dx = (j11 * ex - j01 * ey) / safe_det
        dy = (-j01 * ex + j00 * ey) / safe_det
        step = np.hypot(dx, dy)
        scale = np.minimum(1.0, np.divide(1.0, step, out=np.ones_like(step), where=step > 1.0))
        nx = xu - dx * scale
        ny = yu - dy * scale
        next_ok = np.isfinite(nx) & np.isfinite(ny) & (np.hypot(nx, ny) <= 10.0)
        active &= next_ok
        xu = np.where(active, nx, xu)
        yu = np.where(active, ny, yu)

    # A final residual check is mandatory; iteration count alone is not convergence.
    r2 = xu * xu + yu * yu
    r4 = r2 * r2
    r6 = r4 * r2
    radial = 1.0 + c.k1 * r2 + c.k2 * r4 + c.k3 * r6
    fx_d = xu * radial + 2.0 * c.p1 * xu * yu + c.p2 * (r2 + 2.0 * xu * xu)
    fy_d = yu * radial + c.p1 * (r2 + 2.0 * yu * yu) + 2.0 * c.p2 * xu * yu
    final_error = np.hypot(fx_d - xd, fy_d - yd)
    final_derivative = 1.0 + 3.0 * c.k1 * r2 + 5.0 * c.k2 * r4 + 7.0 * c.k3 * r6
    converged = (
        finite & np.isfinite(final_error) & (final_error <= 1e-6)
        & np.isfinite(final_derivative) & (final_derivative > 0.0)
        & (np.hypot(xu, yu) <= 10.0)
    )
    out[converged, 0] = xu[converged]
    out[converged, 1] = yu[converged]
    return out
