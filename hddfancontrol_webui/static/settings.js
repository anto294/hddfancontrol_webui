"use strict";

// The Settings tab: the form, the curve chart, reset, notifications and backup.
// Loaded after app.js, whose helpers and state it uses; see app.js for the rules.

// ---------------------------------------------------------------------------
// Settings
// ---------------------------------------------------------------------------

function numberInput(name, value, attrs = {}) {
  return el("input", { type: "number", name, value: value ?? "", ...attrs });
}

// The fan wear check takes its baseline once a fan's history is this old
// (WEAR_BASELINE_AGE of monitor.py): a shorter history never gets there.
const WEAR_MIN_DAYS = 14;

function renderHistoryHint() {
  const days = Number($("settings-form").history_days.value);
  const hint = $("history-days-hint");
  hint.hidden = !(days > 0 && days < WEAR_MIN_DAYS);
  hint.textContent = t("settings.history_days_wear", { days: WEAR_MIN_DAYS });
}

function renderModeHelp() {
  const mode = $("settings-form").control_mode.value;
  $("mode-help").textContent = t(`settings.mode_help_${mode}`);
  renderCurve();
}

// The fan speed for each drive temperature, as the form now stands, with
// the hottest drive of the last sample as a dot. Curve mode: the minimum
// speed up to the minimum temperature, full speed from the maximum, a line
// in between. Auto mode: the speed is found by feedback, so only the target
// and the maximum (full speed) are drawn. Drawn at every status too, for the dot.
function renderCurve() {
  const box = $("curve-chart");
  const form = $("settings-form");
  const low = Number(form.drive_temp_min.value);
  const high = Number(form.drive_temp_max.value);
  const target = Number(form.target_temp.value);
  const minSpeed = Math.max(0, Math.min(100, Number(form.min_fan_speed_prct.value)));
  if (!Number.isFinite(low) || !Number.isFinite(high) || high <= low) {
    putNodes(box, []);
    return;
  }
  const width = Math.max(box.clientWidth, 300);
  const height = 170;
  const pad = { left: 44, right: 14, top: 10, bottom: 26 };
  const from = Math.floor(low - 10);
  const to = Math.ceil(high + 8);
  const x = (temp) => pad.left + ((temp - from) / (to - from)) * (width - pad.left - pad.right);
  const y = (pct) => pad.top + (1 - pct / 100) * (height - pad.top - pad.bottom);
  const chart = svg("svg", { viewBox: `0 0 ${width} ${height}`, width, height });
  for (const pct of [0, 50, 100]) {
    chart.append(svg("line", { x1: pad.left, x2: width - pad.right, y1: y(pct), y2: y(pct), class: "gridline" }));
    const label = svg("text", { x: pad.left - 6, y: y(pct) + 4, class: "axis", "text-anchor": "end" });
    label.textContent = `${pct}%`;
    chart.append(label);
  }
  for (const temp of niceTicks(from, to, 6)) {
    const label = svg("text", { x: x(temp), y: height - 8, class: "axis", "text-anchor": "middle" });
    label.textContent = `${temp}°`;
    chart.append(label);
  }
  const auto = form.control_mode.value === "auto";
  if (auto) {
    for (const [temp, cls] of [[target, "marker target"], [high, "marker max"]]) {
      if (!Number.isFinite(temp)) continue;
      chart.append(svg("line", { x1: x(temp), x2: x(temp), y1: y(0), y2: y(100), class: cls }));
    }
    chart.append(svg("path", { d: `M${x(high)},${y(100)}H${width - pad.right}`, class: "series c1" }));
  } else {
    chart.append(svg("path", { d: `M${x(from)},${y(minSpeed)}H${x(low)}L${x(high)},${y(100)}H${width - pad.right}`, class: "series c1" }));
  }
  const temps = latestDrives().map(([, value]) => value).filter((value) => value !== null);
  // In auto mode the dot sits at the speed the controller chose, when it runs.
  const autoSpeed = state.status && state.status.fans.auto.speed !== null ? state.status.fans.auto.speed * 100 : null;
  if (temps.length && (!auto || autoSpeed !== null)) {
    const hottest = Math.max(...temps);
    const curve = hottest <= low ? minSpeed : hottest >= high ? 100 : minSpeed + ((100 - minSpeed) * (hottest - low)) / (high - low);
    const cx = x(Math.max(from, Math.min(to, hottest)));
    const dot = svg("circle", { cx, cy: y(auto ? autoSpeed : curve), r: 5, class: `now ${tempLevel(hottest)}` });
    const title = svg("title");
    title.textContent = t("settings.curve_now", { temp: fmtTemp(hottest) });
    dot.append(title);
    chart.append(dot);
  }
  putNodes(box, [chart]);
}

// What the form shows of this moment beside its fields: how fast each fan turns, how warm each sensor is. The form is drawn
// again only when it has to be (followSettings), and these would be those of when it was.
function renderSettingsNow() {
  const fans = allPwms().map((pwm) => [pwm.path, fmtRpm(pwm.rpm)]);
  const sensors = state.hardware.hwmons.flatMap((device) => device.temps.map((temp) => [temp.path, fmtTemp(temp.celsius)]));
  const now = new Map([...fans, ...sensors]);
  for (const line of document.querySelectorAll("#pwm-list tr[data-path], #hwmon-list tr[data-path]")) {
    setText(line.querySelector(".reading"), now.get(line.dataset.path) || "–");
  }
  renderChoiceNotes("pwm-notes");
}

// Whether there is a settings.json to delete, a broken one too: without it there is nothing to go back from.
function settingsSaved() {
  return state.settingsSource === "file" || Boolean(state.status && state.status.settings_error);
}

