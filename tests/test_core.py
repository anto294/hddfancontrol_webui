"""The whole program, as __main__ runs it, on fake /sys and /dev trees: from its start to SIGTERM.

Its event loop controls the fans, and stands still while it opens a file or
starts a program whose disk does not answer (docs/decisions.md). So once the
web UI works it may do neither, whatever happens: threads do. And it starts,
and controls the fans, whatever /config is like.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import signal
import socket
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from pathlib import Path
from typing import Any

import aiohttp
import pytest
from conftest import ScriptMaker

from hddfancontrol_webui.history import History
from hddfancontrol_webui.storage import _in_memory

DRIVE = "/dev/disk/by-id/ata-ST4000VN006-3CW104_ZW627CWW"
PWM1 = "/sys/class/hwmon/hwmon2/pwm1"
REPO = Path(__file__).parent.parent
SETTINGS = {
    "drives": [DRIVE],
    "monitor_drives": [DRIVE],
    "pwms": [{"path": PWM1, "start": 80, "stop": 60}],
    "interval_s": 1,
    "drive_temp_min": 35,
    "drive_temp_max": 50,
    "notify_url": "http://192.0.2.1/x",
}

# The core with these trees, faster loops, and a list of what its event loop opens from the end of the start to when the
# fans have been given back. SIGUSR1 makes it stand still; while the file "fails" is there, the history cannot be written.
CORE = """
import asyncio, functools, json, signal, sqlite3, stat, sys, threading, time
from pathlib import Path
from hddfancontrol_webui import __main__ as core, answers, hardware, history, monitor, supervisor, watchdog

base, opened, watching, over, taken = Path(sys.argv.pop(1)), [], False, False, []
loop_thread, fine = threading.get_ident(), (f"{base}/sys", f"{base}/dev", "/proc/")

def hook(event, args):
    if watching and threading.get_ident() == loop_thread:
        if event in ("open", "os.listdir", "os.scandir", "subprocess.Popen", "import", "sqlite3.connect"):
            if not str(args[0]).startswith(fine):
                opened.append(f"{event} {args[0]}")

async def startup(*args, **more):
    global watching
    await start(*args, **more)
    asyncio.get_running_loop().add_signal_handler(signal.SIGUSR1, time.sleep, 1.5)
    watching = not over  # told to stop at once, it may still be starting

async def release(self):
    global watching, over
    await give_back(self)
    watching, over = False, True

def look(self):
    if (base / "fails").exists():
        self._written_at = -1e9  # it is to be written at this look
    return record_once(self)

def flush(self):
    if (base / "fails").exists():
        raise sqlite3.OperationalError("made up")
    return write(self)

def record(self, ts, values):
    taken.append(ts)
    return keep(self, ts, values)

start, give_back = core.startup, supervisor.Supervisor.release_fans
core.startup, supervisor.Supervisor.release_fans = startup, release
record_once, write, keep = monitor.Monitor.record_once, history.History.flush, history.History.record
monitor.Monitor.record_once, history.History.flush, history.History.record = look, flush, record
core.Hardware = functools.partial(hardware.Hardware, base / "dev", base / "sys")
core.PwmWriter = functools.partial(core.PwmWriter, base / "sys")
hardware._IS_DRIVE_NODE = stat.S_ISREG
core.Supervisor = functools.partial(supervisor.Supervisor, place_period=0.2)
monitor.RECORD_PERIOD = monitor.SMART_CHECK_PERIOD = monitor.LATE_SECONDS = 0.2
core.CONFIG_RETRY_S = supervisor.RESTART_DELAY_MIN = 0.2
if (base / "no_memory").exists():
    core.memory_dir = lambda prefix: None
core.TEMP_LOG_ROOM = 1000  # some lines: the log is emptied all the time
watchdog.BEAT_S, watchdog.PATIENCE_S = 0.1, 0.5
answers.LOOK_S = answers.AGAIN_S = 0.1
sys.addaudithook(hook)
core.main()
(base / "opened.json").write_text(json.dumps(opened))
(base / "taken.json").write_text(json.dumps(max(taken, default=0)))
"""

HDDFANCONTROL = """
import json
if "pwm-test" in sys.argv:
    print("INFO start/stop thresholds: 120/60", flush=True)
    time.sleep(60)
dead = os.path.join(os.path.dirname(__file__), "..", "dead")
if os.path.exists(dead) and open(dead).read() in sys.argv:
    sys.exit("Error: Failed to setup drives")
