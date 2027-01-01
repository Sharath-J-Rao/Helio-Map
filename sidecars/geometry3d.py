"""Bounded-cost sparse 3D surface reconstruction for Helio Map."""
from __future__ import annotations
import math
import numpy as np
from scipy.ndimage import distance_transform_edt


def triangulate_tie_points(centers, rotations_c2w, tie_i, tie_j, points_i, points_j,
                           min_ray_angle_deg=2.0, max_ray_gap_m=0.75, max_points=12000):
    """Triangulate a deterministic bounded sample of accepted normalized ties."""
    centers = np.asarray(centers, dtype=np.float64)
    tie_i, tie_j = np.asarray(tie_i, dtype=np.int64).reshape(-1), np.asarray(tie_j, dtype=np.int64).reshape(-1)
    points_i, points_j = np.asarray(points_i, dtype=np.float64).reshape(-1, 2), np.asarray(points_j, dtype=np.float64).reshape(-1, 2)
    rotations = np.asarray(rotations_c2w, dtype=np.float64)
    count = len(tie_i)
    if not (len(tie_j) == len(points_i) == len(points_j) == count):
        raise ValueError("Tie index and normalized point arrays must have equal length.")
    if centers.ndim != 2 or centers.shape[1] != 3 or rotations.shape != (len(centers), 3, 3):
        raise ValueError("Camera centers/rotations must have shapes (N,3) and (N,3,3).")
    if count == 0 or max_points <= 0:
        return np.zeros((0, 3)), {"candidate_ties": count, "sampled_ties": 0, "accepted_points": 0,
                                 "median_ray_gap_m": None, "p90_ray_gap_m": None}
    if (np.any(tie_i < 0) or np.any(tie_j < 0) or np.any(tie_i >= len(centers)) or np.any(tie_j >= len(centers))):
        raise ValueError("Tie array refers to a camera index outside the pose array.")
    if not (0 < min_ray_angle_deg < 90) or max_ray_gap_m <= 0:
        raise ValueError("Triangulation angle and ray-gap limits must be positive and plausible.")
    if count > max_points:
        take = np.linspace(0, count - 1, max_points, dtype=np.int64)
        tie_i, tie_j, points_i, points_j = tie_i[take], tie_j[take], points_i[take], points_j[take]
    sampled = len(tie_i)
    rays_i = np.einsum("nij,nj->ni", rotations[tie_i], np.column_stack((points_i, np.ones(sampled))))
    rays_j = np.einsum("nij,nj->ni", rotations[tie_j], np.column_stack((points_j, np.ones(sampled))))
    ni, nj = np.linalg.norm(rays_i, axis=1), np.linalg.norm(rays_j, axis=1)
    valid_norm = (ni > 1e-12) & (nj > 1e-12)
    rays_i /= np.maximum(ni[:, None], 1e-12)
    rays_j /= np.maximum(nj[:, None], 1e-12)
    dot = np.clip(np.einsum("ij,ij->i", rays_i, rays_j), -1.0, 1.0)
    angle_ok = np.degrees(np.arccos(dot)) >= min_ray_angle_deg
    baseline = centers[tie_i] - centers[tie_j]
    d, e = np.einsum("ij,ij->i", rays_i, baseline), np.einsum("ij,ij->i", rays_j, baseline)
    denom = np.maximum(1.0 - dot * dot, 1e-12)
    s, u = (dot * e - d) / denom, (e - dot * d) / denom
    p1, p2 = centers[tie_i] + s[:, None] * rays_i, centers[tie_j] + u[:, None] * rays_j
    gap = np.linalg.norm(p1 - p2, axis=1)
    positive = (s > 0) & (u > 0)
    accepted = valid_norm & angle_ok & positive & np.isfinite(gap) & (gap <= max_ray_gap_m) & np.isfinite(p1).all(1) & np.isfinite(p2).all(1)
    xyz, gaps = 0.5 * (p1[accepted] + p2[accepted]), gap[accepted]
    return xyz, {
        "candidate_ties": count, "sampled_ties": sampled, "accepted_points": int(len(xyz)),
        "rejected_low_parallax": int((~angle_ok).sum()), "rejected_behind_camera": int((~positive).sum()),
        "rejected_ray_gap": int((positive & angle_ok & (gap > max_ray_gap_m)).sum()),
        "median_ray_gap_m": round(float(np.median(gaps)), 4) if len(gaps) else None,
        "p90_ray_gap_m": round(float(np.percentile(gaps, 90)), 4) if len(gaps) else None,
    }


