const API_TOKEN = (document.querySelector('meta[name="heliomap-token"]') || {}).content || "";
const authHeaders = () => (API_TOKEN ? { "X-HelioMap-Token": API_TOKEN } : {});
const withToken = (url) => (API_TOKEN ? `${url}${url.includes("?") ? "&" : "?"}token=${encodeURIComponent(API_TOKEN)}` : url);

let appState = null;
let activeView = "measured";
let activeTab = "overview";
let heroLayer = "split";
let resMode = "all";
let sensorFilter = "all";
let activeSensorMode = "auto";
let pollTimer = null;
let lastPreviewKey = "";
let runSearchQuery = "";
let latestAutoMeta = null;
let glareManualOverride = false;
let autoDetectBooted = false;

// Pan / zoom state for the interactive thermal canvas
let scale = 1;
let panX = 0;
let panY = 0;
let dragging = false;
let dragStartX = 0;
let dragStartY = 0;

// Cached elements
const runSelect = document.getElementById("run-select");
const runList = document.getElementById("run-list");
const runSearch = document.getElementById("run-search");
const datasetSelect = document.getElementById("dataset-select");
const blendBtn = document.getElementById("blend-btn");
const zoomBtn = document.getElementById("zoom-btn");
const previewImg = document.getElementById("preview-img");
const previewEmpty = document.getElementById("preview-empty");
const viewerTitle = document.getElementById("viewer-title");
const viewerMeta = document.getElementById("viewer-meta");
const fileChips = document.getElementById("file-chips");
const jobProgress = document.getElementById("job-progress");
const jobStage = document.getElementById("job-stage");
const jobPct = document.getElementById("job-pct");
const jobStatus = document.getElementById("job-status");
const viewport = document.getElementById("canvas-viewport");
const canvasInner = document.getElementById("canvas-inner");
const zoomReadout = document.getElementById("zoom-readout");
const cursorHud = document.getElementById("cursor-hud");
const themeToggle = document.getElementById("theme-toggle");

// --- Navigation Tabs ---
function setAppTab(tab, updateHash = true) {
  const valid = ["overview", "runs", "upload", "calibration", "tools", "sensors"];
  activeTab = valid.includes(tab) ? tab : "overview";
  document.body.dataset.appTab = activeTab;
  if (updateHash && location.hash !== `#${activeTab}`) {
    history.replaceState(null, "", `#${activeTab}`);
  }
  for (const btn of document.querySelectorAll(".nav-tab")) {
    const isActive = btn.dataset.tab === activeTab;
    btn.classList.toggle("active", isActive);
    btn.setAttribute("aria-selected", String(isActive));
  }
  for (const section of document.querySelectorAll(".tab-view")) {
    section.hidden = section.id !== `view-${activeTab}`;
  }
  if (activeTab === "calibration") {
    loadCalibrationView(false);
    if (typeof loadAutopilotView === "function") loadAutopilotView();
  }
  if (activeTab === "upload") {
    requestAnimationFrame(() => {
      if (activeTab === "upload" && typeof scheduleMapDraw === "function") scheduleMapDraw();
    });
  }
  if (activeTab === "tools") {
    loadSettingsAndApis();
    runSolarGlare();
  }
}

for (const btn of document.querySelectorAll(".nav-tab")) {
  btn.addEventListener("click", () => setAppTab(btn.dataset.tab));
}
document.getElementById("brand-link").addEventListener("click", (e) => {
  e.preventDefault();
  setAppTab("overview");
});

// Light-dismiss fallback for browsers without native <dialog closedby="any">
if (typeof HTMLDialogElement !== "undefined" && !("closedBy" in HTMLDialogElement.prototype)) {
  const outside = (e, d) => {
    const r = d.getBoundingClientRect();
    return e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom;
  };
  for (const d of document.querySelectorAll('dialog[closedby="any"]')) {
    let pressedOutside = false;
    d.addEventListener("pointerdown", (e) => { pressedOutside = outside(e, d); });
    d.addEventListener("pointerup", (e) => { if (pressedOutside && outside(e, d)) d.close(); });
  }
}

// --- Pan / Zoom Thermal Canvas (rAF-throttled for 60/120fps) ---
let transformRaf = 0;
let cursorRaf = 0;
let pendingCursor = null;

function applyTransform() {
  if (transformRaf) return;
  transformRaf = requestAnimationFrame(() => {
    transformRaf = 0;
    canvasInner.style.transform = `translate3d(${panX}px, ${panY}px, 0) scale(${scale})`;
    zoomReadout.textContent = `${Math.round(scale * 100)}%`;
  });
}

function resetView() {
  scale = 1;
  panX = 0;
  panY = 0;
  applyTransform();
}

function zoomBy(factor) {
  scale = Math.min(8, Math.max(0.5, scale * factor));
  applyTransform();
}

viewport.addEventListener("wheel", (e) => {
  e.preventDefault();
  zoomBy(e.deltaY < 0 ? 1.18 : 1 / 1.18);
}, { passive: false });

viewport.addEventListener("dblclick", (e) => {
  if (e.target.closest(".canvas-hud") || e.target.closest(".legend-hud")) return;
  resetView();
});

viewport.addEventListener("pointerdown", (e) => {
  if (e.target.closest(".canvas-hud") || e.target.closest(".legend-hud")) return;
  dragging = true;
  dragStartX = e.clientX - panX;
  dragStartY = e.clientY - panY;
  viewport.classList.add("dragging");
  viewport.setPointerCapture(e.pointerId);
});

viewport.addEventListener("pointermove", (e) => {
  pendingCursor = { x: e.clientX, y: e.clientY };
  if (!cursorRaf) {
    cursorRaf = requestAnimationFrame(() => {
      cursorRaf = 0;
      if (!pendingCursor) return;
      const rect = previewImg.getBoundingClientRect();
      if (!previewImg.hidden && previewImg.naturalWidth && rect.width > 0 && rect.height > 0) {
        const u = Math.round(((pendingCursor.x - rect.left) / rect.width) * previewImg.naturalWidth);
        const v = Math.round(((pendingCursor.y - rect.top) / rect.height) * previewImg.naturalHeight);
        cursorHud.textContent = u >= 0 && v >= 0 && u < previewImg.naturalWidth && v < previewImg.naturalHeight
          ? `px: (${u}, ${v}) · ${previewImg.naturalWidth}×${previewImg.naturalHeight}`
          : "px: —";
      }
    });
  }
  if (!dragging) return;
  panX = e.clientX - dragStartX;
  panY = e.clientY - dragStartY;
  applyTransform();
});

const stopDrag = () => {
  dragging = false;
  viewport.classList.remove("dragging");
};
viewport.addEventListener("pointerup", stopDrag);
viewport.addEventListener("pointercancel", stopDrag);
viewport.addEventListener("pointerleave", () => {
  if (!dragging) cursorHud.textContent = "px: —";
});

previewImg.addEventListener("error", () => {
  previewImg.hidden = true;
  previewEmpty.hidden = false;
});

document.getElementById("zoom-in-btn").addEventListener("click", () => zoomBy(1.25));
document.getElementById("zoom-out-btn").addEventListener("click", () => zoomBy(0.8));
document.getElementById("fit-btn").addEventListener("click", resetView);
document.getElementById("one-to-one-btn").addEventListener("click", () => {
  scale = 2;
  panX = 0;
  panY = 0;
  applyTransform();
});

// Dual-theme switch with persisted preference
const savedTheme = (() => {
  try { return localStorage.getItem("heliomap-theme"); } catch { return null; }
})();
if (savedTheme === "light" || savedTheme === "dark") {
  document.documentElement.setAttribute("data-theme", savedTheme);
  themeToggle.textContent = savedTheme === "dark" ? "Light" : "Dark";
}
themeToggle.addEventListener("click", () => {
  const root = document.documentElement;
  const next = root.getAttribute("data-theme") === "dark" ? "light" : "dark";
  root.setAttribute("data-theme", next);
  themeToggle.textContent = next === "dark" ? "Light" : "Dark";
  try { localStorage.setItem("heliomap-theme", next); } catch { /* ignore */ }
});

// Keyboard shortcuts on Runs view
document.addEventListener("keydown", (e) => {
  if (activeTab !== "runs") return;
  if (e.target.matches("input, select, textarea")) return;
  if (e.key === "1") switchView("measured");
  if (e.key === "2" && !blendBtn.disabled) switchView("blend");
  if (e.key === "3" && !zoomBtn.disabled) switchView("zoom");
  if (e.key.toLowerCase() === "f") resetView();
  if (e.key === "+" || e.key === "=") zoomBy(1.2);
  if (e.key === "-") zoomBy(0.8);
});

function switchView(view) {
  activeView = view;
  for (const b of document.querySelectorAll("[data-view]")) {
    b.classList.toggle("active", b.dataset.view === view);
  }
  resetView();
  render();
}

for (const btn of document.querySelectorAll("[data-view]")) {
  btn.addEventListener("click", () => switchView(btn.dataset.view));
}

// --- Formatting & Table Helpers ---
function fmtNum(n, digits = null) {
  if (typeof n !== "number" || !Number.isFinite(n)) return "—";
  if (digits !== null) return n.toFixed(digits);
  return n.toLocaleString();
}

function fmtBytes(bytes) {
  if (!Number.isFinite(bytes) || bytes <= 0) return "0 B";
  const units = ["B", "KB", "MB", "GB"];
  let idx = 0;
  let val = bytes;
  while (val >= 1024 && idx < units.length - 1) {
    val /= 1024;
    idx += 1;
  }
  return `${val.toFixed(idx === 0 ? 0 : 1)} ${units[idx]}`;
}

function renderTableRows(tbody, rows, emptyMsg, colCount = 5) {
  tbody.innerHTML = "";
  if (!rows.length) {
    const tr = document.createElement("tr");
    const td = document.createElement("td");
    td.colSpan = colCount;
    td.textContent = emptyMsg;
    td.style.color = "var(--muted)";
    tr.appendChild(td);
    tbody.appendChild(tr);
    return;
  }
  for (const cols of rows) {
    const tr = document.createElement("tr");
    for (const val of cols) {
      const td = document.createElement("td");
      if (val && typeof val === "object" && "nodeType" in val) {
        td.appendChild(val);
      } else if (val && typeof val === "object" && "text" in val) {
        td.textContent = String(val.text);
        if (val.className) td.className = val.className;
      } else {
        td.textContent = String(val ?? "—");
      }
      tr.appendChild(td);
    }
    tbody.appendChild(tr);
  }
}

function gateBadgeSpan(passed) {
  const span = document.createElement("span");
  span.className = passed ? "state-ok" : "state-err";
  span.textContent = passed ? "✓ PASS" : "✕ FAIL";
  return span;
}

function renderTimingsChart(timings) {
  const container = document.getElementById("timings-chart");
  const totalLabel = document.getElementById("timings-total-label");
  container.innerHTML = "";
  if (!timings || typeof timings !== "object") {
    totalLabel.textContent = "—";
    const p = document.createElement("p");
    p.className = "status-text";
    p.textContent = "No stage timing breakdown recorded for this run.";
    container.appendChild(p);
    return;
  }
  const labels = [
    ["metadata_s", "Metadata"],
    ["decode_s", "Decode"],
    ["matching_s", "Matching"],
    ["bundle_adjust_s", "Bundle Adjust"],
    ["render_s", "Render"],
    ["cog_package_s", "COG Package"],
  ];
  const rows = labels
    .filter(([k]) => typeof timings[k] === "number")
    .map(([k, label]) => ({ label, val: timings[k] }));
  const maxVal = Math.max(0.01, ...rows.map((r) => r.val));
  totalLabel.textContent = typeof timings.total_s === "number" ? `Total ${timings.total_s.toFixed(2)} s` : "—";

  for (const r of rows) {
    const row = document.createElement("div");
    row.className = "timing-row";
    row.title = `${r.label}: ${r.val.toFixed(2)} s`;

    const lbl = document.createElement("span");
    lbl.className = "timing-label";
    lbl.textContent = r.label;

    const track = document.createElement("div");
    track.className = "timing-track";
    const fill = document.createElement("div");
    fill.className = "timing-fill";
    fill.style.width = `${Math.max(1.5, (r.val / maxVal) * 100)}%`;
    track.appendChild(fill);

    const val = document.createElement("span");
    val.className = "timing-val";
    val.textContent = `${r.val.toFixed(2)}s`;

    row.append(lbl, track, val);
    container.appendChild(row);
  }
}

function updateStepper(stage, running, hasCompletedRun) {
  const s = (stage || "").toLowerCase();
  const nodes = {
    ingest: document.querySelector('[data-step="ingest"]'),
    align: document.querySelector('[data-step="align"]'),
    cog: document.querySelector('[data-step="cog"]'),
  };
  for (const el of Object.values(nodes)) el.classList.remove("is-active", "is-done");
  if (!running && (s === "done" || (s === "idle" && hasCompletedRun))) {
    for (const el of Object.values(nodes)) el.classList.add("is-done");
  } else if (s.includes("match") || s.includes("bundle") || s.includes("align")) {
    nodes.ingest.classList.add("is-done");
    nodes.align.classList.add("is-active");
  } else if (s.includes("render") || s.includes("validat") || s.includes("warp") || s.includes("cog")) {
    nodes.ingest.classList.add("is-done");
    nodes.align.classList.add("is-done");
    nodes.cog.classList.add("is-active");
  } else if (running) {
    nodes.ingest.classList.add("is-active");
  }
}

// --- Showcase Overview Hydration ---
let heroRunId = "m17_full_2950_v2";
let splitPct = 52;

function setSplitPercent(pct) {
  splitPct = Math.max(4, Math.min(96, Math.round(pct)));
  const stage = document.getElementById("hero-split-stage");
  const handle = document.getElementById("hero-split-handle");
  if (stage) stage.style.setProperty("--split", `${splitPct}%`);
  if (handle) handle.setAttribute("aria-valuenow", String(splitPct));
}

function updateHeroPreview(run) {
  const stage = document.getElementById("hero-split-stage");
  const imgM = document.getElementById("hero-img-measured");
  const imgB = document.getElementById("hero-img-blend");
  if (!stage || !imgM || !imgB || !run) return;

  const mUrl = withToken(`/api/preview/${encodeURIComponent(run.id)}/measured`);
  const bUrl = withToken(`/api/preview/${encodeURIComponent(run.id)}/${run.has_blend ? "blend" : "measured"}`);
  if (imgM.getAttribute("src") !== mUrl) imgM.src = mUrl;
  if (imgB.getAttribute("src") !== bUrl) imgB.src = bUrl;
  stage.dataset.mode = heroLayer;
}

function renderResidualChart(runs) {
  const resChart = document.getElementById("sc-residual-chart");
  if (!resChart) return;
  resChart.innerHTML = "";
  const withRes = runs.filter(
    (r) =>
      r.manifest &&
      typeof r.manifest.residual_before_median_cm === "number" &&
      typeof r.manifest.residual_after_median_cm === "number"
  );
  const maxCm = Math.max(
    75,
    ...withRes.map((r) => Math.max(r.manifest.residual_before_median_cm, r.manifest.residual_after_p99_cm || 0))
  );
  for (const r of withRes) {
    const rm = r.manifest;
    const beforeW = Math.min(100, (rm.residual_before_median_cm / maxCm) * 100);
    const afterW = Math.min(100, (rm.residual_after_median_cm / maxCm) * 100);
    const p90Pos = typeof rm.residual_after_p90_cm === "number" ? Math.min(100, (rm.residual_after_p90_cm / maxCm) * 100) : null;
    const p99Pos = typeof rm.residual_after_p99_cm === "number" ? Math.min(100, (rm.residual_after_p99_cm / maxCm) * 100) : null;
    const reduction = rm.residual_before_median_cm > 0
      ? ((1 - rm.residual_after_median_cm / rm.residual_before_median_cm) * 100).toFixed(1)
      : "0.0";

    const row = document.createElement("div");
    row.className = "res-row";

    const meta = document.createElement("div");
    meta.className = "res-row-meta";
    const title = document.createElement("strong");
    title.className = "mono";
    title.textContent = r.id;
    const sub = document.createElement("span");
    sub.textContent = `${fmtNum(rm.frames_ingested)} frames · EPSG:${rm.epsg || "—"}`;
    meta.append(title, sub);

    const bars = document.createElement("div");
    bars.className = "res-bars";

    if (resMode !== "tail") {
      const groupBefore = document.createElement("div");
      groupBefore.className = "res-track-group";
      const trackBefore = document.createElement("div");
      trackBefore.className = "res-track";
      trackBefore.title = "Telemetry baseline median residual";
      const barBefore = document.createElement("div");
      barBefore.className = "res-bar-before";
      barBefore.style.inlineSize = `${beforeW.toFixed(1)}%`;
      trackBefore.appendChild(barBefore);
      const lblBefore = document.createElement("span");
      lblBefore.className = "res-track-caption mono";
      lblBefore.textContent = `Baseline: ${fmtNum(rm.residual_before_median_cm, 2)} cm`;
      groupBefore.append(trackBefore, lblBefore);
      bars.appendChild(groupBefore);
    }

    const groupAfter = document.createElement("div");
    groupAfter.className = "res-track-group";
    const trackAfter = document.createElement("div");
    trackAfter.className = "res-track";
    const activeW = resMode === "tail" ? (p90Pos ?? afterW) : afterW;
    const barAfter = document.createElement("div");
    barAfter.className = "res-bar-after";
    barAfter.style.inlineSize = `${activeW.toFixed(1)}%`;
    trackAfter.appendChild(barAfter);

    if (resMode !== "median" && p90Pos !== null) {
      const p90 = document.createElement("span");
      p90.className = "res-p90-marker";
      p90.style.insetInlineStart = `${p90Pos.toFixed(1)}%`;
      p90.title = `P90: ${fmtNum(rm.residual_after_p90_cm, 2)} cm`;
      trackAfter.appendChild(p90);
    }
    if (resMode !== "median" && p99Pos !== null) {
      const p99 = document.createElement("span");
      p99.className = "res-p99-marker";
      p99.style.insetInlineStart = `${p99Pos.toFixed(1)}%`;
      p99.title = `P99: ${fmtNum(rm.residual_after_p99_cm, 2)} cm`;
      trackAfter.appendChild(p99);
    }

    const lblAfter = document.createElement("span");
    lblAfter.className = "res-track-caption mono";
    if (resMode === "median") {
      lblAfter.textContent = `Post-BA median: ${fmtNum(rm.residual_after_median_cm, 2)} cm`;
    } else if (resMode === "tail") {
      lblAfter.textContent = `P90: ${fmtNum(rm.residual_after_p90_cm, 2)} cm · P99: ${fmtNum(rm.residual_after_p99_cm, 2)} cm`;
    } else {
      lblAfter.textContent = `Post-BA: ${fmtNum(rm.residual_after_median_cm, 2)} cm med · P90 ${fmtNum(rm.residual_after_p90_cm, 2)} cm · P99 ${fmtNum(rm.residual_after_p99_cm, 2)} cm`;
    }
    groupAfter.append(trackAfter, lblAfter);
    bars.appendChild(groupAfter);

    const delta = document.createElement("div");
    delta.className = "res-delta mono";
    delta.appendChild(document.createTextNode(`−${reduction}%`));
    const small = document.createElement("small");
    small.textContent = "median drop";
    delta.appendChild(small);

    row.append(meta, bars, delta);
    resChart.appendChild(row);
  }
}

function renderShowcase(runs) {
  const featured = runs.find((r) => r.id === "m17_full_2950_v2") || runs.find((r) => r.manifest) || runs[0];
  if (!featured) return;
  heroRunId = featured.id;
  updateHeroPreview(featured);

  const m = featured.manifest || {};
  const st = m.sample_transfer || {};
  const t = m.timings_s || {};

  const elFrames = document.getElementById("sc-frames");
  if (elFrames) {
    elFrames.textContent = fmtNum(m.frames_ingested);
    document.getElementById("sc-frames-sub").textContent = `${fmtNum(m.frames_quarantined ?? 0)} quarantined · ${fmtNum(m.connected_components ?? 1)} component`;
    document.getElementById("sc-residual").innerHTML = "";
    const resNum = document.createTextNode(`${fmtNum(m.residual_after_median_cm, 2)} `);
    const resUnit = document.createElement("small");
    resUnit.textContent = "cm";
    document.getElementById("sc-residual").append(resNum, resUnit);
    if (typeof m.residual_before_median_cm === "number" && m.residual_before_median_cm > 0 && typeof m.residual_after_median_cm === "number") {
      const pct = ((1 - m.residual_after_median_cm / m.residual_before_median_cm) * 100).toFixed(1);
      document.getElementById("sc-residual-sub").textContent = `↓ ${pct}% from ${fmtNum(m.residual_before_median_cm, 2)} cm telemetry`;
    }
    document.getElementById("sc-ties").textContent = fmtNum(m.tie_observations);
    document.getElementById("sc-ties-sub").textContent = `${fmtNum(m.pruned_outlier_ties ?? 0)} outliers pruned`;
    const px = typeof st.measured_valid_pixels === "number" ? `${(st.measured_valid_pixels / 1e6).toFixed(2)}M` : "—";
    document.getElementById("sc-pixels").textContent = px;
    document.getElementById("sc-pixels-sub").textContent = `${(m.resampling_measured || "NEAREST").toUpperCase()} · ${fmtNum(st.continuous_filled_pixels ?? 0)} estimated fill`;
    const foot = document.getElementById("hero-plate-foot");
    if (foot) {
      foot.innerHTML = "";
      for (const txt of [`EPSG:${m.epsg || "—"}`, `${px} measured px`, "Float32 °C · NoData −9999"]) {
        const sp = document.createElement("span");
        sp.textContent = txt;
        foot.appendChild(sp);
      }
    }
  }

  // Stage timing bar & step values
  const ingestS = (Number(t.metadata_s) || 0) + (Number(t.decode_s) || 0);
  const stages = [
    { key: "ingest", val: ingestS },
    { key: "match", val: Number(t.matching_s) || 0 },
    { key: "ba", val: Number(t.bundle_adjust_s) || 0 },
    { key: "render", val: Number(t.render_s) || 0 },
    { key: "cog", val: Number(t.cog_package_s) || 0 },
  ];
  const sumS = stages.reduce((acc, s) => acc + s.val, 0);
  const totalEl = document.getElementById("sc-total-time");
  if (totalEl && Number.isFinite(t.total_s)) totalEl.textContent = `${fmtNum(t.total_s, 2)} s`;
  const barEl = document.getElementById("sc-stage-bar");
  if (barEl && sumS > 0) {
    barEl.innerHTML = "";
    for (const s of stages) {
      const seg = document.createElement("span");
      seg.className = "stage-bar-seg";
      seg.dataset.seg = s.key;
      seg.style.inlineSize = `${Math.max(1.5, (s.val / sumS) * 100).toFixed(2)}%`;
      barEl.appendChild(seg);
      const timeEl = document.querySelector(`[data-stage-time="${s.key}"]`);
      if (timeEl) timeEl.textContent = `${fmtNum(s.val, 2)} s`;
    }
  }

  // Residual reduction proof bars (respects interactive quantile pill filter)
  renderResidualChart(runs);

  // Featured runs gallery cards
  const scRunsCount = document.getElementById("sc-runs-count");
  if (scRunsCount) scRunsCount.textContent = `${runs.length} run${runs.length === 1 ? "" : "s"}`;
  const scList = document.getElementById("sc-featured-runs");
  if (scList) {
    scList.innerHTML = "";
    for (const r of runs) {
      const rm = r.manifest || {};
      const stR = rm.sample_transfer || {};
      const gatesOk = r.quality_gates?.all_passed === true;
      const thumbLayer = r.has_blend ? "blend" : "measured";
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "featured-run-card";
      btn.addEventListener("click", () => {
        selectRun(r.id);
        switchView(r.has_blend ? "blend" : "measured");
        setAppTab("runs");
      });

      const img = document.createElement("img");
      img.className = "featured-run-thumb";
      img.alt = `${r.id} thermal preview`;
      img.loading = "lazy";
      img.src = withToken(`/api/preview/${encodeURIComponent(r.id)}/${thumbLayer}`);
      btn.appendChild(img);

      const body = document.createElement("div");
      body.className = "featured-run-body";
      const top = document.createElement("div");
      top.className = "featured-run-top";
      const name = document.createElement("strong");
      name.className = "mono";
      name.textContent = r.id;
      const state = document.createElement("span");
      state.className = gatesOk ? "pill pill-ok mono" : "pill pill-fail mono";
      state.textContent = gatesOk ? "✓ PASS" : "✕ FAIL";
      top.append(name, state);

      const meta = document.createElement("div");
      meta.className = "featured-run-meta mono";
      meta.textContent = `${fmtNum(rm.frames_ingested)} frames · ${fmtNum(rm.residual_after_median_cm, 2)} cm med · ${fmtNum(stR.measured_valid_pixels)} px`;

      const note = document.createElement("div");
      note.className = "featured-run-note";
      note.textContent = gatesOk
        ? `Production flight · COG externally validated · reproj max err ${fmtNum(stR.reproj_consistency_max_err_c, 2)} °C.`
        : `Flags reproj_consistency_max_err_c (${fmtNum(stR.reproj_consistency_max_err_c, 3)} °C) transparently instead of hiding it.`;

      body.append(top, meta, note);
      btn.appendChild(body);
      scList.appendChild(btn);
    }
  }
}

