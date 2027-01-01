use ortho_core::{
    build_tile_grid, checkpoint_rmse_m, count_independent_views, estimate_sun_position,
    evaluate_reflection_evidence, project_ground_to_pixel, project_pixel_to_ground_distorted,
    select_observation, solve_pose_graph_huber, CandidateObservation, Celsius, ContaminationClass,
    ControlPointRecord, ElevationSample, ElevationSource, ExternalDem, FlatPlane, FramePose,
    GroundElevationM, ImageId, Kelvin, PairId, PairRecord, PinholeIntrinsics, PixelCoord,
    ProjectArena, QcStatus, RelativeShiftEdge, SelectionReason, TiePointId, TiePointRecord,
    TrackId, TrackRecord, VerticalDatum,
};

#[test]
fn arena_checked_lookup_and_kelvin_conversion() {
    let mut arena = ProjectArena::default();
    let p_id = arena.push_pair(PairRecord {
        id: PairId(0),
        a: ImageId(0),
        b: ImageId(1),
        inlier_count: 40,
        inlier_ratio: 0.72,
        median_residual_m: 0.08,
        accepted: true,
    });
    assert!(arena.get_pair(p_id).is_some());
    assert!(arena.get_pair(PairId(99)).is_none());

    let tp_id = arena.push_tie_point(TiePointRecord {
        id: TiePointId(0),
        image_a: ImageId(0),
        image_b: ImageId(1),
        px_a: PixelCoord { u: 10.0, v: 20.0 },
        px_b: PixelCoord { u: 12.0, v: 21.0 },
        track_id: None,
    });
    assert!(arena.get_tie_point(tp_id).is_some());

    let tr_id = arena.push_track(TrackRecord {
        id: TrackId(0),
        world_e: 1.0,
        world_n: 2.0,
        world_z: GroundElevationM(0.5),
        observations: vec![(ImageId(0), PixelCoord { u: 10.0, v: 20.0 })],
    });
    assert!(arena.get_track(tr_id).is_some());

    let c = Celsius(25.0);
    let k: Kelvin = c.to_kelvin();
    assert!((k.to_celsius().0 - 25.0).abs() < 1e-4);
}

#[test]
fn typed_elevation_outcomes_and_dem_projection() {
    let vals = vec![10.0_f32, 12.0, 14.0, -9999.0];
    let dem = ExternalDem::new(
        0.0,
        2.0,
        1.0,
        1.0,
        2,
        2,
        -9999.0,
        vals,
        VerticalDatum::LocalArbitrary,
    )
    .ok();
    assert!(dem.is_some());
    let dem = match dem {
        Some(d) => d,
        None => return,
    };
    assert_eq!(dem.query_elevation(-1.0, 1.0), ElevationSample::OutOfBounds);
    assert_eq!(dem.query_elevation(1.5, 0.5), ElevationSample::Invalid);
    assert_eq!(dem.query_elevation(0.5, 0.5), ElevationSample::Valid(14.0));
}

#[test]
fn single_camera_model_distorted_roundtrip_and_foldback_guard() {
    let intr = PinholeIntrinsics::new(758.33, 758.33, 320.0, 256.0, 640, 512).ok();
    let intr = match intr {
        Some(i) => i,
        None => return,
    };
    let pose = FramePose {
        easting: 100.0,
        northing: 200.0,
        elevation_m: 28.0,
        yaw_deg: 37.5,
        pitch_deg: -87.0,
        roll_deg: 1.5,
    };
    let plane = FlatPlane::new(0.0, VerticalDatum::LocalArbitrary);
    let px = PixelCoord { u: 180.0, v: 350.0 };
    let k1 = -0.20;
    let ground = project_pixel_to_ground_distorted(px, &intr, &pose, &plane, k1).ok();
    assert!(ground.is_some());
    let (e, n, z) = match ground {
        Some(g) => g,
        None => return,
    };
    let back = project_ground_to_pixel(e, n, z, &intr, &pose, k1);
    assert!(back.is_some());
    if let Some(b) = back {
        assert!((b.u - px.u).abs() < 0.05);
        assert!((b.v - px.v).abs() < 0.05);
    }
    // Extreme point far outside field must be rejected rather than folding back
    assert!(project_ground_to_pixel(500.0, 500.0, 0.0, &intr, &pose, k1).is_none());
}

