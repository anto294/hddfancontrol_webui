"""The simulated host (simulation.py): the real fan control keeps every rule in it, and a mistake in the code is noticed."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass

import pytest

from tests.simulation import FAN_CONTROL, HOURS, Report, Simulation

# Always the same lives, so that a change is never blamed for what a new random one would have found before it too:
# python -m tests.simulation looks further.
SEEDS = range(1, 9)
# With a mistake in the code, a life in which each of them shows within two days, and where to give up. One with
# LEAVE_OUT_DEAD_DRIVES, or with its fans in the environment, for the rule that is only about that.
BROKEN_SEED, BROKEN_HOURS = 69, 200.0
OTHER_SEEDS = {"unguided": 46, "free": 44, "named": 5}


@dataclass
class Lives:
    """What the lives that these tests look at have shown."""

    sound: dict[int, Report]  # by seed
    again: Report  # the first seed, for the second time
    broken: dict[str, Report]  # by the rule that the code cannot keep


def live_them(simulation: Simulation, seeds: Sequence[int], broken: Mapping[str, int]) -> Lives:
    """Live half a day of each of the seeds, and with each mistake a life of the seed that it shows in, all at once."""
    sound = [(seed, HOURS, None) for seed in (*seeds, seeds[0])]
    reports = list(simulation.live_all([*sound, *((broken[rule], BROKEN_HOURS, rule) for rule in simulation.rules)]))
    of_rules = dict(zip(simulation.rules, reports[len(sound) :], strict=True))
    return Lives(dict(zip(seeds, reports, strict=False)), reports[len(seeds)], of_rules)


@pytest.fixture(scope="module")
def lives() -> Lives:
    """The lives of these tests."""
    return live_them(FAN_CONTROL, SEEDS, {rule: OTHER_SEEDS.get(rule, BROKEN_SEED) for rule in FAN_CONTROL.rules})


@pytest.mark.parametrize("seed", SEEDS)
def test_the_fan_control_keeps_every_rule(lives: Lives, seed: int) -> None:
    """Whatever happens to the host in half a day. A failure tells the rule, the fan and what happened before."""
    report = lives.sound[seed]
    assert not report.violations, f"\n{report}\n\npython -m tests.simulation {seed} -v shows the whole life"


@pytest.mark.parametrize("rule", FAN_CONTROL.rules)
def test_every_rule_had_something_to_look_at(lives: Lives, rule: str) -> None:
    """A rule that never applies would hold whatever the code does."""
    looked = sum(report.checked.get(rule, 0) for report in lives.sound.values())
    assert looked, "None of these lives came to it, after a change that made them others: add a seed to SEEDS"


@pytest.mark.parametrize("rule", FAN_CONTROL.rules)
def test_a_mistake_in_the_code_is_noticed(lives: Lives, rule: str) -> None:
    """With the code broken so that a rule cannot hold (BREAKS), the simulation says so."""
    assert rule in FAN_CONTROL.breaks and rule in lives.broken[rule].violations


def test_a_seed_gives_the_same_life(lives: Lives) -> None:
    """What was found can be looked at again."""
    assert lives.again == lives.sound[SEEDS[0]] and lives.again.digest != lives.sound[SEEDS[1]].digest
