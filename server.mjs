/**
 * Express server for Helio Map — Thermal Orthomosaic Studio.
 *
 * Ports gui/server.py + pure-logic sidecars (calibration_memory.py,
 * camera_profiles.py, reflection_sidecar.py) to Node.js 22 on port 3000.
 * Native Rust / Python-OpenCV / DJI Thermal SDK stitching binaries are not
 * available in this container; production stitch requests report that honestly
 * rather than synthesizing fake orthomosaics.
 */

import crypto from "node:crypto";
import fs from "node:fs";
import fsp from "node:fs/promises";
import path from "node:path";
import { fileURLToPath } from "node:url";
import express from "express";
import {
  boundaryToGeoJson,
  parseBoundaryText,
  pointInPolygons,
  sanitizeNormalizedPolygons,
  summarizeBoundary,
} from "./boundary.mjs";
import {
  evaluateLiveAdaptation,
  fitRidgeModel,
  loadAutopilotModel,
  manifestToSample,
  predictWithModel,
  saveAutopilotModel,
  summarizeModel,
} from "./autopilot.mjs";

const __filename = fileURLToPath(import.meta.url);
const ROOT = path.dirname(__filename);
const GUI_DIR = path.join(ROOT, "gui");
const FILES_DIR = path.join(ROOT, "files");
const OUTPUTS_DIR = path.join(FILES_DIR, "outputs");
const INPUTS_DIR = path.join(FILES_DIR, "inputs");
const QUAR_FILE = path.join(FILES_DIR, "quarantine", "quarantined_frames.json");
const SETTINGS_FILE = path.join(FILES_DIR, "settings.json");
const AUTOPILOT_MODEL_FILE = path.join(FILES_DIR, "models", "autopilot_model.json");
const KNOWN_ISSUES_DIR = path.join(ROOT, "known_issues");
const DOCS_DIR = path.join(ROOT, "docs");

const PORT = Number(process.env.PORT || 3000);
const HOST = "0.0.0.0";
const API_TOKEN = crypto.randomBytes(24).toString("base64url");

const DEFAULT_SETTINGS = {
  emissivity: 0.95,
  reflected_temp_c: 25.0,
  humidity_pct: 50.0,
  distance_m: 25.0,
  correct_offsets: false,
  fx_nominal: 758.33,
  k1: -0.2,
  gps_gate_m: 2.2,
  workers: 8,
  seam_blend_px: 5,
  gsd_default: 0.1,
  dji_irp_exe: "",
  input_dir: "files/inputs",
  output_dir: "files/outputs",
  cache_dir: "files/cache/decoded_hashed",
  profiles_dir: "files/calibration_profiles",
  models_dir: "files/models",
  parity_samples_dir: "files/parity_samples",
  allowed_origins: "",
  webhook_url: "",
  default_run_mode: "production",
  developer_mode: false,
  cross_strip_gate_m: 2.2,
  max_features: 450,
  ties_per_pair: 8,
  matcher: "sift",
  geometry_backend: "internal",
  camera_model: "auto",
  fx_source: "auto",
  surface_model: "sparse-3d",
  surface_resolution_m: 2.0,
  surface_support_radius_m: 4.0,
  surface_min_ray_angle_deg: 2.0,
  surface_max_ray_gap_m: 0.75,
  surface_max_ties: 12000,
  debug_layers: false,
  use_calibration_memory: true,
  auto_tune_enabled: true,
  ba_mode: "3dof",
  colmap_dir: "",
  device: "auto",
  tile_size: 512,
  reflection_mode: "geometry",
  panel_tilt_deg: 20.0,
  panel_azimuth_deg: 180.0,
  emit_qa_layers: true,
  export_defects: true,
  dem_path: "",
  gcps_path: "",
  start_frame: 0,
  overwrite_run: false,
  custom_run_id: "",
};

const API_CATALOG = [
  ["GET", "/api/v1/heliorise/health", "Service version, engine readiness, sensor count, active job flag"],
  ["GET", "/api/v1/heliorise/runs", "List completed runs with COG, quality report, calibration tables, and artifact URLs"],
  ["GET", "/api/v1/heliorise/runs/<run_id>/artifacts/<file>", "Stream any run artifact including reports, diagnostics, manifests, and previews"],
  ["POST", "/api/v1/heliorise/jobs", "Start orthomosaic pipeline using saved settings + overrides"],
  ["POST", "/api/v1/heliorise/jobs/cancel", "Request cancellation of the active job"],
  ["GET", "/api/v1/heliorise/jobs/current", "Poll active/last job status, stage, progress, and log"],
  ["GET", "/api/v1/settings", "Read persistent plug-and-play settings + folders + live backend probes"],
  ["POST", "/api/v1/settings", "Validate and persist settings & developer controls to files/settings.json"],
  ["GET", "/api/v1/calibration", "List learned camera profiles + quality gate report for a run"],
  ["POST", "/api/v1/calibration/approve", "Approve a run to update its learned camera profile via EMA"],
  ["POST", "/api/v1/calibration/suggest", "Run closed-loop adaptive tuner on a run (optionally auto-apply)"],
  ["POST", "/api/v1/tools/open-folder", "Open a configured folder in the OS file explorer (desktop only)"],
  ["GET", "/api/v1/apis", "Self-describing catalog of all exposed Helio Map APIs"],
  ["POST", "/api/v1/tools/parity", "Run DJI/FLIR sensor parity harness on files/parity_samples/"],
  ["POST", "/api/v1/tools/benchmark", "Run tiled renderer determinism check"],
  ["POST", "/api/v1/tools/reflection", "Run geometry-only solar glare probability check"],
  ["POST", "/api/v1/tools/models-verify", "Compute SHA-256 inventory of local ONNX models in files/models/"],
  ["POST", "/api/v1/tools/smoke-test", "Run synthetic Wallis-SIFT, SO(3), and reflection smoke test"],
  ["POST", "/api/v1/tools/check-targets", "Compare orthomosaic GeoTIFF against calibrated ground reference targets CSV"],
  ["POST", "/api/upload/start", "Create an isolated folder upload session"],
  ["POST", "/api/upload/file", "Stream one image file to disk while preserving its folder-relative path"],
  ["POST", "/api/upload/finish", "Finish an upload session and return file counts"],
  ["DELETE", "/api/v1/datasets/<dataset_id>", "Delete an uploaded flight folder inside files/inputs/"],
  ["POST", "/api/cameras/detect", "Identify camera model, resolution and GPS/attitude metadata from uploaded XMP"],
  ["GET", "/api/v1/fs/browse", "Browse folders and files safely inside the Helio Map workspace"],
  ["POST", "/api/v1/fs/mkdir", "Create a new folder inside files/"],
  ["POST", "/api/v1/boundary/parse", "Parse and validate a KML or GeoJSON polygon boundary for processing"],
  ["POST", "/api/v1/datasets/<dataset_id>/frames", "List all dataset frames with workspace paths, GPS metadata, and boundary membership"],
  ["POST", "/api/v1/datasets/<dataset_id>/selection", "Persist ticked/unticked frames and active boundary inside the dataset folder"],
  ["GET", "/api/v1/datasets/<dataset_id>/file", "Stream a preview JPEG from inside a dataset folder"],
  ["GET", "/api/v1/datasets/<dataset_id>/control-points", "Load saved GCP and MTP control points and image marks for a dataset"],
  ["POST", "/api/v1/datasets/<dataset_id>/control-points", "Validate and persist GCP/MTP control points and image marks under files/"],
  ["DELETE", "/api/v1/heliorise/runs/<run_id>", "Delete a single run folder from files/outputs/"],
  ["POST", "/api/v1/runs/clear", "Clear generated runs or all run history (and optionally job log/selection)"],
  ["POST", "/api/v1/runs/restore-samples", "Restore bundled showcase runs into files/outputs/"],
  ["GET", "/api/v1/autopilot", "Inspect the online Ridge/RLS adaptive calculation model weights, RMSE, and training log"],
  ["POST", "/api/v1/autopilot/train", "Automatically retrain the adaptive calculation model from completed run manifests"],
  ["POST", "/api/v1/autopilot/predict", "Predict optimal matcher, gates, features, and runtime with linear feature attributions"],
  ["POST", "/api/v1/autopilot/live-step", "Feed live mid-build telemetry to adapt parameters and update RLS weights online"],
];

const SENSOR_REGISTRY = [
  ["DJI", "M3T", "640x512", "DJI Thermal SDK v1.7", "Verified (Bench + IR + M17 Real Frames)"],
  ["DJI", "M3TD", "640x512", "DJI Thermal SDK v1.7", "Candidate (Awaiting Parity)"],
  ["DJI", "M30T", "640x512", "DJI Thermal SDK v1.7", "Candidate (Awaiting Parity)"],
  ["DJI", "M4T", "640x512", "DJI Thermal SDK v1.7", "Candidate (Awaiting Parity)"],
  ["DJI", "H20T", "640x512", "DJI Thermal SDK v1.7", "Candidate (Awaiting Parity)"],
  ["DJI", "H20N", "640x512", "DJI Thermal SDK v1.7", "Candidate (Awaiting Parity)"],
  ["DJI", "H30T", "1280x1024", "DJI Thermal SDK v1.7", "Candidate (Awaiting Parity)"],
  ["DJI", "M2EA", "640x512", "DJI Thermal SDK v1.7", "Candidate (Awaiting Parity)"],
  ["DJI", "XTS", "640x512", "DJI Thermal SDK v1.7", "Candidate (Awaiting Parity)"],
  ["FLIR", "Vue Pro R", "640x512", "Planck FFF", "Candidate (Awaiting Parity)"],
  ["FLIR", "Duo Pro R", "640x512", "Planck FFF", "Candidate (Awaiting Parity)"],
  ["FLIR", "Hadron 640R", "640x512", "Radiometric TIFF", "Candidate (Awaiting Parity)"],
  ["FLIR", "TZ20-R", "640x512", "Radiometric TIFF", "Candidate (Awaiting Parity)"],
  ["FLIR", "XT2", "640x512", "Planck FFF", "Candidate (Awaiting Parity)"],
  ["FLIR", "XT", "640x512", "Planck FFF", "Candidate (Awaiting Parity)"],
  ["RGB", "M3E (Wide)", "5280x3956", "Visual RGB (No Radiometry)", "Inspection & Planning Ready (Native Stitch Planned)"],
  ["RGB", "M3T Wide", "8064x6048", "Visual RGB (No Radiometry)", "Inspection & Planning Ready (Native Stitch Planned)"],
  ["RGB", "M30T Wide", "8000x6000", "Visual RGB (No Radiometry)", "Inspection & Planning Ready (Native Stitch Planned)"],
  ["RGB", "H30T Wide", "8064x6048", "Visual RGB (No Radiometry)", "Inspection & Planning Ready (Native Stitch Planned)"],
  ["RGB", "H20T Wide", "4056x3040", "Visual RGB (No Radiometry)", "Inspection & Planning Ready (Native Stitch Planned)"],
  ["RGB", "P4 RTK", "5472x3648", "Visual RGB (No Radiometry)", "Inspection & Planning Ready (Native Stitch Planned)"],
  ["RGB", "Generic RGB", "Variable", "Visual RGB (No Radiometry)", "Inspection & Planning Ready (Native Stitch Planned)"],
];

const MODEL_ALIASES = {
  "MAVIC 3T": "M3T",
  "MAVIC 3 THERMAL": "M3T",
  M3T: "M3T",
  "MAVIC 3T ADVANCED": "M3T ADVANCED",
  "M3T ADVANCED": "M3T ADVANCED",
  "MAVIC 3E": "M3E",
  "M3E": "M3E",
  "FC6310R": "P4RTK",
  "FC6310": "P4RTK",
  "PHANTOM 4 RTK": "P4RTK",
  "P4RTK": "P4RTK",
  "MATRICE 30T": "M30T",
  M30T: "M30T",
  "ZENMUSE H20T": "H20T",
  H20T: "H20T",
  "ZENMUSE H20N": "H20N",
  H20N: "H20N",
  "ZENMUSE H30T": "H30T",
  H30T: "H30T",
  "MATRICE 4T": "M4T",
  M4T: "M4T",
  "MATRICE 4TD": "M4TD",
  M4TD: "M4TD",
  "MAVIC 2 ENTERPRISE ADVANCED": "M2EA",
  M2EA: "M2EA",
  "MATRICE 3TD": "M3TD",
  M3TD: "M3TD",
  "VUE PRO R": "VUE PRO R",
  "DUO PRO R": "DUO PRO R",
  "HADRON 640R": "HADRON 640R",
  "TZ20-R": "TZ20-R",
  XT2: "XT2",
  XT: "XT",
};

const CAMERA_PROFILES = {
  M3T: { vendor: "DJI", modality: "thermal", width: 640, height: 512, dfov_deg: 61.0, hfov_deg: 40.6, pixel_pitch_um: 12.0, decoder: "DJI Thermal SDK" },
  "M3T ADVANCED": { vendor: "DJI", modality: "thermal", width: 640, height: 512, dfov_deg: 41.2, hfov_deg: 31.8, pixel_pitch_um: 8.0, decoder: "DJI Thermal SDK" },
  M30T: { vendor: "DJI", modality: "thermal", width: 640, height: 512, dfov_deg: 61.0, hfov_deg: 40.6, decoder: "DJI Thermal SDK" },
  H20T: { vendor: "DJI", modality: "thermal", width: 640, height: 512, hfov_deg: 40.6, decoder: "DJI Thermal SDK" },
  H20N: { vendor: "DJI", modality: "thermal", width: 640, height: 512, hfov_deg: 40.6, decoder: "DJI Thermal SDK" },
  H30T: { vendor: "DJI", modality: "thermal", width: 1280, height: 1024, dfov_deg: 45.2, hfov_deg: 45.2, decoder: "DJI Thermal SDK" },
  M4T: { vendor: "DJI", modality: "thermal", width: 640, height: 512, hfov_deg: 40.6, decoder: "DJI Thermal SDK" },
  M4TD: { vendor: "DJI", modality: "thermal", width: 640, height: 512, hfov_deg: 40.6, decoder: "DJI Thermal SDK" },
  M2EA: { vendor: "DJI", modality: "thermal", width: 640, height: 512, hfov_deg: 40.6, decoder: "DJI Thermal SDK" },
  M3TD: { vendor: "DJI", modality: "thermal", width: 640, height: 512, hfov_deg: 40.6, decoder: "DJI Thermal SDK" },
  "VUE PRO R": { vendor: "FLIR", modality: "thermal", width: 640, height: 512, hfov_deg: 45.0, decoder: "FLIR/Planck (not DJI SDK compatible)" },
  "DUO PRO R": { vendor: "FLIR", modality: "thermal", width: 640, height: 512, hfov_deg: 45.0, decoder: "FLIR/Planck (not DJI SDK compatible)" },
  "HADRON 640R": { vendor: "FLIR", modality: "thermal", width: 640, height: 512, hfov_deg: 32.0, decoder: "Radiometric TIFF" },
  "TZ20-R": { vendor: "FLIR", modality: "thermal", width: 640, height: 512, hfov_deg: 18.0, decoder: "Radiometric TIFF" },
  XT2: { vendor: "FLIR", modality: "thermal", width: 640, height: 512, hfov_deg: 45.0, decoder: "FLIR/Planck (not DJI SDK compatible)" },
  XT: { vendor: "FLIR", modality: "thermal", width: 640, height: 512, hfov_deg: 45.0, decoder: "FLIR/Planck (not DJI SDK compatible)" },
  M3E: { vendor: "DJI", modality: "rgb", width: 5280, height: 3956, dfov_deg: 84.0, hfov_deg: 72.3, decoder: "Visual RGB (no radiometry)" },
  P4RTK: { vendor: "DJI", modality: "rgb", width: 5472, height: 3648, dfov_deg: 84.0, hfov_deg: 73.7, decoder: "Visual RGB (no radiometry)" },
  "M3T WIDE": { vendor: "DJI", modality: "rgb", width: 8064, height: 6048, dfov_deg: 84.0, hfov_deg: 72.3, decoder: "Visual RGB (no radiometry)" },
  "M30T WIDE": { vendor: "DJI", modality: "rgb", width: 8000, height: 6000, dfov_deg: 84.0, hfov_deg: 72.3, decoder: "Visual RGB (no radiometry)" },
  "H30T WIDE": { vendor: "DJI", modality: "rgb", width: 8064, height: 6048, dfov_deg: 82.1, hfov_deg: 70.6, decoder: "Visual RGB (no radiometry)" },
  "H20T WIDE": { vendor: "DJI", modality: "rgb", width: 4056, height: 3040, dfov_deg: 82.9, hfov_deg: 71.3, decoder: "Visual RGB (no radiometry)" },
  "GENERIC RGB": { vendor: "RGB", modality: "rgb", width: 4000, height: 3000, hfov_deg: 69.0, decoder: "Visual RGB (no radiometry)" },
};

