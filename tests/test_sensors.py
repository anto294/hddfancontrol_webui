"""Finding and loading the sensor chip modules."""

from __future__ import annotations

import shutil
import types
from pathlib import Path

import pytest
from conftest import ScriptMaker

from hddfancontrol_webui import sensors
from hddfancontrol_webui.sensors import (
    FIRST_CHIP,
    GIGABYTE,
    STATUS_ALREADY_LOADED,
    STATUS_FAILED,
    STATUS_LOADED,
    DetectedChip,
    SensorReport,
    chip_modules,
    detected_chips,
    is_loaded,
    scan_sensor_modules,
    without_driver,
)

DETECT_OUTPUT = """
Driver `nct6775':
  * ISA bus, address 0x290
    Chip `Nuvoton NCT6798D Super IO Sensors' (confidence: 9)

To load everything that is needed, add this to /etc/modules:
#----cut here----
# Chip drivers
modprobe coretemp
modprobe nct6775
modprobe nct6775
modprobe evil; rm -rf /
#----cut here----
"""

# What sensors-detect 3.6.2 prints for a Gigabyte X470 board, with its two ITE chips (issue 21): the probe and the summary.
X470_OUTPUT = """
Probing for Super-I/O at 0x2e/0x2f
Trying family `National Semiconductor/ITE'...               No
Trying family `SMSC'...                                     No
Trying family `VIA/Winbond/Nuvoton/Fintek'...               No
Trying family `ITE'...                                      Yes
Found `ITE IT8686E Super IO Sensors'                        Success!
    (address 0xa40, driver `to-be-written')
Probing for Super-I/O at 0x4e/0x4f
Trying family `National Semiconductor/ITE'...               No
Trying family `SMSC'...                                     No
Trying family `VIA/Winbond/Nuvoton/Fintek'...               No
Trying family `ITE'...                                      Yes
Found `ITE IT8792E Super IO Sensors'                        Success!
    (address 0xa60, driver `it87')

Now follows a summary of the probes I have just done.

Driver `to-be-written':
  * ISA bus, address 0xa40
    Chip `ITE IT8686E Super IO Sensors' (confidence: 9)

Driver `it87':
  * ISA bus, address 0xa60
    Chip `ITE IT8792E Super IO Sensors' (confidence: 9)

Driver `k10temp' (autoloaded):
  * Chip `AMD Family 17h thermal sensors' (confidence: 9)

Note: there is no driver for ITE IT8686E Super IO Sensors yet.
Check https://hwmon.wiki.kernel.org/device_support_status for updates.

To load everything that is needed, add this to one of the system
initialization scripts (e.g. /etc/rc.d/rc.local):

#----cut here----
# Chip drivers
modprobe it87
/usr/local/bin/sensors -s
#----cut here----
"""
# What it prints for the chip of an ASUS ROG STRIX B850-F, an NCT6701D (lm-sensors issue 544), which nct6775 reads.
B850_OUTPUT = """
Some Super I/O chips contain embedded sensors. We have to write to
standard I/O ports to probe them. This is usually safe.
Probing for Super-I/O at 0x2e/0x2f
Trying family `National Semiconductor/ITE'...               No
Trying family `SMSC'...                                     No
Trying family `VIA/Winbond/Nuvoton/Fintek'...               Yes
Found unknown chip with ID 0xd806
    (logical device B has address 0x290, could be sensors)
Probing for Super-I/O at 0x4e/0x4f
Trying family `National Semiconductor/ITE'...               No
Trying family `SMSC'...                                     No
Trying family `VIA/Winbond/Nuvoton/Fintek'...               No
Trying family `ITE'...                                      No
"""
WINBOND = "VIA/Winbond/Nuvoton/Fintek"
IT8686E = DetectedChip("ITE IT8686E Super IO Sensors", "to-be-written", 0xA40)
IT8792E = DetectedChip("ITE IT8792E Super IO Sensors", "it87", 0xA60)
# The hwmon chips of that board (Hardware.hwmon_chips) with Linux 6.18: only the second fan chip.
X470_HWMON = [("acpitz", ""), ("k10temp", "0000:00:18.3"), ("drivetemp", "0:0:0:0"), ("it8792", "it87.2656")]


# ---------------------------
#   unknown_chip
# ---------------------------
def unknown_chip(chip_id: str, family: str = "ITE", guess: str = "") -> str:
    """The probe of sensors-detect 3.6.2 for a chip that is not in its table; guess is the likely address it may add."""
    lines = ["Probing for Super-I/O at 0x2e/0x2f", f"Trying family `{family}'...                                      Yes"]
    lines.append(f"Found unknown chip with ID 0x{chip_id}")
    if guess:
        lines.append(f"    (logical device 4 has address 0x{guess}, could be sensors)")
    return "\n".join([*lines, "Probing for Super-I/O at 0x4e/0x4f", "Trying family `ITE'...             No", ""])


