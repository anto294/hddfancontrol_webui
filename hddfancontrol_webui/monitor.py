"""Feed the history database and refresh the SMART data in the background."""

from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import sqlite3
import time
from collections.abc import Awaitable, Callable, Iterable
from datetime import datetime
from typing import Any

from .aio import cancel_and_wait
from .alerts import (
    KIND_DRIVE_HOT,
    KIND_DRIVE_MISSING,
    KIND_DRIVE_NO_TEMP,
    KIND_FAN_DRIVE_LEFT_OUT,
    KIND_FAN_DRIVE_MISSING,
    KIND_FAN_STALLED,
    KIND_FAN_UNWRITABLE,
    KIND_FAN_WEAR,
    KIND_FANS_MISSING,
    KIND_SAFETY,
    KIND_SENSORS_MISSING,
    KIND_SMART_ERROR,
    KIND_SMART_FAILING,
    KIND_SMART_WARNING,
    Alerts,
    Condition,
    render,
)
from .const import AHEAD_MAX_S, PLACE_PERIOD, RECORD_PERIOD, local_time
from .cron import parse
from .echo import TOLD
from .fancontrol import NULL_HOLD_INTERVALS, DriveTemps, drive_ceiling
from .hardware import LVM_NAME, Drive, Hardware
from .health import assess
from .history import DRIVE_META_KEYS, History
from .settings import Pwm, Settings
from .smart import STATUS_ERROR, STATUS_STANDBY, failed_now, read_smart, start_selftest, trend_values
from .templog import TempLog, split_sample

PURGE_PERIOD = 3600.0
# The temperature line is logged when a value changes, and at least this often.
TEMPS_HEARTBEAT = 600.0
# A chosen fan that turned once and then shows 0 RPM this long, with a PWM
# value well over its stop value, is reported as stalled.
FAN_STALL_SECONDS = 120.0
# A chosen fan whose PWM file could not be written for this long, with no write that worked.
FAN_WRITE_SECONDS = 120.0
# A hot drive alert ends this much under the maximum, so that it does not
# start and end at every sample around the maximum.
HOT_HYSTERESIS = 2.0
# A drive that the fans follow and that has said 0 °C, and nothing else, for this long since the start has no sensor. Well
# under NOTE_GRACE_S (alerts.py): after a restart the alert has to come back while the note taken on it still waits.
ZERO_SECONDS = 120.0
# Right after a start a drive or a chip that is not there may only be late, at the boot of a host with many drives or
# with a module that a script loads. The supervisor looks for it every PLACE_PERIOD: who is there by then has no alert.
LATE_SECONDS = 2 * PLACE_PERIOD
# SMART counters that only grow: a higher value is a new problem.
SMART_COUNTS = (
    "reallocated_sectors",
    "pending_sectors",
    "offline_uncorrectable",
    "reported_uncorrectable",
    "crc_errors",
    "media_errors",
)
# Drive temperatures older than this, and than FRESH_SAMPLE_INTERVALS intervals of the settings, say nothing about
# now (the safety alert of the fan controller, which goes by them for as many intervals, covers them).
FRESH_SAMPLE_SECONDS = 600.0
FRESH_SAMPLE_INTERVALS = 3
# The meta key of the last summary sent, as "<expression>|<timestamp>". A
# summary covers the time since the run before (at most MAX_SUMMARY_DAYS).
SUMMARY_KEY = "summary_last"
MAX_SUMMARY_DAYS = 31

# A self-test due (by its cron expression) is tried for this long: a drive
# asleep is tried again every minute, and a web UI started late still runs it.
SELFTEST_GRACE = 3 * 3600
# No test starts on a drive whose long test started less than this ago: it would abort it.
LONG_TEST_GUARD = 86400
# What a drive that slept reads and writes, in sectors, before it counts as awake (32 KiB). Not the first one: on Linux 5.5
# to 5.17 the commands that ask whether it sleeps are counted too.
AWAKE_SECTORS = 64
# A drive under a self-test is read again after this long, until the test is over.
SELFTEST_POLL = 300.0
# A test that still runs this long after it was first seen does not keep its drive awake any more: a long one takes
# about a day and a half on a drive of 30 TB, and some old drives say forever that one is running.
SELFTEST_MAX = 3 * 86400

# Fan wear: the RPM of a chosen fan at the same PWM, over the last WEAR_WINDOW,
# against a baseline of the first WEAR_WINDOW of that fan's own history,
# taken once that history is WEAR_BASELINE_AGE old (so the two windows do
# not overlap; history_days must be at least that). The baseline is kept,
# so a slow drop over months still shows. A drop of WEAR_DROP or more
# raises the fan_wear alert.
WEAR_WINDOW = 7 * 86400
WEAR_BASELINE_AGE = 2 * WEAR_WINDOW
WEAR_DROP = 0.15
WEAR_MIN_SAMPLES = 30
WEAR_MIN_RPM = 300.0
WEAR_PERIOD = 86400.0
# The baseline of a path that has none any more (an older version reads it as no baseline too).
NO_BASELINE = "{}"

# The meta key of the fans seen turning, as a JSON list of _fan_key(): a fan that stops
# while the web UI is off must still raise fan_stalled after the start.
SPUN_KEY = "fans_spun"

# How often the SMART loop looks at its interval.
SMART_CHECK_PERIOD = 60.0

_LOGGER = logging.getLogger(__name__)

SmartReader = Callable[[str], Awaitable[dict[str, Any]]]
SelfTest = Callable[[str, str], Awaitable[dict[str, Any]]]
KeepAwake = Callable[[frozenset[str]], Awaitable[None]]


# ---------------------------
#   _fan_key
# ---------------------------
def _fan_key(pwm: Pwm) -> str:
    """A name of a fan output that a boot does not change: its chip and its file (the path, while the chip is not known)."""
    return f"{pwm.chip}|{os.path.basename(pwm.path)}" if pwm.chip else pwm.path


# ---------------------------
#   _model_name
# ---------------------------
def _model_name(drive: Drive) -> str:
    """What a drive without a name of its own is called in the messages: its model, which many drives may share, and sdX."""
    return f"{drive.model} ({drive.name})" if drive.model else drive.name


