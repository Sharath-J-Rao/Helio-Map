"""Pix4D-style quality reporting and LLM/debug evidence packaging.

Uses only the standard library plus Matplotlib already required by Helio Map.
Never includes source thermal frames or full-size GeoTIFFs in the debug bundle.
"""
from __future__ import annotations

import csv
import datetime as dt
import html
import importlib.metadata
import json
import platform
import sys
import zipfile
from pathlib import Path
from typing import Iterable


def _json_default(value):
    try:
        return value.item()
    except Exception:
        return str(value)


def _package_versions() -> dict:
    versions = {}
    for package in ("numpy", "scipy", "opencv-python", "rasterio", "pyproj", "matplotlib"):
        try:
            versions[package] = importlib.metadata.version(package)
        except importlib.metadata.PackageNotFoundError:
            versions[package] = "not-installed"
    return versions


def _fmt(value, suffix="", digits=2):
    if value is None:
        return "Not measured"
    try:
        return f"{float(value):,.{digits}f}{suffix}"
    except (TypeError, ValueError):
        return str(value)


def _recommendations(manifest: dict) -> list[dict]:
    findings = []
    if manifest.get("connected_components") != 1:
        findings.append({"level": "critical", "title": "Disconnected matching graph",
                         "detail": f"Found {manifest.get('connected_components')} connected component(s); inspect weak frames and missing cross-strip matches."})
    p90 = manifest.get("residual_after_p90_cm")
    if p90 is None:
        findings.append({"level": "warning", "title": "Bundle-adjustment residual unavailable",
                         "detail": "Too few valid ties or BA did not produce residual statistics. Do not treat the alignment as verified."})
    elif float(p90) > 30.0:
        findings.append({"level": "warning", "title": "High upper-tail alignment residual",
                         "detail": f"P90 residual is {_fmt(p90, ' cm')}; inspect the tie-network CSV and frames with weak cross-strip support."})
    med = manifest.get("residual_after_median_cm")
    if med is not None and float(med) > 12.0:
        findings.append({"level": "warning", "title": "Median alignment residual exceeds gate",
                         "detail": f"Median residual is {_fmt(med, ' cm')}; review camera calibration and tie geometry."})
    shift = manifest.get("gps_shift_p90_m")
    if shift is not None and float(shift) > 2.5:
        findings.append({"level": "warning", "title": "Large camera-position corrections",
                         "detail": f"P90 horizontal GPS correction is {_fmt(shift, ' m')}; verify GPS/shutter timing and telemetry."})
    surface = manifest.get("surface_3d") or {}
    if surface.get("status") != "active":
        findings.append({"level": "warning", "title": "Sparse 3D surface not active",
                         "detail": f"Surface mode status: {surface.get('status', 'not recorded')}. Flat-ground projection was used."})
    elif int(surface.get("supported_cells") or 0) == 0:
        findings.append({"level": "warning", "title": "No supported 3D surface cells",
                         "detail": "The triangulation stage produced no usable surface support."})
    radiometry = manifest.get("radiometry") or {}
    if not radiometry.get("temperature_accuracy_verified_vs_reference_targets", False):
        findings.append({"level": "warning", "title": "Absolute temperature accuracy not verified",
                         "detail": "Tie-point temperature consistency is not a substitute for calibrated reference-target validation."})
    if not (manifest.get("cog_validated_externally") and manifest.get("rio_cogeo_valid")):
        findings.append({"level": "warning", "title": "COG validation evidence incomplete",
                         "detail": "The report does not have both independent validation flags set to true."})
    transfer = manifest.get("sample_transfer") or {}
    if not transfer.get("reproj_consistency_checked_px"):
        findings.append({"level": "warning", "title": "Sample-transfer check unavailable",
                         "detail": "No independent sample-transfer pixels were checked."})
    if not findings:
        findings.append({"level": "info", "title": "No automated warning rules were triggered",
                         "detail": "This is not proof of absolute geospatial or radiometric accuracy; review the evidence and reference checks."})
    return findings



def _triage_score(findings: list[dict], quality_gate_details: dict, failed: bool = False) -> int:
    """Deterministic investigation priority; not a spatial or radiometric quality score."""
    critical = sum(1 for item in findings if item.get("level") == "critical")
    warnings = sum(1 for item in findings if item.get("level") == "warning")
    failed_gates = sum(1 for item in quality_gate_details.values()
                       if isinstance(item, dict) and item.get("passed") is False)
    return int((1000 if failed else 0) + critical * 200 + failed_gates * 25 + warnings * 5)