# ---------------------------
#   known_chip
# ---------------------------
def known_chip(name: str, address: int, driver: str = "to-be-written") -> str:
    """The summary of sensors-detect for a chip of its table."""
    return f"Driver `{driver}':\n  * ISA bus, address 0x{address:x}\n    Chip `{name}' (confidence: 9)\n"


# ---------------------------
#   titles
# ---------------------------
def titles(output: str, hwmon: list[tuple[str, str]]) -> list[str]:
    """The chips of this output that the page names, with these hwmon chips on the host."""
    host = types.SimpleNamespace(hwmon_chips=lambda: hwmon)
    return [chip.title for chip in without_driver(detected_chips(output), host)]  # type: ignore[arg-type]  # all that it asks


def test_chip_modules() -> None:
    """Only well-formed module names of the Chip drivers section, once each."""
    assert chip_modules(DETECT_OUTPUT) == ["coretemp", "nct6775"]
    assert chip_modules("nothing here") == []


def test_detected_chips() -> None:
    """Every chip with an ISA address, with the driver sensors-detect names; a processor has none."""
    assert detected_chips(X470_OUTPUT) == [IT8686E, IT8792E]
    assert chip_modules(X470_OUTPUT) == ["it87"]
    assert detected_chips("Sorry, no sensors were detected.") == []


def test_chips_of_the_smbus_are_left_out() -> None:
    """A chip told by a few registers of the SMBus is no Super I/O chip; one that also has an ISA address is."""
    output = """
Driver `to-be-written':
  * Bus `SMBus PIIX4 adapter port 0 at 0b00'
    Busdriver `i2c_piix4', I2C address 0x4c
    Chip `Analog Devices ADT7481' (confidence: 5)
  * Bus `SMBus PIIX4 adapter port 0 at 0b00'
    Busdriver `i2c_piix4', I2C address 0x2d
    ISA bus, address 0x290
    Chip `ITE IT8702F Super IO Fan Sensors' (confidence: 9)
"""
    assert detected_chips(output) == [DetectedChip("ITE IT8702F Super IO Fan Sensors", "to-be-written", 0x290)]


def test_a_fan_chip_without_a_driver_is_named() -> None:
    """Linux 6.18 reads one of the two chips of the board: the other is named, by the name one looks it up with."""
    assert titles(X470_OUTPUT, X470_HWMON) == ["ITE IT8686E"]
    assert titles(X470_OUTPUT, []) == ["ITE IT8686E"]  # the module of the second is a matter of its own (SensorReport.failed)


def test_a_chip_the_kernel_reads_is_not_named() -> None:
    """sensors-detect says "to-be-written" with any kernel: a device at the address of the chip says otherwise."""
    assert titles(X470_OUTPUT, [*X470_HWMON, ("it8686", "it87.2624")]) == []
    # The name does not matter, and the drivers leave out the lowest bits of the address.
    fintek = "Driver `to-be-written':\n  * ISA bus, address 0x295\n    Chip `Fintek F71800 Super IO Sensors' (confidence: 9)\n"
    assert titles(fintek, [("other", "nct6775.656")]) == []
    assert titles(fintek, [("coretemp", "coretemp.0"), ("k10temp", "0000:00:18.3")]) == ["Fintek F71800"]


@pytest.mark.parametrize(
    ("chip_id", "hwmon", "shown"),
    [
        ("8688", [], ["ITE (ID 0x8688)"]),
        ("8688", [("it8792", "it87.2656")], ["ITE (ID 0x8688)"]),
        ("8688", [("it8688", "it87.2624")], []),
        ("8628", [("it8628", "it87.2624")], []),
        # The driver from outside the kernel adds the model of the motherboard.
        ("8689", [("it8689_90080909", "it87.2624")], []),
        ("8695", [("it87952_a008090a", "it87.2656")], []),
        ("8689", [("it87952_a008090a", "it87.2656")], ["ITE (ID 0x8689)"]),
        # The IT87952E, whose ID is not its number.
        ("8695", [("it87952", "it87.2656")], []),
        ("8695", [], ["ITE (ID 0x8695)"]),
        # The IT8883, a bridge without sensors.
        ("8883", [], []),
    ],
)
def test_an_unknown_ite_chip_goes_by_its_id(chip_id: str, hwmon: list[tuple[str, str]], shown: list[str]) -> None:
    """A chip newer than sensors-detect has no address to compare: the kernel names the ITE chips by their ID."""
    assert titles(unknown_chip(chip_id), hwmon) == shown


def test_the_likely_address_of_an_unknown_chip_counts() -> None:
    """When sensors-detect guesses the address of an unknown chip, a device there reads it."""
    output = unknown_chip("8696", guess="290")
    assert detected_chips(output) == [DetectedChip(address=0x290, chip_id=0x8696, family="ITE")]
    assert titles(output, [("new", "it87.656")]) == []
    assert titles(output, []) == ["ITE (ID 0x8696)"]


