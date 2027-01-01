# Helio Map v1.0 — Known Issues & Status (`1665eea`)

Last updated: `2026-12-31` (after geometry, rotation-convention, and radiometric-guard audit fixes).

## Latest Verified Runs
- **`m17_full_2950_v4`** (`Data/M17/PTCYNp9nn1`, `2,950` frames, commit `1665eea`, warm cache):
  - Runtime: **`517.57 s` (`8.63 min` warm)** — `< 10 min` warm target met (`~12.8 min` cold incl. `dji_irp.exe` decode).
  - Auto GPS-lag compensation: **`-1.00 m`** along-track (`MAD 5.730°C -> 5.524°C`).
  - Matching: **`102,329` ties** across **`10,751` pairs**, **`1` connected component**.
  - Residuals: `med = 9.71 cm`, `p90 = 26.85 cm`, `p99 = 62.73 cm`, `scale = 1.0289`.
  - GPS shift: `med = 1.344 m`, `max = 9.127 m`.
  - Borders: `145` turnaround/transition frames skipped — flat top/bottom edges & razor-straight center road.
  - Radiometry: `cog_valid = True`, `reproj_consistency_max_err = 0.000000°C` (`5,002` px checked).
- **`test_ir_v3`** (`Data/IR`, `354` cached frames): `61.30 s`, `med = 7.06 cm`, `0.000000°C`.

## Open Issues & Architectural Gaps (vs v17.3 Spec)
1. **Slanted rows / 3D parallax (`M17` upper-right wave, `gps_shift_max_m = 9.127 m`):**
   - Previously caused by flat `z = 0` BA paired with `sparse_surface` rendering, hard `support_radius_m` height cliffs, frozen `pitch`/`roll` boresight, and a single constant `global_scale`.
   - **Code fixes now applied (pending real-flight rerun & GCP check):** smooth raised-cosine surface taper (`sidecars/geometry3d.py`), joint shared `pitch`/`roll` boresight + linear barometric altitude drift + Stage-3 surface-coupled BA (`sidecars/heliomap_pipeline.py`), and aligned Rust↔Python rotation convention (`crates/ortho-core/src/raycast.rs`, `crates/cli/src/real_flight.rs`).
   - **Remaining limit:** without surveyed GCPs / paired RGB DSM / external 6-DOF SfM, repeating solar rows can still show residual drift over long flights.
2. **Cold-start `< 10 min` target for 3,000+ frames:**
   - Warm cache meets `< 10 min` (`8.63 min`), but cold `dji_irp.exe` decode adds `~4.15 min` (`~12.8 min` total).
3. **End-to-end Rust production pipeline:**
   - Rust crates exist, and `raycast.rs` / `real_flight.rs` / `brown_conrady.rs` fixes are applied, but production stitching still runs in Python (`sidecars/heliomap_pipeline.py`).
4. **External binaries, verification toolchain & ground truth:**
   - `cargo`/`rustc`, `numpy`/`scipy`/`cv2`, `colmap`, `opensfm`, and `odm` are not available in the cloud audit container; run `cargo fmt --all -- --check`, `cargo clippy --workspace --all-targets -- -D warnings`, `cargo test --workspace`, and `python3 -m unittest tests/test_pipeline_units.py` locally before release.
   - No surveyed GCPs or calibrated thermal ground reference targets checked yet (`temperature_accuracy_verified_vs_reference_targets: false`).
   - Non-`M3T` DJI/FLIR sensors remain `Candidate` tier pending real-flight sample parity tests.
5. **Learned ONNX models:**
   - `eLoFTR` ONNX is CPU-tested; `MINIMA-LightGlue`, `Depth Anything V2 Small`, and `AnyThermal` are not yet wired into production inference.

