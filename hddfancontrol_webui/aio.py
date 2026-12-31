"""Small asyncio helpers shared by the supervisor, the fan controller and the monitor."""

from __future__ import annotations

import asyncio
import contextlib
import subprocess  # nosec B404  # the programs of the core, never a shell
import sys
import threading
from collections.abc import Callable
from typing import Any, TypeVar

T = TypeVar("T")

# How long a program that was killed is waited for (killed).
KILL_WAIT_S = 5.0

if sys.version_info < (3, 12):
    # The first releases of Python 3.11 hold every thread while they start a program (vfork without giving up the GIL),
    # until the kernel has read it: the thread of start_program would be of no use.
    subprocess._USE_VFORK = False  # type: ignore[misc]  # Final for mypy, but the documented way to switch it off


# ---------------------------
#   cancel_and_wait
# ---------------------------
async def cancel_and_wait(task: asyncio.Task[Any]) -> None:
    """Cancel a task and wait until it has ended.

    The cancellation of the task itself is expected and not raised; an
    error it ended with is. Unlike awaiting the task inside
    contextlib.suppress(CancelledError), a cancellation of the caller while
    it waits is not swallowed.
    """
    task.cancel()
    await asyncio.wait({task})
    if not task.cancelled() and (error := task.exception()) is not None:
        raise error


# ---------------------------
#   in_daemon_thread
# ---------------------------
async def in_daemon_thread(func: Callable[[], T], name: str = "worker") -> T:
    """Run func in a daemon thread of its own and wait for its result or error.

    Unlike asyncio.to_thread, a call that never returns (an open() on a
    dying drive) holds no thread of the shared pool, and does not keep the
    process from exiting: asyncio.run waits for the pool's threads, never
    for a daemon thread. Cancelling the wait leaves the thread to end by
    itself; its result is dropped.
    """
    loop = asyncio.get_running_loop()
    future: asyncio.Future[T] = loop.create_future()

    def settle(result: T | None, error: BaseException | None) -> None:
        if future.done():
            return  # the wait was cancelled
        if error is not None:
            future.set_exception(error)
        else:
            future.set_result(result)  # type: ignore[arg-type]  # None only when error is set

    def run() -> None:
        result: T | None = None
        # What the waiting task gets if func ends by something that is no Exception (SystemExit...):
        # that one goes on up the thread, and the wait must never hang on it.
        error: BaseException | None = RuntimeError(f"{name} ended without a result")
        try:
            result, error = func(), None
        except Exception as err:  # handed to the waiting task, like asyncio.to_thread does
            error = err
        finally:
            try:
                loop.call_soon_threadsafe(settle, result, error)
            except RuntimeError:
                pass  # the loop is closed: nobody waits any more

    threading.Thread(target=run, name=name, daemon=True).start()
    return await future


# ---------------------------
#   Program
# ---------------------------
class Program:
    """A running program, made by start_program: the part of asyncio.subprocess.Process that the callers use."""

    def __init__(self, proc: subprocess.Popen[bytes], ended: asyncio.Future[int], stdout: asyncio.StreamReader | None) -> None:
        """Keep the program, the future of its exit code and what it prints (None without a pipe)."""
        self.pid = proc.pid
        self.stdout = stdout
        self._proc = proc
        self._ended = ended

    @property
    def returncode(self) -> int | None:
        """Its exit code (-N when the signal N ended it), or None while it runs."""
        return self._ended.result() if self._ended.done() else None

    async def wait(self) -> int:
        """Wait until it has ended; return its exit code."""
        return await asyncio.shield(self._ended)  # whoever waits may be cancelled: the end still counts for the others

    async def communicate(self) -> tuple[bytes, None]:
        """Everything it prints, once it has ended."""
        output = b"" if self.stdout is None else await self.stdout.read()
        await self.wait()
        return output, None

    def terminate(self) -> None:
        """Ask it to stop (SIGTERM); nothing when it has ended."""
        self._proc.terminate()

    def kill(self) -> None:
        """Kill it (SIGKILL); nothing when it has ended."""
        self._proc.kill()


