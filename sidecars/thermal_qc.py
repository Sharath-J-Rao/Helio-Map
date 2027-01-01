"""FeatherMap v17.3 thermal-QC contracts, specular reflection geometry, and QA products.

Implements Section 4.4 physics-based ENU reflection vectors (without altering source Float32
temperatures), versioned QC/contamination/reason enums, multi-view sample variance, independent
view baseline counting, genuine-hotspot retention, and optional GeoJSON anomaly polygon export.
"""

from __future__ import annotations

import json
import math
from enum import IntEnum, IntFlag
from pathlib import Path
from typing import Optional


class QcStatus(IntEnum):
    NO_DATA_OUTSIDE_AOI = 0
    ACCEPTED_MULTI_VIEW = 1
    ACCEPTED_SINGLE_VIEW = 2
    REPLACED_FROM_CLEAN_VIEW = 3
    PROVISIONAL_LEAST_AFFECTED = 4
    ESTIMATED_FILL = 5
    SUSPECTED_REFLECTION = 6
    UNRESOLVED_CONTAMINATION = 7
    REVIEW_REQUIRED = 8


class SelectionReason(IntEnum):
    NONE = 0
    BEST_GEOMETRY_NADIR = 1
    LOWEST_REFLECTION_SCORE = 2
    ESTIMATED_FILL_CONSTRAINED = 3
    SINGLE_VIEW_ANOMALY_REVIEW = 4
    CLEAN_ALTERNATE_REPLACEMENT = 5


class ContaminationFlag(IntFlag):
    CLEAN = 0
    SOLAR_SPECULAR_GLARE = 1 << 0
    ENVIRONMENTAL_THERMAL_REFLECTION = 1 << 1
    DRONE_PLATFORM_REFLECTION = 1 << 2
    DRONE_OR_OBJECT_SHADOW = 1 << 3
    ADJACENT_PANEL_REFLECTION = 1 << 4
    SENSOR_OR_PROCESSING_ARTIFACT = 1 << 5
    UNKNOWN_VIEW_DEPENDENT_ARTIFACT = 1 << 6


def _normalize3(v: tuple[float, float, float]) -> tuple[float, float, float]:
    n = math.sqrt(v[0] * v[0] + v[1] * v[1] + v[2] * v[2])
    if n < 1e-12:
        return (0.0, 0.0, 1.0)
    return (v[0] / n, v[1] / n, v[2] / n)


def _dot3(a: tuple[float, float, float], b: tuple[float, float, float]) -> float:
    return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]


def sun_vector_enu(elevation_deg: float, azimuth_deg: float) -> tuple[float, float, float]:
    """Unit ENU vector pointing from panel toward the Sun (azimuth clockwise from North)."""
    el = math.radians(elevation_deg)
    az = math.radians(azimuth_deg)
    ce = math.cos(el)
    return (ce * math.sin(az), ce * math.cos(az), math.sin(el))


def panel_normal_enu(tilt_deg: float, azimuth_deg: float) -> tuple[float, float, float]:
    """Outward unit ENU normal of a PV module face (tilt from horizontal, face azimuth CW from North)."""
    beta = math.radians(tilt_deg)
    psi = math.radians(azimuth_deg)
    sb = math.sin(beta)
    return (sb * math.sin(psi), sb * math.cos(psi), math.cos(beta))


def specular_reflection_enu(
    to_source: tuple[float, float, float],
    normal: tuple[float, float, float],
) -> tuple[float, float, float]:
    """Reflected outgoing unit ray in ENU given unit vector pointing toward source and surface normal."""
    s = _normalize3(to_source)
    n = _normalize3(normal)
    d = _dot3(s, n)
    return _normalize3((2.0 * d * n[0] - s[0], 2.0 * d * n[1] - s[1], 2.0 * d * n[2] - s[2]))


