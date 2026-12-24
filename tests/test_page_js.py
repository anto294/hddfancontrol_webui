"""Tests of the page's scripts that need no browser, run with node (skipped without it)."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from hddfancontrol_webui import const
from hddfancontrol_webui.settings import from_dict

STATIC = Path(__file__).parent.parent / "hddfancontrol_webui" / "static"
NODE = shutil.which("node")


def function_source(script: str, name: str) -> str:
    """The source of a top-level function of a static script, up to its closing brace at the start of a line."""
    text = (STATIC / script).read_text(encoding="utf-8")
    match = re.search(rf"^(?:async )?function {name}\(.*?^\}}$", text, re.MULTILINE | re.DOTALL)
    assert match is not None, name
    return match.group(0)


def run_node(program: str) -> Any:
    """What a program for node writes, read as JSON."""
    result = subprocess.run(
        [NODE or "node", "-e", program], capture_output=True, text=True, timeout=30, check=True
    )  # noqa: S603  # node and our own script
    return json.loads(result.stdout)


def test_the_logs_tab_lists_every_source() -> None:
    """Each source of the log (const.py) can be chosen alone in the Logs tab."""
    page = (STATIC / "index.html").read_text(encoding="utf-8")
    listed = re.search(r'<select id="log-source".*?</select>', page, re.DOTALL)
    assert listed is not None
    sources = {value for name, value in vars(const).items() if name.startswith("SOURCE_")}
    assert set(re.findall(r"<option>([^<]+)</option>", listed.group(0))) == sources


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
def test_wizard_document_is_one_the_server_takes() -> None:
    """The guided setup drops the limits of drives not chosen and a target over its maximum; the rest of the settings stays."""
    program = function_source("wizard.js", "wizardDriveId") + function_source("wizard.js", "wizardDocument") + """
const ids = (n) => [`/dev/disk/by-id/wwn-${n}`, `/dev/disk/by-id/ata-${n}`];
globalThis.PRESETS = { cool: { min: 30, max: 45 } };
globalThis.SPIN_DOWN = { never: 0 };
globalThis.SAFE_START = 200;
globalThis.SAFE_STOP = 75;
globalThis.BMC_PWM = "ipmi:fans";
globalThis.wizard = { preset: "cool", spinDown: "never", drives: new Set([ids(1)[0]]), pwms: new Set(["/sys/class/hwmon/hwmon1/pwm1"]), measured: {} };
globalThis.state = {
  hardware: { drives: [{ name: "sda", ids: ids(1) }, { name: "sdb", ids: ids(2) }] },
  settings: { interval_s: 30, target_temp: 46, drive_limits: { [ids(1)[1]]: { max: 44 }, [ids(2)[0]]: { max: 44 }, "/dev/disk/by-id/wwn-9": { max: 44 } } },
};
process.stdout.write(JSON.stringify(wizardDocument()));
"""
    document = run_node(program)
    assert document["drive_limits"] == {"/dev/disk/by-id/wwn-1": {"max": 44}} and document["target_temp"] == 40
    settings = from_dict(document)
    assert settings.interval_s == 30 and settings.drives == ("/dev/disk/by-id/wwn-1",)


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_wizard_ends_manual_control_when_the_fan_cannot_be_written() -> None:
    """identify() turns manual control on, then writes the fan: when that fails, manual control must not stay on."""
    program = function_source("wizard.js", "identify") + """
const calls = [];
globalThis.state = { status: { manual: false } };
globalThis.stopIdentify = () => {};
globalThis.alertBanner = () => {};
globalThis.errorText = String;
globalThis.pollStatus = () => {};
globalThis.api = async (method, path, body) => {
  calls.push([path, body.enabled ?? null]);
  if (path.endsWith("/pwm")) throw new Error("write failed");
};
(async () => {
  await identify("/sys/class/hwmon/hwmon1/pwm1");
  state.status.manual = true; // turned on by the user in the Fans tab: not ours to end
  await identify("/sys/class/hwmon/hwmon1/pwm1");
  process.stdout.write(JSON.stringify(calls));
})();
"""
    pwm = ["/api/manual/pwm", None]
    assert run_node(program) == [["/api/manual", True], pwm, ["/api/manual", False], pwm]


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_a_sensor_line_skips_the_missing_sensors() -> None:
    """The sensors of a sample are those of the settings that are on the host: a missing one gives no name or range to the next."""
    program = function_source("app.js", "sensorLine") + """
