"""Minimum-error seamline selector for Helio Map v17.3.

Routes frame-to-frame transitions along low-disagreement pixels in overlapping
regions using a fast 1D dynamic-programming seam cut while strictly preserving
raw `NEAREST` Float32 source samples (zero blurring, zero fake temperatures).
"""

import numpy as np


def compute_min_error_seam_mask(img_a: np.ndarray, img_b: np.ndarray, valid_a: np.ndarray, valid_b: np.ndarray) -> np.ndarray:
    """Returns a boolean mask where True selects `img_a` and False selects `img_b`.

    Minimizes `|img_a - img_b|` along a smooth vertical cut inside the overlap zone
    so transitions avoid sharp solar-row boundaries.
    """
    h, w = img_a.shape
    overlap = valid_a & valid_b
    choose_a = valid_a & (~valid_b)
    if not overlap.any():
        return choose_a

    # Per-pixel disagreement cost (infinite outside overlap so the cut stays inside overlap)
    diff = np.abs(img_a.astype(np.float32) - img_b.astype(np.float32))
    cost = np.where(overlap, diff + 1e-3, 1e6).astype(np.float32)

    dp = cost.copy()
    back = np.zeros((h, w), dtype=np.int32)
    for y in range(1, h):
        prev = dp[y - 1]
        for x in range(w):
            x0 = max(0, x - 1)
            x1 = min(w, x + 2)
            rel = int(np.argmin(prev[x0:x1]))
            best_x = x0 + rel
            dp[y, x] += prev[best_x]
            back[y, x] = best_x

    seam_x = np.zeros(h, dtype=np.int32)
    seam_x[h - 1] = int(np.argmin(dp[h - 1]))
    for y in range(h - 2, -1, -1):
        seam_x[y] = back[y + 1, seam_x[y + 1]]

    xs = np.arange(w)[None, :]
    left_of_seam = xs < seam_x[:, None]
    out = choose_a | (overlap & left_of_seam)
    return out
