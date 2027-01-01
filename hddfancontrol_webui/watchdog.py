"""Full speed when the core itself stands still.

Whatever controls the fans runs on the event loop. What may take long has
a thread of its own (aio.py, storage.py, echo.py), but something that
nobody thought of may still hold the loop up: a file on a disk that does
not answer, a driver that hangs, a mistake. The fans would keep their last
speed however hot the drives get, and none of the safety rules could act:
they run on the loop too. So a thread that does nothing else looks at it.
"""

from __future__ import annotations

import asyncio
import threading
import time
from collections.abc import Callable

# How often the event loop shows that it goes on, and the thread looks.
BEAT_S = 5.0
# The event loop stood still for this long: full speed.
PATIENCE_S = 30.0


# ---------------------------
#   Watchdog
# ---------------------------
class Watchdog:
    """A thread that calls full_speed when the event loop has stood still for PATIENCE_S, and again until it goes on."""

    def __init__(self, full_speed: Callable[[], None], log: Callable[[str], None]) -> None:
        """Both are called in the thread, and neither may wait for the event loop."""
        self._full_speed = full_speed
        self._log = log
        self._over = threading.Event()
        self._beat = self._looked = time.monotonic()
        self._late = False
        self._barked_at: float | None = None

    async def run(self) -> None:
        """Show that the event loop goes on, until cancelled."""
        thread: threading.Thread | None = None
        try:
            while True:
                self.beat()
                if thread is None:
                    thread = self._start()
                await asyncio.sleep(BEAT_S)
        finally:
            self._over.set()

    def _start(self) -> threading.Thread | None:
        """Start the thread; None when there is none to be had now (a container at its limit of processes): at the next beat."""
        thread = threading.Thread(target=self._watch, name="watchdog", daemon=True)
        self._looked = time.monotonic()
        try:
            thread.start()
        except RuntimeError:
            return None
        return thread

    def _watch(self) -> None:
        """The thread."""
        while not self._over.wait(BEAT_S):
            self.look()

    def beat(self) -> None:
        """The event loop goes on."""
        self._beat = time.monotonic()

    def look(self) -> None:
        """Full speed when the last beat is too old. The fans first, the log after.

        A look that comes late itself, once, says nothing of the event loop:
        the whole process stood still (docker pause, a host that was
        suspended), and the loop has not had its turn yet.
        """
        now = time.monotonic()
        late, self._looked = now - self._looked > 2 * BEAT_S, now
        self._late = late and not self._late
        still = now - self._beat
        if still < PATIENCE_S:
            if self._barked_at is not None:
                self._log(
                    f"The web UI goes on, after it hung for {self._beat - self._barked_at:.0f} s: it controls the fans again"
                )
                self._barked_at = None
        elif not self._late:
            self._full_speed()
            if self._barked_at is None:
                self._barked_at = self._beat
                self._log(
                    f"ERROR: the web UI has been hanging for {still:.0f} s, maybe because of a disk that does not answer: "
                    "the fans it controls are at full speed until it goes on (HFC-214)"
                )