def test_what_is_no_missing_driver() -> None:
    """The kernel may read an unknown chip of another family, and a BMC interface is no fan chip: never named."""

    nuvoton = unknown_chip("d902", WINBOND, "290")
    bmc = "Driver `to-be-written':\n  * ISA bus, address 0xca0\n    Chip `IPMI BMC KCS' (confidence: 4)\n"
    smsc = "Trying family `SMSC'...          Yes\nFound unknown non-standard chip with ID 0x28\n"
    known = "Driver `nct6775':\n  * ISA bus, address 0x290\n    Chip `Nuvoton NCT6798D Super IO Sensors' (confidence: 9)\n"
    for output in (nuvoton, bmc, smsc, known, ""):
        assert without_driver(detected_chips(output), None) == []  # type: ignore[arg-type]  # no chip in doubt: no /sys
    # The support request has them all.
    report = SensorReport(state="done", chips=detected_chips(nuvoton + bmc + smsc + known + X470_OUTPUT))
    assert report.describe_chips().splitlines() == [
        "VIA/Winbond/Nuvoton/Fintek (ID 0xd902): unknown chip, maybe at 0x290",
        "IPMI BMC KCS at 0xca0: driver to-be-written",
        "SMSC (ID 0x28): unknown chip",
        "Nuvoton NCT6798D at 0x290: driver nct6775",
        "ITE IT8686E at 0xa40: driver to-be-written",
        "ITE IT8792E at 0xa60: driver it87",
    ]


def test_describe_chips_without_chips() -> None:
    """The support request says why there are no chips: no scan, one under way, one that failed, or none found."""
    assert SensorReport().describe_chips() == "not run"
    assert SensorReport(state="running").describe_chips() == "running"
    assert SensorReport(state="done", detect_error="no such file").describe_chips() == "failed: no such file"
    assert SensorReport(state="done").describe_chips() == "no chip found"


async def test_scan_names_a_chip_without_driver(fake_sys: Path, make_script: ScriptMaker) -> None:
    """The report keeps the chips, the log names the one without a driver, and only sensors-detect runs, once."""
    runs = fake_sys.parent / "runs"
    detect = make_script("sensors-detect", f"open({str(runs)!r}, 'a').write('x')\nprint({X470_OUTPUT!r})")
    lines: list[str] = []
    report = await scan_sensor_modules(lines.append, detect, make_script("modprobe", ""), fake_sys)
    assert report.chips == [IT8686E, IT8792E] and runs.read_text() == "x"
    assert report.to_dict()["chips"][0] == {
        "name": "ITE IT8686E Super IO Sensors",
        "driver": "to-be-written",
        "address": 0xA40,
        "chip_id": None,
        "family": "",
    }
    assert [line for line in lines if "no driver" in line] == [
        "This kernel has no driver for the fan chip ITE IT8686E: the fans on its connectors cannot be seen or controlled (HFC-114)"
    ]


async def test_scan_looks_at_the_chips_after_loading_the_modules(fake_sys: Path, make_script: ScriptMaker) -> None:
    """A module that the scan loads may read the chip sensors-detect knows no driver for: then nothing is said."""
    chip = fake_sys / "devices" / "platform" / "it87.2624"
    folder = fake_sys / "class" / "hwmon" / "hwmon3"
    modprobe = make_script(
        "modprobe",
        f"os.makedirs({str(chip)!r}); os.makedirs({str(folder)!r})\n"
        f"open({str(folder / 'name')!r}, 'w').write('it8686\\n')\n"
        f"os.symlink('../../../devices/platform/it87.2624', {str(folder / 'device')!r})\n",
    )
    lines: list[str] = []
    report = await scan_sensor_modules(
        lines.append, make_script("sensors-detect", f"print({X470_OUTPUT!r})"), modprobe, fake_sys
    )
    assert ("it8686", "it87.2624") in sensors.Hardware(sys_root=fake_sys).hwmon_chips()
    assert report.chips == [IT8686E, IT8792E]
    assert not any("no driver" in line for line in lines)


