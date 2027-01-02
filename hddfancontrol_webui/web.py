"""The core API of the web UI: JSON over a Unix socket, for the gateway only.

This process runs as root (it writes the PWM files and talks to the
drives), often in a privileged container, so the network never reaches it:
gateway.py, run without privileges, holds the port, TLS, the login, the
CSRF check and the static files, and passes on only the requests it let
through, over a Unix socket that only its user can open. core_guard checks
that user again on every connection (SO_PEERCRED), and logs every change in
the audit log with the user and client address the gateway sends.

Every value is checked in settings.py; a PWM test or a manual fan value only
goes to PWM files that the host really has.
"""

from __future__ import annotations

import asyncio
import csv
import functools
import io
import logging
import os
import re
import secrets
import socket
import sqlite3
import struct
import time
from collections.abc import Awaitable, Callable, Iterable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from aiohttp import web

from .aio import cancel_and_wait
from .alerts import KIND_FANS_MISSING, KIND_SAFETY
from .backup import BackupError, make_backup, place_labels, read_backup
from .bays import BayError, Bays
from .bmc import Bmc, BmcConfigError
from .codes import code_of
from .const import (
    BMC_PWM,
    HEADER_CLIENT,
    HEADER_PROGRAM,
    HEADER_USER,
    HISTORY_MAX_HOURS,
    SOURCE_AUDIT,
    SOURCE_FAN_CONTROL,
    SOURCE_HDDFANCONTROL,
    SOURCE_SENSORS,
    SOURCE_WEBUI,
    VERSION,
)
from .cron import CronError, parse, windows
from .fancontrol import SAFETY_HOT, SAFETY_STALE
from .hardware import Hardware
from .history import History, time_window
from .httputil import json_error as _json_error
from .httputil import read_json as _read_json
from .labels import LabelError, Labels
from .monitor import Monitor
from .notify import NOTIFY_FORBIDDEN, NotifyError
from .sensors import SensorReport, scan_sensor_modules, without_driver
from .settings import Settings, SettingsError, from_dict, is_drive_path, restore_notify_url
from .supervisor import Busy, ReadOnly, SettingsBroken, Supervisor
from .templog import TempLog, split_sample

_LOGGER = logging.getLogger(__name__)

# The hardware support request (GET /api/support): the log lines it carries,
# of the sources that tell about the hardware (never the gateway's or the
# audit's, which name users and addresses), and how many of them.
SUPPORT_SOURCES = (SOURCE_SENSORS, SOURCE_HDDFANCONTROL, SOURCE_FAN_CONTROL, SOURCE_WEBUI)
SUPPORT_LOG_LINES = 30
# Addresses are masked all the same: IPv4, and a run of hex digits and
# colons that has "::" or three colons or more (a time such as 10:17:02 has two).
_SUPPORT_IPV4 = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")
_SUPPORT_IPV6 = re.compile(r"[0-9A-Fa-f:]*:[0-9A-Fa-f:]*:[0-9A-Fa-f:]*")
# A /dev/disk/by-id name (with or without its folder): most hold the drive's serial number.
_SUPPORT_BY_ID = re.compile(
    r"(?:/dev/disk/by-id/)?\b(?:ata|nvme|scsi|sata|wwn|usb|mmc|virtio|ieee1394|cciss|memstick)-[^\s,;'\"()\[\]{}<>]+"
)
# Files that only exist inside a container.
CONTAINER_MARKS = (Path("/.dockerenv"), Path("/run/.containerenv"))

Handler = Callable[[web.Request], Awaitable[web.StreamResponse]]
SensorScan = Callable[[], Awaitable[SensorReport]]

SUPERVISOR: web.AppKey[Supervisor] = web.AppKey("supervisor", Supervisor)
HARDWARE: web.AppKey[Hardware] = web.AppKey("hardware", Hardware)
TEMP_LOG: web.AppKey[TempLog] = web.AppKey("temp_log", TempLog)
HISTORY: web.AppKey[History] = web.AppKey("history", History)
MONITOR: web.AppKey[Monitor] = web.AppKey("monitor", Monitor)
LABELS: web.AppKey[Labels] = web.AppKey("labels", Labels)
BAYS: web.AppKey[Bays] = web.AppKey("bays", Bays)
SENSOR_SCAN: web.AppKey[SensorScan] = web.AppKey("sensor_scan")
STATE: web.AppKey[dict[str, Any]] = web.AppKey("state", dict)
PEERS: web.AppKey[frozenset[int] | None] = web.AppKey("peers")
AUDIT: web.AppKey[AuditLog] = web.AppKey("audit")
LOAD_MODULES: web.AppKey[bool] = web.AppKey("load_modules", bool)
# EXPERIMENTAL: the BMC of a server (bmc.Bmc), or None without one (BMC=false, tests).
BMC: web.AppKey[Bmc | None] = web.AppKey("bmc")
# Who changes the settings, or what becomes of a drive, has it (_one_at_a_time).
CHANGES: web.AppKey[asyncio.Lock] = web.AppKey("changes", asyncio.Lock)

# The same change sent again within this many seconds (a slider, a script)
# is counted instead of logged again.
AUDIT_REPEAT_S = 60.0
# The same error of the history is logged again after this long: an open page asks for it every few seconds.
HISTORY_ERROR_S = 3600.0


# ---------------------------
#   AuditLog
# ---------------------------
class AuditLog:
    """The audit lines, with a run of the same line counted: the line, then how many more came in its minute.

    The log buffer is shared with the daemons and the alerts: a manual fan
    slider sends a request at every stop, and must not push those out. The
    window is fixed (AUDIT_REPEAT_S from the logged line), and the count is
    logged when it ends, so a steady stream still shows once a minute.
    """

    def __init__(self, add: Callable[[str], None], clock: Callable[[], float] = time.monotonic) -> None:
        """Write the lines with add; clock gives the time in seconds."""
        self._add = add
        self._clock = clock
        self._last = ""
        self._time = 0.0
        self._repeats = 0
        self._timer: asyncio.TimerHandle | None = None

    def write(self, line: str) -> None:
        """Log line, or count it when it is the last one again within AUDIT_REPEAT_S of when that was logged."""
        now = self._clock()
        if line == self._last and now - self._time < AUDIT_REPEAT_S:
            self._repeats += 1
            if self._timer is None:
                try:
                    loop = asyncio.get_running_loop()
                except RuntimeError:  # no loop (a test): the count waits for the next line or flush
                    return
                self._timer = loop.call_later(AUDIT_REPEAT_S - (now - self._time), self.flush)
            return
        self.flush()
        self._add(line)
        self._last, self._time = line, now

    def flush(self) -> None:
        """Log how many times the last line came again, if it did; the next one is logged afresh."""
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None
        if self._repeats:
            self._add(f"{self._last} (and {self._repeats} more like it)")
            self._repeats = 0
        self._last = ""


