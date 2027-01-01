"""Fan control done by the web UI itself: the curve and auto modes, and manual control.

hddfancontrol only measures: it runs with ``--fan-cmd /bin/true``, keeps
probing the drives without waking them, and writes the temperature log. This
module reads that log and writes the PWM files.

Each fan follows its own drives (Pwm.drives, every drive when empty), and
each drive has its own minimum, target and maximum (Settings.limits_of),
so one group of fans can cool the hot enterprise drives while another
follows the rest.

- Curve mode: like hddfancontrol, a drive asks for the minimum speed up to
  its minimum temperature, full speed from its maximum, and in proportion
  between. A drive must cool CURVE_COOLDOWN °C before it asks for less, and
  a fan slows down by at most MAX_DECREASE_PER_STEP per step, so a drive
  going back and forth by one degree no longer makes the fans pump.
- Auto mode: a PI controller per fan keeps the drive that is furthest above
  its target near it, with as little fan speed as that needs. It is
  feedback control, not machine learning.

Safety, in every mode:

- A drive at or above its maximum puts its fans at full speed (in manual
  control, every fan).
- A temperature log that stops updating, or hddfancontrol ending, puts
  every fan at full speed, since the temperatures are no longer known.
- A drive that turns null (asleep, or a failed probe) keeps counting with
  its last temperature for NULL_HOLD_INTERVALS intervals.
- An unexpected error in a loop puts every fan at full speed; the loop
  goes on, and the next step that works takes over again.
- When control ends, each PWM output gets back the pwmN_enable value it had,
  so the chip takes over again (or, with restore_fan_settings off, stays
  at full speed).
- A PWM output is written only while its path belongs to the chip it was
  taken on: the hwmon numbers can change while the web UI runs.
"""

from __future__ import annotations

import asyncio
import contextlib
import errno
import json
import logging
import os
import re
import threading
import time
from collections.abc import Callable, Collection
from dataclasses import dataclass, field
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import Any, Protocol

from .aio import cancel_and_wait
from .const import BMC_PWM
from .echo import TOLD
from .hardware import PAUSE_S, TRIES, Hardware, on_i2c, stable_chip
from .settings import Hwmon, Pwm, Settings, is_pwm_path
from .storage import DiskThread, reason, write_atomic
from .templog import split_sample

_LOGGER = logging.getLogger(__name__)

PWM_MAX = 255
# An output is at full speed from this value: it87 keeps 7 bits of it on its older chips, and gives 254 back for 255.
PWM_FULL = 254
ENABLE_MANUAL = 1
# The mode of a chip that drives its fans by itself, for the drivers that have only one such mode.
ENABLE_AUTO = 2
# Full speed for a drive's fans from these temperatures, whatever the
# settings: SATA/SAS drives are rated to 60-70 °C, NVMe drives run warmer
# and throttle past 80 °C.
DRIVE_CEILING = 65.0
NVME_CEILING = 80.0
# A sample timed further ahead than this is not trusted (the clock jumped back).
FUTURE_TOLERANCE_S = 60.0
_HWMON_NUMBER = re.compile(r"/hwmon([0-9]+)/")
# Why an output is not written: it is not where it was, and what is there may be another chip's.
_MOVED = "its chip is not at this path any more"
# Changes at every boot: the state saved by PwmWriter holds for one boot only.
BOOT_ID = Path("/proc/sys/kernel/random/boot_id")
# How long the control waits for the disk while the state of the fans is saved: a busy one may take seconds.
STATE_PATIENCE_S = 5.0
# How many times a chip on a bus that others use too (TRIES) is told its value. Its mode, and what is given back at the end,
# all the TRIES: nobody writes them again, and most of these drivers say nothing of a write that is lost (w83795, dme1737).
BUS_WRITES = 2
# Errors that another try does not change: not allowed, refused, or not there.
_FOR_GOOD = frozenset({errno.EACCES, errno.EPERM, errno.EROFS, errno.EINVAL, errno.EOPNOTSUPP, errno.ENOENT, errno.ENODEV})

# Gains of the PI controller, per °C of error. The proportional part adds 8 %
# of speed per °C above the target; the integral part adds about 9 % per
# minute for each °C that stays above it. Drive temperatures move over
# minutes, so these stay calm and never oscillate in practice.
KP = 0.08
KI = 0.0015
# Slowing down is limited to this much speed per step, so a short dip does
# not stop the fans; speeding up is never limited.
MAX_DECREASE_PER_STEP = 0.10

# hddfancontrol logs null both for a sleeping drive and for a probe that
# failed (it tolerates 4 failures in a row, common under heavy I/O such as a
# scrub, and exits at the 5th). The last temperature of a drive that turns
# null is kept this many intervals, so a failed probe of a hot drive never
# lets the fans slow down; a drive that really sleeps drops out after it.
NULL_HOLD_INTERVALS = 5

# Curve mode: a drive must cool this much under the temperature it last asked
# for before its fans slow down; warming up counts at once.
CURVE_COOLDOWN = 2.0
# How often the stable names of the drives (by-id -> sda) are read again.
NAMES_REFRESH_S = 60.0

# Why manual control put every fan at full speed.
SAFETY_HOT = "hot"
SAFETY_STALE = "stale"
SAFETY_ERROR = "error"

LatestTemps = Callable[[], dict[str, Any] | None]
DriveNames = Callable[[], dict[str, str]]
Log = Callable[[str], None]


# ---------------------------
#   NotManual
# ---------------------------
class NotManual(RuntimeError):
    """A manual value came while manual control is not running (yet, or any more)."""


# ---------------------------
#   speed_to_pwm
# ---------------------------
def speed_to_pwm(speed: float, pwm: Pwm, running: bool) -> int:
    """Turn a speed from 0 to 1 into a PWM value, as hddfancontrol does.

    Speeds above 0 go from the stop value to 255. A fan that stands still
    gets at least its start value, because the stop value is too low to get
    it turning.
    """
    if speed <= 0:
        return 0
    speed = min(speed, 1.0)
    value = pwm.stop + round(speed * (PWM_MAX - pwm.stop))
    if not running:
        value = max(value, pwm.start)
    return min(value, PWM_MAX)


