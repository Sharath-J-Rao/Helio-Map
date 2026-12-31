"""Idempotent zero-manual-setup bootstrapper for Helio Map v1.0.

Ensures every runtime folder and required Python package lives inside `files/`.
Anything already present is skipped automatically for fast startup.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import webbrowser
from importlib.machinery import PathFinder
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FILES_DIR = ROOT / "files"
RUNTIME_DIR = FILES_DIR / "runtime"
PYDEPS_DIR = RUNTIME_DIR / "pydeps"
STATUS_FILE = RUNTIME_DIR / "bootstrap_status.json"

SUBDIRS = (
    "inputs",
    "outputs",
    "cache",
    "cache/decoded_hashed",
    "calibration_profiles",
    "quarantine",
    "logs",
    "runtime",
    "runtime/pydeps",
    "models",
    "parity_samples",
)

# (import_name, pip_spec)
REQUIRED_PACKAGES = [
    ("numpy", "numpy"),
    ("cv2", "opencv-python-headless"),
    ("scipy", "scipy"),
    ("matplotlib", "matplotlib"),
    ("pyproj", "pyproj"),
    ("rasterio", "rasterio"),
    ("rio_cogeo", "rio-cogeo"),
    ("flyr", "flyr"),
]


def _ensure_dirs() -> list[str]:
    created = []
    for sub in SUBDIRS:
        p = FILES_DIR / sub
        if not p.exists():
            p.mkdir(parents=True, exist_ok=True)
            created.append(str(p.relative_to(ROOT)))
    return created


def _has_module(mod_name: str) -> bool:
    """Return true only when the module is installed in this project's permanent pydeps.

    A globally installed module is deliberately not sufficient: the launcher must
    keep a self-contained dependency set under files/runtime/pydeps so the app
    survives changes to the user's Python environment.
    """
    if not PYDEPS_DIR.is_dir():
        return False
    try:
        return PathFinder.find_spec(mod_name, [str(PYDEPS_DIR)]) is not None
    except (ImportError, ValueError, OSError):
        return False


def _ensure_packages() -> tuple[list[str], list[str]]:
    installed, skipped = [], []
    missing_specs = []
    for mod_name, spec in REQUIRED_PACKAGES:
        if _has_module(mod_name):
            skipped.append(spec)
        else:
            missing_specs.append(spec)
    if missing_specs:
        print(f"[bootstrap] Installing missing package(s) into files/runtime/pydeps: {', '.join(missing_specs)}", flush=True)
        cmd = [
            sys.executable, "-m", "pip", "install",
            "--upgrade", "--no-warn-script-location",
            "--target", str(PYDEPS_DIR),
            *missing_specs,
        ]
        res = subprocess.run(cmd)
        if res.returncode != 0:
            print("[bootstrap] WARNING: pip install returned non-zero exit code.", flush=True)
        else:
            installed.extend(missing_specs)
    return installed, skipped


def _ensure_settings() -> bool:
    settings_p = FILES_DIR / "settings.json"
    if settings_p.exists():
        return False
    default = {
        "input_dir": "files/inputs",
        "output_dir": "files/outputs",
        "cache_dir": "files/cache/decoded_hashed",
        "profiles_dir": "files/calibration_profiles",
        "models_dir": "files/models",
        "parity_samples_dir": "files/parity_samples",
        "developer_mode": False,
        "use_calibration_memory": True,
        "auto_tune_enabled": True,
    }
    settings_p.write_text(json.dumps(default, indent=2), encoding="utf-8")
    return True


def main() -> None:
    created_dirs = _ensure_dirs()
    installed, skipped = _ensure_packages()
    settings_created = _ensure_settings()

    settings_path = FILES_DIR / "settings.json"
    try:
        saved_settings = json.loads(settings_path.read_text(encoding="utf-8")) if settings_path.exists() else {}
    except Exception:
        saved_settings = {}
    configured_sdk = str(saved_settings.get("dji_irp_exe") or "").strip()
    dji_irp = os.environ.get("DJI_IRP_EXE", "").strip() or configured_sdk
    sdk_status = "Not checked"
    try:
        if saved_settings.get("dji_sdk_auto_install", True):
            from dji_sdk_manager import ensure_dji_sdk
            sdk_exe, sdk_status = ensure_dji_sdk(ROOT, override=dji_irp)
            if sdk_exe:
                dji_irp = str(sdk_exe)
                saved_settings["dji_irp_exe"] = dji_irp
                settings_path.write_text(json.dumps(saved_settings, indent=2), encoding="utf-8")
        else:
            sdk_status = "Automatic SDK installation is disabled in settings."
    except Exception as exc:
        sdk_status = f"Automatic DJI SDK setup failed: {type(exc).__name__}: {exc}"

    status = {
        "files_dir": str(FILES_DIR),
        "created_dirs": created_dirs,
        "packages_installed": installed,
        "packages_skipped": skipped,
        "settings_created": settings_created,
        "dji_irp_found": bool(dji_irp and Path(dji_irp).is_file()),
        "dji_irp_path": dji_irp,
        "dji_sdk_status": sdk_status,
        "heliomap_exe_found": (ROOT / "target" / "release" / "heliomap.exe").exists(),
    }
    STATUS_FILE.write_text(json.dumps(status, indent=2), encoding="utf-8")
    print(
        f"[bootstrap] Ready | dirs_created={len(created_dirs)} | "
        f"installed={len(installed)} | skipped={len(skipped)} | "
        f"dji_irp={'OK' if status['dji_irp_found'] else 'MISSING'}",
        flush=True,
    )

    if "--check-only" in sys.argv:
        return

    env = os.environ.copy()
    if dji_irp:
        env["DJI_IRP_EXE"] = dji_irp
    existing_pp = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = f"{PYDEPS_DIR}{os.pathsep}{existing_pp}" if existing_pp else str(PYDEPS_DIR)

    if "--no-browser" not in sys.argv:
        try:
            webbrowser.open("http://127.0.0.1:8765/")
        except Exception:
            pass
    subprocess.run([sys.executable, str(ROOT / "gui" / "server.py")], cwd=str(ROOT), env=env)


if __name__ == "__main__":
    main()
