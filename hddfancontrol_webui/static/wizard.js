"use strict";

// The guided setup: one question per step, in plain words, for someone who
// has never set up fan control. It only fills a settings document and saves
// it through the same API as the Settings tab; everything it does can be
// changed there afterwards. Uses the helpers of app.js (el, api, t, ...).

const WIZARD_SKIP_KEY = "setupSkipped";
const IDENTIFY_SECONDS = 10;
const PRESETS = {
  quiet: { min: 40, max: 52 },
  balanced: { min: 35, max: 50 },
  cool: { min: 30, max: 45 },
};
const SPIN_DOWN = { never: 0, short: 1200, long: 3600 };
const STEPS = ["welcome", "drives", "fans", "measure", "temps", "spindown", "summary"];

const wizard = {
  // Begun, and neither closed nor saved.
  open: false,
  step: 0,
  drives: new Set(),
  pwms: new Set(),
  measured: {},
  // What the step of the PWM test was drawn from (wizardTest).
  tested: "",
  // The choices for the temperatures and the sleep: one of PRESETS and of SPIN_DOWN, or "now", what is in force.
  preset: "balanced",
  spinDown: "never",
  identifying: null,
  timer: null,
};

// The stable name of a drive in the document: the one that it has here already, or in the settings, or the first, as the
// Settings tab picks it.
function wizardDriveId(drive) {
  return [...wizard.drives, ...((state.settings || {}).drives || [])].find((id) => drive.ids.includes(id)) || drive.ids[0];
}

// A fan of the settings in force, by its path.
function fanInForce(path) {
  return ((state.settings || {}).pwms || []).find((pwm) => pwm.path === path);
}

// The drives and the fans to choose from: those of the host, then the ones of the settings that are not there now (gone).
// Left out without a word, they would count for nothing once they are back.
function wizardDrives() {
  return driveRows(state.settings || { drives: [] });
}

function wizardFans() {
  const there = new Set(allPwms().map((pwm) => pwm.path));
  const gone = ((state.settings || {}).pwms || []).filter((pwm) => !there.has(pwm.path));
  return [...pwmChoices(), ...gone.map(({ path }) => ({ path, gone: true }))];
}

// The chosen fans that the PWM test can measure.
function fansToMeasure() {
  return wizardFans().filter((pwm) => !pwm.gone && pwm.path !== BMC_PWM && wizard.pwms.has(pwm.path)).map((pwm) => pwm.path);
}

// The name that a drive of the settings has here, by any name that it has there; "" when it is not chosen.
function wizardName(id) {
  const drive = wizardDrives().find((one) => one.ids.includes(id) || id === `/dev/${one.name}`);
  const name = drive ? wizardDriveId(drive) : "";
  return wizard.drives.has(name) ? name : "";
}

// The drives that are ticked at a first setup: the hard ones, but on USB. The kernel takes every memory stick there for a
// hard drive, such as the one that Unraid starts from, and hddfancontrol ends at a drive that gives no temperature. So does
// it at a volume of a RAID controller, or at one of another host (iSCSI): they are on no bus that the kernel names, and do
// not say that they are an ATA drive.
function wizardTicks(drive) {
  return drive.rotational !== false && drive.bus !== "usb" && (drive.bus !== "" || !drive.scsi);
}

// First start: nothing chosen yet and nothing saved from the web UI.
function wizardWanted() {
  if (!state.settings || state.settingsSource !== "environment") return false;
  if (state.settings.drives.length || state.settings.pwms.length) return false;
  try {
    return localStorage.getItem(WIZARD_SKIP_KEY) !== "1";
  } catch {
    return true;
  }
}

// Whether the temperatures (preset) or the sleep (spinDown) in force were set up before, and are no mere defaults: the
// drives sleep as soon as they are chosen, and the temperatures are for the fans.
function wizardInForce(what) {
  const { drives = [], pwms = [] } = state.settings || {};
  return drives.length > 0 && (what === "spinDown" || pwms.length > 0);
}

// The choice for the temperatures (preset) or the sleep (spinDown) that is in force, if it is one of ours.
function wizardSame(what) {
  const { control_mode: mode, drive_temp_min: min, drive_temp_max: max, spin_down_time_s: sleep, spin_down_drives: own } = state.settings || {};
  if (what === "preset") return Object.keys(PRESETS).find((name) => mode === "curve" && PRESETS[name].min === min && PRESETS[name].max === max);
  return Object.keys(SPIN_DOWN).find((name) => SPIN_DOWN[name] === sleep && !Object.keys(own || {}).length);
}

