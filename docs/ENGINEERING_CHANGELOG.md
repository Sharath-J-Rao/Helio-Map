# Helio Map - Engineering Change Log

This is an append-only repository history. New entries must be added at the end. Do not rewrite historical entries to make an unfinished or failed change appear successful.

## 2026-12-31 - PR #2: sparse 3D projection and run diagnostics

- **UTC merge time:** 2026-12-31T18:03:47Z
- **Main commit:** [fd500488458608f7f091328b46f4aa88468c81a6](https://github.com/Sharath-J-Rao/Helio-Map/commit/fd500488458608f7f091328b46f4aa88468c81a6)
- **Status:** Merged to `main`; Windows CI passed.
- **Paths:** `sidecars/geometry3d.py`, `sidecars/diagnostics_report.py`, `sidecars/heliomap_pipeline.py`, GUI report/artifact components, supporting tests and documentation.
- **Problem/evidence:** Flat-plane intersection was the only projection model. Run failures and quality regressions were difficult to hand off without repeatedly sharing source archives.
- **Change/why:** Added bounded sparse ray triangulation from already-accepted ties and solved camera poses; a compact median height grid; support-radius-limited height sampling; and flat-ground fallback. Added per-run PDF/HTML quality reports, diagnostics JSON/CSV, log capture, compact debug ZIP, plain-text `llm_handoff.txt`, and a rolling `WORST_RUNS_COPY.txt`.
- **Expected effect:** Improve ground intersection only where tie parallax and spatial support justify it. Make run diagnosis possible from copy/paste text before requesting binary uploads.
- **Validation:** Python checks and Windows Rust verification passed on the merged PR; exact run: [53013541675](https://github.com/Sharath-J-Rao/Helio-Map/actions/runs/53013541675).
- **Limits/deferred:** This is a sparse local height field, not a dense DSM/mesh or full six-degree-of-freedom SfM. Unsupported cells remain flat-ground. Actual M17 source-frame rerun and independent survey/radiometric validation are separate evaluations. The report does not certify absolute geospatial or temperature accuracy.

## 2026-12-31 - DJI SDK bootstrap helper added to main

- **UTC commit time:** 2026-12-31T18:27:50Z
- **Main commit:** [d37339a53f4096f0b483d47516fb1091cd7299dd](https://github.com/Sharath-J-Rao/Helio-Map/commit/d37339a53f4096f0b483d47516fb1091cd7299dd)
- **Status:** Merged directly to `main`; Windows CI passed.
- **Path:** `scripts/install_dji_sdk.py`.
- **Problem/evidence:** The Thermal SDK executable was not reliably present or discoverable on a new Windows installation.
- **Change/why:** Added an official-source, consent-based SDK download/extraction helper. It records the installed executable path and does not redistribute DJI's SDK in the repository.
- **Expected effect:** Provide a supported installation path. This standalone helper was not yet the launch-time bootstrap integration; that integration is in PR #3.
- **Validation:** Windows CI passed for this commit; exact run: [53017009372](https://github.com/Sharath-J-Rao/Helio-Map/actions/runs/53017009372).
- **Limits/deferred:** Real first-run download validation depends on the user's Windows network, DJI's live download page and the downloaded SDK archive.

## 2026-12-31 - PR #3: radiometric multiformat, flexible GUI and setup

- **Branch:** `feat/radiometric-multiformat-flexible-gui`
- **PR:** [#3](https://github.com/Sharath-J-Rao/Helio-Map/pull/3)
- **Initial implementation commits:** 2026-12-31T18:14:47Z through 2026-12-31T18:25:48Z.
- **Status at this entry:** Implemented and pushed to the PR branch; final merge/CI status must be checked against the latest PR head before reporting delivery to `main`.
- **Paths:** `gui/app.js`, `gui/index.html`, `gui/server.py`, `requirements.txt`, `scripts/bootstrap.py`, `scripts/dji_sdk_manager.py`, `sidecars/heliomap_pipeline.py`, `sidecars/radiometric_decoder.py`, `tests/test_pipeline_units.py`.
- **Problem/evidence:** The merged upload route only handled JPEG for the GUI workflow; users needed DJI and FLIR sources, TIFF thermal rasters, editable camera/pose/calibration settings, reliable project-local dependencies, and a working SDK installation path. Settings and camera assumptions needed to be visible and editable.
- **Change/why:**
  - Multi-file and folder selection, preserved folder-relative paths, per-file streamed upload, bounded memory, progress, up to three attempts per file, and separate Upload/Runs tabs.
  - DJI radiometric JPEG decode through the DJI Thermal SDK; FLIR radiometric JPEG decode through Flyr; single-band TIFF decode from explicit Celsius/Kelvin tags, FLIR Planck metadata, or user-calibrated raw-count scale/offset.
  - Float32 Celsius cache for downstream matching/rendering; no display palette or uncalibrated digital count is treated as temperature.
  - Metadata detection for model, resolution, GPS, attitude and AGL provenance. Unknown fields use explicit GUI fallbacks; mixed camera models/resolutions are flagged or rejected rather than silently normalized to one camera.
  - Camera optics, TIFF units/scale/offset, fallback yaw/pitch/roll/AGL, surface settings, frame limit, GSD, SDK path and SDK automatic-install preference are editable.
  - DJI Thermal SDK resolver/installer downloads from DJI's official download centre into `files/runtime/dji_thermal_sdk`; Python runtime packages are installed under `files/runtime/pydeps`.
- **Expected effect:** Make the same application flow available for DJI, FLIR radiometric JPEG and supported radiometric TIFF inputs without requiring fixed camera assumptions or one huge multipart upload.
- **Trade-offs/limits:** TIFF input currently requires a single measurement band. Raw TIFF counts require trustworthy Planck tags or user-provided calibration scale/offset. FLIR GPS/attitude/AGL metadata varies by camera; any missing pose values must be supplied explicitly. DJI SDK auto-install is Windows-only and uses the vendor's own download package. The pipeline still rejects mixed sensor/vendor or inconsistent image dimensions within a single flight.
- **Validation completed before the latest PR head:** Initial PR head CI passed; later intermediate Python checks passed, including the TIFF nodata/cache tests. Final exact-head Windows verification must be checked after the latest changes.
- **Deferred:** Real DJI M17 and representative FLIR/TIFF dataset parity checks; independent geospatial control-point validation; independent thermal reference-target validation; performance comparison on production hardware.

## 2026-12-31 - PR #3 corrective commits

These changes were pushed individually to the same PR branch so one consolidated PR carries the implementation and its corrections.

### Project-local dependency enforcement
- **Commit:** [16ca6f3b25e97afd83621827c52a275039e4109c](https://github.com/Sharath-J-Rao/Helio-Map/commit/16ca6f3b25e97afd83621827c52a275039e4109c) - 2026-12-31T18:32:27Z.
- **Path:** `scripts/bootstrap.py`.
- **Problem:** A globally installed import could make setup skip installing a durable project-local dependency.
- **Change:** Check module availability specifically under `files/runtime/pydeps`, not anywhere on the user's Python path.
- **Validation:** The corresponding Windows CI run passed: [53017670857](https://github.com/Sharath-J-Rao/Helio-Map/actions/runs/53017670857).
- **Remaining risk:** The end-to-end first-run package install still depends on available compatible wheels and network access.

### TIFF nodata and float cache sanitation
- **Commit:** [1d8fc462951f6945719d6ab51ad36b1f922f1d90](https://github.com/Sharath-J-Rao/Helio-Map/commit/1d8fc462951f6945719d6ab51ad36b1f922f1d90) - 2026-12-31T18:32:40Z.
- **Path:** `sidecars/radiometric_decoder.py`.
- **Problem:** Finite TIFF nodata sentinels could be interpreted as temperature values; infinities could become huge finite numbers during cache serialization.
- **Change:** Apply the GDAL band mask and declared TIFF nodata value, propagate invalid pixels as NaN during decode, and serialize every non-finite cache sample as the explicit -9999 nodata sentinel.
- **Validation:** Windows CI Python checks passed for this commit: [53017701014](https://github.com/Sharath-J-Rao/Helio-Map/actions/runs/53017701014).

### Nodata-safe matching and rendering
- **Commit:** [9e1e06a419a9f23b9c5c591d239045a0de303de0](https://github.com/Sharath-J-Rao/Helio-Map/commit/9e1e06a419a9f23b9c5c591d239045a0de303de0) - 2026-12-31T18:33:04Z.
- **Path:** `sidecars/heliomap_pipeline.py`.
- **Problem:** TIFF nodata samples could affect percentile stretch, feature detection, tie-temperature differences and seam weighting.
- **Change:** Build feature images from valid temperature samples only, mask SIFT keypoints, filter tie samples before temperature diagnostics, exclude nodata from measured pixel selection, and fill invalids only in the temporary edge-weight source.
- **Validation:** Windows CI passed for this commit: [53017755340](https://github.com/Sharath-J-Rao/Helio-Map/actions/runs/53017755340).

### Targeted radiometry regression tests
- **Commit:** [4a731f6d59744a7058327415ff1be9fcc581fbaa](https://github.com/Sharath-J-Rao/Helio-Map/commit/4a731f6d59744a7058327415ff1be9fcc581fbaa) - 2026-12-31T18:33:35Z.
- **Path:** `tests/test_pipeline_units.py`.
- **Coverage:** TIFF declared-nodata masking; raw TIFF scale/offset conversion; NaN/infinity cache sanitation; feature-mask exclusion; TIFF calibration settings in decode-cache keys.
- **Validation:** Windows CI passed for that commit: [53017829264](https://github.com/Sharath-J-Rao/Helio-Map/actions/runs/53017829264).

### Editable SDK installation and removal of implicit M3T default
- **Commits:** [00340efeeb29fd1b9e3100bdec8d52df2c2298c5](https://github.com/Sharath-J-Rao/Helio-Map/commit/00340efeeb29fd1b9e3100bdec8d52df2c2298c5), [4bb237224747ed92358f62b9593b380927233496](https://github.com/Sharath-J-Rao/Helio-Map/commit/4bb237224747ed92358f62b9593b380927233496).
- **Paths:** `gui/index.html`, `gui/app.js`.
- **Change:** Added a persistent checkbox to enable/disable launch-time automatic SDK install. Calibration approval now requests the camera model from the run manifest if the setting remains auto; the GUI and server no longer silently choose M3T.
- **Validation:** CI was triggered; check the exact latest PR head before merge.

### Upload-session integrity and new-upload selection
- **Commits:** [95dbb5e719e273d9a7a6e33ca282f5bc50341515](https://github.com/Sharath-J-Rao/Helio-Map/commit/95dbb5e719e273d9a7a6e33ca282f5bc50341515), [ffcb5bd03ac8b1868181ac718e48959789c4dc99](https://github.com/Sharath-J-Rao/Helio-Map/commit/ffcb5bd03ac8b1868181ac718e48959789c4dc99).
- **Paths:** `gui/server.py`, `gui/app.js`.
- **Problem:** Finished or invalid upload sessions could be reused, and a successful new upload could leave an older dataset selected for the next run.
- **Change:** Require a live upload-session marker before accepting files or finishing; after a successful upload, select the newly discovered dataset before presenting the run controls. Calibration approval also rejects unknown camera identity instead of assuming M3T.
- **Validation:** Windows CI was triggered on the latest code; record the exact final-head conclusion after it completes.

## Operating limits retained across all changes

- No source thermal files or full-size rasters are placed in debug ZIPs by default.
- The measured COG remains authoritative; display blends remain visualization-only.
- Sparse 3D support does not imply dense terrain reconstruction or surveyed accuracy.
- Temperature overlap consistency does not imply absolute radiometric accuracy.
- A green CI run verifies the tested code paths only; it does not replace a real M17/FLIR/TIFF flight validation.


## 2027-01-01 - Dataset-independent production roadmap

- **PR:** [#3](https://github.com/Sharath-J-Rao/Helio-Map/pull/3), consolidated multiformat production work.
- **Status:** Roadmap added to the PR branch; main-branch delivery remains subject to the PR's final checks and merge.
- **Paths:** `docs/PRODUCTION_ROADMAP.md`, `README.md`, `docs/LLM_HANDOFF_PLAYBOOK.md`.
- **Problem/evidence:** A single site/camera benchmark must not become the product's global operating configuration. M17 is a useful large DJI dataset, but the saved M17 manifest describes a 643-frame run using flat-plane geometry; the Box source folder contains 2,950 JPEG frames. This is not evidence that the whole product should be configured for M17 or that the 2,950-frame flight has passed full production acceptance.
- **Change/why:** Added a gated, multi-phase production roadmap covering baseline evidence, ingestion, profile/configuration architecture, geometry, bounded sparse 3D, radiometric integrity, performance, diagnostics, GUI, packaging and release qualification. The roadmap separates global defaults, exact camera profiles, project settings and immutable run snapshots. Added a multi-dataset validation matrix for independent DJI, FLIR radiometric JPEG and calibrated TIFF sources.
- **M17 policy:** M17 remains one regression/performance benchmark only. Its camera model, resolution, focal parameters, altitude, GSD, CRS, emissivity, reflected temperature, flight geometry, worker count and frame limit must never become generic application defaults.
- **Expected effect:** Keep future product decisions and tuning dataset-independent while preserving M17 as a repeatable workload for regression and performance comparisons.
- **Validation:** Documentation link/read-order and repository paths reviewed. This is a planning document; it does not claim that the production phases have been implemented or that all datasets have passed validation.
- **Deferred:** PDF export is not part of this roadmap change; the committed Markdown file is the canonical source for contributors and LLM agents.