while True:
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    with open(os.path.join(os.path.dirname(__file__), "..", "temp")) as temp, open(sys.argv[sys.argv.index("--temp-log") + 1], "a") as log:
        log.write(json.dumps({"time_utc": now, "measures": [{"device": "sda ST", "temp_celcius": float(temp.read())}]}) + "\\n")
    time.sleep(0.5)
"""

SMARTCTL = """
import json
print(json.dumps({"model_name": "ST", "smart_status": {"passed": False}, "temperature": {"current": 36}}))
"""


@pytest.fixture
def short_path() -> Iterator[Path]:
    """A folder for the socket of the core: its path may have 107 characters, and that of tmp_path has nearly as many."""
    with tempfile.TemporaryDirectory(prefix="core-") as folder:
        yield Path(folder)


async def until(what: Callable[[], Any], seconds: float = 20.0) -> Any:
    """Wait for something to be true; return it."""
    end = time.monotonic() + seconds
    while not (found := what()):
        assert time.monotonic() < end, "it never came"
        await asyncio.sleep(0.02)
    return found


def speed(fan: Path) -> int:
    """The value of a fan, 0 at the instant when the core writes it: a file of these trees is empty then, never in /sys."""
    return int(fan.read_text() or 0)


async def page_answers(port: int) -> bool:
    """Whether the gateway answers on its port, for itself and for the core behind it."""
    try:
        async with aiohttp.ClientSession() as session, session.get(f"http://127.0.0.1:{port}/healthz") as answer:
            return answer.status == 200
    except aiohttp.ClientError:
        return False


def still_running(folder: Path) -> list[str]:
    """The command lines of the programs of make_script that run."""
    found = []
    for process in Path("/proc").glob("[0-9]*/cmdline"):
        with contextlib.suppress(OSError):  # it has ended meanwhile
            found.append(process.read_text(errors="replace").replace("\0", " "))
    return [line for line in found if f"{folder}/bin/" in line]


def temperature_log(folder: Path) -> Path | None:
    """The file that the hddfancontrol of make_script was told to write, once it has."""
    for line in still_running(folder):
        if " --temp-log " in line:
            path = Path(line.split(" --temp-log ")[1].split(" ")[0])
            return path if path.exists() else None
    return None


# Asks the core for something and expects this status, as the gateway does: ask(method, url, body, status).
Ask = Callable[..., Awaitable[Any]]


@contextlib.asynccontextmanager
async def running_core(
    tmp_path: Path,
    make_script: ScriptMaker,
    short_path: Path,
    stop: signal.Signals = signal.SIGTERM,
    nohup: bool = False,
    **variables: str,
) -> AsyncIterator[tuple[Ask, Path, Any]]:
    """Run the core with its /config in tmp_path: how to ask it for something, its log, and its process.

    At the end it is stopped with a signal. The event loop must have opened
    no file, every fan is as its chip had it, nothing that it started still
    runs, no other user can read what is in /config, and the history has the
    last samples too, which waited to be written.
    """
    # Bound until the end, without listening: the gateway can have the port, and nobody else is given it, as the same
    # tests in another process, whose page would answer here once this one is gone.
    holder = socket.socket()
    holder.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    holder.bind(("127.0.0.1", 0))
    port = holder.getsockname()[1]
    environment = {
        "PATH": os.environ["PATH"],
        "PYTHONPATH": str(REPO),
        "PYTHONIOENCODING": "latin-1",  # as on a system whose language is not UTF-8: the log is, all the same
        "CONFIG_DIR": str(tmp_path / "config"),
        "TMPDIR": str(short_path),
        "WEBUI_PORT": str(port),
        "WEBUI_USERNAME": "dev",
        "WEBUI_PASSWORD": "devpass123",
        "ENABLE_TLS": "false",
        "CHECK_UPDATES": "false",
        "LOAD_SENSOR_MODULES": "true",
        "HDDFANCONTROL_BIN": make_script("hddfancontrol", HDDFANCONTROL),
        "HDIDLE_BIN": make_script("hd-idle", "time.sleep(60)"),
        "SMARTCTL_BIN": make_script("smartctl", SMARTCTL),
        "SENSORS_DETECT_BIN": make_script("sensors-detect", "print('nothing')"),
        "MODPROBE_BIN": make_script("modprobe", "sys.exit(1)"),
        **variables,
    }
    # The chip has its fan still: whatever speed is seen from here on is of this run, and not of the files or of a run before.
    (tmp_path / "sys/class/hwmon/hwmon2/pwm1").write_text("0\n")
    log = tmp_path / "log"
    with log.open("w") as out:
        core = subprocess.Popen(  # noqa: ASYNC220  # it starts at once
            ["sh", "-c", 'trap "" HUP; exec "$@"' if nohup else 'exec "$@"', "sh", sys.executable, "-c", CORE, str(tmp_path)],
            env=environment,
            stdout=out,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
    try:
        path = await until(lambda: next(short_path.glob("*/core.sock"), None) or core.poll() is not None)
        assert isinstance(path, Path), log.read_text()
        await until(lambda: stat.S_IMODE(path.stat().st_mode) == 0o600)  # nobody else can ask the core for anything
        async with aiohttp.ClientSession(connector=aiohttp.UnixConnector(str(path))) as session:

            async def ask(method: str, url: str, body: Any = None, status: int = 200) -> Any:
                async with session.request(method, f"http://core/api/{url}", json=body) as answer:
                    text = await answer.text()
                    assert answer.status // 100 == status // 100, (method, url, answer.status, text)
                    return json.loads(text) if "json" in answer.content_type else text

            yield ask, log, core
        end = time.monotonic() + 20
        while not await page_answers(port):
            assert time.monotonic() < end, log.read_text()
            await asyncio.sleep(0.05)
        core.send_signal(stop)
        assert await asyncio.to_thread(core.wait, 20) == 0, log.read_text()
        assert not await page_answers(port) and still_running(tmp_path) == []
        await until(lambda: not list(short_path.iterdir()), 1)  # nothing is left of its temporary folders
    finally:
        with contextlib.suppress(ProcessLookupError):  # it has ended, and all that it started
            os.killpg(core.pid, signal.SIGKILL)
        core.wait()
        holder.close()
    assert (tmp_path / "sys/class/hwmon/hwmon2/pwm1_enable").read_text() == "5\n"  # the mode of its chip
    assert json.loads((tmp_path / "opened.json").read_text()) == [], log.read_text()
    assert [path for path in (tmp_path / "config").rglob("*") if path.stat().st_mode & 0o077] == []
    taken = json.loads((tmp_path / "taken.json").read_text())  # 0 when it was told to stop before its first look
    with contextlib.closing(sqlite3.connect(tmp_path / "config/history.db")) as history:  # one look may end after the stop
        assert taken == 0 or history.execute("SELECT MAX(ts) FROM samples").fetchone()[0] >= taken - 1


@pytest.mark.skipif(os.geteuid() == 0, reason="as root the gateway needs the user of the image")
async def test_the_event_loop_opens_no_file(
    tmp_path: Path, fake_sys: Path, fake_dev: Path, make_script: ScriptMaker, short_path: Path
) -> None:
    """Every request of the page, a failing drive, a database that fails, a loop that stands still, and the stop."""
    (tmp_path / "temp").write_text("36")
    fan = fake_sys / "class/hwmon/hwmon2/pwm1"
    async with running_core(tmp_path, make_script, short_path) as (ask, log, core):
        await ask("PUT", "settings", SETTINGS | {"selftest_short": "* * * * *", "notify_summary": "* * * * *"})
        await until(lambda: 0 < speed(fan) < 255)
        for url in ("status", "hardware", "history?hours=1", "history.csv", "smart", f"smart/history?device={DRIVE}", "logs"):
            await ask("GET", url)
        for url in ("drives/archived", "labels", "bays", "settings", "support", "cron?expr=0+3+*+*+*"):
            await ask("GET", url)
        await ask("POST", "backup", await ask("GET", "backup"))
        await ask("PUT", "labels", {"key": PWM1, "label": "Front"})
        await ask("PUT", "bays", {"rows": 1, "cols": 1, "slots": [DRIVE]})
        await ask("POST", "smart")
        await until(lambda: "ALERT: " in log.read_text())
        await ask("PUT", "alerts/ack", {"key": f"smart:{DRIVE}", "acknowledged": True})
        (tmp_path / "fails").touch()
        await until(lambda: "sqlite3.OperationalError: made up" in log.read_text())  # with its traceback
        (tmp_path / "fails").unlink()
        await ask("PUT", "manual", {"enabled": True})
        await ask("PUT", "manual/pwm", {"path": PWM1, "value": 100})
        await ask("PUT", "manual", {"enabled": False})
        await ask("POST", "pwm-test", {"paths": [PWM1]})
        await until(lambda: "start/stop thresholds" in log.read_text())
        await ask("DELETE", "pwm-test")
        await ask("POST", "restart")
        await until(lambda: 0 < speed(fan) < 255)
        core.send_signal(signal.SIGUSR1)
        await until(lambda: speed(fan) == 255)
        await until(lambda: "The web UI goes on" in log.read_text() and 0 < speed(fan) < 255)


@pytest.mark.skipif(os.geteuid() == 0, reason="as root the gateway needs the user of the image")
async def test_the_fans_are_given_back_when_the_terminal_is_closed(
    tmp_path: Path, fake_sys: Path, fake_dev: Path, make_script: ScriptMaker, short_path: Path
) -> None:
    """SIGHUP and SIGQUIT ended the core at once: its fans stayed at their last speed for good. With nohup it goes on."""
    (tmp_path / "temp").write_text("36")
    (tmp_path / "config").mkdir()
    (tmp_path / "config/settings.json").write_text(json.dumps(SETTINGS))
    fan = fake_sys / "class/hwmon/hwmon2/pwm1"
    async with running_core(tmp_path, make_script, short_path, signal.SIGHUP):
        await until(lambda: 0 < speed(fan) < 255)
    async with running_core(tmp_path, make_script, short_path, signal.SIGQUIT, nohup=True) as (_ask, _log, core):
        await until(lambda: 0 < speed(fan) < 255)
        core.send_signal(signal.SIGHUP)
        await asyncio.sleep(0.5)
        assert core.poll() is None and 0 < speed(fan) < 255


@pytest.mark.skipif(os.geteuid() == 0, reason="root writes in a folder whatever its mode")
@pytest.mark.parametrize("in_memory", [True, False])
async def test_it_starts_whatever_config_is_like(
    tmp_path: Path, fake_sys: Path, fake_dev: Path, make_script: ScriptMaker, short_path: Path, in_memory: bool
) -> None:
    """With a /config that cannot be written the page says what is missing, and all goes on by itself when it can be.

    The fans follow the drives all the same. They only run at full speed
    where there is no place in memory for the temperature log. A full disk,
    or a file system that is read only, does the same at the start of a NAS.
    The core ended there, again and again, and what it could not write was
    taken for corrupt.
    """
    code = "config_unsaved" if in_memory else "config_not_writable"
    if not in_memory:
        (tmp_path / "no_memory").touch()
    config = tmp_path / "config"
    config.mkdir()
    (config / "settings.json").write_text(json.dumps(SETTINGS))
    (config / "settings.json").chmod(0o644)  # as an older version left it
    before = History(config / "history.db")
    before.record(int(time.time()) - 1800, [("rpm", PWM1, 777.0)])
    before.close()
    (tmp_path / "temp").write_text("36")
    fan = fake_sys / "class/hwmon/hwmon2/pwm1"
    config.chmod(0o500)
    try:
        async with running_core(tmp_path, make_script, short_path) as (ask, log, _core):
            # At full speed, but with the log in memory only until the first sample: gone before a busy machine has looked.
            await until(lambda: fan.with_name("pwm1_enable").read_text() == "1\n" and (in_memory or speed(fan) == 255))
            await until(lambda: "ERROR: recording failed" in log.read_text())
            status = await ask("GET", "status")
            assert status["mode"] == "running" and code in [check["code"] for check in status["checks"]]
            assert (await ask("GET", "history?hours=1", status=503))["error"] == "history_unavailable"
            assert any(
                "ERROR: Cannot read history.db (HFC-605): " in line["text"] for line in (await ask("GET", "logs"))["lines"]
            )
            if in_memory:
                await until(lambda: 0 < speed(fan) < 255)
            else:
                await until(lambda: speed(fan) == 255, 1)  # still
            config.chmod(0o700)
            await until(lambda: 0 < speed(fan) < 255)  # hddfancontrol measures: the fans follow the drives
            await until(lambda: "recording works again" in log.read_text())
            points = {s["name"]: s["points"] for s in (await ask("GET", "history?hours=1"))["series"] if s["kind"] == "rpm"}
            assert points[PWM1][0][1] == 777.0 and len(points[PWM1]) > 1  # the history of the runs before goes on
            await until(lambda: "/config can be written again" in log.read_text())
            assert code not in [check["code"] for check in (await ask("GET", "status"))["checks"]]
    finally:
        config.chmod(0o700)
    assert not [path.name for path in config.iterdir() if "corrupt" in path.name]
    assert (config / "templog").exists() is not in_memory


@pytest.mark.skipif(os.geteuid() == 0, reason="as root the gateway needs the user of the image")
async def test_the_page_says_what_is_wrong_with_the_settings(
    tmp_path: Path, fake_sys: Path, fake_dev: Path, make_script: ScriptMaker, short_path: Path
) -> None:
    """It sends to its Logs tab, where the reason must be: what the modules log is not only for docker logs."""
    (tmp_path / "config").mkdir()
    (tmp_path / "config/settings.json").write_text(json.dumps(SETTINGS | {"interval_s": "soon"}))
    async with running_core(tmp_path, make_script, short_path) as (ask, log, _core):
        assert (await ask("GET", "status"))["settings_error"][0]["field"] == "interval_s"
        said = [line["text"] for line in (await ask("GET", "logs"))["lines"] if line["source"] == "webui"]
        text = f"Invalid values in {tmp_path}/config/settings.json, using the environment (HFC-601): interval_s: "
        assert [line for line in said if line.startswith(f"ERROR: {text}")]
        assert log.read_text().count(text) == 1  # and docker logs has it once


@pytest.mark.skipif(os.geteuid() == 0, reason="as root the gateway needs the user of the image")
async def test_the_fans_go_on_without_a_dead_drive(
    tmp_path: Path, fake_sys: Path, fake_dev: Path, make_script: ScriptMaker, short_path: Path
) -> None:
    """With LEAVE_OUT_DEAD_DRIVES. By default one that does not answer means full speed, for as long as it is so."""
    (tmp_path / "temp").write_text("36")
    (tmp_path / "config").mkdir()
    (tmp_path / "config/settings.json").write_text(json.dumps(SETTINGS | {"drives": [DRIVE, "/dev/nvme0n1"]}))
    (tmp_path / "dead").write_text("/dev/nvme0n1")
    fan = fake_sys / "class/hwmon/hwmon2/pwm1"
    async with running_core(tmp_path, make_script, short_path, LEAVE_OUT_DEAD_DRIVES='"true"') as (
        ask,
        log,
        _core,
    ):  # quoted, as in a list
        await until(lambda: "It is left out: the fans go on with the other drives" in log.read_text())  # the alert
        assert (await ask("GET", "status"))["missing_drives"] == ["/dev/nvme0n1"]
        await until(lambda: 0 < speed(fan) < 255)
    async with running_core(tmp_path, make_script, short_path) as (ask, log, _core):
        await until(lambda: log.read_text().count("Exited with code 1") >= 5)
        assert speed(fan) == 255 and (await ask("GET", "status"))["missing_drives"] == []


@pytest.mark.skipif(os.geteuid() == 0, reason="as root the gateway needs the user of the image")
async def test_the_temperature_log_leaves_config(
    tmp_path: Path, fake_sys: Path, fake_dev: Path, make_script: ScriptMaker, short_path: Path
) -> None:
    """It is in memory, where root alone can read it, and never gets large; what an older release left in /config goes."""
    (tmp_path / "temp").write_text("36")
    (tmp_path / "config/templog").mkdir(parents=True)
    for name in ("temps.jsonl", "temps_00000001.jsonl.gz"):
        (tmp_path / "config/templog" / name).write_text("old")
    (tmp_path / "config/settings.json").write_text(json.dumps(SETTINGS))
    fan = fake_sys / "class/hwmon/hwmon2/pwm1"
    async with running_core(tmp_path, make_script, short_path) as (_ask, log, _core):
        temps = await until(lambda: temperature_log(tmp_path))  # not in short_path where /tmp is on a disk, as on GitHub
        assert _in_memory(str(temps.parent)) and stat.S_IMODE(temps.parent.stat().st_mode) == 0o700
        await until(lambda: "Deleted 2 temperature logs in " in log.read_text())
        sizes = []
        for _ in range(60):
            sizes.append(temps.stat().st_size)
            await asyncio.sleep(0.1)
        assert max(sizes) < 1500 and any(after < before for before, after in zip(sizes, sizes[1:], strict=False))
        assert 0 < speed(fan) < 255 and fan.with_name("pwm1_enable").read_text() == "1\n"
    assert not (tmp_path / "config/templog").exists() and not temps.parent.exists()
