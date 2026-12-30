use ortho_core::RawSensorDn;
use sensor_io::{detect_sensor_profile, DecoderKind, FlirCalibrationParams, SensorVendor};

#[test]
fn detects_all_target_dji_and_flir_models() {
    let dji_models = [
        "M3T", "M3TD", "M30T", "M4T", "H20T", "H20N", "H30T", "M2EA", "XTS",
    ];
    for m in dji_models {
        let p = detect_sensor_profile("DJI", m).expect("DJI profile should exist");
        assert_eq!(p.vendor, SensorVendor::Dji);
        assert_eq!(p.decoder, DecoderKind::DjiThermalSdk);
    }

    let flir_models = [
        "Vue Pro R",
        "Duo Pro R",
        "Hadron 640R",
        "TZ20-R",
        "XT2",
        "XT",
    ];
    for m in flir_models {
        let p = detect_sensor_profile("FLIR", m).expect("FLIR profile should exist");
        assert_eq!(p.vendor, SensorVendor::Flir);
    }

    // Longer pattern match must win (XT2 must NOT resolve to XT).
    assert_eq!(
        detect_sensor_profile("FLIR", "Zenmuse XT2").map(|p| p.model_pattern),
        Some("XT2")
    );
    assert_eq!(
        detect_sensor_profile("DJI", "H30T").map(|p| p.default_width),
        Some(1280)
    );
    assert!(detect_sensor_profile("Unknown", "FakeCam9000").is_none());
}

#[test]
fn flir_planck_conversion_and_validation() {
    let cal = FlirCalibrationParams {
        planck_r1: 21106.77,
        planck_r2: 0.012545258,
        planck_b: 1501.0,
        planck_f: 1.0,
        planck_o: -7340.0,
        emissivity: 0.95,
        reflected_temp_c: 20.0,
    };
    let t = cal
        .raw_dn_to_celsius(RawSensorDn(19000))
        .expect("valid conversion");
    assert!(t.0.is_finite() && t.0 > 0.0 && t.0 < 150.0);

    // Invalid emissivity must be rejected explicitly (never clamped silently).
    let bad = FlirCalibrationParams {
        emissivity: 0.0,
        ..cal
    };
    assert!(bad.raw_dn_to_celsius(RawSensorDn(19000)).is_err());
}
