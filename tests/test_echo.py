"""What the core says on stdout and stderr: whoever says it never waits, whatever becomes of the streams."""

from __future__ import annotations

import io
import logging
import os
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from hddfancontrol_webui.echo import ECHO_QUEUE, TOLD, Echo, LogHandler
from hddfancontrol_webui.supervisor import LogBuffer


class Stuck(io.StringIO):
    """A stream whose first write waits until released, and then fails as one that nobody reads any more."""

    def __init__(self) -> None:
        """Not released yet."""
        super().__init__()
        self.release = threading.Event()
        self.failed = False
        self.flushed = 0

    def flush(self) -> None:
        """Count, as each line must leave at once: on bare metal Python would keep them for a while."""
        self.flushed += 1

    def write(self, text: str) -> int:
        """Write a piece of a line."""
        if not self.failed:
            self.release.wait(5)
            self.failed = True
            raise BrokenPipeError(32, "Broken pipe")
        return super().write(text)


@pytest.fixture
def logger() -> Iterator[logging.Logger]:
    """A logger with the handler of the core, and nothing else."""
    logger = logging.Logger("hddfancontrol_webui.x")
    handler = LogHandler()
    handler.setFormatter(logging.Formatter("[webui] %(levelname)s %(name)s: %(message)s"))
    logger.addHandler(handler)
    yield logger
    handler.close()


def test_nobody_waits_for_a_stream_that_is_stuck(monkeypatch: pytest.MonkeyPatch) -> None:
    """A stdout that is full, then gone: add() returns at once and keeps every line. What was dropped is counted."""
    stdout = Stuck()
    monkeypatch.setattr(sys, "stdout", stdout)
    logs = LogBuffer(maxlen=5000)
    began = time.monotonic()
    for i in range(3000):
        logs.add("x", f"line {i}")
    assert time.monotonic() - began < 2
    assert logs.last_seq == 3000 and logs.since(2999)[0]["text"] == "line 2999"
    stdout.release.set()
    logs.close()
    logs = LogBuffer()
    logs.add("x", "written again")
    logs.close()
    lines = stdout.getvalue().splitlines()
    assert lines[0] == "[x] line 1" and lines[-1] == "[x] written again"  # the first one was lost with its error
    assert ECHO_QUEUE <= len(lines) <= ECHO_QUEUE + 2


def test_what_was_dropped_is_told(monkeypatch: pytest.MonkeyPatch) -> None:
    """In the next line that gets through. A line that cannot be put together is lost, and nothing else."""
    stderr = Stuck()
    monkeypatch.setattr(sys, "stderr", stderr)
    echo = Echo("stderr")
    echo.close()  # nothing was written: nothing to wait for

    def broken() -> str:
        raise ValueError("no line")

    echo.put(lambda: "lost with its error")
    for _ in range(100):  # the thread has taken it, and waits
        if echo._queue.empty():
            break
        time.sleep(0.01)
    for _ in range(ECHO_QUEUE + 5):
        echo.put(broken)
    stderr.release.set()
    while echo._queue.full():
        time.sleep(0.001)
    echo.put(lambda: "next")
    echo.put(lambda: "after")
    writer = echo._writer
    assert writer is not None and writer.daemon  # one that hangs does not keep the process from ending
    echo.close()
    assert stderr.getvalue() == "next (5 earlier lines were not echoed: stderr was too slow)\nafter\n"  # told once
    assert stderr.flushed == 2 and not writer.is_alive()


def test_no_thread_to_write_with(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    """A container at its limit of processes: the line is not written, the next one tries again."""

    def refused(_: Any) -> None:
        raise RuntimeError("can't start new thread")

    echo = Echo("stdout")
    with monkeypatch.context() as patch:
        patch.setattr(threading.Thread, "start", refused)
        echo.put(lambda: "one")
    echo.put(lambda: "two")
    echo.close()
    assert capsys.readouterr().out == "two (1 earlier lines were not echoed: stdout was too slow)\n"


def test_the_page_gets_what_is_logged(capsys: pytest.CaptureFixture[str]) -> None:
    """A line for each record, with its error and no traceback; not those it has already. One that fails is in stderr alone."""
    shown: list[str] = []
    logger, handler = logging.Logger("hddfancontrol_webui.x"), LogHandler(shown.append)
    logger.addHandler(handler)

    class Mute(Exception):
        def __str__(self) -> str:
            raise ValueError("no text")

    logger.info("The history goes on")
    logger.warning("Cannot save %s", "the labels", exc_info=True)  # no error is being handled
    logger.error("Cannot restore pwm1", exc_info=OSError("No such device"))
    logger.error("Told in another line", exc_info=OSError("No such device"), extra=TOLD)
    logger.error("No text for it", exc_info=Mute())
    handler.close()
    assert shown == [
        "The history goes on",
        "WARNING: Cannot save the labels",
        "ERROR: Cannot restore pwm1: OSError: No such device",
    ]
    said = capsys.readouterr().err
    assert all(
        text in said for text in ("The history goes on", "Cannot save the labels", "Told in another line", "No text for it")
    )


def test_a_traceback_is_put_together_by_the_thread(
    logger: logging.Logger, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Its lines of code are read from a disk, which may not answer: whoever logs an error goes on."""
    disk, read_by = threading.Event(), []
    real = logging.Formatter.formatException

    def slow(formatter: logging.Formatter, error: Any) -> str:
        read_by.append(threading.current_thread().name)
        disk.wait(5)
        return real(formatter, error)

    monkeypatch.setattr(logging.Formatter, "formatException", slow)
    temps = [40]
    began = time.monotonic()
    try:
        raise OSError("the disk does not answer")
    except OSError as err:
        logger.error("Failed at %s", temps, exc_info=err)
    logger.info("The next one")
    temps.append(41)  # after the record: it says what was true then
    assert time.monotonic() - began < 2
    disk.set()
    logger.handlers[0].close()
    said = capsys.readouterr().err
    assert said.startswith("[webui] ERROR hddfancontrol_webui.x: Failed at [40]\nTraceback (most recent call last):\n")
    assert 'raise OSError("the disk does not answer")' in said  # its line of code
    assert said.endswith("[webui] INFO hddfancontrol_webui.x: The next one\n") and read_by == ["echo-stderr"]


def test_a_message_with_the_wrong_arguments(logger: logging.Logger, capsys: pytest.CaptureFixture[str]) -> None:
    """A mistake in the code: it is told, never raised."""
    logger.error("One %s and %s", "argument")
    assert "Logging error" in capsys.readouterr().err


def test_what_it_writes_is_utf8() -> None:
    """On a system whose language is another encoding journald showed no temperature, and names in other alphabets were lost."""
    program = """
import sys
from hddfancontrol_webui.echo import Echo, write_utf8
write_utf8()
echo = Echo("stdout")
echo.put(lambda: "диск 38 °C \\udc80")
echo.close()
sys.stderr = None
write_utf8()
"""
    environment = {**os.environ, "PYTHONIOENCODING": "latin-1", "PYTHONPATH": str(Path(__file__).parent.parent)}
    done = subprocess.run([sys.executable, "-c", program], env=environment, capture_output=True, check=True)
    assert done.stdout.decode("utf-8") == "диск 38 °C \\udc80\n" and done.stderr == b""
