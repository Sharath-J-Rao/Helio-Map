"""Lightweight unit tests for Helio Map Python production helpers (no SDK/data required)."""

import sys
import unittest
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "sidecars"))

from heliomap_pipeline import (
    apply_wallis_filter,
    decoded_frame_path,
    save_preview,
    build_pitch_roll_matrix,
    build_r_c2w,
    detect_periodic_shift_risk,
    matching_image_from_temperature,
    settings_hash,
    undistort_norm,
)
from sfm_backend import parse_colmap_cameras_txt, parse_colmap_images_txt
from geometry3d import (build_sparse_height_grid, intersect_rays_with_surface,
                         sample_surface_height, triangulate_tie_points)
from calibration_memory import evaluate_quality_gates, load_profile, suggest_next_settings, update_profile_from_manifest
from radiometric_decoder import decode_tiff, write_float32_cache


class TestPipelineHelpers(unittest.TestCase):
    def test_sparse_3d_triangulates_known_point(self):
        centers = np.array([[0.0, 0.0, 10.0], [1.0, 0.0, 10.0]])
        rotations = [build_r_c2w(0.0), build_r_c2w(0.0)]
        xyz, stats = triangulate_tie_points(centers, rotations, np.array([0]), np.array([1]),
            np.array([[0.05, 0.0]]), np.array([[-0.05, 0.0]]), max_ray_gap_m=0.01)
        self.assertEqual(len(xyz), 1)
        np.testing.assert_allclose(xyz[0], [0.5, 0.0, 0.0], atol=1e-8)
        self.assertEqual(stats["accepted_points"], 1)

    def test_sparse_surface_support_and_flat_fallback(self):
        xyz = np.array([[0.1, 0.1, 1.2], [0.2, 0.2, 1.3], [2.1, 0.1, 1.4],
                        [2.2, 0.2, 1.5], [0.1, -2.1, 1.1], [0.2, -2.2, 1.2]])
        surface = build_sparse_height_grid(xyz, resolution_m=2.0, support_radius_m=3.0)
        self.assertIsNotNone(surface)
        z = sample_surface_height(surface, np.array([surface["min_e"]]), np.array([surface["max_n"]]))
        self.assertAlmostEqual(float(z[0]), 1.25, places=2)
        self.assertEqual(float(sample_surface_height(None, np.array([0.0]), np.array([0.0]))[0]), 0.0)
        self.assertEqual(float(sample_surface_height(surface, np.array([100.0]), np.array([100.0]))[0]), 0.0)

    def test_ray_intersects_sparse_surface_height(self):
        xyz = np.array([[-1.0, -1.0, 1.0], [-0.8, -1.0, 1.0], [1.0, 1.0, 1.0], [1.2, 1.0, 1.0],
                        [-1.0, 1.0, 1.0], [-0.8, 1.0, 1.0], [1.0, -1.0, 1.0], [1.2, -1.0, 1.0]])
        surface = build_sparse_height_grid(xyz, resolution_m=1.0, support_radius_m=3.0)
        t_hit = intersect_rays_with_surface(np.array([0.0, 0.0, 10.0]), np.array([[0.0, 0.0, -1.0]]), surface)
        self.assertAlmostEqual(float(t_hit[0]), 9.0, places=4)

    def test_decoded_cache_lookup_uses_full_source_path(self):
        from pathlib import Path
        cache = {
            "D:/flight_a/DJI_0001_T.JPG": Path("a.raw"),
            "D:/flight_b/DJI_0001_T.JPG": Path("b.raw"),
        }
        a = {"FileName": "DJI_0001_T.JPG", "SourceFile": "D:/flight_a/DJI_0001_T.JPG"}
        b = {"FileName": "DJI_0001_T.JPG", "SourceFile": "D:/flight_b/DJI_0001_T.JPG"}
        self.assertEqual(decoded_frame_path(a, cache), Path("a.raw"))
        self.assertEqual(decoded_frame_path(b, cache), Path("b.raw"))
        with self.assertRaisesRegex(KeyError, "full source paths"):
            decoded_frame_path({"FileName": "DJI_0001_T.JPG", "SourceFile": "DJI_0001_T.JPG"}, cache)

    def test_preview_canvas_is_independent_of_title(self):
        import tempfile
        from PIL import Image
        with tempfile.TemporaryDirectory() as td:
            arr = np.arange(120 * 80, dtype=np.float32).reshape((120, 80))
            p1, p2 = Path(td) / "measured.png", Path(td) / "blend.png"
            save_preview(arr, p1, "Measured temperature, NEAREST, EPSG:32613")
            save_preview(arr, p2, "Viewable orthomosaic, seam blend")
            with Image.open(p1) as im1, Image.open(p2) as im2:
                self.assertEqual(im1.size, im2.size)

    def test_wallis_output_shape_and_dtype(self):
        img = np.linspace(20.0, 45.0, 64 * 48, dtype=np.float32).reshape((48, 64))
        out = apply_wallis_filter(img)
        self.assertEqual(out.shape, (48, 64))
        self.assertEqual(out.dtype, np.uint8)
        self.assertTrue(int(out.min()) >= 0 and int(out.max()) <= 255)

    def test_rotation_is_proper_so3(self):
        for yaw, pitch, roll in [(0.0, -90.0, 0.0), (45.0, -87.0, 2.5), (-179.2, -89.9, -1.0)]:
            r = build_r_c2w(yaw, pitch, roll)
            np.testing.assert_allclose(r.T @ r, np.eye(3), atol=1e-10)
            self.assertAlmostEqual(float(np.linalg.det(r)), 1.0, places=10)

    def test_settings_hash_changes_with_radiometry(self):
        h1 = settings_hash(0.95, 25.0, 50.0, 25.0)
        h2 = settings_hash(0.90, 25.0, 50.0, 25.0)
        h3 = settings_hash(0.95, 25.0, 50.0, 15.0)
        h4 = settings_hash(0.95, 25.0, 50.0, 25.0, "tiff", "raw", 0.01, -273.15)
        h5 = settings_hash(0.95, 25.0, 50.0, 25.0, "tiff", "raw", 0.02, -273.15)
        self.assertNotEqual(h1, h2)
        self.assertNotEqual(h1, h3)
        self.assertNotEqual(h4, h5)

    def test_tiff_decode_masks_declared_nodata(self):
        import tempfile
        import rasterio
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "radiometric.tif"
            values = np.array([[24, 25], [65535, 27]], dtype=np.uint16)
            with rasterio.open(
                path, "w", driver="GTiff", width=2, height=2, count=1,
                dtype="uint16", nodata=65535,
            ) as dst:
                dst.write(values, 1)
                dst.update_tags(UNITTYPE="Celsius")
            result = decode_tiff(path, unit="auto")
            self.assertAlmostEqual(float(result[0, 0]), 24.0, places=4)
            self.assertTrue(np.isnan(result[1, 0]))

    def test_tiff_raw_scale_and_offset_convert_to_celsius(self):
        import tempfile
        import rasterio
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "scaled_counts.tif"
            values = np.array([[30000, 31000]], dtype=np.uint16)
            with rasterio.open(
                path, "w", driver="GTiff", width=2, height=1, count=1,
                dtype="uint16",
            ) as dst:
                dst.write(values, 1)
                dst.update_tags(UNITTYPE="raw")
            result = decode_tiff(path, unit="raw", scale=0.01, offset=-273.15)
            np.testing.assert_allclose(result, [[26.85, 36.85]], atol=1e-4)

    def test_float32_cache_sanitizes_nan_and_infinity(self):
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "frame.raw"
            source = np.array([[20.0, np.nan], [np.inf, -np.inf]], dtype=np.float32)
            saved, width, height = write_float32_cache(source, path)
            self.assertEqual((width, height), (2, 2))
            cached = np.fromfile(saved, dtype=np.float32).reshape((2, 2))
            np.testing.assert_array_equal(cached, [[20.0, -9999.0], [-9999.0, -9999.0]])

    def test_matching_image_excludes_temperature_nodata(self):
        raw = np.array([[20.0, 21.0, 22.0], [23.0, -9999.0, 24.0]], dtype=np.float32)
        image, mask, valid = matching_image_from_temperature(raw)
        self.assertEqual(image.shape, raw.shape)
        self.assertEqual(mask.shape, raw.shape)
        self.assertFalse(bool(valid[1, 1]))
        self.assertEqual(int(mask[1, 1]), 0)
        self.assertEqual(int(mask[0, 0]), 255)

    def test_undistort_center_invariant(self):
        pts = np.array([[320.0, 256.0]], dtype=np.float64)
        out = undistort_norm(pts, 320.0, 256.0, 758.33, -0.20)
        np.testing.assert_allclose(out, [[0.0, 0.0]], atol=1e-12)

    def test_detect_periodic_shift_risk(self):
        # Consistent shift -> no risk
        self.assertFalse(detect_periodic_shift_risk(np.zeros(10), np.full(10, 0.1)))
        # Bimodal one-module jump -> flagged!
        de = np.array([0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 1.5, 1.5])
        dn = np.zeros(10)
        self.assertTrue(detect_periodic_shift_risk(de, dn))

    def test_ba_projection_matches_renderer_all_angles(self):
        for yaw, pitch, roll in [(0.0, -90.0, 0.0), (30.0, -87.0, 2.5), (145.0, -86.0, -3.0), (-110.0, -82.0, 5.2)]:
            r = build_r_c2w(yaw, pitch, roll)
            rx, ry = 0.35, -0.25
            d_render = r @ np.array([rx, ry, 1.0])
            p_render = d_render[:2] * (-50.0 / d_render[2])
            m = build_pitch_roll_matrix(pitch, roll)
            e2, n2, u2 = m @ np.array([rx, ry, 1.0])
            yr = np.radians(yaw)
            cy, sy = np.cos(yr), np.sin(yr)
            de, dn = cy * e2 + sy * n2, -sy * e2 + cy * n2
            p_ba = np.array([de, dn]) * (-50.0 / u2)
            np.testing.assert_allclose(p_ba, p_render, atol=1e-12)

    def test_colmap_text_parsers(self):
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            p = Path(td)
            (p / "cameras.txt").write_text("# comment\n1 OPENCV 640 512 758 758 320 256 -0.2 0.01 0 0\n", encoding="utf-8")
            (p / "images.txt").write_text(
                "# header\n1 1 0 0 0 1 2 3 1 frame001.jpg\n0 0 -1\n", encoding="utf-8"
            )
            cams = parse_colmap_cameras_txt(p / "cameras.txt")
            poses = parse_colmap_images_txt(p / "images.txt")
            self.assertEqual(cams[1].model, "OPENCV")
            np.testing.assert_allclose(poses["frame001.jpg"].rotation_w2c(), np.eye(3), atol=1e-12)
            np.testing.assert_allclose(poses["frame001.jpg"].camera_center_world(), [-1.0, -2.0, -3.0], atol=1e-12)

    def test_calibration_memory_gates_and_ema(self):
        import tempfile
        good = {
            "run_id": "good_1",
            "connected_components": 1,
            "cog_validated_externally": True,
            "rio_cogeo_valid": True,
            "residual_after_median_cm": 8.56,
            "residual_after_p90_cm": 25.02,
            "gps_shift_median_m": 0.935,
            "global_scale": 1.04757,
            "pitch_boresight_deg": -1.14,
            "roll_boresight_deg": 0.52,
            "sample_transfer": {"reproj_consistency_max_err_c": 0.0},
            "radiometry": {"tie_temp_diff_median_c": 0.776},
        }
        bad = {**good, "run_id": "bad_1", "residual_after_median_cm": 59.07, "residual_after_p90_cm": 227.01}
        ok_good, _ = evaluate_quality_gates(good)
        ok_bad, details_bad = evaluate_quality_gates(bad)
        self.assertTrue(ok_good)
        self.assertFalse(ok_bad)
        self.assertFalse(details_bad["residual_after_median_cm"]["passed"])
        with tempfile.TemporaryDirectory() as td:
            pdir = Path(td)
            # Unapproved run must NEVER update profile
            updated, _, _ = update_profile_from_manifest("M3T", good, approved=False, profiles_dir=pdir)
            self.assertFalse(updated)
            self.assertIsNone(load_profile("M3T", pdir))
            # Failed run must NEVER update profile even if approved
            updated_bad, _, _ = update_profile_from_manifest("M3T", bad, approved=True, profiles_dir=pdir)
            self.assertFalse(updated_bad)
            # Approved good run initializes profile
            updated1, _, prof1 = update_profile_from_manifest("M3T", good, approved=True, k1=-0.20, profiles_dir=pdir)
            self.assertTrue(updated1)
            self.assertEqual(prof1["runs_learned"], 1)
            self.assertAlmostEqual(prof1["pitch_bias_deg"], -1.14, places=4)
            # Second approved good run blends via EMA
            good2 = {**good, "run_id": "good_2", "pitch_boresight_deg": -0.54}
            updated2, _, prof2 = update_profile_from_manifest("M3T", good2, approved=True, alpha=0.5, profiles_dir=pdir)
            self.assertTrue(updated2)
            self.assertEqual(prof2["runs_learned"], 2)
            self.assertAlmostEqual(prof2["pitch_bias_deg"], -0.84, places=4)

    def test_suggest_next_settings(self):
        cur = {"cross_strip_gate_m": 2.2, "gps_gate_m": 2.2, "max_features": 450, "ties_per_pair": 8, "correct_offsets": False}
        disc = {
            "run_id": "r1", "connected_components": 4, "cog_validated_externally": True, "rio_cogeo_valid": True,
            "residual_after_median_cm": 9.0, "residual_after_p90_cm": 22.0, "gps_shift_median_m": 0.8,
            "gps_shift_max_m": 2.0, "global_scale": 1.01, "sample_transfer": {"reproj_consistency_max_err_c": 0.0},
            "radiometry": {"tie_temp_diff_median_c": 1.4},
        }
        out = suggest_next_settings(disc, cur)
        self.assertFalse(out["quality_gate_passed"])
        self.assertGreater(out["suggested_settings"]["cross_strip_gate_m"], 2.2)
        self.assertTrue(out["suggested_settings"]["correct_offsets"])


if __name__ == "__main__":
    unittest.main()
