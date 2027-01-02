"""Find the kernel modules the sensor chips need, and load the missing ones.

sensors-detect --auto ends with a "Chip drivers" section of modprobe lines.
The upstream script ran each line with sh. Here only the module names are
taken from it, a module that is already loaded is left alone, and modprobe
runs without a shell for the others.

The same output names the chips of the board. Its table is older than the
kernel: for a chip without a driver there, the driver that may know it is
tried (_try_drivers). Those that no driver of this kernel reads are kept
(without_driver): their fans are nowhere in /sys, and the Fans tab says why.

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
import os
import re
import subprocess  # nosec B404  # only its constants: aio.run_program starts the programs
from collections.abc import Callable, Iterable
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .aio import run_program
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
_DEVICE = re.compile(r"([A-Za-z][\w-]*)\.(\d+)")

# The driver sensors-detect gives to a chip it knows none for. Its table does not change with the kernel.
NO_DRIVER = "to-be-written"
FAMILY_ITE = "ITE"
# The hwmon name of an ITE chip is "it" and its ID ("it8688" for 0x8688). Of those sensors-detect does not know,
# only the IT87952E has another. The it87 driver from outside the kernel adds the model of the motherboard
# ("it8689_90080909"): see _ite_chips.
_ITE_NAMES = {0x8695: "it87952"}
# ITE chips without sensors: the IT8883 is a bridge between two buses, on some boards at the second Super I/O address.
_ITE_WITHOUT_SENSORS = frozenset({0x8883})
# Chips of other makers that sensors-detect does not know and Linux does: the bits of the ID that count, their value, the
# chip and its driver, from the source of the driver (docs/decisions.md says since when). The image has sensors-detect
# 3.6.2, which knows the NCT6687D; most distributions have 3.6.0 still, which does not.
_NEWER_CHIPS = (
    (0xFFF8, 0xD800, "Nuvoton NCT6799D", "nct6775"),
    (0xFFF0, 0xD440, "Nuvoton NCT6686D", "nct6683"),
    (0xFFF0, 0xD590, "Nuvoton NCT6687D", "nct6683"),
    (0xFFFF, 0x0903, "Fintek F71858AD", "f71882fg"),
    (0xFFFF, 0x1502, "Fintek F81966", "f71882fg"),
    (0xFFFF, 0x1806, "Fintek F81968", "f71882fg"),
)
# A chip for which sensors-detect 3.6.0 names a driver that gave it up in Linux 5.6, and the one that has it since 3.10.
_MOVED_CHIP, _OLD_DRIVER, _ITS_DRIVER = "NCT6775F) Super IO Sensors", "w83627ehf", "nct6775"
# Embedded controllers that sensors-detect does not know either. On some NAS and mini PCs one drives the fans in the place of
# a fan chip, in a way of that machine alone (Minisforum N5, ZimaCube, QNAP): no driver of Linux reads them, and those from
# outside the kernel have names of their own.
_CONTROLLERS = {0x5570: "ITE IT5570", 0x5571: "ITE IT5571", 0x8528: "ITE IT8528"}

# The maker of the motherboards whose second Super I/O chip sensors-detect can block (docs/decisions.md).
GIGABYTE = "Gigabyte Technology Co., Ltd."
# Those chips by hwmon name: the ones the driver it87 marks with FEAT_NOCONF, always the second of such a motherboard.
SECOND_CHIPS = frozenset({"it8790", "it8792", "it87952"})
MODULE_IT87 = "it87"
# In the error of modprobe when a driver has looked and found no chip it knows, and when it87 knows one that ACPI keeps.
NO_DEVICE = "No such device"
BUSY = "Device or resource busy"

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
    """A chip that sensors-detect found at an ISA address, or one that is not in its table (chip_id).

    Of the latter only its ID and family are known, and its name when it is
    one of _NEWER_CHIPS or _CONTROLLERS. driver is the one that
    sensors-detect names, or that _try_drivers found out.
    """

    name: str = ""
    driver: str = ""
    address: int | None = None
    chip_id: int | None = None
    family: str = ""

    @property
    def title(self) -> str:
        """The chip by the name one looks it up with: "ITE IT8686E", or "ITE (ID 0x8688)" without one."""
        return _KIND.sub("", self.name) if self.name or self.chip_id is None else f"{self.family} (ID 0x{self.chip_id:02x})"

    def __str__(self) -> str:
        """The chip as the hardware support request gives it: all that is known of it."""
        if self.chip_id is not None:
            known = f"{self.title} (ID 0x{self.chip_id:02x})" if self.name else f"{self.title}: unknown chip"
            maybe = f", maybe at 0x{self.address:x}" if self.address is not None else ""
            return known + maybe + (f": driver {self.driver}" if self.driver else "")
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
            number = int(match.group(1), 16)
            name = _CONTROLLERS.get(number) or next(
                (name for bits, known, name, _ in _NEWER_CHIPS if number & bits == known), ""
            )
            chips.append(DetectedChip(name=name, driver=NO_DRIVER if name else "", chip_id=number, family=family))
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
#   may_read
# ---------------------------
def may_read(chip: DetectedChip) -> str:
    """The driver that may read a chip which sensors-detect has none for, "" when there is none to try.

    For every ITE chip it is it87, which learns new ones in many releases of
    Linux; the one from outside the kernel knows more of them. Not for their
    embedded controllers.
    """
    if chip.chip_id in _CONTROLLERS:
        return ""
    if chip.family == FAMILY_ITE or chip.name.startswith(f"{FAMILY_ITE} "):
        return MODULE_IT87
    return next((driver for _, _, name, driver in _NEWER_CHIPS if name == chip.name), "")


# ---------------------------
#   without_driver
# ---------------------------
def without_driver(chips: Iterable[DetectedChip], host: Hardware) -> list[DetectedChip]:
    """The fan chips among these that no driver of this kernel reads. Blocking.

    sensors-detect says "to-be-written" whatever the kernel: a newer one, or a
    driver from elsewhere, may read the chip all the same. So a chip counts
    only when nothing in hwmon (asked only when there is a chip in doubt)
    stands for it: no device at its address, or, for a chip sensors-detect
    does not know, no hwmon name with its ID (ITE, whose names follow the ID)
    or no device of its driver (_NEWER_CHIPS). Nobody can tell which driver
    from outside the kernel reads one of _CONTROLLERS: it counts while the
    host has no fan output at all. Nothing is said of the others that
    sensors-detect does not know, since the kernel may read them. "IPMI BMC
    KCS" is the way to a server's BMC, not a chip. FIRST_CHIP is read when
    hwmon has any ITE chip that is not a second one.
    """
    doubtful = [
        chip
        for chip in chips
        if (chip.driver == NO_DRIVER and not chip.name.startswith("IPMI "))
        or (not chip.driver and chip.family == FAMILY_ITE and chip.chip_id not in _ITE_WITHOUT_SENSORS)
    ]
    if not doubtful:
        return []
    hwmon = host.hwmon_chips()
    names = _ite_chips(hwmon)
    devices = [match for _, device in hwmon if (match := _DEVICE.fullmatch(device))]
    addresses = {int(match.group(2)) for match in devices}

    def driven(chip: DetectedChip) -> bool:
        # The drivers leave out the lowest three bits of the address, sensors-detect does not.
        if chip.address is not None and chip.address & ~7 in addresses:
            return True
        if chip == FIRST_CHIP:
            return bool(names - SECOND_CHIPS)
        if chip.chip_id is None:
            return False
        if chip.chip_id in _CONTROLLERS:
            return bool(host.pwm_paths())
        if chip.family == FAMILY_ITE:
            return _ITE_NAMES.get(chip.chip_id, f"it{chip.chip_id:04x}") in names
        return may_read(chip) in {match.group(1) for match in devices}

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
    try:
        code, output = await run_program(*argv, stderr=subprocess.STDOUT, env={**os.environ, "LC_ALL": "C"}, limit_s=limit_s)
    except TimeoutError:
        raise TimeoutError(f"{argv[0]} did not finish within {limit_s:g} s") from None
    return code, output.decode("utf-8", errors="replace").strip()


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
            "Load it on the host: see the web UI or the README (HFC-112)"
        )
    return result


# ---------------------------
#   _found_by_it87
# ---------------------------
async def _found_by_it87(report: SensorReport, log: Log, modprobe: str, sys_root: Path, looked: set[str]) -> bool:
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
      sensors-detect runs, and tells which chip has no driver (looked: it87
      is not tried again for it).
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
            looked.add(MODULE_IT87)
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
        log(f"Cannot run sensors-detect (HFC-117): {err}")
        report.detect_error = str(err)
        return
    if _MOVED_CHIP in output:
        output = output.replace(_OLD_DRIVER, _ITS_DRIVER)
    modules = chip_modules(output)
    if code != 0:
        # It gave up before it looked at the chips: it is not root, or finds no /sys or no I2C device. Its last words say it.
        report.detect_error = f"exit code {code}: {output.splitlines()[-1] if output else 'no output'}"
        log(f"ERROR: sensors-detect failed (HFC-117): {report.detect_error}")
    elif not modules:
        log("sensors-detect found no chip driver to load")
    for module in modules:
        report.modules.append(await _ensure(module, log, modprobe, sys_root))
    report.chips = detected_chips(output)


# ---------------------------
#   _try_drivers
# ---------------------------
async def _try_drivers(report: SensorReport, log: Log, modprobe: str, sys_root: Path, looked: set[str]) -> None:
    """Load the drivers that may read the chips which sensors-detect has none for (may_read), but those that have looked.

    They read the ID of the chip first, and say NO_DEVICE when they do not
    know it: then the chip has no driver here, and stays so in the report.
    Any other error is one of the module, shown like those of the others,
    but for it87: few releases of Linux know these chips of ITE, and a
    banner would ask for good to load a module that does not help. BUSY is
    another matter: it87 has found its chip, and ACPI keeps it.
    """
    lost = await asyncio.to_thread(without_driver, report.chips, Hardware(sys_root=sys_root))
    done = {"", *looked, *(result.module for result in report.modules)}
    for driver in dict.fromkeys(map(may_read, lost)):
        if driver in done:
            continue
        chips = [chip for chip in lost if may_read(chip) == driver]
        log(f"sensors-detect has no driver for {', '.join(chip.title for chip in chips)}: trying {driver}")
        result = await _load(driver, modprobe, sys_root)
        failed = result.status == STATUS_FAILED
        if NO_DEVICE in result.error:
            continue
        if failed and driver == MODULE_IT87 and BUSY not in result.error:
            log(
                f"Cannot load {driver} here: {result.error}. If this kernel is new enough to know the chip, load it on the host (HFC-114)"
            )
            continue
        report.modules.append(_tell(result, log))
        if failed or driver != MODULE_IT87:
            # It has a driver: what keeps the chip out of hwmon is another thing (ACPI, a module that cannot be loaded).
            report.chips = [replace(chip, driver=driver) if chip in chips else chip for chip in report.chips]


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
    report, looked = SensorReport(state="running"), set[str]()
    if not await _found_by_it87(report, log, modprobe, sys_root, looked):
        await _detect(report, log, sensors_detect, modprobe, sys_root)
        await _try_drivers(report, log, modprobe, sys_root, looked)
    # After the modules: one of them may read a chip that sensors-detect knows no driver for.
    for chip in await asyncio.to_thread(without_driver, report.chips, Hardware(sys_root=sys_root)):
        log(
            f"This kernel has no driver for the fan chip {chip.title}: the fans on its connectors cannot be seen or controlled (HFC-114)"
        )
    report.state = "done"
    report.finished_at = datetime.now(UTC).isoformat()
    return report
