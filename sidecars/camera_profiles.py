"""Metadata-first thermal camera identification and conservative optics defaults.

Only manufacturer-documented fields are auto-derived. Unknown intrinsic values
remain explicit operator/learned calibration inputs; they are never guessed.
"""
from __future__ import annotations

import math
import re
from pathlib import Path

MODEL_ALIASES = {
    "MAVIC 3T": "M3T", "MAVIC 3 THERMAL": "M3T", "M3T": "M3T",
    "MAVIC 3T ADVANCED": "M3T ADVANCED", "M3T ADVANCED": "M3T ADVANCED",
    "MATRICE 30T": "M30T", "M30T": "M30T",
    "ZENMUSE H20T": "H20T", "H20T": "H20T",
    "ZENMUSE H20N": "H20N", "H20N": "H20N",
    "ZENMUSE H30T": "H30T", "H30T": "H30T",
    "MATRICE 4T": "M4T", "M4T": "M4T",
    "MATRICE 4TD": "M4TD", "M4TD": "M4TD",
    "MAVIC 2 ENTERPRISE ADVANCED": "M2EA", "M2EA": "M2EA",
    "MATRICE 3TD": "M3TD", "M3TD": "M3TD",
    "VUE PRO R": "VUE PRO R", "DUO PRO R": "DUO PRO R",
    "HADRON 640R": "HADRON 640R", "TZ20-R": "TZ20-R",
    "XT2": "XT2", "XT": "XT",
}

# Values here are sensor format support, not calibration guarantees.
# dfov_deg is supplied only where there is a manufacturer-published thermal DFOV.
PROFILES = {
    "M3T": {"vendor": "DJI", "width": 640, "height": 512, "dfov_deg": 61.0,
            "pixel_pitch_um": 12.0, "decoder": "DJI Thermal SDK",
            "intrinsics_source": "DJI Mavic 3T published DFOV (nominal estimate)",
            "spec_url": "https://enterprise.dji.com/mavic-3-enterprise/specs"},
    "M3T ADVANCED": {"vendor": "DJI", "width": 640, "height": 512, "dfov_deg": 41.2,
                     "pixel_pitch_um": 8.0, "decoder": "DJI Thermal SDK",
                     "intrinsics_source": "DJI Mavic 3T Advanced published DFOV (nominal estimate)",
                     "spec_url": "https://enterprise.dji.com/mavic-3-enterprise/specs"},
    "M30T": {"vendor": "DJI", "width": 640, "height": 512, "dfov_deg": 61.0, "decoder": "DJI Thermal SDK",
             "intrinsics_source": "DJI Matrice 30T published thermal DFOV (nominal estimate)",
             "spec_url": "https://enterprise.dji.com/matrice-30/specs"},
    "H20T": {"vendor": "DJI", "width": 640, "height": 512, "decoder": "DJI Thermal SDK"},
    "H20N": {"vendor": "DJI", "width": 640, "height": 512, "decoder": "DJI Thermal SDK"},
    "H30T": {"vendor": "DJI", "width": 1280, "height": 1024, "dfov_deg": 45.2, "decoder": "DJI Thermal SDK",
             "intrinsics_source": "DJI Zenmuse H30T published thermal DFOV (nominal estimate)",
             "spec_url": "https://enterprise.dji.com/zenmuse-h30-series/specs"},
    "M4T": {"vendor": "DJI", "width": 640, "height": 512, "decoder": "DJI Thermal SDK"},
    "M4TD": {"vendor": "DJI", "width": 640, "height": 512, "decoder": "DJI Thermal SDK"},
    "M2EA": {"vendor": "DJI", "width": 640, "height": 512, "decoder": "DJI Thermal SDK"},
    "M3TD": {"vendor": "DJI", "width": 640, "height": 512, "decoder": "DJI Thermal SDK"},
    "VUE PRO R": {"vendor": "FLIR", "width": 640, "height": 512, "decoder": "FLIR/Planck (not DJI SDK compatible)"},
    "DUO PRO R": {"vendor": "FLIR", "width": 640, "height": 512, "decoder": "FLIR/Planck (not DJI SDK compatible)"},
    "HADRON 640R": {"vendor": "FLIR", "width": 640, "height": 512, "decoder": "Radiometric TIFF"},
    "TZ20-R": {"vendor": "FLIR", "width": 640, "height": 512, "decoder": "Radiometric TIFF"},
    "XT2": {"vendor": "FLIR", "width": 640, "height": 512, "decoder": "FLIR/Planck (not DJI SDK compatible)"},
    "XT": {"vendor": "FLIR", "width": 640, "height": 512, "decoder": "FLIR/Planck (not DJI SDK compatible)"},
}


