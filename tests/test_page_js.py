"""Tests of the page's scripts that need no browser, run with node (skipped without it)."""

from __future__ import annotations

import json
import math
import re
import shutil
import subprocess
from dataclasses import asdict
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

import pytest
from conftest import page_texts

from hddfancontrol_webui import const, settings
from hddfancontrol_webui.alerts import DECIMAL_COMMA
from hddfancontrol_webui.gateway import CORE_TIMEOUT_S
from hddfancontrol_webui.qr import matrix
from hddfancontrol_webui.settings import NOTIFY_LANGUAGES, Settings, SettingsError, from_dict

STATIC = Path(__file__).parent.parent / "hddfancontrol_webui" / "static"
NODE = shutil.which("node")


def function_source(script: str, name: str) -> str:
    """The source of a top-level function of a static script, up to its closing brace at the start of a line."""
    text = (STATIC / script).read_text(encoding="utf-8")
    match = re.search(rf"^(?:async )?function {name}\(.*?^\}}$", text, re.MULTILINE | re.DOTALL)
    assert match is not None, name
    return match.group(0)


def language_source(lang: str) -> str:
    """The functions of the page that make a text, for node, with the texts and the locale of a language."""
    locales = re.search(r"^const LOCALES = .*$", (STATIC / "i18n.js").read_text(encoding="utf-8"), re.MULTILINE)
    assert locales is not None
    texts = (STATIC / "i18n" / f"{lang}.json").read_text(encoding="utf-8")
    codes = (STATIC / "codes.json").read_text(encoding="utf-8")
    rtl = "true" if lang == "ar" else "false"
    language = f'const I18N = {{ strings: {texts}, codes: {codes}, locale: LOCALES["{lang}"] || "{lang}", rtl: {rtl} }};'
    page = re.search(r"^const CODES_PAGE = .*$", (STATIC / "i18n.js").read_text(encoding="utf-8"), re.MULTILINE)
    assert page is not None
    functions = (function_source("i18n.js", name) for name in ("isolated", "coded", "t", "linked", "say"))
    return "\n".join([locales.group(0), language, page.group(0), *functions, ""])


def run_node(program: str) -> Any:
    """What a program for node writes, read as JSON. It goes to its input: with whole scripts it is too long for a command."""
    result = subprocess.run(
        [NODE or "node", "-"], input=program, capture_output=True, text=True, timeout=30, check=True
    )  # noqa: S603  # node and our own script
    return json.loads(result.stdout)


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_english_dates_have_the_order_of_the_browser() -> None:
    """Whoever reads the page in English in Europe, by choice or because it has not their language, took 1/2 for the first of February."""
    browsers = ("en-US", "en-GB", "en-AU", "en", "nl-NL", "pl", "es-US", "en-US@posix", "", "enm")
    program = function_source("i18n.js", "englishLocale") + f"""
let navigator;
process.stdout.write(JSON.stringify({json.dumps(browsers)}.map((language) => {{
  navigator = {{ language }};
  return new Date(2027, 0, 2).toLocaleDateString(englishLocale());
}})));
"""
    month, day = "1/2/2027", "02/01/2027"
    assert run_node(program) == [month, day, day, month, day, day, month, month, month, day]


def written_source() -> str:
    """What putNodes and setText of app.js remember, for a program that takes them alone."""
    found = re.search(r"^const pageWrote = .*$", (STATIC / "app.js").read_text(encoding="utf-8"), re.MULTILINE)
    assert found is not None
    return found.group(0) + "\n"


# As much of a browser as the lists of the page need: nodes that hold others, with texts and attributes, and simple selectors.
DOM = r"""
class PageNode {
  constructor(tag = "div") { Object.assign(this, { tagName: tag.toUpperCase(), className: "", childNodes: [], dataset: {}, attributes: {}, listeners: {}, written: 0 }); }
  get children() { return this.childNodes.filter((node) => node instanceof PageNode); }
  get lastChild() { return this.childNodes[this.childNodes.length - 1]; }
  get textContent() { return this.childNodes.map((node) => (node instanceof PageNode ? node.textContent : node)).join(""); }
  set textContent(text) { this.childNodes = [String(text)]; this.written += 1; }
  append(...nodes) { for (const node of nodes) this.insertBefore(node, null); }
  replaceChildren(...nodes) { for (const node of this.children) node.remove(); this.childNodes = []; this.append(...nodes); }
  insertBefore(node, next) {
    if (node instanceof PageNode) { node.remove(); node.parentElement = this; }
    this.childNodes.splice(next ? this.childNodes.indexOf(next) : this.childNodes.length, 0, node);
  }
  replaceWith(node) { this.parentElement.insertBefore(node, this); this.remove(); }
  remove() {
    if (this.parentElement) this.parentElement.childNodes = this.parentElement.childNodes.filter((node) => node !== this);
    this.parentElement = null;
  }
  contains(node) { return node === this || this.children.some((child) => child.contains(node)); }
  get said() { return [this.tagName, this.className, this.attributes, this.dataset, this.childNodes.map((node) => node.said ?? node)]; }
  isEqualNode(node) { return JSON.stringify(this.said) === JSON.stringify(node.said); }
  cloneNode() {
    const copy = Object.assign(new PageNode(this.tagName), { className: this.className, dataset: { ...this.dataset }, attributes: { ...this.attributes } });
    copy.childNodes = this.childNodes.map((node) => (node instanceof PageNode ? node.cloneNode() : node));
    return copy;
  }
  static key(name) { return name.slice(5).replace(/-./g, (part) => part[1].toUpperCase()); }
  setAttribute(name, value) {
    if (name.startsWith("data-")) this.dataset[PageNode.key(name)] = value;
    else this.attributes[name] = value;
    if (name === "class") this.className = value;
  }
  getAttribute(name) { return (name.startsWith("data-") ? this.dataset[PageNode.key(name)] : this.attributes[name]) ?? null; }
  toggleAttribute(name, on) { if (on) this.setAttribute(name, ""); else delete this.attributes[name]; }
  addEventListener(type, listener) { this.listeners[type] = listener; }
  scrollIntoView() {}
  // What was typed or chosen, else what the page wrote.
  get defaultValue() { return this.attributes.value ?? ""; }
  set defaultValue(text) { this.attributes.value = String(text); }
  get value() {
    if (this.tagName !== "SELECT") return this.typed ?? this.defaultValue;
    const options = this.querySelectorAll("option");
    return (options.find((one) => one.value === this.typed) || options.find((one) => one.selected) || options[0]).value;
  }
  set value(text) { this.typed = String(text); }
  // "input[type=range], .fact, [data-device]": a tag, classes and attributes, never one inside another.
  matches(selectors) {
    const has = ([, tag, name, key, value]) => {
      if (tag) return this.tagName === tag.toUpperCase();
      if (name) return this.className.split(" ").includes(name);
      return value === undefined ? this.getAttribute(key) !== null : this.getAttribute(key) === value;
    };
    return selectors.split(",").some((one) => [...one.trim().matchAll(/^([\w-]+)|\.([\w-]+)|\[([\w-]+)(?:="?([^"\]]*)"?)?\]/g)].every(has));
  }
  querySelectorAll(selectors) { return this.children.flatMap((node) => [...(node.matches(selectors) ? [node] : []), ...node.querySelectorAll(selectors)]); }
  querySelector(selectors) { return this.querySelectorAll(selectors)[0] || null; }
}
for (const name of ["hidden", "disabled", "open", "selected"]) {
  Object.defineProperty(PageNode.prototype, name, { get() { return name in this.attributes; }, set(on) { this.toggleAttribute(name, on); } });
}
const byId = {};
const document = {
  activeElement: null,
  documentElement: { dir: "" },
  getElementById: (id) => (byId[id] ||= new PageNode()),
  addEventListener: () => {},
  createElement: (tag) => new PageNode(tag),
  createElementNS: (_, tag) => new PageNode(tag),
  querySelector: () => new PageNode(),
  querySelectorAll: () => [],
};
const localStorage = { setItem: () => {} };
globalThis.CSS = { escape: (text) => text };
"""


def page_source() -> str:
    """Every script that the page loads, in its order, for node; i18n.js aside, whose place language_source takes."""
    names = re.findall(r'<script src="/static/([\w.]+)"', (STATIC / "index.html").read_text(encoding="utf-8"))
    assert {"i18n.js", "app.js", "drives.js"} <= set(names)
    return (
        language_source("en")
        + DOM
        + "".join((STATIC / name).read_text(encoding="utf-8") for name in names if name != "i18n.js")
    )


# The blocks of the style sheet with the colours of each theme.
THEMES = {"light": ":root", "dark": ':root[data-theme="dark"]'}

# How red, green and blue are seen by who has every cone, by who lacks those for red and by who lacks those for green
# (Machado, Oliveira and Fernandes, "A Physiologically-based Model for Simulation of Color Vision Deficiency", 2009).
SIGHTS = {
    "every cone": ((1.0, 0.0, 0.0), (0.0, 1.0, 0.0), (0.0, 0.0, 1.0)),
    "none for red": ((0.152286, 1.052583, -0.204868), (0.114503, 0.786281, 0.099216), (-0.003882, -0.048116, 1.051998)),
    "none for green": ((0.367322, 0.860646, -0.227968), (0.280085, 0.672501, 0.047413), (-0.011820, 0.042940, 0.968881)),
}


def colours(selector: str) -> dict[str, str]:
    """The colours that a block of the style sheet sets."""
    css = (STATIC / "style.css").read_text(encoding="utf-8")
    block = css[css.index(f"{selector} {{") :]
    return dict(re.findall(r"--([\w-]+): (#[0-9a-f]{6});", block[: block.index("}")]))


def light_of(colour: str) -> list[float]:
    """How much red, green and blue light a colour gives, each from 0 to 1."""
    parts = [int(colour[i : i + 2], 16) / 255 for i in (1, 3, 5)]
    return [p / 12.92 if p <= 0.04045 else ((p + 0.055) / 1.055) ** 2.4 for p in parts]


def contrast(one: str, other: str) -> float:
    """From 1, the same colour, to 21, black on white (WCAG 2)."""
    dark, bright = sorted(
        sum(k * c for k, c in zip((0.2126, 0.7152, 0.0722), light_of(colour), strict=True)) for colour in (one, other)
    )
    return (bright + 0.05) / (dark + 0.05)


def seen(colour: str, sight: str) -> list[float]:
    """Where a colour is for the eye, with a kind of sight: a distance of 1 is that of black from white (OKLab, Ottosson 2020)."""

    def mix(matrix: tuple[tuple[float, ...], ...], values: list[float]) -> list[float]:
        """The values, each mixed from all of them."""
        return [sum(k * value for k, value in zip(row, values, strict=True)) for row in matrix]

    light = [min(1.0, max(0.0, part)) for part in mix(SIGHTS[sight], light_of(colour))]
    cones = (
        (0.4122214708, 0.5363325363, 0.0514459929),
        (0.2119034982, 0.6806995451, 0.1073969566),
        (0.0883024619, 0.2817188376, 0.6299787005),
    )
    axes = (
        (0.2104542553, 0.7936177850, -0.0040720468),
        (1.9779984951, -2.4285922050, 0.4505937099),
        (0.0259040371, 0.7827717662, -0.8086757660),
    )
    return mix(axes, [math.cbrt(part) for part in mix(cones, light)])


def test_the_logs_tab_lists_every_source() -> None:
    """Each source of the log (const.py) can be chosen alone in the Logs tab."""
    page = (STATIC / "index.html").read_text(encoding="utf-8")
    listed = re.search(r'<select id="log-source".*?</select>', page, re.DOTALL)
    assert listed is not None
    sources = {value for name, value in vars(const).items() if name.startswith("SOURCE_")}
    assert set(re.findall(r"<option>([^<]+)</option>", listed.group(0))) == sources


