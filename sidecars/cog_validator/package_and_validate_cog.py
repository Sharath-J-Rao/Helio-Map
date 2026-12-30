"""Option A COG packager and independent validator using GDAL 3.9.1.

Automatically locates pyproj's bundled proj.db to avoid Phase 0A's
`Cannot find proj.db` warning before invoking `gdal_translate -of COG`.
"""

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


def package_and_validate(src_tif: str, dst_cog: str) -> dict:
    env = resolve_proj_env()
    src = Path(src_tif)
    dst = Path(dst_cog)
    dst.parent.mkdir(parents=True, exist_ok=True)

    subprocess.run(
        [
            "gdal_translate",
            "-q",
            "-of", "COG",
            "-co", "COMPRESS=ZSTD",
            "-co", "BLOCKSIZE=256",
            "-co", "OVERVIEW_RESAMPLING=NEAREST",
            str(src),
            str(dst),
        ],
        check=True,
        env=env,
    )

    info_raw = subprocess.check_output(
        ["gdalinfo", "-json", str(dst)],
        env=env,
        text=True,
    )
    info = json.loads(info_raw)
    img_struct = info.get("metadata", {}).get("IMAGE_STRUCTURE", {})
    band0 = info.get("bands", [{}])[0]
    report = {
        "path": str(dst),
        "layout": img_struct.get("LAYOUT"),
        "compression": img_struct.get("COMPRESSION"),
        "nodata": band0.get("noDataValue"),
        "overviews": len(band0.get("overviews", [])),
        "cog_valid": img_struct.get("LAYOUT") == "COG",
    }
    return report


if __name__ == "__main__":
    if len(sys.argv) != 3:
        print("Usage: package_and_validate_cog.py <input.tif> <output_cog.tif>")
        sys.exit(2)
    result = package_and_validate(sys.argv[1], sys.argv[2])
    print(json.dumps(result, indent=2))
    sys.exit(0 if result["cog_valid"] else 1)
