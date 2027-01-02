"""The core API: settings, fans, history, SMART; the peer check and the audit log."""

from __future__ import annotations

import asyncio
import errno
import gc
import json
import logging
import os
import re
import shutil
import sqlite3
import threading
import time
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from aiohttp import ClientPayloadError, web
from aiohttp.test_utils import make_mocked_request
from conftest import Client, ClientMaker, HangThreads

from hddfancontrol_webui import web as web_module
from hddfancontrol_webui.alerts import Alerts
from hddfancontrol_webui.bays import Bays
from hddfancontrol_webui.bmc import Bmc
from hddfancontrol_webui.const import BMC_PWM, HEADER_PROGRAM, HISTORY_MAX_HOURS, VERSION
from hddfancontrol_webui.history import History
from hddfancontrol_webui.labels import Labels
from hddfancontrol_webui.notify import NotifyError
from hddfancontrol_webui.sensors import DetectedChip, ModuleResult, SensorReport
from hddfancontrol_webui.settings import NOTIFY_MASK, Hwmon, SettingsError, SettingsStore
from hddfancontrol_webui.supervisor import Busy, SettingsBroken, Supervisor
from hddfancontrol_webui.updates import RELEASE_PAGE, UpdateCheck
from hddfancontrol_webui.web import (
    CHANGES,
    HARDWARE,
    HISTORY,
    LABELS,
    MONITOR,
    STATE,
    SUPERVISOR,
    TEMP_LOG,
    create_app,
    mask_addresses,
    mask_drives,
)

PWM1 = "/sys/class/hwmon/hwmon2/pwm1"
DRIVE = "/dev/disk/by-id/ata-ST4000VN006-3CW104_ZW627CWW"
FETCH = {"X-Requested-With": "fetch"}


async def settled(client: Client) -> dict[str, Any]:
    """Wait until no SMART reading and no sensor scan runs in the background; return the status."""
    for _ in range(250):
        status: dict[str, Any] = await (await client.get("/api/status")).json()
        if not status["smart_refreshing"] and status["sensors"]["state"] != "running":
            return status
        await asyncio.sleep(0.02)
    raise AssertionError("still running")


async def test_status_and_health(make_client: ClientMaker) -> None:
    """The core answers the API and its health check; the status has no login state."""
    client = await make_client()
    assert (await client.get("/")).status == 404  # pages are the gateway's
    response = await client.get("/healthz")
    assert response.status == 200
    status = await (await client.get("/api/status")).json()
    assert "auth" not in status
    assert status["latest"]["temps"] == {"sda": 41.0}
    assert status["mode"] == "waiting"
    assert status["checks"] == []  # filled at start by __main__ (checks.py)
    assert status["update"] is None  # no UpdateCheck (CHECK_UPDATES=false)


async def test_a_program_is_no_open_page(make_client: ClientMaker, monkeypatch: pytest.MonkeyPatch) -> None:
    """One that asks for the status with the access token does not keep manual control alive once the last page is closed."""
    client = await make_client()
    seen: list[bool] = []
    monkeypatch.setattr(Supervisor, "touch_manual", lambda self: seen.append(True))
    assert (await client.get("/api/status", headers={HEADER_PROGRAM: "yes"})).status == 200 and seen == []
    assert (await client.get("/api/status")).status == 200 and seen == [True]


async def test_status_while_every_thread_hangs(make_client: ClientMaker, hang_threads: HangThreads) -> None:
    """With a /config that does not answer, the page can still be told what the fans do."""
    client = await make_client()
    hang_threads()
    answer = await asyncio.wait_for(client.get("/api/status"), 3)
    assert answer.status == 200 and (await answer.json())["mode"]


async def test_status_tells_the_sensors_from_the_drives(make_client: ClientMaker) -> None:
    """The extra sensors of the settings are named in the sample, so that the page draws no CPU as a drive."""
    client = await make_client(env={"HWMONS": "/sys/class/hwmon/hwmon0/temp1_input"})
    measures = [("sda X", 41.0), ("sdb Y", None), ("coretemp.0/1", 60.0)]
    line = {"time_utc": datetime.now(UTC).isoformat(), "measures": [{"device": d, "temp_celcius": t} for d, t in measures]}
    client.server.app[TEMP_LOG].path.write_text(json.dumps(line) + "\n")
    latest = (await (await client.get("/api/status")).json())["latest"]
    assert latest["temps"] == dict(measures) and latest["sensors"] == [["coretemp.0/1", 60.0]]


async def test_status_leaves_a_missing_sensor_out(make_client: ClientMaker) -> None:
    """A sensor that is not on the host is in no sample: the last measures are counted without it, in the status and the metrics."""
    client = await make_client()
    ghost = "/sys/class/hwmon/hwmon9/temp1_input"
    there = "/sys/class/hwmon/hwmon2/temp1_input"
    sensors = [{"path": ghost, "temp_min": 40, "temp_max": 80}, {"path": there, "chip": "/sys/devices/platform/it87.552"}]
    saved = await client.put("/api/settings", json={"drives": [DRIVE], "hwmons": sensors}, headers=FETCH)
    assert saved.status == 200
    # The chip is the host's to say, never the client's; the sensor that is not there has none.
    kept = (await (await client.get("/api/settings")).json())["settings"]["hwmons"]
    assert [(h["path"], h["chip"]) for h in kept] == [(ghost, None), (there, "/sys/devices/platform/nct6775.656")]
    measures = [("sda X", 41.0), ("sdb Y", 39.0), ("nct6775.656/1", 41.5)]
    line = {"time_utc": datetime.now(UTC).isoformat(), "measures": [{"device": d, "temp_celcius": t} for d, t in measures]}
    client.server.app[TEMP_LOG].path.write_text(json.dumps(line) + "\n")
    status = await (await client.get("/api/status")).json()
    assert status["missing_hwmons"] == [ghost]
    assert status["latest"]["sensors"] == [["nct6775.656/1", 41.5]]
    text = await (await client.get("/metrics")).text()
    assert 'hddfancontrol_drive_temperature_celsius{drive="sdb"' in text and 'drive="nct6775.656/1"' not in text
    # The monitor counts the same way, for its alerts.
    client.app[MONITOR].record_once()
    summary = client.app[MONITOR].summary()
    assert summary is not None and "sdb 39°C" in summary[1]


async def test_status_names_a_newer_release(make_client: ClientMaker) -> None:
    """The status carries what the update check found."""
    client = await make_client()
    check = UpdateCheck("0.12.0", lambda text: None)
    check.available = {"version": "0.13.0", "url": RELEASE_PAGE + "v0.13.0"}
    client.server.app[STATE]["updates"] = check
    status = await (await client.get("/api/status")).json()
    assert status["update"] == {"version": "0.13.0", "url": RELEASE_PAGE + "v0.13.0"}


async def test_settings_api(make_client: ClientMaker) -> None:
    """Settings are checked, saved and applied, and can be reset."""
    client = await make_client()
    data = await (await client.get("/api/settings")).json()
    assert data["source"] == "environment"

    bad = await client.put("/api/settings", json={"drives": ["/etc/passwd"]}, headers=FETCH)
    assert bad.status == 400
    assert (await bad.json())["problems"][0] == {
        "field": "drives.0",
        "code": "invalid_drive",
        "ref": "HFC-515",
        "params": {},
    }
    broken = await client.put("/api/settings", data="{", headers={**FETCH, "Content-Type": "application/json"})
    assert broken.status == 400 and (await broken.json())["error"] == "invalid_json"
    deep = await client.put("/api/settings", data="[" * 60000, headers={**FETCH, "Content-Type": "application/json"})
    assert deep.status == 400 and (await deep.json())["error"] == "invalid_json"  # not a 500 with a traceback
    huge = await client.put("/api/settings", data="9" * 60000, headers={**FETCH, "Content-Type": "application/json"})
    assert huge.status == 400 and (await huge.json())["error"] == "invalid_json"

    ghost = {"drives": [DRIVE], "pwms": [{"path": "/sys/class/hwmon/hwmon9/pwm1", "start": 200, "stop": 75}]}
    refused = await client.put("/api/settings", json=ghost, headers=FETCH)
    assert refused.status == 400 and (await refused.json())["problems"][0]["code"] == "unknown_pwm"

    doc = {"drives": [DRIVE], "pwms": [{"path": PWM1, "start": 200, "stop": 75}]}
    saved = await client.put("/api/settings", json=doc, headers=FETCH)
    assert saved.status == 200 and (await saved.json())["source"] == "file"
    status = await (await client.get("/api/status")).json()
    assert status["mode"] == "running"

    reset = await client.delete("/api/settings", headers=FETCH)
    assert (await reset.json())["source"] == "environment"


async def test_a_full_config_is_said_for_each_thing_that_is_saved(
    make_client: ClientMaker, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """No room in /config: the page is told that nothing was saved, whatever it was, and the log says why."""
    client = await make_client()
    backup = await (await client.get("/api/backup")).json()
    supervisor = client.app[SUPERVISOR]

    def full(*_: Any) -> Any:
        raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))

    for owner, method in (
        (SettingsStore, "save"),
        (SettingsStore, "reset"),
        (Labels, "set"),
        (Labels, "update"),
        (Bays, "set"),
    ):
        monkeypatch.setattr(owner, method, full)
    for method, path, document, line in (
        ("PUT", "/api/settings", {"interval_s": 77}, "Cannot save the settings"),
        ("DELETE", "/api/settings", None, "Cannot delete the settings"),
        ("PUT", "/api/labels", {"key": PWM1, "label": "Front"}, "Cannot save the labels"),
        ("PUT", "/api/bays", {"rows": 0, "cols": 0, "slots": []}, "Cannot save the bay map"),
    ):
        caplog.clear()
        response = await client.request(method, path, json=document, headers=FETCH)
        assert (response.status, (await response.json())["error"]) == (500, "save_failed"), path
        assert f"{line} (HFC-103): [Errno 28] No space left on device" in caplog.text
    assert supervisor.settings.interval_s != 77

    # An import whose settings were saved, but not the names.
    monkeypatch.setattr(SettingsStore, "save", lambda *_: None)
    caplog.clear()
    response = await client.post("/api/backup", json=backup, headers=FETCH)
    assert (response.status, (await response.json())["error"]) == (500, "save_failed")
    assert "Cannot save the labels (HFC-103): [Errno 28] No space left on device" in caplog.text


async def test_settings_follow_the_fans_that_moved(make_client: ClientMaker, fake_sys: Path) -> None:
    """The settings carry their revision; sent back with it, their fans are saved where the chip is now, whatever the page knew."""
    client = await make_client()
    hwmon = fake_sys / "class" / "hwmon"
    first = await (await client.get("/api/settings")).json()
    fan = {"path": PWM1, "start": 200, "stop": 75}
    saved = await (await client.put("/api/settings", json={"drives": [DRIVE], "pwms": [fan]}, headers=FETCH)).json()
    status = await (await client.get("/api/status")).json()
    assert saved["revision"] == status["settings_revision"] == first["revision"] + 1
    # The chip changes number twice, and is found by a restart each time.
    for before, after in ((2, 7), (7, 8)):
        (hwmon / f"hwmon{before}").rename(hwmon / f"hwmon{after}")
        assert (await client.post("/api/restart", headers=FETCH)).status == 200
    moved = "/sys/class/hwmon/hwmon8/pwm1"
    now = await (await client.get("/api/settings")).json()
    assert now["settings"]["pwms"][0]["path"] == moved and now["revision"] == saved["revision"] + 2
    # A page that still has the first settings: without their revision, its fan is no fan of the host.
    document = {"drives": [DRIVE], "pwms": [fan], "interval_s": 7}
    for revision in ({}, {"revision": None}, {"revision": True}, {"revision": "1"}, {"revision": now["revision"]}):
        refused = await client.put("/api/settings", json={**document, **revision}, headers=FETCH)
        assert refused.status == 400 and (await refused.json())["problems"][0]["code"] == "unknown_pwm"
    answer = await client.put("/api/settings", json={**document, "revision": saved["revision"]}, headers=FETCH)
    assert answer.status == 200
    last = await answer.json()
    assert last["settings"]["pwms"][0]["path"] == moved and last["settings"]["interval_s"] == 7
    reset = await (await client.delete("/api/settings", headers=FETCH)).json()
    assert reset["revision"] == last["revision"] + 1


