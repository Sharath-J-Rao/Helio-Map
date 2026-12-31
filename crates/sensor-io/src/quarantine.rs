use crate::error::SensorIoError;
use serde::{Deserialize, Serialize};
use std::fs;
use std::path::Path;

/// Record of a single skipped, corrupt, or unsupported frame.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct QuarantineEntry {
    pub file_name: String,
    pub reason: String,
}

/// Persisted quarantine manifest (`files/quarantine/quarantined_frames.json`).
#[derive(Debug, Default, Clone, Serialize, Deserialize)]
pub struct QuarantineReport {
    pub entries: Vec<QuarantineEntry>,
}

impl QuarantineReport {
    pub fn push(&mut self, file_name: impl Into<String>, reason: impl Into<String>) {
        self.entries.push(QuarantineEntry {
            file_name: file_name.into(),
            reason: reason.into(),
        });
    }

    pub fn write_json(&self, path: &Path) -> Result<(), SensorIoError> {
        if let Some(parent) = path.parent() {
            fs::create_dir_all(parent)?;
        }
        let content = serde_json::to_string_pretty(self)?;
        fs::write(path, content)?;
        Ok(())
    }
}
