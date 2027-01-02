"""The whole page, and that of the login, without a browser: in the windows of page.js, with the real gateway and core."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import functools
import json
import shutil
import subprocess
import time
import types
from collections import Counter
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import aiohttp
import pytest
from aiohttp import web
from conftest import Client, ClientMaker, only_shown, page_texts

from hddfancontrol_webui.alerts import Alerts
from hddfancontrol_webui.auth import AuthStore
from hddfancontrol_webui.bmc import Bmc
from hddfancontrol_webui.const import LOGIN_CODE
from hddfancontrol_webui.gateway import SETUP, TWO_FACTOR, create_gateway
from hddfancontrol_webui.sensors import NO_DRIVER, DetectedChip, SensorReport
from hddfancontrol_webui.smart import summarize
from hddfancontrol_webui.twofactor import app_code
from hddfancontrol_webui.web import BMC, HISTORY, MONITOR, STATE, SUPERVISOR

NODE = shutil.which("node")
STATIC = Path(__file__).parent.parent / "hddfancontrol_webui" / "static"
TEXTS = page_texts()
FETCH = {"X-Requested-With": "fetch"}
LOGIN = {"username": "anto", "password": "a-long-password"}
BY_ID = "/dev/disk/by-id/"
A, B, N = (BY_ID + name for name in ("wwn-0x5000c500e0000001", "wwn-0x5000c500e0000002", "nvme-Samsung_980_S64"))
CHIP = "/sys/class/hwmon/hwmon2"
TABS = ("overview", "fans", "smart", "settings", "pwmtest", "history")

pytestmark = pytest.mark.skipif(NODE is None, reason="node is not installed")


class Windows:
    """The windows of page.js, and the core behind the gateway that they ask."""

    def __init__(self, program: asyncio.subprocess.Process, client: Client, root: Path) -> None:
        """Keep them; root holds the fake /sys, /dev and /config."""
        self._program = program
        self.client = client
        self.root = root
        # What smartctl says of each drive.
        self.smart: dict[str, dict[str, Any]] = {}

    async def __call__(self, command: str, page: str | None = None, **more: Any) -> Any:
        """Run a command of page.js, in one window or, without a name, in all of them."""
        assert self._program.stdin is not None and self._program.stdout is not None
        document = {"command": command, **({} if page is None else {"page": page}), **more}
        self._program.stdin.write((json.dumps(document) + "\n").encode())
        async with asyncio.timeout(60):
            answer = json.loads(await self._program.stdout.readline())
        assert "error" not in answer, answer["error"]
        return answer["result"]

    async def click(self, page: str, selector: str) -> list[str]:
        """Press what a selector finds first; return what the window shows then."""
        await self("run", page, code=f"document.querySelector({json.dumps(selector)}).click();")
        return await self.shown_by(page)

    async def fill(self, page: str, selector: str, value: Any) -> None:
        """Type in a field, or choose in a list, and leave it."""
        events = "for (const type of ['input', 'change']) field.dispatchEvent({ type });"
        code = f"const field = document.querySelector({json.dumps(selector)}); field.value = {json.dumps(value)}; {events}"
        await self("run", page, code=code)

    async def text(self, page: str, name: str) -> str:
        """The text of a node, by its id."""
        said: str = await self("run", page, code=f"return document.getElementById({json.dumps(name)}).textContent;")
        return said

    async def ask(self, method: str, path: str, body: Any = None, status: int = 200) -> Any:
        """Change or read something elsewhere: another window, or a program."""
        response = await self.client.request(method, f"/api/{path}", json=body, headers=FETCH)
        assert response.status == status, await response.text()
        return await response.json()

    async def read_smart(self) -> None:
        """Read the SMART data, and wait until it is there."""
        await self.ask("POST", "smart", status=202)
        for _ in range(1000):
            if not (await self.ask("GET", "status"))["smart_refreshing"]:
                return
            await asyncio.sleep(0.005)
        raise AssertionError("still reading")

    async def shown_by(self, page: str) -> list[str]:
        """What a window shows, when no script of its failed."""
        assert await self("errors", page) == [] and await self("left", page) == ""
        seen: list[str] = await self("seen", page)
        return seen


def write(path: Path, text: str) -> None:
    """A file of the fake host, with the folders above it."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


@contextlib.asynccontextmanager
async def browser(gateway: Client, client: Client, root: Path) -> AsyncIterator[Windows]:
    """A browser on the web UI of this gateway, whose windows share the cookies."""
    program = await asyncio.create_subprocess_exec(
        NODE or "node",
        str(Path(__file__).parent / "page.js"),
        str(STATIC),
        f"http://127.0.0.1:{gateway.port}",
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        limit=2**24,
    )
    yield Windows(program, client, root)
    assert program.stdin is not None
    program.stdin.close()
    await program.wait()


@pytest.fixture
async def windows(make_client: ClientMaker, aiohttp_client: Any, tmp_path: Path) -> AsyncIterator[Windows]:
    """A host with three drives and a fan chip, all of them in the settings, measured a moment ago."""
    write(tmp_path / "dev/sdb", "")
    (tmp_path / "dev/disk/by-id/wwn-0x5000c500e0000002").symlink_to("../../sdb")
    write(tmp_path / "sys/class/block/sdb/device/model", "WDC WD40EFRX-68N32N0\n")
    write(tmp_path / "sys/class/block/sdb/size", "7814037168\n")
    smart: dict[str, dict[str, Any]] = {}

    async def read(device: str) -> dict[str, Any]:
        return {"status": "ok", "warnings": [], "attributes": [], **smart.get(device, {})}

    client = await make_client(smart_reader=read, bmc=Bmc(config_dir=tmp_path / "config"))
    measures = [("sda ST4000VN006", 41.0), ("sdb WDC WD40EFRX-68N32N0", 36.0), ("nvme0n1 Samsung 980", 47.0)]
    sample = {
        "time_utc": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "measures": [{"device": name, "temp_celcius": value} for name, value in measures],
    }
    (tmp_path / "config/templog/temps.jsonl").write_text(json.dumps(sample) + "\n")
    auth = AuthStore(tmp_path / "config", {})
    auth.replace_credentials(*LOGIN.values())
    socket = str(tmp_path / "core.sock")
    await web.UnixSite(client.server.runner, socket).start()
    core = functools.partial(aiohttp.UnixConnector, socket)
    gateway = await aiohttp_client(create_gateway(lambda: aiohttp.ClientSession(connector=core()), auth, lambda _: None))
    async with browser(gateway, client, tmp_path) as windows:
        windows.smart = smart
        assert await windows("login", **LOGIN) == 200
        smart[A] = {"model": "ST4000VN006", "temperature": 44, "temp_limit": 60, "power_on_hours": 21034, "time": 1798736400}
        smart[N] = {"model": "Samsung 980", "temperature": 49, "temp_limit": 82, "percentage_used": 4, "time": 1798736400}
        fan = {"path": f"{CHIP}/pwm1", "start": 200, "stop": 75}
        await windows.ask("PUT", "settings", {"drives": [A, B], "monitor_drives": [A, B, N], "pwms": [fan]})
        await windows.ask("PUT", "labels", {"key": f"{CHIP}/pwm1", "label": "Front"})
        await windows.ask("PUT", "bays", {"rows": 1, "cols": 3, "slots": [A, "", N]})
        await windows.read_smart()
        for minute in range(50, 0, -5):
            drives = [("temp", device, 40.0) for device in (A, B, N)]
            fans = [(kind, f"{CHIP}/pwm1", 50.0) for kind in ("pwm", "rpm")]
            client.app[HISTORY].record(int(time.time()) - 60 * minute, [*drives, *fans])
        yield windows


Change = Callable[[Windows], Awaitable[Any]]


async def names(windows: Windows) -> None:
    """A drive gets a name, and a fan another one."""
    await windows.ask("PUT", "labels", {"key": A, "label": "Parity"})
    await windows.ask("PUT", "labels", {"key": f"{CHIP}/pwm1", "label": "Rear"})


async def bays(windows: Windows) -> None:
    """The drives change their places in the case."""
    await windows.ask("PUT", "bays", {"rows": 2, "cols": 2, "slots": [B, A, "", N]})


async def settings(windows: Windows) -> None:
    """Another window saves other limits and other fans."""
    now = (await windows.ask("GET", "settings"))["settings"]
    fans = [{"path": f"{CHIP}/pwm{n}", "start": 100, "stop": 60, "drives": []} for n in (1, 2)]
    own = {A: {"max": 43.0}}
    await windows.ask("PUT", "settings", {**now, "interval_s": 7, "drive_temp_max": 45, "pwms": fans, "drive_limits": own})


async def bad_smart(windows: Windows) -> None:
    """A drive has moved sectors, and smartctl reads it."""
    windows.smart[A].update(status="warning", reallocated_sectors=8, warnings=["reallocated_sectors"], temp_limit=65)
    await windows.read_smart()


async def drive_gone(windows: Windows) -> None:
    """The NVMe drive, which is only monitored, is not there any more."""
    (windows.root / "dev/nvme0n1").unlink()
    for name in ("nvme-Samsung_980_S64", "nvme-eui.002538"):
        (windows.root / "dev/disk/by-id" / name).unlink()


async def archived(windows: Windows) -> None:
    """Its data is kept, and it is monitored no more."""
    await windows.ask("POST", "drives/archive", {"device": N})


async def restored(windows: Windows) -> None:
    """It is monitored again, and still not there."""
    await windows.ask("POST", "drives/restore", {"device": N})


async def drive_back(windows: Windows) -> None:
    """It answers again."""
    write(windows.root / "dev/nvme0n1", "")
    for name in ("nvme-Samsung_980_S64", "nvme-eui.002538"):
        (windows.root / "dev/disk/by-id" / name).symlink_to("../../nvme0n1")


async def chip_moved(windows: Windows) -> None:
    """The chip gets another number, and the web UI finds its fans there."""
    hwmon = windows.root / "sys/class/hwmon"
    (hwmon / "hwmon2").rename(hwmon / "hwmon5")
    await windows.ask("POST", "restart")


async def chip_more(windows: Windows) -> None:
    """A module is loaded: one more chip with fans, before the other one."""
    chip = windows.root / "sys/class/hwmon/hwmon1"
    values = {"name": "it8688", "pwm1": "90", "pwm1_enable": "2", "fan1_input": "700", "temp1_input": "39000"}
    for name, text in values.items():
        write(chip / name, text + "\n")
    device = windows.root / "sys/devices/platform/it87.2624"
    device.mkdir(parents=True)
    (chip / "device").symlink_to("../../../devices/platform/it87.2624")


async def warmer(windows: Windows) -> None:
    """The drives and a sensor are warmer, and the fans turn faster: what each tab says of this moment."""
    log = windows.root / "config/templog/temps.jsonl"
    sample = json.loads(log.read_text())
    for measure in sample["measures"]:
        measure["temp_celcius"] += 4
    log.write_text(log.read_text() + json.dumps(sample) + "\n")
    chip = windows.root / "sys/class/hwmon/hwmon1"
    for name, text in {"pwm1": "220", "fan1_input": "1900", "temp1_input": "61000"}.items():
        write(chip / name, text + "\n")


async def chip_asleep(windows: Windows) -> None:
    """In its place there is a graphics card that the kernel has put to sleep: nobody reads it then."""
    link, card = windows.root / "sys/class/hwmon/hwmon1/device", "devices/pci0000:00/0000:00:01.0/0000:01:00.0"
    write(windows.root / "sys" / card / "power/runtime_status", "suspended\n")
    link.unlink()
    link.symlink_to(f"../../../{card}")


async def chip_only_shown(windows: Windows) -> None:
    """Another driver has it now, which takes no value for its fans."""
    only_shown(windows.root / "sys/class/hwmon/hwmon1/pwm1")


