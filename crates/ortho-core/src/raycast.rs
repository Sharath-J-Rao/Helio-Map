use crate::brown_conrady::BrownConrady;
use crate::camera::PinholeIntrinsics;
use crate::elevation::ElevationSource;
use crate::error::OrthoError;
use crate::types::PixelCoord;
use serde::{Deserialize, Serialize};

/// Frame pose in local project East-North-Up (ENU) meters.
#[derive(Debug, Clone, Copy, PartialEq, Serialize, Deserialize)]
pub struct FramePose {
    pub easting: f64,
    pub northing: f64,
    pub elevation_m: f64,
    /// Yaw clockwise from North (deg), pitch from nadir (-90 = straight down), roll (deg).
    pub yaw_deg: f64,
    pub pitch_deg: f64,
    pub roll_deg: f64,
}

/// Axis-aligned ground footprint bounding box in project meters.
#[derive(Debug, Clone, Copy, PartialEq, Serialize, Deserialize)]
pub struct FootprintBbox {
    pub min_e: f64,
    pub min_n: f64,
    pub max_e: f64,
    pub max_n: f64,
}

impl FootprintBbox {
    pub fn intersects(&self, other: &Self) -> bool {
        self.min_e <= other.max_e
            && self.max_e >= other.min_e
            && self.min_n <= other.max_n
            && self.max_n >= other.min_n
    }

    pub fn area(&self) -> f64 {
        (self.max_e - self.min_e).max(0.0) * (self.max_n - self.min_n).max(0.0)
    }

    pub fn intersection_area(&self, other: &Self) -> f64 {
        let w = (self.max_e.min(other.max_e) - self.min_e.max(other.min_e)).max(0.0);
        let h = (self.max_n.min(other.max_n) - self.min_n.max(other.min_n)).max(0.0);
        w * h
    }
}

/// Rotates a camera-frame ray `(x_right, y_down, z_forward)` into ENU `(east, north, up)`.
/// Exact single convention shared with the Python sidecar:
/// `Rz(yaw) @ diag(1, -1, -1) @ Ry(roll) @ Rx(pitch + 90)`.
pub fn rotate_cam_to_enu(rx: f64, ry: f64, rz: f64, pose: &FramePose) -> (f64, f64, f64) {
    let pitch_from_nadir = (pose.pitch_deg + 90.0).to_radians();
    let roll = pose.roll_deg.to_radians();
    let yaw = pose.yaw_deg.to_radians();

    let (cp, sp) = (pitch_from_nadir.cos(), pitch_from_nadir.sin());
    let (x1, y1, z1) = (rx, ry * cp - rz * sp, ry * sp + rz * cp);
    let (cr, sr) = (roll.cos(), roll.sin());
    let (x2, y2, z2) = (x1 * cr + z1 * sr, y1, -x1 * sr + z1 * cr);
    let (e2, n2, u2) = (x2, -y2, -z2);
    let (cy, sy) = (yaw.cos(), yaw.sin());
    (e2 * cy + n2 * sy, -e2 * sy + n2 * cy, u2)
}

/// Exact inverse rotation ENU -> camera frame `(x_right, y_down, z_forward)`.
pub fn rotate_enu_to_cam(de: f64, dn: f64, du: f64, pose: &FramePose) -> (f64, f64, f64) {
    let yaw = pose.yaw_deg.to_radians();
    let (cy, sy) = (yaw.cos(), yaw.sin());
    let e2 = de * cy - dn * sy;
    let n2 = de * sy + dn * cy;
    let u2 = du;

    let (x2, y2, z2) = (e2, -n2, -u2);

    let roll = pose.roll_deg.to_radians();
    let (cr, sr) = (roll.cos(), roll.sin());
    let (x1, y1, z1) = (x2 * cr - z2 * sr, y2, x2 * sr + z2 * cr);

    let pitch_from_nadir = (pose.pitch_deg + 90.0).to_radians();
    let (cp, sp) = (pitch_from_nadir.cos(), pitch_from_nadir.sin());
    (x1, y1 * cp + z1 * sp, -y1 * sp + z1 * cp)
}

