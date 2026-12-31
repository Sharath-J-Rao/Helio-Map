use crate::error::SensorIoError;
use ortho_core::QcStatus;
use std::fs::File;
use std::io::BufWriter;
use std::path::Path;
use tiff::encoder::{colortype, TiffEncoder};

/// Authoritative NoData sentinel for `orthomosaic_measured_f32.tif`.
pub const MEASURED_NODATA_F32: f32 = -9999.0;

/// Grid specification for the output orthomosaic rasters.
#[derive(Debug, Clone, Copy)]
pub struct MosaicGridSpec {
    pub width: usize,
    pub height: usize,
    pub origin_easting: f64,
    pub origin_northing: f64,
    pub gsd_m: f64,
    pub epsg: u32,
}

/// Defensible dual-raster bundle per FeatherMap v17.3 architectural decision:
/// - `measured_f32`: true NoData where no QC-eligible direct sample exists (default for stats).
/// - `continuous_f32`: AOI-complete raster with local constrained fill.
/// - `estimated_fill_mask_u8`: `1` where filled, `0` where direct measurement.
#[derive(Debug, Clone)]
pub struct DualMosaicOutput {
    pub spec: MosaicGridSpec,
    pub measured_f32: Vec<f32>,
    pub continuous_f32: Vec<f32>,
    pub estimated_fill_mask_u8: Vec<u8>,
    pub coverage_u16: Vec<u16>,
    pub source_index_u32: Vec<u32>,
    pub qc_status_u8: Vec<u8>,
    pub selection_reason_u8: Vec<u8>,
}

impl DualMosaicOutput {
    pub fn new(spec: MosaicGridSpec) -> Self {
        let len = spec.width.saturating_mul(spec.height);
        Self {
            spec,
            measured_f32: vec![MEASURED_NODATA_F32; len],
            continuous_f32: vec![MEASURED_NODATA_F32; len],
            estimated_fill_mask_u8: vec![0u8; len],
            coverage_u16: vec![0u16; len],
            source_index_u32: vec![u32::MAX; len],
            qc_status_u8: vec![QcStatus::NoDataOutsideAoi as u8; len],
            selection_reason_u8: vec![0u8; len],
        }
    }

    /// Completes internal holes in `continuous_f32` via deterministic nearest-measured fill,
    /// leaving `measured_f32` untouched with true NoData and flagging every filled pixel.
    pub fn fill_continuous_from_measured(&mut self) {
        let w = self.spec.width;
        let h = self.spec.height;
        self.continuous_f32.copy_from_slice(&self.measured_f32);

        for y in 0..h {
            for x in 0..w {
                let idx = y * w + x;
                let v = self.measured_f32[idx];
                if v.is_finite() && (v - MEASURED_NODATA_F32).abs() >= 1e-3 {
                    self.estimated_fill_mask_u8[idx] = 0;
                    continue;
                }
                if let Some(fill) = self.find_nearest_measured(x, y, 8) {
                    self.continuous_f32[idx] = fill;
                    self.estimated_fill_mask_u8[idx] = 1;
                    self.qc_status_u8[idx] = QcStatus::EstimatedFill as u8;
                    self.selection_reason_u8[idx] = 3;
                }
            }
        }
    }

    fn find_nearest_measured(&self, cx: usize, cy: usize, max_r: usize) -> Option<f32> {
        let w = self.spec.width;
        let h = self.spec.height;
        for r in 1..=max_r {
            let x_min = cx.saturating_sub(r);
            let x_max = (cx + r).min(w.saturating_sub(1));
            let y_min = cy.saturating_sub(r);
            let y_max = (cy + r).min(h.saturating_sub(1));
            let mut sum = 0.0_f64;
            let mut count = 0_usize;
            for y in y_min..=y_max {
                for x in x_min..=x_max {
                    let v = self.measured_f32[y * w + x];
                    if v.is_finite() && (v - MEASURED_NODATA_F32).abs() >= 1e-3 {
                        sum += f64::from(v);
                        count += 1;
                    }
                }
            }
            if count > 0 {
                return Some((sum / count as f64) as f32);
            }
        }
        None
    }
}

pub fn write_f32_tiff(
    path: &Path,
    width: usize,
    height: usize,
    data: &[f32],
) -> Result<(), SensorIoError> {
    let expected = width.saturating_mul(height);
    if data.len() != expected {
        return Err(SensorIoError::BufferLengthMismatch {
            expected,
            actual: data.len(),
        });
    }
    let file = BufWriter::new(File::create(path)?);
    let mut enc = TiffEncoder::new(file)?;
    enc.write_image::<colortype::Gray32Float>(width as u32, height as u32, data)?;
    Ok(())
}

pub fn write_u8_tiff(
    path: &Path,
    width: usize,
    height: usize,
    data: &[u8],
) -> Result<(), SensorIoError> {
    let expected = width.saturating_mul(height);
    if data.len() != expected {
        return Err(SensorIoError::BufferLengthMismatch {
            expected,
            actual: data.len(),
        });
    }
    let file = BufWriter::new(File::create(path)?);
    let mut enc = TiffEncoder::new(file)?;
    enc.write_image::<colortype::Gray8>(width as u32, height as u32, data)?;
    Ok(())
}

pub fn write_u16_tiff(
    path: &Path,
    width: usize,
    height: usize,
    data: &[u16],
) -> Result<(), SensorIoError> {
    let expected = width.saturating_mul(height);
    if data.len() != expected {
        return Err(SensorIoError::BufferLengthMismatch {
            expected,
            actual: data.len(),
        });
    }
    let file = BufWriter::new(File::create(path)?);
    let mut enc = TiffEncoder::new(file)?;
    enc.write_image::<colortype::Gray16>(width as u32, height as u32, data)?;
    Ok(())
}

pub fn write_u32_tiff(
    path: &Path,
    width: usize,
    height: usize,
    data: &[u32],
) -> Result<(), SensorIoError> {
    let expected = width.saturating_mul(height);
    if data.len() != expected {
        return Err(SensorIoError::BufferLengthMismatch {
            expected,
            actual: data.len(),
        });
    }
    let file = BufWriter::new(File::create(path)?);
    let mut enc = TiffEncoder::new(file)?;
    enc.write_image::<colortype::Gray32>(width as u32, height as u32, data)?;
    Ok(())
}