def normalize_model(model: str | None) -> str:
    value = re.sub(r"\s+", " ", (model or "").strip().upper())
    if not value or value in {"UNKNOWN", "UNIDENTIFIED", "NONE", "N/A"}:
        return "UNKNOWN"
    return MODEL_ALIASES.get(value, value)


def _tag(xmp: str, *names: str) -> str | None:
    for name in names:
        match = re.search(rf"(?:[A-Za-z0-9_-]+:)?{re.escape(name)}=\"([^\"]+)\"", xmp, re.I)
        if match:
            return match.group(1).strip()
    return None


def inspect_image_metadata(path: Path) -> dict:
    """Read bounded JPEG/TIFF header bytes and extract camera, dimensions and pose tags."""
    path = Path(path)
    try:
        data = path.open("rb")
        with data:
            head = data.read(512 * 1024)
    except OSError as exc:
        return {"file": path.name, "error": f"{type(exc).__name__}: {exc}"}
    xmp_match = re.search(rb"<x:xmpmeta.*?</x:xmpmeta>", head, re.S | re.I)
    if not xmp_match:
        return {"file": path.name, "model": "UNKNOWN", "metadata_found": False}
    xmp = xmp_match.group(0).decode("utf-8", errors="replace")
    model_raw = _tag(xmp, "Model", "CameraModel", "Camera:Model") or ""
    model = normalize_model(model_raw)
    width_raw = _tag(xmp, "ImageWidth", "PixelXDimension", "ImageWidthPixels", "ThermalImageWidth")
    height_raw = _tag(xmp, "ImageLength", "ImageHeight", "PixelYDimension", "ImageHeightPixels", "ThermalImageHeight")
    profile = PROFILES.get(model, {})
    try:
        width = int(width_raw) if width_raw else profile.get("width")
        height = int(height_raw) if height_raw else profile.get("height")
    except (TypeError, ValueError):
        width, height = profile.get("width"), profile.get("height")
    def number(*tags):
        raw = _tag(xmp, *tags)
        try:
            return float(raw) if raw is not None else None
        except ValueError:
            return None
    return {
        "file": path.name, "model_raw": model_raw or None, "model": model,
        "vendor": profile.get("vendor", "unknown"), "width": width, "height": height,
        "metadata_found": True,
        "latitude": number("GpsLatitude"), "longitude": number("GpsLongitude"),
        "relative_altitude_m": number("RelativeAltitude"),
        "flight_yaw_deg": number("FlightYawDegree"),
        "gimbal_yaw_deg": number("GimbalYawDegree"),
        "gimbal_pitch_deg": number("GimbalPitchDegree"),
        "gimbal_roll_deg": number("GimbalRollDegree"),
        "captured_at": _tag(xmp, "CreateDate", "DateTimeOriginal", "AbsoluteAltitude"),
        "profile": profile,
    }


def nominal_fx_px(model: str, width: int, height: int) -> tuple[float | None, str]:
    """Derive focal pixels only from a published diagonal FOV and actual image size."""
    normalized = normalize_model(model)
    profile = PROFILES.get(normalized, {})
    dfov = profile.get("dfov_deg")
    if dfov is None or width <= 0 or height <= 0:
        return None, "not published; use learned calibration or the explicit manual fallback"
    diagonal_pixels = math.hypot(float(width), float(height))
    focal = diagonal_pixels / (2.0 * math.tan(math.radians(float(dfov)) / 2.0))
    return focal, str(profile.get("intrinsics_source", "manufacturer specification"))
