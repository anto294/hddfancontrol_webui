"""Find the drives that are there and do not answer any more.

hddfancontrol ends at such a drive, or hangs with it, and measures none of
the others. Its last words are for people, and do not always name the drive.
So it is started with each drive alone: it is the program that has to
measure them, and what it does with one of them tells. Only for
LEAVE_OUT_DEAD_DRIVES (Supervisor._ask_drives).
"""

from __future__ import annotations

import asyncio
import shutil
import subprocess  # nosec B404  # only its constants: aio.start_program starts the programs
import tempfile
import threading
from collections.abc import Collection
from pathlib import Path

from .aio import start_program
from .settings import Settings, hddfancontrol_args
from .templog import parse_line

# hddfancontrol ends at the fifth probe in a row that fails: with as many lines in its log, a drive without a temperature sleeps.
PROBES = 5
PROBE_INTERVAL_S = 1
# A drive may need 20 s to spin up, and the kernel may try a command again for as long: past this it does not answer.
ANSWER_LIMIT_S = 60.0
LOOK_S = 0.5
# One with which hddfancontrol ends is asked again after this: at that moment it may have lacked something else (a process).
AGAIN_S = 2.0
# As many are asked at the same time: each is a program that starts others, and a container has few (pids_limit).
AT_ONCE = 8


# ---------------------------
#   _measured
# ---------------------------
def _measured(log: Path) -> bool:
    """Whether hddfancontrol has measured the only drive of this log, or found it asleep. Blocking."""
    try:
        lines = log.read_text(encoding="utf-8", errors="replace").splitlines()
    except FileNotFoundError:
        return False
    samples = [sample["temps"] for sample in map(parse_line, lines) if sample is not None]
    return len(samples) >= PROBES or any(temp is not None for temps in samples for temp in temps.values())


# ---------------------------
#   _run
# ---------------------------
async def _run(binary: str, drive: str, log: Path) -> bool:
    """Whether hddfancontrol, started once with this drive alone, measures it before it ends. Raises when it cannot start.

    TimeoutError when it has done neither after ANSWER_LIMIT_S.
    """
    args = hddfancontrol_args(Settings(drives=(drive,), interval_s=PROBE_INTERVAL_S), log, measure_only=True)
    proc = await start_program(binary, *args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        async with asyncio.timeout(ANSWER_LIMIT_S):
            while True:
                ended = proc.returncode is not None  # before the log is read: its last line counts
                if await asyncio.to_thread(_measured, log):
                    return True
                if ended:
                    return False
                await asyncio.sleep(LOOK_S)
    finally:
        proc.kill()  # without a wait: one that is stuck in the kernel dies only when its I/O returns


# ---------------------------
#   ask
# ---------------------------
async def ask(binary: str, drives: Collection[str], folder: Path) -> tuple[set[str], set[str]]:
    """Ask each of these drives alone; return those that answer, and those that do not. Raises OSError.

    One of which nobody can tell is in neither. Those with which
    hddfancontrol ends are asked again, and once more as long as another one
    of them answers: something else may have ended it, and may have been over
    only just before that one was asked. Or it may have begun since the
    others answered: so one of these is asked again at the same time, and
    when hddfancontrol ends with it too, that says nothing of the rest.

    The logs go in a folder of their own under folder, where hddfancontrol
    has its log. Nobody waits for it to be deleted, nor for a program to end:
    when this is cancelled, the fans are to be given back, and that disk may
    not answer.
    """
    place = Path(await asyncio.to_thread(tempfile.mkdtemp, None, "answers-", folder))
    turns = asyncio.Semaphore(AT_ONCE)
    answer: set[str] = set()
    silent: set[str] = set()

    async def ends(drive: str, logs: Path) -> bool:
        """Ask a drive. True when hddfancontrol ends with it; else what there is to know of it is known."""
        async with turns:
            await asyncio.to_thread(logs.mkdir)
            try:
                measured = await _run(binary, drive, logs / "answer.jsonl")
            except TimeoutError:
                silent.add(drive)
                return False
            except Exception:  # no program, or no thread for it: that says nothing about the drive
                return False
        if measured:
            answer.add(drive)
        return not measured

    async def still_works(drive: str, logs: Path) -> bool:
        """Whether a drive that has answered does so now: else something else ends hddfancontrol, or keeps it from starting."""
        try:
            async with turns:
                await asyncio.to_thread(logs.mkdir)
                return await _run(binary, drive, logs / "answer.jsonl")
        except Exception:
            return False

    try:
        left, times = list(drives), 0
        while left:
            before, times = len(answer), times + 1
            async with asyncio.TaskGroup() as group:
                asked = {
                    drive: group.create_task(ends(drive, place / f"{times}-{number}")) for number, drive in enumerate(left)
                }
                works = [group.create_task(still_works(drive, place / f"{times}-again")) for drive in sorted(answer)[:1]]
            left = [drive for drive, task in asked.items() if task.result()]
            if times > 1 and len(answer) == before:
                if all(task.result() for task in works):
                    silent.update(left)
                break
            if left:
                await asyncio.sleep(AGAIN_S)
    finally:
        threading.Thread(target=shutil.rmtree, args=(place, True), name="answers", daemon=True).start()
    return answer, silent
