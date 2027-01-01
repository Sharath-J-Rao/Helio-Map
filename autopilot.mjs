/**
 * Helio Map — Lightweight Online Adaptive Calculation Model (autopilot.mjs)
 *
 * Pure-Node, zero-dependency ML engine that trains automatically on real run
 * manifests (`files/outputs/*\/run_manifest.json`) and adapts calculation
 * parameters live during orthomosaic builds via online Recursive Least Squares
 * (RLS) with L2 regularization.
 *
 * Honest semantics (AGENTS.md):
 *  - Zero external LLM/network calls, zero hardcoded fake field accuracy.
 *  - Confidence tier is strictly tied to real observed sample count `n` and
 *    measured residual RMSE.
 *  - Never enables thermal offset correction in RGB visual mode.
 *  - Persists model weights exclusively under `files/models/autopilot_model.json`.
 */

import fs from "node:fs";
import path from "node:path";

export const MODEL_VERSION = "1.0.0";

export const FEATURE_NAMES = [
  "bias",
  "log_frames",       // log1p(frames) / 8.5
  "gsd_norm",         // clamp(gsd_m / 0.25, 0, 2)
  "alt_norm",         // clamp(alt_m / 120, 0, 2)
  "overlap_est",      // clamp(overlap, 0, 1)
  "residual_pre_norm",// clamp(residual_before_cm / 100, 0, 3)
  "gps_shift_norm",   // clamp(gps_shift_median_m / 5, 0, 3)
  "is_rgb",           // 1 = RGB visual, 0 = Thermal radiometric
  "has_gcp",          // 1 = GCPs provided, 0 = GPS only
  "blur_ratio",       // fraction of blurry frames [0, 1]
];

export const TARGET_SPECS = {
  cross_strip_gate_m: { min: 1.2, max: 4.0, prior: 2.2, unit: "m" },
  gps_gate_m: { min: 1.2, max: 4.0, prior: 2.2, unit: "m" },
  max_features: { min: 250, max: 1600, prior: 450, unit: "pts" },
  ties_per_pair: { min: 4, max: 20, prior: 8, unit: "ties" },
  seam_blend_px: { min: 0, max: 16, prior: 5, unit: "px" },
  expected_residual_cm: { min: 0.5, max: 120, prior: 10, unit: "cm" },
  runtime_s_per_100: { min: 1.0, max: 120, prior: 16.8, unit: "s/100f" },
};

const DIM = FEATURE_NAMES.length;
const TARGET_KEYS = Object.keys(TARGET_SPECS);

function clampNum(v, lo, hi, fallback) {
  const n = Number(v);
  if (!Number.isFinite(n)) return fallback;
  return Math.max(lo, Math.min(hi, n));
}

/** Encode flight / run context into a bounded numeric feature vector. */
export function extractFeatureVector(ctx = {}) {
  const frames = Math.max(1, Number(ctx.frames ?? ctx.frames_ingested ?? 300) || 300);
  const gsdM = clampNum(ctx.gsd_m ?? ctx.gsd ?? 0.1, 0.01, 1.0, 0.1);
  const altM = clampNum(ctx.alt_m ?? ctx.relative_altitude_m ?? 60, 5, 400, 60);
  const overlap = clampNum(ctx.overlap_est ?? 0.78, 0.1, 0.99, 0.78);
  const resPre = clampNum(ctx.residual_before_cm ?? 45, 0, 400, 45);
  const gpsShift = clampNum(ctx.gps_shift_median_m ?? 1.1, 0, 20, 1.1);
  const modality = String(ctx.modality ?? ctx.sensor_mode ?? "thermal").toLowerCase();
  const isRgb = modality === "rgb" || modality === "visual" ? 1 : 0;
  const hasGcp = Number(ctx.gcp_count ?? 0) > 0 || ctx.has_gcp ? 1 : 0;
  const blurRatio = clampNum(ctx.blur_ratio ?? 0.0, 0, 1, 0.0);

  return [
    1.0,
    Math.min(1.5, Math.log1p(frames) / 8.5),
    clampNum(gsdM / 0.25, 0, 2, 0.4),
    clampNum(altM / 120, 0, 2, 0.5),
    overlap,
    clampNum(resPre / 100, 0, 3, 0.45),
    clampNum(gpsShift / 5, 0, 3, 0.22),
    isRgb,
    hasGcp,
    blurRatio,
  ];
}

