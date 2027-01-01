"""Username and password of the web UI, and the login sessions.

The credentials come from WEBUI_USERNAME and WEBUI_PASSWORD when the password
variable is set; the web UI cannot change those. Otherwise they can be set in
the web UI, and are kept in /config/web/auth.json as a scrypt hash, never as the
password itself. Without either, the gateway asks for the setup code of its
log before anything else (gateway.py), and the credentials, once made, can
be changed but not removed.

The gateway keeps this store, as an unprivileged user, in /config/web. A
login gives a random session token in an HttpOnly, SameSite=Strict cookie.
Sessions live in memory: a restart of the container asks everyone to log in
again. A session ends after SESSION_IDLE without a request, or SESSION_LIFETIME
after the login.

Programs send HTTP Basic credentials instead, or the access token of
AccessToken, which only reads. With the two-factor login (twofactor.py) they
need the token: a password alone lets nobody in then.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from .const import since_boot
from .storage import reason, write_atomic

_LOGGER = logging.getLogger(__name__)

AUTH_FILE = "auth.json"
ACCESS_FILE = "token.json"
# What an access token begins with, for whoever finds one to know what it is; and the whole of it (AccessToken.make).
ACCESS_PREFIX = "hfc_"
_ACCESS_TOKEN = re.compile(ACCESS_PREFIX + r"[\w-]{43}", re.ASCII)
# The cookie of a session over HTTPS, and over plain HTTP. One name would not do for both: a browser that has the first,
# which is Secure, refuses another of its name from plain HTTP, and a login there would never last. The gateway adds the
# port to them (_session_cookies).
SECURE_COOKIE = "__Host-hfc_session"
PLAIN_COOKIE = "hfc_session_http"
SESSION_LIFETIME = 7 * 86400
# An open page asks for the status every few seconds, so only a closed one goes idle.
SESSION_IDLE = 12 * 3600
MAX_SESSIONS = 1000
MIN_PASSWORD_LENGTH = 8
MAX_FIELD_LENGTH = 256

# scrypt cost: about 50 ms and 16 MiB per check on a small NAS CPU.
_SCRYPT = {"n": 2**14, "r": 8, "p": 1}

SOURCE_NONE = "none"
SOURCE_ENV = "environment"
SOURCE_FILE = "file"


# ---------------------------
#   AuthError
# ---------------------------
class AuthError(ValueError):
    """A change of the credentials that cannot be made; the code is translated by the web UI."""

    def __init__(self, code: str) -> None:
        """Keep the code."""
        self.code = code
        super().__init__(code)


# ---------------------------
#   hash_password
# ---------------------------
def hash_password(password: str, salt: bytes) -> bytes:
    """Hash a password, or a recovery code, with scrypt."""
    return hashlib.scrypt(password.encode(), salt=salt, dklen=32, **_SCRYPT)


# ---------------------------
#   basic_text
# ---------------------------
def basic_text(header: str) -> str | None:
    """The "username:password" of an 'Authorization: Basic ...' header, None when it is no such header."""
    if not header.startswith("Basic "):
        return None
    try:
        return base64.b64decode(header[6:], validate=True).decode()
    except (binascii.Error, ValueError):
        return None


# ---------------------------
#   AccessToken
# ---------------------------
class AccessToken:
    """The one token with which programs read /metrics and the API; kept as a hash, and shown only when it is made.

    Without a password hash: it is random, 256 bits, and nobody guesses it.
    """

    def __init__(self, folder: Path) -> None:
        """Read what is set."""
        self.path = folder / ACCESS_FILE
        self._data: dict[str, Any] | None = self._load()

    def _load(self) -> dict[str, Any] | None:
        """The file; None when there is none, or it cannot be used."""
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            return {"hash": str(data["hash"]), "created": int(data["created"])}
        except FileNotFoundError:
            return None
        except (OSError, ValueError, KeyError, TypeError, OverflowError) as err:
            _LOGGER.error(
                "Cannot read %s, so the access token does not work, make a new one (HFC-718): %s", self.path, reason(err)
            )
            return None

    @property
    def created(self) -> int | None:
        """When it was made, None without one."""
        return self._data["created"] if self._data else None

    def make(self) -> str:
        """A new token, which takes the place of the one before. Blocking. Raises OSError."""
        token = ACCESS_PREFIX + secrets.token_urlsafe(32)
        data = {"hash": hashlib.sha256(token.encode()).hexdigest(), "created": int(time.time())}
        write_atomic(self.path, json.dumps(data))
        self._data = data
        return token

    def remove(self) -> None:
        """No token any more. Blocking. Raises OSError."""
        self.path.unlink(missing_ok=True)
        self._data = None

    @staticmethod
    def _given(header: str) -> str:
        """What an Authorization header has as the token: all of Bearer, or the password of Basic, for what knows no other."""
        if header.startswith("Bearer "):
            return header[7:].strip()
        return (basic_text(header) or "").partition(":")[2]

    @classmethod
    def tried(cls, header: str) -> bool:
        """Whether what an Authorization header has is a token, right or wrong, and no password."""
        return header.startswith("Bearer ") or _ACCESS_TOKEN.fullmatch(cls._given(header)) is not None

    def check(self, header: str) -> bool:
        """Whether an Authorization header has the token."""
        if self._data is None:
            return False
        given = self._given(header).encode(errors="replace")
        return hmac.compare_digest(hashlib.sha256(given).hexdigest(), self._data["hash"])


# ---------------------------
#   AuthStore
# ---------------------------
class AuthStore:
    """Check credentials, keep sessions, and change the stored credentials."""

    def __init__(self, config_dir: Path, env: Mapping[str, str] | None = None) -> None:
        """Read the credentials from the environment or from auth.json."""
        env = os.environ if env is None else env
        self.path = config_dir / AUTH_FILE
        self._env_user = env.get("WEBUI_USERNAME", "").strip() or "admin"
        password = env.get("WEBUI_PASSWORD", "")
        self._env_password = bool(password)
        # Checked through scrypt like a stored password, so a guess costs the same.
        self._env_salt = secrets.token_bytes(16)
        self._env_hash = hash_password(password, self._env_salt) if password else b""
        # token -> (end of its lifetime, last request).
        self._sessions: dict[str, tuple[float, float]] = {}
        self._file: dict[str, str] | None = self._load()

    def _load(self) -> dict[str, str] | None:
        """Read auth.json, or None when it is missing or broken."""
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(data, dict) or not all(isinstance(data.get(k), str) for k in ("username", "salt", "hash")):
                raise ValueError("no username and password in it")
        except FileNotFoundError:
            return None
        except (OSError, ValueError) as err:
            _LOGGER.error(
                "Cannot read %s, so the username and password in it do not count (HFC-719): %s", self.path, reason(err)
            )
            return None
        return data

    @property
    def source(self) -> str:
        """Where the credentials come from."""
        if self._env_password:
            return SOURCE_ENV
        if self._file is not None:
            return SOURCE_FILE
        return SOURCE_NONE

    @property
    def enabled(self) -> bool:
        """Whether a login is needed."""
        return self.source != SOURCE_NONE

    @property
    def username(self) -> str:
        """The username, or an empty string when the web UI is open."""
        if self.source == SOURCE_ENV:
            return self._env_user
        if self._file is not None:
            return self._file["username"]
        return ""

    def check(self, username: str, password: str) -> bool:
        """Whether the credentials are right. Takes the same time whichever part is wrong.

        A space around the username does not count: the keyboard of a phone
        adds one after a word that it completes.
        """
        username = username.strip()
        if self.source == SOURCE_ENV:
            user_ok = hmac.compare_digest(username.encode(), self._env_user.encode())
            password_ok = hmac.compare_digest(hash_password(password, self._env_salt), self._env_hash)
            return user_ok and password_ok
        if self._file is not None:
            try:
                salt = bytes.fromhex(self._file["salt"])
                expected = bytes.fromhex(self._file["hash"])
            except ValueError:
                return False
            user_ok = hmac.compare_digest(username.encode(), self._file["username"].encode())
            password_ok = hmac.compare_digest(hash_password(password, salt), expected)
            return user_ok and password_ok
        return False

    def check_basic(self, header: str) -> bool:
        """Check an 'Authorization: Basic ...' header."""
        text = basic_text(header)
        if text is None:
            return False
        username, _, password = text.partition(":")
        return self.check(username, password)

    def new_session(self) -> str:
        """Open a session and return its token; past MAX_SESSIONS the oldest ones end."""
        now = since_boot()
        live = {t: s for t, s in self._sessions.items() if s[0] > now and now - s[1] < SESSION_IDLE}
        while len(live) >= MAX_SESSIONS:
            del live[min(live, key=lambda t: live[t][1])]
        token = secrets.token_urlsafe(32)
        live[token] = (now + SESSION_LIFETIME, now)
        self._sessions = live
        return token

    def session_valid(self, token: str | None) -> bool:
        """Whether a session token is known and neither expired nor idle; a valid one counts as used now."""
        if not token:
            return False
        session = self._sessions.get(token)
        now = since_boot()
        if session is None or session[0] <= now or now - session[1] >= SESSION_IDLE:
            self._sessions.pop(token, None)
            return False
        self._sessions[token] = (session[0], now)
        return True

    def end_session(self, token: str | None) -> None:
        """Close a session."""
        if token:
            self._sessions.pop(token, None)

    def end_all_sessions(self) -> None:
        """Close every session. On the event loop only, like every other use of the sessions."""
        self._sessions.clear()

    def set_credentials(self, username: str, password: str, current: str) -> None:
        """Set or change the stored credentials. Blocking (scrypt): run it in a thread.

        It never touches the sessions, which the event loop uses meanwhile: a
        clear here could race with a request of a stolen session that puts
        its own back. The caller ends them with end_all_sessions() once this
        returned, on the event loop.
        """
        if self.source == SOURCE_ENV:
            raise AuthError("auth_from_env")
        if self.enabled and not self.check(self.username, current):
            raise AuthError("wrong_password")
        self.replace_credentials(username, password)

    @staticmethod
    def check_new(username: str, password: str) -> str:
        """A new username as it is kept. Raises AuthError when it, or the password, cannot be used."""
        username = username.strip()
        if not username or len(username) > MAX_FIELD_LENGTH or ":" in username or not username.isprintable():
            raise AuthError("invalid_username")
        if len(password) < MIN_PASSWORD_LENGTH or len(password) > MAX_FIELD_LENGTH:
            raise AuthError("password_too_short")
        return username

    def replace_credentials(self, username: str, password: str) -> None:
        """Set the stored credentials, whatever they were: whoever asks was checked before. Blocking.

        Raises AuthError, OSError.
        """
        username = self.check_new(username, password)
        salt = secrets.token_bytes(16)
        data = {"username": username, "salt": salt.hex(), "hash": hash_password(password, salt).hex()}
        # Readable only by the gateway's user: the hash is not the password, but still.
        write_atomic(self.path, json.dumps(data))
        self._file = data

    def status(self) -> dict[str, Any]:
        """Return the state as JSON-ready data, without any secret."""
        return {"enabled": self.enabled, "source": self.source, "username": self.username}
