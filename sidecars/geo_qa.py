"""Geometry QA helpers for FeatherMap v17.3: spatial match checks, bridges, external DEM, GCPs & AOI fill."""

from __future__ import annotations

import csv
import math
from pathlib import Path
from typing import Optional


def evaluate_pair_spatial_distribution(pts_uv, width: int, height: int) -> dict:
    """Evaluate 3x3 cell occupancy, quadrant coverage, and collinearity eigenvalue ratio (§8.5)."""
    import numpy as np

    pts = np.asarray(pts_uv, dtype=np.float64).reshape(-1, 2)
    if len(pts) < 4 or width <= 0 or height <= 0:
        return {"count": int(len(pts)), "quadrants_covered": 0, "grid_cells_covered": 0,
                "collinearity_ratio": 0.0, "well_distributed": False}
    qx = np.clip((pts[:, 0] >= width * 0.5).astype(np.int32), 0, 1)
    qy = np.clip((pts[:, 1] >= height * 0.5).astype(np.int32), 0, 1)
    quads = int(len(set(zip(qx.tolist(), qy.tolist()))))
    gx = np.clip((pts[:, 0] / max(float(width), 1.0) * 3.0).astype(np.int32), 0, 2)
    gy = np.clip((pts[:, 1] / max(float(height), 1.0) * 3.0).astype(np.int32), 0, 2)
    cells = int(len(set(zip(gx.tolist(), gy.tolist()))))
    centered = pts - pts.mean(axis=0, keepdims=True)
    cov = (centered.T @ centered) / max(len(pts) - 1, 1)
    eigvals = np.linalg.eigvalsh(cov)
    lam_min, lam_max = float(max(eigvals[0], 0.0)), float(max(eigvals[1], 1e-12))
    collin_ratio = lam_min / lam_max
    return {
        "count": int(len(pts)),
        "quadrants_covered": quads,
        "grid_cells_covered": cells,
        "collinearity_ratio": round(collin_ratio, 4),
        "well_distributed": bool(quads >= 3 and cells >= 4 and collin_ratio >= 0.05),
    }


def connected_component_labels(n: int, edges: list[tuple[int, int]]) -> list[int]:
    """Assign connected-component ID (0..K-1) for an undirected overlap graph (§8.6)."""
    adj: list[list[int]] = [[] for _ in range(n)]
    for u, v in edges:
        if 0 <= u < n and 0 <= v < n:
            adj[u].append(v)
            adj[v].append(u)
    labels = [-1] * n
    cid = 0
    for s in range(n):
        if labels[s] >= 0:
            continue
        stack = [s]
        labels[s] = cid
        while stack:
            cur = stack.pop()
            for nxt in adj[cur]:
                if labels[nxt] < 0:
                    labels[nxt] = cid
                    stack.append(nxt)
        cid += 1
    return labels


def suggest_bridge_pairs(
    centers_en,
    edges: list[tuple[int, int]],
    max_dist_m: float = 40.0,
    max_bridges: int = 24,
) -> list[dict]:
    """Emit candidate bridge pairs linking disconnected flight islands ranked by spatial proximity."""
    n = len(centers_en)
    labels = connected_component_labels(n, edges)
    num_c = len(set(labels))
    if num_c <= 1:
        return []
    existing = {(min(u, v), max(u, v)) for u, v in edges}
    candidates = []
    for i in range(n):
        li = labels[i]
        ei, ni = float(centers_en[i][0]), float(centers_en[i][1])
        for j in range(i + 1, n):
            lj = labels[j]
            if li == lj or (i, j) in existing:
                continue
            d = math.hypot(float(centers_en[j][0]) - ei, float(centers_en[j][1]) - ni)
            if d <= max_dist_m:
                candidates.append({"frame_i": i, "frame_j": j, "comp_i": li, "comp_j": lj, "distance_m": round(d, 3)})
    candidates.sort(key=lambda c: c["distance_m"])
    seen_comp_pair = set()
    picked = []
    overflow = []
    for c in candidates:
        key = (min(c["comp_i"], c["comp_j"]), max(c["comp_i"], c["comp_j"]))
        if key not in seen_comp_pair:
            if len(picked) < max_bridges:
                picked.append(c)
                seen_comp_pair.add(key)
        else:
            overflow.append(c)
    for c in overflow:
        if len(picked) >= max_bridges:
            break
        picked.append(c)
    return picked


def load_external_dem(dem_path: Path, project_epsg: int) -> dict:
    """Load and validate an external georeferenced GeoTIFF DEM/DSM (§4.1)."""
    import numpy as np
    import rasterio
    from pyproj import Transformer

    if not dem_path.exists():
        raise FileNotFoundError(f"External DEM not found: {dem_path}")
    with rasterio.open(dem_path) as src:
        if src.crs is None:
            raise ValueError(f"External DEM missing CRS metadata: {dem_path}")
        dem_epsg = src.crs.to_epsg()
        arr = src.read(1).astype(np.float64)
        nodata = src.nodata
        valid = np.isfinite(arr)
        if nodata is not None and math.isfinite(float(nodata)):
            valid &= arr != float(nodata)
        if not valid.any():
            raise ValueError(f"External DEM contains zero valid pixels: {dem_path}")
        transformer = None
        if dem_epsg != project_epsg:
            transformer = Transformer.from_crs(f"EPSG:{project_epsg}", src.crs, always_xy=True)
        return {
            "path": str(dem_path),
            "crs": str(src.crs),
            "epsg": dem_epsg,
            "transform": src.transform,
            "inv_transform": ~src.transform,
            "data": arr,
            "valid": valid,
            "width": int(src.width),
            "height": int(src.height),
            "nodata": nodata,
            "transformer": transformer,
            "datum_median_m": float(np.median(arr[valid])),
        }