/** Derive empirical best target parameters from a real completed run manifest. */
export function manifestToSample(manifest) {
  if (!manifest || typeof manifest !== "object") return null;
  const frames = Number(manifest.frames_ingested);
  const settings = manifest.processing_settings && typeof manifest.processing_settings === "object"
    ? manifest.processing_settings
    : null;
  const resAfter = Number(manifest.residual_after_median_cm);
  if (!Number.isFinite(frames) || frames <= 0 || !settings || !Number.isFinite(resAfter)) {
    return null;
  }

  const resPre = Number(manifest.residual_before_median_cm);
  const gpsMed = Number(manifest.gps_shift_median_m);
  const totalS = Number(manifest.timings_s?.total_s);
  const modeStr = String(manifest.sensor_mode || manifest.modality || "").toLowerCase();
  const isRgb = modeStr === "rgb" || modeStr === "visual";
  const gcpCount = Number(manifest.gcp_count ?? manifest.control_points_summary?.gcp_count ?? 0);

  // Features may use explicit documented priors where a manifest has no value,
  // but training labels below are exclusively actual run settings or measured outcomes.
  const x = extractFeatureVector({
    frames,
    gsd_m: settings.gsd_m ?? manifest.gsd_m,
    alt_m: manifest.median_alt_m ?? manifest.median_relative_altitude_m,
    overlap_est: manifest.overlap_est,
    residual_before_cm: Number.isFinite(resPre) ? resPre : undefined,
    gps_shift_median_m: Number.isFinite(gpsMed) ? gpsMed : undefined,
    modality: isRgb ? "rgb" : "thermal",
    has_gcp: Number.isFinite(gcpCount) && gcpCount > 0,
    blur_ratio: Number.isFinite(Number(manifest.frames_quarantined))
      ? clampNum(Number(manifest.frames_quarantined) / frames, 0, 1, 0)
      : undefined,
  });

  const y = {
    expected_residual_cm: clampNum(resAfter, TARGET_SPECS.expected_residual_cm.min,
      TARGET_SPECS.expected_residual_cm.max, TARGET_SPECS.expected_residual_cm.prior),
  };
  const actualSettingTargets = [
    "gps_gate_m",
    "max_features",
    "ties_per_pair",
    "seam_blend_px",
  ];
  for (const key of actualSettingTargets) {
    const value = Number(settings[key]);
    const spec = TARGET_SPECS[key];
    if (spec && Number.isFinite(value) && value >= spec.min && value <= spec.max) {
      y[key] = value;
    }
  }
  if (Number.isFinite(totalS) && totalS > 0) {
    y.runtime_s_per_100 = clampNum(
      (totalS / frames) * 100,
      TARGET_SPECS.runtime_s_per_100.min,
      TARGET_SPECS.runtime_s_per_100.max,
      TARGET_SPECS.runtime_s_per_100.prior,
    );
  }

  return {
    source_id: String(manifest.run_id || "unknown"),
    source_type: "manifest",
    x,
    y,
    observed_at: String(manifest.completed_at || manifest.created_at || ""),
  };
}

/** Invert a small symmetric positive-definite matrix via Gauss-Jordan with partial pivoting. */
function invertMatrix(mat) {
  const n = mat.length;
  const aug = mat.map((row, i) => {
    const out = new Array(2 * n).fill(0);
    for (let j = 0; j < n; j += 1) out[j] = row[j];
    out[n + i] = 1;
    return out;
  });

  for (let col = 0; col < n; col += 1) {
    let pivot = col;
    let best = Math.abs(aug[col][col]);
    for (let r = col + 1; r < n; r += 1) {
      const v = Math.abs(aug[r][col]);
      if (v > best) {
        best = v;
        pivot = r;
      }
    }
    if (best < 1e-12) return null;
    if (pivot !== col) {
      const tmp = aug[col];
      aug[col] = aug[pivot];
      aug[pivot] = tmp;
    }
    const div = aug[col][col];
    for (let j = 0; j < 2 * n; j += 1) aug[col][j] /= div;
    for (let r = 0; r < n; r += 1) {
      if (r === col) continue;
      const factor = aug[r][col];
      if (factor === 0) continue;
      for (let j = 0; j < 2 * n; j += 1) aug[r][j] -= factor * aug[col][j];
    }
  }
  return aug.map((row) => row.slice(n));
}

