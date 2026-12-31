mod config;
mod real_flight;
mod tiled_render;

use anyhow::{bail, Result};
use clap::Parser;
use config::{load_config, CliArgs};
use ortho_core::{
    build_strip_edges, connected_components, select_observation, CandidateObservation, Celsius,
    ImageId, QcStatus, ResamplingPolicy, RuntimeMode,
};
use real_flight::run_real_aerial_m3t;
use sensor_io::{
    write_f32_tiff, write_u16_tiff, write_u32_tiff, write_u8_tiff, DualMosaicOutput,
    MosaicGridSpec, QuarantineReport, RunManifest, SampleTransferSummary, WorkspaceLayout,
    MEASURED_NODATA_F32,
};
use std::fs;
use std::path::Path;

fn main() -> Result<()> {
    let args = CliArgs::parse();
    let mode: RuntimeMode = args.mode.into();
    let layout = WorkspaceLayout::ensure(&args.workspace_root)?;
    let default_cfg_path = layout.files_dir.join("config.toml");
    let cfg_path = args.config.as_deref().or(Some(default_cfg_path.as_path()));
    let _cfg = load_config(cfg_path)?;

    let run_dir = layout.run_output_dir(&args.run_id)?;
    let quarantine_path = layout.quarantine_dir.join("quarantined_frames.json");

    if let Some(csv_path) = args.metadata_csv.as_deref() {
        let cache_dir = args
            .decoded_cache
            .unwrap_or_else(|| layout.cache_dir.join("decoded_ir"));
        let manifest = run_real_aerial_m3t(
            csv_path,
            &cache_dir,
            &run_dir,
            &quarantine_path,
            &args.run_id,
            args.gsd,
            args.fx,
            args.k1,
            args.tiled,
        )?;
        println!(
            "Helio Map v1.0 real M3T mosaic complete -> {:?} (ingested={}, quarantined={}, comps={}, valid={}, filled={}, peak_delta={:+.3}°C)",
            run_dir,
            manifest.frames_ingested,
            manifest.frames_quarantined,
            manifest.connected_components,
            manifest.sample_transfer.measured_valid_pixels,
            manifest.sample_transfer.continuous_filled_pixels,
            manifest.sample_transfer.peak_delta_celsius
        );
        return Ok(());
    }

    let quarantine = QuarantineReport::default();
    let input_frames = collect_input_images(&layout.inputs_dir)?;
    if input_frames.is_empty() && mode == RuntimeMode::Production {
        quarantine.write_json(&quarantine_path)?;
        bail!(
            "No input R-JPEG frames found in {:?}. Place DJI M3T frames in files/inputs/ \
             or pass `--metadata-csv` for real aerial stitching, or `--mode test`.",
            layout.inputs_dir
        );
    }

    let (output, manifest) = if mode == RuntimeMode::Test {
        let (tiles, mpx_s, det) = tiled_render::run_tiled_self_benchmark();
        println!(
            "Tiled 512x512 Rust renderer bench: tiles={tiles}, throughput={mpx_s:.2} Mpx/s, deterministic={det}"
        );
        run_synthetic_vertical_slice(&args.run_id, &run_dir)?
    } else {
        // Automatically invoke the unified sidecar pipeline on `files/inputs/`.
        let pipeline = args
            .workspace_root
            .join("sidecars")
            .join("heliomap_pipeline.py");
        if !pipeline.exists() {
            quarantine.write_json(&quarantine_path)?;
            bail!(
                "Found {} frame(s) in {:?}, but {:?} is missing. Pass `--metadata-csv` or restore sidecars/heliomap_pipeline.py.",
                input_frames.len(),
                layout.inputs_dir,
                pipeline
            );
        }
        let status = std::process::Command::new("python")
            .arg(&pipeline)
            .arg("--input-dir")
            .arg(&layout.inputs_dir)
            .arg("--run-id")
            .arg(&args.run_id)
            .arg("--gsd")
            .arg(args.gsd.to_string())
            .arg("--fx")
            .arg(args.fx.to_string())
            .arg(format!("--k1={}", args.k1))
            .status()?;
        if !status.success() {
            bail!(
                "Automatic pipeline exited with status {:?} on {} frame(s) in {:?}.",
                status.code(),
                input_frames.len(),
                layout.inputs_dir
            );
        }
        return Ok(());
    };

    write_dual_bundle(&run_dir, &output)?;
    quarantine.write_json(&quarantine_path)?;
    manifest.write_json(&run_dir.join("run_manifest.json"))?;

    println!(
        "Helio Map v1.0 vertical slice complete -> {:?} (valid={}, filled={}, peak_delta={:+.3}°C)",
        run_dir,
        manifest.sample_transfer.measured_valid_pixels,
        manifest.sample_transfer.continuous_filled_pixels,
        manifest.sample_transfer.peak_delta_celsius
    );
    Ok(())
}

