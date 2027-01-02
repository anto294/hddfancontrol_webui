"use strict";

// The SMART tab: one card per monitored drive, with what it is and how it is connected.
// Loaded after app.js, whose helpers and state it uses; see app.js for the rules.

// ---------------------------------------------------------------------------
// SMART
// ---------------------------------------------------------------------------

// Counters that should stay at 0: shown up front when they are not.
const SMART_ERRORS = ["reallocated_sectors", "pending_sectors", "offline_uncorrectable", "reported_uncorrectable", "crc_errors", "media_errors"];
// Cards with problems come first.
const SMART_ORDER = { failing: 0, warning: 1, error: 2, standby: 3, ok: 4 };

const present = (value) => value !== undefined && value !== null && value !== "";

// "Seagate Exos X16 · ZL2L1F91": the name given to the drive, or its family
// (or model) and serial number, instead of the long /dev/disk/by-id name.
function smartTitle(device, data) {
  const label = driveLabelById(device);
  if (label) return label;
  const what = data.family || shortModel(data.model) || shortPath(device);
  return data.serial ? `${what} · ${data.serial}` : what;
}

// How a self-test ended, in the language of the page: from passed, or from smartctl's words, shown as they are when unknown.
function selftestResult(test) {
  const said = test.result || "";
  if (test.passed === true) return t("smart.selftest_ok");
  if (test.passed === false) return t("smart.selftest_failed");
  if (/^(Aborted|Interrupted)/.test(said)) return t("smart.selftest_aborted");
  return /in progress/.test(said) ? t("smart.selftest_running") : said;
}

// "Long · Failed · Completed: read failure · 30960 hours": the kind, the result, smartctl's words for the reason when
// the test did not pass, and the power-on time it ran at. smartctl calls the kinds "Short offline", "Extended captive"
// (ATA), "Short", "Extended" (NVMe) or "Background short", "Background long" (SAS); any other is shown as it is.
function selftestText(test) {
  const type = String(test.type || "");
  const named = (first, last) => type.startsWith(first) || type.endsWith(last);
  const kind = named("Short", " short") ? t("smart.selftest_short") : named("Extended", " long") ? t("smart.selftest_long") : type;
  const result = selftestResult(test);
  const reason = test.passed === true || test.result === result ? "" : test.result;
  return [kind, result, reason, present(test.hours) ? fmtUnit(test.hours, "hour") : ""].filter(Boolean).join(" · ");
}

// "3.5 inches" and "< 1.8 inches" of smartctl in the language of the page; other form factors are names ("M.2").
function formFactorText(name) {
  const inches = /^(< )?([\d.]+) inch(?:es)?$/.exec(name || "");
  return inches ? `${inches[1] || ""}${fmtUnit(Number(inches[2]), "inch")}` : name;
}

// What the badge of a card says. A drive that is gone keeps the last data it gave (monitor.py): their "OK" is of another day.
function cardState(data) {
  const status = data.status || "error";
  return data.missing ? { level: "error", text: t("bays.missing") } : { level: status, text: t(`smart.status.${status}`) };
}

