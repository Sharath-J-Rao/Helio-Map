use crate::error::SensorIoError;
use ortho_core::{ResamplingPolicy, RuntimeMode};
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};
use std::fs;
use std::path::Path;

/// Sample-transfer integrity metrics (`0.00°C` proves exact transfer, NOT sensor accuracy).
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct SampleTransferSummary {
    pub measured_valid_pixels: usize,
    pub continuous_filled_pixels: usize,
    pub peak_delta_celsius: f32,
}

/// Deterministic run manifest saved under `files/outputs/<run_id>/run_manifest.json`.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct RunManifest {
    pub spec_version: String,
    pub run_id: String,
    pub mode: RuntimeMode,
    pub resampling_measured: ResamplingPolicy,
    pub epsg: u32,
    pub vertical_datum: String,
    pub frames_ingested: usize,
    pub frames_quarantined: usize,
    pub connected_components: usize,
    pub cog_validated_externally: bool,
    pub reflection_ml_status: String,
    pub sample_transfer: SampleTransferSummary,
}

impl RunManifest {
    pub fn write_json(&self, path: &Path) -> Result<(), SensorIoError> {
        let content = serde_json::to_string_pretty(self)?;
        fs::write(path, content)?;
        Ok(())
    }
}

/// Computes lowercase hex SHA-256 checksum for an artifact or input file.
pub fn sha256_file_hex(path: &Path) -> Result<String, SensorIoError> {
    let bytes = fs::read(path)?;
    let mut hasher = Sha256::new();
    hasher.update(&bytes);
    let digest = hasher.finalize();
    let mut out = String::with_capacity(64);
    for b in digest {
        use std::fmt::Write;
        let _ = write!(&mut out, "{b:02x}");
    }
    Ok(out)
}
