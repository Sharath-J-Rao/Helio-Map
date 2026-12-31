# Helio Map - Failure Triage and LLM Evidence Guide

Version: 1.1  
Policy date: 2026-12-31

## 1. Primary rule: diagnose from text before requesting uploads

The first evidence request should be the copy/paste output in the run folder's llm_handoff.txt or workspace files/diagnostics/WORST_RUNS_COPY.txt. These files are deliberately plain UTF-8 text. Users can open, select all and paste into an LLM conversation. This does not require uploading a ZIP and therefore avoids consuming file-upload quota.

Do not ask for original thermal images, ZIPs, full GeoTIFFs or debug bundles until the pasted diagnostics show that those data are actually needed. When binary evidence is needed, request only the smallest relevant sample: one or two frame images, a crop, a small metadata excerpt, or a bounded output window.

## 2. Triage order

1. Identify exact run ID, date/time, code commit, application version, dataset label and exact status/exit code.
2. Read the final 100 log lines and all warning/error/exception/traceback lines.
3. Check ingestion/decode: supported suffix, sensor vendor, model and dimensions; quarantine reasons; SDK/Flyr availability; TIFF unit/scale/offset/Planck tags; TIFF nodata mask; decoder selection; cache key and decoded dimensions.
4. Check graph connectivity: accepted frame pairs, connected components, isolated/low-degree frames and strip transitions.
5. Check calibration/BA: pre/post residual median/P90/P99, outlier removal, global scale, per-frame GPS corrections, yaw corrections and outlier frame identities.
6. Check 3D support: candidate/sample/accepted ties, rejection reason counts, ray-gap percentiles, observed/support grid cells, height range and fallback status.
7. Check raster output: CRS, grid bounds, GSD, dimensions, valid pixel count/coverage, NoData, seam and COG validation status.
8. Check radiometry: overlap temperature differences, offset correction state and independent reference-target status.
9. Check performance: stage time ranking, memory/cache metrics, repeated disk I/O, raster size and any stage unexpectedly dominating.
10. Suggest the smallest targeted correction. Avoid broad rewrites, threshold loosening, and new heavyweight dependencies without evidence.

## 3. Diagnosing a disconnected matching graph

Start with frame_diagnostics.csv and tie_network.csv. Find frames with zero or low pair degree, inspect whether they are turnarounds/transition frames, compare their keypoint counts, and see whether candidate pairs were rejected by telemetry gates, RANSAC, periodic-shift detection, MAD checks or lack of descriptors. Do not simply raise the GPS gate or accept weak ties: that can create false connections and warp the orthomosaic.

A single connected component is necessary for one continuous pose graph but is not sufficient for geometric correctness. A chain graph with little cross-strip redundancy can still deform or drift.

## 4. Diagnosing high residuals and displaced tracker rows

Compare median, P90 and P99; inspect per-pair residual distributions rather than only aggregate metrics. Use optimized-vs-telemetry positions, yaw changes, tie incidence and row/strip identity. Large GPS corrections can signal timestamp lag, telemetry offset, weak geometry or a poor camera model.

For physical seam/parallax issues, inspect the actual measured preview at consistent zoom and compare opposite-direction passes. A narrow display blend only changes presentation. Check that frame footprints, measured rendering, display blend and validation use the same surface and camera convention. If 3D support is weak, the flat fallback can retain physical displacement; record this rather than hiding it.

## 5. Diagnosing temperature problems

Use the measured COG, never the display blend. Check SDK/radiometric decode settings and the decoded frame hash. Compare tie temperatures only as overlap consistency. Absolute accuracy requires reference targets or a calibrated independent instrument; absence of such evidence must remain "not verified".

## 6. Diagnosing performance regressions

Compare stage timing on the same hardware, same frame count and same GSD. Inspect raw_memmap_cache hits/misses and capacity. If matching dominates, inspect keypoint count, candidate-pair count, ties per pair and eLoFTR fallback count. If rendering dominates, inspect output dimensions, GSD, rendered frame count and overlap extents. Do not increase all worker counts or feature counts blindly; they can increase memory pressure and contention.

## 7. Copy/paste diagnostic format

llm_handoff.txt must contain:
- Explicit instruction to the receiving LLM: diagnose from supplied facts; do not invent values; request further files only when justified.
- Run identity, date/time and source commit fingerprints.
- Exit status, frame counts, quarantine reasons and matching graph summary.
- BA residuals, GPS shifts, surface support/fallback and raster coverage.
- Radiometric caveats and COG validation status.
- Stage timings, cache metrics and top suspected bottlenecks.
- Warning/error log excerpt and last relevant log lines.
- Generated artifacts and precise next diagnostic action.

WORST_RUNS_COPY.txt is a compact index of the worst recent runs. Its triage_score is a deterministic prioritization heuristic (critical flags, failed gates and warnings), not a geospatial or temperature accuracy score. The detailed per-run file is authoritative.

## 8. Debug bundle policy

debug_bundle.zip is optional and secondary to copy/paste text. It should contain manifests, code fingerprints, diagnostics, logs, CSV evidence, quality reports and small previews. It must exclude original input thermal photos and full-size GeoTIFFs by default. Never include secrets, API tokens, credentials or unrelated private data.

## 9. Failed runs

When the application exits non-zero or throws an exception, preserve:
- Exact run ID and return code.
- Last log lines and detected error/traceback lines.
- Python/platform/dependency versions.
- Input frame and quarantine counts available before failure.
- Partial run_manifest.json, grid_georef.json, previews, CSVs and quarantine report if created.
- The stage where execution stopped.

Never overwrite a useful partial run folder with an empty failure record. Do not mark a failed run as successful because some earlier outputs exist.

## 10. Worst-run history

Maintain a small rolling index (default 10 runs) in files/diagnostics/. Rank by the documented heuristic and keep the detailed text handoff per run. Do not delete individual run folders or their evidence as part of index refresh. A user must be able to copy the workspace worst-run log without opening or uploading any archive.


## 11. Format-specific ingestion checks

- **DJI R-JPEG:** Verify the project-local SDK path from `files/settings.json` and bootstrap status. Run `dji_irp.exe` against a DJI sample and check the executable return code, generated float32 dimensions and configured emissivity/reflection/humidity/distance.
- **FLIR radiometric JPEG:** Confirm the file contains an embedded thermogram and that Flyr can return a Celsius array. A visual JPEG or palette export is not radiometric data. Check model, GPS, direction and any absent AGL/attitude fields separately.
- **TIFF:** Confirm the selected input is a single-band radiometric measurement TIFF. Read the band unit, dataset scale/offset, Planck tags, GDAL mask and declared nodata. Raw digital counts without metadata require explicit calibrated scale/offset; do not infer a temperature range from min/max. Confirm nodata does not enter keypoint normalization, tie-temperature statistics, or measured pixel selection.
- **Mixed sensor/size warning:** If different camera models, sensor vendors or thermal dimensions appear in one flight, separate the frames into sensor-consistent datasets. Do not let a camera override silently collapse multiple cameras into one model.
- **SDK setup:** The Windows first-run bootstrap downloads from DJI's official download centre and stores the executable beneath `files/runtime`. The user can browse to another valid `dji_irp.exe`, run Install/Repair, or disable automatic installation in Settings.
- **Upload troubleshooting:** The browser transfers files one at a time per request, with a small bounded concurrency. When a file fails after retries, inspect the filename and server error; retry only those files instead of resending a whole large batch.
