"""Shared fixtures: a fake /sys and /dev, and fake programs."""

from __future__ import annotations

import asyncio
import json
import os
import stat
import sys
import threading
from collections.abc import AsyncIterator, Awaitable, Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient

ScriptMaker = Callable[[str, str], str]
Client = TestClient[Any, Any]
ClientMaker = Callable[..., Awaitable[Client]]
HangThreads = Callable[[], threading.Event]


@pytest.fixture(autouse=True)
def plain_files_are_drives(monkeypatch: pytest.MonkeyPatch) -> None:
    """The fake /dev holds plain files where the host has block devices: they count as drives."""
    from hddfancontrol_webui import hardware

    monkeypatch.setattr(hardware, "_IS_DRIVE_NODE", lambda mode: stat.S_ISBLK(mode) or stat.S_ISREG(mode))


@pytest.fixture
def fake_sys(tmp_path: Path) -> Path:
    """A /sys with one fan chip (two PWM outputs, one temperature) and two drives."""
    root = tmp_path / "sys"
    hwmon = root / "class" / "hwmon" / "hwmon2"
    hwmon.mkdir(parents=True)
    files = {
        "name": "nct6798",
        "pwm1": "128",
        "pwm1_enable": "5",
        "fan1_input": "812",
        "pwm2": "255",
        "pwm2_enable": "1",
        "temp1_input": "41500",
        "temp1_label": "SYSTIN",
        "temp2_input": "38000",
    }
    for name, value in files.items():
        (hwmon / name).write_text(value + "\n")
    # The chip itself, which keeps its name when the hwmon number changes.
    chip = root / "devices" / "platform" / "nct6775.656"
    chip.mkdir(parents=True)
    (hwmon / "device").symlink_to("../../../devices/platform/nct6775.656")
    # A chip without fans, sorted after hwmon2 by number, not by text.
    other = root / "class" / "hwmon" / "hwmon10"
    other.mkdir()
    (other / "name").write_text("acpitz\n")
    (other / "temp1_input").write_text("27800\n")
    for name, model, size, rotational in (("sda", "ST4000VN006", 7814037168, 1), ("nvme0n1", "Samsung 980", 1953525168, 0)):
        block = root / "class" / "block" / name
        (block / "device").mkdir(parents=True)
        (block / "queue").mkdir()
        (block / "device" / "model").write_text(model + "\n")
        (block / "size").write_text(f"{size}\n")
        (block / "queue" / "rotational").write_text(f"{rotational}\n")
    (root / "module" / "i2c_dev").mkdir(parents=True)
    return root


def page_texts(lang: str = "en") -> dict[str, str]:
    """The texts of a language by their keys, as the page shows them: those about a problem have its code after them."""
    from hddfancontrol_webui.codes import with_code

    file = Path(__file__).parents[1] / "hddfancontrol_webui/static/i18n" / f"{lang}.json"
    return {key: with_code(key, text) for key, text in json.loads(file.read_text(encoding="utf-8")).items()}


def only_shown(output: Path) -> None:
    """Have a fan of the fake tree be one that its driver only shows, as nct6683 up to Linux 7.4: nothing of it can be written."""
    output.chmod(0o444)
    output.with_name(f"{output.name}_enable").unlink()


def old_driver(hwmon: Path) -> None:
    """Have a chip of the fake tree be of a driver that registers in the old way, as w83795: its files are where its device is."""
    for file in hwmon.iterdir():
        if file.name != "device":
            file.rename((hwmon / "device").resolve() / file.name)


@pytest.fixture
def fake_dev(tmp_path: Path) -> Path:
    """A /dev with stable names for two drives and a partition."""
    root = tmp_path / "dev"
    by_id = root / "disk" / "by-id"
    by_id.mkdir(parents=True)
    for name in ("sda", "sda1", "nvme0n1"):
        (root / name).write_text("")
    links = {
        "ata-ST4000VN006-3CW104_ZW627CWW": "sda",
        "wwn-0x5000c500e0000001": "sda",
        "ata-ST4000VN006-3CW104_ZW627CWW-part1": "sda1",
        "nvme-Samsung_980_S64": "nvme0n1",
        "nvme-eui.002538": "nvme0n1",
    }
    for link, target in links.items():
        (by_id / link).symlink_to(f"../../{target}")
    return root


