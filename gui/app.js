const API_TOKEN = (document.querySelector('meta[name="heliomap-token"]') || {}).content || "";
const authHeaders = () => (API_TOKEN ? { "X-HelioMap-Token": API_TOKEN } : {});
const withToken = (url) => (API_TOKEN ? `${url}${url.includes("?") ? "&" : "?"}token=${encodeURIComponent(API_TOKEN)}` : url);

let appState = null;
let activeView = "measured";
let activeAppTab = "runs";
let pollTimer = null;
let lastPreviewKey = "";

// Pan / zoom state for the interactive thermal canvas
let scale = 1;
let panX = 0;
let panY = 0;
let dragging = false;
let dragStartX = 0;
let dragStartY = 0;

const runSelect = document.getElementById("run-select");
const datasetSelect = document.getElementById("dataset-select");
const blendBtn = document.getElementById("blend-btn");
const zoomBtn = document.getElementById("zoom-btn");
const previewImg = document.getElementById("preview-img");
const previewEmpty = document.getElementById("preview-empty");
const viewerTitle = document.getElementById("viewer-title");
const viewerPill = document.getElementById("viewer-pill");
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

function setAppTab(tab) {
  activeAppTab = tab === "upload" ? "upload" : "runs";
  document.body.dataset.appTab = activeAppTab;
  const uploadTab = document.getElementById("tab-upload");
  const runsTab = document.getElementById("tab-runs");
  uploadTab.classList.toggle("active", activeAppTab === "upload");
  runsTab.classList.toggle("active", activeAppTab === "runs");
  uploadTab.setAttribute("aria-selected", String(activeAppTab === "upload"));
  runsTab.setAttribute("aria-selected", String(activeAppTab === "runs"));
}

document.getElementById("tab-upload").addEventListener("click", () => setAppTab("upload"));
document.getElementById("tab-runs").addEventListener("click", () => setAppTab("runs"));
setAppTab("runs");