// --- Data Fetching ---
function syncGlareDatasetSelect(datasets) {
  const sel = document.getElementById("glare-dataset-select");
  if (!sel) return;
  const prev = sel.value;
  sel.innerHTML = "";
  sel.hidden = datasets.length === 0;
  for (const ds of datasets) {
    const opt = document.createElement("option");
    opt.value = ds.id;
    opt.textContent = `${ds.id} (${ds.count})`;
    sel.appendChild(opt);
  }
  if (prev && datasets.some((d) => d.id === prev)) sel.value = prev;
  else if (latestAutoMeta?.dataset_id && datasets.some((d) => d.id === latestAutoMeta.dataset_id)) {
    sel.value = latestAutoMeta.dataset_id;
  } else if (datasets.length) {
    sel.value = datasets[datasets.length - 1].id;
  }
}

async function fetchState() {
  const res = await fetch("/api/state", { headers: authHeaders() });
  if (!res.ok) return;
  appState = await res.json();
  syncGlareDatasetSelect(appState.datasets || []);
  render();
  // Silently inspect the newest uploaded dataset so GPS/time auto-populate with zero clicks
  if (!autoDetectBooted && (appState.datasets || []).length > 0 && !latestAutoMeta) {
    autoDetectBooted = true;
    const newest = appState.datasets[appState.datasets.length - 1];
    detectUploadedCamera(newest.id, true);
  }
}

function selectRun(runId) {
  runSelect.value = runId;
  const calSel = document.getElementById("cal-run-select");
  if (calSel && [...calSel.options].some((o) => o.value === runId)) {
    calSel.value = runId;
  }
  resetView();
  render();
  if (activeTab === "calibration") loadCalibrationView(false);
}

// --- Main Render ---
function render() {
  if (!appState) return;
  renderShowcase(appState.runs || []);

  // Datasets selector
  const prevDs = datasetSelect.value;
  datasetSelect.innerHTML = "";
  const datasets = appState.datasets || [];
  if (!datasets.length) {
    const opt = document.createElement("option");
    opt.value = "";
    opt.textContent = "No uploaded datasets";
    datasetSelect.appendChild(opt);
  } else {
    for (const ds of datasets) {
      const opt = document.createElement("option");
      opt.value = ds.id;
      opt.textContent = ds.label;
      datasetSelect.appendChild(opt);
    }
    if (prevDs && datasets.some((d) => d.id === prevDs)) {
      datasetSelect.value = prevDs;
    }
  }

  // Runs selector (hidden select + visual run-list + calibration select)
  const runs = appState.runs || [];
  const prevRun = runSelect.value;
  runSelect.innerHTML = "";
  const calSel = document.getElementById("cal-run-select");
  const prevCal = calSel.value;
  calSel.innerHTML = "";
  for (const r of runs) {
    const o1 = document.createElement("option");
    o1.value = r.id;
    o1.textContent = r.id;
    runSelect.appendChild(o1);

    const o2 = document.createElement("option");
    o2.value = r.id;
    o2.textContent = r.id;
    calSel.appendChild(o2);
  }
  if (prevRun && runs.some((r) => r.id === prevRun)) runSelect.value = prevRun;
  if (prevCal && runs.some((r) => r.id === prevCal)) calSel.value = prevCal;
  else if (runSelect.value) calSel.value = runSelect.value;

  document.getElementById("runs-count-label").textContent = `${runs.length} run${runs.length === 1 ? "" : "s"}`;
  const restoreInline = document.getElementById("restore-runs-inline-btn");
  if (restoreInline) restoreInline.hidden = runs.length > 0;

  // Render filtered clickable run list
  runList.innerHTML = "";
  const filteredRuns = runs.filter((r) => r.id.toLowerCase().includes(runSearchQuery.toLowerCase()));
  if (!filteredRuns.length) {
    const p = document.createElement("p");
    p.className = "status-text";
    p.textContent = runs.length ? "No runs match filter." : "No completed runs yet.";
    runList.appendChild(p);
  } else {
    for (const r of filteredRuns) {
      const m = r.manifest || {};
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = `run-item${r.id === runSelect.value ? " active" : ""}`;
      btn.setAttribute("role", "option");
      btn.setAttribute("aria-selected", String(r.id === runSelect.value));

      const top = document.createElement("div");
      top.className = "run-item-top";
      const idSpan = document.createElement("span");
      idSpan.className = "run-item-id";
      idSpan.textContent = r.id;
      const badge = document.createElement("span");
      const allPass = r.quality_gates?.passed;
      badge.className = allPass === true ? "state-ok" : allPass === false ? "state-warn" : "meta-text";
      badge.textContent = allPass === true ? "✓ PASS" : allPass === false ? "▲ CHECK" : "—";
      top.append(idSpan, badge);

      const meta = document.createElement("div");
      meta.className = "run-item-meta";
      const parts = [];
      if (typeof m.frames_ingested === "number") parts.push(`${m.frames_ingested.toLocaleString()} fr`);
      if (typeof m.residual_after_median_cm === "number") parts.push(`${m.residual_after_median_cm.toFixed(1)} cm`);
      if (m.epsg) parts.push(`EPSG:${m.epsg}`);
      meta.textContent = parts.join(" · ") || "No manifest";

      btn.append(top, meta);
      btn.addEventListener("click", () => selectRun(r.id));
      runList.appendChild(btn);
    }
  }

  // Active run telemetry & preview
  const run = runs.find((r) => r.id === runSelect.value) || null;
  if (run) {
    const m = run.manifest;
    const st = m?.sample_transfer ?? null;
    const rad = m?.radiometry ?? null;
    const quarCount = typeof m?.frames_quarantined === "number" ? m.frames_quarantined : 0;
    const validCount = st ? st.measured_valid_pixels : (typeof m?.measured_valid_pixels === "number" ? m.measured_valid_pixels : null);

    document.getElementById("kpi-ingested").textContent = fmtNum(m?.frames_ingested);
    document.getElementById("kpi-quarantined-sub").textContent = `${fmtNum(quarCount)} quar.`;
    document.getElementById("kpi-res-med").textContent = fmtNum(m?.residual_after_median_cm, 2);
    document.getElementById("kpi-res-p90").textContent = fmtNum(m?.residual_after_p90_cm, 2);
    document.getElementById("kpi-scale").textContent = fmtNum(m?.global_scale, 4);
    document.getElementById("kpi-epsg").textContent = m?.epsg ? `EPSG:${m.epsg}` : "—";
    document.getElementById("kpi-tie-temp").textContent = fmtNum(rad?.tie_temp_diff_median_c, 2);
    document.getElementById("kpi-valid").textContent = validCount !== null ? fmtNum(validCount) : "—";
    document.getElementById("kpi-resampling").textContent = m?.resampling_measured ? String(m.resampling_measured).toUpperCase() : "NEAREST";
    document.getElementById("kpi-total-time").textContent = fmtNum(m?.timings_s?.total_s, 1);

    document.getElementById("manifest-pre").textContent = m ? JSON.stringify(m, null, 2) : "No manifest found.";

    renderTimingsChart(m?.timings_s ?? null);

    const gates = run.quality_gates;
    const gateEntries = gates ? Object.entries(gates.checks || {}) : [];
    const passedCount = gateEntries.filter(([, v]) => v.passed).length;
    document.getElementById("gates-summary-label").textContent = gateEntries.length
      ? `${passedCount}/${gateEntries.length} passed`
      : "—";
    renderTableRows(
      document.getElementById("run-gates-tbody"),
      gateEntries.map(([k, v]) => [
        { text: k, className: "mono" },
        { text: v.actual ?? "—", className: "mono" },
        { text: v.threshold, className: "mono" },
        gateBadgeSpan(v.passed),
      ]),
      "No quality gates recorded.",
      4
    );

    if (st?.note) {
      document.getElementById("run-caveat").textContent = `${st.note} Temperature accuracy vs. reference targets: ${rad?.temperature_accuracy_verified_vs_reference_targets ? "verified" : "unverified"}.`;
    }

    blendBtn.disabled = !run.has_blend;
    zoomBtn.disabled = !run.has_zoom;
    if ((activeView === "zoom" && !run.has_zoom) || (activeView === "blend" && !run.has_blend)) {
      activeView = "measured";
      for (const b of document.querySelectorAll("[data-view]")) {
        b.classList.toggle("active", b.dataset.view === "measured");
      }
    }

    const showPreview = activeView === "zoom" ? run.has_zoom : (activeView === "blend" ? run.has_blend : run.has_preview);
    if (showPreview) {
      previewImg.hidden = false;
      previewEmpty.hidden = true;
      const key = `${run.id}:${activeView}`;
      if (key !== lastPreviewKey) {
        lastPreviewKey = key;
        previewImg.src = withToken(`/api/preview/${encodeURIComponent(run.id)}/${activeView}`);
        // Warm alternate layer in browser cache for instant 1/2/3 switching
        if (run.has_blend && activeView !== "blend") {
          const pre = new Image();
          pre.src = withToken(`/api/preview/${encodeURIComponent(run.id)}/blend`);
        } else if (run.has_preview && activeView !== "measured") {
          const pre = new Image();
          pre.src = withToken(`/api/preview/${encodeURIComponent(run.id)}/measured`);
        }
      }
      if (activeView === "zoom") {
        viewerTitle.textContent = `${run.id} — Alignment Comparison`;
        viewerMeta.textContent = "Telemetry · Measured · Display Blend";
      } else if (activeView === "blend") {
        viewerTitle.textContent = `${run.id} — Display-Only Seam Blend`;
        viewerMeta.textContent = "Display only · Do not run radiometric stats";
      } else {
        viewerTitle.textContent = `${run.id} — Measured Orthomosaic`;
        viewerMeta.textContent = "Measured · True NoData (-9999)";
      }
    } else {
      previewImg.hidden = true;
      previewEmpty.hidden = false;
      lastPreviewKey = "";
    }

    const reportMap = [
      ["quality-report-pdf", "quality_report.pdf"],
      ["quality-report-html", "quality_report.html"],
      ["debug-bundle", "debug_bundle.zip"],
      ["diagnostics-json", "diagnostics.json"],
    ];
    let visibleActions = 0;
    for (const [id, fn] of reportMap) {
      const link = document.getElementById(id);
      const ok = (run.files || []).includes(fn);
      link.hidden = !ok;
      if (ok) {
        link.href = withToken(`/api/v1/heliorise/runs/${encodeURIComponent(run.id)}/artifacts/${encodeURIComponent(fn)}`);
        visibleActions += 1;
      }
    }
    const handoffBtn = document.getElementById("copy-llm-handoff");
    const worstBtn = document.getElementById("copy-worst-runs");
    handoffBtn.hidden = !(run.files || []).includes("llm_handoff.txt");
    worstBtn.hidden = !(run.files || []).includes("worst_runs_copy.txt");
    handoffBtn.disabled = handoffBtn.hidden;
    worstBtn.disabled = worstBtn.hidden;
    visibleActions += Number(!handoffBtn.hidden) + Number(!worstBtn.hidden);
    document.getElementById("artifact-actions").hidden = visibleActions === 0;

    fileChips.innerHTML = "";
    for (const fn of run.files || []) {
      const a = document.createElement("a");
      a.className = "file-link";
      a.href = withToken(`/api/v1/heliorise/runs/${encodeURIComponent(run.id)}/artifacts/${encodeURIComponent(fn)}`);
      a.download = fn;
      a.textContent = fn;
      fileChips.appendChild(a);
    }
  } else {
    for (const id of ["kpi-ingested", "kpi-res-med", "kpi-res-p90", "kpi-scale", "kpi-epsg", "kpi-tie-temp", "kpi-valid", "kpi-total-time"]) {
      document.getElementById(id).textContent = "—";
    }
    document.getElementById("manifest-pre").textContent = "No run selected.";
    previewImg.hidden = true;
    previewEmpty.hidden = false;
    lastPreviewKey = "";
  }

  // Inputs summary & Upload datasets table
  document.getElementById("inputs-summary").textContent = `${appState.inputs_count || 0} frame${appState.inputs_count === 1 ? "" : "s"}`;
  document.getElementById("datasets-total-label").textContent = `${datasets.length} dataset${datasets.length === 1 ? "" : "s"}`;
  renderTableRows(
    document.getElementById("datasets-tbody"),
    datasets.map((ds) => {
      const actions = document.createElement("div");
      actions.style.display = "flex";
      actions.style.gap = "0.4rem";
      const inspectBtn = document.createElement("button");
      inspectBtn.type = "button";
      inspectBtn.className = "btn btn-ghost btn-small";
      inspectBtn.textContent = "Inspect XMP";
      inspectBtn.addEventListener("click", () => detectUploadedCamera(ds.id));
      actions.appendChild(inspectBtn);
      const framesBtn = document.createElement("button");
      framesBtn.type = "button";
      framesBtn.className = "btn btn-ghost btn-small";
      framesBtn.textContent = "Frames & Boundary";
      framesBtn.addEventListener("click", () => {
        const sel = document.getElementById("frames-dataset-select");
        if (sel) sel.value = ds.id;
        loadDatasetFrames(ds.id);
        document.getElementById("boundary-frames-panel")?.scrollIntoView({ behavior: "smooth", block: "start" });
      });
      actions.appendChild(framesBtn);
      if (ds.deletable) {
        const delBtn = document.createElement("button");
        delBtn.type = "button";
        delBtn.className = "btn btn-danger btn-small";
        delBtn.textContent = "Delete";
        delBtn.addEventListener("click", () => deleteDataset(ds.id));
        actions.appendChild(delBtn);
      }
      return [
        ds.display_name || ds.label,
        { text: fmtNum(ds.count), className: "mono" },
        { text: fmtBytes(ds.bytes || 0), className: "mono" },
        actions,
      ];
    }),
    "No uploaded datasets yet. Drop a folder of DJI R-JPEG frames above.",
    4
  );

  // Quarantine
  const quarEntries = appState.quarantine?.entries || [];
  document.getElementById("quar-badge").textContent = String(quarEntries.length);
  renderTableRows(
    document.getElementById("quar-tbody"),
    quarEntries.map((e) => [e.file_name, e.reason]),
    "No frames quarantined.",
    2
  );

  // Sensors table with filter
  const allSensors = appState.sensors || [];
  const filteredSensors = allSensors.filter((s) => {
    if (sensorFilter === "DJI") return s.vendor === "DJI";
    if (sensorFilter === "FLIR") return s.vendor === "FLIR";
    if (sensorFilter === "RGB") return s.vendor === "RGB" || String(s.decoder).toLowerCase().includes("rgb");
    if (sensorFilter === "verified") return String(s.support).toLowerCase().includes("verified");
    return true;
  });
  renderTableRows(
    document.getElementById("sensors-tbody"),
    filteredSensors.map((s) => {
      const verified = String(s.support).toLowerCase().includes("verified");
      const statusSpan = document.createElement("span");
      statusSpan.className = verified ? "state-ok" : "meta-text";
      statusSpan.textContent = s.support;
      return [
        s.vendor,
        { text: s.model, className: "mono" },
        { text: s.resolution, className: "mono" },
        s.decoder,
        statusSpan,
      ];
    }),
    "No sensors match this filter.",
    5
  );

  // Job state & stepper
  const job = appState.job;
  jobStage.textContent = job.stage;
  updateStepper(job.stage, job.running, !!run);
  if (job.running) {
    jobProgress.removeAttribute("value");
    jobPct.textContent = "…";
  } else {
    jobProgress.value = job.progress;
    jobPct.textContent = `${job.progress}%`;
  }
  jobStatus.textContent = job.log?.length ? job.log[job.log.length - 1] : "Ready.";

  const buildBtn = document.getElementById("run-sift-btn");
  const cancelBtn = document.getElementById("cancel-job-btn");
  const buildHint = document.getElementById("build-hint");
  const selectedDs = datasets.find((d) => d.id === datasetSelect.value);
  const canRun = Boolean(selectedDs && selectedDs.count > 0);
  buildBtn.disabled = job.running || !canRun;
  cancelBtn.hidden = !job.running;
  cancelBtn.disabled = !job.running || job.stage === "Cancelling";
  buildHint.hidden = canRun;
  if (!canRun) buildHint.textContent = "Upload frames on the Upload tab to enable stitching.";
  document.getElementById("run-test-btn").disabled = job.running;

  if (job.running && !pollTimer) {
    pollTimer = setInterval(fetchState, 1200);
  } else if (!job.running && pollTimer) {
    clearInterval(pollTimer);
    pollTimer = null;
  }
}

runSearch.addEventListener("input", () => {
  runSearchQuery = runSearch.value.trim();
  render();
});

for (const btn of document.querySelectorAll("[data-sensor-filter]")) {
  btn.addEventListener("click", () => {
    sensorFilter = btn.dataset.sensorFilter;
    for (const b of document.querySelectorAll("[data-sensor-filter]")) {
      b.classList.toggle("active", b === btn);
    }
    render();
  });
}

// --- Artifact Copy ---
async function copyRunArtifact(filename, button) {
  const runId = runSelect.value || "";
  const status = document.getElementById("copy-diagnostics-status");
  if (!runId) {
    status.textContent = "Select a completed run first.";
    return;
  }
  const original = button.textContent;
  button.disabled = true;
  status.textContent = "Reading text…";
  try {
    const url = withToken(`/api/v1/heliorise/runs/${encodeURIComponent(runId)}/artifacts/${encodeURIComponent(filename)}`);
    const res = await fetch(url, { headers: authHeaders(), cache: "no-store" });
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const content = await res.text();
    if (!content.trim()) throw new Error("Empty file.");
    await copyText(content);
    button.textContent = "Copied";
    status.textContent = `${filename} copied.`;
  } catch (err) {
    status.textContent = `Copy failed: ${err.message}`;
  } finally {
    button.disabled = false;
    setTimeout(() => { button.textContent = original; }, 2000);
  }
}

async function copyText(text) {
  try {
    await navigator.clipboard.writeText(text);
  } catch {
    const ta = document.createElement("textarea");
    ta.value = text;
    ta.setAttribute("readonly", "");
    ta.style.position = "fixed";
    ta.style.opacity = "0";
    document.body.appendChild(ta);
    ta.select();
    document.execCommand("copy");
    ta.remove();
  }
}

document.getElementById("copy-llm-handoff").addEventListener("click", (e) => copyRunArtifact("llm_handoff.txt", e.currentTarget));
document.getElementById("copy-worst-runs").addEventListener("click", (e) => copyRunArtifact("worst_runs_copy.txt", e.currentTarget));
document.getElementById("copy-manifest-btn").addEventListener("click", async (e) => {
  const btn = e.currentTarget;
  await copyText(document.getElementById("manifest-pre").textContent);
  btn.textContent = "Copied";
  setTimeout(() => { btn.textContent = "Copy JSON"; }, 1800);
});

// --- Jobs ---
async function startJob(kind) {
  const gsd = parseFloat(document.getElementById("gsd-select").value);
  const dataset = datasetSelect.value || "";
  const limit = parseInt(document.getElementById("limit-select").value, 10) || 0;
  const payload = {
    kind,
    gsd,
    dataset,
    limit,
    processing_profile: activeProcessingProfile,
    sensor_mode: activeSensorMode,
  };
  if (framesState.datasetId === dataset && framesState.frames.length > 0) {
    payload.selected_frames = framesState.frames.filter((f) => f.selected).map((f) => f.relative_path);
    payload.excluded_frames = framesState.frames.filter((f) => !f.selected).map((f) => f.relative_path);
  }
  if (activeBoundary) {
    payload.boundary_path = activeBoundary.saved_path || activeBoundary.workspace_path || null;
    payload.boundary_summary = {
      format: activeBoundary.format,
      filename: activeBoundary.filename,
      polygon_count: activeBoundary.polygon_count,
      area_ha: activeBoundary.area_ha,
    };
  }
  if (typeof cpState !== "undefined" && cpState.datasetId === dataset && cpState.points.length > 0) {
    payload.control_points_path = cpState.savedPath || null;
    payload.control_points_summary = {
      gcp_count: cpState.points.filter((p) => p.kind === "GCP" && p.role === "control").length,
      checkpoint_count: cpState.points.filter((p) => p.kind === "GCP" && p.role === "checkpoint").length,
      mtp_count: cpState.points.filter((p) => p.kind === "MTP").length,
      marks_count: cpState.points.reduce((s, p) => s + (p.marks?.length || 0), 0),
    };
  }
  const res = await fetch("/api/run", {
    method: "POST",
    headers: { "Content-Type": "application/json", ...authHeaders() },
    body: JSON.stringify(payload),
  });
  if (!res.ok) {
    const err = await res.json().catch(() => ({ error: `HTTP ${res.status}` }));
    jobStatus.textContent = err.error || `Failed to start job (HTTP ${res.status})`;
    return;
  }
  await fetchState();
}