def sample_dem_height(dem: dict, east_abs, north_abs, zero_base_m: float = 0.0):
    """Bilinearly sample an external DEM -> (height_rel_m, valid_mask)."""
    import numpy as np

    e_arr, n_arr = np.broadcast_arrays(np.asarray(east_abs, dtype=np.float64), np.asarray(north_abs, dtype=np.float64))
    if dem["transformer"] is not None:
        xe, yn = dem["transformer"].transform(e_arr, n_arr)
    else:
        xe, yn = e_arr, n_arr
    inv = dem["inv_transform"]
    col = inv.a * xe + inv.b * yn + inv.c - 0.5
    row = inv.d * xe + inv.e * yn + inv.f - 0.5
    w, h = dem["width"], dem["height"]
    inside = (col >= 0.0) & (row >= 0.0) & (col <= w - 1.0) & (row <= h - 1.0)
    c0 = np.clip(np.floor(col).astype(np.int64), 0, w - 1)
    r0 = np.clip(np.floor(row).astype(np.int64), 0, h - 1)
    c1 = np.minimum(c0 + 1, w - 1)
    r1 = np.minimum(r0 + 1, h - 1)
    wx = np.clip(col - c0, 0.0, 1.0)
    wy = np.clip(row - r0, 0.0, 1.0)
    data = dem["data"]
    vm = dem["valid"]
    all_v = inside & vm[r0, c0] & vm[r0, c1] & vm[r1, c0] & vm[r1, c1]
    z0 = data[r0, c0] * (1.0 - wx) + data[r0, c1] * wx
    z1 = data[r1, c0] * (1.0 - wx) + data[r1, c1] * wx
    z = (z0 * (1.0 - wy) + z1 * wy) - float(zero_base_m)
    return np.where(all_v, z, 0.0), all_v


def load_gcps_csv(csv_path: Path) -> list[dict]:
    """Load surveyed GCP / withheld checkpoint CSV (`id,lat,lon,alt_m,is_checkpoint[,frame_name,u,v]`)."""
    if not csv_path.exists():
        raise FileNotFoundError(f"GCP CSV not found: {csv_path}")
    records = []
    with csv_path.open("r", encoding="utf-8-sig", newline="") as fh:
        reader = csv.DictReader(fh)
        for row in reader:
            try:
                lat = float(row["lat"])
                lon = float(row["lon"])
                alt_m = float(row.get("alt_m") or row.get("elevation_m") or 0.0)
            except (KeyError, ValueError):
                continue
            if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0 and math.isfinite(alt_m)):
                continue
            is_cp_raw = str(row.get("is_checkpoint", "0")).strip().lower()
            is_cp = is_cp_raw in ("1", "true", "yes", "y", "checkpoint")
            def _opt_float(val):
                if val in (None, ""):
                    return None
                try:
                    fv = float(val)
                    return fv if math.isfinite(fv) else None
                except ValueError:
                    return None

            rec = {
                "id": str(row.get("id") or row.get("name") or f"pt_{len(records)}").strip(),
                "lat": lat,
                "lon": lon,
                "alt_m": alt_m,
                "is_checkpoint": is_cp,
                "frame_name": str(row.get("frame_name") or "").strip() or None,
                "u": _opt_float(row.get("u")),
                "v": _opt_float(row.get("v")),
            }
            records.append(rec)
    return records


def evaluate_checkpoints_rmse(
    checkpoints: list[dict],
    predicted_en_by_id: dict[str, tuple[float, float]],
    epsg: int,
) -> dict:
    """Compute independent horizontal RMSE strictly on withheld checkpoints (§4.8, §8.7)."""
    from pyproj import Transformer

    tf = Transformer.from_crs("EPSG:4326", f"EPSG:{epsg}", always_xy=True)
    errs = []
    details = []
    for cp in checkpoints:
        if not cp.get("is_checkpoint"):
            continue
        pred = predicted_en_by_id.get(cp["id"])
        if pred is None:
            continue
        se, sn = tf.transform(cp["lon"], cp["lat"])
        err_m = math.hypot(pred[0] - se, pred[1] - sn)
        errs.append(err_m)
        details.append({"id": cp["id"], "error_m": round(err_m, 4)})
    if not errs:
        return {"count": 0, "rmse_m": None, "max_m": None, "details": []}
    rmse = math.sqrt(sum(e * e for e in errs) / len(errs))
    return {"count": len(errs), "rmse_m": round(rmse, 4), "max_m": round(max(errs), 4), "details": details}


def build_continuous_aoi_mosaic(measured, nodata: float = -9999.0, max_fill_px: int = 24):
    """Fill internal AOI gaps with constrained nearest-valid interpolation + explicit fill mask (§4.9, §9.6)."""
    import numpy as np
    from scipy.ndimage import binary_fill_holes, distance_transform_edt

    valid = np.isfinite(measured) & (measured > nodata + 1.0)
    cont = measured.copy()
    fill_mask = np.zeros(measured.shape, dtype=np.uint8)
    if valid.all() or not valid.any():
        return cont, fill_mask
    aoi_hull = binary_fill_holes(valid)
    dist, indices = distance_transform_edt(~valid, return_indices=True)
    fill_here = (~valid) & aoi_hull & (dist <= max_fill_px)
    if fill_here.any():
        cont[fill_here] = measured[indices[0][fill_here], indices[1][fill_here]]
        fill_mask[fill_here] = 1
    return cont, fill_mask
