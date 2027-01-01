"""CPU-first compute backend selection, optional GPU acceleration, and deterministic tiling.

Design rules:
- CPU is always the primary, guaranteed execution path and default focus.
- GPU acceleration (ONNX Runtime CUDA/DirectML, optional CuPy, optional OpenCV CUDA)
  is probed safely and enabled only when actually present and functional.
- All tile partitions are deterministic row-major rectangles matching `ortho_core::tiler`.
"""

from __future__ import annotations

import os
from dataclasses import asdict, dataclass
from typing import Optional


@dataclass(frozen=True)
class TileRect:
    index: int
    x0: int
    y0: int
    x1: int
    y1: int


@dataclass(frozen=True)
class ComputeBackendInfo:
    requested: str
    active_device: str  # "cpu" | "cuda" | "directml"
    cpu_cores: int
    recommended_workers: int
    ort_providers: tuple[str, ...]
    cupy_available: bool
    opencv_cuda_devices: int
    torch_cuda_available: bool
    note: str

    def to_dict(self) -> dict:
        data = asdict(self)
        data["ort_providers"] = list(self.ort_providers)
        return data


def _probe_cupy() -> bool:
    try:
        import cupy as cp  # type: ignore

        return int(cp.cuda.runtime.getDeviceCount()) > 0
    except Exception:
        return False


def _probe_opencv_cuda() -> int:
    try:
        import cv2  # type: ignore

        if hasattr(cv2, "cuda") and hasattr(cv2.cuda, "getCudaEnabledDeviceCount"):
            return int(cv2.cuda.getCudaEnabledDeviceCount())
    except Exception:
        pass
    return 0


def _probe_torch_cuda() -> bool:
    try:
        import torch  # type: ignore

        return bool(torch.cuda.is_available())
    except Exception:
        return False


def _probe_ort_providers() -> tuple[str, ...]:
    try:
        import onnxruntime as ort  # type: ignore

        avail = list(ort.get_available_providers())
        return tuple(avail) if avail else ("CPUExecutionProvider",)
    except Exception:
        return ("CPUExecutionProvider",)


def select_compute_backend(device: str = "auto", requested_workers: int = 0) -> ComputeBackendInfo:
    """Resolve CPU-first compute backend with optional parallelized GPU support."""
    req = (device or "auto").strip().lower()
    if req not in ("auto", "cpu", "gpu", "cuda", "directml"):
        req = "auto"

    cpu_cores = max(1, int(os.cpu_count() or 1))
    workers = int(requested_workers) if int(requested_workers) > 0 else max(1, min(cpu_cores, 16))

    if req == "cpu":
        return ComputeBackendInfo(
            requested=req,
            active_device="cpu",
            cpu_cores=cpu_cores,
            recommended_workers=workers,
            ort_providers=("CPUExecutionProvider",),
            cupy_available=False,
            opencv_cuda_devices=0,
            torch_cuda_available=False,
            note="CPU-only mode explicitly selected (primary baseline).",
        )

    avail_ort = _probe_ort_providers()
    has_cupy = _probe_cupy()
    cv_cuda = _probe_opencv_cuda()
    torch_cuda = _probe_torch_cuda()

    ordered_ort: list[str] = []
    active = "cpu"
    if req in ("auto", "gpu", "cuda") and "CUDAExecutionProvider" in avail_ort:
        ordered_ort.append("CUDAExecutionProvider")
        active = "cuda"
    if req in ("auto", "gpu", "directml") and "DmlExecutionProvider" in avail_ort:
        ordered_ort.append("DmlExecutionProvider")
        if active == "cpu":
            active = "directml"
    ordered_ort.append("CPUExecutionProvider")

    if active == "cpu" and req in ("auto", "gpu", "cuda") and (has_cupy or cv_cuda > 0 or torch_cuda):
        active = "cuda"

    if req in ("gpu", "cuda", "directml") and active == "cpu":
        note = f"GPU requested ('{req}') but no usable CUDA/DirectML runtime detected; running CPU baseline."
    elif active == "cpu":
        note = "CPU primary path active (no GPU accelerator detected)."
    else:
        note = f"Optional GPU acceleration available ({active}); CPU path remains primary baseline & fallback."

    return ComputeBackendInfo(
        requested=req,
        active_device=active,
        cpu_cores=cpu_cores,
        recommended_workers=workers,
        ort_providers=tuple(ordered_ort),
        cupy_available=has_cupy,
        opencv_cuda_devices=cv_cuda,
        torch_cuda_available=torch_cuda,
        note=note,
    )


