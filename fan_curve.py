#!/usr/bin/env python3
"""Smooth fan control for the Raspberry Pi 5 active cooler.

The kernel only knows four fixed fan steps, which makes the fan jump up and
down when short load bursts push the temperature across a step. This daemon
writes the fan PWM directly from a continuous curve, using a smoothed
temperature and a rate limit, so the fan speed glides instead of jumping.

Safety: while running, the kernel's own trip points are moved just above the
emergency temperature (safety_trips). If this daemon dies, the kernel still
takes the fan to full speed there. The original trip points are saved under
/run before they are changed, and restored on stop (or on the next start
after an unclean stop). Any failure while handing back leaves the fan at
full speed.
"""

import signal
import sys
import time
from dataclasses import dataclass
from itertools import pairwise
from pathlib import Path

THERMAL = Path("/sys/class/thermal/thermal_zone0")
COOLING = Path("/sys/class/thermal/cooling_device0")
HWMON_GLOB = "sys/devices/platform/cooling_fan/hwmon/hwmon*"
LEVELS_DT = Path("/proc/device-tree/cooling_fan/cooling-levels")
STATE_FILE = Path("/run/rpi5-fan-curve/original-trips")
TRIP_INDEXES = (1, 2, 3, 4)  # trip_point_0 is the critical (shutdown) trip
DEFAULT_LEVELS = (0, 75, 125, 175, 250)
PWM_MAX = 255
__version__ = "0.1.1"


@dataclass(frozen=True)
class Config:
    # (temperature C, pwm 0-255); pwm 30 still starts the fan from standstill
    curve: tuple = (
        (50.0, 30), (55.0, 40), (60.0, 55), (65.0, 75),
        (70.0, 110), (75.0, 170), (78.0, 230), (80.0, 255),
    )
    interval_s: float = 2.0       # control step
    guard_s: float = 0.2          # re-assert pwm if the kernel overwrote it
    alpha_up: float = 0.12        # smoothing when warming, ~17 s
    alpha_down: float = 0.05      # smoothing when cooling, ~40 s
    slew_up: int = 10             # max pwm rise per control step
    slew_down: int = 3            # max pwm drop per control step
    emergency_temp: float = 80.0  # raw temperature that forces full speed
    safety_trips: tuple = (80.5, 81.0, 81.5, 82.0)
    fallback_trips: tuple = (50.0, 60.0, 72.0, 78.0)  # config.txt values


# --- pure logic -------------------------------------------------------------

def interpolate(curve, temp):
    """Linear interpolation on the curve, clamped at both ends."""
    if temp <= curve[0][0]:
        return int(curve[0][1])
    for (t0, p0), (t1, p1) in pairwise(curve):
        if temp <= t1:
            return round(p0 + (p1 - p0) * (temp - t0) / (t1 - t0))
    return int(curve[-1][1])


def smooth(previous, sample, alpha_up, alpha_down=None):
    """Exponential moving average, optionally faster when rising."""
    if previous is None:
        return sample
    alpha = alpha_up if alpha_down is None or sample >= previous else alpha_down
    return previous + alpha * (sample - previous)


def slew(current, target, up, down):
    """Move from current towards target by at most up/down per step."""
    if target > current:
        return min(target, current + up)
    return max(target, current - down)


def next_pwm(current, smoothed_temp, raw_temp, cfg):
    """The pwm to write this control step."""
    if raw_temp >= cfg.emergency_temp:
        return PWM_MAX
    target = interpolate(cfg.curve, smoothed_temp)
    value = slew(current, target, cfg.slew_up, cfg.slew_down)
    return max(cfg.curve[0][1], min(PWM_MAX, value))


def kernel_state(temp, trips):
    """The step the kernel would choose for this temperature."""
    return sum(1 for trip in trips if temp >= trip)


def handback_pwm(temp, trips, levels):
    """The pwm of the kernel step for this temperature (full speed if unknown)."""
    if temp is None:
        return PWM_MAX
    state = kernel_state(temp, trips)
    return levels[state] if state < len(levels) else PWM_MAX


def resolve_original(read_trips_value, saved, cfg):
    """The trip points to restore: saved file, else current unless tampered."""
    if saved is not None:
        return saved
    if any(trip >= min(cfg.safety_trips) for trip in read_trips_value):
        return cfg.fallback_trips  # left over from an unclean stop
    return read_trips_value


def parse_levels(raw):
    """Device-tree u32 big-endian cells to a tuple of ints."""
    levels = tuple(int.from_bytes(raw[i:i + 4], "big") for i in range(0, len(raw) - 3, 4))
    return levels or DEFAULT_LEVELS


