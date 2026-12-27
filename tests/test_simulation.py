"""The simulated host (simulation.py): the real fan control keeps every rule in it, and a mistake in the code is noticed."""

from __future__ import annotations

from dataclasses import dataclass

import pytest

from tests.simulation import BREAKS, HOURS, RULES, Report, live_all

# Always the same lives, so that a change is never blamed for what a new random one would have found before it too:
# python -m tests.simulation looks further.
SEEDS = range(1, 9)
# With a mistake in the code, a life in which each of them shows within two days, and where to give up. One with
# LEAVE_OUT_DEAD_DRIVES for the rule that is only about it.
BROKEN_SEED, BROKEN_HOURS = 69, 200.0
OTHER_SEEDS = {"unguided": 46}


@dataclass
class Lives:
    """What the lives that these tests look at have shown."""

    sound: dict[int, Report]  # by seed
    again: Report  # the first seed, for the second time
    broken: dict[str, Report]  # by the rule that the code cannot keep


@pytest.fixture(scope="module")
def lives() -> Lives:
    """Live them all at once, a process each."""
    sound = [(seed, HOURS, None) for seed in (*SEEDS, SEEDS[0])]
    broken = [(OTHER_SEEDS.get(rule, BROKEN_SEED), BROKEN_HOURS, rule) for rule in RULES]
    reports = list(live_all([*sound, *broken]))
    return Lives(
        dict(zip(SEEDS, reports, strict=False)), reports[len(SEEDS)], dict(zip(RULES, reports[len(sound) :], strict=True))
    )


@pytest.mark.parametrize("seed", SEEDS)
def test_the_fan_control_keeps_every_rule(lives: Lives, seed: int) -> None:
    """Whatever happens to the host in half a day. A failure tells the rule, the fan and what happened before."""
    report = lives.sound[seed]
    assert not report.violations, f"\n{report}\n\npython -m tests.simulation {seed} -v shows the whole life"


@pytest.mark.parametrize("rule", RULES)
def test_every_rule_had_something_to_look_at(lives: Lives, rule: str) -> None:
    """A rule that never applies would hold whatever the code does."""
    looked = sum(report.checked.get(rule, 0) for report in lives.sound.values())
    assert looked, "None of these lives came to it, after a change that made them others: add a seed to SEEDS"


@pytest.mark.parametrize("rule", RULES)
def test_a_mistake_in_the_code_is_noticed(lives: Lives, rule: str) -> None:
    """With the code broken so that a rule cannot hold (BREAKS), the simulation says so."""
    assert rule in BREAKS and rule in lives.broken[rule].violations


def test_a_seed_gives_the_same_life(lives: Lives) -> None:
    """What was found can be looked at again."""
    assert lives.again == lives.sound[SEEDS[0]] and lives.again.digest != lives.sound[SEEDS[1]].digest
