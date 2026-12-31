use anyhow::{bail, Context, Result};
use ortho_core::{
    auto_detect_utm_epsg, build_strip_edges, compute_footprint_bbox, connected_components,
    wgs84_to_utm, EllipsoidalM, FlatPlane, FootprintBbox, FramePose, PinholeIntrinsics, QcStatus,
    ResamplingPolicy, RuntimeMode, SelectionReason, VerticalDatum, Wgs84Coord,
};
use sensor_io::{
    write_f32_tiff, write_u16_tiff, write_u32_tiff, write_u8_tiff, DualMosaicOutput,
    MosaicGridSpec, QuarantineReport, RunManifest, SampleTransferSummary, MEASURED_NODATA_F32,
};
use std::collections::HashMap;
use std::fs;
use std::path::{Path, PathBuf};

/// Parsed metadata row from `exiftool -n -csv`.
#[derive(Debug, Clone)]
pub struct AerialFrameRow {
    pub file_name: String,
    pub lat_deg: f64,
    pub lon_deg: f64,
    pub rel_alt_m: f64,
    pub yaw_deg: f64,
    pub pitch_deg: f64,
    pub roll_deg: f64,
    pub width: usize,
    pub height: usize,
}

/// Runs the Phase 2 real aerial DJI M3T strip pipeline using cached `dji_irp.exe` Float32 frames.
#[allow(clippy::too_many_arguments)]
pub fn run_real_aerial_m3t(
    csv_path: &Path,
    cache_dir: &Path,
    run_dir: &Path,
    quarantine_path: &Path,
    run_id: &str,
    gsd_m: f64,
    fx_px: f64,
    k1: f64,
    use_tiled: bool,
) -> Result<RunManifest> {
    let mut quarantine = QuarantineReport::default();
    let all_rows = parse_metadata_csv(csv_path)?;
    if all_rows.is_empty() {
        quarantine.write_json(quarantine_path)?;
        bail!("No rows found in metadata CSV {csv_path:?}");
    }

    let mut nadir_rows = Vec::new();
    for r in all_rows {
        if !r.lat_deg.is_finite()
            || !r.lon_deg.is_finite()
            || !r.rel_alt_m.is_finite()
            || r.rel_alt_m <= 1.0
            || r.width == 0
            || r.height == 0
        {
            quarantine.push(&r.file_name, "invalid_metadata_or_dimensions");
            continue;
        }
        if r.pitch_deg > -85.0 {
            quarantine.push(
                &r.file_name,
                format!(
                    "oblique_pitch={:.2}deg, rel_alt={:.2}m",
                    r.pitch_deg, r.rel_alt_m
                ),
            );
        } else {
            nadir_rows.push(r);
        }
    }
    if nadir_rows.is_empty() {
        quarantine.write_json(quarantine_path)?;
        bail!("No nadir frames (pitch <= -85°) remained after quarantine filtering.");
    }

    let mean_lat = nadir_rows.iter().map(|r| r.lat_deg).sum::<f64>() / nadir_rows.len() as f64;
    let mean_lon = nadir_rows.iter().map(|r| r.lon_deg).sum::<f64>() / nadir_rows.len() as f64;
    let (zone, _is_north, epsg) = auto_detect_utm_epsg(mean_lat, mean_lon)?;

    // Nominal M3T intrinsics: 9.1 mm focal length / 12 um pixel pitch = 758.33 px.
    let intr = PinholeIntrinsics::new(fx_px, fx_px, 320.0, 256.0, 640, 512)?;
    let plane = FlatPlane::new(0.0, VerticalDatum::LocalArbitrary);

    let mut poses = Vec::with_capacity(nadir_rows.len());
    let mut bboxes = Vec::with_capacity(nadir_rows.len());
    let mut min_e = f64::INFINITY;
    let mut max_e = f64::NEG_INFINITY;
    let mut min_n = f64::INFINITY;
    let mut max_n = f64::NEG_INFINITY;

    for r in &nadir_rows {
        let utm = wgs84_to_utm(
            Wgs84Coord {
                lat_deg: r.lat_deg,
                lon_deg: r.lon_deg,
                alt_ellip: EllipsoidalM(r.rel_alt_m),
            },
            Some(zone),
        )?;
        let pose = FramePose {
            easting: utm.easting,
            northing: utm.northing,
            elevation_m: r.rel_alt_m,
            yaw_deg: r.yaw_deg,
            pitch_deg: r.pitch_deg,
            roll_deg: r.roll_deg,
        };
        let mut bb = compute_footprint_bbox(&intr, &pose, &plane)?;
        // Pad bounding box slightly when radial distortion widens corner FOV (k1 < 0).
        if k1 < 0.0 {
            let pad = (bb.max_e - bb.min_e).max(bb.max_n - bb.min_n) * (-k1 * 0.25).min(0.25);
            bb.min_e -= pad;
            bb.max_e += pad;
            bb.min_n -= pad;
            bb.max_n += pad;
        }
        min_e = min_e.min(bb.min_e);
        max_e = max_e.max(bb.max_e);
        min_n = min_n.min(bb.min_n);
        max_n = max_n.max(bb.max_n);
        poses.push(pose);
        bboxes.push(bb);
    }

    let width = ((max_e - min_e) / gsd_m).ceil().max(1.0) as usize;
    let height = ((max_n - min_n) / gsd_m).ceil().max(1.0) as usize;
    let spec = MosaicGridSpec {
        width,
        height,
        origin_easting: min_e,
        origin_northing: max_n,
        gsd_m,
        epsg,
    };
    let mut out = DualMosaicOutput::new(spec);
    let mut best_radial = vec![f32::INFINITY; width * height];

    let mut frames_ingested = 0_usize;
    let mut exact_peak_delta = 0.0_f32;
    let mut seen_any_peak = false;
    let mut source_peak = f32::NEG_INFINITY;
    let mut cached_frames: Vec<(u32, usize, usize, Vec<f32>, FramePose)> = Vec::new();

    for (idx, (row, (pose, bb))) in nadir_rows
        .iter()
        .zip(poses.iter().zip(bboxes.iter()))
        .enumerate()
    {
        let stem = Path::new(&row.file_name)
            .file_stem()
            .and_then(|s| s.to_str())
            .unwrap_or("frame");
        let raw_path: PathBuf = cache_dir.join(format!("{stem}_f32.raw"));
        if !raw_path.exists() {
            quarantine.push(&row.file_name, "missing_decoded_float32_cache");
            continue;
        }
        let bytes = fs::read(&raw_path)?;
        let expected = row.width * row.height * 4;
        if bytes.len() != expected {
            quarantine.push(&row.file_name, format!("bad_raw_size={}", bytes.len()));
            continue;
        }
        let mut frame = Vec::with_capacity(row.width * row.height);
        for &c in bytes.as_chunks::<4>().0 {
            let v = f32::from_le_bytes(c);
            if v.is_finite() && v > source_peak {
                source_peak = v;
                seen_any_peak = true;
            }
            frame.push(v);
        }

        if use_tiled {
            cached_frames.push((idx as u32, row.width, row.height, frame, *pose));
        } else {
            warp_frame_nearest_nadir(
                idx as u32,
                &frame,
                row.width,
                row.height,
                &intr,
                k1,
                pose,
                bb,
                &spec,
                &mut out,
                &mut best_radial,
            );
        }
        frames_ingested += 1;
    }

    if use_tiled && !cached_frames.is_empty() {
        let refs: Vec<crate::tiled_render::SourceFrameRef<'_>> = cached_frames
            .iter()
            .map(
                |(i, fw, fh, buf, pose)| crate::tiled_render::SourceFrameRef {
                    index: *i,
                    width: *fw,
                    height: *fh,
                    data: buf,
                    intrinsics: intr,
                    pose: *pose,
                    k1,
                },
            )
            .collect();
        let tiles = crate::tiled_render::render_grid_tiled(
            width,
            height,
            512,
            min_e,
            max_n,
            gsd_m,
            MEASURED_NODATA_F32,
            &refs,
            &plane,
        );
        for t in tiles {
            let tw = t.rect.width();
            for ty in 0..t.rect.height() {
                let dst_row = (t.rect.y0 + ty) * width + t.rect.x0;
                let src_row = ty * tw;
                out.measured_f32[dst_row..dst_row + tw]
                    .copy_from_slice(&t.measured[src_row..src_row + tw]);
                out.coverage_u16[dst_row..dst_row + tw]
                    .copy_from_slice(&t.coverage[src_row..src_row + tw]);
                out.source_index_u32[dst_row..dst_row + tw]
                    .copy_from_slice(&t.source_index[src_row..src_row + tw]);
                for tx in 0..tw {
                    if t.measured[src_row + tx] != MEASURED_NODATA_F32 {
                        out.qc_status_u8[dst_row + tx] = QcStatus::DirectAccepted as u8;
                        out.selection_reason_u8[dst_row + tx] =
                            SelectionReason::BestNadirCleanView as u8;
                    }
                }
            }
        }
    }

    // Fill only internal gaps in continuous raster; measured raster keeps true NoData.
    out.fill_continuous_from_measured();

    let measured_valid = out
        .measured_f32
        .iter()
        .filter(|&&v| v != MEASURED_NODATA_F32)
        .count();
    let filled = out
        .estimated_fill_mask_u8
        .iter()
        .filter(|&&m| m == 1)
        .count();
    let measured_peak = out
        .measured_f32
        .iter()
        .copied()
        .filter(|&v| v != MEASURED_NODATA_F32)
        .fold(f32::NEG_INFINITY, f32::max);
    if seen_any_peak && measured_peak.is_finite() {
        exact_peak_delta = measured_peak - source_peak;
    }

    let edges = build_strip_edges(&bboxes, 0.15);
    let comps = connected_components(bboxes.len(), &edges);

    fs::create_dir_all(run_dir)?;
    write_f32_tiff(
        &run_dir.join("orthomosaic_measured_f32.tif"),
        width,
        height,
        &out.measured_f32,
    )?;
    write_f32_tiff(
        &run_dir.join("orthomosaic_continuous_raw_f32.tif"),
        width,
        height,
        &out.continuous_f32,
    )?;
    write_u8_tiff(
        &run_dir.join("estimated_fill_mask_u8.tif"),
        width,
        height,
        &out.estimated_fill_mask_u8,
    )?;
    write_u16_tiff(
        &run_dir.join("coverage_u16.tif"),
        width,
        height,
        &out.coverage_u16,
    )?;
    write_u32_tiff(
        &run_dir.join("source_index_u32.tif"),
        width,
        height,
        &out.source_index_u32,
    )?;
    write_u8_tiff(
        &run_dir.join("qc_status_u8.tif"),
        width,
        height,
        &out.qc_status_u8,
    )?;
    write_u8_tiff(
        &run_dir.join("selection_reason_u8.tif"),
        width,
        height,
        &out.selection_reason_u8,
    )?;
    quarantine.write_json(quarantine_path)?;

    let geo_json = serde_json::json!({
        "epsg": epsg,
        "width": width,
        "height": height,
        "origin_easting": min_e,
        "origin_northing": max_n,
        "max_easting": min_e + (width as f64) * gsd_m,
        "min_northing": max_n - (height as f64) * gsd_m,
        "gsd_m": gsd_m,
        "nodata": MEASURED_NODATA_F32
    });
    fs::write(
        run_dir.join("grid_georef.json"),
        serde_json::to_string_pretty(&geo_json)?,
    )?;

    let manifest = RunManifest {
        spec_version: "v17.3".to_string(),
        run_id: run_id.to_string(),
        mode: RuntimeMode::Production,
        resampling_measured: ResamplingPolicy::Nearest,
        epsg,
        vertical_datum: "RelativeAltitudeAGL (consumer GPS, no RTK/GCP bundle adj yet)".to_string(),
        frames_ingested,
        frames_quarantined: quarantine.entries.len(),
        connected_components: comps.len(),
        cog_validated_externally: false,
        reflection_ml_status: "Experimental (disabled in baseline)".to_string(),
        sample_transfer: SampleTransferSummary {
            measured_valid_pixels: measured_valid,
            continuous_filled_pixels: filled,
            peak_delta_celsius: exact_peak_delta,
        },
    };
    manifest.write_json(&run_dir.join("run_manifest.json"))?;
    Ok(manifest)
}