function renderSettings() {
  const settings = state.settings;
  if (!settings) return;
  const form = $("settings-form");
  $("settings-source").textContent = t(`settings.source_${state.settingsSource}`);
  $("reset-settings").hidden = !settingsSaved();
  for (const name of ["control_mode", "drive_temp_min", "drive_temp_max", "target_temp", "min_fan_speed_prct", "interval_s", "average", "history_days", "history_write_s", "verbosity", "spin_down_time_s", "spin_down_command", "notify_url", "notify_format", "notify_language", "notify_repeat_h", ...CRON_FIELDS]) {
    form[name].value = settings[name];
  }
  form.restore_fan_settings.checked = settings.restore_fan_settings;
  renderNotifyMask();
  renderModeHelp();
  renderHistoryHint();

  // Drives: one row per drive, with the name to use and its own spin-down time.
  const drives = $("drive-list");
  drives.replaceChildren(
    headRow(t("settings.drive_controls"), t("settings.drive_monitor"), t("settings.drive"), t("labels.label"), t("settings.drive_name"), t("settings.spin_down_own")),
  );
  const known = new Set();
  for (const drive of driveRows(settings)) {
    drive.ids.forEach((id) => known.add(id));
    const about = drive.gone ? t("bays.missing") : `${drive.model} · ${fmtBytes(drive.size_bytes)}${drive.rotational === false ? " · SSD" : ""}`;
    const controls = drive.ids.find((id) => settings.drives.includes(id));
    const monitored = drive.ids.find((id) => settings.monitor_drives.includes(id));
    const chosen = controls || monitored;
    const select = el("select", { name: "drive_id", "aria-label": `${t("settings.drive_name")} · ${drive.name}` }, ...drive.ids.map((id) => el("option", { value: id, text: shortPath(id), selected: id === chosen })));
    const own = chosen && chosen in settings.spin_down_drives ? settings.spin_down_drives[chosen] : "";
    drives.append(
      el(
        "tr",
        { "data-drive": drive.name },
        el("td", {}, el("input", { type: "checkbox", name: "drive_use", checked: Boolean(controls), "aria-label": `${t("settings.drive_controls")} · ${drive.name}` })),
        el("td", {}, el("input", { type: "checkbox", name: "drive_monitor", checked: Boolean(monitored), "aria-label": `${t("settings.drive_monitor")} · ${drive.name}` })),
        el("td", {}, el("strong", { text: shortPath(drive.name) }), " ", el("span", { class: drive.gone ? "error small" : "muted small", text: about })),
        el("td", {}, labelInput(chosen || drive.ids[0], driveLabelById(drive.ids[0]))),
        el("td", {}, select),
        el("td", {}, numberInput("drive_spin", own, { min: 0, max: 86400, placeholder: settings.spin_down_time_s, "aria-label": `${t("settings.spin_down_own")} · ${drive.name}` })),
      ),
    );
  }
  $("other-drives").value = settings.drives.filter((d) => !known.has(d)).join(" ");

  // Fans: every PWM output that can be chosen, and the configured ones, missing or not.
  const pwms = $("pwm-list");
  pwms.replaceChildren(headRow(t("settings.use"), t("fans.output"), t("settings.start"), t("settings.stop"), t("fans.speed")));
  const configured = new Map(settings.pwms.map((pwm) => [pwm.path, pwm]));
  const rows = allPwms().filter((pwm) => !pwm.read_only || configured.has(pwm.path)).map((pwm) => ({ path: pwm.path, label: pwmLabel(pwm.path) }));
  for (const path of configured.keys()) {
    if (!rows.some((r) => r.path === path)) rows.push({ path, label: `${ltr(path)} (${t("fans.not_found")})` });
  }
  for (const item of rows) {
    const pwm = configured.get(item.path);
    pwms.append(
      el(
        "tr",
        { "data-path": item.path },
        el("td", {}, el("input", { type: "checkbox", name: "pwm_use", checked: Boolean(pwm), "aria-label": item.path })),
        el("td", {}, el("strong", { text: item.label }), el("br"), el("small", { class: "muted", text: ltr(item.path) })),
        el("td", {}, numberInput("pwm_start", pwm ? pwm.start : "", { min: 0, max: 255, placeholder: SAFE_START, "aria-label": `${t("settings.start")} · ${item.label}` })),
        el("td", {}, numberInput("pwm_stop", pwm ? pwm.stop : "", { min: 0, max: 255, placeholder: SAFE_STOP, "aria-label": `${t("settings.stop")} · ${item.label}` })),
        el("td", { class: "reading" }),
      ),
    );
  }

  for (const id of ["drive-list", "pwm-list"]) labelCells($(id));
  renderGroups(settings);
  renderLimits(settings);
  // The hints of the limits need the SMART data, and are drawn again when it comes.
  if (!state.smartData) readSmart().catch(() => {});

  // Extra hwmon temperatures.
  const hwmons = $("hwmon-list");
  hwmons.replaceChildren(headRow(t("settings.use"), t("settings.sensor"), t("settings.now"), t("settings.temp_min"), t("settings.temp_max")));
  const chosen = new Map(settings.hwmons.map((h) => [h.path, h]));
  // The temperatures of a BMC only show (overview): hddfancontrol cannot read them.
  const inputs = state.hardware.hwmons.flatMap((device) => device.temps.filter((temp) => !temp.path.startsWith("ipmi:")).map((temp) => ({ ...temp, name: `${device.name || device.hwmon} · ${temp.label}` })));
  for (const path of chosen.keys()) {
    if (!inputs.some((i) => i.path === path)) inputs.push({ path, name: `${ltr(path)} (${t("settings.not_found")})` });
  }
  for (const input of inputs) {
    const hwmon = chosen.get(input.path);
    hwmons.append(
      el(
        "tr",
        { "data-path": input.path },
        el("td", {}, el("input", { type: "checkbox", name: "hwmon_use", checked: Boolean(hwmon), "aria-label": input.path })),
        el("td", {}, el("strong", { text: input.name }), el("br"), el("small", { class: "muted", text: ltr(input.path) })),
        el("td", { class: "reading" }),
        el("td", {}, numberInput("hwmon_min", hwmon ? hwmon.temp_min : "", { step: 0.5, min: 0, max: 120, "aria-label": `${t("settings.temp_min")} · ${input.name}` })),
        el("td", {}, numberInput("hwmon_max", hwmon ? hwmon.temp_max : "", { step: 0.5, min: 0, max: 120, "aria-label": `${t("settings.temp_max")} · ${input.name}` })),
      ),
    );
  }
  labelCells($("hwmon-list"));
  renderSettingsNow();
  $("hwmon-chosen").textContent = chosen.size ? t("settings.hwmons_chosen", { count: chosen.size }) : "";
  const own = Object.keys(settings.drive_limits || {}).length;
  $("limit-chosen").textContent = own ? t("settings.limits_chosen", { count: own }) : "";
  $("advanced-summary").textContent = t("settings.advanced_summary", { interval: settings.interval_s, days: fmtUnit(settings.history_days, "day") });
  renderCron();
  state.formRevision = state.settingsRevision;
  state.formBasis = pageBasis();
  state.formDrawn = formFields();
  state.formSaved = JSON.stringify(collectSettings());
  renderUnsaved();
}

