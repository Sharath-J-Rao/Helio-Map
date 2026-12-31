"""Radiometric decoding and pose-metadata extraction for DJI, FLIR and TIFF.

Output contract: a finite 2-D float32 array in degrees Celsius. Colour palettes,
display rasters and uncalibrated digital counts are never accepted as temperature.
"""
from __future__ import annotations

import math
import re
from pathlib import Path
from typing import Any

import numpy as np
import rasterio

SUPPORTED_SUFFIXES = {".jpg", ".jpeg", ".tif", ".tiff"}


def _normal_key(value: str) -> str:
    return re.sub(r"[^a-z0-9]", "", str(value).lower())


def _finite(value: Any) -> float | None:
    try:
        result = float(str(value).strip().replace(",", "."))
        return result if math.isfinite(result) else None
    except (TypeError, ValueError):
        return None


def _xmp_value(xmp: str, name: str) -> str:
    match = re.search(rf'(?:[A-Za-z0-9_-]+:)?{re.escape(name)}="([^"]+)"', xmp, re.I)
    if match:
        return match.group(1)
    match = re.search(rf'<(?:[A-Za-z0-9_-]+:)?{re.escape(name)}>([^<]+)</', xmp, re.I)
    return match.group(1).strip() if match else ""


def _validate_pose(row: dict, path: Path, require_agl: bool = True) -> dict:
    required = ("GPSLatitude", "GPSLongitude", "RelativeAltitude",
                "GimbalYawDegree", "GimbalPitchDegree", "GimbalRollDegree")
    for key in required:
        if _finite(row.get(key)) is None:
            raise ValueError(f"{path.name}: missing or invalid {key}; add the correct metadata or explicit GUI fallback.")
        row[key] = float(row[key])
    if not (-80.0 <= row["GPSLatitude"] <= 84.0 and -180.0 <= row["GPSLongitude"] <= 180.0):
        raise ValueError(f"{path.name}: GPS coordinates are outside the supported UTM domain.")
    if require_agl and row["RelativeAltitude"] <= 1.0:
        raise ValueError(f"{path.name}: relative/AGL altitude must be greater than 1 m.")
    if row["GimbalPitchDegree"] > -85.0:
        raise ValueError(
            f"{path.name}: oblique frame pitch {row['GimbalPitchDegree']:.2f}°. "
            "This pipeline currently requires near-nadir thermal frames."
        )
    return row


def _base_row(path: Path, width: int, height: int, model: str,
              vendor: str, lat: float, lon: float, agl: float,
              yaw: float, pitch: float, roll: float) -> dict:
    return {
        "SourceFile": str(path).replace("\\", "/"),
        "FileName": path.name,
        "GPSLatitude": float(lat),
        "GPSLongitude": float(lon),
        "RelativeAltitude": float(agl),
        "GimbalYawDegree": float(yaw),
        "FlightYawDegree": float(yaw),
        "GimbalPitchDegree": float(pitch),
        "GimbalRollDegree": float(roll),
        "Model": str(model or "UNKNOWN"),
        "ModelRaw": str(model or "unknown"),
        "SensorVendor": vendor,
        "ImageWidth": int(width),
        "ImageHeight": int(height),
        "PoseMetadata": {},
    }


def _collect_tiff_tags(dataset) -> dict[str, str]:
    collected: dict[str, str] = {}
    namespaces = ["default", "IMAGE_STRUCTURE"]
    try:
        namespaces.extend(dataset.tag_namespaces())
    except Exception:
        pass
    for namespace in dict.fromkeys(namespaces):
        try:
            tags = dataset.tags() if namespace == "default" else dataset.tags(ns=namespace)
        except Exception:
            tags = {}
        for key, value in tags.items():
            collected[_normal_key(key)] = str(value).strip()
    try:
        for key, value in dataset.tags(1).items():
            collected[_normal_key(key)] = str(value).strip()
    except Exception:
        pass
    return collected


