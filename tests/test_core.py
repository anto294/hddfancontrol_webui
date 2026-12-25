"""The whole program, as __main__ runs it, on fake /sys and /dev trees: from its start to SIGTERM.

Its event loop controls the fans, and stands still while it opens a file or
starts a program whose disk does not answer (docs/decisions.md). So once the
web UI works it may do neither, whatever happens: threads do.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import aiohttp
import pytest
from conftest import ScriptMaker

DRIVE = "/dev/disk/by-id/ata-ST4000VN006-3CW104_ZW627CWW"
PWM1 = "/sys/class/hwmon/hwmon2/pwm1"
REPO = Path(__file__).parent.parent

# The core with these trees, faster loops, and a list of what its event loop opens from the end of the start to when the
# fans have been given back. SIGUSR1 makes it stand still; while the file "fails" is there, no sample can be recorded.
CORE = """
import asyncio, functools, json, signal, sqlite3, stat, sys, threading, time
from pathlib import Path
from hddfancontrol_webui import __main__ as core, hardware, history, monitor, supervisor, watchdog

base, opened, watching = Path(sys.argv[1]), [], False
loop_thread, fine = threading.get_ident(), (f"{base}/sys", f"{base}/dev", "/proc/")

def hook(event, args):
    if watching and threading.get_ident() == loop_thread:
        if event in ("open", "os.listdir", "os.scandir", "subprocess.Popen", "import", "sqlite3.connect"):
            if not str(args[0]).startswith(fine):
                opened.append(f"{event} {args[0]}")

async def startup(*args):
    global watching
    await start(*args)
    asyncio.get_running_loop().add_signal_handler(signal.SIGUSR1, time.sleep, 1.5)
    watching = True

async def release(self):
    global watching
    await give_back(self)
    watching = False

def record(self, ts, values):
    if (base / "fails").exists():
        raise sqlite3.OperationalError("made up")
    return keep(self, ts, values)

start, give_back, keep = core.startup, supervisor.Supervisor.release_fans, history.History.record
core.startup, supervisor.Supervisor.release_fans, history.History.record = startup, release, record
core.Hardware = functools.partial(hardware.Hardware, base / "dev", base / "sys")
core.PwmWriter = functools.partial(core.PwmWriter, base / "sys")
hardware._IS_DRIVE_NODE = stat.S_ISREG
monitor.RECORD_PERIOD = monitor.SMART_CHECK_PERIOD = 0.2
watchdog.BEAT_S, watchdog.PATIENCE_S = 0.1, 0.5
sys.addaudithook(hook)
core.main()
(base / "opened.json").write_text(json.dumps(opened))
"""

HDDFANCONTROL = """
import json
if "pwm-test" in sys.argv:
    print("INFO start/stop thresholds: 120/60", flush=True)
    time.sleep(60)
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


@pytest.mark.skipif(os.geteuid() == 0, reason="as root the gateway needs the user of the image")
async def test_the_event_loop_opens_no_file(
    tmp_path: Path, fake_sys: Path, fake_dev: Path, make_script: ScriptMaker, short_path: Path
) -> None:
    """Every request of the page, a failing drive, a database that fails, a loop that stands still, and the stop."""
    (tmp_path / "temp").write_text("36")
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    environment = {
        "PATH": os.environ["PATH"],
        "PYTHONPATH": str(REPO),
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
    }
    log = tmp_path / "log"
    with log.open("w") as out:
        core = subprocess.Popen(  # noqa: ASYNC220  # it starts at once
            [sys.executable, "-c", CORE, str(tmp_path)],
            env=environment,
            stdout=out,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
    fan = fake_sys / "class/hwmon/hwmon2/pwm1"
    try:
        path = await until(lambda: next(short_path.glob("*/core.sock"), None))
        async with aiohttp.ClientSession(connector=aiohttp.UnixConnector(str(path))) as session:

            async def ask(method: str, url: str, body: Any = None) -> Any:
                async with session.request(method, f"http://core/api/{url}", json=body) as answer:
                    text = await answer.text()
                    assert answer.status < 300, (method, url, answer.status, text)
                    return json.loads(text) if "json" in answer.content_type else text

            settings = {"drives": [DRIVE], "monitor_drives": [DRIVE], "pwms": [{"path": PWM1, "start": 80, "stop": 60}]}
            settings |= {"interval_s": 1, "drive_temp_min": 35, "drive_temp_max": 50, "notify_url": "http://192.0.2.1/x"}
            settings |= {"selftest_short": "* * * * *", "notify_summary": "* * * * *"}
            await ask("PUT", "settings", settings)
            await until(lambda: 0 < int(fan.read_text()) < 255)
            for url in (
                "status",
                "hardware",
                "history?hours=1",
                "history.csv",
                "smart",
                f"smart/history?device={DRIVE}",
                "logs",
            ):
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
            await until(lambda: 0 < int(fan.read_text() or 0) < 255)
            core.send_signal(signal.SIGUSR1)
            await until(lambda: fan.read_text() == "255\n")
            await until(lambda: "The web UI goes on" in log.read_text() and 0 < int(fan.read_text() or 0) < 255)
        core.send_signal(signal.SIGTERM)
        assert await asyncio.to_thread(core.wait, 20) == 0, log.read_text()
    finally:
        with contextlib.suppress(ProcessLookupError):  # it has ended, and all that it started
            os.killpg(core.pid, signal.SIGKILL)
        core.wait()
    assert fan.with_name("pwm1_enable").read_text() == "5\n"  # the mode of its chip
    assert json.loads((tmp_path / "opened.json").read_text()) == [], log.read_text()