# ---------------------------
#   PiController
# ---------------------------
class PiController:
    """Keep a drive at a target temperature."""

    def __init__(self, target: float, maximum: float, min_speed: float) -> None:
        """Aim at target; maximum means full speed; never go below min_speed."""
        self.target = target
        self.maximum = maximum
        self.min_speed = min_speed
        # Start at full speed until the first temperatures say otherwise.
        self.integral = 1.0
        self.speed = 1.0

    def step(self, hottest: float | None, dt: float) -> float:
        """Compute the next speed from the hottest drive temperature.

        None means every drive sleeps: the fans go to the minimum speed.
        """
        if hottest is None:
            return self.step_error(None, False, dt)
        return self.step_error(hottest - self.target, hottest >= self.maximum, dt)

    def step_error(self, error: float | None, at_max: bool, dt: float) -> float:
        """Compute the next speed from how far (°C) the drive is above its target.

        at_max means a drive reached its maximum: full speed. None means
        there is no drive to follow (all asleep): the minimum speed.
        """
        if error is None:
            self.integral = self.min_speed
            self.speed = self.min_speed
            return self.speed
        if at_max:
            self.integral = 1.0
            self.speed = 1.0
            return self.speed
        proportional = KP * error
        unclamped = proportional + self.integral
        # Integrate only when it does not push further into a limit.
        if not ((unclamped >= 1.0 and error > 0) or (unclamped <= self.min_speed and error < 0)):
            self.integral = min(1.0, max(0.0, self.integral + KI * error * dt))
        speed = min(1.0, max(self.min_speed, proportional + self.integral))
        speed = max(speed, self.speed - MAX_DECREASE_PER_STEP)
        self.speed = speed
        return speed


# ---------------------------
#   curve_speed
# ---------------------------
def curve_speed(temp: float, low: float, high: float, min_speed: float) -> float:
    """The speed the curve asks for at temp: min_speed up to low, 1 from high, a line between."""
    if temp <= low:
        return min_speed
    if temp >= high:
        return 1.0
    return min_speed + (1.0 - min_speed) * (temp - low) / (high - low)


# ---------------------------
#   DriveTemps
# ---------------------------
class DriveTemps:
    """The temperature of each drive, averaged, keeping for a while the last one of a drive that turned null.

    per_drive gives the averages, for the speed; raw then holds the last
    reading of each drive, for the check of the maximum, which must not
    wait for an average to catch up.
    """

    def __init__(self, hold_s: float, average: int = 1) -> None:
        """Keep a temperature hold_s seconds (of sample time) after its drive turned null; average the last samples."""
        self._hold = hold_s
        self._average = max(1, average)
        self._last: dict[str, tuple[float, float, datetime]] = {}
        # The last reading of each drive returned by per_drive, not averaged.
        self.raw: dict[str, float] = {}
        self._recent: dict[str, list[float]] = {}
        self._seen: str | None = None

    def per_drive(self, latest: dict[str, Any] | None, hwmon_count: int) -> dict[str, float]:
        """Return {log name: temperature} of the drives that count now (awake, or held)."""
        if not latest:
            self.raw = {}
            return {}
        when = datetime.fromisoformat(latest["time"])
        # A sample counts once in the average, however often it is read.
        new = latest["time"] != self._seen
        self._seen = latest["time"]
        temps: dict[str, float] = {}
        self.raw = {}
        for name, temp in split_sample(latest, hwmon_count)[0].items():
            if temp is not None:
                recent = self._recent.setdefault(name, [])
                if new or not recent:
                    recent.append(temp)
                    del recent[: -self._average]
                value = sum(recent) / len(recent)
                self._last[name] = (value, temp, when)
                temps[name] = value
                self.raw[name] = temp
            elif name in self._last:
                held, held_raw, seen = self._last[name]
                if (when - seen).total_seconds() <= self._hold:
                    temps[name] = held
                    self.raw[name] = held_raw
                else:
                    del self._last[name]
                    self._recent.pop(name, None)
        return temps

    def hottest(self, latest: dict[str, Any] | None, hwmon_count: int) -> float | None:
        """Return the highest drive temperature, counting the ones held; None when there is none."""
        temps = self.per_drive(latest, hwmon_count)
        return max(temps.values()) if temps else None


# ---------------------------
#   _sensor_speed
# ---------------------------
def _sensor_speed(latest: dict[str, Any] | None, hwmons: tuple[Hwmon, ...]) -> float:
    """Return the speed that the extra hwmon sensors ask for, from 0 to 1.

    The hwmon inputs are the last values of a sample, in the order of the
    settings. Like the curve of hddfancontrol, a sensor asks for nothing up
    to its minimum, for full speed from its maximum, and in proportion
    between. A sensor without a range asks for nothing: the one that
    hddfancontrol gets for it means nothing (hddfancontrol_args).
    """
    if not latest or not hwmons:
        return 0.0
    speed = 0.0
    for hwmon, (_, temp) in zip(hwmons, split_sample(latest, len(hwmons))[1], strict=False):
        if temp is None or hwmon.temp_min is None or hwmon.temp_max is None:
            continue
        speed = max(speed, min(1.0, max(0.0, (temp - hwmon.temp_min) / (hwmon.temp_max - hwmon.temp_min))))
    return speed


# ---------------------------
#   _is_stale
# ---------------------------
def _is_stale(age: float | None, stale_after: float) -> bool:
    """Whether a sample of this age (None: no sample) is too old, or too far in the future, to trust.

    A sample from more than FUTURE_TOLERANCE_S ahead means a clock that
    jumped: its age says nothing, and it would count as fresh for good.
    """
    return age is None or age > stale_after or age < -FUTURE_TOLERANCE_S


# ---------------------------
#   drive_ceiling
# ---------------------------
def drive_ceiling(kernel: str) -> float:
    """The temperature at which a drive's fans go to full speed whatever the settings say: NVMe or not.

    The settings may set a maximum too high for the drive (a typo, a
    misread datasheet); this ceiling holds in every mode, manual control
    included.
    """
    return NVME_CEILING if kernel.startswith("nvme") else DRIVE_CEILING


# ---------------------------
#   _age_seconds
# ---------------------------
def _age_seconds(latest: dict[str, Any] | None, now: datetime) -> float | None:
    """How old a sample is, or None without a sample."""
    if not latest:
        return None
    return (now - datetime.fromisoformat(latest["time"])).total_seconds()


# ---------------------------
#   PwmWriter
# ---------------------------
class BmcFans(Protocol):
    """The fans of a BMC (bmc.Bmc, experimental): one output for every fan."""

    def write(self, value: int) -> None:
        """Ask for this PWM value (0-255)."""

    def release(self) -> None:
        """Give the fans back to the BMC."""


