use crate::error::SensorIoError;
use std::fs;
use std::path::{Path, PathBuf};

/// Automatic end-user `files/` directory layout.
/// Everything Helio Map reads, caches, logs, quarantines, and emits stays inside `files/`
/// so end users do not accidentally delete working artifacts.
#[derive(Debug, Clone)]
pub struct WorkspaceLayout {
    pub files_dir: PathBuf,
    pub inputs_dir: PathBuf,
    pub outputs_dir: PathBuf,
    pub cache_dir: PathBuf,
    pub quarantine_dir: PathBuf,
    pub logs_dir: PathBuf,
    pub runtime_dir: PathBuf,
    pub models_dir: PathBuf,
}

impl WorkspaceLayout {
    /// Creates `files/` and all required subdirectories if missing.
    pub fn ensure(workspace_root: &Path) -> Result<Self, SensorIoError> {
        let files_dir = workspace_root.join("files");
        let layout = Self {
            inputs_dir: files_dir.join("inputs"),
            outputs_dir: files_dir.join("outputs"),
            cache_dir: files_dir.join("cache"),
            quarantine_dir: files_dir.join("quarantine"),
            logs_dir: files_dir.join("logs"),
            runtime_dir: files_dir.join("runtime"),
            models_dir: files_dir.join("models"),
            files_dir,
        };
        for dir in [
            &layout.files_dir,
            &layout.inputs_dir,
            &layout.outputs_dir,
            &layout.cache_dir,
            &layout.quarantine_dir,
            &layout.logs_dir,
            &layout.runtime_dir,
            &layout.models_dir,
        ] {
            fs::create_dir_all(dir)?;
        }
        Ok(layout)
    }

    pub fn run_output_dir(&self, run_id: &str) -> Result<PathBuf, SensorIoError> {
        let safe_id = run_id.trim();
        if safe_id.is_empty()
            || safe_id == "."
            || safe_id == ".."
            || safe_id.contains('/')
            || safe_id.contains('\\')
            || safe_id.contains("..")
            || safe_id.contains(':')
        {
            return Err(SensorIoError::Io(std::io::Error::new(
                std::io::ErrorKind::InvalidInput,
                format!("invalid run_id: {run_id:?}"),
            )));
        }
        let dir = self.outputs_dir.join(safe_id);
        fs::create_dir_all(&dir)?;
        Ok(dir)
    }
}
