"""What the host offers: drives, PWM outputs, fan speeds and temperature inputs.

Everything here reads sysfs and /dev only. Nothing sends a command to a
drive, so a drive that sleeps is never woken up by the web UI: the drive
temperatures come from the log that hddfancontrol writes (see templog.py).
That is why the temperature of a drivetemp chip is never read
(_NO_READ_CHIPS): the kernel sends the drive a SMART command for each read
of its temp*_input, whether the drive sleeps or not, and that may keep it
from spinning down (Documentation/hwmon/drivetemp.rst). Nor are the values
of a card that the kernel has put to sleep (_asleep), such as a graphics
card that nothing uses: a read can wake it up.

The paths returned are always the real ones (/dev/..., /sys/...), the ones
hddfancontrol needs, even when the tests read a fake tree somewhere else.
"""

from __future__ import annotations

import contextlib
import os
import re
import stat
import time
from collections.abc import Callable, Iterable
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Any

_PART = re.compile(r"-part\d+$")
# A drive, by its kernel name: on SATA, SAS or USB, or NVMe. Whatever else has a name in /dev/disk/by-id is none, and gives
# hddfancontrol no temperature, so that it ends: an array (md0), an LVM or encrypted volume (dm-0), an optical drive (sr0).
_DRIVE = re.compile(r"(?:sd[a-z]+|nvme[0-9]+n[0-9]+)\Z")
# The size of each raw read of a sysfs file (a sysfs attribute is at most a page).
READ_BLOCK = 65536
# How many times a file of a chip is tried, and the pause between them. What is asked of a chip on a bus while something else
# has the bus, as the BMC of a server does, fails, and works a moment later: some drivers hand the error over (nct7904).
TRIES, PAUSE_S = 3, 0.02
# What a drive is in /dev. The tests, whose /dev holds plain files, accept those too.
_IS_DRIVE_NODE = stat.S_ISBLK
# Several names point at the same drive. These say less than the model and
# serial names, and only show when a drive has no other one.
_LOW_PRIORITY = ("wwn-", "nvme-eui.", "nvme-nvme.", "nvme-uuid.", "eui.")
# This one is of the LVM volume on the whole drive, and goes with it: to another drive, or away.
LVM_NAME = "lvm-pv-uuid-"
_PWM = re.compile(r"^pwm(\d+)$")
_TEMP = re.compile(r"^temp(\d+)_input$")
_HWMON = re.compile(r"^hwmon\d+$")
# The runs of digits of a name, for _natural_key.
_DIGITS = re.compile(r"(\d+)")
_ATA_PORT = re.compile(r"^ata\d+$")
_BRIDGE_PORT = re.compile(r"^(usb|fw)\d")
# A device on PCI: its domain has five digits behind the VMD of Intel, 10000:e0:17.0.
_PCI_ADDRESS = re.compile(r"^[0-9a-f]{4,}:[0-9a-f]{2}:[0-9a-f]{2}\.[0-9a-f]$")
# The end of the chip path of an NVMe drive's sensor: the number of the controller (Hardware.locate).
_NVME_CONTROLLER = re.compile(r"/nvme/nvme[0-9]+\Z")
_NVME = re.compile(r"nvme[0-9]+\Z")
# The end of the chip path of one on an I2C bus, such as i2c-1/1-002e: the number of the bus, twice, and the address there.
_I2C_CHIP = re.compile(r"/i2c-([0-9]+)/\1-([0-9a-f]{4})\Z")
_I2C_BUS = re.compile(r"i2c-[0-9]+\Z")
# The same with either of the names that a bus can have there (Hardware.chip_of): on_i2c.
_ON_I2C = re.compile(r"/i2c-[^/]+/(?:[0-9]+-)?[0-9a-f]{4}\Z")
# What the name of a bus loses in the path of a chip, which has no space in it (settings.is_chip_path, of any release).
_NOT_IN_A_PATH = re.compile(r"[^A-Za-z0-9_:.-]+")
# The end of the path of an HID device, such as 0003:1B1C:0C10.0005: on USB, of this vendor and product, and the fifth that
# the kernel has met since its start (stable_chip).
_HID_DEVICE = re.compile(r"(/[0-9A-F]{4}:[0-9A-F]{4}:[0-9A-F]{4})\.[0-9A-F]{4,}\Z")
# hwmon drivers whose temperature inputs reach the drive itself: listed, never read.
_NO_READ_CHIPS = frozenset({"drivetemp"})
# What power/runtime_status says of a card that the kernel has put to sleep, or is putting to sleep (_asleep).
_ASLEEP = frozenset({"suspended", "suspending"})
# The hwmon drivers of processors, and the input of each that stands for the
# whole package (the first input when none of them is there).
_CPU_CHIPS = {
    "coretemp": ("Package id 0", "Package id 1", "Package id 2", "Package id 3"),
    "k10temp": ("Tdie", "Tctl"),
    "zenpower": ("Tdie", "Tctl"),
    "cpu_thermal": (),
    "cpu-thermal": (),
    "soc_thermal": (),
}