// The tab is opened. What was typed there before a look at another tab is still there: only the values of now are new.
function openSettings() {
  if (settingsTouched()) draw(renderSettingsNow, renderCurve);
  else renderSettings();
}

// Beside the button that saves: whether the form has something else than what was saved. Not every field that changes
// counts (settingsTouched): an open schedule has fields of its own, which are not saved.
function renderUnsaved() {
  const unsaved = state.formRevision !== null && JSON.stringify(collectSettings()) !== state.formSaved;
  $("unsaved").hidden = !unsaved;
  // "Saved and applied" was said of what the form had before.
  if (unsaved && $("save-result").classList.contains("ok")) $("save-result").textContent = "";
}

function discardSettings() {
  renderSettings();
  showProblems([]); // they belong to values that are gone
  $("save-result").textContent = "";
}

// Everything that can be typed or ticked in the form, as one text to compare. The names are saved on their own.
function formFields() {
  return JSON.stringify([...$("settings-form").querySelectorAll("input:not(.label-input), select")].map((field) => (field.type === "checkbox" ? field.checked : field.value)));
}

// Whether drawing the form again would lose something: a change not saved, or a field in use.
function settingsTouched() {
  if (state.formRevision === null) return false; // never drawn
  const active = document.activeElement;
  return Boolean(active && active.matches("#settings-form input, #settings-form select")) || formFields() !== state.formDrawn;
}

// The drives of the table: those of the host, then the chosen ones that are not on it now,
// to take them out. Such a one has its path for a name (as in chosenDrives).
function driveRows(settings) {
  const known = new Set(state.hardware.drives.flatMap((drive) => drive.ids));
  const gone = settings.drives.filter((id) => id.startsWith("/dev/disk/by-id/") && !known.has(id));
  return [...state.hardware.drives, ...gone.map((id) => ({ name: id, ids: [id], gone: true }))];
}

// The drives that control the fans as the form now stands, as {key, kernel, id, name}:
// those ticked in the drive table, then the paths under "Other drives" (a drive given by
// another name). The key of one that is not on the host now, or not in the table, is its
// path. Without those, a save while a drive is away would drop its own limits and its fan
// groups. An interface name such as "ata" is many drives: it has neither.
function chosenDrives() {
  const chosen = [];
  for (const line of $("drive-list").querySelectorAll("tr[data-drive]")) {
    if (!line.querySelector("[name=drive_use]").checked) continue;
    const drive = state.hardware.drives.find((d) => d.name === line.dataset.drive);
    const id = line.querySelector("[name=drive_id]").value;
    chosen.push({ key: line.dataset.drive, kernel: drive ? drive.name : "", id, name: driveLabelById(id) || shortModel(drive ? drive.model : "") || shortPath(line.dataset.drive) });
  }
  for (const id of new Set(otherDrives())) {
    if (id.startsWith("/")) chosen.push({ key: id, kernel: "", id, name: driveLabelById(id) || shortPath(id) });
  }
  return chosen;
}

// What is typed under "Other drives": paths and interface names.
function otherDrives() {
  return $("other-drives").value.split(/\s+/).filter(Boolean);
}

// The key in chosenDrives() of a drive of the settings (any of its stable names).
function driveKey(id) {
  const drive = state.hardware.drives.find((d) => d.ids.includes(id));
  return drive ? drive.name : id;
}

// Fan groups: for each fan ticked, the drives it follows (none ticked = every drive).
// The ticks typed so far survive a rebuild (a drive or fan ticked in the tables above).
function renderGroups(settings) {
  const box = $("group-list");
  const typed = new Map([...box.querySelectorAll("[data-fan]")].map((group) => [group.dataset.fan, new Set([...group.querySelectorAll("input:checked")].map((i) => i.value))]));
  const fresh = settings !== undefined;
  box.replaceChildren();
  const drives = chosenDrives();
  const fans = [...$("pwm-list").querySelectorAll("tr[data-path]")].filter((line) => line.querySelector("[name=pwm_use]").checked).map((line) => line.dataset.path);
  if (!fans.length || drives.length < 2) {
    box.append(el("p", { class: "muted small", text: t("settings.groups_none") }));
    return;
  }
  for (const path of fans) {
    const saved = (state.settings ? state.settings.pwms : []).find((pwm) => pwm.path === path);
    const ticked = !fresh && typed.has(path) ? typed.get(path) : new Set((saved ? saved.drives : []).map(driveKey));
    const group = el("fieldset", { class: "group", "data-fan": path }, el("legend", { text: pwmLabel(path) }));
    for (const drive of drives) {
      group.append(el("label", { class: "chip" }, el("input", { type: "checkbox", value: drive.key, checked: ticked.has(drive.key) }), ` ${drive.name} `, el("small", { class: "muted", text: drive.kernel })));
    }
    group.append(el("small", { class: "muted group-note", text: t("settings.groups_all") }));
    box.append(group);
  }
}

// The highest limits of its own that a drive can have (settings.py): NVMe, and SATA or SAS.
const MAX_DRIVE_TEMP = 80;
const MAX_SATA_TEMP = 70;

