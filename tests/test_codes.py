"""Every problem has a code, the same wherever it is told, and docs/errors.md explains each of them."""

from __future__ import annotations

import ast
import json
import re
from collections.abc import Iterator
from pathlib import Path

import pytest

from hddfancontrol_webui import (
    alerts,
    auth,
    const,
    fancontrol,
    gateway,
    labels,
    monitor,
    sensors,
    smart,
    supervisor,
    twofactor,
    watchdog,
)
from hddfancontrol_webui.alerts import render
from hddfancontrol_webui.checks import MESSAGES, message
from hddfancontrol_webui.codes import CODES, code_of, with_code
from hddfancontrol_webui.httputil import error_body

ROOT = Path(__file__).parents[1]
PACKAGE = ROOT / "hddfancontrol_webui"
TEXTS = json.loads((PACKAGE / "static/i18n/en.json").read_text(encoding="utf-8"))
ERRORS = (ROOT / "docs/errors.md").read_text(encoding="utf-8")
# What it says of each code: a section with two paragraphs, what has happened and what to do.
SECTIONS = [
    (int(code), said.strip().split("\n\n"))
    for code, said in re.findall(r"^### HFC-(\d{3})$(.*?)(?=^#|\Z)", ERRORS, re.MULTILINE | re.DOTALL)
]
# The texts of these groups are all about a problem, but for those named here.
PROBLEMS = (
    "error.",
    "check.",
    "smart.warn.",
    "pwmtest.reason_",
    "pwmtest.stopped_",
    "alert.",
    "banner.",
    "fans.safety",
    "bmc.",
)
NO_PROBLEMS = {
    *(f"alert.{text}" for text in ("over", "still", "held", "test", "acknowledge", "unacknowledge")),
    *(f"alert.{text}" for text in ("hidden", "hidden_one", "show_hidden", "hide_hidden")),
    "alert.smart_warning",  # it is made of the smart.warn. texts, each with its code
    *(f"banner.{text}" for text in ("scanning", "truenas_hint", "waiting")),
    *(f"bmc.{text}" for text in ("fans", "auto", "manual", "read_only", "waiting")),
}

# Those of the experimental image: explained here, since the links of its page lead to the page of this branch.
EXPERIMENTAL = set(range(241, 251))

# The numbers that docs/errors.md says in words or in another unit, each with the constant that it comes from.
NUMBERS = [
    (117, "5 minutes", sensors.RUN_TIMEOUT, 300),
    (201, "every minute", const.PLACE_PERIOD, 60),
    (203, "two minutes", monitor.FAN_STALL_SECONDS, 120),
    (204, "15 %", monitor.WEAR_DROP, 0.15),
    (204, "first week", monitor.WEAR_WINDOW, 7 * 86400),
    (214, "30 seconds", watchdog.PATIENCE_S, 30),
    (216, "two minutes", const.MANUAL_IDLE_TIMEOUT, 120),
    (224, "10 minutes", supervisor.PWM_TEST_MAX_S, 600),
    (225, "65 °C", fancontrol.DRIVE_CEILING, 65),
    (225, "80 °C for NVMe", fancontrol.NVME_CEILING, 80),
    (430, "90 %", smart.WEAR_WARNING, 90),
    (518, "40 characters", labels.MAX_LABEL_LENGTH, 40),
    (518, "500 names", labels.MAX_LABELS, 500),
    (702, "Ten wrong", gateway.LOGIN_MAX_FAILURES, 10),
    (702, "15 minutes", gateway.LOGIN_WINDOW, 900),
    (702, "a hundred", gateway.LOGIN_MAX_GLOBAL, 100),
    (704, "at least 8 characters", auth.MIN_PASSWORD_LENGTH, 8),
    (705, "7 days", auth.SESSION_LIFETIME, 7 * 86400),
    (705, "12 hours", auth.SESSION_IDLE, 12 * 3600),
    (712, "A hundred wrong codes", twofactor.MAX_FAILURES, 100),
    (713, "15 minutes", gateway.RESET_S, 900),
    (801, "for a day", alerts.GIVE_UP_S, 86400),
    (806, "100 messages", alerts.QUEUE_SIZE, 100),
]


def lines_of_the_log() -> Iterator[tuple[str, str]]:
    """Where the program writes a line of its log or an error, and its text: {} stands for a value."""

    def text(node: ast.AST) -> str:
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return node.value
        if isinstance(node, ast.JoinedStr):
            return "".join(map(text, node.values))
        if isinstance(node, ast.BinOp):
            return text(node.left) + text(node.right)
        if isinstance(node, ast.IfExp):
            return text(node.body) + text(node.orelse)
        return "{}"

    for path in sorted(PACKAGE.glob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Call) and node.args:
                name = getattr(node.func, "attr", getattr(node.func, "id", ""))
                said = " ".join(map(text, node.args))
                # _LOGGER.error(…), log("WARNING: …") and what a line of a refusal begins with.
                serious = name in ("error", "warning", "critical", "exception") or re.match(
                    r"(?:\{\} )?(?:WARNING|ERROR): ", said
                )
                if serious or (
                    name in ("log", "_log", "add", "write") and re.match(r"(?:\{\} )?(?:Cannot|Wrong|Refused) ", said)
                ):
                    yield f"{path.name}:{node.lineno}", said


