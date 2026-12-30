use serde::{Deserialize, Serialize};

/// Typed flat-arena index for an ingested frame.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, PartialOrd, Ord, Serialize, Deserialize)]
pub struct ImageId(pub u32);

/// Typed flat-arena index for a frame pair.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, PartialOrd, Ord, Serialize, Deserialize)]
pub struct PairId(pub u32);

/// Raw unsigned sensor digital number prior to radiometric calibration.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
pub struct RawSensorDn(pub u16);

/// Calibrated radiometric temperature in degrees Celsius.
#[derive(Debug, Clone, Copy, PartialEq, Serialize, Deserialize)]
pub struct Celsius(pub f32);

/// Calibrated surface reflectance.
#[derive(Debug, Clone, Copy, PartialEq, Serialize, Deserialize)]
pub struct Reflectance(pub f32);

/// Height above the WGS84 reference ellipsoid (meters).
/// Kept distinct from [`OrthometricM`] so geoid shifts are never implicit.
#[derive(Debug, Clone, Copy, PartialEq, Serialize, Deserialize)]
pub struct EllipsoidalM(pub f64);

/// Orthometric elevation above a named geoid (meters).
/// Kept distinct from [`EllipsoidalM`] so geoid shifts are never implicit.
#[derive(Debug, Clone, Copy, PartialEq, Serialize, Deserialize)]
pub struct OrthometricM(pub f64);

/// Relative (scale-ambiguous) monocular depth map.
/// Intentionally separate from `ElevationSource` per FeatherMap v17.3 §4.1.
#[derive(Debug, Clone)]
pub struct RelativeDepth {
    pub width: usize,
    pub height: usize,
    pub values: Vec<f32>,
}

/// WGS84 geographic coordinate with explicit ellipsoidal altitude.
#[derive(Debug, Clone, Copy, PartialEq, Serialize, Deserialize)]
pub struct Wgs84Coord {
    pub lat_deg: f64,
    pub lon_deg: f64,
    pub alt_ellip: EllipsoidalM,
}

/// Projected WGS84 UTM coordinate (meters).
#[derive(Debug, Clone, Copy, PartialEq, Serialize, Deserialize)]
pub struct UtmCoord {
    pub easting: f64,
    pub northing: f64,
    pub zone: u8,
    pub is_north: bool,
    pub epsg: u32,
}

/// Continuous pixel coordinate (origin at top-left pixel center).
#[derive(Debug, Clone, Copy, PartialEq, Serialize, Deserialize)]
pub struct PixelCoord {
    pub u: f64,
    pub v: f64,
}

/// Strict runtime mode per FeatherMap v17.3 §3.3.
/// Production must fail explicitly when a required oracle or capability is missing.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
pub enum RuntimeMode {
    Production,
    Test,
}

/// Per-pixel quality-control status written to `qc_status_u8.tif`.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[repr(u8)]
pub enum QcStatus {
    NoDataOutsideAoi = 0,
    DirectAccepted = 1,
    DirectReplacedClean = 2,
    ProvisionalLeastAffected = 3,
    EstimatedFill = 4,
}

/// Metadata record for a single frame in the flat [`ProjectArena`].
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct FrameMeta {
    pub id: ImageId,
    pub file_name: String,
    pub width: u32,
    pub height: u32,
    pub timestamp_utc: Option<String>,
    pub gps: Option<Wgs84Coord>,
    pub gimbal_yaw_deg: f64,
    pub gimbal_pitch_deg: f64,
    pub gimbal_roll_deg: f64,
    pub focal_length_mm: Option<f64>,
    pub camera_model: String,
    pub has_radiometric_decode: bool,
}

/// Flat `Vec`-backed project arena indexed by typed `u32` IDs.
#[derive(Debug, Default, Clone, Serialize, Deserialize)]
pub struct ProjectArena {
    pub frames: Vec<FrameMeta>,
}

impl ProjectArena {
    pub fn push_frame(&mut self, mut frame: FrameMeta) -> ImageId {
        let id = ImageId(self.frames.len() as u32);
        frame.id = id;
        self.frames.push(frame);
        id
    }

    pub fn get_frame(&self, id: ImageId) -> Option<&FrameMeta> {
        self.frames.get(id.0 as usize)
    }
}
