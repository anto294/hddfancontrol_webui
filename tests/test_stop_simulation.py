"""A stop of the web UI ends, at whatever turn of its event loop it comes in, and whatever fails just then (stop_simulation.py)."""

from __future__ import annotations

from tests.simulation import OWN
from tests.stop_simulation import STOPS, TURNS

# Long enough for a stop at each of the TURNS.
HOURS = 4.5


def test_a_stop_ends_at_every_turn() -> None:
    """With all well, without a thread and without the disk from the stop on; a loop that goes on after it is noticed."""
    lives = [(seed, HOURS, None) for seed in (1, 2, 3)]
    *sound, broken = STOPS.live_all([*lives, (1, HOURS, "stop")])
    for report in sound:
        assert (
            not report.violations
        ), f"\n{report}\n\npython -m tests.stop_simulation {report.seed} --hours {HOURS} -v shows it all"
        assert report.checked["stop"] >= 2 * len(OWN) * TURNS  # every output is looked at twice at each stop
    assert "stop" in broken.violations