#[allow(clippy::too_many_arguments)]
fn warp_frame_nearest_nadir(
    frame_idx: u32,
    frame: &[f32],
    fw: usize,
    fh: usize,
    intr: &PinholeIntrinsics,
    k1: f64,
    pose: &FramePose,
    bb: &FootprintBbox,
    spec: &MosaicGridSpec,
    out: &mut DualMosaicOutput,
    best_radial: &mut [f32],
) {
    let yaw = pose.yaw_deg.to_radians();
    let (cy, sy) = (yaw.cos(), yaw.sin());
    let dp = (pose.pitch_deg + 90.0).to_radians();
    let (cp, sp) = (dp.cos(), dp.sin());
    let dr = pose.roll_deg.to_radians();
    let (cr, sr) = (dr.cos(), dr.sin());
    let alt = pose.elevation_m.max(1.0);

    let x0 = ((bb.min_e - spec.origin_easting) / spec.gsd_m)
        .floor()
        .max(0.0) as usize;
    let x1 = ((bb.max_e - spec.origin_easting) / spec.gsd_m)
        .ceil()
        .min(spec.width as f64) as usize;
    let y0 = ((spec.origin_northing - bb.max_n) / spec.gsd_m)
        .floor()
        .max(0.0) as usize;
    let y1 = ((spec.origin_northing - bb.min_n) / spec.gsd_m)
        .ceil()
        .min(spec.height as f64) as usize;

    for gy in y0..y1 {
        let n = spec.origin_northing - (gy as f64 + 0.5) * spec.gsd_m;
        let dn = n - pose.northing;
        let row_off = gy * spec.width;
        for gx in x0..x1 {
            let e = spec.origin_easting + (gx as f64 + 0.5) * spec.gsd_m;
            let de = e - pose.easting;
            let du = -alt;
            // Exact inverse of `rotate_cam_to_enu`: yaw -> pitch -> roll -> base nadir.
            let e2 = de * cy - dn * sy;
            let n2 = de * sy + dn * cy;
            let u2 = du;
            let n1 = n2 * cp + u2 * sp;
            let u1 = -n2 * sp + u2 * cp;
            let e1 = e2;
            let e0 = e1 * cr - u1 * sr;
            let u0 = e1 * sr + u1 * cr;
            let n0 = n1;
            let rx = e0;
            let ry = -n0;
            let rz = -u0;
            if rz <= 1e-3 {
                continue;
            }
            let xn = rx / rz;
            let yn = ry / rz;
            let r2 = xn * xn + yn * yn;
            let dist_factor = 1.0 + k1 * r2;
            let u = intr.cx + xn * dist_factor * intr.fx;
            let v = intr.cy + yn * dist_factor * intr.fy;
            if u < 0.0 || v < 0.0 || u >= fw as f64 || v >= fh as f64 {
                continue;
            }
            let iu = u.floor() as usize;
            let iv = v.floor() as usize;
            let temp = frame[iv * fw + iu];
            if !temp.is_finite() {
                continue;
            }
            let out_idx = row_off + gx;
            out.coverage_u16[out_idx] = out.coverage_u16[out_idx].saturating_add(1);
            let r = ((u - intr.cx).hypot(v - intr.cy)) as f32;
            if r < best_radial[out_idx] {
                best_radial[out_idx] = r;
                out.measured_f32[out_idx] = temp;
                out.source_index_u32[out_idx] = frame_idx;
                out.qc_status_u8[out_idx] = QcStatus::DirectAccepted as u8;
                out.selection_reason_u8[out_idx] = SelectionReason::BestNadirCleanView as u8;
            }
        }
    }
}