def build_tile_grid(width: int, height: int, tile_size: int = 512) -> list[TileRect]:
    """Generate deterministic non-overlapping row-major tiles matching `ortho_core::tiler`."""
    if width <= 0 or height <= 0 or tile_size <= 0:
        return []
    tiles: list[TileRect] = []
    idx = 0
    y0 = 0
    while y0 < height:
        y1 = min(height, y0 + tile_size)
        x0 = 0
        while x0 < width:
            x1 = min(width, x0 + tile_size)
            tiles.append(TileRect(index=idx, x0=x0, y0=y0, x1=x1, y1=y1))
            idx += 1
            x0 = x1
        y0 = y1
    return tiles


def configure_cpu_threads(num_threads: Optional[int] = None) -> None:
    """Prevent OpenCV/BLAS thread oversubscription when using ThreadPoolExecutor."""
    try:
        import cv2  # type: ignore

        cv2.setNumThreads(1)
    except Exception:
        pass
    if num_threads is not None and num_threads > 0:
        for env_key in ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS"):
            os.environ.setdefault(env_key, str(max(1, int(num_threads))))


def project_and_distort_gpu_optional(
    we,
    wn,
    surface_z,
    cam_center,
    rw2c,
    cx: float,
    cy: float,
    fx: float,
    fy: float,
    k1: float,
    k2: float,
    p1: float,
    p2: float,
    k3: float,
    use_gpu: bool = False,
):
    """Project ENU ground grid -> distorted (u, v, valid) with optional CuPy GPU kernel.

    Returns NumPy arrays `(u, v, valid)` identical to the CPU Brown-Conrady path.
    Always falls back cleanly to CPU NumPy if CuPy/CUDA is unavailable or fails.
    """
    if use_gpu:
        try:
            import cupy as cp  # type: ignore
            import numpy as np

            we_g = cp.asarray(we, dtype=cp.float64)
            wn_g = cp.asarray(wn, dtype=cp.float64)
            sz_g = cp.asarray(surface_z, dtype=cp.float64)
            de = we_g - float(cam_center[0])
            dn = wn_g - float(cam_center[1])
            dz = sz_g - float(cam_center[2])
            r = cp.asarray(rw2c, dtype=cp.float64)
            pcx = r[0, 0] * de + r[0, 1] * dn + r[0, 2] * dz
            pcy = r[1, 0] * de + r[1, 1] * dn + r[1, 2] * dz
            pcz = r[2, 0] * de + r[2, 1] * dn + r[2, 2] * dz
            front = pcz > 1.0
            inv_z = cp.where(front, 1.0 / cp.maximum(pcz, 1.0), 0.0)
            xu = pcx * inv_z
            yu = pcy * inv_z
            r2 = xu * xu + yu * yu
            r4 = r2 * r2
            r6 = r4 * r2
            deriv = 1.0 + 3.0 * k1 * r2 + 5.0 * k2 * r4 + 7.0 * k3 * r6
            rad = 1.0 + k1 * r2 + k2 * r4 + k3 * r6
            xd = xu * rad + 2.0 * p1 * xu * yu + p2 * (r2 + 2.0 * xu * xu)
            yd = yu * rad + p1 * (r2 + 2.0 * yu * yu) + 2.0 * p2 * xu * yu
            u = cx + xd * fx
            v = cy + yd * fy
            valid = front & (deriv > 0.0) & cp.isfinite(u) & cp.isfinite(v)
            return np.asarray(cp.asnumpy(u)), np.asarray(cp.asnumpy(v)), np.asarray(cp.asnumpy(valid))
        except Exception:
            pass

    import numpy as np

    de = we - float(cam_center[0])
    dn = wn - float(cam_center[1])
    dz = surface_z - float(cam_center[2])
    pcx = rw2c[0, 0] * de + rw2c[0, 1] * dn + rw2c[0, 2] * dz
    pcy = rw2c[1, 0] * de + rw2c[1, 1] * dn + rw2c[1, 2] * dz
    pcz = rw2c[2, 0] * de + rw2c[2, 1] * dn + rw2c[2, 2] * dz
    front = pcz > 1.0
    inv_z = np.where(front, 1.0 / np.maximum(pcz, 1.0), 0.0)
    xu = pcx * inv_z
    yu = pcy * inv_z
    r2 = xu * xu + yu * yu
    r4 = r2 * r2
    r6 = r4 * r2
    deriv = 1.0 + 3.0 * k1 * r2 + 5.0 * k2 * r4 + 7.0 * k3 * r6
    rad = 1.0 + k1 * r2 + k2 * r4 + k3 * r6
    xd = xu * rad + 2.0 * p1 * xu * yu + p2 * (r2 + 2.0 * xu * xu)
    yd = yu * rad + p1 * (r2 + 2.0 * yu * yu) + 2.0 * p2 * xu * yu
    u = cx + xd * fx
    v = cy + yd * fy
    valid = front & (deriv > 0.0) & np.isfinite(u) & np.isfinite(v)
    return u, v, valid
