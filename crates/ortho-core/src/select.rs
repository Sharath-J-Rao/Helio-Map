use crate::types::{Celsius, ContaminationClass, ImageId, QcStatus};
use serde::{Deserialize, Serialize};

/// Resampling policy for scientific vs. continuous display rasters.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
pub enum ResamplingPolicy {
    Nearest,
    BilinearDisplayOnly,
}

/// Versioned reason code stored in `selection_reason_u8.tif`.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[repr(u8)]
pub enum SelectionReason {
    NoCoverage = 0,
    BestNadirCleanView = 1,
    LowerGlareFallback = 2,
    EstimatedLocalFill = 3,
    SingleViewAnomalyReview = 4,
}

/// Decomposed view-quality score storing every component (never just a total).
/// Temperature is intentionally NOT an input to prevent hot-spot bias.
#[derive(Debug, Clone, Copy, PartialEq, Serialize, Deserialize)]
pub struct QualityScore {
    pub view_angle_penalty: f32,
    pub distance_penalty: f32,
    pub sharpness_bonus: f32,
    pub registration_error_penalty: f32,
    pub calibration_validity_penalty: f32,
    pub contamination_penalty: f32,
    pub time_separation_penalty: f32,
}

impl QualityScore {
    /// Lower total score is better.
    pub fn total(&self) -> f32 {
        self.view_angle_penalty
            + self.distance_penalty
            + self.registration_error_penalty
            + self.calibration_validity_penalty
            + self.contamination_penalty
            + self.time_separation_penalty
            - self.sharpness_bonus
    }
}

/// Single candidate observation for an output pixel.
#[derive(Debug, Clone, Copy, PartialEq)]
pub struct CandidateObservation {
    pub image_id: ImageId,
    pub value: Celsius,
    /// Distance in pixels from the frame's principal point (smaller = closer to nadir).
    pub radial_dist_px: f32,
    /// Contamination flag from geometry/ML evidence (`false` when detection was not run).
    pub contaminated: bool,
    pub contamination_class: ContaminationClass,
    pub reflection_probability: f32,
    pub score: Option<QualityScore>,
}

/// Winning observation plus full provenance for a pixel.
#[derive(Debug, Clone, Copy, PartialEq)]
pub struct SelectedPixel {
    pub value: Celsius,
    pub source_image: ImageId,
    pub qc_status: QcStatus,
    pub reason: SelectionReason,
    pub contamination_class: ContaminationClass,
    pub reflection_probability: f32,
    pub score: QualityScore,
}

fn default_score(c: &CandidateObservation) -> QualityScore {
    c.score.unwrap_or(QualityScore {
        view_angle_penalty: c.radial_dist_px,
        distance_penalty: 0.0,
        sharpness_bonus: 0.0,
        registration_error_penalty: 0.0,
        calibration_validity_penalty: 0.0,
        contamination_penalty: if c.contaminated { 1_000.0 } else { 0.0 },
        time_separation_penalty: 0.0,
    })
}

/// Counts independent observations whose camera positions differ by at least `min_sep_m`.
pub fn count_independent_views(positions_en: &[(f64, f64)], min_sep_m: f64) -> u16 {
    let mut kept: Vec<(f64, f64)> = Vec::new();
    for &(e, n) in positions_en {
        if kept
            .iter()
            .all(|&(ke, kn)| (e - ke).hypot(n - kn) >= min_sep_m)
        {
            kept.push((e, n));
        }
    }
    kept.len().min(u16::MAX as usize) as u16
}

/// Quality-aware observation selector per v17.3 Stage 2B.
/// 1. Clean direct observation ranked by decomposed view quality (never temperature).
/// 2. If only one valid view exists, keep it and mark `NeedsReviewSingleView`.
/// 3. If all candidates are contaminated, keep least-affected marked `ProvisionalLeastAffected`.
pub fn select_observation(candidates: &[CandidateObservation]) -> Option<SelectedPixel> {
    let valid_count = candidates.iter().filter(|c| c.value.0.is_finite()).count();
    let mut best_clean: Option<(CandidateObservation, QualityScore)> = None;
    let mut best_any: Option<(CandidateObservation, QualityScore)> = None;

    for &c in candidates {
        if !c.value.0.is_finite() {
            continue;
        }
        let sc = default_score(&c);
        if best_any
            .map(|(_, bs)| sc.total() < bs.total())
            .unwrap_or(true)
        {
            best_any = Some((c, sc));
        }
        if !c.contaminated
            && best_clean
                .map(|(_, bs)| sc.total() < bs.total())
                .unwrap_or(true)
        {
            best_clean = Some((c, sc));
        }
    }

    if let Some((clean, score)) = best_clean {
        let (qc_status, reason) = if valid_count == 1 {
            (
                QcStatus::NeedsReviewSingleView,
                SelectionReason::SingleViewAnomalyReview,
            )
        } else {
            (
                QcStatus::DirectAccepted,
                SelectionReason::BestNadirCleanView,
            )
        };
        return Some(SelectedPixel {
            value: clean.value,
            source_image: clean.image_id,
            qc_status,
            reason,
            contamination_class: clean.contamination_class,
            reflection_probability: clean.reflection_probability,
            score,
        });
    }

    best_any.map(|(fallback, score)| SelectedPixel {
        value: fallback.value,
        source_image: fallback.image_id,
        qc_status: QcStatus::ProvisionalLeastAffected,
        reason: SelectionReason::LowerGlareFallback,
        contamination_class: fallback.contamination_class,
        reflection_probability: fallback.reflection_probability,
        score,
    })
}
