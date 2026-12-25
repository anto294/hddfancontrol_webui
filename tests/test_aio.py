"""Cancelling a task and waiting for it; a function in a daemon thread; starting a program."""

from __future__ import annotations

import asyncio
import signal
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any

import pytest

from hddfancontrol_webui import aio
from hddfancontrol_webui.aio import cancel_and_wait, in_daemon_thread, run_program, start_program


async def test_cancel_and_wait() -> None:
    """The task's own cancellation is not raised, its error is, and the caller's cancellation goes through."""
    sleeper = asyncio.create_task(asyncio.sleep(60))
    await cancel_and_wait(sleeper)
    assert sleeper.cancelled()

    async def fail() -> None:
        raise ValueError("boom")

    failed = asyncio.create_task(fail())
    await asyncio.sleep(0)
    with pytest.raises(ValueError, match="boom"):
        await cancel_and_wait(failed)

    async def stubborn() -> None:
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            await asyncio.sleep(60)

    slow = asyncio.create_task(stubborn())
    await asyncio.sleep(0)
    waiter = asyncio.create_task(cancel_and_wait(slow))
    await asyncio.sleep(0.01)
    waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.gather(waiter)
    slow.cancel()


def test_nothing_waits_with_wait_for() -> None:
    """With Python 3.11 asyncio.wait_for drops a cancellation that comes as the wait ends; asyncio.timeout does not."""
    modules = sorted(Path(aio.__file__).parent.glob("*.py"))
    assert "aio.py" in [path.name for path in modules]
    assert [path.name for path in modules if "wait_for(" in path.read_text(encoding="utf-8")] == []


async def test_in_daemon_thread() -> None:
    """The result or the error of the function comes back; a thread that hangs is a daemon and the wait can be cancelled."""
    assert await in_daemon_thread(lambda: 7) == 7

    def fail() -> int:
        raise ValueError("bad")

    with pytest.raises(ValueError, match="bad"):
        await in_daemon_thread(fail)

    release, running = threading.Event(), threading.Event()
    seen: list[threading.Thread] = []

    def hang() -> int:
        seen.append(threading.current_thread())
        running.set()
        release.wait(5)
        return 1

    task = asyncio.create_task(in_daemon_thread(hang, name="hang"))
    assert await asyncio.to_thread(running.wait, 5)
    assert seen[0].daemon and seen[0].name == "hang"
    await cancel_and_wait(task)
    assert task.cancelled()
    release.set()  # the thread ends by itself; its result is dropped
    seen[0].join(5)
    await asyncio.sleep(0.01)


async def test_in_daemon_thread_never_hangs_on_an_exit(monkeypatch: pytest.MonkeyPatch) -> None:
    """A function that ends by SystemExit (no Exception) still ends the wait; the exit itself goes on up its thread."""
    seen: list[type[BaseException]] = []
    monkeypatch.setattr(threading, "excepthook", lambda args: seen.append(args.exc_type))

    def leave() -> int:
        raise SystemExit(3)

    with pytest.raises(RuntimeError, match="ended without a result"):
        await asyncio.wait_for(in_daemon_thread(leave, name="leave"), 5)
    for _ in range(100):
        if seen:
            break
        await asyncio.sleep(0.01)
    assert seen == [SystemExit]


async def test_start_program() -> None:
    """Its output and exit code, whoever waits; one that is not there is an OSError, as with asyncio."""
    proc = await start_program(sys.executable, "-c", "print('one'); print('two'); exit(3)", stdout=subprocess.PIPE)
    assert proc.stdout is not None and await proc.stdout.readline() == b"one\n"
    assert await proc.communicate() == (b"two\n", None) and proc.returncode == 3
    proc.terminate()  # it has ended: nothing
    proc.kill()
    with pytest.raises(FileNotFoundError):
        await start_program("/nonexistent/program")
    # A wait that is cancelled does not end the others, nor the program.
    proc = await start_program("sleep", "60")
    assert proc.stdout is None and proc.returncode is None and proc.pid > 0
    waits = [asyncio.create_task(proc.wait()) for _ in range(2)]
    await asyncio.sleep(0)
    waits[0].cancel()
    proc.terminate()
    assert await waits[1] == -signal.SIGTERM == proc.returncode and waits[0].cancelled()
    assert await proc.communicate() == (b"", None)


class SlowDisk:
    """A disk that answers when it is told to: until then no program starts from it."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Stand before subprocess.Popen."""
        self.answers, self.begun = threading.Event(), threading.Event()
        self.started: list[Any] = []
        real = subprocess.Popen

        def start(*args: Any, **options: Any) -> Any:
            assert threading.current_thread().daemon  # it does not keep the process from ending
            assert self.answers.wait(5)
            self.started.append(real(*args, **options))
            self.begun.set()
            return self.started[-1]

        monkeypatch.setattr(subprocess, "Popen", start)

    def killed(self) -> bool:
        """Whether the program was killed once it had started, and its pipe closed."""
        return self.begun.wait(5) and self.started[0].wait(5) == -signal.SIGKILL and self.started[0].stdout.closed


