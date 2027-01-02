"""Auto mode, manual control and their safety rules."""

from __future__ import annotations

import asyncio
import errno
import json
import os
import shutil
import stat
import threading
import time
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from conftest import HangThreads

from hddfancontrol_webui import fancontrol
from hddfancontrol_webui.const import BMC_PWM
from hddfancontrol_webui.fancontrol import DriveTemps, FanController, PiController, PwmWriter, speed_to_pwm
from hddfancontrol_webui.settings import Pwm, from_dict
from hddfancontrol_webui.storage import write_atomic

PWM1 = "/sys/class/hwmon/hwmon2/pwm1"
PWM2 = "/sys/class/hwmon/hwmon2/pwm2"


def read(fake_sys: Path, name: str) -> str:
    """Read a file of the fake chip."""
    return (fake_sys / "class" / "hwmon" / "hwmon2" / name).read_text().strip()


def test_speed_to_pwm() -> None:
    """0 stops, above 0 goes from the stop value to 255, a stopped fan gets its start value."""
    pwm = Pwm(PWM1, 200, 75)
    assert speed_to_pwm(0, pwm, running=True) == 0
    assert speed_to_pwm(1, pwm, running=True) == 255
    assert speed_to_pwm(2, pwm, running=True) == 255
    assert speed_to_pwm(0.1, pwm, running=True) == 93
    assert speed_to_pwm(0.1, pwm, running=False) == 200


def test_pi_controller_follows_the_target() -> None:
    """Hotter than the target speeds up, cooler slows down gently, and the limits hold."""
    pi = PiController(target=40, maximum=50, min_speed=0.2)
    assert pi.speed == 1.0
    # Cool drives: the speed goes down at most 10 % per step, to the minimum.
    speeds = [pi.step(35, 20) for _ in range(12)]
    assert speeds[0] == pytest.approx(0.9)
    assert all(a >= b for a, b in zip(speeds, speeds[1:], strict=False))
    assert speeds[-1] == pytest.approx(0.2)
    # Hotter than the target: the speed rises at once and keeps rising.
    hot = [pi.step(43, 20) for _ in range(5)]
    assert hot[0] > 0.2 and hot[-1] > hot[0]
    # At the maximum: full speed whatever the history.
    assert pi.step(50, 20) == 1.0
    # Every drive asleep: minimum speed.
    assert pi.step(None, 20) == 0.2


def test_pi_controller_settles() -> None:
    """A simple thermal model settles near the target without oscillating."""
    pi = PiController(target=40, maximum=50, min_speed=0.0)
    temp = 45.0
    for _ in range(400):
        speed = pi.step(temp, 20)
        # Heat in is constant; heat out grows with the fan speed.
        temp += 0.02 * (48 - temp) - 0.05 * speed * (temp - 25) + 0.02 * (25 - temp) * 0.1
    assert abs(temp - 40) < 1.0


def test_pi_controller_does_not_wind_up() -> None:
    """Hours with the speed at a limit are not paid back later: it moves as soon as the temperature does."""
    pi = PiController(target=40, maximum=50, min_speed=0.2)
    assert pi.step(49, 20) == 1.0  # never above full speed
    for far, near, count, low, high in ((30, 39, 1, 0.35, 0.45), (49, 41, 5, 0.55, 0.75)):
        pi.integral = 0.5
        for _ in range(500):
            limit = pi.step(far, 20)
        assert limit == (0.2 if far < 40 else 1.0)
        for _ in range(count):
            speed = pi.step(near, 20)
        assert low < speed < high


def test_writer_takes_and_gives_back(fake_sys: Path) -> None:
    """The first write sets manual mode; restore gives back the mode, or the value."""
    writer = PwmWriter(fake_sys)
    writer.write(PWM1, 300)
    writer.write(PWM1, 90)
    writer.write(PWM2, -5)
    assert read(fake_sys, "pwm1_enable") == "1"
    assert read(fake_sys, "pwm1") == "90"
    assert read(fake_sys, "pwm2") == "0"
    assert writer.values == {PWM1: 90, PWM2: 0}
    writer.restore()
    # pwm1 was automatic (5): the chip takes over again.
    assert read(fake_sys, "pwm1_enable") == "5"
    # pwm2 was manual already: its value comes back.
    assert read(fake_sys, "pwm2") == "255"
    assert writer.values == {}


def test_writer_without_enable_file(fake_sys: Path) -> None:
    """A PWM output without an enable file is left at full speed."""
    chip = fake_sys / "class" / "hwmon" / "hwmon2"
    (chip / "pwm3").write_text("100\n")
    writer = PwmWriter(fake_sys)
    (chip / "pwm3_enable").unlink(missing_ok=True)
    writer._saved["/sys/class/hwmon/hwmon2/pwm3"] = (None, None)
    writer.restore()
    assert (chip / "pwm3").read_text().strip() == "255"


