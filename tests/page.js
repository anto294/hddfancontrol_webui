"use strict";

// As much of a browser as the page needs, for node: index.html or login.html as they are, with every script that they load,
// in windows whose time goes on only when it is told to, and that ask the real gateway for everything (tests/test_page.py).
//
// It reads commands from its input, one JSON document per line, and writes an answer for each: see COMMANDS.

const fs = require("fs");
const path = require("path");
const readline = require("readline");
const vm = require("vm");

const [STATIC, SERVER] = process.argv.slice(2);
const VOID = new Set(["META", "LINK", "INPUT", "IMG", "BR", "HR"]);

// --- the document ------------------------------------------------------------

class PageText {
  constructor(data) {
    this.data = String(data);
    this.parentElement = null;
  }
  get textContent() { return this.data; }
  set textContent(text) { this.data = String(text); }
  isEqualNode(node) { return node instanceof PageText && node.data === this.data; }
  cloneNode() { return new PageText(this.data); }
  remove() { if (this.parentElement) this.parentElement.childNodes.splice(this.parentElement.childNodes.indexOf(this), 1); this.parentElement = null; }
}

const dashed = (name) => name.replace(/[A-Z]/g, (letter) => `-${letter.toLowerCase()}`);

class PageElement {
  constructor(page, tag) {
    this.page = page;
    this.tagName = tag;
    this.attributes = new Map();
    this.childNodes = [];
    this.parentElement = null;
    this.listeners = {};
    this.scrollTop = this.scrollHeight = this.clientHeight = this.offsetWidth = this.offsetHeight = 0;
    this.clientWidth = 800;
    this.dataset = new Proxy({}, {
      get: (_, name) => this.attributes.get(`data-${dashed(String(name))}`),
      set: (_, name, value) => (this.attributes.set(`data-${dashed(name)}`, String(value)), true),
      has: (_, name) => this.attributes.has(`data-${dashed(name)}`),
      deleteProperty: (_, name) => (this.attributes.delete(`data-${dashed(name)}`), true),
    });
    this.classList = {
      add: (...names) => (this.className = [...new Set([...this.classes, ...names])].join(" ")),
      remove: (...names) => (this.className = this.classes.filter((one) => !names.includes(one)).join(" ")),
      contains: (name) => this.classes.includes(name),
      toggle: (name, on = !this.classes.includes(name)) => (on ? this.classList.add(name) : this.classList.remove(name)),
    };
  }

  // The tree.
  get children() { return this.childNodes.filter((node) => node instanceof PageElement); }
  get firstChild() { return this.childNodes[0] || null; }
  get lastChild() { return this.childNodes[this.childNodes.length - 1] || null; }
  get options() { return this.querySelectorAll("option"); }
  insertBefore(node, next) {
    const child = node instanceof PageElement || node instanceof PageText ? node : new PageText(node);
    child.remove();
    const index = next ? this.childNodes.indexOf(next) : this.childNodes.length;
    if (index < 0) throw new Error("insertBefore: not a child");
    this.childNodes.splice(index, 0, child);
    child.parentElement = this;
  }
  append(...nodes) { for (const node of nodes) this.insertBefore(node, null); }
  prepend(...nodes) { const first = this.firstChild; for (const node of nodes) this.insertBefore(node, first); }
  before(...nodes) { for (const node of nodes) this.parentElement.insertBefore(node, this); }
  replaceChildren(...nodes) { for (const node of [...this.childNodes]) node.remove(); this.append(...nodes); }
  replaceWith(...nodes) { this.before(...nodes); this.remove(); }
  remove() {
    if (!this.parentElement) return;
    if (this.contains(this.page.document.activeElement)) this.page.document.activeElement = this.page.document.body;
    this.parentElement.childNodes.splice(this.parentElement.childNodes.indexOf(this), 1);
    this.parentElement = null;
  }
  contains(node) { for (let one = node; one; one = one.parentElement) if (one === this) return true; return false; }
  get textContent() { return this.childNodes.map((node) => node.textContent).join(""); }
  set textContent(text) { this.replaceChildren(...(String(text) ? [new PageText(text)] : [])); }
  get innerText() { return this.textContent; }
  isEqualNode(node) {
    const same = (one, other) => one.length === other.length && one.every((part, index) => part.isEqualNode(other[index]));
    const attributes = (one) => JSON.stringify([...one.attributes].sort());
    return node instanceof PageElement && node.tagName === this.tagName && attributes(node) === attributes(this) && same(this.childNodes, node.childNodes);
  }

