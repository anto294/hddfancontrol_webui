"use strict";

// Every value from the server goes into the page with textContent or as an
// attribute, never as HTML: drive models and log lines are not trusted.

const state = {
  status: null,
  hardware: { drives: [], hwmons: [], no_driver: [] },
  settings: null,
  settingsSource: "",
  // How many changes the settings had seen when they were read: the status tells of newer ones (followSettings).
  settingsRevision: null,
  followingSettings: false,
  // The revision the Settings form was last drawn from, its fields as they were then (settingsTouched), and what a save
  // would have sent (renderUnsaved).
  formRevision: null,
  formDrawn: "",
  formSaved: "",
  // What the form shows of the rest of the page, as it was then (pageBasis).
  formBasis: null,
  // The names; and how many changes they had seen at least when they were read, as settingsRevision.
  labels: {},
  labelsRevision: null,
  tab: "overview",
  logSeq: 0,
  logLines: [],
  // The request for log lines under way, shared by whoever asks meanwhile.
  logsPolling: null,
  dragging: new Set(),
  showAcked: false,
  pending: new Map(),
  // Kernel name of a drive (sda) -> change of its temperature over TREND_SECONDS.
  trend: new Map(),
  // The last SMART data, for the cards, the bays and the hints of the settings (recommended maximum); and what it was
  // asked for (smartBasis): "" while no tab needs it, null when it could not be read.
  smartData: null,
  smartBasis: "",
  // Where each drive sits in the case (drives.js); and how many changes the map had seen, as labelsRevision.
  bays: null,
  baysRevision: null,
  // What the editor of the bays was last drawn from (bayBasis), and its fields as they were then; null: never.
  baysBasis: null,
  baysDrawn: null,
  // Rates from the last two hardware snapshots: per kernel name {busy (0-1),
  // read and write (bytes/s)}, and the share of time the processors were busy.
  io: new Map(),
  cpuUsage: null,
  // The counters of the snapshot the rates were taken from.
  counters: null,
  // Whether the last status showed a sensor scan under way: it runs in the background, and its end is seen in the status.
  scanning: false,
};

const POLL_STATUS_MS = 3000;
// The start and stop of a fan that nobody has measured with the PWM test. One that stops above 110 is rare, and with the
// minimum speed of 20 % it never gets less than about 140.
const SAFE_START = 200;
const SAFE_STOP = 110;
const POLL_HARDWARE_FAST_MS = 2000;
const POLL_HARDWARE_SLOW_MS = 15000;
const POLL_LOGS_MS = 2000;
const POLL_HISTORY_MS = 60000;
const ERROR_SHOWN_MS = 20000;
// How long the page waits for an answer. A server that was switched off, or a network that is gone, can leave a
// request without an end: the polls would stop there, and the temperatures of before stay on the page.
const POLL_LIMIT_MS = 20000;
const ANSWER_LIMIT_MS = 130000; // more than the gateway waits for the core (CORE_TIMEOUT_S, 120 s)
// The arrow next to a drive compares its temperature with this long ago, and
// shows from this many degrees of change.
const TREND_SECONDS = 600;
const TREND_MIN_DELTA = 1;
const LOG_MAX_LINES = 2000;
// Two hardware snapshots closer than this give no rate: too few ms to mean anything.
const RATE_MIN_SECONDS = 1;
const SECTOR_BYTES = 512;
// EXPERIMENTAL: the fans of a Dell server, driven through its iDRAC (bmc.py),
// show as this one PWM output; they never stop, so they get a low start and
// stop value instead of a PWM test.
const BMC_PWM = "ipmi:fans";
const BMC_START_STOP = 38;

// ---------------------------------------------------------------------------
// Helpers
// ---------------------------------------------------------------------------

async function api(method, url, body, limit = ANSWER_LIMIT_MS) {
  const options = { method, headers: { "X-Requested-With": "fetch" }, credentials: "same-origin" };
  if (AbortSignal.timeout) options.signal = AbortSignal.timeout(limit); // not in the browsers of before 2022
  if (body !== undefined) {
    options.headers["Content-Type"] = "application/json";
    options.body = JSON.stringify(body);
  }
  const response = await fetch(url, options);
  if (response.status === 401 && !url.startsWith("/api/auth")) {
    location.href = "/login";
    throw new Error("unauthorized");
  }
  let data = null;
  try {
    data = await response.json();
  } catch (error) {
    // An error may come without a body of ours. Anything else is no answer: one cut short, or the login page of a
    // proxy in between, whose session is over.
    if (response.ok) throw error;
  }
  if (!response.ok) {
    const error = new Error((data && data.error) || String(response.status));
    error.data = data;
    throw error;
  }
  return data;
}

function el(tag, attrs = {}, ...children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(attrs)) {
    if (value === undefined || value === null || value === false) continue;
    if (key === "class") node.className = value;
    else if (key === "text") say(node, value);
    else if (key.startsWith("on")) node.addEventListener(key.slice(2), value);
    else if (value === true) node.setAttribute(key, "");
    else node.setAttribute(key, String(value));
  }
  for (const child of children) {
    if (child !== null && child !== undefined) node.append(child);
  }
  return node;
}

// What the page wrote: the text of a node, and the nodes of a box as they were. A browser that translates the page puts its
// own words in their place, and compared with those every text would be another one, and come back every 3 seconds.
const pageWrote = { texts: new WeakMap(), nodes: new WeakMap() };

// Put these nodes in a box, and leave alone those that are in it already, with the same text and attributes. Drawn anew
// at every poll, they would be read out by a screen reader every 3 seconds, and lose the focus and a selected text.
function putNodes(box, nodes) {
  const old = [...box.childNodes];
  const kept = nodes.map((node) => {
    const index = old.findIndex((one) => one.isEqualNode(node) || (pageWrote.nodes.has(one) && pageWrote.nodes.get(one).isEqualNode(node)));
    if (index >= 0) return old.splice(index, 1)[0];
    pageWrote.nodes.set(node, node.cloneNode(true));
    return node;
  });
  for (const node of old) node.remove();
  kept.forEach((node, index) => {
    if (box.childNodes[index] !== node) box.insertBefore(node, box.childNodes[index] || null);
  });
}

