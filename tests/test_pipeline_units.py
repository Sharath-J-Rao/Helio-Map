"""Lightweight unit tests for Helio Map Python production helpers (no SDK/data required)."""

import sys
import unittest
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "sidecars"))

from heliomap_pipeline import (
    apply_wallis_filter,
    build_pitch_roll_matrix,
    build_r_c2w,
    compute_edge_energy,
    compute_unit_headings,
    detect_periodic_shift_risk,
    select_balanced_pairs,
    select_seam_lock_frame,
    segment_flight_strips,
    settings_hash,
    undistort_norm,
)
from sfm_backend import parse_colmap_cameras_txt, parse_colmap_images_txt
from calibration_memory import evaluate_quality_gates, load_profile, suggest_next_settings, update_profile_from_manifest


class TestPipelineHelpers(unittest.TestCase):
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
        self.assertNotEqual(h1, h2)
        self.assertNotEqual(h1, h3)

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

    def test_select_balanced_pairs_reserves_cross_strip(self):
        # Two parallel flight strips (northbound idx 0..4, southbound idx 5..9)
        le = np.array([0, 0, 0, 0, 0, 4, 4, 4, 4, 4], dtype=np.float64)
        ln = np.array([0, 2, 4, 6, 8, 8, 6, 4, 2, 0], dtype=np.float64)
        yaw = np.array([0, 0, 0, 0, 0, 180, 180, 180, 180, 180], dtype=np.float64)
        pairs, cross = select_balanced_pairs(le, ln, yaw, max_fp=5.0, max_along=2, max_cross=2)
        self.assertGreater(len(pairs), 0)
        self.assertGreater(len(cross), 0)
        self.assertTrue(any(i < 5 <= j for i, j in cross))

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

    def test_seam_lock_temperature_invariant(self):
        v1 = np.array([25.0, 40.0, 30.0], dtype=np.float32)
        v2 = np.array([25.5, 39.5, 30.2], dtype=np.float32)
        c1 = np.array([100.0, 100.0, 100.0], dtype=np.float32)
        c2 = np.array([110.0, 120.0, 200.0], dtype=np.float32)
        e1 = np.array([10.0, 10.0, 10.0], dtype=np.float32)
        e2 = np.array([2.0, 2.0, 2.0], dtype=np.float32)
        m_base = select_seam_lock_frame(v1, v2, c1, c2, e1, e2, collar_rel=0.35)
        # Adding +50°C or negating temperatures must produce the EXACT same decision (zero hotspot bias)
        m_shift = select_seam_lock_frame(v1 + 50.0, v2 + 50.0, c1, c2, e1, e2, collar_rel=0.35)
        m_neg = select_seam_lock_frame(-v1, -v2, c1, c2, e1, e2, collar_rel=0.35)
        np.testing.assert_array_equal(m_base, m_shift)
        np.testing.assert_array_equal(m_base, m_neg)
        # Edge energy must also be shift-invariant
        img = np.linspace(20.0, 50.0, 32 * 32, dtype=np.float32).reshape((32, 32))
        np.testing.assert_allclose(compute_edge_energy(img), compute_edge_energy(img + 100.0), atol=1e-4)

    def test_segment_flight_strips(self):
        le = np.array([0, 0, 0, 4, 4, 4], dtype=np.float64)
        ln = np.array([0, 2, 4, 4, 2, 0], dtype=np.float64)
        yaw = np.array([0, 1, -1, 180, 179, -179], dtype=np.float64)
        sid = segment_flight_strips(le, ln, yaw, max_yaw_jump_deg=20.0, max_gap_m=25.0)
        np.testing.assert_array_equal(sid, [0, 0, 0, 1, 1, 1])

    def test_compute_unit_headings(self):
        le = np.array([0.0, 0.0, 0.0, 5.0, 5.0, 5.0], dtype=np.float64)
        ln = np.array([0.0, 4.0, 8.0, 8.0, 4.0, 0.0], dtype=np.float64)
        yaw = np.array([0.0, 0.0, 0.0, 180.0, 180.0, 180.0], dtype=np.float64)
        is_turn = np.array([False, False, True, True, False, False])
        ue, un = compute_unit_headings(le, ln, yaw, is_turn)
        np.testing.assert_allclose(ue, 0.0, atol=1e-9)
        np.testing.assert_allclose(un[:2], [1.0, 1.0], atol=1e-9)
        np.testing.assert_allclose(un[4:], [-1.0, -1.0], atol=1e-9)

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
