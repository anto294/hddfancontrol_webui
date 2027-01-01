"""The SQLite history and the SMART store."""

from __future__ import annotations

import contextlib
import math
import random
import shutil
import sqlite3
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from hddfancontrol_webui import history as history_module
from hddfancontrol_webui.const import HISTORY_MAX_POINTS
from hddfancontrol_webui.history import MEND_PAUSE_S, PATIENCE_S, WAITING_MAX, History

NOW = 1_800_000_000


def test_record_and_query(tmp_path: Path) -> None:
    """Samples come back per series, averaged into buckets, never more than the maximum."""
    history = History(tmp_path / "db" / "history.db")
    for i in range(3600):
        ts = NOW - 3600 + i
        history.record(ts, [("temp", "sda", 40 + (i % 2)), ("rpm", "/sys/p1", 800)])
        history.flush()
    history.record(NOW - 10, [("temp", "sda", 99)])  # repeated time: ignored
    data = history.query(1, now=NOW)
    assert data["bucket"] == 6
    series = {(s["kind"], s["name"]): s["points"] for s in data["series"]}
    assert set(series) == {("temp", "sda"), ("rpm", "/sys/p1")}
    assert len(series[("temp", "sda")]) <= HISTORY_MAX_POINTS + 1
    assert all(p[1] == 40.5 for p in series[("temp", "sda")])
    history.close()