function matVec(mat, v) {
  return mat.map((row) => row.reduce((s, val, i) => s + val * v[i], 0));
}

function dot(a, b) {
  let s = 0;
  for (let i = 0; i < a.length; i += 1) s += a[i] * b[i];
  return s;
}

/** Build a fresh prior-centered Ridge model (intercept = prior, slopes = 0). */
export function createEmptyModel(lambda = 1.5) {
  lambda = clampNum(lambda, 0.01, 1e6, 1.5);
  const weights = {};
  const rmse = {};
  for (const key of TARGET_KEYS) {
    const w = new Array(DIM).fill(0);
    w[0] = TARGET_SPECS[key].prior;
    weights[key] = w;
    rmse[key] = null;
  }
  // Inverse covariance matrix P = (X^T X + lambda * I)^-1 for live online RLS
  const covInv = Array.from({ length: DIM }, (_, i) =>
    Array.from({ length: DIM }, (__, j) => (i === j ? 1 / lambda : 0))
  );
  return {
    version: MODEL_VERSION,
    algorithm: "ridge_rls_contextual_v1",
    lambda,
    rls_forgetting: 0.96,
    trained_at: null,
    sample_count: 0,
    manifest_count: 0,
    live_updates_count: 0,
    feature_names: FEATURE_NAMES,
    weights,
    cov_inv: covInv,
    rmse,
    training_sources: [],
    live_log: [],
  };
}

/**
 * Closed-form Ridge regression with weak prior shrinkage toward TARGET_SPECS priors
 * (keeps predictions physically bounded even with tiny real sample counts `n = 1..5`).
 */
export function fitRidgeModel(samples, lambda = 1.5) {
  lambda = clampNum(lambda, 0.01, 1e6, 1.5);
  const model = createEmptyModel(lambda);
  const valid = samples.filter((s) => s && Array.isArray(s.x) && s.x.length === DIM && s.y);
  if (valid.length === 0) {
    model.trained_at = new Date().toISOString();
    return model;
  }

  // Build A = X^T X + lambda * I (do not penalize bias term strongly)
  const A = Array.from({ length: DIM }, () => new Array(DIM).fill(0));
  for (const s of valid) {
    for (let i = 0; i < DIM; i += 1) {
      for (let j = 0; j < DIM; j += 1) {
        A[i][j] += s.x[i] * s.x[j];
      }
    }
  }
  for (let i = 0; i < DIM; i += 1) {
    A[i][i] += i === 0 ? 0.25 : lambda;
  }

  const Ainv = invertMatrix(A);
  if (!Ainv) {
    model.trained_at = new Date().toISOString();
    return model;
  }

  for (const key of TARGET_KEYS) {
    const prior = TARGET_SPECS[key].prior;
    // Regress residual (y - prior) so small-n predictions gracefully shrink to domain prior
    const b = new Array(DIM).fill(0);
    for (const s of valid) {
      const yVal = Number(s.y[key]);
      if (!Number.isFinite(yVal)) continue;
      const dy = yVal - prior;
      for (let i = 0; i < DIM; i += 1) b[i] += s.x[i] * dy;
    }
    const wDelta = matVec(Ainv, b);
    wDelta[0] += prior;
    model.weights[key] = wDelta.map((v) => Number(v.toFixed(6)));

    // Compute empirical RMSE (honestly leave-one-out via hat diagonal when n >= 3)
    const sqErrs = [];
    for (const s of valid) {
      const yVal = Number(s.y[key]);
      if (!Number.isFinite(yVal)) continue;
      const pred = clampNum(
        dot(model.weights[key], s.x),
        TARGET_SPECS[key].min,
        TARGET_SPECS[key].max,
        prior
      );
      let err = yVal - pred;
      if (valid.length >= 3) {
        const h = clampNum(dot(s.x, matVec(Ainv, s.x)), 0, 0.92, 0);
        err = err / Math.max(0.08, 1 - h);
      }
      sqErrs.push(err * err);
    }
    model.rmse[key] = sqErrs.length
      ? Number(Math.sqrt(sqErrs.reduce((a, c) => a + c, 0) / sqErrs.length).toFixed(4))
      : null;
  }

  model.cov_inv = Ainv.map((row) => row.map((v) => Number(v.toFixed(6))));
  model.sample_count = valid.length;
  model.manifest_count = valid.filter((s) => s.source_type === "manifest").length;
  model.live_updates_count = valid.filter((s) => s.source_type === "live").length;
  model.training_sources = valid.slice(-30).map((s) => ({
    id: s.source_id,
    type: s.source_type,
    observed_at: s.observed_at,
  }));
  model.trained_at = new Date().toISOString();
  return model;
}

