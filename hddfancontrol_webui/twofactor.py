"""The second step of the login: the code of an app (TOTP, RFC 6238), or a recovery code when the app is gone.

The gateway keeps it in /config/web/two-factor.json. Not with the
credentials, since it works too when these come from the environment. The
secret has to be there as it is, because every code is computed from it: the
file is open to the gateway's user alone. The recovery codes are hashed like
a password, and worth one login each.

So is a code of the app: the time step of the last one accepted is kept, and
no code up to it is taken again. That is noted in memory at once, and a
login does not wait for a disk that does not answer: it is then that
somebody has to look at the web UI. A file that is there and cannot be read
keeps everybody out but for a reset (gateway.py): whoever could damage it
would otherwise need no code.
"""

from __future__ import annotations

import base64
import binascii
import hmac
import json
import logging
import re
import secrets
import time
import unicodedata
from pathlib import Path
from typing import Any
from urllib.parse import quote

from .auth import AuthError, hash_password
from .storage import DiskThread, reason, write_atomic

_LOGGER = logging.getLogger(__name__)

TWO_FACTOR_FILE = "two-factor.json"
ISSUER = "hddfancontrol"
# What every app understands: a new code of 6 digits every 30 seconds, with SHA-1. Many ignore any other choice.
STEP_S = 30
SECRET_BYTES = 20
# A code is taken from one step before to one after: the clock of the phone may be a little off, and typing takes time.
STEPS_OFF = 1
RECOVERY_CODES = 10
# Without the letters and digits that are taken for one another: a code of 10 has 49 bits.
_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"
# A new secret that nobody confirms is forgotten.
PENDING_S = 900.0
# How long the disk is waited for: when something is turned on or off, and when only the use of a code is to be kept.
SAVE_PATIENCE_S = 30.0
USED_PATIENCE_S = 2.0
# So many wrong codes in a row, each with the right password: somebody knows it, and guesses. Then only a recovery code is
# taken. One in 333,333 is right, so nobody gets in by guessing: 100 tries are worth 0.03 %.
MAX_FAILURES = 100


# ---------------------------
#   app_code
# ---------------------------
def app_code(secret: bytes, step: int) -> str:
    """The code that an app shows for a secret in a time step."""
    digest = hmac.digest(secret, step.to_bytes(8, "big"), "sha1")
    offset = digest[-1] & 15
    return f"{(int.from_bytes(digest[offset : offset + 4], 'big') & 0x7FFFFFFF) % 1_000_000:06}"


# ---------------------------
#   _clean
# ---------------------------
def _clean(code: str) -> str:
    """A code without what people write between its parts, and with the digits 0 to 9: some keyboards write ３, ٣ or ३."""
    code = "".join(str(unicodedata.decimal(char, char)) for char in unicodedata.normalize("NFKC", code))
    return re.sub(r"[^A-Z0-9]", "", code.upper())


# ---------------------------
#   app_address
# ---------------------------
def app_address(secret: str, username: str, host: str) -> str:
    """What the QR code says to the app: the secret, and the name that it shows. Cut, or it might not fit in the code."""
    account = quote(f"{ISSUER}:{username[:40]}@{host[:60]}")
    return f"otpauth://totp/{account}?secret={secret}&issuer={ISSUER}"


