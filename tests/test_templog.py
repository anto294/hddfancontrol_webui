"""The newest sample of the hddfancontrol temperature log."""

from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from hddfancontrol_webui import templog
from hddfancontrol_webui.templog import TAIL_BYTES, TempLog, drop_old_logs, forget_logs, parse_line, split_sample


def line(when: str, *temps: tuple[str, float | None]) -> str:
    """Build a log line as hddfancontrol writes it."""
    return json.dumps({"time_utc": when, "measures": [{"device": d, "temp_celcius": t} for d, t in temps]}) + "\n"


def test_parse_line() -> None:
    """A sample gives its time and temperatures; anything else gives None."""
    sample = parse_line(line("2026-02-13T12:50:01Z", ("sda X", 41.0), ("sdb Y", None)))
    assert sample == {"time": "2026-02-13T12:50:01+00:00", "temps": {"sda X": 41.0, "sdb Y": None}}
    assert parse_line("not json") is None
    # A value that is no finite number would slip past every maximum (NaN >= 65 is false): the line is not a sample,
    # so a run of them ends in the stale failsafe, never in a drive left out.
    for bad in ("NaN", "Infinity", "-Infinity", '"nan"', '"inf"', "9" * 400):  # the last one is too large for a float
        text = '{"time_utc": "2026-02-13T12:50:01Z", "measures": [{"device": "sda", "temp_celcius": %s}]}' % bad
        assert parse_line(text) is None, bad
    assert parse_line('{"time_utc": "2026-02-13T12:50:01"}') is None
    naive = parse_line(line("2026-02-13T12:50:01", ("a", 1)))
    assert naive is not None and naive["time"].endswith("+00:00")


def test_drop_old_logs(tmp_path: Path) -> None:
    """Only the logs of hddfancontrol past the one of the day before are deleted, whatever numbers are missing."""
    old = ["temps_00000002.jsonl.gz", "temps_00000005.jsonl.gz", "temps_00000400.jsonl.gz"]
    kept = [
        "temps.jsonl",
        "temps_00000001.jsonl.gz",
        "temps_00000002.jsonl.gz.bak",
        "temps_2.jsonl.gz",
        "mine_00000002.jsonl.gz",
    ]
    for name in old + kept:
        (tmp_path / name).touch()
    assert drop_old_logs(tmp_path / "temps.jsonl") == 3
    assert sorted(file.name for file in tmp_path.iterdir()) == sorted(kept)
    assert drop_old_logs(tmp_path / "temps.jsonl") == 0


def test_split_sample_counts_the_measures() -> None:
    """The sensors are the last measures of the line: one listed twice has one name, and must not cost a drive."""
    plain = parse_line(line("2026-02-13T12:50:01Z", ("sda X", 41.0), ("sdb Y", None), ("coretemp.0/1", 60.0)))
    assert plain is not None and "measures" not in plain
    assert split_sample(plain, 1) == ({"sda X": 41.0, "sdb Y": None}, [("coretemp.0/1", 60.0)])
    assert split_sample(plain, 0)[0] == plain["temps"] and split_sample(plain, 9)[0] == {}
    twice = parse_line(line("2026-02-13T12:50:01Z", ("sda X", 59.0), ("coretemp.0/1", 60.0), ("coretemp.0/1", 61.0)))
    assert twice is not None and twice["temps"] == {"sda X": 59.0, "coretemp.0/1": 61.0}
    assert split_sample(twice, 2) == ({"sda X": 59.0}, [("coretemp.0/1", 60.0), ("coretemp.0/1", 61.0)])
    # A drive given twice (ata and /dev/sda) is one drive.
    drive = parse_line(line("2026-02-13T12:50:01Z", ("sda X", 40.0), ("sda X", 40.0), ("coretemp.0/1", 60.0)))
    assert drive is not None and split_sample(drive, 1)[0] == {"sda X": 40.0}