@pytest.mark.parametrize(
    ("output", "title", "told"),
    [
        (B850_OUTPUT, "Nuvoton NCT6799D", "Nuvoton NCT6799D (ID 0xd806), maybe at 0x290: driver to-be-written"),
        (unknown_chip("d802", WINBOND), "Nuvoton NCT6799D", "Nuvoton NCT6799D (ID 0xd802): driver to-be-written"),
        (unknown_chip("d807", WINBOND), "Nuvoton NCT6799D", "Nuvoton NCT6799D (ID 0xd807): driver to-be-written"),
        (unknown_chip("d441", WINBOND), "Nuvoton NCT6686D", "Nuvoton NCT6686D (ID 0xd441): driver to-be-written"),
        (unknown_chip("d592", WINBOND), "Nuvoton NCT6687D", "Nuvoton NCT6687D (ID 0xd592): driver to-be-written"),
        (unknown_chip("d59f", WINBOND), "Nuvoton NCT6687D", "Nuvoton NCT6687D (ID 0xd59f): driver to-be-written"),
        (unknown_chip("0903", WINBOND), "Fintek F71858AD", "Fintek F71858AD (ID 0x903): driver to-be-written"),
        (unknown_chip("1502", WINBOND), "Fintek F81966", "Fintek F81966 (ID 0x1502): driver to-be-written"),
        (unknown_chip("1806", WINBOND), "Fintek F81968", "Fintek F81968 (ID 0x1806): driver to-be-written"),
    ],
)
def test_a_chip_that_only_the_kernel_knows_has_its_name(output: str, title: str, told: str) -> None:
    """Its ID alone would tell nobody what to look for; and a device of its driver reads it, at whatever address."""
    (chip,) = detected_chips(output)
    assert chip.title == title and str(chip) == told and titles(output, []) == [title]
    assert titles(output, [("any", f"{sensors.may_read(chip)}.2592")]) == [] and titles(output, [("any", "it87.2624")]) == [
        title
    ]


# ---------------------------
#   scan_board
# ---------------------------
async def scan_board(
    fake_sys: Path, make_script: ScriptMaker, output: str, driver: str, answer: tuple[str, str] | str
) -> tuple[SensorReport, list[str], list[str]]:
    """Scan a board for which sensors-detect prints this; the report, the log and the chips that the Fans tab names.

    No fan chip is in hwmon yet, and modprobe loads only this driver, which
    finds one (its hwmon name and device), or says this.
    """
    shutil.rmtree(fake_sys / "class" / "hwmon" / "hwmon2", ignore_errors=True)
    body = f"if sys.argv[1:] != ['--', {driver!r}]: sys.exit('modprobe: FATAL: Module ' + sys.argv[-1] + ' not found')\n"
    if isinstance(answer, str):
        body += f"sys.exit({answer!r})\n"
    else:
        folder = fake_sys / "class" / "hwmon" / "hwmon20"
        body += f"os.mkdir({str(folder)!r}); open({str(folder / 'name')!r}, 'w').write({answer[0]!r})\n"
        body += (
            f"os.symlink({'../' + answer[1]!r}, {str(folder / 'device')!r}); os.mkdir({str(fake_sys / 'module' / driver)!r})\n"
        )
    lines: list[str] = []
    detect, modprobe = make_script("sensors-detect", f"print({output!r})"), make_script("modprobe", body)
    report = await scan_sensor_modules(lines.append, detect, modprobe, fake_sys)
    chips = without_driver(report.chips, sensors.Hardware(sys_root=fake_sys))
    return report, lines, [chip.title for chip in chips]


@pytest.mark.parametrize(
    ("output", "driver", "found"),
    [
        (B850_OUTPUT, "nct6775", ("nct6799", "nct6775.656")),
        (unknown_chip("d441", WINBOND), "nct6683", ("nct6686", "nct6683.2592")),
        (unknown_chip("d592", WINBOND), "nct6683", ("nct6687", "nct6683.2592")),  # sensors-detect 3.6.0
        (unknown_chip("1502", WINBOND, "290"), "f71882fg", ("f81866a", "f71882fg.656")),
        # Linux 7.4, or the driver from outside the kernel.
        (known_chip("ITE IT8613E Super IO Sensors", 0xA30), "it87", ("it8613", "it87.2608")),
        (unknown_chip("8696"), "it87", ("it8696", "it87.2624")),
        (known_chip("ITE IT8613E Super IO Sensors", 0xA30) + unknown_chip("8883"), "it87", ("it8613", "it87.2608")),
    ],
)
async def test_the_driver_that_knows_a_chip_is_loaded(
    fake_sys: Path, make_script: ScriptMaker, output: str, driver: str, found: tuple[str, str]
) -> None:
    """sensors-detect has none for it, since its table is older than the kernel: the fans of the chip were nowhere to be seen."""
    report, lines, notes = await scan_board(fake_sys, make_script, output, driver, found)
    assert [(m.module, m.status) for m in report.modules[1:]] == [(driver, STATUS_LOADED)] and notes == []
    assert f"Loaded module {driver}" in lines and sum(f"trying {driver}" in line for line in lines) == 1
    # The chip is there now: at the next scan there is nothing to try.
    report, lines, notes = await scan_board(fake_sys, make_script, output, driver, "never asked")
    assert len(report.modules) == 1 and notes == [] and not any("trying" in line for line in lines)


