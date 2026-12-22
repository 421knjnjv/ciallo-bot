import math
import unittest

from emotion.dynamics import (
    apply_deltas,
    cap_deltas,
    clip,
    decay_axes,
    dose_multiplier,
    external_gain,
)


class DynamicsTests(unittest.TestCase):
    def test_decay_formula_in_axis_order(self):
        values = decay_axes((0.60, 0.80, 0.20), 60_000)
        self.assertAlmostEqual(values[0], 0.20 + 0.40 * math.exp(-1 / 25), places=12)
        self.assertAlmostEqual(values[1], 0.45 + 0.35 * math.exp(-1 / 180), places=12)
        self.assertAlmostEqual(values[2], 0.45 - 0.25 * math.exp(-1 / 35), places=12)

    def test_sqrt_k_dose(self):
        self.assertEqual(dose_multiplier(1), 1.0)
        self.assertAlmostEqual(dose_multiplier(2), 1 / math.sqrt(2), places=12)
        self.assertAlmostEqual(dose_multiplier(9), 1 / 3, places=12)

    def test_cap_scales_all_axes_equally(self):
        capped = cap_deltas((0.30, -0.10, 0.10))
        self.assertAlmostEqual(sum(abs(item) for item in capped), 0.25, places=12)
        self.assertAlmostEqual(capped[0], 0.15, places=12)
        self.assertAlmostEqual(capped[1], -0.05, places=12)
        self.assertAlmostEqual(capped[2], 0.05, places=12)

    def test_clip_and_apply(self):
        self.assertEqual(clip(-0.2), 0.0)
        self.assertEqual(clip(1.2), 1.0)
        self.assertEqual(apply_deltas((0.95, 0.02, 0.50), (0.10, -0.10, 0.10)), (1.0, 0.0, 0.60))

    def test_external_gain_is_clipped(self):
        self.assertAlmostEqual(external_gain(0.20, 0.45), 0.75, places=12)
        self.assertEqual(external_gain(1.0, 0.0), 0.0)
        self.assertEqual(external_gain(0.0, 1.0), 1.0)


if __name__ == "__main__":
    unittest.main()