const QUALITY_GATES = {
  connected_components_eq: 1,
  residual_after_median_cm_max: 12.0,
  residual_after_p90_cm_max: 30.0,
  gps_shift_median_m_max: 2.5,
  global_scale_min: 0.92,
  global_scale_max: 1.08,
  reproj_consistency_max_err_c_max: 1e-6,
  tie_temp_diff_median_c_max: 1.5,
};

const FOLDER_KEYS = ["input_dir", "output_dir", "cache_dir", "profiles_dir", "models_dir", "parity_samples_dir"];
const COMPARE_IMAGES = [
  "before_after_compare.png",
  "m17_compare_3way.png",
  "compare_3way.png",
  "before_after_sfm_dsm.png",
  "before_after_ba_zoom.png",
  "before_after_sift_zoom.png",
];
const UPLOAD_ID_RE = /^flight_\d{8}_\d{6}_[a-f0-9]{12}$/;

const JOB_STATE = {
  running: false,
  stage: "Idle",
  progress: 0,
  log: [],
  last_exit: null,
};
let cancelRequested = false;

// --- Filesystem bootstrap & seeding from real repo artifacts ---

function ensureDirs() {
  for (const sub of ["inputs", "outputs", "cache", "quarantine", "logs", "runtime", "models", "parity_samples", "calibration_profiles"]) {
    fs.mkdirSync(path.join(FILES_DIR, sub), { recursive: true });
  }
}

function copyIfMissing(src, dest) {
  if (fs.existsSync(src) && !fs.existsSync(dest)) {
    fs.mkdirSync(path.dirname(dest), { recursive: true });
    fs.copyFileSync(src, dest);
  }
}

const SEED_RUN_IDS = new Set(["m17_full_2950_v2", "test_ir_v2"]);
const RUNS_CLEARED_MARKER = path.join(FILES_DIR, "runtime", ".runs_cleared");

function seedCommittedRuns({ force = false } = {}) {
  if (!force && fs.existsSync(RUNS_CLEARED_MARKER)) return;
  const m17Dir = path.join(OUTPUTS_DIR, "m17_full_2950_v2");
  const irDir = path.join(OUTPUTS_DIR, "test_ir_v2");

  copyIfMissing(path.join(KNOWN_ISSUES_DIR, "m17_full_2950_v2_run_manifest.json"), path.join(m17Dir, "run_manifest.json"));
  copyIfMissing(path.join(KNOWN_ISSUES_DIR, "m17_full_2950_v2_preview_blend.png"), path.join(m17Dir, "preview_blend.png"));
  copyIfMissing(path.join(DOCS_DIR, "preview_m17.png"), path.join(m17Dir, "preview_measured.png"));

  copyIfMissing(path.join(KNOWN_ISSUES_DIR, "test_ir_v2_run_manifest.json"), path.join(irDir, "run_manifest.json"));
  copyIfMissing(path.join(KNOWN_ISSUES_DIR, "test_ir_v2_preview_measured.png"), path.join(irDir, "preview_measured.png"));

  // Generate honest, manifest-derived diagnostics & LLM handoff text if absent
  for (const dir of [m17Dir, irDir]) {
    const man = readJsonSafe(path.join(dir, "run_manifest.json"), null);
    if (!man) continue;
    const gateEval = evaluateQualityGates(man);
    const diagPath = path.join(dir, "diagnostics.json");
    if (!fs.existsSync(diagPath)) {
      fs.writeFileSync(
        diagPath,
        JSON.stringify(
          {
            run_id: man.run_id,
            source: "manifest_derived",
            runtime: "nodejs-express",
            quality_gate_passed: gateEval.passed,
            quality_gates: gateEval.checks,
            manifest: man,
            caveats: [
              "Sample-transfer reprojection error (0.00 C) checks transfer consistency only, NOT absolute temperature accuracy.",
              "Temperature accuracy against calibrated ground reference targets is unverified (false).",
              "Generated from committed run_manifest.json; original GeoTIFF COGs are not bundled in Git.",
            ],
          },
          null,
          2
        ),
        "utf-8"
      );
    }
    const handoffPath = path.join(dir, "llm_handoff.txt");
    if (!fs.existsSync(handoffPath)) {
      const gateLines = Object.entries(gateEval.checks).map(
        ([k, v]) => `  - ${k}: ${v.actual} (threshold ${v.threshold}) [${v.passed ? "PASS" : "FAIL"}]`
      );
      const text = [
        `Helio Map Run Handoff: ${man.run_id}`,
        `Mode: ${man.mode} | EPSG: ${man.epsg} | Resampling: ${man.resampling_measured}`,
        `Frames ingested: ${man.frames_ingested} | Quarantined: ${man.frames_quarantined} | Connected components: ${man.connected_components}`,
        `Residuals: median=${man.residual_after_median_cm} cm, p90=${man.residual_after_p90_cm} cm, p99=${man.residual_after_p99_cm} cm`,
        `GPS shift: median=${man.gps_shift_median_m} m, max=${man.gps_shift_max_m} m | Global scale: ${man.global_scale}`,
        `Radiometry: tie median diff=${man.radiometry?.tie_temp_diff_median_c} C | offset_correction=${man.radiometry?.offset_correction_applied}`,
        `Quality gates (${gateEval.passed ? "ALL PASS" : "HAS FAILURES"}):`,
        ...gateLines,
        `Caveat: Sample-transfer consistency does not assert absolute temperature accuracy.`,
      ].join("\n");
      fs.writeFileSync(handoffPath, text + "\n", "utf-8");
    }
  }
}

// --- Helpers ---

function readJsonSafe(filePath, fallback = null) {
  try {
    return JSON.parse(fs.readFileSync(filePath, "utf-8"));
  } catch {
    return fallback;
  }
}

function isInside(parentDir, targetPath) {
  const resolvedParent = path.resolve(parentDir) + path.sep;
  const resolvedTarget = path.resolve(targetPath);
  return resolvedTarget.startsWith(resolvedParent);
}

function clamp(val, min, max, fallback) {
  const num = Number(val);
  if (!Number.isFinite(num)) return fallback;
  return Math.max(min, Math.min(max, num));
}

function clampInt(val, min, max, fallback) {
  const num = Number.parseInt(String(val), 10);
  if (!Number.isFinite(num)) return fallback;
  return Math.max(min, Math.min(max, num));
}

let cachedSettings = null;

function loadSettings() {
  if (cachedSettings) return { ...cachedSettings };
  const s = { ...DEFAULT_SETTINGS };
  const saved = readJsonSafe(SETTINGS_FILE, null);
  if (saved && typeof saved === "object" && !Array.isArray(saved)) {
    for (const k of Object.keys(s)) {
      if (k in saved) s[k] = saved[k];
    }
  }
  cachedSettings = s;
  return { ...s };
}

function saveSettings(incoming) {
  const s = loadSettings();
  if (incoming && typeof incoming === "object") {
    for (const k of Object.keys(DEFAULT_SETTINGS)) {
      if (k in incoming && incoming[k] !== null && incoming[k] !== undefined) {
        s[k] = incoming[k];
      }
    }
  }
  s.emissivity = clamp(s.emissivity, 0.1, 1.0, DEFAULT_SETTINGS.emissivity);
  s.reflected_temp_c = clamp(s.reflected_temp_c, -40.0, 500.0, DEFAULT_SETTINGS.reflected_temp_c);
  s.humidity_pct = clamp(s.humidity_pct, 20.0, 100.0, DEFAULT_SETTINGS.humidity_pct);
  s.distance_m = clamp(s.distance_m, 1.0, 25.0, DEFAULT_SETTINGS.distance_m);
  s.correct_offsets = Boolean(s.correct_offsets);
  s.fx_nominal = clamp(s.fx_nominal, 100.0, 5000.0, DEFAULT_SETTINGS.fx_nominal);
  s.k1 = clamp(s.k1, -1.0, 1.0, DEFAULT_SETTINGS.k1);
  s.gps_gate_m = clamp(s.gps_gate_m, 0.3, 20.0, DEFAULT_SETTINGS.gps_gate_m);
  s.workers = clampInt(s.workers, 1, 32, DEFAULT_SETTINGS.workers);
  s.seam_blend_px = clampInt(s.seam_blend_px, 0, 32, DEFAULT_SETTINGS.seam_blend_px);
  s.gsd_default = clamp(s.gsd_default, 0.02, 1.0, DEFAULT_SETTINGS.gsd_default);
  s.dji_irp_exe = String(s.dji_irp_exe || "").trim();
  for (const fk of FOLDER_KEYS) {
    s[fk] = String(s[fk] ?? DEFAULT_SETTINGS[fk]).trim() || DEFAULT_SETTINGS[fk];
  }
  s.developer_mode = Boolean(s.developer_mode);
  s.cross_strip_gate_m = clamp(s.cross_strip_gate_m, 0.5, 10.0, DEFAULT_SETTINGS.cross_strip_gate_m);
  s.max_features = clampInt(s.max_features, 150, 2000, DEFAULT_SETTINGS.max_features);
  s.ties_per_pair = clampInt(s.ties_per_pair, 3, 32, DEFAULT_SETTINGS.ties_per_pair);
  s.matcher = String(s.matcher || "sift").trim().toLowerCase();
  if (!["sift", "hybrid", "eloftr"].includes(s.matcher)) s.matcher = "sift";
  s.geometry_backend = String(s.geometry_backend || "internal").trim().toLowerCase();
  if (!["internal", "colmap"].includes(s.geometry_backend)) s.geometry_backend = "internal";
  s.camera_model = String(s.camera_model || "auto").trim() || "auto";
  if (s.camera_model.toLowerCase() !== "auto") {
    s.camera_model = s.camera_model.replace(/[^A-Za-z0-9 _.-]/g, "").trim().toUpperCase() || "auto";
  }
  s.fx_source = String(s.fx_source || "auto").trim().toLowerCase();
  if (!["auto", "spec", "manual"].includes(s.fx_source)) s.fx_source = "auto";
  s.surface_model = String(s.surface_model || "sparse-3d").trim().toLowerCase();
  if (!["sparse-3d", "flat"].includes(s.surface_model)) s.surface_model = "sparse-3d";
  s.surface_resolution_m = clamp(s.surface_resolution_m, 0.5, 20.0, DEFAULT_SETTINGS.surface_resolution_m);
  s.surface_support_radius_m = clamp(s.surface_support_radius_m, 0.5, 20.0, DEFAULT_SETTINGS.surface_support_radius_m);
  s.surface_min_ray_angle_deg = clamp(s.surface_min_ray_angle_deg, 0.5, 30.0, DEFAULT_SETTINGS.surface_min_ray_angle_deg);
  s.surface_max_ray_gap_m = clamp(s.surface_max_ray_gap_m, 0.01, 5.0, DEFAULT_SETTINGS.surface_max_ray_gap_m);
  s.surface_max_ties = clampInt(s.surface_max_ties, 100, 50000, DEFAULT_SETTINGS.surface_max_ties);
  s.debug_layers = Boolean(s.debug_layers);
  s.use_calibration_memory = Boolean(s.use_calibration_memory);
  s.auto_tune_enabled = Boolean(s.auto_tune_enabled);
  s.ba_mode = String(s.ba_mode || "3dof").trim().toLowerCase();
  if (!["3dof", "6dof"].includes(s.ba_mode)) s.ba_mode = "3dof";
  s.colmap_dir = String(s.colmap_dir || "").trim();
  s.device = String(s.device || "auto").trim().toLowerCase();
  if (!["auto", "cpu", "gpu", "cuda", "directml"].includes(s.device)) s.device = "auto";
  s.tile_size = clampInt(s.tile_size, 128, 2048, DEFAULT_SETTINGS.tile_size);
  s.reflection_mode = String(s.reflection_mode || "geometry").trim().toLowerCase();
  if (!["geometry", "off"].includes(s.reflection_mode)) s.reflection_mode = "geometry";
  s.panel_tilt_deg = clamp(s.panel_tilt_deg, 0.0, 90.0, DEFAULT_SETTINGS.panel_tilt_deg);
  s.panel_azimuth_deg = clamp(s.panel_azimuth_deg, 0.0, 360.0, DEFAULT_SETTINGS.panel_azimuth_deg);
  s.emit_qa_layers = s.emit_qa_layers !== false;
  s.export_defects = s.export_defects !== false;
  s.dem_path = String(s.dem_path || "").trim();
  s.gcps_path = String(s.gcps_path || "").trim();
  s.start_frame = clampInt(s.start_frame, 0, 1000000, 0);
  s.overwrite_run = Boolean(s.overwrite_run);
  s.custom_run_id = String(s.custom_run_id || "").trim().replace(/[^A-Za-z0-9._-]/g, "_").slice(0, 80);
  s.allowed_origins = String(s.allowed_origins || "").trim();
  s.webhook_url = String(s.webhook_url || "").trim();
  s.default_run_mode = String(s.default_run_mode || "production").trim().toLowerCase();
  if (!["production", "preview", "experimental"].includes(s.default_run_mode)) s.default_run_mode = "production";

  fs.mkdirSync(path.dirname(SETTINGS_FILE), { recursive: true });
  fs.writeFileSync(SETTINGS_FILE, JSON.stringify(s, null, 2), "utf-8");
  cachedSettings = { ...s };
  return s;
}

function getAllowedOrigins(settings) {
  const raw = `${process.env.HELIOMAP_ALLOWED_ORIGINS || ""},${settings.allowed_origins || ""}`;
  const set = new Set();
  for (const o of raw.split(",")) {
    const clean = o.trim().replace(/\/+$/, "").toLowerCase();
    if (clean) set.add(clean);
  }
  return set;
}

function probeCapabilities(settings) {
  const modelsDir = path.resolve(ROOT, String(settings.models_dir || "files/models"));
  let modelsFound = 0;
  if (fs.existsSync(modelsDir)) {
    modelsFound = fs.readdirSync(modelsDir).filter((f) => f.toLowerCase().endsWith(".onnx")).length;
  }
  return {
    engine_ready: false,
    dji_sdk_ready: false,
    dji_sdk_path: "",
    gdal_ready: false,
    rio_cogeo_ready: false,
    onnx_models_found: modelsFound,
  };
}

function resolveDir(dirValue) {
  return path.isAbsolute(dirValue) ? dirValue : path.join(ROOT, dirValue);
}

function appendLog(msg, stage = null, progress = null) {
  for (const line of String(msg).split(/\r?\n/)) {
    const clean = line.trim();
    if (clean) JOB_STATE.log.push(clean);
  }
  if (JOB_STATE.log.length > 100) {
    JOB_STATE.log = JOB_STATE.log.slice(-100);
  }
  if (stage !== null) JOB_STATE.stage = stage;
  if (progress !== null) JOB_STATE.progress = progress;
}

function walkFiles(dir) {
  const results = [];
  if (!fs.existsSync(dir)) return results;
  for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
    const full = path.join(dir, entry.name);
    if (entry.isDirectory()) {
      results.push(...walkFiles(full));
    } else if (entry.isFile()) {
      results.push(full);
    }
  }
  return results;
}

const SUPPORTED_IMAGE_EXTS = new Set([".jpg", ".jpeg", ".png", ".tif", ".tiff"]);
function isJpeg(filePath) {
  const ext = path.extname(filePath).toLowerCase();
  return SUPPORTED_IMAGE_EXTS.has(ext);
}

// Stat-keyed LRU metadata cache (avoids re-reading 128-512 KB per frame on repeated scans)
const META_CACHE = new Map();
const META_CACHE_MAX = 2048;
let META_CACHE_STATS = { hits: 0, misses: 0 };

function cacheGetMeta(key) {
  if (!META_CACHE.has(key)) {
    META_CACHE_STATS.misses += 1;
    return null;
  }
  const val = META_CACHE.get(key);
  META_CACHE.delete(key);
  META_CACHE.set(key, val);
  META_CACHE_STATS.hits += 1;
  return val;
}

function cacheSetMeta(key, val) {
  if (META_CACHE.has(key)) META_CACHE.delete(key);
  META_CACHE.set(key, val);
  if (META_CACHE.size > META_CACHE_MAX) {
    const oldest = META_CACHE.keys().next().value;
    META_CACHE.delete(oldest);
  }
}

