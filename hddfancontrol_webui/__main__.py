"""Start the web UI and the daemons: ``python -m hddfancontrol_webui``.

This is the core, run as root: fan control, the daemons, the monitor and
the API on a Unix socket. It starts the gateway (gateway.py) as WEBUI_USER,
which holds the port and the login and passes the requests it lets through
to that socket (privsep.py).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import shutil
import signal
import sqlite3
import sys
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Any

from aiohttp import web

from .aio import cancel_and_wait, in_daemon_thread
from .alerts import Alerts
from .bays import Bays
from .bmc import IPMITOOL_BIN, Bmc
from .checks import CONFIG_NOT_WRITABLE, CONFIG_UNSAVED, Problem, config_problem, message, run_checks
from .const import (
    BMC_PWM,
    DEFAULT_CONFIG_DIR,
    HDDFANCONTROL_BIN,
    HDIDLE_BIN,
    HISTORY_DB,
    MODPROBE_BIN,
    PWM_STATE_FILE,
    QUOTED_VARIABLES,
    SENSORS_DETECT_BIN,
    SMARTCTL_BIN,
    SOURCE_ALERTS,
    SOURCE_BMC,
    SOURCE_FAN_CONTROL,
    SOURCE_GATEWAY,
    SOURCE_SENSORS,
    SOURCE_TEMPS,
    SOURCE_WEBUI,
    TEMP_LOG_DIR,
    TEMP_LOG_FILE,
    TEMP_LOG_ROOM,
    VERSION,
    env_flag,
    unquoted,
)
from .echo import LogHandler, write_utf8
from .fancontrol import FanController, PwmWriter
from .hardware import Hardware
from .history import History
from .labels import Labels
from .monitor import Monitor
from .privsep import (
    SOCKET_FILE,
    WebUser,
    gateway_command,
    gateway_env,
    given_tls,
    prepare_web_dir,
    secure_socket,
    socket_dir,
    tighten_config,
    web_user,
)
from .sensors import SensorReport, scan_sensor_modules
from .settings import SettingsStore
from .smart import read_smart, start_selftest
from .storage import memory_dir
from .supervisor import Daemon, LogBuffer, Supervisor
from .templog import TempLog, forget_logs
from .updates import UpdateCheck
from .watchdog import Watchdog
from .web import STATE, create_app

# Where the package is imported from (root's): the gateway imports it from there only.
PACKAGE_ROOT = Path(__file__).resolve().parent.parent
# A failed start of fan control is tried again after this long, doubling up to the maximum.
START_RETRY_S = 5.0
START_RETRY_MAX_S = 60.0
# What stops the core, which gives the fans back first. SIGHUP comes when the terminal that it runs in is closed, SIGQUIT
# with Ctrl+\ there: left alone they end a program at once, and the fans stay at their last speed with nobody to change it.
STOP_SIGNALS = (signal.SIGTERM, signal.SIGINT, signal.SIGHUP, signal.SIGQUIT)
# How often /config is tried after the start, and while it cannot be written.
CONFIG_CHECK_S = 600.0
CONFIG_RETRY_S = 60.0
USAGE = """usage: hddfancontrol-webui [--help | --version]

Controls the fans and serves the web UI until it is stopped. It has no other options: the settings are
made in the page, or are environment variables (the README lists them).