def test_the_form_has_every_setting_with_its_limits() -> None:
    """A setting that the form leaves out would go back to its default at every save; its numbers stop where the server's do."""
    page = (STATIC / "index.html").read_text(encoding="utf-8")
    form = page[page.index('<form id="settings-form"') :]
    form = form[: form.index("</form>")]
    script = (STATIC / "settings.js").read_text(encoding="utf-8")
    schedules = re.search(r"^const CRON_FIELDS = .*$", script, re.MULTILINE)
    assert schedules is not None
    sent = function_source("settings.js", "collectSettings") + schedules.group(0)
    assert [name for name in asdict(Settings()) if not re.search(rf"\b{name}\b", sent)] == []

    def refused(name: str, value: float) -> bool:
        """Whether the server finds this number out of range."""
        try:
            from_dict({name: value})
        except SettingsError as err:
            return any(problem["field"] == name and problem["code"] == "out_of_range" for problem in err.problems)
        return False

    fields = re.findall(r'<input type="number" name="(\w+)"[^>]* min="(\d+)" max="(\d+)">', form)
    assert len(fields) == form.count('type="number"') > 8
    limits = {name: (int(low), int(high)) for name, low, high in fields}
    wrong = {n: (low, high) for n, (low, high) in limits.items() if refused(n, low) or refused(n, high)}
    wide = {n: (low, high) for n, (low, high) in limits.items() if not (refused(n, low - 1) and refused(n, high + 1))}
    assert (wrong, wide) == ({}, {})
    for name in ("MAX_DRIVE_TEMP", "MAX_SATA_TEMP"):  # the own limits of a drive, in the table of the page
        assert re.findall(rf"^const {name} = (\d+);$", script, re.MULTILINE) == [f"{getattr(settings, name):.0f}"]


def test_every_field_has_a_name() -> None:
    """A screen reader says what a field is: its <label>, or its aria-label where there is none, as in the tables."""
    unnamed = []
    for path in sorted(STATIC.glob("*.js")):
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            made = re.search(r'numberInput\("|el\("select", |el\("td", {}, el\("input"', line)
            if made and '"aria-label"' not in line:
                unnamed.append(f"{path.name}:{number}: {line.strip()[:80]}")
    assert unnamed == []


def test_what_became_of_an_action_is_read_out() -> None:
    """The text beside a button, "Saved and applied" or why not, is in a live region: a screen reader says it by itself."""

    class Results(HTMLParser):
        """The places of these texts, with the roles of what they are in."""

        open: list[str | None] = []
        found: dict[str, list[str]] = {}

        def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
            if tag in ("input", "meta", "link", "img", "br"):
                return  # no end tag
            given = dict(attrs)
            self.open.append(given.get("role"))
            if (given.get("id") or "").endswith(("-result", "-error")) or given.get("id") == "unsaved":
                self.found[str(given["id"])] = [role for role in self.open if role]

        def handle_endtag(self, tag: str) -> None:
            self.open.pop()

    for page in ("index.html", "login.html"):
        Results().feed((STATIC / page).read_text(encoding="utf-8"))
    assert {"save-result", "unsaved", "backup-result", "notify-result", "bay-result", "login-error"} <= Results.found.keys()
    assert {name for name, roles in Results.found.items() if not {"status", "alert"} & set(roles)} == set()


def test_every_text_can_be_read_on_its_background() -> None:
    """In both themes the colours of the texts have a contrast of 4.5 to 1 on every background (WCAG 2, level AA)."""
    light, dark = (colours(selector) for selector in THEMES.values())
    assert dark == colours(':root:not([data-theme="light"])') and dark.keys() == light.keys()
    texts = ["text", "muted", "accent", "ok", "warn", "danger", *(f"band{number}" for number in range(7))]
    grounds = ["bg", "surface", "surface-2", "ok-bg", "warn-bg", "danger-bg", "info-bg"]
    pairs = [(text, ground) for text in texts for ground in grounds] + [("button-text", "button")]
    faint = [
        f"{text} on {ground}, {name}"
        for name, theme in (("light", light), ("dark", dark))
        for text, ground in pairs
        if contrast(theme[text], theme[ground]) < 4.5
    ]
    assert faint == []


def test_what_is_filled_with_a_colour_stands_out() -> None:
    """The bars, the edges of the bays and the risk scale have a contrast of 3 to 1 on their card (WCAG 2, level AA)."""
    fills = ["accent-fill", "ok-fill", "warn-fill", "danger-fill", *(f"seg{number}" for number in range(7))]
    faint = [
        f"{fill}, {name}"
        for name, theme in ((name, colours(selector)) for name, selector in THEMES.items())
        for fill in fills
        if contrast(theme[fill], theme["surface"]) < 3
    ]
    assert faint == []


def test_the_lines_of_a_chart_can_be_told_apart() -> None:
    """Each of the eight colours is far from the next one, also for who does not see red or green."""
    close = []
    for name, selector in THEMES.items():
        theme = colours(selector)
        for sight in SIGHTS:
            places = [seen(theme[f"c{number}"], sight) for number in range(1, 9)]
            enough = 0.15 if sight == "every cone" else 0.08
            close += [
                f"c{number} and c{number + 1}, {name}, {sight}: {math.dist(one, other):.3f}"
                for number, (one, other) in enumerate(zip(places, places[1:], strict=False), 1)
                if math.dist(one, other) < enough
            ]
    assert close == []


def test_a_series_past_the_eighth_has_another_line() -> None:
    """More drives than colours that can be told apart: the ninth has the first one again, dashed in the chart and in its key."""
    script, css = ((STATIC / name).read_text(encoding="utf-8") for name in ("history.js", "style.css"))
    lines = re.search(r"^const LINES = (\[.*\]);$", script, re.MULTILINE)
    assert lines is not None and json.loads(lines[1]) == ["", " dashed", " dotted"]
    for place in (".chart .series", ".chart .swatch", ".legend i"):
        assert [
            name for name in ("dashed", "dotted", *(f"c{number}" for number in range(1, 9))) if f"{place}.{name}" not in css
        ] == []


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_the_browser_has_the_colours_of_the_page() -> None:
    """What a phone draws around the page, or behind it while it starts, has the colours of the style sheet, and follows the theme."""
    dark = colours(THEMES["dark"])
    manifest = json.loads((STATIC / "manifest.webmanifest").read_text(encoding="utf-8"))
    assert (manifest["theme_color"], manifest["background_color"]) == (dark["surface"], dark["bg"])
    for page in ("index.html", "login.html"):
        assert f'<meta name="theme-color" content="{dark["surface"]}">' in (STATIC / page).read_text(encoding="utf-8")
    program = function_source("i18n.js", "applyTheme") + function_source("i18n.js", "paintBars") + """
const meta = {};
const root = { dataset: {} };
globalThis.document = { documentElement: root, querySelector: (selector) => (selector === 'meta[name="theme-color"]' ? meta : null) };
globalThis.getComputedStyle = (node) => ({ getPropertyValue: (name) => ` ${name} ${node.dataset.theme || "system"}` });
process.stdout.write(JSON.stringify(["light", "dark", "auto"].map((theme) => { applyTheme(theme); return meta.content; })));
"""
    assert run_node(program) == ["--surface light", "--surface dark", "--surface system"]


def test_what_a_colour_says_is_seen_with_forced_colours() -> None:
    """With the high contrast of Windows every tab had the line of the chosen one, and the legends lost their colours."""
    css = (STATIC / "style.css").read_text(encoding="utf-8")
    block = css.split("@media (forced-colors: active) {")[1]
    lines = dict(re.findall(r"(\.tabs button[^{]*) \{\s*border-bottom-color: (\w+);", block))
    assert lines == {".tabs button": "Canvas", '.tabs button[aria-selected="true"]': "Highlight"}
    kept = re.search(r"([^{}]+)\{\s*forced-color-adjust: none;", block)
    assert kept is not None and [name.strip() for name in kept[1].split(",")] == [".legend i", ".wizard-steps li", ".qr svg"]


def test_the_text_is_as_large_as_the_browser_is_set_to() -> None:
    """No size of text is in pixels, but in the charts: that of the body was, and stayed small while the notes under it grew."""
    css = re.sub(r"/\*.*?\*/", "", (STATIC / "style.css").read_text(encoding="utf-8"), flags=re.DOTALL)
    rules = re.findall(r"([^{}]+)\{([^{}]*)\}", css)
    fixed = [selector.strip() for selector, rule in rules if re.search(r"font(?:-size)?:[^;]*\dpx", rule)]
    assert fixed and [selector for selector in fixed if not selector.startswith(".chart ")] == []


def test_nothing_is_higher_than_what_is_seen() -> None:
    """100vh is more than the screen of an iPhone as long as the bars of Safari are there: it only stands before 100dvh."""
    css = re.sub(r"/\*.*?\*/", "", (STATIC / "style.css").read_text(encoding="utf-8"), flags=re.DOTALL)
    assert re.findall(r"100vh[^\n]*\n\s*([^\n]*)", css) == ["min-height: 100dvh;"]
    assert "100vw" not in css


def test_no_form_can_reach_an_address() -> None:
    """A form that the browser sends by itself, before the scripts run, never puts what was typed in the address."""
    pages = {page.name: page.read_text(encoding="utf-8") for page in STATIC.glob("*.html")}
    forms = [(name, form) for name, text in pages.items() for form in re.findall(r"<form\b[^>]*>", text)]
    assert len(forms) >= 3 and all(' method="post"' in form for _, form in forms), forms
    button = re.search(r'<button[^>]*id="login-button"[^>]*>', pages["login.html"])
    assert button is not None and " disabled" in button.group(0)


def test_a_tapped_field_does_not_enlarge_the_page() -> None:
    """Safari on an iPhone enlarges the page for a field with text under 16 px, and leaves it so: on a touch screen there is none."""
    css = re.sub(r"/\*.*?\*/", "", (STATIC / "style.css").read_text(encoding="utf-8"), flags=re.DOTALL)
    rule = re.search(r"@media \(pointer: coarse\) \{\s*([^{}]+)\{\s*font-size: 1rem;\s*\}\s*\}", css)
    assert rule is not None
    large = {selector.strip() for selector in rule.group(1).split(",")}
    pages = "".join(file.read_text(encoding="utf-8") for file in (*STATIC.glob("*.html"), *STATIC.glob("*.js")))
    kinds = set(re.findall(r"""type(?:=|: )"(date|email|number|password|search|tel|text|time|url)\"""", pages))
    assert kinds >= {"number", "password", "text", "time", "url"}
    assert large == {f'input[type="{kind}"]' for kind in kinds} | {"select"}


def test_a_phone_leaves_what_is_typed_as_it_is() -> None:
    """The keyboard of an iPhone begins a text with a capital letter and corrects it: a username, a path or cron would be wrong."""
    pages = "".join((STATIC / name).read_text(encoding="utf-8") for name in ("login.html", "index.html"))
    fields = re.findall(r'<input type="text"[^>]*>', pages)
    assert len(fields) >= 9
    for field in fields:
        assert ' autocapitalize="off"' in field and ' autocorrect="off"' in field and ' spellcheck="false"' in field, field


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_the_login_form_is_taken_before_anything_waits() -> None:
    """login.js takes the form at once, and turns its button on only when the page is ready, also when the texts failed."""
    script = (STATIC / "login.js").read_text(encoding="utf-8")
    program = (
        """
const nodes = {};
const node = (id) => (nodes[id] = nodes[id] || { id, listeners: [], disabled: id === "login-button", hidden: true, addEventListener(name) { this.listeners.push(name); } });
let ready;
globalThis.document = { getElementById: node, addEventListener: (name, run) => { ready = run; } };
globalThis.location = { protocol: "https:", hostname: "nas" };
globalThis.fetch = async () => ({ json: async () => ({ enabled: true }) });
let release;
globalThis.loadI18n = () => new Promise((done, fail) => { release = { done, fail }; });
const t = (key) => key;
"""
        + script
        + """
(async () => {
  const out = [];
  const look = () => out.push([node("login").listeners, node("login-button").disabled]);
  for (const end of ["done", "fail"]) {
    node("login").listeners = [];
    node("login-button").disabled = true;
    const run = ready().catch(() => {});
    look();
    release[end]();
    await run;
    look();
  }
  process.stdout.write(JSON.stringify(out));
})();
"""
    )
    assert run_node(program) == [[["submit"], True], [["submit"], False]] * 2


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_an_error_stays_long_enough_to_be_read() -> None:
    """The banners of the status are drawn again at every poll, often right after the error of an action: it is not among them."""
    program = (
        "".join(function_source("app.js", name) for name in ("alertBanner", "clearAlert", "renderBanners", "fillBanners"))
        + """
const ERROR_SHOWN_MS = 20000;
const box = () => ({ children: [], prepend(node) { node.box = this; this.children.unshift(node); } });
const putNodes = (box, nodes) => { box.children = nodes; };
const boxes = { errors: box(), banners: box() };
const $ = (id) => boxes[id];
const t = (key) => key;
const el = (tag, attrs = {}, ...children) => ({ ...attrs, children, childNodes: children, dataset: {}, append(node) { children.push(node); }, remove() { this.box.children = this.box.children.filter((node) => node !== this); } });
const banner = (kind, text, ...extra) => ({ ...el("div", {}, ...extra), kind, text });
const later = [];
globalThis.setTimeout = (run, ms) => later.push([run, ms]);
const state = { status: { sensors: { modules: [] }, missing_pwms: [], settings_unusable: [], alerts: [], fans: { auto: { failsafe: true } } }, hardware: { hwmons: [] } };
const shown = () => boxes.errors.children.filter((node) => !node.hidden).map((node) => node.text);
const out = [];
alertBanner("busy");
renderBanners();
out.push([shown(), boxes.banners.children.map((node) => node.text)]);
alertBanner("busy");                 // again: once, for as long
alertBanner("unreadable", "history");
alertBanner("unreadable", "smart");
out.push(shown());
later[0][0]();                       // of the first one, which is not there any more
out.push(shown());
later[1][0]();
out.push([shown(), later.map(([, ms]) => ms)]);
clearAlert("history");
out.push(shown());
const [lasting] = boxes.errors.children;
alertBanner("unreadable", "smart");  // the tab tried again: a new one would be read out by a screen reader each time
out.push(boxes.errors.children[0] === lasting);
lasting.children[0].children[0].onclick();   // Hide
alertBanner("unreadable", "smart");
out.push(shown());
alertBanner("another reason", "smart");
out.push(shown());
clearAlert("smart");
alertBanner("unreadable", "smart");  // it could be read meanwhile
out.push(shown());
alertBanner("busy");
boxes.errors.children[0].children[0].children[0].onclick();
out.push(boxes.errors.children.length);
process.stdout.write(JSON.stringify(out));
"""
    )
    assert run_node(program) == [
        [["busy"], ["banner.failsafe"]],
        ["unreadable", "unreadable", "busy"],
        ["unreadable", "unreadable", "busy"],
        [["unreadable", "unreadable"], [20000, 20000]],
        ["unreadable"],
        True,
        [],
        ["another reason"],
        ["unreadable"],
        1,
    ]