// Limits per drive: own minimum, target and maximum (empty = the common one),
// with the highest temperature the drive itself recommends as a hint.
function renderLimits(settings) {
  const table = $("limit-list");
  const typed = new Map([...table.querySelectorAll("tr[data-drive]")].map((line) => [line.dataset.drive, [...line.querySelectorAll("input")].map((i) => i.value)]));
  const fresh = settings !== undefined;
  const form = $("settings-form");
  table.replaceChildren(headRow(t("settings.drive"), t("settings.limit_min"), t("settings.limit_target"), t("settings.limit_max"), t("settings.limit_drive")));
  for (const drive of chosenDrives()) {
    const hardware = state.hardware.drives.find((d) => d.name === drive.key);
    const ids = hardware ? hardware.ids : [drive.id];
    const ownKey = state.settings ? Object.keys(state.settings.drive_limits || {}).find((id) => ids.includes(id)) : undefined;
    const own = ownKey ? state.settings.drive_limits[ownKey] : {};
    const values = !fresh && typed.has(drive.key) ? typed.get(drive.key) : ["min", "target", "max"].map((k) => own[k] ?? "");
    const top = drive.id.split("/").pop().includes("nvme") ? MAX_DRIVE_TEMP : MAX_SATA_TEMP;
    table.append(
      el(
        "tr",
        { "data-drive": drive.key, "data-id": drive.id },
        el("td", {}, el("strong", { text: drive.name }), " ", el("small", { class: "muted", text: drive.kernel })),
        el("td", {}, numberInput("limit_min", values[0], { step: 0.5, min: 0, max: top, placeholder: form.drive_temp_min.value, "aria-label": `${t("settings.limit_min")} · ${drive.name}` })),
        el("td", {}, numberInput("limit_target", values[1], { step: 0.5, min: 0, max: top, placeholder: form.target_temp.value, "aria-label": `${t("settings.limit_target")} · ${drive.name}` })),
        el("td", {}, numberInput("limit_max", values[2], { step: 0.5, min: 0, max: top, placeholder: form.drive_temp_max.value, "aria-label": `${t("settings.limit_max")} · ${drive.name}` })),
        el("td"),
      ),
    );
  }
  if (!table.querySelector("tr[data-drive]")) table.replaceChildren(el("tr", {}, el("td", { class: "muted small", text: t("settings.limits_none") })));
  labelCells(table);
  renderHints();
}

// Next to the limits of a drive, the highest temperature that it recommends for itself, to take it as the maximum. By
// itself, since the SMART data can come at any time (readSmart), and what is typed in the line stays.
function renderHints() {
  for (const line of $("limit-list").querySelectorAll("tr[data-drive]")) {
    const hardware = state.hardware.drives.find((d) => d.name === line.dataset.drive);
    const ids = hardware ? hardware.ids : [line.dataset.id];
    const smart = Object.entries(state.smartData || {}).find(([id]) => ids.includes(id));
    const recommended = smart ? smart[1].temp_limit ?? null : null;
    const use = () => (line.querySelector("[name=limit_max]").value = recommended);
    const hint =
      recommended === null
        ? el("span", { class: "muted", text: "–" })
        : el("button", { type: "button", class: "link", text: t("settings.limit_use", { temp: fmtTemp(recommended) }), title: t("settings.limit_use_help"), onclick: use });
    line.lastChild.replaceChildren(hint);
  }
}

// Each cell of a form table gets the title of its column (data-label): on a
// phone the rows become stacked blocks, and CSS shows the title over each field.
function labelCells(table) {
  const titles = [...table.querySelectorAll("tr:first-child th")].map((th) => th.textContent);
  for (const line of table.querySelectorAll("tr")) {
    [...line.children].forEach((cell, index) => {
      if (cell.tagName === "TD") cell.dataset.label = titles[index] || "";
      // The cell that names the row takes the whole width.
      if (cell.querySelector("strong")) cell.classList.add("row-name");
    });
  }
}

function optionalNumber(value) {
  return value === "" ? null : Number(value);
}

function collectSettings() {
  const form = $("settings-form");
  const doc = {};
  for (const name of ["drive_temp_min", "drive_temp_max", "target_temp", "min_fan_speed_prct", "interval_s", "average", "history_days", "history_write_s", "spin_down_time_s", "notify_repeat_h"]) {
    doc[name] = form[name].value === "" ? null : Number(form[name].value);
  }
  for (const name of ["control_mode", "verbosity", "spin_down_command", "notify_url", "notify_format", "notify_language"]) doc[name] = form[name].value;
  for (const name of CRON_FIELDS) doc[name] = form[name].value.trim();
  doc.restore_fan_settings = form.restore_fan_settings.checked;

  doc.drives = [];
  doc.spin_down_drives = {};
  // Monitored drives that are not in the table stay monitored. Not "on the host": one may have come back since the form was
  // drawn, and there is no tick for it here.
  const lines = [...$("drive-list").querySelectorAll("tr[data-drive]")];
  const found = new Set(lines.flatMap((line) => [...line.querySelector("[name=drive_id]").options].map((option) => option.value)));
  doc.monitor_drives = (state.settings ? state.settings.monitor_drives : []).filter((id) => !found.has(id));
  for (const line of lines) {
    const id = line.querySelector("[name=drive_id]").value;
    if (line.querySelector("[name=drive_monitor]").checked) doc.monitor_drives.push(id);
    if (!line.querySelector("[name=drive_use]").checked) continue;
    doc.drives.push(id);
    const own = line.querySelector("[name=drive_spin]").value;
    if (own !== "") doc.spin_down_drives[id] = Number(own);
  }
  for (const other of otherDrives()) {
    doc.drives.push(other);
    if (state.settings && other in state.settings.spin_down_drives) doc.spin_down_drives[other] = state.settings.spin_down_drives[other];
  }

  doc.pwms = [];
  for (const line of $("pwm-list").querySelectorAll("tr[data-path]")) {
    if (!line.querySelector("[name=pwm_use]").checked) continue;
    // The drives this fan follows, by the stable name chosen above; all ticked is the same as none.
    const group = $("group-list").querySelector(`[data-fan="${CSS.escape(line.dataset.path)}"]`);
    const ticked = group ? [...group.querySelectorAll("input:checked")].map((i) => i.value) : [];
    const drives = chosenDrives();
    const follows = ticked.length === drives.length ? [] : drives.filter((d) => ticked.includes(d.key)).map((d) => d.id);
    doc.pwms.push({
      path: line.dataset.path,
      start: optionalNumber(line.querySelector("[name=pwm_start]").value),
      stop: optionalNumber(line.querySelector("[name=pwm_stop]").value),
      drives: follows,
    });
  }

  doc.drive_limits = {};
  for (const line of $("limit-list").querySelectorAll("tr[data-drive]")) {
    const own = {};
    for (const key of ["min", "target", "max"]) {
      const value = line.querySelector(`[name=limit_${key}]`).value;
      if (value !== "") own[key] = Number(value);
    }
    if (Object.keys(own).length) doc.drive_limits[line.dataset.id] = own;
  }

  doc.hwmons = [];
  for (const line of $("hwmon-list").querySelectorAll("tr[data-path]")) {
    if (!line.querySelector("[name=hwmon_use]").checked) continue;
    const hwmon = { path: line.dataset.path };
    const low = optionalNumber(line.querySelector("[name=hwmon_min]").value);
    const high = optionalNumber(line.querySelector("[name=hwmon_max]").value);
    if (low !== null) hwmon.temp_min = low;
    if (high !== null) hwmon.temp_max = high;
    doc.hwmons.push(hwmon);
  }
  return doc;
}