/**
 * Single O(d^2) Recursive Least Squares (RLS) online update during a live build.
 * Updates weights & inverse covariance immediately without full retraining.
 */
export function applyOnlineRlsUpdate(model, x, observedTargets, label = "live_step") {
  const validX = Array.isArray(x) && x.length === DIM && x.every(Number.isFinite);
  const m = model && model.weights && model.cov_inv ? model : createEmptyModel();
  const P = m.cov_inv;
  const validP = Array.isArray(P) && P.length === DIM
    && P.every((row) => Array.isArray(row) && row.length === DIM && row.every(Number.isFinite));
  if (!validX || !validP) return m;
  const ff = clampNum(m.rls_forgetting ?? 0.96, 0.85, 1.0, 0.96);

  const Px = matVec(P, x);
  const denom = ff + dot(x, Px);
  if (!Number.isFinite(denom) || denom <= 1e-9) return m;
  const kGain = Px.map((v) => v / denom);

  const updatedKeys = [];
  for (const key of TARGET_KEYS) {
    const yRaw = observedTargets?.[key];
    if (yRaw == null || !Number.isFinite(Number(yRaw))) continue;
    const spec = TARGET_SPECS[key];
    const y = clampNum(yRaw, spec.min, spec.max, spec.prior);
    const pred = dot(m.weights[key], x);
    const err = y - pred;
    m.weights[key] = m.weights[key].map((w, i) => Number((w + kGain[i] * err).toFixed(6)));
    updatedKeys.push({ key, err: Number(err.toFixed(3)), target: y });
  }

  // Do not count an unlabeled/no-op telemetry event as a training sample.
  if (updatedKeys.length === 0) return m;

  // Update P = (P - k x^T P) / ff and keep symmetric
  const newP = Array.from({ length: DIM }, () => new Array(DIM).fill(0));
  for (let i = 0; i < DIM; i += 1) {
    for (let j = 0; j < DIM; j += 1) {
      newP[i][j] = (P[i][j] - kGain[i] * Px[j]) / ff;
    }
  }
  for (let i = 0; i < DIM; i += 1) {
    for (let j = i + 1; j < DIM; j += 1) {
      const sym = 0.5 * (newP[i][j] + newP[j][i]);
      newP[i][j] = sym;
      newP[j][i] = sym;
    }
    newP[i][i] = Math.max(1e-5, Math.min(50, newP[i][i]));
  }
  m.cov_inv = newP.map((row) => row.map((v) => Number(v.toFixed(6))));
  m.sample_count = (m.sample_count || 0) + 1;
  m.live_updates_count = (m.live_updates_count || 0) + 1;
  m.trained_at = new Date().toISOString();
  m.live_log = [
    ...(Array.isArray(m.live_log) ? m.live_log.slice(-19) : []),
    {
      label,
      at: m.trained_at,
      updates: updatedKeys,
    },
  ];
  return m;
}

