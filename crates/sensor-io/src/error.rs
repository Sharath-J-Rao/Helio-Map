use std::path::PathBuf;
use thiserror::Error;

/// Errors returned by I/O, sidecar oracle invocations, and raster serialization.
#[derive(Debug, Error)]
pub enum SensorIoError {
    #[error("I/O error: {0}")]
    Io(#[from] std::io::Error),

    #[error("TIFF encoding error: {0}")]
    Tiff(#[from] tiff::TiffError),

    #[error("JSON serialization error: {0}")]
    Json(#[from] serde_json::Error),

    #[error("DJI Thermal SDK oracle missing at {path:?} (Production mode refuses fallback)")]
    MissingDjiSdk { path: PathBuf },

    #[error("DJI Thermal SDK failed on {frame:?} with exit code {code:?}: {stderr}")]
    DjiSdkFailed {
        frame: PathBuf,
        code: Option<i32>,
        stderr: String,
    },

    #[error("decoded frame size mismatch for {frame:?}: expected {expected} bytes, got {actual}")]
    DecodedSizeMismatch {
        frame: PathBuf,
        expected: usize,
        actual: usize,
    },

    #[error("GDAL COG packaging failed: {0}")]
    CogPackagingFailed(String),

    #[error("invalid raster buffer length: expected {expected}, got {actual}")]
    BufferLengthMismatch { expected: usize, actual: usize },

    #[error("missing required FLIR calibration parameter: {0}")]
    MissingCalibrationParam(&'static str),

    #[error("invalid FLIR calibration parameter {name}: {value}")]
    InvalidCalibrationParam { name: &'static str, value: f64 },

    #[error("unsupported sensor profile: make={make}, model={model}")]
    UnsupportedSensor { make: String, model: String },
}