/// Undistorts normalized image coordinates `(xd, yd)` with radial `k1`.
fn undistort_normalized_checked(xd: f64, yd: f64, k1: f64) -> Option<(f64, f64)> {
    if !xd.is_finite() || !yd.is_finite() || !k1.is_finite() {
        return None;
    }
    if k1 == 0.0 {
        return Some((xd, yd));
    }
    let (mut xu, mut yu) = (xd, yd);
    for _ in 0..16 {
        let r2 = xu * xu + yu * yu;
        let radial = 1.0 + k1 * r2;
        let derivative = 1.0 + 3.0 * k1 * r2;
        if !radial.is_finite() || !derivative.is_finite() || derivative <= 0.0 {
            return None;
        }
        let ex = xu * radial - xd;
        let ey = yu * radial - yd;
        if ex.hypot(ey) <= 1e-10 {
            return Some((xu, yu));
        }
        let j00 = radial + 2.0 * k1 * xu * xu;
        let j01 = 2.0 * k1 * xu * yu;
        let j11 = radial + 2.0 * k1 * yu * yu;
        let det = j00 * j11 - j01 * j01;
        if !det.is_finite() || det.abs() < 1e-12 {
            return None;
        }
        let dx = (j11 * ex - j01 * ey) / det;
        let dy = (-j01 * ex + j00 * ey) / det;
        let step = dx.hypot(dy);
        let scale = if step > 1.0 { 1.0 / step } else { 1.0 };
        xu -= dx * scale;
        yu -= dy * scale;
        if !xu.is_finite() || !yu.is_finite() || xu.hypot(yu) > 10.0 {
            return None;
        }
    }
    let r2 = xu * xu + yu * yu;
    let radial = 1.0 + k1 * r2;
    let error = (xu * radial - xd).hypot(yu * radial - yd);
    if error <= 1e-6 && (1.0 + 3.0 * k1 * r2) > 0.0 {
        Some((xu, yu))
    } else {
        None
    }
}

/// Undistorts normalized coordinates using radial k1. Failed inversions return NaNs.
pub fn undistort_normalized(xd: f64, yd: f64, k1: f64) -> (f64, f64) {
    undistort_normalized_checked(xd, yd, k1)
        .unwrap_or((f64::NAN, f64::NAN))
}

/// Projects a 3D world point `(e, n, z)` back to distorted pixel coordinates `(u, v)`.
/// Guards against radial distortion fold-back outside the calibrated field (`1 + 3*k1*r^2 <= 0`).
pub fn project_ground_to_pixel(
    e: f64,
    n: f64,
    z: f64,
    intrinsics: &PinholeIntrinsics,
    pose: &FramePose,
    k1: f64,
) -> Option<PixelCoord> {
    let (rx, ry, rz) = rotate_enu_to_cam(
        e - pose.easting,
        n - pose.northing,
        z - pose.elevation_m,
        pose,
    );
    if rz <= 1e-3 {
        return None;
    }
    let xu = rx / rz;
    let yu = ry / rz;
    let r2 = xu * xu + yu * yu;
    // Reject points outside monotonic radial field so they cannot fold back into image.
    if k1 < 0.0 && (1.0 + 3.0 * k1 * r2) <= 0.0 {
        return None;
    }
    let f = 1.0 + k1 * r2;
    let u = intrinsics.cx + xu * f * intrinsics.fx;
    let v = intrinsics.cy + yu * f * intrinsics.fy;
    if !u.is_finite()
        || !v.is_finite()
        || u < 0.0
        || v < 0.0
        || u >= f64::from(intrinsics.width)
        || v >= f64::from(intrinsics.height)
    {
        return None;
    }
    Some(PixelCoord { u, v })
}

/// Projects a pixel ray onto an [`ElevationSource`] using fixed-point elevation iteration.
pub fn project_pixel_to_ground(
    pixel: PixelCoord,
    intrinsics: &PinholeIntrinsics,
    pose: &FramePose,
    elevation: &dyn ElevationSource,
) -> Result<(f64, f64, f64), OrthoError> {
    project_pixel_to_ground_distorted(pixel, intrinsics, pose, elevation, 0.0)
}

/// Projects a distorted pixel ray (`k1`) onto an [`ElevationSource`].
pub fn project_pixel_to_ground_distorted(
    pixel: PixelCoord,
    intrinsics: &PinholeIntrinsics,
    pose: &FramePose,
    elevation: &dyn ElevationSource,
    k1: f64,
) -> Result<(f64, f64, f64), OrthoError> {
    let xd = (pixel.u - intrinsics.cx) / intrinsics.fx;
    let yd = (pixel.v - intrinsics.cy) / intrinsics.fy;
    let (rx, ry) = undistort_normalized_checked(xd, yd, k1).ok_or(OrthoError::RayMiss)?;
    let (de, dn, du) = rotate_cam_to_enu(rx, ry, 1.0, pose);
    if du >= -1e-6 {
        return Err(OrthoError::RayMiss);
    }

    let mut ground_z = elevation
        .sample_elevation(pose.easting, pose.northing)
        .ok_or(OrthoError::RayMiss)?;

    for _ in 0..16 {
        let t = (ground_z - pose.elevation_m) / du;
        if t <= 0.0 || !t.is_finite() {
            return Err(OrthoError::RayMiss);
        }
        let ge = pose.easting + t * de;
        let gn = pose.northing + t * dn;
        let next_z = elevation
            .sample_elevation(ge, gn)
            .ok_or(OrthoError::RayMiss)?;
        if (next_z - ground_z).abs() <= 1e-4 {
            return Ok((ge, gn, next_z));
        }
        ground_z = 0.5 * ground_z + 0.5 * next_z;
    }

    // Do not return an approximate intersection when the surface iteration failed.
    Err(OrthoError::RayMiss)
}


