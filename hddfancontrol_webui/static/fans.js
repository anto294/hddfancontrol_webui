"use strict";

// The Fans tab (manual control) and the PWM test.
// Loaded after app.js, whose helpers and state it uses; see app.js for the rules.

// ---------------------------------------------------------------------------
// Fans: manual control
// ---------------------------------------------------------------------------

function renderFansState() {
  const status = state.status;
  if (!status) return;
  const button = $("manual-toggle");
  setText(button, status.manual ? t("action.leave_manual") : t("action.enter_manual"));
  button.className = status.manual ? "danger" : "";
  button.disabled = status.pwm_test.running || status.read_only;
  $("manual-safety").hidden = !status.fans.safety;
  const reason = status.fans.safety_reason;
  setText($("manual-safety"), reason === "stale" ? t("fans.safety_stale") : reason === "error" ? t("fans.safety_error") : t("fans.safety"));
  const choices = new Set(pwmChoices().map((pwm) => pwm.path));
  for (const line of document.querySelectorAll("#fan-list .fan-line")) {
    line.querySelector("input[type=range]").disabled = !status.manual || status.fans.safety || !choices.has(line.dataset.path);
    showSlider(line);
  }
}

// A slider that cannot be moved is no slider: out of manual control a bar shows the speed.
function showSlider(line) {
  const range = line.querySelector("input[type=range]");
  range.hidden = range.disabled;
  line.querySelector(".bar").toggleAttribute("hidden", !range.disabled);
}

function sendPwm(path, value) {
  clearTimeout(state.pending.get(path));
  state.pending.set(
    path,
    setTimeout(async () => {
      try {
        await api("PUT", "/api/manual/pwm", { path, value });
      } catch (error) {
        alertBanner(errorText(error));
      }
    }, 120),
  );
}

// A fan in use: chosen in the settings, named, or turning. The other outputs
// (empty connectors, the CPU of another board) go in a folded list.
function fanInUse(pwm, configured) {
  return configured.has(pwm.path) || Boolean(state.labels[pwm.path]) || Boolean(pwm.rpm);
}

function fanLine(pwm) {
  state.dragging.delete(pwm.path); // the line of before may have gone with its chip while its slider was dragged
  const range = el("input", { type: "range", min: 0, max: 255, step: 1, "aria-label": pwm.path });
  range.addEventListener("pointerdown", () => state.dragging.add(pwm.path));
  range.addEventListener("pointerup", () => state.dragging.delete(pwm.path));
  const line = el(
    "div",
    { class: "fan-line", "data-path": pwm.path },
    el(
      "div",
      { class: "fan-name" },
      el("strong", { text: shortPath(pwm.path) }),
      el("span", { class: "badge" }),
      labelInput(pwm.path, state.labels[pwm.path]),
      el("small", { class: "muted", text: ltr(pwm.path) }),
    ),
    range,
    bar(0, "fan"),
    el("span", { class: "pct" }),
    el("span", { class: "rpm" }),
  );
  range.addEventListener("input", () => {
    setText(line.querySelector(".pct"), fmtPct(Number(range.value)));
    sendPwm(pwm.path, Number(range.value));
  });
  return line;
}

// Put nodes in a container in this order, moving only what is out of place,
// and never a line being used (moving it would drop the focus or the drag).
function placeLines(container, lines) {
  lines.forEach((line, index) => {
    if (container.children[index] === line) return;
    if (line.contains(document.activeElement) || state.dragging.has(line.dataset.path)) return;
    container.insertBefore(line, container.children[index] || null);
  });
}

// The fan chips of the motherboard that no driver of this kernel reads, and those whose driver only reads them: why their
// fans are not in the list below, or cannot be controlled.
// Drawn only when it changes, so that the name of a chip can be selected and copied between two rounds.
function renderFanNotes() {
  const box = $("fan-notes");
  const notes = [...noDriverNotes(), ...readOnlyNotes()];
  if (notes.join("\n") === [...box.children].map((note) => note.textContent).join("\n")) return;
  box.replaceChildren(...notes.map((text) => el("p", { class: "small", text })));
}