const el = (tag, attrs, ...children) => ({ ...attrs, children });
const t = (key) => key;
const icon = () => null;
const bar = () => null;
const fmtTemp = (value) => String(value);
const hwmons = [
  { path: "/sys/class/hwmon/hwmon11/temp1_input", temp_min: 20, temp_max: 30 },
  { path: "/sys/class/hwmon/hwmon2/temp1_input", temp_min: 40, temp_max: 80 },
];
const hardware = { hwmons: [{ name: "nct6798", temps: [{ path: "/sys/class/hwmon/hwmon2/temp1_input", label: "SYSTIN" }] }] };
const out = [];
for (const missing of [undefined, [], ["/sys/class/hwmon/hwmon11/temp1_input"]]) {
  globalThis.state = { settings: { hwmons }, hardware, status: { missing_hwmons: missing } };
  const line = sensorLine(0, "nct6775.656/1", 45);
  out.push([line.class, line.children[1].children[0].text]);
}
process.stdout.write(JSON.stringify(out));
"""
    # Read with the range of the missing sensor (20 to 30 °C), 45 °C would show as hot.
    hot, named = ["meter drive hot", "nct6775.656/1"], ["meter drive mild", "nct6798 · SYSTIN"]
    assert run_node(program) == [hot, hot, named]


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


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_the_page_follows_the_settings_of_the_server() -> None:
    """A new revision in the status makes the page read the settings again, once; an open form is drawn again when nothing is lost."""
    program = function_source("settings.js", "takeSettings") + function_source("settings.js", "followSettings") + """
const calls = [];
let fail = false;
let touched = false;
globalThis.state = { status: { settings_revision: 1 }, tab: "overview", settingsRevision: null, formRevision: null, followingSettings: false };
globalThis.api = async (method, path) => {
  calls.push(path);
  if (fail) throw new Error("network down");
  return path === "/api/labels" ? { a: "Front" } : { settings: { n: state.status.settings_revision }, source: "file", revision: state.status.settings_revision };
};
globalThis.pollHardware = async () => calls.push("hardware");
globalThis.settingsTouched = () => touched;
globalThis.renderSettings = () => {
  calls.push("form");
  state.formRevision = state.settingsRevision;
};
const out = [];
const round = async () => {
  await followSettings();
  out.push(calls.splice(0));
};
(async () => {
  fail = true; // the first reading of the page failed too: the next status tries again
  await round();
  fail = false;
  await Promise.all([followSettings(), round()]); // two statuses at once
  await round();
  state.tab = "settings"; // showTab drew the form
  state.formRevision = 1;
  state.status = { settings_revision: 2 }; // a chip came back
  touched = true;
  await round();
  touched = false;
  await round();
  await round();
  process.stdout.write(JSON.stringify([out, state.settings, state.settingsSource, state.settingsRevision, state.labels]));
})();
"""
    read = ["/api/settings", "/api/labels"]
    rounds, *kept = run_node(program)
    # Typed values are not lost: the form is drawn again only at the first status that finds it untouched.
    assert rounds == [read, read, ["hardware"], [*read, "hardware"], ["form"], []]
    assert kept == [{"n": 2}, "file", 2, {"a": "Front"}]


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_a_form_in_use_is_not_drawn_again() -> None:
    """The Settings form counts as touched while a field has the focus or holds something else than when it was drawn."""
    program = function_source("settings.js", "formFields") + function_source("settings.js", "settingsTouched") + """
const fields = [{ type: "number", value: "30" }, { type: "checkbox", value: "on", checked: true }];
globalThis.$ = () => ({ querySelectorAll: () => fields });
const node = (inForm) => ({ matches: () => inForm });
globalThis.document = { activeElement: node(false) };
globalThis.state = { formRevision: null, formDrawn: "" };
const out = [settingsTouched()]; // never drawn: nothing to lose
state.formRevision = 4;
state.formDrawn = formFields();
out.push(settingsTouched());
document.activeElement = node(true);
out.push(settingsTouched());
document.activeElement = null;
fields[1].checked = false;
out.push(settingsTouched());
fields[1].checked = true;
fields[0].value = "31";
out.push(settingsTouched());
fields[0].value = "30";
out.push(settingsTouched());
process.stdout.write(JSON.stringify(out));
"""
    assert run_node(program) == [False, False, True, True, True, False]


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_a_save_names_the_revision_of_its_form() -> None:
    """The form is saved with the revision it was drawn from, not the newest the page has read; the guided setup with that one."""
    program = "".join(
        function_source(script, name)
        for script, name in (("settings.js", "takeSettings"), ("settings.js", "saveSettings"), ("wizard.js", "saveWizard"))
    )
    program += """
const sent = [];
globalThis.state = { settingsRevision: 5, formRevision: 3 };
globalThis.$ = () => ({});
globalThis.t = (key) => key;
for (const name of ["showProblems", "renderSettings", "pollStatus", "closeWizard"]) globalThis[name] = () => {};
globalThis.collectSettings = () => ({ interval_s: 20 });
globalThis.wizardDocument = () => ({ interval_s: 30 });
globalThis.api = async (method, path, body) => {
  sent.push([method, path, body]);
  return { settings: {}, source: "file", revision: 8 };
};
(async () => {
  await saveSettings({ preventDefault: () => {} });
  sent.push(state.settingsRevision);
  await saveWizard({});
  process.stdout.write(JSON.stringify(sent));
})();
"""
    assert run_node(program) == [
        ["PUT", "/api/settings", {"interval_s": 20, "revision": 3}],
        8,
        ["PUT", "/api/settings", {"interval_s": 30, "revision": 8}],
    ]