function smartCard(device, data) {
  const { level: status, text: statusText } = cardState(data);
  const drive = state.hardware.drives.find((d) => d.ids.includes(device));
  const card = el(
    "article",
    { class: `card smart smart-${status}` },
    el("div", { class: "card-head" }, el("h3", { text: smartTitle(device, data), title: device }), el("span", { class: `badge ${status}`, text: statusText })),
  );
  const sub = [shortModel(data.model), data.capacity_bytes ? fmtBytes(data.capacity_bytes) : "", drive ? drive.name : ""].filter(Boolean).join(" · ");
  if (sub) card.append(el("p", { class: "muted small", text: sub }));
  card.append(driveIdentity(device, data));

  // What matters every day, up front; the rest under Details.
  const limit = data.temp_limit ?? null;
  const facts = el("div", { class: "facts" });
  const fact = (label, value, level = "", ...extra) =>
    facts.append(el("div", { class: `fact ${level}`.trim() }, el("span", { class: "muted small", text: label }), el("strong", { text: value }), ...extra));
  // Of a drive that is gone, neither how warm it is now nor how long it may last.
  const health = data.missing ? null : data.health;
  // The temperature is the one of now, and the polls keep it so; all the rest is of the SMART reading.
  if (!data.missing) {
    const temperature = el("div", { "data-device": device }, el("span", { class: "muted small", text: t("smart.temperature") }), el("strong"));
    drawTemp(temperature);
    facts.append(temperature);
  }
  if (present(data.temp_lifetime_max)) fact(t("smart.temp_lifetime_max_short"), fmtTemp(data.temp_lifetime_max), limit !== null && data.temp_lifetime_max > limit ? "warm" : "");
  if (present(data.power_on_hours)) fact(t("smart.power_on_hours"), t("smart.years", { years: fmtNumber(data.power_on_hours / 8766, 1) }));
  if (present(data.percentage_used)) fact(t("smart.percentage_used"), ltr(`${data.percentage_used} %`), data.percentage_used >= 90 ? "hot" : "");
  // A counter above 0 takes the colour of how much it raises the risk (health.py), not always red.
  for (const key of SMART_ERRORS) {
    if (!data[key]) continue;
    const attr = health ? health.attributes.find((a) => a.key === key) : null;
    fact(t(`smart.${key}`), String(data[key]), `band-${attr ? attr.band : WARNING_BAND}`);
  }
  // testing is there also while the log is empty (the first test of a drive).
  const test = data.selftest;
  if (test || data.testing) {
    const running = data.testing ?? test.running;
    fact(t("smart.selftest"), running ? t("smart.selftest_running") : selftestResult(test), test && test.passed === false ? "hot" : "");
  }
  // Failure rate and the chance the drive still works (health.py): statistics, said so above the cards.
  if (health && health.band !== null) {
    const urgent = data.status === "failing" ? "wide hot" : "wide"; // otherwise the scale has the colour
    fact(t("health.risk"), riskText(data, health), urgent, riskScale(health.band), el("span", { class: "muted small", text: riskVersus(data, health) }));
    // "Replace soon" is said once, by the risk.
    if (health.life && health.life.basis === "age") facts.append(survivalFact(health.life));
    else if (health.life && health.life.basis !== "risk") fact(t("health.life"), lifeText(health.life), "wide");
  }
  if (facts.children.length) card.append(facts);
  if (health && health.growing.length) card.append(el("p", { class: "warning small", text: t("health.growing", { counters: health.growing.map((key) => t(`smart.${key}`)).join(", ") }) }));

  // The maximum of the settings should stay under what the drive is made for.
  if (limit !== null && state.settings && state.settings.drive_temp_max > limit) {
    card.append(el("p", { class: "warning small", text: t("drive.max_over_limit", { max: fmtTemp(state.settings.drive_temp_max), limit: fmtTemp(limit) }) }));
  }
  for (const warning of data.warnings || []) card.append(el("p", { class: "warning small", text: t(`smart.warn.${warning}`) }));
  if (data.failed_past && data.failed_past.length) card.append(el("p", { class: "muted small", text: t("smart.failed_past", { attributes: data.failed_past.join(", ") }) }));
  for (const message of data.messages || []) card.append(el("p", { class: "error small", text: coded("alert.smart_error", message) }));
  // A drive that is gone: archive it (its data kept) or delete it.
  if (data.missing) {
    card.append(el("p", { class: "error small", text: t("drive.gone") }));
    if (driveControlled(device)) card.append(el("p", { class: "muted small", text: t("drive.gone_controlled") }));
    else {
      card.append(
        el(
          "div",
          { class: "actions" },
          el("button", { type: "button", class: "secondary", text: t("action.archive"), onclick: (event) => changeDrive("archive", device, event.target) }),
          confirmButton(t("action.delete_drive"), t("action.delete_confirm"), (button) => changeDrive("delete", device, button)),
        ),
      );
    }
  }

  const table = el("table", { class: "list labels" });
  const fields = [
    ["family", data.family],
    ["connection", connectionText(drive, data)],
    ["rpm", data.rpm ? fmtRpm(data.rpm) : null],
    ["form_factor", formFactorText(data.form_factor)],
    ["temp_limit", limit === null ? null : fmtTemp(limit)],
    ["temp_lifetime_max", present(data.temp_lifetime_max) ? fmtTemp(data.temp_lifetime_max) : null],
    ["serial", data.serial],
    ["firmware", data.firmware],
    ["power_on_hours", present(data.power_on_hours) ? `${fmtUnit(data.power_on_hours, "hour")} (${fmtUnit(Math.round(data.power_on_hours / 24), "day")})` : null],
    ["power_cycles", data.power_cycles],
    ["start_stop_count", data.start_stop_count],
    ["load_cycle_count", data.load_cycle_count],
    ...SMART_ERRORS.map((key) => [key, data[key]]),
    ["available_spare", present(data.available_spare) ? ltr(`${data.available_spare} %`) : null],
    ["selftest_last", test ? selftestText(test) : null],
    ["unsafe_shutdowns", data.unsafe_shutdowns],
  ];
  for (const [key, value] of fields) {
    if (present(value)) table.append(row(t(`smart.${key}`), String(value)));
  }
  // The details open in a window of their own (openDetails): the cards stay short.
  const details = el("div", {}, table, el("p", { class: "muted small", text: ltr(device) }));
  if (data.attributes && data.attributes.length) {
    const attrs = el("table", { class: "list attrs" }, headRow("ID", t("smart.attribute"), t("smart.value"), t("smart.worst"), t("smart.thresh"), t("smart.raw")));
    for (const attr of data.attributes) {
      const line = row(String(attr.id), attr.name, String(attr.value ?? ""), String(attr.worst ?? ""), String(attr.thresh ?? ""), String(attr.raw ?? ""));
      // Data saved before failed_now existed: any when_failed counts.
      const now = attr.failed_now ?? Boolean(attr.failed);
      if (attr.failed) line.className = now ? "failed" : "failed-past";
      line.children[1].className = "code";
      attrs.append(line);
    }
    // A temperature is among them, and it is not the one of the card.
    const read = el("p", { class: "muted small", text: t("smart.updated", { time: fmtTime(data.time) }) });
    details.append(el("h4", { text: t("smart.attributes") }), read, el("div", { class: "attrs-scroll" }, attrs));
  }
  if (health && health.attributes.length) {
    const risks = el("table", { class: "list attrs" }, headRow("ID", t("smart.attribute"), t("smart.raw"), t("health.ratio_head")));
    for (const attr of health.attributes) {
      const line = row(String(attr.id ?? ""), t(`smart.${attr.key}`), String(attr.value), fmtRatio(attr.ratio));
      line.lastChild.className = `band-${attr.band}`;
      risks.append(line);
    }
    details.append(el("h4", { text: t("health.title") }), el("div", { class: "attrs-scroll" }, risks));
  }
  // Where the numbers come from, when the card has any.
  const basis = health && health.life && health.life.basis !== "risk" ? health.life.basis : health && health.afr !== null ? "risk" : "";
  if (basis) details.append(el("p", { class: "muted small", text: t(`health.note_${basis}`) }));
  // The trend of the counters, read when the details are opened.
  const trend = el("div", { class: "smart-trend" });
  details.append(el("h4", { text: t("smart.trend") }), trend);
  const note = data.asleep ? t("smart.asleep_note") : "";
  card.append(
    el(
      "div",
      { class: "card-foot" },
      el("p", { class: "muted small", text: `${t("smart.updated", { time: fmtTime(data.time) })} ${note}` }),
      el("button", {
        type: "button",
        class: "secondary details-open",
        text: t("smart.details"),
        onclick: () => {
          openDetails(smartTitle(device, data), details);
          if (!trend.dataset.loaded) loadTrendOf(device, trend);
        },
      }),
    ),
  );
  return card;
}

