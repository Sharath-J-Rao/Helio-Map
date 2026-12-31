# Helio Map - LLM Handoff Playbook

Version: 1.2  
Project: Sharath-J-Rao/Helio-Map  
Policy date: 2026-12-31  
Platform target: Windows first. Do not reintroduce macOS runners or support assumptions unless explicitly requested.

## 1. Mission and operating principle

Helio Map processes radiometric thermal drone frames into georeferenced thermal orthomosaics. Its priority is not merely making a visually smooth mosaic: preserve measured temperatures, maximize geometrically defensible alignment, make failures diagnosable, and avoid unnecessary runtime and memory costs.

Every AI agent inheriting this repository must read, in order:
1. README.md.
2. docs/PRODUCTION_ROADMAP.md (product direction, configuration architecture and release gates).
3. docs/ENGINEERING_CHANGELOG.md (append-only decision history).
4. This playbook.
5. docs/PIPELINE_GEOMETRY_REFERENCE.md.
6. docs/FAILURE_TRIAGE_AND_EVIDENCE.md.
7. The current main versions of every file the task will affect.
8. The latest run's run_manifest.json, diagnostics.json, llm_handoff.txt, and pipeline.log before diagnosing a run-specific problem.

Never rely on a prior chat summary as a substitute for the repository, run artifacts, or source data. Verify the current branch, commit SHA, CI state, actual files, and the latest engineering log.

## 2. Dataset independence and configuration policy

Read `docs/PRODUCTION_ROADMAP.md` before planning product or architecture changes. M17 is one benchmark dataset, not the product template. Never turn M17's model, resolution, focal length, distortion, altitude, GSD, CRS, emissivity, reflected temperature, flight geometry, worker count or frame limit into an application-wide default merely because it appears in a previous run.

Keep global defaults, camera profiles, project settings and immutable run snapshots separate. Reuse a learned calibration only for a matching camera/sensor/resolution identity and only after the explicit quality/approval gates pass. Prefer real metadata, then approved exact-match calibration, then published manufacturer specifications, then visible editable fallback. Unknown values must remain visibly unknown until explicitly resolved.

Use a diversified validation matrix: M17 plus independent DJI flights, FLIR radiometric JPEG, calibrated TIFF, and flights with different altitude/orientation/terrain where available. A dataset can be used as a performance baseline without becoming the configuration source for other datasets.

## 3. Source-of-truth hierarchy

When evidence conflicts, use this order:
1. Current code and the current committed engineering log.
2. The exact run's raw manifest, diagnostics, logs, and per-frame/per-pair CSVs.
3. Actual input frames, sensor metadata, and independent reference measurements.
4. Reproducible tests and CI output tied to the exact commit SHA.
5. Prior reports, screenshots, chat summaries, or remembered project descriptions.

A green test suite does not prove the M17 geometry is correct. A low bundle-adjustment residual is a relative consistency metric, not absolute survey accuracy. A temperature agreement between overlapping frames is not reference-target radiometric accuracy.

## 4. Git and release policy - consolidate to main

**Default rule: push finished implementation directly to main.** Do not create multiple pull requests for pieces of one task. Consolidate related fixes, diagnostics, documentation, tests, and GUI wiring into one coherent change set.

If repository branch protection prevents a direct push:
- Use one temporary branch for the complete task, not one branch/PR per component.
- Keep all related changes in that single PR.
- Run the required checks against its exact latest head SHA.
- Merge that single PR to main once the required checks pass.
- Verify main points to the merge commit and record it in docs/ENGINEERING_CHANGELOG.md.
- Do not report the work as delivered while it exists only on a feature branch.

Before editing, inspect recent main commits and open PRs. Consolidate any related open PRs before creating another. Never overwrite a branch head without an expected-SHA/lease check. Never force-push without an explicit need and inspection.

Every implementation change must be logged with: date/time (timezone), commit SHA, file/path, what changed, why it changed, where it is used, expected effect, trade-offs, tests/checks run, checks deliberately deferred, and known limitations. Log removals and reversions with the same detail. Never silently delete a feature, output, setting, or compatibility behavior.

## 5. Implementation priorities

Prioritize in this order:
1. Data integrity: no dropped valid frame, tie, raster pixel, corner coverage, or temperature sample without an explicit recorded reason.
2. Geometry correctness: use consistent camera pose, CRS, surface and projection across footprint generation, measured rendering, display blending, and validation.
3. Radiometric correctness: preserve raw measured temperature. Enhancement imagery may be used for matching only. Display products must be visibly labelled as non-quantitative.
4. Runtime and memory: reuse already decoded frames, matched features, tie points and poses; stream large raster data; use bounded caches; avoid extra full-image passes.
5. Diagnosability: capture enough compact evidence to reproduce, isolate and explain a failure without repeatedly uploading source archives.
6. UI simplicity: expose run reports and copyable diagnostics at the selected run, not scattered across unrelated screens.

