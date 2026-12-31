use crate::error::OrthoError;
use serde::{Deserialize, Serialize};

/// Explicit vertical datum tag. Never substitute an approximate offset as EGM96.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub enum VerticalDatum {
    LocalArbitrary,
    EllipsoidalWgs84,
    OrthometricEgm96 { grid_id: String },
}

/// Metric elevation surface suitable for ray-ground intersection.
/// `RelativeDepth` intentionally does NOT implement this trait.
pub trait ElevationSource: Send + Sync {
    fn vertical_datum(&self) -> &VerticalDatum;
    fn sample_elevation(&self, easting: f64, northing: f64) -> Option<f64>;
}

/// Constant-elevation planar ground surface (baseline vertical-slice default).
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct FlatPlane {
    pub elevation_m: f64,
    pub datum: VerticalDatum,
}

impl FlatPlane {
    pub fn new(elevation_m: f64, datum: VerticalDatum) -> Self {
        Self { elevation_m, datum }
    }
}

impl ElevationSource for FlatPlane {
    fn vertical_datum(&self) -> &VerticalDatum {
        &self.datum
    }

    fn sample_elevation(&self, _easting: f64, _northing: f64) -> Option<f64> {
        Some(self.elevation_m)
    }
}

/// Regular-grid external DEM/DSM with bilinear interpolation.
#[derive(Debug, Clone)]
pub struct ExternalDem {
    pub origin_easting: f64,
    pub origin_northing: f64,
    pub pixel_size_x: f64,
    pub pixel_size_y: f64,
    pub width: usize,
    pub height: usize,
    pub nodata: f32,
    pub values: Vec<f32>,
    pub datum: VerticalDatum,
}

impl ExternalDem {
    #[allow(clippy::too_many_arguments)]
    pub fn new(
        origin_easting: f64,
        origin_northing: f64,
        pixel_size_x: f64,
        pixel_size_y: f64,
        width: usize,
        height: usize,
        nodata: f32,
        values: Vec<f32>,
        datum: VerticalDatum,
    ) -> Result<Self, OrthoError> {
        if width == 0
            || height == 0
            || values.len() != width.saturating_mul(height)
            || !pixel_size_x.is_finite()
            || !pixel_size_y.is_finite()
            || pixel_size_x <= 0.0
            || pixel_size_y <= 0.0
        {
            return Err(OrthoError::InvalidGridDimensions { width, height });
        }
        Ok(Self {
            origin_easting,
            origin_northing,
            pixel_size_x,
            pixel_size_y,
            width,
            height,
            nodata,
            values,
            datum,
        })
    }

    fn get(&self, x: usize, y: usize) -> Option<f64> {
        let v = *self
            .values
            .get(y.checked_mul(self.width)?.checked_add(x)?)?;
        if !v.is_finite() || (v - self.nodata).abs() < 1e-6 {
            return None;
        }
        Some(f64::from(v))
    }
}

impl ElevationSource for ExternalDem {
    fn vertical_datum(&self) -> &VerticalDatum {
        &self.datum
    }

    fn sample_elevation(&self, easting: f64, northing: f64) -> Option<f64> {
        let fx = (easting - self.origin_easting) / self.pixel_size_x;
        let fy = (self.origin_northing - northing) / self.pixel_size_y;
        if fx < 0.0 || fy < 0.0 {
            return None;
        }
        let x0 = fx.floor() as usize;
        let y0 = fy.floor() as usize;
        if x0 + 1 >= self.width || y0 + 1 >= self.height {
            return self.get(x0, y0);
        }
        let dx = fx - x0 as f64;
        let dy = fy - y0 as f64;
        let v00 = self.get(x0, y0)?;
        let v10 = self.get(x0 + 1, y0)?;
        let v01 = self.get(x0, y0 + 1)?;
        let v11 = self.get(x0 + 1, y0 + 1)?;
        let top = v00 * (1.0 - dx) + v10 * dx;
        let bot = v01 * (1.0 - dx) + v11 * dx;
        Some(top * (1.0 - dy) + bot * dy)
    }
}
