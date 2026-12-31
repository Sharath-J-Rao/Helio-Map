"""Install and resolve the DJI Thermal SDK without manual path configuration.

The SDK is obtained from DJI's official download centre page. The page is
resolved at runtime so DJI may update the version or CDN URL without requiring
a Helio Map code edit. A local/existing override always takes precedence.
"""
from __future__ import annotations

import html
import json
import os
import platform
import re
import shutil
import sys
import tempfile
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path, PurePosixPath

DJI_SDK_PAGE = "https://www.dji.com/downloads/softwares/dji-thermal-sdk"
# Official DJI CDN archive currently exposed by the DJI download page.
# Keep this as a fallback because DJI frequently renders its download card client-side.
DJI_SDK_FALLBACKS = (
    ("https://terra-1-g.djicdn.com/2640963bcd8e45c0a4f0cb9829739d6b/TSDK/v1.9/dji_thermal_sdk_v1.9_20260526.zip", "1.9"),
)
MAX_ARCHIVE_BYTES = 1024 * 1024 * 1024
TRUSTED_HOST_SUFFIXES = ("dji.com", "djicdn.com", "dji.net", "amazonaws.com")


def _is_trusted_url(url: str) -> bool:
    parsed = urllib.parse.urlparse(url)
    host = (parsed.hostname or "").lower()
    return parsed.scheme == "https" and any(
        host == suffix or host.endswith("." + suffix) for suffix in TRUSTED_HOST_SUFFIXES
    )


def _download_candidates(page: str) -> list[tuple[str, str]]:
    """Return official Windows SDK zip links from the current DJI page markup."""
    decoded = html.unescape(page).replace("\\/", "/").replace("\\u0026", "&")
    found: dict[str, str] = {}
    patterns = (
        r"""https?://[^\s"'<>\\]+?\.zip(?:\?[^\s"'<>\\]*)?""",
        r"""(?:href|url|downloadUrl|download_url)\s*[=:]\s*["']([^"']+\.zip[^"']*)["']""",
    )
    for pattern in patterns:
        for match in re.finditer(pattern, decoded, flags=re.IGNORECASE):
            value = match.group(1) if match.lastindex else match.group(0)
            value = value.replace("\\/", "/").replace("\\u0026", "&")
            value = urllib.parse.urljoin(DJI_SDK_PAGE, value)
            if not _is_trusted_url(value):
                continue
            low = value.lower()
            if "sdk" not in low and "thermal" not in low:
                continue
            version_match = re.search(r"v(\d+(?:\.\d+)+)", low)
            version = version_match.group(1) if version_match else "0"
            found[value] = version
    return sorted(found.items(), key=lambda item: tuple(int(x) for x in item[1].split(".")), reverse=True)


def _safe_extract(archive: Path, destination: Path) -> None:
    root = destination.resolve()
    with zipfile.ZipFile(archive) as zf:
        for info in zf.infolist():
            name = info.filename.replace("\\", "/")
            member = PurePosixPath(name)
            if member.is_absolute() or any(part in ("", ".", "..") for part in member.parts):
                raise RuntimeError(f"Unsafe SDK archive member: {name}")
            target = (root.joinpath(*member.parts)).resolve()
            if root not in target.parents and target != root:
                raise RuntimeError(f"SDK archive member escapes install folder: {name}")
        zf.extractall(destination)


def _find_executable(root: Path) -> Path | None:
    candidates = sorted(root.rglob("dji_irp.exe"), key=lambda p: (len(p.parts), str(p).lower()))
    for candidate in candidates:
        parent = candidate.parent
        if any(p.suffix.lower() in (".dll", ".ini") for p in parent.iterdir() if p.is_file()):
            return candidate
    return candidates[0] if candidates else None


def resolve_existing(root: Path, override: str = "") -> Path | None:
    options = [
        override,
        os.environ.get("DJI_IRP_EXE", ""),
        shutil.which("dji_irp.exe") or "",
        str(root / "dji_irp.exe"),
    ]
    runtime = root / "files" / "runtime"
    options.extend(str(p) for p in (
        runtime / "dji_thermal_sdk" / "utility" / "bin" / "windows" / "release_x64" / "dji_irp.exe",
        runtime / "dji_thermal_sdk" / "dji_irp.exe",
        runtime / "dji_sdk" / "dji_irp.exe",
    ))
    for value in options:
        if value:
            path = Path(value).expanduser()
            if path.is_file() and path.name.lower() == "dji_irp.exe":
                return path.resolve()
    for location in (runtime / "dji_thermal_sdk", runtime / "dji_sdk"):
        if location.exists():
            found = _find_executable(location)
            if found:
                return found.resolve()
    return None


