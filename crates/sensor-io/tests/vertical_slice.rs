use ortho_core::{
    auto_detect_utm_epsg, build_strip_edges, compute_footprint_bbox, connected_components,
    project_pixel_to_ground, select_observation, utm_to_wgs84, wgs84_to_utm, CandidateObservation,
    Celsius, EllipsoidalM, FlatPlane, FramePose, ImageId, PinholeIntrinsics, PixelCoord, QcStatus,
    VerticalDatum, Wgs84Coord,
};
use sensor_io::{DualMosaicOutput, MosaicGridSpec, MEASURED_NODATA_F32};

#[test]
fn utm_roundtrip_and_domain_guard() {
    let (zone, north, epsg) = auto_detect_utm_epsg(12.9716, 77.5946).expect("Bengaluru UTM");
    assert_eq!((zone, north, epsg), (43, true, 32643));

    let coord = Wgs84Coord {
        lat_deg: 12.9716,
        lon_deg: 77.5946,
        alt_ellip: EllipsoidalM(920.0),
    };
    let utm = wgs84_to_utm(coord, None).expect("forward projection");
    let (lat, lon) = utm_to_wgs84(utm).expect("inverse projection");
    assert!((lat - coord.lat_deg).abs() < 1e-6);
    assert!((lon - coord.lon_deg).abs() < 1e-6);

    assert!(auto_detect_utm_epsg(88.0, 0.0).is_err());
}

#[test]
fn nadir_raycast_and_strip_connectivity() {
    let intr = PinholeIntrinsics::new(500.0, 500.0, 320.0, 256.0, 640, 512).expect("intrinsics");
    let plane = FlatPlane::new(0.0, VerticalDatum::LocalArbitrary);
    let p0 = FramePose {
        easting: 100.0,
        northing: 200.0,
        elevation_m: 50.0,
        yaw_deg: 0.0,
        pitch_deg: -90.0,
        roll_deg: 0.0,
    };
    let (e, n, z) = project_pixel_to_ground(PixelCoord { u: 320.0, v: 256.0 }, &intr, &p0, &plane)
        .expect("nadir ray");
    assert!((e - 100.0).abs() < 1e-6 && (n - 200.0).abs() < 1e-6 && z.abs() < 1e-6);

    let p1 = FramePose {
        easting: 120.0,
        ..p0
    };
    let b0 = compute_footprint_bbox(&intr, &p0, &plane).expect("b0");
    let b1 = compute_footprint_bbox(&intr, &p1, &plane).expect("b1");
    let edges = build_strip_edges(&[b0, b1], 0.1);
    assert_eq!(edges.len(), 1);
    assert!(edges[0].is_sequential);
    let comps = connected_components(2, &edges);
    assert_eq!(comps.len(), 1);
    assert_eq!(comps[0].len(), 2);
}

#[test]
fn sample_transfer_no_unconditional_max_hold() {
    // Hot glare sample is flagged contaminated; selector must pick the clean sample, NOT max-hold.
    let candidates = [
        CandidateObservation {
            image_id: ImageId(0),
            value: Celsius(85.0),
            radial_dist_px: 10.0,
            contaminated: true,
            contamination_class: ortho_core::ContaminationClass::SolarGlare,
            reflection_probability: 0.9,
            score: None,
        },
        CandidateObservation {
            image_id: ImageId(1),
            value: Celsius(42.5),
            radial_dist_px: 25.0,
            contaminated: false,
            contamination_class: ortho_core::ContaminationClass::Clean,
            reflection_probability: 0.0,
            score: None,
        },
    ];
    let sel = select_observation(&candidates).expect("clean observation");
    assert_eq!(sel.source_image, ImageId(1));
    assert_eq!(sel.value.0, 42.5);
    assert_eq!(sel.qc_status, QcStatus::DirectAccepted);
}

#[test]
fn dual_mosaic_preserves_measured_nodata_and_flags_fill() {
    let spec = MosaicGridSpec {
        width: 5,
        height: 5,
        origin_easting: 0.0,
        origin_northing: 5.0,
        gsd_m: 1.0,
        epsg: 32643,
    };
    let mut out = DualMosaicOutput::new(spec);
    for y in 0..5 {
        for x in 0..5 {
            if x == 2 && y == 2 {
                continue;
            }
            out.measured_f32[y * 5 + x] = 35.0;
        }
    }
    out.fill_continuous_from_measured();

    // Measured raster MUST keep true NoData at the gap.
    assert_eq!(out.measured_f32[2 * 5 + 2], MEASURED_NODATA_F32);
    // Continuous raster MUST fill the gap AND mark estimated_fill_mask_u8 == 1.
    assert!((out.continuous_f32[2 * 5 + 2] - 35.0).abs() < 1e-6);
    assert_eq!(out.estimated_fill_mask_u8[2 * 5 + 2], 1);
    assert_eq!(out.qc_status_u8[2 * 5 + 2], QcStatus::EstimatedFill as u8);
}