// The column of a table that a problem is about, by the last part of its field.
const PROBLEM_COLUMNS = { start: "settings.start", stop: "settings.stop", temp_min: "settings.temp_min", temp_max: "settings.temp_max", min: "settings.limit_min", target: "settings.limit_target", max: "settings.limit_max" };

// What a problem of a table is about, as "Front · Start" for pwms.0.start: the fan, the sensor or the drive that is there in
// the document, and the column. A drive with limits or a time of its own is there by its path, which can have dots.
function problemPlace(field, doc = {}) {
  const [, list, place, column] = field.match(/^(\w+)\.(\/.*?)(?:\.(min|target|max))?$/) || field.match(/^(\w+)\.(\d+)(?:\.(\w+))?/) || [];
  const item = place && (place.startsWith("/") ? place : (doc[list] || [])[place]);
  const path = (item && item.path) || item;
  if (typeof path !== "string") return field;
  const name = list === "pwms" ? pwmLabel(path) : list === "hwmons" ? sensorTitle({ path }, ltr(path)) : driveLabelById(path) || ltr(path);
  return PROBLEM_COLUMNS[column] ? `${name} · ${t(PROBLEM_COLUMNS[column])}` : name;
}

// doc is the document that was sent, where the problems are.
function showProblems(problems, doc) {
  for (const node of document.querySelectorAll("[data-error]")) node.textContent = "";
  for (const problem of problems) {
    const exact = document.querySelector(`[data-error="${CSS.escape(problem.field)}"]`);
    const target = exact || document.querySelector(`[data-error="${CSS.escape(problem.field.split(".")[0])}"]`);
    const text = t(`error.${problem.code}`, problem.params || {});
    // One line each. Under its own field it needs no name.
    if (target) target.textContent += `${target.textContent && "\n"}${exact ? text : `${problemPlace(problem.field, doc)}: ${text}`}`;
  }
  openFoldsWithErrors();
}

// A problem in a folded section opens it, so the field at fault is in sight.
function openFoldsWithErrors() {
  for (const fold of document.querySelectorAll("#settings-form details.card-fold")) {
    if ([...fold.querySelectorAll("[data-error]")].some((node) => node.textContent)) fold.open = true;
  }
}

// What GET, PUT and DELETE /api/settings answer: the settings in force, where they come from and their revision.
function takeSettings(data) {
  state.settings = data.settings;
  state.settingsSource = data.source;
  state.settingsRevision = data.revision;
}

async function loadSettings() {
  takeSettings(await api("GET", "/api/settings"));
}

// Called at every status. The settings in force or the names changed on the server since the page read them:
// a fan or a sensor was found under another hwmon number, or another page saved. They are read again, with
// the hardware, which draws the tab shown. An open form follows them, and the drives and chips of the host.
// It is drawn again only when nothing in it would be lost; else it keeps the paths of its revision, which its
// save names, and the server follows the fans and sensors that moved since.
async function followSettings() {
  if (state.followingSettings) return;
  const { settings_revision: settings, labels_revision: labels } = state.status;
  if (settings !== state.settingsRevision || labels !== state.labelsRevision) {
    state.followingSettings = true;
    try {
      await Promise.all([loadSettings(), loadLabels()]);
      await pollHardware();
    } catch {
      return; // the next status tries again
    } finally {
      state.followingSettings = false;
    }
  }
  if (state.tab === "settings" && state.formBasis !== pageBasis() && !settingsTouched()) renderSettings();
}

async function saveSettings(event) {
  event.preventDefault();
  const result = $("save-result");
  result.textContent = "";
  showProblems([]);
  const doc = collectSettings();
  try {
    takeSettings(await api("PUT", "/api/settings", { ...doc, revision: state.formRevision }));
    renderSettings();
    result.textContent = t("settings.saved");
    result.className = "small ok";
  } catch (error) {
    if (error.data && error.data.problems) showProblems(error.data.problems, doc);
    result.textContent = errorText(error);
    result.className = "small error";
  }
  pollStatus();
}

// Deleting the saved settings cannot be undone: the first click only arms the
// button for a few seconds, the second one deletes.
let resetArmed = null;

function disarmReset() {
  clearTimeout(resetArmed);
  resetArmed = null;
  const button = $("reset-settings");
  button.textContent = t("action.reset");
  button.className = "secondary";
}

async function resetSettings() {
  const button = $("reset-settings");
  if (resetArmed === null) {
    button.textContent = t("action.reset_confirm");
    button.className = "danger";
    resetArmed = setTimeout(disarmReset, 5000);
    return;
  }
  disarmReset();
  const result = $("save-result");
  try {
    takeSettings(await api("DELETE", "/api/settings"));
    renderSettings();
    showProblems([]); // the errors of an earlier save belong to values that are gone
    result.textContent = t("settings.reset_done");
    result.className = "small ok";
  } catch (error) {
    result.textContent = errorText(error);
    result.className = "small error";
  }
}

// The server never sends notify_url in clear: its token, password or ntfy topic come as NOTIFY_MASK.
// Sent back unchanged, the masked value keeps the saved address; the server refuses it edited.
const NOTIFY_MASK = "•••";

function renderNotifyMask() {
  const field = $("settings-form").notify_url;
  $("notify-url-masked").hidden = !field.value.includes(NOTIFY_MASK);
}

