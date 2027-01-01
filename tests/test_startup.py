"""Tests for the start of the core (__main__.startup): what may hold it up and what may not."""

from __future__ import annotations

import asyncio
import os
import sys
import threading
import time
from collections.abc import Callable
from typing import Any

import pytest

from hddfancontrol_webui import __main__ as main_module
from hddfancontrol_webui.__main__ import startup, watch_config
from hddfancontrol_webui.aio import cancel_and_wait
from hddfancontrol_webui.const import VERSION
from hddfancontrol_webui.sensors import SensorReport


@pytest.mark.parametrize(
    ("arguments", "status", "answer"),
    [
        (["--version"], 0, f"hddfancontrol-webui {VERSION}\n"),
        (["--help"], 0, main_module.USAGE + "\n"),
        (["-h"], 0, main_module.USAGE + "\n"),
        (["--port", "80"], 2, main_module.USAGE + "\n"),
        (["--version", "x"], 2, main_module.USAGE + "\n"),
    ],
)
def test_a_question_starts_no_second_copy(
    arguments: list[str],
    status: int,
    answer: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """With anything on the command line the program answers and ends: a second copy would drive the same fans."""
    monkeypatch.setattr(main_module, "build", lambda logs: pytest.fail("it started"))
    monkeypatch.setattr(sys, "argv", ["hddfancontrol-webui", *arguments])
    with pytest.raises(SystemExit) as ended:
        main_module.main()
    said = capsys.readouterr()
    assert ended.value.code == status
    assert (said.out, said.err) == ((answer, "") if status == 0 else ("", answer))


def test_quotes_in_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """A list in the YAML leaves them in the value: they go, for the programs that the core starts too. A password may have them."""
    given = {"DRIVES": '"/dev/sda /dev/sdb"', "ENABLE_TLS": "'true'", "TZ": '"Asia/Tokyo"', "WEBUI_PASSWORD": '"a-password"'}
    for name, value in given.items():
        monkeypatch.setenv(name, value)
    try:
        main_module._plain_environment()
        assert {name: os.environ[name] for name in given} == {
            "DRIVES": "/dev/sda /dev/sdb",
            "ENABLE_TLS": "true",
            "TZ": "Asia/Tokyo",
            "WEBUI_PASSWORD": '"a-password"',
        }
        assert time.localtime(0).tm_hour == 9
    finally:
        monkeypatch.undo()
        time.tzset()


async def test_hung_checks_never_hold_up_the_fans() -> None:
    """Checks that never end (an open() on a dying drive) leave the scan, the fans and the monitor to start."""
    release = threading.Event()
    events: list[str] = []
    state: dict[str, Any] = {"checks": []}

    def checks() -> list[dict[str, Any]]:
        release.wait(5)
        return [{"code": "late"}]

    async def scan() -> SensorReport:
        events.append("scan")
        return SensorReport(state="done")

    async def start_fans() -> None:
        events.append("fans")

    await asyncio.wait_for(
        startup(state, checks, scan, start_fans, lambda: events.append("monitor"), lambda source, text: None), 2
    )
    assert events == ["scan", "fans", "monitor"]
    assert state["checks"] == [] and not state["checks_task"].done()
    release.set()
    await asyncio.wait_for(state["checks_task"], 5)
    assert state["checks"] == [{"code": "late"}]


async def test_failures_of_the_start() -> None:
    """A failing check or scan is logged and the start goes on; a failing fan start is tried again, the monitor started once."""
    lines: list[tuple[str, str]] = []
    events: list[str] = []
    state: dict[str, Any] = {"checks": []}

    def checks() -> list[dict[str, Any]]:
        raise OSError("no /dev")

    async def scan() -> SensorReport:
        raise RuntimeError("no sensors-detect")

    async def start_fans() -> None:
        events.append("fans")
        if events.count("fans") < 4:
            raise RuntimeError("no fans")

    await asyncio.wait_for(
        startup(state, checks, scan, start_fans, lambda: events.append("monitor"), lambda s, t: lines.append((s, t)), 0.01), 2
    )
    await state["checks_task"]
    assert events == ["fans", "monitor", "fans", "fans", "fans"]
    assert state["sensors"].detect_error == "RuntimeError('no sensors-detect')"
    assert state["checks"] == []
    texts = " | ".join(text for _source, text in lines)
    assert "sensor scan failed" in texts and "startup checks failed" in texts
    assert texts.count("cannot start fan control") == 1 and "works again" in texts  # not a line per try


async def test_the_stop_ends_the_tries() -> None:
    """A start of the fans that keeps failing is cancelled with its task."""

    async def start_fans() -> None:
        raise OSError("no /sys")

    monitors: list[str] = []
    task = asyncio.create_task(
        startup({"checks": []}, list, None, start_fans, lambda: monitors.append("x"), lambda s, t: None, 0.01)
    )
    await asyncio.sleep(0.1)
    assert not task.done() and monitors == ["x"]
    await cancel_and_wait(task)
    assert task.cancelled()


async def test_without_scan_and_stopped_checks() -> None:
    """Without the sensor scan (LOAD_SENSOR_MODULES=false) the fans start at once; the checks can be cancelled at the stop."""
    release = threading.Event()
    state: dict[str, Any] = {"checks": []}
    started: list[str] = []

    async def start_fans() -> None:
        started.append("fans")

    await startup(state, lambda: [{"x": release.wait(5)}], None, start_fans, lambda: None, lambda s, t: None)
    assert started == ["fans"] and "sensors" not in state
    await cancel_and_wait(state["checks_task"])
    release.set()


@pytest.mark.parametrize("code", ["config_not_writable", "config_unsaved"])
async def test_config_is_tried_again_after_the_start(monkeypatch: pytest.MonkeyPatch, code: str) -> None:
    """Its disk fills up and has room again: the page and the log say it once each time, and the other problems stay."""
    monkeypatch.setattr(main_module, "CONFIG_CHECK_S", 0.0)
    monkeypatch.setattr(main_module, "CONFIG_RETRY_S", 0.0)
    full = {"code": code, "params": {"path": "/config", "error": "No space left on device"}}
    read_only = {"code": code, "params": {"path": "/config", "error": "Read-only file system"}}
    other = {"code": "no_drives", "params": {}}
    answers: list[Any] = [None, full, full, RuntimeError("can't start new thread"), read_only, None, None]
    seen: list[list[Any]] = []
    state: dict[str, Any] = {"checks": []}
    lines: list[str] = []
    over = asyncio.Event()

    async def in_thread(check: Callable[[], Any], name: str) -> Any:
        seen.append(state["checks"])
        if not answers:
            over.set()
            await asyncio.sleep(60)
        if isinstance(answer := answers.pop(0), Exception):
            raise answer
        return check() or answer

    monkeypatch.setattr(main_module, "in_daemon_thread", in_thread)
    task = asyncio.create_task(watch_config(state, lambda: None, lambda _, text: lines.append(text)))
    state["checks"] = [other]
    async with asyncio.timeout(5):
        await over.wait()
    await cancel_and_wait(task)
    assert seen == [[other], [other], [full, other], [full, other], [full, other], [read_only, other], [other], [other]]
    assert [line.split("(")[0].strip() for line in lines] == [
        "WARNING: /config cannot be written",
        "WARNING: /config cannot be written",
        "/config can be written again",
    ]


async def test_the_start_goes_on_with_the_check_of_config(monkeypatch: pytest.MonkeyPatch) -> None:
    """In the task of the checks, which the stop cancels."""
    monkeypatch.setattr(main_module, "CONFIG_CHECK_S", 0.01)
    full = {"code": "config_not_writable", "params": {"path": "/config", "error": "No space left on device"}}
    state: dict[str, Any] = {"checks": []}
    order: list[str] = []

    async def start_fans() -> None:
        pass

    def tidy() -> None:
        order.append("tidy")

    def check() -> Any:
        order.append("config")
        return full

    await startup(state, lambda: [], None, start_fans, lambda: None, lambda s, t: None, check_config=check, tidy=tidy)
    for _ in range(500):
        if state["checks"]:
            break
        await asyncio.sleep(0.01)
    assert state["checks"] == [full] and not state["checks_task"].done()
    assert order[:2] == ["tidy", "config"] and order.count("tidy") == 1
    await cancel_and_wait(state["checks_task"])