@pytest.mark.skipif(NODE is None, reason="node is not installed")
@pytest.mark.parametrize(
    ("address", "moves"),
    [
        ("http://nas.lan:28462/settings?x=1#a", ["https://nas.lan:28462/settings?x=1#a"]),
        ("https://fans.example.com/settings", []),  # through a proxy that does not tell the server
    ],
)
def test_the_page_of_force_https_moves_the_browser_once(address: str, moves: list[str]) -> None:
    """It goes to the same address over HTTPS; there already, it says what is wrong and does not load itself for ever."""
    program = f"""
const moved = [], nodes = {{ "https-link": {{}}, "https-proxy": {{ hidden: true }} }};
const {{ protocol, host, pathname, search, hash }} = new URL({json.dumps(address)});
globalThis.location = {{ protocol, host, pathname, search, hash, replace: (to) => moved.push(to) }};
globalThis.document = {{ getElementById: (id) => nodes[id] }};
{(STATIC / "https.js").read_text(encoding="utf-8")}
process.stdout.write(JSON.stringify([moved, nodes["https-link"].href, nodes["https-proxy"].hidden]));
"""
    assert run_node(program) == [moves, address.replace("http://", "https://"), bool(moves)]
    page = (STATIC / "https.html").read_text(encoding="utf-8")
    assert 'id="https-link"' in page and 'id="https-proxy" hidden' in page


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_what_does_not_change_is_not_drawn_again() -> None:
    """putNodes leaves alone the nodes that are there: a screen reader reads them once, and they keep the focus."""
    program = written_source() + function_source("app.js", "putNodes") + """
class Node {
  constructor(text) { this.text = text; this.box = null; }
  isEqualNode(other) { return other.text === this.text; }
  cloneNode() { return new Node(this.text); }
  remove() { this.box.childNodes.splice(this.box.childNodes.indexOf(this), 1); moves.push(`- ${this.text}`); }
}
const box = {
  childNodes: [],
  insertBefore(node, next) {
    if (this.childNodes.includes(node)) this.childNodes.splice(this.childNodes.indexOf(node), 1);
    this.childNodes.splice(next ? this.childNodes.indexOf(next) : this.childNodes.length, 0, node);
    node.box = this;
    moves.push(`+ ${node.text}`);
  },
};
let moves = [], out = [];
for (const texts of [["a", "b", "c"], ["a", "b", "c"], ["b", "c", "d"], ["d", "b"], ["b", "b"], []]) {
  const before = [...box.childNodes];
  putNodes(box, texts.map((text) => new Node(text)));
  out.push([box.childNodes.map((node) => node.text).join(""), before.filter((node) => box.childNodes.includes(node)).length, moves.join(" ")]);
  moves = [];
}
process.stdout.write(JSON.stringify(out));
"""
    assert run_node(program) == [
        ["abc", 0, "+ a + b + c"],
        ["abc", 3, ""],
        ["bcd", 2, "- a + d"],
        ["db", 2, "- c + d"],
        ["bb", 1, "- d + b"],
        ["", 0, "- b - b"],
    ]


def test_only_set_text_writes_what_the_polls_write() -> None:
    """It goes by what it wrote last: a text written past it would stay there for good."""
    scripts = "".join(path.read_text(encoding="utf-8") for path in STATIC.glob("*.js"))
    own = set(re.findall(r'setText\((?:\$|\w+\.querySelector)\(("[^"]+")\)', scripts))
    assert {'"latest-time"', '"version"', '".pct"', '".stat-value"', '".bay-temp"'} <= own
    assert [place for place in own if f"({place}).textContent = " in scripts] == []


def test_the_overview_leaves_its_lines_where_they_are() -> None:
    """Taken out of the page and put back at every poll, the icon of a fan began to turn again every 3 seconds."""
    source = function_source("app.js", "renderOverview")
    assert "replaceChildren" not in source and ".append(" not in source
    boxes = re.findall(r"putNodes\(\s*(?:\$\(\"([\w-]+)\"\)|(\w+)),", source)
    assert [name or variable for name, variable in boxes] == [
        "drive-temps",
        "fans",
        "control-fans",
        "control-services",
        "control-host",
    ]


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_a_temperature_that_nobody_measures_any_more_is_in_no_tile() -> None:
    """The list of the overview has the time of its temperatures; the tiles over it have not."""
    program = page_source() + """
const tiles = {};
globalThis.setStat = (id, value) => { tiles[id] = value; };
globalThis.putNodes = (box, nodes) => box.replaceChildren(...nodes);
for (const name of ["trendMark", "bar", "renderBays", "icon"]) globalThis[name] = () => new PageNode();
$("fan-summary").querySelectorAll = () => [];
state.settings = { drive_temp_min: 35, drive_temp_max: 50, pwms: [], drives: [], monitor_drives: [], drive_limits: {} };
const daemon = { state: "running", restarts: 0, args: [], last_exit: null };
const seen = [false, true].map((stale) => {
  state.status = {
    mode: "running", control_mode: "curve", missing_pwms: [], daemons: { hddfancontrol: daemon, "hd-idle": daemon },
    fans: { mode: "curve", auto: { speed: null, speeds: {} } },
    latest: { time: "2026-12-31T20:45:00+00:00", temps: { "sda X": 41, "sdb X": null }, sensors: [], stale },
  };
  renderOverview();
  return [tiles["stat-hottest"], tiles["stat-drives"], $("drive-temps").children.length, $("latest-time").textContent !== ""];
});
process.stdout.write(JSON.stringify(seen));
"""
    assert run_node(program) == [["41.0 °C", "1 / 2", 2, True], ["–", "–", 2, True]]


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_a_tab_that_was_tapped_comes_into_sight() -> None:
    """Below many alerts, or with the page scrolled past its beginning, it would seem that nothing happened."""
    program = function_source("app.js", "showTop") + """
const out = [];
let top = 0;
globalThis.$ = () => ({ getBoundingClientRect: () => ({ top }) });
globalThis.document = { querySelector: () => ({ offsetHeight: 90 }) };
globalThis.window = { innerHeight: 700, scrollBy: (x, y) => out.push(y) };
for (top of [1120, -650, 0, 90, 200, 350, 351]) {
  out.push(`${top}:`);
  showTop("fans");
}
process.stdout.write(JSON.stringify(out));
"""
    assert run_node(program) == ["1120:", 1020, "-650:", -750, "0:", -100, "90:", "200:", "350:", "351:", 251]


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_an_error_says_its_values() -> None:
    """A map of 50 rows of bays: "Must be between 0 and 12.", never with its placeholders."""
    program = language_source("en") + function_source("app.js", "errorText") + """
const answer = (...problems) => ({ data: { error: "out_of_range", problems } });
const texts = [answer({ field: "rows", code: "out_of_range", params: { min: 0, max: 12 } }), { data: { error: "busy", problems: [] } }, { data: { error: "busy" } }, new TypeError("x"), null];
process.stdout.write(JSON.stringify(texts.map(errorText)));
"""
    texts = page_texts()
    network = texts["error.network"]
    assert run_node(program) == [
        "Must be between 0 and 12. (HFC-513)",
        texts["error.busy"],
        texts["error.busy"],
        network,
        network,
    ]


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_an_answer_that_never_comes_or_is_none_of_ours() -> None:
    """Every request has a limit, longer than the gateway's; a page of a proxy in place of the answer is an error, not data."""
    app = (STATIC / "app.js").read_text(encoding="utf-8")
    limits = re.findall(r"^const (?:POLL|ANSWER)_LIMIT_MS = .*$", app, re.MULTILINE)
    program = "\n".join([*limits, function_source("app.js", "api")]) + """
const limits = [], out = [];
const answers = [
  { ok: true, status: 200, json: async () => ({ fine: 1 }) },
  { ok: true, status: 200, json: async () => JSON.parse("<html>") },
  { ok: false, status: 502, json: async () => JSON.parse("<html>") },
  { ok: false, status: 409, json: async () => ({ error: "busy" }) },
];
globalThis.fetch = async (url, options) => {
  limits.push(options.signal ? options.signal.ms : null);
  return answers.shift();
};
(async () => {
  globalThis.AbortSignal = { timeout: (ms) => ({ ms }) };
  for (const limit of [POLL_LIMIT_MS, undefined, undefined]) {
    await api("GET", "/api/status", undefined, limit).then((data) => out.push(data), (error) => out.push([error.name, error.data ?? null]));
  }
  globalThis.AbortSignal = {}; // a browser of before 2022
  await api("PUT", "/api/manual", {}).catch((error) => out.push([error.message, error.data]));
  process.stdout.write(JSON.stringify({ limits, out }));
})();
"""
    found = run_node(program)
    poll, answer = found["limits"][:2]
    assert found["limits"] == [poll, answer, answer, None] and poll < answer and answer > CORE_TIMEOUT_S * 1000
    assert found["out"] == [{"fine": 1}, ["SyntaxError", None], ["Error", None], ["busy", {"error": "busy"}]]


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
def test_the_place_of_a_problem_in_words() -> None:
    """Each field as the server names it; a drive by its path, whose name can have dots; and whatever cannot be told, as it is."""
    columns = re.search(r"^const PROBLEM_COLUMNS = .*;$", (STATIC / "settings.js").read_text(encoding="utf-8"), re.MULTILINE)
    assert columns is not None
    fan, sensor = (f"/sys/class/hwmon/hwmon2/{name}" for name in ("pwm1", "temp1_input"))
    drive = "/dev/disk/by-id/nvme-eui.0025.38"
    fields = [
        "pwms.0.start",
        "pwms.1.stop",
        "pwms.0.drives.2",
        "hwmons.0.temp_min",
        "drives.0",
        "drives.1",
        "monitor_drives.0",
    ]
    fields += [
        f"drive_limits.{drive}.max",
        f"drive_limits.{drive}",
        f"spin_down_drives.{drive}",
        "pwms.7.start",
        "odd",
        "odd.0",
    ]
    program = columns.group(0) + function_source("settings.js", "problemPlace") + f"""
globalThis.t = (key) => key;
globalThis.ltr = (text) => text;
globalThis.pwmLabel = (path) => (path === "{fan}" ? "Front" : path);
globalThis.sensorTitle = ({{ path }}, name) => (path === "{sensor}" ? "nct6798 · SYSTIN" : name);
globalThis.driveLabelById = (id) => (id === "{drive}" ? "System" : "");
const doc = {{ pwms: [{{ path: "{fan}" }}, {{ path: "pwm9" }}], hwmons: [{{ path: "{sensor}" }}], drives: ["ata!", "{drive}"], monitor_drives: ["{drive}"] }};
process.stdout.write(JSON.stringify({json.dumps(fields)}.map((field) => problemPlace(field, doc)).concat(problemPlace("pwms.0.start"))));
"""
    assert run_node(program) == [
        *("Front · settings.start", "pwm9 · settings.stop", "Front", "nct6798 · SYSTIN · settings.temp_min", "ata!"),
        *("System", "System", "System · settings.limit_max", "System", "System", "pwms.7.start", "odd", "odd.0"),
        "pwms.0.start",
    ]


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_a_drive_that_is_gone_can_be_taken_out() -> None:
    """The alert of a drive that is gone says to take it out in Settings: it has a row there, like a fan that is not found."""
    names = ("driveRows", "chosenDrives", "otherDrives", "optionalNumber", "collectSettings")
    program = "".join(function_source("settings.js", name) for name in names)
    program += "".join(function_source("app.js", name) for name in ("shortPath", "shortModel", "driveLabelById")) + """
const [here, gone, watched] = ["ata-HERE", "ata-GONE", "ata-WATCHED"].map((name) => `/dev/disk/by-id/${name}`);
const settings = { drives: [here, gone, "/dev/disk/by-path/pci-1", "ata"], monitor_drives: [gone, watched, here], spin_down_drives: { [gone]: 900 } };
const state = { settings, labels: {}, hardware: { drives: [{ name: "sda", model: "ATA X1", ids: [here] }] } };
const CRON_FIELDS = [];
const rows = driveRows(settings);
const empty = { querySelectorAll: () => [] };
const save = (use, monitor) => {
  const line = (drive) => {
    const cells = { drive_id: { value: drive.ids[0], options: drive.ids.map((value) => ({ value })) }, drive_use: { checked: use || !drive.gone }, drive_monitor: { checked: monitor || !drive.gone }, drive_spin: { value: drive.gone ? "900" : "" } };
    return { dataset: { drive: drive.name }, querySelector: (query) => cells[query.slice(6, -1)] };
  };
  const nodes = { "drive-list": { querySelectorAll: () => rows.map(line) }, "other-drives": { value: "ata" }, "settings-form": new Proxy({}, { get: () => ({ value: "" }) }) };
  globalThis.$ = (id) => nodes[id] || empty;
  const doc = collectSettings();
  return [doc.drives, doc.monitor_drives, doc.spin_down_drives, chosenDrives().map((drive) => [drive.key, drive.kernel, drive.name])];
};
process.stdout.write(JSON.stringify([rows.map((drive) => [drive.name, Boolean(drive.gone)]), save(true, true), save(false, true), save(false, false)]));
"""
    here, gone, watched = (f"/dev/disk/by-id/ata-{name}" for name in ("HERE", "GONE", "WATCHED"))
    present = ["sda", "sda", "X1"]
    assert run_node(program) == [
        [["sda", False], [gone, True]],
        # One that is watched only is taken out in the Drives tab: it stays.
        [[here, gone, "ata"], [watched, here, gone], {gone: 900}, [present, [gone, "", "ata-GONE"]]],
        [[here, "ata"], [watched, here, gone], {}, [present]],
        [[here, "ata"], [watched, here], {}, [present]],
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
        ["—", "X1 · sda", "wwn-2 · bays.missing"],
    ]


