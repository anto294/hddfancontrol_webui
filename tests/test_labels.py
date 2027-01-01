"""Names of drives and fans."""

from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from hddfancontrol_webui import labels as labels_module
from hddfancontrol_webui.backup import make_backup, place_labels, read_backup
from hddfancontrol_webui.const import BMC_PWM
from hddfancontrol_webui.hardware import Hardware
from hddfancontrol_webui.labels import LabelError, Labels
from hddfancontrol_webui.settings import from_dict

DRIVE = "/dev/disk/by-id/ata-ST4000VN006-3CW104_ZW627CWW"
PWM = "/sys/class/hwmon/hwmon2/pwm1"


def test_set_and_remove(tmp_path: Path) -> None:
    """Labels are trimmed, saved, read back and removed by an empty name."""
    labels = Labels(tmp_path)
    assert labels.all() == {}
    labels.set(DRIVE, "  Disco   parità ")
    labels.set(PWM, "Ventola frontale")
    assert Labels(tmp_path).all() == {DRIVE: "Disco parità", PWM: "Ventola frontale"}
    assert labels.set(PWM, "") == {DRIVE: "Disco parità"}
    assert json.loads((tmp_path / "labels.json").read_text()) == {DRIVE: "Disco parità"}


def test_the_fans_of_a_bmc_have_a_name(tmp_path: Path, fake_sys: Path, fake_dev: Path) -> None:
    """EXPERIMENTAL: the output of a BMC, which is no file of /sys, is named like any fan, and a backup keeps its name."""
    labels, hardware = Labels(tmp_path), Hardware(fake_dev, fake_sys)
    assert labels.set(BMC_PWM, "Server") == {BMC_PWM: "Server"}
    settings = from_dict({"drives": ["/dev/sda"], "pwms": [{"path": BMC_PWM, "start": 38, "stop": 38}]})
    for current in (settings, from_dict({})):  # driven with the drives, or by the CPU alone
        backup = read_backup(make_backup(current, labels.all(), hardware), current)
        assert backup.chips == {} and place_labels(backup, current, hardware) == {BMC_PWM: "Server"}


@pytest.mark.parametrize("broken", ['{"/sys/class/hwmon/hwmon2/pwm1": "Fro', "[1, 2]"])
def test_a_file_that_cannot_be_read_is_not_written_over(tmp_path: Path, broken: str) -> None:
    """The web UI starts without the names, and the first one given took the place of all the others."""
    file = tmp_path / "labels.json"
    file.write_text(broken)
    labels = Labels(tmp_path)
    assert labels.all() == {} and file.read_text() == broken
    labels.remove({PWM})
    labels.move({PWM: PWM.replace("2", "3")})
    with pytest.raises(LabelError):
        labels.set("/etc/passwd", "x")
    assert file.read_text() == broken  # nothing was to be written
    assert labels.set(DRIVE, "Parity") == {DRIVE: "Parity"}
    labels.set(PWM, "Front")
    aside = [path for path in tmp_path.iterdir() if path != file]
    assert [path.read_text() for path in aside] == [broken] and aside[0].name.startswith("labels.json.unreadable-")
    assert Labels(tmp_path).all() == {DRIVE: "Parity", PWM: "Front"}


