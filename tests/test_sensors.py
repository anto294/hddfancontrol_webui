"""Finding and loading the sensor chip modules."""

from __future__ import annotations

from pathlib import Path

import pytest
from conftest import ScriptMaker

from hddfancontrol_webui import sensors
from hddfancontrol_webui.sensors import (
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
#   titles
# ---------------------------
def titles(output: str, hwmon: list[tuple[str, str]]) -> list[str]:
    """The chips of this output that the page names, with these hwmon chips on the host."""
    return [chip.title for chip in without_driver(detected_chips(output), lambda: hwmon)]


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
    """The kernel may read an unknown chip of another family (the NCT6799D), and a BMC interface is no fan chip: never named."""

    def never() -> list[tuple[str, str]]:
        raise AssertionError("no chip in doubt: /sys is not read")

    nuvoton = unknown_chip("d802", "VIA/Winbond/Nuvoton/Fintek", "290")
    bmc = "Driver `to-be-written':\n  * ISA bus, address 0xca0\n    Chip `IPMI BMC KCS' (confidence: 4)\n"
    smsc = "Trying family `SMSC'...          Yes\nFound unknown non-standard chip with ID 0x28\n"
    known = "Driver `nct6775':\n  * ISA bus, address 0x290\n    Chip `Nuvoton NCT6798D Super IO Sensors' (confidence: 9)\n"
    for output in (nuvoton, bmc, smsc, known, ""):
        assert without_driver(detected_chips(output), never) == []
    # The support request has them all.
    report = SensorReport(state="done", chips=detected_chips(nuvoton + bmc + smsc + known + X470_OUTPUT))
    assert report.describe_chips().splitlines() == [
        "VIA/Winbond/Nuvoton/Fintek (ID 0xd802): unknown chip, maybe at 0x290",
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
        "This kernel has no driver for the fan chip ITE IT8686E: the fans on its connectors cannot be seen or controlled"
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
    assert report.state == "done"


async def test_scan_finds_nothing(fake_sys: Path, make_script: ScriptMaker) -> None:
    """No chip driver is not an error."""
    detect = make_script("sensors-detect", "print('Sorry, no sensors were detected.'); sys.exit(1)")
    lines: list[str] = []
    report = await scan_sensor_modules(lines.append, detect, make_script("modprobe", ""), fake_sys)
    assert report.failed == []
    assert any("found no chip driver" in line for line in lines)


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
