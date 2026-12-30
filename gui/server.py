"""Lightweight zero-dependency local HTTP server for the Helio Map GUI.

Serves static files from `gui/` and exposes JSON/image APIs backed directly
by `files/` (outputs, inputs, quarantine, cache) and `target/release/heliomap.exe`.
"""

import cgi
import json
import mimetypes
import subprocess
import threading
import urllib.parse
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
GUI_DIR = ROOT / "gui"
FILES_DIR = ROOT / "files"
OUTPUTS_DIR = FILES_DIR / "outputs"
INPUTS_DIR = FILES_DIR / "inputs"
QUAR_FILE = FILES_DIR / "quarantine" / "quarantined_frames.json"
CACHE_DIR = FILES_DIR / "cache"
HELIOMAP_EXE = ROOT / "target" / "release" / "heliomap.exe"

STATE_LOCK = threading.Lock()
ACTIVE_PROC: subprocess.Popen | None = None
CANCEL_REQUESTED = False
JOB_STATE = {
    "running": False,
    "stage": "Idle",
    "progress": 0,
    "log": [],
    "last_exit": None,
}

SENSOR_REGISTRY = [
    ("DJI", "M3T", "640x512", "DJI Thermal SDK v1.7", "Verified (Bench + 354 Real Frames)"),
    ("DJI", "M3TD", "640x512", "DJI Thermal SDK v1.7", "Candidate (Awaiting Parity)"),
    ("DJI", "M30T", "640x512", "DJI Thermal SDK v1.7", "Candidate (Awaiting Parity)"),
    ("DJI", "M4T", "640x512", "DJI Thermal SDK v1.7", "Candidate (Awaiting Parity)"),
    ("DJI", "H20T", "640x512", "DJI Thermal SDK v1.7", "Candidate (Awaiting Parity)"),
    ("DJI", "H20N", "640x512", "DJI Thermal SDK v1.7", "Candidate (Awaiting Parity)"),
    ("DJI", "H30T", "1280x1024", "DJI Thermal SDK v1.7", "Candidate (Awaiting Parity)"),
    ("DJI", "M2EA", "640x512", "DJI Thermal SDK v1.7", "Candidate (Awaiting Parity)"),
    ("DJI", "XTS", "640x512", "DJI Thermal SDK v1.7", "Candidate (Awaiting Parity)"),
    ("FLIR", "Vue Pro R", "640x512", "Planck FFF", "Candidate (Awaiting Parity)"),
    ("FLIR", "Duo Pro R", "640x512", "Planck FFF", "Candidate (Awaiting Parity)"),
    ("FLIR", "Hadron 640R", "640x512", "Radiometric TIFF", "Candidate (Awaiting Parity)"),
    ("FLIR", "TZ20-R", "640x512", "Radiometric TIFF", "Candidate (Awaiting Parity)"),
    ("FLIR", "XT2", "640x512", "Planck FFF", "Candidate (Awaiting Parity)"),
    ("FLIR", "XT", "640x512", "Planck FFF", "Candidate (Awaiting Parity)"),
]


def _append_log(msg: str, stage: str | None = None, progress: int | None = None) -> None:
    with STATE_LOCK:
        JOB_STATE["log"].append(msg)
        JOB_STATE["log"] = JOB_STATE["log"][-80:]
        if stage is not None:
            JOB_STATE["stage"] = stage
        if progress is not None:
            JOB_STATE["progress"] = progress


def _render_preview_if_missing(run_dir: Path) -> Path | None:
    preview = run_dir / "preview_measured.png"
    if preview.exists():
        return preview
    tif = run_dir / "orthomosaic_measured_cog.tif"
    if not tif.exists():
        tif = run_dir / "orthomosaic_measured_f32.tif"
    if not tif.exists():
        return None
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
        import numpy as np
        import rasterio

        with rasterio.open(tif) as src:
            a = src.read(1)
        vis = np.where(a == -9999.0, np.nan, a)
        valid = vis[np.isfinite(vis)]
        if valid.size == 0:
            return None
        p2, p98 = np.percentile(valid, [2, 98])
        fig, ax = plt.subplots(figsize=(8, 7), dpi=130)
        cmap = plt.cm.inferno.copy()
        cmap.set_bad(color="#151821")
        im = ax.imshow(vis, cmap=cmap, vmin=p2, vmax=p98)
        plt.colorbar(im, ax=ax, shrink=0.78, label="Temperature (°C, p2–p98 stretch)")
        ax.set_title(f"Helio Map — {run_dir.name} (measured, NEAREST)")
        ax.axis("off")
        plt.tight_layout()
        plt.savefig(preview, bbox_inches="tight", facecolor="#151821")
        plt.close(fig)
        return preview
    except Exception:
        return None