  cloneNode(deep) {
    const copy = this.page.make(this.tagName);
    for (const [name, value] of this.attributes) copy.setAttribute(name, value);
    if (deep) copy.append(...this.childNodes.map((node) => node.cloneNode(true)));
    return copy;
  }

  // Attributes, and the properties that show them.
  setAttribute(name, value) { this.attributes.set(name, String(value)); }
  getAttribute(name) { return this.attributes.has(name) ? this.attributes.get(name) : null; }
  removeAttribute(name) { this.attributes.delete(name); }
  toggleAttribute(name, on = !this.attributes.has(name)) { if (on) this.setAttribute(name, ""); else this.removeAttribute(name); }
  get classes() { return this.className.split(/\s+/).filter(Boolean); }
  get className() { return this.getAttribute("class") || ""; }
  set className(text) { this.setAttribute("class", text); }

  // What was typed, ticked or chosen, else what the page wrote.
  get defaultValue() { return this.getAttribute("value") ?? ""; }
  set defaultValue(text) { this.setAttribute("value", text); }
  get value() {
    if (this.tagName === "OPTION") return this.getAttribute("value") ?? this.textContent;
    if (this.tagName !== "SELECT") return this.typed ?? this.defaultValue;
    const options = this.options;
    if (this.chosen !== undefined && options.includes(this.chosen)) return this.chosen.value;
    return this.chosen === null ? "" : (options.filter((one) => one.selected).pop() || options[0] || { value: "" }).value;
  }
  set value(text) {
    if (this.tagName === "SELECT") this.chosen = this.options.find((one) => one.value === String(text)) || null;
    else if (this.type === "number" && String(text) !== "" && !Number.isFinite(Number(text))) this.typed = "";
    else this.typed = String(text);
  }
  get checked() { return this.ticked ?? this.attributes.has("checked"); }
  set checked(on) { this.ticked = Boolean(on); }
  get type() { return this.getAttribute("type") || (this.tagName === "BUTTON" ? "submit" : this.tagName === "INPUT" ? "text" : ""); }
  set type(text) { this.setAttribute("type", text); }
  reset() { for (const field of this.querySelectorAll("input, select")) field.typed = field.ticked = field.chosen = undefined; }

  // Events: they go up to the document, as those of the page do.
  addEventListener(type, listener) { (this.listeners[type] ||= []).push(listener); }
  dispatchEvent(event) {
    event.target ||= this;
    event.preventDefault ||= () => {};
    for (let node = this; node; node = event.bubbles === false ? null : node.parentElement) for (const listener of node.listeners[event.type] || []) listener.call(node, event);
    return true;
  }
  click() {
    if (this.disabled) return;
    const ticks = this.type === "checkbox" || this.type === "radio";
    if (ticks) this.checked = this.type === "radio" || !this.checked;
    this.dispatchEvent({ type: "click" });
    if (ticks) this.dispatchEvent({ type: "change" });
    const form = this.tagName === "BUTTON" && this.type === "submit" && this.closest("form");
    if (form) form.requestSubmit();
    if (this.tagName === "SUMMARY") this.parentElement.open = !this.parentElement.open;
  }
  requestSubmit() { this.dispatchEvent({ type: "submit" }); }
  focus() { this.page.document.activeElement = this; }
  blur() { this.page.document.activeElement = this.page.document.body; }
  showModal() { this.open = true; }
  close() { this.open = false; this.dispatchEvent({ type: "close" }); }
  select() {}
  scrollIntoView() {}
  setPointerCapture() {}
  getBoundingClientRect() { return { top: 100, left: 0, width: 800, height: 20 }; }