/// Projects an ENU world point to pixels using the full OpenCV Brown-Conrady model.
pub fn project_ground_to_pixel_brown_conrady(
    e: f64,
    n: f64,
    z: f64,
    intrinsics: &PinholeIntrinsics,
    pose: &FramePose,
    distortion: &BrownConrady,
) -> Option<PixelCoord> {
    if ![e, n, z].iter().all(|v| v.is_finite()) {
        return None;
    }
    let (rx, ry, rz) = rotate_enu_to_cam(
        e - pose.easting,
        n - pose.northing,
        z - pose.elevation_m,
        pose,
    );
    if !rz.is_finite() || rz <= 1e-3 {
        return None;
    }
    let xu = rx / rz;
    let yu = ry / rz;
    if !xu.is_finite() || !yu.is_finite() {
        return None;
    }
    distortion.norm_to_pixel(xu, yu, intrinsics)
}

/// Intersects a full Brown-Conrady undistorted camera ray with an elevation source.
///
/// Uses damped fixed-point height iteration. A missing initial DEM sample, ray
/// directed above the horizon, or non-convergent terrain intersection is rejected
/// instead of silently substituting a zero-elevation plane.
pub fn project_pixel_to_ground_brown_conrady(
    pixel: PixelCoord,
    intrinsics: &PinholeIntrinsics,
    pose: &FramePose,
    elevation: &dyn ElevationSource,
    distortion: &BrownConrady,
) -> Result<(f64, f64, f64), OrthoError> {
    if !pixel.u.is_finite()
        || !pixel.v.is_finite()
        || pixel.u < 0.0
        || pixel.v < 0.0
        || pixel.u >= f64::from(intrinsics.width)
        || pixel.v >= f64::from(intrinsics.height)
    {
        return Err(OrthoError::RayMiss);
    }
    let (rx, ry) = distortion
        .pixel_to_norm(pixel, intrinsics)
        .ok_or(OrthoError::RayMiss)?;
    let (de, dn, du) = rotate_cam_to_enu(rx, ry, 1.0, pose);
    if !de.is_finite() || !dn.is_finite() || !du.is_finite() || du >= -1e-6 {
        return Err(OrthoError::RayMiss);
    }

    let mut ground_z = elevation
        .sample_elevation(pose.easting, pose.northing)
        .ok_or(OrthoError::RayMiss)?;
    for _ in 0..16 {
        let t = (ground_z - pose.elevation_m) / du;
        if !t.is_finite() || t <= 0.0 {
            return Err(OrthoError::RayMiss);
        }
        let ge = pose.easting + t * de;
        let gn = pose.northing + t * dn;
        let next_z = elevation.sample_elevation(ge, gn).ok_or(OrthoError::RayMiss)?;
        if (next_z - ground_z).abs() <= 1e-4 {
            return Ok((ge, gn, next_z));
        }
        // Damping suppresses oscillation where the terrain gradient is steep.
        ground_z = 0.5 * ground_z + 0.5 * next_z;
    }
    Err(OrthoError::RayMiss)
}

/// Computes the axis-aligned footprint bounding box of the four image corners.
pub fn compute_footprint_bbox(
    intrinsics: &PinholeIntrinsics,
    pose: &FramePose,
    elevation: &dyn ElevationSource,
) -> Result<FootprintBbox, OrthoError> {
    let max_u = f64::from(intrinsics.width.saturating_sub(1));
    let max_v = f64::from(intrinsics.height.saturating_sub(1));
    let corners = [
        PixelCoord { u: 0.0, v: 0.0 },
        PixelCoord { u: max_u, v: 0.0 },
        PixelCoord { u: max_u, v: max_v },
        PixelCoord { u: 0.0, v: max_v },
    ];
    let mut min_e = f64::INFINITY;
    let mut min_n = f64::INFINITY;
    let mut max_e = f64::NEG_INFINITY;
    let mut max_n = f64::NEG_INFINITY;
    for c in corners {
        let (e, n, _) = project_pixel_to_ground(c, intrinsics, pose, elevation)?;
        min_e = min_e.min(e);
        min_n = min_n.min(n);
        max_e = max_e.max(e);
        max_n = max_n.max(n);
    }
    Ok(FootprintBbox {
        min_e,
        min_n,
        max_e,
        max_n,
    })
}