class PwmWriter:
    """Write PWM files and give each one back its mode at the end.

    BMC_PWM (experimental) is no file: its values go to bmc, and giving it
    back hands the fans to the BMC's own control.

    The state an output had before it was first taken (its mode and value)
    is also kept in state_file, with the boot it belongs to. A run that
    was killed (SIGKILL, out of memory) never gave the outputs back: the
    next run of the same boot finds them in manual mode at its own last
    value, and would save that as the chip's state, leaving the fans fixed
    for good. It takes the saved state instead. After a reboot the chip
    starts afresh, so the state of another boot is ignored. An entry is
    removed once its output is given back.

    Each output is kept with the chip it was taken on. The hwmon numbers
    can change while the web UI runs (a module loaded again, a USB fan
    controller that comes back), and the path may then be an output of
    another chip: that one is never written in its place, and the mode
    goes back to the output it was read from, wherever its chip is.
    """

    def __init__(
        self,
        sys_root: Path = Path("/sys"),
        state_file: Path | None = None,
        boot_id_file: Path = BOOT_ID,
        bmc: BmcFans | None = None,
    ) -> None:
        """Write under this tree (the real /sys, or a copy in the tests); keep the chip's state in state_file."""
        self.bmc = bmc
        self._sys = sys_root
        self._host = Hardware(sys_root=sys_root)
        self._saved: dict[str, tuple[str | None, str | None]] = {}
        # The chip of each output of _saved and _original (Hardware.chip_of); None when it cannot be told.
        self._chips: dict[str, str | None] = {}
        self.values: dict[str, int] = {}
        # Outputs whose value was refused, or that something else took back: their mode is written again before the next value.
        self._refused: set[str] = set()
        # Outputs of _original that could not be given back and stay at their last value: restore_owed tries again.
        self._owed: set[str] = set()
        self._state_file = state_file
        self._disk = DiskThread("pwm-state", STATE_PATIENCE_S)
        try:
            self._boot = boot_id_file.read_text(encoding="utf-8").strip()
        except OSError:
            self._boot = ""
        self._original = self._load_state()

    def _load_state(self) -> dict[str, tuple[str | None, str | None]]:
        """The states saved by an earlier run of this boot; empty when there are none or the file is broken. Their chips go to _chips."""
        if self._state_file is None or not self._boot:
            return {}
        try:
            data = json.loads(self._state_file.read_text(encoding="utf-8"))
            if data.get("boot") != self._boot:
                return {}
            outputs = {
                str(path): (None if enable is None else str(enable), None if value is None else str(value))
                for path, (enable, value) in data["outputs"].items()
            }
            # Root writes these back: only PWM outputs, and numbers a sysfs file of a fan takes.
            kept = {path: state for path, state in outputs.items() if _sysfs_pwm(path) and all(map(_sysfs_number, state))}
            if dropped := sorted(set(outputs) - set(kept)):
                _LOGGER.error(
                    "Ignoring entries of %s that are no PWM output or no number (HFC-213): %r", self._state_file, dropped
                )
            # Only compared with the chips of the host. A file of 0.16.0 or older has none: found by path, as it did.
            chips = data.get("chips", {})
            self._chips = {path: stable_chip(str(chips[path])) for path in kept if chips.get(path) is not None}
            outputs = kept
        except FileNotFoundError:
            return {}
        except Exception as err:  # broken or nested too deep: the outputs are taken as they are now
            _LOGGER.error("Cannot read %s, ignoring it (HFC-213): %s", self._state_file, reason(err))
            return {}
        if outputs:
            _LOGGER.warning(
                "The last run did not give the fans back (HFC-212): using the state it saved for %s", ", ".join(outputs)
            )
        return outputs

    def _store_state(self) -> None:
        """Write the saved states, for a run after an unclean exit. Never raises, nor waits for long: the fans come first."""
        if self._state_file is None or not self._boot:
            return
        document = {
            "boot": self._boot,
            "outputs": {path: list(state) for path, state in self._original.items()},
            "chips": {path: chip for path in self._original if (chip := self._chips.get(path)) is not None},
        }
        try:
            self._disk.call(partial(write_atomic, self._state_file, json.dumps(document)))
        except Exception as err:  # what the disk was given and did not take in time, it may still write later
            _LOGGER.error("Cannot save the state of the fans in %s (HFC-103): %s", self._state_file, err)

    def _file(self, path: str) -> Path:
        """Map a real /sys path into the tree."""
        return self._sys / path.removeprefix("/sys/")

    def _read(self, path: str) -> str | None:
        """Read a sysfs file, or None (also when it holds no text)."""
        try:
            return self._file(path).read_text(encoding="utf-8").strip()
        except (OSError, ValueError):
            return None

    def _ask(self, path: str) -> str | None:
        """Read a file that is there and whose answer counts for long, as the mode to give back at the end: tried again (TRIES)."""
        for left in reversed(range(TRIES)):
            if (text := self._read(path)) is not None:
                return text
            if left:
                time.sleep(PAUSE_S)
        return None

    def _put(self, path: str, number: int | str, last: bool = False) -> None:
        """Write a number to a file of a chip, with the patience that one on a bus asks for (TRIES, BUS_WRITES).

        last: nobody writes it again at the next step. A fan that is given
        back by a write that got lost would stay in manual mode at its last
        speed, with nobody to drive it. Raises the OSError of the last try
        when none worked.
        """
        wanted = (TRIES if last else BUS_WRITES) if on_i2c(self._host.chip_of(path)) else 1
        worked = 0
        for left in reversed(range(TRIES)):
            try:
                self._file(path).write_text(f"{number}\n", encoding="utf-8")
                worked += 1
            except OSError as err:
                if err.errno in _FOR_GOOD or not (left or worked):
                    raise
            if worked == wanted or not left:
                return
            time.sleep(PAUSE_S)

    def _where(self, path: str) -> str | None:
        """The path now of an output taken at path: another one when its chip changed hwmon number, None when the chip is gone."""
        chip = self._chips.get(path)
        return path if chip is None else self._host.locate(path, chip)

    def _recall(self, path: str) -> tuple[str | None, str | None] | None:
        """The state saved earlier for the output that is at path now, or None. Records the chip of the output.

        It may have been saved under another path: its chip was gone when
        the output was to be given back, and came back with another hwmon
        number. And what was saved under this path may be the state of an
        output of the chip that had it then: it is kept under a path of its
        own, a hwmon number that no other one here has, until its chip is
        back (Hardware.locate finds it by the chip).
        """
        chip = self._host.chip_of(path)
        if path in self._original:
            if self._chips.get(path) in (None, chip):
                self._chips[path] = chip
                return self._original[path]
            number = 1 + max(int(match.group(1)) for old in self._original if (match := _HWMON_NUMBER.search(old)))
            self._rename(path, f"/sys/class/hwmon/hwmon{number}/{os.path.basename(path)}")  # stored below, or by _take
        old = next((old for old in self._original if self._where(old) == path), None)
        if old is not None:
            self._rename(old, path)
            self._store_state()
        self._chips[path] = chip
        return self._original.get(path)

    def _rename(self, old: str, new: str) -> None:
        """Keep the saved state of an output under another path, with its chip, and whether it is owed.

        The chip stays known for the old path too: this run may still have
        the output under it (_saved), and write() asks for it there.
        """
        self._original[new] = self._original.pop(old)
        self._chips[new] = self._chips.get(old)
        if old in self._owed:  # until it is taken (_take)
            self._owed.remove(old)
            self._owed.add(new)

    def _take(self, path: str, always: bool) -> None:
        """Put the output in manual mode the first time, and only then save its state.

        Saved only once the mode is written: after a failed write, the next
        one tries the mode again instead of writing a value into a file that
        may not be a fan at all. An output whose driver has no pwmN_enable
        file is saved as it is, and so is one that is always in manual mode,
        whose file nobody may write (pwm5 and pwm6 of dme1737). always:
        write the mode even when it already reads as manual. After a value
        that was refused the mode is written again, the state saved first is
        kept: the chip may have taken the output back (its module loaded
        again, another program), and some drivers then refuse every value.
        """
        if path in self._saved and path not in self._refused:
            return
        if not is_pwm_path(path):
            raise ValueError(f"{path} is not a PWM output")
        if not os.path.exists(self._file(path)):
            # Nothing is saved for an output that is not there: its path may be another chip's later.
            raise FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), path)
        enable_file = self._file(f"{path}_enable")
        enable = self._read(f"{path}_enable")
        original = self._recall(path)
        if original is None:
            saved = enable
            if enable is None and os.path.lexists(enable_file):
                # It is there but cannot be read. When it cannot in a moment either, its mode is unknown, so it
                # is saved as manual, which restore gives back as full speed (never the old value alone, which
                # would leave the fan at the speed of that moment for good). One that can only ever be written
                # is another thing: the BIOS drives the fans, and takes them back with a 2 (dell_smm).
                write_only = not enable_file.stat().st_mode & 0o444
                saved = str(ENABLE_AUTO) if write_only else self._ask(f"{path}_enable") or str(ENABLE_MANUAL)
            original = (saved, self._ask(path))
            self._original[path] = original
            self._store_state()
        if os.path.lexists(enable_file) and (always or enable != str(ENABLE_MANUAL)):
            try:
                self._put(f"{path}_enable", ENABLE_MANUAL, last=True)
            except PermissionError:
                if enable != str(ENABLE_MANUAL):
                    raise
        self._saved[path] = original
        self._owed.discard(path)

    def write(self, path: str, value: int, chip: str | None = None) -> bool:
        """Take the output in manual mode, the first time, and set its value.

        Returns whether something else had taken the output back since: its
        chip, when its module was loaded again, or another program, as
        fancontrol when it stops. Some drivers then take a value without an
        error and ignore it (adt7475, amc6821, it87 on its older chips), so
        the mode is read before every value, and written again when it is
        not manual any more.

        Raises an OSError, writing nothing, when the path is not on the chip
        of the output (it may be another chip's by now): the one it was
        taken on, and chip, the one the settings name (None: whichever is
        there).
        """
        value = max(0, min(PWM_MAX, int(value)))
        if path == BMC_PWM:
            if self.bmc is None:
                raise ValueError(f"{path}: there is no BMC whose fans can be driven")
            self.bmc.write(value)
            self._saved[path] = (None, None)
            self.values[path] = value
            return False
        if any(owner is not None and self._host.locate(path, owner) != path for owner in {chip, self.taken_on(path)}):
            self._refused.add(path)  # should the chip come back there, its mode is written again first
            raise OSError(errno.ENODEV, _MOVED)
        mode = self._read(f"{path}_enable") if path in self._saved else None
        # Mode 0 is full speed without control, and nct6775 and it87 answer so for an output in manual mode at full speed
        # too: next to such a value it is still ours. From there the mode is written again before a lower value, in case.
        ours = mode in (None, str(ENABLE_MANUAL)) or (mode == "0" and self.values.get(path, 0) >= PWM_FULL)
        if not ours or (mode == "0" and value < PWM_FULL):
            self._refused.add(path)  # its mode is written again first
        self._take(path, always=True)
        try:
            self._put(path, value)
        except OSError:
            self._refused.add(path)
            raise
        self._refused.discard(path)
        self.values[path] = value
        return not ours

    def taken_on(self, path: str) -> str | None:
        """The chip of the output taken at a path; None when none was taken there, or its chip cannot be told."""
        return self._chips.get(path) if path in self._saved else None

    def place(self, path: str, chip: str | None) -> str:
        """Where the output of a chip is now, elsewhere than at path when its hwmon number changed; path without a chip.

        Raises an OSError when the chip is not on the host.
        """
        where = path if chip is None else self._host.locate(path, chip)
        if where is None:
            raise OSError(errno.ENODEV, _MOVED)
        return where

    def take(self, path: str) -> None:
        """Put an output in manual mode without changing its value, saving its state the first time.

        Some drivers (nct6775) refuse a PWM value while the chip itself drives
        the output; hddfancontrol pwm-test writes values without switching
        the mode first, so the PWM test takes the output with this.
        """
        if path == BMC_PWM:
            raise ValueError(f"{path}: the fans of a BMC cannot be tested")
        self._take(path, always=False)

    def full_speed_at_once(self) -> None:
        """Put every output that this run has at full speed, from the thread of the watchdog: the event loop stands still.

        It may stand still anywhere in this object, so nothing changes here
        but the value noted for each output: some chips read as in another
        mode at full speed (write). The event loop writes its own values
        when it goes on. An output given back meanwhile is in the mode of
        its chip, which takes no value then.
        """
        for path in list(self._saved):
            with contextlib.suppress(Exception):  # the others must still be written
                if (where := self._where(path)) is not None:
                    self._file(where).write_text(f"{PWM_MAX}\n", encoding="utf-8")
                    self.values[path] = PWM_MAX

    def forget(self) -> None:
        """Drop what was saved without giving it back: the outputs stay as they are now."""
        self._saved.clear()
        self._refused.clear()
        self.values.clear()

    def restore(self) -> None:
        """Give every output back the mode it had; one that was in manual mode already gets full speed.

        An output found in manual mode may hold a value that a killed run
        left: its old value is not trusted, and 255 is the safe one. An
        output without an enable file gets its value back. Those that an
        earlier call could not give back are tried again (restore_owed).
        """
        self.restore_owed()
        for path, state in {self._entry(path): state for path, state in self._saved.items()}.items():
            if path == BMC_PWM:
                if self.bmc is not None:
                    self.bmc.release()
                continue
            self._give_back(path, state)
        if self._saved:
            self._store_state()
        self._saved.clear()
        self._refused.clear()
        self.values.clear()

    @property
    def owed(self) -> bool:
        """Whether an output that nobody drives any more is still to be given back (restore_owed)."""
        return bool(self._owed)

    def restore_owed(self) -> list[str]:
        """Give back the outputs that could not be given back before, when they can be now; return their paths.

        Their chip was gone, or refused every write. Until then they are in
        manual mode at their last value, which can be a low one, even 0, and
        nobody drives them: out of the settings, no write and no start of
        the control would reach them. Those still impossible stay for the
        next call, with nothing more in the log.
        """
        owed = [(path, state) for path, state in self._original.items() if path in self._owed]
        given = [where for path, state in owed if (where := self._give_back(path, state, again=True)) is not None]
        if given:
            self._store_state()
        return given

    def restore_leftovers(self, keep_full: bool = False) -> list[str]:
        """Give back the outputs that a killed run of this boot took and this run has not; return their paths.

        Called at start, before any output is taken: an output this run does
        not drive (a fan taken out of the settings, one moved by a slider in
        manual control) would otherwise stay in manual mode at the killed
        run's last value until a reboot. One this run drives is taken again
        right after, from the chip's state. One of this run whose chip was
        gone when it was to be given back is tried again too. With
        keep_full, one at full speed is left alone, its state still saved:
        a stop with restore_fan_settings off leaves the fans there.
        """
        leftovers = {path: state for path, state in self._original.items() if path not in self._saved}
        if keep_full:
            leftovers = {path: state for path, state in leftovers.items() if not self._at_full_speed(path)}
        given = [where for path, state in leftovers.items() if (where := self._give_back(path, state)) is not None]
        if leftovers:
            self._store_state()
        return given

    def _entry(self, path: str) -> str:
        """The path under which _original keeps the state of an output taken at path.

        Another one, when the output was looked for where its chip is now
        (_recall) after it had been taken. What is given back, or owed, is
        the entry of _original.
        """
        if path in self._original or self._chips.get(path) is None:
            return path
        output = (self._chips[path], os.path.basename(path))
        return next((old for old in self._original if (self._chips.get(old), os.path.basename(old)) == output), path)

    def _at_full_speed(self, path: str) -> bool:
        """Whether an output is at full speed, wherever its chip is now."""
        where = self._where(path)
        value = None if where is None else self._ask(where)
        return value is not None and value.isdecimal() and int(value) >= PWM_FULL

    def _give_back(self, path: str, state: tuple[str | None, str | None], again: bool = False) -> str | None:
        """Write the saved mode (or value) of one output, where it is now, and forget it. Return that path.

        None when it could not be given back: the error is logged (not
        again, when it still cannot) and the entry kept, for the next
        restore_leftovers. A chip that is there but refuses the mode gets
        full speed meanwhile (adt7475 does, when its module was loaded again
        with the output in manual mode): nobody drives the fan from now on,
        and its last value may be a low one. One that cannot be written at
        all is owed: restore_owed tries again.
        """
        level = logging.DEBUG if again else logging.ERROR
        enable, value = state
        if not _sysfs_pwm(path):
            _LOGGER.error("Not restoring %s: it is no PWM output (HFC-211)", path)
            self._original.pop(path, None)
            return None
        where = self._where(path)
        if where is None:
            self._owed.add(path)
            _LOGGER.log(
                level, "Cannot restore %s: its chip is not on the host now (%s) (HFC-211)", path, self._chips.get(path)
            )
            return None
        try:
            if enable is not None and enable != str(ENABLE_MANUAL):
                self._put(f"{where}_enable", enable, last=True)
            elif enable is None and value is not None:
                self._put(where, value, last=True)
            else:
                self._put(where, PWM_MAX, last=True)
        except OSError as err:
            try:
                self._put(where, PWM_MAX, last=True)
            except OSError:
                self._owed.add(path)
                _LOGGER.log(level, "Cannot restore %s, left as it is (HFC-211): %s", where, err)
            else:
                self._owed.discard(path)
                _LOGGER.error("Cannot restore %s, left at full speed (HFC-211): %s", where, err)
            return None
        self._owed.discard(path)
        self._original.pop(path, None)
        return where


