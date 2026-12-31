use crate::error::SensorIoError;
use ortho_core::{Celsius, RawSensorDn};
use serde::{Deserialize, Serialize};

const KELVIN_ZERO_C: f64 = 273.15;

/// Explicit FLIR Planck radiation calibration parameters.
/// All fields must come from camera metadata / user calibration — never guessed.
#[derive(Debug, Clone, Copy, PartialEq, Serialize, Deserialize)]
pub struct FlirCalibrationParams {
    pub planck_r1: f64,
    pub planck_r2: f64,
    pub planck_b: f64,
    pub planck_f: f64,
    pub planck_o: f64,
    /// Surface emissivity in `(0.0, 1.0]`.
    pub emissivity: f64,
    /// Reflected apparent temperature (°C).
    pub reflected_temp_c: f64,
}

impl FlirCalibrationParams {
    pub fn validate(&self) -> Result<(), SensorIoError> {
        if !(0.0 < self.emissivity && self.emissivity <= 1.0) {
            return Err(SensorIoError::InvalidCalibrationParam {
                name: "emissivity",
                value: self.emissivity,
            });
        }
        if self.planck_r1 <= 0.0 || !self.planck_r1.is_finite() {
            return Err(SensorIoError::InvalidCalibrationParam {
                name: "planck_r1",
                value: self.planck_r1,
            });
        }
        if self.planck_r2 <= 0.0 || !self.planck_r2.is_finite() {
            return Err(SensorIoError::InvalidCalibrationParam {
                name: "planck_r2",
                value: self.planck_r2,
            });
        }
        if self.planck_b <= 0.0 || !self.planck_b.is_finite() {
            return Err(SensorIoError::InvalidCalibrationParam {
                name: "planck_b",
                value: self.planck_b,
            });
        }
        if !self.planck_f.is_finite() {
            return Err(SensorIoError::InvalidCalibrationParam {
                name: "planck_f",
                value: self.planck_f,
            });
        }
        if !self.planck_o.is_finite() {
            return Err(SensorIoError::InvalidCalibrationParam {
                name: "planck_o",
                value: self.planck_o,
            });
        }
        if !self.reflected_temp_c.is_finite() || self.reflected_temp_c <= -KELVIN_ZERO_C {
            return Err(SensorIoError::InvalidCalibrationParam {
                name: "reflected_temp_c",
                value: self.reflected_temp_c,
            });
        }
        Ok(())
    }

    /// Converts a single raw 16-bit FLIR sensor DN value into calibrated [`Celsius`].
    /// Applies surface emissivity and reflected-apparent-temperature compensation.
    pub fn raw_dn_to_celsius(&self, dn: RawSensorDn) -> Result<Celsius, SensorIoError> {
        self.validate()?;
        let t_refl_k = self.reflected_temp_c + KELVIN_ZERO_C;
        let denom_refl = self.planck_r2 * ((self.planck_b / t_refl_k).exp() - self.planck_f);
        if denom_refl == 0.0 || !denom_refl.is_finite() {
            return Err(SensorIoError::InvalidCalibrationParam {
                name: "reflected_radiance_denom",
                value: denom_refl,
            });
        }
        let raw_refl = self.planck_r1 / denom_refl - self.planck_o;

        let raw_obj = (f64::from(dn.0) - (1.0 - self.emissivity) * raw_refl) / self.emissivity;
        let obj_denom = self.planck_r2 * (raw_obj + self.planck_o);
        if obj_denom == 0.0 || !obj_denom.is_finite() {
            return Err(SensorIoError::InvalidCalibrationParam {
                name: "object_radiance_denom",
                value: obj_denom,
            });
        }
        let inside_ln = self.planck_r1 / obj_denom + self.planck_f;
        if inside_ln <= 0.0 || !inside_ln.is_finite() {
            return Err(SensorIoError::InvalidCalibrationParam {
                name: "radiance_log_arg",
                value: inside_ln,
            });
        }
        let ln_val = inside_ln.ln();
        if ln_val <= 0.0 || !ln_val.is_finite() {
            return Err(SensorIoError::InvalidCalibrationParam {
                name: "radiance_ln",
                value: ln_val,
            });
        }
        let temp_k = self.planck_b / ln_val;
        Ok(Celsius((temp_k - KELVIN_ZERO_C) as f32))
    }

    /// Converts an entire 16-bit raw FLIR buffer to `Float32` degrees Celsius.
    pub fn convert_buffer(&self, raw: &[RawSensorDn]) -> Result<Vec<f32>, SensorIoError> {
        self.validate()?;
        let mut out = Vec::with_capacity(raw.len());
        for &dn in raw {
            out.push(self.raw_dn_to_celsius(dn)?.0);
        }
        Ok(out)
    }
}