def parse_trips(text):
    """Saved state file text to a 4-tuple of floats, or None if invalid."""
    try:
        trips = tuple(float(part) for part in text.split())
    except ValueError:
        return None
    ordered = all(a <= b for a, b in pairwise(trips))
    return trips if len(trips) == len(TRIP_INDEXES) and ordered else None


# --- sysfs access -----------------------------------------------------------

def _read_int(path):
    return int(path.read_text().strip())


def _write_int(path, value):
    path.write_text(f"{int(value)}\n")


def find_pwm_path():
    matches = sorted(Path("/").glob(HWMON_GLOB))
    if not matches:
        raise FileNotFoundError("cooling_fan hwmon not found")
    return matches[0] / "pwm1"


def read_temp():
    return _read_int(THERMAL / "temp") / 1000.0


def read_trips(thermal=None):
    base = thermal or THERMAL
    return tuple(_read_int(base / f"trip_point_{i}_temp") / 1000.0 for i in TRIP_INDEXES)


def write_trips(trips, thermal=None):
    """Write trip temperatures in an order that keeps them ascending."""
    base = thermal or THERMAL
    current = read_trips(base)
    pairs = list(zip(TRIP_INDEXES, trips))
    if trips[-1] > current[-1]:
        pairs.reverse()  # raising: highest first
    for index, temp in pairs:
        _write_int(base / f"trip_point_{index}_temp", round(temp * 1000))


def read_levels():
    try:
        return parse_levels(LEVELS_DT.read_bytes())
    except OSError:
        return DEFAULT_LEVELS


def load_saved():
    try:
        return parse_trips(STATE_FILE.read_text())
    except OSError:
        return None


def save_original(trips):
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(" ".join(f"{t:g}" for t in trips) + "\n")


def cooling_is_fan():
    try:
        return (COOLING / "type").read_text().strip() == "pwm-fan"
    except OSError:
        return False


def log(message):
    print(message, flush=True)


# --- start / stop -----------------------------------------------------------

def hand_back(pwm_path, original):
    """Restore kernel control; any failure leaves the fan at full speed."""
    restored = True
    try:
        write_trips(original)
    except (OSError, ValueError) as error:
        restored = False
        log(f"trip restore failed: {error}")
    try:
        temp = read_temp()
    except (OSError, ValueError):
        temp = None
    level = handback_pwm(temp, original, read_levels()) if restored else PWM_MAX
    try:
        _write_int(pwm_path, level)
    except OSError as error:
        log(f"pwm hand-back failed: {error}")
    if restored and temp is not None and cooling_is_fan():
        try:
            _write_int(COOLING / "cur_state", kernel_state(temp, original))
        except OSError as error:
            log(f"cur_state write failed: {error}")
    if restored:
        try:
            STATE_FILE.unlink()
        except OSError:
            pass
    log(f"stop: trips {'restored ' + str(original) if restored else 'NOT restored'}, pwm {level}")


def control_loop(pwm_path, cfg, stop):
    pwm = _read_int(pwm_path)
    smoothed = None
    in_emergency = False
    while not stop["flag"]:
        try:
            temp = read_temp()
        except (OSError, ValueError) as error:
            log(f"temperature read failed ({error}); fan to full speed")
            pwm = PWM_MAX
            _write_int(pwm_path, pwm)
            time.sleep(cfg.interval_s)
            continue
        smoothed = smooth(smoothed, temp, cfg.alpha_up, cfg.alpha_down)
        emergency = temp >= cfg.emergency_temp
        if emergency != in_emergency:
            log(f"{'emergency' if emergency else 'emergency over'}: {temp:.1f} C")
            in_emergency = emergency
        pwm = next_pwm(pwm, smoothed, temp, cfg)
        deadline = time.monotonic() + cfg.interval_s
        while not stop["flag"] and time.monotonic() < deadline:
            if _read_int(pwm_path) != pwm:  # first write, or the kernel stepped in
                _write_int(pwm_path, pwm)
            time.sleep(cfg.guard_s)


def run(cfg):
    stop = {"flag": False}

    def request_stop(_signum, _frame):
        stop["flag"] = True

    signal.signal(signal.SIGTERM, request_stop)
    signal.signal(signal.SIGINT, request_stop)

    pwm_path = find_pwm_path()
    original = resolve_original(read_trips(), load_saved(), cfg)
    try:
        save_original(original)
        write_trips(cfg.safety_trips)
        log(f"start: kernel trips {original} -> {cfg.safety_trips}")
        control_loop(pwm_path, cfg, stop)
    finally:
        hand_back(pwm_path, original)


def main():
    try:
        run(Config())
    except Exception as error:  # noqa: BLE001 - log and let systemd restart us
        log(f"fatal: {type(error).__name__}: {error}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