datasetSelect.addEventListener("change", () => {
  render();
  if (typeof syncSelectionRailPills === "function") syncSelectionRailPills();
});
document.getElementById("run-sift-btn").addEventListener("click", () => startJob("stitch"));
document.getElementById("run-test-btn").addEventListener("click", () => startJob("test"));
document.getElementById("cancel-job-btn").addEventListener("click", async () => {
  await fetch("/api/cancel", { method: "POST", headers: authHeaders() });
  await fetchState();
});

// --- Upload & XMP Detection ---
const dropzone = document.getElementById("dropzone");
const fileInput = document.getElementById("file-input");
const folderInput = document.getElementById("folder-input");
const uploadProgress = document.getElementById("upload-progress");
const uploadProgressBar = document.getElementById("upload-progress-bar");
const uploadProgressLabel = document.getElementById("upload-progress-label");
const uploadProgressCount = document.getElementById("upload-progress-count");
const uploadStatus = document.getElementById("upload-status");

document.getElementById("browse-files-btn").addEventListener("click", () => fileInput.click());
document.getElementById("browse-folder-btn").addEventListener("click", () => folderInput.click());

async function postJson(url, body) {
  const res = await fetch(withToken(url), {
    method: "POST",
    headers: { "Content-Type": "application/json", ...authHeaders() },
    body: JSON.stringify(body),
    cache: "no-store",
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(data.error || `HTTP ${res.status}`);
  return data;
}

function uploadOneFile(file, relativePath, uploadId, onProgress) {
  return new Promise((resolve, reject) => {
    const url = withToken(`/api/upload/file?upload_id=${encodeURIComponent(uploadId)}&path=${encodeURIComponent(relativePath)}`);
    const xhr = new XMLHttpRequest();
    xhr.open("POST", url, true);
    xhr.setRequestHeader("Content-Type", "application/octet-stream");
    if (API_TOKEN) xhr.setRequestHeader("X-HelioMap-Token", API_TOKEN);
    xhr.upload.onprogress = (ev) => {
      if (ev.lengthComputable) onProgress(ev.loaded);
    };
    xhr.onload = () => {
      let data = {};
      try { data = JSON.parse(xhr.responseText || "{}"); } catch { /* ignore */ }
      if (xhr.status >= 200 && xhr.status < 300) resolve(data);
      else reject(new Error(data.error || `HTTP ${xhr.status}`));
    };
    xhr.onerror = () => reject(new Error("Network interrupted."));
    xhr.onabort = () => reject(new Error("Upload cancelled."));
    xhr.send(file);
  });
}

async function deleteDataset(datasetId) {
  const res = await fetch(`/api/v1/datasets/${encodeURIComponent(datasetId)}`, {
    method: "DELETE",
    headers: authHeaders(),
  });
  if (res.ok) {
    if (typeof framesState !== "undefined" && framesState.datasetId === datasetId) {
      framesState.datasetId = "";
      framesState.frames = [];
      framesState.dirty = false;
      activeBoundary = null;
      if (typeof renderBoundaryPills === "function") renderBoundaryPills();
      if (typeof fitMapBounds === "function") fitMapBounds();
      if (typeof renderFramesTable === "function") renderFramesTable();
      if (typeof scheduleMapDraw === "function") scheduleMapDraw();
    }
    if (typeof cpState !== "undefined" && cpState.datasetId === datasetId) {
      cpState = { datasetId: "", points: [], savedPath: null, dirty: false, activeMarkPointIdx: -1 };
      if (typeof renderControlPoints === "function") renderControlPoints();
    }
    await fetchState();
    showToast("Dataset deleted");
  }
}

function renderAutoMetaPills(container, meta) {
  if (!container) return;
  container.innerHTML = "";
  const entries = [];
  if (meta?.camera_model) entries.push(["CAM", meta.camera_model]);
  if (meta?.latitude != null && meta?.longitude != null) {
    entries.push(["GPS", `${Number(meta.latitude).toFixed(5)}, ${Number(meta.longitude).toFixed(5)}`]);
  }
  if (meta?.captured_start_utc) {
    entries.push(["UTC", meta.captured_start_utc.replace("T", " ").replace(".000Z", "Z")]);
  }
  if (meta?.day_of_year != null) entries.push(["DOY", String(meta.day_of_year)]);
  if (meta?.utc_hour != null) entries.push(["UTC HR", Number(meta.utc_hour).toFixed(2)]);
  if (meta?.relative_altitude_m != null) entries.push(["ALT", `${Number(meta.relative_altitude_m).toFixed(1)} m`]);
  if (meta?.gimbal_pitch_deg != null) entries.push(["PITCH", `${Number(meta.gimbal_pitch_deg).toFixed(1)}°`]);
  for (const [k, v] of entries) {
    const pill = document.createElement("span");
    pill.className = "pill pill-tech mono";
    pill.textContent = `${k}: ${v}`;
    container.appendChild(pill);
  }
  container.hidden = entries.length === 0;
}

function applyAutoMetaToGlare(meta) {
  latestAutoMeta = meta || null;
  if (meta?.dataset_id) {
    const sel = document.getElementById("glare-dataset-select");
    if (sel && [...sel.options].some((o) => o.value === meta.dataset_id)) sel.value = meta.dataset_id;
  }
  if (meta?.latitude != null) document.getElementById("glare-lat").value = String(meta.latitude);
  if (meta?.longitude != null) document.getElementById("glare-lon").value = String(meta.longitude);
  if (meta?.day_of_year != null) document.getElementById("glare-doy").value = String(meta.day_of_year);
  if (meta?.utc_hour != null) document.getElementById("glare-hour").value = String(meta.utc_hour);
}

async function detectUploadedCamera(datasetId, silent = false) {
  const summary = document.getElementById("camera-detection-summary");
  const modelLabel = document.getElementById("camera-detection-model");
  const framesWrap = document.getElementById("camera-frames-wrap");
  const pillsWrap = document.getElementById("camera-auto-pills");
  const actionsWrap = document.getElementById("camera-auto-actions");
  if (!silent) {
    summary.textContent = "Inspecting thermal XMP/EXIF metadata…";
    modelLabel.textContent = "Scanning…";
  }
  try {
    const result = await postJson("/api/cameras/detect", { dataset_id: datasetId });
    const auto = result.auto_extracted || {};
    const models = Object.entries(result.model_counts || {}).map(([m, c]) => `${m}: ${c}`).join(", ");
    const dims = Object.entries(result.dimensions || {}).map(([d, c]) => `${d}: ${c}`).join(", ");
    modelLabel.textContent = result.mixed_camera_models ? "MIXED MODELS" : (result.recommendation || "UNKNOWN");
    summary.textContent = [
      result.mixed_camera_models
        ? "MIXED CAMERA MODELS — split this flight by camera before processing."
        : `Detected: ${result.recommendation}`,
      `Sampled ${result.sampled_files} JPEG(s). Models: ${models || "none in XMP/EXIF"}.`,
      `Thermal dimensions: ${dims || "not identified"}.`,
      `GPS tags: ${result.gps_tagged_files || 0} · Timestamp tags: ${result.time_tagged_files || 0} · Gimbal attitude: ${result.attitude_tagged_files || 0}.`,
    ].join("\n");

    renderAutoMetaPills(pillsWrap, auto);
    if (actionsWrap) {
      actionsWrap.hidden = !(auto.latitude != null && auto.longitude != null && auto.day_of_year != null);
    }

    const rep = result.representative_frames || [];
    framesWrap.hidden = rep.length === 0;
    renderTableRows(
      document.getElementById("camera-frames-tbody"),
      rep.map((f) => [
        { text: f.file, className: "mono" },
        { text: f.model || "—", className: "mono" },
        { text: f.width && f.height ? `${f.width}×${f.height}` : "—", className: "mono" },
        { text: f.latitude != null ? `${f.latitude.toFixed(5)}, ${f.longitude?.toFixed(5)}` : "—", className: "mono" },
        { text: f.captured_iso_utc ? f.captured_iso_utc.replace("T", " ").replace(".000Z", "Z") : "—", className: "mono" },
        { text: f.gimbal_yaw_deg != null ? `${f.gimbal_yaw_deg.toFixed(1)}° / ${f.gimbal_pitch_deg?.toFixed(1)}°` : "—", className: "mono" },
      ]),
      "No frame metadata found.",
      6
    );
    if (result.recommendation && result.recommendation !== "UNKNOWN" && !result.mixed_camera_models) {
      const sel = document.getElementById("set-camera-model");
      if (sel) sel.dataset.detectedModel = result.recommendation;
    }

    if (auto.latitude != null || auto.day_of_year != null || auto.camera_model) {
      applyAutoMetaToGlare(auto);
      if (!silent) showToast("Flight GPS, time & camera auto-extracted");
      if (activeTab === "tools") runSolarGlare();
    }
  } catch (err) {
    if (!silent) {
      modelLabel.textContent = "Error";
      summary.textContent = `Camera detection failed: ${err.message}`;
      framesWrap.hidden = true;
    }
  }
}

function fileRelativePath(file) {
  return String(file.webkitRelativePath || file.name || "")
    .split("/")
    .filter((p) => p && p !== "." && p !== "..")
    .join("/");
}

async function uploadFiles(fileList) {
  const chosen = Array.from(fileList || []);
  if (!chosen.length) return;
  const allowed = chosen.filter((f) => /\.(jpe?g|png|tiff?)$/i.test(f.name));
  const ignored = chosen.length - allowed.length;
  if (!allowed.length) {
    uploadProgress.hidden = false;
    uploadProgressLabel.textContent = "Unsupported files";
    uploadStatus.textContent = "Select DJI R-JPEG thermal frames or RGB JPEG / PNG / TIFF images.";
    return;
  }

  const seen = new Map();
  const files = allowed.map((file) => {
    let p = fileRelativePath(file);
    const n = seen.get(p) || 0;
    seen.set(p, n + 1);
    if (n) {
      const dot = p.lastIndexOf(".");
      p = dot > 0 ? `${p.slice(0, dot)} (${n + 1})${p.slice(dot)}` : `${p} (${n + 1})`;
    }
    return { file, path: p, size: file.size };
  });
  const rootName = files[0].path.includes("/") ? files[0].path.split("/")[0] : "selected_files";
  uploadProgress.hidden = false;
  uploadProgressBar.value = 0;
  uploadProgressLabel.textContent = "Creating upload session";
  uploadProgressCount.textContent = `0 / ${files.length}`;
  uploadStatus.textContent = `Preparing ${files.length} image(s)${ignored ? `; skipping ${ignored} non-JPEG file(s)` : ""}.`;
  document.getElementById("browse-files-btn").disabled = true;
  document.getElementById("browse-folder-btn").disabled = true;

  try {
    const session = await postJson("/api/upload/start", { folder_name: rootName, file_count: files.length });
    const uploadId = session.upload_id;
    const progressBytes = new Map();
    const completed = new Set();
    const failures = [];
    const totalBytes = files.reduce((sum, item) => sum + item.size, 0);
    const updateProgress = () => {
      let sent = 0;
      for (const v of progressBytes.values()) sent += v;
      const pct = totalBytes ? Math.min(100, (100 * sent) / totalBytes) : 0;
      uploadProgressBar.value = pct;
      uploadProgressLabel.textContent = `Uploading ${completed.size} of ${files.length}`;
      uploadProgressCount.textContent = `${completed.size} / ${files.length}`;
      uploadStatus.textContent = `${pct.toFixed(1)}% · ${fmtBytes(sent)} / ${fmtBytes(totalBytes)}`;
    };

    let nextIndex = 0;
    const worker = async () => {
      while (true) {
        const idx = nextIndex++;
        if (idx >= files.length) return;
        const item = files[idx];
        let lastErr = null;
        for (let attempt = 1; attempt <= 3; attempt += 1) {
          progressBytes.set(idx, 0);
          try {
            await uploadOneFile(item.file, item.path, uploadId, (loaded) => {
              progressBytes.set(idx, loaded);
              updateProgress();
            });
            progressBytes.set(idx, item.size);
            completed.add(idx);
            lastErr = null;
            break;
          } catch (err) {
            lastErr = err;
            progressBytes.set(idx, 0);
            updateProgress();
            if (attempt < 3) await new Promise((r) => setTimeout(r, 350 * attempt));
          }
        }
        if (lastErr) failures.push({ path: item.path, error: lastErr.message });
        updateProgress();
      }
    };

    await Promise.all(Array.from({ length: Math.min(3, files.length) }, worker));
    const finished = await postJson("/api/upload/finish", { upload_id: uploadId });
    await fetchState();
    const newDsId = `upload_${finished.folder_name}`;
    if ([...datasetSelect.options].some((o) => o.value === newDsId)) {
      datasetSelect.value = newDsId;
    }
    if (finished.count > 0) {
      await detectUploadedCamera(newDsId);
      if (framesDsSelect) framesDsSelect.value = newDsId;
      await loadDatasetFrames(newDsId);
    }
    uploadProgressBar.value = 100;
    uploadProgressLabel.textContent = failures.length ? "Completed with errors" : "Upload complete";
    uploadStatus.textContent = `Saved ${finished.count} image(s) (${fmtBytes(finished.bytes)})${failures.length ? ` · ${failures.length} failed` : ""}.`;
  } catch (err) {
    uploadProgressLabel.textContent = "Upload failed";
    uploadStatus.textContent = err.message;
  } finally {
    document.getElementById("browse-files-btn").disabled = false;
    document.getElementById("browse-folder-btn").disabled = false;
    fileInput.value = "";
    folderInput.value = "";
  }
}

fileInput.addEventListener("change", () => uploadFiles(fileInput.files));
folderInput.addEventListener("change", () => uploadFiles(folderInput.files));
dropzone.addEventListener("dragover", (e) => { e.preventDefault(); dropzone.classList.add("dragover"); });
dropzone.addEventListener("dragleave", () => dropzone.classList.remove("dragover"));
dropzone.addEventListener("drop", (e) => {
  e.preventDefault();
  dropzone.classList.remove("dragover");
  uploadFiles(e.dataTransfer.files);
});

// --- Calibration & Auto-Tune View ---
async function loadCalibrationView(applySuggested = false) {
  const calSel = document.getElementById("cal-run-select");
  const runId = calSel.value || runSelect.value || "";
  const statusLabel = document.getElementById("cal-status-label");
  const out = document.getElementById("cal-output");
  const reasonsBox = document.getElementById("cal-reasons");

  // Always load saved camera profiles
  const pRes = await fetch(`/api/v1/calibration${runId ? `?run_id=${encodeURIComponent(runId)}` : ""}`, { headers: authHeaders() });
  if (pRes.ok) {
    const { profiles } = await pRes.json();
    document.getElementById("cal-profiles-count").textContent = `${profiles.length} profile${profiles.length === 1 ? "" : "s"}`;
    renderTableRows(
      document.getElementById("cal-profiles-tbody"),
      profiles.map((p) => [
        { text: p.camera_model, className: "mono" },
        { text: p.runs_learned, className: "mono" },
        { text: p.global_scale, className: "mono" },
        { text: p.k1, className: "mono" },
        { text: p.last_run_id || "—", className: "mono" },
      ]),
      "No approved camera profiles yet. Approve a passing run to learn its profile.",
      5
    );
  }

  if (!runId) {
    statusLabel.textContent = "No run selected";
    return;
  }

  statusLabel.textContent = "Evaluating…";
  const res = await fetch("/api/v1/calibration/suggest", {
    method: "POST",
    headers: { "Content-Type": "application/json", ...authHeaders() },
    body: JSON.stringify({ run_id: runId, apply: applySuggested }),
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) {
    statusLabel.textContent = "Error";
    out.textContent = `Error: ${data.error || res.status}`;
    return;
  }

  statusLabel.textContent = data.quality_gate_passed ? "✓ ALL GATES PASSED" : "▲ GATES REQUIRE REVIEW";
  statusLabel.className = `meta-text mono ${data.quality_gate_passed ? "state-ok" : "state-warn"}`;

  renderTableRows(
    document.getElementById("cal-gates-tbody"),
    Object.entries(data.quality_gate_details || {}).map(([k, v]) => [
      { text: k, className: "mono" },
      { text: v.actual ?? "—", className: "mono" },
      { text: v.threshold, className: "mono" },
      gateBadgeSpan(v.passed),
    ]),
    "No quality gate metrics.",
    4
  );

  reasonsBox.innerHTML = "";
  for (const r of data.reasons || []) {
    const div = document.createElement("div");
    div.textContent = r;
    reasonsBox.appendChild(div);
  }

  out.textContent = JSON.stringify(
    {
      run_id: data.run_id,
      quality_gate_passed: data.quality_gate_passed,
      suggested_settings: data.suggested_settings,
      applied: applySuggested && Boolean(data.applied_settings),
    },
    null,
    2
  );
  if (applySuggested) await loadSettingsAndApis();
}

document.getElementById("cal-run-select").addEventListener("change", () => loadCalibrationView(false));
document.getElementById("cal-suggest-btn").addEventListener("click", () => loadCalibrationView(false));
document.getElementById("cal-apply-btn").addEventListener("click", () => loadCalibrationView(true));
document.getElementById("cal-approve-btn").addEventListener("click", async () => {
  const runId = document.getElementById("cal-run-select").value || runSelect.value || "";
  const camSel = document.getElementById("set-camera-model");
  const cam = camSel.value !== "auto" ? camSel.value : (camSel.dataset.detectedModel || "M3T");
  const res = await fetch("/api/v1/calibration/approve", {
    method: "POST",
    headers: { "Content-Type": "application/json", ...authHeaders() },
    body: JSON.stringify({ run_id: runId, camera_model: cam }),
  });
  const data = await res.json().catch(() => ({}));
  document.getElementById("cal-output").textContent = JSON.stringify(data, null, 2);
  await loadCalibrationView(false);
});

// --- Solar Glare Calculator + Live SVG Diagram ---
function renderGlareDiagram(report, panelTiltDeg) {
  const el = document.getElementById("glare-diagram");
  const elev = Math.max(-10, Math.min(90, Number(report.sun_elevation_deg || 0)));
  const tilt = Math.max(0, Math.min(60, Number(panelTiltDeg || 0)));
  const cx = 90;
  const cy = 92;
  const rad = (Math.max(5, elev) * Math.PI) / 180;
  const sx = cx + Math.cos(rad) * 60;
  const sy = cy - Math.sin(rad) * 60;
  const tRad = (tilt * Math.PI) / 180;
  const px = Math.cos(tRad) * 28;
  const py = Math.sin(tRad) * 28;
  const glareColor = report.class === "SolarGlare" ? "var(--err)" : "var(--warn)";

  el.innerHTML = `<svg viewBox="0 0 180 120" width="176" height="118" aria-hidden="true">
    <line x1="16" y1="${cy}" x2="164" y2="${cy}" style="stroke: var(--border-strong)" stroke-width="1"/>
    <line x1="${cx - px}" y1="${cy + py * 0.4}" x2="${cx + px}" y2="${cy - py * 0.4}" style="stroke: var(--muted)" stroke-width="4" stroke-linecap="round"/>
    <line x1="${cx}" y1="${cy}" x2="${cx}" y2="18" style="stroke: var(--muted)" stroke-width="1.2" stroke-dasharray="3 3"/>
    <line x1="${cx}" y1="${cy}" x2="${sx.toFixed(1)}" y2="${sy.toFixed(1)}" style="stroke: ${glareColor}" stroke-width="2"/>
    <circle cx="${sx.toFixed(1)}" cy="${sy.toFixed(1)}" r="5" style="fill: ${glareColor}"/>
    <text x="12" y="16" style="fill: var(--muted)" font-size="9" font-family="IBM Plex Mono, monospace">Nadir ray</text>
    <text x="12" y="110" style="fill: var(--muted)" font-size="9" font-family="IBM Plex Mono, monospace">Tilt ${tilt}°</text>
    <text x="124" y="110" style="fill: ${glareColor}" font-size="9" font-family="IBM Plex Mono, monospace">Elev ${elev.toFixed(1)}°</text>
  </svg>`;
}

function setGlareOverride(open) {
  glareManualOverride = Boolean(open);
  const fields = document.getElementById("glare-manual-fields");
  const btn = document.getElementById("glare-override-toggle");
  if (fields) fields.hidden = !glareManualOverride;
  if (btn) {
    btn.classList.toggle("active", glareManualOverride);
    btn.setAttribute("aria-expanded", String(glareManualOverride));
    btn.textContent = glareManualOverride ? "Using manual override" : "Manual override";
  }
}

async function runSolarGlare() {
  const dsSelect = document.getElementById("glare-dataset-select");
  const datasetId = dsSelect && !dsSelect.hidden ? dsSelect.value : "";
  const payload = {
    panel_tilt_deg: parseFloat(document.getElementById("glare-tilt").value),
    panel_azimuth_deg: parseFloat(document.getElementById("glare-az").value),
  };

  if (datasetId) payload.dataset_id = datasetId;
  if (glareManualOverride) {
    payload.lat = parseFloat(document.getElementById("glare-lat").value);
    payload.lon = parseFloat(document.getElementById("glare-lon").value);
    payload.day_of_year = parseInt(document.getElementById("glare-doy").value, 10);
    payload.utc_hour = parseFloat(document.getElementById("glare-hour").value);
  }

  const res = await fetch("/api/v1/tools/reflection", {
    method: "POST",
    headers: { "Content-Type": "application/json", ...authHeaders() },
    body: JSON.stringify(payload),
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok || !data.report) return;

  const r = data.report;
  const srcPill = document.getElementById("glare-source-pill");
  const srcNote = document.getElementById("glare-source-note");
  const pillsEl = document.getElementById("glare-extracted-pills");

  if (data.source && data.source.startsWith("image_metadata:") && data.extracted) {
    applyAutoMetaToGlare(data.extracted);
    srcPill.className = "pill pill-ok mono";
    srcPill.textContent = `✓ AUTO · ${data.extracted.dataset_id}`;
    srcNote.textContent = "GPS, day of year, and UTC time were extracted automatically from uploaded image XMP/EXIF headers.";
    renderAutoMetaPills(pillsEl, data.extracted);
  } else if (glareManualOverride) {
    srcPill.className = "pill pill-warn mono";
    srcPill.textContent = "MANUAL OVERRIDE";
    srcNote.textContent = "Using manually entered coordinates and time for a hypothetical geometry check.";
    pillsEl.hidden = true;
  } else {
    srcPill.className = "pill pill-neutral mono";
    srcPill.textContent = "NO UPLOADED GPS/TIME";
    srcNote.textContent = "Upload a DJI R-JPEG / JPEG flight folder to extract latitude, longitude, day of year, and UTC time automatically — or toggle Manual override.";
    pillsEl.hidden = true;
    // Show manual fields automatically only when no image GPS/time exists yet
    if (!glareManualOverride) setGlareOverride(false);
  }

  const lbl = document.getElementById("glare-class-label");
  lbl.textContent = r.class === "SolarGlare" ? "▲ SOLAR GLARE" : "✓ CLEAN";
  lbl.className = `pill mono ${r.class === "SolarGlare" ? "pill-fail" : "pill-ok"}`;

  renderGlareDiagram(r, payload.panel_tilt_deg);

  const metrics = document.getElementById("glare-metrics");
  metrics.innerHTML = "";
  const items = [
    ["Sun Elevation", `${r.sun_elevation_deg}°`],
    ["Sun Azimuth", `${r.sun_azimuth_deg}°`],
    ["Reflected · Sun", r.reflected_dot_sun],
    ["Glare Probability", `${(r.solar_glare_probability * 100).toFixed(1)}%`],
  ];
  if (r.specular_angle_deg != null) items.push(["Specular Angle", `${r.specular_angle_deg}°`]);
  if (r.incidence_angle_deg != null) items.push(["Incidence Angle", `${r.incidence_angle_deg}°`]);
  if (r.refraction_deg != null) items.push(["Atm. Refraction", `+${r.refraction_deg}°`]);
  if (r.equation_of_time_min != null) items.push(["Eq. of Time", `${r.equation_of_time_min > 0 ? "+" : ""}${r.equation_of_time_min} min`]);
  if (r.ephemeris_mode) items.push(["Ephemeris", "Meeus J2000"]);
  for (const [k, v] of items) {
    const div = document.createElement("div");
    const l = document.createElement("span");
    l.className = "glare-metric-label";
    l.textContent = k;
    const val = document.createElement("span");
    val.className = "glare-metric-val";
    val.textContent = String(v);
    div.append(l, val);
    metrics.appendChild(div);
  }
}

document.getElementById("tool-reflect-btn").addEventListener("click", runSolarGlare);
document.getElementById("glare-override-toggle")?.addEventListener("click", () => {
  setGlareOverride(!glareManualOverride);
  runSolarGlare();
});
document.getElementById("glare-dataset-select")?.addEventListener("change", () => {
  setGlareOverride(false);
  runSolarGlare();
});
document.getElementById("glare-upload-cta")?.addEventListener("click", () => setAppTab("upload"));
document.getElementById("camera-open-glare-btn")?.addEventListener("click", () => {
  setGlareOverride(false);
  setAppTab("tools");
});
let glareTimer = 0;
document.getElementById("glare-form").addEventListener("input", () => {
  clearTimeout(glareTimer);
  glareTimer = setTimeout(runSolarGlare, 120);
});

// --- Diagnostics & Tools ---
const toolOut = document.getElementById("tool-output");
async function runTool(url, body = {}) {
  toolOut.textContent = "Running…";
  const res = await fetch(url, {
    method: "POST",
    headers: { "Content-Type": "application/json", ...authHeaders() },
    body: JSON.stringify(body),
  });
  const data = await res.json().catch(() => ({ error: `HTTP ${res.status}` }));
  toolOut.textContent = JSON.stringify(data, null, 2);
}
document.getElementById("tool-bench-btn").addEventListener("click", () => runTool("/api/v1/tools/benchmark"));
document.getElementById("tool-parity-btn").addEventListener("click", () => runTool("/api/v1/tools/parity"));
document.getElementById("tool-models-btn")?.addEventListener("click", () => runTool("/api/v1/tools/models-verify"));
document.getElementById("tool-smoke-btn")?.addEventListener("click", () => runTool("/api/v1/tools/smoke-test"));
document.getElementById("tool-targets-btn")?.addEventListener("click", () => {
  const cog_tif = document.getElementById("tool-targets-cog")?.value.trim() || "";
  const targets_csv = document.getElementById("tool-targets-csv")?.value.trim() || "";
  runTool("/api/v1/tools/check-targets", { cog_tif, targets_csv });
});

// --- Settings & API Catalog ---
const settingsMsg = document.getElementById("settings-msg");
for (const btn of document.querySelectorAll("[data-stab]")) {
  btn.addEventListener("click", () => {
    const target = btn.dataset.stab;
    for (const b of document.querySelectorAll("[data-stab]")) b.classList.toggle("active", b === btn);
    for (const p of document.querySelectorAll(".settings-pane")) p.hidden = p.id !== `stab-${target}`;
  });
}

async function loadSettingsAndApis() {
  const [sRes, aRes] = await Promise.all([
    fetch("/api/v1/settings", { headers: authHeaders() }),
    fetch("/api/v1/apis", { headers: authHeaders() }),
  ]);
  if (sRes.ok) {
    const { settings: s, capabilities: c, session_token } = await sRes.json();
    document.getElementById("set-emissivity").value = s.emissivity;
    document.getElementById("set-reflected").value = s.reflected_temp_c;
    document.getElementById("set-humidity").value = s.humidity_pct;
    document.getElementById("set-distance").value = s.distance_m;
    document.getElementById("set-fx").value = s.fx_nominal;
    document.getElementById("set-k1").value = s.k1;
    document.getElementById("set-gps-gate").value = s.gps_gate_m;
    document.getElementById("set-workers").value = s.workers;
    document.getElementById("set-seam-px").value = s.seam_blend_px;
    document.getElementById("set-gsd").value = s.gsd_default;
    document.getElementById("set-dji-sdk").value = s.dji_irp_exe || "";
    document.getElementById("set-correct-offsets").checked = Boolean(s.correct_offsets);
    document.getElementById("set-dev-mode").checked = Boolean(s.developer_mode);
    document.getElementById("dev-controls-section").hidden = !s.developer_mode;
    document.getElementById("set-cross-gate").value = s.cross_strip_gate_m ?? 2.2;
    document.getElementById("set-max-features").value = s.max_features ?? 450;
    document.getElementById("set-ties-per-pair").value = s.ties_per_pair ?? 8;
    document.getElementById("set-matcher").value = s.matcher || "sift";
    document.getElementById("set-camera-model").value = s.camera_model || "auto";
    document.getElementById("set-fx-source").value = s.fx_source || "auto";
    document.getElementById("set-surface-model").value = s.surface_model || "sparse-3d";
    document.getElementById("set-surface-resolution").value = s.surface_resolution_m ?? 2.0;
    document.getElementById("set-surface-support").value = s.surface_support_radius_m ?? 4.0;
    document.getElementById("set-surface-min-angle").value = s.surface_min_ray_angle_deg ?? 2.0;
    document.getElementById("set-surface-max-gap").value = s.surface_max_ray_gap_m ?? 0.75;
    document.getElementById("set-surface-max-ties").value = s.surface_max_ties ?? 12000;
    document.getElementById("set-debug-layers").checked = Boolean(s.debug_layers);
    document.getElementById("set-use-cal-mem").checked = s.use_calibration_memory !== false;
    document.getElementById("set-auto-tune").checked = s.auto_tune_enabled !== false;
    document.getElementById("set-ba-mode").value = s.ba_mode || "3dof";
    document.getElementById("set-geometry-backend").value = s.geometry_backend || "internal";
    document.getElementById("set-colmap-dir").value = s.colmap_dir || "";
    document.getElementById("set-device").value = s.device || "auto";
    document.getElementById("set-tile-size").value = s.tile_size ?? 512;
    document.getElementById("set-reflection-mode").value = s.reflection_mode || "geometry";
    document.getElementById("set-panel-tilt").value = s.panel_tilt_deg ?? 20.0;
    document.getElementById("set-panel-azimuth").value = s.panel_azimuth_deg ?? 180.0;
    document.getElementById("set-emit-qa-layers").checked = s.emit_qa_layers !== false;
    document.getElementById("set-export-defects").checked = s.export_defects !== false;
    document.getElementById("set-dem-path").value = s.dem_path || "";
    document.getElementById("set-gcps-path").value = s.gcps_path || "";
    document.getElementById("set-start-frame").value = s.start_frame ?? 0;
    document.getElementById("set-overwrite-run").checked = Boolean(s.overwrite_run);
    document.getElementById("set-custom-run-id").value = s.custom_run_id || "";
    document.getElementById("set-dir-input").value = s.input_dir || "files/inputs";
    document.getElementById("set-dir-output").value = s.output_dir || "files/outputs";
    document.getElementById("set-dir-cache").value = s.cache_dir || "files/cache/decoded_hashed";
    document.getElementById("set-dir-profiles").value = s.profiles_dir || "files/calibration_profiles";
    document.getElementById("set-dir-models").value = s.models_dir || "files/models";
    document.getElementById("set-dir-parity").value = s.parity_samples_dir || "files/parity_samples";
    document.getElementById("set-origins").value = s.allowed_origins || "";
    document.getElementById("set-webhook").value = s.webhook_url || "";
    document.getElementById("set-token").value = session_token || API_TOKEN;

    const capList = document.getElementById("cap-list");
    if (capList) {
      capList.innerHTML = "";
      const caps = [
        ["Rust Engine", c.engine_ready],
        ["DJI SDK", c.dji_sdk_ready],
        ["GDAL", c.gdal_ready],
        ["rio-cogeo", c.rio_cogeo_ready],
        [`ONNX Models (${c.onnx_models_found})`, c.onnx_models_found > 0],
      ];
      for (const [label, ok] of caps) {
        const span = document.createElement("span");
        span.className = ok ? "state-ok" : "meta-text";
        span.textContent = `${ok ? "✓" : "○"} ${label}`;
        capList.appendChild(span);
      }
    }
  }
  if (aRes.ok) {
    const { endpoints } = await aRes.json();
    renderTableRows(
      document.getElementById("apis-tbody"),
      endpoints.map((ep) => [
        { text: ep.method, className: "mono" },
        { text: ep.path, className: "mono" },
        ep.description,
      ]),
      "No API endpoints registered.",
      3
    );
  }
}

document.getElementById("open-settings-btn").addEventListener("click", () => {
  settingsMsg.textContent = "";
  loadSettingsAndApis();
});

document.getElementById("set-dev-mode").addEventListener("change", (e) => {
  document.getElementById("dev-controls-section").hidden = !e.target.checked;
});

// --- Workspace Folder / File Browser Modal ---
const fbDialog = document.getElementById("folder-browser-dialog");
const fbTitle = document.getElementById("fb-title");
const fbUpBtn = document.getElementById("fb-up-btn");
const fbBreadcrumbs = document.getElementById("fb-breadcrumbs");
const fbList = document.getElementById("fb-list");
const fbMkdirRow = document.getElementById("fb-mkdir-row");
const fbNewFolderName = document.getElementById("fb-new-folder-name");
const fbStatus = document.getElementById("fb-status");
const fbSelectBtn = document.getElementById("fb-select-btn");

let fbTargetInput = null;
let fbMode = "dir";
let fbCurrentPath = "files";
let fbParentPath = null;
let fbSelectedFile = null;

async function loadBrowsePath(targetPath) {
  fbStatus.textContent = "Loading…";
  const url = withToken(`/api/v1/fs/browse?path=${encodeURIComponent(targetPath || "files")}&mode=${fbMode}`);
  const res = await fetch(url, { headers: authHeaders() });
  const data = await res.json().catch(() => ({}));
  if (!res.ok || !data.ok) {
    fbStatus.textContent = data.error || `HTTP ${res.status}`;
    return;
  }
  fbCurrentPath = data.current;
  fbParentPath = data.parent;
  fbSelectedFile = null;
  fbUpBtn.disabled = !fbParentPath;
  fbMkdirRow.hidden = !(fbMode === "dir" && data.can_mkdir);
  fbSelectBtn.disabled = fbMode === "file";
  fbSelectBtn.textContent = fbMode === "file" ? "Select File" : "Select This Folder";
  fbStatus.textContent = fbCurrentPath;

  // Breadcrumb pills
  fbBreadcrumbs.innerHTML = "";
  const parts = fbCurrentPath === "." ? [] : fbCurrentPath.split("/");
  const makeCrumb = (label, p) => {
    const b = document.createElement("button");
    b.type = "button";
    b.className = "fb-crumb";
    b.textContent = label;
    b.addEventListener("click", () => loadBrowsePath(p));
    return b;
  };
  fbBreadcrumbs.appendChild(makeCrumb("root", "."));
  let acc = "";
  for (const part of parts) {
    acc = acc ? `${acc}/${part}` : part;
    const sep = document.createElement("span");
    sep.textContent = "/";
    fbBreadcrumbs.append(sep, makeCrumb(part, acc));
  }

  fbList.innerHTML = "";
  if (!data.directories.length && !data.files.length) {
    const empty = document.createElement("p");
    empty.className = "status-text";
    empty.style.margin = "0.75rem";
    empty.textContent = fbMode === "file" ? "No subfolders or files here." : "Empty folder.";
    fbList.appendChild(empty);
    return;
  }

  for (const d of data.directories) {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "fb-row";
    const name = document.createElement("span");
    name.textContent = `📁 ${d.name}`;
    const meta = document.createElement("span");
    meta.className = "fb-row-meta mono";
    meta.textContent = `${d.item_count} item${d.item_count === 1 ? "" : "s"}`;
    btn.append(name, meta);
    btn.addEventListener("click", () => loadBrowsePath(d.path));
    fbList.appendChild(btn);
  }
  for (const f of data.files) {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "fb-row";
    const name = document.createElement("span");
    name.className = "mono";
    name.textContent = f.name;
    const meta = document.createElement("span");
    meta.className = "fb-row-meta mono";
    meta.textContent = fmtBytes(f.size);
    btn.append(name, meta);
    btn.addEventListener("click", () => {
      fbSelectedFile = f.path;
      fbSelectBtn.disabled = false;
      fbStatus.textContent = f.path;
      for (const n of fbList.children) n.classList.remove("is-selected");
      btn.classList.add("is-selected");
    });
    fbList.appendChild(btn);
  }
}

let fbOnSelectCallback = null;

for (const btn of document.querySelectorAll("[data-browse-target]")) {
  btn.addEventListener("click", () => {
    fbOnSelectCallback = null;
    fbTargetInput = document.getElementById(btn.dataset.browseTarget);
    fbMode = btn.dataset.browseMode === "file" ? "file" : "dir";
    fbTitle.textContent = fbMode === "file" ? "Browse Workspace File" : "Browse Workspace Folder";
    const startVal = (fbTargetInput?.value || "files").trim() || "files";
    fbDialog.showModal();
    loadBrowsePath(fbMode === "file" ? "files" : startVal);
  });
}

fbUpBtn?.addEventListener("click", () => {
  if (fbParentPath !== null) loadBrowsePath(fbParentPath);
});

fbSelectBtn?.addEventListener("click", () => {
  const chosen = fbMode === "file" ? fbSelectedFile : fbCurrentPath;
  if (fbOnSelectCallback && chosen) {
    const cb = fbOnSelectCallback;
    fbOnSelectCallback = null;
    fbDialog.close();
    cb(chosen);
    return;
  }
  if (fbTargetInput && chosen) {
    fbTargetInput.value = chosen;
    settingsMsg.textContent = `Selected: ${chosen} (click Save Settings to persist)`;
    showToast(`Selected ${chosen}`);
  }
  fbDialog.close();
});

document.getElementById("fb-mkdir-btn")?.addEventListener("click", async () => {
  const name = fbNewFolderName.value.trim();
  if (!name) return;
  const res = await fetch("/api/v1/fs/mkdir", {
    method: "POST",
    headers: { "Content-Type": "application/json", ...authHeaders() },
    body: JSON.stringify({ parent: fbCurrentPath, name }),
  });
  const data = await res.json().catch(() => ({}));
  if (res.ok && data.ok) {
    fbNewFolderName.value = "";
    showToast(`Created ${data.path}`);
    await loadBrowsePath(data.path);
  } else {
    fbStatus.textContent = data.error || `HTTP ${res.status}`;
  }
});

document.getElementById("settings-upload-folder-btn")?.addEventListener("click", () => {
  document.getElementById("settings-dialog")?.close();
  setAppTab("upload");
  document.getElementById("folder-input")?.click();
});

for (const btn of document.querySelectorAll("[data-open-dir]")) {
  btn.addEventListener("click", async () => {
    const res = await fetch("/api/v1/tools/open-folder", {
      method: "POST",
      headers: { "Content-Type": "application/json", ...authHeaders() },
      body: JSON.stringify({ key: btn.dataset.openDir }),
    });
    const data = await res.json().catch(() => ({}));
    settingsMsg.textContent = res.ok ? `Opened: ${data.opened}` : (data.error || `HTTP ${res.status}`);
    if (!res.ok) showToast("Use Browse… to navigate folders in the browser");
  });
}

function readNumOrUndefined(id, isInt = false) {
  const raw = document.getElementById(id).value;
  const val = isInt ? Number.parseInt(raw, 10) : Number.parseFloat(raw);
  return Number.isFinite(val) ? val : undefined;
}

document.getElementById("save-settings-btn").addEventListener("click", async () => {
  const payload = {
    emissivity: readNumOrUndefined("set-emissivity"),
    reflected_temp_c: readNumOrUndefined("set-reflected"),
    humidity_pct: readNumOrUndefined("set-humidity"),
    distance_m: readNumOrUndefined("set-distance"),
    fx_nominal: readNumOrUndefined("set-fx"),
    k1: readNumOrUndefined("set-k1"),
    gps_gate_m: readNumOrUndefined("set-gps-gate"),
    workers: readNumOrUndefined("set-workers", true),
    seam_blend_px: readNumOrUndefined("set-seam-px", true),
    gsd_default: readNumOrUndefined("set-gsd"),
    dji_irp_exe: document.getElementById("set-dji-sdk").value.trim(),
    correct_offsets: document.getElementById("set-correct-offsets").checked,
    developer_mode: document.getElementById("set-dev-mode").checked,
    cross_strip_gate_m: readNumOrUndefined("set-cross-gate"),
    max_features: readNumOrUndefined("set-max-features", true),
    ties_per_pair: readNumOrUndefined("set-ties-per-pair", true),
    matcher: document.getElementById("set-matcher").value,
    camera_model: document.getElementById("set-camera-model").value || "auto",
    fx_source: document.getElementById("set-fx-source").value || "auto",
    surface_model: document.getElementById("set-surface-model").value || "sparse-3d",
    surface_resolution_m: readNumOrUndefined("set-surface-resolution"),
    surface_support_radius_m: readNumOrUndefined("set-surface-support"),
    surface_min_ray_angle_deg: readNumOrUndefined("set-surface-min-angle"),
    surface_max_ray_gap_m: readNumOrUndefined("set-surface-max-gap"),
    surface_max_ties: readNumOrUndefined("set-surface-max-ties", true),
    debug_layers: document.getElementById("set-debug-layers").checked,
    use_calibration_memory: document.getElementById("set-use-cal-mem").checked,
    auto_tune_enabled: document.getElementById("set-auto-tune").checked,
    ba_mode: document.getElementById("set-ba-mode").value || "3dof",
    geometry_backend: document.getElementById("set-geometry-backend").value || "internal",
    colmap_dir: document.getElementById("set-colmap-dir").value.trim(),
    device: document.getElementById("set-device").value || "auto",
    tile_size: readNumOrUndefined("set-tile-size", true),
    reflection_mode: document.getElementById("set-reflection-mode").value || "geometry",
    panel_tilt_deg: readNumOrUndefined("set-panel-tilt"),
    panel_azimuth_deg: readNumOrUndefined("set-panel-azimuth"),
    emit_qa_layers: document.getElementById("set-emit-qa-layers").checked,
    export_defects: document.getElementById("set-export-defects").checked,
    dem_path: document.getElementById("set-dem-path").value.trim(),
    gcps_path: document.getElementById("set-gcps-path").value.trim(),
    start_frame: readNumOrUndefined("set-start-frame", true),
    overwrite_run: document.getElementById("set-overwrite-run").checked,
    custom_run_id: document.getElementById("set-custom-run-id").value.trim(),
    input_dir: document.getElementById("set-dir-input").value.trim(),
    output_dir: document.getElementById("set-dir-output").value.trim(),
    cache_dir: document.getElementById("set-dir-cache").value.trim(),
    profiles_dir: document.getElementById("set-dir-profiles").value.trim(),
    models_dir: document.getElementById("set-dir-models").value.trim(),
    parity_samples_dir: document.getElementById("set-dir-parity").value.trim(),
    allowed_origins: document.getElementById("set-origins").value.trim(),
    webhook_url: document.getElementById("set-webhook").value.trim(),
  };
  const res = await fetch("/api/v1/settings", {
    method: "POST",
    headers: { "Content-Type": "application/json", ...authHeaders() },
    body: JSON.stringify(payload),
  });
  if (res.ok) {
    settingsMsg.textContent = "Settings saved.";
    await loadSettingsAndApis();
  } else {
    const err = await res.json().catch(() => ({ error: `HTTP ${res.status}` }));
    settingsMsg.textContent = `Save failed: ${err.error}`;
  }
});

document.getElementById("copy-token-btn").addEventListener("click", async () => {
  await copyText(document.getElementById("set-token").value);
  const msg = document.getElementById("token-copy-msg");
  msg.textContent = "Copied.";
  setTimeout(() => { msg.textContent = ""; }, 1800);
});

// --- Toast Helper ---
function showToast(message) {
  const region = document.getElementById("toast-region");
  if (!region) return;
  const el = document.createElement("div");
  el.className = "toast";
  el.textContent = message;
  region.appendChild(el);
  setTimeout(() => {
    el.classList.add("is-leaving");
    setTimeout(() => el.remove(), 220);
  }, 2200);
}

// --- Showcase CTAs, Hero Layer Pills & Interactive Split-Curtain Slider ---
for (const btn of document.querySelectorAll("[data-hero-layer]")) {
  btn.addEventListener("click", () => {
    heroLayer = btn.dataset.heroLayer;
    for (const b of document.querySelectorAll("[data-hero-layer]")) {
      b.classList.toggle("active", b.dataset.heroLayer === heroLayer);
    }
    const run = (appState?.runs || []).find((r) => r.id === heroRunId);
    if (run) updateHeroPreview(run);
  });
}

const splitStage = document.getElementById("hero-split-stage");
const splitHandle = document.getElementById("hero-split-handle");
if (splitStage && splitHandle) {
  let splitDragging = false;
  let splitRaf = 0;
  let lastClientX = 0;

  const updateFromClientX = () => {
    splitRaf = 0;
    const rect = splitStage.getBoundingClientRect();
    if (rect.width > 0) setSplitPercent(((lastClientX - rect.left) / rect.width) * 100);
  };

  splitStage.addEventListener("pointerdown", (e) => {
    if (e.target.closest("#hero-plate-open")) return;
    if (heroLayer !== "split") {
      openFeaturedInRuns();
      return;
    }
    splitDragging = true;
    lastClientX = e.clientX;
    splitStage.setPointerCapture(e.pointerId);
    updateFromClientX();
  });
  splitStage.addEventListener("pointermove", (e) => {
    if (!splitDragging) return;
    lastClientX = e.clientX;
    if (!splitRaf) splitRaf = requestAnimationFrame(updateFromClientX);
  });
  const endSplit = () => { splitDragging = false; };
  splitStage.addEventListener("pointerup", endSplit);
  splitStage.addEventListener("pointercancel", endSplit);

  splitHandle.addEventListener("keydown", (e) => {
    if (e.key === "ArrowLeft") { e.preventDefault(); setSplitPercent(splitPct - 4); }
    if (e.key === "ArrowRight") { e.preventDefault(); setSplitPercent(splitPct + 4); }
    if (e.key === "Home") { e.preventDefault(); setSplitPercent(4); }
    if (e.key === "End") { e.preventDefault(); setSplitPercent(96); }
  });
}

// Residual quantile pill switcher
for (const btn of document.querySelectorAll("[data-res-mode]")) {
  btn.addEventListener("click", () => {
    resMode = btn.dataset.resMode;
    for (const b of document.querySelectorAll("[data-res-mode]")) {
      b.classList.toggle("active", b.dataset.resMode === resMode);
    }
    if (appState?.runs) renderResidualChart(appState.runs);
  });
}

// Guardrail category filter pills
for (const btn of document.querySelectorAll("[data-guard-filter]")) {
  btn.addEventListener("click", () => {
    const filter = btn.dataset.guardFilter;
    for (const b of document.querySelectorAll("[data-guard-filter]")) {
      b.classList.toggle("active", b.dataset.guardFilter === filter);
    }
    for (const item of document.querySelectorAll("#guardrails-list > div")) {
      item.hidden = filter !== "all" && item.dataset.guardCat !== filter;
    }
  });
}

const openFeaturedInRuns = () => {
  if (heroRunId && appState?.runs?.some((r) => r.id === heroRunId)) {
    selectRun(heroRunId);
    switchView(heroLayer === "measured" ? "measured" : "blend");
  }
  setAppTab("runs");
};
document.getElementById("hero-open-runs").addEventListener("click", openFeaturedInRuns);
document.getElementById("hero-plate-open").addEventListener("click", openFeaturedInRuns);
document.getElementById("hero-open-glare").addEventListener("click", () => setAppTab("tools"));
document.getElementById("hero-open-cal").addEventListener("click", () => setAppTab("calibration"));
document.getElementById("sc-open-tools").addEventListener("click", () => setAppTab("tools"));

// --- Command Palette (Cmd+K / Ctrl+K) ---
const cmdkDialog = document.getElementById("cmdk-dialog");
const cmdkInput = document.getElementById("cmdk-input");
const cmdkList = document.getElementById("cmdk-list");
const cmdkCount = document.getElementById("cmdk-count");
let cmdkItems = [];
let cmdkIndex = 0;

function getCommands() {
  const base = [
    { title: "Overview Showcase", sub: "Hero comparison, residual proof & architecture", tag: "VIEW", run: () => setAppTab("overview") },
    { title: "Runs & Live Viewer", sub: "Interactive pan/zoom thermal orthomosaic console", tag: "VIEW", run: () => setAppTab("runs") },
    { title: "Upload Flight Folder", sub: "Stream DJI R-JPEG frames & inspect XMP tags", tag: "VIEW", run: () => setAppTab("upload") },
    { title: "Calibration & Auto-Tune", sub: "Quality gates & EMA camera profile learning", tag: "VIEW", run: () => setAppTab("calibration") },
    { title: "Solar Glare Simulator", sub: "NOAA solar elevation & specular panel reflection", tag: "TOOL", run: () => setAppTab("tools") },
    { title: "Supported Sensors Registry", sub: "DJI & FLIR thermal sensor parity status", tag: "VIEW", run: () => setAppTab("sensors") },
    { title: "Toggle Dark / Light Theme", sub: "Switch interface color palette", tag: "THEME", run: () => themeToggle.click() },
    { title: "Open Settings", sub: "Radiometry, solver, folders & CORS", tag: "MODAL", run: () => document.getElementById("settings-dialog")?.showModal() },
    { title: "View Run Manifest JSON", sub: "Inspect active run metadata sidecar", tag: "MODAL", run: () => document.getElementById("manifest-dialog")?.showModal() },
    { title: "Run Contract Self-Test", sub: "Verify ortho-core geometry contracts", tag: "RUN", run: () => { setAppTab("runs"); document.getElementById("run-test-btn")?.click(); showToast("Started contract self-test"); } },
  ];
  const runCmds = (appState?.runs || []).map((r) => ({
    title: `Inspect ${r.id}`,
    sub: `${fmtNum(r.manifest?.frames_ingested)} frames · ${r.quality_gates?.all_passed ? "gates pass" : "gate fail"}`,
    tag: "FLIGHT",
    run: () => {
      selectRun(r.id);
      switchView(r.has_blend ? "blend" : "measured");
      setAppTab("runs");
      showToast(`Loaded ${r.id}`);
    },
  }));
  return [...runCmds, ...base];
}

function renderCmdk() {
  const q = cmdkInput.value.trim().toLowerCase();
  const all = getCommands();
  cmdkItems = q
    ? all.filter((c) => `${c.title} ${c.sub} ${c.tag}`.toLowerCase().includes(q))
    : all;
  if (cmdkIndex >= cmdkItems.length) cmdkIndex = 0;
  cmdkList.innerHTML = "";
  cmdkCount.textContent = `${cmdkItems.length} command${cmdkItems.length === 1 ? "" : "s"}`;

  if (!cmdkItems.length) {
    const li = document.createElement("li");
    li.className = "cmdk-empty";
    li.textContent = "No matching commands.";
    cmdkList.appendChild(li);
    return;
  }

  cmdkItems.forEach((item, idx) => {
    const li = document.createElement("li");
    li.className = "cmdk-item";
    li.setAttribute("role", "option");
    li.setAttribute("aria-selected", String(idx === cmdkIndex));
    const left = document.createElement("div");
    left.className = "cmdk-item-left";
    const t = document.createElement("span");
    t.className = "cmdk-item-title";
    t.textContent = item.title;
    const s = document.createElement("span");
    s.className = "cmdk-item-sub";
    s.textContent = item.sub;
    left.append(t, s);
    const pill = document.createElement("span");
    pill.className = "pill pill-neutral mono";
    pill.textContent = item.tag;
    li.append(left, pill);
    li.addEventListener("pointermove", () => {
      if (cmdkIndex !== idx) {
        cmdkIndex = idx;
        for (const [i, node] of [...cmdkList.children].entries()) {
          node.setAttribute("aria-selected", String(i === idx));
        }
      }
    });
    li.addEventListener("click", () => {
      cmdkDialog.close();
      item.run();
    });
    cmdkList.appendChild(li);
    if (idx === cmdkIndex) li.scrollIntoView({ block: "nearest" });
  });
}

function openCmdk() {
  if (!cmdkDialog) return;
  if (cmdkDialog.open) { cmdkDialog.close(); return; }
  cmdkInput.value = "";
  cmdkIndex = 0;
  renderCmdk();
  cmdkDialog.showModal();
  cmdkInput.focus();
}

document.getElementById("open-cmdk-btn")?.addEventListener("click", openCmdk);
cmdkInput?.addEventListener("input", () => { cmdkIndex = 0; renderCmdk(); });
cmdkInput?.addEventListener("keydown", (e) => {
  if (e.key === "ArrowDown") {
    e.preventDefault();
    cmdkIndex = (cmdkIndex + 1) % Math.max(1, cmdkItems.length);
    renderCmdk();
  } else if (e.key === "ArrowUp") {
    e.preventDefault();
    cmdkIndex = (cmdkIndex - 1 + Math.max(1, cmdkItems.length)) % Math.max(1, cmdkItems.length);
    renderCmdk();
  } else if (e.key === "Enter" && cmdkItems[cmdkIndex]) {
    e.preventDefault();
    const chosen = cmdkItems[cmdkIndex];
    cmdkDialog.close();
    chosen.run();
  }
});

document.addEventListener("keydown", (e) => {
  if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "k") {
    e.preventDefault();
    openCmdk();
  }
});

// Show toast when theme switches or manifest copies
themeToggle.addEventListener("click", () => {
  const mode = document.documentElement.getAttribute("data-theme");
  showToast(`Switched to ${mode} theme`);
  if (typeof scheduleMapDraw === "function") scheduleMapDraw();
});
document.getElementById("copy-manifest-btn")?.addEventListener("click", () => showToast("Manifest JSON copied"));
document.getElementById("copy-token-btn")?.addEventListener("click", () => showToast("API token copied"));

window.addEventListener("hashchange", () => {
  const h = location.hash.replace(/^#/, "");
  if (h) setAppTab(h, false);
});

// --- Processing Profiles (Pix4D-style), KML/GeoJSON Boundary & Frame Selection ---
const FRAMES_PAGE_SIZE = 150;
let activeProcessingProfile = "thermal_balanced";
let activeBoundary = null;
let framesState = {
  datasetId: "",
  frames: [],
  filter: "all",
  search: "",
  page: 0,
  loading: false,
  dirty: false,
  qualityRunning: false,
  mapMode: "boundary",
  showTracks: true,
};
let mapView = { scale: 1, panX: 0, panY: 0, baseBounds: null, dotHits: [] };
let mapRafPending = false;

const bndFileInput = document.getElementById("boundary-file-input");
const bndClearBtn = document.getElementById("boundary-clear-btn");
const bndPills = document.getElementById("boundary-pills");
const bndStatus = document.getElementById("boundary-status");
const framesDsSelect = document.getElementById("frames-dataset-select");
const framesSearchInput = document.getElementById("frames-search-input");
const framesSaveBtn = document.getElementById("frames-save-btn");
const framesQualityBtn = document.getElementById("frames-quality-btn");
const framesTickInsideBtn = document.getElementById("frames-tick-inside-btn");
const framesUntickBlurryBtn = document.getElementById("frames-untick-blurry-btn");
const framesSummaryPills = document.getElementById("frames-summary-pills");
const framesTbody = document.getElementById("frames-selection-tbody");
const framesMasterCheck = document.getElementById("frames-master-check");
const framesPager = document.getElementById("frames-pager");
const framesPagerInfo = document.getElementById("frames-pager-info");
const mapCanvas = document.getElementById("boundary-map-canvas");
const mapEmpty = document.getElementById("boundary-map-empty");
const mapTooltip = document.getElementById("boundary-map-tooltip");

// Processing profile presets (instant zero-latency sync)
for (const btn of document.querySelectorAll("#processing-profile-pills [data-profile]")) {
  btn.addEventListener("click", () => {
    activeProcessingProfile = btn.dataset.profile;
    for (const b of document.querySelectorAll("#processing-profile-pills [data-profile]")) {
      b.classList.toggle("is-active", b === btn);
    }
    const gsdEl = document.getElementById("gsd-select");
    const limEl = document.getElementById("limit-select");
    if (gsdEl && btn.dataset.gsd) gsdEl.value = btn.dataset.gsd;
    if (limEl && btn.dataset.limit) limEl.value = btn.dataset.limit;
    showToast(`Profile: ${btn.textContent} (${btn.dataset.gsd} m/px)`);
  });
}

function syncProfilePillsFromSelects() {
  const gsdVal = Number(document.getElementById("gsd-select")?.value).toFixed(2);
  const limVal = String(document.getElementById("limit-select")?.value ?? "");
  let matched = "custom";
  for (const b of document.querySelectorAll("#processing-profile-pills [data-profile]")) {
    const hit = Number(b.dataset.gsd).toFixed(2) === gsdVal && String(b.dataset.limit) === limVal;
    b.classList.toggle("is-active", hit);
    if (hit) matched = b.dataset.profile;
  }
  activeProcessingProfile = matched;
}
document.getElementById("gsd-select")?.addEventListener("change", syncProfilePillsFromSelects);
document.getElementById("limit-select")?.addEventListener("change", syncProfilePillsFromSelects);

document.getElementById("rail-load-boundary-btn")?.addEventListener("click", () => {
  setAppTab("upload");
  bndFileInput?.click();
});
document.getElementById("rail-review-frames-btn")?.addEventListener("click", () => {
  setAppTab("upload");
  const dsId = datasetSelect.value;
  if (dsId && framesDsSelect) {
    framesDsSelect.value = dsId;
    if (framesState.datasetId !== dsId) loadDatasetFrames(dsId);
  }
  setTimeout(() => {
    document.getElementById("boundary-frames-panel")?.scrollIntoView({ behavior: "smooth", block: "start" });
  }, 40);
});

function syncFramesDatasetDropdown() {
  if (!framesDsSelect) return;
  const datasets = appState?.datasets || [];
  const prev = framesDsSelect.value || framesState.datasetId;
  framesDsSelect.innerHTML = "";
  if (!datasets.length) {
    const opt = document.createElement("option");
    opt.value = "";
    opt.textContent = "No uploaded datasets";
    framesDsSelect.appendChild(opt);
    return;
  }
  for (const ds of datasets) {
    const opt = document.createElement("option");
    opt.value = ds.id;
    opt.textContent = `${ds.display_name || ds.id} (${ds.count})`;
    framesDsSelect.appendChild(opt);
  }
  if (prev && [...framesDsSelect.options].some((o) => o.value === prev)) {
    framesDsSelect.value = prev;
  }
}

function pointInRingClient(lon, lat, ring) {
  let inside = false;
  for (let i = 0, j = ring.length - 1; i < ring.length; j = i++) {
    const xi = ring[i][0], yi = ring[i][1];
    const xj = ring[j][0], yj = ring[j][1];
    const hit = yi > lat !== yj > lat && lon < ((xj - xi) * (lat - yi)) / (yj - yi) + xi;
    if (hit) inside = !inside;
  }
  return inside;
}

function pointInBoundaryClient(lon, lat, boundary) {
  if (!boundary?.polygons?.length || lon == null || lat == null) return null;
  for (const poly of boundary.polygons) {
    if (!pointInRingClient(lon, lat, poly.outer)) continue;
    let inHole = false;
    for (const h of poly.holes || []) {
      if (pointInRingClient(lon, lat, h)) { inHole = true; break; }
    }
    if (!inHole) return true;
  }
  return false;
}

function recomputeBoundaryMembership() {
  for (const f of framesState.frames) {
    if (!activeBoundary) {
      f.inside_boundary = null;
    } else if (f.latitude != null && f.longitude != null) {
      f.inside_boundary = pointInBoundaryClient(f.longitude, f.latitude, activeBoundary);
    } else {
      f.inside_boundary = null;
    }
  }
}

function haversineMeters(lat1, lon1, lat2, lon2) {
  const R = 6371008.8;
  const toRad = Math.PI / 180;
  const dLat = (lat2 - lat1) * toRad;
  const dLon = (lon2 - lon1) * toRad;
  const a = Math.sin(dLat / 2) ** 2 + Math.cos(lat1 * toRad) * Math.cos(lat2 * toRad) * Math.sin(dLon / 2) ** 2;
  return 2 * R * Math.atan2(Math.sqrt(a), Math.sqrt(1 - a));
}

function calcMedian(vals) {
  if (!vals.length) return null;
  const s = [...vals].sort((a, b) => a - b);
  const mid = Math.floor(s.length / 2);
  return s.length % 2 ? s[mid] : (s[mid - 1] + s[mid]) / 2;
}

function updatePhotogrammetryKpis() {
  const strip = document.getElementById("photogram-strip");
  if (!strip) return;
  const geo = framesState.frames.filter((f) => f.latitude != null && f.longitude != null);
  const alts = framesState.frames.map((f) => f.relative_altitude_m).filter((v) => Number.isFinite(v) && v > 1);
  const scored = framesState.frames.filter((f) => typeof f.quality_score === "number");
  const blurry = scored.filter((f) => f.quality_score < 0.5).length;

  strip.hidden = framesState.frames.length === 0 && !activeBoundary;
  if (strip.hidden) return;

  const medAlt = calcMedian(alts);
  document.getElementById("pg-alt").textContent = medAlt != null ? `${medAlt.toFixed(1)} m` : "—";

  // Camera-aware thermal & RGB HFOV (falls back honestly to M3T 40.6° thermal baseline)
  const sampleFrame = framesState.frames.find((f) => f.model) || framesState.frames[0] || {};
  const sampleModel = String(sampleFrame.model || "").toUpperCase();
  const isRgbFrame = sampleFrame.modality === "rgb" || activeSensorMode === "rgb";
  let hfovDeg = isRgbFrame ? 69.0 : 40.6;
  let refWidth = framesState.frames.find((f) => f.width)?.width || (isRgbFrame ? 4000 : 640);
  let refHeight = framesState.frames.find((f) => f.height)?.height || (isRgbFrame ? 3000 : 512);
  if (sampleModel.includes("H30T") && isRgbFrame) { hfovDeg = 70.6; }
  else if (sampleModel.includes("H30T")) { hfovDeg = 45.2; if (!framesState.frames.find((f) => f.width)) { refWidth = 1280; refHeight = 1024; } }
  else if (sampleModel.includes("P4RTK") || sampleModel.includes("FC6310")) { hfovDeg = 73.7; }
  else if (sampleModel.includes("M3E") || (isRgbFrame && (sampleModel.includes("M3T") || sampleModel.includes("M30T")))) { hfovDeg = 72.3; }
  else if (isRgbFrame && sampleModel.includes("H20T")) { hfovDeg = 71.3; }
  else if (sampleModel.includes("XT2") || sampleModel.includes("WIRIS")) { hfovDeg = 45.0; }
  else if (sampleModel.includes("ADVANCED")) { hfovDeg = 31.8; }
  const hfovRad = (hfovDeg * Math.PI) / 180;
  const aspect = refWidth > 0 ? refHeight / refWidth : 0.8;
  const estGsdM = medAlt != null ? (2 * medAlt * Math.tan(hfovRad / 2)) / refWidth : null;
  const estFootprintM = medAlt != null ? 2 * medAlt * Math.tan(hfovRad / 2) * aspect : null;
  document.getElementById("pg-gsd").textContent = estGsdM != null ? `~${(estGsdM * 100).toFixed(1)} cm/px` : "—";

  if (geo.length >= 2) {
    let minLat = Infinity, maxLat = -Infinity, minLon = Infinity, maxLon = -Infinity;
    for (const f of geo) {
      if (f.latitude < minLat) minLat = f.latitude;
      if (f.latitude > maxLat) maxLat = f.latitude;
      if (f.longitude < minLon) minLon = f.longitude;
      if (f.longitude > maxLon) maxLon = f.longitude;
    }
    const midLat = (minLat + maxLat) / 2;
    const wM = haversineMeters(midLat, minLon, midLat, maxLon);
    const hM = haversineMeters(minLat, minLon, maxLat, minLon);
    document.getElementById("pg-span").textContent = `${Math.round(wM)} × ${Math.round(hM)} m`;

    const ordered = [...geo].sort((a, b) => {
      if (a.captured_iso_utc && b.captured_iso_utc) return a.captured_iso_utc.localeCompare(b.captured_iso_utc);
      return a.relative_path.localeCompare(b.relative_path);
    });
    const steps = [];
    for (let i = 1; i < ordered.length; i += 1) {
      const d = haversineMeters(ordered[i - 1].latitude, ordered[i - 1].longitude, ordered[i].latitude, ordered[i].longitude);
      if (d > 0.2 && d < 250) steps.push(d);
    }
    const medStep = calcMedian(steps);
    document.getElementById("pg-spacing").textContent = medStep != null ? `${medStep.toFixed(1)} m` : "—";
    if (medStep != null && estFootprintM != null && estFootprintM > 0) {
      const ov = Math.max(0, Math.min(99, (1 - medStep / estFootprintM) * 100));
      document.getElementById("pg-overlap").textContent = `~${ov.toFixed(0)}%`;
    } else {
      document.getElementById("pg-overlap").textContent = "—";
    }
  } else {
    document.getElementById("pg-span").textContent = "—";
    document.getElementById("pg-spacing").textContent = "—";
    document.getElementById("pg-overlap").textContent = "—";
  }

  document.getElementById("pg-blurry").textContent = scored.length ? `${blurry} / ${scored.length}` : "Not run";
  if (framesUntickBlurryBtn) framesUntickBlurryBtn.disabled = blurry === 0;
}

function syncSelectionRailPills() {
  const bndPill = document.getElementById("rail-boundary-pill");
  const frmPill = document.getElementById("rail-frames-pill");
  if (bndPill) {
    if (activeBoundary) {
      bndPill.className = "pill pill-ok mono";
      bndPill.textContent = `${activeBoundary.format.toUpperCase()} · ${activeBoundary.area_ha} ha`;
    } else {
      bndPill.className = "pill pill-neutral mono";
      bndPill.textContent = "None";
    }
  }
  if (frmPill) {
    const activeDs = datasetSelect.value;
    if (framesState.frames.length > 0 && framesState.datasetId === activeDs) {
      const ticked = framesState.frames.filter((f) => f.selected).length;
      frmPill.className = ticked === 0 ? "pill pill-fail mono" : "pill pill-accent mono";
      frmPill.textContent = `${ticked} / ${framesState.frames.length}`;
    } else {
      frmPill.className = "pill pill-neutral mono";
      frmPill.textContent = "All frames";
    }
  }
  const cpPill = document.getElementById("rail-cp-pill");
  if (cpPill && typeof cpState !== "undefined") {
    const gcp = cpState.points.filter((p) => p.kind === "GCP").length;
    const mtp = cpState.points.filter((p) => p.kind === "MTP").length;
    cpPill.className = (gcp || mtp) ? "pill pill-tech mono" : "pill pill-neutral mono";
    cpPill.textContent = `${gcp} / ${mtp}`;
  }
}

function renderBoundaryPills() {
  if (!bndPills) return;
  bndPills.innerHTML = "";
  if (!activeBoundary) {
    bndPills.hidden = true;
    if (bndClearBtn) bndClearBtn.hidden = true;
    if (framesTickInsideBtn) framesTickInsideBtn.disabled = true;
    syncSelectionRailPills();
    return;
  }
  const items = [
    ["FORMAT", activeBoundary.format.toUpperCase(), "pill-accent"],
    ["FILE", activeBoundary.filename || "boundary", "pill-neutral"],
    ["POLYGONS", String(activeBoundary.polygon_count), "pill-tech"],
    ["VERTICES", String(activeBoundary.vertex_count), "pill-tech"],
    ["AREA", `${activeBoundary.area_ha} ha`, "pill-ok"],
  ];
  if (activeBoundary.hole_count > 0) items.push(["HOLES", String(activeBoundary.hole_count), "pill-warn"]);
  if (activeBoundary.saved_path) items.push(["PATH", activeBoundary.saved_path, "pill-neutral"]);
  for (const [k, v, cls] of items) {
    const span = document.createElement("span");
    span.className = `pill ${cls} mono`;
    span.textContent = `${k}: ${v}`;
    bndPills.appendChild(span);
  }
  bndPills.hidden = false;
  if (bndClearBtn) bndClearBtn.hidden = false;
  if (framesTickInsideBtn) framesTickInsideBtn.disabled = false;
  syncSelectionRailPills();
}

function getFilteredFrames() {
  const q = framesState.search.trim().toLowerCase();
  return framesState.frames.filter((f) => {
    if (framesState.filter === "ticked" && !f.selected) return false;
    if (framesState.filter === "unticked" && f.selected) return false;
    if (framesState.filter === "inside" && f.inside_boundary !== true) return false;
    if (framesState.filter === "outside" && f.inside_boundary !== false) return false;
    if (framesState.filter === "blurry" && !(typeof f.quality_score === "number" && f.quality_score < 0.5)) return false;
    if (framesState.filter === "nogps" && f.latitude != null && f.longitude != null) return false;
    if (q) {
      return f.name.toLowerCase().includes(q)
        || f.workspace_path.toLowerCase().includes(q)
        || f.relative_path.toLowerCase().includes(q);
    }
    return true;
  });
}

function renderFramesTable() {
  if (!framesTbody) return;
  const all = framesState.frames;
  const filtered = getFilteredFrames();
  const totalPages = Math.max(1, Math.ceil(filtered.length / FRAMES_PAGE_SIZE));
  if (framesState.page >= totalPages) framesState.page = totalPages - 1;
  const start = framesState.page * FRAMES_PAGE_SIZE;
  const slice = filtered.slice(start, start + FRAMES_PAGE_SIZE);

  // Summary pills
  if (framesSummaryPills) {
    framesSummaryPills.innerHTML = "";
    const ticked = all.filter((f) => f.selected).length;
    const inside = all.filter((f) => f.inside_boundary === true).length;
    const outside = all.filter((f) => f.inside_boundary === false).length;
    const noGps = all.filter((f) => f.latitude == null || f.longitude == null).length;
    const pills = [
      [`TICKED: ${ticked} / ${all.length}`, ticked === 0 && all.length > 0 ? "pill-fail" : "pill-accent"],
    ];
    if (activeBoundary) {
      pills.push([`INSIDE: ${inside}`, "pill-ok"]);
      pills.push([`OUTSIDE: ${outside}`, outside > 0 ? "pill-warn" : "pill-neutral"]);
    }
    if (noGps > 0) pills.push([`NO GPS: ${noGps}`, "pill-neutral"]);
    if (framesState.dirty) pills.push(["UNSAVED", "pill-warn"]);
    for (const [text, cls] of pills) {
      const s = document.createElement("span");
      s.className = `pill ${cls} mono`;
      s.textContent = text;
      framesSummaryPills.appendChild(s);
    }
  }

  if (framesSaveBtn) framesSaveBtn.disabled = !all.length;
  if (framesQualityBtn) framesQualityBtn.disabled = !all.length || framesState.qualityRunning;
  syncSelectionRailPills();
  updatePhotogrammetryKpis();

  if (framesMasterCheck) {
    const visTicked = filtered.filter((f) => f.selected).length;
    framesMasterCheck.checked = filtered.length > 0 && visTicked === filtered.length;
    framesMasterCheck.indeterminate = visTicked > 0 && visTicked < filtered.length;
  }

  framesTbody.innerHTML = "";
  if (!all.length) {
    const tr = document.createElement("tr");
    const td = document.createElement("td");
    td.colSpan = 7;
    td.className = "empty-cell";
    td.textContent = framesState.loading
      ? "Loading dataset frames & metadata…"
      : "Select or upload a flight dataset to inspect, tick/untick, and verify exact image paths.";
    tr.appendChild(td);
    framesTbody.appendChild(tr);
    if (framesPager) framesPager.hidden = true;
    return;
  }
  if (!slice.length) {
    const tr = document.createElement("tr");
    const td = document.createElement("td");
    td.colSpan = 7;
    td.className = "empty-cell";
    td.textContent = "No frames match the current filter.";
    tr.appendChild(td);
    framesTbody.appendChild(tr);
    if (framesPager) framesPager.hidden = true;
    return;
  }

  const frag = document.createDocumentFragment();
  for (const f of slice) {
    const tr = document.createElement("tr");
    if (!f.selected) tr.classList.add("is-unticked");

    // 1. Checkbox
    const tdCheck = document.createElement("td");
    tdCheck.className = "col-check";
    const cb = document.createElement("input");
    cb.type = "checkbox";
    cb.checked = f.selected;
    cb.setAttribute("aria-label", `Include ${f.workspace_path}`);
    cb.addEventListener("change", () => {
      f.selected = cb.checked;
      framesState.dirty = true;
      tr.classList.toggle("is-unticked", !f.selected);
      renderFramesTable();
      scheduleMapDraw();
    });
    tdCheck.appendChild(cb);

    // 2. Thumbnail
    const tdThumb = document.createElement("td");
    tdThumb.className = "col-thumb";
    const img = document.createElement("img");
    img.className = "frame-thumb";
    img.loading = "lazy";
    img.decoding = "async";
    img.alt = f.name;
    img.src = withToken(`/api/v1/datasets/${encodeURIComponent(framesState.datasetId)}/file?rel=${encodeURIComponent(f.relative_path)}`);
    img.addEventListener("error", () => { img.style.visibility = "hidden"; });
    tdThumb.appendChild(img);

    // 3. Full Image Path + Copy button
    const tdPath = document.createElement("td");
    const pathWrap = document.createElement("div");
    pathWrap.className = "frame-path-cell";
    const pathText = document.createElement("div");
    pathText.className = "frame-path-text";
    pathText.title = f.abs_path || f.workspace_path;
    const nameEl = document.createElement("span");
    nameEl.className = "frame-path-name mono";
    nameEl.textContent = f.name;
    const fullEl = document.createElement("span");
    fullEl.className = "frame-path-full mono";
    fullEl.textContent = f.workspace_path;
    pathText.append(nameEl, fullEl);
    const copyBtn = document.createElement("button");
    copyBtn.type = "button";
    copyBtn.className = "copy-path-btn mono";
    copyBtn.textContent = "Copy";
    copyBtn.title = "Copy exact image path";
    copyBtn.addEventListener("click", async () => {
      await copyText(f.workspace_path);
      showToast(`Copied ${f.workspace_path}`);
    });
    pathWrap.append(pathText, copyBtn);
    tdPath.appendChild(pathWrap);

    // 4. Boundary status
    const tdBnd = document.createElement("td");
    const bPill = document.createElement("span");
    if (!activeBoundary) {
      bPill.className = "pill pill-neutral mono";
      bPill.textContent = "—";
    } else if (f.latitude == null || f.longitude == null) {
      bPill.className = "pill pill-neutral mono";
      bPill.textContent = "No GPS";
    } else if (f.inside_boundary) {
      bPill.className = "pill pill-ok mono";
      bPill.textContent = "Inside";
    } else {
      bPill.className = "pill pill-warn mono";
      bPill.textContent = "Outside";
    }
    tdBnd.appendChild(bPill);

    // 5. Quality score (Metashape-style Laplacian sharpness)
    const tdQual = document.createElement("td");
    const qPill = document.createElement("span");
    if (typeof f.quality_score === "number") {
      const cls = f.quality_score >= 0.65 ? "pill-ok" : f.quality_score >= 0.5 ? "pill-warn" : "pill-fail";
      qPill.className = `pill ${cls} mono`;
      qPill.textContent = f.quality_score.toFixed(2);
    } else {
      qPill.className = "pill pill-neutral mono";
      qPill.textContent = "—";
    }
    tdQual.appendChild(qPill);

    // 6. GPS
    const tdGps = document.createElement("td");
    tdGps.className = "mono";
    tdGps.textContent = f.latitude != null ? `${f.latitude.toFixed(5)}, ${f.longitude.toFixed(5)}` : "—";

    // 7. Size / UTC
    const tdMeta = document.createElement("td");
    tdMeta.className = "mono";
    const timeStr = f.captured_iso_utc ? f.captured_iso_utc.slice(11, 19) + "Z" : "—";
    tdMeta.textContent = `${fmtBytes(f.size_bytes)} · ${timeStr}`;

    tr.append(tdCheck, tdThumb, tdPath, tdBnd, tdQual, tdGps, tdMeta);
    frag.appendChild(tr);
  }
  framesTbody.appendChild(frag);

  if (framesPager) {
    framesPager.hidden = filtered.length <= FRAMES_PAGE_SIZE;
    if (framesPagerInfo) {
      framesPagerInfo.textContent = `Showing ${start + 1}–${start + slice.length} of ${filtered.length} (page ${framesState.page + 1}/${totalPages})`;
    }
    document.getElementById("frames-prev-page").disabled = framesState.page === 0;
    document.getElementById("frames-next-page").disabled = framesState.page >= totalPages - 1;
  }
}

function fitMapBounds() {
  let minLon = Infinity, minLat = Infinity, maxLon = -Infinity, maxLat = -Infinity;
  if (activeBoundary?.polygons) {
    for (const p of activeBoundary.polygons) {
      for (const [lon, lat] of p.outer) {
        if (lon < minLon) minLon = lon;
        if (lon > maxLon) maxLon = lon;
        if (lat < minLat) minLat = lat;
        if (lat > maxLat) maxLat = lat;
      }
    }
  }
  for (const f of framesState.frames) {
    if (f.latitude == null || f.longitude == null) continue;
    if (f.longitude < minLon) minLon = f.longitude;
    if (f.longitude > maxLon) maxLon = f.longitude;
    if (f.latitude < minLat) minLat = f.latitude;
    if (f.latitude > maxLat) maxLat = f.latitude;
  }
  if (!Number.isFinite(minLon)) {
    mapView.baseBounds = null;
    return;
  }
  const dLon = Math.max(0.0002, (maxLon - minLon) * 0.14);
  const dLat = Math.max(0.0002, (maxLat - minLat) * 0.14);
  mapView.baseBounds = { minLon: minLon - dLon, maxLon: maxLon + dLon, minLat: minLat - dLat, maxLat: maxLat + dLat };
  mapView.scale = 1;
  mapView.panX = 0;
  mapView.panY = 0;
}

function scheduleMapDraw() {
  if (mapRafPending) return;
  mapRafPending = true;
  requestAnimationFrame(() => {
    mapRafPending = false;
    drawBoundaryMap();
  });
}

function drawBoundaryMap() {
  if (!mapCanvas) return;
  const rect = mapCanvas.getBoundingClientRect();
  const w = Math.max(240, Math.round(rect.width || 640));
  const h = Math.max(180, Math.round(rect.height || 360));
  const dpr = Math.min(2, window.devicePixelRatio || 1);
  if (mapCanvas.width !== Math.round(w * dpr) || mapCanvas.height !== Math.round(h * dpr)) {
    mapCanvas.width = Math.round(w * dpr);
    mapCanvas.height = Math.round(h * dpr);
  }
  const ctx = mapCanvas.getContext("2d");
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  ctx.clearRect(0, 0, w, h);

  const b = mapView.baseBounds;
  mapView.dotHits = [];
  if (mapEmpty) mapEmpty.hidden = Boolean(b);
  if (!b) return;

  const isLight = document.documentElement.getAttribute("data-theme") === "light";
  const gridCol = isLight ? "rgba(15, 41, 74, 0.08)" : "rgba(148, 163, 184, 0.12)";
  const mutedCol = isLight ? "#475569" : "#94a3b8";

  // Subtle equirectangular aspect correction
  const midLat = (b.minLat + b.maxLat) / 2;
  const cosLat = Math.max(0.15, Math.cos((midLat * Math.PI) / 180));
  const spanX = (b.maxLon - b.minLon) * cosLat;
  const spanY = b.maxLat - b.minLat;
  const pad = 20;
  const availW = w - pad * 2;
  const availH = h - pad * 2;
  const basePx = Math.min(availW / spanX, availH / spanY);
  const effPx = basePx * mapView.scale;
  const cxLon = (b.minLon + b.maxLon) / 2;
  const cxLat = (b.minLat + b.maxLat) / 2;

  const project = (lon, lat) => [
    w / 2 + (lon - cxLon) * cosLat * effPx + mapView.panX,
    h / 2 - (lat - cxLat) * effPx + mapView.panY,
  ];

  // Background grid
  ctx.strokeStyle = gridCol;
  ctx.lineWidth = 1;
  ctx.beginPath();
  for (let gx = 40; gx < w; gx += 48) { ctx.moveTo(gx, 0); ctx.lineTo(gx, h); }
  for (let gy = 40; gy < h; gy += 48) { ctx.moveTo(0, gy); ctx.lineTo(w, gy); }
  ctx.stroke();

  // Boundary polygons (outer rings + holes via evenodd)
  if (activeBoundary?.polygons?.length) {
    ctx.save();
    ctx.fillStyle = "rgba(249, 115, 22, 0.14)";
    ctx.strokeStyle = "#f97316";
    ctx.lineWidth = 2;
    ctx.beginPath();
    for (const poly of activeBoundary.polygons) {
      poly.outer.forEach(([lon, lat], idx) => {
        const [px, py] = project(lon, lat);
        if (idx === 0) ctx.moveTo(px, py); else ctx.lineTo(px, py);
      });
      ctx.closePath();
      for (const hole of poly.holes || []) {
        hole.forEach(([lon, lat], idx) => {
          const [px, py] = project(lon, lat);
          if (idx === 0) ctx.moveTo(px, py); else ctx.lineTo(px, py);
        });
        ctx.closePath();
      }
    }
    ctx.fill("evenodd");
    ctx.stroke();
    ctx.restore();
  }

  // Flight trackline (ordered by UTC timestamp or filename)
  const geo = framesState.frames.filter((f) => f.latitude != null && f.longitude != null);
  if (framesState.showTracks && geo.length >= 2) {
    const ordered = [...geo].sort((a, b) => {
      if (a.captured_iso_utc && b.captured_iso_utc) return a.captured_iso_utc.localeCompare(b.captured_iso_utc);
      return a.relative_path.localeCompare(b.relative_path);
    });
    ctx.save();
    ctx.strokeStyle = isLight ? "rgba(15, 41, 74, 0.32)" : "rgba(226, 232, 240, 0.25)";
    ctx.lineWidth = 1.25;
    ctx.setLineDash([4, 4]);
    ctx.beginPath();
    ordered.forEach((f, idx) => {
      const [px, py] = project(f.longitude, f.latitude);
      if (idx === 0) ctx.moveTo(px, py); else ctx.lineTo(px, py);
    });
    ctx.stroke();
    ctx.restore();
  }

  // Compute altitude range for Altitude mode
  const alts = geo.map((f) => f.relative_altitude_m).filter((v) => Number.isFinite(v));
  const minAlt = alts.length ? Math.min(...alts) : 0;
  const maxAlt = alts.length ? Math.max(...alts) : 1;

  // Frame camera dots
  for (const f of geo) {
    const [px, py] = project(f.longitude, f.latitude);
    const r = f.selected ? 4.5 : 3.7;
    let fill = "#f97316";
    if (!f.selected) {
      fill = "transparent";
    } else if (framesState.mapMode === "altitude" && f.relative_altitude_m != null) {
      const t = maxAlt > minAlt ? (f.relative_altitude_m - minAlt) / (maxAlt - minAlt) : 0.5;
      const hue = 210 - t * 180; // cool blue (low) -> warm orange (high)
      fill = `hsl(${hue.toFixed(0)} 85% 55%)`;
    } else if (framesState.mapMode === "quality") {
      if (typeof f.quality_score !== "number") fill = mutedCol;
      else if (f.quality_score >= 0.65) fill = "#10b981";
      else if (f.quality_score >= 0.5) fill = "#f59e0b";
      else fill = "#ef4444";
    } else if (activeBoundary && f.inside_boundary === false) {
      fill = "#ef4444";
    }

    ctx.beginPath();
    ctx.arc(px, py, r, 0, Math.PI * 2);
    if (f.selected) {
      ctx.fillStyle = fill;
      ctx.fill();
      ctx.strokeStyle = isLight ? "#ffffff" : "#07182e";
      ctx.lineWidth = 1.2;
      ctx.stroke();
    } else {
      ctx.strokeStyle = mutedCol;
      ctx.lineWidth = 1.5;
      ctx.stroke();
    }
    mapView.dotHits.push({ f, x: px, y: py, r: Math.max(7, r + 3) });
  }

  // Control Points (GCP triangles / Check Point diamonds)
  if (typeof cpState !== "undefined" && cpState.points.length > 0) {
    ctx.save();
    ctx.font = "600 9.5px ui-monospace, SFMono-Regular, monospace";
    for (const p of cpState.points) {
      if (p.kind !== "GCP" || p.lat == null || p.lon == null) continue;
      const [px, py] = project(p.lon, p.lat);
      if (p.role === "checkpoint") {
        ctx.fillStyle = "#f59e0b";
        ctx.strokeStyle = isLight ? "#0f172a" : "#ffffff";
        ctx.lineWidth = 1.2;
        ctx.beginPath();
        ctx.moveTo(px, py - 6.5);
        ctx.lineTo(px + 6, py);
        ctx.lineTo(px, py + 6.5);
        ctx.lineTo(px - 6, py);
        ctx.closePath();
        ctx.fill();
        ctx.stroke();
      } else {
        ctx.fillStyle = "#06b6d4";
        ctx.strokeStyle = isLight ? "#0f172a" : "#ffffff";
        ctx.lineWidth = 1.2;
        ctx.beginPath();
        ctx.moveTo(px, py - 7);
        ctx.lineTo(px + 6.5, py + 5);
        ctx.lineTo(px - 6.5, py + 5);
        ctx.closePath();
        ctx.fill();
        ctx.stroke();
      }
      ctx.fillStyle = isLight ? "#0f172a" : "#e2e8f0";
      ctx.fillText(p.id, px + 8, py + 3);
    }
    ctx.restore();
  }

  // North arrow & metric scale bar
  ctx.save();
  ctx.fillStyle = mutedCol;
  ctx.font = "600 10px ui-monospace, SFMono-Regular, monospace";
  ctx.fillText("N ↑", w - 30, 18);
  // Exact WGS84 meridional arc length per degree of latitude at midLat
  const midLatRad = (midLat * Math.PI) / 180;
  const metersPerDegLat = 111132.92 - 559.82 * Math.cos(2 * midLatRad) + 1.175 * Math.cos(4 * midLatRad);
  const targetPx = 70;
  const rawMeters = (targetPx / effPx) * metersPerDegLat;
  const niceSteps = [5, 10, 20, 50, 100, 200, 500, 1000, 2000, 5000];
  const barM = niceSteps.find((s) => s >= rawMeters * 0.6) || niceSteps[niceSteps.length - 1];
  const barPx = Math.min(120, (barM / metersPerDegLat) * effPx);
  ctx.strokeStyle = mutedCol;
  ctx.lineWidth = 2;
  ctx.beginPath();
  ctx.moveTo(12, h - 14);
  ctx.lineTo(12 + barPx, h - 14);
  ctx.stroke();
  ctx.fillText(barM >= 1000 ? `${barM / 1000} km` : `${barM} m`, 12, h - 20);
  ctx.restore();
}

function updateMapLegend() {
  const el = document.getElementById("map-legend");
  if (!el) return;
  el.innerHTML = "";
  const items = framesState.mapMode === "quality"
    ? [["ldot-ok", "≥0.65"], ["ldot-warn", "0.50–0.64"], ["ldot-out", "<0.50"]]
    : framesState.mapMode === "altitude"
      ? [["ldot-in", "High Alt"], ["ldot-off", "Unticked"]]
      : [["ldot-in", "Ticked"], ["ldot-out", "Outside"], ["ldot-off", "Unticked"]];
  for (const [cls, label] of items) {
    const span = document.createElement("span");
    span.className = "legend-dot-item";
    const i = document.createElement("i");
    i.className = `ldot ${cls}`;
    span.append(i, document.createTextNode(label));
    el.appendChild(span);
  }
}

async function applyParsedBoundary(payload) {
  bndStatus.textContent = "Parsing boundary polygon…";
  try {
    const res = await postJson("/api/v1/boundary/parse", payload);
    activeBoundary = res;
    recomputeBoundaryMembership();
    renderBoundaryPills();
    fitMapBounds();
    renderFramesTable();
    scheduleMapDraw();
    const inside = framesState.frames.filter((f) => f.inside_boundary === true).length;
    const outside = framesState.frames.filter((f) => f.inside_boundary === false).length;
    bndStatus.textContent = framesState.frames.length
      ? `Loaded ${res.format.toUpperCase()} (${res.polygon_count} polygon${res.polygon_count === 1 ? "" : "s"}, ${res.area_ha} ha). ${inside} inside · ${outside} outside boundary. Click "Tick Inside Only" to exclude outside frames.`
      : `Loaded ${res.format.toUpperCase()} (${res.polygon_count} polygon${res.polygon_count === 1 ? "" : "s"}, ${res.area_ha} ha). Upload or select a dataset to match frames against this boundary.`;
    showToast(`Boundary loaded: ${res.area_ha} ha`);
  } catch (err) {
    bndStatus.textContent = `Boundary error: ${err.message}`;
    showToast(`Boundary error: ${err.message}`);
  }
}

async function loadDatasetFrames(datasetId) {
  if (!datasetId) {
    framesState.datasetId = "";
    framesState.frames = [];
    renderFramesTable();
    fitMapBounds();
    scheduleMapDraw();
    return;
  }
  framesState.datasetId = datasetId;
  framesState.loading = true;
  framesState.dirty = false;
  framesState.page = 0;
  renderFramesTable();
  try {
    const body = activeBoundary ? { boundary: { polygons: activeBoundary.polygons, format: activeBoundary.format, filename: activeBoundary.filename } } : {};
    const res = await postJson(`/api/v1/datasets/${encodeURIComponent(datasetId)}/frames`, body);
    framesState.frames = res.frames || [];
    if (!activeBoundary && res.boundary) {
      activeBoundary = res.boundary;
      renderBoundaryPills();
      bndStatus.textContent = `Restored saved ${res.boundary.format.toUpperCase()} boundary (${res.boundary.area_ha} ha) for ${res.dataset_name}.`;
    } else if (activeBoundary) {
      recomputeBoundaryMembership();
    }
    fitMapBounds();
    showToast(`Loaded ${framesState.frames.length} frame path(s)`);
  } catch (err) {
    bndStatus.textContent = `Could not load frames: ${err.message}`;
  } finally {
    framesState.loading = false;
    renderFramesTable();
    scheduleMapDraw();
    if (typeof loadControlPoints === "function") loadControlPoints(datasetId);
  }
}

async function estimateFrameQualities() {
  if (!framesState.frames.length || framesState.qualityRunning) return;
  framesState.qualityRunning = true;
  framesQualityBtn.disabled = true;
  const origText = framesQualityBtn.textContent;
  const off = document.createElement("canvas");
  off.width = 96;
  off.height = 96;
  const ctx = off.getContext("2d", { willReadFrequently: true });

  const scoreOne = (f) => new Promise((resolve) => {
    const img = new Image();
    img.crossOrigin = "anonymous";
    img.onload = () => {
      try {
        ctx.drawImage(img, 0, 0, 96, 96);
        const { data } = ctx.getImageData(0, 0, 96, 96);
        const gray = new Float32Array(96 * 96);
        for (let i = 0; i < gray.length; i += 1) {
          gray[i] = 0.299 * data[i * 4] + 0.587 * data[i * 4 + 1] + 0.114 * data[i * 4 + 2];
        }
        // 3x3 Laplacian variance mapped cleanly onto [0, 1] sharpness scale
        let sum = 0, sumSq = 0, count = 0;
        for (let y = 1; y < 95; y += 1) {
          for (let x = 1; x < 95; x += 1) {
            const idx = y * 96 + x;
            const lap = -4 * gray[idx] + gray[idx - 1] + gray[idx + 1] + gray[idx - 96] + gray[idx + 96];
            sum += lap;
            sumSq += lap * lap;
            count += 1;
          }
        }
        const mean = sum / count;
        const variance = Math.max(0, sumSq / count - mean * mean);
        // Sigmoid-like soft cap: variance ~450 maps to ~0.78, blurry (<120) maps <0.50
        f.quality_score = Number(Math.min(1, Math.sqrt(variance) / 28).toFixed(3));
      } catch {
        f.quality_score = null;
      }
      resolve();
    };
    img.onerror = () => { f.quality_score = null; resolve(); };
    img.src = withToken(`/api/v1/datasets/${encodeURIComponent(framesState.datasetId)}/file?rel=${encodeURIComponent(f.relative_path)}`);
  });

  try {
    const batch = 6;
    for (let i = 0; i < framesState.frames.length; i += batch) {
      await Promise.all(framesState.frames.slice(i, i + batch).map(scoreOne));
      framesQualityBtn.textContent = `Scoring ${Math.min(i + batch, framesState.frames.length)}/${framesState.frames.length}`;
      // Yield to paint loop so UI never stutters
      await new Promise((r) => setTimeout(r, 0));
    }
    const blurry = framesState.frames.filter((f) => typeof f.quality_score === "number" && f.quality_score < 0.5).length;
    showToast(`Quality estimated: ${blurry} blurry frame(s) flagged`);
  } finally {
    framesState.qualityRunning = false;
    framesQualityBtn.textContent = origText;
    renderFramesTable();
    scheduleMapDraw();
  }
}

// Boundary button events
document.getElementById("boundary-upload-btn")?.addEventListener("click", () => bndFileInput?.click());
bndFileInput?.addEventListener("change", async () => {
  const file = bndFileInput.files?.[0];
  bndFileInput.value = "";
  if (!file) return;
  const text = await file.text();
  await applyParsedBoundary({ content: text, filename: file.name });
});
document.getElementById("boundary-browse-btn")?.addEventListener("click", () => {
  fbTargetInput = null;
  fbMode = "file";
  fbTitle.textContent = "Select KML / GeoJSON Boundary";
  fbOnSelectCallback = (chosenPath) => applyParsedBoundary({ workspace_path: chosenPath });
  fbDialog.showModal();
  loadBrowsePath("files");
});
bndClearBtn?.addEventListener("click", () => {
  activeBoundary = null;
  recomputeBoundaryMembership();
  renderBoundaryPills();
  bndStatus.textContent = "Boundary cleared. All frames are eligible unless unticked below.";
  fitMapBounds();
  renderFramesTable();
  scheduleMapDraw();
  showToast("Boundary cleared");
});

// Frame selection controls
framesDsSelect?.addEventListener("change", () => loadDatasetFrames(framesDsSelect.value));
framesSearchInput?.addEventListener("input", () => {
  framesState.search = framesSearchInput.value;
  framesState.page = 0;
  renderFramesTable();
});
for (const btn of document.querySelectorAll("#frames-filter-pills [data-frame-filter]")) {
  btn.addEventListener("click", () => {
    framesState.filter = btn.dataset.frameFilter;
    framesState.page = 0;
    for (const b of document.querySelectorAll("#frames-filter-pills [data-frame-filter]")) {
      b.classList.toggle("is-active", b === btn);
    }
    renderFramesTable();
  });
}
framesMasterCheck?.addEventListener("change", () => {
  const target = framesMasterCheck.checked;
  for (const f of getFilteredFrames()) f.selected = target;
  framesState.dirty = true;
  renderFramesTable();
  scheduleMapDraw();
});
document.getElementById("frames-tick-all-btn")?.addEventListener("click", () => {
  for (const f of getFilteredFrames()) f.selected = true;
  framesState.dirty = true;
  renderFramesTable();
  scheduleMapDraw();
});
document.getElementById("frames-untick-all-btn")?.addEventListener("click", () => {
  for (const f of getFilteredFrames()) f.selected = false;
  framesState.dirty = true;
  renderFramesTable();
  scheduleMapDraw();
});
framesTickInsideBtn?.addEventListener("click", () => {
  if (!activeBoundary) return;
  let kept = 0;
  for (const f of framesState.frames) {
    f.selected = f.inside_boundary === true;
    if (f.selected) kept += 1;
  }
  framesState.dirty = true;
  renderFramesTable();
  scheduleMapDraw();
  showToast(`Ticked ${kept} frame(s) inside boundary`);
});
framesUntickBlurryBtn?.addEventListener("click", () => {
  let dropped = 0;
  for (const f of framesState.frames) {
    if (typeof f.quality_score === "number" && f.quality_score < 0.5 && f.selected) {
      f.selected = false;
      dropped += 1;
    }
  }
  framesState.dirty = true;
  renderFramesTable();
  scheduleMapDraw();
  showToast(`Unticked ${dropped} blurry frame(s)`);
});
document.getElementById("frames-invert-btn")?.addEventListener("click", () => {
  for (const f of getFilteredFrames()) f.selected = !f.selected;
  framesState.dirty = true;
  renderFramesTable();
  scheduleMapDraw();
});
framesQualityBtn?.addEventListener("click", estimateFrameQualities);
framesSaveBtn?.addEventListener("click", async () => {
  if (!framesState.datasetId) return;
  const selected = framesState.frames.filter((f) => f.selected).map((f) => f.relative_path);
  const excluded = framesState.frames.filter((f) => !f.selected).map((f) => f.relative_path);
  try {
    const res = await postJson(`/api/v1/datasets/${encodeURIComponent(framesState.datasetId)}/selection`, {
      selected_frames: selected,
      excluded_frames: excluded,
      boundary_path: activeBoundary?.saved_path || activeBoundary?.workspace_path || null,
    });
    framesState.dirty = false;
    renderFramesTable();
    showToast(`Saved ${selected.length}/${framesState.frames.length} ticked frames (${res.saved_to})`);
  } catch (err) {
    showToast(`Save failed: ${err.message}`);
  }
});
document.getElementById("frames-prev-page")?.addEventListener("click", () => {
  framesState.page = Math.max(0, framesState.page - 1);
  renderFramesTable();
});
document.getElementById("frames-next-page")?.addEventListener("click", () => {
  framesState.page += 1;
  renderFramesTable();
});

// Map interaction (color modes, trackline toggle, fit, zoom, pan, click dot to toggle)
for (const btn of document.querySelectorAll("#map-color-pills [data-map-mode]")) {
  btn.addEventListener("click", () => {
    framesState.mapMode = btn.dataset.mapMode;
    for (const b of document.querySelectorAll("#map-color-pills [data-map-mode]")) {
      b.classList.toggle("is-active", b === btn);
    }
    updateMapLegend();
    scheduleMapDraw();
  });
}
document.getElementById("map-tracks-toggle")?.addEventListener("click", (e) => {
  framesState.showTracks = !framesState.showTracks;
  e.currentTarget.classList.toggle("is-active", framesState.showTracks);
  e.currentTarget.setAttribute("aria-pressed", String(framesState.showTracks));
  scheduleMapDraw();
});
document.getElementById("map-fit-btn")?.addEventListener("click", () => {
  fitMapBounds();
  scheduleMapDraw();
});

if (mapCanvas) {
  let drag = null;
  mapCanvas.addEventListener("wheel", (e) => {
    if (!mapView.baseBounds) return;
    e.preventDefault();
    const factor = e.deltaY < 0 ? 1.18 : 1 / 1.18;
    mapView.scale = Math.max(0.4, Math.min(20, mapView.scale * factor));
    scheduleMapDraw();
  }, { passive: false });
  mapCanvas.addEventListener("pointerdown", (e) => {
    drag = { x: e.clientX, y: e.clientY, panX: mapView.panX, panY: mapView.panY, moved: false };
    mapCanvas.setPointerCapture(e.pointerId);
  });
  mapCanvas.addEventListener("pointermove", (e) => {
    const rect = mapCanvas.getBoundingClientRect();
    const mx = e.clientX - rect.left;
    const my = e.clientY - rect.top;
    if (drag) {
      const dx = e.clientX - drag.x;
      const dy = e.clientY - drag.y;
      if (Math.abs(dx) + Math.abs(dy) > 4) drag.moved = true;
      mapView.panX = drag.panX + dx;
      mapView.panY = drag.panY + dy;
      scheduleMapDraw();
      if (mapTooltip) mapTooltip.hidden = true;
      return;
    }
    const hit = mapView.dotHits.find((d) => Math.hypot(mx - d.x, my - d.y) <= d.r);
    if (hit && mapTooltip) {
      const f = hit.f;
      const lines = [
        f.workspace_path,
        `${f.selected ? "TICKED" : "UNTICKED"}${activeBoundary ? (f.inside_boundary ? " · INSIDE" : " · OUTSIDE") : ""}`,
        f.latitude != null ? `${f.latitude.toFixed(5)}, ${f.longitude.toFixed(5)}` : "",
        f.relative_altitude_m != null ? `Alt ${f.relative_altitude_m.toFixed(1)} m` : "",
        typeof f.quality_score === "number" ? `Quality ${f.quality_score.toFixed(2)}` : "",
      ].filter(Boolean);
      mapTooltip.textContent = lines.join("\n");
      mapTooltip.style.whiteSpace = "pre-line";
      mapTooltip.style.left = `${Math.min(rect.width - 210, Math.max(8, mx + 12))}px`;
      mapTooltip.style.top = `${Math.min(rect.height - 80, Math.max(8, my - 10))}px`;
      mapTooltip.hidden = false;
    } else if (mapTooltip) {
      mapTooltip.hidden = true;
    }
  });
  mapCanvas.addEventListener("pointerup", (e) => {
    if (!drag) return;
    const wasClick = !drag.moved;
    drag = null;
    if (wasClick) {
      const rect = mapCanvas.getBoundingClientRect();
      const mx = e.clientX - rect.left;
      const my = e.clientY - rect.top;
      const hit = mapView.dotHits.find((d) => Math.hypot(mx - d.x, my - d.y) <= d.r);
      if (hit) {
        hit.f.selected = !hit.f.selected;
        framesState.dirty = true;
        renderFramesTable();
        scheduleMapDraw();
        showToast(`${hit.f.selected ? "Ticked" : "Unticked"} ${hit.f.name}`);
      }
    }
  });
  mapCanvas.addEventListener("pointerleave", () => { if (mapTooltip) mapTooltip.hidden = true; });
  window.addEventListener("resize", () => { if (activeTab === "upload") scheduleMapDraw(); });
}

// --- Control Points (GCP & MTP) + Crosshair Image Marker ---
let cpState = {
  datasetId: "",
  points: [],
  savedPath: null,
  dirty: false,
  activeMarkPointIdx: -1,
};

const cpTbody = document.getElementById("cp-tbody");
const cpSummaryPills = document.getElementById("cp-summary-pills");
const cpStatus = document.getElementById("cp-status");
const cpSaveBtn = document.getElementById("cp-save-btn");
const cpExportBtn = document.getElementById("cp-export-csv-btn");
const cpCsvInput = document.getElementById("cp-csv-input");
const markCpDialog = document.getElementById("mark-cp-dialog");
const markCpTitle = document.getElementById("mark-cp-title");
const markCpFrameSelect = document.getElementById("mark-cp-frame-select");
const markCpCoords = document.getElementById("mark-cp-coords");
const markCpCanvas = document.getElementById("mark-cp-canvas");
const markCpMarksList = document.getElementById("mark-cp-marks-list");
const markCpStatus = document.getElementById("mark-cp-status");
let markActiveImage = null;

function renderControlPoints() {
  if (!cpTbody) return;
  const pts = cpState.points;
  const gcpCtrl = pts.filter((p) => p.kind === "GCP" && p.role === "control").length;
  const gcpCheck = pts.filter((p) => p.kind === "GCP" && p.role === "checkpoint").length;
  const mtps = pts.filter((p) => p.kind === "MTP").length;
  const totalMarks = pts.reduce((s, p) => s + (p.marks?.length || 0), 0);

  if (cpSummaryPills) {
    cpSummaryPills.innerHTML = "";
    const pills = [
      [`GCP CONTROL: ${gcpCtrl}`, gcpCtrl > 0 ? "pill-ok" : "pill-neutral"],
      [`CHECKPOINTS: ${gcpCheck}`, gcpCheck > 0 ? "pill-warn" : "pill-neutral"],
      [`MTP: ${mtps}`, mtps > 0 ? "pill-tech" : "pill-neutral"],
      [`IMAGE MARKS: ${totalMarks}`, totalMarks > 0 ? "pill-accent" : "pill-neutral"],
    ];
    if (cpState.dirty) pills.push(["UNSAVED", "pill-warn"]);
    for (const [text, cls] of pills) {
      const s = document.createElement("span");
      s.className = `pill ${cls} mono`;
      s.textContent = text;
      cpSummaryPills.appendChild(s);
    }
  }

  if (cpSaveBtn) cpSaveBtn.disabled = !cpState.datasetId || (!pts.length && !cpState.savedPath && !cpState.dirty);
  if (cpExportBtn) cpExportBtn.disabled = !pts.length;
  syncSelectionRailPills();

  cpTbody.innerHTML = "";
  if (!pts.length) {
    const tr = document.createElement("tr");
    const td = document.createElement("td");
    td.colSpan = 9;
    td.className = "empty-cell";
    td.textContent = 'No GCPs or MTPs yet. Click "+ Add GCP", "+ Add MTP", or "Import CSV".';
    tr.appendChild(td);
    cpTbody.appendChild(tr);
    return;
  }

  const frag = document.createDocumentFragment();
  pts.forEach((p, idx) => {
    const tr = document.createElement("tr");

    // Label
    const tdId = document.createElement("td");
    const idIn = document.createElement("input");
    idIn.className = "input cp-input mono";
    idIn.value = p.id;
    idIn.addEventListener("change", () => {
      p.id = idIn.value.trim() || p.id;
      cpState.dirty = true;
      renderControlPoints();
      scheduleMapDraw();
    });
    tdId.appendChild(idIn);

    // Type pill
    const tdType = document.createElement("td");
    const typePill = document.createElement("span");
    typePill.className = `pill ${p.kind === "GCP" ? "pill-accent" : "pill-tech"} mono`;
    typePill.textContent = p.kind;
    tdType.appendChild(typePill);

    // Role
    const tdRole = document.createElement("td");
    if (p.kind === "GCP") {
      const sel = document.createElement("select");
      sel.className = "input cp-input";
      for (const [val, label] of [["control", "Control"], ["checkpoint", "Check Pt"]]) {
        const o = document.createElement("option");
        o.value = val;
        o.textContent = label;
        sel.appendChild(o);
      }
      sel.value = p.role === "checkpoint" ? "checkpoint" : "control";
      sel.addEventListener("change", () => {
        p.role = sel.value;
        cpState.dirty = true;
        renderControlPoints();
        scheduleMapDraw();
      });
      tdRole.appendChild(sel);
    } else {
      tdRole.className = "meta-text mono";
      tdRole.textContent = "Tie only";
    }

    // Helper for numeric cell
    const numCell = (key, placeholder) => {
      const td = document.createElement("td");
      if (p.kind !== "GCP") {
        td.className = "meta-text mono";
        td.textContent = "—";
        return td;
      }
      const inp = document.createElement("input");
      inp.type = "number";
      inp.step = "any";
      inp.className = "input cp-input cp-input-num mono";
      inp.placeholder = placeholder;
      inp.value = p[key] != null ? String(p[key]) : "";
      inp.addEventListener("change", () => {
        const raw = inp.value.trim();
        const num = raw === "" ? null : Number(raw);
        if (num !== null && !Number.isFinite(num)) {
          showToast(`Invalid number for ${key}`);
          inp.value = p[key] != null ? String(p[key]) : "";
          return;
        }
        if (key === "lat" && num !== null && (num < -90 || num > 90)) {
          showToast("Latitude must be between -90° and 90°");
          inp.value = p[key] != null ? String(p[key]) : "";
          return;
        }
        if (key === "lon" && num !== null && (num < -180 || num > 180)) {
          showToast("Longitude must be between -180° and 180°");
          inp.value = p[key] != null ? String(p[key]) : "";
          return;
        }
        p[key] = num;
        cpState.dirty = true;
        renderControlPoints();
        scheduleMapDraw();
      });
      td.appendChild(inp);
      return td;
    };

    const tdLat = numCell("lat", "e.g. 21.2201");
    const tdLon = numCell("lon", "e.g. -102.06");
    const tdElev = numCell("elevation_m", "meters");

    // Vertical datum (strictly honest!)
    const tdDatum = document.createElement("td");
    if (p.kind === "GCP") {
      const sel = document.createElement("select");
      sel.className = "input cp-input";
      for (const [val, label] of [
        ["ellipsoidal_wgs84", "Ellipsoidal (WGS84)"],
        ["orthometric_egm96", "Orthometric (EGM96)"],
        ["local", "Local Site"],
      ]) {
        const o = document.createElement("option");
        o.value = val;
        o.textContent = label;
        sel.appendChild(o);
      }
      sel.value = p.datum || "ellipsoidal_wgs84";
      sel.addEventListener("change", () => {
        p.datum = sel.value;
        cpState.dirty = true;
        renderControlPoints();
      });
      tdDatum.appendChild(sel);
    } else {
      tdDatum.className = "meta-text mono";
      tdDatum.textContent = "—";
    }

    // Marks count
    const tdMarks = document.createElement("td");
    const mPill = document.createElement("span");
    const mc = p.marks?.length || 0;
    mPill.className = `pill ${mc >= 2 ? "pill-ok" : mc === 1 ? "pill-warn" : "pill-neutral"} mono`;
    mPill.textContent = `${mc} img`;
    tdMarks.appendChild(mPill);

    // Actions
    const tdAct = document.createElement("td");
    const actRow = document.createElement("div");
    actRow.className = "cp-actions-row";
    const markBtn = document.createElement("button");
    markBtn.type = "button";
    markBtn.className = "btn btn-ghost btn-small";
    markBtn.textContent = "Mark Image…";
    markBtn.addEventListener("click", () => openMarkDialog(idx));
    const delBtn = document.createElement("button");
    delBtn.type = "button";
    delBtn.className = "btn btn-danger btn-small";
    delBtn.textContent = "Delete";
    delBtn.addEventListener("click", () => {
      cpState.points.splice(idx, 1);
      cpState.dirty = true;
      renderControlPoints();
      scheduleMapDraw();
    });
    actRow.append(markBtn, delBtn);
    tdAct.appendChild(actRow);

    tr.append(tdId, tdType, tdRole, tdLat, tdLon, tdElev, tdDatum, tdMarks, tdAct);
    frag.appendChild(tr);
  });
  cpTbody.appendChild(frag);
}

async function loadControlPoints(datasetId) {
  if (!datasetId) {
    cpState = { datasetId: "", points: [], savedPath: null, dirty: false, activeMarkPointIdx: -1 };
    renderControlPoints();
    return;
  }
  cpState.datasetId = datasetId;
  try {
    const res = await fetch(withToken(`/api/v1/datasets/${encodeURIComponent(datasetId)}/control-points`), { headers: authHeaders() });
    const data = await res.json().catch(() => ({}));
    if (res.ok && data.ok) {
      cpState.points = data.points || [];
      cpState.savedPath = data.saved_to || null;
      cpState.dirty = false;
      if (cpStatus && cpState.points.length) {
        cpStatus.textContent = `Loaded ${cpState.points.length} saved control point(s) from ${data.saved_to}.`;
      }
    }
  } catch {
    // keep empty gracefully
  }
  renderControlPoints();
  scheduleMapDraw();
}

function drawMarkCanvas() {
  if (!markCpCanvas || !markActiveImage) return;
  const img = markActiveImage;
  const nw = img.naturalWidth || 640;
  const nh = img.naturalHeight || 480;
  markCpCanvas.width = nw;
  markCpCanvas.height = nh;
  const ctx = markCpCanvas.getContext("2d");
  ctx.drawImage(img, 0, 0, nw, nh);

  const p = cpState.points[cpState.activeMarkPointIdx];
  const curRel = markCpFrameSelect.value;
  if (!p || !curRel) return;
  for (const m of p.marks || []) {
    if (m.frame_path !== curRel) continue;
    ctx.save();
    const markR = Math.max(8, Math.round(nw / 60));
    const arm = Math.round(markR * 1.45);
    ctx.strokeStyle = "#f97316";
    ctx.lineWidth = Math.max(2, nw / 280);
    ctx.beginPath();
    ctx.arc(m.u_px, m.v_px, markR, 0, Math.PI * 2);
    ctx.moveTo(m.u_px - arm, m.v_px);
    ctx.lineTo(m.u_px + arm, m.v_px);
    ctx.moveTo(m.u_px, m.v_px - arm);
    ctx.lineTo(m.u_px, m.v_px + arm);
    ctx.stroke();
    ctx.fillStyle = "#ffffff";
    ctx.font = `700 ${Math.max(12, Math.round(nw / 42))}px ui-monospace, monospace`;
    ctx.fillText(p.id, m.u_px + markR + 6, m.v_px - Math.round(markR * 0.6));
    ctx.restore();
  }
}

function renderMarkChips() {
  if (!markCpMarksList) return;
  markCpMarksList.innerHTML = "";
  const p = cpState.points[cpState.activeMarkPointIdx];
  if (!p) return;
  for (const [mIdx, m] of (p.marks || []).entries()) {
    const chip = document.createElement("span");
    chip.className = "pill pill-tech mono cp-mark-chip";
    chip.textContent = `${m.frame_path.split("/").pop()} (${m.u_px}, ${m.v_px})`;
    const xBtn = document.createElement("button");
    xBtn.type = "button";
    xBtn.textContent = "✕";
    xBtn.title = "Remove mark";
    xBtn.addEventListener("click", () => {
      p.marks.splice(mIdx, 1);
      cpState.dirty = true;
      renderMarkChips();
      drawMarkCanvas();
      renderControlPoints();
    });
    chip.appendChild(xBtn);
    markCpMarksList.appendChild(chip);
  }
}

function loadMarkFrame(relPath) {
  if (!relPath || !framesState.datasetId) return;
  const img = new Image();
  img.onload = () => {
    markActiveImage = img;
    drawMarkCanvas();
    if (markCpStatus) markCpStatus.textContent = `${relPath} (${img.naturalWidth}×${img.naturalHeight}px) — click target center to drop mark.`;
  };
  img.onerror = () => {
    if (markCpStatus) markCpStatus.textContent = `Could not load image preview for ${relPath}.`;
  };
  img.src = withToken(`/api/v1/datasets/${encodeURIComponent(framesState.datasetId)}/file?rel=${encodeURIComponent(relPath)}`);
}

function openMarkDialog(pointIdx) {
  const p = cpState.points[pointIdx];
  if (!p || !markCpDialog) return;
  if (!framesState.frames.length) {
    showToast("Load or upload a flight dataset first to mark images");
    return;
  }
  cpState.activeMarkPointIdx = pointIdx;
  markCpTitle.textContent = `Mark ${p.id} (${p.kind})`;
  markCpFrameSelect.innerHTML = "";
  for (const f of framesState.frames) {
    const opt = document.createElement("option");
    opt.value = f.relative_path;
    opt.textContent = f.workspace_path;
    markCpFrameSelect.appendChild(opt);
  }
  if (p.marks?.length) markCpFrameSelect.value = p.marks[0].frame_path;
  renderMarkChips();
  markCpDialog.showModal();
  loadMarkFrame(markCpFrameSelect.value);
}

markCpFrameSelect?.addEventListener("change", () => loadMarkFrame(markCpFrameSelect.value));
markCpCanvas?.addEventListener("click", (e) => {
  const p = cpState.points[cpState.activeMarkPointIdx];
  if (!p || !markActiveImage) return;
  const rect = markCpCanvas.getBoundingClientRect();
  const u = ((e.clientX - rect.left) / rect.width) * markCpCanvas.width;
  const v = ((e.clientY - rect.top) / rect.height) * markCpCanvas.height;
  const rel = markCpFrameSelect.value;
  p.marks = (p.marks || []).filter((m) => m.frame_path !== rel);
  p.marks.push({ frame_path: rel, u_px: Number(u.toFixed(1)), v_px: Number(v.toFixed(1)) });
  cpState.dirty = true;
  markCpCoords.textContent = `u=${u.toFixed(1)} px, v=${v.toFixed(1)} px`;
  renderMarkChips();
  drawMarkCanvas();
  renderControlPoints();
  showToast(`Marked ${p.id} at (${u.toFixed(0)}, ${v.toFixed(0)})`);
});

document.getElementById("cp-add-gcp-btn")?.addEventListener("click", () => {
  const n = cpState.points.filter((p) => p.kind === "GCP").length + 1;
  cpState.points.push({
    id: `GCP-${String(n).padStart(2, "0")}`,
    kind: "GCP",
    role: "control",
    lat: null,
    lon: null,
    elevation_m: null,
    datum: "ellipsoidal_wgs84",
    marks: [],
  });
  cpState.dirty = true;
  renderControlPoints();
});
document.getElementById("cp-add-mtp-btn")?.addEventListener("click", () => {
  const n = cpState.points.filter((p) => p.kind === "MTP").length + 1;
  cpState.points.push({
    id: `MTP-${String(n).padStart(2, "0")}`,
    kind: "MTP",
    role: "tie",
    lat: null,
    lon: null,
    elevation_m: null,
    datum: null,
    marks: [],
  });
  cpState.dirty = true;
  renderControlPoints();
});

document.getElementById("cp-import-csv-btn")?.addEventListener("click", () => cpCsvInput?.click());
cpCsvInput?.addEventListener("change", async () => {
  const file = cpCsvInput.files?.[0];
  cpCsvInput.value = "";
  if (!file) return;
  const text = await file.text();
  const lines = text.split(/\r?\n/).map((l) => l.trim()).filter(Boolean);
  if (!lines.length) return;
  const firstParts = lines[0].split(/[,\t;]+/).map((s) => s.trim().toLowerCase());
  const hasHeader = firstParts.some((s) => /^(name|label|id|point|kind|type|lat|latitude|lon|lng|longitude|elev|elevation|elevation_m|z|alt|datum|role)$/.test(s));
  const colIdx = (re, fallback = -1) => {
    if (!hasHeader) return fallback;
    const found = firstParts.findIndex((h) => re.test(h));
    return found >= 0 ? found : -1;
  };
  const parseOptNum = (raw) => {
    if (raw === undefined || raw === null) return null;
    const s = String(raw).trim();
    if (s === "") return null;
    const n = Number(s);
    return Number.isFinite(n) ? n : null;
  };
  const validDatum = (raw) => {
    const d = String(raw || "").trim().toLowerCase();
    return d === "orthometric_egm96" || d === "local" ? d : "ellipsoidal_wgs84";
  };

  const nameIdx = hasHeader ? colIdx(/^(name|label|id|point)$/, 0) : 0;
  const kindIdx = hasHeader ? colIdx(/^(kind|type)$/) : -1;
  const latIdx = hasHeader ? colIdx(/^(lat|latitude)$/) : 1;
  const lonIdx = hasHeader ? colIdx(/^(lon|lng|longitude)$/) : 2;
  const elevIdx = hasHeader ? colIdx(/^(elev|elevation|elevation_m|z|alt|altitude)$/) : 3;
  const datumIdx = hasHeader ? colIdx(/^datum$/) : -1;
  const roleIdx = hasHeader ? colIdx(/^role$/) : -1;

  const startIdx = hasHeader ? 1 : 0;
  let added = 0;
  for (let i = startIdx; i < lines.length; i += 1) {
    const cols = lines[i].split(/[,\t;]+/).map((s) => s.trim());
    if (cols.length < 2) continue;
    const id = (nameIdx >= 0 && cols[nameIdx]) || `GCP-${cpState.points.length + 1}`;
    const rawKind = kindIdx >= 0 ? (cols[kindIdx] || "").toUpperCase() : ((cols[1] || "").toUpperCase() === "MTP" || (cols[1] || "").toUpperCase() === "GCP" ? cols[1].toUpperCase() : "GCP");
    const kind = rawKind === "MTP" ? "MTP" : "GCP";
    if (kind === "MTP") {
      cpState.points.push({ id, kind: "MTP", role: "tie", lat: null, lon: null, elevation_m: null, datum: null, marks: [] });
    } else if (hasHeader && (latIdx >= 0 || lonIdx >= 0)) {
      const lat = latIdx >= 0 ? parseOptNum(cols[latIdx]) : null;
      const lon = lonIdx >= 0 ? parseOptNum(cols[lonIdx]) : null;
      cpState.points.push({
        id,
        kind: "GCP",
        role: roleIdx >= 0 && cols[roleIdx]?.toLowerCase() === "checkpoint" ? "checkpoint" : "control",
        lat: lat !== null && lat >= -90 && lat <= 90 ? lat : null,
        lon: lon !== null && lon >= -180 && lon <= 180 ? lon : null,
        elevation_m: elevIdx >= 0 ? parseOptNum(cols[elevIdx]) : null,
        datum: datumIdx >= 0 ? validDatum(cols[datumIdx]) : "ellipsoidal_wgs84",
        marks: [],
      });
    } else {
      const shift = (cols[1] || "").toUpperCase() === "GCP" ? 1 : 0;
      const lat = parseOptNum(cols[1 + shift]);
      const lon = parseOptNum(cols[2 + shift]);
      cpState.points.push({
        id,
        kind: "GCP",
        role: cols[6 + shift - 1]?.toLowerCase() === "checkpoint" ? "checkpoint" : "control",
        lat: lat !== null && lat >= -90 && lat <= 90 ? lat : null,
        lon: lon !== null && lon >= -180 && lon <= 180 ? lon : null,
        elevation_m: parseOptNum(cols[3 + shift]),
        datum: shift ? validDatum(cols[4 + shift]) : "ellipsoidal_wgs84",
        marks: [],
      });
    }
    added += 1;
  }
  cpState.dirty = true;
  renderControlPoints();
  scheduleMapDraw();
  cpStatus.textContent = `Imported ${added} point(s) from ${file.name}. Verify vertical datum before saving.`;
  showToast(`Imported ${added} control point(s)`);
});

cpExportBtn?.addEventListener("click", () => {
  const header = "id,kind,lat,lon,elevation_m,datum,role,marks_count";
  const rows = cpState.points.map((p) =>
    [p.id, p.kind, p.lat ?? "", p.lon ?? "", p.elevation_m ?? "", p.datum ?? "", p.role, p.marks?.length || 0].join(",")
  );
  const blob = new Blob([[header, ...rows].join("\n") + "\n"], { type: "text/csv;charset=utf-8" });
  const a = document.createElement("a");
  a.href = URL.createObjectURL(blob);
  a.download = `${cpState.datasetId || "heliomap"}_control_points.csv`;
  a.click();
  setTimeout(() => URL.revokeObjectURL(a.href), 1500);
  showToast("Exported control points CSV");
});

cpSaveBtn?.addEventListener("click", async () => {
  if (!cpState.datasetId) return;
  try {
    const res = await postJson(`/api/v1/datasets/${encodeURIComponent(cpState.datasetId)}/control-points`, {
      points: cpState.points,
    });
    cpState.points = res.points || cpState.points;
    cpState.savedPath = res.saved_to;
    cpState.dirty = false;
    renderControlPoints();
    cpStatus.textContent = `Saved ${res.points.length} control point(s) (${res.marks_count} image mark(s)) to ${res.saved_to}.`;
    showToast(`Saved ${res.points.length} control point(s)`);
  } catch (err) {
    cpStatus.textContent = `Save failed: ${err.message}`;
    showToast(`Save failed: ${err.message}`);
  }
});

// Keep frames dataset dropdown synced whenever state refreshes
const origRenderFn = render;
render = function patchedRender() {
  origRenderFn();
  syncFramesDatasetDropdown();
  syncSelectionRailPills();
};

// --- Clear Run History Dialog ---
const clearRunsDialog = document.getElementById("clear-runs-dialog");
const clearRunsStatus = document.getElementById("clear-runs-status");
const clearSelBtn = document.getElementById("clear-selected-run-btn");
const clearJobLogCheck = document.getElementById("clear-runs-joblog-check");

function refreshClearRunsDialogState() {
  const activeRun = runSelect?.value || "";
  if (clearSelBtn) {
    clearSelBtn.disabled = !activeRun;
    clearSelBtn.textContent = activeRun ? `Delete Selected Run (${activeRun})` : "Delete Selected Run (None)";
  }
}

document.getElementById("open-clear-runs-btn")?.addEventListener("click", () => {
  refreshClearRunsDialogState();
  if (clearRunsStatus) clearRunsStatus.textContent = "";
  clearRunsDialog?.showModal();
});

clearSelBtn?.addEventListener("click", async () => {
  const runId = runSelect?.value;
  if (!runId) return;
  try {
    const res = await fetch(`/api/v1/heliorise/runs/${encodeURIComponent(runId)}`, {
      method: "DELETE",
      headers: authHeaders(),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.error || `HTTP ${res.status}`);
    clearRunsDialog?.close();
    lastPreviewKey = "";
    await fetchState();
    showToast(`Deleted run ${runId}`);
  } catch (err) {
    if (clearRunsStatus) clearRunsStatus.textContent = err.message;
  }
});

async function executeClearRuns(scope) {
  try {
    const res = await postJson("/api/v1/runs/clear", {
      scope,
      clear_job_log: Boolean(clearJobLogCheck?.checked),
    });
    clearRunsDialog?.close();
    lastPreviewKey = "";
    await fetchState();
    showToast(`Cleared ${res.deleted_count} run(s)`);
  } catch (err) {
    if (clearRunsStatus) clearRunsStatus.textContent = err.message;
  }
}

document.getElementById("clear-generated-runs-btn")?.addEventListener("click", () => executeClearRuns("generated"));
document.getElementById("clear-all-runs-btn")?.addEventListener("click", () => executeClearRuns("all"));

async function restoreShowcaseRuns() {
  try {
    const res = await postJson("/api/v1/runs/restore-samples", {});
    clearRunsDialog?.close();
    lastPreviewKey = "";
    await fetchState();
    showToast(`Restored ${res.runs?.length || 0} showcase run(s)`);
  } catch (err) {
    if (clearRunsStatus) clearRunsStatus.textContent = err.message;
    showToast(`Restore failed: ${err.message}`);
  }
}
document.getElementById("restore-sample-runs-btn")?.addEventListener("click", restoreShowcaseRuns);
document.getElementById("restore-runs-inline-btn")?.addEventListener("click", restoreShowcaseRuns);

// --- Sensor Modality Pills (Auto / Thermal IR / RGB Visual) ---
document.getElementById("sensor-mode-pills")?.addEventListener("click", (e) => {
  const btn = e.target.closest("[data-sensor-mode]");
  if (!btn) return;
  activeSensorMode = btn.dataset.sensorMode || "auto";
  for (const b of document.querySelectorAll("#sensor-mode-pills [data-sensor-mode]")) {
    b.classList.toggle("is-active", b === btn);
  }
  const note = document.getElementById("sensor-mode-note");
  if (note) note.hidden = activeSensorMode !== "rgb";
  updatePhotogrammetryKpis();
  refreshAutopilotPrediction();
});

// --- Live Adaptive Calculation Model (Autopilot: Ridge + Online RLS) ---
let lastAutopilotPrediction = null;
let apSimRunning = false;

function currentAutopilotContext() {
  const dsFrames = framesState.datasetId && framesState.datasetId === datasetSelect?.value
    ? framesState.frames
    : [];
  const framesCount = dsFrames.length
    ? dsFrames.filter((f) => f.selected).length || dsFrames.length
    : Number(document.getElementById("limit-select")?.value) || 300;
  const gsdVal = parseFloat(document.getElementById("gsd-select")?.value) || 0.1;
  const scored = dsFrames.filter((f) => typeof f.quality_score === "number");
  const blurRatio = scored.length ? scored.filter((f) => f.quality_score < 0.5).length / scored.length : 0;
  const alts = dsFrames.map((f) => f.relative_altitude_m).filter((v) => Number.isFinite(v) && v > 1);
  const medAlt = calcMedian(alts) ?? 60;
  const gcpCount = typeof cpState !== "undefined" && cpState.datasetId === datasetSelect?.value
    ? cpState.points.filter((p) => p.kind === "GCP").length
    : 0;
  const mod = activeSensorMode === "auto"
    ? (dsFrames.some((f) => f.modality === "rgb") ? "rgb" : "thermal")
    : activeSensorMode;
  return {
    frames: framesCount,
    gsd_m: gsdVal,
    alt_m: medAlt,
    modality: mod,
    gcp_count: gcpCount,
    blur_ratio: blurRatio,
  };
}

function renderAutopilotUi(modelInfo, prediction) {
  lastAutopilotPrediction = prediction;
  const rec = prediction?.recommended;
  const fc = prediction?.forecasts;

  const railPill = document.getElementById("rail-autopilot-pill");
  const railSum = document.getElementById("rail-autopilot-summary");
  if (railPill && prediction) {
    railPill.textContent = `n=${prediction.sample_count} · ${prediction.modality.toUpperCase()}`;
  }
  if (railSum && rec) {
    railSum.textContent = `${rec.matcher.toUpperCase()} · cg=${rec.cross_strip_gate_m}m · gg=${rec.gps_gate_m}m · feat=${rec.max_features} · ~${fc?.expected_runtime_s ?? "—"}s`;
  }

  const confPill = document.getElementById("ap-conf-pill");
  if (confPill && prediction) {
    confPill.textContent = prediction.confidence_tier;
    confPill.className = `pill mono ${prediction.sample_count >= 6 ? "pill-ok" : "pill-warn"}`;
  }
  const setText = (id, v) => {
    const el = document.getElementById(id);
    if (el) el.textContent = v;
  };
  if (prediction && rec) {
    setText("ap-samples", `${prediction.sample_count} (${modelInfo?.live_updates_count || 0} live)`);
    setText("ap-matcher", `${rec.matcher.toUpperCase()} / ${rec.surface_model}`);
    setText("ap-cross-gate", `${rec.cross_strip_gate_m} m`);
    setText("ap-gps-gate", `${rec.gps_gate_m} m`);
    setText("ap-features", `${rec.max_features} pts · ${rec.ties_per_pair} ties`);
    setText("ap-forecast", `~${fc?.expected_residual_cm ?? "—"} cm / ${fc?.expected_runtime_s ?? "—"} s`);
    setText("ap-honest-note", prediction.honest_note || "");
  }

  const attrEl = document.getElementById("ap-attributions");
  if (attrEl && Array.isArray(prediction?.attributions)) {
    attrEl.innerHTML = "";
    const maxAbs = Math.max(0.01, ...prediction.attributions.map((a) => Math.abs(a.gate_contribution)));
    for (const a of prediction.attributions) {
      const row = document.createElement("div");
      row.className = "ap-attrib-row";
      const lbl = document.createElement("span");
      lbl.textContent = a.feature;
      const track = document.createElement("div");
      track.className = "ap-bar-track";
      const fill = document.createElement("div");
      fill.className = `ap-bar-fill${a.gate_contribution < 0 ? " is-neg" : ""}`;
      fill.style.width = `${Math.min(100, Math.max(3, (Math.abs(a.gate_contribution) / maxAbs) * 100)).toFixed(1)}%`;
      track.appendChild(fill);
      const val = document.createElement("span");
      val.className = "ap-attrib-val";
      val.textContent = `${a.gate_contribution >= 0 ? "+" : ""}${a.gate_contribution.toFixed(3)}m`;
      row.append(lbl, track, val);
      attrEl.appendChild(row);
    }
  }
}

async function refreshAutopilotPrediction() {
  try {
    const res = await postJson("/api/v1/autopilot/predict", currentAutopilotContext());
    if (res?.ok && res.prediction) renderAutopilotUi(null, res.prediction);
  } catch {
    // Silent non-blocking refresh
  }
}

async function loadAutopilotView() {
  try {
    const infoRes = await fetch(withToken("/api/v1/autopilot"), { headers: authHeaders(), cache: "no-store" });
    const info = infoRes.ok ? await infoRes.json() : null;
    const predRes = await postJson("/api/v1/autopilot/predict", currentAutopilotContext());
    if (predRes?.ok && predRes.prediction) {
      renderAutopilotUi(info?.model || null, predRes.prediction);
    }
  } catch {
    // Non-fatal
  }
}

async function applyAutopilotRecommendation() {
  if (!lastAutopilotPrediction?.recommended) {
    await refreshAutopilotPrediction();
  }
  const rec = lastAutopilotPrediction?.recommended;
  if (!rec) return;
  try {
    await postJson("/api/v1/settings", {
      matcher: rec.matcher,
      surface_model: rec.surface_model,
      cross_strip_gate_m: rec.cross_strip_gate_m,
      gps_gate_m: rec.gps_gate_m,
      max_features: rec.max_features,
      ties_per_pair: rec.ties_per_pair,
      seam_blend_px: rec.seam_blend_px,
      correct_offsets: Boolean(rec.correct_offsets),
    });
    await loadSettingsAndApis();
    showToast(`Applied Autopilot plan (${rec.matcher.toUpperCase()}, cg=${rec.cross_strip_gate_m}m, feat=${rec.max_features})`);
  } catch (err) {
    showToast(`Could not apply Autopilot plan: ${err.message}`);
  }
}

document.getElementById("ap-train-btn")?.addEventListener("click", async () => {
  try {
    const res = await postJson("/api/v1/autopilot/train", {});
    await loadAutopilotView();
    showToast(`Retrained Autopilot on ${res.model?.sample_count ?? 0} real run(s)`);
  } catch (err) {
    showToast(`Training failed: ${err.message}`);
  }
});

document.getElementById("ap-apply-rec-btn")?.addEventListener("click", applyAutopilotRecommendation);
document.getElementById("rail-autopilot-apply-btn")?.addEventListener("click", applyAutopilotRecommendation);
document.getElementById("rail-autopilot-open-btn")?.addEventListener("click", () => {
  setAppTab("calibration");
  document.getElementById("autopilot-panel")?.scrollIntoView({ behavior: "smooth", block: "nearest" });
});

document.getElementById("ap-simulate-btn")?.addEventListener("click", async () => {
  if (apSimRunning) return;
  apSimRunning = true;
  const logEl = document.getElementById("ap-live-log");
  const ctx = currentAutopilotContext();
  const stages = [
    { stage: "ingest", blur_ratio: Math.max(0.06, ctx.blur_ratio), connected_components: 1, inlier_ratio: 0.9, median_residual_cm: 10.5 },
    { stage: "match", connected_components: 2, inlier_ratio: 0.58, median_residual_cm: 15.2, gps_shift_max_m: 4.8 },
    { stage: "solve", connected_components: 1, inlier_ratio: 0.84, median_residual_cm: 9.4, gps_shift_max_m: 2.3 },
    { stage: "render", connected_components: 1, inlier_ratio: 0.91, median_residual_cm: 7.2, blur_ratio: 0.14 },
    { stage: "export", connected_components: 1, inlier_ratio: 0.92, median_residual_cm: 6.8, elapsed_s: Math.max(12, ctx.frames * 0.15) },
  ];
  const lines = ["[PREVIEW TELEMETRY — NOT FIELD ACCURACY] Starting online RLS adaptation…"];
  if (logEl) logEl.textContent = lines.join("\n");
  try {
    for (const step of stages) {
      const res = await postJson("/api/v1/autopilot/live-step", { ...ctx, ...step, persist: false });
      lines.push(`\n[${step.stage.toUpperCase()}] ${res.actions.join(" | ")}`);
      lines.push(`  → live plan: ${res.live_recommendation.matcher.toUpperCase()}, cg=${res.live_recommendation.cross_strip_gate_m}m, feat=${res.live_recommendation.max_features}, ties=${res.live_recommendation.ties_per_pair}`);
      if (logEl) logEl.textContent = lines.join("\n");
      if (res.prediction) renderAutopilotUi(res.model_summary, res.prediction);
      await new Promise((r) => setTimeout(r, 260));
    }
    lines.push("\nDone. Preview simulation did not overwrite saved model weights in files/models/autopilot_model.json.");
    if (logEl) logEl.textContent = lines.join("\n");
  } catch (err) {
    if (logEl) logEl.textContent = `Simulation error: ${err.message}`;
  } finally {
    apSimRunning = false;
  }
});

// Boot (supports #overview, #runs, #upload, #calibration, #tools, #sensors deep links)
const initialHash = location.hash.replace(/^#/, "");
setAppTab(initialHash || "overview", false);
fetchState().then(() => {
  syncFramesDatasetDropdown();
  if (framesDsSelect?.value) loadDatasetFrames(framesDsSelect.value);
  refreshAutopilotPrediction();
});
loadSettingsAndApis();
