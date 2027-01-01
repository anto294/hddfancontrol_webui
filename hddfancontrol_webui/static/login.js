"use strict";

// The login page. While no credentials exist it is the first setup instead: the code written in the log of the
// container, then a username and a password. With the two-factor login it asks for a code of the app too, or for a
// recovery code; and a login that nobody can pass any more is reset with a code of the log, like the setup.
const FIELD = (name) => document.getElementById(name);

async function send(method, url, body) {
  const options = { method, headers: { "X-Requested-With": "fetch" } };
  if (body) {
    options.headers["Content-Type"] = "application/json";
    options.body = JSON.stringify(body);
  }
  const response = await fetch(url, options);
  const data = await response.json().catch(() => ({}));
  if (response.ok) return data;
  // How far the clock of the NAS is from the one of this device: the codes of the app depend on it.
  const off = Math.round(Math.abs(Date.parse(response.headers.get("Date")) - Date.now()) / 1000);
  // Without a word of ours it is the answer of something in between, as of a reverse proxy while the web UI starts again.
  return { ...data, error: data.error || "network", off };
}

// Whether the setup is needed, and what the login asks for.
async function loginState() {
  try {
    return await send("GET", "/api/auth");
  } catch {
    return {};
  }
}

// A text that depends on what the page asks for.
function write(id, key) {
  FIELD(id).textContent = t(key);
}

// The setup and the reset: a code of the log, and new credentials where they are not those of the environment.
function askForCredentials(form, setup, withCredentials = true) {
  const kind = setup ? "setup" : "reset";
  write("intro-title", `${kind}.title`);
  write("intro-text", withCredentials ? `${kind}.text` : "reset.text_environment");
  write("setup-code-label", `${kind}.code`);
  write("setup-code-help", `${kind}.code_help`);
  write("login-button", setup ? "setup.create" : withCredentials ? "reset.create" : "reset.only_code");
  FIELD("intro").hidden = false;
  FIELD("setup-code-field").hidden = false;
  FIELD("setup-confirm-field").hidden = FIELD("username-field").hidden = FIELD("password-field").hidden = !withCredentials;
  FIELD("otp-field").hidden = true;
  form.username.required = form.password.required = form.confirm.required = withCredentials;
  form.code.required = true;
  form.password.autocomplete = "new-password";
  form.password.value = form.confirm.value = "";
  if (setup) form.username.value = "admin";
  form.code.focus();
}

// The code of the app, or one of the recovery codes: the phone shows a keyboard of digits for the first.
function askForCode(form, recovery) {
  write("otp-label", recovery ? "login.recovery" : "login.code");
  write("otp-help", recovery ? "login.recovery_help" : "login.code_help");
  write("otp-other", recovery ? "login.use_app" : "login.use_recovery");
  form.otp.inputMode = recovery ? "text" : "numeric";
  form.otp.autocomplete = recovery ? "off" : "one-time-code";
  form.otp.value = "";
  form.otp.dataset.recovery = recovery ? "yes" : "";
  FIELD("otp-field").hidden = false;
}

// Over plain HTTP the password and the session cookie cross the network in clear text.
// The link to HTTPS is built from the browser's own address, never from a header.
function warnPlainHttp() {
  const loopback = ["localhost", "127.0.0.1", "[::1]"].includes(location.hostname);
  if (location.protocol !== "http:" || loopback) return;
  const link = FIELD("plain-http-link");
  link.href = `https://${location.host}${location.pathname}${location.search}`;
  FIELD("plain-http").hidden = false;
}

document.addEventListener("DOMContentLoaded", async () => {
  const form = FIELD("login");
  const error = FIELD("login-error");
  const button = FIELD("login-button");
  const forgot = FIELD("forgot");
  let mode = "login"; // or setup, reset, and reset_only_code with the credentials of the environment
  let state = {};

  async function answer(method, url, body) {
    error.textContent = "";
    error.className = "error";
    button.disabled = forgot.disabled = true;
    try {
      const data = await send(method, url, body);
      if (!data.error) return data;
      // It was turned on after this page was loaded.
      if (data.error === "code_required" && FIELD("otp-field").hidden) askForCode(form, false);
      const clock = data.error === "wrong_code_or_credentials" && data.off > 20 ? ` ${t("two_factor.clock", { seconds: data.off })}` : "";
      say(error, t(`error.${data.error}`) + clock);
    } catch {
      say(error, t("error.network"));
    } finally {
      button.disabled = forgot.disabled = false;
    }
    return null;
  }

  // Before anything that waits for the network: a form without this listener is sent by the browser itself.
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    const credentials = { username: form.username.value, password: form.password.value };
    if ((mode === "setup" || mode === "reset") && form.password.value !== form.confirm.value) {
      say(error, t("error.password_mismatch"));
      return;
    }
    if (mode === "login") {
      const code = FIELD("otp-field").hidden ? {} : { code: form.otp.value };
      if (await answer("POST", "/api/login", { ...credentials, ...code })) location.href = "/";
      else form.otp.value = "";
    } else if (mode === "setup") {
      if (await answer("POST", "/api/setup", { code: form.code.value, ...credentials })) location.href = "/";
    } else if (mode === "reset") {
      if (await answer("PUT", "/api/reset", { code: form.code.value, ...credentials })) location.href = "/";
    } else if (await answer("PUT", "/api/reset", { code: form.code.value })) {
      location.reload();
    }
  });
  FIELD("otp-other").addEventListener("click", () => {
    error.textContent = "";
    askForCode(form, !form.otp.dataset.recovery);
    form.otp.focus();
  });
  forgot.addEventListener("click", async () => {
    if (mode !== "login") {
      location.reload();
      return;
    }
    if (!(await answer("POST", "/api/reset"))) return;
    const own = state.source !== "environment";
    mode = own ? "reset" : "reset_only_code";
    askForCredentials(form, false, own);
    write("forgot", "reset.back");
  });
  try {
    await loadI18n();
    warnPlainHttp();
    state = await loginState();
    if (state.enabled === false) {
      mode = "setup";
      askForCredentials(form, true);
    } else {
      forgot.hidden = false;
      if (state.two_factor && state.two_factor.enabled) askForCode(form, false);
    }
  } finally {
    button.disabled = false;
  }
});