# ---------------------------
#   _sysfs_pwm
# ---------------------------
def _sysfs_pwm(path: str) -> bool:
    """Whether a path of pwm-state.json is a PWM file of a hwmon chip: is_pwm_path, but never BMC_PWM, which is no file."""
    return path != BMC_PWM and is_pwm_path(path)


# ---------------------------
#   _sysfs_number
# ---------------------------
def _sysfs_number(text: str | None) -> bool:
    """Whether a saved mode or value can be written back to a fan: None (not saved) or 0 to PWM_MAX in digits."""
    return text is None or (re.fullmatch(r"[0-9]{1,3}", text) is not None and int(text) <= PWM_MAX)


# ---------------------------
#   _stale_after
# ---------------------------
def _stale_after(settings: Settings) -> float:
    """How old the newest sample may get before nobody trusts it any more, in seconds."""
    return max(3 * float(settings.interval_s), 120.0)


# ---------------------------
#   FanController
# ---------------------------
@dataclass
class _WriteFailure:
    """The writes of an output that fail, with none that worked since the first."""

    error: str
    first: float  # monotonic
    last: float


@dataclass
class _ControlState:
    """What the curve or auto mode did last."""

    hottest: float | None = None
    speed: float | None = None
    failsafe: bool = False
    speeds: dict[str, float] = field(default_factory=dict)


