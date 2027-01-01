"""Backups: what is exported, and an import that finds each fan on its chip."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from hddfancontrol_webui.backup import BACKUP_KIND, BackupError, make_backup, place_labels, read_backup
from hddfancontrol_webui.hardware import Hardware
from hddfancontrol_webui.settings import Settings, SettingsError, from_dict

DRIVE = "/dev/disk/by-id/ata-ST4000VN006-3CW104_ZW627CWW"
HWMON = "/sys/class/hwmon"
CHIP, OTHER_CHIP = "/sys/devices/platform/nct6775.656", "/sys/devices/platform/it87.2624"
LABELS = {f"{HWMON}/hwmon2/pwm1": "Front", f"{HWMON}/hwmon2/pwm2": "Rear", DRIVE: "Parity"}


def document(**more: Any) -> dict[str, Any]:
    """Settings with a chosen fan and a sensor of the chip of hwmon2."""
    fan = {"path": f"{HWMON}/hwmon2/pwm1", "start": 200, "stop": 75, "chip": CHIP}
    return {"drives": [DRIVE], "pwms": [fan], "hwmons": [{"path": f"{HWMON}/hwmon2/temp1_input", "chip": CHIP}], **more}


def test_make_backup(fake_sys: Path, fake_dev: Path) -> None:
    """The settings with the address masked, the names, and the chip of each named fan that is on the host."""
    settings = from_dict(document(notify_url="https://ntfy.sh/secret-topic"))
    labels = {**LABELS, f"{HWMON}/hwmon9/pwm1": "Gone"}
    backup = make_backup(settings, labels, Hardware(fake_dev, fake_sys))
    assert backup["kind"] == BACKUP_KIND and backup["version"] == 2 and backup["exported"].endswith("+00:00")
    assert backup["labels"] == labels and backup["chips"] == {f"{HWMON}/hwmon2": CHIP}
    assert backup["settings"]["pwms"][0]["chip"] == CHIP and "secret-topic" not in json.dumps(backup)
    # It is read back whole, and the address of the host that reads it stays.
    read = read_backup(json.loads(json.dumps(backup)), from_dict({"notify_url": "https://gotify.example/message?token=T"}))
    assert read.settings.pwms == settings.pwms and read.settings.hwmons == settings.hwmons
    assert read.settings.notify_url == "https://gotify.example/message?token=T"
    assert read.labels == labels and read.chips == {f"{HWMON}/hwmon2": CHIP}
    assert read_backup(backup, Settings()).settings.notify_url == ""


@pytest.mark.parametrize("data", [None, [], {}, {"kind": "x", "settings": {}}, {"kind": BACKUP_KIND, "settings": []}])
def test_what_is_no_backup(data: Any) -> None:
    """Another file is refused as such, before its settings are looked at."""
    with pytest.raises(BackupError):
        read_backup(data, Settings())


def test_a_backup_with_wrong_values() -> None:
    """The settings are checked like any other; what is odd in the rest is left out."""
    with pytest.raises(SettingsError):
        read_backup({"kind": BACKUP_KIND, "settings": {"drives": ["/etc/passwd"]}}, Settings())
    odd = {"labels": {DRIVE: 5}, "chips": {f"{HWMON}/hwmon2": "/etc/passwd", f"{HWMON}/hwmon3": 7}}
    read = read_backup({"kind": BACKUP_KIND, "settings": {}, **odd}, Settings())
    assert read.labels == {} and read.chips == {}
    read = read_backup({"kind": BACKUP_KIND, "settings": {}, "labels": [], "chips": []}, Settings())
    assert read.labels == {} and read.chips == {}


def test_the_names_follow_their_chip(fake_sys: Path, fake_dev: Path) -> None:
    """Each fan's name goes where its chip is now, a fan that is not in the settings too; none goes to another chip."""
    hardware = Hardware(fake_dev, fake_sys)
    backup = read_backup({"kind": BACKUP_KIND, "settings": document(), "labels": LABELS}, Settings())
    assert backup.chips == {f"{HWMON}/hwmon2": CHIP}  # version 1: from the settings
    (fake_sys / "class/hwmon/hwmon2").rename(fake_sys / "class/hwmon/hwmon7")
    moved = from_dict(document(pwms=[{"path": f"{HWMON}/hwmon7/pwm1", "start": 200, "stop": 75, "chip": CHIP}]))
    assert place_labels(backup, moved, hardware) == {
        f"{HWMON}/hwmon7/pwm1": "Front",
        f"{HWMON}/hwmon7/pwm2": "Rear",
        DRIVE: "Parity",
    }
    # Its chip is not here: the chosen fan keeps its name (it is missing), the other one has nowhere to go.
    (fake_sys / "class/hwmon/hwmon7").rename(fake_sys / "class/hwmon/gone")
    assert place_labels(backup, backup.settings, hardware) == {f"{HWMON}/hwmon2/pwm1": "Front", DRIVE: "Parity"}


def test_the_names_follow_their_chip_without_a_chosen_fan(fake_sys: Path, fake_dev: Path) -> None:
    """Before any fan is chosen the chips come from the backup alone, which has them since version 2."""
    hardware, none = Hardware(fake_dev, fake_sys), from_dict({})
    data = make_backup(none, LABELS, hardware)
    (fake_sys / "class/hwmon/hwmon2").rename(fake_sys / "class/hwmon/hwmon7")
    backup = read_backup(data, none)
    assert backup.chips == {f"{HWMON}/hwmon2": CHIP}
    assert place_labels(backup, none, hardware) == {
        f"{HWMON}/hwmon7/pwm1": "Front",
        f"{HWMON}/hwmon7/pwm2": "Rear",
        DRIVE: "Parity",
    }


def test_a_backup_of_a_usb_fan_controller() -> None:
    """One of an older release has its chip with the number that the kernel counts up, for the names too."""
    place = "/sys/devices/pci0000:00/0000:00:14.0/usb1/1-9/1-9:1.0/0003:1B1C:0C10"
    data = {"kind": BACKUP_KIND, "settings": {}, "labels": LABELS, "chips": {f"{HWMON}/hwmon2": f"{place}.0005"}}
    assert read_backup(data, Settings()).chips == {f"{HWMON}/hwmon2": place}


def test_a_folder_of_two_chips_tells_nothing(fake_sys: Path, fake_dev: Path) -> None:
    """A missing fan can be at a path that is another chip's: then the path does not say whose a name is, and it stays."""
    pwms = [
        {"path": f"{HWMON}/hwmon2/pwm1", "start": 200, "stop": 75, "chip": CHIP},
        {"path": f"{HWMON}/hwmon2/pwm2", "start": 200, "stop": 75, "chip": OTHER_CHIP},
    ]
    labels = {f"{HWMON}/hwmon2/pwm3": "Top"}
    backup = read_backup({"kind": BACKUP_KIND, "settings": document(pwms=pwms), "labels": labels}, Settings())
    assert backup.chips == {}
    assert place_labels(backup, backup.settings, Hardware(fake_dev, fake_sys)) == labels
