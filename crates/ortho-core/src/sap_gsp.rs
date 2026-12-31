//! Pure-Rust 3-DOF (`e, n, yaw`) + shared global scale SAP-GSP style pose solver.
//! Uses iteratively reweighted Huber relaxation with explicit GPS/yaw priors and
//! zero external linear-algebra build dependencies (portable across Windows/Linux/macOS).

use crate::types::ImageId;
use serde::{Deserialize, Serialize};

/// Single normalized tie-point constraint between two frames.
#[derive(Debug, Clone, Copy, PartialEq, Serialize, Deserialize)]
pub struct TieConstraint {
    pub image_a: ImageId,
    pub image_b: ImageId,
    /// Undistorted normalized camera ray `(xu, yu)` in frame A.
    pub norm_a: (f64, f64),
    /// Undistorted normalized camera ray `(xu, yu)` in frame B.
    pub norm_b: (f64, f64),
}

/// Per-frame pose state in the 3-DOF + global scale solver.
#[derive(Debug, Clone, Copy, PartialEq, Serialize, Deserialize)]
pub struct Pose3Dof {
    pub e: f64,
    pub n: f64,
    pub yaw_rad: f64,
    pub alt_m: f64,
}

/// Output of [`solve_sap_gsp_3dof`].
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct SapGspResult {
    pub poses: Vec<Pose3Dof>,
    pub global_scale: f64,
    pub median_residual_m: f64,
    pub p90_residual_m: f64,
    pub iterations: usize,
}

fn wrap_angle(a: f64) -> f64 {
    let two_pi = 2.0 * std::f64::consts::PI;
    let mut r = (a + std::f64::consts::PI).rem_euclid(two_pi) - std::f64::consts::PI;
    if r == -std::f64::consts::PI {
        r = std::f64::consts::PI;
    }
    r
}

fn project_ray(p: Pose3Dof, norm: (f64, f64), s_global: f64) -> (f64, f64) {
    let (cy, sy) = (p.yaw_rad.cos(), p.yaw_rad.sin());
    let a = p.alt_m * s_global;
    (
        p.e + a * (cy * norm.0 - sy * norm.1),
        p.n + a * (-sy * norm.0 - cy * norm.1),
    )
}