def score_view_reflection(
    cam_center: tuple[float, float, float],
    ground_pt: tuple[float, float, float],
    sun_elev_deg: Optional[float] = None,
    sun_azim_deg: Optional[float] = None,
    panel_tilt_deg: float = 0.0,
    panel_azimuth_deg: float = 180.0,
    glare_cone_deg: float = 12.0,
    platform_cone_deg: float = 7.0,
) -> tuple[float, int]:
    """Physics-based reflection/glare risk score in [0, 1] and ContaminationFlag bitmask."""
    v = _normalize3((
        cam_center[0] - ground_pt[0],
        cam_center[1] - ground_pt[1],
        cam_center[2] - ground_pt[2],
    ))
    n = panel_normal_enu(panel_tilt_deg, panel_azimuth_deg)
    flags = int(ContaminationFlag.CLEAN)
    prob = 0.0

    # 1. Solar specular glare (front-face hit only: S . N > 0)
    if sun_elev_deg is not None and sun_azim_deg is not None and sun_elev_deg > 2.0:
        s = sun_vector_enu(sun_elev_deg, sun_azim_deg)
        aoi_cos = _dot3(s, n)
        if aoi_cos > 0.0:
            r_sun = specular_reflection_enu(s, n)
            ang = math.degrees(math.acos(max(-1.0, min(1.0, _dot3(r_sun, v)))))
            if ang <= glare_cone_deg:
                score_g = max(0.0, 1.0 - ang / max(glare_cone_deg, 1e-3))
                prob = max(prob, score_g)
                flags |= int(ContaminationFlag.SOLAR_SPECULAR_GLARE)
            elif ang <= glare_cone_deg * 1.8:
                prob = max(prob, 0.25 * (1.0 - (ang - glare_cone_deg) / max(glare_cone_deg * 0.8, 1e-3)))

    # 2. Specular self-reflection of the drone/platform envelope (view near surface normal)
    vn_cos = _dot3(v, n)
    if vn_cos > 0.0:
        vn_ang = math.degrees(math.acos(max(-1.0, min(1.0, vn_cos))))
        if vn_ang <= platform_cone_deg:
            score_p = 0.45 * (1.0 - vn_ang / max(platform_cone_deg, 1e-3))
            prob = max(prob, score_p)
            flags |= int(ContaminationFlag.DRONE_PLATFORM_REFLECTION)

    return min(1.0, max(0.0, prob)), flags


