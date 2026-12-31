# Helio Map Production Roadmap

**Document status:** Implementation roadmap  
**Policy date:** 2027-01-01  
**Repository:** [Sharath-J-Rao/Helio-Map](https://github.com/Sharath-J-Rao/Helio-Map)  
**Primary product goal:** A production-grade, sensor-independent thermal mapping application that preserves radiometric values, provides defensible geometry, and remains fast and memory-bounded on large flights.

---

## 1. Product direction

Helio Map must become a reusable product, not a pipeline tuned to one camera, one site, or one flight pattern.

The M17 dataset is one valuable regression and performance benchmark. It is not the application's reference configuration, default camera, default resolution, default GSD, default altitude, default coordinate system, or universal acceptance threshold. Other independent datasets must be used to prove generalization.

### Non-negotiable engineering principles

1. **Accuracy before appearance.** The measured-temperature raster is authoritative. Display enhancement and seam blending must never silently alter measured temperature values.
2. **Performance without weakened quality gates.** Do not improve speed by dropping valid frames, corner coverage, accepted ties, nodata checks, calibration checks, or geometric constraints without a recorded and measured reason.
3. **Detect first; fall back explicitly.** Use real image metadata, camera specifications and approved calibration. Missing values must be surfaced and handled through visible, editable fallbacks. Never silently assume a DJI M3T or another camera.
4. **Configuration, not constants.** Global defaults, camera profiles, project settings and per-run overrides are separate layers. Every run stores an immutable snapshot of the effective settings.
5. **Bounded resources.** Large flights must be processed with bounded RAM, disk cache, open-file count and concurrency. Full-flight imagery must not be loaded into memory.
6. **Reproducibility.** Each output records source fingerprints, code revision, decoder, calibration source, settings, environment, stage timings and validation status.
7. **Honest validation.** CI success, a successful pipeline run, internal tie residuals, independent geospatial accuracy and absolute temperature accuracy are different levels of evidence.

## 2. Configuration architecture - no M17-specific defaults

Use four distinct configuration layers.

| Layer | Owns | Rules |
|---|---|---|
| Global application defaults | Safe generic defaults, worker policy, output behavior | Must not encode M17-specific camera, optics, altitude, GSD or site settings |
| Camera profile | Manufacturer, model, thermal sensor, resolution, lens/optics, focal length, distortion, supported metadata and approved calibration | Match by sensor identity and resolution; do not silently reuse another model's profile |
| Project profile | Project CRS preference, output organization, quality/performance preference, project-specific survey or radiometric settings | Explicitly selected and stored per project |
| Run snapshot | Actual input inventory, detected metadata, chosen profile, effective parameters, explicit overrides and code/decoder fingerprints | Immutable after run starts; saved with every output |

### Profile matching and learning rules

- Identify a camera using the strongest available identity: manufacturer/model, thermal sensor, image dimensions, lens identity and relevant firmware metadata.
- Resolution is part of profile identity. A profile for a different sensor resolution is not silently treated as equivalent.
- Prefer an approved learned calibration only when its identity matches and its quality gates pass.
- Then use a manufacturer-published thermal field-of-view / focal specification when available.
- Otherwise use an explicitly editable manual fallback and mark the optics as uncalibrated.
- A good run does not automatically become a trusted profile. Profile updates require explicit approval, traceable evidence and version history.
- A profile learned on one site may be reused only for the same camera identity; site-specific alignment or timing corrections belong to the project/flight, not the global camera profile.
- Store profile provenance, approval state, training runs, parameters, acceptance metrics and rollback history.

## 3. Supported input and output contract

### Inputs

| Input family | Intended path | Acceptance conditions |
|---|---|---|
| DJI radiometric JPEG / R-JPEG | DJI Thermal SDK | Radiometric payload is present; SDK executable and decode settings recorded; output is validated float32 Celsius |
| FLIR radiometric JPEG | Flyr / supported FLIR thermogram decoder | Embedded thermogram and required Planck metadata are present; unsupported visual-only JPEGs are rejected as radiometric data |
| Radiometric TIFF | Rasterio/GDAL plus tags or explicit calibration | Single measurement band in the current implementation; units, scale/offset, Planck metadata, mask and nodata are respected |
| Other radiometric TIFF layouts | Future adapter extension | Add only with a verified sample and documented band/metadata semantics |

Raw digital counts must never be labelled Celsius without trustworthy calibration. Palette images, screenshots and display-rendered RGB images are not radiometric measurements.

### Canonical decoded-frame contract

Every supported decoder must produce:

- two-dimensional float32 temperature values in degrees Celsius;
- an explicit invalid/nodata mask;
- width, height, source format, decoder name and decoder version;
- radiometric parameters and their source;
- camera and pose metadata with per-field provenance;
- a source-content hash and deterministic decode-cache key.

Invalid input samples must remain invalid through feature extraction, tie-temperature diagnostics and measured rendering. Nodata sentinels must not contaminate image normalization, gradients, matching, temperature statistics or output coverage.

### Outputs

- Authoritative measured-temperature COG, float32 Celsius, nearest-neighbour sample transfer and explicit nodata.
- Clearly labelled display-only visualization product.
- Grid georeferencing and run manifest.
- Per-frame pose/diagnostic and tie-network evidence.
- PDF and HTML quality report, diagnostics JSON and plain-text copy/paste handoff.
- Compact debug bundle that excludes original imagery and full-size rasters by default.
- Optional sparse 3D products and confidence/support layers, without presenting unsupported areas as reconstructed terrain.

## 4. Implementation roadmap

The phases are ordered by dependency and risk. A phase is complete only when its acceptance conditions are evidenced on the required datasets. Do not declare a phase complete solely because its code exists.

### Phase 0 - Establish trusted baselines and evidence

**Priority:** P0 - prerequisite

**Work**
- Create a versioned benchmark registry with dataset ID, source location, input inventory/hash, camera identity, sensor resolution, flight conditions, GSD, available control points and validation status.
- Preserve a known-good baseline for each dataset and software release.
- Record cold-cache and warm-cache runs separately.
- Capture stage time, peak RAM, peak working set, cache I/O, output dimensions, valid-pixel coverage, frame acceptance/quarantine, graph connectivity, tie residuals and independent checkpoints.
- Define dataset-specific validation thresholds from independent references; do not copy one dataset's threshold to another.

**M17 role**
- Keep M17 as one large DJI benchmark and regression fixture.
- The Box folder currently contains 2,950 JPEG frames (approximately 3.84 GB).
- The available saved manifest describes a 643-frame run named `m17_4lines_pr1`, not a verified full 2,950-frame acceptance run. That manifest records 122.75 seconds total, 23,002 tie observations, 8.75 cm median BA residual and 23.23 cm P90 residual. It used flat-plane geometry.
- These figures are a historical comparison point only. They are not global defaults, universal pass criteria, or evidence of absolute survey/temperature accuracy.

**Deliverables**
- `benchmarks/README.md`, dataset registry schema and per-dataset benchmark records.
- A reproducible benchmark command and machine-readable baseline summaries.
- Baseline evidence linked to the exact code revision and run manifest.

**Exit gate**
- At least one baseline is reproducible end to end.
- M17 and at least one independent non-M17 dataset are registered.
- All benchmark metrics clearly identify what they prove and what they do not prove.

### Phase 1 - Harden ingestion and metadata

**Priority:** P0

**Work**
- Complete a single ingestion layer for DJI, FLIR and radiometric TIFF.
- Validate file identity, corruption, duplicate content, dimensions, orientation and supported payload.
- Detect mixed cameras, mixed sensors and inconsistent resolutions before processing; offer clear splitting guidance.
- Preserve GPS, altitude, yaw, pitch and roll independently with explicit source/provenance.
- Distinguish absent metadata, invalid metadata, user override and manufacturer-derived values.
- Make multi-file upload, folder upload, relative-path preservation, retries, resume/retry of failed files and upload integrity checks reliable.
- Provide a preflight summary before a long run.

**Deliverables**
- Format adapter interface and decoder conformance tests.
- Metadata schema and validation report.
- Upload manifest with file count, bytes, hashes, duplicate/error state and preserved folder paths.

**Exit gate**
- DJI R-JPEG, FLIR radiometric JPEG and radiometric TIFF samples pass decoder checks.
- Corrupt, visual-only and uncalibrated inputs fail with actionable messages.
- No silently invented camera, pose or temperature values.
- Large uploads do not require one giant in-memory multipart request.

### Phase 2 - Camera profiles and configuration model

**Priority:** P0

**Work**
- Implement generic application defaults separate from camera profiles, project profiles and run snapshots.
- Make all meaningful processing parameters editable in the GUI and CLI.
- Add camera identity resolution and exact profile matching.
- Implement calibration approval, profile versioning, provenance display and rollback.
- Define clear precedence: explicit run override, project setting, approved exact-match camera profile, published specification, generic fallback.
- Show the effective values and source for each important parameter before the run starts.

**Deliverables**
- Versioned configuration schema and migration support.
- Profile registry with exact identity matching.
- Effective-configuration preview and immutable run snapshot.

**Exit gate**
- A new camera does not inherit M17 values.
- Unknown optics/pose fields are visible and require safe fallback handling.
- Settings survive application restart and release upgrades without silent reset.
- One run's calibration changes do not mutate unrelated projects.

### Phase 3 - Geometry and camera model correctness

**Priority:** P0

**Work**
- Audit coordinate conventions, unit conversions, CRS selection and local-versus-absolute coordinates.
- Use one consistent camera pose and projection convention for image footprints, tie matching, bundle adjustment, 3D construction, measured rendering, blend rendering and validation.
- Improve camera intrinsics and distortion handling with explicit confidence and provenance.
- Add telemetry timestamp/position-lag diagnostics without treating a fitted lag as ground truth.
- Improve graph robustness, cross-strip redundancy, disconnected-frame diagnostics and outlier handling.
- Make every rejected frame/tie and every fallback geometrically explainable.

**Deliverables**
- Documented geometry model and reproducible synthetic tests.
- Per-frame and per-pair diagnostics with rejection reasons.
- Independent checkpoint comparison tooling.

**Exit gate**
- Synthetic geometry tests pass across orientation and camera cases.
- Independent control points show bounded error for each qualified dataset.
- No unexplained loss of valid corner/edge coverage.
- A low internal tie residual is not accepted as a substitute for external accuracy.

### Phase 4 - 3D construction with confidence and fallback

**Priority:** P1

**Work**
- Continue using already accepted ties and solved poses; avoid a second expensive image-matching pass.
- Record parallax/intersection angle, ray gap, accepted/rejected tie counts, spatial support and height uncertainty.
- Use a bounded sparse height grid only where the observations support it.
- Apply the exact same surface to footprint construction, measured rendering, display blend and validation.
- Make unsupported regions visibly use flat fallback.
- Add optional external DSM/terrain inputs only behind a documented interface and independent validation.
- Evaluate whether a denser reconstruction stage is justified by measurable improvement before adding its runtime and memory cost.

**Deliverables**
- Sparse surface diagnostics and confidence/support raster.
- 3D-vs-flat comparison outputs on multiple datasets.
- Explicit fallback map and surface-source metadata.

**Exit gate**
- 3D improves independent geometric checks on datasets with adequate parallax.
- It does not worsen datasets where 3D support is weak.
- Runtime and memory overhead are measured.
- No unsupported terrain extrapolation is presented as measured 3D.

### Phase 5 - Radiometric integrity and validation

**Priority:** P0

**Work**
- Establish test vectors for Celsius, Kelvin, raw-count scaling, FLIR Planck conversion, DJI SDK conversion and nodata handling.
- Record emissivity, reflected temperature, distance, humidity and other supported correction parameters with their source.
- Verify cache keys include every decoding/calibration option.
- Keep matching enhancements isolated from measured temperature.
- Add reference-target validation where known-temperature targets or calibrated instruments exist.
- Quantify spatial thermal consistency and absolute temperature error separately.

**Deliverables**
- Decoder parity fixtures and radiometry regression suite.
- Per-run radiometry section in the report.
- Reference-target validation record with uncertainty and environmental context.

**Exit gate**
- No invalid samples become valid temperatures.
- Known-value conversions meet the documented tolerance for each decoder.
- Absolute temperature accuracy is labelled unverified unless independent references exist.
- Display products cannot be mistaken for quantitative measured products.

### Phase 6 - Speed, memory and scale

**Priority:** P1

**Work**
- Profile the whole pipeline on identical hardware and data before changing algorithms.
- Remove repeated decode, repeated normalization and repeated feature/match work.
- Retain bounded memory-mapped raw-frame access and avoid loading all frames into RAM.
- Reuse camera metadata, descriptors, accepted ties, poses and raster windows.
- Stream output creation and window/tile large rasters.
- Add controlled worker scheduling, cancellation and backpressure.
- Measure cold-cache and warm-cache behavior, disk footprint, throughput and peak memory.
- Optimize dominant stages one at a time; do not blindly increase workers, features, match count or GSD.

**Deliverables**
- Stage-level benchmark dashboard/report.
- Bounded-cache metrics and resource profiles.
- Performance regression checks on small, medium and large datasets.

**Exit gate**
- Speed improves on at least two independent datasets using the same hardware and quality settings.
- Peak memory remains bounded as frame count grows.
- Geometry, coverage and radiometric output remain within the established regression tolerances.
- Every claimed speedup names its dataset, hardware, cold/warm cache condition and measured stage times.

### Phase 7 - Production reports, observability and recovery

**Priority:** P1

**Work**
- Standardize success, warning, quarantine and failure states.
- Ensure every run produces a manifest, logs, quality report and plain-text handoff.
- Preserve partial artifacts after failures and record stage/return code.
- Add explicit run reproducibility: code revision, dependency versions, decoder versions, source inventory, settings snapshot and cache identity.
- Track worst runs without overwriting useful evidence.
- Add diagnostic actions to copy the handoff text and retrieve compact evidence without requiring source uploads.

**Deliverables**
- Versioned report schema.
- Failure recovery and artifact-integrity checks.
- Run history and worst-run index.
- LLM/developer handoff playbook aligned with the current pipeline.

**Exit gate**
- A failed run is diagnosable from its text handoff and logs.
- A completed run can be traced to inputs, settings and software versions.
- No failure is silently marked as success.

### Phase 8 - Production GUI and workflows

**Priority:** P1

**Work**
- Separate Upload, Runs, Settings, Calibration, Reports and Diagnostics.
- Provide multi-file and folder selection, optional drag-and-drop, progress, per-file errors, retries and recoverable uploads.
- Add preflight sensor detection and mixed-input warnings.
- Make all parameters editable while retaining safe defaults.
- Show effective settings and provenance before run launch.
- Add cancellation, clear run state, log access, report preview and copyable diagnostic output.
- Make camera/project profile selection explicit.
- Keep the common workflow simple; advanced controls remain available in a dedicated settings area.

**Deliverables**
- User workflow guide and GUI state/interaction tests.
- Upload/retry and run-lifecycle tests.
- Accessible, understandable error and warning messages.

**Exit gate**
- A user can select an unseen but supported dataset, inspect detected metadata, correct missing values, run it and retrieve outputs without editing code.
- GUI settings match the settings recorded in the run manifest.
- Upload completion selects the correct new dataset and never silently processes an older dataset.

### Phase 9 - Installer, deployment and lifecycle

**Priority:** P1

**Work**
- Validate clean Windows installation, project-local package installation and SDK setup.
- Add dependency lock/version policy, integrity checks, configuration migration and rollback.
- Keep vendor SDK downloads from official sources, record version and provenance, and respect vendor licensing.
- Harden local server authentication, file/path validation, safe upload handling and storage cleanup.
- Add disk-space checks, log rotation, backup/recovery and upgrade diagnostics.
- Prepare signed/versioned application releases and release notes.

**Deliverables**
- Clean-machine installation checklist and installer verification.
- Upgrade/rollback procedure.
- Security and dependency inventory.
- Reproducible release artifacts.

**Exit gate**
- Clean install, first run, SDK availability, sample processing, report generation, upgrade and rollback all pass on supported Windows environments.
- No required runtime dependency exists only in a developer's global Python environment.
- User data and project settings survive upgrades.

## 5. Validation matrix - prove generalization

The benchmark suite must contain multiple independent sources. M17 is one row, not the template for the remaining rows.

| Dataset class | Primary purpose | Required evidence |
|---|---|---|
| M17 DJI large flight | Large-workload regression and performance | Input inventory, frame coverage, timing, memory, graph, geometry and radiometry |
| Different DJI model/site | Camera/profile generalization | Exact profile match, intrinsics source, geometry and output correctness |
| FLIR radiometric JPEG | Independent vendor/decoder path | Thermogram parity, Planck settings, metadata provenance and temperature checks |
| Radiometric TIFF | Raster calibration and nodata | Units, scale/offset, Planck metadata, mask/nodata, band semantics |
| Mixed/unknown metadata flight | Robust failure/fallback behavior | Clear detection, split guidance and no silent assumptions |
| Variable-altitude/oblique flight | Pose and geometry robustness | Orientation, altitude, ray geometry and independent checkpoints |
| Raised equipment/uneven terrain | 3D benefit and limitations | External height/position references, support/fallback coverage |

A benchmark entry must identify: dataset fingerprint, camera identity, input count, dimensions, GSD, software commit, environment, settings, validation method, metric values, tolerance, pass/fail decision and known limitation.

## 6. Release gates

A production release requires evidence across all applicable gates:

| Gate | Required proof |
|---|---|
| Ingestion | Supported formats decode; unsupported/corrupt/mixed inputs fail clearly |
| Metadata | Camera/pose/temperature provenance is explicit; no silent default substitutions |
| Radiometry | Decoder regression and reference-target evidence where available |
| Geometry | Independent spatial checkpoints and coverage review |
| 3D | Measured improvement where supported; fallback where unsupported |
| Performance | Comparable benchmark with runtime, memory and I/O measurements |
| Data integrity | No unexplained missing frames, pixels, ties or output artifacts |
| Reliability | Restart, cancellation, failure recovery and repeatability |
| GUI | End-to-end workflow with accurate settings and run selection |
| Packaging | Clean install, upgrade, SDK and dependency checks |
| Diagnostics | Complete run report, logs and copy/paste failure handoff |

Classify every feature as **implemented**, **runtime-checked**, **regression-tested**, **dataset-validated**, or **independently validated**. Never promote a feature to a stronger category without its evidence.

## 7. Delivery sequence and scope control

1. **Foundation release:** finish input adapters, metadata provenance, configuration layers, profile identity, TIFF nodata/radiometry tests and benchmark registry.
2. **Geometry release:** validate camera conventions and independent checkpoints; qualify sparse 3D with support/fallback diagnostics.
3. **Performance release:** remove measured bottlenecks while protecting all quality gates; publish comparable benchmark reports.
4. **Workflow release:** complete upload, preflight, settings, calibration, reports, diagnostics and recovery workflows.
5. **Production release:** clean Windows install, vendor SDK lifecycle, security, upgrades, rollback and cross-dataset acceptance.

Do not start a dense reconstruction rewrite, multi-GPU architecture or broad algorithm replacement before the foundation and benchmark evidence establish a need. Keep changes small enough to trace but consolidate related changes into one coherent PR/release. Run broad evaluations at phase/release gates rather than after every small code edit; run immediate targeted checks only where required to prevent a known regression or data-loss risk.

## 8. Definition of production-ready

Helio Map is production-ready when a user can bring a previously unseen supported DJI, FLIR or radiometric TIFF flight into the application; the software correctly identifies the input, reports missing/ambiguous metadata, selects a compatible camera profile without M17 assumptions, processes the flight within documented resource bounds, preserves measured temperatures, produces defensible geospatial outputs, reports 3D support and fallback honestly, and delivers complete reproducible diagnostics.

The same release must pass a diversified validation matrix. M17 remains a useful large-flight benchmark, but it must never dictate global application defaults or stand in for all supported cameras, sites and sensor types.
