//! Pure-Rust 3D skew-ray triangulation and coarse binned metric DSM builder.

use crate::types::GroundElevationM;
use serde::{Deserialize, Serialize};

/// Result of triangulating two 3D viewing rays.
#[derive(Debug, Clone, Copy, PartialEq, Serialize, Deserialize)]
pub struct TriangulatedPoint {
    pub easting: f64,
    pub northing: f64,
    pub elevation: GroundElevationM,
    pub ray_gap_m: f64,
    pub parallax_deg: f64,
}

fn norm3(v: [f64; 3]) -> Option<[f64; 3]> {
    if !v.iter().all(|x| x.is_finite()) {
        return None;
    }
    // hypot is scaled internally and avoids overflow/underflow from squaring.
    let len = v[0].hypot(v[1]).hypot(v[2]);
    if len <= 1e-12 || !len.is_finite() {
        return None;
    }
    Some([v[0] / len, v[1] / len, v[2] / len])
}

fn dot3(a: [f64; 3], b: [f64; 3]) -> f64 {
    a[0] * b[0] + a[1] * b[1] + a[2] * b[2]
}

/// Closest-point midpoint triangulation of two skew rays `(c1 + s*d1)` and `(c2 + t*d2)`.
/// Rejects parallel rays, behind-camera intersections, and excessive ray gaps.
pub fn triangulate_two_rays(
    c1: [f64; 3],
    d1_raw: [f64; 3],
    c2: [f64; 3],
    d2_raw: [f64; 3],
    min_parallax_deg: f64,
    max_ray_gap_m: f64,
) -> Option<TriangulatedPoint> {
    if !c1.iter().chain(c2.iter()).all(|x| x.is_finite())
        || !min_parallax_deg.is_finite()
        || !(0.0..=180.0).contains(&min_parallax_deg)
        || !max_ray_gap_m.is_finite()
        || max_ray_gap_m < 0.0
    {
        return None;
    }
    let d1 = norm3(d1_raw)?;
    let d2 = norm3(d2_raw)?;
    let w0 = [c1[0] - c2[0], c1[1] - c2[1], c1[2] - c2[2]];
    let b = dot3(d1, d2).clamp(-1.0, 1.0);
    let denom = 1.0 - b * b;
    if denom <= 1e-6 {
        return None;
    }
    let d = dot3(d1, w0);
    let e = dot3(d2, w0);
    let sc = (b * e - d) / denom;
    let tc = (e - b * d) / denom;
    // Rays are half-lines: positive depth is required, but there is no
    // arbitrary 0.5 m minimum camera-to-object distance.
    if !sc.is_finite() || !tc.is_finite() || sc <= 0.0 || tc <= 0.0 {
        return None;
    }
    let p1 = [c1[0] + sc * d1[0], c1[1] + sc * d1[1], c1[2] + sc * d1[2]];
    let p2 = [c2[0] + tc * d2[0], c2[1] + tc * d2[1], c2[2] + tc * d2[2]];
    let gap = ((p1[0] - p2[0]).powi(2) + (p1[1] - p2[1]).powi(2) + (p1[2] - p2[2]).powi(2)).sqrt();
    let parallax_deg = b.abs().acos().to_degrees();
    if !gap.is_finite()
        || !parallax_deg.is_finite()
        || parallax_deg < min_parallax_deg
        || gap > max_ray_gap_m
    {
        return None;
    }
    Some(TriangulatedPoint {
        easting: 0.5 * (p1[0] + p2[0]),
        northing: 0.5 * (p1[1] + p2[1]),
        elevation: GroundElevationM(0.5 * (p1[2] + p2[2])),
        ray_gap_m: gap,
        parallax_deg,
    })
}