async def test_a_chip_whose_driver_is_another_one_now(fake_sys: Path, make_script: ScriptMaker) -> None:
    """sensors-detect 3.6.0 names the driver of before Linux 5.6, which answers "No such device": a banner asked to load it."""
    name = "Nuvoton W83677HG-I (NCT5572D/NCT6771F/NCT6772F/NCT6775F) Super IO Sensors"
    output = known_chip(name, 0x290, "w83627ehf") + "\n# Chip drivers\nmodprobe w83627ehf\n#----cut here----\n"
    report, lines, notes = await scan_board(fake_sys, make_script, output, "nct6775", ("nct6775", "nct6775.656"))
    assert [(m.module, m.status) for m in report.modules[1:]] == [("nct6775", STATUS_LOADED)] and notes == []
    assert report.chips == [DetectedChip(name, "nct6775", 0x290)] and not any("w83627ehf" in line for line in lines)
    # That driver is right for the chips that it still has.
    output = output.replace(name, "Winbond W83667HG-B Super IO Sensors")
    shutil.rmtree(fake_sys / "class/hwmon/hwmon20")
    report, _, _ = await scan_board(fake_sys, make_script, output, "w83627ehf", ("w83667hg", "w83627ehf.656"))
    assert [(m.module, m.status) for m in report.modules[1:]] == [("w83627ehf", STATUS_LOADED)]


@pytest.mark.parametrize(
    ("output", "driver", "title"),
    [
        (B850_OUTPUT, "nct6775", "Nuvoton NCT6799D"),
        (known_chip("ITE IT8613E Super IO Sensors", 0xA30), "it87", "ITE IT8613E"),
        (unknown_chip("8696"), "it87", "ITE (ID 0x8696)"),
    ],
)
async def test_a_driver_that_does_not_know_the_chip(
    fake_sys: Path, make_script: ScriptMaker, output: str, driver: str, title: str
) -> None:
    """An older kernel: the Fans tab says that it has no driver, and no banner asks to load a module that does not help."""
    error = f"modprobe: ERROR: could not insert '{driver}': No such device"
    report, lines, notes = await scan_board(fake_sys, make_script, output, driver, error)
    assert report.failed == [] and len(report.modules) == 1 and notes == [title]
    assert lines[-1].startswith(f"This kernel has no driver for the fan chip {title}: ")


@pytest.mark.parametrize(
    ("driver", "error", "failed"),
    [
        ("nct6775", "modprobe: FATAL: Module nct6775 not found in directory /lib/modules/6.18.1", True),
        ("nct6775", "modprobe: ERROR: could not insert 'nct6775': Operation not permitted", True),
        # Few releases of Linux know the chip: a banner would stay for good, for nothing.
        ("it87", "modprobe: FATAL: Module it87 not found in directory /lib/modules/6.18.1", False),
        # It has found its chip, and ACPI keeps it.
        ("it87", "modprobe: ERROR: could not insert 'it87': Device or resource busy", True),
    ],
)
async def test_a_driver_that_cannot_look(
    fake_sys: Path, make_script: ScriptMaker, driver: str, error: str, failed: bool
) -> None:
    """Its module has to be loaded on the host: a banner says so, and then nobody says that the kernel has no driver."""
    ite = (known_chip("ITE IT8613E Super IO Sensors", 0xA30), unknown_chip("8696"))
    for output in (B850_OUTPUT,) if driver == "nct6775" else ite:
        report, lines, notes = await scan_board(fake_sys, make_script, output, driver, error)
        assert report.failed == ([driver] if failed else []) and bool(notes) is not failed
        assert any("annot load" in line and error in line and "on the host" in line for line in lines)
        assert (report.chips[0].driver == driver) is failed


async def test_a_driver_that_is_loaded_and_shows_no_chip(fake_sys: Path, make_script: ScriptMaker) -> None:
    """nct6775 looks at the ID before it loads: it knows the chip, and something else keeps it. it87 may have found another."""
    report, _, notes = await scan_board(fake_sys, make_script, B850_OUTPUT, "nct6775", ("other", "other.656"))
    assert [m.status for m in report.modules[1:]] == [STATUS_LOADED] and notes == [] and report.chips[0].driver == "nct6775"
    shutil.rmtree(fake_sys / "class" / "hwmon" / "hwmon20")
    output = known_chip("ITE IT8613E Super IO Sensors", 0xA30)
    report, _, notes = await scan_board(fake_sys, make_script, output, "it87", ("it8628", "it87.656"))
    assert [m.status for m in report.modules[1:]] == [STATUS_LOADED] and notes == ["ITE IT8613E"]


