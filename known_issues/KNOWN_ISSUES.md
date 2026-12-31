# Helio Map v1.0 — Known Issues, Root Causes & Benchmarks

Generated: `2026-12-31`  
Repo HEAD: `3fb909f` (`main`)

---

## 1. M17 Multi-Strip Solar Farm (`m17_full_2950_v2` — 2,950 frames, `EPSG:32613`)

### Observed visual defects (see `m17_full_2950_v2_preview_blend.png`)
- **S-curve bending ("wavy" tracker rows):** Adjacent parallel tracker rows bow sideways instead of staying strictly straight north-to-south.
- **Lateral kinks, breaks & sheared rows:** Sharp horizontal shifts of `~0.5–1.5 m` where northbound and southbound flight strips meet.
- **Pinched-out / shifted table segments:** Local sections where a tracker table jumps laterally across a strip seam and leaves a narrow dark gap or double-edge.

### Measured metrics (`m17_full_2950_v2_run_manifest.json`)
- Frames ingested / quarantined: `2,950` / `0` (`1` connected component)
- Ties matched: `86,266` across `9,261` pairs (`pruned: 10,497`, `eLoFTR fallback: 0`)
- Residual before → after BA: `69.08 cm → med 8.86 cm, p90 24.47 cm, p99 51.59 cm` (`global_scale = 1.0497`)
- GPS shift median / max: `1.481 m` / **`8.765 m`** (earlier with `w_pos_f = 0.35`: `4.458 m` / `23.009 m`)
- Tie-point temp diff: `med 0.77°C, p90 2.30°C, max 22.08°C`
- Offset correction: `med 0.96°C → 0.94°C, p90 2.95°C → 2.88°C`
- Reprojection consistency check: `0.000000°C` (`5,001` px checked; note: uses same poses, does not measure alignment/accuracy)
- **Measured runtime:**
  - Warm cache: **`495.02s` (`8.25 min`)** (`metadata 7.8s, decode/cache 7.6s, matching 238.2s, BA 110.4s, render 90.9s, COG 39.4s`)
  - Cold start (incl. `dji_irp.exe` decode): **`~12.4 min`** (prior full cold run was `17.64 min` before `--max-features 450 --ties-per-pair 8`)

### Root causes
1. **3-DOF solver cannot absorb opposing pitch/roll error between flight lines:**
   - Current `solve_ba()` optimizes only `(e, n, yaw)` + `1` shared global scale, assuming XMP `GimbalPitchDegree` / `GimbalRollDegree` are exact.
   - Even `1°–2°` of roll bias or wind-driven gimbal lag shifts rows **`~1.0–1.5 m` in opposite directions** on northbound vs. southbound strips. Forcing them together with `(e, n, yaw)` shears strips into S-curves and sideways jumps.
2. **Cross-strip tie imbalance:**
   - `cand_pairs` picks at most `6` neighbors per frame (`idxs[:6]`) and favors sequential frames (`j == i + 1`). Along-strip ties dominate while cross-strip ties between parallel flight lines are sparse/uneven.
3. **Repeating-row snapping inside the `2.2 m` GPS gate:**
   - Repeating single-axis tracker rows look nearly identical. A `2.2 m` gate allows sparse cross-strip pairs to lock onto the wrong tracker edge and pull a strip laterally.

---

## 2. IR Low-Altitude Rooftop (`test_ir_v2` — 354 nadir frames, 17 oblique quarantined, `EPSG:32610`)

### Observed visual defects (see `test_ir_v2_preview_measured.png`)
- **1–2 px diagonal steps & breaking across repeating roof solar rows** (especially near skylights, the recessed courtyard/atrium drop, and roof tier changes).
- **Slanted/sheared edges** and perimeter seam breaks along the roof parapet.

### Measured metrics (`test_ir_v2_run_manifest.json`)
- Altitude: `22.42–22.73 m` (`med 22.56 m`, pitch `-90.0°` to `-89.9°`, roll `0.0°`)
- Residual before → after BA: `62.21 cm → med 6.79 cm, p90 16.25 cm, p99 30.86 cm` (`global_scale = 0.9145`)
- Tie-point temp diff: `med 0.39°C, p90 1.71°C, max 25.96°C`
- `k1` sweep (`60` frames): `k1 = -0.20` gave best `p90` (`12.72 cm`) and `p99` (`21.96 cm`).
- Runtime (cached): `97.59s` (`matching 27.4s, BA 38.1s`).

### Root causes
1. **Single flat-plane (`z = 0`) projection cannot rectify 3D rooftop parallax** (elevated solar arrays, skylights, parapets, panel tilt).
2. **`NEAREST` nadir-Voronoi switching** exposes sub-decimeter / `1–2 px` residual error as crisp visible steps wherever a seam crosses repeating panel rows.
3. **Unmodeled full Brown-Conrady calibration** (`fx, cx, cy, k1, k2, p1, p2`) and absence of per-camera 6-DOF poses.

---

## 3. Fixed in Current HEAD (`3fb909f`)
- **4.97–5.99 m BA-to-renderer rotation bug fixed** (`build_pitch_roll_matrix()` shared between `build_r_c2w()` and `solve_ba()`, verified `0.00000000 cm` mismatch across all pitch/roll/yaw).
- **`float64` render-loop coordinate math** (eliminated `0.28–0.40°C` pixel-boundary rounding mismatch; independent check back to `0.000000°C`).
- **Hybrid `eLoFTR` ONNX fallback wired** (`--matcher hybrid|sift|eloftr`, `files/models/eloftr.onnx` verified live on CPU: `909` matches, `6.70s/pair`).
- **Warm-cache 2,950-frame `M17` runtime under 10 min** (`8.25 min` via `--max-features 450 --ties-per-pair 8`).
- **Right-edge bow reduced 3×** (`gps_shift_max_m`: `23.01 m → 8.77 m`).

---

## 4. Recommended Next Steps
1. **Option 1 — Upgrade Helio Map's solver (`sidecars/heliomap_pipeline.py`):**
   - Add shared **roll/pitch boresight + per-strip tilt correction** (eliminates opposite-direction shear between northbound/southbound strips).
   - Reserve explicit **cross-strip neighbor quota** (e.g., `3` along-strip + `4` cross-strip pairs/frame).
   - Tighten cross-strip edge-shift gate (`1.0–1.2 m`) and add per-strip colinearity regularization.
2. **Option 2 — Full 6-DOF SfM geometry backend (`COLMAP` / `OpenSfM` / `OpenDroneMap`):**
   - Solve true 6-DOF camera poses + Brown-Conrady (`k1, k2, p1, p2`) + metric DSM in a mature SfM engine, then use Helio Map to project untouched raw radiometric °C pixels onto that surface.
3. **Remaining external/validation gaps:**
   - Surveyed GCPs + withheld checkpoints.
   - Calibrated ground thermal reference targets (temperature accuracy not yet field-verified).
   - Real-flight parity tests for non-M3T DJI & FLIR cameras.