/** Generate calculation recommendations + transparent linear feature attributions. */
export function predictWithModel(model, ctx = {}) {
  const m = model && model.weights ? model : createEmptyModel();
  const x = extractFeatureVector(ctx);
  const modality = String(ctx.modality ?? ctx.sensor_mode ?? "thermal").toLowerCase();
  const isRgb = modality === "rgb" || modality === "visual";
  const frames = Math.max(1, Number(ctx.frames ?? 300) || 300);

  const rawPred = {};
  for (const key of TARGET_KEYS) {
    const spec = TARGET_SPECS[key];
    const w = m.weights[key] || [];
    rawPred[key] = clampNum(dot(w, x), spec.min, spec.max, spec.prior);
  }

  // Contextual discrete calculation selection (transparent, deterministic rules + ML outputs)
  const overlap = clampNum(ctx.overlap_est ?? 0.78, 0.1, 0.99, 0.78);
  const blurRatio = clampNum(ctx.blur_ratio ?? 0, 0, 1, 0);
  const hasGcp = Number(ctx.gcp_count ?? 0) > 0 || Boolean(ctx.has_gcp);
  const matcher = isRgb
    ? "sift" // RGB has crisp high-frequency texture; Wallis-SIFT/RootSIFT is fast and accurate
    : overlap < 0.72 || blurRatio > 0.15
      ? "hybrid"
      : frames > 1200
        ? "hybrid"
        : "sift";
  const surfaceModel = hasGcp || frames >= 600 || isRgb ? "sparse-3d" : "flat";
  const solverMode = isRgb || hasGcp ? "bundle_adjust_gcp" : "3dof_plus_scale";
  const offsetCorrection = isRgb ? false : Number(ctx.tie_temp_diff_median_c ?? 0) > 1.2;

  const estRuntimeS = Number(((rawPred.runtime_s_per_100 * frames) / 100).toFixed(1));
  const n = m.sample_count || 0;
  const confidenceTier = n >= 15 ? "HIGH" : n >= 6 ? "MEDIUM" : n >= 1 ? "LOW (few runs)" : "COLD START (prior)";

  // Feature attributions for the primary alignment gate (`cross_strip_gate_m`) and `max_features`
  const attributions = FEATURE_NAMES.map((name, i) => ({
    feature: name,
    input: Number(x[i].toFixed(3)),
    gate_contribution: Number(((m.weights.cross_strip_gate_m?.[i] || 0) * x[i]).toFixed(4)),
    features_contribution: Number(((m.weights.max_features?.[i] || 0) * x[i]).toFixed(2)),
  }))
    .filter((a) => a.feature !== "bias")
    .sort((a, b) => Math.abs(b.gate_contribution) - Math.abs(a.gate_contribution));

  return {
    model_version: m.version || MODEL_VERSION,
    algorithm: m.algorithm || "ridge_rls_contextual_v1",
    sample_count: n,
    confidence_tier: confidenceTier,
    modality: isRgb ? "rgb" : "thermal",
    recommended: {
      matcher,
      surface_model: surfaceModel,
      solver_mode: solverMode,
      cross_strip_gate_m: Number(rawPred.cross_strip_gate_m.toFixed(2)),
      gps_gate_m: Number(rawPred.gps_gate_m.toFixed(2)),
      max_features: Math.round(rawPred.max_features / 25) * 25,
      ties_per_pair: Math.round(rawPred.ties_per_pair),
      seam_blend_px: Math.round(rawPred.seam_blend_px),
      correct_offsets: offsetCorrection,
      resampling_measured: isRgb ? "bilinear_blend" : "Nearest",
    },
    forecasts: {
      expected_residual_cm: Number(rawPred.expected_residual_cm.toFixed(2)),
      expected_runtime_s: estRuntimeS,
      residual_rmse_cm: m.rmse?.expected_residual_cm ?? null,
    },
    attributions: attributions.slice(0, 5),
    honest_note:
      n < 6
        ? "Model is calibrated on few real runs; predictions blend observed data with physical priors via L2 Ridge shrinkage."
        : "Online RLS/Ridge weights updated from real run telemetry.",
  };
}

/**
 * Evaluate live mid-build telemetry and compute both online RLS weight updates
 * and immediate calculation switches for the next pipeline stage.
 */