async def no_chip_at_all(windows: Windows) -> None:
    """The host has no hwmon device any more, as when no module was loaded."""
    for folder in (windows.root / "sys/class/hwmon").iterdir():
        shutil.rmtree(folder)


async def no_chip(windows: Windows) -> None:
    """Both of them go."""
    for name in ("hwmon1", "hwmon5"):
        shutil.rmtree(windows.root / "sys/class/hwmon" / name)


async def reset(windows: Windows) -> None:
    """The saved settings are deleted: no drive is monitored."""
    await windows.ask("DELETE", "settings")


async def deleted(windows: Windows) -> None:
    """A drive is forgotten, with its name and its bay."""
    await windows.ask("PUT", "settings", {"drives": [A], "monitor_drives": [A, N], "pwms": []})
    await windows.ask("PUT", "labels", {"key": N, "label": "System"})
    await drive_gone(windows)
    await windows.ask("POST", "drives/delete", {"device": N})


CHANGES: tuple[Change, ...] = (
    *(names, bays, settings, bad_smart, drive_gone, archived, restored, drive_back),
    *(chip_moved, chip_more, warmer, chip_asleep, chip_only_shown, no_chip, reset, deleted),
)


async def test_a_page_left_open_shows_what_one_opened_now_does(windows: Windows) -> None:
    """On every tab, after each change that is made elsewhere: within 20 seconds, and the charts within a minute."""
    for tab in TABS:
        await windows("open", tab, tab=tab)
    before: dict[str, list[str]] = {}
    changed: Counter[str] = Counter()
    for change in (None, *CHANGES):
        if change is not None:
            await change(windows)
        for tab in TABS:
            await windows("advance", tab, ms=61_000 if tab == "history" else 20_000)
        await windows("open", "new", tab="overview")
        for tab in TABS:
            await windows("run", "new", code=f"showTab('{tab}');")
            left_open, opened_now = await windows.shown_by(tab), await windows.shown_by("new")
            missing, more = Counter(left_open) - Counter(opened_now), Counter(opened_now) - Counter(left_open)
            assert left_open == opened_now, (tab, change and change.__name__, dict(missing), dict(more))
            changed[tab] += before.get(tab, left_open) != left_open
            before[tab] = left_open
        await windows("close", "new")
    # It would be easy to be the same with nothing on it: each tab said something else after many of the changes.
    assert all(changed[tab] >= 4 for tab in TABS), changed


async def test_what_is_typed_is_not_lost(windows: Windows) -> None:
    """A form that was changed stays as it is, whatever happens elsewhere; its save goes to the fans where they are now."""
    await windows("open", "mine", tab="settings")
    await windows("run", "mine", code="$('settings-form').drive_temp_max.value = '49';")
    await names(windows)
    await chip_moved(windows)
    await windows("advance", "mine", ms=20_000)
    seen = await windows.shown_by("mine")
    assert "[drive_temp_max: 49]" in seen and "Rear" not in seen
    await windows("run", "mine", code="$('settings-form').requestSubmit();")
    saved = (await windows.ask("GET", "settings"))["settings"]
    assert saved["drive_temp_max"] == 49 and [pwm["path"] for pwm in saved["pwms"]] == ["/sys/class/hwmon/hwmon5/pwm1"]
    seen = await windows.shown_by("mine")
    assert TEXTS["settings.saved"] in seen and "Rear" in seen
    # A field in use is let alone, until it is not in use any more.
    await windows("run", "mine", code="$('settings-form').average.focus();")
    await windows.ask("PUT", "labels", {"key": B, "label": "Second"})
    await windows("advance", "mine", ms=20_000)
    assert "Second" not in await windows.shown_by("mine")
    await windows("run", "mine", code="$('settings-form').average.blur();")
    await windows("advance", "mine", ms=4_000)
    assert "Second" in await windows.shown_by("mine")


async def test_a_name_is_saved_as_it_is_typed(windows: Windows) -> None:
    """In the Fans tab and in the form of the settings, which is not changed by that: it goes on following the others."""
    typed = "const field = document.querySelector('{where} .label-input'); field.focus(); field.value = '{name}'; field.dispatchEvent(new Event('change')); field.blur();"
    await windows("open", "fans", tab="fans")
    await windows("open", "settings", tab="settings")
    await windows("run", "fans", code=typed.format(where="#fan-list", name="Mine"))
    await windows("run", "settings", code=typed.format(where="#drive-list", name="My drive"))
    assert sorted((await windows.ask("GET", "labels")).values()) == ["Mine", "My drive"]
    await windows.ask("PUT", "labels", {"key": B, "label": "Theirs"})
    await windows("advance", ms=4_000)
    seen = await windows.shown_by("settings")
    assert {"Mine", "Theirs"} <= set(seen) and any(text.endswith(": My drive]") for text in seen)
    # What is being typed is nobody's yet.
    await windows(
        "run",
        "fans",
        code="const field = document.querySelector('#fan-list .label-input'); field.focus(); field.value = 'Half';",
    )
    await windows.ask("PUT", "labels", {"key": f"{CHIP}/pwm1", "label": "Theirs too"})
    await windows("advance", "fans", ms=10_000)
    field = "return document.querySelector('#fan-list .label-input').value;"
    assert await windows("run", "fans", code=field) == "Half"
    await windows("run", "fans", code="document.querySelector('#fan-list .label-input').blur();")
    await windows("advance", "fans", ms=4_000)
    assert await windows("run", "fans", code=field) == "Theirs too"


async def test_a_fan_is_moved_by_hand(windows: Windows) -> None:
    """The slider is there in manual control alone; it goes where it is dragged, and the poll does not take it back."""
    await windows("open", "fans", tab="fans")
    pwm = windows.root / "sys/class/hwmon/hwmon2/pwm1"
    look = "const line = document.querySelector('#fan-list .fan-line'); const range = line.querySelector('input[type=range]'); return [range.disabled, range.hidden, line.querySelector('.bar').hidden, line.querySelector('.pct').textContent, $('manual-toggle').textContent, $('manual-toggle').className];"
    disabled, hidden, no_bar, _, *button = await windows("run", "fans", code=look)
    assert (disabled, hidden, no_bar, button) == (True, True, False, [TEXTS["action.enter_manual"], ""])
    await windows("run", "fans", code="$('manual-toggle').click();")
    await windows("advance", "fans", ms=0)
    assert (await windows.ask("GET", "status"))["manual"] is True
    disabled, hidden, no_bar, _, *button = await windows("run", "fans", code=look)
    assert (disabled, hidden, no_bar, button) == (False, False, True, [TEXTS["action.leave_manual"], "danger"])
    drag = "const range = document.querySelector('#fan-list input[type=range]'); range.dispatchEvent({ type: 'pointerdown' }); for (const value of [180, 190, 200]) { range.value = value; range.dispatchEvent({ type: 'input' }); }"
    await windows("asked", "fans")
    await windows("run", "fans", code=drag)
    await windows("advance", "fans", ms=200)
    assert pwm.read_text().strip() == "200" and (await windows("asked", "fans")).count("PUT /api/manual/pwm") == 1
    pwm.write_text("190\n")  # the chip rounds it
    await windows("advance", "fans", ms=3_000)
    assert (await windows("run", "fans", code=look))[3] == "78 %"
    await windows(
        "run", "fans", code="document.querySelector('#fan-list input[type=range]').dispatchEvent({ type: 'pointerup' });"
    )
    await windows("advance", "fans", ms=3_000)
    assert (await windows("run", "fans", code=look))[3] == "75 %"
    assert await windows("run", "fans", code="return document.querySelector('#fan-list input[type=range]').value;") == "190"
    await windows("run", "fans", code="$('manual-toggle').click();")
    await windows("advance", "fans", ms=0)
    assert (await windows.ask("GET", "status"))["manual"] is False


async def test_every_tab_asks_for_what_it_shows_and_for_no_more(windows: Windows) -> None:
    """In a minute with nothing new: the status and the hardware, the data of the tab, and nothing while the window is hidden."""
    asked = {}
    for tab in (*TABS, "security", "logs"):
        await windows("open", "one", tab=tab)
        await windows("advance", "one", ms=5_000)
        await windows("asked", "one")
        await windows("advance", "one", ms=60_000)
        asked[tab] = Counter(await windows("asked", "one"))
    fast, slow = {"GET /api/status": 20, "GET /api/hardware": 30}, {"GET /api/status": 20, "GET /api/hardware": 4}
    history, security = {"GET /api/history": 1}, {"GET /api/auth": 1}
    assert asked == {
        "overview": fast | history,
        "fans": fast,
        **dict.fromkeys(("smart", "settings", "pwmtest"), slow),
        "history": slow | history,
        "security": slow | security,
        "logs": slow | {"GET /api/logs": 30},
    }
    await windows("run", "one", code="document.hidden = true;")
    await windows("advance", "one", ms=60_000)
    assert await windows("asked", "one") == []
    await windows.ask("PUT", "manual", {"enabled": True})
    await windows("run", "one", code="document.hidden = false; await pollStatus(); document.hidden = true;")
    await windows("asked", "one")
    await windows("advance", "one", ms=60_000)
    assert Counter(await windows("asked", "one")) == {"GET /api/status": 20}  # or manual control would end by itself


async def test_a_web_ui_that_goes_and_comes_back(windows: Windows) -> None:
    """The page says that it cannot reach it, once; it goes on when it is the same run, and is loaded again when it is another."""
    await windows("open", "one", tab="overview")
    before = await windows.shown_by("one")
    await windows("down", "one", on=True)
    await windows("advance", "one", ms=10_000)
    seen = await windows.shown_by("one")
    assert seen.count(TEXTS["error.network"]) == 1
    await windows("down", "one", on=False)
    await windows("advance", "one", ms=4_000)
    assert await windows.shown_by("one") == before
    windows.client.app[STATE]["run"] = "another"
    await windows("advance", "one", ms=4_000)
    assert await windows("left", "one") == "reload"
    # One that is opened while it is away has everything once it is there.
    await windows("open", "two", tab="settings")
    await windows("close", "two")


async def test_a_mistake_in_a_part_of_the_page_shows(windows: Windows) -> None:
    """What cannot be drawn is no network problem: the console says it, or nobody would know, and the page goes on."""
    for tab, part in (
        ("overview", "renderOverview"),
        ("fans", "renderFans"),
        ("pwmtest", "renderPwmTestList"),
        ("logs", "formatLog"),
    ):
        await windows("open", "one", tab=tab)
        await windows("run", "one", code=f"{part} = () => {{ throw new Error('made up in {part}'); }};")
        await windows("asked", "one")
        windows.client.app[SUPERVISOR].logs.add("webui", "One more line")
        await windows("advance", "one", ms=16_000)
        errors = await windows("errors", "one")
        assert errors and all(f"made up in {part}" in error for error in errors), (tab, errors[:2])
        assert Counter(await windows("asked", "one"))["GET /api/status"] == 5
        assert TEXTS["error.network"] not in await windows("seen", "one")
        await windows("close", "one")


async def test_what_the_form_says_of_this_moment(windows: Windows) -> None:
    """How fast each fan turns, how warm each sensor is, and the hottest drive on a curve that is there while the limits make one."""
    await windows("open", "one", tab="settings")
    now = "return Object.fromEntries([...document.querySelectorAll('#settings-form tr[data-path]')].map((line) => [line.dataset.path.split('/').slice(-2).join('/'), line.querySelector('.reading').textContent]));"
    assert await windows("run", "one", code=now) == {
        "hwmon2/pwm1": "812 RPM",
        "hwmon2/pwm2": "–",
        "hwmon2/temp1_input": "41.5 °C",
        "hwmon2/temp2_input": "38.0 °C",
        "hwmon10/temp1_input": "27.8 °C",
    }
    chart = "const curve = $('curve-chart').querySelector('svg'); return curve && curve.querySelector('title').textContent;"
    dot = TEXTS["settings.curve_now"].replace("{temp}", "47.0 °C")
    assert await windows("run", "one", code=chart) == dot
    await windows.fill("one", "#settings-form [name=drive_temp_min]", "60")  # over the maximum
    assert await windows("run", "one", code=chart) is None
    await windows.fill("one", "#settings-form [name=drive_temp_min]", "30")
    assert await windows("run", "one", code=chart) == dot