def test_every_text_about_a_problem_has_a_code() -> None:
    """One that is added without a code, or a code for a text that is gone, is noticed here."""
    assert {key for key in TEXTS if key.startswith(PROBLEMS)} - NO_PROBLEMS <= set(CODES)
    assert not NO_PROBLEMS & set(CODES) and NO_PROBLEMS <= set(TEXTS) and set(CODES) <= set(TEXTS)


def test_every_line_of_the_log_about_a_problem_has_a_code() -> None:
    """The lines of the startup checks have those of their texts, and the one of a port that cannot be opened brings its own."""
    lines = dict(lines_of_the_log())
    bare = [(where, said) for where, said in lines.items() if not re.search(r"HFC-\d{3}", said)]
    assert [said for _, said in bare] == ["{} WARNING: {}", "WARNING: startup check: {}", "ERROR: {}"], bare
    assert len(lines) > 90


def test_every_code_is_explained_once() -> None:
    """With a title that the links of the page lead to; a code that nobody uses any more is explained no more."""
    explained = [code for code, _ in SECTIONS]
    written = {int(number) for path in PACKAGE.glob("*.py") for number in re.findall(r"HFC-(\d{3})", path.read_text("utf-8"))}
    example = int(re.findall(r"HFC-(\d{3})", (PACKAGE / "codes.py").read_text("utf-8"))[0])
    used = written | set(CODES.values())
    assert explained == sorted(set(explained)) and set(explained) == used | EXPERIMENTAL and example in explained
    assert {int(number) for number in re.findall(r"HFC-(\d{3})", ERRORS)} == set(explained)  # and it names no other
    # One that looks like an answer of HTTP would be taken for it.
    assert not {400, 401, 403, 404, 405, 409, 429, 500, 502, 503, 504} & set(explained)
    for code, said in SECTIONS:
        assert len(said) == 2 and said[1].startswith("**What to do:** ") and "What to do" not in said[0], code


@pytest.mark.parametrize(("code", "said", "constant", "value"), NUMBERS)
def test_the_page_of_the_codes_says_the_numbers_of_the_program(code: int, said: str, constant: float, value: float) -> None:
    """When a constant changes, its words there are to change with it."""
    assert said in " ".join(" ".join(dict(SECTIONS)[code]).split()) and constant == value


def test_the_page_of_the_codes_names_what_is_there() -> None:
    """The buttons and the tabs have the names of the page, and every link leads somewhere."""
    sections = " ".join(" ".join(paragraph for _, said in SECTIONS for paragraph in said).split())
    named = {name for bold in re.findall(r"\*\*([^*]+)\*\*", sections) for name in bold.split(" → ")}
    others = {"What to do:", "Privileged"}  # the second paragraph, and a field of the TrueNAS app
    assert named - others <= set(TEXTS.values())
    safe = dict(re.findall(r"^const SAFE_(START|STOP) = (\d+);", (PACKAGE / "static/app.js").read_text("utf-8"), re.MULTILINE))
    assert set(re.findall(r"start (\d+), stop (\d+)", sections)) == {(safe["START"], safe["STOP"])}
    # A code that a section names is a link to the section of that one.
    codes = re.findall(r"\[(?:HFC-)?(\d{3})\]\(#hfc-(\d{3})\)", sections)
    assert codes and all(shown == target for shown, target in codes)
    assert "HFC-" not in re.sub(r"\[HFC-\d{3}\]", "", sections)
    for link in re.findall(r"\]\((?!https:)([^)#]*)#([^)]+)\)", ERRORS):
        text = ((ROOT / "docs" / link[0]) if link[0] else ROOT / "docs/errors.md").read_text(encoding="utf-8")
        titles = [
            re.sub(r"[^\w\- ]", "", title.lower()).replace(" ", "-") for title in re.findall(r"^#+ (.+)$", text, re.MULTILINE)
        ]
        assert link[1] in titles, link


@pytest.mark.parametrize(("code", "texts"), [(201, 2), (207, 3), (517, 4)])
def test_the_texts_of_one_problem_have_one_code(code: int, texts: int) -> None:
    """The banner, the alert and the error of the API: whoever looks it up finds the same thing."""
    assert list(CODES.values()).count(code) == texts


def test_the_same_code_wherever_a_problem_is_told() -> None:
    """In a notification, in any language, in the log and in an answer of the API; a text about no problem has none."""
    assert render("en", "alert.smart_failing", {"drive": "sda"}).endswith("replace it. (HFC-410)")
    assert render("ja", "alert.smart_failing", {"drive": "sda"}).endswith(" (HFC-410)")
    both = render("en", "alert.smart_warning", {"drive": "sda", "warnings": ["crc_errors", "worn_out"]})
    assert re.findall(r"HFC-\d{3}", both) == ["HFC-427", "HFC-430"]
    assert "HFC" not in render("en", "alert.test", {})
    assert message({"code": "not_root", "params": {"uid": "1000"}}).endswith(" (HFC-101)")
    assert all(code_of(f"check.{code}") for code in MESSAGES)
    assert error_body("busy") == {"error": "busy", "ref": "HFC-217", "problems": []}
    assert error_body("nobody_knows")["ref"] == "" and with_code("tab.logs", "Logs") == "Logs"
