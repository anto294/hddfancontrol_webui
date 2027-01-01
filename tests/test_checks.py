"""The checks at start: permissions, devices, capabilities and programs, on fake trees."""

from __future__ import annotations

import errno
import os
from pathlib import Path

import pytest
from conftest import ScriptMaker

from hddfancontrol_webui import checks
from hddfancontrol_webui.checks import CAP_SYS_ADMIN, CAP_SYS_MODULE, CAP_SYS_RAWIO, message, run_checks, startup_checks
from hddfancontrol_webui.hardware import Hardware
from hddfancontrol_webui.privsep import WebUser, config_open
from hddfancontrol_webui.settings import from_dict

DRIVE = "/dev/disk/by-id/ata-ST4000VN006-3CW104_ZW627CWW"
PWM1 = "/sys/class/hwmon/hwmon2/pwm1"
ALL_CAPS = (1 << CAP_SYS_MODULE) | (1 << CAP_SYS_RAWIO) | (1 << CAP_SYS_ADMIN)

skip_as_root = pytest.mark.skipif(os.geteuid() == 0, reason="root opens and writes files whatever their mode")


def fake_proc(tmp_path: Path, caps: int) -> Path:
    """A /proc whose self/status has these effective capabilities."""
    root = tmp_path / "proc"
    (root / "self").mkdir(parents=True)
    (root / "self" / "status").write_text(f"Name:\tpython\nCapPrm:\t000001ffffffffff\nCapEff:\t{caps:016x}\n")
    return root


def codes(problems: list[dict[str, object]]) -> list[str]:
    """The codes of the problems, in order."""
    return [str(p["code"]) for p in problems]