async def test_why_the_test_of_a_fan_failed(windows: Windows) -> None:
    """In words, with what can be done with the fan, in the PWM test and in the guided setup; else with those of hddfancontrol."""
    test = windows.client.app[SUPERVISOR].test
    test.paths = [f"{CHIP}/pwm1", f"{CHIP}/pwm2"]
    test.results = {
        test.paths[0]: {"status": "failed", "error": "Fan is not moving at maximum speed", "reason": "not_moving"},
        test.paths[1]: {"status": "failed", "error": "Something else."},
    }
    why, other = (
        TEXTS[f"pwmtest.reason_{reason}"].replace("{start}", "200").replace("{stop}", "110")
        for reason in ("not_moving", "other")
    )
    told = {f"Front: {why}", f"nct6798 · pwm2: {other.replace('{error}', 'Something else')}"}
    await windows("open", "one", tab="pwmtest")
    seen = await windows.shown_by("one")
    assert told <= set(seen) and seen.count(TEXTS["pwmtest.failed"]) == 2
    await windows("run", "one", code=f"startWizard(); wizard.pwms.add('{CHIP}/pwm2'); goTo(3);")
    assert told <= set(await windows.shown_by("one"))


async def test_a_drive_takes_the_place_of_one_that_died(windows: Windows) -> None:
    """The bay says by its name which one to pull. The new one, ticked for the fans, is monitored too; or not, if one wants."""
    await windows.ask("PUT", "labels", {"key": A, "label": "Parity"})
    (windows.root / "dev/sda").unlink()
    for link in (windows.root / "dev/disk/by-id").iterdir():
        if not link.exists():
            link.unlink()
    write(windows.root / "dev/sdd", "")
    new = f"{BY_ID}ata-ST8000VN004_NEW"
    (windows.root / new.removeprefix("/")).symlink_to("../../sdd")
    write(windows.root / "sys/class/block/sdd/device/model", "ST8000VN004\n")
    await windows("open", "one", tab="overview")
    bay = "return [...document.querySelectorAll('#bay-map .bay')].map((one) => (one.querySelector('.bay-name') || one).textContent);"
    assert (await windows("run", "one", code=bay))[0] == "Parity"
    await windows("run", "one", code="showTab('settings');")
    row = '#drive-list tr[data-drive="{}"] [name={}]'
    for drive, box in ((A, "drive_monitor"), (A, "drive_use"), ("sdd", "drive_use"), ("nvme0n1", "drive_use")):
        await windows.click("one", row.format(drive, box))
    await windows.click("one", row.format("nvme0n1", "drive_monitor"))
    await windows("run", "one", code="$('settings-form').requestSubmit();")
    saved = (await windows.ask("GET", "settings"))["settings"]
    assert sorted(saved["drives"]) == sorted([B, N, new]) and sorted(saved["monitor_drives"]) == sorted([B, new])


async def test_a_fan_ticked_by_hand_has_safe_values(windows: Windows) -> None:
    """Nobody has measured it: it gets those of the guided setup, in sight, and can be saved. What was typed stays."""
    await windows("open", "one", tab="settings")
    row = f'#pwm-list tr[data-path="{CHIP}/pwm2"]'
    line = f"document.querySelector({json.dumps(row)})"
    values = f"return ['pwm_start', 'pwm_stop'].map((name) => {line}.querySelector(`[name=${{name}}]`).value);"
    assert await windows("run", "one", code=values) == ["", ""]
    await windows.fill("one", f"{row} [name=pwm_stop]", "90")
    assert await windows("run", "one", code=values) == ["", "90"]  # it is not ticked
    await windows.click("one", f"{row} [name=pwm_use]")
    assert await windows("run", "one", code=values) == ["200", "90"]
    await windows.fill("one", f"{row} [name=pwm_stop]", "")
    assert await windows("run", "one", code=values) == ["200", "110"]
    await windows("run", "one", code="$('settings-form').requestSubmit();")
    assert TEXTS["settings.saved"] in await windows.shown_by("one")
    saved = (await windows.ask("GET", "settings"))["settings"]["pwms"]
    assert [(pwm["start"], pwm["stop"]) for pwm in saved] == [(200, 75), (200, 110)]


async def test_an_error_names_what_it_is_about(windows: Windows) -> None:
    """Under a table a line for each problem, with the fan, the sensor or the drive; under a field of its own only what is wrong."""
    await windows("open", "one", tab="settings")
    sensor = f'#hwmon-list tr[data-path="{CHIP}/temp1_input"]'
    other = '#hwmon-list tr[data-path="/sys/class/hwmon/hwmon10/temp1_input"]'
    for row, name, value in ((sensor, "min", 50), (sensor, "max", 40), (other, "min", 20)):
        await windows.fill("one", f"{row} [name=hwmon_{name}]", value)
    for row in (sensor, other):
        await windows.click("one", f"{row} [name=hwmon_use]")
    await windows.fill("one", "#other-drives", "/dev/mapper/vg-data")
    await windows.fill("one", "#settings-form [name=drive_temp_max]", 20)
    limits = "#limit-list tr[data-drive=sda]"
    await windows.fill("one", f"{limits} [name=limit_min]", 45)
    await windows.fill("one", f"{limits} [name=limit_max]", 42)
    await windows("run", "one", code="$('settings-form').requestSubmit();")
    told = "return Object.fromEntries([...document.querySelectorAll('[data-error]')].filter((one) => one.textContent).map((one) => [one.dataset.error, one.textContent.split('\\n')]));"
    order, both, drive = (TEXTS[f"error.{code}"] for code in ("range_order", "range_both", "invalid_drive"))
    assert await windows("run", "one", code=told) == {
        "drive_temp_max": [order],
        "target_temp": [TEXTS["error.target_order"]],
        "drives": [f"/dev/mapper/vg-data: {drive}"],
        "drive_limits": [f"{A} · {TEXTS['settings.limit_max']}: {order}"],
        "hwmons": [
            f"nct6798 · SYSTIN · {TEXTS['settings.temp_max']}: {order}",
            f"acpitz · temp1 · {TEXTS['settings.temp_max']}: {both}",
        ],
    }


async def test_a_fan_and_a_sensor_that_are_gone_can_be_taken_out(windows: Windows) -> None:
    """They have a line of their own, ticked, which says that they are not found; those of the host have none of it."""
    sensor = f"{CHIP}/temp1_input"
    now = (await windows.ask("GET", "settings"))["settings"]
    await windows.ask("PUT", "settings", {**now, "hwmons": [{"path": sensor}]})
    lines = "return [...document.querySelectorAll('#pwm-list tr[data-path], #hwmon-list tr[data-path]')].map((line) => [line.dataset.path.split('/').pop(), line.querySelector('input').checked, line.textContent.includes('{gone}')]);"
    lines = lines.replace("{gone}", TEXTS["settings.not_found"])
    await windows("open", "one", tab="settings")
    there = [["pwm1", True, False], ["pwm2", False, False], ["temp1_input", True, False], ["temp2_input", False, False]]
    assert await windows("run", "one", code=lines) == [*there, ["temp1_input", False, False]]  # the last is another chip's
    await no_chip_at_all(windows)
    await windows("open", "two", tab="settings")
    assert await windows("run", "two", code=lines) == [["pwm1", True, True], ["temp1_input", True, True]]
    untick = "for (const box of document.querySelectorAll('#pwm-list input[type=checkbox], #hwmon-list input[type=checkbox]')) box.checked = false;"
    await windows("run", "two", code=f"{untick} $('settings-form').requestSubmit();")
    saved = (await windows.ask("GET", "settings"))["settings"]
    assert (saved["pwms"], saved["hwmons"]) == ([], [])


async def test_a_drive_that_comes_back_stays_monitored(windows: Windows) -> None:
    """One that is only monitored was away when the form was drawn: there is no tick for it, and a save leaves it as it was."""
    await drive_gone(windows)
    await windows("open", "one", tab="settings")
    await windows.fill("one", "#settings-form [name=drive_temp_max]", "49")
    await drive_back(windows)
    await windows("advance", "one", ms=20_000)
    await windows("run", "one", code="$('settings-form').requestSubmit();")
    saved = (await windows.ask("GET", "settings"))["settings"]
    assert saved["drive_temp_max"] == 49 and sorted(saved["monitor_drives"]) == sorted([A, B, N])


async def test_what_is_typed_in_settings_waits_for_a_save(windows: Windows) -> None:
    """A look at another tab takes nothing away; the page says that there are changes not saved, and can discard them."""
    await windows("open", "one", tab="settings")
    field, unsaved = "#settings-form [name=drive_temp_max]", TEXTS["settings.unsaved"]
    before = await windows.shown_by("one")
    assert unsaved not in before
    await windows.fill("one", field, "49")
    assert unsaved in await windows.shown_by("one")
    await windows("run", "one", code="showTab('smart');")
    await windows("advance", "one", ms=20_000)
    await windows("run", "one", code="showTab('settings');")
    seen = await windows.shown_by("one")
    assert "[drive_temp_max: 49]" in seen and unsaved in seen
    assert await windows.click("one", "#discard-settings") == before
    await windows.fill("one", field, "49")
    await windows.fill("one", field, "50")  # as it was: there is nothing to save
    assert unsaved not in await windows.shown_by("one")
    # An open schedule has fields of its own, which are not saved.
    await windows.click("one", "[data-cron-field=smart_schedule] .cron-compose")
    await windows("advance", "one", ms=4_000)
    assert unsaved not in await windows.shown_by("one")
    await windows.fill("one", field, "48")
    await windows("run", "one", code="$('settings-form').requestSubmit();")
    seen = await windows.shown_by("one")
    assert TEXTS["settings.saved"] in seen and unsaved not in seen
    await windows.fill("one", field, "47")  # "Saved" was said of what was there before
    seen = await windows.shown_by("one")
    assert TEXTS["settings.saved"] not in seen and unsaved in seen
    # A save that was refused: what was wrong goes with the changes.
    before = await windows.click("one", "#discard-settings")
    await windows.fill("one", field, "20")  # under the minimum
    await windows("run", "one", code="$('settings-form').requestSubmit();")
    seen = await windows.shown_by("one")
    assert TEXTS["error.invalid_settings"] in seen and any(TEXTS["error.range_order"] in text for text in seen)
    after, colours = await windows.click("one", "#discard-settings"), ("<ok>", "<error>")
    assert [text for text in after if text not in colours] == [text for text in before if text not in colours]


async def test_a_page_that_begins_without_an_answer(windows: Windows) -> None:
    """The core does not answer just as the page is opened: everything is there after the first answers, on every tab."""
    await windows("open", "good", tab="overview")
    await windows("open", "late", tab="settings", down="api")
    await windows("advance", "late", ms=5_000)
    assert TEXTS["error.network"] in await windows.shown_by("late")
    await windows("down", "late", on=False)
    await windows("advance", ms=20_000)
    for tab in TABS:
        for page in ("good", "late"):
            await windows("run", page, code=f"showTab('{tab}');")
        good = await windows.shown_by("good")
        assert await windows.shown_by("late") == good and (tab == "smart" or any("Front" in text for text in good)), tab


