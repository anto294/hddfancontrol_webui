"""Recording the history and refreshing the SMART data."""

from __future__ import annotations

import asyncio
import contextlib
import json
import shutil
import sqlite3
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from hddfancontrol_webui import monitor as monitor_module
from hddfancontrol_webui.alerts import Alerts
from hddfancontrol_webui.hardware import Drive, Hardware
from hddfancontrol_webui.history import History
from hddfancontrol_webui.monitor import LATE_SECONDS, Monitor
from hddfancontrol_webui.settings import Pwm, Settings, from_dict
from hddfancontrol_webui.templog import TempLog

DRIVE = "/dev/disk/by-id/ata-ST4000VN006-3CW104_ZW627CWW"
RECENT = (datetime.now(UTC) - timedelta(hours=1)).isoformat()


def make_monitor(tmp_path: Path, fake_sys: Path, fake_dev: Path, settings: Settings, reader: Any = None) -> Monitor:
    """A monitor on the fake trees with a temperature log."""
    log = tmp_path / "temps.jsonl"
    log.write_text(
        json.dumps(
            {
                "time_utc": (datetime.now(UTC) - timedelta(minutes=1)).isoformat(),
                "measures": [{"device": "sda", "temp_celcius": 40.0}, {"device": "sdb", "temp_celcius": None}],
            }
        )
        + "\n"
    )
    history = History(tmp_path / "history.db")
    kwargs = {"smart_reader": reader} if reader else {}
    return Monitor(history, TempLog(log), Hardware(fake_dev, fake_sys), lambda: settings, **kwargs)


def test_record_once(tmp_path: Path, fake_sys: Path, fake_dev: Path) -> None:
    """Temperatures are stored once per sample; fan PWM and RPM every time."""
    monitor = make_monitor(tmp_path, fake_sys, fake_dev, Settings())
    assert monitor.record_once() == 1 + 3  # sda, then pwm1 %, pwm1 RPM, pwm2 %
    assert monitor.record_once() == 3
    data = monitor.history.query(24 * 365)
    kinds = {(s["kind"], s["name"]) for s in data["series"]}
    # sda is kept under its wwn- name, which a reboot does not change.
    assert ("temp", "/dev/disk/by-id/wwn-0x5000c500e0000001") in kinds
    assert ("rpm", "/sys/class/hwmon/hwmon2/pwm1") in kinds
    assert not any(kind == "temp" and "sdb" in name for kind, name in kinds)
    monitor.history.close()


