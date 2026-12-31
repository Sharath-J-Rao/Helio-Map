"""Extract DJI XMP + EXIF metadata from M17 thermal JPEGs into Helio Map CSV format.

Pure Python (no exiftool DLL dependency) — parses `x:xmpmeta` XML directly and
separates clean nadir frames from oblique/transit frames.
"""

import csv
import re
import time
from pathlib import Path

from pyproj import Transformer


def get_xmp_value(xmp: str, tag: str) -> str:
    m = re.search(rf'{tag}="([^"]+)"', xmp)
    return m.group(1) if m else ""


def parse_jpeg_size(data: bytes) -> tuple[int, int]:
    # Find SOF0/SOF2 marker
    i = 2
    n = len(data)
    while i < n - 8:
        if data[i] != 0xFF:
            break
        marker = data[i + 1]
        if marker in (0xC0, 0xC1, 0xC2):
            h = (data[i + 5] << 8) | data[i + 6]
            w = (data[i + 7] << 8) | data[i + 8]
            return w, h
        if marker in (0xD8, 0xD9):
            i += 2
            continue
        length = (data[i + 2] << 8) | data[i + 3]
        i += 2 + length
    return 0, 0


def main() -> None:
    t0 = time.time()
    src_dir = Path(r"d:\Python_Projects\Orthomosaic generation\Data\M17\PTCYNp9nn1")
    out_csv = Path(r"d:\Python_Projects\Orthomosaic generation\Helio Map\files\cache\m17_metadata.csv")
    out_csv.parent.mkdir(parents=True, exist_ok=True)

    files = sorted(src_dir.glob("*_T.JPG"))
    print(f"Found {len(files)} *_T.JPG files in {src_dir}")

    rows = []
    models = set()
    sizes = set()
    nadir = 0
    oblique = 0

    for fp in files:
        # XMP & SOF sit inside the first 128 KB of DJI R-JPEGs
        head = fp.read_bytes()[:131072]
        m = re.search(rb"<x:xmpmeta.*?</x:xmpmeta>", head, re.DOTALL)
        if not m:
            continue
        xmp = m.group(0).decode("utf-8", errors="replace")
        w, h = parse_jpeg_size(head)
        model = get_xmp_value(xmp, "tiff:Model") or get_xmp_value(xmp, "drone-dji:Model")
        lat = get_xmp_value(xmp, "drone-dji:GpsLatitude")
        lon = get_xmp_value(xmp, "drone-dji:GpsLongitude")
        abs_alt = get_xmp_value(xmp, "drone-dji:AbsoluteAltitude")
        rel_alt = get_xmp_value(xmp, "drone-dji:RelativeAltitude")
        yaw = get_xmp_value(xmp, "drone-dji:GimbalYawDegree")
        pitch = get_xmp_value(xmp, "drone-dji:GimbalPitchDegree")
        roll = get_xmp_value(xmp, "drone-dji:GimbalRollDegree")
        gps_status = get_xmp_value(xmp, "drone-dji:GpsStatus")
        create_date = get_xmp_value(xmp, "xmp:CreateDate")

        if model:
            models.add(model)
        if w and h:
            sizes.add((w, h))

        pitch_f = float(pitch) if pitch else -90.0
        if pitch_f <= -85.0:
            nadir += 1
        else:
            oblique += 1

        rows.append(
            {
                "SourceFile": str(fp).replace("\\", "/"),
                "FileName": fp.name,
                "CreateDate": create_date,
                "GPSLatitude": lat,
                "GPSLongitude": lon,
                "AbsoluteAltitude": abs_alt,
                "RelativeAltitude": rel_alt,
                "GimbalYawDegree": yaw,
                "GimbalPitchDegree": pitch,
                "GimbalRollDegree": roll,
                "GpsStatus": gps_status,
                "Model": model,
                "ImageWidth": w,
                "ImageHeight": h,
            }
        )

    fieldnames = [
        "SourceFile", "FileName", "CreateDate", "GPSLatitude", "GPSLongitude",
        "AbsoluteAltitude", "RelativeAltitude", "GimbalYawDegree", "GimbalPitchDegree",
        "GimbalRollDegree", "GpsStatus", "Model", "ImageWidth", "ImageHeight",
    ]
    with open(out_csv, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)

    lats = [float(r["GPSLatitude"]) for r in rows if r["GPSLatitude"]]
    lons = [float(r["GPSLongitude"]) for r in rows if r["GPSLongitude"]]
    alts = [float(r["RelativeAltitude"]) for r in rows if r["RelativeAltitude"]]
    yaws = [float(r["GimbalYawDegree"]) for r in rows if r["GimbalYawDegree"]]
    pitches = [float(r["GimbalPitchDegree"]) for r in rows if r["GimbalPitchDegree"]]

    lon0 = sum(lons) / len(lons)
    lat0 = sum(lats) / len(lats)
    utm_zone = int((lon0 + 180) // 6) + 1
    epsg = (32600 if lat0 >= 0 else 32700) + utm_zone
    tf = Transformer.from_crs("EPSG:4326", f"EPSG:{epsg}", always_xy=True)
    e0, n0 = tf.transform(min(lons), min(lats))
    e1, n1 = tf.transform(max(lons), max(lats))

    print(f"Wrote {len(rows)} rows -> {out_csv} in {time.time()-t0:.1f}s")
    print(f"Models: {models} | Sizes: {sizes}")
    print(f"Nadir (pitch<=-85): {nadir} | Oblique (pitch>-85): {oblique}")
    print(f"Center GPS: {lat0:.6f}, {lon0:.6f} -> UTM Zone {utm_zone} (EPSG:{epsg})")
    print(f"Footprint span: ~{abs(e1-e0):.0f} m E x {abs(n1-n0):.0f} m N")
    print(f"RelAlt range: {min(alts):.2f}..{max(alts):.2f} m")
    print(f"Pitch range:  {min(pitches):.2f}..{max(pitches):.2f} deg")
    print(f"Yaw range:    {min(yaws):.2f}..{max(yaws):.2f} deg")


if __name__ == "__main__":
    main()
