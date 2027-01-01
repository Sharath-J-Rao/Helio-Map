use crate::error::OrthoError;
use serde::{Deserialize, Serialize};

/// Explicit vertical datum tag. Never substitute an approximate offset as EGM96.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub enum VerticalDatum {
    LocalArbitrary,
    EllipsoidalWgs84,
    OrthometricEgm96 { grid_id: String },
}

/// Typed elevation lookup outcome per v17.3 Stage 1B (replaces ambiguous `Option<f64>`).
#[derive(Debug, Clone, Copy, PartialEq)]
pub enum ElevationSample {
    Valid(f64),
    Invalid,
    UnsupportedDatum,
    OutOfBounds,
}

impl ElevationSample {
    pub fn as_valid(self) -> Option<f64> {
        match self {
            ElevationSample::Valid(z) => Some(z),
            _ => None,
        }
    }
}

/// Metric elevation surface suitable for ray-ground intersection.
/// `RelativeDepth` intentionally does NOT implement this trait.
pub trait ElevationSource: Send + Sync {
    fn vertical_datum(&self) -> &VerticalDatum;
    fn query_elevation(&self, easting: f64, northing: f64) -> ElevationSample;

    fn sample_elevation(&self, easting: f64, northing: f64) -> Option<f64> {
        self.query_elevation(easting, northing).as_valid()
    }
}

/// Constant-elevation planar ground surface.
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

    fn query_elevation(&self, easting: f64, northing: f64) -> ElevationSample {
        if !easting.is_finite() || !northing.is_finite() || !self.elevation_m.is_finite() {
            return ElevationSample::Invalid;
        }
        ElevationSample::Valid(self.elevation_m)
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
        let expected_len = width.checked_mul(height);
        if width == 0
            || height == 0
            || expected_len != Some(values.len())
            || !origin_easting.is_finite()
            || !origin_northing.is_finite()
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

    fn get_typed(&self, x: usize, y: usize) -> ElevationSample {
        if x >= self.width || y >= self.height {
            return ElevationSample::OutOfBounds;
        }
        let Some(v) = self
            .values
            .get(y.saturating_mul(self.width).saturating_add(x))
            .copied()
        else {
            return ElevationSample::OutOfBounds;
        };
        if !v.is_finite() || (v - self.nodata).abs() < 1e-6 {
            return ElevationSample::Invalid;
        }
        ElevationSample::Valid(f64::from(v))
    }
}

impl ElevationSource for ExternalDem {
    fn vertical_datum(&self) -> &VerticalDatum {
        &self.datum
    }

    fn query_elevation(&self, easting: f64, northing: f64) -> ElevationSample {
        if !easting.is_finite() || !northing.is_finite() {
            return ElevationSample::Invalid;
        }
        let fx = (easting - self.origin_easting) / self.pixel_size_x;
        let fy = (self.origin_northing - northing) / self.pixel_size_y;
        if fx < 0.0 || fy < 0.0 || fx >= self.width as f64 || fy >= self.height as f64 {
            return ElevationSample::OutOfBounds;
        }
        let x0 = fx.floor() as usize;
        let y0 = fy.floor() as usize;
        if x0 + 1 >= self.width || y0 + 1 >= self.height {
            return self.get_typed(x0, y0);
        }
        let dx = fx - x0 as f64;
        let dy = fy - y0 as f64;
        let (v00, v10, v01, v11) = match (
            self.get_typed(x0, y0),
            self.get_typed(x0 + 1, y0),
            self.get_typed(x0, y0 + 1),
            self.get_typed(x0 + 1, y0 + 1),
        ) {
            (
                ElevationSample::Valid(a),
                ElevationSample::Valid(b),
                ElevationSample::Valid(c),
                ElevationSample::Valid(d),
            ) => (a, b, c, d),
            _ => return ElevationSample::Invalid,
        };
        let top = v00 * (1.0 - dx) + v10 * dx;
        let bot = v01 * (1.0 - dx) + v11 * dx;
        ElevationSample::Valid(top * (1.0 - dy) + bot * dy)
    }
}
