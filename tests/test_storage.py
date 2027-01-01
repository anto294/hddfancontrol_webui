"""Atomic writes of the files of /config, and a disk that does not answer."""

from __future__ import annotations

import errno
import os
import stat
import tempfile
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from hddfancontrol_webui import storage
from hddfancontrol_webui.auth import AccessToken, AuthStore
from hddfancontrol_webui.bays import Bays
from hddfancontrol_webui.fancontrol import PwmWriter
from hddfancontrol_webui.labels import Labels
from hddfancontrol_webui.settings import SettingsStore
from hddfancontrol_webui.storage import DiskThread, memory_dir, write_atomic
from hddfancontrol_webui.twofactor import TwoFactor


def test_a_planted_temporary_name_is_never_followed(tmp_path: Path) -> None:
    """A link left at the old fixed temporary name (settings.json.tmp) is neither written through nor in the way."""
    victim = tmp_path / "victim"
    victim.write_text("untouched")
    (tmp_path / "settings.json.tmp").symlink_to(victim)
    write_atomic(tmp_path / "settings.json", "new")
    assert victim.read_text() == "untouched" and (tmp_path / "settings.json").read_text() == "new"
    assert [p.name for p in tmp_path.iterdir() if p.name.startswith(".settings.json")] == []  # no temporary left


def test_a_file_is_on_the_disk_before_it_gets_its_name(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """After a power cut there is the old file or the new one, never an empty one: the text goes to the disk first, then the name."""
    folder = tmp_path / "config" / "web"  # made when it is not there
    done: list[str] = []
    fsync, replace = os.fsync, os.replace

    def flushed(fd: int) -> None:
        name = Path(os.readlink(f"/proc/self/fd/{fd}"))
        done.append("the folder" if name == folder else f"the text: {name.read_text()}")
        fsync(fd)

    def renamed(src: str, dst: Path) -> None:
        done.append("the name")
        replace(src, dst)

    monkeypatch.setattr(os, "fsync", flushed)
    monkeypatch.setattr(os, "replace", renamed)
    write_atomic(folder / "auth.json", "new")
    assert done == ["the text: new", "the name", "the folder"]
    assert (folder / "auth.json").read_text() == "new" and (folder / "auth.json").stat().st_mode & 0o777 == 0o600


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


@pytest.mark.parametrize(
    ("name", "read"),
    [
        ("settings.json", lambda folder: SettingsStore(folder, {}).load()),
        ("labels.json", Labels),
        ("bays.json", Bays),
        ("pwm-state.json", lambda folder: PwmWriter(state_file=folder / "pwm-state.json")),
        ("auth.json", lambda folder: AuthStore(folder, {})),
        ("token.json", AccessToken),
        ("two-factor.json", TwoFactor),
    ],
)
def test_what_a_damaged_file_holds_stays_out_of_the_log(
    name: str, read: Callable[[Path], Any], tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """The log says that it cannot be read. One byte that is not UTF-8, and the repr of Python's error has all of the file."""
    read(tmp_path)
    assert not caplog.records  # no file is no error
    (tmp_path / name).write_bytes(b'{"secret": "MADE-UP", "x": "\xe8"}')
    read(tmp_path)
    assert f"Cannot read {tmp_path / name}" in caplog.text
    assert "MADE-UP" not in caplog.text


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
    assert disk._late is not None
    disk._late.result(5)
    assert disk.call(lambda: 7) == 7 and done == ["slow"]


def test_the_kernel_says_what_is_in_memory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A tmpfs with room in it, whatever its name; never /proc, which is no place for files, nor what is not there."""
    table = Path("/proc/self/mountinfo").read_text(encoding="utf-8")
    device = os.stat(tmp_path).st_dev
    number = f"{os.major(device)}:{os.minor(device)}"
    others = [line for line in table.splitlines() if f" {number} " not in line]

    def mounted(kind: str) -> None:
        lines = [*others, f"40 1 {number} / {tmp_path} rw,nosuid shared:7 - {kind} source rw"]
        monkeypatch.setattr(storage.Path, "read_text", lambda _self, **_options: "\n".join(lines))

    for kind, expected in (("tmpfs", True), ("ext4", False), ("overlay", False)):
        mounted(kind)
        assert storage._in_memory(str(tmp_path)) is expected, kind
    monkeypatch.setattr(storage.Path, "read_text", lambda _self, **_options: "\n".join(others))
    assert not storage._in_memory(str(tmp_path))  # Btrfs: the table has another number for it than its files
    mounted("tmpfs")
    space = os.statvfs(tmp_path)
    for blocks, free, expected in ((4096, 4096, True), (4096, 100, False), (0, 0, True)):  # without a limit it has no blocks
        fields = [4096, 4096, blocks, free, free, *space[5:]]
        monkeypatch.setattr(storage.os, "statvfs", lambda _folder, fields=fields: os.statvfs_result(fields))
        assert storage._in_memory(str(tmp_path)) is expected, (blocks, free)
    # In a folder that everybody can write, only the sticky bit keeps the others from putting theirs in the place of ours.
    for mode, expected in ((0o777, False), (0o770, False), (0o1777, True), (0o755, True)):
        tmp_path.chmod(mode)
        assert storage._in_memory(str(tmp_path)) is expected, oct(mode)
    owner = tmp_path.stat().st_uid
    monkeypatch.setattr(storage.os, "geteuid", lambda: owner + 1)
    assert storage._in_memory(str(tmp_path)) is (owner == 0)  # another user's
    monkeypatch.undo()
    assert not storage._in_memory("/proc")
    with pytest.raises(OSError):
        storage._in_memory(str(tmp_path / "none"))


def test_a_folder_in_memory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The first place that is in memory and can be written: the service's own, the usual one, the system's; or none."""
    places = {name: tmp_path / name for name in ("service", "usual", "run", "shm")}
    for place in places.values():
        place.mkdir()
    monkeypatch.setenv("RUNTIME_DIRECTORY", f"{places['service']}:/another")
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(places["usual"]))
    monkeypatch.setattr(storage, "MEMORY_PLACES", (str(places["run"]), str(places["shm"])))
    in_memory = {str(place) for place in places.values()}
    monkeypatch.setattr(storage, "_in_memory", lambda folder: folder in in_memory)
    for name in places:
        folder = memory_dir("temps-")
        assert folder is not None and folder.parent == places[name] and folder.name.startswith("temps-")
        assert stat.S_IMODE(folder.stat().st_mode) == 0o700
        in_memory.discard(str(places[name]))
    assert memory_dir("temps-") is None

    def nowhere() -> str:
        raise FileNotFoundError(errno.ENOENT, "No usable temporary directory found")

    monkeypatch.delenv("RUNTIME_DIRECTORY")
    monkeypatch.setattr(tempfile, "gettempdir", nowhere)
    in_memory |= {str(places["run"]), str(places["shm"])}
    places["run"].rename(tmp_path / "gone")  # it is listed, and cannot be written
    folder = memory_dir("temps-")
    assert folder is not None and folder.parent == places["shm"]
