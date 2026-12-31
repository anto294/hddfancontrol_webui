"""The simulated web UI, stopped at every turn of its event loop: a stop must end, whatever is under way and fails just then.

A stop comes in at an await, and there is one in every step of the monitor.
At a random time, as in the other simulations, hardly any of them is under
way: a loop of the monitor that went on after its stop, and kept the web UI
from ending until it was killed, showed in one life of some thousand. Here
every run of a life is stopped one turn later than the one before, counted
from the same moment: a look of the monitor and a round of its SMART loop,
with a summary, self-tests and messages. From the stop on, by the seed, all
goes well, no thread can be started any more, or the disk of /config does
not answer.

    python -m tests.stop_simulation 1-12 --hours 24

The rules are those of the alerts and of the fan control. How a life works
is in simulation.py and alert_simulation.py.
"""

from __future__ import annotations

import asyncio
import random
import sys
from pathlib import Path
from typing import Any

from hddfancontrol_webui.monitor import SMART_CHECK_PERIOD, Monitor
from hddfancontrol_webui.settings import Settings, from_dict
from tests.alert_simulation import ADDRESS, ALERT_RULES, AlertLife
from tests.simulation import BY_ID, RULES, Core, NoThread, SimulatedLoop, Simulation

# The look and the round, which begin together, are over after about a hundred turns, those of everything else included.
TURNS = 120


# ---------------------------
#   StopLife
# ---------------------------
class StopLife(AlertLife):
    """The life of a web UI that is stopped again and again, each time one turn later."""

    def __init__(self, seed: int, root: Path, verbose: bool = False) -> None:
        """Make the host of this seed."""
        super().__init__(seed, root, verbose)
        self.trouble = ("", "threads", "disk")[seed % 3]
        self._stops = 0
        self._threads, self.host.start_thread = self.host.start_thread, self._start_thread  # type: ignore[method-assign]
        self._no_thread = False

    def _start_thread(self, rng: random.Random) -> None:
        """None at all from the stop on, when that is the trouble of this life."""
        if self._no_thread:
            raise NoThread("can't start new thread")
        self._threads(rng)

    async def _events(self, _end: float) -> str:
        """Stop this run."""
        self._no_thread = False
        self.host.disk_hangs_until = min(self.host.disk_hangs_until, self.clock.now)
        while self.core.monitoring is None:  # noqa: ASYNC110  # the clock of the host tells no event
            await asyncio.sleep(1)
        if self._stops == 0:
            await self.core.sup.apply(self._settings(self.core))
        await asyncio.sleep(self.core.monitoring + SMART_CHECK_PERIOD - 0.01 - self.clock.now)
        loop = asyncio.get_running_loop()
        assert isinstance(loop, SimulatedLoop)
        await loop.turns(1 + self._stops % TURNS)
        self._stops += 1
        self._no_thread = self.trouble == "threads"
        if self.trouble == "disk":
            self.host.trouble()
            self.host.disk_hangs_until = self.clock.now + 100
        return "stop"

    def _settings(self, core: Core) -> Settings:
        """Those that give the monitor something to do at every look."""
        drives, every = sorted(BY_ID.values()), "* * * * *"
        document = super()._settings(core).to_dict()
        document.update(drives=drives, monitor_drives=drives, smart_schedule=every, selftest_short=every)
        document.update(notify_url=f"{ADDRESS}one", notify_summary=every, notify_quiet="", history_write_s=30)
        return from_dict(document)


# ---------------------------
#   BREAKS
# ---------------------------
async def _in_a_finally(self: Monitor) -> None:
    """Monitor._record_step as it was: an error of the alerts took the place of the cancellation."""
    try:
        await asyncio.to_thread(self.record_once)
        self._log_summary(await asyncio.to_thread(self.summary))
    finally:
        await self._update_alerts()


BREAKS: dict[str, tuple[Any, str, Any]] = {"stop": (Monitor, "_record_step", _in_a_finally)}

STOPS = Simulation("tests.stop_simulation", StopLife, (*RULES, *ALERT_RULES), BREAKS)

if __name__ == "__main__":
    sys.exit(STOPS.main(__doc__ or ""))