# ---------------------------
#   DriveIo
# ---------------------------
@dataclass
class DriveIo:
    """The I/O counters of a drive since boot, from /sys/class/block/NAME/stat.

    They are kernel counters: reading them never reaches the drive. The page
    turns two readings into a rate with the clock of the snapshot.
    """

    busy_ms: int
    read_sectors: int
    write_sectors: int
    in_flight: int


# ---------------------------
#   Drive
# ---------------------------
@dataclass
class Drive:
    """A whole drive and the stable names that point at it."""

    name: str
    ids: list[str] = field(default_factory=list)
    model: str = ""
    size_bytes: int = 0
    rotational: bool | None = None
    # How it is connected: "sata", "sas", "nvme" or "usb"; the kernel driver of
    # its controller (ahci, mpt3sas, nvme...); for NVMe, the PCIe link.
    bus: str = ""
    controller: str = ""
    link: str = ""
    # Whether it speaks SCSI itself, as a SAS drive does (sas_drives): behind a SAS controller there are SATA drives too.
    scsi: bool = False
    io: DriveIo | None = None


# ---------------------------
#   Cpu
# ---------------------------
@dataclass
class Cpu:
    """The processors of the host: time counters, load average and temperature.

    busy and total are the jiffies of /proc/stat since boot (all processors);
    the page turns two readings into a percentage.
    """

    count: int = 0
    busy: int | None = None
    total: int | None = None
    load: list[float] = field(default_factory=list)
    temp: float | None = None
    temp_path: str = ""


# ---------------------------
#   PwmOutput
# ---------------------------
@dataclass
class PwmOutput:
    """A PWM file of a hwmon device, with the speed of the fan of the same number.

    read_only: its driver shows the output and takes no value, as nct6683
    does on most motherboards: nothing here can control that fan.
    """

    path: str
    value: int | None = None
    enable: int | None = None
    rpm: int | None = None
    read_only: bool = False


# ---------------------------
#   TempInput
# ---------------------------
@dataclass
class TempInput:
    """A temperature input of a hwmon device."""

    path: str
    label: str
    celsius: float | None


# ---------------------------
#   HwmonDevice
# ---------------------------
@dataclass
class HwmonDevice:
    """A hwmon device: a chip with PWM outputs, fans and temperature inputs."""

    hwmon: str
    name: str
    pwms: list[PwmOutput] = field(default_factory=list)
    temps: list[TempInput] = field(default_factory=list)


# ---------------------------
#   _read
# ---------------------------
def _read(path: str | os.PathLike[str]) -> str | None:
    """Read a small sysfs file, or None when it is missing or unreadable.

    The same text as Path.read_text(encoding="utf-8", errors="replace")
    stripped, without its buffered text layer: raw reads of READ_BLOCK bytes
    until the end, bytes that are not UTF-8 replaced, \\r\\n and \\r as \\n.
    """
    try:
        handle = os.open(path, os.O_RDONLY)
        try:
            chunks = []
            while chunk := os.read(handle, READ_BLOCK):
                chunks.append(chunk)
        finally:
            os.close(handle)
    except OSError:
        return None
    text = b"".join(chunks).decode("utf-8", errors="replace")
    return text.replace("\r\n", "\n").replace("\r", "\n").strip()


# ---------------------------
#   _asleep
# ---------------------------
def _asleep(directory: str) -> bool:
    """Whether a hwmon device is of a card on PCI that the kernel has put to sleep.

    Only these: elsewhere it is for the driver to say what the state means,
    and its files can be read. To gpio-fan, the fan of many small boards, it
    means a fan at speed 0.
    """
    device = os.path.realpath(f"{directory}/device")
    return _PCI_ADDRESS.match(os.path.basename(device)) is not None and _read(f"{device}/power/runtime_status") in _ASLEEP


# ---------------------------
#   _may_be_written
# ---------------------------
def _may_be_written(path: str) -> bool | None:
    """Whether the mode of a sysfs file lets anybody write it: None when it is not there.

    Where it does not, sysfs refuses root too, whatever its capabilities
    (and os.access, which goes by those, says that root may).
    """
    try:
        return bool(os.stat(path).st_mode & 0o222)
    except OSError:
        return None


# ---------------------------
#   _only_shown
# ---------------------------
def _only_shown(output: str) -> bool:
    """Whether nobody may set a PWM output, by the modes of its files: that is how a driver shows a fan that it cannot control.

    Its pwmN_enable counts too: some drivers (dme1737, f71805f) let pwmN be
    written only once that says manual mode, and it is read only while the
    motherboard drives the fan. Where /sys is mounted read only the modes
    of the files say nothing of it (Hardware.read_only).
    """
    return _may_be_written(output) is False and not _may_be_written(f"{output}_enable")


