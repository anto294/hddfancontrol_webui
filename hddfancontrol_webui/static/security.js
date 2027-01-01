"use strict";

// The Security tab (username and password, two-factor login, access token) and the Logs tab.
// Loaded after app.js, whose helpers and state it uses; see app.js for the rules.

// ---------------------------------------------------------------------------
// Security
// ---------------------------------------------------------------------------

async function loadAuth() {
  try {
    const auth = await api("GET", "/api/auth");
    const form = $("auth-form");
    $("security-state").textContent = t(`security.state_${auth.source}`, { username: auth.username });
    form.hidden = auth.source === "environment";
    $("current-field").hidden = !auth.enabled;
    form.username.defaultValue = form.username.value = auth.username || "admin";
    // The fields of a code are there only when the login asks for one.
    for (const node of document.querySelectorAll("#tab-security .with-code")) node.hidden = !auth.two_factor.enabled;
    drawTwoFactor(auth.two_factor);
    drawToken(auth.token);
  } catch (error) {
    if (error.data !== undefined) alertBanner(errorText(error)); // without any answer, pollStatus says so
  }
}

// Another page may have turned the two-factor login off, made new recovery codes, or a token. Not while something here
// would be lost: what is typed, or what is shown only once.
function followAuth() {
  const shown = ["two-factor-confirm", "recovery", "token-new"].some((id) => !$(id).hidden);
  const typed = [...$("tab-security").querySelectorAll("input")].some((field) => field === document.activeElement || field.value !== field.defaultValue);
  if (!shown && !typed) return loadAuth();
}

async function saveCredentials(event) {
  event.preventDefault();
  const form = $("auth-form");
  const result = $("auth-result");
  result.className = "small error";
  if (form.password.value !== form.confirm.value) {
    say(result, t("error.password_mismatch"));
    return;
  }
  try {
    const change = { username: form.username.value, password: form.password.value, current: form.current.value, code: form.otp.value };
    await api("PUT", "/api/auth", change);
    form.reset();
    result.textContent = t("security.saved");
    result.className = "small ok";
  } catch (error) {
    say(result, errorText(error));
  }
  loadAuth();
  pollStatus();
}

// The two-factor login ------------------------------------------------------

// A day, without the time.
function fmtDay(seconds) {
  return new Date(seconds * 1000).toLocaleDateString(I18N.locale, { day: "numeric", month: "long", year: "numeric" });
}

function drawTwoFactor(second) {
  const card = $("two-factor");
  card.dataset.on = second.enabled ? "yes" : "";
  const state = second.since ? "two_factor.state_on" : second.enabled ? "two_factor.state_broken" : "two_factor.state_off";
  say($("two-factor-state"), t(state, { date: second.since ? fmtDay(second.since) : "", count: second.recovery }));
  $("two-factor-do").textContent = t(second.enabled ? "two_factor.renew" : "two_factor.turn_on");
  $("two-factor-form").hidden = !$("recovery").hidden; // while there are codes to be saved
  $("two-factor-confirm").hidden = true;
  $("two-factor-confirm").reset();
  $("two-factor-qr").replaceChildren();
  $("two-factor-link").removeAttribute("href");
  $("two-factor-secret").textContent = "";
  $("two-factor-warning").hidden = true;
  $("two-factor-result").textContent = "";
}

// Dark on white in every theme, with the edge of 4 modules that a reader needs.
function qrCode(rows) {
  const size = rows.length + 8;
  const runs = rows.flatMap((row, y) => [...row.matchAll(/1+/g)].map((run) => `M${run.index + 4} ${y + 4}h${run[0].length}v1h-${run[0].length}z`));
  const node = svg("svg", { viewBox: `0 0 ${size} ${size}`, role: "img", "aria-label": t("two_factor.qr"), "shape-rendering": "crispEdges" });
  node.append(svg("rect", { width: size, height: size, fill: "#ffffff" }), svg("path", { d: runs.join(""), fill: "#000000" }));
  return node;
}

// What could make the codes useless, or the secret known to others.
function twoFactorWarning(serverTime) {
  const off = Math.round(Math.abs(serverTime - Date.now() / 1000));
  if (off > 20) return t("two_factor.clock", { seconds: off });
  const loopback = ["localhost", "127.0.0.1", "[::1]"].includes(location.hostname);
  return location.protocol === "http:" && !loopback ? t("two_factor.plain_http") : "";
}

// Runs one change of the login; its error goes under the form that asked for it.
async function changeLogin(result, change) {
  result.textContent = "";
  result.className = "small ok";
  try {
    await change();
  } catch (error) {
    say(result, errorText(error));
    result.className = "small error";
  }
}

// The button of the form: to turn it on, or for new recovery codes when it is on.
async function changeTwoFactor(event) {
  event.preventDefault();
  const form = $("two-factor-form");
  await changeLogin($("two-factor-result"), async () => {
    const body = { current: form.current.value, code: form.otp.value };
    if ($("two-factor").dataset.on) {
      const { recovery } = await api("POST", "/api/auth/recovery", body);
      await loadAuth();
      showRecoveryCodes(recovery);
    } else {
      const begun = await api("POST", "/api/auth/two-factor", body);
      const warning = twoFactorWarning(begun.time);
      $("two-factor-warning").textContent = warning;
      $("two-factor-warning").hidden = !warning;
      $("two-factor-qr").replaceChildren(qrCode(begun.qr));
      $("two-factor-link").href = begun.address; // for an app on this device, which cannot scan its own screen
      $("two-factor-secret").textContent = begun.secret.replace(/(.{4})(?=.)/g, "$1 ");
      form.hidden = true;
      $("two-factor-confirm").hidden = false;
      $("two-factor-confirm").scrollIntoView({ block: "nearest" });
      // Not on a phone, whose keyboard would cover the code to be scanned.
      if (matchMedia("(pointer: fine)").matches) $("two-factor-confirm").otp.focus({ preventScroll: true });
    }
    form.reset();
  });
}

