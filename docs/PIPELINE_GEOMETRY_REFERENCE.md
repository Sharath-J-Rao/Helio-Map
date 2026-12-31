# Helio Map - Pipeline and Geometry Reference

Version: 1.1  
Policy date: 2026-12-31  
Target: Windows desktop pipeline; DJI radiometric JPEG, FLIR radiometric JPEG, and single-band radiometric TIFF.

## 1. Pipeline outline

1. Metadata scan: discover DJI/FLIR JPEG and TIFF frames, inspect camera identity, pixel dimensions, GPS, attitude, AGL and TIFF georeferencing; preserve a provenance flag for every real metadata field versus a user fallback. Quarantine invalid, unsupported, inconsistent or oblique frames with a reason.
2. Radiometric decode: DJI R-JPEG uses the DJI Thermal SDK executable (`dji_irp.exe`); FLIR radiometric JPEG uses the Flyr Python library; TIFF uses its declared radiometric units/scale/offset or embedded FLIR Planck coefficients. All decoded arrays become float32 Celsius with explicit nodata. Cache identity includes source bytes and every radiometric calibration setting.
3. Feature representation: compute a normalized/Wallis-enhanced image for feature matching only. Preserve decoded float32 raster values for measured output.
4. Frame pairing: use telemetry/spatial neighbour gating to choose candidate overlapping image pairs; match descriptors and apply geometric/RANSAC gates; record accepted frame-pair edges and tie observations.
5. Pose adjustment: the current primary solver is sparse 3-DOF per frame (easting, northing, yaw) plus one shared global scale. It uses robust least-squares with tie residuals, telemetry priors, yaw regularization and outlier pruning.
6. Sparse 3D surface: the current experimental constructor triangulates a bounded deterministic subset of existing accepted ties using the already solved camera centers and rotations. It rejects weak parallax, behind-camera intersections and excessive closest-ray gap; valid points are median-binned into a coarse grid.
7. Projection/render: frame footprints, measured raster reprojection, independent sample transfer and display seam blend must use the same surface model and same solved poses. Unsupported surface cells fall back to flat-ground height zero.
8. COG and previews: preserve measured temperature as the authoritative quantitative product. The seam blend is display-only. COG validation state must be recorded.
9. Reports: create PDF/HTML quality reports and compact machine-readable diagnostics plus copy/paste LLM handoff text.

## 2. Supported radiometric formats and setup

- **DJI radiometric JPEG:** Uses the vendor DJI Thermal SDK. On Windows, the launcher can resolve or download the SDK from DJI's official download centre into `files/runtime/dji_thermal_sdk`; the executable path is stored in project settings. Automatic installation is enabled by default and can be switched off in Settings. The SDK is not copied into the source repository.
- **FLIR radiometric JPEG:** Uses the Flyr library to decode the embedded thermogram and convert temperature through the camera's Planck metadata. Emissivity, object distance, humidity and reflected temperature are applied through the library's metadata adjustment when supported by the file/library.
- **Radiometric TIFF:** Current import accepts one measurement band per file. Auto mode inspects temperature-unit/scale tags and embedded FLIR Planck coefficients. Celsius and Kelvin are converted to Celsius. Raw digital counts are accepted only when Planck metadata is present or a user supplies a calibrated scale and offset. The GDAL mask and declared nodata value are honoured.
- **Never treat a colour palette, visual RGB image, or uncalibrated raw digital count as a temperature measurement.** If the TIFF contains multiple bands, export/select the radiometric measurement band as a single-band TIFF before upload.
- **Metadata and fallbacks:** Auto-detection inspects model, image dimensions, GPS, gimbal/flight attitude and AGL. Missing pose fields are not invented. The GUI exposes manual altitude/yaw/pitch/roll and camera optics fallbacks. The pipeline rejects mixed camera models, inconsistent dimensions or incompatible sensor formats in one flight.
- **Upload:** Browse Files accepts multiple image selections; Browse Folder preserves relative paths. Each file is streamed separately to disk with progress and retry handling, not sent as one large multipart batch. Upload and Runs are separate GUI tabs.

## 3. Coordinate and camera model

