# Helio Map - Pipeline and Geometry Reference

Version: 1.0  
Policy date: 2026-12-31  
Target: Windows desktop pipeline; thermal JPEG/RGB source with DJI XMP and Thermal SDK decode.

## 1. Pipeline outline

1. Metadata scan: discover eligible thermal frames, parse DJI XMP, validate latitude/longitude, relative altitude and attitude; quarantine invalid/oblique/low-altitude frames.
2. Radiometric decode: use DJI Thermal SDK (DJI_IRP_EXE or dji_irp on PATH) to generate float32 temperature frames. Decoded cache key includes source-image content hash and radiometric settings (emissivity, reflected temperature, humidity and distance).
3. Feature representation: compute a normalized/Wallis-enhanced image for feature matching only. Preserve decoded float32 raster values for measured output.
4. Frame pairing: use telemetry/spatial neighbour gating to choose candidate overlapping image pairs; match descriptors and apply geometric/RANSAC gates; record accepted frame-pair edges and tie observations.
5. Pose adjustment: sparse 3-DOF per frame (easting, northing, yaw) plus four bounded global terms: shared global altitude scale, linear barometric altitude drift across flight progress, and shared pitch/roll gimbal boresight biases. Stage 1 solves on flat `z = 0` and prunes outliers; Stage 2 refines inliers; Stage 3 re-solves poses against triangulated sparse 3D surface heights when active.
6. Sparse 3D surface: triangulates a bounded deterministic subset of accepted inlier ties using the Stage-2 camera centers and rotations. Rejects weak parallax, behind-camera intersections, and excessive closest-ray gap; valid points are median-binned into a coarse grid with a smooth raised-cosine weight taper beyond `support_radius_m` (avoiding hard vertical cliffs to `z = 0`). After Stage-3 pose refinement, the surface is rebuilt from the final poses.
7. Projection/render: frame footprints, measured raster reprojection, independent sample transfer and display seam blend must use the same surface model, the same solved poses, `float64` world coordinates, explicit `NoData` border sentinels, and radial distortion fold-back guards (`1 + 3*k1*r^2 > 0`).
8. COG and previews: preserve measured temperature as the authoritative quantitative product. The seam blend is display-only. COG validation state must be recorded.
9. Reports: create PDF/HTML quality reports and compact machine-readable diagnostics plus copy/paste LLM handoff text.

## 2. Coordinate and camera model

- Source position: GPS latitude/longitude transformed to the run's automatically selected UTM EPSG. The reported EPSG must be recorded and checked against flight location.
- The optimizer uses local, centered projected coordinates for numerical stability. The run manifest and frame CSV should state whether an easting/northing value is local-centered or absolute projected coordinates; do not mix the two silently.
- Camera center uses the optimized horizontal position and relative altitude multiplied by `global_scale + altitude_drift_frac * u_time`.
- Camera orientation uses the single shared convention `Rz(yaw) @ diag(1, -1, -1) @ Ry(roll + roll_bias) @ Rx(pitch + pitch_bias + 90)` across Python (`build_r_c2w` and BA `project_enu`) and Rust (`ortho_core::rotate_cam_to_enu` / `rotate_enu_to_cam`). Maintain identical direction conventions and exact inverses everywhere.
- Feature coordinates are undistorted/normalized with the configured focal length and `k1` (guarded against `|f| < 1e-4` in Python; optional Brown-Conrady `k1, k2, p1, p2` in Rust uses an analytic 2×2 Jacobian Newton solver with determinant guard). Keep units explicit: pixel coordinates, normalized image coordinates, degrees, metres, and projected CRS coordinates are different quantities.
- The current main optimizer does not estimate a complete independent six-degree-of-freedom pose for every camera. Do not describe it as full 6-DOF bundle adjustment.

## 3. Sparse 3D surface construction

