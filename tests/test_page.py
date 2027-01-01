"""The whole page without a browser: index.html with all its scripts, in the windows of page.js, and the real core behind them."""

from __future__ import annotations

import asyncio
import json
import shutil
import subprocess
import time
from collections import Counter
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from conftest import Client, ClientMaker

from hddfancontrol_webui.web import HISTORY, STATE

NODE = shutil.which("node")
STATIC = Path(__file__).parent.parent / "hddfancontrol_webui" / "static"
TEXTS = json.loads((STATIC / "i18n" / "en.json").read_text(encoding="utf-8"))
FETCH = {"X-Requested-With": "fetch"}
BY_ID = "/dev/disk/by-id/"
A, B, N = (BY_ID + name for name in ("wwn-0x5000c500e0000001", "wwn-0x5000c500e0000002", "nvme-Samsung_980_S64"))
CHIP = "/sys/class/hwmon/hwmon2"
TABS = ("overview", "fans", "smart", "settings", "pwmtest", "history")

pytestmark = pytest.mark.skipif(NODE is None, reason="node is not installed")


class Windows:
    """The windows of page.js, and the core that they ask."""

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


@pytest.fixture
async def windows(make_client: ClientMaker, tmp_path: Path) -> AsyncIterator[Windows]:
    """A host with three drives and a fan chip, all of them in the settings, measured a moment ago."""
    write(tmp_path / "dev/sdb", "")
    (tmp_path / "dev/disk/by-id/wwn-0x5000c500e0000002").symlink_to("../../sdb")
    write(tmp_path / "sys/class/block/sdb/device/model", "WDC WD40EFRX-68N32N0\n")
    write(tmp_path / "sys/class/block/sdb/size", "7814037168\n")
    smart: dict[str, dict[str, Any]] = {}

    async def read(device: str) -> dict[str, Any]:
        return {"status": "ok", "warnings": [], "attributes": [], **smart.get(device, {})}

    client = await make_client(smart_reader=read)
    measures = [("sda ST4000VN006", 41.0), ("sdb WDC WD40EFRX-68N32N0", 36.0), ("nvme0n1 Samsung 980", 47.0)]
    sample = {
        "time_utc": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "measures": [{"device": name, "temp_celcius": value} for name, value in measures],
    }
    (tmp_path / "config/templog/temps.jsonl").write_text(json.dumps(sample) + "\n")
    program = await asyncio.create_subprocess_exec(
        NODE or "node",
        str(Path(__file__).parent / "page.js"),
        str(STATIC),
        f"http://127.0.0.1:{client.port}",
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        limit=2**24,
    )
    windows = Windows(program, client, tmp_path)
    windows.smart = smart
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
    program.terminate()
    await program.wait()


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
    for name, text in {"name": "it8688", "pwm1": "90", "pwm1_enable": "2", "fan1_input": "700"}.items():
        write(chip / name, text + "\n")
    device = windows.root / "sys/devices/platform/it87.2624"
    device.mkdir(parents=True)
    (chip / "device").symlink_to("../../../devices/platform/it87.2624")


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
    *(chip_moved, chip_more, no_chip, reset, deleted),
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


async def test_a_page_that_begins_without_an_answer(windows: Windows) -> None:
    """Nothing could be read at the start: all of it is there after the first answers."""
    await windows("open", "good", tab="settings")
    await windows("open", "late", tab="settings", storage={})
    await windows(
        "run",
        "late",
        code="for (const key of ['settings', 'settingsRevision', 'labelsRevision', 'bays', 'baysRevision', 'status', 'formRevision', 'formBasis']) state[key] = null; state.labels = {}; state.hardware = { drives: [], hwmons: [], no_driver: [] };",
    )
    await windows("advance", ms=20_000)
    for tab in TABS:
        for page in ("good", "late"):
            await windows("run", page, code=f"showTab('{tab}');")
            await windows("advance", page, ms=4_000)
        assert await windows.shown_by("late") == await windows.shown_by("good"), tab


async def test_the_guided_setup_from_its_first_page_to_the_fans(windows: Windows) -> None:
    """It opens by itself on a host that was never set up, asks, and leaves the fans controlled; a fan is heard on the way."""
    await windows.ask("DELETE", "settings")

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
    assert TEXTS["wizard.drives_title"] in seen and seen.count("[null: true]") == 2  # the hard drives, and not the SSD
    seen = await press("wizard.next")
    assert TEXTS["wizard.fans_title"] in seen and "[button, off]" in seen  # no fan was chosen yet
    pwm = windows.root / "sys/class/hwmon/hwmon2/pwm1"
    await press("wizard.identify")
    assert pwm.read_text().strip() == "255" and (await windows.ask("GET", "status"))["manual"] is True
    await windows("advance", "one", ms=4_000)
    assert TEXTS["wizard.identify_running"].replace("{seconds}", "6") in await windows.shown_by("one")
    await windows("advance", "one", ms=7_000)
    assert (await windows.ask("GET", "status"))["manual"] is False
    await windows("run", "one", code="document.querySelector('#setup-body input[type=checkbox]').click();")
    seen = await press("wizard.next")
    assert TEXTS["wizard.measure_title"] in seen
    # Nothing new, nothing drawn again: the button that the keyboard is on stays where it is.
    focus = "const button = document.querySelector('#setup-body .wizard-nav button:not(.link)'); button.focus();"
    await windows("run", "one", code=focus)
    await windows("advance", "one", ms=10_000)
    assert await windows("run", "one", code="return document.activeElement.tagName;") == "BUTTON"
    await press("wizard.measure_start")
    assert TEXTS["wizard.measure_running"] in await windows.shown_by("one")
    await press("action.cancel_test")
    await windows("advance", "one", ms=4_000)
    await press("wizard.measure_later")
    await windows("run", "one", code="document.querySelector('#setup-body [value=cool]').click();")
    await press("wizard.next")
    await press("wizard.next")
    seen = await press("wizard.save")
    assert TEXTS["wizard.summary_title"] not in seen and TEXTS["overview.mode"] in seen
    saved = (await windows.ask("GET", "settings"))["settings"]
    assert [drive["path"] if isinstance(drive, dict) else drive for drive in saved["pwms"]] == [f"{CHIP}/pwm1"]
    assert len(saved["drives"]) == 2 and (saved["drive_temp_min"], saved["drive_temp_max"]) == (30, 45)
    assert (await windows.ask("GET", "status"))["mode"] == "running"


@pytest.mark.parametrize("lang", ["it", "ar"])
async def test_the_page_in_another_language(windows: Windows, lang: str) -> None:
    """Every tab is drawn, and no key stands where a text should be."""
    await windows("open", "one", tab="overview", storage={"lang": lang})
    for tab in (*TABS, "security", "logs", "setup"):
        await windows("run", "one", code=f"showTab('{tab}'); if ('{tab}' === 'setup') openWizard();")
        seen = await windows.shown_by("one")
        assert len(seen) >= 5 and not TEXTS.keys() & set(seen), (tab, TEXTS.keys() & set(seen))