def _tag_float(tags: dict[str, str], *names: str) -> float | None:
    for name in names:
        value = tags.get(_normal_key(name))
        if value is not None:
            parsed = _finite(value)
            if parsed is not None:
                return parsed
    return None


def _tiff_pose(path: Path, altitude_fallback_m: float,
               fallback_yaw_deg: float, fallback_pitch_deg: float,
               fallback_roll_deg: float, require_agl: bool = True) -> dict:
    with rasterio.open(path) as ds:
        if ds.count < 1:
            raise ValueError(f"{path.name}: TIFF has no raster bands.")
        tags = _collect_tiff_tags(ds)
        width, height = ds.width, ds.height
        model = next((tags[k] for k in ("model", "cameramodel", "cameramake", "make") if tags.get(k)), "UNKNOWN")
        lat = _tag_float(tags, "GPSLatitude", "Latitude", "GpsLatitude")
        lon = _tag_float(tags, "GPSLongitude", "Longitude", "GpsLongitude")
        gps_tagged = lat is not None and lon is not None
        if lat is None or lon is None:
            if ds.crs and ds.transform:
                x, y = ds.transform * (width / 2.0, height / 2.0)
                try:
                    from pyproj import Transformer
                    transform = Transformer.from_crs(ds.crs, "EPSG:4326", always_xy=True)
                    lon, lat = transform.transform(x, y)
                except Exception as exc:
                    raise ValueError(f"{path.name}: TIFF has a geotransform but coordinate conversion failed: {exc}") from exc
            else:
                raise ValueError(f"{path.name}: TIFF has no GPS coordinates or geographic raster transform.")
        agl = _tag_float(tags, "RelativeAltitude", "RelativeAltitudeAGL", "AltitudeAGL", "FlightAltitudeAGL")
        agl_tagged = agl is not None
        if agl is None:
            agl = altitude_fallback_m if altitude_fallback_m > 0 else None
        if agl is None:
            if require_agl:
                raise ValueError(
                    f"{path.name}: TIFF has no relative/AGL altitude. Set 'Fallback Flight Altitude AGL' "
                    "only when the flight altitude is known."
                )
            agl = 0.0
        yaw = _tag_float(tags, "GimbalYawDegree", "FlightYawDegree", "Yaw", "GPSImgDirection")
        pitch = _tag_float(tags, "GimbalPitchDegree", "GimbalPitch", "Pitch")
        roll = _tag_float(tags, "GimbalRollDegree", "GimbalRoll", "Roll")
        row = _base_row(
            path, width, height, model, "TIFF", float(lat), float(lon), agl,
            yaw if yaw is not None else fallback_yaw_deg,
            pitch if pitch is not None else fallback_pitch_deg,
            roll if roll is not None else fallback_roll_deg,
        )
        row["PoseMetadata"] = {
            "gps_tags": gps_tagged, "relative_altitude_tag": agl_tagged,
            "yaw_tag": yaw is not None, "pitch_tag": pitch is not None, "roll_tag": roll is not None,
            "gps_from_geotransform": not gps_tagged,
        }
        row["TiffCount"] = int(ds.count)
    return _validate_pose(row, path, require_agl=require_agl)