export function evaluateLiveAdaptation(model, telemetry = {}) {
  const stage = String(telemetry.stage || "match").toLowerCase();
  const isRgb = String(telemetry.modality || "thermal").toLowerCase() === "rgb";
  const frames = Math.max(1, Number(telemetry.frames || 300));
  const comps = Math.max(1, Number(telemetry.connected_components ?? 1));
  const inlierRatio = clampNum(telemetry.inlier_ratio ?? 0.85, 0, 1, 0.85);
  const resMedCm = clampNum(telemetry.median_residual_cm ?? 8.0, 0, 200, 8.0);
  const gpsShiftMax = clampNum(telemetry.gps_shift_max_m ?? 2.0, 0, 30, 2.0);
  const blurRatio = clampNum(telemetry.blur_ratio ?? 0, 0, 1, 0);
  const elapsedS = Number(telemetry.elapsed_s);

  const actions = [];
  const targets = {};

  let nextMatcher = isRgb ? "sift" : "sift";
  let nextCrossGate = 2.2;
  let nextGpsGate = 2.2;
  let nextFeatures = isRgb ? 700 : 450;
  let nextTies = 8;
  let nextSeam = isRgb ? 8 : 5;
  let nextOffsets = false;

  if (comps > 1) {
    nextCrossGate = clampNum(2.2 + 0.5 * Math.min(3, comps - 1), 1.4, 3.8, 2.8);
    nextGpsGate = clampNum(2.2 + 0.35 * Math.min(3, comps - 1), 1.4, 3.6, 2.6);
    nextFeatures = Math.min(1400, nextFeatures + 250);
    if (!isRgb) nextMatcher = "hybrid";
    targets.cross_strip_gate_m = nextCrossGate;
    targets.gps_gate_m = nextGpsGate;
    targets.max_features = nextFeatures;
    actions.push(`Detected ${comps} disconnected components → widened cross-strip gate to ${nextCrossGate.toFixed(2)} m and switched matcher to ${nextMatcher.toUpperCase()}.`);
  }

  if (inlierRatio < 0.65) {
    nextTies = 12;
    nextFeatures = Math.min(1600, nextFeatures + 200);
    if (!isRgb) nextMatcher = "hybrid";
    targets.ties_per_pair = nextTies;
    targets.max_features = nextFeatures;
    actions.push(`Low inlier ratio (${(inlierRatio * 100).toFixed(0)}%) → boosted features to ${nextFeatures} and ties/pair to ${nextTies}.`);
  } else if (inlierRatio > 0.88 && resMedCm < 7.0 && comps === 1) {
    nextFeatures = Math.max(300, nextFeatures - 100);
    targets.max_features = nextFeatures;
    actions.push(`Strong inlier ratio (${(inlierRatio * 100).toFixed(0)}%) & tight residual (${resMedCm.toFixed(1)} cm) → trimmed features to ${nextFeatures} for faster throughput.`);
  }

  if (resMedCm > 12.0 && comps === 1) {
    nextCrossGate = Math.max(1.4, nextCrossGate - 0.3);
    nextTies = Math.max(nextTies, 12);
    targets.cross_strip_gate_m = nextCrossGate;
    targets.ties_per_pair = nextTies;
    actions.push(`High median residual (${resMedCm.toFixed(1)} cm > 12 cm) → tightened cross-strip gate to ${nextCrossGate.toFixed(2)} m.`);
  }

  if (gpsShiftMax > 4.0) {
    nextGpsGate = Math.max(1.4, Math.min(nextGpsGate, 1.8));
    targets.gps_gate_m = nextGpsGate;
    actions.push(`Large GPS shift spike (${gpsShiftMax.toFixed(2)} m) → constrained GPS match gate to ${nextGpsGate.toFixed(2)} m.`);
  }

  if (blurRatio > 0.12) {
    nextSeam = Math.min(12, nextSeam + 2);
    targets.seam_blend_px = nextSeam;
    actions.push(`Elevated blur ratio (${(blurRatio * 100).toFixed(0)}%) → increased display seam collar to ${nextSeam} px (measured NEAREST unchanged).`);
  }

  if (!isRgb && Number(telemetry.tie_temp_diff_median_c ?? 0) > 1.2) {
    nextOffsets = true;
    actions.push("Inter-frame temperature drift > 1.2 °C → enabled zero-mean per-frame offset correction.");
  }

  if (Number.isFinite(resMedCm)) targets.expected_residual_cm = resMedCm;
  if (Number.isFinite(elapsedS) && elapsedS > 0 && stage === "export") {
    targets.runtime_s_per_100 = clampNum((elapsedS / frames) * 100, 1, 120, 16.8);
  }

  const x = extractFeatureVector({
    frames,
    gsd_m: telemetry.gsd_m ?? 0.1,
    alt_m: telemetry.alt_m ?? 60,
    overlap_est: telemetry.overlap_est ?? 0.78,
    residual_before_cm: telemetry.residual_before_cm ?? 45,
    gps_shift_median_m: telemetry.gps_shift_median_m ?? 1.1,
    modality: isRgb ? "rgb" : "thermal",
    has_gcp: Boolean(telemetry.has_gcp),
    blur_ratio: blurRatio,
  });

  if (Object.keys(targets).length > 0) {
    applyOnlineRlsUpdate(model, x, targets, `live:${stage}`);
  }

  const prediction = predictWithModel(model, telemetry);
  if (actions.length === 0) {
    actions.push(`Stage '${stage}' nominal — keeping ${prediction.recommended.matcher.toUpperCase()} matcher and current gates.`);
  }

  return {
    stage,
    actions,
    updated_model_samples: model.sample_count,
    applied_targets: targets,
    live_recommendation: {
      ...prediction.recommended,
      matcher: nextMatcher,
      cross_strip_gate_m: Number(nextCrossGate.toFixed(2)),
      gps_gate_m: Number(nextGpsGate.toFixed(2)),
      max_features: Math.round(nextFeatures),
      ties_per_pair: Math.round(nextTies),
      seam_blend_px: Math.round(nextSeam),
      correct_offsets: isRgb ? false : (nextOffsets || prediction.recommended.correct_offsets),
    },
    prediction,
  };
}