# ---------------------------
#   Monitor
# ---------------------------
class Monitor:
    """Record temperatures and fan speeds, purge old samples, read SMART data."""

    def __init__(
        self,
        history: History,
        temp_log: TempLog,
        hardware: Hardware,
        settings: Callable[[], Settings],
        smart_reader: SmartReader = read_smart,
        log: Callable[[str], None] | None = None,
        alerts: Alerts | None = None,
        status: Callable[[], dict[str, Any]] | None = None,
        labels: Callable[[], dict[str, str]] | None = None,
        selftest: SelfTest = start_selftest,
        settings_ok: Callable[[], bool] | None = None,
        sensors: Callable[[], int] | None = None,
        keep_awake: KeepAwake | None = None,
    ) -> None:
        """Read from these sources and write to history; log the temperatures with log.

        With alerts, the conditions of conditions() are handed to it after
        each record; status() is the status of the supervisor and labels()
        the names given to drives and fans. settings_ok() says whether the
        settings in force are the user's (False: settings.json is broken and
        the environment stands in); tidy() deletes nothing while it is False.
        sensors() is how many extra sensors a sample ends with
        (Supervisor.sensors): those of the settings, unless one is missing.
        It is asked before a sample is read, never after (Supervisor.sensors says why).
        keep_awake(drives) is told which drives run a self-test, and so must
        not be spun down (Supervisor.keep_awake).
        """
        self.history = history
        self.temp_log = temp_log
        self.hardware = hardware
        self._settings = settings
        self._smart_reader = smart_reader
        self._selftest = selftest
        self._log = log
        self.alerts = alerts
        self._status = status
        self._labels = labels or dict
        self._settings_ok = settings_ok or (lambda: True)
        self._sensors = sensors or (lambda: len(self._settings().hwmons))
        self._keep_awake = keep_awake
        # The drives that run a self-test, with when it was first seen and when the drive was last read.
        self._under_test: dict[str, tuple[float, float]] = {}
        # Whether the last tidy() held back its deletions, so that it says so once.
        self._tidy_held = False
        # Chosen fans seen turning (so they have a speed sensor), by _fan_key(), as last saved
        # in history.db (None: not read yet); and since when a fan shows 0 RPM.
        self._spun: set[str] | None = None
        self._spun_saved: set[str] = set()
        self._stall_since: dict[str, float] = {}
        # The last reading of each drive for the hot alert, held over a null like the fan control does.
        self._hot_temps = DriveTemps(0.0)
        self._hot_interval: float | None = None
        # The drives, by their name in the samples, that said only 0 °C since the start, with since when; and the others.
        self._zero_since: dict[str, float] = {}
        self._measured: set[str] = set()
        # When the last fresh sample was taken (monotonic): hddfancontrol starts again at every save.
        self._hot_sample_at: float | None = None
        self._last_sample: str | None = None
        # When the history was last written (monotonic): at the first look, and then every history_write_s of the settings.
        self._written_at = -math.inf
        # PWM (%) and speed (RPM) of every output, as read by the last record_once.
        self._fans: dict[str, tuple[float | None, int | None]] = {}
        self._logged_key: tuple[Any, ...] | None = None
        self._logged_at = 0.0
        self._tasks: list[asyncio.Task[None]] = []
        # When the loops started (monotonic).
        self._started_at = -math.inf
        self._smart_lock = asyncio.Lock()
        # A reading asked by the page (refresh_smart_soon), which runs in the background.
        self._smart_task: asyncio.Task[None] | None = None
        # How many times drives were read: the page asks for the SMART data again when it changes.
        self.smart_readings = 0
        # The monitored drives that had no SMART data, read out of turn since the start (read_new_drives).
        self._introduced: set[str] = set()
        # The monitored drives whose last long self-test was looked up, as it may still be under way (_recall_selftests).
        self._recalled: set[str] = set()
        # The drives that slept at their last reading, with what they had read and written by then (read_woken_drives).
        self._sleepers: dict[str, int | None] = {}
        # Fans turning slower than their baseline: {path: drop}, checked daily.
        self.wear: dict[str, float] = {}
        self._wear_at = -WEAR_PERIOD
        # The last error of each job of the loops, logged once until the job works again.
        self._errors: dict[str, str] = {}
        # The SMART data that smart() read last from the database (None: not read yet): they count on while it cannot be read.
        self._smart_known: dict[str, dict[str, Any]] | None = None
        # Those that the drives gave since, and the database could not take (_save_smart).
        self._smart_unsaved: dict[str, dict[str, Any]] = {}
        # The names of each monitored drive last kept in history.db (remember_ids).
        self._known_ids: dict[str, list[str]] = {}
        # When the summary and the self-tests last ran, under their keys of meta: the times that could not be saved there.
        self._runs_unsaved: dict[str, str] = {}

    def start(self) -> None:
        """Start the background loops."""
        self._started_at = time.monotonic()
        self._tasks = [
            asyncio.create_task(self._record_loop(), name="record"),
            asyncio.create_task(self._smart_loop(), name="smart"),
        ]

    async def stop(self) -> None:
        """Stop the background loops, and a SMART reading asked by the page."""
        for task in self._tasks:
            await cancel_and_wait(task)
        self._tasks = []
        if self._smart_task is not None:
            await cancel_and_wait(self._smart_task)

    def _stable_names(self) -> dict[str, str]:
        """Map the kernel name of each drive (sda) to one of its stable names.

        sdX can change at every boot, so the history keeps a drive under a
        /dev/disk/by-id path: its wwn- name when it has one, else the first in
        order, the same whichever name the settings use.
        """
        return {drive.name: self._stable_name(drive) for drive in self.hardware.drives(full=False) if drive.ids}

    @staticmethod
    def _stable_name(drive: Drive) -> str:
        """The by-id path that names a drive: its wwn- one, else the first in order; that of an LVM volume only without another."""
        names = {path: os.path.basename(path) for path in drive.ids}
        return min(names, key=lambda i: (not names[i].startswith("wwn-"), names[i].startswith(LVM_NAME), i))

    def record_once(self) -> int:
        """Take the newest temperatures, if new, and the fan speeds for the history. Return how many values.

        The fans are read first: the alerts need them, whatever becomes of
        the database. That is written every history_write_s of the settings,
        and at the next look when it fails.
        """
        fans: list[tuple[str, str, float]] = []
        self._fans = {}
        for device in self.hardware.hwmons(temps=False):
            for pwm in device.pwms:
                self._fans[pwm.path] = (None if pwm.value is None else pwm.value * 100 / 255, pwm.rpm)
                if pwm.value is not None:
                    fans.append(("pwm", pwm.path, round(pwm.value * 100 / 255, 1)))
                if pwm.rpm is not None:
                    fans.append(("rpm", pwm.path, float(pwm.rpm)))
        values: list[tuple[str, str, float]] = []
        latest = self.temp_log.latest()
        if latest is not None and latest["time"] != self._last_sample:
            self._last_sample = latest["time"]
            ts = int(datetime.fromisoformat(latest["time"]).timestamp())
            # hddfancontrol names a drive "sda MODEL": keep it under a name that survives a reboot.
            stable = self._stable_names()
            values += [
                ("temp", stable.get(name.split()[0], name), temp) for name, temp in latest["temps"].items() if temp is not None
            ]
            if values:
                self.history.record(ts, values)
        if fans:
            self.history.record(int(time.time()), fans)
        now = time.monotonic()
        due = now - self._written_at >= self._settings().history_write_s - RECORD_PERIOD / 2  # the look nearest to it
        if due or self.history.behind:
            self.history.flush()
            self._written_at = now
        return len(values) + len(fans)

    def summary(self) -> tuple[tuple[Any, ...], str] | None:
        """Describe the drives, the extra sensors and the chosen fans in one line. Blocking.

        Returns what the line depends on, rounded so that noise does not count
        as a change, and the line; None when there is nothing to describe.
        """
        settings = self._settings()
        parts: list[str] = []
        key: list[Any] = []
        count = self._sensors()  # before the sample
        latest = self.temp_log.latest()
        if latest is not None and settings.drives and self._age(latest) >= self._fresh(settings):
            key.append(latest["time"])
            parts.append(f"controlled: not measured since {local_time(datetime.fromisoformat(latest['time']).timestamp())}")
        elif latest is not None and settings.drives:
            by_name, measured = split_sample(latest, count)
            drives = [(name.split()[0], temp) for name, temp in by_name.items()]
            key += [(name, None if temp is None else round(temp)) for name, temp in drives]
            text = "controlled: " + ", ".join(
                f"{name} {temp:g}°C" if temp is not None else f"{name} asleep" for name, temp in drives
            )
            awake = [(temp, name) for name, temp in drives if temp is not None]
            if awake:
                hottest, name = max(awake)
                text += f" (hottest {name} {hottest:g}°C)"
            parts.append(text)
            sensors = [(name, temp) for name, temp in measured if temp is not None]
            if sensors:
                key += [(name, round(temp)) for name, temp in sensors]
                parts.append("sensors: " + ", ".join(f"{name} {temp:g}°C" for name, temp in sensors))
        fans = []
        for pwm in settings.pwms:
            percent, rpm = self._fans.get(pwm.path, (None, None))
            key.append((pwm.path, None if percent is None else round(percent)))
            speed = "?" if percent is None else f"{percent:.0f}%"
            fans.append(f"{os.path.basename(pwm.path)} {speed}" + ("" if rpm is None else f" {rpm} RPM"))
        if fans:
            parts.append("fans: " + ", ".join(fans))
        # Drives that are only monitored have no sample of hddfancontrol: their
        # temperature is the one of the last SMART read, which one that is gone keeps.
        only_monitored = [d for d in settings.monitor_drives if d not in settings.drives]
        if only_monitored:
            smart, gone = self.smart(), self.gone(only_monitored)
            items = []
            for device in only_monitored:
                name = os.path.basename(os.path.realpath(device))
                temp = smart.get(device, {}).get("temperature")
                now = "gone" if device in gone else "?" if temp is None else f"{temp}°C"
                key.append((name, now))
                items.append(f"{name} {now}")
            parts.append("monitored (SMART): " + ", ".join(items))
        if not parts:
            return None
        return tuple(key), " | ".join(parts)

    @staticmethod
    def _age(latest: dict[str, Any]) -> float:
        """How old a sample is, in seconds, by its own time."""
        return time.time() - datetime.fromisoformat(latest["time"]).timestamp()

    @staticmethod
    def _fresh(settings: Settings) -> float:
        """Until what age, in seconds, a sample says something of now.

        With an interval of 10 minutes or more every sample gets older than
        FRESH_SAMPLE_SECONDS before the next one.
        """
        return max(FRESH_SAMPLE_SECONDS, FRESH_SAMPLE_INTERVALS * settings.interval_s)

    def _log_summary(self, summary: tuple[tuple[Any, ...], str] | None) -> None:
        """Log the line when it changed, or when the last one is TEMPS_HEARTBEAT old."""
        if self._log is None or summary is None:
            return
        key, line = summary
        now = time.monotonic()
        if key != self._logged_key or now - self._logged_at >= TEMPS_HEARTBEAT:
            self._log(line)
            self._logged_key = key
            self._logged_at = now

    def _failed(self, job: str, err: Exception) -> None:
        """Log an error of a job of the loops, once until it changes or the job works again."""
        text = f"{type(err).__name__}: {err}"
        if self._errors.get(job) != text:
            self._errors[job] = text
            _LOGGER.error("Failed: %s (HFC-904)", job, exc_info=err, extra=TOLD)
            if self._log is not None:
                self._log(f"ERROR: {job} failed, trying again (HFC-904): {text}")

    def _worked(self, job: str) -> None:
        """A job worked: say so if it had failed."""
        if self._errors.pop(job, None) is not None and self._log is not None:
            self._log(f"{job} works again")

    async def _record_loop(self) -> None:
        """Record every RECORD_PERIOD seconds, log the temperatures, send the summary, check fan wear and purge.

        Each job has its own guard: an error (a full disk, a locked
        database, a bad value in meta) is logged once and the loop goes on,
        and one failing job never keeps the others from running. The alerts
        must never stop for good, and the purge must not stop either, or
        history.db grows without limit.
        """
        # 0 is the boot of the host, so that nothing is deleted in its first hour: the date may be wrong until the
        # network sets it, and were it far ahead, the whole history would be too old.
        last_purge = 0.0
        while True:
            try:
                await self._record_step()
                self._worked("recording")
            except Exception as err:  # the loop must outlive any error
                self._failed("recording", err)
            try:
                await self._send_summary()
                self._worked("summary")
            except Exception as err:  # the loop must outlive any error
                self._failed("summary", err)
            if time.monotonic() - self._wear_at >= WEAR_PERIOD:
                # Set first: a check that fails waits for the next period too.
                self._wear_at = time.monotonic()
                try:
                    self.wear = await asyncio.to_thread(self.fan_wear)
                    self._worked("fan wear check")
                except Exception as err:  # the loop must outlive any error
                    self._failed("fan wear check", err)
            if time.monotonic() - last_purge >= PURGE_PERIOD:
                last_purge = time.monotonic()
                try:
                    await asyncio.to_thread(self.tidy)
                    self._worked("purge")
                except Exception as err:  # the loop must outlive any error
                    self._failed("purge", err)
            await asyncio.sleep(RECORD_PERIOD)

    def tidy(self) -> None:
        """The hourly cleaning: old samples go, and the SMART data of drives neither monitored nor archived. Blocking.

        The other names of each monitored drive are kept first, so that its
        series can still be found and deleted once the drive is gone, and the
        times that could not be saved when a job ran (_save_run). While
        settings.json is broken (settings_ok() is False) nothing is deleted:
        the environment that stands in may list other drives or keep fewer
        days, and what is deleted cannot come back once the file is fixed.
        """
        settings = self._settings()
        self.remember_ids()
        self._save_runs(dict(self._runs_unsaved))  # the disk may have room again
        if not self._settings_ok():
            if not self._tidy_held and self._log is not None:
                self._log(
                    "WARNING: the settings cannot be used: old samples and SMART data are kept until they are fixed (HFC-603)"
                )
            self._tidy_held = True
            return
        self._tidy_held = False
        for device in set(self._smart_unsaved) - set(settings.monitor_drives):
            self._smart_unsaved.pop(device, None)
        self.history.purge(settings.history_days)
        self._take_over(settings.monitor_drives)
        self.history.forget_smart(set(settings.monitor_drives) | set(self.history.archived()))

    def _take_over(self, devices: Iterable[str]) -> None:
        """Give these monitored drives the SMART data that is kept under another name of theirs, if it is nobody's now. Blocking.

        Another stable name was chosen for a drive in Settings, or the guided
        setup gave one to /dev/sda: the next forget_smart would delete its
        data and its trend, as those of a drive that nobody monitors.
        /dev/sda may have been another drive when that data was read: it
        counts only when its serial number is part of a name of this one.
        """
        serials = {device: str(data.get("serial") or "") for device, data in self.history.smart().items()}
        loose = set(serials) - {*self._settings().monitor_drives, *self.history.archived()}
        drives = self.hardware.drives(full=False) if loose else []
        for device in devices:
            drive = next((d for d in drives if device in d.ids or device == f"/dev/{d.name}"), None)
            ids = [] if drive is None else drive.ids
            for old in sorted(loose):
                serial, known = serials[old], serials.get(device)
                if serial and known and serial != known:
                    continue  # a drive that was there before, in the same enclosure
                same = drive is not None and old == f"/dev/{drive.name}" and serial and any(serial in one for one in ids)
                if same or old in ids or device in self.history.drive_ids(old):
                    self.history.rename_smart(old, device)
                    loose.remove(old)

    def remember_ids(self) -> None:
        """Keep in history.db the /dev/disk/by-id names of each monitored drive that is here, when they changed. Blocking.

        The history keeps a drive under one of them (_stable_names), maybe
        not the one of the settings: once the drive is gone, /dev no longer
        says which they were.
        """
        drives = self.hardware.drives(full=False)
        for device in self._settings().monitor_drives:
            drive = next((d for d in drives if device in d.ids or device == f"/dev/{d.name}"), None)
            if drive is None:
                continue
            ids = sorted({device, *drive.ids})
            if self._known_ids.get(device) != ids:
                self.history.remember_ids(device, ids)
                self._known_ids[device] = ids

    def drive_names(self, device: str) -> set[str]:
        """Every name a drive was known by: the path of the settings and the by-id names kept for it. Blocking."""
        return {device, *self.history.drive_ids(device)}

    def forget_drive(self, device: str) -> set[str]:
        """Delete what history.db keeps of a drive (SMART data, series, notes, self-test times); return its names. Blocking."""
        names = self.drive_names(device)
        self.history.forget_drive(device, names)
        self._known_ids.pop(device, None)
        self._smart_unsaved.pop(device, None)
        for pattern in DRIVE_META_KEYS:
            self._runs_unsaved.pop(pattern.format(device), None)
        return names

    def smart_view(self) -> dict[str, dict[str, Any]]:
        """smart() for the page, with the risk and remaining life of each drive (health.py); one gone is marked missing. Blocking.

        Without any drive listed, /dev is not readable here: that says
        nothing about the drives, as for the missing drive alert.
        """
        data = self.smart()
        for device in self.gone(data):
            data[device]["missing"] = True
        now = time.time()
        for device, info in data.items():
            info["health"] = assess(info, self.history.smart_history(device), now)
        return data

    def archived(self) -> dict[str, dict[str, Any]]:
        """The archived drives: their last SMART data, when they were archived, and whether they are here again. Blocking."""
        smart = self.history.smart()
        return {
            device: {**smart.get(device, {}), "archived": ts, "present": self.hardware.dev_exists(device)}
            for device, ts in self.history.archived().items()
        }

    async def _record_step(self) -> None:
        """Record once, log the temperatures and update the alerts; the alerts run even if recording fails.

        But not when it is cancelled, as they would in a finally: an error of
        theirs would take the place of the cancellation, the loop would go on
        after it as after any other, and stop() would wait for its end for ever.
        """
        try:
            await asyncio.to_thread(self.record_once)
            self._log_summary(await asyncio.to_thread(self.summary))
        except Exception:
            await self._update_alerts()  # should it fail too, the log has both errors
            raise
        await self._update_alerts()

    async def _update_alerts(self) -> None:
        """Tell the alerts what is wrong now."""
        if self.alerts is not None:
            status = self._status() if self._status is not None else {}
            await self.alerts.update(await asyncio.to_thread(self.conditions, status))

    def _fan_since(self, path: str, now: float) -> int:
        """Since when the history of a PWM path is that of the fan there now (0: all of it). Blocking.

        The history is kept by path, and the hwmon numbers of two chips can
        swap at a boot: the RPM of one fan must not be told slower than that
        of the other. The chip found at each path is kept in meta; with
        another one there, the baseline of the path is dropped.
        """
        chip = self.hardware.chip_of(path)
        if chip is None:
            return 0
        key = f"fan_at_{path}"
        saved = self.history.get_meta(key)
        at: dict[str, Any] = json.loads(saved) if saved else {"chip": chip, "since": 0}
        if at["chip"] != chip:
            if self.hardware.locate(path, str(at["chip"])) != path:
                self.history.set_meta(f"fan_baseline_{path}", NO_BASELINE)
                at["since"] = int(now)
            at["chip"] = chip  # the same one too: the number of its I2C bus can be another one, or its name
        if json.dumps(at) != saved:
            self.history.set_meta(key, json.dumps(at))
        return int(at["since"])

    def fan_wear(self, now: float | None = None) -> dict[str, float]:
        """How much slower each chosen fan turns than at first, at the same PWM: {path: drop} for drops of WEAR_DROP. Blocking."""
        now = time.time() if now is None else now
        worn: dict[str, float] = {}
        chosen = self._settings().pwms
        # Every output, not only the chosen ones: one of them may move there at the next boot.
        since = {path: self._fan_since(path, now) for path in {*self._fans, *(pwm.path for pwm in chosen)}}
        for pwm in chosen:
            if pwm.chip and self.hardware.locate(pwm.path, pwm.chip) != pwm.path:
                continue  # its chip is gone: another fan may be there
            key = f"fan_baseline_{pwm.path}"
            saved = self.history.get_meta(key)
            if saved in (None, NO_BASELINE):
                # The fan's own first week: a fan added later, or moved to a new hwmon path, gets one too.
                oldest = self.history.oldest("rpm", pwm.path)
                if oldest is None or now - max(oldest, since[pwm.path]) < WEAR_BASELINE_AGE:
                    continue
                oldest = max(oldest, since[pwm.path])
                base = self.history.fan_curve(pwm.path, oldest, oldest + WEAR_WINDOW)
                if not base:
                    continue
                self.history.set_meta(key, json.dumps({str(band): value for band, value in base.items()}))
            else:
                base = {float(band): (rpm, count) for band, (rpm, count) in json.loads(saved).items()}
            recent = self.history.fan_curve(pwm.path, max(int(now - WEAR_WINDOW), since[pwm.path]), int(now))
            weight = ratio = 0.0
            for band, (rpm, count) in recent.items():
                if band not in base:
                    continue
                base_rpm, base_count = base[band]
                if min(count, base_count) < WEAR_MIN_SAMPLES or base_rpm < WEAR_MIN_RPM:
                    continue
                share = min(count, base_count)
                ratio += share * rpm / base_rpm
                weight += share
            if weight and 1 - ratio / weight >= WEAR_DROP:
                worn[pwm.path] = 1 - ratio / weight
        return worn

    def _last_run(self, key: str) -> str | None:
        """When the summary or a self-test last ran, as kept under its key of meta, or None. Blocking: SQLite."""
        return self._runs_unsaved.get(key) or self.history.get_meta(key)

    def _save_run(self, key: str, value: str) -> None:
        """Keep when it ran; in memory until it can be saved, which tidy tries again every hour. Blocking: SQLite.

        It has run: with a full disk the summary went out again at every
        look, and a self-test started again.
        """
        self._runs_unsaved[key] = value
        try:
            self.history.set_meta(key, value)
        except sqlite3.Error as err:
            self._failed("saving the times of the summary and the self-tests", err)
        else:
            self._runs_unsaved.pop(key, None)
            self._worked("saving the times of the summary and the self-tests")

    async def _note_runs(self, runs: dict[str, str]) -> None:
        """Keep when these ran, by their keys of meta: in memory at once, whatever becomes of the thread, and then on the disk.

        All in one call: a stop between two would leave a long self-test
        that the next run knows nothing of, and its drive would be spun down.
        """
        self._runs_unsaved.update(runs)
        await asyncio.to_thread(self._save_runs, runs)

    def _save_runs(self, runs: dict[str, str]) -> None:
        """_save_run for each of these. Blocking: SQLite."""
        for key, value in runs.items():
            self._save_run(key, value)

    def summary_due(self, now: float | None = None, settings: Settings | None = None) -> float | None:
        """The time of the summary to send now, or None, with these settings (None: those in force). Blocking: SQLite.

        The first time (or after the expression changed, or with a last time
        saved by a clock that was ahead) nothing is sent: the time is only
        recorded, and the first summary comes at the next run.
        """
        settings = settings or self._settings()
        if not settings.notify_summary or not settings.notify_url:
            return None
        now = time.time() if now is None else now
        due = parse(settings.notify_summary).previous(now)
        if due is None:
            return None
        expression, _, last = (self._last_run(SUMMARY_KEY) or "").rpartition("|")
        if expression != settings.notify_summary or float(last) - now > AHEAD_MAX_S:
            self._save_run(SUMMARY_KEY, f"{settings.notify_summary}|{due}")
            return None
        return due if due > float(last) else None

    def build_summary(self, due: float, settings: Settings | None = None) -> str:
        """The text of the summary that ends at due, in the language of the alerts. Blocking: files and SQLite."""
        settings = settings or self._settings()
        lang = settings.notify_language
        before = parse(settings.notify_summary).previous(due - 60)
        since = int(max(before or 0, due - MAX_SUMMARY_DAYS * 86400))
        lines = [render(lang, "summary.title", {"from": local_time(since), "to": local_time(due)})]
        drives = self.hardware.drives(full=False)
        by_id = {i: drive for drive in drives for i in drive.ids}
        stats = self.history.stats(since)
        for kind, name, _low, avg, high in stats:
            if kind != "temp":
                continue
            drive = by_id.get(name)
            fallback = (
                _model_name(drive) if drive else name.split()[-1] if not name.startswith("/") else os.path.basename(name)
            )
            label = self._drive_name(drive.ids if drive else [name], fallback)
            lines.append(render(lang, "summary.drive", {"drive": label, "max": f"{high:.0f}", "avg": f"{avg:.0f}"}))
        chosen = {pwm.path for pwm in settings.pwms}
        for kind, name, _low, avg, _high in stats:
            if kind == "rpm" and name in chosen:
                lines.append(render(lang, "summary.fan", {"fan": self._fan_name(name), "rpm": f"{avg:.0f}"}))
        if self.alerts is not None:
            raised = sum(1 for ts, _ in self.alerts.raised if ts >= since)
            lines.append(render(lang, "summary.alerts", {"count": raised, "active": len(self.alerts.active)}))
        data = self.smart()
        gone = self.gone(data)  # what they said last is of another day: an alert tells of them
        smart = [info.get("status") for device, info in data.items() if device not in gone]
        if smart:
            lines.append(
                render(
                    lang,
                    "summary.smart",
                    {"ok": smart.count("ok"), "warning": smart.count("warning"), "failing": smart.count("failing")},
                )
            )
        return "\n".join(lines)

    async def _send_summary(self) -> None:
        """Send the summary when one is due.

        The settings are the same for the whole of it: those that somebody
        saves meanwhile may have another schedule, or none.
        """
        if self.alerts is None:
            return
        settings = self._settings()
        due = await asyncio.to_thread(self.summary_due, None, settings)
        if due is None:
            return
        text = await asyncio.to_thread(self.build_summary, due, settings)
        self.alerts.send_summary(text)
        await self._note_runs({SUMMARY_KEY: f"{settings.notify_summary}|{due}"})

    def _drive_name(self, ids: list[str], fallback: str) -> str:
        """The name given to a drive, by any of its stable names, or fallback."""
        labels = self._labels()
        return next((labels[i] for i in ids if i in labels), fallback)

    def _fan_name(self, path: str) -> str:
        """The name given to a fan, or "nct6798 pwm1"."""
        label = self._labels().get(path)
        if label:
            return label
        for device in self.hardware.hwmons(temps=False):
            if any(pwm.path == path for pwm in device.pwms):
                return f"{device.name or device.hwmon} {os.path.basename(path)}"
        return os.path.basename(path)

    def _reading(self, pwm: Pwm) -> tuple[float | None, int | None]:
        """PWM (%) and speed (RPM) of a chosen fan, as last recorded; (None, None) when its path is another chip's now.

        The hwmon numbers can change while the chip of the fan is missing,
        or before a start of fan control that fails has placed the fans: the
        fan found there is another one.
        """
        if pwm.chip and self.hardware.locate(pwm.path, pwm.chip) != pwm.path:
            return None, None
        return self._fans.get(pwm.path, (None, None))

    def _seen_turning(self, settings: Settings) -> set[str]:
        """The fans seen turning, now or in an earlier run, with those that turn now. Blocking: SQLite.

        Kept in history.db, since without a speed sensor a fan always reads
        0 RPM: only one that turned once can be told stalled. A fan taken out
        of the settings is forgotten, so choosing it again starts afresh (it
        may be another fan, without a sensor), but not while settings.json is
        broken and the environment stands in, nor while the chip of a fan is
        not known: with the fans set by the environment, it is found at each
        start, and later when its driver loads late. A read or a write that
        fails (a full disk, or one that does not answer) is logged once and
        tried again at the next look: it never keeps the alerts from being
        updated.
        """
        turning = {_fan_key(pwm) for pwm in settings.pwms if self._reading(pwm)[1]}
        if self._spun is None:
            try:
                saved = self.history.get_meta(SPUN_KEY)
                self._worked("reading the fans seen turning")
            except sqlite3.Error as err:  # nothing is saved over those of the runs before
                self._failed("reading the fans seen turning", err)
                return turning
            try:
                self._spun_saved = {str(key) for key in json.loads(saved or "[]")}
            except (ValueError, TypeError):  # not a list: written again below
                self._spun_saved = set()
            self._spun = set(self._spun_saved)
        chosen = {_fan_key(pwm) for pwm in settings.pwms}
        self._spun |= turning
        if self._settings_ok() and all(pwm.chip for pwm in settings.pwms):
            self._spun &= chosen
        if self._spun != self._spun_saved:
            try:
                self.history.set_meta(SPUN_KEY, json.dumps(sorted(self._spun)))
                self._spun_saved = set(self._spun)
                self._worked("saving the fans seen turning")
            except sqlite3.Error as err:
                self._failed("saving the fans seen turning", err)
        return self._spun

    def _without_temperature(self, readings: dict[str, float | None] | None, now: float) -> list[str]:
        """The drives that have said 0 °C and nothing else for ZERO_SECONDS, by their name in the samples.

        So does the volume of a RAID card, a drive in some USB enclosures or
        one without a sensor. One that has said anything else once has a sensor, however
        cold its place is. readings are the drives of a fresh sample. Without
        one (hddfancontrol starts again at every save) what was known holds.
        """
        if readings is not None:
            for name, temp in readings.items():
                if temp:
                    self._measured.add(name)
                    self._zero_since.pop(name, None)
                elif temp is not None and name not in self._measured:
                    self._zero_since.setdefault(name, now)
            for name in self._zero_since.keys() - readings.keys():  # not one of those that the fans follow any more
                del self._zero_since[name]
        return [name for name, since in self._zero_since.items() if now - since >= ZERO_SECONDS]

    def conditions(self, status: dict[str, Any], now: float | None = None) -> dict[str, Condition]:
        """What is wrong now, as {key: (kind, params)}. Blocking: files and SQLite.

        status is the status of the supervisor. Uses the fan readings of the
        last record_once.
        """
        now = time.monotonic() if now is None else now
        settings = self._settings()
        active = self.alerts.active if self.alerts is not None else {}
        found: dict[str, Condition] = {}
        drives = {drive.name: drive for drive in self.hardware.drives(full=False)}

        count = self._sensors()  # before the sample
        latest = self.temp_log.latest()
        age = None if latest is None else self._age(latest)
        fresh = self._fresh(settings)
        readings: dict[str, float | None] | None = None
        if latest is not None and age is not None and age < fresh and settings.drives:
            readings = split_sample(latest, count)[0]
            self._hot_sample_at = now - max(0.0, age)
            # A null reading (sleeping, or a probe that failed during a scrub) keeps the drive's last
            # temperature for NULL_HOLD_INTERVALS, as for the fans: a failed probe must not end the
            # alert and start a new urgent one at the next sample.
            if self._hot_interval != float(settings.interval_s):
                self._hot_interval = float(settings.interval_s)
                self._hot_temps = DriveTemps(NULL_HOLD_INTERVALS * self._hot_interval)
            self._hot_temps.per_drive(latest, count)
            # The drive's own maximum, found as the fan controller finds it (by-id, by-path or /dev/sdX).
            names = self.hardware.kernel_names()
            by_kernel = {names[d]: d for d in settings.drives if d in names}
            for name, temp in self._hot_temps.raw.items():
                kernel = name.split()[0]
                drive = drives.get(kernel)
                # By its stable name: after a boot, sda can be another drive, and a note must not pass to it.
                key = f"hot:{self._stable_name(drive) if drive and drive.ids else kernel}"
                # The ceiling of the fan controller holds whatever the settings say: the alert too.
                maximum = min(settings.limits_of(by_kernel.get(kernel, ""))[2], drive_ceiling(kernel))
                limit = maximum - (HOT_HYSTERESIS if key in active else 0.0)
                if temp >= limit:
                    label = self._drive_name(drive.ids if drive else [], name)
                    found[key] = (KIND_DRIVE_HOT, {"drive": label, "temp": f"{temp:g}", "max": f"{maximum:g}"})
        elif settings.drives and self._hot_sample_at is not None:
            # hddfancontrol just started again (settings saved, restart, PWM test), or the last sample looks old because
            # the host slept or its clock was set: that is not a drive that cooled down, so the alert waits for the next
            # one, as long as a sample is fresh.
            if now - self._hot_sample_at < fresh:
                for key, alert in list(active.items()):
                    if alert["kind"] == KIND_DRIVE_HOT:
                        found[key] = (KIND_DRIVE_HOT, dict(alert["params"]))

        if settings.complete:
            for name in self._without_temperature(readings, now):
                if (drive := drives.get(name.split()[0])) is not None:  # one that is gone has an alert of its own
                    key = f"no_temp:{self._stable_name(drive) if drive.ids else drive.name}"
                    found[key] = (KIND_DRIVE_NO_TEMP, {"drive": self._drive_name(drive.ids, name)})

        mode = status.get("mode")
        spun = self._seen_turning(settings)
        for pwm in settings.pwms:
            percent, rpm = self._reading(pwm)
            # Halfway between stop and start, the fan turns for sure.
            threshold = (pwm.start + pwm.stop) / 2 * 100 / 255
            watching = mode not in ("pwm_test", "read_only") and _fan_key(pwm) in spun
            if watching and rpm == 0 and percent is not None and percent >= threshold:
                since = self._stall_since.setdefault(pwm.path, now)
                if now - since >= FAN_STALL_SECONDS:
                    found[f"stalled:{pwm.path}"] = (
                        KIND_FAN_STALLED,
                        {"fan": self._fan_name(pwm.path), "percent": f"{percent:.0f}"},
                    )
            else:
                self._stall_since.pop(pwm.path, None)

        chosen = {pwm.path for pwm in settings.pwms}
        for path, drop in self.wear.items():
            if path in chosen:
                found[f"wear:{path}"] = (KIND_FAN_WEAR, {"fan": self._fan_name(path), "percent": f"{drop * 100:.0f}"})

        late = now - self._started_at < LATE_SECONDS  # what is not there may still come: nobody is called for it yet
        # The chip of a chosen fan is gone (a kernel update can rename it): those fans are not controlled.
        if status.get("missing_pwms") and not late:
            found["fans_missing"] = (
                KIND_FANS_MISSING,
                {"fans": ", ".join(self._fan_name(path) for path in status["missing_pwms"])},
            )

        # An extra sensor is not on the host: it is not measured, and with a range the fans run at full speed.
        if status.get("missing_hwmons") and not late:
            found["sensors_missing"] = (KIND_SENSORS_MISSING, {"sensors": ", ".join(status["missing_hwmons"])})

        fans = status.get("fans", {})
        # Without a drive, or with its chip gone, a fan is not controlled at all: that is told elsewhere.
        driven = chosen - set(status.get("missing_pwms", ())) if settings.complete else set()
        for path, failure in fans.get("unwritable", {}).items():
            if path in driven and failure["seconds"] >= FAN_WRITE_SECONDS:
                params = {"fan": self._fan_name(path), "error": failure["error"]}
                found[f"unwritable:{path}"] = (KIND_FAN_UNWRITABLE, params)
        if fans.get("safety") or fans.get("error") or fans.get("auto", {}).get("failsafe"):
            found["safety"] = (KIND_SAFETY, {})

        by_id = {i: drive for drive in drives.values() for i in drive.ids}
        # A drive that is monitored, or that the fans follow, is not on the host any
        # more (unplugged, dead, dropped by its controller). For the fans it is full
        # speed (Supervisor.missing_drives), unless nothing drives them (read_only), or
        # they go on with the others (LEAVE_OUT_DEAD_DRIVES): then one that is there and
        # does not answer is among the missing too. Without any drive listed, /dev is not
        # readable here: that says nothing about the drives.
        missing = set()
        follow = settings.complete and mode != "read_only"
        followed = [drive for drive in settings.drives if follow and drive.startswith("/")]
        if drives:
            devices = dict.fromkeys((*settings.monitor_drives, *followed))
            missing = {device for device in devices if not self.hardware.dev_exists(device)}
            away = missing.union(drive for drive in status.get("missing_drives", ()) if drive in followed)
            goes_on = status.get("leave_out") and not away.issuperset(settings.drives)
            for device in devices:
                if device in away and not late:
                    drive = by_id.get(device)
                    name = _model_name(drive) if drive else os.path.basename(device)
                    about = KIND_FAN_DRIVE_LEFT_OUT if goes_on else KIND_FAN_DRIVE_MISSING
                    found[f"missing:{device}"] = (
                        about if device in followed else KIND_DRIVE_MISSING,
                        {"drive": self._drive_name(drive.ids if drive else [device], name)},
                    )
        for device, data in self.smart().items():
            if device in missing:
                continue
            drive = by_id.get(device)
            if data.get("status") == STATUS_ERROR:
                fallback = _model_name(drive) if drive else os.path.basename(device)
                messages = data.get("messages") or []
                found[f"smart_error:{device}"] = (
                    KIND_SMART_ERROR,
                    {
                        "drive": self._drive_name(drive.ids if drive else [device], fallback),
                        "error": "; ".join(messages)[:200],
                    },
                )
                continue
            kind = {"failing": KIND_SMART_FAILING, "warning": KIND_SMART_WARNING}.get(data.get("status", ""))
            if kind is None:
                continue
            fallback = _model_name(drive) if drive else os.path.basename(device)
            # The counts make a new error show again an alert that was taken note of.
            counts = {field: data[field] for field in SMART_COUNTS if data.get(field)}
            counts["failed"] = sorted(a.get("id") for a in data.get("attributes", []) if failed_now(a.get("failed")))
            params = {
                "drive": self._drive_name(drive.ids if drive else [device], fallback),
                "warnings": data.get("warnings", []),
            }
            found[f"smart:{device}"] = (kind, {**params, "counts": counts})
        return found

    def smart(self) -> dict[str, dict[str, Any]]:
        """The last SMART data of the monitored drives. Blocking: SQLite.

        While the database cannot be read (its disk does not answer, the
        file is damaged), those it gave last: a drive that was failing still
        is, and the alerts of everything else go out. With those that it
        could not take (a full disk): a drive that fails now is told.
        """
        try:
            self._smart_known = self.history.smart()
            self._worked("reading the SMART data")
        except sqlite3.Error as err:
            self._failed("reading the SMART data", err)
        monitored = self._settings().monitor_drives
        newest = {**(self._smart_known or {}), **self._smart_unsaved}
        return {device: dict(data) for device, data in newest.items() if device in monitored}

    def _save_smart(self, device: str, data: dict[str, Any], ts: int, trend: dict[str, float]) -> None:
        """Keep a reading of a drive, and its counters in the trend; in memory while it cannot be saved. Blocking: SQLite."""
        self._smart_unsaved[device] = {"time": ts, **data}
        try:
            self.history.save_smart(device, data, ts)
            self._smart_unsaved.pop(device, None)
            self.history.record_smart(device, trend, ts, str(data.get("serial") or ""))
        except sqlite3.Error as err:
            self._failed("saving the SMART data", err)
        else:
            self._worked("saving the SMART data")

    @property
    def smart_refreshing(self) -> bool:
        """Whether the SMART data are being read: asked by the page, or at a run of smart_schedule."""
        return self._smart_lock.locked() or (self._smart_task is not None and not self._smart_task.done())

    def refresh_smart_soon(self) -> None:
        """Start refresh_smart in the background, unless a reading asked this way still runs."""
        if self._smart_task is not None and not self._smart_task.done():
            return
        self._smart_task = asyncio.create_task(self._refresh_smart_logged(), name="smart-refresh")

    async def _refresh_smart_logged(self) -> None:
        """refresh_smart, with an error logged: nobody waits for this task."""
        try:
            await self.refresh_smart()
        except Exception as err:  # reported, never raised: the page sees the reading over
            if self._log is not None:
                self._log(f"ERROR: cannot read the SMART data (HFC-411): {err!r}")

    async def refresh_smart(self) -> dict[str, dict[str, Any]]:
        """Read the monitored drives now. A sleeping drive keeps its previous data, marked as asleep."""
        async with self._smart_lock:
            await self._read_drives(self._settings().monitor_drives, time.time())
            return await asyncio.to_thread(self.smart)

    async def _read_drives(self, devices: Iterable[str], now: float) -> None:
        """Read the SMART data of these drives and keep it, and note which run a self-test. _smart_lock is held.

        One that is gone keeps its last data, the last there will ever be of
        a drive that died: the alert says that it is not there. One that
        sleeps keeps its last data too, marked as asleep.
        """
        previous = await asyncio.to_thread(self.smart)
        gone = await asyncio.to_thread(self.gone, previous)
        for device in devices:
            if device in gone:
                self._under_test.pop(device, None)
                continue
            job = f"reading the SMART data of {os.path.basename(device)}"
            used = await asyncio.to_thread(self.hardware.sectors, device)
            try:
                data = await self._smart_reader(device)
                self._worked(job)
            except Exception as err:  # one drive never keeps the others from being read
                self._failed(job, err)
                data = {"status": STATUS_ERROR, "messages": [f"{type(err).__name__}: {err}"]}
            self._note_test(device, data, now)
            self._sleepers.pop(device, None)
            if data.get("status") == STATUS_STANDBY:
                self._sleepers[device] = used
            old = previous.get(device)
            # That it could not be read before is nothing to keep: it answers that it sleeps.
            if data.get("status") == STATUS_STANDBY and old is not None and old.get("status") != STATUS_ERROR:
                ts = old.pop("time")
                old.update(asleep=True, testing=False)
                await asyncio.to_thread(self._save_smart, device, old, ts, {})
                continue
            if data.get("status") == STATUS_STANDBY and self._smart_known is None:
                continue  # the database may have data of this drive, and could not be read: they are not written over
            fresh = data.get("status") not in (STATUS_STANDBY, STATUS_ERROR)
            await asyncio.to_thread(self._save_smart, device, data, int(time.time()), trend_values(data) if fresh else {})
        self.smart_readings += 1
        await self._tell_tests(now)

    async def read_new_drives(self) -> None:
        """Read the monitored drives that have no SMART data at all, once each: whoever has just added one looks for it.

        Until the next run of smart_schedule, maybe hours later, it was not
        even in the Drives tab. One that is only under another name now gets
        what it had under the old one (_take_over).
        """
        monitored = self._settings().monitor_drives
        self._introduced.intersection_update(monitored)  # taken out and added again: once more
        known = await asyncio.to_thread(self.smart)
        new = [device for device in monitored if device not in known and device not in self._introduced]
        if new:
            try:
                await asyncio.to_thread(self._take_over, new)
            except sqlite3.Error as err:  # tidy() tries again before it deletes anything
                self._failed("finding the SMART data of a drive under its other names", err)
            async with self._smart_lock:
                await self._read_drives(new, time.time())
            self._introduced.update(new)

    async def read_woken_drives(self) -> None:
        """Read the monitored drives that slept at their last reading and have been used since.

        One that works for an hour a night sleeps at every run of
        smart_schedule: it would never be read again, and fail unseen. What
        it has read and written tells that it woke up: nothing is asked of
        one that sleeps.
        """
        monitored, woken = self._settings().monitor_drives, []
        for device, before in list(self._sleepers.items()):
            if device not in monitored:
                del self._sleepers[device]
                continue
            used = await asyncio.to_thread(self.hardware.sectors, device)
            # Less than before: it was taken out and put back, and counts from 0 again.
            if used is not None and (before is None or not 0 <= used - before < AWAKE_SECTORS):
                woken.append(device)
        if woken:
            async with self._smart_lock:
                await self._read_drives(woken, time.time())

    def gone(self, devices: Iterable[str]) -> set[str]:
        """Those of these drives that are not on the host. None without any drive listed: /dev is not readable then. Blocking."""
        if not self.hardware.drives(full=False):
            return set()
        return {device for device in devices if not self.hardware.dev_exists(device)}

    def _note_test(self, device: str, data: dict[str, Any], now: float) -> None:
        """Whether the drive runs a self-test, from a reading of it: one that failed says nothing, for up to LONG_TEST_GUARD."""
        since = min(self._under_test.get(device, (now, now))[0], now)  # now: the clock was set back since
        unknown = data.get("status") == STATUS_ERROR and device in self._under_test and now - since < LONG_TEST_GUARD
        if data.get("testing") or unknown:
            self._under_test[device] = (since, now)
        else:
            self._under_test.pop(device, None)

    async def _tell_tests(self, now: float) -> None:
        """Say which drives run a self-test, but for one that has run for SELFTEST_MAX; the same ones again change nothing."""
        if self._keep_awake is not None:
            await self._keep_awake(frozenset(d for d, (since, _) in self._under_test.items() if now - since < SELFTEST_MAX))

    async def _recall_selftests(self, now: float | None = None) -> None:
        """A drive that is monitored only now may be in the middle of a long self-test: follow_selftests looks.

        All of them are after a start of the web UI. So is one that was taken
        out of the settings and is back: nobody has followed its test since.
        """
        now = time.time() if now is None else now
        monitored = self._settings().monitor_drives
        self._recalled.intersection_update(monitored)
        for device in monitored:
            if device in self._recalled:
                continue
            began = await asyncio.to_thread(self._last_run, f"selftest_long_started_{device}")
            self._recalled.add(device)
            if began is not None and 0 <= now - float(began) < LONG_TEST_GUARD:
                self._under_test.setdefault(device, (float(began), 0.0))

    async def follow_selftests(self, now: float | None = None) -> None:
        """Read again the drives that run a self-test, each SELFTEST_POLL after its last reading, until it is over.

        Meanwhile they are kept from spinning down (keep_awake): the test
        does no I/O that hd-idle could see, and a drive that is stopped
        interrupts it. The reading that finds it over has its result. A
        test past SELFTEST_MAX is left to the readings of smart_schedule.
        """
        now = time.time() if now is None else now
        monitored = self._settings().monitor_drives
        due = []
        for device, (since, looked) in list(self._under_test.items()):
            if device not in monitored:
                del self._under_test[device]  # not ours to read any more
                self._recalled.discard(device)  # it may be back before the next round
            elif now - since < SELFTEST_MAX and not 0 <= now - looked < SELFTEST_POLL:
                due.append(device)
        if due:
            async with self._smart_lock:
                await self._read_drives(due, now)
        else:
            await self._tell_tests(now)

    async def run_selftests(self, now: float | None = None) -> list[tuple[str, str]]:
        """Start the self-tests that are due by their cron expressions; return (device, kind) of those started.

        A test is due from the last run of its expression for SELFTEST_GRACE,
        once per drive (AHEAD_MAX_S: a time saved by a clock that was ahead does not count). A drive asleep is left alone and tried again a
        minute later. No test starts on a drive whose long test started less
        than LONG_TEST_GUARD ago (it would abort it); the long test goes first.
        The drives of the tests started are kept from spinning down (follow_selftests).
        """
        settings = self._settings()
        now = time.time() if now is None else now
        started: list[tuple[str, str]] = []
        for kind, expression in (("long", settings.selftest_long), ("short", settings.selftest_short)):
            if not expression:
                continue
            due = parse(expression).previous(now)
            if due is None or now - due > SELFTEST_GRACE:
                continue
            for device in settings.monitor_drives:
                key = f"selftest_{kind}_{device}"
                last = await asyncio.to_thread(self._last_run, key)
                if last is not None and due <= float(last) <= now + AHEAD_MAX_S:
                    continue
                long_last = await asyncio.to_thread(self._last_run, f"selftest_long_started_{device}")
                if long_last is not None and -AHEAD_MAX_S <= now - float(long_last) < LONG_TEST_GUARD:
                    continue
                name = os.path.basename(device)
                job = f"starting the SMART {kind} self-test on {name}"
                try:
                    result = await self._selftest(device, kind)
                    self._worked(job)
                except Exception as err:  # one drive never keeps the others from theirs
                    self._failed(job, err)
                    continue
                if result.get("status") == STATUS_STANDBY:
                    continue
                runs = {key: str(now)}
                if result.get("status") == "started":
                    started.append((device, kind))
                    self._under_test[device] = (now, now)
                    if kind == "long":
                        runs[f"selftest_long_started_{device}"] = str(now)
                    if self._log is not None:
                        self._log(f"SMART {kind} self-test started on {name}")
                elif self._log is not None:
                    # Not tried again before the next run: a drive that cannot test would be tried for hours.
                    self._log(
                        f"WARNING: cannot start the SMART {kind} self-test on {name} (HFC-412): {'; '.join(result.get('messages', []))}"
                    )
                await self._note_runs(runs)
        if started:
            await self._tell_tests(now)
        return started

    async def _smart_loop(self) -> None:
        """Read the SMART data at the runs of smart_schedule; empty means only on demand.

        The expression is read again every SMART_CHECK_PERIOD, so a new one
        applies at once. The first read comes SMART_CHECK_PERIOD after the
        start; after it, a read is due when the expression ran since the last.
        A drive added in between does not wait for that (read_new_drives),
        nor does one that slept then and is awake now (read_woken_drives).
        """
        last: float | None = None
        while True:
            await asyncio.sleep(SMART_CHECK_PERIOD)
            try:
                await self._recall_selftests()
                await self.run_selftests()
                await self.follow_selftests()
                self._worked("SMART self-test")
            except Exception as err:  # the loop must outlive any error
                self._failed("SMART self-test", err)
            expression = self._settings().smart_schedule
            now = time.time()
            if not expression:
                continue
            if last is not None:
                last = min(last, now)  # in the future: the clock was set back since, and the next run counts from now
                due = parse(expression).previous(now)
                if due is None or due <= last:
                    try:
                        await self.read_new_drives()
                        await self.read_woken_drives()
                        self._worked("reading the SMART data of a new drive")
                    except Exception as err:  # the loop must outlive any error
                        self._failed("reading the SMART data of a new drive", err)
                    continue
            try:
                await self.refresh_smart()
                self._worked("SMART refresh")
                last = now
            except Exception as err:  # the loop must outlive any error; the next run may be a week away: again in a minute
                self._failed("SMART refresh", err)