def test_a_good_host_has_no_problem(
    tmp_path: Path, fake_dev: Path, fake_sys: Path, make_script: ScriptMaker, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Root with its capabilities, a writable /config, readable drives, writable fans and every program: nothing."""
    hardware = Hardware(fake_dev, fake_sys, fake_proc(tmp_path, ALL_CAPS))
    settings = from_dict(
        {"drives": [DRIVE, "ata"], "monitor_drives": [DRIVE], "pwms": [{"path": PWM1, "start": 80, "stop": 40}]}
    )
    programs = {name: make_script(name, "") for name in ("hddfancontrol", "hd-idle", "smartctl", "sensors-detect", "modprobe")}
    assert startup_checks(tmp_path / "config", hardware, settings, programs, load_modules=True, euid=0) == []
    monkeypatch.setattr(checks.os, "geteuid", lambda: 0)
    lines: list[str] = []
    assert run_checks(lines.append, tmp_path / "config", hardware, settings, programs, True) == []
    assert lines == ["Startup checks: permissions, devices and programs are fine"]


@skip_as_root
def test_every_problem_is_found(tmp_path: Path, fake_dev: Path, fake_sys: Path) -> None:
    """Each problem gets its code, its parameters and a log line that says what to do."""
    hardware = Hardware(fake_dev, fake_sys, fake_proc(tmp_path, 1 << CAP_SYS_ADMIN))
    settings = from_dict(
        {
            "drives": [DRIVE],
            "monitor_drives": [DRIVE, "/dev/disk/by-id/ata-GONE"],
            "pwms": [{"path": path, "start": 80, "stop": 40} for path in (PWM1, PWM1.replace("pwm1", "pwm2"))],
        }
    )
    (fake_dev / "sda").chmod(0)
    (fake_sys / "class" / "hwmon" / "hwmon2" / "pwm1").chmod(0o422)  # not by its owner, who runs the tests
    (fake_sys / "class" / "hwmon" / "hwmon2" / "pwm2").chmod(0o444)  # by nobody: its driver only shows it
    config = tmp_path / "config"
    config.mkdir()
    config.chmod(0o500)
    try:
        problems = startup_checks(config, hardware, settings, {"smartctl": "no-such-smartctl"}, load_modules=True, euid=0)
    finally:
        config.chmod(0o700)
    assert codes(problems) == [
        "config_not_writable",
        "drive_not_readable",
        "missing_capabilities",
        "pwm_not_writable",
        "pwm_read_only",
        "program_missing",
    ]
    by_code = {p["code"]: p["params"] for p in problems}
    assert by_code["drive_not_readable"]["drive"] == DRIVE
    assert by_code["missing_capabilities"]["caps"] == "CAP_SYS_RAWIO, CAP_SYS_MODULE"
    assert by_code["pwm_not_writable"]["path"] == PWM1
    assert by_code["program_missing"] == {"program": "smartctl", "what": "SMART"}
    assert all(message(p) for p in problems)


def test_the_programs_of_the_scan_are_needed_only_with_it(tmp_path: Path, fake_dev: Path, fake_sys: Path) -> None:
    """With LOAD_SENSOR_MODULES=false nobody runs sensors-detect and modprobe: the others are looked for all the same."""
    hardware, programs = Hardware(fake_dev, fake_sys), {name: f"no-such-{name}" for name in checks.PROGRAM_USES}
    for scan, missing in ((True, list(programs)), (False, ["hddfancontrol", "hd-idle", "smartctl"])):
        problems = startup_checks(tmp_path, hardware, from_dict({}), programs, load_modules=scan, euid=1000)
        assert [p["params"]["program"] for p in problems if p["code"] == "program_missing"] == missing


def test_a_time_zone_that_is_none_is_named(tmp_path: Path, fake_dev: Path, fake_sys: Path) -> None:
    """TZ=Europe/rome, Rome or CEST is UTC for the system, which says nothing: every schedule ran an hour or two off."""
    hardware = Hardware(fake_dev, fake_sys)

    def named(zone: str) -> list[str]:
        problems = startup_checks(tmp_path, hardware, from_dict({}), {}, load_modules=False, time_zone=zone, euid=1000)
        return [message(p) for p in problems if p["code"] == "time_zone_unknown"]

    for zone in ("", " ", "Europe/Rome", ":Europe/Rome", "utc", "GMT", "EST5EDT", "CET-1CEST,M3.5.0,M10.5.0/3", "<+03>-3"):
        assert named(zone) == [], zone
    (tmp_path / "zone").write_bytes(b"TZif")
    assert named(str(tmp_path / "zone")) == []
    for zone in ("Europe/rome", "Rome", "CEST", "Europa/Roma", "Europe", "../etc/passwd", str(tmp_path / "none"), "a\0b"):
        assert len(named(zone)) == 1 and named(zone)[0].startswith(f"TZ is {zone[:40]}, which is no time zone"), zone


def test_a_full_config_is_noticed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """An empty file can still be made on many a full disk: the check writes, and leaves nothing behind."""
    assert checks.config_problem(tmp_path) is None
    written: list[int] = []

    def fsync(handle: int) -> None:
        written.append(os.fstat(handle).st_size)
        raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))

    monkeypatch.setattr(checks.os, "fsync", fsync)
    problem = checks.config_problem(tmp_path)
    assert problem == {
        "code": "config_not_writable",
        "params": {"path": str(tmp_path), "error": os.strerror(errno.ENOSPC)},
    }
    assert "full speed" in message(problem)
    # With the temperature log in memory the fans need nothing of /config.
    unsaved = checks.config_problem(tmp_path, holds_temps=False)
    assert unsaved is not None and unsaved["code"] == "config_unsaved" and "controlled as usual" in message(unsaved)
    assert written == 2 * [checks.CONFIG_ROOM] and list(tmp_path.iterdir()) == []


def test_without_root_or_drives(tmp_path: Path, fake_sys: Path) -> None:
    """Not root: said once, and neither capabilities nor fans are looked at; an empty /dev is no_drives."""
    hardware = Hardware(tmp_path / "nodev", fake_sys, fake_proc(tmp_path, 0))
    settings = from_dict({"pwms": [{"path": PWM1, "start": 80, "stop": 40}]})
    problems = startup_checks(tmp_path / "config", hardware, settings, {"modprobe": "no-such"}, load_modules=False, euid=1000)
    assert codes(problems) == ["not_root", "no_drives"]
    assert "uid 1000" in message(problems[0])


def test_unreadable_capabilities_and_sys(
    tmp_path: Path, fake_dev: Path, fake_sys: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No /proc/self/status: capabilities are not judged; /sys read only: the fans are its own banner's."""
    hardware = Hardware(fake_dev, fake_sys, tmp_path / "noproc")
    monkeypatch.setattr(hardware, "read_only", lambda: True)
    (fake_sys / "class" / "hwmon" / "hwmon2" / "pwm1").chmod(0o444)
    settings = from_dict({"pwms": [{"path": PWM1, "start": 80, "stop": 40}]})
    assert startup_checks(tmp_path / "config", hardware, settings, {}, load_modules=True, euid=0) == []
    assert hardware.writable("/sys/class/hwmon/hwmon9/pwm1") is None
    assert hardware.open_error("/dev/disk/by-id/ata-GONE") is None


def test_a_config_that_the_gateway_can_write(tmp_path: Path, fake_dev: Path, fake_sys: Path) -> None:
    """Where the file system took the change of the mode and ignored it, the page says that /config is not protected."""
    hardware, config = Hardware(fake_dev, fake_sys, fake_proc(tmp_path, ALL_CAPS)), tmp_path / "config"
    web = WebUser("web", os.getuid() + 1, os.getgid() + 1)

    def found(gateway: WebUser | None) -> list[dict[str, object]]:
        return startup_checks(config, hardware, from_dict({}), {}, load_modules=False, euid=0, gateway=gateway)

    config.mkdir()
    config.chmod(0o755)
    assert found(web) == []
    config.chmod(0o777)
    problems = found(web)
    assert problems == [{"code": "config_open", "params": {"path": str(config)}}]
    assert message(problems[0]).startswith(f"{config} is on a file system without permissions")
    # Without a gateway, or with one that runs as the same user (not root), there is nobody to protect it from.
    assert found(None) == found(WebUser("dev", None, None)) == []
    assert not config_open(tmp_path / "nothing", web)


def test_run_checks_logs_and_never_raises(tmp_path: Path, fake_dev: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Each problem is a WARNING line; a check that breaks is logged and gives no problem."""
    hardware = Hardware(fake_dev, tmp_path / "nosys", fake_proc(tmp_path, ALL_CAPS))
    lines: list[str] = []
    monkeypatch.setattr(checks, "startup_checks", lambda *args, **more: [{"code": "not_root", "params": {"uid": "5"}}])
    assert codes(run_checks(lines.append, tmp_path, hardware, from_dict({}), {}, False)) == ["not_root"]
    assert lines == ["WARNING: startup check: " + message({"code": "not_root", "params": {"uid": "5"}})]

    def broken(*args: object, **more: object) -> list[dict[str, object]]:
        raise RuntimeError("boom")

    monkeypatch.setattr(checks, "startup_checks", broken)
    lines.clear()
    assert run_checks(lines.append, tmp_path, hardware, from_dict({}), {}, False) == []
    assert "boom" in lines[0]
