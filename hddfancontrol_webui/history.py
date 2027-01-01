"""History of temperatures and fan speeds, and the last SMART data, in SQLite.

The database is /config/history.db. A series is one thing measured over time:
the temperature of a drive or a hwmon input, or the PWM (in %) or the speed
(in RPM) of a fan. Every sample is a time in seconds and a value. It also
keeps the notes taken on alerts (alerts.py), and the trend of the SMART
counters: one reading per drive per day (record_smart), which the purge of
history_days does not touch: a counter that grows over months is the point.

The samples are not written as they come: record() keeps them in memory, and
flush() writes all those that wait in one transaction, every history_write_s
seconds (monitor.py). Every sample writes a page of each series, so a disk
that wears out (a USB stick, an SD card) is spared by writing less often.
Whoever reads the samples has those that wait written first: nobody sees a
history that lags behind, unless the disk takes nothing.

It cleans itself: purge() deletes old samples and the series left without
any, and forget_smart() the SMART data of drives no longer monitored (an
archived drive keeps its own: the caller keeps it). forget_drive() drops
everything of one drive, when the user deletes a drive that is gone.

Long windows are answered by averaging the samples of equal time buckets in
SQL, so a month never sends more than HISTORY_MAX_POINTS points per series.

A file that turns out to be damaged is set aside, and a new one goes on with
all that can still be read of it (_mend, _take_over).

Every method but record() blocks, and the web server calls them from worker
threads. The database itself is used by one thread of its own
(storage.DiskThread), which nobody waits for longer than PATIENCE_S: when the
disk of /config does not answer they raise sqlite3.OperationalError, and the alerts, the page and the
rest go on without the history. So they do from the start when the database
cannot be opened (a /config that is full or read only): each use tries again.
"""

from __future__ import annotations

import contextlib
import functools
import json
import logging
import math
import shutil
import sqlite3
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any, Concatenate, ParamSpec, TypeVar

from .const import AHEAD_MAX_S, HISTORY_MAX_HOURS, HISTORY_MAX_POINTS
from .storage import DiskThread

_LOGGER = logging.getLogger(__name__)

P = ParamSpec("P")
R = TypeVar("R")

# How long whoever asks waits for the database, and for what may have a year of samples to delete.
PATIENCE_S = 30.0
LONG_PATIENCE_S = 120.0

KINDS = ("temp", "pwm", "rpm")

# At most this many calls of record() wait to be written: the monitor makes two every RECORD_PERIOD, so two hours of them,
# twice the longest history_write_s. While the disk takes nothing the oldest are lost, and not the memory of the core.
WAITING_MAX = 480

# What SQLite answers for a file that is no history of ours, now or ever: damaged, no database, or with other tables.
# Anything else is about the disk or about somebody who has the file open: it may be over at the next try.
_NOT_A_HISTORY = (sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB, sqlite3.SQLITE_ERROR)

# A damaged database is mended once in this time at most: on a disk that goes bad it would be again and again, with a copy
# each time. A taking over that fails (a full disk) waits TAKE_OVER_PAUSE_S for the next try, since it begins anew.
MEND_PAUSE_S = 86400.0
TAKE_OVER_PAUSE_S = 3600.0
# How much later the reading of a series goes on after a damaged page, and twice as much each time until it can: a page
# holds about two hours of samples.
SKIP_S = 900
# No sample is as large as this, in °C, % or RPM.
VALUE_MAX = 1e6
# The meta key with the name of the file whose samples are still to be taken over, for the next run.
ASIDE_KEY = "aside"