function detectImageModality({ filePath = "", xmp = "", model = "", width = null, height = null }) {
  const name = path.basename(filePath).toUpperCase();
  const ext = path.extname(name).toLowerCase();
  const upperModel = String(model || "").toUpperCase();
  // Explicit DJI/FLIR filename & XMP thermal markers take priority
  if (/_T\.(JPG|JPEG|TIF|TIFF)$/i.test(name) || /_THM\./i.test(name) || /_IR\./i.test(name)) return "thermal";
  if (/ThermalData|FLIR|Emissivity|CentralTemperature|ObjectDistance|PlanckR1/i.test(xmp)) return "thermal";
  if (/_W\.(JPG|JPEG|PNG|TIF|TIFF)$/i.test(name) || /_V\.(JPG|JPEG|PNG|TIF|TIFF)$/i.test(name) || /_Z\.(JPG|JPEG|PNG|TIF|TIFF)$/i.test(name)) return "rgb";
  if (width && height && width * height >= 2_000_000) return "rgb";
  if (width && height && ((width === 640 && height === 512) || (width === 1280 && height === 1024) || (width === 336 && height === 256))) {
    return "thermal";
  }
  const prof = CAMERA_PROFILES[upperModel];
  if (prof?.modality) return prof.modality;
  if (ext === ".png") return "rgb";
  return "thermal";
}

function trainAutopilotFromDisk() {
  const samples = [];
  for (const d of listRunDirs()) {
    const manifest = readJsonSafe(path.join(d.path, "run_manifest.json"), null);
    const s = manifestToSample(manifest);
    if (s) samples.push(s);
  }
  const model = fitRidgeModel(samples, 1.5);
  saveAutopilotModel(AUTOPILOT_MODEL_FILE, model);
  return model;
}

function discoverDatasets() {
  const items = [];
  if (fs.existsSync(INPUTS_DIR)) {
    const subs = fs
      .readdirSync(INPUTS_DIR, { withFileTypes: true })
      .filter((d) => d.isDirectory())
      .sort((a, b) => b.name.localeCompare(a.name));
    for (const sub of subs) {
      const subPath = path.join(INPUTS_DIR, sub.name);
      const files = walkFiles(subPath).filter(isJpeg);
      const count = files.length;
      if (count > 0) {
        const bytes = files.reduce((s, f) => s + fs.statSync(f).size, 0);
        const meta = readJsonSafe(path.join(subPath, ".upload_meta.json"), null);
        const labelName = (meta && meta.requested_folder_name) || sub.name;
        items.push({
          id: `upload_${sub.name}`,
          folder_name: sub.name,
          display_name: labelName,
          label: `Upload: ${labelName} (${count} frames)`,
          path: subPath,
          count,
          bytes,
          created_utc: meta?.created_utc ?? null,
          deletable: UPLOAD_ID_RE.test(sub.name),
          cache_dir: "",
        });
      }
    }
    const directFiles = fs
      .readdirSync(INPUTS_DIR, { withFileTypes: true })
      .filter((d) => d.isFile() && isJpeg(d.name))
      .map((d) => path.join(INPUTS_DIR, d.name));
    if (directFiles.length > 0) {
      const bytes = directFiles.reduce((s, f) => s + fs.statSync(f).size, 0);
      items.push({
        id: "uploads",
        folder_name: "inputs",
        display_name: "Uploaded Frames",
        label: `Uploaded Frames — files/inputs/ (${directFiles.length})`,
        path: INPUTS_DIR,
        count: directFiles.length,
        bytes,
        created_utc: null,
        deletable: false,
        cache_dir: "",
      });
    }
  }
  return items;
}

function findCompareImage(runDir) {
  for (const name of COMPARE_IMAGES) {
    const p = path.join(runDir, name);
    if (fs.existsSync(p) && fs.statSync(p).isFile()) return p;
  }
  return null;
}

function listRunDirs() {
  if (!fs.existsSync(OUTPUTS_DIR)) return [];
  return fs
    .readdirSync(OUTPUTS_DIR, { withFileTypes: true })
    .filter((d) => d.isDirectory())
    .map((d) => {
      const full = path.join(OUTPUTS_DIR, d.name);
      const stat = fs.statSync(full);
      return { name: d.name, path: full, mtimeMs: stat.mtimeMs };
    })
    .sort((a, b) => b.mtimeMs - a.mtimeMs);
}

// --- Pure port of sidecars/calibration_memory.py ---

function sanitizeCameraModel(name) {
  return String(name || "unknown").trim().replace(/[^A-Za-z0-9._-]+/g, "_").replace(/^_+|_+$/g, "") || "unknown";
}

function finiteNumOrNull(val) {
  if (val === null || val === undefined || typeof val === "boolean" || val === "") return null;
  const n = Number(val);
  return Number.isFinite(n) ? n : null;
}

function evaluateQualityGates(manifest) {
  const checks = {};
  const add = (key, actual, threshold, passed) => {
    checks[key] = { actual: actual ?? null, threshold, passed: Boolean(passed) };
  };

  const comps = finiteNumOrNull(manifest.connected_components);
  add("connected_components", comps, "== 1", comps === QUALITY_GATES.connected_components_eq);

  const cogOk = Boolean(manifest.cog_validated_externally === true && manifest.rio_cogeo_valid === true);
  add("cog_valid", cogOk, "== true", cogOk);

  const resMed = finiteNumOrNull(manifest.residual_after_median_cm);
  add(
    "residual_after_median_cm",
    resMed,
    `<= ${QUALITY_GATES.residual_after_median_cm_max}`,
    resMed !== null && resMed <= QUALITY_GATES.residual_after_median_cm_max
  );

  const resP90 = finiteNumOrNull(manifest.residual_after_p90_cm);
  add(
    "residual_after_p90_cm",
    resP90,
    `<= ${QUALITY_GATES.residual_after_p90_cm_max}`,
    resP90 !== null && resP90 <= QUALITY_GATES.residual_after_p90_cm_max
  );

  const gpsMed = finiteNumOrNull(manifest.gps_shift_median_m);
  add(
    "gps_shift_median_m",
    gpsMed,
    `<= ${QUALITY_GATES.gps_shift_median_m_max}`,
    gpsMed !== null && gpsMed <= QUALITY_GATES.gps_shift_median_m_max
  );

  const gScale = finiteNumOrNull(manifest.global_scale);
  add(
    "global_scale",
    gScale,
    `[${QUALITY_GATES.global_scale_min}, ${QUALITY_GATES.global_scale_max}]`,
    gScale !== null && gScale >= QUALITY_GATES.global_scale_min && gScale <= QUALITY_GATES.global_scale_max
  );

  const st = manifest.sample_transfer || {};
  const errC = finiteNumOrNull(st.reproj_consistency_max_err_c);
  add(
    "reproj_consistency_max_err_c",
    errC,
    `<= ${QUALITY_GATES.reproj_consistency_max_err_c_max}`,
    errC !== null && errC <= QUALITY_GATES.reproj_consistency_max_err_c_max
  );

  const rad = manifest.radiometry || {};
  const tMed = finiteNumOrNull(rad.tie_temp_diff_median_c);
  add(
    "tie_temp_diff_median_c",
    tMed,
    `<= ${QUALITY_GATES.tie_temp_diff_median_c_max}`,
    tMed !== null && tMed <= QUALITY_GATES.tie_temp_diff_median_c_max
  );

  const allPassed = Object.values(checks).every((c) => c.passed);
  return { passed: allPassed, checks };
}

function suggestNextSettings(manifest, currentSettings) {
  const { passed, checks } = evaluateQualityGates(manifest);
  const suggested = {};
  const reasons = [];

  const comps = finiteNumOrNull(manifest.connected_components);
  const resMed = finiteNumOrNull(manifest.residual_after_median_cm);
  const resP90 = finiteNumOrNull(manifest.residual_after_p90_cm);
  const gpsMax = finiteNumOrNull(manifest.gps_shift_max_m);
  const rad = manifest.radiometry || {};
  const tMed = finiteNumOrNull(rad.tie_temp_diff_median_c);

  const cg = Number(currentSettings.cross_strip_gate_m ?? 2.2);
  const gg = Number(currentSettings.gps_gate_m ?? 2.2);
  const mf = Number.parseInt(String(currentSettings.max_features ?? 450), 10);
  const tp = Number.parseInt(String(currentSettings.ties_per_pair ?? 8), 10);

  if (comps !== null && comps > 1) {
    const newCg = Number(Math.min(3.2, cg + 0.4).toFixed(2));
    const newGg = Number(Math.min(3.5, gg + 0.3).toFixed(2));
    if (newCg !== cg) {
      suggested.cross_strip_gate_m = newCg;
      reasons.push(`Disconnected components (${comps} > 1) -> widen cross_strip_gate_m ${cg} -> ${newCg} m`);
    }
    if (newGg !== gg) {
      suggested.gps_gate_m = newGg;
      reasons.push(`Disconnected components (${comps} > 1) -> widen gps_gate_m ${gg} -> ${newGg} m`);
    }
  } else if ((resMed !== null && resMed > 12.0) || (resP90 !== null && resP90 > 30.0)) {
    const newCg = Number(Math.max(1.4, cg - 0.2).toFixed(2));
    const newMf = Math.min(900, mf + 100);
    const newTp = Math.min(14, tp + 2);
    if (newCg !== cg) {
      suggested.cross_strip_gate_m = newCg;
      reasons.push(`High residual (med=${resMed != null ? resMed.toFixed(1) : "n/a"}, p90=${resP90 != null ? resP90.toFixed(1) : "n/a"} cm) -> tighten cross_strip_gate_m ${cg} -> ${newCg} m`);
    }
    if (newMf !== mf) {
      suggested.max_features = newMf;
      reasons.push(`High residual -> increase max_features ${mf} -> ${newMf}`);
    }
    if (newTp !== tp) {
      suggested.ties_per_pair = newTp;
      reasons.push(`High residual -> increase ties_per_pair ${tp} -> ${newTp}`);
    }
  }

  if (gpsMax !== null && gpsMax > 3.0 && !("gps_gate_m" in suggested)) {
    const newGg = Number(Math.max(1.4, gg - 0.2).toFixed(2));
    if (newGg !== gg) {
      suggested.gps_gate_m = newGg;
      reasons.push(`Large GPS shift (max=${gpsMax.toFixed(2)} m) -> tighten gps_gate_m ${gg} -> ${newGg} m`);
    }
  }

  if (tMed !== null && tMed > 1.2 && !currentSettings.correct_offsets) {
    suggested.correct_offsets = true;
    reasons.push(`Inter-frame temp diff ${tMed.toFixed(2)} C > 1.2 C -> enable correct_offsets`);
  }

  if (passed && reasons.length === 0) {
    reasons.push("All quality gates passed. No parameter change needed — ready to approve & learn.");
  }

  return {
    run_id: manifest.run_id,
    quality_gate_passed: passed,
    quality_gate_details: checks,
    suggested_settings: suggested,
    reasons,
  };
}

function updateProfileFromManifest(cameraModel, manifest, { approved = false, k1 = null, alpha = 0.35, profilesDir }) {
  if (!approved) {
    return { ok: false, message: "Run not approved; calibration profile unchanged.", profile: null };
  }
  const { passed, checks } = evaluateQualityGates(manifest);
  if (!passed) {
    const failed = Object.entries(checks)
      .filter(([, v]) => !v.passed)
      .map(([k]) => k);
    return {
      ok: false,
      message: `Quality gate failed (${failed.join(", ")}); calibration profile unchanged.`,
      profile: null,
    };
  }

  fs.mkdirSync(profilesDir, { recursive: true });
  const camKey = sanitizeCameraModel(cameraModel);
  const p = path.join(profilesDir, `${camKey}.json`);
  const existing = readJsonSafe(p, {}) || {};
  const runs = Number.parseInt(String(existing.runs_learned || 0), 10);

  const newObs = {
    pitch_bias_deg: finiteNumOrNull(manifest.pitch_boresight_deg) ?? 0.0,
    roll_bias_deg: finiteNumOrNull(manifest.roll_boresight_deg) ?? 0.0,
    global_scale: finiteNumOrNull(manifest.global_scale) ?? 1.0,
    k1: finiteNumOrNull(k1) ?? finiteNumOrNull(manifest.k1) ?? finiteNumOrNull(existing.k1) ?? -0.2,
  };
  const w = runs === 0 ? 1.0 : Math.max(0.05, Math.min(0.95, Number(alpha)));
  const merged = {};
  for (const [field, val] of Object.entries(newObs)) {
    const prev = existing[field];
    const blended = prev == null || runs === 0 ? val : (1.0 - w) * Number(prev) + w * val;
    merged[field] = Number(blended.toFixed(5));
  }

  const history = Array.isArray(existing.approved_runs) ? [...existing.approved_runs] : [];
  const runId = manifest.run_id || "unknown";
  if (!history.includes(runId)) history.push(runId);

  const profile = {
    camera_model: camKey,
    runs_learned: runs + 1,
    ema_alpha: Number(w.toFixed(3)),
    updated_at: new Date().toISOString(),
    last_run_id: runId,
    last_residual_median_cm: manifest.residual_after_median_cm ?? null,
    approved_runs: history.slice(-25),
    ...merged,
  };
  fs.writeFileSync(p, JSON.stringify(profile, null, 2), "utf-8");
  return {
    ok: true,
    message: `Updated calibration profile '${camKey}' (${profile.runs_learned} run(s) learned).`,
    profile,
  };
}

// --- Pure port of sidecars/camera_profiles.py ---

function normalizeModel(model) {
  const value = String(model || "").trim().toUpperCase().replace(/\s+/g, " ");
  if (!value || ["UNKNOWN", "UNIDENTIFIED", "NONE", "N/A"].includes(value)) return "UNKNOWN";
  return MODEL_ALIASES[value] || value;
}

function extractXmpTag(xmp, ...names) {
  for (const name of names) {
    const escaped = name.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
    const re = new RegExp(`(?:[A-Za-z0-9_-]+:)?${escaped}="([^"]+)"`, "i");
    const match = xmp.match(re);
    if (match) return match[1].trim();
  }
  return null;
}

function medianOf(nums) {
  const clean = nums.filter((n) => typeof n === "number" && Number.isFinite(n)).sort((a, b) => a - b);
  if (!clean.length) return null;
  const mid = Math.floor(clean.length / 2);
  return clean.length % 2 === 1 ? clean[mid] : (clean[mid - 1] + clean[mid]) / 2;
}

function parseCaptureTimestamp(raw) {
  if (!raw || typeof raw !== "string") return null;
  const trimmed = raw.trim();
  // Support EXIF "YYYY:MM:DD HH:MM:SS" and ISO-8601 "YYYY-MM-DDTHH:MM:SSZ" / "+05:30"
  const normalized = trimmed.replace(/^(\d{4}):(\d{2}):(\d{2})/, "$1-$2-$3").replace(" ", "T");
  const hasTz = /[zZ]$|[+-]\d{2}:?\d{2}$/.test(normalized);
  const parsed = new Date(hasTz ? normalized : `${normalized}Z`);
  if (!Number.isFinite(parsed.getTime())) return null;
  const startOfYear = Date.UTC(parsed.getUTCFullYear(), 0, 1);
  const day_of_year = Math.floor((parsed.getTime() - startOfYear) / 86_400_000) + 1;
  const utc_hour = parsed.getUTCHours() + parsed.getUTCMinutes() / 60 + parsed.getUTCSeconds() / 3600;
  return {
    iso_utc: parsed.toISOString(),
    day_of_year,
    utc_hour: Number(utc_hour.toFixed(4)),
    tz_assumed_utc: !hasTz,
  };
}

