//! Isolated ONNX learned-matcher and reflection-mask boundary crate (v17.3 Stage 4/5).
//! Enforces explicit model SHA-256 verification and typed errors — ZERO silent mock fallback
//! in Production mode. Keep `ortho-core` free of ONNX Runtime dependencies.

pub mod registry;

use ortho_core::RuntimeMode;
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};
use std::fs;
use std::path::{Path, PathBuf};
use thiserror::Error;

/// Typed errors returned when loading or verifying optional ONNX artifacts.
#[derive(Debug, Error)]
pub enum OrtMatcherError {
    #[error("ONNX model artifact missing: {path:?}")]
    MissingModel { path: PathBuf },
    #[error("ONNX model checksum mismatch: expected {expected}, actual {actual}")]
    ChecksumMismatch { expected: String, actual: String },
    #[error("Model `{name}` is marked experimental/disabled in mode {mode:?}")]
    ExperimentalDisabled { name: String, mode: RuntimeMode },
    #[error("I/O error reading model artifact: {0}")]
    Io(#[from] std::io::Error),
}

/// Versioned manifest entry for an optional ONNX model artifact.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ModelSpec {
    pub name: String,
    pub path: PathBuf,
    pub expected_sha256: String,
    pub license: String,
    pub experimental: bool,
}

/// Verifies an ONNX artifact exists, matches its expected SHA-256 checksum,
/// and obeys `RuntimeMode` gating (never silently falls back to a mock).
pub fn verify_model_artifact(spec: &ModelSpec, mode: RuntimeMode) -> Result<(), OrtMatcherError> {
    if spec.experimental && mode == RuntimeMode::Production {
        return Err(OrtMatcherError::ExperimentalDisabled {
            name: spec.name.clone(),
            mode,
        });
    }
    if !spec.path.exists() {
        return Err(OrtMatcherError::MissingModel {
            path: spec.path.clone(),
        });
    }
    let bytes = fs::read(&spec.path)?;
    let actual = sha256_hex(&bytes);
    if !actual.eq_ignore_ascii_case(&spec.expected_sha256) {
        return Err(OrtMatcherError::ChecksumMismatch {
            expected: spec.expected_sha256.clone(),
            actual,
        });
    }
    Ok(())
}

/// Computes lowercase hex SHA-256 digest of a byte slice.
pub fn sha256_hex(bytes: &[u8]) -> String {
    let mut hasher = Sha256::new();
    hasher.update(bytes);
    let digest = hasher.finalize();
    let mut out = String::with_capacity(64);
    for b in digest {
        use std::fmt::Write;
        let _ = write!(&mut out, "{b:02x}");
    }
    out
}

/// Ensures optional model paths stay relative to `files/models/`.
pub fn default_models_dir(workspace_root: &Path) -> PathBuf {
    workspace_root.join("files").join("models")
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn production_rejects_experimental_model() {
        let spec = ModelSpec {
            name: "reflection-ml".to_string(),
            path: PathBuf::from("nonexistent.onnx"),
            expected_sha256: "00".repeat(32),
            license: "Apache-2.0".to_string(),
            experimental: true,
        };
        let err = verify_model_artifact(&spec, RuntimeMode::Production).err();
        assert!(matches!(
            err,
            Some(OrtMatcherError::ExperimentalDisabled { .. })
        ));
    }

    #[test]
    fn missing_model_fails_explicitly() {
        let spec = ModelSpec {
            name: "minima-lightglue".to_string(),
            path: PathBuf::from("does_not_exist_ever.onnx"),
            expected_sha256: "00".repeat(32),
            license: "Apache-2.0".to_string(),
            experimental: false,
        };
        let err = verify_model_artifact(&spec, RuntimeMode::Production).err();
        assert!(matches!(err, Some(OrtMatcherError::MissingModel { .. })));
    }
}
