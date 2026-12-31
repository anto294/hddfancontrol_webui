"""The simulated host with the alerts on it (alert_simulation.py): every rule holds, and a mistake in the code is noticed."""

from __future__ import annotations

import pytest

from tests.alert_simulation import ALERTS
from tests.test_simulation import Lives, live_them

# Always the same lives, as in test_simulation.py: python -m tests.alert_simulation looks further.
SEEDS = range(1, 7)
# For each mistake in the code a life in which it shows within a few hours, or in the end if the lives change.
BROKEN_SEEDS = {
    "told_hot": 6,
    "told_gone": 16,
    "told_status": 23,
    "told_stalled": 12,
    "told_unwritable": 4,
    "told_smart": 6,
    "smart_on_time": 3,
    "summary_on_time": 2,
    "selftest_on_time": 23,
    "kept_awake": 2,
    "quiet_hours": 12,
    "delivered": 2,
    "once": 25,
    "reminded": 24,
    "noted": 30,
    "recorded": 6,
    "jobs": 1,
}


@pytest.fixture(scope="module")
def lives() -> Lives:
    """The lives of these tests."""
    return live_them(ALERTS, SEEDS, BROKEN_SEEDS)


@pytest.mark.parametrize("seed", SEEDS)
def test_the_alerts_and_the_fan_control_keep_every_rule(lives: Lives, seed: int) -> None:
    """Whatever happens to the host in half a day. A failure tells the rule, and what happened before."""
    report = lives.sound[seed]
    assert not report.violations, f"\n{report}\n\npython -m tests.alert_simulation {seed} -v shows the whole life"


@pytest.mark.parametrize("rule", ALERTS.rules)
def test_every_rule_had_something_to_look_at(lives: Lives, rule: str) -> None:
    """A rule that never applies would hold whatever the code does."""
    looked = sum(report.checked.get(rule, 0) for report in lives.sound.values())
    assert looked, "None of these lives came to it, after a change that made them others: add a seed to SEEDS"


@pytest.mark.parametrize("rule", ALERTS.rules)
def test_a_mistake_in_the_code_is_noticed(lives: Lives, rule: str) -> None:
    """With the code broken so that a rule cannot hold (BREAKS), the simulation says so."""
    assert rule in ALERTS.breaks and rule in lives.broken[rule].violations


def test_a_seed_gives_the_same_life(lives: Lives) -> None:
    """What was found can be looked at again."""
    assert lives.again == lives.sound[SEEDS[0]] and lives.again.digest != lives.sound[SEEDS[1]].digest
