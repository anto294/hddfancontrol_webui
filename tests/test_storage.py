"""Atomic writes of the files of /config, and a disk that does not answer."""

from __future__ import annotations

import errno
import os
import threading
import time
from pathlib import Path

import pytest

from hddfancontrol_webui.storage import DiskThread, write_atomic


def test_a_planted_temporary_name_is_never_followed(tmp_path: Path) -> None:
    """A link left at the old fixed temporary name (settings.json.tmp) is neither written through nor in the way."""
    victim = tmp_path / "victim"
    victim.write_text("untouched")
    (tmp_path / "settings.json.tmp").symlink_to(victim)
    write_atomic(tmp_path / "settings.json", "new")
    assert victim.read_text() == "untouched" and (tmp_path / "settings.json").read_text() == "new"
    assert [p.name for p in tmp_path.iterdir() if p.name.startswith(".settings.json")] == []  # no temporary left


def test_a_failed_write_leaves_no_temporary_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """When the rename fails, the temporary file is removed and the old file stays."""
    target = tmp_path / "labels.json"
    target.write_text("old")

    def broken(src: object, dst: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", broken)
    with pytest.raises(OSError):
        write_atomic(target, "new")
    assert target.read_text() == "old" and sorted(p.name for p in tmp_path.iterdir()) == ["labels.json"]


def test_a_disk_thread_gives_the_answer_or_the_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every call is made in the same daemon thread. One that cannot be started is tried again at the next call."""
    disk, start = DiskThread("disk", 5), threading.Thread.start

    def failing(thread: threading.Thread) -> None:
        monkeypatch.setattr(threading.Thread, "start", start)
        raise RuntimeError("can't start new thread")

    monkeypatch.setattr(threading.Thread, "start", failing)
    with pytest.raises(RuntimeError):
        disk.call(threading.current_thread)
    thread = disk.call(threading.current_thread)
    assert thread.daemon and thread.name == "disk" and disk.call(threading.current_thread) is thread

    def gone() -> None:
        raise OSError(errno.ETIMEDOUT, "the server is gone")  # a TimeoutError, but the answer of the disk

    for _ in range(2):
        with pytest.raises(TimeoutError, match="the server is gone"):
            disk.call(gone)


def test_a_disk_that_does_not_answer_is_waited_for_once() -> None:
    """The calls after the one that hangs are refused at once, until it ends."""
    disk, answers, done = DiskThread("disk", 0.2), threading.Event(), []

    def slow() -> None:
        answers.wait(5)
        done.append("slow")

    began = time.monotonic()
    with pytest.raises(TimeoutError, match="does not answer"):
        disk.call(slow)
    for _ in range(100):
        with pytest.raises(TimeoutError, match="does not answer"):
            disk.call(lambda: done.append("refused"))
    assert 0.2 <= time.monotonic() - began < 2
    answers.set()
    while not done:
        time.sleep(0.01)
    time.sleep(0.05)
    assert disk.call(lambda: 7) == 7 and done == ["slow"]
