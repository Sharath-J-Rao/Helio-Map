//! Full Brown-Conrady lens distortion model (`k1, k2, p1, p2`) for v17.3 6-DOF SfM.
//! Pure Rust, typed, with fold-back protection.

use crate::camera::PinholeIntrinsics;
use crate::types::PixelCoord;
use serde::{Deserialize, Serialize};

/// Brown-Conrady radial (`k1, k2`) and tangential (`p1, p2`) distortion coefficients.
#[derive(Debug, Clone, Copy, PartialEq, Serialize, Deserialize, Default)]
pub struct BrownConrady {
    pub k1: f64,
    pub k2: f64,
    pub p1: f64,
    pub p2: f64,
}

impl BrownConrady {
    /// Applies forward distortion from normalized undistorted `(xu, yu)` to `(xd, yd)`.
    pub fn distort(&self, xu: f64, yu: f64) -> Option<(f64, f64)> {
        let r2 = xu * xu + yu * yu;
        let r4 = r2 * r2;
        // Guard against radial fold-back (`d(r*radial)/dr <= 0`).
        let deriv = 1.0 + 3.0 * self.k1 * r2 + 5.0 * self.k2 * r4;
        if deriv <= 0.0 || !deriv.is_finite() {
            return None;
        }
        let radial = 1.0 + self.k1 * r2 + self.k2 * r4;
        let xd = xu * radial + 2.0 * self.p1 * xu * yu + self.p2 * (r2 + 2.0 * xu * xu);
        let yd = yu * radial + self.p1 * (r2 + 2.0 * yu * yu) + 2.0 * self.p2 * xu * yu;
        if !xd.is_finite() || !yd.is_finite() {
            return None;
        }
        Some((xd, yd))
    }

    /// Iterative Newton/fixed-point undistortion from `(xd, yd)` to `(xu, yu)`.
    pub fn undistort(&self, xd: f64, yd: f64) -> Option<(f64, f64)> {
        let (mut xu, mut yu) = (xd, yd);
        for _ in 0..12 {
            let (fx, fy) = self.distort(xu, yu)?;
            let ex = xd - fx;
            let ey = yd - fy;
            if ex.hypot(ey) < 1e-10 {
                return Some((xu, yu));
            }
            xu += ex;
            yu += ey;
            if !xu.is_finite() || !yu.is_finite() || xu.hypot(yu) > 10.0 {
                return None;
            }
        }
        Some((xu, yu))
    }

    /// Converts pixel coordinate `(u, v)` to normalized undistorted ray `(xu, yu)`.
    pub fn pixel_to_norm(&self, px: PixelCoord, intr: &PinholeIntrinsics) -> Option<(f64, f64)> {
        let xd = (px.u - intr.cx) / intr.fx;
        let yd = (px.v - intr.cy) / intr.fy;
        self.undistort(xd, yd)
    }

    /// Converts normalized undistorted ray `(xu, yu)` to distorted pixel `(u, v)`.
    pub fn norm_to_pixel(&self, xu: f64, yu: f64, intr: &PinholeIntrinsics) -> Option<PixelCoord> {
        let (xd, yd) = self.distort(xu, yu)?;
        let u = intr.cx + xd * intr.fx;
        let v = intr.cy + yd * intr.fy;
        if u < 0.0 || v < 0.0 || u >= f64::from(intr.width) || v >= f64::from(intr.height) {
            return None;
        }
        Some(PixelCoord { u, v })
    }
}