# ---------------------------
#   _peer_uid
# ---------------------------
def _peer_uid(request: web.Request) -> int | None:
    """The user id of the process at the other end of a Unix socket, or None (not a Unix socket)."""
    transport = request.transport
    sock = transport.get_extra_info("socket") if transport is not None else None
    if sock is None or sock.family != socket.AF_UNIX:
        return None
    creds = sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
    _pid, uid, _gid = struct.unpack("3i", creds)
    return int(uid)


# ---------------------------
#   core_guard
# ---------------------------
@web.middleware
async def core_guard(request: web.Request, handler: Handler) -> web.StreamResponse:
    """Answer only the users of PEERS (the gateway, and root), and log every change in the audit log, failed ones too.

    The socket's mode already keeps other users out; this checks the peer
    of each connection again, in case the file mode is ever loosened.
    """
    peers = request.app[PEERS]
    if peers is not None and _peer_uid(request) not in peers:
        return _json_error(403, "forbidden")
    if request.method in ("GET", "HEAD"):
        return await _answer(request, handler)
    try:
        response = await _answer(request, handler)
    except web.HTTPException as exc:
        _audit(request, exc.status)
        raise
    except Exception:
        # aiohttp answers 500 for it: a change that failed is a change tried, and is logged too.
        _audit(request, 500)
        raise
    _audit(request, response.status)
    return response


# ---------------------------
#   _answer
# ---------------------------
async def _answer(request: web.Request, handler: Handler) -> web.StreamResponse:
    """The answer of the handler, or an error that the page can tell when history.db cannot be read: the log says why."""
    try:
        return await handler(request)
    except sqlite3.Error as err:
        state, now = request.app[STATE], time.monotonic()
        said, at = state.get("history_error", ("", 0.0))
        if str(err) != said or now - at >= HISTORY_ERROR_S:
            state["history_error"] = str(err), now
            _LOGGER.error("Cannot read history.db (HFC-605): %s", err)
        return _json_error(503, "history_unavailable")


# ---------------------------
#   _audit
# ---------------------------
def _audit(request: web.Request, status: int) -> None:
    """One line of the audit log: what changed, by whom, from where, and how it ended."""
    user = request.headers.get(HEADER_USER) or "?"
    client = request.headers.get(HEADER_CLIENT) or "?"
    # The raw path keeps %0A encoded: a client cannot add lines of its own to the log.
    path = request.rel_url.raw_path
    request.app[AUDIT].write(f"{request.method} {path} by {user!r} from {client}: {status}")


# ---------------------------
#   healthz
# ---------------------------
async def healthz(request: web.Request) -> web.Response:
    """Answer the gateway's health check: the event loop of the core is alive."""
    return web.Response(text="ok")


# ---------------------------
#   get_status
# ---------------------------
async def get_status(request: web.Request) -> web.Response:
    """State of the daemons, the fans, the PWM test and the sensor modules; never the login state (GET /api/auth has it)."""
    app = request.app
    # The pages ask for the status every few seconds while they are open. A program that does so all the time is not one
    # (gateway.forward): manual control would never end by itself.
    if HEADER_PROGRAM not in request.headers:
        app[SUPERVISOR].touch_manual()
    data = app[SUPERVISOR].status()
    alerts = app[MONITOR].alerts
    report: SensorReport = app[STATE]["sensors"]
    bmc = app[BMC]
    # Only the supervisor knows which temperatures are drives: the page must not draw a sensor as one.
    count = len(app[SUPERVISOR].sensors)  # before the sample (Supervisor.sensors)
    # Not in a thread of asyncio: when the disk of /config hangs they may all wait for it, and the page must still be told.
    latest = app[TEMP_LOG].latest()
    if latest is not None:
        _, measured = split_sample(latest, count)
        # Too old to trust, as for the fans: it says nothing of now.
        stale = app[SUPERVISOR].fans.blind(app[SUPERVISOR].settings)
        latest = {"time": latest["time"], "temps": latest["temps"], "sensors": measured, "stale": stale}
    data.update(
        version=VERSION,
        sensors=report.to_dict(),
        latest=latest,
        smart_refreshing=app[MONITOR].smart_refreshing,
        smart_readings=app[MONITOR].smart_readings,
        run=app[STATE]["run"],
        checks=app[STATE]["checks"],
        alerts=alerts.status() if alerts is not None else [],
        bmc=bmc.status() if bmc is not None else None,
        # As settings_revision: a page that is open reads the names and the bays again when somebody changed them.
        labels_revision=app[LABELS].revision,
        bays_revision=app[BAYS].revision,
        # A newer release ({version, url}) found by updates.py, or None.
        update=updates.available if (updates := app[STATE].get("updates")) is not None else None,
    )
    return web.json_response(data)


# ---------------------------
#   _hardware_snapshot
# ---------------------------
def _hardware_snapshot(app: web.Application) -> dict[str, Any]:
    """The snapshot of the host, and no_driver: the fan chips of the last scan that no driver reads now. Blocking.

    Looked at again each time and not only at the scan: the module may have been loaded since.
    """
    hardware = app[HARDWARE]
    report: SensorReport = app[STATE]["sensors"]
    chips = without_driver(report.chips, hardware)
    return {**hardware.snapshot(), "no_driver": [chip.title for chip in chips]}


# ---------------------------
#   get_hardware
# ---------------------------
async def get_hardware(request: web.Request) -> web.Response:
    """Drives, hwmon devices and fan chips without a driver of the host.

    Requests that arrive while a snapshot is being read wait for that one
    instead of starting their own: no cache, the next request after it reads
    again. Its error reaches every one of them; a client that leaves never
    cancels it for the others (shield).
    """
    state = request.app[STATE]
    task: asyncio.Task[dict[str, Any]] | None = state.get("hardware_task")
    if task is None or task.done():
        task = asyncio.create_task(asyncio.to_thread(_hardware_snapshot, request.app))
        task.add_done_callback(_snapshot_done)
        state["hardware_task"] = task
    return web.json_response(await asyncio.shield(task))


# ---------------------------
#   _snapshot_done
# ---------------------------
def _snapshot_done(task: asyncio.Task[dict[str, Any]]) -> None:
    """Take the error of a snapshot whose requests have all left, so asyncio does not warn of it; they log their own."""
    if not task.cancelled():
        task.exception()


# What is wrong with an "hours" that is out of range, with the values that the text of the error names.
_HOURS_PROBLEMS = [{"field": "hours", "code": "out_of_range", "params": {"min": 0, "max": HISTORY_MAX_HOURS}}]


# ---------------------------
#   get_history
# ---------------------------
async def get_history(request: web.Request) -> web.Response:
    """Temperatures and fan speeds of the last hours, from the database."""
    try:
        hours = float(request.query.get("hours", "6"))
    except ValueError:
        return _json_error(400, "invalid_number")
    if not 0 < hours <= HISTORY_MAX_HOURS:
        return _json_error(400, "out_of_range", _HOURS_PROBLEMS)
    return web.json_response(await asyncio.to_thread(request.app[HISTORY].query, hours))


# ---------------------------
#   _csv_cell
# ---------------------------
def _csv_cell(value: Any) -> Any:
    """A cell of the CSV: text that a spreadsheet would read as a formula gets a quote in front.

    Names and labels come from the host and the users: "=HYPERLINK(...)"
    must open as text, not run. Numbers are left as they are.
    """
    if isinstance(value, str) and value[:1] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + value
    return value