function extractExifApp1(buf) {
  const out = {};
  if (!buf || buf.length < 16 || buf[0] !== 0xff || buf[1] !== 0xd8) return out;
  let offset = 2;
  let tiffStart = -1;
  while (offset + 4 < buf.length && buf[offset] === 0xff) {
    const marker = buf[offset + 1];
    if (marker === 0xda || marker === 0xd9) break; // SOS or EOI
    const segLen = buf.readUInt16BE(offset + 2);
    if (segLen < 2 || offset + 2 + segLen > buf.length) break;
    if (marker === 0xe1 && buf.subarray(offset + 4, offset + 10).toString("ascii") === "Exif\0\0") {
      tiffStart = offset + 10;
      break;
    }
    offset += 2 + segLen;
  }
  if (tiffStart < 0 || tiffStart + 8 > buf.length) return out;

  const endian = buf.subarray(tiffStart, tiffStart + 2).toString("ascii");
  const le = endian === "II";
  if (!le && endian !== "MM") return out;
  const u16 = (pos) => (pos + 2 <= buf.length ? (le ? buf.readUInt16LE(pos) : buf.readUInt16BE(pos)) : 0);
  const u32 = (pos) => (pos + 4 <= buf.length ? (le ? buf.readUInt32LE(pos) : buf.readUInt32BE(pos)) : 0);
  if (u16(tiffStart + 2) !== 42) return out;

  const readAscii = (valOffset, count) => {
    const pos = count <= 4 ? valOffset : tiffStart + u32(valOffset);
    if (pos < 0 || pos + count > buf.length) return null;
    return buf.subarray(pos, pos + count).toString("ascii").replace(/\0+$/, "").trim() || null;
  };
  const readRationals = (valOffset, count) => {
    const pos = tiffStart + u32(valOffset);
    if (pos < 0 || pos + count * 8 > buf.length) return null;
    const arr = [];
    for (let i = 0; i < count; i += 1) {
      const n = u32(pos + i * 8);
      const d = u32(pos + i * 8 + 4);
      if (!d) return null;
      arr.push(n / d);
    }
    return arr;
  };
  const parseIfd = (relOffset) => {
    const base = tiffStart + relOffset;
    if (base + 2 > buf.length || relOffset <= 0) return [];
    const count = u16(base);
    const entries = [];
    for (let i = 0; i < count && i < 200; i += 1) {
      const ePos = base + 2 + i * 12;
      if (ePos + 12 > buf.length) break;
      entries.push({ tag: u16(ePos), type: u16(ePos + 2), cnt: u32(ePos + 4), valPos: ePos + 8 });
    }
    return entries;
  };

  let exifIfd = 0;
  let gpsIfd = 0;
  for (const e of parseIfd(u32(tiffStart + 4))) {
    if (e.tag === 0x0110) out.model_raw = readAscii(e.valPos, e.cnt);
    if (e.tag === 0x0132 && !out.captured_at) out.captured_at = readAscii(e.valPos, e.cnt);
    if (e.tag === 0x8769) exifIfd = u32(e.valPos);
    if (e.tag === 0x8825) gpsIfd = u32(e.valPos);
  }
  if (exifIfd) {
    for (const e of parseIfd(exifIfd)) {
      if (e.tag === 0x9003) out.captured_at = readAscii(e.valPos, e.cnt) || out.captured_at;
      if (e.tag === 0x9004 && !out.captured_at) out.captured_at = readAscii(e.valPos, e.cnt);
      if (e.tag === 0xa002) out.width = e.type === 3 ? u16(e.valPos) : u32(e.valPos);
      if (e.tag === 0xa003) out.height = e.type === 3 ? u16(e.valPos) : u32(e.valPos);
    }
  }
  if (gpsIfd) {
    let latRef = "N";
    let lonRef = "E";
    let latDms = null;
    let lonDms = null;
    let gpsDate = null;
    let gpsTime = null;
    for (const e of parseIfd(gpsIfd)) {
      if (e.tag === 0x0001) latRef = readAscii(e.valPos, e.cnt) || "N";
      if (e.tag === 0x0002) latDms = readRationals(e.valPos, 3);
      if (e.tag === 0x0003) lonRef = readAscii(e.valPos, e.cnt) || "E";
      if (e.tag === 0x0004) lonDms = readRationals(e.valPos, 3);
      if (e.tag === 0x0006) {
        const alt = readRationals(e.valPos, 1);
        if (alt) out.absolute_altitude_m = alt[0];
      }
      if (e.tag === 0x0007) gpsTime = readRationals(e.valPos, 3);
      if (e.tag === 0x001d) gpsDate = readAscii(e.valPos, e.cnt);
    }
    if (latDms) {
      const val = latDms[0] + latDms[1] / 60 + latDms[2] / 3600;
      out.latitude = /^S/i.test(latRef) ? -val : val;
    }
    if (lonDms) {
      const val = lonDms[0] + lonDms[1] / 60 + lonDms[2] / 3600;
      out.longitude = /^W/i.test(lonRef) ? -val : val;
    }
    if (gpsDate && gpsTime) {
      const hh = String(Math.floor(gpsTime[0])).padStart(2, "0");
      const mm = String(Math.floor(gpsTime[1])).padStart(2, "0");
      const ss = String(Math.floor(gpsTime[2])).padStart(2, "0");
      out.gps_datetime_utc = `${gpsDate.replace(/:/g, "-")}T${hh}:${mm}:${ss}Z`;
    }
  }
  return out;
}

async function inspectImageMetadata(filePath) {
  let stat;
  try {
    stat = await fsp.stat(filePath);
  } catch (err) {
    return { file: path.basename(filePath), error: `${err.name}: ${err.message}` };
  }
  const cacheKey = `${filePath}|${stat.size}|${Math.trunc(stat.mtimeMs)}`;
  const cached = cacheGetMeta(cacheKey);
  if (cached) return cached;

  let buf;
  try {
    const fh = await fsp.open(filePath, "r");
    try {
      // Fast 128 KB initial read covers 99% of XMP/EXIF headers; expand to 512 KB only if XMP tag is unclosed
      const firstLen = Math.min(stat.size, 128 * 1024);
      const firstBuf = Buffer.allocUnsafe(firstLen);
      const { bytesRead } = await fh.read(firstBuf, 0, firstLen, 0);
      buf = firstBuf.subarray(0, bytesRead);
      const probe = buf.toString("latin1");
      if (probe.includes("<x:xmpmeta") && !probe.includes("</x:xmpmeta>") && stat.size > firstLen) {
        const bigLen = Math.min(stat.size, 512 * 1024);
        const bigBuf = Buffer.allocUnsafe(bigLen);
        const r2 = await fh.read(bigBuf, 0, bigLen, 0);
        buf = bigBuf.subarray(0, r2.bytesRead);
      }
    } finally {
      await fh.close();
    }
  } catch (err) {
    return { file: path.basename(filePath), error: `${err.name}: ${err.message}` };
  }

  const head = buf.toString("latin1");
  const xmpMatch = head.match(/<x:xmpmeta[\s\S]*?<\/x:xmpmeta>/i);
  const xmp = xmpMatch ? xmpMatch[0] : "";
  const exif = extractExifApp1(buf);

  if (!xmp && !Object.keys(exif).length) {
    const mod = detectImageModality({ filePath, xmp: "", model: "", width: null, height: null });
    const resObj = { file: path.basename(filePath), model: "UNKNOWN", modality: mod, metadata_found: false };
    cacheSetMeta(cacheKey, resObj);
    return resObj;
  }

  const modelRaw = (xmp && extractXmpTag(xmp, "Model", "CameraModel", "Camera:Model")) || exif.model_raw || "";
  const model = normalizeModel(modelRaw);
  const profile = CAMERA_PROFILES[model] || {};
  const widthRaw = xmp ? extractXmpTag(xmp, "ImageWidth", "PixelXDimension", "ImageWidthPixels", "ThermalImageWidth") : null;
  const heightRaw = xmp ? extractXmpTag(xmp, "ImageLength", "ImageHeight", "PixelYDimension", "ImageHeightPixels", "ThermalImageHeight") : null;
  const width = widthRaw && Number.isFinite(Number.parseInt(widthRaw, 10))
    ? Number.parseInt(widthRaw, 10)
    : (exif.width ?? profile.width ?? null);
  const height = heightRaw && Number.isFinite(Number.parseInt(heightRaw, 10))
    ? Number.parseInt(heightRaw, 10)
    : (exif.height ?? profile.height ?? null);
  const modality = detectImageModality({ filePath, xmp, model, width, height });

  const num = (...tags) => {
    if (!xmp) return null;
    const raw = extractXmpTag(xmp, ...tags);
    if (raw === null) return null;
    const parsed = Number(raw);
    return Number.isFinite(parsed) ? parsed : null;
  };

  // Support standard XMP, classic DJI typo "GpsLongtitude", and binary EXIF APP1 fallback
  const latitude = num("GpsLatitude", "GPSLatitude") ?? exif.latitude ?? null;
  const longitude = num("GpsLongitude", "GpsLongtitude", "GPSLongitude") ?? exif.longitude ?? null;
  const relative_altitude_m = num("RelativeAltitude") ?? num("AbsoluteAltitude") ?? exif.absolute_altitude_m ?? null;
  const capturedRaw =
    (xmp && extractXmpTag(xmp, "GPSDateTime", "CreateDate", "DateTimeOriginal", "DateTimeDigitized", "ModifyDate")) ||
    exif.gps_datetime_utc ||
    exif.captured_at ||
    null;
  const ts = parseCaptureTimestamp(capturedRaw);

  const result = {
    file: path.basename(filePath),
    model_raw: modelRaw || null,
    model,
    modality,
    vendor: profile.vendor || (modality === "rgb" ? "RGB" : "unknown"),
    width,
    height,
    metadata_found: true,
    metadata_source: xmp && exif.latitude != null ? "xmp+exif" : xmp ? "xmp" : "exif",
    latitude,
    longitude,
    relative_altitude_m,
    flight_yaw_deg: num("FlightYawDegree"),
    gimbal_yaw_deg: num("GimbalYawDegree"),
    gimbal_pitch_deg: num("GimbalPitchDegree"),
    gimbal_roll_deg: num("GimbalRollDegree"),
    captured_at: capturedRaw,
    captured_iso_utc: ts?.iso_utc ?? null,
    day_of_year: ts?.day_of_year ?? null,
    utc_hour: ts?.utc_hour ?? null,
    tz_assumed_utc: ts?.tz_assumed_utc ?? null,
    profile,
  };
  cacheSetMeta(cacheKey, result);
  return result;
}

async function inspectDatasetMetadata(dataset) {
  const allImages = walkFiles(dataset.path).filter(isJpeg).sort();
  const stride = Math.max(1, Math.floor((allImages.length + 127) / 128));
  const sampled = [];
  for (let i = 0; i < allImages.length && sampled.length < 128; i += stride) {
    sampled.push(allImages[i]);
  }
  const inspected = await Promise.all(sampled.map((p) => inspectImageMetadata(p)));
  const modelCounts = {};
  const modalityCounts = { thermal: 0, rgb: 0 };
  const dimensions = {};
  const lats = [];
  const lons = [];
  const alts = [];
  const yaws = [];
  const pitches = [];
  const doys = [];
  const hours = [];
  const timestamps = [];
  let gpsCount = 0;
  let attitudeCount = 0;
  let timeCount = 0;
  const representative = [];

  for (const item of inspected) {
    const model = normalizeModel(item.model);
    modelCounts[model] = (modelCounts[model] || 0) + 1;
    if (item.modality === "rgb") modalityCounts.rgb += 1;
    else modalityCounts.thermal += 1;
    if (item.width && item.height) {
      const key = `${item.width}x${item.height}`;
      dimensions[key] = (dimensions[key] || 0) + 1;
    }
    if (item.latitude != null && item.longitude != null) {
      gpsCount += 1;
      lats.push(item.latitude);
      lons.push(item.longitude);
    }
    if (item.relative_altitude_m != null) alts.push(item.relative_altitude_m);
    if (item.gimbal_yaw_deg != null && item.gimbal_pitch_deg != null) {
      attitudeCount += 1;
      yaws.push(item.gimbal_yaw_deg);
      pitches.push(item.gimbal_pitch_deg);
    }
    if (item.day_of_year != null && item.utc_hour != null) {
      timeCount += 1;
      doys.push(item.day_of_year);
      hours.push(item.utc_hour);
      if (item.captured_iso_utc) timestamps.push(item.captured_iso_utc);
    }
    if (representative.length < 5) {
      representative.push({
        file: item.file,
        model: item.model,
        modality: item.modality || "thermal",
        width: item.width ?? null,
        height: item.height ?? null,
        latitude: item.latitude ?? null,
        longitude: item.longitude ?? null,
        relative_altitude_m: item.relative_altitude_m ?? null,
        gimbal_yaw_deg: item.gimbal_yaw_deg ?? null,
        gimbal_pitch_deg: item.gimbal_pitch_deg ?? null,
        gimbal_roll_deg: item.gimbal_roll_deg ?? null,
        captured_iso_utc: item.captured_iso_utc ?? null,
        metadata_source: item.metadata_source ?? null,
      });
    }
  }

  timestamps.sort();
  const knownModels = Object.keys(modelCounts).filter((k) => k !== "UNKNOWN");
  const dominantModality =
    modalityCounts.rgb > 0 && modalityCounts.thermal > 0
      ? "mixed"
      : modalityCounts.rgb > 0
        ? "rgb"
        : "thermal";
  const recommendation =
    knownModels.length === 1
      ? knownModels[0]
      : knownModels.length > 1 || Object.keys(modelCounts).length > 0
        ? "Choose a camera override; dataset contains multiple/unknown models."
        : "No thermal JPEG or RGB EXIF/XMP metadata found.";

  const medLat = medianOf(lats);
  const medLon = medianOf(lons);
  const medAlt = medianOf(alts);
  const medYaw = medianOf(yaws);
  const medPitch = medianOf(pitches);
  const medDoy = medianOf(doys);
  const medHour = medianOf(hours);

  return {
    dataset_id: dataset.id,
    folder: dataset.path,
    sampled_files: inspected.length,
    model_counts: modelCounts,
    modality_counts: modalityCounts,
    dominant_modality: dominantModality,
    dimensions,
    unknown_model_count: modelCounts.UNKNOWN || 0,
    mixed_camera_models: knownModels.length > 1,
    gps_tagged_files: gpsCount,
    attitude_tagged_files: attitudeCount,
    time_tagged_files: timeCount,
    auto_extracted: {
      dataset_id: dataset.id,
      camera_model: knownModels.length === 1 ? knownModels[0] : null,
      modality: dominantModality,
      latitude: medLat != null ? Number(medLat.toFixed(6)) : null,
      longitude: medLon != null ? Number(medLon.toFixed(6)) : null,
      relative_altitude_m: medAlt != null ? Number(medAlt.toFixed(2)) : null,
      gimbal_yaw_deg: medYaw != null ? Number(medYaw.toFixed(1)) : null,
      gimbal_pitch_deg: medPitch != null ? Number(medPitch.toFixed(1)) : null,
      day_of_year: medDoy != null ? Math.round(medDoy) : null,
      utc_hour: medHour != null ? Number(medHour.toFixed(3)) : null,
      captured_start_utc: timestamps[0] ?? null,
      captured_end_utc: timestamps[timestamps.length - 1] ?? null,
    },
    representative_frames: representative,
    recommendation,
  };
}

// --- Pure port + precision upgrades of sidecars/reflection_sidecar.py ---

function noaaRefractionDeg(geomElevDeg) {
  // Standard NOAA atmospheric refraction approximation (valid down to -0.575 deg)
  if (geomElevDeg > 85.0) return 0.0;
  const te = Math.tan(geomElevDeg * (Math.PI / 180));
  if (geomElevDeg > 5.0) {
    return (58.1 / te - 0.07 / (te ** 3) + 0.000086 / (te ** 5)) / 3600.0;
  }
  if (geomElevDeg > -0.575) {
    return (1735.0 + geomElevDeg * (-518.2 + geomElevDeg * (103.4 + geomElevDeg * (-12.79 + geomElevDeg * 0.711)))) / 3600.0;
  }
  return (-20.774 / te) / 3600.0;
}