  // Selectors.
  matches(selectors) { return this.page.selector(selectors).some((parts) => fits(this, parts, parts.length - 1, this)); }
  closest(selectors) { for (let node = this; node; node = node.parentElement) if (node.matches(selectors)) return node; return null; }
  querySelectorAll(selectors) {
    const wanted = this.page.selector(selectors);
    const found = [];
    const walk = (node) => {
      for (const child of node.childNodes) {
        if (!(child instanceof PageElement)) continue;
        if (wanted.some((parts) => fits(child, parts, parts.length - 1, this))) found.push(child);
        walk(child);
      }
    };
    walk(this);
    return found;
  }
  querySelector(selectors) { return this.querySelectorAll(selectors)[0] || null; }
}

for (const name of ["hidden", "disabled", "selected"]) {
  Object.defineProperty(PageElement.prototype, name, { get() { return this.attributes.has(name); }, set(on) { this.toggleAttribute(name, Boolean(on)); } });
}
for (const name of ["id", "name", "title", "lang", "dir", "href", "download"]) {
  Object.defineProperty(PageElement.prototype, name, { get() { return this.getAttribute(name) || ""; }, set(text) { this.setAttribute(name, text); } });
}
Object.defineProperty(PageElement.prototype, "open", {
  get() { return this.attributes.has("open"); },
  set(on) {
    if (this.open === Boolean(on)) return;
    this.toggleAttribute("open", Boolean(on));
    if (this.tagName === "DETAILS") this.page.later(() => this.dispatchEvent({ type: "toggle", bubbles: false }), 0);
  },
});

// A form gives its fields by their names: form.interval_s.
const FORM = {
  get(form, name) {
    if (typeof name === "symbol" || name in form) return Reflect.get(form, name);
    return form.querySelector(`[name="${name}"]`) || undefined;
  },
};

// "#a .b > input[type=range]:not(.c), tr[data-x]" as a list of lists of {test, direct}: direct when it must be a child.
function parseSelector(text) {
  const lists = [];
  for (const one of text.split(/,(?![^([]*[)\]])/)) {
    const parts = [];
    let direct = false;
    for (const word of one.trim().match(/>|(?:\[[^\]]*\]|\([^)]*\)|[^\s>])+/g)) {
      if (word === ">") {
        direct = true;
        continue;
      }
      const tests = [];
      for (const [, tag, id, name, key, quoted, plain, pseudo, not] of word.matchAll(/^([\w*-]+)|#([\w-]+)|\.([\w-]+)|\[([\w-]+)(?:=(?:"([^"]*)"|([^\]"]*)))?\]|:([\w-]+)(?:\(([^)]*)\))?/g)) {
        if (tag) tests.push((node) => tag === "*" || node.tagName.toLowerCase() === tag.toLowerCase());
        else if (id) tests.push((node) => node.id === id);
        else if (name) tests.push((node) => node.classes.includes(name));
        else if (key) tests.push((node) => node.attributes.has(key) && ((quoted ?? plain) === undefined || node.getAttribute(key) === (quoted ?? plain)));
        else if (pseudo === "not") tests.push((node) => !node.matches(not));
        else if (pseudo === "checked") tests.push((node) => node.checked);
        else if (pseudo === "first-child") tests.push((node) => node.parentElement && node.parentElement.children[0] === node);
        else if (pseudo === "scope") tests.push((node, scope) => node === scope);
        else throw new Error(`a selector that is not known here: ${text}`);
      }
      if (!tests.length) throw new Error(`a selector that is not known here: ${text}`);
      parts.push({ test: (node, scope) => tests.every((test) => test(node, scope)), direct });
      direct = false;
    }
    lists.push(parts);
  }
  return lists;
}

function fits(node, parts, index, scope) {
  if (!parts[index].test(node, scope)) return false;
  if (index === 0) return true;
  for (let above = node.parentElement; above; above = above.parentElement) {
    if (fits(above, parts, index - 1, scope)) return true;
    if (parts[index].direct) return false;
  }
  return false;
}

