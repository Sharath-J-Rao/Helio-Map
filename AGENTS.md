# AGENTS.md — Helio Map (v17.3 Architecture Guardrails)

1. **Workspace Isolation:** `crates/ortho-core` MUST remain 100% pure Rust (zero `ort`, `gdal`, `proj`, vendor SDK, network, or OS UI dependencies).
2. **Flat-Arena Data Layout:** Store frames, pairs, tie points, and tracks in flat `Vec` arenas indexed by typed `u32` IDs (`ImageId`, `PairId`, `TiePointId`, `TrackId`). Never use `Arc<Mutex<T>>` or cyclic pointer graphs.
3. **Strict Semantic Newtypes:**
   - Raw DN (`RawSensorDn(pub u16)`), calibrated temperature (`Celsius(pub f32)`, `Kelvin(pub f32)`), reflectance (`Reflectance(pub f32)`).
   - Keep `EllipsoidalM(pub f64)`, `OrthometricM(pub f64)`, `MetricDepthM(pub f64)`, and `GroundElevationM(pub f64)` distinct.
   - Keep `RelativeDepth` completely separate — it MUST NEVER implement `ElevationSource`.
4. **Radiometric & Selection Defensibility:**
   - Never apply unconditional max-hold compositing and never rank by temperature before contamination/validity exclusion.
   - Matching images (e.g., Wallis-filtered grayscale) are NEVER used for temperature output.
   - `orthomosaic_measured_f32.tif` uses `NEAREST` with true `NoData` where no direct QC-eligible sample exists.
   - Continuous outputs pair with `estimated_fill_mask_u8.tif`.
   - `0.00°C` asserts **sample-transfer consistency** only, NOT absolute temperature accuracy.
5. **Honest Graph, Datum & Fallback Semantics:**
   - Overlap graph is **undirected** — use **connected components** (never call it Tarjan SCC).
   - Never substitute a coarse constant offset for EGM96.
   - Strict `RuntimeMode::Production` vs `RuntimeMode::Test` vs `RuntimeMode::Preview` — **zero silent mock/synthetic fallbacks in production**.
   - Synthetic test results are NEVER reported as field accuracy.
6. **End-User Automatic `files/` Layout:** All inputs, outputs, cache, quarantine reports, logs, models, and runtime temp files live under `files/`.
7. **File Size & Safety:** Prefer `.rs` files under ~300 lines (review warning, not a hard blocker). Zero `.unwrap()` or `.expect()` in library paths (`crates/*/src/`); propagate typed errors via `thiserror` / `anyhow`.
8. **Verification Gate:** Every completed slice must pass `cargo fmt --all -- --check`, `cargo clippy --workspace --all-targets -- -D warnings`, and `cargo test --workspace`.