// A window over the page with a drive's details; Escape, the close button or a click
// outside it closes it, and it leaves the page as it was.
function openDetails(title, body) {
  const close = el("button", { type: "button", class: "link dialog-close", text: t("action.close") });
  const dialog = el("dialog", { class: "details-dialog" }, el("div", { class: "dialog-head" }, el("h3", { text: title }), close), body);
  close.addEventListener("click", () => dialog.close());
  dialog.addEventListener("click", (event) => {
    if (event.target === dialog) dialog.close();
  });
  dialog.addEventListener("close", () => dialog.remove());
  document.body.append(dialog);
  dialog.showModal();
  close.focus();
}

// Drivers of controllers that are host bus adapters (HBA), not ports of the board.
const HBA_DRIVERS = ["mpt2sas", "mpt3sas", "mpi3mr", "megaraid_sas", "aacraid", "hpsa", "smartpqi", "mvsas", "isci", "pm80xx", "arcmsr"];

// "SATA 6.0 Gb/s · board (ahci)", "SATA via HBA (mpt3sas)", "NVMe 8.0 GT/s PCIe x4".
function connectionText(drive, data) {
  const bus = drive ? drive.bus : "";
  const protocol = (data.protocol || "").toUpperCase();
  let text = { sata: "SATA", sas: protocol === "ATA" ? "SATA" : "SAS", nvme: "NVMe", usb: "USB" }[bus] || (protocol === "ATA" ? "SATA" : protocol);
  if (data.link_now) text += ` ${data.link_now}`;
  if (data.link_max && data.link_now && data.link_max !== data.link_now) text += ` (${t("drive.link_max", { speed: data.link_max })})`;
  if (drive && drive.link) text += ` ${drive.link}`;
  const controller = drive ? drive.controller : "";
  if (controller === "ahci") text += ` · ${t("drive.ctrl_board")}`;
  else if (HBA_DRIVERS.includes(controller)) text += ` · ${t("drive.ctrl_hba", { driver: controller })}`;
  else if (controller && bus !== "nvme") text += ` · ${controller}`;
  return text.trim() || null;
}

// Brand and line, what it is made for, and how it records (SMR is a poor fit for ZFS).
function driveIdentity(device, data) {
  const info = data.catalog || {};
  const shingled = info.recording === "SMR";
  const about = [[info.brand, info.line].filter(Boolean).join(" "), info.use ? t(`drive.use.${info.use}`) : "", shingled ? "" : info.recording];
  const line = el("p", { class: "muted small identity", text: about.filter(Boolean).join(" · ") });
  // Shingled drives are slow to rewrite: the one thing here to look out for.
  if (shingled) line.append(el("span", { class: "badge warning", text: info.recording, title: t("drive.smr_hint") }));
  return line.childNodes.length ? line : "";
}

function renderSmart(data) {
  state.smartData = data;
  const list = $("smart-list");
  const rank = ([device, info]) => [SMART_ORDER[cardState(info).level] ?? 2, smartTitle(device, info)];
  const entries = Object.entries(data).sort((a, b) => {
    const [ra, na] = rank(a);
    const [rb, nb] = rank(b);
    return ra - rb || na.localeCompare(nb);
  });
  list.replaceChildren(...entries.map(([device, info]) => smartCard(device, info)));
  // The rate and the life left are statistics, and no promise: said on the page itself, not only under Details.
  $("smart-estimate").hidden = !entries.some(([, info]) => !info.missing && info.health && info.health.life);
  if (!entries.length) list.append(el("p", { class: "muted", text: t("smart.none") }));
}

// The temperature in a card, as it is now; hidden while there is none.
function drawTemp(fact) {
  const { text, level } = tempNow(bayDrive(fact.dataset.device));
  const className = `fact ${level}`.trim();
  if (fact.className !== className) fact.className = className;
  if (fact.hidden !== !text) fact.hidden = !text;
  setText(fact.lastChild, text);
}

// At every poll, and in place: cards drawn anew would lose the focus and a text that is selected.
function renderSmartTemps() {
  for (const fact of $("smart-list").querySelectorAll("[data-device]")) drawTemp(fact);
}

// The band of a counter above 0 with no rate of its own (NVMe media errors): WARNING_BAND of health.py.
const WARNING_BAND = 4;
const RISK_BANDS = 7;

// "2.5 %": an annual failure rate.
function fmtAfr(afr) {
  return ltr(`${fmtNumber(afr * 100, afr < 0.1 ? 1 : 0)} %`);
}

// "×3.0": how many times a clean drive's rate.
function fmtRatio(ratio) {
  return ltr(`×${fmtNumber(ratio, 1)}`);
}

// "98.6 %": a chance, never rounded to a certainty either way.
function fmtChance(chance) {
  const percent = Math.min(99.9, chance * 100);
  if (percent < 1) return ltr("< 1 %");
  return ltr(`${fmtNumber(percent, percent >= 10 ? 1 : 0)} %`);
}

// "1.4 % a year", or what the drive itself says when it has no counters.
function riskText(data, health) {
  if (data.status === "failing") return t("health.replace_soon");
  if (health.afr === null) return t(health.band >= WARNING_BAND ? "health.nvme_warn" : "health.nvme_ok");
  return t("health.afr", { afr: fmtAfr(health.afr) });
}

// "like an average drive", "3.7× an average drive"; nothing where there is no rate to compare.
function riskVersus(data, health) {
  if (data.status === "failing" || health.afr === null) return "";
  return health.times < 1.5 ? t("health.like_average") : t("health.times_average", { times: fmtNumber(health.times, 1) });
}

// Seven segments from green to red, the drive's band lit: where it sits at a glance.
function riskScale(level) {
  const node = svg("svg", { class: "risk-scale", viewBox: `0 0 ${RISK_BANDS * 10} 4`, preserveAspectRatio: "none", "aria-hidden": "true" });
  for (let i = 0; i < RISK_BANDS; i += 1) {
    node.append(svg("rect", { x: i * 10 + 0.5, width: 9, height: 4, rx: 1, class: `seg-${i}${i === level ? "" : " off"}` }));
  }
  return node;
}

