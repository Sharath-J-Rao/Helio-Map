"""Fast, footprint-aware image-pair selection and spatially balanced tie sampling.

This module is sensor- and flight-pattern agnostic. It uses projected image
footprints to find cross-track/loop-closure pairs without an all-pairs search.
"""

from __future__ import annotations

import math

import cv2
import numpy as np
from scipy.spatial import cKDTree


def _polygon_area(poly: np.ndarray) -> float:
    p = np.asarray(poly, dtype=np.float64).reshape(-1, 2)
    if len(p) < 3:
        return 0.0
    return abs(float(np.dot(p[:, 0], np.roll(p[:, 1], 1)) -
                     np.dot(p[:, 1], np.roll(p[:, 0], 1)))) * 0.5


def _intersection_fraction(a: np.ndarray, b: np.ndarray, area_a: float, area_b: float) -> float:
    """Intersection area divided by the smaller footprint area."""
    if area_a <= 0.0 or area_b <= 0.0:
        return 0.0
    try:
        area, _ = cv2.intersectConvexConvex(
            np.asarray(a, dtype=np.float32).reshape(-1, 1, 2),
            np.asarray(b, dtype=np.float32).reshape(-1, 1, 2),
        )
        return max(0.0, min(1.0, float(area) / min(area_a, area_b)))
    except (cv2.error, ValueError, TypeError):
        return 0.0


def build_footprint_candidates(
    footprints,
    centers_en,
    *,
    max_neighbors: int = 10,
    min_overlap_fraction: float = 0.02,
    fallback_neighbors: int = 2,
) -> tuple[list[tuple[int, int]], dict]:
    """Build a bounded undirected overlap graph from projected image quadrilaterals.

    Candidate generation is sub-quadratic for ordinary flight footprints. It keeps
    low-overlap candidates (down to the configured fraction), adds a small GPS-near
    fallback set for imperfect telemetry, and retains loop/cross-strip links.
    """
    centers = np.asarray(centers_en, dtype=np.float64).reshape(-1, 2)
    n = len(centers)
    if len(footprints) != n:
        raise ValueError("footprints and centers_en must have the same length")
    if n < 2:
        return [], {"candidate_pairs": 0, "projected_overlap_pairs": 0, "fallback_pairs": 0}
    if max_neighbors < 1 or not (0.0 <= min_overlap_fraction <= 1.0):
        raise ValueError("invalid candidate graph settings")

    polys, areas, bounds, diagonals = [], np.zeros(n), np.zeros((n, 4)), np.zeros(n)
    for i, footprint in enumerate(footprints):
        p = np.asarray(footprint, dtype=np.float64).reshape(-1, 2)
        if p.shape != (4, 2) or not np.isfinite(p).all():
            p = np.zeros((4, 2), dtype=np.float64)
        polys.append(p)
        areas[i] = _polygon_area(p)
        bounds[i] = [p[:, 0].min(), p[:, 1].min(), p[:, 0].max(), p[:, 1].max()]
        diagonals[i] = max(
            float(np.linalg.norm(p[0] - p[2])),
            float(np.linalg.norm(p[1] - p[3])),
        )

    positive_diag = diagonals[diagonals > 0.0]
    median_diag = float(np.median(positive_diag)) if len(positive_diag) else 1.0
    # A global grid is essential: per-image cell sizes can silently miss
    # intersections because neighbouring footprints would hash to different cells.
    max_diag = float(np.max(positive_diag)) if len(positive_diag) else median_diag
    cell_size = max(1.0, median_diag * 0.40, max_diag / 16.0)
    buckets: dict[tuple[int, int], list[int]] = {}
    for i, (x0, y0, x1, y1) in enumerate(bounds):
        ix0, iy0 = math.floor(x0 / cell_size), math.floor(y0 / cell_size)
        ix1, iy1 = math.floor(x1 / cell_size), math.floor(y1 / cell_size)
        for gx in range(ix0, ix1 + 1):
            for gy in range(iy0, iy1 + 1):
                buckets.setdefault((gx, gy), []).append(i)

    raw_pairs: set[tuple[int, int]] = set()
    for members in buckets.values():
        if len(members) > 1:
            members = sorted(set(members))
            for a_idx, i in enumerate(members[:-1]):
                for j in members[a_idx + 1:]:
                    raw_pairs.add((i, j))

    # GPS-near fallback candidates protect against modest attitude/position errors
    # in the initial footprint projection. RANSAC and world-coordinate checks still
    # have to validate every pair before it can enter the pose graph.
    tree = cKDTree(centers)
    k = min(n, max(3, 2 * fallback_neighbors + 1))
    distances, indices = tree.query(centers, k=k)
    if k == 1:
        distances, indices = distances[:, None], indices[:, None]
    fallback_radius = max(1.5, median_diag * 0.70)
    for i in range(n):
        for dist, j_raw in zip(np.atleast_1d(distances[i]), np.atleast_1d(indices[i])):
            j = int(j_raw)
            if j == i or float(dist) > fallback_radius:
                continue
            raw_pairs.add((min(i, j), max(i, j)))

    scored: dict[tuple[int, int], tuple[float, float, bool, float]] = {}
    for i, j in raw_pairs:
        # Cheap AABB rejection before the exact convex intersection.
        x0 = max(bounds[i, 0], bounds[j, 0])
        y0 = max(bounds[i, 1], bounds[j, 1])
        x1 = min(bounds[i, 2], bounds[j, 2])
        y1 = min(bounds[i, 3], bounds[j, 3])
        if x1 <= x0 or y1 <= y0:
            overlap = 0.0
        else:
            overlap = _intersection_fraction(polys[i], polys[j], areas[i], areas[j])
        dist = float(np.linalg.norm(centers[i] - centers[j]))
        is_overlap = overlap >= min_overlap_fraction
        if is_overlap:
            # Prefer more common image area; use center distance only as a tie-break.
            score = overlap - 1e-4 * dist / max(median_diag, 1.0)
            scored[(i, j)] = (score, dist, True, overlap)
        elif dist <= fallback_radius:
            scored[(i, j)] = (0.001 - 1e-4 * dist / max(median_diag, 1.0), dist, False, 0.0)

    # Select a bounded number per image, then union the selections so graph edges
    # remain undirected and either endpoint can nominate a useful loop closure.
    nominations: dict[int, list[tuple[float, float, int]]] = {i: [] for i in range(n)}
    for (i, j), (score, dist, _, _) in scored.items():
        nominations[i].append((score, dist, j))
        nominations[j].append((score, dist, i))
    selected: set[tuple[int, int]] = set()
    for i, rows in nominations.items():
        rows.sort(key=lambda x: (-x[0], x[1], x[2]))
        for _, _, j in rows[:max_neighbors]:
            selected.add((min(i, j), max(i, j)))

    overlap_selected = sum(1 for pair in selected if scored[pair][2])
    overlap_fracs = [scored[pair][3] for pair in selected if scored[pair][2]]
    return sorted(selected), {
        "candidate_pairs": len(selected),
        "projected_overlap_pairs": overlap_selected,
        "fallback_pairs": len(selected) - overlap_selected,
        "median_projected_overlap_fraction": (
            round(float(np.median(overlap_fracs)), 4) if overlap_fracs else 0.0
        ),
        "max_neighbors_per_image": int(max_neighbors),
        "minimum_projected_overlap_fraction": float(min_overlap_fraction),
        "median_footprint_diagonal_m": round(median_diag, 3),
    }


