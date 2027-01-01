"""Read the newest sample of the temperature log that hddfancontrol writes.

hddfancontrol runs with ``--temp-log`` and appends one line per check:

    {"time_utc": "2026-02-13T12:50:01Z",
     "measures": [{"device": "sda ST4000VN006", "temp_celcius": 41.0},
                  {"device": "sdb WD40EFRX", "temp_celcius": null}]}

A null temperature means the drive was asleep and hddfancontrol did not
wake it. Reading this log, instead of probing the drives, keeps the web UI
from waking drives or sending them a second stream of SMART commands.

Only the end of the file is read, and only when it changed, so this costs
the same however long the file gets. The history lives in the database
(history.py), not here: the log is in memory where there is a place for it
(storage.memory_dir), and is emptied before it gets large there.
"""

from __future__ import annotations

import contextlib
import json
import logging
import math
import os
import re
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .const import TEMP_LOG_KEPT
from .storage import DiskThread

_LOGGER = logging.getLogger(__name__)

# One sample is a few hundred bytes per drive; this holds a whole line for
# dozens of drives.
TAIL_BYTES = 16384
# How long latest() waits for the disk of the log.
READ_PATIENCE_S = 1.0


# ---------------------------
#   parse_line
# ---------------------------
def parse_line(line: str) -> dict[str, Any] | None:
    """Parse one line of the log into {time, temps}, or None if it is not a sample.

    When a name comes twice (a sensor listed twice in the settings, or two
    paths of it), temps holds it once: measures then keeps every [name,
    temperature] of the line, for split_sample to count.

    A temperature that is no finite number (NaN, an infinity) makes the
    whole line no sample: NaN would pass every comparison with a maximum,
    and dropping only that drive would let its fans slow down. With no
    sample, fan control runs into its stale failsafe instead.
    """
    try:
        data = json.loads(line)
        time = datetime.fromisoformat(data["time_utc"].replace("Z", "+00:00"))
        temps: dict[str, float | None] = {}
        measures: list[list[Any]] = []
        for measure in data["measures"]:
            value = measure["temp_celcius"]
            temp = None if value is None else float(value)
            if temp is not None and not math.isfinite(temp):
                return None
            temps[str(measure["device"])] = temp
            measures.append([str(measure["device"]), temp])
    except (ValueError, KeyError, TypeError, AttributeError, OverflowError):  # OverflowError: a number of 400 digits
        return None
    if time.tzinfo is None:
        time = time.replace(tzinfo=UTC)
    sample: dict[str, Any] = {"time": time.isoformat(), "temps": temps}
    if len(temps) != len(measures):
        sample["measures"] = measures
    return sample


# ---------------------------
#   split_sample
# ---------------------------
def split_sample(sample: dict[str, Any], sensors: int) -> tuple[dict[str, float | None], list[tuple[str, float | None]]]:
    """The drives of a sample, by name, and its sensors, in the order of the settings.

    hddfancontrol logs every drive first, then every hwmon input, and an
    hwmon input is always there. So the drives are every measure but the
    last sensors ones, however many drives an interface name such as 'ata'
    gave. Counted on the measures of the line, never on the names: a sensor
    listed twice has one name, and a drive would be taken for the second.
    """
    measures = [(name, temp) for name, temp in sample.get("measures") or sample["temps"].items()]
    cut = max(0, len(measures) - sensors)
    return dict(measures[:cut]), measures[cut:]


# ---------------------------
#   drop_old_logs
# ---------------------------
def drop_old_logs(path: Path) -> int:
    """Delete the logs of days gone past the TEMP_LOG_KEPT that hddfancontrol keeps from now on; return how many. Blocking.

    Up to 0.16.0 it kept one for each day, for ever: temps_00000001.jsonl.gz
    is the day before, and so on. With a limit it leaves alone those past it.
    """
    old = re.compile(rf"{re.escape(path.stem)}_([0-9]{{8}})\.jsonl\.gz")
    dropped = 0
    for file in path.parent.iterdir():
        match = old.fullmatch(file.name)
        if match is not None and int(match.group(1)) > TEMP_LOG_KEPT:
            file.unlink(missing_ok=True)
            dropped += 1
    return dropped