/// Minimal RFC-4180 CSV line splitter supporting quoted fields containing commas.
fn split_csv_line(line: &str) -> Vec<String> {
    let mut fields = Vec::new();
    let mut cur = String::new();
    let mut in_quotes = false;
    let mut chars = line.chars().peekable();
    while let Some(c) = chars.next() {
        match c {
            '"' => {
                if in_quotes && chars.peek() == Some(&'"') {
                    chars.next();
                    cur.push('"');
                } else {
                    in_quotes = !in_quotes;
                }
            }
            ',' if !in_quotes => {
                fields.push(cur.trim().to_string());
                cur.clear();
            }
            _ => cur.push(c),
        }
    }
    fields.push(cur.trim().to_string());
    fields
}

fn parse_metadata_csv(path: &Path) -> Result<Vec<AerialFrameRow>> {
    let text = fs::read_to_string(path).with_context(|| format!("reading {path:?}"))?;
    let trimmed = text.trim_start_matches('\u{feff}');
    let mut lines = trimmed.lines();
    let header_line = lines.next().context("empty CSV metadata")?;
    let headers = split_csv_line(header_line);
    let col_idx: HashMap<&str, usize> = headers
        .iter()
        .enumerate()
        .map(|(i, h)| (h.as_str(), i))
        .collect();

    let need = |name: &str| -> Result<usize> {
        col_idx
            .get(name)
            .copied()
            .with_context(|| format!("missing CSV column `{name}`"))
    };
    let i_fn = need("FileName")?;
    let i_lat = need("GPSLatitude")?;
    let i_lon = need("GPSLongitude")?;
    let i_alt = need("RelativeAltitude")?;
    let i_yaw = need("GimbalYawDegree")?;
    let i_pitch = need("GimbalPitchDegree")?;
    let i_roll = need("GimbalRollDegree")?;
    let i_w = need("ImageWidth")?;
    let i_h = need("ImageHeight")?;

    let mut rows = Vec::new();
    for line in lines {
        if line.trim().is_empty() {
            continue;
        }
        let cols = split_csv_line(line);
        let parse_f = |idx: usize| -> Result<f64> {
            cols.get(idx)
                .context("short CSV row")?
                .parse::<f64>()
                .context("invalid float in CSV")
        };
        let parse_u = |idx: usize| -> Result<usize> {
            cols.get(idx)
                .context("short CSV row")?
                .parse::<usize>()
                .context("invalid int in CSV")
        };
        rows.push(AerialFrameRow {
            file_name: cols.get(i_fn).context("missing FileName")?.clone(),
            lat_deg: parse_f(i_lat)?,
            lon_deg: parse_f(i_lon)?,
            rel_alt_m: parse_f(i_alt)?,
            yaw_deg: parse_f(i_yaw)?,
            pitch_deg: parse_f(i_pitch)?,
            roll_deg: parse_f(i_roll)?,
            width: parse_u(i_w).unwrap_or(640),
            height: parse_u(i_h).unwrap_or(512),
        });
    }
    Ok(rows)
}