Where it runs already, as a service or in a container, do not start it by hand: the two would drive
the same fans."""


# ---------------------------
#   Core
# ---------------------------
@dataclass
class Core:
    """What main() runs: the core API, where it listens, and the gateway in front of it."""

    app: web.Application
    # None when WEBUI_USER cannot be used: no gateway, the core only drives the fans.
    socket_path: Path | None
    user: WebUser | None
    gateway: Daemon | None
    supervisor: Supervisor
    # Folders of this run alone, deleted at its end: of the socket, of the temperature log when it is in memory, and of the
    # gateway when it cannot have one in /config.
    temporary: tuple[Path, ...] = ()
    # EXPERIMENTAL: the BMC of a server (iDRAC, iLO), None when BMC=false.
    bmc: Bmc | None = None


# ---------------------------
#   build
# ---------------------------
def build(logs: LogBuffer) -> Core:
    """Build the core and its gateway from the environment. What they say goes to logs, for the page."""
    config_dir = Path(os.environ.get("CONFIG_DIR", str(DEFAULT_CONFIG_DIR)))
    if config_dir.is_dir():
        tighten_config(config_dir, logging.getLogger(__name__))
    load_modules = env_flag(os.environ, "LOAD_SENSOR_MODULES", True)

    # hddfancontrol writes its log all the time, and only the last line is read: in memory, where there is a place for it.
    log_on_disk = config_dir / TEMP_LOG_DIR / TEMP_LOG_FILE
    memory = memory_dir("hddfancontrol-temps-")
    temp_log = TempLog(log_on_disk) if memory is None else TempLog(memory / TEMP_LOG_FILE, TEMP_LOG_ROOM)
    # EXPERIMENTAL: the BMC of the host, through /dev/ipmi0; BMC=false leaves it alone.
    bmc = (
        Bmc(os.environ.get("IPMITOOL_BIN", IPMITOOL_BIN), log=lambda text: logs.add(SOURCE_BMC, text), config_dir=config_dir)
        if env_flag(os.environ, "BMC", True)
        else None
    )
    hardware = Hardware(bmc=bmc.hwmon if bmc is not None else None)
    fans = FanController(
        PwmWriter(state_file=config_dir / PWM_STATE_FILE, bmc=bmc),
        temp_log.latest,
        lambda text: logs.add(SOURCE_FAN_CONTROL, text),
        hardware.kernel_names,
    )
    # The programs are looked up in PATH unless a variable names them: a
    # bare metal installation keeps its own hddfancontrol in its own folder.
    env = os.environ
    labels = Labels(config_dir)
    supervisor = Supervisor(
        SettingsStore(config_dir),
        logs,
        temp_log.path,
        fans,
        hddfancontrol=env.get("HDDFANCONTROL_BIN", HDDFANCONTROL_BIN),
        hdidle=env.get("HDIDLE_BIN", HDIDLE_BIN),
        read_only=hardware.read_only(),
        hardware=hardware,
        on_pwm_moved=labels.move,
        fence_samples=temp_log.fence,
        leave_out=env_flag(env, "LEAVE_OUT_DEAD_DRIVES"),
    )
    if bmc is not None:
        # The CPU curve of a Dell follows the processors of the host; the
        # fans go back to the iDRAC while fan control has given them back.
        bmc.host_cpu_temp = hardware.cpu_temp
        bmc.in_group = lambda: any(pwm.path == BMC_PWM for pwm in supervisor.settings.pwms)
    history = History(config_dir / HISTORY_DB)
    smartctl = env.get("SMARTCTL_BIN", SMARTCTL_BIN)
    programs = {
        "hddfancontrol": env.get("HDDFANCONTROL_BIN", HDDFANCONTROL_BIN),
        "hd-idle": env.get("HDIDLE_BIN", HDIDLE_BIN),
        "smartctl": smartctl,
        "sensors-detect": env.get("SENSORS_DETECT_BIN", SENSORS_DETECT_BIN),
        "modprobe": env.get("MODPROBE_BIN", MODPROBE_BIN),
    }

    async def smart_reader(device: str) -> dict[str, Any]:
        return await read_smart(device, smartctl)

    async def selftest(device: str, kind: str) -> dict[str, Any]:
        return await start_selftest(device, kind, smartctl)

    alerts = Alerts(lambda: supervisor.settings, lambda text: logs.add(SOURCE_ALERTS, text), store=history)
    monitor = Monitor(
        history,
        temp_log,
        hardware,
        lambda: supervisor.settings,
        smart_reader,
        lambda text: logs.add(SOURCE_TEMPS, text),
        alerts=alerts,
        status=supervisor.status,
        labels=labels.all,
        selftest=selftest,
        settings_ok=lambda: supervisor.store.error is None,
        sensors=lambda: len(supervisor.sensors),
        keep_awake=supervisor.keep_awake,
    )

    async def scan() -> SensorReport:
        return await scan_sensor_modules(
            lambda text: logs.add(SOURCE_SENSORS, text),
            env.get("SENSORS_DETECT_BIN", SENSORS_DETECT_BIN),
            env.get("MODPROBE_BIN", MODPROBE_BIN),
        )

    log = logging.getLogger(__name__)
    user = web_user(env.get("WEBUI_USER"), log)
    socket_path: Path | None = None
    gateway: Daemon | None = None
    temporary = [] if memory is None else [memory]
    web_dir = prepare_web_dir(config_dir, user, log) if user is not None else None
    if web_dir is not None and config_dir not in web_dir.parents:
        temporary.append(web_dir)
    if web_dir is None:
        user = None  # no gateway: /config could not be closed to it, or no usable WEBUI_USER
    if user is not None and web_dir is not None:
        try:
            socket_path = socket_dir(user) / SOCKET_FILE
            temporary.append(socket_path.parent)
        except OSError as err:
            log.error(
                "Cannot make the folder of the core's socket: %s: no web UI, the core alone controls the fans (HFC-903)", err
            )
            user = None
    if user is not None and web_dir is not None and socket_path is not None:
        cert, key = given_tls(config_dir, user, env.get("TLS_CERT", "").strip(), env.get("TLS_KEY", "").strip(), log)
        gateway = Daemon(
            SOURCE_GATEWAY,
            sys.executable,
            logs,
            user=(user.uid, user.gid) if user.uid is not None and user.gid is not None else None,
            env=gateway_env(dict(env), socket_path, web_dir, cert, key),
        )
    peers = user.peers if user is not None else frozenset({0})
    app = create_app(
        supervisor,
        hardware,
        temp_log,
        history,
        monitor,
        labels,
        scan,
        Bays(config_dir),
        peers=peers,
        load_modules=load_modules,
        bmc=bmc,
    )

    async def lifecycle(app: web.Application) -> AsyncIterator[None]:
        """Scan the sensors, then start everything; stop it all when the server stops."""
        if user is None:
            logs.add(
                SOURCE_WEBUI,
                f"ERROR: hddfancontrol-webui {VERSION}: the gateway cannot run (the lines above say why), "
                "so no web UI; the fans are controlled (HFC-903)",
            )
        else:
            logs.add(SOURCE_WEBUI, f"hddfancontrol-webui {VERSION}: core started, the gateway runs as {user.name}")

        def checks() -> list[Problem]:
            # What the container or the host lacks, said once with what to do; it only reports.
            return run_checks(
                lambda text: logs.add(SOURCE_WEBUI, text),
                config_dir,
                hardware,
                supervisor.settings,
                programs,
                load_modules,
                env.get("TZ", ""),
                user,
                holds_temps=memory is None,
            )

        def tidy() -> None:
            # The logs that releases up to 0.18.0 kept in /config, and nobody reads any more.
            try:
                if dropped := forget_logs(log_on_disk):
                    logs.add(
                        SOURCE_WEBUI, f"Deleted {dropped} temperature logs in {log_on_disk.parent}: they are in memory now"
                    )
            except OSError as err:  # they only take room
                logs.add(SOURCE_WEBUI, f"Cannot delete the old temperature logs in {log_on_disk.parent} (HFC-607): {err}")

        async def start_all() -> None:
            # The BMC first: a Dell gets its fans back before anything may take them.
            if bmc is not None:
                try:
                    await bmc.start()
                except Exception as err:  # any failure: report it and go on without it
                    logs.add(SOURCE_BMC, f"ERROR: the BMC cannot be used (HFC-247): {err!r}")
            await startup(
                app[STATE],
                checks,
                scan if load_modules else None,
                supervisor.start,
                monitor.start,
                logs.add,
                check_config=lambda: config_problem(config_dir, holds_temps=memory is None),
                tidy=None if memory is None else tidy,
            )

        task = asyncio.create_task(start_all(), name="startup")
        updates: UpdateCheck | None = app[STATE].get("updates")
        update_task = asyncio.create_task(updates.run(), name="updates") if updates is not None else None

        def full_speed() -> None:
            fans.writer.full_speed_at_once()
            if bmc is not None:
                bmc.give_back_at_once()

        watchdog = Watchdog(full_speed, lambda text: logs.add(SOURCE_FAN_CONTROL, text))
        watchdog_task = asyncio.create_task(watchdog.run(), name="watchdog")
        yield
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        if (checks_task := app[STATE].get("checks_task")) is not None:
            await cancel_and_wait(checks_task)
        if update_task is not None:
            await cancel_and_wait(update_task)
        await monitor.stop()
        await alerts.stop()
        await supervisor.stop()
        await cancel_and_wait(watchdog_task)
        with contextlib.suppress(sqlite3.Error):  # its disk may not answer: SQLite takes up again where it was
            history.close()

    app.cleanup_ctx.append(lifecycle)
    if env_flag(env, "CHECK_UPDATES", True):
        app[STATE]["updates"] = UpdateCheck(VERSION, lambda text: logs.add(SOURCE_WEBUI, text))
    return Core(app, socket_path, user, gateway, supervisor, tuple(temporary), bmc)


# ---------------------------
#   watch_config
# ---------------------------
async def watch_config(state: dict[str, Any], check: Callable[[], Problem | None], log: Callable[[str, str], None]) -> None:
    """Try /config again from time to time, and keep what the page says of it in state["checks"]. Runs until cancelled.

    Its disk may fill up at any time, and have room again without a restart:
    the page says what is not saved. Where the temperature log is there too,
    hddfancontrol cannot write it, and the fans go to full speed. In a
    daemon thread for each try, like the checks of the start: a disk may
    not answer.
    """
    codes = (CONFIG_NOT_WRITABLE, CONFIG_UNSAVED)
    while True:
        known = next((problem for problem in state["checks"] if problem["code"] in codes), None)
        await asyncio.sleep(CONFIG_CHECK_S if known is None else CONFIG_RETRY_S)
        try:
            problem = await in_daemon_thread(check, name="config-check")
        except RuntimeError:  # no thread to be had now (a container at its limit of processes): the next time
            continue
        if problem == known:
            continue
        others = [other for other in state["checks"] if other["code"] not in codes]
        state["checks"] = others if problem is None else [problem, *others]
        if problem is not None:
            log(SOURCE_WEBUI, f"WARNING: {message(problem)}")
        elif known is not None:
            log(SOURCE_WEBUI, f"{known['params']['path']} can be written again")


# ---------------------------
#   startup
# ---------------------------
async def startup(
    state: dict[str, Any],
    checks: Callable[[], list[Problem]],
    scan: Callable[[], Awaitable[SensorReport]] | None,
    start_fans: Callable[[], Awaitable[None]],
    start_monitor: Callable[[], None],
    log: Callable[[str, str], None],
    retry_s: float = START_RETRY_S,
    check_config: Callable[[], Problem | None] | None = None,
    tidy: Callable[[], None] | None = None,
) -> None:
    """The start, in the background: the startup checks beside it, the sensor scan (when given), then the fans and the monitor.

    Nothing waits for the checks: they open every drive and fan file, and
    an open() that hangs on a dying drive must never keep the fans from
    being controlled. They run in a daemon thread of their own
    (in_daemon_thread) as state["checks_task"], which the lifecycle cancels
    at the stop; state["checks"] stays [] until they end. The same task then
    clears away what an older release left (tidy) and goes on with
    check_config (watch_config). A failed sensor scan does not stop the
    start either. A failed start of the fans is tried
    again after retry_s seconds, then twice as long up to START_RETRY_MAX_S,
    until it works: nobody may be there to press Restart. The monitor
    starts after the first try, whatever came of it.
    """

    async def run_checks_now() -> None:
        try:
            state["checks"] = await in_daemon_thread(checks, name="checks")
            if tidy is not None:
                await in_daemon_thread(tidy, name="tidy")
            if check_config is not None:
                await watch_config(state, check_config, log)
        except Exception as err:  # the checks only report: they never stop the start
            log(SOURCE_WEBUI, f"WARNING: the startup checks failed (HFC-119): {err!r}")

    state["checks_task"] = asyncio.create_task(run_checks_now(), name="checks")
    if scan is not None:
        state["sensors"] = SensorReport(state="running")
        try:
            state["sensors"] = await scan()
        except Exception as err:  # any failure: report it and go on
            log(SOURCE_SENSORS, f"WARNING: the sensor scan failed (HFC-117): {err!r}")
            state["sensors"] = SensorReport(state="done", detect_error=repr(err))
    monitoring = False
    failed = ""
    while True:
        try:
            await start_fans()
        except Exception as err:  # whatever it is, the fans must not stay uncontrolled for good
            if repr(err) != failed:
                failed = repr(err)
                log(SOURCE_WEBUI, f"ERROR: cannot start fan control, trying again until it works (HFC-210): {failed}")
        else:
            if failed:
                log(SOURCE_WEBUI, "The start of fan control works again")
            failed = ""
        if not monitoring:
            monitoring = True
            start_monitor()
        if not failed:
            return
        await asyncio.sleep(retry_s)
        retry_s = min(2 * retry_s, START_RETRY_MAX_S)


# ---------------------------
#   serve
# ---------------------------
async def serve(core: Core) -> None:
    """Serve the core on its socket and run the gateway, until one of STOP_SIGNALS; then give the fans back and clean up.

    The fans go back first (Supervisor.release_fans), before the gateway
    and the daemons, which may take STOP_TIMEOUT and KILL_WAIT_S each to
    stop: Docker kills the container when its stop grace period ends. From
    then on the supervisor refuses every change, so a request still coming
    through the gateway cannot take the fans again.
    """
    # Only the gateway connects here: the requests of browsers are logged there (WEBUI_ACCESS_LOG).
    runner = web.AppRunner(core.app, access_log=None, handle_signals=False)
    await runner.setup()
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for signum in STOP_SIGNALS:
        # nohup has SIGHUP ignored: then the web UI is to go on without its terminal.
        if signum != signal.SIGHUP or signal.getsignal(signum) is not signal.SIG_IGN:
            loop.add_signal_handler(signum, stop.set)
    try:
        if core.gateway is not None and core.socket_path is not None and core.user is not None:
            await web.UnixSite(runner, str(core.socket_path)).start()
            secure_socket(core.socket_path, core.user)
            core.gateway.start(gateway_command(PACKAGE_ROOT))
        await stop.wait()
    finally:
        try:
            await core.supervisor.release_fans()
            if core.bmc is not None:
                # The fans of a Dell go back to its iDRAC, whatever RESTORE_FAN_SETTINGS says.
                await core.bmc.close()
        finally:
            if core.gateway is not None:
                await core.gateway.stop()
            await runner.cleanup()
        for folder in core.temporary:
            shutil.rmtree(folder, ignore_errors=True)


# ---------------------------
#   _answer_arguments
# ---------------------------
def _answer_arguments(arguments: list[str]) -> None:
    """End here when there is anything on the command line: say the version, or how to use the program.

    Who asks for the version must not start a second copy, which would
    drive the same fans as the one that runs.
    """
    if not arguments:
        return
    if arguments == ["--version"]:
        print(f"hddfancontrol-webui {VERSION}")
        sys.exit(0)
    asked = arguments in (["-h"], ["--help"])
    print(USAGE, file=sys.stdout if asked else sys.stderr)
    sys.exit(0 if asked else 2)


# ---------------------------
#   _plain_environment
# ---------------------------
def _plain_environment() -> None:
    """Take the quotes off the values of the environment, for this process and for all that it starts.

    A list in the YAML (- DRIVES="/dev/sda") leaves them there, and nobody
    means them: nothing that is read from the environment can begin and end
    with a quote, but a password (QUOTED_VARIABLES).
    """
    for name, value in list(os.environ.items()):
        if name not in QUOTED_VARIABLES and unquoted(value) != value.strip():
            os.environ[name] = unquoted(value)
    time.tzset()  # one of them may be TZ


# ---------------------------
#   main
# ---------------------------
def main() -> None:
    """Run until one of STOP_SIGNALS, which stop the daemons and give the fans back."""
    _answer_arguments(sys.argv[1:])
    write_utf8()
    _plain_environment()
    logs = LogBuffer()
    handler = LogHandler(partial(logs.show, SOURCE_WEBUI))
    logging.basicConfig(level=logging.INFO, format="[webui] %(levelname)s %(name)s: %(message)s", handlers=[handler])
    # Everything the core writes in /config (history, settings, labels) is root's alone.
    os.umask(0o077)
    core = build(logs)
    try:
        asyncio.run(serve(core))
    finally:
        logs.close()  # the last lines (the fans given back) reach docker logs


if __name__ == "__main__":
    main()