# ---------------------------
#   _read_int
# ---------------------------
def _read_int(path: str | os.PathLike[str]) -> int | None:
    """Read an integer sysfs file, or None."""
    text = _read(path)
    if text is None:
        return None
    try:
        return int(text)
    except ValueError:
        return None


# What the hardware support request asks for (.github/ISSUE_TEMPLATE/hardware_support.yml):
# the same lines its shell block prints. Names and model numbers only: the
# DMI fields are named one by one, so no *_serial or product_uuid is ever read.
_REPORT_DMI = ("sys_vendor", "product_name", "board_vendor", "board_name", "bios_version")
_REPORT_FILES = re.compile(r"^(pwm\d+|fan\d+_input|temp\d+_input)$")
_REPORT_MODULES = re.compile(r"^(nct|it87|f71|w83|asus|dell|hp|coretemp|k10temp|drivetemp|ipmi)", re.IGNORECASE)


# ---------------------------
#   _natural_key
# ---------------------------
def _natural_key(text: str) -> list[Any]:
    """Sort hwmon2 before hwmon10 and pwm2 before pwm10."""
    return [int(part) if part.isdigit() else part for part in _DIGITS.split(text)]


# ---------------------------
#   _drive_key
# ---------------------------
def _drive_key(name: str) -> tuple[Any, ...]:
    """Sort drives in the order the kernel names them: sdb, sdz, then sdaa; nvme2n1 before nvme10n1."""
    return name[:2], len(name) if name.startswith("sd") else 0, _natural_key(name)


# ---------------------------
#   _by_id_key
# ---------------------------
def _by_id_key(path: str) -> tuple[bool, bool, str]:
    """Sort the by-id names of a drive: the first one is shown, and kept by the settings."""
    name = os.path.basename(path)
    return name.startswith(LVM_NAME), name.startswith(_LOW_PRIORITY), path


# ---------------------------
#   stable_chip
# ---------------------------
def stable_chip(path: str) -> str:
    """The path of a chip under /sys/devices, without the number that the kernel counts up for it.

    A fan controller on USB (Corsair, NZXT, Aquacomputer) is an HID device:
    .../usb1/1-9/1-9:1.0/0003:1B1C:0C10.0005. The last number is that of
    every keyboard and mouse too, in the order in which they answer, and
    another one each time the device is plugged in or reset. What is before
    it stays: the port, the vendor and the product.
    """
    return _HID_DEVICE.sub(r"\1", path)


# ---------------------------
#   _nvme_device
# ---------------------------
def _nvme_device(chip: str) -> str | None:
    """The device an NVMe controller sits on (its chip path without /nvme/nvmeN), or None for any other chip."""
    device, found = _NVME_CONTROLLER.subn("", chip)
    return device if found else None


# ---------------------------
#   i2c_place
# ---------------------------
def i2c_place(chip: str) -> tuple[str, str] | None:
    """The device that an I2C bus is on and the address of a chip there, without the number of the bus; None for any other chip."""
    match = _I2C_CHIP.search(chip)
    return None if match is None else (chip[: match.start()], match.group(2))


# ---------------------------
#   on_i2c
# ---------------------------
def on_i2c(chip: str | None) -> bool:
    """Whether a chip is on an I2C bus: the SMBus of the board, which others use too, such as the BMC of a server."""
    return chip is not None and _ON_I2C.search(chip) is not None