// Write a text only when it is another one: writing the same again takes away what was selected of it. Nothing else may
// write the text of such a node.
function setText(node, text) {
  if (pageWrote.texts.get(node) === text) return;
  pageWrote.texts.set(node, text);
  if (node.textContent !== text) say(node, text);
}

function row(...cells) {
  return el("tr", {}, ...cells.map((cell) => el("td", {}, cell)));
}

function headRow(...cells) {
  return el("tr", {}, ...cells.map((cell) => el("th", { text: cell })));
}

function $(id) {
  return document.getElementById(id);
}

// A number with its unit, or a path, as one left-to-right piece: in a right-to-left page
// (Arabic) "48.3 °C" would otherwise show as "°C 48.3", and "/dev/sda" as "dev/sda/".
// Nothing changes elsewhere.
function ltr(text) {
  return document.documentElement.dir === "rtl" ? `\u2066${text}\u2069` : text;
}

// A number as the language of the page writes it: "48.3" in English, "48,3" in Italian. digits is how many decimals
// it always has; without it, the ones it has. Not grouped: "1.250" would read as a decimal in half of the languages.
function fmtNumber(value, digits) {
  const decimals = digits === undefined ? { maximumFractionDigits: 6 } : { minimumFractionDigits: digits, maximumFractionDigits: digits };
  return new Intl.NumberFormat(I18N.locale, { ...decimals, useGrouping: false }).format(value);
}

function fmtTemp(value) {
  return value === null || value === undefined ? "–" : ltr(`${fmtNumber(Number(value), 1)} °C`);
}

function fmtPct(pwm) {
  return pwm === null || pwm === undefined ? "–" : ltr(`${Math.round((pwm * 100) / 255)} %`);
}

function fmtRpm(rpm) {
  return rpm === null || rpm === undefined ? "–" : ltr(`${rpm} ${t("unit.rpm")}`);
}

function fmtBytes(bytes) {
  if (!bytes) return "–";
  const units = ["B", "kB", "MB", "GB", "TB", "PB"];
  let value = bytes;
  let unit = 0;
  while (value >= 1000 && unit < units.length - 1) {
    value /= 1000;
    unit += 1;
  }
  return ltr(`${fmtNumber(value, value < 10 ? 1 : 0)} ${units[unit]}`);
}

// A number with its unit in words, as the language of the page writes it: "7 days", "1 year",
// "3.5 inches" (unit is one of Intl.NumberFormat's). Not grouped, like fmtNumber.
function fmtUnit(value, unit) {
  return new Intl.NumberFormat(I18N.locale, { style: "unit", unit, unitDisplay: "long", maximumFractionDigits: 2, useGrouping: false }).format(value);
}

function fmtTime(value) {
  if (!value) return "–";
  const date = typeof value === "number" ? new Date(value * 1000) : new Date(value);
  return date.toLocaleString(I18N.locale);
}

function shortPath(path) {
  return path.split("/").pop();
}

// The name given to a fan, or "nct6798 · pwm2" for /sys/class/hwmon/hwmon3/pwm2.
function pwmLabel(path) {
  if (state.labels[path]) return state.labels[path];
  if (path === BMC_PWM) {
    const bmc = state.hardware.hwmons.find((device) => device.pwms.some((pwm) => pwm.path === path));
    return `${bmc ? bmc.name : "BMC"} · ${t("bmc.fans")}`;
  }
  for (const device of state.hardware.hwmons) {
    if (device.pwms.some((pwm) => pwm.path === path)) {
      return `${device.name || device.hwmon} · ${shortPath(path)}`;
    }
  }
  return ltr(path);
}

// The name given to a drive, looked up by any of its stable names.
function driveLabelById(id) {
  if (state.labels[id]) return state.labels[id];
  const drive = state.hardware.drives.find((d) => d.ids.includes(id));
  const named = drive && drive.ids.find((i) => state.labels[i]);
  return named ? state.labels[named] : "";
}

// "WD40EFRX-68N32N0" for "WDC WD40EFRX-68N32N0": the prefix only repeats the brand.
function shortModel(model) {
  return (model || "").replace(/^(WDC|TOSHIBA|HGST|Hitachi|SAMSUNG|ATA)[ _]+/i, "").trim();
}

// What a drive of the temperature log is called on the overview: the name
// given to it, or its model; then the kernel name and the size, smaller.
function driveTitle(logName) {
  const [kernel, ...rest] = logName.split(" ");
  const drive = state.hardware.drives.find((d) => d.name === kernel);
  const label = drive ? driveLabelById(drive.ids[0]) : "";
  const model = shortModel(drive ? drive.model : rest.join(" "));
  const sub = [label ? model : "", kernel, drive && drive.size_bytes ? fmtBytes(drive.size_bytes) : ""].filter(Boolean).join(" · ");
  return { name: label || model || kernel, sub };
}

async function loadLabels() {
  const revision = state.status ? state.status.labels_revision : null;
  state.labels = await api("GET", "/api/labels");
  state.labelsRevision = revision;
}

async function saveLabel(key, label) {
  try {
    state.labels = await api("PUT", "/api/labels", { key, label });
  } catch (error) {
    alertBanner(errorText(error));
  }
  renderOverview();
}

function labelInput(key, current) {
  const input = el("input", {
    type: "text",
    class: "label-input",
    value: current || "",
    maxlength: 40,
    placeholder: t("labels.placeholder"),
    "aria-label": `${t("labels.placeholder")} · ${shortPath(key)}`,
  });
  input.addEventListener("change", () => saveLabel(key, input.value));
  return input;
}