#[test]
fn selector_keeps_single_view_anomaly_and_ignores_temperature() {
    let single = [CandidateObservation {
        image_id: ImageId(7),
        value: Celsius(88.5),
        radial_dist_px: 20.0,
        contaminated: false,
        contamination_class: ContaminationClass::Clean,
        reflection_probability: 0.0,
        score: None,
    }];
    let sel = select_observation(&single);
    assert!(sel.is_some());
    if let Some(s) = sel {
        assert_eq!(s.qc_status, QcStatus::NeedsReviewSingleView);
        assert_eq!(s.reason, SelectionReason::SingleViewAnomalyReview);
        assert!((s.value.0 - 88.5).abs() < 1e-6);
    }
    assert_eq!(
        count_independent_views(&[(0.0, 0.0), (0.1, 0.1), (4.0, 0.0)], 1.0),
        2
    );
}

#[test]
fn pose_graph_huber_recovers_synthetic_positions_and_checkpoints() {
    let truth = [(0.0, 0.0), (4.0, 0.0), (8.0, 0.5)];
    let noisy_init = [(0.0, 0.0), (4.8, -0.7), (9.2, 1.4)];
    let edges = [
        RelativeShiftEdge {
            a: ImageId(0),
            b: ImageId(1),
            de_m: 4.0,
            dn_m: 0.0,
            weight: 1.0,
        },
        RelativeShiftEdge {
            a: ImageId(1),
            b: ImageId(2),
            de_m: 4.0,
            dn_m: 0.5,
            weight: 1.0,
        },
        RelativeShiftEdge {
            a: ImageId(0),
            b: ImageId(2),
            de_m: 8.0,
            dn_m: 0.5,
            weight: 1.0,
        },
    ];
    let res = solve_pose_graph_huber(&noisy_init, &edges, ImageId(0), 0.25, 80);
    assert!(res.median_residual_m < 1e-3);
    let cps = [
        ControlPointRecord {
            name: "cp1".into(),
            easting: truth[0].0,
            northing: truth[0].1,
            elevation: GroundElevationM(0.0),
            is_checkpoint: false,
        },
        ControlPointRecord {
            name: "chk1".into(),
            easting: truth[2].0,
            northing: truth[2].1,
            elevation: GroundElevationM(0.0),
            is_checkpoint: true,
        },
    ];
    let rmse = checkpoint_rmse_m(&cps, &[res.positions_en[0], res.positions_en[2]]);
    assert!(rmse.map(|v| v < 1e-2).unwrap_or(false));
}

#[test]
fn solar_position_reflection_and_tiler() {
    let sun = estimate_sun_position(21.22, -102.06, 172, 18.0);
    assert!(sun.is_some());
    if let Some(s) = sun {
        assert!(s.elevation_deg > 40.0);
    }
    let glare = evaluate_reflection_evidence(0.98, 0.40, 0.15);
    assert_eq!(glare.class, ContaminationClass::SolarGlare);
    assert!(glare.probability > 0.7);
    let clean = evaluate_reflection_evidence(0.20, 0.02, 0.15);
    assert_eq!(clean.class, ContaminationClass::Clean);

    let tiles = build_tile_grid(1100, 600, 512);
    assert_eq!(tiles.len(), 6); // 3 cols x 2 rows
    assert_eq!(tiles[0].width(), 512);
    assert_eq!(tiles[2].width(), 76);
    assert_eq!(tiles[5].height(), 88);
}

#[test]
fn brown_conrady_roundtrip_and_3d_triangulation() {
    use ortho_core::{triangulate_two_rays, BrownConrady};
    let intr = PinholeIntrinsics::new(758.33, 758.33, 320.0, 256.0, 640, 512).ok();
    let intr = match intr {
        Some(i) => i,
        None => return,
    };
    let bc = BrownConrady {
        k1: -0.20,
        k2: 0.04,
        p1: 0.001,
        p2: -0.001,
        k3: 0.0,
    };
    let px = PixelCoord { u: 120.0, v: 410.0 };
    let norm = bc.pixel_to_norm(px, &intr);
    assert!(norm.is_some());
    if let Some((xu, yu)) = norm {
        let back = bc.norm_to_pixel(xu, yu, &intr);
        assert!(back.is_some());
        if let Some(b) = back {
            assert!((b.u - px.u).abs() < 1e-4);
            assert!((b.v - px.v).abs() < 1e-4);
        }
    }

    // Known 3D target at (5.0, 0.0, 2.0) viewed from (0, 0, 20) and (10, 0, 20)
    let tp = triangulate_two_rays(
        [0.0, 0.0, 20.0],
        [5.0, 0.0, -18.0],
        [10.0, 0.0, 20.0],
        [-5.0, 0.0, -18.0],
        2.0,
        0.10,
    );
    assert!(tp.is_some());
    if let Some(p) = tp {
        assert!((p.easting - 5.0).abs() < 1e-6);
        assert!((p.northing - 0.0).abs() < 1e-6);
        assert!((p.elevation.0 - 2.0).abs() < 1e-6);
        assert!(p.ray_gap_m < 1e-6);
    }
    // Nearly parallel rays must be rejected
    assert!(triangulate_two_rays(
        [0.0, 0.0, 20.0],
        [0.0, 0.0, -1.0],
        [0.01, 0.0, 20.0],
        [0.0, 0.0, -1.0],
        2.0,
        0.5,
    )
    .is_none());
}

