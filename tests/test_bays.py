"""The bay map: checks, storage and API."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from hddfancontrol_webui.bays import BayError, Bays, check_bays

A = "/dev/disk/by-id/ata-A"
B = "/dev/disk/by-id/ata-B"


def test_check_bays() -> None:
    """A grid of rows × cols slots, each a drive path or empty, no drive twice."""
    assert check_bays({"rows": 1, "cols": 2, "slots": [A, ""]}) == {"rows": 1, "cols": 2, "slots": [A, ""]}
    assert check_bays({"rows": 0, "cols": 0}) == {"rows": 0, "cols": 0, "slots": []}
    for bad, code in (
        ([], "invalid_document"),
        ({"rows": 13, "cols": 1, "slots": [""] * 13}, "out_of_range"),
        ({"rows": True, "cols": 1, "slots": [""]}, "out_of_range"),
        ({"rows": 1, "cols": 2, "slots": [A]}, "invalid_document"),
        ({"rows": 1, "cols": 2, "slots": [A, "/etc/passwd"]}, "invalid_dev_path"),
        ({"rows": 1, "cols": 2, "slots": [A, A]}, "duplicate"),
    ):
        with pytest.raises(BayError) as err:
            check_bays(bad)
        assert err.value.code == code == err.value.problems[0]["code"]
    with pytest.raises(BayError) as wide:
        check_bays({"rows": 1, "cols": 13, "slots": [""] * 13})
    assert wide.value.problems == [{"field": "cols", "code": "out_of_range", "params": {"min": 0, "max": 12}}]


def test_store(tmp_path: Path) -> None:
    """The map is written to bays.json and read back; a broken file starts empty."""
    bays = Bays(tmp_path)
    assert bays.get() == {"rows": 0, "cols": 0, "slots": []}
    bays.set({"rows": 2, "cols": 1, "slots": [A, B]})
    assert Bays(tmp_path).get()["slots"] == [A, B]
    (tmp_path / "bays.json").write_text("{nope")
    assert Bays(tmp_path).get()["rows"] == 0


@pytest.mark.parametrize("content", [b"[" * 100000, b'{"rows": "\xe9"}'])
def test_a_broken_file_starts_without_a_map(tmp_path: Path, content: bytes) -> None:
    """bays.json nested too deep or not UTF-8: no map, never a failed start."""
    (tmp_path / "bays.json").write_bytes(content)
    assert Bays(tmp_path).get()["slots"] == []


def test_a_map_that_cannot_be_read_is_kept(tmp_path: Path) -> None:
    """The page shows none then, and the one that is made there took its place for good."""
    file = tmp_path / "bays.json"
    file.write_text("{nope")
    bays = Bays(tmp_path)
    assert bays.clear({A}) is False and file.read_text() == "{nope"
    for drive in (A, B):
        bays.set({"rows": 1, "cols": 1, "slots": [drive]})
    aside = [path for path in tmp_path.iterdir() if path != file]
    assert [path.read_text() for path in aside] == ["{nope"] and aside[0].name.startswith("bays.json.unreadable-")
    assert Bays(tmp_path).get()["slots"] == [B]


def test_clear(tmp_path: Path) -> None:
    """clear empties the bays of these drives, keeps the map, and writes nothing when none is there."""
    bays = Bays(tmp_path)
    bays.set({"rows": 1, "cols": 3, "slots": ["/dev/a", "/dev/b", ""]})
    assert bays.clear({"/dev/b", "/dev/x"}) is True
    assert bays.get() == {"rows": 1, "cols": 3, "slots": ["/dev/a", "", ""]}
    assert Bays(tmp_path).get() == bays.get()
    (tmp_path / "bays.json").unlink()
    assert bays.clear({"/dev/x"}) is False
    assert not (tmp_path / "bays.json").exists()


def test_the_revision_counts_the_changes(tmp_path: Path) -> None:
    """A page that is open reads the map again when the status has another one: never for what changed nothing."""
    bays = Bays(tmp_path)
    seen = [bays.revision]
    for change in (
        lambda: bays.set({"rows": 1, "cols": 2, "slots": [A, B]}),
        lambda: bays.clear({A}),
        lambda: bays.clear({A}),
        lambda: bays.get(),
    ):
        change()
        seen.append(bays.revision)
    with pytest.raises(BayError):
        bays.set({"rows": 1, "cols": 1, "slots": ["/etc/passwd"]})
    assert [*seen, bays.revision] == [0, 1, 2, 2, 2, 2]


def test_reading_never_waits_for_a_write(tmp_path: Path) -> None:
    """A map that is being saved on a disk that does not answer does not hold the page, which shows it."""
    bays = Bays(tmp_path)
    bays.set({"rows": 1, "cols": 1, "slots": [A]})
    with ThreadPoolExecutor(1) as other, bays._lock:
        assert other.submit(bays.get).result(timeout=2) == {"rows": 1, "cols": 1, "slots": [A]}