function allPwms() {
  return state.hardware.hwmons.flatMap((device) => device.pwms.map((pwm) => ({ ...pwm, chip: device.name || device.hwmon })));
}

// Those that can be chosen. The driver of some chips only shows its fans (read_only, as nct6683 on most motherboards).
function pwmChoices() {
  return allPwms().filter((pwm) => !pwm.read_only);
}

// One text for each of those chips: why its fans cannot be chosen.
function readOnlyNotes() {
  const chips = new Set(allPwms().filter((pwm) => pwm.read_only).map((pwm) => pwm.chip));
  return [...chips].map((chip) => t("fans.read_only", { chip }));
}

// One text for each fan chip that no driver of this kernel reads: its fans are nowhere to be seen.
function noDriverNotes() {
  return (state.hardware.no_driver || []).map((chip) => t("fans.no_driver", { chip }));
}

// Why some fans are not among those to choose from, or why there is none: for their chips, else for what this key says.
function choiceNotes(otherwise) {
  if (pwmChoices().length) return readOnlyNotes();
  const notes = [...noDriverNotes(), ...readOnlyNotes()];
  return notes.length ? notes : [t(otherwise)];
}

// The same, under a list of fans.
function renderChoiceNotes(id) {
  putNodes($(id), choiceNotes("banner.no_pwm").map((text) => el("p", { class: "muted small", text })));
}

// Copy a text, that of a node if no other is given, and say so in result. Over plain HTTP the clipboard is not
// available: what the node shows is selected instead.
async function copyText(node, result, text = node.innerText) {
  try {
    await navigator.clipboard.writeText(text);
    result.textContent = t("support.copied");
  } catch {
    const range = document.createRange();
    range.selectNodeContents(node);
    getSelection().removeAllRanges();
    getSelection().addRange(range);
    result.textContent = t("support.select");
  }
}

// Let the browser save a file that the page made.
function saveFile(blob, name) {
  const link = el("a", { href: URL.createObjectURL(blob), download: name });
  document.body.append(link);
  link.click();
  link.remove();
  setTimeout(() => URL.revokeObjectURL(link.href), 1000);
}

function errorText(error) {
  const data = (error && error.data) || {};
  if (!data.error) return t("error.network");
  // Some texts name values, such as {min} and {max}: they come with the problem.
  const problem = (data.problems || []).find((one) => one.code === data.error);
  return t(`error.${data.error}`, (problem && problem.params) || {});
}

// ---------------------------------------------------------------------------
// Tabs
// ---------------------------------------------------------------------------

function showTab(name) {
  // The IPMI tab is there only with a BMC.
  if (name === "ipmi" && !(state.status && state.status.bmc)) name = "overview";
  state.tab = name;
  for (const button of document.querySelectorAll("[data-tab]")) {
    button.setAttribute("aria-selected", String(button.dataset.tab === name));
    // On a phone the tab bar scrolls: keep the tab chosen in sight.
    if (button.dataset.tab === name) button.scrollIntoView({ block: "nearest", inline: "nearest" });
  }
  for (const section of document.querySelectorAll(".tab")) {
    section.hidden = section.id !== `tab-${name}`;
  }
  try {
    localStorage.setItem("tab", name);
  } catch {
    // Storage may be blocked; the tab is only a convenience.
  }
  for (const other of ["history", "smart"]) if (other !== name) clearAlert(other);
  if (name === "history") loadHistory();
  if (name === "settings") openSettings();
  // The log is polled only while its tab is open: catch up first (after=), then draw it whole.
  if (name === "logs") pollLogs().then(renderLogs);
  if (name === "security") loadAuth();
  if (name === "ipmi") loadIpmi();
  // A tab hidden until now was not drawn by the polls: draw it from what the page has, then ask again.
  if (name === "overview") renderOverview();
  if (name === "fans") {
    renderFansState();
    renderFans();
  }
  if (name === "pwmtest") {
    renderPwmTestList();
    if (state.status) renderPwmTest();
  }
  if (name === "smart") {
    renderSmartTemps();
    loadSmart();
  }
  if (name === "fans" || name === "overview") pollHardware();
}

// After a tap on a tab, or a step of the guided setup: with some alerts above it, or with the page scrolled as in the
// tab before, its beginning may be out of sight, as if nothing had happened.
function showTop(name) {
  const top = $(`tab-${name}`).getBoundingClientRect().top;
  const bar = document.querySelector("header").offsetHeight;
  if (top < bar || top > window.innerHeight / 2) window.scrollBy(0, top - bar - 10);
}

// ---------------------------------------------------------------------------
// Status, banners, overview
// ---------------------------------------------------------------------------

function banner(kind, text, ...extra) {
  return el(
    "div",
    { class: `banner ${kind}`, role: kind === "error" ? "alert" : "status" },
    icon(kind),
    el("div", { class: "banner-body" }, el("p", { text }), ...extra),
  );
}

// A startup check hidden by the user stays hidden while it says the same (localStorage checksHidden).
function checkKey(check) {
  return JSON.stringify([check.code, check.params]);
}

function hiddenChecks() {
  try {
    const saved = JSON.parse(localStorage.getItem("checksHidden") || "[]");
    return Array.isArray(saved) ? saved : [];
  } catch {
    return [];
  }
}

function hideCheck(check) {
  try {
    localStorage.setItem("checksHidden", JSON.stringify([...hiddenChecks(), checkKey(check)]));
  } catch {
    // Storage off (a private window): it shows again at the next page load.
  }
  renderBanners();
}

function renderBanners() {
  const status = state.status;
  const box = el("div");
  if (status) fillBanners(box, status);
  putNodes($("banners"), [...box.childNodes]);
}