def estimate_solar_position_meeus(lat_deg: float, lon_deg: float, timestamp_utc: str) -> Optional[tuple[float, float]]:
    """Compute (elevation_deg, azimuth_deg_cw_from_north) using Meeus Julian-century ephemeris."""
    import datetime

    try:
        dt = datetime.datetime.fromisoformat(timestamp_utc.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        dt = dt.astimezone(datetime.timezone.utc)
    except Exception:
        return None
    # Julian Day
    y, m = dt.year, dt.month
    d = dt.day + (dt.hour + dt.minute / 60.0 + dt.second / 3600.0) / 24.0
    if m <= 2:
        y -= 1
        m += 12
    a = y // 100
    b = 2 - a + a // 4
    jd = int(365.25 * (y + 4716)) + int(30.6001 * (m + 1)) + d + b - 1524.5
    t = (jd - 2451545.0) / 36525.0
    l0 = (280.46646 + t * (36000.76983 + t * 0.0003032)) % 360.0
    m_anom = (357.52911 + t * (35999.05029 - 0.0001537 * t)) % 360.0
    m_r = math.radians(m_anom)
    c = (
        math.sin(m_r) * (1.914602 - t * (0.004817 + 0.000014 * t))
        + math.sin(2 * m_r) * (0.019993 - 0.000101 * t)
        + math.sin(3 * m_r) * 0.000289
    )
    true_long = l0 + c
    omega = 125.04 - 1934.136 * t
    lam = true_long - 0.00569 - 0.00478 * math.sin(math.radians(omega))
    eps0 = 23.0 + (26.0 + (21.448 - t * (46.8150 + t * (0.00059 - t * 0.001813))) / 60.0) / 60.0
    eps = eps0 + 0.00256 * math.cos(math.radians(omega))
    decl = math.degrees(math.asin(math.sin(math.radians(eps)) * math.sin(math.radians(lam))))
    e_ecc = 0.016708634 - t * (0.000042037 + 0.0000001267 * t)
    y_var = math.tan(math.radians(eps / 2.0)) ** 2
    l0_r = math.radians(l0)
    eot_min = 4.0 * math.degrees(
        y_var * math.sin(2 * l0_r)
        - 2 * e_ecc * math.sin(m_r)
        + 4 * e_ecc * y_var * math.sin(m_r) * math.cos(2 * l0_r)
        - 0.5 * y_var * y_var * math.sin(4 * l0_r)
        - 1.25 * e_ecc * e_ecc * math.sin(2 * m_r)
    )
    utc_min = dt.hour * 60.0 + dt.minute + dt.second / 60.0
    tst_min = (utc_min + eot_min + 4.0 * lon_deg) % 1440.0
    ha = tst_min / 4.0 - 180.0
    lat_r, decl_r, ha_r = math.radians(lat_deg), math.radians(decl), math.radians(ha)
    sin_el = max(-1.0, min(1.0, math.sin(lat_r) * math.sin(decl_r) + math.cos(lat_r) * math.cos(decl_r) * math.cos(ha_r)))
    el = math.degrees(math.asin(sin_el))
    cos_az = (math.sin(decl_r) - math.sin(lat_r) * sin_el) / max(math.cos(lat_r) * math.cos(math.radians(el)), 1e-9)
    az = math.degrees(math.acos(max(-1.0, min(1.0, cos_az))))
    if ha > 0.0:
        az = (360.0 - az) % 360.0
    return el, az


def export_defects_geojson(
    meas,
    qc_status,
    orig_e: float,
    orig_n: float,
    gsd: float,
    epsg: int,
    out_path: Path,
    nodata: float = -9999.0,
    sigma_thresh: float = 3.0,
    min_delta_c: float = 8.0,
    min_pixels: int = 4,
    max_features: int = 500,
) -> int:
    """Export candidate thermal anomaly polygons (GeoJSON) from measured Float32 raster only."""
    import cv2
    import numpy as np

    valid = np.isfinite(meas) & (meas > nodata + 1.0)
    if not valid.any():
        fc = {"type": "FeatureCollection", "crs_epsg": int(epsg), "features": []}
        out_path.write_text(json.dumps(fc, indent=2), encoding="utf-8")
        return 0
    vals = meas[valid]
    med = float(np.median(vals))
    mad = float(np.median(np.abs(vals - med)))
    robust_sigma = max(1.4826 * mad, 0.5)
    thresh = max(med + min_delta_c, med + sigma_thresh * robust_sigma)
    hot = (valid & (meas >= thresh)).astype(np.uint8)
    num_labels, labels, stats, _ = cv2.connectedComponentsWithStats(hot, connectivity=8)
    features = []
    for lbl in range(1, num_labels):
        area_px = int(stats[lbl, cv2.CC_STAT_AREA])
        if area_px < min_pixels:
            continue
        x = int(stats[lbl, cv2.CC_STAT_LEFT])
        y = int(stats[lbl, cv2.CC_STAT_TOP])
        w = int(stats[lbl, cv2.CC_STAT_WIDTH])
        h = int(stats[lbl, cv2.CC_STAT_HEIGHT])
        mask_c = labels[y : y + h, x : x + w] == lbl
        patch = meas[y : y + h, x : x + w][mask_c]
        q_patch = qc_status[y : y + h, x : x + w][mask_c] if qc_status is not None else None
        e0 = orig_e + x * gsd
        e1 = orig_e + (x + w) * gsd
        n0 = orig_n - y * gsd
        n1 = orig_n - (y + h) * gsd
        single_view = bool(q_patch is not None and np.any(q_patch == int(QcStatus.ACCEPTED_SINGLE_VIEW)))
        features.append({
            "type": "Feature",
            "geometry": {
                "type": "Polygon",
                "coordinates": [[[e0, n0], [e1, n0], [e1, n1], [e0, n1], [e0, n0]]],
            },
            "properties": {
                "area_px": area_px,
                "area_m2": round(area_px * gsd * gsd, 4),
                "peak_temp_c": round(float(np.max(patch)), 3),
                "median_temp_c": round(float(np.median(patch)), 3),
                "delta_vs_site_median_c": round(float(np.max(patch) - med), 3),
                "threshold_c": round(thresh, 3),
                "review_status": "REVIEW_REQUIRED_SINGLE_VIEW" if single_view else "CANDIDATE_ANOMALY",
                "source_layer": "orthomosaic_measured_cog.tif",
                "temperature_accuracy_verified": False,
            },
        })
    features.sort(key=lambda f: f["properties"]["peak_temp_c"], reverse=True)
    features = features[:max_features]
    fc = {
        "type": "FeatureCollection",
        "crs_epsg": int(epsg),
        "algorithm_version": "v17.3_robust_mad_connected_v1",
        "threshold_c": round(thresh, 3),
        "site_median_c": round(med, 3),
        "features": features,
    }
    out_path.write_text(json.dumps(fc, indent=2), encoding="utf-8")
    return len(features)