def wizard_document() -> str:
    """The functions of the guided setup that put its answers in the settings."""
    names = ("wizardDriveId", "fanInForce", "wizardDrives", "wizardName", "wizardValues", "wizardMonitored", "wizardOwn")
    sources = [function_source("wizard.js", name) for name in (*names, "wizardDocument")]
    return "".join([function_source("settings.js", "driveRows"), *sources])


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_wizard_document_is_one_the_server_takes() -> None:
    """The guided setup drops the limits of drives not chosen and a target over its maximum; the rest of the settings stays."""
    program = wizard_document() + """
const ids = (n) => [`/dev/disk/by-id/wwn-${n}`, `/dev/disk/by-id/ata-${n}`];
globalThis.PRESETS = { cool: { min: 30, max: 45 } };
globalThis.SPIN_DOWN = { never: 0 };
globalThis.SAFE_START = 200;
globalThis.SAFE_STOP = 75;
globalThis.BMC_PWM = "ipmi:fans";
globalThis.wizard = { preset: "cool", spinDown: "never", drives: new Set([ids(1)[0]]), pwms: new Set(["/sys/class/hwmon/hwmon1/pwm1"]), measured: {} };
globalThis.state = {
  hardware: { drives: [{ name: "sda", ids: ids(1) }, { name: "sdb", ids: ids(2) }] },
  settings: { interval_s: 30, target_temp: 46, drives: [ids(1)[0]], monitor_drives: ["/dev/sda", ids(2)[1], "/dev/disk/by-id/wwn-9"], drive_limits: { [ids(1)[1]]: { max: 44 }, [ids(2)[0]]: { max: 44 }, "/dev/disk/by-id/wwn-9": { max: 44 } } },
};
process.stdout.write(JSON.stringify(wizardDocument()));
"""
    document = run_node(program)
    assert document["drive_limits"] == {"/dev/disk/by-id/wwn-1": {"max": 44}} and document["target_temp"] == 40
    settings = from_dict(document)
    assert settings.interval_s == 30 and settings.drives == ("/dev/disk/by-id/wwn-1",)
    # The ones that are only monitored stay, also one that is away; /dev/sda, which the kernel can give to another, does not.
    assert settings.monitor_drives == ("/dev/disk/by-id/ata-2", "/dev/disk/by-id/wwn-9", "/dev/disk/by-id/wwn-1")


@pytest.mark.skipif(NODE is None, reason="node is not installed")
@pytest.mark.parametrize(
    ("chosen", "command", "expected"),
    [
        ("sda", "ata", "ata"),
        ("sdb", "ata", "auto"),
        ("sda sdb", "ata", "auto"),
        ("sda sdb", "scsi", "scsi"),
        ("sdb", "auto", "auto"),
    ],
)
def test_the_wizard_picks_a_command_that_a_sas_drive_knows(chosen: str, command: str, expected: str) -> None:
    """With ata, the usual one, a SAS drive never goes to sleep. What was chosen in Settings stays."""
    program = wizard_document() + f"""
globalThis.PRESETS = {{ cool: {{ min: 30, max: 45 }} }};
globalThis.SPIN_DOWN = {{ short: 1200 }};
globalThis.wizard = {{ preset: "cool", spinDown: "short", drives: new Set({json.dumps(chosen.split())}.map((name) => `/dev/disk/by-id/${{name}}`)), pwms: new Set(), measured: {{}} }};
globalThis.state = {{
  hardware: {{ drives: [{{ name: "sda", ids: ["/dev/disk/by-id/sda"], scsi: false }}, {{ name: "sdb", ids: ["/dev/disk/by-id/sdb"], scsi: true }}] }},
  settings: {{ target_temp: 40, spin_down_command: "{command}" }},
}};
process.stdout.write(JSON.stringify(wizardDocument()));
"""
    settings = from_dict(run_node(program))
    assert (settings.spin_down_command, settings.spin_down_time_s) == (expected, 1200)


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
    program = "".join(function_source("app.js", name) for name in ("sensorSetting", "sensorTitle", "sensorLine"))
    program += """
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
def test_the_fans_tab_names_a_chip_without_driver() -> None:
    """One note for each fan chip that no driver reads, or whose driver only reads it; drawn again only when the chips change."""
    program = language_source("en") + function_source("fans.js", "renderFanNotes")
    program += "".join(function_source("app.js", name) for name in ("allPwms", "noDriverNotes", "readOnlyNotes")) + """
let drawn = 0;
const box = { children: [], replaceChildren(...notes) { drawn += 1; this.children = notes; } };
const $ = () => box;
const el = (tag, attrs) => ({ textContent: attrs.text });
const out = [];
const fan = (number, read_only) => ({ path: `/sys/class/hwmon/hwmon4/pwm${number}`, read_only });
const msi = { hwmon: "hwmon4", name: "nct6687", pwms: [fan(1, true), fan(2, true)], temps: [] };
const other = { hwmon: "hwmon2", name: "it8688", pwms: [fan(1, false)], temps: [] };
const hosts = [[undefined], [[]], [["ITE IT8686E"]], [["ITE IT8686E"]], [["ITE IT8686E", "ITE (ID 0x8695)"]], [[]], [[], [other]], [[], [other, msi]]];
for (const [no_driver, hwmons = []] of hosts) {
  globalThis.state = { hardware: { no_driver, hwmons } };
  renderFanNotes();
  out.push([drawn, box.children.map((note) => note.textContent)]);
}
process.stdout.write(JSON.stringify(out));
"""
    shown = run_node(program)
    assert [drawn for drawn, _ in shown] == [0, 0, 1, 1, 2, 3, 3, 4]
    assert [len(notes) for _, notes in shown] == [0, 0, 1, 1, 2, 0, 0, 1]
    assert "for nct6687 shows the fans but cannot set their speed" in shown[7][1][0]
    assert "a fan chip, ITE IT8686E, that this kernel has no driver for" in shown[2][1][0]
    assert "ITE (ID 0x8695)" in shown[4][1][1]


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_a_support_link_too_long_keeps_the_chips() -> None:
    """The link drops the oldest log lines, then the end of the host part: the chips of the scan, at its start, stay."""
    limit = re.search(r"^const SUPPORT_MAX_URL = \d+;$", (STATIC / "fans.js").read_text(encoding="utf-8"), re.MULTILINE)
    assert limit is not None
    program = f'const SUPPORT_FORM = "https://github.com/x/issues/new";\n{limit.group(0)}\n'
    program += function_source("fans.js", "supportUrl") + "\n" + function_source("fans.js", "fitSupport") + """
const chips = "== sensors-detect\\nITE IT8686E at 0xa40: driver to-be-written\\n";
const host = `${chips}== board\\n${"hwmon2 drivetemp: temp1_input\\n".repeat(400)}`;
const logs = Array.from({ length: 30 }, (_, i) => `[webui] line ${i} ${"x".repeat(250)}`).join("\\n");
const out = [host.slice(0, 900), host].map((text) => {
  const { fitted, cut } = fitSupport({ system: "Docker image", host: text, logs });
  return [cut, supportUrl(fitted).length <= SUPPORT_MAX_URL, fitted.host.startsWith(chips), fitted.host === text, fitted.logs.includes("line 29"), fitted.logs.includes("line 0 ")];
});
process.stdout.write(JSON.stringify(out));
"""
    # A long log alone, then a long host part too: there the whole log goes first.
    assert run_node(program) == [[True, True, True, True, True, False], [True, True, True, False, False, False]]


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_an_import_is_the_server_s_work() -> None:
    """The page sends the file as it is to POST /api/backup, and takes the settings and the names that it answers."""
    program = "".join(function_source("settings.js", name) for name in ("takeSettings", "importSettings")) + """
const say = (node, text) => (node.textContent = text);
const nodes = {};
const $ = (id) => (nodes[id] = nodes[id] || {});
const t = (key) => key;
const errorText = (error) => `error.${error.code}`;
const problems = [];
const showProblems = (list) => problems.push(list);
const renderSettings = () => {};
const pollStatus = () => {};
const calls = [];
let refuse = false;
const api = async (method, path, body) => {
  calls.push([method, path, body]);
  if (refuse) throw { code: "invalid_settings", data: { problems: ["p"] } };
  return { settings: { drives: ["b"] }, source: "file", revision: 7, labels: { b: "Parity" } };
};
globalThis.state = { settings: { drives: ["a"] }, labels: { a: "Old" } };
const file = (text) => ({ text: async () => text });
(async () => {
  const out = [];
  const step = async (text) => {
    await importSettings(file(text));
    out.push([nodes["backup-result"].textContent, state.settings.drives, state.settingsRevision ?? null, state.labels]);
  };
  await step("{");
  await step('{"kind": "k", "settings": {}}');
  refuse = true;
  await step('{"kind": "k"}');
  process.stdout.write(JSON.stringify([out, calls, problems]));
})();
"""
    out, calls, problems = run_node(program)
    old, new = [["a"], None, {"a": "Old"}], [["b"], 7, {"b": "Parity"}]
    assert out == [["error.backup_invalid", *old], ["settings.imported", *new], ["error.invalid_settings", *new]]
    assert calls == [["POST", "/api/backup", {"kind": "k", "settings": {}}], ["POST", "/api/backup", {"kind": "k"}]]
    assert problems == [[], ["p"]]


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_the_history_names_a_series_once() -> None:
    """A sensor of the history has the name of the overview; one that is no longer measured, or a drive without a model, its own once."""
    names = ("shortModel", "driveLabelById", "driveTitle", "sensorSetting", "sensorTitle")
    program = (
        "".join(function_source("app.js", name) for name in names) + function_source("history.js", "seriesDriveName") + """