Do not add heavyweight dense reconstruction, large models, GPU requirements, or new runtime dependencies unless measurements show that their quality benefit justifies their resource cost. Prefer the existing NumPy/OpenCV/SciPy/Rasterio/PyProj stack.

## 6. Radiometric input contract

The supported source families are DJI radiometric JPEG, FLIR radiometric JPEG, and single-band radiometric TIFF. DJI uses the locally installed DJI Thermal SDK; FLIR JPEG uses Flyr; TIFF uses tagged Celsius/Kelvin/scale/offset or embedded FLIR Planck calibration. TIFF mask/nodata values must remain invalid through feature extraction, tie-temperature checks and measured rendering. Never infer Celsius from arbitrary digital counts or colour palettes.

The Windows launcher can install the DJI SDK under `files/runtime/dji_thermal_sdk`; Python packages belong under `files/runtime/pydeps`, not only in a global interpreter. The SDK auto-install preference is editable in Settings. GUI values for camera model, optics, TIFF calibration, fallback AGL/attitude, GSD, frame limit and surface model must remain editable. Defaults are defaults, not fixed constants.

Use real metadata when present. When GPS, AGL, yaw, pitch or roll is missing, show the missing-field warning and require explicit fallback values. Reject mixed camera models or image dimensions in one flight; never silently assume M3T.

## 7. Runtime and memory contract

- Large flights must not be loaded fully into RAM.
- Any cache introduced for large runs must have a hard, documented bound and report hit/miss/eviction or open-file metrics.
- Do not add another image decode, Wallis/SIFT, or dense matching pass if existing decoded rasters, features, matches or poses can be reused.
- Avoid reopening and fully reading the same decoded raw raster for every tie pair. Use bounded file-backed memory mapping or an equivalently efficient, measured approach.
- Raster operations must be windowed/tiled when the full output array would cause a memory spike.
- Stage durations and major dimensions must be recorded so optimization is based on measurements.
- Never claim zero overhead. State measured cost and benchmark dataset/hardware; otherwise mark runtime impact as unmeasured.

## 8. Tests and evaluations policy

Do not interrupt implementation with broad test/evaluation suites after every small edit. Implement the complete coherent batch first. Run only checks needed immediately to catch syntax errors, changed-function regressions, data-loss risks, or runtime failures while implementing.

At the end of the implementation batch, run the relevant Windows regression checks and final CI. For code touching the thermal pipeline, the minimum relevant end-stage checks are:
- Python compilation of changed modules.
- Targeted unit tests for changed geometry/cache/report code.
- Existing Python pipeline smoke test.
- Full Windows CI for the release/merge candidate, including Rust checks.

Do not run unrelated benchmarks, comprehensive accuracy evaluations, or full real-data studies unless they are needed to resolve a demonstrated regression or the user explicitly asks. Record deferred evaluations clearly. Do not delay delivery for cosmetic or unrelated test work.

## 9. Accuracy and claims policy

Always separate:
- Implemented: code exists and is committed.
- Runtime checked: syntax/import/runtime smoke checks passed.
- Regression tested: named tests passed on a particular SHA.
- CI passed: exact Windows CI jobs passed on a particular SHA.
- Dataset validated: actual named dataset was processed and its output inspected.
- Survey/radiometry validated: comparison to independent ground control/reference targets exists.

Do not turn one status into another. Do not say "fixed alignment" solely because the process completed or residual statistics improved. State what was measured, how it was measured, the dataset, and the remaining limitations.

## 10. Required handoff when finishing a task

Provide:
- Main branch commit SHA and link.
- One consolidated PR link only when required by branch protection, and its merged status.
- Changed paths with concise why/what details.
- Exact regression/runtime checks and status tied to the commit SHA.
- Downloadable release ZIP when requested; verify the exact file exists before linking.
- Real-data validation status and any missing source files.
- Known limitations and next actionable step.

## 11. Never do these things

- Do not claim a push, merge, ZIP upload, test, or benchmark that did not happen.
- Do not claim a report certifies accuracy when independent references are absent.
- Do not hide failed/weak runs, quarantine counts, disconnected components, missing statistics, or fallback geometry.
- Do not replace the measured temperature COG with the display blend for quantitative work.
- Do not modify original thermal source frames or include them in diagnostic bundles by default.
- Do not make a report, PDF, or test suite a reason to hold back a requested release once the core implementation is correctly delivered; mark non-blocking evaluations as deferred.

## 12. Change log schema

Append one entry per logical change to docs/ENGINEERING_CHANGELOG.md:
- UTC timestamp and local timezone.
- Commit SHA and destination branch (main).
- Change ID and status (implemented, reverted, deferred).
- Files/modules changed.
- Problem observed, source evidence, and failure/run IDs.
- Reason the change was selected over alternatives.
- Expected effects on accuracy, speed, memory, output and compatibility.
- Tests/checks executed and exact result.
- Tests/evaluations deferred and why.
- Remaining risks and follow-up.

Run-level logs use llm_handoff.txt and WORST_RUNS_COPY.txt. They are plain text so users can copy/paste the content into a new LLM session without uploading a ZIP.
