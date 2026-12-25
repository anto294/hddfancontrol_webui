"""Names that people give to fans and drives ("Front fan", "Parity drive").

They live in /config/labels.json, apart from the settings, because they only
change what the web UI shows: renaming a fan never restarts fan control.
A drive is named by its stable /dev/disk/by-id path, never by sdX, which can
change at the next boot; a fan by its PWM file, the fans of a BMC
(experimental) by BMC_PWM.
"""

from __future__ import annotations

import json
import logging
import threading
import unicodedata
from collections.abc import Mapping
from collections.abc import Set as AbstractSet
from pathlib import Path

from .const import BMC_PWM
from .settings import is_dev_path, is_sys_path
from .storage import write_atomic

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
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return
        except Exception as err:  # unreadable, not UTF-8, nested too deep: never a failed start
            _LOGGER.error("Cannot read %s, starting without labels: %r", self.path, err)
            return
        if isinstance(data, dict):
            self._labels = {k: v for k, v in data.items() if isinstance(k, str) and isinstance(v, str)}

    def all(self) -> dict[str, str]:
        """Return every label. Never waits for a change that is being written: it puts another dict in place when it is done."""
        return dict(self._labels)

    def move(self, moves: dict[str, str]) -> None:
        """Give each label to its new path ({old: new}), when the PWM files of fans moved to other hwmon numbers.

        All at once: two chips can swap their numbers, and one label after
        the other would overwrite the second with the first.
        """
        with self._lock:
            moved = {new: self._labels[old] for old, new in moves.items() if old in self._labels and old != new}
            if not moved:
                return
            labels = {path: label for path, label in self._labels.items() if path not in moves} | moved
            write_atomic(self.path, json.dumps(labels, indent=2, ensure_ascii=False) + "\n")
            self._labels = labels

    def remove(self, keys: AbstractSet[str]) -> None:
        """Remove the labels of these keys (a drive deleted with its names). Blocking."""
        with self._lock:
            if not keys & self._labels.keys():
                return
            labels = {key: label for key, label in self._labels.items() if key not in keys}
            write_atomic(self.path, json.dumps(labels, indent=2, ensure_ascii=False) + "\n")
            self._labels = labels

    def set(self, key: str, label: str) -> dict[str, str]:
        """Set the label of a drive or a fan; an empty label removes it. Return every label."""
        return self.update({key: label})

    def update(self, changes: Mapping[str, str]) -> dict[str, str]:
        """Set these labels at once, or none when one of them cannot be stored; an empty one is removed. Return every label."""
        with self._lock:
            labels = self._changed(changes)
            write_atomic(self.path, json.dumps(labels, indent=2, ensure_ascii=False) + "\n")
            self._labels = labels
            return dict(labels)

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