def test_names_that_can_be_read_later_are_all_there_again(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A disk that did not give the file just at the start: the next change adds to what is in it."""
    Labels(tmp_path).update({DRIVE: "Parity", PWM: "Front"})
    read, fails = Path.read_text, iter([True])

    def failing(path: Path, *args: str, **options: str) -> str:
        if next(fails, False):
            raise OSError(5, "Input/output error")
        return read(path, *args, **options)

    monkeypatch.setattr(Path, "read_text", failing)
    labels = Labels(tmp_path)
    assert labels.all() == {}
    with pytest.raises(LabelError):
        labels.set("/etc/passwd", "x")
    assert labels.all() == {DRIVE: "Parity", PWM: "Front"} and labels.revision == 1  # read now, and the pages are told
    assert labels.set(PWM, "Back") == {DRIVE: "Parity", PWM: "Back"}
    assert Labels(tmp_path).all() == {DRIVE: "Parity", PWM: "Back"} and len(list(tmp_path.iterdir())) == 1
    fails = iter([True])
    labels = Labels(tmp_path)
    labels.move({PWM: PWM.replace("2", "3")})
    assert labels.all() == {DRIVE: "Parity", PWM.replace("2", "3"): "Back"}
    fails = iter([True])
    labels = Labels(tmp_path)
    labels.remove({DRIVE})
    assert Labels(tmp_path).all() == labels.all() == {PWM.replace("2", "3"): "Back"}


def test_the_revision_counts_the_changes(tmp_path: Path) -> None:
    """A page that is open reads the names again when the status has another one: never for what changed nothing."""
    labels = Labels(tmp_path)
    seen = [labels.revision]
    for change in (
        lambda: labels.set(PWM, "Front"),
        lambda: labels.update({DRIVE: "Parity"}),
        lambda: labels.move({PWM: PWM.replace("2", "3")}),
        lambda: labels.move({PWM: PWM.replace("2", "3")}),  # nothing is there any more
        lambda: labels.remove({DRIVE}),
        lambda: labels.remove({DRIVE}),
        lambda: labels.check({DRIVE: "New"}),
        labels.all,
    ):
        change()
        seen.append(labels.revision)
    assert seen == [0, 1, 2, 3, 3, 4, 4, 4, 4]


def test_several_at_once_or_none(tmp_path: Path) -> None:
    """update() stores every label or, when one is refused, none; check() only looks."""
    labels = Labels(tmp_path)
    labels.set(DRIVE, "Old")
    assert labels.update({DRIVE: "Parity", PWM: "Front"}) == {DRIVE: "Parity", PWM: "Front"}
    for call in (labels.update, labels.check):
        with pytest.raises(LabelError, match="invalid_label_key"):
            call({DRIVE: "", "/etc/passwd": "x"})
    labels.check({DRIVE: "New"})
    assert Labels(tmp_path).all() == {DRIVE: "Parity", PWM: "Front"}


@pytest.mark.parametrize(
    ("key", "label", "code"),
    [
        ("/etc/passwd", "x", "invalid_label_key"),
        ("sda", "x", "invalid_label_key"),
        (DRIVE, "x" * 41, "invalid_label"),
        (DRIVE, "bad\x00name", "invalid_label"),
    ],
)
def test_refused(tmp_path: Path, key: str, label: str, code: str) -> None:
    """Only /dev and /sys keys, short printable names."""
    with pytest.raises(LabelError, match=code):
        Labels(tmp_path).set(key, label)


def test_too_many(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The number of labels is bounded."""
    monkeypatch.setattr(labels_module, "MAX_LABELS", 1)
    labels = Labels(tmp_path)
    labels.set(DRIVE, "a")
    with pytest.raises(LabelError, match="too_many_labels"):
        labels.set(PWM, "b")


def test_broken_file(tmp_path: Path) -> None:
    """A broken or odd file gives no labels instead of an error."""
    (tmp_path / "labels.json").write_text("{nope")
    assert Labels(tmp_path).all() == {}
    (tmp_path / "labels.json").write_text(json.dumps({DRIVE: "ok", PWM: 5}))
    assert Labels(tmp_path).all() == {DRIVE: "ok"}
    (tmp_path / "labels.json").write_text("[]")
    assert Labels(tmp_path).all() == {}


def test_move(tmp_path: Path) -> None:
    """The label of a fan follows its PWM file to a new hwmon number, and is kept on disk."""
    labels = Labels(tmp_path)
    labels.set("/sys/class/hwmon/hwmon2/pwm1", "Back 1")
    labels.move({"/sys/class/hwmon/hwmon2/pwm1": "/sys/class/hwmon/hwmon7/pwm1"})
    labels.move({"/sys/class/hwmon/hwmon2/pwm5": "/sys/class/hwmon/hwmon7/pwm5"})  # no label: nothing to do
    assert Labels(tmp_path).all() == {"/sys/class/hwmon/hwmon7/pwm1": "Back 1"}


def test_move_of_two_chips_that_swap(tmp_path: Path) -> None:
    """Two chips swap their hwmon numbers at a boot: each label follows its own fan, also when only one has a label."""
    first, second = "/sys/class/hwmon/hwmon2/pwm1", "/sys/class/hwmon/hwmon3/pwm1"
    labels = Labels(tmp_path)
    labels.set(first, "Front")
    labels.set(second, "Rear")
    labels.set(DRIVE, "Disk")
    labels.move({first: second, second: first})
    assert Labels(tmp_path).all() == {second: "Front", first: "Rear", DRIVE: "Disk"}
    labels.remove({first})
    labels.move({first: second, second: first})
    assert Labels(tmp_path).all() == {first: "Front", DRIVE: "Disk"}


@pytest.mark.parametrize("content", [b"[" * 100000, b'{"a": "\xe9"}'])
def test_a_broken_file_starts_empty(tmp_path: Path, content: bytes) -> None:
    """labels.json nested too deep or not UTF-8: no labels, never a failed start."""
    (tmp_path / "labels.json").write_bytes(content)
    assert Labels(tmp_path).all() == {}


def test_remove(tmp_path: Path) -> None:
    """remove drops the labels of these keys only, and writes nothing when there is none."""
    labels = Labels(tmp_path)
    labels.set("/dev/disk/by-id/ata-A", "Parity")
    labels.set("/dev/disk/by-id/wwn-0x1", "Old")
    labels.set("/sys/class/hwmon/hwmon2/pwm1", "Front")
    labels.remove({"/dev/disk/by-id/wwn-0x1", "/dev/disk/by-id/ata-A"})
    assert labels.all() == {"/sys/class/hwmon/hwmon2/pwm1": "Front"}
    assert Labels(tmp_path).all() == labels.all()
    (tmp_path / "labels.json").unlink()
    labels.remove({"/dev/nothing"})
    assert not (tmp_path / "labels.json").exists()


def test_reading_never_waits_for_a_write(tmp_path: Path) -> None:
    """A name that is being saved on a disk that does not answer holds neither the page nor the alerts, which show the names."""
    labels = Labels(tmp_path)
    labels.set(PWM, "Front")
    with ThreadPoolExecutor(1) as other, labels._lock:
        assert other.submit(labels.all).result(timeout=2) == {PWM: "Front"}
