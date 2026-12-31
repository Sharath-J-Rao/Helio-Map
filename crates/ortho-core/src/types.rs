use serde::{Deserialize, Serialize};

/// Typed flat-arena index for an ingested frame.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, PartialOrd, Ord, Serialize, Deserialize)]
pub struct ImageId(pub u32);

/// Typed flat-arena index for a frame pair.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, PartialOrd, Ord, Serialize, Deserialize)]
pub struct PairId(pub u32);

/// Typed flat-arena index for a tie-point observation.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, PartialOrd, Ord, Serialize, Deserialize)]
pub struct TiePointId(pub u32);

/// Typed flat-arena index for a multi-view feature track.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, PartialOrd, Ord, Serialize, Deserialize)]
pub struct TrackId(pub u32);

/// Raw unsigned sensor digital number prior to radiometric calibration.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
pub struct RawSensorDn(pub u16);

/// Calibrated radiometric temperature in degrees Celsius.
#[derive(Debug, Clone, Copy, PartialEq, Serialize, Deserialize)]
pub struct Celsius(pub f32);

/// Calibrated thermodynamic temperature in Kelvin.
#[derive(Debug, Clone, Copy, PartialEq, Serialize, Deserialize)]
pub struct Kelvin(pub f32);

impl Celsius {
    pub fn to_kelvin(self) -> Kelvin {
        Kelvin(self.0 + 273.15)
    }
}

impl Kelvin {
    pub fn to_celsius(self) -> Celsius {
        Celsius(self.0 - 273.15)
    }
}

/// Calibrated surface reflectance.
#[derive(Debug, Clone, Copy, PartialEq, Serialize, Deserialize)]
pub struct Reflectance(pub f32);

/// Height above the WGS84 reference ellipsoid (meters).
#[derive(Debug, Clone, Copy, PartialEq, Serialize, Deserialize)]
pub struct EllipsoidalM(pub f64);

/// Orthometric elevation above a named geoid (meters).
#[derive(Debug, Clone, Copy, PartialEq, Serialize, Deserialize)]
pub struct OrthometricM(pub f64);

/// Metric camera-to-surface depth (meters).
#[derive(Debug, Clone, Copy, PartialEq, Serialize, Deserialize)]
pub struct MetricDepthM(pub f64);

/// Metric ground elevation in project vertical frame (meters).
#[derive(Debug, Clone, Copy, PartialEq, Serialize, Deserialize)]
pub struct GroundElevationM(pub f64);

/// Relative (scale-ambiguous) monocular depth map.
/// Intentionally separate from `ElevationSource` per v17.3 §4.1.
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

/// Strict runtime mode per v17.3 §3.3.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
pub enum RuntimeMode {
    Preview,
    Production,
    Experimental,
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
    NeedsReviewSingleView = 5,
}

/// Versioned contamination classes for `contamination_mask_u8.tif` (v17.3 Stage 2D).
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[repr(u8)]
pub enum ContaminationClass {
    Clean = 0,
    SolarGlare = 1,
    EnvironmentalReflection = 2,
    DroneReflection = 3,
    Shadow = 4,
    AdjacentPanelReflection = 5,
    SensorArtefact = 6,
    Unknown = 7,
}

/// Evidence returned by geometry or ML reflection detectors (never paints temperatures out).
#[derive(Debug, Clone, Copy, PartialEq, Serialize, Deserialize)]
pub struct ReflectionEvidence {
    pub probability: f32,
    pub class: ContaminationClass,
    pub detector_version: u16,
}

/// Explicit radiometric calibration settings recorded per run.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct CalibrationRecord {
    pub emissivity: f64,
    pub reflected_temp_c: f64,
    pub ambient_temp_c: Option<f64>,
    pub humidity_pct: f64,
    pub distance_m: f64,
    pub sdk_version: String,
    pub defaulted_fields: Vec<String>,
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

/// Pair record stored in flat arena.
#[derive(Debug, Clone, Copy, PartialEq, Serialize, Deserialize)]
pub struct PairRecord {
    pub id: PairId,
    pub a: ImageId,
    pub b: ImageId,
    pub inlier_count: u32,
    pub inlier_ratio: f32,
    pub median_residual_m: f32,
    pub accepted: bool,
}

/// Two-view tie-point record stored in flat arena.
#[derive(Debug, Clone, Copy, PartialEq, Serialize, Deserialize)]
pub struct TiePointRecord {
    pub id: TiePointId,
    pub image_a: ImageId,
    pub image_b: ImageId,
    pub px_a: PixelCoord,
    pub px_b: PixelCoord,
    pub track_id: Option<TrackId>,
}

/// Multi-view 3D track record stored in flat arena.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct TrackRecord {
    pub id: TrackId,
    pub world_e: f64,
    pub world_n: f64,
    pub world_z: GroundElevationM,
    pub observations: Vec<(ImageId, PixelCoord)>,
}

/// Surveyed ground control point or independent withheld checkpoint.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ControlPointRecord {
    pub name: String,
    pub easting: f64,
    pub northing: f64,
    pub elevation: GroundElevationM,
    pub is_checkpoint: bool,
}

/// Provenance record attached to a single output pixel.
#[derive(Debug, Clone, Copy, PartialEq, Serialize, Deserialize)]
pub struct PixelProvenance {
    pub source_image: ImageId,
    pub qc_status: QcStatus,
    pub contamination: ContaminationClass,
    pub reflection_prob: f32,
    pub coverage_count: u16,
    pub independent_views: u16,
}

/// Flat `Vec`-backed project arena indexed by typed `u32` IDs with checked lookup.
#[derive(Debug, Default, Clone, Serialize, Deserialize)]
pub struct ProjectArena {
    pub frames: Vec<FrameMeta>,
    pub pairs: Vec<PairRecord>,
    pub tie_points: Vec<TiePointRecord>,
    pub tracks: Vec<TrackRecord>,
    pub control_points: Vec<ControlPointRecord>,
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

    pub fn push_pair(&mut self, mut pair: PairRecord) -> PairId {
        let id = PairId(self.pairs.len() as u32);
        pair.id = id;
        self.pairs.push(pair);
        id
    }

    pub fn get_pair(&self, id: PairId) -> Option<&PairRecord> {
        self.pairs.get(id.0 as usize)
    }

    pub fn push_tie_point(&mut self, mut tp: TiePointRecord) -> TiePointId {
        let id = TiePointId(self.tie_points.len() as u32);
        tp.id = id;
        self.tie_points.push(tp);
        id
    }

    pub fn get_tie_point(&self, id: TiePointId) -> Option<&TiePointRecord> {
        self.tie_points.get(id.0 as usize)
    }

    pub fn push_track(&mut self, mut tr: TrackRecord) -> TrackId {
        let id = TrackId(self.tracks.len() as u32);
        tr.id = id;
        self.tracks.push(tr);
        id
    }

    pub fn get_track(&self, id: TrackId) -> Option<&TrackRecord> {
        self.tracks.get(id.0 as usize)
    }
}