@pytest.mark.parametrize("page", ["/api/status", "/metrics"])
async def test_a_restart_between_two_reads_makes_no_sensor_a_drive(
    make_client: ClientMaker, monkeypatch: pytest.MonkeyPatch, page: str
) -> None:
    """The sensors are counted before the sample is read: with one sensor fewer from then on, the processor stays a sensor."""
    client = await make_client()
    app = client.server.app
    sensors = [Hwmon("/sys/class/hwmon/hwmon2/temp1_input"), Hwmon("/sys/class/hwmon/hwmon2/temp2_input")]
    measures = [("sda X", 41.0), ("nct6775.656/1", 38.0), ("coretemp.0/1", 88.0)]
    line = {"time_utc": datetime.now(UTC).isoformat(), "measures": [{"device": d, "temp_celcius": t} for d, t in measures]}
    app[TEMP_LOG].path.write_text(json.dumps(line) + "\n")
    app[SUPERVISOR]._started_with = tuple(sensors)
    latest = app[TEMP_LOG].latest

    def restarted() -> dict[str, Any] | None:
        """The last sample of a run whose sensors were counted just before it ended."""
        app[SUPERVISOR]._started_with = tuple(sensors[:1])
        return latest()

    monkeypatch.setattr(app[TEMP_LOG], "latest", restarted)
    text = await (await client.get(page)).text()
    if page == "/metrics":
        assert 'drive="sda"' in text and "coretemp" not in text and "nct6775.656" not in text
    else:
        assert json.loads(text)["latest"]["sensors"] == [["nct6775.656/1", 38.0], ["coretemp.0/1", 88.0]]


async def test_manual_api(make_client: ClientMaker, fake_sys: Path) -> None:
    """Manual control accepts any PWM file of the host, and only valid values."""
    client = await make_client()
    fans = [{"path": PWM1, "start": 200, "stop": 75}, {"path": "/sys/class/hwmon/hwmon2/pwm2", "start": 200, "stop": 75}]
    response = await client.put("/api/settings", json={"drives": [DRIVE], "pwms": fans[:1]}, headers=FETCH)
    assert response.status == 200
    response = await client.put("/api/manual/pwm", json={"path": PWM1, "value": 10}, headers=FETCH)
    assert response.status == 409
    response = await client.put("/api/manual", json={"enabled": "yes"}, headers=FETCH)
    assert response.status == 400
    response = await client.put("/api/manual", json={"enabled": True}, headers=FETCH)
    assert response.status == 200
    response = await client.put("/api/manual/pwm", json={"path": "/sys/class/hwmon/hwmon2/name", "value": 1}, headers=FETCH)
    assert response.status == 400
    response = await client.put("/api/manual/pwm", json={"path": PWM1, "value": 256}, headers=FETCH)
    assert response.status == 400
    response = await client.put("/api/manual/pwm", json={"path": PWM1, "value": True}, headers=FETCH)
    assert response.status == 400
    for value in (0, 255, 77):
        response = await client.put("/api/manual/pwm", json={"path": PWM1, "value": value}, headers=FETCH)
        assert response.status == 200
        assert (fake_sys / "class/hwmon/hwmon2/pwm1").read_text().strip() == str(value)
    # A page that is open asks for the status, or manual control would end under its sliders (MANUAL_IDLE_TIMEOUT).
    client.app[SUPERVISOR]._manual_seen = 0.0
    assert (await (await client.get("/api/status")).json())["manual"] is True
    assert client.app[SUPERVISOR]._manual_seen > 0.0
    other = await client.put("/api/manual/pwm", json={"path": "/sys/class/hwmon/hwmon2/pwm2", "value": 1}, headers=FETCH)
    assert other.status == 200  # any output of the host, to find out which fan it drives
    response = await client.put("/api/settings", json={"drives": [DRIVE], "pwms": fans}, headers=FETCH)
    assert response.status == 200
    response = await client.put("/api/manual", json={"enabled": True}, headers=FETCH)
    assert response.status == 200
    (fake_sys / "class/hwmon/hwmon2/pwm2").chmod(0o400)
    denied = await client.put("/api/manual/pwm", json={"path": "/sys/class/hwmon/hwmon2/pwm2", "value": 1}, headers=FETCH)
    assert denied.status in (200, 500)
    response = await client.put("/api/manual", json={"enabled": False}, headers=FETCH)
    assert response.status == 200


async def test_pwm_test_api(make_client: ClientMaker) -> None:
    """Only PWM files of the host can be tested, and a second test is refused."""
    client = await make_client()
    response = await client.post("/api/pwm-test", json={"paths": []}, headers=FETCH)
    assert response.status == 400
    unknown = await client.post("/api/pwm-test", json={"paths": ["/sys/power/state"]}, headers=FETCH)
    assert unknown.status == 400 and (await unknown.json())["error"] == "unknown_pwm"
    for drives in ("/dev/sda", 5, None, [1], ["/dev/mem"], ["ata"]):
        wrong = await client.post("/api/pwm-test", json={"paths": [PWM1], "drives": drives}, headers=FETCH)
        assert wrong.status == 400 and (await wrong.json())["error"] == "invalid_dev_path"
    named = [DRIVE, DRIVE, "/dev/disk/by-id/ata-GONE"]
    response = await client.post("/api/pwm-test", json={"paths": [PWM1], "drives": named}, headers=FETCH)
    assert response.status == 200
    assert client.app[SUPERVISOR]._test_drives == (DRIVE,)  # once, and only what is there
    response = await client.post("/api/pwm-test", json={"paths": [PWM1]}, headers=FETCH)
    assert response.status == 409
    response = await client.put("/api/settings", json={}, headers=FETCH)
    assert response.status == 409
    response = await client.delete("/api/settings", headers=FETCH)
    assert response.status == 409
    response = await client.put("/api/manual", json={"enabled": True}, headers=FETCH)
    assert response.status == 409
    response = await client.post("/api/restart", headers=FETCH)
    assert response.status == 409
    assert (await (await client.get("/api/status")).json())["pwm_test"]["running"] is True
    response = await client.delete("/api/pwm-test", headers=FETCH)
    assert response.status == 200
    assert (await (await client.get("/api/status")).json())["pwm_test"]["running"] is False


async def test_read_endpoints(make_client: ClientMaker) -> None:
    """Hardware, history, SMART, logs and the sensor scan."""
    client = await make_client()
    hardware = await (await client.get("/api/hardware")).json()
    assert hardware["hwmons"][0]["pwms"][0]["path"] == PWM1
    response = await client.get("/api/history?hours=x")
    assert response.status == 400
    for path in ("/api/history", "/api/history.csv"):
        for hours, status in ((0, 400), (0.5, 200), (HISTORY_MAX_HOURS, 200), (HISTORY_MAX_HOURS + 1, 400)):
            assert (await client.get(f"{path}?hours={hours}")).status == status, (path, hours)
    refused = await (await client.get("/api/history?hours=0")).json()
    assert refused["problems"][0]["params"] == {"min": 0, "max": HISTORY_MAX_HOURS}
    history = await (await client.get("/api/history?hours=24")).json()
    assert "series" in history
    smart = await (await client.get("/api/smart")).json()
    assert smart == {}
    assert (await client.post("/api/smart", headers=FETCH)).status == 202
    await settled(client)
    assert await (await client.get("/api/smart")).json() == {}
    nvme = "/dev/disk/by-id/nvme-Samsung_980_S64"
    response = await client.put("/api/settings", json={"monitor_drives": [nvme]}, headers=FETCH)
    assert response.status == 200
    assert (await client.post("/api/smart", headers=FETCH)).status == 202
    await settled(client)
    smart = await (await client.get("/api/smart")).json()
    assert list(smart) == [nvme] and smart[nvme]["model"] == "M"
    response = await client.get("/api/logs?after=x")
    assert response.status == 400
    logs = await (await client.get("/api/logs?after=0")).json()
    assert "lines" in logs
    scan = await client.post("/api/sensors/scan", headers=FETCH)
    assert scan.status == 202 and (await scan.json())["state"] == "running"
    assert (await settled(client))["sensors"]["state"] == "done"


async def test_hardware_names_the_fan_chips_without_a_driver(make_client: ClientMaker, fake_sys: Path) -> None:
    """The snapshot names the chips of the scan that nothing in hwmon reads, until a driver reads them."""
    client = await make_client()
    assert (await (await client.get("/api/hardware")).json())["no_driver"] == []
    chips = [
        DetectedChip("ITE IT8686E Super IO Sensors", "to-be-written", 0xA40),
        DetectedChip("Nuvoton NCT6798D Super IO Sensors", "nct6775", 0x290),
    ]
    client.app[STATE]["sensors"] = SensorReport(state="done", chips=chips)
    assert (await (await client.get("/api/hardware")).json())["no_driver"] == ["ITE IT8686E"]
    # Its module is loaded by hand: no new scan is needed.
    folder = fake_sys / "class" / "hwmon" / "hwmon3"
    folder.mkdir()
    (folder / "name").write_text("it8686\n")
    (folder / "device").symlink_to("../../../devices/platform/it87.2624")
    assert (await (await client.get("/api/hardware")).json())["no_driver"] == []