# ---------------------------
#   _history_csv
# ---------------------------
def _history_csv(series: Iterable[dict[str, Any]], labels: dict[str, str]) -> Iterator[bytes]:
    """The history as CSV text in pieces, one for each series: time (UTC), kind, name, label, value. Blocking (disk, CPU)."""
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(["time_utc", "kind", "name", "label", "value"])
    for one in series:
        label = labels.get(one["name"], "")
        for ts, value in one["points"]:
            when = datetime.fromtimestamp(ts, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
            writer.writerow([_csv_cell(cell) for cell in (when, one["kind"], one["name"], label, value)])
        yield buffer.getvalue().encode()
        buffer.seek(0)
        buffer.truncate()
    if buffer.tell():  # no series at all: the names of the columns alone
        yield buffer.getvalue().encode()


# ---------------------------
#   get_history_csv
# ---------------------------
# A CSV never holds more than this many points per series (a year of 30 s samples is a million).
CSV_MAX_POINTS = 20000
# How many runs or stretches the preview of a cron expression shows.
CRON_PREVIEW = 3


async def get_history_csv(request: web.Request) -> web.StreamResponse:
    """The history of the last hours as CSV: time (UTC), kind, name, label, value.

    Sent while it is read, one series at a time: a month of 8 drives and 6
    fans is 27 MB of text, and built whole it took this process, which
    drives the fans, past the memory that docker-compose.yml and the systemd
    unit give it.
    """
    try:
        hours = float(request.query.get("hours", "24"))
    except ValueError:
        return _json_error(400, "invalid_number")
    if not 0 < hours <= HISTORY_MAX_HOURS:
        return _json_error(400, "out_of_range", _HOURS_PROBLEMS)
    series = request.app[HISTORY].read_series(*time_window(hours, None, CSV_MAX_POINTS))
    pieces = _history_csv(series, request.app[LABELS].all())
    # Up to CSV_MAX_POINTS rows each: read and written in a thread, never on the event loop. The first one before the
    # answer begins: a database that cannot be read is still an error (_answer).
    piece = await asyncio.to_thread(next, pieces, None)
    name = f"hddfancontrol-history-{hours:g}h.csv"
    response = web.StreamResponse(
        headers={"Content-Type": "text/csv; charset=utf-8", "Content-Disposition": f'attachment; filename="{name}"'}
    )
    await response.prepare(request)
    if request.method == "HEAD":  # aiohttp would write the pieces after the headers all the same
        return response
    try:
        while piece is not None:
            await response.write(piece)
            piece = await asyncio.to_thread(next, pieces, None)
    except ConnectionResetError:
        return response  # whoever asked went away: there is nobody left to send the rest to
    except sqlite3.Error as err:
        # Too late for another answer. The connection closes without the end of this one, as in
        # gateway.forward, or the part of the file that was sent would pass for the whole.
        _LOGGER.error("Cannot read the rest of the history (HFC-605): %s", err)
        if request.transport is not None:
            request.transport.abort()
    return response


# ---------------------------
#   get_smart
# ---------------------------
async def get_smart(request: web.Request) -> web.Response:
    """The last SMART data of the monitored drives; one that is not on the host has missing: true."""
    return web.json_response(await asyncio.to_thread(request.app[MONITOR].smart_view))


# ---------------------------
#   post_smart
# ---------------------------
async def post_smart(request: web.Request) -> web.Response:
    """Read the SMART data of the monitored drives again, in the background: 202 at once.

    One drive alone may take SMARTCTL_TIMEOUT, and they are read one after
    the other: more than the gateway waits for the core (CORE_TIMEOUT_S).
    The page follows smart_readings in the status and asks GET /api/smart
    again when it changes. A reading under way is not started twice.
    """
    request.app[MONITOR].refresh_smart_soon()
    return web.json_response({"running": True}, status=202)


# ---------------------------
#   get_smart_history
# ---------------------------
async def get_smart_history(request: web.Request) -> web.Response:
    """The trend of the SMART counters of a monitored or archived drive (?device=): {series: {key: [[ts, value]]}}."""
    device = request.query.get("device", "")
    if not is_drive_path(device):
        return _json_error(400, "invalid_dev_path")
    app = request.app
    known = set(app[SUPERVISOR].settings.monitor_drives) | set(await asyncio.to_thread(app[HISTORY].archived))
    if device not in known:
        return _json_error(404, "unknown_drive")
    return web.json_response({"series": await asyncio.to_thread(app[HISTORY].smart_history, device)})


# ---------------------------
#   get_archived
# ---------------------------
async def get_archived(request: web.Request) -> web.Response:
    """The archived drives, with their last SMART data."""
    return web.json_response(await asyncio.to_thread(request.app[MONITOR].archived))


# ---------------------------
#   _one_at_a_time
# ---------------------------
def _one_at_a_time(handler: Handler) -> Handler:
    """A handler that changes the settings, or what becomes of a drive: it begins once the one before it has ended.

    Each of them looks, then changes several places one after the other:
    the settings, the marks of the archived drives, the names, the bays. A
    drive archived in the seconds that settings took to be saved lost its
    mark at the end of that: neither monitored nor archived, it was gone
    from the page, and an hour later its SMART data were deleted.
    """

    @functools.wraps(handler)
    async def run(request: web.Request) -> web.StreamResponse:
        await request.read()  # before its turn: nobody waits for a client that is slow to send
        async with request.app[CHANGES]:
            return await handler(request)

    return run


# ---------------------------
#   _drive_change
# ---------------------------
async def _drive_change(request: web.Request) -> tuple[str, set[str]] | web.Response:
    """The drive of an archive, restore or delete request ({device}) and all its names, or the error to answer.

    A drive still on the host is refused (drive_present), and so is one
    that drives the fans under any of its names (drive_controlled): if it
    came back, the fans would not follow it. That one leaves fan control in
    the settings first.
    """
    data = await _read_json(request)
    device = data.get("device") if isinstance(data, dict) else None
    if not isinstance(device, str) or not is_drive_path(device):
        return _json_error(400, "invalid_dev_path")
    names = await asyncio.to_thread(request.app[MONITOR].drive_names, device)
    if names & set(request.app[SUPERVISOR].settings.drives):
        return _json_error(409, "drive_controlled")
    return device, names


# ---------------------------
#   _presence_error
# ---------------------------
async def _presence_error(app: web.Application, device: str) -> web.Response | None:
    """The answer for a drive that cannot be told gone: here (drive_present), or /dev lists no drive (dev_unreadable); else None.

    Without any drive listed, /dev is not readable here (Monitor.smart_view
    and the missing drive alert follow the same rule): every drive would
    look gone, a present one too.
    """
    hardware = app[HARDWARE]

    def presence() -> str | None:
        if not hardware.drives(full=False):
            return "dev_unreadable"
        return "drive_present" if hardware.dev_exists(device) else None

    code = await asyncio.to_thread(presence)
    return None if code is None else _json_error(409, code)


# ---------------------------
#   _drive_answer
# ---------------------------
async def _drive_answer(request: web.Request, change: Callable[[], Awaitable[None]]) -> web.Response:
    """Run a change of the monitored drives and answer the archived drives, or the error."""
    try:
        await change()
    except Busy:
        return _json_error(409, "busy")
    except SettingsBroken:
        return _json_error(409, "settings_broken")
    except SettingsError as err:  # a list that the next start could not read
        return _json_error(400, "invalid_settings", err.problems)
    except (OSError, sqlite3.Error) as err:  # /config, or history.db (forget_drive, the archive marks)
        _LOGGER.error("Cannot change the monitored drives (HFC-103): %s", err)
        return _json_error(500, "save_failed")
    return await get_archived(request)


# ---------------------------
#   post_drive_archive
# ---------------------------
@_one_at_a_time
async def post_drive_archive(request: web.Request) -> web.Response:
    """Archive a monitored drive that is gone: no longer read nor alerted on, its SMART data and history kept."""
    found = await _drive_change(request)
    if isinstance(found, web.Response):
        return found
    device, _names = found
    app = request.app
    supervisor = app[SUPERVISOR]
    if device not in supervisor.settings.monitor_drives:
        return _json_error(404, "unknown_drive")
    if (refused := await _presence_error(app, device)) is not None:
        return refused

    async def change() -> None:
        # Marked first: the hourly tidy keeps the SMART data of an archived drive.
        await asyncio.to_thread(app[HISTORY].archive, device)
        try:
            await supervisor.set_monitor_drives(lambda drives: tuple(d for d in drives if d != device))
        except Exception:
            # Still monitored: a mark left would make it monitored and archived at once.
            await asyncio.to_thread(app[HISTORY].unarchive, device)
            raise

    return await _drive_answer(request, change)


# ---------------------------
#   post_drive_restore
# ---------------------------
@_one_at_a_time
async def post_drive_restore(request: web.Request) -> web.Response:
    """Monitor an archived drive again, here or not; its data were kept."""
    found = await _drive_change(request)
    if isinstance(found, web.Response):
        return found
    device, _names = found
    app = request.app
    supervisor = app[SUPERVISOR]
    if device not in await asyncio.to_thread(app[HISTORY].archived):
        return _json_error(404, "unknown_drive")
    if device in supervisor.settings.monitor_drives:
        # Monitored already (settings saved before the mark was taken off with them): only the mark goes.
        async def unmark() -> None:
            await asyncio.to_thread(app[HISTORY].unarchive, device)

        return await _drive_answer(request, unmark)

    async def change() -> None:
        await supervisor.set_monitor_drives(lambda drives: drives if device in drives else (*drives, device))
        await asyncio.to_thread(app[HISTORY].unarchive, device)

    return await _drive_answer(request, change)


# ---------------------------
#   post_drive_delete
# ---------------------------
@_one_at_a_time
async def post_drive_delete(request: web.Request) -> web.Response:
    """Delete an archived drive, or a monitored one that is gone, with all it left: SMART data, history, label, bay.

    It cannot be undone; the page asks first.
    """
    found = await _drive_change(request)
    if isinstance(found, web.Response):
        return found
    device, names = found
    app = request.app
    supervisor = app[SUPERVISOR]
    monitored = device in supervisor.settings.monitor_drives
    if not monitored and device not in await asyncio.to_thread(app[HISTORY].archived):
        return _json_error(404, "unknown_drive")
    if monitored and (refused := await _presence_error(app, device)) is not None:
        return refused

    async def change() -> None:
        if monitored:
            await supervisor.set_monitor_drives(lambda drives: tuple(d for d in drives if d != device))
        gone = await asyncio.to_thread(app[MONITOR].forget_drive, device)
        await asyncio.to_thread(app[LABELS].remove, gone | names)
        await asyncio.to_thread(app[BAYS].clear, gone | names)

    return await _drive_answer(request, change)


# ---------------------------
#   get_labels
# ---------------------------
async def get_labels(request: web.Request) -> web.Response:
    """The names given to drives and fans."""
    return web.json_response(request.app[LABELS].all())


# ---------------------------
#   put_labels
# ---------------------------
async def put_labels(request: web.Request) -> web.Response:
    """Name a drive or a fan, or remove its name. Fan control is not restarted."""
    data = await _read_json(request)
    key = data.get("key") if isinstance(data, dict) else None
    label = data.get("label") if isinstance(data, dict) else None
    if not isinstance(key, str) or not isinstance(label, str):
        return _json_error(400, "invalid_document")
    try:
        labels = await asyncio.to_thread(request.app[LABELS].set, key, label)
    except LabelError as err:
        return _json_error(400, err.code)
    except OSError as err:
        _LOGGER.error("Cannot save the labels (HFC-103): %s", err)
        return _json_error(500, "save_failed")
    return web.json_response(labels)


# ---------------------------
#   mask_addresses
# ---------------------------
def mask_addresses(text: str) -> str:
    """Replace the IPv4 and IPv6 addresses of a text with <address>."""

    def ipv6(match: re.Match[str]) -> str:
        found = match.group(0)
        return "<address>" if "::" in found or found.count(":") >= 3 else found

    return _SUPPORT_IPV6.sub(ipv6, _SUPPORT_IPV4.sub("<address>", text))


# ---------------------------
#   mask_drives
# ---------------------------
def mask_drives(text: str, names: dict[str, str]) -> str:
    """Replace the /dev/disk/by-id names of a text (serial numbers) with the kernel name of names, or <drive>."""
    by_name = {path.rsplit("/", 1)[-1]: kernel for path, kernel in names.items() if path.startswith("/dev/disk/by-id/")}

    def drive(match: re.Match[str]) -> str:
        return by_name.get(match.group(0).rsplit("/", 1)[-1], "<drive>")

    return _SUPPORT_BY_ID.sub(drive, text)


# ---------------------------
#   _codes_now
# ---------------------------
async def _codes_now(app: web.Application) -> list[str]:
    """The codes of what is wrong now, as the banners and the Fans tab tell it, for whoever reads a support request."""
    status, state, alerts = app[SUPERVISOR].status(), app[STATE], app[MONITOR].alerts
    sensors, hardware, fans = state["sensors"], app[HARDWARE], status["fans"]
    keys = [f"check.{problem['code']}" for problem in state["checks"]]
    for alert in alerts.status() if alerts is not None else []:
        if alert["kind"] not in (KIND_SAFETY, KIND_FANS_MISSING):  # these have a banner of their own, which says why
            keys += [f"alert.{alert['kind']}", *(f"smart.warn.{code}" for code in alert["params"].get("warnings", []))]
    outputs = await asyncio.to_thread(hardware.pwm_paths)
    shown = {
        "banner.settings_error": "file" in status["settings_unusable"],
        "banner.environment_error": "environment" in status["settings_unusable"],
        "banner.module_failed": sensors.failed,
        "banner.no_pwm": sensors.state != "running" and not outputs,
        "fans.no_driver": await asyncio.to_thread(without_driver, sensors.chips, hardware),
        "banner.read_only": status["read_only"],
        "banner.missing_pwms": status["missing_pwms"],
        "banner.failsafe": fans["auto"]["failsafe"],
        "banner.control_error": fans["error"],
        "banner.safety": fans["safety"] and fans["safety_reason"] == SAFETY_HOT,
        "banner.safety_stale": fans["safety"] and fans["safety_reason"] == SAFETY_STALE,
    }
    keys += [key for key, there in shown.items() if there]
    server = app[BMC]  # experimental
    if server is not None and (bmc := server.status()) is not None:
        keys += ["bmc.error"] if bmc["error"] else []
        back = {None: "", "stale": "bmc.stale", "no_cpu_temp": "bmc.no_cpu_temp"}
        keys.append(back.get(bmc["handback"], "bmc.handback"))
    codes = {code for key in keys if (code := code_of(key))}
    if sensors.detect_error:
        codes.add("HFC-117")  # no text of the page has it, only the log
    return sorted(codes)


# ---------------------------
#   get_support
# ---------------------------
async def get_support(request: web.Request) -> web.Response:
    """What a hardware support request needs, for the issue form the page opens on GitHub.

    The fields are named as the form's (hardware_support.yml): system, host
    (the codes of what is wrong now, the chips of the sensor scan, then the
    same lines as the form's shell block), bmc (what the web UI knows of the
    BMC, experimental) and logs. What the shell block does not have comes
    first because the page cuts the host part from its end when the link gets
    too long. Nothing leaves the host here: the page shows it all, and the
    user decides to send it. The log lines lose their addresses and the
    serial numbers in the by-id names of the drives, as the form promises.
    """
    app = request.app
    report: SensorReport = app[STATE]["sensors"]
    codes = " ".join(await _codes_now(app)) or "none"
    host = f"== problems now\n{codes}\n== sensors-detect\n{report.describe_chips()}\n"
    host += await asyncio.to_thread(app[HARDWARE].report)
    names = await asyncio.to_thread(app[HARDWARE].kernel_names)
    in_container = await asyncio.to_thread(lambda: any(mark.exists() for mark in CONTAINER_MARKS))
    runs_in = "Docker image" if in_container else "bare metal"
    lines = [line for line in app[SUPERVISOR].logs.since(0) if line["source"] in SUPPORT_SOURCES]
    # What is said of a certificate has its path, often with the name of the host on the Internet.
    lines = [line for line in lines if "TLS_" not in line["text"]][-SUPPORT_LOG_LINES:]
    logs = "\n".join(f"[{line['source']}] {line['text']}" for line in lines)
    bmc = app[BMC]
    return web.json_response(
        {
            "system": f"{runs_in} {VERSION}, kernel {os.uname().release}",
            "host": host,
            # EXPERIMENTAL: the form's ipmitool field, empty without a BMC. Not
            # masked: it has no address, and an iDRAC firmware (2.83.83.83)
            # looks like one.
            "bmc": bmc.report() if bmc is not None else "",
            "logs": mask_addresses(mask_drives(logs, names)),
        }
    )


# ---------------------------
#   get_bays
# ---------------------------
async def get_bays(request: web.Request) -> web.Response:
    """Where each drive sits in the case."""
    return web.json_response(request.app[BAYS].get())


# ---------------------------
#   put_bays
# ---------------------------
async def put_bays(request: web.Request) -> web.Response:
    """Store the bay map: {rows, cols, slots}. Fan control is not restarted."""
    data = await _read_json(request)
    try:
        bays = await asyncio.to_thread(request.app[BAYS].set, data)
    except BayError as err:
        return _json_error(400, err.code, err.problems)
    except OSError as err:
        _LOGGER.error("Cannot save the bay map (HFC-103): %s", err)
        return _json_error(500, "save_failed")
    return web.json_response(bays)


# ---------------------------
#   get_bmc
# ---------------------------
async def get_bmc(request: web.Request) -> web.Response:
    """EXPERIMENTAL: the IPMI tab: the configuration of the BMC, the server found, the models and CPU profiles."""
    bmc = request.app[BMC]
    data = bmc.describe() if bmc is not None else None
    if data is None:
        return _json_error(404, "bmc_missing")
    return web.json_response(data)


# ---------------------------
#   put_bmc
# ---------------------------
async def put_bmc(request: web.Request) -> web.Response:
    """EXPERIMENTAL: store who drives the fans of the BMC and how. Fan control is not restarted."""
    bmc = request.app[BMC]
    if bmc is None or not bmc.present:
        return _json_error(404, "bmc_missing")
    data = await _read_json(request)
    try:
        config = await asyncio.to_thread(bmc.set_config, data)
    except BmcConfigError as err:
        return _json_error(400, err.problems[0]["code"], err.problems)
    except OSError as err:
        _LOGGER.error("Cannot save the BMC configuration (HFC-103): %s", err)
        return _json_error(500, "save_failed")
    return web.json_response(config.to_dict())


# ---------------------------
#   get_cron
# ---------------------------
async def get_cron(request: web.Request) -> web.Response:
    """Check a cron expression (?expr=) and give its next runs, or with ?windows=1 its next stretches.

    For the preview under the schedule fields: {runs: [time, ...]} or
    {windows: [[start, end], ...]}, with zone. The times are the local
    wall clock of the server ("2026-11-22T03:00"), which the schedules
    follow, not the time zone of the browser. A wrong expression is a 400
    with the problem of the settings check.
    """
    expression = " ".join(request.query.get("expr", "").split())
    try:
        cron = parse(expression)
    except CronError as err:
        return _json_error(400, err.code, [{"field": "expr", "code": err.code, "params": err.params}])
    now = time.time()

    def wall(stamp: float) -> str:
        return time.strftime("%Y-%m-%dT%H:%M", time.localtime(stamp))

    zone = time.strftime("%Z", time.localtime(now))
    if request.query.get("windows") == "1":
        found = await asyncio.to_thread(windows, cron, now, CRON_PREVIEW)
        return web.json_response({"windows": [[wall(start), wall(end)] for start, end in found], "zone": zone})
    runs: list[str] = []
    after: float | None = now
    while after is not None and len(runs) < CRON_PREVIEW:
        after = cron.next(after)
        if after is not None:
            runs.append(wall(after))
    return web.json_response({"runs": runs, "zone": zone})


# ---------------------------
#   _settings_answer
# ---------------------------
def _settings_answer(supervisor: Supervisor, **more: Any) -> web.Response:
    """The settings in force, with notify_url masked (its token never leaves the core), where they come from and their revision."""
    return web.json_response(
        {"settings": supervisor.settings.masked_dict(), "source": supervisor.source, "revision": supervisor.revision, **more}
    )


# ---------------------------
#   get_settings
# ---------------------------
async def get_settings(request: web.Request) -> web.Response:
    """The settings in force and where they come from."""
    return _settings_answer(request.app[SUPERVISOR])


# ---------------------------
#   put_settings
# ---------------------------
@_one_at_a_time
async def put_settings(request: web.Request) -> web.Response:
    """Check, save and apply new settings.

    A page adds to them the revision (_settings_answer) of the settings its
    form was filled from: a fan or a sensor whose chip came back under
    another hwmon number since then is saved where it is now
    (Supervisor.apply). A document without one is taken as it is.
    """
    supervisor = request.app[SUPERVISOR]
    data = await _read_json(request)
    try:
        settings = from_dict(restore_notify_url(data, supervisor.settings))
    except SettingsError as err:
        return _json_error(400, "invalid_settings", err.problems)
    revision = data.get("revision")  # a dict: from_dict takes nothing else
    if isinstance(revision, bool) or not isinstance(revision, int):
        revision = None
    applied = await _apply(request.app, settings, revision=revision)
    return applied if isinstance(applied, web.Response) else _settings_answer(supervisor)


# ---------------------------
#   _apply
# ---------------------------
async def _apply(app: web.Application, settings: Settings, **how: Any) -> Settings | web.Response:
    """Supervisor.apply(settings, **how): the settings as they were saved, or the answer that says why they were not."""
    try:
        applied = await app[SUPERVISOR].apply(settings, **how)
    except SettingsError as err:  # a fan that is no PWM output of the host
        return _json_error(400, "invalid_settings", err.problems)
    except Busy:
        return _json_error(409, "busy")
    except OSError as err:
        _LOGGER.error("Cannot save the settings (HFC-103): %s", err)
        return _json_error(500, "save_failed")
    await _unarchive_monitored(app)
    return applied


# ---------------------------
#   get_backup
# ---------------------------
async def get_backup(request: web.Request) -> web.Response:
    """The settings and the names of drives and fans in one document, to keep in a file (backup.py)."""
    app = request.app
    return web.json_response(await asyncio.to_thread(make_backup, app[SUPERVISOR].settings, app[LABELS].all(), app[HARDWARE]))


# ---------------------------
#   post_backup
# ---------------------------
@_one_at_a_time
async def post_backup(request: web.Request) -> web.Response:
    """Check a backup, whole, then apply it: the settings, with each fan and sensor where its chip is now, and the names.

    The answer is that of the settings, with every name (labels).
    """
    app = request.app
    supervisor = app[SUPERVISOR]
    try:
        backup = read_backup(await _read_json(request), supervisor.settings)
        app[LABELS].check(backup.labels)
    except BackupError:
        return _json_error(400, "backup_invalid")
    except SettingsError as err:
        return _json_error(400, "invalid_settings", err.problems)
    except LabelError as err:
        return _json_error(400, err.code)
    applied = await _apply(app, backup.settings, backup=True)
    if isinstance(applied, web.Response):
        return applied
    try:
        placed = await asyncio.to_thread(place_labels, backup, applied, app[HARDWARE])
        labels = await asyncio.to_thread(app[LABELS].update, placed)
    except OSError as err:
        _LOGGER.error("Cannot save the labels (HFC-103): %s", err)
        return _json_error(500, "save_failed")
    return _settings_answer(supervisor, labels=labels)


# ---------------------------
#   _unarchive_monitored
# ---------------------------
async def _unarchive_monitored(app: web.Application) -> None:
    """Take the archive mark off every drive the settings in force monitor again (Settings, or a reset).

    A drive both monitored and archived could be neither restored
    (duplicate) nor deleted (drive_present), and the mark would stay. The
    settings are applied already: a failure is logged, never answered.
    """
    history = app[HISTORY]
    monitored = set(app[SUPERVISOR].settings.monitor_drives)

    def unarchive() -> None:
        for device in set(history.archived()) & monitored:
            history.unarchive(device)

    try:
        await asyncio.to_thread(unarchive)
    except sqlite3.Error as err:
        _LOGGER.error("Cannot take the archive mark off the monitored drives (HFC-605): %s", err)


# ---------------------------
#   delete_settings
# ---------------------------
@_one_at_a_time
async def delete_settings(request: web.Request) -> web.Response:
    """Delete the saved settings and use the environment again."""
    supervisor = request.app[SUPERVISOR]
    try:
        await supervisor.reset()
    except Busy:
        return _json_error(409, "busy")
    except OSError as err:
        _LOGGER.error("Cannot delete the settings (HFC-103): %s", err)
        return _json_error(500, "save_failed")
    await _unarchive_monitored(request.app)
    return _settings_answer(supervisor)


# ---------------------------
#   post_restart
# ---------------------------
async def post_restart(request: web.Request) -> web.Response:
    """Restart the daemons."""
    try:
        await request.app[SUPERVISOR].restart()
    except Busy:
        return _json_error(409, "busy")
    return web.json_response({"ok": True})


# ---------------------------
#   put_alert_ack
# ---------------------------
async def put_alert_ack(request: web.Request) -> web.Response:
    """Take note of an alert ({"key", "acknowledged": true}) or show it again (false)."""
    alerts = request.app[MONITOR].alerts
    data = await _read_json(request)
    if not isinstance(data, dict) or not isinstance(data.get("key"), str) or not isinstance(data.get("acknowledged"), bool):
        return _json_error(400, "invalid_document")
    if alerts is None:
        return _json_error(404, "unknown_alert")
    try:
        if data["acknowledged"]:
            if not await asyncio.to_thread(alerts.ack, data["key"]):
                return _json_error(404, "unknown_alert")
        else:
            await asyncio.to_thread(alerts.unack, data["key"])
    except (OSError, sqlite3.Error) as err:  # the notes are in history.db
        _LOGGER.error("Cannot save the notes on alerts (HFC-605): %s", err)
        return _json_error(500, "save_failed")
    return web.json_response({"ok": True})


# ---------------------------
#   post_notify_test
# ---------------------------
async def post_notify_test(request: web.Request) -> web.Response:
    """Send a test notification with the saved settings."""
    alerts = request.app[MONITOR].alerts
    if alerts is None or not request.app[SUPERVISOR].settings.notify_url:
        return _json_error(409, "no_notify_url")
    try:
        await alerts.test()
    except NotifyError as err:
        # A forbidden address is the settings' fault (400); any other failure the server's (502).
        return _json_error(400 if err.code == NOTIFY_FORBIDDEN else 502, err.code)
    return web.json_response({"ok": True})


# ---------------------------
#   put_manual
# ---------------------------
async def put_manual(request: web.Request) -> web.Response:
    """Enter or leave manual control."""
    data = await _read_json(request)
    enabled = data.get("enabled") if isinstance(data, dict) else None
    if not isinstance(enabled, bool):
        return _json_error(400, "invalid_document")
    try:
        await request.app[SUPERVISOR].set_manual(enabled)
    except Busy:
        return _json_error(409, "busy")
    except ReadOnly:
        return _json_error(409, "read_only")
    return web.json_response({"manual": enabled})


# ---------------------------
#   put_manual_pwm
# ---------------------------
async def put_manual_pwm(request: web.Request) -> web.Response:
    """Set one PWM output in manual control."""
    data = await _read_json(request)
    path = data.get("path") if isinstance(data, dict) else None
    value = data.get("value") if isinstance(data, dict) else None
    if not isinstance(path, str) or isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 255:
        return _json_error(400, "invalid_document")
    if path not in await asyncio.to_thread(request.app[HARDWARE].pwm_paths):
        return _json_error(400, "unknown_pwm")
    try:
        await asyncio.to_thread(request.app[SUPERVISOR].set_pwm, path, value)
    except Busy:
        return _json_error(409, "not_manual")
    except OSError as err:
        return _json_error(500, "write_failed", [{"field": "path", "code": "write_failed", "params": {"error": str(err)}}])
    return web.json_response({"ok": True})


# ---------------------------
#   post_pwm_test
# ---------------------------
async def post_pwm_test(request: web.Request) -> web.Response:
    """Start a PWM test on PWM files that the host has; with drives, those are watched meanwhile, and not the ones of the settings."""
    data = await _read_json(request)
    paths = data.get("paths") if isinstance(data, dict) else None
    if not isinstance(paths, list) or not paths or not all(isinstance(p, str) for p in paths):
        return _json_error(400, "invalid_list")
    drives = data.get("drives", [])
    if not isinstance(drives, list) or not all(isinstance(drive, str) and is_drive_path(drive) for drive in drives):
        return _json_error(400, "invalid_dev_path")
    hardware = request.app[HARDWARE]
    known = await asyncio.to_thread(hardware.pwm_paths)
    unknown = [p for p in paths if p not in known]
    if unknown:
        return _json_error(400, "unknown_pwm", [{"field": "paths", "code": "unknown_pwm", "params": {"paths": unknown}}])
    if BMC_PWM in paths:
        # The fans of a BMC never stop: there is no start and stop value to find.
        return _json_error(400, "bmc_no_test")
    here = [drive for drive in dict.fromkeys(drives) if hardware.is_block_device(drive)]
    try:
        await request.app[SUPERVISOR].start_pwm_test(list(dict.fromkeys(paths)), here)
    except Busy:
        return _json_error(409, "busy")
    except ReadOnly:
        return _json_error(409, "read_only")
    return web.json_response({"ok": True})


# ---------------------------
#   delete_pwm_test
# ---------------------------
async def delete_pwm_test(request: web.Request) -> web.Response:
    """Cancel the PWM test."""
    await request.app[SUPERVISOR].cancel_pwm_test()
    return web.json_response({"ok": True})


# ---------------------------
#   post_sensor_scan
# ---------------------------
async def post_sensor_scan(request: web.Request) -> web.Response:
    """Scan for the sensor modules again, after loading them on the host for example.

    With LOAD_SENSOR_MODULES=false no scan ever runs: sensors-detect and
    modprobe change the host, which whoever set it does not want.
    """
    if not request.app[LOAD_MODULES]:
        return _json_error(409, "scan_disabled")
    state = request.app[STATE]
    if state["sensors"].state == "running":
        return _json_error(409, "busy")
    state["sensors"] = SensorReport(state="running")
    # sensors-detect may run up to RUN_TIMEOUT, more than the gateway waits (CORE_TIMEOUT_S):
    # the scan goes on in the background, and the page follows sensors.state in the status.
    state["scan_task"] = asyncio.create_task(_scan_sensors(request.app), name="sensor-scan")
    return web.json_response(state["sensors"].to_dict(), status=202)


# ---------------------------
#   _scan_sensors
# ---------------------------
async def _scan_sensors(app: web.Application) -> None:
    """Run the scan asked by the page and keep its report; it never stays "running".

    The scan may have loaded the module of a fan chip that was missing:
    the supervisor looks for it at once (recheck_fans) instead of at its
    next PLACE_PERIOD.
    """
    state = app[STATE]
    try:
        state["sensors"] = await app[SENSOR_SCAN]()
    except Exception as err:  # never left "running": every later scan would answer busy
        state["sensors"] = SensorReport(state="done", detect_error=repr(err), finished_at=datetime.now(UTC).isoformat())
    supervisor = app[SUPERVISOR]
    try:
        await supervisor.recheck_fans()
    except Exception as err:  # the scan task ends quietly; the periodic look tries again
        supervisor.logs.add(SOURCE_WEBUI, f"ERROR: cannot look for the missing fan chips (HFC-210): {err!r}")


# ---------------------------
#   _metric_labels
# ---------------------------
def _metric_labels(**labels: Any) -> str:
    """Prometheus labels, escaped: {name="value",...}."""
    parts = []
    for name, value in labels.items():
        text = str(value).replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")
        parts.append(f'{name}="{text}"')
    return "{" + ",".join(parts) + "}"


# ---------------------------
#   get_metrics
# ---------------------------
async def get_metrics(request: web.Request) -> web.Response:
    """The state in the Prometheus text format, for Prometheus or Grafana Agent (behind the login, like the API)."""
    app = request.app
    supervisor = app[SUPERVISOR]
    status = supervisor.status()
    count = len(supervisor.sensors)  # before the sample (Supervisor.sensors)
    latest = await asyncio.to_thread(app[TEMP_LOG].latest)
    hwmons = await asyncio.to_thread(app[HARDWARE].hwmons)
    drives = await asyncio.to_thread(app[HARDWARE].drives)
    smart = await asyncio.to_thread(app[MONITOR].smart)
    gone = await asyncio.to_thread(app[MONITOR].gone, smart)
    labels = app[LABELS].all()
    alerts = app[MONITOR].alerts
    chosen = {pwm.path for pwm in supervisor.settings.pwms}
    lines: list[str] = []

    def metric(name: str, kind: str, help_text: str, samples: list[tuple[dict[str, Any], float]]) -> None:
        lines.append(f"# HELP hddfancontrol_{name} {help_text}")
        lines.append(f"# TYPE hddfancontrol_{name} {kind}")
        for sample_labels, value in samples:
            lines.append(f"hddfancontrol_{name}{_metric_labels(**sample_labels) if sample_labels else ''} {value:g}")

    metric("up", "gauge", "The web UI runs.", [({}, 1)])
    metric(
        "info",
        "gauge",
        "Version and modes.",
        [({"version": VERSION, "mode": status["mode"], "control_mode": status["control_mode"]}, 1)],
    )
    metric(
        "failsafe",
        "gauge",
        "1 when the fans run at full speed for safety.",
        [({}, int(bool(status["fans"]["auto"]["failsafe"] or status["fans"]["safety"] or status["fans"]["error"])))],
    )
    by_name = {drive.name: drive for drive in drives}
    temps: list[tuple[dict[str, Any], float]] = []
    asleep: list[tuple[dict[str, Any], float]] = []
    # Without its time, a temperature that nobody measures any more would be drawn on and on as that of now.
    if latest and not supervisor.fans.blind(supervisor.settings):
        for name, value in split_sample(latest, count)[0].items():
            kernel = name.split()[0]
            drive = by_name.get(kernel)
            label = next((labels[i] for i in (drive.ids if drive else []) if i in labels), "")
            sample = {"drive": kernel, "model": drive.model if drive else " ".join(name.split()[1:]), "label": label}
            asleep.append((sample, int(value is None)))
            if value is not None:
                temps.append((sample, value))
    metric("drive_temperature_celsius", "gauge", "Drive temperature measured by hddfancontrol.", temps)
    metric("drive_asleep", "gauge", "1 when the drive sleeps (or its probe failed).", asleep)
    pwm_samples: list[tuple[dict[str, Any], float]] = []
    rpm_samples: list[tuple[dict[str, Any], float]] = []
    for device in hwmons:
        for pwm in device.pwms:
            sample = {
                "fan": pwm.path,
                "chip": device.name,
                "label": labels.get(pwm.path, ""),
                "chosen": str(pwm.path in chosen).lower(),
            }
            if pwm.value is not None:
                pwm_samples.append((sample, round(pwm.value * 100 / 255, 1)))
            if pwm.rpm is not None:
                rpm_samples.append((sample, pwm.rpm))
    metric("fan_pwm_percent", "gauge", "PWM value of each output, in percent.", pwm_samples)
    metric("fan_rpm", "gauge", "Speed of each fan.", rpm_samples)
    speeds = status["fans"]["auto"].get("speeds") or {}
    metric(
        "fan_target_ratio",
        "gauge",
        "Speed that fan control asks of each chosen fan, from 0 to 1.",
        [({"fan": path, "label": labels.get(path, "")}, speed) for path, speed in speeds.items()],
    )
    by_id = {i: drive for drive in drives for i in drive.ids}
    health: list[tuple[dict[str, Any], float]] = []
    warnings: list[tuple[dict[str, Any], float]] = []
    for path, data in smart.items():
        drive = by_id.get(path)
        # A drive that is gone keeps the last data it gave, which say nothing of now.
        state = "missing" if path in gone else data.get("status", "")
        health.append(({"device": path, "drive": drive.name if drive else "", "status": state}, int(state == "ok")))
        warnings.append(({"device": path}, len(data.get("warnings", []))))
    metric("smart_ok", "gauge", "1 when the last SMART read found nothing wrong.", health)
    metric("smart_warnings", "gauge", "Number of SMART warnings of the drive.", warnings)
    kinds: dict[str, int] = {}
    for alert in alerts.status() if alerts is not None else []:
        kinds[alert["kind"]] = kinds.get(alert["kind"], 0) + 1
    metric(
        "alerts_active",
        "gauge",
        "Alerts in force, by kind.",
        [({"kind": kind}, count) for kind, count in sorted(kinds.items())],
    )
    return web.Response(
        text="\n".join(lines) + "\n", content_type="text/plain", charset="utf-8", headers={"Cache-Control": "no-store"}
    )


# ---------------------------
#   get_logs
# ---------------------------
async def get_logs(request: web.Request) -> web.Response:
    """Log lines newer than 'after'."""
    try:
        after = int(request.query.get("after", "0"))
    except ValueError:
        return _json_error(400, "invalid_number")
    logs = request.app[SUPERVISOR].logs
    return web.json_response({"lines": logs.since(after), "last": logs.last_seq})


# ---------------------------
#   create_app
# ---------------------------
def create_app(
    supervisor: Supervisor,
    hardware: Hardware,
    temp_log: TempLog,
    history: History,
    monitor: Monitor,
    labels: Labels,
    sensor_scan: SensorScan | None = None,
    bays: Bays | None = None,
    peers: frozenset[int] | None = None,
    load_modules: bool = True,
    bmc: Bmc | None = None,
) -> web.Application:
    """Build the core API around parts that the caller starts and stops.

    peers are the user ids that may connect (None: anyone, as in the tests
    over TCP); the gateway's and root's in production. load_modules is
    LOAD_SENSOR_MODULES: without it, POST /api/sensors/scan is refused.
    """

    async def default_scan() -> SensorReport:
        return await scan_sensor_modules(lambda text: supervisor.logs.add(SOURCE_SENSORS, text))

    app = web.Application(middlewares=[core_guard], client_max_size=64 * 1024)
    app[SUPERVISOR] = supervisor
    app[PEERS] = peers
    app[AUDIT] = AuditLog(lambda text: supervisor.logs.add(SOURCE_AUDIT, text))

    async def flush_audit(app: web.Application) -> None:
        """Log the count of the last audit line before the core stops."""
        app[AUDIT].flush()

    app.on_cleanup.append(flush_audit)

    async def stop_scan(app: web.Application) -> None:
        """Stop a sensor scan of the page that still runs when the core stops."""
        task = app[STATE].get("scan_task")
        if task is not None:
            await cancel_and_wait(task)

    app.on_cleanup.append(stop_scan)
    app[HARDWARE] = hardware
    app[BMC] = bmc
    app[TEMP_LOG] = temp_log
    app[HISTORY] = history
    app[MONITOR] = monitor
    app[LABELS] = labels
    # Without a store (tests), the map lives next to the labels.
    app[BAYS] = bays or Bays(labels.path.parent)
    app[SENSOR_SCAN] = sensor_scan or default_scan
    app[LOAD_MODULES] = load_modules
    app[CHANGES] = asyncio.Lock()
    # checks: what the startup checks found (checks.py), filled by the lifecycle of __main__. run: another one at each
    # start, for the pages that are still open from the run before.
    app[STATE] = {"sensors": SensorReport(), "checks": [], "run": secrets.token_hex(8)}
    router = app.router
    router.add_get("/healthz", healthz)
    router.add_get("/api/status", get_status)
    router.add_get("/api/hardware", get_hardware)
    router.add_get("/api/history", get_history)
    router.add_get("/api/history.csv", get_history_csv)
    router.add_get("/api/smart", get_smart)
    router.add_post("/api/smart", post_smart)
    router.add_get("/api/smart/history", get_smart_history)
    router.add_get("/api/drives/archived", get_archived)
    router.add_post("/api/drives/archive", post_drive_archive)
    router.add_post("/api/drives/restore", post_drive_restore)
    router.add_post("/api/drives/delete", post_drive_delete)
    router.add_get("/api/labels", get_labels)
    router.add_put("/api/labels", put_labels)
    router.add_get("/api/bays", get_bays)
    router.add_get("/api/support", get_support)
    router.add_put("/api/bays", put_bays)
    router.add_get("/api/bmc", get_bmc)
    router.add_put("/api/bmc", put_bmc)
    router.add_get("/api/cron", get_cron)
    router.add_get("/api/settings", get_settings)
    router.add_put("/api/settings", put_settings)
    router.add_delete("/api/settings", delete_settings)
    router.add_get("/api/backup", get_backup)
    router.add_post("/api/backup", post_backup)
    router.add_post("/api/restart", post_restart)
    router.add_post("/api/notify/test", post_notify_test)
    router.add_put("/api/alerts/ack", put_alert_ack)
    router.add_put("/api/manual", put_manual)
    router.add_put("/api/manual/pwm", put_manual_pwm)
    router.add_post("/api/pwm-test", post_pwm_test)
    router.add_delete("/api/pwm-test", delete_pwm_test)
    router.add_post("/api/sensors/scan", post_sensor_scan)
    router.add_get("/api/logs", get_logs)
    router.add_get("/metrics", get_metrics)
    return app