def build_sparse_height_grid(xyz, resolution_m=2.0, support_radius_m=4.0,
                             min_points_per_cell=2, max_cells=250000):
    """Median-bin sparse 3D points; heights are trusted only near observed cells."""
    xyz = np.asarray(xyz, dtype=np.float64).reshape(-1, 3)
    xyz = xyz[np.isfinite(xyz).all(axis=1)]
    if len(xyz) < max(6, min_points_per_cell):
        return None
    if resolution_m <= 0 or support_radius_m <= 0 or min_points_per_cell < 1:
        raise ValueError("Surface resolution/support must be positive.")
    min_e = math.floor(float(xyz[:, 0].min()) / resolution_m) * resolution_m
    max_e = math.ceil(float(xyz[:, 0].max()) / resolution_m) * resolution_m
    min_n = math.floor(float(xyz[:, 1].min()) / resolution_m) * resolution_m
    max_n = math.ceil(float(xyz[:, 1].max()) / resolution_m) * resolution_m
    width = max(1, int(math.ceil((max_e - min_e) / resolution_m)) + 1)
    height = max(1, int(math.ceil((max_n - min_n) / resolution_m)) + 1)
    if width * height > max_cells:
        return None
    cols = np.clip(np.floor((xyz[:, 0] - min_e) / resolution_m).astype(np.int64), 0, width - 1)
    rows = np.clip(np.floor((max_n - xyz[:, 1]) / resolution_m).astype(np.int64), 0, height - 1)
    ids = rows * width + cols
    order = np.argsort(ids, kind="mergesort")
    unique, starts, counts = np.unique(ids[order], return_index=True, return_counts=True)
    observed, raw = np.zeros((height, width), bool), np.zeros((height, width), np.float32)
    for cell_id, start, count in zip(unique, starts, counts):
        if count >= min_points_per_cell:
            rr, cc = divmod(int(cell_id), width)
            raw[rr, cc] = np.float32(np.median(xyz[order[start:start + count], 2]))
            observed[rr, cc] = True
    if not observed.any():
        return None
    distance, nearest = distance_transform_edt(~observed, sampling=(resolution_m, resolution_m), return_indices=True)
    support = distance <= support_radius_m
    taper_m = max(float(support_radius_m), float(resolution_m))
    taper_t = np.clip((distance - float(support_radius_m)) / taper_m, 0.0, 1.0)
    weight = np.where(support, 1.0, 0.5 * (1.0 + np.cos(np.pi * taper_t))).astype(np.float32)
    filled = raw[nearest[0], nearest[1]].astype(np.float32, copy=False)
    return {"height_m": filled, "support": support, "weight": weight, "observed": observed,
            "min_e": float(min_e), "max_n": float(max_n), "resolution_m": float(resolution_m),
            "support_radius_m": float(support_radius_m), "taper_m": float(taper_m),
            "width": int(width), "height": int(height),
            "observed_cells": int(observed.sum()), "supported_cells": int(support.sum())}


def sample_surface_height(surface, east, north):
    """Bilinearly sample supported heights with a smooth cosine taper to flat-ground z=0."""
    east, north = np.broadcast_arrays(np.asarray(east, dtype=np.float64), np.asarray(north, dtype=np.float64))
    if surface is None:
        return np.zeros(east.shape, dtype=np.float64)
    res = float(surface["resolution_m"])
    cf, rf = (east - surface["min_e"]) / res, (surface["max_n"] - north) / res
    w, h = int(surface["width"]), int(surface["height"])
    c0, r0 = np.clip(np.floor(cf).astype(np.int64), 0, w - 1), np.clip(np.floor(rf).astype(np.int64), 0, h - 1)
    c1, r1 = np.minimum(c0 + 1, w - 1), np.minimum(r0 + 1, h - 1)
    wx, wy = np.clip(cf - c0, 0, 1), np.clip(rf - r0, 0, 1)
    grid = surface["height_m"]
    z0 = grid[r0, c0] * (1 - wx) + grid[r0, c1] * wx
    z1 = grid[r1, c0] * (1 - wx) + grid[r1, c1] * wx
    z = z0 * (1 - wy) + z1 * wy
    if "weight" in surface:
        wgrid = surface["weight"]
        sw0 = wgrid[r0, c0] * (1 - wx) + wgrid[r0, c1] * wx
        sw1 = wgrid[r1, c0] * (1 - wx) + wgrid[r1, c1] * wx
        sw = sw0 * (1 - wy) + sw1 * wy
        taper_m = max(float(surface.get("taper_m", res)), res)
        dx_out = np.maximum(0.0, np.maximum(-cf, cf - (w - 1))) * res
        dy_out = np.maximum(0.0, np.maximum(-rf, rf - (h - 1))) * res
        out_t = np.clip(np.hypot(dx_out, dy_out) / taper_m, 0.0, 1.0)
        edge_w = 0.5 * (1.0 + np.cos(np.pi * out_t))
        return z * sw * edge_w
    inside = (cf >= 0) & (rf >= 0) & (cf <= w - 1) & (rf <= h - 1)
    nc, nr = np.clip(np.rint(cf).astype(np.int64), 0, w - 1), np.clip(np.rint(rf).astype(np.int64), 0, h - 1)
    return np.where(inside & surface["support"][nr, nc], z, 0.0)


def intersect_rays_with_surface(camera_center, ray_directions, surface, iterations=3):
    """Intersect world-space camera rays with the height field by fixed-point updates."""
    center = np.asarray(camera_center, dtype=np.float64).reshape(3)
    directions = np.asarray(ray_directions, dtype=np.float64).reshape(-1, 3)
    dz = directions[:, 2]
    valid = np.abs(dz) > 1e-8
    t = np.divide(-center[2], dz, out=np.zeros_like(dz), where=valid)
    if surface is None:
        return t
    for _ in range(max(1, int(iterations))):
        z = sample_surface_height(surface, center[0] + t * directions[:, 0], center[1] + t * directions[:, 1])
        t = np.divide(z - center[2], dz, out=np.zeros_like(dz), where=valid)
    return t
