"""Unit tests for the pure control logic of fan_curve.py (no sysfs access)."""

import sys
import tempfile
import unittest
from itertools import pairwise
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import fan_curve as fc


class InterpolateTests(unittest.TestCase):
    CURVE = ((50.0, 30), (60.0, 60), (80.0, 255))

    def test_below_first_point_uses_first_value(self):
        self.assertEqual(fc.interpolate(self.CURVE, 20.0), 30)

    def test_above_last_point_uses_last_value(self):
        self.assertEqual(fc.interpolate(self.CURVE, 95.0), 255)

    def test_exact_point(self):
        self.assertEqual(fc.interpolate(self.CURVE, 60.0), 60)

    def test_linear_between_points(self):
        self.assertEqual(fc.interpolate(self.CURVE, 55.0), 45)

    def test_result_is_int(self):
        self.assertIsInstance(fc.interpolate(self.CURVE, 57.3), int)


class SmoothTests(unittest.TestCase):
    def test_first_sample_is_taken_as_is(self):
        self.assertEqual(fc.smooth(None, 61.0, 0.1), 61.0)

    def test_moves_fraction_towards_sample(self):
        self.assertAlmostEqual(fc.smooth(60.0, 70.0, 0.1), 61.0)

    def test_short_spike_barely_moves_value(self):
        value = 60.0
        value = fc.smooth(value, 75.0, 0.07)
        self.assertLess(value, 61.5)


class SlewTests(unittest.TestCase):
    def test_up_is_limited(self):
        self.assertEqual(fc.slew(50, 200, up=8, down=3), 58)

    def test_down_is_limited(self):
        self.assertEqual(fc.slew(100, 30, up=8, down=3), 97)

    def test_small_step_reaches_target(self):
        self.assertEqual(fc.slew(100, 102, up=8, down=3), 102)

    def test_unchanged(self):
        self.assertEqual(fc.slew(80, 80, up=8, down=3), 80)


class NextPwmTests(unittest.TestCase):
    CFG = fc.Config()

    def test_emergency_temperature_forces_max(self):
        self.assertEqual(fc.next_pwm(40, 60.0, 81.0, self.CFG), 255)

    def test_normal_follows_curve_with_slew(self):
        # smoothed 70 C maps well above 40, so it rises by at most `up`
        self.assertEqual(fc.next_pwm(40, 70.0, 70.0, self.CFG), 40 + self.CFG.slew_up)

    def test_never_below_minimum(self):
        self.assertGreaterEqual(fc.next_pwm(30, 30.0, 30.0, self.CFG), self.CFG.curve[0][1])

    def test_result_within_pwm_range(self):
        for temp in (0.0, 50.0, 65.0, 79.9, 120.0):
            with self.subTest(temp=temp):
                self.assertTrue(0 <= fc.next_pwm(128, temp, temp, self.CFG) <= 255)


class KernelStateTests(unittest.TestCase):
    TRIPS = (50.0, 60.0, 72.0, 78.0)

    def test_below_all_trips(self):
        self.assertEqual(fc.kernel_state(40.0, self.TRIPS), 0)

    def test_between_trips(self):
        self.assertEqual(fc.kernel_state(65.0, self.TRIPS), 2)

    def test_above_all_trips(self):
        self.assertEqual(fc.kernel_state(90.0, self.TRIPS), 4)


class HandbackTests(unittest.TestCase):
    TRIPS = (50.0, 60.0, 72.0, 78.0)
    LEVELS = (0, 75, 125, 175, 250)

    def test_uses_kernel_level_for_temperature(self):
        self.assertEqual(fc.handback_pwm(65.0, self.TRIPS, self.LEVELS), 125)

    def test_hot_gives_top_level(self):
        self.assertEqual(fc.handback_pwm(90.0, self.TRIPS, self.LEVELS), 250)

    def test_short_level_list_falls_back_to_full_speed(self):
        self.assertEqual(fc.handback_pwm(90.0, self.TRIPS, (0, 75)), 255)


class ConfigTests(unittest.TestCase):
    def test_curve_is_increasing(self):
        curve = fc.Config().curve
        temps = [t for t, _ in curve]
        pwms = [p for _, p in curve]
        self.assertTrue(all(a < b for a, b in pairwise(temps)))
        self.assertTrue(all(a < b for a, b in pairwise(pwms)))

    def test_curve_ends(self):
        curve = fc.Config().curve
        self.assertGreaterEqual(curve[0][1], 30)  # measured start-up pwm
        self.assertEqual(curve[-1][1], fc.PWM_MAX)

    def test_safety_trips_above_curve_top_and_ascending(self):
        cfg = fc.Config()
        self.assertEqual(list(cfg.safety_trips), sorted(cfg.safety_trips))
        self.assertGreater(cfg.safety_trips[0], cfg.curve[-1][0])

    def test_emergency_below_first_safety_trip(self):
        cfg = fc.Config()
        self.assertLessEqual(cfg.emergency_temp, cfg.safety_trips[0])