def _flir_pose(path: Path, altitude_fallback_m: float,
               fallback_yaw_deg: float, fallback_pitch_deg: float,
               fallback_roll_deg: float, require_agl: bool = True) -> dict:
    try:
        import flyr
    except ImportError as exc:
        raise RuntimeError("FLIR JPEG support requires the 'flyr' package. Restart the Helio Map launcher to install it.") from exc
    thermogram = flyr.unpack(path)
    cm = thermogram.camera_metadata
    lat, lon = cm.gps_latitude, cm.gps_longitude
    if lat is None or lon is None:
        raise ValueError(f"{path.name}: FLIR JPEG has no GPS latitude/longitude metadata.")
    # GPS altitude is not AGL; never substitute it for flight height above the ground.
    agl = altitude_fallback_m if altitude_fallback_m > 0 else None
    if agl is None:
        if require_agl:
            raise ValueError(
                f"{path.name}: FLIR JPEG does not supply relative/AGL altitude. "
                "Set Fallback Flight Altitude AGL after confirming the flight height."
            )
        agl = 0.0
    yaw = cm.gps_image_direction
    yaw_tagged = yaw is not None
    if yaw is None:
        yaw = fallback_yaw_deg
    arr = np.asarray(thermogram.celsius)
    if arr.ndim != 2:
        raise ValueError(f"{path.name}: FLIR thermogram is not a single 2-D temperature plane.")
    row = _base_row(
        path, arr.shape[1], arr.shape[0], cm.model or "FLIR UNKNOWN", "FLIR",
        float(lat), float(lon), agl,
        float(yaw), fallback_pitch_deg, fallback_roll_deg,
    )
    row["CaptureDateTime"] = str(cm.date_time) if cm.date_time else ""
    row["GpsAltitudeAbsolute"] = cm.gps_altitude
    row["PoseMetadata"] = {
        "gps_tags": True, "relative_altitude_tag": False,
        "yaw_tag": yaw_tagged, "pitch_tag": False, "roll_tag": False,
        "gps_altitude_is_absolute_only": cm.gps_altitude is not None,
    }
    return _validate_pose(row, path, require_agl=require_agl)


def inspect_file_metadata(path: str | Path, *, sensor_vendor: str = "auto",
                          altitude_agl_fallback_m: float = 0.0,
                          fallback_yaw_deg: float = 0.0,
                          fallback_pitch_deg: float = -90.0,
                          fallback_roll_deg: float = 0.0,
                          require_agl: bool = True) -> dict:
    """Read camera/pose metadata without converting the image to a display raster."""
    path = Path(path)
    if path.suffix.lower() not in SUPPORTED_SUFFIXES:
        raise ValueError(f"Unsupported thermal image extension: {path.suffix}")
    vendor = str(sensor_vendor or "auto").lower()
    if path.suffix.lower() in (".tif", ".tiff") or vendor == "tiff":
        return _tiff_pose(path, altitude_agl_fallback_m, fallback_yaw_deg,
                          fallback_pitch_deg, fallback_roll_deg, require_agl)

    with path.open("rb") as stream:
        header = stream.read(1024 * 1024)
    xmp_match = re.search(rb"<x:xmpmeta.*?</x:xmpmeta>", header, re.DOTALL)
    is_dji_xmp = bool(xmp_match and (b"drone-dji:" in xmp_match.group(0) or b"drone-dji=" in xmp_match.group(0)))
    is_flir = b"FLIR\x00" in header

    if vendor == "dji" or (vendor == "auto" and is_dji_xmp):
        if not xmp_match:
            raise ValueError(f"{path.name}: selected DJI format but no XMP metadata block was found.")
        xmp = xmp_match.group(0).decode("utf-8", errors="replace")
        lat = _finite(_xmp_value(xmp, "GpsLatitude"))
        lon = _finite(_xmp_value(xmp, "GpsLongitude"))
        agl = _finite(_xmp_value(xmp, "RelativeAltitude"))
        agl_tagged = agl is not None
        if agl is None:
            agl = altitude_agl_fallback_m if altitude_agl_fallback_m > 0 else None
        yaw = _finite(_xmp_value(xmp, "GimbalYawDegree")) or _finite(_xmp_value(xmp, "FlightYawDegree"))
        yaw_tagged = yaw is not None
        pitch = _finite(_xmp_value(xmp, "GimbalPitchDegree"))
        roll = _finite(_xmp_value(xmp, "GimbalRollDegree"))
        pitch_tagged, roll_tagged = pitch is not None, roll is not None
        model = (_xmp_value(xmp, "Model") or _xmp_value(xmp, "CameraModel") or
                 _xmp_value(xmp, "ModelName") or "UNKNOWN")
        width = _finite(_xmp_value(xmp, "ImageWidth"))
        height = _finite(_xmp_value(xmp, "ImageHeight"))
        if lat is None or lon is None or (agl is None and require_agl):
            missing = [name for name, val in (("GPS latitude", lat), ("GPS longitude", lon), ("relative altitude", agl)) if val is None]
            raise ValueError(f"{path.name}: DJI XMP missing {', '.join(missing)}.")
        if agl is None:
            agl = 0.0
        try:
            from PIL import Image
            with Image.open(path) as im:
                image_size = im.size
        except Exception:
            image_size = (0, 0)
        row = _base_row(
            path, int(width or image_size[0]), int(height or image_size[1]), model, "DJI",
            lat, lon, agl, yaw if yaw is not None else fallback_yaw_deg,
            pitch if pitch is not None else fallback_pitch_deg,
            roll if roll is not None else fallback_roll_deg,
        )
        row["PoseMetadata"] = {
            "gps_tags": lat is not None and lon is not None,
            "relative_altitude_tag": agl_tagged,
            "yaw_tag": yaw_tagged, "pitch_tag": pitch_tagged, "roll_tag": roll_tagged,
        }
        return _validate_pose(row, path, require_agl=require_agl)

    if vendor == "flir" or (vendor == "auto" and is_flir):
        return _flir_pose(path, altitude_agl_fallback_m, fallback_yaw_deg,
                          fallback_pitch_deg, fallback_roll_deg, require_agl)

    # Last chance for a FLIR JPEG from a camera that omits the FLIR APP1 magic marker.
    if vendor == "auto":
        try:
            return _flir_pose(path, altitude_agl_fallback_m, fallback_yaw_deg,
                              fallback_pitch_deg, fallback_roll_deg, require_agl)
        except Exception as exc:
            raise ValueError(
                f"{path.name}: neither DJI XMP nor a readable FLIR thermogram was found. "
                f"FLIR inspection: {type(exc).__name__}: {exc}"
            ) from exc
    raise ValueError(f"{path.name}: unsupported sensor vendor '{vendor}'.")