@pytest.mark.parametrize("number", ["5570", "5571", "8528"])
async def test_the_controller_that_drives_the_fans_of_a_nas(fake_sys: Path, make_script: ScriptMaker, number: str) -> None:
    """Minisforum N5, ZimaCube, QNAP: no driver of Linux to try, and one from outside the kernel has a name of its own."""
    output = unknown_chip(number, "National Semiconductor/ITE")
    # With any fan output on the host, that driver may be there, or another chip may have the fans: nothing is said.
    assert without_driver(detected_chips(output), sensors.Hardware(sys_root=fake_sys)) == []
    report, lines, notes = await scan_board(fake_sys, make_script, output, "it87", ("any", "it87.656"))
    assert report.failed == [] and len(report.modules) == 1 and notes == [f"ITE IT{number}"]
    assert lines[-1].startswith(f"This kernel has no driver for the fan chip ITE IT{number}: ")
    assert report.describe_chips() == f"ITE IT{number} (ID 0x{number}): driver to-be-written"


async def test_a_driver_that_sensors_detect_names_is_not_tried_again(fake_sys: Path, make_script: ScriptMaker) -> None:
    """It has looked at both chips of the board when it was loaded for the other one (issue 21)."""
    report, lines, notes = await scan_board(fake_sys, make_script, X470_OUTPUT, "it87", ("it8792", "it87.2656"))
    assert [m.module for m in report.modules] == ["i2c-dev", "it87"] and notes == ["ITE IT8686E"]
    assert not any("trying" in line for line in lines)


# ---------------------------
#   Motherboard
# ---------------------------
class Motherboard:
    """A host whose modprobe loads it87, which then reads these chips, and whose sensors-detect counts its runs."""

    def __init__(self, sys_root: Path, make_script: ScriptMaker, vendor: str, chips: dict[str, int], error: str = "") -> None:
        """chips are those it87 finds, as {hwmon name: address}; error is what modprobe says instead of loading it."""
        dmi = sys_root / "class" / "dmi" / "id"
        dmi.mkdir(parents=True)
        (dmi / "board_vendor").write_text(vendor + "\n")
        self.sys_root = sys_root
        self.calls = sys_root.parent / "calls"
        self.lines: list[str] = []
        note = f"open({str(self.calls)!r}, 'a').write"
        self.detect = make_script("sensors-detect", f"{note}('sensors-detect\\n')\nprint({X470_OUTPUT!r})")
        body = f"{note}(sys.argv[-1] + '\\n')\n"
        if error:
            body += f"print({error!r}, file=sys.stderr); sys.exit(1)\n"
        for number, (name, address) in enumerate(chips.items(), start=20):
            folder, device = sys_root / "class" / "hwmon" / f"hwmon{number}", f"it87.{address}"
            body += f"os.makedirs({str(folder)!r}, exist_ok=True); open({str(folder / 'name')!r}, 'w').write({name!r})\n"
            body += (
                f"os.path.lexists({str(folder / 'device')!r}) or os.symlink({'../' + device!r}, {str(folder / 'device')!r})\n"
            )
        self.modprobe = make_script("modprobe", body + f"os.makedirs({str(sys_root / 'module' / 'it87')!r}, exist_ok=True)")

    async def scan(self) -> SensorReport:
        """Scan as the web UI does, at a start or when the page asks."""
        return await scan_sensor_modules(self.lines.append, self.detect, self.modprobe, self.sys_root)

    def ran(self) -> list[str]:
        """The programs that ran: sensors-detect, and modprobe by the module it was given."""
        return self.calls.read_text().split() if self.calls.exists() else []

    def notes(self, report: SensorReport) -> list[str]:
        """What the Fans tab names."""
        return [chip.title for chip in without_driver(report.chips, sensors.Hardware(sys_root=self.sys_root))]


@pytest.mark.parametrize(
    ("chips", "notes"),
    [
        ({"it8689": 0xA40, "it87952": 0xA60}, []),
        ({"it8689_90080909": 0xA40, "it87952_a008090a": 0xA60}, []),
        ({"it8628": 0xA30}, []),
        # Issue 21: the first chip, whose model only sensors-detect could tell.
        ({"it8792": 0xA60}, ["ITE Super I/O"]),
        ({"it87952_a008090a": 0xA60}, ["ITE Super I/O"]),
    ],
)
async def test_a_gigabyte_motherboard_is_left_to_its_driver(
    fake_sys: Path, make_script: ScriptMaker, chips: dict[str, int], notes: list[str]
) -> None:
    """sensors-detect never runs when it87 reads a chip: not at the first start, nor after it, nor when the page asks."""
    board = Motherboard(fake_sys, make_script, GIGABYTE, chips)
    first = await board.scan()
    assert board.ran() == ["it87"]
    assert [(m.module, m.status) for m in first.modules] == [("it87", STATUS_LOADED)] and first.state == "done"
    assert board.notes(first) == notes
    assert sum("no driver for the fan chip" in line for line in board.lines) == len(notes)
    assert any(line.startswith("sensors-detect is not run: the driver it87 reads") for line in board.lines)
    again = await board.scan()
    assert board.ran() == ["it87"]  # it is there already: not even modprobe runs
    assert [(m.module, m.status) for m in again.modules] == [("it87", STATUS_ALREADY_LOADED)]
    assert board.notes(again) == notes and again.describe_chips().startswith("not run: the driver it87 reads")


