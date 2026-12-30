# AGENTS.md — FeatherMap v17.3 Guardrails

1. **Workspace Isolation:** `crates/ortho-core` MUST remain 100% pure Rust (zero `ort`, `gdal`, `proj`, vendor SDK, network, or OS UI dependencies).
2. **Flat-Arena Data Layout:** Store frames, pairs, and observations in flat `Vec` arenas indexed by typed `u32` IDs (`ImageId(pub u32)`, `PairId(pub u32)`). Never use `Arc<Mutex<T>>` or cyclic pointer graphs.
3. **Strict Semantic Newtypes:**
   - Raw DN (`RawSensorDn(pub u16)`), calibrated temperature (`Celsius(pub f32)`), reflectance (`Reflectance(pub f32)`).
   - Keep `EllipsoidalM(pub f64)` and `OrthometricM(pub f64)` distinct.
   - Keep `RelativeDepth` completely separate — it MUST NEVER implement `ElevationSource`.
4. **Radiometric Defensibility:**
   - Never apply unconditional max-hold compositing.
   - `orthomosaic_measured_f32.tif` MUST use `NEAREST` (source-sample-preserving) with true `NoData` where no direct QC-eligible sample exists.
   - `orthomosaic_continuous_cog.tif` completes the AOI and MUST always pair with `estimated_fill_mask_u8.tif`.
   - `0.00°C` asserts **sample-transfer integrity** only, NOT absolute temperature accuracy.
5. **Honest Graph, Datum & Fallback Semantics:**
   - Overlap graph is **undirected** — use **connected components** (never call it Tarjan SCC).
   - Never substitute a coarse constant offset for EGM96.
   - Strict `RuntimeMode::Production` vs `RuntimeMode::Test` — **zero silent mock/synthetic fallbacks in production**.
6. **End-User Automatic `files/` Layout:** All inputs, outputs, cache, quarantine reports, logs, models, and runtime temp files live under `files/` so end users do not accidentally delete working files.
7. **File Size & Safety:** Keep every `.rs` file under 300 lines. Zero `.unwrap()` or `.expect()` in library paths (`crates/*/src/`); propagate errors via `thiserror` / `anyhow`.
8. **Verification Gate:** Every completed slice must pass `cargo fmt --all -- --check`, `cargo clippy --workspace --all-targets -- -D warnings`, and `cargo test --workspace`.