async def test_a_backup_finds_each_fan_on_its_chip(make_client: ClientMaker, fake_sys: Path) -> None:
    """Imported after two chips changed places: fans, sensor and names go where their chip is, and the host's names stay."""
    client = await make_client()
    supervisor, labels = client.app[SUPERVISOR], client.app[LABELS]
    supervisor._on_pwm_moved = labels.move
    hwmon = fake_sys / "class" / "hwmon"
    (hwmon / "hwmon5").mkdir()
    for name, value in {"name": "it8688", "pwm1": "100", "pwm1_enable": "2", "temp1_input": "45000"}.items():
        (hwmon / "hwmon5" / name).write_text(value + "\n")
    (fake_sys / "devices/platform/it87.2624").mkdir()
    (hwmon / "hwmon5" / "device").symlink_to("../../../devices/platform/it87.2624")
    other = "/sys/class/hwmon/hwmon5"
    saved = {
        "drives": [DRIVE],
        "pwms": [{"path": PWM1, "start": 200, "stop": 75}, {"path": f"{other}/pwm1", "start": 180, "stop": 60}],
        "hwmons": [{"path": f"{other}/temp1_input", "temp_min": 40, "temp_max": 80}],
    }
    assert (await client.put("/api/settings", json=saved, headers=FETCH)).status == 200
    rear = PWM1.replace("pwm1", "pwm2")
    for key, label in {PWM1: "Front", rear: "Rear", f"{other}/pwm1": "HBA", DRIVE: "Parity"}.items():
        assert (await client.put("/api/labels", json={"key": key, "label": label}, headers=FETCH)).status == 200
    backup = await (await client.get("/api/backup")).json()
    assert backup["chips"] == {
        "/sys/class/hwmon/hwmon2": "/sys/devices/platform/nct6775.656",
        other: "/sys/devices/platform/it87.2624",
    }

    # Another day: nothing is set, and the two chips have each other's number.
    response = await client.delete("/api/settings", headers=FETCH)
    assert response.status == 200
    for key in (PWM1, rear, f"{other}/pwm1", DRIVE):
        await client.put("/api/labels", json={"key": key, "label": ""}, headers=FETCH)
    await client.put("/api/labels", json={"key": "/dev/disk/by-id/nvme-Samsung_980_S64", "label": "System"}, headers=FETCH)
    (hwmon / "hwmon2").rename(hwmon / "x")
    (hwmon / "hwmon5").rename(hwmon / "hwmon2")
    (hwmon / "x").rename(hwmon / "hwmon5")
    revision = supervisor.revision
    response = await client.post("/api/backup", json=backup, headers=FETCH)
    assert response.status == 200
    answer = await response.json()
    assert [(pwm["path"], pwm["start"]) for pwm in answer["settings"]["pwms"]] == [(f"{other}/pwm1", 200), (PWM1, 180)]
    assert [hwmon["path"] for hwmon in answer["settings"]["hwmons"]] == ["/sys/class/hwmon/hwmon2/temp1_input"]
    assert answer["labels"] == {
        "/dev/disk/by-id/nvme-Samsung_980_S64": "System",
        f"{other}/pwm1": "Front",
        f"{other}/pwm2": "Rear",
        PWM1: "HBA",
        DRIVE: "Parity",
    }
    assert labels.all() == answer["labels"] and answer["source"] == "file" and answer["revision"] == supervisor.revision
    assert supervisor.missing_pwms == supervisor.missing_hwmons == []
    # A form drawn before the import has the paths of this host: none of them is followed as if its chip had moved.
    assert supervisor._renamed(supervisor.settings, revision) == supervisor.settings


async def test_an_import_leaves_no_name_behind(make_client: ClientMaker, fake_sys: Path) -> None:
    """The chip changed number while the web UI runs, and nobody has looked since: its name moves before the import."""
    client = await make_client()
    supervisor, labels = client.app[SUPERVISOR], client.app[LABELS]
    supervisor._on_pwm_moved = labels.move
    fan = {"path": PWM1, "start": 200, "stop": 75}
    assert (await client.put("/api/settings", json={"drives": [DRIVE], "pwms": [fan]}, headers=FETCH)).status == 200
    await client.put("/api/labels", json={"key": PWM1, "label": "Front"}, headers=FETCH)
    backup = await (await client.get("/api/backup")).json()
    (fake_sys / "class/hwmon/hwmon2").rename(fake_sys / "class/hwmon/hwmon7")
    answer = await (await client.post("/api/backup", json=backup, headers=FETCH)).json()
    assert answer["labels"] == labels.all() == {"/sys/class/hwmon/hwmon7/pwm1": "Front"}
    assert answer["settings"]["pwms"][0]["path"] == "/sys/class/hwmon/hwmon7/pwm1"


async def test_a_backup_never_takes_the_fan_of_another_chip(make_client: ClientMaker, fake_sys: Path) -> None:
    """The chip of the backup is not on this host: the fan is missing, and what is at its path is not touched."""
    client = await make_client()
    chip = "/sys/devices/platform/it87.2624"
    settings = {
        "drives": [DRIVE],
        "pwms": [{"path": PWM1, "start": 200, "stop": 75, "chip": chip}],
        "hwmons": [{"path": "/sys/class/hwmon/hwmon2/temp1_input", "chip": chip}],
    }
    backup = {"kind": "hddfancontrol-webui-backup", "version": 1, "settings": settings, "labels": {PWM1: "Front"}}
    response = await client.post("/api/backup", json=backup, headers=FETCH)
    assert response.status == 200
    answer = await response.json()
    aside = answer["settings"]["pwms"][0]["path"]
    assert aside != PWM1 and answer["labels"] == {aside: "Front"}
    status = await (await client.get("/api/status")).json()
    assert status["missing_pwms"] == [aside] and status["mode"] == "fans_missing" and len(status["missing_hwmons"]) == 1
    assert (fake_sys / "class/hwmon/hwmon2/pwm1_enable").read_text() == "5\n"
    # The same document as a normal save: the chip is the host's to say, as before.
    assert (await client.put("/api/settings", json=settings, headers=FETCH)).status == 200
    assert client.app[SUPERVISOR].settings.pwms[0].chip == "/sys/devices/platform/nct6775.656"


async def test_a_wrong_backup_changes_nothing(make_client: ClientMaker, monkeypatch: pytest.MonkeyPatch) -> None:
    """It is checked whole before anything is applied; a busy web UI and a disk that is full are told as for a save."""
    client = await make_client()
    before = client.app[SUPERVISOR].settings
    good = {"kind": "hddfancontrol-webui-backup", "settings": {"drives": [DRIVE]}, "labels": {DRIVE: "Parity"}}
    for change, error in (
        ({"kind": "x"}, "backup_invalid"),
        ({"settings": None}, "backup_invalid"),
        ({"settings": {"drives": ["/etc/passwd"]}}, "invalid_settings"),
        ({"labels": {"/etc/passwd": "x"}}, "invalid_label_key"),
        ({"labels": {DRIVE: "x" * 41}}, "invalid_label"),
    ):
        response = await client.post("/api/backup", json={**good, **change}, headers=FETCH)
        assert response.status == 400 and (await response.json())["error"] == error
    assert client.app[SUPERVISOR].settings is before and client.app[LABELS].all() == {}
    client.app[SUPERVISOR].test.running = True
    assert (await client.post("/api/backup", json=good, headers=FETCH)).status == 409
    client.app[SUPERVISOR].test.running = False

    def full(*args: Any) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(client.app[LABELS], "update", full)
    response = await client.post("/api/backup", json=good, headers=FETCH)
    assert response.status == 500 and (await response.json())["error"] == "save_failed"


async def test_no_sensor_scan_when_loading_modules_is_off(make_client: ClientMaker) -> None:
    """With LOAD_SENSOR_MODULES=false the API never runs sensors-detect or modprobe: 409 scan_disabled."""
    client = await make_client(load_modules=False)
    scan = await client.post("/api/sensors/scan", headers=FETCH)
    assert scan.status == 409 and (await scan.json())["error"] == "scan_disabled"


async def test_a_failed_sensor_scan_never_stays_running(make_client: ClientMaker) -> None:
    """A scan that raises ends as done with its error: the next scan is not refused as busy."""

    async def broken() -> SensorReport:
        raise RuntimeError("scan broken")

    client = await make_client(sensor_scan=broken)
    scan = await client.post("/api/sensors/scan", headers=FETCH)
    assert scan.status == 202
    data = (await settled(client))["sensors"]
    assert data["state"] == "done" and "scan broken" in data["detect_error"]
    again = await client.post("/api/sensors/scan", headers=FETCH)
    assert again.status == 202
    await settled(client)


async def test_a_sensor_scan_looks_for_missing_fan_chips(make_client: ClientMaker) -> None:
    """The scan may load the module of a missing fan chip: the supervisor looks for it at once, even after a failed scan."""

    async def broken() -> SensorReport:
        raise RuntimeError("scan broken")

    client = await make_client(sensor_scan=broken)
    looks: list[bool] = []

    async def recheck() -> bool:
        looks.append(True)
        raise RuntimeError("look broken")  # logged, never left running

    client.app[SUPERVISOR].recheck_fans = recheck  # type: ignore[method-assign]  # a stand-in that records the call
    assert (await client.post("/api/sensors/scan", headers=FETCH)).status == 202
    await settled(client)
    for _ in range(100):
        if looks:
            break
        await asyncio.sleep(0.02)
    assert looks
    assert any("look broken" in line["text"] for line in client.app[SUPERVISOR].logs.since(0))


async def test_slow_smart_reads_and_sensor_scans_answer_at_once(make_client: ClientMaker) -> None:
    """Both run in the background: one drive can take SMARTCTL_TIMEOUT, a scan RUN_TIMEOUT, more than the gateway waits.

    The page follows them through the status it asks for anyway
    (smart_refreshing, sensors.state) and reads the SMART data once over.
    """
    release = asyncio.Event()

    async def slow_reader(device: str) -> dict[str, Any]:
        await release.wait()
        return {"status": "ok", "model": "M"}

    async def slow_scan() -> SensorReport:
        await release.wait()
        return SensorReport(state="done")

    client = await make_client(sensor_scan=slow_scan, smart_reader=slow_reader)
    nvme = "/dev/disk/by-id/nvme-Samsung_980_S64"
    response = await client.put("/api/settings", json={"monitor_drives": [nvme]}, headers=FETCH)
    assert response.status == 200
    smart = await asyncio.wait_for(client.post("/api/smart", headers=FETCH), 2)
    assert smart.status == 202
    again = await asyncio.wait_for(client.post("/api/smart", headers=FETCH), 2)
    assert again.status == 202  # the same reading goes on
    assert (await (await client.get("/api/status")).json())["smart_refreshing"] is True
    scan = await asyncio.wait_for(client.post("/api/sensors/scan", headers=FETCH), 2)
    assert scan.status == 202 and (await scan.json())["state"] == "running"
    busy = await client.post("/api/sensors/scan", headers=FETCH)
    assert busy.status == 409
    assert (await (await client.get("/api/status")).json())["smart_readings"] == 0
    release.set()
    await settled(client)
    assert list(await (await client.get("/api/smart")).json()) == [nvme]
    assert (await (await client.get("/api/status")).json())["smart_readings"] == 1


async def test_labels_api(make_client: ClientMaker) -> None:
    """Labels are set without restarting anything, and checked."""
    client = await make_client()
    labels = await (await client.get("/api/labels")).json()
    assert labels == {}
    saved = await client.put("/api/labels", json={"key": PWM1, "label": "Front fan"}, headers=FETCH)
    assert await saved.json() == {PWM1: "Front fan"}
    bad = await client.put("/api/labels", json={"key": "/etc/x", "label": "a"}, headers=FETCH)
    assert bad.status == 400 and (await bad.json())["error"] == "invalid_label_key"
    response = await client.put("/api/labels", json={"key": PWM1}, headers=FETCH)
    assert response.status == 400


def test_static_files_need_no_inline_style() -> None:
    """The pages and scripts set no style attribute, which the CSP would block."""
    static = Path(__file__).parent.parent / "hddfancontrol_webui" / "static"
    # style: "unit" is an option of Intl.NumberFormat (fmtUnit), not a style of the page.
    pattern = re.compile(r"""\bstyle\s*[:=](?!\s*"unit")|setAttribute\(\s*["']style|<style""")
    for path in [*static.glob("*.js"), *static.glob("*.html")]:
        assert not pattern.search(path.read_text(encoding="utf-8")), path.name


async def test_read_only_api(make_client: ClientMaker) -> None:
    """With /sys read only, the status says so and nothing that writes the fans starts."""
    client = await make_client()
    client.server.app[SUPERVISOR].read_only = True
    status = await (await client.get("/api/status")).json()
    assert status["read_only"] is True and status["mode"] == "read_only"
    manual = await client.put("/api/manual", json={"enabled": True}, headers=FETCH)
    assert manual.status == 409 and (await manual.json())["error"] == "read_only"
    test = await client.post("/api/pwm-test", json={"paths": [PWM1]}, headers=FETCH)
    assert test.status == 409 and (await test.json())["error"] == "read_only"