def _planck_to_celsius(raw: np.ndarray, tags: dict[str, str], *,
                       emissivity: float, reflected_temp_c: float,
                       humidity_pct: float, distance_m: float) -> np.ndarray:
    """FLIR Planck radiometry plus atmospheric/reflected-radiance correction."""
    names = {
        "R1": ("PlanckR1", "R1"), "R2": ("PlanckR2", "R2"),
        "B": ("PlanckB", "B"), "F": ("PlanckF", "F"), "O": ("PlanckO", "O"),
    }
    p = {key: _tag_float(tags, *aliases) for key, aliases in names.items()}
    missing = [key for key, value in p.items() if value is None]
    if missing:
        raise ValueError(f"TIFF raw counts lack FLIR Planck tags: {', '.join(missing)}.")
    if not 0 < emissivity <= 1 or not 0 <= humidity_pct <= 100 or distance_m <= 0:
        raise ValueError("Invalid emissivity, humidity, or distance for Planck temperature conversion.")

    r1, r2, b, f, o = (float(p[k]) for k in ("R1", "R2", "B", "F", "O"))
    atm_temp_c = reflected_temp_c
    window_temp_c = reflected_temp_c
    window_transmission = 1.0
    # Empirical FLIR atmospheric model used by established Planck thermography implementations.
    ata1, ata2, atb1, atb2, atx = 0.006569, 0.01262, -0.002276, -0.00667, 1.9
    h2o = (humidity_pct / 100.0) * math.exp(
        1.5587 + 0.06939 * atm_temp_c - 0.00027816 * atm_temp_c ** 2 + 0.00000068455 * atm_temp_c ** 3
    )
    root_d = math.sqrt(distance_m / 2.0)
    tau = atx * math.exp(-root_d * (ata1 + atb1 * math.sqrt(h2o))) + (1 - atx) * math.exp(
        -root_d * (ata2 + atb2 * math.sqrt(h2o))
    )

    def radiance(temp_c: float) -> float:
        denom = math.expm1(b / (temp_c + 273.15)) + (1.0 - f)
        return r1 / (r2 * denom) - o

    raw = raw.astype(np.float64, copy=False)
    refl = radiance(reflected_temp_c)
    atm = radiance(atm_temp_c)
    wind = radiance(window_temp_c)
    corrected = (
        raw / (emissivity * tau * window_transmission)
        - ((1.0 - emissivity) / emissivity) * refl
        - ((1.0 - tau) / (emissivity * tau)) * atm
    )
    if window_transmission < 1.0:
        corrected -= ((1.0 - window_transmission) / (emissivity * tau * window_transmission)) * wind
    value = r1 / (r2 * (corrected + o)) + f
    valid = np.isfinite(value) & (value > 1.0)
    out = np.full(raw.shape, np.nan, dtype=np.float32)
    out[valid] = (b / np.log(value[valid]) - 273.15).astype(np.float32)
    if not np.isfinite(out).any():
        raise ValueError("Planck conversion produced no finite Celsius pixels.")
    return out


