//! Deterministic bounded tile grid generator (v17.3 Stage 5A, default 512×512).

use serde::{Deserialize, Serialize};

/// Single bounded processing tile in pixel coordinates (`[x0, x1) × [y0, y1)`).
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
pub struct TileRect {
    pub index: u32,
    pub x0: usize,
    pub y0: usize,
    pub x1: usize,
    pub y1: usize,
}

impl TileRect {
    pub fn width(&self) -> usize {
        self.x1.saturating_sub(self.x0)
    }

    pub fn height(&self) -> usize {
        self.y1.saturating_sub(self.y0)
    }
}

/// Generates non-overlapping row-major tiles of at most `tile_size × tile_size` pixels.
pub fn build_tile_grid(width: usize, height: usize, tile_size: usize) -> Vec<TileRect> {
    if width == 0 || height == 0 || tile_size == 0 {
        return Vec::new();
    }
    let mut tiles = Vec::new();
    let mut idx = 0_u32;
    let mut y0 = 0_usize;
    while y0 < height {
        let y1 = (y0 + tile_size).min(height);
        let mut x0 = 0_usize;
        while x0 < width {
            let x1 = (x0 + tile_size).min(width);
            tiles.push(TileRect {
                index: idx,
                x0,
                y0,
                x1,
                y1,
            });
            idx = idx.saturating_add(1);
            x0 = x1;
        }
        y0 = y1;
    }
    tiles
}