- Input is a bounded sample of already accepted normalized tie observations plus solved camera centers/rotations; no extra image matching should be added.
- Each tie yields a ray from each camera center. Use closest-point triangulation between the two rays.
- Reject ties with low intersection angle, intersections behind either camera, non-finite math, or ray-to-ray gap above the configured threshold.
- Build a compact 2D height grid using robust median height per observed cell. Grid resolution and support radius are parameters and must be captured in the manifest.
- Beyond `support_radius_m` (and past the outer grid boundary), fade heights smoothly to `z = 0` via a raised-cosine taper over `max(support_radius_m, resolution_m)` rather than snapping abruptly to zero.
- Use the same surface for footprint generation, Stage-3 surface-coupled BA, and every render path. A mismatch between BA, measured, and blended reprojection creates seam/parallax steps even if one preview looks better.
- Record candidate ties, sampled ties, accepted points, rejected-point reasons, ray-gap percentiles, observed/support grid cells, height range, surface-coupled BA status, surface stage time and fallback status.

## 4. What sparse 3D can and cannot fix

It can improve the ground-intersection model where the accepted matches have sufficient parallax and spatial support. It is not a dense DSM/mesh, not a full photogrammetric SfM engine, and cannot reliably reconstruct height from weak-parallax nadir-only imagery. Unsupported areas still use flat ground. Tracker rows with large vertical offsets, vegetation, raised equipment, or poor cross-strip geometry may still contain parallax.

If sparse 3D support is weak:
- Keep a visible fallback status.
- Do not lower triangulation rejection thresholds merely to make the map appear "3D".
- Inspect camera orientation, focal length/distortion, tie distribution across flight strips, baseline and intersection angle.
- Request/inspect original frames and telemetry or a DSM/ground control when a stronger geometric claim is required.

## 5. Thermal data integrity

- The float32 DJI SDK decode is the temperature source. Wallis enhancement and 8-bit images are for matching only.
- Measured orthomosaic resampling is nearest-neighbour in the current pipeline. Preserve real NoData as -9999.0.
- Display seam blend is a visualization aid; it must not be used for defect statistics or radiometric analysis.
- Cross-frame tie temperature differences quantify overlap consistency only. They do not prove absolute temperature accuracy.
- Absolute temperature verification requires documented reference targets or an independent calibrated source. If absent, the report must say "not verified".

## 6. Performance design constraints

- Keep decoded data on disk as float32 files; use a bounded read-only memmap cache for large flights rather than repeatedly loading full rasters for tie reads.
- Cache capacity must be explicit and logged. Do not preload every image of a 2,950-frame flight into RAM.
- Reuse descriptors, feature points, pair matches, tie arrays and solved poses. A quality report should consume existing data rather than rerun matching.
- Avoid extra per-frame full-image transformations. If expensive per-pixel operations are needed, vectorize or tile them and record the duration.
- Every added stage records wall-clock time and output size. Report overhead separately; do not claim "no time increase" until measured on the same dataset/hardware.

## 7. Required per-run outputs

- run_manifest.json: machine-readable run settings, geometry, radiometry, quality values, stage timings, code fingerprints and report paths.
- grid_georef.json: grid bounds, dimensions, CRS, GSD and NoData.
- pipeline.log: full streamed stdout/stderr for the run.
- frame_diagnostics.csv: per-frame input/optimized pose and match incidence.
- camera_poses.csv: compact pose export.
- tie_network.csv: per-pair accepted tie count and residual distribution.
- diagnostics.json: run + environment + findings + quality gate details + performance hints.
- quality_report.pdf and quality_report.html.
- llm_handoff.txt: copy/paste diagnostic summary.
- worst_runs_copy.txt: workspace's rolling worst-run index as plain text.
- debug_bundle.zip: compact evidence only; no source imagery or full-size raster by default.

## 8. Interpretation limits

Do not infer absolute horizontal/vertical accuracy from tie residual alone. Do not infer surface quality from the number of triangulated points alone; spatial coverage, parallax, ray gaps and independent checkpoints matter. Do not infer thermal accuracy from overlap tie differences. Do not treat a valid COG as evidence that the geometry is correct. State unknowns explicitly.
