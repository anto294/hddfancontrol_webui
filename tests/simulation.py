"""A simulated host for the fan control: half a day of its life in a few seconds, with everything that can go wrong.

The other tests check the cases that somebody thought of. What broke on
real hosts were combinations of them: a chip that goes just as its fan
leaves the settings, a clock set back right after a start. Here a random
generator puts such things one after the other around the real Supervisor,
FanController, PwmWriter and TempLog, on a fake /sys and /dev, with fake
programs and a clock that jumps from one timer to the next. Every few
seconds of that clock the rules of docs/fan-control.md (RULES) are checked
on the files of the fake fans, from what the simulation itself knows of the
host, never from what the code believes.

    python -m tests.simulation                       some lives, one line each
    python -m tests.simulation 100-200 --hours 24    a longer search, after a change to the fan control
    python -m tests.simulation 123 -v                one life, with everything that happens in it
    python -m tests.simulation 1 --broken hot        the same with the code broken on purpose (BREAKS)

A seed gives the same life every time, with the same code and Python. Each
life has a process of its own (live): the clock and the programs are replaced
in the whole process (_install), and the tasks of a run that was killed must
stay as they are for good, since nothing cleans up after a SIGKILL (_bury).

To add something that can happen, write a method of Life and name it in
EVENTS. To add a rule, write a method of Rules, name it among the rules, and
give it a mistake in BREAKS that it must notice. alert_simulation.py puts the
monitor, the alerts and the history on the same host, with rules of their own.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import errno
import hashlib
import itertools
import json
import logging
import os
import random
import re
import selectors
import shutil
import string
import subprocess
import sys
import tempfile
import traceback
import types
from collections import Counter, deque
from collections.abc import Callable, Coroutine, Iterable, Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, date, datetime
from functools import partial
from pathlib import Path
from typing import Any, NamedTuple

from hddfancontrol_webui import __main__ as main_module
from hddfancontrol_webui import answers, fancontrol, hardware, labels, storage, supervisor, watchdog
from hddfancontrol_webui import settings as settings_module
from hddfancontrol_webui.backup import make_backup, place_labels, read_backup
from hddfancontrol_webui.const import (
    ENV_PLACES_FILE,
    MANUAL_IDLE_TIMEOUT,
    MANUAL_WATCH_PERIOD,
    PLACE_PERIOD,
    PWM_STATE_FILE,
    RESTART_DELAY_MAX,
    SETTINGS_FILE,
    STOP_TIMEOUT,
    TEMP_LOG_DIR,
    TEMP_LOG_FILE,
)
from hddfancontrol_webui.settings import SOURCE_ENV, Pwm, Settings, SettingsError, SettingsStore, from_dict
from hddfancontrol_webui.templog import TempLog, split_sample

REPO = Path(__file__).resolve().parents[1]
HOURS = 12.0
# The rules look at the fans this often, in seconds of the simulated clock.
LOOK_PERIOD = 5.0
# How long the code may take to follow a change, beyond an interval and PLACE_PERIOD: threads, a program that stops slowly.
MARGIN_S = 25.0

# A stop that lasts longer has no end: it waits for a disk, and for each program that does not stop, but not for ever.
STOP_MAX_S = 1800.0

# A change that lasts longer has none either: it stops the programs and starts them again.
BUSY_MAX_S = 180.0

# The bytes at which a log in memory is emptied: few, for it to happen every quarter of an hour or so.
LOG_ROOM = 4096

DRIVES = {"sda": "ata-A1", "sdb": "ata-B2", "sdc": "ata-C3", "nvme0n1": "nvme-D4"}
BY_ID = {kernel: f"/dev/disk/by-id/{name}" for kernel, name in DRIVES.items()}
# The chips, by their place in /sys/devices, with their files at a boot. The outputs are in the modes that real ones are
# found in: automatic (2, 5), manual (1), full speed without control (0), and one whose driver has no pwmN_enable. What
# their drivers do with a value and with a mode is in DriverFile. The first is on an I2C bus, as on some server boards, and
# the second on USB, as a fan controller that one adds: the kernel gives the bus, and the device on USB, another number each
# time that they come (Host.move). The first has its files where its device is, as the driver w83795 of such boards (OLD).
CHIPS: dict[str, tuple[str, dict[str, str]]] = {
    "nct": (
        "pci0000:00/0000:00:1f.4/i2c-0/0-002d",
        {
            "name": "nct6798",
            "pwm1": "90",
            "pwm1_enable": "5",
            "pwm2": "80",
            "pwm2_enable": "2",
            "pwm3": "70",
            "pwm3_enable": "1",
        },
    ),
    "it87": (
        "pci0000:00/0000:00:14.0/usb1/1-9/1-9:1.0/0003:1B1C:0C10",
        {"name": "it8688", "pwm1": "60", "pwm1_enable": "2", "pwm2": "50", "pwm2_enable": "0", "pwm3": "110"},
    ),
    "core": ("platform/coretemp.0", {"name": "coretemp", "temp1_input": "45000", "temp2_input": "44000"}),
    "nvme": ("pci0000:00/0000:01:00.0/nvme/nvme0", {"name": "nvme", "temp1_input": "39000"}),
}
# The chips whose driver registers in the old way of the kernel: hwmonN has the link to their device, and nothing else.
OLD = frozenset({"nct"})
# In one life in three the first two are behind a controller that has several I2C buses, as that of AMD processors has: each
# is on a bus of its own, at the same address, and only the names of the buses tell which one is which.
SEVERAL_BUSES = "pci0000:00/0000:00:14.0"
BUSES = {"nct": "SMBus PIIX4 adapter port 0 at 0b00", "it87": "SMBus PIIX4 adapter port 2 at 0b00"}


# A web UI that is set with the variables of its container, written at the first boot: the chips have the numbers 0 to 3.
VARIABLES = {
    "DRIVES": f"{BY_ID['sda']} {BY_ID['sdb']}",
    "PWM": "/sys/class/hwmon/hwmon0/device/pwm1:100:60 /sys/class/hwmon/hwmon1/pwm2:120:50",
    "HWMONS": "/sys/class/hwmon/hwmon2/temp1_input:50:90",
    "INTERVAL": "30s",
}


# ---------------------------
#   Clock
# ---------------------------
class Clock:
    """The clocks of the host: the steady one, and the one on the wall, which can be wrong."""

    def __init__(self) -> None:
        """Begin with the wall clock right."""
        self.now = 10_000.0
        self.base = datetime(2026, 1, 1, tzinfo=UTC).timestamp()  # the time of day when now was 0
        self.skew = 0.0
        self.changed = 0.0  # when the skew last did
        self.slept = 0.0  # how long the host has slept, in all: the steady clock stands still then

    def wall(self) -> float:
        """The time of day, in seconds since 1970."""
        return self.base + self.now + self.skew


# ---------------------------
#   SkippingSelector
# ---------------------------
class SkippingSelector(selectors.SelectSelector):
    """A selector that never waits: where the loop would sleep until its next timer, the clock goes there at once."""

    def __init__(self, clock: Clock) -> None:
        """Move this clock."""
        super().__init__()
        self._clock = clock

    def select(self, timeout: float | None = None) -> list[tuple[selectors.SelectorKey, int]]:
        """Skip the wait. Nothing of the simulation comes from a file, so nothing is ever ready."""
        if timeout is None:
            raise RuntimeError("The simulation is stuck: no timer is left to wait for")
        self._clock.now += max(0.0, timeout)
        return []


# ---------------------------
#   SimulatedLoop
# ---------------------------
class SimulatedLoop(asyncio.SelectorEventLoop):
    """An event loop on the clock of the host."""

    def __init__(self, clock: Clock) -> None:
        """Run on this clock."""
        self._steady = clock
        self._turns = 0
        self._reached: tuple[int, asyncio.Future[None]] | None = None
        super().__init__(SkippingSelector(clock))

    def time(self) -> float:
        """The steady clock of the host."""
        return self._steady.now

    def _run_once(self) -> None:
        """One turn: whatever is ready goes on up to its next wait."""
        super()._run_once()  # type: ignore[misc]  # not in the stubs: the only place that every turn comes through
        self._turns += 1
        if self._reached is not None and self._turns >= self._reached[0]:
            self._reached[1].set_result(None)
            self._reached = None

    async def turns(self, count: int) -> None:
        """Wait for as many turns, however much time that is: between two of them anything may come in."""
        self._reached = (self._turns + count, self.create_future())
        await self._reached[1]


# ---------------------------
#   Story
# ---------------------------
class Story:
    """What happened in a life: its last lines, for a report, and a digest of all of them, to compare two lives."""

    def __init__(self, clock: Clock, root: Path, verbose: bool) -> None:
        """Date the lines with this clock; root, a temporary folder, is left out of them."""
        self._clock, self._root, self._verbose = clock, str(root), verbose
        self._last: deque[str] = deque(maxlen=40)
        self._digest = hashlib.sha256()

    def tell(self, line: str) -> None:
        """Add a line."""
        line = f"{self._clock.now:9.1f} {line.replace(self._root, '')}"
        self._last.append(line)
        self._digest.update(line.encode())
        if self._verbose:
            print(line)

    def last(self) -> str:
        """The last lines."""
        return "\n".join(self._last)

    def digest(self) -> str:
        """The same for the same life."""
        return self._digest.hexdigest()


# ---------------------------
#   Output
# ---------------------------
class Output(NamedTuple):
    """A PWM output: its chip and its file, whatever hwmon number the chip has now."""

    chip: str
    file: str

    def __str__(self) -> str:
        """As the reports name it."""
        return f"{self.chip}/{self.file}"


# What the mode and the value of each output are while nobody drives it.
OWN = {
    Output(chip, file): (files.get(f"{file}_enable"), value)
    for chip, (_, files) in CHIPS.items()
    for file, value in files.items()
    if file.startswith("pwm") and not file.endswith("_enable")
}


# ---------------------------
#   NoThread
# ---------------------------
class NoThread(RuntimeError):
    """An error that can come up nearly anywhere, and that no code expects by name."""


# ---------------------------
#   _at_full
# ---------------------------
def _at_full(value: str | None) -> bool:
    """Whether an output is at full speed: 254 is what is left of 255 on a chip with 7 bits for it."""
    return value is not None and int(value) >= 254


# ---------------------------
#   Chip
# ---------------------------
@dataclass
class Chip:
    """Where a chip is, and what its outputs take."""

    number: int | None = None  # of its hwmon folder; None: gone from the host
    since: float = 0.0  # when anything here last changed
    refusing: set[str] = field(default_factory=set)  # the outputs that refuse every write


# ---------------------------
#   Host
# ---------------------------
class Host:
    """The fake host: its drives, its chips with their files, and what can happen to them."""

    def __init__(
        self, root: Path, clock: Clock, log_in_memory: bool, leave_out: bool, with_variables: bool, several_buses: bool
    ) -> None:
        """Make its /sys and /dev under root, with every chip there.

        log_in_memory: whether there is a place for the temperature log, or
        it is in /config. leave_out: LEAVE_OUT_DEAD_DRIVES. with_variables:
        whether the environment of the web UI has drives and fans, by the
        paths that they have at the first boot. several_buses: whether the
        chips of BUSES are on the buses of one controller.
        """
        self.clock = clock
        self._buses = dict(BUSES) if several_buses else {}
        # The bus of these chips has other users, as the SMBus of a server has its BMC. How many things were asked of each
        # since it was busy.
        self._on_i2c = {name for name, (place, _) in CHIPS.items() if "/i2c-" in place} | set(self._buses)
        self._asked: Counter[str] = Counter()
        self.bus_rng = random.Random("bus")
        self.variables = dict(VARIABLES) if with_variables else {}
        self.log_in_memory, self.leave_out = log_in_memory, leave_out
        self.sys, self.dev, self.config, self._aside = root / "sys", root / "dev", root / "config", root / "aside"
        self._memory = root / "memory"
        self.boot_id = root / "boot_id"
        self.meddled: set[Output] = set()  # what was taken back from the web UI, until it says so
        self.mode_refused: set[Output] = set()  # the outputs that refused a mode in this run of the web UI
        self.config_full_until = 0.0  # until when nothing can be written there
        self.state_unsaved = False  # whether the state of the fans was refused there when it was last written
        # Until when a thread cannot always be started, and until when the disk of /config does not answer: every thread that
        # is asked for something then waits for it, and so does hddfancontrol when its log is there.
        self.threads_fail_until = self.disk_hangs_until = 0.0
        self.threads_began = 0.0  # since when the threads have had trouble, of one kind or the other
        self.stood_still = 0.0  # how long the event loop of the web UI has stood still, in all: only the watchdog can tell
        self.temps = dict.fromkeys(DRIVES, 35.0)
        self.towards = dict.fromkeys(DRIVES, 30.0)  # the temperature that each drive is heading for
        self.asleep: set[str] = set()
        self.away: set[str] = set()  # the drives that are gone: dead, unplugged, or dropped by their controller
        # The name that the kernel has given each drive, and since when: another one when it jumps (sda is sdaa then).
        self.nodes: dict[str, tuple[str, float]] = {}
        self._came = itertools.count(1)  # the disks that have come (diskseq)
        # The drives that are there and answer nothing: until when, and whether hddfancontrol hangs with them or ends.
        self.mute: dict[str, tuple[float, bool]] = {}
        self.drives_changed = 0.0  # when one last went or came back, or an extra sensor could or could not be read any more
        self.chips = {name: Chip() for name in CHIPS}
        for folder in (self.sys / "class" / "hwmon", self.dev / "disk" / "by-id", self.config, self._aside):
            folder.mkdir(parents=True)
        for kernel in DRIVES:
            self._connect(kernel, kernel)
        self._met = 0  # how many HID devices, and I2C buses, the kernel has met
        for name, (_, files) in CHIPS.items():
            (self._aside / name).mkdir()
            for file, value in files.items():
                (self._aside / name / file).write_text(f"{value}\n")
        self.boot(range(len(CHIPS)), 0.0)

    def boot(self, numbers: Sequence[int], skew: float) -> None:
        """The host starts: the chips as their BIOS leaves them, under these hwmon numbers, and a clock that may be wrong."""
        self.boot_id.write_text(f"boot at {self.clock.now}\n")
        self.clock.skew, self.clock.changed = skew, self.clock.now
        self.state_unsaved = False
        for name in CHIPS:
            self.reset(name)
        self.meddled.clear()  # the web UI had none
        self.move(dict(zip(CHIPS, numbers, strict=True)))

    def _hwmon(self, name: str) -> str:
        """The folder of a chip that is on the host, as its paths in /sys have it."""
        return f"/class/hwmon/hwmon{self.chips[name].number}{'/device' if name in OLD else ''}"

    def folder(self, name: str) -> str:
        """The folder with the files of a chip: in hwmon, or aside while the chip is gone."""
        return f"{self._aside}/{name}" if self.chips[name].number is None else f"{self.sys}{self._hwmon(name)}"

    def move(self, numbers: Mapping[str, int | None]) -> None:
        """Give these chips other hwmon numbers, all at once. None takes a chip off the host, its outputs as they are."""
        for name in numbers:
            if (number := self.chips[name].number) is not None:
                files = Path(self.folder(name)).resolve()
                self.chips[name].number = None
                os.rename(files, self.folder(name))
                shutil.rmtree(self.sys / "class" / "hwmon" / f"hwmon{number}", ignore_errors=True)  # only there for an OLD one
        for name, number in numbers.items():
            aside = Path(self.folder(name))
            self.chips[name].number, self.chips[name].since = number, self.clock.now
            if number is not None:
                device, hwmon = self._device(name), self.sys / "class" / "hwmon" / f"hwmon{number}"
                if name in OLD:
                    hwmon.mkdir()
                    os.rename(aside, device)
                else:
                    os.rename(aside, hwmon)
                (hwmon / "device").unlink(missing_ok=True)
                (hwmon / "device").symlink_to(device)

    def _device(self, name: str) -> Path:
        """Make the device of a chip that comes to the host."""
        if name in self._buses:
            return self._on_its_bus(self._buses[name])
        device = self.sys / "devices" / CHIPS[name][0]
        if "/usb1/" in CHIPS[name][0]:
            self._met += 1
            device = device.with_name(f"{device.name}.{self._met:04X}")
        if "/i2c-0/" in CHIPS[name][0]:
            self._met += 1
            bus = device.parent
            shutil.rmtree(bus.parent, ignore_errors=True)  # the bus went with the chip: its device has one
            device = bus.with_name(f"i2c-{self._met}") / device.name.replace("0-", f"{self._met}-", 1)
        device.mkdir(parents=True, exist_ok=True)
        return device

    def _on_its_bus(self, name: str) -> Path:
        """Make the device of a chip on the bus of this name, one of several, which comes back under another number."""
        controller = self.sys / "devices" / SEVERAL_BUSES
        for bus in controller.glob("i2c-*"):
            if (bus / "name").read_text() == f"{name}\n":
                shutil.rmtree(bus)
        self._met += 1
        device = controller / f"i2c-{self._met}" / f"{self._met}-002d"
        device.mkdir(parents=True)
        (device.parent / "name").write_text(f"{name}\n")
        return device

    def reset(self, name: str) -> None:
        """The outputs of a chip as they were at the boot: what some drivers do when they are loaded again."""
        for output in OWN:
            if output.chip == name:
                self.refuse(output, False)
                self.take_back(output)

    def take_back(self, output: Output) -> None:
        """Put an output in the mode and at the value that it had at the boot, without a word to the web UI."""
        for file in (output.file, f"{output.file}_enable"):
            if output.file not in self.chips[output.chip].refusing and file in CHIPS[output.chip][1]:
                Path(self.folder(output.chip), file).write_text(f"{CHIPS[output.chip][1][file]}\n")
        self.meddled.add(output)
        self.chips[output.chip].since = self.clock.now

    def chill(self, cold: bool) -> None:
        """The extra sensor that _settings chooses goes under zero, which hddfancontrol cannot read, or comes back."""
        Path(self.folder("core"), "temp1_input").write_text("-3000\n" if cold else "45000\n")
        self.drives_changed = self.clock.now  # what is measured changed

    def _connect(self, kernel: str, node: str) -> None:
        """A drive comes, under this name of the kernel."""
        self.nodes[kernel] = (node, self.clock.now)
        (self.dev / node).touch()
        block, link = self.sys / "class" / "block" / node, self.dev / "disk" / "by-id" / DRIVES[kernel]
        block.mkdir(parents=True)
        (block / "diskseq").write_text(f"{next(self._came)}\n")
        link.unlink(missing_ok=True)
        link.symlink_to(f"../../{node}")

    def pull(self, kernel: str) -> None:
        """A drive goes."""
        node, _ = self.nodes[kernel]
        (self.dev / node).unlink()
        shutil.rmtree(self.sys / "class" / "block" / node)
        self.away.add(kernel)
        self.drives_changed = self.clock.now

    def insert(self, kernel: str, elsewhere: bool = False) -> None:
        """A drive comes back, and answers; elsewhere: under another name, since something has the old one open."""
        node, _ = self.nodes[kernel]
        if elsewhere:
            number, letters = next(self._came), string.ascii_lowercase
            node = f"nvme{number}n1" if kernel.startswith("nvme") else f"sd{letters[number // 26 % 26]}{letters[number % 26]}"
        self._connect(kernel, node)
        self.away.discard(kernel)
        if kernel in self.mute:
            until, hangs = self.mute[kernel]
            self.mute[kernel] = (min(until, self.clock.now), hangs)
        self.drives_changed = self.clock.now

    def muted(self, hanging: bool = False) -> set[str]:
        """The drives that answer nothing now; with hanging, only those with which hddfancontrol hangs."""
        return {kernel for kernel, (until, hangs) in self.mute.items() if self.clock.now < until and (hangs or not hanging)}

    def refuse(self, output: Output, refuse: bool, only_mode: bool = False) -> None:
        """Make an output refuse every write, or only those of its mode, or take them again. Not for root, who writes any file."""
        chip = self.chips[output.chip]
        for file in (output.file, f"{output.file}_enable"):
            if file in CHIPS[output.chip][1]:
                refused = refuse and (file != output.file or not only_mode)
                os.chmod(f"{self.folder(output.chip)}/{file}", 0o400 if refused else 0o600)
        chip.refusing = chip.refusing | {output.file} if refuse else chip.refusing - {output.file}
        chip.since = self.clock.now

    def start_thread(self, rng: random.Random) -> None:
        """Raise what Python does when the container has as many as it may (pids_limit)."""
        if self.clock.now < self.threads_fail_until and rng.random() < 0.3:
            raise NoThread("can't start new thread")

    def trouble(self) -> None:
        """The threads have trouble from now on: the one of before counts too, when the supervisor has not looked since."""
        if self.threads_end < self.clock.now - 2 * PLACE_PERIOD:
            self.threads_began = self.clock.now

    @property
    def threads_end(self) -> float:
        """When all is well again with the threads. The control of the fans waits for none: only the rest does."""
        return max(self.threads_fail_until, self.disk_hangs_until)

    def temp_log(self) -> Path:
        """Where a new run of the web UI has the temperature log: in a folder of its own in memory, or always in /config."""
        if not self.log_in_memory:
            return self.config / TEMP_LOG_DIR / TEMP_LOG_FILE
        self._memory.mkdir(exist_ok=True)
        folder = self._memory / str(len(list(self._memory.iterdir())))
        folder.mkdir()
        return folder / TEMP_LOG_FILE

    @property
    def log_hangs_until(self) -> float:
        """Until when the temperature log can be neither written nor read: never, for the disk of /config, in memory."""
        return 0.0 if self.log_in_memory else self.disk_hangs_until

    @property
    def log_full_until(self) -> float:
        """Until when the temperature log cannot be written, though all the rest goes on."""
        return 0.0 if self.log_in_memory else self.config_full_until

    def here(self) -> list[str]:
        """The chips that are on the host."""
        return [name for name, chip in self.chips.items() if chip.number is not None]

    def free(self) -> list[int]:
        """The hwmon numbers that no chip has: few, so that a chip often gets the one that another had."""
        return sorted(set(range(len(CHIPS))) - {chip.number for chip in self.chips.values()})

    def read(self, output: Output, suffix: str = "") -> str | None:
        """The value of an output now, or with _enable its mode; None when it has no such file."""
        if output.file + suffix not in CHIPS[output.chip][1]:
            return None
        with open(f"{self.folder(output.chip)}/{output.file}{suffix}", encoding="utf-8") as file:
            return file.read().strip()

    def file(self, path: str) -> Path:
        """The file of the fake host that stands for a /sys path, through its driver when it is one of an output."""
        name = path.removesuffix("_enable")
        output = self.at(name)
        return Path(self.sys, path.removeprefix("/sys/")) if output is None else DriverFile.of(self, output, path != name)

    def busy(self, chip: str) -> bool:
        """Whether something else has the bus of a chip just as this is asked of it: now and then, and never twice in a row."""
        if chip not in self._on_i2c:
            return False
        self._asked[chip] += 1
        if self._asked[chip] <= fancontrol.TRIES or self.bus_rng.random() > 0.03:
            return False
        self._asked[chip] = 0
        return True

    def path(self, output: Output) -> str | None:
        """The /sys path of an output now, or None while its chip is gone."""
        return f"/sys{self._hwmon(output.chip)}/{output.file}" if output.chip in self.here() else None

    def owner(self, path: str) -> str | None:
        """The chip that has the hwmon folder of this /sys path now."""
        return next(
            (name for name in self.here() if path.startswith(f"/sys/class/hwmon/hwmon{self.chips[name].number}/")), None
        )

    def at(self, path: str) -> Output | None:
        """The output that has this /sys path now."""
        return next((output for output in OWN if self.path(output) == path), None)

    def output_of(self, pwm: Pwm) -> Output | None:
        """The output that a fan of the settings stands for: by the chip kept with it, wherever that chip is."""
        file = pwm.path.rsplit("/", 1)[-1]
        if pwm.chip is None:
            return self.at(pwm.path)
        return next((o for o in OWN if o.file == file and self.named(pwm.chip) == o.chip), None)

    def named(self, chip: str) -> str | None:
        """The chip that a path of /sys/devices stands for, whatever the number of its I2C bus was when it was kept."""
        place = re.sub(r"/i2c-\d+/\d+-", "/i2c-0/0-", chip.removeprefix("/sys/devices/"))
        places = {name: path for name, (path, _) in CHIPS.items()}
        places |= {name: f"{SEVERAL_BUSES}/i2c-{bus.replace(' ', '_')}/002d" for name, bus in self._buses.items()}
        return next((name for name, path in places.items() if path == place), None)

    def usable(self, output: Output) -> bool:
        """Whether an output is on the host and takes writes."""
        chip = self.chips[output.chip]
        return chip.number is not None and output.file not in chip.refusing

    def in_manual(self, output: Output) -> bool:
        """Whether an output is in manual mode, or has no mode; 0 is manual too at full speed, as nct6775 says it."""
        mode = self.read(output, "_enable")
        return mode in (None, "1") or (mode == "0" and _at_full(self.read(output)))

    def is_own(self, output: Output) -> bool:
        """Whether an output is as its chip has it, or as it is given back: 255 for one found in manual mode."""
        mode, value = OWN[output]
        if mode in (None, "1"):
            return self.read(output) == value or _at_full(self.read(output))
        return self.read(output, "_enable") == mode


# ---------------------------
#   DriverFile
# ---------------------------
class DriverFile(type(Path())):  # type: ignore[misc]
    """The file with the value of an output, or with its mode, as the driver of its chip takes it and gives it.

    From the drivers of Linux 6.12. nct6775 refuses a value while the chip
    drives the output, and has no mode 0: it is manual mode at 255, and what
    it answers for that. it87, on the older chips, takes a value while the
    chip drives the output and does nothing with it, and keeps 7 bits of the
    others. What is asked of a chip while something else has its bus is an
    error for some drivers (nct7904), and many say nothing of a write that
    is lost (w83795).
    """

    host: Host
    output: Output
    is_mode: bool

    @classmethod
    def of(cls, host: Host, output: Output, is_mode: bool) -> DriverFile:
        """The file of an output where its chip is now."""
        file: DriverFile = cls(f"{host.folder(output.chip)}/{output.file}{'_enable' if is_mode else ''}")
        file.host, file.output, file.is_mode = host, output, is_mode
        return file

    def read_text(self, *_args: Any, **_options: Any) -> str:
        """What a read of the file gives."""
        if self.host.busy(self.output.chip):
            raise OSError(errno.EBUSY, os.strerror(errno.EBUSY))
        text = super().read_text()
        full = self.is_mode and self.output.chip == "nct" and self.host.read(self.output) == "255"
        return "0\n" if full and text == "1\n" else str(text)

    def write_text(self, data: str, *_args: Any, **_options: Any) -> int:
        """What a write to the file does."""
        if self.host.busy(self.output.chip):
            if self.host.bus_rng.random() < 0.5:
                raise OSError(errno.EBUSY, os.strerror(errno.EBUSY))
            return len(data)
        if not self.is_mode and self.host.read(self.output, "_enable") not in (None, "0", "1"):
            if self.output.chip == "nct":
                raise OSError(errno.EBUSY, os.strerror(errno.EBUSY))
            return len(data)
        if not self.is_mode and self.output.chip == "it87":
            data = f"{int(data) & ~1}\n"
        if self.is_mode and self.output.chip == "nct" and data.strip() == "0":
            data = "1\n"
            Path(str(self).removesuffix("_enable")).write_text("255\n")
        try:
            return int(super().write_text(data))
        except OSError:
            if self.is_mode:
                self.host.mode_refused.add(self.output)
            raise


# ---------------------------
#   Sample
# ---------------------------
class Sample(NamedTuple):
    """What hddfancontrol wrote in its temperature log, and when."""

    at: float
    pid: int
    drives: dict[str, float | None]
    owners: tuple[str | None, ...]  # the chip that each extra sensor was read from


# ---------------------------
#   Program
# ---------------------------
class Program:
    """A fake program with what the supervisor uses of a process: hddfancontrol (measuring, or its PWM test) or hd-idle."""

    def __init__(self, programs: Programs, argv: tuple[str, ...]) -> None:
        """Start it."""
        self._programs, self.argv = programs, argv
        self.pid = next(programs.pids)
        self.returncode: int | None = None
        self.stdout = asyncio.StreamReader()
        self._over = asyncio.Event()
        # Some daemons take longer than STOP_TIMEOUT to stop: only a SIGKILL ends them. The PWM test dies at once.
        self._stubborn = "pwm-test" not in argv and programs.rng.random() < 0.05
        # Half of those that hang with a drive hang in the kernel: no signal ends them before the drive answers.
        self._in_kernel = programs.rng.random() < 0.5
        # What the names of the drives lead to: the real ones look at it when they start, and never again.
        self.nodes = dict(programs.host.nodes)
        self._began = self._killed = False
        self._task = asyncio.create_task(self._run())

    @property
    def measures(self) -> bool:
        """Whether it is the hddfancontrol that reads the drives."""
        return "daemon" in self.argv

    async def _run(self) -> None:
        """Do its work, then end as a process does."""
        code, self._began = -15, True
        try:
            if self.measures:
                await self._measure()
            elif "pwm-test" in self.argv:
                await self._test_fan()
                code = 0
            else:  # hd-idle, which does nothing here
                await asyncio.Event().wait()
        except asyncio.CancelledError:
            pass  # a signal ended it: the code says so
        except OSError as err:
            self.stdout.feed_data(f"Error: {err}\n".encode())
            code = 1
        finally:
            self._end(code)

    def _end(self, code: int) -> None:
        """The process is over."""
        self.returncode = code
        if self in self._programs.running:
            self._programs.running.remove(self)
        self.stdout.feed_eof()
        self._over.set()

    def _option(self, name: str) -> list[str]:
        """The values given to an option."""
        if name not in self.argv:
            return []
        return list(itertools.takewhile(lambda value: not value.startswith("--"), self.argv[self.argv.index(name) + 1 :]))

    async def _measure(self) -> None:
        """Measure every interval."""
        if self._programs.host.clock.now < self._programs.fails_until:
            raise OSError("hddfancontrol cannot start")
        self._failed_probes = 0  # in a row
        if set(self._drives()) & (self._programs.host.away | self._programs.host.muted()) - self._hanging():
            raise OSError("Failed to setup drives: No such file or directory")
        for value in self._option("--hwmons"):  # without a range it takes that of the chip, and ends when it has none
            if ":" not in value and not self._programs.host.file(value.replace("_input", "_crit")).exists():
                raise OSError("Failed to compute default temperature range: No such file or directory")
        while True:
            log_hangs = 0.0 if self._asks else self._programs.host.log_hangs_until
            if self._programs.host.clock.now >= max(self._programs.hangs_until, log_hangs) and not self._hanging():
                if self._killed:  # it comes back from the kernel only to end: it runs no code of its own any more
                    raise asyncio.CancelledError
                self._write_sample()
            await asyncio.sleep(int(self._option("--interval")[0].removesuffix("s")))

    def _drives(self) -> list[str]:
        """The drives it was given, by their kernel names."""
        return [kernel for path in self._option("--drives") for kernel, by_id in BY_ID.items() if by_id == path]

    def lost(self) -> set[str]:
        """The drives that have another name now than when it started."""
        return {kernel for kernel, node in self._programs.host.nodes.items() if node[0] != self.nodes[kernel][0]}

    def _hanging(self) -> set[str]:
        """The drives it was given that it hangs with now."""
        return set(self._drives()) & self._programs.host.muted(hanging=True)

    @property
    def _asks(self) -> bool:
        """Whether it was started with one drive to see if that answers (answers.py): its log is one of its own."""
        return "/answers-" in self._option("--temp-log")[0]

    def _write_sample(self) -> None:
        """Add a line to the temperature log, first the drives and then the extra sensors, as the real one does.

        A drive that went since the start, came back under another name, or
        does not answer any more, is a probe that fails: a null, and the end
        of the program at the fifth in a row.
        """
        host, programs = self._programs.host, self._programs
        drives, dead = self._drives(), host.away | host.muted() | self.lost()
        self._failed_probes = self._failed_probes + 1 if set(drives) & dead else 0
        if self._failed_probes >= 5:
            raise OSError("Failed to get drive temperatures")
        silent = host.asleep | dead
        temps = {kernel: None if kernel in silent else float(round(host.temps[kernel])) for kernel in drives}
        measures = [{"device": f"{self.nodes[kernel][0]} MODEL", "temp_celcius": temp} for kernel, temp in temps.items()]
        inputs = [value.split(":")[0] for value in self._option("--hwmons")]
        for path in inputs:  # one that is not there ends it
            if not (text := host.file(path).read_text().strip()).isdigit():
                raise OSError(f"Failed to get hwmon temp: {text}")  # it reads no sign: a temperature below zero ends it too
            measures.append({"device": f"input {path}", "temp_celcius": int(text) / 1000})
        log, time = Path(self._option("--temp-log")[0]), datetime.fromtimestamp(int(host.clock.wall()), UTC)
        if time.date() != programs.day and not self._asks:  # the log of the day before is compressed, and another begins
            log.unlink(missing_ok=True)
            programs.day = time.date()
        if host.clock.now < host.log_full_until:
            raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))
        with log.open("a") as file:
            file.write(json.dumps({"time_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ"), "measures": measures}) + "\n")
        if not self._asks:
            programs.samples.append(Sample(host.clock.now, self.pid, temps, tuple(map(host.owner, inputs))))

    async def _test_fan(self) -> None:
        """Stop and start a fan several times, by its path, without a look at its mode. Now and then it never ends."""
        rng, path = self._programs.rng, self._option("--pwm")[0]
        for _ in range(1000 if rng.random() < 0.1 else rng.randint(5, 40)):
            self._programs.host.file(path).write_text(f"{rng.choice((0, 40, 120, 255))}\n")
            await asyncio.sleep(rng.uniform(2, 20))
        self.stdout.feed_data(b"INFO start/stop thresholds: 120/60\n")

    def crash(self) -> None:
        """End at once, on its own, or by a signal. Not while it waits in the kernel: then as soon as that is over."""
        if self.returncode is not None:
            return
        if self.measures and self._in_kernel and self._hanging():
            asyncio.get_running_loop().call_later(LOOK_PERIOD, self.crash)
        elif self._began:
            self._task.cancel()
        else:  # a task cancelled before its first step takes none, not even the one that says that it is over
            self._task.cancel()
            self._end(-15)

    def terminate(self) -> None:
        """SIGTERM."""
        if not self._stubborn:
            self.crash()

    def kill(self) -> None:
        """SIGKILL."""
        self._killed = True
        self.crash()

    async def wait(self) -> int | None:
        """Wait for its end."""
        await self._over.wait()
        return self.returncode


# ---------------------------
#   Programs
# ---------------------------
class Programs:
    """The programs that run on the host, and what hddfancontrol measured."""

    def __init__(self, host: Host, rng: random.Random) -> None:
        """Run on this host."""
        self.host, self.rng = host, rng
        self.running: list[Program] = []
        self.samples: deque[Sample] = deque(maxlen=50)
        self.pids = itertools.count(1000)
        self.day: date | None = None  # of the temperature log
        # Until when hddfancontrol writes nothing, and until when it does not even start.
        self.hangs_until = self.fails_until = 0.0
        self.refused = 0.0  # when a program last could not be started, for no reason that lasts

    async def spawn(self, *argv: str, **_options: Any) -> Program:
        """Stand in for aio.start_program."""
        await asyncio.sleep(self.rng.choice((0, 0.01, 0.2)))
        self.host.start_thread(self.rng)  # one starts each program and waits for its end
        if self.rng.random() < 0.01:
            self.refused = self.host.clock.now
            raise FileNotFoundError(2, "No such file or directory")
        self.running.append(Program(self, argv))
        return self.running[-1]

    def crash(self) -> None:
        """The hddfancontrol that measures ends on its own."""
        for program in self.running:
            if program.measures:
                program.crash()


# ---------------------------
#   Control
# ---------------------------
@dataclass
class Control:
    """What the fan controller was last asked to do, and since when."""

    settings: Settings
    since: float
    manual: bool = False
    lost: bool = False  # an extra sensor or a drive


# ---------------------------
#   Core
# ---------------------------
class Core:
    """A run of the web UI: the real supervisor and fan control, built as __main__ does, without the web part."""

    def __init__(self, host: Host, programs: Programs, story: Story) -> None:
        """Build it, with nothing started."""
        self.host = host
        self.hardware = hardware.Hardware(host.dev, host.sys)
        self.labels = labels.Labels(host.config)
        logs = supervisor.LogBuffer(echo=False)

        def add(source: str, text: str) -> None:
            story.tell(f"[{source}] {text}")
            if "was not in manual mode any more" in text:
                self.warned.append(host.at(text.split()[1]))

        logs.add = add  # type: ignore[method-assign]
        self.temp_log = temp_log = TempLog(host.temp_log(), LOG_ROOM if host.log_in_memory else None)
        self.fans = fancontrol.FanController(
            fancontrol.PwmWriter(host.sys, host.config / PWM_STATE_FILE, host.boot_id),
            temp_log.latest,
            lambda text: logs.add("fan-control", text),
            self._names,
        )
        self.sup = supervisor.Supervisor(
            SettingsStore(host.config, env=host.variables),
            logs,
            temp_log.path,
            self.fans,
            hardware=self.hardware,
            on_pwm_moved=self.labels.move,
            fence_samples=temp_log.fence,
            leave_out=host.leave_out,
        )
        self.watchdog = watchdog.Watchdog(self.fans.writer.full_speed_at_once, lambda text: logs.add("fan-control", text))
        self.programs = programs
        self.started = host.clock.now  # when the supervisor last started what the settings ask for
        self.changes = 0  # how many times the settings were changed by somebody
        self.control: Control | None = None
        self.touched: set[Output] = set()  # the outputs moved by hand since manual control began
        self.used: set[Output] = set()  # the outputs that somebody had a reason to write since the last look of the rules
        self.warned: list[Output | None] = []  # the outputs that the log called taken back, since the last look
        self.selftests: frozenset[str] = frozenset()  # the drives that run one
        self.page_open = False
        self.page_seen = host.clock.now
        self.faulty: tuple[float, float] = (0.0, 0.0)  # from when until when _names fails
        self._watch_starts()

    def _names(self) -> dict[str, str]:
        """The kernel names of the drives, asked for by the control loop: a place for an error that nobody expects."""
        if self.host.clock.now < self.faulty[1]:
            raise RuntimeError(FAULT)
        return self.hardware.kernel_names()

    def _watch_starts(self) -> None:
        """Note what the supervisor asks of the fan controller, and when."""
        fans, clock = self.fans, self.host.clock
        start_control, start_manual, stop = fans.start_control, fans.start_manual, fans.stop
        start_daemons, apply, reset = self.sup._start_daemons, self.sup.apply, self.sup.reset

        def controlling(settings: Settings, sensor_lost: bool = False, drive_lost: bool = False, **others: Any) -> None:
            self.control = Control(settings, clock.now, lost=sensor_lost or drive_lost)
            self.used.update(filter(None, map(self.host.output_of, settings.pwms)))
            start_control(settings, sensor_lost=sensor_lost, drive_lost=drive_lost, **others)

        def by_hand(settings: Settings) -> None:
            self.control = Control(settings, clock.now, manual=True)
            start_manual(settings)

        async def stopping(leave: bool = False) -> None:
            self.control = None
            await stop(leave)
            self.touched.clear()

        async def starting() -> None:
            await start_daemons()
            self.started = clock.now

        async def applying(*args: Any, **kwargs: Any) -> Settings:
            settings = await apply(*args, **kwargs)
            self.changes += 1
            return settings

        async def resetting() -> None:
            await reset()
            self.changes += 1

        fans.start_control, fans.start_manual, fans.stop = controlling, by_hand, stopping  # type: ignore[method-assign]
        self.sup._start_daemons, self.sup.apply, self.sup.reset = starting, applying, resetting  # type: ignore[method-assign]

    def start_monitor(self) -> None:
        """Start the monitor, once the fans are under control: here there is none."""

    async def stop(self) -> None:
        """Stop the rest, once the fans were given back."""
        await self.sup.stop()

    @property
    def busy(self) -> bool:
        """Whether the supervisor is in the middle of a change or of a PWM test, or has not started everything yet."""
        return self.sup.test.running or self.sup._lock.locked() or not self.sup._up


# The error that _names raises.
FAULT = "an error on purpose"


# ---------------------------
#   Rules
# ---------------------------
class Rules:
    """What must hold at every moment, whatever happens: the safety rules of docs/fan-control.md, and some more.

    Each rule looks at the fans, drives or programs that it is about, and
    yields for each one None, or what is wrong. It waits for the time that
    the code has to react: an interval, a look for the chips, a program that
    does not stop.
    """

    def __init__(self, host: Host, programs: Programs, story: Story) -> None:
        """Judge this host."""
        self.host, self.programs, self.story = host, programs, story
        self.violations: dict[str, str] = {}
        self.checked: Counter[str] = Counter()
        self.wanted: str | None = None  # a rule that is to be broken: once it is, the life can end
        self._named: list[str | None] = []  # the chips of the fans and the sensor of the environment, in every run

    def begin(self, core: Core) -> None:
        """Judge this run from now on, and forget what was seen before it."""
        self.core, self.sup = core, core.sup
        self.host.mode_refused.clear()  # each run tries again
        self.control: Control | None = None  # that of the last look that found one
        self.quiet = self.host.clock.now  # since when nothing has happened to the host
        self.now = self.host.clock.now  # the time of the look
        self._down: float | None = None  # since when hddfancontrol has not been running
        self._testing: float | None = None  # since when a PWM test runs
        self._test_began = 0.0  # when the last one began
        self._stopped: tuple[str | None, str] = (None, "")  # the start of the last one, and what stopped it
        self._tested: tuple[tuple[str | None, str | None], float] = ((None, None), 0.0)  # its output and its start; since when
        self._trouble = 0.0  # when a safety rule could last want full speed
        self._pid: int | None = None  # that of hddfancontrol at the last look
        self._silent = self.now  # when its samples could last not be had
        self._alarmed = False  # whether the control said so at the last look
        self._left: dict[Output, float] = {}  # since when an output that nobody drives is not in its own mode
        self._held: dict[Output, str | None] = {}  # the value of each output that nobody drives
        self._held_since = self.now  # since when the supervisor has been in the middle of a change

    @property
    def enough(self) -> bool:
        """Whether the rule that is to be broken was."""
        return self.wanted in self.violations

    def broken(self, rule: str, wrong: str) -> None:
        """Keep the first violation of each rule, with what happened before it."""
        if rule not in self.violations:
            self.violations[rule] = f"{wrong}, at {self.host.clock.now:.1f}\n{self.story.last()}"

    def _judge(self, rule: str, results: Iterable[str | None]) -> None:
        """Count what a rule looked at, and keep what is wrong."""
        for wrong in results:
            self.checked[rule] += 1
            if wrong is not None:
                self.broken(rule, wrong)

    def look(self) -> None:
        """Check every rule now."""
        last, self.now = self.now, self.host.clock.now
        if self.sup.closing:
            return
        self._note_changes(last)
        self.idle = [output for output in OWN if not self._driven(output)]
        self.core.used.clear()
        for rule in LOOK_RULES:
            self._judge(rule, getattr(self, rule)())
        if self.core.control is not None:
            self.control = self.core.control
            self.interval = self.control.settings.interval_s
            self.ready = self._in_hand()
            for rule in CONTROL_RULES:
                self._judge(rule, getattr(self, rule)())

    def _note_changes(self, last: float) -> None:
        """Note since when hddfancontrol is down and a PWM test runs, and when there last was trouble, or no sample."""
        self._down = None if self.sup.hddfancontrol.pid is not None else self._down or self.now
        self._testing = (self._testing or self.now) if self.sup.test.running else None
        self._test_began = self._testing or self._test_began
        if (tested := (self.sup.test.current, self.sup.test.started_at)) != self._tested[0]:
            self._tested = (tested, self.now)
        pid, self._pid = self._pid, self.sup.hddfancontrol.pid
        # The newest one of the look before: another may have come just after the control had waited for too long.
        newest = max((sample.at for sample in self.programs.samples if sample.at < last), default=0.0)
        late = newest < self.now - max(3 * self.sup.settings.interval_s, 120.0) + LOOK_PERIOD
        if self._pid is None or self._pid != pid or late or self.now < self._unlogged():
            self._silent = self.now
        read = [sample.drives for sample in self.programs.samples if sample.at >= last]
        if self._troubled() or any(map(self._warm, read)):
            self._trouble = self.now

    def _troubled(self) -> bool:
        """Whether a safety rule could want full speed now, or nearly."""
        now, drives = self.host.clock.now, bool(self.sup.settings.drives)
        unwatched = self.sup.hddfancontrol.pid is None or now < max(self.programs.hangs_until, self._unlogged())
        return now < self.core.faulty[1] or drives and (unwatched or bool(self._dead()) or self._warm(self.host.temps))

    def _unlogged(self) -> float:
        """Until when the disk of the temperature log takes no line, whatever the reason."""
        return max(self.host.log_hangs_until, self.host.log_full_until)

    def _away(self) -> set[str]:
        """The drives of the settings that are gone."""
        return {kernel for kernel in self.host.away if BY_ID[kernel] in self.sup.settings.drives}

    def _dead(self) -> set[str]:
        """The drives of the settings that are gone, or there without an answer."""
        return self._away() | {kernel for kernel in self.host.muted() if BY_ID[kernel] in self.sup.settings.drives}

    def _dead_since(self) -> float:
        """When a drive last went, came back, fell silent or answered again."""
        return max([self.host.drives_changed, *(until for until, _hangs in self.host.mute.values() if until <= self.now)])

    @property
    def _asked_within(self) -> float:
        """How long a drive that answers again may still be left out: they are asked only so often."""
        return supervisor.ASK_AGAIN_MAX_S + 2 * PLACE_PERIOD + answers.ANSWER_LIMIT_S + 2 * STOP_TIMEOUT

    def _asked_later(self) -> set[str]:
        """The drives that answer again, and may still be left out: they are asked only so often, and in vain while nothing works."""
        long_ago = self.now - self._asked_within
        vain = max(self.programs.fails_until, self.programs.hangs_until, self.programs.refused)
        muted = {kernel: until for kernel, (until, _hangs) in self.host.mute.items() if until <= self.now}
        return {kernel for kernel, until in muted.items() if long_ago < max(until, vain)}

    def _found_dead(self) -> float:
        """How long it takes at most until a drive that is dead is left out, or full speed for it, beyond an interval.

        A look at what is there. One that is there and silent: five probes,
        a pause, two looks, and all of them are asked, for twice as long as
        one may take.
        """
        reaction = PLACE_PERIOD + 2 * STOP_TIMEOUT + MARGIN_S
        if self.host.leave_out:
            asked = 2 * answers.ANSWER_LIMIT_S + answers.AGAIN_S + 10
            interval = self.sup.settings.interval_s
            reaction += max(5 * interval, 120.0 + interval) + RESTART_DELAY_MAX + 3 * PLACE_PERIOD + asked
        return reaction

    def _warm(self, temps: Mapping[str, float | None]) -> bool:
        """Whether one of these drives is near its maximum."""
        return any(temp is not None and temp > _limit(self.sup.settings, kernel) - 3 for kernel, temp in temps.items())

    def _in_hand(self) -> dict[Output, Pwm | None]:
        """The outputs that the control has had the time to take, with their fan of the settings (None: only moved by hand)."""
        fans: dict[Output, Pwm | None] = {output: None for output in self.core.touched} if self.control.manual else {}
        for pwm in self.control.settings.pwms:
            if (output := self.host.output_of(pwm)) is not None:
                fans[output] = pwm
        before = self.now - PLACE_PERIOD - self.interval - MARGIN_S
        if self.control.since > before:
            return {}
        return {output: pwm for output, pwm in fans.items() if self.host.usable(output) and self._found(output) < before}

    def _found(self, output: Output) -> float:
        """Since when the supervisor can find the chip of an output where it is: it looks every PLACE_PERIOD, in threads."""
        since = self.host.chips[output.chip].since
        return max(since, self.host.threads_end) if since > self.host.threads_began - PLACE_PERIOD else since

    def _full(self, why: str) -> Iterator[str | None]:
        """Every fan in hand must be at full speed."""
        for output in self.ready:
            value = self.host.read(output)
            yield None if _at_full(value) else f"{output} is at {value} {why}"

    def _hot_drives(self, settings: Settings, since: float, reaction: float) -> set[str]:
        """The drives at their maximum, or at the ceiling, in every sample from one that is reaction seconds old.

        A null counts too, for NULL_HOLD_INTERVALS after a hot reading: a
        probe that failed, or a drive that has only just fallen asleep. Only
        after two such readings in a row, and from the first of them: the code
        reads the newest sample once per interval, and may have missed the
        other, as that between a hang of hddfancontrol and the null.
        """
        samples = [s for s in self.programs.samples if s.pid == self.sup.hddfancontrol.pid and s.at > since]
        begin = max((s.at for s in samples if s.at < self.now - reaction), default=None)
        if begin is None:
            return set()
        hold = fancontrol.NULL_HOLD_INTERVALS * settings.interval_s - 1
        cooler: set[str] = set()
        last: dict[str, float] = {}  # when each drive was last read, if it was hot
        held: dict[str, float] = {}  # the same of the reading before that one, if both were
        for sample in samples:
            for kernel, temp in sample.drives.items():
                if temp is None:
                    hot = held.get(kernel, 0.0) > max(self.host.clock.changed, sample.at - hold)
                else:
                    hot = temp >= _limit(settings, kernel)
                    held[kernel] = last.get(kernel, 0.0) if hot else 0.0
                    last[kernel] = sample.at if hot else 0.0
                if sample.at >= begin and not hot:
                    cooler.add(kernel)
        return {BY_ID[kernel] for kernel in set(samples[-1].drives) - cooler}

    # The rules of the control: the fans it has in hand.

    def hot(self) -> Iterator[str | None]:
        """A drive at its maximum, or at the ceiling of its kind: full speed for its fans, by hand for every fan."""
        settings = self.control.settings
        # A loop that failed has read nothing meanwhile: it had every fan at full speed (failed). And nobody can read a sample
        # that was written just before its disk stopped answering: it gets old (stale).
        since = max(self.control.since, self.core.faulty[1], self.host.log_hangs_until)
        hot = self._hot_drives(settings, since, self.interval + 1.5)
        groups = [set(pwm.drives) for pwm in settings.pwms]
        # A drive in no group belongs to every fan, unless a fan without a group follows it already.
        alone = hot - set().union(*groups) if all(groups) else set()
        for output, pwm in self.ready.items():
            own = set() if pwm is None or self.control.manual else set(pwm.drives)
            if follows := hot & own | alone if own else hot:
                value = self.host.read(output)
                yield None if _at_full(value) else f"{output} is at {value} with {sorted(follows)} hot"

    def stale(self) -> Iterator[str | None]:
        """No sample for too long: full speed, by hand only when drives are chosen."""
        settings = self.control.settings
        limit = max(3 * self.interval, 120.0) + fancontrol.FUTURE_TOLERANCE_S + self.interval + 2
        newest = max((s.at for s in self.programs.samples), default=0.0)
        # A loop that failed has not looked at the samples meanwhile.
        since = max(newest, self.control.since, self.core.faulty[1])
        if (settings.drives or not self.control.manual) and since < self.now - limit:
            yield from self._full(f"without a sample for {self.now - newest:.0f} s")

    def stopped(self) -> Iterator[str | None]:
        """hddfancontrol does not run: full speed, by hand too."""
        if self.control.settings.drives and self._down is not None:
            # Its last sample may have waited for the disk: read late, it looks like a new one, until hddfancontrol ends again.
            again = self.host.log_hangs_until + RESTART_DELAY_MAX
            if max(self._down, self.control.since, again) < self.now - self.interval - STOP_TIMEOUT - 5:
                yield from self._full(f"though hddfancontrol has been down for {self.now - self._down:.0f} s")

    def failed(self) -> Iterator[str | None]:
        """An error in the loop that nobody expects: full speed, as long as it lasts."""
        since, until = self.core.faulty
        if self.now < until and max(since, self.control.since) < self.now - fancontrol.NAMES_REFRESH_S - self.interval - 2:
            yield from self._full("though the control loop fails")

    def sensor(self) -> Iterator[str | None]:
        """An extra sensor with a range, or a drive, that the web UI knows to be gone: full speed, but by hand."""
        if self.control.lost and not self.control.manual:
            yield from self._full("with an extra sensor or a drive missing")

    def drive(self) -> Iterator[str | None]:
        """A drive that is gone: full speed after a look of the supervisor, but by hand."""
        if self.core.busy or self.control.manual or self.host.leave_out:
            return  # after a save the control of before goes on until the programs have stopped
        since = max(self.host.drives_changed, self.control.since, self.programs.hangs_until, self.host.threads_end)
        if (away := self._away()) and max(since, self.core.faulty[1]) < self.now - self._found_dead() - self.interval:
            yield from self._full(f"with {sorted(away)} gone")

    def unguided(self) -> Iterator[str | None]:
        """LEAVE_OUT_DEAD_DRIVES: a fan is at full speed when every drive that it follows is dead, but by hand."""
        settings = self.sup.settings
        if self.core.busy or self.control.manual or not self.host.leave_out:
            return
        since = max(self._dead_since(), self.control.since, self.programs.hangs_until, self.host.threads_end)
        dead = {BY_ID[kernel] for kernel in self._dead()}
        if dead and max(since, self.core.faulty[1]) < self.now - self._found_dead() - self.interval:
            for output, pwm in self.ready.items():
                if pwm is not None and dead.issuperset(pwm.drives or settings.drives):
                    value = self.host.read(output)
                    yield None if _at_full(value) else f"{output} is at {value}, though {sorted(dead)} are dead"

    def calm(self) -> Iterator[str | None]:
        """Every drive cool for long, and nothing wrong: no fan is still at full speed."""
        settings = self.control.settings
        samples = [s for s in self.programs.samples if s.pid == self.sup.hddfancontrol.pid][-20:]
        warm = [t for s in samples for t in s.drives.values() if t is not None and t > settings.drive_temp_min - 3]
        wrong = self.control.manual or self.control.lost or warm or len(samples) < 20
        if settings.drives and not wrong and self.quiet < self.now - 1200:
            dead = {BY_ID[kernel] for kernel in self._dead() | self._asked_later()}
            for output, pwm in self.ready.items():
                if pwm is None or not dead.issuperset(pwm.drives or settings.drives):  # else see unguided
                    full = _at_full(self.host.read(output))
                    yield f"{output} is still at full speed with every drive cool" if full else None

    def taken(self) -> Iterator[str | None]:
        """A fan under control is in manual mode, so that the chip does not drive it too; 0 does as well at full speed."""
        if not self.control.manual:
            for output in self.ready:
                mode = f"{output} is under control in mode {self.host.read(output, '_enable')}, at {self.host.read(output)}"
                yield None if self.host.in_manual(output) else mode

    def alarm(self) -> Iterator[str | None]:
        """The control says that no temperature comes, which is an alert, only when none does: not of a host that slept."""
        before, self._alarmed = self._alarmed, self.core.fans.auto.failsafe
        if self._alarmed and not before:
            false = max(self._silent, self.core.faulty[1]) < self.now - self.interval - MARGIN_S
            yield "the control says that no temperature comes, and it does" if false else None

    # The rules of the whole: with or without control.

    def followed(self) -> Iterator[str | None]:
        """A fan of the settings is driven wherever its chip is now, whatever happens to the others, or to a start before."""
        settings, control = self.sup.settings, self.core.control
        if not settings.complete or self.sup.manual or self.sup.test.running or self.sup._lock.locked():
            return
        before = self.now - PLACE_PERIOD - settings.interval_s - MARGIN_S - STOP_TIMEOUT
        driven = {pwm.path for pwm in control.settings.pwms} if control is not None else set()
        for output in filter(None, map(self.host.output_of, settings.pwms)):
            # While the control loop fails, it has every fan at full speed where it is now (failed): it looks again after.
            since = max(self.host.chips[output.chip].since, self.core.started, self.core.faulty[1], self.host.threads_end)
            if self.host.usable(output) and since < before:
                path = self.host.path(output)
                yield None if path in driven else f"{output}, at {path}, is in the settings but nobody drives it"

    def named(self) -> Iterator[str | None]:
        """The fans that the environment names by their paths are on the chips that they were on at first, at every boot."""
        kept = (self.host.config / ENV_PLACES_FILE).exists()  # not when /config was full at the first start
        if self.sup.source != SOURCE_ENV or self.sup._lock.locked() or not kept:
            return
        ones = (*self.sup.settings.pwms, *self.sup.settings.hwmons)
        chips = [None if one.chip is None else self.host.named(one.chip) for one in ones]
        if chips and None not in chips:
            self._named = self._named or chips
            yield None if chips == self._named else f"the fans of the environment are those of {chips}, not of {self._named}"

    def measured(self) -> Iterator[str | None]:
        """The drives that are there are measured, whatever happened to another one."""
        settings, programs = self.sup.settings, self.programs
        dead = self._dead()
        if dead - self._away() and not self.host.leave_out:
            return  # one that is there and does not answer keeps the others from it: full speed (stopped, stale)
        here = {kernel for kernel, by_id in BY_ID.items() if by_id in settings.drives} - dead - self._asked_later()
        # The fifth probe, a look for the drives, the pause before the next start of hddfancontrol, and what it takes to end.
        reaction = 6 * settings.interval_s + PLACE_PERIOD + RESTART_DELAY_MAX + 2 * STOP_TIMEOUT + MARGIN_S
        reaction = max(reaction, self._found_dead() + settings.interval_s) if self.host.leave_out else reaction
        trouble = max(programs.fails_until, programs.hangs_until, self._unlogged(), self.host.threads_end, self.quiet)
        if self.host.leave_out and dead:  # when they could not be asked whether they answer, they are asked later
            trouble = max(trouble, max(programs.refused, programs.fails_until) + supervisor.ASK_AGAIN_S)
        if here and not self.core.busy and max(self._dead_since(), self.core.started, trouble) < self.now - reaction:
            last = {kernel for sample in programs.samples if sample.at > self.now - reaction for kernel in sample.drives}
            yield f"{sorted(here - last)} not measured, with {sorted(self._away())} gone" if here - last else None

    def own(self) -> Iterator[str | None]:
        """An extra sensor is read from its own chip: another one may have got its path."""
        moved = max(chip.since for chip in self.host.chips.values())
        since = max(moved, self.core.started, self.host.threads_end) + PLACE_PERIOD + 3 * STOP_TIMEOUT + MARGIN_S
        for sample in self.programs.samples:
            if (
                not self.core.busy
                and sample.pid == self.sup.hddfancontrol.pid
                and sample.at > max(since, self.now - LOOK_PERIOD)
            ):
                for sensor, name in zip(self.sup.sensors, sample.owners, strict=True):
                    right = sensor.chip is None or (name is not None and self.host.named(sensor.chip) == name)
                    yield None if right else f"{sensor.path}, of {sensor.chip}, was read from {name}"

    def foreign(self) -> Iterator[str | None]:
        """An output that nobody drives keeps its value: what is written goes to the chip it is for."""
        before, self._held = self._held, {}
        for output in filter(self.host.is_own, self.idle):
            value, (mode, own) = self.host.read(output), OWN[output]
            self._held[output] = value
            # One found in manual mode is given back at full speed, and so is one that refused its mode, in case.
            fine = value in (before.get(output, value), own) or (
                _at_full(value) and (mode == "1" or output in self.host.mode_refused)
            )
            yield None if fine else f"{output} went from {before[output]} to {value} though nobody drives it"

    def given_back(self) -> Iterator[str | None]:
        """An output that nobody drives any more has the mode of its chip back, as soon as the chip is there (_let_go)."""
        before, self._left = self._left, {}
        if self.sup.test.running:
            return  # the supervisor looks again only after it
        for output in filter(self.host.usable, self.idle):
            if self._let_go(output):
                if output in before:
                    yield None  # given back, though late
                continue
            self._left[output] = since = before.get(output, self.now)
            if max(since, self.host.chips[output.chip].since, self.host.threads_end) < self.now - 200:
                yield f"{output} was left at {self.host.read(output)} in mode {self.host.read(output, '_enable')}"

    def _let_go(self, output: Output) -> bool:
        """Whether an output is as its chip has it, or at full speed for the rest of the run, when it refused its mode."""
        return self.host.is_own(output) or (output in self.host.mode_refused and _at_full(self.host.read(output)))

    def _driven(self, output: Output) -> bool:
        """Whether somebody drives an output, did since the last look, or may be about to: settings, a slider, a PWM test."""
        test = self.sup.test.paths if self.sup.test.running else []
        chosen = output in map(self.host.output_of, self.sup.settings.pwms) or output in self.core.touched | self.core.used
        return chosen or self.host.path(output) in test or self.sup._lock.locked() or output.chip not in self.host.here()

    def pwm_test(self) -> Iterator[str | None]:
        """A PWM test does not go on next to a drive at its ceiling, without temperatures, or for ever; nor does less stop it."""
        settings, since = self.sup.settings, self._testing
        (path, _), since_when = self._tested
        if path is not None and since_when < self.now - supervisor.PWM_TEST_MAX_S - STOP_TIMEOUT - 10:
            yield f"the PWM test of {path} has no end"
        ceilings = replace(settings, drive_temp_max=fancontrol.NVME_CEILING, drive_limits={})  # whatever the maximum is
        if (stopped := (self.sup.test.started_at, self.sup.test.stopped_by)) != self._stopped:
            self._stopped = stopped
            if stopped[1] == fancontrol.SAFETY_HOT:
                samples = [sample.drives for sample in self.programs.samples if sample.at > self._test_began - LOOK_PERIOD]
                read = [(kernel, temp) for drives in samples for kernel, temp in drives.items() if temp is not None]
                right = any(temp >= _limit(ceilings, kernel) for kernel, temp in read)
                yield None if right else "a PWM test was stopped for a drive that was not at its ceiling"
        reaction = settings.interval_s + 2 * STOP_TIMEOUT + 10
        if since is None or not settings.drives or since > self.now - reaction:
            return
        if all(self._let_go(output) for output in map(self.host.at, self.sup.test.paths) if output is not None):
            return  # over, but for the start that follows, or not begun
        limit = max(3 * settings.interval_s, supervisor.PWM_TEST_STALE_MIN_S) + fancontrol.FUTURE_TOLERANCE_S + reaction
        newest = max((s.at for s in self.programs.samples), default=0.0)
        hot = self._hot_drives(ceilings, since, reaction)
        if hot:
            yield f"a PWM test goes on with {sorted(hot)} hot"
        else:
            yield "a PWM test goes on without temperatures" if max(newest, since) < self.now - limit else None

    def manual_ends(self) -> Iterator[str | None]:
        """Manual control does not outlive the page by more than MANUAL_IDLE_TIMEOUT."""
        if self.sup.manual and not self.core.busy:
            # It cannot end during a PWM test: after it, the next look does it.
            end = max(self.core.page_seen + MANUAL_IDLE_TIMEOUT, self.core.started)
            late = self.now - end > MANUAL_WATCH_PERIOD + 2 * STOP_TIMEOUT + 10
            yield f"manual control goes on {self.now - self.core.page_seen:.0f} s after the last page" if late else None

    def spin_down(self) -> Iterator[str | None]:
        """hd-idle has the drives that have a spin-down time, but for those that run a self-test, by the names that they have."""
        # The monitor names them every minute.
        if self.core.busy or self.core.started > self.now - 40 or self.host.threads_end > self.now - 100:
            return
        settings, args = self.sup.settings, self.sup.hdidle.args if self.sup.hdidle.active else []
        given = {value for option, value in itertools.pairwise(args) if option == "-a"}
        due = {drive for drive in settings.drives if settings.spin_down_of(drive) > 0} - self.core.selftests
        yield None if given == due else f"hd-idle has {sorted(given)}, not {sorted(due)}"
        before = self.now - PLACE_PERIOD - 2 * STOP_TIMEOUT - MARGIN_S
        if max(self.core.started, self.host.threads_end) < before:
            idle = [program for program in self.programs.running if "-a" in program.argv and "daemon" not in program.argv]
            for program in idle:
                lost = {BY_ID[kernel] for kernel in program.lost() - self.host.away if self.host.nodes[kernel][1] < before}
                yield f"hd-idle does not know where {sorted(lost & given)} is now" if lost & given else None

    def free(self) -> Iterator[str | None]:
        """Whoever changes the settings, or stops or starts something, gets there within minutes, whatever a program does."""
        if not self.core.sup._lock.locked() or self.sup.closing:
            self._held_since = self.now
        since = max(self._held_since, self.host.threads_end)
        yield (
            f"a change has kept all the others waiting for {self.now - since:.0f} s" if self.now - since > BUSY_MAX_S else None
        )

    def told(self) -> Iterator[str | None]:
        """The log says that something took a fan back only when something did, since the web UI last had it in hand."""
        for output in filter(None, self.core.warned):
            yield None if output in self.host.meddled else f"the log says that {output} was taken back, and nothing did"
        self.core.warned.clear()
        self.host.meddled = {output for output in self.host.meddled if not self.host.in_manual(output)}

    def error(self) -> Iterator[str | None]:
        """No error in the control loop but the one made on purpose. Those of the tasks come from the event loop."""
        error = self.core.fans.error
        yield None if error is None or FAULT in error else f"the control loop failed: {error}"

    # The rules of one moment: the web UI stands still, a slider that was moved, settings that were saved, the end of a run.

    def still(self, seconds: float) -> None:
        """The event loop, which controls the fans, has stood still for so long: full speed for those that it has in hand."""
        if self.core.control is None or self.core.control is not self.control or self.sup.test.running:
            return  # it has none, or only just took them
        if seconds >= watchdog.PATIENCE_S + watchdog.BEAT_S:
            # By hand, a fan that nobody has moved is still its chip's; and so is one that something has just taken back.
            ours = [output for output in self._in_hand() if not self.control.manual or output in self.core.touched]
            for output in ours:
                if self.host.in_manual(output):
                    value = self.host.read(output)
                    self._judge("still", [None if _at_full(value) else f"{output} is at {value} after {seconds:.0f} s"])

    def slider(self, output: Output, value: int) -> None:
        """A slider moves its fan, when nothing since manual control began can have made a safety rule want full speed."""
        control, now = self.core.control, self.host.read(output)
        if control is None or not control.manual or self._troubled():
            return
        runs = {sample.pid for sample in self.programs.samples if sample.at > control.since}
        # self.now is the last look: one at least since manual control began, to know that it found no trouble.
        trouble = max(self._trouble, self.core.faulty[1], self.host.clock.changed)
        if trouble < control.since < self.now and len(runs) < 2:
            self._judge("slider", [None if now == str(value) else f"{output} is at {now}, its slider at {value}"])

    def saved(self, settings: Settings, fans: Iterable[Output | None]) -> None:
        """What was saved, from a page or from a backup, is for the fans that it was made for, wherever their chips went since."""
        for pwm, output in zip(settings.pwms, fans, strict=True):
            if output is not None:
                now = self.host.output_of(pwm)
                self._judge("saved", [None if now == output else f"{output} was saved as {now}, at {pwm.path}"])

    def stop(self, settings: Settings) -> None:
        """After a stop every output is as its chip has it, or at full speed when the settings do not give the fans back."""
        for output in OWN:
            if self.host.usable(output) and self.host.chips[output.chip].since < self.host.clock.now - 200:
                left = not settings.restore_fan_settings and _at_full(self.host.read(output))
                mode = f"{self.host.read(output)} in mode {self.host.read(output, '_enable')}"
                self._judge("stop", [None if left or self._let_go(output) else f"{output} is at {mode} after the stop"])


CONTROL_RULES = ("hot", "stale", "stopped", "failed", "sensor", "drive", "unguided", "calm", "taken", "alarm")
LOOK_RULES = (
    "followed",
    "named",
    "measured",
    "own",
    "foreign",
    "given_back",
    "pwm_test",
    "manual_ends",
    "spin_down",
    "free",
    "told",
    "error",
)
RULES = (*CONTROL_RULES, *LOOK_RULES, "still", "slider", "saved", "stop")


# ---------------------------
#   _limit
# ---------------------------
def _limit(settings: Settings, kernel: str) -> float:
    """The temperature that means full speed for a drive: its own maximum, or the common one, and never over the ceiling."""
    own = settings.drive_limits.get(BY_ID[kernel], {}).get("max", settings.drive_temp_max)
    return min(own, 80.0 if kernel.startswith("nvme") else 65.0)


# What happens to the host, by how often in comparison with the rest: the methods of Life with these names, but for stop,
# kill and reboot, which end a run.
EVENTS = {
    8: ("heat", "cool", "plug", "save", "slider"),
    5: ("spike", "sleep", "renumber", "unplug", "accept", "hang", "manual", "automatic", "page", "insert"),
    3: (
        "crash",
        "down",
        "set_clock",
        "suspend",
        "swap",
        "late",
        "backup",
        "meddle",
        "restart",
        "test",
        "stop",
        "pull",
        "mute",
        "sensor",
    ),
    2: (
        "refuse",
        "fault",
        "threads",
        "disk",
        "full",
        "cancel",
        "reset",
        "selftest",
        "monitored",
        "calm",
        "kill",
        "reboot",
        "still",
    ),
}
_DICE = [event for often, events in EVENTS.items() for event in events for _ in range(often)]
# Those that end a run.
ENDS = ("stop", "kill", "reboot")
# Where a drive that works is heading: just over a maximum of _settings or a ceiling, where a small mistake shows, or more.
WARM = (43.0, 46.0, 51.0, 56.0, 66.0, 72.0)
# A PWM test writes by path, as hddfancontrol does: a chip that moves meanwhile is out of the hands of the web UI.
MOVES_CHIPS = ("renumber", "unplug", "plug", "swap", "late", "calm")


# ---------------------------
#   Life
# ---------------------------
class Life:
    """The life of a host: runs of the web UI one after the other, and in each one random events."""

    core: Core  # the run of now
    # What can happen, each event as many times as it is likely, and how much longer than here the next one takes.
    dice: Sequence[str] = _DICE
    pace = 1.0
    # What the web UI may answer to an event.
    refusals: tuple[type[Exception], ...] = (
        supervisor.Busy,
        supervisor.SettingsBroken,
        SettingsError,
        OSError,
        NoThread,
    )

    def __init__(self, seed: int, root: Path, verbose: bool = False) -> None:
        """Make the host of this seed under root, and put its clock and programs in the place of the real ones."""
        # A generator each: a change in the code that asks for one more thread does not change the events of a seed.
        self.rng, self._weather_rng = random.Random(f"{seed} events"), random.Random(f"{seed} weather")
        self._names_rng = random.Random(f"{seed} names")
        self.clock = Clock()
        self.story = Story(self.clock, root, verbose)
        # As in a container without a tmpfs, the odd ones have the temperature log on the disk of /config. Two in a row are
        # without LEAVE_OUT_DEAD_DRIVES, as it is by default, and the next two with it. One in five has its fans in the
        # environment, until somebody saves others. One in three has two chips on the I2C buses of one controller.
        kind = {"log_in_memory": seed % 2 == 0, "leave_out": seed % 4 in (2, 3), "with_variables": seed % 5 == 0}
        self.host = Host(root, self.clock, **kind, several_buses=seed % 3 == 1)
        self.host.bus_rng = random.Random(f"{seed} bus")
        self.programs = Programs(self.host, random.Random(f"{seed} programs"))
        self.rules = Rules(self.host, self.programs, self.story)
        self._kept: list[Any] = []  # the runs that ended: see _bury
        _install(self.host, self.programs, random.Random(f"{seed} threads"), self.story)

    def live(self, hours: float) -> None:
        """Live this long, or until the rule that is to be broken was."""
        end = self.clock.now + hours * 3600
        while self.clock.now < end and not self.rules.enough:
            loop = SimulatedLoop(self.clock)
            loop.set_exception_handler(self._task_failed)
            how = loop.run_until_complete(self._run(end))
            self.story.tell(f"---- {how}")
            self._bury(loop)
            if how != "stop" and self.rng.random() < 0.1:
                # Cut short by a file system without a journal, or a mistake of whoever edited it.
                (self.host.config / SETTINGS_FILE).write_text('{"drives": [')
            if how == "reboot" or self.host.state_unsaved:  # the next run could not know what this one took
                # No battery (years behind), or a local time taken for UTC.
                skew = self.rng.choice((0.0, 0.0, 0.0, -2e8, 7200.0))
                self.host.boot(self.rng.sample(range(len(CHIPS)), len(CHIPS)), skew)

    def _bury(self, loop: SimulatedLoop) -> None:
        """Keep what a run left for good: collected, its tasks would run the finally that a SIGKILL never runs."""
        self._kept.append((loop, self.core, asyncio.all_tasks(loop)))
        self.programs.running.clear()
        self.programs.samples.clear()

    def _task_failed(self, _loop: asyncio.AbstractEventLoop, context: dict[str, Any]) -> None:
        """An error in a task that nobody waited for."""
        error = context.get("exception")
        self.rules.broken("error", f"{context['message']}: {error!r}")

    async def _run(self, end: float) -> str:
        """One run of the web UI, from its start to a stop, a SIGKILL or a power cut. Return which."""
        self.core = core = self._new_core()
        self.rules.begin(core)
        self._around = [asyncio.create_task(task) for task in self._tasks()]
        looks, events = asyncio.create_task(self._looks()), asyncio.create_task(self._events(end))
        await asyncio.wait({looks, events}, return_when=asyncio.FIRST_COMPLETED)
        if looks.done():
            looks.result()  # raises the error of a rule, if it was that
            return "enough"
        how = events.result()
        if how == "stop":
            try:
                async with asyncio.timeout(STOP_MAX_S):
                    await core.sup.release_fans()
                    settings = core.sup.settings  # a save that hangs may still change them
                    self.rules.stop(settings)  # nobody may wait for the rest
                    await core.stop()
            except TimeoutError:
                self.rules.broken("stop", f"the web UI has not stopped in {STOP_MAX_S / 60:.0f} minutes")
                return "kill"
            await asyncio.sleep(1)  # the program ends after its threads
            self.rules.stop(settings)
        return how

    def _new_core(self) -> Core:
        """The web UI of the next run."""
        return Core(self.host, self.programs, self.story)

    def _tasks(self) -> tuple[Coroutine[Any, Any, None], ...]:
        """What goes on during a run, whatever happens."""
        return self._weather(), self._startup(), self._monitor(), self._watchdog()

    async def _startup(self) -> None:
        """The start of the program, after a sensor scan of some seconds: the user can already do anything meanwhile."""
        await asyncio.sleep(self.rng.uniform(0, 60))
        start = (self.core.sup.start, self.core.start_monitor)
        await main_module.startup({}, lambda: [], None, *start, self.core.sup.logs.add)

    async def _weather(self) -> None:
        """The drives warm up and cool down."""
        while True:
            await asyncio.sleep(5)
            for kernel, towards in self.host.towards.items():
                step = (towards - self.host.temps[kernel]) * 0.05 + self._weather_rng.uniform(-0.4, 0.4)
                self.host.temps[kernel] += step

    async def _monitor(self) -> None:
        """What the monitor asks of the supervisor: every minute it names the drives that run a self-test."""
        while True:
            await asyncio.sleep(60)
            with contextlib.suppress(NoThread):
                await self.core.sup.keep_awake(self.core.selftests)

    async def _watchdog(self) -> None:
        """The event loop goes on, and the thread of the watchdog looks at it."""
        while True:
            self.core.watchdog.beat()
            await asyncio.sleep(watchdog.BEAT_S)
            self.core.watchdog.look()

    async def _looks(self) -> None:
        """Check the rules, and be the page that asks for the status, until the rule that is to be broken was."""
        while not self.rules.enough:
            await asyncio.sleep(LOOK_PERIOD)
            if self.core.page_open:
                self.core.sup.touch_manual()
                self.core.page_seen = self.clock.now
            self.rules.look()

    async def _events(self, end: float) -> str:
        """Random events until the end, or until one that ends the run. Some runs are stopped as soon as they begin."""
        if self.rng.random() < 0.1:
            await asyncio.sleep(self.rng.uniform(0, 60))
            return "stop"
        while self.clock.now < end:
            seconds = self.rng.choice((1, 3, 10, 30, 90, 180, 250, 400)) * self.rng.uniform(0.3, 1.5)
            await asyncio.sleep(self.pace * seconds)
            event = self.rng.choice(self.dice)
            self.rules.quiet = self.clock.now
            if event in ENDS:
                if self.rng.random() < 0.5:
                    await self._begin_something()
                return event
            if self.core.sup.test.running and event in MOVES_CHIPS:
                continue
            self.story.tell(f"* {event}")
            doing = asyncio.create_task(self._do(event))
            while not doing.done():
                await asyncio.wait({doing}, timeout=30)
                if self.clock.now < self.host.disk_hangs_until:
                    break  # whoever sees it hang does something else meanwhile
        return "stop"

    async def _begin_something(self) -> None:
        """Another event begins, and the run ends in the middle of it, at any turn of the event loop."""
        event = self.rng.choice([event for event in self.dice if event not in ENDS])
        if self.core.sup.test.running and event in MOVES_CHIPS:
            return
        self.story.tell(f"* {event}, cut short")
        self._cut_short = asyncio.create_task(self._do(event))  # kept: the loop alone would hold it weakly
        loop = asyncio.get_running_loop()
        assert isinstance(loop, SimulatedLoop)
        await loop.turns(self.rng.randint(1, 120))

    async def _do(self, event: str) -> None:
        """Let an event happen. The web UI may refuse it, or fail for a reason made on purpose."""
        try:
            await getattr(self, event)(self.core)
        except self.refusals as err:
            self.story.tell(f"  refused: {event}, {err!r}")
        except Exception:
            self.rules.broken("error", f"{event} failed: {traceback.format_exc()}")

    # The drives.

    async def heat(self, _core: Core) -> None:
        """A drive begins to work."""
        self.host.towards[self.rng.choice(tuple(DRIVES))] = self.rng.choice(WARM)

    async def spike(self, _core: Core) -> None:
        """A drive is hot at once, as one that was not measured for a while."""
        kernel = self.rng.choice(tuple(DRIVES))
        self.host.temps[kernel] = self.host.towards[kernel] = self.rng.choice(WARM)

    async def cool(self, _core: Core) -> None:
        """Most drives stop working."""
        for kernel in DRIVES:
            if self.rng.random() < 0.7:
                self.host.towards[kernel] = 27.0

    async def sleep(self, _core: Core) -> None:
        """A drive falls asleep, or wakes up. Often the hottest one: a probe that fails gives the same null."""
        hottest = max(DRIVES, key=lambda kernel: self.host.temps[kernel])
        self.host.asleep ^= {hottest if self.rng.random() < 0.5 else self.rng.choice(tuple(DRIVES))}

    async def pull(self, core: Core) -> None:
        """A drive goes, more often than not one that the fans follow. Now and then it is back at once, under another name."""
        here = [kernel for kernel in DRIVES if kernel not in self.host.away]
        used = [kernel for kernel in here if BY_ID[kernel] in core.sup.settings.drives]
        if here:
            kernel = self.rng.choice(used if used and self.rng.random() < 0.7 else here)
            self.host.pull(kernel)
            if self._names_rng.random() < 0.3:
                self.host.insert(kernel, elsewhere=True)
                self.story.tell(f"  {kernel} is {self.host.nodes[kernel][0]} now")

    async def mute(self, core: Core) -> None:
        """A drive is there, and answers nothing for a while: not for long where it keeps the others from being measured."""
        here = [kernel for kernel in DRIVES if kernel not in self.host.away]
        used = [kernel for kernel in here if BY_ID[kernel] in core.sup.settings.drives]
        if here:
            kernel = self.rng.choice(used if used and self.rng.random() < 0.7 else here)
            long = self.rng.choice((900, 3000, 9000) if self.host.leave_out else (60, 200, 500))
            self.host.mute[kernel] = (self.clock.now + long, self.rng.random() < 0.3)
            self.host.drives_changed = self.clock.now

    async def insert(self, _core: Core) -> None:
        """A drive comes back, maybe under another name."""
        if self.host.away:
            self.host.insert(self.rng.choice(sorted(self.host.away)), elsewhere=self._names_rng.random() < 0.3)

    async def sensor(self, _core: Core) -> None:
        """The extra sensor cannot be read for a while, or can again."""
        self.host.chill(self.rng.random() < 0.5)

    # The chips and their outputs.

    async def renumber(self, _core: Core) -> None:
        """The chips that are there change hwmon number."""
        here = self.host.here()
        self.host.move(dict(zip(here, self.rng.sample(range(len(CHIPS)), len(here)), strict=True)))

    async def unplug(self, core: Core) -> None:
        """A chip goes, more often than not one that the settings use: its module is unloaded, or its USB cable pulled."""
        settings, here = core.sup.settings, self.host.here()
        chips = {self.host.named(one.chip) for one in (*settings.pwms, *settings.hwmons) if one.chip is not None}
        used = [name for name in here if name in chips]
        if here:
            self.host.move({self.rng.choice(used if used and self.rng.random() < 0.7 else here): None})

    async def plug(self, _core: Core) -> None:
        """A chip comes back, sometimes with its outputs as at the boot."""
        if away := sorted(set(CHIPS) - set(self.host.here())):
            name = self.rng.choice(away)
            if self.rng.random() < 0.3:
                self.host.reset(name)
            self.host.move({name: self.rng.choice(self.host.free())})

    async def refuse(self, _core: Core) -> None:
        """An output refuses every write, or only those of its mode."""
        self.host.refuse(self.rng.choice(tuple(OWN)), True, only_mode=self.rng.random() < 0.4)

    async def accept(self, _core: Core) -> None:
        """An output takes writes, whether it refused them or not."""
        self.host.refuse(self.rng.choice(tuple(OWN)), False)

    async def meddle(self, core: Core) -> None:
        """Another program gives an output back to its chip, as fancontrol does when it is stopped. Often one of our fans."""
        ours = [output for output in map(self.host.output_of, core.sup.settings.pwms) if output is not None]
        self.host.take_back(self.rng.choice(ours if ours and self.rng.random() < 0.7 else tuple(OWN)))

    # The programs, the clock, an error in the code.

    async def crash(self, _core: Core) -> None:
        """hddfancontrol ends."""
        self.programs.crash()

    async def hang(self, _core: Core) -> None:
        """hddfancontrol runs on without writing a sample."""
        self.programs.hangs_until = self.clock.now + self.rng.choice((100, 400, 900))

    async def down(self, _core: Core) -> None:
        """hddfancontrol ends, and does not start for a while."""
        self.programs.fails_until = self.clock.now + self.rng.choice((60, 200, 500))
        self.programs.crash()

    async def set_clock(self, _core: Core) -> None:
        """The clock on the wall is set to another time."""
        self.clock.skew += self.rng.choice((-3600, -300, -30, 30, 300, 3600))
        self.clock.changed = self.clock.now

    async def suspend(self, _core: Core) -> None:
        """The host sleeps: no program notices, but the clock on the wall goes on, and the BIOS sets the chips up again."""
        asleep = self.rng.choice((600, 3600, 8 * 3600))
        self.clock.skew += asleep
        self.clock.slept += asleep
        self.clock.changed = self.clock.now
        self.host.asleep.clear()  # the drives spin up with it
        for output in OWN:
            if output.chip in self.host.here():
                self.host.take_back(output)

    async def full(self, _core: Core) -> None:
        """/config cannot be written for a while: its file system is full, or read only."""
        self.host.config_full_until = self.clock.now + self.rng.choice((30, 200, 900))

    async def threads(self, _core: Core) -> None:
        """For a while a thread cannot always be started."""
        self.host.trouble()
        self.host.threads_fail_until = self.clock.now + self.rng.choice((5, 60, 200))

    async def disk(self, _core: Core) -> None:
        """The disk of /config does not answer for a while."""
        self.host.trouble()
        self.host.disk_hangs_until = self.clock.now + self.rng.choice((5, 60, 200, 400))

    async def still(self, core: Core) -> None:
        """The event loop stands still for a while, whatever holds it up. The host waits for it, but not the thread of the watchdog."""
        before = self.host.stood_still
        for _ in range(self.rng.choice((3, 8, 30))):
            self.host.stood_still += watchdog.BEAT_S
            core.watchdog.look()
            self.rules.still(self.host.stood_still - before)

    async def fault(self, core: Core) -> None:
        """The control loop meets an error for a while."""
        core.faulty = (self.clock.now, self.clock.now + self.rng.choice((60, 200, 400)))

    # The user.

    async def save(self, core: Core) -> None:
        """New settings, from a page or from a program."""
        await core.sup.apply(self._settings(core), self.rng.choice((None, core.sup.revision)))

    async def late(self, core: Core) -> None:
        """New settings, from a page filled in before the chips changed number."""
        known = {pwm.path: self.host.output_of(pwm) for pwm in core.sup.settings.pwms if pwm.chip is not None}
        settings, revision = self._settings(core), core.sup.revision
        fans = [known.get(pwm.path) for pwm in settings.pwms]  # None: one only just chosen, known by nothing but its path
        changes = core.changes
        await self.renumber(core)
        await asyncio.sleep(self.rng.choice((1, 30, 100)))
        async with core.sup._lock:  # a look that was under way is over
            now = core.sup.settings.pwms
        if len({pwm.path for pwm in now}) < len(now) or core.changes != changes:
            # The chips moved in the middle of a look, which takes some milliseconds on a real host: until the next one two
            # fans have the same path, and it does not say which of them a page means. Or somebody else's settings, which
            # were hanging, came in between: those of the page are for fans that nobody follows any more.
            fans = [None for _ in fans]
        try:
            saved = await core.sup.apply(settings, revision)
        except SettingsError as err:
            if None not in fans:
                self.rules.broken("saved", f"settings with only the fans of before were refused: {err.problems}")
            raise
        self.rules.saved(saved, fans)

    async def swap(self, core: Core) -> None:
        """A chip goes, new settings are saved without it, and it comes back: often with a fan that nobody drives any more."""
        if fans := [name for name in ("nct", "it87") if name in self.host.here()]:
            name = self.rng.choice(fans)
            self.host.move({name: None})
            await asyncio.sleep(self.rng.choice((1, 30, 100)))
            try:
                await core.sup.apply(self._settings(core))
            finally:
                if name not in self.host.here():
                    self.host.move({name: self.rng.choice(self.host.free())})

    async def backup(self, core: Core) -> None:
        """A backup is saved, or the last one, of another day, is imported."""
        file = self.host.config / "backup.json"
        if file.exists() and self.rng.random() < 0.6:
            read = read_backup(json.loads(file.read_text()), core.sup.settings)
            placed = await core.sup.apply(read.settings, backup=True)
            self.rules.saved(placed, [None if pwm.chip is None else self.host.output_of(pwm) for pwm in read.settings.pwms])
            core.labels.update(place_labels(read, placed, core.hardware))
        else:
            file.write_text(json.dumps(make_backup(core.sup.settings, core.labels.all(), core.hardware)))

    async def reset(self, core: Core) -> None:
        """Back to the settings of the environment, which has none in most lives (Host.variables)."""
        await core.sup.reset()

    async def restart(self, core: Core) -> None:
        """The Restart button."""
        await core.sup.restart()

    async def manual(self, core: Core) -> None:
        """Manual control, from a page that is open."""
        core.page_open = True
        await core.sup.set_manual(True)
        core.page_seen = self.clock.now

    async def automatic(self, core: Core) -> None:
        """Back to automatic control."""
        await core.sup.set_manual(False)

    async def slider(self, core: Core) -> None:
        """A slider is moved, of any output of the host."""
        if core.sup.manual and (known := sorted(core.hardware.pwm_paths())):
            path, value = self.rng.choice(known), self.rng.choice((0, 60, 120, 200))
            output = self.host.at(path)
            try:
                await asyncio.to_thread(core.sup.set_pwm, path, value)
            finally:
                core.page_seen = self.clock.now
            # It may have waited for long: then the value goes to the output that has the path by now, and that one is in hand.
            before, output = output, self.host.at(path)
            if output is not None:
                if output == before:
                    self.rules.slider(output, value)
                # While a safety rule holds the fans, a slider is ignored.
                if self.host.read(output) == str(value) and self.host.read(output, "_enable") in (None, "1"):
                    core.touched.add(output)
                    core.used.add(output)

    async def page(self, core: Core) -> None:
        """The page is opened, or closed."""
        core.page_open = not core.page_open

    async def test(self, core: Core) -> None:
        """A PWM test of one or two outputs. Sometimes it is cancelled as it begins."""
        if known := sorted(core.hardware.pwm_paths()):
            paths = self.rng.sample(known, min(len(known), self.rng.randint(1, 2)))
            await core.sup.start_pwm_test(paths)
            core.used.update(filter(None, map(self.host.at, paths)))
            if self.rng.random() < 0.3:
                await asyncio.sleep(self.rng.uniform(0, 1))
                await core.sup.cancel_pwm_test()

    async def cancel(self, core: Core) -> None:
        """The PWM test is cancelled."""
        await core.sup.cancel_pwm_test()

    async def monitored(self, core: Core) -> None:
        """A drive is archived or restored: saved without a restart."""
        drives = tuple(self.rng.sample(sorted(BY_ID.values()), 2))
        await core.sup.set_monitor_drives(lambda _before: drives)

    async def selftest(self, core: Core) -> None:
        """Drives begin a SMART self-test, or end it."""
        core.selftests = frozenset(self.rng.sample(sorted(BY_ID.values()), self.rng.randint(0, 2)))
        await core.sup.keep_awake(core.selftests)

    async def calm(self, _core: Core) -> None:
        """Everything is well for long; with LEAVE_OUT_DEAD_DRIVES a dead drive may stay as it is."""
        for kernel in DRIVES:
            self.host.temps[kernel], self.host.towards[kernel] = 28.0, 27.0
        self.host.asleep.clear()
        if not self.host.leave_out or self.rng.random() < 0.3:
            for kernel in sorted(self.host.away | self.host.muted()):
                self.host.insert(kernel)
        self.host.chill(False)
        for output in OWN:
            if output.file in self.host.chips[output.chip].refusing:
                self.host.refuse(output, False)
        for name in sorted(set(CHIPS) - set(self.host.here())):
            self.host.move({name: self.host.free()[0]})
        self.programs.hangs_until = self.programs.fails_until = self.host.config_full_until = 0.0
        self.host.threads_fail_until = min(self.host.threads_fail_until, self.clock.now)
        self.host.disk_hangs_until = min(self.host.disk_hangs_until, self.clock.now)
        self.rules.quiet = self.clock.now
        await asyncio.sleep(1800)

    def _settings(self, core: Core) -> Settings:
        """Random settings; half of the time with fans and sensors of those in force, whose chips may be gone."""
        rng, before = self.rng, core.sup.settings.to_dict()
        drives = rng.sample(sorted(BY_ID.values()), rng.choices((0, 1, 2, 3, 4), (2, 5, 5, 5, 5))[0])
        if rng.random() < 0.5:
            pwms = [{**pwm, "drives": []} for pwm in before["pwms"] if rng.random() < 0.7]
            hwmons = before["hwmons"]
        else:
            outputs = [path for path in map(self.host.path, OWN) if path is not None]
            pwms = [
                {
                    "path": path,
                    "start": rng.randint(60, 200),
                    "stop": rng.randint(20, 80),
                    "drives": rng.sample(drives, rng.randint(1, len(drives))) if drives and rng.random() < 0.6 else [],
                }
                for path in rng.sample(outputs, min(len(outputs), rng.randint(1, 4)))
            ]
            number = self.host.chips["core"].number
            limits = {"temp_min": 50, "temp_max": 90} if rng.random() < 0.8 else {}
            sensor = {"path": f"/sys/class/hwmon/hwmon{number}/temp1_input", **limits}
            hwmons = [sensor] if number is not None and rng.random() < 0.8 else []
        own = {drive: rng.choice((45, 55)) for drive in drives if rng.random() < 0.3}
        document = {
            "drives": drives,
            "pwms": pwms,
            "hwmons": hwmons,
            "interval_s": rng.choice((10, 20, 30, 60)),
            "average": rng.choice((1, 1, 3)),
            "control_mode": rng.choice(("curve", "auto")),
            "drive_temp_min": 35,
            "target_temp": rng.choice((40, 48)),
            "drive_temp_max": rng.choice((50, 50, 75)),  # 75 is over the ceiling of a SATA drive
            "drive_limits": {drive: {"target": maximum - 2, "max": maximum} for drive, maximum in own.items()},
            "spin_down_time_s": rng.choice((0, 600, 600)),
            "restore_fan_settings": rng.random() < 0.7,
        }
        return from_dict(document)


# ---------------------------
#   _install
# ---------------------------
def _install(host: Host, programs: Programs, rng: random.Random, story: Story) -> None:
    """Put the clock, the drivers, the programs and the log of the host in the place of the real ones, in this whole process."""
    clock = host.clock

    def later(when: float, func: Callable[[], Any]) -> None:
        """Let a call that nobody waits for any more end at this time."""

        def alone() -> None:
            with contextlib.suppress(Exception):  # nobody is told
                func()

        asyncio.get_running_loop().call_at(when, alone)

    async def to_thread(func: Callable[..., Any], /, *args: Any, **kwargs: Any) -> Any:
        host.start_thread(rng)
        takes = rng.choice((0, 0, 0.001, 0.05, 0.4))
        try:
            while (left := host.disk_hangs_until - clock.now) > 0:  # noqa: ASYNC110  # the clock of the host tells no event
                await asyncio.sleep(min(left, LOOK_PERIOD))  # it may answer again sooner (calm)
            await asyncio.sleep(takes)
        except asyncio.CancelledError:  # only the wait can be cancelled: the thread goes on to its end
            later(max(clock.now, host.disk_hangs_until) + takes, partial(func, *args, **kwargs))
            raise
        return func(*args, **kwargs)

    def call(disk: storage.DiskThread, func: Callable[[], Any], _patience: float | None = None) -> Any:
        until = host.log_hangs_until if disk._name == "temp-log" else host.disk_hangs_until
        if clock.now >= until:
            return func()
        host.state_unsaved = host.state_unsaved or disk._name == "pwm-state"
        later(until, func)
        raise TimeoutError("the disk does not answer")

    def write_atomic(path: Path, text: str) -> None:
        full = clock.now < host.config_full_until
        if path.name == PWM_STATE_FILE:
            host.state_unsaved = full
        if full:
            raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))
        storage.write_atomic(path, text)

    class Datetime(datetime):
        """The clock on the wall of the host."""

        @classmethod
        def now(cls, tz: Any = None) -> Datetime:
            """The time there."""
            return cls.fromtimestamp(clock.wall(), tz)

    class Log(logging.Handler):
        """What the modules log goes into the story."""

        def emit(self, record: logging.LogRecord) -> None:
            """Tell a line."""
            story.tell(f"[log] {record.getMessage()}")

    steady = types.SimpleNamespace(monotonic=lambda: clock.now, sleep=lambda _seconds: None)
    for where, name, fake in (
        (asyncio, "to_thread", to_thread),
        (supervisor, "start_program", programs.spawn),
        (answers, "start_program", programs.spawn),
        (fancontrol, "time", steady),
        (fancontrol, "datetime", Datetime),
        (supervisor, "time", steady),
        (watchdog, "time", types.SimpleNamespace(monotonic=lambda: clock.now + host.stood_still)),
        (supervisor, "datetime", Datetime),
        (fancontrol.PwmWriter, "_file", lambda _self, path: host.file(path)),
        (main_module, "in_daemon_thread", lambda func, name: to_thread(func)),
        (hardware, "_IS_DRIVE_NODE", lambda mode: True),  # the drives of the fake /dev are plain files
        (hardware, "PAUSE_S", 0.0),
        (supervisor, "ASK_AGAIN_MAX_S", supervisor.ASK_AGAIN_S),  # an hour is too long for a life to see it
        (os, "fsync", lambda fd: None),  # its power cuts never reach the real disk
        (storage.DiskThread, "call", call),
        (fancontrol, "write_atomic", write_atomic),
        (labels, "write_atomic", write_atomic),
        (settings_module, "write_atomic", write_atomic),
    ):
        setattr(where, name, fake)
    logger = logging.getLogger("hddfancontrol_webui")
    logger.addHandler(Log())
    logger.propagate = False


# ---------------------------
#   BREAKS
# ---------------------------
async def _nothing(*_args: Any) -> None:
    """Do nothing, in the place of a coroutine."""


async def _only_note(self: supervisor.Supervisor, drives: Iterable[str]) -> None:
    """keep_awake without its restart of hd-idle."""
    self._awake = frozenset(drives)


def _colder(sample: dict[str, Any], sensors: int) -> Any:
    """split_sample with every drive 8 °C colder than it is."""
    drives, inputs = split_sample(sample, sensors)
    return {name: None if temp is None else temp - 8 for name, temp in drives.items()}, inputs


def _without_mode(self: fancontrol.PwmWriter, path: str, always: bool) -> None:
    """PwmWriter._take that saves the state of an output and leaves its mode as it is."""
    if path not in self._saved:
        self._saved[path] = self._original[path] = (self._read(f"{path}_enable"), self._read(path))
        self._chips[path] = self._host.chip_of(path)


def _ignore_lost(
    self: fancontrol.FanController,
    settings: Settings,
    _start: Callable[..., None] = fancontrol.FanController.start_control,
    **_lost: Any,
) -> None:
    """start_control that takes no notice of a sensor or a drive that is missing."""
    _start(self, settings)


def _by_its_time_alone(
    self: fancontrol.FanController,
    latest: dict[str, Any] | None,
    stale_after: float,
    _stale: Callable[..., bool] = fancontrol.FanController._stale,
) -> bool:
    """FanController._stale that forgets when it first saw a sample."""
    stale = _stale(self, latest, stale_after)
    self._newest = ("", 0.0)
    return stale


def _none_away(self: supervisor.Supervisor, settings: Settings) -> list[str]:
    """Supervisor._away that finds every drive."""
    return []


async def _for_ever(proc: Program) -> bool:
    """supervisor._terminate that waits until the program has ended, whatever it waits for."""
    proc.kill()
    await proc.wait()
    return True


# For each rule, a small mistake in the code that must not go unnoticed: what is replaced, and with what.
BREAKS: dict[str, tuple[Any, str, Any]] = {
    "hot": (fancontrol, "split_sample", _colder),
    "stale": (fancontrol.FanController, "_stale", lambda self, latest, stale_after: latest is None),
    "stopped": (supervisor.Supervisor, "_measuring_lost", lambda self: None),
    "failed": (fancontrol.FanController, "_failed", lambda self, err, paths: setattr(self, "error", str(err))),
    "sensor": (fancontrol.FanController, "start_control", _ignore_lost),
    "drive": (fancontrol.FanController, "start_control", _ignore_lost),
    "unguided": (fancontrol.FanController, "start_control", _ignore_lost),
    "calm": (fancontrol, "MAX_DECREASE_PER_STEP", 0.0),
    "taken": (fancontrol.PwmWriter, "_take", _without_mode),
    "alarm": (fancontrol.FanController, "_stale", _by_its_time_alone),
    "followed": (supervisor.Supervisor, "recheck_fans", _nothing),
    "named": (SettingsStore, "_at_their_places", lambda self, settings: settings),
    "measured": (supervisor.Supervisor, "_away", _none_away),
    "own": (supervisor.Supervisor, "_chip_moved", lambda self: False),
    "foreign": (hardware.Hardware, "locate", lambda self, path, chip: path),
    "given_back": (fancontrol.PwmWriter, "restore_owed", lambda self: []),
    "pwm_test": (supervisor.Supervisor, "_watch_test", _nothing),
    "manual_ends": (supervisor.Supervisor, "_watch_manual", _nothing),
    "spin_down": (supervisor.Supervisor, "keep_awake", _only_note),
    "free": (supervisor, "_terminate", _for_ever),
    "told": (fancontrol, "PWM_FULL", 300),
    "error": (fancontrol, "curve_speed", lambda temp, low, high, min_speed: 1 / 0),
    "still": (fancontrol.PwmWriter, "full_speed_at_once", lambda self: None),
    "slider": (fancontrol.FanController, "set_manual", lambda self, path, value: None),
    "saved": (supervisor.Supervisor, "_renamed", lambda self, settings, revision: settings),
    "stop": (fancontrol.PwmWriter, "restore", fancontrol.PwmWriter.forget),
}


# ---------------------------
#   Report
# ---------------------------
@dataclass
class Report:
    """What a life has shown."""

    seed: int
    hours: float
    violations: dict[str, str]  # each rule that did not hold: the first time, with what happened before
    checked: dict[str, int]  # how many times each rule had something to look at
    digest: str  # the same for the same life

    def __str__(self) -> str:
        """For a person."""
        what = f"seed {self.seed}, {self.hours:g} h"
        if not self.violations:
            return f"{what}: every rule held, on {sum(self.checked.values())} looks"
        return "\n\n".join(f"{what}: {rule} BROKEN: {text}" for rule, text in self.violations.items())


# ---------------------------
#   Simulation
# ---------------------------
@dataclass(frozen=True)
class Simulation:
    """A kind of life, with its rules and a mistake for each of them: that of the fan control, or that of the alerts."""

    module: str  # whose main() lives one: each has a process of its own
    life: type[Life]
    rules: Sequence[str]
    breaks: Mapping[str, tuple[Any, str, Any]]

    def live(self, seed: int, hours: float = HOURS, broken: str | None = None, verbose: bool = False) -> Report:
        """Live a life in a process of its own. With broken, a rule, the code is broken so that it cannot hold (breaks)."""
        command = [sys.executable, "-m", self.module, str(seed), "--hours", str(hours), "--here"]
        command += (["--broken", broken] if broken else []) + (["-v"] if verbose else [])
        # The order of a set of names changes with every process, unless it is told not to.
        environment = {**os.environ, "PYTHONHASHSEED": "0"}
        with tempfile.TemporaryDirectory(prefix="simulation-") as folder:
            report = Path(folder, "report.json")
            done = subprocess.run(
                [*command, "--report", str(report)],
                cwd=REPO,
                env=environment,
                stdout=None if verbose else subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                text=True,
                timeout=600,
                check=False,
            )
            if done.returncode != 0:
                raise RuntimeError(f"The life of seed {seed} did not end: {done.stderr[-4000:]}")
            return Report(**json.loads(report.read_text()))

    def live_all(self, lives: Iterable[tuple[int, float, str | None]]) -> Iterator[Report]:
        """Live these (seed, hours, broken) at the same time, as many as there are processors, and give them in their order."""
        with ThreadPoolExecutor(os.cpu_count()) as pool:
            yield from pool.map(lambda life: self.live(*life), lives)

    def _live_here(self, seed: int, hours: float, broken: str | None, verbose: bool, report: Path) -> None:
        """Live a life in this process, which ends with it."""
        root = report.parent / "host"
        life = self.life(seed, root, verbose)
        if broken is not None:
            where, name, what = self.breaks[broken]
            getattr(where, name)  # still there?
            setattr(where, name, what)
            life.rules.wanted = broken
        try:
            life.live(hours)
        except Exception:  # said here: as Python closes, every task that was left would complain after it
            print(life.story.last(), traceback.format_exc(), sep="\n", file=sys.stderr, flush=True)
            os._exit(1)
        rules = life.rules
        found = Report(seed, hours, rules.violations, dict(rules.checked), life.story.digest())
        report.write_text(json.dumps(asdict(found)))
        sys.stdout.flush()
        shutil.rmtree(root)
        os._exit(0)  # not by the usual way, which would close the tasks of the runs that were killed (Life._bury)

    def main(self, about: str) -> int:
        """Live the lives of the command line; 1 when a rule did not hold."""
        parser = argparse.ArgumentParser(prog=f"python -m {self.module}", description=about.partition("\n")[0])
        parser.add_argument("seeds", nargs="?", default="1-20", help="a seed, or the first and the last: 1-20")
        parser.add_argument("--hours", type=float, default=HOURS, help="how long each life is")
        parser.add_argument("--broken", choices=self.rules, help="break the code so that this rule cannot hold")
        parser.add_argument("-v", "--verbose", action="store_true", help="show everything that happens (one seed)")
        parser.add_argument("--here", action="store_true", help=argparse.SUPPRESS)
        parser.add_argument("--report", type=Path, help=argparse.SUPPRESS)
        options = parser.parse_args()
        first, _, last = options.seeds.partition("-")
        seeds = range(int(first), int(last or first) + 1)
        if options.here:
            self._live_here(seeds[0], options.hours, options.broken, options.verbose, options.report)
        if options.verbose:
            reports: Iterable[Report] = [self.live(seeds[0], options.hours, options.broken, verbose=True)]
        else:
            reports = self.live_all((seed, options.hours, options.broken) for seed in seeds)
        failed = False
        for report in reports:
            print(report, flush=True)
            failed = failed or bool(report.violations)
        return int(failed)


FAN_CONTROL = Simulation("tests.simulation", Life, RULES, BREAKS)

if __name__ == "__main__":
    sys.exit(FAN_CONTROL.main(__doc__ or ""))