## What Was Fixed (`2026-12-31`)
- **Rotation convention parity (critical):** Aligned Rust `rotate_cam_to_enu` / `rotate_enu_to_cam` (`crates/ortho-core/src/raycast.rs`) with Python's `Rz(yaw) @ diag(1, -1, -1) @ Ry(roll) @ Rx(pitch + 90)` order (fixed opposite roll sign; verified to `2.22e-16` max error). Removed duplicated manual rotation math in `crates/cli/src/real_flight.rs`.
- **Step-free sparse 3D surface (`sidecars/geometry3d.py`):** Replaced the hard vertical cliff dropping from triangulated height to `z = 0` at `support_radius_m` with a smooth raised-cosine weight taper inside and beyond the grid bounds.
- **Joint boresight, altitude drift & surface-coupled BA (`sidecars/heliomap_pipeline.py`):** Added bounded shared `pitch`/`roll` boresight biases (`±6°`), linear barometric altitude drift (`±0.12`), and Stage-3 surface-coupled BA refinement so BA and renderer share one geometry. Moved frame/tie diagnostics after Stage 3 and recorded `pitch_boresight_deg`, `roll_boresight_deg`, `altitude_drift_frac`, and `surface_coupled_ba` in `run_manifest.json`.
- **Projection, undistortion & radiometric guards:** Added `1 + 3*k1*r^2 > 0` radial fold-back guards across Python lag estimation, measured render, independent reprojection check, blend pass, and Rust `real_flight.rs`; upgraded `undistort_norm` (`sidecars/heliomap_pipeline.py`) with `k1==0` and `|f|<1e-4` guards + 5-iter convergence check; upgraded `BrownConrady::undistort` (`crates/ortho-core/src/brown_conrady.rs`) to an analytic 2×2 Jacobian Newton solver.
- **Blend pass & `NaN` safety (`sidecars/heliomap_pipeline.py`):** Switched blend coordinates to `float64`, replaced `borderValue=0.0` with `borderValue=NODATA` (+ strict in-bounds and `p_lin > NODATA + 1.0` guards), reused bounded memmap cache (`get_raw_frame(i)`), sanitized non-finite pixels before `Sobel` / `percentile` / Wallis prep / lag MAD / tie temp diffs, and fixed pre-BA `err0` to use full `yaw + pitch + roll` projection.
- **Prior baseline history:** Retained `3fb909f` auto opposing-pass GPS-lag compensation (`-1.00 m` on `M17`), 1-frame turnaround buffer, stronger end-of-strip anchor, and symmetric aisle-aware seam weighting (the earlier broken `6095be3` → `8fd81a5` path remains reverted).
- **FeatherMap v17.3 optics, reflection-QC, QA-layer & doc upgrades (`2026-12-31`):**
  - Added `sidecars/camera_distortion.py` (DJI XMP `DewarpData` parser, OpenCV 5-parameter Brown-Conrady `k1, k2, p1, p2, k3`, fold-back guard, analytic 2×2 Jacobian Newton solver) and wired it into `sidecars/heliomap_pipeline.py` feature extraction, `eLoFTR` fallback, footprint corners, measured render, independent reprojection check, blend pass, and `run_manifest.json`.
  - Added `sidecars/thermal_qc.py` (versioned `QcStatus`, `SelectionReason`, `ContaminationFlag`, corrected ENU PV panel normal, Meeus solar ephemeris, specular glare + drone self-reflection scoring, `defects.geojson` export) and wired clean-over-contaminated view selection + QA rasters (`qc_status_u8.tif`, `selection_reason_u8.tif`, `valid_observation_count_u16.tif`, Welford `uncertainty_std_f32.tif`, `reflection_probability_f32.tif`, `contamination_mask_u8.tif`, `coverage_u16.tif`, `source_index_u32.tif`, `estimated_fill_mask_u8.tif`, `orthomosaic_continuous_cog.tif`) into `heliomap_pipeline.py` without altering source `Float32` temperatures.
  - Added `sidecars/geo_qa.py` (3×3/quadrant/collinearity spatial distribution diagnostics, connected-component bridge-pair candidates, external GeoTIFF `--dem` loader/sampler, `--gcps` CSV loader & withheld checkpoint RMSE evaluator, constrained internal-AOI continuous mosaic builder) and wired them into `heliomap_pipeline.py`.
  - Added `docs/CALIBRATION_SCHEMA.md`, `docs/MODEL_ARTIFACTS.md` (honest `UNPINNED` status, no fabricated hashes), `docs/BENCHMARK_PROTOCOL.md`, and `docs/RELEASE_CHECKLIST.md`.
  - Kept `crates/cli/src/config.rs` free of unimplemented stub flags per v17.3 §15.

