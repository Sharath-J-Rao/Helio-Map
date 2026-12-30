use serde::{Deserialize, Serialize};

/// Supported thermal drone/camera manufacturers.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
pub enum SensorVendor {
    Dji,
    Flir,
}

/// Honest per-model support classification per FeatherMap v17.3 §7.1.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
pub enum SupportLevel {
    /// Bench decode verified against official vendor oracle (`dji_irp.exe`).
    VerifiedOracleBench,
    /// Adapter registered; awaits real sample parity test for this specific camera model.
    CandidateAwaitingParity,
}

/// Decoder backend used to produce calibrated `Float32` Celsius frames.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
pub enum DecoderKind {
    DjiThermalSdk,
    FlirPlanckFff,
    FlirRadiometricTiff,
}

/// Metadata-driven sensor profile covering DJI and FLIR thermal drones.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct SensorProfile {
    pub vendor: SensorVendor,
    pub model_pattern: &'static str,
    pub display_name: &'static str,
    pub default_width: u32,
    pub default_height: u32,
    pub decoder: DecoderKind,
    pub support: SupportLevel,
}

/// Built-in registry of all target DJI and FLIR thermal drone cameras.
/// Adding a new camera model requires only a profile entry + parity test.
pub const SENSOR_REGISTRY: &[SensorProfile] = &[
    // --- DJI Thermal Family (all supported by DJI Thermal SDK v1.7) ---
    SensorProfile {
        vendor: SensorVendor::Dji,
        model_pattern: "M3T",
        display_name: "DJI Mavic 3 Thermal (M3T)",
        default_width: 640,
        default_height: 512,
        decoder: DecoderKind::DjiThermalSdk,
        support: SupportLevel::VerifiedOracleBench,
    },
    SensorProfile {
        vendor: SensorVendor::Dji,
        model_pattern: "M3TD",
        display_name: "DJI Matrice 3TD (M3TD)",
        default_width: 640,
        default_height: 512,
        decoder: DecoderKind::DjiThermalSdk,
        support: SupportLevel::CandidateAwaitingParity,
    },
    SensorProfile {
        vendor: SensorVendor::Dji,
        model_pattern: "M30T",
        display_name: "DJI Matrice 30T (M30T)",
        default_width: 640,
        default_height: 512,
        decoder: DecoderKind::DjiThermalSdk,
        support: SupportLevel::CandidateAwaitingParity,
    },
    SensorProfile {
        vendor: SensorVendor::Dji,
        model_pattern: "M4T",
        display_name: "DJI Matrice 4T (M4T)",
        default_width: 640,
        default_height: 512,
        decoder: DecoderKind::DjiThermalSdk,
        support: SupportLevel::CandidateAwaitingParity,
    },
    SensorProfile {
        vendor: SensorVendor::Dji,
        model_pattern: "H20T",
        display_name: "DJI Zenmuse H20T",
        default_width: 640,
        default_height: 512,
        decoder: DecoderKind::DjiThermalSdk,
        support: SupportLevel::CandidateAwaitingParity,
    },
    SensorProfile {
        vendor: SensorVendor::Dji,
        model_pattern: "H20N",
        display_name: "DJI Zenmuse H20N",
        default_width: 640,
        default_height: 512,
        decoder: DecoderKind::DjiThermalSdk,
        support: SupportLevel::CandidateAwaitingParity,
    },
    SensorProfile {
        vendor: SensorVendor::Dji,
        model_pattern: "H30T",
        display_name: "DJI Zenmuse H30T",
        default_width: 1280,
        default_height: 1024,
        decoder: DecoderKind::DjiThermalSdk,
        support: SupportLevel::CandidateAwaitingParity,
    },
    SensorProfile {
        vendor: SensorVendor::Dji,
        model_pattern: "M2EA",
        display_name: "DJI Mavic 2 Enterprise Advanced (M2EA)",
        default_width: 640,
        default_height: 512,
        decoder: DecoderKind::DjiThermalSdk,
        support: SupportLevel::CandidateAwaitingParity,
    },
    SensorProfile {
        vendor: SensorVendor::Dji,
        model_pattern: "XTS",
        display_name: "DJI Zenmuse XTS",
        default_width: 640,
        default_height: 512,
        decoder: DecoderKind::DjiThermalSdk,
        support: SupportLevel::CandidateAwaitingParity,
    },
    // --- FLIR Thermal Drone Family ---
    SensorProfile {
        vendor: SensorVendor::Flir,
        model_pattern: "VUE PRO R",
        display_name: "FLIR Vue Pro R",
        default_width: 640,
        default_height: 512,
        decoder: DecoderKind::FlirPlanckFff,
        support: SupportLevel::CandidateAwaitingParity,
    },
    SensorProfile {
        vendor: SensorVendor::Flir,
        model_pattern: "DUO PRO R",
        display_name: "FLIR Duo Pro R",
        default_width: 640,
        default_height: 512,
        decoder: DecoderKind::FlirPlanckFff,
        support: SupportLevel::CandidateAwaitingParity,
    },
    SensorProfile {
        vendor: SensorVendor::Flir,
        model_pattern: "HADRON 640R",
        display_name: "Teledyne FLIR Hadron 640R",
        default_width: 640,
        default_height: 512,
        decoder: DecoderKind::FlirRadiometricTiff,
        support: SupportLevel::CandidateAwaitingParity,
    },
    SensorProfile {
        vendor: SensorVendor::Flir,
        model_pattern: "TZ20-R",
        display_name: "FLIR TZ20-R",
        default_width: 640,
        default_height: 512,
        decoder: DecoderKind::FlirRadiometricTiff,
        support: SupportLevel::CandidateAwaitingParity,
    },
    SensorProfile {
        vendor: SensorVendor::Flir,
        model_pattern: "XT2",
        display_name: "DJI/FLIR Zenmuse XT2",
        default_width: 640,
        default_height: 512,
        decoder: DecoderKind::FlirPlanckFff,
        support: SupportLevel::CandidateAwaitingParity,
    },
    SensorProfile {
        vendor: SensorVendor::Flir,
        model_pattern: "XT",
        display_name: "DJI/FLIR Zenmuse XT",
        default_width: 640,
        default_height: 512,
        decoder: DecoderKind::FlirPlanckFff,
        support: SupportLevel::CandidateAwaitingParity,
    },
];

/// Matches EXIF `Make`/`Model` against [`SENSOR_REGISTRY`], preferring the longest pattern match.
/// Returns `None` if unrecognized (never silently guesses a camera calibration profile).
pub fn detect_sensor_profile(make: &str, model: &str) -> Option<&'static SensorProfile> {
    let combined = format!("{} {}", make.to_uppercase(), model.to_uppercase());
    SENSOR_REGISTRY
        .iter()
        .filter(|p| {
            let vendor_match = match p.vendor {
                SensorVendor::Dji => combined.contains("DJI") || combined.contains(p.model_pattern),
                SensorVendor::Flir => combined.contains("FLIR") || combined.contains("TELEDYNE"),
            };
            vendor_match && combined.contains(p.model_pattern)
        })
        .max_by_key(|p| p.model_pattern.len())
}