const fmtBytes = () => "4 TB";
const missing = "/sys/class/hwmon/hwmon9/temp1_input";
const measured = "/sys/class/hwmon/hwmon2/temp1_input";
globalThis.state = {
  labels: {},
  settings: { hwmons: [{ path: missing }, { path: measured }] },
  hardware: { drives: [], hwmons: [{ name: "nct6798", temps: [{ path: measured, label: "SYSTIN" }] }] },
  status: { missing_hwmons: [missing], latest: { sensors: [["nct6775.656/1", 45]] } },
};
const names = ["nct6775.656/1", "it87.2624/1", "sdz", "sdy WDC WD40EFRX"].map(seriesDriveName);
state.status = null;
names.push(seriesDriveName("nct6775.656/1"));
process.stdout.write(JSON.stringify(names));
"""
    )
    assert run_node(program) == ["nct6798 · SYSTIN", "it87.2624/1", "sdz", "WD40EFRX · sdy", "nct6775.656/1"]


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_a_late_answer_draws_no_other_window() -> None:
    """A year is chosen, then six hours: the answer for the year comes last, and neither it nor its error is shown."""
    program = function_source("history.js", "loadHistory") + """
const select = { value: "8760" }, link = { setAttribute() {} };
globalThis.$ = (id) => (id === "history-hours" ? select : link);
globalThis.state = { settings: null, tab: "history" };
globalThis.clearAlert = () => {};
globalThis.t = (key) => key;
globalThis.fanHiddenByDefault = globalThis.seriesDriveName = globalThis.pwmLabel = () => {};
const out = [], waiting = {};
globalThis.alertBanner = (text) => out.push(text);
globalThis.errorText = (error) => `error ${error.data.error}`;
globalThis.drawChart = (_, data) => out.push(data.hours);
globalThis.api = (_, url) => new Promise((answer, refuse) => (waiting[url.split("=")[1]] = { answer, refuse }));
const settled = () => new Promise((done) => setTimeout(done));
(async () => {
  for (const ending of ["answer", "refuse"]) {
    select.value = "8760";
    loadHistory();
    select.value = "6";
    loadHistory();
    waiting[6].answer({ hours: 6, series: [] });
    await settled();
    waiting[8760][ending](ending === "answer" ? { hours: 8760, series: [] } : { data: { error: "history_unavailable" } });
    await settled();
  }
  select.value = "24";
  loadHistory();
  waiting[24].refuse({ data: { error: "history_unavailable" } });
  await settled();
  process.stdout.write(JSON.stringify(out));
})();
"""
    assert run_node(program) == [6, 6, 6, 6, 6, 6, "error history_unavailable"]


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
    """A new revision in the status makes the page read the settings and the names again, once.

    An open form is drawn again, for the drives and chips that come and go too, when nothing is lost.
    """
    names = [("app.js", "loadLabels"), ("app.js", "pageBasis")]
    names += [("settings.js", name) for name in ("takeSettings", "loadSettings", "followSettings")]
    program = written_source() + "".join(function_source(script, name) for script, name in names) + """
const calls = [];
let fail = false;
let touched = false;
const revisions = (settings, labels) => ({ settings_revision: settings, labels_revision: labels });
globalThis.state = { status: revisions(1, 0), tab: "overview", labels: {}, hardware: { drives: [], hwmons: [] }, settingsRevision: null, labelsRevision: null, formBasis: null, followingSettings: false };
globalThis.api = async (method, path) => {
  calls.push(path);
  if (fail) throw new Error("network down");
  return path === "/api/labels" ? { a: `Front ${state.status.labels_revision}` } : { settings: { n: state.status.settings_revision }, source: "file", revision: state.status.settings_revision };
};
globalThis.pollHardware = async () => calls.push("hardware");
globalThis.settingsTouched = () => touched;
globalThis.renderSettings = () => {
  calls.push("form");
  state.formBasis = pageBasis();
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
  state.formBasis = pageBasis();
  state.status = revisions(2, 0); // a chip came back
  touched = true;
  await round();
  touched = false;
  await round();
  await round();
  state.status = revisions(2, 1); // somebody gave a name
  await round();
  state.labels = { a: "Our own" }; // saveLabel: the next status has another revision, and nothing else that is new
  await round();
  state.hardware = { drives: [{ name: "sda", ids: ["/dev/disk/by-id/ata-A"], io: {} }], hwmons: [] };
  await round();
  state.hardware = { drives: [{ name: "sda", ids: ["/dev/disk/by-id/ata-A"], io: { busy_ms: 5 } }], hwmons: [] }; // only a value
  await round();
  state.hardware.hwmons = [{ hwmon: "hwmon2", name: "nct6798", pwms: [{ path: "/sys/class/hwmon/hwmon2/pwm1" }], temps: [] }];
  await round();
  process.stdout.write(JSON.stringify([out, state.settings, state.settingsSource, state.settingsRevision, state.labelsRevision]));
})();
"""
    read = ["/api/settings", "/api/labels"]
    rounds, *kept = run_node(program)
    # Typed values are not lost: the form is drawn again only at the first status that finds it untouched.
    assert rounds[:6] == [read, read, ["hardware"], [*read, "hardware"], ["form"], []]
    assert rounds[6:] == [[*read, "hardware", "form"], ["form"], ["form"], [], ["form"]]
    assert kept == [{"n": 2}, "file", 2, 1]


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_a_page_does_not_outlive_its_web_ui() -> None:
    """Behind a proxy that logs in, it went on with the scripts, the revisions and the log of the run before."""
    program = page_source() + """
let run = "a", reloads = 0, drawn = 0;
globalThis.location = { reload: () => (reloads += 1) };
globalThis.api = async () => {
  if (!run) throw new Error("502");
  return { run, version: "dev" };
};
for (const name of ["renderBanners", "renderOverview", "renderSmartState", "followBays", "wizardOnStatus", "followScan", "followSettings", "putNodes"]) {
  globalThis[name] = () => {};
}
globalThis.renderHeader = () => (drawn += 1);
(async () => {
  const out = [];
  for (run of ["a", "a", "", "a", "", "b"]) {
    await pollStatus();
    out.push([drawn, reloads]);
  }
  process.stdout.write(JSON.stringify(out));
})();
"""
    assert run_node(program) == [[1, 0], [2, 0], [2, 0], [3, 0], [3, 0], [3, 1]]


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


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_the_page_sees_a_smart_reading_shorter_than_its_polls() -> None:
    """The SMART data is asked for again when the server has read a drive, whatever the status said meanwhile."""
    names = (("app.js", "pageBasis"), ("drives.js", "smartBasis"), ("drives.js", "renderSmartState"))
    program = written_source() + "".join(function_source(script, name) for script, name in names) + """
const button = {}; let loads = 0;
globalThis.$ = () => button;
globalThis.loadSmart = () => { loads += 1; state.smartBasis = smartBasis(); };
globalThis.state = { smartBasis: "", settingsRevision: 1, labels: {}, hardware: { drives: [], hwmons: [] } };
const seen = [[false, 4], [false, 4], [true, 4], [false, 5], [false, 5], [false, 6], [true, 6], [false, 0]].map(([refreshing, readings]) => {
  state.status = { smart_refreshing: refreshing, smart_readings: readings };
  renderSmartState();
  if (!loads) loadSmart(); // a tab that needs them is opened
  return [button.disabled, loads - 1];
});
// Nor are they those of now when other drives are monitored, or one of them is gone.
state.settingsRevision = 2;
for (const drives of [[], [], [{ name: "sda", ids: ["/dev/disk/by-id/ata-A"] }]]) {
  state.hardware.drives = drives;
  renderSmartState();
  seen.push(loads - 1);
}
process.stdout.write(JSON.stringify(seen));
"""
    # Nobody needs them at first; a server that started again (0) has data to show too.
    expected = [[False, 0], [False, 0], [True, 0], [False, 1], [False, 1], [False, 2], [True, 2], [False, 3]]
    assert run_node(program) == [*expected, 4, 4, 5]


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_what_could_not_be_loaded_is_asked_for_again() -> None:
    """A map of the bays that could not be read was an empty one for the page, and a save put that in its place.

    And SMART data that did not come after a reading waited for the next one, hours later.
    """
    page = (STATIC / "index.html").read_text(encoding="utf-8")
    assert '<details id="bay-edit" hidden>' in page  # until the map is there
    program = page_source() + """
const map = { rows: 1, cols: 2, slots: ["/dev/disk/by-id/ata-A", ""] };
const fails = new Set(["/api/bays", "/api/smart"]); let asked = [];
globalThis.api = async (method, path) => {
  asked.push(path);
  if (fails.has(path)) throw Object.assign(new Error("history_unavailable"), { data: { error: "history_unavailable" } });
  return { "/api/bays": map, "/api/smart": {}, "/api/drives/archived": {} }[path] || state.hardware;
};
const banners = [];
globalThis.alertBanner = (text, key) => banners.push(key);
const settle = () => new Promise((resolve) => setTimeout(resolve, 5));
const status = async (readings) => {
  asked = [];
  state.status = { smart_refreshing: false, smart_readings: readings, bays_revision: 0, latest: null };
  renderSmartState();
  followBays();
  await settle();
  return asked.filter((path) => path === "/api/smart").length;
};
(async () => {
  $("bay-edit").hidden = true;
  state.tab = "fans";
  await loadBays();
  const out = [state.bays, $("bay-edit").hidden];
  await status(4);  // it cannot be had yet
  fails.delete("/api/bays");
  await status(4);
  out.push(state.bays, $("bay-edit").hidden, $("bay-cols").value);
  await status(4);
  out.push(asked.filter((path) => path === "/api/bays"));
  // The SMART data for the bays did not come: at each status, until they are there; without a word while no tab shows them.
  out.push([await status(4), await status(4)], banners.length);
  state.tab = "smart";
  await status(4);
  out.push([...banners]);
  fails.clear();
  out.push([await status(4), await status(4), await status(5), await status(5)]);
  process.stdout.write(JSON.stringify(out));
})();
"""
    before, hidden, bays, still_hidden, cols, asked, failing, silent, told, loads = run_node(program)
    assert (before, hidden) == (None, True)
    assert (bays["slots"], still_hidden, cols) == (["/dev/disk/by-id/ata-A", ""], False, "2")
    assert asked == []  # the map is asked for no more
    assert (failing, silent, told) == ([1, 1], 0, ["smart"])
    assert loads == [1, 0, 1, 0]


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_the_fans_are_those_of_a_page_opened_now() -> None:
    """A chip that came, went or has another number, a name given elsewhere: the list left them as they were.

    A chip stood there twice then, the text that there is no fan next to the fans, and a field had the name of another fan.
    """
    program = page_source() + """