def test_the_history_is_written_as_often_as_the_settings_say(
    tmp_path: Path, fake_sys: Path, fake_dev: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """At the first look, then every history_write_s; one that fails is tried again at the next look, and loses no sample."""
    clock = {"look": 0}
    monkeypatch.setattr(
        monitor_module,
        "time",
        SimpleNamespace(monotonic=lambda: 1000 + 30.05 * clock["look"], time=lambda: 30 * clock["look"]),
    )
    monitor = make_monitor(tmp_path, fake_sys, fake_dev, Settings())
    flush, tried, full = monitor.history.flush, [], {"disk": False}

    def noted() -> None:
        tried.append(clock["look"])
        if full["disk"]:
            raise sqlite3.OperationalError("database or disk is full")
        flush()

    monkeypatch.setattr(monitor.history, "flush", noted)

    def looks(number: int, seconds: int) -> list[int]:
        """The looks of the next ones that wrote, or tried to, counted from the last one."""
        monitor._settings = lambda: Settings(history_write_s=seconds)
        first = clock["look"]
        tried.clear()
        for _ in range(number):
            clock["look"] += 1
            with contextlib.suppress(sqlite3.OperationalError):
                monitor.record_once()
        return [look - first for look in tried]

    assert looks(21, 300) == [1, 11, 21]
    assert looks(3, 30) == [1, 2, 3]  # new settings hold from the next look
    assert looks(121, 3600) == [120]
    assert looks(9, 300) == [9]
    full["disk"] = True
    assert looks(12, 300) == [10, 11, 12]
    full["disk"] = False
    assert looks(12, 300) == [1, 11]
    monitor.history._aside = tmp_path / "history.db.corrupt-1"  # samples of a damaged file to take over: they do not wait
    assert looks(3, 3600) == [1]
    rpm = next(
        series
        for series in monitor.history.query(24, now=30 * clock["look"], max_points=10**6)["series"]
        if series["kind"] == "rpm"
    )
    assert [ts for ts, _ in rpm["points"]] == [30 * look for look in range(1, clock["look"] + 1)]
    monitor.history.close()


async def test_smart_reads_only_monitored_drives(tmp_path: Path, fake_sys: Path, fake_dev: Path) -> None:
    """Only the monitored drives are read and shown; nothing is read when none is."""
    read: list[str] = []

    async def reader(device: str) -> dict[str, Any]:
        read.append(device)
        return {"status": "ok"}

    settings = from_dict({"drives": ["nvme"], "monitor_drives": [DRIVE]})
    monitor = make_monitor(tmp_path, fake_sys, fake_dev, settings, reader)
    monitor.history.save_smart("/dev/disk/by-id/ata-Old", {"status": "ok"})
    smart = await monitor.refresh_smart()
    assert list(smart) == [DRIVE]
    assert read == [DRIVE]
    monitor._settings = Settings
    smart = await monitor.refresh_smart()
    assert smart == {} and read == [DRIVE]
    monitor.history.close()


async def test_refresh_smart_keeps_data_of_sleeping_drives(tmp_path: Path, fake_sys: Path, fake_dev: Path) -> None:
    """A drive asleep at the refresh keeps its last data, marked as asleep."""
    answers = [{"status": "ok", "model": "X"}, {"status": "standby"}]

    async def reader(device: str) -> dict[str, Any]:
        return answers.pop(0)

    monitor = make_monitor(tmp_path, fake_sys, fake_dev, from_dict({"drives": [DRIVE]}), reader)
    first = await monitor.refresh_smart()
    assert first[DRIVE]["status"] == "ok"
    second = await monitor.refresh_smart()
    assert second[DRIVE]["model"] == "X" and second[DRIVE]["asleep"] is True
    assert second[DRIVE]["time"] == first[DRIVE]["time"]
    monitor.history.close()


async def test_a_drive_just_added_is_read_without_waiting_for_the_schedule(
    tmp_path: Path, fake_sys: Path, fake_dev: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Whoever has just added one looks for it in the Drives tab, where it was not until the next run, hours later."""
    other, third = "/dev/disk/by-id/nvme-Samsung_980_S64", "/dev/disk/by-id/ata-Third"
    read: list[str] = []

    async def reader(device: str) -> dict[str, Any]:
        read.append(device)
        return {"status": "standby"} if device == third else {"status": "ok"}

    monitored = {"now": (DRIVE,)}
    monitor = make_monitor(tmp_path, fake_sys, fake_dev, Settings(), reader)
    monitor._settings = lambda: Settings(monitor_drives=monitored["now"], smart_schedule="0 0 1 1 *")
    looks = iter(
        [(DRIVE,), (DRIVE,), (DRIVE, other), (DRIVE, other), (DRIVE, other, third), (DRIVE, third), (DRIVE, other, third)]
    )
    seen: list[tuple[list[str], int]] = []

    async def next_look(_: float) -> None:
        seen.append((read.copy(), monitor.smart_readings))
        read.clear()
        try:
            monitored["now"] = next(looks)
        except StopIteration:
            raise asyncio.CancelledError from None

    monkeypatch.setattr(monitor_module.asyncio, "sleep", next_look)
    with pytest.raises(asyncio.CancelledError):
        await monitor._smart_loop()
    # The first look reads them all, the others only what is new: what was read before is known when it comes back.
    assert seen[1:] == [([DRIVE], 1), ([], 1), ([other], 2), ([], 2), ([third], 3), ([], 3), ([], 3)]

    # A drive whose reading cannot be kept is not read at every look, but it is when it was taken out and added again.
    monitor.history.forget_smart({DRIVE})
    monkeypatch.setattr(monitor, "_save_smart", lambda *args: None)
    monitored["now"] = (DRIVE, other)
    await monitor.read_new_drives()
    await monitor.read_new_drives()
    assert read == [other]
    monitored["now"] = (DRIVE,)
    await monitor.read_new_drives()
    monitored["now"] = (DRIVE, other)
    await monitor.read_new_drives()
    await monitor.read_new_drives()
    assert read == [other, other]
    monitor.history.close()


async def test_a_drive_that_sleeps_at_every_run_is_read_once_it_works(
    tmp_path: Path, fake_sys: Path, fake_dev: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One that is used for an hour a night would never be read again, and fail unseen. Nothing is asked while it sleeps."""
    stat = fake_sys / "class/block/sda/stat"
    read: list[str] = []
    answer: dict[str, Any] = {"status": "ok", "reallocated_sectors": 0}

    async def reader(device: str) -> dict[str, Any]:
        assert device == DRIVE
        read.append(device)
        return dict(answer)

    def used(sectors: int) -> None:
        stat.write_text(f"1 0 {sectors - 8} 9 1 0 8 9 0 9 9\n")

    monitored = {"now": (DRIVE,)}
    monitor = make_monitor(tmp_path, fake_sys, fake_dev, Settings(), reader)
    monitor._settings = lambda: Settings(monitor_drives=monitored["now"], smart_schedule="0 0 1 1 *")
    used(1000)
    await monitor.refresh_smart()
    await monitor.read_woken_drives()
    assert len(read) == 1  # it was awake
    answer = {"status": "standby"}
    await monitor.refresh_smart()
    for sectors, readings in ((1000, 2), (1063, 2), (1064, 3), (1127, 3), (5000, 4)):  # awake for a moment, twice
        used(sectors)
        await monitor.read_woken_drives()
        assert len(read) == readings, sectors
    assert monitor.smart()[DRIVE]["asleep"] is True
    answer = {"status": "warning", "reallocated_sectors": 8, "warnings": ["reallocated_sectors"]}
    used(9000)
    await monitor.read_woken_drives()
    data = monitor.smart()[DRIVE]
    assert len(read) == 5 and data["reallocated_sectors"] == 8 and "asleep" not in data
    used(99000)
    await monitor.read_woken_drives()
    assert len(read) == 5  # the next time is that of the schedule
    # Put back after it was taken out, it counts from 0 again. One that is gone, or not monitored any more, is not read.
    answer = {"status": "standby"}
    await monitor.refresh_smart()
    stat.unlink()
    await monitor.read_woken_drives()
    assert len(read) == 6
    used(500)
    await monitor.read_woken_drives()
    assert len(read) == 7
    # Nobody knows what it had read by then: it is read as soon as the kernel counts.
    stat.unlink()
    await monitor.refresh_smart()
    await monitor.read_woken_drives()
    assert len(read) == 8
    used(1)
    await monitor.read_woken_drives()
    assert len(read) == 9
    used(9000)
    monitored["now"] = ()
    await monitor.read_woken_drives()
    monitored["now"] = (DRIVE,)
    await monitor.read_woken_drives()
    assert len(read) == 9
    # The loop looks every minute.
    await monitor.refresh_smart()
    looks: list[int] = []

    async def next_look(_: float) -> None:
        looks.append(len(read))
        used(9000 + 1000 * len(looks))
        if len(looks) == 4:
            raise asyncio.CancelledError

    monkeypatch.setattr(monitor_module.asyncio, "sleep", next_look)
    with pytest.raises(asyncio.CancelledError):
        await monitor._smart_loop()
    assert looks == [10, 11, 12, 13]
    monitor.history.close()


async def test_smart_reading_in_the_background(tmp_path: Path, fake_sys: Path, fake_dev: Path) -> None:
    """refresh_smart_soon reads once at a time, logs a failure, and stop() ends a reading under way."""
    lines: list[str] = []
    release = asyncio.Event()

    async def reader(device: str) -> dict[str, Any]:
        await release.wait()
        raise RuntimeError("smartctl broken")

    monitor = make_monitor(tmp_path, fake_sys, fake_dev, from_dict({"drives": [DRIVE]}), reader)
    monitor._log = lines.append
    assert not monitor.smart_refreshing
    monitor.refresh_smart_soon()
    first = monitor._smart_task
    monitor.refresh_smart_soon()
    assert monitor._smart_task is first and monitor.smart_refreshing
    release.set()
    assert first is not None
    await asyncio.wait_for(first, 5)  # the reading ends, with its error logged
    assert not monitor.smart_refreshing and any("smartctl broken" in line for line in lines)
    release.clear()
    monitor.refresh_smart_soon()
    await asyncio.sleep(0)
    await monitor.stop()
    assert monitor._smart_task is not None and monitor._smart_task.cancelled()

    async def broken() -> None:
        raise RuntimeError("no history")

    monitor.refresh_smart = broken
    monitor.refresh_smart_soon()
    await monitor._smart_task
    assert lines[-1] == "ERROR: cannot read the SMART data (HFC-411): RuntimeError('no history')"
    monitor.history.close()


async def test_loops_start_and_stop(tmp_path: Path, fake_sys: Path, fake_dev: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The background loops record, purge, read SMART and stop cleanly."""
    real = asyncio.sleep

    async def quick(_: float) -> None:
        await real(0.01)

    calls: list[str] = []

    async def reader(device: str) -> dict[str, Any]:
        calls.append(device)
        return {"status": "ok"}

    async def selftests() -> list[tuple[str, str]]:
        calls.append("self-tests")
        return []

    monkeypatch.setattr(monitor_module.asyncio, "sleep", quick)
    monitor = make_monitor(tmp_path, fake_sys, fake_dev, from_dict({"drives": [DRIVE]}), reader)
    lines: list[str] = []
    monitor._log = lines.append
    monkeypatch.setattr(monitor, "run_selftests", selftests)
    monitor.start()
    async with asyncio.timeout(10):
        # Each loop has done its work once; the line is the one of the temperatures.
        while not {DRIVE, "self-tests"} <= set(calls) or not any(line.startswith("controlled: sda") for line in lines):
            await real(0.01)
    await monitor.stop()
    assert monitor.history.query(24 * 365)["series"]
    monitor.history.close()

    idle = make_monitor(tmp_path / "b", fake_sys, fake_dev, from_dict({"smart_schedule": ""}), reader)
    calls.clear()
    idle.start()
    await real(0.05)
    await idle.stop()
    idle.history.close()
    assert calls == []


@pytest.fixture(autouse=True)
def _dirs(tmp_path: Path) -> None:
    """Directories the second monitor needs."""
    (tmp_path / "b").mkdir()


def test_temperature_summary(tmp_path: Path, fake_sys: Path, fake_dev: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """One line with the controlled drives, the chosen fans and the drives only monitored."""
    other = "/dev/disk/by-id/nvme-Other"
    link = fake_dev / "disk/by-id/nvme-Other"
    link.symlink_to("../../nvme0n1")
    settings = from_dict(
        {
            "drives": [DRIVE, "/dev/disk/by-id/ata-Second"],
            "monitor_drives": [DRIVE, other],
            "pwms": [{"path": "/sys/class/hwmon/hwmon2/pwm1", "start": 200, "stop": 75}],
        }
    )
    lines: list[str] = []
    monitor = make_monitor(tmp_path, fake_sys, fake_dev, settings)
    monitor._log = lines.append
    monitor.history.save_smart(other, {"status": "ok", "temperature": 38})
    monitor.record_once()
    summary = monitor.summary()
    assert summary is not None
    assert summary[1] == (
        "controlled: sda 40°C, sdb asleep (hottest sda 40°C) | fans: pwm1 50% 812 RPM | monitored (SMART): nvme-Other 38°C"
    )
    # A fan that changes its speed changes the line, and the hottest drive is named whatever the order.
    path = settings.pwms[0].path
    monitor._fans[path] = (60.0, 812)
    faster = monitor.summary()
    assert faster is not None and faster[0] != summary[0]
    monitor._fans[path] = (50.2, 812)
    with monkeypatch.context() as patch:  # nor does it take more than another temperature, or a drive that falls asleep
        for temps in ({"sda": 41.0, "sdb": None}, {"sda": None, "sdb": None}):
            sample = {"time": datetime.now(UTC).isoformat(), "temps": temps}
            patch.setattr(monitor.temp_log, "latest", lambda sample=sample: sample)
            other_line = monitor.summary()
            assert other_line is not None and other_line[0] != summary[0]
    monitor._fans[path] = (60.0, 812)
    with monkeypatch.context() as patch:
        temps = {"sda A": 40.0, "sdb B": 44.0, "sdc C": 31.0}
        sample = {"time": datetime.now(UTC).isoformat(), "temps": temps}
        patch.setattr(monitor.temp_log, "latest", lambda: sample)
        warm = monitor.summary()
        assert warm is not None and "sdc 31°C (hottest sdb 44°C)" in warm[1]
        # hddfancontrol hangs: the line said the same temperatures for as long, as if they were those of now.
        since = datetime.now() - timedelta(seconds=monitor_module.FRESH_SAMPLE_SECONDS + 5)
        sample["time"] = since.astimezone().isoformat()
        old = monitor.summary()
        assert old is not None and old[0] != warm[0]
        assert old[1].startswith(f"controlled: not measured since {since:%Y-%m-%d %H:%M} | fans: ")
    monitor._fans[path] = (50.2, 812)
    # One that is gone keeps its last data, but it is not at that temperature now.
    link.unlink()
    without = monitor.summary()
    assert without is not None and without[1].endswith("| monitored (SMART): nvme-Other gone") and without[0] != summary[0]

    clock = {"now": 1000.0}
    monkeypatch.setattr(monitor_module.time, "monotonic", lambda: clock["now"])
    monitor._log_summary(summary)
    monitor._log_summary(summary)
    assert len(lines) == 1  # nothing changed
    clock["now"] += monitor_module.TEMPS_HEARTBEAT
    monitor._log_summary(summary)
    assert len(lines) == 2  # still alive
    monitor._log_summary(((("sda", 41),), "changed"))
    assert lines[-1] == "changed"
    monitor._log_summary(None)
    assert len(lines) == 3

    (tmp_path / "empty").mkdir()
    empty = make_monitor(tmp_path / "empty", fake_sys, fake_dev, Settings())
    assert empty.summary() is None
    empty.history.close()
    monitor.history.close()


async def test_loops_survive_errors(tmp_path: Path, fake_sys: Path, fake_dev: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A failing database or SMART read is logged once; the loops go on, and the alerts still run."""
    real = asyncio.sleep

    async def quick(_: float) -> None:
        await real(0.01)

    async def reader(device: str) -> dict[str, Any]:
        raise RuntimeError("smartctl broke")

    async def keep_awake(_: frozenset[str]) -> None:
        raise RuntimeError("no hd-idle")

    monkeypatch.setattr(monitor_module.asyncio, "sleep", quick)
    lines: list[str] = []
    monitor = make_monitor(tmp_path, fake_sys, fake_dev, from_dict({"drives": [DRIVE]}), reader)
    monitor._log = lines.append
    monitor._keep_awake = keep_awake
    updates: list[Any] = []

    class FakeAlerts:
        active: dict[str, Any] = {}

        async def update(self, conditions: Any) -> None:
            updates.append(conditions)

    monitor.alerts = FakeAlerts()  # type: ignore[assignment]  # only update and active are used
    broken = {"on": True}
    flush = monitor.history.flush

    def failing_flush() -> None:
        if broken["on"]:
            raise OSError("disk full")
        flush()

    monkeypatch.setattr(monitor.history, "flush", failing_flush)

    async def until(check: Callable[[], bool]) -> None:
        # Not a fixed pause: a slow CI runner gets up to 5 s.
        for _ in range(500):
            if check():
                return
            await real(0.01)

    monitor.start()
    await until(lambda: any("SMART refresh failed" in line for line in lines) and len(updates) > 2)
    assert all(not task.done() for task in monitor._tasks)
    assert sum("recording failed" in line for line in lines) == 1
    assert sum("SMART refresh failed" in line for line in lines) == 1
    assert sum("reading the SMART data of ata-ST4000VN006-3CW104_ZW627CWW failed" in line for line in lines) == 1
    assert len(updates) > 1  # the alerts ran although recording failed
    broken["on"] = False
    await until(lambda: any("recording works again" in line for line in lines))
    assert any("recording works again" in line for line in lines)
    await monitor.stop()
    monitor.history.close()


async def test_a_drive_that_is_gone_keeps_its_last_smart_data(tmp_path: Path, fake_sys: Path, fake_dev: Path) -> None:
    """The next reading wrote an error over them: what the drive said last, and what archiving it is meant to keep."""
    typed = "/dev/disk/by-id/ata-NEVER_SEEN"
    read: list[str] = []

    async def reader(device: str) -> dict[str, Any]:
        read.append(device)
        known = device == DRIVE
        return (
            {"status": "ok", "model": "M", "power_on_hours": 7}
            if known
            else {"status": "error", "messages": ["No such device"]}
        )

    monitor = make_monitor(tmp_path, fake_sys, fake_dev, from_dict({"monitor_drives": [DRIVE, typed]}), reader)
    await monitor.refresh_smart()
    before = monitor.smart()[DRIVE]
    link = fake_dev / DRIVE.removeprefix("/dev/")
    link.unlink()
    monitor._under_test[DRIVE] = (0.0, 0.0)
    read.clear()
    await monitor.refresh_smart()
    assert read == [] and monitor.smart()[DRIVE] == before and before["power_on_hours"] == 7
    assert monitor.smart()[typed]["status"] == "error"  # one that was never there was asked once, and it says why
    assert monitor.smart_view()[DRIVE]["missing"] is True and DRIVE not in monitor._under_test
    # Without any drive in /dev nothing says that it is gone: it is asked, and the answer is kept.
    monitor.hardware = Hardware(tmp_path / "nothing", fake_sys)
    read.clear()
    await monitor.refresh_smart()
    assert read == [DRIVE, typed]
    monitor.history.close()


async def test_one_drive_never_keeps_the_others_from_being_read(tmp_path: Path, fake_sys: Path, fake_dev: Path) -> None:
    """A reading that ends with an error nobody expects (an answer of smartctl like no other) is that drive's alone.

    It ended the round: the drives after it were not read, and one that
    began to fail raised no alert.
    """
    odd, failing = DRIVE, "/dev/disk/by-id/nvme-Samsung_980_S64"
    broken = {"on": True}

    async def reader(device: str) -> dict[str, Any]:
        if device == odd and broken["on"]:
            raise AttributeError("'NoneType' object has no attribute 'get'")
        return {"status": "failing" if device == failing else "ok", "model": "M"}

    lines: list[str] = []
    monitor = make_monitor(tmp_path, fake_sys, fake_dev, from_dict({"monitor_drives": [odd, failing]}), reader)
    monitor._log = lines.append
    await monitor.refresh_smart()
    await monitor.refresh_smart()
    assert {device: data["status"] for device, data in monitor.smart().items()} == {odd: "error", failing: "failing"}
    assert {kind for kind, _ in monitor.conditions({}).values()} == {"smart_error", "smart_failing"}
    assert [line for line in lines if "failed" in line] == [
        f"ERROR: reading the SMART data of {Path(odd).name} failed, trying again (HFC-904): "
        "AttributeError: 'NoneType' object has no attribute 'get'"
    ]
    broken["on"] = False
    await monitor.refresh_smart()
    assert monitor.smart()[odd]["status"] == "ok"
    assert lines[-1] == f"reading the SMART data of {Path(odd).name} works again"
    monitor.history.close()


async def test_smart_schedule_change_applies_at_once(
    tmp_path: Path, fake_sys: Path, fake_dev: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """SMART is read at start, then at the runs of smart_schedule; a new expression applies at the next check."""
    real = asyncio.sleep
    start = time.mktime((2026, 11, 17, 0, 0, 30, 0, 0, -1))
    clock = {"now": start}

    async def tick(_: float) -> None:
        clock["now"] += 60
        await real(0.005)

    reads: list[float] = []

    async def reader(device: str) -> dict[str, Any]:
        reads.append(clock["now"])
        return {"status": "ok"}

    monkeypatch.setattr(monitor_module.asyncio, "sleep", tick)
    # Only the monitor's clock: the event loop keeps the real one.
    fake_time = type("FakeTime", (), {"time": staticmethod(lambda: clock["now"])})
    monkeypatch.setattr(monitor_module, "time", fake_time)
    settings = {"value": from_dict({"drives": [DRIVE], "smart_schedule": "@yearly"})}
    monitor = make_monitor(tmp_path, fake_sys, fake_dev, settings["value"], reader)
    monitor._settings = lambda: settings["value"]
    task = asyncio.create_task(monitor._smart_loop())
    while not reads:
        await real(0.005)
    assert reads == [start + 60]
    settings["value"] = from_dict({"drives": [DRIVE], "smart_schedule": "0 * * * *"})
    while len(reads) < 2:
        await real(0.005)
    task.cancel()
    assert reads[1] == start + 3600  # the first check after 01:00
    monitor.history.close()


def test_summary(tmp_path: Path, fake_sys: Path, fake_dev: Path) -> None:
    """The summary is due at the runs of its expression, never at the first look, and lists drives, fans and alerts."""
    from hddfancontrol_webui.alerts import Alerts

    def local(day: int, hour: int) -> float:
        return time.mktime((2026, 11, day, hour, 0, 0, 0, 0, -1))

    pwm = "/sys/class/hwmon/hwmon2/pwm1"
    settings = from_dict(
        {
            "drives": [DRIVE],
            "pwms": [{"path": pwm, "start": 200, "stop": 75}],
            "notify_url": "https://x.example/",
            "notify_summary": "0 9 * * *",
        }
    )
    monitor = make_monitor(tmp_path, fake_sys, fake_dev, settings)
    monitor.alerts = Alerts(lambda: settings, lambda _: None)
    monitor.alerts.raised = [(local(16, 13), "drive_hot"), (local(17, 13), "drive_hot")]  # the first is of the day before
    monitor.history.record(int(local(17, 12)), [("rpm", "/sys/class/hwmon/hwmon2/pwm2", 700.0)])  # not a chosen fan
    monitor.history.record(int(local(17, 12)), [("temp", "/dev/disk/by-id/wwn-0x5000c500e0000001", 41.0), ("rpm", pwm, 900.0)])
    monitor.history.record(
        int(local(17, 13)), [("temp", "/dev/disk/by-id/wwn-0x5000c500e0000001", 45.0), ("rpm", pwm, 1100.0)]
    )
    monitor.history.save_smart(DRIVE, {"status": "warning"})
    assert monitor.summary_due(local(17, 10)) is None  # first look: only recorded
    assert monitor.summary_due(local(17, 11)) is None  # same day
    due = monitor.summary_due(local(18, 9) + 1800)
    assert due == local(18, 9)
    text = monitor.build_summary(due)
    assert text.splitlines()[0] == "hddfancontrol: from 2026-11-17 09:00 to 2026-11-18 09:00"
    assert "ST4000VN006 (sda): highest 45 °C, average 43 °C" in text  # a NAS often has several of one model
    assert "pwm1: 1000 RPM on average" in text and "Alerts: 1 raised, 0 still active" in text and "700" not in text
    assert "SMART: 0 OK, 1 to check, 0 failing" in text
    model = fake_sys / "class/block/sda/device/model"
    model.unlink()
    assert "\nsda: highest 45 °C" in monitor.build_summary(due)
    gone = "/dev/disk/by-id/ata-GONE"
    monitor.history.save_smart(gone, {"status": "ok"})  # what it said last, before it went
    monitor._settings = lambda: from_dict({**settings.to_dict(), "monitor_drives": [DRIVE, gone]})
    assert "SMART: 0 OK, 1 to check, 0 failing" in monitor.build_summary(due)
    monitor._settings = lambda: from_dict({**settings.to_dict(), "notify_summary": ""})
    assert monitor.summary_due(local(19, 10)) is None
    # A new expression starts over: only recorded at the first look.
    monitor._settings = lambda: from_dict({**settings.to_dict(), "notify_summary": "0 10 * * *"})
    assert monitor.summary_due(local(19, 11)) is None
    assert monitor.summary_due(local(20, 11)) == local(20, 10)
    monitor.history.close()


async def test_a_drive_under_a_self_test_is_kept_awake(tmp_path: Path, fake_sys: Path, fake_dev: Path) -> None:
    """From the start of its test, read again every SELFTEST_POLL, until a reading finds the test over: that one is kept."""
    other = "/dev/disk/by-id/nvme-Samsung_980_S64"
    settings = from_dict({"drives": [DRIVE], "monitor_drives": [DRIVE, other], "selftest_long": "0 3 18 * *"})
    answers: dict[str, dict[str, Any]] = {DRIVE: {"status": "ok", "testing": True}, other: {"status": "ok", "testing": False}}
    reads: list[str] = []
    told: list[set[str]] = []

    async def reader(device: str) -> dict[str, Any]:
        reads.append(device)
        return dict(answers[device])

    async def selftest(device: str, kind: str) -> dict[str, Any]:
        return {"status": "started" if device == DRIVE else "error", "messages": ["unsupported"]}

    async def keep_awake(drives: frozenset[str]) -> None:
        told.append(set(drives))

    monitor = make_monitor(tmp_path, fake_sys, fake_dev, settings, reader)
    monitor._selftest, monitor._keep_awake = selftest, keep_awake
    began = time.mktime((2026, 11, 18, 3, 0, 0, 0, 0, -1))
    assert await monitor.run_selftests(began) == [(DRIVE, "long")]
    assert told == [{DRIVE}] and reads == []
    await monitor.follow_selftests(began + monitor_module.SELFTEST_POLL - 1)
    assert reads == [] and told[-1] == {DRIVE}
    # Longer than LONG_TEST_GUARD: a drive of 30 TB needs a day and a half.
    for hours in (1, 20, 30):
        await monitor.follow_selftests(began + hours * 3600)
        assert reads == [DRIVE] and told[-1] == {DRIVE}
        reads.clear()
    answers[DRIVE] = {"status": "ok", "testing": False, "selftest": {"passed": True, "running": False}}
    await monitor.follow_selftests(began + 31 * 3600)
    assert reads == [DRIVE] and told[-1] == set()
    assert monitor.smart()[DRIVE]["selftest"]["passed"] is True
    # Nothing is read any more.
    await monitor.follow_selftests(began + 40 * 3600)
    assert reads == [DRIVE] and told[-1] == set()
    monitor.history.close()


async def test_a_self_test_started_elsewhere_is_seen_by_a_reading(tmp_path: Path, fake_sys: Path, fake_dev: Path) -> None:
    """TrueNAS may start one: any reading that sees it keeps the drive awake. A drive asleep, or not monitored, runs none."""
    settings = from_dict({"drives": [DRIVE], "monitor_drives": [DRIVE]})
    answer: dict[str, Any] = {"status": "ok", "testing": True}
    told: list[set[str]] = []

    async def reader(device: str) -> dict[str, Any]:
        return dict(answer)

    async def keep_awake(drives: frozenset[str]) -> None:
        told.append(set(drives))

    monitor = make_monitor(tmp_path, fake_sys, fake_dev, settings, reader)
    monitor._keep_awake = keep_awake
    await monitor.refresh_smart()
    assert told == [{DRIVE}]
    answer = {"status": "standby"}
    await monitor.refresh_smart()
    assert told[-1] == set()
    assert monitor.smart()[DRIVE]["asleep"] is True and monitor.smart()[DRIVE]["testing"] is False
    # Not monitored any more: nobody reads it.
    answer = {"status": "ok", "testing": True}
    await monitor.refresh_smart()
    assert told[-1] == {DRIVE}
    settings = from_dict({"drives": [DRIVE], "monitor_drives": []})
    monitor._settings = lambda: settings
    await monitor.follow_selftests()
    assert told[-1] == set()
    monitor.history.close()


async def test_a_drive_that_always_reports_a_test_sleeps_again(tmp_path: Path, fake_sys: Path, fake_dev: Path) -> None:
    """Some old drives say forever that a test is running: after SELFTEST_MAX they are spun down, and read as the others."""
    settings = from_dict({"drives": [DRIVE], "monitor_drives": [DRIVE]})
    testing = True
    reads: list[str] = []
    told: list[set[str]] = []

    async def reader(device: str) -> dict[str, Any]:
        reads.append(device)
        return {"status": "ok", "testing": testing}

    async def keep_awake(drives: frozenset[str]) -> None:
        told.append(set(drives))

    monitor = make_monitor(tmp_path, fake_sys, fake_dev, settings, reader)
    monitor._keep_awake = keep_awake
    began = 1_700_000_000.0
    await monitor._read_drives([DRIVE], began)
    await monitor.follow_selftests(began + monitor_module.SELFTEST_MAX - 1)
    assert told[-1] == {DRIVE} and len(reads) == 2
    late = began + monitor_module.SELFTEST_MAX
    await monitor.follow_selftests(late)
    await monitor.follow_selftests(late + 86400)
    assert told[-1] == set() and len(reads) == 2
    await monitor._read_drives([DRIVE], late + 86400)  # a reading of smart_schedule, which says the same
    assert told[-1] == set()
    # The next one says that no test runs: a new test counts again.
    testing = False
    await monitor._read_drives([DRIVE], late + 2 * 86400)
    testing = True
    await monitor._read_drives([DRIVE], late + 3 * 86400)
    assert told[-1] == {DRIVE}
    monitor.history.close()


async def test_a_drive_under_test_that_cannot_be_read(tmp_path: Path, fake_sys: Path, fake_dev: Path) -> None:
    """A reading that fails says nothing: the drive is kept awake for a day at most. An error alone is no test."""
    settings = from_dict({"drives": [DRIVE], "monitor_drives": [DRIVE]})

    async def reader(device: str) -> dict[str, Any]:
        return {"status": "error", "messages": ["timeout"]}

    monitor = make_monitor(tmp_path, fake_sys, fake_dev, settings, reader)
    await monitor.refresh_smart()
    assert monitor._under_test == {}
    monitor._under_test[DRIVE] = (1000.0, 1000.0)
    await monitor.follow_selftests(1000.0 + 23 * 3600)
    assert DRIVE in monitor._under_test
    await monitor.follow_selftests(1000.0 + 25 * 3600)
    assert monitor._under_test == {}
    monitor.history.close()


async def test_a_stop_ends_the_loop_whatever_fails_then(tmp_path: Path, fake_sys: Path, fake_dev: Path) -> None:
    """An error of the alerts took the place of the cancellation: the loop went on, and the stop waited until the web UI was killed."""
    monitor = make_monitor(tmp_path, fake_sys, fake_dev, from_dict({"drives": [DRIVE]}))
    monitor.alerts = Alerts(lambda: from_dict({}), lambda _: None)
    loop, recording = asyncio.get_running_loop(), asyncio.Event()

    def slow() -> int:
        loop.call_soon_threadsafe(recording.set)
        time.sleep(0.2)
        return 0

    def failing(status: dict[str, Any], now: float | None = None) -> dict[str, Any]:
        raise RuntimeError("can't start new thread")

    monitor.record_once = slow  # type: ignore[method-assign]
    monitor.conditions = failing  # type: ignore[method-assign]
    monitor.start()
    await recording.wait()
    async with asyncio.timeout(10):
        await monitor.stop()
    monitor.history.close()


async def test_a_recording_that_fails_is_told_after_the_alerts(tmp_path: Path, fake_sys: Path, fake_dev: Path) -> None:
    """The alerts have their turn also when nothing can be recorded; when they fail too, the log can show both errors."""
    monitor = make_monitor(tmp_path, fake_sys, fake_dev, from_dict({"drives": [DRIVE]}))
    monitor.alerts = Alerts(lambda: from_dict({}), lambda _: None)
    looks: list[dict[str, Any]] = []

    def full() -> int:
        raise OSError("no space left on device")

    def conditions(status: dict[str, Any], now: float | None = None) -> dict[str, Any]:
        looks.append(status)
        if len(looks) > 1:
            raise RuntimeError("can't start new thread")
        return {}

    monitor.record_once = full  # type: ignore[method-assign]
    monitor.conditions = conditions  # type: ignore[method-assign]
    with pytest.raises(OSError, match="no space"):
        await monitor._record_step()
    with pytest.raises(RuntimeError, match="new thread") as both:
        await monitor._record_step()
    assert len(looks) == 2 and isinstance(both.value.__context__, OSError)
    monitor.history.close()


async def test_a_self_test_outlives_a_restart_of_the_web_ui(
    tmp_path: Path, fake_sys: Path, fake_dev: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first round of the SMART loop looks at a drive whose long test began less than a day ago, whatever the schedule."""
    settings = from_dict({"drives": [DRIVE], "monitor_drives": [DRIVE], "smart_schedule": ""})
    told: list[set[str]] = []

    async def reader(device: str) -> dict[str, Any]:
        return {"status": "ok", "testing": True}

    async def keep_awake(drives: frozenset[str]) -> None:
        told.append(set(drives))

    monitor = make_monitor(tmp_path, fake_sys, fake_dev, settings, reader)
    monitor._keep_awake = keep_awake
    monitor.history.set_meta(f"selftest_long_started_{DRIVE}", str(time.time() - 2 * 86400))
    await monitor._recall_selftests()
    assert monitor._under_test == {}  # two days ago: over by now, or seen by the next reading
    monitor._recalled.clear()
    monitor.history.set_meta(f"selftest_long_started_{DRIVE}", str(time.time() - 3600))
    monkeypatch.setattr(monitor_module, "SMART_CHECK_PERIOD", 0.01)
    task = asyncio.create_task(monitor._smart_loop())
    for _ in range(200):
        if told:
            break
        await asyncio.sleep(0.02)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert told[0] == {DRIVE}
    monitor.history.close()


async def test_a_self_test_outlives_a_drive_that_is_not_monitored_for_a_while(
    tmp_path: Path, fake_sys: Path, fake_dev: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Taken out of the settings and put back during a long test, the drive was spun down until the next SMART reading."""
    monitored = from_dict({"drives": [DRIVE], "monitor_drives": [DRIVE], "smart_schedule": ""})
    left_out = from_dict({"drives": [DRIVE], "monitor_drives": [], "smart_schedule": ""})
    reads: list[str] = []
    told: list[set[str]] = []

    async def reader(device: str) -> dict[str, Any]:
        reads.append(device)
        return {"status": "ok", "testing": True}

    async def keep_awake(drives: frozenset[str]) -> None:
        told.append(set(drives))

    monitor = make_monitor(tmp_path, fake_sys, fake_dev, monitored, reader)
    monitor._keep_awake = keep_awake
    monitor.history.set_meta(f"selftest_long_started_{DRIVE}", str(time.time() - 3600))
    monkeypatch.setattr(monitor_module, "SMART_CHECK_PERIOD", 0.01)
    task = asyncio.create_task(monitor._smart_loop())
    for settings, awake in ((monitored, {DRIVE}), (left_out, set()), (monitored, {DRIVE})):
        monitor._settings = lambda settings=settings: settings
        for _ in range(200):
            if told and told[-1] == awake:
                break
            await asyncio.sleep(0.02)
        assert told[-1] == awake
    rounds = len(told)
    for _ in range(200):
        if len(told) >= rounds + 5:
            break
        await asyncio.sleep(0.02)
    # Each time it says whether the test still goes on, and then it is not asked at every round.
    assert len(told) >= rounds + 5 and reads == [DRIVE] * 2
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    monitor._settings = lambda: left_out  # taken out in the middle of a round
    await monitor.follow_selftests()
    monitor._settings = lambda: monitored  # and back before the next one
    await monitor._recall_selftests()
    await monitor.follow_selftests()
    assert told[-2:] == [set(), {DRIVE}]
    monitor.history.close()


async def test_summary_is_sent_once(tmp_path: Path, fake_sys: Path, fake_dev: Path) -> None:
    """A due summary goes to the alerts once, and is recorded."""
    sent: list[str] = []
    settings = from_dict({"drives": [DRIVE], "notify_url": "https://x.example/", "notify_summary": "0 9 * * 1"})
    monitor = make_monitor(tmp_path, fake_sys, fake_dev, settings)

    class FakeAlerts:
        raised: list[Any] = []
        active: dict[str, Any] = {}

        def send_summary(self, text: str) -> None:
            sent.append(text)

    monitor.alerts = FakeAlerts()  # type: ignore[assignment]  # only what the summary uses
    monitor.history.set_meta("summary_last", "0 9 * * 1|0")
    await monitor._send_summary()
    await monitor._send_summary()
    assert len(sent) == 1 and sent[0].startswith("hddfancontrol: from ")
    monitor.history.close()


async def test_settings_saved_while_a_summary_is_made(tmp_path: Path, fake_sys: Path, fake_dev: Path) -> None:
    """Without a schedule any more, making it failed with an error in the log; with another one, the next came at once."""
    before = from_dict({"drives": [DRIVE], "notify_url": "https://x.example/", "notify_summary": "0 9 * * 1"})
    for schedule in ("", "* * * * *"):
        monitor = make_monitor(tmp_path, fake_sys, fake_dev, before)
        sent: list[str] = []
        monitor.alerts = Alerts(lambda: before, lambda _: None)
        monitor.alerts.send_summary = sent.append  # type: ignore[method-assign]
        monitor.history.set_meta("summary_last", "0 9 * * 1|0")
        after = from_dict({**before.to_dict(), "notify_summary": schedule})
        build = monitor.build_summary

        def saved_meanwhile(*args: Any, build: Any = build, monitor: Any = monitor, after: Any = after) -> str:
            monitor._settings = lambda: after
            return str(build(*args))

        monitor.build_summary = saved_meanwhile  # type: ignore[method-assign]
        await monitor._send_summary()
        assert len(sent) == 1 and sent[0].startswith("hddfancontrol: from ")
        assert (monitor.history.get_meta("summary_last") or "").startswith("0 9 * * 1|")
        await monitor._send_summary()  # the new schedule begins at its next run
        assert len(sent) == 1
        monitor.history.close()


async def test_selftests_follow_their_schedule(tmp_path: Path, fake_sys: Path, fake_dev: Path) -> None:
    """Self-tests start at the runs of their expressions, for a few hours; a sleeping drive is tried later."""
    other = "/dev/disk/by-id/nvme-Samsung_980_S64"
    calls: list[tuple[str, str]] = []
    asleep = {DRIVE}

    async def selftest(device: str, kind: str) -> dict[str, Any]:
        calls.append((device, kind))
        if device in asleep:
            return {"status": "standby"}
        return (
            {"status": "started"}
            if kind == "short"
            else {"status": "error", "messages": ["unsupported"]} if device == other else {"status": "started"}
        )

    settings = from_dict(
        # 18 November 2026 is a Wednesday.
        {"drives": [DRIVE], "monitor_drives": [DRIVE, other], "selftest_short": "0 3 * * wed", "selftest_long": "0 3 18 * *"}
    )
    monitor = make_monitor(tmp_path, fake_sys, fake_dev, settings)
    monitor._selftest = selftest
    lines: list[str] = []
    monitor._log = lines.append

    def local(day: int, hour: int) -> float:
        return time.mktime((2026, 11, day, hour, 0, 0, 0, 0, -1))

    assert await monitor.run_selftests(local(17, 12)) == [] and calls == []  # nothing due
    # Due: DRIVE sleeps; the other cannot run a long test, so its short one starts.
    assert await monitor.run_selftests(local(18, 3)) == [(other, "short")]
    assert any("cannot start the SMART long self-test" in line for line in lines)
    # DRIVE wakes up: its long test starts, and its short test waits for it.
    asleep.clear()
    calls.clear()
    assert await monitor.run_selftests(local(18, 3) + 60) == [(DRIVE, "long")]
    assert (DRIVE, "short") not in calls
    # Past SELFTEST_GRACE nothing is due.
    calls.clear()
    assert await monitor.run_selftests(local(19, 3)) == [] and calls == []
    # The next Wednesday the short tests are due again; DRIVE's long test was 7 days ago, so its short one runs.
    assert sorted(await monitor.run_selftests(local(25, 3))) == sorted([(DRIVE, "short"), (other, "short")])
    monitor.history.close()


async def test_one_drive_never_keeps_the_others_from_their_self_tests(tmp_path: Path, fake_sys: Path, fake_dev: Path) -> None:
    """An error at the first drive ended the round: for hours the others had no test, and nobody followed those under way."""
    other = "/dev/disk/by-id/nvme-Samsung_980_S64"
    calls: list[str] = []
    lines: list[str] = []
    odd = {DRIVE}

    async def selftest(device: str, kind: str) -> dict[str, Any]:
        calls.append(device)
        if device in odd:
            raise ValueError("an answer that nobody expects")
        return {"status": "started"}

    settings = from_dict({"drives": [DRIVE], "monitor_drives": [DRIVE, other], "selftest_short": "0 3 * * *"})
    monitor = make_monitor(tmp_path, fake_sys, fake_dev, settings)
    monitor._selftest, monitor._log = selftest, lines.append
    now = time.mktime((2026, 11, 18, 3, 0, 0, 0, 0, -1))
    assert await monitor.run_selftests(now) == [(other, "short")]
    assert await monitor.run_selftests(now + 60) == [] and calls == [DRIVE, other, DRIVE]
    assert sum("ERROR" in line for line in lines) == 1
    odd.clear()
    assert await monitor.run_selftests(now + 120) == [(DRIVE, "short")]  # it was tried again every minute
    monitor.history.close()


async def test_a_long_self_test_that_begins_at_a_stop_is_known_to_the_next_run(
    tmp_path: Path, fake_sys: Path, fake_dev: Path
) -> None:
    """Its times were saved one after the other: a stop in between left a test that nobody knew of, and the drive was spun down."""
    loop, saving, go_on = asyncio.get_running_loop(), asyncio.Event(), threading.Event()

    async def selftest(device: str, kind: str) -> dict[str, Any]:
        return {"status": "started"}

    settings = from_dict({"drives": [DRIVE], "monitor_drives": [DRIVE], "selftest_long": "0 3 * * *"})
    monitor = make_monitor(tmp_path, fake_sys, fake_dev, settings)
    monitor._selftest, save = selftest, monitor.history.set_meta

    def slowly(key: str, value: str) -> None:
        loop.call_soon_threadsafe(saving.set)
        go_on.wait(10)
        save(key, value)

    monitor.history.set_meta = slowly  # type: ignore[method-assign]
    now = time.mktime((2026, 11, 18, 3, 0, 0, 0, 0, -1))
    task = asyncio.create_task(monitor.run_selftests(now))
    await saving.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    go_on.set()
    for key in (f"selftest_long_{DRIVE}", f"selftest_long_started_{DRIVE}"):
        for _ in range(200):
            if monitor.history.get_meta(key) is not None:
                break
            await asyncio.sleep(0.01)
        assert monitor.history.get_meta(key) == str(now)
    monitor.history.close()


async def test_what_has_run_is_known_without_a_thread_to_save_it(
    tmp_path: Path, fake_sys: Path, fake_dev: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The summary went out again at the next look, and the drive of a test just begun was spun down."""
    sent: list[str] = []
    started: list[str] = []
    to_thread, threads = asyncio.to_thread, {"left": True}

    async def selftest(device: str, kind: str) -> dict[str, Any]:
        started.append(kind)
        return {"status": "started"}

    async def a_thread(func: Any, *args: Any) -> Any:
        if not threads["left"] and func.__name__.startswith("_save"):
            raise RuntimeError("can't start new thread")
        return await to_thread(func, *args)

    schedules = {"selftest_long": "0 3 * * *", "notify_summary": "0 3 * * *", "notify_url": "https://x.example/"}
    settings = from_dict({"drives": [DRIVE], "monitor_drives": [DRIVE], **schedules})
    monitor = make_monitor(tmp_path, fake_sys, fake_dev, settings)
    monitor._selftest = selftest
    monitor.alerts = Alerts(lambda: settings, lambda _: None)
    monitor.alerts.send_summary = sent.append  # type: ignore[method-assign]
    monitor.history.set_meta("summary_last", "0 3 * * *|0")
    now = time.mktime((2026, 11, 18, 3, 1, 0, 0, 0, -1))
    monkeypatch.setattr(time, "time", lambda: now)
    monkeypatch.setattr(monitor_module.asyncio, "to_thread", a_thread)
    threads["left"] = False
    for job in (monitor._send_summary, monitor.run_selftests):
        with pytest.raises(RuntimeError, match="new thread"):
            await job()
        await job()
    assert len(sent) == 1 and started == ["long"] and set(monitor._under_test) == {DRIVE}
    monitor.tidy()
    assert monitor._runs_unsaved == {} and monitor.history.get_meta(f"selftest_long_started_{DRIVE}") == str(time.time())
    monitor.history.close()


def test_a_fan_on_an_i2c_bus_with_another_number_is_the_same(tmp_path: Path, fake_sys: Path, fake_dev: Path) -> None:
    """It is read, and what is known of its wear is not thrown away, as it is when another chip has its path; only then."""
    monitor = make_monitor(tmp_path, fake_sys, fake_dev, Settings())
    pwm, link = "/sys/class/hwmon/hwmon2/pwm1", fake_sys / "class/hwmon/hwmon2/device"
    device = fake_sys / "devices/pci0000:00/0000:00:1f.4"
    chosen = Pwm(pwm, 200, 75, chip="/sys/devices/pci0000:00/0000:00:1f.4/i2c-7/7-002e")
    monitor._fans = {pwm: (50.0, 900)}
    since, read = [], []
    for now, chip in enumerate(("i2c-0/0-002e", "i2c-3/3-002e", "i2c-3/3-002f", "i2c-1/1-002f"), 100):
        shutil.rmtree(device, ignore_errors=True)
        (device / chip).mkdir(parents=True)
        link.unlink()
        link.symlink_to(device / chip)
        since.append(monitor._fan_since(pwm, now))
        read.append(monitor._reading(chosen)[1])
    assert since == [0, 0, 102, 102] and read == [900, 900, None, None]
    # Its device has a second bus: from now on the chip has the name of its own in place of the number.
    for bus, name in (("i2c-1", "port 0"), ("i2c-2", "port 2")):
        (device / bus).mkdir(exist_ok=True)
        (device / bus / "name").write_text(f"SMBus {name}\n")
    assert monitor.hardware.chip_of(pwm) == "/sys/devices/pci0000:00/0000:00:1f.4/i2c-SMBus_port_0/002f"
    assert monitor._fan_since(pwm, 104) == 102
    monitor.history.close()


def test_the_history_keeps_a_drive_under_a_name_of_its_own() -> None:
    """Not that of the LVM volume on it, which is the first in order and goes with the volume."""
    lvm, own = "/dev/disk/by-id/lvm-pv-uuid-3Hq0aB", "/dev/disk/by-id/nvme-Samsung_980_S64"
    assert Monitor._stable_name(Drive("nvme0n1", ids=[own, lvm])) == own
    assert Monitor._stable_name(Drive("nvme0n1", ids=[lvm])) == lvm


async def test_nobody_is_called_for_what_is_only_late_at_a_start(tmp_path: Path, fake_sys: Path, fake_dev: Path) -> None:
    """At a boot a drive, or the module of a chip, may come after the web UI: an urgent message said gone, and the next back."""
    late, pwm, sensor = "/dev/disk/by-id/ata-LATE", "/sys/class/hwmon/hwmon2/pwm1", "/sys/class/hwmon/hwmon9/temp1_input"
    settings = from_dict(
        {"drives": [DRIVE, late], "monitor_drives": [late], "pwms": [{"path": pwm, "start": 200, "stop": 75}]}
    )
    status = {"mode": "running", "missing_pwms": [pwm], "missing_hwmons": [sensor], "missing_drives": [late]}
    gone = {"fans_missing", "sensors_missing", f"missing:{late}"}
    monitor = make_monitor(tmp_path, fake_sys, fake_dev, settings)
    monitor.start()
    began = monitor._started_at
    await monitor.stop()
    assert set(monitor.conditions(status, began + LATE_SECONDS - 1)) == set()
    assert set(monitor.conditions(status, began + LATE_SECONDS + 1)) == gone
    monitor.history.close()


async def test_a_smart_reading_that_fails_is_tried_again_in_a_minute(
    tmp_path: Path, fake_sys: Path, fake_dev: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With a weekly schedule one moment without a thread cost a week, while the log said that it was tried again."""
    failing, looks, done = {"gone": True}, {"left": 5}, []

    async def reader(device: str) -> dict[str, Any]:
        done.append(looks["left"])
        return {"status": "ok"}

    async def next_look(_: float) -> None:
        looks["left"] -= 1
        failing["gone"] = looks["left"] == 4
        if not looks["left"]:
            raise asyncio.CancelledError

    settings = from_dict({"drives": [DRIVE], "monitor_drives": [DRIVE], "smart_schedule": "0 0 1 1 *"})
    monitor = make_monitor(tmp_path, fake_sys, fake_dev, settings, reader)
    gone = monitor.gone

    def fails(devices: Any) -> set[str]:
        if failing["gone"]:
            raise RuntimeError("can't start new thread")
        return gone(devices)

    monitor.gone = fails  # type: ignore[method-assign]
    monkeypatch.setattr(monitor_module.asyncio, "sleep", next_look)
    with pytest.raises(asyncio.CancelledError):
        await monitor._smart_loop()
    assert done == [3]  # at the second look, and then not before its next run
    # One that is new, too.
    monitor.history.forget_smart(set())
    monitor._smart_known, failing["gone"] = None, True
    with pytest.raises(RuntimeError):
        await monitor.read_new_drives()
    failing["gone"] = False
    await monitor.read_new_drives()
    assert len(done) == 2
    monitor.history.close()


async def test_what_has_run_does_not_run_again_on_a_full_disk(
    tmp_path: Path, fake_sys: Path, fake_dev: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Where nothing can be written the summary goes out once each time it is due, and a self-test starts once."""
    sent: list[str] = []
    started: list[str] = []
    lines: list[str] = []

    async def sender(url: str, fmt: str, text: str, urgent: bool) -> None:
        sent.append(text)

    async def selftest(device: str, kind: str) -> dict[str, Any]:
        started.append(kind)
        return {"status": "started"}

    def local(day: int, hour: int, minute: int = 0) -> float:
        return time.mktime((2026, 11, day, hour, minute, 0, 0, 0, -1))

    async def looks(day: int, hour: int) -> None:
        for minute in range(5):
            now = local(day, hour, minute)
            monkeypatch.setattr(time, "time", partial(float, now))
            await monitor._send_summary()
            await monitor.run_selftests()

    schedules = {"selftest_short": "0 3 * * *", "selftest_long": "0 4 18 * *", "notify_summary": "0 9 * * *"}
    settings = from_dict({"monitor_drives": [DRIVE], "notify_url": "http://192.0.2.1/x", **schedules})
    monitor = make_monitor(tmp_path, fake_sys, fake_dev, settings)
    monitor._selftest, monitor._log = selftest, lines.append
    history = monitor.history
    monitor.alerts = Alerts(monitor._settings, lambda _: None, sender, store=history)
    history._disk.call(lambda: history._db.execute("PRAGMA query_only=ON"))
    await looks(17, 3)  # the first one only takes the time of the summary
    await looks(17, 9)
    await looks(18, 3)
    assert started == ["short", "short"]
    await looks(18, 4)
    await looks(18, 5)
    assert started == ["short", "short", "long"]
    await looks(18, 9)
    await monitor.alerts.flush()
    assert [text.splitlines()[0] for text in sent] == [
        f"hddfancontrol: from 2026-11-{day - 1} 09:00 to 2026-11-{day} 09:00" for day in (17, 18)
    ]
    error = "ERROR: saving the times of the summary and the self-tests failed, trying again (HFC-904): OperationalError: "
    assert lines[:1] == [error + "attempt to write a readonly database"] and sum("ERROR" in line for line in lines) == 1
    # Room again: they are saved within the hour, for the next start of the web UI.
    history._disk.call(lambda: history._db.execute("PRAGMA query_only=OFF"))
    assert history.get_meta("summary_last") is None
    monitor.tidy()
    assert history.get_meta("summary_last") == f"0 9 * * *|{local(18, 9)}" and monitor._runs_unsaved == {}
    assert history.get_meta(f"selftest_long_started_{DRIVE}") == str(local(18, 4))
    assert lines[-1] == "saving the times of the summary and the self-tests works again"
    # The times of a drive that is deleted go with it.
    monitor._runs_unsaved[f"selftest_short_{DRIVE}"] = "1"
    monitor.forget_drive(DRIVE)
    assert monitor._last_run(f"selftest_short_{DRIVE}") is None
    await monitor.alerts.stop()
    history.close()


async def test_smart_data_that_cannot_be_saved_count(tmp_path: Path, fake_sys: Path, fake_dev: Path) -> None:
    """On a full disk every drive is read all the same: one that fails raises its alert, and the page shows it."""
    other = "/dev/disk/by-id/nvme-Samsung_980_S64"
    ok = {"status": "ok", "warnings": [], "reallocated_sectors": 0}
    answers = {DRIVE: ok, other: ok}
    lines: list[str] = []

    async def reader(device: str) -> dict[str, Any]:
        return dict(answers[device])

    settings = from_dict({"monitor_drives": [DRIVE, other]})
    monitor = make_monitor(tmp_path, fake_sys, fake_dev, settings, reader)
    monitor._log = lines.append
    history = monitor.history
    before = (await monitor.refresh_smart())[other]["time"]

    def full(state: str) -> None:
        history._disk.call(lambda: history._db.execute(f"PRAGMA query_only={state}"))

    full("ON")
    answers.update({DRIVE: {"status": "failing", "warnings": [], "reallocated_sectors": 9}, other: {"status": "standby"}})
    for _ in range(2):
        data = await monitor.refresh_smart()
    assert data[DRIVE]["status"] == "failing" and data[DRIVE]["time"] >= before
    assert (data[other]["status"], data[other]["asleep"], data[other]["time"]) == ("ok", True, before)
    assert monitor.conditions({})[f"smart:{DRIVE}"][0] == "smart_failing"
    view = monitor.smart_view()
    assert view[DRIVE]["reallocated_sectors"] == 9 and view[DRIVE]["health"]["risk"] == "high"
    assert "missing" not in monitor.smart()[DRIVE] and "health" not in monitor.smart()[DRIVE]
    assert len(lines) == 1 and lines[0].startswith("ERROR: saving the SMART data failed, trying again (HFC-904): ")
    assert history.smart()[DRIVE]["status"] == "ok" and history.smart_history(DRIVE)["reallocated_sectors"][0][1] == 0
    # Room again: the next reading is saved, with its counters in the trend.
    full("OFF")
    await monitor.refresh_smart()
    assert monitor._smart_unsaved == {} and lines[1:] == ["saving the SMART data works again"]
    assert history.smart()[DRIVE]["status"] == "failing" and history.smart_history(DRIVE)["reallocated_sectors"][0][1] == 9
    assert history.smart()[other]["asleep"] is True
    # Those of a drive that is deleted, or not monitored any more, go with it.
    monitor._smart_unsaved[DRIVE] = monitor._smart_unsaved["/dev/sdz"] = {"time": 0}
    monitor.forget_drive(DRIVE)
    monitor.tidy()
    assert monitor._smart_unsaved == {}
    history.close()


async def test_a_sleeping_drive_keeps_the_data_that_could_not_be_read(
    tmp_path: Path, fake_sys: Path, fake_dev: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The database did not answer since the start: that the drive sleeps is not written over what may be there."""
    answers = {"status": "standby"}

    async def reader(device: str) -> dict[str, Any]:
        return dict(answers)

    monitor = make_monitor(tmp_path, fake_sys, fake_dev, from_dict({"monitor_drives": [DRIVE]}), reader)
    history = monitor.history
    history.save_smart(DRIVE, {"status": "warning", "warnings": ["pending"]}, ts=1000)

    def unreadable() -> Any:
        raise sqlite3.OperationalError("the disk does not answer")

    with monkeypatch.context() as patch:
        patch.setattr(history, "smart", unreadable)
        assert await monitor.refresh_smart() == {}
    assert history.smart()[DRIVE] == {"time": 1000, "status": "warning", "warnings": ["pending"]}
    # Read again, it is known; and a drive without any data is shown asleep.
    assert (await monitor.refresh_smart())[DRIVE]["asleep"] is True
    history.forget_smart(set())
    monitor._smart_unsaved.clear()
    assert (await monitor.refresh_smart())[DRIVE]["status"] == "standby"
    history.close()


async def test_a_sleeping_drive_is_no_error_any_more(tmp_path: Path, fake_sys: Path, fake_dev: Path) -> None:
    """Its last reading failed, now it says that it sleeps: that is what it does, and the alert is over. Good data stay."""
    answer: dict[str, Any] = {"status": "error", "messages": []}

    async def reader(device: str) -> dict[str, Any]:
        return dict(answer)

    monitor = make_monitor(tmp_path, fake_sys, fake_dev, from_dict({"monitor_drives": [DRIVE]}), reader)
    assert (await monitor.refresh_smart())[DRIVE]["status"] == "error"
    assert f"smart_error:{DRIVE}" in monitor.conditions({})
    answer = {"status": "standby"}
    asleep = (await monitor.refresh_smart())[DRIVE]
    assert asleep == {"status": "standby", "time": asleep["time"]} and asleep["time"] > 0
    assert not [key for key in monitor.conditions({}) if key.startswith("smart")]
    answer = {"status": "warning", "warnings": ["pending_sectors"]}
    await monitor.refresh_smart()
    answer = {"status": "standby"}
    asleep = (await monitor.refresh_smart())[DRIVE]
    assert asleep["status"] == "warning" and asleep["asleep"] is True
    assert f"smart:{DRIVE}" in monitor.conditions({})
    monitor.history.close()


async def test_schedules_after_a_clock_that_was_a_year_ahead(tmp_path: Path, fake_sys: Path, fake_dev: Path) -> None:
    """What ran by a wrong clock does not keep the self-tests and the summaries from running until that date."""
    started: list[str] = []

    async def selftest(device: str, kind: str) -> dict[str, Any]:
        started.append(kind)
        return {"status": "started"}

    schedules = {"selftest_short": "0 3 * * *", "selftest_long": "0 4 * * *", "notify_summary": "0 9 * * *"}
    settings = from_dict({"drives": [DRIVE], "notify_url": "https://x.example/", **schedules})
    monitor = make_monitor(tmp_path, fake_sys, fake_dev, settings)
    monitor._selftest = selftest

    def local(year: int, day: int, hour: int) -> float:
        return time.mktime((year, 11, day, hour, 30, 0, 0, 0, -1))

    assert monitor.summary_due(local(2027, 18, 9)) is None  # the first look only records it
    assert await monitor.run_selftests(local(2027, 18, 4)) == [(DRIVE, "long")]
    # The network sets the clock: a year back.
    assert monitor.summary_due(local(2026, 18, 9)) is None and monitor.summary_due(local(2026, 19, 8)) is None
    assert monitor.summary_due(local(2026, 19, 9)) == local(2026, 19, 9) - 1800
    started.clear()
    assert await monitor.run_selftests(local(2026, 18, 3)) == [(DRIVE, "short")]
    assert await monitor.run_selftests(local(2026, 18, 3) + 60) == []
    # A clock set back by hours (local time taken for UTC) starts nothing twice, nor a short test over the long one.
    assert await monitor.run_selftests(local(2026, 20, 4)) == [(DRIVE, "long")]
    started.clear()
    assert await monitor.run_selftests(local(2026, 20, 4) - 7200) == [] and started == []
    assert await monitor.run_selftests(local(2026, 20, 4) - 3600) == [] and started == []
    # A test seen under way by the wrong clock does not keep its drive awake for a year.
    monitor._under_test[DRIVE] = (local(2027, 18, 4), 0.0)
    monitor._note_test(DRIVE, {"status": "ok", "testing": True}, local(2026, 18, 4))
    assert monitor._under_test[DRIVE][0] == local(2026, 18, 4)
    monitor.history.close()


async def test_smart_is_read_again_after_the_clock_was_set_back(
    tmp_path: Path, fake_sys: Path, fake_dev: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first reading was made by a clock a year ahead: the next ones come at the runs of the schedule all the same."""
    day = time.mktime((2026, 11, 18, 0, 0, 0, 0, 0, -1))
    hours = iter([365 * 24 + 1.0, 365 * 24 + 2.0, 1.0, 2.0, 5.0, 6.5, 7.0, 11.0, 12.5])  # of the clock, at each look
    read_at: list[float] = []

    class Clock:
        """The time module of the monitor."""

        now = 0.0
        monotonic = staticmethod(time.monotonic)

        @classmethod
        def time(cls) -> float:
            """The clock of the host."""
            return day + cls.now * 3600

    async def tick(seconds: float) -> None:
        try:
            Clock.now = next(hours)
        except StopIteration:
            raise asyncio.CancelledError from None

    async def refresh() -> dict[str, Any]:
        read_at.append(Clock.now)
        return {}

    settings = from_dict({"drives": [DRIVE], "smart_schedule": "0 */6 * * *"})
    monitor = make_monitor(tmp_path, fake_sys, fake_dev, settings)
    monkeypatch.setattr(monitor_module, "time", Clock)
    monkeypatch.setattr(monitor_module.asyncio, "sleep", tick)
    monkeypatch.setattr(monitor, "refresh_smart", refresh)
    with pytest.raises(asyncio.CancelledError):
        await monitor._smart_loop()
    assert read_at == [365 * 24 + 1.0, 6.5, 12.5]
    monitor.history.close()


def test_fan_wear(tmp_path: Path, fake_sys: Path, fake_dev: Path) -> None:
    """A chosen fan that turns slower at the same PWM than in its first week is reported; the baseline is kept."""
    pwm = "/sys/class/hwmon/hwmon2/pwm1"
    settings = from_dict({"drives": [DRIVE], "pwms": [{"path": pwm, "start": 200, "stop": 75}]})
    monitor = make_monitor(tmp_path, fake_sys, fake_dev, settings)
    start = 1_000_000
    day = 86400

    def record(first: int, last: int, rpm: float) -> None:
        for ts in range(first, last, 600):
            monitor.history.record(ts, [("pwm", pwm, 50.0), ("rpm", pwm, rpm)])
            monitor.history.flush()

    record(start, start + 7 * day, 1200.0)
    assert monitor.fan_wear(start + 10 * day) == {}  # history too young for a baseline
    record(start + 30 * day, start + 37 * day, 1180.0)
    assert monitor.fan_wear(start + 37 * day) == {}  # a small drop is noise
    record(start + 37 * day, start + 44 * day, 1000.0)
    worn = monitor.fan_wear(start + 44 * day)
    assert worn[pwm] == pytest.approx(1 - 1000 / 1200, abs=0.01)
    # The baseline stays when the first week is purged.
    monitor.history.purge(10, now=start + 44 * day)
    assert pwm in monitor.fan_wear(start + 44 * day)
    monitor.wear = worn
    found = monitor.conditions({})
    assert found[f"wear:{pwm}"] == ("fan_wear", {"fan": "nct6798 pwm1", "percent": "17"})
    monitor.history.close()


def test_fan_wear_needs_enough_to_compare(tmp_path: Path, fake_sys: Path, fake_dev: Path) -> None:
    """Some minutes at a speed, a fan that hardly turns, or a path whose chip is another one now say nothing of wear."""
    pwm, day, start = "/sys/class/hwmon/hwmon2/pwm1", 86400, 1_000_000
    chosen = {"path": pwm, "start": 200, "stop": 75}
    monitor = make_monitor(tmp_path, fake_sys, fake_dev, from_dict({"drives": [DRIVE], "pwms": [chosen]}))

    def record(first: int, samples: int, percent: float, rpm: float) -> None:
        for n in range(samples):
            monitor.history.record(first + 60 * n, [("pwm", pwm, percent), ("rpm", pwm, rpm)])
        monitor.history.flush()

    enough = monitor_module.WEAR_MIN_SAMPLES
    record(start, enough, 50.0, 1200.0)
    record(start + day, enough, 20.0, monitor_module.WEAR_MIN_RPM - 1)
    record(start + 30 * day, enough - 1, 50.0, 600.0)
    record(start + 31 * day, enough, 20.0, 100.0)
    assert monitor.fan_wear(start + 32 * day) == {}
    record(start + 32 * day, 1, 50.0, 600.0)
    assert monitor.fan_wear(start + 33 * day) == {pwm: pytest.approx(0.5)}  # one sample more
    monitor._settings = lambda: from_dict({"drives": [DRIVE], "pwms": [{**chosen, "chip": "/sys/devices/platform/it87.2624"}]})
    assert monitor.fan_wear(start + 33 * day) == {}
    monitor.history.close()


@pytest.mark.parametrize(("boot", "first"), [(40.0, 3570), (500_000.0, 0)])
async def test_the_hourly_and_the_daily_job_have_their_time(
    tmp_path: Path, fake_sys: Path, fake_dev: Path, monkeypatch: pytest.MonkeyPatch, boot: float, first: int
) -> None:
    """The loop comes by every 30 seconds: each time they read or write the whole history.

    Nothing is deleted in the first hour of the host: its date may be far ahead until the network sets it.
    """
    monitor = make_monitor(tmp_path, fake_sys, fake_dev, Settings())
    clock = {"now": boot}
    ran: dict[str, list[float]] = {"look": [], "summary": [], "wear": [], "tidy": []}

    def job(name: str) -> Any:
        async def coroutine() -> None:
            ran[name].append(clock["now"] - boot)

        def function() -> dict[str, float]:
            ran[name].append(clock["now"] - boot)
            return {}

        return coroutine if name in ("look", "summary") else function

    async def next_look(seconds: float) -> None:
        clock["now"] += seconds
        if clock["now"] >= boot + 49 * 3600:
            raise asyncio.CancelledError

    async def at_once(func: Any, *args: Any) -> Any:
        return func(*args)

    monitor._record_step, monitor._send_summary = job("look"), job("summary")  # type: ignore[method-assign]
    monitor.fan_wear, monitor.tidy = job("wear"), job("tidy")  # type: ignore[method-assign]
    monkeypatch.setattr(monitor_module, "time", SimpleNamespace(monotonic=lambda: clock["now"]))
    monkeypatch.setattr(monitor_module.asyncio, "sleep", next_look)
    monkeypatch.setattr(monitor_module.asyncio, "to_thread", at_once)
    with pytest.raises(asyncio.CancelledError):
        await monitor._record_loop()
    assert len(ran["look"]) == len(ran["summary"]) == 49 * 120
    assert ran["wear"] == [day * 86400 for day in range(3)]
    assert ran["tidy"] == [first + hour * 3600 for hour in range(49)]
    monitor.history.close()


def test_the_messages_name_a_drive_as_the_user_does(tmp_path: Path, fake_sys: Path, fake_dev: Path) -> None:
    """By any of its stable names, in the alerts and in the summary; one that is gone by what is left of it."""
    wwn, gone = "/dev/disk/by-id/wwn-0x5000c500e0000001", "/dev/disk/by-id/wwn-0xGONE"
    limits = {"drive_temp_min": 30, "target_temp": 35, "drive_temp_max": 40}
    settings = from_dict({"drives": [DRIVE], "monitor_drives": [DRIVE], "notify_summary": "0 9 * * *", **limits})
    monitor = make_monitor(tmp_path, fake_sys, fake_dev, settings)
    monitor.history.save_smart(DRIVE, {"status": "failing"})
    now = int(time.time())
    monitor.history.record(now, [("temp", wwn, 40.0), ("temp", gone, 41.0), ("temp", "sdq OLD-MODEL", 42.0)])
    for named, name in (({}, "ST4000VN006 (sda)"), ({wwn: "Parity"}, "Parity"), ({DRIVE: "Films"}, "Films")):
        monitor._labels = lambda named=named: named  # type: ignore[misc]
        found = monitor.conditions({})
        assert found[f"smart:{DRIVE}"][1]["drive"] == name
        assert found[f"hot:{wwn}"][1]["drive"] == (name if named else "sda")  # without a name, as the log has it
        text = monitor.build_summary(now + 60)
        assert f"\n{name}: highest 40 °C" in text
        assert "\nwwn-0xGONE: highest 41 °C" in text and "\nOLD-MODEL: highest 42 °C" in text
    monitor.history.close()


def test_fan_wear_needs_two_weeks_of_history(tmp_path: Path, fake_sys: Path, fake_dev: Path) -> None:
    """With history_days under WEAR_BASELINE_AGE the purge never lets a fan's history get old enough for a baseline.

    So the check never starts: the settings page says so next to the field.
    """
    from hddfancontrol_webui.monitor import WEAR_BASELINE_AGE

    pwm = "/sys/class/hwmon/hwmon2/pwm1"
    day = 86400
    assert WEAR_BASELINE_AGE == 14 * day  # the hint of the page (settings.js, WEAR_MIN_DAYS) says 14
    for days, starts in ((7, False), (14, True)):
        settings = from_dict({"drives": [DRIVE], "pwms": [{"path": pwm, "start": 200, "stop": 75}], "history_days": days})
        folder = tmp_path / str(days)
        folder.mkdir()
        monitor = make_monitor(folder, fake_sys, fake_dev, settings)
        start = 1_000_000
        for first in range(start, start + 30 * day, day):
            for ts in range(first, first + day, 600):
                monitor.history.record(ts, [("pwm", pwm, 50.0), ("rpm", pwm, 1200.0)])
                monitor.history.flush()
            monitor.history.purge(days, now=first + day)
            monitor.fan_wear(first + day)
        assert (monitor.history.get_meta(f"fan_baseline_{pwm}") is not None) is starts
        monitor.history.close()


def test_fan_wear_baseline_of_a_fan_added_later(tmp_path: Path, fake_sys: Path, fake_dev: Path) -> None:
    """A fan whose history starts after the rest gets its baseline from its own first week."""
    old, new = "/sys/class/hwmon/hwmon2/pwm1", "/sys/class/hwmon/hwmon2/pwm2"
    settings = from_dict({"drives": [DRIVE], "pwms": [{"path": new, "start": 200, "stop": 75}]})
    monitor = make_monitor(tmp_path, fake_sys, fake_dev, settings)
    day = 86400
    start = 1_000_000
    monitor.history.record(start, [("rpm", old, 900.0)])  # the history began long before the new fan
    for ts in range(start + 60 * day, start + 67 * day, 600):
        monitor.history.record(ts, [("pwm", new, 50.0), ("rpm", new, 1200.0)])
        monitor.history.flush()
    assert monitor.fan_wear(start + 70 * day) == {}  # its own history is too young
    assert monitor.history.get_meta(f"fan_baseline_{new}") is None
    for ts in range(start + 74 * day, start + 81 * day, 600):
        monitor.history.record(ts, [("pwm", new, 50.0), ("rpm", new, 900.0)])
        monitor.history.flush()
    assert monitor.fan_wear(start + 81 * day)[new] == pytest.approx(0.25, abs=0.01)
    assert monitor.history.oldest("rpm", new) == start + 60 * day and monitor.history.oldest() == start
    monitor.history.close()


def test_fan_wear_never_compares_two_fans(tmp_path: Path, fake_sys: Path, fake_dev: Path) -> None:
    """Another chip at the path of a fan, after a boot, starts a new baseline: its slower fan is not a worn one."""
    pwm = "/sys/class/hwmon/hwmon2/pwm1"
    day, start = 86400, 1_000_000
    chip = {"path": pwm, "start": 200, "stop": 75, "chip": "/sys/devices/platform/nct6775.656"}
    settings = [from_dict({"drives": [DRIVE], "pwms": [chip]})]
    monitor = make_monitor(tmp_path, fake_sys, fake_dev, settings[0])
    monitor._settings = lambda: settings[0]

    def record(first: int, last: int, rpm: float) -> None:
        for ts in range(start + first * day, start + last * day, 600):
            monitor.history.record(ts, [("pwm", pwm, 50.0), ("rpm", pwm, rpm)])
            monitor.history.flush()

    record(0, 21, 1500.0)
    assert monitor.fan_wear(start + 21 * day) == {}
    assert monitor.history.get_meta(f"fan_baseline_{pwm}")
    # The boot: the it87 is hwmon2 now. Its chip gone, the chosen fan is not judged on it.
    link = fake_sys / "class/hwmon/hwmon2/device"
    link.unlink()
    (fake_sys / "devices/platform/it87.2624").mkdir()
    link.symlink_to("../../../devices/platform/it87.2624")
    record(21, 22, 900.0)
    assert monitor.fan_wear(start + 22 * day) == {}
    # The fan of the it87 is chosen: the RPM of the other one is neither its baseline nor its last week.
    settings[0] = from_dict({"drives": [DRIVE], "pwms": [{**chip, "chip": "/sys/devices/platform/it87.2624"}]})
    record(22, 37, 900.0)
    for after in (22, 23, 28, 37):
        assert monitor.fan_wear(start + after * day) == {}
    base = json.loads(monitor.history.get_meta(f"fan_baseline_{pwm}") or "{}")
    assert [rpm for rpm, _count in base.values()] == [900.0]
    # From there on it is judged like any other.
    record(37, 44, 700.0)
    assert monitor.fan_wear(start + 44 * day)[pwm] == pytest.approx(1 - 700 / 900, abs=0.01)
    monitor.history.close()


async def test_a_failing_job_does_not_stop_the_purge(
    tmp_path: Path, fake_sys: Path, fake_dev: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A fan wear check or a summary that fails is logged on its own; recording and the purge go on."""
    real = asyncio.sleep

    async def quick(_: float) -> None:
        await real(0.01)

    monkeypatch.setattr(monitor_module.asyncio, "sleep", quick)
    monkeypatch.setattr(monitor_module, "PURGE_PERIOD", 0.0)
    lines: list[str] = []
    monitor = make_monitor(tmp_path, fake_sys, fake_dev, from_dict({"drives": [DRIVE]}))
    monitor._log = lines.append
    purges: list[int] = []

    def broken_wear(*_: Any) -> dict[str, float]:
        raise ValueError("bad baseline")

    async def broken_summary() -> None:
        raise ValueError("bad summary")

    monkeypatch.setattr(monitor, "fan_wear", broken_wear)
    monkeypatch.setattr(monitor, "_send_summary", broken_summary)
    monkeypatch.setattr(monitor.history, "purge", lambda days, now=None: purges.append(days))
    monitor.start()
    for _ in range(500):
        if len(purges) > 1:
            break
        await real(0.01)
    await monitor.stop()
    assert len(purges) > 1
    assert sum("fan wear check failed" in line for line in lines) == 1
    assert sum("summary failed" in line for line in lines) == 1
    assert not any("recording failed" in line for line in lines)
    monitor.history.close()


async def test_the_trend_is_of_a_drive_and_not_of_its_name(tmp_path: Path, fake_sys: Path, fake_dev: Path) -> None:
    """/dev/sda can be another drive after a boot: its old sectors looked like new ones, of a drive that is failing."""
    (fake_dev / "sdb").write_text("")
    moved, clean = ({"status": "ok", "serial": serial, "reallocated_sectors": n} for serial, n in (("OLD", 8), ("NEW", 0)))
    answers: dict[str, dict[str, Any]] = {"/dev/sda": clean, "/dev/sdb": moved}

    async def reader(device: str) -> dict[str, Any]:
        return dict(answers[device])

    settings = from_dict({"monitor_drives": ["/dev/sda", "/dev/sdb"]})
    monitor = make_monitor(tmp_path, fake_sys, fake_dev, settings, reader)
    before = time.time() - 20 * 86400

    def counts(device: str) -> list[float]:
        """The trend of a name."""
        return [count for _, count in monitor.history.smart_history(device)["reallocated_sectors"]]

    for device, count in (("/dev/sda", 0), ("/dev/sdb", 8)):
        monitor.history.record_smart(device, {"reallocated_sectors": count}, before, answers[device]["serial"])
    await monitor.refresh_smart()
    assert counts("/dev/sda") == [0, 0] and counts("/dev/sdb") == [8, 8]
    answers = {"/dev/sda": {"status": "error"}, "/dev/sdb": clean}  # the boot: one is not ready yet
    await monitor.refresh_smart()
    answers["/dev/sda"] = moved
    await monitor.refresh_smart()
    assert counts("/dev/sda") == [8] and counts("/dev/sdb") == [0]
    assert [monitor.smart_view()[device]["health"]["growing"] for device in answers] == [[], []]
    # A reading without a number says nothing of whose it is: the trend goes on, before it and after it.
    monitor.history.record_smart("/dev/sdb", {"reallocated_sectors": 0}, before, "")
    assert counts("/dev/sdb") == [0, 0]
    answers["/dev/sdb"] = {name: value for name, value in clean.items() if name != "serial"}
    await monitor.refresh_smart()
    assert counts("/dev/sdb") == [0, 0] and monitor.history.get_meta("smart_serial:/dev/sdb") == "NEW"
    monitor.history.forget_drive("/dev/sdb", set())
    assert (
        monitor.history.get_meta("smart_serial:/dev/sdb") is None
        and monitor.history.get_meta("smart_serial:/dev/sda") == "OLD"
    )
    monitor.history.close()


async def test_smart_readings_feed_the_trend(tmp_path: Path, fake_sys: Path, fake_dev: Path) -> None:
    """A fresh reading keeps its counters in the trend; a drive asleep or unreadable adds nothing."""
    answers = [
        {"status": "warning", "pending_sectors": 3, "power_on_hours": 900, "model": "X", "percentage_used": None},
        {"status": "standby"},
        {"status": "error", "messages": ["x"]},
    ]

    async def reader(device: str) -> dict[str, Any]:
        return answers.pop(0)

    monitor = make_monitor(tmp_path, fake_sys, fake_dev, from_dict({"drives": [DRIVE]}), reader)
    for _ in range(3):
        await monitor.refresh_smart()
    trend = monitor.history.smart_history(DRIVE)
    assert set(trend) == {"pending_sectors", "power_on_hours"}
    assert [value for _, value in trend["pending_sectors"]] == [3.0]
    monitor.history.close()


def test_what_the_monitor_takes_from_the_hardware(tmp_path: Path, fake_sys: Path, fake_dev: Path) -> None:
    """Fan readings, fan names, stable drive names, remembered ids and drive names in alerts, on several chip shapes."""
    linked = fake_sys / "devices" / "platform" / "it87.2608" / "hwmon" / "hwmon3"
    linked.mkdir(parents=True)
    for name, value in {
        "pwm1": "90",
        "pwm1_enable": "2",
        "fan1_input": "1500",
        "fan2_input": "700",
        "temp3_input": "-5000",
    }.items():
        (linked / name).write_text(value + "\n")
    (fake_sys / "class" / "hwmon" / "hwmon3").symlink_to(linked)
    nvme = "/dev/disk/by-id/nvme-Samsung_980_S64"
    settings = from_dict({"monitor_drives": [DRIVE, nvme]})
    monitor = make_monitor(tmp_path, fake_sys, fake_dev, settings)
    monitor._labels = lambda: {"/sys/class/hwmon/hwmon2/pwm2": "Rear", nvme: "Boot"}
    assert monitor.record_once() == 1 + 5
    assert monitor._fans == {
        "/sys/class/hwmon/hwmon2/pwm1": (128 * 100 / 255, 812),
        "/sys/class/hwmon/hwmon2/pwm2": (100.0, None),
        "/sys/class/hwmon/hwmon3/pwm1": (90 * 100 / 255, 1500),
    }
    series = {(s["kind"], s["name"]): s["points"][-1][1] for s in monitor.history.query(24 * 365)["series"]}
    assert series == {
        ("temp", "/dev/disk/by-id/wwn-0x5000c500e0000001"): 40.0,
        ("pwm", "/sys/class/hwmon/hwmon2/pwm1"): 50.2,
        ("rpm", "/sys/class/hwmon/hwmon2/pwm1"): 812.0,
        ("pwm", "/sys/class/hwmon/hwmon2/pwm2"): 100.0,
        ("pwm", "/sys/class/hwmon/hwmon3/pwm1"): 35.3,
        ("rpm", "/sys/class/hwmon/hwmon3/pwm1"): 1500.0,
    }
    assert [monitor._fan_name(path) for path in sorted(monitor._fans)] == ["nct6798 pwm1", "Rear", "hwmon3 pwm1"]
    assert monitor._fan_name("/sys/class/hwmon/hwmon9/pwm4") == "pwm4"
    assert monitor._stable_names() == {"sda": "/dev/disk/by-id/wwn-0x5000c500e0000001", "nvme0n1": nvme}
    monitor.remember_ids()
    assert monitor.history.drive_ids(DRIVE) == sorted({DRIVE, "/dev/disk/by-id/wwn-0x5000c500e0000001"})
    assert monitor.history.drive_ids(nvme) == sorted({nvme, "/dev/disk/by-id/nvme-eui.002538"})
    monitor.history.save_smart(DRIVE, {"status": "error", "messages": ["no"]})
    monitor.history.save_smart(nvme, {"status": "error", "messages": ["no"]})
    found = monitor.conditions({})
    assert found[f"smart_error:{DRIVE}"][1]["drive"] == "ST4000VN006 (sda)"
    assert found[f"smart_error:{nvme}"][1]["drive"] == "Boot"
    assert "missing" not in json.dumps(list(monitor.smart_view().values()))
    monitor.history.close()


def test_tidy_keeps_the_names_of_the_drives(tmp_path: Path, fake_sys: Path, fake_dev: Path) -> None:
    """Once a drive is gone /dev no longer says its other names, under which the history has it."""
    monitor = make_monitor(tmp_path, fake_sys, fake_dev, from_dict({"monitor_drives": [DRIVE]}))
    assert monitor.drive_names(DRIVE) == {DRIVE}
    monitor.tidy()
    names = {DRIVE, "/dev/disk/by-id/wwn-0x5000c500e0000001"}
    assert monitor.drive_names(DRIVE) == names
    assert monitor.forget_drive(DRIVE) == names and monitor.drive_names(DRIVE) == {DRIVE}
    monitor.tidy()  # monitored again, or still: they are kept again
    assert monitor.drive_names(DRIVE) == names
    monitor.history.close()


WWN = "/dev/disk/by-id/wwn-0x5000c500e0000001"


@pytest.mark.parametrize(
    ("old", "serial", "new", "kept"),
    [
        (DRIVE, "ZW627CWW", WWN, True),  # another stable name of it, chosen in Settings
        ("/dev/sda", "ZW627CWW", DRIVE, True),  # from a variable, and then the guided setup gave it a stable one
        ("/dev/sda", "X1Y2", DRIVE, False),  # /dev/sda was another drive when it was read
        ("/dev/sda", "", DRIVE, False),  # nor can anybody tell
        ("/dev/sda", "ZW627CWW", "/dev/disk/by-id/nvme-Samsung_980_S64", False),  # another drive is monitored now
    ],
)
async def test_a_drive_keeps_its_smart_data_under_another_name(
    tmp_path: Path, fake_sys: Path, fake_dev: Path, old: str, serial: str, new: str, kept: bool
) -> None:
    """Without this, the data and its trend were deleted within the hour, as those of a drive that nobody monitors."""
    monitored: dict[str, tuple[str, ...]] = {"now": (old,)}
    read: list[str] = []

    async def reader(device: str) -> dict[str, Any]:
        read.append(device)
        return {"status": "standby"}  # it sleeps: a reading gives nothing now

    monitor = make_monitor(tmp_path, fake_sys, fake_dev, Settings(), reader)
    monitor._settings = lambda: Settings(monitor_drives=monitored["now"])
    day = int(time.time()) - 86400
    for history_device in (old, "/dev/disk/by-id/ata-ARCHIVED"):
        monitor._save_smart(history_device, {"status": "ok", "serial": serial}, day, {"pending_sectors": 3.0})
    monitor.history.archive("/dev/disk/by-id/ata-ARCHIVED")
    monitored["now"] = (new,)
    await monitor.read_new_drives()
    monitor.tidy()
    trend = {"pending_sectors": [[day, 3.0]]}
    assert read == [new] and monitor.history.smart_history(new) == (trend if kept else {})
    assert set(monitor.history.smart()) == {new, "/dev/disk/by-id/ata-ARCHIVED"}
    assert monitor.smart()[new].get("asleep") is (True if kept else None)
    monitor.history.close()


def test_a_drive_that_is_gone_keeps_its_smart_data_under_another_name(tmp_path: Path, fake_sys: Path, fake_dev: Path) -> None:
    """/dev no longer says which names it had: those kept while it was there do."""
    monitored = {"now": DRIVE}
    monitor = make_monitor(tmp_path, fake_sys, fake_dev, Settings())
    monitor._settings = lambda: Settings(monitor_drives=(monitored["now"],))
    monitor._save_smart(DRIVE, {"status": "failing"}, int(time.time()), {"pending_sectors": 3.0})
    monitor.tidy()
    for link in (fake_dev / "disk/by-id").glob("*"):
        if link.readlink().name.startswith("sda"):
            link.unlink()
    monitored["now"] = WWN
    monitor.tidy()
    assert list(monitor.history.smart()) == [WWN] and monitor.history.smart_history(WWN)
    monitor.history.close()


@pytest.mark.parametrize(
    ("before", "now", "taken"), [("S", "S", True), ("S", "", True), ("", "S", True), ("", "", True), ("OLD", "NEW", False)]
)
def test_two_drives_in_the_same_enclosure(
    tmp_path: Path, fake_sys: Path, fake_dev: Path, before: str, now: str, taken: bool
) -> None:
    """One after the other they have its names: where the serial number of both is known, it tells them apart."""
    monitor = make_monitor(tmp_path, fake_sys, fake_dev, Settings(monitor_drives=(WWN,)))
    for device, serial, ago in ((DRIVE, before, 86400), (WWN, now, 0)):
        monitor._save_smart(device, {"serial": serial or None}, int(time.time()) - ago, {"pending_sectors": 3.0})
    monitor._take_over([WWN])
    assert len(monitor.history.smart_history(WWN)["pending_sectors"]) == (2 if taken else 1)
    monitor.history.close()


async def test_smart_data_is_not_deleted_before_it_has_its_new_name(
    tmp_path: Path, fake_sys: Path, fake_dev: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """With a full disk it waits under the old one."""
    monitor = make_monitor(tmp_path, fake_sys, fake_dev, Settings(monitor_drives=(WWN,)))
    monitor._save_smart(DRIVE, {"status": "ok"}, int(time.time()), {"pending_sectors": 3.0})

    def full(old: str, new: str) -> None:
        raise sqlite3.OperationalError("database or disk is full")

    with monkeypatch.context() as patch:
        patch.setattr(monitor.history, "rename_smart", full)
        await monitor.read_new_drives()
        assert "under its other names" in caplog.text
        with pytest.raises(sqlite3.OperationalError):
            monitor.tidy()
    assert DRIVE in monitor.history.smart()
    monitor.tidy()
    assert DRIVE not in monitor.history.smart() and monitor.history.smart_history(WWN)
    monitor.history.close()


def test_tidy_deletes_nothing_while_the_saved_settings_are_broken(tmp_path: Path, fake_sys: Path, fake_dev: Path) -> None:
    """With settings.json broken, the environment stands in: tidy keeps every sample and SMART reading, and says so once."""
    lines: list[str] = []
    broken = [True]
    history = History(tmp_path / "history.db")
    monitor = Monitor(
        history,
        TempLog(tmp_path / "temps.jsonl"),
        Hardware(fake_dev, fake_sys),
        lambda: Settings(history_days=1),  # the environment: one day, no monitored drive
        log=lines.append,
        settings_ok=lambda: not broken[0],
    )
    old = int(time.time()) - 10 * 86400
    history.record(old, [("drive", DRIVE, 40.0)])
    history.save_smart(DRIVE, {"status": "ok"})
    history.record_smart(DRIVE, {"pending_sectors": 1.0}, ts=old)
    monitor.tidy()
    monitor.tidy()
    assert list(history.smart()) == [DRIVE]
    assert history.smart_history(DRIVE) != {}
    assert history.query(24 * 30)["series"] != []
    assert len(lines) == 1 and "kept until they are fixed" in lines[0]
    # Fixed: the cleaning runs again.
    broken[0] = False
    monitor.tidy()
    assert history.smart() == {} and history.query(24 * 30)["series"] == []
    history.close()
