"""Where each drive sits in the case: a grid of bays, so a drive to pull is found at once.

Kept in /config/bays.json, apart from the settings: like the names, it only
changes what the web UI shows. A bay holds a drive by its stable
/dev/disk/by-id path, or nothing.
"""

from __future__ import annotations

import json
import logging
import threading
from collections.abc import Set as AbstractSet
from pathlib import Path
from typing import Any

from .settings import is_dev_path
from .storage import reason, set_aside, write_atomic

_LOGGER = logging.getLogger(__name__)

BAYS_FILE = "bays.json"
MAX_SIDE = 12


# ---------------------------
#   BayError
# ---------------------------
class BayError(ValueError):
    """A bay map that cannot be stored: code is error.<code> of the web UI, params its placeholders."""

    def __init__(self, code: str, field: str = "", **params: Any) -> None:
        """Keep the code, what of the map is wrong, and the values that the text needs."""
        self.code = code
        self.problems = [{"field": field, "code": code, "params": params}]
        super().__init__(code)


# ---------------------------
#   _side
# ---------------------------
def _side(data: dict[str, Any], name: str) -> int:
    """The number of rows or of columns of a map, from 0 to MAX_SIDE."""
    value = data.get(name)
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= MAX_SIDE:
        raise BayError("out_of_range", name, min=0, max=MAX_SIDE)
    return value


# ---------------------------
#   check_bays
# ---------------------------
def check_bays(data: Any) -> dict[str, Any]:
    """Check a bay map {rows, cols, slots}: slots has rows × cols entries, each a drive path or ""."""
    if not isinstance(data, dict):
        raise BayError("invalid_document")
    rows, cols, slots = _side(data, "rows"), _side(data, "cols"), data.get("slots", [])
    if not isinstance(slots, list) or len(slots) != rows * cols:
        raise BayError("invalid_document")
    if not all(isinstance(slot, str) and (not slot or is_dev_path(slot)) for slot in slots):
        raise BayError("invalid_dev_path")
    filled = [slot for slot in slots if slot]
    if len(set(filled)) != len(filled):
        raise BayError("duplicate")
    return {"rows": rows, "cols": cols, "slots": list(slots)}


# ---------------------------
#   Bays
# ---------------------------
class Bays:
    """Read and change the bay map."""

    def __init__(self, config_dir: Path) -> None:
        """Read bays.json, or start without a map."""
        self.path = config_dir / BAYS_FILE
        self._lock = threading.Lock()
        self._map: dict[str, Any] = {"rows": 0, "cols": 0, "slots": []}
        # Whether there is a file that could not be read: the next map does not simply take its place (set).
        self._unread = False
        # Counts the changes, for the pages that are open: another one may have made them.
        self.revision = 0
        try:
            self._map = check_bays(json.loads(self.path.read_text(encoding="utf-8")))
        except FileNotFoundError:
            return
        except Exception as err:  # unreadable, not UTF-8, nested too deep: never a failed start
            _LOGGER.error("Cannot read %s, starting without a bay map (HFC-604): %s", self.path, reason(err))
            self._unread = True

    def get(self) -> dict[str, Any]:
        """The bay map. Never waits for a change that is being written: it puts another map in place when it is done."""
        bay_map = self._map
        return dict(bay_map, slots=list(bay_map["slots"]))

    def set(self, data: Any) -> dict[str, Any]:
        """Check and store a new bay map. Blocking."""
        checked = check_bays(data)
        with self._lock:
            if self._unread:  # whoever made this map saw none
                _LOGGER.warning("%s could not be read (HFC-604): it is kept as %s", self.path, set_aside(self.path))
                self._unread = False
            write_atomic(self.path, json.dumps(checked, indent=2) + "\n")
            self._map = checked
            self.revision += 1
            return dict(checked, slots=list(checked["slots"]))

    def clear(self, drives: AbstractSet[str]) -> bool:
        """Empty the bays that hold one of these drives (a drive deleted with its names); True when one did. Blocking."""
        with self._lock:
            slots = ["" if slot in drives else slot for slot in self._map["slots"]]
            if slots == self._map["slots"]:
                return False
            cleared = dict(self._map, slots=slots)
            write_atomic(self.path, json.dumps(cleared, indent=2) + "\n")
            self._map = cleared
            self.revision += 1
            return True