def _update_worst_runs_index(run_dir: Path, record: dict) -> Path:
    """Maintain a small workspace index without deleting any per-run evidence."""
    diagnostics_dir = Path(run_dir).parent.parent / "diagnostics"
    diagnostics_dir.mkdir(parents=True, exist_ok=True)
    json_path = diagnostics_dir / "worst_runs.json"
    text_path = diagnostics_dir / "WORST_RUNS_COPY.txt"
    try:
        existing = json.loads(json_path.read_text(encoding="utf-8")) if json_path.exists() else []
        if not isinstance(existing, list):
            existing = []
    except (OSError, json.JSONDecodeError):
        existing = []
    rows = [item for item in existing if item.get("run_id") != record.get("run_id")]
    rows.append(record)
    rows.sort(key=lambda item: (
        int(item.get("triage_score") or 0),
        str(item.get("created_utc") or ""),
    ), reverse=True)
    rows = rows[:10]
    tmp_json = json_path.with_suffix(".json.tmp")
    tmp_json.write_text(json.dumps(rows, indent=2), encoding="utf-8")
    tmp_json.replace(json_path)

    lines = [
        "HELIO MAP - WORST RECENT RUNS (COPY/PASTE INTO AN LLM CHAT)",
        "Triage score is an investigation-priority heuristic, NOT a geometry, map, or temperature accuracy score.",
        "Paste this text first. Do not upload the debug ZIP unless the text evidence shows it is necessary.",
        f"Index updated UTC: {dt.datetime.now(dt.timezone.utc).isoformat()}",
        "",
    ]
    for index, item in enumerate(rows, 1):
        lines.extend([
            f"{index}. RUN {item.get('run_id')} | status={item.get('status')} | triage_score={item.get('triage_score')} | created_utc={item.get('created_utc')}",
            f"   commit={item.get('commit_sha') or 'not recorded'} | frames={item.get('frames_ingested', 'unknown')} | components={item.get('connected_components', 'unknown')} | residual_p90_cm={item.get('residual_after_p90_cm', 'not measured')}",
        ])
        for finding in item.get("top_findings", [])[:5]:
            lines.append(f"   - {finding}")
        for error in item.get("error_lines", [])[-5:]:
            lines.append(f"   ERROR> {error}")
        lines.append(f"   Per-run copy/paste file: files/outputs/{item.get('run_id')}/llm_handoff.txt")
        lines.append("")
    lines.extend([
        "LLM instructions: diagnose using only supplied evidence; do not invent missing values.",
        "Ask for a specific small frame/crop/log range only when required. Do not request source ZIPs or full rasters by default.",
        "Separate implemented code, runtime checks, CI checks, dataset validation, and independent accuracy validation.",
    ])
    text_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return text_path


def _write_llm_handoff(
    run_dir: Path, manifest: dict, diagnostics: dict, findings: list[dict],
    gate_details: dict, log_path: Path | None = None, status: str = "completed",
    return_code: int = 0,
) -> str:
    """Create a plain-text, quota-free copy/paste diagnostic handoff for this run."""
    run_id = manifest.get("run_id", Path(run_dir).name)
    timings = manifest.get("timings_s") or {}
    failed_gates = [
        f"{key}: actual={value.get('actual')} threshold={value.get('threshold')}"
        for key, value in gate_details.items()
        if isinstance(value, dict) and value.get("passed") is False
    ]
    log_lines = diagnostics.get("log_tail") or []
    log_signals = diagnostics.get("runtime_log_signals") or []
    surface = manifest.get("surface_3d") or {}
    radiometry = manifest.get("radiometry") or {}
    transfer = manifest.get("sample_transfer") or {}
    performance = diagnostics.get("performance_insights") or []
    code_hashes = manifest.get("source_code_sha256") or {}
    lines = [
        "HELIO MAP - COPY/PASTE LLM RUN HANDOFF",
        "Receiving LLM: read docs/LLM_HANDOFF_PLAYBOOK.pdf, docs/PIPELINE_GEOMETRY_REFERENCE.pdf,",
        "and docs/FAILURE_TRIAGE_AND_EVIDENCE.pdf before proposing code changes.",
        "Diagnose from supplied evidence; do not invent missing values. Request only the smallest extra evidence needed.",
        "Do not request source ZIPs/full GeoTIFFs by default. This text file is provided to avoid file-upload quota.",
        "",
        f"RUN_ID: {run_id}",
        f"STATUS: {status}",
        f"RETURN_CODE: {return_code}",
        f"CREATED_UTC: {diagnostics.get('report_created_utc') or dt.datetime.now(dt.timezone.utc).isoformat()}",
        f"APPLICATION_MODE: {manifest.get('mode', 'unknown')}",
        f"COMMIT_SHA: {manifest.get('commit_sha') or 'not recorded in run manifest'}",
        f"CODE_SHA256: {json.dumps(code_hashes, sort_keys=True)}",
        f"SOURCE_CONTEXT: {json.dumps(manifest.get('run_input_context', {}), sort_keys=True)}",
        "",
        "DATASET / SENSOR",
        f"frames_ingested={manifest.get('frames_ingested')}; input_frame_count_estimate={manifest.get('input_frame_count_estimate')}; frames_quarantined={manifest.get('frames_quarantined')}",
        f"sensor_models={manifest.get('sensor_models')}; image={manifest.get('image_width')}x{manifest.get('image_height')}; epsg={manifest.get('epsg')}; gsd_m={manifest.get('gsd_m')}",
        f"camera_intrinsics={json.dumps(manifest.get('camera_intrinsics', {}), sort_keys=True)}",
        "",
        "MATCHING / CALIBRATION",
        f"connected_components={manifest.get('connected_components')}; tie_observations={manifest.get('tie_observations')}; pruned_outlier_ties={manifest.get('pruned_outlier_ties')}",
        f"residual_median_cm={manifest.get('residual_after_median_cm')}; residual_p90_cm={manifest.get('residual_after_p90_cm')}; residual_p99_cm={manifest.get('residual_after_p99_cm')}",
        f"gps_shift_median_m={manifest.get('gps_shift_median_m')}; gps_shift_p90_m={manifest.get('gps_shift_p90_m')}; gps_shift_p99_m={manifest.get('gps_shift_p99_m')}; gps_shift_max_m={manifest.get('gps_shift_max_m')}",
        f"global_scale={manifest.get('global_scale')}; calibration_gate_passed={diagnostics.get('quality_gate_passed')}",
        f"failed_quality_gates={json.dumps(failed_gates)}",
        "",
        "3D / ORTHOMOSAIC",
        f"surface_3d={json.dumps(surface, sort_keys=True)}",
        f"sample_transfer={json.dumps(transfer, sort_keys=True)}",
        f"grid_georeference={json.dumps(diagnostics.get('grid_georeference', {}), sort_keys=True)}",
        f"valid_pixel_percent={diagnostics.get('valid_pixel_percent')}",
        "NOTE: a sparse surface is not a dense DSM or full 6-DOF SfM. Flat-ground fallback may remain in unsupported areas.",
        "",
        "RADIOMETRY",
        f"radiometry={json.dumps(radiometry, sort_keys=True)}",
        "NOTE: overlap tie temperature consistency is not independent reference-target temperature accuracy.",
        "",
        "PERFORMANCE",
        f"timings_s={json.dumps(timings, sort_keys=True)}",
        f"raw_memmap_cache={json.dumps(manifest.get('raw_memmap_cache', {}), sort_keys=True)}",
        f"performance_stage_ranking={json.dumps(diagnostics.get('performance_stage_ranking', []), sort_keys=True)}",
    ]
    for item in performance:
        lines.append(f"PERFORMANCE_HINT: {item}")
    lines.extend(["", "AUTOMATED FINDINGS"])
    for item in findings:
        lines.append(f"[{item.get('level', 'info').upper()}] {item.get('title')}: {item.get('detail')}")
    lines.extend(["", "WARNING / ERROR LOG SIGNALS"])
    if log_signals:
        lines.extend(log_signals[-60:])
    else:
        lines.append("No warning/error pattern was detected in the retained log tail.")
    lines.extend(["", "LAST PIPELINE LOG LINES"])
    lines.extend(log_lines[-60:] if log_lines else ["No pipeline log tail available."])
    lines.extend([
        "",
        "RELEVANT ARTIFACTS",
        "quality_report.pdf, quality_report.html, diagnostics.json, run_manifest.json, grid_georef.json,",
        "frame_diagnostics.csv, camera_poses.csv, tie_network.csv, pipeline.log, debug_bundle.zip (optional).",
        "The debug ZIP excludes original thermal source photos and full-size GeoTIFFs by default.",
        "",
        "NEXT DIAGNOSTIC ACTION",
        "Identify the most likely failing stage from the evidence above. Cite the exact metrics/log lines.",
        "Recommend one targeted code/data change and the minimum regression/runtime check. Do not run broad evaluations mid-implementation.",
        "Do not claim geospatial or temperature accuracy without independent checkpoints/reference targets.",
        "",
        "END OF COPY/PASTE HANDOFF",
    ])
    return "\n".join(str(line) for line in lines) + "\n"