async def test_notify_url_never_leaves_the_core_in_clear(make_client: ClientMaker) -> None:
    """Every answer with the settings masks notify_url; the masked value sent back keeps the saved address."""
    secret = "https://gotify.lan/message?token=AbC123"
    client = await make_client(env={"NOTIFY_URL": "https://ntfy.sh/env-topic-42"})
    data = await (await client.get("/api/settings")).json()
    assert data["source"] == "environment" and data["settings"]["notify_url"] == f"https://ntfy.sh/{NOTIFY_MASK}"
    saved = await client.put("/api/settings", json={"notify_url": secret, "notify_format": "gotify"}, headers=FETCH)
    assert saved.status == 200 and "AbC123" not in await saved.text()
    supervisor = client.app[SUPERVISOR]
    assert supervisor.settings.notify_url == secret
    # The page saves without touching the field: the document it got goes back as it is.
    shown = (await (await client.get("/api/settings")).json())["settings"]
    assert shown["notify_url"] == f"https://gotify.lan/message?token={NOTIFY_MASK}"
    again = await client.put("/api/settings", json={**shown, "notify_repeat_h": 2}, headers=FETCH)
    assert again.status == 200 and supervisor.settings.notify_url == secret and supervisor.settings.notify_repeat_h == 2
    edited = await client.put(
        "/api/settings", json={**shown, "notify_url": shown["notify_url"].replace("gotify", "evil")}, headers=FETCH
    )
    assert edited.status == 400 and (await edited.json())["problems"][0]["code"] == "notify_url_masked"
    assert supervisor.settings.notify_url == secret
    cleared = await client.put("/api/settings", json={**shown, "notify_url": ""}, headers=FETCH)
    assert cleared.status == 200 and supervisor.settings.notify_url == ""
    reset = await client.delete("/api/settings", headers=FETCH)
    assert (await reset.json())["settings"]["notify_url"] == f"https://ntfy.sh/{NOTIFY_MASK}"


async def test_notify_test_api(make_client: ClientMaker) -> None:
    """The test message needs a saved address. When it cannot be sent the page says so, and that the log has the reason."""
    client = await make_client()
    log: list[str] = []
    sent: list[str] = []
    fail = False

    async def sender(url: str, fmt: str, text: str, urgent: bool) -> None:
        if fail:
            raise NotifyError("down")
        sent.append(url)

    supervisor = client.app[SUPERVISOR]
    client.app[MONITOR].alerts = Alerts(lambda: supervisor.settings, log.append, sender)
    response = await client.post("/api/notify/test", headers=FETCH)
    assert response.status == 409 and (await response.json())["error"] == "no_notify_url"
    saved = await client.put("/api/settings", json={"notify_url": "https://ntfy.sh/x"}, headers=FETCH)
    assert saved.status == 200
    response = await client.post("/api/notify/test", headers=FETCH)
    assert response.status == 200 and sent == ["https://ntfy.sh/x"]
    fail = True
    response = await client.post("/api/notify/test", headers=FETCH)
    assert response.status == 502 and (await response.json())["error"] == "notify_failed"
    assert log == ["WARNING: cannot send the test notification (HFC-801): down"]
    forbidden = NotifyError("forbidden address", "notify_address_forbidden")

    async def refusing(url: str, fmt: str, text: str, urgent: bool) -> None:
        raise forbidden

    client.app[MONITOR].alerts = Alerts(lambda: supervisor.settings, lambda _: None, refusing)
    response = await client.post("/api/notify/test", headers=FETCH)
    assert response.status == 400 and (await response.json())["error"] == "notify_address_forbidden"
    status = await (await client.get("/api/status")).json()
    assert status["alerts"] == []


