//! Pure-Rust gauge-fixed 2D translation pose-graph solver with robust Huber loss
//! and independent checkpoint RMSE evaluation (v17.3 Stage 3C foundation).

use crate::types::{ControlPointRecord, ImageId};
use serde::{Deserialize, Serialize};

/// Relative translation measurement between two frames (`pose_b - pose_a ≈ (de, dn)`).
#[derive(Debug, Clone, Copy, PartialEq, Serialize, Deserialize)]
pub struct RelativeShiftEdge {
    pub a: ImageId,
    pub b: ImageId,
    pub de_m: f64,
    pub dn_m: f64,
    pub weight: f64,
}

/// Summary returned by [`solve_pose_graph_huber`].
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct PoseGraphResult {
    pub positions_en: Vec<(f64, f64)>,
    pub median_residual_m: f64,
    pub max_residual_m: f64,
    pub iterations: usize,
}

/// Solves a gauge-fixed (`anchor` held near its GPS prior) pose graph with
/// iteratively reweighted Huber least squares (pure Rust, zero external deps).
pub fn solve_pose_graph_huber(
    initial_en: &[(f64, f64)],
    edges: &[RelativeShiftEdge],
    anchor: ImageId,
    huber_delta_m: f64,
    max_iters: usize,
) -> PoseGraphResult {
    let n = initial_en.len();
    let mut pos = initial_en.to_vec();
    if n == 0 || edges.is_empty() {
        return PoseGraphResult {
            positions_en: pos,
            median_residual_m: 0.0,
            max_residual_m: 0.0,
            iterations: 0,
        };
    }
    let anchor_idx = (anchor.0 as usize).min(n - 1);
    let anchor_pos = initial_en[anchor_idx];
    let mut iters_done = 0_usize;

    for iter in 0..max_iters.max(1) {
        iters_done = iter + 1;
        let mut sum_e = vec![0.0_f64; n];
        let mut sum_n = vec![0.0_f64; n];
        let mut sum_w = vec![0.0_f64; n];
        let mut max_step = 0.0_f64;

        for edge in edges {
            let a = edge.a.0 as usize;
            let b = edge.b.0 as usize;
            if a >= n || b >= n || edge.weight <= 0.0 {
                continue;
            }
            let re = (pos[b].0 - pos[a].0) - edge.de_m;
            let rn = (pos[b].1 - pos[a].1) - edge.dn_m;
            let r = re.hypot(rn);
            let huber = if r <= huber_delta_m || r == 0.0 {
                1.0
            } else {
                huber_delta_m / r
            };
            let w = edge.weight * huber;
            sum_e[a] += w * (pos[b].0 - edge.de_m);
            sum_n[a] += w * (pos[b].1 - edge.dn_m);
            sum_w[a] += w;
            sum_e[b] += w * (pos[a].0 + edge.de_m);
            sum_n[b] += w * (pos[a].1 + edge.dn_m);
            sum_w[b] += w;
        }

        // Fix gauge freedom on the anchor node.
        sum_e[anchor_idx] += 1e6 * anchor_pos.0;
        sum_n[anchor_idx] += 1e6 * anchor_pos.1;
        sum_w[anchor_idx] += 1e6;

        for i in 0..n {
            if sum_w[i] > 0.0 {
                let ne = sum_e[i] / sum_w[i];
                let nn = sum_n[i] / sum_w[i];
                let step = (ne - pos[i].0).hypot(nn - pos[i].1);
                if step > max_step {
                    max_step = step;
                }
                pos[i] = (ne, nn);
            }
        }
        if max_step < 1e-6 {
            break;
        }
    }

    let mut residuals: Vec<f64> = edges
        .iter()
        .filter_map(|e| {
            let a = pos.get(e.a.0 as usize)?;
            let b = pos.get(e.b.0 as usize)?;
            Some(((b.0 - a.0) - e.de_m).hypot((b.1 - a.1) - e.dn_m))
        })
        .collect();
    residuals.sort_by(|x, y| x.total_cmp(y));
    let med = if residuals.is_empty() {
        0.0
    } else {
        residuals[residuals.len() / 2]
    };
    let max_r = residuals.last().copied().unwrap_or(0.0);

    PoseGraphResult {
        positions_en: pos,
        median_residual_m: med,
        max_residual_m: max_r,
        iterations: iters_done,
    }
}

/// Evaluates horizontal RMSE strictly on **withheld checkpoints** (`is_checkpoint == true`).
pub fn checkpoint_rmse_m(
    checkpoints: &[ControlPointRecord],
    measured_en: &[(f64, f64)],
) -> Option<f64> {
    let mut sum_sq = 0.0_f64;
    let mut count = 0_usize;
    for (cp, &(me, mn)) in checkpoints.iter().zip(measured_en.iter()) {
        if !cp.is_checkpoint {
            continue;
        }
        let de = me - cp.easting;
        let dn = mn - cp.northing;
        sum_sq += de * de + dn * dn;
        count += 1;
    }
    if count == 0 {
        return None;
    }
    Some((sum_sq / count as f64).sqrt())
}