function fillBanners(box, status) {
  // Warnings taken note of are hidden, unless the user asks to see them.
  let hidden = 0;
  const shown = (acked) => {
    if (acked && !state.showAcked) hidden += 1;
    return !acked || state.showAcked;
  };
  const sensors = status.sensors;
  if (sensors.state === "running") box.append(banner("info", t("banner.scanning")));
  for (const module of sensors.modules.filter((m) => m.status === "failed")) {
    box.append(
      banner(
        "warning",
        t("banner.module_failed", { module: module.module, error: module.error }),
        el("p", { class: "small", text: t("banner.truenas_hint", { module: module.module }) }),
        el("button", { class: "secondary", text: t("action.rescan"), onclick: rescanSensors }),
      ),
    );
  }
  if (sensors.state === "done" && state.hardware.hwmons.length > 0 && allPwms().length === 0) {
    box.append(banner("warning", t("banner.no_pwm"), el("button", { class: "secondary", text: t("support.prepare"), onclick: () => prepareSupport(true) })));
  }
  if (status.read_only) box.append(banner("error", t("banner.read_only")));
  // What the startup checks found (permissions, devices, programs): hidden one by one in this browser.
  for (const check of (status.checks || []).filter((c) => !hiddenChecks().includes(checkKey(c)))) {
    box.append(banner("warning", t(`check.${check.code}`, check.params), el("div", { class: "banner-actions" }, el("button", { class: "link", text: t("action.hide"), onclick: () => hideCheck(check) }))));
  }
  if (status.missing_pwms.length) box.append(banner("error", t("banner.missing_pwms", { paths: status.missing_pwms.map(pwmLabel).join(", ") })));
  if (status.settings_unusable.includes("file")) box.append(banner("error", t("banner.settings_error")));
  if (status.settings_unusable.includes("environment")) box.append(banner("error", t("banner.environment_error")));
  // Safety and missing fans have their own banners.
  for (const alert of status.alerts.filter((a) => a.kind !== "safety" && a.kind !== "fans_missing")) {
    if (!shown(alert.acknowledged)) continue;
    box.append(banner(["smart_warning", "smart_error", "fan_wear", "sensors_missing", "drive_no_temp"].includes(alert.kind) ? "warning" : "error", alertText(alert), el("div", { class: "banner-actions" }, ackButton(alert.key, alert.acknowledged))));
  }
  const anyAcked = status.alerts.some((a) => a.acknowledged);
  if (hidden || (state.showAcked && anyAcked)) {
    box.append(
      el(
        "p",
        { class: "muted small hidden-alerts" },
        hidden ? `${hidden === 1 ? t("alert.hidden_one") : t("alert.hidden", { count: hidden })} ` : "",
        el("button", {
          class: "link",
          text: state.showAcked ? t("alert.hide_hidden") : t("alert.show_hidden"),
          onclick: () => {
            state.showAcked = !state.showAcked;
            renderBanners();
          },
        }),
      ),
    );
  }
  // With the drives chosen and no fan to choose, there is nothing left to ask for: they are measured all the same.
  const done = () => state.settings && state.settings.drives.length && !pwmChoices().length;
  if (status.mode === "waiting" && state.tab !== "setup" && !done()) {
    box.append(banner("info", t("banner.waiting"), el("button", { class: "link", text: t("wizard.open"), onclick: startWizard })));
  }
  if (status.fans.auto.failsafe) box.append(banner("error", t("banner.failsafe")));
  if (status.fans.error) box.append(banner("error", t("banner.control_error", { error: status.fans.error })));
  else if (status.fans.safety) box.append(banner("error", status.fans.safety_reason === "stale" ? t("banner.safety_stale") : t("banner.safety")));
}

// The minimum and maximum of a drive: its own (Limits per drive), or the common ones.
// kernel is its kernel name (sda); without one, the common limits.
function limitsOf(kernel) {
  const settings = state.settings;
  if (!settings) return { min: 30, max: 50 };
  const drive = kernel ? state.hardware.drives.find((d) => d.name === kernel) : null;
  const paths = drive ? [...drive.ids, `/dev/${drive.name}`] : [];
  const id = Object.keys(settings.drive_limits || {}).find((key) => paths.includes(key));
  const own = id ? settings.drive_limits[id] : {};
  return { min: own.min ?? settings.drive_temp_min, max: own.max ?? settings.drive_temp_max };
}

// cool: below the minimum; mild and warm: the two halves of the range; hot: at the maximum.
function tempLevel(value, kernel) {
  const { min: low, max: high } = limitsOf(kernel);
  if (value < low) return "cool";
  if (value >= high) return "hot";
  return value < (low + high) / 2 ? "mild" : "warm";
}

// A bar as an SVG: its width is an attribute, so the CSP (no style attributes) allows it. In percent and without a
// viewBox: stretched to the width of the bar, its round end would be a point.
function bar(fraction, level) {
  const clamped = Math.max(0, Math.min(1, fraction));
  const node = svg("svg", { class: `bar ${level}`, "aria-hidden": "true" });
  if (clamped > 0) node.append(svg("rect", { class: "fill", width: `${(clamped * 100).toFixed(1)}%`, height: "100%", rx: 4 }));
  return node;
}

// The fan icon turns faster with the speed; it stands still when the fan does.
function spinClass(pwm) {
  if (pwm.rpm === 0 || pwm.value === 0) return "still";
  if (pwm.value === null) return "still";
  const pct = (pwm.value * 100) / 255;
  return pct < 40 ? "spin-slow" : pct < 75 ? "spin-mid" : "spin-fast";
}

function setStat(id, value, level = "") {
  const node = $(id);
  setText(node.querySelector(".stat-value"), value);
  node.className = `stat ${level}`.trim();
}

