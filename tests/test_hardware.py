"""Drives and hwmon devices read from a fake /sys and /dev."""

from __future__ import annotations

import os
import re
import shutil
from pathlib import Path
from typing import Any

import pytest
from conftest import old_driver, only_shown

from hddfancontrol_webui import hardware as hardware_module
from hddfancontrol_webui.hardware import (
    DriveIo,
    Hardware,
    HwmonDevice,
    PwmOutput,
    TempInput,
    _read,
    _read_int,
    on_i2c,
    stable_chip,
)
from hddfancontrol_webui.settings import is_chip_path


def test_drives(fake_sys: Path, fake_dev: Path) -> None:
    """Whole drives only, grouped by kernel name, model names before wwn/eui names."""
    drives = Hardware(fake_dev, fake_sys).drives()
    assert [d.name for d in drives] == ["nvme0n1", "sda"]
    sda = drives[1]
    assert sda.ids == [
        "/dev/disk/by-id/ata-ST4000VN006-3CW104_ZW627CWW",
        "/dev/disk/by-id/wwn-0x5000c500e0000001",
    ]
    assert sda.model == "ST4000VN006"
    assert sda.size_bytes == 7814037168 * 512
    assert sda.rotational is True
    assert drives[0].ids[0] == "/dev/disk/by-id/nvme-Samsung_980_S64"
    assert drives[0].rotational is False


def test_drives_in_the_order_of_the_kernel(tmp_path: Path) -> None:
    """After sdz comes sdaa, not between sda and sdb, and nvme2n1 before nvme10n1."""
    names = ["nvme0n1", "nvme2n1", "nvme10n1", "sda", "sdb", "sdz", "sdaa", "sdab"]
    by_id = tmp_path / "dev/disk/by-id"
    by_id.mkdir(parents=True)
    for name in sorted(names):
        (tmp_path / "dev" / name).touch()
        (by_id / f"ata-{name}").symlink_to(f"../../{name}")
    assert [drive.name for drive in Hardware(tmp_path / "dev", tmp_path / "sys").drives()] == names


def test_the_name_with_the_model_comes_first(tmp_path: Path) -> None:
    """It is the one that the page shows and that the settings keep, whatever the alphabet says of it."""
    by_id = tmp_path / "dev/disk/by-id"
    by_id.mkdir(parents=True)
    (tmp_path / "dev/nvme0n1").touch()
    names = ["nvme-eui.0025385b", "nvme-nvme.144d-53", "nvme-uuid.c238be55-a1c4", "nvme-xpg_s70_2K1", "nvme-xpg_s70_2K1_1"]
    for name in names:
        (by_id / name).symlink_to("../../nvme0n1")
    drive = Hardware(tmp_path / "dev", tmp_path / "sys").drives()[0]
    assert [path.rsplit("/", 1)[-1] for path in drive.ids] == [*names[3:], *names[:3]]


def test_what_has_a_name_and_is_no_drive(tmp_path: Path) -> None:
    """udev names arrays, LVM and encrypted volumes, optical drives and memory cards too: none has a temperature."""
    by_id = tmp_path / "dev/disk/by-id"
    by_id.mkdir(parents=True)
    links = {
        "md-name-nas:0": "md0",
        "md-uuid-0123:4567:89ab:cdef": "md127",
        "dm-name-pve-root": "dm-0",
        "dm-uuid-CRYPT-LUKS2-0123-luks": "dm-1",
        "ata-HL-DT-ST_DVDRAM_GU90N": "sr0",
        "mmc-SC32G_0x12345678": "mmcblk0",
        "usb-SanDisk_Ultra_Fit_4C53-0:0": "sda",
        "ata-WDC_WD40EFRX_WD-1": "sdaa",
        "lvm-pv-uuid-3Hq0aB-cD1e": "sdaa",
        "wwn-0x50014ee20aaaaaaa": "sdaa",
        "lvm-pv-uuid-4Ir1bC-dE2f": "nvme1n2",
        "nvme-Samsung_980_S64": "nvme1n2",
    }
    for link, name in links.items():
        (tmp_path / "dev" / name).touch()
        (by_id / link).symlink_to(f"../../{name}")
    for full in (True, False):
        drives = Hardware(tmp_path / "dev", tmp_path / "sys").drives(full)
        names = {drive.name: [path.rsplit("/", 1)[-1] for path in drive.ids] for drive in drives}
        assert names == {
            "nvme1n2": ["nvme-Samsung_980_S64", "lvm-pv-uuid-4Ir1bC-dE2f"],
            "sda": ["usb-SanDisk_Ultra_Fit_4C53-0:0"],
            "sdaa": ["ata-WDC_WD40EFRX_WD-1", "wwn-0x50014ee20aaaaaaa", "lvm-pv-uuid-3Hq0aB-cD1e"],
        }


def test_hwmons(fake_sys: Path, fake_dev: Path) -> None:
    """PWM outputs with their fan speed, temperatures in °C, natural order."""
    hardware = Hardware(fake_dev, fake_sys)
    devices = hardware.hwmons()
    assert [d.hwmon for d in devices] == ["hwmon2", "hwmon10"]
    chip = devices[0]
    assert chip.name == "nct6798"
    assert [(p.path, p.value, p.enable, p.rpm) for p in chip.pwms] == [
        ("/sys/class/hwmon/hwmon2/pwm1", 128, 5, 812),
        ("/sys/class/hwmon/hwmon2/pwm2", 255, 1, None),
    ]
    assert [(t.label, t.celsius) for t in chip.temps] == [("SYSTIN", 41.5), ("temp2", 38.0)]
    assert devices[1].pwms == []
    assert hardware.pwm_paths() == {"/sys/class/hwmon/hwmon2/pwm1", "/sys/class/hwmon/hwmon2/pwm2"}
    assert hardware.temp_paths() == {
        "/sys/class/hwmon/hwmon2/temp1_input",
        "/sys/class/hwmon/hwmon2/temp2_input",
        "/sys/class/hwmon/hwmon10/temp1_input",
    }
    assert hardware.exists("/sys/class/hwmon/hwmon2/temp1_input") and not hardware.exists(
        "/sys/class/hwmon/hwmon2/temp9_input"
    )
    snapshot = hardware.snapshot()
    assert snapshot["drives"][1]["name"] == "sda"
    assert snapshot["hwmons"][0]["pwms"][0]["rpm"] == 812


