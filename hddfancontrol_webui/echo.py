"""What the core says on its stdout and stderr, written from threads of their own.

The event loop has something to say all the time, and it controls the
fans: it must never wait for a stream that is full (a log that nobody
reads, or that Docker writes on a disk that does not answer), nor for the
disk that a line comes from: for a traceback Python reads the lines of code
from the source files, in the image of the container.
"""

from __future__ import annotations

import contextlib
import io
import logging
import queue
import sys
import threading
from collections.abc import Callable
from functools import partial

from .storage import reason

# Lines waiting to be written; more than this are dropped.
ECHO_QUEUE = 1000
# The extra of a record that the log of the page has already, in a line of its own: LogHandler does not show it there too.
TOLD = {"told": True}


# ---------------------------
#   Echo
# ---------------------------
class Echo:
    """Write lines to stdout or stderr from a thread: whoever has something to say never waits, and gets no error.

    They wait in a queue of at most ECHO_QUEUE. Those that do not fit are
    dropped, and counted in the next line that gets through. A stream that
    is gone or closed loses the line, nothing else.
    """

    def __init__(self, stream: str) -> None:
        """Write to this stream of sys ("stdout" or "stderr"), as it is at each line."""
        self._stream = stream
        self._lock = threading.Lock()
        self._queue: queue.Queue[tuple[Callable[[], str], int] | None] = queue.Queue(maxsize=ECHO_QUEUE)
        self._dropped = 0
        self._writer: threading.Thread | None = None

    def put(self, line: Callable[[], str]) -> None:
        """Have a line written. It is a function, called by the thread that writes: to put the line together may take a disk."""
        with self._lock:
            try:
                if self._writer is None:
                    writer = threading.Thread(target=self._write, name=f"echo-{self._stream}", daemon=True)
                    writer.start()
                    self._writer = writer
                self._queue.put_nowait((line, self._dropped))
            except (queue.Full, RuntimeError):  # no thread can start now: the next line tries again
                self._dropped += 1
            else:
                self._dropped = 0

    def _write(self) -> None:
        """The thread: write each line until close()."""
        while (item := self._queue.get()) is not None:
            line, dropped = item
            with contextlib.suppress(Exception):
                text = line()
                if dropped:
                    text += f" ({dropped} earlier lines were not echoed: {self._stream} was too slow)"
                print(text, file=getattr(sys, self._stream), flush=True)

    def close(self, timeout: float = 2.0) -> None:
        """Let the thread write what is queued, for at most timeout seconds (at exit)."""
        with self._lock:
            writer = self._writer
        if writer is None:
            return
        with contextlib.suppress(queue.Full):
            self._queue.put(None, timeout=timeout)
        writer.join(timeout)


# ---------------------------
#   write_utf8
# ---------------------------
def write_utf8() -> None:
    """Have stdout and stderr write UTF-8, whatever the language of the system is. For the start of a program.

    journald shows a line in another encoding as "blob data", and a line
    with a character that such an encoding lacks (the name of a drive, in
    another alphabet) could not be written at all.
    """
    for stream in (sys.stdout, sys.stderr):
        if isinstance(stream, io.TextIOWrapper):  # there is none when it was closed before the start
            stream.reconfigure(encoding="utf-8", errors="backslashreplace")


# ---------------------------
#   _page_line
# ---------------------------
def _page_line(record: logging.LogRecord) -> str:
    """A record as a line of the log of the page: its level when something is wrong, its message, the error that came with it."""
    line = record.getMessage()
    if record.levelno >= logging.WARNING:
        line = f"{record.levelname}: {line}"
    if record.exc_info and record.exc_info[1] is not None:
        line += f": {reason(record.exc_info[1])}"
    return line


# ---------------------------
#   LogHandler
# ---------------------------
class LogHandler(logging.Handler):
    """Write the records of logging to stderr through an Echo, which also puts their tracebacks together.

    show gets them too, but for those with TOLD, each as a line for the log
    of the page: that is where the page sends whoever asks what is wrong.
    A traceback stays in stderr: the line has the error alone.
    """

    def __init__(self, show: Callable[[str], None] | None = None) -> None:
        """Nothing is written before the first record."""
        super().__init__()
        self._echo = Echo("stderr")
        self._show = show

    def emit(self, record: logging.LogRecord) -> None:
        """Queue a record, with its message as it is now: its arguments may change before it is written."""
        try:
            record.msg, record.args = record.getMessage(), None
        except Exception:  # arguments that do not fit the message: logging says where
            self.handleError(record)
            return
        self._echo.put(partial(self.format, record))
        if self._show is not None and not hasattr(record, "told"):
            with contextlib.suppress(Exception):  # as an error whose text cannot be made: stderr has the record
                self._show(_page_line(record))

    def close(self) -> None:
        """Write the last records (logging.shutdown calls it at exit)."""
        self._echo.close()
        super().close()