const path = (hwmon, number) => `/sys/class/hwmon/${hwmon}/pwm${number}`;
const fanChip = (hwmon, name, ...speeds) => ({ hwmon, name, temps: [], pwms: speeds.map((rpm, index) => ({ path: path(hwmon, index + 1), value: 100, rpm })) });
const said = (line) => [line.dataset.path, line.querySelector(".rpm").textContent, line.querySelector(".label-input").value];
const shown = () => $("fan-list").children.map((group) => [(group.querySelector("h3") || group).textContent, ...group.querySelectorAll(".fan-line").map(said)]);
const out = [];
const step = (...hwmons) => {
  state.hardware = { drives: [], hwmons: [fanChip("hwmon0", "acpitz"), ...hwmons] };
  renderFans();
  const list = $("fan-list");
  const open = shown();
  byId["fan-list"] = new PageNode();  // a page that is opened now
  renderFans();
  out.push([open, JSON.stringify(shown()) === JSON.stringify(open)]);
  byId["fan-list"] = list;
  return list.children;
};
const nothing = step()[0];
out.push(step()[0] === nothing);  // what did not change stays, or its text could not be copied
const first = step(fanChip("hwmon2", "nct6798", 900, 0))[0];
state.labels = { [path("hwmon2", 1)]: "Front" };
out.push(step(fanChip("hwmon1", "it8688", 700), fanChip("hwmon2", "nct6798", 910, 0))[1] === first);
state.labels = { [path("hwmon1", 1)]: "Front" };  // the chips changed places, and the name went with its fan
step(fanChip("hwmon1", "nct6798", 920, 0), fanChip("hwmon2", "it8688", 710));
// What is being typed stays, and what was typed until the server has it.
const field = $("fan-list").querySelector(".label-input");
field.value = "Rear";
document.activeElement = field;
state.labels = { [path("hwmon1", 1)]: "Given elsewhere" };
renderFans();
const typed = [field.value];
document.activeElement = null;
renderFans();
typed.push(field.value);
field.value = "Rear";
renderFans();
typed.push(field.value);
state.labels = { [path("hwmon1", 1)]: "Rear" };
renderFans();
typed.push(field.value, field.defaultValue);
step(fanChip("hwmon3", "nct6798", 930));
step();
process.stdout.write(JSON.stringify([out, typed]));
"""
    (nothing, again, stays, one, two, unmoved, swapped, alone, gone), typed = run_node(program)
    front, back = (f"/sys/class/hwmon/{hwmon}/pwm1" for hwmon in ("hwmon1", "hwmon2"))
    none = [[page_texts()["banner.no_pwm"]]]
    assert (nothing, again, stays, unmoved) == ([none, True], [none, True], True, True)
    second = "/sys/class/hwmon/hwmon2/pwm2"
    assert one == [[["nct6798 (hwmon2)", [back, "900 RPM", ""], [second, "0 RPM", ""]]], True]
    assert two == [
        [["it8688 (hwmon1)", [front, "700 RPM", ""]], ["nct6798 (hwmon2)", [back, "910 RPM", "Front"], [second, "0 RPM", ""]]],
        True,
    ]
    assert swapped[1] is True and swapped[0][0][:2] == ["nct6798 (hwmon1)", [front, "920 RPM", "Front"]]
    assert swapped[0][1] == ["it8688 (hwmon2)", [back, "710 RPM", ""]]
    assert alone == [[["nct6798 (hwmon3)", ["/sys/class/hwmon/hwmon3/pwm1", "930 RPM", ""]]], True] and gone == [none, True]
    assert typed == ["Rear", "Given elsewhere", "Rear", "Rear", "Rear"]


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_the_hints_of_the_limits_come_with_the_smart_data() -> None:
    """Whenever that comes, and without a look at what is typed in the line: a form drawn before it had none."""
    program = page_source() + """
const id = (name) => `/dev/disk/by-id/${name}`;
state.hardware.drives = [{ name: "sda", ids: [id("wwn-a"), id("ata-a")] }];
const line = (key, path) => el("tr", { "data-drive": key, "data-id": path }, el("td", {}, numberInput("limit_max", "")), el("td"));
const lines = [line("sda", id("ata-a")), line(id("ata-gone"), id("ata-gone"))];
$("limit-list").append(el("tr", {}, el("th")), ...lines);
let answer;
globalThis.api = async () => answer;
const out = [];
const come = async (data) => {
  answer = data;
  await readSmart();
  out.push(lines.map((one) => one.lastChild.textContent));
};
(async () => {
  await come({});
  lines[0].querySelector("input").value = "44";
  await come({ [id("wwn-a")]: { temp_limit: 60 }, [id("ata-gone")]: { temp_limit: 65 } });
  const field = lines[0].querySelector("input");
  out.push(field.value);
  lines[0].querySelector("button").listeners.click();
  out.push(field.value);
  await come({ [id("wwn-a")]: {} });
  process.stdout.write(JSON.stringify(out));
})();
"""
    none, hints, typed, taken, again = run_node(program)
    assert none == again == ["–", "–"] and hints == ["Use 60.0 °C", "Use 65.0 °C"] and (typed, taken) == ("44", "60")


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_a_poll_writes_only_what_changed() -> None:
    """The version, the speed of a fan or the results of a PWM test, written again every few seconds, could not be copied."""
    program = page_source() + """
globalThis.renderBays = () => {};
for (const name of ["hottest", "drives", "fans"]) $(`stat-${name}`).append(el("span", { class: "stat-value" }));
const within = (node) => [node, ...node.children.flatMap(within)];
const pwm = { path: "/sys/class/hwmon/hwmon2/pwm1", value: 100, rpm: 900 };
state.hardware = { drives: [], hwmons: [{ hwmon: "hwmon2", name: "nct6798", temps: [], pwms: [pwm] }] };
state.settings = { drive_temp_min: 35, drive_temp_max: 50, pwms: [{ path: pwm.path }], drives: [], monitor_drives: [], drive_limits: {} };
const test = { running: false, paths: [pwm.path], results: { [pwm.path]: { status: "done", start: 90, stop: 70 } }, current: null, stopped_by: "" };
state.status = {
  version: "0.20.0", update: { version: "0.21.0", url: "" }, mode: "running", control_mode: "curve", manual: false, read_only: false, pwm_test: test,
  daemons: {}, fans: { mode: "curve", auto: { speed: null, speeds: {} }, safety: false, safety_reason: "" },
  latest: { time: "2026-12-31T20:45:00+00:00", temps: { "sda X": 41 }, sensors: [], stale: false },
};
const poll = () => {
  renderHeader();
  renderOverview();
  renderFans();
  renderFansState();
  renderPwmTest();
  const nodes = Object.values(byId).flatMap(within).filter((node) => !node.className.startsWith("bar") && node.tagName !== "RECT");
  return [nodes, nodes.reduce((count, node) => count + node.written, 0)];
};
const texts = ["mode", "version", "update-link", "latest-time", "pwmtest-results"].map((id) => { poll(); return $(id).textContent; });
const [nodes, written] = poll();
const [again, now] = poll();
const same = nodes.length === again.length && again.every((node, index) => node === nodes[index]);
pwm.rpm = 910;
state.status.version = "edge-1";
process.stdout.write(JSON.stringify([texts, same, now - written, poll()[1] - now]));
"""
    texts, same, again, changed = run_node(program)
    en = page_texts()
    assert texts[:3] == [en["mode.running"], "v0.20.0", en["footer.update"].replace("{version}", "v0.21.0")]
    assert "2026" in texts[3] and "90" in texts[4]
    assert (same, again) == (True, 0) and changed == 3  # the version, and the speed on two tabs


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_the_editor_of_the_bays_follows_the_map() -> None:
    """Left open, it had the map of before another page changed it, and would save that. What was changed in it stays."""
    program = page_source() + """
const id = (name) => `/dev/disk/by-id/${name}`;
let map = { rows: 1, cols: 2, slots: [id("a"), ""] };
let revision = 0, asked = 0;
const change = (...slots) => { map = { rows: 1, cols: slots.length, slots }; revision += 1; };
globalThis.api = async (method, path, body) => {
  if (path !== "/api/bays") return {};
  if (method === "PUT") change(...body.slots);
  else asked += 1;
  return map;
};
for (const name of ["bay-rows", "bay-cols"]) byId[name] = new PageNode("input");
$("bay-edit").append($("bay-rows"), $("bay-cols"), $("bay-editor"));
state.hardware = { hwmons: [], drives: ["a", "b", "c"].map((name) => ({ name: `sd${name}`, model: name.toUpperCase(), ids: [id(name)] })) };
const selects = () => $("bay-editor").querySelectorAll("select");
const out = [];
const status = async () => {
  state.status = { bays_revision: revision, smart_readings: 0, latest: null };
  followBays();
  await new Promise((resolve) => setTimeout(resolve, 5));
  out.push(selects().map((select) => select.value.split("/").pop()));
};
(async () => {
  await status();  // closed: nothing to draw
  $("bay-edit").open = true;
  drawBayEditor();
  await status();
  change(id("b"), id("a"));
  await status();
  state.labels = { [id("c")]: "Parity" };
  await status();
  out.push(selects()[0].children.map((option) => option.textContent));
  selects()[0].value = id("c");  // chosen, and not saved
  await status();
  change(id("b"), id("a"), "");  // another page saves
  await status();
  state.hardware.drives.splice(0, 1);  // a drive leaves the host, and is deleted
  change(id("b"), "", "");
  await status();
  await saveBays();
  out.push(map.slots);
  await status();
  document.activeElement = { matches: () => true };  // a list is open
  change("", id("c"));
  await status();
  document.activeElement = null;
  await status();
  out.push([asked, $("bay-cols").value, state.bays === map]);
  process.stdout.write(JSON.stringify(out));
})();
"""
    closed, opened, changed, named, options, chosen, kept, deleted, saved, after, in_use, free, last = run_node(program)
    assert (closed, opened, changed, named) == ([], ["a", ""], ["b", "a"], ["b", "a"])
    assert options == ["—", "A · sda", "B · sdb", "Parity · sdc"]
    assert (chosen, kept, deleted) == (["c", "a"], ["c", "a"], ["c", ""])
    assert saved == ["/dev/disk/by-id/c", ""] and after == ["c", ""]
    assert (in_use, free) == (["c", ""], ["", "c"])
    assert last == [6, "2", True]


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_the_security_tab_follows_unless_something_would_be_lost() -> None:
    """Another page made a token: seen within a minute, but not while a password is typed or the recovery codes are shown."""
    program = page_source() + """
let read = 0;
globalThis.loadAuth = () => (read += 1);
const once = ["two-factor-confirm", "recovery", "token-new"].map($);
for (const node of once) node.hidden = true;
const [name, password] = [el("input", { value: "admin" }), el("input", { type: "password" })];
$("tab-security").append(name, password);
const out = [];
const minute = () => {
  followAuth();
  out.push(read);
};
minute();
name.value = "anto";
minute();
name.value = "admin";
password.value = "x";
minute();
password.value = "";
document.activeElement = password;
minute();
document.activeElement = null;
minute();
for (const node of once) {
  node.hidden = false;
  minute();
  node.hidden = true;
}
minute();
process.stdout.write(JSON.stringify(out));
"""
    assert run_node(program) == [1, 1, 1, 1, 2, 2, 2, 2, 3]


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_a_drive_is_archived_once_whatever_is_tapped() -> None:
    """The answer waits for settings that are being saved: a second tap would be told that there is no such drive."""
    program = page_source() + """
const asked = [], banners = [];
let end;
globalThis.api = (method, path) => {
  if (method === "GET") return Promise.resolve({ settings: {}, revision: 1 });
  asked.push(path);
  return new Promise((resolve, reject) => { end = { resolve, reject }; });
};
globalThis.loadSettings = globalThis.loadBays = globalThis.loadSmart = async () => {};
globalThis.renderSettings = () => {};
globalThis.alertBanner = (text) => banners.push(text);
const settle = () => new Promise((resolve) => setTimeout(resolve, 5));
const press = (button) => { if (!button.disabled) button.listeners.click({ target: button }); };
const buttonsOf = (box) => [box, ...box.children].flatMap((node) => (node.className === "actions" ? node.children : node === box ? [] : buttonsOf(node)));
(async () => {
  const out = [];
  const gone = { status: "ok", missing: true, archived: 1 };
  state.settings = { drives: [], monitor_drives: ["/dev/a"] };
  for (const box of [smartCard("/dev/a", gone), archivedRow("/dev/b", gone)]) {
    const [keep, remove] = buttonsOf(box);
    press(keep); press(keep); press(remove); press(remove);
    out.push([keep.disabled, remove.disabled]);
    end.reject(Object.assign(new Error("busy"), { data: { error: "busy" } }));
    await settle();
    out.push([keep.disabled, remove.disabled]);
    press(remove); press(remove); press(remove);  // one tap to say it, one to confirm it
    out.push([keep.disabled, remove.disabled]);
    end.resolve({});
    await settle();
  }
  process.stdout.write(JSON.stringify([asked, out, banners.length]));
})();
"""
    asked, out, banners = run_node(program)
    assert asked == [f"/api/drives/{action}" for action in ("archive", "delete", "restore", "delete")]
    assert out == [[True, True], [False, False], [True, True]] * 2 and banners == 2


@pytest.mark.skipif(NODE is None, reason="node is not installed")
@pytest.mark.parametrize(
    ("lang", "windows"),
    [
        ("en", ["1 hour", "6 hours", "24 hours", "7 days", "30 days", "90 days", "1 year"]),
        ("it", ["1 ora", "6 ore", "24 ore", "7 giorni", "30 giorni", "90 giorni", "1 anno"]),
        ("ru", ["1 час", "6 часов", "24 часа", "7 дней", "30 дней", "90 дней", "1 год"]),
    ],
)
def test_the_windows_of_the_charts_are_in_words(lang: str, windows: list[str]) -> None:
    """The History tab names its windows in the language of the page, with the right plural."""
    page = (STATIC / "index.html").read_text(encoding="utf-8")
    select = re.search(r'<select id="history-hours".*?</select>', page, re.DOTALL)
    assert select is not None
    options = [{"value": value} for value in re.findall(r'<option value="(\d+)"', select.group(0))]
    program = language_source(lang) + function_source("app.js", "fmtUnit") + function_source("history.js", "renderWindows")
    program += f"""
