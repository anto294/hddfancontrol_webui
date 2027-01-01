"""Each drive asked alone (answers.py): the one that hddfancontrol cannot measure is found by what the program does with it."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
from typing import Any

import pytest
from conftest import ScriptMaker

from hddfancontrol_webui import answers

# Does with its only drive what the file of its name says, as the real one: it ends when it cannot set a drive up, or at the
# fifth probe in a row that fails, after a null for each of those before.
FAKE = """
import json
folder, drive = os.environ["FAKE_DRIVES"], sys.argv[sys.argv.index("--drives") + 1]
with open(os.path.join(folder, "pids"), "a") as handle:
    handle.write(f"{os.getpid()} {' '.join(sys.argv[1:])}\\n")
how = open(os.path.join(folder, os.path.basename(drive))).read()
if how == "no answer":
    sys.exit("Error: Failed to setup drives")
if how == "hangs":
    time.sleep(100)
with open(sys.argv[sys.argv.index("--temp-log") + 1], "a") as log:
    for number in range(1000):
        if how == "failing" and number == 4:
            sys.exit("Error: Failed to get drive temperatures")
        temp = 38.0 if how == "works" else None
        measures = [{"device": "sda MODEL", "temp_celcius": temp}]
        log.write(json.dumps({"time_utc": "2026-12-27T12:00:00Z", "measures": measures}) + "\\n")
        log.flush()
        time.sleep(0.02)
"""


@pytest.fixture
def drives(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The folder that says how each drive is, and short times."""
    folder = tmp_path / "drives"
    folder.mkdir()
    monkeypatch.setenv("FAKE_DRIVES", str(folder))
    monkeypatch.setattr(answers, "LOOK_S", 0.02)
    monkeypatch.setattr(answers, "AGAIN_S", 0.05)
    return folder


def running(folder: Path) -> list[int]:
    """The programs that were started and have not ended."""
    calls = folder / "pids"
    pids = [line.split()[0] for line in calls.read_text().splitlines()] if calls.exists() else []
    return [int(pid) for pid in pids if Path(f"/proc/{pid}").exists()]


async def all_over(folder: Path, logs: Path) -> None:
    """Wait until none of the programs runs any more, and nothing is left of their logs."""
    for _ in range(1000):
        if not (left := [*running(folder), *os.listdir(logs)]):
            return
        await asyncio.sleep(0.02)
    raise AssertionError(f"still there: {left}")


