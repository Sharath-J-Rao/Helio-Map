//! Sensor I/O, automatic `files/` layout, DJI Thermal SDK oracle sidecar bridge,
//! defensible Float32 raster writing, quarantine reports, and deterministic run manifests.

pub mod dji_sdk_sidecar;
pub mod error;
pub mod flir_planck;
pub mod layout;
pub mod manifest;
pub mod quarantine;
pub mod raster_write;
pub mod sensor_registry;

pub use dji_sdk_sidecar::{decode_m3t_via_sdk, DecodedThermalFrame};
pub use error::SensorIoError;
pub use flir_planck::FlirCalibrationParams;
pub use layout::WorkspaceLayout;
pub use manifest::{RunManifest, SampleTransferSummary};
pub use quarantine::{QuarantineEntry, QuarantineReport};
pub use raster_write::{
    write_f32_tiff, write_u16_tiff, write_u32_tiff, write_u8_tiff, DualMosaicOutput,
    MosaicGridSpec, MEASURED_NODATA_F32,
};
pub use sensor_registry::{
    detect_sensor_profile, DecoderKind, SensorProfile, SensorVendor, SupportLevel, SENSOR_REGISTRY,
};