class AsymmetricSmoothTests(unittest.TestCase):
    def test_rises_with_alpha_up(self):
        self.assertAlmostEqual(fc.smooth(60.0, 70.0, 0.2, 0.05), 62.0)

    def test_falls_with_alpha_down(self):
        self.assertAlmostEqual(fc.smooth(70.0, 60.0, 0.2, 0.05), 69.5)


class BoundaryTests(unittest.TestCase):
    CFG = fc.Config()

    def test_exact_emergency_temperature_is_full_speed(self):
        self.assertEqual(fc.next_pwm(40, 60.0, self.CFG.emergency_temp, self.CFG), 255)

    def test_after_emergency_falls_slowly(self):
        self.assertEqual(fc.next_pwm(255, 60.0, 70.0, self.CFG), 255 - self.CFG.slew_down)

    def test_kernel_state_counts_equal_temperature(self):
        self.assertEqual(fc.kernel_state(60.0, (50.0, 60.0, 72.0, 78.0)), 2)

    def test_handback_below_first_trip_is_level_zero(self):
        self.assertEqual(fc.handback_pwm(40.0, (50.0, 60.0, 72.0, 78.0), (0, 75, 125, 175, 250)), 0)

    def test_handback_unknown_temperature_is_full_speed(self):
        self.assertEqual(fc.handback_pwm(None, (50.0, 60.0, 72.0, 78.0), (0, 75, 125, 175, 250)), 255)


class ResolveOriginalTests(unittest.TestCase):
    CFG = fc.Config()

    def test_saved_file_wins(self):
        saved = (50.0, 60.0, 70.0, 75.0)
        self.assertEqual(fc.resolve_original(self.CFG.safety_trips, saved, self.CFG), saved)

    def test_partial_leftover_uses_fallback(self):
        partial = (50.0, 81.0, 81.5, 82.0)
        self.assertEqual(fc.resolve_original(partial, None, self.CFG), self.CFG.fallback_trips)

    def test_clean_current_is_kept(self):
        clean = (50.0, 60.0, 72.0, 78.0)
        self.assertEqual(fc.resolve_original(clean, None, self.CFG), clean)


class ParseTests(unittest.TestCase):
    def test_levels_big_endian_cells(self):
        raw = b"".join(v.to_bytes(4, "big") for v in (0, 75, 125, 175, 250))
        self.assertEqual(fc.parse_levels(raw), (0, 75, 125, 175, 250))

    def test_empty_levels_fall_back(self):
        self.assertEqual(fc.parse_levels(b""), fc.DEFAULT_LEVELS)

    def test_trips_valid(self):
        self.assertEqual(fc.parse_trips("50 60 72 78\n"), (50.0, 60.0, 72.0, 78.0))

    def test_trips_invalid_text(self):
        self.assertIsNone(fc.parse_trips("50 abc 72 78"))

    def test_trips_wrong_count(self):
        self.assertIsNone(fc.parse_trips("50 60 72"))

    def test_trips_unordered(self):
        self.assertIsNone(fc.parse_trips("60 50 72 78"))


class WriteTripsOrderTests(unittest.TestCase):
    def _zone(self, trips):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)
        for index, temp in zip(fc.TRIP_INDEXES, trips):
            (base / f"trip_point_{index}_temp").write_text(f"{round(temp * 1000)}\n")
        return base

    def _assert_ascending_after_each_write(self, start, target):
        base = self._zone(start)
        real_write = fc._write_int

        def checked_write(path, value):
            real_write(path, value)
            current = fc.read_trips(base)
            self.assertEqual(list(current), sorted(current), f"not ascending: {current}")

        with mock.patch.object(fc, "_write_int", side_effect=checked_write):
            fc.write_trips(target, base)
        self.assertEqual(fc.read_trips(base), target)

    def test_raising(self):
        self._assert_ascending_after_each_write((50.0, 60.0, 72.0, 78.0), (80.5, 81.0, 81.5, 82.0))

    def test_lowering(self):
        self._assert_ascending_after_each_write((80.5, 81.0, 81.5, 82.0), (50.0, 60.0, 72.0, 78.0))

    def test_from_partial_state(self):
        self._assert_ascending_after_each_write((50.0, 60.0, 81.5, 82.0), (50.0, 60.0, 72.0, 78.0))


if __name__ == "__main__":
    unittest.main()