@pytest.mark.parametrize("mode", ["1", "2"])
def test_an_output_whose_mode_is_read_only(fake_sys: Path, mode: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """One that is always manual (pwm5 and pwm6 of dme1737) takes values all the same; of one that is not, nothing is written."""
    real = Path.write_text

    def write_text(self: Path, *args: Any, **options: Any) -> int:
        """As sysfs for a file with mode 0444, to root too."""
        if self.name == "pwm1_enable":
            raise PermissionError(errno.EACCES, os.strerror(errno.EACCES))
        return real(self, *args, **options)

    real(fake_sys / "class/hwmon/hwmon2/pwm1_enable", mode + "\n")
    monkeypatch.setattr(Path, "write_text", write_text)
    writer = PwmWriter(fake_sys)
    if mode == "1":
        taken_back = [writer.write(PWM1, value) for value in (90, 91)]
        assert taken_back == [False, False] and read(fake_sys, "pwm1") == "91"
        writer.restore()
        assert read(fake_sys, "pwm1") == "255"  # as any that was found in manual mode
    else:
        with pytest.raises(PermissionError):
            writer.write(PWM1, 90)
        assert read(fake_sys, "pwm1") == "128" and not writer._saved


def sample(temps: dict[str, float | None], age: float = 0) -> dict[str, Any]:
    """A temperature sample age seconds old."""
    return {"time": (datetime.now(UTC) - timedelta(seconds=age)).isoformat(), "temps": temps}


@pytest.fixture
def fast(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make asyncio.sleep in the controller nearly instant."""
    real = asyncio.sleep

    async def quick(_: float) -> None:
        await real(0.01)

    monkeypatch.setattr(fancontrol.asyncio, "sleep", quick)


SETTINGS = from_dict(
    {
        "drives": ["/dev/sda", "/dev/sdb"],
        "pwms": [{"path": PWM1, "start": 200, "stop": 75}],
        "hwmons": [{"path": "/sys/class/hwmon/hwmon1/temp1_input"}],
        "control_mode": "auto",
        "target_temp": 40,
        "drive_temp_max": 50,
        "interval_s": 1,
    }
)


@pytest.mark.parametrize("manual", [False, True])
async def test_the_control_waits_for_no_thread(
    fake_sys: Path, fast: None, hang_threads: HangThreads, monkeypatch: pytest.MonkeyPatch, manual: bool
) -> None:
    """Next to a drive that gets hot the fans go to full speed also while every shared thread hangs (a disk of /config)."""
    hang_threads()
    monkeypatch.setattr(fancontrol, "NAMES_REFRESH_S", 0.0)
    temps: dict[str, float | None] = {"sda A": 30.0}
    settings = replace(SETTINGS, hwmons=())
    fans = FanController(PwmWriter(fake_sys), lambda: sample(temps), lambda text: None, lambda: {"/dev/sda": "sda"})
    if manual:
        fans.start_manual(settings)
        await asyncio.sleep(0.05)
        fans.set_manual(PWM1, 60)
    else:
        fans.start_control(settings)
    await steps(20)
    assert int(read(fake_sys, "pwm1")) < 200
    temps["sda A"] = 70.0
    await steps(5)
    assert read(fake_sys, "pwm1") == "255"
    assert fans.watch_drives(settings, DriveTemps(60), time.monotonic(), 120)[0] == "hot"  # that of the PWM test too
    await fans.stop()


async def test_a_failing_log_never_keeps_the_fans_slow(fake_sys: Path, fast: None) -> None:
    """A log that raises (stdout gone: BrokenPipeError) never stops the loop nor the full speed of a failure, nor restore."""

    def broken(text: str) -> None:
        raise BrokenPipeError(32, "Broken pipe")

    state: dict[str, Any] = {"fail": False}

    def latest() -> dict[str, Any]:
        if state["fail"]:
            raise RuntimeError("log unreadable")
        return sample({"sda": 30.0, "sdb": 30.0, "coretemp": 30.0})

    value = fake_sys / "class/hwmon/hwmon2/pwm1"
    fans = FanController(PwmWriter(fake_sys), latest, broken)
    fans.start_control(SETTINGS)
    await asyncio.sleep(0.1)
    assert fans.active and value.read_text().strip() != "255"
    state["fail"] = True
    for _ in range(100):
        if fans.error is not None:
            break
        await asyncio.sleep(0.01)
    assert fans.error is not None and value.read_text().strip() == "255"
    assert fans._task is not None and not fans._task.done()  # the loop goes on
    await fans.stop()
    assert read(fake_sys, "pwm1_enable") == "5"


async def test_stop_restores_even_when_the_loop_failed(fake_sys: Path) -> None:
    """A control task that ended with an error raises it at stop, after the fans were given back."""
    fans = FanController(PwmWriter(fake_sys), lambda: None, lambda text: None)
    fans.writer.write(PWM1, 40)
    fans.mode = "curve"

    async def boom() -> None:
        raise RuntimeError("loop died")

    fans._task = asyncio.create_task(boom())
    await asyncio.sleep(0)
    with pytest.raises(RuntimeError):
        await fans.stop()
    assert read(fake_sys, "pwm1_enable") == "5" and fans.mode is None


async def test_a_stop_goes_on_when_the_fans_cannot_be_given_back(fake_sys: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Its reason is in the log: the programs are stopped all the same, and the web UI ends."""
    lines: list[str] = []
    fans = FanController(PwmWriter(fake_sys), lambda: None, lines.append)
    fans.mode = "manual"

    def refuse() -> None:
        raise OSError(errno.EIO, "Input/output error")

    monkeypatch.setattr(fans.writer, "restore", refuse)
    await fans.stop()
    assert lines[-1] == "Cannot restore the fans (HFC-211): [Errno 5] Input/output error" and fans.mode is None


async def test_auto_mode_drives_the_fans(fake_sys: Path, fast: None) -> None:
    """The hottest drive, not the hwmon input, sets the speed."""
    latest = sample({"sda": 35.0, "sdb": None, "coretemp": 90.0})
    lines: list[str] = []
    fans = FanController(PwmWriter(fake_sys), lambda: latest, lines.append)
    fans.start_control(SETTINGS)
    assert fans.active
    await asyncio.sleep(0.1)
    assert fans.auto.hottest == 35.0
    assert fans.auto.speed is not None and fans.auto.speed < 1.0
    assert read(fake_sys, "pwm1_enable") == "1"
    await fans.stop()
    assert read(fake_sys, "pwm1_enable") == "5"
    assert not fans.active and fans.mode is None


def test_hottest_counts_every_drive_of_an_interface() -> None:
    """An interface name gives several drives: all of them count, the hwmon inputs do not."""
    latest = sample({"sda A": 35.0, "sdb B": 52.0, "sdc C": None, "coretemp.0/1": 90.0})
    assert DriveTemps(0).hottest(latest, 1) == 52.0
    assert DriveTemps(0).hottest(sample({"sda A": 35.0, "sdb B": 41.0}), 0) == 41.0
    assert DriveTemps(0).hottest(sample({"sda A": None, "coretemp.0/1": 90.0}), 1) is None
    # Fewer values than hwmon inputs: no drive, never an hwmon value taken for one.
    assert DriveTemps(0).hottest(sample({"coretemp.0/1": 90.0}), 2) is None


def test_null_drive_keeps_its_last_temperature_for_a_while() -> None:
    """A failed probe (null) of a hot drive keeps it counting; a drive asleep for long drops out."""
    temps = DriveTemps(hold_s=100)
    start = datetime.now(UTC)

    def at(seconds: float, value: float | None) -> dict[str, Any]:
        return {
            "time": (start + timedelta(seconds=seconds)).isoformat(),
            "temps": {"sda A": value, "sdb B": 30.0, "cpu": 70.0},
        }

    assert temps.hottest(at(0, 48.0), 1) == 48.0
    assert temps.hottest(at(60, None), 1) == 48.0
    assert temps.hottest(at(100, None), 1) == 48.0
    assert temps.hottest(at(160, None), 1) == 30.0
    assert temps.hottest(at(200, None), 1) == 30.0
    assert temps.hottest(None, 1) is None
    # Awake again, its average begins anew: those of before it slept say nothing now.
    average = DriveTemps(hold_s=100, average=3)
    for seconds, value in ((0, 48.0), (60, 48.0), (120, None), (240, None)):
        average.per_drive(at(seconds, value), 1)
    assert average.per_drive(at(300, 33.0), 1) == {"sda A": 33.0, "sdb B": 30.0}


def test_sensor_speed() -> None:
    """A sensor with a range asks for a speed in proportion; one without a range asks for nothing."""
    hwmons = from_dict(
        {
            "hwmons": [
                {"path": "/sys/class/hwmon/hwmon1/temp1_input", "temp_min": 40, "temp_max": 60},
                {"path": "/sys/class/hwmon/hwmon1/temp2_input"},
                {"path": "/sys/class/hwmon/hwmon1/temp3_input", "temp_min": 30, "temp_max": 40},
            ]
        }
    ).hwmons
    latest = sample({"sda A": 35.0, "a/1": 50.0, "b/1": 99.0, "c/1": 20.0})
    assert fancontrol._sensor_speed(latest, hwmons) == 0.5
    assert fancontrol._sensor_speed(sample({"sda A": 35.0, "a/1": 70.0, "b/1": 0.0, "c/1": 0.0}), hwmons) == 1.0
    assert fancontrol._sensor_speed(latest, ()) == 0.0
    assert fancontrol._sensor_speed(sample({"sda A": 35.0, "a/1": None, "b/1": None, "c/1": None}), hwmons) == 0.0
    assert fancontrol._sensor_speed(None, hwmons) == 0.0


async def test_auto_mode_follows_a_hot_sensor(fake_sys: Path, fast: None) -> None:
    """A sensor with a range past its maximum puts the fans at full speed with cool drives."""
    settings = from_dict(
        {
            "drives": ["/dev/sda"],
            "pwms": [{"path": PWM1, "start": 200, "stop": 75}],
            "hwmons": [
                {"path": "/sys/class/hwmon/hwmon1/temp1_input", "temp_min": 40, "temp_max": 60},
                {"path": "/sys/class/hwmon/hwmon1/temp2_input"},
            ],
            "control_mode": "auto",
            "interval_s": 1,
        }
    )
    lines: list[str] = []
    latest = sample({"sda A": 30.0, "x/1": 65.0, "y/1": 90.0})
    fans = FanController(PwmWriter(fake_sys), lambda: latest, lines.append)
    fans.start_control(settings)
    await asyncio.sleep(0.1)
    assert fans.auto.hottest == 30.0 and fans.auto.speed == 1.0
    assert read(fake_sys, "pwm1") == "255"
    assert any("temp2_input" in line and "range" in line for line in lines)
    await fans.stop()


@pytest.mark.parametrize("mode", ["curve", "auto"])
@pytest.mark.parametrize("lost", ["sensor", "drive"])
async def test_a_lost_sensor_or_drive_asks_for_full_speed(fake_sys: Path, fast: None, mode: str, lost: str) -> None:
    """With sensor_lost or drive_lost, cool drives do not slow the fans: what the missing one would ask for is unknown."""
    settings = from_dict(
        {
            "drives": ["/dev/sda"],
            "pwms": [{"path": PWM1, "start": 200, "stop": 75}],
            "control_mode": mode,
            "interval_s": 1,
        }
    )
    lines: list[str] = []
    latest = sample({"sda A": 30.0})
    fans = FanController(PwmWriter(fake_sys), lambda: latest, lines.append)
    fans.start_control(settings, **{f"{lost}_lost": True})
    await asyncio.sleep(0.2)
    # Not the failsafe: the drives are measured, and their temperature is shown.
    assert fans.auto.hottest == 30.0 and fans.auto.speed == 1.0 and not fans.auto.failsafe
    assert read(fake_sys, "pwm1") == "255"
    assert any(lost in line and "missing" in line and "full speed" in line for line in lines)
    await fans.stop()
    # The same drives without it: the fans slow down.
    fans.start_control(settings)
    await asyncio.sleep(0.2)
    assert fans.auto.speed is not None and fans.auto.speed < 1.0
    assert len([line for line in lines if "missing" in line]) == 1
    await fans.stop()


@pytest.mark.parametrize("mode", ["curve", "auto"])
async def test_a_fan_whose_drives_were_all_left_out(fake_sys: Path, fast: None, mode: str) -> None:
    """It alone is at full speed: nothing says what it needs. The others go on with the drives that are measured."""
    fan = {"start": 200, "stop": 75}
    settings = from_dict(
        {
            "drives": ["/dev/sda", "/dev/sdb"],
            "pwms": [{"path": PWM1, **fan}, {"path": PWM2, **fan, "drives": ["/dev/sdb"]}],
            "control_mode": mode,
            "interval_s": 1,
        }
    )
    lines: list[str] = []
    fans = FanController(PwmWriter(fake_sys), lambda: sample({"sda A": 30.0}), lines.append)
    fans.start_control(settings, unguided=[PWM2])
    await asyncio.sleep(0.2)
    assert fans.auto.speeds[PWM2] == 1.0 and fans.auto.speeds[PWM1] < 1.0 and not fans.blind(settings)
    assert read(fake_sys, "pwm2") == "255" and read(fake_sys, "pwm1") != "255"
    assert any("left out" in line and PWM2 in line and PWM1 not in line for line in lines)
    await fans.stop()
    # Without it a drive that is not in the samples would ask for nothing.
    fans.start_control(settings)
    await asyncio.sleep(0.2)
    assert fans.auto.speeds[PWM2] < 1.0
    await fans.stop()


async def test_auto_mode_failsafe(fake_sys: Path, fast: None, monkeypatch: pytest.MonkeyPatch) -> None:
    """Without a temperature for an hour, full speed; when they come, control resumes."""
    current: dict[str, Any] = {"value": None}
    lines: list[str] = []
    monkeypatch.setattr(fancontrol, "time", _Later())
    fans = FanController(PwmWriter(fake_sys), lambda: current["value"], lines.append)
    fans.start_control(SETTINGS)
    await asyncio.sleep(0.1)
    assert fans.auto.failsafe and fans.auto.speed == 1.0
    assert read(fake_sys, "pwm1") == "255"
    current["value"] = sample({"sda": 30.0, "coretemp.0/1": 60.0})
    await asyncio.sleep(0.1)
    assert not fans.auto.failsafe
    assert any("full speed" in line for line in lines) and any("resumes" in line for line in lines)
    auto = fans.status()["auto"]
    assert auto["hottest"] == 30.0 and max(auto["speeds"].values()) < 1.0
    current["value"] = None  # for a moment: it is no failure yet, but the page must not show the numbers of before
    await asyncio.sleep(0.1)
    speeds = dict.fromkeys(auto["speeds"], 1.0)
    assert fans.status()["auto"] == {"hottest": None, "speed": 1.0, "failsafe": False, "speeds": speeds}
    await fans.stop()


class _Later:
    """The clock of fancontrol, one hour ahead once the controller has started, to end the grace period."""

    def __init__(self) -> None:
        """Start on time."""
        self.calls = 0

    def monotonic(self) -> float:
        """The real clock at the first call (the start), plus one hour from the second on."""
        self.calls += 1
        return time.monotonic() + (3600 if self.calls > 1 else 0)


async def test_manual_control(fake_sys: Path, fast: None) -> None:
    """Manual values are written; a hot drive forces full speed and blocks the sliders."""
    current: dict[str, Any] = {"value": sample({"sda": 35.0, "coretemp.0/1": 60.0})}
    lines: list[str] = []
    fans = FanController(PwmWriter(fake_sys), lambda: current["value"], lines.append)
    with pytest.raises(RuntimeError):
        fans.set_manual(PWM2, 10)
    fans.start_manual(SETTINGS)
    fans.set_manual(PWM2, 60)
    assert read(fake_sys, "pwm2") == "60"
    current["value"] = sample({"sda": 51.0, "coretemp.0/1": 60.0})
    await asyncio.sleep(0.1)
    assert fans.safety
    assert read(fake_sys, "pwm2") == "255" and read(fake_sys, "pwm1") == "255"
    fans.set_manual(PWM2, 10)
    assert read(fake_sys, "pwm2") == "255"
    assert fans.status()["safety"] is True
    await fans.stop()
    assert read(fake_sys, "pwm1_enable") == "5"
    status = fans.status()  # nothing of it is left for the control that comes next, nor for the alerts
    assert (status["safety"], status["safety_reason"], status["values"]) == (False, None, {})


async def test_manual_control_without_recent_temperatures(fake_sys: Path, fast: None, monkeypatch: pytest.MonkeyPatch) -> None:
    """With drives set, temperatures that stop coming in put the fans at full speed; without drives, nothing does."""
    monkeypatch.setattr(fancontrol, "time", _Later())
    old = sample({"sda A": 30.0, "coretemp.0/1": 50.0}, age=3600)
    lines: list[str] = []
    fans = FanController(PwmWriter(fake_sys), lambda: old, lines.append)
    fans.start_manual(SETTINGS)
    fans.set_manual(PWM2, 60)
    await asyncio.sleep(0.1)
    assert fans.safety and fans.status()["safety_reason"] == "stale"
    assert read(fake_sys, "pwm2") == "255" and read(fake_sys, "pwm1") == "255"
    assert any("no recent drive temperature" in line for line in lines)
    await fans.stop()
    assert fans.status()["safety_reason"] is None

    monkeypatch.setattr(fancontrol, "time", _Later())
    no_drives = from_dict({"pwms": [{"path": PWM1, "start": 200, "stop": 75}], "interval_s": 1})
    fans = FanController(PwmWriter(fake_sys), lambda: None, lines.append)
    fans.start_manual(no_drives)
    fans.set_manual(PWM1, 90)
    await asyncio.sleep(0.1)
    assert not fans.safety and read(fake_sys, "pwm1") == "90"
    await fans.stop()


async def test_manual_control_without_drives_ignores_an_old_sample(fake_sys: Path, fast: None) -> None:
    """With no drive chosen nothing is measured: a hot drive in the last line of the log is of another day, the sliders work."""
    old = sample({"sda A": 70.0}, age=86400)
    fans = FanController(PwmWriter(fake_sys), lambda: old, lambda text: None)
    fans.start_manual(from_dict({"pwms": [{"path": PWM1, "start": 200, "stop": 75}], "interval_s": 1}))
    await asyncio.sleep(0.05)
    fans.set_manual(PWM1, 90)
    await asyncio.sleep(0.05)
    assert not fans.safety and read(fake_sys, "pwm1") == "90"
    await fans.stop()


def test_manual_step_after_hddfancontrol_ended(fake_sys: Path) -> None:
    """A stopped hddfancontrol counts as stale in manual control, unless a newer sample came meanwhile."""
    current: dict[str, Any] = {"value": sample({"sda": 30.0, "coretemp.0/1": 50.0})}
    fans = FanController(PwmWriter(fake_sys), lambda: current["value"], lambda text: None)
    started = time.monotonic()
    fans.measuring_lost()
    current["value"] = sample({"sda": 30.0, "coretemp.0/1": 50.0}, age=-60)  # newer: measuring again
    fans._manual_step(SETTINGS, 3600, started)
    assert not fans.safety and fans._lost is None
    fans.measuring_lost()
    fans._manual_step(SETTINGS, 3600, started)
    assert fans.safety and fans.safety_reason == "stale"
    assert read(fake_sys, "pwm1") == "255"


def test_a_sample_after_the_clock_went_back_counts(fake_sys: Path) -> None:
    """hddfancontrol ended and measures again: its new sample counts, though an hour older by a clock that was set back."""
    current: dict[str, Any] = {"value": sample({"sda": 30.0, "coretemp.0/1": 50.0}, age=-3600)}
    fans = FanController(PwmWriter(fake_sys), lambda: current["value"], lambda text: None)
    fans.measuring_lost()
    current["value"] = sample({"sda": 30.0, "coretemp.0/1": 50.0})
    fans._manual_step(SETTINGS, 3600, time.monotonic())
    assert not fans.safety and fans._lost is None
    # The same for the fans in curve or auto mode.
    current["value"] = sample({"sda": 30.0, "coretemp.0/1": 50.0}, age=-3600)
    fans.measuring_lost()
    current["value"] = sample({"sda": 30.0, "coretemp.0/1": 50.0})
    controllers = {PWM1: PiController(40, 50, 0.2)}
    fans._control_step(SETTINGS, controllers, {}, 1, 120, time.monotonic())
    assert fans._lost is None and not fans.auto.failsafe and fans.auto.hottest == 30.0


def test_stale_temperatures_are_told_whatever_the_clock_does(fake_sys: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The time given to the first sample is measured on a steady clock: one set back an hour does not add an hour to it."""

    class Back(datetime):
        """The clock of the host, an hour back since the start."""

        @classmethod
        def now(cls, tz: Any = None) -> Back:  # type: ignore[override]  # matches datetime.now
            """The real time less one hour."""
            return cls.fromtimestamp(datetime.now(tz).timestamp() - 3600, tz)

    fans = FanController(PwmWriter(fake_sys), lambda: None, lambda text: None)
    monkeypatch.setattr(fancontrol, "datetime", Back)
    assert fans.drive_danger(SETTINGS, DriveTemps(60), time.monotonic(), 120) == (None, None)
    assert fans.drive_danger(SETTINGS, DriveTemps(60), time.monotonic() - 121, 120) == ("stale", None)


def test_drive_danger_checks_the_last_reading(fake_sys: Path) -> None:
    """A drive is at its maximum on its last reading, never on an average that lags behind."""
    current: dict[str, Any] = {}
    fans = FanController(PwmWriter(fake_sys), lambda: current["value"], lambda text: None)
    temps = DriveTemps(60, average=3)
    started = time.monotonic()
    for age, temp in ((20, 40.0), (10, 40.0), (0, 52.0)):  # averages 40, 40, then 44: under 50
        current["value"] = sample({"sda": temp, "coretemp.0/1": 50.0}, age=age)
        reason, hottest = fans.drive_danger(SETTINGS, temps, started, 3600)
    assert (reason, hottest) == ("hot", 52.0)
    current["value"] = sample({"sda": 58.0, "sdb": 53.0, "coretemp.0/1": 50.0})
    assert fans.drive_danger(SETTINGS, DriveTemps(60), started, 3600) == ("hot", 58.0)  # the hottest of them


async def test_auto_mode_survives_an_error(fake_sys: Path, fast: None, caplog: pytest.LogCaptureFixture) -> None:
    """An unexpected error puts the fans at full speed, the loop goes on, and control resumes."""
    current: dict[str, Any] = {"value": "broken"}
    lines: list[str] = []
    fans = FanController(PwmWriter(fake_sys), lambda: current["value"], lines.append)
    fans.start_control(SETTINGS)
    await asyncio.sleep(0.1)
    assert fans.active and fans.error is not None and fans.status()["error"] == fans.error
    assert read(fake_sys, "pwm1") == "255"
    assert sum("fan control failed" in line for line in lines) == 1
    # And once with the lines of code that led to it, for whoever opens an issue.
    (record,) = [one for one in caplog.records if one.getMessage() == "Fan control failed (HFC-208)"]
    assert record.exc_info is not None and record.exc_info[1] is not None
    current["value"] = sample({"sda": 30.0, "coretemp.0/1": 50.0})
    await asyncio.sleep(0.1)
    assert fans.error is None and any("works again" in line for line in lines)
    await fans.stop()
    assert read(fake_sys, "pwm1_enable") == "5"


def test_manual_full_speed_is_written_again_after_a_failure(fake_sys: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A fan whose write fails when a drive gets hot is tried again at every step, not left at the user's value."""
    started = time.monotonic()
    hot = sample({"sda": 70.0, "coretemp.0/1": 50.0})
    lines: list[str] = []
    writer = PwmWriter(fake_sys)
    fans = FanController(writer, lambda: hot, lines.append)
    fans.mode = "manual"
    fans.set_manual(PWM1, 10)
    write = writer.write

    def failing(path: str, value: int, chip: str | None = None) -> None:
        raise OSError(5, "Input/output error")

    monkeypatch.setattr(writer, "write", failing)
    fans._manual_step(SETTINGS, 3600, started)
    assert fans.safety and writer.values[PWM1] == 10
    monkeypatch.setattr(writer, "write", write)
    fans._manual_step(SETTINGS, 3600, started)
    assert writer.values[PWM1] == 255
    assert sum("every fan goes to full speed" in line for line in lines) == 1


async def test_failed_writes_are_told_once_and_timed(fake_sys: Path, fast: None, monkeypatch: pytest.MonkeyPatch) -> None:
    """A fan whose writes fail is logged once per error, with how long it lasts, over a restart too, until a write works."""
    lines: list[str] = []
    writer = PwmWriter(fake_sys)
    fans = FanController(writer, lambda: None, lines.append)
    clock = [1000.0]
    monkeypatch.setattr(fancontrol.time, "monotonic", lambda: clock[0])
    write = writer.write
    error = OSError(5, "Input/output error")

    def failing(path: str, value: int, chip: str | None = None) -> None:
        if path == PWM1:
            raise error
        write(path, value)

    def said(text: str) -> int:
        return sum(text in line for line in lines)

    monkeypatch.setattr(writer, "write", failing)
    fans._write(SETTINGS.pwms[0], 1.0)
    assert fans.status()["unwritable"] == {PWM1: {"error": "Input/output error", "seconds": 0.0}}
    clock[0] += 130
    fans._full_speed([PWM1, PWM2])
    assert fans.status()["unwritable"] == {PWM1: {"error": "Input/output error", "seconds": 130.0}}
    assert said("cannot write") == 1 and read(fake_sys, "pwm2") == "255"
    # Another error is logged again, and the time goes on.
    error = OSError(16, "Device or resource busy")
    fans._write(SETTINGS.pwms[0], 1.0)
    assert said("cannot write") == 2 and fans.status()["unwritable"][PWM1]["seconds"] == 130.0
    # Saving the settings (a stop and a start) does not make the fan look right; taking it out of them does.
    await fans.stop()
    fans.start_control(SETTINGS)
    assert PWM1 in fans.status()["unwritable"]
    await fans.stop()
    fans.start_control(replace(SETTINGS, pwms=()))
    assert not fans.status()["unwritable"]
    await fans.stop()
    # A write that works ends it, from the loop or from a slider.
    fans._write(SETTINGS.pwms[0], 1.0)
    monkeypatch.setattr(writer, "write", write)
    fans._write(SETTINGS.pwms[0], 1.0)
    assert not fans.status()["unwritable"] and said("can be written again") == 1
    monkeypatch.setattr(writer, "write", failing)
    fans._write(SETTINGS.pwms[0], 1.0)
    monkeypatch.setattr(writer, "write", write)
    fans.mode = "manual"
    fans.set_manual(PWM1, 90)
    assert not fans.status()["unwritable"] and said("can be written again") == 2
    await fans.stop()


async def test_manual_control_survives_an_error(fake_sys: Path, fast: None) -> None:
    """An unexpected error in manual control puts every fan touched at full speed and blocks the sliders."""
    current: dict[str, Any] = {"value": sample({"sda": 35.0, "coretemp.0/1": 60.0})}
    fans = FanController(PwmWriter(fake_sys), lambda: current["value"], lambda _: None)
    fans.start_manual(SETTINGS)
    fans.set_manual(PWM2, 60)
    current["value"] = "broken"
    await asyncio.sleep(0.1)
    assert fans.active and fans.safety and fans.safety_reason == "error" and fans.error
    assert read(fake_sys, "pwm1") == "255" and read(fake_sys, "pwm2") == "255"
    fans.set_manual(PWM2, 10)
    assert read(fake_sys, "pwm2") == "255"
    await fans.stop()
    assert fans.error is None and not fans.safety and fans.safety_reason is None


async def test_manual_values_never_land_after_stop(fake_sys: Path, fast: None) -> None:
    """Values set from worker threads while manual control ends are refused, never written after the restore."""
    fans = FanController(PwmWriter(fake_sys), lambda: sample({"sda": 30.0, "coretemp.0/1": 50.0}), lambda _: None)
    fans.start_manual(SETTINGS)
    fans.set_manual(PWM1, 90)

    def slider() -> bool:
        """Move the slider until manual control has ended; True when a value was refused."""
        end = time.monotonic() + 5
        value = 0
        while time.monotonic() < end:
            try:
                fans.set_manual(PWM1, value % 100)
            except RuntimeError:
                return True
            value += 1
        return False

    threads = [asyncio.to_thread(slider) for _ in range(4)]
    await asyncio.sleep(0.01)
    *refused, _ = await asyncio.gather(*threads, fans.stop())
    assert all(refused)
    assert read(fake_sys, "pwm1_enable") == "5"
    assert fans.writer.values == {}


A = "/dev/disk/by-id/ata-A"
B = "/dev/disk/by-id/ata-B"
NAMES = {A: "sda", B: "sdb"}


async def steps(count: int) -> None:
    """Wait for about count control steps (asyncio.sleep is short with the fast fixture)."""
    for _ in range(count):
        await asyncio.sleep(1)


def test_curve_speed() -> None:
    """The curve: minimum up to the minimum temperature, full speed from the maximum, a line between."""
    assert fancontrol.curve_speed(25, 30, 50, 0.2) == 0.2
    assert fancontrol.curve_speed(40, 30, 50, 0.2) == pytest.approx(0.6)
    assert fancontrol.curve_speed(55, 30, 50, 0.2) == 1.0


async def test_curve_mode_cools_down_before_slowing(fake_sys: Path, fast: None) -> None:
    """A drive going back and forth by one degree keeps its speed; cooler by the margin, the fans slow down gently."""
    current: dict[str, Any] = {"temp": 40.0}
    settings = from_dict(
        {
            "drives": [A],
            "pwms": [{"path": PWM1, "start": 200, "stop": 75}],
            "drive_temp_min": 30,
            "drive_temp_max": 50,
            "min_fan_speed_prct": 20,
            "interval_s": 1,
        }
    )

    def latest() -> dict[str, Any]:
        return {"time": datetime.now(UTC).isoformat(), "temps": {"sda A": current["temp"]}}

    fans = FanController(PwmWriter(fake_sys), latest, lambda _: None, lambda: NAMES)
    fans.start_control(settings)
    await steps(30)
    assert fans.mode == "curve" and fans.auto.speed == pytest.approx(0.6)
    current["temp"] = 39.0
    await steps(20)
    assert fans.auto.speed == pytest.approx(0.6)  # one degree back: no change
    current["temp"] = 41.0
    await steps(20)
    assert fans.auto.speed == pytest.approx(0.64)  # warmer: at once
    current["temp"] = 30.0
    seen = []
    for _ in range(30):
        await steps(1)
        seen.append(fans.auto.speed)
    # Slowing down takes steps of at most 10 %, down to the minimum.
    assert any(speed is not None and 0.2 < speed < 0.6 for speed in seen)
    assert fans.auto.speed == pytest.approx(0.2)
    current["temp"] = 50.0
    await steps(5)
    assert fans.auto.speed == 1.0
    await fans.stop()


async def test_a_fan_that_stands_still_gets_its_start_value(
    fake_sys: Path, fast: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The value that keeps a fan turning does not get it going: the first one after a stop is the start value, once."""
    current = {"temp": 30.0}
    settings = from_dict(
        {
            "drives": [A],
            "pwms": [{"path": PWM1, "start": 200, "stop": 75}],
            "drive_temp_min": 30,
            "drive_temp_max": 50,
            "min_fan_speed_prct": 0,
            "interval_s": 1,
        }
    )
    writer = PwmWriter(fake_sys)
    written: list[int] = []
    real = writer.write

    def write(path: str, value: int, chip: str | None = None) -> bool:
        written.append(value)
        return real(path, value, chip)

    monkeypatch.setattr(writer, "write", write)
    fans = FanController(
        writer,
        lambda: {"time": datetime.now(UTC).isoformat(), "temps": {"sda A": current["temp"]}},
        lambda _: None,
        lambda: NAMES,
    )
    fans.start_control(settings)
    await steps(40)
    assert written[-1] == 0 and 200 not in written
    current["temp"] = 32.0  # 10 %
    count = len(written)
    await steps(10)
    started = [value for value in written[count:] if value]
    assert started[0] == 200 and set(started[1:]) == {93}
    await fans.stop()


async def test_fan_groups_and_drive_limits(fake_sys: Path, fast: None) -> None:
    """Each fan follows its own drives with their own limits; a fan of drives that are gone follows every drive."""
    settings = from_dict(
        {
            "drives": [A, B],
            "pwms": [
                {"path": PWM1, "start": 200, "stop": 75, "drives": [A]},
                {"path": PWM2, "start": 200, "stop": 75, "drives": [B]},
            ],
            "drive_limits": {A: {"min": 30, "max": 40}, B: {"max": 50}},
            "drive_temp_min": 30,
            "drive_temp_max": 50,
            "min_fan_speed_prct": 0,
            "interval_s": 1,
        }
    )
    sample = sample_now = {"temps": {"sda A": 40.0, "sdb B": 35.0}}
    names = dict(NAMES)

    def latest() -> dict[str, Any]:
        return {"time": datetime.now(UTC).isoformat(), **sample_now}

    lines: list[str] = []
    fans = FanController(PwmWriter(fake_sys), latest, lines.append, lambda: names)
    fans.start_control(settings)
    await steps(40)
    assert f"Own limits: {A.rsplit('/', 1)[-1]} min 30 °C, max 40 °C; {B.rsplit('/', 1)[-1]} max 50 °C" in lines
    # sda is at its own maximum (40): full speed; sdb at 35 of 30-50: a quarter.
    assert fans.auto.speeds[PWM1] == 1.0
    assert fans.auto.speeds[PWM2] == pytest.approx(0.25)
    # The page shows the hottest drive and the fastest fan.
    assert fans.auto.hottest == 40.0 and fans.auto.speed == 1.0
    # Drive B is gone from the host: its fan follows every drive.
    names.pop(B)
    fans._names_at = -1e9
    await steps(20)
    assert fans.auto.speeds[PWM2] == 1.0
    assert sample is sample_now
    await fans.stop()


async def test_auto_mode_follows_each_drive_target(fake_sys: Path, fast: None) -> None:
    """In the auto mode a drive over its own target counts more than a hotter drive under its own."""
    settings = from_dict(
        {
            "drives": [A, B],
            "pwms": [{"path": PWM1, "start": 200, "stop": 75}],
            "control_mode": "auto",
            "drive_limits": {B: {"target": 30, "max": 40}},
            "target_temp": 40,
            "drive_temp_max": 50,
            "interval_s": 1,
        }
    )
    sample = {"temps": {"sda A": 39.0, "sdb B": 40.0}}
    fans = FanController(
        PwmWriter(fake_sys), lambda: {"time": datetime.now(UTC).isoformat(), **sample}, lambda _: None, lambda: NAMES
    )
    fans.start_control(settings)
    await steps(10)
    assert fans.auto.speed == 1.0  # sdb is at its own maximum
    # Both under their targets (sda by 5, sdb by 1): the fans slow down.
    sample["temps"] = {"sda A": 35.0, "sdb B": 29.0}
    await steps(30)
    slow = fans.auto.speed
    assert slow is not None and slow < 1.0
    # sdb 6 over its own target, sda cooler than ever: the fans speed up for sdb.
    sample["temps"] = {"sda A": 34.0, "sdb B": 36.0}
    await steps(10)
    assert fans.auto.speed is not None and fans.auto.speed > slow
    await fans.stop()


async def test_restore_off_still_gives_back_a_fan_nobody_drives(fake_sys: Path, tmp_path: Path, fast: None) -> None:
    """RESTORE_FAN_SETTINGS=false is for the fans of the settings: one let go while its chip was gone gets its mode back."""
    hwmon = fake_sys / "class" / "hwmon"
    second_chip(fake_sys, 3)
    other = "/sys/class/hwmon/hwmon3/pwm1"
    fans = FanController(PwmWriter(fake_sys), lambda: sample({"sda A": 30.0}), lambda text: None)
    fans.start_manual(SETTINGS)
    fans.set_manual(other, 0)
    (hwmon / "hwmon3").rename(tmp_path / "gone")
    await fans.stop()
    assert fans.give_back_owed() == []
    fans.start_control(replace(SETTINGS, restore_fan_settings=False))
    await steps(3)
    (tmp_path / "gone").rename(hwmon / "hwmon3")
    await fans.stop(leave=True)
    assert output(hwmon / "hwmon3") == ("2", "0")
    assert output(hwmon / "hwmon2") == ("1", "255")


async def test_restore_off_leaves_full_speed(fake_sys: Path, fast: None) -> None:
    """With restore_fan_settings off, the fans stay at full speed when the web UI exits, not at a restart."""
    settings = from_dict({**SETTINGS.to_dict(), "restore_fan_settings": False})
    fans = FanController(PwmWriter(fake_sys), lambda: sample({"sda": 30.0, "coretemp.0/1": 50.0}), lambda _: None)
    fans.start_control(settings)
    await steps(10)
    # A stop to restart (apply) gives the fans back, so the chip's state is never lost.
    await fans.stop()
    assert read(fake_sys, "pwm1_enable") == "5"
    fans.start_control(settings)
    await steps(10)
    for _ in range(2):  # the web UI stops the fans first, then once more with the daemons
        await fans.stop(leave=True)
        assert read(fake_sys, "pwm1") == "255" and read(fake_sys, "pwm1_enable") == "1"


def test_drive_temps_average() -> None:
    """The temperature of a drive is the average of its last samples, each counted once."""
    temps = DriveTemps(hold_s=100, average=3)
    start = datetime.now(UTC)
    for seconds, value in ((0, 40.0), (0, 40.0), (20, 43.0), (40, 46.0), (60, 49.0)):
        result = temps.per_drive({"time": (start + timedelta(seconds=seconds)).isoformat(), "temps": {"sda": value}}, 0)
    assert result == {"sda": pytest.approx(46.0)}


async def test_full_speed_does_not_wait_for_the_average(fake_sys: Path, fast: None) -> None:
    """With AVERAGE, a drive that reaches its maximum puts its fans at full speed at once, in both modes."""
    for mode in ("auto", "curve"):
        current = {"temp": 35.0, "time": datetime.now(UTC)}
        settings = from_dict({**SETTINGS.to_dict(), "drives": [A], "control_mode": mode, "average": 10, "hwmons": []})

        def latest(current: dict[str, Any] = current) -> dict[str, Any]:
            return {"time": current["time"].isoformat(), "temps": {"sda A": current["temp"]}}

        fans = FanController(PwmWriter(fake_sys), latest, lambda _: None, lambda: NAMES)
        fans.start_control(settings)
        await steps(15)
        assert fans.auto.speed is not None and fans.auto.speed < 1.0
        current.update(temp=50.0, time=datetime.now(UTC))
        await steps(3)
        assert fans.auto.speed == 1.0, mode
        assert fans.auto.hottest is not None and fans.auto.hottest < 50.0  # the average is still catching up
        await fans.stop()


@pytest.mark.parametrize("mode", ["auto", "curve"])
@pytest.mark.parametrize(("reading", "target", "maximum"), [(50.0, 45, 50), (65.0, 60, 70)])  # the maximum; the ceiling
def test_the_maximum_alone_gives_full_speed(fake_sys: Path, mode: str, reading: float, target: int, maximum: int) -> None:
    """From the minimum speed to 255 in one step at the maximum: the average, and so the mode by itself, asks for less."""
    settings = from_dict(
        {
            "drives": [A],
            "pwms": [{"path": PWM1, "start": 200, "stop": 75}],
            "control_mode": mode,
            "drive_temp_min": 35,
            "target_temp": target,
            "drive_temp_max": maximum,
            "min_fan_speed_prct": 0,
            "average": 10,
        }
    )
    current = {"value": sample({"sda A": 30.0})}
    fans = FanController(PwmWriter(fake_sys), lambda: current["value"], lambda text: None)
    fans._names, fans._temps = NAMES, DriveTemps(100, settings.average)
    controllers = {PWM1: PiController(settings.target_temp, settings.drive_temp_max, 0.0)}
    asked: dict[str, float] = {}
    started = time.monotonic()

    def step() -> None:
        fans._control_step(settings, controllers, asked, 20, 120, started)

    for _ in range(30):
        step()
    assert fans.writer.values == {PWM1: 0}
    for value, expected in ((reading - 1, False), (reading, True)):
        current["value"] = sample({"sda A": value})
        step()
        assert (fans.writer.values[PWM1] == 255) is expected
        assert fans.auto.hottest is not None and fans.auto.hottest < reading - 5


@pytest.mark.parametrize("mode", ["auto", "curve"])
def test_the_drive_that_asks_for_the_most_decides(fake_sys: Path, mode: str) -> None:
    """One warm drive among cool ones gives the fan its speed, whatever the order of the drives."""
    settings = from_dict(
        {
            "drives": [A, B],
            "pwms": [{"path": PWM1, "start": 200, "stop": 75}],
            "control_mode": mode,
            "drive_temp_min": 30,
            "target_temp": 40,
            "drive_temp_max": 50,
            "min_fan_speed_prct": 0,
        }
    )
    for temps in ({"sda A": 47.0, "sdb B": 31.0}, {"sda A": 31.0, "sdb B": 47.0}):
        fans = FanController(PwmWriter(fake_sys), lambda temps=temps: sample(temps), lambda text: None)
        fans._names, fans._temps = NAMES, DriveTemps(100)
        controllers = {PWM1: PiController(40, 50, 0.0)}
        asked: dict[str, float] = {}
        for _ in range(12):  # from full speed down, at most 10 % a step
            fans._control_step(settings, controllers, asked, 1, 120, time.monotonic())
        assert fans.auto.hottest == 47.0
        assert fans.auto.speed is not None and fans.auto.speed >= 0.85


@pytest.mark.parametrize(("interval", "age", "stale"), [(1, 100, False), (1, 130, True), (60, 170, False), (60, 190, True)])
async def test_when_a_sample_is_stale(
    fake_sys: Path, fast: None, monkeypatch: pytest.MonkeyPatch, interval: int, age: int, stale: bool
) -> None:
    """After three intervals, and never before two minutes, in every mode."""
    settings = replace(SETTINGS, interval_s=interval, hwmons=())
    old = sample({"sda": 30.0}, age=age)
    fans = FanController(PwmWriter(fake_sys), lambda: old, lambda text: None)
    fans.start_control(settings)
    await steps(3)
    assert (fans.auto.hottest is None) is stale and (fans.auto.speed == 1.0) is stale
    await fans.stop()
    monkeypatch.setattr(fancontrol, "time", _Later())  # the time given to the first sample is over
    fans = FanController(PwmWriter(fake_sys), lambda: old, lambda text: None)
    fans.start_manual(settings)
    await steps(3)
    assert fans.safety is stale
    await fans.stop()


async def test_the_own_maximum_of_a_drive_holds_in_manual_control_and_in_the_test(fake_sys: Path, fast: None) -> None:
    """A drive with a lower maximum than the others is watched at its own: its /dev path is matched with the log's name."""
    settings = from_dict(
        {
            "drives": [A, B],
            "pwms": [{"path": PWM1, "start": 200, "stop": 75}],
            "drive_temp_min": 30,
            "target_temp": 40,
            "drive_temp_max": 50,
            "drive_limits": {B: {"max": 45}},
            "interval_s": 1,
        }
    )
    for name, expected in (("sda A", None), ("sdb B", "hot")):
        temps = sample({"sda A": 30.0, "sdb B": 30.0, name: 46.0})
        fans = FanController(PwmWriter(fake_sys), lambda temps=temps: temps, lambda text: None, lambda: NAMES)
        assert fans.watch_drives(settings, DriveTemps(60), time.monotonic(), 120)[0] == expected
        fans = FanController(PwmWriter(fake_sys), lambda temps=temps: temps, lambda text: None, lambda: NAMES)
        fans.start_manual(settings)
        fans.set_manual(PWM1, 80)
        await steps(3)
        assert fans.safety_reason == expected and fans.writer.values[PWM1] == (80 if expected is None else 255)
        await fans.stop()


def test_drive_temps_raw_reading() -> None:
    """raw holds the last reading of each drive, held like the average while the drive is null."""
    temps = DriveTemps(hold_s=100, average=3)
    start = datetime.now(UTC)
    for seconds, value in ((0, 40.0), (20, 43.0), (40, 49.0)):
        temps.per_drive({"time": (start + timedelta(seconds=seconds)).isoformat(), "temps": {"sda": value}}, 0)
    assert temps.raw == {"sda": 49.0}
    temps.per_drive({"time": (start + timedelta(seconds=60)).isoformat(), "temps": {"sda": None}}, 0)
    assert temps.raw == {"sda": 49.0}
    temps.per_drive(None, 0)
    assert temps.raw == {}


async def test_a_drive_outside_every_group_is_followed_by_every_fan(fake_sys: Path, fast: None) -> None:
    """When every fan has its group, a drive in none of them still drives every fan."""
    c = "/dev/disk/by-id/ata-C"
    settings = from_dict(
        {
            "drives": [A, B, c],
            "pwms": [
                {"path": PWM1, "start": 200, "stop": 75, "drives": [A]},
                {"path": PWM2, "start": 200, "stop": 75, "drives": [B]},
            ],
            "drive_temp_min": 30,
            "drive_temp_max": 50,
            "min_fan_speed_prct": 0,
            "interval_s": 1,
        }
    )
    temps = {"sda A": 30.0, "sdb B": 30.0, "sdc C": 50.0}
    fans = FanController(
        PwmWriter(fake_sys),
        lambda: {"time": datetime.now(UTC).isoformat(), "temps": temps},
        lambda _: None,
        lambda: {**NAMES, c: "sdc"},
    )
    fans.start_control(settings)
    await steps(10)
    assert fans.auto.speeds == {PWM1: 1.0, PWM2: 1.0}
    # Cool again: each fan follows its own drive only (at its minimum).
    temps["sdc C"] = 30.0
    await steps(40)
    assert fans.auto.speeds == {PWM1: 0.0, PWM2: 0.0}
    await fans.stop()


async def test_stop_clears_the_failsafe(fake_sys: Path, fast: None) -> None:
    """After hddfancontrol stopped (failsafe), stopping control clears it, so manual mode shows no safety alert."""
    fixed = sample({"sda": 30.0})  # no newer sample comes after the loss
    fans = FanController(PwmWriter(fake_sys), lambda: fixed, lambda _: None)
    fans.start_control(SETTINGS)
    fans.measuring_lost()
    await steps(3)
    assert fans.status()["auto"]["failsafe"] is True
    await fans.stop()
    assert fans.status()["auto"] == {"hottest": None, "speed": None, "failsafe": False, "speeds": {}}
    fans.start_manual(SETTINGS)
    assert fans.status()["auto"]["failsafe"] is False
    await fans.stop()


def test_writer_saves_an_output_only_once_it_is_taken(fake_sys: Path) -> None:
    """A failed write of the mode leaves nothing saved, so the next write fails too instead of writing the value."""
    chip = fake_sys / "class" / "hwmon" / "hwmon2"
    (chip / "pwm4").write_text("120\n")
    (chip / "pwm4_enable").mkdir()  # cannot be written
    path = "/sys/class/hwmon/hwmon2/pwm4"
    writer = PwmWriter(fake_sys)
    for _ in range(2):
        with pytest.raises(OSError):
            writer.write(path, 200)
        with pytest.raises(OSError):
            writer.take(path)
    assert (chip / "pwm4").read_text() == "120\n" and writer.values == {}
    writer.restore()  # nothing to give back
    assert (chip / "pwm4").read_text() == "120\n"


def test_writer_takes_the_output_again_after_a_refused_value(fake_sys: Path, tmp_path: Path) -> None:
    """After a value that was refused the mode is written again, whatever it reads; the state saved first is kept."""
    chip = fake_sys / "class" / "hwmon" / "hwmon2"
    enable = chip / "pwm1_enable"
    writer = PwmWriter(fake_sys, tmp_path / "pwm-state.json", boot(tmp_path, "boot-1"))
    writer.write(PWM1, 90)
    os.utime(enable, (1, 1))
    writer.write(PWM1, 100)
    assert enable.stat().st_mtime == 1  # a value that is taken: the mode is read, and not written at every step
    (chip / "pwm1").rename(chip / "kept")
    (chip / "pwm1").mkdir()  # a write fails, whoever runs the tests
    with pytest.raises(OSError):
        writer.write(PWM1, 110)
    assert writer.values[PWM1] == 100
    (chip / "pwm1").rmdir()
    (chip / "kept").rename(chip / "pwm1")
    writer.write(PWM1, 120)
    assert enable.stat().st_mtime > 1 and read(fake_sys, "pwm1_enable") == "1" and read(fake_sys, "pwm1") == "120"
    os.utime(enable, (1, 1))
    writer.write(PWM1, 130)
    assert enable.stat().st_mtime == 1  # once only
    writer.restore()
    assert read(fake_sys, "pwm1_enable") == "5"


def test_writer_takes_an_output_again_that_something_else_took_back(fake_sys: Path) -> None:
    """A chip loaded again, or a program that stops, puts the output in automatic mode: a value would be ignored there."""
    writer = PwmWriter(fake_sys)
    taken_back = [writer.write(PWM1, 90), writer.write(PWM1, 95)]
    (fake_sys / "class/hwmon/hwmon2/pwm1_enable").write_text("2\n")
    taken_back.append(writer.write(PWM1, 255))
    assert (read(fake_sys, "pwm1_enable"), read(fake_sys, "pwm1")) == ("1", "255")
    taken_back.append(writer.write(PWM1, 80))
    assert taken_back == [False, False, True, False]
    writer.restore()
    assert read(fake_sys, "pwm1_enable") == "5"  # the mode it was found in, not the one of meanwhile


@pytest.mark.parametrize("full", [255, 254])
def test_mode_0_next_to_full_speed_is_still_manual(fake_sys: Path, full: int) -> None:
    """nct6775 and it87 answer 0 for an output in manual mode at full speed: nobody took it, and the mode is left alone there.

    It is written again before a lower value, since on some chips 0 is a
    mode of its own, where a value changes nothing. Next to a lower value 0
    is not ours: something switched the control off.
    """
    enable = fake_sys / "class/hwmon/hwmon2/pwm1_enable"
    writer = PwmWriter(fake_sys)
    writer.write(PWM1, full)
    for value, mode in ((full, "0"), (full, "0"), (200, "1")):
        enable.write_text("0\n")
        taken_back = writer.write(PWM1, value)
        assert not taken_back and (read(fake_sys, "pwm1_enable"), read(fake_sys, "pwm1")) == (mode, str(value))
    enable.write_text("0\n")
    taken_back = writer.write(PWM1, 200)
    assert taken_back and read(fake_sys, "pwm1_enable") == "1"


async def test_a_fan_that_something_else_takes_back_is_told_once(fake_sys: Path, fast: None) -> None:
    """The control takes the fan again at its next step, every time, and the log says so once until the control starts again."""
    lines: list[str] = []
    fans = FanController(PwmWriter(fake_sys), lambda: sample({"sda": 30.0, "coretemp.0/1": 50.0}), lines.append)
    for told in (1, 2):
        fans.start_control(SETTINGS)
        await asyncio.sleep(0.05)
        for _ in range(3):
            (fake_sys / "class/hwmon/hwmon2/pwm1_enable").write_text("2\n")
            await asyncio.sleep(0.05)
            assert read(fake_sys, "pwm1_enable") == "1"
        assert sum("not in manual mode any more" in line for line in lines) == told
        await fans.stop()
    assert read(fake_sys, "pwm1_enable") == "5"


def test_writer_writes_only_pwm_outputs(fake_sys: Path) -> None:
    """Whatever the caller passes, only /sys/class/hwmon/hwmonN/pwmN files are written."""
    (fake_sys / "block" / "sda" / "device").mkdir(parents=True)
    delete = fake_sys / "block" / "sda" / "device" / "delete"
    delete.write_text("")
    writer = PwmWriter(fake_sys)
    for _ in range(2):
        with pytest.raises(ValueError):
            writer.write("/sys/block/sda/device/delete", 255)
    with pytest.raises(ValueError):
        writer.take("/sys/block/sda/device/delete")
    assert delete.read_text() == ""


def test_writer_without_an_enable_file_still_writes(fake_sys: Path) -> None:
    """An output whose driver has no pwmN_enable is written at once, and gets its value back from restore."""
    chip = fake_sys / "class" / "hwmon" / "hwmon2"
    (chip / "pwm5").write_text("100\n")
    writer = PwmWriter(fake_sys)
    writer.write("/sys/class/hwmon/hwmon2/pwm5", 80)
    assert (chip / "pwm5").read_text() == "80\n" and not (chip / "pwm5_enable").exists()
    writer.restore()
    assert (chip / "pwm5").read_text() == "100\n"


def boot(tmp_path: Path, text: str) -> Path:
    """A boot_id file with this boot id."""
    path = tmp_path / "boot_id"
    path.write_text(text + "\n")
    return path


def test_writer_keeps_the_chip_state_across_an_unclean_exit(fake_sys: Path, tmp_path: Path) -> None:
    """Killed without restore, the next run of the same boot gives the fans the chip's state, not its own leftovers."""
    state = tmp_path / "config" / "pwm-state.json"
    first = PwmWriter(fake_sys, state, boot(tmp_path, "boot-1"))
    first.write(PWM1, 40)  # the chip had mode 5; SIGKILL now, no restore
    assert read(fake_sys, "pwm1_enable") == "1" and state.exists()
    assert stat.S_IMODE(state.stat().st_mode) == 0o600
    second = PwmWriter(fake_sys, state, boot(tmp_path, "boot-1"))
    second.write(PWM1, 60)
    second.restore()
    assert read(fake_sys, "pwm1_enable") == "5"  # not "1" with 40, which would leave the fan fixed for good
    assert json.loads(state.read_text())["outputs"] == {}  # given back: forgotten


def test_writer_ignores_the_state_of_another_boot(fake_sys: Path, tmp_path: Path) -> None:
    """After a reboot the chip starts afresh: what an earlier boot saved no longer holds."""
    state = tmp_path / "pwm-state.json"
    PwmWriter(fake_sys, state, boot(tmp_path, "boot-1")).write(PWM1, 40)
    (fake_sys / "class/hwmon/hwmon2/pwm1_enable").write_text("2\n")  # what the BIOS set at this boot
    writer = PwmWriter(fake_sys, state, boot(tmp_path, "boot-2"))
    writer.write(PWM1, 60)
    writer.restore()
    assert read(fake_sys, "pwm1_enable") == "2"


def test_writer_gives_full_speed_to_an_output_found_in_manual_mode(fake_sys: Path, tmp_path: Path) -> None:
    """An output already in manual mode at the first take may hold a value left by a killed run: restore puts 255."""
    (fake_sys / "class/hwmon/hwmon2/pwm2").write_text("30\n")  # pwm2_enable is 1 in the fake tree
    writer = PwmWriter(fake_sys, tmp_path / "pwm-state.json", boot(tmp_path, "boot-1"))
    writer.write(PWM2, 90)
    writer.restore()
    assert read(fake_sys, "pwm2") == "255"


def test_writer_survives_a_broken_state_file(fake_sys: Path, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    """An unreadable state file is ignored: the outputs are taken as they are now."""
    state = tmp_path / "pwm-state.json"
    state.write_text("[" * 100000)
    writer = PwmWriter(fake_sys, state, boot(tmp_path, "boot-1"))
    assert f"Cannot read {state}, ignoring it (HFC-213): " in caplog.text
    writer.write(PWM1, 60)
    writer.restore()
    assert read(fake_sys, "pwm1_enable") == "5"


NCT = "/sys/devices/platform/nct6775.656"  # the chip of hwmon2 in the fake /sys


def second_chip(fake_sys: Path, number: int, enable: str = "2") -> Path:
    """Add another chip with one PWM output, automatic at 100, as hwmonN; return its folder."""
    folder = fake_sys / "class" / "hwmon" / f"hwmon{number}"
    folder.mkdir()
    for name, value in {"name": "it8688", "pwm1": "100", "pwm1_enable": enable}.items():
        (folder / name).write_text(value + "\n")
    (fake_sys / "devices/platform/it87.2624").mkdir(exist_ok=True)
    (folder / "device").symlink_to("../../../devices/platform/it87.2624")
    return folder


def output(folder: Path) -> tuple[str, str]:
    """The mode and the value of pwm1 in a hwmon folder."""
    return (folder / "pwm1_enable").read_text().strip(), (folder / "pwm1").read_text().strip()


def test_writer_never_writes_another_chip(fake_sys: Path) -> None:
    """When another chip gets the hwmon number of an output, it is not written, and the mode goes back to the right chip."""
    hwmon = fake_sys / "class" / "hwmon"
    writer = PwmWriter(fake_sys)
    writer.write(PWM1, 90)
    # The modules were loaded again, in another order.
    (hwmon / "hwmon2").rename(hwmon / "hwmon7")
    other = second_chip(fake_sys, 2)
    for value in (120, 255):  # full speed for safety is a write like any other
        with pytest.raises(OSError) as refused:
            writer.write(PWM1, value)
        assert refused.value.errno == errno.ENODEV
    assert output(other) == ("2", "100") and output(hwmon / "hwmon7") == ("1", "90")
    writer.restore()
    assert output(other) == ("2", "100") and output(hwmon / "hwmon7") == ("5", "90")


def test_writer_takes_an_output_only_on_the_chip_of_the_settings(fake_sys: Path, tmp_path: Path) -> None:
    """The first write of a chosen fan checks its chip too: nothing is written nor saved when another one has the path."""
    state = tmp_path / "pwm-state.json"
    writer = PwmWriter(fake_sys, state, boot(tmp_path, "boot-1"))
    for chip in ("/sys/devices/platform/it87.2624", NCT + "0"):
        with pytest.raises(OSError):
            writer.write(PWM1, 255, chip)
    assert output(fake_sys / "class/hwmon/hwmon2") == ("5", "128") and not state.exists() and writer.values == {}
    writer.write(PWM1, 90, NCT)
    assert output(fake_sys / "class/hwmon/hwmon2") == ("1", "90")
    # The fan controller names it, for full speed too.
    fans = FanController(writer, lambda: None, lambda text: None)
    fans._settings = replace(SETTINGS, pwms=(Pwm(PWM2, 200, 75, "/sys/devices/platform/it87.2624"),))
    fans._write(fans._settings.pwms[0], 1.0)
    fans._full_speed([PWM1, PWM2])
    assert writer.values == {PWM1: 255} and fans.unwritable == [PWM2] and read(fake_sys, "pwm2_enable") == "1"


def test_writer_gives_back_two_chips_that_changed_places(fake_sys: Path) -> None:
    """Two chips that swap their numbers get each its own mode back."""
    hwmon = fake_sys / "class" / "hwmon"
    second_chip(fake_sys, 3)
    writer = PwmWriter(fake_sys)
    writer.write(PWM1, 90)
    writer.write("/sys/class/hwmon/hwmon3/pwm1", 80)
    (hwmon / "hwmon2").rename(hwmon / "aside")
    (hwmon / "hwmon3").rename(hwmon / "hwmon2")
    (hwmon / "aside").rename(hwmon / "hwmon3")
    writer.restore()
    assert output(hwmon / "hwmon3") == ("5", "90") and output(hwmon / "hwmon2") == ("2", "80")


def test_writer_writes_the_mode_again_when_the_chip_is_back(fake_sys: Path, tmp_path: Path) -> None:
    """A chip that goes away and comes back at its path may have taken its output back: it is put in manual mode again."""
    chip = fake_sys / "class" / "hwmon" / "hwmon2"
    enable = chip / "pwm1_enable"
    writer = PwmWriter(fake_sys)
    writer.write(PWM1, 90)
    for mode in ("2", "1"):  # its driver started afresh, or answers as before
        chip.rename(tmp_path / "gone")
        with pytest.raises(OSError):
            writer.write(PWM1, 100)
        (tmp_path / "gone").rename(chip)
        enable.write_text(f"{mode}\n")
        os.utime(enable, (1, 1))
        writer.write(PWM1, 110)
        assert output(chip) == ("1", "110") and enable.stat().st_mtime > 1
    writer.restore()
    assert output(chip) == ("5", "110")


def test_writer_takes_another_chip_with_its_own_state(fake_sys: Path, tmp_path: Path) -> None:
    """What was saved for a chip that is gone is not taken for the state of the chip that has its path now."""
    hwmon = fake_sys / "class" / "hwmon"
    state = tmp_path / "pwm-state.json"
    writer = PwmWriter(fake_sys, state, boot(tmp_path, "boot-1"))
    writer.write(PWM1, 40)
    (hwmon / "hwmon2").rename(tmp_path / "gone")
    writer.restore()  # it cannot be given back now: kept, with its chip
    saved = {"boot": "boot-1", "outputs": {PWM1: ["5", "128"]}, "chips": {PWM1: NCT}}
    assert json.loads(state.read_text()) == saved
    other = second_chip(fake_sys, 2)
    writer.write(PWM1, 80)
    # The other state is not lost: it waits for its chip under a number that nothing has.
    aside = "/sys/class/hwmon/hwmon3/pwm1"
    kept = json.loads(state.read_text())
    assert kept["outputs"] == {aside: ["5", "128"], PWM1: ["2", "100"]}
    assert kept["chips"] == {aside: NCT, PWM1: "/sys/devices/platform/it87.2624"}
    writer.restore()
    assert output(other) == ("2", "80") and writer.owed
    (tmp_path / "gone").rename(hwmon / "hwmon5")
    assert writer.restore_owed() == ["/sys/class/hwmon/hwmon5/pwm1"]
    assert output(hwmon / "hwmon5") == ("5", "40") and output(other) == ("2", "80")


def test_a_state_put_aside_covers_no_other(fake_sys: Path, tmp_path: Path) -> None:
    """Two chips are gone, and one comes back at the place of the other: each output still gets its own mode."""
    hwmon = fake_sys / "class" / "hwmon"
    second_chip(fake_sys, 3)
    writer = PwmWriter(fake_sys)
    writer.write(PWM1, 40)
    writer.write("/sys/class/hwmon/hwmon3/pwm1", 50)
    for number in (2, 3):
        (hwmon / f"hwmon{number}").rename(tmp_path / f"gone{number}")
    writer.restore()
    (tmp_path / "gone3").rename(hwmon / "hwmon2")
    writer.write(PWM1, 60)
    writer.restore()
    assert output(hwmon / "hwmon2") == ("2", "60")
    (tmp_path / "gone2").rename(hwmon / "hwmon3")
    assert writer.restore_owed() == ["/sys/class/hwmon/hwmon3/pwm1"]
    assert output(hwmon / "hwmon3") == ("5", "40") and output(hwmon / "hwmon2") == ("2", "60")


def test_an_output_moved_by_hand_under_two_paths(fake_sys: Path) -> None:
    """In manual control the chips change places: the old path is never written on the chip that has it now, full speed included."""
    hwmon = fake_sys / "class" / "hwmon"
    other = second_chip(fake_sys, 3)
    fans = FanController(PwmWriter(fake_sys), lambda: None, lambda text: None)
    fans.mode = "manual"
    fans.set_manual(PWM1, 90)
    other.rename(hwmon / "aside")
    (hwmon / "hwmon2").rename(hwmon / "hwmon3")
    (hwmon / "aside").rename(hwmon / "hwmon2")
    # Full speed reaches it where it is now, before anyone wrote it there.
    fans._full_speed(list(fans.writer.values))
    assert output(hwmon / "hwmon3") == ("1", "255") and output(hwmon / "hwmon2") == ("2", "100")
    fans.set_manual("/sys/class/hwmon/hwmon3/pwm1", 80)
    assert output(hwmon / "hwmon3") == ("1", "80")
    fans._full_speed(list(fans.writer.values))
    assert output(hwmon / "hwmon3") == ("1", "255") and output(hwmon / "hwmon2") == ("2", "100")
    fans.writer.restore()
    assert output(hwmon / "hwmon3") == ("5", "255") and output(hwmon / "hwmon2") == ("2", "100")


def test_full_speed_reaches_two_fans_that_changed_places(fake_sys: Path) -> None:
    """Two fans of the settings change places in manual control: each goes to full speed where it is now, at every step."""
    hwmon, pwm3 = fake_sys / "class" / "hwmon", "/sys/class/hwmon/hwmon3/pwm1"
    other = second_chip(fake_sys, 3)
    fans = FanController(PwmWriter(fake_sys), lambda: None, lambda text: None)
    chips = {PWM1: NCT, pwm3: "/sys/devices/platform/it87.2624"}
    fans._settings = replace(SETTINGS, pwms=tuple(Pwm(path, 200, 75, chip) for path, chip in chips.items()))
    fans.mode = "manual"
    other.rename(hwmon / "aside")
    (hwmon / "hwmon2").rename(hwmon / "hwmon3")
    (hwmon / "aside").rename(hwmon / "hwmon2")
    for _ in range(2):
        fans._full_speed(list(fans.writer.values) + list(chips))
        assert output(hwmon / "hwmon3") == ("1", "255") and output(hwmon / "hwmon2") == ("1", "255")
        for folder in ("hwmon2", "hwmon3"):
            (hwmon / folder / "pwm1").write_text("60\n")
    assert fans.unwritable == []
    fans.writer.restore()
    assert output(hwmon / "hwmon3")[0] == "5" and output(hwmon / "hwmon2")[0] == "2"


def test_a_fan_at_the_path_of_an_output_moved_by_hand_waits_for_its_chip(fake_sys: Path) -> None:
    """Two chips change places, and a fan of the settings is now where a slider had taken an output of the other one.

    It is not written under that path, which stands for the other output
    until the supervisor has looked for the chips: it is told, so that it
    looks. No fan ever gets the mode of another one.
    """
    hwmon, pwm3 = fake_sys / "class" / "hwmon", "/sys/class/hwmon/hwmon3/pwm1"
    other = second_chip(fake_sys, 3)
    lines: list[str] = []
    fans = FanController(PwmWriter(fake_sys), lambda: None, lines.append)
    fans._settings = replace(SETTINGS, pwms=(Pwm(pwm3, 200, 75, "/sys/devices/platform/it87.2624"),))
    fans.mode = "manual"
    fans.set_manual(PWM1, 60)
    other.rename(hwmon / "aside")
    (hwmon / "hwmon2").rename(hwmon / "hwmon3")
    (hwmon / "aside").rename(hwmon / "hwmon2")
    fans._full_speed([*fans.writer.values, pwm3])
    assert output(hwmon / "hwmon3") == ("1", "255") and output(hwmon / "hwmon2") == ("2", "100")
    assert fans.unwritable == [pwm3] and [pwm3 in line and "its chip is not at this path" in line for line in lines] == [True]
    fans.writer.restore()
    assert output(hwmon / "hwmon3") == ("5", "255") and output(hwmon / "hwmon2") == ("2", "100")


def test_full_speed_reaches_both_outputs_of_a_path(fake_sys: Path) -> None:
    """After two chips changed places, a slider takes the output that is now at the path of a fan: both go to full speed."""
    hwmon, pwm3 = fake_sys / "class" / "hwmon", "/sys/class/hwmon/hwmon3/pwm1"
    other = second_chip(fake_sys, 3)
    fans = FanController(PwmWriter(fake_sys), lambda: None, lambda text: None)
    fans._settings = replace(SETTINGS, pwms=(Pwm(pwm3, 200, 75, "/sys/devices/platform/it87.2624"),))
    fans.mode = "manual"
    other.rename(hwmon / "aside")
    (hwmon / "hwmon2").rename(hwmon / "hwmon3")
    (hwmon / "aside").rename(hwmon / "hwmon2")
    fans.set_manual(pwm3, 60)
    assert output(hwmon / "hwmon3") == ("1", "60") and output(hwmon / "hwmon2") == ("2", "100")
    for _ in range(2):
        fans._full_speed([*fans.writer.values, pwm3])
        assert output(hwmon / "hwmon3") == ("1", "255") and output(hwmon / "hwmon2") == ("1", "255")
    # One that cannot be written does not keep the other slow, and is told.
    (hwmon / "hwmon3" / "pwm1").write_text("60\n")
    (hwmon / "hwmon2").rename(hwmon / "gone")
    fans._full_speed([pwm3])
    assert output(hwmon / "hwmon3") == ("1", "255") and fans.unwritable == [pwm3]


def test_writer_takes_the_state_of_a_chip_that_moved(fake_sys: Path, tmp_path: Path) -> None:
    """Taken again under another hwmon number, an output still in manual mode gets the mode of the chip at the end."""
    hwmon = fake_sys / "class" / "hwmon"
    state = tmp_path / "pwm-state.json"
    writer = PwmWriter(fake_sys, state, boot(tmp_path, "boot-1"))
    writer.write(PWM1, 40)
    (hwmon / "hwmon2").rename(tmp_path / "gone")
    writer.restore()
    (tmp_path / "gone").rename(hwmon / "hwmon7")
    assert output(hwmon / "hwmon7") == ("1", "40")  # as the web UI left it
    moved = "/sys/class/hwmon/hwmon7/pwm1"
    writer.write(moved, 60)
    assert json.loads(state.read_text()) == {"boot": "boot-1", "outputs": {moved: ["5", "128"]}, "chips": {moved: NCT}}
    writer.restore()
    assert output(hwmon / "hwmon7") == ("5", "60")  # not 255 in manual mode
    assert json.loads(state.read_text())["outputs"] == {}


def test_a_disk_that_does_not_answer_holds_no_fan(
    fake_sys: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The state of an output is saved before it is taken, but not waited for longer than STATE_PATIENCE_S."""
    state, answers = tmp_path / "pwm-state.json", threading.Event()

    def slow(path: Path, text: str) -> None:
        answers.wait(5)
        write_atomic(path, text)

    monkeypatch.setattr(fancontrol, "STATE_PATIENCE_S", 0.2)
    monkeypatch.setattr(fancontrol, "write_atomic", slow)
    writer = PwmWriter(fake_sys, state, boot(tmp_path, "boot-1"))
    began = time.monotonic()
    writer.write(PWM1, 120)
    writer.restore()
    assert time.monotonic() - began < 2 and "the disk does not answer" in caplog.text
    assert read(fake_sys, "pwm1_enable") == "5" and not state.exists()
    answers.set()
    while not state.exists():
        time.sleep(0.01)


def test_leftovers_are_given_back_where_their_chip_is(fake_sys: Path, tmp_path: Path) -> None:
    """A killed run, then the modules loaded again in another order: the next run gives the mode to the right chip."""
    hwmon = fake_sys / "class" / "hwmon"
    state = tmp_path / "pwm-state.json"
    PwmWriter(fake_sys, state, boot(tmp_path, "boot-1")).write(PWM1, 40)  # SIGKILL now
    (hwmon / "hwmon2").rename(hwmon / "hwmon7")
    other = second_chip(fake_sys, 2, enable="1")
    writer = PwmWriter(fake_sys, state, boot(tmp_path, "boot-1"))
    assert writer.restore_leftovers() == ["/sys/class/hwmon/hwmon7/pwm1"]
    assert output(hwmon / "hwmon7") == ("5", "40") and output(other) == ("1", "100")
    assert json.loads(state.read_text()) == {"boot": "boot-1", "outputs": {}, "chips": {}}


def test_the_state_of_a_usb_fan_controller_is_found_after_an_update(fake_sys: Path, tmp_path: Path) -> None:
    """0.19.1 kept its chip with the number that the kernel counts up: the next run gives the fans back all the same."""
    place = "pci0000:00/0000:00:14.0/usb1/1-9/1-9:1.0/0003:1B1C:0C10"
    device = fake_sys / "devices" / f"{place}.0007"
    device.mkdir(parents=True)
    link = fake_sys / "class/hwmon/hwmon2/device"
    link.unlink()
    link.symlink_to(device)
    state = tmp_path / "pwm-state.json"
    saved = {"boot": "boot-1", "outputs": {PWM1: ["5", "128"]}, "chips": {PWM1: f"/sys/devices/{place}.0005"}}
    state.write_text(json.dumps(saved))
    writer = PwmWriter(fake_sys, state, boot(tmp_path, "boot-1"))
    (fake_sys / "class/hwmon/hwmon2/pwm1_enable").write_text("1\n")
    assert writer.restore_leftovers() == [PWM1] and read(fake_sys, "pwm1_enable") == "5"


def test_a_fan_on_an_i2c_bus_whose_number_is_another(fake_sys: Path, tmp_path: Path) -> None:
    """It is written, also when its bus gets yet another number meanwhile, and gets back the mode it had."""
    device = fake_sys / "devices/pci0000:00/0000:00:1f.4"
    link = fake_sys / "class/hwmon/hwmon2/device"

    def bus(number: int) -> str:
        """The bus of the chip has this number now; return the path of the chip."""
        shutil.rmtree(device, ignore_errors=True)
        (device / f"i2c-{number}/{number}-002e").mkdir(parents=True)
        link.unlink()
        link.symlink_to(device / f"i2c-{number}/{number}-002e")
        return f"/sys/devices/pci0000:00/0000:00:1f.4/i2c-{number}/{number}-002e"

    saved = bus(0)  # when the fan was chosen
    bus(3)
    state = tmp_path / "pwm-state.json"
    writer = PwmWriter(fake_sys, state, boot(tmp_path, "boot-1"))
    for value in (60, 70):
        writer.write(PWM1, value, saved)
        assert (read(fake_sys, "pwm1"), read(fake_sys, "pwm1_enable")) == (str(value), "1")
    bus(4)
    writer.write(PWM1, 80, saved)
    assert read(fake_sys, "pwm1") == "80" and writer.place(PWM1, saved) == PWM1
    # Killed there: the next run finds the state under the number of then, and that of its first write is still the chip's.
    bus(5)
    after = PwmWriter(fake_sys, state, tmp_path / "boot_id")
    after.write(PWM1, 90, saved)
    after.restore()
    assert read(fake_sys, "pwm1_enable") == "5" and not after.owed
    with pytest.raises(OSError, match="No such device|chip"):
        after.write(PWM1, 90, saved.replace("002e", "002f"))


@pytest.mark.parametrize("with_mode", [True, False])
@pytest.mark.parametrize("silent", [False, True])
def test_a_chip_whose_bus_is_busy_for_a_moment(
    fake_sys: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, silent: bool, with_mode: bool
) -> None:
    """Whatever is asked of it just while the BMC of a server has the bus is lost, with an error or without a word.

    One read of its mode, or of its value where the driver has no modes
    (emc2305), and the fan stayed at full speed for good after the stop; one
    write at the end, and nobody drove it any more.
    """
    monkeypatch.setattr(fancontrol, "PAUSE_S", 0)
    real = {"read_text": Path.read_text, "write_text": Path.write_text}
    chip, asked, lost = fake_sys / "class/hwmon/hwmon2", 0, 0
    device = fake_sys / "devices/pci0000:00/0000:00:1f.4/i2c-0/0-002d"
    device.mkdir(parents=True)
    (chip / "device").unlink()
    (chip / "device").symlink_to(device)
    if not with_mode:
        (chip / "pwm1_enable").unlink()

    def asking(what: str) -> Callable[..., Any]:
        """Path.read_text or Path.write_text, of which one thing that is asked of the chip is lost: number lost."""

        def ask(self: Path, *args: Any, **options: Any) -> Any:
            nonlocal asked
            there = self.parent == chip and self.name.startswith("pwm1") and self.exists()
            if there and not (silent and what == "read_text"):
                asked += 1
                if asked == lost:
                    if silent:
                        return 0
                    raise OSError(errno.EBUSY, os.strerror(errno.EBUSY))
            return real[what](self, *args, **options)

        return ask

    def held() -> list[str]:
        """The value of the output, and its mode when the driver has one."""
        return [real["read_text"](file).strip() for file in (chip / "pwm1", chip / "pwm1_enable") if file.exists()]

    def life() -> tuple[int, list[list[str]]]:
        """Three values by a run of the web UI, which then gives the fan back: how much it asked, and what the chip had after each."""
        nonlocal asked
        asked = 0
        writer, had = PwmWriter(fake_sys, tmp_path / "pwm-state.json", boot(tmp_path, "boot-1")), []
        for value in (60, 255, 80):
            taken_back = writer.write(PWM1, value)
            assert taken_back is False
            had.append(held())
        writer.restore()
        assert not writer.owed
        return asked, [*had, held()]

    before = held()
    for what in real:
        monkeypatch.setattr(Path, what, asking(what))
    everything, right = life()
    manual = ["1"] if with_mode else []
    assert right == [["60", *manual], ["255", *manual], ["80", *manual], ["80", "5"] if with_mode else before]
    for lost in range(1, everything + 1):
        assert life()[1] == right, lost


@pytest.mark.parametrize(("device", "mode", "value"), [("platform/nct6775.656", 1, 1), ("0000:00:1f.4/i2c-0/0-002d", 3, 2)])
def test_how_many_times_a_chip_is_told(
    fake_sys: Path, monkeypatch: pytest.MonkeyPatch, device: str, mode: int, value: int
) -> None:
    """Once, but on a bus that others use, where nobody may hear that it did not: most of all what is not said again."""
    monkeypatch.setattr(fancontrol, "PAUSE_S", 0)
    chip, told, write_text = fake_sys / "class/hwmon/hwmon2", [], Path.write_text
    (fake_sys / "devices" / device).mkdir(parents=True, exist_ok=True)
    (chip / "device").unlink()
    (chip / "device").symlink_to(fake_sys / "devices" / device)

    def note(self: Path, data: str, *args: Any, **options: Any) -> int:
        told.append(f"{self.name} {data.strip()}")
        return write_text(self, data, *args, **options)

    monkeypatch.setattr(Path, "write_text", note)
    writer = PwmWriter(fake_sys)
    writer.write(PWM1, 90)
    writer.write(PWM1, 80)
    writer.restore()
    assert told == ["pwm1_enable 1"] * mode + ["pwm1 90"] * value + ["pwm1 80"] * value + ["pwm1_enable 5"] * mode


@pytest.mark.parametrize(
    ("state", "last"),
    [
        (("2", "127"), ["pwm1_enable 2"]),
        ((None, "127"), ["pwm1 127"]),  # a driver without modes
        (("1", "127"), ["pwm1 255"]),  # found in manual mode: nobody knows who drove it
        (("7", "127"), ["pwm1 255"]),  # a mode that the chip refuses
    ],
)
def test_what_is_given_back_is_said_three_times_on_a_bus(
    fake_sys: Path, monkeypatch: pytest.MonkeyPatch, state: tuple[str | None, str], last: list[str]
) -> None:
    """Nobody drives the fan any more: there is no next step to put right a write that was lost."""
    chip, told, write_text = fake_sys / "class/hwmon/hwmon2", [], Path.write_text
    device = fake_sys / "devices/0000:00:1f.4/i2c-0/0-002d"
    device.mkdir(parents=True)
    (chip / "device").unlink()
    (chip / "device").symlink_to(device)

    def note(self: Path, data: str, *args: Any, **options: Any) -> int:
        if data == "7\n":
            raise OSError(errno.EINVAL, os.strerror(errno.EINVAL))
        told.append(f"{self.name} {data.strip()}")
        return write_text(self, data, *args, **options)

    monkeypatch.setattr(fancontrol, "PAUSE_S", 0)
    monkeypatch.setattr(Path, "write_text", note)
    PwmWriter(fake_sys)._give_back(PWM1, state)
    assert told == last * 3


@pytest.mark.parametrize(("error", "tries"), [(errno.EBUSY, 3), (errno.ETIMEDOUT, 3), (errno.EINVAL, 1), (errno.EACCES, 1)])
def test_a_write_is_tried_again_only_when_that_can_help(
    fake_sys: Path, monkeypatch: pytest.MonkeyPatch, error: int, tries: int
) -> None:
    """One that the driver refuses is refused at once: the other fans wait for it."""
    asked, waits = 0, []

    def refuse(_path: Path, *_args: Any, **_options: Any) -> int:
        nonlocal asked
        asked += 1
        raise OSError(error, os.strerror(error))

    monkeypatch.setattr(fancontrol.time, "sleep", waits.append)
    monkeypatch.setattr(Path, "write_text", refuse)
    with pytest.raises(OSError, match=os.strerror(error)):
        PwmWriter(fake_sys)._put(PWM1, 90)
    # A moment between them, and never long: nothing else of the web UI goes on meanwhile.
    assert asked == tries and waits == [fancontrol.PAUSE_S] * (tries - 1) and 0.01 <= fancontrol.PAUSE_S <= 0.05


@pytest.mark.parametrize(("value", "left"), [("255", True), ("254", True), ("253", False), ("", False)])
def test_leftovers_at_full_speed_can_stay_there(fake_sys: Path, tmp_path: Path, value: str, left: bool) -> None:
    """keep_full leaves alone what a stop without restore_fan_settings left: 255, or the 254 that it87 gives back for it."""
    chip, state = fake_sys / "class/hwmon/hwmon2", tmp_path / "pwm-state.json"
    PwmWriter(fake_sys, state, boot(tmp_path, "boot-1")).write(PWM1, 60)
    (chip / "pwm1").write_text(f"{value}\n")
    writer = PwmWriter(fake_sys, state, tmp_path / "boot_id")
    assert writer.restore_leftovers(keep_full=True) == ([] if left else [PWM1])
    assert read(fake_sys, "pwm1_enable") == ("1" if left else "5") and (PWM1 in writer._original) is left
    chip.rename(tmp_path / "gone")  # nothing to read there: owed, as at a start
    assert writer.restore_leftovers(keep_full=True) == [] and writer.owed is left


def test_a_leftover_at_full_speed_on_a_busy_bus(
    fake_sys: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """One read that fails does not make a fan that was left at full speed go back to its chip."""
    waits: list[float] = []
    monkeypatch.setattr(fancontrol.time, "sleep", waits.append)
    state, answers = tmp_path / "pwm-state.json", [None, None, "255"]
    PwmWriter(fake_sys, state, boot(tmp_path, "boot-1")).write(PWM1, 255)
    writer = PwmWriter(fake_sys, state, tmp_path / "boot_id")
    monkeypatch.setattr(writer, "_read", lambda path: answers.pop(0))
    assert writer.restore_leftovers(keep_full=True) == [] and not answers and waits == [fancontrol.PAUSE_S] * 2
    assert read(fake_sys, "pwm1_enable") == "1" and PWM1 in writer._original
    assert f"The last run did not give the fans back (HFC-212): using the state it saved for {PWM1}" in caplog.text


def test_writer_leaves_full_speed_when_the_mode_is_refused(
    fake_sys: Path, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """An output whose old mode the chip refuses is not left at its last value, and the mode is tried again later."""
    chip = fake_sys / "class" / "hwmon" / "hwmon2"
    writer = PwmWriter(fake_sys, tmp_path / "pwm-state.json", boot(tmp_path, "boot-1"))
    writer.write(PWM1, 40)
    (chip / "pwm1_enable").rename(chip / "kept")
    (chip / "pwm1_enable").mkdir()  # a write fails, whoever runs the tests
    writer.restore()
    assert read(fake_sys, "pwm1") == "255" and "left at full speed" in caplog.text
    (chip / "pwm1").rename(chip / "value")
    (chip / "pwm1").mkdir()
    assert writer.restore_leftovers() == [] and "left as it is" in caplog.text
    (chip / "pwm1").rmdir()
    (chip / "value").rename(chip / "pwm1")
    (chip / "pwm1_enable").rmdir()
    (chip / "kept").rename(chip / "pwm1_enable")
    assert writer.restore_leftovers() == [PWM1] and read(fake_sys, "pwm1_enable") == "5"


def test_an_output_is_given_back_when_its_chip_is_back(
    fake_sys: Path, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Its chip was gone when the web UI let it go: nobody drives it, so it is owed its mode until the chip is back."""
    hwmon = fake_sys / "class" / "hwmon"
    state = tmp_path / "pwm-state.json"
    writer = PwmWriter(fake_sys, state, boot(tmp_path, "boot-1"))
    writer.write(PWM1, 0)
    writer.write(PWM2, 60)  # found in manual mode
    (hwmon / "hwmon2").rename(tmp_path / "gone")
    writer.restore()
    assert writer.owed and caplog.text.count("its chip is not on the host now") == 2
    second_chip(fake_sys, 2)
    assert writer.restore_owed() == [] and writer.owed  # another chip at the old path is not written
    writer.restore()
    assert output(hwmon / "hwmon2") == ("2", "100")
    assert caplog.text.count("its chip is not on the host now") == 2  # told once
    (tmp_path / "gone").rename(hwmon / "hwmon7")
    assert output(hwmon / "hwmon7") == ("1", "0")  # stopped, in manual mode
    assert writer.restore_owed() == ["/sys/class/hwmon/hwmon7/pwm1", "/sys/class/hwmon/hwmon7/pwm2"]
    assert output(hwmon / "hwmon7") == ("5", "0")
    assert (hwmon / "hwmon7/pwm2").read_text() == "255\n"
    assert not writer.owed and json.loads(state.read_text())["outputs"] == {}


def test_an_output_that_refuses_every_write_is_tried_again(
    fake_sys: Path, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A chip that answers errors just when its fan is given back does not keep the fan at its last value for good."""
    chip = fake_sys / "class" / "hwmon" / "hwmon2"
    writer = PwmWriter(fake_sys)
    writer.write(PWM1, 40)
    for name in ("pwm1", "pwm1_enable"):  # a write fails, whoever runs the tests
        (chip / name).rename(chip / f"kept_{name}")
        (chip / name).mkdir()
    writer.restore()
    assert writer.owed and writer.restore_owed() == []
    assert caplog.text.count("left as it is") == 1
    for name in ("pwm1", "pwm1_enable"):
        (chip / name).rmdir()
        (chip / f"kept_{name}").rename(chip / name)
    writer.restore()  # any later stop does it as well
    assert not writer.owed and output(chip) == ("5", "40")


def test_an_output_that_moved_and_refuses_every_write_is_tried_again(fake_sys: Path, caplog: pytest.LogCaptureFixture) -> None:
    """The same when its chip has changed number, and full speed was refused where it is now: it is owed under that path."""
    hwmon, moved = fake_sys / "class" / "hwmon", "/sys/class/hwmon/hwmon7/pwm1"
    writer = PwmWriter(fake_sys)
    writer.write(PWM1, 40)
    (hwmon / "hwmon2").rename(hwmon / "hwmon7")
    for name in ("pwm1", "pwm1_enable"):
        (hwmon / "hwmon7" / name).rename(hwmon / "hwmon7" / f"kept_{name}")
        (hwmon / "hwmon7" / name).mkdir()
    with pytest.raises(OSError):
        writer.write(writer.place(PWM1, NCT), 255)
    writer.restore()
    assert writer.owed and writer.restore_owed() == [] and caplog.text.count("left as it is") == 1
    for name in ("pwm1", "pwm1_enable"):
        (hwmon / "hwmon7" / name).rmdir()
        (hwmon / "hwmon7" / f"kept_{name}").rename(hwmon / "hwmon7" / name)
    assert writer.restore_owed() == [moved] and not writer.owed and writer._original == {}
    assert output(hwmon / "hwmon7") == ("5", "40")


def test_an_output_left_at_full_speed_is_not_owed(fake_sys: Path, caplog: pytest.LogCaptureFixture) -> None:
    """Its chip takes values again, but not the old mode: it runs at full speed, and is not tried again every minute."""
    chip = fake_sys / "class" / "hwmon" / "hwmon2"
    writer = PwmWriter(fake_sys)
    writer.write(PWM1, 40)
    for name in ("pwm1", "pwm1_enable"):
        (chip / name).rename(chip / f"kept_{name}")
        (chip / name).mkdir()
    writer.restore()
    assert writer.owed
    (chip / "pwm1").rmdir()
    (chip / "kept_pwm1").rename(chip / "pwm1")
    assert writer.restore_owed() == [] and not writer.owed
    assert read(fake_sys, "pwm1") == "255" and caplog.text.count("left at full speed") == 1


def test_the_mode_is_written_even_when_it_reads_as_manual(fake_sys: Path) -> None:
    """write() asks for manual mode the first time whatever the file says; take() leaves a file alone that says it already."""
    enable = fake_sys / "class/hwmon/hwmon2/pwm2_enable"  # manual already
    for call, written in ((lambda w: w.take(PWM2), False), (lambda w: w.write(PWM2, 60), True)):
        os.utime(enable, (1, 1))
        call(PwmWriter(fake_sys))
        assert (enable.stat().st_mtime > 1) is written


def test_full_speed_that_works_ends_a_failure(fake_sys: Path) -> None:
    """An output that could not be written, and takes full speed now, is no longer told unwritable."""
    lines: list[str] = []
    fans = FanController(PwmWriter(fake_sys), lambda: None, lines.append)
    fans._write_failed(PWM1, OSError(5, "Input/output error"))
    assert fans.unwritable == [PWM1]
    fans._full_speed([PWM1])
    assert fans.unwritable == [] and lines == [f"{PWM1} can be written again"]


def test_an_output_taken_again_is_not_owed(fake_sys: Path, tmp_path: Path) -> None:
    """Driven again before it was given back, under its old path or another: it goes back at the next restore, once."""
    hwmon = fake_sys / "class" / "hwmon"
    writer = PwmWriter(fake_sys)
    for number in (2, 7):
        writer.write(PWM1, 40)
        (hwmon / "hwmon2").rename(tmp_path / "gone")
        writer.restore()
        assert writer.owed
        chip, path = hwmon / f"hwmon{number}", f"/sys/class/hwmon/hwmon{number}/pwm1"
        (tmp_path / "gone").rename(chip)
        (chip / "pwm1_enable").rename(tmp_path / "enable")
        (chip / "pwm1_enable").mkdir()
        with pytest.raises(OSError):  # still refused: what is owed follows the output to its new path
            writer.write(path, 90)
        assert writer.owed
        (chip / "pwm1_enable").rmdir()
        (tmp_path / "enable").rename(chip / "pwm1_enable")
        writer.write(path, 90)
        assert not writer.owed and writer.restore_owed() == [] and output(chip) == ("1", "90")
        writer.restore()
        assert output(chip) == ("5", "90")


def test_writer_reads_a_state_file_without_chips(fake_sys: Path, tmp_path: Path) -> None:
    """The file of 0.16.0 and older names no chip: its outputs are found by path, and get their chip when they are taken."""
    state = tmp_path / "pwm-state.json"
    (fake_sys / "class/hwmon/hwmon2/pwm1_enable").write_text("1\n")  # what the killed run left
    state.write_text(json.dumps({"boot": "boot-1", "outputs": {PWM1: ["5", "128"]}}))
    writer = PwmWriter(fake_sys, state, boot(tmp_path, "boot-1"))
    writer.write(PWM1, 60)
    writer.write(PWM2, 60)
    assert json.loads(state.read_text())["chips"] == {PWM1: NCT, PWM2: NCT}
    writer.restore()
    assert read(fake_sys, "pwm1_enable") == "5"
    # One that holds something else there is broken: the outputs are taken as they are.
    state.write_text(json.dumps({"boot": "boot-1", "outputs": {PWM1: ["2", "128"]}, "chips": [NCT]}))
    writer = PwmWriter(fake_sys, state, boot(tmp_path, "boot-1"))
    writer.write(PWM1, 60)
    writer.restore()
    assert read(fake_sys, "pwm1_enable") == "5"


def test_writer_saves_nothing_for_an_output_that_is_not_there(fake_sys: Path, tmp_path: Path) -> None:
    """A write to a missing output fails and leaves no state behind, which would be given to a chip that comes there."""
    state = tmp_path / "pwm-state.json"
    writer = PwmWriter(fake_sys, state, boot(tmp_path, "boot-1"))
    path = "/sys/class/hwmon/hwmon9/pwm1"
    with pytest.raises(FileNotFoundError):
        writer.write(path, 40)
    with pytest.raises(FileNotFoundError):
        writer.take(path)
    assert not state.exists()
    other = second_chip(fake_sys, 9)
    writer.restore()
    assert writer.restore_leftovers() == [] and output(other) == ("2", "100")


def test_writer_keeps_only_pwm_outputs_of_the_state_file(
    fake_sys: Path, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A state file written by someone else never makes root write outside the PWM files, nor a value that is no number."""
    state = tmp_path / "pwm-state.json"
    target = tmp_path / "etc" / "core_pattern"
    target.parent.mkdir()
    target.write_text("core\n")
    outputs = {
        str(target): [None, "|/proc/%P/root/x"],  # outside /sys: _file() would map it to itself
        "/sys/class/hwmon/hwmon2/../../../kernel/x": ["2", "1"],
        PWM1: ["5", "|/x"],  # a fan, but not a value
        PWM2: ["1x", "40"],  # a fan, but not a mode
        BMC_PWM: [None, "40"],  # the fans of a BMC: no file to write
    }
    state.write_text(json.dumps({"boot": "boot-1", "outputs": outputs}))
    writer = PwmWriter(fake_sys, state, boot(tmp_path, "boot-1"))
    assert f"Ignoring entries of {state} that are no PWM output or no number (HFC-213): " in caplog.text
    assert writer.restore_leftovers() == []
    assert target.read_text() == "core\n"
    assert read(fake_sys, "pwm1_enable") == "5" and read(fake_sys, "pwm2") == "255"
    assert fancontrol._sysfs_number("255") and not fancontrol._sysfs_number("256")
    # Given back by hand, an entry that is no PWM output is refused too.
    writer._give_back(str(target), (None, "x"))
    assert target.read_text() == "core\n" and f"Not restoring {target}: it is no PWM output (HFC-211)" in caplog.text
    assert BMC_PWM not in writer._original


def test_drive_ceiling() -> None:
    """65 °C for SATA/SAS drives, 80 °C for NVMe drives, whatever the settings say."""
    assert fancontrol.drive_ceiling("sda") == 65 and fancontrol.drive_ceiling("nvme0n1") == 80


async def test_the_ceiling_wins_over_the_settings_in_every_mode(fake_sys: Path, fast: None) -> None:
    """A SATA drive at 65 °C puts its fans at full speed even with a maximum of 70 in the settings, manual control too."""
    settings = from_dict(
        {
            "drives": ["/dev/sda"],
            "pwms": [{"path": PWM1, "start": 200, "stop": 75}],
            "drive_temp_min": 30,
            "target_temp": 60,
            "drive_temp_max": 70,
            "min_fan_speed_prct": 0,
            "interval_s": 1,
        }
    )
    hot = sample({"sda": 65.0})
    for mode in ("curve", "auto", "manual"):
        fans = FanController(PwmWriter(fake_sys), lambda: hot, lambda text: None, lambda: {"/dev/sda": "sda"})
        if mode == "manual":
            fans.start_manual(settings)
        else:
            fans.start_control(replace(settings, control_mode=mode))
        await steps(3)
        assert fans.writer.values.get(PWM1) == 255, mode
        await fans.stop()
    warm = sample({"sda": 64.0})
    fans = FanController(PwmWriter(fake_sys), lambda: warm, lambda text: None, lambda: {"/dev/sda": "sda"})
    fans.start_control(replace(settings, control_mode="curve"))
    await steps(3)
    assert fans.writer.values.get(PWM1, 0) < 255  # below the ceiling the curve rules
    await fans.stop()


def host_clocks(monkeypatch: pytest.MonkeyPatch) -> dict[str, float]:
    """Give fancontrol the two clocks of a host, which the test sets: the one on the wall, and the steady one."""
    clock = {"wall": 1_800_000_000.0, "steady": 1000.0}

    class Host(datetime):
        """The clock on the wall."""

        @classmethod
        def now(cls, tz: Any = None) -> Host:  # type: ignore[override]  # matches datetime.now
            """The time of the test."""
            return cls.fromtimestamp(clock["wall"], tz)

    class Steady:
        """The monotonic clock."""

        @staticmethod
        def monotonic() -> float:
            """The time of the test."""
            return clock["steady"]

    monkeypatch.setattr(fancontrol, "datetime", Host)
    monkeypatch.setattr(fancontrol, "time", Steady)
    return clock


def test_a_sample_is_not_fresh_again_when_the_clock_reaches_it(monkeypatch: pytest.MonkeyPatch, fake_sys: Path) -> None:
    """Taken just before the clock went back five minutes, then hddfancontrol hangs: old for good, whatever the clock says."""
    clock = host_clocks(monkeypatch)
    fans = FanController(PwmWriter(fake_sys), lambda: None, lambda text: None)
    taken = {"time": fancontrol.datetime.now(UTC).isoformat(), "temps": {"sda": 30.0}}
    assert not fans._stale(taken, 120) and fans._stale(None, 120)
    clock["wall"] -= 300
    assert fans._stale(taken, 120)
    for _ in range(12):
        clock["wall"] += 30
        clock["steady"] += 30
        assert fans._stale(taken, 120)
    # A new one counts at once.
    assert not fans._stale({"time": fancontrol.datetime.now(UTC).isoformat(), "temps": {"sda": 30.0}}, 120)


@pytest.mark.parametrize("leap", [8 * 3600, -3600])
def test_a_host_that_slept_is_no_failure(monkeypatch: pytest.MonkeyPatch, fake_sys: Path, leap: float) -> None:
    """The host slept, or its clock was set: full speed until the next sample, but no warning unless none comes in time."""
    clock = host_clocks(monkeypatch)
    current: dict[str, Any] = {}
    lines: list[str] = []
    fans = FanController(PwmWriter(fake_sys), lambda: current["sample"], lines.append)
    controllers, started = {PWM1: PiController(40, 50, 0.2)}, clock["steady"]

    def measured() -> None:
        """hddfancontrol writes a sample, dated by the clock on the wall."""
        temps = {"sda": 30.0, "coretemp.0/1": 60.0}
        current["sample"] = {"time": fancontrol.datetime.now(UTC).isoformat(), "temps": temps}

    def later(seconds: float) -> tuple[str, bool]:
        """The value of the fan and whether it is a failure, at the look of the control after so long."""
        clock["wall"] += seconds
        clock["steady"] += seconds
        fans._control_step(SETTINGS, controllers, {}, 20, 120, started)
        return read(fake_sys, "pwm1"), fans.auto.failsafe

    measured()
    for _ in range(12):  # long after the start, which has its own time to wait
        later(20)
        measured()
    assert later(1) == ("111", False)  # 20 %, the minimum
    clock["wall"] += leap
    assert later(19) == ("255", False)
    measured()
    assert later(1)[0] != "255" and not fans.auto.failsafe and lines == []
    # Again, and hddfancontrol says nothing more.
    clock["wall"] += leap
    assert later(100) == ("255", False) and later(30) == ("255", True)
    assert lines == ["WARNING: no recent drive temperature, fans at full speed (HFC-207)"]
    # A sample that is old already when it comes ends nothing: it was written before the clock was set once more.
    measured()
    clock["wall"] += leap
    assert later(1) == ("255", True)
    measured()
    assert later(20)[0] != "255" and not fans.auto.failsafe
    assert lines[1:] == ["Drive temperatures are back, fan control resumes"]


async def test_a_sample_from_the_future_is_stale(fake_sys: Path, fast: None) -> None:
    """A sample timed more than a minute ahead (a clock that jumped back) never counts as fresh: full speed."""
    future = sample({"sda": 30.0}, age=-3600)
    fans = FanController(PwmWriter(fake_sys), lambda: future, lambda text: None)
    fans.start_control(SETTINGS)
    await asyncio.sleep(0.1)
    assert fans.auto.speed == 1.0 and fans.auto.hottest is None and read(fake_sys, "pwm1") == "255"
    await fans.stop()
    assert not fancontrol._is_stale(-30.0, 120.0) and fancontrol._is_stale(-61.0, 120.0)
    assert fancontrol._is_stale(None, 120.0) and fancontrol._is_stale(121.0, 120.0)


def test_writer_with_a_mode_that_is_no_text(fake_sys: Path) -> None:
    """Bytes that are no text are no mode: the output is taken and given back like one whose mode cannot be read."""
    enable = fake_sys / "class/hwmon/hwmon2/pwm1_enable"
    enable.write_bytes(b"\xff\xfe\n")
    writer = PwmWriter(fake_sys)
    writer.write(PWM1, 40)
    assert read(fake_sys, "pwm1_enable") == "1" and read(fake_sys, "pwm1") == "40"
    writer.restore()
    assert read(fake_sys, "pwm1_enable") == "1" and read(fake_sys, "pwm1") == "255"


@pytest.mark.parametrize(("mode", "given_back"), [(0o644, ("1", "255")), (0o200, ("2", "40"))])
def test_writer_with_an_enable_file_it_cannot_read(
    fake_sys: Path, monkeypatch: pytest.MonkeyPatch, mode: int, given_back: tuple[str, str]
) -> None:
    """An enable file that exists but cannot be read is still switched to manual; giving it back means full speed.

    Its old mode is unknown, so restore cannot put it back: writing only the
    old value would leave the fan in manual mode at a speed the chip had
    picked for that moment, for good. But the mode of dell_smm can only be
    written, and its documentation says that 2 gives the fans back to the BIOS.
    """
    enable, read_file = fake_sys / "class/hwmon/hwmon2/pwm1_enable", PwmWriter._read
    enable.chmod(mode)
    # Not by its permissions alone: root reads any file here, but not such a one in the real /sys.
    monkeypatch.setattr(PwmWriter, "_read", lambda self, path: None if path.endswith("_enable") else read_file(self, path))
    writer = PwmWriter(fake_sys)
    writer.write(PWM1, 200)
    writer.write(PWM1, 40)
    enable.chmod(0o644)
    assert (read(fake_sys, "pwm1_enable"), read(fake_sys, "pwm1")) == ("1", "40")
    writer.restore()
    assert (read(fake_sys, "pwm1_enable"), read(fake_sys, "pwm1")) == given_back
