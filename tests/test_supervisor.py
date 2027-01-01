"""Running, restarting and stopping the daemons, the modes and the PWM test."""

from __future__ import annotations

import asyncio
import contextlib
import json
import math
import os
import shutil
import signal
import threading
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Any

import pytest
from conftest import HangThreads, ScriptMaker, old_driver

from hddfancontrol_webui import aio as aio_module
from hddfancontrol_webui import answers
from hddfancontrol_webui import supervisor as supervisor_module
from hddfancontrol_webui.const import RESTART_RESET_AFTER
from hddfancontrol_webui.fancontrol import FanController, PwmWriter
from hddfancontrol_webui.hardware import Hardware
from hddfancontrol_webui.labels import Labels
from hddfancontrol_webui.settings import Hwmon, Pwm, Settings, SettingsError, SettingsStore, from_dict
from hddfancontrol_webui.supervisor import Busy, Daemon, LogBuffer, ReadOnly, Supervisor, _aside
from hddfancontrol_webui.templog import TempLog, split_sample

PWM1 = "/sys/class/hwmon/hwmon2/pwm1"
DRIVE = "/dev/disk/by-id/ata-ST4000VN006-3CW104_ZW627CWW"
CONFIG = {
    "drives": [DRIVE],
    "pwms": [{"path": PWM1, "start": 200, "stop": 75}],
    "interval_s": 1,
}

# Stands in for hddfancontrol: records its arguments, answers pwm-test, runs until stopped.
FAKE_HDDFANCONTROL = """
log = os.environ.get("FAKE_LOG")
if log:
    with open(log, "a") as handle:
        handle.write(" ".join(sys.argv[1:]) + "\\n")
if "pwm-test" in sys.argv:
    path = sys.argv[-1]
    fake_sys = os.environ.get("FAKE_SYS")
    if fake_sys and log:
        with open(fake_sys + path.removeprefix("/sys") + "_enable") as enable, open(log, "a") as handle:
            handle.write(f"enable during test: {enable.read().strip()}\\n")
    print(f"INFO Testing fan {path}, this may take a long time", flush=True)
    if path.endswith("pwm2"):
        print(f"ERROR Fan {path} test failed: no RPM change", flush=True)
    else:
        print(f"INFO Fan {path}] start/stop thresholds: 180/62", flush=True)
    sys.exit(0)
print("running", flush=True)
time.sleep(60)
"""


def read(path: Path) -> str:
    """Read a file that may not exist yet."""
    return path.read_text() if path.exists() else ""


async def wait_for(predicate: Any, limit: float = 20.0) -> None:
    """Wait until predicate() is true. A machine that is busy with other things takes seconds to start a few programs."""
    loop = asyncio.get_running_loop()
    end = loop.time() + limit
    while not predicate():
        if loop.time() > end:
            raise AssertionError("condition not met in time")
        await asyncio.sleep(0.02)


@pytest.fixture
def setup(
    tmp_path: Path, fake_sys: Path, make_script: ScriptMaker, monkeypatch: pytest.MonkeyPatch
) -> tuple[Supervisor, Path]:
    """A supervisor with fake programs and a saved complete configuration."""
    calls = tmp_path / "calls.log"
    monkeypatch.setenv("FAKE_LOG", str(calls))
    store = SettingsStore(tmp_path / "config", {})
    store.save(from_dict(CONFIG))
    logs = LogBuffer(echo=False)
    fans = FanController(PwmWriter(fake_sys), lambda: None, lambda text: logs.add("fan-control", text))
    supervisor = Supervisor(
        store,
        logs,
        tmp_path / "config" / "templog" / "temps.jsonl",
        fans,
        hddfancontrol=make_script("hddfancontrol", FAKE_HDDFANCONTROL),
        hdidle=make_script("hd-idle", "print('hd-idle', sys.argv[1:], flush=True); time.sleep(60)"),
    )
    return supervisor, calls


def test_log_buffer(capsys: pytest.CaptureFixture[str]) -> None:
    """Lines are numbered, trimmed and echoed with their source."""
    logs = LogBuffer(maxlen=2)
    for i in range(3):
        logs.add("x", f"line {i}\n")
    assert [line["text"] for line in logs.since(0)] == ["line 1", "line 2"]
    assert logs.since(3) == [] and logs.last_seq == 3
    logs.close()  # the echo thread writes what is queued
    assert "[x] line 2" in capsys.readouterr().out


def test_a_code_of_the_login_is_only_in_the_log_of_the_container(capsys: pytest.CaptureFixture[str]) -> None:
    """The page shows the log to every session, and to programs with the access token: there it would be worth the login."""
    logs = LogBuffer()
    logs.add("gateway", "LOGIN RESET: this code sets a new username: 1a2b-3c4d-5e6f-7a8b. If it was not you")
    logs.add("webui", "1a2b-3c4d-5e6f-7a8b")
    logs.close()
    texts = [line["text"] for line in logs.since(0)]
    assert texts == [
        "LOGIN RESET: this code sets a new username: (only in the log of the container). If it was not you",
        "1a2b-3c4d-5e6f-7a8b",  # no other source writes one
    ]
    assert "username: 1a2b-3c4d-5e6f-7a8b. If" in capsys.readouterr().out


async def test_curve_mode(setup: tuple[Supervisor, Path]) -> None:
    """hddfancontrol only measures, the fan controller runs the curve, hd-idle runs, and all stop."""
    supervisor, calls = setup
    await supervisor.start()
    await wait_for(lambda: supervisor.hddfancontrol.state == "running" and supervisor.hdidle.state == "running")
    assert supervisor.mode == "running"
    assert supervisor.fans.mode == "curve" and supervisor.fans.active
    await wait_for(lambda: "--fan-cmd /bin/true" in read(calls))
    assert "--pwm" not in read(calls)
    assert "--temp-log" in read(calls)
    status = supervisor.status()
    assert status["daemons"]["hddfancontrol"]["pid"] and status["control_mode"] == "curve"
    await supervisor.stop()
    assert supervisor.mode == "stopped"
    assert supervisor.hddfancontrol.pid is None


async def test_the_folder_of_the_temperature_log_is_made_when_it_can_be(
    setup: tuple[Supervisor, Path], fake_dev: Path, fake_sys: Path
) -> None:
    """Not at a start with a full or read-only /config: hddfancontrol is told where to log all the same, and ends without it.

    It ran without the log before, and measured for nobody: the fans stayed
    at full speed also once /config was fine, until somebody restarted.
    """
    supervisor, calls = setup
    assert supervisor.temp_log is not None
    folder, supervisor._place_period = supervisor.temp_log.parent, 0.02
    supervisor.hardware = Hardware(fake_dev, fake_sys)
    folder.parent.mkdir(parents=True, exist_ok=True)
    folder.write_text("in the way")
    await supervisor.start()
    await wait_for(lambda: f"--temp-log {supervisor.temp_log}" in read(calls))
    await asyncio.sleep(0.1)
    failures = [line["text"] for line in supervisor.logs.since(0) if "cannot create" in line["text"]]
    assert len(failures) == 1 and str(folder) in failures[0]  # tried again since, and said once
    folder.unlink()
    await wait_for(folder.is_dir)
    await wait_for(lambda: not supervisor._unlogged)
    await supervisor.stop()


