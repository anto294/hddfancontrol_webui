"""Run hddfancontrol, hd-idle and the PWM test, and keep their output.

The supervisor replaces start_services.sh of the upstream image. The
differences that matter:

- A daemon that exits is started again after a delay, instead of the whole
  container stopping. The delay grows while it keeps failing.
- New settings restart the daemons without restarting the container.
- Without drives or fans, nothing runs and the web UI says so, as the
  upstream script waited for a shell to run pwmconfig.
- The PWM test stops the daemons, which would fight it for the fans, and
  starts them again when it ends, however it ends.
"""

from __future__ import annotations

import asyncio
import contextlib
import re
import subprocess  # nosec B404  # only its constants: aio.start_program starts the programs
import threading
import time
from collections import deque
from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from . import answers
from .aio import Program, cancel_and_wait, killed, start_program
from .const import (
    FAN_CMD_NOOP,
    HDDFANCONTROL_BIN,
    HDIDLE_BIN,
    LOG_BUFFER_LINES,
    LOGIN_CODE,
    MANUAL_IDLE_TIMEOUT,
    MANUAL_WATCH_PERIOD,
    PLACE_PERIOD,
    RESTART_DELAY_MAX,
    RESTART_DELAY_MIN,
    RESTART_RESET_AFTER,
    SOURCE_GATEWAY,
    SOURCE_HDDFANCONTROL,
    SOURCE_HDIDLE,
    SOURCE_PWM_TEST,
    SOURCE_WEBUI,
    STOP_TIMEOUT,
)
from .echo import Echo
from .fancontrol import NULL_HOLD_INTERVALS, NVME_CEILING, SAFETY_HOT, DriveTemps, FanController, NotManual
from .hardware import Hardware
from .settings import (
    SOURCE_FILE,
    Hwmon,
    Pwm,
    Settings,
    SettingsError,
    SettingsStore,
    from_dict,
    hddfancontrol_args,
    hdidle_args,
    is_chip_path,
)
from .templog import drop_old_logs

_THRESHOLDS = re.compile(r"start/stop thresholds: (\d+)/(\d+)")
_TEST_FAILED = re.compile(r"test failed: (.*)$")
# What hddfancontrol says of a fan that it cannot measure, and the code of it: the page says what can be done with the fan
# (pwmtest.reason_<code>). Check them on an update of hddfancontrol.
_TEST_REASONS = {
    "Fan is not moving at maximum speed": "not_moving",
    "Fan still moves at minimum speed": "never_stops",
    "Unable to find any fan RPM sysfs path": "no_speed",
}
# What it says of any of them on a chip with more than one speed sensor, as nearly every motherboard has: none of them stops
# and starts with the output (Supervisor._why_none_fits).
_NONE_FITS = "Unable to resolve fan RPM sysfs path"
_HWMON_NUMBER = re.compile(r"/hwmon([0-9]+)/")

MODE_RUNNING = "running"
MODE_WAITING = "waiting"
MODE_PWM_TEST = "pwm_test"
MODE_STOPPED = "stopped"
MODE_MANUAL = "manual"
MODE_READ_ONLY = "read_only"
# The chips of every chosen fan are gone: hddfancontrol may measure, but no fan is driven.
MODE_FANS_MISSING = "fans_missing"
# A program that ended by itself, until it is started again (Daemon.state).
STATE_RESTARTING = "restarting"

# The PWM test of one output takes a few minutes; past this it is stopped.
PWM_TEST_MAX_S = 600.0
# During a PWM test and in manual control the drives are measured at least this often, however long the interval of the
# settings is: that one is meant for fans that follow the drives.
WATCH_INTERVAL_S = 60
# The temperatures are old, and the PWM test stops, after 3 intervals and at least this.
PWM_TEST_STALE_MIN_S = 120.0
# What hddfancontrol says at every measure: the speed of a fan that is only a command that does nothing, and what the
# [temps] line says when it changes (monitor.py). Thousands of lines a day, they pushed the others out of the log.
_EVERY_MEASURE = re.compile(rf"\] (?:Fan {FAN_CMD_NOOP} speed set to |Hwmon .+ temperature: |All drives are spun down)")
# At the stop the fans wait this long at most for a change under way: it may be waiting for a disk that does not answer.
RELEASE_WAIT_S = 5.0
# test.stopped_by when the watch itself failed (the others are the safety reasons of fancontrol: hot, stale).
PWM_TEST_STOPPED_ERROR = "error"
# How many changes of the paths of fans and sensors are remembered (Supervisor._renamed), the newest.
MOVES_KEPT = 100
# LEAVE_OUT_DEAD_DRIVES: without a temperature at so many looks in a row, one every PLACE_PERIOD, the drives are asked.
BLIND_LOOKS = 3
# A drive that was left out is asked again after ASK_AGAIN_S, then after twice as long each time up to ASK_AGAIN_MAX_S. One
# that comes and goes would otherwise mean full speed, and an alert, all the time.
ASK_AGAIN_S = 600.0
ASK_AGAIN_MAX_S = 3600.0


# ---------------------------
#   Busy
# ---------------------------
class Busy(RuntimeError):
    """The request cannot run now, because a PWM test is running."""


# ---------------------------
#   ReadOnly
# ---------------------------
class ReadOnly(RuntimeError):
    """The fans cannot be written: /sys is read only (a container that is not privileged)."""


# ---------------------------
#   SettingsBroken
# ---------------------------
class SettingsBroken(RuntimeError):
    """settings.json cannot be used and the environment stands in: saving would overwrite the user's file with it."""


# ---------------------------
#   LogBuffer
# ---------------------------
class LogBuffer:
    """The last lines of every process, numbered so a client asks only for new ones.

    Every line also goes to stdout with its source, so docker logs keeps
    showing what the upstream image showed. An Echo writes them: add() runs
    on the event loop, next to the fan control, and must never wait for a
    stdout that is full (a log FIFO nobody reads) nor fail with one that is
    gone (BrokenPipeError). Lines that do not fit are dropped from stdout
    only.

    A code that the gateway writes for whoever can read the log of the
    container (SetupCode, ResetCode) goes to stdout alone: the page shows
    these lines to every session, and one that was stolen would be worth
    the login.
    """

    def __init__(self, maxlen: int = LOG_BUFFER_LINES, echo: bool = True) -> None:
        """Keep at most maxlen lines."""
        self._lines: deque[dict[str, Any]] = deque(maxlen=maxlen)
        self._seq = 0
        self._echo = Echo("stdout") if echo else None
        # Lines come from the event loop and from worker threads (the hooks of
        # Daemon run in one): numbering and reading must not interleave.
        self._lock = threading.Lock()

    @property
    def last_seq(self) -> int:
        """Number of the newest line, 0 before the first."""
        return self._seq

    def add(self, source: str, text: str) -> None:
        """Add a line. Safe from any thread."""
        text = text.rstrip()
        self.show(source, LOGIN_CODE.sub("(only in the log of the container)", text) if source == SOURCE_GATEWAY else text)
        if self._echo is not None:
            self._echo.put(lambda: f"[{source}] {text}")

    def show(self, source: str, text: str) -> None:
        """Add a line for the page alone, of what somebody else writes in the log of the container (LogHandler). From any thread."""
        with self._lock:
            self._seq += 1
            self._lines.append({"seq": self._seq, "time": datetime.now(UTC).isoformat(), "source": source, "text": text})

    def close(self, timeout: float = 2.0) -> None:
        """Let the echo write what is queued, for at most timeout seconds (at exit)."""
        if self._echo is not None:
            self._echo.close(timeout)

    def since(self, seq: int) -> list[dict[str, Any]]:
        """Return the lines newer than seq that are still kept."""
        with self._lock:
            return [line for line in self._lines if line["seq"] > seq]


# ---------------------------
#   _terminate
# ---------------------------
async def _terminate(proc: Program) -> bool:
    """Ask a process to stop, and kill it if it does not in time; return whether it has ended (killed says why it may not)."""
    if proc.returncode is not None:
        return True
    proc.terminate()
    try:
        async with asyncio.timeout(STOP_TIMEOUT):
            await proc.wait()
    except TimeoutError:
        return await killed(proc)
    return True


# ---------------------------
#   _pump
# ---------------------------
async def _pump(proc: Program, log: Callable[[str], None]) -> None:
    """Pass every line of the output of a process to log, until it closes."""
    if proc.stdout is None:
        return
    while True:
        try:
            raw = await proc.stdout.readline()
        except ValueError:
            # A line longer than the buffer: skip it rather than stop reading.
            log("(line too long, skipped)")
            continue
        if not raw:
            return
        log(raw.decode("utf-8", errors="replace"))