- Source position: GPS latitude/longitude transformed to the run's automatically selected UTM EPSG. The reported EPSG must be recorded and checked against flight location.
- The optimizer uses local, centered projected coordinates for numerical stability. The run manifest and frame CSV should state whether an easting/northing value is local-centered or absolute projected coordinates; do not mix the two silently.
- Camera center uses the optimized horizontal position and relative altitude multiplied by the shared global scale in the current 3-DOF model.
- Camera orientation is formed from telemetry yaw, pitch and roll through build_r_c2w. The function is also used by matching priors and renderer; maintain consistent direction conventions.
- Feature coordinates are undistorted/normalized with the configured focal length and k1. Keep units explicit: pixel coordinates, normalized image coordinates, degrees, metres, and projected CRS coordinates are different quantities.
- The current main optimizer does not estimate a complete independent six-degree-of-freedom pose for every camera. Do not describe it as full 6-DOF bundle adjustment.

## 4. Sparse 3D surface construction

- Input is a bounded sample of already accepted normalized tie observations plus solved camera centers/rotations; no extra image matching should be added.
- Each tie yields a ray from each camera center. Use closest-point triangulation between the two rays.
- Reject ties with low intersection angle, intersections behind either camera, non-finite math, or ray-to-ray gap above the configured threshold.
- Build a compact 2D height grid using robust median height per observed cell. Grid resolution and support radius are parameters and must be captured in the manifest.
- A reconstructed height may be used only in an explicitly supported region near observed cells. Do not silently extrapolate a sparse surface across a long unsupported gap.
- Use the same surface for footprint generation and every render path. A mismatch between measured and blended reprojection creates a new seam/parallax error even if one preview looks better.
- Record candidate ties, sampled ties, accepted points, rejected-point reasons, ray-gap percentiles, observed/support grid cells, height range, surface stage time and fallback status.

## 5. What sparse 3D can and cannot fix

It can improve the ground-intersection model where the accepted matches have sufficient parallax and spatial support. It is not a dense DSM/mesh, not a full photogrammetric SfM engine, and cannot reliably reconstruct height from weak-parallax nadir-only imagery. Unsupported areas still use flat ground. Tracker rows with large vertical offsets, vegetation, raised equipment, or poor cross-strip geometry may still contain parallax.

If sparse 3D support is weak:
- Keep a visible fallback status.
- Do not lower triangulation rejection thresholds merely to make the map appear "3D".
- Inspect camera orientation, focal length/distortion, tie distribution across flight strips, baseline and intersection angle.
- Request/inspect original frames and telemetry or a DSM/ground control when a stronger geometric claim is required.

## 6. Thermal data integrity

- The float32 DJI SDK decode is the temperature source. Wallis enhancement and 8-bit images are for matching only.
- Measured orthomosaic resampling is nearest-neighbour in the current pipeline. Preserve real NoData as -9999.0.
- Display seam blend is a visualization aid; it must not be used for defect statistics or radiometric analysis.
- Cross-frame tie temperature differences quantify overlap consistency only. They do not prove absolute temperature accuracy.
- Absolute temperature verification requires documented reference targets or an independent calibrated source. If absent, the report must say "not verified".

## 7. Performance design constraints

- Keep decoded data on disk as float32 files; use a bounded read-only memmap cache for large flights rather than repeatedly loading full rasters for tie reads.
- Cache capacity must be explicit and logged. Do not preload every image of a 2,950-frame flight into RAM.
- Reuse descriptors, feature points, pair matches, tie arrays and solved poses. A quality report should consume existing data rather than rerun matching.
- Avoid extra per-frame full-image transformations. If expensive per-pixel operations are needed, vectorize or tile them and record the duration.
- Every added stage records wall-clock time and output size. Report overhead separately; do not claim "no time increase" until measured on the same dataset/hardware.

## 8. Required per-run outputs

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

## 9. Interpretation limits

Do not infer absolute horizontal/vertical accuracy from tie residual alone. Do not infer surface quality from the number of triangulated points alone; spatial coverage, parallax, ray gaps and independent checkpoints matter. Do not infer thermal accuracy from overlap tie differences. Do not treat a valid COG as evidence that the geometry is correct. State unknowns explicitly.