def ensure_dji_sdk(root: Path, override: str = "", force: bool = False) -> tuple[Path | None, str]:
    """Resolve or install Windows SDK under files/runtime and return (exe, status)."""
    if platform.system() != "Windows":
        return None, "DJI Thermal SDK auto-install is currently configured for Windows; Linux needs its own libdirp sidecar."
    existing = resolve_existing(root, override)
    if existing and not force:
        return existing, "DJI Thermal SDK already available."

    runtime = root / "files" / "runtime"
    install_dir = runtime / "dji_thermal_sdk"
    runtime.mkdir(parents=True, exist_ok=True)
    if force and install_dir.exists():
        shutil.rmtree(install_dir, ignore_errors=True)
    if install_dir.exists():
        found = _find_executable(install_dir)
        if found:
            return found.resolve(), "DJI Thermal SDK found in the Helio Map runtime folder."

    archive_dir = runtime / "downloads"
    archive_dir.mkdir(parents=True, exist_ok=True)
    archive = archive_dir / "dji_thermal_sdk_windows.zip"
    url_override = os.environ.get("HELIOMAP_DJI_SDK_URL", "").strip()
    page_request = urllib.request.Request(
        DJI_SDK_PAGE,
        headers={"User-Agent": "HelioMap/1.1 (DJI Thermal SDK bootstrap)", "Accept": "text/html"},
    )
    with urllib.request.urlopen(page_request, timeout=45) as response:
        page = response.read(12 * 1024 * 1024).decode("utf-8", errors="replace")
        page_url = response.geturl()
    candidates = _download_candidates(page)
    if url_override:
        if not _is_trusted_url(url_override):
            raise RuntimeError("HELIOMAP_DJI_SDK_URL must be an HTTPS DJI/CDN/S3 URL.")
        candidates.insert(0, (url_override, "override"))
    # Prefer the live page's newest link, then the current official CDN archive.
    # Duplicate URLs are removed while preserving order.
    candidates.extend(DJI_SDK_FALLBACKS)
    seen_urls = set()
    candidates = [item for item in candidates if not (item[0] in seen_urls or seen_urls.add(item[0]))]
    if not candidates:
        raise RuntimeError(
            "DJI's official page loaded, but no Windows Thermal SDK ZIP URL could be resolved. "
            f"Open {page_url}, download the Windows SDK ZIP, or set HELIOMAP_DJI_SDK_URL."
        )

    last_error = None
    for url, version in candidates:
        try:
            request = urllib.request.Request(
                url, headers={"User-Agent": "HelioMap/1.1", "Accept": "application/zip,application/octet-stream"}
            )
            temp_path = archive.with_suffix(".download")
            total = 0
            with urllib.request.urlopen(request, timeout=60) as response, temp_path.open("wb") as out:
                final_url = response.geturl()
                if not _is_trusted_url(final_url):
                    raise RuntimeError(f"DJI SDK download redirected to an untrusted host: {final_url}")
                while True:
                    chunk = response.read(1024 * 1024)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > MAX_ARCHIVE_BYTES:
                        raise RuntimeError("DJI SDK archive exceeded the 1 GiB safety limit.")
                    out.write(chunk)
            if not zipfile.is_zipfile(temp_path):
                raise RuntimeError("DJI download did not return a valid ZIP archive.")
            with zipfile.ZipFile(temp_path) as zf:
                names = [n.lower().replace("\\", "/") for n in zf.namelist()]
            if not any(n.endswith("/dji_irp.exe") or n == "dji_irp.exe" for n in names):
                raise RuntimeError("ZIP is not the DJI Thermal SDK (dji_irp.exe is absent).")
            os.replace(temp_path, archive)
            _safe_extract(archive, install_dir)
            found = _find_executable(install_dir)
            if not found:
                raise RuntimeError("SDK extracted, but dji_irp.exe could not be located.")
            status = {
                "source": "official DJI download centre",
                "page": DJI_SDK_PAGE,
                "download_url": url,
                "sdk_version": version,
                "archive_bytes": total,
                "executable": str(found.resolve()),
            }
            (runtime / "dji_sdk_install.json").write_text(json.dumps(status, indent=2), encoding="utf-8")
            return found.resolve(), f"Installed DJI Thermal SDK {version} automatically."
        except Exception as exc:
            last_error = exc
            try:
                temp_path.unlink(missing_ok=True)
            except Exception:
                pass
    raise RuntimeError(f"Could not install DJI Thermal SDK from DJI's official downloads: {last_error}")


if __name__ == "__main__":
    project_root = Path(sys.argv[1]).resolve() if len(sys.argv) > 1 else Path(__file__).resolve().parent.parent
    exe, status = ensure_dji_sdk(project_root, force="--force" in sys.argv)
    print(status)
    print(str(exe) if exe else "dji_irp unavailable")
