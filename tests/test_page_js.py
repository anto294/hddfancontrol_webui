"""Tests of the page's scripts that need no browser, run with node (skipped without it)."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

STATIC = Path(__file__).parent.parent / "hddfancontrol_webui" / "static"
NODE = shutil.which("node")


def function_source(script: str, name: str) -> str:
    """The source of a top-level function of a static script, up to its closing brace at the start of a line."""
    text = (STATIC / script).read_text(encoding="utf-8")
    match = re.search(rf"^function {name}\(.*?^\}}$", text, re.MULTILINE | re.DOTALL)
    assert match is not None, name
    return match.group(0)


def run_node(program: str) -> Any:
    """What a program for node writes, read as JSON."""
    result = subprocess.run(
        [NODE or "node", "-e", program], capture_output=True, text=True, timeout=30, check=True
    )  # noqa: S603  # node and our own script
    return json.loads(result.stdout)


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_every_survives_a_failing_round() -> None:
    """A round of every() that throws is logged and the next round is still scheduled."""
    program = function_source("app.js", "every") + """
const queue = [];
globalThis.setTimeout = (fn) => queue.push(fn);
globalThis.document = { hidden: false };
const errors = [];
console.error = (error) => errors.push(String(error));
let calls = 0;
every(10, async () => {
  calls += 1;
  if (calls === 1) throw new Error("network down");
});
(async () => {
  for (let i = 0; i < 3 && queue.length; i++) await queue.shift()();
  process.stdout.write(JSON.stringify({ calls, errors, pending: queue.length }));
})();
"""
    assert run_node(program) == {"calls": 3, "errors": ["Error: network down"], "pending": 1}


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_chosen_drives_keep_those_away() -> None:
    """A drive that is not on the host keeps its place in the fan groups and the limits; an interface name has none."""
    program = "".join(
        function_source(script, name)
        for script, name in (
            ("app.js", "shortPath"),
            ("app.js", "shortModel"),
            ("app.js", "driveLabelById"),
            ("settings.js", "chosenDrives"),
            ("settings.js", "otherDrives"),
            ("settings.js", "driveKey"),
        )
    )
    program += """
const ids = ["/dev/disk/by-id/wwn-1", "/dev/disk/by-id/ata-X_1"];
const away = "/dev/disk/by-id/wwn-2";
globalThis.state = { labels: { [away]: "Spare" }, hardware: { drives: [{ name: "sda", model: "ATA X1", ids }] } };
const line = { dataset: { drive: "sda" }, querySelector: (q) => (q.includes("drive_use") ? { checked: true } : { value: ids[1] }) };
const nodes = { "drive-list": { querySelectorAll: () => [line] }, "other-drives": { value: ` ${away}  ata /dev/sdz ${away}` } };
globalThis.$ = (id) => nodes[id];
process.stdout.write(JSON.stringify([chosenDrives().map((d) => [d.key, d.id, d.name]), [ids[0], away].map(driveKey)]));
"""
    away = "/dev/disk/by-id/wwn-2"
    assert run_node(program) == [
        [["sda", "/dev/disk/by-id/ata-X_1", "X1"], [away, away, "Spare"], ["/dev/sdz", "/dev/sdz", "sdz"]],
        ["sda", away],
    ]


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_bay_editor_keeps_a_drive_that_is_away() -> None:
    """The bay of a drive that is not on the host still shows it, so saving the map does not empty it."""
    names = (("app.js", "shortPath"), ("app.js", "shortModel"), ("app.js", "driveLabelById"), ("drives.js", "renderBayEditor"))
    program = "".join(function_source(script, name) for script, name in names)
    program += """
const ids = ["/dev/disk/by-id/wwn-1", "/dev/disk/by-id/ata-X_1"];
const away = "/dev/disk/by-id/wwn-2";
globalThis.state = { labels: {}, settings: null, hardware: { drives: [{ name: "sda", model: "X1", ids }] }, bays: { rows: 1, cols: 3, slots: [ids[1], away, ""] } };
globalThis.bayMove = {};
globalThis.t = (key) => key;
globalThis.icon = () => null;
const selects = [];
globalThis.el = (tag, attributes, ...children) => {
  const node = { tag, ...attributes, children, append: (child) => children.push(child) };
  if (tag === "select") selects.push(node);
  return node;
};
const editor = { querySelectorAll: () => [], replaceChildren: () => {} };
const nodes = { "bay-rows": { value: "1" }, "bay-cols": { value: "3" }, "bay-editor": editor };
globalThis.$ = (id) => nodes[id];
renderBayEditor();
const shown = selects.map((select) => (select.children.find((option) => option.selected) || { value: "" }).value);
process.stdout.write(JSON.stringify([shown, selects[0].children.map((option) => option.text)]));
"""
    assert run_node(program) == [
        ["/dev/disk/by-id/wwn-1", "/dev/disk/by-id/wwn-2", ""],
        ["—", "X1 · sda", "wwn-2 · settings.not_found"],
    ]


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_latest_drives_leaves_the_sensors_out() -> None:
    """The extra sensors of a sample are no drives: not in the list, the hottest or the count."""
    program = function_source("app.js", "latestDrives") + """
const out = [];
for (const latest of [
  null,
  { temps: { "sda X": 41, "sdb Y": null, "coretemp.0/1": 60 }, sensors: [["coretemp.0/1", 60]] },
  { temps: { "sda X": 41 } },
]) {
  globalThis.state = { status: { latest } };
  out.push(latestDrives());
}
process.stdout.write(JSON.stringify(out));
"""
    assert run_node(program) == [[], [["sda X", 41], ["sdb Y", None]], [["sda X", 41]]]
