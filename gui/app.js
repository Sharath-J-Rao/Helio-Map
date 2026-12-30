let appState = null;
let activeView = "measured";
let pollTimer = null;

const runSelect = document.getElementById("run-select");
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

async function fetchState() {
  const res = await fetch("/api/state");
  appState = await res.json();
  render();
}

function fmtNum(n) {
  return typeof n === "number" ? n.toLocaleString() : "—";
}

function render() {
  if (!appState) return;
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
    document.getElementById("kpi-ingested").textContent = m ? fmtNum(m.frames_ingested) : "—";
    document.getElementById("kpi-quarantined").textContent = m ? fmtNum(m.frames_quarantined) : "—";
    document.getElementById("kpi-epsg").textContent = m ? `EPSG:${m.epsg}` : "—";
    document.getElementById("kpi-valid").textContent = m ? fmtNum(m.sample_transfer.measured_valid_pixels) : "—";
    document.getElementById("kpi-filled").textContent = m ? fmtNum(m.sample_transfer.continuous_filled_pixels) : "—";
    document.getElementById("kpi-resampling").textContent = m ? m.resampling_measured.toUpperCase() : "NEAREST";
    document.getElementById("manifest-pre").textContent = m ? JSON.stringify(m, null, 2) : "No manifest found.";

    zoomBtn.disabled = !run.has_zoom;
    if (activeView === "zoom" && !run.has_zoom) activeView = "measured";

    const showPreview = activeView === "zoom" ? run.has_zoom : run.has_preview;
    if (showPreview) {
      previewImg.hidden = false;
      previewEmpty.hidden = true;
      previewImg.src = `/api/preview/${encodeURIComponent(run.id)}/${activeView}?t=${Date.now()}`;
      viewerTitle.textContent = activeView === "zoom" ? `${run.id} — Before / After Alignment` : `${run.id} — Measured Orthomosaic`;
      viewerPill.textContent = activeView === "zoom" ? "SIFT + RANSAC Verification" : "Authoritative Measured Raster (True NoData)";
    } else {
      previewImg.hidden = true;
      previewEmpty.hidden = false;
    }

    fileChips.innerHTML = "";
    for (const fn of run.files) {
      const s = document.createElement("span");
      s.className = "chip";
      s.textContent = fn;
      fileChips.appendChild(s);
    }
  }

  document.getElementById("inputs-summary").textContent = `${appState.inputs_count} frame(s) in files/inputs/`;
  const quarEntries = appState.quarantine.entries || [];
  document.getElementById("quar-badge").textContent = String(quarEntries.length);

  const quarBody = document.getElementById("quar-tbody");
  quarBody.innerHTML = "";
  for (const e of quarEntries) {
    const tr = document.createElement("tr");
    tr.innerHTML = `<td>${e.file_name}</td><td>${e.reason}</td>`;
    quarBody.appendChild(tr);
  }

  const sensBody = document.getElementById("sensors-tbody");
  sensBody.innerHTML = "";
  for (const s of appState.sensors) {
    const tr = document.createElement("tr");
    tr.innerHTML = `<td>${s.vendor}</td><td>${s.model}</td><td>${s.resolution}</td><td>${s.decoder}</td><td>${s.support}</td>`;
    sensBody.appendChild(tr);
  }

  const job = appState.job;
  jobStage.textContent = job.stage;
  if (job.running) {
    jobProgress.removeAttribute("value");
    jobPct.textContent = "…";
  } else {
    jobProgress.value = job.progress;
    jobPct.textContent = `${job.progress}%`;
  }
  const lastLog = job.log && job.log.length ? job.log[job.log.length - 1] : "Ready.";
  jobStatus.textContent = lastLog;
  document.getElementById("run-sift-btn").disabled = job.running || !appState.has_cached_ir;
  document.getElementById("run-test-btn").disabled = job.running;

  if (job.running && !pollTimer) {
    pollTimer = setInterval(fetchState, 1500);
  } else if (!job.running && pollTimer) {
    clearInterval(pollTimer);
    pollTimer = null;
  }
}

runSelect.addEventListener("change", render);

for (const btn of document.querySelectorAll("[data-view]")) {
  btn.addEventListener("click", () => {
    activeView = btn.dataset.view;
    for (const b of document.querySelectorAll("[data-view]")) {
      b.classList.toggle("active", b === btn);
    }
    render();
  });
}

async function startJob(kind) {
  const gsd = parseFloat(document.getElementById("gsd-select").value);
  await fetch("/api/run", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ kind, gsd }),
  });
  await fetchState();
}

document.getElementById("run-sift-btn").addEventListener("click", () => startJob("stitch_cached"));
document.getElementById("run-test-btn").addEventListener("click", () => startJob("test"));

const dropzone = document.getElementById("dropzone");
const fileInput = document.getElementById("file-input");

async function uploadFiles(fileList) {
  if (!fileList || !fileList.length) return;
  const fd = new FormData();
  for (const f of fileList) fd.append("files", f);
  jobStatus.textContent = `Uploading ${fileList.length} file(s)…`;
  const res = await fetch("/api/upload", { method: "POST", body: fd });
  const data = await res.json();
  jobStatus.textContent = `Saved ${data.count} file(s) to files/inputs/.`;
  await fetchState();
}

fileInput.addEventListener("change", () => uploadFiles(fileInput.files));
dropzone.addEventListener("dragover", (e) => { e.preventDefault(); dropzone.classList.add("dragover"); });
dropzone.addEventListener("dragleave", () => dropzone.classList.remove("dragover"));
dropzone.addEventListener("drop", (e) => {
  e.preventDefault();
  dropzone.classList.remove("dragover");
  uploadFiles(e.dataTransfer.files);
});

fetchState();
