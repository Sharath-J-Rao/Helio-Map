# Helio Map v1.0

![Helio Map M17 thermal orthomosaic preview](docs/preview_m17.png)

**Helio Map** turns supported radiometric drone imagery (DJI R-JPEG, FLIR radiometric JPEG and calibrated single-band TIFF) into:
1. A temperature GeoTIFF (**`orthomosaic_measured_cog.tif`**, `Float32 °C`, `NEAREST` sampling, `NoData = -9999.0`).
2. A viewable orthomosaic (**`orthomosaic_visual_blend_cog.tif`**, display-only narrow seam-collar blend).

> **Production roadmap:** See [docs/PRODUCTION_ROADMAP.md](docs/PRODUCTION_ROADMAP.md) for the dataset-independent plan, configuration model, performance and accuracy gates, multi-sensor validation matrix, and production release criteria. M17 is one benchmark only; it does not define global application defaults.

## Quick Start (3 steps)

1. Install Python dependencies and ensure `gdal_translate` / `gdalinfo` are on `PATH`:
   ```powershell
   pip install -r requirements.txt
   ```
2. Set `DJI_IRP_EXE` to your DJI Thermal SDK `dji_irp.exe` (or put it on `PATH`).
3. Run the production pipeline (or launch the local GUI with `launch_gui.bat`):
   ```powershell
   python sidecars\heliomap_pipeline.py --input-dir <folder_of_T_JPGs> --run-id demo_flight --gsd 0.10
   ```

## Input formats and configuration

- DJI radiometric JPEG uses the DJI Thermal SDK.
- FLIR radiometric JPEG uses the Flyr decoder and embedded thermogram metadata.
- Radiometric TIFF currently requires a single measurement band with valid units/calibration metadata or an explicitly supplied calibrated scale and offset.
- The GUI separates Upload and Runs, supports multi-file and folder selection, and exposes camera, TIFF, pose, focal-length, GSD and surface settings.
- Defaults are generic starting points. Camera, project and run settings are separate; detected metadata and approved profiles take precedence where applicable. Do not use M17 values as global defaults.

## How the pipeline works

- **Single production path:** `sidecars/heliomap_pipeline.py` (plus optional Rust vertical-slice core under `crates/`).
- **Content + settings hashed decode cache:** cached `.raw` frames are keyed by SHA-256 of image bytes **plus** emissivity, reflected temperature, humidity, and distance.
- **Matching across identical solar rows:** thermal frames go through a classic **Wallis adaptive filter** (`win=31`, strictly for feature detection/matching — never altering temperatures), followed by 8-thread SIFT + `cKDTree` spatial neighbor search + **GPS/IMU telemetry-gated 4-DOF similarity matching** to block periodic row aliasing.
- **Alignment solver:** two-stage sparse **3-DOF per frame (`e, n, yaw`) + 1 shared global scale** bundle adjustment (`scipy.optimize.least_squares`, `soft_l1`) with smooth per-strip yaw consistency and outlier tie pruning.
- **Unique run folders & strict COG validation:** each run creates a fresh output folder unless `--overwrite` is passed, and exits non-zero if `gdal_translate -of COG` or `rio-cogeo validate` fails.
- **Optional `--debug-layers`:** emits `orthomosaic_continuous_raw_f32.tif`, `estimated_fill_mask_u8.tif`, `coverage_u16.tif`, and `source_index_u32.tif`.

## Local GUI & security

Double-click **`launch_gui.bat`** (opens `http://127.0.0.1:8765/`):
- Strict `Host` and `Origin` checks (no wildcard CORS) and a per-session token required on API actions, previews, and downloads.
- Each upload batch saves into its own `files/inputs/flight_YYYYMMDD_HHMMSS/` folder.
- Pass `--emissivity`, `--reflected-temp`, `--humidity`, and `--distance` via CLI to record explicit radiometry settings in `run_manifest.json`.

## Measured benchmark (`M17` 300-frame subset, CPU-only, 8 cores / 15.9 GB RAM)

- **Clean ties:** `17,913` observations across `1,010` pairs (`491` outliers pruned).
- **Alignment residuals:** median `7.72 cm`, p90 `19.89 cm`, p99 `32.45 cm` (down from `89.09 cm` telemetry-only).
- **Runtime (cached decode):** `72.3 s` (`matching: 25.0 s`). **Note:** scaling linearly, `3,000` frames would take `~12 min` *before* decoding — the `< 10 min` target for `3,000` frames is **not** achieved yet.

## Lightweight 3D surface construction

The default `sparse-3d` mode triangulates a deterministic cap of already accepted image ties using the existing solved camera poses. It builds a compact median-height grid and applies reconstructed heights only near observed cells; unsupported areas use the flat-ground fallback. It adds no image decoding, feature extraction, dense matching, GPU requirement, or new runtime dependency. Use `--surface-model flat` to disable it. The manifest records `surface3d_s` and triangulation support metrics.

## Calibration, quality and developer diagnostics

Every completed processing run automatically writes:
- `quality_report.pdf` and `quality_report.html`: dataset completeness, camera/pose calibration, match graph, bundle-adjustment residuals, GPS corrections, sparse 3D coverage, radiometry caveats, raster coverage, COG validation, and stage timings.
- `frame_diagnostics.csv` and `camera_poses.csv`: per-frame GPS/optimized pose, yaw correction, keypoint count, matched-pair degree, tie incidence, render inclusion, and decoded-content fingerprint.
- `tie_network.csv`: per-frame-pair tie counts and residual distribution when BA residuals are available.
- `diagnostics.json`: machine-readable run manifest, code SHA-256 fingerprints, Python/platform/dependency versions, log warnings/errors, quality gates, and runtime bottleneck hints.
- `debug_bundle.zip`: compact LLM/developer evidence package. It includes logs, reports, CSV/JSON sidecars and previews, but deliberately excludes source thermal frames and full-size GeoTIFFs.

Failed runs also retain `failure_diagnostics.json` and a `debug_bundle.zip` with the return code, environment, error lines, log tail, quarantine information and any partial metadata artifacts.

The large-flight matcher uses a read-only memory-mapped raw-frame cache capped at 128 open frames. This avoids repeatedly reading the same decoded temperature raster for each matched frame pair without retaining the entire large flight in RAM. Cache hit/miss counts are recorded for later performance review. The report displays the existing calibration acceptance gates individually; it does not invent a composite accuracy score and clearly distinguishes tie consistency from absolute survey or temperature accuracy.

## Current honest limitations

- Uses a **2D flat-plane `3-DOF + global scale`** solver — not yet full 6-DOF 3D SfM + dense DSM like Pix4D/Metashape, so tilted single-axis tracker rows can still show small edge steps/splits across opposite-direction strips.
- Temperature accuracy has **not** yet been checked against calibrated ground reference targets (`temperature_accuracy_verified_vs_reference_targets: false` in `run_manifest.json`).
- Only DJI M3T R-JPEGs have been run on real flight data; other DJI/FLIR profiles in `crates/sensor-io/src/sensor_registry.rs` await sample parity tests.
- Experimental scripts are archived under `sidecars/archive/`.

## License

Dual-licensed under MIT OR Apache-2.0.
