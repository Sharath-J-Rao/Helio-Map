use thiserror::Error;

/// Errors returned by pure-Rust core geometry, CRS, and selection operations.
#[derive(Debug, Error)]
pub enum OrthoError {
    #[error("coordinate outside valid WGS84 UTM domain: lat={lat}, lon={lon}")]
    InvalidUtmDomain { lat: f64, lon: f64 },

    #[error("vertical datum mismatch: expected {expected:?}, got {actual:?}")]
    VerticalDatumMismatch { expected: String, actual: String },

    #[error("invalid camera intrinsics: {0}")]
    InvalidIntrinsics(String),

    #[error("ray does not intersect elevation surface")]
    RayMiss,

    #[error("invalid grid dimensions: width={width}, height={height}")]
    InvalidGridDimensions { width: usize, height: usize },

    #[error("image ID out of bounds: {0}")]
    InvalidImageId(u32),

    #[error("empty project arena")]
    EmptyArena,
}