// The temperatures in force, as the cards of the choices have theirs: of the mode too, when it is not the curve.
function tempsInForce() {
  const { control_mode: mode, drive_temp_min: min, drive_temp_max: max, target_temp: target } = state.settings;
  return mode === "auto" ? `${t("mode.auto")} · ${ltr(`${fmtNumber(target)} °C`)}` : ltr(`${fmtNumber(min)} – ${fmtNumber(max)} °C`);
}

// How long the drives are idle before they sleep, as it is in force: each time that one of them has.
function sleepInForce() {
  const { drives, spin_down_time_s: common, spin_down_drives: own } = state.settings;
  const times = [...new Set(drives.map((id) => own[id] ?? common))].sort((a, b) => (a || Infinity) - (b || Infinity));
  return times.map((seconds) => (!seconds ? t("cron.mode_never") : seconds % 60 ? fmtUnit(seconds, "second") : fmtUnit(seconds / 60, "minute"))).join(" · ");
}

// One of the choices of a step: a radio button on a card.
function wizardChoice(what, name, title, range, text) {
  const radio = el("input", { type: "radio", name: what, value: name, checked: wizard[what] === name });
  radio.addEventListener("change", () => (wizard[what] = name));
  return el("label", { class: "preset" }, radio, el("strong", { text: title }), range ? el("span", { class: "preset-range", text: range }) : "", el("small", { class: "muted", text }));
}

// It begins with what is in force, or with what suits most when nothing is. With none of the chosen drives or fans on the
// host, it is another host, or has other parts now: those that are gone are there to be ticked, and are not.
function openWizard() {
  const settings = state.settings || {};
  const drives = wizardDrives().filter((drive) => (settings.drives || []).some((id) => drive.ids.includes(id) || id === `/dev/${drive.name}`));
  const fans = wizardFans().filter((pwm) => fanInForce(pwm.path));
  wizard.open = true;
  wizard.step = 0;
  wizard.drives = new Set();
  wizard.drives = new Set((drives.some((drive) => !drive.gone) ? drives : state.hardware.drives.filter(wizardTicks)).map(wizardDriveId));
  wizard.pwms = new Set(fans.some((pwm) => !pwm.gone) ? fans.map((pwm) => pwm.path) : []);
  wizard.measured = {};
  wizard.preset = wizardSame("preset") || (wizardInForce("preset") ? "now" : "balanced");
  wizard.spinDown = wizardSame("spinDown") || (wizardInForce("spinDown") ? "now" : "never");
  showTab("setup");
  renderBanners();
  renderWizard();
}

// By hand, from any tab. When it opens by itself, at the first start, the alerts above it come first.
// One that was left for another tab goes on where it was, with what was chosen.
function startWizard() {
  if (wizard.open) {
    showTab("setup");
    renderBanners();
    renderWizard();
  } else {
    openWizard();
  }
  showTop("setup");
}

function closeWizard() {
  try {
    localStorage.setItem(WIZARD_SKIP_KEY, "1");
  } catch {
    // Then the guided setup may open again at the next visit; no harm.
  }
  wizard.open = false;
  stopIdentify();
  showTab("overview");
  renderBanners();
  showTop("overview");
}

function wizardNav(canGoOn, nextLabel = t("wizard.next"), onNext = () => goTo(wizard.step + 1)) {
  const back = el("button", { type: "button", class: "secondary", "data-icon": "arrow_left", text: t("wizard.back"), onclick: () => goTo(wizard.step - 1) });
  back.hidden = wizard.step === 0;
  const next = el("button", { type: "button", "data-icon": "arrow_right", text: nextLabel, disabled: !canGoOn, onclick: onNext });
  const skip = el("button", { type: "button", class: "link", text: t("wizard.close"), onclick: closeWizard });
  const nav = el("div", { class: "actions wizard-nav" }, back, next, skip);
  applyIcons(nav);
  return nav;
}

function goTo(step) {
  stopIdentify();
  wizard.step = Math.max(0, Math.min(STEPS.length - 1, step));
  renderWizard();
  showTop("setup");
}