def _tiff_unit(tags: dict[str, str], requested: str) -> str:
    if requested in ("celsius", "kelvin", "raw"):
        return requested
    if _tag_float(tags, "PlanckR1", "PlanckR2") is not None and all(_tag_float(tags, k) is not None for k in ("PlanckR1", "PlanckR2", "PlanckB", "PlanckF", "PlanckO")):
        return "raw"
    value = next((tags[k] for k in ("temperatureunit", "unit", "units", "unittype", "band1unit") if tags.get(k)), "")
    norm = _normal_key(value)
    if any(term in norm for term in ("celsius", "degreec", "degc", "celcius")):
        return "celsius"
    if "kelvin" in norm or norm in ("k", "degk"):
        return "kelvin"
    if "raw" in norm or "count" in norm or "digitalnumber" in norm:
        return "raw"
    raise ValueError(
        "TIFF does not declare temperature units. Set TIFF Temperature Units explicitly, "
        "and provide TIFF Scale/Offset if the TIFF contains calibrated linear counts."
    )


def decode_tiff(path: str | Path, *, unit: str = "auto", scale: float = 1.0,
                offset: float = 0.0, emissivity: float = 0.95,
                reflected_temp_c: float = 25.0, humidity_pct: float = 50.0,
                distance_m: float = 25.0) -> np.ndarray:
    path = Path(path)
    with rasterio.open(path) as ds:
        if ds.count != 1:
            raise ValueError(
                f"{path.name}: multi-band TIFF has {ds.count} bands. "
                "Select/export the radiometric measurement band as a single-band TIFF."
            )
        raw = ds.read(1, masked=False).astype(np.float32)
        # Respect both the GDAL mask and the declared TIFF nodata value. A finite
        # nodata sentinel (for example 65535) is not a temperature measurement.
        valid_mask = ds.read_masks(1) > 0
        nodata_value = ds.nodata
        if nodata_value is not None:
            try:
                nodata_number = float(nodata_value)
                if math.isnan(nodata_number):
                    valid_mask &= ~np.isnan(raw)
                else:
                    valid_mask &= raw != np.float32(nodata_number)
            except (TypeError, ValueError, OverflowError):
                pass
        tags = _collect_tiff_tags(ds)
        band_unit = (ds.units[0] or "") if ds.units else ""
        if band_unit:
            tags.setdefault("unit", str(band_unit))
        file_scale = float(ds.scales[0]) if ds.scales else 1.0
        file_offset = float(ds.offsets[0]) if ds.offsets else 0.0
    if raw.ndim != 2 or raw.size == 0:
        raise ValueError(f"{path.name}: TIFF measurement band is empty or not 2-D.")
    valid = np.isfinite(raw) & valid_mask
    if not valid.any():
        raise ValueError(f"{path.name}: TIFF measurement band has no valid pixels after nodata masking.")
    raw = raw.copy()
    raw[~valid] = np.nan
    selected = _tiff_unit(tags, unit)
    # File scale/offset metadata takes precedence in automatic mode; explicit
    # GUI values override it in non-auto unit modes.
    applied_scale = file_scale if unit == "auto" else float(scale)
    applied_offset = file_offset if unit == "auto" else float(offset)
    if selected == "raw" and any(_tag_float(tags, name) is not None for name in ("PlanckR1", "PlanckR2")):
        temp = _planck_to_celsius(
            raw, tags, emissivity=emissivity, reflected_temp_c=reflected_temp_c,
            humidity_pct=humidity_pct, distance_m=distance_m,
        )
    elif selected == "raw":
        temp = raw * applied_scale + applied_offset
        finite_values = temp[np.isfinite(temp)]
        if finite_values.size and (float(np.nanpercentile(finite_values, 1)) < -150 or float(np.nanpercentile(finite_values, 99)) > 1000):
            raise ValueError(
                f"{path.name}: raw TIFF counts with scale={applied_scale:g}, offset={applied_offset:g} "
                "do not produce plausible °C values. Set correct calibration values or provide Planck metadata."
            )
    else:
        temp = raw * applied_scale + applied_offset
        if selected == "kelvin":
            temp = temp - 273.15
    temp = np.asarray(temp, dtype=np.float32)
    temp[~valid] = np.nan
    if not np.isfinite(temp).any():
        raise ValueError(f"{path.name}: TIFF conversion produced no finite Celsius values.")
    return temp


