//! Pure-Rust core contracts, geometry, strip-first connectivity, and QC selection
//! for FeatherMap v17.3. Contains zero ONNX, GDAL, PROJ, vendor SDK, or UI deps.

pub mod camera;
pub mod elevation;
pub mod error;
pub mod raycast;
pub mod select;
pub mod strip;
pub mod types;

pub use camera::{auto_detect_utm_epsg, utm_to_wgs84, wgs84_to_utm, PinholeIntrinsics};
pub use elevation::{ElevationSource, ExternalDem, FlatPlane, VerticalDatum};
pub use error::OrthoError;
pub use raycast::{compute_footprint_bbox, project_pixel_to_ground, FootprintBbox, FramePose};
pub use select::{
    select_observation, CandidateObservation, ResamplingPolicy, SelectedPixel, SelectionReason,
};
pub use strip::{build_strip_edges, connected_components, OverlapEdge};
pub use types::{
    Celsius, EllipsoidalM, FrameMeta, ImageId, OrthometricM, PairId, PixelCoord, ProjectArena,
    QcStatus, RawSensorDn, Reflectance, RelativeDepth, RuntimeMode, UtmCoord, Wgs84Coord,
};