function renderWizard() {
  const name = STEPS[wizard.step];
  const progress = el(
    "ol",
    { class: "wizard-steps", "aria-label": t("wizard.progress") },
    ...STEPS.map((step, index) =>
      el("li", { class: index < wizard.step ? "done" : index === wizard.step ? "current" : "", "aria-current": index === wizard.step ? "step" : null }, el("span", { text: String(index + 1) })),
    ),
  );
  const body = el("div", { class: "wizard-body" });
  const steps = { welcome: stepWelcome, drives: stepDrives, fans: stepFans, measure: stepMeasure, temps: stepTemps, spindown: stepSpinDown, summary: stepSummary };
  steps[name](body);
  $("setup-progress").replaceChildren(progress);
  $("setup-body").replaceChildren(body);
  updateFanChoices();
}

function stepTitle(iconName, key) {
  return el("h2", { "data-icon": iconName, text: t(key) });
}

function finish(body) {
  applyIcons(body);
}

// --- welcome ---------------------------------------------------------------

function stepWelcome(body) {
  body.append(stepTitle("wizard", "wizard.welcome_title"), el("p", { text: t("wizard.welcome_text") }));
  const list = el("ul", { class: "wizard-list" });
  for (const key of ["wizard.welcome_1", "wizard.welcome_2", "wizard.welcome_3", "wizard.welcome_4"]) list.append(el("li", { text: t(key) }));
  body.append(list);
  if (state.status && state.status.read_only) {
    body.append(banner("error", t("wizard.read_only")), wizardNav(false));
  } else if (!pwmChoices().length) {
    const notes = readOnlyNotes();
    body.append(...(notes.length ? notes : [t("wizard.no_pwm")]).map((text) => banner("warning", text)), wizardNav(false));
  } else {
    body.append(el("p", { class: "muted small", text: t("wizard.welcome_safe") }), wizardNav(true, t("wizard.start")));
  }
  finish(body);
}

// --- drives ----------------------------------------------------------------

function stepDrives(body) {
  body.append(stepTitle("drive", "wizard.drives_title"), el("p", { text: t("wizard.drives_text") }));
  const list = el("div", { class: "choice-list" });
  for (const drive of wizardDrives()) {
    const id = wizardDriveId(drive);
    const kind = drive.bus === "usb" ? "USB" : drive.rotational === false ? t("wizard.ssd") : t("wizard.hdd");
    const about = drive.gone ? el("small", { class: "error", text: t("bays.missing") }) : el("small", { class: "muted", text: `${drive.name} · ${fmtBytes(drive.size_bytes)} · ${kind}` });
    const box = el("input", { type: "checkbox", checked: wizard.drives.has(id) });
    box.addEventListener("change", () => {
      if (box.checked) wizard.drives.add(id);
      else wizard.drives.delete(id);
      next.disabled = wizard.drives.size === 0;
    });
    list.append(
      el(
        "label",
        { class: "choice" },
        box,
        icon("drive"),
        el("span", { class: "choice-text" }, el("strong", { text: driveLabelById(id) || drive.model || shortPath(drive.name) }), about),
      ),
    );
  }
  if (!state.hardware.drives.length) list.append(el("p", { class: "muted", text: t("wizard.no_drives") }));
  body.append(list, el("p", { class: "muted small", text: t("wizard.drives_hint") }));
  const nav = wizardNav(wizard.drives.size > 0);
  const next = nav.querySelector("button:not(.secondary):not(.link)");
  body.append(nav);
  finish(body);
}

// --- fans ------------------------------------------------------------------

async function identify(path) {
  stopIdentify();
  let manual = false;
  try {
    if (!state.status.manual) {
      await api("PUT", "/api/manual", { enabled: true });
      manual = true;
    }
    await api("PUT", "/api/manual/pwm", { path, value: 255 });
  } catch (error) {
    alertBanner(errorText(error));
    // The page asks for the status all the time, which keeps manual control on: end it here.
    if (manual) api("PUT", "/api/manual", { enabled: false }).catch(() => {}).finally(pollStatus);
    return;
  }
  wizard.identifying = { path, left: IDENTIFY_SECONDS };
  renderWizard();
  wizard.timer = setInterval(async () => {
    if (!wizard.identifying) return;
    wizard.identifying.left -= 1;
    if (wizard.identifying.left <= 0) {
      stopIdentify();
      renderWizard();
      return;
    }
    await pollHardware();
  }, 1000);
}