// The tree of a page, which is ours and well formed: every tag that is not void is closed.
const ENTITIES = { amp: "&", lt: "<", gt: ">", quot: '"', nbsp: "\u00a0", hellip: "…", mdash: "—", times: "×", deg: "°", middot: "·" };
const plain = (text) => text.replace(/&(#?\w+);/g, (whole, name) => {
  if (name[0] === "#") return String.fromCodePoint(Number(name.slice(1)));
  if (!(name in ENTITIES)) throw new Error(`an entity that is not known here: ${whole}`);
  return ENTITIES[name];
});

// The tags and the texts of a document, one after the other; not its comments, nor its doctype.
function* pieces(html) {
  for (let at = 0, end; at < html.length; at = end) {
    if (html.startsWith("<!", at)) end = html.startsWith("<!--", at) ? html.indexOf("-->", at) + 3 : html.indexOf(">", at) + 1;
    else {
      end = html[at] === "<" ? html.indexOf(">", at) + 1 : html.indexOf("<", at);
      if (end < 0) end = html.length;
      yield html.slice(at, end);
    }
    if (end <= at) throw new Error(`no end of ${html.slice(at, at + 40)}`);
  }
}

function parse(page, html) {
  const root = page.make("#document");
  let at = root;
  for (const piece of pieces(html)) {
    const [, closing, tag, attributes, self] = piece[0] === "<" ? /^<(\/?)([\w-]+)([^<]*?)(\/?)>$/.exec(piece) : [];
    if (tag === undefined) {
      if (piece.trim()) at.append(new PageText(plain(piece)));
    } else if (closing) {
      if (at.tagName.toLowerCase() !== tag.toLowerCase()) throw new Error(`</${tag}> closes <${at.tagName}>`);
      at = at.parentElement;
    } else {
      const node = page.make(tag.toUpperCase());
      for (const [, name, value] of attributes.matchAll(/([\w:-]+)(?:="([^"]*)")?/g)) node.setAttribute(name, plain(value ?? ""));
      at.append(node);
      if (!VOID.has(node.tagName) && !self) at = node;
    }
  }
  if (at !== root) throw new Error(`<${at.tagName}> is not closed`);
  return root;
}

// --- a window ----------------------------------------------------------------

const SELECTORS = new Map();
// The cookies of the browser, which all of its windows share.
const cookies = new Map();

async function ask(url, options = {}) {
  const headers = { ...options.headers, cookie: [...cookies].map(([name, value]) => `${name}=${value}`).join("; ") };
  const response = await fetch(SERVER + url, { method: options.method, headers, body: options.body, redirect: "manual" });
  // The node of Debian 12 has no getSetCookie, and gives them all as one text. No date in them is followed by a =.
  const given = response.headers.getSetCookie?.() ?? (response.headers.get("set-cookie") || "").split(/, (?=[\w-]+=)/).filter(Boolean);
  for (const cookie of given) {
    const [, name, value] = /^([^=]+)=([^;]*)/.exec(cookie);
    if (value && !/max-age=0/i.test(cookie)) cookies.set(name, value);
    else cookies.delete(name);
  }
  const text = await response.text();
  return { ok: response.ok, status: response.status, headers: response.headers, json: async () => JSON.parse(text) };
}

class Page {
  constructor(storage, file) {
    this.now = 0;
    this.timers = [];
    this.asked = [];
    this.errors = [];
    this.waiting = 0;
    this.left = "";  // where the page went, away from here
    this.opened = "";  // what it opened beside itself
    this.saved = null;  // the file that it made
    this.down = false;  // whether nothing answers; "api": only the files of the page do
    const root = parse(this, fs.readFileSync(path.join(STATIC, file), "utf-8"));
    const html = root.children[0];
    this.document = Object.assign(root, {
      documentElement: html,
      body: html.children.find((node) => node.tagName === "BODY"),
      activeElement: null,
      hidden: false,
      createElement: (tag) => this.make(tag.toUpperCase()),
      createElementNS: (_, tag) => this.make(tag),
      createTextNode: (text) => new PageText(text),
      createRange: () => ({ selectNodeContents: () => {} }),
      getElementById: (id) => this.byId(id),
    });
    this.document.activeElement = this.document.body;
    this.ids = new Map(root.querySelectorAll("[id]").map((node) => [node.id, node]));
    const go = (where) => (this.left ||= where);
    const pathname = file === "index.html" ? "/" : `/${file.replace(".html", "")}`;
    const page = this;
    const window = {
      document: this.document,
      localStorage: { getItem: (key) => storage.get(key) ?? null, setItem: (key, value) => storage.set(key, String(value)), removeItem: (key) => storage.delete(key) },
      location: { protocol: "http:", host: "nas.lan:28462", hostname: "nas.lan", pathname, search: "", hash: "", get href() { return `http://nas.lan:28462${pathname}`; }, set href(where) { go(where); }, reload: () => go("reload") },
      navigator: { language: "en-GB" },
      setTimeout: (run, ms) => this.later(run, ms),
      setInterval: (run, ms) => this.later(run, ms, true),
      clearTimeout: (id) => this.forget(id),
      clearInterval: (id) => this.forget(id),
      fetch: (url, options) => this.fetch(url, options),
      console: { ...console, error: (error) => this.errors.push(String(error && error.stack ? error.stack : error)) },
      CSS: { escape: (text) => text },
      matchMedia: () => ({ matches: false, addEventListener: () => {} }),
      getComputedStyle: () => ({ getPropertyValue: () => "" }),
      getSelection: () => ({ removeAllRanges: () => {}, addRange: () => {} }),
      addEventListener: () => {},
      scrollBy: () => {},
      open: (where) => (page.opened = where),
      innerHeight: 900,
      Event: class { constructor(type) { this.type = type; } },
      CustomEvent: class { constructor(type, { detail }) { Object.assign(this, { type, detail }); } },
      AbortSignal: { timeout: () => undefined },
      URL: { createObjectURL: (blob) => ((page.saved = blob), "blob:"), revokeObjectURL: () => {} },
      URLSearchParams, Blob, Intl, Response, structuredClone,
    };
    window.window = window;
    this.context = vm.createContext(window);
    for (const script of root.querySelectorAll("script")) {
      const file = path.basename(script.getAttribute("src"));
      vm.runInContext(fs.readFileSync(path.join(STATIC, file), "utf-8"), this.context, { filename: file });
    }
  }

  make(tag) {
    const node = new PageElement(this, tag);
    return tag === "FORM" ? new Proxy(node, FORM) : node;
  }
  byId(id) {
    const known = this.ids.get(id);
    return known && this.document.contains(known) ? known : this.document.querySelector(`[id="${id}"]`);
  }
  selector(text) {
    if (!SELECTORS.has(text)) SELECTORS.set(text, parseSelector(text));
    return SELECTORS.get(text);
  }

  // every: again and again, as setInterval does.
  later(run, ms = 0, every = false) {
    const id = (this.ticket = (this.ticket || 0) + 1);
    this.timers.push({ id, run, at: this.now + ms, every: every ? ms : null });
    return id;
  }

  forget(id) { this.timers = this.timers.filter((timer) => timer.id !== id); }

  async fetch(url, options = {}) {
    this.asked.push(`${options.method || "GET"} ${url.split("?")[0]}`);
    this.waiting += 1;
    try {
      if (this.down === true || (this.down === "api" && url.startsWith("/api/"))) throw new TypeError("network down");
      return await ask(url, options);
    } finally {
      this.waiting -= 1;
    }
  }

  // Until every answer has come and been used.
  async settle() {
    for (let quiet = 0; quiet < 3; quiet = this.waiting ? 0 : quiet + 1) await new Promise((resolve) => setImmediate(resolve));
  }

  async advance(ms) {
    const end = this.now + ms;
    for (;;) {
      const next = this.timers.filter((timer) => timer.at <= end).sort((a, b) => a.at - b.at || a.id - b.id)[0];
      if (!next) break;
      this.now = Math.max(this.now, next.at);
      if (next.every === null) this.timers = this.timers.filter((timer) => timer !== next);
      else next.at = this.now + next.every;
      next.run();
      await this.settle();
    }
    this.now = end;
  }

  run(code) {
    return vm.runInContext(`(async () => { ${code} })()`, this.context, { filename: "test" });
  }

  // What somebody who looks at the page sees: the texts, the fields, the buttons, and the colours that say how bad it is.
  // Not the card of the processor, whose numbers are those of this moment.
  seen() {
    const out = [];
    const walk = (node) => {
      if (node instanceof PageText) {
        if (node.data.trim()) out.push(node.data.trim());
        return;
      }
      if (node.hidden || node.id === "host-card" || node.tagName === "OPTION") return;
      if (node.tagName === "svg") {  // of a drawing, what it says under the mouse
        for (const title of node.querySelectorAll("title")) out.push(`{${title.textContent}}`);
        return;
      }
      if (node.tagName === "DETAILS" && !node.open) {
        for (const child of node.children) if (child.tagName === "SUMMARY") walk(child);
        return;
      }
      if (["INPUT", "SELECT"].includes(node.tagName)) out.push(`[${node.name || node.id || node.getAttribute("aria-label")}: ${node.type === "checkbox" ? node.checked : node.value}${node.disabled ? ", off" : ""}]`);
      if (node.tagName === "BUTTON") out.push(node.disabled ? "[button, off]" : "[button]");
      for (const level of ["hot", "warm", "mild", "cool", "asleep", "gone", "error", "warning", "ok"]) if (node.classes.includes(level)) out.push(`<${level}>`);
      if (node.title) out.push(`{${node.title}}`);
      // A sentence with the code of a problem, which is a link, is one text.
      const code = (child) => child.tagName === "A" && child.classes.includes("code");
      const parts = [...node.childNodes];
      if (parts.some(code) && parts.every((child) => child instanceof PageText || code(child))) out.push(node.textContent.trim());
      else parts.forEach(walk);
    };
    const places = [...["errors", "banners", "mode"].map((id) => this.byId(id)).filter(Boolean), ...this.document.querySelectorAll(".tab")];
    (places.length ? places : [this.document.body]).forEach(walk);
    return out;
  }
}

// --- the commands ------------------------------------------------------------

const pages = new Map();
// What nobody waited for and failed: a browser writes it in its console, and goes on.
const failed = [];
process.on("unhandledRejection", (error) => failed.push(String(error && error.stack ? error.stack : error)));

const COMMANDS = {
  // A window on a tab, as if it had been open there the last time; or on another page, the one of the login.
  async open({ page, tab, file = "index.html", storage = {}, down = false }) {
    const one = new Page(new Map(Object.entries({ tab, setupSkipped: "1", lang: "en", ...storage })), file);
    one.down = down;
    pages.set(page, one);
    for (const listener of one.document.listeners.DOMContentLoaded || []) listener({});
    await one.advance(0);
    await one.settle();
    return one.left;
  },
  async close({ page }) { pages.delete(page); },
  // Time goes on, in this window or in all.
  async advance({ page, ms }) { for (const [name, one] of pages) if (page === undefined || name === page) await one.advance(ms); },
  async run({ page, code }) {
    const result = await pages.get(page).run(code);
    await pages.get(page).settle();
    return result === undefined ? null : result;
  },
  async seen({ page }) { return pages.get(page).seen(); },
  // What was asked for since the last time, and what went wrong in the scripts.
  async asked({ page }) { return pages.get(page).asked.splice(0); },
  async errors({ page }) { return [...pages.get(page).errors, ...failed]; },
  async left({ page }) { return pages.get(page).left; },
  async opened({ page }) { return pages.get(page).opened; },
  async saved({ page }) { return pages.get(page).saved.text(); },
  async down({ page, on }) { pages.get(page).down = on; },
  // Log in, as the login page does.
  async login({ username, password }) {
    const headers = { "Content-Type": "application/json", "X-Requested-With": "fetch" };
    return (await ask("/api/login", { method: "POST", headers, body: JSON.stringify({ username, password }) })).status;
  },
};

(async () => {
  for await (const line of readline.createInterface({ input: process.stdin })) {
    const { command, ...rest } = JSON.parse(line);
    let answer;
    try {
      answer = { result: (await COMMANDS[command](rest)) ?? null };
    } catch (error) {
      answer = { error: String(error && error.stack ? error.stack : error) };
    }
    process.stdout.write(`${JSON.stringify(answer)}\n`);
  }
})();
