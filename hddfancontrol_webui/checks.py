"""What the host or the container keeps the web UI from doing, looked for at start.

A container without the right devices, capabilities or volumes starts
anyway and fails later, one feature at a time: SMART says "permission
denied", a fan is never written, the settings cannot be saved. Here the
causes are looked for up front and each one is reported with what to do,
in the log and in a banner of the page. Nothing is changed here: the
fixes (privileged, a device, a volume) are the user's. They need a restart,
so the checks run once, but for that of /config, whose disk may fill up at
any time (watch_config in __main__).

/sys mounted read only is not repeated here: it has its own mode and
banner (read_only). A drive that is gone is the drive_missing alert's.
"""

from __future__ import annotations

import os
import re
import shutil
import tempfile
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from .codes import with_code
from .hardware import Hardware
from .privsep import WebUser, config_open
from .settings import Settings

# Capabilities (linux/capability.h) and what needs them.
CAP_SYS_MODULE = 16
CAP_SYS_RAWIO = 17
CAP_SYS_ADMIN = 21
CAPABILITY_NAMES = {CAP_SYS_MODULE: "CAP_SYS_MODULE", CAP_SYS_RAWIO: "CAP_SYS_RAWIO", CAP_SYS_ADMIN: "CAP_SYS_ADMIN"}
# What the check of /config writes there: room for a few settings files, and for what SQLite needs to open the history.
CONFIG_ROOM = 65536
CONFIG_NOT_WRITABLE = "config_not_writable"
CONFIG_UNSAVED = "config_unsaved"  # the same, with the temperature log in memory: the fans need nothing of /config
# A time zone as POSIX writes it, with its hours from UTC (CET-1CEST): the system takes it as it is.
_POSIX_ZONE = re.compile(r"(?:<[^<>]{3,}>|[A-Za-z]{3,})[+-]?[0-9]{1,2}")

# The English line of each problem in the log; the page translates the code (check.<code>).
MESSAGES = {
    "not_root": "the core runs as uid {uid}, not root: it cannot control the fans or read SMART data. Run it as root.",
    CONFIG_NOT_WRITABLE: "{path} cannot be written ({error}): settings, names and history are not saved, and the fans run at "
    "full speed, because the drive temperatures are logged there too. Free some space on its disk, or mount a writable "
    "volume there.",
    CONFIG_UNSAVED: "{path} cannot be written ({error}): settings, names and history are not saved. The fans are controlled "
    "as usual. Free some space on its disk, or mount a writable volume there.",
    "config_open": "{path} is on a file system without permissions (a Windows share, a FAT drive): the gateway, which is open "
    "to the network, can write the files there too. For full protection keep it on ext4, XFS, Btrfs or ZFS.",
    "no_drives": "/dev/disk/by-id lists no drive: the drives cannot be found. Give the container the /dev of the host as a "
    "volume (/dev:/dev:ro): privileged: true alone is not enough.",
    "drive_not_readable": "{drive} cannot be opened ({error}): its temperature and SMART data cannot be read. "
    "Give the container the device (privileged: true).",
    "pwm_not_writable": "{path} cannot be written: this fan cannot be controlled. Run the container with privileged: true.",
    "pwm_read_only": "{path} can only be read: the driver of its chip shows this fan but cannot set its speed. Take it out of "
    "the settings.",
    "missing_capabilities": "the core lacks {caps}: SMART (CAP_SYS_RAWIO, CAP_SYS_ADMIN for NVMe) or loading "
    "the sensor modules (CAP_SYS_MODULE) will fail. Run the container with privileged: true.",
    "program_missing": "{program} is not installed or not in PATH: {what} cannot run.",
    "time_zone_unknown": "TZ is {tz}, which is no time zone here: the schedules and the quiet hours follow UTC. "
    "Write it like Europe/Rome, capital letters included.",
}
# What each program does, for program_missing.
PROGRAM_USES = {
    "hddfancontrol": "the drive temperatures",
    "hd-idle": "the spin-down of the drives",
    "smartctl": "SMART",
    "sensors-detect": "the sensor scan",
    "modprobe": "loading the sensor modules",
}

Problem = dict[str, Any]


# ---------------------------
#   message
# ---------------------------
def message(problem: Problem) -> str:
    """The English log line of a problem, with its code."""
    return with_code(f"check.{problem['code']}", MESSAGES[problem["code"]].format(**problem["params"]))


# ---------------------------
#   _problem
# ---------------------------
def _problem(code: str, **params: Any) -> Problem:
    """A problem as the page reads it: a code and the parameters of its text."""
    return {"code": code, "params": {key: str(value) for key, value in params.items()}}


# ---------------------------
#   config_problem
# ---------------------------
def config_problem(config_dir: Path, holds_temps: bool = True) -> Problem | None:
    """Write a temporary file in /config and remove it: whether it is read only, or has no room left. Blocking.

    holds_temps says whether the temperature log is there too: without it
    the fans would run at full speed.
    """
    try:
        config_dir.mkdir(parents=True, exist_ok=True)
        handle, name = tempfile.mkstemp(dir=config_dir, prefix=".check-")
        try:
            with os.fdopen(handle, "wb") as file:
                file.write(os.urandom(CONFIG_ROOM))  # no zeros: a file system that compresses them always has room for them
                file.flush()
                os.fsync(file.fileno())
        finally:
            os.unlink(name)
    except OSError as err:
        return _problem(CONFIG_NOT_WRITABLE if holds_temps else CONFIG_UNSAVED, path=config_dir, error=err.strerror or err)
    return None


