# Model Artifacts Inventory (`FeatherMap v17.3` §10)

> **Policy:** No model artifact is reported as verified or pinned unless the actual file has been downloaded, license-reviewed, parity-tested, and SHA-256-hashed on disk. Placeholders below are explicitly marked `UNPINNED` — never fabricate hashes.

All model artifacts reside under `files/models/` (gitignored). The default baseline pipeline runs **CPU-only** without requiring optional ML weights.

| Artifact | Intended Role | Tier / Status | Repo / Source | Immutable Revision | Expected File | SHA-256 | License Review | Tensor / Quantization Status |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| **eLoFTR** | Optional bridge-pair matcher fallback (`--matcher hybrid` / `eloftr`) | Optional (CPU-tested path wired) | Upstream eLoFTR ONNX export | `UNPINNED` | `files/models/eloftr*.onnx` | `UNPINNED (record actual file hash locally)` | Review required before bundling | FP32/CPU verified locally when file present; skipped cleanly otherwise |
| **Depth Anything V2 Small** | Experimental **relative depth preview only** (`RelativeDepth` — never metric DSM) | Experimental | Hugging Face `depth-anything/Depth-Anything-V2-Small` | `UNPINNED` | `files/models/depth_anything_v2_small*.onnx` | `UNPINNED` | Apache-2.0 (verify model card before shipping) | Not wired as metric elevation; strictly forbidden from `ElevationSource` |
| **MINIMA-LightGlue** | Candidate cross-modal thermal feature matcher | Candidate (deferred) | Upstream MINIMA repo | `UNPINNED` | `files/models/minima_lightglue*.onnx` | `UNPINNED` | Pending verification | Requires export, ONNX opset check, parity report, and CPU benchmark |
| **AnyThermal** | Optional thermal segmentation / reflection research | Deferred (opt-in research) | Upstream AnyThermal repo | `UNPINNED` | `files/models/anythermal*.onnx` | `UNPINNED` | Pending verification | Excluded from default CPU bundle |
| **MASt3R / Fast3R** | Dense 3D pointmaps (GPU-oriented research) | Deferred (out of CPU baseline) | Upstream repos | `UNPINNED` | — | `UNPINNED` | Pending verification | Not part of CPU baseline |

## Required Acceptance Record Before Promoting Any Model
1. Exact upstream repo URL, immutable commit/tag, and download URL.
2. Actual downloaded file byte size and computed SHA-256 recorded in `files/models/` and `run_manifest.json`.
3. License & redistribution review note.
4. Exporter version, ONNX opset, input/output tensor names, shapes, dtypes, and normalization.
5. Original PyTorch vs ONNX parity report (and quantized INT8 vs FP32 degradation report if quantized).
6. Cold/warm CPU load latency, inference latency per frame/pair, and peak RSS.

## Runtime Failure Policy
- In `Production` mode, a missing required model or hash mismatch is a **typed error** — never silently substitute a mock matcher or synthetic data.
- Default SIFT + Wallis baseline remains usable with zero downloaded ML weights.