# How the small tables are taken over from a damaged database: from both ends, so that a damaged page costs little more
# than what it held. What the new one has already is newer. Without its series a sample is worth nothing, and all of them
# are in one page: the second time they are read from the index of their names, which has them too.
_SMALL_TABLES = (
    (
        "SELECT id, kind, name FROM series ORDER BY id",
        "SELECT id, kind, name FROM series ORDER BY kind, name",
        "INSERT OR IGNORE INTO series (id, kind, name) VALUES (?, ?, ?)",
    ),
    (
        "SELECT device, ts, data FROM smart ORDER BY rowid",
        "SELECT device, ts, data FROM smart ORDER BY rowid DESC",
        "INSERT OR IGNORE INTO smart (device, ts, data) VALUES (?, ?, ?)",
    ),
    (
        "SELECT key, signature, ts FROM alert_notes ORDER BY rowid",
        "SELECT key, signature, ts FROM alert_notes ORDER BY rowid DESC",
        "INSERT OR IGNORE INTO alert_notes (key, signature, ts) VALUES (?, ?, ?)",
    ),
    (
        "SELECT key, value FROM meta WHERE key != 'aside' ORDER BY rowid",  # ASIDE_KEY: of an older one
        "SELECT key, value FROM meta WHERE key != 'aside' ORDER BY rowid DESC",
        "INSERT OR IGNORE INTO meta (key, value) VALUES (?, ?)",
    ),
    (
        "SELECT device, ts, key, value FROM smart_history ORDER BY device, key, ts",
        "SELECT device, ts, key, value FROM smart_history ORDER BY device DESC, key DESC, ts DESC",
        "INSERT OR IGNORE INTO smart_history (device, ts, key, value) VALUES (?, ?, ?, ?)",
    ),
    (
        "SELECT device, ts FROM archived ORDER BY rowid",
        "SELECT device, ts FROM archived ORDER BY rowid DESC",
        "INSERT OR IGNORE INTO archived (device, ts) VALUES (?, ?)",
    ),
)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS series (
    id INTEGER PRIMARY KEY,
    kind TEXT NOT NULL,
    name TEXT NOT NULL,
    UNIQUE (kind, name)
);
CREATE TABLE IF NOT EXISTS samples (
    series INTEGER NOT NULL REFERENCES series (id),
    ts INTEGER NOT NULL,
    value REAL NOT NULL,
    PRIMARY KEY (series, ts)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS samples_ts ON samples (ts);
CREATE TABLE IF NOT EXISTS smart (
    device TEXT PRIMARY KEY,
    ts INTEGER NOT NULL,
    data TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS alert_notes (
    key TEXT PRIMARY KEY,
    signature TEXT NOT NULL,
    ts INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS smart_history (
    device TEXT NOT NULL,
    ts INTEGER NOT NULL,
    key TEXT NOT NULL,
    value REAL NOT NULL,
    PRIMARY KEY (device, key, ts)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS archived (
    device TEXT PRIMARY KEY,
    ts INTEGER NOT NULL
);
"""

# The average of a series in each bucket of time that holds a sample. It goes from one bucket to the next along the
# key (series, ts), where the samples are in order already. Grouping them all in one statement, SQLite found each one
# by its time and then sorted them: 17 s for a year of 8 drives and 6 fans, against 1 s, on a fast processor.
_BUCKETS = """
WITH RECURSIVE buckets (at) AS (
    SELECT (SELECT ts FROM samples WHERE series = :series AND ts BETWEEN :start AND :end ORDER BY ts LIMIT 1) / :size * :size
    UNION ALL
    SELECT (SELECT ts FROM samples WHERE series = :series AND ts BETWEEN at + :size AND :end ORDER BY ts LIMIT 1) / :size * :size
    FROM buckets WHERE at IS NOT NULL
)
SELECT at, (
    SELECT AVG(value) FROM samples WHERE series = :series AND ts BETWEEN MAX(at, :start) AND MIN(at + :size - 1, :end)
) FROM buckets WHERE at IS NOT NULL ORDER BY at
"""

# The alerts and the meta keys that belong to one monitored drive (alerts.py, monitor.py).
DRIVE_ALERT_KEYS = ("missing:{}", "smart:{}", "smart_error:{}")
SERIAL_KEY = "smart_serial:{}"  # the serial number of the drive that the trend of this name is of
DRIVE_META_KEYS = ("selftest_short_{}", "selftest_long_{}", "selftest_long_started_{}", "drive_ids:{}", SERIAL_KEY)


# ---------------------------
#   time_window
# ---------------------------
def time_window(hours: float, now: float | None, max_points: int) -> tuple[int, int, int]:
    """The start and the end of the last hours, and the size of a bucket that makes at most max_points of them."""
    end = int(now or time.time())
    start = end - int(hours * 3600)
    return start, end, max(1, -(-(end - start) // max_points))


# ---------------------------
#   _is_damage
# ---------------------------
def _is_damage(err: sqlite3.DatabaseError) -> bool:
    """Whether an error says that a part of the file is damaged: it makes no sense, or the disk cannot read it any more.

    ZFS and Btrfs give an error for a block whose checksum is wrong. Any
    other error of the disk may be over at the next try.
    """
    code = getattr(err, "sqlite_errorcode", None)
    if code is None:  # an error of Python: of these, a text that is none any more
        return str(err).startswith("Could not decode")
    return bool(code & 0xFF in (sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB) or code == sqlite3.SQLITE_IOERR_READ)


# ---------------------------
#   _Readable
# ---------------------------
class _Readable:
    """The rows of a query up to the first that cannot be read; broken says that there was one."""

    def __init__(self, db: sqlite3.Connection, query: str, params: tuple[Any, ...] = ()) -> None:
        """Ask nothing yet: the rows are read as they are taken."""
        self._db, self._query, self._params = db, query, params
        self.broken = False

    def __iter__(self) -> Iterator[tuple[Any, ...]]:
        """The rows, one after the other."""
        try:
            yield from self._db.execute(self._query, self._params)
        except sqlite3.DatabaseError:
            self.broken = True


# ---------------------------
#   _on_disk
# ---------------------------
def _on_disk(
    patience: float | None = None, mend: bool = True
) -> Callable[[Callable[Concatenate[History, P], R]], Callable[Concatenate[History, P], R]]:
    """Run a method of History in the thread that uses the database, and wait patience seconds at most (None: PATIENCE_S).

    A method made so must not call another one: it would wait for itself.
    When it finds the file damaged, and that can be mended (unless mend is
    False), it runs once more.
    """

    def wrap(method: Callable[Concatenate[History, P], R]) -> Callable[Concatenate[History, P], R]:
        def run(self: History, /, *args: P.args, **kwargs: P.kwargs) -> R:
            try:
                return method(self, *args, **kwargs)
            except sqlite3.DatabaseError as err:
                if not mend or not self._mend(err):
                    raise
            return method(self, *args, **kwargs)

        @functools.wraps(method)
        def call(self: History, /, *args: P.args, **kwargs: P.kwargs) -> R:
            try:
                return self._disk.call(functools.partial(run, self, *args, **kwargs), patience)
            except TimeoutError as err:  # for the callers, an error of the database like the others
                raise sqlite3.OperationalError(str(err)) from None

        return call

    return wrap


# ---------------------------
#   History
# ---------------------------
class History:
    """Store and read the samples."""

    def __init__(self, path: Path) -> None:
        """Open, or create, the database. When it cannot be used now, the error is logged and every use tries again.

        The history is not worth a core that does not start: it controls
        the fans, and a NAS may well start with a /config that is full.
        """
        self._path = path
        self._disk = DiskThread("history", PATIENCE_S)
        # The samples of record() that are not in the database yet, with their times. The lock is for these alone:
        # the database is used by the disk thread only.
        self._waiting: list[tuple[int, list[tuple[str, str, float]]]] = []
        self._lock = threading.Lock()
        self._series: dict[tuple[str, str], int] = {}
        # The database set aside whose samples are still to be taken over, and when that may be tried (monotonic).
        self._aside: Path | None = None
        self._take_over_at = -math.inf
        self._mended_at = -math.inf
        self._connection: sqlite3.Connection | None = None
        try:
            self._connection = self._connect()
        except sqlite3.Error as err:
            _LOGGER.error(
                "%s cannot be used: %s. The web UI goes on without the history, and tries again (HFC-605)", path, err
            )

    @property
    def _db(self) -> sqlite3.Connection:
        """The database, opened now when it could not be before. Raises sqlite3.Error. Only for the disk thread."""
        if self._connection is None:
            self._connection = self._connect()
            _LOGGER.info("%s can be used now: the history goes on", self._path)
        return self._connection

    def _connect(self) -> sqlite3.Connection:
        """Open, or create, the database; a corrupt one is set aside and a new one made. Raises sqlite3.Error.

        A file that is no history (a power cut on a bad disk, a stray copy)
        gives way to a new one, and the error is logged. One that only cannot
        be used now stays: the disk is full or read only, or another program
        has it.
        """
        path = self._path
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            try:
                return self._open(path)
            except sqlite3.DatabaseError as err:
                code = getattr(err, "sqlite_errorcode", None)  # None: a text that Python cannot decode
                if code is not None and code & 0xFF not in _NOT_A_HISTORY:  # the low byte of an extended code
                    raise
                return self._start_again(err)
        except OSError as err:  # the folder cannot be made, or the file cannot be renamed
            raise sqlite3.OperationalError(str(err)) from err

    def _start_again(self, err: sqlite3.DatabaseError) -> sqlite3.Connection:
        """Set the file aside, and open a new one with what can be read of its small tables. Raises sqlite3.Error, OSError.

        It is renamed history.db.corrupt-<time>, with its -wal and -shm
        files. The small tables come at once, since the alerts look for
        their notes at the start; the samples may take minutes, and nothing
        waits for them there: flush() brings them (_take_over).
        """
        path = self._path
        stamp = time.strftime("%Y%m%d-%H%M%S")
        aside = path.with_name(f"{path.name}.corrupt-{stamp}")
        for suffix in ("-wal", "-shm", ""):  # the database last: a new one must never find the -wal of another
            part = path.with_name(path.name + suffix)
            if part.exists():
                part.rename(aside.with_name(aside.name + suffix))
        _LOGGER.error("%s is corrupt (%s): set aside as %s, starting a new history (HFC-606)", path, err, aside.name)
        self._aside, self._take_over_at = aside, -math.inf
        db = self._open(path)
        with contextlib.suppress(sqlite3.Error):  # flush() tries again
            with contextlib.closing(self._open_aside(aside)) as old:
                self._take_small_tables(old, db)
            db.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)", (ASIDE_KEY, aside.name))
        return db

    @staticmethod
    def _open_aside(aside: Path) -> sqlite3.Connection:
        """The database set aside: nobody else needs it, and its file system may not share memory (_open)."""
        old = sqlite3.connect(f"{aside.resolve().as_uri()}?mode=rw", uri=True, isolation_level=None)
        old.execute("PRAGMA locking_mode=EXCLUSIVE")
        old.execute("PRAGMA writable_schema=ON")  # or SQLite reads nothing at all of a file that was cut short
        return old

    def _take_small_tables(self, old: sqlite3.Connection, db: sqlite3.Connection) -> None:
        """Bring all but the samples from the database set aside, as far as it can be read."""
        db.execute("BEGIN")
        try:
            for forward, backward, insert in _SMALL_TABLES:
                rows = _Readable(old, forward)
                db.executemany(insert, rows)
                if rows.broken:
                    db.executemany(insert, _Readable(old, backward))
            db.execute("COMMIT")
        except sqlite3.Error:
            if db.in_transaction:
                with contextlib.suppress(sqlite3.Error):
                    db.execute("ROLLBACK")
            raise
        self._read_series_ids(db)

    def _read_series_ids(self, db: sqlite3.Connection) -> None:
        """Know the series that the database has."""
        self._series = {(kind, name): series_id for series_id, kind, name in db.execute("SELECT id, kind, name FROM series")}

    def _mend(self, err: sqlite3.DatabaseError) -> bool:
        """Go on with a new database when an error says that a part of this one is damaged. False when it does not, or not now.

        One damaged page is enough for every chart that reaches it to fail,
        and for the purge: the file then grew for ever.
        """
        now = time.monotonic()
        if self._connection is None or not _is_damage(err) or now - self._mended_at < MEND_PAUSE_S:
            return False
        self._mended_at = now
        try:
            size = self._path.stat().st_size
            if shutil.disk_usage(self._path.parent).free < size:
                _LOGGER.error(
                    "%s is damaged (%s), and there is no room to copy what can be read of it (HFC-606)", self._path, err
                )
                return False
            self._connection.close()
            self._connection = None  # opened again at the next use when what follows fails
            self._connection = self._start_again(err)
        except OSError as failure:
            raise sqlite3.OperationalError(str(failure)) from err
        return True

    @property
    def behind(self) -> bool:
        """Whether samples of a damaged database are still to be taken over, which flush() does now."""
        return self._aside is not None and time.monotonic() >= self._take_over_at

    def _take_over(self, aside: Path) -> None:
        """Bring the samples of the database set aside, as far as they can be read. Raises sqlite3.Error.

        What is there already is skipped: a stop in the middle costs only
        time, since meta remembers the file.
        """
        self._take_over_at = time.monotonic() + TAKE_OVER_PAUSE_S
        db, taken, known = self._db, 0, dict[int, tuple[str, str]]()
        if aside.exists():
            with contextlib.closing(self._open_aside(aside)) as old:
                self._take_small_tables(old, db)
                begin = int(time.time() - HISTORY_MAX_HOURS * 3600 - AHEAD_MAX_S)  # older ones are not kept anyway
                first = next(iter(_Readable(old, "SELECT MIN(ts) FROM samples")), (None,))[0]
                begin = max(begin, first) if isinstance(first, int) else begin
                for query in _SMALL_TABLES[0][:2]:
                    known = {row[0]: row[1:] for row in _Readable(old, query)} | known
                for old_id, (kind, name) in known.items():
                    taken += self._take_series(old, old_id, self._series_id(kind, name), begin)
        db.execute("DELETE FROM meta WHERE key = ?", (ASIDE_KEY,))
        self._aside = None
        _LOGGER.warning("%d samples of %s could be read, and are in the new history (HFC-606)", taken, aside.name)

    def _take_series(self, old: sqlite3.Connection, old_id: int, new_id: int, begin: int) -> int:
        """Bring the samples of one series from begin on; return how many. After a damaged page it goes on a little later.

        SQLite does not see a few bytes that changed within a page: what
        cannot be a sample is left out, or every chart would fail for it.
        """
        db, taken, after, skip, end = self._db, 0, begin - 1, SKIP_S, time.time() + AHEAD_MAX_S
        while after < end:
            rows = _Readable(old, "SELECT ts, value FROM samples WHERE series = ? AND ts > ? ORDER BY ts", (old_id, after))
            before = after

            def samples(rows: _Readable = rows) -> Iterator[tuple[int, int, float]]:
                nonlocal after
                for ts, value in rows:
                    if isinstance(ts, int) and isinstance(value, float) and begin <= ts <= end and abs(value) < VALUE_MAX:
                        after = ts
                        yield new_id, ts, value

            db.execute("BEGIN")
            try:
                taken += db.executemany(
                    "INSERT OR IGNORE INTO samples (series, ts, value) VALUES (?, ?, ?)", samples()
                ).rowcount
                db.execute("COMMIT")
            except sqlite3.Error:
                if db.in_transaction:
                    with contextlib.suppress(sqlite3.Error):
                        db.execute("ROLLBACK")
                raise
            if not rows.broken:
                break
            skip = SKIP_S if after > before else 2 * skip
            after += skip
        return taken

    def _open(self, path: Path, alone: bool = False) -> sqlite3.Connection:
        """Connect to the database, set it up and read the series. Raises sqlite3.DatabaseError.

        WAL keeps an index in a file that every program with the database
        open maps in its memory, and some file systems cannot do that
        (mergerfs without its cache of files, and others on FUSE): SQLite
        gives an I/O error then. With alone no other program can open the
        database, and the index is in the memory of this one.
        """
        db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        try:
            if alone:
                db.execute("PRAGMA locking_mode=EXCLUSIVE")
            # WAL writes a sample without waiting for the disk; NORMAL is safe with WAL.
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("PRAGMA synchronous=NORMAL")
            db.executescript(_SCHEMA)
            self._read_series_ids(db)
            if self._aside is None and (row := db.execute("SELECT value FROM meta WHERE key = ?", (ASIDE_KEY,)).fetchone()):
                self._aside = path.with_name(Path(row[0]).name)  # the run before was stopped in the middle
        except sqlite3.DatabaseError as err:
            db.close()
            if not alone and getattr(err, "sqlite_errorcode", 0) & 0xFF == sqlite3.SQLITE_IOERR:
                db = self._open(path, alone=True)
                _LOGGER.info("%s: its file system cannot share memory, so only the web UI can open it while it runs", path)
                return db
            raise
        return db

    @_on_disk(mend=False)
    def close(self) -> None:
        """Write the samples that wait and close the database, if it is open."""
        if self._connection is not None:
            try:
                self._write_waiting()
            finally:
                self._connection.close()

    def _series_id(self, kind: str, name: str) -> int:
        """Return the id of a series, creating it the first time. Only for the methods that run on the disk thread."""
        key, db = (kind, name), self._db  # first: opened only now, it reads the series that the file has
        if key not in self._series:
            cursor = db.execute("INSERT INTO series (kind, name) VALUES (?, ?)", key)
            if cursor.lastrowid is None:
                raise sqlite3.DatabaseError(f"No id for the series {key}")
            self._series[key] = cursor.lastrowid
        return self._series[key]

    def record(self, ts: int, values: list[tuple[str, str, float]]) -> None:
        """Take (kind, name, value) samples measured at ts, for the next flush(). A repeated sample is ignored. Never blocks."""
        with self._lock:
            self._waiting.append((ts, values))
            del self._waiting[:-WAITING_MAX]

    @_on_disk()
    def flush(self) -> None:
        """Write the samples that wait. When it fails (sqlite3.Error) they go on waiting, for the next time.

        Then the samples of a damaged database are taken over, if there is
        one. That can take minutes: whoever uses the history meanwhile is told
        that the disk does not answer.
        """
        self._write_waiting()
        if self._aside is not None and self.behind:
            self._take_over(self._aside)

    def _write_waiting(self) -> None:
        """Write the samples that wait, in one transaction. Only for the methods that run on the disk thread."""
        with self._lock:
            taken, self._waiting = self._waiting, []
        if not taken:
            return
        try:
            rows = [(self._series_id(kind, name), ts, value) for ts, values in taken for kind, name, value in values]
            self._db.execute("BEGIN")
            try:
                self._db.executemany("INSERT OR IGNORE INTO samples (series, ts, value) VALUES (?, ?, ?)", rows)
                # A COMMIT that fails with SQLITE_BUSY leaves the transaction open, as SQLite documents.
                self._db.execute("COMMIT")
            except sqlite3.Error:
                # Left open, the transaction would make every later BEGIN fail. SQLite may
                # have rolled it back itself already (a full disk): then there is nothing to undo.
                if self._db.in_transaction:
                    with contextlib.suppress(sqlite3.Error):
                        self._db.execute("ROLLBACK")
                raise
        except sqlite3.Error:
            with self._lock:
                self._waiting = (taken + self._waiting)[-WAITING_MAX:]
            raise

    def _up_to_date(self) -> sqlite3.Connection:
        """The database for whoever reads the samples, with those that waited in it. Only for the disk thread.

        A disk that is full or read only takes none, but what it has can be
        read, and the purge can make room in the database. flush() reports it.
        """
        with contextlib.suppress(sqlite3.Error):
            self._write_waiting()
        return self._db

    def purge(self, days: int, now: float | None = None) -> int:
        """Delete the samples older than days, then the series left empty; return how many samples.

        At most a day of them at a time: with a history made much shorter
        (months to delete), whoever asks for something meanwhile does not
        wait for the end, and the alerts go out.
        """
        limit = int((now or time.time()) - days * 86400)
        deleted = 0
        while (oldest := self.oldest()) is not None and oldest < limit:
            deleted += self._delete_before(min(oldest + 86400, limit))
        self._drop_empty_series()
        return deleted

    @_on_disk()
    def _delete_before(self, limit: int) -> int:
        """Delete the samples older than limit; return how many."""
        return self._db.execute("DELETE FROM samples WHERE ts < ?", (limit,)).rowcount

    @_on_disk()
    def _drop_empty_series(self) -> None:
        """Delete the series without samples: a drive or fan gone for longer than the history leaves one behind."""
        empty = self._db.execute(
            "SELECT id, kind, name FROM series WHERE NOT EXISTS (SELECT 1 FROM samples WHERE series = series.id)"
        ).fetchall()
        for series_id, kind, name in empty:
            self._db.execute("DELETE FROM series WHERE id = ?", (series_id,))
            self._series.pop((kind, name), None)

    def query(self, hours: float, now: float | None = None, max_points: int = HISTORY_MAX_POINTS) -> dict[str, Any]:
        """Return every series of the last hours, averaged into at most max_points buckets."""
        start, end, bucket = time_window(hours, now, max_points)
        return {"start": start, "end": end, "bucket": bucket, "series": list(self.read_series(start, end, bucket))}

    def read_series(self, start: int, end: int, bucket: int) -> Iterator[dict[str, Any]]:
        """Each series between two times, averaged in buckets, read only when it is asked for.

        The database is asked for one series at a time: the recorder never
        waits for a whole year to be read. Whoever sends them one by one (the
        CSV) never holds more than one in memory.
        """
        for series_id, kind, name in self._names():
            rows = self._points({"series": series_id, "start": start, "end": end, "size": bucket})
            if rows:
                yield {"kind": kind, "name": name, "points": [[ts, round(value, 2)] for ts, value in rows]}

    @_on_disk()
    def _names(self) -> list[tuple[int, str, str]]:
        """(id, kind, name) of every series."""
        return self._up_to_date().execute("SELECT id, kind, name FROM series ORDER BY kind, name").fetchall()

    @_on_disk()
    def _points(self, window: dict[str, int]) -> list[tuple[int, float]]:
        """(time, average) of the buckets of one series."""
        return self._up_to_date().execute(_BUCKETS, window).fetchall()

    @_on_disk()
    def save_smart(self, device: str, data: dict[str, Any], ts: int | None = None) -> None:
        """Keep the last SMART data of a drive."""
        self._db.execute(
            "INSERT OR REPLACE INTO smart (device, ts, data) VALUES (?, ?, ?)",
            (device, int(ts or time.time()), json.dumps(data)),
        )

    @_on_disk()
    def smart(self) -> dict[str, dict[str, Any]]:
        """Return the last SMART data of every drive, with its time."""
        found = {}
        for device, ts, data in self._db.execute("SELECT device, ts, data FROM smart").fetchall():
            with contextlib.suppress(ValueError, TypeError):  # damaged: that drive is read again, and the others count
                found[device] = {"time": ts, **json.loads(data)}
        return found

    @_on_disk()
    def forget_smart(self, keep: set[str]) -> int:
        """Delete the SMART data and trend of every drive not in keep (no longer monitored or gone); return how many."""
        devices = [row[0] for row in self._db.execute("SELECT device FROM smart")]
        gone = [(device,) for device in devices if device not in keep]
        self._db.executemany("DELETE FROM smart WHERE device = ?", gone)
        trends = [row[0] for row in self._db.execute("SELECT DISTINCT device FROM smart_history")]
        self._db.executemany("DELETE FROM smart_history WHERE device = ?", [(d,) for d in trends if d not in keep])
        return len(gone)

    @_on_disk()
    def rename_smart(self, old: str, new: str) -> None:
        """Give what is kept of a drive under one of its names (SMART data, trend, self-test times) to another name of it.

        What the new name has already, of a reading since, stays. The last
        SMART data goes last: should the disk refuse something, it is still
        under the old name, and all of this can be done again.
        """
        keys = [(pattern.format(new), pattern.format(old)) for pattern in DRIVE_META_KEYS]
        self._db.executemany("UPDATE OR IGNORE meta SET key = ? WHERE key = ?", keys)
        self._db.executemany("DELETE FROM meta WHERE key = ?", [(key,) for _, key in keys])
        self._db.execute("UPDATE OR IGNORE smart_history SET device = ? WHERE device = ?", (new, old))
        self._db.execute("UPDATE OR IGNORE smart SET device = ? WHERE device = ?", (new, old))

    @_on_disk()
    def record_smart(self, device: str, values: dict[str, float], ts: int | None = None, serial: str = "") -> None:
        """Keep the SMART counters of a reading in the trend: one reading per drive per UTC day, the newest.

        With another serial number than before, device is the name of another
        drive now, as /dev/sda can be after a boot: the trend begins again,
        since the counters of the two would look like a drive that is failing.
        """
        if not values:
            return
        ts = int(ts or time.time())
        day = ts - ts % 86400
        key = SERIAL_KEY.format(device)
        self._db.execute("BEGIN")
        try:
            known = self._db.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
            if serial and known is not None and known[0] != serial:
                self._db.execute("DELETE FROM smart_history WHERE device = ?", (device,))
            if serial:
                self._db.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)", (key, serial))
            self._db.execute("DELETE FROM smart_history WHERE device = ? AND ts >= ? AND ts < ?", (device, day, day + 86400))
            self._db.executemany(
                "INSERT INTO smart_history (device, ts, key, value) VALUES (?, ?, ?, ?)",
                [(device, ts, key, float(value)) for key, value in values.items()],
            )
            self._db.execute("COMMIT")
        except sqlite3.Error:
            if self._db.in_transaction:
                with contextlib.suppress(sqlite3.Error):
                    self._db.execute("ROLLBACK")
            raise

    @_on_disk()
    def smart_history(self, device: str) -> dict[str, list[list[float]]]:
        """The trend of a drive: {key: [[ts, value], ...]} in time order."""
        rows = self._db.execute(
            "SELECT key, ts, value FROM smart_history WHERE device = ? ORDER BY key, ts", (device,)
        ).fetchall()
        series: dict[str, list[list[float]]] = {}
        for key, ts, value in rows:
            series.setdefault(key, []).append([ts, value])
        return series

    @_on_disk()
    def notes(self) -> dict[str, str]:
        """Return the notes taken on alerts, as key -> signature."""
        return dict(self._db.execute("SELECT key, signature FROM alert_notes").fetchall())

    @_on_disk()
    def save_note(self, key: str, signature: str) -> None:
        """Keep a note on an alert."""
        self._db.execute(
            "INSERT OR REPLACE INTO alert_notes (key, signature, ts) VALUES (?, ?, ?)", (key, signature, int(time.time()))
        )

    @_on_disk()
    def delete_notes(self, keys: list[str]) -> None:
        """Forget the notes on these alerts."""
        self._db.executemany("DELETE FROM alert_notes WHERE key = ?", [(key,) for key in keys])

    @_on_disk()
    def stats(self, since: int) -> list[tuple[str, str, float, float, float]]:
        """(kind, name, minimum, average, maximum) of every series since a time."""
        rows = (
            self._up_to_date()
            .execute(
                "SELECT s.kind, s.name, MIN(m.value), AVG(m.value), MAX(m.value) "
                "FROM samples m JOIN series s ON s.id = m.series WHERE m.ts >= ? GROUP BY m.series ORDER BY s.kind, s.name",
                (since,),
            )
            .fetchall()
        )
        return [(kind, name, low, avg, high) for kind, name, low, avg, high in rows]

    @_on_disk()
    def get_meta(self, key: str) -> str | None:
        """A small value kept by the web UI (when the last summary went out, for example)."""
        row = self._db.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return None if row is None else str(row[0])

    @_on_disk()
    def set_meta(self, key: str, value: str) -> None:
        """Keep a small value."""
        self._db.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)", (key, value))

    @_on_disk()
    def oldest(self, kind: str | None = None, name: str | None = None) -> int | None:
        """The time of the oldest sample, of every series or of one (kind, name), or None."""
        db = self._up_to_date()
        if kind is None or name is None:
            row = db.execute("SELECT MIN(ts) FROM samples").fetchone()
        else:
            row = db.execute(
                "SELECT MIN(s.ts) FROM samples s JOIN series r ON r.id = s.series WHERE r.kind = ? AND r.name = ?",
                (kind, name),
            ).fetchone()
        return None if row is None or row[0] is None else int(row[0])

    @_on_disk()
    def fan_curve(self, path: str, start: int, end: int, step: float = 5.0) -> dict[float, tuple[float, int]]:
        """Average RPM of a fan for each PWM band (step %), between two times: {band: (rpm, samples)}.

        PWM and RPM are recorded together, so a sample of each with the same
        time make a pair; a fan standing still (0 RPM) does not count.
        """
        rows = (
            self._up_to_date()
            .execute(
                "SELECT ROUND(p.value / ?) * ? AS band, AVG(r.value), COUNT(*) "
                "FROM samples p "
                "JOIN series sp ON sp.id = p.series AND sp.kind = 'pwm' AND sp.name = ? "
                "JOIN series sr ON sr.kind = 'rpm' AND sr.name = ? "
                "JOIN samples r ON r.series = sr.id AND r.ts = p.ts "
                "WHERE p.ts >= ? AND p.ts <= ? AND r.value > 0 GROUP BY band",
                (step, step, path, path, start, end),
            )
            .fetchall()
        )
        return {float(band): (float(rpm), int(count)) for band, rpm, count in rows}

    def remember_ids(self, device: str, ids: list[str]) -> None:
        """Keep the other names of a monitored drive (its by-id links), to find its series once it is gone."""
        self.set_meta(f"drive_ids:{device}", json.dumps(sorted(ids)))

    def drive_ids(self, device: str) -> list[str]:
        """The names of a drive kept by remember_ids, or []."""
        saved = self.get_meta(f"drive_ids:{device}")
        return [] if saved is None else [str(name) for name in json.loads(saved)]

    @_on_disk()
    def archive(self, device: str, ts: int | None = None) -> None:
        """Mark a drive as archived: no longer monitored, its last SMART data and its series kept."""
        self._db.execute("INSERT OR REPLACE INTO archived (device, ts) VALUES (?, ?)", (device, int(ts or time.time())))

    @_on_disk()
    def unarchive(self, device: str) -> None:
        """A drive monitored again is no longer archived."""
        self._db.execute("DELETE FROM archived WHERE device = ?", (device,))

    @_on_disk()
    def archived(self) -> dict[str, int]:
        """The archived drives, with when they were archived."""
        return dict(self._db.execute("SELECT device, ts FROM archived").fetchall())

    @_on_disk(LONG_PATIENCE_S)
    def forget_drive(self, device: str, names: set[str]) -> None:
        """Delete everything kept of a drive: SMART data, archive mark, the series named in names, notes and meta keys."""
        self._write_waiting()  # or those of this drive would bring its series back
        self._db.execute("BEGIN")
        try:
            self._db.execute("DELETE FROM smart WHERE device = ?", (device,))
            self._db.execute("DELETE FROM smart_history WHERE device = ?", (device,))
            self._db.execute("DELETE FROM archived WHERE device = ?", (device,))
            for pattern in DRIVE_ALERT_KEYS:
                self._db.execute("DELETE FROM alert_notes WHERE key = ?", (pattern.format(device),))
            for pattern in DRIVE_META_KEYS:
                self._db.execute("DELETE FROM meta WHERE key = ?", (pattern.format(device),))
            gone = [(key, series_id) for key, series_id in self._series.items() if key[1] in names]
            for _key, series_id in gone:
                self._db.execute("DELETE FROM samples WHERE series = ?", (series_id,))
                self._db.execute("DELETE FROM series WHERE id = ?", (series_id,))
            self._db.execute("COMMIT")
        except sqlite3.Error:
            if self._db.in_transaction:
                with contextlib.suppress(sqlite3.Error):
                    self._db.execute("ROLLBACK")
            raise
        for key, _series_id in gone:
            self._series.pop(key, None)