# ---------------------------
#   Hardware
# ---------------------------
class Hardware:
    """Read the drives and the hwmon devices of the host."""

    def __init__(
        self,
        dev_root: Path = Path("/dev"),
        sys_root: Path = Path("/sys"),
        proc_root: Path = Path("/proc"),
        bmc: Callable[[], HwmonDevice | None] | None = None,
    ) -> None:
        """Read from these trees: the real ones, or a copy in the tests.

        bmc (experimental, bmc.Bmc.hwmon) gives the BMC of a server as one
        more hwmon device, or None when there is none.
        """
        self._dev = dev_root
        self._sys = sys_root
        self._proc = proc_root
        self._bmc = bmc

    def report(self) -> str:
        """The host as a hardware support request asks for it: board, kernel, hwmon chips, modules, drives, BMC device.

        The same lines as the shell block of the issue form, so a report from
        the web UI and one pasted by hand read alike. Never a serial number.
        """
        dmi = self._sys / "class" / "dmi" / "id"
        lines = ["== board", *(f"{name}: {_read(dmi / name) or ''}" for name in _REPORT_DMI)]
        lines += ["== kernel", os.uname().release, "== hwmon"]
        base = self._sys / "class" / "hwmon"
        try:
            chips = sorted((p for p in base.iterdir() if _HWMON.match(p.name)), key=lambda p: _natural_key(p.name))
        except OSError:
            chips = []
        for chip in chips:
            folder = base / self._folder(chip.name)
            try:
                files = sorted((p.name for p in folder.iterdir() if _REPORT_FILES.match(p.name)), key=_natural_key)
            except OSError:
                files = []
            lines.append(f"{chip.name} {_read(folder / 'name') or ''}: {' '.join(files)}")
        modules = [line.split()[0] for line in (_read(self._proc / "modules") or "").splitlines() if line.strip()]
        lines += ["== modules", " ".join(m for m in modules if _REPORT_MODULES.match(m)) or "none of the usual ones"]
        lines.append("== drives")
        lines += [f"{d.name} {d.bus or '-'} {d.model or '-'}" for d in self.drives()]
        lines += ["== bmc", "/dev/ipmi0" if (self._dev / "ipmi0").exists() else "no /dev/ipmi0"]
        return "\n".join(lines)

    def drives(self, full: bool = True) -> list[Drive]:
        """List the whole drives that have a name in /dev/disk/by-id.

        full=False reads only the name, the by-id names and the model of each
        drive (the rest keeps its default), for a reader that needs no more:
        not its size, connection or I/O counters.
        """
        by_id = self._dev / "disk" / "by-id"
        found: dict[str, Drive] = {}
        try:
            entries = sorted(by_id.iterdir(), key=lambda p: p.name)
        except OSError:
            return []
        for entry in entries:
            if _PART.search(entry.name):
                continue
            try:
                kernel_name = entry.resolve().name
            except OSError:
                continue
            if not _DRIVE.match(kernel_name):
                continue
            drive = found.get(kernel_name)
            if drive is None:
                drive = found[kernel_name] = self._drive(kernel_name) if full else self._drive_name(kernel_name)
            drive.ids.append(f"/dev/disk/by-id/{entry.name}")
        for drive in found.values():
            drive.ids.sort(key=_by_id_key)
        return sorted(found.values(), key=lambda d: _drive_key(d.name))

    def _drive_name(self, kernel_name: str) -> Drive:
        """A drive with its name and model only (drives(full=False))."""
        return Drive(name=kernel_name, model=_read(f"{self._sys}/class/block/{kernel_name}/device/model") or "")

    def _drive(self, kernel_name: str) -> Drive:
        """Read what sysfs says about a drive."""
        block = self._sys / "class" / "block" / kernel_name
        size = _read_int(block / "size")
        rotational = _read_int(block / "queue" / "rotational")
        bus, controller, link = self._connection(block, kernel_name)
        return Drive(
            name=kernel_name,
            model=_read(block / "device" / "model") or "",
            size_bytes=(size or 0) * 512,
            rotational=None if rotational is None else rotational == 1,
            bus=bus,
            controller=controller,
            link=link,
            scsi=self._speaks_scsi(block),
            io=self._io(block),
        )

    @staticmethod
    def _io(block: Path) -> DriveIo | None:
        """Read the I/O counters of a drive, or None when sysfs has none.

        The fields of the stat file: sectors read is the third, sectors written
        the seventh, requests in flight the ninth and the time with I/O under
        way (ms) the tenth.
        """
        text = _read(block / "stat")
        try:
            fields = [int(value) for value in (text or "").split()]
        except ValueError:
            return None
        if len(fields) < 10:
            return None
        return DriveIo(busy_ms=fields[9], read_sectors=fields[2], write_sectors=fields[6], in_flight=fields[8])

    @staticmethod
    def _connection(block: Path, kernel_name: str) -> tuple[str, str, str]:
        """Return the bus, the driver of the controller and the PCIe link of a drive, as far as sysfs tells.

        /sys/class/block/sda points at its place in the device tree, for example
        /sys/devices/pci0000:00/0000:00:17.0/ata3/host2/... (a SATA port of the
        board) or .../0000:01:00.0/host0/port-0:0/end_device-0:0/... (an HBA).
        An NVMe drive that can have more than one path, as some of those for
        servers, is under its subsystem, in no place of the device tree: there
        the first of its controllers stands for it.
        """
        device = block / "device"
        try:
            parts = block.resolve(strict=True).parts
            if "nvme-subsystem" in parts:
                controllers = (path for path in device.iterdir() if _NVME.match(path.name))
                device = min(controllers, key=lambda path: _natural_key(path.name), default=device)
                parts = device.resolve(strict=True).parts
        except OSError:
            return "", "", ""
        if any(part.startswith("usb") for part in parts):
            bus = "usb"
        elif kernel_name.startswith("nvme"):
            bus = "nvme"
        elif any(_ATA_PORT.match(part) for part in parts):
            bus = "sata"
        elif any(part.startswith(("end_device-", "port-", "expander-")) for part in parts):
            bus = "sas"
        else:
            bus = ""
        controller = ""
        pci = [index for index, part in enumerate(parts) if _PCI_ADDRESS.match(part)]
        if pci:
            with contextlib.suppress(OSError):
                controller = (Path(*parts[: pci[-1] + 1]) / "driver").resolve(strict=True).name
        link = ""
        if bus == "nvme":
            speed = _read(device / "device" / "current_link_speed")
            width = _read(device / "device" / "current_link_width")
            if speed:
                link = f"{speed} x{width}" if width else speed
        return bus, controller, link

    def hwmons(self, temps: bool = True) -> list[HwmonDevice]:
        """List the hwmon devices, with their PWM outputs and temperatures.

        temps=False leaves the temperature inputs out (temps stays empty), for
        a reader that needs only the fans: their files are not even read.
        """
        try:
            names = sorted((name for name in os.listdir(f"{self._sys}/class/hwmon") if _HWMON.match(name)), key=_natural_key)
        except OSError:
            names = []
        devices = [self._hwmon(name, temps) for name in names]
        bmc = self._bmc() if self._bmc is not None else None
        if bmc is not None and not temps:
            bmc = replace(bmc, temps=[])
        return devices + [bmc] if bmc is not None else devices

    def _folder(self, hwmon: str) -> str:
        """The folder with the files of a hwmon device, under /sys/class/hwmon: its own (hwmon3), or that of its device.

        A driver that registers in the old way of the kernel, as some 30
        still do (w83795, f71882fg, w83627hf, dme1737), leaves its files
        where its device is, with the name of the chip: hwmon3/device. They
        are told apart as libsensors does, by that name.
        """
        base = f"{self._sys}/class/hwmon/{hwmon}"
        old = not os.path.exists(f"{base}/name") and os.path.exists(f"{base}/device/name")
        return f"{hwmon}/device" if old else hwmon

    def _hwmon(self, hwmon: str, temps: bool = True) -> HwmonDevice:
        """Read one hwmon device, by its name (hwmonN); temps as hwmons()."""
        folder = self._folder(hwmon)
        directory, real = f"{self._sys}/class/hwmon/{folder}", f"/sys/class/hwmon/{folder}"
        device = HwmonDevice(hwmon=hwmon, name=_read(f"{directory}/name") or "")
        asleep = _asleep(f"{self._sys}/class/hwmon/{hwmon}")
        read_temps = not asleep and device.name not in _NO_READ_CHIPS
        try:
            files = sorted(os.listdir(directory), key=_natural_key)
        except OSError:
            return device
        for name in files:
            if match := _PWM.match(name):
                number = match.group(1)
                output = PwmOutput(path=f"{real}/{name}", read_only=_only_shown(f"{directory}/{name}"))
                if not asleep:
                    output.value = _read_int(f"{directory}/{name}")
                    output.enable = _read_int(f"{directory}/pwm{number}_enable")
                    output.rpm = _read_int(f"{directory}/fan{number}_input")
                device.pwms.append(output)
            elif temps and (match := _TEMP.match(name)):
                number = match.group(1)
                millidegrees = _read_int(f"{directory}/{name}") if read_temps else None
                device.temps.append(
                    TempInput(
                        path=f"{real}/{name}",
                        label=_read(f"{directory}/temp{number}_label") or f"temp{number}",
                        celsius=None if millidegrees is None else millidegrees / 1000,
                    )
                )
        return device

    def board_vendor(self) -> str:
        """The maker of the motherboard, as its DMI data have it; "" without one."""
        return _read(self._sys / "class" / "dmi" / "id" / "board_vendor") or ""

    def hwmon_chips(self) -> list[tuple[str, str]]:
        """Every hwmon chip as its name and the name of its device: ("it8792", "it87.2656"), "" for a chip without one.

        The device of a Super I/O chip ends with its address (2656 is 0xa60),
        which tells it from the other chips of the board.
        """
        base = f"{self._sys}/class/hwmon"
        try:
            names = [name for name in os.listdir(base) if _HWMON.match(name)]
        except OSError:
            return []
        chips = []
        for name in names:
            try:
                device = os.path.basename(os.readlink(f"{base}/{name}/device"))
            except OSError:
                device = ""
            chips.append((_read(f"{base}/{self._folder(name)}/name") or "", device))
        return chips

    def read_only(self) -> bool:
        """Whether /sys is mounted read only, as in a container that is not privileged.

        Then no PWM file can be written, whatever the permissions say.
        """
        try:
            return bool(os.statvfs(self._sys).f_flag & os.ST_RDONLY)
        except OSError:
            return True

    def chip_of(self, path: str) -> str | None:
        """Return the stable /sys/devices path of the chip that owns a hwmon file, or None.

        /sys/class/hwmon/hwmonN numbers follow the order in which drivers
        appear and can change at a reboot; the device link of the hwmon folder
        (/sys/devices/platform/nct6775.656 for example) does not, but for the
        number of an HID device, which is left out (stable_chip), and that of
        an I2C bus, where the name of the bus stands when its device has
        several (_by_bus_name). With one bus the number stays, as in every
        release: there the device and the address are enough (locate).
        """
        chip = self._device_of(path)
        place = None if chip is None else i2c_place(chip)
        if chip is None or place is None or len(self._buses(place[0])) == 1:
            return chip
        return self._by_bus_name(chip) or chip

    def kept_as(self, path: str, chip: str) -> str:
        """The name to keep from now on for the chip of a file that locate has found there.

        The same one, but for a chip kept with the number of its bus, by an
        older release or while that was the only bus of the device: it takes
        the name of the bus, or another boot would leave it missing.
        """
        now = self.chip_of(path)
        return now if now is not None and i2c_place(chip) is not None and i2c_place(now) is None else chip

    def _device_of(self, path: str) -> str | None:
        """The path under /sys/devices of the chip that owns a hwmon file, with the number that its bus has now, or None.

        The files of an old driver are behind the device link already (_folder).
        """
        if not path.startswith("/sys/"):
            return None  # the fans of a BMC have no chip in /sys
        folder = self._sys / os.path.dirname(path.removeprefix("/sys/"))
        try:
            real = (folder if folder.name == "device" else folder / "device").resolve(strict=True)
            return stable_chip("/sys/" + str(real.relative_to(self._sys.resolve())))
        except (OSError, ValueError):
            return None

    def _buses(self, device: str) -> dict[str, str]:
        """The I2C buses of a device of /sys/devices, {i2c-1: SMBus PIIX4 adapter port 0 at 0b00}."""
        folder = f"{self._sys}/{device.removeprefix('/sys/')}"
        try:
            return {bus: _read(f"{folder}/{bus}/name") or "" for bus in os.listdir(folder) if _I2C_BUS.match(bus)}
        except OSError:
            return {}

    def _by_bus_name(self, chip: str) -> str | None:
        """The path of a chip on an I2C bus with the name of the bus in place of its number; None for any other chip.

        .../0000:00:14.0/i2c-SMBus_PIIX4_adapter_port_0_at_0b00/002e: the
        driver of the bus gives the name, by what the bus is, and the same
        one at every boot. None too for a bus that has none of its own.
        """
        match = _I2C_CHIP.search(chip)
        if match is None:
            return None
        device = chip[: match.start()]
        names = {bus: _NOT_IN_A_PATH.sub("_", name) for bus, name in self._buses(device).items()}
        name = names.get(f"i2c-{match.group(1)}", "")
        return f"{device}/i2c-{name}/{match.group(2)}" if name and list(names.values()).count(name) == 1 else None

    def _is_on(self, path: str, chip: str) -> bool:
        """Whether a hwmon file belongs to a chip known by its whole path, or by the name of its bus."""
        owner = self._device_of(path)
        return owner is not None and chip in (owner, self._by_bus_name(owner))

    def locate(self, path: str, chip: str) -> str | None:
        """Return where the file named like path is now on that chip, or None if the chip is gone.

        The chip of an NVMe drive's sensor is its controller,
        .../0000:01:00.0/nvme/nvme0, and the kernel numbers the controllers
        in the order in which the drives answer: with two drives, nvme0 and
        nvme1 can change places at a boot. So a controller that is not found
        under its number is looked for under any other, on the same device
        (the PCI address before it, which stays): it is the one only when
        nothing else there has that file.

        So is a chip on an I2C bus, .../0000:00:1f.4/i2c-1/1-002e: the buses
        too are numbered in the order in which their drivers are loaded,
        those of a graphics card among them. It is the same one on the same
        device at the same address, but only when that device has a single
        bus: on another bus of it, the same address is another chip's, and
        only the name of the bus tells which one it is (_by_bus_name). No
        other chip is looked for by anything but its whole path.
        """
        if self._is_on(path, chip) and (self._sys / path.removeprefix("/sys/")).exists():
            return path
        name = os.path.basename(path)
        base = self._sys / "class" / "hwmon"
        try:
            folders = sorted((p.name for p in base.iterdir() if _HWMON.match(p.name)), key=_natural_key)
        except OSError:
            return None
        candidates = [f"/sys/class/hwmon/{it}/{name}" for it in map(self._folder, folders) if (base / it / name).exists()]
        for candidate in candidates:
            if self._is_on(candidate, chip):
                return candidate
        chips = {candidate: self._device_of(candidate) for candidate in candidates}
        device = _nvme_device(chip)
        if device is not None:
            same = [candidate for candidate, owner in chips.items() if owner is not None and _nvme_device(owner) == device]
            if len(same) == 1:
                return same[0]
        place = i2c_place(chip)
        if place is not None and len(self._buses(place[0])) == 1:
            return next((candidate for candidate, owner in chips.items() if owner and i2c_place(owner) == place), None)
        return None

    def exists(self, path: str) -> bool:
        """Whether a /sys file is there. Only looks: nothing is read, and no error is raised."""
        return os.path.exists(self._sys / path.removeprefix("/sys/"))

    def measurable(self, path: str) -> bool:
        """Whether a temperature input gives what hddfancontrol can read: a whole number, not under zero. Reads it.

        At any other answer hddfancontrol ends: an error (a graphics card
        that sleeps, a drive that is gone), or a temperature below zero. One
        error is not enough: the chip may be on a bus that is busy (TRIES).
        Blocking.
        """
        for left in reversed(range(TRIES)):
            if (text := _read(self._sys / path.removeprefix("/sys/"))) is not None:
                return text.isascii() and text.isdigit()
            if left:
                time.sleep(PAUSE_S)
        return False

    def temp_paths(self) -> set[str]:
        """Return the paths of every temperature input of the hwmon chips, without reading one.

        Like pwm_paths for the fans, but hwmons() would read each input, and
        the supervisor only asks where the sensors are.
        """
        base = f"{self._sys}/class/hwmon"
        found: set[str] = set()
        try:
            folders = [name for name in os.listdir(base) if _HWMON.match(name)]
        except OSError:
            return found
        for folder in map(self._folder, folders):
            with contextlib.suppress(OSError):
                found.update(
                    f"/sys/class/hwmon/{folder}/{name}" for name in os.listdir(f"{base}/{folder}") if _TEMP.match(name)
                )
        return found

    def kernel_names(self) -> dict[str, str]:
        """Map the stable /dev paths of whole drives (by-id, by-path) and /dev/sdX to their kernel name (sdX).

        The temperature log names drives by kernel name; the settings by
        these paths. Only reads the links: no drive is touched.
        """
        names: dict[str, str] = {}
        for folder in ("by-id", "by-path"):
            base = self._dev / "disk" / folder
            try:
                entries = list(base.iterdir())
            except OSError:
                continue
            for entry in entries:
                if _PART.search(entry.name):
                    continue
                try:
                    kernel = entry.resolve().name
                except OSError:
                    continue
                names[f"/dev/disk/{folder}/{entry.name}"] = kernel
                names[f"/dev/{kernel}"] = kernel
        return names

    def sas_drives(self, paths: Iterable[str]) -> set[str]:
        """Those of these /dev paths that lead to a drive that speaks SCSI itself, as a SAS drive does.

        Only links and small files of sysfs, for the event loop too.
        """
        names = self.kernel_names()
        blocks = self._sys / "class" / "block"
        return {path for path in paths if path in names and self._speaks_scsi(blocks / names[path])}

    @staticmethod
    def _speaks_scsi(block: Path) -> bool:
        """Whether a drive speaks SCSI itself, from its folder in /sys/class/block.

        Not a SATA drive, whatever it hangs on: the kernel gives it the
        vendor "ATA". Nor one behind USB or FireWire: its bridge speaks.
        """
        try:
            bridge = any(_BRIDGE_PORT.match(part) for part in block.resolve(strict=True).parts)
        except OSError:
            return False
        return not bridge and _read(block / "device" / "vendor") not in (None, "", "ATA")

    def dev_exists(self, path: str) -> bool:
        """Whether a /dev path (a by-id link or a device) leads to something now."""
        return (self._dev / path.removeprefix("/dev/")).exists()

    def node(self, path: str) -> str:
        """The kernel name of what a /dev path leads to now (sda), or "" when it leads nowhere."""
        try:
            return (self._dev / path.removeprefix("/dev/")).resolve(strict=True).name
        except OSError:
            return ""

    def sectors(self, path: str) -> int | None:
        """What the drive that a /dev path leads to has read and written since the boot, in sectors of 512 bytes, or None.

        A counter of the kernel: nothing is asked of the drive.
        """
        node = self.node(path)
        io = self._io(self._sys / "class" / "block" / node) if node else None
        return None if io is None else io.read_sectors + io.write_sectors

    def disk_number(self, node: str) -> str | None:
        """What tells the disk that has a kernel name now from one that had it before: None when there is none of that name.

        The kernel counts the disks as they come (diskseq, since Linux
        5.15): a drive that is back has another number. "" on an older one.
        """
        block = self._sys / "class" / "block" / node
        return (_read(block / "diskseq") or "") if block.exists() else None

    def open_error(self, path: str) -> str | None:
        """Why a /dev path that is here cannot be opened for reading, or None (it opens, or it is not here).

        Only opens and closes the node (O_NONBLOCK): nothing is read from
        the drive, and a sleeping drive does not wake.
        """
        node = self._dev / path.removeprefix("/dev/")
        if not node.exists():
            return None
        try:
            os.close(os.open(node, os.O_RDONLY | os.O_NONBLOCK))
        except OSError as err:
            return err.strerror or str(err)
        return None

    def rpm(self, path: str) -> int | None:
        """The speed of now of the fan of a PWM output, by the sensor of the same number; None without one."""
        folder, name = os.path.split(path.removeprefix("/sys/"))
        return _read_int(self._sys / folder / f"fan{name.removeprefix('pwm')}_input")

    def only_shown(self, path: str) -> bool:
        """Whether the driver of a PWM output takes no value for it (PwmOutput.read_only). No for one that is not here."""
        return _only_shown(str(self._sys / path.removeprefix("/sys/")))

    def writable(self, path: str) -> bool | None:
        """Whether a /sys file can be written by this process: None when it is not here."""
        node = self._sys / path.removeprefix("/sys/")
        if not node.exists():
            return None
        return os.access(node, os.W_OK)

    def capabilities(self) -> int | None:
        """The effective capabilities of this process (CapEff of /proc/self/status), or None when unreadable."""
        for line in (_read(self._proc / "self" / "status") or "").splitlines():
            if line.startswith("CapEff:"):
                with contextlib.suppress(ValueError):
                    return int(line.split(":", 1)[1].strip(), 16)
        return None

    def is_block_device(self, path: str) -> bool | None:
        """Whether a /dev path leads to a block device: None when it leads nowhere (an unplugged drive)."""
        try:
            mode = (self._dev / path.removeprefix("/dev/")).stat().st_mode
        except FileNotFoundError:
            return None
        except OSError:
            return False
        return bool(_IS_DRIVE_NODE(mode))

    def cpu(self, hwmons: list[HwmonDevice] | None = None) -> Cpu:
        """Read the processors: /proc/stat, /proc/loadavg and the package temperature of their hwmon chip."""
        cpu = Cpu()
        stat_text = _read(self._proc / "stat") or ""
        for line in stat_text.splitlines():
            name, _, rest = line.partition(" ")
            if name == "cpu":
                try:
                    ticks = [int(value) for value in rest.split()]
                except ValueError:
                    continue
                # user nice system idle iowait irq softirq steal; guest time is already in user.
                ticks = ticks[:8]
                if len(ticks) >= 4:
                    idle = ticks[3] + (ticks[4] if len(ticks) > 4 else 0)
                    cpu.total = sum(ticks)
                    cpu.busy = cpu.total - idle
            elif name.startswith("cpu") and name[3:].isdigit():
                cpu.count += 1
        load_text = _read(self._proc / "loadavg") or ""
        with contextlib.suppress(ValueError):
            cpu.load = [float(value) for value in load_text.split()[:3]]
        cpu.temp, cpu.temp_path = self._cpu_temp(self.hwmons() if hwmons is None else hwmons)
        return cpu

    def cpu_temp(self) -> float | None:
        """The hottest package temperature of the processors, reading only their hwmon chips.

        Light enough to be read every second (the CPU curve of a BMC, bmc.py).
        """
        base = f"{self._sys}/class/hwmon"
        try:
            names = [name for name in os.listdir(base) if _HWMON.match(name)]
        except OSError:
            return None
        chips = [self._hwmon(name) for name in names if (_read(f"{base}/{self._folder(name)}/name") or "") in _CPU_CHIPS]
        return self._cpu_temp(chips)[0]

    @staticmethod
    def _cpu_temp(hwmons: list[HwmonDevice]) -> tuple[float | None, str]:
        """The hottest package temperature of the processor chips, and its path."""
        found: list[TempInput] = []
        for device in hwmons:
            preferred = _CPU_CHIPS.get(device.name)
            if preferred is None:
                continue
            readable = [temp for temp in device.temps if temp.celsius is not None]
            packages = [temp for temp in readable if temp.label in preferred]
            if device.name in ("k10temp", "zenpower") and packages:
                # Tdie, when there, has no offset; Tctl may have one.
                packages = [min(packages, key=lambda temp: preferred.index(temp.label))]
            found += packages or readable[:1]
        if not found:
            return None, ""
        hottest = max(found, key=lambda temp: temp.celsius or 0.0)
        return hottest.celsius, hottest.path

    def pwm_paths(self) -> set[str]:
        """Return the paths of every PWM output, to check what a client asks to test."""
        return {pwm.path for device in self.hwmons(temps=False) for pwm in device.pwms}

    def snapshot(self) -> dict[str, Any]:
        """Return drives, hwmon devices and processors as JSON-ready data.

        clock (seconds, monotonic) dates the counters, so the page can turn two
        snapshots into rates whatever the delay of the network.
        """
        hwmons = self.hwmons()
        return {
            "clock": time.monotonic(),
            "drives": [asdict(d) for d in self.drives()],
            "hwmons": [asdict(h) for h in hwmons],
            "cpu": asdict(self.cpu(hwmons)),
        }