// The chance that a hard drive still works in 1, 3 and 5 years, each under its time.
function survivalFact(life) {
  const chances = life.survival.map(([years, chance]) =>
    el("div", { class: "fact" }, el("span", { class: "muted small", text: fmtUnit(years, "year") }), el("strong", { text: fmtChance(chance) })),
  );
  return el("div", { class: "fact wide" }, el("span", { class: "muted small", text: t("health.survival_label") }), el("div", { class: "survival" }, ...chances));
}

// The years of wear left of an SSD.
function lifeText(life) {
  const [low, high] = life.years;
  if (high === 0) return t("health.worn_out");
  if (low === high) return t("health.years_about", { years: fmtNumber(low, 1) });
  return t("health.years_range", { low: fmtNumber(low, 1), high: fmtNumber(high, 1) });
}

// Counters that should stay at 0, and the wear of an SSD, kept day by day (TREND_KEYS of smart.py).
const TREND_COUNTERS = ["reallocated_sectors", "reallocation_events", "pending_sectors", "offline_uncorrectable", "reported_uncorrectable", "crc_errors", "spin_retries", "media_errors"];
const TREND_WEAR = ["percentage_used", "available_spare"];

async function loadTrendOf(device, box) {
  box.dataset.loaded = "1";
  let series;
  try {
    series = (await api("GET", `/api/smart/history?device=${encodeURIComponent(device)}`)).series;
  } catch (error) {
    box.replaceChildren(el("p", { class: "error small", text: errorText(error) }));
    delete box.dataset.loaded;
    return;
  }
  const times = Object.values(series).flat().map(([ts]) => ts);
  if (!times.length) {
    box.replaceChildren(el("p", { class: "muted small", text: t("smart.trend_empty") }));
    return;
  }
  const start = Math.min(...times);
  const data = { start, end: Math.max(Math.max(...times), start + 86400), bucket: 86400 };
  const pick = (keys) => keys.filter((key) => series[key] && series[key].some(([, value]) => value > 0)).map((key) => ({ name: key, points: series[key] }));
  const counters = pick(TREND_COUNTERS);
  const wear = pick(TREND_WEAR);
  box.replaceChildren(el("p", { class: "muted small", text: t("smart.trend_since", { time: fmtTime(start), days: fmtUnit(new Set(times).size, "day") }) }));
  if (!counters.length) box.append(el("p", { class: "small ok", text: t("smart.trend_clean") }));
  for (const [list, unit] of [[counters, ""], [wear, "%"]]) {
    if (!list.length) continue;
    const chart = el("div", { class: "chart" });
    box.append(chart);
    drawChart(chart, data, list, { unit, labelOf: (key) => t(`smart.${key}`), kind: `smart:${device}:${unit}`, title: t("smart.trend") });
  }
}

// What the SMART data depends on: the readings, which the server counts, since that of one drive may begin and end between
// two answers of the status; the monitored drives, and whether they are there.
function smartBasis() {
  return `${state.status ? state.status.smart_readings : ""} ${pageBasis()}`;
}

async function readSmart() {
  const basis = (state.smartBasis = smartBasis());
  let data;
  try {
    data = await api("GET", "/api/smart");
  } catch (error) {
    state.smartBasis = null; // renderSmartState asks again at the next status
    throw error;
  }
  if (state.smartBasis === basis || !state.smartData) {
    state.smartData = data; // else a newer one was asked for
    renderHints();
  }
  return state.smartData;
}

async function loadSmart() {
  try {
    const [smart, archived] = await Promise.all([readSmart(), api("GET", "/api/drives/archived")]);
    clearAlert("smart");
    renderSmart(smart);
    renderArchived(archived);
  } catch (error) {
    state.smartBasis = null; // also when only the archived drives did not come
    // Without any answer, pollStatus says so.
    if (error.data !== undefined && state.tab === "smart") alertBanner(errorText(error), "smart");
  }
}

// ---------------------------------------------------------------------------
// Drives that are gone: archived (data kept, restorable) or deleted
// ---------------------------------------------------------------------------

// A drive that drives the fans (under any name) leaves fan control in the settings first.
function driveControlled(device) {
  return Boolean(state.settings && state.settings.drives.includes(device));
}

// A button for what cannot be undone: the first click arms it for a few seconds, the second one acts.
function confirmButton(text, confirmText, action) {
  let armed = null;
  const button = el("button", { type: "button", class: "secondary", text });
  const disarm = () => {
    clearTimeout(armed);
    armed = null;
    button.textContent = text;
    button.className = "secondary";
  };
  button.addEventListener("click", () => {
    if (armed === null) {
      button.textContent = confirmText;
      button.className = "danger";
      armed = setTimeout(disarm, 5000);
      return;
    }
    disarm();
    action(button);
  });
  return button;
}

// action is archive, restore or delete; the answer is the archived drives. It comes after the end of a save that is under
// way: until then the buttons of the drive are off, or a second tap would be told that there is no such drive.
async function changeDrive(action, device, button) {
  const buttons = [...button.parentElement.children];
  for (const one of buttons) one.disabled = true;
  try {
    await api("POST", `/api/drives/${action}`, { device });
    // The monitored drives changed: the settings form must not save the old list back.
    await loadSettings();
    renderSettings();
    if (action === "delete") await loadLabels();
    if (action === "delete") await loadBays();
    await loadSmart();
  } catch (error) {
    alertBanner(errorText(error));
  } finally {
    for (const one of buttons) one.disabled = false;
  }
}