async def test_the_first_chip_gets_its_driver(fake_sys: Path, make_script: ScriptMaker) -> None:
    """The note about a chip without a name goes when the driver reads a chip that is not a second one."""
    board = Motherboard(fake_sys, make_script, GIGABYTE, {"it8792": 0xA60})
    report = await board.scan()
    assert report.chips == [FIRST_CHIP]
    assert report.describe_chips().splitlines()[1:] == ["ITE Super I/O: there is one that no driver reads"]
    folder = fake_sys / "class" / "hwmon" / "hwmon30"
    folder.mkdir()
    (folder / "name").write_text("it8686\n")
    assert board.notes(report) == []


async def test_a_gigabyte_motherboard_whose_chip_has_no_driver(fake_sys: Path, make_script: ScriptMaker) -> None:
    """it87 looks and finds nothing it knows, so there is no second chip to block: sensors-detect names the one that is there."""
    error = "modprobe: ERROR: could not insert 'it87': No such device"
    board = Motherboard(fake_sys, make_script, GIGABYTE, {}, error)
    report = await board.scan()
    assert board.ran()[:2] == ["it87", "sensors-detect"] and report.skipped == ""
    assert report.chips == [IT8686E, IT8792E] and board.notes(report) == ["ITE IT8686E"]
    # Nobody is told to load on the host a module that has no chip there, but for one that sensors-detect names.
    assert not any(
        "cannot load module it87" in line
        for line in board.lines[: board.lines.index("The driver it87 finds no chip it knows")]
    )
    # A chip that sensors-detect names no driver for: it87 has looked at it already, and is not asked again.
    board.calls.unlink()
    board.detect = make_script("sensors-detect", f"print({unknown_chip('8696')!r})")
    assert board.notes(await board.scan()) == ["ITE (ID 0x8696)"] and board.ran() == ["it87"]


@pytest.mark.parametrize(
    "error",
    [
        "modprobe: FATAL: Module it87 not found in directory /lib/modules/6.18.67-production+truenas",
        "modprobe: ERROR: could not insert 'it87': Device or resource busy",
        "modprobe: ERROR: could not insert 'it87': Operation not permitted",
    ],
)
async def test_a_gigabyte_motherboard_whose_driver_cannot_look(fake_sys: Path, make_script: ScriptMaker, error: str) -> None:
    """Nothing is known of its chips: the web UI says that the module has to be loaded, and sensors-detect does not run."""
    board = Motherboard(fake_sys, make_script, GIGABYTE, {}, error)
    report = await board.scan()
    assert board.ran() == ["it87"] and report.failed == ["it87"] and report.modules[0].error == error
    assert report.chips == [] and report.describe_chips().startswith("not run: the driver it87 has to look first")
    # Loaded on the host, then Scan again.
    (fake_sys / "module" / "it87").mkdir()
    folder = fake_sys / "class" / "hwmon" / "hwmon30"
    folder.mkdir()
    (folder / "name").write_text("it8628\n")
    report = await board.scan()
    assert board.ran() == ["it87"] and report.failed == []


async def test_other_motherboards_are_scanned_as_before(fake_sys: Path, make_script: ScriptMaker) -> None:
    """sensors-detect runs at every start, and it87 is loaded only when it says so; but never once a second chip is in hwmon."""
    board = Motherboard(fake_sys, make_script, "ASUSTeK COMPUTER INC.", {"it8792": 0xA60})
    report = await board.scan()
    assert board.ran() == ["sensors-detect", "it87"] and report.skipped == "" and report.chips == [IT8686E, IT8792E]
    report = await board.scan()
    assert board.ran() == ["sensors-detect", "it87"] and report.skipped
    # On such a motherboard it may be the only one: nothing is said of another.
    assert report.chips == [] and [(m.module, m.status) for m in report.modules] == [("it87", STATUS_ALREADY_LOADED)]


async def test_programs_speak_english(make_script: ScriptMaker, monkeypatch: pytest.MonkeyPatch) -> None:
    """What modprobe says is read ("No such device"): never in the language of the host."""
    monkeypatch.setenv("LC_ALL", "it_IT.UTF-8")
    assert await sensors._run(make_script("say", "print(os.environ['LC_ALL'], len(os.environ) > 2)")) == (0, "C True")


def test_is_loaded(fake_sys: Path) -> None:
    """/sys/module uses underscores."""
    assert is_loaded("i2c-dev", fake_sys)
    assert not is_loaded("nct6775", fake_sys)