// The speeds in the step of the fans, when it is drawn and at every poll of the hardware, which comes each second while a
// fan runs. Only the numbers change: building the step again would throw away a name being typed.
function updateFanChoices() {
  if (STEPS[wizard.step] !== "fans") return;
  for (const pwm of pwmChoices()) {
    const line = document.querySelector(`#setup-body .choice[data-path="${CSS.escape(pwm.path)}"]`);
    if (!line) continue;
    setText(line.querySelector(".reading"), `${fmtPct(pwm.value)} · ${fmtRpm(pwm.rpm)}`);
    const busy = wizard.identifying && wizard.identifying.path === pwm.path;
    if (busy) setText(line.querySelector("button").lastChild, t("wizard.identify_running", { seconds: wizard.identifying.left }));
  }
}

// Leaving manual control gives every output back the setting it had.
function stopIdentify() {
  if (wizard.timer === null) return;
  clearInterval(wizard.timer);
  wizard.timer = null;
  wizard.identifying = null;
  api("PUT", "/api/manual", { enabled: false })
    .catch((error) => alertBanner(errorText(error)))
    .finally(pollStatus);
}

function stepFans(body) {
  body.append(stepTitle("fan", "wizard.fans_title"), el("p", { text: t("wizard.fans_text") }), banner("warning", t("fans.only_drives")));
  const list = el("div", { class: "choice-list" });
  for (const [index, pwm] of wizardFans().entries()) {
    const busy = wizard.identifying && wizard.identifying.path === pwm.path;
    const box = el("input", { type: "checkbox", id: `wizard-fan-${index}`, checked: wizard.pwms.has(pwm.path) });
    box.addEventListener("change", () => {
      if (box.checked) wizard.pwms.add(pwm.path);
      else wizard.pwms.delete(pwm.path);
      next.disabled = wizard.pwms.size === 0;
    });
    if (pwm.gone) {
      const text = el("span", { class: "choice-text" }, el("strong", { text: pwmLabel(pwm.path) }), el("small", { class: "error", text: t("fans.not_found") }));
      list.append(el("label", { class: "choice" }, box, icon("fan"), text));
      continue;
    }
    const name = labelInput(pwm.path, state.labels[pwm.path]);
    const button = el("button", {
      type: "button",
      class: busy ? "danger" : "secondary",
      "data-icon": "fan",
      text: busy ? t("wizard.identify_running", { seconds: wizard.identifying.left }) : t("wizard.identify"),
      disabled: Boolean(wizard.identifying) && !busy,
      onclick: () => (busy ? (stopIdentify(), renderWizard()) : identify(pwm.path)),
    });
    list.append(
      el(
        "div",
        { class: `choice${busy ? " active" : ""}`, "data-path": pwm.path },
        box,
        icon("fan", busy ? "spin-fast" : spinClass(pwm)),
        el("span", { class: "choice-text" }, el("label", { class: "choice-text", for: box.id }, el("strong", { text: pwmLabel(pwm.path) }), el("small", { class: "muted reading" })), name),
        button,
      ),
    );
  }
  body.append(list, ...[t("wizard.fans_hint"), ...readOnlyNotes()].map((text) => el("p", { class: "muted small", text })));
  const nav = wizardNav(wizard.pwms.size > 0);
  const next = nav.querySelector("button:not(.secondary):not(.link)");
  body.append(nav);
  finish(body);
}

// --- measure (PWM test) ----------------------------------------------------

// The drives are not in the settings yet: named here, they are watched during the test.
async function startMeasure() {
  try {
    await api("POST", "/api/pwm-test", { paths: fansToMeasure(), drives: [...wizard.drives] });
  } catch (error) {
    alertBanner(errorText(error));
  }
  await pollStatus();
  renderWizard();
}

// The start and stop of a fan: as measured now, as they are in force, or safe for nearly every fan.
function wizardValues(path) {
  if (path === BMC_PWM) return { start: BMC_START_STOP, stop: BMC_START_STOP };  // its fans never stop
  return wizard.measured[path] || fanInForce(path) || { start: SAFE_START, stop: SAFE_STOP };
}

// How far the PWM test is, as one text to compare.
function wizardTest() {
  return JSON.stringify([state.status.pwm_test, wizard.measured]);
}