# ---------------------------
#   forget_logs
# ---------------------------
def forget_logs(path: Path) -> int:
    """Delete the log at path and those of the days before, and their folder once it is empty; return how many. Blocking.

    Up to 0.18.0 they were always in /config: nobody reads them there any
    more once the log is in memory.
    """
    names = re.compile(rf"{re.escape(path.stem)}(?:_[0-9]{{8}}\.jsonl\.gz|{re.escape(path.suffix)})")
    if not path.parent.is_dir():
        return 0
    logs = [file for file in path.parent.iterdir() if names.fullmatch(file.name)]
    for file in logs:
        file.unlink(missing_ok=True)
    with contextlib.suppress(OSError):  # something else is there
        path.parent.rmdir()
    return len(logs)


# ---------------------------
#   TempLog
# ---------------------------
class TempLog:
    """Follow the newest sample of the log."""

    def __init__(self, path: Path, room: int | None = None) -> None:
        """Follow this file, and empty it once it has room bytes: a file in memory (None: one on a disk, never emptied)."""
        self.path = path
        self._room = room
        self._key: tuple[int, int] | None = None
        self._latest: dict[str, Any] | None = None
        # The inode and the size the file had at the last fence(): what comes before belongs to an earlier run.
        self._fence: tuple[int, int] = (0, 0)
        # The file is read in a thread of its own, and fence() is called from another.
        self._lock = threading.Lock()
        self._disk = DiskThread("temp-log", READ_PATIENCE_S)

    def latest(self) -> dict[str, Any] | None:
        """Return the newest sample, or None before the first one of this run of hddfancontrol.

        After the daily rotation the file is empty for one interval: the
        previous sample stays, with its own time, so nothing mistakes the
        rotation for a stopped hddfancontrol. A sample from before the
        last fence() is no sample.

        Also for the event loop, where the control of the fans asks for it:
        a disk that does not answer is waited for READ_PATIENCE_S at most.
        The sample is then the one read before, and once it is too old the
        fans run at full speed.
        """
        try:
            return self._disk.call(self._read)
        except TimeoutError:
            return self._latest

    def fence(self) -> None:
        """hddfancontrol starts again: the samples written so far are not read any more.

        Which values of a sample are drives and which are sensors depends
        on the settings it was written with, so a sample of the run before
        must never be read with new ones; it would also count as fresh.

        By their place in the file, which hddfancontrol only appends to, and
        not by their time: with a clock set back, or behind after a boot (no
        battery, no network), the new samples are older than the last one of
        the run before, and all of them would be taken for old.
        """
        with self._lock:
            self._latest = None
            try:
                info = self.path.stat()
            except OSError:  # no file yet
                self._key, self._fence = None, (0, 0)
                return
            self._key, self._fence = (info.st_mtime_ns, info.st_size), (info.st_ino, info.st_size)

    def _read(self) -> dict[str, Any] | None:
        """latest(), for as long as the disk takes."""
        with self._lock:
            return self._newest()

    def _newest(self) -> dict[str, Any] | None:
        """The newest sample of the file, read again only when it changed. The lock is held."""
        try:
            info = self.path.stat()
        except OSError:
            return self._latest
        key = (info.st_mtime_ns, info.st_size)
        if key == self._key or info.st_size == 0:
            return self._latest
        self._key = key
        inode, begin = self._fence
        if info.st_ino != inode or info.st_size < begin:
            # Another file since the fence: at the first sample of a day, hddfancontrol compresses the old one.
            begin = 0
            self._fence = (info.st_ino, begin)
        sample = self._read_last(info.st_size, begin)
        if sample is not None:
            self._latest = sample
            if self._room is not None and info.st_size >= self._room:
                self._empty()
        return self._latest

    def _empty(self) -> None:
        """Give back the memory of the lines that were read. The lock is held.

        hddfancontrol only appends (O_APPEND), so it goes on at the
        beginning of the file. A line that it writes right now is lost: the
        next one comes an interval later, long before the last is too old.
        """
        try:
            os.truncate(self.path, 0)
        except OSError as err:
            _LOGGER.warning("Cannot empty %s (HFC-310): %s", self.path, err)
            return
        self._fence = (self._fence[0], 0)

    def _read_last(self, size: int, begin: int) -> dict[str, Any] | None:
        """Read the last complete line of the file, from begin on."""
        try:
            with self.path.open("rb") as handle:
                handle.seek(max(begin, size - TAIL_BYTES), os.SEEK_SET)
                tail = handle.read(TAIL_BYTES)
        except OSError as err:
            _LOGGER.warning("Cannot read %s (HFC-310): %s", self.path, err)
            return None
        # The last piece may be a line that hddfancontrol is still writing.
        for raw in reversed(tail.split(b"\n")):
            sample = parse_line(raw.decode("utf-8", errors="replace")) if raw.strip() else None
            if sample is not None:
                return sample
        return None