async def test_a_program_that_cannot_be_read_holds_nobody(monkeypatch: pytest.MonkeyPatch) -> None:
    """Its disk does not answer: the event loop goes on. Whoever gives up leaves no program behind when it does."""
    disk = SlowDisk(monkeypatch)
    start = asyncio.create_task(start_program("sleep", "60", stdout=subprocess.PIPE))
    ticks = 0
    for _ in range(20):
        await asyncio.sleep(0.001)
        ticks += 1
    assert ticks == 20 and not start.done()
    await cancel_and_wait(start)
    disk.answers.set()
    assert await asyncio.to_thread(disk.killed)


async def test_a_program_given_up_as_it_starts_is_killed(monkeypatch: pytest.MonkeyPatch) -> None:
    """The cancellation comes when the program has started, and whoever asked for it does not know yet."""
    disk = SlowDisk(monkeypatch)
    disk.answers.set()
    loop = asyncio.get_running_loop()
    tell = loop.call_soon_threadsafe

    def tell_and_cancel(callback: Any, *args: Any) -> Any:
        def settle_and_cancel() -> None:
            callback(*args)
            start.cancel()  # at once: the task has its result, and has not had its turn yet

        return tell(settle_and_cancel) if callback.__name__ == "settle" else tell(callback, *args)

    monkeypatch.setattr(loop, "call_soon_threadsafe", tell_and_cancel)
    start = asyncio.create_task(start_program("sleep", "60", stdout=subprocess.PIPE))
    with pytest.raises(asyncio.CancelledError):
        await start
    assert await asyncio.to_thread(disk.killed)


async def test_a_program_whose_output_cannot_be_read_is_killed(monkeypatch: pytest.MonkeyPatch) -> None:
    """No room for one more file, for example: it would go on with nobody to stop it."""
    disk = SlowDisk(monkeypatch)
    disk.answers.set()

    async def refused(*_: Any) -> Any:
        raise OSError("too many open files")

    monkeypatch.setattr(asyncio.get_running_loop(), "connect_read_pipe", refused)
    with pytest.raises(OSError, match="too many"):
        await start_program("sleep", "60", stdout=subprocess.PIPE)
    disk.started[0].stdout.close()
    assert await asyncio.to_thread(disk.killed)


@pytest.mark.parametrize("program", ["sleep", "/nonexistent/program"])
def test_a_program_that_starts_after_the_end_is_killed(program: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """The web UI stopped while its disk did not answer: nothing is left running, and nothing raises."""
    raised: list[Any] = []
    monkeypatch.setattr(threading, "excepthook", raised.append)
    disk = SlowDisk(monkeypatch)

    async def stops() -> None:
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(start_program(program, "60", stdout=subprocess.PIPE), 0.01)

    asyncio.run(stops())
    disk.answers.set()
    for thread in [thread for thread in threading.enumerate() if thread.name == "program"]:
        thread.join(5)
    assert raised == [] and (program != "sleep" or disk.killed())


async def test_run_program(monkeypatch: pytest.MonkeyPatch) -> None:
    """Its exit code and output. Past its time it is killed, also while its disk has not given it yet; so is one given up."""
    script = "import sys; print('out'); print('err', file=sys.stderr); sys.exit(4)"
    assert await run_program(sys.executable, "-c", script, limit_s=20, stderr=subprocess.DEVNULL) == (4, b"out\n")
    with pytest.raises(FileNotFoundError):
        await run_program("/nonexistent/program", limit_s=20)
    running = SlowDisk(monkeypatch)
    running.answers.set()
    with pytest.raises(TimeoutError):
        await run_program("sleep", "60", limit_s=0.3)  # enough to start it on a busy machine
    assert running.started[0].returncode == -signal.SIGKILL  # already gone: what comes next has the drive for itself
    unread = SlowDisk(monkeypatch)
    with pytest.raises(TimeoutError):
        await run_program("sleep", "60", limit_s=0.05)
    unread.answers.set()
    assert await asyncio.to_thread(unread.killed)
    given_up = SlowDisk(monkeypatch)
    given_up.answers.set()
    task = asyncio.create_task(run_program("sleep", "60", limit_s=20))
    assert await asyncio.to_thread(given_up.begun.wait, 5)
    await asyncio.sleep(0.02)
    await cancel_and_wait(task)
    assert given_up.started[0].wait(5) == -signal.SIGKILL