// Called by pollStatus: follows the PWM test while this step is shown. Drawn again only when there is something new: the
// focus of the keyboard goes with the button that has it.
function wizardOnStatus() {
  if (state.tab !== "setup" || STEPS[wizard.step] !== "measure") return;
  const test = state.status.pwm_test;
  for (const [path, result] of Object.entries(test.results)) {
    if (result.status === "done" && wizard.pwms.has(path)) wizard.measured[path] = { start: result.start, stop: result.stop };
  }
  if (wizard.tested !== wizardTest()) renderWizard();
}

function stepMeasure(body) {
  body.append(stepTitle("pwmtest", "wizard.measure_title"), el("p", { text: t("wizard.measure_text") }));
  const test = state.status.pwm_test;
  wizard.tested = wizardTest();
  const table = el("table", { class: "list fan-values" }, headRow(t("fans.output"), t("pwmtest.status"), t("settings.start"), t("settings.stop")));
  const there = fansToMeasure();
  for (const path of wizard.pwms) {
    const result = test.paths.includes(path) ? test.results[path] || { status: "pending" } : null;
    const measured = wizard.measured[path];
    const { start, stop } = wizardValues(path);
    const before = t(!there.includes(path) ? "fans.not_found" : fanInForce(path) ? "fans.configured" : "wizard.not_measured");
    const status = path === BMC_PWM ? "—" : measured ? t("pwmtest.done") : result ? t(`pwmtest.${result.status}`) + (test.current === path ? " …" : "") : before;
    table.append(row(pwmLabel(path), status, String(start), String(stop)));
  }
  body.append(table, ...testFailures([...wizard.pwms]));
  const all = there.every((path) => wizard.measured[path]);
  const safe = [...wizard.pwms].some((path) => path !== BMC_PWM && !wizard.measured[path] && !fanInForce(path));
  if (test.running) {
    body.append(
      el("p", { class: "warning", text: t("wizard.measure_running") }),
      el("div", { class: "actions" }, el("button", { type: "button", class: "danger", text: t("action.cancel_test"), onclick: cancelPwmTest })),
    );
  } else if (!all) {
    if (test.stopped_by) body.append(el("p", { class: "error", text: t(`pwmtest.stopped_${test.stopped_by}`) }));
    body.append(
      safe ? el("p", { class: "muted small", text: t("wizard.measure_skip", { start: SAFE_START, stop: SAFE_STOP }) }) : "",
      el("div", { class: "actions" }, el("button", { type: "button", class: safe ? "" : "secondary", "data-icon": "pwmtest", text: t("wizard.measure_start"), onclick: startMeasure })),
    );
  }
  const nav = wizardNav(!test.running, safe ? t("wizard.measure_later") : t("wizard.next"));
  // Until the fans are measured, starting the test is the main choice.
  if (safe) nav.querySelector("button:not(.secondary):not(.link)").className = "secondary";
  body.append(nav);
  finish(body);
}

// --- temperatures ----------------------------------------------------------

function stepTemps(body) {
  body.append(stepTitle("thermometer", "wizard.temps_title"), el("p", { text: t("wizard.temps_text") }));
  const list = el("div", { class: "preset-list", role: "radiogroup" });
  if (wizardInForce("preset") && !wizardSame("preset")) list.append(wizardChoice("preset", "now", t("wizard.as_now"), tempsInForce(), t("wizard.as_now_text")));
  for (const [name, { min, max }] of Object.entries(PRESETS)) {
    list.append(wizardChoice("preset", name, t(`wizard.preset_${name}`), ltr(`${min} – ${max} °C`), t(`wizard.preset_${name}_text`, { min, max })));
  }
  body.append(list, el("p", { class: "muted small", text: t("wizard.temps_hint") }), wizardNav(true));
  finish(body);
}

// --- spin down -------------------------------------------------------------

function stepSpinDown(body) {
  body.append(stepTitle("moon", "wizard.spindown_title"), el("p", { text: t("wizard.spindown_text") }));
  const list = el("div", { class: "preset-list", role: "radiogroup" });
  if (wizardInForce("spinDown") && !wizardSame("spinDown")) list.append(wizardChoice("spinDown", "now", t("wizard.as_now"), sleepInForce(), t("wizard.as_now_text")));
  for (const name of Object.keys(SPIN_DOWN)) list.append(wizardChoice("spinDown", name, t(`wizard.spindown_${name}`), "", t(`wizard.spindown_${name}_text`)));
  body.append(list, el("p", { class: "muted small", text: t("settings.spin_down_config") }), wizardNav(true));
  finish(body);
}