def test_query_averages_the_samples_of_each_bucket(tmp_path: Path) -> None:
    """Whatever the window, the buckets hold what counting by hand gives: each sample once, no empty bucket, the edges in."""
    history = History(tmp_path / "history.db")
    chance = random.Random(7)
    samples: dict[str, dict[int, float]] = {"sda": {}, "sdb": {}, "old": {NOW - 90 * 86400: 20.0}}
    for name, mean in (("sda", 20), ("sdb", 7000)):  # one often, one with long gaps
        ts = NOW - 86400
        while ts <= NOW + 100:
            samples[name][ts] = chance.randrange(300, 500) / 10
            ts += chance.randrange(1, 2 * mean)
    samples["sdb"][NOW - 3600] = samples["sdb"][NOW] = 1.0  # at both ends of the hour
    for name, values in samples.items():
        for ts, value in values.items():
            history.record(ts, [("temp", name, value)])
            history.flush()
    for hours, points in ((24, 600), (24, 7), (1, 600), (1, 1), (0.01, 600), (24 * 365, 600)):
        data = history.query(hours, now=NOW, max_points=points)
        start, bucket = NOW - int(hours * 3600), data["bucket"]
        assert (data["start"], data["end"]) == (start, NOW) and bucket * points >= NOW - start
        expected: dict[str, dict[int, list[float]]] = {}
        for name in sorted(samples):
            for ts in sorted(ts for ts in samples[name] if start <= ts <= NOW):
                expected.setdefault(name, {}).setdefault(ts // bucket * bucket, []).append(samples[name][ts])
        assert [s["name"] for s in data["series"]] == list(expected)
        for series in data["series"]:
            means = [[at, pytest.approx(sum(v) / len(v), abs=0.006)] for at, v in expected[series["name"]].items()]
            assert series["points"] == means
    history.close()


def test_read_series_reads_one_at_a_time(tmp_path: Path) -> None:
    """A series is read when it is asked for, not before: the CSV of a year is never whole in memory."""
    history = History(tmp_path / "history.db")
    history.record(NOW, [("temp", "sda", 40.0), ("temp", "sdb", 41.0)])
    series = history.read_series(NOW - 60, NOW, 1)
    assert next(series) == {"kind": "temp", "name": "sda", "points": [[NOW, 40.0]]}
    history.record(NOW - 1, [("temp", "sda", 30.0), ("temp", "sdb", 31.0)])  # the database is free between two series
    assert next(series) == {"kind": "temp", "name": "sdb", "points": [[NOW - 1, 31.0], [NOW, 41.0]]}
    assert next(series, None) is None
    history.close()


def test_series_survive_reopening(tmp_path: Path) -> None:
    """Series ids are read back, and purge removes old samples."""
    path = tmp_path / "history.db"
    history = History(path)
    history.record(NOW - 40 * 86400, [("temp", "sda", 30)])
    history.record(NOW, [("temp", "sda", 31)])
    history.close()
    history = History(path)
    history.record(NOW + 1, [("temp", "sda", 32)])
    assert history.purge(30, now=NOW) == 1
    data = history.query(24 * 60, now=NOW + 1)
    values = [p[1] for p in data["series"][0]["points"]]
    assert values and min(values) >= 31
    history.close()


def test_smart_store(tmp_path: Path) -> None:
    """The last SMART data of each drive is kept with its time."""
    history = History(tmp_path / "history.db")
    history.save_smart("/dev/a", {"status": "ok"}, ts=NOW)
    history.save_smart("/dev/a", {"status": "warning"}, ts=NOW + 5)
    assert history.smart() == {"/dev/a": {"time": NOW + 5, "status": "warning"}}
    history.close()


def test_a_failed_write_does_not_block_the_next(tmp_path: Path) -> None:
    """A failed insert (a full disk, say) is rolled back, and its samples are written with the next ones."""
    history = History(tmp_path / "h.db")
    real = history._connection

    class FullDisk:
        """The connection, but the next executemany fails."""

        def __getattr__(self, name: str) -> Any:
            return getattr(real, name)

        def executemany(self, *args: Any) -> Any:
            raise sqlite3.OperationalError("database or disk is full")

    history._connection = FullDisk()  # type: ignore[assignment]  # a stand-in for the connection
    history.record(NOW - 60, [("temp", "sda", 40.0)])
    with pytest.raises(sqlite3.OperationalError):
        history.flush()
    history.record(NOW, [("temp", "sda", 41.0)])
    history._connection = real
    assert history.query(1, now=NOW, max_points=3600)["series"][0]["points"] == [[NOW - 60, 40.0], [NOW, 41.0]]
    history.close()


def test_failed_commit_does_not_block_the_next(tmp_path: Path) -> None:
    """A COMMIT that fails (SQLITE_BUSY leaves the transaction open, as SQLite documents) is rolled back too."""
    history = History(tmp_path / "h.db")
    real = history._connection

    class BusyCommit:
        """The connection, but COMMIT fails and leaves the transaction open."""

        def __getattr__(self, name: str) -> Any:
            return getattr(real, name)

        def execute(self, sql: str, *args: Any) -> Any:
            if sql == "COMMIT":
                raise sqlite3.OperationalError("database is locked")
            return real.execute(sql, *args)

    history._connection = BusyCommit()  # type: ignore[assignment]  # a stand-in for the connection
    history.record(NOW, [("temp", "sda", 40.0)])
    with pytest.raises(sqlite3.OperationalError):
        history.flush()
    history._connection = real
    assert not real.in_transaction
    assert real.execute("SELECT COUNT(*) FROM samples").fetchone() == (0,)
    history.record(NOW, [("temp", "sda", 41.0)])  # the same time: the first one, which waited, is the one that counts
    assert history.query(1, now=NOW)["series"][0]["points"] == [[NOW, 40.0]]
    history.close()


def test_a_full_disk_can_still_be_read_and_purged(tmp_path: Path) -> None:
    """The charts show what is in the database while it takes nothing more, and the purge can make room in it."""
    history = History(tmp_path / "history.db")
    day = 86400
    for age in range(40, 0, -1):
        history.record(NOW - age * day, [("temp", f"sd{letter}", 40.0) for letter in "abcdefgh"])
    history.flush()
    history._db.execute(f"PRAGMA max_page_count={history._db.execute('PRAGMA page_count').fetchone()[0]}")  # no room for more
    history.record(NOW, [("temp", f"/dev/disk/by-id/wwn-{number:0400}", 41.0) for number in range(40)])
    with pytest.raises(sqlite3.OperationalError, match="full"):
        history.flush()
    data = history.query(24 * 50, now=NOW, max_points=50)["series"]
    assert len(data) == 8 and all(len(series["points"]) == 40 for series in data)
    assert history.oldest() == NOW - 40 * day and len(history.stats(0)) == 8
    with pytest.raises(sqlite3.OperationalError, match="full"):
        history.forget_drive("/dev/sda", {"sda"})  # those that wait may be of this drive
    assert history.purge(30, now=NOW) == 10 * 8 and len(history._waiting) == 1
    history._db.execute("PRAGMA max_page_count=100000")
    assert len(history.query(1, now=NOW)["series"]) == 40 and history._waiting == []
    history.close()


def test_samples_wait_in_memory_until_they_are_written_together(tmp_path: Path) -> None:
    """record() writes nothing: flush() does, all of them in one transaction, and so does whoever reads the samples."""
    path = tmp_path / "history.db"
    history = History(path)
    pwm = "/sys/class/hwmon/hwmon2/pwm1"
    assert history._db.execute("PRAGMA synchronous").fetchone() == (1,)  # NORMAL: a write does not wait for the disk
    with contextlib.closing(sqlite3.connect(path)) as other:

        def stored() -> int:
            return int(other.execute("SELECT COUNT(*) FROM samples").fetchone()[0])

        readers: list[Callable[[], Any]] = [
            history.flush,
            lambda: history.query(1, now=NOW),
            lambda: list(history._points({"series": 1, "start": 0, "end": NOW, "size": 1})),
            lambda: history.stats(0),
            history.oldest,
            lambda: history.oldest("temp", "sda"),
            lambda: history.fan_curve(pwm, 0, NOW),
            lambda: history.purge(365, now=NOW),
        ]
        for number, read in enumerate(readers):
            changes = history._db.total_changes
            history.record(NOW - 2 * number, [("temp", "sda", 40.0)])
            history.record(NOW - 2 * number - 1, [("pwm", pwm, 50.0), ("rpm", pwm, 900.0)])
            assert (stored(), history._db.total_changes) == (3 * number, changes)
            read()
            assert stored() == 3 * (number + 1)
        history.smart()  # not for the samples: nothing to write first
        history.record(NOW + 1, [("temp", "sda", 41.0)])
        history.smart()
        assert stored() == 3 * len(readers)
        history.close()
        assert stored() == 3 * len(readers) + 1  # the stop loses none


def test_the_samples_that_wait_are_not_kept_for_ever(tmp_path: Path) -> None:
    """While the disk takes nothing the newest ones wait, up to a limit; they are all written when it does."""
    history = History(tmp_path / "history.db")
    history._connection, real = None, history._connection
    history._path = tmp_path / "history.db" / "never"  # a folder that cannot be made
    for i in range(WAITING_MAX + 5):
        history.record(NOW - WAITING_MAX - 5 + i, [("temp", "sda", 40.0)])
        if i % 100 == 0:
            with pytest.raises(sqlite3.OperationalError):
                history.flush()
    assert len(history._waiting) == WAITING_MAX
    history._connection = real
    assert history.oldest() == NOW - WAITING_MAX and history._waiting == []
    # A name that no database can take loses what waits with it, once: it does not come back at every try.
    history.record(NOW, [("temp", "\ud800", 40.0)])
    with pytest.raises(UnicodeEncodeError):
        history.flush()
    history.record(NOW, [("temp", "sda", 42.0)])
    assert history.query(1, now=NOW)["series"][0]["points"][-1] == [NOW, 42.0]
    history.close()


def test_a_deleted_drive_does_not_come_back_with_the_samples_that_wait(tmp_path: Path) -> None:
    """Those of the drive go with it, whenever they were taken; those of the others stay."""
    history = History(tmp_path / "history.db")
    history.record(NOW - 60, [("temp", "wwn-1", 40.0), ("temp", "wwn-2", 41.0)])
    history.flush()
    history.record(NOW, [("temp", "wwn-1", 42.0), ("temp", "wwn-2", 43.0)])
    history.forget_drive("/dev/disk/by-id/wwn-1", {"wwn-1"})
    data = history.query(1, now=NOW, max_points=3600)["series"]
    assert [(s["name"], s["points"]) for s in data] == [("wwn-2", [[NOW - 60, 41.0], [NOW, 43.0]])]
    history.close()


def test_history_cleans_itself(tmp_path: Path) -> None:
    """Empty series go with the purge; SMART data of drives not kept is forgotten."""
    history = History(tmp_path / "history.db")
    history.record(1000, [("temp", "/dev/disk/by-id/gone", 40.0)])
    history.record(int(time.time()), [("temp", "/dev/disk/by-id/here", 41.0)])
    history.purge(1)
    assert [s["name"] for s in history.query(24 * 365 * 60)["series"]] == ["/dev/disk/by-id/here"]
    history.record(int(time.time()), [("temp", "/dev/disk/by-id/gone", 39.0)])  # it can come back
    assert len(history.query(1)["series"]) == 2
    history.save_smart("/dev/a", {"status": "ok"})
    history.save_smart("/dev/b", {"status": "ok"})
    assert history.forget_smart({"/dev/a"}) == 1 and list(history.smart()) == ["/dev/a"]
    history.save_note("k", "s")
    history.delete_notes(["k", "other"])
    assert history.notes() == {}
    history.close()


def test_a_corrupt_database_is_set_aside(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    """A history.db that is not a database is renamed history.db.corrupt-<time>, and a new one is made."""
    path = tmp_path / "history.db"
    path.write_bytes(b"this is not a database, " * 200)
    (tmp_path / "history.db-wal").write_bytes(b"junk")
    history = History(path)
    history.record(1000, [("temp", "a", 40.0)])
    assert history.query(1, now=1000)
    history.close()
    aside = sorted(p.name for p in tmp_path.iterdir() if ".corrupt-" in p.name)
    assert aside and aside[0].startswith("history.db.corrupt-")  # SQLite may already have dropped the -wal junk
    assert any("corrupt" in record.message for record in caplog.records)


def test_a_database_that_cannot_be_opened_is_tried_again(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    """The start goes on without it, and every use opens it as soon as it can: here its folder, then the file, are in the way."""
    caplog.set_level("INFO")
    folder = tmp_path / "config"
    folder.write_text("no folder")
    history = History(folder / "history.db")
    assert "goes on without the history" in caplog.text
    history.record(1000, [("temp", "a", 40.0)])
    with pytest.raises(sqlite3.OperationalError):
        history.flush()
    folder.unlink()
    (folder / "history.db").mkdir(parents=True)  # as Docker makes one for the file of a volume that is not there
    with pytest.raises(sqlite3.OperationalError):
        history.query(1, now=1000)
    assert "can be used now" not in caplog.text
    (folder / "history.db").rmdir()
    assert history.query(1, now=1000)["series"][0]["points"] == [[996, 40.0]]
    assert caplog.text.count("can be used now") == 1
    assert not [path.name for path in folder.iterdir() if "corrupt" in path.name]
    history.close()

    unused = History(tmp_path / "config" / "history.db" / "never")
    unused.close()  # nothing to close


@pytest.mark.parametrize(
    ("code", "aside"),
    [
        (sqlite3.SQLITE_FULL, False),
        (sqlite3.SQLITE_IOERR_SHMSIZE, False),  # what a full disk gives, for the file that SQLite shares with other programs
        (sqlite3.SQLITE_CANTOPEN, False),
        (sqlite3.SQLITE_READONLY, False),
        (sqlite3.SQLITE_BUSY, False),
        (sqlite3.SQLITE_CORRUPT, True),
        (sqlite3.SQLITE_NOTADB, True),
        (sqlite3.SQLITE_ERROR, True),  # tables of something else
        (None, True),  # a name that is no text
    ],
)
def test_only_a_file_that_is_no_history_is_set_aside(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, code: int | None, aside: bool
) -> None:
    """A disk that is full or read only at the start says nothing of the history: it stays, and goes on when there is room."""
    path, now = tmp_path / "history.db", int(time.time()) // 6 * 6  # the chart of an hour has a point every 6 seconds
    before = History(path)
    before.record(now - 12, [("temp", "a", 40.0)])
    before.close()
    connect, tries = sqlite3.connect, []

    def refusing(*args: Any, **kwargs: Any) -> sqlite3.Connection:
        tries.append(args)
        if len(tries) > 1:
            return connect(*args, **kwargs)
        error = sqlite3.OperationalError("made up")
        if code is not None:
            error.sqlite_errorcode = code
        raise error

    monkeypatch.setattr(history_module.sqlite3, "connect", refusing)
    history = History(path)
    new_one = [True, True, False]  # the file, a new one at once, and what can be read of the old one
    assert [str(args[0]) == str(path) for args in tries] == (new_one if aside else [True])
    history.record(now, [("temp", "a", 42.0)])  # a series that the file has already
    points = [point for series in history.query(1, now=now)["series"] for point in series["points"]]
    assert points == ([[now, 42.0]] if aside else [[now - 12, 40.0], [now, 42.0]])
    assert bool([file for file in tmp_path.iterdir() if ".corrupt-" in file.name]) is aside
    history.flush()  # what could be read of the old one is there again
    points = [point for series in history.query(1, now=now)["series"] for point in series["points"]]
    assert points == [[now - 12, 40.0], [now, 42.0]]
    history.close()


# ---------------------------
#   a_history
# ---------------------------
def a_history(path: Path, days: int = 3) -> dict[tuple[str, str], int]:
    """A database with samples of 12 series every 5 minutes until now, SMART data and notes; how many samples each has."""
    history, now = History(path), int(time.time())
    names = [("temp", f"/dev/disk/by-id/wwn-{n}") for n in range(8)] + [
        ("rpm", f"/sys/class/hwmon/hwmon2/pwm{n}") for n in range(4)
    ]
    for look in range(days * 288):
        history.record(now - days * 86400 + 300 * look, [(kind, name, 30.0 + look % 20) for kind, name in names])
        if look % 200 == 0:
            history.flush()
    for n in range(8):
        history.save_smart(f"/dev/disk/by-id/wwn-{n}", {"status": "ok", "model": "M" * 300})
        history.record_smart(f"/dev/disk/by-id/wwn-{n}", {"power_on_hours": 100.0 + n}, now)
        history.save_note(f"smart:/dev/disk/by-id/wwn-{n}", "{}")
    history.set_meta("summary_last", "0 9 * * 1|1000")
    history.archive("/dev/disk/by-id/wwn-old", 1000)
    history.close()
    return dict.fromkeys(names, days * 288)


# ---------------------------
#   samples_of
# ---------------------------
def samples_of(history: History) -> dict[tuple[str, str], int]:
    """How many samples each series has."""
    query = "SELECT kind, name, COUNT(*) FROM samples JOIN series ON series.id = series GROUP BY series"
    return {(kind, name): count for kind, name, count in history._db.execute(query)}


def test_a_damaged_page_costs_only_what_it_held(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    """With one the charts and the purge failed for good. What can be read goes on in a new database, and all works again.

    Every page is damaged in turn, but the first, without which there is no
    database at all: what each of them holds depends on the version of SQLite.
    """
    whole, chance, now = tmp_path / "whole.db", random.Random(1), int(time.time())
    before = a_history(whole)
    with contextlib.closing(sqlite3.connect(whole)) as db:
        root = {name: page for name, page in db.execute("SELECT name, rootpage FROM sqlite_master")}
    for page in range(2, whole.stat().st_size // 4096 + 1):
        folder = tmp_path / str(page)
        folder.mkdir()
        shutil.copy(whole, folder / "history.db")
        with (folder / "history.db").open("r+b") as file:
            file.seek((page - 1) * 4096)
            file.write(chance.randbytes(4096) if page % 2 else bytes(4096))
        caplog.clear()
        history = History(folder / "history.db")
        for _ in range(2):  # whatever comes upon it first, which may be the one that reads; then the next look of the monitor
            history.record(now, [("temp", "/dev/disk/by-id/wwn-0", 50.0)])
            history.flush()
            history.query(24 * 4, now=now)
            smart, notes = len(history.smart()), len(history.notes())
            history.purge(30, now=now)
        after = samples_of(history)
        lost = {name: count - after.get(name, 0) for name, count in before.items() if count - after.get(name, 0) > 1}
        if page == root["samples"]:  # the top of their tree: SQLite finds no other way to them
            assert set(lost) == set(before)
        else:  # a page holds up to a day of a series here, or the end of one and the beginning of the next
            assert len(lost) <= 2 and sum(lost.values()) <= 600, (page, lost)
        # The next reading brings the SMART data again; an alert taken note of shows once more.
        assert smart == (0 if page == root["smart"] else 8) and notes == (0 if page == root["alert_notes"] else 8), page
        history._take_over_at = -math.inf  # an hour later
        assert history.behind is False and history.get_meta("aside") is None
        charts = {series["name"]: series["points"] for series in history.query(1, now=now)["series"]}
        assert charts["/dev/disk/by-id/wwn-0"][-1][1] == 50.0
        asides = [file.name for file in folder.iterdir() if ".corrupt-" in file.name]
        assert len(asides) == caplog.text.count("set aside as") <= 1  # none when nothing had to read that page
        history.close()


def test_a_few_changed_bytes_do_no_harm(tmp_path: Path) -> None:
    """SQLite does not see them within a page: one drive without SMART data for now, and no chart that fails for a sample."""
    path, now = tmp_path / "history.db", int(time.time())
    history = History(path)
    for n in range(3):
        history.save_smart(f"/dev/{n}", {"status": "ok"})
    history._db.execute("UPDATE smart SET data = '{\"status\": \"o' WHERE device = '/dev/1'")
    assert sorted(history.smart()) == ["/dev/0", "/dev/2"]
    history.record(now - 60, [("temp", "sda", 40.0)])
    history.record(now, [("temp", "sda", 41.0)])
    history.flush()
    odd = [(now - 50, "text"), (now - 40, float("inf")), (now - 30, -1e300), (now + 10**9, 40.0), (5, 40.0), ("x", 40.0)]
    history._db.executemany("INSERT INTO samples (series, ts, value) VALUES (1, ?, ?)", odd)
    history._db.execute("INSERT INTO alert_notes (key, signature, ts) VALUES ('n', CAST(X'FFFE41' AS TEXT), 1)")
    history.save_note("sound", "x")
    assert history.notes() == {"sound": "x"} and history.behind  # a text that is none any more: set aside
    history.flush()
    assert history.query(24 * 365, now=now, max_points=10**8)["series"][0]["points"] == [[now - 60, 40.0], [now, 41.0]]
    assert samples_of(history) == {("temp", "sda"): 2}
    history.close()
    with pytest.raises(sqlite3.ProgrammingError):  # closed is not damaged
        history.notes()
    assert len(list(tmp_path.glob("*.corrupt-*"))) == 1


def test_a_damaged_database_is_mended_once_a_day(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """On a disk that goes bad each time would add a copy; and without room for one, the file stays as it is."""
    path = tmp_path / "history.db"
    a_history(path, days=1)
    history = History(path)

    def damaged(*_: Any) -> None:
        error = sqlite3.DatabaseError("database disk image is malformed")
        error.sqlite_errorcode = sqlite3.SQLITE_CORRUPT
        raise error

    usage, copies = shutil.disk_usage(tmp_path), iter(range(100))
    monkeypatch.setattr(history, "_up_to_date", damaged)
    monkeypatch.setattr(history_module.time, "strftime", lambda _: f"copy{next(copies)}")
    with monkeypatch.context() as patch:
        patch.setattr(history_module.shutil, "disk_usage", lambda _: usage._replace(free=1000))
        with pytest.raises(sqlite3.DatabaseError, match="malformed"):
            history.stats(0)
    assert len(list(tmp_path.glob("*.corrupt-*"))) == 0
    history._mended_at = -math.inf
    for _ in range(3):
        with pytest.raises(sqlite3.DatabaseError, match="malformed"):
            history.stats(0)
    assert len(list(tmp_path.glob("*.corrupt-*"))) == 1 and history.behind
    history._mended_at -= MEND_PAUSE_S
    with pytest.raises(sqlite3.DatabaseError, match="malformed"):
        history.stats(0)
    assert len(list(tmp_path.glob("*.corrupt-*"))) == 2
    history._mended_at -= MEND_PAUSE_S
    monkeypatch.setattr(history, "_write_waiting", damaged)
    with pytest.raises(sqlite3.DatabaseError, match="malformed"):
        history.close()  # the stop never begins such a work
    assert len(list(tmp_path.glob("*.corrupt-*"))) == 2


@pytest.mark.parametrize(
    ("code", "mended"),
    [
        (sqlite3.SQLITE_CORRUPT, True),
        (sqlite3.SQLITE_CORRUPT_INDEX, True),
        (sqlite3.SQLITE_NOTADB, True),
        (sqlite3.SQLITE_IOERR_READ, True),  # ZFS and Btrfs, for a block whose checksum is wrong
        (sqlite3.SQLITE_IOERR_WRITE, False),
        (sqlite3.SQLITE_IOERR_FSYNC, False),
        (sqlite3.SQLITE_FULL, False),
        (sqlite3.SQLITE_BUSY, False),
        (sqlite3.SQLITE_CONSTRAINT, False),
    ],
)
def test_only_what_says_that_the_file_is_damaged_is_mended(tmp_path: Path, code: int, mended: bool) -> None:
    """A disk that is full, or that fails to write now, has a sound history: it must not be set aside for that."""
    history = History(tmp_path / "history.db")
    history.save_note("a", "b")
    error = sqlite3.DatabaseError("made up")
    error.sqlite_errorcode = code
    assert history._disk.call(lambda: history._mend(error)) is mended
    assert bool(list(tmp_path.glob("*.corrupt-*"))) is mended and history.notes() == {"a": "b"}
    history.close()


def set_aside(history: History) -> bool:
    """Have the database taken for a damaged one; whether that was done."""
    error = sqlite3.DatabaseError("database disk image is malformed")
    error.sqlite_errorcode = sqlite3.SQLITE_CORRUPT
    return history._disk.call(lambda: history._mend(error))


def test_samples_that_cannot_be_taken_over_now(tmp_path: Path) -> None:
    """What was under way is undone: left open, nothing could be written any more. An hour later it is tried again."""
    before, now = a_history(tmp_path / "history.db"), int(time.time())
    history = History(tmp_path / "history.db")
    assert set_aside(history)
    for table in ("smart", "samples"):  # an error that SQLite leaves to whoever began the transaction
        history._db.execute(f"CREATE TRIGGER t BEFORE INSERT ON {table} BEGIN SELECT RAISE(ABORT, 'not now'); END")
        with pytest.raises(sqlite3.IntegrityError, match="not now"):
            history.flush()
        assert not history._db.in_transaction and not history.behind and samples_of(history) == {}
        history._db.execute("DROP TRIGGER t")
        history._take_over_at = -math.inf
    pages = history._db.execute("PRAGMA page_count").fetchone()[0]
    history._db.execute(f"PRAGMA max_page_count={pages + 8}")
    with pytest.raises(sqlite3.OperationalError, match="full"):
        history.flush()
    assert not history._db.in_transaction and not history.behind and sum(samples_of(history).values()) < 5000
    history._db.execute("PRAGMA max_page_count=1000000")
    history.record(now + 1, [("temp", "new", 50.0)])
    history.flush()
    assert samples_of(history)["temp", "new"] == 1
    history._take_over_at = -math.inf
    history.flush()
    assert samples_of(history) == {**before, ("temp", "new"): 1} and history.get_meta("aside") is None
    history.close()


def test_what_could_not_be_taken_over_at_once_comes_later(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The notes and the SMART data, when the disk refuses them just then; the file, when it cannot be renamed, stays in use."""
    a_history(tmp_path / "history.db", days=1)
    history, take, tries = History(tmp_path / "history.db"), History._take_small_tables, []

    def refused(*_: Any) -> None:
        raise OSError(30, "Read-only file system")

    with monkeypatch.context() as patch:
        patch.setattr(Path, "rename", refused)
        with pytest.raises(sqlite3.OperationalError, match="Read-only"):
            set_aside(history)
    assert len(history.notes()) == 8 and not history.behind

    def once(*args: Any) -> None:
        tries.append(args)
        if len(tries) == 1:
            raise sqlite3.OperationalError("database or disk is full")
        take(*args)

    monkeypatch.setattr(History, "_take_small_tables", once)
    history._mended_at = -math.inf
    assert set_aside(history) and history.notes() == {} and history.behind
    history.flush()
    assert len(history.notes()) == len(history.smart()) == 8 and not history.behind
    history.close()


def test_a_taking_over_that_was_cut_short_goes_on(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The web UI stops in the middle, or the disk fills up: the next run, or a later look, brings the rest."""
    path = tmp_path / "history.db"
    before = a_history(path, days=1)
    with path.open("r+b") as file:  # the schema is gone: noticed at the start, and nothing of it can be read
        file.write(bytes(100))
    history = History(path)
    assert history.notes() == {} and history.behind
    history.flush()
    assert samples_of(history) == {} and not history.behind
    history.close()

    path = tmp_path / "again" / "history.db"
    a_history(path, days=1)
    history = History(path)
    take, taken = history._take_series, []

    def cut(*args: Any) -> int:
        if len(taken) == 3:
            raise sqlite3.OperationalError("database or disk is full")
        taken.append(take(*args))
        return taken[-1]

    error = sqlite3.DatabaseError("database disk image is malformed")
    error.sqlite_errorcode = sqlite3.SQLITE_CORRUPT
    assert history._disk.call(lambda: history._mend(error))
    assert len(history.notes()) == 8 and len(history.smart()) == 8 and "/dev/disk/by-id/wwn-old" in history.archived()
    assert history.get_meta("summary_last") == "0 9 * * 1|1000" and history.get_meta("aside") is not None
    monkeypatch.setattr(history, "_take_series", cut)
    with pytest.raises(sqlite3.OperationalError, match="full"):
        history.flush()
    assert len(samples_of(history)) == 3 and not history.behind  # not at every look: it begins anew each time
    history.flush()
    history.save_note("new", "since")
    history.close()
    history = History(path)
    assert history.behind and history.notes()["new"] == "since"
    history.flush()
    assert samples_of(history) == before and history.get_meta("aside") is None
    history.close()


def test_a_corrupt_database_that_cannot_be_renamed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """On a file system that is read only: no history, but the start goes on."""
    path = tmp_path / "history.db"
    path.write_bytes(b"this is not a database, " * 200)

    def rename(_: Path, target: Path) -> None:
        raise OSError(30, "Read-only file system", str(target))

    with monkeypatch.context() as patch:
        patch.setattr(Path, "rename", rename)
        history = History(path)
        with pytest.raises(sqlite3.OperationalError, match="Read-only"):
            history.notes()
    assert history.notes() == {}
    history.close()


def test_archive_and_forget_a_drive(tmp_path: Path) -> None:
    """An archived drive keeps its data; forgetting it drops its SMART data, series, notes, schedules and names."""
    history = History(tmp_path / "history.db")
    gone = "/dev/disk/by-id/ata-OLD_1"
    alias = "/dev/disk/by-id/wwn-0x1"
    history.save_smart(gone, {"status": "ok", "model": "OLD"}, ts=NOW)
    history.save_smart("/dev/keep", {"status": "ok"}, ts=NOW)
    history.record(NOW, [("temp", "/dev/keep", 31), ("temp", alias, 30)])
    history.save_note(f"smart:{gone}", "x")
    history.save_note("hot:sda", "y")
    history.set_meta(f"selftest_long_{gone}", "1")
    history.set_meta(f"selftest_long_started_{gone}", "1")
    history.set_meta("selftest_long_/dev/keep", "1")
    assert history.drive_ids(gone) == []
    history.remember_ids(gone, [alias, gone])
    assert history.drive_ids(gone) == [gone, alias]

    history.archive(gone, ts=NOW + 1)
    assert history.archived() == {gone: NOW + 1}
    # Archived data are kept by forget_smart when the caller keeps them.
    assert history.forget_smart({"/dev/keep", gone}) == 0
    history.unarchive(gone)
    assert history.archived() == {}
    history.archive(gone, ts=NOW + 2)

    history.forget_drive(gone, {gone, alias})
    assert history.archived() == {}
    assert set(history.smart()) == {"/dev/keep"}
    assert [s["name"] for s in history.query(1, now=NOW)["series"]] == ["/dev/keep"]
    assert history.notes() == {"hot:sda": "y"}
    assert history.get_meta(f"selftest_long_{gone}") is None
    assert history.get_meta(f"selftest_long_started_{gone}") is None
    assert history.get_meta("selftest_long_/dev/keep") == "1"
    assert history.drive_ids(gone) == []
    # A new series takes the number of the one forgotten, and nothing else of it; a forgotten name starts a new one.
    history.record(NOW + 3, [("temp", "/dev/new", 32), ("temp", alias, 33)])
    series = {s["name"]: [value for _, value in s["points"]] for s in history.query(1, now=NOW + 3)["series"]}
    assert series == {"/dev/keep": [31.0], "/dev/new": [32.0], alias: [33.0]}
    history.close()


def test_a_file_system_that_cannot_share_memory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """On mergerfs without its cache of files SQLite gives an I/O error in WAL mode: there was never a history there."""

    class Unshared(sqlite3.Connection):
        """The index of WAL cannot be mapped: only a database that is this program's alone opens."""

        alone = broken = False

        def execute(self, sql: str, *args: Any) -> sqlite3.Cursor:
            self.alone |= sql == "PRAGMA locking_mode=EXCLUSIVE"
            if sql == "PRAGMA journal_mode=WAL" and (self.broken or not self.alone):
                error = sqlite3.OperationalError("disk I/O error")
                error.sqlite_errorcode = sqlite3.SQLITE_IOERR_READ if self.broken else sqlite3.SQLITE_IOERR_SHMMAP
                raise error
            return super().execute(sql, *args)

    connect = sqlite3.connect
    monkeypatch.setattr(sqlite3, "connect", lambda path, **options: connect(path, factory=Unshared, **options))
    caplog.set_level("INFO")
    for value in (30, 31):  # and once more after a restart
        history = History(tmp_path / "history.db")
        history.record(NOW + value, [("temp", "/dev/a", value)])
        assert history._db.execute("PRAGMA journal_mode").fetchone() == ("wal",)
        assert history._db.execute("PRAGMA locking_mode").fetchone() == ("exclusive",)
        history.close()
    assert caplog.text.count("cannot share memory") == 2
    # A disk that does have errors is still one, and nothing is set aside.
    monkeypatch.setattr(Unshared, "broken", True)
    with pytest.raises(sqlite3.OperationalError, match="disk I/O error"):
        History(tmp_path / "history.db").notes()
    assert [path.name for path in tmp_path.iterdir() if "corrupt" in path.name] == []


def test_a_change_that_fails_half_way_changes_nothing(tmp_path: Path) -> None:
    """A drive is forgotten, and a reading takes the place of that of the day, whole or not at all; then it works again."""
    history = History(tmp_path / "history.db")
    drive = "/dev/a"
    history.save_smart(drive, {"status": "ok"}, ts=NOW)
    history.record_smart(drive, {"pending_sectors": 1}, ts=NOW)
    history.record(NOW, [("temp", drive, 30)])
    with contextlib.closing(sqlite3.connect(tmp_path / "history.db")) as other:
        # As a disk that fills up between one statement and the next.
        other.execute("CREATE TRIGGER a BEFORE DELETE ON series BEGIN SELECT RAISE(ABORT, 'no room'); END")
        other.execute("CREATE TRIGGER b BEFORE INSERT ON smart_history BEGIN SELECT RAISE(ABORT, 'no room'); END")
        other.commit()
        for _ in range(2):  # the second one finds no transaction left open
            with pytest.raises(sqlite3.IntegrityError, match="no room"):
                history.forget_drive(drive, {drive})
            with pytest.raises(sqlite3.IntegrityError, match="no room"):
                history.record_smart(drive, {"pending_sectors": 9}, ts=NOW + 60)
        assert set(history.smart()) == {drive} and history.smart_history(drive) == {"pending_sectors": [[NOW, 1.0]]}
        assert [s["name"] for s in history.query(1, now=NOW)["series"]] == [drive]
        other.execute("DROP TRIGGER a")
        other.commit()
    history.forget_drive(drive, {drive})
    assert history.smart() == {} == history.smart_history(drive) and history.query(1, now=NOW)["series"] == []
    history.close()


def test_smart_history(tmp_path: Path) -> None:
    """One reading per drive per day (the newest wins), kept until the drive is forgotten."""
    history = History(tmp_path / "history.db")
    day = NOW - NOW % 86400
    history.record_smart("/dev/a", {"pending_sectors": 0, "power_on_hours": 100}, ts=day + 10)
    history.record_smart("/dev/a", {"pending_sectors": 2, "power_on_hours": 104}, ts=day + 3600)
    history.record_smart("/dev/a", {"pending_sectors": 8, "power_on_hours": 130}, ts=day + 86400 + 5)
    history.record_smart("/dev/b", {"pending_sectors": 1}, ts=day)
    assert history.smart_history("/dev/a") == {
        "pending_sectors": [[day + 3600, 2.0], [day + 86400 + 5, 8.0]],
        "power_on_hours": [[day + 3600, 104.0], [day + 86400 + 5, 130.0]],
    }
    # Another name of a drive gets what this one has, but for what it has already.
    history.record_smart("/dev/c", {"pending_sectors": 9}, ts=day + 86400 + 5, serial="S")
    history.record_smart("/dev/c", {"pending_sectors": 7}, ts=day, serial="S")
    history.save_smart("/dev/c", {"status": "warning"}, ts=day)
    history.remember_ids("/dev/c", ["/dev/c", "/dev/d"])
    history.record_smart("/dev/d", {"pending_sectors": 10}, ts=day + 86400 + 5)
    history.set_meta("selftest_short_/dev/c", "1")
    history.set_meta("selftest_short_/dev/d", "2")
    history.rename_smart("/dev/c", "/dev/d")
    assert [history.get_meta(f"selftest_short_/dev/{name}") for name in "cd"] == [None, "2"]
    assert history.smart_history("/dev/d") == {"pending_sectors": [[day, 7.0], [day + 86400 + 5, 10.0]]}
    assert history.smart()["/dev/d"] == {"time": day, "status": "warning"} and "/dev/c" not in history.smart()
    assert history.drive_ids("/dev/d") == ["/dev/c", "/dev/d"] and history.drive_ids("/dev/c") == []
    assert history.get_meta("smart_serial:/dev/d") == "S" and history.get_meta("smart_serial:/dev/c") is None
    history.forget_drive("/dev/d", set())
    assert history.forget_smart({"/dev/a", "/dev/b"}) == 0 and history.smart_history("/dev/c") == {}
    history.record_smart("/dev/a", {}, ts=day + 2 * 86400)  # nothing to keep: nothing changes
    assert len(history.smart_history("/dev/a")["pending_sectors"]) == 2
    history.save_smart("/dev/b", {"status": "ok"})
    assert history.forget_smart({"/dev/a"}) == 1
    assert history.smart_history("/dev/b") == {}
    history.forget_drive("/dev/a", {"/dev/a"})
    assert history.smart_history("/dev/a") == {}
    history.close()


def test_purge_a_day_at_a_time(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Months to delete hold nobody up: between two days the database is free. A sample of 1970 (no clock) is one step."""
    history = History(tmp_path / "history.db")
    for day in range(40):
        history.record(NOW - day * 86400, [("temp", "sda", 30.0), ("rpm", "p1", 800.0)])
    history.record(3600, [("temp", "old", 1.0)])
    delete, steps = history._delete_before, []

    def counted(limit: int) -> int:
        steps.append(delete(limit))
        return steps[-1]

    monkeypatch.setattr(history, "_delete_before", counted)
    assert history.purge(10, now=NOW) == 1 + 29 * 2
    assert steps == [1] + [2] * 29
    assert history.oldest() == NOW - 10 * 86400 and [s["name"] for s in history.query(24 * 60, now=NOW)["series"]] == [
        "p1",
        "sda",
    ]
    assert [name for _, _, name in history._names()] == ["p1", "sda"]  # and the series left without samples goes
    assert history.purge(10, now=NOW) == 0 and len(steps) == 30
    history.close()


def test_a_disk_that_does_not_answer_holds_nobody(tmp_path: Path) -> None:
    """Whoever asks gets an error in time, the first one, and at once after that. All is as before when the disk answers."""
    history, answers = History(tmp_path / "history.db"), threading.Event()
    history.save_smart("/dev/a", {"status": "ok"}, ts=NOW)
    history.record(NOW - 60, [("temp", "sda", 40.0)])
    with pytest.raises(TimeoutError):
        history._disk.call(lambda: answers.wait(5), 0.1)
    began = time.monotonic()
    for ask in (history.smart, history.notes, history.archived, lambda: history.query(1, now=NOW), lambda: history.purge(1)):
        with pytest.raises(sqlite3.OperationalError, match="does not answer"):
            ask()
    history.record(NOW - 30, [("temp", "sda", 41.0)])  # it waits for the disk, and nobody waits for it
    with pytest.raises(sqlite3.OperationalError, match="does not answer"):
        history.flush()
    assert time.monotonic() - began < PATIENCE_S / 2
    answers.set()
    assert history._disk._late is not None and history._disk._late.result(5)
    assert history.smart()["/dev/a"]["status"] == "ok"
    history.record(NOW, [("temp", "sda", 42.0)])
    assert [value for _, value in history.query(1, now=NOW)["series"][0]["points"]] == [40.0, 41.0, 42.0]
    history.close()