// Light-dismiss fallback for browsers without native <dialog closedby="any">
if (!("closedBy" in HTMLDialogElement.prototype)) {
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

function applyTransform() {
  canvasInner.style.transform = `translate(${panX}px, ${panY}px) scale(${scale})`;
  zoomReadout.textContent = `${Math.round(scale * 100)}%`;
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

viewport.addEventListener("pointerdown", (e) => {
  if (e.target.closest(".canvas-hud") || e.target.closest(".legend-hud")) return;
  dragging = true;
  dragStartX = e.clientX - panX;
  dragStartY = e.clientY - panY;
  viewport.classList.add("dragging");
  viewport.setPointerCapture(e.pointerId);
});

viewport.addEventListener("pointermove", (e) => {
  const rect = previewImg.getBoundingClientRect();
  if (previewImg.naturalWidth && rect.width > 0 && rect.height > 0) {
    const u = Math.round(((e.clientX - rect.left) / rect.width) * previewImg.naturalWidth);
    const v = Math.round(((e.clientY - rect.top) / rect.height) * previewImg.naturalHeight);
    if (u >= 0 && v >= 0 && u < previewImg.naturalWidth && v < previewImg.naturalHeight) {
      cursorHud.textContent = `px: (${u}, ${v}) · ${previewImg.naturalWidth}×${previewImg.naturalHeight}`;
    } else {
      cursorHud.textContent = "px: —";
    }
  }
  if (!dragging) return;
  panX = e.clientX - dragStartX;
  panY = e.clientY - dragStartY;
  applyTransform();
});

viewport.addEventListener("pointerup", () => {
  dragging = false;
  viewport.classList.remove("dragging");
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

// Explicit dark-first theme toggle
themeToggle.addEventListener("click", () => {
  const root = document.documentElement;
  const next = root.getAttribute("data-theme") === "dark" ? "light" : "dark";
  root.setAttribute("data-theme", next);
  themeToggle.textContent = next === "dark" ? "Light" : "Dark";
});

// Keyboard shortcuts: 1/2/3 layer toggle, F fit, +/- zoom
document.addEventListener("keydown", (e) => {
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

function fmtNum(n) {
  return typeof n === "number" ? n.toLocaleString() : "—";
}

function updateStepper(stage, running) {
  const s = (stage || "").toLowerCase();
  const nodes = {
    ingest: document.querySelector('[data-step="ingest"]'),
    align: document.querySelector('[data-step="align"]'),
    cog: document.querySelector('[data-step="cog"]'),
  };
  for (const el of Object.values(nodes)) el.classList.remove("is-active", "is-done");
  if (!running && s === "done") {
    for (const el of Object.values(nodes)) el.classList.add("is-done");
  } else if (s.includes("match") || s.includes("bundle") || s.includes("align")) { // sync stage names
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

async function fetchState() {
  const res = await fetch("/api/state", { headers: authHeaders() });
  if (!res.ok) return;
  appState = await res.json();
  render();
}

function renderTableRows(tbody, rows, emptyMsg) {
  tbody.innerHTML = "";
  if (!rows.length) {
    const tr = document.createElement("tr");
    const td = document.createElement("td");
    td.colSpan = 5;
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
      td.textContent = String(val);
      tr.appendChild(td);
    }
    tbody.appendChild(tr);
  }
}

function render() {
  if (!appState) return;

  // Populate datasets selector safely
  const prevDs = datasetSelect.value;
  datasetSelect.innerHTML = "";
  for (const ds of appState.datasets || []) {
    const opt = document.createElement("option");
    opt.value = ds.id;
    opt.textContent = ds.label;
    datasetSelect.appendChild(opt);
  }
  if (prevDs && (appState.datasets || []).some((d) => d.id === prevDs)) {
    datasetSelect.value = prevDs;
  } else if ((appState.datasets || []).some((d) => d.id === "m17")) {
    datasetSelect.value = "m17";
  }

  const prevRun = runSelect.value;
  runSelect.innerHTML = "";
  for (const r of appState.runs) {
    const opt = document.createElement("option");
    opt.value = r.id;
    opt.textContent = r.id;
    runSelect.appendChild(opt);
  }
  if (prevRun && appState.runs.some((r) => r.id === prevRun)) {
    runSelect.value = prevRun;
  }

  const run = appState.runs.find((r) => r.id === runSelect.value);
  if (run) {
    const m = run.manifest;
    const st = m && m.sample_transfer ? m.sample_transfer : null;
    const quarCount = m && typeof m.frames_quarantined === "number" ? m.frames_quarantined : 0;
    const validCount = st ? st.measured_valid_pixels : (m && typeof m.measured_valid_pixels === "number" ? m.measured_valid_pixels : null);
    const fillCount = st ? st.continuous_filled_pixels : 0;
    document.getElementById("kpi-ingested").textContent = m && typeof m.frames_ingested === "number" ? fmtNum(m.frames_ingested) : "—";
    document.getElementById("kpi-quarantined").textContent = m ? fmtNum(quarCount) : "—";
    document.getElementById("kpi-epsg").textContent = m && m.epsg ? `EPSG:${m.epsg}` : "—";
    document.getElementById("kpi-valid").textContent = validCount !== null ? fmtNum(validCount) : "—";
    document.getElementById("kpi-filled").textContent = st ? fmtNum(fillCount) : "—";
    document.getElementById("kpi-resampling").textContent = m && m.resampling_measured ? m.resampling_measured.toUpperCase() : "NEAREST";
    document.getElementById("metric-quar").classList.toggle("is-warn", quarCount > 0);
    document.getElementById("metric-fill").classList.toggle("is-warn", fillCount > 0);
    document.getElementById("manifest-pre").textContent = m ? JSON.stringify(m, null, 2) : "No manifest found.";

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
      // Only reload image when run or layer changes (kills 1.5s polling flicker)
      if (key !== lastPreviewKey) {
        lastPreviewKey = key;
        previewImg.src = withToken(`/api/preview/${encodeURIComponent(run.id)}/${activeView}`);
      }
      if (activeView === "zoom") {
        viewerTitle.textContent = `${run.id} — Alignment Comparison`;
        viewerPill.textContent = "Telemetry · Measured · Display Blend";
      } else if (activeView === "blend") {
        viewerTitle.textContent = `${run.id} — Display-Only Seam Blend`;
        viewerPill.textContent = "DISPLAY ONLY · Do NOT run stats";
      } else {
        viewerTitle.textContent = `${run.id} — Measured Orthomosaic`;
        viewerPill.textContent = "Measured · True NoData (-9999)";
      }
    } else {
      previewImg.hidden = true;
      previewEmpty.hidden = false;
      lastPreviewKey = "";
    }

    const reportArtifactMap = [
      ["quality-report-pdf", "quality_report.pdf"],
      ["quality-report-html", "quality_report.html"],
      ["debug-bundle", "debug_bundle.zip"],
      ["diagnostics-json", "diagnostics.json"],
    ];
    let visibleReportActions = 0;
    for (const [elementId, filename] of reportArtifactMap) {
      const link = document.getElementById(elementId);
      const available = (run.files || []).includes(filename);
      link.hidden = !available;
      if (available) {
        link.href = withToken(`/api/v1/heliorise/runs/${encodeURIComponent(run.id)}/artifacts/${encodeURIComponent(filename)}`);
        visibleReportActions += 1;
      }
    }
    const copyHandoffButton = document.getElementById("copy-llm-handoff");
    const copyWorstButton = document.getElementById("copy-worst-runs");
    copyHandoffButton.hidden = !(run.files || []).includes("llm_handoff.txt");
    copyWorstButton.hidden = !(run.files || []).includes("worst_runs_copy.txt");
    copyHandoffButton.disabled = copyHandoffButton.hidden;
    copyWorstButton.disabled = copyWorstButton.hidden;
    visibleReportActions += Number(!copyHandoffButton.hidden) + Number(!copyWorstButton.hidden);
    document.getElementById("artifact-actions").hidden = visibleReportActions === 0;

    fileChips.innerHTML = "";
    for (const fn of run.files) {
      const a = document.createElement("a");
      a.className = "chip";
      a.href = withToken(`/api/v1/heliorise/runs/${encodeURIComponent(run.id)}/artifacts/${encodeURIComponent(fn)}`);
      a.download = fn;
      const ext = fn.includes(".") ? fn.split(".").pop() : "file";
      const label = document.createElement("span");
      label.textContent = fn;
      const tag = document.createElement("em");
      tag.textContent = ext;
      a.append(label, tag);
      fileChips.appendChild(a);
    }
  }

  document.getElementById("inputs-summary").textContent = `${appState.inputs_count} frame(s) in files/inputs/`;
  const quarEntries = appState.quarantine.entries || [];
  document.getElementById("quar-badge").textContent = String(quarEntries.length);

  renderTableRows(
    document.getElementById("quar-tbody"),
    quarEntries.map((e) => [e.file_name, e.reason]),
    "No frames quarantined."
  );
  renderTableRows(
    document.getElementById("sensors-tbody"),
    appState.sensors.map((s) => [s.vendor, s.model, s.resolution, s.decoder, s.support]),
    "No sensors registered."
  );

  const job = appState.job;
  jobStage.textContent = job.stage;
  updateStepper(job.stage, job.running);
  if (job.running) {
    jobProgress.removeAttribute("value");
    jobPct.textContent = "…";
  } else {
    jobProgress.value = job.progress;
    jobPct.textContent = `${job.progress}%`;
  }
  const lastLog = job.log && job.log.length ? job.log[job.log.length - 1] : "Ready.";
  jobStatus.textContent = lastLog;

  const buildBtn = document.getElementById("run-sift-btn");
  const cancelBtn = document.getElementById("cancel-job-btn");
  const buildHint = document.getElementById("build-hint");
  const selectedDs = (appState.datasets || []).find((d) => d.id === datasetSelect.value);
  const canRun = !!(selectedDs && selectedDs.count > 0);
  buildBtn.disabled = job.running || !canRun;
  cancelBtn.hidden = !job.running;
  cancelBtn.disabled = !job.running || job.stage === "Cancelling";
  if (!canRun) {
    buildHint.hidden = false;
    buildHint.textContent = "Add frames to files/inputs/ or choose a dataset.";
  } else {
    buildHint.hidden = true;
  }
  document.getElementById("run-test-btn").disabled = job.running;

  if (job.running && !pollTimer) {
    pollTimer = setInterval(fetchState, 1500);
  } else if (!job.running && pollTimer) {
    clearInterval(pollTimer);
    pollTimer = null;
    lastPreviewKey = "";
  }
}

async function copyRunArtifact(filename, button) {
  const runId = runSelect.value || "";
  const status = document.getElementById("copy-diagnostics-status");
  if (!runId) {
    status.textContent = "Select a completed run first.";
    return;
  }
  const original = button.textContent;
  button.disabled = true;
  status.textContent = "Reading diagnostic text...";
  try {
    const url = withToken(`/api/v1/heliorise/runs/${encodeURIComponent(runId)}/artifacts/${encodeURIComponent(filename)}`);
    const response = await fetch(url, { headers: authHeaders(), cache: "no-store" });
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    const content = await response.text();
    if (!content.trim()) throw new Error("Diagnostic text is empty.");
    try {
      await navigator.clipboard.writeText(content);
    } catch (clipboardError) {
      const textarea = document.createElement("textarea");
      textarea.value = content;
      textarea.setAttribute("readonly", "");
      textarea.style.position = "fixed";
      textarea.style.opacity = "0";
      document.body.appendChild(textarea);
      textarea.select();
      const copied = document.execCommand("copy");
      textarea.remove();
      if (!copied) throw clipboardError;
    }
    button.textContent = "Copied";
    status.textContent = `${filename} copied to clipboard. Paste it into the next LLM chat; no ZIP upload is needed.`;
  } catch (error) {
    status.textContent = `Copy failed: ${error.message}. Use the ${filename} text file in the run output folder.`;
  } finally {
    button.disabled = false;
    window.setTimeout(() => { button.textContent = original; }, 2200);
  }
}

document.getElementById("copy-llm-handoff").addEventListener("click", (event) =>
  copyRunArtifact("llm_handoff.txt", event.currentTarget));
document.getElementById("copy-worst-runs").addEventListener("click", (event) =>
  copyRunArtifact("worst_runs_copy.txt", event.currentTarget));

runSelect.addEventListener("change", () => {
  resetView();
  render();
});

for (const btn of document.querySelectorAll("[data-view]")) {
  btn.addEventListener("click", () => switchView(btn.dataset.view));
}

async function startJob(kind) {
  const gsd = parseFloat(document.getElementById("gsd-select").value);
  const dataset = datasetSelect.value || "m17";
  const limit = parseInt(document.getElementById("limit-select").value, 10) || 0;
  const res = await fetch("/api/run", {
    method: "POST",
    headers: { "Content-Type": "application/json", ...authHeaders() },
    body: JSON.stringify({ kind, gsd, dataset, limit }),
  });
  if (!res.ok) {
    const err = await res.json().catch(() => ({ error: `HTTP ${res.status}` }));
    jobStatus.textContent = err.error || `Failed to start job (HTTP ${res.status})`;
    return;
  }
  await fetchState();
}

datasetSelect.addEventListener("change", () => render());
document.getElementById("run-sift-btn").addEventListener("click", () => startJob("stitch"));
document.getElementById("run-test-btn").addEventListener("click", () => startJob("test"));
document.getElementById("cancel-job-btn").addEventListener("click", async () => {
  await fetch("/api/cancel", { method: "POST", headers: authHeaders() });
  await fetchState();
});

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

function postJson(url, body) {
  return fetch(withToken(url), {
    method: "POST",
    headers: { "Content-Type": "application/json", ...authHeaders() },
    body: JSON.stringify(body),
    cache: "no-store",
  }).then(async (response) => {
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(data.error || `HTTP ${response.status}`);
    return data;
  });
}

function uploadOneFile(file, relativePath, uploadId, onProgress) {
  return new Promise((resolve, reject) => {
    const url = withToken(`/api/upload/file?upload_id=${encodeURIComponent(uploadId)}&path=${encodeURIComponent(relativePath)}`);
    const xhr = new XMLHttpRequest();
    xhr.open("POST", url, true);
    xhr.setRequestHeader("Content-Type", "application/octet-stream");
    if (API_TOKEN) xhr.setRequestHeader("X-HelioMap-Token", API_TOKEN);
    xhr.upload.onprogress = (event) => {
      if (event.lengthComputable) onProgress(event.loaded);
    };
    xhr.onload = () => {
      let data = {};
      try { data = JSON.parse(xhr.responseText || "{}"); } catch (_) {}
      if (xhr.status >= 200 && xhr.status < 300) resolve(data);
      else reject(new Error(data.error || `HTTP ${xhr.status}`));
    };
    xhr.onerror = () => reject(new Error("Network connection interrupted."));
    xhr.onabort = () => reject(new Error("Upload cancelled."));
    xhr.send(file);
  });
}

async function detectUploadedCamera(datasetId) {
  const summary = document.getElementById("camera-detection-summary");
  summary.textContent = "Inspecting sensor, temperature and flight-position metadata...";
  try {
    const result = await postJson("/api/cameras/detect", { dataset_id: datasetId });
    const models = Object.entries(result.model_counts || {})
      .map(([model, count]) => `${model}: ${count}`).join(", ");
    const resolutions = Object.entries(result.dimensions || {})
      .map(([size, count]) => `${size}: ${count}`).join(", ");
    const vendors = Object.entries(result.sensor_vendor_counts || {})
      .map(([vendor, count]) => `${vendor}: ${count}`).join(", ");
    summary.textContent = [
      result.mixed_camera_models ? "MIXED SENSOR / CAMERA / RESOLUTION - split the flight before processing." : `Detected: ${vendors || "sensor not identified"} · ${result.recommendation}`,
      `Sampled ${result.sampled_files} file(s); successfully inspected ${result.inspected_files || 0}. Models: ${models || "not identified"}.`,
      `Thermal dimensions: ${resolutions || "not identified"}.`,
      `GPS tags: ${result.gps_tagged_files || 0}; yaw/pitch tags: ${result.attitude_tagged_files || 0}; relative AGL tags: ${result.agl_tagged_files || 0}.`,
      result.unknown_model_count ? `${result.unknown_model_count} sampled image(s) have unknown camera model metadata; provide a model/optics override when needed.` : "",
      result.metadata_errors?.length ? `Metadata issues: ${result.metadata_errors.slice(0, 3).map((item) => item.file + ": " + item.reason).join(" | ")}` : "",
      "GPS coordinates from metadata or TIFF georeferencing are used per frame. Missing AGL/pitch/roll/yaw values must be supplied through editable fallback fields; absolute GPS altitude is not treated as AGL.",
      "Temperature data is preserved as float32 °C; camera intrinsics use approved calibration, documented specs, or the editable manual focal value.",
    ].filter(Boolean).join("\n");
    if (result.recommendation && !result.recommendation.startsWith("Mixed") && !result.mixed_camera_models) {
      const cameraSelect = document.getElementById("set-camera-model");
      if (cameraSelect && cameraSelect.value.trim().toLowerCase() === "auto") cameraSelect.value = result.recommendation;
    }
  } catch (error) {
    summary.textContent = `Camera detection could not be completed: ${error.message}. The processing pipeline will validate the full metadata before running.`;
  }
}

function fileRelativePath(file) {
  const relative = String(file.webkitRelativePath || file.name || "");
  const parts = relative.split("/").filter((part) => part && part !== "." && part !== "..");
  return parts.join("/");
}

async function uploadFiles(fileList) {
  const chosen = Array.from(fileList || []);
  if (!chosen.length) return;
  const allowed = chosen.filter((file) => /\.(?:jpe?g|tiff?)$/i.test(file.name));
  const ignored = chosen.length - allowed.length;
  if (!allowed.length) {
    uploadStatus.textContent = "No supported images selected. Choose DJI/FLIR radiometric JPG/JPEG or TIFF files.";
    uploadProgress.hidden = false;
    return;
  }

  const countsByPath = new Map();
  const files = allowed.map((file) => {
    let path = fileRelativePath(file);
    const duplicateIndex = countsByPath.get(path) || 0;
    countsByPath.set(path, duplicateIndex + 1);
    if (duplicateIndex) {
      const dot = path.lastIndexOf(".");
      path = dot > 0 ? `${path.slice(0, dot)} (${duplicateIndex + 1})${path.slice(dot)}`
        : `${path} (${duplicateIndex + 1})`;
    }
    return { file, path, size: file.size };
  });
  const rootName = files[0].path.includes("/") ? files[0].path.split("/")[0] : "selected_files";
  uploadProgress.hidden = false;
  uploadProgressBar.value = 0;
  uploadProgressLabel.textContent = "Creating upload session";
  uploadProgressCount.textContent = `0 / ${files.length}`;
  uploadStatus.textContent = `Preparing ${files.length.toLocaleString()} image(s)${ignored ? `; skipping ${ignored} unsupported file(s)` : ""}.`;
  document.getElementById("browse-files-btn").disabled = true;
  document.getElementById("browse-folder-btn").disabled = true;

  try {
    const session = await postJson("/api/upload/start", {
      folder_name: rootName,
      file_count: files.length,
    });
    const uploadId = session.upload_id;
    const progressBytes = new Map();
    const completed = new Set();
    const failures = [];
    const totalBytes = files.reduce((sum, item) => sum + item.size, 0);
    let activeCount = 0;
    const updateProgress = () => {
      let sent = 0;
      for (const value of progressBytes.values()) sent += value;
      const pct = totalBytes ? Math.min(100, 100 * sent / totalBytes) : 0;
      uploadProgressBar.value = pct;
      uploadProgressLabel.textContent = `Uploading ${Math.min(files.length, completed.size)} of ${files.length} files`;
      uploadProgressCount.textContent = `${completed.size} / ${files.length}`;
      uploadStatus.textContent = `${pct.toFixed(1)}% · ${(sent / 1048576).toFixed(1)} / ${(totalBytes / 1048576).toFixed(1)} MiB · ${activeCount} active upload(s)`;
    };

    let nextIndex = 0;
    async function worker() {
      while (true) {
        const index = nextIndex++;
        if (index >= files.length) return;
        const item = files[index];
        let lastError = null;
        activeCount += 1;
        for (let attempt = 1; attempt <= 3; attempt += 1) {
          progressBytes.set(index, 0);
          try {
            await uploadOneFile(item.file, item.path, uploadId, (loaded) => {
              progressBytes.set(index, loaded);
              updateProgress();
            });
            progressBytes.set(index, item.size);
            completed.add(index);
            lastError = null;
            break;
          } catch (error) {
            lastError = error;
            progressBytes.set(index, 0);
            updateProgress();
            if (attempt < 3) {
              uploadStatus.textContent = `Retry ${attempt}/2: ${item.path} · ${error.message}`;
              await new Promise((resolve) => window.setTimeout(resolve, 400 * attempt));
            }
          }
        }
        if (lastError) failures.push({ path: item.path, error: lastError.message });
        activeCount -= 1;
        updateProgress();
      }
    }

    await Promise.all(Array.from({ length: Math.min(3, files.length) }, () => worker()));
    const finished = await postJson("/api/upload/finish", { upload_id: uploadId });
    await fetchState();
    if (finished.count > 0) {
      const uploadedDatasetId = `upload_${finished.folder_name}`;
      if (Array.from(datasetSelect.options).some((option) => option.value === uploadedDatasetId)) {
        datasetSelect.value = uploadedDatasetId;
        render();
      }
      await detectUploadedCamera(uploadedDatasetId);
    }
    uploadProgressBar.value = 100;
    uploadProgressLabel.textContent = failures.length ? "Upload completed with errors" : "Upload complete";
    uploadStatus.textContent = `Saved ${finished.count} image(s) · ${(finished.bytes / 1048576).toFixed(1)} MiB${failures.length ? ` · ${failures.length} failed after retries` : ""}.`;
    if (failures.length) {
      const message = failures.slice(0, 30).map((item) => `${item.path}: ${item.error}`).join("\n");
      uploadStatus.textContent += ` Failed files: ${message}`;
    }
  } catch (error) {
    uploadProgressLabel.textContent = "Upload failed";
    uploadStatus.textContent = error.message;
  } finally {
    document.getElementById("browse-files-btn").disabled = false;
    document.getElementById("browse-folder-btn").disabled = false;
    fileInput.value = "";
    folderInput.value = "";
  }
}

fileInput.addEventListener("change", () => uploadFiles(fileInput.files));
folderInput.addEventListener("change", () => uploadFiles(folderInput.files));
dropzone.addEventListener("dragover", (event) => {
  event.preventDefault();
  dropzone.classList.add("dragover");
});
dropzone.addEventListener("dragleave", () => dropzone.classList.remove("dragover"));
dropzone.addEventListener("drop", (event) => {
  event.preventDefault();
  dropzone.classList.remove("dragover");
  uploadFiles(event.dataTransfer.files);
});

// --- Plug-and-Play Settings & API Catalog ---
const settingsMsg = document.getElementById("settings-msg");
const toolOut = document.getElementById("tool-output");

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
    document.getElementById("set-dji-sdk-auto-install").checked = s.dji_sdk_auto_install !== false;
    document.getElementById("set-correct-offsets").checked = !!s.correct_offsets;
    document.getElementById("set-dev-mode").checked = !!s.developer_mode;
    document.getElementById("dev-controls-section").hidden = !s.developer_mode;
    document.getElementById("set-cross-gate").value = s.cross_strip_gate_m ?? 2.2;
    document.getElementById("set-max-features").value = s.max_features ?? 450;
    document.getElementById("set-ties-per-pair").value = s.ties_per_pair ?? 8;
    document.getElementById("set-matcher").value = s.matcher || "sift";
    document.getElementById("set-camera-model").value = s.camera_model || "auto";
    document.getElementById("set-fx-source").value = s.fx_source || "auto";
    document.getElementById("set-sensor-vendor").value = s.sensor_vendor || "auto";
    document.getElementById("set-tiff-unit").value = s.tiff_unit || "auto";
    document.getElementById("set-tiff-scale").value = s.tiff_scale ?? 1.0;
    document.getElementById("set-tiff-offset").value = s.tiff_offset ?? 0.0;
    document.getElementById("set-altitude-fallback").value = s.altitude_agl_fallback_m ?? 0.0;
    document.getElementById("set-fallback-yaw").value = s.fallback_gimbal_yaw_deg ?? 0.0;
    document.getElementById("set-fallback-pitch").value = s.fallback_gimbal_pitch_deg ?? -90.0;
    document.getElementById("set-fallback-roll").value = s.fallback_gimbal_roll_deg ?? 0.0;
    document.getElementById("set-surface-model").value = s.surface_model || "sparse-3d";
    document.getElementById("set-surface-resolution").value = s.surface_resolution_m ?? 2.0;
    document.getElementById("set-surface-support").value = s.surface_support_radius_m ?? 4.0;
    document.getElementById("set-debug-layers").checked = !!s.debug_layers;
    document.getElementById("set-use-cal-mem").checked = s.use_calibration_memory !== false;
    document.getElementById("set-auto-tune").checked = s.auto_tune_enabled !== false;
    document.getElementById("set-dir-input").value = s.input_dir || "files/inputs";
    document.getElementById("set-dir-output").value = s.output_dir || "files/outputs";
    document.getElementById("set-dir-cache").value = s.cache_dir || "files/cache/decoded_hashed";
    document.getElementById("set-dir-profiles").value = s.profiles_dir || "files/calibration_profiles";
    document.getElementById("set-dir-models").value = s.models_dir || "files/models";
    document.getElementById("set-dir-parity").value = s.parity_samples_dir || "files/parity_samples";
    document.getElementById("set-origins").value = s.allowed_origins || "";
    document.getElementById("set-webhook").value = s.webhook_url || "";
    document.getElementById("set-token").value = session_token || API_TOKEN;
    const sdkStatus = document.getElementById("sdk-status");
    sdkStatus.textContent = c.dji_sdk_ready ? `DJI Thermal SDK ready: ${c.dji_sdk_path}` : "DJI Thermal SDK not detected. Use Install / Repair or set the executable path.";

    const pills = document.getElementById("cap-pills");
    pills.innerHTML = "";
    const items = [
      ["Rust Engine", c.engine_ready],
      ["DJI SDK", c.dji_sdk_ready],
      ["GDAL", c.gdal_ready],
      ["rio-cogeo", c.rio_cogeo_ready],
      [`ONNX Models: ${c.onnx_models_found}`, c.onnx_models_found > 0],
    ];
    for (const [label, ok] of items) {
      const span = document.createElement("span");
      span.className = `cap-pill ${ok ? "ok" : "miss"}`;
      span.textContent = `${ok ? "●" : "○"} ${label}`;
      pills.appendChild(span);
    }
  }
  if (aRes.ok) {
    const { endpoints } = await aRes.json();
    const tb = document.getElementById("apis-tbody");
    tb.innerHTML = "";
    for (const ep of endpoints) {
      const tr = document.createElement("tr");
      for (const val of [ep.method, ep.path, ep.description]) {
        const td = document.createElement("td");
        td.textContent = val;
        if (val === ep.path) td.className = "mono";
        tr.appendChild(td);
      }
      tb.appendChild(tr);
    }
  }
}

document.getElementById("open-settings-btn").addEventListener("click", () => {
  settingsMsg.textContent = "";
  loadSettingsAndApis();
});

document.getElementById("set-dev-mode").addEventListener("change", (e) => {
  document.getElementById("dev-controls-section").hidden = !e.target.checked;
});

for (const btn of document.querySelectorAll("[data-open-dir]")) {
  btn.addEventListener("click", async () => {
    const key = btn.dataset.openDir;
    const res = await fetch(withToken("/api/v1/tools/open-folder"), {
      method: "POST",
      headers: { "Content-Type": "application/json", ...authHeaders() },
      body: JSON.stringify({ key }),
    });
    const data = await res.json().catch(() => ({}));
    settingsMsg.textContent = res.ok ? `Opened: ${data.opened}` : `Open failed: ${data.error || res.status}`;
  });
}

for (const btn of document.querySelectorAll("[data-browse-dir]")) {
  btn.addEventListener("click", async () => {
    const key = btn.dataset.browseDir;
    const res = await fetch(withToken("/api/v1/tools/browse-folder"), {
      method: "POST",
      headers: { "Content-Type": "application/json", ...authHeaders() },
      body: JSON.stringify({ key }),
    });
    const data = await res.json().catch(() => ({}));
    if (res.ok && data.path) {
      const fieldId = { input_dir: "set-dir-input", output_dir: "set-dir-output",
        cache_dir: "set-dir-cache", profiles_dir: "set-dir-profiles",
        models_dir: "set-dir-models", parity_samples_dir: "set-dir-parity" }[key];
      if (fieldId) document.getElementById(fieldId).value = data.path;
      settingsMsg.textContent = `Selected: ${data.path}`;
    } else if (!res.ok) settingsMsg.textContent = `Browse failed: ${data.error || res.status}`;
  });
}

document.getElementById("browse-sdk-btn").addEventListener("click", async () => {
  const res = await fetch(withToken("/api/v1/tools/browse-file"), {
    method: "POST",
    headers: { "Content-Type": "application/json", ...authHeaders() },
    body: JSON.stringify({ key: "dji_irp_exe" }),
  });
  const data = await res.json().catch(() => ({}));
  if (res.ok && data.path) document.getElementById("set-dji-sdk").value = data.path;
  else if (!res.ok) settingsMsg.textContent = `SDK browse failed: ${data.error || res.status}`;
});

document.getElementById("install-sdk-btn").addEventListener("click", async () => {
  const status = document.getElementById("sdk-status");
  const button = document.getElementById("install-sdk-btn");
  button.disabled = true;
  status.textContent = "Checking DJI's official download centre and installing the SDK...";
  try {
    const res = await fetch(withToken("/api/v1/sdk/install"), {
      method: "POST",
      headers: { "Content-Type": "application/json", ...authHeaders() },
      body: JSON.stringify({ force: false }),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.error || res.status);
    if (data.path) document.getElementById("set-dji-sdk").value = data.path;
    status.textContent = data.message || "DJI Thermal SDK is ready.";
    await loadSettingsAndApis();
  } catch (error) {
    status.textContent = `SDK setup failed: ${error.message}`;
  } finally {
    button.disabled = false;
  }
});

async function loadCalibration(applySuggested = false) {
  const runId = runSelect.value || "";
  const out = document.getElementById("cal-output");
  const tb = document.getElementById("cal-gates-tbody");
  if (!runId) {
    out.textContent = "No run selected.";
    return;
  }
  out.textContent = "Evaluating…";
  const res = await fetch("/api/v1/calibration/suggest", {
    method: "POST",
    headers: { "Content-Type": "application/json", ...authHeaders() },
    body: JSON.stringify({ run_id: runId, apply: applySuggested }),
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) {
    out.textContent = `Error: ${data.error || res.status}`;
    return;
  }
  tb.innerHTML = "";
  for (const [k, v] of Object.entries(data.quality_gate_details || {})) {
    const tr = document.createElement("tr");
    for (const txt of [k, String(v.actual), v.threshold, v.passed ? "PASS" : "FAIL"]) {
      const td = document.createElement("td");
      td.textContent = txt;
      tr.appendChild(td);
    }
    tb.appendChild(tr);
  }
  out.textContent = JSON.stringify(
    {
      run_id: data.run_id,
      quality_gate_passed: data.quality_gate_passed,
      reasons: data.reasons,
      suggested_settings: data.suggested_settings,
      applied: applySuggested && !!data.applied_settings,
    },
    null,
    2
  );
  if (applySuggested) await loadSettingsAndApis();
}

document.getElementById("cal-suggest-btn").addEventListener("click", () => loadCalibration(false));
document.getElementById("cal-apply-btn").addEventListener("click", () => loadCalibration(true));
document.getElementById("cal-approve-btn").addEventListener("click", async () => {
  const runId = runSelect.value || "";
  const out = document.getElementById("cal-output");
  const res = await fetch("/api/v1/calibration/approve", {
    method: "POST",
    headers: { "Content-Type": "application/json", ...authHeaders() },
    body: JSON.stringify({ run_id: runId, camera_model: document.getElementById("set-camera-model").value.trim() || "auto" }),
  });
  const data = await res.json().catch(() => ({}));
  out.textContent = JSON.stringify(data, null, 2);
});

document.getElementById("save-settings-btn").addEventListener("click", async () => {
  const payload = {
    emissivity: parseFloat(document.getElementById("set-emissivity").value),
    reflected_temp_c: parseFloat(document.getElementById("set-reflected").value),
    humidity_pct: parseFloat(document.getElementById("set-humidity").value),
    distance_m: parseFloat(document.getElementById("set-distance").value),
    fx_nominal: parseFloat(document.getElementById("set-fx").value),
    k1: parseFloat(document.getElementById("set-k1").value),
    gps_gate_m: parseFloat(document.getElementById("set-gps-gate").value),
    workers: parseInt(document.getElementById("set-workers").value, 10),
    seam_blend_px: parseInt(document.getElementById("set-seam-px").value, 10),
    gsd_default: parseFloat(document.getElementById("set-gsd").value),
    dji_irp_exe: document.getElementById("set-dji-sdk").value.trim(),
    dji_sdk_auto_install: document.getElementById("set-dji-sdk-auto-install").checked,
    correct_offsets: document.getElementById("set-correct-offsets").checked,
    developer_mode: document.getElementById("set-dev-mode").checked,
    cross_strip_gate_m: parseFloat(document.getElementById("set-cross-gate").value),
    max_features: parseInt(document.getElementById("set-max-features").value, 10),
    ties_per_pair: parseInt(document.getElementById("set-ties-per-pair").value, 10),
    matcher: document.getElementById("set-matcher").value,
    camera_model: document.getElementById("set-camera-model").value.trim() || "auto",
    fx_source: document.getElementById("set-fx-source").value || "auto",
    sensor_vendor: document.getElementById("set-sensor-vendor").value || "auto",
    tiff_unit: document.getElementById("set-tiff-unit").value || "auto",
    tiff_scale: parseFloat(document.getElementById("set-tiff-scale").value),
    tiff_offset: parseFloat(document.getElementById("set-tiff-offset").value),
    altitude_agl_fallback_m: parseFloat(document.getElementById("set-altitude-fallback").value),
    fallback_gimbal_yaw_deg: parseFloat(document.getElementById("set-fallback-yaw").value),
    fallback_gimbal_pitch_deg: parseFloat(document.getElementById("set-fallback-pitch").value),
    fallback_gimbal_roll_deg: parseFloat(document.getElementById("set-fallback-roll").value),
    surface_model: document.getElementById("set-surface-model").value || "sparse-3d",
    surface_resolution_m: parseFloat(document.getElementById("set-surface-resolution").value),
    surface_support_radius_m: parseFloat(document.getElementById("set-surface-support").value),
    debug_layers: document.getElementById("set-debug-layers").checked,
    use_calibration_memory: document.getElementById("set-use-cal-mem").checked,
    auto_tune_enabled: document.getElementById("set-auto-tune").checked,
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
    settingsMsg.textContent = "Settings saved to files/settings.json.";
    loadSettingsAndApis();
  } else {
    const err = await res.json().catch(() => ({ error: `HTTP ${res.status}` }));
    settingsMsg.textContent = `Save failed: ${err.error}`;
  }
});

document.getElementById("copy-token-btn").addEventListener("click", async () => {
  const v = document.getElementById("set-token").value;
  try {
    await navigator.clipboard.writeText(v);
    settingsMsg.textContent = "Session token copied.";
  } catch {
    settingsMsg.textContent = "Select and copy the token manually.";
  }
});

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

document.getElementById("tool-parity-btn").addEventListener("click", () => runTool("/api/v1/tools/parity"));
document.getElementById("tool-bench-btn").addEventListener("click", () => runTool("/api/v1/tools/benchmark"));
document.getElementById("tool-reflect-btn").addEventListener("click", () => runTool("/api/v1/tools/reflection"));

fetchState();