const options = {json.dumps(options)};
globalThis.$ = () => ({{ options }});
renderWindows();
process.stdout.write(JSON.stringify(options.map((option) => option.textContent)));
"""
    assert run_node(program) == windows


@pytest.mark.skipif(NODE is None, reason="node is not installed")
@pytest.mark.parametrize(
    ("lang", "tests", "factors"),
    [
        (
            "en",
            [
                "Short · Passed · 20960 hours",
                "Long · Failed · Completed: read failure · 1 hour",
                "Long · Interrupted · Aborted: Self-test command · 0 hours",
                "Long · Failed · Failed in first segment · 21000 hours",
                "Short · Passed · 5 hours",
                "Conveyance offline · Running · Self-test routine in progress",
                "Unknown status (0x9)",
                "Failed",
            ],
            ["3.5 inches", "< 1.8 inches", "M.2", None],
        ),
        (
            "it",
            [
                "Breve · Superato · 20960 ore",
                "Lungo · Fallito · Completed: read failure · 1 ora",
                "Lungo · Interrotto · Aborted: Self-test command · 0 ore",
                "Lungo · Fallito · Failed in first segment · 21000 ore",
                "Breve · Superato · 5 ore",
                "Conveyance offline · In corso · Self-test routine in progress",
                "Unknown status (0x9)",
                "Fallito",
            ],
            ["3,5 pollici", "< 1,8 pollici", "M.2", None],
        ),
    ],
)
def test_what_smartctl_says_is_translated(lang: str, tests: list[str], factors: list[str | None]) -> None:
    """The self-test and the form factor of a drive are in the language of the page; what is not known stays as it is."""
    names = (
        ("app.js", "fmtUnit"),
        ("drives.js", "selftestResult"),
        ("drives.js", "selftestText"),
        ("drives.js", "formFactorText"),
    )
    program = language_source(lang) + "".join(function_source(script, name) for script, name in names)
    program += """
const present = (value) => value !== undefined && value !== null && value !== "";
const tests = [
  { type: "Short offline", result: "Completed without error", passed: true, hours: 20960 },
  { type: "Extended captive", result: "Completed: read failure", passed: false, hours: 1 },
  { type: "Extended", result: "Aborted: Self-test command", passed: null, hours: 0 },
  { type: "Background long", result: "Failed in first segment", passed: false, hours: 21000 },
  { type: "Foreground short", result: "Completed", passed: true, hours: 5 },
  { type: "Conveyance offline", result: "Self-test routine in progress", passed: null, hours: null },
  { type: "", result: "Unknown status (0x9)", passed: null },
  { passed: false },
];
const factors = ["3.5 inches", "< 1.8 inches", "M.2", undefined];
process.stdout.write(JSON.stringify([tests.map(selftestText), factors.map(formFactorText)]));
"""
    assert run_node(program) == [tests, factors]


@pytest.mark.skipif(NODE is None, reason="node is not installed")
@pytest.mark.parametrize(
    ("lang", "shown", "alert"),
    [
        (
            "en",
            ["48.3 °C", "–", "1249.5", "4.0 TB", "16 TB", "47.5°", "47°", "1068", "812 RPM", "61.5 %", "1.4 %", "×28.3"],
            "sda 4.0 is at 48.5 °C, at or above the maximum of 48 °C. (HFC-304)",
        ),
        (
            "it",
            ["48,3 °C", "–", "1249,5", "4,0 TB", "16 TB", "47,5°", "47°", "1068", "812 RPM", "61,5 %", "1,4 %", "×28,3"],
            "sda 4.0 è a 48,5 °C: ha raggiunto o superato la temperatura massima di 48 °C. (HFC-304)",
        ),
        (
            "de",
            ["48,3 °C", "–", "1249,5", "4,0 TB", "16 TB", "47,5°", "47°", "1068", "812 U/min", "61,5 %", "1,4 %", "×28,3"],
            None,
        ),
    ],
)
def test_numbers_are_written_as_the_language_does(lang: str, shown: list[str], alert: str | None) -> None:
    """Every number of the page has the decimal sign of its language and no thousands sign, those of the alerts too."""
    names = (
        *(("app.js", name) for name in ("ltr", "fmtNumber", "fmtTemp", "fmtRpm", "fmtBytes", "alertText")),
        ("history.js", "fmtValue"),
        *(("drives.js", name) for name in ("fmtChance", "fmtAfr", "fmtRatio")),
    )
    program = language_source(lang) + "".join(function_source(script, name) for script, name in names)
    program += """
globalThis.document = { documentElement: { dir: "ltr" } };
const shown = [fmtTemp(48.25), fmtTemp(null), fmtNumber(1249.5), fmtBytes(4e12), fmtBytes(16e12), fmtValue(47.46, "°"), fmtValue(47, "°"), fmtValue(1067.5, "")];
shown.push(fmtRpm(812), fmtChance(0.615), fmtAfr(0.014), fmtRatio(28.3));
const alert = alertText({ kind: "drive_hot", params: { drive: "sda 4.0", temp: "48.5", max: "48" } });
process.stdout.write(JSON.stringify([shown, alert]));
"""
    numbers, text = run_node(program)
    assert numbers == shown
    assert alert is None or text == alert


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_the_messages_know_the_decimal_sign_of_each_language() -> None:
    """DECIMAL_COMMA (the notifications) holds the languages that the browser writes with a comma (the page)."""
    comma = set()
    for lang in NOTIFY_LANGUAGES:
        program = language_source(lang) + function_source("app.js", "fmtNumber")
        if run_node(program + "process.stdout.write(JSON.stringify(fmtNumber(48.5)));") == "48,5":
            comma.add(lang)
    assert comma == DECIMAL_COMMA


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_a_value_keeps_its_direction_in_arabic() -> None:
    """In a right-to-left text each value is isolated, or a path would show its first slash at the other end."""
    call = 'process.stdout.write(JSON.stringify(t("check.pwm_not_writable", { path: "/sys/x/pwm1" })));'
    assert "\u2068/sys/x/pwm1\u2069" in run_node(language_source("ar") + call)
    assert run_node(language_source("en") + call).startswith("/sys/x/pwm1 cannot be written")


@pytest.mark.skipif(NODE is None, reason="needs node")
def test_the_card_of_a_drive_that_is_gone() -> None:
    """It keeps the last data the drive gave, but never their "OK": the badge says that it is not there."""
    program = language_source("en") + function_source("drives.js", "cardState")
    program += """
const cards = [{ status: "ok" }, { status: "ok", missing: true }, { status: "failing", missing: true }, { status: "warning" }, {}];
console.log(JSON.stringify(cards.map((data) => Object.values(cardState(data)))));
"""
    gone = ["error", "Not found"]
    assert run_node(program) == [["ok", "OK"], gone, gone, ["warning", "Warning"], ["error", "Not readable"]]


# Nine drives at 21:45, with the SMART data of 18:00: what hddfancontrol has just measured is not what SMART said then. Two
# are only monitored, and nothing else measures them; one is gone; one has a by-path name, which the page does not know; the
# last has given no temperature to anybody.
NINE_DRIVES = """
const id = (name) => `/dev/disk/by-id/${name}`;
const byPath = "/dev/disk/by-path/pci-0000:00:17.0-ata-3";
const smart = {
  [id("awake")]: { temperature: 55, attributes: [{ id: 194, name: "Temperature_Celsius", value: 97, worst: 85, thresh: 0, raw: "55" }] },
  [id("cold")]: { temperature: 44 },
  [id("in-standby")]: { temperature: 44 },
  [id("no-smart-temperature")]: {},
  [id("monitored")]: { temperature: 41 },
  [id("monitored-in-standby")]: { temperature: 40, asleep: true },
  [id("gone")]: { temperature: 39, missing: true },
  [byPath]: { temperature: 38 },
  [id("no-temperature")]: { status: "error" },
};
const TIME = 1798736400;
for (const data of Object.values(smart)) Object.assign(data, { status: data.status || "ok", time: TIME });
const here = Object.keys(smart).filter((device) => !smart[device].missing && device !== byPath);
state.hardware = { hwmons: [], drives: here.map((device, index) => ({ name: `sd${"abcdefg"[index]}`, model: "X", ids: [device], rotational: true })) };
state.settings = { drives: here.slice(0, 4), drive_temp_min: 35, drive_temp_max: 50, drive_limits: {} };
const measured = (temps) => ({ latest: temps && { time: "2026-12-31T20:45:00+00:00", temps }, smart_refreshing: false, smart_readings: 1 });
const now = { "sda X": 45, "sdb X": 0, "sdc X": null, "sdd X": 36, "coretemp.0/1": 37 };
state.status = measured(now);
const cardOf = (device) => $("smart-list").children.find((card) => card.children[0].children[0].attributes.title === device);
// The temperature of a card and its colour; null when it has none, or does not show it.
const said = (device) => {
  const fact = cardOf(device).querySelectorAll(".fact").find((node) => !node.hidden && node.childNodes[0].textContent === "Temperature");
  return fact ? [fact.lastChild.textContent, fact.className.replace("fact", "").trim()] : null;
};
const all = () => Object.fromEntries(Object.keys(smart).map((device) => [device.split("/").pop(), said(device)]));
"""


@pytest.mark.skipif(NODE is None, reason="needs node")
def test_the_card_of_a_drive_has_the_temperature_of_now() -> None:
    """That of the overview. One of a SMART reading, hours old, is there only where nothing else is, and says so."""
    program = page_source() + NINE_DRIVES
    program += """
renderSmart(smart);
const out = [all()];
state.bays = { rows: 1, cols: here.length, slots: here };
renderBays();
out.push($("bay-map").children.map((tile, index) => [tile.querySelector(".bay-temp").textContent, (said(here[index]) || ["—"])[0]]));
state.status = measured(null);  // hddfancontrol has not measured yet, or does not run
renderSmart(smart);
out.push(all());
process.stdout.write(JSON.stringify(out));
"""
    cards, bays, unmeasured = run_node(program)
    asleep = ["asleep", "asleep"]
    never_measured = {
        "monitored": ["41.0 °C · SMART", ""],
        "monitored-in-standby": asleep,
        "gone": None,
        "pci-0000:00:17.0-ata-3": ["38.0 °C · SMART", ""],
        "no-temperature": None,
    }
    assert cards == {
        "awake": ["45.0 °C", "warm"],  # 55 and red, in the SMART data
        "cold": ["0.0 °C", "cool"],
        "in-standby": asleep,
        "no-smart-temperature": ["36.0 °C", "mild"],
        **never_measured,
    }
    assert len(bays) == 7 and all(tile == card for tile, card in bays)
    assert unmeasured == {
        "awake": ["55.0 °C · SMART", ""],
        "cold": ["44.0 °C · SMART", ""],
        "in-standby": ["44.0 °C · SMART", ""],
        "no-smart-temperature": None,
        **never_measured,
    }


@pytest.mark.skipif(NODE is None, reason="needs node")
def test_the_temperatures_of_the_cards_follow_the_polls() -> None:
    """In place, and only what changed: a card drawn anew would lose the focus and a text that is selected."""
    program = page_source() + NINE_DRIVES
    program += """