// The text of an alert; SMART warning codes become sentences, and the temperatures are written like the others.
function alertText(alert) {
  const params = { ...alert.params };
  for (const name of ["temp", "max"]) if (name in params) params[name] = fmtNumber(Number(params[name]));
  if (Array.isArray(params.warnings)) params.problems = params.warnings.map((code) => t(`smart.warn.${code}`)).join(" ");
  return t(`alert.${alert.kind}`, params);
}

function ackButton(key, acked) {
  const button = el("button", {
    class: "link ack",
    "data-key": key,
    text: acked ? t("alert.unacknowledge") : t("alert.acknowledge"),
    onclick: async () => {
      try {
        await api("PUT", "/api/alerts/ack", { key, acknowledged: !acked });
      } catch (error) {
        alertBanner(errorText(error));
      }
      await pollStatus();
    },
  });
  button.prepend(icon(acked ? "warning" : "check"));
  return button;
}

// The drives of the last sample, as [log name, temperature]: the extra sensors of the settings are in it too.
function latestDrives() {
  const latest = state.status && state.status.latest;
  if (!latest) return [];
  const sensors = new Set((latest.sensors || []).map(([name]) => name));
  return Object.entries(latest.temps).filter(([name]) => !sensors.has(name));
}

// The index-th extra sensor of a sample, in the settings: they list them in that order, but for the ones that are
// not on the host, which are not measured.
function sensorSetting(index) {
  const missing = (state.status && state.status.missing_hwmons) || [];
  return state.settings ? state.settings.hwmons.filter((h) => !missing.includes(h.path))[index] : undefined;
}

// "coretemp · Package id 0" for a sensor of the settings, instead of the "coretemp.0/1" (name) of hddfancontrol's log.
function sensorTitle(hwmon, name) {
  const input = hwmon ? state.hardware.hwmons.flatMap((device) => device.temps.map((temp) => ({ ...temp, chip: device.name || device.hwmon }))).find((temp) => temp.path === hwmon.path) : undefined;
  return input ? `${input.chip} · ${input.label}` : name;
}

// The line of the index-th extra sensor of the sample. Its level is that of its own range.
function sensorLine(index, name, value) {
  const hwmon = sensorSetting(index);
  const title = sensorTitle(hwmon, name);
  const label = el("span", { class: "meter-name" }, el("span", { class: "meter-title", dir: "auto", text: title, title }), el("small", { class: "muted", text: t("settings.sensor") }));
  const low = hwmon && typeof hwmon.temp_min === "number" ? hwmon.temp_min : null;
  const high = hwmon && typeof hwmon.temp_max === "number" ? hwmon.temp_max : null;
  const ranged = value !== null && low !== null && high !== null;
  const level = !ranged || value < low ? "cool" : value >= high ? "hot" : value < (low + high) / 2 ? "mild" : "warm";
  const fraction = ranged ? (value - low + 10) / (high - low + 15) : 0;
  return el("div", { class: `meter drive ${level}` }, icon("thermometer"), label, bar(fraction, level), el("span"), el("span", { class: "meter-value", text: fmtTemp(value) }));
}

