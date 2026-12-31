"""The second step of the login: the codes of an app, the recovery codes, the QR code, and the token of the programs."""

from __future__ import annotations

import base64
import contextlib
import hashlib
import json
import stat
import threading
import time
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

import pytest

from hddfancontrol_webui import qr, twofactor
from hddfancontrol_webui.auth import AccessToken, AuthError
from hddfancontrol_webui.twofactor import MAX_FAILURES, RECOVERY_CODES, TwoFactor, app_address, app_code


class Clock:
    """The clock of the NAS."""

    def __init__(self) -> None:
        """Begin somewhere."""
        self.now = 1_800_000_000.0

    def time(self) -> float:
        """Seconds since 1970."""
        return self.now

    def monotonic(self) -> float:
        """The same, which nobody sets."""
        return self.now


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    """A clock that the test moves, and a hash that takes no time."""
    clock = Clock()
    monkeypatch.setattr(twofactor, "time", clock)
    monkeypatch.setattr(twofactor, "hash_password", lambda text, salt: hashlib.sha256(salt + text.encode()).digest())
    return clock


def shown(secret: str, clock: Clock, steps: int = 0) -> str:
    """What an app with this secret shows now, or some steps from now."""
    return app_code(base64.b32decode(secret), int(clock.now) // 30 + steps)


def turned_on(folder: Path, clock: Clock) -> tuple[TwoFactor, str, list[str]]:
    """A second step, its secret and the recovery codes; the code of now was used to turn it on."""
    second = TwoFactor(folder)
    secret = second.begin()
    return second, secret, second.confirm(shown(secret, clock))


def test_the_codes_are_those_of_the_standard() -> None:
    """The examples of RFC 6238, of which an app shows the last six digits."""
    secret = b"12345678901234567890"
    for when, code in (
        (59, "94287082"),
        (1111111109, "07081804"),
        (1111111111, "14050471"),
        (1234567890, "89005924"),
        (2000000000, "69279037"),
        (20000000000, "65353130"),
    ):
        assert app_code(secret, when // 30) == code[2:]


def test_turning_it_on_needs_a_code_of_the_app(tmp_path: Path, clock: Clock) -> None:
    """A secret that did not reach the app would lock the owner out; one that nobody confirms is forgotten."""
    second = TwoFactor(tmp_path)
    with pytest.raises(AuthError, match="two_factor_expired"):
        second.confirm("123456")
    secret = second.begin()
    assert not second.enabled and not second.path.exists() and len(base64.b32decode(secret)) == 20
    wrong = f"{(int(shown(secret, clock)) + 1) % 1_000_000:06}"
    if wrong in (shown(secret, clock, -1), shown(secret, clock, 1)):
        wrong = f"{(int(wrong) + 1) % 1_000_000:06}"
    with pytest.raises(AuthError, match="wrong_code"):
        second.confirm(wrong)
    codes = second.confirm(f" {shown(secret, clock)[:3]} {shown(secret, clock)[3:]} ")  # as some apps show it
    with pytest.raises(AuthError, match="two_factor_expired"):  # once: again would change the recovery codes just shown
        second.confirm(shown(secret, clock))
    assert second.enabled and second.status() == {"enabled": True, "since": int(clock.now), "recovery": RECOVERY_CODES}
    assert len(set(codes)) == RECOVERY_CODES and all(len(code) == 11 and code[5] == "-" for code in codes)
    kept = json.loads(second.path.read_text())
    assert not any(code in second.path.read_text() or code.replace("-", "") in second.path.read_text() for code in codes)
    assert kept["secret"] == secret and stat.S_IMODE(second.path.stat().st_mode) == 0o600
    late = TwoFactor(tmp_path / "other")
    secret = late.begin()
    clock.now += twofactor.PENDING_S + 1
    with pytest.raises(AuthError, match="two_factor_expired"):
        late.confirm(shown(secret, clock))


def test_a_code_is_worth_one_login(tmp_path: Path, clock: Clock) -> None:
    """Also after a restart: whoever saw it being typed, or read it on the network, gets nothing."""
    second, secret, _codes = turned_on(tmp_path, clock)
    assert not second.check(shown(secret, clock), True)  # it turned it on
    clock.now += 30
    code = shown(secret, clock)
    assert not second.check(code, False)  # with a wrong password it is not used up
    assert second.check(code, True) and not second.check(code, True)
    assert not TwoFactor(tmp_path).check(code, True)
    # A clock that is a little off, on either side; never a code older than the last one used.
    assert second.check(shown(secret, clock, 1), True)
    assert not second.check(shown(secret, clock), True)
    clock.now += 90
    assert second.check(shown(secret, clock, -1), True)
    assert not second.check(shown(secret, clock, 2), True) and not second.check(shown(secret, clock, -2), True)
    for nothing in ("", " ", "12345", "1234567", "abcdef", "１２３４５６", "\x00", "-" * 300):
        assert not second.check(nothing, True)


@pytest.mark.parametrize("digits", ["０１２３４５６７８９", "٠١٢٣٤٥٦٧٨٩", "۰۱۲۳۴۵۶۷۸۹", "०१२३४५६७८९"])
def test_a_code_in_the_digits_of_the_keyboard(tmp_path: Path, clock: Clock, digits: str) -> None:
    """The keyboards of Japan and China, of Arabic, Persian and Hindi may write digits of their own; also in a recovery code."""
    second, secret, codes = turned_on(tmp_path, clock)
    typed = str.maketrans("0123456789", digits)
    clock.now += 30
    assert second.check(shown(secret, clock).translate(typed), True)
    assert second.check(codes[0].translate(typed), True)
    wide = {ord(char): ord(char) + 0xFEE0 for char in codes[1]}  # letters and dash as well
    assert second.check(codes[1].translate(wide), True)


def test_a_clock_that_was_ahead(tmp_path: Path, clock: Clock) -> None:
    """A NAS that started a day ahead, and was set right: the code used then must not keep the owner out for a day."""
    clock.now += 86400
    second, secret, _codes = turned_on(tmp_path, clock)
    clock.now -= 86400
    assert second.check(shown(secret, clock), True) and not second.check(shown(secret, clock), True)


def test_recovery_codes(tmp_path: Path, clock: Clock) -> None:
    """Each works once, however it is written, also after a restart; new ones take the place of all."""
    second, secret, codes = turned_on(tmp_path, clock)
    assert not second.check(codes[0], False)
    assert second.check(codes[0], True) and not second.check(codes[0], True)
    assert TwoFactor(tmp_path).check(f" {codes[1].lower().replace('-', ' ')} ", True)
    second = TwoFactor(tmp_path)
    assert not second.check(codes[1], True) and second.status()["recovery"] == RECOVERY_CODES - 2
    new = second.renew()
    assert len(new) == RECOVERY_CODES and not second.check(codes[2], True) and second.check(new[2], True)
    clock.now += 60
    assert second.check(shown(secret, clock), True)  # the app goes on
    second.off()
    assert not second.enabled and not second.path.exists() and not TwoFactor(tmp_path).enabled
    second.off()
    with pytest.raises(AuthError, match="two_factor_off"):
        second.renew()


def test_somebody_who_knows_the_password_cannot_guess_for_ever(
    tmp_path: Path, clock: Clock, caplog: pytest.LogCaptureFixture
) -> None:
    """After many wrong codes in a row only a recovery code is taken. With a wrong password nobody gets that far."""
    second, secret, codes = turned_on(tmp_path, clock)
    for _ in range(3 * MAX_FAILURES):
        assert not second.check("nonsense", False)
    clock.now += 30
    assert second.check(shown(secret, clock), True)
    for _ in range(MAX_FAILURES - 1):
        second.check("nonsense", True)
    clock.now += 30
    assert second.check(shown(secret, clock), True)  # the count begins again
    for _ in range(MAX_FAILURES):
        second.check("nonsense", True)
    clock.now += 30
    with pytest.raises(AuthError, match="code_locked"):
        second.check(shown(secret, clock), True)
    assert not second.check("nonsense", True) and "only a recovery code" in caplog.text
    assert second.check(codes[0], True) and second.check(shown(secret, clock), True)


def test_a_full_disk_keeps_nobody_out(
    tmp_path: Path, clock: Clock, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """That a code was used cannot be saved: it lets in, once, and the log says so. Turning it on fails, instead."""
    second, secret, codes = turned_on(tmp_path, clock)

    def full(*_args: Any) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(twofactor, "write_atomic", full)
    clock.now += 30
    for code in (shown(secret, clock), codes[0]):
        assert second.check(code, True) and not second.check(code, True)
    assert "it counts until the next start only" in caplog.text
    other = TwoFactor(tmp_path / "other")
    secret = other.begin()
    with pytest.raises(OSError):
        other.confirm(shown(secret, clock))
    assert not other.enabled


def test_a_disk_that_does_not_answer_keeps_nobody_out(
    tmp_path: Path, clock: Clock, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """It is then that somebody has to look. And what it writes in the end never brings back what was turned off meanwhile."""
    second, secret, codes = turned_on(tmp_path, clock)
    answers, write = threading.Event(), twofactor.write_atomic

    def silent(path: Path, text: str) -> None:
        answers.wait(10)
        write(path, text)

    monkeypatch.setattr(twofactor, "write_atomic", silent)
    monkeypatch.setattr(twofactor, "USED_PATIENCE_S", 0.05)
    clock.now += 30
    begin = time.monotonic()
    code = shown(secret, clock)
    assert second.check(code, True) and not second.check(code, True)
    assert second.check(codes[0], True) and not second.check(codes[0], True)
    assert time.monotonic() - begin < 1 and "does not answer" in caplog.text
    with pytest.raises(TimeoutError):  # not while a write is on its way
        second.off()
    assert second.enabled
    answers.set()
    for _ in range(200):
        with contextlib.suppress(TimeoutError):
            second.off()
            break
        time.sleep(0.01)
    assert not second.enabled and not second.path.exists() and not TwoFactor(tmp_path).enabled


@pytest.mark.parametrize(
    "text",
    ["", "{", "[]", "{}", '{"secret": "", "used": 0, "created": 0, "salt": "", "recovery": []}', "folder", "secret", "salt"],
)
def test_a_file_that_cannot_be_read_lets_nobody_in(
    tmp_path: Path, clock: Clock, text: str, caplog: pytest.LogCaptureFixture
) -> None:
    """Else damaging it would be a way around the second step. A reset deletes it."""
    path = tmp_path / twofactor.TWO_FACTOR_FILE
    if text == "folder":
        path.mkdir()
    elif text == "secret":
        path.write_text(json.dumps({"secret": "not base32!", "used": 0, "created": 0, "salt": "", "recovery": []}))
    elif text == "salt":
        path.write_text(json.dumps({"secret": "A" * 32, "used": 0, "created": 0, "salt": "not hex", "recovery": []}))
    else:
        path.write_text(text)
    second = TwoFactor(tmp_path)
    assert second.enabled and not second.check("123456", True) and "Cannot read" in caplog.text
    assert second.status() == {"enabled": True, "since": None, "recovery": 0}
    if text != "folder":
        second.off()
        assert not second.enabled and not TwoFactor(tmp_path).enabled


def test_what_the_qr_code_says() -> None:
    """The address that every app understands; a name that is too long is cut, and the code can still be drawn."""
    parts = urlsplit(app_address("JBSWY3DP", "anto@home", "truenas.lan"))
    assert (parts.scheme, parts.netloc) == ("otpauth", "totp") and unquote(
        parts.path
    ) == "/hddfancontrol:anto@home@truenas.lan"
    assert parse_qs(parts.query) == {"secret": ["JBSWY3DP"], "issuer": ["hddfancontrol"]}
    assert "%3A" in parts.path and "@" not in parts.path
    assert len(qr.matrix(app_address("A" * 32, "冷" * 256, "x" * 253))) <= 97


def test_the_qr_code_is_as_it_was_checked() -> None:
    """Every module was compared with those of qrencode, and the codes read with zbar, for each version (docs/security.md)."""
    assert qr.matrix("hello world") == [
        "111111100101101111111",
        "100000100010001000001",
        "101110101111001011101",
        "101110101110101011101",
        "101110101010101011101",
        "100000101001001000001",
        "111111101010101111111",
        "000000001010000000000",
        "101111100101001111100",
        "011011010101111111101",
        "101011110110111001110",
        "101001000101110011100",
        "000101111100111000001",
        "000000001010100011001",
        "111111100001001000110",
        "100000101000010101111",
        "101110101001001100001",
        "101110101100111111000",
        "101110101100100100100",
        "100000100110110011100",
        "111111101101101010010",
    ]
    for length, size, digest in (
        (1, 21, "1968f60e71355997"),
        (14, 21, "28230e2d242633f6"),
        (15, 25, "d57ae4933dbb7683"),
        (122, 45, "b0b1ede38c6a0602"),
        (213, 57, "705e10d5ef220631"),
        (214, 61, "bd7f6834e53a9a4d"),
        (362, 73, "1e21d9caeda973eb"),
        (666, 97, "bfdf211c975d72a5"),
    ):
        rows = qr.matrix(("x1:/?&=%" * 100)[:length])
        assert len(rows) == size and hashlib.sha256("\n".join(rows).encode()).hexdigest()[:16] == digest, length
    with pytest.raises(ValueError):
        qr.matrix("x" * 667)


def test_the_token_of_the_programs(tmp_path: Path) -> None:
    """Kept as a hash, taken as Bearer or as the password of Basic; a new one ends the one before."""
    token = AccessToken(tmp_path)
    assert token.created is None and not token.check("Bearer ") and not token.check("Basic Og==")
    first = token.make()
    assert first.startswith("hfc_") and len(first) > 40 and first not in token.path.read_text()
    assert stat.S_IMODE(token.path.stat().st_mode) == 0o600

    def basic(given: str) -> str:
        return "Basic " + base64.b64encode(f"anyone:{given}".encode()).decode()

    again = AccessToken(tmp_path)
    for header in (f"Bearer {first}", f"Bearer  {first} ", basic(first)):
        assert token.check(header) and again.check(header), header
    for header in ("", "Bearer", "Bearer x", first, basic("x"), "Basic ?", "Bearer \udcff", "Basic \udcff", f"Token {first}"):
        assert not token.check(header), header
    second = token.make()
    assert token.check(f"Bearer {second}") and not token.check(f"Bearer {first}")
    token.remove()
    assert not token.check(f"Bearer {second}") and token.created is None and not list(tmp_path.iterdir())
    token.remove()
    for text in ("{", "{}", '{"hash": 1}', '{"hash": "x", "created": "now"}', '{"hash": "x", "created": 1e400}'):
        token.path.write_text(text)
        assert AccessToken(tmp_path).created is None
