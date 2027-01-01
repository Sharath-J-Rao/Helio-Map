# Production Release Checklist (`FeatherMap v17.3` §14.4)

A production release **cannot** be declared until every applicable gate below is verified on real target hardware and datasets.

Updated: `2026-12-31`

| Status | Gate (§14.4) | Current Evidence / Remaining Blocker |
| :---: | :--- | :--- |
| `[~]` | Default build is reproducible from a clean checkout | Pure-Rust `ortho-core` + CLI + Python modules updated; **pending** local `cargo fmt --all -- --check`, `cargo clippy --workspace --all-targets -- -D warnings`, `cargo test --workspace` (`cargo` unavailable in cloud container) |
| `[~]` | Sensor support matrix identifies every supported camera/profile and evidence level | `docs/sensor_support_matrix.md` maintained (`M3T` = S3; others S0–S2); non-`M3T` real samples still pending |
| `[ ]` | Radiometric decoding/parity and calibration inputs are validated | `M3T` SDK v1.7 bench-decoded; ground blackbody/reference target check pending (`temperature_accuracy_verified_vs_reference_targets: false`) |
| `[x]` | Relative depth cannot enter metric raycasting APIs | Enforced by distinct newtypes in `crates/ortho-core` (`RelativeDepth` does not implement `ElevationSource`) |
| `[~]` | CRS and vertical datum are explicit and validated | UTM domain checks + `--dem` CRS validation wired; real **EGM96 geoid grid file** (`egm96.pgm`) still pending (no fake constant offset used) |
| `[~]` | Independent checkpoint accuracy is reported | `--gcps` loader and withheld checkpoint RMSE evaluation wired (`sidecars/geo_qa.py`, `heliomap_pipeline.py`); **surveyed GCP CSV** needed for real accuracy figure |
| `[~]` | Matcher spatial distribution and geometry residuals are evaluated | 3×3 cell occupancy, quadrant coverage, collinearity eigenvalue ratio, and bridge-pair suggestions wired; rerun on `M17`/`IR` locally to record baseline numbers |
| `[~]` | Quality-aware compositing and source provenance are validated | Physics-based ENU solar specular glare + drone self-reflection scoring, `qc_status_u8`, `selection_reason_u8`, `contamination_mask_u8`, `reflection_probability_f32`, `valid_observation_count_u16`, `uncertainty_std_f32`, and `source_index_u32` wired (never alters Float32 temps); **labeled PV glare dataset** still pending |
| `[~]` | COG passes an independent validator | `package_and_validate_cog.py` packages `orthomosaic_measured_cog.tif`, `orthomosaic_visual_blend_cog.tif`, `orthomosaic_continuous_cog.tif`, and optional offset-corrected COG; independent external `rio-cogeo` / GDAL CLI run pending locally |
| `[x]` | Coverage counts do not silently overflow; `NoData` and zero coverage are distinct | `coverage_u16.tif` saturating at `65535` (no wraparound) and `valid_observation_count_u16.tif` (independent ≥1.0 m baseline views) implemented |
| `[x]` | Uncertainty layer semantics are explicit | Explicitly labeled as Welford inter-image sample std (`uncertainty_std_f32.tif`), **not** total measurement uncertainty, in code, manifest, and docs |
| `[x]` | Production does not silently use mocks, synthetic measurements or unverified fallbacks | `RuntimeMode::Production` enforced; `--dem` / `--gcps` errors fail loudly; no fake geoid offset or fake model hashes |
| `[~]` | Quarantine and run manifest are deterministic and complete | Extended `run_manifest.json` includes full intrinsics, `source_code_sha256`, enum code tables, DEM/GCP/reflection/spatial/bridge/QA fields; local rerun pending |
| `[ ]` | Peak RSS, stage timings and installed footprint are measured on named hardware | Only warm-cache `M17` timing from prior revision exists (`8.63 min` warm / `~12.8 min` cold); post-upgrade RSS & binary footprint measurements pending |
| `[ ]` | Windows release package contains and documents all required runtime dependencies | Pending local Windows MSVC release build & packaging audit |
| `[ ]` | License inventory covers source dependencies, models, SDKs and bundled assets | `docs/MODEL_ARTIFACTS.md` flags unreviewed model licenses; full third-party notice bundle pending before release |
