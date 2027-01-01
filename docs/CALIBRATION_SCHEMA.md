# Calibration Schema & Optics Reference (`FeatherMap v17.3` §4.2, §4.3, §4.6)

This document defines Helio Map's radiometric and camera-calibration inputs, unit contracts, and honest missing-input rules.

## 1. Thermal Radiometric Calibration Inputs

Each decoded frame stores a calibration record alongside its immutable `Float32` temperature array (`Celsius` / `Kelvin`) and explicit `NoData` (`-9999.0`). Display proxies (8-bit Wallis-filtered images) are **never** written into scientific rasters.

| Field | Units | DJI SDK v1.7 Bounds | Notes |
| :--- | :--- | :--- | :--- |
| `emissivity` | unitless (0–1) | `[0.10, 1.00]` | Clamped and hashed into `decode_settings_hash` |
| `reflected_temp_c` | `°C` | `[-40.0, 500.0]` | Reflected apparent background temperature |
| `humidity_pct` | `% RH` | `[20.0, 100.0]` | Relative atmospheric humidity |
| `distance_m` | `m` | `[1.0, 25.0]` | Target distance; flights above `25 m` clamp explicitly and log a warning |
| `ambient_temp_c` | `°C` | sensor-dependent | Supported in FLIR Planck record (`flir_planck.rs`); optional for DJI SDK |
| `optics_transmission` | unitless (0–1) | sensor-dependent | External window/lens transmission when present |
| `sensor_profile` | string | — | Exact model + firmware tag (see `docs/sensor_support_matrix.md`) |
| `calibration_method` | string | — | e.g., `dji_irp_v1.7`, `flir_planck_r1_r2_b_f_o` |
| `decode_settings_hash` | hex | — | Content-hash key partitioning decoded Float32 cache |
| `temperature_accuracy_verified_vs_reference_targets` | bool | — | Must stay `false` until verified against calibrated blackbody / reference targets |

### Missing-Input & Honesty Rules
- Missing or unsupported calibration inputs **never** silently claim full calibration; the pipeline logs a warning or quarantines the frame (`quarantined_frames.json`).
- `0.00°C` reprojection consistency proves **exact source-sample transfer only** — it does **not** verify absolute temperature accuracy.

## 2. Camera Intrinsics & Brown-Conrady Distortion (`k1, k2, p1, p2, k3`)

Helio Map follows the exact OpenCV `projectPoints` / `calibrateCamera` and DJI XMP `drone-dji:DewarpData` convention implemented in both Rust (`crates/ortho-core/src/brown_conrady.rs`) and Python (`sidecars/camera_distortion.py`):

### DJI XMP `DewarpData` Format
```text
YYYY-MM-DD;fx,fy,cx_offset,cy_offset,k1,k2,p1,p2,k3
```
Where `(cx_offset, cy_offset)` are measured from the image center:
```text
cx = image_width  / 2 + cx_offset
cy = image_height / 2 + cy_offset
```

### Forward Distortion (normalized coordinates `(xu, yu) -> (xd, yd)`)
```text
r^2 = xu^2 + yu^2
L(r) = 1 + k1*r^2 + k2*r^4 + k3*r^6
xd = xu * L(r) + 2*p1*xu*yu + p2*(r^2 + 2*xu^2)
yd = yu * L(r) + p1*(r^2 + 2*yu^2) + 2*p2*xu*yu
u  = cx + xd * fx
v  = cy + yd * fy
```

### Fold-Back Monotonicity Guard
Radial distortion folds inward when:
```text
d(r * L(r)) / dr = 1 + 3*k1*r^2 + 5*k2*r^4 + 7*k3*r^6 <= 0
```
Rays violating monotonicity are rejected in forward projection, undistortion, lag estimation, measured render, reprojection check, and seam-blend passes.

### Undistortion (Inverse)
Both Rust (`BrownConrady::undistort`) and Python (`undistort_scalar`, `undistort_norm_np`) solve the inverse with an **analytic 2×2 Jacobian Newton-Raphson solver** with determinant guard (`|det(J)| >= 1e-12`) and residual convergence check.

### Intrinsics Priority (`--fx-source auto`)
1. `dji_xmp_dewarp_data` (parsed from frame XMP, includes `calibration_date`, `fx`, `fy`, `cx`, `cy`, `k1, k2, p1, p2, k3`).
2. Documented nominal thermal DFOV profile for recognized camera model (plus approved learned `k1` profile if `--use-calibration-memory`).
3. Explicit manual fallback (`--fx`, `--k1`).

## 3. Elevation & Vertical Datum Semantics
- `EllipsoidalM`, `OrthometricM`, `MetricDepthM`, and `GroundElevationM` remain distinct types in `crates/ortho-core`.
- `RelativeDepth` (e.g., monocular Depth Anything V2 Small) **never** enters metric raycasting.
- External DEMs supplied via `--dem` must carry valid CRS metadata; Helio Map centers elevations to the site median elevation so they stay consistent with DJI `RelativeAltitude` (AGL) without substituting a fake constant EGM96 geoid offset.