#[test]
fn geoid_grid_roundtrip_and_sap_gsp_solver() {
    use ortho_core::{
        solve_sap_gsp_3dof, EllipsoidalM, GeoidGrid, OrthometricM, Pose3Dof, TieConstraint,
    };

    let grid = GeoidGrid::new(
        "TEST_EGM96",
        10.0,
        12.0,
        76.0,
        78.0,
        2,
        2,
        vec![-80.0, -82.0, -84.0, -86.0],
    )
    .ok();
    assert!(grid.is_some());
    let g = match grid {
        Some(v) => v,
        None => return,
    };
    assert!(g.sample_undulation_m(5.0, 77.0).is_none()); // out of bounds
    let n_mid = g.sample_undulation_m(11.0, 77.0);
    assert!(n_mid.map(|v| (v - (-83.0)).abs() < 1e-6).unwrap_or(false));
    let h_ortho = g.ellipsoidal_to_orthometric(11.0, 77.0, EllipsoidalM(100.0));
    assert_eq!(h_ortho, Some(OrthometricM(183.0)));
    let h_back = g.orthometric_to_ellipsoidal(11.0, 77.0, OrthometricM(183.0));
    assert_eq!(h_back, Some(EllipsoidalM(100.0)));

    // Synthetic 3-frame flight with known ground point at (10.0, 0.0, 0.0)
    let truth = [
        Pose3Dof {
            e: 0.0,
            n: 0.0,
            yaw_rad: 0.0,
            alt_m: 20.0,
        },
        Pose3Dof {
            e: 5.0,
            n: 0.0,
            yaw_rad: 0.0,
            alt_m: 20.0,
        },
        Pose3Dof {
            e: 10.0,
            n: 0.0,
            yaw_rad: 0.0,
            alt_m: 20.0,
        },
    ];
    let noisy = [
        Pose3Dof {
            e: 0.0,
            n: 0.0,
            yaw_rad: 0.0,
            alt_m: 20.0,
        },
        Pose3Dof {
            e: 5.6,
            n: -0.4,
            yaw_rad: 0.02,
            alt_m: 20.0,
        },
        Pose3Dof {
            e: 10.8,
            n: 0.5,
            yaw_rad: -0.02,
            alt_m: 20.0,
        },
    ];
    let ties = [
        TieConstraint {
            image_a: ImageId(0),
            image_b: ImageId(1),
            norm_a: (0.25, 0.0),
            norm_b: (0.0, 0.0),
        },
        TieConstraint {
            image_a: ImageId(1),
            image_b: ImageId(2),
            norm_a: (0.25, 0.0),
            norm_b: (0.0, 0.0),
        },
        TieConstraint {
            image_a: ImageId(0),
            image_b: ImageId(2),
            norm_a: (0.50, 0.0),
            norm_b: (0.0, 0.0),
        },
    ];
    let res = solve_sap_gsp_3dof(&noisy, &ties, 0.05, 0.1, 0.25, 80);
    assert!(res.median_residual_m < 0.05);
    assert!(
        ((res.poses[1].e - res.poses[0].e) - (truth[1].e - truth[0].e) * res.global_scale).abs()
            < 0.15
    );
    assert!(
        ((res.poses[2].e - res.poses[0].e) - (truth[2].e - truth[0].e) * res.global_scale).abs()
            < 0.15
    );
}


