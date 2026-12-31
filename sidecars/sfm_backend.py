"""Plug-and-play external 6-DOF SfM geometry backend adapter for Helio Map v1.0.

Supports importing calibrated 6-DOF camera poses and intrinsics (Brown-Conrady)
from COLMAP (`cameras.txt` / `images.txt`) so Helio Map can project untouched
raw radiometric °C pixels onto externally solved geometry without modifying
temperature values.

Honesty rule:
- Never falls back silently when an external engine is requested but missing.
- Clearly reports availability via `detect_sfm_backends()`.
"""

from __future__ import annotations

import math
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

import numpy as np


@dataclass(frozen=True)
class ColmapCamera:
    camera_id: int
    model: str
    width: int
    height: int
    params: tuple[float, ...]


@dataclass(frozen=True)
class ColmapPose:
    image_id: int
    name: str
    camera_id: int
    quat_wxyz: tuple[float, float, float, float]
    tvec_xyz: tuple[float, float, float]

    def rotation_w2c(self) -> np.ndarray:
        """Convert COLMAP Hamilton quaternion (w, x, y, z) to world-to-camera SO(3)."""
        w, x, y, z = self.quat_wxyz
        n = math.sqrt(w * w + x * x + y * y + z * z)
        if n < 1e-12:
            raise ValueError(f"Zero-norm quaternion for image {self.name}")
        w, x, y, z = w / n, x / n, y / n, z / n
        return np.array(
            [
                [1.0 - 2.0 * (y * y + z * z), 2.0 * (x * y - z * w), 2.0 * (x * z + y * w)],
                [2.0 * (x * y + z * w), 1.0 - 2.0 * (x * x + z * z), 2.0 * (y * z - x * w)],
                [2.0 * (x * z - y * w), 2.0 * (y * z + x * w), 1.0 - 2.0 * (x * x + y * y)],
            ],
            dtype=np.float64,
        )

    def camera_center_world(self) -> np.ndarray:
        """World-space camera center: C = -R^T t."""
        r = self.rotation_w2c()
        t = np.array(self.tvec_xyz, dtype=np.float64)
        return -r.T @ t


def detect_sfm_backends() -> dict[str, str | None]:
    """Return paths to available external SfM binaries (None if not installed)."""
    return {
        "colmap": shutil.which("colmap") or shutil.which("colmap.exe"),
        "opensfm": shutil.which("opensfm_run_all") or shutil.which("opensfm"),
        "odm": shutil.which("odm") or shutil.which("run.sh"),
    }


def parse_colmap_cameras_txt(path: Path) -> dict[int, ColmapCamera]:
    """Parse COLMAP `cameras.txt` into a map of camera_id -> ColmapCamera."""
    cameras: dict[int, ColmapCamera] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        parts = s.split()
        if len(parts) < 5:
            continue
        cid = int(parts[0])
        cameras[cid] = ColmapCamera(
            camera_id=cid,
            model=parts[1],
            width=int(parts[2]),
            height=int(parts[3]),
            params=tuple(float(v) for v in parts[4:]),
        )
    return cameras


def parse_colmap_images_txt(path: Path) -> dict[str, ColmapPose]:
    """Parse COLMAP `images.txt` into a map of image filename -> ColmapPose."""
    poses: dict[str, ColmapPose] = {}
    lines = [
        ln.strip()
        for ln in path.read_text(encoding="utf-8").splitlines()
        if ln.strip() and not ln.strip().startswith("#")
    ]
    # COLMAP images.txt stores 2 lines per image: pose header, then 2D points row.
    for idx in range(0, len(lines), 2):
        parts = lines[idx].split()
        if len(parts) < 10:
            continue
        pose = ColmapPose(
            image_id=int(parts[0]),
            quat_wxyz=(float(parts[1]), float(parts[2]), float(parts[3]), float(parts[4])),
            tvec_xyz=(float(parts[5]), float(parts[6]), float(parts[7])),
            camera_id=int(parts[8]),
            name=Path(parts[9]).name,
        )
        poses[pose.name] = pose
    return poses


def run_colmap_sfm(image_dir: Path, work_dir: Path, colmap_exe: str | None = None) -> tuple[dict[int, ColmapCamera], dict[str, ColmapPose]]:
    """Run COLMAP automatic sparse 6-DOF SfM and parse resulting cameras/poses.

    Raises RuntimeError clearly if COLMAP is missing or fails (no silent fallback).
    """
    exe = colmap_exe or detect_sfm_backends().get("colmap")
    if not exe:
        raise RuntimeError(
            "COLMAP binary not found on PATH. Install COLMAP or use --geometry-backend internal."
        )
    work_dir.mkdir(parents=True, exist_ok=True)
    db = work_dir / "database.db"
    sparse_dir = work_dir / "sparse"
    sparse_dir.mkdir(exist_ok=True)

    cmds = [
        [exe, "feature_extractor", "--database_path", str(db), "--image_path", str(image_dir),
         "--ImageReader.camera_model", "OPENCV", "--ImageReader.single_camera", "1"],
        [exe, "exhaustive_matcher", "--database_path", str(db)],
        [exe, "mapper", "--database_path", str(db), "--image_path", str(image_dir), "--output_path", str(sparse_dir)],
    ]
    for cmd in cmds:
        res = subprocess.run(cmd, capture_output=True, text=True)
        if res.returncode != 0:
            raise RuntimeError(f"COLMAP step failed ({cmd[1]}): {res.stderr[-400:] or res.stdout[-400:]}")

    model_dir = sparse_dir / "0"
    txt_dir = work_dir / "sparse_txt"
    txt_dir.mkdir(exist_ok=True)
    conv = subprocess.run(
        [exe, "model_converter", "--input_path", str(model_dir), "--output_path", str(txt_dir), "--output_type", "TXT"],
        capture_output=True, text=True,
    )
    if conv.returncode != 0:
        raise RuntimeError(f"COLMAP model_converter failed: {conv.stderr[-400:] or conv.stdout[-400:]}")

    return parse_colmap_cameras_txt(txt_dir / "cameras.txt"), parse_colmap_images_txt(txt_dir / "images.txt")