async def test_fans_that_their_driver_only_shows(windows: Windows) -> None:
    """As on the MSI boards: they are in the Fans tab, which says why they cannot be controlled, and nowhere to be chosen."""
    chip = windows.root / "sys/class/hwmon/hwmon2"
    note = TEXTS["fans.read_only"].replace("{chip}", "nct6798")
    for tab in ("fans", "pwmtest", "settings"):  # with fans that can all be chosen there is nothing to say
        await windows("open", "zero", tab=tab)
        assert not {note, TEXTS["banner.no_pwm"]} & set(await windows.shown_by("zero"))
    offered = "return [...document.querySelectorAll('{where}')].map((one) => one.value || one.dataset.path);"
    assert await windows("run", "zero", code=offered.format(where="#pwm-list tr[data-path]")) == [
        f"{CHIP}/pwm1",
        f"{CHIP}/pwm2",
    ]
    only_shown(chip / "pwm2")
    await windows("open", "one", tab="fans")
    assert note in await windows.shown_by("one")
    await windows.click("one", "#manual-toggle")
    await windows("advance", "one", ms=4_000)
    sliders = "return [...document.querySelectorAll('#fan-list input[type=range]')].map((range) => !range.hidden);"
    assert await windows("run", "one", code=sliders) == [True, False]
    for tab, where in (("pwmtest", "#pwmtest-list input"), ("settings", "#pwm-list tr[data-path]")):
        await windows("run", "one", code=f"showTab('{tab}');")
        assert await windows("run", "one", code=offered.format(where=where)) == [f"{CHIP}/pwm1"]
        assert note in await windows.shown_by("one")
    # One that is in the settings, as from the PWM variable, is there to be taken out.
    only_shown(chip / "pwm1")
    await windows("open", "two", tab="settings")
    assert await windows("run", "two", code=offered.format(where="#pwm-list tr[data-path]")) == [f"{CHIP}/pwm1"]
    # With no other fan the guided setup says so, and not that a module may be missing.
    await windows("run", "two", code="startWizard();")
    seen = await windows.shown_by("two")
    assert note in seen and TEXTS["wizard.no_pwm"] not in seen and TEXTS["wizard.start"] not in seen
    assert "[button, off]" in seen  # Next: there is nothing to choose
    # The drives are measured, and there is no fan to choose: the page does not go on asking for one.
    await windows.ask("PUT", "manual", {"enabled": False})
    now = (await windows.ask("GET", "settings"))["settings"]
    await windows.ask("PUT", "settings", {**now, "pwms": []})
    await windows("open", "three", tab="pwmtest")
    assert (await windows.ask("GET", "status"))["mode"] == "waiting"
    seen = await windows.shown_by("three")
    assert TEXTS["banner.waiting"] not in seen and TEXTS["pwmtest.unwatched"] not in seen
    assert await windows("run", "three", code="return $('pwmtest-start').disabled;") is True
    shutil.rmtree(chip)
    await windows("open", "four", tab="pwmtest")
    assert TEXTS["banner.no_pwm"] in await windows.shown_by("four")
    await windows.ask("PUT", "settings", {**now, "pwms": [], "drives": []})
    await windows("open", "five", tab="overview")
    assert TEXTS["banner.waiting"] in await windows.shown_by("five")
    await windows("run", "five", code="showTab('pwmtest');")
    assert TEXTS["pwmtest.unwatched"] in await windows.shown_by("five")


async def test_a_host_whose_fans_have_no_driver(windows: Windows) -> None:
    """As on a Minisforum N5: wherever a fan could be chosen the page says so, and not that a module may be missing."""
    unknown = {TEXTS["banner.no_pwm"], TEXTS["wizard.no_pwm"]}
    note = TEXTS["fans.no_driver"].replace("{chip}", "ITE IT5571")
    shutil.rmtree(windows.root / "sys/class/hwmon/hwmon2")
    lists = {"fans": "#tab-fans", "pwmtest": "#pwmtest-notes", "settings": "#pwm-notes"}
    said = "return [...document.querySelectorAll('{where} p')].filter((one) => !one.closest('[hidden]')).map((one) => one.textContent);"
    for tab in lists:
        await windows("open", tab, tab=tab)
        assert TEXTS["banner.no_pwm"] in await windows("run", tab, code=said.format(where=lists[tab]))
    await windows("open", "setup", tab="overview")
    await windows("run", "setup", code="startWizard();")
    assert TEXTS["wizard.no_pwm"] in await windows.shown_by("setup")
    # The scan that ends now finds the controller: the pages that are open follow.
    chip = DetectedChip(name="ITE IT5571", driver=NO_DRIVER, chip_id=0x5571, family="National Semiconductor/ITE")
    windows.client.app[STATE]["sensors"] = SensorReport(state="done", chips=[chip])
    for tab in lists:
        await windows("advance", tab, ms=31_000)
        await windows("open", "new", tab=tab)
        for page in (tab, "new"):
            shown = await windows("run", page, code=said.format(where=lists[tab]))
            assert note in shown and not unknown & set(shown), (tab, page)
    await windows("open", "setup", tab="overview")
    await windows("run", "setup", code="startWizard();")
    seen = await windows.shown_by("setup")
    assert note in seen and TEXTS["wizard.no_pwm"] not in seen and TEXTS["wizard.start"] not in seen


# The fields and the buttons in sight that have no name for a screen reader, or one without the words that are on them: who
# speaks to the browser says those.
NAMELESS = """
const text = (node) => (node ? node.textContent.trim() : "");
const label = (one) => one.closest("label") || [...document.querySelectorAll("label[for]")].find((other) => other.getAttribute("for") === one.id);
const says = (one) => (["BUTTON", "A", "SUMMARY"].includes(one.tagName) ? text(one) : "");
const name = (one) => (one.getAttribute("aria-label") ? one.getAttribute("aria-label").includes(says(one)) : one.title || text(label(one)) || says(one));
const fields = [...document.querySelectorAll("input, select, button, a, summary")].filter((one) => !one.closest("[hidden]"));
return fields.filter((one) => !name(one)).map((one) => `${one.tagName} ${one.id || one.name || one.type} in ${one.parentElement.id || one.parentElement.className}`);
"""


async def test_everything_that_can_be_used_has_a_name(windows: Windows) -> None:
    """On every tab, with the schedules open, and in every step of the guided setup."""
    await windows("open", "one", tab="overview")
    for tab in (*TABS, "security", "logs"):
        await windows("run", "one", code=f"showTab('{tab}');")
        if tab == "settings":
            await windows("run", "one", code="document.querySelectorAll('.cron-compose').forEach((button) => button.click());")
        await windows("advance", "one", ms=4_000)
        assert await windows("run", "one", code=NAMELESS) == [], tab
    await windows("run", "one", code="startWizard();")
    for step in range(7):
        await windows("run", "one", code=f"goTo({step});")
        assert await windows("run", "one", code=NAMELESS) == [], step


OWN_TEMPS = {"control_mode": "auto", "drive_temp_min": 36, "drive_temp_max": 48, "target_temp": 41.5}
OWN_SLEEP = {"spin_down_time_s": 900, "spin_down_drives": {A: 0}}


@pytest.mark.parametrize(
    ("more", "now"),
    [
        ({"spin_down_time_s": 3600, "drive_temp_min": 30, "drive_temp_max": 45, "target_temp": 40}, []),
        ({**OWN_TEMPS, **OWN_SLEEP}, ["Auto (target temperature) · 41.5 °C", "15 minutes · Never"]),
        ({"drive_temp_min": 36, "drive_temp_max": 48, "spin_down_time_s": 0}, ["36 – 48 °C"]),
    ],
)
async def test_the_guided_setup_a_second_time(windows: Windows, more: dict[str, Any], now: list[str]) -> None:
    """It begins with what is in force, and with nothing changed in it nothing changes: names, groups, values, monitored drives.

    So do temperatures and a sleep that are none of its choices: they are one more.
    """
    first = (await windows.ask("GET", "settings"))["settings"]
    fans = [{"path": f"{CHIP}/pwm{n}", "start": 90 + n, "stop": 60 + n, "drives": [drive]} for n, drive in ((1, A), (2, B))]
    await windows.ask("PUT", "settings", {**first, **more, "drives": [A, B], "monitor_drives": [A, B, N], "pwms": fans})
    before = (await windows.ask("GET", "settings"))["settings"]
    await windows("open", "one", tab="overview")
    await windows.click("one", ".open-wizard")
    words = []
    for _ in range(6):
        await windows("run", "one", code=f"{NEXT}.click();")
        words += await windows.shown_by("one")
    # The fans have values, so the test can be left out without others in their place.
    assert TEXTS["wizard.measure_title"] in words and TEXTS["fans.configured"] in words
    assert TEXTS["wizard.measure_later"] not in words and TEXTS["wizard.not_measured"] not in words
    assert TEXTS["wizard.summary_title"] in words and words.count(TEXTS["wizard.as_now"]) == len(now)
    assert all(words.count(one) == 1 and f"{TEXTS['wizard.as_now']} · {one}" in words for one in now)
    await windows("run", "one", code=f"{NEXT}.click();")
    assert (await windows.ask("GET", "settings"))["settings"] == before
    # A drive that is left out is still monitored, and no group names it; a fan that is new has safe values.
    await windows.ask("PUT", "settings", {**before, "pwms": before["pwms"][1:]})
    await windows("advance", "one", ms=4_000)
    await windows(
        "run", "one", code=f"startWizard(); wizard.drives.delete({json.dumps(B)}); wizard.pwms.add('{CHIP}/pwm1'); goTo(3);"
    )
    assert TEXTS["wizard.measure_later"] in await windows.shown_by("one")
    await windows("run", "one", code=f"goTo(6); {NEXT}.click();")
    after = (await windows.ask("GET", "settings"))["settings"]
    assert after["drives"] == [A] and sorted(after["monitor_drives"]) == sorted([A, B, N])
    assert [(one["path"][-4:], one["start"], one["stop"], one["drives"]) for one in after["pwms"]] == [
        ("pwm2", 92, 62, []),
        ("pwm1", 200, 110, []),
    ]


NEXT = "[...document.querySelectorAll('#setup-body .wizard-nav button')].filter((one) => !one.hidden && one.dataset.icon === 'arrow_right')[0]"
CHOICES = "return [...document.querySelectorAll('#setup-body .choice')].map((one) => [one.querySelector('strong').textContent, one.querySelector('small').classList.contains('error') && one.querySelector('small').textContent, one.querySelector('input').checked]);"


