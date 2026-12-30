"""Option A COG packager and independent validator using GDAL 3.9.1.

Automatically locates pyproj's bundled proj.db to avoid Phase 0A's
`Cannot find proj.db` warning before invoking `gdal_translate -of COG`.
Supports optional georeferencing (`--georef grid_georef.json`).
"""

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path


def resolve_proj_env() -> dict:
    env = os.environ.copy()
    try:
        import pyproj
        proj_dir = pyproj.datadir.get_data_dir()
        env["PROJ_DATA"] = proj_dir
        env["PROJ_LIB"] = proj_dir
    except Exception:
        pass
    return env


def package_and_validate(src_tif: str, dst_cog: str, georef_json: str | None = None) -> dict:
    env = resolve_proj_env()
    src = Path(src_tif)
    dst = Path(dst_cog)
    dst.parent.mkdir(parents=True, exist_ok=True)

    cmd = ["gdal_translate", "-q", "-of", "COG"]
    if georef_json and Path(georef_json).exists():
        g = json.loads(Path(georef_json).read_text(encoding="utf-8"))
        cmd += [
            "-a_srs", f"EPSG:{g['epsg']}",
            "-a_ullr",
            str(g["origin_easting"]),
            str(g["origin_northing"]),
            str(g["max_easting"]),
            str(g["min_northing"]),
            "-a_nodata", str(g["nodata"]),
        ]
    cmd += [
        "-co", "COMPRESS=ZSTD",
        "-co", "BLOCKSIZE=256",
        "-co", "OVERVIEW_RESAMPLING=NEAREST",
        str(src),
        str(dst),
    ]
    subprocess.run(cmd, check=True, env=env)

    info_raw = subprocess.check_output(
        ["gdalinfo", "-json", str(dst)],
        env=env,
        text=True,
    )
    info = json.loads(info_raw)
    img_struct = info.get("metadata", {}).get("IMAGE_STRUCTURE", {})
    band0 = info.get("bands", [{}])[0]
    return {
        "path": str(dst),
        "layout": img_struct.get("LAYOUT"),
        "compression": img_struct.get("COMPRESSION"),
        "size": info.get("size"),
        "nodata": band0.get("noDataValue"),
        "overviews": len(band0.get("overviews", [])),
        "cog_valid": img_struct.get("LAYOUT") == "COG",
    }


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("src_tif")
    p.add_argument("dst_cog")
    p.add_argument("--georef", default=None)
    args = p.parse_args()
    result = package_and_validate(args.src_tif, args.dst_cog, args.georef)
    print(json.dumps(result, indent=2))
    sys.exit(0 if result["cog_valid"] else 1)