def test_missing_trees(tmp_path: Path) -> None:
    """A host without hwmon or by-id gives empty lists."""
    hardware = Hardware(tmp_path / "dev", tmp_path / "sys")
    assert hardware.drives() == []
    assert hardware.hwmons() == []
    assert hardware.temp_paths() == set() and not hardware.exists("/sys/class/hwmon/hwmon2/temp1_input")


def test_unreadable_values(fake_sys: Path, fake_dev: Path) -> None:
    """Garbage in a sysfs file reads as unknown."""
    (fake_sys / "class" / "hwmon" / "hwmon2" / "fan1_input").write_text("n/a\n")
    pwm = Hardware(fake_dev, fake_sys).hwmons()[0].pwms[0]
    assert pwm.rpm is None


def test_read_only(fake_sys: Path, fake_dev: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A writable /sys is not read only; a read-only mount or a missing tree is."""
    assert Hardware(fake_dev, fake_sys).read_only() is False
    assert Hardware(fake_dev, tmp_path / "missing").read_only() is True

    class Mount:
        f_flag = os.ST_RDONLY

    monkeypatch.setattr(os, "statvfs", lambda _: Mount())
    assert Hardware(fake_dev, fake_sys).read_only() is True


def test_chip_and_locate(fake_sys: Path, fake_dev: Path) -> None:
    """A PWM file is found again on its chip after the hwmon number changed."""
    hardware = Hardware(fake_dev, fake_sys)
    chip = "/sys/devices/platform/nct6775.656"
    assert hardware.chip_of("/sys/class/hwmon/hwmon2/pwm1") == chip
    assert hardware.chip_of("/sys/class/hwmon/hwmon10/temp1_input") is None  # no device link
    assert hardware.locate("/sys/class/hwmon/hwmon2/pwm1", chip) == "/sys/class/hwmon/hwmon2/pwm1"
    (fake_sys / "class/hwmon/hwmon2").rename(fake_sys / "class/hwmon/hwmon7")
    assert hardware.locate("/sys/class/hwmon/hwmon2/pwm1", chip) == "/sys/class/hwmon/hwmon7/pwm1"
    assert hardware.locate("/sys/class/hwmon/hwmon2/pwm9", chip) is None
    assert hardware.locate("/sys/class/hwmon/hwmon2/pwm1", "/sys/devices/platform/it87.552") is None
    (fake_sys / "class/hwmon/hwmon7").rename(fake_sys / "class/hwmon/hwmon2")
    assert Hardware(fake_dev, fake_sys / "missing").locate("/sys/class/hwmon/hwmon2/pwm1", chip) is None


def add_nvme(sys_root: Path, number: int, address: str, controller: str) -> str:
    """Add the hwmon folder of an NVMe controller on this PCI address to the fake /sys; return its chip path."""
    device = sys_root / "devices" / "pci0000:00" / address / "nvme" / controller
    device.mkdir(parents=True, exist_ok=True)
    folder = sys_root / "class" / "hwmon" / f"hwmon{number}"
    folder.mkdir()
    (folder / "name").write_text("nvme\n")
    (folder / "temp1_input").write_text("35000\n")
    (folder / "device").symlink_to(device)
    return f"/sys/devices/pci0000:00/{address}/nvme/{controller}"


def test_locate_finds_an_nvme_controller_under_another_number(fake_sys: Path, fake_dev: Path) -> None:
    """The sensor of an NVMe drive is found by the PCI address of the drive: nvme0 and nvme1 change places at a boot.

    Here each hwmon number follows its controller, so the old path of one
    drive is the input of the other.
    """
    hardware = Hardware(fake_dev, fake_sys)
    first, second = "/sys/class/hwmon/hwmon0/temp1_input", "/sys/class/hwmon/hwmon1/temp1_input"
    # As saved at a boot where the drive at 01:00.0 was nvme0 (hwmon0), and the one at 05:00.0 nvme1 (hwmon1).
    one = "/sys/devices/pci0000:00/0000:01:00.0/nvme/nvme0"
    two = "/sys/devices/pci0000:00/0000:05:00.0/nvme/nvme1"
    # This boot they answered the other way round.
    assert add_nvme(fake_sys, 0, "0000:05:00.0", "nvme0") != two
    assert add_nvme(fake_sys, 1, "0000:01:00.0", "nvme1") != one
    assert hardware.locate(first, one) == second and hardware.locate(first, two) == first
    assert hardware.locate(second, one) == second and hardware.locate(second, two) == first
    # Only that file, and only on that device: a drive that is not there is gone.
    assert hardware.locate("/sys/class/hwmon/hwmon0/temp3_input", one) is None
    assert hardware.locate(first, "/sys/devices/pci0000:00/0000:09:00.0/nvme/nvme0") is None
    # Only the number of the controller is left out, and only at the end of the path.
    assert hardware.locate(first, "/sys/devices/pci0000:00/0000:01:00.0/nvme/other") is None
    assert hardware.locate(first, "/sys/devices/pci0000:00/0000:01:00.0/nvme/nvme0/hwmon") is None
    assert hardware.locate(first, "/sys/devices/pci0000:00/0000:01:00.0") is None
    # A chip that is no NVMe controller is found by its whole path, as ever.
    assert hardware.locate("/sys/class/hwmon/hwmon2/temp1_input", "/sys/devices/platform/nct6775.657") is None
    # Two controllers on one device (never seen): neither is taken for the one saved, but each is found by its own path.
    twin = add_nvme(fake_sys, 4, "0000:01:00.0", "nvme7")
    assert hardware.locate(first, one) is None
    assert hardware.locate(first, twin) == "/sys/class/hwmon/hwmon4/temp1_input"


@pytest.mark.parametrize(
    "path",
    [
        "/sys/devices/platform/nct6775.656",
        "/sys/devices/pci0000:00/0000:00:18.3",
        "/sys/devices/pci0000:00/0000:00:14.0/i2c-1/1-002e",
        "/sys/devices/pci0000:00/0000:01:00.0/nvme/nvme0",
        "/sys/devices/pci0000:00/0000:00:14.0/usb1/1-9/1-9:1.0",
        "/sys/devices/pci0000:00/0000:00:14.0/usb1/1-9/1-9:1.0/0003:1B1C:0C10.0005/power_supply",
    ],
)
def test_only_an_hid_device_has_a_number_to_leave_out(path: str) -> None:
    """Every other chip, on which the fans of most hosts are, is known by its whole path."""
    assert stable_chip(path) == path


def test_a_fan_controller_on_usb_is_known_by_its_port(fake_sys: Path, fake_dev: Path, tmp_path: Path) -> None:
    """The kernel counts its HID devices, keyboards too, in the order in which they come: the number is another at many boots.

    The fans of such a controller were missing then, and ran without control until they were chosen again.
    """
    hardware = Hardware(fake_dev, fake_sys)
    hwmon, usb = fake_sys / "class" / "hwmon", fake_sys / "devices/pci0000:00/0000:00:14.0/usb1"

    def plug(number: int, port: str, device: str) -> None:
        """A controller on this port, with this name and the files of the fake chip, under a hwmon number."""
        folder = hwmon / f"hwmon{number}"
        shutil.copytree(hwmon / "hwmon2", folder, symlinks=True)
        (folder / "device").unlink()
        (usb / port / f"{port}:1.0" / device).mkdir(parents=True)
        (folder / "device").symlink_to(usb / port / f"{port}:1.0" / device)

    def chip(port: str, name: str = "0003:1B1C:0C10") -> str:
        """What is kept of it."""
        return f"/sys/devices/pci0000:00/0000:00:14.0/usb1/{port}/{port}:1.0/{name}"

    plug(3, "1-9", "0003:1B1C:0C10.0005")
    plug(4, "1-4", "0003:1B1C:0C10.0006")
    three, four = (f"/sys/class/hwmon/hwmon{number}/pwm1" for number in (3, 4))
    assert [hardware.chip_of(path) for path in (three, four)] == [chip("1-9"), chip("1-4")]
    # Another boot: the two answer the other way round, after a keyboard.
    for number in (3, 4):
        shutil.rmtree(hwmon / f"hwmon{number}")
    shutil.rmtree(usb)
    plug(3, "1-4", "0003:1B1C:0C10.0002")
    plug(4, "1-9", "0003:1B1C:0C10.10003")  # past 65535 it is longer
    assert hardware.locate(three, chip("1-9")) == four and hardware.locate(four, chip("1-4")) == three
    # Another product at that port, or the same one at another, is not that chip.
    assert hardware.locate(three, chip("1-9", "0003:1E71:2019")) is None and hardware.locate(three, chip("1-2")) is None


def add_i2c(sys_root: Path, number: int, bus: int, device: str = "0000:00:1f.4", address: str = "002e", name: str = "") -> str:
    """Add a fan chip on this I2C bus of a device, with the files of the fake one, under a hwmon number; return its path."""
    place = f"devices/pci0000:00/{device}/i2c-{bus}/{bus}-{address}"
    (sys_root / place).mkdir(parents=True)
    (sys_root / place).with_name("name").write_text(f"{name}\n")
    folder = sys_root / "class" / "hwmon" / f"hwmon{number}"
    shutil.copytree(sys_root / "class" / "hwmon" / "hwmon2", folder, symlinks=True)
    (folder / "device").unlink()
    (folder / "device").symlink_to(sys_root / place)
    return f"/sys/{place}"


def test_a_chip_on_an_i2c_bus_is_found_under_another_number(fake_sys: Path, fake_dev: Path) -> None:
    """The kernel counts the buses in the order in which their drivers come: one more graphics card, and it is another."""
    hardware = Hardware(fake_dev, fake_sys)
    (fake_sys / "class/hwmon/hwmon1").mkdir()  # one of no device at all comes first
    (fake_sys / "class/hwmon/hwmon1/pwm1").write_text("90\n")
    chip = add_i2c(fake_sys, 3, 7)
    device = chip.removesuffix("/i2c-7/7-002e")
    before, path = f"{device}/i2c-0/0-002e", "/sys/class/hwmon/hwmon3/pwm1"
    assert hardware.locate(path, chip) == hardware.locate(path, before) == path
    assert hardware.locate("/sys/class/hwmon/hwmon9/pwm1", before) == path  # its hwmon number is another one too
    assert hardware.kept_as(path, before) == before  # for an older release, which finds it at the next boot with this number
    # Only on that device, at that address, and with that file.
    for other in (f"{device}/i2c-0/0-002f", f"{device}5/i2c-0/0-002e", f"{device}/i2c-0/1-002e", f"{before}/hwmon", device):
        assert hardware.locate(path, other) is None, other
    assert hardware.locate("/sys/class/hwmon/hwmon3/pwm9", before) is None
    # With two buses on the device, that address may be another chip's: none is taken for the one saved.
    second = add_i2c(fake_sys, 4, 8)
    assert hardware.locate(path, before) is None
    assert [hardware.locate(path, one) for one in (chip, second)] == [path, "/sys/class/hwmon/hwmon4/pwm1"]
    shutil.rmtree(fake_sys / "class/hwmon/hwmon3")
    assert hardware.locate(path, before) is hardware.locate(path, chip) is None


def test_a_chip_on_one_of_several_i2c_buses_is_known_by_its_name(fake_sys: Path, fake_dev: Path) -> None:
    """The controller of AMD processors has a bus for each of its ports: on another one the same address is another chip's."""
    hardware, device, hwmon = Hardware(fake_dev, fake_sys), "0000:00:14.0", fake_sys / "class/hwmon"
    controller = fake_sys / "devices/pci0000:00" / device
    names = [f"SMBus PIIX4 adapter port {port} at 0b00" for port in (0, 2)]
    chips = [f"/sys/devices/pci0000:00/{device}/i2c-SMBus_PIIX4_adapter_port_{port}_at_0b00/002e" for port in (0, 2)]
    three, four = paths = [f"/sys/class/hwmon/hwmon{number}/pwm1" for number in (3, 4)]

    def boot(*buses: int) -> list[str]:
        """A boot that gives the two buses these numbers; return the chips with them, as 0.19.1 and older kept them."""
        for folder in (controller, hwmon / "hwmon3", hwmon / "hwmon4"):
            shutil.rmtree(folder, ignore_errors=True)
        return [
            add_i2c(fake_sys, number, bus, device, name=names[number - 3]) for number, bus in zip((3, 4), buses, strict=True)
        ]

    numbered = boot(1, 2)
    assert [hardware.chip_of(path) for path in paths] == chips and all(map(is_chip_path, chips))
    assert [hardware.locate(four, chip) for chip in (*chips, *numbered)] == [*paths, *paths]
    assert [hardware.kept_as(path, chip) for path, chip in zip(paths, numbered, strict=True)] == chips  # from then on
    for buses in ((2, 1), (5, 6)):  # the number of each is the other's, then one that neither had
        boot(*buses)
        assert [hardware.locate(four, chip) for chip in chips] == paths and hardware.kept_as(three, chips[0]) == chips[0]
    assert [hardware.locate(path, chip) for path, chip in zip(paths, numbered, strict=True)] == [None, None]
    # One that goes is missing, whatever is at its address on the other bus; also when that bus is the only one left.
    shutil.rmtree(hwmon / "hwmon3")
    assert [hardware.locate(three, chip) for chip in chips] == [None, four]
    shutil.rmtree(controller / "i2c-5")
    assert [hardware.locate(three, chip) for chip in chips] == [None, four]
    assert hardware.chip_of(four) == f"/sys/devices/pci0000:00/{device}/i2c-6/6-002e"  # with one, as ever


def test_a_sensor_on_a_busy_bus_is_looked_at_again(fake_sys: Path, fake_dev: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """One error is no sensor that is gone: every fan would go to full speed for it until the next look."""
    waits: list[float] = []
    monkeypatch.setattr(hardware_module.time, "sleep", waits.append)
    hardware, answers = Hardware(fake_dev, fake_sys), [None, "41000", None, None, None, "-3000", "41000"]
    monkeypatch.setattr(hardware_module, "_read", lambda path: answers.pop(0))
    assert [hardware.measurable("/sys/class/hwmon/hwmon3/temp1_input") for _ in range(3)] == [True, False, False]
    assert answers == ["41000"]  # a temperature below zero is an answer
    assert waits == [hardware_module.PAUSE_S] * 3  # one before the second try that worked, two between the three that did not


@pytest.mark.parametrize(
    ("chip", "shared"),
    [
        ("/sys/devices/pci0000:00/0000:00:1f.4/i2c-1/1-002e", True),
        ("/sys/devices/pci0000:00/0000:00:14.0/i2c-SMBus_PIIX4_adapter_port_0_at_0b00/002f", True),
        ("/sys/devices/platform/nct6775.656", False),
        ("/sys/devices/pci0000:00/0000:00:14.0/usb1/1-9/1-9:1.0/0003:1B1C:0C10", False),
        (None, False),
    ],
)
def test_which_chips_share_their_bus(chip: str | None, shared: bool) -> None:
    """Those on I2C, by the number of the bus or by its name."""
    assert on_i2c(chip) is shared


@pytest.mark.parametrize("names", [("", ""), ("DDI A", "DDI/A"), ("SMBus", "")])
def test_an_i2c_bus_without_a_name_of_its_own_has_its_number(fake_sys: Path, fake_dev: Path, names: tuple[str, str]) -> None:
    """Nothing tells two buses of one device apart then: a chip whose bus gets another number is missing."""
    hardware, path = Hardware(fake_dev, fake_sys), "/sys/class/hwmon/hwmon3/pwm1"
    add_i2c(fake_sys, 4, 8, name=names[0])
    chip = add_i2c(fake_sys, 3, 7, name=names[1])
    assert hardware.chip_of(path) == hardware.kept_as(path, chip) == chip and hardware.locate(path, chip) == path
    assert hardware.locate(path, chip.replace("i2c-7/7-", "i2c-5/5-")) is None


def test_drive_connection(tmp_path: Path) -> None:
    """The bus, the controller driver and the NVMe link come from the place of the drive in sysfs."""
    sys_root = tmp_path / "sys"
    dev_root = tmp_path / "dev"
    by_id = dev_root / "disk" / "by-id"
    by_id.mkdir(parents=True)
    drivers = sys_root / "bus" / "pci" / "drivers"
    places = {
        "sda": ("0000:00:17.0", "ahci", "ata3/host2/target2:0:0/2:0:0:0/block/sda"),
        "sdb": ("0000:01:00.0", "mpt3sas", "host0/port-0:0/end_device-0:0/target0:0:0/0:0:0:0/block/sdb"),
        "sdc": ("0000:00:14.0", "xhci_hcd", "usb2/2-1/2-1:1.0/host6/target6:0:0/6:0:0:0/block/sdc"),
        "sdd": ("0000:01:00.0", "mpt3sas", "host0/port-0:1/end_device-0:1/target0:0:1/0:0:1:0/block/sdd"),
        "sde": ("0000:03:00.0", "megaraid_sas", "host7/target7:2:0/7:2:0:0/block/sde"),
        "sdf": ("0000:00:0e.0/pci10000:e0/10000:e0:17.0", "ahci", "ata9/host8/target8:0:0/8:0:0:0/block/sdf"),
        "nvme0n1": ("0000:02:00.0", "nvme", "nvme/nvme0/nvme0n1"),
    }
    for name, (address, driver, rest) in places.items():
        pci = sys_root / "devices" / "pci0000:00" / address
        place = pci / rest
        place.mkdir(parents=True)
        (drivers / driver).mkdir(parents=True, exist_ok=True)
        if not (pci / "driver").exists():
            (pci / "driver").symlink_to(drivers / driver)
        (sys_root / "class" / "block").mkdir(parents=True, exist_ok=True)
        (sys_root / "class" / "block" / name).symlink_to(place)
        (dev_root / name).write_text("")
        (by_id / f"id-{name}").symlink_to(f"../../{name}")
    nvme = sys_root / "devices" / "pci0000:00" / "0000:02:00.0"
    (nvme / "current_link_speed").write_text("8.0 GT/s PCIe\n")
    (nvme / "current_link_width").write_text("4\n")
    (nvme / "nvme" / "nvme0" / "nvme0n1" / "device").symlink_to(nvme / "nvme" / "nvme0")
    (nvme / "nvme" / "nvme0" / "device").symlink_to(nvme)
    # Two that can have more than one path: under their subsystem, with a link to each controller; the second has lost its own.
    for name, addresses in {"nvme10n1": ("0000:04:00.0", "0000:05:00.0"), "nvme11n1": ()}.items():
        subsystem = sys_root / "devices/virtual/nvme-subsystem" / f"nvme-subsys{name[4:6]}"
        (subsystem / name).mkdir(parents=True)
        (subsystem / name / "device").symlink_to(subsystem)
        for number, address in enumerate(addresses, 9):  # nvme9 and nvme10: the first as people count
            pci = sys_root / "devices/pci0000:00" / address
            (pci / "nvme" / f"nvme{number}").mkdir(parents=True)
            (pci / "nvme" / f"nvme{number}" / "device").symlink_to(pci)
            (pci / "driver").symlink_to(drivers / "nvme")
            (pci / "current_link_speed").write_text(f"{number}.0 GT/s PCIe\n")
            (pci / "current_link_width").write_text("4\n")
            (subsystem / f"nvme{number}").symlink_to(pci / "nvme" / f"nvme{number}")
        (sys_root / "class" / "block" / name).symlink_to(subsystem / name)
        (dev_root / name).write_text("")
        (by_id / f"id-{name}").symlink_to(f"../../{name}")
    drives = {d.name: (d.bus, d.controller, d.link) for d in Hardware(dev_root, sys_root).drives()}
    assert drives == {
        "sda": ("sata", "ahci", ""),
        "sdb": ("sas", "mpt3sas", ""),
        "sdc": ("usb", "xhci_hcd", ""),
        "sdd": ("sas", "mpt3sas", ""),
        "sde": ("", "megaraid_sas", ""),
        "sdf": ("sata", "ahci", ""),
        "nvme0n1": ("nvme", "nvme", "8.0 GT/s PCIe x4"),
        "nvme10n1": ("nvme", "nvme", "9.0 GT/s PCIe x4"),
        "nvme11n1": ("nvme", "", ""),
    }
    # Those that speak SCSI themselves: not a SATA drive on the same controller, nor one behind a USB bridge.
    for name, vendor in {
        "sda": "ATA     ",
        "sdb": "SEAGATE ",
        "sdc": "WD      ",
        "sdd": "ATA     ",
        "sde": "HGST    ",
    }.items():
        device = (sys_root / "class" / "block" / name).resolve() / "device"
        device.mkdir()
        (device / "vendor").write_text(f"{vendor}\n")
    paths = [f"/dev/disk/by-id/id-{name}" for name in places]
    hardware = Hardware(dev_root, sys_root)
    sas = hardware.sas_drives([*paths, "/dev/sdb", "/dev/disk/by-id/gone", "ata"])
    assert sas == {"/dev/disk/by-id/id-sdb", "/dev/sdb", "/dev/disk/by-id/id-sde"}
    assert [drive.name for drive in hardware.drives() if drive.scsi] == ["sdb", "sde"]  # for the guided setup


def test_kernel_names(fake_sys: Path, fake_dev: Path) -> None:
    """Stable names of whole drives and /dev/sdX lead to the kernel name; partitions do not count."""
    names = Hardware(fake_dev, fake_sys).kernel_names()
    assert names["/dev/disk/by-id/ata-ST4000VN006-3CW104_ZW627CWW"] == "sda"
    assert names["/dev/sda"] == "sda" and names["/dev/disk/by-id/nvme-eui.002538"] == "nvme0n1"
    assert not any("part" in key for key in names)
    assert Hardware(fake_dev / "none", fake_sys).kernel_names() == {}


def test_which_disk_a_name_leads_to(fake_sys: Path, fake_dev: Path) -> None:
    """A drive that is back has another number, and maybe another name; one that is gone has neither."""
    hardware, name = Hardware(fake_dev, fake_sys), "/dev/disk/by-id/wwn-0x5000c500e0000001"
    assert hardware.node(name) == hardware.node("/dev/sda") == "sda"
    assert hardware.disk_number("sda") == ""  # before Linux 5.15
    (fake_sys / "class/block/sda/diskseq").write_text("7\n")
    assert hardware.disk_number("sda") == "7" and hardware.disk_number("sdz") is None
    (fake_dev / "sda").unlink()
    assert hardware.node(name) == ""


def test_drive_io(fake_sys: Path, fake_dev: Path) -> None:
    """The I/O counters of a drive come from its stat file; a missing or bad file gives none."""
    block = fake_sys / "class" / "block"
    (block / "sda" / "stat").write_text("  4012 10 821344 900 2210 5 409600 3100 2 15230 4000 0 0 0 0 0 0\n")
    drives = {d.name: d for d in Hardware(fake_dev, fake_sys).drives()}
    assert drives["sda"].io == DriveIo(busy_ms=15230, read_sectors=821344, write_sectors=409600, in_flight=2)
    assert drives["nvme0n1"].io is None
    name, hardware = "/dev/disk/by-id/ata-ST4000VN006-3CW104_ZW627CWW", Hardware(fake_dev, fake_sys)
    assert hardware.sectors(name) == hardware.sectors("/dev/sda") == 821344 + 409600
    assert hardware.sectors("/dev/nvme0n1") is None and hardware.sectors("/dev/disk/by-id/ata-Gone") is None
    (block / "sda" / "stat").write_text("1 2 3\n")
    assert Hardware(fake_dev, fake_sys).drives()[1].io is None and hardware.sectors(name) is None
    (block / "sda" / "stat").write_text("a b c d e f g h i j\n")
    assert Hardware(fake_dev, fake_sys).drives()[1].io is None


def test_cpu(fake_sys: Path, fake_dev: Path, tmp_path: Path) -> None:
    """Time counters and processors from /proc/stat, the load average, the hottest package."""
    proc = tmp_path / "proc"
    proc.mkdir()
    (proc / "stat").write_text(
        "cpu  100 5 50 800 20 3 2 0 7 0\ncpu0 50 2 25 400 10 1 1 0 0 0\ncpu1 50 3 25 400 10 2 1 0 0 0\nintr 1 2 3\n"
    )
    (proc / "loadavg").write_text("0.52 0.40 0.31 2/301 4242\n")
    cpu = Hardware(fake_dev, fake_sys, proc).cpu()
    assert (cpu.count, cpu.total, cpu.busy, cpu.load) == (2, 980, 160, [0.52, 0.40, 0.31])
    # The fake host has a fan chip and acpitz only: no processor temperature.
    assert (cpu.temp, cpu.temp_path) == (None, "")
    snapshot = Hardware(fake_dev, fake_sys, proc).snapshot()
    assert snapshot["cpu"]["busy"] == 160 and isinstance(snapshot["clock"], float)

    assert Hardware(fake_dev, fake_sys, proc).cpu_temp() is None
    chip = fake_sys / "class" / "hwmon" / "hwmon7"
    chip.mkdir()
    (chip / "name").write_text("coretemp\n")
    (chip / "temp1_label").write_text("Package id 0\n")
    (chip / "temp1_input").write_text("52000\n")
    (chip / "temp2_label").write_text("Core 0\n")
    (chip / "temp2_input").write_text("70000\n")
    assert Hardware(fake_dev, fake_sys, proc).cpu_temp() == 52.0
    assert Hardware(fake_dev, tmp_path / "nothing", proc).cpu_temp() is None

    empty = Hardware(fake_dev, fake_sys, tmp_path / "none").cpu()
    assert (empty.count, empty.total, empty.busy, empty.load) == (0, None, None, [])
    (proc / "stat").write_text("cpu  1 x 3\n")
    (proc / "loadavg").write_text("busy\n")
    bad = Hardware(fake_dev, fake_sys, proc).cpu()
    assert (bad.total, bad.load) == (None, [])


def test_a_host_with_a_processor_chip(fake_sys: Path, fake_dev: Path) -> None:
    """Its temperature is that of the package, from the chips read just now or from those that the caller has."""
    package = fake_sys / "class/hwmon/hwmon6"
    package.mkdir()
    for name, text in {"name": "coretemp", "temp1_input": "52000", "temp1_label": "Package id 0"}.items():
        (package / name).write_text(text + "\n")
    hardware = Hardware(fake_dev, fake_sys)
    for cpu in (hardware.cpu(), hardware.cpu(hardware.hwmons())):
        assert (cpu.temp, cpu.temp_path) == (52.0, "/sys/class/hwmon/hwmon6/temp1_input")


def test_cpu_temperature() -> None:
    """The package input of each processor chip, the hottest of them; Tdie before Tctl."""

    def chip(name: str, *temps: tuple[str, float | None]) -> HwmonDevice:
        number = len(name)
        inputs = [
            TempInput(f"/sys/class/hwmon/hwmon{number}/temp{i}_input", label, value)
            for i, (label, value) in enumerate(temps, 1)
        ]
        return HwmonDevice(hwmon=f"hwmon{number}", name=name, temps=inputs)

    pick = Hardware._cpu_temp
    intel = chip("coretemp", ("Core 0", 70.0), ("Package id 0", 55.0))
    assert pick([intel]) == (55.0, "/sys/class/hwmon/hwmon8/temp2_input")
    two = chip("coretemp", ("Package id 0", 51.0), ("Package id 1", 58.0))
    assert pick([two])[0] == 58.0
    amd = chip("k10temp", ("Tctl", 72.0), ("Tdie", 62.0), ("Tccd1", 64.0))
    assert pick([amd])[0] == 62.0
    assert pick([chip("k10temp", ("Tctl", 48.0), ("Tccd1", 50.0))])[0] == 48.0
    assert pick([chip("cpu_thermal", ("temp1", 47.2))])[0] == 47.2
    assert pick([chip("coretemp", ("Core 0", None), ("Core 1", 44.0))])[0] == 44.0
    assert pick([chip("acpitz", ("temp1", 30.0)), chip("nct6798", ("CPUTIN", 40.0))]) == (None, "")


def test_report(fake_sys: Path, fake_dev: Path, tmp_path: Path) -> None:
    """The support report: board names, chips with their files, the usual modules, drives; never a serial."""
    dmi = fake_sys / "class" / "dmi" / "id"
    dmi.mkdir(parents=True)
    for name, value in {
        "sys_vendor": "Dell Inc.",
        "product_name": "PowerEdge R730xd",
        "product_serial": "SECRET1",
        "board_serial": "SECRET2",
    }.items():
        (dmi / name).write_text(value + "\n")
    proc = tmp_path / "proc"
    proc.mkdir()
    (proc / "modules").write_text("nct6775 45056 0 - Live 0x0\nzfs 6000000 1 - Live 0x0\nipmi_si 90000 0 - Live 0x0\n")
    (fake_sys / "class/hwmon/hwmon5").write_text("a chip whose files cannot be listed\n")
    report = Hardware(fake_dev, fake_sys, proc).report()
    assert "SECRET" not in report
    chips = [
        "hwmon2 nct6798: fan1_input pwm1 pwm2 temp1_input temp2_input",
        "hwmon5 : ",
        "hwmon10 acpitz: temp1_input",
    ]
    assert "\n".join(["== hwmon", *chips, "== modules"]) in report
    assert "== drives\nnvme0n1 nvme Samsung 980\nsda - ST4000VN006\n== bmc" in report
    assert "sys_vendor: Dell Inc.\nproduct_name: PowerEdge R730xd\nboard_vendor: \n" in report
    assert "== modules\nnct6775 ipmi_si\n" in report
    assert "pwm1" in report and "== drives\n" in report and report.endswith("== bmc\nno /dev/ipmi0")
    (fake_dev / "ipmi0").write_text("")
    (proc / "modules").write_text("zfs 1 0\n")
    report = Hardware(fake_dev, tmp_path / "nothing", proc).report()
    assert "== hwmon\n== modules\nnone of the usual ones" in report and report.endswith("/dev/ipmi0")


def test_board_vendor(fake_sys: Path, fake_dev: Path) -> None:
    """The maker of the motherboard from its DMI data, or nothing."""
    assert Hardware(fake_dev, fake_sys).board_vendor() == ""
    (fake_sys / "class" / "dmi" / "id").mkdir(parents=True)
    (fake_sys / "class" / "dmi" / "id" / "board_vendor").write_text("Gigabyte Technology Co., Ltd.\n")
    assert Hardware(fake_dev, fake_sys).board_vendor() == "Gigabyte Technology Co., Ltd."


def test_hwmon_chips(fake_sys: Path, fake_dev: Path, tmp_path: Path) -> None:
    """Every chip with the name of its device, which holds the address of a Super I/O chip; "" without a device."""
    assert sorted(Hardware(fake_dev, fake_sys).hwmon_chips()) == [("acpitz", ""), ("nct6798", "nct6775.656")]
    assert Hardware(fake_dev, tmp_path / "nothing").hwmon_chips() == []


def test_read_rules(tmp_path: Path) -> None:
    """_read strips spaces, turns \\r\\n and \\r into \\n, replaces bad UTF-8, reads big files whole; None when it cannot."""
    sample = tmp_path / "sample"
    sample.write_bytes(b"  one\r\ntwo\rthree\n\t")
    assert _read(sample) == "one\ntwo\nthree"
    sample.write_bytes(b"caf\xe9 \xff\n")
    assert _read(sample) == "caf� �"
    big = "".join(f"{n:07d}\n" for n in range(30000))  # 240 000 bytes, many reads of a block
    sample.write_text(big)
    assert _read(sample) == big.strip()
    sample.write_bytes(b"")
    assert _read(sample) == ""
    sample.write_bytes(b" \n\n")
    assert _read(sample) == ""
    assert _read(tmp_path / "missing") is None
    assert _read(tmp_path) is None
    sample.write_text(" -42 \n")
    assert _read_int(sample) == -42
    handles = len(os.listdir("/proc/self/fd"))
    for _ in range(100):  # the monitor reads some hundreds every minute
        _read(sample)
    assert len(os.listdir("/proc/self/fd")) == handles
    sample.write_text("n/a\n")
    assert _read_int(sample) is None
    sample.write_text("")
    assert _read_int(sample) is None
    assert _read_int(tmp_path / "missing") is None


def test_hwmon_shapes(tmp_path: Path, fake_sys: Path, fake_dev: Path) -> None:
    """A hwmon reached through a link, one that is a file, a chip without a name, stray entries, a negative temperature."""
    base = fake_sys / "class" / "hwmon"
    linked = fake_sys / "devices" / "platform" / "it87.2608" / "hwmon" / "hwmon3"
    linked.mkdir(parents=True)
    for name, value in {"pwm1": "90", "fan1_input": "1500", "temp3_input": "-5000"}.items():
        (linked / name).write_text(value + "\n")
    for stray in ("uevent", "temp1_max", "fan2_input", "pwm1_mode", "pwmx", "temp_input"):
        (linked / stray).write_text("1\n")
    (linked / "power").mkdir()
    (base / "hwmon3").symlink_to(linked)
    (base / "hwmon5").write_text("not a folder\n")
    (base / "other").mkdir()
    devices = Hardware(fake_dev, fake_sys).hwmons()
    assert [d.hwmon for d in devices] == ["hwmon2", "hwmon3", "hwmon5", "hwmon10"]
    chip = devices[1]
    assert chip == HwmonDevice(
        hwmon="hwmon3",
        name="",
        pwms=[PwmOutput(path="/sys/class/hwmon/hwmon3/pwm1", value=90, enable=None, rpm=1500)],
        temps=[TempInput(path="/sys/class/hwmon/hwmon3/temp3_input", label="temp3", celsius=-5.0)],
    )
    assert devices[2] == HwmonDevice(hwmon="hwmon5", name="")


def test_drivetemp_is_listed_never_read(fake_sys: Path, fake_dev: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A drivetemp chip keeps its inputs and labels, but its temperature files are never opened: each read reaches the drive."""
    chip = fake_sys / "class" / "hwmon" / "hwmon4"
    chip.mkdir()
    for name, value in {"name": "drivetemp", "temp1_input": "35000", "temp1_lowest": "20000"}.items():
        (chip / name).write_text(value + "\n")
    opened: list[str] = []
    real_open = hardware_module.os.open

    def watched(path: Any, flags: int, *args: Any) -> int:
        opened.append(str(path))
        return real_open(path, flags, *args)

    monkeypatch.setattr(hardware_module.os, "open", watched)
    hardware = Hardware(fake_dev, fake_sys)
    for read in (hardware.hwmons, hardware.snapshot, hardware.pwm_paths, hardware.cpu):
        read()
    device = next(d for d in hardware.hwmons() if d.hwmon == "hwmon4")
    assert device == HwmonDevice(
        hwmon="hwmon4",
        name="drivetemp",
        temps=[TempInput(path="/sys/class/hwmon/hwmon4/temp1_input", label="temp1", celsius=None)],
    )
    # The values the kernel asks the drive for; name and labels are the driver's own.
    assert not [path for path in opened if path.startswith(str(chip)) and re.search(r"/temp\d+_(input|lowest|highest)$", path)]
    assert any(path == f"{fake_sys}/class/hwmon/hwmon2/temp1_input" for path in opened)


def test_an_output_that_its_driver_only_shows(fake_sys: Path, fake_dev: Path) -> None:
    """Nobody may write it, by the mode of its file: what nct6683 does on most motherboards, and sysfs tells root so too."""
    chip, hardware = fake_sys / "class/hwmon/hwmon2", Hardware(fake_dev, fake_sys)
    only_shown(chip / "pwm1")
    [device] = [device for device in hardware.hwmons() if device.pwms]
    assert [(pwm.path, pwm.value, pwm.read_only) for pwm in device.pwms] == [
        ("/sys/class/hwmon/hwmon2/pwm1", 128, True),
        ("/sys/class/hwmon/hwmon2/pwm2", 255, False),
    ]
    assert hardware.pwm_paths() == {"/sys/class/hwmon/hwmon2/pwm1", "/sys/class/hwmon/hwmon2/pwm2"}
    shown = [hardware.only_shown(f"/sys/class/hwmon/{output}") for output in ("hwmon2/pwm1", "hwmon2/pwm2", "hwmon9/pwm1")]
    assert shown == [True, False, False]


@pytest.mark.parametrize("locked", [False, True])
def test_an_output_that_takes_a_value_only_in_manual_mode(fake_sys: Path, fake_dev: Path, locked: bool) -> None:
    """dme1737 and f71805f open pwmN once pwmN_enable says manual: the fan can be set. Not on a chip that the BIOS has locked."""
    chip, hardware = fake_sys / "class/hwmon/hwmon2", Hardware(fake_dev, fake_sys)
    (chip / "pwm1").chmod(0o444)
    if locked:
        (chip / "pwm1_enable").chmod(0o444)
    [device] = [device for device in hardware.hwmons() if device.pwms]
    assert [pwm.read_only for pwm in device.pwms] == [locked, False]
    assert hardware.only_shown("/sys/class/hwmon/hwmon2/pwm1") is locked


def test_a_driver_that_registers_in_the_old_way(fake_sys: Path, fake_dev: Path, tmp_path: Path) -> None:
    """w83795, f71882fg, dme1737: the files of the chip, its name too, are not in hwmonN but where its device is."""
    hardware, base = Hardware(fake_dev, fake_sys, tmp_path / "noproc"), fake_sys / "class/hwmon"
    chip, before, lines = "/sys/devices/platform/nct6775.656", hardware.hwmons(), hardware.report().splitlines()
    (fake_sys / "devices/platform/nct6775.656/name").write_text("adt7475\n")  # as the device of every chip on I2C has
    assert hardware.hwmons() == before
    old_driver(base / "hwmon2")
    assert sorted(file.name for file in (base / "hwmon2").iterdir()) == ["device"]
    old, other = hardware.hwmons()
    for part in (*old.pwms, *old.temps):  # the same chip, with the files where they are now
        assert "/sys/class/hwmon/hwmon2/device/" in part.path and hardware.chip_of(part.path) == chip
        part.path = part.path.replace("/device/", "/")
    assert [old, other] == before and hardware.report().splitlines() == lines
    fan, sensor = (f"/sys/class/hwmon/hwmon2/device/{name}" for name in ("pwm1", "temp1_input"))
    assert fan in hardware.pwm_paths() and sensor in hardware.temp_paths() and hardware.measurable(sensor)
    assert ("nct6798", "nct6775.656") in hardware.hwmon_chips()
    # The chip gets another number; then a newer kernel registers it in the new way. It is the same one.
    assert hardware.locate(fan, chip) == fan
    (base / "hwmon2").rename(base / "hwmon7")
    assert hardware.locate(fan, chip) == "/sys/class/hwmon/hwmon7/device/pwm1" and hardware.chip_of(fan) is None
    for file in (fake_sys / "devices/platform/nct6775.656").iterdir():
        file.rename(base / "hwmon7" / file.name)
    assert hardware.locate(fan, chip) == "/sys/class/hwmon/hwmon7/pwm1"
    # Without a name anywhere it is no chip, and nothing of its device is listed.
    (base / "hwmon7/name").unlink()
    (fake_sys / "devices/platform/nct6775.656/pwm9").write_text("1")
    assert [device.name for device in hardware.hwmons()] == ["", "acpitz"]
    assert "/sys/class/hwmon/hwmon7/device/pwm9" not in hardware.pwm_paths()


CARD = "pci0000:00/0000:00:01.1/0000:03:00.0"


@pytest.mark.parametrize(
    ("where", "status"),
    [*((CARD, one) for one in ("suspended", "suspending", "active", "unsupported")), ("platform/gpio-fan", "suspended")],
)
def test_a_graphics_card_that_sleeps_is_not_read(
    fake_sys: Path, fake_dev: Path, monkeypatch: pytest.MonkeyPatch, where: str, status: str
) -> None:
    """Its fan and its sensor are listed without a value, and no value of it is opened: up to Linux 6.12 that wakes an AMD card.

    To gpio-fan "suspended" means that the fan is at speed 0: that one is read.
    """
    card = fake_sys / "devices" / where
    (card / "power").mkdir(parents=True)
    (card / "power/runtime_status").write_text(status + "\n")
    chip = fake_sys / "class/hwmon/hwmon4"
    chip.mkdir()
    (chip / "device").symlink_to(card)
    values = {"pwm1": "51", "pwm1_enable": "2", "fan1_input": "900", "temp1_input": "41000"}
    for name, value in {"name": "amdgpu", "temp1_label": "edge", **values}.items():
        (chip / name).write_text(value + "\n")
    opened: list[str] = []
    real_open = hardware_module.os.open

    def watched(path: Any, flags: int, *args: Any) -> int:
        opened.append(str(path))
        return real_open(path, flags, *args)

    monkeypatch.setattr(hardware_module.os, "open", watched)
    hardware = Hardware(fake_dev, fake_sys)
    for read in (hardware.hwmons, hardware.snapshot, hardware.pwm_paths, hardware.cpu):
        read()
    device = next(d for d in hardware.hwmons() if d.hwmon == "hwmon4")
    asleep = where == CARD and status.startswith("suspend")
    fan, sensor = "/sys/class/hwmon/hwmon4/pwm1", "/sys/class/hwmon/hwmon4/temp1_input"
    assert device == HwmonDevice(
        hwmon="hwmon4",
        name="amdgpu",
        pwms=[PwmOutput(path=fan) if asleep else PwmOutput(path=fan, value=51, enable=2, rpm=900)],
        temps=[TempInput(path=sensor, label="edge", celsius=None if asleep else 41.0)],
    )
    assert {name for name in values if str(chip / name) in opened} == (set() if asleep else set(values))


def test_hwmons_without_temperatures(fake_sys: Path, fake_dev: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """temps=False gives the same chips and fans, no temperature, and opens no temperature file."""
    hardware = Hardware(fake_dev, fake_sys)
    full = hardware.hwmons()
    opened: list[str] = []
    real_open = hardware_module.os.open

    def watched(path: Any, flags: int, *args: Any) -> int:
        opened.append(str(path))
        return real_open(path, flags, *args)

    monkeypatch.setattr(hardware_module.os, "open", watched)
    light = hardware.hwmons(temps=False)
    assert [(d.hwmon, d.name, d.pwms) for d in light] == [(d.hwmon, d.name, d.pwms) for d in full]
    assert all(d.temps == [] for d in light)
    assert not [path for path in opened if "/temp" in path]


def test_pwm_paths_read_no_temperature(fake_sys: Path, fake_dev: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The list of outputs, asked for at every start and look for a chip, opens no temperature file."""
    opened: list[str] = []
    real_open = hardware_module.os.open

    def watched(path: Any, flags: int, *args: Any) -> int:
        opened.append(str(path))
        return real_open(path, flags, *args)

    monkeypatch.setattr(hardware_module.os, "open", watched)
    assert Hardware(fake_dev, fake_sys).pwm_paths() == {f"/sys/class/hwmon/hwmon2/pwm{number}" for number in (1, 2)}
    assert opened and not [path for path in opened if "/temp" in path]


def test_drives_by_name_only(fake_sys: Path, fake_dev: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """full=False gives the same names, ids and models, and reads nothing else of a drive."""
    hardware = Hardware(fake_dev, fake_sys)
    (fake_sys / "class" / "block" / "sda" / "stat").write_text("1 2 3 4 5 6 7 8 9 10 11\n")
    full = hardware.drives()
    opened: list[str] = []
    real_open = hardware_module.os.open

    def watched(path: Any, flags: int, *args: Any) -> int:
        opened.append(str(path))
        return real_open(path, flags, *args)

    monkeypatch.setattr(hardware_module.os, "open", watched)
    monkeypatch.setattr(Hardware, "_connection", staticmethod(lambda *args: pytest.fail("connection read")))
    light = hardware.drives(full=False)
    assert [(d.name, d.ids, d.model) for d in light] == [(d.name, d.ids, d.model) for d in full]
    assert all((d.size_bytes, d.rotational, d.bus, d.io) == (0, None, "", None) for d in light)
    assert all(path.endswith("/device/model") for path in opened)
    assert Hardware(fake_dev / "none", fake_sys).drives(full=False) == []


@pytest.mark.parametrize(
    ("text", "fine"),
    [("41500\n", True), ("0\n", True), ("-1\n", False), ("", False), ("nan\n", False), ("4.5\n", False), ("٤٢\n", False)],
)
def test_what_hddfancontrol_can_measure(tmp_path: Path, text: str, fine: bool) -> None:
    """A whole number of thousandths of a degree, without a sign: it ends at anything else, and at a file that is not there."""
    folder = tmp_path / "class/hwmon/hwmon1"
    folder.mkdir(parents=True)
    (folder / "temp1_input").write_text(text, encoding="utf-8")
    hardware = Hardware(tmp_path / "dev", tmp_path)
    assert hardware.measurable("/sys/class/hwmon/hwmon1/temp1_input") is fine
    assert not hardware.measurable("/sys/class/hwmon/hwmon1/temp2_input")
