# FeatherMap v17.3 — Phase 0A Feasibility Scorecard

**Date:** 2026-12-30  
**Target vertical slice:** DJI M3T R-JPEG → `Float32 °C` oracle → strip-first geometry → `orthomosaic_measured_f32.tif` (true NoData, `NEAREST`) + `orthomosaic_continuous_cog.tif` (GDAL-validated COG + `estimated_fill_mask_u8.tif`).

## Executive Decisions (Locked)

| Decision | Choice | Rationale |
| :--- | :--- | :--- |
| **DJI Radiometry** | **DJI Thermal SDK v1.7 (`dji_irp.exe`) isolated sidecar oracle** | Verified working on real M3T R-JPEG (`0x200`). Never guess proprietary binary R-JPEG layouts in pure Rust without SDK parity tests per camera model. |
| **COG Packaging** | **Option A: Rust tiled GeoTIFF + GDAL 3.9.1 `-of COG` sidecar** | `GDAL 3.9.1` is installed and produces verified `LAYOUT=COG`, `ZSTD`, `Overviews=2`. Avoids premature custom IFD/overview binary packing in Rust before Gate 2. |
| **Resampling Default** | **`NEAREST` for `orthomosaic_measured_f32.tif`** | Empirical 0.5 px shift on real M3T lost **3.039°C** peak hotspot under bilinear (`50.639°C → 47.600°C`). `measured` must preserve source samples (`+0.000°C` transfer delta). |
| **Continuity vs. Defensibility** | **Two separate primary rasters** | `orthomosaic_measured_f32.tif` uses true NoData (default for all downstream stats/thresholds). `orthomosaic_continuous_cog.tif` fills AOI gaps and always pairs with `estimated_fill_mask_u8.tif`. |
| **Reflection / Glare Detection** | **`EXPERIMENTAL` — excluded from baseline mosaic** | No labeled multi-view dataset with panel/tracker orientation exists yet. Baseline ships clean mask/status/provenance contracts (`qc_status_u8`, `source_index_u32`, `selection_reason_u8`). |
| **Python Linear-Stitch Oracle** | **Do not reuse `D:\Python_Projects\Stitcher\stitcher.py`** | It is an older RGB ORB+BEBLID stitcher referencing missing `config`/`utils` modules, not a radiometric M3T strip oracle. |

## Empirical Spike Results

| Spike | Status | Measured Evidence | Action / Gap |
| :--- | :--- | :--- | :--- |
| **1. DJI Thermal SDK M3T Decode** | `verified` | `D:\Python_Projects\DJI_sdk\dji_thermal_sdk_v1.7_20241205\utility\bin\windows\release_x64\dji_irp.exe` decoded `dataset\M3T\DJI_0001_R.JPG` (`640×512`, DIRP API `0x13`, R-JPEG `0x200`) to `1,310,720` bytes `Float32 °C` (`min=25.62°C`, `max=50.64°C`, `mean=32.32°C`, `0` NaN/Inf, exit `0`). | Wrap in isolated `sidecars/dji_oracle/`. |
| **2. Aerial M3T GPS/Gimbal Metadata** | `blocked` | `exiftool` on bundled `DJI_0001_R.JPG` shows only `Make=DJI`, `Model=M3T`, `FocalLength=9.1 mm`, `CreateDate=2022:07:23 15:12:19` — **no GPS or gimbal XMP tags**. | Need a real aerial M3T flight strip (with GPS + gimbal Euler XMP) for Phase 2 real-flight verification. |
| **3. COG Writer & Validator** | `verified` (with caveat) | `gdal_translate -of COG -co COMPRESS=ZSTD -co BLOCKSIZE=256 -co OVERVIEW_RESAMPLING=NEAREST` produced `LAYOUT=COG`, `COMPRESSION=ZSTD`, `INTERLEAVE=BAND`, `NoData=-9999.0`, `Overviews=2`. | `gdalinfo` reported `Cannot find proj.db`. Sidecar must explicitly set `PROJ_DATA` / `PROJ_LIB` (e.g., from `pyproj`/`rasterio`) before claiming exact EPSG tags. |
| **4. Resampling Benchmark (`NEAREST` vs `BILINEAR`)** | `verified` | Real M3T `Float32` shifted `(0.5, 0.5) px`: `NEAREST` peak `50.639°C` (`+0.000°C`), grad `0.1026`; `BILINEAR` peak `47.600°C` (`-3.039°C`), grad `0.0687` (`-33%`). | Lock `NEAREST` as default for `measured`. Allow optional feathered/bilinear preview only on a separate non-measurement layer. |
| **5. Existing Python Stitcher Oracle** | `deferred` / `rejected` | `D:\Python_Projects\Stitcher\stitcher.py` uses RGB ORB+BEBLID and imports missing `config` & `utils`. | Do not treat as oracle. Build clean `ortho-core` synthetic known-coordinate strip tests first. |
| **6. Reflection / Glare ML** | `experimental` | No labeled multi-view solar PV reflection dataset on disk. | Defer ML to Phase 4 after labeled dataset collection. |
| **7. Local Dev Environment** | `blocked` (Rust missing) | `git 2.56.0`, `Python 3.10.11` (`numpy`, `cv2`, `rasterio`, `scipy`, `pyproj`, `onnxruntime`), `GDAL 3.9.1`, `rio`, `exiftool.exe`, `winget` present. `cargo`, `rustc`, `cmake`, `cl.exe` **not in PATH**. | Phase 0B: install Rust (`rustup`) + verify MSVC linker before compiling `feathermap`. |
| **8. `RelativeDepth` / `PROJ` / `ONNX`** | `deferred` | Per v17.3, `RelativeDepth` must never implement `ElevationSource`; fake EGM96 offsets are prohibited; ONNX matching/SAP-GSP/SIMD wait until Gate 2. | Keep deferred behind explicit type boundaries. |