fn collect_input_images(inputs_dir: &Path) -> Result<Vec<std::path::PathBuf>> {
    let mut out = Vec::new();
    for entry in fs::read_dir(inputs_dir)? {
        let path = entry?.path();
        let is_jpg = path
            .extension()
            .and_then(|e| e.to_str())
            .map(|e| e.eq_ignore_ascii_case("jpg") || e.eq_ignore_ascii_case("jpeg"))
            .unwrap_or(false);
        if is_jpg {
            out.push(path);
        }
    }
    out.sort();
    Ok(out)
}

fn run_synthetic_vertical_slice(
    run_id: &str,
    _run_dir: &Path,
) -> Result<(DualMosaicOutput, RunManifest)> {
    let spec = MosaicGridSpec {
        width: 64,
        height: 32,
        origin_easting: 776_000.0,
        origin_northing: 1_435_000.0,
        gsd_m: 0.05,
        epsg: 32643,
    };
    let mut out = DualMosaicOutput::new(spec);
    let injected_peak = 55.25_f32;
    let mut measured_valid = 0_usize;

    for y in 4..28 {
        for x in 4..60 {
            // Leave an intentional 2x2 internal gap to prove measured=NoData vs continuous=filled.
            if (x == 30 || x == 31) && (y == 16 || y == 17) {
                continue;
            }
            let val = if x == 20 && y == 12 {
                injected_peak
            } else {
                30.0 + (x as f32) * 0.05
            };
            let candidates = [
                CandidateObservation {
                    image_id: ImageId(0),
                    value: Celsius(val),
                    radial_dist_px: (x as f32 - 24.0).abs(),
                    contaminated: false,
                    contamination_class: ortho_core::ContaminationClass::Clean,
                    reflection_probability: 0.0,
                    score: None,
                },
                CandidateObservation {
                    image_id: ImageId(1),
                    value: Celsius(val - 0.1),
                    radial_dist_px: (x as f32 - 40.0).abs(),
                    contaminated: false,
                    contamination_class: ortho_core::ContaminationClass::Clean,
                    reflection_probability: 0.0,
                    score: None,
                },
            ];
            if let Some(sel) = select_observation(&candidates) {
                let idx = y * spec.width + x;
                out.measured_f32[idx] = sel.value.0;
                out.coverage_u16[idx] = candidates.len() as u16;
                out.source_index_u32[idx] = sel.source_image.0;
                out.qc_status_u8[idx] = sel.qc_status as u8;
                out.selection_reason_u8[idx] = sel.reason as u8;
                measured_valid += 1;
            }
        }
    }

    out.fill_continuous_from_measured();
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

    let edges = build_strip_edges(
        &[
            ortho_core::FootprintBbox {
                min_e: 0.0,
                min_n: 0.0,
                max_e: 2.0,
                max_n: 2.0,
            },
            ortho_core::FootprintBbox {
                min_e: 1.0,
                min_n: 0.0,
                max_e: 3.0,
                max_n: 2.0,
            },
        ],
        0.15,
    );
    let comps = connected_components(2, &edges);

    let manifest = RunManifest {
        spec_version: "v17.3".to_string(),
        run_id: run_id.to_string(),
        mode: RuntimeMode::Test,
        resampling_measured: ResamplingPolicy::Nearest,
        epsg: spec.epsg,
        vertical_datum: "LocalArbitrary".to_string(),
        frames_ingested: 2,
        frames_quarantined: 0,
        connected_components: comps.len(),
        cog_validated_externally: false,
        reflection_ml_status: "Experimental (disabled in baseline)".to_string(),
        sample_transfer: SampleTransferSummary {
            measured_valid_pixels: measured_valid,
            continuous_filled_pixels: filled,
            peak_delta_celsius: measured_peak - injected_peak,
        },
    };
    let _ = QcStatus::DirectAccepted;
    Ok((out, manifest))
}

fn write_dual_bundle(run_dir: &Path, out: &DualMosaicOutput) -> Result<()> {
    let w = out.spec.width;
    let h = out.spec.height;
    write_f32_tiff(
        &run_dir.join("orthomosaic_measured_f32.tif"),
        w,
        h,
        &out.measured_f32,
    )?;
    write_f32_tiff(
        &run_dir.join("orthomosaic_continuous_raw_f32.tif"),
        w,
        h,
        &out.continuous_f32,
    )?;
    write_u8_tiff(
        &run_dir.join("estimated_fill_mask_u8.tif"),
        w,
        h,
        &out.estimated_fill_mask_u8,
    )?;
    write_u16_tiff(&run_dir.join("coverage_u16.tif"), w, h, &out.coverage_u16)?;
    write_u32_tiff(
        &run_dir.join("source_index_u32.tif"),
        w,
        h,
        &out.source_index_u32,
    )?;
    write_u8_tiff(&run_dir.join("qc_status_u8.tif"), w, h, &out.qc_status_u8)?;
    write_u8_tiff(
        &run_dir.join("selection_reason_u8.tif"),
        w,
        h,
        &out.selection_reason_u8,
    )?;
    Ok(())
}
