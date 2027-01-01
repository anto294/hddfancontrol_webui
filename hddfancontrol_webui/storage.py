"""Write the small files of /config so that a crash or a power cut never leaves half of one, and not wait for a disk for ever.

write_atomic writes the text to a new temporary file with a random name next
to the target, flushes it to the disk, then renames it over the target; the
folder is flushed too, so the rename itself survives. A reader sees the old
file or the new one, never an empty one. Blocking: call it with
asyncio.to_thread from the event loop, or through a DiskThread where the
control of the fans needs it. What need not outlive a restart has a place in
memory (memory_dir).
"""

from __future__ import annotations

import contextlib
import os
import queue
import stat
import tempfile
import threading
import time
from collections.abc import Callable
from concurrent.futures import Future
from pathlib import Path
from typing import Any, TypeVar

T = TypeVar("T")

# Where Linux has a place in memory, as a rule, besides the usual one for temporary files (tempfile).
MEMORY_PLACES = ("/dev/shm", "/run")  # noqa: S108  # nosec B108  # only through mkdtemp: a random name, the owner's alone
# What must be free there. The tmpfs of docker-compose.yml has 16 MB.
MEMORY_ROOM = 1024 * 1024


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
#   set_aside
# ---------------------------
def set_aside(path: Path) -> str:
    """Give a file that could not be read another name, before a new one takes its place; return that name. Raises OSError.

    Somebody may still save what is in it: a mistake of whoever edited it,
    or a disk that did not give it just then.
    """
    aside = path.with_name(f"{path.name}.unreadable-{time.strftime('%Y%m%d-%H%M%S')}")
    with contextlib.suppress(FileNotFoundError):  # gone since: there is nothing to keep
        os.replace(path, aside)
    return aside.name


# ---------------------------
#   reason
# ---------------------------
def reason(err: BaseException) -> str:
    """What an error says, as of a file that could not be read, for the log.

    Never its repr: that of a UnicodeDecodeError has all that was read, and
    the files of /config hold the address of the notifications with its
    token, and the secret of the two-factor login.
    """
    return f"{type(err).__name__}: {err}"


# ---------------------------
#   _in_memory
# ---------------------------
def _in_memory(folder: str) -> bool:
    """Whether a folder is on a tmpfs with room in it, where nobody else can swap what we make. Raises OSError.

    The kernel says so, never the name: in a container without a tmpfs on
    it, /tmp is on the disk of the images.
    """
    info = os.stat(folder)
    shared = info.st_mode & (stat.S_IWGRP | stat.S_IWOTH) and not info.st_mode & stat.S_ISVTX
    if shared or info.st_uid not in (0, os.geteuid()):
        return False
    number = f"{os.major(info.st_dev)}:{os.minor(info.st_dev)}"
    for line in Path("/proc/self/mountinfo").read_text(encoding="utf-8", errors="replace").splitlines():
        mount, _, source = line.partition(" - ")  # 36 35 0:42 / /tmp rw,nosuid - tmpfs tmpfs rw,size=16384k
        if number in mount.split(" ")[2:3]:
            space = os.statvfs(folder)
            # One without a limit has no blocks at all.
            return source.startswith("tmpfs ") and (not space.f_blocks or space.f_bavail * space.f_frsize >= MEMORY_ROOM)
    return False


# ---------------------------
#   memory_dir
# ---------------------------
def memory_dir(prefix: str) -> Path | None:
    """A new folder in memory, open to its owner only, or None where there is no place for one. Blocking.

    For what is written all the time and is worth nothing after a restart:
    a disk would wear and stay awake for it, and may be full or not answer.
    """
    places = [os.environ.get("RUNTIME_DIRECTORY", "").split(":")[0]]  # systemd makes it for the service, and removes it
    with contextlib.suppress(OSError):  # no place for temporary files at all
        places.append(tempfile.gettempdir())
    for place in filter(None, (*places, *MEMORY_PLACES)):
        with contextlib.suppress(OSError):
            if _in_memory(place):
                return Path(tempfile.mkdtemp(prefix=prefix, dir=place))
    return None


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