# ---------------------------
#   TwoFactor
# ---------------------------
class TwoFactor:
    """Whether a second step is needed, and its codes. What changes the file is blocking: run it in a thread, one at a time."""

    def __init__(self, folder: Path) -> None:
        """Read what is set."""
        self.path = folder / TWO_FACTOR_FILE
        # Every change of the file goes through it, one after the other: a write that comes late never brings back a file
        # that was deleted meanwhile.
        self._disk = DiskThread("two-factor", SAVE_PATIENCE_S)
        self.broken = False
        self._data: dict[str, Any] | None = self._load()
        self._pending: tuple[str, float] | None = None
        self._failures = 0

    def _load(self) -> dict[str, Any] | None:
        """The file, None when there is none; one that cannot be used is broken."""
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            base64.b32decode(data["secret"])
            if not data["secret"] or not isinstance(data["used"], int) or not isinstance(data["created"], int):
                raise ValueError("no two-factor login")
            bytes.fromhex(data["salt"])
            if not all(isinstance(code, str) for code in data["recovery"]):
                raise ValueError("no recovery codes")
        except FileNotFoundError:
            return None
        except (OSError, ValueError, KeyError, TypeError, AttributeError, binascii.Error) as err:
            self.broken = True
            _LOGGER.error(
                "Cannot read %s, so nobody can log in until the login is reset (HFC-719): %s", self.path, reason(err)
            )
            return None
        return dict(data)

    @property
    def enabled(self) -> bool:
        """Whether a code is needed."""
        return self._data is not None or self.broken

    def status(self) -> dict[str, Any]:
        """Since when it is on, and how many recovery codes are left."""
        data = self._data
        return {"enabled": self.enabled, "since": data and data["created"], "recovery": len(data["recovery"]) if data else 0}

    def begin(self) -> str:
        """A new secret, which counts once a code of it is confirmed."""
        secret = base64.b32encode(secrets.token_bytes(SECRET_BYTES)).decode()
        self._pending = secret, time.monotonic() + PENDING_S
        return secret

    def confirm(self, code: str) -> list[str]:
        """Turn it on, with a code of the app that has the new secret; return the recovery codes. Raises AuthError, OSError."""
        if self._pending is None or time.monotonic() > self._pending[1]:
            raise AuthError("two_factor_expired")
        secret = self._pending[0]
        step = self._step(secret, 0, _clean(code))
        if step is None:
            raise AuthError("wrong_code")
        codes, kept = self._recovery()
        self._save({"secret": secret, "created": int(time.time()), "used": step, **kept})
        self._pending, self._failures = None, 0
        return codes

    def renew(self) -> list[str]:
        """New recovery codes: the ones before are over. Raises OSError."""
        if self._data is None:
            raise AuthError("two_factor_off")
        codes, kept = self._recovery()
        self._save({**self._data, **kept})
        return codes

    def off(self) -> None:
        """No second step any more. Raises OSError."""
        self._disk.call(lambda: self.path.unlink(missing_ok=True))
        self._data, self._pending, self._failures, self.broken = None, None, 0, False

    def _recovery(self) -> tuple[list[str], dict[str, Any]]:
        """New recovery codes: as they are shown, once, and as they are kept."""
        codes = ["".join(secrets.choice(_ALPHABET) for _ in range(10)) for _ in range(RECOVERY_CODES)]
        salt = secrets.token_bytes(16)
        kept = {"salt": salt.hex(), "recovery": [hash_password(code, salt).hex() for code in codes]}
        return [f"{code[:5]}-{code[5:]}" for code in codes], kept

    def _save(self, data: dict[str, Any]) -> None:
        """Write the file, then use it. Raises OSError."""
        self._disk.call(lambda: write_atomic(self.path, json.dumps(data)))
        self._data = data

    @staticmethod
    def _step(secret: str, used: int, code: str) -> int | None:
        """The time step of which a code of the app is, now or nearly; None for a wrong code, and for one up to the step used."""
        now = int(time.time()) // STEP_S
        if used > now + STEPS_OFF:
            used = 0  # the clock was ahead then: no code would be right until it is there again
        key, found = base64.b32decode(secret), None
        for step in range(now - STEPS_OFF, now + STEPS_OFF + 1):
            if hmac.compare_digest(app_code(key, step).encode(), code.encode()) and step > used:
                found = step
        return found

    def check(self, code: str, password_right: bool) -> bool:
        """Whether a code is right; it is used up when the password was right too. Blocking (scrypt).

        As much work with a wrong password as with a right one, or the time
        it takes would tell which it was. Raises AuthError("code_locked")
        for a right code of the app after too many wrong ones.
        """
        code, data = _clean(code), self._data
        if data is None:
            return False
        step = self._step(data["secret"], data["used"], code)
        hashed = hash_password(code, bytes.fromhex(data["salt"])).hex()
        recovery = [kept for kept in data["recovery"] if hmac.compare_digest(kept, hashed)]
        if not password_right:
            return False
        if step is None and not recovery:
            self._failures += 1
            if self._failures == MAX_FAILURES:
                _LOGGER.error(
                    "%d wrong codes in a row with the right password: only a recovery code is taken now (HFC-712)",
                    MAX_FAILURES,
                )
            return False
        if not recovery and self._failures >= MAX_FAILURES:
            raise AuthError("code_locked")
        changed = {"recovery": [kept for kept in data["recovery"] if kept not in recovery]} if recovery else {"used": step}
        used = self._data = {**data, **changed}
        self._failures = 0
        try:
            self._disk.call(lambda: write_atomic(self.path, json.dumps(used)), USED_PATIENCE_S)
        except OSError as err:  # full, or it does not answer: that must not keep the owner out
            _LOGGER.error("Cannot save that a code was used, it counts until the next start only (HFC-103): %s", err)
        return True