function archivedRow(device, data) {
  const what = [shortModel(data.model), data.capacity_bytes ? fmtBytes(data.capacity_bytes) : "", present(data.power_on_hours) ? t("smart.years", { years: fmtNumber(data.power_on_hours / 8766, 1) }) : ""];
  const notes = [t("drive.archived_on", { time: fmtTime(data.archived) })];
  if (data.present) notes.push(t("drive.archived_back"));
  return el(
    "div",
    { class: "archived-drive" },
    el("div", {}, el("strong", { text: smartTitle(device, data), title: device }), el("p", { class: "muted small", text: what.filter(Boolean).join(" · ") }), el("p", { class: `small ${data.present ? "warning" : "muted"}`, text: notes.join(" · ") })),
    el(
      "div",
      { class: "actions" },
      el("button", { type: "button", class: "secondary", text: t("action.restore_drive"), onclick: (event) => changeDrive("restore", device, event.target) }),
      confirmButton(t("action.delete_drive"), t("action.delete_confirm"), (button) => changeDrive("delete", device, button)),
    ),
  );
}

function renderArchived(data) {
  const entries = Object.entries(data).sort((a, b) => b[1].archived - a[1].archived);
  const box = $("archived-drives");
  box.hidden = !entries.length;
  $("archived-count").textContent = t("drive.archived_title", { count: entries.length });
  $("archived-list").replaceChildren(...entries.map(([device, info]) => archivedRow(device, info)));
}

// The drives are read in the background (POST answers 202 at once): the
// status says while it lasts (smart_refreshing), and renderSmartState reads
// the new data when it is over.
async function refreshSmart() {
  $("smart-refresh").disabled = true;
  try {
    await api("POST", "/api/smart");
  } catch (error) {
    alertBanner(errorText(error));
    $("smart-refresh").disabled = false;
  }
}

// Whoever has the SMART data gets it again when it can be another now.
function renderSmartState() {
  $("smart-refresh").disabled = state.status.smart_refreshing;
  if (state.smartBasis !== "" && state.smartBasis !== smartBasis()) loadSmart();
}

// ---------------------------------------------------------------------------
// Bay map: where each drive sits in the case
// ---------------------------------------------------------------------------

// The drive of the host behind a stable name, and its temperature entry.
function bayDrive(id) {
  const drive = state.hardware.drives.find((d) => d.ids.includes(id) || `/dev/${d.name}` === id);
  // One that is too old says nothing of now: here there is no room for its time, as the overview has.
  const latest = state.status && state.status.latest;
  const temps = latest && !latest.stale ? latest.temps : {};
  const entry = drive ? Object.entries(temps).find(([name]) => name.split(" ")[0] === drive.name) : undefined;
  let temp = entry ? entry[1] : undefined;
  let fromSmart = false;
  // A drive that is only monitored is not in hddfancontrol's log, and one under a name that the page does not know (of
  // /dev/disk/by-path) cannot be found in it: their last SMART temperature, if any.
  if (!entry) {
    const smart = state.smartData ? [id, ...(drive ? drive.ids : [])].map((path) => state.smartData[path]).find(Boolean) : undefined;
    if (smart && smart.asleep) temp = null;
    else if (smart && typeof smart.temperature === "number") {
      temp = smart.temperature;
      fromSmart = true;
    }
  }
  return { drive, logName: entry ? entry[0] : drive ? drive.name : "", temp, fromSmart };
}

// How warm a drive is now (bayDrive), in words and with its colour: the same in the bays and in the cards. A SMART
// temperature says that it is one, since it can be hours old, and has no colour: the limits are those of the drives that
// drive the fans.
function tempNow({ drive, temp, fromSmart }) {
  if (temp === undefined) return { text: "", level: "" };
  if (temp === null) return { text: t("state.asleep"), level: "asleep" };
  if (fromSmart) return { text: `${fmtTemp(temp)} · SMART`, level: "" };
  return { text: fmtTemp(temp), level: tempLevel(temp, drive.name) };
}

// How busy a drive was between the last two hardware snapshots: idle, low, mid
// or high, by the share of time with I/O under way or by the bytes moved,
// whichever is higher (an NVMe drive moves a lot in little time).
const IO_MID_BYTES = 20e6;
const IO_HIGH_BYTES = 150e6;

function ioLevel(io) {
  if (!io) return "idle";
  const bytes = io.read + io.write;
  if (io.busy < 0.01 && bytes < 4096) return "idle";
  if (io.busy >= 0.6 || bytes >= IO_HIGH_BYTES) return "high";
  return io.busy >= 0.2 || bytes >= IO_MID_BYTES ? "mid" : "low";
}

function fmtRate(bytes) {
  return bytes < 1 ? ltr("0 B/s") : ltr(`${fmtBytes(bytes)}/s`);
}