@pytest.fixture
def make_script(tmp_path: Path) -> ScriptMaker:
    """Write an executable Python script that stands in for a program."""
    directory = tmp_path / "bin"
    directory.mkdir()

    def make(name: str, body: str) -> str:
        path = directory / name
        path.write_text(f"#!{sys.executable}\nimport sys, time, os\n{body}\n")
        path.chmod(path.stat().st_mode | stat.S_IXUSR)
        return str(path)

    return make


@pytest.fixture
def make_client(aiohttp_client: Any, tmp_path: Path, fake_sys: Path, fake_dev: Path, make_script: ScriptMaker) -> ClientMaker:
    """Build a client on the core API, with fake hardware and programs."""
    from hddfancontrol_webui.fancontrol import FanController, PwmWriter
    from hddfancontrol_webui.hardware import Hardware
    from hddfancontrol_webui.history import History
    from hddfancontrol_webui.labels import Labels
    from hddfancontrol_webui.monitor import Monitor
    from hddfancontrol_webui.sensors import SensorReport
    from hddfancontrol_webui.settings import SettingsStore
    from hddfancontrol_webui.supervisor import LogBuffer, Supervisor
    from hddfancontrol_webui.templog import TempLog
    from hddfancontrol_webui.web import create_app

    async def make(
        peers: frozenset[int] | None = None,
        load_modules: bool = True,
        bmc: Any = None,
        sensor_scan: Any = None,
        smart_reader: Any = None,
        env: dict[str, str] | None = None,
    ) -> Client:
        config = tmp_path / "config"
        logs = LogBuffer(echo=False)
        log_path = config / "templog" / "temps.jsonl"
        log_path.parent.mkdir(parents=True)
        log_path.write_text(
            json.dumps({"time_utc": "2026-11-16T10:00:00Z", "measures": [{"device": "sda", "temp_celcius": 41.0}]}) + "\n"
        )
        temp_log = TempLog(log_path)
        fans = FanController(PwmWriter(fake_sys), temp_log.latest, lambda _: None)
        labels = Labels(config)
        supervisor = Supervisor(
            SettingsStore(config, env or {}),
            logs,
            log_path,
            fans,
            hddfancontrol=make_script("hddfancontrol", "time.sleep(60)"),
            hdidle=make_script("hd-idle", "time.sleep(60)"),
            hardware=Hardware(fake_dev, fake_sys),
            on_pwm_moved=labels.move,
        )
        hardware = supervisor.hardware
        assert hardware is not None
        history = History(config / "history.db")

        async def read(device: str) -> dict[str, Any]:
            return {"status": "ok", "model": "M"}

        monitor = Monitor(
            history,
            temp_log,
            hardware,
            lambda: supervisor.settings,
            smart_reader or read,
            sensors=lambda: len(supervisor.sensors),
        )

        async def scan() -> SensorReport:
            return SensorReport(state="done")

        app = create_app(
            supervisor,
            hardware,
            temp_log,
            history,
            monitor,
            labels,
            sensor_scan or scan,
            peers=peers,
            load_modules=load_modules,
            bmc=bmc,
        )

        async def stop(app: web.Application) -> None:
            await supervisor.stop()
            history.close()

        app.on_cleanup.append(stop)
        client: Client = await aiohttp_client(app)
        return client

    return make


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the variables of the machine running the tests out of them."""
    for name in list(os.environ):
        if name.startswith("WEBUI_") or name in ("DRIVES", "PWM", "INTERVAL", "CONTROL_MODE"):
            monkeypatch.delenv(name, raising=False)


@pytest.fixture
async def hang_threads() -> AsyncIterator[HangThreads]:
    """Call it in a running loop: from then on every thread that asyncio.to_thread shares waits, until the event it gives is set.

    As when each of them waits for a /config whose disk does not answer.
    Asynchronous, so that they are let go before the loop of the test is
    closed, which waits for them.
    """
    answers = threading.Event()

    def hang() -> threading.Event:
        pool = ThreadPoolExecutor(1)
        pool.submit(answers.wait)
        asyncio.get_running_loop().set_default_executor(pool)
        return answers

    yield hang
    answers.set()
