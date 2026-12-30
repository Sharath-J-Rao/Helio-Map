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
    /// Yaw clockwise from North (degrees), pitch from nadir (-90 = straight down), roll (degrees).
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
/// At nadir (`yaw=0, pitch=-90, roll=0`), image right points East, image down points South, optical axis points Down.
fn rotate_cam_to_enu(rx: f64, ry: f64, rz: f64, pose: &FramePose) -> (f64, f64, f64) {
    let pitch_from_nadir = (pose.pitch_deg + 90.0).to_radians();
    let roll = pose.roll_deg.to_radians();
    let yaw = pose.yaw_deg.to_radians();

    // Base nadir mapping: cam_x (right) -> +E, cam_y (down) -> -N, cam_z (optical) -> -U
    let (e0, n0, u0) = (rx, -ry, -rz);

    // Roll about North axis
    let (cr, sr) = (roll.cos(), roll.sin());
    let (e1, n1, u1) = (e0 * cr + u0 * sr, n0, -e0 * sr + u0 * cr);

    // Pitch about East axis
    let (cp, sp) = (pitch_from_nadir.cos(), pitch_from_nadir.sin());
    let (e2, n2, u2) = (e1, n1 * cp - u1 * sp, n1 * sp + u1 * cp);

    // Yaw clockwise about Up axis
    let (cy, sy) = (yaw.cos(), yaw.sin());
    let e = e2 * cy + n2 * sy;
    let n = -e2 * sy + n2 * cy;
    (e, n, u2)
}

/// Projects a pixel ray onto an [`ElevationSource`] using fixed-point elevation iteration.
pub fn project_pixel_to_ground(
    pixel: PixelCoord,
    intrinsics: &PinholeIntrinsics,
    pose: &FramePose,
    elevation: &dyn ElevationSource,
) -> Result<(f64, f64, f64), OrthoError> {
    let rx = (pixel.u - intrinsics.cx) / intrinsics.fx;
    let ry = (pixel.v - intrinsics.cy) / intrinsics.fy;
    let rz = 1.0;

    let (de, dn, du) = rotate_cam_to_enu(rx, ry, rz, pose);
    if du >= -1e-6 {
        return Err(OrthoError::RayMiss);
    }

    let mut ground_z = elevation
        .sample_elevation(pose.easting, pose.northing)
        .unwrap_or(0.0);

    for _ in 0..8 {
        let t = (ground_z - pose.elevation_m) / du;
        if t <= 0.0 || !t.is_finite() {
            return Err(OrthoError::RayMiss);
        }
        let ge = pose.easting + t * de;
        let gn = pose.northing + t * dn;
        let next_z = elevation
            .sample_elevation(ge, gn)
            .ok_or(OrthoError::RayMiss)?;
        if (next_z - ground_z).abs() < 1e-4 {
            return Ok((ge, gn, next_z));
        }
        ground_z = next_z;
    }

    let t = (ground_z - pose.elevation_m) / du;
    Ok((pose.easting + t * de, pose.northing + t * dn, ground_z))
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