def decode_flir_jpeg(path: str | Path, *, emissivity: float = 0.95,
                     reflected_temp_c: float = 25.0, humidity_pct: float = 50.0,
                     distance_m: float = 25.0) -> np.ndarray:
    try:
        import flyr
    except ImportError as exc:
        raise RuntimeError("FLIR JPEG support requires 'flyr'; relaunch Helio Map to install it.") from exc
    thermogram = flyr.unpack(Path(path))
    # Flyr reads the camera's embedded Planck coefficients and radiometric data.
    # Apply environmental parameters only when the installed Flyr API exposes
    # the documented adjustable metadata interface.
    if hasattr(thermogram, "adjust_metadata"):
        try:
            thermogram = thermogram.adjust_metadata(
                emissivity=float(emissivity),
                object_distance=float(distance_m),
                relative_humidity=float(humidity_pct),
                reflected_apparent_temperature=float(reflected_temp_c),
                atmospheric_temperature=float(reflected_temp_c),
            )
        except TypeError:
            # Older Flyr releases may expose fewer adjustment keyword arguments;
            # still use the correctly embedded camera-specific Kelvin conversion.
            thermogram = thermogram.adjust_metadata(emissivity=float(emissivity))
    temp = np.asarray(thermogram.celsius, dtype=np.float32)
    if temp.ndim != 2 or not np.isfinite(temp).any():
        raise ValueError(f"{Path(path).name}: Flyr did not produce a valid 2-D Celsius thermogram.")
    return temp


def write_float32_cache(array: np.ndarray, target: str | Path) -> tuple[Path, int, int]:
    array = np.asarray(array, dtype="<f4")
    if array.ndim != 2 or not np.isfinite(array).any():
        raise ValueError("Decoded temperature cache must contain at least one finite pixel in a 2-D float32 array.")
    # The cache uses the pipeline's explicit nodata sentinel. Convert NaN and
    # both infinities identically; numpy.nan_to_num otherwise turns infinities
    # into huge finite values that would look like valid temperatures.
    safe_array = np.where(np.isfinite(array), array, np.float32(-9999.0)).astype("<f4", copy=False)
    path = Path(target)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = path.with_suffix(path.suffix + ".tmp")
    with temp_path.open("wb") as stream:
        stream.write(safe_array.tobytes(order="C"))
        stream.flush()
    temp_path.replace(path)
    return path, array.shape[1], array.shape[0]
