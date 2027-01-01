"""Regression tests for confidence-gated shared thermal-camera self-calibration."""
import unittest
import numpy as np

from sidecars.camera_distortion import BrownConradyCoeffs, undistort_norm_np
from sidecars.camera_self_calibration import estimate_shared_camera_calibration


class TestCameraSelfCalibration(unittest.TestCase):
    def test_recovers_shared_focal_scale_on_pair_holdouts(self):
        rng = np.random.default_rng(7)
        fx_true, fx_initial = 700.0, 665.0
        cx, cy = 320.0, 256.0
        centers = np.array([
            [0.0, 0.0, 100.0], [10.0, 0.0, 100.0],
            [20.0, 0.0, 100.0], [30.0, 0.0, 100.0],
            [0.0, 10.0, 100.0], [10.0, 10.0, 100.0],
            [20.0, 10.0, 100.0], [30.0, 10.0, 100.0],
        ])
        yaws = np.zeros(len(centers))
        pitch = np.full(len(centers), -90.0)
        roll = np.zeros(len(centers))
        tie_i, tie_j, tie_pi, tie_pj = [], [], [], []
        coeffs = BrownConradyCoeffs()
        for i in range(len(centers)):
            for j in range(i + 1, len(centers)):
                ground = rng.uniform([-15.0, -15.0], [45.0, 25.0], size=(80, 2))
                for point in ground:
                    ri = np.array([(point[0] - centers[i, 0]) / 100.0,
                                   -(point[1] - centers[i, 1]) / 100.0])
                    rj = np.array([(point[0] - centers[j, 0]) / 100.0,
                                   -(point[1] - centers[j, 1]) / 100.0])
                    if max(np.max(np.abs(ri)), np.max(np.abs(rj))) > 0.65:
                        continue
                    uv_i = np.array([cx + fx_true * ri[0], cy + fx_true * ri[1]])
                    uv_j = np.array([cx + fx_true * rj[0], cy + fx_true * rj[1]])
                    tie_pi.append(undistort_norm_np(
                        uv_i[None, :], cx, cy, fx_initial, fx_initial, coeffs)[0])
                    tie_pj.append(undistort_norm_np(
                        uv_j[None, :], cx, cy, fx_initial, fx_initial, coeffs)[0])
                    tie_i.append(i)
                    tie_j.append(j)
        result = estimate_shared_camera_calibration(
            np.asarray(tie_i), np.asarray(tie_j), np.asarray(tie_pi), np.asarray(tie_pj),
            fx=fx_initial, fy=fx_initial, cx=cx, cy=cy, coeffs=coeffs,
            centers=centers, yaws_deg=yaws, pitch_deg=pitch, roll_deg=roll,
            image_width=640, image_height=512)
        self.assertTrue(result["accepted"], result)
        self.assertAlmostEqual(result["fx_px"], fx_true, delta=1.0)
        self.assertFalse(result["k1_released"])
        self.assertLess(result["candidate_validation"]["p90_m"],
                        result["baseline_validation"]["p90_m"] * 0.05)

        # BA-adjusted angles can vary even when capture telemetry remains nadir.
        # Those solver-induced tilts must not unlock radial distortion estimation.
        guarded = estimate_shared_camera_calibration(
            np.asarray(tie_i), np.asarray(tie_j), np.asarray(tie_pi), np.asarray(tie_pj),
            fx=fx_initial, fy=fx_initial, cx=cx, cy=cy, coeffs=coeffs,
            centers=centers, yaws_deg=yaws, pitch_deg=np.linspace(-90.0, -80.0, len(centers)),
            roll_deg=roll, image_width=640, image_height=512,
            observability_pitch_deg=pitch, observability_roll_deg=roll)
        self.assertFalse(guarded.get("k1_released", False))
        self.assertAlmostEqual(guarded.get("k1_candidate", 0.0), 0.0, places=8)

    def test_skips_network_with_too_few_ties(self):
        result = estimate_shared_camera_calibration(
            np.zeros(20, dtype=np.int32), np.ones(20, dtype=np.int32),
            np.zeros((20, 2)), np.zeros((20, 2)),
            fx=700.0, fy=700.0, cx=320.0, cy=256.0,
            coeffs=BrownConradyCoeffs(),
            centers=np.array([[0, 0, 100], [1, 0, 100]]),
            yaws_deg=np.zeros(2), pitch_deg=np.full(2, -90.0),
            roll_deg=np.zeros(2), image_width=640, image_height=512)
        self.assertFalse(result["accepted"])
        self.assertEqual(result["status"], "insufficient_ties")


if __name__ == "__main__":
    unittest.main()