for (const name of ["renderHeader", "renderBanners", "renderOverview", "renderFansState", "followBays", "wizardOnStatus", "followScan", "followSettings", "loadSmart"]) {
  globalThis[name] = () => {};
}
const within = (node) => [node, ...node.children.flatMap(within)];
const nodes = () => within($("smart-list"));
const written = () => nodes().reduce((count, node) => count + node.written, 0);
const poll = async (temps) => {
  const [before, count] = [nodes(), written()];
  globalThis.api = async () => measured(temps);
  await pollStatus();
  const after = nodes();
  return [all(), after.length === before.length && after.every((node, index) => node === before[index]), written() - count];
};
(async () => {
  state.tab = "smart";
  renderSmart(smart);
  const later = { "sda X": 50, "sdb X": null, "sdc X": 41, "sdg X": 30 };  // the last one is measured now, too
  const out = [await poll(now), await poll(later), await poll(later)];
  state.tab = "fans";
  out.push(await poll(now));
  showTab("smart");  // what the page has, at once: the cards are asked for again, and that can take a while
  out.push([all()]);
  state.status = { ...measured(now), latest: { ...measured(now).latest, stale: true } };  // nobody measures any more
  renderSmartTemps();
  out.push([all()]);
  process.stdout.write(JSON.stringify(out));
})();
"""
    first, second, again, hidden, shown, old = run_node(program)
    assert (first[1], first[2]) == (True, 0)
    assert {name: said for name, said in second[0].items() if said != first[0][name]} == {
        "awake": ["50.0 °C", "hot"],
        "cold": ["asleep", "asleep"],
        "in-standby": ["41.0 °C", "mild"],
        "no-smart-temperature": None,  # its line of the log has gone
        "no-temperature": ["30.0 °C", "cool"],
    }
    assert second[1] is True and second[2] == 5 and again == [second[0], True, 0]
    assert hidden == [second[0], True, 0] and shown == [first[0]]
    # What SMART said last, with its mark and no colour, or nothing.
    assert old[0]["awake"] == ["55.0 °C · SMART", ""] and old[0]["no-smart-temperature"] is None
    assert all(said is None or said[0] == "asleep" or said[0].endswith(" · SMART") for said in old[0].values())


@pytest.mark.skipif(NODE is None, reason="needs node")
def test_the_attributes_of_a_drive_say_when_they_were_read() -> None:
    """Among them there is a temperature, the one of that time."""
    program = page_source() + NINE_DRIVES
    program += """
let opened;
globalThis.openDetails = (title, body) => { opened = body; };
globalThis.loadTrendOf = () => {};
renderSmart(smart);
cardOf(id("awake")).querySelector(".details-open").listeners.click();
const at = opened.children.findIndex((node) => node.textContent === t("smart.attributes"));
process.stdout.write(JSON.stringify([opened.children[at + 1].textContent, t("smart.updated", { time: fmtTime(TIME) }), opened.children[at + 2].textContent]));
"""
    when, expected, table = run_node(program)
    assert when == expected and "Temperature_Celsius" in table


@pytest.mark.skipif(NODE is None, reason="needs node")
def test_a_bar_is_as_long_as_its_value() -> None:
    """In percent of the bar, whatever its width: a drawing stretched to that width had a point at its round end."""
    program = function_source("app.js", "bar") + """
globalThis.svg = (tag, attrs) => ({ tag, attrs, children: [], append(...nodes) { this.children.push(...nodes); } });
const out = [0.432, 1.7, 0, -1].map((part) => { const node = bar(part, "warm"); return [node.attrs, node.children.map((fill) => fill.attrs)]; });
process.stdout.write(JSON.stringify(out));
"""
    box = {"class": "bar warm", "aria-hidden": "true"}
    fills = [[{"class": "fill", "width": width, "height": "100%", "rx": 4}] for width in ("43.2%", "100.0%")]
    assert run_node(program) == [[box, fills[0]], [box, fills[1]], [box, []], [box, []]]


@pytest.mark.skipif(NODE is None, reason="needs node")
def test_a_slider_is_there_only_while_it_can_be_moved() -> None:
    """In manual control, but not at full speed for safety, nor for an output only shown; otherwise a bar shows the speed."""
    names = (("i18n.js", "say"), ("app.js", "setText"), ("app.js", "allPwms"), ("app.js", "pwmChoices"))
    names += (("fans.js", "renderFansState"), ("fans.js", "showSlider"))
    program = written_source() + "".join(function_source(script, name) for script, name in names) + """
const range = { disabled: false, hidden: false };
const bar = { toggleAttribute: (name, on) => { bar[name] = on; } };
const line = { dataset: { path: "pwm1" }, querySelector: (selector) => (selector === ".bar" ? bar : range) };
const nodes = {};
globalThis.$ = (id) => (nodes[id] ||= {});
globalThis.t = (key) => key;
globalThis.document = { querySelectorAll: () => [line] };
globalThis.state = { hardware: { drives: [] } };
const out = [[false, false], [true, false], [true, true], [true, false, true]].map(([manual, safety, read_only = false]) => {
  state.hardware.hwmons = [{ name: "nct6687", pwms: [{ path: "pwm1", read_only }] }];
  state.status = { manual, mode: manual ? "manual" : "running", read_only: false, fans: { safety, safety_reason: "" }, pwm_test: { running: false } };
  renderFansState();
  return [range.disabled, range.hidden, bar.hidden];
});
process.stdout.write(JSON.stringify(out));
"""
    assert run_node(program) == [[True, True, False], [False, False, True], [True, True, False], [True, True, False]]


@pytest.mark.skipif(NODE is None, reason="needs node")
def test_the_settings_go_back_only_from_saved_ones() -> None:
    """The button is there with a settings.json, a broken one too: deleting it is a way out. Without one there is nothing to undo."""
    program = function_source("settings.js", "settingsSaved") + """
const out = [["file", null], ["environment", null], ["environment", { settings_error: "bad" }], ["environment", { settings_error: "" }]].map(
  ([settingsSource, status]) => { globalThis.state = { settingsSource, status }; return settingsSaved(); },
);
process.stdout.write(JSON.stringify(out));
"""
    assert run_node(program) == [True, False, True, False]


@pytest.mark.skipif(NODE is None, reason="needs node")
def test_the_results_of_a_pwm_test_show_once_there_are_some() -> None:
    """Before the first test there is no empty table, with a button that does nothing."""
    names = (("i18n.js", "say"), ("app.js", "setText"), ("fans.js", "testFailures"), ("fans.js", "renderPwmTest"))
    program = written_source() + "".join(function_source(script, name) for script, name in names) + """
const nodes = {};
globalThis.$ = (id) => (nodes[id] ||= {});
globalThis.putNodes = () => {};
globalThis.t = globalThis.pwmLabel = (text) => text;
globalThis.headRow = globalThis.row = () => ({});
globalThis.pwmChoices = () => [{ path: "pwm1" }];
const none = { running: false, paths: [], results: {}, current: null, stopped_by: "" };
const out = [none, { ...none, running: true, paths: ["pwm1"] }, { ...none, paths: ["pwm1"], results: { pwm1: { status: "done", start: 90, stop: 70 } } }].map((test) => {
  globalThis.state = { status: { read_only: false, pwm_test: test } };
  renderPwmTest();
  return [$("pwmtest-results-card").hidden, $("pwmtest-use").disabled];
});
process.stdout.write(JSON.stringify(out));
"""
    assert run_node(program) == [[True, True], [False, True], [False, False]]


@pytest.mark.skipif(NODE is None, reason="needs node")
def test_the_risk_of_a_drive_in_words() -> None:
    """The rate, how it compares, and the chance that a hard drive still works, each under its time; an SSD has its years of wear."""
    program = language_source("en") + "".join(
        function_source(script, name)
        for script, name in (
            ("app.js", "ltr"),
            ("app.js", "fmtNumber"),
            ("app.js", "fmtUnit"),
            ("drives.js", "fmtAfr"),
            ("drives.js", "fmtChance"),
            ("drives.js", "riskText"),
            ("drives.js", "riskVersus"),
            ("drives.js", "survivalFact"),
            ("drives.js", "lifeText"),
        )
    )
    program += """
globalThis.document = { documentElement: { dir: "ltr" } };
const WARNING_BAND = 4;
const words = (node) => (typeof node === "string" ? node : [node.text || "", ...node.children.map(words)].filter((text) => text.length).flat());
globalThis.el = (tag, attrs, ...children) => ({ text: attrs.text, children });
const both = (data, health) => [riskText(data, health), riskVersus(data, health)];
process.stdout.write(JSON.stringify([
  both({ status: "ok" }, { afr: 0.0136, times: 1, band: 0 }),
  both({ status: "warning" }, { afr: 0.05, times: 3.7, band: 2 }),
  both({ status: "failing" }, { afr: 0.4, times: 30, band: 6 }),
  both({ status: "ok" }, { afr: null, band: 0 }),
  words(survivalFact({ survival: [[1, 0.986], [3, 0.96], [5, 0.0934]] })),
  [lifeText({ years: [11.3, 11.3] }), lifeText({ years: [2, 4.5] }), lifeText({ years: [0, 0] })],
]));
"""
    assert run_node(program) == [
        ["1.4 % a year", "like an average drive"],
        ["5.0 % a year", "3.7× an average drive"],
        ["Replace it soon", ""],
        ["No warning from the drive", ""],
        ["Chance it is still working", "1 year", "98.6 %", "3 years", "96.0 %", "5 years", "9 %"],
        ["about 11.3 years", "2.0–4.5 years", "Rated wear used up"],
    ]


@pytest.mark.skipif(NODE is None, reason="needs node")
def test_the_qr_code_of_the_page_is_that_of_the_server() -> None:
    """Every module where it belongs, dark on white, with the white edge of 4 modules that a reader needs."""
    rows = matrix(
        "otpauth://totp/hddfancontrol%3Aadmin%40nas.lan?secret=JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP&issuer=hddfancontrol"
    )
    program = f"""
const t = (key) => key;
const svg = (tag, attrs = {{}}) => ({{ tag, attrs, children: [], append(...nodes) {{ this.children.push(...nodes); }} }});
{function_source("security.js", "qrCode")}
process.stdout.write(JSON.stringify(qrCode({json.dumps(rows)})));
"""
    node = run_node(program)
    size = len(rows) + 8
    back, front = node["children"]
    assert node["attrs"]["viewBox"] == f"0 0 {size} {size}" and node["attrs"]["aria-label"] == "two_factor.qr"
    assert back["attrs"] == {"width": size, "height": size, "fill": "#ffffff"} and front["attrs"]["fill"] == "#000000"
    drawn = [["0"] * size for _ in range(size)]
    runs = re.findall(r"M(\d+) (\d+)h(\d+)v1h-(\d+)z", front["attrs"]["d"])
    for x, y, length, back_again in runs:
        assert length == back_again
        for i in range(int(length)):
            drawn[int(y)][int(x) + i] = "1"
    assert "".join(f"M{x} {y}h{n}v1h-{m}z" for x, y, n, m in runs) == front["attrs"]["d"]
    assert ["".join(row[4:-4]) for row in drawn[4:-4]] == rows and not any("1" in row for row in (*drawn[:4], *drawn[-4:]))


@pytest.mark.skipif(NODE is None, reason="needs node")
@pytest.mark.parametrize("encrypted", [True, False])
def test_the_secret_is_copied_without_its_spaces(encrypted: bool) -> None:
    """They are there to be read, and an app may not take them. Over plain HTTP, without a clipboard, it gets selected."""
    program = f"""
const t = (key) => key, copied = [], selected = [];
const nodes = {{ "two-factor-secret": {{ textContent: "ABCD EFGH IJ" }}, "two-factor-result": {{ textContent: "wrong", className: "small error" }} }};
const $ = (id) => nodes[id];
const navigator = {"{ clipboard: { writeText: async (text) => { copied.push(text); } } }" if encrypted else "{}"};
const document = {{ createRange: () => ({{ selectNodeContents: (node) => selected.push(node.textContent) }}) }};
const getSelection = () => ({{ removeAllRanges() {{}}, addRange() {{}} }});
{function_source("app.js", "copyText")}
{function_source("security.js", "copySecret")}
copySecret().then(() => process.stdout.write(JSON.stringify([copied, selected, nodes["two-factor-result"]])));
"""
    copied, selected, result = run_node(program)
    assert (copied, selected) == ((["ABCDEFGHIJ"], []) if encrypted else ([], ["ABCD EFGH IJ"]))
    # Under a wrong code of before, whose red does not stay.
    assert result == {"textContent": "support.copied" if encrypted else "support.select", "className": "small ok"}


@pytest.mark.skipif(NODE is None, reason="needs node")
def test_what_makes_the_two_factor_login_useless_is_told() -> None:
    """A clock that is wrong, for which no code would be right, and a page that is not encrypted."""
    program = f"""
const t = (key, params = {{}}) => key + JSON.stringify(params);
let location = {{ hostname: "nas.lan", protocol: "https:" }};
{function_source("security.js", "twoFactorWarning")}
const now = Date.now() / 1000;
const seen = [twoFactorWarning(now + 5), twoFactorWarning(now - 90)];
location = {{ hostname: "nas.lan", protocol: "http:" }};
seen.push(twoFactorWarning(now));
location = {{ hostname: "127.0.0.1", protocol: "http:" }};
seen.push(twoFactorWarning(now));
process.stdout.write(JSON.stringify(seen));
"""
    assert run_node(program) == ["", 'two_factor.clock{"seconds":90}', "two_factor.plain_http{}", ""]