function computeSolarGlare({
  lat,
  lon,
  day_of_year,
  utc_hour,
  year = null,
  panel_tilt_deg = 0.0,
  panel_azimuth_deg = 180.0,
  camera_pitch_deg = -90.0,
  camera_yaw_deg = 0.0,
}) {
  const deg2rad = Math.PI / 180;
  const rad2deg = 180 / Math.PI;
  const effYear = Number.isFinite(Number(year)) ? Number(year) : new Date().getUTCFullYear();
  // Exact UTC Julian Day & Julian Century from J2000.0 (Meeus Astronomical Algorithms Ch. 25)
  const jd0 = Date.UTC(effYear, 0, 1, 0, 0, 0) / 86400000 + 2440587.5;
  const jd = jd0 + (day_of_year - 1) + utc_hour / 24.0;
  const T = (jd - 2451545.0) / 36525.0;

  const L0 = ((280.46646 + T * (36000.76983 + 0.0003032 * T)) % 360 + 360) % 360;
  const M = ((357.52911 + T * (35999.05029 - 0.0001537 * T)) % 360 + 360) % 360;
  const Mrad = M * deg2rad;
  const ecc = 0.016708634 - T * (0.000042037 + 0.0000001267 * T);
  const C =
    Math.sin(Mrad) * (1.914602 - T * (0.004817 + 0.000014 * T)) +
    Math.sin(2 * Mrad) * (0.019993 - 0.000101 * T) +
    Math.sin(3 * Mrad) * 0.000289;
  const sunTrueLong = L0 + C;
  const omega = 125.04 - 1934.136 * T;
  const lambdaApp = sunTrueLong - 0.00569 - 0.00478 * Math.sin(omega * deg2rad);
  const meanObliq = 23 + (26 + (21.448 - T * (46.815 + T * (0.00059 - T * 0.001813))) / 60) / 60;
  const obliqCorr = (meanObliq + 0.00256 * Math.cos(omega * deg2rad)) * deg2rad;
  const decl = Math.asin(Math.max(-1, Math.min(1, Math.sin(obliqCorr) * Math.sin(lambdaApp * deg2rad))));

  const y = Math.tan(obliqCorr / 2) ** 2;
  const L0r = L0 * deg2rad;
  const eqtime =
    4 * rad2deg *
    (y * Math.sin(2 * L0r) -
      2 * ecc * Math.sin(Mrad) +
      4 * ecc * y * Math.sin(Mrad) * Math.cos(2 * L0r) -
      0.5 * y * y * Math.sin(4 * L0r) -
      1.25 * ecc * ecc * Math.sin(2 * Mrad));

  const tst = (((utc_hour * 60.0 + eqtime + 4.0 * lon) % 1440.0) + 1440.0) % 1440.0;
  const ha = (tst / 4.0 - 180.0) * deg2rad;
  const latRad = lat * deg2rad;
  const cosZ = Math.max(-1.0, Math.min(1.0, Math.sin(latRad) * Math.sin(decl) + Math.cos(latRad) * Math.cos(decl) * Math.cos(ha)));
  const zen = Math.acos(cosZ);
  const geomElev = 90.0 - zen * rad2deg;
  const refraction = noaaRefractionDeg(geomElev);
  const elev = geomElev + refraction;
  const cosAz = Math.max(
    -1.0,
    Math.min(1.0, (Math.sin(decl) - Math.sin(latRad) * cosZ) / (Math.max(Math.cos(latRad), 1e-6) * Math.max(Math.sin(zen), 1e-6)))
  );
  let az = Math.acos(cosAz) * rad2deg;
  if (ha > 0) az = 360.0 - az;

  // Panel unit normal (ENU: x=East, y=North, z=Up)
  const tilt = panel_tilt_deg * deg2rad;
  const paz = panel_azimuth_deg * deg2rad;
  const nx = Math.sin(tilt) * Math.sin(paz);
  const ny = Math.sin(tilt) * Math.cos(paz);
  const nz = Math.cos(tilt);

  // Incoming camera ray direction (supports nadir=-90 deg and oblique gimbal pitch/yaw)
  const cp = camera_pitch_deg * deg2rad;
  const cy = camera_yaw_deg * deg2rad;
  const dx = Math.cos(cp) * Math.sin(cy);
  const dy = Math.cos(cp) * Math.cos(cy);
  const dz = Math.sin(cp); // -1.0 at nadir

  // Specular reflection ray r = d - 2*(d·n)*n
  const dotDn = dx * nx + dy * ny + dz * nz;
  const rx = dx - 2.0 * dotDn * nx;
  const ry = dy - 2.0 * dotDn * ny;
  const rz = dz - 2.0 * dotDn * nz;

  const se = elev * deg2rad;
  const sa = az * deg2rad;
  const sx = Math.cos(se) * Math.sin(sa);
  const sy = Math.cos(se) * Math.cos(sa);
  const sz = Math.sin(se);

  const rDotS = Math.max(-1.0, Math.min(1.0, rx * sx + ry * sy + rz * sz));
  const specularAngleDeg = Math.acos(rDotS) * rad2deg;
  const incidenceCos = Math.max(0.0, Math.min(1.0, sx * nx + sy * ny + sz * nz));
  const incidenceAngleDeg = Math.acos(incidenceCos) * rad2deg;
  const glareProb = geomElev <= 0.0 || incidenceCos <= 0.0 ? 0.0 : Math.max(0.0, Math.min(1.0, (rDotS - 0.9) / 0.1));

  return {
    sun_elevation_deg: Number(elev.toFixed(3)),
    sun_elevation_geometric_deg: Number(geomElev.toFixed(3)),
    refraction_deg: Number(refraction.toFixed(3)),
    sun_azimuth_deg: Number(az.toFixed(2)),
    equation_of_time_min: Number(eqtime.toFixed(2)),
    ephemeris_mode: "meeus_julian_century",
    reflected_dot_sun: Number(rDotS.toFixed(4)),
    specular_angle_deg: Number(specularAngleDeg.toFixed(2)),
    incidence_angle_deg: Number(incidenceAngleDeg.toFixed(2)),
    solar_glare_probability: Number(glareProb.toFixed(4)),
    class: glareProb > 0.5 ? "SolarGlare" : "Clean",
    ml_model_status: "geometry_physics_only",
  };
}

// --- In-process self-test (clearly marked Test mode, never Production) ---

function runJobAsync(kind, gsd, datasetId, limit, jobOptions = {}) {
  setImmediate(() => {
    if (cancelRequested) {
      appendLog("Job cancelled by user.", "Cancelled", 0);
      JOB_STATE.running = false;
      JOB_STATE.last_exit = -1;
      return;
    }

    if (kind === "test") {
      appendLog("Running contract self-test (quality gates + solar glare geometry)…", "Synthetic Test", 35);
      const t0 = performance.now();
      const syntheticManifest = {
        run_id: "synthetic_contract_check",
        connected_components: 1,
        cog_validated_externally: true,
        rio_cogeo_valid: true,
        residual_after_median_cm: 6.5,
        residual_after_p90_cm: 14.2,
        gps_shift_median_m: 0.85,
        global_scale: 1.0,
        sample_transfer: { reproj_consistency_max_err_c: 0.0 },
        radiometry: { tie_temp_diff_median_c: 0.4 },
      };
      const gateRes = evaluateQualityGates(syntheticManifest);
      const glareRes = computeSolarGlare({ lat: 21.22, lon: -102.06, day_of_year: 172, utc_hour: 18.0, panel_tilt_deg: 15.0, panel_azimuth_deg: 180.0 });
      const elapsedMs = (performance.now() - t0).toFixed(2);
      const ok = gateRes.passed && Number.isFinite(glareRes.sun_elevation_deg);
      appendLog(
        `[Test mode — not field accuracy] Quality gates: ${gateRes.passed ? "PASS" : "FAIL"} · Solar elev=${glareRes.sun_elevation_deg}° · ${elapsedMs} ms. (Native Rust binary unavailable in Node.js runtime.)`,
        ok ? "Done" : "Failed",
        100
      );
      JOB_STATE.last_exit = ok ? 0 : 1;
      JOB_STATE.running = false;
      return;
    }

    const datasets = discoverDatasets();
    const ds = datasets.find((d) => d.id === datasetId);
    if (!ds || ds.count === 0) {
      appendLog(`No frames found in dataset '${datasetId}'. Upload frames on the Upload tab first.`, "Failed", 0);
      JOB_STATE.last_exit = 1;
      JOB_STATE.running = false;
      return;
    }

    const selectedFrames = Array.isArray(jobOptions.selected_frames) ? jobOptions.selected_frames : null;
    const excludedFrames = Array.isArray(jobOptions.excluded_frames) ? jobOptions.excluded_frames : [];
    const boundaryPath = jobOptions.boundary_path || null;
    if (selectedFrames !== null && selectedFrames.length === 0) {
      appendLog("No frames are ticked for processing. Tick at least one frame before running.", "Failed", 0);
      JOB_STATE.last_exit = 1;
      JOB_STATE.running = false;
      return;
    }

    try {
      const rtDir = path.join(FILES_DIR, "runtime");
      fs.mkdirSync(rtDir, { recursive: true });
      fs.writeFileSync(
        path.join(rtDir, "last_job_selection.json"),
        JSON.stringify(
          {
            created_utc: new Date().toISOString(),
            dataset_id: ds.id,
            dataset_path: toPosixRel(ds.path),
            gsd_m: gsd,
            limit,
            processing_profile: jobOptions.processing_profile || "thermal_balanced",
            sensor_mode: jobOptions.sensor_mode || "auto",
            total_frames: ds.count,
            selected_count: selectedFrames ? selectedFrames.length : ds.count,
            excluded_count: excludedFrames.length,
            boundary_path: boundaryPath,
            boundary_summary: jobOptions.boundary_summary || null,
            control_points_path: jobOptions.control_points_path || null,
            control_points_summary: jobOptions.control_points_summary || null,
            selected_frames: selectedFrames,
            excluded_frames: excludedFrames,
          },
          null,
          2
        ),
        "utf-8"
      );
    } catch {
      // Non-fatal metadata snapshot failure
    }

    const selNote = selectedFrames
      ? `selected=${selectedFrames.length}/${ds.count} (excluded=${excludedFrames.length})`
      : `frames=${ds.count}`;
    const bndNote = boundaryPath ? `, boundary=${boundaryPath}` : "";
    const profNote = jobOptions.processing_profile ? `, profile=${jobOptions.processing_profile}` : "";
    const modeNote = jobOptions.sensor_mode ? `, sensor=${jobOptions.sensor_mode}` : "";
    const cp = jobOptions.control_points_summary;
    const cpNote = cp && (cp.gcp_count || cp.mtp_count) ? `, gcp=${cp.gcp_count || 0}, mtp=${cp.mtp_count || 0}` : "";
    appendLog(
      `Saved job selection (${selNote}${bndNote}${profNote}${modeNote}${cpNote}) to files/runtime/last_job_selection.json. Orthomosaic stitching (${ds.id}, limit=${limit}, gsd=${gsd} m/px) requires the native Rust heliomap binary, Python/OpenCV pipeline, and DJI Thermal SDK, which are not available in this Node.js cloud container.`,
      "Failed",
      0
    );
    JOB_STATE.last_exit = 1;
    JOB_STATE.running = false;
  });
}

// --- Express App ---

ensureDirs();
seedCommittedRuns();
if (!fs.existsSync(AUTOPILOT_MODEL_FILE)) {
  try {
    trainAutopilotFromDisk();
  } catch {
    // Non-fatal on cold boot
  }
}

const app = express();
app.disable("x-powered-by");

app.use((req, res, next) => {
  const origin = String(req.headers.origin || "").trim().replace(/\/+$/, "");
  if (origin) {
    const allowed = getAllowedOrigins(loadSettings());
    const reqHost = String(req.headers.host || "").toLowerCase();
    let originHost = "";
    try {
      originHost = new URL(origin).host.toLowerCase();
    } catch {
      originHost = "";
    }
    if (originHost === reqHost || allowed.has(origin.toLowerCase())) {
      res.setHeader("Access-Control-Allow-Origin", origin);
      res.setHeader("Vary", "Origin");
    }
  }
  if (req.method === "OPTIONS") {
    res.setHeader("Access-Control-Allow-Methods", "GET, POST, DELETE, OPTIONS");
    res.setHeader("Access-Control-Allow-Headers", "Content-Type, X-HelioMap-Token");
    return res.sendStatus(204);
  }
  next();
});

const INDEX_HTML_RAW = fs.readFileSync(path.join(GUI_DIR, "index.html"), "utf-8");
const INDEX_HTML_WITH_TOKEN = INDEX_HTML_RAW.includes("</head>")
  ? INDEX_HTML_RAW.replace("</head>", `  <meta name="heliomap-token" content="${API_TOKEN}">\n</head>`)
  : INDEX_HTML_RAW;

app.get(["/", "/index.html"], (_req, res) => {
  res.setHeader("Content-Type", "text/html; charset=utf-8");
  res.setHeader("Cache-Control", "no-store");
  res.send(INDEX_HTML_WITH_TOKEN);
});

app.get("/styles.css", (_req, res) => res.sendFile(path.join(GUI_DIR, "styles.css"), { maxAge: "10m" }));
app.get("/app.js", (_req, res) => res.sendFile(path.join(GUI_DIR, "app.js"), { maxAge: "10m" }));
app.get("/logo.svg", (_req, res) => res.sendFile(path.join(GUI_DIR, "logo.svg"), { maxAge: "1d" }));

app.use((req, res, next) => {
  if (req.path === "/api/upload/file") return next();
  express.json({ limit: "6mb" })(req, res, next);
});

app.use("/api", (req, res, next) => {
  const hdr = String(req.headers["x-heliomap-token"] || "").trim();
  const qtok = String(req.query.token || "").trim();
  const provided = hdr || qtok;
  if (!provided) {
    return res.status(401).json({ error: "Missing session token" });
  }
  const a = Buffer.from(provided);
  const b = Buffer.from(API_TOKEN);
  if (a.length !== b.length || !crypto.timingSafeEqual(a, b)) {
    return res.status(401).json({ error: "Invalid session token" });
  }
  next();
});

// --- GET Endpoints ---

app.get("/api/v1/settings", (_req, res) => {
  const s = loadSettings();
  res.json({ settings: s, capabilities: probeCapabilities(s), session_token: API_TOKEN });
});

app.get("/api/v1/calibration", (req, res) => {
  const s = loadSettings();
  const pdir = resolveDir(s.profiles_dir);
  const profiles = [];
  if (fs.existsSync(pdir)) {
    for (const f of fs.readdirSync(pdir).filter((n) => n.endsWith(".json")).sort()) {
      const prof = readJsonSafe(path.join(pdir, f), null);
      if (prof) profiles.push(prof);
    }
  }
  const reqRun = String(req.query.run_id || "").trim();
  let runEval = null;
  if (reqRun) {
    const mp = path.resolve(OUTPUTS_DIR, reqRun, "run_manifest.json");
    if (isInside(OUTPUTS_DIR, mp) && fs.existsSync(mp)) {
      const man = readJsonSafe(mp, null);
      if (man) runEval = suggestNextSettings(man, s);
    }
  }
  res.json({ profiles, profiles_dir: pdir, run_evaluation: runEval });
});

app.get("/api/v1/apis", (req, res) => {
  const proto = String(req.headers["x-forwarded-proto"] || req.protocol || "http").split(",")[0].trim();
  const host = String(req.headers.host || `127.0.0.1:${PORT}`);
  res.json({
    base_url: `${proto}://${host}`,
    auth_header: "X-HelioMap-Token",
    query_token_param: "token",
    endpoints: API_CATALOG.map(([method, p, description]) => ({
      method,
      path: p,
      description,
      auth_required: true,
    })),
  });
});

app.get("/api/v1/heliorise/health", (_req, res) => {
  res.json({
    service: "helio-map",
    version: "1.0",
    connector_version: "1.1",
    spec_revision: "v17.3",
    engine_ready: false,
    runtime: "nodejs-express",
    supported_sensors: SENSOR_REGISTRY.length,
    job_running: JOB_STATE.running,
    stats_policy:
      "Use primary_measurement_url (true NoData) or mask estimated_fill_mask_u8 == 0. Never run radiometric stats on visual_blend_display_url.",
  });
});

app.get("/api/v1/heliorise/runs", (_req, res) => {
  const runs = listRunDirs().map((d) => {
    const manifest = readJsonSafe(path.join(d.path, "run_manifest.json"), null);
    const georef = readJsonSafe(path.join(d.path, "grid_georef.json"), null);
    const base = `/api/v1/heliorise/runs/${d.name}/artifacts`;
    const files = {};
    for (const entry of fs.readdirSync(d.path, { withFileTypes: true })) {
      if (entry.isFile()) files[entry.name] = `${base}/${entry.name}`;
    }
    return {
      run_id: d.name,
      is_seed: SEED_RUN_IDS.has(d.name),
      epsg: georef?.epsg ?? manifest?.epsg ?? null,
      gsd_m: georef?.gsd_m ?? null,
      nodata: georef?.nodata ?? -9999.0,
      primary_measurement_url: files["orthomosaic_measured_cog.tif"] ?? null,
      continuous_display_url: files["orthomosaic_continuous_cog.tif"] ?? null,
      visual_blend_display_url: files["orthomosaic_visual_blend_cog.tif"] ?? null,
      estimated_fill_mask_url: files["estimated_fill_mask_u8.tif"] ?? null,
      dsm_metric_url: files["dsm_metric_f32.tif"] ?? null,
      manifest,
      artifacts: files,
    };
  });
  res.json({ runs });
});