// A hard drive seen from above with its cover off, on a 56 × 80 grid: case and
// screws, the platter with its tracks and the clamp of the spindle (they turn
// while the drive spins), and the actuator: bearing, tapered arm with the
// slider at its tip, voice coil over its magnet, flex cable, parking ramp.
function hddArt() {
  const node = svg("svg", { class: "drive-art hdd", viewBox: "0 0 56 80", "aria-hidden": "true", focusable: "false" });
  node.append(svg("rect", { class: "case", x: 1, y: 1, width: 54, height: 78, rx: 4 }));
  for (const [cx, cy] of [[4.5, 4.5], [51.5, 4.5], [4.5, 75.5], [51.5, 75.5]]) node.append(svg("circle", { class: "screw", cx, cy, r: 1.6 }));
  node.append(svg("circle", { class: "disc", cx: 28, cy: 30, r: 23 }));
  for (const r of [19, 15, 11]) node.append(svg("circle", { class: "track", cx: 28, cy: 30, r }));
  const platter = svg("g", { class: "platter" });
  platter.append(svg("path", { class: "sheen", d: "M28 9.5a20.5 20.5 0 0 1 17.8 10.3" }), svg("path", { class: "sheen", d: "M28 50.5a20.5 20.5 0 0 1-17.8-10.3" }), svg("circle", { class: "hub", cx: 28, cy: 30, r: 7 }), svg("circle", { class: "clamp", cx: 28, cy: 30, r: 4.8 }));
  for (let index = 0; index < 6; index += 1) {
    const angle = (index * Math.PI) / 3;
    platter.append(svg("circle", { class: "screw", cx: (28 + 3.3 * Math.cos(angle)).toFixed(2), cy: (30 + 3.3 * Math.sin(angle)).toFixed(2), r: 0.75 }));
  }
  platter.append(svg("circle", { class: "spindle", cx: 28, cy: 30, r: 1.4 }));
  node.append(platter);
  node.append(svg("path", { class: "ramp", d: "M8.2 47.2l4.6-1.6 0.9 6.4-4.9 2.2z" }));
  node.append(svg("path", { class: "magnet", d: "M43.5 68.5l11.1-9.2v15.2a3 3 0 0 1-3 3h-6.1z" }));
  node.append(svg("path", { class: "flex", d: "M42.5 65.5q-5 5-2 11.5" }));
  // The arm points from the bearing (46, 62) to the head (18, 38), mid-way over the platter. It turns about the
  // bearing, from -25° (parked) to 6° (style.css): no point of the coil is more than 8 from it, so that its
  // outline stays inside that of the case (x = 54.6) at every angle, and the magnet ends there too.
  const arm = svg("g", { class: "arm" });
  arm.append(
    svg("path", { class: "coil", d: "M50.2 61.7l3.6 1.8-5.1 6-2.4-3.3z" }),
    svg("path", { class: "coil-gap", d: "M50 63.5l1.7 0.9-2.5 2.9-1.1-1.6z" }),
    svg("path", { class: "arm-body", d: "M47.7 60l-29.1-22.7-1.2 1.4 26.9 25.3z" }),
    svg("path", { class: "arm-hole", d: "M34 50.5l-7.6-5.3 6.4 6.7z" }),
    svg("rect", { class: "slider", x: 16.4, y: 37, width: 3.2, height: 2, rx: 0.4, transform: "rotate(40.6 18 38)" }),
    svg("circle", { class: "bearing", cx: 46, cy: 62, r: 4 }),
    svg("circle", { class: "bearing-cap", cx: 46, cy: 62, r: 1.8 }),
  );
  node.append(arm, svg("circle", { class: "led", cx: 12, cy: 75.5, r: 1.8 }));
  return node;
}

// A chip: a black package with the dot of pin 1.
function chip(x, y, width, height, extra = "") {
  const group = svg("g", { class: `pkg ${extra}`.trim() });
  group.append(svg("rect", { x, y, width, height, rx: 0.8 }), svg("circle", { class: "pin1", cx: x + 1.8, cy: y + 1.8, r: 0.6 }));
  return group;
}

// Flash drives on the same 56 × 80 grid: an M.2 stick for NVMe, an open 2.5"
// case for SATA. Both have NAND packages, a DRAM cache and a controller at
// (28, 58), and electrons that run on the traces between them while the drive
// works. Everything moves through classes (style.css), never style attributes (CSP).
function flashArt(kind) {
  const node = svg("svg", { class: `drive-art flash ${kind}`, viewBox: "0 0 56 80", "aria-hidden": "true", focusable: "false" });
  const traces = svg("path", { class: "traces" });
  if (kind === "nvme") {
    node.append(svg("rect", { class: "pcb", x: 17, y: 2, width: 22, height: 76, rx: 1.5 }), svg("circle", { class: "cut", cx: 28, cy: 2, r: 2.6 }));
    traces.setAttribute("d", "M25 22v30M31 22v30M23.5 39v3M32.5 39v3");
    node.append(traces, chip(19.5, 8, 17, 14, "nand"), chip(19.5, 25, 17, 14, "nand"), chip(21, 42, 14, 7, "dram"), chip(21, 52, 14, 12, "controller"));
    for (let x = 18.6; x < 38; x += 1.7) {
      if (x > 31.5 && x < 34) continue; // the key of an M.2 M connector
      node.append(svg("rect", { class: "gold", x: x.toFixed(1), y: 70, width: 1.1, height: 7, rx: 0.3 }));
    }
    node.append(svg("circle", { class: "led", cx: 36.8, cy: 67, r: 1.3 }));
  } else {
    node.append(svg("rect", { class: "frame", x: 3, y: 1, width: 50, height: 78, rx: 3.5 }), svg("rect", { class: "pcb", x: 7, y: 5, width: 42, height: 62, rx: 1.5 }));
    for (const [cx, cy] of [[10, 8], [46, 8], [10, 64], [46, 64]]) node.append(svg("circle", { class: "screw", cx, cy, r: 1.3 }));
    traces.setAttribute("d", "M24 52L18 39M32 52l6-13M26 52V49M30 52V49M18 22v3M38 22v3");
    node.append(traces, chip(10.5, 8, 15, 14, "nand"), chip(30.5, 8, 15, 14, "nand"), chip(10.5, 25, 15, 14, "nand"), chip(30.5, 25, 15, 14, "nand"));
    node.append(chip(21, 42, 14, 7, "dram"), chip(21, 52, 14, 12, "controller"));
    node.append(svg("rect", { class: "port", x: 12, y: 70, width: 32, height: 7, rx: 1 }));
    for (let x = 14; x < 42; x += 2) node.append(svg("rect", { class: "gold", x, y: 72, width: 1, height: 3.5 }));
    node.append(svg("circle", { class: "led", cx: 44, cy: 59, r: 1.3 }));
  }
  for (let index = 1; index <= 3; index += 1) {
    const electron = svg("g", { class: `electron e${index}` });
    electron.append(svg("circle", { class: "glow", cx: 28, cy: 58, r: 2.8 }), svg("circle", { class: "core", cx: 28, cy: 58, r: 1.2 }));
    node.append(electron);
  }
  return node;
}

function driveArt(kind) {
  return kind === "hdd" ? hddArt() : flashArt(kind);
}

// The kind of drawing for a drive: hdd, nvme, ssd, or none when it is not found.
// A drive that does not say whether it rotates is drawn as a hard drive.
function driveKind(drive) {
  if (!drive) return "none";
  if (drive.rotational !== false) return "hdd";
  return drive.bus === "nvme" || drive.name.startsWith("nvme") ? "nvme" : "ssd";
}