# ---------------------------
#   _drives
# ---------------------------
def _drives(hardware: Hardware, settings: Settings) -> list[Problem]:
    """No drive in /dev at all, or a drive of the settings that is here but cannot be opened."""
    if not hardware.drives():
        return [_problem("no_drives")]
    problems = []
    for drive in dict.fromkeys((*settings.drives, *settings.monitor_drives)):
        if not drive.startswith("/"):
            continue  # an interface name such as "ata"
        error = hardware.open_error(drive)
        if error is not None:
            problems.append(_problem("drive_not_readable", drive=drive, error=error))
    return problems


# ---------------------------
#   _capabilities
# ---------------------------
def _capabilities(hardware: Hardware, load_modules: bool) -> Problem | None:
    """The capabilities root needs here and lacks (a container that is not privileged drops them)."""
    effective = hardware.capabilities()
    if effective is None:
        return None
    needed = [CAP_SYS_RAWIO, CAP_SYS_ADMIN] + ([CAP_SYS_MODULE] if load_modules else [])
    lacking = [CAPABILITY_NAMES[cap] for cap in needed if not effective >> cap & 1]
    return _problem("missing_capabilities", caps=", ".join(lacking)) if lacking else None


# ---------------------------
#   _time_zone
# ---------------------------
def _time_zone(text: str) -> Problem | None:
    """A TZ that the system does not know, such as Europe/rome or CEST. It takes that for UTC, and says so nowhere."""
    zone = text.strip().removeprefix(":")
    if not zone or zone.upper() in ("UTC", "GMT") or _POSIX_ZONE.match(zone):
        return None
    try:
        if not (zone.startswith("/") and Path(zone).is_file()):
            ZoneInfo(zone)
    except (KeyError, ValueError, OSError):
        return _problem("time_zone_unknown", tz=zone[:40])
    return None


# ---------------------------
#   startup_checks
# ---------------------------
def startup_checks(
    config_dir: Path,
    hardware: Hardware,
    settings: Settings,
    programs: Mapping[str, str],
    load_modules: bool,
    time_zone: str = "",
    euid: int | None = None,
    gateway: WebUser | None = None,
    holds_temps: bool = True,
) -> list[Problem]:
    """Every problem found, as {code, params}. Blocking: files of /dev, /sys, /proc and /config.

    programs maps each program (hddfancontrol, hd-idle, smartctl, and
    sensors-detect and modprobe with load_modules) to its path or name in
    PATH; time_zone is the variable TZ; gateway is the user of the gateway,
    if one runs; holds_temps whether the temperature log is in /config.
    Without root, the capabilities and the fans are not looked at: not_root
    says it all.
    """
    euid = os.geteuid() if euid is None else euid
    problems: list[Problem] = []
    if euid != 0:
        problems.append(_problem("not_root", uid=euid))
    if (found := config_problem(config_dir, holds_temps)) is not None:
        problems.append(found)
    if gateway is not None and config_open(config_dir, gateway):
        problems.append(_problem("config_open", path=config_dir))
    problems += _drives(hardware, settings)
    if euid == 0:
        if (found := _capabilities(hardware, load_modules)) is not None:
            problems.append(found)
        if not hardware.read_only():
            for pwm in settings.pwms:
                if hardware.only_shown(pwm.path):
                    problems.append(_problem("pwm_read_only", path=pwm.path))
                elif hardware.writable(pwm.path) is False:
                    problems.append(_problem("pwm_not_writable", path=pwm.path))
    for name, program in programs.items():
        if name in ("sensors-detect", "modprobe") and not load_modules:
            continue
        if shutil.which(program) is None:
            problems.append(_problem("program_missing", program=name, what=PROGRAM_USES.get(name, name)))
    if (found := _time_zone(time_zone)) is not None:
        problems.append(found)
    return problems


# ---------------------------
#   run_checks
# ---------------------------
def run_checks(
    log: Callable[[str], None],
    config_dir: Path,
    hardware: Hardware,
    settings: Settings,
    programs: Mapping[str, str],
    load_modules: bool,
    time_zone: str = "",
    gateway: WebUser | None = None,
    holds_temps: bool = True,
) -> list[Problem]:
    """startup_checks, each problem logged as a WARNING with log(text); a check that fails is logged, never raised. Blocking."""
    try:
        problems = startup_checks(
            config_dir, hardware, settings, programs, load_modules, time_zone, gateway=gateway, holds_temps=holds_temps
        )
    except Exception as err:  # the checks only report: they must never stop the start
        log(f"WARNING: the startup checks failed (HFC-119): {err!r}")
        return []
    for problem in problems:
        log(f"WARNING: startup check: {message(problem)}")
    if not problems:
        log("Startup checks: permissions, devices and programs are fine")
    return problems