async def test_the_guided_setup_while_a_drive_and_a_fan_are_gone(windows: Windows) -> None:
    """They are there, as in Settings, with what they have of their own: to be left in, or taken out by who knows that they are.

    With none of the chosen ones on the host it is another host, and they are not ticked.
    """
    await chip_more(windows)
    gone = "/sys/class/hwmon/hwmon1/pwm1"
    fans = [{"path": path, "start": 90, "stop": 60, "drives": drives} for path, drives in ((f"{CHIP}/pwm1", []), (gone, [B]))]
    own = {"drive_limits": {B: {"max": 44}}, "spin_down_time_s": 0, "spin_down_drives": {B: 1800}}
    now = (await windows.ask("GET", "settings"))["settings"]
    await windows.ask("PUT", "settings", {**now, **own, "pwms": fans})
    for name in ("sdb", B.removeprefix("/dev/")):
        (windows.root / "dev" / name).unlink()
    chip, away = windows.root / "sys/class/hwmon/hwmon1", windows.root / "away"
    chip.rename(away)
    before = (await windows.ask("GET", "settings"))["settings"]

    async def choices(step: int) -> Any:
        """What can be chosen in a step: its name, what is said of it when it is gone, and whether it is ticked."""
        return await windows("run", "one", code=f"goTo({step}); {CHOICES}")

    await windows("open", "one", tab="overview")
    await windows.click("one", ".open-wizard")
    short = B.rsplit("/", 1)[1]
    assert await choices(1) == [
        ["Samsung 980", False, False],
        ["ST4000VN006", False, True],
        [short, TEXTS["bays.missing"], True],
    ]
    assert await choices(2) == [
        ["Front", False, True],
        ["nct6798 · pwm2", False, False],
        [gone, TEXTS["fans.not_found"], True],
    ]
    await windows("run", "one", code=f"{NEXT}.click();")  # the PWM test, which leaves out the one that is gone
    assert TEXTS["fans.not_found"] in await windows.shown_by("one")
    asked = "const sent = []; const real = api; api = async (...all) => void sent.push(all); startMeasure(); api = real; return sent[0][2].paths;"
    assert await windows("run", "one", code=asked) == [f"{CHIP}/pwm1"]
    await windows("run", "one", code="goTo(5);")
    assert "30 minutes · Never" in await windows.shown_by("one")
    await windows("run", "one", code="goTo(6);")
    assert f"ST4000VN006 (sda), {short}" in (seen := await windows.shown_by("one")) and f"Front, {gone}" in seen
    await windows("run", "one", code=f"{NEXT}.click();")
    assert (await windows.ask("GET", "settings"))["settings"] == before
    # Taken out, they go with what was theirs; the drive is still monitored, as any other that is left out.
    await windows("advance", "one", ms=4_000)
    await windows("run", "one", code="startWizard(); goTo(1);")
    for step, last in ((1, 2), (2, 2)):
        tick = f"const box = [...document.querySelectorAll('#setup-body .choice input[type=checkbox]')][{last}]; box.checked = false; box.dispatchEvent({{ type: 'change' }});"
        await windows("run", "one", code=f"goTo({step}); {tick}")
    await windows("run", "one", code=f"goTo(6); {NEXT}.click();")
    after = (await windows.ask("GET", "settings"))["settings"]
    assert (after["drives"], after["monitor_drives"]) == ([A], before["monitor_drives"])
    assert [fan["path"] for fan in after["pwms"]] == [f"{CHIP}/pwm1"]
    assert (after["drive_limits"], after["spin_down_drives"]) == ({}, {})
    # Nothing of the settings is here: as at a first setup, with the old ones to be seen.
    away.rename(chip)
    await windows.ask("PUT", "settings", {**before, "drives": [B], "pwms": fans[1:]})
    chip.rename(away)
    await windows("advance", "one", ms=20_000)
    await windows("run", "one", code="startWizard();")
    assert await choices(1) == [
        ["Samsung 980", False, False],
        ["ST4000VN006", False, True],
        [short, TEXTS["bays.missing"], False],
    ]
    assert await choices(2) == [
        ["Front", False, False],
        ["nct6798 · pwm2", False, False],
        [gone, TEXTS["fans.not_found"], False],
    ]


async def test_the_guided_setup_after_a_start_with_the_drives_alone(windows: Windows) -> None:
    """They sleep without any fan: how long is theirs already, while the temperatures, which are for the fans, are the defaults."""
    now = (await windows.ask("GET", "settings"))["settings"]
    await windows.ask("PUT", "settings", {**now, "pwms": [], "spin_down_time_s": 2700})
    await windows("open", "one", tab="overview")
    await windows.click("one", ".open-wizard")
    assert await windows("run", "one", code="return [wizard.preset, wizard.spinDown];") == ["balanced", "now"]
    await windows("run", "one", code="goTo(4);")
    assert TEXTS["wizard.as_now"] not in await windows.shown_by("one")
    await windows("run", "one", code="goTo(5);")
    assert "45 minutes" in await windows.shown_by("one")


async def test_the_guided_setup_with_the_names_of_the_kernel(windows: Windows) -> None:
    """/dev/sdb in the settings, as an old variable has it: that drive is ticked, no other, and saved under a name that stays."""
    now = (await windows.ask("GET", "settings"))["settings"]
    await windows.ask("PUT", "settings", {**now, "drives": ["/dev/sdb"], "monitor_drives": ["/dev/sdb", N]})
    await windows("open", "one", tab="overview")
    await windows.click("one", ".open-wizard")
    assert await windows("run", "one", code="return [[...wizard.drives], [...wizard.pwms]];") == [[B], [f"{CHIP}/pwm1"]]
    save = "goTo(6); document.querySelector('#setup-body .wizard-nav [data-icon=arrow_right]').click();"
    # A save that the server refuses says what is wrong, and of what.
    await windows("run", "one", code=f"wizard.drives.add('/dev/mapper/vg-data'); {save}")
    refused = await windows("run", "one", code="return document.querySelector('#setup-body .error').textContent;")
    assert (
        refused.startswith(TEXTS["error.invalid_settings"])
        and f"/dev/mapper/vg-data: {TEXTS['error.invalid_drive']}" in refused
    )
    await windows("run", "one", code=f"wizard.drives.delete('/dev/mapper/vg-data'); {save}")
    saved = (await windows.ask("GET", "settings"))["settings"]
    assert (saved["drives"], saved["monitor_drives"]) == ([B], [N, B])


async def test_the_guided_setup_from_its_first_page_to_the_fans(windows: Windows) -> None:
    """It opens by itself on a host that was never set up, asks, and leaves the fans controlled; a fan is heard on the way."""
    await windows.ask("DELETE", "settings")
    # A memory stick, which the kernel takes for a hard drive, and an array of drives: neither has a temperature.
    stick = windows.root / "sys/devices/pci0000:00/0000:00:14.0/usb1/1-1/host9/block/sdc"
    for name, text in {"device/model": "Ultra Fit\n", "queue/rotational": "1\n", "size": "60062500\n"}.items():
        write(stick / name, text)
    (windows.root / "sys/class/block/sdc").symlink_to(stick)
    # Two on a RAID controller: one of its volumes, and a SATA drive that it only passes on.
    for number, name, vendor, model in ((0, "sdd", "AVAGO", "MR9361-8i"), (1, "sde", "ATA", "WDC WD40EFRX")):
        drive = windows.root / f"sys/devices/pci0000:00/0000:05:00.0/host8/target8:2:{number}/8:2:{number}:0/block/{name}"
        for file, text in {
            "device/model": model,
            "device/vendor": vendor,
            "queue/rotational": "1",
            "size": "60062500",
        }.items():
            write(drive / file, text + "\n")
        (windows.root / f"sys/class/block/{name}").symlink_to(drive)
    links = {
        "usb-SanDisk_Ultra_Fit_4C53-0:0": "sdc",
        "scsi-3600605b0": "sdd",
        "ata-WDC_WD40EFRX_1": "sde",
        "md-name-nas:0": "md0",
    }
    for link, name in links.items():
        write(windows.root / "dev" / name, "")
        (windows.root / "dev/disk/by-id" / link).symlink_to(f"../../{name}")

    async def press(what: str, tab: str = "setup") -> list[str]:
        """Press a button by its text, in its step; return what the page shows then."""
        find = (
            f"[...document.querySelectorAll('#tab-{tab} button')].find((one) => one.textContent === {json.dumps(TEXTS[what])})"
        )
        await windows("run", "one", code=f"{find}.click();")
        return await windows.shown_by("one")

    await windows("open", "one", tab="overview", storage={"setupSkipped": ""})
    assert TEXTS["wizard.welcome_title"] in await windows.shown_by("one")
    seen = await press("wizard.start")
    # The hard drives are ticked, but not the SSD nor the stick; the array is not there.
    assert TEXTS["wizard.drives_title"] in seen and any(text.startswith("sdc") and text.endswith("USB") for text in seen)
    ticks = "return Object.fromEntries([...document.querySelectorAll('#setup-body .choice')].map((one) => [one.querySelector('small').textContent.replace(/ .* · /, ' '), one.querySelector('input').checked]));"
    ticked = {"sda hard drive": True, "sdb hard drive": True, "nvme0n1 SSD": False, "sdc USB": False}
    ticked |= {"sdd hard drive": False, "sde hard drive": True}
    assert await windows("run", "one", code=ticks) == ticked
    seen = await press("wizard.next")
    assert TEXTS["wizard.fans_title"] in seen and "[button, off]" in seen  # no fan was chosen yet
    assert TEXTS["fans.only_drives"] in seen and any(text.endswith(" % · 812 RPM") for text in seen)
    pwm = windows.root / "sys/class/hwmon/hwmon2/pwm1"
    write(pwm.with_name("fan1_input"), "640\n")
    await windows("advance", "one", ms=16_000)  # nothing is pressed, and the speeds are those of now
    assert any(text.endswith(" % · 640 RPM") for text in await windows.shown_by("one"))
    await press("wizard.identify")
    assert pwm.read_text().strip() == "255" and (await windows.ask("GET", "status"))["manual"] is True
    await windows("advance", "one", ms=4_000)
    assert TEXTS["wizard.identify_running"].replace("{seconds}", "6") in await windows.shown_by("one")
    await windows("advance", "one", ms=7_000)
    assert (await windows.ask("GET", "status"))["manual"] is False
    await windows("run", "one", code="document.querySelector('#setup-body input[type=checkbox]').click();")
    # A look at another tab: it goes on from here. Closed, it would begin again.
    before = await windows.shown_by("one")
    await windows("run", "one", code="showTab('smart');")
    assert await windows.click("one", ".open-wizard") == before and "[wizard-fan-0: true]" in before
    seen = await press("wizard.next")
    assert TEXTS["wizard.measure_title"] in seen
    # Nothing new, nothing drawn again: the button that the keyboard is on stays where it is.
    focus = "const button = document.querySelector('#setup-body .wizard-nav button:not(.link)'); button.focus();"
    await windows("run", "one", code=focus)
    await windows("advance", "one", ms=10_000)
    assert await windows("run", "one", code="return document.activeElement.tagName;") == "BUTTON"
    seen = await press("wizard.measure_start")
    assert TEXTS["wizard.measure_running"] in seen and f"{TEXTS['pwmtest.running']} …" in seen  # the one that it tests now
    # The drives that were ticked are watched, though they are not in the settings yet.
    supervisor = windows.client.app[SUPERVISOR]
    hard = (f"{BY_ID}ata-ST4000VN006-3CW104_ZW627CWW", B, f"{BY_ID}ata-WDC_WD40EFRX_1")
    assert supervisor._test_drives == hard and supervisor.settings.drives == ()
    await press("action.cancel_test")
    supervisor.test.stopped_by = "hot"  # as the watch does
    await windows("advance", "one", ms=4_000)
    assert TEXTS["pwmtest.stopped_hot"] in await windows.shown_by("one")
    await press("wizard.measure_later")
    await windows("run", "one", code="document.querySelector('#setup-body [value=cool]').click();")
    await press("wizard.next")
    await press("wizard.next")
    seen = await press("wizard.save")
    assert TEXTS["wizard.summary_title"] not in seen and TEXTS["overview.mode"] in seen
    saved = (await windows.ask("GET", "settings"))["settings"]
    assert [drive["path"] if isinstance(drive, dict) else drive for drive in saved["pwms"]] == [f"{CHIP}/pwm1"]
    assert saved["drives"] == [*hard] and (saved["drive_temp_min"], saved["drive_temp_max"]) == (30, 45)
    assert (await windows.ask("GET", "status"))["mode"] == "running"
    assert TEXTS["wizard.welcome_title"] in await windows.click("one", ".open-wizard")  # saved: it begins again
    await press("wizard.start")
    assert await windows("run", "one", code=ticks) == ticked
    # By hand, in a page where it did not open by itself.
    await windows("open", "two", tab="overview")
    await windows.click("two", ".open-wizard")
    await windows.click("two", "#setup-body .wizard-nav button:not(.secondary):not(.link)")
    assert await windows("run", "two", code=ticks) == ticked


