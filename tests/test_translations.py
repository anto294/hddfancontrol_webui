"""Every language has every key and placeholder, and every key used exists."""

from __future__ import annotations

import json
import re
from pathlib import Path

from hddfancontrol_webui import drivedb
from hddfancontrol_webui.alerts import KINDS
from hddfancontrol_webui.fancontrol import DRIVE_CEILING, NVME_CEILING
from hddfancontrol_webui.settings import NOTIFY_LANGUAGES
from hddfancontrol_webui.supervisor import _TEST_REASONS

STATIC = Path(__file__).parent.parent / "hddfancontrol_webui" / "static"
PLACEHOLDER = re.compile(r"\{(\w+)\}")


def load(lang: str) -> dict[str, str]:
    """Read a translation file."""
    data: dict[str, str] = json.loads((STATIC / "i18n" / f"{lang}.json").read_text(encoding="utf-8"))
    return data


def test_languages_match() -> None:
    """Every language has the same keys and placeholders as English, and is offered everywhere."""
    en = load("en")
    languages = sorted(path.stem for path in (STATIC / "i18n").glob("*.json"))
    assert tuple(sorted(NOTIFY_LANGUAGES)) == tuple(languages)
    picker = (STATIC / "i18n.js").read_text()
    page = (STATIC / "index.html").read_text()
    for lang in languages:
        other = load(lang)
        assert set(other) == set(en), lang
        for key, text in en.items():
            assert set(PLACEHOLDER.findall(text)) == set(PLACEHOLDER.findall(other[key])), (lang, key)
        assert f'"{lang}"' in picker.split("const LANGUAGES = ")[1].split("\n")[0], lang
        assert f'<option value="{lang}">' in page, lang


def test_keys_used_exist() -> None:
    """Every data-i18n and data-i18n-label attribute and every literal t("...") key is translated."""
    en = load("en")
    used: set[str] = set()
    for page in STATIC.glob("*.html"):
        used |= set(re.findall(r'data-i18n(?:-label)?="([^"]+)"', page.read_text()))
    for script in STATIC.glob("*.js"):
        used |= set(re.findall(r'\bt\("([a-z_]+\.[a-z_.]+)"', script.read_text()))
    assert used - set(en) == set()


def test_counted_texts_are_right_for_one() -> None:
    """No English text says "1 drives": the count goes after the noun, or the key has a _one twin; days go through fmtUnit."""
    en = load("en")
    wrong = {key for key, text in en.items() if re.search(r"\{(?:count|days)\} \w+s\b", text) and f"{key}_one" not in en}
    # A host that drives fans has more than one processor; the wear check needs a fixed number of days.
    assert wrong == {"overview.cpu_count", "settings.history_days_wear"}


def test_french_typography() -> None:
    """Every French text has the curved apostrophe, and a no-break space inside the quotes and before : ; ? and !."""
    for key, text in load("fr").items():
        assert not re.search(r"\w'\w| [:;?!»](?:\s|$)|« ", text), key


def test_the_pwm_test_says_what_stops_it() -> None:
    """The ceilings of the code, in every language: the maximum of the settings does not count during a test."""
    for lang in NOTIFY_LANGUAGES:
        for key in ("warning", "stopped_hot"):
            said = [float(number) for number in re.findall(r"(\d+)\s°C", load(lang)[f"pwmtest.{key}"])]
            assert said == [DRIVE_CEILING, NVME_CEILING], (lang, key)


def test_labels_come_from_the_translations() -> None:
    """No name for a screen reader is written in the pages: data-i18n-label gives it in every language."""
    for page in STATIC.glob("*.html"):
        assert re.findall(r'(?:aria-label|title)="[^"]*"', page.read_text()) == [], page.name


def test_codes_of_the_server_are_translated() -> None:
    """Error codes, modes, states, statuses, startup checks, uses of drives and kinds of alert that the server sends have a text."""
    en = load("en")
    source = "\n".join(p.read_text() for p in (STATIC.parent).glob("*.py"))
    codes = set(re.findall(r'(?:add\([^,]+, |_json_error\(\d+, |AuthError\(|CronError\(|BayError\()"([a-z_]+)"', source))
    assert codes, "no code found"
    assert {c for c in codes if f"error.{c}" not in en} == set()
    # A text that names values never goes out without them: the page would show "{min}".
    alone = set(re.findall(r'(?:json_error\(\d+, |_refusal\(\d+, |AuthError\(|CronError\(|BayError\()"([a-z_]+)"\)', source))
    assert {c for c in alone if "{" in en[f"error.{c}"]} == set()
    checks = re.findall(
        r'(?:_problem\(|^CONFIG_[A-Z_]+ = )"([a-z_]+)"', (STATIC.parent / "checks.py").read_text(), re.MULTILINE
    )
    assert len(checks) >= 8
    for prefix, values in {
        "check": checks,
        "drive.use": [use for _pattern, _brand, _line, use, _recording in drivedb._LINES] + [drivedb.USE_SSD],
        "mode": ["running", "waiting", "pwm_test", "stopped", "manual", "read_only", "fans_missing", "curve", "auto"],
        "daemon": ["running", "stopped", "restarting", "failed"],
        "smart.status": ["ok", "warning", "failing", "standby", "error"],
        "pwmtest": [
            *("pending", "running", "done", "failed", "cancelled", "stopped_hot", "stopped_stale", "stopped_error"),
            *(f"reason_{code}" for code in (*_TEST_REASONS.values(), "timeout")),
        ],
        "security": ["state_none", "state_environment", "state_file"],
        "settings": ["source_file", "source_environment", "mode_help_curve", "mode_help_auto"],
    }.items():
        assert {v for v in values if f"{prefix}.{v}" not in en} == set(), prefix
    assert {kind for kind in KINDS if f"alert.{kind}" not in en} == set()
    warnings = re.findall(
        r'"([a-z_]+)"', (STATIC.parent / "smart.py").read_text().split("WATCHED_ATTRIBUTES = {")[1].split("}")[0]
    )
    warnings += ["attribute_failed", "worn_out", "media_errors", "critical_warning"]
    assert {w for w in warnings if f"smart.warn.{w}" not in en} == set()