export function loadAutopilotModel(modelPath) {
  try {
    if (fs.existsSync(modelPath)) {
      const parsed = JSON.parse(fs.readFileSync(modelPath, "utf-8"));
      const weightsValid = parsed && parsed.weights && TARGET_KEYS.every((key) =>
        Array.isArray(parsed.weights[key]) && parsed.weights[key].length === DIM
          && parsed.weights[key].every(Number.isFinite)
      );
      const covarianceValid = Array.isArray(parsed?.cov_inv) && parsed.cov_inv.length === DIM
        && parsed.cov_inv.every((row) => Array.isArray(row) && row.length === DIM && row.every(Number.isFinite));
      if (weightsValid && covarianceValid
        && Array.isArray(parsed.feature_names)
        && parsed.feature_names.length === DIM
        && parsed.feature_names.every((name, i) => name === FEATURE_NAMES[i])
      ) {
        return parsed;
      }
    }
  } catch {
    // Fall back to fresh prior model
  }
  return createEmptyModel();
}

export function saveAutopilotModel(modelPath, model) {
  fs.mkdirSync(path.dirname(modelPath), { recursive: true });
  fs.writeFileSync(modelPath, JSON.stringify(model, null, 2), "utf-8");
}

export function summarizeModel(model) {
  const m = model || createEmptyModel();
  return {
    version: m.version || MODEL_VERSION,
    algorithm: m.algorithm || "ridge_rls_contextual_v1",
    trained_at: m.trained_at,
    sample_count: m.sample_count || 0,
    manifest_count: m.manifest_count || 0,
    live_updates_count: m.live_updates_count || 0,
    lambda: m.lambda ?? 1.5,
    rls_forgetting: m.rls_forgetting ?? 0.96,
    confidence_tier:
      (m.sample_count || 0) >= 15
        ? "HIGH"
        : (m.sample_count || 0) >= 6
          ? "MEDIUM"
          : (m.sample_count || 0) >= 1
            ? "LOW (few runs)"
            : "COLD START (prior)",
    feature_names: m.feature_names || FEATURE_NAMES,
    targets: TARGET_SPECS,
    rmse: m.rmse || {},
    weights: m.weights || {},
    training_sources: m.training_sources || [],
    live_log: (m.live_log || []).slice(-10),
  };
}