def _run_subprocess(cmd: list[str], cwd: str) -> tuple[int, str, str]:
    global ACTIVE_PROC
    with STATE_LOCK:
        if CANCEL_REQUESTED:
            return (-1, "", "Cancelled")
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, cwd=cwd)
        ACTIVE_PROC = proc
    out, err = proc.communicate()
    with STATE_LOCK:
        if ACTIVE_PROC is proc:
            ACTIVE_PROC = None
    return (proc.returncode, out, err)


def _run_job(kind: str, gsd: float) -> None:
    try:
        if kind == "test":
            _append_log("Running synthetic vertical-slice check…", "Synthetic Test", 25)
            cmd = [str(HELIOMAP_EXE), "--workspace-root", str(ROOT), "--mode", "test", "--run-id", "latest"]
            rc, out, err = _run_subprocess(cmd, str(ROOT))
            with STATE_LOCK:
                cancelled = CANCEL_REQUESTED
            if cancelled:
                _append_log("Job cancelled by user.", "Cancelled", 0)
            else:
                _append_log(out.strip() or err.strip(), "Done" if rc == 0 else "Failed", 100)
            with STATE_LOCK:
                JOB_STATE["last_exit"] = rc
            return

        if kind == "stitch_cached":
            run_id = f"ir_k1_{int(round(gsd * 100)):02d}cm"
            solved = CACHE_DIR / "ir_poses_k1.csv"
            if not solved.exists():
                _append_log("Solving 4-DOF + k1 bundle adjustment…", "Aligning", 20)
                rc, out, err = _run_subprocess(
                    [
                        "python", str(ROOT / "sidecars" / "bundle_adjust_4dof.py"),
                        "--metadata-csv", str(CACHE_DIR / "ir_metadata.csv"),
                        "--cache-dir", str(CACHE_DIR / "decoded_ir"),
                        "--out-csv", str(solved),
                        "--k1", "-0.20",
                    ],
                    str(ROOT),
                )
                if rc != 0:
                    _append_log(err.strip() or "Alignment cancelled/failed.", "Cancelled" if CANCEL_REQUESTED else "Failed", 0)
                    return
            _append_log(f"Running heliomap.exe (k1=-0.20) at {gsd:.2f} m/px GSD…", "Warping", 55)
            rc, out, err = _run_subprocess(
                [
                    str(HELIOMAP_EXE), "--workspace-root", str(ROOT), "--mode", "production",
                    "--run-id", run_id, "--metadata-csv", str(solved), "--gsd", str(gsd),
                    "--fx", "819.25", "--k1", "-0.20",
                ],
                str(ROOT),
            )
            with STATE_LOCK:
                cancelled = CANCEL_REQUESTED
            if cancelled:
                _append_log("Job cancelled by user.", "Cancelled", 0)
                return
            _append_log(out.strip() or err.strip(), "Packaging COG", 80)
            if rc == 0:
                out_dir = OUTPUTS_DIR / run_id
                rc2, _, err2 = _run_subprocess(
                    [
                        "python", str(ROOT / "sidecars" / "cog_validator" / "package_and_validate_cog.py"),
                        str(out_dir / "orthomosaic_measured_f32.tif"),
                        str(out_dir / "orthomosaic_measured_cog.tif"),
                        "--georef", str(out_dir / "grid_georef.json"),
                    ],
                    str(ROOT),
                )
                if rc2 != 0:
                    _append_log(err2.strip() or "COG step cancelled/failed.", "Cancelled" if CANCEL_REQUESTED else "Failed", 0)
                    return
                _render_preview_if_missing(out_dir)
                _append_log(f"Complete -> files/outputs/{run_id}/", "Done", 100)
            with STATE_LOCK:
                JOB_STATE["last_exit"] = rc
    except Exception as exc:
        _append_log(f"Error: {exc}", "Failed", 0)
        with STATE_LOCK:
            JOB_STATE["last_exit"] = 1
    finally:
        with STATE_LOCK:
            JOB_STATE["running"] = False


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt: str, *args) -> None:
        return

    def _cors_headers(self) -> None:
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")

    def do_OPTIONS(self) -> None:
        self.send_response(204)
        self._cors_headers()
        self.end_headers()

    def _send_json(self, payload: object, code: int = 200) -> None:
        body = json.dumps(payload, indent=2).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self._cors_headers()
        self.end_headers()
        self.wfile.write(body)

    def _send_file(self, path: Path) -> None:
        if not path.exists() or not path.is_file():
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        mime, _ = mimetypes.guess_type(str(path))
        data = path.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", mime or "application/octet-stream")
        self.send_header("Content-Length", str(len(data)))
        self._cors_headers()
        self.end_headers()
        self.wfile.write(data)

    def _connector_runs_payload(self) -> list[dict]:
        runs = []
        if not OUTPUTS_DIR.exists():
            return runs
        for d in sorted(OUTPUTS_DIR.iterdir(), key=lambda p: p.stat().st_mtime, reverse=True):
            if not d.is_dir():
                continue
            man_p = d / "run_manifest.json"
            geo_p = d / "grid_georef.json"
            manifest = json.loads(man_p.read_text(encoding="utf-8")) if man_p.exists() else None
            georef = json.loads(geo_p.read_text(encoding="utf-8")) if geo_p.exists() else None
            base = f"/api/v1/heliorise/runs/{d.name}/artifacts"
            files = {f.name: f"{base}/{f.name}" for f in d.iterdir() if f.is_file()}
            runs.append({
                "run_id": d.name,
                "epsg": georef.get("epsg") if georef else (manifest.get("epsg") if manifest else None),
                "gsd_m": georef.get("gsd_m") if georef else None,
                "nodata": georef.get("nodata", -9999.0) if georef else -9999.0,
                "primary_measurement_url": files.get("orthomosaic_measured_cog.tif"),
                "continuous_display_url": files.get("orthomosaic_continuous_cog.tif"),
                "estimated_fill_mask_url": files.get("estimated_fill_mask_u8.tif"),
                "manifest": manifest,
                "artifacts": files,
            })
        return runs

    def do_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path

        if path == "/api/v1/heliorise/health":
            with STATE_LOCK:
                running = JOB_STATE["running"]
            return self._send_json({
                "service": "helio-map",
                "connector_version": "1.0",
                "spec_version": "v17.3",
                "engine_ready": HELIOMAP_EXE.exists(),
                "supported_sensors": len(SENSOR_REGISTRY),
                "job_running": running,
                "stats_policy": "Use primary_measurement_url (true NoData) or mask estimated_fill_mask_u8 == 0",
            })

        if path == "/api/v1/heliorise/runs":
            return self._send_json({"runs": self._connector_runs_payload()})

        if path.startswith("/api/v1/heliorise/runs/") and "/artifacts/" in path:
            rest = path[len("/api/v1/heliorise/runs/"):]
            run_id, _, filename = rest.partition("/artifacts/")
            target = (OUTPUTS_DIR / run_id / Path(filename).name).resolve()
            if OUTPUTS_DIR.resolve() not in target.parents:
                return self.send_error(HTTPStatus.FORBIDDEN)
            return self._send_file(target)

        if path == "/api/v1/heliorise/jobs/current":
            with STATE_LOCK:
                return self._send_json(dict(JOB_STATE))

        if path == "/api/state":
            runs = []
            if OUTPUTS_DIR.exists():
                for d in sorted(OUTPUTS_DIR.iterdir(), key=lambda p: p.stat().st_mtime, reverse=True):
                    if not d.is_dir():
                        continue
                    man_p = d / "run_manifest.json"
                    manifest = json.loads(man_p.read_text(encoding="utf-8")) if man_p.exists() else None
                    has_zoom = (d / "before_after_ba_zoom.png").exists() or (d / "before_after_sift_zoom.png").exists()
                    runs.append({
                        "id": d.name,
                        "manifest": manifest,
                        "has_preview": (d / "preview_measured.png").exists() or (d / "orthomosaic_measured_cog.tif").exists(),
                        "has_zoom": has_zoom,
                        "files": sorted(f.name for f in d.iterdir() if f.is_file()),
                    })
            inputs = sorted(f.name for f in INPUTS_DIR.glob("*") if f.is_file()) if INPUTS_DIR.exists() else []
            quar = json.loads(QUAR_FILE.read_text(encoding="utf-8")) if QUAR_FILE.exists() else {"entries": []}
            with STATE_LOCK:
                job = dict(JOB_STATE)
            return self._send_json({
                "runs": runs,
                "inputs_count": len(inputs),
                "inputs_sample": inputs[:12],
                "quarantine": quar,
                "sensors": [
                    {"vendor": v, "model": m, "resolution": r, "decoder": d, "support": s}
                    for v, m, r, d, s in SENSOR_REGISTRY
                ],
                "job": job,
                "has_cached_ir": (CACHE_DIR / "ir_metadata.csv").exists(),
            })

        if path.startswith("/api/preview/"):
            parts = path.strip("/").split("/")
            if len(parts) >= 3:
                run_id = parts[2]
                kind = parts[3] if len(parts) >= 4 else "measured"
                run_dir = (OUTPUTS_DIR / run_id).resolve()
                if OUTPUTS_DIR.resolve() not in run_dir.parents:
                    return self.send_error(HTTPStatus.FORBIDDEN)
                if kind == "zoom":
                    ba_zoom = run_dir / "before_after_ba_zoom.png"
                    return self._send_file(ba_zoom if ba_zoom.exists() else run_dir / "before_after_sift_zoom.png")
                img = _render_preview_if_missing(run_dir)
                return self._send_file(img) if img else self.send_error(HTTPStatus.NOT_FOUND)

        if path == "/" or path == "/index.html":
            return self._send_file(GUI_DIR / "index.html")
        if path in ("/styles.css", "/app.js"):
            return self._send_file(GUI_DIR / path.lstrip("/"))
        self.send_error(HTTPStatus.NOT_FOUND)

    def do_POST(self) -> None:
        global CANCEL_REQUESTED
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path in ("/api/cancel", "/api/v1/heliorise/jobs/cancel"):
            with STATE_LOCK:
                CANCEL_REQUESTED = True
                proc = ACTIVE_PROC
                JOB_STATE["stage"] = "Cancelling"
            if proc is not None:
                try:
                    proc.terminate()
                except Exception:
                    pass
            return self._send_json({"cancelling": True})

        if parsed.path in ("/api/run", "/api/v1/heliorise/jobs"):
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length) or b"{}")
            kind = body.get("kind", "test")
            gsd = float(body.get("gsd", 0.10))
            with STATE_LOCK:
                if JOB_STATE["running"]:
                    return self._send_json({"error": "A job is already running"}, 409)
                CANCEL_REQUESTED = False
                JOB_STATE.update({"running": True, "stage": "Starting", "progress": 5, "log": [], "last_exit": None})
            threading.Thread(target=_run_job, args=(kind, gsd), daemon=True).start()
            return self._send_json({"started": True, "kind": kind, "gsd": gsd})

        if parsed.path == "/api/upload":
            INPUTS_DIR.mkdir(parents=True, exist_ok=True)
            form = cgi.FieldStorage(
                fp=self.rfile,
                headers=self.headers,
                environ={"REQUEST_METHOD": "POST", "CONTENT_TYPE": self.headers.get("Content-Type", "")},
            )
            saved = []
            items = form["files"] if "files" in form else []
            if not isinstance(items, list):
                items = [items]
            for item in items:
                if getattr(item, "filename", None):
                    safe_name = Path(item.filename).name
                    (INPUTS_DIR / safe_name).write_bytes(item.file.read())
                    saved.append(safe_name)
            return self._send_json({"saved": saved, "count": len(saved)})

        self.send_error(HTTPStatus.NOT_FOUND)


def main() -> None:
    for sub in ("inputs", "outputs", "cache", "quarantine", "logs", "runtime", "models"):
        (FILES_DIR / sub).mkdir(parents=True, exist_ok=True)
    port = 8765
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    print(f"Helio Map GUI running at http://127.0.0.1:{port}/")
    server.serve_forever()


if __name__ == "__main__":
    main()