function renderOverview() {
  const status = state.status;
  if (!status) return;

  const temps = [];
  const values = [];
  let asleep = 0;
  if (status.latest) {
    setText($("latest-time"), t("overview.measured", { time: fmtTime(status.latest.time) }));
    const low = state.settings ? state.settings.drive_temp_min : 30;
    const high = state.settings ? state.settings.drive_temp_max : 50;
    // The bar runs from 10 degrees under the minimum to 5 over the maximum.
    const from = low - 10;
    const to = high + 5;
    for (const [name, value] of latestDrives()) {
      const title = driveTitle(name);
      const label = el("span", { class: "meter-name" }, el("span", { class: "meter-title", dir: "auto", text: title.name, title: title.name }), el("small", { class: "muted", dir: "auto", text: title.sub }));
      if (value === null) {
        asleep += 1;
        temps.push(el("div", { class: "meter drive asleep" }, icon("moon"), label, bar(0, "cool"), el("span"), el("span", { class: "meter-value muted", text: t("state.asleep") })));
        continue;
      }
      values.push(value);
      const level = tempLevel(value, name.split(" ")[0]);
      temps.push(el("div", { class: `meter drive ${level}` }, icon("drive"), label, bar((value - from) / (to - from), level), trendMark(name.split(" ")[0]), el("span", { class: "meter-value", text: fmtTemp(value) })));
    }
    (status.latest.sensors || []).forEach(([name, value], index) => temps.push(sensorLine(index, name, value)));
  } else {
    setText($("latest-time"), t("overview.no_temps"));
  }
  putNodes($("drive-temps"), temps);
  // The tiles have no time: a sample that is too old says nothing in them.
  const now = status.latest && !status.latest.stale;
  if (values.length && now) {
    const hottest = Math.max(...values);
    // The tile takes the worst level of any drive, each against its own limits.
    const order = ["cool", "mild", "warm", "hot"];
    const worst = latestDrives()
      .filter(([, value]) => value !== null)
      .map(([name, value]) => tempLevel(value, name.split(" ")[0]))
      .reduce((a, b) => (order.indexOf(b) > order.indexOf(a) ? b : a), "cool");
    setStat("stat-hottest", fmtTemp(hottest), worst);
  } else {
    setStat("stat-hottest", "–");
  }
  const total = now ? values.length + asleep : 0;
  setStat("stat-drives", total ? `${values.length} / ${total}` : "–");
  $("stat-drives").title = asleep ? t("overview.asleep_count", { count: asleep }) : "";

  renderBays();

  const fans = $("fan-summary");
  const configured = new Set((state.settings ? state.settings.pwms : []).map((pwm) => pwm.path));
  // The configured fans, or every PWM output when none of them is found.
  const matching = allPwms().filter((pwm) => configured.has(pwm.path));
  const shown = matching.length ? matching : allPwms();
  // Lines are updated in place: building them again would restart the turning icons.
  const lines = new Map([...fans.querySelectorAll(".meter[data-path]")].map((line) => [line.dataset.path, line]));
  const order = [];
  for (const pwm of shown) {
    let line = lines.get(pwm.path);
    if (!line) {
      line = el(
        "div",
        { class: "meter fan", "data-path": pwm.path },
        icon("fan"),
        el("span", { class: "meter-name" }),
        bar(0, "fan"),
        el("span", { class: "meter-value" }, el("span", { class: "pct" }), el("small", { class: "muted rpm" })),
      );
    }
    const fan = line.querySelector(".icon");
    const spin = `icon icon-fan ${spinClass(pwm)}`;
    if (fan.getAttribute("class") !== spin) fan.setAttribute("class", spin);
    setText(line.querySelector(".meter-name"), pwmLabel(pwm.path));
    line.querySelector(".bar").replaceWith(bar(pwm.value === null ? 0 : pwm.value / 255, "fan"));
    setText(line.querySelector(".pct"), fmtPct(pwm.value));
    setText(line.querySelector(".rpm"), fmtRpm(pwm.rpm));
    // The line has the speed that the fan has; what fan control asks of it, each fan group its own, is a moment ahead.
    const asked = (status.fans.auto.speeds || {})[pwm.path];
    line.title = asked === undefined ? "" : `${t("overview.fan_speed", { fan: pwmLabel(pwm.path) })}: ${ltr(`${Math.round(asked * 100)} %`)}`;
    order.push(line);
  }
  putNodes(fans, order);  // moving a line out of the page and back would restart its icon too
  const known = shown.filter((pwm) => pwm.value !== null);
  setStat("stat-fans", known.length ? fmtPct(known.reduce((sum, pwm) => sum + pwm.value, 0) / known.length) : "–");

  // Fan control: the state, the mode, and what it decided.
  const control = [row(t("overview.mode"), t(`mode.${status.mode}`)), row(t("settings.control_mode"), t(`mode.${status.control_mode}`))];
  if ((status.fans.mode === "auto" || status.fans.mode === "curve") && status.fans.auto.speed !== null) {
    control.push(row(t("overview.hottest"), fmtTemp(status.fans.auto.hottest)));
  }
  putNodes($("control-fans"), control);
  // The programs, next to the button that restarts them.
  putNodes(
    $("control-services"),
    Object.entries(status.daemons).map(([name, daemon]) =>
      row(name, t(`daemon.${daemon.state}`) + (daemon.restarts ? ` · ${t("overview.restarts", { count: daemon.restarts })}` : "")),
    ),
  );
  // The host: processor time, load, temperature.
  const host = [];
  const cpu = state.hardware.cpu;
  if (cpu) {
    if (state.cpuUsage !== null) {
      const usage = state.cpuUsage;
      host.push(row(t("overview.cpu_usage"), el("span", { class: "cpu-usage" }, bar(usage, usage < 0.5 ? "cool" : usage < 0.85 ? "warm" : "hot"), ltr(`${Math.round(usage * 100)} %`))));
    }
    if (cpu.load.length === 3) {
      const text = cpu.load.map((value) => fmtNumber(value, 2)).join(" · ") + (cpu.count ? ` (${t("overview.cpu_count", { count: cpu.count })})` : "");
      host.push(row(t("overview.cpu_load"), text));
    }
    if (cpu.temp !== null) host.push(row(t("overview.cpu_temp"), el("span", { title: cpu.temp_path, text: fmtTemp(cpu.temp) })));
  }
  putNodes($("control-host"), host);
  $("host-card").hidden = !host.length;
  renderBmc();
}

// EXPERIMENTAL: the BMC of a server (iDRAC, iLO): who drives its fans; the rest is in the IPMI tab (ipmi.js).
function renderBmc() {
  const bmc = state.status.bmc;
  $("bmc-card").hidden = !bmc;
  if (!bmc) return;
  $("bmc-title").textContent = [bmc.name, bmc.product].filter(Boolean).join(" · ");
  setText($("bmc-state"), bmcStateText(bmc));
  setText($("bmc-error"), bmc.error ? t("bmc.error", { error: bmc.error }) : "");
}

// An arrow when a drive got warmer or cooler by TREND_MIN_DELTA in TREND_SECONDS.
function trendMark(kernel) {
  const delta = state.trend.get(kernel);
  if (delta === undefined || Math.abs(delta) < TREND_MIN_DELTA) return el("span", { class: "trend" });
  const up = delta > 0;
  const text = t(up ? "overview.trend_up" : "overview.trend_down", { delta: fmtNumber(Math.abs(delta), 1), minutes: TREND_SECONDS / 60 });
  return el("span", { class: `trend ${up ? "up" : "down"}`, title: text, "aria-label": text }, icon(up ? "trend_up" : "trend_down"));
}

// How much each drive changed in TREND_SECONDS, from the history of the server.
async function loadTrend() {
  let data;
  try {
    data = await api("GET", `/api/history?hours=${(2 * TREND_SECONDS) / 3600}`);
  } catch {
    return; // only the arrows are missing; the next round tries again
  }
  const trend = new Map();
  for (const series of data.series.filter((s) => s.kind === "temp" && s.points.length > 1)) {
    const drive = state.hardware.drives.find((d) => d.ids.includes(series.name));
    const kernel = drive ? drive.name : series.name.split(" ")[0];
    const [lastTs, lastValue] = series.points[series.points.length - 1];
    // The newest point at least TREND_SECONDS older, or the oldest one there is.
    const before = [...series.points].reverse().find(([ts]) => ts <= lastTs - TREND_SECONDS) || series.points[0];
    trend.set(kernel, lastValue - before[1]);
  }
  state.trend = trend;
  draw(renderOverview);
}

