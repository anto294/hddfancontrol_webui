"""Names that people give to fans and drives ("Front fan", "Parity drive").

They live in /config/labels.json, apart from the settings, because they only
change what the web UI shows: renaming a fan never restarts fan control.
A drive is named by its stable /dev/disk/by-id path, never by sdX, which can
change at the next boot; a fan by its PWM file, the fans of a BMC
(experimental) by BMC_PWM.
"""

from __future__ import annotations

import contextlib
import json
import logging
import threading
import unicodedata
from collections.abc import Mapping
from collections.abc import Set as AbstractSet
from pathlib import Path

from .const import BMC_PWM
from .settings import is_dev_path, is_sys_path
from .storage import reason, set_aside, write_atomic

_LOGGER = logging.getLogger(__name__)

LABELS_FILE = "labels.json"
MAX_LABEL_LENGTH = 40
MAX_LABELS = 500


# ---------------------------
#   LabelError
# ---------------------------
class LabelError(ValueError):
    """A label that cannot be stored; the code is translated by the web UI."""

    def __init__(self, code: str) -> None:
        """Keep the code."""
        self.code = code
        super().__init__(code)


# ---------------------------
#   Labels
# ---------------------------
class Labels:
    """Read and change the labels."""

    def __init__(self, config_dir: Path) -> None:
        """Read labels.json, or start empty."""
        self.path = config_dir / LABELS_FILE
        self._lock = threading.Lock()
        self._labels: dict[str, str] = {}
        # Whether there is a file that could not be read: no change may simply write over it (_save).
        self._unread = False
        # Counts the changes, for the pages that are open: another one may have made them.
        self.revision = 0
        try:
            self._labels = self._read()
        except Exception as err:  # unreadable, not UTF-8, nested too deep: never a failed start
            _LOGGER.error("Cannot read %s, starting without labels (HFC-604): %s", self.path, reason(err))
            self._unread = True

    def _read(self) -> dict[str, str]:
        """The labels of the file; none without one. Raises whatever keeps it from being read. Blocking."""
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        if not isinstance(data, dict):
            raise ValueError("no names in it")
        return {k: v for k, v in data.items() if isinstance(k, str) and isinstance(v, str)}

    def _ready(self) -> None:
        """Before a change: the labels that the start could not read, if they can be read now. The lock is held. Blocking."""
        if self._unread:
            with contextlib.suppress(Exception):  # still not: _save sets the file aside
                self._labels, self._unread = self._read(), False
                self.revision += 1

    def _save(self, labels: dict[str, str]) -> None:
        """Write the labels, then put them in place; a file that cannot be read is kept under another name. The lock is held."""
        if self._unread:
            _LOGGER.warning("%s could not be read (HFC-604): it is kept as %s", self.path, set_aside(self.path))
            self._unread = False
        write_atomic(self.path, json.dumps(labels, indent=2, ensure_ascii=False) + "\n")
        self._labels = labels
        self.revision += 1

    def all(self) -> dict[str, str]:
        """Return every label. Never waits for a change that is being written: it puts another dict in place when it is done."""
        return dict(self._labels)

    def move(self, moves: dict[str, str]) -> None:
        """Give each label to its new path ({old: new}), when the PWM files of fans moved to other hwmon numbers.

        All at once: two chips can swap their numbers, and one label after
        the other would overwrite the second with the first.
        """
        with self._lock:
            self._ready()
            moved = {new: self._labels[old] for old, new in moves.items() if old in self._labels and old != new}
            if not moved:
                return
            self._save({path: label for path, label in self._labels.items() if path not in moves} | moved)

    def remove(self, keys: AbstractSet[str]) -> None:
        """Remove the labels of these keys (a drive deleted with its names). Blocking."""
        with self._lock:
            self._ready()
            if keys & self._labels.keys():
                self._save({key: label for key, label in self._labels.items() if key not in keys})

    def set(self, key: str, label: str) -> dict[str, str]:
        """Set the label of a drive or a fan; an empty label removes it. Return every label."""
        return self.update({key: label})

    def update(self, changes: Mapping[str, str]) -> dict[str, str]:
        """Set these labels at once, or none when one of them cannot be stored; an empty one is removed. Return every label."""
        with self._lock:
            self._ready()
            self._save(self._changed(changes))
            return dict(self._labels)

    def check(self, changes: Mapping[str, str]) -> None:
        """Raise LabelError when update() would refuse these labels; nothing is stored."""
        with self._lock:
            self._changed(changes)

    def _changed(self, changes: Mapping[str, str]) -> dict[str, str]:
        """Every label with these changes, checked. The lock is held."""
        labels = dict(self._labels)
        for key, label in changes.items():
            if not (is_dev_path(key) or is_sys_path(key) or key == BMC_PWM):
                raise LabelError("invalid_label_key")
            label = " ".join(label.split())
            if len(label) > MAX_LABEL_LENGTH or any(unicodedata.category(c).startswith("C") for c in label):
                raise LabelError("invalid_label")
            if label:
                labels[key] = label
            else:
                labels.pop(key, None)
        if len(labels) > MAX_LABELS:
            raise LabelError("too_many_labels")
        return labels