function setupNotifyField() {
  const field = $("settings-form").notify_url;
  // A click in a masked address selects it all: typing replaces it, never mixes with the mask.
  field.addEventListener("focus", () => {
    if (field.value.includes(NOTIFY_MASK)) field.select();
  });
  field.addEventListener("input", renderNotifyMask);
}

async function testNotify() {
  const result = $("notify-result");
  const button = $("notify-test");
  // The server sends it with the saved settings: "Sent" would be said of another address than the one in sight.
  const typed = collectSettings();
  if (["notify_url", "notify_format", "notify_language"].some((name) => typed[name] !== state.settings[name])) {
    result.textContent = t("settings.notify_unsaved");
    result.className = "small error";
    return;
  }
  button.disabled = true;
  result.textContent = "";
  try {
    await api("POST", "/api/notify/test");
    result.textContent = t("settings.notify_sent");
    result.className = "small ok";
  } catch (error) {
    result.textContent = errorText(error);
    result.className = "small error";
  } finally {
    button.disabled = false;
  }
}

// A backup is one JSON file with the saved settings and the names. The server writes and reads it (backup.py): only it
// knows on which chip each fan was, and where that chip is now.
async function exportSettings() {
  const doc = await api("GET", "/api/backup");
  const blob = new Blob([JSON.stringify(doc, null, 2)], { type: "application/json" });
  saveFile(blob, `hddfancontrol-settings-${new Date().toISOString().slice(0, 10)}.json`);
}

async function importSettings(file) {
  const result = $("backup-result");
  result.className = "small error";
  let doc;
  try {
    doc = JSON.parse(await file.text());
  } catch {
    result.textContent = t("error.backup_invalid");
    return;
  }
  try {
    // The server checks the settings as if they were typed in the form.
    const applied = await api("POST", "/api/backup", doc);
    takeSettings(applied);
    state.labels = applied.labels;
  } catch (error) {
    if (error.data && error.data.problems) showProblems(error.data.problems, doc.settings);
    result.textContent = errorText(error);
    return;
  }
  renderSettings();
  // The errors of an earlier save belong to values the backup replaced.
  showProblems([]);
  $("save-result").textContent = "";
  result.textContent = t("settings.imported");
  result.className = "small ok";
  pollStatus();
}

// --- schedules: cron expressions -----------------------------------------

const CRON_FIELDS = ["smart_schedule", "selftest_short", "selftest_long", "notify_summary", "notify_quiet"];
// Ready-made expressions offered by each field; any other can be typed.
const CRON_PRESETS = {
  smart_schedule: [["0 */6 * * *", "cron.every_six_hours"], ["0 * * * *", "cron.every_hour"], ["0 3 * * *", "cron.every_night"]],
  selftest_short: [["0 3 * * 0", "cron.every_sunday"], ["0 3 * * *", "cron.every_night"]],
  selftest_long: [["0 3 1 * *", "cron.every_month"], ["0 3 1,15 * *", "cron.twice_a_month"]],
  notify_summary: [["0 9 * * *", "cron.every_morning"], ["0 9 * * 1", "cron.every_monday"]],
  notify_quiet: [["* 22-23,0-6 * * *", "cron.nights"], ["* 22-23,0-8 * * 0,6", "cron.weekend_nights"]],
};
const CRON_DELAY_MS = 300;
const cronTimers = {};

// The server sends its own wall clock ("2026-11-22T03:00"): shown as is, whatever the zone of the browser.
function cronWall(text, timeOnly = false) {
  const date = new Date(text);
  const time = { hour: "2-digit", minute: "2-digit" };
  return timeOnly ? date.toLocaleTimeString(I18N.locale, time) : date.toLocaleString(I18N.locale, { weekday: "short", day: "numeric", month: "short", ...time });
}

async function previewCron(name) {
  const input = $("settings-form")[name];
  const out = document.querySelector(`[data-cron-preview="${name}"]`);
  const error = document.querySelector(`[data-error="${name}"]`);
  const expr = input.value.trim();
  error.textContent = "";
  if (!expr) {
    out.textContent = t("cron.never");
    return;
  }
  const stretches = name === "notify_quiet";
  try {
    const data = await api("GET", `/api/cron?expr=${encodeURIComponent(expr)}${stretches ? "&windows=1" : ""}`);
    if (input.value.trim() !== expr) return;
    const items = stretches ? data.windows.map(([start, end]) => `${cronWall(start)} – ${cronWall(end, start.slice(0, 10) === end.slice(0, 10))}`) : data.runs.map((run) => cronWall(run));
    out.textContent = items.length ? t("cron.next", { times: items.join(" · "), zone: data.zone }) : t("cron.not_soon");
  } catch (err) {
    if (input.value.trim() !== expr) return;
    out.textContent = "";
    const problem = err.data && err.data.problems && err.data.problems[0];
    error.textContent = problem ? t(`error.${problem.code}`, problem.params || {}) : errorText(err);
  }
}

function renderCron() {
  for (const name of CRON_FIELDS) {
    $(`cron-${name}`).replaceChildren(...CRON_PRESETS[name].map(([value, key]) => el("option", { value, label: t(key) })));
    previewCron(name);
    if (!$(`cron-builder-${name}`).hidden) renderComposer(name);
  }
}

// --- the composer of a schedule ------------------------------------------
// A form that writes the cron expression of a field: how often, at what
// time, on which days. It reads the expression back when it has one of the
// shapes it writes; any other stays as typed until the composer is used.

const WEEK = [1, 2, 3, 4, 5, 6, 0];
const EVERY_MINUTES = [5, 10, 15, 20, 30];
const EVERY_HOURS = [1, 2, 3, 4, 6, 8, 12];
// What each field starts with when its expression has no simple shape.
const COMPOSER_START = {
  smart_schedule: { mode: "hours", every: 6, minute: 0 },
  selftest_short: { mode: "days", time: "03:00", days: [0] },
  selftest_long: { mode: "month", time: "03:00", monthDays: [1] },
  notify_summary: { mode: "days", time: "09:00", days: WEEK },
  notify_quiet: { mode: "window", from: 22, to: 7, days: WEEK },
};