async def test_old_temperature_logs_are_deleted_at_the_start(
    setup: tuple[Supervisor, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Those of days long gone, said in the log; when they cannot be, hddfancontrol starts all the same."""
    supervisor, calls = setup
    assert supervisor.temp_log is not None
    supervisor.temp_log.parent.mkdir(parents=True)
    for number in (1, 2, 4):
        (supervisor.temp_log.parent / f"temps_0000000{number}.jsonl.gz").touch()
    await supervisor.start()
    await wait_for(lambda: "--temp-log-max-files 1" in read(calls))
    assert [file.name for file in supervisor.temp_log.parent.iterdir()] == ["temps_00000001.jsonl.gz"]
    assert any(line["text"].startswith("Deleted 2 old temperature logs") for line in supervisor.logs.since(0))
    calls.write_text("")

    def refused(_: Path) -> int:
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(supervisor_module, "drop_old_logs", refused)
    await supervisor.restart()
    await wait_for(lambda: "--temp-log-max-files 1" in read(calls))
    assert any("Cannot delete the old temperature logs" in line["text"] for line in supervisor.logs.since(0))
    await supervisor.stop()


async def test_hd_idle_puts_a_sas_drive_in_standby(
    tmp_path: Path, fake_sys: Path, fake_dev: Path, make_script: ScriptMaker
) -> None:
    """Stopped, as a SATA drive is, most controllers would not start it again when it is read (Hardware.sas_drives)."""
    sda, other = "/dev/disk/by-id/wwn-0x5000c500e0000001", "/dev/disk/by-id/nvme-Samsung_980_S64"
    (fake_sys / "class/block/sda/device/vendor").write_text("SEAGATE \n")
    supervisor = Supervisor(
        SettingsStore(tmp_path / "config", {}),
        LogBuffer(echo=False),
        None,
        FanController(PwmWriter(fake_sys), lambda: None, lambda _: None),
        hddfancontrol=make_script("hddfancontrol", FAKE_HDDFANCONTROL),
        hdidle=make_script("hd-idle", "time.sleep(60)"),
        hardware=Hardware(fake_dev, fake_sys),
    )
    await supervisor.apply(from_dict({**CONFIG, "drives": [sda, other], "spin_down_command": "scsi"}))
    first, second = ["-a", sda, "-i", "600", "-c", "scsi", "-p", "3"], ["-a", other, "-i", "600", "-c", "scsi"]
    assert supervisor.hdidle.args == ["-i", "0", *first, *second]
    await supervisor.keep_awake([other])
    assert supervisor.hdidle.args == ["-i", "0", *first]
    await supervisor.keep_awake([])
    await supervisor.apply(from_dict({**CONFIG, "drives": [sda, other], "spin_down_command": "auto"}))
    assert supervisor.hdidle.args == ["-i", "0", *first, "-a", other, "-i", "600", "-c", "ata"]
    await supervisor.stop()


async def test_hd_idle_leaves_a_drive_under_test_alone(
    tmp_path: Path, fake_sys: Path, fake_dev: Path, make_script: ScriptMaker, monkeypatch: pytest.MonkeyPatch
) -> None:
    """While a self-test runs on a drive, hd-idle runs without it, whatever its name; nothing else is restarted."""
    sda, same = "/dev/disk/by-id/ata-ST4000VN006-3CW104_ZW627CWW", "/dev/disk/by-id/wwn-0x5000c500e0000001"
    other = "/dev/disk/by-id/nvme-Samsung_980_S64"
    store = SettingsStore(tmp_path / "config", {})
    store.save(from_dict({**CONFIG, "drives": [sda, other], "spin_down_time_s": 600}))
    logs = LogBuffer(echo=False)
    fans = FanController(PwmWriter(fake_sys), lambda: None, lambda _: None)
    supervisor = Supervisor(
        store,
        logs,
        None,
        fans,
        hddfancontrol=make_script("hddfancontrol", FAKE_HDDFANCONTROL),
        hdidle=make_script("hd-idle", "time.sleep(60)"),
        hardware=Hardware(fake_dev, fake_sys),
    )

    def lines() -> list[str]:
        return [line["text"] for line in logs.since(0) if "self-test" in line["text"]]

    await supervisor.keep_awake([same])  # before the start: it is taken there
    await supervisor.start()
    await wait_for(lambda: supervisor.hddfancontrol.pid and supervisor.hdidle.pid)
    assert supervisor.hdidle.args == ["-i", "0", "-a", other, "-i", "600", "-c", "ata"]
    measuring, idle = supervisor.hddfancontrol.pid, supervisor.hdidle.pid
    await supervisor.keep_awake([same])
    assert supervisor.hdidle.pid == idle
    # Every drive is under test: nothing is left to hd-idle, also after a restart.
    await supervisor.keep_awake([same, other])
    assert not supervisor.hdidle.active
    await supervisor.restart()
    assert not supervisor.hdidle.active and lines()[-1] == "hd-idle does not run until the SMART self-tests are over."
    await wait_for(lambda: supervisor.hddfancontrol.pid and supervisor.hddfancontrol.pid != measuring)
    measuring = supervisor.hddfancontrol.pid
    await supervisor.keep_awake([])
    await wait_for(lambda: supervisor.hdidle.pid)
    assert supervisor.hdidle.args == ["-i", "0", "-a", sda, "-i", "600", "-c", "ata", "-a", other, "-i", "600", "-c", "ata"]
    assert supervisor.hddfancontrol.pid == measuring and supervisor.fans.active
    assert lines()[-1] == "The SMART self-tests are over, the drives are spun down again when idle"
    # A drive that is never spun down changes nothing.
    await supervisor.apply(from_dict({**CONFIG, "drives": [sda, other], "spin_down_drives": {sda: 0}}))
    await wait_for(lambda: supervisor.hdidle.pid)
    idle, said = supervisor.hdidle.pid, len(lines())
    await supervisor.keep_awake([same])
    assert supervisor.hdidle.pid == idle and len(lines()) == said
    # When the drives cannot be told just then, the monitor says it again a minute later: it is not taken for done.
    arguments = supervisor._hdidle_args

    async def refused() -> None:
        raise RuntimeError("can't start new thread")

    with monkeypatch.context() as patch, pytest.raises(RuntimeError, match="new thread"):
        patch.setattr(supervisor, "_hdidle_args", refused)
        await supervisor.keep_awake([other])
    assert supervisor._hdidle_args == arguments and supervisor.hdidle.pid == idle
    await supervisor.keep_awake([other])
    assert not supervisor.hdidle.active  # the other one is never spun down
    await supervisor.keep_awake([])
    await wait_for(lambda: supervisor.hdidle.pid)
    idle = supervisor.hdidle.pid
    # Once the web UI is stopping, hd-idle is not started again.
    await supervisor.release_fans()
    await supervisor.keep_awake([other])
    assert supervisor.hdidle.pid == idle
    await supervisor.stop()
    await supervisor.keep_awake([])
    assert not supervisor.hdidle.active


async def test_a_drive_that_is_back_under_another_letter(
    tmp_path: Path, fake_sys: Path, fake_dev: Path, make_script: ScriptMaker
) -> None:
    """hddfancontrol and hd-idle look at the names of the drives when they start: one that was sda and is sdc never slept again.

    It is back before any look finds it gone. A name that two disks have,
    which udev gives now to the one and now to the other, is another thing.
    """
    sda, other = "/dev/disk/by-id/wwn-0x5000c500e0000001", "/dev/disk/by-id/nvme-Samsung_980_S64"
    store, logs = SettingsStore(tmp_path / "config", {}), LogBuffer(echo=False)
    store.save(from_dict({**CONFIG, "drives": [sda, other]}))
    supervisor = Supervisor(
        store,
        logs,
        None,
        FanController(PwmWriter(fake_sys), lambda: None, lambda _: None),
        hddfancontrol=make_script("hddfancontrol", FAKE_HDDFANCONTROL),
        hdidle=make_script("hd-idle", "time.sleep(60)"),
        hardware=Hardware(fake_dev, fake_sys),
        place_period=0.05,
    )
    block = fake_sys / "class/block"

    def disk(node: str, number: int) -> None:
        """The kernel has this disk."""
        (fake_dev / node).write_text("")
        (block / node).mkdir(exist_ok=True)
        (block / node / "diskseq").write_text(f"{number}\n")

    def leads_to(drive: str, node: str) -> None:
        link = fake_dev / drive.removeprefix("/dev/")
        link.unlink()
        link.symlink_to(f"../../{node}")

    async def settled() -> tuple[int | None, int | None, int]:
        """The programs that run after a few looks, and how many times a drive was said to be back."""
        await asyncio.sleep(0.3)
        await wait_for(lambda: supervisor.hddfancontrol.pid and supervisor.hdidle.pid and supervisor.fans.active)
        said = sum("came back under another name" in line["text"] for line in logs.since(0))
        return supervisor.hddfancontrol.pid, supervisor.hdidle.pid, said

    disk("sda", 1)
    await supervisor.start()
    first, args = await settled(), supervisor.hdidle.args
    disk("sdb", 2)
    leads_to(sda, "sdb")  # two disks with one name
    assert await settled() == first and first[2] == 0
    leads_to(sda, "sda")
    disk("sda", 9)  # back under its own letter, where both programs find it
    assert await settled() == first
    disk("sdc", 3)
    leads_to(sda, "sdc")
    shutil.rmtree(block / "sda")
    second = await settled()
    assert second[2] == 1 and not {*second[:2]} & {*first[:2]} and supervisor.hdidle.args == args  # both, once
    # Back once more, and another disk has its letter.
    disk("sdc", 4)
    disk("sdd", 5)
    supervisor._silent = frozenset({sda})  # left out, since it did not answer: now somebody has seen to it
    leads_to(sda, "sdd")
    third = await settled()
    assert third[2] == 2 and not {*third[:2]} & {*second[:2]} and not supervisor._silent
    (fake_dev / "sdd").unlink()
    shutil.rmtree(block / "sdd")
    await wait_for(lambda: supervisor.missing_drives == [sda])
    assert (await settled())[2] == 2  # one that is gone is not back
    await supervisor.stop()


async def test_auto_mode_and_apply(setup: tuple[Supervisor, Path]) -> None:
    """Auto mode runs hddfancontrol as a probe and the controller drives the fans."""
    supervisor, calls = setup
    await supervisor.start()
    await supervisor.apply(from_dict({**CONFIG, "control_mode": "auto"}))
    await wait_for(lambda: "--fan-cmd /bin/true" in read(calls))
    assert supervisor.fans.mode == "auto"
    assert supervisor.source == "file"
    await supervisor.stop()
    assert supervisor.fans.mode is None


async def test_manual_mode(setup: tuple[Supervisor, Path], fake_sys: Path) -> None:
    """Manual control writes the PWM files and goes back to automatic control."""
    supervisor, calls = setup
    await supervisor.start()
    with pytest.raises(Busy):
        supervisor.set_pwm(PWM1, 10)
    await supervisor.set_manual(True)
    await supervisor.set_manual(True)
    assert supervisor.mode == "manual"
    supervisor.set_pwm(PWM1, 99)
    assert (fake_sys / "class/hwmon/hwmon2/pwm1").read_text().strip() == "99"
    supervisor.set_pwm("/sys/class/hwmon/hwmon2/pwm2", 10)  # not a chosen fan: still allowed by hand
    assert (fake_sys / "class/hwmon/hwmon2/pwm2").read_text().strip() == "10"
    await wait_for(lambda: "--fan-cmd" in read(calls))
    await supervisor.set_manual(False)
    assert (fake_sys / "class/hwmon/hwmon2/pwm1_enable").read_text().strip() == "5"
    assert (fake_sys / "class/hwmon/hwmon2/pwm2").read_text().strip() == "255"  # its value is given back
    assert supervisor.mode == "running"
    await supervisor.stop()


async def test_manual_without_drives(tmp_path: Path, fake_sys: Path) -> None:
    """Manual control works without any setting, and warns that nothing is watched."""
    logs = LogBuffer(echo=False)
    supervisor = Supervisor(
        SettingsStore(tmp_path, {}), logs, None, FanController(PwmWriter(fake_sys), lambda: None, lambda _: None)
    )
    assert supervisor.mode == "waiting"
    await supervisor.start()
    await supervisor.set_manual(True)
    assert any("cannot watch" in line["text"] for line in logs.since(0))
    await supervisor.stop()


async def test_pwm_test(setup: tuple[Supervisor, Path]) -> None:
    """The test stops the daemons, finds the values, and starts everything again."""
    supervisor, _ = setup
    await supervisor.start()
    await supervisor.start_pwm_test([PWM1, "/sys/class/hwmon/hwmon2/pwm2"])
    assert supervisor.mode == "pwm_test"
    changes: list[Callable[[], Awaitable[Any]]] = [
        supervisor.restart,
        supervisor.reset,
        lambda: supervisor.apply(supervisor.settings),
        lambda: supervisor.set_manual(True),
        lambda: supervisor.start_pwm_test([PWM1]),
    ]
    for change in changes:  # each of them starts the programs again
        with pytest.raises(Busy):
            await change()
    await wait_for(lambda: not supervisor.test.running)
    results = supervisor.status()["pwm_test"]["results"]
    assert results[PWM1] == {"status": "done", "start": 180, "stop": 62}
    assert results["/sys/class/hwmon/hwmon2/pwm2"] == {"status": "failed", "error": "no RPM change"}
    await wait_for(lambda: supervisor.hddfancontrol.state == "running")
    await supervisor.stop()


async def test_pwm_test_takes_the_output_and_gives_it_back(
    setup: tuple[Supervisor, Path], fake_sys: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An output driven by the chip is put in manual mode for the test, then given back."""
    supervisor, calls = setup
    monkeypatch.setenv("FAKE_SYS", str(fake_sys))
    enable = fake_sys / "class/hwmon/hwmon2/pwm1_enable"
    assert enable.read_text().strip() == "5"
    await supervisor.start_pwm_test([PWM1])
    await wait_for(lambda: not supervisor.test.running)
    assert "enable during test: 1" in read(calls)
    # Fan control takes the output again after the test; stopping gives it back to the chip.
    await supervisor.stop()
    assert enable.read_text().strip() == "5"


async def test_pwm_test_cancel(setup: tuple[Supervisor, Path], make_script: ScriptMaker) -> None:
    """Cancelling marks the running test and restarts the daemons."""
    supervisor, _ = setup
    supervisor.hddfancontrol.binary = make_script("slow", "print('testing', flush=True); time.sleep(60)")
    await supervisor.start_pwm_test([PWM1])
    await wait_for(lambda: PWM1 in supervisor.test.results)
    await supervisor.cancel_pwm_test()
    assert supervisor.test.results[PWM1]["status"] == "cancelled"
    assert not supervisor.test.running
    await supervisor.stop()


@pytest.mark.parametrize(
    ("said", "code", "result"),
    [
        (
            "ERROR [hddfancontrol] Fan device/1 test failed: Fan is not moving at maximum speed",
            0,
            {"error": "Fan is not moving at maximum speed", "reason": "not_moving"},
        ),
        (
            "ERROR [hddfancontrol] Fan device/1 test failed: Fan still moves at minimum speed",
            0,
            {"error": "Fan still moves at minimum speed", "reason": "never_stops"},
        ),
        (
            "Error: Failed to resolve fan rpm filepath\n\nCaused by:\n    Unable to find any fan RPM sysfs path",
            1,
            {"error": "Unable to find any fan RPM sysfs path", "reason": "no_speed"},
        ),
        ("ERROR [hddfancontrol] Fan device/1 test failed: Something else", 0, {"error": "Something else"}),
        (
            "Error: Failed to resolve fan rpm filepath\n\nCaused by:\n    Fan did not stabilize after 30s",
            1,
            {"error": "Fan did not stabilize after 30s"},
        ),
        ("Error: something short", 1, {"error": "something short"}),
        ("INFO [hddfancontrol] Testing fan device/1, this may take a long time", 1, {"error": "exit code 1"}),
    ],
)
async def test_why_the_test_of_a_fan_failed(
    setup: tuple[Supervisor, Path], make_script: ScriptMaker, said: str, code: int, result: dict[str, str]
) -> None:
    """The words of hddfancontrol 2.1.2 for what happens with many fans have a code, which the page explains."""
    supervisor, _ = setup
    supervisor.hddfancontrol.binary = make_script("hddfancontrol", f"print({said!r}, flush=True)\nsys.exit({code})")
    await supervisor.start_pwm_test([PWM1])
    await wait_for(lambda: not supervisor.test.running)
    assert supervisor.test.results[PWM1] == {"status": "failed", **result}
    await supervisor.stop()


@pytest.mark.parametrize(("rpm", "reason"), [("812", "never_stops"), ("0", "not_moving"), (None, "no_speed")])
async def test_why_no_speed_sensor_fits_a_fan(
    setup: tuple[Supervisor, Path], fake_sys: Path, fake_dev: Path, make_script: ScriptMaker, rpm: str | None, reason: str
) -> None:
    """With several sensors, as on nearly every motherboard, hddfancontrol says the same of all of them: that of the fan tells."""
    supervisor, _ = setup
    supervisor.hardware = Hardware(fake_dev, fake_sys)
    sensor = fake_sys / "class/hwmon/hwmon2/fan1_input"
    sensor.unlink()
    if rpm is not None:
        sensor.write_text(rpm + "\n")
    said = "Error: Failed to resolve fan rpm filepath\n\nCaused by:\n    Unable to resolve fan RPM sysfs path"
    supervisor.hddfancontrol.binary = make_script("hddfancontrol", f"print({said!r}, flush=True)\nsys.exit(1)")
    await supervisor.start_pwm_test([PWM1])
    await wait_for(lambda: not supervisor.test.running)
    failed = {"status": "failed", "error": "Unable to resolve fan RPM sysfs path", "reason": reason}
    assert supervisor.test.results[PWM1] == failed
    await supervisor.stop()


async def test_pwm_test_failures(setup: tuple[Supervisor, Path], make_script: ScriptMaker) -> None:
    """A missing program or a silent exit is a failed test."""
    supervisor, _ = setup
    supervisor.hddfancontrol.binary = "/nonexistent/hddfancontrol"
    await supervisor.start_pwm_test([PWM1])
    await wait_for(lambda: not supervisor.test.running)
    assert supervisor.test.results[PWM1]["status"] == "failed"
    await supervisor.stop()
    supervisor.hddfancontrol.binary = make_script("quiet", "sys.exit(3)")
    await supervisor.start_pwm_test([PWM1])
    await wait_for(lambda: not supervisor.test.running)
    assert supervisor.test.results[PWM1] == {"status": "failed", "error": "exit code 3"}
    await supervisor.stop()


async def test_reset_and_incomplete(setup: tuple[Supervisor, Path]) -> None:
    """Reset goes back to the (empty) environment, which waits for settings."""
    supervisor, _ = setup
    await supervisor.start()
    await supervisor.reset()
    assert supervisor.source == "environment" and supervisor.mode == "waiting"
    assert any("not controlled" in line["text"] for line in supervisor.logs.since(0))
    await supervisor.stop()


async def test_daemon_restarts(tmp_path: Path, make_script: ScriptMaker, monkeypatch: pytest.MonkeyPatch) -> None:
    """A daemon that exits is started again, with a growing delay; a missing one keeps trying."""
    real = asyncio.sleep
    delays: list[float] = []

    async def quick(delay: float) -> None:
        delays.append(delay)
        await real(0.01)

    monkeypatch.setattr(supervisor_module.asyncio, "sleep", quick)
    logs = LogBuffer(echo=False)
    daemon = Daemon("x", make_script("exits", "print('bye'); sys.exit(1)"), logs)
    daemon.start([])
    await wait_for(lambda: daemon.restarts >= 3)
    await daemon.stop()
    # wait_for sleeps too: keep only the restart delays.
    assert [d for d in delays if d >= 1][:3] == [5.0, 10.0, 20.0]
    assert daemon.last_exit == 1 and daemon.state == "stopped"
    assert [line["text"] for line in logs.since(0)].count("Exited with code 1 (HFC-308)") >= 3

    missing = Daemon("y", str(tmp_path / "missing"), logs)
    missing.start([])
    await wait_for(lambda: missing.restarts >= 1)
    assert any(line["text"].startswith(f"Cannot start {tmp_path / 'missing'} (HFC-109): ") for line in logs.since(0))
    await missing.stop()


async def test_what_hddfancontrol_repeats_stays_out_of_the_log(
    setup: tuple[Supervisor, Path], make_script: ScriptMaker
) -> None:
    """The lines of every measure (of 2.1.2) are left out: they would push everything else out of the log in a few hours."""
    supervisor, _ = setup
    kept = [
        "INFO  [hddfancontrol::probe] Using probing method 'smartctl SCT' for drive 'sda ST4000VN006'",
        "WARN  [hddfancontrol] Ignoring drive sda ST4000VN006 probe error (1/5): Failed to get drive sda ST4000VN006 temp",
        "Error: Failed to get hwmon nct6775.656/1 temp",
    ]
    routine = [
        "INFO  [hddfancontrol] Hwmon nct6775.656/1 temperature: 41°C",
        "INFO  [hddfancontrol] All drives are spun down",
        "INFO  [hddfancontrol::fan::cmd_fan] Fan /bin/true speed set to 33.3%",
    ]
    lines = [kept[0], *routine, kept[1], *routine, kept[2]]
    supervisor.hddfancontrol.binary = make_script("talks", f"print({chr(10).join(lines)!r}, flush=True); time.sleep(60)")
    await supervisor.start()
    await wait_for(lambda: any(line["text"] == kept[2] for line in supervisor.logs.since(0)))
    said = [line["text"] for line in supervisor.logs.since(0) if line["source"] == "hddfancontrol"]
    assert said[0].startswith("Starting: ") and said[1:] == kept
    await supervisor.stop()


async def test_long_lines_and_kill(make_script: ScriptMaker, monkeypatch: pytest.MonkeyPatch) -> None:
    """Overlong lines are skipped; a program that ignores SIGTERM is killed."""
    monkeypatch.setattr(supervisor_module, "STOP_TIMEOUT", 0.2)
    logs = LogBuffer(echo=False)
    body = (
        "import signal\n"
        "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        "print('x' * 200000, flush=True)\n"
        "print('after', flush=True)\n"
        "time.sleep(60)"
    )
    daemon = Daemon("z", make_script("stubborn", body), logs)
    daemon.start([])
    await wait_for(lambda: any(line["text"] == "after" for line in logs.since(0)))
    await asyncio.wait_for(daemon.stop(), 10)  # long before it would end by itself
    assert any("too long" in line["text"] for line in logs.since(0))


async def test_the_pause_before_a_program_starts_again(monkeypatch: pytest.MonkeyPatch) -> None:
    """It doubles while the program ends at once, or cannot start, and begins anew after one that had worked for a while."""
    seen: list[tuple[str, int | None]] = []
    worked: Iterator[float | None] = iter((0, None, RESTART_RESET_AFTER - 1, RESTART_RESET_AFTER, 0, None))

    class Clock:
        """That of the supervisor, which goes on only while a program works."""

        now = 0.0

        def monotonic(self) -> float:
            return self.now

    clock = Clock()

    class Ends:
        """A program that works for so long, and ends; or for good."""

        pid, returncode, stdout = 4242, 0, None

        def __init__(self, seconds: float) -> None:
            self.seconds = seconds

        async def wait(self) -> int:
            if self.seconds == math.inf:
                await asyncio.Event().wait()
            clock.now += self.seconds
            return 7

    async def start(*argv: str, **options: Any) -> Ends:
        if (seconds := next(worked, math.inf)) is None:
            raise FileNotFoundError(2, "No such file or directory")
        return Ends(seconds)

    monkeypatch.setattr(supervisor_module, "time", clock)
    monkeypatch.setattr(supervisor_module, "start_program", start)
    monkeypatch.setattr(supervisor_module, "RESTART_DELAY_MIN", 0.01)
    monkeypatch.setattr(supervisor_module, "RESTART_DELAY_MAX", 0.03)
    logs = LogBuffer(echo=False)
    daemon = Daemon("hd-idle", "hd-idle", logs, on_exit=lambda: seen.append((daemon.state, daemon.pid)))
    daemon.start([])
    await wait_for(lambda: daemon.restarts == 6 and daemon.state == "running" and daemon.pid == 4242)
    pauses = [line["text"].split()[3] for line in logs.since(0) if line["text"].startswith("Starting again in ")]
    assert pauses == ["0.01", "0.02", "0.03", "0.01", "0.02", "0.03"] and daemon.last_exit == 7
    ended, failed = ("restarting", None), ("failed", None)
    assert seen == [ended, failed, ended, ended, ended, failed]
    await daemon.stop()
    daemon.start([])
    assert daemon.status()["restarts"] == 0 and daemon.status()["last_exit"] is None
    await daemon.stop()


async def test_a_program_stuck_in_the_kernel_is_not_waited_for(monkeypatch: pytest.MonkeyPatch) -> None:
    """With a drive that does not answer not even SIGKILL ends it: a save or a restart that stopped it never ended."""
    signals: list[str] = []

    class Stuck:
        """What the daemon uses of a process that waits for its I/O."""

        pid, returncode = 4242, None

        def __init__(self) -> None:
            self.stdout = asyncio.StreamReader()
            self.kill, self.terminate = lambda: signals.append("KILL"), lambda: signals.append("TERM")

        async def wait(self) -> int:
            await asyncio.Event().wait()
            return 0

    async def start(*argv: str, **options: Any) -> Stuck:
        return Stuck()

    monkeypatch.setattr(supervisor_module, "start_program", start)
    monkeypatch.setattr(supervisor_module, "STOP_TIMEOUT", 0.05)
    monkeypatch.setattr(aio_module, "KILL_WAIT_S", 0.05)
    logs = LogBuffer(echo=False)
    daemon = Daemon("hddfancontrol", "hddfancontrol", logs)
    daemon.start(["--drives", "/dev/sda"])
    await wait_for(lambda: daemon.pid == 4242)
    async with asyncio.timeout(5):
        await daemon.stop()
    assert signals == ["TERM", "KILL"] and not daemon.active and daemon.pid is None
    assert "it was killed and does not end" in logs.since(0)[-1]["text"]
    daemon.start(["--drives", "/dev/sdb"])  # and the next one starts beside it
    await wait_for(lambda: daemon.pid == 4242)
    await daemon.stop()


def test_settings_error_in_status(tmp_path: Path, fake_sys: Path) -> None:
    """A broken settings file shows in the status."""
    (tmp_path / "settings.json").write_text(json.dumps({"interval_s": -1}))
    supervisor = Supervisor(
        SettingsStore(tmp_path, {}),
        LogBuffer(echo=False),
        None,
        FanController(PwmWriter(fake_sys), lambda: None, lambda _: None),
    )
    assert supervisor.status()["settings_error"][0]["field"] == "interval_s"


async def test_read_only(setup: tuple[Supervisor, Path], fake_sys: Path) -> None:
    """With /sys read only nothing starts, and manual control and the PWM test are refused."""
    supervisor, calls = setup
    supervisor.read_only = True
    await supervisor.start()
    assert supervisor.mode == "read_only" and supervisor.status()["read_only"] is True
    assert not supervisor.hddfancontrol.active and not supervisor.hdidle.active and not supervisor.fans.active
    assert any("read only" in line["text"] for line in supervisor.logs.since(0))
    with pytest.raises(ReadOnly):
        await supervisor.set_manual(True)
    with pytest.raises(ReadOnly):
        await supervisor.start_pwm_test([PWM1])
    assert not supervisor.manual and not supervisor.test.running
    assert (fake_sys / "class/hwmon/hwmon2/pwm1_enable").read_text().strip() == "5"
    await supervisor.stop()


async def test_fans_follow_their_chip(
    tmp_path: Path, fake_sys: Path, fake_dev: Path, make_script: ScriptMaker, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A fan is found again when the hwmon number of its chip changes; a missing chip stops its control."""
    calls = tmp_path / "calls.log"
    monkeypatch.setenv("FAKE_LOG", str(calls))
    store = SettingsStore(tmp_path / "config", {})
    store.save(from_dict(CONFIG))
    chip = "/sys/devices/platform/nct6775.656"
    moved: list[dict[str, str]] = []
    hddfancontrol = make_script("hddfancontrol", FAKE_HDDFANCONTROL)
    hdidle = make_script("hd-idle", "time.sleep(60)")

    def make() -> Supervisor:
        logs = LogBuffer(echo=False)
        fans = FanController(PwmWriter(fake_sys), lambda: None, lambda text: None)
        return Supervisor(
            store,
            logs,
            None,
            fans,
            hddfancontrol=hddfancontrol,
            hdidle=hdidle,
            hardware=Hardware(fake_dev, fake_sys),
            on_pwm_moved=moved.append,
        )

    supervisor = make()
    await supervisor.start()
    assert supervisor.settings.pwms[0].chip == chip
    assert store.load()[0].pwms[0].chip == chip  # recorded for the next start
    await supervisor.stop()

    (fake_sys / "class/hwmon/hwmon2").rename(fake_sys / "class/hwmon/hwmon7")
    moved_to = "/sys/class/hwmon/hwmon7/pwm1"
    supervisor = make()
    await supervisor.start()
    assert supervisor.settings.pwms[0].path == moved_to and store.load()[0].pwms[0].path == moved_to
    assert moved == [{PWM1: moved_to}] and any(
        f"{PWM1} is now {moved_to}" in line["text"] for line in supervisor.logs.since(0)
    )
    await wait_for(lambda: moved_to in supervisor.fans.writer.values)
    await supervisor.stop()

    (fake_sys / "class/hwmon/hwmon7").rename(tmp_path / "gone")
    supervisor = make()
    await supervisor.start()
    assert supervisor.missing_pwms == [moved_to] and supervisor.status()["missing_pwms"] == [moved_to]
    # The drives are still watched: only the missing fan is left alone.
    assert supervisor.hddfancontrol.active and not supervisor.fans.active
    # No fan is driven: not "running", though hddfancontrol measures.
    assert supervisor.mode == "fans_missing" and supervisor.status()["mode"] == "fans_missing"
    assert any("not on the host" in line["text"] for line in supervisor.logs.since(0))
    # Nothing changed yet: a look finds nothing to do.
    assert not await supervisor.recheck_fans()
    # The chip comes back (its module loaded late): the fan is controlled again.
    (tmp_path / "gone").rename(fake_sys / "class/hwmon/hwmon3")
    assert await supervisor.recheck_fans()
    back = "/sys/class/hwmon/hwmon3/pwm1"
    assert supervisor.missing_pwms == [] and supervisor.settings.pwms[0].path == back
    assert store.load()[0].pwms[0].path == back
    await wait_for(lambda: back in supervisor.fans.writer.values)
    assert any("came back" in line["text"] for line in supervisor.logs.since(0))
    await supervisor.stop()


async def test_a_chip_whose_driver_registers_in_the_old_way(
    tmp_path: Path, fake_sys: Path, fake_dev: Path, make_script: ScriptMaker, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its files are in hwmon2/device, as the guide of hddfancontrol has written them for years. A newer kernel moves them."""
    calls, device = tmp_path / "calls.log", fake_sys / "devices/platform/nct6775.656"
    monkeypatch.setenv("FAKE_LOG", str(calls))
    hwmon = fake_sys / "class/hwmon/hwmon2"
    old_driver(hwmon)
    fan, sensor = (f"/sys/class/hwmon/hwmon2/device/{name}" for name in ("pwm1", "temp1_input"))
    moved: list[dict[str, str]] = []

    async def start() -> Supervisor:
        """A start of the web UI with them in its variables."""
        variables = {"DRIVES": CONFIG["drives"][0], "PWM": f"{fan}:200:75", "HWMONS": f"{sensor}:30:90"}
        supervisor = Supervisor(
            SettingsStore(tmp_path / "config", variables),
            LogBuffer(echo=False),
            None,
            FanController(PwmWriter(fake_sys, tmp_path / "config/pwm-state.json"), lambda: None, lambda text: None),
            hddfancontrol=make_script("hddfancontrol", FAKE_HDDFANCONTROL),
            hdidle=make_script("hd-idle", "time.sleep(60)"),
            hardware=Hardware(fake_dev, fake_sys),
            on_pwm_moved=moved.append,
        )
        await supervisor.start()
        await wait_for(lambda: supervisor.fans.writer.values)
        assert supervisor.store.error is None and not supervisor.missing_pwms and not supervisor.missing_hwmons
        return supervisor

    supervisor = await start()
    assert supervisor.fans.writer.values == {fan: 255} and (device / "pwm1_enable").read_text() == "1\n"
    await wait_for(lambda: f"--hwmons {sensor}:30:90" in read(calls))
    await supervisor.start_pwm_test([fan])
    await wait_for(lambda: not supervisor.test.running and supervisor.fans.writer.values)
    assert supervisor.test.results[fan]["status"] == "done" and f"pwm-test --pwm {fan}" in read(calls)
    await supervisor.stop()
    assert (device / "pwm1_enable").read_text() == "5\n" and sorted(file.name for file in hwmon.iterdir()) == ["device"]
    for file in device.iterdir():
        file.rename(hwmon / file.name)
    supervisor = await start()
    assert supervisor.settings.pwms[0].path == PWM1 and moved == [{fan: PWM1}]
    assert supervisor.settings.hwmons[0].path == sensor.replace("/device/", "/")
    assert (hwmon / "pwm1_enable").read_text() == "1\n"
    await supervisor.stop()


async def test_a_chip_on_one_of_several_buses_is_followed_by_the_name_of_its_bus(
    tmp_path: Path, fake_sys: Path, fake_dev: Path, make_script: ScriptMaker, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The controller of AMD processors has a bus for each port, and the kernel can give one the number of another at a boot.

    A fan and a sensor at the same address on two of them, in settings that
    0.19.1 saved with the numbers: each stays its own.
    """
    monkeypatch.setenv("FAKE_LOG", str(tmp_path / "calls.log"))
    controller, place = fake_sys / "devices/pci0000:00/0000:00:14.0", "/sys/devices/pci0000:00/0000:00:14.0"
    hddfancontrol, hdidle = make_script("hddfancontrol", FAKE_HDDFANCONTROL), make_script("hd-idle", "time.sleep(60)")
    add_chip(fake_sys, 5, "none", name="jc42", temp1_input="30000")
    fan = {"path": PWM1, "start": 200, "stop": 75, "chip": f"{place}/i2c-1/1-002e"}
    sensor = {"path": SENSOR, "temp_min": 40, "temp_max": 80, "chip": f"{place}/i2c-2/2-002e"}
    store = SettingsStore(tmp_path / "config", {})
    store.save(from_dict({**CONFIG, "pwms": [fan], "hwmons": [sensor]}))

    async def boot(*buses: int) -> list[str | None]:
        """A boot that gives the buses of the fan and of the sensor these numbers; return the chips that they are kept with."""
        shutil.rmtree(controller, ignore_errors=True)
        for hwmon, bus, port in zip((2, 5), buses, (0, 2), strict=True):
            (controller / f"i2c-{bus}/{bus}-002e").mkdir(parents=True)
            (controller / f"i2c-{bus}/name").write_text(f"SMBus PIIX4 adapter port {port} at 0b00\n")
            (fake_sys / f"class/hwmon/hwmon{hwmon}/device").unlink()
            (fake_sys / f"class/hwmon/hwmon{hwmon}/device").symlink_to(controller / f"i2c-{bus}/{bus}-002e")
        fans, host = FanController(PwmWriter(fake_sys), lambda: None, lambda text: None), Hardware(fake_dev, fake_sys)
        logs = LogBuffer(echo=False)
        supervisor = Supervisor(store, logs, None, fans, hddfancontrol=hddfancontrol, hdidle=hdidle, hardware=host)
        await supervisor.start()
        await wait_for(lambda: PWM1 in fans.writer.values)
        assert not supervisor.missing_pwms and not supervisor.missing_hwmons
        assert store.load() == (supervisor.settings, "file") and store.error is None
        await supervisor.stop()
        return [supervisor.settings.pwms[0].chip, supervisor.settings.hwmons[0].chip]

    names = [f"{place}/i2c-SMBus_PIIX4_adapter_port_{port}_at_0b00/002e" for port in (0, 2)]
    assert [await boot(*buses) for buses in ((1, 2), (2, 1), (3, 4))] == [names] * 3


async def test_the_fans_of_the_environment_are_kept_with_their_chip(
    tmp_path: Path, fake_sys: Path, fake_dev: Path, make_script: ScriptMaker, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A variable has only a path: after a boot that numbers two chips the other way round it is the fan of the processor's."""
    monkeypatch.setenv("FAKE_LOG", str(tmp_path / "calls.log"))
    hwmon, chip = fake_sys / "class/hwmon", "/sys/devices/platform/nct6775.656"
    shutil.copytree(hwmon / "hwmon2", hwmon / "hwmon3", symlinks=True)
    (hwmon / "hwmon3/device").unlink()
    (fake_sys / "devices/platform/it87.2624").mkdir()
    (hwmon / "hwmon3/device").symlink_to("../../../devices/platform/it87.2624")
    two, three = PWM1, PWM1.replace("hwmon2", "hwmon3")
    programs = {
        "hddfancontrol": make_script("hddfancontrol", FAKE_HDDFANCONTROL),
        "hdidle": make_script("hd-idle", "time.sleep(60)"),
    }
    moved: list[dict[str, str]] = []

    async def start(fan: str) -> tuple[Supervisor, str | None, str]:
        """A start of the web UI with this fan in PWM; where it is driven, and on which chip."""
        store = SettingsStore(tmp_path / "config", {"DRIVES": CONFIG["drives"][0], "PWM": fan})
        fans = FanController(PwmWriter(fake_sys), lambda: None, lambda text: None)
        host = Hardware(fake_dev, fake_sys)
        supervisor = Supervisor(store, LogBuffer(echo=False), None, fans, hardware=host, on_pwm_moved=moved.append, **programs)
        await supervisor.start()
        await wait_for(lambda: fans.writer.values or supervisor.missing_pwms)
        assert supervisor.source == "environment" and not (tmp_path / "config/settings.json").exists()
        return supervisor, supervisor.settings.pwms[0].chip, supervisor.settings.pwms[0].path

    for boot in range(3):
        supervisor, *found = await start(f"{two}:200:75")
        assert found == [chip, three if boot else two] and list(supervisor.fans.writer.values) == found[1:]
        await supervisor.stop()
        if boot == 0:
            for old, new in (("hwmon2", "aside"), ("hwmon3", "hwmon2"), ("aside", "hwmon3")):
                (hwmon / old).rename(hwmon / new)
    assert moved == [{two: three}]  # its name went with it, once
    # Other numbers for the same path are those of that fan; and it is the same one after the page's settings are deleted.
    supervisor, *found = await start(f"{two}:180:70")
    assert found == [chip, three] and supervisor.settings.pwms[0].start == 180
    await supervisor.apply(from_dict({**CONFIG, "pwms": [{"path": two, "start": 200, "stop": 75}]}))
    assert supervisor.settings.pwms[0].chip != chip
    await supervisor.reset()
    assert supervisor.source == "environment" and supervisor.settings.pwms[0].path == three
    await supervisor.stop()
    # Its chip is gone: the other one has its first path, and is let alone.
    (hwmon / "hwmon3").rename(tmp_path / "gone")
    supervisor, *found = await start(f"{two}:200:75")
    assert supervisor.missing_pwms and found[0] == chip and supervisor.fans.writer.values == {}
    await supervisor.stop()
    # Another path in the variable is another fan, taken where it is now.
    (tmp_path / "gone").rename(hwmon / "hwmon4")
    supervisor, *found = await start(f"{two.replace('pwm1', 'pwm2')}:200:75")
    assert found == ["/sys/devices/platform/it87.2624", two.replace("pwm1", "pwm2")]
    # The way back to the variables keeps the places too, when no start had them in force yet.
    await supervisor.apply(from_dict({**CONFIG, "interval_s": 30}))
    supervisor.store.places.unlink()
    await supervisor.reset()
    assert supervisor.store.places.exists() and supervisor.source == "environment"
    await supervisor.stop()


async def test_missing_chip_is_looked_for_again(
    tmp_path: Path, fake_sys: Path, fake_dev: Path, make_script: ScriptMaker, monkeypatch: pytest.MonkeyPatch
) -> None:
    """While a fan's chip is missing, the supervisor looks for it every place_period and starts its control when it is back."""
    monkeypatch.setenv("FAKE_LOG", str(tmp_path / "calls.log"))
    store = SettingsStore(tmp_path / "config", {})
    store.save(from_dict(CONFIG))
    logs = LogBuffer(echo=False)
    fans = FanController(PwmWriter(fake_sys), lambda: None, lambda text: None)
    supervisor = Supervisor(
        store,
        logs,
        None,
        fans,
        hddfancontrol=make_script("hddfancontrol", FAKE_HDDFANCONTROL),
        hdidle=make_script("hd-idle", "time.sleep(60)"),
        hardware=Hardware(fake_dev, fake_sys),
        place_period=0.05,
    )
    await supervisor.start()  # records the chip
    await supervisor.stop()
    (fake_sys / "class/hwmon/hwmon2").rename(tmp_path / "gone")
    await supervisor.start()
    assert supervisor.missing_pwms == [PWM1] and not fans.active
    await asyncio.sleep(0.2)
    assert supervisor.missing_pwms == [PWM1]
    (tmp_path / "gone").rename(fake_sys / "class/hwmon/hwmon2")
    await wait_for(lambda: not supervisor.missing_pwms and fans.active)
    await supervisor.stop()
    assert supervisor._place_watch is None or supervisor._place_watch.done()


async def test_a_chip_the_settings_would_refuse_is_not_recorded(
    tmp_path: Path, fake_sys: Path, fake_dev: Path, make_script: ScriptMaker, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A chip whose /sys path from_dict refuses is not saved with its fan: settings.json would not load at the next start."""
    monkeypatch.setenv("FAKE_LOG", str(tmp_path / "calls.log"))
    odd = fake_sys / "devices" / "platform" / "odd chip"
    odd.mkdir()
    link = fake_sys / "class" / "hwmon" / "hwmon2" / "device"
    link.unlink()
    link.symlink_to("../../../devices/platform/odd chip")
    store = SettingsStore(tmp_path / "config", {})
    fans = FanController(PwmWriter(fake_sys), lambda: None, lambda text: None)
    supervisor = Supervisor(
        store,
        LogBuffer(echo=False),
        None,
        fans,
        hddfancontrol=make_script("hddfancontrol", FAKE_HDDFANCONTROL),
        hdidle=make_script("hd-idle", "time.sleep(60)"),
        hardware=Hardware(fake_dev, fake_sys),
    )
    await supervisor.apply(from_dict(CONFIG))
    # The fan is controlled where it is, like one without a device link, and the file saved can be read back.
    assert supervisor.missing_pwms == [] and supervisor.settings.pwms[0].chip is None
    await wait_for(lambda: fans.active and PWM1 in fans.writer.values)
    assert store.load() == (supervisor.settings, "file") and store.error is None
    await supervisor.stop()


async def test_a_chip_from_the_api_is_checked(
    tmp_path: Path, fake_sys: Path, fake_dev: Path, make_script: ScriptMaker, monkeypatch: pytest.MonkeyPatch
) -> None:
    """apply ignores a chip sent with a fan that is not the chip of its PWM file: it can never hide a fan from control."""
    monkeypatch.setenv("FAKE_LOG", str(tmp_path / "calls.log"))
    store = SettingsStore(tmp_path / "config", {})
    fans = FanController(PwmWriter(fake_sys), lambda: None, lambda text: None)
    supervisor = Supervisor(
        store,
        LogBuffer(echo=False),
        None,
        fans,
        hddfancontrol=make_script("hddfancontrol", FAKE_HDDFANCONTROL),
        hdidle=make_script("hd-idle", "time.sleep(60)"),
        hardware=Hardware(fake_dev, fake_sys),
    )
    bogus = {**CONFIG, "pwms": [{"path": PWM1, "start": 200, "stop": 75, "chip": "/sys/devices/platform/it87.552"}]}
    await supervisor.apply(from_dict(bogus))
    assert supervisor.missing_pwms == [] and supervisor.settings.pwms[0].chip == "/sys/devices/platform/nct6775.656"
    await wait_for(lambda: fans.active and PWM1 in fans.writer.values)
    await supervisor.stop()


class _ByHand:
    """The clock of the supervisor, which goes on only when the test says so, however busy the machine is."""

    now = 5000.0

    def monotonic(self) -> float:
        """The time now."""
        return self.now


async def test_manual_ends_without_a_page(
    setup: tuple[Supervisor, Path], fake_sys: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Manual control ends by itself when no page asks for the status any more."""
    supervisor, _ = setup
    clock = _ByHand()
    monkeypatch.setattr(supervisor_module, "time", clock)
    supervisor._manual_watch_period = 0.01
    await supervisor.start()
    supervisor._manual_seen = -1e9  # nobody had the page open for long: the time starts when manual control does
    await supervisor.set_manual(True)
    await asyncio.sleep(0.05)
    supervisor.set_pwm(PWM1, 99)
    # An open page keeps it going, and so does a program that only sets the fans.
    for keep in (supervisor.touch_manual, partial(supervisor.set_pwm, PWM1, 98)):
        for _ in range(3):
            clock.now += 0.9 * supervisor._manual_timeout
            await asyncio.sleep(0.05)
            keep()
        assert supervisor.manual
    # Then manual control ends and fan control takes over again.
    clock.now += 1.1 * supervisor._manual_timeout
    await wait_for(lambda: not supervisor.manual and supervisor.fans.mode == "curve")
    assert any("leaving manual control" in line["text"] for line in supervisor.logs.since(0))
    await supervisor.stop()


async def test_manual_control_when_hddfancontrol_ends(setup: tuple[Supervisor, Path]) -> None:
    """Nobody watches the drives any more: every fan goes to full speed, and the log says why."""
    supervisor, _ = setup
    await supervisor.start()
    await supervisor.set_manual(True)
    supervisor.set_pwm(PWM1, 99)
    supervisor._measuring_lost()
    told = "WARNING: hddfancontrol stopped, so the drives are not watched: every fan goes to full speed (HFC-207)"
    assert [line["text"] for line in supervisor.logs.since(0)].count(told) == 1
    await wait_for(lambda: supervisor.fans.safety and supervisor.fans.writer.values[PWM1] == 255)
    await supervisor.stop()


async def test_manual_watch_waits_for_the_pwm_test(setup: tuple[Supervisor, Path]) -> None:
    """During a PWM test the watch cannot leave manual control; it does once the test is over."""
    supervisor, _ = setup
    supervisor._manual_timeout = 0.1
    supervisor._manual_watch_period = 0.05
    await supervisor.start()
    await supervisor.set_manual(True)
    supervisor.test.running = True
    await asyncio.sleep(0.3)
    assert supervisor.manual
    supervisor.test.running = False
    await wait_for(lambda: not supervisor.manual)
    await supervisor.stop()


async def test_full_speed_while_hddfancontrol_is_down(
    tmp_path: Path, fake_sys: Path, make_script: ScriptMaker, monkeypatch: pytest.MonkeyPatch
) -> None:
    """hddfancontrol ending by itself puts the fans at full speed at once, until it measures again."""
    real = asyncio.sleep

    async def quick(delay: float) -> None:
        await real(0.01)

    monkeypatch.setattr(supervisor_module.asyncio, "sleep", quick)
    from hddfancontrol_webui import fancontrol as fancontrol_module

    monkeypatch.setattr(fancontrol_module.asyncio, "sleep", quick)
    store = SettingsStore(tmp_path / "config", {})
    store.save(from_dict({**CONFIG, "drive_temp_min": 30, "drive_temp_max": 50}))
    logs = LogBuffer(echo=False)

    def measured() -> dict[str, Any]:
        """A sample of now."""
        return {"time": datetime.now(UTC).isoformat(), "temps": {"sda X": 20.0}}

    sample = {"value": measured()}
    fans = FanController(PwmWriter(fake_sys), lambda: sample["value"], lambda text: logs.add("fan-control", text))
    supervisor = Supervisor(store, logs, None, fans, hddfancontrol=make_script("crash", "sys.exit(3)"), hdidle="/bin/true")
    value = fake_sys / "class" / "hwmon" / "hwmon2" / "pwm1"
    await supervisor.start()
    await wait_for(lambda: fans.auto.failsafe and value.read_text().strip() == "255")
    assert any("until it measures again" in line["text"] for line in logs.since(0))
    # A newer sample: control resumes.
    supervisor.hddfancontrol._on_exit = None
    sample["value"] = measured()
    await wait_for(lambda: not fans.auto.failsafe and value.read_text().strip() not in ("", "255"))
    await supervisor.stop()
    assert (fake_sys / "class" / "hwmon" / "hwmon2" / "pwm1_enable").read_text().strip() == "5"


async def test_a_daemon_run_as_another_user_gets_no_terminal(
    make_script: ScriptMaker, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The gateway (user=) reads nothing from the core's stdin and runs in a session of its own.

    Started by hand from a root shell, a gateway taken over could
    otherwise push keystrokes into that terminal (TIOCSTI). The change of
    user needs root: here it is recorded and left out, the rest runs for real.
    """
    import os

    real = supervisor_module.start_program
    changes: list[dict[str, Any]] = []

    async def as_me(*args: Any, **kwargs: Any) -> Any:
        changes.append({key: kwargs.pop(key) for key in ("user", "group", "extra_groups") if key in kwargs})
        return await real(*args, **kwargs)

    monkeypatch.setattr(supervisor_module, "start_program", as_me)
    logs = LogBuffer(echo=False)
    body = (
        "import os\n"
        "print('stdin', os.path.realpath('/proc/self/fd/0'), flush=True)\n"
        "print('session', os.getsid(0) == os.getpid(), flush=True)\n"
        "time.sleep(60)\n"
    )
    daemon = Daemon("gateway", make_script("gateway", body), logs, user=(os.getuid(), os.getgid()))
    daemon.start([])
    await wait_for(lambda: any(line["text"].startswith("session") for line in logs.since(0)))
    await daemon.stop()
    texts = [line["text"] for line in logs.since(0)]
    assert "stdin /dev/null" in texts and "session True" in texts
    assert changes[0] == {"user": os.getuid(), "group": os.getgid(), "extra_groups": []}


async def test_daemon_hook_errors_are_logged(make_script: ScriptMaker, monkeypatch: pytest.MonkeyPatch) -> None:
    """A failing hook is logged and the daemon keeps restarting."""
    real = asyncio.sleep

    async def quick(_: float) -> None:
        await real(0.01)

    monkeypatch.setattr(supervisor_module.asyncio, "sleep", quick)
    logs = LogBuffer(echo=False)

    def broken() -> None:
        raise RuntimeError("hook")

    daemon = Daemon("x", make_script("exits2", "sys.exit(1)"), logs, on_exit=broken)
    daemon.start([])
    await wait_for(lambda: daemon.restarts >= 2)
    await daemon.stop()
    assert any("RuntimeError('hook')" in line["text"] for line in logs.since(0))


async def test_a_daemon_waits_for_no_thread(
    make_script: ScriptMaker, hang_threads: HangThreads, monkeypatch: pytest.MonkeyPatch
) -> None:
    """hddfancontrol starts again, and its end is told to the fan control, also while every shared thread hangs."""
    hang_threads()
    real, told = asyncio.sleep, []

    async def quick(_: float) -> None:
        await real(0.01)

    monkeypatch.setattr(supervisor_module.asyncio, "sleep", quick)
    daemon = Daemon("x", make_script("exits3", "sys.exit(1)"), LogBuffer(echo=False), on_exit=lambda: told.append(True))
    daemon.start([])
    await wait_for(lambda: daemon.restarts >= 2)
    await daemon.stop()
    assert len(told) >= 2


@pytest.mark.parametrize("where", ["save", "curve", "manual", "test"])
async def test_the_stop_does_not_wait_for_a_change_that_hangs(
    setup: tuple[Supervisor, Path], fake_sys: Path, monkeypatch: pytest.MonkeyPatch, hang_threads: HangThreads, where: str
) -> None:
    """A save, a start or a PWM test waits for a /config that does not answer, and the container is stopped: the fans go back.

    When the disk answers at last, what was waiting goes on: it must not take the fans again.
    """
    supervisor, _ = setup
    monkeypatch.setattr(supervisor_module, "RELEASE_WAIT_S", 0.2)
    await supervisor.start()
    await wait_for(lambda: PWM1 in supervisor.fans.writer.values)
    if where == "save":
        answers = hang_threads()
        change = asyncio.create_task(supervisor.apply(from_dict({**CONFIG, "interval_s": 2})))
    else:
        measure = supervisor._start_measuring

        async def hanging(settings: Any) -> None:
            nonlocal answers
            answers = hang_threads()
            await measure(settings)

        answers = threading.Event()
        monkeypatch.setattr(supervisor, "_start_measuring", hanging)
        asked = {"curve": supervisor.restart, "manual": partial(supervisor.set_manual, True)}
        change = asyncio.create_task(asked.get(where, partial(supervisor.start_pwm_test, [PWM1]))())
    await asyncio.sleep(0.3)
    assert supervisor._lock.locked() and not change.done()
    await asyncio.wait_for(supervisor.release_fans(), 3)
    mode = fake_sys / "class/hwmon/hwmon2/pwm1_enable"
    assert read(mode) == "5\n"
    answers.set()
    with pytest.raises(Busy) if where == "test" else contextlib.nullcontext():
        await change
    assert not supervisor.fans.active and supervisor.fans.mode is None and read(mode) == "5\n"
    assert not supervisor.test.running
    await supervisor.stop()
    assert read(mode) == "5\n" and not supervisor.hddfancontrol.active


async def test_pwm_test_starts_again_under_the_lock(setup: tuple[Supervisor, Path], fake_sys: Path) -> None:
    """The end of the test waits for the lock: until then it still runs, and refuses other changes. Its output is given back."""
    supervisor, _ = setup
    await supervisor.start_pwm_test([PWM1])
    async with supervisor._lock:
        await wait_for(lambda: supervisor.test.results.get(PWM1, {}).get("status") == "done")
        await asyncio.sleep(0.2)
        # hddfancontrol only measures meanwhile (for the watch); the fan control waits.
        assert supervisor.test.running and not supervisor.fans.active
        assert read(fake_sys / "class/hwmon/hwmon2/pwm1_enable") == "5\n"
    await wait_for(lambda: not supervisor.test.running and supervisor.fans.active)
    await supervisor.stop()


async def test_set_pwm_while_manual_control_restarts(setup: tuple[Supervisor, Path]) -> None:
    """A value sent while manual control is on but its controller is not running yet is Busy, not a crash."""
    supervisor, _ = setup
    supervisor.manual = True
    with pytest.raises(Busy):
        supervisor.set_pwm(PWM1, 10)
    supervisor.manual = False


async def test_fans_must_be_pwm_outputs_of_the_host(
    tmp_path: Path, fake_sys: Path, fake_dev: Path, make_script: ScriptMaker, monkeypatch: pytest.MonkeyPatch
) -> None:
    """apply refuses a fan that is no PWM output of the host; at start such a fan is not controlled, manual mode too."""
    monkeypatch.setenv("FAKE_LOG", str(tmp_path / "calls.log"))
    store = SettingsStore(tmp_path / "config", {})
    logs = LogBuffer(echo=False)
    fans = FanController(PwmWriter(fake_sys), lambda: None, lambda text: None)
    supervisor = Supervisor(
        store,
        logs,
        None,
        fans,
        hddfancontrol=make_script("hddfancontrol", FAKE_HDDFANCONTROL),
        hdidle=make_script("hd-idle", "time.sleep(60)"),
        hardware=Hardware(fake_dev, fake_sys),
    )
    ghost = "/sys/class/hwmon/hwmon9/pwm1"  # no such chip on this host, and no chip recorded
    doc = {**CONFIG, "pwms": [{"path": PWM1, "start": 200, "stop": 75}, {"path": ghost, "start": 200, "stop": 75}]}
    with pytest.raises(SettingsError) as refused:
        await supervisor.apply(from_dict(doc))
    assert refused.value.problems == [{"field": "pwms.1.path", "code": "unknown_pwm", "params": {}}]
    assert not store.path.exists()
    # The same document already saved (an older version, or written by hand): kept, but that fan is not controlled.
    store.save(from_dict(doc))
    supervisor.settings, supervisor.source = store.load()
    await supervisor.start()
    # The other fan is still controlled, and the drives watched.
    assert supervisor.missing_pwms == [ghost] and supervisor.hddfancontrol.active
    await wait_for(lambda: PWM1 in supervisor.fans.writer.values)
    assert ghost not in supervisor.fans.writer.values
    # Manual control never writes it either, not even at full speed for safety.
    await supervisor.set_manual(True)
    supervisor.fans._full_speed([p.path for p in supervisor.fans._settings.pwms])
    assert (
        PWM1 in supervisor.fans.writer.values
        and ghost not in supervisor.fans.writer.values
        and not (fake_sys / "class/hwmon/hwmon9").exists()
    )
    await supervisor.stop()


async def test_the_chip_of_a_fan_is_recorded_only_from_its_file(
    tmp_path: Path, fake_sys: Path, fake_dev: Path, make_script: ScriptMaker, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A fan that is no file does not become a fan of the chip that has its folder: apply refuses it like any unknown one.

    The chip is read from the hwmon folder of the path. For a path that is
    no PWM output, the folder may be any chip's (the hwmon numbers changed
    at a boot): that chip was recorded as the fan's, which let apply save
    it as a fan whose chip is merely gone.
    """
    monkeypatch.setenv("FAKE_LOG", str(tmp_path / "calls.log"))
    store = SettingsStore(tmp_path / "config", {})
    fans = FanController(PwmWriter(fake_sys), lambda: None, lambda text: None)
    supervisor = Supervisor(
        store,
        LogBuffer(echo=False),
        None,
        fans,
        hddfancontrol=make_script("hddfancontrol", FAKE_HDDFANCONTROL),
        hdidle=make_script("hd-idle", "time.sleep(60)"),
        hardware=Hardware(fake_dev, fake_sys),
    )
    ghost = "/sys/class/hwmon/hwmon2/pwm9"  # the folder of a real chip, which has no such output
    doc = {**CONFIG, "pwms": [{"path": PWM1, "start": 200, "stop": 75}, {"path": ghost, "start": 200, "stop": 75}]}
    with pytest.raises(SettingsError) as refused:
        await supervisor.apply(from_dict(doc))
    assert refused.value.problems == [{"field": "pwms.1.path", "code": "unknown_pwm", "params": {}}]
    assert not store.path.exists()
    # Already in a saved file: not controlled, and still without a chip, in the file too.
    store.save(from_dict(doc))
    supervisor.settings, supervisor.source = store.load()
    try:
        await supervisor.start()
        assert supervisor.missing_pwms == [ghost] and supervisor.settings.pwms[1] == Pwm(ghost, 200, 75)
        assert store.load()[0].pwms[1].chip is None
        await wait_for(lambda: PWM1 in fans.writer.values)
        assert ghost not in fans.writer.values
        # Once the output is there, it is a fan of that chip like any other.
        (fake_sys / "class/hwmon/hwmon2/pwm9").write_text("128\n")
        assert await supervisor.recheck_fans()
        assert supervisor.missing_pwms == [] and supervisor.settings.pwms[1].chip == "/sys/devices/platform/nct6775.656"
        await wait_for(lambda: ghost in fans.writer.values)
    finally:
        await supervisor.stop()


async def test_a_save_keeps_a_fan_whose_chip_is_missing(
    tmp_path: Path, fake_sys: Path, fake_dev: Path, make_script: ScriptMaker, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Settings can be saved while the chip of a fan is missing: the fan keeps its chip, and stays missing until it is back.

    The page lists such a fan as not found, still chosen. Taken for a fan
    the host does not know, it made every save fail until it was taken
    out, with its values, or its module was loaded.
    """
    monkeypatch.setenv("FAKE_LOG", str(tmp_path / "calls.log"))
    add_chip(fake_sys, 5, "it87.2624", name="it8688", pwm1="100", pwm1_enable="2")
    other = "/sys/class/hwmon/hwmon5/pwm1"
    chip = "/sys/devices/platform/nct6775.656"

    def doc(**extra: Any) -> dict[str, Any]:
        """What the page sends: the fans by their path, without a chip."""
        return {
            **CONFIG,
            "pwms": [{"path": PWM1, "start": 200, "stop": 75}, {"path": other, "start": 180, "stop": 60}],
            **extra,
        }

    store = SettingsStore(tmp_path / "config", {})
    store.save(from_dict(doc()))
    fans = FanController(PwmWriter(fake_sys), lambda: None, lambda text: None)
    supervisor = Supervisor(
        store,
        LogBuffer(echo=False),
        None,
        fans,
        hddfancontrol=make_script("hddfancontrol", FAKE_HDDFANCONTROL),
        hdidle=make_script("hd-idle", "time.sleep(60)"),
        hardware=Hardware(fake_dev, fake_sys),
    )
    try:
        await supervisor.start()  # records the chips
        await supervisor.stop()
        (fake_sys / "class/hwmon/hwmon2").rename(tmp_path / "gone")  # its module is not loaded at this boot
        await supervisor.start()
        assert supervisor.missing_pwms == [PWM1]
        # Another interval, and other values for the missing fan too.
        changed = doc(interval_s=2)
        changed["pwms"][0].update(start=210, stop=80)
        await supervisor.apply(from_dict(changed))
        assert supervisor.missing_pwms == [PWM1] and supervisor.settings.interval_s == 2
        assert supervisor.settings.pwms[0] == Pwm(PWM1, 210, 80, chip)
        assert store.load() == (supervisor.settings, "file")
        await wait_for(lambda: other in fans.writer.values)
        assert PWM1 not in fans.writer.values
        # The chip is still the host's to say, not the client's.
        changed["pwms"][0]["chip"] = "/sys/devices/platform/it87.552"
        await supervisor.apply(from_dict(changed))
        assert supervisor.missing_pwms == [PWM1] and supervisor.settings.pwms[0].chip == chip
        # A fan the host never had is refused as before, next to the missing one.
        ghost = {"path": "/sys/class/hwmon/hwmon9/pwm1", "start": 200, "stop": 75}
        with pytest.raises(SettingsError) as refused:
            await supervisor.apply(from_dict({**changed, "pwms": [*changed["pwms"], ghost]}))
        assert refused.value.problems == [{"field": "pwms.2.path", "code": "unknown_pwm", "params": {}}]
        # The module is loaded: the fan is controlled again, with the values saved meanwhile.
        (tmp_path / "gone").rename(fake_sys / "class/hwmon/hwmon2")
        assert await supervisor.recheck_fans()
        assert supervisor.missing_pwms == [] and supervisor.settings.pwms[0] == Pwm(PWM1, 210, 80, chip)
        await wait_for(lambda: PWM1 in fans.writer.values)
    finally:
        await supervisor.stop()


async def test_release_fans_gives_them_back_before_anything_else(
    tmp_path: Path, fake_sys: Path, make_script: ScriptMaker, monkeypatch: pytest.MonkeyPatch
) -> None:
    """At SIGTERM the fans go back to the chip first, even while a daemon is slow to stop; nothing starts them again."""
    monkeypatch.setenv("FAKE_LOG", str(tmp_path / "calls.log"))
    store = SettingsStore(tmp_path / "config", {})
    store.save(from_dict(CONFIG))
    logs = LogBuffer(echo=False)
    fans = FanController(PwmWriter(fake_sys), lambda: None, lambda text: None)
    # hd-idle ignores SIGTERM: its stop takes the whole STOP_TIMEOUT.
    stubborn = make_script("hd-idle", "import signal; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(60)")
    supervisor = Supervisor(
        store, logs, None, fans, hddfancontrol=make_script("hddfancontrol", FAKE_HDDFANCONTROL), hdidle=stubborn
    )
    supervisor.settings = from_dict({**CONFIG, "spin_down_time_s": 600})
    await supervisor.start()
    await supervisor.set_manual(True)
    supervisor.set_pwm(PWM1, 40)
    assert read(fake_sys / "class/hwmon/hwmon2/pwm1_enable") == "1\n"
    monkeypatch.setattr(supervisor_module, "STOP_TIMEOUT", 30.0)
    await asyncio.wait_for(supervisor.release_fans(), 2)  # never waits for the daemons
    assert read(fake_sys / "class/hwmon/hwmon2/pwm1_enable") == "5\n"  # the chip drives it again
    assert logs.since(0)[-1]["text"] == "Stopping: the fans are given back"
    with pytest.raises(Busy):
        await supervisor.set_manual(False)
    with pytest.raises(Busy):
        await supervisor.apply(from_dict(CONFIG))
    monkeypatch.setattr(supervisor_module, "STOP_TIMEOUT", 0.2)
    await supervisor.stop()
    assert read(fake_sys / "class/hwmon/hwmon2/pwm1_enable") == "5\n"


async def test_release_fans_during_a_pwm_test_starts_nothing(
    setup: tuple[Supervisor, Path], fake_sys: Path, make_script: ScriptMaker
) -> None:
    """A PWM test running at SIGTERM is cancelled, its outputs given back, and the control is not started again."""
    supervisor, _calls = setup
    supervisor.hddfancontrol.binary = make_script("hddfancontrol", "time.sleep(60)")
    await supervisor.start()
    await supervisor.start_pwm_test([PWM1])
    await wait_for(lambda: supervisor.test.current == PWM1 and PWM1 in supervisor.fans.writer._saved)
    await supervisor.release_fans()
    assert not supervisor.test.running and supervisor.mode != "running"
    assert not supervisor.hddfancontrol.active and not supervisor.fans.active
    assert read(fake_sys / "class/hwmon/hwmon2/pwm1_enable") == "5\n"
    await supervisor.stop()


async def test_apply_refuses_a_drive_path_that_is_no_block_device(
    tmp_path: Path, fake_sys: Path, fake_dev: Path, make_script: ScriptMaker, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A drive name that leads to something other than a block device is refused; one that leads nowhere is kept."""
    from hddfancontrol_webui import hardware as hardware_module

    monkeypatch.setattr(hardware_module, "_IS_DRIVE_NODE", __import__("stat").S_ISBLK)  # the real check
    store = SettingsStore(tmp_path / "config", {})
    fans = FanController(PwmWriter(fake_sys), lambda: None, lambda text: None)
    supervisor = Supervisor(
        store,
        LogBuffer(echo=False),
        None,
        fans,
        hddfancontrol=make_script("hddfancontrol", "time.sleep(60)"),
        hdidle=make_script("hd-idle", "time.sleep(60)"),
        hardware=Hardware(fake_dev, fake_sys),
    )
    (fake_dev / "disk/by-id/ata-EVIL").symlink_to("/dev/null")  # a character device
    doc = {"drives": ["/dev/disk/by-id/ata-EVIL", "/dev/sdz"], "monitor_drives": ["/dev/sda"], "pwms": []}
    with pytest.raises(SettingsError) as refused:
        await supervisor.apply(from_dict(doc))
    assert [p["field"] for p in refused.value.problems] == ["drives.0", "monitor_drives.0"]  # /dev/sda: a plain file here
    assert {p["code"] for p in refused.value.problems} == {"not_block_device"}
    await supervisor.stop()


SLOW_PWM_TEST = """
if "pwm-test" in sys.argv:
    print("INFO Testing fan, this may take a long time", flush=True)
    time.sleep(60)
print("running", flush=True)
time.sleep(60)
"""


def watched_supervisor(tmp_path: Path, fake_sys: Path, make_script: ScriptMaker, latest: Any) -> Supervisor:
    """A supervisor whose fan controller reads the temperatures from latest()."""
    store = SettingsStore(tmp_path / "config", {})
    store.save(from_dict({**CONFIG, "drives": ["/dev/sda"], "drive_temp_max": 50, "target_temp": 40}))
    logs = LogBuffer(echo=False)
    fans = FanController(PwmWriter(fake_sys), latest, lambda text: None, lambda: {"/dev/sda": "sda"})
    return Supervisor(
        store,
        logs,
        None,
        fans,
        hddfancontrol=make_script("hddfancontrol", SLOW_PWM_TEST),
        hdidle=make_script("hd-idle", "time.sleep(60)"),
    )


async def test_pwm_test_watch_counts_the_sensors_that_are_measured(
    tmp_path: Path, fake_sys: Path, fake_dev: Path, make_script: ScriptMaker
) -> None:
    """With an extra sensor missing, the last measure of a sample is a drive for the watch of the PWM test too."""
    sample: dict[str, Any] = {"time": datetime.now(UTC).isoformat(), "temps": {"sdb": 30.0, "sda": 65.0}}
    ghost = "/sys/class/hwmon/hwmon9/temp1_input"
    doc = {**CONFIG, "drives": ["/dev/sda"], "drive_temp_max": 50, "target_temp": 40}
    store = SettingsStore(tmp_path / "config", {})
    store.save(from_dict({**doc, "hwmons": [{"path": ghost, "temp_min": 40, "temp_max": 80}]}))
    fans = FanController(PwmWriter(fake_sys), lambda: sample, lambda text: None, lambda: {"/dev/sda": "sda"})
    supervisor = Supervisor(
        store,
        LogBuffer(echo=False),
        None,
        fans,
        hddfancontrol=make_script("hddfancontrol", SLOW_PWM_TEST),
        hdidle=make_script("hd-idle", "time.sleep(60)"),
        hardware=Hardware(fake_dev, fake_sys),
    )
    await supervisor.start()
    assert supervisor.missing_hwmons == [ghost]
    await supervisor.start_pwm_test([PWM1])
    # Counted on the settings, sda at its ceiling would be taken for the sensor, and the test would go on.
    await wait_for(lambda: not supervisor.test.running, 4)
    assert supervisor.test.stopped_by == "hot"
    await supervisor.stop()


@pytest.mark.parametrize(("name", "warm", "hot"), [("sda", 64.0, 65.0), ("nvme0n1", 79.0, 80.0)])
async def test_pwm_test_stops_only_at_the_ceiling_of_a_drive(
    tmp_path: Path, fake_sys: Path, make_script: ScriptMaker, name: str, warm: float, hot: float
) -> None:
    """Over the maximum of the settings it goes on: with warm drives, for want of a fan control, no fan could be measured.

    At the ceiling the outputs go back and the control starts again.
    """
    sample: dict[str, Any] = {"time": datetime.now(UTC).isoformat(), "temps": {name: warm}}
    supervisor = watched_supervisor(tmp_path, fake_sys, make_script, lambda: sample)
    own = {"/dev/sda": {"max": 45}}
    supervisor.settings = replace(supervisor.settings, interval_s=1, drive_limits=own)  # 50 for the others
    await supervisor.start()
    await supervisor.start_pwm_test([PWM1])
    assert supervisor.hddfancontrol.active  # still measuring, for the watch
    await asyncio.sleep(2.5)
    assert supervisor.test.running and supervisor.settings.drive_limits == own
    sample = {"time": datetime.now(UTC).isoformat(), "temps": {name: hot}}
    await wait_for(lambda: not supervisor.test.running)
    assert supervisor.test.stopped_by == "hot" and supervisor.test.results[PWM1]["status"] == "cancelled"
    assert any("PWM test stops" in line["text"] for line in supervisor.logs.since(0))
    await wait_for(lambda: supervisor.fans.active)
    await supervisor.stop()


async def test_pwm_test_of_a_first_setup_is_watched(tmp_path: Path, fake_sys: Path, make_script: ScriptMaker) -> None:
    """The settings have no drive yet: those that the guided setup names are measured and watched, and only during its test."""
    sample: dict[str, Any] = {"time": datetime.now(UTC).isoformat(), "temps": {"sda": 40.0}}
    supervisor = watched_supervisor(tmp_path, fake_sys, make_script, lambda: sample)
    supervisor.settings = replace(supervisor.settings, drives=(), interval_s=1)
    await supervisor.start()
    assert not supervisor.hddfancontrol.active
    await supervisor.start_pwm_test([PWM1], ["/dev/sda"])
    args = supervisor.hddfancontrol.args
    assert supervisor.hddfancontrol.active and args[args.index("--drives") + 1] == "/dev/sda"
    await asyncio.sleep(1.2)
    assert supervisor.test.running and supervisor.settings.drives == ()
    sample = {"time": datetime.now(UTC).isoformat(), "temps": {"sda": 65.0}}
    await wait_for(lambda: not supervisor.test.running, 4)
    assert supervisor.test.stopped_by == "hot"
    assert not supervisor.hddfancontrol.active and supervisor.settings.drives == ()
    # The next one names none: nobody watches, and the log says so.
    await supervisor.start_pwm_test([PWM1])
    await wait_for(lambda: any("not watched during the test" in line["text"] for line in supervisor.logs.since(0)))
    assert not supervisor.hddfancontrol.active and supervisor.test.running
    await supervisor.stop()


async def test_the_drives_are_measured_often_while_the_fans_do_not_follow_them(
    tmp_path: Path, fake_sys: Path, make_script: ScriptMaker, monkeypatch: pytest.MonkeyPatch
) -> None:
    """By hand and during a PWM test an interval of a quarter of an hour is too long: a test is over before its first look."""
    sample: dict[str, Any] = {"time": datetime.now(UTC).isoformat(), "temps": {"sda": 40.0}}
    supervisor = watched_supervisor(tmp_path, fake_sys, make_script, lambda: sample)
    supervisor.settings = replace(supervisor.settings, interval_s=900)

    def measured_every() -> str:
        args = supervisor.hddfancontrol.args
        return args[args.index("--interval") + 1]

    await supervisor.start()
    assert measured_every() == "900s"
    await supervisor.set_manual(True)
    assert measured_every() == "60s" and supervisor.fans._settings.interval_s == 60
    await supervisor.set_manual(False)
    assert measured_every() == "900s" and supervisor.settings.interval_s == 900
    monkeypatch.setattr(supervisor_module, "WATCH_INTERVAL_S", 1)
    await supervisor.start_pwm_test([PWM1])
    assert measured_every() == "1s"
    sample = {"time": datetime.now(UTC).isoformat(), "temps": {"sda": 65.0}}
    await wait_for(lambda: not supervisor.test.running, 4)
    assert supervisor.test.stopped_by == "hot"
    await supervisor.stop()


async def test_pwm_test_waits_for_a_slow_measure(
    tmp_path: Path, fake_sys: Path, make_script: ScriptMaker, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Old temperatures stop the test only after three intervals, and never before PWM_TEST_STALE_MIN_S."""
    supervisor = watched_supervisor(tmp_path, fake_sys, make_script, lambda: None)
    supervisor.settings = replace(supervisor.settings, interval_s=0.01)
    patience: list[float] = []

    def watch(settings: Any, temps: Any, started: float, stale_after: float) -> Any:
        patience.append(stale_after)
        raise RuntimeError("enough")  # which ends the watch, and the test

    monkeypatch.setattr(supervisor.fans, "watch_drives", watch)
    for least in (120.0, 0.001):
        monkeypatch.setattr(supervisor_module, "PWM_TEST_STALE_MIN_S", least)
        test = asyncio.create_task(asyncio.sleep(10))
        await supervisor._watch_test(test, lambda _: None)
        with pytest.raises(asyncio.CancelledError):
            await test
    assert patience == [120.0, pytest.approx(0.03)]


async def test_pwm_test_stops_when_the_temperatures_stop(
    tmp_path: Path, fake_sys: Path, make_script: ScriptMaker, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No sample newer than the stale limit during the test cancels it too."""
    old = {"time": (datetime.now(UTC) - timedelta(hours=1)).isoformat(), "temps": {"sda": 40.0}}
    supervisor = watched_supervisor(tmp_path, fake_sys, make_script, lambda: old)
    monkeypatch.setattr(supervisor_module, "PWM_TEST_STALE_MIN_S", 0.0)  # stale after 3 intervals (3 s)
    await supervisor.start_pwm_test([PWM1])
    await wait_for(lambda: not supervisor.test.running, 6)
    assert supervisor.test.stopped_by == "stale"
    told = "WARNING: no recent drive temperature: the PWM test stops, the fans go back to their control (HFC-226)"
    assert told in [line["text"] for line in supervisor.logs.since(0)]
    await supervisor.stop()


async def test_each_output_has_a_time_limit(
    setup: tuple[Supervisor, Path], make_script: ScriptMaker, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A test of one output that never ends is stopped at PWM_TEST_MAX_S and counted as failed."""
    supervisor, _ = setup
    supervisor.hddfancontrol.binary = make_script("hddfancontrol", SLOW_PWM_TEST)
    monkeypatch.setattr(supervisor_module, "PWM_TEST_MAX_S", 0.5)
    await supervisor.start_pwm_test([PWM1])
    await wait_for(lambda: not supervisor.test.running, 4)
    assert supervisor.test.results[PWM1] == {"status": "failed", "error": "timeout", "reason": "timeout"}
    told = f"The test of {PWM1} took longer than {0.5 / 60:g} minutes: stopped (HFC-224)"
    assert told in [line["text"] for line in supervisor.logs.since(0)]
    await supervisor.stop()


async def test_a_pwm_test_without_hddfancontrol(setup: tuple[Supervisor, Path], tmp_path: Path) -> None:
    """The program is not there: each fan has its reason, the log too, and the fans go back to their control."""
    supervisor, _ = setup
    supervisor.hddfancontrol.binary = str(tmp_path / "none")
    await supervisor.start_pwm_test([PWM1, PWM2])
    await wait_for(lambda: not supervisor.test.running)
    for path in (PWM1, PWM2):
        assert supervisor.test.results[path]["status"] == "failed" and "none" in supervisor.test.results[path]["error"]
    lines = [line["text"] for line in supervisor.logs.since(0) if line["source"] == "pwm-test"]
    assert sum(text.startswith(f"Cannot start {tmp_path / 'none'} (HFC-109): ") for text in lines) == 2
    await supervisor.stop()


async def test_pwm_test_ends_when_its_watch_fails(
    tmp_path: Path, fake_sys: Path, make_script: ScriptMaker, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An unexpected error of the watch stops the test, and the outputs are still given back.

    The test must never stay running: every change would answer Busy and the
    output would stay in manual mode at the last value of pwm-test.
    """
    sample: dict[str, Any] = {"time": datetime.now(UTC).isoformat(), "temps": {"sda": 40.0}}
    supervisor = watched_supervisor(tmp_path, fake_sys, make_script, lambda: sample)
    monkeypatch.setattr(supervisor_module, "PWM_TEST_MAX_S", 3.0)

    def broken(*args: Any) -> Any:
        raise RuntimeError("watch broken")

    restored: list[bool] = []
    restore = supervisor.fans.writer.restore

    def counted() -> None:
        restored.append(True)
        restore()

    monkeypatch.setattr(supervisor.fans, "watch_drives", broken)
    monkeypatch.setattr(supervisor.fans.writer, "restore", counted)
    await supervisor.start_pwm_test([PWM1])
    await wait_for(lambda: not supervisor.test.running, 6)
    assert supervisor.test.stopped_by == "error"
    assert supervisor.test.results[PWM1]["status"] == "cancelled"
    assert restored
    assert any("watch broken" in line["text"] for line in supervisor.logs.since(0))
    await supervisor.restart()  # not Busy
    await supervisor.stop()


async def test_a_full_config_never_stops_the_start(
    tmp_path: Path, fake_sys: Path, fake_dev: Path, make_script: ScriptMaker, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The hwmon number changed and /config cannot be written: the fans are controlled anyway.

    Saving the corrected path and moving the label are extras of the start
    (the next start finds the chip again); an apply still saves the
    settings, but a label that cannot follow never makes it fail.
    """
    # The fan was recorded with its chip at an earlier start, under hwmon2; after a reboot the chip is hwmon7.
    store = SettingsStore(tmp_path / "config", {})
    settings = from_dict(CONFIG)
    chip = Hardware(fake_dev, fake_sys).chip_of(PWM1)
    store.save(replace(settings, pwms=(replace(settings.pwms[0], chip=chip),)))
    (fake_sys / "class/hwmon/hwmon2").rename(fake_sys / "class/hwmon/hwmon7")
    moved_to = "/sys/class/hwmon/hwmon7/pwm1"

    def full(*args: Any) -> None:
        raise OSError(28, "No space left on device")

    logs = LogBuffer(echo=False)
    supervisor = Supervisor(
        store,
        logs,
        None,
        FanController(PwmWriter(fake_sys), lambda: None, lambda text: None),
        hddfancontrol=make_script("hddfancontrol", FAKE_HDDFANCONTROL),
        hdidle=make_script("hd-idle", "time.sleep(60)"),
        hardware=Hardware(fake_dev, fake_sys),
        on_pwm_moved=full,
    )
    with monkeypatch.context() as patch:
        patch.setattr(store, "save", full)
        await supervisor.start()
    assert supervisor.settings.pwms[0].path == moved_to
    assert supervisor.hddfancontrol.active and supervisor.fans.active
    texts = [line["text"] for line in logs.since(0)]
    assert any(text.startswith("ERROR") and "label" in text for text in texts)
    assert any(text.startswith("ERROR") and "settings" in text for text in texts)
    await supervisor.apply(supervisor.settings)  # the label still cannot follow: the apply goes on
    assert supervisor.fans.active
    await supervisor.stop()


def add_chip(fake_sys: Path, number: int, device: str, **files: str) -> None:
    """Add a hwmon chip with these files to the fake /sys, under this hwmon number and this platform device."""
    folder = fake_sys / "class" / "hwmon" / f"hwmon{number}"
    folder.mkdir()
    for name, value in files.items():
        (folder / name).write_text(value + "\n")
    (fake_sys / "devices" / "platform" / device).mkdir(exist_ok=True)
    (folder / "device").symlink_to(f"../../../devices/platform/{device}")


def sensor_supervisor(
    tmp_path: Path, fake_sys: Path, fake_dev: Path, make_script: ScriptMaker, hwmons: list[dict[str, Any]], **kwargs: Any
) -> tuple[Supervisor, FanController, SettingsStore]:
    """A supervisor whose saved settings have these extra sensors; hddfancontrol records its arguments in FAKE_LOG."""
    store = SettingsStore(tmp_path / "config", {})
    store.save(from_dict({**CONFIG, "hwmons": hwmons}))
    fans = FanController(PwmWriter(fake_sys), lambda: None, lambda text: None)
    supervisor = Supervisor(
        store,
        LogBuffer(echo=False),
        None,
        fans,
        hddfancontrol=make_script("hddfancontrol", FAKE_HDDFANCONTROL),
        hdidle=make_script("hd-idle", "time.sleep(60)"),
        hardware=Hardware(fake_dev, fake_sys),
        **kwargs,
    )
    return supervisor, fans, store


SENSOR = "/sys/class/hwmon/hwmon5/temp1_input"
SENSOR_CHIP = "/sys/devices/platform/it87.2624"
# The acpitz of the fake /sys: its hwmon folder has no device link, so there is no chip to follow it by.
PLAIN_SENSOR = "/sys/class/hwmon/hwmon10/temp1_input"


async def test_an_extra_sensor_follows_its_chip(
    tmp_path: Path, fake_sys: Path, fake_dev: Path, make_script: ScriptMaker, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A sensor is saved with its chip and found again when the hwmon numbers changed at a boot.

    Its old path is then the input of another chip: read with the range of
    the sensor, it would drive the fans by the wrong temperature.
    """
    calls = tmp_path / "calls.log"
    monkeypatch.setenv("FAKE_LOG", str(calls))
    add_chip(fake_sys, 5, "it87.2624", name="it8688", temp1_input="45000")
    chosen = [{"path": SENSOR, "temp_min": 40, "temp_max": 80}, {"path": PLAIN_SENSOR}]
    supervisor, fans, store = sensor_supervisor(tmp_path, fake_sys, fake_dev, make_script, chosen)
    await supervisor.start()
    assert supervisor.settings.hwmons == (Hwmon(SENSOR, 40, 80, SENSOR_CHIP), Hwmon(PLAIN_SENSOR))
    assert supervisor.missing_hwmons == [] and supervisor.sensors == supervisor.settings.hwmons
    # Saved with the chip, in a file that loads again.
    assert store.load() == (supervisor.settings, "file") and store.error is None
    await wait_for(lambda: f"--hwmons {SENSOR}:40:80 --hwmons {PLAIN_SENSOR}:0:120 " in read(calls))
    assert not fans._sensor_lost
    await supervisor.stop()
    # The next boot: the chip is hwmon7, and the processor took hwmon5.
    hwmon = fake_sys / "class" / "hwmon"
    (hwmon / "hwmon5").rename(hwmon / "hwmon7")
    add_chip(fake_sys, 5, "k10temp.0", name="k10temp", temp1_input="71000")
    calls.write_text("")
    again, fans, store = sensor_supervisor(tmp_path, fake_sys, fake_dev, make_script, [])
    store.save(supervisor.settings)
    again.settings, again.source = store.load()
    await again.start()
    moved = "/sys/class/hwmon/hwmon7/temp1_input"
    assert again.settings.hwmons == (Hwmon(moved, 40, 80, SENSOR_CHIP), Hwmon(PLAIN_SENSOR))
    assert again.missing_hwmons == [] and store.load()[0] == again.settings
    await wait_for(lambda: f"--hwmons {moved}:40:80 --hwmons {PLAIN_SENSOR}:0:120 " in read(calls))
    assert SENSOR not in read(calls) and not fans._sensor_lost
    assert any(f"{SENSOR} is now {moved}" in entry["text"] for entry in again.logs.since(0))
    await again.stop()


async def test_a_chip_that_moves_is_found_though_nothing_fails(
    tmp_path: Path, fake_sys: Path, fake_dev: Path, make_script: ScriptMaker, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The hwmon numbers change while the web UI runs: the look finds the fans and the sensors where they are now.

    In manual control nobody writes to a fan until a slider moves or a drive
    is hot, and hddfancontrol goes on reading the path of a sensor, which may
    be another chip's by then.
    """
    calls, hwmon = tmp_path / "calls.log", fake_sys / "class" / "hwmon"
    monkeypatch.setenv("FAKE_LOG", str(calls))
    add_chip(fake_sys, 5, "it87.2624", name="it8688", temp1_input="45000")
    chosen = [{"path": SENSOR, "temp_min": 40, "temp_max": 80}]
    supervisor, fans, _ = sensor_supervisor(tmp_path, fake_sys, fake_dev, make_script, chosen, place_period=0.05)
    await supervisor.start()
    await supervisor.set_manual(True)
    await wait_for(lambda: supervisor.hddfancontrol.state == "running")
    assert not supervisor._astray and not fans.writer.values
    (hwmon / "hwmon2").rename(hwmon / "hwmon8")
    await wait_for(lambda: supervisor.settings.pwms[0].path == "/sys/class/hwmon/hwmon8/pwm1")
    (hwmon / "hwmon5").rename(hwmon / "hwmon9")
    add_chip(fake_sys, 5, "k10temp.0", name="k10temp", temp1_input="71000")
    await wait_for(lambda: "--hwmons /sys/class/hwmon/hwmon9/temp1_input:40:80" in read(calls))
    assert supervisor.manual and not any("Exited" in entry["text"] for entry in supervisor.logs.since(0))
    await wait_for(lambda: not supervisor._astray)
    await supervisor.stop()


async def test_a_missing_sensor_is_not_measured(
    tmp_path: Path, fake_sys: Path, fake_dev: Path, make_script: ScriptMaker, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A sensor whose chip is gone is left out of every start of hddfancontrol, and found again when the chip is back.

    hddfancontrol exits when it cannot read an input: with it on the command
    line no drive would be measured either. The sensor had a range, so the
    fans are asked for full speed meanwhile.
    """
    calls = tmp_path / "calls.log"
    monkeypatch.setenv("FAKE_LOG", str(calls))
    monkeypatch.setenv("FAKE_SYS", str(fake_sys))
    add_chip(fake_sys, 5, "it87.2624", name="it8688", temp1_input="45000")
    chosen = [{"path": SENSOR, "temp_min": 40, "temp_max": 80}, {"path": PLAIN_SENSOR}]
    supervisor, fans, store = sensor_supervisor(tmp_path, fake_sys, fake_dev, make_script, chosen, place_period=0.05)
    await supervisor.start()
    await wait_for(lambda: SENSOR in read(calls))
    hwmon = fake_sys / "class" / "hwmon"
    (hwmon / "hwmon5").rename(tmp_path / "gone")
    for restart in (supervisor.start, partial(supervisor.set_manual, True), partial(supervisor.start_pwm_test, [PWM1])):
        calls.write_text("")
        await restart()
        await wait_for(lambda: "--hwmons" in read(calls))
        assert SENSOR not in read(calls) and f"--hwmons {PLAIN_SENSOR}:0:120 " in read(calls)
        # The settings keep it, with its chip; what reads the samples counts one sensor.
        assert supervisor.settings.hwmons[0] == Hwmon(SENSOR, 40, 80, SENSOR_CHIP)
        assert supervisor.missing_hwmons == [SENSOR] == supervisor.status()["missing_hwmons"]
        assert supervisor.sensors == (Hwmon(PLAIN_SENSOR),)
    await wait_for(lambda: not supervisor.test.running)
    await supervisor.set_manual(False)
    await wait_for(lambda: fans.active and fans.mode == "curve")
    assert fans._sensor_lost and len(fans._settings.hwmons) == 1
    assert any(SENSOR in entry["text"] and entry["text"].startswith("ERROR") for entry in supervisor.logs.since(0))
    # The module of the chip is loaded late, under another number: the watch finds it.
    calls.write_text("")
    (tmp_path / "gone").rename(hwmon / "hwmon6")
    back = "/sys/class/hwmon/hwmon6/temp1_input"
    await wait_for(lambda: not supervisor.missing_hwmons)
    assert supervisor.settings.hwmons == (Hwmon(back, 40, 80, SENSOR_CHIP), Hwmon(PLAIN_SENSOR))
    await wait_for(lambda: f"--hwmons {back}:40:80 --hwmons {PLAIN_SENSOR}:0:120 " in read(calls))
    await wait_for(lambda: fans.active)
    assert not fans._sensor_lost and store.load()[0] == supervisor.settings
    told = [entry["text"] for entry in supervisor.logs.since(0) if "extra sensors are" in entry["text"]]
    assert told[-1] == f"These extra sensors are back, they are measured again: {back}"
    assert len(told) > 1 and not any(PLAIN_SENSOR in line for line in told)  # the other one never went away
    await supervisor.stop()


@pytest.mark.parametrize("restore", [True, False])
async def test_the_stop_goes_by_the_settings_just_saved(
    tmp_path: Path, fake_sys: Path, fake_dev: Path, make_script: ScriptMaker, monkeypatch: pytest.MonkeyPatch, restore: bool
) -> None:
    """restore_fan_settings is changed, and the stop comes while the daemons of before are still ending: the new value counts.

    The fan controller went by the settings it had been started with, and the
    log said the opposite of what it did.
    """
    monkeypatch.setattr(supervisor_module, "RELEASE_WAIT_S", 0.05)
    supervisor, fans, _store = sensor_supervisor(tmp_path, fake_sys, fake_dev, make_script, [])
    await supervisor.apply(from_dict({**CONFIG, "restore_fan_settings": not restore}))
    hwmon = fake_sys / "class/hwmon/hwmon2"
    await wait_for(lambda: read(hwmon / "pwm1") == "255\n" and fans.active)
    ended, stop = asyncio.Event(), supervisor.hdidle.stop

    async def slow_stop() -> None:
        await ended.wait()
        await stop()

    monkeypatch.setattr(supervisor.hdidle, "stop", slow_stop)
    save = asyncio.create_task(supervisor.apply(from_dict({**CONFIG, "restore_fan_settings": restore})))
    await wait_for(lambda: supervisor.settings.restore_fan_settings is restore)
    await supervisor.release_fans()
    assert read(hwmon / "pwm1_enable") == ("5\n" if restore else "1\n") and (restore or read(hwmon / "pwm1") == "255\n")
    assert supervisor.logs.since(0)[-1]["text"].endswith("given back" if restore else "left at full speed")
    ended.set()
    await save
    await supervisor.stop()
    assert read(hwmon / "pwm1_enable") == ("5\n" if restore else "1\n")


async def test_a_drive_that_is_gone_is_not_measured(
    tmp_path: Path, fake_sys: Path, fake_dev: Path, make_script: ScriptMaker, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A drive that died is left out of every start of hddfancontrol, which would measure no drive at all, until it is back.

    What it would ask of the fans is unknown, so they are at full speed
    meanwhile, as they were. With every drive gone hddfancontrol gets them
    all: it cannot start without one.
    """
    other, calls = "/dev/nvme0n1", tmp_path / "calls.log"
    monkeypatch.setenv("FAKE_LOG", str(calls))
    monkeypatch.setenv("FAKE_SYS", str(fake_sys))
    supervisor, fans, store = sensor_supervisor(tmp_path, fake_sys, fake_dev, make_script, [], place_period=0.05)
    store.save(from_dict({**CONFIG, "drives": [DRIVE, "ata", other], "pwms": [{**CONFIG["pwms"][0], "drives": [DRIVE]}]}))
    supervisor.settings, supervisor.source = store.load()
    await supervisor.start()
    chosen = supervisor.settings
    await wait_for(lambda: f"--drives {DRIVE} ata {other} " in read(calls))
    assert supervisor.missing_drives == [] and not fans._drive_lost and not supervisor._astray
    link = fake_dev / DRIVE.removeprefix("/dev/")
    link.unlink()
    for restart in (supervisor.restart, partial(supervisor.set_manual, True), partial(supervisor.start_pwm_test, [PWM1])):
        calls.write_text("")
        await restart()
        await wait_for(lambda: "--drives" in read(calls))
        assert f"--drives ata {other} " in read(calls)
        assert supervisor.missing_drives == [DRIVE] == supervisor.status()["missing_drives"]
        assert supervisor.settings == chosen == store.load()[0]  # they keep it, with its group of fans
    await wait_for(lambda: not supervisor.test.running)
    await supervisor.set_manual(False)
    await wait_for(lambda: fans.active and fans.mode == "curve")
    assert fans._drive_lost and fans._settings.drives == ("ata", other)
    assert any(DRIVE in entry["text"] and entry["text"].startswith("ERROR") for entry in supervisor.logs.since(0))
    # Another one goes: only the interface is left, and hddfancontrol looks for its drives itself.
    (fake_dev / "nvme0n1").rename(tmp_path / "gone")
    calls.write_text("")
    await wait_for(lambda: "--drives ata --fan-cmd" in read(calls))
    assert not any("came back" in entry["text"] for entry in supervisor.logs.since(0))
    # They are back.
    calls.write_text("")
    (tmp_path / "gone").rename(fake_dev / "nvme0n1")
    link.symlink_to("../../sda")
    await wait_for(lambda: supervisor.missing_drives == [] and f"--drives {DRIVE} ata {other} " in read(calls))
    await wait_for(lambda: fans.active)
    assert not fans._drive_lost
    lines = [entry["text"] for entry in supervisor.logs.since(0)]
    assert f"WARNING: these drives are gone, they are not measured (HFC-302): {other}" in lines
    assert any(line.startswith("These drives came back") and DRIVE in line for line in lines)
    # None is left.
    await supervisor.apply(replace(supervisor.settings, drives=(DRIVE,)))
    link.unlink()
    calls.write_text("")
    await supervisor.restart()
    await wait_for(lambda: f"--drives {DRIVE} --fan-cmd" in read(calls))
    assert supervisor.missing_drives == [DRIVE] and fans._drive_lost and supervisor.mode == "running"
    await supervisor.stop()


async def test_a_drive_that_goes_is_missed_at_the_next_look(
    tmp_path: Path, fake_sys: Path, fake_dev: Path, make_script: ScriptMaker, monkeypatch: pytest.MonkeyPatch
) -> None:
    """hddfancontrol gives up at the fifth probe that fails, after hours with a long interval: nobody waits for that."""
    calls = tmp_path / "calls.log"
    monkeypatch.setenv("FAKE_LOG", str(calls))
    supervisor, fans, store = sensor_supervisor(tmp_path, fake_sys, fake_dev, make_script, [], place_period=0.05)
    store.save(from_dict({**CONFIG, "drives": [DRIVE, "/dev/nvme0n1"], "interval_s": 3600}))
    supervisor.settings, supervisor.source = store.load()
    await supervisor.start()
    await wait_for(lambda: supervisor.hddfancontrol.state == "running" and "--drives" in read(calls))
    assert not supervisor._astray and not fans._drive_lost
    (fake_dev / DRIVE.removeprefix("/dev/")).unlink()
    await wait_for(lambda: "--drives /dev/nvme0n1 --fan-cmd" in read(calls) and fans.active)
    assert supervisor.missing_drives == [DRIVE] and fans._drive_lost
    await supervisor.stop()


async def test_a_drive_that_goes_while_it_is_measured(
    tmp_path: Path, fake_sys: Path, fake_dev: Path, make_script: ScriptMaker, monkeypatch: pytest.MonkeyPatch
) -> None:
    """hddfancontrol ends after five probes that failed, and at each new try: the look finds the drive gone, and leaves it out."""
    calls = tmp_path / "calls.log"
    monkeypatch.setenv("FAKE_LOG", str(calls))
    monkeypatch.setattr(supervisor_module, "RESTART_DELAY_MIN", 0.2)
    supervisor, fans, store = sensor_supervisor(tmp_path, fake_sys, fake_dev, make_script, [], place_period=0.05)
    store.save(from_dict({**CONFIG, "drives": [DRIVE, "/dev/nvme0n1"]}))
    supervisor.settings, supervisor.source = store.load()
    ends = "if not os.path.exists(os.environ['FAKE_DRIVE']) and '%s' in sys.argv: sys.exit(1)\n" % DRIVE
    supervisor.hddfancontrol.binary = make_script(
        "dies", ends + FAKE_HDDFANCONTROL.replace("time.sleep(60)", ends + "time.sleep(60)")
    )
    link = fake_dev / DRIVE.removeprefix("/dev/")
    monkeypatch.setenv("FAKE_DRIVE", str(link))
    await supervisor.start()
    await wait_for(lambda: supervisor.hddfancontrol.state == "running")
    link.unlink()
    pid = supervisor.hddfancontrol.pid
    assert pid is not None
    os.kill(pid, signal.SIGKILL)
    await wait_for(lambda: "--drives /dev/nvme0n1 --fan-cmd" in read(calls))
    assert supervisor.missing_drives == [DRIVE] and fans._drive_lost
    await supervisor.stop()


# A hddfancontrol that does not start with one of the drives named in FAKE_MUTE, or with more than FAKE_MOST, and measures the
# others: it writes a line with a temperature for each.
MUTE_HDDFANCONTROL = """
import json
with open(os.environ["FAKE_LOG"], "a") as handle:
    handle.write(" ".join(sys.argv[1:]) + "\\n")
drives = sys.argv[sys.argv.index("--drives") + 1 : sys.argv.index("--fan-cmd")]
mute = open(os.environ["FAKE_MUTE"]).read().split()
if set(drives) & set(mute) or len(drives) > int(os.environ.get("FAKE_MOST", "9")):
    sys.exit("Error: Failed to setup drives")
while "hangs" in mute and len(drives) > 1:
    time.sleep(1)
while True:
    with open(sys.argv[sys.argv.index("--temp-log") + 1], "a") as log:
        measures = [{"device": f"{number} MODEL", "temp_celcius": 30.0} for number in range(len(drives))]
        now = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime()) + f".{time.time_ns() % 10**9:09}Z"
        log.write(json.dumps({"time_utc": now, "measures": measures}) + "\\n")
    time.sleep(0.05)
"""
PWM2 = "/sys/class/hwmon/hwmon2/pwm2"
SECOND = "/dev/nvme0n1"


@dataclass
class Mute:
    """A supervisor with LEAVE_OUT_DEAD_DRIVES, and which drives do not answer."""

    supervisor: Supervisor
    fans: FanController
    calls: Path
    mute: Path

    def lines(self) -> list[str]:
        """What the log says."""
        return [entry["text"] for entry in self.supervisor.logs.since(0)]

    async def crash(self) -> None:
        """Kill the hddfancontrol that measures, once it runs."""
        await wait_for(lambda: self.supervisor.hddfancontrol.pid is not None)
        pid = self.supervisor.hddfancontrol.pid
        assert pid  # never 0, which is this whole group of processes
        with contextlib.suppress(ProcessLookupError):  # one that starts just now ends by itself at a drive that is mute
            os.kill(pid, signal.SIGKILL)

    def asked(self) -> int:
        """How many times a drive was asked alone: hddfancontrol measures every second then."""
        return sum("--interval 1s" in call for call in read(self.calls).splitlines())


@pytest.fixture
async def muted(
    tmp_path: Path, fake_sys: Path, fake_dev: Path, make_script: ScriptMaker, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[Mute]:
    """Two drives, a fan that follows both and one that follows the first alone; every look takes a moment."""
    calls, mute = tmp_path / "calls.log", tmp_path / "mute"
    mute.write_text("")
    monkeypatch.setenv("FAKE_LOG", str(calls))
    monkeypatch.setenv("FAKE_MUTE", str(mute))
    monkeypatch.setattr(supervisor_module, "RESTART_DELAY_MIN", 0.02)
    monkeypatch.setattr(supervisor_module, "RESTART_DELAY_MAX", 0.05)
    monkeypatch.setattr(answers, "LOOK_S", 0.02)
    monkeypatch.setattr(answers, "AGAIN_S", 0.02)
    monkeypatch.setattr(supervisor_module, "BLIND_LOOKS", 1000)  # the looks are quicker than a start of the program
    store = SettingsStore(tmp_path / "config", {})
    fan = {"start": 200, "stop": 75}
    pwms = [{"path": PWM1, **fan}, {"path": PWM2, **fan, "drives": [DRIVE]}]
    store.save(from_dict({"drives": [DRIVE, SECOND], "pwms": pwms, "interval_s": 10}))
    logs = LogBuffer(echo=False)
    temp_log = TempLog(tmp_path / "logs/temps.jsonl")
    fans = FanController(PwmWriter(fake_sys), temp_log.latest, lambda text: logs.add("fan-control", text))
    supervisor = Supervisor(
        store,
        logs,
        temp_log.path,
        fans,
        hddfancontrol=make_script("hddfancontrol", MUTE_HDDFANCONTROL),
        hdidle=make_script("hd-idle", "time.sleep(60)"),
        hardware=Hardware(fake_dev, fake_sys),
        fence_samples=temp_log.fence,
        place_period=0.05,
        leave_out=True,
    )
    yield Mute(supervisor, fans, calls, mute)
    await supervisor.release_fans()
    await supervisor.stop()


async def test_a_drive_that_does_not_answer_is_left_out(muted: Mute, monkeypatch: pytest.MonkeyPatch) -> None:
    """It keeps hddfancontrol from measuring the others: found by asking each alone, and back once it answers again.

    The fans go on with the others, but for one that follows it alone.
    """
    monkeypatch.setattr(supervisor_module, "ASK_AGAIN_S", 0.2)
    muted.supervisor._ask_pause = 0.2
    supervisor, fans = muted.supervisor, muted.fans
    await supervisor.start()
    await wait_for(lambda: supervisor.hddfancontrol.state == "running")
    muted.mute.write_text(DRIVE)
    await muted.crash()
    await wait_for(lambda: supervisor.missing_drives == [DRIVE] and fans._unguided == {PWM2})
    assert fans.active and fans._settings.drives == (SECOND,) and not fans._drive_lost
    assert supervisor.settings.drives == (DRIVE, SECOND)  # they keep it
    status = supervisor.status()
    assert status["missing_drives"] == [DRIVE] and status["leave_out"] and status["mode"] == "running"
    assert f"WARNING: these drives do not answer any more, they are not measured (HFC-303): {DRIVE}" in muted.lines()
    asking = "hddfancontrol does not measure the drives: asking each one alone, to find one that does not answer (HFC-311)"
    assert asking in muted.lines()
    await wait_for(
        lambda: any(call.startswith("-v INFO daemon --drives /dev/nvme0n1 ") for call in read(muted.calls).split("\n"))
    )
    # Asked again from time to time, it alone, and each time later.
    before = muted.asked()
    await wait_for(lambda: muted.asked() >= before + 4)  # twice, and once more each time
    assert read(muted.calls).splitlines()[-1].split("--drives ")[1].startswith(f"{DRIVE} --fan-cmd")
    assert supervisor._ask_pause > 0.4 and supervisor.missing_drives == [DRIVE]
    muted.mute.write_text("")
    await wait_for(lambda: supervisor.missing_drives == [] and not fans._unguided)
    assert fans.active and fans._settings.drives == (DRIVE, SECOND) and not supervisor._silent
    assert f"These drives came back, they are measured again: {DRIVE}" in muted.lines()


async def test_a_drive_that_was_plugged_in_again_is_tried_at_once(muted: Mute, fake_dev: Path) -> None:
    """Somebody has seen to one that did not answer: it does not wait until it is asked again, nor after Restart."""
    supervisor, fans, link = muted.supervisor, muted.fans, fake_dev / DRIVE.removeprefix("/dev/")
    muted.mute.write_text(DRIVE)
    await supervisor.start()
    await wait_for(lambda: supervisor._silent == {DRIVE} and fans._unguided == {PWM2})
    link.unlink()
    await wait_for(lambda: not supervisor._silent)
    assert supervisor.missing_drives == [DRIVE]  # gone now
    muted.mute.write_text("")
    link.symlink_to("../../sda")
    await wait_for(lambda: supervisor.missing_drives == [] and not fans._unguided)
    muted.mute.write_text(DRIVE)
    await muted.crash()
    await wait_for(lambda: supervisor._silent == {DRIVE} and fans._unguided == {PWM2})
    muted.mute.write_text("")
    await supervisor.restart()
    assert supervisor.missing_drives == [] and not fans._unguided and supervisor._ask_silent_at > time.monotonic() + 60


async def test_a_drive_that_is_gone_is_left_out_too(muted: Mute, fake_dev: Path) -> None:
    """The fans go on with the others at the next look; with none left, every fan is at full speed."""
    supervisor, fans, link = muted.supervisor, muted.fans, fake_dev / DRIVE.removeprefix("/dev/")
    await supervisor.start()
    link.unlink()
    await wait_for(lambda: supervisor.missing_drives == [DRIVE] and fans._unguided == {PWM2})
    assert fans.active and not fans._drive_lost and not supervisor._silent
    assert any("LEAVE_OUT_DEAD_DRIVES" in line and DRIVE in line for line in muted.lines())
    (fake_dev / "nvme0n1").unlink()
    await wait_for(lambda: supervisor.missing_drives == [DRIVE, SECOND] and fans._drive_lost)
    assert not fans._unguided  # nothing is left out now: every fan waits for a drive, and the log says it once
    link.symlink_to("../../sda")
    await wait_for(lambda: supervisor.missing_drives == [SECOND] and not fans._drive_lost)
    assert fans.active and not fans._unguided


@pytest.mark.parametrize("why", ["another reason", "all of them"])
async def test_none_is_left_out_when_it_is_not_about_one(muted: Mute, monkeypatch: pytest.MonkeyPatch, why: str) -> None:
    """Every drive answers when it is asked alone, or none does: then something else is wrong. Asked once, not all the time."""
    if why == "all of them":
        muted.mute.write_text(f"{DRIVE} {SECOND}")
    else:
        monkeypatch.setenv("FAKE_MOST", "1")
    supervisor = muted.supervisor
    await supervisor.start()
    # One that ends is asked once more.
    said, runs = ("no drive answers", 4) if why == "all of them" else ("every drive answers", 2)
    await wait_for(lambda: any(f"Asked alone, {said}: none is left out" in line for line in muted.lines()))
    asked, restarts = muted.asked(), supervisor.hddfancontrol.restarts
    await wait_for(lambda: supervisor.hddfancontrol.restarts > restarts + 5)
    assert muted.asked() == asked == runs and supervisor.missing_drives == [] and not supervisor._silent
    # Restart tries again at once.
    await supervisor.restart()
    await wait_for(lambda: muted.asked() == 2 * runs)


@pytest.mark.parametrize(
    ("answer", "silent", "said"),
    [
        ({DRIVE, SECOND}, set(), "every drive answers"),
        ({DRIVE}, set(), "every drive that could be asked answers"),
        (set(), {DRIVE}, "no drive answers"),
        (set(), set(), "no drive could be asked"),
    ],
)
async def test_the_log_says_what_the_drives_answered(
    muted: Mute, monkeypatch: pytest.MonkeyPatch, answer: set[str], silent: set[str], said: str
) -> None:
    """Whoever looks for the reason goes by it: one that could not be asked, for want of a process, did not answer."""

    asked: list[list[str]] = []

    async def ask(_binary: str, drives: list[str], _folder: Path) -> tuple[set[str], set[str]]:
        asked.append(drives)
        return answer, silent

    monkeypatch.setattr(supervisor_module.answers, "ask", ask)
    supervisor = muted.supervisor
    # What is no drive of its own, or is not there, cannot be asked, nor left out.
    supervisor.settings = replace(supervisor.settings, drives=(*supervisor.settings.drives, "ata", "/dev/sdz"))
    await supervisor._ask_drives(everyone=True)
    assert asked == [[DRIVE, SECOND]]
    assert f"Asked alone, {said}: none is left out" in muted.lines()[-1] and not supervisor._silent


@pytest.mark.parametrize("manual", [False, True])
async def test_a_drive_that_makes_hddfancontrol_hang(muted: Mute, monkeypatch: pytest.MonkeyPatch, manual: bool) -> None:
    """It does not end, and measures nothing at several looks in a row: the drives are asked, in manual control too."""
    muted.mute.write_text("hangs")
    supervisor = muted.supervisor
    await supervisor.start()
    if manual:
        await supervisor.set_manual(True)
        muted.fans.safety, muted.fans.safety_reason = True, "error"  # the fans are at full speed for another reason
    await wait_for(lambda: supervisor.hddfancontrol.state == "running")
    await asyncio.sleep(0.2)
    assert muted.asked() == 0  # not yet
    monkeypatch.setattr(supervisor_module, "BLIND_LOOKS", 3)
    await wait_for(lambda: any("Asked alone, every drive answers" in line for line in muted.lines()))
    assert supervisor._ends == 0


async def test_an_ask_that_fails_is_told_once(muted: Mute, monkeypatch: pytest.MonkeyPatch) -> None:
    """The watch goes on, and so does everything else."""
    asks = 0

    async def fails(*_args: Any) -> Any:
        nonlocal asks
        asks += 1
        raise OSError("No space left on device")

    monkeypatch.setattr(answers, "ask", fails)
    monkeypatch.setattr(supervisor_module, "ASK_AGAIN_S", 0.1)
    muted.mute.write_text(DRIVE)
    await muted.supervisor.start()
    await wait_for(lambda: asks >= 3)
    assert sum("cannot ask the drives" in line for line in muted.lines()) == 1
    monkeypatch.undo()


async def test_nobody_asks_without_the_option(muted: Mute) -> None:
    """By default a drive that does not answer means full speed, as ever."""
    muted.supervisor._leave_out = False
    muted.mute.write_text(DRIVE)
    await muted.supervisor.start()
    await wait_for(lambda: muted.supervisor.hddfancontrol.restarts >= 5)
    assert muted.asked() == 0 and muted.supervisor.missing_drives == [] and muted.supervisor._answer_watch is None


async def test_a_sensor_without_a_chip_that_cannot_be_read(
    tmp_path: Path, fake_sys: Path, fake_dev: Path, make_script: ScriptMaker, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under zero at the start: it is left out where it is, and without a range it asks nothing of the fans."""
    calls = tmp_path / "calls.log"
    monkeypatch.setenv("FAKE_LOG", str(calls))
    (fake_sys / "class/hwmon/hwmon10/temp1_input").write_text("-250\n")
    supervisor, fans, _store = sensor_supervisor(tmp_path, fake_sys, fake_dev, make_script, [{"path": PLAIN_SENSOR}])
    await supervisor.start()
    await wait_for(lambda: "--drives" in read(calls))
    assert supervisor.missing_hwmons == [PLAIN_SENSOR] and supervisor.settings.hwmons == (Hwmon(PLAIN_SENSOR),)
    assert "--hwmons" not in read(calls) and not fans._sensor_lost
    assert any(line["text"].startswith("ERROR") and PLAIN_SENSOR in line["text"] for line in supervisor.logs.since(0))
    await supervisor.stop()


async def test_a_missing_sensor_never_shares_a_path(
    tmp_path: Path, fake_sys: Path, fake_dev: Path, make_script: ScriptMaker, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A missing sensor whose old path is another chip's input now is kept under a path of its own.

    The page and the list of missing sensors tell sensors apart by path: the
    input that is there can then be chosen too, and saving keeps the chip
    of the missing one, which the page never sends.
    """
    calls = tmp_path / "calls.log"
    monkeypatch.setenv("FAKE_LOG", str(calls))
    add_chip(fake_sys, 5, "it87.2624", name="it8688", temp1_input="45000")
    supervisor, fans, store = sensor_supervisor(
        tmp_path, fake_sys, fake_dev, make_script, [{"path": SENSOR, "temp_min": 40, "temp_max": 80}]
    )
    await supervisor.start()
    await wait_for(lambda: SENSOR in read(calls))
    hwmon = fake_sys / "class" / "hwmon"
    (hwmon / "hwmon5").rename(tmp_path / "gone")
    add_chip(fake_sys, 5, "k10temp.0", name="k10temp", temp1_input="71000")
    calls.write_text("")
    await supervisor.start()
    aside = "/sys/class/hwmon/hwmon11/temp1_input"  # past hwmon10, the highest with a temperature
    assert supervisor.settings.hwmons == (Hwmon(aside, 40, 80, SENSOR_CHIP),) and supervisor.missing_hwmons == [aside]
    assert store.load()[0] == supervisor.settings
    await wait_for(lambda: "daemon" in read(calls))
    assert "--hwmons" not in read(calls) and fans._sensor_lost
    # The page sends what it shows: the missing sensor, and the processor now chosen too, with a chip that is not its own.
    calls.write_text("")
    sent = [{"path": aside, "temp_min": 40, "temp_max": 80}, {"path": SENSOR, "chip": SENSOR_CHIP}]
    await supervisor.apply(from_dict({**CONFIG, "hwmons": sent}))
    assert supervisor.settings.hwmons == (
        Hwmon(aside, 40, 80, SENSOR_CHIP),
        Hwmon(SENSOR, chip="/sys/devices/platform/k10temp.0"),
    )
    assert supervisor.missing_hwmons == [aside] and supervisor.sensors == supervisor.settings.hwmons[1:]
    await wait_for(lambda: f"--hwmons {SENSOR}:0:120 " in read(calls))
    assert aside not in read(calls)
    # The chip is back under a third number.
    (tmp_path / "gone").rename(hwmon / "hwmon6")
    assert await supervisor.recheck_fans()
    back = "/sys/class/hwmon/hwmon6/temp1_input"
    assert [h.path for h in supervisor.settings.hwmons] == [back, SENSOR] and supervisor.missing_hwmons == []
    assert not await supervisor.recheck_fans()
    await supervisor.stop()


async def test_a_sensor_without_a_chip_that_is_not_there(
    tmp_path: Path, fake_sys: Path, fake_dev: Path, make_script: ScriptMaker, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A sensor with no chip recorded whose file is not there is not measured either, until a file is at its path."""
    calls = tmp_path / "calls.log"
    monkeypatch.setenv("FAKE_LOG", str(calls))
    ghost = "/sys/class/hwmon/hwmon9/temp3_input"
    # Listed twice: its path is all that is known of it, so neither is ever moved to another one.
    supervisor, fans, store = sensor_supervisor(tmp_path, fake_sys, fake_dev, make_script, [{"path": ghost}] * 2)
    await supervisor.start()
    assert supervisor.settings.hwmons == (Hwmon(ghost),) * 2 and supervisor.missing_hwmons == [ghost] * 2
    await wait_for(lambda: "daemon" in read(calls))
    # Without a range it asked the fans for nothing: they are controlled as before.
    assert "--hwmons" not in read(calls) and not fans._sensor_lost and supervisor.sensors == ()
    await supervisor.apply(supervisor.settings)  # saving again changes nothing
    assert supervisor.settings.hwmons == (Hwmon(ghost),) * 2 and supervisor.missing_hwmons == [ghost] * 2
    calls.write_text("")
    add_chip(fake_sys, 9, "odd chip", name="odd", temp3_input="30000")
    assert await supervisor.recheck_fans()
    # A chip the settings would refuse is not recorded: the sensor stays at its path, and the file loads again.
    assert supervisor.settings.hwmons == (Hwmon(ghost),) * 2 and supervisor.missing_hwmons == []
    assert store.load() == (supervisor.settings, "file") and store.error is None
    await wait_for(lambda: f"--hwmons {ghost}:0:120 --hwmons {ghost}:0:120 " in read(calls))
    await supervisor.stop()


async def test_an_nvme_sensor_follows_its_drive(
    tmp_path: Path, fake_sys: Path, fake_dev: Path, make_script: ScriptMaker, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The sensors of two NVMe drives keep their drive when the kernel numbers the controllers the other way round.

    nvme0 and nvme1 change places at some boots, here with their hwmon
    numbers: by its whole chip path neither sensor would be found, and by
    its old path each would be the other drive, read with the wrong range.
    """
    calls = tmp_path / "calls.log"
    monkeypatch.setenv("FAKE_LOG", str(calls))
    hwmon = fake_sys / "class" / "hwmon"

    def add(number: int, address: str, controller: str) -> str:
        device = fake_sys / "devices" / "pci0000:00" / address / "nvme" / controller
        device.mkdir(parents=True)
        (hwmon / f"hwmon{number}").mkdir()
        (hwmon / f"hwmon{number}" / "temp1_input").write_text("35000\n")
        (hwmon / f"hwmon{number}" / "device").symlink_to(device)
        return f"/sys/devices/pci0000:00/{address}/nvme/{controller}"

    one = add(0, "0000:01:00.0", "nvme0")
    two = add(1, "0000:05:00.0", "nvme1")
    first, second = "/sys/class/hwmon/hwmon0/temp1_input", "/sys/class/hwmon/hwmon1/temp1_input"
    chosen = [{"path": first, "temp_min": 40, "temp_max": 70}, {"path": second, "temp_min": 45, "temp_max": 75}]
    supervisor, fans, store = sensor_supervisor(tmp_path, fake_sys, fake_dev, make_script, chosen)
    try:
        await supervisor.start()
        assert supervisor.settings.hwmons == (Hwmon(first, 40, 70, one), Hwmon(second, 45, 75, two))
    finally:
        await supervisor.stop()
    # The next boot: the drive at 05:00.0 answered first.
    for number in (0, 1):
        (hwmon / f"hwmon{number}" / "device").unlink()
        (hwmon / f"hwmon{number}" / "temp1_input").unlink()
        (hwmon / f"hwmon{number}").rmdir()
    assert add(0, "0000:05:00.0", "nvme0") != two
    assert add(1, "0000:01:00.0", "nvme1") != one
    calls.write_text("")
    again, fans, store = sensor_supervisor(tmp_path, fake_sys, fake_dev, make_script, [])
    store.save(supervisor.settings)
    again.settings, again.source = store.load()
    # Each range goes with its drive, and the order of the settings stays.
    followed = (Hwmon(second, 40, 70, one), Hwmon(first, 45, 75, two))
    try:
        await again.start()
        assert again.settings.hwmons == followed
        assert again.missing_hwmons == [] and not fans._sensor_lost and store.load()[0] == again.settings
        await wait_for(lambda: f"--hwmons {second}:40:70 --hwmons {first}:45:75 " in read(calls))
        # Nothing is left to find: a look again changes nothing, and neither does another start.
        assert not await again.recheck_fans()
        await again.start()
        assert again.settings.hwmons == followed and again.missing_hwmons == []
    finally:
        await again.stop()


async def test_the_chip_of_a_sensor_is_recorded_only_from_its_file(
    tmp_path: Path, fake_sys: Path, fake_dev: Path, make_script: ScriptMaker, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A sensor with no chip recorded whose file is not there does not get the chip that has its folder now.

    Saved before the chips were recorded, and started at a boot where the
    hwmon numbers changed: the folder is another chip's, without that
    input. With that chip recorded, the sensor would be looked for on it
    for good, and never found on its own.
    """
    monkeypatch.setenv("FAKE_LOG", str(tmp_path / "calls.log"))
    # hwmon5 is the processor at this boot, which has no temp3: the sensor chosen is the board's.
    add_chip(fake_sys, 5, "k10temp.0", name="k10temp", temp1_input="71000")
    lost = "/sys/class/hwmon/hwmon5/temp3_input"
    chosen = [{"path": lost, "temp_min": 40, "temp_max": 80}]
    supervisor, fans, store = sensor_supervisor(tmp_path, fake_sys, fake_dev, make_script, chosen)
    try:
        await supervisor.start()
        assert supervisor.settings.hwmons == (Hwmon(lost, 40, 80),) and supervisor.missing_hwmons == [lost]
        assert store.load()[0] == supervisor.settings
        # The boot after it, the board is hwmon5 again: found at its path, and only now saved with its chip.
        hwmon = fake_sys / "class" / "hwmon"
        (hwmon / "hwmon5").rename(hwmon / "hwmon6")
        add_chip(fake_sys, 5, "it87.2624", name="it8688", temp3_input="45000")
        assert await supervisor.recheck_fans()
        assert supervisor.settings.hwmons == (Hwmon(lost, 40, 80, SENSOR_CHIP),) and supervisor.missing_hwmons == []
        assert store.load()[0] == supervisor.settings
    finally:
        await supervisor.stop()


OTHER = "/sys/class/hwmon/hwmon5/pwm1"
OTHER_CHIP = "/sys/devices/platform/it87.2624"


def as_page(supervisor: Supervisor, **changes: Any) -> tuple[dict[str, Any], int]:
    """What a page sends to save the settings it reads now: the document, whose fans and sensors name no chip, and its revision."""
    document = {**supervisor.settings.to_dict(), **changes}
    for key in ("pwms", "hwmons"):
        document[key] = [{name: value for name, value in item.items() if name != "chip"} for item in document[key]]
    return document, supervisor.revision


async def test_a_page_opened_while_a_chip_was_missing_saves_it_where_it_is_now(
    tmp_path: Path, fake_sys: Path, fake_dev: Path, make_script: ScriptMaker, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A fan and a sensor whose chip comes back under another number after the page read the settings are saved there.

    The page sends the paths they had while they were missing. The sensor
    was then saved there without its chip, missing for good, with the fans
    at full speed for its range; and the fan made the save refused.
    """
    monkeypatch.setenv("FAKE_LOG", str(tmp_path / "calls.log"))
    hwmon = fake_sys / "class" / "hwmon"
    add_chip(fake_sys, 5, "it87.2624", name="it8688", pwm1="100", pwm1_enable="2", temp1_input="45000")
    sensor = {"path": SENSOR, "temp_min": 40, "temp_max": 80}
    supervisor, fans, store = sensor_supervisor(tmp_path, fake_sys, fake_dev, make_script, [sensor])
    fan = {"start": 180, "stop": 60}
    await supervisor.apply(from_dict({**CONFIG, "pwms": [{**fan, "path": PWM1}, {**fan, "path": OTHER}], "hwmons": [sensor]}))
    await supervisor.stop()
    # The next boot: its module is not loaded, and another chip has the number.
    (hwmon / "hwmon5").rename(tmp_path / "gone")
    add_chip(fake_sys, 5, "other.1", name="other", pwm1="30", pwm1_enable="2", temp1_input="71000")
    try:
        await supervisor.start()
        assert len(supervisor.missing_pwms) == len(supervisor.missing_hwmons) == 1 and fans._sensor_lost
        assert OTHER not in supervisor.missing_pwms and SENSOR not in supervisor.missing_hwmons  # both set aside
        document, revision = as_page(supervisor, interval_s=2)
        (tmp_path / "gone").rename(hwmon / "hwmon14")
        assert await supervisor.recheck_fans()
        assert supervisor.revision > revision
        await supervisor.apply(from_dict(document), revision)
        back = "/sys/class/hwmon/hwmon14"
        assert supervisor.settings.pwms[1] == Pwm(f"{back}/pwm1", 180, 60, OTHER_CHIP)
        assert supervisor.settings.hwmons == (Hwmon(f"{back}/temp1_input", 40, 80, OTHER_CHIP),)
        assert supervisor.settings.interval_s == 2 and store.load() == (supervisor.settings, "file")
        assert supervisor.missing_pwms == supervisor.missing_hwmons == []
        await wait_for(lambda: f"{back}/pwm1" in fans.writer.values)
        assert not fans._sensor_lost
        assert read(hwmon / "hwmon5/pwm1") == "30\n" and read(hwmon / "hwmon5/pwm1_enable") == "2\n"
        # Saved again from the same old copy: the paths are followed as before.
        await supervisor.apply(from_dict(document), revision)
        assert store.load() == (supervisor.settings, "file") and not supervisor.missing_pwms and not supervisor.missing_hwmons
    finally:
        await supervisor.stop()


async def test_a_save_keeps_the_chips_in_force(
    tmp_path: Path, fake_sys: Path, fake_dev: Path, make_script: ScriptMaker, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A chip that moved or went since the last start is followed, or missing, at a save: its path is never another chip's fan."""
    monkeypatch.setenv("FAKE_LOG", str(tmp_path / "calls.log"))
    hwmon = fake_sys / "class" / "hwmon"
    add_chip(fake_sys, 5, "it87.2624", name="it8688", pwm1="100", pwm1_enable="2", temp1_input="45000")
    supervisor, fans, store = sensor_supervisor(tmp_path, fake_sys, fake_dev, make_script, [{"path": SENSOR}])
    pwms = [{"path": PWM1, "start": 200, "stop": 75}, {"path": OTHER, "start": 180, "stop": 60}]
    await supervisor.apply(from_dict({**CONFIG, "pwms": pwms, "hwmons": [{"path": SENSOR}]}))
    try:
        document, revision = as_page(supervisor)
        # Its module was loaded again: another number, and its own is another chip's. Nothing noticed yet.
        (hwmon / "hwmon5").rename(hwmon / "hwmon7")
        add_chip(fake_sys, 5, "other.1", name="other", pwm1="30", pwm1_enable="2", temp1_input="71000")
        await supervisor.apply(from_dict(document))  # also without a revision, like a program
        moved = "/sys/class/hwmon/hwmon7"
        assert supervisor.settings.pwms[1] == Pwm(f"{moved}/pwm1", 180, 60, OTHER_CHIP)
        assert supervisor.settings.hwmons == (Hwmon(f"{moved}/temp1_input", chip=OTHER_CHIP),)
        # A second page, opened before that save: its paths are followed too.
        await supervisor.apply(from_dict({**document, "interval_s": 2}), revision)
        assert supervisor.settings.interval_s == 2 and supervisor.settings.pwms[1].path == f"{moved}/pwm1"
        assert [hwmon.path for hwmon in supervisor.settings.hwmons] == [f"{moved}/temp1_input"]
        await wait_for(lambda: f"{moved}/pwm1" in fans.writer.values)
        # Now it goes away for good: the save is not refused, and both wait for their chip.
        (hwmon / "hwmon7").rename(tmp_path / "gone")
        await supervisor.apply(from_dict(as_page(supervisor)[0]))
        assert supervisor.missing_pwms == [f"{moved}/pwm1"] and supervisor.missing_hwmons == [f"{moved}/temp1_input"]
        assert supervisor.settings.pwms[1].chip == supervisor.settings.hwmons[0].chip == OTHER_CHIP
        assert store.load() == (supervisor.settings, "file")
    finally:
        await supervisor.stop()
    assert read(hwmon / "hwmon5/pwm1") == "30\n" and read(hwmon / "hwmon5/pwm1_enable") == "2\n"


@pytest.mark.parametrize("how", ["restart", "manual", "pwm_test", "watch"])
async def test_every_start_looks_for_the_chips(
    tmp_path: Path, fake_sys: Path, fake_dev: Path, make_script: ScriptMaker, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    """The chip of a fan that changes number while the web UI runs is found by the next start, or by the watch as its writes fail.

    Its old path is another chip's output by then: taken by path, that one
    would be driven in its place, and get the mode of the first at the end.
    """
    monkeypatch.setenv("FAKE_LOG", str(tmp_path / "calls.log"))
    hwmon = fake_sys / "class" / "hwmon"
    period = 0.05 if how == "watch" else 3600
    supervisor, fans, store = sensor_supervisor(tmp_path, fake_sys, fake_dev, make_script, [], place_period=period)
    await supervisor.start()
    try:
        await wait_for(lambda: PWM1 in fans.writer.values)
        (hwmon / "hwmon2").rename(hwmon / "hwmon7")
        add_chip(fake_sys, 2, "other.1", name="other", pwm1="30", pwm1_enable="2")
        moved = "/sys/class/hwmon/hwmon7/pwm1"
        if how == "restart":
            await supervisor.restart()
        elif how == "manual":
            await supervisor.set_manual(True)
            assert supervisor.settings.pwms[0].path == moved
            await supervisor.set_manual(False)
        elif how == "pwm_test":
            await supervisor.start_pwm_test([moved])
            assert supervisor.settings.pwms[0].path == moved
            await wait_for(lambda: not supervisor.test.running)
        await wait_for(lambda: supervisor.settings.pwms[0].path == moved and fans.active and moved in fans.writer.values)
        assert store.load()[0] == supervisor.settings and supervisor.missing_pwms == []
        assert PWM1 not in fans.writer.values and not fans.unwritable
    finally:
        await supervisor.stop()
    assert read(hwmon / "hwmon2/pwm1") == "30\n" and read(hwmon / "hwmon2/pwm1_enable") == "2\n"
    assert read(hwmon / "hwmon7/pwm1_enable") == "5\n"


async def test_a_chip_that_goes_away_while_running_is_missing_until_it_is_back(
    tmp_path: Path, fake_sys: Path, fake_dev: Path, make_script: ScriptMaker, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A fan controller unplugged while the web UI runs is told missing, and controlled again wherever it comes back."""
    monkeypatch.setenv("FAKE_LOG", str(tmp_path / "calls.log"))
    hwmon = fake_sys / "class" / "hwmon"
    supervisor, fans, _store = sensor_supervisor(tmp_path, fake_sys, fake_dev, make_script, [], place_period=0.05)
    await supervisor.start()
    try:
        await wait_for(lambda: PWM1 in fans.writer.values)
        (hwmon / "hwmon2").rename(tmp_path / "gone")
        # Listed first, then left alone by the restart that follows.
        await wait_for(lambda: supervisor.missing_pwms == [PWM1] and supervisor.mode == "fans_missing")
        (tmp_path / "gone").rename(hwmon / "hwmon7")
        back = "/sys/class/hwmon/hwmon7/pwm1"
        await wait_for(lambda: not supervisor.missing_pwms and back in fans.writer.values)
    finally:
        await supervisor.stop()
    # The mode it had before the web UI first took it, not the manual one found when it came back.
    assert read(hwmon / "hwmon7/pwm1_enable") == "5\n"


async def test_a_fan_let_go_while_its_chip_was_gone_gets_its_mode_back(
    tmp_path: Path, fake_sys: Path, fake_dev: Path, make_script: ScriptMaker, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Taken out of the settings while its chip was gone, a fan comes back in manual mode: the watch gives it to the chip."""
    monkeypatch.setenv("FAKE_LOG", str(tmp_path / "calls.log"))
    hwmon = fake_sys / "class" / "hwmon"
    supervisor, fans, _store = sensor_supervisor(tmp_path, fake_sys, fake_dev, make_script, [], place_period=0.05)
    await supervisor.start()
    try:
        await wait_for(lambda: PWM1 in fans.writer.values)
        (hwmon / "hwmon2").rename(tmp_path / "gone")
        await wait_for(lambda: supervisor.missing_pwms == [PWM1] and supervisor.mode == "fans_missing")
        await supervisor.apply(replace(supervisor.settings, pwms=()))
        await wait_for(lambda: supervisor.hddfancontrol.pid is not None)
        pid = supervisor.hddfancontrol.pid
        assert read(tmp_path / "gone/pwm1_enable") == "1\n" and fans.writer.owed
        (tmp_path / "gone").rename(hwmon / "hwmon7")
        await wait_for(lambda: read(hwmon / "hwmon7/pwm1_enable") == "5\n")
        await wait_for(lambda: not fans.writer.owed)
        assert supervisor.hddfancontrol.pid == pid  # nothing was started again for it
        told = [line["text"] for line in supervisor.logs.since(0) if "got their mode back" in line["text"]]
        assert len(told) == 1 and told[0].endswith(": /sys/class/hwmon/hwmon7/pwm1")
    finally:
        await supervisor.stop()


async def test_a_fan_moved_by_hand_gets_its_mode_back_when_its_chip_does(
    tmp_path: Path, fake_sys: Path, fake_dev: Path, make_script: ScriptMaker, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Manual control ended while the chip of a fan outside the settings was gone: nothing is missing, and the watch still looks."""
    monkeypatch.setenv("FAKE_LOG", str(tmp_path / "calls.log"))
    hwmon = fake_sys / "class" / "hwmon"
    add_chip(fake_sys, 5, "it87.2624", name="it8688", pwm1="100", pwm1_enable="2")
    supervisor, fans, _store = sensor_supervisor(tmp_path, fake_sys, fake_dev, make_script, [], place_period=0.05)
    await supervisor.start()
    try:
        await supervisor.set_manual(True)
        supervisor.set_pwm("/sys/class/hwmon/hwmon5/pwm1", 40)
        (hwmon / "hwmon5").rename(tmp_path / "gone")
        await supervisor.set_manual(False)
        assert fans.writer.owed and not supervisor._astray
        (tmp_path / "gone").rename(hwmon / "hwmon6")
        await wait_for(lambda: read(hwmon / "hwmon6/pwm1_enable") == "2\n")
    finally:
        await supervisor.stop()


async def test_the_look_for_the_chips_waits(
    tmp_path: Path, fake_sys: Path, fake_dev: Path, make_script: ScriptMaker, monkeypatch: pytest.MonkeyPatch
) -> None:
    """During a PWM test, with /sys read only and after the fans were given back, a chip that moved restarts nothing."""
    monkeypatch.setenv("FAKE_LOG", str(tmp_path / "calls.log"))
    supervisor, fans, _store = sensor_supervisor(tmp_path, fake_sys, fake_dev, make_script, [])
    await supervisor.start()
    try:
        await wait_for(lambda: PWM1 in fans.writer.values)
        (fake_sys / "class/hwmon/hwmon2").rename(fake_sys / "class/hwmon/hwmon7")
        fans._write_failed(PWM1, OSError(2, "No such file or directory"))
        for owner, name in ((supervisor.test, "running"), (supervisor, "read_only"), (supervisor, "closing")):
            setattr(owner, name, True)
            assert not await supervisor.recheck_fans() and supervisor.settings.pwms[0].path == PWM1
            setattr(owner, name, False)
        assert await supervisor.recheck_fans() and supervisor.settings.pwms[0].path == "/sys/class/hwmon/hwmon7/pwm1"
    finally:
        await supervisor.stop()


async def test_a_save_takes_the_names_along(
    tmp_path: Path, fake_sys: Path, fake_dev: Path, make_script: ScriptMaker, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A chip that moved since the last look: a save moves the name of its fan too. The names of a backup come with it."""
    monkeypatch.setenv("FAKE_LOG", str(tmp_path / "calls.log"))
    moved: list[dict[str, str]] = []
    supervisor, _fans, _store = sensor_supervisor(tmp_path, fake_sys, fake_dev, make_script, [], on_pwm_moved=moved.append)
    await supervisor.start()
    try:
        old, now = supervisor.settings, "/sys/class/hwmon/hwmon7/pwm1"
        (fake_sys / "class/hwmon/hwmon2").rename(fake_sys / "class/hwmon/hwmon7")
        await supervisor.apply(replace(old, interval_s=2), supervisor.revision)
        assert supervisor.settings.pwms[0].path == now and moved == [{PWM1: now}]
        await supervisor.apply(old, backup=True)
        assert supervisor.settings.pwms[0].path == now and moved == [{PWM1: now}]
    finally:
        await supervisor.stop()


async def test_a_fan_is_driven_where_it_is_now_also_when_a_backup_is_refused(
    tmp_path: Path, fake_sys: Path, fake_dev: Path, make_script: ScriptMaker, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An import first looks where the fans are: what it finds must be started, whatever comes of the import.

    The periodic look finds nothing new after it, so nobody else would.
    """
    monkeypatch.setenv("FAKE_LOG", str(tmp_path / "calls.log"))
    supervisor, fans, _store = sensor_supervisor(tmp_path, fake_sys, fake_dev, make_script, [])
    await supervisor.start()
    try:
        await wait_for(lambda: PWM1 in fans.writer.values)
        now = "/sys/class/hwmon/hwmon7/pwm1"
        (fake_sys / "class/hwmon/hwmon2").rename(fake_sys / "class/hwmon/hwmon7")
        other = Pwm("/sys/class/hwmon/hwmon99/pwm1", 100, 50)
        with pytest.raises(SettingsError):  # no output of this host
            await supervisor.apply(replace(supervisor.settings, pwms=(other,)), backup=True)
        assert supervisor.settings.pwms[0].path == now
        await wait_for(lambda: now in fans.writer.values)
        assert supervisor.mode == "running" and not fans.unwritable
    finally:
        await supervisor.stop()


async def test_a_start_never_saves_the_settings_of_the_environment(
    tmp_path: Path, fake_sys: Path, fake_dev: Path, make_script: ScriptMaker, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The chips a start records, and a move, stay in memory: a settings.json would take the place of the environment for good."""
    monkeypatch.setenv("FAKE_LOG", str(tmp_path / "calls.log"))
    supervisor, _fans, _store = sensor_supervisor(tmp_path, fake_sys, fake_dev, make_script, [])
    saved = tmp_path / "config" / "settings.json"
    saved.unlink()
    supervisor.store = SettingsStore(tmp_path / "config", {"DRIVES": CONFIG["drives"][0], "PWM": f"{PWM1}:200:75"})
    supervisor.settings, supervisor.source = supervisor.store.load()
    await supervisor.start()
    try:
        assert supervisor.source == "environment" and supervisor.settings.pwms[0].chip is not None
        (fake_sys / "class/hwmon/hwmon2").rename(fake_sys / "class/hwmon/hwmon7")
        supervisor.missing_pwms = [PWM1]
        assert await supervisor.recheck_fans() and supervisor.settings.pwms[0].path == "/sys/class/hwmon/hwmon7/pwm1"
        assert not saved.exists()
    finally:
        await supervisor.stop()


@pytest.mark.parametrize("then", ["gone", "below zero", "an error"])
async def test_a_sensor_that_goes_away_while_running_is_left_out(
    tmp_path: Path, fake_sys: Path, fake_dev: Path, make_script: ScriptMaker, monkeypatch: pytest.MonkeyPatch, then: str
) -> None:
    """hddfancontrol exits when it cannot read a sensor any more: the watch looks at it, and measures the drives without it.

    It reads whole numbers and no sign: a sensor under zero ends it as one
    that is not there does, or one that gives an error.
    """
    calls = tmp_path / "calls.log"
    monkeypatch.setenv("FAKE_LOG", str(calls))
    monkeypatch.setenv("FAKE_SYS", str(fake_sys))
    add_chip(fake_sys, 5, "it87.2624", name="it8688", temp1_input="45000")
    chosen = [{"path": SENSOR, "temp_min": 40, "temp_max": 80}]
    supervisor, fans, _store = sensor_supervisor(tmp_path, fake_sys, fake_dev, make_script, chosen, place_period=0.05)
    supervisor.hddfancontrol.binary = make_script(
        "hddfancontrol-reads",
        """
with open(os.environ["FAKE_LOG"], "a") as handle:
    handle.write(" ".join(sys.argv[1:]) + "\\n")
while "--hwmons" in sys.argv:
    path = sys.argv[sys.argv.index("--hwmons") + 1].split(":")[0]
    with open(os.environ["FAKE_SYS"] + path.removeprefix("/sys")) as sensor:
        assert sensor.read().strip().isdigit()
    time.sleep(0.05)
time.sleep(60)
""",
    )
    await supervisor.start()
    hwmon = fake_sys / "class" / "hwmon"
    sensor, back = hwmon / "hwmon5" / "temp1_input", SENSOR
    try:
        await wait_for(lambda: f"--hwmons {SENSOR}:40:80" in read(calls))
        calls.write_text("")
        if then == "gone":
            (hwmon / "hwmon5").rename(tmp_path / "gone")
        elif then == "below zero":
            sensor.write_text("-1500\n")
        else:
            sensor.unlink()
            sensor.mkdir()  # an error for root too
        await wait_for(lambda: supervisor.missing_hwmons == [SENSOR] and "daemon" in read(calls))
        await wait_for(lambda: fans.active and supervisor.hddfancontrol.state == "running")
        assert "--hwmons" not in read(calls) and fans._sensor_lost and supervisor.sensors == ()
        assert supervisor.settings.hwmons == (Hwmon(SENSOR, 40, 80, SENSOR_CHIP),)  # at its place, with its chip
        if then == "gone":
            (tmp_path / "gone").rename(hwmon / "hwmon7")
            back = "/sys/class/hwmon/hwmon7/temp1_input"
        elif then == "an error":
            sensor.rmdir()
        if then != "gone":
            sensor.write_text("0\n")
        await wait_for(lambda: f"--hwmons {back}:40:80" in read(calls))
        assert supervisor.missing_hwmons == []
        told = [line["text"] for line in supervisor.logs.since(0) if "extra sensors" in line["text"]]
        assert (
            told[0]
            == f"WARNING: these extra sensors are gone or give no temperature, they are not measured (HFC-306): {SENSOR}"
        )
        assert told[-1] == f"These extra sensors are back, they are measured again: {back}"
    finally:
        await supervisor.stop()


async def test_a_way_back_to_the_variables_that_fails_changes_nothing(
    setup: tuple[Supervisor, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The file was deleted first: what was in force was then neither the file's nor the environment's."""
    supervisor, _ = setup
    await supervisor.start()
    before = supervisor.settings

    async def no_thread(*_: Any) -> Any:
        raise RuntimeError("can't start new thread")

    with monkeypatch.context() as failing:
        failing.setattr(supervisor, "_place", no_thread)
        with pytest.raises(RuntimeError):
            await supervisor.reset()
    assert supervisor.store.path.exists() and (supervisor.settings, supervisor.source) == (before, "file")
    await supervisor.reset()
    assert not supervisor.store.path.exists() and (supervisor.settings, supervisor.source) == (Settings(), "environment")
    await supervisor.stop()


async def test_the_revision_counts_the_changes_of_the_settings(setup: tuple[Supervisor, Path]) -> None:
    """It changes with every new content of the settings, however it came in force, and with nothing else."""
    supervisor, _ = setup
    first = supervisor.revision
    assert supervisor.status()["settings_revision"] == first
    await supervisor.start()
    await supervisor.restart()
    await supervisor.apply(supervisor.settings)
    assert supervisor.revision == first
    await supervisor.apply(replace(supervisor.settings, interval_s=2))
    await supervisor.set_monitor_drives(lambda _: ("/dev/sdb",))
    assert supervisor.revision == first + 2
    await supervisor.reset()
    assert supervisor.status()["settings_revision"] == first + 3
    await supervisor.stop()


def test_paths_are_followed_through_every_move(setup: tuple[Supervisor, Path]) -> None:
    """The paths of a document take, one after the other, the moves made since its revision, those of two chips that swap at once."""
    supervisor, _ = setup
    path = "/sys/class/hwmon/hwmon{}/pwm1".format

    def placed(*numbers: int) -> None:
        """The fans in force were found on these hwmon numbers."""
        settings = replace(supervisor.settings, pwms=tuple(Pwm(path(number), 200, 75) for number in numbers))
        supervisor._put_in_force(supervisor.settings, settings, [], [], [])

    def followed(revision: int | None, *numbers: int) -> list[str]:
        """The paths of a document with these fans, made from the settings of that revision."""
        document = replace(supervisor.settings, pwms=tuple(Pwm(path(number), 200, 75) for number in numbers))
        return [pwm.path for pwm in supervisor._renamed(document, revision).pwms]

    supervisor.settings = replace(supervisor.settings, pwms=(Pwm(path(2), 200, 75), Pwm(path(3), 200, 75)))
    start = supervisor.revision
    placed(3, 2)  # they swap
    placed(4, 2)
    placed(4, 9)
    assert followed(start, 2, 3, 6) == [path(4), path(9), path(6)]
    assert followed(start + 1, 3, 2) == [path(4), path(9)]
    assert followed(start + 2, 4, 2) == [path(4), path(9)]
    assert followed(start + 3, 2, 3) == [path(2), path(3)] == followed(None, 2, 3)
    # A path that stood for two fans, now at two places, says nothing of either; a sensor listed twice moves as one.
    twice = replace(supervisor.settings, pwms=(Pwm(path(1), 200, 75), Pwm(path(1), 200, 75)), hwmons=(Hwmon(SENSOR),) * 2)
    apart = replace(twice, pwms=(Pwm(path(1), 200, 75), Pwm(path(8), 200, 75)), hwmons=(Hwmon(PLAIN_SENSOR),) * 2)
    assert supervisor_module._moves(twice, apart) == {SENSOR: PLAIN_SENSOR}


async def test_a_restart_never_reads_the_sample_of_the_run_before(
    tmp_path: Path, fake_sys: Path, make_script: ScriptMaker
) -> None:
    """After an apply that drops an extra sensor, the old sample is not read with the new layout.

    hddfancontrol logs the drives first and the sensors last. Read with one
    sensor fewer, the last sample of the run before makes the processor
    (72 °C) a drive; the new run has written nothing yet, so there is no
    sample at all until it does.
    """
    log = tmp_path / "templog" / "temps.jsonl"
    log.parent.mkdir()
    now = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    measures = [{"device": "sda X", "temp_celcius": 40.0}, {"device": "cpu", "temp_celcius": 72.0}]
    log.write_text(json.dumps({"time_utc": now, "measures": measures}) + "\n")
    temp_log = TempLog(log)
    store = SettingsStore(tmp_path / "config", {})
    sensor = {"path": "/sys/class/hwmon/hwmon10/temp1_input", "temp_min": 60, "temp_max": 90}
    store.save(from_dict({**CONFIG, "drives": ["/dev/sda"], "hwmons": [sensor], "drive_temp_max": 50}))
    fans = FanController(PwmWriter(fake_sys), temp_log.latest, lambda text: None, lambda: {"/dev/sda": "sda"})
    supervisor = Supervisor(
        store,
        LogBuffer(echo=False),
        log,
        fans,
        hddfancontrol=make_script("hddfancontrol", "time.sleep(60)"),
        hdidle=make_script("hd-idle", "time.sleep(60)"),
        fence_samples=temp_log.fence,
    )
    await supervisor.start()
    await supervisor.apply(from_dict({**CONFIG, "drives": ["/dev/sda"], "drive_temp_max": 50}))
    await wait_for(lambda: fans.auto.speed is not None)
    assert fans.auto.hottest is None and temp_log.latest() is None
    # The first sample of the new run counts again.
    later = (datetime.now(UTC) + timedelta(seconds=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
    with log.open("a") as handle:
        handle.write(json.dumps({"time_utc": later, "measures": measures[:1]}) + "\n")
    assert temp_log.latest() == {"time": datetime.fromisoformat(later).isoformat(), "temps": {"sda X": 40.0}}
    await supervisor.stop()


async def test_a_sample_is_counted_as_its_run_was_started(
    tmp_path: Path, fake_sys: Path, make_script: ScriptMaker, monkeypatch: pytest.MonkeyPatch
) -> None:
    """While new settings stop hddfancontrol, its last sample is still read with the sensors of that run.

    An apply puts the new settings in force, then stops the daemons, and only
    then are the samples fenced off. Counted on the new settings in between,
    the processor (72 °C) of the last sample was a drive: a false "drive hot".
    """
    log = tmp_path / "templog" / "temps.jsonl"
    log.parent.mkdir()
    temp_log = TempLog(log)
    store = SettingsStore(tmp_path / "config", {})
    sensor = {"path": "/sys/class/hwmon/hwmon10/temp1_input", "temp_min": 60, "temp_max": 90}
    doc = {**CONFIG, "drives": ["/dev/sda"], "drive_temp_max": 50}
    store.save(from_dict({**doc, "hwmons": [sensor]}))
    fans = FanController(PwmWriter(fake_sys), temp_log.latest, lambda text: None, lambda: {"/dev/sda": "sda"})
    supervisor = Supervisor(
        store,
        LogBuffer(echo=False),
        log,
        fans,
        hddfancontrol=make_script("hddfancontrol", "time.sleep(60)"),
        hdidle=make_script("hd-idle", "time.sleep(60)"),
        fence_samples=temp_log.fence,
    )
    # Before the first start, the sensors are those of the settings.
    assert len(supervisor.sensors) == 1
    await supervisor.start()
    now = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    measures = [{"device": "sda X", "temp_celcius": 40.0}, {"device": "cpu", "temp_celcius": 72.0}]
    log.write_text(json.dumps({"time_utc": now, "measures": measures}) + "\n")

    def drives() -> dict[str, float | None] | None:
        latest = temp_log.latest()
        return None if latest is None else split_sample(latest, len(supervisor.sensors))[0]

    assert drives() == {"sda X": 40.0}
    seen: list[Any] = []
    stop = supervisor.hddfancontrol.stop

    async def watched_stop() -> None:
        seen.append((supervisor.settings.hwmons, drives()))
        await stop()

    monkeypatch.setattr(supervisor.hddfancontrol, "stop", watched_stop)
    await supervisor.apply(from_dict(doc))
    # The settings had no sensor any more, and the sample of the run with one was still read as that run wrote it.
    assert seen == [((), {"sda X": 40.0})]
    assert supervisor.sensors == () and drives() is None
    monkeypatch.undo()
    await supervisor.stop()


async def test_full_speed_in_manual_control_when_hddfancontrol_ends(
    tmp_path: Path, fake_sys: Path, make_script: ScriptMaker, monkeypatch: pytest.MonkeyPatch
) -> None:
    """In manual control too, hddfancontrol ending puts every fan at full speed at once (safety_reason stale).

    Without it, a hot drive would go unseen until the stale limit,
    max(3 x interval, 120 s), even though nothing measures any more.
    """
    real = asyncio.sleep

    async def quick(delay: float) -> None:
        await real(0.01)

    monkeypatch.setattr(supervisor_module.asyncio, "sleep", quick)
    from hddfancontrol_webui import fancontrol as fancontrol_module

    monkeypatch.setattr(fancontrol_module.asyncio, "sleep", quick)
    store = SettingsStore(tmp_path / "config", {})
    store.save(from_dict({**CONFIG, "drives": ["/dev/sda"], "drive_temp_max": 50}))
    logs = LogBuffer(echo=False)
    # A sample of now, which is not old before the test ends: only the end of hddfancontrol can count.
    sample = {"time": datetime.now(UTC).isoformat(), "temps": {"sda X": 20.0}}
    fans = FanController(
        PwmWriter(fake_sys), lambda: sample, lambda text: logs.add("fan-control", text), lambda: {"/dev/sda": "sda"}
    )
    crash = make_script("crash", "time.sleep(0.3); sys.exit(3)")
    supervisor = Supervisor(store, logs, None, fans, hddfancontrol=crash, hdidle="/bin/true")
    await supervisor.set_manual(True)
    supervisor.set_pwm(PWM1, 60)
    await wait_for(lambda: fans.safety, 3)
    assert fans.safety_reason == "stale"
    assert (fake_sys / "class" / "hwmon" / "hwmon2" / "pwm1").read_text().strip() == "255"
    supervisor.hddfancontrol._on_exit = None
    await supervisor.stop()


def test_log_buffer_from_many_threads() -> None:
    """Lines added from worker threads (the hooks of Daemon) and the event loop at once each get their own number."""
    import sys
    import threading

    old = sys.getswitchinterval()
    sys.setswitchinterval(1e-6)
    try:
        logs = LogBuffer(maxlen=200_000, echo=False)
        threads = [threading.Thread(target=lambda: [logs.add("x", "line") for _ in range(20_000)]) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
    finally:
        sys.setswitchinterval(old)
    seqs = [line["seq"] for line in logs.since(0)]
    assert logs.last_seq == 160_000 and len(set(seqs)) == 160_000


@pytest.mark.parametrize("testing", [False, True])
async def test_outputs_a_killed_run_left_are_given_back_at_start(
    tmp_path: Path, fake_sys: Path, make_script: ScriptMaker, testing: bool
) -> None:
    """An output that a killed run took, and that this run does not drive, gets the chip's mode back at start.

    Otherwise it would stay in manual mode at the killed run's last value
    until a reboot: a fan taken out of the settings, or one moved by a
    slider in manual control. A PWM test asked for before the start, during
    the first sensor scan, is left alone by it: they go back at its end.
    """
    pwm2 = "/sys/class/hwmon/hwmon2/pwm2"
    enable2 = fake_sys / "class/hwmon/hwmon2/pwm2_enable"
    enable2.write_text("2\n")  # the chip drives it
    state = tmp_path / "config" / "pwm-state.json"
    boot_id = tmp_path / "boot_id"
    boot_id.write_text("boot-1\n")
    PwmWriter(fake_sys, state, boot_id).write(pwm2, 40)  # then SIGKILL: no restore
    assert enable2.read_text().strip() == "1"
    store = SettingsStore(tmp_path / "config", {})
    store.save(from_dict(CONFIG))  # drives pwm1 only
    logs = LogBuffer(echo=False)
    fans = FanController(PwmWriter(fake_sys, state, boot_id), lambda: None, lambda text: None)
    supervisor = Supervisor(
        store,
        logs,
        None,
        fans,
        hddfancontrol=make_script("hddfancontrol", FAKE_HDDFANCONTROL),
        hdidle=make_script("hd-idle", "time.sleep(60)"),
    )
    if testing:
        await supervisor.start_pwm_test([PWM1])
    await supervisor.start()
    await wait_for(lambda: not supervisor.test.running)
    assert enable2.read_text().strip() == "2"
    assert pwm2 not in json.loads(state.read_text())["outputs"]
    assert any(pwm2 in line["text"] for line in logs.since(0))
    assert not supervisor._leftovers  # the stop has nothing to do for them
    await supervisor.stop()


@pytest.mark.parametrize("restore", [True, False])
@pytest.mark.parametrize("by_hand", [False, True])
async def test_a_stop_before_the_start_gives_back_what_a_killed_run_left(
    tmp_path: Path, fake_sys: Path, make_script: ScriptMaker, restore: bool, by_hand: bool
) -> None:
    """Killed, started again and stopped during its first sensor scan: no fan stays in manual mode at the killed run's value.

    start() gives those fans back, but it comes after the scan; manual
    control, which may come before it, does not. With restore_fan_settings
    off, a fan at full speed stays there, as a stop leaves it, and the next
    run still finds the mode of its chip.
    """
    hwmon, pwm2 = fake_sys / "class/hwmon/hwmon2", "/sys/class/hwmon/hwmon2/pwm2"
    (hwmon / "pwm2_enable").write_text("2\n")
    state, boot_id = tmp_path / "config" / "pwm-state.json", tmp_path / "boot_id"
    boot_id.write_text("boot-1\n")
    killed = PwmWriter(fake_sys, state, boot_id)
    killed.write(PWM1, 40)
    killed.write(pwm2, 254)  # full speed as it87 gives it back; then SIGKILL: no restore
    store = SettingsStore(tmp_path / "config", {})
    store.save(from_dict({**CONFIG, "restore_fan_settings": restore}))
    logs = LogBuffer(echo=False)
    fans = FanController(PwmWriter(fake_sys, state, boot_id), lambda: None, lambda text: None)
    program = make_script("program", "time.sleep(60)")
    supervisor = Supervisor(store, logs, None, fans, hddfancontrol=program, hdidle=program)
    if by_hand:
        await supervisor.set_manual(True)
    await supervisor.release_fans()
    assert read(hwmon / "pwm1_enable") == "5\n"
    assert (read(hwmon / "pwm2_enable"), read(hwmon / "pwm2")) == ("2\n" if restore else "1\n", "254\n")
    assert set(json.loads(state.read_text())["outputs"]) == (set() if restore else {pwm2})
    assert any("got their mode back" in line["text"] and PWM1 in line["text"] for line in logs.since(0))
    await supervisor.stop()
    assert read(hwmon / "pwm1_enable") == "5\n"


async def test_monitored_drives_change_without_a_restart(setup: tuple[Supervisor, Path]) -> None:
    """set_monitor_drives saves the list and restarts nothing: only the monitor reads it."""
    supervisor, calls = setup
    await supervisor.start()
    await wait_for(lambda: "--fan-cmd /bin/true" in read(calls))
    runs = read(calls).count("--fan-cmd")
    await supervisor.set_monitor_drives(lambda _: ("/dev/sdb",))
    assert supervisor.settings.monitor_drives == ("/dev/sdb",)
    assert supervisor.store.load()[0].monitor_drives == ("/dev/sdb",)
    await asyncio.sleep(0.2)
    assert read(calls).count("--fan-cmd") == runs
    await supervisor.release_fans()
    assert supervisor.logs.since(0)[-1]["text"] == "Stopping: the fans are given back"
    with pytest.raises(Busy):
        await supervisor.set_monitor_drives(lambda _: ())
    await supervisor.stop()


async def test_a_drive_is_taken_off_the_list_in_force_when_its_turn_comes(setup: tuple[Supervisor, Path]) -> None:
    """Archived while new settings were being saved, a drive brought back the list of before, without those just added."""
    supervisor, _ = setup
    await supervisor.apply(replace(supervisor.settings, monitor_drives=("/dev/sda", "/dev/sdb")))
    added = replace(supervisor.settings, monitor_drives=("/dev/sda", "/dev/sdb", "/dev/sdc"))
    saving = asyncio.create_task(supervisor.apply(added))
    await asyncio.sleep(0)
    assert supervisor._lock.locked() and supervisor.settings.monitor_drives == ("/dev/sda", "/dev/sdb")
    await supervisor.set_monitor_drives(lambda drives: tuple(d for d in drives if d != "/dev/sdb"))
    await saving
    assert supervisor.settings.monitor_drives == ("/dev/sda", "/dev/sdc")
    saved = supervisor.store.path.read_text()
    with pytest.raises(SettingsError):  # the next start could not read it
        await supervisor.set_monitor_drives(lambda _: ("/etc/passwd",))
    assert supervisor.store.path.read_text() == saved
    await supervisor.stop()


async def test_recheck_says_which_fans_came_back_and_which_are_gone(
    tmp_path: Path, fake_sys: Path, fake_dev: Path, make_script: ScriptMaker, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A look that finds one more chip gone says so; a look that finds them back names only those, under their new path."""
    monkeypatch.setenv("FAKE_LOG", str(tmp_path / "calls.log"))
    # A second chip, with its own fan.
    other = fake_sys / "class/hwmon/hwmon5"
    other.mkdir()
    for name, value in {"name": "it8613", "pwm1": "100", "pwm1_enable": "2", "fan1_input": "700"}.items():
        (other / name).write_text(value + "\n")
    (fake_sys / "devices/platform/it87.2608").mkdir(parents=True)
    (other / "device").symlink_to("../../../devices/platform/it87.2608")
    pwm_b = "/sys/class/hwmon/hwmon5/pwm1"
    store = SettingsStore(tmp_path / "config", {})
    store.save(
        from_dict({**CONFIG, "pwms": [{"path": PWM1, "start": 200, "stop": 75}, {"path": pwm_b, "start": 200, "stop": 75}]})
    )
    logs = LogBuffer(echo=False)
    supervisor = Supervisor(
        store,
        logs,
        None,
        FanController(PwmWriter(fake_sys), lambda: None, lambda text: None),
        hddfancontrol=make_script("hddfancontrol", FAKE_HDDFANCONTROL),
        hdidle=make_script("hd-idle", "time.sleep(60)"),
        hardware=Hardware(fake_dev, fake_sys),
    )
    await supervisor.start()  # records both chips
    await supervisor.stop()
    other.rename(tmp_path / "gone_b")
    await supervisor.start()
    assert supervisor.missing_pwms == [pwm_b]

    def lines() -> list[str]:
        return [line["text"] for line in logs.since(0)]

    (fake_sys / "class/hwmon/hwmon2").rename(tmp_path / "gone_a")
    assert await supervisor.recheck_fans()
    assert supervisor.missing_pwms == [PWM1, pwm_b]
    assert not any("came back" in text for text in lines())
    assert any(text.endswith("is gone, they are not controlled (HFC-201): " + PWM1) for text in lines())

    (tmp_path / "gone_a").rename(fake_sys / "class/hwmon/hwmon3")
    assert await supervisor.recheck_fans()
    assert supervisor.missing_pwms == [pwm_b]
    came_back = [text for text in lines() if "came back" in text]
    assert came_back == ["The chip of these fans came back, they are controlled again: /sys/class/hwmon/hwmon3/pwm1"]
    await supervisor.stop()


async def test_a_fan_at_the_old_path_of_a_missing_one(
    tmp_path: Path, fake_sys: Path, fake_dev: Path, make_script: ScriptMaker, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A chosen fan that moves where a missing one was is controlled, and the settings are read again at the next start."""
    monkeypatch.setenv("FAKE_LOG", str(tmp_path / "calls.log"))
    hwmon = fake_sys / "class/hwmon"
    nct, it87 = "/sys/devices/platform/nct6775.656", "/sys/devices/platform/it87.2608"
    paths = {number: f"/sys/class/hwmon/hwmon{number}/pwm1" for number in (2, 3, 4, 5)}
    store = SettingsStore(tmp_path / "config", {})
    fan = {"start": 200, "stop": 75}
    store.save(
        from_dict({**CONFIG, "pwms": [{**fan, "path": paths[2], "chip": nct}, {**fan, "path": paths[3], "chip": it87}]})
    )
    labels = Labels(tmp_path / "config")
    labels.set(paths[2], "Front")
    labels.set(paths[3], "Rear")

    def make() -> Supervisor:
        """The web UI after one more boot, with the settings and labels of the disk."""
        return Supervisor(
            SettingsStore(tmp_path / "config", {}),
            LogBuffer(echo=False),
            None,
            FanController(PwmWriter(fake_sys), lambda: None, lambda text: None),
            hddfancontrol=make_script("hddfancontrol", FAKE_HDDFANCONTROL),
            hdidle=make_script("hd-idle", "time.sleep(60)"),
            hardware=Hardware(fake_dev, fake_sys),
            on_pwm_moved=labels.move,
        )

    # This boot: the it87 did not load, and the nct6775 took its number.
    (hwmon / "hwmon2").rename(hwmon / "hwmon3")
    for _ in range(2):  # the second start reads what the first one saved
        supervisor = make()
        assert supervisor.source == "file" and supervisor.store.error is None
        await supervisor.start()
        assert [(pwm.path, pwm.chip) for pwm in supervisor.settings.pwms] == [(paths[3], nct), (paths[4], it87)]
        assert supervisor.missing_pwms == [paths[4]] and supervisor.mode == "running"
        values = supervisor.fans.writer.values
        await wait_for(partial(values.__contains__, paths[3]))
        assert list(values) == [paths[3]]
        assert labels.all() == {paths[3]: "Front", paths[4]: "Rear"}
        await supervisor.stop()
    # The it87 is back, under yet another number.
    (hwmon / "hwmon5").mkdir()
    for name, value in {"name": "it8613", "pwm1": "100", "pwm1_enable": "2", "fan1_input": "700"}.items():
        (hwmon / "hwmon5" / name).write_text(value + "\n")
    (fake_sys / "devices/platform/it87.2608").mkdir(parents=True)
    (hwmon / "hwmon5" / "device").symlink_to("../../../devices/platform/it87.2608")
    supervisor = make()
    await supervisor.start()
    assert [pwm.path for pwm in supervisor.settings.pwms] == [paths[3], paths[5]] and not supervisor.missing_pwms
    assert labels.all() == {paths[3]: "Front", paths[5]: "Rear"}
    # Two fans at one path cannot be saved from outside, whatever chips they claim.
    twice = from_dict({**CONFIG, "pwms": [{**fan, "path": paths[3], "chip": nct}, {**fan, "path": paths[3], "chip": it87}]})
    with pytest.raises(SettingsError) as refused:
        await supervisor.apply(twice)
    assert [problem["code"] for problem in refused.value.problems] == ["duplicate"]
    await supervisor.stop()


async def test_settings_saved_with_two_fans_at_one_path(tmp_path: Path, fake_sys: Path, fake_dev: Path) -> None:
    """The file that 0.14.3 could save is read and put right: the fan that is there keeps the path and its name."""
    nct, it87 = "/sys/devices/platform/nct6775.656", "/sys/devices/platform/it87.2608"
    fan = {"path": PWM1, "start": 200, "stop": 75}
    (tmp_path / "config").mkdir()
    document = {**CONFIG, "pwms": [{**fan, "chip": it87}, {**fan, "chip": nct}]}
    (tmp_path / "config" / "settings.json").write_text(json.dumps(document))
    store = SettingsStore(tmp_path / "config", {})
    labels = Labels(tmp_path / "config")
    labels.set(PWM1, "Front")
    fans = FanController(PwmWriter(fake_sys), lambda: None, lambda text: None)
    supervisor = Supervisor(
        store, LogBuffer(echo=False), None, fans, hardware=Hardware(fake_dev, fake_sys), on_pwm_moved=labels.move
    )
    assert store.error is None
    settings, missing = await supervisor._placed(supervisor.settings)
    aside = "/sys/class/hwmon/hwmon3/pwm1"
    assert [(pwm.path, pwm.chip) for pwm in settings.pwms] == [(aside, it87), (PWM1, nct)] and missing == [aside]
    assert labels.all() == {PWM1: "Front"}


def test_aside_keeps_the_fans_of_a_chip_together() -> None:
    """Missing fans move only off a path that is taken, with one new number per chip and no path twice."""
    path = "/sys/class/hwmon/hwmon{}/pwm{}".format
    pwms = [
        Pwm(path(2, 1), 200, 75, "a"),
        Pwm(path(2, 2), 200, 75, "a"),
        Pwm(path(2, 3), 200, 75, "a"),
        Pwm(path(7, 1), 200, 75, "b"),
        Pwm(path(7, 1), 200, 75, "c"),
        Pwm(path(3, 1), 200, 75, "d"),
    ]
    known = {path(2, 1), path(2, 2), path(3, 1)}
    assert _aside(pwms, [0, 1, 2, 3, 4], known) == {0: path(8, 1), 1: path(8, 2), 4: path(9, 1)}
    assert _aside(pwms, [], known) == {}
    other = Pwm("ipmi:fans", 200, 75)  # no hwmon output (the experimental branch)
    assert _aside([other, pwms[0]], [1], known) == {1: path(4, 1)}


def running(name: str) -> list[asyncio.Task[Any]]:
    """The tasks of this name that still run."""
    return [task for task in asyncio.all_tasks() if task.get_name() == name and not task.done()]


@pytest.mark.parametrize("before", ["save", "restart", "manual"])
async def test_start_replaces_what_the_page_started_meanwhile(setup: tuple[Supervisor, Path], before: str) -> None:
    """The page answers during the first sensor scan: what it started is stopped by start(), never doubled."""
    supervisor, _ = setup
    if before == "save":
        await supervisor.apply(from_dict(CONFIG))
    elif before == "restart":
        await supervisor.restart()
    else:
        await supervisor.set_manual(True)
    loop = "fan-manual" if before == "manual" else "fan-control"
    assert len(running(loop)) == 1 and len(running("daemon-hddfancontrol")) == 1
    await supervisor.start()
    assert len(running(loop)) == 1 and len(running("daemon-hddfancontrol")) == 1
    await supervisor.stop()
    assert not running(loop) and not running("daemon-hddfancontrol")


async def test_a_new_try_leaves_alone_what_was_made_to_work(
    setup: tuple[Supervisor, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """After a start that failed, Restart may get the fans going: the next tries, good or bad, never stop them."""
    supervisor, _ = setup
    give_back = supervisor._give_back_leftovers

    def failing() -> None:
        raise RuntimeError("no state")

    monkeypatch.setattr(supervisor, "_give_back_leftovers", failing)
    for _ in range(2):  # nothing works yet: each try starts over
        with pytest.raises(RuntimeError):
            await supervisor.start()
        assert not supervisor.fans.active
    await supervisor.restart()
    loop = running("fan-control")
    with pytest.raises(RuntimeError):
        await supervisor.start()
    assert len(loop) == 1 and running("fan-control") == loop
    monkeypatch.setattr(supervisor, "_give_back_leftovers", give_back)
    await supervisor.start()
    assert running("fan-control") == loop
    await supervisor.start()  # a start after one that worked is a new one
    assert len(running("fan-control")) == 1 and running("fan-control") != loop
    await supervisor.stop()


async def test_only_the_final_stop_leaves_the_fans_at_full_speed(setup: tuple[Supervisor, Path], fake_sys: Path) -> None:
    """With restore_fan_settings off, a fan taken out of the settings still goes back to its chip."""
    supervisor, _ = setup
    alone = {**CONFIG, "restore_fan_settings": False}
    await supervisor.apply(from_dict(alone))
    await wait_for(lambda: PWM1 in supervisor.fans.writer.values)
    await supervisor.apply(from_dict({**alone, "pwms": []}))
    assert (fake_sys / "class/hwmon/hwmon2/pwm1_enable").read_text() == "5\n"
    await supervisor.stop()


async def test_start_after_the_fans_were_given_back_does_nothing(setup: tuple[Supervisor, Path], fake_sys: Path) -> None:
    """A try that comes while the web UI stops leaves the fans at full speed with restore_fan_settings off."""
    supervisor, _ = setup
    await supervisor.apply(from_dict({**CONFIG, "restore_fan_settings": False}))
    await wait_for(lambda: PWM1 in supervisor.fans.writer.values)
    await supervisor.release_fans()
    assert supervisor.logs.since(0)[-1]["text"] == "Stopping: the fans are left at full speed"
    chip = fake_sys / "class/hwmon/hwmon2"
    assert (chip / "pwm1").read_text().strip() == "255" and (chip / "pwm1_enable").read_text().strip() == "1"
    await supervisor.start()
    assert (chip / "pwm1").read_text().strip() == "255" and (chip / "pwm1_enable").read_text().strip() == "1"
    assert not supervisor.fans.active and not running("place-watch")
    await supervisor.stop()


async def test_start_leaves_a_pwm_test_alone(setup: tuple[Supervisor, Path]) -> None:
    """A PWM test asked during the first sensor scan goes on: the fan control starts at its end, once."""
    supervisor, _ = setup
    await supervisor.start_pwm_test([PWM1])
    await supervisor.start()
    assert supervisor.test.running and not supervisor.fans.active
    await wait_for(lambda: not supervisor.test.running and supervisor.fans.active)
    assert supervisor.test.results[PWM1]["status"] == "done"
    assert len(running("fan-control")) == 1 and len(running("daemon-hddfancontrol")) == 1
    await supervisor.stop()


async def test_cancel_while_the_pwm_test_ends(setup: tuple[Supervisor, Path], monkeypatch: pytest.MonkeyPatch) -> None:
    """A cancel that comes while the end of the test waits for its watch does not skip giving the outputs back."""
    supervisor, _ = setup
    waiting = asyncio.Event()
    real = supervisor_module.cancel_and_wait

    async def slow(task: asyncio.Task[Any]) -> None:
        if task.get_name() == "pwm-test-watch":
            waiting.set()
            await asyncio.sleep(0.2)
        await real(task)

    monkeypatch.setattr(supervisor_module, "cancel_and_wait", slow)
    await supervisor.start()
    await supervisor.start_pwm_test([PWM1])
    await asyncio.wait_for(waiting.wait(), 5)
    await supervisor.cancel_pwm_test()
    await wait_for(lambda: not supervisor.test.running and supervisor.fans.active)
    await supervisor.stop()


async def test_a_pwm_test_whose_watch_ends_badly(setup: tuple[Supervisor, Path], monkeypatch: pytest.MonkeyPatch) -> None:
    """Whatever the watch did at the end of the test, the outputs are given back and the fans are under control again."""
    supervisor, _ = setup
    real = supervisor_module.cancel_and_wait

    async def bad(task: asyncio.Task[Any]) -> None:
        await real(task)
        if task.get_name() == "pwm-test-watch":
            raise RuntimeError("the watch is broken")

    monkeypatch.setattr(supervisor_module, "cancel_and_wait", bad)
    await supervisor.start_pwm_test([PWM1])
    await wait_for(lambda: not supervisor.test.running and supervisor.fans.active)
    told = "ERROR: the watch of the PWM test failed (HFC-227): RuntimeError('the watch is broken')"
    assert told in [line["text"] for line in supervisor.logs.since(0)]
    await supervisor.stop()


@pytest.mark.parametrize("change", ["chip", "page", "test"])
async def test_a_restart_that_fails_with_nobody_there_is_tried_again(
    tmp_path: Path, fake_sys: Path, fake_dev: Path, make_script: ScriptMaker, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    """The web UI also restarts by itself: a chip that moved, a page that was closed, the end of a PWM test.

    When that fails, by an error that nobody expects, the fans must not stay
    without control until somebody presses Restart.
    """
    monkeypatch.setenv("FAKE_LOG", str(tmp_path / "calls.log"))
    store = SettingsStore(tmp_path / "config", {})
    store.save(from_dict(CONFIG))
    fans = FanController(PwmWriter(fake_sys), lambda: None, lambda text: None)
    supervisor = Supervisor(
        store,
        LogBuffer(echo=False),
        None,
        fans,
        hddfancontrol=make_script("hddfancontrol", FAKE_HDDFANCONTROL),
        hdidle=make_script("hd-idle", "time.sleep(60)"),
        hardware=Hardware(fake_dev, fake_sys),
        manual_timeout=0.1,
        manual_watch_period=0.02,
        place_period=0.1,
    )
    start, failures = supervisor._start_measuring, 0

    async def failing(settings: Any) -> None:
        nonlocal failures
        if failures < 2:
            failures += 1
            raise RuntimeError("can't start new thread")
        await start(settings)

    await supervisor.start()
    try:
        path = PWM1
        if change == "page":
            await supervisor.set_manual(True)
        elif change == "test":
            await supervisor.start_pwm_test([PWM1])
        monkeypatch.setattr(supervisor, "_start_measuring", failing)
        if change == "chip":
            await wait_for(lambda: PWM1 in fans.writer.values)
            (fake_sys / "class/hwmon/hwmon2").rename(fake_sys / "class/hwmon/hwmon7")
            fans._write_failed(PWM1, OSError(2, "No such file or directory"))
            path = "/sys/class/hwmon/hwmon7/pwm1"
        await wait_for(lambda: failures == 2 and fans.mode == "curve" and path in fans.writer.values)
        assert supervisor.mode == "running" and not supervisor.test.running and not supervisor.manual
        assert len(running("fan-control")) == 1 and len(running("daemon-hddfancontrol")) == 1
        texts = [line["text"] for line in supervisor.logs.since(0)]
        # Said by whoever asked for the start, once by the look that tries again, and when it works.
        assert sum("can't start new thread" in text for text in texts) == (1 if change == "chip" else 2)
        assert texts.count("The start of fan control works again") == 1
    finally:
        await supervisor.stop()


async def test_a_pwm_test_is_over_whatever_its_end_meets(
    setup: tuple[Supervisor, Path], fake_sys: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The outputs cannot be given back at once: the test must not count as running for good, which refuses every change."""
    supervisor, _ = setup
    restore, failed = supervisor.fans.writer.restore, []

    def failing() -> None:
        if len(failed) < 2:  # at the end of the test, and once more when it has the lock
            failed.append(True)
            raise RuntimeError("can't start new thread")
        restore()

    await supervisor.start_pwm_test([PWM1])
    monkeypatch.setattr(supervisor.fans.writer, "restore", failing)
    await wait_for(lambda: len(failed) == 2 and not supervisor.test.running)
    assert supervisor.test.finished_at and supervisor.test.current is None
    assert read(fake_sys / "class/hwmon/hwmon2/pwm1_enable") == "1\n"
    assert await supervisor.recheck_fans()  # the next look: it gives the output back, and starts the control
    assert supervisor.fans.active and supervisor.mode == "running"
    await supervisor.stop()
    assert read(fake_sys / "class/hwmon/hwmon2/pwm1_enable") == "5\n"


async def test_a_pwm_test_cancelled_as_it_begins_gives_its_output_back(
    setup: tuple[Supervisor, Path], fake_sys: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Taking the output writes on the disk of /config, which may be slow: a cancel meanwhile must not come before its end.

    Given back first and taken after that, the output would stay in manual
    mode at its last value, with nobody to drive it.
    """
    supervisor, _ = setup
    take = supervisor.fans.writer.take

    def slow(path: str) -> None:
        time.sleep(0.3)
        take(path)

    monkeypatch.setattr(supervisor.fans.writer, "take", slow)
    pwm2 = PWM1.replace("pwm1", "pwm2")  # not one of the settings, whose control would take it anyway
    enable = fake_sys / "class/hwmon/hwmon2/pwm2_enable"
    enable.write_text("2\n")
    await supervisor.start_pwm_test([pwm2])
    await asyncio.sleep(0.1)
    await supervisor.cancel_pwm_test()
    await asyncio.sleep(0.4)
    assert read(enable) == "2\n" and pwm2 not in supervisor.fans.writer._saved
    assert supervisor.test.results[pwm2]["status"] == "cancelled" and supervisor.fans.active
    await supervisor.stop()


async def test_a_pwm_test_cancelled_as_an_output_ends(setup: tuple[Supervisor, Path], monkeypatch: pytest.MonkeyPatch) -> None:
    """The cancel comes just then (a drive got hot, the stop): it counts, and the next output is not tested to its end."""
    supervisor, _ = setup
    other = PWM1.replace("pwm1", "pwm2")

    async def test_one(path: str, _log: Any) -> None:
        supervisor.test.results[path] = {"status": "done" if path == other else "running"}
        assert supervisor._test_task is not None
        if path == other:
            asyncio.get_running_loop().call_soon(supervisor._test_task.cancel)
        else:
            await asyncio.sleep(60)

    monkeypatch.setattr(supervisor, "_test_one", test_one)
    await supervisor.start_pwm_test([other, PWM1])
    await wait_for(lambda: not supervisor.test.running)
    assert [supervisor.test.results[path]["status"] for path in (other, PWM1)] == ["done", "cancelled"]
    await supervisor.stop()


@pytest.mark.parametrize(
    ("err", "error", "line"),
    [
        (
            RuntimeError("can't start new thread"),
            'RuntimeError("can\'t start new thread")',
            "ERROR: the test of {} failed (HFC-228): ",
        ),
        (
            OSError(22, "Invalid argument"),
            "[Errno 22] Invalid argument",
            "Cannot put {} in manual mode (HFC-228): ",
        ),  # its chip refuses
    ],
)
async def test_a_pwm_test_goes_on_after_an_output_that_fails(
    setup: tuple[Supervisor, Path], monkeypatch: pytest.MonkeyPatch, err: Exception, error: str, line: str
) -> None:
    """An error fails the test of one output, which does not stay "running", and not that of the others."""
    supervisor, _ = setup
    take = supervisor.fans.writer.take

    def failing(path: str) -> None:
        if path != PWM1:
            raise err
        take(path)

    monkeypatch.setattr(supervisor.fans.writer, "take", failing)
    other = PWM1.replace("pwm1", "pwm2")
    await supervisor.start_pwm_test([other, PWM1])
    await wait_for(lambda: not supervisor.test.running)
    assert supervisor.test.results[other] == {"status": "failed", "error": error}
    assert supervisor.test.results[PWM1]["status"] == "done"
    assert line.format(other) + error in [entry["text"] for entry in supervisor.logs.since(0)]
    await supervisor.stop()


@pytest.mark.parametrize("failed", ["watch", "test", "daemon"])
async def test_the_fans_are_given_back_at_the_stop_whatever_failed_before(
    setup: tuple[Supervisor, Path], fake_sys: Path, monkeypatch: pytest.MonkeyPatch, failed: str
) -> None:
    """An error of the rest does not leave the fans in manual mode at their last value, with nobody to drive them."""
    supervisor, _ = setup
    mode = fake_sys / "class/hwmon/hwmon2/pwm1_enable"
    await supervisor.start()
    await supervisor.set_manual(True)
    supervisor.set_pwm(PWM1, 40)

    async def failing() -> None:
        raise RuntimeError("broken")

    with monkeypatch.context() as broken:
        if failed == "watch":
            await supervisor._stop_watches()
            supervisor._manual_watch = asyncio.create_task(failing())
            await asyncio.sleep(0)
        elif failed == "test":
            broken.setattr(supervisor, "cancel_pwm_test", failing)
        else:
            await supervisor.hdidle.stop()
            broken.setattr(supervisor.hdidle, "stop", failing)
        with pytest.raises(RuntimeError, match="broken"):
            await (supervisor.stop() if failed == "daemon" else supervisor.release_fans())
        assert read(mode) == "5\n"
        with pytest.raises(RuntimeError, match="broken"):
            await supervisor.stop()
    await wait_for(lambda: not running("daemon-hddfancontrol"))
    assert read(mode) == "5\n"


def test_a_loop_that_closes_as_a_daemon_starts_leaves_no_program(make_script: ScriptMaker) -> None:
    """As that of a test that fails then: it cancels every task at once, and must still end."""
    logs, pids = LogBuffer(echo=False), []
    # Written once: the one before may still be starting, and a program that starts cannot be written.
    steady = make_script("steady", "time.sleep(60)")

    async def fails(turns: int | None) -> None:
        daemon = Daemon("x", steady, logs)
        daemon.start([])
        if turns is None:
            await wait_for(lambda: daemon.pid is not None)
        for _ in range(turns or 0):
            await asyncio.sleep(0.005)
        pids.append(daemon.pid)

    for turns in (0, 1, 2, 3, 4, 5, None):
        asyncio.run(fails(turns))
    for thread in threading.enumerate():
        if thread.name == "program":
            thread.join(10)
            assert not thread.is_alive()
    assert pids[0] is None and pids[-1] is not None  # cancelled before, and after, it started


async def test_a_daemon_is_tried_again_after_any_error(make_script: ScriptMaker, monkeypatch: pytest.MonkeyPatch) -> None:
    """Not only one of the system: no thread to start the program is a RuntimeError."""
    real, spawn, failures = asyncio.sleep, supervisor_module.start_program, []

    async def quick(_: float) -> None:
        await real(0.01)

    async def failing(*args: Any, **options: Any) -> Any:
        if len(failures) < 2:
            failures.append(True)
            raise RuntimeError("can't start new thread")
        return await spawn(*args, **options)

    logs = LogBuffer(echo=False)
    daemon = Daemon("x", make_script("steady", "time.sleep(60)"), logs)
    monkeypatch.setattr(supervisor_module.asyncio, "sleep", quick)
    monkeypatch.setattr(supervisor_module, "start_program", failing)
    daemon.start([])
    await wait_for(lambda: daemon.pid is not None)
    assert daemon.state == "running" and daemon.restarts == 2
    assert any("can't start new thread" in line["text"] for line in logs.since(0))
    await daemon.stop()