// --- summary and save ------------------------------------------------------

// The monitored drives: those of the settings, under the names that their SMART data is kept by (out of the list, it would
// be deleted), and the chosen ones of the host. Only a name such as /dev/sda makes way for the stable one.
function wizardMonitored(chosen) {
  const before = ((state.settings || {}).monitor_drives || []).filter((id) => !chosen.some((drive) => id === `/dev/${drive.name}`));
  return [...before, ...chosen.filter((drive) => !before.some((id) => drive.ids.includes(id))).map(wizardDriveId)];
}

// What the settings have for single drives (limits, a time of its own), for the chosen ones, under their names here.
function wizardOwn(values) {
  return Object.fromEntries(Object.entries(values || {}).map(([id, own]) => [wizardName(id), own]).filter(([id]) => id));
}

// What the answers do not touch stays as it is, unless the server would refuse it with
// them: a limit of a drive not chosen here, and a target (of the auto mode) over the
// maximum. What is of one drive moves to the name the guided setup gives it. A SAS drive
// does not know the command that is usual, ata: with auto each drive gets the one it knows.
function wizardDocument() {
  const { min, max } = PRESETS[wizard.preset] || {};
  const temps = wizard.preset === "now" ? {} : { control_mode: "curve", drive_temp_min: min, drive_temp_max: max, target_temp: Math.min(state.settings.target_temp, max - 5) };
  const sleep = wizard.spinDown === "now" ? { spin_down_drives: wizardOwn(state.settings.spin_down_drives) } : { spin_down_time_s: SPIN_DOWN[wizard.spinDown], spin_down_drives: {} };
  const chosen = state.hardware.drives.filter((drive) => wizard.drives.has(wizardDriveId(drive)));
  const scsi = chosen.some((drive) => drive.scsi);
  return {
    ...state.settings,
    ...temps,
    ...sleep,
    drive_limits: wizardOwn(state.settings.drive_limits),
    drives: [...wizard.drives],
    monitor_drives: wizardMonitored(chosen),
    pwms: [...wizard.pwms].map((path) => {
      const { start, stop } = wizardValues(path);
      return { path, start, stop, drives: ((fanInForce(path) || {}).drives || []).map(wizardName).filter(Boolean) };
    }),
    spin_down_command: scsi && state.settings.spin_down_command === "ata" ? "auto" : state.settings.spin_down_command,
  };
}

function stepSummary(body) {
  const { min, max } = PRESETS[wizard.preset] || {};
  body.append(stepTitle("check", "wizard.summary_title"), el("p", { text: t("wizard.summary_text") }));
  const table = el("table", { class: "list labels" });
  const drives = wizardDrives().filter((d) => wizard.drives.has(wizardDriveId(d)));
  table.append(row(t("wizard.summary_drives"), drives.map((d) => driveLabelById(wizardDriveId(d)) || (d.gone ? shortPath(d.name) : `${d.model} (${d.name})`)).join(", ")));
  table.append(row(t("wizard.summary_fans"), [...wizard.pwms].map(pwmLabel).join(", ")));
  table.append(row(t("wizard.summary_temps"), wizard.preset === "now" ? `${t("wizard.as_now")} · ${tempsInForce()}` : `${t(`wizard.preset_${wizard.preset}`)} · ${ltr(`${min} – ${max} °C`)}`));
  table.append(row(t("wizard.summary_spindown"), wizard.spinDown === "now" ? `${t("wizard.as_now")} · ${sleepInForce()}` : t(`wizard.spindown_${wizard.spinDown}`)));
  const result = el("p", { class: "error" });
  body.append(table, result, wizardNav(true, t("wizard.save"), () => saveWizard(result)));
  finish(body);
}

async function saveWizard(result) {
  result.textContent = "";
  const doc = wizardDocument();
  try {
    takeSettings(await api("PUT", "/api/settings", { ...doc, revision: state.settingsRevision }));
  } catch (error) {
    const problems = error.data && error.data.problems ? error.data.problems.map((p) => `${problemPlace(p.field, doc)}: ${t(`error.${p.code}`, p.params || {})}`) : [];
    result.textContent = [errorText(error), ...problems].join(" ");
    return;
  }
  closeWizard();
  await pollStatus();
  renderSettings();
}
