//! Explicit geoid grid abstraction (`EllipsoidalM` <-> `OrthometricM`).
//! Never substitutes a constant offset as EGM96 — requires a real grid file or returns an error.

use crate::elevation::VerticalDatum;
use crate::error::OrthoError;
use crate::types::{EllipsoidalM, OrthometricM};
use serde::{Deserialize, Serialize};

/// Regular lat/lon geoid undulation grid (`N` in meters, where `H_ortho = h_ellip - N`).
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct GeoidGrid {
    pub grid_id: String,
    pub lat_min_deg: f64,
    pub lat_max_deg: f64,
    pub lon_min_deg: f64,
    pub lon_max_deg: f64,
    pub width: usize,
    pub height: usize,
    /// Undulation values `N(lat, lon)` stored north-to-south, west-to-east.
    pub undulation_m: Vec<f32>,
}

impl GeoidGrid {
    #[allow(clippy::too_many_arguments)]
    pub fn new(
        grid_id: impl Into<String>,
        lat_min_deg: f64,
        lat_max_deg: f64,
        lon_min_deg: f64,
        lon_max_deg: f64,
        width: usize,
        height: usize,
        undulation_m: Vec<f32>,
    ) -> Result<Self, OrthoError> {
        let expected_len = width.checked_mul(height);
        let id = grid_id.into();
        if width < 2
            || height < 2
            || expected_len != Some(undulation_m.len())
            || !lat_min_deg.is_finite()
            || !lat_max_deg.is_finite()
            || !lon_min_deg.is_finite()
            || !lon_max_deg.is_finite()
            || lat_min_deg < -90.0
            || lat_max_deg > 90.0
            || lon_min_deg < -180.0
            || lon_max_deg > 180.0
            || lat_max_deg <= lat_min_deg
            || lon_max_deg <= lon_min_deg
            || id.trim().is_empty()
        {
            return Err(OrthoError::InvalidGridDimensions { width, height });
        }
        Ok(Self {
            grid_id: id,
            lat_min_deg,
            lat_max_deg,
            lon_min_deg,
            lon_max_deg,
            width,
            height,
            undulation_m,
        })
    }

    pub fn vertical_datum(&self) -> VerticalDatum {
        VerticalDatum::OrthometricEgm96 {
            grid_id: self.grid_id.clone(),
        }
    }

    /// Bilinear lookup of geoid undulation `N` at `(lat_deg, lon_deg)`.
    pub fn sample_undulation_m(&self, lat_deg: f64, lon_deg: f64) -> Option<f64> {
        if !lat_deg.is_finite()
            || !lon_deg.is_finite()
            || lat_deg < self.lat_min_deg
            || lat_deg > self.lat_max_deg
            || lon_deg < self.lon_min_deg
            || lon_deg > self.lon_max_deg
        {
            return None;
        }
        let fx = (lon_deg - self.lon_min_deg) / (self.lon_max_deg - self.lon_min_deg)
            * (self.width - 1) as f64;
        let fy = (self.lat_max_deg - lat_deg) / (self.lat_max_deg - self.lat_min_deg)
            * (self.height - 1) as f64;
        let x0 = (fx.floor() as usize).min(self.width - 2);
        let y0 = (fy.floor() as usize).min(self.height - 2);
        let dx = fx - x0 as f64;
        let dy = fy - y0 as f64;
        let get = |x: usize, y: usize| -> Option<f64> {
            let v = *self.undulation_m.get(y * self.width + x)?;
            if v.is_finite() {
                Some(f64::from(v))
            } else {
                None
            }
        };
        let top = get(x0, y0)? * (1.0 - dx) + get(x0 + 1, y0)? * dx;
        let bot = get(x0, y0 + 1)? * (1.0 - dx) + get(x0 + 1, y0 + 1)? * dx;
        Some(top * (1.0 - dy) + bot * dy)
    }

    /// Converts WGS84 ellipsoidal height to orthometric height (`H = h - N`).
    pub fn ellipsoidal_to_orthometric(
        &self,
        lat_deg: f64,
        lon_deg: f64,
        h: EllipsoidalM,
    ) -> Option<OrthometricM> {
        let n = self.sample_undulation_m(lat_deg, lon_deg)?;
        Some(OrthometricM(h.0 - n))
    }

    /// Converts orthometric height back to WGS84 ellipsoidal height (`h = H + N`).
    pub fn orthometric_to_ellipsoidal(
        &self,
        lat_deg: f64,
        lon_deg: f64,
        h: OrthometricM,
    ) -> Option<EllipsoidalM> {
        let n = self.sample_undulation_m(lat_deg, lon_deg)?;
        Some(EllipsoidalM(h.0 + n))
    }
}