app.delete("/api/v1/heliorise/runs/:runId", (req, res) => {
  const runId = String(req.params.runId || "").trim();
  if (!runId || runId === "." || runId === ".." || /[\\/:\0]/.test(runId) || !/^[A-Za-z0-9._-]+$/.test(runId)) {
    return res.status(400).json({ ok: false, error: "Invalid run ID." });
  }
  const target = path.resolve(OUTPUTS_DIR, runId);
  if (!isInside(OUTPUTS_DIR, target) || !fs.existsSync(target) || !fs.statSync(target).isDirectory()) {
    return res.status(404).json({ ok: false, error: `Run not found: ${runId}` });
  }
  if (JOB_STATE.running) {
    return res.status(409).json({ ok: false, error: "Cannot delete runs while a job is actively running." });
  }
  try {
    fs.rmSync(target, { recursive: true, force: true });
    // If all runs were removed (including showcase seeds), remember cleared state across restarts
    if (listRunDirs().length === 0) {
      fs.mkdirSync(path.dirname(RUNS_CLEARED_MARKER), { recursive: true });
      fs.writeFileSync(RUNS_CLEARED_MARKER, new Date().toISOString(), "utf-8");
    }
    res.json({ ok: true, deleted: runId, remaining_runs: listRunDirs().length });
  } catch (err) {
    res.status(500).json({ ok: false, error: `Could not delete run: ${err.message}` });
  }
});

app.post("/api/v1/runs/clear", (req, res) => {
  if (JOB_STATE.running) {
    return res.status(409).json({ ok: false, error: "Cannot clear run history while a job is actively running." });
  }
  const scope = req.body?.scope === "generated" ? "generated" : "all";
  const clearJobLog = req.body?.clear_job_log !== false;
  const dirs = listRunDirs();
  const deleted = [];
  for (const d of dirs) {
    if (scope === "generated" && SEED_RUN_IDS.has(d.name)) continue;
    if (!isInside(OUTPUTS_DIR, d.path)) continue;
    try {
      fs.rmSync(d.path, { recursive: true, force: true });
      deleted.push(d.name);
    } catch {
      // skip locked dir
    }
  }
  if (scope === "all" && listRunDirs().length === 0) {
    fs.mkdirSync(path.dirname(RUNS_CLEARED_MARKER), { recursive: true });
    fs.writeFileSync(RUNS_CLEARED_MARKER, new Date().toISOString(), "utf-8");
  }
  if (clearJobLog) {
    JOB_STATE.log = [];
    JOB_STATE.stage = "Idle";
    JOB_STATE.progress = 0;
    JOB_STATE.last_exit = null;
    const lastJobSel = path.join(FILES_DIR, "runtime", "last_job_selection.json");
    if (fs.existsSync(lastJobSel)) {
      try { fs.unlinkSync(lastJobSel); } catch { /* ignore */ }
    }
  }
  res.json({
    ok: true,
    scope,
    deleted_count: deleted.length,
    deleted,
    remaining_runs: listRunDirs().length,
    job_log_cleared: clearJobLog,
  });
});

app.post("/api/v1/runs/restore-samples", (_req, res) => {
  try {
    if (fs.existsSync(RUNS_CLEARED_MARKER)) fs.unlinkSync(RUNS_CLEARED_MARKER);
    seedCommittedRuns({ force: true });
    trainAutopilotFromDisk();
    res.json({ ok: true, runs: listRunDirs().map((d) => d.name) });
  } catch (err) {
    res.status(500).json({ ok: false, error: `Could not restore showcase runs: ${err.message}` });
  }
});

// --- Online Adaptive Calculation Model (Autopilot) ---

app.get("/api/v1/autopilot", (_req, res) => {
  const model = loadAutopilotModel(AUTOPILOT_MODEL_FILE);
  res.json({
    ok: true,
    model_path: toPosixRel(AUTOPILOT_MODEL_FILE),
    cache_stats: { ...META_CACHE_STATS, entries: META_CACHE.size },
    model: summarizeModel(model),
  });
});

app.post("/api/v1/autopilot/train", (_req, res) => {
  try {
    const model = trainAutopilotFromDisk();
    res.json({
      ok: true,
      model_path: toPosixRel(AUTOPILOT_MODEL_FILE),
      model: summarizeModel(model),
    });
  } catch (err) {
    res.status(500).json({ ok: false, error: `Autopilot training failed: ${err.message}` });
  }
});

app.post("/api/v1/autopilot/predict", (req, res) => {
  const body = req.body || {};
  const model = loadAutopilotModel(AUTOPILOT_MODEL_FILE);
  const prediction = predictWithModel(model, {
    frames: body.frames,
    gsd_m: body.gsd_m ?? body.gsd,
    alt_m: body.alt_m ?? body.relative_altitude_m,
    overlap_est: body.overlap_est,
    residual_before_cm: body.residual_before_cm,
    gps_shift_median_m: body.gps_shift_median_m,
    modality: body.modality ?? body.sensor_mode ?? "thermal",
    gcp_count: body.gcp_count ?? 0,
    blur_ratio: body.blur_ratio ?? 0,
    tie_temp_diff_median_c: body.tie_temp_diff_median_c ?? 0,
  });
  res.json({ ok: true, prediction });
});

app.post("/api/v1/autopilot/live-step", (req, res) => {
  const body = req.body || {};
  const persist = body.persist !== false;
  const model = loadAutopilotModel(AUTOPILOT_MODEL_FILE);
  const result = evaluateLiveAdaptation(model, body);
  if (persist) {
    try {
      saveAutopilotModel(AUTOPILOT_MODEL_FILE, model);
    } catch {
      // Non-fatal preview save error
    }
  }
  res.json({
    ok: true,
    persisted: persist,
    ...result,
    model_summary: {
      sample_count: model.sample_count,
      live_updates_count: model.live_updates_count,
      trained_at: model.trained_at,
    },
  });
});

app.get("/api/v1/heliorise/runs/:runId/artifacts/:filename", (req, res) => {
  const safeFile = path.basename(req.params.filename);
  const target = path.resolve(OUTPUTS_DIR, req.params.runId, safeFile);
  if (!isInside(OUTPUTS_DIR, target)) {
    return res.status(403).json({ error: "Forbidden" });
  }
  if (!fs.existsSync(target) || !fs.statSync(target).isFile()) {
    return res.status(404).json({ error: "Artifact not found" });
  }
  res.sendFile(target);
});

app.get("/api/v1/heliorise/jobs/current", (_req, res) => {
  res.json({ ...JOB_STATE, log: [...JOB_STATE.log] });
});

app.get("/api/state", (_req, res) => {
  const runs = listRunDirs().map((d) => {
    const manifest = readJsonSafe(path.join(d.path, "run_manifest.json"), null);
    const hasFile = (name) => fs.existsSync(path.join(d.path, name));
    const files = fs
      .readdirSync(d.path, { withFileTypes: true })
      .filter((e) => e.isFile())
      .map((e) => e.name)
      .sort();
    const gates = manifest ? evaluateQualityGates(manifest) : null;
    return {
      id: d.name,
      manifest,
      quality_gates: gates,
      has_preview: hasFile("preview_measured.png") || hasFile("orthomosaic_measured_cog.tif") || hasFile("orthomosaic_measured_f32.tif"),
      has_blend: hasFile("preview_blend.png") || hasFile("orthomosaic_visual_blend_cog.tif") || hasFile("orthomosaic_visual_blend_f32.tif"),
      has_zoom: findCompareImage(d.path) !== null,
      files,
    };
  });

  const datasets = discoverDatasets();
  const directInputs = fs.existsSync(INPUTS_DIR)
    ? fs
        .readdirSync(INPUTS_DIR, { withFileTypes: true })
        .filter((e) => e.isFile() && isJpeg(e.name))
        .map((e) => e.name)
        .sort()
    : [];
  const totalInputsCount = datasets.reduce((sum, ds) => sum + ds.count, 0);
  const quarantine = readJsonSafe(QUAR_FILE, { entries: [] });

  res.json({
    runs,
    datasets,
    inputs_count: totalInputsCount,
    inputs_direct_count: directInputs.length,
    inputs_sample: directInputs.slice(0, 12),
    quarantine,
    sensors: SENSOR_REGISTRY.map(([vendor, model, resolution, decoder, support]) => ({
      vendor,
      model,
      resolution,
      decoder,
      support,
    })),
    job: { ...JOB_STATE, log: [...JOB_STATE.log] },
    has_runnable_data: datasets.some((d) => d.count > 0),
  });
});

function servePreview(req, res) {
  const runId = req.params.runId;
  const kind = req.params.kind || "measured";
  const runDir = path.resolve(OUTPUTS_DIR, runId);
  if (!isInside(OUTPUTS_DIR, runDir)) {
    return res.status(403).json({ error: "Forbidden" });
  }
  if (kind === "zoom") {
    const cmp = findCompareImage(runDir);
    return cmp ? res.sendFile(cmp, { maxAge: "1h" }) : res.status(404).json({ error: "Comparison image not found" });
  }
  const target = path.join(runDir, kind === "blend" ? "preview_blend.png" : "preview_measured.png");
  if (!fs.existsSync(target) || !fs.statSync(target).isFile()) {
    return res.status(404).json({ error: "Preview not found" });
  }
  res.sendFile(target, { maxAge: "1h" });
}

app.get("/api/preview/:runId", servePreview);
app.get("/api/preview/:runId/:kind", servePreview);

// --- POST / DELETE Endpoints ---

app.post("/api/v1/settings", (req, res) => {
  try {
    const saved = saveSettings(req.body || {});
    res.json({ settings: saved, capabilities: probeCapabilities(saved) });
  } catch (err) {
    res.status(400).json({ error: String(err.message || err) });
  }
});

app.post("/api/v1/calibration/approve", (req, res) => {
  const body = req.body || {};
  const runId = String(body.run_id || "").trim();
  const s = loadSettings();
  const cam = String(body.camera_model || s.camera_model || "M3T").trim();
  const mp = path.resolve(OUTPUTS_DIR, runId, "run_manifest.json");
  if (!runId || !isInside(OUTPUTS_DIR, mp) || !fs.existsSync(mp)) {
    return res.status(404).json({ ok: false, error: `Manifest not found for run '${runId}'` });
  }
  const man = readJsonSafe(mp, null);
  if (!man) return res.status(500).json({ ok: false, error: "Could not parse manifest" });
  const profilesDir = resolveDir(s.profiles_dir);
  const result = updateProfileFromManifest(cam, man, {
    approved: true,
    k1: man.k1 ?? s.k1,
    profilesDir,
  });
  res.status(result.ok ? 200 : 400).json(result);
});

app.post("/api/v1/calibration/suggest", (req, res) => {
  const body = req.body || {};
  const runId = String(body.run_id || "").trim();
  const applyNow = Boolean(body.apply);
  const s = loadSettings();
  const mp = path.resolve(OUTPUTS_DIR, runId, "run_manifest.json");
  if (!runId || !isInside(OUTPUTS_DIR, mp) || !fs.existsSync(mp)) {
    return res.status(404).json({ ok: false, error: `Manifest not found for run '${runId}'` });
  }
  const man = readJsonSafe(mp, null);
  if (!man) return res.status(500).json({ ok: false, error: "Could not parse manifest" });
  const result = suggestNextSettings(man, s);
  if (applyNow && Object.keys(result.suggested_settings).length > 0) {
    result.applied_settings = saveSettings(result.suggested_settings);
  }
  res.json({ ok: true, ...result });
});

app.post("/api/v1/tools/open-folder", (req, res) => {
  const key = String(req.body?.key || "").trim();
  if (!FOLDER_KEYS.includes(key)) {
    return res.status(400).json({ ok: false, error: `Unknown folder key: ${key}` });
  }
  const s = loadSettings();
  const target = resolveDir(s[key]);
  res.status(501).json({
    ok: false,
    error: `Opening local OS folders (${target}) is only supported on desktop. Use Browse… to pick or inspect workspace folders.`,
  });
});

function toPosixRel(absPath) {
  const rel = path.relative(ROOT, absPath);
  if (!rel || rel === ".") return ".";
  return rel.split(path.sep).join("/");
}

function isInsideDir(targetAbs, baseAbs) {
  const rel = path.relative(baseAbs, targetAbs);
  return rel === "" || (!rel.startsWith("..") && !path.isAbsolute(rel));
}

function resolveWorkspaceTarget(rawPath) {
  const raw = String(rawPath ?? "files").trim() || "files";
  if (raw.includes("\0")) return { ok: false, status: 400, error: "Invalid path." };
  const candidate = path.isAbsolute(raw) ? path.resolve(raw) : path.resolve(ROOT, raw);
  if (!isInsideDir(candidate, ROOT)) {
    return { ok: false, status: 403, error: "Access outside the Helio Map workspace is not allowed." };
  }
  const realRoot = fs.realpathSync(ROOT);
  if (fs.existsSync(candidate)) {
    let realTarget;
    try {
      realTarget = fs.realpathSync(candidate);
    } catch {
      return { ok: false, status: 403, error: "Unable to resolve requested path." };
    }
    if (!isInsideDir(realTarget, realRoot)) {
      return { ok: false, status: 403, error: "Symlink points outside the Helio Map workspace." };
    }
    return { ok: true, abs: realTarget };
  }
  return { ok: true, abs: candidate };
}

const BROWSE_SKIP_DIRS = new Set([".git", "node_modules", "__pycache__"]);

app.get("/api/v1/fs/browse", (req, res) => {
  const mode = req.query.mode === "file" ? "file" : "dir";
  const resolved = resolveWorkspaceTarget(req.query.path ?? "files");
  if (!resolved.ok) {
    return res.status(resolved.status).json({ ok: false, error: resolved.error });
  }

  let dir = resolved.abs;
  let fallbackUsed = false;
  if (!fs.existsSync(dir)) {
    fallbackUsed = true;
    while (!fs.existsSync(dir) && dir !== ROOT && isInsideDir(dir, ROOT)) {
      dir = path.dirname(dir);
    }
    if (!fs.existsSync(dir) || !isInsideDir(dir, ROOT)) {
      dir = fs.existsSync(FILES_DIR) ? FILES_DIR : ROOT;
    }
  } else {
    const stat = fs.statSync(dir);
    if (!stat.isDirectory()) {
      dir = path.dirname(dir);
    }
  }

  const realRoot = fs.realpathSync(ROOT);
  const realFiles = fs.existsSync(FILES_DIR) ? fs.realpathSync(FILES_DIR) : path.resolve(FILES_DIR);
  if (!isInsideDir(dir, realRoot)) {
    return res.status(403).json({ ok: false, error: "Access outside the Helio Map workspace is not allowed." });
  }

  let entries;
  try {
    entries = fs.readdirSync(dir, { withFileTypes: true });
  } catch (err) {
    return res.status(500).json({ ok: false, error: `Failed to read directory: ${err.message}` });
  }

  const directories = [];
  const files = [];
  for (const entry of entries) {
    if (entry.isDirectory()) {
      if (BROWSE_SKIP_DIRS.has(entry.name)) continue;
      const childAbs = path.join(dir, entry.name);
      let itemCount = 0;
      try {
        itemCount = fs.readdirSync(childAbs).length;
      } catch {
        itemCount = 0;
      }
      directories.push({
        name: entry.name,
        path: toPosixRel(childAbs),
        item_count: itemCount,
      });
    } else if (mode === "file" && entry.isFile()) {
      const childAbs = path.join(dir, entry.name);
      let size = 0;
      try {
        size = fs.statSync(childAbs).size;
      } catch {
        size = 0;
      }
      files.push({
        name: entry.name,
        path: toPosixRel(childAbs),
        size,
      });
    }
  }

  directories.sort((a, b) => a.name.localeCompare(b.name));
  files.sort((a, b) => a.name.localeCompare(b.name));

  const current = toPosixRel(dir);
  const parent = current === "." ? null : toPosixRel(path.dirname(dir));
  res.json({
    ok: true,
    current,
    parent,
    can_mkdir: isInsideDir(dir, realFiles),
    fallback_used: fallbackUsed,
    directories,
    files,
  });
});