async def test_the_fans_are_tested_and_the_results_go_in_the_settings(windows: Windows) -> None:
    """Start, Cancel and Use the results are there when they can do something; the results fill the form, which is saved."""
    script = windows.root / "bin/hddfancontrol"
    body = "if 'pwm-test' in sys.argv:\n    time.sleep(0.2)\n    print('INFO start/stop thresholds: 120/60')\nelse:\n    time.sleep(60)\n"
    script.write_text(script.read_text().replace("time.sleep(60)\n", body))
    await windows("open", "one", tab="pwmtest")
    buttons = "return ['start', 'cancel', 'use'].map((name) => !$(`pwmtest-${name}`).disabled);"
    assert await windows("run", "one", code=buttons) == [True, False, False]
    assert TEXTS["fans.only_drives"] in await windows.shown_by("one")
    await windows.click("one", "#pwmtest-start")  # nothing is ticked: nothing starts
    assert (await windows.ask("GET", "status"))["pwm_test"]["paths"] == []
    await windows.click("one", "#pwmtest-list input")
    await windows.click("one", "#pwmtest-start")
    assert await windows("run", "one", code=buttons) == [False, True, False]
    for _ in range(200):
        if not (await windows.ask("GET", "status"))["pwm_test"]["running"]:
            break
        await asyncio.sleep(0.02)
    await windows("advance", "one", ms=4_000)
    assert await windows("run", "one", code=buttons) == [True, False, True]
    seen = await windows.shown_by("one")
    assert [TEXTS["pwmtest.done"], "120", "60"] == seen[seen.index(TEXTS["pwmtest.done"]) :][:3]
    await windows.click("one", "#pwmtest-use")
    seen = await windows.shown_by("one")
    assert all(TEXTS[name] in seen for name in ("pwmtest.review", "settings.unsaved", "fans.only_drives"))
    await windows("run", "one", code="$('settings-form').requestSubmit();")
    [pwm] = (await windows.ask("GET", "settings"))["settings"]["pwms"]
    assert (pwm["start"], pwm["stop"]) == (120, 60)


async def test_the_card_of_a_sas_drive(windows: Windows) -> None:
    """Its defects, its errors, its risk and its self-test, as for the other drives; an ID of an attribute it has none."""
    counters = {"scsi_grown_defect_list": 773, "scsi_error_counter_log": {"read": {"total_uncorrected_errors": 39}}}
    test = {"code": {"string": "Background long"}, "result": {"value": 5, "string": "Failed in first segment"}}
    said = {
        "device": {"protocol": "SCSI"},
        "scsi_model_name": "HP MB4000JVYZQ",
        "scsi_transport_protocol": {"value": 6},
        "rotation_rate": 7200,
        "power_on_time": {"hours": 63802},
        "smart_status": {"passed": True},
        "scsi_self_test_0": {**test, "power_on_time": {"hours": 63000}},
    }
    windows.smart[A] = summarize({**said, **counters}, 0)
    await windows.read_smart()
    await windows("open", "one", tab="smart")
    seen = await windows.shown_by("one")
    for warning in ("reallocated_sectors", "reported_uncorrectable", "selftest_failed"):
        assert TEXTS[f"smart.warn.{warning}"] in seen
    assert {"773", "39"} <= set(seen)
    card = f"""document.querySelector('#smart-list [title="{A}"]').closest('article')"""
    await windows("run", "one", code=f"{card}.querySelector('.details-open').click();")
    dialog = await windows("run", "one", code="return document.querySelector('dialog').textContent;")
    assert "Long · Failed · Failed in first segment · 63000 hours" in dialog and TEXTS["health.title"] in dialog
    assert "null" not in dialog and "undefined" not in dialog


async def test_the_card_of_an_ssd(windows: Windows) -> None:
    """No failure rate, which is of hard drives: whether the drive reports a problem, and no note on where a rate is from."""
    table = [{"id": 5, "name": "Reallocate_NAND_Blk_Cnt", "raw": {"value": 5, "string": "5"}}]
    said = {"model_name": "CT500MX500SSD1", "rotation_rate": 0, "power_on_time": {"hours": 20000}}
    windows.smart[A] = summarize({**said, "smart_status": {"passed": True}, "ata_smart_attributes": {"table": table}}, 0)
    await windows.read_smart()
    await windows("open", "one", tab="smart")
    card = f"""document.querySelector('#smart-list [title="{A}"]').closest('article')"""
    seen = await windows("run", "one", code=f"return {card}.textContent;")
    assert TEXTS["health.nvme_warn"] in seen and TEXTS["health.like_average"] not in seen
    await windows("run", "one", code=f"{card}.querySelector('.details-open').click();")
    dialog = await windows("run", "one", code="return document.querySelector('dialog').textContent;")
    assert "Reallocate_NAND_Blk_Cnt" in dialog
    assert not any(
        TEXTS[text] in dialog for text in ("health.title", "health.note_risk", "health.note_age", "health.note_wear")
    )


async def test_a_drive_from_its_card(windows: Windows) -> None:
    """Its details with their trend; once it is gone: archived, monitored again, and deleted at the second press only."""
    attribute = {"id": 5, "name": "Reallocated_Sector_Ct", "value": 99, "worst": 99, "thresh": 10, "raw": "8", "failed": ""}
    test = {"type": "Extended offline", "result": "Completed: read failure", "passed": False, "hours": 21000, "running": False}
    windows.smart[N].update(
        attributes=[attribute], selftest=test, reallocated_sectors=8, status="warning", warnings=["selftest_failed"]
    )
    await windows.read_smart()
    await windows("open", "one", tab="smart")
    seen = await windows.shown_by("one")
    assert TEXTS["smart.warn.selftest_failed"] in seen and "{/dev/disk/by-id/nvme-Samsung_980_S64}" in seen
    card = f"""document.querySelector('#smart-list [title="{N}"]').closest('article')"""
    await windows("run", "one", code=f"{card}.querySelector('.details-open').click();")
    dialog = await windows("run", "one", code="return document.querySelector('dialog').textContent;")
    assert all(text in dialog for text in ("Reallocated_Sector_Ct", "Completed: read failure", TEXTS["smart.trend"]))
    await windows("run", "one", code="document.querySelector('dialog .dialog-close').click();")
    assert await windows("run", "one", code="return document.querySelector('dialog');") is None
    await windows.click("one", "#smart-refresh")
    await windows("advance", "one", ms=4_000)
    await windows.ask("PUT", "labels", {"key": N, "label": "System"})
    await drive_gone(windows)
    await windows("advance", "one", ms=20_000)
    assert TEXTS["drive.gone"] in await windows.shown_by("one")
    press = "[...document.querySelectorAll('{where} button')].find((one) => one.textContent === {text}).click();"
    await windows("run", "one", code=press.format(where="#smart-list", text=json.dumps(TEXTS["action.archive"])))
    assert list(await windows.ask("GET", "drives/archived")) == [N]
    await windows("run", "one", code="$('archived-drives').open = true;")
    assert "System" in await windows.shown_by("one")
    await windows("run", "one", code=press.format(where="#archived-list", text=json.dumps(TEXTS["action.restore_drive"])))
    assert await windows.ask("GET", "drives/archived") == {}
    delete = press.format(where="#smart-list", text=json.dumps(TEXTS["action.delete_drive"]))
    await windows("run", "one", code=delete)
    await windows("advance", "one", ms=6_000)  # nothing more: the button goes back to what it was
    await windows("run", "one", code=delete)
    assert N in (await windows.ask("GET", "smart"))
    await windows("run", "one", code=press.format(where="#smart-list", text=json.dumps(TEXTS["action.delete_confirm"])))
    assert N not in (await windows.ask("GET", "smart")) and "System" not in (await windows.ask("GET", "labels")).values()
    assert (await windows.ask("GET", "bays"))["slots"] == [A, "", ""]


async def test_the_bays_are_moved_like_blocks(windows: Windows) -> None:
    """Dragged one onto another, or with two presses; nothing is saved before the button, and an error is said."""
    await windows("open", "one", tab="smart")
    await windows("run", "one", code="$('bay-edit').open = true;")
    await windows("advance", "one", ms=0)
    chosen = "return [...document.querySelectorAll('#bay-editor select')].map((one) => one.value);"
    assert await windows("run", "one", code=chosen) == [A, "", N]
    drag = """const grips = [...document.querySelectorAll('.bay-grip')];
    grips[0].dispatchEvent({ type: 'pointerdown', button: 0 });
    for (const over of [0, 1, 2]) {
      document.elementFromPoint = () => document.querySelectorAll('#bay-editor .bay')[over];
      grips[0].dispatchEvent({ type: 'pointermove' });
    }
    grips[0].dispatchEvent({ type: 'pointerup' });
    grips[0].click();"""
    await windows("run", "one", code=drag)
    assert await windows("run", "one", code=chosen) == [N, "", A]
    # While a bay is picked nothing is drawn again, whatever changes elsewhere; the second press swaps them.
    await windows("run", "one", code="document.querySelectorAll('.bay-grip')[1].click();")
    await windows.ask("PUT", "labels", {"key": A, "label": "Parity"})
    await windows("advance", "one", ms=4_000)
    assert await windows("run", "one", code="return document.querySelectorAll('#bay-editor .picked').length;") == 1
    await windows("run", "one", code="document.querySelectorAll('.bay-grip')[0].click();")
    assert await windows("run", "one", code=chosen) == ["", N, A]
    assert (await windows.ask("GET", "bays"))["slots"] == [A, "", N]
    seen = await windows.click("one", "#bay-save")
    assert TEXTS["bays.saved"] in seen and (await windows.ask("GET", "bays"))["slots"] == ["", N, A]
    await windows(
        "run",
        "one",
        code="document.querySelector('#bay-editor select').value = document.querySelectorAll('#bay-editor select')[2].value;",
    )
    assert TEXTS["error.duplicate"] in await windows.click("one", "#bay-save")
    assert (await windows.ask("GET", "bays"))["slots"] == ["", N, A]


async def test_the_form_of_the_settings(windows: Windows) -> None:
    """A schedule made of choices, a limit that the drive recommends, a wrong value, the backup, and the way back."""
    await windows("open", "one", tab="settings")
    await windows(
        "run", "one", code="for (const fold of document.querySelectorAll('#settings-form details')) fold.open = true;"
    )
    field = "[data-cron-field=selftest_long]"
    await windows.click("one", f"{field} .cron-compose")
    await windows.fill("one", "#cron-builder-selftest_long select", "days")
    await windows.fill("one", "#cron-builder-selftest_long input[type=time]", "04:30")
    for day in (0, 1):  # Monday and Tuesday are taken out
        await windows(
            "run", "one", code=f"document.querySelectorAll('#cron-builder-selftest_long .chip input')[{day}].click();"
        )
    assert await windows("run", "one", code="return $('settings-form').selftest_long.value;") == "30 4 * * 0,3-6"
    await windows.fill("one", "#cron-builder-selftest_long select", "month")
    await windows.fill("one", ".cron-month-days", "1, 15")
    await windows.fill("one", "[name=smart_schedule]", "every day")
    await windows("advance", "one", ms=1_000)
    assert TEXTS["error.cron_fields"] in await windows(
        "run", "one", code="return document.querySelector('[data-error=smart_schedule]').textContent;"
    )
    await windows.fill("one", "[name=smart_schedule]", "0 5 * * *")
    await windows.click("one", "#limit-list button")
    await windows.fill("one", "[name=drive_temp_min]", "60")
    await windows("run", "one", code="$('settings-form').requestSubmit();")
    wrong = "return [...document.querySelectorAll('[data-error]')].map((one) => one.textContent).filter(Boolean).length;"
    assert await windows("run", "one", code=wrong) >= 1
    await windows.fill("one", "[name=drive_temp_min]", "34")
    await windows("run", "one", code="$('settings-form').requestSubmit();")
    saved = (await windows.ask("GET", "settings"))["settings"]
    assert (saved["selftest_long"], saved["smart_schedule"], saved["drive_temp_min"]) == ("30 4 1,15 * *", "0 5 * * *", 34)
    assert saved["drive_limits"] == {A: {"max": 60}}
    await windows.click("one", "#notify-test")
    assert await windows.text("one", "notify-result") == TEXTS["error.no_notify_url"]
    # One that is typed and not saved would not be the one that it goes to: nothing is sent.
    await windows.fill("one", "[name=notify_url]", "https://ntfy.invalid/new")
    await windows("asked", "one")
    await windows.click("one", "#notify-test")
    assert await windows.text("one", "notify-result") == TEXTS["settings.notify_unsaved"]
    assert "POST /api/notify/test" not in await windows("asked", "one")
    await windows.click("one", "#discard-settings")
    # The backup, then the way back to the environment, at the second press only; then the backup again.
    await windows.click("one", "#export-settings")
    backup = await windows("saved", "one")
    assert json.loads(backup)["settings"]["drive_temp_min"] == 34
    await windows.click("one", "#reset-settings")
    await windows("advance", "one", ms=6_000)
    await windows.click("one", "#reset-settings")
    assert (await windows.ask("GET", "settings"))["source"] == "file"
    await windows.click("one", "#reset-settings")
    assert (await windows.ask("GET", "settings"))["source"] == "environment"
    await windows("run", "one", code=f"await importSettings({{ text: async () => {json.dumps(backup)} }});")
    assert (await windows.ask("GET", "settings"))["settings"] == saved
    assert TEXTS["settings.imported"] in await windows.text("one", "backup-result")


