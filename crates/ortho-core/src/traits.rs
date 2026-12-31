//! Explicit architecture boundaries (traits) for matching, decoding, solving, and output.
//! Implementations live outside `ortho-core` (`sensor-io`, `ort-matcher`, sidecars).

use crate::error::OrthoError;
use crate::types::{ImageId, PairRecord, PixelCoord, TiePointRecord};

/// Boundary for any feature matcher backend (classical or ONNX learned).
pub trait FeatureMatcher: Send + Sync {
    fn backend_name(&self) -> &'static str;
    fn match_pair(
        &self,
        a: ImageId,
        b: ImageId,
    ) -> Result<(PairRecord, Vec<TiePointRecord>), OrthoError>;
}

/// Boundary for any calibrated radiometric frame decoder (DJI SDK, FLIR Planck, etc.).
pub trait SensorDecoder: Send + Sync {
    fn decoder_name(&self) -> &'static str;
    fn decode_celsius(&self, image_id: ImageId) -> Result<(usize, usize, Vec<f32>), OrthoError>;
}

/// Boundary for a single-pixel calibration/coordinate lookup.
pub trait PixelProjector: Send + Sync {
    fn project(&self, e: f64, n: f64, z: f64) -> Option<PixelCoord>;
}