class FanController:
    """Run the curve or auto mode, or manual control, with the safety rules."""

    def __init__(self, writer: PwmWriter, latest: LatestTemps, log: Log, drive_names: DriveNames | None = None) -> None:
        """Write with writer, read temperatures with latest, log with log.

        drive_names() maps every /dev path of a drive (its by-id names) to its
        kernel name (sda), the name in the temperature log.
        """
        self.writer = writer
        self._latest = latest
        self._log_to = log
        self._drive_names = drive_names or dict
        self._names: dict[str, str] = {}
        self._names_at = -NAMES_REFRESH_S
        self._task: asyncio.Task[None] | None = None
        self.mode: str | None = None
        self.safety = False
        # Why manual control went to full speed: SAFETY_HOT or SAFETY_STALE.
        self.safety_reason: str | None = None
        # The last unexpected error of the control loop, while it lasts.
        self.error: str | None = None
        self.auto = _ControlState()
        # The outputs whose last write failed. Kept over a stop, so that saving the settings
        # does not make a fan that cannot be written look right for a while.
        self._unwritable: dict[str, _WriteFailure] = {}
        # The outputs that something else took back since the control began (PwmWriter.write): told once each.
        self._taken_back: set[str] = set()
        self._settings = Settings()
        # The API sets manual values from a worker thread while the safety
        # loop runs in the event loop: checking safety and writing must be one
        # step, or a value could land just after the fans went to full speed.
        self._manual_lock = threading.Lock()
        self._temps = DriveTemps(0)
        # Set when hddfancontrol ended: the time of its last sample, which is not trusted until another one comes.
        self._lost: str | None = None
        # The time of the newest sample, and when it was first seen here (monotonic): see _stale.
        self._newest: tuple[str, float] = ("", 0.0)
        # An extra sensor with a range, or a drive of the settings, is not measured (start_control): full speed.
        self._sensor_lost = self._drive_lost = False
        # The fans that follow only drives that were left out (start_control): these alone at full speed.
        self._unguided: frozenset[str] = frozenset()

    @property
    def active(self) -> bool:
        """Whether the controller drives the fans."""
        return self._task is not None and not self._task.done()

    @property
    def unwritable(self) -> list[str]:
        """The outputs whose last write failed: their chip may be gone, or elsewhere (Supervisor.recheck_fans)."""
        return list(self._unwritable)

    def blind(self, settings: Settings) -> bool:
        """Whether there is no sample, or the newest is too old to trust, whatever the control does, or if there is none."""
        return self._stale(self._latest(), _stale_after(settings))

    def start_control(
        self,
        settings: Settings,
        sensor_lost: bool = False,
        drive_lost: bool = False,
        unguided: Collection[str] = (),
    ) -> None:
        """Drive the configured fans in the mode of the settings (curve or auto).

        With sensor_lost, an extra sensor with a range is not in the samples
        (its chip is gone, so the settings given here are without it): what
        it would ask for is unknown, and it counts as asking for full speed.
        So does a drive of the settings that is not on the host (drive_lost):
        one that its controller dropped may go on turning, and get hot.
        unguided are the fans whose own drives were all left out, when the
        others may go on without such a drive (LEAVE_OUT_DEAD_DRIVES): what
        these need is as unknown.
        """
        self._settings = settings
        self._sensor_lost, self._drive_lost = sensor_lost, drive_lost
        self._unguided = frozenset(unguided)
        self.mode = settings.control_mode
        self.error = None
        self._lost = None
        self.auto = _ControlState()
        chosen = {pwm.path for pwm in settings.pwms}
        self._unwritable = {path: failure for path, failure in self._unwritable.items() if path in chosen}
        self._taken_back = set()
        self._task = asyncio.create_task(self._run_control(settings), name="fan-control")

    def start_manual(self, settings: Settings) -> None:
        """Let the user set the fans, and watch for hot drives."""
        self._settings = settings
        self.mode = "manual"
        self.safety = False
        self.safety_reason = None
        self.error = None
        self._lost = None
        self._task = asyncio.create_task(self._run_manual(settings), name="fan-manual")

    def measuring_lost(self) -> None:
        """hddfancontrol ended: the temperatures logged so far are old news, fans at full speed until new ones come."""
        latest = self._latest()
        self._lost = latest["time"] if latest else ""

    def _log(self, text: str) -> None:
        """Log a line; a log that fails (stdout gone) never stops a loop or a write of the fans."""
        try:
            self._log_to(text)
        except Exception as err:  # the fans come first: the line is lost, the loop goes on
            _LOGGER.debug("Cannot log %r: %r", text, err)

    def set_manual(self, path: str, value: int) -> None:
        """Set one PWM output in manual control."""
        with self._manual_lock:
            # Checked under the lock: stop() gives the fans back under it too,
            # so no value lands after they were given back.
            if self.mode != "manual":
                raise NotManual("Not in manual control")
            if self.safety:
                # Hot drives: the fans stay at full speed.
                return
            self.writer.write(path, value)
            self._write_worked(path)

    async def stop(self, leave: bool = False) -> None:
        """Stop and give the fans back; with leave, those of the curve and auto modes stay at full speed instead.

        That is for the final stop alone (the web UI exits) with
        restore_fan_settings off in the settings in force, which may be newer
        than those of this controller. A stop to restart (apply, a mode
        change) always gives them back: forgetting what was saved there would
        make the next run save "manual, 255" as the chip's own state, and the
        fans would never go back to the chip. A loop that ended with an error
        raises it here, after the fans were given back.
        """
        task, self._task = self._task, None
        try:
            if task is not None:
                await cancel_and_wait(task)
        finally:
            self._give_back_fans(leave)

    def give_back_owed(self) -> list[str]:
        """Give back the outputs that were let go while they could not be written (PwmWriter.restore_owed); return their paths.

        On the event loop, as the writes of a control loop, and under the
        lock of the values set by hand, which come from a thread.
        """
        with self._manual_lock:
            return self.writer.restore_owed()

    def give_back_leftovers(self, keep_full: bool) -> list[str]:
        """Give back the outputs that a killed run left (PwmWriter.restore_leftovers); return their paths. As give_back_owed."""
        with self._manual_lock:
            return self.writer.restore_leftovers(keep_full)

    def _give_back_fans(self, leave: bool) -> None:
        """The second half of stop(): restore every output (or, with leave, put the controlled ones at full speed) and reset."""
        with self._manual_lock:
            controlled = self.mode in ("curve", "auto")
            self.mode = None
            if leave and controlled:
                self._full_speed([p.path for p in self._settings.pwms])
                self.writer.forget()
                self.writer.restore_owed()  # not one of those: nobody drives it any more
            else:
                try:
                    self.writer.restore()
                except OSError as err:
                    self._log(f"Cannot restore the fans (HFC-211): {err}")
        self.safety = False
        self.safety_reason = None
        self.error = None
        # The failsafe and speeds of a loop that ended must not show as current.
        self.auto = _ControlState()

    def _write_failed(self, path: str, err: Exception) -> str | None:
        """Note a failed write; return the line to log, or None when the same error was logged already."""
        now = time.monotonic()
        text = (isinstance(err, OSError) and err.strerror) or f"{type(err).__name__}: {err}"
        before = self._unwritable.get(path)
        self._unwritable[path] = _WriteFailure(text, before.first if before else now, now)
        if before is not None and before.error == text:
            return None
        return f"ERROR: cannot write {path}, trying again at every step (HFC-202): {text}"

    def _write_worked(self, path: str) -> None:
        """Note a write that worked, and say so after a failed one."""
        if self._unwritable.pop(path, None) is not None:
            self._log(f"{path} can be written again")

    def _write(self, pwm: Pwm, speed: float) -> None:
        """Set one configured fan to a speed."""
        running = self.writer.values.get(pwm.path, 0) > 0
        try:
            taken_back = self.writer.write(pwm.path, speed_to_pwm(speed, pwm, running), pwm.chip)
        except OSError as err:
            if line := self._write_failed(pwm.path, err):
                self._log(line)
        else:
            self._write_worked(pwm.path)
            if taken_back and pwm.path not in self._taken_back:
                self._taken_back.add(pwm.path)
                self._log(
                    f"WARNING: {pwm.path} was not in manual mode any more: its chip, or another program that drives "
                    "the fans, had taken it back. The web UI takes it again, every time this happens (HFC-205)"
                )

    def _full_speed(self, paths: list[str]) -> None:
        """Put these outputs at full speed, whatever fails, then log what failed.

        Used when the control loop fails, and by the safety rules of manual
        control. An output whose chip changed hwmon number is written where
        it is now: the supervisor would find it later, and one moved by hand
        that is not in the settings, never. When two chips have changed
        places, a path may stand for two outputs, the one that was taken
        there and the fan that the settings have there: both are written.
        """
        failed: list[str | None] = []
        worked: list[str] = []
        named = {pwm.path: pwm.chip for pwm in self._settings.pwms}
        for path in dict.fromkeys(paths):
            error: Exception | None = None
            for chip in {self.writer.taken_on(path), named.get(path)} - {None} or {None}:
                try:
                    self.writer.write(self.writer.place(path, chip), PWM_MAX, chip)
                except Exception as err:  # the other fans must still be written
                    error = err
            if error is None:
                worked.append(path)
            else:
                failed.append(self._write_failed(path, error))
        for path in worked:
            self._write_worked(path)
        for line in filter(None, failed):
            self._log(line)

    def _failed(self, err: Exception, paths: list[str]) -> None:
        """An unexpected error in a control loop: run every fan at full speed, then log it once."""
        text = f"{type(err).__name__}: {err}"
        self._full_speed(paths)
        logged, self.error = self.error, text
        if text != logged:
            self._log(f"ERROR: fan control failed, every fan goes to full speed (HFC-208): {text}")
            _LOGGER.error("Fan control failed (HFC-208)", exc_info=err, extra=TOLD)

    def _stale(self, latest: dict[str, Any] | None, stale_after: float) -> bool:
        """Whether the newest sample is too old to trust, or there is none: by its own time, and by when it was first seen here.

        Its own time tells how old a sample already was at the start, but
        not alone: one taken just before the clock was set back is in the
        future, and would look fresh when the clock reaches it again.
        """
        if latest is None:
            return True
        now = time.monotonic()
        if latest["time"] != self._newest[0]:
            self._newest = (latest["time"], now)
        return now - self._newest[1] > stale_after or _is_stale(_age_seconds(latest, datetime.now(UTC)), stale_after)

    def _refresh_names(self) -> None:
        """Read again the kernel name of every /dev path of a drive, every NAMES_REFRESH_S.

        On the event loop: the links of /dev are in memory, some drives take
        less than a millisecond. The loops below wait for no thread. When
        /config does not answer (its pool hangs), all those of
        asyncio.to_thread can wait for it, and a loop that needed one would
        stop there, with the fans at their last speed whatever the drives do.
        """
        if time.monotonic() - self._names_at >= NAMES_REFRESH_S:
            self._names = self._drive_names()
            self._names_at = time.monotonic()

    def _kernel_names(self) -> dict[str, str]:
        """The kernel name of every /dev path of a drive, as last read by _refresh_names."""
        return self._names

    def _followed(self, settings: Settings) -> tuple[dict[str, set[str] | None], set[str] | None]:
        """For each fan, the kernel names of the drives it follows (None: every drive), and those some group follows.

        A fan without its own drives, or whose drives are all gone from the
        host, follows every drive: better too much air than too little. The
        second value is the drives some group follows, or None when a fan
        follows every drive; a drive outside every group (left unticked, or
        given as an interface name such as "ata") is followed by every fan.
        """
        names = self._kernel_names()
        result: dict[str, set[str] | None] = {}
        for pwm in settings.pwms:
            own = {names[d] for d in pwm.drives if d in names}
            result[pwm.path] = own or None
        covered: set[str] | None = set()
        for group in result.values():
            covered = None if group is None or covered is None else covered | group
        return result, covered

    def _entries(
        self, temps: dict[str, float], follows: set[str] | None, covered: set[str] | None, settings: Settings
    ) -> list[tuple[str, float, float, tuple[float, float, float]]]:
        """(log name, averaged temperature, last reading, (min, target, max)) of the drives a fan follows.

        The log names a drive "sda MODEL"; its limits are those of the
        settings drive with that kernel name, or the common ones (a drive
        given as an interface name such as "ata").
        """
        names = self._names
        by_kernel = {names[d]: d for d in settings.drives if d in names}
        entries = []
        for name, temp in temps.items():
            kernel = name.split()[0]
            if follows is None or kernel in follows or (covered is not None and kernel not in covered):
                raw = self._temps.raw.get(name, temp)
                low, target, high = settings.limits_of(by_kernel.get(kernel, ""))
                # Full speed at the ceiling too, if the settings ask for more (the curve keeps its own range).
                raw = raw if raw < drive_ceiling(kernel) else max(raw, high)
                entries.append((name, temp, raw, (low, target, high)))
        return entries

    async def _run_control(self, settings: Settings) -> None:
        """Every interval, read the temperatures and set the speed of each fan."""
        interval = float(settings.interval_s)
        stale_after = _stale_after(settings)
        min_speed = settings.min_fan_speed_prct / 100
        controllers = {p.path: PiController(settings.target_temp, settings.drive_temp_max, min_speed) for p in settings.pwms}
        started = time.monotonic()
        self._temps = DriveTemps(NULL_HOLD_INTERVALS * interval, settings.average)
        # Curve mode: the temperature each drive last asked for (it must cool CURVE_COOLDOWN to ask for less).
        asked: dict[str, float] = {}
        if settings.control_mode == "auto":
            self._log(f"Auto mode: target {settings.target_temp:g} °C, full speed at {settings.drive_temp_max:g} °C")
        else:
            self._log(
                f"Curve mode: {settings.drive_temp_min:g} to {settings.drive_temp_max:g} °C, cooling down by {CURVE_COOLDOWN:g} °C"
            )
        if settings.drive_limits:
            own = (
                f"{drive.rsplit('/', 1)[-1]} " + ", ".join(f"{name} {value:g} °C" for name, value in limits.items())
                for drive, limits in settings.drive_limits.items()
            )
            self._log("Own limits: " + "; ".join(own))
        unranged = [h.path for h in settings.hwmons if h.temp_min is None or h.temp_max is None]
        if unranged:
            self._log(f"WARNING: fan control uses only the sensors with a range (HFC-307); without one: {', '.join(unranged)}")
        if self._sensor_lost:
            self._log(
                "WARNING: an extra sensor with a temperature range is missing: fans at full speed until it is back (HFC-306)"
            )
        if self._drive_lost:
            self._log("WARNING: a drive that the fans follow is missing: fans at full speed until it is back (HFC-302)")
        if self._unguided:
            self._log(
                "WARNING: every drive that these fans follow was left out: at full speed until one is back (HFC-303): "
                + ", ".join(sorted(self._unguided))
            )
        while True:
            try:
                self._refresh_names()
                self._control_step(settings, controllers, asked, interval, stale_after, started)
            except Exception as err:  # the loop must outlive any error: full speed
                self.auto.speed = 1.0
                self._failed(err, [p.path for p in settings.pwms])
            await asyncio.sleep(interval)

    def _control_step(
        self,
        settings: Settings,
        controllers: dict[str, PiController],
        asked: dict[str, float],
        interval: float,
        stale_after: float,
        started: float,
    ) -> None:
        """Read the temperatures once and set the speed of each fan. started is on the monotonic clock."""
        latest = self._latest()
        if self._lost is not None and latest and latest["time"] != self._lost:
            self._lost = None
        lost = self._lost is not None
        if lost or self._stale(latest, stale_after):
            # A sample may be on its way: the first one, or the next one when the newest looks old by its own time alone.
            # The host slept since, or its clock was set: nothing is wrong, though the fans run at full speed meanwhile.
            waiting = time.monotonic() - max(started, self._newest[1]) < stale_after
            # Once it is a failure, only a sample that is not old ends it.
            failsafe = self.auto.failsafe or lost or not waiting
            # The fans first, the log after: nothing may come between a failsafe and full speed.
            for pwm in settings.pwms:
                self._write(pwm, 1.0)
            if failsafe and not self.auto.failsafe:
                why = "hddfancontrol stopped" if lost else "no recent drive temperature"
                self._log(f"WARNING: {why}, fans at full speed (HFC-207)")
            self.auto.failsafe = failsafe
            self.auto.hottest = None
            self.auto.speed = 1.0
            self.auto.speeds = {p.path: 1.0 for p in settings.pwms}
        else:
            if self.auto.failsafe:
                self._log("Drive temperatures are back, fan control resumes")
            self.auto.failsafe = False
            temps = self._temps.per_drive(latest, len(settings.hwmons))
            sensor = 1.0 if self._sensor_lost or self._drive_lost else _sensor_speed(latest, settings.hwmons)
            min_speed = settings.min_fan_speed_prct / 100
            follows, covered = self._followed(settings)
            # Curve mode: what each drive asks for, with the cool-down margin.
            for name, temp in temps.items():
                if temp > asked.get(name, -1000.0) or temp <= asked[name] - CURVE_COOLDOWN:
                    asked[name] = temp
            speeds: dict[str, float] = {}
            for pwm in settings.pwms:
                entries = self._entries(temps, follows[pwm.path], covered, settings)
                if settings.control_mode == "auto":
                    error = max((temp - limits[1] for _, temp, _, limits in entries), default=None)
                    # The maximum is checked on the last reading: an average would only delay full speed.
                    at_max = any(raw >= limits[2] for _, _, raw, limits in entries)
                    speed = controllers[pwm.path].step_error(error, at_max, interval)
                else:
                    wanted = max(
                        (curve_speed(asked[name], low, high, min_speed) for name, _, _, (low, _, high) in entries),
                        default=min_speed,
                    )
                    if any(raw >= high for _, _, raw, (_, _, high) in entries):
                        wanted = 1.0
                    before = self.auto.speeds.get(pwm.path, 1.0)
                    speed = max(wanted, before - MAX_DECREASE_PER_STEP)
                # The drives and the extra sensors each ask for a speed: the higher one wins.
                speed = 1.0 if pwm.path in self._unguided else max(speed, sensor)
                speeds[pwm.path] = speed
                self._write(pwm, speed)
            self.auto.hottest = max(temps.values()) if temps else None
            self.auto.speeds = speeds
            self.auto.speed = max(speeds.values()) if speeds else None
        if self.error is not None:
            self._log("Fan control works again")
            self.error = None

    async def _run_manual(self, settings: Settings) -> None:
        """Watch the drives while the user sets the fans.

        A drive at its maximum, or, when drives are set, temperatures that
        stop coming in, put every fan at full speed until manual control
        ends. Without drives there is nothing to watch, so manual control
        stays usable to find out which fan is which before the drives are
        chosen.
        """
        stale_after = _stale_after(settings)
        started = time.monotonic()
        self._temps = DriveTemps(NULL_HOLD_INTERVALS * float(settings.interval_s))
        while True:
            try:
                self._refresh_names()
                self._manual_step(settings, stale_after, started)
            except Exception as err:  # the loop must outlive any error: full speed
                with self._manual_lock:
                    self.safety = True
                    self.safety_reason = SAFETY_ERROR
                    self._failed(err, list(self.writer.values) + [p.path for p in settings.pwms])
            # The temperatures change only once per interval of hddfancontrol.
            await asyncio.sleep(settings.interval_s)

    def drive_danger(
        self, settings: Settings, temps_state: DriveTemps, started: float, stale_after: float
    ) -> tuple[str | None, float | None]:
        """Check the drives once: (SAFETY_HOT, hottest), (SAFETY_STALE, None) or (None, None).

        SAFETY_HOT when a drive is at its maximum; SAFETY_STALE when drives
        are set and no sample is newer than stale_after (counted from
        started, on the monotonic clock: one that is set back must not make
        the wait longer). Without drives nothing is measured, so there is
        nothing to watch: a sample still in the log is of another day.
        Blocking (reads the temperature log). Used by manual control and by
        the watch of the PWM test; temps_state keeps a sleeping drive's last
        temperature between calls.
        """
        if not settings.drives:
            return None, None
        latest = self._latest()
        temps_state.per_drive(latest, len(settings.hwmons))
        names = self._kernel_names()
        by_kernel = {names[d]: d for d in settings.drives if d in names}
        # The maximum is checked on the last reading of each drive: an average would only delay full speed.
        hot = [
            temp
            for name, temp in temps_state.raw.items()
            if temp >= min(settings.limits_of(by_kernel.get(name.split()[0], ""))[2], drive_ceiling(name.split()[0]))
        ]
        if hot:
            return SAFETY_HOT, max(hot)
        stale = self._stale(latest, stale_after)
        waiting = time.monotonic() - started < stale_after
        if not waiting and stale:
            return SAFETY_STALE, None
        return None, None

    def watch_drives(
        self, settings: Settings, temps_state: DriveTemps, started: float, stale_after: float
    ) -> tuple[str | None, float | None]:
        """drive_danger, with the drive names refreshed first."""
        self._refresh_names()
        return self.drive_danger(settings, temps_state, started, stale_after)

    def _manual_step(self, settings: Settings, stale_after: float, started: float) -> None:
        """Check the drives once; a drive at its maximum, old temperatures or a stopped hddfancontrol put every fan at full speed."""
        lost = self._lost
        if lost is not None:
            latest = self._latest()
            if latest and latest["time"] != lost:
                self._lost = lost = None
        reason: str | None
        hottest: float | None
        if lost is not None:
            reason, hottest = SAFETY_STALE, None
        else:
            reason, hottest = self.drive_danger(settings, self._temps, started, stale_after)
        began = reason is not None and not self.safety
        with self._manual_lock:
            if began:
                self.safety = True
                self.safety_reason = reason
            if self.safety:
                # At every step, not only the first: a fan whose write failed must not stay slow next to a hot drive.
                self._full_speed(list(self.writer.values) + [p.path for p in settings.pwms])
        if began:
            if reason == SAFETY_HOT:
                self._log(f"WARNING: a drive is at {hottest:g} °C, every fan goes to full speed (HFC-206)")
            else:
                self._log("WARNING: no recent drive temperature, every fan goes to full speed (HFC-207)")

    def status(self) -> dict[str, Any]:
        """Return the state as JSON-ready data."""
        return {
            "mode": self.mode,
            "safety": self.safety,
            "safety_reason": self.safety_reason,
            "error": self.error,
            "values": dict(self.writer.values),
            # How long the writes of an output have failed, from the first to the last one.
            "unwritable": {
                path: {"error": failure.error, "seconds": failure.last - failure.first}
                for path, failure in dict(self._unwritable).items()
            },
            "auto": {
                "hottest": self.auto.hottest,
                "speed": self.auto.speed,
                "failsafe": self.auto.failsafe,
                "speeds": dict(self.auto.speeds),
            },
        }