/// Solves a 3-DOF per-frame `(e, n, yaw)` + 1 shared global scale pose graph with
/// iteratively reweighted Huber loss and GPS/yaw prior regularization.
pub fn solve_sap_gsp_3dof(
    priors: &[Pose3Dof],
    ties: &[TieConstraint],
    pos_prior_weight: f64,
    yaw_prior_weight: f64,
    huber_delta_m: f64,
    max_iters: usize,
) -> SapGspResult {
    let n = priors.len();
    let mut poses = priors.to_vec();
    let mut s_global = 1.0_f64;
    if n == 0 || ties.is_empty() {
        return SapGspResult {
            poses,
            global_scale: s_global,
            median_residual_m: 0.0,
            p90_residual_m: 0.0,
            iterations: 0,
        };
    }

    let mut iters_done = 0_usize;
    for iter in 0..max_iters.max(1) {
        iters_done = iter + 1;
        let mut grad_e = vec![0.0_f64; n];
        let mut grad_n = vec![0.0_f64; n];
        let mut sum_w_pos = vec![0.0_f64; n];
        let mut grad_y = vec![0.0_f64; n];
        let mut sum_w_yaw = vec![0.0_f64; n];
        let mut scale_num = 0.0_f64;
        let mut scale_den = 0.0_f64;

        for t in ties {
            let ia = t.image_a.0 as usize;
            let ib = t.image_b.0 as usize;
            if ia >= n || ib >= n {
                continue;
            }
            let pa = poses[ia];
            let pb = poses[ib];
            let (ae, an) = project_ray(pa, t.norm_a, s_global);
            let (be, bn) = project_ray(pb, t.norm_b, s_global);
            let re = be - ae;
            let rn = bn - an;
            let r = re.hypot(rn);
            let w = if r <= huber_delta_m || r == 0.0 {
                1.0
            } else {
                huber_delta_m / r
            };

            // Position accumulation (relative pull toward agreement)
            grad_e[ia] += w * (pa.e + re);
            grad_n[ia] += w * (pa.n + rn);
            sum_w_pos[ia] += w;
            grad_e[ib] += w * (pb.e - re);
            grad_n[ib] += w * (pb.n - rn);
            sum_w_pos[ib] += w;

            // Exact yaw Jacobian of project_ray: d(da_e, da_n)/d(yaw) = (+da_n, -da_e)
            let (da_e, da_n) = (ae - pa.e, an - pa.n);
            let (db_e, db_n) = (be - pb.e, bn - pb.n);
            let ja_e = da_n;
            let ja_n = -da_e;
            let jb_e = db_n;
            let jb_n = -db_e;
            let h_a = ja_e * ja_e + ja_n * ja_n;
            let h_b = jb_e * jb_e + jb_n * jb_n;
            if h_a > 1e-6 {
                grad_y[ia] += w * (ja_e * re + ja_n * rn);
                sum_w_yaw[ia] += w * h_a;
            }
            if h_b > 1e-6 {
                grad_y[ib] += w * (-(jb_e * re + jb_n * rn));
                sum_w_yaw[ib] += w * h_b;
            }

            // Shared global scale accumulation
            let (va_e, va_n) = (da_e / s_global.max(1e-3), da_n / s_global.max(1e-3));
            let (vb_e, vb_n) = (db_e / s_global.max(1e-3), db_n / s_global.max(1e-3));
            let de = vb_e - va_e;
            let dn = vb_n - va_n;
            let d2 = de * de + dn * dn;
            if d2 > 1e-6 {
                let target_de = pa.e - pb.e;
                let target_dn = pa.n - pb.n;
                scale_num += w * (de * target_de + dn * target_dn);
                scale_den += w * d2;
            }
        }

        let mut max_step = 0.0_f64;
        for i in 0..n {
            let wp = pos_prior_weight;
            let ne = (grad_e[i] + wp * priors[i].e) / (sum_w_pos[i] + wp).max(1e-9);
            let nn = (grad_n[i] + wp * priors[i].n) / (sum_w_pos[i] + wp).max(1e-9);
            let step = (ne - poses[i].e).hypot(nn - poses[i].n);
            max_step = max_step.max(step);
            poses[i].e = ne;
            poses[i].n = nn;

            let wy = yaw_prior_weight;
            let dy_prior = wrap_angle(priors[i].yaw_rad - poses[i].yaw_rad);
            let dy = (grad_y[i] + wy * dy_prior) / (sum_w_yaw[i] + wy).max(1e-9);
            poses[i].yaw_rad = wrap_angle(poses[i].yaw_rad + 0.5 * dy.clamp(-0.08, 0.08));
        }

        if scale_den > 1e-6 {
            let s_est = ((scale_num + 8.0) / (scale_den + 8.0)).clamp(0.88, 1.15);
            s_global = 0.7 * s_global + 0.3 * s_est;
        }
        if max_step < 1e-4 {
            break;
        }
    }

    let mut residuals: Vec<f64> = ties
        .iter()
        .filter_map(|t| {
            let pa = *poses.get(t.image_a.0 as usize)?;
            let pb = *poses.get(t.image_b.0 as usize)?;
            let (ae, an) = project_ray(pa, t.norm_a, s_global);
            let (be, bn) = project_ray(pb, t.norm_b, s_global);
            Some((be - ae).hypot(bn - an))
        })
        .collect();
    residuals.sort_by(|a, b| a.total_cmp(b));
    let med = if residuals.is_empty() {
        0.0
    } else {
        residuals[residuals.len() / 2]
    };
    let p90 = if residuals.is_empty() {
        0.0
    } else {
        residuals[(residuals.len() * 9) / 10]
    };

    SapGspResult {
        poses,
        global_scale: s_global,
        median_residual_m: med,
        p90_residual_m: p90,
        iterations: iters_done,
    }
}
