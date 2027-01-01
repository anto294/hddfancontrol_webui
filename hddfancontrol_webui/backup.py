"""A backup: the settings and the names of drives and fans in one JSON document, for the page to export and import.

A fan, an extra sensor and the name of a fan go by a path with a hwmon
number, which can change at any boot: when a backup comes back, the same path
may be of another chip. So the document has the chip of each one, and an
import takes the path where that chip is now, never another chip's. A drive
goes by its /dev/disk/by-id path, which stays.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from .hardware import Hardware, stable_chip
from .settings import NOTIFY_MASK, Hwmon, Pwm, Settings, from_dict, is_chip_path, is_pwm_path

BACKUP_KIND = "hddfancontrol-webui-backup"
# 2: with "chips". Version 1 (up to 0.16.0) has only the chips of the settings, and any release reads both.
BACKUP_VERSION = 2


# ---------------------------
#   BackupError
# ---------------------------
class BackupError(ValueError):
    """The document is no backup of the web UI."""


# ---------------------------
#   Backup
# ---------------------------
@dataclass
class Backup:
    """A backup that was read: its settings, checked, the names, and the chip of each hwmon folder it is known for."""

    settings: Settings
    labels: dict[str, str] = field(default_factory=dict)
    chips: dict[str, str] = field(default_factory=dict)


# ---------------------------
#   make_backup
# ---------------------------
def make_backup(settings: Settings, labels: Mapping[str, str], hardware: Hardware) -> dict[str, Any]:
    """The document to export. Blocking.

    notify_url is masked, as in every answer. chips tells whose hwmon number
    the names have: a fan can have one without being in the settings, which
    keep the chip of their own fans and sensors.
    """
    chips = {}
    for key in labels:
        if is_pwm_path(key) and hardware.exists(key) and (chip := hardware.chip_of(key)) is not None:
            chips[os.path.dirname(key)] = chip
    return {
        "kind": BACKUP_KIND,
        "version": BACKUP_VERSION,
        "exported": datetime.now(UTC).isoformat(timespec="seconds"),
        "settings": settings.masked_dict(),
        "labels": dict(labels),
        "chips": chips,
    }


# ---------------------------
#   read_backup
# ---------------------------
def read_backup(data: Any, current: Settings) -> Backup:
    """Read a document that make_backup wrote (or the page of an older release); raise BackupError or SettingsError.

    A backup has notify_url masked: the address in force is kept.
    """
    if not isinstance(data, dict) or data.get("kind") != BACKUP_KIND or not isinstance(data.get("settings"), dict):
        raise BackupError("no backup of the web UI")
    document = dict(data["settings"])
    if isinstance(document.get("notify_url"), str) and NOTIFY_MASK in document["notify_url"]:
        document["notify_url"] = current.notify_url
    settings = from_dict(document)
    labels, chips = data.get("labels"), data.get("chips")
    known: dict[str, set[str]] = {}
    for folder, chip in chips.items() if isinstance(chips, dict) else ():
        if isinstance(chip, str) and is_chip_path(chip):
            known.setdefault(folder, set()).add(stable_chip(chip))
    items: list[Pwm | Hwmon] = [*settings.pwms, *settings.hwmons]
    for item in items:
        if item.chip is not None:
            known.setdefault(os.path.dirname(item.path), set()).add(item.chip)
    return Backup(
        settings=settings,
        labels={k: v for k, v in labels.items() if isinstance(v, str)} if isinstance(labels, dict) else {},
        # A folder with two chips (a fan whose chip was missing, at a path that was another's) tells nothing.
        chips={folder: owners.pop() for folder, owners in known.items() if len(owners) == 1},
    )


# ---------------------------
#   place_labels
# ---------------------------
def place_labels(backup: Backup, placed: Settings, hardware: Hardware) -> dict[str, str]:
    """The names of a backup, each fan's under its path now. Blocking.

    placed are the settings of the backup as they were applied, with the
    fans in the same order. The name of any other fan follows its chip; it is
    left out when the chip is not here, since its path may be another's. A
    name whose chip is not known stays at its path, as the drives' do.
    """
    moved = {old.path: new.path for old, new in zip(backup.settings.pwms, placed.pwms, strict=True)}
    labels = {}
    for key, label in backup.labels.items():
        where: str | None = moved.get(key, key)
        if key not in moved and is_pwm_path(key) and (chip := backup.chips.get(os.path.dirname(key))) is not None:
            where = hardware.locate(key, chip)
        if where is not None:
            labels[where] = label
    return labels