function weekdayName(day) {
  // 7 January 2024 was a Sunday (day 0 of cron).
  return new Date(2024, 0, 7 + day).toLocaleDateString(I18N.locale, { weekday: "short" });
}

function pad2(number) {
  return String(number).padStart(2, "0");
}

// [1, 2, 3, 5] -> "1-3,5"
function cronList(numbers) {
  const sorted = [...new Set(numbers)].sort((a, b) => a - b);
  const parts = [];
  for (let i = 0; i < sorted.length; i += 1) {
    let j = i;
    while (j + 1 < sorted.length && sorted[j + 1] === sorted[j] + 1) j += 1;
    parts.push(j > i + 1 ? `${sorted[i]}-${sorted[j]}` : j === i + 1 ? `${sorted[i]},${sorted[j]}` : `${sorted[i]}`);
    i = j;
  }
  return parts.join(",");
}

// "1-3,5" -> [1, 2, 3, 5]; "*" -> every number; null for any other shape.
function cronNumbers(text, low, high) {
  if (text === "*") return Array.from({ length: high - low + 1 }, (_, i) => low + i);
  const out = [];
  for (const part of text.split(",")) {
    const match = /^(\d+)(?:-(\d+))?$/.exec(part);
    if (!match) return null;
    const first = Number(match[1]);
    const last = match[2] === undefined ? first : Number(match[2]);
    if (first < low || last > high || first > last) return null;
    for (let n = first; n <= last; n += 1) out.push(n);
  }
  return out;
}

function cronDays(text) {
  const days = cronNumbers(text, 0, 7);
  return days ? [...new Set(days.map((day) => day % 7))] : null;
}

// The state of the composer for an expression, or null when it has another shape.
function parseSchedule(expr, name) {
  if (!expr) return { mode: "never" };
  const fields = expr.split(/\s+/);
  if (fields.length !== 5) return null;
  const [minute, hour, dom, month, dow] = fields;
  if (month !== "*") return null;
  if (name === "notify_quiet") {
    const hours = minute === "*" && dom === "*" ? cronNumbers(hour, 0, 23) : null;
    const days = cronDays(dow);
    if (!hours || !days) return null;
    if (hours.length === 24) return { mode: "window", from: 0, to: 0, days };
    // One stretch of hours, which may go over midnight.
    const starts = hours.filter((h) => !hours.includes((h + 23) % 24));
    if (starts.length !== 1) return null;
    return { mode: "window", from: starts[0], to: (starts[0] + hours.length) % 24, days };
  }
  let match = /^\*\/(\d+)$/.exec(minute);
  if (match && hour === "*" && dom === "*" && dow === "*" && EVERY_MINUTES.includes(Number(match[1]))) return { mode: "minutes", every: Number(match[1]) };
  if (!/^\d+$/.test(minute) || Number(minute) > 59) return null;
  match = /^\*(?:\/(\d+))?$/.exec(hour);
  if (match && dom === "*" && dow === "*") {
    const every = Number(match[1] || 1);
    return EVERY_HOURS.includes(every) ? { mode: "hours", every, minute: Number(minute) } : null;
  }
  if (!/^\d+$/.test(hour) || Number(hour) > 23) return null;
  const time = `${pad2(hour)}:${pad2(minute)}`;
  if (dom === "*") {
    const days = cronDays(dow);
    return days ? { mode: "days", time, days } : null;
  }
  const monthDays = dow === "*" ? cronNumbers(dom, 1, 31) : null;
  return monthDays ? { mode: "month", time, monthDays } : null;
}

// The expression for a state of the composer, or null while it is not complete.
function buildSchedule(state) {
  const [hour, minute] = (state.time || "00:00").split(":").map(Number);
  const dow = (days) => (days.length === 7 ? "*" : cronList(days));
  switch (state.mode) {
    case "never":
      return "";
    case "minutes":
      return `*/${state.every} * * * *`;
    case "hours":
      return state.every === 1 ? `${state.minute} * * * *` : `${state.minute} */${state.every} * * *`;
    case "days":
      return state.days.length ? `${minute} ${hour} * * ${dow(state.days)}` : null;
    case "month":
      return state.monthDays.length ? `${minute} ${hour} ${cronList(state.monthDays)} * *` : null;
    case "window": {
      if (!state.days.length) return null;
      const hours = [];
      for (let h = state.from; hours.length === 0 || h !== state.to; h = (h + 1) % 24) hours.push(h);
      // In the order of the clock from the start: 22-23,0-6 for a night.
      const runs = [];
      for (const h of hours) {
        const last = runs[runs.length - 1];
        if (last && h === last[1] + 1) last[1] = h;
        else runs.push([h, h]);
      }
      const text = runs.map(([first, end]) => (first === end ? `${first}` : `${first}-${end}`)).join(",");
      return `* ${hours.length === 24 ? "*" : text} * * ${dow(state.days)}`;
    }
    default:
      return null;
  }
}

const composers = {};

function selectOf(values, current, label, onchange) {
  const select = el("select", { "aria-label": label, onchange: () => onchange(Number(select.value)) }, ...values.map(([value, text]) => el("option", { value, text, selected: value === current })));
  return select;
}

function weekChips(state, apply) {
  return el(
    "div",
    { class: "cron-line" },
    el("span", { class: "muted small", text: t("cron.days") }),
    ...WEEK.map((day) => {
      const box = el("input", { type: "checkbox", checked: state.days.includes(day) });
      box.addEventListener("change", () => {
        state.days = box.checked ? [...state.days, day] : state.days.filter((d) => d !== day);
        apply();
      });
      return el("label", { class: "chip" }, box, weekdayName(day));
    }),
  );
}

function timeInput(state, apply) {
  const input = el("input", { type: "time", step: 60, value: state.time, "aria-label": t("cron.at") });
  input.addEventListener("change", () => {
    if (!input.value) return;
    state.time = input.value;
    apply();
  });
  return input;
}

