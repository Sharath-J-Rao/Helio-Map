# Benchmark Protocol & Reference Workloads (`FeatherMap v17.3` §1.3, §11.1, §11.5)

Engineering targets (`3,000` images in `< 10 min` on 16-core CPU, `< 4 GB` peak RSS, `< 25 MB` stripped native binary, `< 80 MB` default package) remain **provisional** until measured and logged on identified hardware.

## 1. Dataset Classes

| Class | Name | Contents | Current Status |
| :--- | :--- | :--- | :--- |
| **Dataset A** | Synthetic Controlled | Generated poses, known flat/sloped geometry, controlled yaw/pitch/roll bias, injected hotspots, corrupt frames & `NoData` masks | Partially covered by Rust unit/contract tests (`crates/ortho-core/tests/v17_3_contracts.rs`) |
| **Dataset B** | Real Operational Flights | Real DJI `M3T` (`IR`, `M17`), plus FLIR/Sentera/non-`M3T` DJI samples with low/high overlap & turnaround frames | `M3T` available locally (`IR` = 354 frames, `M17` = 2,950 frames); non-`M3T` & labeled glare sets **pending** |
| **Dataset C** | Independent Ground Truth | Surveyed GCPs/withheld checkpoints (`--gcps`), calibrated blackbody / reference target temps, human-labeled glare vs true-hotspot masks | **Pending** external field survey data |

## 2. Recorded Historical Baselines (Local Host)

> Note: These numbers are from prior local runs **before** the `2026-12-31` v17.3 geometry/QA upgrades and must be re-run locally after pulling. They are **not** cloud-container measurements.

| Run ID | Dataset | Frames | Mode | Total Wall Time | Tie Residual (med / p90 / p99) | Reproj Transfer Check | Notes |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| `m17_full_2950_v4` | `Data/M17/PTCYNp9nn1` | 2,950 | Warm cache | **517.57 s (`8.63 min`)** | `9.71 / 26.85 / 62.73 cm` | `0.000000°C` (`5,002 px`) | Cold decode adds `~4.15 min` (`~12.8 min` total); `1` comp; `-1.00 m` lag |
| `test_ir_v3` | `Data/IR` | 354 | Warm cache | `61.30 s` | `7.06 cm` med | `0.000000°C` | Sample-transfer consistency only, **not** field temperature accuracy |

## 3. Required Fields for Every Published Benchmark
1. CPU exact model, physical cores, logical threads, RAM capacity, OS, compiler/Python versions, and Cargo features.
2. ONNX Runtime version, execution provider, model revision/SHA-256 (if enabled), and whether depth/matcher ran per-frame, per-pair, or cached.
3. Exact image count, image dimensions, file type, camera model, overlap-pair count, DEM/GCP usage, output extent, and GSD.
4. Separate **cold-start** vs **warm-cache** timings, per-stage wall-clock breakdown (`metadata_s`, `decode_s`, `matching_s`, `surface3d_s`, `bundle_adjust_s`, `render_s`, `cog_package_s`, `report_generation_s`).
5. Peak RSS (steady-state & peak), temporary disk usage, and output byte size.
6. Package footprint breakdown (stripped binary, dynamic libraries, default weights, optional weights, installer assets).
