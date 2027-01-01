"""Keep the list of active alerts, log them and send a notification on each change.

The monitor hands over every RECORD_PERIOD the conditions that hold now, as
{key: (kind, params)}. A key that was not there before raises an alert, and
so does one whose kind changed (a drive with a SMART warning that now
fails); a key that is gone ends it. Each change is logged (in English) and, when an
address is set, sent in the language of the settings, with the texts of the
web UI (static/i18n, keys alert.<kind>).

An alert can be taken note of: the web UI then hides it. The note is kept
in the database (table alert_notes) with the signature of the alert (its
params without the values that change at every sample), so the alert shows
again when it gets worse (a new SMART error). A note is deleted when its
alert ends (a drive or fan that is gone ends its alerts), so the same
problem coming back is shown again. After a start, the notes of the run
before wait NOTE_GRACE_S for their alert to come back: the first look knows
nothing yet of a hot drive (no sample) or of fan wear (not checked).

Notifications go through a queue with one sender task, in order: a slow or
dead server never holds up the monitor that raises the alerts. A message that
cannot be delivered now is tried again for up to a day (GIVE_UP_S), but not one
that may have arrived: it would come again and again.

An alert still on, and not taken note of, is sent again every
notify_repeat_h hours. One that was taken note of before a restart is not
sent again by the restart, unless its kind is urgent (URGENT_KINDS).

In the quiet hours (the minutes the notify_quiet cron expression matches)
only the urgent kinds are sent; the rest waits, and goes out as one
message when the quiet hours end.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import time
from collections.abc import Awaitable, Callable
from contextlib import suppress
from functools import cache, partial
from pathlib import Path
from typing import Any

from .aio import cancel_and_wait
from .codes import with_code
from .const import AHEAD_MAX_S, local_time, since_boot
from .cron import parse
from .history import History
from .notify import NotifyError, send
from .settings import NOTIFY_LANGUAGES, Settings

I18N_DIR = Path(__file__).parent / "static" / "i18n"

KIND_DRIVE_HOT = "drive_hot"
KIND_FAN_STALLED = "fan_stalled"
KIND_SMART_FAILING = "smart_failing"
KIND_SMART_WARNING = "smart_warning"
KIND_SAFETY = "safety"
KIND_FANS_MISSING = "fans_missing"
KIND_DRIVE_MISSING = "drive_missing"
KIND_FAN_DRIVE_MISSING = "fan_drive_missing"
KIND_FAN_DRIVE_LEFT_OUT = "fan_drive_left_out"
KIND_DRIVE_NO_TEMP = "drive_no_temp"
KIND_SMART_ERROR = "smart_error"
KIND_FAN_WEAR = "fan_wear"
KIND_FAN_UNWRITABLE = "fan_unwritable"
KIND_SENSORS_MISSING = "sensors_missing"
KINDS = (
    KIND_DRIVE_HOT,
    KIND_FAN_STALLED,
    KIND_SMART_FAILING,
    KIND_SMART_WARNING,
    KIND_SAFETY,
    KIND_FANS_MISSING,
    KIND_DRIVE_MISSING,
    KIND_FAN_DRIVE_MISSING,
    KIND_FAN_DRIVE_LEFT_OUT,
    KIND_DRIVE_NO_TEMP,
    KIND_SMART_ERROR,
    KIND_FAN_WEAR,
    KIND_FAN_UNWRITABLE,
    KIND_SENSORS_MISSING,
)

# The languages that write a decimal with a comma, as the page does through the browser, and the params it is for.
DECIMAL_COMMA = frozenset({"de", "es", "fr", "it", "pt", "ru"})
TEMP_PARAMS = ("temp", "max")

# Params that change at every sample: they are not part of what was taken note of.
VOLATILE_PARAMS = ("temp", "percent")
# A key with such a path names its drive for good. The name in the text is then
# not part of the note either: it can hold the kernel name (sda), which can
# change at every boot, or be a label the user changes.
STABLE_DRIVE = "/dev/disk/by-id/"
# How long after the start a note of the run before waits for its alert: the
# first temperatures, the fan wear check and the first SMART read (60 s) come
# well within it, and an alert that ended while the web UI was off loses its
# note soon enough to be shown when it comes back.
NOTE_GRACE_S = 600.0
# Messages waiting to be sent; more than this while the server is down are dropped.
QUEUE_SIZE = 100
# One that cannot be delivered is tried again after RETRY_S, then after twice as long each time up to RETRY_MAX_S, and at
# once with the next message or a new address, until it is GIVE_UP_S old: after a power cut the NAS may be up long before
# the router, the line or the server of the messages.
RETRY_S = 15.0
RETRY_MAX_S = 1800.0
GIVE_UP_S = 86400.0
# One whose connection was closed without an answer is sent this many times at most: it may have arrived each time.
UNSURE_TRIES = 3
# One delivered later than this says when it was written.
LATE_S = 300.0
# The starts of alerts are kept this long, for a summary (which covers at
# most MAX_SUMMARY_DAYS of monitor.py), in the meta table under RAISED_KEY.
RAISED_KEEP_S = 32 * 86400
# At most this many starts are kept (the newest): an alert that comes and goes
# would otherwise grow the list, rewritten at every start, without end. A
# summary then counts at most this many.
RAISED_MAX = 1000
RAISED_KEY = "alerts_raised"
# Alerts sent even in the quiet hours: something needs a hand now.
URGENT_KINDS = (
    KIND_DRIVE_HOT,
    KIND_SAFETY,
    KIND_SMART_FAILING,
    KIND_FANS_MISSING,
    KIND_FAN_UNWRITABLE,
    KIND_DRIVE_MISSING,
    KIND_FAN_DRIVE_MISSING,
    KIND_FAN_DRIVE_LEFT_OUT,
)
# At most this many held messages go in the message sent after the quiet hours.
HELD_LINES = 20
# A longer text goes out in parts. ntfy takes 4096 bytes: over that a message arrives as a file, or is refused (HTTP 400) by
# a server of one's own that takes no files. This leaves room for the time in front of a late one.
MESSAGE_BYTES = 4000
# The texts of static/i18n that the messages are made of: the others are the page's.
MESSAGE_KEYS = ("alert.", "summary.", "smart.warn.")

Condition = tuple[str, dict[str, Any]]
Sender = Callable[[str, str, str, bool], Awaitable[None]]
# When it was written (on the clock of Alerts._uptime), the text, whether it is urgent, and whether it goes out in the quiet hours.
Message = tuple[float, str, bool, bool]


# ---------------------------
#   texts
# ---------------------------
@cache
def texts(lang: str) -> dict[str, str]:
    """The texts of the messages (MESSAGE_KEYS) in lang, over the English ones."""
    data: dict[str, str] = json.loads((I18N_DIR / f"{lang}.json").read_text(encoding="utf-8"))
    own = {key: text for key, text in data.items() if key.startswith(MESSAGE_KEYS)}
    return own if lang == "en" else {**texts("en"), **own}


# ---------------------------
#   render
# ---------------------------
def render(lang: str, key: str, params: dict[str, Any]) -> str:
    """Fill the text of key in lang with params, and add its code (codes.py), as the page does.

    SMART warnings become {problems}, each with its own code, and a
    temperature gets its comma.
    """
    strings = texts(lang)
    text = strings.get(key, key)
    if "warnings" in params:
        warnings = {f"smart.warn.{code}": code for code in params["warnings"]}
        problems = " ".join(with_code(name, strings.get(name, code)) for name, code in warnings.items())
        text = text.replace("{problems}", problems)
    for name, value in params.items():
        shown = str(value)
        if name in TEMP_PARAMS and lang in DECIMAL_COMMA:
            shown = shown.replace(".", ",")
        text = text.replace("{" + name + "}", shown)
    return with_code(key, text)


# ---------------------------
#   parts
# ---------------------------
def parts(text: str) -> list[str]:
    """A text in parts of at most MESSAGE_BYTES, cut between two lines, or within one that is longer by itself."""
    found: list[str] = []
    for line in text.split("\n"):
        while len(line.encode()) > MESSAGE_BYTES:
            piece = line.encode()[:MESSAGE_BYTES].decode(errors="ignore")  # never half a character
            found.append(piece)
            line = line[len(piece) :]
        if found and len(f"{found[-1]}\n{line}".encode()) <= MESSAGE_BYTES:
            found[-1] += f"\n{line}"
        else:
            found.append(line)
    return found


# ---------------------------
#   in_quiet_hours
# ---------------------------
def in_quiet_hours(settings: Settings, now: float) -> bool:
    """Whether the minute of now (a timestamp) matches the quiet hours expression, in local time."""
    return bool(settings.notify_quiet) and parse(settings.notify_quiet).matches(now)


# ---------------------------
#   Alerts
# ---------------------------
class Alerts:
    """The alerts in force, and what to do when one starts or ends."""

    def __init__(
        self,
        settings: Callable[[], Settings],
        log: Callable[[str], None],
        sender: Sender = send,
        store: History | None = None,
        clock: Callable[[], float] = time.time,
        uptime: Callable[[], float] = since_boot,
        awake: Callable[[], float] = time.monotonic,
    ) -> None:
        """Read the address and language from settings(), log with log, send with sender.

        With store, the notes taken survive a restart in its database.
        uptime times the reminders and the age of a message: clock can jump,
        as just after a boot. awake times NOTE_GRACE_S: it stands still
        while the host sleeps, when no alert can come back.
        The texts are read now: an alert is raised on the event loop, which
        controls the fans, maybe because the disk that holds them, with the
        image of the container, does not answer any more.
        """
        for lang in NOTIFY_LANGUAGES:
            with suppress(OSError, ValueError):  # raised again by whoever uses it: a broken file keeps nothing from starting
                texts(lang)
        self._settings = settings
        self._log = log
        self._send = sender
        self._store = store
        self.active: dict[str, dict[str, Any]] = {}
        # When each of them started, and when it was last sent, on the clock of uptime.
        self._told: dict[str, tuple[float, float]] = {}
        # key -> signature of the alert when it was taken note of.
        self.acks: dict[str, str] = {}
        # The notes of the run before whose alert did not come back yet: kept until NOTE_GRACE_S after they were read.
        self._waiting: set[str] = set()
        self._uptime = uptime
        self._awake = awake
        self._recalled = awake()
        self._queue: asyncio.Queue[Message] = asyncio.Queue(QUEUE_SIZE)
        self._worker: asyncio.Task[None] | None = None
        # Set when a message that could not be delivered may work now: another one came, or the address changed.
        self._nudge = asyncio.Event()
        self._address = ""  # the one of the last look
        # Whether a message waits for its next try (_deliver): no reminders meanwhile.
        self._undelivered = False
        self._clock = clock
        # Texts held during the quiet hours.
        # The first HELD_LINES messages of the quiet hours, and how many there were in all.
        self._held: list[str] = []
        self._held_count = 0
        self._store_failed = False
        # When each kind of alert started, for the summary: kept RAISED_KEEP_S, in the store across restarts.
        self.raised: list[tuple[float, str]] = []
        # Whether what the run before left in the store is still to be read.
        self._unread = store is not None
        if store is not None:
            with suppress(sqlite3.Error):  # a /config that is full or read only, now: update() tries again
                self._recall(*self._saved(store))

    @staticmethod
    def signature(key: str, kind: str, params: dict[str, Any]) -> str:
        """What an alert is about, without the values that change at every sample or boot.

        A failing drive says so: its counts can be those of the warning it
        had before, whose note must not hide it.
        """
        left_out = (*VOLATILE_PARAMS, "drive") if STABLE_DRIVE in key else VOLATILE_PARAMS
        about = {k: v for k, v in params.items() if k not in left_out}
        if kind == KIND_SMART_FAILING:
            about["kind"] = kind
        return json.dumps(about, sort_keys=True)

    def _saved(self, store: History) -> tuple[dict[str, str], list[tuple[float, str]]]:
        """What the run before left in the store: its notes, with their signatures as signature() writes them now, and its starts.

        The notes of 0.14.1 and before hold the name of the drive, and do not
        say that a drive was failing: such a drive shows again once. Blocking.
        """
        notes = store.notes()
        for key, saved in notes.items():
            with suppress(ValueError, TypeError, AttributeError):
                about = json.loads(saved)
                notes[key] = self.signature(key, about.pop("kind", ""), about)
        raised: list[tuple[float, str]] = []
        with suppress(ValueError, TypeError):
            raised = [(float(ts), str(kind)) for ts, kind in json.loads(store.get_meta(RAISED_KEY) or "[]")]
        return notes, raised

    def _recall(self, notes: dict[str, str], raised: list[tuple[float, str]]) -> None:
        """Count what _saved read, at the start or as soon as the store can be read; what this run knows better stays."""
        self._unread = False
        self._recalled = self._awake()
        self._waiting |= notes.keys() - self.acks.keys()
        for key, signature in notes.items():
            self.acks.setdefault(key, signature)
        self.raised = raised + self.raised

    def ack(self, key: str) -> bool:
        """Take note of an active alert. Blocking. False if unknown."""
        if key not in self.active:
            return False
        signature = self.signature(key, self.active[key]["kind"], self.active[key]["params"])
        if self._store is not None:
            self._store.save_note(key, signature)
        self.acks[key] = signature  # only once it is saved: the page is told when it could not be
        return True

    def unack(self, key: str) -> None:
        """Show again what was taken note of. Blocking."""
        if key in self.acks and self._store is not None:
            self._store.delete_notes([key])
        self.acks.pop(key, None)

    async def update(self, conditions: dict[str, Condition]) -> None:
        """Raise the alerts that start now, remind of those still on, and end those that are over."""
        now = self._clock()
        settings = self._settings()
        if settings.notify_url != self._address:
            self._address = settings.notify_url
            self._nudge.set()
        count = len(self.raised)
        if self._unread and self._store is not None:
            with suppress(sqlite3.Error):  # not yet: at the next look
                self._recall(*await asyncio.to_thread(self._saved, self._store))
        for key, (kind, params) in conditions.items():
            if key in self.active and self.active[key]["kind"] == kind:
                self.active[key]["params"] = params
                continue
            # New, or of another kind now: a SMART warning that became a failure is told as one.
            self.active[key] = {"kind": kind, "params": params, "since": now}
            self._told[key] = (self._uptime(), self._uptime())
            self.raised.append((now, kind))
            self._log("ALERT: " + render("en", f"alert.{kind}", params))
            # Its note is from the run before: the user knows. What is urgent goes out all the same: the
            # web UI cannot tell whether a drive stayed hot or is hot again.
            if kind in URGENT_KINDS or self.acks.get(key) != self.signature(key, kind, params):
                self._notify(settings, kind, render(settings.notify_language, f"alert.{kind}", params), urgent=True)
        # A note lasts while the alert does: the next time it starts, it shows again.
        # One of the run before waits for its alert first: a restart does not end it.
        self._waiting -= conditions.keys()
        if self._awake() - self._recalled >= NOTE_GRACE_S:
            self._waiting.clear()
        dropped = [k for k in self.acks if k not in conditions and k not in self._waiting]
        for key in dropped:
            del self.acks[key]
        if dropped and self._store is not None:
            await self._keep(partial(self._store.delete_notes, dropped))
        for key in [k for k in self.active if k not in conditions]:
            alert = self.active.pop(key)
            self._told.pop(key, None)
            self._log("Over: " + render("en", f"alert.{alert['kind']}", alert["params"]))
            text = render(settings.notify_language, f"alert.{alert['kind']}", alert["params"])
            self._notify(settings, alert["kind"], render(settings.notify_language, "alert.over", {"text": text}), urgent=False)
        self._remind(settings, now)
        if self._held_count and not in_quiet_hours(settings, now):
            self._send_held(settings)
        # A summary covers MAX_SUMMARY_DAYS at most; a start timed by a clock that was ahead would count in all of them.
        kept = [(ts, kind) for ts, kind in self.raised if -AHEAD_MAX_S <= now - ts < RAISED_KEEP_S][-RAISED_MAX:]
        changed = len(self.raised) != count or len(kept) != len(self.raised)
        self.raised = kept
        if changed and self._store is not None:
            await self._keep(partial(self._store.set_meta, RAISED_KEY, json.dumps(self.raised)))

    async def _keep(self, write: Callable[[], None]) -> None:
        """Write to the store. A failure is logged, once until it works again: what starts and ends is told all the same."""
        try:
            await asyncio.to_thread(write)
        except sqlite3.Error as err:
            if not self._store_failed:
                self._log(f"WARNING: cannot keep the notes and the count of the alerts (HFC-605): {err}")
            self._store_failed = True
        else:
            self._store_failed = False

    def _remind(self, settings: Settings, now: float) -> None:
        """Send again the alerts still on after notify_repeat_h hours, unless taken note of.

        Not while an older message cannot be delivered: those of a whole day
        would arrive together. The first look after that one sends them.
        """
        if settings.notify_repeat_h <= 0 or self._undelivered:
            return
        up = self._uptime()  # not now: once a wrong clock was set right, everything would have lasted for years
        for key, alert in self.active.items():
            if self.acks.get(key) == self.signature(key, alert["kind"], alert["params"]):
                continue
            began, told = self._told[key]
            if up - told < settings.notify_repeat_h * 3600:
                continue
            # A reminder of something not urgent waits for the end of the quiet hours.
            if alert["kind"] not in URGENT_KINDS and in_quiet_hours(settings, now):
                continue
            self._told[key] = (began, up)
            text = render(settings.notify_language, f"alert.{alert['kind']}", alert["params"])
            hours = f"{(up - began) / 3600:.0f}"
            self._notify(
                settings,
                alert["kind"],
                render(settings.notify_language, "alert.still", {"text": text, "hours": hours}),
                urgent=True,
            )

    def _notify(self, settings: Settings, kind: str, text: str, urgent: bool) -> None:
        """Queue one message; in the quiet hours, hold it unless it is an urgent start. Never waits for the server."""
        if not settings.notify_url:
            return
        wakes = urgent and kind in URGENT_KINDS
        if in_quiet_hours(settings, self._clock()) and not wakes:
            self._hold(text)
        else:
            self._queue_message(text, urgent, wakes)

    def _hold(self, text: str) -> None:
        """Keep a message for the end of the quiet hours: only the first lines, or a night of flapping alerts would grow without end."""
        if len(self._held) < HELD_LINES:
            self._held.append(text)
        self._held_count += 1

    def _send_held(self, settings: Settings) -> None:
        """Send what the quiet hours held, as one message."""
        held, count = self._held, self._held_count
        self._held, self._held_count = [], 0
        lines = held + (["…"] if count > len(held) else [])
        text = render(settings.notify_language, "alert.held", {"count": count}) + "\n" + "\n".join(lines)
        if settings.notify_url:
            self._queue_message(text, False, False)

    def send_summary(self, text: str) -> None:
        """Send a summary (held in the quiet hours like any message that is not urgent)."""
        self._notify(self._settings(), "summary", text, urgent=False)

    def _queue_message(self, text: str, urgent: bool, wakes: bool) -> None:
        """Put a message in the queue of the sender, in parts if it is long, starting the sender if needed."""
        if self._worker is None or self._worker.done():
            self._worker = asyncio.create_task(self._send_queued(), name="notify")
        try:
            for part in parts(text):
                self._queue.put_nowait((self._uptime(), part, urgent, wakes))
        except asyncio.QueueFull:
            self._log("WARNING: too many notifications waiting, one is dropped (HFC-806)")
        else:
            self._nudge.set()

    async def _send_queued(self) -> None:
        """Send the queued messages one after the other; a failure is logged, never raised."""
        while True:
            message = await self._queue.get()
            try:
                await self._deliver(*message)
            except Exception as err:  # the sender must go on
                self._log(f"WARNING: cannot send the notification (HFC-801): {err!r}")
            finally:
                self._undelivered = False
                self._queue.task_done()

    async def _deliver(self, written: float, text: str, urgent: bool, wakes: bool) -> None:
        """Send a message to the address in force, and again while it may work later (NotifyError.again), until it is too old.

        The others wait for it: they stay in order, and a server that is down
        for one is down for all. One that may have arrived (unsure) is not
        sent more than UNSURE_TRIES times. One that comes late says when it was
        written, by a clock that may have been set since; and when the quiet
        hours have begun meanwhile, one that is not for them waits for their end.
        """
        wait, failed, unsure = RETRY_S, False, 0
        due: float | None = None  # when it is tried again, on the clock of the loop
        while (settings := self._settings()).notify_url:  # taken away meanwhile: nobody wants it any more
            age = self._uptime() - written
            when = f"[{local_time(self._clock() - age)}] " if age >= LATE_S else ""
            if not wakes and in_quiet_hours(settings, self._clock()):
                self._hold(when + text)
                return
            self._nudge.clear()
            try:
                await self._send(settings.notify_url, settings.notify_format, when + text, urgent)
            except NotifyError as err:
                unsure += err.unsure
                again = err.again and age < GIVE_UP_S and unsure < UNSURE_TRIES
                if not failed or not again:
                    self._log(f"WARNING: cannot send the notification{', trying again' if again else ''} (HFC-801): {err}")
                if not again:
                    return
            else:
                if failed:
                    self._log("The notification that could not be sent was delivered")
                return
            failed = self._undelivered = True
            if due is None:
                due = asyncio.get_running_loop().time() + wait
            try:
                async with asyncio.timeout_at(due):
                    await self._nudge.wait()  # a try at once, which neither puts off the next one nor makes the pauses longer
            except TimeoutError:
                wait, due = min(2 * wait, RETRY_MAX_S), None

    async def flush(self) -> None:
        """Wait until every queued message was sent or failed."""
        await self._queue.join()

    async def stop(self) -> None:
        """Stop the sender; messages still queued are dropped."""
        if self._worker is not None:
            await cancel_and_wait(self._worker)
            self._worker = None

    async def test(self) -> None:
        """Send a test message with the settings in force. Raise NotifyError, and say why in the log that the page shows."""
        settings = self._settings()
        if not settings.notify_url:
            raise NotifyError("no address")
        text = render(settings.notify_language, "alert.test", {})
        try:
            await self._send(settings.notify_url, settings.notify_format, text, False)
        except NotifyError as err:
            self._log(f"WARNING: cannot send the test notification (HFC-801): {err}")
            raise

    def status(self) -> list[dict[str, Any]]:
        """The alerts in force, oldest first, as JSON-ready data."""
        return [
            {"key": key, **alert, "acknowledged": self.acks.get(key) == self.signature(key, alert["kind"], alert["params"])}
            for key, alert in sorted(self.active.items(), key=lambda item: item[1]["since"])
        ]
