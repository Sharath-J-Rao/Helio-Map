use anyhow::{Context, Result};
use clap::{Parser, ValueEnum};
use ortho_core::RuntimeMode;
use serde::{Deserialize, Serialize};
use std::fs;
use std::path::{Path, PathBuf};

/// CLI arguments for the Helio Map v17.3 vertical slice.
#[derive(Debug, Parser)]
#[command(name = "heliomap", about = "Helio Map v1.0 Thermal Orthomosaic Engine")]
pub struct CliArgs {
    /// Workspace root containing the automatic `files/` folder.
    #[arg(long, default_value = ".")]
    pub workspace_root: PathBuf,

    /// Optional TOML config file (defaults to `files/config.toml` if present).
    #[arg(long)]
    pub config: Option<PathBuf>,

    /// Runtime mode (`production` fails explicitly when oracles are missing).
    #[arg(long, value_enum, default_value = "production")]
    pub mode: CliMode,

    /// Optional explicit run ID under `files/outputs/<run_id>/`.
    #[arg(long, default_value = "latest")]
    pub run_id: String,

    /// Optional `exiftool -n -csv` metadata file for real aerial M3T strip stitching.
    #[arg(long)]
    pub metadata_csv: Option<PathBuf>,

    /// Optional decoded Float32 cache directory (defaults to `files/cache/decoded_ir`).
    #[arg(long)]
    pub decoded_cache: Option<PathBuf>,

    /// Output ground sample distance (meters/pixel).
    #[arg(long, default_value_t = 0.10)]
    pub gsd: f64,

    /// Calibrated focal length in pixels (fx = fy). Defaults to nominal M3T 758.33 px.
    #[arg(long, default_value_t = 758.3333)]
    pub fx: f64,

    /// Radial lens distortion coefficient k1 (`x_d = x_u * (1 + k1 * r^2)`).
    #[arg(long, default_value_t = 0.0, allow_hyphen_values = true)]
    pub k1: f64,

    /// Use bounded 512x512 parallel Rust tiled renderer instead of legacy single-buffer warp.
    #[arg(long, default_value_t = false)]
    pub tiled: bool,
}

#[derive(Debug, Clone, Copy, ValueEnum)]
pub enum CliMode {
    Production,
    Test,
}

impl From<CliMode> for RuntimeMode {
    fn from(value: CliMode) -> Self {
        match value {
            CliMode::Production => RuntimeMode::Production,
            CliMode::Test => RuntimeMode::Test,
        }
    }
}

/// Optional TOML project configuration.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ProjectConfig {
    pub gsd_m: f64,
    pub flat_plane_elevation_m: f64,
    pub min_overlap_ratio: f64,
    pub dji_sdk_exe: Option<PathBuf>,
    pub package_cog_with_gdal: bool,
}

impl Default for ProjectConfig {
    fn default() -> Self {
        Self {
            gsd_m: 0.05,
            flat_plane_elevation_m: 0.0,
            min_overlap_ratio: 0.15,
            dji_sdk_exe: None,
            package_cog_with_gdal: true,
        }
    }
}

pub fn load_config(path: Option<&Path>) -> Result<ProjectConfig> {
    let Some(p) = path else {
        return Ok(ProjectConfig::default());
    };
    if !p.exists() {
        return Ok(ProjectConfig::default());
    }
    let raw = fs::read_to_string(p).with_context(|| format!("failed reading config {p:?}"))?;
    let cfg: ProjectConfig =
        toml::from_str(&raw).with_context(|| format!("invalid TOML config {p:?}"))?;
    Ok(cfg)
}