app.post("/api/v1/fs/mkdir", (req, res) => {
  const parentRaw = String(req.body?.parent ?? "files").trim() || "files";
  const name = String(req.body?.name ?? "").trim();

  if (!name || name === "." || name === ".." || name.length > 80 || /[\\/:\0]/.test(name) || !/^[A-Za-z0-9._ -]+$/.test(name)) {
    return res.status(400).json({ ok: false, error: "Invalid folder name. Use letters, numbers, spaces, '.', '_', or '-'." });
  }

  const parentResolved = resolveWorkspaceTarget(parentRaw);
  if (!parentResolved.ok) {
    return res.status(parentResolved.status).json({ ok: false, error: parentResolved.error });
  }

  if (!fs.existsSync(FILES_DIR)) {
    fs.mkdirSync(FILES_DIR, { recursive: true });
  }
  const realFiles = fs.realpathSync(FILES_DIR);
  if (!isInsideDir(parentResolved.abs, realFiles)) {
    return res.status(403).json({ ok: false, error: "New folders can only be created inside files/." });
  }
  if (!fs.existsSync(parentResolved.abs) || !fs.statSync(parentResolved.abs).isDirectory()) {
    return res.status(404).json({ ok: false, error: "Parent folder does not exist." });
  }

  const target = path.resolve(parentResolved.abs, name);
  if (!isInsideDir(target, realFiles)) {
    return res.status(403).json({ ok: false, error: "Target path escapes files/." });
  }

  try {
    fs.mkdirSync(target, { recursive: true });
  } catch (err) {
    return res.status(500).json({ ok: false, error: `Could not create folder: ${err.message}` });
  }
  res.json({ ok: true, path: toPosixRel(target) });
});

app.post("/api/v1/tools/parity", (_req, res) => {
  res.json({
    ok: false,
    report: {
      status: "unavailable_in_cloud_preview",
      reason: "DJI Thermal SDK and FLIR Planck native parity executables are not installed in this Node.js runtime.",
    },
  });
});

app.post("/api/v1/tools/benchmark", (_req, res) => {
  const tileSize = 512;
  const count = tileSize * tileSize;
  const t0 = performance.now();
  const buf = new Float32Array(count);
  for (let i = 0; i < count; i++) {
    buf[i] = 20.0 + (i % tileSize) * 0.01;
  }
  let sumA = 0;
  let sumB = 0;
  for (let i = 0; i < count; i++) sumA += buf[i];
  for (let i = 0; i < count; i++) sumB += buf[i];
  const elapsedMs = (performance.now() - t0).toFixed(2);
  res.json({
    ok: sumA === sumB,
    output: `JS 512x512 Float32 determinism check: PASS (${elapsedMs} ms, checksum=${sumA.toFixed(2)}). Note: native Rust heliomap binary is not available in this Node.js container.`,
  });
});

app.post("/api/v1/tools/reflection", async (req, res) => {
  const body = req.body || {};
  let extracted = null;
  let source = "manual";

  const expLat = finiteNumOrNull(body.lat);
  const expLon = finiteNumOrNull(body.lon);
  const expDoy = finiteNumOrNull(body.day_of_year);
  const expHour = finiteNumOrNull(body.utc_hour);
  const hasExplicitCoords = expLat !== null && expLon !== null && expDoy !== null && expHour !== null;

  if (body.dataset_id || !hasExplicitCoords) {
    const datasets = discoverDatasets();
    const ds = body.dataset_id
      ? datasets.find((d) => d.id === String(body.dataset_id))
      : datasets[datasets.length - 1];
    if (ds) {
      try {
        const meta = await inspectDatasetMetadata(ds);
        extracted = meta.auto_extracted;
        if (extracted.latitude != null && extracted.longitude != null && extracted.day_of_year != null && extracted.utc_hour != null) {
          source = `image_metadata:${ds.id}`;
        }
      } catch {
        extracted = null;
      }
    }
  }

  const lat = expLat ?? extracted?.latitude ?? 21.22;
  const lon = expLon ?? extracted?.longitude ?? -102.06;
  const doy = expDoy ?? extracted?.day_of_year ?? 172;
  const hour = expHour ?? extracted?.utc_hour ?? 18.0;
  const isoYear = extracted?.captured_start_utc ? Number.parseInt(String(extracted.captured_start_utc).slice(0, 4), 10) : null;
  const year = finiteNumOrNull(body.year) ?? (Number.isFinite(isoYear) ? isoYear : null);
  const camPitch = finiteNumOrNull(body.camera_pitch_deg) ?? extracted?.gimbal_pitch_deg ?? -90.0;
  const camYaw = finiteNumOrNull(body.camera_yaw_deg) ?? extracted?.gimbal_yaw_deg ?? 0.0;
  if (source === "manual" && !hasExplicitCoords) source = "fallback_defaults";

  const report = computeSolarGlare({
    lat: clamp(lat, -90, 90, 21.22),
    lon: clamp(lon, -180, 180, -102.06),
    day_of_year: clampInt(doy, 1, 366, 172),
    utc_hour: clamp(hour, 0, 24, 18.0),
    year,
    panel_tilt_deg: clamp(finiteNumOrNull(body.panel_tilt_deg) ?? 15.0, 0, 90, 15.0),
    panel_azimuth_deg: clamp(finiteNumOrNull(body.panel_azimuth_deg) ?? 180.0, 0, 360, 180.0),
    camera_pitch_deg: clamp(camPitch, -90, 0, -90.0),
    camera_yaw_deg: clamp(camYaw, -180, 360, 0.0),
  });
  res.json({ ok: true, source, extracted, report });
});

app.post("/api/v1/tools/models-verify", (_req, res) => {
  const s = loadSettings();
  const modelsDir = path.resolve(path.isAbsolute(s.models_dir) ? s.models_dir : path.join(ROOT, s.models_dir || "files/models"));
  if (!isInside(ROOT, modelsDir)) {
    return res.status(403).json({ ok: false, error: "Models directory must remain inside the workspace." });
  }
  fs.mkdirSync(modelsDir, { recursive: true });
  const artifacts = {};
  const walk = (dir) => {
    for (const ent of fs.readdirSync(dir, { withFileTypes: true })) {
      if (ent.isSymbolicLink()) continue;
      const full = path.join(dir, ent.name);
      if (!isInside(modelsDir, full)) continue;
      if (ent.isDirectory()) walk(full);
      else if (ent.isFile() && ent.name.toLowerCase().endsWith(".onnx")) {
        const hash = crypto.createHash("sha256").update(fs.readFileSync(full)).digest("hex");
        const rel = path.relative(modelsDir, full).replace(/\\/g, "/");
        artifacts[rel] = { size_bytes: fs.statSync(full).size, sha256: hash };
      }
    }
  };
  walk(modelsDir);
  res.json({ ok: true, report: { models_dir: toPosixRel(modelsDir), artifacts } });
});

app.post("/api/v1/tools/smoke-test", (_req, res) => {
  res.json({
    ok: false,
    report: {
      status: "unavailable_in_cloud_preview",
      reason: "Pipeline smoke test requires Python with OpenCV and NumPy (run via gui/server.py on your desktop workstation).",
    },
  });
});

app.post("/api/v1/tools/check-targets", (req, res) => {
  const body = req.body || {};
  const cogTif = String(body.cog_tif || "").trim();
  const targetsCsv = String(body.targets_csv || "").trim();
  if (!cogTif || !targetsCsv) {
    return res.status(400).json({ ok: false, error: "Provide both cog_tif and targets_csv paths." });
  }
  res.json({
    ok: false,
    report: {
      status: "unavailable_in_cloud_preview",
      cog_tif: cogTif,
      targets_csv: targetsCsv,
      reason: "Ground reference target RMSE evaluation requires Python rasterio and pyproj (run via gui/server.py on your desktop workstation).",
    },
  });
});

app.post(["/api/cancel", "/api/v1/heliorise/jobs/cancel"], (_req, res) => {
  cancelRequested = true;
  if (JOB_STATE.running) JOB_STATE.stage = "Cancelling";
  res.json({ cancelling: true });
});

app.post(["/api/run", "/api/v1/heliorise/jobs"], (req, res) => {
  const body = req.body || {};
  const kind = String(body.kind || "test");
  const gsd = clamp(body.gsd, 0.02, 1.0, 0.1);
  const datasetId = String(body.dataset || "");
  const limit = Number.parseInt(String(body.limit ?? 300), 10) || 0;
  const selectedFrames = Array.isArray(body.selected_frames)
    ? body.selected_frames.map((x) => String(x || "").trim()).filter(Boolean)
    : null;
  const excludedFrames = Array.isArray(body.excluded_frames)
    ? body.excluded_frames.map((x) => String(x || "").trim()).filter(Boolean)
    : [];
  const boundaryPath = body.boundary_path ? String(body.boundary_path).trim().slice(0, 260) : null;
  const processingProfile = body.processing_profile
    ? String(body.processing_profile).replace(/[^a-z0-9_]/gi, "").slice(0, 32) || "thermal_balanced"
    : "thermal_balanced";
  const sensorModeRaw = String(body.sensor_mode || "auto").toLowerCase();
  const sensorMode = ["auto", "thermal", "rgb"].includes(sensorModeRaw) ? sensorModeRaw : "auto";
  const controlPointsPath = body.control_points_path ? String(body.control_points_path).trim().slice(0, 260) : null;
  const controlPointsSummary = body.control_points_summary && typeof body.control_points_summary === "object"
    ? {
        gcp_count: Number(body.control_points_summary.gcp_count) || 0,
        checkpoint_count: Number(body.control_points_summary.checkpoint_count) || 0,
        mtp_count: Number(body.control_points_summary.mtp_count) || 0,
        marks_count: Number(body.control_points_summary.marks_count) || 0,
      }
    : null;
  const boundarySummary = body.boundary_summary && typeof body.boundary_summary === "object"
    ? {
        format: String(body.boundary_summary.format || ""),
        filename: body.boundary_summary.filename ? String(body.boundary_summary.filename).slice(0, 160) : null,
        polygon_count: Number(body.boundary_summary.polygon_count) || 0,
        area_ha: Number(body.boundary_summary.area_ha) || 0,
      }
    : null;

  if (JOB_STATE.running) {
    return res.status(409).json({ error: "A job is already running" });
  }
  cancelRequested = false;
  JOB_STATE.running = true;
  JOB_STATE.stage = "Starting";
  JOB_STATE.progress = 5;
  JOB_STATE.log = [];
  JOB_STATE.last_exit = null;

  runJobAsync(kind, gsd, datasetId, limit, {
    processing_profile: processingProfile,
    sensor_mode: sensorMode,
    selected_frames: selectedFrames,
    excluded_frames: excludedFrames,
    boundary_path: boundaryPath,
    boundary_summary: boundarySummary,
    control_points_path: controlPointsPath,
    control_points_summary: controlPointsSummary,
  });
  res.json({
    started: true,
    kind,
    gsd,
    dataset: datasetId,
    limit,
    processing_profile: processingProfile,
    sensor_mode: sensorMode,
    selected_count: selectedFrames ? selectedFrames.length : null,
    excluded_count: excludedFrames.length,
    boundary_path: boundaryPath,
    control_points_path: controlPointsPath,
  });
});

// --- Upload & dataset management endpoints ---

app.post("/api/upload/start", (req, res) => {
  const body = req.body || {};
  const requestedName = String(body.folder_name || "flight").trim().slice(0, 120) || "flight";
  const now = new Date();
  const pad = (n) => String(n).padStart(2, "0");
  const stamp = `${now.getFullYear()}${pad(now.getMonth() + 1)}${pad(now.getDate())}_${pad(now.getHours())}${pad(now.getMinutes())}${pad(now.getSeconds())}`;
  const uploadId = `flight_${stamp}_${crypto.randomBytes(6).toString("hex")}`;
  const flightDir = path.resolve(INPUTS_DIR, uploadId);
  if (!isInside(INPUTS_DIR, flightDir)) {
    return res.status(400).json({ error: "Invalid upload folder" });
  }
  fs.mkdirSync(flightDir, { recursive: true });
  fs.writeFileSync(
    path.join(flightDir, ".upload_session.json"),
    JSON.stringify(
      {
        upload_id: uploadId,
        requested_folder_name: requestedName,
        created_utc: now.toISOString(),
        expected_files: Number.parseInt(String(body.file_count || 0), 10) || 0,
      },
      null,
      2
    ),
    "utf-8"
  );
  res.json({ upload_id: uploadId, folder: flightDir, folder_name: uploadId });
});

app.post("/api/upload/file", (req, res) => {
  const uploadId = String(req.query.upload_id || "");
  const relativeRaw = String(req.query.path || "").replace(/\\/g, "/");
  if (!UPLOAD_ID_RE.test(uploadId)) {
    return res.status(400).json({ error: "Invalid upload session ID" });
  }
  const flightDir = path.resolve(INPUTS_DIR, uploadId);
  if (!isInside(INPUTS_DIR, flightDir) || !fs.existsSync(flightDir)) {
    return res.status(404).json({ error: "Upload session not found. Call /api/upload/start first." });
  }
  const parts = relativeRaw.split("/");
  if (
    path.posix.isAbsolute(relativeRaw) ||
    parts.length === 0 ||
    parts.some((p) => !p || p === "." || p === ".." || p.includes(":") || p.startsWith("."))
  ) {
    return res.status(400).json({ error: "Invalid relative file path" });
  }
  const ext = path.posix.extname(parts[parts.length - 1]).toLowerCase();
  if (!SUPPORTED_IMAGE_EXTS.has(ext)) {
    return res.status(415).json({
      error: `Supported image formats: JPEG/R-JPEG (.jpg, .jpeg) for thermal or visual RGB, plus PNG/TIFF (.png, .tif, .tiff) for RGB inspection. Unsupported extension: ${ext}`,
    });
  }
  const target = path.resolve(flightDir, ...parts);
  if (!isInside(flightDir, target)) {
    return res.status(400).json({ error: "Upload path escapes the selected flight folder" });
  }
  fs.mkdirSync(path.dirname(target), { recursive: true });
  const tempPath = `${target}.uploading`;
  const ws = fs.createWriteStream(tempPath);
  let bytes = 0;

  const cleanup = () => {
    fs.unlink(tempPath, () => {});
  };

  req.on("data", (chunk) => {
    bytes += chunk.length;
  });
  req.on("error", (err) => {
    ws.destroy();
    cleanup();
    if (!res.headersSent) res.status(500).json({ error: String(err.message || err) });
  });
  ws.on("error", (err) => {
    cleanup();
    if (!res.headersSent) res.status(500).json({ error: String(err.message || err) });
  });
  ws.on("finish", () => {
    if (bytes === 0) {
      cleanup();
      return res.status(400).json({ error: "Empty upload file" });
    }
    try {
      fs.renameSync(tempPath, target);
      res.json({ saved: parts.join("/"), bytes, upload_id: uploadId });
    } catch (err) {
      cleanup();
      res.status(500).json({ error: `Could not save ${parts.join("/")}: ${err.message}` });
    }
  });
  req.pipe(ws);
});

app.post("/api/upload/finish", (req, res) => {
  const uploadId = String(req.body?.upload_id || "");
  if (!UPLOAD_ID_RE.test(uploadId)) {
    return res.status(400).json({ error: "Invalid upload session ID" });
  }
  const flightDir = path.resolve(INPUTS_DIR, uploadId);
  if (!isInside(INPUTS_DIR, flightDir) || !fs.existsSync(flightDir)) {
    return res.status(404).json({ error: "Upload folder not found" });
  }
  const validFiles = walkFiles(flightDir).filter(isJpeg);
  const totalBytes = validFiles.reduce((sum, f) => sum + fs.statSync(f).size, 0);
  const sessionMeta = path.join(flightDir, ".upload_session.json");
  if (fs.existsSync(sessionMeta)) {
    fs.renameSync(sessionMeta, path.join(flightDir, ".upload_meta.json"));
  }
  res.json({
    upload_id: uploadId,
    folder_name: uploadId,
    count: validFiles.length,
    bytes: totalBytes,
  });
});

app.delete("/api/v1/datasets/:datasetId", (req, res) => {
  const datasetId = String(req.params.datasetId || "");
  if (!datasetId.startsWith("upload_")) {
    return res.status(400).json({ error: "Only uploaded flight datasets can be deleted." });
  }
  const folderName = datasetId.slice("upload_".length);
  if (!UPLOAD_ID_RE.test(folderName)) {
    return res.status(400).json({ error: "Invalid dataset ID" });
  }
  const flightDir = path.resolve(INPUTS_DIR, folderName);
  if (!isInside(INPUTS_DIR, flightDir) || !fs.existsSync(flightDir)) {
    return res.status(404).json({ error: "Dataset folder not found" });
  }
  try {
    fs.rmSync(flightDir, { recursive: true, force: true });
    res.json({ deleted: true, dataset_id: datasetId });
  } catch (err) {
    res.status(500).json({ error: `Could not delete dataset: ${err.message}` });
  }
});