# ---------------------------
#   start_program
# ---------------------------
async def start_program(*argv: str, **options: Any) -> Program:
    """Start a program, with the options of subprocess.Popen. Raises the OSError of one that cannot start.

    As asyncio.create_subprocess_exec, but that one starts it on the event
    loop, which stands still until the kernel has read the program from its
    disk (exec). When the disk does not answer (the image of the container
    may be on the pool of the drives), the control of the fans would stop
    there, with the fans at their last speed. Here a daemon thread starts
    the program, and waits for its end. When the caller is cancelled
    meanwhile, the program is killed as soon as it has started: it would be
    nobody's.
    """
    loop = asyncio.get_running_loop()
    started: asyncio.Future[subprocess.Popen[bytes]] = loop.create_future()
    ended: asyncio.Future[int] = loop.create_future()
    # Whether anybody still wants the program is settled under a lock and not on the event loop, which may be closing.
    lock, given_up = threading.Lock(), threading.Event()
    running: list[subprocess.Popen[bytes]] = []

    def drop(proc: subprocess.Popen[bytes]) -> None:
        proc.kill()
        if proc.stdout is not None:
            proc.stdout.close()

    def settle(proc: subprocess.Popen[bytes] | None, error: BaseException | None) -> None:
        if started.done():
            return  # cancelled
        if proc is not None:
            started.set_result(proc)
        elif error is not None:
            started.set_exception(error)

    def tell(func: Callable[..., Any], *args: Any) -> None:
        with contextlib.suppress(RuntimeError):  # the loop is closed: nobody waits any more
            loop.call_soon_threadsafe(func, *args)

    def run() -> None:
        try:
            proc = subprocess.Popen(argv, bufsize=0, **options)  # noqa: S603  # nosec B603  # never a shell
        except Exception as err:  # handed to whoever waits
            tell(settle, None, err)
            return
        with lock:
            running.append(proc)
            if given_up.is_set():
                drop(proc)
        tell(settle, proc, None)
        tell(ended.set_result, proc.wait())

    threading.Thread(target=run, name="program", daemon=True).start()
    try:
        proc = await started
    except BaseException:
        with lock:
            given_up.set()
            for late in running:
                drop(late)
        raise
    if proc.stdout is None:
        return Program(proc, ended, None)
    stdout = asyncio.StreamReader()
    try:
        await loop.connect_read_pipe(lambda: asyncio.StreamReaderProtocol(stdout), proc.stdout)
    except BaseException:
        proc.kill()  # the event loop closes the pipe, which is its own by now
        raise
    return Program(proc, ended, stdout)


# ---------------------------
#   killed
# ---------------------------
async def killed(proc: Program) -> bool:
    """Kill a program, and wait KILL_WAIT_S at most for its end; return whether it has ended.

    One that is stuck in the kernel (a drive or a disk that does not
    answer) dies only when its I/O returns, which may be never. It runs no
    code of its own any more: whoever stops it can go on.
    """
    proc.kill()
    with contextlib.suppress(TimeoutError):
        async with asyncio.timeout(KILL_WAIT_S):
            await proc.wait()
    return proc.returncode is not None


# ---------------------------
#   run_program
# ---------------------------
async def run_program(*argv: str, limit_s: float, **options: Any) -> tuple[int, bytes]:
    """Run a program to its end (start_program); return its exit code and what it printed.

    One that takes longer than limit_s, its start included, is killed and
    raises TimeoutError, which is an OSError like that of a program that
    cannot start. It is killed too when the caller is cancelled.
    """
    proc: Program | None = None
    try:
        async with asyncio.timeout(limit_s):
            proc = await start_program(*argv, stdout=subprocess.PIPE, **options)
            output, _ = await proc.communicate()
            return await proc.wait(), output
    except TimeoutError:
        if proc is not None:
            await killed(proc)
        raise
    except asyncio.CancelledError:
        if proc is not None:
            proc.kill()
        raise