#[test]
fn utm_zone_special_cases_and_projection_reference() {
    use ortho_core::{auto_detect_utm_epsg, wgs84_to_utm, EllipsoidalM, Wgs84Coord};

    assert_eq!(auto_detect_utm_epsg(60.0, 4.0).ok(), Some((32, true, 32632)));
    assert_eq!(auto_detect_utm_epsg(78.0, 5.0).ok(), Some((31, true, 32631)));
    assert_eq!(auto_detect_utm_epsg(78.0, 16.0).ok(), Some((33, true, 32633)));
    assert_eq!(auto_detect_utm_epsg(78.0, 25.0).ok(), Some((35, true, 32635)));
    assert_eq!(auto_detect_utm_epsg(78.0, 35.0).ok(), Some((37, true, 32637)));
    assert!(auto_detect_utm_epsg(f64::NAN, 0.0).is_err());
    assert!(auto_detect_utm_epsg(0.0, f64::INFINITY).is_err());

    // PROJ reference: WGS84 (12°E, 56°N) in UTM zone 32N.
    let utm = wgs84_to_utm(
        Wgs84Coord { lat_deg: 56.0, lon_deg: 12.0, alt_ellip: EllipsoidalM(0.0) },
        Some(32),
    ).expect("valid WGS84 coordinate");
    assert!((utm.easting - 687_071.44).abs() < 0.02);
    assert!((utm.northing - 6_210_141.33).abs() < 0.02);
}


#[test]
fn skew_ray_triangulation_accepts_near_targets_and_rejects_invalid_inputs() {
    use ortho_core::triangulate_two_rays;

    let near = triangulate_two_rays(
        [0.0, 0.0, 0.0],
        [0.0, 0.0, 1.0],
        [0.05, 0.0, 0.0],
        [-0.05, 0.0, 0.1],
        2.0,
        1e-8,
    ).expect("positive-depth near intersection is valid");
    assert!((near.elevation.0 - 0.1).abs() < 1e-8);
    assert!(near.ray_gap_m < 1e-8);
    assert!(triangulate_two_rays(
        [f64::NAN, 0.0, 0.0], [0.0, 0.0, 1.0],
        [1.0, 0.0, 0.0], [-1.0, 0.0, 1.0], 2.0, 1.0
    ).is_none());
    assert!(triangulate_two_rays(
        [0.0, 0.0, 0.0], [0.0, 0.0, 1.0],
        [1.0, 0.0, 0.0], [-1.0, 0.0, 1.0], 2.0, f64::NAN
    ).is_none());
}

#[test]
fn full_brown_conrady_ground_projection_roundtrip() {
    use ortho_core::{
        project_ground_to_pixel_brown_conrady, project_pixel_to_ground_brown_conrady,
        BrownConrady,
    };
    let intr = PinholeIntrinsics::new(758.33, 761.2, 319.5, 255.5, 640, 512)
        .expect("finite camera intrinsics");
    let pose = FramePose {
        easting: 100.0,
        northing: 200.0,
        elevation_m: 28.0,
        yaw_deg: 37.5,
        pitch_deg: -87.0,
        roll_deg: 1.5,
    };
    let distortion = BrownConrady {
        k1: -0.20,
        k2: 0.04,
        p1: 0.001,
        p2: -0.001,
        k3: 0.002,
    };
    let plane = FlatPlane::new(0.0, VerticalDatum::LocalArbitrary);
    let source = PixelCoord { u: 180.0, v: 350.0 };
    let (e, n, z) = project_pixel_to_ground_brown_conrady(
        source, &intr, &pose, &plane, &distortion
    ).expect("camera ray intersects the plane");
    let back = project_ground_to_pixel_brown_conrady(
        e, n, z, &intr, &pose, &distortion
    ).expect("ground point reprojects into the image");
    assert!((back.u - source.u).abs() < 1e-4);
    assert!((back.v - source.v).abs() < 1e-4);
}

#[test]
fn geoid_grid_rejects_invalid_coordinates_and_bad_bounds() {
    use ortho_core::GeoidGrid;
    let grid = GeoidGrid::new(
        "test-grid", 10.0, 12.0, 70.0, 72.0, 2, 2, vec![10.0, 11.0, 12.0, 13.0]
    ).expect("valid test grid");
    assert!(grid.sample_undulation_m(f64::NAN, 71.0).is_none());
    assert!(grid.sample_undulation_m(11.0, f64::INFINITY).is_none());
    assert!(GeoidGrid::new(
        "bad-grid", f64::NAN, 12.0, 70.0, 72.0, 2, 2, vec![10.0, 11.0, 12.0, 13.0]
    ).is_err());
}

#[test]
fn camera_intrinsics_reject_non_finite_values() {
    assert!(PinholeIntrinsics::new(f64::NAN, 700.0, 320.0, 256.0, 640, 512).is_err());
    assert!(PinholeIntrinsics::new(700.0, 700.0, 320.0, f64::INFINITY, 640, 512).is_err());
}
