"""Geometry-based solar glare / reflection evidence sidecar (v17.3 Stage 4).

Outputs JSON evidence ONLY (probability + contamination class) — never paints
temperatures out. When labeled data + tracker orientation are unavailable, returns
an explicit honest flag (`ml_model_status: "disabled_no_labeled_data"`).
"""

import argparse
import json
import math


def estimate_sun_elevation_azimuth(lat_deg: float, lon_deg: float, day_of_year: int, utc_hour: float) -> tuple[float, float]:
    gamma = 2.0 * math.pi / 365.0 * (day_of_year - 1 + (utc_hour - 12.0) / 24.0)
    eqtime = 229.18 * (0.000075 + 0.001868 * math.cos(gamma) - 0.032077 * math.sin(gamma) - 0.014615 * math.cos(2 * gamma) - 0.040849 * math.sin(2 * gamma))
    decl = 0.006918 - 0.399912 * math.cos(gamma) + 0.070257 * math.sin(gamma) - 0.006758 * math.cos(2 * gamma) + 0.000907 * math.sin(2 * gamma) - 0.002697 * math.cos(3 * gamma) + 0.00148 * math.sin(3 * gamma)
    tst = (utc_hour * 60.0 + eqtime + 4.0 * lon_deg) % 1440.0
    ha = math.radians(tst / 4.0 - 180.0)
    lat = math.radians(lat_deg)
    cos_z = max(-1.0, min(1.0, math.sin(lat) * math.sin(decl) + math.cos(lat) * math.cos(decl) * math.cos(ha)))
    zen = math.acos(cos_z)
    elev = 90.0 - math.degrees(zen)
    cos_az = max(-1.0, min(1.0, (math.sin(decl) - math.sin(lat) * cos_z) / (max(math.cos(lat), 1e-6) * max(math.sin(zen), 1e-6))))
    az = math.degrees(math.acos(cos_az))
    if ha > 0:
        az = 360.0 - az
    return elev, az


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--lat", type=float, required=True)
    p.add_argument("--lon", type=float, required=True)
    p.add_argument("--day-of-year", type=int, required=True)
    p.add_argument("--utc-hour", type=float, required=True)
    p.add_argument("--panel-tilt-deg", type=float, default=0.0)
    p.add_argument("--panel-azimuth-deg", type=float, default=180.0)
    args = p.parse_args()

    elev, az = estimate_sun_elevation_azimuth(args.lat, args.lon, args.day_of_year, args.utc_hour)
    # Specular reflection check for nadir camera ray [0, 0, 1] against tilted panel normal
    tilt = math.radians(args.panel_tilt_deg)
    paz = math.radians(args.panel_azimuth_deg)
    nx = math.sin(tilt) * math.sin(paz)
    ny = math.sin(tilt) * math.cos(paz)
    nz = math.cos(tilt)
    # Reflect incoming nadir vector (0,0,-1) -> R = d - 2(d.n)n
    dot_dn = -nz
    rx, ry, rz = -2.0 * dot_dn * nx, -2.0 * dot_dn * ny, -1.0 - 2.0 * dot_dn * nz
    se = math.radians(elev)
    sa = math.radians(az)
    sx, sy, sz = math.cos(se) * math.sin(sa), math.cos(se) * math.cos(sa), math.sin(se)
    r_dot_s = max(-1.0, min(1.0, rx * sx + ry * sy + rz * sz))
    glare_prob = 0.0 if elev <= 0.0 else max(0.0, min(1.0, (r_dot_s - 0.90) / 0.10))

    print(json.dumps({
        "sun_elevation_deg": round(elev, 2),
        "sun_azimuth_deg": round(az, 2),
        "reflected_dot_sun": round(r_dot_s, 4),
        "solar_glare_probability": round(glare_prob, 4),
        "class": "SolarGlare" if glare_prob > 0.5 else "Clean",
        "ml_model_status": "disabled_no_labeled_data",
    }, indent=2))


if __name__ == "__main__":
    main()
