# Helio Map v1.0 — Known Issues & Status (`1665eea`)

Last updated: `2026-12-31` (after full `2,950`-frame `M17` run `m17_full_2950_v4`).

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
1. **3D parallax / flat-plane projection (`z = 0`):**
   - Tilted single-axis solar tracker rows (`M17`, ~2 m high) can clip slightly when a strip seam lands directly on a panel row.
   - Low-altitude 3D rooftops (`IR`) show steps around skylights and recessed courtyards.
   - **Fix path:** true orthorectification using a DSM / panel-height surface (`COLMAP` 6-DOF SfM via `sidecars/sfm_backend.py` when installed, or RGB-driven geometry if paired `*_V.JPG` exists).
2. **Mild upper-right row wave on `M17` (`gps_shift_max_m = 9.127 m`):**
   - Flat-plane 3-DOF BA over `620 m × 290 m` with repeating thermal solar rows and no GCPs still shows gentle bow/wobble on a few upper-right rows.
3. **Cold-start `< 10 min` target for 3,000+ frames:**
   - Warm cache meets `< 10 min` (`8.63 min`), but cold `dji_irp.exe` decode adds `~4.15 min` (`~12.8 min` total).
4. **End-to-end Rust production pipeline:**
   - Rust crates exist and compile, but production stitching still runs in Python (`sidecars/heliomap_pipeline.py`).
5. **External binaries & ground truth not yet present on this PC:**
   - `colmap`, `opensfm`, and `odm` are not installed.
   - No surveyed GCPs or calibrated thermal ground reference targets checked yet.
   - Non-`M3T` DJI/FLIR sensors remain `Candidate` tier pending real-flight sample parity tests.
6. **Learned ONNX models:**
   - `eLoFTR` ONNX is CPU-tested; `MINIMA-LightGlue`, `Depth Anything V2 Small`, and `AnyThermal` are not yet wired into production inference.

## What Was Reverted / Fixed
- Reverted the broken `6095be3` → `8fd81a5` boresight/strip-first path that introduced a `24.5 m` alternating N–S staircase and `12°` sawtooth borders on `M17`.
- Built cleanly on top of **`3fb909f`**: auto opposing-pass GPS-lag compensation (`-1.00 m` on `M17`), 1-frame turnaround buffer, stronger end-of-strip anchor, and symmetric aisle-aware seam weighting.
