"""The simulated host with the rest of the core on it: the real Monitor, Alerts and History, SMART and a server of messages.

An alert is the end of a long chain: a sample or a reading of a drive, two
loops, threads, a database, a clock that may be wrong, a server. The other
tests look at each link; here they all work together for half a day on the
host of simulation.py, while the same random generator breaks it. The rules
(ALERT_RULES) ask, from what the simulation itself knows of the host, that
whatever is wrong has its alert within minutes and that what is over has
none, that what was taken note of stays so, and that each message arrives:
once, and at night only when somebody has to get up for it.

    python -m tests.alert_simulation                      some lives, one line each
    python -m tests.alert_simulation 100-200 --hours 24   a longer search, after a change to the alerts or to the monitor
    python -m tests.alert_simulation 123 -v               one life, with everything that happens in it
    python -m tests.alert_simulation 1 --broken noted     the same with the code broken on purpose (BREAKS)

The rules of the fan control are checked here too: nothing that the monitor
does may get in its way. How it all works, and how to add to it, is in
simulation.py.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import random
import re
import sqlite3
import sys
import time
import types
from collections import Counter
from collections.abc import Callable, Coroutine, Iterator
from pathlib import Path
from typing import Any, NamedTuple

from hddfancontrol_webui import alerts as alerts_module
from hddfancontrol_webui import history as history_module
from hddfancontrol_webui import monitor as monitor_module
from hddfancontrol_webui.alerts import (
    KIND_DRIVE_MISSING,
    KIND_FAN_DRIVE_LEFT_OUT,
    KIND_FAN_DRIVE_MISSING,
    KIND_SMART_ERROR,
    KIND_SMART_FAILING,
    KIND_SMART_WARNING,
    NOTE_GRACE_S,
    RETRY_MAX_S,
    RETRY_S,
    UNSURE_TRIES,
    URGENT_KINDS,
    Alerts,
)
from hddfancontrol_webui.const import PLACE_PERIOD, RECORD_PERIOD
from hddfancontrol_webui.cron import parse
from hddfancontrol_webui.hardware import Hardware
from hddfancontrol_webui.history import History
from hddfancontrol_webui.monitor import (
    FAN_STALL_SECONDS,
    FAN_WRITE_SECONDS,
    HOT_HYSTERESIS,
    LATE_SECONDS,
    SELFTEST_POLL,
    SMART_CHECK_PERIOD,
    Monitor,
)
from hddfancontrol_webui.notify import NotifyError
from hddfancontrol_webui.settings import NOTIFY_LANGUAGES, Settings, from_dict
from tests.simulation import (
    _DICE,
    BY_ID,
    DRIVES,
    FAULT,
    LOOK_PERIOD,
    Core,
    Host,
    Life,
    NoThread,
    Output,
    Programs,
    Rules,
    Simulation,
    Story,
    _limit,
    _nothing,
)

KERNEL = {by_id: kernel for kernel, by_id in BY_ID.items()}
# The outputs whose fan has a speed sensor.
FANS = tuple(Output(chip, f"pwm{number}") for chip, count in (("nct", 3), ("it87", 2)) for number in range(1, count + 1))
# Two looks of the monitor, with the waits for its threads.
SLACK = 2 * RECORD_PERIOD + 45
# How long after a run of a schedule it is judged: the monitor looks every minute, and drives are read one after the other.
RUN_SPAN = 200.0
# Where the messages go: nobody has such a name (RFC 2606), should one ever leave.
ADDRESS = "https://ntfy.invalid/"
# As in Rome, without a need for its file: the lives are in local time, some of them around a change of the hour.
TIME_ZONE = "CET-1CEST,M3.5.0,M10.5.0/3"
# The day on which a life begins, from the first of the year: that one, the last but one of February, and the eve of the two
# days that have 23 and 25 hours.
DAYS = (0.0, 57.0, 86.5, 296.5)
# The methods of History that write to the disk, which fail when that is full.
WRITES = (
    "flush",
    "save_smart",
    "record_smart",
    "forget_smart",
    "rename_smart",
    "remember_ids",
    "save_note",
    "delete_notes",
    "set_meta",
    "purge",
    "archive",
    "unarchive",
    "forget_drive",
)
# What a drive says of itself for a moment, and the code that reads it does not expect.
ODD = "an answer that nobody expects"
# Why a job of the monitor may fail: the reasons that the simulation makes. Any other one is a mistake in the code.
MADE = re.compile(r"can't start new thread|disk is full|disk does not answer|No space left|" + f"{ODD}|{FAULT}")
# For a rule: nothing can be said now.
UNKNOWN = object()


# ---------------------------
#   SelfTest
# ---------------------------
class SelfTest(NamedTuple):
    """A SMART self-test that a drive was told to run."""

    kind: str
    begin: float
    end: float
    kept: bool  # whether /config could take that it began


# ---------------------------
#   Start
# ---------------------------
class Start(NamedTuple):
    """The start of a self-test, or a try that is not made again."""

    at: float
    device: str
    kind: str


# ---------------------------
#   Reading
# ---------------------------
class Reading(NamedTuple):
    """The last SMART reading of a drive that said something: when, what, and whether /config could take it."""

    at: float
    status: str
    kept: bool


# ---------------------------
#   Sent
# ---------------------------
class Sent(NamedTuple):
    """A message that the server has."""

    at: float
    wall: float
    text: str
    answered: bool  # whether the web UI knows


# ---------------------------
#   Asked
# ---------------------------
class Asked(NamedTuple):
    """A message that the alerts wanted to send."""

    at: float
    kind: str
    text: str
    wakes: bool  # whether it goes out in the quiet hours too


# ---------------------------
#   Run
# ---------------------------
class Run(NamedTuple):
    """A minute that a schedule of the settings names."""

    name: str
    stamp: int  # on the wall
    at: float


# ---------------------------
#   World
# ---------------------------
class World:
    """What is around the web UI besides the host: what the drives say of themselves, and the server of the messages."""

    def __init__(self, host: Host, rng: random.Random, story: Story) -> None:
        """Begin with everything well."""
        self.host, self._rng, self._story = host, rng, story
        self.health = dict.fromkeys(DRIVES, ("ok", 0))  # what SMART says of a drive, and how many errors it counted
        self.odd_until = dict.fromkeys(DRIVES, 0.0)  # until when its answers are ODD
        self.tests: dict[str, SelfTest] = {}  # the last self-test of each drive, by its kernel name
        self.starts: list[Start] = []
        self.stuck: set[Output] = set()  # the fans that do not turn
        self.rpm: dict[Output, int] = {}  # how fast each fan turns, as its chip says
        self.readings: dict[str, tuple[float, str]] = {}  # the last one of each drive, by its path: when, and what it said
        # What the server did last instead of its work, and until when: down, refuses (as with a wrong address), or cuts (it
        # has the message, and closes the connection without a word).
        self.trouble, self.trouble_ends = "", 0.0
        self.sent: list[Sent] = []
        self.refused: list[Sent] = []  # nobody tries these again

    @property
    def server(self) -> str:
        """What the server does now, instead of its work; nothing when it works."""
        return self.trouble if self.host.clock.now < self.trouble_ends else ""

    async def send(self, _url: str, _format: str, text: str, _urgent: bool) -> None:
        """Stand in for notify.send."""
        await asyncio.sleep(self._rng.choice((0.05, 0.3, 2)))
        if self.server == "down":
            raise NotifyError("cannot connect", again=True)
        if self.server == "refuses":
            self.refused.append(Sent(self.host.clock.now, self.host.clock.wall(), text, True))
            raise NotifyError("HTTP 403")
        cut = self.server == "cuts"
        self.sent.append(Sent(self.host.clock.now, self.host.clock.wall(), text, not cut))
        self._story.tell(f"  the server has: {text!r}"[:200])
        if cut:
            raise NotifyError("the connection was closed", again=True, unsure=True)

    def _answers(self, kernel: str) -> bool:
        """Whether a drive is there and answers."""
        return kernel not in self.host.away | self.host.muted()

    async def read_smart(self, device: str) -> dict[str, Any]:
        """Stand in for smart.read_smart."""
        kernel = KERNEL[device]
        try:
            data = await self._read(kernel)
        except (NoThread, ValueError):
            self.readings[device] = (self.host.clock.now, "error")
            raise
        self.readings[device] = (self.host.clock.now, data["status"])
        return data

    async def _read(self, kernel: str) -> dict[str, Any]:
        """What smartctl gives for a drive."""
        self.host.start_thread(self._rng)
        await asyncio.sleep(self._rng.choice((0.2, 1, 4)))
        if self.host.clock.now < self.odd_until[kernel]:
            raise ValueError(ODD)
        if not self._answers(kernel):
            return {"status": "error", "messages": ["No answer"]}
        if kernel in self.host.asleep:
            return {"status": "standby"}
        status, errors = self.health[kernel]
        test = self.tests.get(kernel)
        return {
            "status": status,
            "model": "MODEL",
            "temperature": round(self.host.temps[kernel]),
            "warnings": ["pending_sectors"] if status == "warning" else [],
            "pending_sectors": errors,
            "testing": test is not None and self.host.clock.now < test.end,
            "attributes": [],
            "messages": [],
        }

    async def start_selftest(self, device: str, kind: str) -> dict[str, Any]:
        """Stand in for smart.start_selftest."""
        self.host.start_thread(self._rng)
        await asyncio.sleep(0.3)
        kernel, now = KERNEL[device], self.host.clock.now
        if now < self.odd_until[kernel]:
            raise ValueError(ODD)
        if kernel in self.host.asleep and self._answers(kernel):
            return {"status": "standby"}  # tried again a minute later
        self.starts.append(Start(now, device, kind))
        if not self._answers(kernel):
            return {"status": "error", "messages": ["No answer"]}
        kept = max(self.host.config_full_until, self.host.disk_hangs_until) < now
        lasts = self._rng.choice((120, 600)) if kind == "short" else 2 * 3600
        self.tests[kernel] = SelfTest(kind, now, now + lasts, kept)
        return {"status": "started"}

    def turn(self) -> None:
        """Every fan turns as its output says, but for the stuck ones."""
        for output in FANS:
            value = int(self.host.read(output) or 0)
            rpm = 200 + 6 * value if output not in self.stuck and value >= 20 else 0
            if rpm != self.rpm.get(output):
                Path(self.host.folder(output.chip), f"fan{output.file[3:]}_input").write_text(f"{rpm}\n")
                self.rpm[output] = rpm


# ---------------------------
#   AlertCore
# ---------------------------
class AlertCore(Core):
    """A run of the web UI with its monitor, its alerts and its history, built as __main__ does."""

    def __init__(self, host: Host, programs: Programs, story: Story, world: World) -> None:
        """Build it, with nothing started."""
        super().__init__(host, programs, story)
        sup, logs, clock = self.sup, self.sup.logs, host.clock
        self.monitoring: float | None = None  # since when the monitor runs
        self.asked: list[Asked] = []
        self.rounds: list[tuple[float, bool]] = []  # when all drives were read, and whether for their schedule or for the page
        self.failures: list[str] = []  # of the jobs of the monitor, since the last look of the rules
        add = logs.add

        def adding(source: str, text: str) -> None:
            add(source, text)
            if "failed, trying again" in text:
                self.failures.append(text)

        logs.add = adding
        self.history = History(host.config / "history.db")
        self.alerts = Alerts(
            lambda: sup.settings,
            lambda text: logs.add("alerts", text),
            world.send,
            self.history,
            clock.wall,
            lambda: clock.now + clock.slept,
            lambda: clock.now,
        )
        self.monitor = Monitor(
            self.history,
            self.temp_log,
            self.hardware,
            lambda: sup.settings,
            world.read_smart,
            lambda text: logs.add("temps", text),
            alerts=self.alerts,
            status=sup.status,
            labels=self.labels.all,
            selftest=world.start_selftest,
            settings_ok=lambda: sup.store.error is None,
            sensors=lambda: len(sup.sensors),
            keep_awake=self._keep_awake,
        )
        self._watch_messages()

    def _watch_messages(self) -> None:
        """Note what the alerts ask to send, and when the monitor reads all the drives."""
        clock, notify, refresh = self.host.clock, self.alerts._notify, self.monitor.refresh_smart

        def asking(settings: Settings, kind: str, text: str, urgent: bool) -> None:
            if settings.notify_url:
                self.asked.append(Asked(clock.now, kind, text, urgent and kind in URGENT_KINDS))
            notify(settings, kind, text, urgent)

        async def refreshing() -> dict[str, dict[str, Any]]:
            task = asyncio.current_task()
            self.rounds.append((clock.now, task is not None and task.get_name() == "smart"))
            return await refresh()

        self.alerts._notify, self.monitor.refresh_smart = asking, refreshing  # type: ignore[method-assign]

    async def _keep_awake(self, drives: frozenset[str]) -> None:
        """What the monitor asks of the supervisor, which the rule spin_down of the fan control checks."""
        self.selftests = drives
        await self.sup.keep_awake(drives)

    def start_monitor(self) -> None:
        """Start the monitor."""
        self.monitor.start()
        self.monitoring = self.host.clock.now

    async def stop(self) -> None:
        """Stop the monitor and the alerts, then the rest."""
        await self.monitor.stop()
        await self.alerts.stop()
        await super().stop()
        with contextlib.suppress(sqlite3.Error):
            self.history.close()


# ---------------------------
#   AlertRules
# ---------------------------
class AlertRules(Rules):
    """What must hold of the alerts at every moment, besides the rules of the fan control."""

    core: AlertCore

    def __init__(self, host: Host, programs: Programs, story: Story, world: World) -> None:
        """Judge this host."""
        super().__init__(host, programs, story)
        self.world = world
        self.notes: dict[str, str] = {}  # the alerts that somebody took note of, with their signature then
        self._read: dict[str, Reading] = {}
        self._wall = 0.0  # the time on the wall at the last look
        self._peaks: list[float] = []  # the times on the wall from which the clock was set back

    def begin(self, core: Core) -> None:
        """Judge this run from now on."""
        super().begin(core)
        self._since: dict[str, tuple[Any, float]] = {}  # what each thing that a rule looks at is, and since when
        self._revision, self._settled = -1, self.now  # of the settings, and when they last changed
        self._nowhere = self.now  # when the messages last had no address
        self._turned: Counter[Output] = Counter()  # for how long each fan of the settings was seen turning
        self._minute = 0
        self._runs: list[Run] = []  # of the schedules, still to be judged
        self._back: set[str] = set()  # the notes whose alert was on in this run
        self._first = self._seen = len(self.world.sent)  # the first message of this run, and the first not yet looked at
        self._waiting: dict[int, Asked] = {}  # the messages that did not arrive yet, by their place among those asked for
        self._stuck = self.now  # when the oldest one was asked for that waited for the server as it last did not work
        self._asked = 0  # how many of those asked for were looked at
        # A reading that came after the last look at the run before may have been saved or not: nothing is known then.
        self._read = {device: old for device, old in self._read.items() if old.kept and not self._newer(device, old)}

    def look(self) -> None:
        """Check every rule now."""
        super().look()
        if self.sup.closing:
            return
        self._note_readings()  # the page may ask for one before the monitor starts
        if self.core.monitoring is None:
            return
        self._note_settings()
        self._note_time()
        # Since when nothing keeps the monitor from its work.
        self._calm = max(self.core.monitoring, self._settled, self.host.threads_end, self.host.clock.changed)
        self._active = self.core.alerts.active
        for rule in ALERT_RULES:
            self._judge(rule, getattr(self, rule)())

    def _note_settings(self) -> None:
        """Note when the settings change, and when they have no address for the messages."""
        if self.sup.revision != self._revision:
            self._revision, self._settled = self.sup.revision, self.now
        if not self.sup.settings.notify_url:
            self._nowhere = self.now

    def _note_time(self) -> None:
        """Note when the clock is set back, and the runs of the schedules as their minutes come.

        Not those of an hour that the end of summer time gives twice: either
        of the two will do.
        """
        wall = self.host.clock.wall()
        if wall < self._wall:
            self._peaks.append(self._wall)
        self._wall = wall
        if (minute := int(wall // 60)) == self._minute:
            return
        self._minute, stamp = minute, 60 * minute
        if time.localtime(stamp)[:5] in (time.localtime(stamp - 3600)[:5], time.localtime(stamp + 3600)[:5]):
            return
        for name in ("smart_schedule", "notify_summary", "selftest_short", "selftest_long"):
            if (expression := getattr(self.sup.settings, name)) and parse(expression).matches(stamp):
                self._runs.append(Run(name, stamp, self.now))

    def _newer(self, device: str, noted: Reading | None) -> bool:
        """Whether a drive said something after what is noted; one that sleeps says nothing new, but that it answers."""
        at, status = self.world.readings[device]
        if status == "standby" and (noted is None or noted.status != "error"):
            return False
        return noted is None or noted.at < at

    def _note_readings(self) -> None:
        """Note what the monitored drives said of themselves."""
        monitored = self.sup.settings.monitor_drives
        unsaved = max(self.host.config_full_until, self.host.disk_hangs_until)
        for device, (at, status) in self.world.readings.items():
            if self.now - at <= LOOK_PERIOD and self._newer(device, self._read.get(device)):
                self._read[device] = Reading(at, status, unsaved < at)
                if at < self.host.threads_fail_until:
                    del self._read[device]  # it may be lost, without a thread to keep it
        self._read = {device: reading for device, reading in self._read.items() if device in monitored}

    def _lasted(self, about: str, now: Any) -> float:
        """For how long something has been as it is now."""
        what, since = self._since.get(about, (None, 0.0))
        if about not in self._since or what != now:
            self._since[about], since = (now, self.now), self.now
        return self.now - since

    def _agree(self, about: str, right: Any, told: Any, after: float, since: float = 0.0) -> Iterator[str | None]:
        """An alert is as it should be, once neither has changed for long enough, with nothing in the way.

        What is wrong for a second between two looks of the rules is still
        an alert until the next look of the monitor.
        """
        lasted = min(self._lasted(about, (right, told)), self.now - max(self._calm, since))
        if right is not UNKNOWN and lasted > after:
            yield None if told == right else f"{about}: {right} for {lasted:.0f} s, and the alerts say {told}"

    # What is wrong with the drives and the fans.

    def told_hot(self) -> Iterator[str | None]:
        """A drive at its maximum has an alert, and one that is well under it has none."""
        settings = self.sup.settings
        span = SLACK + 2 * settings.interval_s
        begin, pid = self.now - span, self.sup.hddfancontrol.pid
        samples = [sample.drives for sample in self.programs.samples if sample.pid == pid and sample.at > begin]
        for kernel, device in BY_ID.items():
            temps, limit, hot = [drives.get(kernel) for drives in samples], _limit(settings, kernel), UNKNOWN
            if device in settings.drives and len(temps) >= 3 and None not in temps and self.host.log_hangs_until < begin:
                hot = True if min(temps) >= limit else False if max(temps) < limit - HOT_HYSTERESIS else UNKNOWN
            yield from self._agree(f"{kernel} hot", hot, f"hot:{device}" in self._active, span)

    def told_gone(self) -> Iterator[str | None]:
        """A drive that is not there any more has the alert for what it was used for, and one that is there has none."""
        settings, away = self.sup.settings, self.host.away
        followed = {KERNEL[device] for device in settings.drives} if settings.complete else set()
        # With LEAVE_OUT_DEAD_DRIVES one that is there and does not answer may count as gone, until some time after. During
        # a PWM test the supervisor does not look for those that are back.
        doubtful = self.host.muted() | self._asked_later() if self.host.leave_out else set()
        if self.sup.test.running:
            doubtful = followed
        for kernel, device in BY_ID.items():
            right: Any = None
            if len(away) == len(DRIVES) or (kernel in followed & doubtful and kernel not in away):
                right = UNKNOWN  # a /dev without any drive says nothing about them
            elif kernel in away and kernel in followed:
                others = followed - away
                right = KIND_FAN_DRIVE_LEFT_OUT if self.host.leave_out and others else KIND_FAN_DRIVE_MISSING
                right = UNKNOWN if others and others <= doubtful else right
            elif kernel in away and device in settings.monitor_drives:
                right = KIND_DRIVE_MISSING
            told = self._active.get(f"missing:{device}", {}).get("kind")
            since = self.host.drives_changed + (self._asked_within if self.host.leave_out else 0)
            since = max(since, self.core.monitoring + LATE_SECONDS)
            yield from self._agree(f"{kernel} gone", right, told, SLACK + (0 if right else PLACE_PERIOD), since)

    def told_status(self) -> Iterator[str | None]:
        """What the supervisor and the control of the fans say is wrong has an alert, as long as they say it."""
        status = self.sup.status()
        fans = status["fans"]
        safety = bool(fans["safety"] or fans["error"] or fans["auto"]["failsafe"])
        missing = {"fans_missing": bool(status["missing_pwms"]), "sensors_missing": bool(status["missing_hwmons"])}
        for key, right in {"safety": safety, **missing}.items():
            since = self.core.monitoring + (0 if key == "safety" else LATE_SECONDS)
            yield from self._agree(key, right, key in self._active, SLACK, since)

    def told_stalled(self) -> Iterator[str | None]:
        """A fan of the settings that turned, and stands still at a speed that makes it turn, has an alert; one that turns has none."""
        chosen = {self.host.output_of(pwm): pwm for pwm in self.sup.settings.pwms}
        for output in FANS:
            pwm, stalled = chosen.get(output), UNKNOWN
            if pwm is None:
                del self._turned[output]  # chosen again, it may be another fan, without a sensor
            elif self.host.path(output) == pwm.path and not self.sup.test.running:
                if self.world.rpm[output] > 0:
                    self._turned[output] += LOOK_PERIOD
                    stalled = False
                elif int(self.host.read(output) or 0) > (pwm.start + pwm.stop) / 2 + 3 and self._turned[output] > 120:
                    stalled = True
            told = pwm is not None and f"stalled:{pwm.path}" in self._active
            after = SLACK + (FAN_STALL_SECONDS if stalled is True else 0)
            yield from self._agree(f"{output} stalled", stalled, told, after, self.host.chips[output.chip].since)

    def told_unwritable(self) -> Iterator[str | None]:
        """A fan under control that takes no value has an alert, and one that takes them has none."""
        control = self.core.control
        settings = None if control is None or control.manual or self.sup.test.running else control.settings
        for pwm in self.sup.settings.pwms:
            output, refuses = self.host.output_of(pwm), UNKNOWN
            if output is None:
                continue
            if settings is not None and pwm in settings.pwms and self.host.path(output) == pwm.path:
                file = f"{self.host.folder(output.chip)}/{output.file}"
                if not os.access(file, os.W_OK):
                    refuses = True
                elif self.host.usable(output):  # and not only its mode refused, which is not always written
                    refuses = False
            since = max(self.core.started, self.core.faulty[1], self.host.chips[output.chip].since)
            after = 2 * self.sup.settings.interval_s + SLACK + (FAN_WRITE_SECONDS if refuses is True else 0)
            told = f"unwritable:{pwm.path}" in self._active
            yield from self._agree(f"{output} unwritable", refuses, told, after, since)

    def told_smart(self) -> Iterator[str | None]:
        """What a drive said of itself when it was last read is an alert, until it says otherwise."""
        kinds = {"failing": KIND_SMART_FAILING, "warning": KIND_SMART_WARNING, "error": KIND_SMART_ERROR}
        for kernel, device in BY_ID.items():
            reading, right = self._read.get(device), UNKNOWN
            if reading is not None and kernel not in self.host.away:
                right = kinds.get(reading.status)
            on = self._active.get(f"smart:{device}") or self._active.get(f"smart_error:{device}") or {}
            since = max(self.host.drives_changed, 0.0 if reading is None else reading.at)
            yield from self._agree(f"{kernel} by SMART", right, on.get("kind"), SLACK + 30, since)

    # What has its time.

    def _past(self, name: str) -> Iterator[Run]:
        """The runs of a schedule that can be judged now, but for those with something in the way."""
        for run in [run for run in self._runs if run.name == name and run.at < self.now - RUN_SPAN]:
            self._runs.remove(run)
            # A clock that was set back comes to minutes that had their run already.
            again = any(run.stamp <= peak <= run.stamp + 86400 for peak in self._peaks)
            if self._calm < run.at - 130 and not again:
                yield run

    def _once(self, run: Run, times: list[float], what: str) -> str | None:
        """Whether one of these times, and one only, is that of a run."""
        count = sum(run.at - 6 <= at <= run.at + RUN_SPAN - 10 for at in times)
        return None if count == 1 else f"{count} {what} at the run of {time.ctime(run.stamp)}"

    def smart_on_time(self) -> Iterator[str | None]:
        """The drives are read at each run of their schedule."""
        for run in self._past("smart_schedule"):
            yield self._once(run, [at for at, scheduled in self.core.rounds if scheduled], "readings of the drives")

    def summary_on_time(self) -> Iterator[str | None]:
        """The summary is sent at each run of its schedule."""
        for run in self._past("notify_summary"):
            if self.sup.settings.notify_url:
                yield self._once(run, [asked.at for asked in self.core.asked if asked.kind == "summary"], "summaries")

    def selftest_on_time(self) -> Iterator[str | None]:
        """Each monitored drive that is awake begins its self-tests at their runs, the long one before the short one."""
        starts = self.world.starts
        silent = self.host.asleep | self.host.away | self.host.muted()
        for kernel in DRIVES:
            self._lasted(f"{kernel} answers", kernel not in silent and self.world.odd_until[kernel] <= self.now)
        for name in ("selftest_long", "selftest_short"):
            kind = name.removeprefix("selftest_")
            for run in self._past(name):
                for device in self.sup.settings.monitor_drives:
                    answers, since = self._since[f"{KERNEL[device]} answers"]
                    # A long one of the last day is not disturbed: nor by the short one of the same minute.
                    until = run.at - 6 if kind == "long" else self.now
                    guard = any(s.device == device and s.kind == "long" and run.at - 86400 < s.at < until for s in starts)
                    if answers and since < run.at - 60 and not guard:
                        own = [start.at for start in starts if start.device == device and start.kind == kind]
                        yield self._once(run, own, f"{kind} self-tests of {KERNEL[device]}")

    def kept_awake(self) -> Iterator[str | None]:
        """A drive that runs a self-test is not spun down, which would end it; after the test it is again."""
        settings = self.sup.settings
        args = self.sup.hdidle.args if self.sup.hdidle.active else []
        for kernel, device in BY_ID.items():
            test, idle = self.world.tests.get(kernel), UNKNOWN
            if test is None or self.core.busy or device not in settings.drives or not settings.spin_down_of(device):
                continue
            # Begun in this run, or a long one that the run before could write down.
            known = test.begin > self.core.monitoring or (test.kind == "long" and test.kept)
            if self.now >= test.end:
                idle = True
            elif device in settings.monitor_drives and known and self.host.clock.changed < test.begin:
                idle = False
            # Its end is seen by a reading, and one that fails says nothing.
            mute = self.host.mute.get(kernel, (0.0, False))[0]
            since = max(self.core.started, self.host.drives_changed, self.world.odd_until[kernel], mute)
            after = SLACK + SMART_CHECK_PERIOD + (SELFTEST_POLL + 2 * SMART_CHECK_PERIOD if idle is True else 0)
            yield from self._agree(f"{kernel} spun down", idle, device in args, after, since)

    # The messages.

    def quiet_hours(self) -> Iterator[str | None]:
        """In the quiet hours nothing is sent but what needs a hand now."""
        sent, self._seen = self.world.sent[self._seen :], len(self.world.sent)
        quiet = self.sup.settings.notify_quiet
        for message in sent:
            began = max(self._settled, self.host.clock.changed)
            if quiet and began < message.at - 100 and all(parse(quiet).matches(message.wall - ago) for ago in (0, 90)):
                wakes = any(asked.wakes and asked.text in message.text for asked in self.core.asked)
                yield None if wakes else f"sent in the quiet hours: {message.text[:90]!r}"

    def delivered(self) -> Iterator[str | None]:
        """Every message arrives: at once, after the quiet hours, or when the server is back. One that it refuses did too."""
        asked_for, settings, world = self.core.asked, self.sup.settings, self.world
        self._waiting.update(enumerate(asked_for[self._asked :], self._asked))
        self._asked = len(asked_for)
        silent = bool(settings.notify_quiet) and parse(settings.notify_quiet).matches(self.host.clock.wall())
        loud = self._lasted("silent", silent)
        # They wait for the oldest one, whose next try, after a while without a server, is as far away as the first was long
        # ago (Alerts._deliver). One that was held in the quiet hours is older than its first try.
        if world.server:
            self._stuck = min((asked.at for asked in self._waiting.values()), default=self.now)
        late = 150 + min(RETRY_MAX_S, max(0.0, world.trouble_ends - self._stuck) + RETRY_S)
        for place, asked in list(self._waiting.items()):
            later = [message.text for message in world.sent[self._first :] + world.refused if message.at >= asked.at]
            # In a message of the quiet hours, which has the first lines and says that there were more; or in parts.
            if all(any(line in text or text.endswith("\n…") for text in later) for line in asked.text.split("\n")):
                del self._waiting[place]
                yield None
            elif self._nowhere >= asked.at:
                del self._waiting[place]  # it had no address meanwhile
            elif not silent and min(loud, self.now - max(asked.at, world.trouble_ends), self.now - self._calm) > late:
                del self._waiting[place]
                yield f"never delivered: {asked}"

    def once(self) -> Iterator[str | None]:
        """A message that arrived does not come again, and one whose answer was lost only a few times."""
        sent = self.world.sent[self._first :]
        if self._lasted("sent", len(sent)):
            return  # nothing new
        asked = Counter(asked.text for asked in self.core.asked)
        texts = [(re.sub(r"^\[\d\d/\d\d \d\d:\d\d\] ", "", message.text), message.answered) for message in sent]
        arrived, answered = Counter(text for text, _ in texts), Counter(text for text, told in texts if told)
        for text, times in asked.items():
            right = answered[text] <= times and arrived[text] <= UNSURE_TRIES * times
            yield None if right else f"asked for {times} times, sent {arrived[text]} times: {text!r}"

    def reminded(self) -> Iterator[str | None]:
        """An alert that lasts, and that nobody took note of, is told again every notify_repeat_h hours."""
        settings, hours = self.sup.settings, self.sup.settings.notify_repeat_h
        span = hours * 3600 + SLACK
        for key, alert in self._active.items():
            noted = key in self.core.alerts.acks
            on = self._lasted(f"{key} on", (alert["kind"], hours, noted, settings.notify_url, settings.notify_quiet))
            fine = hours and not noted and settings.notify_url and not settings.notify_quiet
            if fine and min(on, self.now - max(self._calm, self.world.trouble_ends)) > span:
                again = any(asked.kind == alert["kind"] and asked.at > self.now - span for asked in self.core.asked)
                yield None if again else f"{key} is on for {on:.0f} s, and nobody was told again"

    # What is kept.

    def noted(self) -> Iterator[str | None]:
        """What was taken note of stays so while its alert lasts and does not get worse, whatever happens to the web UI."""
        for key, signature in list(self.notes.items()):
            alert = self._active.get(key)
            if alert is None:
                if key in self._back or self.now - self.core.monitoring > NOTE_GRACE_S - SLACK:
                    del self.notes[key]
                continue
            self._back.add(key)
            if Alerts.signature(key, alert["kind"], alert["params"]) != signature:
                del self.notes[key]
                continue
            yield from self._agree(f"the note on {key}", signature, self.core.alerts.acks.get(key), 20)

    def recorded(self) -> Iterator[str | None]:
        """The temperatures get to the history."""
        settings = self.sup.settings
        wait = settings.history_write_s + 2 * settings.interval_s + SLACK
        trouble = max(self._calm, self.host.config_full_until, self.host.log_hangs_until)
        if int(self.now) % 60 >= LOOK_PERIOD or trouble > self.now - wait - 120:
            return
        # A start of hddfancontrol hides what the one before wrote last (TempLog.fence).
        pid = self.sup.hddfancontrol.pid
        samples = [s for s in self.programs.samples if s.pid == pid and trouble < s.at < self.now - wait]
        old = [s for s in samples if any(temp is not None for temp in s.drives.values())]
        if old and settings.drives:
            newest = "SELECT MAX(ts) FROM samples JOIN series ON samples.series = series.id WHERE kind = 'temp' AND ts <= ?"
            wall = self.host.clock.wall()
            with contextlib.closing(sqlite3.connect(self.host.config / "history.db")) as database:
                found = database.execute(newest, (int(wall) + 5,)).fetchone()[0] or 0
            # The monitor takes the newest sample of each look: the ones between two looks are not kept.
            late = wall - (self.now - old[-1].at) - found
            fine = late < RECORD_PERIOD + settings.interval_s + LOOK_PERIOD
            yield None if fine else f"the newest temperature of the history is {wall - found:.0f} s old"

    def jobs(self) -> Iterator[str | None]:
        """No job of the monitor fails, but for what the simulation makes."""
        failures, self.core.failures = self.core.failures, []
        yield next((failure for failure in failures if not MADE.search(failure)), None)


ALERT_RULES = (
    "told_hot",
    "told_gone",
    "told_status",
    "told_stalled",
    "told_unwritable",
    "told_smart",
    "smart_on_time",
    "summary_on_time",
    "selftest_on_time",
    "kept_awake",
    "quiet_hours",
    "delivered",
    "once",
    "reminded",
    "noted",
    "recorded",
    "jobs",
)

# What else can happen, by how often: the methods of AlertLife with these names. The self-tests are now the monitor's.
ALERT_EVENTS = {5: ("ail", "server", "note", "stick"), 3: ("heal", "loosen", "look_at_smart", "odd", "jam")}


# ---------------------------
#   AlertLife
# ---------------------------
class AlertLife(Life):
    """The life of a host whose web UI has everything but its pages."""

    dice = (
        *(event for event in _DICE if event != "selftest"),
        *(event for often, events in ALERT_EVENTS.items() for event in events for _ in range(2 * often)),
    )
    refusals = (*Life.refusals, sqlite3.Error)

    def __init__(self, seed: int, root: Path, verbose: bool = False) -> None:
        """Make the host of this seed, at a day of the year that may matter."""
        super().__init__(seed, root, verbose)
        os.environ["TZ"] = TIME_ZONE
        time.tzset()
        self.clock.base += 86400 * self.rng.choice(DAYS)
        self.world = World(self.host, random.Random(f"{seed} world"), self.story)
        self.rules: AlertRules = AlertRules(self.host, self.programs, self.story, self.world)
        self.world.turn()
        _install(self.host)

    def _new_core(self) -> AlertCore:
        """The web UI of the next run. What alerts are about lasts longer than what the fans have to follow."""
        self.pace = self.rng.choice((1.0, 4.0, 8.0))
        return AlertCore(self.host, self.programs, self.story, self.world)

    def _tasks(self) -> tuple[Coroutine[Any, Any, None], ...]:
        """What goes on during a run, whatever happens."""
        return self._weather(), self._startup(), self._watchdog(), self._turn_fans()

    async def _turn_fans(self) -> None:
        """The fans follow their outputs."""
        while True:
            self.world.turn()
            await asyncio.sleep(10)

    # The drives and the fans.

    async def ail(self, _core: AlertCore) -> None:
        """A drive counts new errors, or fails."""
        kernel = self.rng.choice(tuple(DRIVES))
        status, errors = self.world.health[kernel]
        worse = "failing" if status == "failing" else self.rng.choice(("warning", "warning", "failing"))
        self.world.health[kernel] = (worse, errors + self.rng.randint(1, 8))

    async def heal(self, _core: AlertCore) -> None:
        """A drive has nothing wrong any more: it was replaced."""
        self.world.health[self.rng.choice(tuple(DRIVES))] = ("ok", 0)

    async def odd(self, _core: AlertCore) -> None:
        """For a while SMART gives something for a drive that the code does not expect."""
        self.world.odd_until[self.rng.choice(tuple(DRIVES))] = self.clock.now + self.rng.choice((300, 2000))

    async def sleep(self, core: Core) -> None:
        """Drives fall asleep, but for those that run a self-test: hd-idle does not have them (kept_awake)."""
        await super().sleep(core)
        self.host.asleep -= {kernel for kernel, test in self.world.tests.items() if self.clock.now < test.end}

    async def pull(self, core: Core) -> None:
        """A drive goes, and so does the self-test that it was running: it has no power any more."""
        await super().pull(core)
        for kernel in self.host.away:
            self.world.tests.pop(kernel, None)

    async def stick(self, _core: AlertCore) -> None:
        """A fan does not turn any more."""
        self.world.stuck.add(self.rng.choice(FANS))

    async def loosen(self, _core: AlertCore) -> None:
        """Every fan turns again."""
        self.world.stuck.clear()

    async def jam(self, core: Core) -> None:
        """The output of a fan of the settings takes no value any more."""
        ours = [output for output in map(self.host.output_of, core.sup.settings.pwms) if output is not None]
        if ours:
            self.host.refuse(self.rng.choice(ours), True)

    # The server and the user.

    async def server(self, _core: AlertCore) -> None:
        """The server of the messages does something else for a while."""
        world = self.world
        world.trouble = self.rng.choice(("down", "refuses", "cuts"))
        world.trouble_ends = self.clock.now + self.rng.choice((60, 600, 3000))

    async def look_at_smart(self, core: AlertCore) -> None:
        """The page asks for the SMART data of now."""
        core.monitor.refresh_smart_soon()

    async def note(self, core: AlertCore) -> None:
        """Somebody takes note of an alert, or wants to see it again."""
        if not core.alerts.active:
            return
        key = self.rng.choice(sorted(core.alerts.active))
        if self.rng.random() < 0.8:
            if await asyncio.to_thread(core.alerts.ack, key):
                self.rules.notes[key] = core.alerts.acks.get(key, "")
        else:
            self.rules.notes.pop(key, None)
            await asyncio.to_thread(core.alerts.unack, key)

    def _settings(self, core: Core) -> Settings:
        """Random settings, with drives to monitor, schedules and messages."""
        rng, document = self.rng, super()._settings(core).to_dict()
        document.update(
            monitor_drives=rng.sample(sorted(BY_ID.values()), rng.randint(0, 4)),
            smart_schedule=rng.choice(("*/13 * * * *", "7 * * * *", "0 */2 * * *", "30 2 * * *", "")),
            selftest_short=rng.choice(("20 */3 * * *", "5 * * * *", "")),
            selftest_long=rng.choice(("40 2 * * *", "10 */5 * * *", "10 */5 * * *", "")),
            history_write_s=rng.choice((30, 30, 300)),
            notify_url=rng.choice((f"{ADDRESS}one", f"{ADDRESS}one", f"{ADDRESS}another", "")),
            notify_language=rng.choice(NOTIFY_LANGUAGES),
            notify_quiet=rng.choice(("* 1-5 * * *", "* */2 * * *", "* */2 * * *", "", "")),
            notify_repeat_h=rng.choice((0, 1)),
            notify_summary=rng.choice(("0 */3 * * *", "15 * * * *", "")),
        )
        return from_dict(document)


# ---------------------------
#   _install
# ---------------------------
def _install(host: Host) -> None:
    """Put the clock of the host in the place of the real one for the monitor too, and make its full disk refuse the history."""
    clock = host.clock
    local = {name: getattr(time, name) for name in ("strftime", "localtime", "mktime")}
    steady = types.SimpleNamespace(time=clock.wall, monotonic=lambda: clock.now, **local)
    for module in (alerts_module, history_module, monitor_module):
        module.time = steady  # type: ignore[attr-defined]

    def refusing(write: Callable[..., Any]) -> Callable[..., Any]:
        def write_or_fail(*args: Any, **kwargs: Any) -> Any:
            if host.disk_hangs_until <= clock.now < host.config_full_until:
                raise sqlite3.OperationalError("database or disk is full")
            return write(*args, **kwargs)

        return write_or_fail

    for name in WRITES:
        setattr(History, name, refusing(getattr(History, name)))


# ---------------------------
#   BREAKS
# ---------------------------
def _forget(prefix: str, _conditions: Callable[..., dict[str, Any]] = Monitor.conditions) -> Callable[..., dict[str, Any]]:
    """Monitor.conditions without what begins so."""

    def conditions(self: Monitor, status: dict[str, Any], now: float | None = None) -> dict[str, Any]:
        found = _conditions(self, status, now)
        return {key: condition for key, condition in found.items() if not key.startswith(prefix)}

    return conditions


# For each rule, a small mistake in the code that must not go unnoticed: what is replaced, and with what.
BREAKS: dict[str, tuple[Any, str, Any]] = {
    "told_hot": (monitor_module, "drive_ceiling", lambda kernel: 42.0),
    "told_gone": (Hardware, "dev_exists", lambda self, path: True),
    "told_status": (Monitor, "conditions", _forget("fans_missing")),
    "told_stalled": (monitor_module, "FAN_STALL_SECONDS", 900.0),
    "told_unwritable": (monitor_module, "FAN_WRITE_SECONDS", 1200.0),
    "told_smart": (Monitor, "_save_smart", lambda self, *reading: None),
    "smart_on_time": (monitor_module, "SMART_CHECK_PERIOD", 700.0),
    "summary_on_time": (Monitor, "summary_due", lambda self, *_: None),
    "selftest_on_time": (monitor_module, "SELFTEST_GRACE", 30),
    "kept_awake": (Monitor, "_tell_tests", _nothing),
    "quiet_hours": (Alerts, "_hold", lambda self, text: self._queue_message(text, False, True)),
    "delivered": (alerts_module, "GIVE_UP_S", 0.0),
    "once": (alerts_module, "UNSURE_TRIES", 100),
    "reminded": (Alerts, "_remind", lambda self, settings, now: None),
    "noted": (Alerts, "_saved", lambda self, store: ({}, [])),
    "recorded": (History, "record", lambda self, ts, values: None),
    "jobs": (Monitor, "fan_wear", lambda self, now=None: 1 / 0),
}

ALERTS = Simulation("tests.alert_simulation", AlertLife, ALERT_RULES, BREAKS)

if __name__ == "__main__":
    sys.exit(ALERTS.main(__doc__ or ""))