async def test_the_login_from_the_security_tab(windows: Windows) -> None:
    """A token that reads, the two-factor login with a real code, its recovery codes, another password, and the way out."""
    old, new = LOGIN["password"], "another-long-password"
    await windows("open", "one", tab="security")
    await windows("open", "other", tab="security")
    await windows.fill("one", "#token-form [name=current]", "not this one")
    await windows("run", "one", code="$('token-form').requestSubmit();")
    assert await windows.text("one", "token-result") == TEXTS["error.wrong_password"]
    await windows.fill("one", "#token-form [name=current]", old)
    await windows("run", "one", code="$('token-form').requestSubmit();")
    assert (await windows.text("one", "token-value")).startswith("hfc_")
    await windows("advance", ms=61_000)
    assert (await windows.text("one", "token-value")).startswith("hfc_")  # shown once: it is not taken away
    assert await windows.text("other", "token-state") == await windows.text("one", "token-state") != TEXTS["token.none"]
    assert TEXTS["token.none"] in await windows.click("one", "#token-delete")
    # The two-factor login, as an app would do it.
    await windows.fill("one", "#two-factor-form [name=current]", old)
    await windows("run", "one", code="$('two-factor-form').requestSubmit();")
    secret = base64.b32decode((await windows.text("one", "two-factor-secret")).replace(" ", ""))
    assert await windows("run", "one", code="return document.querySelectorAll('#two-factor-qr path').length;") == 1
    await windows.fill("one", "#two-factor-confirm [name=otp]", app_code(secret, int(time.time() // 30)))
    await windows("run", "one", code="$('two-factor-confirm').requestSubmit();")
    codes = await windows("run", "one", code="return [...$('recovery-codes').children].map((one) => one.textContent);")
    assert len(codes) == 10
    await windows.click("one", "#recovery-file")
    saved = await windows("saved", "one")
    assert all(code in saved for code in codes)
    await windows("advance", "one", ms=61_000)
    assert await windows("run", "one", code="return $('recovery').hidden;") is False
    await windows.click("one", "#recovery-done")
    assert await windows("run", "one", code="return [$('recovery').hidden, $('recovery-codes').children.length];") == [True, 0]
    for name, value in {"current": old, "otp": codes[0]}.items():
        await windows.fill("one", f"#two-factor-form [name={name}]", value)
    await windows.click("one", "#two-factor-off")
    assert await windows.text("one", "two-factor-result") == TEXTS["two_factor.off_now"]
    # Another password: two that differ go nowhere.
    for name, value in {"current": old, "username": "anto", "password": new, "confirm": "else"}.items():
        await windows.fill("one", f"#auth-form [name={name}]", value)
    await windows("run", "one", code="$('auth-form').requestSubmit();")
    assert await windows.text("one", "auth-result") == TEXTS["error.password_mismatch"]
    await windows.fill("one", "#auth-form [name=confirm]", new)
    await windows("run", "one", code="$('auth-form').requestSubmit();")
    assert await windows.text("one", "auth-result") == TEXTS["security.saved"]
    await windows("run", "one", code="$('logout').click();")
    await windows("advance", "other", ms=4_000)
    assert await windows("left", "one") == await windows("left", "other") == "/login"
    assert (
        await windows("login", username="anto", password=old) == 401
        and await windows("login", username="anto", password=new) == 200
    )


async def test_each_code_leads_to_what_it_means(windows: Windows) -> None:
    """In a banner, beside a field, after a button: a link to its section of docs/errors.md. In the log it can be looked for."""
    app = windows.client.app
    app[STATE]["checks"] = [{"code": "time_zone_unknown", "params": {"tz": "Rome"}}]
    links = "return [...document.querySelectorAll('{}')].map((one) => [one.textContent, one.href, one.getAttribute('rel'), one.getAttribute('target')]);"
    page = "https://github.com/anto294/hddfancontrol_webui/blob/main/docs/errors.md"
    outside = ["noopener noreferrer", "_blank"]
    await windows("open", "one", tab="settings")
    assert await windows("run", "one", code=links.format("#banners a.code")) == [["HFC-110", f"{page}#hfc-110", *outside]]
    await windows.fill("one", "#settings-form [name=drive_temp_max]", "20")
    await windows("run", "one", code="document.querySelector('#settings-form [type=submit]').click();")
    await windows("advance", "one", ms=1_000)
    beside = await windows("run", "one", code=links.format("[data-error=drive_temp_max] a.code, #save-result a.code"))
    assert sorted(beside) == [[f"HFC-{code}", f"{page}#hfc-{code}", *outside] for code in (510, 513)]
    # In a text that every poll looks at, and that stays as it was when nothing has changed.
    app[SUPERVISOR].test.stopped_by = "hot"
    await windows("run", "one", code="showTab('pwmtest');")
    await windows("advance", "one", ms=4_000)
    stopped = await windows("run", "one", code=links.format("#pwmtest-stopped a.code"))
    assert stopped == [["HFC-225", f"{page}#hfc-225", *outside]]
    await windows("run", "one", code="window.link = document.querySelector('#pwmtest-stopped a.code');")
    await windows("advance", "one", ms=4_000)
    assert await windows("run", "one", code="return window.link === document.querySelector('#pwmtest-stopped a.code');")
    logs = app[SUPERVISOR].logs
    logs.add("sensors", "Loaded module nct6775")
    logs.add("sensors", "WARNING: cannot load module it87 (HFC-112)")
    await windows("run", "one", code="showTab('logs');")
    await windows("advance", "one", ms=4_000)
    assert "nct6775" in await windows.text("one", "log")
    await windows.fill("one", "#log-source", "problems")
    told = (await windows.text("one", "log")).splitlines()
    assert told and all("HFC-" in line for line in told) and any("it87 (HFC-112)" in line for line in told)
    logs.add("sensors", "Nothing to say")
    logs.add("fan-control", "ERROR: cannot write (HFC-202)")
    await windows("advance", "one", ms=4_000)
    assert len((await windows.text("one", "log")).splitlines()) == len(told) + 1


async def test_what_the_page_says_above_the_tabs(windows: Windows) -> None:
    """An alert that is taken note of, a check that is hidden until it says something else, a newer release, and the report."""
    app = windows.client.app
    alerts = Alerts(lambda: app[SUPERVISOR].settings, lambda _: None, store=app[HISTORY])
    app[MONITOR].alerts = alerts
    await alerts.update({f"hot:{A}": ("drive_hot", {"drive": "sda", "temp": "52.5", "max": "50"})})
    app[STATE]["checks"] = [{"code": "no_drives", "params": {}}]
    app[STATE]["updates"] = types.SimpleNamespace(available={"version": "9.9.9", "url": "https://example.org/9.9.9"})
    await windows("open", "one", tab="overview")
    seen = await windows.shown_by("one")
    hot, check = (next(text for text in seen if part in text) for part in ("52.5", TEXTS["check.no_drives"]))
    assert await windows("run", "one", code="return [$('update').hidden, $('update-link').href];") == [
        False,
        "https://example.org/9.9.9",
    ]
    for what in ("alert.acknowledge", "action.hide"):
        find = (
            f"[...document.querySelectorAll('#banners button')].find((one) => one.textContent === {json.dumps(TEXTS[what])})"
        )
        await windows("run", "one", code=f"{find}.click();")
    await windows("advance", "one", ms=4_000)
    assert not {hot, check} & set(await windows.shown_by("one"))
    app[STATE]["checks"] = [{"code": "not_root", "params": {"uid": 1000}}]
    await windows("advance", "one", ms=4_000)
    assert TEXTS["check.not_root"].replace("{uid}", "1000") in await windows.shown_by("one")
    # Which settings cannot be used: the saved ones, or the variables, and then nothing is controlled.
    store, said = app[SUPERVISOR].store, [TEXTS[f"banner.{what}_error"] for what in ("settings", "environment")]
    for text, variables, wrong in (("{", "10s", said[:1]), ("{", "soon", said), (None, "soon", said[1:]), (None, "10s", [])):
        store._env = {"INTERVAL": variables}
        store.path.unlink(missing_ok=True) if text is None else store.path.write_text(text)
        store.load()
        await windows("advance", "one", ms=4_000)
        assert [text for text in await windows.shown_by("one") if text in said] == wrong
    # The report for a board that is not known yet: everything is shown before GitHub is opened with it.
    await windows("run", "one", code="showTab('fans');")
    await windows.click("one", "#support-prepare")
    await windows.click("one", "#support-open")
    assert (await windows("opened", "one")).startswith(
        "https://github.com/anto294/hddfancontrol_webui/issues/new?template=hardware_support.yml"
    )


async def test_a_line_of_the_charts_is_switched_off(windows: Windows) -> None:
    """From its name in the legend, and it stays off when the chart is drawn again."""
    await windows("open", "one", tab="history")
    lines = "return [...document.querySelectorAll('#chart-temp path')].length;"
    before = await windows("run", "one", code=lines)
    await windows.click("one", "#chart-temp button")
    await windows("advance", "one", ms=61_000)
    assert await windows("run", "one", code=lines) == before - 1
    await windows.click("one", "#chart-temp button")
    assert await windows("run", "one", code=lines) == before


async def test_the_language_is_chosen(windows: Windows) -> None:
    """The page is loaded again in it."""
    await windows("open", "one", tab="overview")
    assert await windows("run", "one", code="return I18N.locale;") == "en-GB"  # the dates and the numbers of this browser
    await windows.click("one", ".lang-button")
    await windows("run", "one", code="document.querySelector('li[data-code=it]').click();")
    assert (
        await windows("left", "one") == "reload"
        and await windows("run", "one", code="return localStorage.getItem('lang');") == "it"
    )


@pytest.mark.parametrize("kept", [True, False])
async def test_the_theme_is_chosen(windows: Windows, kept: bool) -> None:
    """As the system, light, dark and round again. Where the browser keeps nothing, it lasts for this page."""
    await windows("open", "one", tab="overview")
    if not kept:
        await windows("run", "one", code="localStorage.setItem = () => { throw new Error('denied'); };")
    look = "return [document.documentElement.dataset.theme || '', document.querySelector('.theme-button').title, localStorage.getItem('theme')];"
    for theme in ("light", "dark", "auto", "light"):
        await windows.click("one", ".theme-button")
        shown, title, saved = await windows("run", "one", code=look)
        assert (shown or "auto", title) == (theme, TEXTS[f"theme.{theme}"]) and saved == (theme if kept else None)


@pytest.mark.parametrize(("lang", "locale"), [("it", "it"), ("ar", "ar-u-nu-latn")])
async def test_the_page_in_another_language(windows: Windows, lang: str, locale: str) -> None:
    """Every tab is drawn, and no key stands where a text should be."""
    await windows("open", "one", tab="overview", storage={"lang": lang})
    assert await windows("run", "one", code="return I18N.locale;") == locale
    for tab in (*TABS, "security", "logs", "setup"):
        await windows("run", "one", code=f"showTab('{tab}'); if ('{tab}' === 'setup') openWizard();")
        seen = await windows.shown_by("one")
        assert len(seen) >= 5 and not TEXTS.keys() & set(seen), (tab, TEXTS.keys() & set(seen))


async def test_the_ipmi_tab_left_open_follows_too(windows: Windows, monkeypatch: pytest.MonkeyPatch) -> None:
    """EXPERIMENTAL (bmc.py). What another page saved shows; what was changed here and not saved stays, and can be saved."""
    bmc = windows.client.app[BMC]
    monkeypatch.setattr(bmc, "present", True)
    monkeypatch.setattr(bmc, "vendor", "dell")
    ticked = """return [...document.querySelectorAll("#tab-ipmi input[type=radio]:checked")]
        .filter((one) => !one.closest("[hidden]")).map((one) => one.value);"""

    async def shown(page: str) -> list[str]:
        """The tab, and what is chosen on it."""
        return [*await windows.shown_by(page), *await windows("run", page, code=ticked)]

    with monkeypatch.context() as failing:  # the first time that it is read
        failing.setattr(bmc, "describe", lambda: 1 / 0)
        await windows("open", "left", tab="ipmi")
        assert await windows.text("left", "ipmi-result")
    own = {"model": "dell-r730", "control": "webui", "profile": "custom", "curve": [[30, 20], [80, 100]]}
    seen = []
    for config in ({}, {"model": "dell-r730", "control": "webui", "min_percent": 15}, own, {}):
        await windows.ask("PUT", "bmc", config)
        await windows("advance", "left", ms=4_000)
        await windows("open", "new", tab="ipmi")
        seen.append(await shown("left"))
        assert seen[-1] == await shown("new")
        await windows("close", "new")
    assert seen[0] == seen[-1] and len({tuple(one) for one in seen}) == 3
    # It is read once for each change, not at every status.
    await windows("asked", "left")
    await windows("advance", "left", ms=10_000)
    assert "GET /api/bmc" not in await windows("asked", "left")
    # Changed here while the answer is on its way, and then while another page saves: it stays until it is undone.
    change, value = "$('ipmi-min').dispatchEvent(new Event('input'));", "return $('ipmi-min').value;"
    await windows.ask("PUT", "bmc", own)
    await windows("run", "left", code=f"loadIpmi(); $('ipmi-min').value = '33'; {change}")
    await windows.ask("PUT", "bmc", {**own, "min_percent": 40})
    await windows("advance", "left", ms=10_000)
    assert await windows("run", "left", code=value) == "33"
    await windows.fill("left", "#ipmi-min", 20)
    await windows("advance", "left", ms=4_000)
    assert await windows("run", "left", code=value) == "40"
    await windows.fill("left", "#ipmi-min", 33)
    assert TEXTS["settings.saved"] in await windows.click("left", "#ipmi-save")
    assert (await windows.ask("GET", "bmc"))["config"] == {**own, "min_percent": 33}
    await windows("advance", "left", ms=4_000)
    assert await windows("run", "left", code=value) == "33" and TEXTS["settings.saved"] in await windows.shown_by("left")


async def test_the_words_of_a_browser_that_translates_stay(windows: Windows) -> None:
    """It puts its own in the place of the page's, which came back at every poll: the page flickered. What is new still shows."""
    translate = """
      const undone = [];
      const walk = (node) => {
        for (const child of [...node.childNodes]) {
          if (child.tagName) { if (!["FONT", "SCRIPT", "STYLE", "OPTION"].includes(child.tagName)) walk(child); continue; }
          if (!child.data.trim()) continue;
          const font = document.createElement("font");
          font.append(`<${child.data}>`);
          undone.push(child.data);
          node.insertBefore(font, child);
          child.remove();
        }
      };
      walk(document.body);
      return undone;
    """
    for tab in TABS:
        await windows("open", tab, tab=tab)
        await windows("advance", tab, ms=9_000)
        assert len(await windows("run", tab, code=translate)) > 100
        undone = []
        for _ in range(3):
            await windows("advance", tab, ms=3_000)
            undone += await windows("run", tab, code=translate)
        # The load of the host is another one at every moment, and a chart is drawn whole.
        assert [text for text in undone if "CPUs" not in text and "%" not in text and "°" not in text] == [], tab
    await names(windows)
    for tab, name in (("overview", "Rear"), ("fans", "Rear"), ("overview", "Parity")):
        await windows("advance", tab, ms=9_000)
        assert any(name in text for text in await windows.shown_by(tab))
    # A slider writes where the polls do.
    await windows.ask("PUT", "manual", {"enabled": True})
    await windows("advance", "fans", ms=4_000)
    for value, percent in ((128, "50 %"), (64, "25 %"), (128, "50 %")):
        code = f"const range = document.querySelector('#fan-list input[type=range]'); range.value = {value};"
        code += "range.dispatchEvent(new Event('input')); return range.closest('.fan-line').querySelector('.pct').textContent;"
        assert await windows("run", "fans", code=code) == percent


async def send(windows: Windows, page: str, **fields: str) -> str:
    """Fill the form of the login page and press its button; return the error that it shows."""
    for name, value in fields.items():
        await windows.fill(page, f"[name={name}]", value)
    await windows("run", page, code="FIELD('login-button').click();")
    return await windows.text(page, "login-error")


async def test_the_login_page_of_a_first_start(aiohttp_client: Any, tmp_path: Path) -> None:
    """It asks for the code of the log, and for a username and a password. An error has its code, which leads to what to do."""
    gateway = await aiohttp_client(create_gateway(aiohttp.ClientSession, AuthStore(tmp_path, {}), lambda _: None))
    async with browser(gateway, gateway, tmp_path) as windows:
        await windows("open", "one", file="login.html")
        seen = await windows.shown_by("one")
        assert {TEXTS[f"setup.{text}"] for text in ("title", "text", "code", "code_help", "confirm", "create")} <= set(seen)
        assert not {TEXTS["login.code"], TEXTS["reset.forgot"]} & set(seen)
        warning = "const link = FIELD('plain-http-link'); return [FIELD('plain-http').hidden, link.href];"
        assert await windows("run", "one", code=warning) == [False, "https://nas.lan:28462/login"]
        password = LOGIN["password"]
        assert await send(windows, "one", code="nope", password=password, confirm="else") == TEXTS["error.password_mismatch"]
        assert await send(windows, "one", confirm=password) == TEXTS["error.wrong_setup_code"]
        link = "const link = document.querySelector('#login-error a.code'); return [link.textContent, link.href, link.getAttribute('target')];"
        page = "https://github.com/anto294/hddfancontrol_webui/blob/main/docs/errors.md#hfc-707"
        assert await windows("run", "one", code=link) == ["HFC-707", page, "_blank"]
        await windows("down", "one", on=True)
        assert await send(windows, "one") == TEXTS["error.network"]
        await windows("down", "one", on=False)
        # A reverse proxy answers for a web UI that starts again.
        await windows(
            "run", "one", code="window.ours = fetch; fetch = async () => new Response('<h1>502</h1>', { status: 502 });"
        )
        assert await send(windows, "one") == TEXTS["error.network"]
        await windows("run", "one", code="fetch = window.ours;")
        assert await send(windows, "one", code=str(gateway.app[SETUP].code)) == "" and await windows("left", "one") == "/"
        # From now on it is a login, with the name that the form proposed.
        await windows("open", "other", file="login.html")
        assert TEXTS["reset.forgot"] in await windows.shown_by("other")
        assert await send(windows, "other", username="admin", password="guess") == TEXTS["error.wrong_credentials"]
        assert await send(windows, "other", password=password) == "" and await windows("left", "other") == "/"


async def test_the_login_page_with_the_two_factor_login(aiohttp_client: Any, tmp_path: Path) -> None:
    """A code of the app or a recovery code, also in a page that was open before it was turned on."""
    auth = AuthStore(tmp_path, {})
    auth.replace_credentials(*LOGIN.values())
    gateway = await aiohttp_client(create_gateway(aiohttp.ClientSession, auth, lambda _: None))
    async with browser(gateway, gateway, tmp_path) as windows:
        await windows("open", "before", file="login.html")
        assert TEXTS["login.code"] not in await windows.shown_by("before")
        secret = base64.b32decode(gateway.app[TWO_FACTOR].begin())
        step = int(time.time() // 30)
        recovery = gateway.app[TWO_FACTOR].confirm(app_code(secret, step))
        assert await send(windows, "before", **LOGIN) == TEXTS["error.code_required"]
        assert TEXTS["login.code"] in await windows.shown_by("before")
        assert await send(windows, "before", otp=app_code(secret, step + 1)) == "" and await windows("left", "before") == "/"
        await windows("open", "one", file="login.html")
        assert TEXTS["login.code"] in await windows.shown_by("one")
        wrong = TEXTS["error.wrong_code_or_credentials"]
        assert await send(windows, "one", **LOGIN, otp="nonsense") == wrong
        # The clock of this device is an hour behind: that is why the codes of the app are refused.
        await windows("run", "one", code="const now = Date.now; Date.now = () => now() - 3600e3;")
        assert (await send(windows, "one", otp="nonsense")).startswith(f"{wrong} ")
        assert await windows("run", "one", code="return document.querySelectorAll('#login-error a.code').length;") == 1
        assert TEXTS["login.recovery"] in await windows.click("one", "#otp-other")
        assert await send(windows, "one", otp=recovery[0]) == "" and await windows("left", "one") == "/"


@pytest.mark.parametrize("from_env", [False, True])
async def test_the_login_page_when_nobody_can_log_in(aiohttp_client: Any, tmp_path: Path, from_env: bool) -> None:
    """The code of the log gives a new username and password, or, with those of the environment, ends the second step alone."""
    lines: list[str] = []
    auth = AuthStore(tmp_path, {"WEBUI_USERNAME": "anto", "WEBUI_PASSWORD": "a-long-password"} if from_env else {})
    if not from_env:
        auth.replace_credentials(*LOGIN.values())
    gateway = await aiohttp_client(create_gateway(aiohttp.ClientSession, auth, lines.append))
    second = gateway.app[TWO_FACTOR]
    second.confirm(app_code(base64.b32decode(second.begin()), int(time.time() // 30)))
    async with browser(gateway, gateway, tmp_path) as windows:
        await windows("open", "one", file="login.html")
        seen = await windows.click("one", "#forgot")
        text = "reset.text_environment" if from_env else "reset.text"
        assert {TEXTS[key] for key in ("reset.title", text, "reset.code", "reset.back")} <= set(seen)
        assert TEXTS["login.code"] not in seen and (TEXTS["security.password"] in seen) is not from_env
        found = LOGIN_CODE.search(lines[-1])
        assert lines[-1].startswith("LOGIN RESET") and found is not None
        new = {} if from_env else {"username": "new", "password": "another-password", "confirm": "another-password"}
        assert await send(windows, "one", **new, code="0000-0000-0000-0000") == TEXTS["error.wrong_reset_code"]
        assert await send(windows, "one", code=found.group()) == ""
        assert await windows("left", "one") == ("reload" if from_env else "/")
        assert not second.enabled and auth.username == ("anto" if from_env else "new")
