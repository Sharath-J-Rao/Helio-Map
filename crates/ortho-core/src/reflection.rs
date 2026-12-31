//! Geometry-based solar reflection & multi-view consistency evidence (v17.3 Stage 4).
//! Produces probability/class evidence ONLY — never paints temperatures out.

use crate::types::{ContaminationClass, ReflectionEvidence};
use serde::{Deserialize, Serialize};

/// Solar direction in local ENU horizontal coordinates.
#[derive(Debug, Clone, Copy, PartialEq, Serialize, Deserialize)]
pub struct SunPosition {
    /// Elevation above horizon (degrees, positive = daytime).
    pub elevation_deg: f64,
    /// Azimuth clockwise from North (degrees, 90 = East, 180 = South, 270 = West).
    pub azimuth_deg: f64,
}

/// Approximate NOAA solar position from latitude, longitude, day-of-year (1..=366),
/// and fractional UTC hour (`0.0..24.0`). Returns `None` for invalid inputs.
pub fn estimate_sun_position(
    lat_deg: f64,
    lon_deg: f64,
    day_of_year: u16,
    utc_hour: f64,
) -> Option<SunPosition> {
    if !(-90.0..=90.0).contains(&lat_deg)
        || !(-180.0..=180.0).contains(&lon_deg)
        || !(1..=366).contains(&day_of_year)
        || !utc_hour.is_finite()
    {
        return None;
    }
    let gamma = 2.0 * std::f64::consts::PI / 365.0
        * (f64::from(day_of_year) - 1.0 + (utc_hour - 12.0) / 24.0);
    let eqtime = 229.18
        * (0.000_075 + 0.001_868 * gamma.cos()
            - 0.032_077 * gamma.sin()
            - 0.014_615 * (2.0 * gamma).cos()
            - 0.040_849 * (2.0 * gamma).sin());
    let decl = 0.006_918 - 0.399_912 * gamma.cos() + 0.070_257 * gamma.sin()
        - 0.006_758 * (2.0 * gamma).cos()
        + 0.000_907 * (2.0 * gamma).sin()
        - 0.002_697 * (3.0 * gamma).cos()
        + 0.001_48 * (3.0 * gamma).sin();
    let time_offset = eqtime + 4.0 * lon_deg;
    let tst = (utc_hour * 60.0 + time_offset).rem_euclid(1440.0);
    let ha = (tst / 4.0 - 180.0).to_radians();
    let lat = lat_deg.to_radians();

    let cos_zen = (lat.sin() * decl.sin() + lat.cos() * decl.cos() * ha.cos()).clamp(-1.0, 1.0);
    let zen = cos_zen.acos();
    let elev_deg = 90.0 - zen.to_degrees();

    let sin_zen = zen.sin().max(1e-6);
    let cos_az =
        ((decl.sin() - lat.sin() * cos_zen) / (lat.cos().max(1e-6) * sin_zen)).clamp(-1.0, 1.0);
    let mut az_deg = cos_az.acos().to_degrees();
    if ha > 0.0 {
        az_deg = 360.0 - az_deg;
    }
    Some(SunPosition {
        elevation_deg: elev_deg,
        azimuth_deg: az_deg,
    })
}

/// Evaluates whether a specular glare / reflection is geometrically plausible given
/// the dot product between the reflected view ray and the solar vector, plus multi-view
/// apparent movement (a real defect stays fixed on the panel; a reflection moves).
pub fn evaluate_reflection_evidence(
    reflected_dot_sun: f32,
    view_movement_m: f32,
    min_defect_shift_m: f32,
) -> ReflectionEvidence {
    let glare_score = ((reflected_dot_sun - 0.90) / 0.10).clamp(0.0, 1.0);
    let moves_like_reflection = view_movement_m > min_defect_shift_m;

    if glare_score > 0.5 && moves_like_reflection {
        ReflectionEvidence {
            probability: (0.6 + 0.4 * glare_score).min(1.0),
            class: ContaminationClass::SolarGlare,
            detector_version: 1,
        }
    } else if glare_score > 0.5 {
        ReflectionEvidence {
            probability: 0.45 * glare_score,
            class: ContaminationClass::SolarGlare,
            detector_version: 1,
        }
    } else if moves_like_reflection {
        ReflectionEvidence {
            probability: 0.55,
            class: ContaminationClass::EnvironmentalReflection,
            detector_version: 1,
        }
    } else {
        ReflectionEvidence {
            probability: 0.0,
            class: ContaminationClass::Clean,
            detector_version: 1,
        }
    }
}