function renderHeader() {
  const status = state.status;
  if (!status) return;
  const pill = $("mode");
  setText(pill, t(`mode.${status.mode}`));
  pill.title = t(`mode.${status.mode}`);  // cut on a narrow page
  pill.dataset.mode = status.mode;
  // Releases are numbers (0.3.0); "dev" and "edge-<commit>" are shown as they are.
  setText($("version"), /^\d/.test(status.version) ? `v${status.version}` : status.version);
  // A newer release (updates.py): its link is built by the server from the tag.
  const update = status.update;
  $("update").hidden = !update;
  if (update) {
    const link = $("update-link");
    setText(link, t("footer.update", { version: `v${update.version}` }));
    link.href = update.url;
  }
}

// Draw some parts of the page. A bug in one of them is no network problem, which the next poll puts right without a word:
// it goes to the console, and the other parts are drawn all the same.
function draw(...renders) {
  for (const render of renders) {
    try {
      render();
    } catch (error) {
      console.error(error);
    }
  }
}

async function pollStatus() {
  const before = state.status;
  try {
    state.status = await api("GET", "/api/status", undefined, POLL_LIMIT_MS);
  } catch (error) {
    if (error.message !== "unauthorized") putNodes($("banners"), [banner("error", t("error.network"))]);
    return;
  }
  // The web UI has started again, maybe as another version, and this page has the scripts and the counts of the run
  // before. A session ends with its run, and its page is at the login by now; behind a proxy that logs in it is not.
  if (before && before.run !== state.status.run) {
    location.reload();
    return;
  }
  // The header, the banners (those of the safety rules first) and the followers (a SMART reading
  // or a sensor scan that ends, the wizard, the IPMI tab button) run always; a tab is drawn only while shown.
  const renders = [renderHeader, renderBanners];
  if (state.tab === "overview") renders.push(renderOverview);
  if (state.tab === "fans") renders.push(renderFansState);
  if (state.tab === "pwmtest") renders.push(renderPwmTest);
  if (state.tab === "smart") renders.push(renderSmartTemps);
  if (state.tab === "settings") renders.push(renderCurve, renderUnsaved);
  draw(...renders, syncIpmi, renderSmartState, followBays, wizardOnStatus, followScan);
  await followSettings();
}

// What the parts that the polls do not draw show besides their own data, as one text to compare: the settings in force,
// the names, and the drives and chips of the host, without their values. The Settings form, the cards of the drives and
// the editor of the bays keep the one they were drawn from, and follow it at the next status.
function pageBasis() {
  const drives = state.hardware.drives.map((drive) => [drive.name, drive.ids]);
  const chips = state.hardware.hwmons.map((chip) => [chip.hwmon, chip.name, [...chip.pwms, ...chip.temps].map((part) => [part.path, part.read_only])]);
  return JSON.stringify([state.settingsRevision, state.labels, drives, chips]);
}

// A sensor scan just ended: the chips it loaded show up in the hardware.
function followScan() {
  const scanning = state.status.sensors.state === "running";
  if (state.scanning && !scanning) pollHardware();
  state.scanning = scanning;
}

// Turn the counters of this snapshot and of the one before into rates.
// Counters that went back (a drive replaced under the same name) give none.
function updateRates(hardware) {
  const before = state.counters;
  const now = {
    clock: hardware.clock,
    drives: new Map((hardware.drives || []).filter((d) => d.io).map((d) => [d.name, d.io])),
    cpu: hardware.cpu,
  };
  if (before && now.clock - before.clock < RATE_MIN_SECONDS) return;
  state.counters = now;
  if (!before) return;
  const seconds = now.clock - before.clock;
  const io = new Map();
  for (const [name, counters] of now.drives) {
    const old = before.drives.get(name);
    if (!old) continue;
    const busy = counters.busy_ms - old.busy_ms;
    const read = counters.read_sectors - old.read_sectors;
    const write = counters.write_sectors - old.write_sectors;
    if (busy < 0 || read < 0 || write < 0) continue;
    io.set(name, {
      busy: Math.min(1, busy / (seconds * 1000)),
      read: (read * SECTOR_BYTES) / seconds,
      write: (write * SECTOR_BYTES) / seconds,
    });
  }
  state.io = io;
  const cpu = now.cpu;
  const old = before.cpu;
  const total = cpu && old && cpu.total !== null && old.total !== null ? cpu.total - old.total : 0;
  state.cpuUsage = total > 0 ? Math.max(0, Math.min(1, (cpu.busy - old.busy) / total)) : null;
}

// The rates need every snapshot.
async function loadHardware() {
  state.hardware = await api("GET", "/api/hardware", undefined, POLL_LIMIT_MS);
  updateRates(state.hardware);
}

async function pollHardware() {
  try {
    await loadHardware();
  } catch {
    return; // the next poll tries again; pollStatus shows network problems
  }
  // The tabs are drawn only while shown (showTab draws them when opened).
  if (state.tab === "overview") draw(renderOverview);
  if (state.tab === "fans") draw(renderFans);
  if (state.tab === "pwmtest") draw(renderPwmTestList);
  if (state.tab === "settings") draw(renderSettingsNow);
  if (state.tab === "setup") draw(updateFanChoices);
}

// The scan runs in the background (202 at once); the status shows it until it is over.
async function rescanSensors() {
  try {
    await api("POST", "/api/sensors/scan");
  } catch (error) {
    alertBanner(errorText(error));
  }
  await pollStatus();
}

// An error, above the banners of the status: those are drawn again at every poll, and it would go with them.
// The error of an action goes by itself after ERROR_SHOWN_MS, or when it is hidden. With a key, it is that of
// something that a tab reads and cannot: it stays until clearAlert(key), when it could be read or the tab changes.
// The tab tries again every few seconds: said once, it is let alone, or hidden, until then.
function alertBanner(text, key = "") {
  if (key && [...$("errors").children].some((node) => node.dataset.key === key && node.dataset.text === text)) return;
  clearAlert(key || text);
  const hide = el("button", { type: "button", class: "link", text: t("action.hide"), onclick: () => (key ? (node.hidden = true) : node.remove()) });
  const node = banner("error", text, el("div", { class: "banner-actions" }, hide));
  node.dataset.key = key || text;
  node.dataset.text = text;
  $("errors").prepend(node);
  if (!key) setTimeout(() => node.remove(), ERROR_SHOWN_MS);
}