// Build the controls of a field's composer from its state.
function renderComposer(name) {
  const box = $(`cron-builder-${name}`);
  const input = $("settings-form")[name];
  const parsed = parseSchedule(input.value.trim(), name);
  const state = parsed && parsed.mode !== "never" ? parsed : { ...COMPOSER_START[name], ...(parsed ? { mode: "never" } : {}) };
  composers[name] = state;
  const apply = () => {
    const expr = buildSchedule(state);
    if (expr === null || expr === input.value.trim()) return;
    input.value = expr;
    previewCron(name);
  };
  const modes = name === "notify_quiet" ? ["never", "window"] : ["never", "minutes", "hours", "days", "month"];
  const mode = el("select", { "aria-label": t("cron.repeat") }, ...modes.map((value) => el("option", { value, text: t(`cron.mode_${value}`), selected: value === state.mode })));
  mode.addEventListener("change", () => {
    // Keep what was chosen in the other modes; fill what this one lacks.
    Object.assign(state, { ...COMPOSER_START[name], ...state, mode: mode.value });
    state.every = state.mode === "minutes" ? (EVERY_MINUTES.includes(state.every) ? state.every : 15) : EVERY_HOURS.includes(state.every) ? state.every : 6;
    state.minute ??= 0;
    state.time ??= "03:00";
    state.days ??= WEEK;
    state.monthDays ??= [1];
    state.from ??= 22;
    state.to ??= 7;
    apply();
    renderComposerBody(name, state, apply);
  });
  box.replaceChildren(
    el("div", { class: "cron-line" }, el("span", { class: "muted small", text: t("cron.repeat") }), mode),
    el("div", { class: "cron-body" }),
    parsed ? "" : el("p", { class: "muted small", text: t("cron.custom") }),
  );
  renderComposerBody(name, state, apply);
}

function renderComposerBody(name, state, apply) {
  const body = $(`cron-builder-${name}`).querySelector(".cron-body");
  const set = (key) => (value) => {
    state[key] = value;
    apply();
  };
  const line = (...children) => el("div", { class: "cron-line" }, ...children);
  const word = (key) => el("span", { class: "muted small", text: t(key) });
  const hours = Array.from({ length: 24 }, (_, h) => [h, `${pad2(h)}:00`]);
  switch (state.mode) {
    case "minutes":
      body.replaceChildren(line(word("cron.every"), selectOf(EVERY_MINUTES.map((n) => [n, String(n)]), state.every, t("cron.every"), set("every")), word("cron.minutes_unit")));
      break;
    case "hours":
      body.replaceChildren(
        line(
          word("cron.every"),
          selectOf(EVERY_HOURS.map((n) => [n, String(n)]), state.every, t("cron.every"), set("every")),
          word("cron.hours_unit"),
          word("cron.at_minute"),
          selectOf(Array.from({ length: 12 }, (_, i) => [i * 5, pad2(i * 5)]), state.minute - (state.minute % 5), t("cron.at_minute"), set("minute")),
        ),
      );
      break;
    case "days":
      body.replaceChildren(line(word("cron.at"), timeInput(state, apply)), weekChips(state, apply));
      break;
    case "month": {
      const days = el("input", { type: "text", class: "cron-month-days", value: state.monthDays.join(", "), inputmode: "numeric", "aria-label": t("cron.month_days") });
      days.addEventListener("input", () => {
        const numbers = days.value.split(/[\s,;]+/).filter(Boolean).map(Number);
        if (numbers.every((n) => Number.isInteger(n) && n >= 1 && n <= 31)) {
          state.monthDays = numbers;
          apply();
        }
      });
      body.replaceChildren(line(word("cron.month_days"), days), line(word("cron.at"), timeInput(state, apply)));
      break;
    }
    case "window":
      body.replaceChildren(line(word("cron.from"), selectOf(hours, state.from, t("cron.from"), set("from")), word("cron.to"), selectOf(hours, state.to, t("cron.to"), set("to"))), weekChips(state, apply));
      break;
    default:
      body.replaceChildren();
  }
}

function toggleComposer(name) {
  const box = $(`cron-builder-${name}`);
  const button = document.querySelector(`[data-cron-field="${name}"] .cron-compose`);
  box.hidden = !box.hidden;
  button.setAttribute("aria-expanded", String(!box.hidden));
  box.closest(".field").classList.toggle("composing", !box.hidden);
  if (!box.hidden) renderComposer(name);
}

// A fan that is ticked by hand and was never measured gets the values that the guided setup uses for it, in sight: the
// server takes none without.
function fillFans() {
  for (const line of $("pwm-list").querySelectorAll("tr[data-path]")) {
    if (!line.querySelector("[name=pwm_use]").checked) continue;
    const bmc = line.dataset.path === BMC_PWM;  // its fans never stop
    for (const [name, safe] of [["pwm_start", bmc ? BMC_START_STOP : SAFE_START], ["pwm_stop", bmc ? BMC_START_STOP : SAFE_STOP]]) {
      const field = line.querySelector(`[name=${name}]`);
      if (field.value === "") field.value = safe;
    }
  }
}

// The groups and the limits follow the drives and fans ticked above.
document.addEventListener("DOMContentLoaded", () => {
  $("pwm-list").addEventListener("change", fillFans);
  // A drive that the fans follow is monitored too, as in the guided setup, unless that tick is taken away: what SMART says
  // of it comes before it fails.
  $("drive-list").addEventListener("change", ({ target }) => {
    if (target.name === "drive_use" && target.checked) target.closest("tr").querySelector("[name=drive_monitor]").checked = true;
  });
  // The browser cannot show a field it refuses (a number out of range) in a folded section.
  $("settings-form").addEventListener(
    "invalid",
    (event) => {
      const fold = event.target.closest("details");
      if (fold) fold.open = true;
    },
    true,
  );
  $("settings-form").history_days.addEventListener("input", renderHistoryHint);
  for (const name of CRON_FIELDS) {
    $("settings-form")[name].addEventListener("input", () => {
      clearTimeout(cronTimers[name]);
      cronTimers[name] = setTimeout(() => previewCron(name), CRON_DELAY_MS);
      // An expression typed by hand shows in the open composer.
      if (!$(`cron-builder-${name}`).hidden) renderComposer(name);
    });
    document.querySelector(`[data-cron-field="${name}"] .cron-compose`).addEventListener("click", () => toggleComposer(name));
  }
  for (const id of ["drive-list", "pwm-list", "other-drives"]) {
    $(id).addEventListener("change", () => {
      renderGroups();
      renderLimits();
    });
  }
});
