"""The thread that puts the fans at full speed when the event loop, which controls them, stands still."""

from __future__ import annotations

import asyncio
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from hddfancontrol_webui import watchdog as watchdog_module
from hddfancontrol_webui.aio import cancel_and_wait
from hddfancontrol_webui.fancontrol import FanController, PwmWriter
from hddfancontrol_webui.settings import from_dict
from hddfancontrol_webui.watchdog import BEAT_S, PATIENCE_S, Watchdog

PWM1, PWM2 = "/sys/class/hwmon/hwmon2/pwm1", "/sys/class/hwmon/hwmon2/pwm2"


class Clock:
    """A watchdog on a clock of its own, and what it did."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Begin at 1000 s."""
        self.now, self.did = 1000.0, []
        monkeypatch.setattr(watchdog_module, "time", SimpleNamespace(monotonic=lambda: self.now))
        self.dog = Watchdog(lambda: self.did.append("full speed"), self.did.append)

    def look(self, seconds: float, beat: bool = False) -> list[str]:
        """What the thread does at its next look, after so many seconds and maybe a beat of the event loop."""
        self.now += seconds
        self.did.clear()
        if beat:
            self.dog.beat()
        self.dog.look()
        return list(self.did)


def test_full_speed_when_the_event_loop_stands_still(monkeypatch: pytest.MonkeyPatch) -> None:
    """After PATIENCE_S, then at every look until it goes on. It is said once, after the fans were written."""
    clock = Clock(monkeypatch)
    for _ in range(100):
        assert clock.look(BEAT_S, beat=True) == []
    for _ in range(round(PATIENCE_S / BEAT_S) - 1):
        assert clock.look(BEAT_S) == []
    first = clock.look(BEAT_S)
    assert first[0] == "full speed" and first[1].startswith("ERROR: the web UI has been hanging for 30 s") and len(first) == 2
    for _ in range(3):
        assert clock.look(BEAT_S) == ["full speed"]
    assert clock.look(BEAT_S, beat=True) == ["The web UI goes on, after it hung for 50 s: it controls the fans again"]
    assert clock.look(BEAT_S) == []
    assert clock.look(PATIENCE_S - BEAT_S)[-1:] == []  # late itself
    assert clock.look(BEAT_S)[0] == "full speed"


def test_a_process_that_was_stopped_gets_its_turn_first(monkeypatch: pytest.MonkeyPatch) -> None:
    """docker pause, a suspended host: the event loop stood still with everything else. A slow host is no excuse twice."""
    clock = Clock(monkeypatch)
    assert clock.look(3600) == []
    assert clock.look(BEAT_S, beat=True) == []
    assert clock.look(3600) == []
    assert clock.look(BEAT_S, beat=True) == []
    assert clock.look(3600) == []
    assert clock.look(3600)[0] == "full speed"  # two late looks, and no beat in between


async def test_the_fans_of_a_loop_that_stands_still(fake_sys: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Those that the web UI has taken go to 255, and nothing else. When the loop goes on they get their speed back."""
    monkeypatch.setattr(watchdog_module, "BEAT_S", 0.02)
    monkeypatch.setattr(watchdog_module, "PATIENCE_S", 0.1)
    pwm1, pwm2 = (fake_sys / path.removeprefix("/sys/") for path in (PWM1, PWM2))
    pwm2.write_text("77\n")
    said: list[str] = []
    writer = PwmWriter(fake_sys)
    fans = FanController(writer, lambda: None, lambda _: None)
    fans.start_manual(from_dict({}))
    fans.set_manual(PWM1, 90)
    task = asyncio.create_task(Watchdog(writer.full_speed_at_once, said.append).run())
    await asyncio.sleep(0.3)
    thread = next(thread for thread in threading.enumerate() if thread.name == "watchdog")
    assert pwm1.read_text() == "90\n" and said == []
    began = time.monotonic()
    while pwm1.read_text() != "255\n" or writer.values != {PWM1: 255}:  # its thread notes the value after the file
        assert time.monotonic() - began < 5
        time.sleep(0.01)  # noqa: ASYNC251  # the event loop stands still
    assert pwm2.read_text() == "77\n"
    await asyncio.sleep(0.3)
    assert len(said) == 2 and said[0].startswith("ERROR: ") and said[1].startswith("The web UI goes on")
    fans.set_manual(PWM1, 90)
    assert pwm1.read_text() == "90\n"
    await cancel_and_wait(task)
    assert thread.daemon  # one that hangs in a driver does not keep the process from ending
    thread.join(5)
    assert not thread.is_alive()
    await fans.stop()


async def test_no_thread_for_the_watchdog(monkeypatch: pytest.MonkeyPatch) -> None:
    """A container at its limit of processes: the event loop goes on, and the next beat tries again."""
    monkeypatch.setattr(watchdog_module, "BEAT_S", 0.01)
    started: list[Any] = []

    def start(thread: threading.Thread) -> None:
        started.append(thread.name)
        if len(started) < 3:
            raise RuntimeError("can't start new thread")

    monkeypatch.setattr(threading.Thread, "start", start)
    task = asyncio.create_task(Watchdog(lambda: None, lambda _: None).run())
    await asyncio.sleep(0.1)
    await cancel_and_wait(task)
    assert started == ["watchdog"] * 3


def test_full_speed_at_once_is_not_another_program(fake_sys: Path) -> None:
    """nct6775 reads as in mode 0 at 255: the next value must not tell that something had taken the fan back."""
    writer, mode = PwmWriter(fake_sys), fake_sys / "class/hwmon/hwmon2/pwm1_enable"
    writer.write(PWM1, 90)
    writer.full_speed_at_once()
    mode.write_text("0\n")
    taken_back = writer.write(PWM1, 90)
    assert taken_back is False and mode.read_text() == "1\n"
    mode.write_text("2\n")
    writer.full_speed_at_once()
    taken_back = writer.write(PWM1, 90)
    assert taken_back is True  # that one was


def test_full_speed_at_once_follows_the_chip(fake_sys: Path) -> None:
    """Where it is now; one that is gone, or whose file cannot be written, does not keep the others from it."""
    writer = PwmWriter(fake_sys)
    for path in (PWM1, PWM2):
        writer.write(path, 60)
    hwmon = fake_sys / "class/hwmon"
    (hwmon / "hwmon2").rename(hwmon / "hwmon7")
    (hwmon / "hwmon7/pwm1").unlink()
    (hwmon / "hwmon7/pwm1").mkdir()  # cannot be written
    writer.full_speed_at_once()
    assert (hwmon / "hwmon7/pwm2").read_text() == "255\n" and writer.values == {PWM1: 60, PWM2: 255}
    (hwmon / "hwmon7").rename(fake_sys / "gone")
    writer.full_speed_at_once()
    writer.forget()
    (fake_sys / "gone").rename(hwmon / "hwmon2")
    (hwmon / "hwmon2/pwm2").write_text("30\n")
    writer.full_speed_at_once()  # it has none any more
    assert (hwmon / "hwmon2/pwm2").read_text() == "30\n"
