use crate::error::SensorIoError;
use ortho_core::RuntimeMode;
use std::fs;
use std::path::{Path, PathBuf};
use std::process::Command;

/// Environment variable overriding the DJI Thermal SDK `dji_irp` binary location.
pub const DJI_IRP_ENV_VAR: &str = "DJI_IRP_EXE";

/// Decoded radiometric thermal frame in `Float32` degrees Celsius.
#[derive(Debug, Clone)]
pub struct DecodedThermalFrame {
    pub width: usize,
    pub height: usize,
    pub celsius: Vec<f32>,
    pub raw_cache_path: PathBuf,
}

/// Resolves `dji_irp` from explicit arg, `DJI_IRP_EXE` env var, or `PATH`.
pub fn resolve_dji_irp_path(sdk_exe: Option<&Path>) -> PathBuf {
    if let Some(p) = sdk_exe {
        return PathBuf::from(p);
    }
    if let Ok(env_p) = std::env::var(DJI_IRP_ENV_VAR) {
        if !env_p.trim().is_empty() {
            return PathBuf::from(env_p);
        }
    }
    #[cfg(windows)]
    let name = "dji_irp.exe";
    #[cfg(not(windows))]
    let name = "dji_irp";
    if let Some(paths) = std::env::var_os("PATH") {
        for dir in std::env::split_paths(&paths) {
            let cand = dir.join(name);
            if cand.exists() {
                return cand;
            }
        }
    }
    PathBuf::from(name)
}

/// Decodes a DJI R-JPEG frame using the isolated DJI Thermal SDK oracle (`dji_irp.exe`).
/// Fails explicitly if the SDK binary is missing (no silent mock fallback).
pub fn decode_m3t_via_sdk(
    rjpeg_path: &Path,
    cache_dir: &Path,
    sdk_exe: Option<&Path>,
    width: usize,
    height: usize,
    _mode: RuntimeMode,
) -> Result<DecodedThermalFrame, SensorIoError> {
    let exe = resolve_dji_irp_path(sdk_exe);

    if !exe.exists() {
        return Err(SensorIoError::MissingDjiSdk { path: exe });
    }

    fs::create_dir_all(cache_dir)?;
    let stem = rjpeg_path
        .file_stem()
        .and_then(|s| s.to_str())
        .unwrap_or("frame");
    let raw_out = cache_dir.join(format!("{stem}_f32.raw"));

    let output = Command::new(&exe)
        .arg("-s")
        .arg(rjpeg_path)
        .arg("-a")
        .arg("measure")
        .arg("-o")
        .arg(&raw_out)
        .arg("--measurefmt")
        .arg("float32")
        .output()?;

    if !output.status.success() {
        return Err(SensorIoError::DjiSdkFailed {
            frame: rjpeg_path.to_path_buf(),
            code: output.status.code(),
            stderr: String::from_utf8_lossy(&output.stderr).into_owned(),
        });
    }

    let bytes = fs::read(&raw_out)?;
    let expected_bytes = width.saturating_mul(height).saturating_mul(4);
    if bytes.len() != expected_bytes {
        return Err(SensorIoError::DecodedSizeMismatch {
            frame: rjpeg_path.to_path_buf(),
            expected: expected_bytes,
            actual: bytes.len(),
        });
    }

    let mut celsius = Vec::with_capacity(width * height);
    for &chunk in bytes.as_chunks::<4>().0 {
        celsius.push(f32::from_le_bytes(chunk));
    }

    Ok(DecodedThermalFrame {
        width,
        height,
        celsius,
        raw_cache_path: raw_out,
    })
}
