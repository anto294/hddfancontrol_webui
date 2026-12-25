"""Write the small files of /config so that a crash or a power cut never leaves half of one, and not wait for a disk for ever.

write_atomic writes the text to a new temporary file with a random name next
to the target, flushes it to the disk, then renames it over the target; the
folder is flushed too, so the rename itself survives. A reader sees the old
file or the new one, never an empty one. Blocking: call it with
asyncio.to_thread from the event loop, or through a DiskThread where the
control of the fans needs it.
"""

from __future__ import annotations

import contextlib
import os
import queue
import tempfile
import threading
from collections.abc import Callable
from concurrent.futures import Future
from pathlib import Path
from typing import Any, TypeVar

T = TypeVar("T")


# ---------------------------
#   write_atomic
# ---------------------------
def write_atomic(path: Path, text: str) -> None:
    """Replace path with text in one step, readable and writable by the owner only.

    Only the web UI itself (root) reads these files; settings and names
    hold no secret, but nothing else on the host needs to read them either.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    # A new file with a random name, made with O_EXCL (mkstemp): never a link
    # or a file planted at a known name, which root would write through.
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise
    # Some file systems cannot open or flush a folder; the rename is done anyway.
    with contextlib.suppress(OSError):
        folder = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(folder)
        finally:
            os.close(folder)


# ---------------------------
#   DiskThread
# ---------------------------
class DiskThread:
    """Calls to a disk, made one after the other in a daemon thread of their own, for whoever must go on without the answer.

    A disk may stop answering: its pool is suspended, its NFS server is
    gone. A call to it then ends only when that does, and nothing can cut it
    short, not even a read of what is in memory (it may have to write the
    time of the access). The control of the fans runs on the event loop with
    all the rest of the web UI: what it needs of /config it asks here. So
    does whoever uses the history (history.py), so that the alerts go out.
    """

    def __init__(self, name: str, patience: float) -> None:
        """Name the thread, which begins with the first call; whoever calls waits patience seconds at most."""
        self._name = name
        self._patience = patience
        self._calls: queue.SimpleQueue[tuple[Callable[[], Any], Future[Any]]] = queue.SimpleQueue()
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._late: Future[Any] | None = None  # a call that nobody waits for any more

    def call(self, func: Callable[[], T], patience: float | None = None) -> T:
        """The result of func, or its error; TimeoutError when neither comes in time (patience, when it is not the usual one).

        func ends when the disk answers, all the same. Until then other
        calls are refused at once: each would only wait for nothing.
        """
        future: Future[T] = Future()
        with self._lock:
            if self._late is not None and not self._late.done():
                raise TimeoutError("the disk does not answer")
            if self._thread is None:
                thread = threading.Thread(target=self._work, name=self._name, daemon=True)
                thread.start()  # may fail: then the next call tries again
                self._thread = thread
            self._calls.put((func, future))
        try:
            return future.result(self._patience if patience is None else patience)
        except TimeoutError:
            if future.done():
                raise  # an error of func itself (ETIMEDOUT)
            self._late = future
            raise TimeoutError("the disk does not answer") from None

    def _work(self) -> None:
        """Make the calls as they come."""
        while True:
            func, future = self._calls.get()
            try:
                result = func()
            except BaseException as err:  # handed to whoever called
                future.set_exception(err)
            else:
                future.set_result(result)