def test_latest_follows_the_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The last complete line wins; a half-written line is skipped."""
    path = tmp_path / "temps.jsonl"
    log = TempLog(path)
    assert log.latest() is None

    path.write_text(line("2026-02-13T12:00:00Z", ("sda", 40.0)) + line("2026-02-13T12:00:20Z", ("sda", 41.0)))
    latest = log.latest()
    assert latest is not None and latest["temps"] == {"sda": 41.0}

    with path.open("a") as handle:
        handle.write('{"time_utc": "2026-02-13T12:00:4')
    os.utime(path, ns=(1, 2))
    reads, read = [], log._read_last
    monkeypatch.setattr(log, "_read_last", lambda *args: reads.append(args) or read(*args))
    for _ in range(3):
        latest = log.latest()
        assert latest is not None and latest["temps"] == {"sda": 41.0}
    assert len(reads) == 1  # only when it changed
    assert len(path.read_text().splitlines()) == 3  # a log on a disk is never emptied


def test_rotation_keeps_the_last_sample(tmp_path: Path) -> None:
    """After the daily rotation the file is empty: the previous sample stays."""
    path = tmp_path / "temps.jsonl"
    path.write_text(line("2026-02-13T23:59:50Z", ("sda", 39.0)))
    log = TempLog(path)
    assert log.latest() is not None
    path.write_text("")
    latest = log.latest()
    assert latest is not None and latest["temps"] == {"sda": 39.0}
    path.unlink()
    assert log.latest() is not None


def test_only_the_tail_is_read(tmp_path: Path) -> None:
    """A long file is read from its end only."""
    path = tmp_path / "temps.jsonl"
    old = line("2026-02-13T00:00:00Z", ("sda", 30.0))
    path.write_text(old * (3 * TAIL_BYTES // len(old)) + line("2026-02-13T23:00:00Z", ("sda", 45.0)))
    latest = TempLog(path).latest()
    assert latest is not None and latest["temps"] == {"sda": 45.0}


def test_garbage_only(tmp_path: Path) -> None:
    """A file without any sample gives None."""
    path = tmp_path / "temps.jsonl"
    path.write_text("garbage\n\n")
    assert TempLog(path).latest() is None


def test_fence_is_a_place_in_the_file_not_a_time(tmp_path: Path) -> None:
    """A clock behind after a boot (no battery, no network) or set back: the samples of the new run are read all the same."""
    path = tmp_path / "temps.jsonl"
    path.write_text(line("2026-12-24T22:00:00Z", ("sda", 40.0), ("cpu", 72.0)) + '{"time_utc": "2026-12-24T22:00:2')
    log = TempLog(path)
    log.fence()  # the last line was cut by a kill
    assert log.latest() is None
    with path.open("a") as handle:
        handle.write(line("2020-01-01T00:01:00Z", ("sda", 41.0)))
    latest = log.latest()
    assert latest is not None and latest["temps"] == {"sda": 41.0}
    os.utime(path, (1, 1))  # touched, with nothing new
    log.fence()
    os.utime(path)
    assert log.latest() is None


def test_fence_after_a_new_file_of_any_size(tmp_path: Path) -> None:
    """hddfancontrol starts another file each day: it is read from its beginning, though longer than the fence."""
    path = tmp_path / "temps.jsonl"
    path.write_text(line("2026-02-13T23:59:50Z", ("sda", 39.0)))
    log = TempLog(path)
    log.fence()
    (tmp_path / "new").write_text(line("2026-02-14T00:00:10Z", ("sda A LONGER NAME", 41.0)))
    (tmp_path / "new").rename(path)
    latest = log.latest()
    assert latest is not None and latest["temps"] == {"sda A LONGER NAME": 41.0}


def test_fence_hides_the_samples_of_the_run_before(tmp_path: Path) -> None:
    """After fence() only a newer sample counts, through a rotation too; a fence with no sample hides nothing."""
    path = tmp_path / "temps.jsonl"
    log = TempLog(path)
    log.fence()
    path.write_text(line("2026-02-13T12:00:00Z", ("sda", 40.0), ("cpu", 72.0)))
    assert log.latest() is not None
    log.fence()
    assert log.latest() is None
    path.write_text("")  # the daily rotation
    assert log.latest() is None
    path.write_text(line("2026-02-13T12:00:20Z", ("sda", 41.0)))
    latest = log.latest()
    assert latest is not None and latest["temps"] == {"sda": 41.0}


def test_a_disk_that_does_not_answer_is_not_waited_for(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The control of the fans asks on the event loop: it gets the sample of before, whose own time tells how old it is."""
    monkeypatch.setattr(templog, "READ_PATIENCE_S", 0.2)
    path, answers = tmp_path / "temps.jsonl", threading.Event()
    log = TempLog(path)
    path.write_text(line("2026-02-13T12:50:01Z", ("sda", 40.0)))
    before = log.latest()
    assert before is not None
    read = log._read_last

    def slow(size: int, begin: int) -> Any:
        answers.wait(5)
        return read(size, begin)

    monkeypatch.setattr(log, "_read_last", slow)
    with path.open("a") as handle:
        handle.write(line("2026-02-13T12:51:01Z", ("sda", 60.0)))
    began = time.monotonic()
    assert [log.latest() for _ in range(20)] == [before] * 20
    assert time.monotonic() - began < 2
    answers.set()
    for _ in range(100):
        if log.latest() != before:
            break
        time.sleep(0.01)
    after = log.latest()
    assert after is not None and after["temps"] == {"sda": 60.0}


def test_a_log_in_memory_is_emptied(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Once it has room bytes what was read goes; the sample stays, and hddfancontrol goes on writing in the same file."""
    path = tmp_path / "temps.jsonl"
    log = TempLog(path, room=1000)
    seen, sizes = [], []
    with path.open("a") as handle:  # it keeps the file open, and only appends
        for number in range(200):
            if number == 100:
                log.fence()  # another run
                assert log.latest() is None
            handle.write(line(f"2026-02-13T12:{number // 60:02}:{number % 60:02}Z", ("sda", float(number))))
            handle.flush()
            latest = log.latest()
            assert latest is not None
            seen.append(latest["temps"]["sda"])
            again = log.latest()
            assert again == latest  # emptied meanwhile or not
            sizes.append(path.stat().st_size)
    assert seen == [float(number) for number in range(200)] and max(sizes) < 1000
    assert 10 < sizes.count(0) < 30  # not at every sample: each time could cost the line that is being written

    def truncate(*_args: Any) -> None:
        raise OSError("read only")

    monkeypatch.setattr(templog.os, "truncate", truncate)
    path.write_text(line("2026-02-13T13:00:00Z", ("sda", 41.0)) * 20)
    latest = log.latest()
    assert latest is not None and latest["temps"] == {"sda": 41.0} and path.stat().st_size > 1000


def test_what_an_older_release_logged_is_deleted(tmp_path: Path) -> None:
    """Every log of hddfancontrol and its folder; nothing else, and no folder that holds something else."""
    path = tmp_path / "templog/temps.jsonl"
    assert forget_logs(path) == 0  # there is none
    path.parent.mkdir()
    for name in ("temps.jsonl", "temps_00000001.jsonl.gz", "temps_00000002.jsonl.gz"):
        (path.parent / name).touch()
    assert forget_logs(path) == 3 and not path.parent.exists()
    path.parent.mkdir()
    others = {"temps.jsonl.bak", "temps_1.jsonl.gz", "notes.txt"}
    for name in ("temps.jsonl", *others):
        (path.parent / name).touch()
    assert forget_logs(path) == 1 and {file.name for file in path.parent.iterdir()} == others
