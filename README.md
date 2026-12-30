# Helio Map — Radiometric Thermal Orthomosaic Engine (v17.3)

**Helio Map** (`heliomap`) is a lightweight, CPU-first, radiometrically defensible thermal orthomosaic engine built in **Rust** (`ortho-core`, `sensor-io`, `cli`) with isolated sidecars for vendor SDK decoding, COG validation, camera self-calibration, and a local modern web GUI.

- **Release binary:** `target/release/heliomap.exe` (**~3.8 MB**)
- **Automatic end-user layout:** Everything lives inside `files/` (`inputs/`, `outputs/`, `cache/`, `quarantine/`, `logs/`, `runtime/`, `models/`) so users never accidentally delete working artifacts.
- **Verified real-flight benchmark:** 371 real DJI M3T aerial frames (`354` nadir stitched, `17` oblique quarantined) → **`EPSG:32610`** Cloud-Optimized GeoTIFF validated by both **GDAL 3.9.1** and **`rio-cogeo validate`**.

## Alignment Progression (Measured on 354 Real M3T Frames)

| Stage | Median Residual | P90 Residual | Notes |
| :--- | :--- | :--- | :--- |
| Telemetry-Only | `57.30 cm` | — | Raw GPS + nominal `fx = 758.33 px` |
| SIFT + RANSAC Translation | `5.10 cm` | `18.10 cm` | `818` inliers, `3.91 m` global drift |
| 4-DOF Similarity BA (`k1 = 0.0`) | `4.36 cm` | `11.10 cm` | Self-calibrated `fx = 819.25 px`, `0.48 m` GPS lock |
| 4-DOF BA + Radial Undistort (`k1 = -0.20`) | **`3.62 cm`** | **`10.34 cm`** | `13,275` tie-points, `350 / 354` frames |
| 8-DOF Planar Homography + `k1 = -0.20` | `6.47 cm` | **`16.99 cm`** (from `35.53 cm`) | `23,628` tie-points, `669` edges |

## Key Architectural Guarantees (v17.3)

- **Pure-Rust `ortho-core`:** Zero `ort`, `gdal`, `proj`, vendor SDK, or UI dependencies.
- **Defensible dual-raster outputs:**
  - `orthomosaic_measured_cog.tif` — authoritative scientific `Float32 °C` raster (`NEAREST` source-sample preserving, true `NoData = -9999.0`).
  - `orthomosaic_continuous_cog.tif` — AOI-complete mosaic always paired with `estimated_fill_mask_u8.tif`.
  - Provenance sidecars: `coverage_u16.tif`, `source_index_u32.tif`, `qc_status_u8.tif`, `selection_reason_u8.tif`, `run_manifest.json`, `quarantined_frames.json`.
- **Honest semantics:** `RelativeDepth` cannot implement `ElevationSource`; no unconditional max-hold compositing; undirected connected components; strict `Production` vs. `Test` modes with zero silent mock fallbacks.
- **Supported sensor registry (`sensor-io`):** 9 DJI thermal models (`M3T` verified on real flight; `M3TD`, `M30T`, `M4T`, `H20T`, `H20N`, `H30T`, `M2EA`, `XTS` registered as candidates awaiting parity) + 6 FLIR models (`Vue Pro R`, `Duo Pro R`, `Hadron 640R`, `TZ20-R`, `XT2`, `XT`) with strict Planck calibration validation.

## Quick Start

### Launch the GUI
Double-click **`launch_gui.bat`** (opens **http://127.0.0.1:8765/**):
- Drag-and-drop DJI/FLIR frames into `files/inputs/`
- Pan/zoom interactive thermal canvas (`Fit`, `1:1`, cursor pixel readout, thermal colorbar + `NoData` legend)
- One-click **Build Orthomosaic**, **Cancel Running Job**, and downloadable COG/mask chips
- Dark-first theme with Light/Dark toggle, live pipeline stepper, and native `<dialog>` inspectors

### Run from CLI
```powershell
.\run_heliomap.bat --mode test
.\target\release\heliomap.exe --workspace-root . --mode production --run-id my_flight --metadata-csv files\cache\ir_poses_k1.csv --gsd 0.10 --fx 819.25 --k1=-0.20
```

### HelioRise Connector API (`v1.0`)
See [docs/heliorise_connector.md](docs/heliorise_connector.md) for CORS-enabled endpoints under `/api/v1/heliorise/*`.

## Verification Gates
```powershell
cargo fmt --all -- --check
cargo clippy --workspace --all-targets -- -D warnings
cargo test --workspace
cargo build --release --bin heliomap
```

## License
Dual-licensed under MIT OR Apache-2.0.