// Without the spaces, which are there to be read: not every app takes them.
function copySecret() {
  const node = $("two-factor-secret");
  $("two-factor-result").className = "small ok"; // red after a wrong code
  return copyText(node, $("two-factor-result"), node.textContent.replaceAll(" ", ""));
}

async function confirmTwoFactor(event) {
  event.preventDefault();
  const form = $("two-factor-confirm");
  await changeLogin($("two-factor-result"), async () => {
    const { recovery } = await api("PUT", "/api/auth/two-factor", { code: form.otp.value });
    await loadAuth();
    showRecoveryCodes(recovery);
    $("two-factor-result").textContent = t("two_factor.on_now");
  });
}

async function turnTwoFactorOff() {
  const form = $("two-factor-form");
  await changeLogin($("two-factor-result"), async () => {
    await api("POST", "/api/auth/two-factor/off", { current: form.current.value, code: form.otp.value });
    form.reset();
    forgetRecoveryCodes();
    await loadAuth();
    $("two-factor-result").textContent = t("two_factor.off_now");
  });
}

function showRecoveryCodes(codes) {
  $("recovery-codes").replaceChildren(...codes.map((code) => el("li", {}, el("code", { text: code, dir: "ltr" }))));
  $("recovery").hidden = false;
  $("two-factor-form").hidden = true;
  $("recovery").scrollIntoView({ block: "nearest" });
}

function saveRecoveryCodes() {
  const codes = [...$("recovery-codes").children].map((node) => node.textContent);
  const text = [`hddfancontrol, ${location.host}`, t("two_factor.recovery"), "", ...codes, ""].join("\n");
  saveFile(new Blob([text], { type: "text/plain" }), "hddfancontrol-recovery-codes.txt");
}

function forgetRecoveryCodes() {
  $("recovery-codes").replaceChildren();
  $("recovery").hidden = true;
  $("two-factor-form").hidden = false;
  $("two-factor-result").textContent = "";
}

// The access token of the programs --------------------------------------------

function drawToken(created) {
  $("token-state").textContent = created ? t("token.made", { date: fmtDay(created) }) : t("token.none");
  $("token-make").textContent = t(created ? "token.replace" : "token.make");
  $("token-delete").hidden = !created;
  if (!created) {
    $("token-new").hidden = true;
    $("token-value").textContent = "";
  }
}

async function makeToken(event) {
  event.preventDefault();
  const form = $("token-form");
  await changeLogin($("token-result"), async () => {
    const { token } = await api("POST", "/api/auth/token", { current: form.current.value, code: form.otp.value });
    form.reset();
    await loadAuth();
    $("token-value").textContent = token;
    $("token-new").hidden = false;
  });
}

async function deleteToken() {
  await changeLogin($("token-result"), async () => {
    await api("DELETE", "/api/auth/token");
    await loadAuth();
    $("token-result").textContent = t("token.deleted");
  });
}

async function logout() {
  try {
    await api("POST", "/api/logout");
  } finally {
    location.href = "/login";
  }
}

// ---------------------------------------------------------------------------
// Logs
// ---------------------------------------------------------------------------

function formatLog(line) {
  const time = new Date(line.time).toLocaleTimeString(I18N.locale);
  return `${time} [${line.source}] ${line.text}\n`;
}

// Whether the choice above the log asks for a line: all of them, those of a source, or those about a problem, with a code.
function inLog(line) {
  const source = $("log-source").value;
  return !source || (source === "problems" ? /HFC-\d{3}/.test(line.text) : line.source === source);
}

function renderLogs() {
  $("log").textContent = state.logLines.filter(inLog).map(formatLog).join("");
  $("log").scrollTop = $("log").scrollHeight;
}

// One request at a time: opening the tab during a poll waits for that one,
// so no line is added twice.
function pollLogs() {
  if (!state.logsPolling) state.logsPolling = readLogs().finally(() => (state.logsPolling = null));
  return state.logsPolling;
}

async function readLogs() {
  let data;
  try {
    data = await api("GET", `/api/logs?after=${state.logSeq}`, undefined, POLL_LIMIT_MS);
  } catch {
    return; // the next poll tries again
  }
  if (!data.lines.length) return;
  state.logSeq = data.last;
  state.logLines.push(...data.lines);
  const trimmed = state.logLines.length > LOG_MAX_LINES;
  if (trimmed) state.logLines.splice(0, state.logLines.length - LOG_MAX_LINES);
  if (state.tab !== "logs") return;
  // Appending only would let the page keep every line ever shown.
  if (trimmed) {
    renderLogs();
    return;
  }
  const log = $("log");
  const atBottom = log.scrollHeight - log.scrollTop - log.clientHeight < 40;
  log.append(data.lines.filter(inLog).map(formatLog).join(""));
  if (atBottom) log.scrollTop = log.scrollHeight;
}
