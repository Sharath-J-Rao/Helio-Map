//! Bounded `512×512` tiled scalar reference renderer (v17.3 Stage 1D / 5A).
//! Processes tiles independently in parallel while preserving deterministic output order.

use ortho_core::{
    build_tile_grid, project_ground_to_pixel, ElevationSource, FramePose, PinholeIntrinsics,
    TileRect,
};
use std::thread;

/// Borrowed source frame buffer in calibrated `Float32` degrees Celsius.
pub struct SourceFrameRef<'a> {
    pub index: u32,
    pub width: usize,
    pub height: usize,
    pub data: &'a [f32],
    pub intrinsics: PinholeIntrinsics,
    pub pose: FramePose,
    pub k1: f64,
}

/// Output tile buffers (bounded memory per tile: `width * height`).
pub struct RenderedTile {
    pub rect: TileRect,
    pub measured: Vec<f32>,
    pub coverage: Vec<u16>,
    pub source_index: Vec<u32>,
}

/// Renders a single bounded tile using pure geometry-only nadir-closest `NEAREST` selection.
pub fn render_tile_scalar(
    rect: TileRect,
    origin_e: f64,
    origin_n: f64,
    gsd_m: f64,
    nodata: f32,
    frames: &[SourceFrameRef<'_>],
    elevation: &dyn ElevationSource,
) -> RenderedTile {
    let tw = rect.width();
    let th = rect.height();
    let len = tw.saturating_mul(th);
    let mut measured = vec![nodata; len];
    let mut coverage = vec![0u16; len];
    let mut source_index = vec![u32::MAX; len];
    let mut best_r2 = vec![f64::INFINITY; len];

    for ty in 0..th {
        let gy = rect.y0 + ty;
        let world_n = origin_n - (gy as f64 + 0.5) * gsd_m;
        let row_off = ty * tw;
        for tx in 0..tw {
            let gx = rect.x0 + tx;
            let world_e = origin_e + (gx as f64 + 0.5) * gsd_m;
            let Some(world_z) = elevation.sample_elevation(world_e, world_n) else {
                continue;
            };
            let idx = row_off + tx;
            for f in frames {
                let Some(px) = project_ground_to_pixel(
                    world_e,
                    world_n,
                    world_z,
                    &f.intrinsics,
                    &f.pose,
                    f.k1,
                ) else {
                    continue;
                };
                let iu = px.u.floor() as usize;
                let iv = px.v.floor() as usize;
                if iu >= f.width || iv >= f.height {
                    continue;
                }
                let Some(&temp) = f.data.get(iv * f.width + iu) else {
                    continue;
                };
                if !temp.is_finite() {
                    continue;
                }
                coverage[idx] = coverage[idx].saturating_add(1);
                let r2 = (px.u - f.intrinsics.cx).powi(2) + (px.v - f.intrinsics.cy).powi(2);
                if r2 < best_r2[idx] {
                    best_r2[idx] = r2;
                    measured[idx] = temp;
                    source_index[idx] = f.index;
                }
            }
        }
    }

    RenderedTile {
        rect,
        measured,
        coverage,
        source_index,
    }
}

/// Renders the entire grid in deterministic bounded tiles using scoped threads (no `Arc<Mutex>`).
#[allow(clippy::too_many_arguments)]
pub fn render_grid_tiled(
    width: usize,
    height: usize,
    tile_size: usize,
    origin_e: f64,
    origin_n: f64,
    gsd_m: f64,
    nodata: f32,
    frames: &[SourceFrameRef<'_>],
    elevation: &dyn ElevationSource,
) -> Vec<RenderedTile> {
    let tiles = build_tile_grid(width, height, tile_size);
    thread::scope(|s| {
        let handles: Vec<_> = tiles
            .into_iter()
            .map(|rect| {
                s.spawn(move || {
                    render_tile_scalar(rect, origin_e, origin_n, gsd_m, nodata, frames, elevation)
                })
            })
            .collect();
        handles.into_iter().filter_map(|h| h.join().ok()).collect()
    })
}

/// Self-checks bounded `512×512` tiled rendering determinism & prints throughput (Mpx/s).
pub fn run_tiled_self_benchmark() -> (usize, f64, bool) {
    let fw = 640_usize;
    let fh = 512_usize;
    let buf: Vec<f32> = (0..(fw * fh))
        .map(|i| 25.0 + (i % 100) as f32 * 0.1)
        .collect();
    let intr = match PinholeIntrinsics::new(758.33, 758.33, 320.0, 256.0, fw as u32, fh as u32) {
        Ok(i) => i,
        Err(_) => return (0, 0.0, false),
    };
    let frames = vec![
        SourceFrameRef {
            index: 0,
            width: fw,
            height: fh,
            data: &buf,
            intrinsics: intr,
            pose: FramePose {
                easting: 25.0,
                northing: 25.0,
                elevation_m: 28.0,
                yaw_deg: 0.0,
                pitch_deg: -90.0,
                roll_deg: 0.0,
            },
            k1: -0.20,
        },
        SourceFrameRef {
            index: 1,
            width: fw,
            height: fh,
            data: &buf,
            intrinsics: intr,
            pose: FramePose {
                easting: 35.0,
                northing: 25.0,
                elevation_m: 28.0,
                yaw_deg: 0.0,
                pitch_deg: -90.0,
                roll_deg: 0.0,
            },
            k1: -0.20,
        },
    ];
    let plane = ortho_core::FlatPlane::new(0.0, ortho_core::VerticalDatum::LocalArbitrary);
    let w = 1024_usize;
    let h = 1024_usize;
    let t0 = std::time::Instant::now();
    let r1 = render_grid_tiled(w, h, 512, 0.0, 51.2, 0.05, -9999.0, &frames, &plane);
    let dt = t0.elapsed().as_secs_f64().max(1e-6);
    let r2 = render_grid_tiled(w, h, 512, 0.0, 51.2, 0.05, -9999.0, &frames, &plane);
    let deterministic = r1.len() == r2.len()
        && r1.iter().zip(r2.iter()).all(|(a, b)| {
            a.rect == b.rect
                && a.measured == b.measured
                && a.coverage == b.coverage
                && a.source_index == b.source_index
        });
    let mpx_per_s = ((w * h) as f64 / 1e6) / dt;
    (r1.len(), mpx_per_s, deterministic)
}
