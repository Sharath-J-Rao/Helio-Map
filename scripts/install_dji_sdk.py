"""Download and locally install DJI Thermal SDK after explicit license acceptance.

The SDK remains in files/runtime/dji_thermal_sdk and is not redistributed by Helio Map.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import sys
import urllib.request
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FILES = ROOT / "files"
SDK_DIR = FILES / "runtime" / "dji_thermal_sdk"
SETTINGS = FILES / "settings.json"
DJI_PAGE = "https://www.dji.com/downloads/softwares/dji-thermal-sdk"
# DJI-hosted CDN fallback for the public v1.9 package. The page is checked first.
FALLBACK_URL = "https://terra-1-g.djicdn.com/2640963bcd8e45c0a4f0cb9829739d6b/TSDK/v1.9/dji_thermal_sdk_v1.9_20260526.zip"


def _download_url() -> str:
    request = urllib.request.Request(DJI_PAGE, headers={"User-Agent": "HelioMap-SDK-Bootstrap/1.0"})
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            page = response.read(8 * 1024 * 1024).decode("utf-8", "ignore")
        links = re.findall(r"""https?://[^"'\\s<>]+?\\.zip(?:\\?[^"'\\s<>]*)?""", page, re.I)
        candidates = [u.replace("&amp;", "&") for u in links if "djicdn.com" in u.lower() and "tsdk" in u.lower()]
        if candidates:
            return candidates[0]
    except Exception as exc:
        print(f"[DJI SDK] Could not inspect DJI download page ({exc}); trying the official CDN fallback.")
    return FALLBACK_URL


def _find_executable(root: Path) -> Path | None:
    matches = list(root.rglob("dji_irp.exe")) if os.name == "nt" else list(root.rglob("dji_irp"))
    preferred = [p for p in matches if "release_x64" in str(p).lower() or "release" in str(p).lower()]
    return (preferred or matches)[0] if (preferred or matches) else None


def _record_sdk(executable: Path) -> None:
    try:
        data = json.loads(SETTINGS.read_text(encoding="utf-8")) if SETTINGS.exists() else {}
        if not isinstance(data, dict):
            data = {}
        if not str(data.get("dji_irp_exe") or "").strip():
            data["dji_irp_exe"] = str(executable.resolve())
            SETTINGS.parent.mkdir(parents=True, exist_ok=True)
            SETTINGS.write_text(json.dumps(data, indent=2), encoding="utf-8")
    except Exception as exc:
        print(f"[DJI SDK] Could not save SDK path in settings: {exc}")
    os.environ["DJI_IRP_EXE"] = str(executable.resolve())


def ensure_dji_sdk() -> str:
    configured = os.environ.get("DJI_IRP_EXE", "").strip()
    if configured and Path(configured).is_file():
        return str(Path(configured).resolve())
    if os.name == "nt":
        name = "dji_irp.exe"
    else:
        name = "dji_irp"
    on_path = shutil.which(name)
    if on_path:
        _record_sdk(Path(on_path))
        return str(Path(on_path).resolve())
    existing = _find_executable(SDK_DIR)
    if existing:
        _record_sdk(existing)
        return str(existing.resolve())

    if "--check-only" in sys.argv or "--no-dji-sdk" in sys.argv:
        print("[DJI SDK] Not installed. Run launch_helio_map.bat to install it.")
        return ""

    print("\n[DJI SDK] Required to decode DJI radiometric JPEGs.")
    print("[DJI SDK] Helio Map will download the vendor package from DJI and keep it under files/runtime/.")
    print("[DJI SDK] The SDK is proprietary; it is not bundled or redistributed by this repository.")
    if not sys.stdin.isatty():
        print("[DJI SDK] No interactive terminal is available. Download skipped; use Settings to set DJI_IRP_EXE.")
        return ""
    consent = input("Type DOWNLOAD to fetch the DJI Thermal SDK package: ").strip()
    if consent != "DOWNLOAD":
        print("[DJI SDK] Download skipped. DJI R-JPEG processing will remain unavailable until configured.")
        return ""

    archive = FILES / "runtime" / "dji_thermal_sdk_download.zip"
    archive.parent.mkdir(parents=True, exist_ok=True)
    url = _download_url()
    print(f"[DJI SDK] Downloading vendor package: {url}")
    request = urllib.request.Request(url, headers={"User-Agent": "HelioMap-SDK-Bootstrap/1.0"})
    try:
        with urllib.request.urlopen(request, timeout=60) as response, archive.open("wb") as out:
            shutil.copyfileobj(response, out, length=1024 * 1024)
        with zipfile.ZipFile(archive) as zf:
            license_names = [n for n in zf.namelist() if Path(n).name.lower() in ("license.txt", "license")]
            license_text = zf.read(license_names[0]).decode("utf-8", "replace") if license_names else "No license file was found in the package. Review DJI's current license before proceeding."
            print("\n========== DJI THERMAL SDK LICENSE ==========")
            print(license_text[:12000])
            print("========== END DJI LICENSE ==========")
            accepted = input("Type I AGREE only if you accept DJI's SDK license: ").strip()
            if accepted != "I AGREE":
                print("[DJI SDK] License not accepted; package will not be extracted or used.")
                return ""
            temp = SDK_DIR.with_name("dji_thermal_sdk.installing")
            if temp.exists():
                shutil.rmtree(temp)
            temp.mkdir(parents=True)
            zf.extractall(temp)
        executable = _find_executable(temp)
        if not executable:
            shutil.rmtree(temp, ignore_errors=True)
            raise RuntimeError("The DJI package did not contain dji_irp executable for this platform.")
        if SDK_DIR.exists():
            shutil.rmtree(SDK_DIR)
        temp.replace(SDK_DIR)
        executable = SDK_DIR / executable.relative_to(temp)
        _record_sdk(executable)
        print(f"[DJI SDK] Installed and configured: {executable}")
        return str(executable.resolve())
    except Exception as exc:
        print(f"[DJI SDK] Installation failed: {type(exc).__name__}: {exc}")
        return ""
    finally:
        try:
            archive.unlink(missing_ok=True)
        except OSError:
            pass


if __name__ == "__main__":
    ensure_dji_sdk()