function bayTile(index, id, kind) {
  const tile = el("div", { "data-key": `${index}:${id}`, "data-kind": kind });
  if (kind !== "none") tile.append(driveArt(kind));
  tile.append(
    el(
      "div",
      { class: "bay-text" },
      el("span", { class: "bay-number muted", text: String(index + 1) }),
      el("strong", { class: "bay-name", dir: "auto" }),
      el("small", { class: "muted bay-kernel", dir: "auto" }),
      el("span", { class: "bay-temp" }),
    ),
  );
  return tile;
}

// The bays as a grid; each holds the name and the temperature of its drive.
// Tiles are updated in place: building them again would restart the drawings.
function renderBays() {
  const bays = state.bays;
  const card = $("bay-card");
  const shown = bays && bays.rows * bays.cols > 0 && bays.slots.some(Boolean);
  card.hidden = !shown;
  if (!shown) return;
  const box = $("bay-map");
  box.className = `bays cols-${bays.cols}`;
  const old = new Map([...box.children].map((node) => [`${node.dataset.key}|${node.dataset.kind}`, node]));
  const tiles = bays.slots.map((id, index) => {
    if (!id) {
      return old.get(`${index}:|none`) || el("div", { class: "bay empty", "data-key": `${index}:`, "data-kind": "none", title: t("bays.empty", { number: index + 1 }) }, el("span", { class: "bay-number muted", text: String(index + 1) }), el("span", { class: "muted", text: "—" }));
    }
    const placed = bayDrive(id);
    const { drive, logName, temp } = placed;
    const now = tempNow(placed);
    const kind = driveKind(drive);
    const tile = old.get(`${index}:${id}|${kind}`) || bayTile(index, id, kind);
    const smart = state.smartData && state.smartData[id] ? state.smartData[id].status : "";
    const level = drive ? now.level : "gone";
    const io = drive ? state.io.get(drive.name) : undefined;
    const activity = ioLevel(io);
    const troubled = smart === "failing" || smart === "warning";
    const className = `bay${kind === "none" ? "" : " has-art"} ${level}${troubled ? ` smart-${smart}` : ""}`;
    if (tile.className !== className) tile.className = className;
    // What SMART says is a sign of its own: the edge of the tile tells of the temperature.
    const mark = tile.querySelector(".bay-mark");
    if (Boolean(mark) !== troubled) {
      if (mark) mark.remove();
      else tile.append(el("span", { class: "bay-mark", role: "img" }, icon("warning")));
    }
    if (troubled) {
      const says = `SMART: ${t(`smart.status.${smart}`)}`;
      tile.querySelector(".bay-mark").setAttribute("aria-label", says);
      tile.querySelector(".bay-mark").title = says;
    }
    tile.title = io ? `${id}\n${t("bays.io", { busy: Math.round(io.busy * 100), read: fmtRate(io.read), write: fmtRate(io.write) })}` : id;
    // One that is gone keeps the name that it was given: it is the one to pull.
    setText(tile.querySelector(".bay-name"), drive ? driveTitle(logName).name : driveLabelById(id) || shortPath(id));
    setText(tile.querySelector(".bay-kernel"), drive ? drive.name : "");
    setText(tile.querySelector(".bay-temp"), drive ? now.text || "—" : t("bays.missing"));
    const art = tile.querySelector(".drive-art");
    if (art) {
      // The platters turn while the drive is awake: it has a temperature, or it works.
      const spinning = kind === "hdd" && ((temp !== null && temp !== undefined) || activity !== "idle");
      const artClass = `drive-art ${kind === "hdd" ? "hdd" : `flash ${kind}`} io-${activity}${kind === "hdd" ? (spinning ? " spinning" : " parked") : ""}`;
      if (art.getAttribute("class") !== artClass) art.setAttribute("class", artClass);
    }
    return tile;
  });
  // Moving a node out of the page and back would restart its animations too.
  if (tiles.length !== box.children.length || tiles.some((tile, index) => box.children[index] !== tile)) box.replaceChildren(...tiles);
}

// The editor: rows and columns, and a list of drives per bay.
function renderBayEditor() {
  const bays = state.bays || { rows: 0, cols: 0, slots: [] };
  const rows = Math.max(0, Math.min(12, Number($("bay-rows").value) || 0));
  const cols = Math.max(0, Math.min(12, Number($("bay-cols").value) || 0));
  const kept = [...$("bay-editor").querySelectorAll("select")].map((select) => select.value);
  const before = kept.length ? kept : bays.slots;
  const box = $("bay-editor");
  box.className = `bays cols-${cols}`;
  const choices = state.hardware.drives.map((drive) => {
    // The stable name the settings use for the drive, else its first one.
    const chosen = state.settings ? drive.ids.find((id) => state.settings.drives.includes(id) || state.settings.monitor_drives.includes(id)) : undefined;
    return { id: chosen || drive.ids[0], ids: drive.ids, text: `${driveLabelById(drive.ids[0]) || shortModel(drive.model)} · ${drive.name}` };
  });
  // A drive of the saved map that is not on the host now keeps its bay, unless it is taken out of it.
  for (const id of bays.slots) {
    if (id && !choices.some((choice) => choice.ids.includes(id))) choices.push({ id, ids: [id], text: `${driveLabelById(id) || shortPath(id)} · ${t("bays.missing")}` });
  }
  const slots = [];
  for (let index = 0; index < rows * cols; index += 1) {
    const current = before[index] || "";
    const select = el("select", { "aria-label": t("bays.empty", { number: index + 1 }) }, el("option", { value: "", text: "—" }));
    for (const choice of choices) select.append(el("option", { value: choice.id, text: choice.text, selected: choice.ids.includes(current) }));
    const grip = el("button", { type: "button", class: "bay-grip secondary", title: t("bays.move"), "aria-label": t("bays.move_bay", { number: index + 1 }) }, icon("grip"));
    slots.push(el("div", { class: "bay" }, el("div", { class: "bay-head" }, el("span", { class: "bay-number muted", text: String(index + 1) }), grip), select));
  }
  bayMove.picked = null;
  box.replaceChildren(...slots);
}