function renderFans() {
  renderFanNotes();
  const list = $("fan-list");
  const manual = state.status ? state.status.manual : false;
  const configured = new Set((state.settings ? state.settings.pwms : []).map((pwm) => pwm.path));
  const chips = state.hardware.hwmons.filter((device) => device.pwms.length);
  // With a chip that has no driver the notes above say why there is none.
  const unexplained = !chips.length && !noDriverNotes().length;
  // A chip that is gone, or has another number now, leaves the list; and so does what is said while there is none.
  for (const node of [...list.children]) {
    if (node.dataset.hwmon ? !chips.some((device) => device.hwmon === node.dataset.hwmon) : !unexplained) node.remove();
  }
  for (const [index, device] of chips.entries()) {
    let group = list.querySelector(`[data-hwmon="${device.hwmon}"]`);
    if (!group) {
      group = el(
        "div",
        { class: "fan-group", "data-hwmon": device.hwmon },
        el("h3"),
        el("div", { class: "fan-main" }),
        el("details", { class: "fan-others" }, el("summary"), el("p", { class: "muted small", text: t("fans.others_hint") }), el("div", { class: "fan-rest" })),
      );
      list.insertBefore(group, list.children[index] || null);
    }
    setText(group.querySelector("h3"), `${device.name || "?"} (${device.hwmon})`);
    for (const line of group.querySelectorAll(".fan-line")) if (!device.pwms.some((pwm) => pwm.path === line.dataset.path)) line.remove();
    const main = [];
    const rest = [];
    for (const pwm of device.pwms) {
      const line = group.querySelector(`[data-path="${CSS.escape(pwm.path)}"]`) || fanLine(pwm);
      const range = line.querySelector("input[type=range]");
      if (!state.dragging.has(pwm.path) && document.activeElement !== range) {
        if (pwm.value !== null) range.value = pwm.value;
        setText(line.querySelector(".pct"), fmtPct(pwm.value));
      }
      range.disabled = !manual || (state.status && state.status.fans.safety) || pwm.read_only;
      line.querySelector(".bar").replaceWith(bar(pwm.value === null ? 0 : pwm.value / 255, "fan"));
      showSlider(line);
      setText(line.querySelector(".rpm"), fmtRpm(pwm.rpm));
      // Another page may have changed its name, or the chip of another fan have taken this number. What is typed stays.
      const name = line.querySelector(".label-input");
      const label = state.labels[pwm.path] || "";
      if (name.defaultValue !== label && name !== document.activeElement) name.defaultValue = name.value = label;
      const badge = line.querySelector(".badge");
      setText(badge, configured.has(pwm.path) ? t("fans.configured") : "");
      badge.hidden = !configured.has(pwm.path);
      (fanInUse(pwm, configured) ? main : rest).push({ pwm, line });
    }
    // The chosen fans first, each list in the order of the chip.
    main.sort((a, b) => Number(configured.has(b.pwm.path)) - Number(configured.has(a.pwm.path)));
    placeLines(group.querySelector(".fan-main"), main.map((item) => item.line));
    placeLines(group.querySelector(".fan-rest"), rest.map((item) => item.line));
    const others = group.querySelector(".fan-others");
    others.hidden = rest.length === 0;
    setText(others.querySelector("summary"), t("fans.others", { count: rest.length }));
  }
  if (!list.children.length && unexplained) list.replaceChildren(el("p", { class: "muted", text: t("banner.no_pwm") }));
}

async function toggleManual() {
  const enabled = !(state.status && state.status.manual);
  try {
    await api("PUT", "/api/manual", { enabled });
  } catch (error) {
    alertBanner(errorText(error));
  }
  await pollStatus();
  await pollHardware();
}

// ---------------------------------------------------------------------------
// PWM test
// ---------------------------------------------------------------------------

function renderPwmTestList() {
  const list = $("pwmtest-list");
  // The rows that are there stay, with their tick and the focus: only what they say changes.
  const rows = new Map([...list.children].map((row) => [row.querySelector("input").value, row]));
  putNodes(
    list,
    pwmChoices()
      .filter((pwm) => pwm.path !== BMC_PWM)
      .map((pwm) => {
        const row = rows.get(pwm.path) || el("label", { class: "check" }, el("input", { type: "checkbox", value: pwm.path }), el("span"));
        setText(row.querySelector("span"), `${pwmLabel(pwm.path)} — ${fmtRpm(pwm.rpm)}`);
        return row;
      }),
  );
  renderChoiceNotes("pwmtest-notes");
}

// Why the test of these fans failed, a line each: in words for what happens with many fans (the reason), else with those
// of hddfancontrol.
function testFailures(paths) {
  const results = state.status.pwm_test.results;
  const failed = paths.filter((path) => results[path] && results[path].status === "failed");
  return failed.map((path) => {
    const { reason = "other", error = "" } = results[path];
    const why = t(`pwmtest.reason_${reason}`, { error: error.replace(/\.$/, ""), start: SAFE_START, stop: SAFE_STOP });
    return el("p", { class: "small", text: `${pwmLabel(path)}: ${why}` });
  });
}