def spatially_distributed_indices(
    points_uv,
    quality,
    *,
    max_points: int,
) -> np.ndarray:
    """Select high-quality ties spread over their common image region.

    Uses local 4x4 occupancy followed by farthest-point completion. This avoids
    taking every nth descriptor match, which can cluster ties on repeated PV rows.
    """
    pts = np.asarray(points_uv, dtype=np.float64).reshape(-1, 2)
    q = np.asarray(quality, dtype=np.float64).reshape(-1)
    if len(pts) != len(q):
        raise ValueError("points_uv and quality must have the same length")
    if max_points <= 0 or len(pts) == 0:
        return np.zeros(0, dtype=np.int64)
    if len(pts) <= max_points:
        return np.arange(len(pts), dtype=np.int64)
    q = np.where(np.isfinite(q), q, np.inf)
    lo, hi = pts.min(axis=0), pts.max(axis=0)
    span = np.maximum(hi - lo, 1e-6)
    local = np.clip((pts - lo) / span, 0.0, 0.999999)
    cells = np.floor(local * 4.0).astype(np.int32)
    order = np.argsort(q, kind="stable")
    best_by_cell: dict[tuple[int, int], int] = {}
    for idx in order:
        key = (int(cells[idx, 0]), int(cells[idx, 1]))
        best_by_cell.setdefault(key, int(idx))
    representatives = list(best_by_cell.values())
    # Farthest-point order the occupied cells before truncating. A simple row-major
    # slice can otherwise select only the upper part of the image when max_points
    # is smaller than the number of occupied cells.
    if representatives:
        rep_pts = pts[representatives]
        rep_q = q[representatives]
        first = int(np.argmin(rep_q))
        selected = [representatives[first]]
        remaining = np.ones(len(representatives), dtype=bool)
        remaining[first] = False
        min_d2_rep = np.sum((rep_pts - rep_pts[first]) ** 2, axis=1)
        while len(selected) < min(max_points, len(representatives)):
            candidates = np.where(remaining)[0]
            scale = max(float(np.max(min_d2_rep[candidates])), 1.0)
            q_scale = max(float(np.max(rep_q[candidates])), 1.0)
            score = min_d2_rep[candidates] / scale - 1e-3 * rep_q[candidates] / q_scale
            pick = int(candidates[int(np.argmax(score))])
            selected.append(representatives[pick])
            remaining[pick] = False
            min_d2_rep = np.minimum(min_d2_rep, np.sum((rep_pts - rep_pts[pick]) ** 2, axis=1))
    else:
        selected = []
    if len(selected) >= max_points:
        return np.asarray(selected[:max_points], dtype=np.int64)
    chosen = np.zeros(len(pts), dtype=bool)
    chosen[selected] = True
    min_d2 = np.full(len(pts), np.inf, dtype=np.float64)
    for idx in selected:
        d = pts - pts[idx]
        min_d2 = np.minimum(min_d2, np.einsum("ij,ij->i", d, d))
    while len(selected) < max_points:
        candidates = np.where(~chosen)[0]
        if len(candidates) == 0:
            break
        # Quality breaks near-ties, while distance ensures spatial coverage.
        scale = max(float(np.max(min_d2[candidates])), 1.0)
        q_finite = q[np.isfinite(q)]
        q_scale = max(float(np.max(q_finite)) if len(q_finite) else 1.0, 1.0)
        score = min_d2[candidates] / scale - 1e-3 * (q[candidates] / q_scale)
        idx = int(candidates[int(np.argmax(score))])
        selected.append(idx)
        chosen[idx] = True
        d = pts - pts[idx]
        min_d2 = np.minimum(min_d2, np.einsum("ij,ij->i", d, d))
    return np.asarray(selected, dtype=np.int64)