function clearAlert(key) {
  for (const node of [...$("errors").children]) if (node.dataset.key === key) node.remove();
}

// ---------------------------------------------------------------------------
// Start
// ---------------------------------------------------------------------------

// Nothing is polled while the browser tab is hidden, unless hidden() says
// to go on; coming back polls at once.
function every(ms, fn, hidden = () => false) {
  setTimeout(async function tick() {
    // A round that fails must never end the polling (pollStatus keeps manual control alive).
    try {
      if (!document.hidden || hidden()) await fn();
    } catch (error) {
      console.error(error);
    } finally {
      setTimeout(tick, typeof ms === "function" ? ms() : ms);
    }
  }, typeof ms === "function" ? ms() : ms);
}

document.addEventListener("DOMContentLoaded", async () => {
  await loadI18n();
  applyIcons(document);
  renderWindows();
  for (const button of document.querySelectorAll("[data-tab]")) {
    button.addEventListener("click", () => {
      showTab(button.dataset.tab);
      showTop(button.dataset.tab);
    });
  }
  $("restart").addEventListener("click", async () => {
    try {
      await api("POST", "/api/restart");
    } catch (error) {
      alertBanner(errorText(error));
    }
    pollStatus();
  });
  $("manual-toggle").addEventListener("click", toggleManual);
  $("smart-refresh").addEventListener("click", refreshSmart);
  $("history-hours").addEventListener("change", loadHistory);
  $("settings-form").addEventListener("submit", saveSettings);
  for (const type of ["input", "change"]) $("settings-form").addEventListener(type, renderUnsaved);
  $("discard-settings").addEventListener("click", discardSettings);
  $("settings-form").control_mode.addEventListener("change", renderModeHelp);
  for (const name of ["drive_temp_min", "drive_temp_max", "target_temp", "min_fan_speed_prct"]) {
    $("settings-form")[name].addEventListener("input", renderCurve);
  }
  $("reset-settings").addEventListener("click", resetSettings);
  $("notify-test").addEventListener("click", testNotify);
  setupNotifyField();
  $("export-settings").addEventListener("click", () => exportSettings().catch((error) => alertBanner(errorText(error))));
  $("import-settings").addEventListener("click", () => $("import-file").click());
  $("import-file").addEventListener("change", async () => {
    const file = $("import-file").files[0];
    $("import-file").value = "";
    if (file) await importSettings(file);
  });
  $("pwmtest-start").addEventListener("click", startPwmTest);
  $("pwmtest-cancel").addEventListener("click", cancelPwmTest);
  $("pwmtest-use").addEventListener("click", usePwmResults);
  $("support-prepare").addEventListener("click", () => prepareSupport(false));
  $("support-open").addEventListener("click", openSupport);
  $("support-copy").addEventListener("click", copySupport);
  $("auth-form").addEventListener("submit", saveCredentials);
  $("two-factor-form").addEventListener("submit", changeTwoFactor);
  $("two-factor-off").addEventListener("click", turnTwoFactorOff);
  $("two-factor-confirm").addEventListener("submit", confirmTwoFactor);
  $("two-factor-copy").addEventListener("click", copySecret);
  $("two-factor-cancel").addEventListener("click", loadAuth);
  $("recovery-copy").addEventListener("click", () => copyText($("recovery-codes"), $("two-factor-result")));
  $("recovery-file").addEventListener("click", saveRecoveryCodes);
  $("recovery-done").addEventListener("click", forgetRecoveryCodes);
  $("token-form").addEventListener("submit", makeToken);
  $("token-delete").addEventListener("click", deleteToken);
  $("token-copy").addEventListener("click", () => copyText($("token-value"), $("token-result")));
  $("logout").addEventListener("click", logout);
  for (const button of document.querySelectorAll(".open-wizard")) button.addEventListener("click", startWizard);
  $("log-source").addEventListener("change", renderLogs);
  window.addEventListener("resize", () => {
    if (state.tab === "history") loadHistory();
    if (state.tab === "settings") renderCurve();
  });
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden) {
      pollStatus();
      pollHardware();
    }
  });

  // The status first: it counts the changes of the names and of the bays, and what is read after it is no older.
  try {
    state.status = await api("GET", "/api/status", undefined, POLL_LIMIT_MS);
    await Promise.all([loadLabels(), loadSettings(), loadHardware()]);
  } catch {
    // pollStatus shows the problem.
  }
  await Promise.all([pollStatus(), loadBays()]);
  let first;
  try {
    first = localStorage.getItem("tab") || "overview";
  } catch {
    first = "overview";
  }
  if (wizardWanted() || first === "setup") openWizard();
  else showTab(document.getElementById(`tab-${first}`) ? first : "overview");

  // In manual control the status keeps coming in a background tab too: the
  // server ends manual control only when the page is really closed.
  every(POLL_STATUS_MS, pollStatus, () => Boolean(state.status && state.status.manual));
  every(() => (state.tab === "fans" || state.tab === "overview" ? POLL_HARDWARE_FAST_MS : POLL_HARDWARE_SLOW_MS), pollHardware);
  every(POLL_LOGS_MS, () => state.tab === "logs" && pollLogs());
  every(POLL_HISTORY_MS, () => state.tab === "history" && loadHistory());
  every(POLL_HISTORY_MS, () => state.tab === "security" && followAuth());
  every(POLL_HISTORY_MS, () => state.tab === "overview" && loadTrend());
  loadTrend();
});