function renderPwmTest() {
  const test = state.status.pwm_test;
  $("pwmtest-start").disabled = test.running || state.status.read_only || !pwmChoices().length;
  $("pwmtest-cancel").disabled = !test.running;
  $("pwmtest-unwatched").hidden = !state.settings || state.settings.drives.length > 0;
  $("pwmtest-results-card").hidden = !test.paths.length; // no test since the start
  const rows = [headRow(t("fans.output"), t("pwmtest.status"), t("settings.start"), t("settings.stop"))];
  for (const path of test.paths) {
    const result = test.results[path] || { status: "pending" };
    const status = t(`pwmtest.${result.status}`) + (test.current === path ? " …" : "");
    rows.push(row(pwmLabel(path), status, String(result.start ?? "–"), String(result.stop ?? "–")));
  }
  putNodes($("pwmtest-results"), rows);
  putNodes($("pwmtest-reasons"), testFailures(test.paths));
  $("pwmtest-use").disabled = !Object.values(test.results).some((r) => r.status === "done");
  const stopped = $("pwmtest-stopped");
  stopped.hidden = !test.stopped_by;
  setText(stopped, test.stopped_by ? t(`pwmtest.stopped_${test.stopped_by}`) : "");
}

async function startPwmTest() {
  const paths = [...$("pwmtest-list").querySelectorAll("input:checked")].map((i) => i.value);
  if (!paths.length) return;
  try {
    await api("POST", "/api/pwm-test", { paths });
  } catch (error) {
    alertBanner(errorText(error));
  }
  pollStatus();
}

async function cancelPwmTest() {
  try {
    await api("DELETE", "/api/pwm-test");
  } catch (error) {
    alertBanner(errorText(error));
  }
  pollStatus();
}

function usePwmResults() {
  showTab("settings");
  const results = state.status.pwm_test.results;
  for (const [path, result] of Object.entries(results)) {
    if (result.status !== "done") continue;
    const line = $("pwm-list").querySelector(`tr[data-path="${CSS.escape(path)}"]`);
    if (!line) continue;
    line.querySelector("[name=pwm_use]").checked = true;
    line.querySelector("[name=pwm_start]").value = result.start;
    line.querySelector("[name=pwm_stop]").value = result.stop;
  }
  const result = $("save-result");
  result.textContent = t("pwmtest.review");
  result.className = "small";
  renderUnsaved();
}

// ---------------------------------------------------------------------------
// Hardware support request: the issue form of GitHub (hardware_support.yml),
// filled in from GET /api/support. The user sees everything before sending.
// ---------------------------------------------------------------------------

const SUPPORT_FORM = "https://github.com/anto294/hddfancontrol_webui/issues/new";
// GitHub refuses longer addresses: the log, then the host report, are cut to fit.
const SUPPORT_MAX_URL = 7500;
let support = null;

function supportUrl(data) {
  const params = new URLSearchParams({ template: "hardware_support.yml", title: "[Hardware support] ", system: data.system, host: data.host, logs: data.logs });
  // EXPERIMENTAL: what the web UI knows of the BMC goes in the form's ipmitool field.
  if (data.bmc) params.set("bmc", data.bmc);
  return `${SUPPORT_FORM}?${params}`;
}

// The report cut until its link fits: the oldest log lines go first, then the end of the host part.
// The BMC part goes last, and only its last sensors: it is what a server's request is about.
function fitSupport(data) {
  const fitted = { ...data };
  let logs = fitted.logs.split("\n");
  while (supportUrl(fitted).length > SUPPORT_MAX_URL && logs.length && logs[0] !== "") {
    logs = logs.slice(1);
    fitted.logs = logs.join("\n");
  }
  while (supportUrl(fitted).length > SUPPORT_MAX_URL && fitted.host.length > 200) {
    fitted.host = `${fitted.host.slice(0, Math.floor(fitted.host.length * 0.9))}\n…`;
  }
  let bmc = (fitted.bmc || "").split("\n");
  while (supportUrl(fitted).length > SUPPORT_MAX_URL && bmc.length > 6) {
    bmc = bmc.slice(0, -1);
    fitted.bmc = `${bmc.join("\n")}\n…`;
  }
  return { fitted, cut: fitted.logs !== data.logs || fitted.host !== data.host || fitted.bmc !== data.bmc };
}

function supportText(data) {
  const bmc = data.bmc ? `\n\n${data.bmc}` : "";
  return `System: ${data.system}\n\n${data.host}${bmc}\n\n== log\n${data.logs}`;
}

async function prepareSupport(fromBanner) {
  if (fromBanner) showTab("fans");
  const result = $("support-result");
  result.textContent = "";
  try {
    support = await api("GET", "/api/support");
  } catch (error) {
    $("support-preview").hidden = false;
    say(result, errorText(error));
    return;
  }
  // The whole report shows (and is copied); only the link may carry less.
  $("support-text").textContent = supportText(support);
  $("support-short").hidden = !fitSupport(support).cut;
  $("support-preview").hidden = false;
  $("support-card").scrollIntoView({ block: "start" });
}

function openSupport() {
  if (!support) return;
  window.open(supportUrl(fitSupport(support).fitted), "_blank", "noopener,noreferrer");
}

// The whole report, uncut.
async function copySupport() {
  if (support) await copyText($("support-text"), $("support-result"), supportText(support));
}
