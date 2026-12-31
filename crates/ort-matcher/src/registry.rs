//! Explicit ONNX model registry specs for optional learned matchers & depth/mask models.
//! Artifacts are NOT bundled and fail explicitly in Production mode if missing or mismatched.

use crate::ModelSpec;
use std::path::Path;

/// Returns the versioned catalog of optional v17.3 ONNX models under `files/models/`.
pub fn builtin_model_specs(models_dir: &Path) -> Vec<ModelSpec> {
    vec![
        ModelSpec {
            name: "minima-lightglue".to_string(),
            path: models_dir.join("minima_lightglue.onnx"),
            expected_sha256: "UNPINNED_SUPPLY_SHA256".to_string(),
            license: "Apache-2.0".to_string(),
            experimental: false,
        },
        ModelSpec {
            name: "eloftr".to_string(),
            path: models_dir.join("eloftr.onnx"),
            expected_sha256: "a2cbdcfef0ddb5cdab062ae34bf7b09da6cac79baf97fc5155033c8cb1eab602"
                .to_string(),
            license: "Apache-2.0".to_string(),
            experimental: false,
        },
        ModelSpec {
            name: "depth-anything-v2-small".to_string(),
            path: models_dir.join("depth_anything_v2_small.onnx"),
            expected_sha256: "fcf51f1b230362b28690bb9d1809bf0431f29cad20534e3f589bd7285547f20d"
                .to_string(),
            license: "Apache-2.0".to_string(),
            experimental: true, // relative depth ONLY — never metric elevation!
        },
        ModelSpec {
            name: "anythermal-reflection".to_string(),
            path: models_dir.join("anythermal_reflection.onnx"),
            expected_sha256: "UNPINNED_SUPPLY_SHA256".to_string(),
            license: "Verify before shipping".to_string(),
            experimental: true, // requires labeled glare/reflection dataset
        },
    ]
}
