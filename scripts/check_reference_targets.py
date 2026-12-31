"""Compares an orthomosaic temperature GeoTIFF against calibrated ground reference targets.

CSV columns required: `name,lat,lon,known_temp_c`
Outputs honest Bias, MAE, and RMSE (°C).
"""

import argparse
import csv
import json
import math
from pathlib import Path

import rasterio
from pyproj import Transformer


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("cog_tif", help="Path to orthomosaic_measured_cog.tif")
    p.add_argument("targets_csv", help="CSV with name,lat,lon,known_temp_c")
    args = p.parse_args()

    tif = Path(args.cog_tif)
    rows = list(csv.DictReader(open(args.targets_csv, encoding="utf-8-sig")))
    if not rows:
        raise SystemExit("No targets found in CSV.")

    with rasterio.open(tif) as ds:
        tf = Transformer.from_crs("EPSG:4326", ds.crs, always_xy=True)
        nodata = ds.nodata
        results = []
        errs = []
        for r in rows:
            e, n = tf.transform(float(r["lon"]), float(r["lat"]))
            row_i, col_i = ds.index(e, n)
            if row_i < 0 or col_i < 0 or row_i >= ds.height or col_i >= ds.width:
                results.append({"name": r["name"], "status": "OUT_OF_BOUNDS"})
                continue
            val = float(ds.read(1, window=((row_i, row_i + 1), (col_i, col_i + 1)))[0, 0])
            if not math.isfinite(val) or (nodata is not None and abs(val - nodata) < 1e-3):
                results.append({"name": r["name"], "status": "NODATA"})
                continue
            known = float(r["known_temp_c"])
            err = val - known
            errs.append(err)
            results.append({"name": r["name"], "measured_c": round(val, 3), "known_c": round(known, 3), "error_c": round(err, 3)})

    summary = {"targets": results, "evaluated": len(errs)}
    if errs:
        summary["bias_c"] = round(sum(errs) / len(errs), 3)
        summary["mae_c"] = round(sum(abs(e) for e in errs) / len(errs), 3)
        summary["rmse_c"] = round(math.sqrt(sum(e * e for e in errs) / len(errs)), 3)
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