// Bays move like blocks: drag one by its grip onto another and the two swap
// their drives. Pointer events, not HTML drag and drop, which touch screens
// lack. A grip pressed without dragging (or with the keyboard) picks its bay;
// the next grip pressed swaps with it, or drops the pick when it is the same.
const bayMove = { from: null, over: null, moved: false, picked: null };

// The bay of the editor under the pointer, if any.
function bayAt(event) {
  const node = document.elementFromPoint(event.clientX, event.clientY);
  return node ? node.closest("#bay-editor .bay") : null;
}

// Two bays exchange their drives.
function swapBays(a, b) {
  const first = a.querySelector("select");
  const second = b.querySelector("select");
  [first.value, second.value] = [second.value, first.value];
  for (const tile of [a, b]) {
    tile.classList.remove("swapped");
    // Read the layout so the animation starts again on a second swap.
    void tile.offsetWidth;
    tile.classList.add("swapped");
  }
}

// Only this bay (or none) has the class.
function markBay(tile, name) {
  for (const node of $("bay-editor").querySelectorAll(`.${name}`)) if (node !== tile) node.classList.remove(name);
  if (tile) tile.classList.add(name);
}

function bayPointerDown(event) {
  const grip = event.target.closest(".bay-grip");
  if (!grip || event.button !== 0) return;
  bayMove.from = grip.closest(".bay");
  bayMove.moved = false;
  grip.setPointerCapture(event.pointerId);
}

function bayPointerMove(event) {
  if (!bayMove.from) return;
  const over = bayAt(event);
  if (over !== bayMove.from) bayMove.moved = true;
  if (!bayMove.moved) return;
  bayMove.from.classList.add("dragging");
  bayMove.over = over && over !== bayMove.from ? over : null;
  markBay(bayMove.over, "drop-target");
}

function bayPointerUp() {
  if (!bayMove.from) return;
  if (bayMove.over) swapBays(bayMove.from, bayMove.over);
  bayMove.from.classList.remove("dragging");
  markBay(null, "drop-target");
  bayMove.from = null;
  bayMove.over = null;
}

function bayGripClick(event) {
  const grip = event.target.closest(".bay-grip");
  if (!grip) return;
  // A drag ends with a click on the grip it started from: it was not a pick.
  if (bayMove.moved) {
    bayMove.moved = false;
    return;
  }
  const tile = grip.closest(".bay");
  if (bayMove.picked && bayMove.picked !== tile) swapBays(bayMove.picked, tile);
  bayMove.picked = bayMove.picked ? null : tile;
  markBay(bayMove.picked, "picked");
}

async function saveBays() {
  const rows = Number($("bay-rows").value) || 0;
  const cols = Number($("bay-cols").value) || 0;
  const slots = [...$("bay-editor").querySelectorAll("select")].map((select) => select.value);
  const fields = bayFields();
  try {
    state.bays = await api("PUT", "/api/bays", { rows, cols, slots });
    state.baysDrawn = fields; // saved: what changes from now on is not
    $("bay-result").textContent = t("bays.saved");
    renderBays();
  } catch (error) {
    say($("bay-result"), errorText(error));
  }
}

// Everything that can be typed or chosen in the editor, as one text to compare.
function bayFields() {
  return JSON.stringify([...$("bay-edit").querySelectorAll("input, select")].map((field) => field.value));
}

// What the editor is drawn from: the map, and the drives with their names.
function bayBasis() {
  return JSON.stringify([state.bays, pageBasis()]);
}

// The editor as the map is now; what was changed in it and not saved stays.
function drawBayEditor() {
  const changed = state.baysDrawn !== null && state.baysDrawn !== bayFields();
  if (!changed) {
    $("bay-rows").value = state.bays.rows || "";
    $("bay-cols").value = state.bays.cols || "";
    $("bay-editor").replaceChildren();
  }
  if ($("bay-edit").open) renderBayEditor();
  if (!changed) state.baysDrawn = bayFields();
  state.baysBasis = bayBasis();
}

// An editor that has the map of before (a drive was deleted, or another page changed it) would save it. One in use is
// let alone until it is not: a choice or a bay that is being moved would be lost.
function followBayEditor() {
  const active = document.activeElement;
  const used = bayMove.from || bayMove.picked || (active && active.matches("#bay-edit input, #bay-editor *"));
  if (!used && state.baysBasis !== bayBasis()) drawBayEditor();
}

// Called at every status.
function followBays() {
  if (state.status.bays_revision !== state.baysRevision) loadBays();
  else if (state.bays) followBayEditor();
}

// The map that the server keeps. One that cannot be read now is not an empty one, which a save would put in its place:
// its editor is hidden until it is there, and followBays asks again.
async function loadBays() {
  const revision = (state.baysRevision = state.status ? state.status.bays_revision : null);
  try {
    const bays = await api("GET", "/api/bays");
    if (state.baysRevision !== revision) return; // a newer one was asked for
    state.bays = bays;
  } catch {
    state.baysRevision = null;
    return;
  }
  $("bay-edit").hidden = false;
  // The last SMART data the server keeps (nothing is read from the drives):
  // the bays show the temperature of drives that are only monitored, and SMART problems.
  if (state.bays.slots.some(Boolean) && !state.smartData) {
    try {
      await readSmart();
    } catch {
      // The bays show without it, until renderSmartState has it.
    }
  }
  renderBays();
  followBayEditor();
}

document.addEventListener("DOMContentLoaded", () => {
  for (const id of ["bay-rows", "bay-cols"]) $(id).addEventListener("input", renderBayEditor);
  $("bay-edit").addEventListener("toggle", () => $("bay-edit").open && drawBayEditor());
  $("bay-save").addEventListener("click", saveBays);
  const editor = $("bay-editor");
  editor.addEventListener("pointerdown", bayPointerDown);
  editor.addEventListener("pointermove", bayPointerMove);
  editor.addEventListener("pointerup", bayPointerUp);
  editor.addEventListener("pointercancel", bayPointerUp);
  editor.addEventListener("click", bayGripClick);
});