async def test_scan_loads_missing_modules(fake_sys: Path, make_script: ScriptMaker) -> None:
    """Loaded modules are skipped, missing ones are loaded, failures are reported."""
    (fake_sys / "module" / "coretemp").mkdir()
    detect = make_script("sensors-detect", f"print({DETECT_OUTPUT!r})")
    modprobe = make_script(
        "modprobe",
        "if sys.argv[1:] == ['--', 'nct6775']:\n"
        "    print('modprobe: FATAL: Module nct6775 not found in directory /lib/modules/6.12.15-production+truenas')\n"
        "    sys.exit(1)\n",
    )
    lines: list[str] = []
    report = await scan_sensor_modules(lines.append, detect, modprobe, fake_sys)
    statuses = {m.module: m.status for m in report.modules}
    assert statuses == {"i2c-dev": STATUS_ALREADY_LOADED, "coretemp": STATUS_ALREADY_LOADED, "nct6775": STATUS_FAILED}
    assert report.failed == ["nct6775"]
    assert "not found" in report.modules[-1].error
    assert report.state == "done"
    assert report.to_dict()["failed"] == ["nct6775"]
    assert any(line.startswith("WARNING: cannot load module nct6775") for line in lines)


async def test_scan_loads_module(fake_sys: Path, make_script: ScriptMaker) -> None:
    """A module that modprobe loads is reported as loaded."""
    detect = make_script("sensors-detect", "print('#----cut here----\\n# Chip drivers\\nmodprobe it87\\n#----cut here----')")
    calls = fake_sys.parent / "modprobe.args"
    # Records its arguments: the module name always comes after "--", so it can never be read as an option.
    modprobe = make_script("modprobe", f"open({str(calls)!r}, 'a').write(' '.join(sys.argv[1:]) + '\\n')")
    report = await scan_sensor_modules(lambda _: None, detect, modprobe, fake_sys)
    assert calls.read_text().splitlines() == ["-- it87"]
    assert [(m.module, m.status) for m in report.modules] == [("i2c-dev", STATUS_ALREADY_LOADED), ("it87", STATUS_LOADED)]


async def test_scan_without_programs(tmp_path: Path) -> None:
    """Missing programs are reported, never raised."""
    lines: list[str] = []
    report = await scan_sensor_modules(lines.append, str(tmp_path / "none"), str(tmp_path / "none"), tmp_path)
    assert report.modules[0].status == STATUS_FAILED
    assert report.detect_error
    assert report.state == "done" and lines[-1].startswith("Cannot run sensors-detect (HFC-117): ")


async def test_scan_finds_nothing(fake_sys: Path, make_script: ScriptMaker) -> None:
    """No chip driver is not an error."""
    detect = make_script("sensors-detect", "print('Sorry, no sensors were detected.')")
    lines: list[str] = []
    report = await scan_sensor_modules(lines.append, detect, make_script("modprobe", ""), fake_sys)
    assert report.failed == [] and report.detect_error == "" and report.describe_chips() == "no chip found"
    assert lines[-1] == "sensors-detect found no chip driver to load"


@pytest.mark.parametrize(
    ("does", "error"),
    [
        (
            "print('Some Super I/O chips.\\nNo i2c device files found.'); sys.exit(-1)",
            "exit code 255: No i2c device files found.",
        ),
        ("sys.exit(2)", "exit code 2: no output"),
    ],
)
async def test_a_sensors_detect_that_gives_up(fake_sys: Path, make_script: ScriptMaker, does: str, error: str) -> None:
    """It looked at no chip: "no chip found" would send whoever reads a support request the wrong way."""
    lines: list[str] = []
    detect = make_script("sensors-detect", does)
    report = await scan_sensor_modules(lines.append, detect, make_script("modprobe", ""), fake_sys)
    assert report.state == "done" and report.detect_error == error and report.describe_chips() == f"failed: {error}"
    assert lines[-1] == f"ERROR: sensors-detect failed (HFC-117): {error}"


async def test_run_kills_a_program_that_hangs(make_script: ScriptMaker) -> None:
    """A program that does not finish in time is killed and reported as an OSError."""
    with pytest.raises(OSError, match="did not finish"):
        await sensors._run(make_script("hung", "time.sleep(30)"), limit_s=0.2)


async def test_scan_with_a_sensors_detect_that_hangs(
    fake_sys: Path, make_script: ScriptMaker, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A sensors-detect killed at RUN_TIMEOUT ends the scan: TimeoutError is an OSError (Python 3.3 and later)."""
    monkeypatch.setattr(sensors._run, "__kwdefaults__", {"limit_s": 0.2})
    report = await scan_sensor_modules(
        lambda _: None, make_script("hung", "time.sleep(30)"), make_script("modprobe", ""), fake_sys
    )
    assert report.state == "done" and report.detect_error and "did not finish" in report.detect_error