def _write_csv(path: Path, rows: list[dict], columns: list[str]) -> None:
    with path.open("w", newline="", encoding="utf-8-sig") as stream:
        writer = csv.DictWriter(stream, fieldnames=columns, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)


def generate_quality_report(
    run_dir: Path,
    manifest: dict,
    frame_records: list[dict] | None = None,
    tie_records: list[dict] | None = None,
    log_path: Path | None = None,
) -> dict:
    """Write HTML/PDF report, diagnostics JSON/CSVs, and a compact debug ZIP."""
    run_dir = Path(run_dir)
    frame_records = frame_records or []
    tie_records = tie_records or []
    findings = _recommendations(manifest)
    timings = manifest.get("timings_s") or {}
    try:
        from calibration_memory import evaluate_quality_gates
        quality_gate_passed, quality_gate_details = evaluate_quality_gates(manifest)
    except Exception as exc:
        quality_gate_passed, quality_gate_details = None, {"evaluation_error": {"actual": f"{type(exc).__name__}: {exc}", "threshold": "evaluate existing gates", "passed": False}}
    total_stage_time = sum(float(v) for v in timings.values() if isinstance(v, (int, float)))
    bottlenecks = sorted(
        [{"stage": name, "seconds": float(value), "share_pct": round(100.0 * float(value) / total_stage_time, 1) if total_stage_time > 0 else 0.0}
         for name, value in timings.items() if isinstance(value, (int, float))],
        key=lambda item: item["seconds"], reverse=True,
    )
    performance_insights = []
    if bottlenecks:
        dominant = bottlenecks[0]
        performance_insights.append(f"Dominant recorded stage: {dominant['stage']} ({dominant['seconds']:.2f}s, {dominant['share_pct']:.1f}% of summed stage timings). Optimize this stage before increasing parallelism elsewhere.")
    memmap = manifest.get("raw_memmap_cache") or {}
    cache_hits, cache_misses = int(memmap.get("hits") or 0), int(memmap.get("misses") or 0)
    if cache_hits + cache_misses:
        hit_pct = 100.0 * cache_hits / (cache_hits + cache_misses)
        performance_insights.append(f"Read-only thermal memmap cache hit rate: {hit_pct:.1f}% ({cache_hits} hits / {cache_misses} misses; capacity {memmap.get('max_open_frames', 0)} frames).")
    if timings.get("matching_s", 0) > timings.get("render_s", 0) and timings.get("matching_s", 0) > 0:
        performance_insights.append("Matching is slower than rendering; inspect tie-network density and keypoint CSV before raising worker count or feature count.")
    if timings.get("render_s", 0) > timings.get("matching_s", 0) and timings.get("render_s", 0) > 0:
        performance_insights.append("Rendering is the larger stage; compare requested GSD and raster dimensions before increasing resolution.")
    transfer = manifest.get("sample_transfer") or {}
    radiometry = manifest.get("radiometry") or {}
    geo = {}
    geo_path = run_dir / "grid_georef.json"
    if geo_path.exists():
        try:
            geo = json.loads(geo_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            geo = {"read_error": True}

    total_pixels = int(geo.get("width") or 0) * int(geo.get("height") or 0)
    valid_pixels = int(transfer.get("measured_valid_pixels") or 0)
    valid_pct = (100.0 * valid_pixels / total_pixels) if total_pixels else None
    surface = manifest.get("surface_3d") or {}
    environment = {
        "python": sys.version,
        "platform": platform.platform(),
        "machine": platform.machine(),
        "processor": platform.processor(),
        "cpu_count": __import__("os").cpu_count(),
        "packages": _package_versions(),
        "report_created_utc": dt.datetime.now(dt.timezone.utc).isoformat(),
    }
    artifacts = []
    for path in sorted(run_dir.iterdir()):
        if path.is_file() and path.name not in ("debug_bundle.zip",):
            try:
                artifacts.append({"name": path.name, "bytes": path.stat().st_size})
            except OSError:
                pass

    log_text = ""
    if log_path and Path(log_path).exists():
        try:
            with Path(log_path).open("rb") as stream:
                stream.seek(max(0, Path(log_path).stat().st_size - 262144))
                log_text = stream.read().decode("utf-8", errors="replace")
        except OSError:
            log_text = ""
    log_lines = [line.strip() for line in log_text.splitlines() if line.strip()]
    log_signals = [line for line in log_lines if any(token in line.lower() for token in ("[warn]", "warning", "error", "traceback", "exception", "failed"))]

    diagnostics = {
        "schema_version": "1.0",
        "run_id": manifest.get("run_id", run_dir.name),
        "report_created_utc": environment["report_created_utc"],
        "manifest": manifest,
        "grid_georeference": geo,
        "environment": environment,
        "frame_records": {"count": len(frame_records), "csv": "frame_diagnostics.csv"},
        "tie_network": {"edge_count": len(tie_records), "csv": "tie_network.csv"},
        "findings": findings,
        "quality_gate_passed": quality_gate_passed,
        "quality_gate_details": quality_gate_details,
        "performance_insights": performance_insights,
        "performance_stage_ranking": bottlenecks,
        "valid_pixel_percent": valid_pct,
        "artifacts": artifacts,
        "log_file_present": bool(log_path and Path(log_path).exists()),
        "runtime_log_signals": log_signals[-100:],
        "log_tail": log_lines[-80:],
        "debug_bundle_contents": [
            "diagnostics.json", "run_manifest.json", "grid_georef.json",
            "frame_diagnostics.csv", "camera_poses.csv", "tie_network.csv",
            "quality_report.html", "quality_report.pdf", "pipeline.log (when available)",
            "preview_measured.png (when available)", "preview_blend.png (when available)",
        ],
    }
    (run_dir / "diagnostics.json").write_text(
        json.dumps(diagnostics, indent=2, default=_json_default), encoding="utf-8"
    )
    (run_dir / "run_manifest.json").write_text(
        json.dumps(manifest, indent=2, default=_json_default), encoding="utf-8"
    )

    frame_columns = [
        "frame_index", "file_name", "decoded_content_sha256_prefix", "latitude", "longitude", "relative_altitude_m",
        "gps_easting_m", "gps_northing_m", "optimized_easting_m", "optimized_northing_m",
        "optimized_altitude_m", "yaw_deg", "optimized_yaw_deg", "pitch_deg", "roll_deg",
        "gps_shift_m", "keypoint_count", "matched_pair_degree", "accepted_tie_count", "rendered",
    ]
    _write_csv(run_dir / "frame_diagnostics.csv", frame_records, frame_columns)
    _write_csv(run_dir / "camera_poses.csv", frame_records, [
        "frame_index", "file_name", "latitude", "longitude", "gps_easting_m",
        "gps_northing_m", "optimized_easting_m", "optimized_northing_m",
        "optimized_altitude_m", "yaw_deg", "optimized_yaw_deg", "pitch_deg",
        "roll_deg", "gps_shift_m",
    ])
    tie_columns = [
        "frame_i", "file_i", "frame_j", "file_j", "accepted_ties",
        "residual_median_cm", "residual_p90_cm", "residual_max_cm",
    ]
    _write_csv(run_dir / "tie_network.csv", tie_records, tie_columns)

    esc = html.escape
    finding_html = "".join(
        f'<article class="finding {esc(item["level"])}"><b>{esc(item["level"].upper())}: {esc(item["title"])}</b><p>{esc(item["detail"])}</p></article>'
        for item in findings
    )
    timing_rows = "".join(
        f"<tr><td>{esc(k)}</td><td>{_fmt(v, ' s')}</td></tr>" for k, v in sorted(timings.items())
    )
    summary_rows = [
        ("Frames ingested", manifest.get("frames_ingested")),
        ("Frames quarantined", manifest.get("frames_quarantined")),
        ("Connected components", manifest.get("connected_components")),
        ("Accepted tie observations", manifest.get("tie_observations")),
        ("Outlier ties pruned", manifest.get("pruned_outlier_ties")),
        ("Median residual", _fmt(manifest.get("residual_after_median_cm"), " cm")),
        ("P90 residual", _fmt(manifest.get("residual_after_p90_cm"), " cm")),
        ("P99 residual", _fmt(manifest.get("residual_after_p99_cm"), " cm")),
        ("GPS correction P90", _fmt(manifest.get("gps_shift_p90_m"), " m")),
        ("Global scale", manifest.get("global_scale")),
        ("Measured valid pixels", f"{valid_pixels:,}"),
        ("Measured raster valid coverage", _fmt(valid_pct, "%")),
        ("EPSG", manifest.get("epsg")),
        ("GSD", _fmt(manifest.get("gsd_m"), " m/px", 3)),
        ("Sparse 3D status", surface.get("status", "not recorded")),
        ("3D triangulated ties", surface.get("accepted_points", 0)),
        ("3D supported cells", surface.get("supported_cells", 0)),
        ("Absolute temperature validation", "Verified" if radiometry.get("temperature_accuracy_verified_vs_reference_targets") else "Not verified"),
    ]
    rows_html = "".join(f"<tr><th>{esc(k)}</th><td>{esc(str(v if v is not None else 'Not measured'))}</td></tr>" for k, v in summary_rows)
    gate_rows = "".join(
        f"<tr><td>{esc(k)}</td><td>{esc(str(v.get('actual')))}</td><td>{esc(str(v.get('threshold')))}</td><td>{'PASS' if v.get('passed') else ('NOT MEASURED' if v.get('actual') is None else 'REVIEW')}</td></tr>"
        for k, v in quality_gate_details.items()
    )
    performance_html = "".join(f"<li>{esc(item)}</li>" for item in performance_insights) or "<li>No performance timings available.</li>"
    html_doc = f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Helio Map Quality Report - {esc(str(manifest.get('run_id', run_dir.name)))}</title>
<style>
:root{{font-family:Segoe UI,Arial,sans-serif;color:#172033;background:#f4f6fa}}
body{{max-width:1120px;margin:28px auto;padding:0 24px}}header{{background:#172b4d;color:white;padding:28px;border-radius:12px}}
h1{{margin:0 0 6px}}h2{{margin:28px 0 10px;color:#172b4d}}.muted{{color:#cbd5e1}}.grid{{display:grid;grid-template-columns:repeat(auto-fit,minmax(230px,1fr));gap:12px}}
.card,section{{background:white;padding:18px;border-radius:10px;box-shadow:0 1px 4px #14213d16}}table{{border-collapse:collapse;width:100%}}td,th{{padding:8px 10px;border-bottom:1px solid #e5eaf1;text-align:left;vertical-align:top}}th{{width:38%;color:#475569}}
.finding{{background:white;border-left:5px solid #64748b;padding:12px 15px;margin:9px 0;border-radius:6px}}.critical{{border-color:#b42318}}.warning{{border-color:#d97706}}.info{{border-color:#2563eb}}
img{{max-width:100%;height:auto;border:1px solid #e5e7eb;border-radius:8px}}a{{color:#1457a6}}code{{overflow-wrap:anywhere}}
@media print{{:root{{background:white}}body{{margin:0;max-width:none}}header,.card,section{{box-shadow:none;break-inside:avoid}}a{{color:inherit;text-decoration:none}}}}
</style></head><body>
<header><h1>Helio Map - Calibration &amp; Quality Report</h1>
<div class="muted">Run: {esc(str(manifest.get('run_id', run_dir.name)))} · Generated {esc(environment['report_created_utc'])}</div>
<p>Technical quality evidence and automated findings. This report does not certify absolute geospatial or radiometric accuracy.</p></header>
<h2>Executive summary</h2><section><table>{rows_html}</table></section>
<h2>Calibration acceptance gates</h2><section><p>Existing Helio Map calibration gates are shown individually; missing evidence is not treated as an accuracy pass.</p><table><thead><tr><th>Gate</th><th>Actual</th><th>Threshold</th><th>Status</th></tr></thead><tbody>{gate_rows}</tbody></table><p>Overall gate: {esc(str(quality_gate_passed) if quality_gate_passed is not None else 'not evaluated')}</p></section>
<h2>Automated findings and recommended actions</h2>{finding_html}
<h2>Orthomosaic previews</h2><div class="grid">
<section><b>Measured temperatures - authoritative raster</b><p><img src="preview_measured.png" alt="Measured thermal orthomosaic preview"></p></section>
<section><b>Display seam blend - visualization only</b><p><img src="preview_blend.png" alt="Display-only seam blend preview"></p></section></div>
<h2>Processing time by stage</h2><section><table><thead><tr><th>Stage</th><th>Seconds</th></tr></thead><tbody>{timing_rows}</tbody></table><ul>{performance_html}</ul></section>
<h2>Geometry and calibration</h2><section><table>
<tr><th>Surface diagnostics</th><td><code>{esc(json.dumps(surface, sort_keys=True, default=_json_default))}</code></td></tr>
<tr><th>Radiometry diagnostics</th><td><code>{esc(json.dumps(radiometry, sort_keys=True, default=_json_default))}</code></td></tr>
<tr><th>Sample-transfer diagnostics</th><td><code>{esc(json.dumps(transfer, sort_keys=True, default=_json_default))}</code></td></tr>
</table></section>
<h2>Developer / LLM evidence</h2><section><p>Use the included <code>diagnostics.json</code>, <code>frame_diagnostics.csv</code>, <code>camera_poses.csv</code>, <code>tie_network.csv</code>, and <code>pipeline.log</code> to trace failures and identify affected frames/pairs. The debug bundle excludes source images and full-size raster products.</p>
<p>Runtime: {esc(environment['python'].split()[0])} · {esc(environment['platform'])}</p>
<p>Dependency versions: <code>{esc(json.dumps(environment['packages'], sort_keys=True))}</code></p></section>
</body></html>"""
    (run_dir / "quality_report.html").write_text(html_doc, encoding="utf-8")

    pdf_path = run_dir / "quality_report.pdf"
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
        from matplotlib.backends.backend_pdf import PdfPages

        with PdfPages(pdf_path) as pdf:
            fig = plt.figure(figsize=(11.7, 8.3))
            fig.suptitle(f"Helio Map - Calibration & Quality Report\nRun: {manifest.get('run_id', run_dir.name)}",
                         fontsize=17, fontweight="bold", y=0.96)
            ax = fig.add_axes([0.06, 0.08, 0.88, 0.80])
            ax.axis("off")
            lines = [
                f"Generated: {environment['report_created_utc']}",
                f"Frames: {manifest.get('frames_ingested')} ingested / {manifest.get('frames_quarantined')} quarantined",
                f"Match graph: {manifest.get('connected_components')} component(s), {manifest.get('tie_observations')} tie observations",
                f"BA residuals: median {_fmt(manifest.get('residual_after_median_cm'), ' cm')}; P90 {_fmt(manifest.get('residual_after_p90_cm'), ' cm')}; P99 {_fmt(manifest.get('residual_after_p99_cm'), ' cm')}",
                f"GPS correction: median {_fmt(manifest.get('gps_shift_median_m'), ' m')}; P90 {_fmt(manifest.get('gps_shift_p90_m'), ' m')}; max {_fmt(manifest.get('gps_shift_max_m'), ' m')}",
                f"Global scale: {manifest.get('global_scale')}; CRS EPSG:{manifest.get('epsg')}; GSD {_fmt(manifest.get('gsd_m'), ' m/px', 3)}",
                f"Measured valid raster coverage: {_fmt(valid_pct, '%')}; valid pixels {valid_pixels:,} / {total_pixels:,}",
                f"Sparse 3D: {surface.get('status', 'not recorded')}; {surface.get('accepted_points', 0)} points; {surface.get('supported_cells', 0)} supported cells",
                f"Absolute temperature reference validation: {'VERIFIED' if radiometry.get('temperature_accuracy_verified_vs_reference_targets') else 'NOT VERIFIED'}",
                "",
                f"Existing calibration gates: {quality_gate_passed}",
                "Calibration gates:",
            ] + [f"- {key}: {value.get('actual')} / {value.get('threshold')} -> {'PASS' if value.get('passed') else 'REVIEW'}" for key, value in quality_gate_details.items()] + [
                "", "Automated findings:",
            ] + [f"- {item['level'].upper()}: {item['title']} - {item['detail']}" for item in findings] + [
                "", "Performance hints:",
            ] + [f"- {item}" for item in performance_insights]
            ax.text(0.01, 0.99, "\n".join(lines), va="top", fontsize=10, family="DejaVu Sans",
                    transform=ax.transAxes, wrap=True)
            pdf.savefig(fig); plt.close(fig)

            fig, ax = plt.subplots(figsize=(11.7, 8.3))
            ax.set_title("Processing performance")
            stage_names = list(timings)
            stage_vals = [float(timings[k]) for k in stage_names if isinstance(timings[k], (int, float))]
            stage_names = [k for k in stage_names if isinstance(timings[k], (int, float))]
            if stage_vals:
                ax.barh(stage_names, stage_vals)
                ax.set_xlabel("Seconds")
                ax.invert_yaxis()
            else:
                ax.text(0.5, 0.5, "No stage timings recorded", ha="center", va="center")
            fig.tight_layout()
            pdf.savefig(fig); plt.close(fig)

            fig = plt.figure(figsize=(11.7, 8.3))
            fig.suptitle("Developer diagnostics and data provenance", fontsize=15, fontweight="bold")
            ax = fig.add_axes([0.06, 0.08, 0.88, 0.82]); ax.axis("off")
            text_lines = [
                f"Python: {sys.version}",
                f"OS: {environment['platform']}",
                f"CPU: {environment['processor']} ({environment['cpu_count']} logical cores)",
                f"Packages: {json.dumps(environment['packages'], sort_keys=True)}",
                f"Per-frame evidence rows: {len(frame_records)}; tie-network edge rows: {len(tie_records)}",
                f"Source code SHA-256 fingerprints: {json.dumps(manifest.get('source_code_sha256', {}), sort_keys=True)}",
                f"Decoded cache metrics: {json.dumps(manifest.get('raw_memmap_cache', {}), sort_keys=True)}",
                f"Log available: {bool(log_path and Path(log_path).exists())}",
                "",
                "Interpretation guardrails:",
                "- Bundle-adjustment residual is a relative tie consistency metric, not absolute georeferencing accuracy.",
                "- Tie temperature differences are not reference-target radiometric validation.",
                "- Display blend is visualization only; use measured COG for quantitative analysis.",
                "- Sparse 3D heights are used only inside observed support; unsupported regions use flat-ground fallback.",
            ]
            ax.text(0.01, 0.99, "\n".join(text_lines), va="top", fontsize=9, family="DejaVu Sans",
                    transform=ax.transAxes, wrap=True)
            pdf.savefig(fig); plt.close(fig)
    except Exception as exc:
        pdf_path.unlink(missing_ok=True)
        diagnostics["pdf_report_error"] = f"{type(exc).__name__}: {exc}"
        (run_dir / "diagnostics.json").write_text(json.dumps(diagnostics, indent=2, default=_json_default), encoding="utf-8")

    # Build copy/paste text first. This is the default LLM handoff and does not require a ZIP upload.
    triage_score = _triage_score(findings, quality_gate_details, failed=False)
    diagnostics["triage_score"] = triage_score
    diagnostics["quality_gate_failed_count"] = sum(
        1 for item in quality_gate_details.values()
        if isinstance(item, dict) and item.get("passed") is False
    )
    handoff_text = _write_llm_handoff(
        run_dir, manifest, diagnostics, findings, quality_gate_details,
        log_path=log_path, status="completed", return_code=0,
    )
    (run_dir / "llm_handoff.txt").write_text(handoff_text, encoding="utf-8")
    worst_record = {
        "run_id": str(manifest.get("run_id", run_dir.name)),
        "status": "completed", "triage_score": triage_score,
        "created_utc": diagnostics["report_created_utc"],
        "commit_sha": manifest.get("commit_sha"),
        "frames_ingested": manifest.get("frames_ingested"),
        "connected_components": manifest.get("connected_components"),
        "residual_after_p90_cm": manifest.get("residual_after_p90_cm"),
        "top_findings": [f"{item.get('level')}: {item.get('title')}" for item in findings[:5]],
        "error_lines": log_signals[-5:],
    }
    worst_path = _update_worst_runs_index(run_dir, worst_record)
    (run_dir / "worst_runs_copy.txt").write_text(worst_path.read_text(encoding="utf-8"), encoding="utf-8")
    diagnostics["llm_handoff_file"] = "llm_handoff.txt"
    diagnostics["worst_runs_copy_file"] = "worst_runs_copy.txt"
    (run_dir / "diagnostics.json").write_text(json.dumps(diagnostics, indent=2, default=_json_default), encoding="utf-8")

    # Compact, shareable evidence only: no source frames or large rasters.
    bundle_path = run_dir / "debug_bundle.zip"
    include = [
        "diagnostics.json", "run_manifest.json", "grid_georef.json",
        "frame_diagnostics.csv", "camera_poses.csv", "tie_network.csv",
        "quality_report.html", "quality_report.pdf", "pipeline.log",
        "llm_handoff.txt", "worst_runs_copy.txt",
        "quarantined_frames.json", "preview_measured.png", "preview_blend.png",
    ]
    include.extend(path.name for path in run_dir.iterdir()
                   if path.is_file() and path.suffix.lower() in (".json", ".csv", ".log", ".png", ".html", ".pdf", ".txt"))
    with zipfile.ZipFile(bundle_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=5) as archive:
        for name in sorted(set(include)):
            source = run_dir / name
            if source.exists() and source.is_file() and source.name != bundle_path.name:
                archive.write(source, source.name)
    return {
        "report_html": "quality_report.html",
        "report_pdf": "quality_report.pdf" if pdf_path.exists() else None,
        "diagnostics_json": "diagnostics.json",
        "debug_bundle": "debug_bundle.zip",
        "llm_handoff": "llm_handoff.txt",
        "worst_runs_copy": "worst_runs_copy.txt",
        "triage_score": triage_score,
        "frame_rows": len(frame_records),
        "tie_edges": len(tie_records),
    }




def refresh_debug_bundle(run_dir: Path, log_path: Path | None = None) -> None:
    """Repack evidence after the caller writes final manifest timings and report links."""
    run_dir = Path(run_dir)
    manifest_path = run_dir / "run_manifest.json"
    diagnostics_path = run_dir / "diagnostics.json"
    if diagnostics_path.exists() and manifest_path.exists():
        try:
            diagnostics = json.loads(diagnostics_path.read_text(encoding="utf-8"))
            final_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            diagnostics["manifest"] = final_manifest
            findings = diagnostics.get("findings") or []
            gate_details = diagnostics.get("quality_gate_details") or {}
            handoff = _write_llm_handoff(
                run_dir, final_manifest, diagnostics, findings, gate_details,
                log_path=log_path or (run_dir / "pipeline.log"), status="completed", return_code=0,
            )
            (run_dir / "llm_handoff.txt").write_text(handoff, encoding="utf-8")
            triage_score = _triage_score(findings, gate_details, failed=False)
            diagnostics["triage_score"] = triage_score
            worst_path = _update_worst_runs_index(run_dir, {
                "run_id": str(final_manifest.get("run_id", run_dir.name)),
                "status": "completed", "triage_score": triage_score,
                "created_utc": diagnostics.get("report_created_utc"),
                "commit_sha": final_manifest.get("commit_sha"),
                "frames_ingested": final_manifest.get("frames_ingested"),
                "connected_components": final_manifest.get("connected_components"),
                "residual_after_p90_cm": final_manifest.get("residual_after_p90_cm"),
                "top_findings": [f"{item.get('level')}: {item.get('title')}" for item in findings[:5]],
                "error_lines": (diagnostics.get("runtime_log_signals") or [])[-5:],
            })
            (run_dir / "worst_runs_copy.txt").write_text(worst_path.read_text(encoding="utf-8"), encoding="utf-8")
            diagnostics["llm_handoff_file"] = "llm_handoff.txt"
            diagnostics["worst_runs_copy_file"] = "worst_runs_copy.txt"
            diagnostics["artifacts"] = [
                {"name": item.name, "bytes": item.stat().st_size}
                for item in sorted(run_dir.iterdir()) if item.is_file() and item.name != "debug_bundle.zip"
            ]
            diagnostics_path.write_text(json.dumps(diagnostics, indent=2, default=_json_default), encoding="utf-8")
        except (OSError, json.JSONDecodeError):
            pass
    include = [
        "diagnostics.json", "run_manifest.json", "grid_georef.json",
        "frame_diagnostics.csv", "camera_poses.csv", "tie_network.csv",
        "quality_report.html", "quality_report.pdf", "pipeline.log",
        "llm_handoff.txt", "worst_runs_copy.txt",
        "quarantined_frames.json", "preview_measured.png", "preview_blend.png",
    ]
    bundle = run_dir / "debug_bundle.zip"
    include.extend(path.name for path in run_dir.iterdir()
                   if path.is_file() and path.suffix.lower() in (".json", ".csv", ".log", ".png", ".html", ".pdf", ".txt"))
    with zipfile.ZipFile(bundle, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=5) as archive:
        for name in sorted(set(include)):
            src = run_dir / name
            if src.exists() and src.is_file() and src.name != bundle.name:
                archive.write(src, name)
        if log_path and Path(log_path).exists() and Path(log_path).resolve() != (run_dir / "pipeline.log").resolve():
            archive.write(log_path, "pipeline.log")

def write_failure_bundle(run_dir: Path, run_id: str, return_code: int, log_path: Path | None = None) -> None:
    """Preserve failure context even when the processing pipeline exits early."""
    run_dir = Path(run_dir)
    run_dir.mkdir(parents=True, exist_ok=True)
    log_text = ""
    if log_path and Path(log_path).exists():
        try:
            with Path(log_path).open("rb") as stream:
                stream.seek(max(0, Path(log_path).stat().st_size - 262144))
                log_text = stream.read().decode("utf-8", errors="replace")
        except OSError:
            log_text = ""
    tail = [line.strip() for line in log_text.splitlines() if line.strip()]
    source_paths = {
        "heliomap_pipeline.py": Path(__file__).with_name("heliomap_pipeline.py"),
        "geometry3d.py": Path(__file__).with_name("geometry3d.py"),
        "diagnostics_report.py": Path(__file__),
    }
    code_hashes = {}
    import hashlib
    for name, source in source_paths.items():
        if source.exists():
            try:
                code_hashes[name] = hashlib.sha256(source.read_bytes()).hexdigest()
            except OSError:
                code_hashes[name] = "read-error"
    error_lines = [line for line in tail if any(token in line.lower() for token in ("error", "exception", "traceback", "failed"))][-100:]
    triage_score = _triage_score([{"level": "critical", "title": "Run failed"}], {}, failed=True)
    failure = {
        "run_id": run_id, "status": "failed", "return_code": return_code,
        "created_utc": dt.datetime.now(dt.timezone.utc).isoformat(),
        "environment": {"python": sys.version, "platform": platform.platform(), "packages": _package_versions()},
        "source_code_sha256": code_hashes,
        "log_file": str(log_path) if log_path else None,
        "error_lines": error_lines, "log_tail": tail[-100:], "triage_score": triage_score,
    }
    failure_path = run_dir / "failure_diagnostics.json"
    failure_path.write_text(json.dumps(failure, indent=2), encoding="utf-8")
    handoff_lines = [
        "HELIO MAP - COPY/PASTE LLM FAILURE HANDOFF",
        "Read docs/LLM_HANDOFF_PLAYBOOK.pdf and docs/FAILURE_TRIAGE_AND_EVIDENCE.pdf first.",
        "Diagnose only from supplied evidence. Do not invent missing values or request source ZIPs by default.",
        f"RUN_ID: {run_id}", f"STATUS: FAILED", f"RETURN_CODE: {return_code}",
        f"CREATED_UTC: {failure['created_utc']}", f"PLATFORM: {failure['environment']['platform']}",
        f"PYTHON: {sys.version}", f"DEPENDENCIES: {json.dumps(failure['environment']['packages'], sort_keys=True)}",
        f"SOURCE_CODE_SHA256: {json.dumps(code_hashes, sort_keys=True)}",
        f"ERROR_LINES: {json.dumps(error_lines[-60:])}", "",
        "LAST PIPELINE LOG LINES:", *tail[-80:], "",
        "PARTIAL ARTIFACTS:", *[p.name for p in sorted(run_dir.iterdir()) if p.is_file()], "",
        "NEXT ACTION: identify the failed stage and likely cause from exact log evidence; propose one targeted fix and only required runtime/regression checks.",
        "Do not claim dataset, geospatial, or radiometric accuracy from a failed run.",
    ]
    (run_dir / "llm_handoff.txt").write_text("\\n".join(handoff_lines) + "\\n", encoding="utf-8")
    diag_root = _update_worst_runs_index(run_dir, {
        "run_id": run_id, "status": "failed", "triage_score": triage_score,
        "created_utc": failure["created_utc"], "commit_sha": None,
        "frames_ingested": None, "connected_components": None, "residual_after_p90_cm": None,
        "top_findings": ["critical: run failed before successful completion"],
        "error_lines": error_lines[-5:],
    })
    (run_dir / "worst_runs_copy.txt").write_text(diag_root.read_text(encoding="utf-8"), encoding="utf-8")
    with zipfile.ZipFile(run_dir / "debug_bundle.zip", "w", compression=zipfile.ZIP_DEFLATED, compresslevel=5) as archive:
        for name in ("failure_diagnostics.json", "llm_handoff.txt", "worst_runs_copy.txt",
                     "run_manifest.json", "grid_georef.json", "quarantined_frames.json",
                     "preview_measured.png", "preview_blend.png", "frame_diagnostics.csv", "tie_network.csv"):
            evidence = run_dir / name
            if evidence.exists() and evidence.is_file():
                archive.write(evidence, name)
        if log_path and Path(log_path).exists():
            archive.write(log_path, "pipeline.log")