# ---------------------------
#   Daemon
# ---------------------------
class Daemon:
    """One long running program, started again when it exits."""

    def __init__(
        self,
        name: str,
        binary: str,
        logs: LogBuffer,
        on_exit: Callable[[], None] | None = None,
        user: tuple[int, int] | None = None,
        env: dict[str, str] | None = None,
        routine: re.Pattern[str] | None = None,
    ) -> None:
        """Name the program for the logs and the API.

        on_exit() runs on the event loop when the program ended by itself or
        could not start. With user (uid, gid), root starts it as that user,
        with no other group and umask 077; with env, in that environment only.
        The lines of the program in which routine is found are not logged.
        """
        self.name = name
        self.binary = binary
        self._routine = routine
        self._user = user
        self._env = env
        self._logs = logs
        self._on_exit = on_exit
        self._task: asyncio.Task[None] | None = None
        self.state = MODE_STOPPED
        self.pid: int | None = None
        self.started_at: str | None = None
        self.restarts = 0
        self.last_exit: int | None = None
        self.args: list[str] = []

    @property
    def active(self) -> bool:
        """Whether the program runs or waits to be started again."""
        return self._task is not None and not self._task.done()

    def start(self, args: list[str]) -> None:
        """Start the program with these arguments. It must not be active."""
        self.args = args
        self.restarts = 0
        self.last_exit = None
        self._task = asyncio.create_task(self._run(args), name=f"daemon-{self.name}")

    async def stop(self) -> None:
        """Stop the program and wait until it has exited."""
        task, self._task = self._task, None
        if task is not None:
            await cancel_and_wait(task)
        self.state = MODE_STOPPED
        self.pid = None

    async def _run(self, args: list[str]) -> None:
        """Run the program, and run it again after a delay whenever it exits."""
        delay = RESTART_DELAY_MIN
        log = self._log
        while True:
            began = time.monotonic()
            log(f"Starting: {self.binary} {' '.join(args)}")
            try:
                extra: dict[str, Any] = {}
                if self._user is not None:
                    # Another user (the gateway): no stdin and a session of its own, so it can never
                    # reach a terminal the core was started from (TIOCSTI into a root shell).
                    extra = {
                        "user": self._user[0],
                        "group": self._user[1],
                        "extra_groups": [],
                        "umask": 0o077,
                        "stdin": subprocess.DEVNULL,
                        "start_new_session": True,
                    }
                proc = await start_program(
                    self.binary,
                    *args,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    env=self._env,
                    **extra,
                )
            except Exception as err:  # not only an OSError: no thread for it is a RuntimeError
                log(f"Cannot start {self.binary} (HFC-109): {err}")
                self.state = "failed"
            else:
                self.state = MODE_RUNNING
                self.pid = proc.pid
                self.started_at = datetime.now(UTC).isoformat()
                try:
                    await _pump(proc, self._log_output)
                    self.last_exit = await proc.wait()
                finally:
                    # Cancelled by stop(): the program must not outlive it.
                    if not await asyncio.shield(_terminate(proc)):
                        log(
                            "WARNING: it was killed and does not end: it waits for a drive or a disk that does not answer (HFC-309)"
                        )
                    self.pid = None
                log(f"Exited with code {self.last_exit} (HFC-308)")
                self.state = STATE_RESTARTING
            if self._on_exit is not None:
                try:
                    self._on_exit()
                except Exception as err:  # the restart loop must go on
                    log(f"ERROR: after its end (HFC-904): {err!r}")
            if time.monotonic() - began >= RESTART_RESET_AFTER:
                delay = RESTART_DELAY_MIN
            log(f"Starting again in {delay:g} s")
            await asyncio.sleep(delay)
            self.restarts += 1
            delay = min(delay * 2, RESTART_DELAY_MAX)

    def _log(self, text: str) -> None:
        """Log a line under the name of this program."""
        self._logs.add(self.name, text)

    def _log_output(self, text: str) -> None:
        """Log a line that the program wrote, but not one of its routine."""
        if self._routine is None or not self._routine.search(text):
            self._log(text)

    def status(self) -> dict[str, Any]:
        """Return the state of the program as JSON-ready data."""
        return {
            "state": self.state,
            "pid": self.pid,
            "started_at": self.started_at,
            "restarts": self.restarts,
            "last_exit": self.last_exit,
            "args": self.args,
        }


# ---------------------------
#   PwmTestState
# ---------------------------
@dataclass
class PwmTestState:
    """What the last PWM test found."""

    running: bool = False
    paths: list[str] = field(default_factory=list)
    current: str | None = None
    results: dict[str, dict[str, Any]] = field(default_factory=dict)
    started_at: str | None = None
    finished_at: str | None = None
    # Why the watch stopped it: "hot" (a drive at its ceiling) or "stale" (no recent temperature).
    stopped_by: str | None = None


# ---------------------------
#   _aside
# ---------------------------
def _aside(pwms: Sequence[Pwm | Hwmon], gone: list[int], known: set[str]) -> dict[int, str]:
    """New paths, {index: path}, for the fans whose chip is gone (gone) and whose old path is another fan's now.

    They take a hwmon number that nothing has, one per chip, until
    Hardware.locate finds the chip again by its own path. The extra sensors
    are set aside the same way (known: the temperature inputs of the host).
    """
    if not gone:
        return {}
    taken = known | {pwm.path for index, pwm in enumerate(pwms) if index not in gone}
    # A path without a number is no hwmon output (the BMC of the experimental branch): it takes none.
    used = [int(number) for path in taken | {pwm.path for pwm in pwms} for number in _HWMON_NUMBER.findall(path)]
    free = 1 + max(used, default=0)
    numbers: dict[str | None, int] = {}
    result: dict[int, str] = {}
    for index in gone:
        pwm = pwms[index]
        if pwm.path in taken:
            number = numbers.setdefault(pwm.chip, free + len(numbers))
            result[index] = f"/sys/class/hwmon/hwmon{number}/{pwm.path.rsplit('/', 1)[-1]}"
        taken.add(pwm.path)
    return result


# ---------------------------
#   _watched
# ---------------------------
def _watched(settings: Settings) -> Settings:
    """The settings for a time in which the fans do not follow the drives, which are then measured every WATCH_INTERVAL_S."""
    return replace(settings, interval_s=min(settings.interval_s, WATCH_INTERVAL_S))


# ---------------------------
#   _moves
# ---------------------------
def _moves(before: Settings, after: Settings) -> dict[str, str]:
    """{old path: new path} of the fans and extra sensors that Supervisor._place moved (it keeps their order).

    A path that stood for two fans (a file of 0.14.3), found at two places,
    is left out: it does not say which one it was.
    """

    def paths(settings: Settings) -> list[str]:
        return [*(pwm.path for pwm in settings.pwms), *(hwmon.path for hwmon in settings.hwmons)]

    found: dict[str, set[str]] = {}
    for old, new in zip(paths(before), paths(after), strict=True):
        found.setdefault(old, set()).add(new)
    return {old: new for old, places in found.items() if len(places) == 1 for new in places if new != old}


