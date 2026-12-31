//! Pure-Rust core contracts, geometry, strip-first connectivity, solver, reflection
//! evidence, tiling, and QC selection for Helio Map (v17.3 architecture).
//! Contains zero ONNX, GDAL, PROJ, vendor SDK, or UI dependencies.

pub mod brown_conrady;
pub mod camera;
pub mod elevation;
pub mod error;
pub mod geoid;
pub mod raycast;
pub mod reflection;
pub mod sap_gsp;
pub mod select;
pub mod solver;
pub mod strip;
pub mod tiler;
pub mod traits;
pub mod triangulate;
pub mod types;

pub use brown_conrady::BrownConrady;
pub use camera::{auto_detect_utm_epsg, utm_to_wgs84, wgs84_to_utm, PinholeIntrinsics};
pub use elevation::{ElevationSample, ElevationSource, ExternalDem, FlatPlane, VerticalDatum};
pub use error::OrthoError;
pub use geoid::GeoidGrid;
pub use raycast::{
    compute_footprint_bbox, project_ground_to_pixel, project_pixel_to_ground,
    project_pixel_to_ground_distorted, rotate_cam_to_enu, rotate_enu_to_cam, undistort_normalized,
    FootprintBbox, FramePose,
};
pub use reflection::{estimate_sun_position, evaluate_reflection_evidence, SunPosition};
pub use sap_gsp::{solve_sap_gsp_3dof, Pose3Dof, SapGspResult, TieConstraint};
pub use select::{
    count_independent_views, select_observation, CandidateObservation, QualityScore,
    ResamplingPolicy, SelectedPixel, SelectionReason,
};
pub use solver::{checkpoint_rmse_m, solve_pose_graph_huber, PoseGraphResult, RelativeShiftEdge};
pub use strip::{build_strip_edges, connected_components, OverlapEdge};
pub use tiler::{build_tile_grid, TileRect};
pub use traits::{FeatureMatcher, PixelProjector, SensorDecoder};
pub use triangulate::{triangulate_two_rays, TriangulatedPoint};
pub use types::{
    CalibrationRecord, Celsius, ContaminationClass, ControlPointRecord, EllipsoidalM, FrameMeta,
    GroundElevationM, ImageId, Kelvin, MetricDepthM, OrthometricM, PairId, PairRecord, PixelCoord,
    PixelProvenance, ProjectArena, QcStatus, RawSensorDn, Reflectance, ReflectionEvidence,
    RelativeDepth, RuntimeMode, TiePointId, TiePointRecord, TrackId, TrackRecord, UtmCoord,
    Wgs84Coord,
};