async def test_alert_notes_api(make_client: ClientMaker, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    """Notes are taken on known alerts only, and can be removed."""
    client = await make_client()
    response = await client.put("/api/alerts/ack", json={"key": "hot:sda", "acknowledged": True}, headers=FETCH)
    assert response.status == 404  # this app has no alerts
    supervisor = client.app[SUPERVISOR]
    alerts = Alerts(lambda: supervisor.settings, lambda _: None, store=client.app[MONITOR].history)
    client.app[MONITOR].alerts = alerts
    for body in ({"key": 1, "acknowledged": True}, {"key": "x"}, []):
        response = await client.put("/api/alerts/ack", json=body, headers=FETCH)
        assert response.status == 400
    response = await client.put("/api/alerts/ack", json={"key": "nothing", "acknowledged": True}, headers=FETCH)
    assert response.status == 404 and (await response.json())["error"] == "unknown_alert"
    await alerts.update({"hot:sda": ("drive_hot", {"drive": "sda", "temp": "51", "max": "50"})})
    response = await client.put("/api/alerts/ack", json={"key": "hot:sda", "acknowledged": True}, headers=FETCH)
    assert response.status == 200
    status = await (await client.get("/api/status")).json()
    assert status["alerts"][0]["acknowledged"] is True and "acknowledged" not in status
    await client.put("/api/alerts/ack", json={"key": "hot:sda", "acknowledged": False}, headers=FETCH)
    status = await (await client.get("/api/status")).json()
    assert status["alerts"][0]["acknowledged"] is False

    def full(_key: str, _signature: str) -> None:
        raise sqlite3.OperationalError("database or disk is full")

    client.app[MONITOR].history.save_note = full
    response = await client.put("/api/alerts/ack", json={"key": "hot:sda", "acknowledged": True}, headers=FETCH)
    assert response.status == 500 and (await response.json())["error"] == "save_failed"
    assert "Cannot save the notes on alerts (HFC-605): database or disk is full" in caplog.text
    status = await (await client.get("/api/status")).json()
    assert status["alerts"][0]["acknowledged"] is False  # what was not saved is not shown as noted


async def test_metrics(make_client: ClientMaker, fake_sys: Path) -> None:
    """The Prometheus text: every metric that a dashboard may be made of, by its name and its labels."""
    client = await make_client()
    (fake_sys / "class/hwmon/hwmon2/pwm2").write_text("100\n")
    gone = "/dev/disk/by-id/ata-GONE"
    fan = {"path": PWM1, "start": 80, "stop": 60}
    await client.put("/api/settings", json={"drives": [DRIVE], "monitor_drives": [DRIVE, gone], "pwms": [fan]}, headers=FETCH)
    await client.put("/api/labels", json={"key": PWM1, "label": 'Back "1"'}, headers=FETCH)
    monitor = client.app[MONITOR]
    monitor.history.save_smart(DRIVE, {"status": "warning", "warnings": ["crc_errors"]})
    monitor.history.save_smart(gone, {"status": "ok"})  # what it said last, before it went
    monitor.alerts = Alerts(monitor._settings, lambda _: None)
    monitor.alerts.active = {key: {"kind": "drive_hot", "params": {}, "since": 0} for key in ("hot:a", "hot:b")}
    measures = [{"device": "sda", "temp_celcius": 41.5}, {"device": "sdz Old", "temp_celcius": None}]
    line = {"time_utc": datetime.now(UTC).isoformat(), "measures": measures}
    client.app[TEMP_LOG].path.write_text(json.dumps(line) + "\n")
    response = await client.get("/metrics")
    assert response.status == 200 and response.content_type == "text/plain"
    assert response.headers["Cache-Control"] == "no-store"
    lines = (await response.text()).splitlines()
    sda, sdz = 'drive="sda",model="ST4000VN006",label=""', 'drive="sdz",model="Old",label=""'
    pwm1 = f'fan="{PWM1}",chip="nct6798",label="Back \\"1\\"",chosen="true"'  # quotes escaped
    pwm2 = 'fan="/sys/class/hwmon/hwmon2/pwm2",chip="nct6798",label="",chosen="false"'
    assert [line for line in lines if not line.startswith("#")] == [
        "hddfancontrol_up 1",
        f'hddfancontrol_info{{version="{VERSION}",mode="running",control_mode="curve"}} 1',
        "hddfancontrol_failsafe 0",
        f"hddfancontrol_drive_temperature_celsius{{{sda}}} 41.5",
        f"hddfancontrol_drive_asleep{{{sda}}} 0",
        f"hddfancontrol_drive_asleep{{{sdz}}} 1",
        f"hddfancontrol_fan_pwm_percent{{{pwm1}}} 100",
        f"hddfancontrol_fan_pwm_percent{{{pwm2}}} 39.2",
        f"hddfancontrol_fan_rpm{{{pwm1}}} 812",
        f'hddfancontrol_fan_target_ratio{{fan="{PWM1}",label="Back \\"1\\""}} 1',
        f'hddfancontrol_smart_ok{{device="{DRIVE}",drive="sda",status="warning"}} 0',
        f'hddfancontrol_smart_ok{{device="{gone}",drive="",status="missing"}} 0',
        f'hddfancontrol_smart_warnings{{device="{DRIVE}"}} 1',
        f'hddfancontrol_smart_warnings{{device="{gone}"}} 0',
        'hddfancontrol_alerts_active{kind="drive_hot"} 2',
    ]
    named = {line.split("{")[0].split(" ")[0] for line in lines if not line.startswith("#")}
    for kind in ("HELP", "TYPE"):  # each has its own, once
        about = [line.split(" ")[2] for line in lines if line.startswith(f"# {kind} ")]
        assert set(about) == named and len(about) == len(named)
    assert (await (await client.get("/api/status")).json())["latest"]["stale"] is False
    # hddfancontrol hangs, or does not run: these are not the temperatures of now, and no line has their time.
    line["time_utc"] = (datetime.now(UTC) - timedelta(minutes=10)).isoformat()
    client.app[TEMP_LOG].path.write_text(json.dumps(line) + "\n")
    later = (await (await client.get("/metrics")).text()).splitlines()
    left_out = ("hddfancontrol_drive_temperature_celsius{", "hddfancontrol_drive_asleep{")
    assert [text for text in later if text.startswith(left_out)] == []
    assert [text for text in lines if not text.startswith(left_out)] == later
    assert (await (await client.get("/api/status")).json())["latest"]["stale"] is True


@pytest.mark.parametrize("why", ["failsafe", "safety", "error"])
async def test_metrics_say_that_the_fans_are_at_full_speed_for_safety(
    make_client: ClientMaker, monkeypatch: pytest.MonkeyPatch, why: str
) -> None:
    """Stale temperatures, a hot drive in manual control, an error of the control: each one alone is enough."""
    client = await make_client()
    supervisor = client.app[SUPERVISOR]
    status = supervisor.status()
    assert not (status["fans"]["auto"]["failsafe"] or status["fans"]["safety"] or status["fans"]["error"])
    (status["fans"]["auto"] if why == "failsafe" else status["fans"])[why] = "stale" if why == "error" else True
    monkeypatch.setattr(supervisor, "status", lambda: status)
    assert "hddfancontrol_failsafe 1" in (await (await client.get("/metrics")).text()).splitlines()


async def test_history_csv(make_client: ClientMaker) -> None:
    """The history as a CSV download, with the names given to fans."""
    client = await make_client()
    await client.put("/api/labels", json={"key": PWM1, "label": "Back 1"}, headers=FETCH)
    history = client.app[MONITOR].history
    history.record(int(time.time()) - 60, [("pwm", PWM1, 50.0), ("temp", DRIVE, 41.5)])
    response = await client.get("/api/history.csv?hours=1")
    assert response.status == 200 and response.content_type == "text/csv" and response.charset == "utf-8"
    assert "Content-Length" not in response.headers  # sent while it is read
    head = await client.head("/api/history.csv?hours=1")  # on the same connection: a body would spoil the next answer
    assert head.status == 200 and head.headers["Content-Disposition"] == response.headers["Content-Disposition"]
    assert 'filename="hddfancontrol-history-1h.csv"' in response.headers["Content-Disposition"]
    lines = (await response.text()).splitlines()
    assert lines[0] == "time_utc,kind,name,label,value" and len(lines) == len(set(lines)) >= 3
    assert any(line.endswith(f"pwm,{PWM1},Back 1,50.0") for line in lines)
    assert any(f"temp,{DRIVE},,41.5" in line for line in lines)
    # Each series is written over the one before: nothing of a longer one is left.
    assert all(re.fullmatch(r"20[0-9T:-]{17}Z,(pwm|rpm|temp),/[^,]+,[^,]*,[0-9.]+", line) for line in lines[1:])
    assert (await client.get("/api/history.csv?hours=x")).status == 400
    assert (await client.get("/api/history.csv?hours=0")).status == 400
    # A name that a spreadsheet would run as a formula is written as text.
    await client.put("/api/labels", json={"key": PWM1, "label": "=HYPERLINK(1)"}, headers=FETCH)
    lines = (await (await client.get("/api/history.csv?hours=1")).text()).splitlines()
    assert any(line.endswith(f"pwm,{PWM1},'=HYPERLINK(1),50.0") for line in lines)


async def test_history_csv_left_in_the_middle(
    make_client: ClientMaker, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Whoever downloads it goes away: the rest is not read, and nothing is logged."""
    read = []

    def many(*_: Any) -> Any:
        for number in range(200):
            read.append(number)
            yield {"kind": "temp", "name": f"/dev/{number}", "points": [[1_800_000_000 + i, 40.0] for i in range(5000)]}

    client = await make_client()
    client.server.handler.handler_cancellation = False  # only the server of the tests cancels the handler then
    monkeypatch.setattr(History, "read_series", many)
    response = await client.get("/api/history.csv")
    await response.content.readexactly(1000)
    response.close()
    before = -1
    while before != len(read):
        before = len(read)
        await asyncio.sleep(0.1)
    assert 0 < len(read) < 200 and "Error handling request" not in caplog.text


async def test_history_csv_without_samples_or_database(make_client: ClientMaker, monkeypatch: pytest.MonkeyPatch) -> None:
    """Nothing recorded: the names of the columns alone. A database that cannot be read is an error, not an empty file."""
    client = await make_client()
    monkeypatch.setattr(History, "read_series", lambda *_: iter(()))
    assert await (await client.get("/api/history.csv")).text() == "time_utc,kind,name,label,value\r\n"

    def broken(*_: Any) -> Any:
        raise sqlite3.DatabaseError("database disk image is malformed")
        yield

    monkeypatch.setattr(History, "read_series", broken)
    assert (await client.get("/api/history.csv")).status == 503


async def test_history_csv_that_stops_in_the_middle(
    make_client: ClientMaker, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The database stops answering while it is read: the download fails, and never passes for the whole history."""

    def one(*_: Any) -> Any:
        yield {"kind": "temp", "name": DRIVE, "points": [[1_800_000_000, 40.0]]}
        raise sqlite3.OperationalError("the disk does not answer")

    client = await make_client()
    monkeypatch.setattr(History, "read_series", one)
    response = await client.get("/api/history.csv")
    assert response.status == 200
    with pytest.raises(ClientPayloadError):
        await response.text()
    assert "Cannot read the rest of the history (HFC-605): the disk does not answer" in caplog.text
    assert "Error handling request" not in caplog.text
    assert (await client.get("/api/status")).status == 200


async def test_a_database_that_does_not_answer(
    make_client: ClientMaker, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The page is told so, whatever it asks of the history; the metrics go on with the SMART data read last."""
    logged: list[str] = []
    client = await make_client(env={"MONITOR_DRIVES": DRIVE})
    monitor = client.app[MONITOR]
    monitor._log = logged.append
    monitor.history.save_smart(DRIVE, {"status": "failing", "warnings": []})
    failing = f'hddfancontrol_smart_ok{{device="{DRIVE}",drive="sda",status="failing"}} 0'
    assert failing in await (await client.get("/metrics")).text()

    def hangs(*_: Any) -> Any:
        raise TimeoutError("the disk does not answer")

    monkeypatch.setattr(monitor.history._disk, "call", hangs)
    for path in ("history", "history.csv", "smart", f"smart/history?device={DRIVE}", "drives/archived"):
        answer = await client.get(f"/api/{path}")
        assert answer.status == 503 and (await answer.json())["error"] == "history_unavailable", path
    said = "Cannot read history.db (HFC-605): the disk does not answer"
    assert caplog.text.count(said) == 1  # a page that is open asks again and again: once an hour will do
    monkeypatch.setattr(web_module, "HISTORY_ERROR_S", 0.0)
    await client.get("/api/smart")
    assert caplog.text.count(said) == 2
    refused = await client.post("/api/drives/archive", json={"device": DRIVE}, headers=FETCH)
    assert refused.status == 503 and (await refused.json())["error"] == "history_unavailable"
    lines = [line["text"] for line in client.app[SUPERVISOR].logs.since(0) if line["source"] == "audit"]
    assert lines == ["POST /api/drives/archive by '?' from ?: 503"]
    metrics = await client.get("/metrics")
    assert metrics.status == 200 and failing in await metrics.text()
    assert logged == [
        "ERROR: reading the SMART data failed, trying again (HFC-904): OperationalError: the disk does not answer"
    ]
    monkeypatch.undo()
    assert (await client.get("/api/smart")).status == 200
    assert logged[1:] == ["reading the SMART data works again"]


def test_csv_cells_that_start_a_formula() -> None:
    """=, +, -, @, tab and carriage return at the start of a text cell get a quote; numbers stay numbers."""
    from hddfancontrol_webui.web import _csv_cell

    assert [_csv_cell(v) for v in ("=1+1", "+1", "-1", "@SUM(A1)", "\tx", "\rx", "Back 1", "")] == [
        "'=1+1",
        "'+1",
        "'-1",
        "'@SUM(A1)",
        "'\tx",
        "'\rx",
        "Back 1",
        "",
    ]
    assert _csv_cell(-5.0) == -5.0


async def test_bays_api(make_client: ClientMaker) -> None:
    """The bay map is read and stored; a bad one is refused with its code."""
    client = await make_client()
    assert await (await client.get("/api/bays")).json() == {"rows": 0, "cols": 0, "slots": []}
    response = await client.put("/api/bays", json={"rows": 1, "cols": 2, "slots": [DRIVE, ""]}, headers=FETCH)
    assert response.status == 200 and (await response.json())["slots"] == [DRIVE, ""]
    wide = await client.put("/api/bays", json={"rows": 50, "cols": 1, "slots": [""] * 50}, headers=FETCH)
    assert wide.status == 400 and (await wide.json())["problems"][0]["params"] == {"min": 0, "max": 12}
    bad = await client.put("/api/bays", json={"rows": 1, "cols": 1, "slots": ["/tmp/x"]}, headers=FETCH)
    assert bad.status == 400 and (await bad.json())["error"] == "invalid_dev_path"


async def test_the_status_names_the_run(make_client: ClientMaker) -> None:
    """The same at every status and another at every start: a page that is still open from the run before sees it."""
    client = await make_client()
    first, again = [(await (await client.get("/api/status")).json())["run"] for _ in range(2)]
    app = client.app
    other = create_app(app[SUPERVISOR], app[HARDWARE], app[TEMP_LOG], app[HISTORY], app[MONITOR], app[LABELS])
    assert first == again != other[STATE]["run"] and len(first) == 16


async def test_the_status_tells_the_pages_what_to_read_again(make_client: ClientMaker) -> None:
    """It counts the changes of the names and of the bays, whoever makes them, as it does those of the settings."""
    client = await make_client()

    async def revisions() -> tuple[int, int]:
        """Those of the names and of the bays."""
        status = await (await client.get("/api/status")).json()
        return status["labels_revision"], status["bays_revision"]

    labels, bays = await revisions()
    assert (await client.put("/api/labels", json={"key": DRIVE, "label": "Parity"}, headers=FETCH)).status == 200
    assert await revisions() == (labels + 1, bays)
    bay_map = {"rows": 1, "cols": 1, "slots": [DRIVE]}
    assert (await client.put("/api/bays", json=bay_map, headers=FETCH)).status == 200
    assert await revisions() == (labels + 1, bays + 1)
    assert (await client.put("/api/labels", json={"key": "sda", "label": "x"}, headers=FETCH)).status == 400
    for path in ("/api/labels", "/api/bays"):
        await client.get(path)
    assert await revisions() == (labels + 1, bays + 1)


async def test_cron_preview(make_client: ClientMaker) -> None:
    """The next runs or stretches of an expression, in the wall clock of the server; a wrong one is a 400."""
    client = await make_client()
    data = await (await client.get("/api/cron", params={"expr": "0 3 * * *"})).json()
    assert len(data["runs"]) == 3 and all(run.endswith("T03:00") for run in data["runs"]) and data["zone"]
    data = await (await client.get("/api/cron", params={"expr": "* 22-23,0-6 * * *", "windows": "1"})).json()
    assert len(data["windows"]) == 3 and all(end.endswith("T07:00") for _, end in data["windows"])
    data = await (await client.get("/api/cron", params={"expr": "0 0 29 2 mon"})).json()
    assert len(data["runs"]) == 3
    bad = await client.get("/api/cron", params={"expr": "0 24 * * *"})
    body = await bad.json()
    assert bad.status == 400 and body["error"] == "cron_range" and body["problems"][0]["params"]["max"] == 23
    odd = await client.get("/api/cron", params={"expr": "² * * * *"})
    assert odd.status == 400 and (await odd.json())["error"] == "cron_value"
    odd_settings = await client.put("/api/settings", json={"drive_temp_max": 10**400}, headers=FETCH)
    assert odd_settings.status == 400


async def test_cron_preview_far_runs(make_client: ClientMaker, monkeypatch: pytest.MonkeyPatch) -> None:
    """Runs past the search limit are left out."""
    from hddfancontrol_webui import cron

    client = await make_client()
    monkeypatch.setattr(cron, "SEARCH_DAYS", 400)
    data = await (await client.get("/api/cron", params={"expr": "0 0 29 2 *"})).json()
    assert len(data["runs"]) <= 1


async def test_audit_log(make_client: ClientMaker) -> None:
    """Every change is logged with the user and address the gateway sent; reads are not."""
    client = await make_client()
    headers = {**FETCH, "X-Webui-User": "anto", "X-Webui-Client": "192.168.1.5"}
    await client.post("/api/restart", headers=headers)
    await client.put("/api/labels", json=[], headers=headers)
    await client.get("/api/settings", headers=headers)
    await client.put("/api/history.csv", headers=headers)
    lines = [line["text"] for line in client.app[SUPERVISOR].logs.since(0) if line["source"] == "audit"]
    assert lines[0] == "POST /api/restart by 'anto' from 192.168.1.5: 200"
    assert lines[1].startswith("PUT /api/labels by 'anto' from 192.168.1.5: 400")
    assert lines[2] == "PUT /api/history.csv by 'anto' from 192.168.1.5: 405"
    await client.post("/api/restart%0Afake", headers=headers)
    lines = [line["text"] for line in client.app[SUPERVISOR].logs.since(0) if line["source"] == "audit"]
    assert lines[3] == "POST /api/restart%0Afake by 'anto' from 192.168.1.5: 404" and len(lines) == 4

    async def broken() -> None:
        raise RuntimeError("broken")

    client.app[SUPERVISOR].restart = broken  # type: ignore[method-assign]  # an unexpected error of a handler
    assert (await client.post("/api/restart", headers=headers)).status == 500
    lines = [line["text"] for line in client.app[SUPERVISOR].logs.since(0) if line["source"] == "audit"]
    assert lines[4] == "POST /api/restart by 'anto' from 192.168.1.5: 500"


def test_audit_log_counts_repeats() -> None:
    """The same line again within a minute of when it was logged is counted; a steady stream still shows every minute."""
    lines: list[str] = []
    now = [0.0]
    audit = web_module.AuditLog(lines.append, lambda: now[0])
    for _ in range(90):  # one a second for 90 s
        audit.write("PUT /api/manual/pwm by 'anto' from x: 200")
        now[0] += 1
    audit.write("PUT /api/manual by 'anto' from x: 200")
    audit.write("PUT /api/manual by 'anto' from x: 200")
    audit.flush()
    audit.flush()
    audit.write("PUT /api/manual by 'anto' from x: 200")  # after a flush: logged again
    assert lines == [
        "PUT /api/manual/pwm by 'anto' from x: 200",
        "PUT /api/manual/pwm by 'anto' from x: 200 (and 59 more like it)",
        "PUT /api/manual/pwm by 'anto' from x: 200",
        "PUT /api/manual/pwm by 'anto' from x: 200 (and 29 more like it)",
        "PUT /api/manual by 'anto' from x: 200",
        "PUT /api/manual by 'anto' from x: 200 (and 1 more like it)",
        "PUT /api/manual by 'anto' from x: 200",
    ]


async def test_audit_log_count_is_logged_when_its_minute_ends(monkeypatch: pytest.MonkeyPatch) -> None:
    """With the loop running, the count of a run is logged when its window ends, without waiting for another line."""
    monkeypatch.setattr(web_module, "AUDIT_REPEAT_S", 0.05)
    lines: list[str] = []
    audit = web_module.AuditLog(lines.append)
    for _ in range(3):
        audit.write("POST /api/restart by 'anto' from x: 200")
    await asyncio.sleep(0.15)
    assert lines == ["POST /api/restart by 'anto' from x: 200", "POST /api/restart by 'anto' from x: 200 (and 2 more like it)"]


async def test_audit_log_forgets_the_window_of_a_line_when_another_comes() -> None:
    """The timer of a run does not outlive it: it would end the window of the next run before its time."""
    lines: list[str] = []
    audit = web_module.AuditLog(lines.append)
    audit.write("a")
    audit.write("a")
    timer = audit._timer
    assert timer is not None and not timer.cancelled()
    audit.write("b")
    assert timer.cancelled() and audit._timer is None
    assert lines == ["a", "a (and 1 more like it)", "b"]


async def test_the_stop_ends_a_scan_and_logs_what_was_only_counted(make_client: ClientMaker) -> None:
    """A sensor scan of the page that still runs is ended with the core, and the last lines of the audit are complete."""
    ended: list[str] = []

    async def endless() -> SensorReport:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            ended.append("cancelled")
            raise
        raise AssertionError("an event that nobody sets")

    client = await make_client(sensor_scan=endless)
    logs = client.app[SUPERVISOR].logs
    assert (await client.post("/api/sensors/scan", headers=FETCH)).status == 202
    for _ in range(3):
        assert (await client.post("/api/sensors/scan", headers=FETCH)).status == 409  # one runs already
    await asyncio.sleep(0)
    assert ended == []
    await client.close()
    assert ended == ["cancelled"]
    audit = [line["text"] for line in logs.since(0) if line["source"] == "audit"]
    assert len(audit) == 3 and audit[-1] == f"{audit[-2]} (and 2 more like it)", audit


async def test_only_the_gateway_may_connect(make_client: ClientMaker, tmp_path: Path) -> None:
    """With peers, a connection from another user (or not over a Unix socket) is refused."""
    import os

    import aiohttp

    tcp = await make_client(peers=frozenset({os.getuid()}))
    refused = await tcp.get("/api/status")
    assert refused.status == 403 and (await refused.json())["error"] == "forbidden"
    app = tcp.app
    for peers, status in ((frozenset({os.getuid()}), 200), (frozenset({os.getuid() + 12345}), 403)):
        app = create_app(
            app[SUPERVISOR], app[HARDWARE], app[TEMP_LOG], app[MONITOR].history, app[MONITOR], app[LABELS], peers=peers
        )
        runner = web.AppRunner(app)
        await runner.setup()
        path = tmp_path / f"core-{status}.sock"
        await web.UnixSite(runner, str(path)).start()
        async with aiohttp.ClientSession(connector=aiohttp.UnixConnector(path=str(path))) as session:
            async with session.get("http://core/healthz") as response:
                assert response.status == status
        await runner.cleanup()


async def test_bmc_in_the_api(make_client: ClientMaker, monkeypatch: pytest.MonkeyPatch) -> None:
    """Without a BMC the status says so; the fans of a BMC cannot get a PWM test."""
    client = await make_client()
    status = await (await client.get("/api/status")).json()
    assert status["bmc"] is None
    hardware = client.server.app[HARDWARE]
    monkeypatch.setattr(hardware, "pwm_paths", lambda: {PWM1, BMC_PWM})
    response = await client.post("/api/pwm-test", json={"paths": [PWM1, BMC_PWM]}, headers=FETCH)
    assert response.status == 400 and (await response.json())["error"] == "bmc_no_test"
    assert (await client.get("/api/bmc")).status == 404
    assert (await client.put("/api/bmc", json={}, headers=FETCH)).status == 404


async def test_bmc_configuration(make_client: ClientMaker, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The IPMI tab reads and stores the configuration of a BMC; a bad one gets its problems."""
    bmc = Bmc(config_dir=tmp_path)
    monkeypatch.setattr(bmc, "present", True)
    monkeypatch.setattr(bmc, "vendor", "dell")
    client = await make_client(bmc=bmc)
    status = await (await client.get("/api/status")).json()
    assert status["bmc"]["name"] == "iDRAC" and not status["bmc"]["drives_fans"] and status["bmc"]["revision"] == 0
    data = await (await client.get("/api/bmc")).json()
    assert data["config"]["control"] == "bmc" and data["profiles"]["normal"]
    response = await client.put("/api/bmc", json={"model": "dell-r730", "control": "webui", "min_percent": 15}, headers=FETCH)
    assert response.status == 200 and (await response.json())["model"] == "dell-r730"
    assert bmc.drives_fans and (tmp_path / "bmc.json").exists()
    response = await client.put("/api/bmc", json={"model": "hpe-ml350-gen9"}, headers=FETCH)
    assert response.status == 400 and (await response.json())["error"] == "bmc_model_vendor"
    response = await client.put("/api/bmc", json={"min_percent": 1}, headers=FETCH)
    body = await response.json()
    assert response.status == 400 and body["problems"][0]["field"] == "min_percent"
    status = await (await client.get("/api/status")).json()
    assert status["bmc"]["revision"] == 1  # an open page reads it again for what was saved, not for what was refused

    def broken(_data: Any) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(bmc, "set_config", broken)
    response = await client.put("/api/bmc", json={}, headers=FETCH)
    assert response.status == 500


async def test_support(make_client: ClientMaker, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The support request: the system, the host report, the hardware log lines with addresses masked."""
    client = await make_client()
    logs = client.server.app[SUPERVISOR].logs
    logs.add("sensors", "Loaded nct6775")
    logs.add("gateway", "Login of admin (from 192.168.1.20)")
    logs.add("webui", "Listening on 10.0.0.5 and fe80::1")
    logs.add("webui", "ERROR: Cannot copy TLS_CERT and TLS_KEY for the gateway: No such file: '/certs/nas.example.com.pem'")
    for mark, runs_in in ((tmp_path / "none", "bare metal"), (tmp_path, "Docker image")):  # /.dockerenv is there, or not
        monkeypatch.setattr(web_module, "CONTAINER_MARKS", (tmp_path / "none", mark))
        data = await (await client.get("/api/support")).json()
        assert data["system"] == f"{runs_in} {VERSION}, kernel {os.uname().release}"
    # What is wrong and the chips of the scan first, where a link that is too long is not cut, then the report of the form.
    assert data["host"] == f"== problems now\nnone\n== sensors-detect\nnot run\n{client.app[HARDWARE].report()}"
    chips = [
        DetectedChip("ITE IT8686E Super IO Sensors", "to-be-written", 0xA40),
        DetectedChip(chip_id=0xD802, family="Nuvoton"),
    ]
    modules = [ModuleResult("nct6775", "failed", "not found"), ModuleResult("coretemp", "loaded")]
    client.app[STATE]["sensors"] = SensorReport(state="done", chips=chips, modules=modules)
    client.app[STATE]["checks"] = [{"code": "time_zone_unknown", "params": {"tz": "Rome"}}]
    alerts = client.app[MONITOR].alerts = Alerts(client.app[MONITOR]._settings, lambda _: None)
    await alerts.update(
        {"a": ("fan_stalled", {"fan": "Front"}), "b": ("smart_warning", {"warnings": ["crc_errors", "worn_out"]})}
    )
    client.app[SUPERVISOR].store.unusable = ("environment",)
    client.app[SUPERVISOR].read_only = True
    client.app[SUPERVISOR].fans.error, client.app[SUPERVISOR].fans.auto.failsafe = "ValueError: x", True
    host = (await (await client.get("/api/support")).json())["host"]
    assert host.startswith(
        "== problems now\nHFC-110 HFC-111 HFC-112 HFC-114 HFC-203 HFC-207 HFC-208 HFC-427 HFC-430 HFC-602\n"
        "== sensors-detect\nITE IT8686E at 0xa40: driver to-be-written\nNuvoton (ID 0xd802): unknown chip\n== board\n"
    )
    assert "[sensors] Loaded nct6775" in data["logs"] and "gateway" not in data["logs"]
    assert "[webui] Listening on <address> and <address>" in data["logs"] and "example.com" not in data["logs"]
    assert data["bmc"] == ""  # no BMC on this host


async def test_support_with_a_bmc(make_client: ClientMaker, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """With a BMC the request fills the form's ipmitool field too, its firmware left as it is."""
    bmc = Bmc(config_dir=tmp_path)
    monkeypatch.setattr(bmc, "present", True)
    monkeypatch.setattr(bmc, "vendor", "dell")
    monkeypatch.setattr(bmc, "firmware", "2.83.83.83")
    client = await make_client(bmc=bmc)
    data = await (await client.get("/api/support")).json()
    assert data["bmc"].startswith("== bmc, as the web UI sees it\niDRAC 2.83.83.83 on ?\n")
    assert data["host"].startswith("== problems now\nnone\n")
    for handback, code in {"stale": 242, "no_cpu_temp": 244, "Inlet Temp 43 °C": 243}.items():
        bmc.state.handback, bmc.state.error = handback, "no answer" if handback == "stale" else None
        data = await (await client.get("/api/support")).json()
        assert data["host"].startswith(f"== problems now\nHFC-{code}\n")


async def test_support_begins_with_the_codes_of_now(make_client: ClientMaker, fake_sys: Path) -> None:
    """Those of every banner: also of manual control, of fans whose chip is gone, and of a host where no fan was found."""
    client = await make_client()
    supervisor, state = client.app[SUPERVISOR], client.app[STATE]

    async def codes() -> str:
        """The codes of a support request made now."""
        first, told = (await (await client.get("/api/support")).json())["host"].splitlines()[:2]
        assert first == "== problems now"
        return str(told)

    state["sensors"] = SensorReport(state="done")
    assert await codes() == "none"
    state["sensors"] = SensorReport(state="done", detect_error="exit code 255: Sysfs not mounted?")
    assert await codes() == "HFC-117"
    state["sensors"] = SensorReport(state="done")
    supervisor.fans.safety = True
    for reason, code in {"hot": "HFC-206", "stale": "HFC-207"}.items():
        supervisor.fans.safety_reason = reason
        assert await codes() == code
    supervisor.fans.safety = False
    supervisor.missing_pwms = ["/sys/class/hwmon/hwmon9/pwm1"]
    supervisor.store.unusable = ("file",)
    assert await codes() == "HFC-201 HFC-601"
    # Two alerts have a banner of their own, and the one of a safety measure says which it is.
    alerts = client.app[MONITOR].alerts = Alerts(client.app[MONITOR]._settings, lambda _: None)
    await alerts.update({"safety": ("safety", {}), "fans_missing": ("fans_missing", {"fans": "Front"})})
    supervisor.store.unusable, supervisor.fans.auto.failsafe = (), True
    assert await codes() == "HFC-201 HFC-207"
    client.app[MONITOR].alerts, supervisor.missing_pwms, supervisor.fans.auto.failsafe = None, [], False
    shutil.rmtree(fake_sys / "class/hwmon/hwmon2")
    assert await codes() == "HFC-113"
    state["sensors"] = SensorReport()  # LOAD_SENSOR_MODULES=false: the Fans tab says the same
    assert await codes() == "HFC-113"
    state["sensors"] = SensorReport(state="running")  # nobody knows yet
    assert await codes() == "none"


async def test_support_hides_the_serial_numbers(make_client: ClientMaker) -> None:
    """A drive's /dev/disk/by-id name holds its serial number: the support request gives its kernel name, or <drive>."""
    client = await make_client()
    logs = client.server.app[SUPERVISOR].logs
    logs.add(
        "hddfancontrol", f"Starting: hddfancontrol daemon --drives {DRIVE} /dev/disk/by-id/ata-GONE_SERIAL9 --interval 20s"
    )
    logs.add(
        "fan-control", "Own limits: ata-ST4000VN006-3CW104_ZW627CWW max 50 °C; nvme-eui.0025385b71b0a1c2 min 40 °C, max 60 °C"
    )
    logs.add("webui", "The fan chip moved: /dev/disk/by-path/pci-0000:00:17.0-ata-1 stays")
    data = (await (await client.get("/api/support")).json())["logs"]
    assert "ZW627CWW" not in data and "GONE_SERIAL9" not in data and "0025385b71b0a1c2" not in data
    assert "--drives sda <drive> --interval" in data
    assert "Own limits: sda max 50 °C; <drive> min 40 °C, max 60 °C" in data
    assert "/dev/disk/by-path/pci-" in data  # no serial in a path name


def test_mask_drives() -> None:
    """Every by-id name goes, with or without its folder; known ones become their kernel name."""
    names = {"/dev/disk/by-id/wwn-0x5000c500a1b2c3d4": "sdb"}
    text = "wwn-0x5000c500a1b2c3d4, /dev/disk/by-id/scsi-SATA_X_Y#1=2, (usb-Kingston_ABC-0:0) and sda"
    assert mask_drives(text, names) == "sdb, <drive>, (<drive>) and sda"


def test_mask_addresses() -> None:
    """IPv4 and IPv6 addresses go; times, versions and chip names stay."""
    text = "from 192.168.1.20, fe80::1, 2a02:1:2:3:4::9 and [::1]:28462 at 10:17:02, v0.10.1, nct6775.656"
    assert (
        mask_addresses(text) == "from <address>, <address>, <address> and [<address>]:28462 at 10:17:02, v0.10.1, nct6775.656"
    )


async def test_archive_restore_and_delete_a_drive_that_is_gone(make_client: ClientMaker) -> None:
    """A monitored drive that is gone can be archived (data kept), restored, or deleted with all it left behind."""
    client = await make_client()
    gone = "/dev/disk/by-id/ata-GONE_1"
    alias = "/dev/disk/by-id/wwn-0x5000000000000009"
    other = "/dev/disk/by-id/ata-GONE_2"
    controlled = "/dev/disk/by-id/ata-GONE_3"
    document = {"drives": [controlled], "monitor_drives": [DRIVE, gone, other, controlled]}
    assert (await client.put("/api/settings", json=document, headers=FETCH)).status == 200
    monitor = client.app[MONITOR]
    history = monitor.history
    for device in (DRIVE, gone):
        history.save_smart(device, {"status": "ok", "model": "M"})
    history.record(int(time.time()), [("temp", alias, 30.0)])

    smart = await (await client.get("/api/smart")).json()
    assert smart[gone]["missing"] is True and "missing" not in smart[DRIVE]
    assert smart[DRIVE]["health"] == {
        "risk": "unknown",
        "band": None,
        "afr": None,
        "ratio": None,
        "times": None,
        "attributes": [],
        "growing": [],
        "life": None,
    }

    async def post(action: str, body: Any) -> tuple[int, Any]:
        response = await client.post(f"/api/drives/{action}", json=body, headers=FETCH)
        return response.status, await response.json()

    for body in ({}, {"device": 1}, {"device": "/etc/passwd"}, []):
        assert (await post("archive", body))[0] == 400
    assert await post("archive", {"device": "/dev/disk/by-id/ata-NONE"}) == (
        404,
        {"error": "unknown_drive", "ref": "HFC-314", "problems": []},
    )
    assert (await post("archive", {"device": DRIVE}))[1]["error"] == "drive_present"
    assert (await post("archive", {"device": controlled}))[1]["error"] == "drive_controlled"
    assert (await post("delete", {"device": DRIVE}))[0] == 409
    assert (await post("delete", {"device": controlled}))[0] == 409
    assert (await post("restore", {"device": gone}))[0] == 404

    status, answer = await post("archive", {"device": gone})
    assert status == 200 and answer[gone]["model"] == "M" and answer[gone]["present"] is False and answer[gone]["archived"]
    assert gone not in client.app[SUPERVISOR].settings.monitor_drives
    assert await (await client.get("/api/drives/archived")).json() == answer
    assert gone not in await (await client.get("/api/smart")).json()
    # The hourly tidy keeps the data of an archived drive.
    await asyncio.to_thread(monitor.tidy)
    assert gone in history.smart()

    status, answer = await post("restore", {"device": gone})
    assert status == 200 and answer == {}
    assert gone in client.app[SUPERVISOR].settings.monitor_drives

    history.remember_ids(gone, [gone, alias])
    await client.put("/api/labels", json={"key": alias, "label": "Old"}, headers=FETCH)
    await client.put("/api/bays", json={"rows": 1, "cols": 2, "slots": [gone, DRIVE]}, headers=FETCH)
    await post("archive", {"device": gone})
    status, answer = await post("delete", {"device": gone})
    assert status == 200 and answer == {}
    assert gone not in history.smart() and history.query(1)["series"] == []
    assert await (await client.get("/api/labels")).json() == {}
    assert (await (await client.get("/api/bays")).json())["slots"] == ["", DRIVE]

    # A monitored drive that is gone can be deleted without archiving it first.
    assert (await post("delete", {"device": other}))[0] == 200
    assert client.app[SUPERVISOR].settings.monitor_drives == (DRIVE, controlled)
    assert (await post("delete", {"device": other}))[0] == 404


async def test_smart_history_api(make_client: ClientMaker) -> None:
    """The trend of a monitored or archived drive; anything else is refused."""
    client = await make_client()
    assert (await client.put("/api/settings", json={"monitor_drives": [DRIVE]}, headers=FETCH)).status == 200
    history = client.app[MONITOR].history
    history.record_smart(DRIVE, {"reallocated_sectors": 4}, ts=1_800_000_000)
    answer = await (await client.get("/api/smart/history", params={"device": DRIVE})).json()
    assert answer == {"series": {"reallocated_sectors": [[1_800_000_000, 4.0]]}}
    assert (await client.get("/api/smart/history", params={"device": "/etc/x"})).status == 400
    assert (await client.get("/api/smart/history")).status == 400
    assert (await client.get("/api/smart/history", params={"device": "/dev/sdz"})).status == 404
    history.archive("/dev/sdz")
    assert (await client.get("/api/smart/history", params={"device": "/dev/sdz"})).status == 200


async def test_hardware_requests_share_the_snapshot_under_way(
    make_client: ClientMaker, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Requests during a snapshot wait for it; the next one reads again; an error reaches them all."""
    client = await make_client()
    hardware = client.app[HARDWARE]
    original = hardware.snapshot
    release, started = threading.Event(), threading.Event()
    calls: list[int] = []

    def slow() -> dict[str, Any]:
        calls.append(1)
        started.set()
        release.wait(5)
        return original()

    monkeypatch.setattr(hardware, "snapshot", slow)
    pending = [asyncio.ensure_future(client.get("/api/hardware")) for _ in range(3)]
    assert await asyncio.to_thread(started.wait, 5)
    await asyncio.sleep(0.05)  # the other two requests reach the handler
    release.set()
    answers = [await (await response).json() for response in pending]
    assert len(calls) == 1
    assert answers[0] == answers[1] == answers[2]
    assert (await client.get("/api/hardware")).status == 200
    assert len(calls) == 2

    def broken() -> dict[str, Any]:
        calls.append(1)
        started.set()
        release.wait(5)
        raise OSError("sysfs is gone")

    release.clear()
    started.clear()
    monkeypatch.setattr(hardware, "snapshot", broken)
    pending = [asyncio.ensure_future(client.get("/api/hardware")) for _ in range(2)]
    assert await asyncio.to_thread(started.wait, 5)
    await asyncio.sleep(0.05)
    release.set()
    assert [(await response).status for response in pending] == [500, 500]
    assert len(calls) == 3


async def test_a_snapshot_that_nobody_waits_for_any_more_fails_in_silence(
    make_client: ClientMaker, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Its requests have all left: an error of the host is no traceback of asyncio in the log."""
    client = await make_client()
    release = threading.Event()

    def broken() -> dict[str, Any]:
        release.wait(5)
        raise OSError("sysfs is gone")

    monkeypatch.setattr(client.app[HARDWARE], "snapshot", broken)
    waiting = asyncio.create_task(web_module.get_hardware(make_mocked_request("GET", "/api/hardware", app=client.app)))
    await asyncio.sleep(0.05)
    waiting.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiting
    snapshot = client.app[STATE].pop("hardware_task")
    release.set()
    await asyncio.wait([snapshot])
    await asyncio.sleep(0)  # what runs when it is done
    del snapshot, waiting
    gc.collect()
    cancelled = asyncio.create_task(asyncio.sleep(5, {}))
    cancelled.add_done_callback(web_module._snapshot_done)
    cancelled.cancel()
    await asyncio.wait([cancelled])
    await asyncio.sleep(0)
    assert [record.getMessage() for record in caplog.records if record.levelno >= logging.ERROR] == []


async def test_drive_changes_never_overwrite_broken_settings(make_client: ClientMaker) -> None:
    """With settings.json broken, the environment stands in: a change of the monitored drives is refused, the file kept."""
    gone = "/dev/disk/by-id/ata-GONE_1"
    client = await make_client(env={"MONITOR_DRIVES": gone})
    assert (await client.put("/api/settings", json={"monitor_drives": [DRIVE, gone]}, headers=FETCH)).status == 200
    supervisor = client.app[SUPERVISOR]
    broken = '{"monitor_drives": [' + json.dumps(DRIVE) + ", " + json.dumps(gone) + "], "  # cut short
    supervisor.store.path.write_text(broken)
    supervisor.settings, supervisor.source = supervisor.store.load()
    assert supervisor.store.error is not None
    history = client.app[MONITOR].history
    history.save_smart(gone, {"status": "ok"})

    response = await client.post("/api/drives/delete", json={"device": gone}, headers=FETCH)
    assert response.status == 409 and (await response.json())["error"] == "settings_broken"
    assert supervisor.store.path.read_text() == broken
    assert gone in history.smart()
    with pytest.raises(SettingsBroken):
        await supervisor.set_monitor_drives(lambda _: (DRIVE,))
    assert supervisor.store.path.read_text() == broken


async def test_an_archived_drive_monitored_again_from_the_settings(make_client: ClientMaker) -> None:
    """Saving or resetting settings that monitor an archived drive takes its mark off; restore only takes off a mark left."""
    gone = "/dev/disk/by-id/ata-GONE_1"
    client = await make_client(env={"MONITOR_DRIVES": f"{DRIVE} {gone}"})
    history = client.app[MONITOR].history
    supervisor = client.app[SUPERVISOR]
    archived = "/api/drives/archived"
    assert (await client.put("/api/settings", json={"monitor_drives": [DRIVE, gone]}, headers=FETCH)).status == 200
    assert (await client.post("/api/drives/archive", json={"device": gone}, headers=FETCH)).status == 200
    assert gone in await (await client.get(archived)).json()

    assert (await client.put("/api/settings", json={"monitor_drives": [DRIVE, gone]}, headers=FETCH)).status == 200
    assert await (await client.get(archived)).json() == {}

    assert (await client.post("/api/drives/archive", json={"device": gone}, headers=FETCH)).status == 200
    reset = await client.delete("/api/settings", headers=FETCH)  # the environment monitors it
    assert reset.status == 200
    assert gone in supervisor.settings.monitor_drives
    assert await (await client.get(archived)).json() == {}

    # A mark left on a monitored drive (an older version): restore takes it off and adds no duplicate.
    history.archive(gone)
    response = await client.post("/api/drives/restore", json={"device": gone}, headers=FETCH)
    assert response.status == 200 and await response.json() == {}
    assert supervisor.settings.monitor_drives == (DRIVE, gone)


async def test_a_drive_archived_while_settings_are_saved_stays_archived(
    make_client: ClientMaker, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The save, which had the drive among the monitored ones, took its mark off: it was gone from the page, and then its data."""
    gone = "/dev/disk/by-id/ata-GONE_1"
    client = await make_client()
    document = {"monitor_drives": [DRIVE, gone]}
    assert (await client.put("/api/settings", json=document, headers=FETCH)).status == 200
    supervisor, monitor = client.app[SUPERVISOR], client.app[MONITOR]
    monitor.history.save_smart(gone, {"status": "ok", "model": "M"})
    stopping, stopped, restart = asyncio.Event(), asyncio.Event(), supervisor._restart

    async def slow() -> None:
        stopping.set()
        await stopped.wait()  # the programs take up to 20 s to stop
        await restart()

    monkeypatch.setattr(supervisor, "_restart", slow)
    save = asyncio.create_task(client.put("/api/settings", json=document, headers=FETCH))
    await stopping.wait()
    archive = asyncio.create_task(client.post("/api/drives/archive", json={"device": gone}, headers=FETCH))
    await asyncio.sleep(0.1)
    stopped.set()
    assert [(await save).status, (await archive).status] == [200, 200]
    assert supervisor.settings.monitor_drives == (DRIVE,) and list(monitor.history.archived()) == [gone]
    await asyncio.to_thread(monitor.tidy)
    assert gone in monitor.history.smart()


@pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        ("PUT", "/api/settings", {"monitor_drives": [DRIVE]}),
        ("DELETE", "/api/settings", None),
        ("POST", "/api/backup", {}),
        ("POST", "/api/drives/archive", {"device": "/dev/disk/by-id/ata-GONE_1"}),
        ("POST", "/api/drives/restore", {"device": "/dev/disk/by-id/ata-GONE_1"}),
        ("POST", "/api/drives/delete", {"device": "/dev/disk/by-id/ata-GONE_1"}),
    ],
)
async def test_changes_of_the_settings_and_of_the_drives_wait_for_each_other(
    make_client: ClientMaker, method: str, path: str, body: Any
) -> None:
    """Each looks first at what the one before left; the page can do anything else meanwhile."""
    client = await make_client()
    async with client.app[CHANGES]:
        change = asyncio.create_task(client.request(method, path, json=body, headers=FETCH))
        await asyncio.sleep(0.1)
        assert not change.done()
        assert (await client.put("/api/labels", json={"key": DRIVE, "label": "A"}, headers=FETCH)).status == 200
        assert (await client.get("/api/status")).status == 200 and not change.done()
    assert (await change).status in (200, 400, 404) and not client.app[CHANGES].locked()


async def test_every_change_waits_for_the_others_or_need_not(make_client: ClientMaker) -> None:
    """A new request goes in one of these lists: it waits (_one_at_a_time) when it is about the settings or about a drive."""
    client = await make_client()
    changes = [route for route in client.server.app.router.routes() if route.method not in ("GET", "HEAD")]
    waits = {f"{route.method} {route.resource.canonical}" for route in changes if hasattr(route.handler, "__wrapped__")}
    assert waits == {
        *("PUT /api/settings", "DELETE /api/settings", "POST /api/backup"),
        *("POST /api/drives/archive", "POST /api/drives/restore", "POST /api/drives/delete"),
    }
    # Each of these changes one thing, or one that the lock of the supervisor covers.
    assert {f"{route.method} {route.resource.canonical}" for route in changes} - waits == {
        *("PUT /api/labels", "PUT /api/bays", "PUT /api/alerts/ack", "POST /api/notify/test"),
        *("POST /api/smart", "POST /api/sensors/scan", "POST /api/restart"),
        *("PUT /api/manual", "PUT /api/manual/pwm", "POST /api/pwm-test", "DELETE /api/pwm-test"),
        "PUT /api/bmc",
    }


async def test_nobody_waits_for_a_client_that_is_slow_to_send(make_client: ClientMaker) -> None:
    """Its turn comes once all of its document is there."""
    client = await make_client()
    sent = asyncio.Event()

    async def slow() -> AsyncIterator[bytes]:
        yield b'{"interval_s": 33'
        await sent.wait()
        yield b"}"

    save = asyncio.create_task(client.put("/api/settings", data=slow(), headers={**FETCH, "Content-Type": "application/json"}))
    await asyncio.sleep(0.1)
    async with asyncio.timeout(5):
        assert (await client.put("/api/settings", json={"interval_s": 22}, headers=FETCH)).status == 200
    assert not save.done() and client.app[SUPERVISOR].settings.interval_s == 22
    sent.set()
    assert (await save).status == 200 and client.app[SUPERVISOR].settings.interval_s == 33


async def test_an_archive_that_cannot_be_saved_leaves_no_mark(
    make_client: ClientMaker, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When the monitored drives cannot be saved, the drive stays monitored and is not marked as archived."""
    gone = "/dev/disk/by-id/ata-GONE_1"
    client = await make_client()
    assert (await client.put("/api/settings", json={"monitor_drives": [DRIVE, gone]}, headers=FETCH)).status == 200
    supervisor = client.app[SUPERVISOR]

    async def full_disk(drives: tuple[str, ...]) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(supervisor, "set_monitor_drives", full_disk)
    response = await client.post("/api/drives/archive", json={"device": gone}, headers=FETCH)
    assert response.status == 500 and (await response.json())["error"] == "save_failed"
    assert gone in supervisor.settings.monitor_drives
    assert client.app[MONITOR].history.archived() == {}


async def test_a_drive_is_not_archived_during_a_pwm_test(make_client: ClientMaker, monkeypatch: pytest.MonkeyPatch) -> None:
    """Changes are refused then: the drive stays monitored, without a mark, and the page is told to wait."""
    gone = "/dev/disk/by-id/ata-GONE_1"
    client = await make_client()
    assert (await client.put("/api/settings", json={"monitor_drives": [DRIVE, gone]}, headers=FETCH)).status == 200
    refused: dict[str, tuple[int, Exception]] = {
        "busy": (409, Busy()),
        "invalid_settings": (400, SettingsError([{"field": "monitor_drives.1", "code": "invalid_dev_path", "params": {}}])),
    }
    for error, (status, reason) in refused.items():

        async def refuses(_change: Any, reason: Exception = reason) -> None:
            raise reason

        monkeypatch.setattr(client.app[SUPERVISOR], "set_monitor_drives", refuses)
        response = await client.post("/api/drives/archive", json={"device": gone}, headers=FETCH)
        assert response.status == status and (await response.json())["error"] == error
    assert client.app[MONITOR].history.archived() == {}


async def test_the_settings_are_saved_also_when_the_database_fails(
    make_client: ClientMaker, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The marks of the archived drives cannot be read: the settings are in force all the same, and the log says it."""
    client = await make_client()

    def locked(*_: Any) -> dict[str, Any]:
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(client.app[MONITOR].history, "archived", locked)
    response = await client.put("/api/settings", json={"monitor_drives": [DRIVE]}, headers=FETCH)
    assert response.status == 200 and client.app[SUPERVISOR].settings.monitor_drives == (DRIVE,)
    assert "Cannot take the archive mark off the monitored drives (HFC-605): database is locked" in caplog.text


async def test_a_database_error_on_delete_is_answered(
    make_client: ClientMaker, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A history.db that fails while a drive is deleted gives save_failed, as a /config that fails does."""
    gone = "/dev/disk/by-id/ata-GONE_1"
    client = await make_client()
    assert (await client.put("/api/settings", json={"monitor_drives": [DRIVE, gone]}, headers=FETCH)).status == 200
    monitor = client.app[MONITOR]

    def locked(device: str) -> set[str]:
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(monitor, "forget_drive", locked)
    response = await client.post("/api/drives/delete", json={"device": gone}, headers=FETCH)
    assert response.status == 500 and (await response.json())["error"] == "save_failed"
    assert "Cannot change the monitored drives (HFC-103): database is locked" in caplog.text


async def test_no_drive_is_gone_while_dev_lists_none(make_client: ClientMaker, monkeypatch: pytest.MonkeyPatch) -> None:
    """Without any drive listed, /dev is not readable here: no drive can be archived or deleted as gone."""
    client = await make_client()
    assert (await client.put("/api/settings", json={"monitor_drives": [DRIVE]}, headers=FETCH)).status == 200
    hardware = client.app[HARDWARE]
    monkeypatch.setattr(hardware, "drives", lambda full=True: [])
    monkeypatch.setattr(hardware, "dev_exists", lambda path: False)  # an unreadable /dev: nothing seems to be here
    for action in ("archive", "delete"):
        response = await client.post(f"/api/drives/{action}", json={"device": DRIVE}, headers=FETCH)
        assert response.status == 409 and (await response.json())["error"] == "dev_unreadable"
    assert client.app[SUPERVISOR].settings.monitor_drives == (DRIVE,)
    assert client.app[MONITOR].history.archived() == {}