async def test_each_drive_is_asked_alone(
    tmp_path: Path, make_script: ScriptMaker, drives: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One that sleeps answers; one that fails at the start, at five probes in a row, or never says anything, does not."""
    monkeypatch.setattr(answers, "ANSWER_LIMIT_S", 5.0)  # for the last one; the others have it to start their program
    hows = {"sda": "works", "sdb": "asleep", "sdc": "no answer", "sdd": "failing", "sde": "hangs"}
    for name, how in hows.items():
        (drives / name).write_text(how)
    logs = tmp_path / "logs"
    logs.mkdir()
    binary = make_script("hddfancontrol", FAKE)
    answer, silent = await answers.ask(binary, [f"/dev/{name}" for name in hows], logs)
    assert answer == {"/dev/sda", "/dev/sdb"} and silent == {"/dev/sdc", "/dev/sdd", "/dev/sde"}
    calls = (drives / "pids").read_text().splitlines()
    assert all(line.count("/dev/") == 1 and "--fan-cmd /bin/true" in line for line in calls)
    times = {name: sum(f"/dev/{name} " in line for line in calls) for name in hows}
    assert times == {
        "sda": 2,
        "sdb": 1,
        "sdc": 2,
        "sdd": 2,
        "sde": 1,
    }  # one that ends is asked once more, with one that answered
    await all_over(drives, logs)


async def test_one_that_ended_for_another_reason(tmp_path: Path, make_script: ScriptMaker, drives: Path) -> None:
    """A process that could not be started at that moment is no dead drive: the second time tells."""
    (drives / "sda").write_text("works")
    once = "if not os.path.exists(os.environ['FAKE_DRIVES'] + '/pids'): open(os.environ['FAKE_DRIVES'] + '/pids', 'w'); sys.exit(1)"
    assert await answers.ask(make_script("hddfancontrol", f"{once}\n{FAKE}"), ["/dev/sda"], tmp_path) == ({"/dev/sda"}, set())


@pytest.mark.parametrize(("at_once", "broken"), [(1, 3), (8, 4)])
async def test_a_failure_that_ends_while_they_are_asked(
    tmp_path: Path, make_script: ScriptMaker, drives: Path, monkeypatch: pytest.MonkeyPatch, at_once: int, broken: int
) -> None:
    """hddfancontrol worked again between one drive and the next: the first, which works too, was taken for dead."""
    monkeypatch.setattr(answers, "AT_ONCE", at_once)
    for name, how in {"sda": "works", "sdb": "works", "sdc": "no answer"}.items():
        (drives / name).write_text(how)
    ends = f"""
import itertools
for number in itertools.count():  # each program takes the next one, and the first {broken} end whatever the drive is
    try:
        open(os.environ["FAKE_DRIVES"] + f"/program{{number}}", "x")
        break
    except FileExistsError:
        pass
if number < {broken}:
    sys.exit("Error: cannot allocate memory")
"""
    binary = make_script("hddfancontrol", ends + FAKE)
    assert await answers.ask(binary, ["/dev/sda", "/dev/sdb", "/dev/sdc"], tmp_path) == (
        {"/dev/sda", "/dev/sdb"},
        {"/dev/sdc"},
    )


@pytest.mark.parametrize(("worked", "silent"), [(2, set()), (3, set()), (100, {"/dev/sdc"})])
async def test_a_failure_that_begins_while_they_are_asked(
    tmp_path: Path, make_script: ScriptMaker, drives: Path, monkeypatch: pytest.MonkeyPatch, worked: int, silent: set[str]
) -> None:
    """hddfancontrol could not start any more after the first drives had answered: the last one was taken for dead."""
    monkeypatch.setattr(answers, "AT_ONCE", 1)
    for name in ("sda", "sdb", "sdc"):
        (drives / name).write_text("works" if worked < 100 or name != "sdc" else "no answer")
    ends = f"""
number = len(open(os.environ["FAKE_DRIVES"] + "/pids").readlines()) if os.path.exists(os.environ["FAKE_DRIVES"] + "/pids") else 0
if number >= {worked}:
    sys.exit("Error: cannot allocate memory")
"""
    asked = [f"/dev/{name}" for name in ("sda", "sdb", "sdc")]
    answer, left_out = await answers.ask(make_script("hddfancontrol", ends + FAKE), asked, tmp_path)
    assert answer >= {"/dev/sda", "/dev/sdb"} and left_out == silent


async def test_a_drive_is_not_dead_for_a_question_that_could_not_be_asked(
    tmp_path: Path, make_script: ScriptMaker, drives: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The one that answered cannot be asked again, for want of room for its log: nothing tells that the other is to blame."""
    for name, how in {"sda": "works", "sdb": "no answer"}.items():
        (drives / name).write_text(how)
    full, mkdir = True, Path.mkdir

    def no_room(self: Path, *args: Any, **options: Any) -> None:
        if full and self.name.endswith("-again"):
            raise OSError(28, "No space left on device")
        mkdir(self, *args, **options)

    monkeypatch.setattr(Path, "mkdir", no_room)
    binary, asked = make_script("hddfancontrol", FAKE), ["/dev/sda", "/dev/sdb"]
    assert await answers.ask(binary, asked, tmp_path) == ({"/dev/sda"}, set())
    full = False
    assert await answers.ask(binary, asked, tmp_path) == ({"/dev/sda"}, {"/dev/sdb"})


async def test_not_too_many_at_once(
    tmp_path: Path, make_script: ScriptMaker, drives: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A container has few processes (pids_limit), and each hddfancontrol starts programs of its own."""
    monkeypatch.setattr(answers, "AT_ONCE", 2)
    names = [f"sd{letter}" for letter in "abcdef"]
    for name in names:
        (drives / name).write_text("asleep")
    most = 0

    async def count() -> None:
        nonlocal most
        while True:
            most = max(most, len(running(drives)))
            await asyncio.sleep(0.005)

    counting = asyncio.create_task(count())
    answer, silent = await answers.ask(make_script("hddfancontrol", FAKE), [f"/dev/{name}" for name in names], tmp_path)
    counting.cancel()
    assert answer == {f"/dev/{name}" for name in names} and not silent
    assert 1 <= most <= 4  # those that were killed may still be there for a moment


async def test_a_program_that_cannot_start_says_nothing_of_the_drives(tmp_path: Path) -> None:
    """They are neither with those that answer nor with the others: none would be left out for it."""
    assert await answers.ask("/nowhere/hddfancontrol", ["/dev/sda", "/dev/sdb"], tmp_path) == (set(), set())


async def test_nobody_waits_for_an_ask_that_is_cancelled(tmp_path: Path, make_script: ScriptMaker, drives: Path) -> None:
    """At the stop the fans are given back after it, and a drive that hangs would hold them up."""
    (drives / "sda").write_text("hangs")
    logs = tmp_path / "logs"
    logs.mkdir()
    asking = asyncio.create_task(answers.ask(make_script("hddfancontrol", FAKE), ["/dev/sda"], logs))
    for _ in range(1000):
        if running(drives):
            break
        await asyncio.sleep(0.02)
    assert running(drives)
    before = asyncio.get_running_loop().time()
    asking.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asking
    assert asyncio.get_running_loop().time() - before < 0.5
    await all_over(drives, logs)
