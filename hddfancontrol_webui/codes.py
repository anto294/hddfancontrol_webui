"""The code of each problem, such as HFC-201: one for the page, the notifications, the log, the API and docs/errors.md.

The texts about a problem are kept by key in static/i18n, and
static/codes.json gives the number of each; the page reads the same file.
Two texts of one problem have one code. A line of the log that is about no
such text has its code written in it. docs/errors.md says for each code
what has happened and what to do. tests/test_codes.py keeps all of this
together: no problem without a code, no code without an explanation.

A number is never given to another problem: whoever looks it up may have
an older release, or read an old log.
"""

from __future__ import annotations

import json
from pathlib import Path

PREFIX = "HFC-"
# By the key of the text. Read when the module is, never on the event loop.
CODES: dict[str, int] = json.loads((Path(__file__).parent / "static" / "codes.json").read_text(encoding="utf-8"))


# ---------------------------
#   code_of
# ---------------------------
def code_of(key: str) -> str:
    """The code of the problem that the text with this key is about, "" when it is about none."""
    number = CODES.get(key)
    return f"{PREFIX}{number}" if number else ""


# ---------------------------
#   with_code
# ---------------------------
def with_code(key: str, text: str) -> str:
    """The text of a key with its code after it, as the page shows it: "The drive is almost worn out. (HFC-430)"."""
    code = code_of(key)
    return f"{text} ({code})" if code else text