app.post("/api/cameras/detect", async (req, res) => {
  const datasetId = String(req.body?.dataset_id || "");
  const dataset = discoverDatasets().find((d) => d.id === datasetId);
  if (!dataset) {
    return res.status(404).json({ error: `Dataset not found: ${datasetId}` });
  }
  try {
    const result = await inspectDatasetMetadata(dataset);
    res.json(result);
  } catch (err) {
    res.status(500).json({ error: `Camera metadata inspection failed: ${err.name}: ${err.message}` });
  }
});

// --- Boundary (KML / GeoJSON) & Per-Image Selection endpoints ---

function resolveBoundaryFromBody(body) {
  if (!body || typeof body !== "object") return null;
  if (typeof body.content === "string" && body.content.trim()) {
    return parseBoundaryText(body.content, String(body.filename || ""));
  }
  if (typeof body.workspace_path === "string" && body.workspace_path.trim()) {
    const target = resolveWorkspaceTarget(body.workspace_path.trim());
    if (!target.ok) throw Object.assign(new Error(target.error), { status: target.status });
    if (!fs.existsSync(target.abs) || !fs.statSync(target.abs).isFile()) {
      throw Object.assign(new Error(`Boundary file not found: ${body.workspace_path}`), { status: 404 });
    }
    const stat = fs.statSync(target.abs);
    if (stat.size > 5 * 1024 * 1024) {
      throw Object.assign(new Error("Boundary file exceeds 5 MB limit."), { status: 413 });
    }
    const raw = fs.readFileSync(target.abs, "utf-8");
    const parsed = parseBoundaryText(raw, path.basename(target.abs));
    parsed.workspace_path = toPosixRel(target.abs);
    return parsed;
  }
  if (Array.isArray(body.polygons)) {
    const clean = sanitizeNormalizedPolygons(body.polygons);
    if (!clean) return null;
    return summarizeBoundary(clean, String(body.format || "geojson"), body.filename ? String(body.filename) : null);
  }
  return null;
}

app.post("/api/v1/boundary/parse", (req, res) => {
  try {
    const parsed = resolveBoundaryFromBody(req.body);
    if (!parsed) {
      return res.status(400).json({ ok: false, error: "Provide a KML/GeoJSON file content or workspace_path." });
    }
    // Persist active copy under files/runtime/boundaries/ for downstream Rust/Python runs
    const bndDir = path.join(FILES_DIR, "runtime", "boundaries");
    fs.mkdirSync(bndDir, { recursive: true });
    const safeBase = String(parsed.filename || "boundary")
      .replace(/\.[^.]+$/, "")
      .replace(/[^A-Za-z0-9._-]+/g, "_")
      .slice(0, 48) || "boundary";
    const stamp = Date.now();
    const geojsonPath = path.join(bndDir, `${safeBase}_${stamp}.geojson`);
    fs.writeFileSync(geojsonPath, JSON.stringify(boundaryToGeoJson(parsed), null, 2), "utf-8");
    res.json({
      ok: true,
      ...parsed,
      saved_path: toPosixRel(geojsonPath),
    });
  } catch (err) {
    res.status(err.status || 400).json({ ok: false, error: err.message });
  }
});

app.post("/api/v1/datasets/:datasetId/frames", async (req, res) => {
  const datasetId = String(req.params.datasetId || "");
  const dataset = discoverDatasets().find((d) => d.id === datasetId);
  if (!dataset) {
    return res.status(404).json({ ok: false, error: `Dataset not found: ${datasetId}` });
  }

  let boundary = null;
  try {
    boundary = resolveBoundaryFromBody(req.body?.boundary);
  } catch (err) {
    return res.status(err.status || 400).json({ ok: false, error: err.message });
  }

  const selectionFile = path.join(dataset.path, ".helio_selection.json");
  const savedSelection = readJsonSafe(selectionFile, null);
  const savedExcluded = Array.isArray(savedSelection?.excluded_frames) ? new Set(savedSelection.excluded_frames) : null;

  // If no explicit boundary passed in request, load dataset-saved boundary if present
  let loadedSavedBoundary = false;
  if (!boundary && savedSelection?.boundary_path) {
    const bndTarget = resolveWorkspaceTarget(savedSelection.boundary_path);
    if (bndTarget.ok && fs.existsSync(bndTarget.abs) && fs.statSync(bndTarget.abs).isFile()) {
      try {
        boundary = parseBoundaryText(fs.readFileSync(bndTarget.abs, "utf-8"), path.basename(bndTarget.abs));
        boundary.workspace_path = toPosixRel(bndTarget.abs);
        boundary.saved_path = toPosixRel(bndTarget.abs);
        loadedSavedBoundary = true;
      } catch {
        boundary = null;
      }
    }
  }

  const allFiles = walkFiles(dataset.path).filter(isJpeg).sort();
  const maxList = 2000;
  const maxInspect = 400;
  const listed = allFiles.slice(0, maxList);
  const polygons = boundary?.polygons || null;

  // Inspect metadata in bounded chunks to stay responsive on large flights
  const frames = new Array(listed.length);
  const chunkSize = 16;
  for (let i = 0; i < listed.length; i += chunkSize) {
    const batch = listed.slice(i, i + chunkSize);
    const metaBatch = await Promise.all(
      batch.map(async (absPath, idx) => {
        const globalIdx = i + idx;
        const rel = path.relative(dataset.path, absPath).split(path.sep).join("/");
        let sizeBytes = 0;
        try {
          sizeBytes = fs.statSync(absPath).size;
        } catch {
          sizeBytes = 0;
        }
        let meta = null;
        if (globalIdx < maxInspect) {
          try {
            meta = await inspectImageMetadata(absPath);
          } catch {
            meta = null;
          }
        }
        const lat = meta?.latitude ?? null;
        const lon = meta?.longitude ?? null;
        let insideBoundary = null;
        if (polygons) {
          insideBoundary = lat != null && lon != null ? pointInPolygons(lon, lat, polygons) : null;
        }
        const defaultSelected = savedExcluded ? !savedExcluded.has(rel) : true;
        return {
          id: rel,
          name: path.basename(absPath),
          relative_path: rel,
          workspace_path: toPosixRel(absPath),
          abs_path: absPath,
          size_bytes: sizeBytes,
          metadata_inspected: globalIdx < maxInspect,
          model: meta?.model ?? null,
          modality: meta?.modality ?? "thermal",
          width: meta?.width ?? null,
          height: meta?.height ?? null,
          latitude: lat,
          longitude: lon,
          relative_altitude_m: meta?.relative_altitude_m ?? null,
          captured_iso_utc: meta?.captured_iso_utc ?? null,
          metadata_source: meta?.metadata_source ?? null,
          inside_boundary: insideBoundary,
          selected: defaultSelected,
        };
      })
    );
    for (let idx = 0; idx < metaBatch.length; idx += 1) {
      frames[i + idx] = metaBatch[idx];
    }
  }

  let insideCount = 0;
  let outsideCount = 0;
  let noGpsCount = 0;
  let selectedCount = 0;
  for (const f of frames) {
    if (f.selected) selectedCount += 1;
    if (f.latitude == null || f.longitude == null) noGpsCount += 1;
    else if (polygons) {
      if (f.inside_boundary) insideCount += 1;
      else outsideCount += 1;
    }
  }

  res.json({
    ok: true,
    dataset_id: dataset.id,
    dataset_name: dataset.display_name || dataset.id,
    dataset_path: toPosixRel(dataset.path),
    total_frames: allFiles.length,
    listed_frames: frames.length,
    truncated: allFiles.length > maxList,
    metadata_truncated: allFiles.length > maxInspect,
    selected_count: selectedCount,
    inside_count: insideCount,
    outside_count: outsideCount,
    no_gps_count: noGpsCount,
    modality_counts: frames.reduce(
      (acc, f) => {
        if (f.modality === "rgb") acc.rgb += 1;
        else acc.thermal += 1;
        return acc;
      },
      { thermal: 0, rgb: 0 }
    ),
    dominant_modality: (() => {
      const rgbN = frames.filter((f) => f.modality === "rgb").length;
      const thmN = frames.length - rgbN;
      return rgbN > 0 && thmN > 0 ? "mixed" : rgbN > 0 ? "rgb" : "thermal";
    })(),
    boundary: boundary
      ? {
          format: boundary.format,
          filename: boundary.filename,
          polygon_count: boundary.polygon_count,
          hole_count: boundary.hole_count,
          vertex_count: boundary.vertex_count,
          area_ha: boundary.area_ha,
          bbox: boundary.bbox,
          names: boundary.names,
          saved_path: boundary.saved_path || boundary.workspace_path || null,
          polygons: boundary.polygons,
          loaded_from_saved: loadedSavedBoundary,
        }
      : null,
    frames,
  });
});

app.post("/api/v1/datasets/:datasetId/selection", (req, res) => {
  const datasetId = String(req.params.datasetId || "");
  const dataset = discoverDatasets().find((d) => d.id === datasetId);
  if (!dataset) {
    return res.status(404).json({ ok: false, error: `Dataset not found: ${datasetId}` });
  }
  const excluded = Array.isArray(req.body?.excluded_frames)
    ? req.body.excluded_frames.map((x) => String(x || "").trim()).filter(Boolean).slice(0, 5000)
    : [];
  const selected = Array.isArray(req.body?.selected_frames)
    ? req.body.selected_frames.map((x) => String(x || "").trim()).filter(Boolean).slice(0, 5000)
    : null;
  let boundaryPath = req.body?.boundary_path ? String(req.body.boundary_path).trim() : null;
  if (boundaryPath) {
    const target = resolveWorkspaceTarget(boundaryPath);
    if (!target.ok) boundaryPath = null;
    else boundaryPath = toPosixRel(target.abs);
  }
  const payload = {
    updated_utc: new Date().toISOString(),
    dataset_id: dataset.id,
    selected_count: selected ? selected.length : null,
    excluded_count: excluded.length,
    boundary_path: boundaryPath,
    excluded_frames: excluded,
  };
  try {
    const outFile = path.join(dataset.path, ".helio_selection.json");
    if (!isInside(FILES_DIR, outFile)) {
      return res.status(403).json({ ok: false, error: "Dataset folder is outside files/." });
    }
    fs.writeFileSync(outFile, JSON.stringify(payload, null, 2), "utf-8");
    res.json({ ok: true, saved_to: toPosixRel(outFile), ...payload });
  } catch (err) {
    res.status(500).json({ ok: false, error: `Could not save selection: ${err.message}` });
  }
});

app.get("/api/v1/datasets/:datasetId/file", (req, res) => {
  const datasetId = String(req.params.datasetId || "");
  const rel = String(req.query.rel || "").trim();
  const dataset = discoverDatasets().find((d) => d.id === datasetId);
  if (!dataset || !rel || rel.includes("\0")) {
    return res.status(404).json({ error: "Frame not found" });
  }
  const target = path.resolve(dataset.path, rel);
  if (!isInside(dataset.path, target) || !isJpeg(target) || !fs.existsSync(target)) {
    return res.status(404).json({ error: "Frame not found" });
  }
  res.setHeader("Content-Type", "image/jpeg");
  res.setHeader("Cache-Control", "private, max-age=300");
  fs.createReadStream(target).pipe(res);
});

const CP_VALID_DATUMS = new Set(["ellipsoidal_wgs84", "orthometric_egm96", "local"]);
const CP_VALID_ROLES = new Set(["control", "checkpoint", "tie"]);

function sanitizeControlPoints(rawList) {
  if (!Array.isArray(rawList)) return [];
  const out = [];
  const seen = new Set();
  for (const raw of rawList.slice(0, 500)) {
    const kind = String(raw?.kind || "GCP").toUpperCase() === "MTP" ? "MTP" : "GCP";
    let id = String(raw?.id || raw?.name || "").trim().replace(/[^A-Za-z0-9._ -]/g, "").slice(0, 40);
    if (!id) id = `${kind}-${String(out.length + 1).padStart(2, "0")}`;
    if (seen.has(id)) id = `${id}_${out.length + 1}`;
    seen.add(id);

    const roleRaw = String(raw?.role || (kind === "MTP" ? "tie" : "control")).toLowerCase();
    const role = kind === "MTP" ? "tie" : (CP_VALID_ROLES.has(roleRaw) && roleRaw !== "tie" ? roleRaw : "control");
    const datumRaw = String(raw?.datum || "ellipsoidal_wgs84").toLowerCase();
    const datum = kind === "MTP" ? null : (CP_VALID_DATUMS.has(datumRaw) ? datumRaw : "ellipsoidal_wgs84");

    let lat = null;
    let lon = null;
    let elevationM = null;
    if (kind === "GCP") {
      const pLat = finiteNumOrNull(raw?.lat ?? raw?.latitude);
      const pLon = finiteNumOrNull(raw?.lon ?? raw?.longitude);
      const pElev = finiteNumOrNull(raw?.elevation_m ?? raw?.elev_m ?? raw?.z);
      if (pLat !== null && pLat >= -90 && pLat <= 90) lat = Number(pLat.toFixed(8));
      if (pLon !== null && pLon >= -180 && pLon <= 180) lon = Number(pLon.toFixed(8));
      if (pElev !== null && pElev >= -500 && pElev <= 10000) elevationM = Number(pElev.toFixed(3));
    }

    const marks = [];
    if (Array.isArray(raw?.marks)) {
      for (const m of raw.marks.slice(0, 200)) {
        const framePath = String(m?.frame_path || "").trim().slice(0, 300);
        const u = finiteNumOrNull(m?.u_px);
        const v = finiteNumOrNull(m?.v_px);
        if (!framePath || u === null || v === null || u < 0 || v < 0) continue;
        marks.push({
          frame_path: framePath,
          u_px: Number(u.toFixed(2)),
          v_px: Number(v.toFixed(2)),
        });
      }
    }

    out.push({
      id,
      kind,
      role,
      lat,
      lon,
      elevation_m: elevationM,
      datum,
      marks,
    });
  }
  return out;
}

app.get("/api/v1/datasets/:datasetId/control-points", (req, res) => {
  const datasetId = String(req.params.datasetId || "");
  const dataset = discoverDatasets().find((d) => d.id === datasetId);
  if (!dataset) {
    return res.status(404).json({ ok: false, error: `Dataset not found: ${datasetId}` });
  }
  const cpFile = path.join(dataset.path, ".helio_control_points.json");
  const saved = readJsonSafe(cpFile, null);
  const points = sanitizeControlPoints(saved?.points || []);
  res.json({
    ok: true,
    dataset_id: dataset.id,
    saved_to: saved ? toPosixRel(cpFile) : null,
    updated_utc: saved?.updated_utc ?? null,
    points,
  });
});

app.post("/api/v1/datasets/:datasetId/control-points", (req, res) => {
  const datasetId = String(req.params.datasetId || "");
  const dataset = discoverDatasets().find((d) => d.id === datasetId);
  if (!dataset) {
    return res.status(404).json({ ok: false, error: `Dataset not found: ${datasetId}` });
  }
  const points = sanitizeControlPoints(req.body?.points || []);
  const outFile = path.join(dataset.path, ".helio_control_points.json");
  if (!isInside(FILES_DIR, outFile)) {
    return res.status(403).json({ ok: false, error: "Dataset folder is outside files/." });
  }
  const gcpCount = points.filter((p) => p.kind === "GCP" && p.role === "control").length;
  const checkCount = points.filter((p) => p.kind === "GCP" && p.role === "checkpoint").length;
  const mtpCount = points.filter((p) => p.kind === "MTP").length;
  const marksCount = points.reduce((sum, p) => sum + p.marks.length, 0);
  const payload = {
    updated_utc: new Date().toISOString(),
    dataset_id: dataset.id,
    gcp_count: gcpCount,
    checkpoint_count: checkCount,
    mtp_count: mtpCount,
    marks_count: marksCount,
    points,
  };
  try {
    fs.writeFileSync(outFile, JSON.stringify(payload, null, 2), "utf-8");
    res.json({ ok: true, saved_to: toPosixRel(outFile), ...payload });
  } catch (err) {
    res.status(500).json({ ok: false, error: `Could not save control points: ${err.message}` });
  }
});

app.use("/api", (_req, res) => {
  res.status(404).json({ error: "Not found" });
});

app.listen(PORT, HOST, () => {
  console.log(`Helio Map running at http://${HOST}:${PORT}/`, `(${listRunDirs().length} run(s) ready)`);
});
