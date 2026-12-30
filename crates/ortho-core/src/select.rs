use crate::types::{Celsius, ImageId, QcStatus};
use serde::{Deserialize, Serialize};

/// Resampling policy for scientific vs. continuous display rasters.
/// Phase 0A verified `Nearest` preserves exact M3T peaks (+0.000°C), while `Bilinear`
/// attenuated a real M3T peak by -3.039°C on a 0.5 px shift.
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
}

/// Single candidate observation for an output pixel.
#[derive(Debug, Clone, Copy, PartialEq)]
pub struct CandidateObservation {
    pub image_id: ImageId,
    pub value: Celsius,
    /// Distance in pixels from the frame's principal point (smaller = closer to nadir).
    pub radial_dist_px: f32,
    /// Placeholder contamination flag (`false` in baseline until Experimental ML is validated).
    pub contaminated: bool,
}

/// Winning observation plus full provenance for a pixel.
#[derive(Debug, Clone, Copy, PartialEq)]
pub struct SelectedPixel {
    pub value: Celsius,
    pub source_image: ImageId,
    pub qc_status: QcStatus,
    pub reason: SelectionReason,
}

/// Quality-aware observation selector.
/// Explicitly rejects unconditional max-hold compositing (v17.3 §4.4).
/// Prefers uncontaminated observations closest to nadir; if all candidates are flagged
/// contaminated, retains the least-off-nadir usable observation marked provisional.
pub fn select_observation(candidates: &[CandidateObservation]) -> Option<SelectedPixel> {
    let mut best_clean: Option<CandidateObservation> = None;
    let mut best_any: Option<CandidateObservation> = None;

    for &c in candidates {
        if !c.value.0.is_finite() {
            continue;
        }
        if best_any
            .map(|b| c.radial_dist_px < b.radial_dist_px)
            .unwrap_or(true)
        {
            best_any = Some(c);
        }
        if !c.contaminated
            && best_clean
                .map(|b| c.radial_dist_px < b.radial_dist_px)
                .unwrap_or(true)
        {
            best_clean = Some(c);
        }
    }

    if let Some(clean) = best_clean {
        return Some(SelectedPixel {
            value: clean.value,
            source_image: clean.image_id,
            qc_status: QcStatus::DirectAccepted,
            reason: SelectionReason::BestNadirCleanView,
        });
    }

    best_any.map(|fallback| SelectedPixel {
        value: fallback.value,
        source_image: fallback.image_id,
        qc_status: QcStatus::ProvisionalLeastAffected,
        reason: SelectionReason::LowerGlareFallback,
    })
}
