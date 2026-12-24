"""Find the kernel modules the sensor chips need, and load the missing ones.

sensors-detect --auto ends with a "Chip drivers" section of modprobe lines.
The upstream script ran each line with sh. Here only the module names are
taken from it, a module that is already loaded is left alone, and modprobe
runs without a shell for the others.

The same output names the chips of the board, also those that no driver of
this kernel reads (without_driver): their fans are nowhere in /sys, and the
Fans tab says why.

On a Gigabyte motherboard sensors-detect can block the second fan chip until
the power is cut, so the kernel driver of those chips looks for them first,
and sensors-detect runs only when it finds none (_found_by_it87).

On some systems, TrueNAS SCALE first of all, modprobe from inside the
container often fails: the module must then be loaded on the host, there with
an Init/Shutdown Script. The result of every module is kept, and the web UI
shows a warning with those steps for each module that is still missing.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import re
from collections.abc import Callable, Iterable
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .const import MODPROBE_BIN, SENSORS_DETECT_BIN
from .hardware import Hardware

_MODULE = re.compile(r"modprobe\s+([A-Za-z0-9_-]+)\s*")  # with fullmatch: the whole line
# The chips, with fullmatch on each stripped line of sensors-detect 3.6.2. The probe of the Super I/O chips
# comes first: the family that answers, then a chip that is not in its table, maybe with a likely address.
_FAMILY = re.compile(r"Trying family `([^']+)'\.\.\.\s+Yes")
_UNKNOWN = re.compile(r"Found unknown (?:non-standard )?chip with ID 0x([0-9a-f]+)")
_GUESS = re.compile(r"\(logical device [0-9A-F]+ has address 0x([0-9a-f]+), could be sensors\)")
# Then the summary: each driver with its chips, those of the ISA bus with their address.
_DRIVER = re.compile(r"Driver `([^']+)'.*:")
_ISA = re.compile(r"(?:\* )?ISA bus, address 0x([0-9a-f]+)")
_CHIP = re.compile(r"(?:\* )?Chip `(.+)' \(confidence: \d+\)")
# What a chip is, after its name: "ITE IT8686E Super IO Sensors", "Nuvoton NCT6681D/NCT6682D eSIO".
_KIND = re.compile(r" (?:Super IO|eSIO)\b.*\Z")
# The device of a Super I/O chip: the driver and the address, in decimal ("it87.2624", "nct6775.656").
_DEVICE = re.compile(r"[A-Za-z][\w-]*\.(\d+)")

# The driver sensors-detect gives to a chip it knows none for. Its table does not change with the kernel.
NO_DRIVER = "to-be-written"
FAMILY_ITE = "ITE"
# The hwmon name of an ITE chip is "it" and its ID ("it8688" for 0x8688). Of those sensors-detect does not know,
# only the IT87952E has another. The it87 driver from outside the kernel adds the model of the motherboard
# ("it8689_90080909"): see _ite_chips.
_ITE_NAMES = {0x8695: "it87952"}
# ITE chips without sensors: the IT8883 is a bridge between two buses, on some boards at the second Super I/O address.
_ITE_WITHOUT_SENSORS = frozenset({0x8883})

# The maker of the motherboards whose second Super I/O chip sensors-detect can block (docs/decisions.md).
GIGABYTE = "Gigabyte Technology Co., Ltd."
# Those chips by hwmon name: the ones the driver it87 marks with FEAT_NOCONF, always the second of such a motherboard.
SECOND_CHIPS = frozenset({"it8790", "it8792", "it87952"})
MODULE_IT87 = "it87"
# In the error of modprobe when a driver has looked and found no chip it knows.
NO_DEVICE = "No such device"

STATUS_ALREADY_LOADED = "already_loaded"
STATUS_LOADED = "loaded"
STATUS_FAILED = "failed"
# sensors-detect --auto takes about a minute; modprobe a moment.
RUN_TIMEOUT = 300.0

Log = Callable[[str], None]


# ---------------------------
#   ModuleResult
# ---------------------------
@dataclass
class ModuleResult:
    """What happened to one module."""

    module: str
    status: str
    error: str = ""


# ---------------------------
#   DetectedChip
# ---------------------------
@dataclass(frozen=True)
class DetectedChip:
    """A chip that sensors-detect found at an ISA address, or one that is not in its table: then only its ID and family."""

    name: str = ""
    driver: str = ""
    address: int | None = None
    chip_id: int | None = None
    family: str = ""

    @property
    def title(self) -> str:
        """The chip by the name one looks it up with: "ITE IT8686E", or "ITE (ID 0x8688)" without one."""
        return _KIND.sub("", self.name) if self.chip_id is None else f"{self.family} (ID 0x{self.chip_id:02x})"

    def __str__(self) -> str:
        """The chip as the hardware support request gives it: all that is known of it."""
        if self.chip_id is not None:
            return f"{self.title}: unknown chip" + (f", maybe at 0x{self.address:x}" if self.address is not None else "")
        if self.address is None:
            return f"{self.title}: there is one that no driver reads"  # FIRST_CHIP
        return f"{self.title} at 0x{self.address:x}: driver {self.driver}"


# The first chip of a Gigabyte motherboard of which only the second has a driver: without sensors-detect its model is not known.
FIRST_CHIP = DetectedChip("ITE Super I/O", NO_DRIVER)


# ---------------------------
#   SensorReport
# ---------------------------
@dataclass
class SensorReport:
    """The result of the scan, for the web UI."""

    state: str = "not_run"
    detect_error: str = ""
    modules: list[ModuleResult] = field(default_factory=list)
    chips: list[DetectedChip] = field(default_factory=list)
    # Why sensors-detect was not run, "" when it was.
    skipped: str = ""
    finished_at: str | None = None

    @property
    def failed(self) -> list[str]:
        """The modules that are needed and not loaded."""
        return [m.module for m in self.modules if m.status == STATUS_FAILED]

    def to_dict(self) -> dict[str, Any]:
        """Return the report as JSON-ready data."""
        data = asdict(self)
        data["failed"] = self.failed
        return data

    def describe_chips(self) -> str:
        """The chips of the board for the hardware support request, a line each, or why there are none."""
        if self.state != "done":
            return self.state.replace("_", " ")
        if self.detect_error:
            return f"failed: {self.detect_error}"
        skipped = [f"not run: {self.skipped}"] if self.skipped else []
        return "\n".join([*skipped, *map(str, self.chips)]) or "no chip found"


# ---------------------------
#   chip_modules
# ---------------------------
def chip_modules(output: str) -> list[str]:
    """Return the modules listed between '# Chip drivers' and '#----cut here----'."""
    modules: list[str] = []
    inside = False
    for line in output.splitlines():
        line = line.strip()
        if line.startswith("# Chip drivers"):
            inside = True
        elif line.startswith("#----cut here----"):
            if inside:
                break
        elif inside and (match := _MODULE.fullmatch(line)) and match.group(1) not in modules:
            modules.append(match.group(1))
    return modules


# ---------------------------
#   detected_chips
# ---------------------------
def detected_chips(output: str) -> list[DetectedChip]:
    """The chips of the board that sensors-detect names: those it found at an ISA address, and those it does not know.

    A chip of the SMBus is left out: it is told by a few registers, with less
    certainty, while a Super I/O chip gives its ID. A processor has no address.
    """
    chips: list[DetectedChip] = []
    family = driver = ""
    address: int | None = None
    for line in map(str.strip, output.splitlines()):
        if match := _FAMILY.fullmatch(line):
            family = match.group(1)
        elif match := _UNKNOWN.fullmatch(line):
            chips.append(DetectedChip(chip_id=int(match.group(1), 16), family=family))
        elif match := _GUESS.fullmatch(line):
            if chips and chips[-1].chip_id is not None:
                chips[-1] = replace(chips[-1], address=int(match.group(1), 16))
        elif match := _DRIVER.fullmatch(line):
            driver, address = match.group(1), None
        elif match := _ISA.fullmatch(line):
            address = int(match.group(1), 16)
        elif match := _CHIP.fullmatch(line):
            if driver and address is not None:
                chips.append(DetectedChip(name=match.group(1), driver=driver, address=address))
            address = None
    return list(dict.fromkeys(chips))


# ---------------------------
#   _ite_chips
# ---------------------------
def _ite_chips(hwmon_chips: Iterable[tuple[str, str]]) -> set[str]:
    """The hwmon names of the ITE chips among these (Hardware.hwmon_chips), without what a driver adds to them."""
    return {name.partition("_")[0] for name, _ in hwmon_chips if name.startswith("it8")}


# ---------------------------
#   without_driver
# ---------------------------
def without_driver(chips: Iterable[DetectedChip], hwmon_chips: Callable[[], list[tuple[str, str]]]) -> list[DetectedChip]:
    """The fan chips among these that no driver of this kernel reads.

    sensors-detect says "to-be-written" whatever the kernel: a newer one, or a
    driver from elsewhere, may read the chip all the same. So a chip counts
    only when nothing in hwmon (hwmon_chips: Hardware.hwmon_chips, asked only
    when there is a chip in doubt) stands for it: no device at its address,
    or, for a chip sensors-detect does not know, no hwmon name with its ID.
    The latter only for ITE, whose names follow the ID: the kernel reads other
    families whose newer chips sensors-detect does not know, such as the
    Nuvoton NCT6799D. "IPMI BMC KCS" is the way to a server's BMC, not a chip.
    FIRST_CHIP is read when hwmon has any ITE chip that is not a second one.
    """
    doubtful = [
        chip
        for chip in chips
        if (chip.driver == NO_DRIVER and not chip.name.startswith("IPMI "))
        or (chip.chip_id is not None and chip.family == FAMILY_ITE and chip.chip_id not in _ITE_WITHOUT_SENSORS)
    ]
    if not doubtful:
        return []
    hwmon = hwmon_chips()
    names = _ite_chips(hwmon)
    addresses = {int(match.group(1)) for _, device in hwmon if (match := _DEVICE.fullmatch(device))}

    def driven(chip: DetectedChip) -> bool:
        # The drivers leave out the lowest three bits of the address, sensors-detect does not.
        if chip.address is not None and chip.address & ~7 in addresses:
            return True
        if chip == FIRST_CHIP:
            return bool(names - SECOND_CHIPS)
        return chip.chip_id is not None and _ITE_NAMES.get(chip.chip_id, f"it{chip.chip_id:04x}") in names

    return [chip for chip in doubtful if not driven(chip)]


# ---------------------------
#   is_loaded
# ---------------------------
def is_loaded(module: str, sys_root: Path = Path("/sys")) -> bool:
    """Whether the kernel has the module, loaded or built in.

    /sys/module names use '_' where modprobe accepts '-' too.
    """
    return (sys_root / "module" / module.replace("-", "_")).is_dir()


# ---------------------------
#   _run
# ---------------------------
async def _run(*argv: str, limit_s: float = RUN_TIMEOUT) -> tuple[int, str]:
    """Run a program and return its exit code and output, in English (what it says is read here).

    A program that does not finish in time is killed and raises TimeoutError,
    an OSError like a program that cannot start.
    """
    proc = await asyncio.create_subprocess_exec(
        *argv, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT, env={**os.environ, "LC_ALL": "C"}
    )
    try:
        output, _ = await asyncio.wait_for(proc.communicate(), limit_s)
    except TimeoutError:
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(proc.wait(), 5)
        raise TimeoutError(f"{argv[0]} did not finish within {limit_s:g} s") from None
    return proc.returncode or 0, output.decode("utf-8", errors="replace").strip()


# ---------------------------
#   _load
# ---------------------------
async def _load(module: str, modprobe: str, sys_root: Path) -> ModuleResult:
    """Load a module unless the kernel has it already.

    The name comes after "--": _MODULE lets a name start with "-", and
    modprobe must never read one as an option.
    """
    if is_loaded(module, sys_root):
        return ModuleResult(module, STATUS_ALREADY_LOADED)
    try:
        code, output = await _run(modprobe, "--", module)
    except OSError as err:
        code, output = -1, str(err)
    if code == 0:
        return ModuleResult(module, STATUS_LOADED)
    return ModuleResult(module, STATUS_FAILED, output or f"exit code {code}")


# ---------------------------
#   _tell
# ---------------------------
def _tell(result: ModuleResult, log: Log) -> ModuleResult:
    """Log what happened to a module, and return it."""
    if result.status == STATUS_ALREADY_LOADED:
        log(f"Module {result.module} is already loaded")
    elif result.status == STATUS_LOADED:
        log(f"Loaded module {result.module}")
    else:
        log(
            f"WARNING: cannot load module {result.module}: {result.error}. "
            "Load it on the host (see the web UI or the README)."
        )
    return result


# ---------------------------
#   _found_by_it87
# ---------------------------
async def _found_by_it87(report: SensorReport, log: Log, modprobe: str, sys_root: Path) -> bool:
    """Where sensors-detect could block a fan chip, look with the driver it87 instead; whether sensors-detect is not needed.

    The second Super I/O chip of a Gigabyte motherboard, SECOND_CHIPS, is left
    in configuration mode by the BIOS and must stay so. sensors-detect takes
    it out, and on the recent ones, where the chip is behind a bridge
    (IT8883), a driver loaded later does not find it any more, sometimes
    until the power is cut. The driver it87, which is the one of all their
    fan chips, reads the ID first and leaves such a chip as it is (Linux 6.10
    and later). So it is loaded before anything else:
    - when hwmon then has a chip of it, sensors-detect has nothing to add;
    - when it cannot be loaded, nothing is known, and sensors-detect waits;
    - when it finds no chip it knows, there is no second chip left to block:
      sensors-detect runs, and tells which chip has no driver.
    The motherboard of any maker is left alone once a second chip is in hwmon.
    """
    hardware = Hardware(sys_root=sys_root)
    gigabyte = await asyncio.to_thread(hardware.board_vendor) == GIGABYTE
    found = _ite_chips(await asyncio.to_thread(hardware.hwmon_chips))
    if not gigabyte and not found & SECOND_CHIPS:
        return False
    result = ModuleResult(MODULE_IT87, STATUS_ALREADY_LOADED)
    if not found:
        log("sensors-detect can block a fan chip of a Gigabyte motherboard: the driver it87 looks for the chips first")
        result = await _load(MODULE_IT87, modprobe, sys_root)
        found = _ite_chips(await asyncio.to_thread(hardware.hwmon_chips))
        if not found and (result.status != STATUS_FAILED or NO_DEVICE in result.error):
            log("The driver it87 finds no chip it knows")
            return False
    report.modules.append(_tell(result, log))
    if found:
        report.skipped = f"the driver it87 reads {', '.join(sorted(found))}, and sensors-detect could block a chip"
    else:
        report.skipped = "the driver it87 has to look first, since sensors-detect could block a chip of this motherboard"
    log(f"sensors-detect is not run: {report.skipped}")
    if gigabyte and found and found <= SECOND_CHIPS:
        report.chips = [FIRST_CHIP]
    return True


# ---------------------------
#   _ensure
# ---------------------------
async def _ensure(module: str, log: Log, modprobe: str, sys_root: Path) -> ModuleResult:
    """Load a module unless the kernel has it already, and log what happened."""
    return _tell(await _load(module, modprobe, sys_root), log)


# ---------------------------
#   _detect
# ---------------------------
async def _detect(report: SensorReport, log: Log, sensors_detect: str, modprobe: str, sys_root: Path) -> None:
    """Run sensors-detect, load the modules it names and keep the chips it found. It needs i2c-dev to look at the SMBus."""
    report.modules.append(await _ensure("i2c-dev", log, modprobe, sys_root))
    log("Running sensors-detect --auto: this can take a minute")
    try:
        code, output = await _run(sensors_detect, "--auto")
    except OSError as err:
        log(f"Cannot run sensors-detect: {err}")
        report.detect_error = str(err)
        return
    modules = chip_modules(output)
    if not modules:
        log(f"sensors-detect (exit code {code}) found no chip driver to load")
    for module in modules:
        report.modules.append(await _ensure(module, log, modprobe, sys_root))
    report.chips = detected_chips(output)


# ---------------------------
#   scan_sensor_modules
# ---------------------------
async def scan_sensor_modules(
    log: Log,
    sensors_detect: str = SENSORS_DETECT_BIN,
    modprobe: str = MODPROBE_BIN,
    sys_root: Path = Path("/sys"),
) -> SensorReport:
    """Find the chip drivers and load those that are missing: with sensors-detect, unless _found_by_it87 is enough.

    Nothing here stops the container: a module that cannot be loaded is only
    reported.
    """
    report = SensorReport(state="running")
    if not await _found_by_it87(report, log, modprobe, sys_root):
        await _detect(report, log, sensors_detect, modprobe, sys_root)
    # After the modules: one of them may read a chip that sensors-detect knows no driver for.
    hardware = Hardware(sys_root=sys_root)
    for chip in await asyncio.to_thread(without_driver, report.chips, hardware.hwmon_chips):
        log(
            f"This kernel has no driver for the fan chip {chip.title}: the fans on its connectors cannot be seen or controlled"
        )
    report.state = "done"
    report.finished_at = datetime.now(UTC).isoformat()
    return report
