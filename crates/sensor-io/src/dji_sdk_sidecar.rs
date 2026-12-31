use crate::error::SensorIoError;
use ortho_core::RuntimeMode;
use std::fs;
use std::path::{Path, PathBuf};
use std::process::Command;

/// Default DJI Thermal SDK v1.7 CLI binary path verified in Phase 0A.
pub const DEFAULT_DJI_IRP_PATH: &str = r"D:\Python_Projects\DJI_sdk\dji_thermal_sdk_v1.7_20241205\utility\bin\windows\release_x64\dji_irp.exe";

/// Decoded radiometric thermal frame in `Float32` degrees Celsius.
#[derive(Debug, Clone)]
pub struct DecodedThermalFrame {
    pub width: usize,
    pub height: usize,
    pub celsius: Vec<f32>,
    pub raw_cache_path: PathBuf,
}

/// Resolves `dji_irp.exe` from explicit arg, `DJI_IRP_EXE` env var, or verified default path.
pub fn resolve_dji_irp_path(sdk_exe: Option<&Path>) -> PathBuf {
    if let Some(p) = sdk_exe {
        return PathBuf::from(p);
    }
    if let Ok(env_p) = std::env::var("DJI_IRP_EXE") {
        if !env_p.trim().is_empty() {
            return PathBuf::from(env_p);
        }
    }
    PathBuf::from(DEFAULT_DJI_IRP_PATH)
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
