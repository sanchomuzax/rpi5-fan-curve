"""Start, control loop and hand-back against a fake sysfs tree in a temp dir."""

import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import fan_curve as fc


class FakeSysfs(unittest.TestCase):
    """Builds thermal zone, cooling device, hwmon pwm and DT levels files."""

    TRIPS = (50.0, 60.0, 72.0, 78.0)

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.thermal = root / "thermal_zone0"
        self.cooling = root / "cooling_device0"
        self.pwm = root / "pwm1"
        self.levels = root / "cooling-levels"
        self.state = root / "run" / "original-trips"
        self.thermal.mkdir()
        self.cooling.mkdir()
        self.set_temp(56.0)
        for index, temp in zip(fc.TRIP_INDEXES, self.TRIPS):
            (self.thermal / f"trip_point_{index}_temp").write_text(f"{round(temp * 1000)}\n")
        (self.cooling / "type").write_text("pwm-fan\n")
        (self.cooling / "cur_state").write_text("0\n")
        self.pwm.write_text("125\n")
        self.levels.write_bytes(b"".join(v.to_bytes(4, "big") for v in (0, 75, 125, 175, 250)))
        for name, value in (("THERMAL", self.thermal), ("COOLING", self.cooling),
                            ("LEVELS_DT", self.levels), ("STATE_FILE", self.state)):
            patcher = mock.patch.object(fc, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        quiet = mock.patch.object(fc, "log")
        quiet.start()
        self.addCleanup(quiet.stop)

    def set_temp(self, celsius):
        (self.thermal / "temp").write_text(f"{round(celsius * 1000)}\n")

    def pwm_value(self):
        return int(self.pwm.read_text())

    def stop_after(self, ticks, stop):
        """A time.sleep replacement that requests stop after `ticks` calls."""
        calls = {"n": 0}

        def fake_sleep(_seconds):
            calls["n"] += 1
            if calls["n"] >= ticks:
                stop["flag"] = True

        return fake_sleep


class HandBackTests(FakeSysfs):
    def test_restores_trips_and_sets_kernel_level(self):
        fc.write_trips(fc.Config().safety_trips)
        self.state.parent.mkdir(parents=True)
        self.state.write_text("50 60 72 78\n")
        self.set_temp(65.0)
        fc.hand_back(self.pwm, self.TRIPS)
        self.assertEqual(fc.read_trips(), self.TRIPS)
        self.assertEqual(self.pwm_value(), 125)
        self.assertEqual((self.cooling / "cur_state").read_text().strip(), "2")
        self.assertFalse(self.state.exists())

    def test_trip_restore_failure_leaves_full_speed(self):
        (self.thermal / "trip_point_3_temp").unlink()
        fc.hand_back(self.pwm, self.TRIPS)
        self.assertEqual(self.pwm_value(), fc.PWM_MAX)

    def test_unreadable_temperature_leaves_full_speed(self):
        (self.thermal / "temp").write_text("garbage\n")
        fc.hand_back(self.pwm, self.TRIPS)
        self.assertEqual(self.pwm_value(), fc.PWM_MAX)

    def test_other_cooling_device_is_not_touched(self):
        (self.cooling / "type").write_text("cpufreq\n")
        fc.hand_back(self.pwm, self.TRIPS)
        self.assertEqual((self.cooling / "cur_state").read_text().strip(), "0")


class ControlLoopTests(FakeSysfs):
    def run_loop(self, ticks):
        stop = {"flag": False}
        with mock.patch.object(fc.time, "sleep", self.stop_after(ticks, stop)):
            fc.control_loop(self.pwm, fc.Config(), stop)

    def test_cool_glides_down_slowly(self):
        self.set_temp(50.0)
        self.run_loop(ticks=1)
        self.assertEqual(self.pwm_value(), 125 - fc.Config().slew_down)

    def test_emergency_goes_full_speed(self):
        self.set_temp(81.0)
        self.run_loop(ticks=1)
        self.assertEqual(self.pwm_value(), fc.PWM_MAX)

    def test_kernel_overwrite_is_reasserted(self):
        self.set_temp(50.0)
        stop = {"flag": False}
        calls = {"n": 0}

        def sleep_and_overwrite(_seconds):
            calls["n"] += 1
            if calls["n"] == 1:
                self.pwm.write_text("0\n")  # the kernel steps in
            if calls["n"] >= 2:
                stop["flag"] = True

        with mock.patch.object(fc.time, "sleep", sleep_and_overwrite):
            fc.control_loop(self.pwm, fc.Config(), stop)
        self.assertEqual(self.pwm_value(), 125 - fc.Config().slew_down)

    def test_unreadable_temperature_goes_full_speed(self):
        (self.thermal / "temp").write_text("garbage\n")
        self.run_loop(ticks=1)
        self.assertEqual(self.pwm_value(), fc.PWM_MAX)


class RunTests(FakeSysfs):
    def test_raises_trips_while_running_and_restores_after(self):
        seen = {}

        def fake_loop(_pwm_path, _cfg, _stop):
            seen["trips"] = fc.read_trips()
            seen["saved"] = self.state.read_text().split()

        with mock.patch.object(fc, "find_pwm_path", return_value=self.pwm), \
                mock.patch.object(fc, "control_loop", fake_loop), \
                mock.patch.object(fc.signal, "signal"):
            fc.run(fc.Config())
        self.assertEqual(seen["trips"], fc.Config().safety_trips)
        self.assertEqual(seen["saved"], ["50", "60", "72", "78"])
        self.assertEqual(fc.read_trips(), self.TRIPS)
        self.assertFalse(self.state.exists())

    def test_crash_in_loop_still_hands_back(self):
        def broken_loop(_pwm_path, _cfg, _stop):
            raise OSError("boom")

        with mock.patch.object(fc, "find_pwm_path", return_value=self.pwm), \
                mock.patch.object(fc, "control_loop", broken_loop), \
                mock.patch.object(fc.signal, "signal"):
            self.assertEqual(fc.main(), 1)
        self.assertEqual(fc.read_trips(), self.TRIPS)

    def test_saved_file_from_unclean_stop_is_used(self):
        fc.write_trips(fc.Config().safety_trips)
        self.state.parent.mkdir(parents=True)
        self.state.write_text("50 61 70 77\n")
        with mock.patch.object(fc, "find_pwm_path", return_value=self.pwm), \
                mock.patch.object(fc, "control_loop", lambda *_: None), \
                mock.patch.object(fc.signal, "signal"):
            fc.run(fc.Config())
        self.assertEqual(fc.read_trips(), (50.0, 61.0, 70.0, 77.0))


if __name__ == "__main__":
    unittest.main()