# ---------------------------
#   Supervisor
# ---------------------------
class Supervisor:
    """Start, stop and restart the daemons and the fan controller with the settings in force."""

    def __init__(
        self,
        store: SettingsStore,
        logs: LogBuffer,
        temp_log: Path | None,
        fans: FanController,
        hddfancontrol: str = HDDFANCONTROL_BIN,
        hdidle: str = HDIDLE_BIN,
        read_only: bool = False,
        hardware: Hardware | None = None,
        on_pwm_moved: Callable[[dict[str, str]], None] | None = None,
        fence_samples: Callable[[], None] | None = None,
        manual_timeout: float = MANUAL_IDLE_TIMEOUT,
        manual_watch_period: float = MANUAL_WATCH_PERIOD,
        place_period: float = PLACE_PERIOD,
        leave_out: bool = False,
    ) -> None:
        """Use these settings, this log, this fan controller and these programs.

        With read_only, nothing is started and nothing can write the fans:
        the web UI only shows what it can read. With hardware, each fan is
        found again on its chip when the hwmon number changes, and
        on_pwm_moved({old: new}) is told (to move the labels). fence_samples()
        (TempLog.fence) is called before each start of hddfancontrol, so the
        last sample of the run before is never read with new settings. Manual
        control ends by itself after manual_timeout seconds without
        touch_manual(). While the chip of a fan or of an extra sensor, or a
        drive, is missing, or may have gone since the start, it is looked for
        again every place_period seconds (recheck_fans). With leave_out
        (LEAVE_OUT_DEAD_DRIVES), the fans go on without a drive that is gone
        or does not answer any more (_watch_answers), instead of running at
        full speed.
        """
        self.read_only = read_only
        self._fence_samples = fence_samples
        self.hardware = hardware
        self._on_pwm_moved = on_pwm_moved
        # Chosen fans whose chip is not on the host now: they alone are not controlled.
        self.missing_pwms: list[str] = []
        # Extra sensors that are not on the host now or give no temperature, and drives that are not there, or
        # do not answer (_silent): hddfancontrol is started without them (_measured).
        self.missing_hwmons: list[str] = []
        self.missing_drives: list[str] = []
        self._leave_out = leave_out
        # The drives that are there and do not answer: known with leave_out only (_ask_drives).
        self._silent: frozenset[str] = frozenset()
        # How many times hddfancontrol ended by itself since the drives were last asked, or since a start of ours.
        self._ends = 0
        # On the monotonic clock: before when no drive is asked for want of temperatures, and when those left out are asked again.
        self._ask_all_at = self._ask_silent_at = 0.0
        self._ask_pause = ASK_AGAIN_S
        self._answer_watch: asyncio.Task[None] | None = None
        # Whether the folder of the temperature log could not be made (_temp_log).
        self._unlogged = False
        # The extra sensors hddfancontrol was last started with (None: not started yet): see sensors.
        self._started_with: tuple[Hwmon, ...] | None = None
        self._place_period = place_period
        self._place_watch: asyncio.Task[None] | None = None
        self.store = store
        self.logs = logs
        self.temp_log = temp_log
        self.fans = fans
        self._settings, self.source = store.load()
        # Counts the changes of the settings in force, for whoever holds a copy of them (the pages).
        self.revision = 0
        # The fans and sensors that changed path, as (revision that did it, {old: new}): see _renamed.
        self._moved: deque[tuple[int, dict[str, str]]] = deque(maxlen=MOVES_KEPT)
        self.hddfancontrol = Daemon(
            SOURCE_HDDFANCONTROL, hddfancontrol, logs, on_exit=self._measuring_lost, routine=_EVERY_MEASURE
        )
        self.hdidle = Daemon(SOURCE_HDIDLE, hdidle, logs)
        # The drives that run a SMART self-test, which hd-idle must not stop (keep_awake).
        self._awake: frozenset[str] = frozenset()
        # The disk that each drive of the settings was when the programs were last started, as _disks says it (_relettered).
        self._started_on: dict[str, tuple[str, str | None]] = {}
        self.manual = False
        self._manual_timeout = manual_timeout
        self._manual_watch_period = manual_watch_period
        self._manual_seen = time.monotonic()
        self._manual_watch: asyncio.Task[None] | None = None
        self.test = PwmTestState()
        self._test_task: asyncio.Task[None] | None = None
        self._test_drives: tuple[str, ...] = ()  # those that the start of the PWM test named (_tested_with)
        self._lock = asyncio.Lock()
        # Whether everything the settings ask for was started since the last stop, and whether start() failed.
        self._up = False
        self._start_failed = False
        # Whether the fans that a killed run of this boot left are still to be given back (_give_back_leftovers).
        self._leftovers = True
        # Set by release_fans at SIGTERM: nothing starts or changes any more.
        self.closing = False

    @property
    def settings(self) -> Settings:
        """The settings in force."""
        return self._settings

    @settings.setter
    def settings(self, settings: Settings) -> None:
        """Put settings in force; a change of them counts in revision."""
        if settings != self._settings:
            self.revision += 1
        self._settings = settings

    @property
    def mode(self) -> str:
        """What drives the fans now."""
        if self.read_only:
            return MODE_READ_ONLY
        if self.test.running:
            return MODE_PWM_TEST
        if self.manual:
            return MODE_MANUAL
        if self.fans.active:
            return MODE_RUNNING
        if not self.settings.complete:
            # hddfancontrol may measure already (drives without fans), but no fan is driven.
            return MODE_WAITING
        if self.missing_pwms:
            # Not "running": hddfancontrol measures, but the chips of all the fans are gone.
            return MODE_FANS_MISSING
        if self.hddfancontrol.active:
            return MODE_RUNNING
        return MODE_STOPPED

    def _log(self, text: str) -> None:
        """Log a line of the supervisor itself."""
        self.logs.add(SOURCE_WEBUI, text)

    async def start(self) -> None:
        """Start everything with the settings in force.

        The page answers before this runs: the first sensor scan may take
        minutes, and settings saved, a restart or manual control meanwhile
        have started everything already. So what runs is stopped first: a
        second hddfancontrol or control loop started over the first would
        leave that one running for good, out of reach of every stop. During
        a PWM test nothing is started: its end does (_after_test).

        Called again after it failed (__main__.startup), it leaves alone what
        a save, Restart or manual control got to work meanwhile: a try that
        fails again must not stop it, nor one that works take the sliders
        back. Once the fans were given back for good, it does nothing.
        """
        async with self._lock:
            if self.closing:
                return
            again, self._start_failed = self._start_failed, True
            if again and self._up:
                self._give_back_leftovers()
            else:
                settings, missing, lost, away = await self._place(self.settings)
                await self._keep_place(self.settings, settings)
                self._put_in_force(self.settings, settings, missing, lost, away)
                if not self.test.running:
                    await self._stop_daemons()
                    self._give_back_leftovers()
                    await self._start_daemons()
            self._start_failed = False
        if self.hardware is not None and not self.read_only and (self._place_watch is None or self._place_watch.done()):
            self._place_watch = asyncio.create_task(self._watch_place(), name="place-watch")
            if self._leave_out and self._answer_watch is None:
                self._answer_watch = asyncio.create_task(self._watch_answers(), name="answer-watch")

    def _give_back_leftovers(self) -> None:
        """Give back the fans that a killed run of this boot left in manual mode and this run does not drive.

        At the stop with restore_fan_settings off, those at full speed stay
        so: the stop of the run before may have left them there.
        """
        if self.read_only:
            return
        self._say_given(self.fans.give_back_leftovers(self.closing and not self.settings.restore_fan_settings))
        self._leftovers = False

    def _say_given(self, given: list[str]) -> None:
        """Log the fans that got their mode back later than they should have."""
        if given:
            self._log(
                "These fans were still in manual mode (the last run was killed, or their chip was gone for a while) "
                "and got their mode back (HFC-212): " + ", ".join(given)
            )

    async def _keep_place(self, before: Settings, settings: Settings) -> None:
        """Save settings whose fans or extra sensors moved, or got their chip recorded, as _place returned them given before.

        Those of the environment stay there, and only the places are saved.
        A full or read-only /config must never keep the fans from being
        controlled.
        """
        if settings == before:
            return
        try:
            await asyncio.to_thread(self.store.save if self.source == SOURCE_FILE else self.store.keep_places, settings)
        except Exception as err:  # a full disk, no thread for it: the fans come first
            self._log(
                f"ERROR: cannot save the settings with the new place of the fans and sensors, they are used anyway (HFC-103): {err}"
            )

    @property
    def _astray(self) -> bool:
        """Whether a chip or a drive may not be where the settings say: one is missing, or went since the start.

        A fan then cannot be written, and hddfancontrol, which exits when it
        cannot read an extra sensor, does not stay up. But nobody may write
        to a fan for long (in manual control, or with a long interval),
        another chip may have the path of a sensor by now, and hddfancontrol
        misses a drive only at the fifth probe that fails. So their places
        are looked at too: all in /sys and /dev, in memory.
        """
        unread = self.hddfancontrol.state == STATE_RESTARTING
        lost = bool(self.missing_pwms or self.missing_hwmons or self.missing_drives or self.fans.unwritable)
        return lost or unread or bool(self._away(self.settings) or self._relettered()) or self._chip_moved()

    def _chip_moved(self) -> bool:
        """Whether the chip of a fan or of an extra sensor of the settings is not at its path."""
        hardware = self.hardware
        chosen: list[Pwm | Hwmon] = [*self.settings.pwms, *self.settings.hwmons]
        return hardware is not None and any(
            one.chip is not None and hardware.locate(one.path, one.chip) != one.path for one in chosen
        )

    def _disks(self) -> dict[str, tuple[str, str | None]]:
        """The disk that each drive of the settings is now: its kernel name, and its number (Hardware.disk_number)."""
        if self.hardware is None:
            return {}
        nodes = {drive: self.hardware.node(drive) for drive in self.settings.drives if drive.startswith("/")}
        return {drive: (node, self.hardware.disk_number(node)) for drive, node in nodes.items() if node}

    def _relettered(self) -> list[str]:
        """The drives of the settings that came back under another kernel name since the programs were started.

        One that fell off its cable, or was reset with its controller, can be
        sdh instead of sdc a moment later, before any look finds it gone.
        hddfancontrol and hd-idle look at the names that they are given only
        when they start: hd-idle would never put that drive to sleep again,
        and both would take whatever gets the old letter for it. A name that
        two disks have, cheap ones with the same serial number, goes from one
        to the other as udev looks at them: nothing came back then, the disk
        of the start is still where it was.
        """
        if self.hardware is None:
            return []
        now = {drive: self.hardware.node(drive) for drive in self._started_on}
        return [
            drive
            for drive, (node, number) in self._started_on.items()
            if now[drive] not in ("", node) and self.hardware.disk_number(node) != number
        ]

    async def recheck_fans(self) -> bool:
        """Look again for the chips of the fans and extra sensors, and for the drives; restart when something changed.

        True when it restarted. Called every place_period while a chip may be
        elsewhere, or a drive gone or back as another device (_astray), or
        a fan is still to be given back (PwmWriter.owed: its chip was gone
        when control let it go), and after a sensor scan (which may load the
        module of a chip). Also while the last start is one that ended with
        an error (not _up): this look may have asked for it, or the end of
        manual control or of a PWM test, with nobody there to press Restart.
        Like the first start (__main__.startup), it is tried again until it
        works. And the folder of the temperature log is made, when it could
        not be before (_temp_log). Nothing is done during a PWM test or after
        release_fans: the next look tries again.
        """
        async with self._lock:
            if self.closing or self.read_only or self.test.running:
                return False
            if not self._up:
                await self._restart()
                self._log("The start of fan control works again")
                return True
            if self._unlogged:
                await asyncio.to_thread(self._temp_log)  # hddfancontrol, which ends without it, starts again by itself
            moved = self._relettered()
            self._silent = self._silent.difference(moved)  # tried anew, as one that was unplugged (_look_again)
            if (self._astray and await self._look_again()) or moved:
                if moved:
                    self._log(
                        "These drives came back under another name, hddfancontrol and hd-idle start again: " + ", ".join(moved)
                    )
                await self._restart()  # its stop gives back what it can, too
                return True
            self._say_given(self.fans.give_back_owed())
            return False

    async def _look_again(self) -> bool:
        """Put in force where the chips of the fans and extra sensors are now, and which drives are there, and say what changed.

        True when something did. The lock is held, and a start follows: what
        runs meanwhile goes on with the paths it was started with.
        """
        if self.hardware is not None:
            # One that was unplugged, or taken out of the settings, is tried anew when it is back: somebody has seen to it.
            here = {drive for drive in self.settings.drives if self.hardware.dev_exists(drive)}
            self._silent = self._silent & here
        settings, missing, lost, away = await self._place(self.settings)
        known = (self.missing_pwms, self.missing_hwmons, self.missing_drives)
        if (missing, lost, away) == known and settings == self.settings:
            return False
        await self._keep_place(self.settings, settings)
        # _place keeps the order of the fans and of the sensors: each one is compared with itself, under its new path.
        pairs = list(zip(self.settings.pwms, settings.pwms, strict=True))
        back = [new.path for old, new in pairs if old.path in self.missing_pwms and new.path not in missing]
        gone = [new.path for old, new in pairs if old.path not in self.missing_pwms and new.path in missing]
        sensors = list(zip(self.settings.hwmons, settings.hwmons, strict=True))
        found = [new.path for old, new in sensors if old.path in self.missing_hwmons and new.path not in lost]
        left = [new.path for old, new in sensors if old.path not in self.missing_hwmons and new.path in lost]
        returned = [drive for drive in self.missing_drives if drive not in away]
        went = [drive for drive in away if drive not in self.missing_drives]
        mute = [drive for drive in went if drive in self._silent]
        went = [drive for drive in went if drive not in mute]
        self._put_in_force(self.settings, settings, missing, lost, away)
        if back:
            self._log("The chip of these fans came back, they are controlled again: " + ", ".join(back))
        if gone:
            self._log("WARNING: the chip of these fans is gone, they are not controlled (HFC-201): " + ", ".join(gone))
        if found:
            self._log("These extra sensors are back, they are measured again: " + ", ".join(found))
        if left:
            self._log(
                "WARNING: these extra sensors are gone or give no temperature, they are not measured (HFC-306): "
                + ", ".join(left)
            )
        if returned:
            self._log("These drives came back, they are measured again: " + ", ".join(returned))
        if went:
            self._log("WARNING: these drives are gone, they are not measured (HFC-302): " + ", ".join(went))
        if mute:
            self._log("WARNING: these drives do not answer any more, they are not measured (HFC-303): " + ", ".join(mute))
        return True

    def _put_in_force(
        self, before: Settings, settings: Settings, missing: list[str], lost: list[str], away: list[str]
    ) -> None:
        """Put in force settings as _place returned them, given before, and remember the paths it changed (_renamed)."""
        self.settings, self.missing_pwms, self.missing_hwmons, self.missing_drives = settings, missing, lost, away
        if moves := _moves(before, settings):
            self._moved.append((self.revision, moves))

    def _renamed(self, settings: Settings, revision: int | None) -> Settings:
        """Return settings made from those of an earlier revision with the paths that its fans and extra sensors have now.

        A page fills its form from the settings it read. A chip that comes
        back, or goes, meanwhile changes the path of its fans and sensors:
        the old one is no fan any more, or one of another chip. Without a
        revision (a program, a backup), the paths are taken as they are.
        """
        for when, moves in self._moved:
            if revision is not None and when > revision:
                settings = replace(
                    settings,
                    pwms=tuple(replace(pwm, path=moves.get(pwm.path, pwm.path)) for pwm in settings.pwms),
                    hwmons=tuple(replace(hwmon, path=moves.get(hwmon.path, hwmon.path)) for hwmon in settings.hwmons),
                )
        return settings

    async def _watch_place(self) -> None:
        """Every place_period, do what recheck_fans is for, when there is any of it; a failure is logged once and the watch goes on."""
        failed = ""
        while not self.closing:
            await asyncio.sleep(self._place_period)
            if self._up and not self._astray and not self._unlogged and not self.fans.writer.owed:
                continue
            try:
                await self.recheck_fans()
            except Exception as err:  # the watch must outlive any failure of one look
                if repr(err) != failed:
                    failed = repr(err)
                    self._log(
                        f"ERROR: cannot look for the missing chips or start again, trying until it works (HFC-210): {failed}"
                    )
            else:
                failed = ""

    async def _watch_answers(self) -> None:
        """With leave_out: every place_period, ask the drives whether they answer, when there is a reason to (_ask_drives).

        All of them when hddfancontrol ended by itself twice, since one that
        ended once may well go on, or when no temperature came at BLIND_LOOKS
        in a row: a drive may make it hang. Those left out every _ask_pause.
        A failure is logged once, and the watch goes on.
        """
        failed = ""
        blind = 0
        while not self.closing:
            await asyncio.sleep(self._place_period)
            now = time.monotonic()
            blind = blind + 1 if self.hddfancontrol.active and self.fans.blind(self.settings) else 0
            everyone = (self._ends >= 2 or blind >= BLIND_LOOKS) and now >= self._ask_all_at
            if self.test.running or not (everyone or (self._silent and now >= self._ask_silent_at)):
                continue
            try:
                await self._ask_drives(everyone)
                blind = 0
            except Exception as err:  # the watch must outlive any failure of one look
                self._ask_all_at = self._ask_silent_at = time.monotonic() + ASK_AGAIN_S
                if repr(err) != failed:
                    failed = repr(err)
                    self._log(f"ERROR: cannot ask the drives whether they answer, trying again (HFC-311): {failed}")
            else:
                failed = ""

    async def _ask_drives(self, everyone: bool) -> None:
        """Ask the drives that are there whether they answer, each alone, and start again when that changes what is measured.

        With everyone, all those of the settings: hddfancontrol, which ends
        at the first one that does not answer, measures none. Only when
        another drive answers can it be about one of them; else something
        else is wrong (the program, the place of its log), and none is left
        out. Without everyone, those left out before: they may be back.

        It may take a minute, so the lock is not held meanwhile. A drive
        given by the name of an interface ('ata') cannot be left out.
        """
        hardware, log = self.hardware, self.temp_log
        if hardware is None or log is None:
            return
        here = [drive for drive in self.settings.drives if drive.startswith("/") and hardware.dev_exists(drive)]
        if everyone:
            self._log(
                "hddfancontrol does not measure the drives: asking each one alone, to find one that does not answer (HFC-311)"
            )
        answer, silent = await answers.ask(
            self.hddfancontrol.binary, here if everyone else [drive for drive in here if drive in self._silent], log.parent
        )
        async with self._lock:
            if self.closing or self.test.running:
                return
            now, before = time.monotonic(), self._silent
            if everyone:
                self._ends = 0
                if not silent or not answer:
                    self._ask_all_at = now + ASK_AGAIN_S
                    if answer:  # one that could not be asked, for want of a process, is in neither
                        why = "every drive answers" if answer.issuperset(here) else "every drive that could be asked answers"
                    else:
                        why = "no drive answers" if silent else "no drive could be asked"
                    self._log(f"Asked alone, {why}: none is left out. Look at the last words of hddfancontrol (HFC-311)")
                    silent = set()
            self._silent = (before - answer) | silent
            if self._silent:
                self._ask_silent_at = now + self._ask_pause
                self._ask_pause = min(2 * self._ask_pause, ASK_AGAIN_MAX_S)
            if self._silent != before and await self._look_again():
                await self._restart()

    async def _place(self, settings: Settings, with_labels: bool = True) -> tuple[Settings, list[str], list[str], list[str]]:
        """Return settings with each fan and extra sensor at its place now, and those whose chip is gone, and the drives that are."""
        settings, missing = await self._placed(settings, with_labels)
        settings, lost = await self._placed_sensors(settings)
        return settings, missing, lost, await asyncio.to_thread(self._away, settings)

    def _away(self, settings: Settings) -> list[str]:
        """The drives of settings that are not on the host now, since their path leads nowhere, or do not answer (_silent).

        One given by the name of an interface ('ata') is not among them:
        hddfancontrol itself takes the drives of that interface that are there.
        """
        hardware = self.hardware
        if hardware is None:
            return []
        gone = {drive for drive in settings.drives if drive.startswith("/") and not hardware.dev_exists(drive)}
        return [drive for drive in settings.drives if drive in gone or drive in self._silent]

    async def _placed_sensors(self, settings: Settings) -> tuple[Settings, list[str]]:
        """Return settings with each extra sensor at its place now, and the sensors that cannot be measured.

        Like a fan, a sensor is kept with the chip that owns its file, and
        found again when the hwmon number of that chip changed: its old path
        may be the input of another chip now, which hddfancontrol would read
        with this sensor's range. A sensor whose chip is gone, or whose file
        is not there and has no chip to find it by, is listed and not
        measured (_measured), and so is one that gives no temperature:
        hddfancontrol ends at an input it cannot read, and the drives would
        not be measured either. One that is gone gets a path of its own when
        another input has its old one (_aside). The chip is recorded only
        from a file that is there: the folder of one that is not may belong
        to any chip.
        """
        hardware = self.hardware
        if hardware is None:
            return settings, []
        hwmons: list[Hwmon] = []
        gone: list[int] = []
        silent: list[int] = []  # there, but with no temperature to read
        for hwmon in settings.hwmons:
            chip, where = hwmon.chip, None
            if chip is None and await asyncio.to_thread(hardware.exists, hwmon.path):
                where = hwmon.path
                chip = await asyncio.to_thread(hardware.chip_of, hwmon.path)
                if chip is not None and not is_chip_path(chip):
                    chip = None  # one that from_dict would refuse: the sensor is measured where it is
            if chip is not None:
                where = await asyncio.to_thread(hardware.locate, hwmon.path, chip)
                chip = chip if where is None else await asyncio.to_thread(hardware.kept_as, where, chip)
            # Without a chip and a file its folder may be another chip's now, which is not recorded as this sensor's.
            if where is None:
                gone.append(len(hwmons))
            elif not await asyncio.to_thread(hardware.measurable, where):
                silent.append(len(hwmons))
            if where not in (None, hwmon.path):
                self._log(f"The sensor chip moved: {hwmon.path} is now {where}")
            hwmons.append(replace(hwmon, path=where or hwmon.path, chip=chip))
        # Only a sensor with a chip can leave its path: the path is all that is known of the others.
        if followed := [index for index in gone if hwmons[index].chip is not None]:
            known = await asyncio.to_thread(hardware.temp_paths)
            for index, path in _aside(hwmons, followed, known).items():
                self._log(f"The chip of {hwmons[index].path} is gone and another sensor has that path: it is kept as {path}")
                hwmons[index] = replace(hwmons[index], path=path)
        return replace(settings, hwmons=tuple(hwmons)), [hwmons[index].path for index in sorted(gone + silent)]

    @property
    def _goes_on(self) -> bool:
        """Whether the fans go on without the drives that are missing: wanted (leave_out), and another drive is left."""
        return bool(self.missing_drives) and self._leave_out and not set(self.missing_drives) >= set(self.settings.drives)

    def _measured(self, settings: Settings) -> Settings:
        """Return settings with only what is on the host of the drives and extra sensors: what hddfancontrol and the fans get.

        hddfancontrol exits when one of them is not there, and measures none.
        It needs a drive: with every one gone it gets them all, and ends until
        one is back. The drives and the sensors of a sample are told apart by
        counting the sensors (split_sample): every reader counts those of
        sensors, never those of the settings.
        """
        if not self.missing_hwmons and not self.missing_drives:
            return settings
        return replace(
            settings,
            drives=tuple(drive for drive in settings.drives if drive not in self.missing_drives) or settings.drives,
            hwmons=tuple(h for h in settings.hwmons if h.path not in self.missing_hwmons),
        )

    @property
    def sensors(self) -> tuple[Hwmon, ...]:
        """The extra sensors hddfancontrol was last started with: the last measures of its samples, in this order.

        Those of the settings that are on the host, but as they were at that
        start, not as they are now: new settings are in force a moment
        before hddfancontrol is stopped and the samples of its run are
        fenced off (_start_measuring), and until then the newest sample is
        still one of the run before, to be counted as that run was started.

        Whoever counts a sample reads this first, then the sample: a restart
        between the two then leaves no sample to read. The other way round,
        a sample of the run before would be counted with the sensors of the
        new one, and a sensor taken for a drive.
        """
        if self._started_with is not None:
            return self._started_with
        return self._measured(self.settings).hwmons

    async def _placed(self, settings: Settings, with_labels: bool = True) -> tuple[Settings, list[str]]:
        """Return settings with each fan at its place now, and the fans whose chip is gone.

        A fan is kept with the chip that owns its PWM file. When the hwmon
        number of that chip changed (at a reboot), the path is corrected and
        the label follows; when the chip is gone, the fan is listed in
        missing_pwms and not controlled, since the old path may now belong
        to another chip. It then gets a path of its own (_aside): two fans
        under one path would both be taken for missing, and the settings
        saved with them refused at the next start. with_labels=False leaves
        the labels alone: the paths are not of this host, or of another day.
        """
        pwms: list[Pwm] = []
        gone: list[int] = []
        moves: dict[str, str] = {}
        for pwm in settings.pwms:
            if self.hardware is None:
                pwms.append(pwm)
                continue
            chip = pwm.chip
            if chip is None:
                # The chip is read from the folder of the path: only a file that is there tells whose folder it is.
                if await asyncio.to_thread(self.hardware.exists, pwm.path):
                    chip = await asyncio.to_thread(self.hardware.chip_of, pwm.path)
                if chip is None or not is_chip_path(chip):
                    # No chip to find it by, or one from_dict would refuse: saved with it, the whole
                    # settings.json would be unreadable at the next start. The fan stays at its path.
                    pwms.append(pwm)
                    continue
            where = await asyncio.to_thread(self.hardware.locate, pwm.path, chip)
            if where is None:
                gone.append(len(pwms))
                where = pwm.path
            else:
                chip = await asyncio.to_thread(self.hardware.kept_as, where, chip)
                if where != pwm.path:
                    self._log(f"The fan chip moved: {pwm.path} is now {where}")
                    moves[pwm.path] = where
            pwms.append(replace(pwm, path=where, chip=chip))
        if self.hardware is not None:
            # A fan that is no PWM output of the host (and not one whose chip is
            # merely gone) is never written: the path came from a file, not from
            # the list of outputs.
            known = await asyncio.to_thread(self.hardware.pwm_paths)
            old = [pwm.path for pwm in settings.pwms]
            for index, path in _aside(pwms, gone, known).items():
                self._log(f"The chip of {pwms[index].path} is gone and another fan has that path: it is kept as {path}")
                if old.count(old[index]) == 1:
                    moves[old[index]] = path
                pwms[index] = replace(pwms[index], path=path)
            missing = [pwm.path for index, pwm in enumerate(pwms) if index in gone or pwm.path not in known]
        else:
            missing = []
        if moves and with_labels and self._on_pwm_moved is not None:
            # The labels follow the fans. Done last, so that a start that fails above and is tried again
            # never moves them twice. Labels that cannot be written never stop a start or an apply.
            try:
                await asyncio.to_thread(self._on_pwm_moved, moves)
            except OSError as err:
                self._log(f"ERROR: cannot move the labels (HFC-103) of {', '.join(moves)}: {err}")
        return replace(settings, pwms=tuple(pwms)), missing

    async def _host_problems(self, settings: Settings) -> list[dict[str, Any]]:
        """What in settings (as _placed returned them) the host contradicts: fans that are no PWM output, drives that are no drive.

        A fan whose chip was recorded but is gone is not one: it comes back
        with its chip, and stays missing until then. A drive path that leads
        nowhere is not one either (an unplugged drive); one that leads to
        something other than a block device is.
        """
        hardware = self.hardware
        if hardware is None:
            return []
        known = await asyncio.to_thread(hardware.pwm_paths)
        problems = [
            {"field": f"pwms.{index}.path", "code": "unknown_pwm", "params": {}}
            for index, pwm in enumerate(settings.pwms)
            if pwm.path not in known and pwm.chip is None
        ]
        paths = [pwm.path for pwm in settings.pwms]
        problems += [
            {"field": f"pwms.{index}.path", "code": "duplicate", "params": {}}
            for index, path in enumerate(paths)
            if path in paths[:index]
        ]
        for key, drives in (("drives", settings.drives), ("monitor_drives", settings.monitor_drives)):
            for index, drive in enumerate(drives):
                if drive.startswith("/") and await asyncio.to_thread(hardware.is_block_device, drive) is False:
                    problems.append({"field": f"{key}.{index}", "code": "not_block_device", "params": {}})
        return problems

    def _measuring_lost(self) -> None:
        """hddfancontrol ended by itself: the fan controller stops trusting the temperatures until new ones come.

        In manual control too: nothing watches the drives any more, so every
        fan goes to full speed until manual control ends.
        """
        self._ends += 1
        if not self.fans.active:
            return
        if self.manual:
            self._log("WARNING: hddfancontrol stopped, so the drives are not watched: every fan goes to full speed (HFC-207)")
        else:
            self._log("WARNING: hddfancontrol stopped, the fans run at full speed until it measures again (HFC-207)")
        self.fans.measuring_lost()

    def _temp_log(self) -> Path | None:
        """The temperature log path, with its folder made and the logs of days long gone deleted. Blocking.

        When the folder cannot be made (/config is full or read only),
        hddfancontrol gets the path all the same: it ends at once, and the
        fans run at full speed, until recheck_fans can make it. Without the
        option it would stay up and measure for nobody.
        """
        if self.temp_log is None:
            return None
        try:
            self.temp_log.parent.mkdir(parents=True, exist_ok=True)
        except OSError as err:
            if not self._unlogged:
                self._log(
                    f"ERROR: cannot create {self.temp_log.parent}, where hddfancontrol logs the temperatures, "
                    f"trying again until it works (HFC-310): {err}"
                )
            self._unlogged = True
            return self.temp_log
        self._unlogged = False
        try:
            if dropped := drop_old_logs(self.temp_log):
                self._log(f"Deleted {dropped} old temperature logs of hddfancontrol in {self.temp_log.parent}")
        except OSError as err:  # they only take room
            self._log(f"Cannot delete the old temperature logs in {self.temp_log.parent} (HFC-607): {err}")
        return self.temp_log

    async def _start_measuring(self, settings: Settings) -> None:
        """Start hddfancontrol, measuring only, after fencing off the samples of its run before.

        The drives and sensors of a sample are told apart only by their
        number (the sensors come last): an old sample read with other
        settings would make a sensor a drive, or a drive a sensor. Until the
        new run writes, there is no sample, which fan control treats as
        waiting (full speed).
        """
        # Never with a sensor that is not there: hddfancontrol would exit, and measure no drive.
        measured = self._measured(settings)
        if self._fence_samples is not None:
            await asyncio.to_thread(self._fence_samples)
        # The count of sensors changes with the fence, not before: nothing reads a sample of the run before any more.
        self._started_with = measured.hwmons
        self._ends = 0
        temp_log = await asyncio.to_thread(self._temp_log)
        self.hddfancontrol.start(hddfancontrol_args(measured, temp_log, measure_only=True))

    async def _start_daemons(self) -> None:
        """Start what the settings and the mode ask for, once the chips were looked for. Everything must be stopped.

        The look is here, for every start: the fan controller takes the
        outputs at the paths it is given, and since the last look (or before
        the first, during the first sensor scan) one may have become an
        output of another chip.
        """
        if self.closing:
            return
        await self._look_again()
        await self._start_wanted()
        self._up = True

    async def _start_wanted(self) -> None:
        """The work of _start_daemons, which notes that it ended without an error."""
        if self.read_only:
            self._log(
                "WARNING: /sys is read only (the container is not privileged), so the fans cannot be controlled (HFC-111): "
                "hddfancontrol and hd-idle do not run and the web UI only shows data. Run the container with privileged: true."
            )
            return
        self._started_on = self._disks()
        # What reads the samples gets the sensors that are in them, not those of the settings.
        settings = self._measured(self.settings)
        hdidle = await self._hdidle_args()
        if hdidle is not None:
            self.hdidle.start(hdidle)
        elif hdidle_args(settings) is None:
            self._log("hd-idle does not run: no drive has a spin-down time.")
        else:
            self._log("hd-idle does not run until the SMART self-tests are over.")
        if self.missing_hwmons:
            self._log(
                "ERROR: these extra sensors are not on the host or give no temperature, so they are not measured (HFC-306): "
                + ", ".join(self.missing_hwmons)
                + f". Load the kernel module of their chip (it is looked for every {self._place_period:.0f} s), "
                "or choose the sensors again in the web UI."
            )
        if self._goes_on:
            self._log(
                "WARNING: these drives are gone or do not answer, and the fans go on with the others "
                "(LEAVE_OUT_DEAD_DRIVES, HFC-303): "
                + ", ".join(self.missing_drives)
                + ". Check them, or take them out of the drives that control the fans, in the web UI."
            )
        elif self.missing_drives:
            self._log(
                "ERROR: these drives are not on the host, so they are not measured (HFC-302): "
                + ", ".join(self.missing_drives)
                + f". They are looked for every {self._place_period:.0f} s. One that is gone for good has to be taken out "
                "of the drives that control the fans, in the web UI."
            )
        if self.manual:
            settings = _watched(settings)
            if settings.drives:
                await self._start_measuring(settings)
            else:
                self._log("WARNING: no drive is set, so manual control cannot watch the drive temperatures (HFC-218)")
            if self.closing:
                return  # release_fans did not wait for this start: the fans were given back meanwhile
            # A missing fan's path may belong to another chip now, or to nothing: never written, even for safety.
            self.fans.start_manual(replace(settings, pwms=tuple(p for p in settings.pwms if p.path not in self.missing_pwms)))
            self._log("Manual control: the fans keep the values you set")
            return
        # hddfancontrol only measures; the fan controller drives the fans in every mode.
        # The drives are watched (the ceiling, the stale failsafe, the hot alert) whatever the fans.
        if settings.drives:
            await self._start_measuring(settings)
        if not settings.complete:
            self._log(
                "No drive or no fan is set: the fans are not controlled. "
                "Choose them in the web UI, and use the PWM test to find the values of the fans."
            )
            return
        if self.missing_pwms:
            # Only those fans: their path may belong to another chip now, or to nothing.
            self._log(
                "ERROR: the chip of these fans is not on the host, so they are not controlled (HFC-201): "
                + ", ".join(self.missing_pwms)
                + f". Load its kernel module (it is looked for every {self._place_period:.0f} s), "
                "or choose the fans again in the web UI."
            )
        found = tuple(p for p in settings.pwms if p.path not in self.missing_pwms)
        if found and not self.closing:  # as above
            # What a missing sensor with a range would ask for is unknown: it counts as full speed.
            ranged = [
                h for h in self.settings.hwmons if h.path in self.missing_hwmons and None not in (h.temp_min, h.temp_max)
            ]
            # So does what a drive that is not measured would ask for, unless the fans go on with the others: then
            # only for the fans that follow none of those.
            goes_on = self._goes_on
            self.fans.start_control(
                replace(settings, pwms=found),
                sensor_lost=bool(ranged),
                drive_lost=bool(self.missing_drives) and not goes_on,
                unguided=[p.path for p in found if goes_on and p.drives and set(self.missing_drives).issuperset(p.drives)],
            )

    async def _stop_daemons(self, final: bool = False) -> None:
        """Stop both daemons, then the fan controller, which gives the fans back last (final: the web UI exits)."""
        self._up = False
        try:
            await asyncio.gather(self.hddfancontrol.stop(), self.hdidle.stop())
        finally:
            await self.fans.stop(leave=final and not self.settings.restore_fan_settings)

    async def _hdidle_args(self) -> list[str] | None:
        """The arguments of hd-idle now: without the drives that run a self-test, whatever name the settings give them."""
        awake = set(self._awake)
        if awake and self.hardware is not None:
            names = await asyncio.to_thread(self.hardware.kernel_names)
            kernel = {names.get(drive, drive) for drive in awake}
            awake.update(drive for drive in self.settings.drives if names.get(drive, drive) in kernel)
        sas: Collection[str] = ()
        if self.settings.spin_down_command != "ata" and self.hardware is not None:
            sas = self.hardware.sas_drives(self.settings.drives)
        return hdidle_args(self.settings, awake, sas)

    async def keep_awake(self, drives: Collection[str]) -> None:
        """Do not spin these drives down until told otherwise: they run a SMART self-test (Monitor.follow_selftests).

        A self-test does no I/O that hd-idle could see, and stopping the
        drive interrupts it. hd-idle takes its drives at its start only, so
        it alone starts again without them, and with them at the end. What
        is stopped now (a PWM test, a start that failed) takes them later.
        """
        async with self._lock:
            before, self._awake = self._awake, frozenset(drives)
            if self._awake == before or self.closing or self.read_only or not self._up:
                return
            try:
                args = await self._hdidle_args()
            except Exception:
                self._awake = before  # hd-idle does not know yet: the monitor says it again a minute later
                raise
            if args == (self.hdidle.args if self.hdidle.active else None):
                return  # none of them has a spin-down time
            await self.hdidle.stop()
            if self._awake:
                self._log("Not spun down until their SMART self-test is over: " + ", ".join(sorted(self._awake)))
            else:
                self._log("The SMART self-tests are over, the drives are spun down again when idle")
            if args is not None:
                self.hdidle.start(args)

    async def _restart(self) -> None:
        """Stop and start again. The lock is held."""
        await self._stop_daemons()
        await self._start_daemons()

    async def release_fans(self) -> None:
        """Give the fans back at once, before anything else stops: the first thing done at SIGTERM.

        The daemons and the gateway may take STOP_TIMEOUT and KILL_WAIT_S
        each to stop, and Docker kills the container after its stop grace
        period: the fans must not wait for them. hddfancontrol only measures
        (--fan-cmd /bin/true), so nothing else writes them meanwhile. A PWM
        test is cancelled first (its outputs given back), and manual control
        ends; restore_fan_settings is respected as at any final stop. The
        fans that a killed run left are given back too when start(), which
        does it, has not come yet: it waits for the first sensor scan, and
        nobody would drive them any more. From here on nothing starts
        again: changes answer Busy. An error of the test or of a watch is
        raised only once the fans were given back, and a change that still
        has the lock after RELEASE_WAIT_S is not waited for: it takes no fan
        any more, and stop() comes after it.
        """
        self.closing = True
        try:
            await self.cancel_pwm_test()
            await self._stop_watches()
        finally:
            try:
                async with asyncio.timeout(RELEASE_WAIT_S):
                    await self._lock.acquire()
                locked = True
            except TimeoutError:
                locked = False
            try:
                # As the settings in force say: a save under way may have changed it since the control was started.
                left = self.fans.mode in ("curve", "auto") and not self.settings.restore_fan_settings
                await self.fans.stop(leave=left)
                if self._leftovers:
                    self._give_back_leftovers()
            finally:
                if locked:
                    self._lock.release()
            self._log("Stopping: the fans are " + ("left at full speed" if left else "given back"))

    async def stop(self) -> None:
        """Stop everything, the PWM test too. Used when the container stops."""
        try:
            await self.cancel_pwm_test()
            await self._stop_watches()
        finally:
            async with self._lock:
                await self._stop_daemons(final=True)

    async def _stop_watches(self) -> None:
        """Stop the watch of manual control and the looks for missing fan chips and for drives that do not answer."""
        for task in (self._manual_watch, self._place_watch, self._answer_watch):
            if task is not None:
                await cancel_and_wait(task)
        self._place_watch = self._answer_watch = None

    async def restart(self) -> None:
        """Restart with the settings in force, and with every drive: one that did not answer may have been seen to."""
        async with self._lock:
            self._refuse_during_test()
            self._silent, self._ask_pause, self._ask_all_at = frozenset(), ASK_AGAIN_S, 0.0
            await self._restart()

    async def apply(self, settings: Settings, revision: int | None = None, backup: bool = False) -> Settings:
        """Save new settings and restart with them. Return them as they are saved, with the fans in the same order.

        revision is that of the settings they were made from, when it is
        known (the page sends it): their paths are then followed to where
        the fans and sensors are now. With backup, they are of another day or
        of another host, and the chip saved with each fan and sensor says
        whose path it was: they are looked for on it, and one whose chip is
        not here is missing, as after a boot, never at the output of another.
        """
        async with self._lock:
            self._refuse_during_test()
            # A chip that changed number since the last look: the fans in force take their names along first,
            # or a name would stay at a path that is another chip's now.
            if backup and await self._look_again():
                # And they start again there: the backup may still be refused, and no later look would find anything new.
                await self._restart()
            settings = self._renamed(settings, revision)
            # The chip of a fan is the host's to say: one sent with the settings (the page never
            # sends it) could only hide a fan from control. _placed finds the real one.
            # A fan of the settings in force keeps the chip the host gave it, whatever is at its path
            # now: a chip that is gone leaves it missing, and one that changed number is followed.
            # Without its chip, a missing fan would be one the host does not know (unknown_pwm), and
            # nothing could be saved until the chip is back or the fan is taken out, with its values.
            # The same for an extra sensor: without its chip, it could never be found again.
            # Only those of a backup say where it is: they are of the host that wrote it.
            fans = {pwm.path: pwm.chip for pwm in self.settings.pwms}
            sensors = {hwmon.path: hwmon.chip for hwmon in self.settings.hwmons}
            sent = replace(
                settings,
                pwms=tuple(replace(pwm, chip=(pwm.chip if backup else None) or fans.get(pwm.path)) for pwm in settings.pwms),
                hwmons=tuple(
                    replace(hwmon, chip=(hwmon.chip if backup else None) or sensors.get(hwmon.path))
                    for hwmon in settings.hwmons
                ),
            )
            settings, missing, lost, away = await self._place(sent, with_labels=not backup)
            if problems := await self._host_problems(settings):
                raise SettingsError(problems)
            await asyncio.to_thread(self.store.save, settings)
            self.source = SOURCE_FILE
            # The paths of a backup are not those a page may still have in its form: they are no moves to follow.
            self._put_in_force(settings if backup else sent, settings, missing, lost, away)
            self._log("Backup imported, restarting" if backup else "Settings saved, restarting")
            await self._restart()
            return settings

    async def set_monitor_drives(self, change: Callable[[tuple[str, ...]], tuple[str, ...]]) -> None:
        """Save a new list of monitored drives, restarting nothing (a drive archived, restored or deleted).

        change(drives) makes it from the one in force when its turn comes:
        settings that are being saved just now may have another. Raises
        SettingsError for a list that from_dict refuses.
        Only the monitor reads monitor_drives (SMART, self-tests, the missing
        drive alert): hddfancontrol and the fans never see it, so they run on.
        Refused once the web UI is stopping, and while
        settings.json is broken (SettingsBroken): the settings in force are
        then the environment's, and saving them would overwrite the file the
        user can still fix.
        """
        async with self._lock:
            if self.closing:
                raise Busy("The web UI is stopping")
            if self.store.error is not None:
                raise SettingsBroken("The saved settings cannot be used")
            drives = list(change(self.settings.monitor_drives))
            settings = from_dict({**self.settings.to_dict(), "monitor_drives": drives})
            await asyncio.to_thread(self.store.save, settings)
            self.settings, self.source = settings, SOURCE_FILE

    async def reset(self) -> None:
        """Go back to the settings of the environment and restart."""
        async with self._lock:
            self._refuse_during_test()
            # The file goes once nothing else can fail: else what is in force would be neither the file's nor the variables'.
            placed, *gone = await self._place((await asyncio.to_thread(self.store.from_env))[0])
            settings, self.source = await asyncio.to_thread(self.store.reset)
            await self._keep_place(settings, placed)
            self._put_in_force(settings, placed, *gone)
            self._log("Saved settings deleted, using the environment variables")
            await self._restart()

    async def set_manual(self, enabled: bool) -> None:
        """Enter or leave manual control. It is never saved: a restart leaves it."""
        async with self._lock:
            self._refuse_during_test()
            if enabled == self.manual:
                return
            if enabled and self.read_only:
                raise ReadOnly("/sys is read only")
            self.manual = enabled
            if enabled:
                self.touch_manual()
                if self._manual_watch is None or self._manual_watch.done():
                    self._manual_watch = asyncio.create_task(self._watch_manual(), name="manual-watch")
            else:
                self._log("Manual control over, the fans go back to automatic control")
            await self._restart()

    def touch_manual(self) -> None:
        """A web page is open: manual control may go on."""
        self._manual_seen = time.monotonic()

    async def _watch_manual(self) -> None:
        """Leave manual control when no web page has been seen for a while."""
        while self.manual:
            await asyncio.sleep(self._manual_watch_period)
            if self.manual and time.monotonic() - self._manual_seen > self._manual_timeout:
                self._log(f"No web page open for {self._manual_timeout:.0f} s: leaving manual control")
                try:
                    await self.set_manual(False)
                except Busy:
                    # A PWM test runs; try again once it is over.
                    continue
                except Exception as err:  # manual control is over all the same; _watch_place starts what did not start
                    self._log(f"ERROR: cannot go back to automatic control, trying again (HFC-210): {err!r}")

    def set_pwm(self, path: str, value: int) -> None:
        """Set any PWM output of the host in manual control, to find out which fan it drives.

        Each output touched gets its mode and value back when manual control ends.
        """
        if not self.manual:
            raise Busy("Not in manual control")
        self.touch_manual()
        try:
            self.fans.set_manual(path, value)
        except NotManual as err:
            # Manual control is starting (or ending): the controller does not run it right now.
            raise Busy(str(err)) from err

    def _refuse_during_test(self) -> None:
        """Raise Busy while a PWM test runs, or once the web UI is stopping."""
        if self.closing:
            raise Busy("The web UI is stopping")
        if self.test.running:
            raise Busy("A PWM test is running")

    async def start_pwm_test(self, paths: list[str], drives: Sequence[str] = ()) -> None:
        """Stop everything and test these PWM outputs one after the other, with an eye on the temperatures of the drives.

        Those are the drives given, else those of the settings. The guided
        setup gives the ones that are ticked in it: at a first setup the
        settings have none yet, and nobody would watch the test.
        """
        if self.read_only:
            raise ReadOnly("/sys is read only")
        async with self._lock:
            self._refuse_during_test()
            await self._stop_daemons()
            await self._look_again()
            self._test_drives = tuple(drives)
            # hddfancontrol keeps measuring (it never writes a fan this way), so the test can be watched.
            if (settings := self._tested_with()).drives:
                await self._start_measuring(settings)
            self._refuse_during_test()  # the web UI may be stopping since: release_fans waits only so long
            self.test = PwmTestState(running=True, paths=list(paths), started_at=datetime.now(UTC).isoformat())
            self._test_task = asyncio.create_task(self._run_pwm_test(list(paths)), name="pwm-test")

    def _tested_with(self) -> Settings:
        """The settings during a PWM test: with the drives that its start named, when it named any, measured often."""
        return _watched(replace(self.settings, drives=self._test_drives) if self._test_drives else self.settings)

    async def cancel_pwm_test(self) -> None:
        """Stop the PWM test, if one runs. Everything starts again."""
        task = self._test_task
        if task is not None and not task.done():
            await cancel_and_wait(task)

    async def _test_one(self, path: str, log: Callable[[str], None]) -> None:
        """Run 'hddfancontrol pwm-test' on one PWM output and keep its result."""
        log(f"Testing {path}. The fan stops and starts several times; this takes a few minutes.")
        result: dict[str, Any] = {"status": "running"}
        self.test.results[path] = result
        cause = ""  # the last words of a program that ends with an error
        try:
            # On the event loop, as at every start of the control: in a thread, which no cancel can stop, it could come
            # after the outputs of a test cancelled now were given back.
            self.fans.writer.take(path)
        except OSError as err:
            log(f"Cannot put {path} in manual mode (HFC-228): {err}")
            result.update(status="failed", error=str(err))
            return

        def watch(text: str) -> None:
            nonlocal cause
            log(text)
            if text.startswith("Error: ") or (cause and text.strip() not in ("", "Caused by:")):
                cause = text.removeprefix("Error: ").strip()
            if match := _THRESHOLDS.search(text):
                result.update(status="done", start=int(match.group(1)), stop=int(match.group(2)))
            elif match := _TEST_FAILED.search(text):
                result.update(status="failed", error=match.group(1))
            for said, code in _TEST_REASONS.items():
                if said in text:
                    result["reason"] = code
            if _NONE_FITS in text:
                result["reason"] = self._why_none_fits(path)

        try:
            proc = await start_program(
                self.hddfancontrol.binary,
                "-v",
                "INFO",
                "pwm-test",
                "--pwm",
                path,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
            )
        except OSError as err:
            log(f"Cannot start {self.hddfancontrol.binary} (HFC-109): {err}")
            result.update(status="failed", error=str(err))
            return
        try:
            await _pump(proc, watch)
            code = await proc.wait()
        finally:
            await asyncio.shield(_terminate(proc))
        if result["status"] == "running":
            result.update(status="failed", error=cause or f"exit code {code}")

    def _why_none_fits(self, path: str) -> str:
        """Which of _TEST_REASONS it is when no speed sensor of the chip stops and starts with an output.

        hddfancontrol has just had the output at 0 or at full speed. The
        sensor of the same number turns at both, or at neither: else it
        would be the one. So its speed of now tells.
        """
        rpm = None if self.hardware is None else self.hardware.rpm(path)
        return "no_speed" if rpm is None else "never_stops" if rpm else "not_moving"

    async def _run_pwm_test(self, paths: list[str]) -> None:
        """Test each path, then start everything again however the test ends."""

        def log(text: str) -> None:
            self.logs.add(SOURCE_PWM_TEST, text)

        task = asyncio.current_task()
        watch = asyncio.create_task(self._watch_test(task, log), name="pwm-test-watch") if task is not None else None
        try:
            for path in paths:
                self.test.current = path
                try:
                    async with asyncio.timeout(PWM_TEST_MAX_S):
                        await self._test_one(path, log)
                except TimeoutError:
                    log(f"The test of {path} took longer than {PWM_TEST_MAX_S / 60:g} minutes: stopped (HFC-224)")
                    self.test.results[path].update(status="failed", error="timeout", reason="timeout")
                except Exception as err:  # one that nobody expects: this output failed, the others are tested
                    log(f"ERROR: the test of {path} failed (HFC-228): {err!r}")
                    self.test.results[path].update(status="failed", error=repr(err))
        except asyncio.CancelledError:
            for result in self.test.results.values():
                if result["status"] == "running":
                    result.update(status="cancelled")
            log("PWM test cancelled")
            raise
        finally:
            try:
                if watch is not None:
                    await asyncio.shield(cancel_and_wait(watch))
            except Exception as err:  # the outputs must be given back whatever the watch did
                log(f"ERROR: the watch of the PWM test failed (HFC-227): {err!r}")
            finally:
                # Also after a cancel that came while waiting for the watch (Cancel, or the stop, as the test ends).
                await asyncio.shield(self._after_test(log))

    async def _watch_test(self, task: asyncio.Task[Any], log: Callable[[str], None]) -> None:
        """Cancel the PWM test when a drive reaches its ceiling (drive_ceiling) or the temperatures stop coming in.

        The test stops and starts the fans for minutes. hddfancontrol keeps
        measuring meanwhile, and this reads its samples every interval, with
        the checks of manual control. But the maximum of the settings does
        not count: drives that are over it, for want of a control of the
        fans, are a reason to measure these, and no drive gets much warmer
        in the minutes of a test. Without drives there is nothing to watch:
        only the time limit of each output holds.
        """
        # No maximum is over that of an NVMe drive: what is left is the ceiling of each.
        settings = replace(self._measured(self._tested_with()), drive_temp_max=NVME_CEILING, drive_limits={})
        if not settings.drives:
            log("WARNING: no drive is set, so the drive temperatures are not watched during the test (HFC-218)")
            return
        interval = float(settings.interval_s)
        temps = DriveTemps(NULL_HOLD_INTERVALS * interval)
        started = time.monotonic()
        stale_after = max(3 * interval, PWM_TEST_STALE_MIN_S)
        while True:
            await asyncio.sleep(interval)
            try:
                reason, hottest = self.fans.watch_drives(settings, temps, started, stale_after)
            except Exception as err:  # when in doubt the test stops: the fans go back to their control
                log(f"ERROR: the drive temperatures cannot be watched ({err!r}): the PWM test stops (HFC-227)")
                self.test.stopped_by = PWM_TEST_STOPPED_ERROR
                task.cancel()
                return
            if reason is None:
                continue
            if reason == SAFETY_HOT:
                log(f"WARNING: a drive is at {hottest:g} °C: the PWM test stops, the fans go back to their control (HFC-225)")
            else:
                log("WARNING: no recent drive temperature: the PWM test stops, the fans go back to their control (HFC-226)")
            self.test.stopped_by = reason
            task.cancel()
            return

    async def _after_test(self, log: Callable[[str], None]) -> None:
        """Give the outputs back, then start everything again, holding the lock.

        Until the lock is held the test still counts as running, so a
        restart or new settings cannot start the daemons at the same time.
        The outputs do not wait for it: whoever has it (start(), when the
        test began before it) may be waiting for a disk that does not answer.
        After an error the test is over all the same, or every change would
        answer Busy for good: _watch_place then gives back what is left and
        starts everything (or start(), when the test began before it).
        """
        with contextlib.suppress(Exception):  # tried again below
            # hddfancontrol pwm-test leaves the outputs in manual mode at its
            # last value: give each one back the mode and value it had.
            self.fans.writer.restore()
        try:
            async with self._lock:
                try:
                    self.fans.writer.restore()  # what is left, after an error
                    # Not done yet when the test began before start() (during the first sensor scan).
                    self._give_back_leftovers()
                    await self.hddfancontrol.stop()  # it measured for the watch; _start_daemons starts it again
                finally:
                    self.test.running = False
                    self.test.current = None
                    self.test.finished_at = datetime.now(UTC).isoformat()
                log("PWM test over, starting again")
                await self._start_daemons()
        except Exception as err:  # nobody waits for the end of the test, to be told
            log(f"ERROR: cannot start again after the PWM test, trying again (HFC-210): {err!r}")

    def status(self) -> dict[str, Any]:
        """Return the state of everything as JSON-ready data."""
        test = self.test
        return {
            "mode": self.mode,
            "read_only": self.read_only,
            "missing_pwms": self.missing_pwms,
            "missing_hwmons": self.missing_hwmons,
            "missing_drives": self.missing_drives,
            "leave_out": self._leave_out,
            "control_mode": self.settings.control_mode,
            "manual": self.manual,
            "settings_source": self.source,
            "settings_revision": self.revision,
            "settings_error": None if self.store.error is None else self.store.error.problems,
            "settings_unusable": self.store.unusable,
            "daemons": {
                SOURCE_HDDFANCONTROL: self.hddfancontrol.status(),
                SOURCE_HDIDLE: self.hdidle.status(),
            },
            "fans": self.fans.status(),
            "pwm_test": {
                "running": test.running,
                "paths": test.paths,
                "current": test.current,
                "results": test.results,
                "started_at": test.started_at,
                "finished_at": test.finished_at,
                "stopped_by": test.stopped_by,
            },
        }
