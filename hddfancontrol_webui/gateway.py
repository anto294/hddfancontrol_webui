"""The gateway: the only part of the web UI that the network reaches, run without privileges.

The core (__main__.py, web.py) runs as root, since it writes the PWM files
and sends commands to the drives, often in a privileged container. It only
listens on a Unix socket that this gateway can open. The gateway, started by
the core as WEBUI_USER, holds everything a client reaches before logging in:

- the port, plain HTTP and HTTPS (tls.py), and WEBUI_ALLOW, the networks
  allowed to connect (private ones by default); the reverse proxies of
  WEBUI_TRUSTED_PROXIES say whose requests they pass on (client_of);
- the login: sessions, HTTP Basic credentials and the access token for
  programs, the second step (twofactor.py), the limit on wrong passwords,
  and the credentials themselves (auth.py, in /config/web, which only this
  user can read);
- the first setup: without credentials nothing but the setup page answers,
  and creating them needs a one-time code that the gateway writes in the log
  of the container, so that only someone who can read that log can claim a
  new installation. A login that nobody can pass any more is reset in the
  same way (ResetCode);
- FORCE_HTTPS, the security headers, the CSRF check and the static files.

What it lets through goes to the core with the user and the client address
(HEADER_USER, HEADER_CLIENT); forward() builds the headers for the core from
scratch (FORWARD_HEADERS only), so a client cannot send its own. A bug before the login can therefore reach this process only,
which cannot write the fans, read the drives or read the rest of /config.
"""

from __future__ import annotations

import asyncio
import errno
import hashlib
import hmac
import ipaddress
import json
import logging
import mimetypes
import os
import re
import secrets
import signal
import ssl
import sys
import time
from collections import Counter, deque
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, TypeVar
from urllib.parse import urlsplit

import aiohttp
from aiohttp import web, web_response
from aiohttp.http_exceptions import HttpProcessingError
from aiohttp.web_log import AccessLogger

from .auth import PLAIN_COOKIE, SECURE_COOKIE, SESSION_LIFETIME, SOURCE_ENV, AccessToken, AuthError, AuthStore
from .const import (
    CORE_SOCKET_ENV,
    DEFAULT_PORT,
    HEADER_CLIENT,
    HEADER_PROGRAM,
    HEADER_USER,
    QUOTED_VARIABLES,
    VERSION,
    WEB_DIR_ENV,
    env_flag,
    unquoted,
)
from .echo import write_utf8
from .httputil import error_body, json_error, read_json
from .qr import matrix
from .tls import DualListener, TlsError, ssl_context
from .twofactor import TwoFactor, app_address

_LOGGER = logging.getLogger(__name__)

# What the gateway calls itself: no name or version of the server software for a scanner. aiohttp answers a request that is
# no valid HTTP by itself, before any of our code (hide_server), with the name of this module.
SERVER_NAME = "hddfancontrol-webui"
web_response.SERVER_SOFTWARE = SERVER_NAME  # type: ignore[attr-defined]  # imported there, not exported

Handler = Callable[[web.Request], Awaitable[web.StreamResponse]]
T = TypeVar("T")

STATIC_DIR = Path(__file__).parent / "static"
# The web app manifest (install on a phone's home screen); Python does not know its type.
mimetypes.add_type("application/manifest+json", ".webmanifest")
CSRF_HEADER = "X-Requested-With"
AUTH_FAILURE_DELAY = 1.0
# Reachable without a login: the login page and what it loads, and /healthz.
PUBLIC_PATHS = (
    "/healthz",
    "/login",
    "/api/login",
    "/api/setup",
    "/api/reset",
    "/api/auth",
    "/static/style.css",
    "/static/login.js",
    "/static/i18n.js",
    "/static/codes.json",
    "/static/icons.js",
    "/static/https.js",
    "/static/logo.png",
    "/static/favicon.png",
    "/static/apple-touch-icon.png",
    "/static/icon-512.png",
    "/static/manifest.webmanifest",
)
PUBLIC_PREFIXES = ("/static/i18n/",)
# After this many wrong passwords (or setup codes) from one address within
# LOGIN_WINDOW seconds, that address is refused without checking until the
# window ends. An IPv6 /64 that sent as many is slowed down instead (see
# LoginLimiter.delay): a host holds as many addresses of its /64 as it
# likes, but a whole LAN often shares one, and nobody may lock the owner out.
# So are the clients behind one trusted proxy together: one that does not
# write X-Forwarded-For itself passes on what the client wrote there, which
# could be a new address for each try.
LOGIN_MAX_FAILURES = 10
LOGIN_WINDOW = 900.0
LOGIN_MAX_ADDRESSES = 10000
# How many password checks one client may have at once: one runs, and the others wait for their turn. A program that asks
# with the password and whoever logs in often have one address, as behind a reverse proxy.
LOGIN_TURNS = 5
# After this many wrong passwords from all clients together within
# LOGIN_WINDOW, the password checks of clients that sent a wrong one
# lately are slowed down, one at a time, by a delay that grows with the
# failures past the limit: LOGIN_SLOW_BASE seconds, doubled every
# LOGIN_SLOW_STEP failures, at most LOGIN_SLOW_MAX. A host with many IPv4
# addresses (or /64s) cannot guess at full speed, and nobody is refused:
# a client without a recent failure (the owner typing the right password)
# is not slowed down. Open sessions are not affected.
LOGIN_MAX_GLOBAL = 100
LOGIN_SLOW_BASE = 2.0
LOGIN_SLOW_STEP = 25
LOGIN_SLOW_MAX = 30.0
# How many global failures are remembered: enough for the delay to reach its maximum.
LOGIN_GLOBAL_KEEP = 1000
# Sec-Fetch-Site values of a request sent by a page of another site: never served by the API.
FOREIGN_SITES = ("same-site", "cross-site")
# What plain HTTP still serves with FORCE_HTTPS: the health check, and the page that moves the browser to HTTPS.
HTTP_PATHS = ("/healthz", "/static/https.js", "/static/style.css")
# The networks allowed by default: loopback, private, link-local, carrier-grade NAT
# (Tailscale and other VPNs) and unique local IPv6. WEBUI_ALLOW replaces them.
DEFAULT_ALLOW = (
    "127.0.0.0/8",
    "10.0.0.0/8",
    "172.16.0.0/12",
    "192.168.0.0/16",
    "169.254.0.0/16",
    "100.64.0.0/10",
    "::1/128",
    "fc00::/7",
    "fe80::/10",
)
# The host names a browser may use without WEBUI_HOSTS: names of the LAN and
# of the usual routers and VPNs. An Internet name can be pointed at the NAS
# by anyone (DNS rebinding): a page of theirs would then talk to the web UI
# from the browser of someone on the LAN.
LOCAL_SUFFIXES = (".local", ".lan", ".home.arpa", ".internal", ".localdomain", ".fritz.box", ".home", ".ts.net")
# A Host header: a name or an IPv6 address in brackets, then maybe a port. A name may have an underscore, against the rules
# of DNS: those of the containers often do, and nginx puts the one in its proxy_pass there.
_HOST = re.compile(r"^(?:\[(?P<v6>[0-9A-Fa-f:.]+)\]|(?P<name>[A-Za-z0-9._-]{1,253}))(?::(?P<port>[0-9]{1,5}))?$")
REFUSED_LOG_PERIOD = 3600.0
# Lines about refused addresses and host names in all, per REFUSED_LOG_PERIOD: past it they
# are counted, and the count is logged once the period is over (RefusalLog).
REFUSED_LOG_MAX = 20
# The endpoints the gateway answers itself, and everything under /api/auth/.
GATEWAY_API = ("/api/login", "/api/logout", "/api/setup", "/api/reset", "/api/auth")
# How long the code that resets the login is worth something.
RESET_S = 900.0
# How long the core may be silent. The slowest requests are a save or a restart, which wait for the
# daemons to stop (STOP_TIMEOUT, KILL_WAIT_S), and a notification test.
CORE_TIMEOUT_S = 120.0
# The pieces in which forward passes on an answer without a length.
PIECE_BYTES = 64 * 1024
CLIENT_MAX_SIZE = 64 * 1024
# Headers passed from the client to the core, and back.
FORWARD_HEADERS = ("Content-Type", "Accept")
RETURN_HEADERS = ("Content-Type", "Content-Disposition", "Cache-Control")
# form-action 'none': the scripts send every form with fetch. One that the browser sends by itself, before they run,
# would put the password of the login page in its address.
CONTENT_SECURITY_POLICY = (
    "default-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'self'; "
    "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'; object-src 'none'"
)
PERMISSIONS_POLICY = (
    "accelerometer=(), camera=(), geolocation=(), gyroscope=(), magnetometer=(), microphone=(), "
    "payment=(), usb=(), serial=(), bluetooth=(), hid=(), midi=(), interest-cohort=()"
)

Network = ipaddress.IPv4Network | ipaddress.IPv6Network


# ---------------------------
#   TooManyAttempts
# ---------------------------
class TooManyAttempts(Exception):
    """The client is over the limit of wrong passwords, or has too many checks waiting: 429."""


# ---------------------------
#   LoginLimiter
# ---------------------------
class LoginLimiter:
    """Count the wrong passwords of each address, IPv6 /64 and of all of them.

    An address past its limit is refused; a /64 past it, the clients behind
    one trusted proxy past it, or all clients past the global limit, are
    slowed down only. The scrypt checks already run one at a time; this
    stops one client from guessing for hours, and from keeping the checks
    busy for everyone else, without letting a neighbour of the same /64 lock
    the owner out. Behind a reverse proxy that is not in
    WEBUI_TRUSTED_PROXIES every client has the address of the proxy.
    """

    def __init__(
        self, max_failures: int = LOGIN_MAX_FAILURES, window: float = LOGIN_WINDOW, max_global: int = LOGIN_MAX_GLOBAL
    ) -> None:
        """Allow max_failures wrong passwords per client, and max_global in all, within window seconds."""
        self._max = max_failures
        self._max_global = max_global
        self._window = window
        self._failures: dict[str, list[float]] = {}
        # The failures of each IPv6 /64 and behind each trusted proxy, which only slow down who is there.
        self._networks: dict[str, list[float]] = {}
        self._global: list[float] = []
        # The password checks that each client has waiting or running, and whose turn it is.
        self._asking: Counter[str] = Counter()
        self._turns: dict[str, asyncio.Lock] = {}
        # The last wrong guesses of the programs of each client, as hashes under a key of this run (repeated).
        self._guesses: dict[str, deque[bytes]] = {}
        self._key = secrets.token_bytes(32)

    @asynccontextmanager
    async def turn(self, address: str) -> AsyncIterator[None]:
        """The turn of a password check of the client of address, which has one at a time. Raises TooManyAttempts.

        It looks at the limit once its turn comes, when the wrong ones
        before it have been counted: of a burst of guesses no more than the
        limit are looked at. Past LOGIN_TURNS none waits.
        """
        key = self.client(address)
        if self.blocked(address) or self._asking[key] >= LOGIN_TURNS:
            raise TooManyAttempts()
        self._asking[key] += 1
        try:
            async with self._turns.setdefault(key, asyncio.Lock()):
                if self.blocked(address):
                    raise TooManyAttempts()
                yield
        finally:
            self._asking[key] -= 1
            if not self._asking[key]:
                del self._asking[key], self._turns[key]

    @staticmethod
    def client(address: str) -> str:
        """The client an address belongs to: the address itself, written one way (or the name given).

        An IPv4-mapped address (::ffff:a.b.c.d, from a dual-stack socket) is
        the IPv4 client, as in allowed().
        """
        try:
            ip = ipaddress.ip_address(address)
        except ValueError:
            return address
        if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
            return str(ip.ipv4_mapped)
        return str(ip)

    @staticmethod
    def network(address: str) -> str | None:
        """The IPv6 /64 of an address, or None (IPv4, IPv4-mapped, a name)."""
        try:
            ip = ipaddress.ip_address(address)
        except ValueError:
            return None
        if not isinstance(ip, ipaddress.IPv6Address) or ip.ipv4_mapped is not None:
            return None
        return str(ipaddress.ip_network(f"{ip}/64", strict=False))

    def _recent(self, key: str, now: float, table: dict[str, list[float]] | None = None) -> list[float]:
        """The failures of a client (or, with table, of a /64) within the window."""
        table = self._failures if table is None else table
        recent = [t for t in table.get(key, []) if now - t < self._window]
        if recent:
            table[key] = recent
        else:
            table.pop(key, None)
        return recent

    def _recent_global(self, now: float) -> int:
        """How many failures of all clients are within the window (at most LOGIN_GLOBAL_KEEP)."""
        self._global = [t for t in self._global if now - t < self._window][-LOGIN_GLOBAL_KEEP:]
        return len(self._global)

    def blocked(self, address: str) -> bool:
        """Whether the client of address sent too many wrong passwords lately."""
        return len(self._recent(self.client(address), time.monotonic())) >= self._max

    def delay(self, address: str, proxy: str = "") -> float:
        """How long the next password check of address waits; the longer of the global and the /64 delay.

        Global: 0 below the global limit or for a client without failures;
        past it, the delay doubles every LOGIN_SLOW_STEP failures, from
        LOGIN_SLOW_BASE to LOGIN_SLOW_MAX seconds. When the table of
        clients is full, a client it does not hold may have failed too: it
        waits like one that did. /64: once its addresses sent max_failures
        wrong passwords, every address of it waits LOGIN_SLOW_BASE, doubled
        for every max_failures more, at most LOGIN_SLOW_MAX: a guesser that
        takes a new address for each try is slowed, its neighbours never
        refused. The clients behind one trusted proxy are slowed down
        together in the same way.
        """
        now = time.monotonic()
        waits = [0.0]
        if (network := proxy or self.network(address)) is not None:
            excess = len(self._recent(network, now, self._networks)) - self._max
            if excess >= 0:
                waits.append(min(LOGIN_SLOW_MAX, LOGIN_SLOW_BASE * 2 ** (excess // self._max)))
        excess = self._recent_global(now) - self._max_global
        if excess >= 0 and (self._recent(self.client(address), now) or len(self._failures) >= LOGIN_MAX_ADDRESSES):
            waits.append(min(LOGIN_SLOW_MAX, LOGIN_SLOW_BASE * 2 ** (excess // LOGIN_SLOW_STEP)))
        return float(max(waits))

    def failed(self, address: str, proxy: str = "") -> bool:
        """Count a wrong password of address, which came through proxy; True when it starts slowing down the checks."""
        now = time.monotonic()
        self._global.append(now)
        stopped = self._recent_global(now) == self._max_global
        network = proxy or self.network(address)
        if network is not None:
            self._count(self._networks, network, now)
        self._count(self._failures, self.client(address), now)
        return stopped

    def _count(self, table: dict[str, list[float]], key: str, now: float) -> None:
        """Add a failure of key to table, unless the table is full of recent failures (the global count still holds it)."""
        if key not in table and len(table) >= LOGIN_MAX_ADDRESSES:
            for other in list(table):
                self._recent(other, now, table)
            if len(table) >= LOGIN_MAX_ADDRESSES:
                return
        table.setdefault(key, []).append(now)

    def repeated(self, address: str, guess: str) -> bool:
        """Whether a wrong guess is one that a program of the client of address made already; it is one of them now.

        A program goes on with the password of before, after a change, for
        as long as nobody tells it the new one. It makes the same guess at
        every request, which says nothing new to whoever guesses, and would
        keep its address from logging in all the time.
        """
        client = self.client(address)
        if client not in self._guesses and len(self._guesses) >= LOGIN_MAX_ADDRESSES:
            self._guesses.clear()
        known = self._guesses.setdefault(client, deque(maxlen=self._max))
        digest = hashlib.blake2b(guess.encode(errors="replace"), key=self._key, digest_size=16).digest()
        if digest in known:
            return True
        known.append(digest)
        return False

    def succeeded(self, address: str) -> None:
        """Forget the failures of address after a right password; not those of its /64, which may hold a guesser."""
        self._failures.pop(self.client(address), None)


# ---------------------------
#   RefusalLog
# ---------------------------
class RefusalLog:
    """The lines about refused addresses and host names, at most REFUSED_LOG_MAX per REFUSED_LOG_PERIOD in all.

    Each address or name is logged once an hour already; random names or
    the addresses of an IPv6 /64 would still give a line per request and
    push the audit and the alerts out of the log. Past the cap the lines
    are counted, and the count is logged with the first line of the next
    period.
    """

    def __init__(self, log: Callable[[str], None]) -> None:
        """Write the lines through log."""
        self._log = log
        self._start = -REFUSED_LOG_PERIOD
        self._written = 0
        self._skipped = 0

    def write(self, text: str) -> None:
        """Log one refusal, or count it when the period's lines are used up."""
        now = time.monotonic()
        if now - self._start >= REFUSED_LOG_PERIOD:
            if self._skipped:
                self._log(f"{self._skipped} more refused requests were not logged in the last hour")
            self._start, self._written, self._skipped = now, 0, 0
        if self._written >= REFUSED_LOG_MAX:
            self._skipped += 1
            return
        self._written += 1
        self._log(text)
        if self._written == REFUSED_LOG_MAX:
            self._log(f"{REFUSED_LOG_MAX} refusals logged this hour: the next ones are counted, not logged")


# ---------------------------
#   first_this_hour
# ---------------------------
def first_this_hour(seen: dict[str, float], key: str) -> bool:
    """Whether an address or a name was not in seen for REFUSED_LOG_PERIOD; it is now. seen never grows without end."""
    now = time.monotonic()
    if now - seen.get(key, -REFUSED_LOG_PERIOD) < REFUSED_LOG_PERIOD:
        return False
    if len(seen) > LOGIN_MAX_ADDRESSES:
        seen.clear()
    seen[key] = now
    return True


# ---------------------------
#   MalformedRequests
# ---------------------------
class MalformedRequests(logging.Filter):
    """One line of the RefusalLog for a request that is no valid HTTP, once an hour for each address, instead of aiohttp's own.

    aiohttp logs each with its traceback, a dozen lines, before any login:
    a scanner of the network, or a device that speaks something else, would
    push everything else out of the log. An error of ours goes on to the log.
    """

    def __init__(self, refusals: RefusalLog) -> None:
        """Write there."""
        super().__init__()
        self._refusals = refusals
        self._seen: dict[str, float] = {}

    def filter(self, record: logging.LogRecord) -> bool:
        """Whether a record of aiohttp's server is logged as it is."""
        error = record.exc_info[1] if record.exc_info else None
        if not isinstance(error, HttpProcessingError):
            return True
        address = str(record.args[0]) if isinstance(record.args, tuple) and record.args else "?"
        if first_this_hour(self._seen, address):
            self._refusals.write(f"Refused a request of {address}: it is no valid HTTP, {type(error).__name__} (HFC-725)")
        return False


# ---------------------------
#   SetupCode
# ---------------------------
class SetupCode:
    """The one-time code that creating the first credentials needs, while there are none.

    It is made at the start of the gateway and written to its log only: the
    port may be reached by anyone on the network, the log only by whoever
    runs the container. It ends when the credentials are set.
    """

    def __init__(self) -> None:
        """Make the code."""
        self.code: str | None = self.new()

    @staticmethod
    def new() -> str:
        """A code of 16 hex digits (64 bits), in groups of four."""
        raw = secrets.token_hex(8)
        return "-".join(raw[i : i + 4] for i in range(0, 16, 4))

    def check(self, given: str) -> bool:
        """Whether the code given is this one (dashes, spaces and case do not matter). Constant time."""
        if self.code is None:
            return False
        clean = "".join(c for c in given.lower() if c in "0123456789abcdef")
        return hmac.compare_digest(clean.encode(), self.code.replace("-", "").encode())

    def used(self) -> None:
        """The credentials are set: the code is over."""
        self.code = None


# ---------------------------
#   ResetCode
# ---------------------------
class ResetCode(SetupCode):
    """The one-time code that resets a login which nobody can pass any more, for RESET_S.

    Anybody who reaches the login page can ask for one, and nothing happens
    but a line in the log. The core keeps the code out of what the page
    shows of the log (LogBuffer): there it would be worth a password to
    whoever got hold of a session.
    """

    def __init__(self) -> None:
        """No code until somebody asks for one."""
        super().__init__()
        self.used()
        self._until = 0.0

    def ask(self) -> str | None:
        """A new code, or None while there is one: whoever asks all the time neither ends it nor fills the log."""
        if self.code is not None and time.monotonic() < self._until:
            return None
        self.code, self._until = self.new(), time.monotonic() + RESET_S
        return self.code

    def check(self, given: str) -> bool:
        """Whether the code given is this one, while it lasts, however many wrong ones came before.

        Nobody guesses 64 bits, and with a limit anybody could end the code
        that the owner has just asked for.
        """
        if time.monotonic() >= self._until:
            self.code = None
        return super().check(given)


AUTH: web.AppKey[AuthStore] = web.AppKey("auth", AuthStore)
LOGINS: web.AppKey[LoginLimiter] = web.AppKey("logins", LoginLimiter)
SETUP: web.AppKey[SetupCode] = web.AppKey("setup", SetupCode)
RESET: web.AppKey[ResetCode] = web.AppKey("reset", ResetCode)
TWO_FACTOR: web.AppKey[TwoFactor] = web.AppKey("two_factor", TwoFactor)
TOKEN: web.AppKey[AccessToken] = web.AppKey("token", AccessToken)
PASSWORD_CHECKS: web.AppKey[asyncio.Semaphore] = web.AppKey("password_checks", asyncio.Semaphore)
SLOW_CHECKS: web.AppKey[asyncio.Lock] = web.AppKey("slow_checks", asyncio.Lock)
# The checks of HTTP Basic credentials under way, by client and header: requests that come together share one.
BASIC_CHECKS: web.AppKey[dict[tuple[str, str], asyncio.Task[bool | None]]] = web.AppKey("basic_checks", dict)
FORCE_HTTPS: web.AppKey[bool] = web.AppKey("force_https", bool)
ALLOW: web.AppKey[tuple[Network, ...]] = web.AppKey("allow", tuple)
PROXIES: web.AppKey[tuple[Network, ...]] = web.AppKey("proxies", tuple)
CORE: web.AppKey[aiohttp.ClientSession] = web.AppKey("core", aiohttp.ClientSession)
LOG: web.AppKey[Callable[[str], None]] = web.AppKey("log")
REFUSED: web.AppKey[dict[str, float]] = web.AppKey("refused", dict)
HOSTS: web.AppKey[tuple[str, ...] | None] = web.AppKey("hosts")
REFUSED_HOSTS: web.AppKey[dict[str, float]] = web.AppKey("refused_hosts", dict)
REFUSAL_LOG: web.AppKey[RefusalLog] = web.AppKey("refusal_log", RefusalLog)
# What to say once the port is open.
LISTENING: web.AppKey[str] = web.AppKey("listening", str)
# On a request that a trusted proxy passed on: the address of its client, and that of the proxy.
CLIENT: web.RequestKey[str] = web.RequestKey("client", str)
PROXY: web.RequestKey[str] = web.RequestKey("proxy", str)
# Whether the request is worth something only while its session is open (_session_only).
NEEDS_SESSION: web.RequestKey[bool] = web.RequestKey("needs_session", bool)
# What a proxy adds to the requests that it passes on. X-Forwarded-For is the one with the address of the client.
PROXY_HEADERS = ("X-Forwarded-For", "X-Forwarded-Proto", "X-Forwarded-Host", "X-Real-IP", "Forwarded")


# ---------------------------
#   parse_network
# ---------------------------
def parse_network(text: str) -> Network:
    """A network or an address of a variable. Raises ValueError.

    With WEBUI_HOST=:: the log writes an IPv4 address as ::ffff:a.b.c.d: copied from there, it is the IPv4 one.
    """
    network = ipaddress.ip_network(text, strict=False)
    if isinstance(network, ipaddress.IPv6Network) and network.prefixlen >= 96:
        if (first := network.network_address.ipv4_mapped) is not None:
            return ipaddress.IPv4Network((first, network.prefixlen - 96))
    return network


# ---------------------------
#   parse_allow
# ---------------------------
def parse_allow(text: str | None) -> tuple[Network, ...]:
    """The networks of WEBUI_ALLOW (CIDRs or addresses, by commas or spaces); empty means DEFAULT_ALLOW.

    "private" stands for DEFAULT_ALLOW, so "private 2a02:…::/64" adds a
    network to them; "all" is every address. Raises ValueError on a value
    that is not a network.
    """
    items = (text or "").replace(",", " ").split() or ["private"]
    networks: list[Network] = []
    for item in items:
        word = item.lower()
        if word == "all":
            networks += [ipaddress.ip_network("0.0.0.0/0"), ipaddress.ip_network("::/0")]
        elif word == "private":
            networks += [ipaddress.ip_network(net) for net in DEFAULT_ALLOW]
        else:
            networks.append(parse_network(item))
    return tuple(networks)


# ---------------------------
#   parse_proxies
# ---------------------------
def parse_proxies(text: str | None) -> tuple[Network, ...]:
    """The reverse proxies of WEBUI_TRUSTED_PROXIES (addresses or CIDRs, by commas or spaces); none by default.

    Raises ValueError on a value that is not a network, and on the network
    of every address: whoever reaches the port could then claim to be anybody.
    """
    proxies = tuple(parse_network(item) for item in (text or "").replace(",", " ").split())
    for network in proxies:
        if network.prefixlen == 0:
            raise ValueError(f"{network} is every address, not a proxy")
    return proxies


# ---------------------------
#   plain_address
# ---------------------------
def plain_address(text: str | None) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    """An address without its zone, and as IPv4 when it is one mapped in IPv6; None when it is no address."""
    try:
        ip = ipaddress.ip_address((text or "").split("%")[0])
    except ValueError:
        return None
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        return ip.ipv4_mapped
    return ip


# ---------------------------
#   within
# ---------------------------
def within(address: str | None, networks: tuple[Network, ...]) -> bool:
    """Whether an address is in one of the networks."""
    ip = plain_address(address)
    return ip is not None and any(ip.version == net.version and ip in net for net in networks)


# ---------------------------
#   allowed
# ---------------------------
def allowed(address: str | None, networks: tuple[Network, ...]) -> bool:
    """Whether a client address is loopback or in one of the networks; an IPv4 address mapped in IPv6 counts as IPv4."""
    ip = plain_address(address)
    # The machine itself always: the health check of the container comes from 127.0.0.1.
    return ip is not None and (ip.is_loopback or within(address, networks))


# ---------------------------
#   client_of
# ---------------------------
def client_of(peer: str, forwarded: Sequence[str], proxies: tuple[Network, ...]) -> str | None:
    """The address of the client of a request, as the trusted proxies say it; None when peer is none of them, or does not say it.

    peer is the address that the request came from, forwarded are its
    X-Forwarded-For headers, in their order. Each proxy adds at the end the
    address that it got the request from. So they are read from the end, up
    to the first address that is no trusted proxy: what stands before it is
    only what that one said of itself.
    """
    client = None
    for hop in reversed(",".join(forwarded).split(",")):
        if not within(client or peer, proxies):
            break
        address = plain_address(hop.strip()) or plain_address(host_of(hop))  # some write the port too
        if address is None:  # "unknown", or nothing
            break
        client = str(address)
    return client


# ---------------------------
#   refused_hint
# ---------------------------
def refused_hint(address: str) -> str:
    """What to add to WEBUI_ALLOW for a refused address that may well be on the LAN: a global IPv6 one.

    A LAN with IPv6 gives its hosts global addresses too, and a browser
    prefers them when the NAS's name has an AAAA record. They cannot be
    allowed by default (they are Internet addresses), so the log names
    the /64 to allow.
    """
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return ""
    if not isinstance(ip, ipaddress.IPv6Address) or ip.ipv4_mapped is not None or not ip.is_global:
        return ""
    network = ipaddress.ip_network(f"{ip}/64", strict=False)
    return f" (a global IPv6 address: if it is your LAN's, set WEBUI_ALLOW=private {network})"


# ---------------------------
#   parse_hosts
# ---------------------------
def parse_hosts(text: str | None) -> tuple[str, ...] | None:
    """The host names of WEBUI_HOSTS (by commas or spaces), lower case; "*.example.com" stands for its subdomains.

    None ("any") turns the check off. Raises ValueError on a value that is
    not a host name.
    """
    names: list[str] = []
    for item in (text or "").replace(",", " ").split():
        word = item.lower().rstrip(".")
        if word == "any":
            return None
        bare = word[2:] if word.startswith("*.") else word
        match = _HOST.match(bare)
        if match is None or match.group("name") is None or ":" in bare:
            raise ValueError(f"{item!r} is not a host name")
        names.append(word)
    return tuple(names)


# ---------------------------
#   host_of
# ---------------------------
def host_of(header: str | None) -> str | None:
    """The host name or address of a Host header, lower case and without the port; None when it is not one."""
    match = _HOST.match((header or "").strip())
    if match is None:
        return None
    if match.group("v6") is not None:
        try:
            return str(ipaddress.IPv6Address(match.group("v6")))
        except ValueError:
            return None
    return match.group("name").lower().rstrip(".") or None


# ---------------------------
#   _named
# ---------------------------
def _named(host: str, names: tuple[str, ...]) -> bool:
    """Whether a host name is one of the names of WEBUI_HOSTS, or under one with "*."."""
    return any(host == name or (name.startswith("*.") and host.endswith(name[1:])) for name in names)


# ---------------------------
#   host_allowed
# ---------------------------
def host_allowed(host: str, names: tuple[str, ...] | None) -> bool:
    """Whether a browser may use this host name: an IP address, a name of the LAN, or one of WEBUI_HOSTS."""
    if names is None:
        return True
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        pass
    if host == "localhost" or "." not in host or host.endswith(LOCAL_SUFFIXES):
        return True
    return _named(host, names)


# ---------------------------
#   _is_https
# ---------------------------
def _is_https(request: web.Request) -> bool:
    """Whether the browser reached the web UI over HTTPS, directly or through a reverse proxy.

    The proxy says so in X-Forwarded-Proto. Trusting it only decides
    whether the session cookie is marked Secure and whether FORCE_HTTPS
    lets the request in: a client that fakes it gets a cookie its own
    browser does not send back over HTTP.
    """
    forwarded = request.headers.get("X-Forwarded-Proto", "").split(",")[0].strip().lower()
    return request.secure or forwarded == "https"


# ---------------------------
#   _password_work
# ---------------------------
async def _password_work(request: web.Request, address: str, func: Callable[..., Any], *args: Any) -> Any:
    """Run a password check or change for the client of address in a thread, one at a time.

    Each scrypt hash takes 16 MiB. Without a limit, a burst of wrong logins
    (no session needed) runs one per worker thread and can push the
    container past its memory limit. One at a time also slows down guessing.

    Those of one client wait for each other first (LoginLimiter.turn): a
    burst of parallel guesses would otherwise all pass the limit before the
    first failure is counted. Raises TooManyAttempts past the limit, and
    web.HTTPException when the session that the request needs has ended
    meanwhile (_still_open).
    """
    logins = request.app[LOGINS]
    async with logins.turn(address):
        if wait := logins.delay(address, request.get(PROXY, "")):
            # Past one of the limits: the slowed checks wait one after the other,
            # outside the queue of the checks, so a client without failures goes first.
            async with request.app[SLOW_CHECKS]:
                await asyncio.sleep(wait)
        async with request.app[PASSWORD_CHECKS]:
            if logins.blocked(address):
                raise TooManyAttempts()
            _still_open(request)
            return await asyncio.to_thread(func, *args)


# ---------------------------
#   _log
# ---------------------------
def _log(request: web.Request, text: str) -> None:
    """Log a security event, with the client address."""
    request.app[LOG](f"{text} (from {request.remote or '?'})")


# ---------------------------
#   _failed_login
# ---------------------------
def _failed_login(request: web.Request, address: str) -> None:
    """Count a wrong password (or setup code) of address, and log when it starts slowing down the checks."""
    if request.app[LOGINS].failed(address, request.get(PROXY, "")):
        request.app[LOG](
            f"{LOGIN_MAX_GLOBAL} wrong passwords in {int(LOGIN_WINDOW // 60)} minutes from all clients: "
            "the logins of clients that sent a wrong one are slowed down, open sessions go on (HFC-702)"
        )


# ---------------------------
#   network_filter
# ---------------------------
@web.middleware
async def network_filter(request: web.Request, handler: Handler) -> web.StreamResponse:
    """Answer only the addresses of WEBUI_ALLOW; the others get a bare 403, logged once an hour.

    _serve already closes their connections at accept (admit_address):
    this is the same rule again, for any other way a request comes in, and
    for the clients of the trusted proxies, which are known only now.
    Everything after this has the address of the client in request.remote.
    """
    app, peer = request.app, request.remote or ""
    client = client_of(peer, request.headers.getall("X-Forwarded-For", ()), app[PROXIES])
    if client is not None:
        request[CLIENT], request[PROXY] = client, peer  # here, for the access log: it gets the request as it came
        request = request.clone(remote=client)
    elif within(peer, app[PROXIES]) and any(name in request.headers for name in PROXY_HEADERS):
        if first_this_hour(app[REFUSED], f"proxy {peer}"):
            app[LOG](
                f"WARNING: the proxy {peer} does not say whose requests it passes on: they count as its own. "
                "Let it write the address of the browser in X-Forwarded-For (HFC-727)"
            )
    if admit_address(app, client or peer, request.get(PROXY, "")):
        return await handler(request)
    return web.Response(status=403, text="Forbidden")


# ---------------------------
#   admit_address
# ---------------------------
def admit_address(app: web.Application, address: str, proxy: str = "") -> bool:
    """Whether a client address is in WEBUI_ALLOW (or loopback); a refused one is logged once an hour.

    proxy is the one that passed its request on, if any.
    """
    if allowed(address, app[ALLOW]):
        return True
    address = address or "?"
    if first_this_hour(app[REFUSED], address):
        through = f", through the proxy {proxy}" if proxy else ""
        app[REFUSAL_LOG].write(f"Refused {address}{through}: not in WEBUI_ALLOW{refused_hint(address)} (HFC-722)")
    return False


# ---------------------------
#   admit_connection
# ---------------------------
def admit_connection(app: web.Application, address: str) -> bool:
    """Whether an address may connect: one of WEBUI_ALLOW, or a trusted proxy, for the clients behind it."""
    return within(address, app[PROXIES]) or admit_address(app, address)


# ---------------------------
#   ClientAccessLogger
# ---------------------------
class ClientAccessLogger(AccessLogger):
    """The access log of aiohttp, with the address of the client in the place of that of a trusted proxy."""

    def log(self, request: web.BaseRequest, response: web.StreamResponse, time: float) -> None:
        """Write the line of a request."""
        client = request.get(CLIENT)
        super().log(request if client is None else request.clone(remote=client), response, time)


# ---------------------------
#   host_check
# ---------------------------
@web.middleware
async def host_check(request: web.Request, handler: Handler) -> web.StreamResponse:
    """Answer only the host names of host_allowed: a bare 403 for others, 400 for what is no name (each logged once an hour).

    Against DNS rebinding: a page of a site whose name was pointed at the
    NAS reaches it from the browser with that name in the Host header.
    /healthz answers whatever the name (the health check of Docker).
    """
    if request.path == "/healthz":
        return await handler(request)
    header = request.headers.get("Host", "")
    host = host_of(header)
    if host is None:
        name = header[:100]
        if name and first_this_hour(request.app[REFUSED_HOSTS], name):
            request.app[REFUSAL_LOG].write(f"Refused a request for {name!r}: not a valid host name (HFC-726)")
        return web.Response(status=400, text="Bad Request")
    if host_allowed(host, request.app[HOSTS]):
        return await handler(request)
    if first_this_hour(request.app[REFUSED_HOSTS], host):
        request.app[REFUSAL_LOG].write(
            f"Refused the host name {host[:100]!r}: not a name of the LAN. If it is yours, set WEBUI_HOSTS={host[:100]} (HFC-726)"
        )
    return web.Response(status=403, text="Forbidden")


# ---------------------------
#   security_headers
# ---------------------------
@web.middleware
async def security_headers(request: web.Request, handler: Handler) -> web.StreamResponse:
    """Forbid framing, inline scripts, content sniffing and cross-origin use on every answer."""
    try:
        response = await handler(request)
    except web.HTTPException as exc:
        response = exc
    _add_security_headers(request, response)
    if isinstance(response, web.HTTPException):
        raise response
    return response


# ---------------------------
#   _add_security_headers
# ---------------------------
def _add_security_headers(request: web.Request, response: web.StreamResponse) -> None:
    """The headers of security_headers, on an answer that is not sent yet."""
    headers = response.headers
    headers.setdefault("Content-Security-Policy", CONTENT_SECURITY_POLICY)
    headers.setdefault("X-Content-Type-Options", "nosniff")
    headers.setdefault("Referrer-Policy", "no-referrer")
    headers.setdefault("X-Frame-Options", "DENY")
    headers.setdefault("Cross-Origin-Opener-Policy", "same-origin")
    headers.setdefault("Cross-Origin-Resource-Policy", "same-origin")
    headers.setdefault("Permissions-Policy", PERMISSIONS_POLICY)
    if request.path.startswith("/api/") or request.path == "/metrics":
        headers.setdefault("Cache-Control", "no-store")
    else:
        # Keep the pages and static files, but ask every time (a cheap 304):
        # after an update the browser must not run the old app.js.
        headers.setdefault("Cache-Control", "no-cache")


# ---------------------------
#   https_only
# ---------------------------
@web.middleware
async def https_only(request: web.Request, handler: Handler) -> web.StreamResponse:
    """With FORCE_HTTPS, keep everything but HTTP_PATHS off plain HTTP.

    A page gets https.html, whose script sends the browser to the same
    address over HTTPS, built from the browser's own location: the server
    never builds a redirect from the Host header, which the client sets.
    The API and /metrics answer 403 https_required. No
    Strict-Transport-Security: with a self-signed certificate it would
    turn the warning a browser lets you pass into an error it does not.
    """
    if not request.app[FORCE_HTTPS] or _is_https(request) or request.path in HTTP_PATHS:
        return await handler(request)
    if request.path.startswith("/api/") or request.path == "/metrics" or request.method not in ("GET", "HEAD"):
        return json_error(403, "https_required")
    return web.FileResponse(STATIC_DIR / "https.html", headers={"Cache-Control": "no-store"})


# ---------------------------
#   _session_cookies
# ---------------------------
def _session_cookies(request: web.Request) -> tuple[str, str]:
    """The names of the session cookie over HTTPS and over plain HTTP, each with the port that the browser asked for.

    A browser sends the cookies of a host to every port of it. Two web UIs
    at one name, such as two NAS behind SSH tunnels to localhost, would
    take the session of each other away at every login.
    """
    match = _HOST.match(request.headers.get("Host", "").strip())
    port = match.group("port") if match is not None else None
    end = f"_{port}" if port else ""
    return SECURE_COOKIE + end, PLAIN_COOKIE + end


# ---------------------------
#   _logged_in
# ---------------------------
def _logged_in(request: web.Request) -> bool:
    """Whether a request has the cookie of an open session, that of HTTPS or that of plain HTTP; it counts as used now."""
    auth = request.app[AUTH]
    return any(auth.session_valid(request.cookies.get(name)) for name in _session_cookies(request))


# ---------------------------
#   _basic_right
# ---------------------------
async def _basic_right(request: web.Request, header: str) -> bool | None:
    """Whether HTTP Basic credentials are right; None when their client is refused without a look at them.

    A client has one check at a time (_password_work), and a program
    asks for several things at once. Those that come with the same
    credentials while they are being checked share that check. It
    counts once, whoever waits for it, and nothing is kept.

    A program that goes on with the password or the access token of
    before is no guesser, and would keep its address, behind a reverse
    proxy that of everybody, from logging in. So the same wrong password
    counts once (LoginLimiter.repeated), and is told in the log once an
    hour; a token never does, since nobody guesses 256 bits.

    Nor does a program that is right say anything of who else is at its
    address: the wrong passwords from there are not forgotten, as they
    are after a login, or whoever guesses behind the same reverse proxy
    would have ten new tries at every request of it.
    """
    logins, checks = request.app[LOGINS], request.app[BASIC_CHECKS]
    address = request.remote or ""
    if logins.blocked(address):
        return None

    async def check() -> bool | None:
        """Look at the credentials, and count them."""
        try:
            right = await _password_work(request, address, request.app[AUTH].check_basic, header)
        except TooManyAttempts:
            return None
        if not right and not AccessToken.tried(header):
            new = not logins.repeated(address, header)
            if new:
                _failed_login(request, address)
            if first_this_hour(request.app[REFUSED], f"Basic of {request.remote}") or new:
                _log(request, "Wrong HTTP Basic credentials (HFC-701)")
        return bool(right)

    key = (logins.client(address), header)
    if (under_way := checks.get(key)) is None:
        under_way = checks[key] = asyncio.create_task(check(), name="basic-check")
        under_way.add_done_callback(lambda _: checks.pop(key, None))
    return await asyncio.shield(under_way)  # whoever leaves does not end it for the others


# ---------------------------
#   authentication
# ---------------------------
@web.middleware
async def authentication(request: web.Request, handler: Handler) -> web.StreamResponse:
    """Let a request through with a session, the access token (to read) or Basic credentials; without any set, only the setup.

    A path with a "." or ".." part (also written %2e or after %2f) gets a
    404: the public paths are matched as written, so /static/i18n/../app.js
    would pass as a translation and then be served as app.js.
    """
    auth = request.app[AUTH]
    path = request.path
    parts = path.split("/")
    if "." in parts or ".." in parts:
        raise web.HTTPNotFound()
    if path in PUBLIC_PATHS or path.startswith(PUBLIC_PREFIXES):
        return await handler(request)
    if not auth.enabled:
        # First start: nothing but the setup page until the credentials are made.
        if path.startswith("/api/") or path == "/metrics":
            return json_error(401, "setup_required")
        raise web.HTTPFound("/login")
    if _logged_in(request):
        return await handler(request)
    program = path.startswith("/api/") or path == "/metrics"  # and no browser, which goes to the login page
    header = request.headers.get("Authorization", "")
    if header and request.app[TOKEN].check(header):
        if request.method not in ("GET", "HEAD"):
            return json_error(403, "token_read_only")
        return await handler(request)
    wrong_token = AccessToken.tried(header)
    if wrong_token and first_this_hour(request.app[REFUSED], f"token of {request.remote}"):
        _log(request, "Wrong access token: it was replaced or deleted, or is not written right (HFC-718)")
    basic = header.startswith("Basic ")  # anything else is for somebody else, as what a proxy has for itself
    if basic and request.app[TWO_FACTOR].enabled:
        # A password alone would be a way around the second step. Whether it is right is not told, nor looked at.
        if program and not wrong_token:
            if first_this_hour(request.app[REFUSED], f"password of {request.remote}"):
                _log(
                    request,
                    "HTTP Basic credentials refused: with the two-factor login programs need the access token (HFC-716)",
                )
            return json_error(401, "token_required")
    elif basic:
        right = await _basic_right(request, header)
        if right is None:
            return json_error(429, "too_many_attempts")
        if right:
            return await handler(request)
        await asyncio.sleep(AUTH_FAILURE_DELAY)
    if program:
        # Whoever looks after a program learns what is wrong with what it sends. A page has a session, or none any more.
        return json_error(401, "wrong_token" if wrong_token else "wrong_credentials" if basic else "unauthorized")
    raise web.HTTPFound("/login")


# ---------------------------
#   _page_address
# ---------------------------
def _page_address(origin: str) -> tuple[str, str | None]:
    """The host and port of an Origin, and the host alone; ("", None) when it is no address ("null", "http://[")."""
    try:
        address = urlsplit(origin).netloc.lower()
    except ValueError:
        return "", None
    return address, host_of(address)


# ---------------------------
#   _own_page
# ---------------------------
def _own_page(request: web.Request, origin: str) -> bool:
    """Whether the page of an Origin is this web UI: its address is the one that the request came to.

    A reverse proxy may change that one. It may leave out the port (Nginx
    Proxy Manager before 2.17), or put its own name for the web UI there:
    Apache then gives the browser's in X-Forwarded-Host, and with nginx,
    which says nothing, only WEBUI_HOSTS tells the name. A page of another
    site gains nothing from this: it cannot send that header, nor
    CSRF_HEADER.
    """
    page, name = _page_address(origin)
    if name is None:
        return False
    forwarded = request.headers.get("X-Forwarded-Host", "").split(",")[0].strip()
    for address in (request.host.lower(), forwarded.lower()):
        if address and (page == address or page.startswith(f"{address}:")):
            return True
    names = request.app[HOSTS]
    return names is not None and _named(name, names)


# ---------------------------
#   csrf
# ---------------------------
@web.middleware
async def csrf(request: web.Request, handler: Handler) -> web.StreamResponse:
    """Refuse a change that a page of another site could have sent.

    A change needs the X-Requested-With header, which a page of another
    site cannot send without a CORS preflight (never accepted here), and,
    when the browser sends one, an Origin that is this web UI (_own_page).
    One that is not is logged once an hour, with what to set: behind a
    reverse proxy it may well be the user's own page.

    The API and /metrics also refuse any request, a GET too, that the
    browser marks as sent by another site (Sec-Fetch-Site same-site or
    cross-site): SameSite=Strict counts sites, not ports, so a page of
    another app of the NAS could otherwise read nothing but still keep
    manual control alive through GET /api/status. Pages may be linked.
    """
    if (request.path.startswith("/api/") or request.path == "/metrics") and request.headers.get(
        "Sec-Fetch-Site"
    ) in FOREIGN_SITES:
        return json_error(403, "csrf")
    if request.method in ("GET", "HEAD", "OPTIONS"):
        return await handler(request)
    if request.headers.get(CSRF_HEADER) != "fetch":
        return json_error(403, "csrf")
    origin = request.headers.get("Origin")
    if origin is not None and not _own_page(request, origin):
        origin = origin[:100]
        if first_this_hour(request.app[REFUSED_HOSTS], origin):
            name = _page_address(origin)[1]
            hint = f", or set WEBUI_HOSTS={name}" if name else ""
            request.app[REFUSAL_LOG].write(
                f"Refused a change: the page is {origin!r}, the request came to {request.host[:100]!r} "
                f"(HFC-721). If a reverse proxy is in between, let it pass the Host of the browser{hint}"
            )
        return json_error(403, "csrf")
    return await handler(request)


# ---------------------------
#   _open_session
# ---------------------------
def _open_session(request: web.Request, response: web.Response) -> None:
    """Give the client a new session cookie."""
    secure = _is_https(request)
    response.set_cookie(
        _session_cookies(request)[0 if secure else 1],
        request.app[AUTH].new_session(),
        max_age=SESSION_LIFETIME,
        httponly=True,
        samesite="Strict",
        secure=secure,
        path="/",
    )


# ---------------------------
#   index
# ---------------------------
async def index(request: web.Request) -> web.FileResponse:
    """Serve the page."""
    return web.FileResponse(STATIC_DIR / "index.html")


# ---------------------------
#   login_page
# ---------------------------
async def login_page(request: web.Request) -> web.StreamResponse:
    """Serve the login page (also the first setup), or the main page with a session."""
    auth = request.app[AUTH]
    if auth.enabled and _logged_in(request):
        raise web.HTTPFound("/")
    return web.FileResponse(STATIC_DIR / "login.html")


# ---------------------------
#   healthz
# ---------------------------
async def healthz(request: web.Request) -> web.Response:
    """Answer the health check of Docker: ok when the core answers too. No login."""
    try:
        async with request.app[CORE].get("http://core/healthz", timeout=aiohttp.ClientTimeout(total=10)) as response:
            healthy = response.status == 200
    except (aiohttp.ClientError, TimeoutError):
        healthy = False
    return web.Response(text="ok") if healthy else web.Response(status=503, text="core not answering")


# ---------------------------
#   _right
# ---------------------------
def _right(auth: AuthStore, second: TwoFactor, username: str, password: str, code: str) -> tuple[bool, bool]:
    """Whether the credentials are right, and whether the code is, when one is needed. Blocking (scrypt).

    Raises AuthError("code_locked") as TwoFactor.check does.
    """
    known = auth.check(username, password)
    return known, second.check(code, known) if second.enabled else known


# ---------------------------
#   post_login
# ---------------------------
async def post_login(request: web.Request) -> web.Response:
    """Check the credentials, and the code of the second step, and open a session.

    Which of them was wrong is only in the log: whoever tries passwords
    would learn from the answer that one is right.
    """
    auth, second = request.app[AUTH], request.app[TWO_FACTOR]
    data = await read_json(request)
    if not isinstance(data, dict) or not all(isinstance(data.get(k, ""), str) for k in ("username", "password", "code")):
        return json_error(400, "invalid_document")
    if "username" not in data or "password" not in data:
        return json_error(400, "invalid_document")
    username, code = data["username"], data.get("code", "")
    if second.enabled and not code.strip():
        return json_error(401, "code_required")
    logins = request.app[LOGINS]
    address = request.remote or ""
    if logins.blocked(address):
        return json_error(429, "too_many_attempts")
    left = second.status()["recovery"]
    try:
        known, right = await _password_work(request, address, _right, auth, second, username, data["password"], code)
    except TooManyAttempts:
        return json_error(429, "too_many_attempts")
    except AuthError as err:
        _log(request, "Right password and code, refused after too many wrong codes: only a recovery code is taken (HFC-712)")
        return json_error(403, err.code)
    if not right:
        _failed_login(request, address)
        if known:
            _log(
                request, "WARNING: right password with a wrong code: if it was not you, somebody knows the password (HFC-711)"
            )
        else:
            _log(request, f"Wrong login for {username[:64]!r} (HFC-701)")
        await asyncio.sleep(AUTH_FAILURE_DELAY)
        return json_error(401, "wrong_code_or_credentials" if second.enabled else "wrong_credentials")
    logins.succeeded(address)
    now_left = second.status()["recovery"]
    _log(request, f"Login of {auth.username}" + (f" with a recovery code, {now_left} left" if now_left < left else ""))
    response = web.json_response({"ok": True})
    _open_session(request, response)
    return response


# ---------------------------
#   post_logout
# ---------------------------
async def post_logout(request: web.Request) -> web.Response:
    """Close the session: over HTTPS, which gets both cookies, that of plain HTTP too."""
    response = web.json_response({"ok": True})
    for name, secure in zip(_session_cookies(request), (True, False), strict=True):
        if name in request.cookies:
            request.app[AUTH].end_session(request.cookies[name])
            response.del_cookie(name, path="/", secure=secure)
    return response


# ---------------------------
#   get_auth
# ---------------------------
async def get_auth(request: web.Request) -> web.Response:
    """Whether credentials exist (else the setup is needed), where they come from, and whether the login asks for a code.

    For a session also the username, the state of the second step and that
    of the access token.
    """
    return web.json_response(_auth_status(request, _logged_in(request)))


# ---------------------------
#   _auth_status
# ---------------------------
def _auth_status(request: web.Request, session: bool) -> dict[str, Any]:
    """The state of the login as the page asks for it; before the login, nothing about the account."""
    status = request.app[AUTH].status()
    second = request.app[TWO_FACTOR].status()
    if session:
        return {**status, "two_factor": second, "token": request.app[TOKEN].created}
    return {**status, "username": "", "two_factor": {"enabled": second["enabled"]}}


# ---------------------------
#   _forget_second_step
# ---------------------------
def _forget_second_step(app: web.Application) -> None:
    """Turn the two-factor login off and drop the access token: after a reset, or a new first setup. Blocking. Raises OSError.

    Whoever does either may have lost the phone, or somebody else may have
    had the login: nothing of it stays good.
    """
    app[TWO_FACTOR].off()
    app[TOKEN].remove()


# ---------------------------
#   post_setup
# ---------------------------
async def post_setup(request: web.Request) -> web.Response:
    """Create the first credentials with the setup code from the log, and log in."""
    auth, setup = request.app[AUTH], request.app[SETUP]
    if auth.enabled:
        return json_error(409, "already_set_up")
    data = await read_json(request)
    if not isinstance(data, dict) or not all(isinstance(data.get(k), str) for k in ("code", "username", "password")):
        return json_error(400, "invalid_document")
    logins = request.app[LOGINS]
    address = request.remote or ""
    if logins.blocked(address):
        return json_error(429, "too_many_attempts")
    if not setup.check(data["code"]):
        _failed_login(request, address)
        _log(request, "Wrong setup code (HFC-707)")
        await asyncio.sleep(AUTH_FAILURE_DELAY)
        return json_error(401, "wrong_setup_code")

    def create() -> None:
        auth.set_credentials(data["username"], data["password"], "")
        _forget_second_step(request.app)

    try:
        await _password_work(request, address, create)
    except TooManyAttempts:
        return json_error(429, "too_many_attempts")
    except AuthError as err:
        return json_error(400, err.code)
    except OSError as err:
        _LOGGER.error("Cannot save the credentials (HFC-103): %s", err)
        return json_error(500, "save_failed")
    auth.end_all_sessions()  # here, on the event loop: never in the thread of set_credentials
    logins.succeeded(address)
    setup.used()
    _log(request, f"First setup done: credentials of {auth.username} created")
    response = web.json_response(_auth_status(request, True))
    _open_session(request, response)
    return response


# ---------------------------
#   post_reset
# ---------------------------
async def post_reset(request: web.Request) -> web.Response:
    """Write a code in the log with which the login can be reset (put_reset), for whoever cannot pass it any more."""
    auth, reset = request.app[AUTH], request.app[RESET]
    if not auth.enabled:
        return json_error(409, "setup_required")
    if auth.source == SOURCE_ENV and not request.app[TWO_FACTOR].enabled:
        return json_error(409, "auth_from_env")
    if (code := reset.ask()) is not None:
        what = "turns the two-factor login off" if auth.source == SOURCE_ENV else "sets a new username and password"
        _log(
            request,
            f"LOGIN RESET: this code {what}, for {RESET_S / 60:.0f} minutes: {code}. "
            "If it was not you who asked for it, do nothing: without the code nothing changes",
        )
    return web.json_response({"ok": True})


# ---------------------------
#   put_reset
# ---------------------------
async def put_reset(request: web.Request) -> web.Response:
    """Set new credentials with the code of post_reset, and turn the second step off. Every session ends, but a new one.

    Credentials that come from the environment stay as they are, and the
    login is asked for again: only the second step goes. The limit on wrong
    passwords does not hold here: whoever forgot theirs has tried many.
    """
    auth, reset = request.app[AUTH], request.app[RESET]
    data = await read_json(request)
    if not isinstance(data, dict) or not all(isinstance(data.get(k, ""), str) for k in ("code", "username", "password")):
        return json_error(400, "invalid_document")
    logins = request.app[LOGINS]
    address = request.remote or ""
    if not reset.check(data.get("code", "")):
        if not logins.blocked(address):  # or anybody could fill the log
            _failed_login(request, address)
            _log(request, "Wrong code to reset the login (HFC-713)")
        await asyncio.sleep(AUTH_FAILURE_DELAY)
        return json_error(401, "wrong_reset_code")
    logins.succeeded(address)
    from_env = auth.source == SOURCE_ENV

    def change() -> None:
        if not from_env:
            auth.replace_credentials(data.get("username", ""), data.get("password", ""))
        _forget_second_step(request.app)

    try:
        await _password_work(request, address, change)
    except TooManyAttempts:
        return json_error(429, "too_many_attempts")
    except AuthError as err:  # the code is still good
        return json_error(400, err.code)
    except OSError as err:
        _LOGGER.error("Cannot save the reset of the login (HFC-103): %s", err)
        return json_error(500, "save_failed")
    reset.used()
    auth.end_all_sessions()  # here, on the event loop: never in the thread
    if from_env:
        _log(request, "Login reset: the two-factor login is off, the username and password are those of the variables")
        return web.json_response(_auth_status(request, False))
    _log(request, f"Login reset: new credentials of {auth.username}, two-factor login off, every session ended")
    response = web.json_response(_auth_status(request, True))
    _open_session(request, response)
    return response


# ---------------------------
#   _proven
# ---------------------------
async def _proven(request: web.Request, data: Any, func: Callable[[], T]) -> T:
    """Do something about the login that a session alone may not: with the current password, and a code when one is needed.

    A session may be stolen, or left open. Raises web.HTTPException with
    the answer when it is refused.
    """
    auth, second = request.app[AUTH], request.app[TWO_FACTOR]
    if not isinstance(data, dict) or not all(isinstance(data.get(k, ""), str) for k in ("current", "code")):
        raise _refusal(400, "invalid_document")
    code = data.get("code", "")
    if second.enabled and not code.strip():
        raise _refusal(400, "code_required")
    address = request.remote or ""
    if request.app[LOGINS].blocked(address):
        raise _refusal(429, "too_many_attempts")

    def work() -> tuple[bool, T | None]:
        known, right = _right(auth, second, auth.username, data.get("current", ""), code)
        return (known, func()) if right else (known, None)

    try:
        known, result = await _password_work(request, address, work)
    except TooManyAttempts:
        raise _refusal(429, "too_many_attempts") from None
    except AuthError as err:
        raise _refusal(400, err.code) from err
    except OSError as err:
        _LOGGER.error("Cannot save a change of the login (HFC-103): %s", err)
        raise _refusal(500, "save_failed") from err
    if result is None:
        _failed_login(request, address)
        _log(request, "Wrong " + ("code (HFC-711)" if known else "current password (HFC-703)") + " when changing the login")
        await asyncio.sleep(AUTH_FAILURE_DELAY)
        raise _refusal(400, "wrong_code" if known else "wrong_password")
    return result  # type: ignore[no-any-return]  # _password_work gives back whatever func does


# ---------------------------
#   _refusal
# ---------------------------
def _refusal(status: int, code: str) -> web.HTTPException:
    """json_error as an exception."""
    kinds: dict[int, type[web.HTTPException]] = {
        400: web.HTTPBadRequest,
        401: web.HTTPUnauthorized,
        429: web.HTTPTooManyRequests,
        500: web.HTTPInternalServerError,
    }
    return kinds[status](text=json.dumps(error_body(code)), content_type="application/json")


# ---------------------------
#   _session_only
# ---------------------------
def _session_only(handler: Handler) -> Handler:
    """A handler for a session alone: no program with a password or a token changes how people log in."""

    async def checked(request: web.Request) -> web.StreamResponse:
        request[NEEDS_SESSION] = True
        _still_open(request)
        return await handler(request)

    return checked


# ---------------------------
#   _still_open
# ---------------------------
def _still_open(request: web.Request) -> None:
    """Raise the 401 of a request that needs a session (_session_only) and has none, or none any more.

    A change of the password and a reset of the login end every session. One
    whose request was waiting for its turn just then, behind that very
    change, could still have a token made, or the two-factor login turned on.
    """
    if request.get(NEEDS_SESSION) and not _logged_in(request):
        raise _refusal(401, "unauthorized")


# ---------------------------
#   post_two_factor
# ---------------------------
async def post_two_factor(request: web.Request) -> web.Response:
    """Begin to turn the two-factor login on, with the current password: a new secret for the app, also as a QR code."""
    second = request.app[TWO_FACTOR]
    if second.enabled:
        return json_error(409, "two_factor_on")
    secret = await _proven(request, await read_json(request), second.begin)
    text = app_address(secret, request.app[AUTH].username, host_of(request.headers.get("Host", "")) or "")
    return web.json_response({"secret": secret, "address": text, "qr": matrix(text), "time": time.time()})


# ---------------------------
#   put_two_factor
# ---------------------------
async def put_two_factor(request: web.Request) -> web.Response:
    """Turn the two-factor login on with a code of the app; return the recovery codes. Every other session ends."""
    auth, second = request.app[AUTH], request.app[TWO_FACTOR]
    data = await read_json(request)
    code = data.get("code") if isinstance(data, dict) else None
    if not isinstance(code, str):
        return json_error(400, "invalid_document")
    if second.enabled:
        return json_error(409, "two_factor_on")
    try:
        codes = await _password_work(request, request.remote or "", second.confirm, code)
    except TooManyAttempts:
        return json_error(429, "too_many_attempts")
    except AuthError as err:
        return json_error(400, err.code)
    except OSError as err:
        _LOGGER.error("Cannot save the two-factor login (HFC-103): %s", err)
        return json_error(500, "save_failed")
    auth.end_all_sessions()  # here, on the event loop: never in the thread
    _log(request, "Two-factor login turned on; every other session ended")
    response = web.json_response({"recovery": codes})
    _open_session(request, response)
    return response


# ---------------------------
#   post_two_factor_off
# ---------------------------
async def post_two_factor_off(request: web.Request) -> web.Response:
    """Turn the two-factor login off, with the current password and a code."""
    second = request.app[TWO_FACTOR]

    def off() -> bool:
        second.off()
        return True

    await _proven(request, await read_json(request), off)
    _log(request, "Two-factor login turned off")
    return web.json_response(_auth_status(request, True))


# ---------------------------
#   post_recovery
# ---------------------------
async def post_recovery(request: web.Request) -> web.Response:
    """New recovery codes in the place of those left, with the current password and a code."""
    second = request.app[TWO_FACTOR]
    if not second.enabled:
        return json_error(409, "two_factor_off")
    codes = await _proven(request, await read_json(request), second.renew)
    _log(request, "New recovery codes made, the ones before are over")
    return web.json_response({"recovery": codes})


# ---------------------------
#   post_token
# ---------------------------
async def post_token(request: web.Request) -> web.Response:
    """A new access token for programs, in the place of the one before: with the current password, and a code when needed."""
    token = await _proven(request, await read_json(request), request.app[TOKEN].make)
    _log(request, "New access token made for programs, which read with it")
    return web.json_response({"token": token, "created": request.app[TOKEN].created})


# ---------------------------
#   delete_token
# ---------------------------
async def delete_token(request: web.Request) -> web.Response:
    """Drop the access token. Not while one is being made (post_token): the new file could stay, and count after a restart."""
    try:
        async with request.app[PASSWORD_CHECKS]:
            _still_open(request)
            await asyncio.to_thread(request.app[TOKEN].remove)
    except OSError as err:
        _LOGGER.error("Cannot delete the access token (HFC-103): %s", err)
        return json_error(500, "save_failed")
    _log(request, "Access token deleted")
    return web.json_response(_auth_status(request, True))


# ---------------------------
#   put_auth
# ---------------------------
async def put_auth(request: web.Request) -> web.Response:
    """Change the username and password (with a session). Every session ends; the caller gets a new one."""
    auth = request.app[AUTH]
    data = await read_json(request)
    texts = ("username", "password", "current", "code")
    if not isinstance(data, dict) or not all(isinstance(data.get(k, ""), str) for k in texts):
        return json_error(400, "invalid_document")
    if auth.source == SOURCE_ENV:
        return json_error(400, "auth_from_env")
    try:  # first: a code would be used up for nothing
        username = auth.check_new(data.get("username", ""), password := data.get("password", ""))
    except AuthError as err:
        return json_error(400, err.code)

    def change() -> bool:
        auth.replace_credentials(username, password)
        return True

    await _proven(request, data, change)
    auth.end_all_sessions()  # here, on the event loop: never in the thread of _proven
    _log(request, f"Credentials changed, now for {auth.username}; every other session ended")
    response = web.json_response(_auth_status(request, True))
    _open_session(request, response)
    return response


# ---------------------------
#   forward
# ---------------------------
async def forward(request: web.Request) -> web.StreamResponse:
    """Pass a request that got through the login to the core, with who sent it, and its answer back.

    An answer without a length is one that the core sends while it reads it
    (the CSV of the history): it is passed on in pieces, never held whole.
    """
    path = request.path
    if not (path.startswith("/api/") or path == "/metrics"):
        raise web.HTTPNotFound()
    if path in GATEWAY_API or path.startswith("/api/auth/"):
        # The gateway's own endpoints, with a method they do not take: never the core's.
        raise web.HTTPMethodNotAllowed(request.method, [])
    auth = request.app[AUTH]
    headers = {name: request.headers[name] for name in FORWARD_HEADERS if name in request.headers}
    headers[HEADER_USER] = auth.username
    headers[HEADER_CLIENT] = request.remote or ""
    # Our page sends CSRF_HEADER with whatever it asks for. A program that reads the status all the time, with a password
    # or the token, is no open page: manual control would never end by itself. With the token nothing is.
    token = not _logged_in(request) and request.app[TOKEN].check(request.headers.get("Authorization", ""))
    if token or request.headers.get(CSRF_HEADER) != "fetch":
        headers[HEADER_PROGRAM] = "yes"
    body = await request.read()
    url = "http://core" + request.rel_url.raw_path_qs
    # The core must not be silent for longer than this. The whole answer may take longer: a big file on a slow network.
    timeout = aiohttp.ClientTimeout(total=None, connect=CORE_TIMEOUT_S, sock_read=CORE_TIMEOUT_S)
    begun: web.StreamResponse | None = None
    try:
        async with request.app[CORE].request(
            request.method,
            url,
            data=body or None,
            headers=headers,
            allow_redirects=False,
            timeout=timeout,
        ) as answer:
            back = {name: answer.headers[name] for name in RETURN_HEADERS if name in answer.headers}
            if answer.content_length is not None:
                return web.Response(status=answer.status, body=await answer.read(), headers=back)
            begun = web.StreamResponse(status=answer.status, headers=back)
            _add_security_headers(request, begun)  # now: they leave before security_headers gets the answer
            await begun.prepare(request)
            async for piece in answer.content.iter_chunked(PIECE_BYTES):
                await begun.write(piece)
            return begun
    except (aiohttp.ClientError, TimeoutError) as err:
        if begun is None:
            # Not the path: it comes from the client, and must not write lines of its own in the log.
            _LOGGER.warning("The core did not answer a request (HFC-902): %s", err)
            return json_error(502, "core_unavailable")
        if not isinstance(err, aiohttp.ClientConnectionResetError):  # that one is the browser gone, not the core
            _LOGGER.warning("The core stopped in the middle of an answer (HFC-902): %s", err)
        # Too late for another answer. The connection closes without the end of this one, or the
        # browser would take the part of the file that it has for the whole.
        if request.transport is not None:
            request.transport.abort()
        return begun


# ---------------------------
#   create_gateway
# ---------------------------
def create_gateway(
    core: aiohttp.ClientSession | Callable[[], aiohttp.ClientSession],
    auth: AuthStore,
    log: Callable[[str], None],
    force_https: bool = False,
    allow: tuple[Network, ...] | None = None,
    hosts: tuple[str, ...] | None = (),
    proxies: tuple[Network, ...] = (),
) -> web.Application:
    """Build the gateway around a session to the core (or a function that makes one at startup).

    hosts are the names of WEBUI_HOSTS besides those of the LAN; None lets
    every name in. proxies are those of WEBUI_TRUSTED_PROXIES. The second
    step of the login and the access token are kept next to the
    credentials of auth.
    """
    app = web.Application(
        middlewares=[network_filter, host_check, security_headers, https_only, authentication, csrf],
        client_max_size=CLIENT_MAX_SIZE,
    )
    app[AUTH] = auth
    app[LOGINS] = LoginLimiter()
    app[SETUP] = SetupCode()
    app[RESET] = ResetCode()
    app[TWO_FACTOR] = TwoFactor(auth.path.parent)
    app[TOKEN] = AccessToken(auth.path.parent)
    app[PASSWORD_CHECKS] = asyncio.Semaphore(1)
    app[SLOW_CHECKS] = asyncio.Lock()
    app[BASIC_CHECKS] = {}
    app[FORCE_HTTPS] = force_https
    app[ALLOW] = parse_allow(None) if allow is None else allow
    app[PROXIES] = proxies
    app[LOG] = log
    app[REFUSED] = {}
    app[HOSTS] = hosts
    app[REFUSED_HOSTS] = {}
    app[REFUSAL_LOG] = RefusalLog(log)

    async def core_session(app: web.Application) -> Any:
        app[CORE] = core() if callable(core) else core
        yield
        await app[CORE].close()

    app.cleanup_ctx.append(core_session)

    async def hide_server(request: web.Request, response: web.StreamResponse) -> None:
        response.headers["Server"] = SERVER_NAME

    app.on_response_prepare.append(hide_server)
    router = app.router
    router.add_get("/", index)
    router.add_get("/login", login_page)
    router.add_get("/healthz", healthz)
    router.add_post("/api/login", post_login)
    router.add_post("/api/logout", post_logout)
    router.add_post("/api/setup", post_setup)
    router.add_get("/api/auth", get_auth)
    router.add_put("/api/auth", _session_only(put_auth))
    router.add_post("/api/reset", post_reset)
    router.add_put("/api/reset", put_reset)
    router.add_post("/api/auth/two-factor", _session_only(post_two_factor))
    router.add_put("/api/auth/two-factor", _session_only(put_two_factor))
    router.add_post("/api/auth/two-factor/off", _session_only(post_two_factor_off))
    router.add_post("/api/auth/recovery", _session_only(post_recovery))
    router.add_post("/api/auth/token", _session_only(post_token))
    router.add_delete("/api/auth/token", _session_only(delete_token))
    router.add_static("/static/", STATIC_DIR, show_index=False, follow_symlinks=False)
    router.add_route("*", "/{tail:.*}", forward)
    return app


# ---------------------------
#   CannotListen
# ---------------------------
class CannotListen(OSError):
    """The port cannot be opened: its text says why, and what to change."""

    def __init__(self, host: str, port: int, error: OSError) -> None:
        """Put the reason of the system and a hint together, without the address that Python adds to it."""
        code = error.errno or 0  # negative when it was the name that could not be resolved
        reason = os.strerror(code) if code > 0 else (error.strerror or str(error)).split(" (while")[0]
        hint = {
            errno.EADDRINUSE: "Another program has it: set WEBUI_PORT to a free one",
            errno.EACCES: "The web UI does not run as root: set WEBUI_PORT to 1024 or more",
        }.get(code, "Look at WEBUI_HOST and WEBUI_PORT")
        super().__init__(f"cannot listen on {host} port {port}: {reason}. {hint} (HFC-728)")


# ---------------------------
#   parse_port
# ---------------------------
def parse_port(text: str | None) -> int:
    """The port of WEBUI_PORT; missing or empty is DEFAULT_PORT. Raises ValueError when it is none."""
    text = (text or "").strip()
    if not text:
        return DEFAULT_PORT
    if not re.fullmatch(r"[0-9]{1,5}", text) or not 0 < int(text) < 65536:
        raise ValueError(f"{text[:20]!r}")
    return int(text)


# ---------------------------
#   build
# ---------------------------
def build(env: dict[str, str], log: Callable[[str], None]) -> tuple[web.Application, str, int, ssl.SSLContext | None]:
    """Build the gateway from its environment (as the core gives it): the app, host, port and TLS context.

    A WEBUI_ALLOW that is not valid falls back to the private networks, a
    WEBUI_PORT to the usual port, and a certificate that cannot be read or
    made leaves HTTPS (and the move to it) off: with an error in the log,
    and never a port open wider.
    """
    socket_path = env[CORE_SOCKET_ENV]
    web_dir = Path(env[WEB_DIR_ENV])
    host = env.get("WEBUI_HOST", "").strip() or "0.0.0.0"  # noqa: S104  # nosec B104  # Docker decides what is published
    try:
        port = parse_port(env.get("WEBUI_PORT"))
    except ValueError as err:
        log(f"ERROR: WEBUI_PORT is not a port ({err}); using {DEFAULT_PORT} (HFC-118)")
        port = DEFAULT_PORT
    try:
        allow = parse_allow(env.get("WEBUI_ALLOW"))
    except ValueError as err:
        log(f"ERROR: WEBUI_ALLOW is not valid ({err}); only the private networks are allowed (HFC-118)")
        allow = parse_allow(None)
    try:
        hosts = parse_hosts(env.get("WEBUI_HOSTS"))
    except ValueError as err:
        log(f"ERROR: WEBUI_HOSTS is not valid ({err}); only the names of the LAN are allowed (HFC-118)")
        hosts = ()
    try:
        proxies = parse_proxies(env.get("WEBUI_TRUSTED_PROXIES"))
    except ValueError as err:
        log(f"ERROR: WEBUI_TRUSTED_PROXIES is not valid ({err}); no proxy is trusted (HFC-118)")
        proxies = ()
    context: ssl.SSLContext | None = None
    tls_error = ""
    if env_flag(env, "ENABLE_TLS", True):
        try:
            context = ssl_context(
                web_dir, env.get("TLS_CERT", "").strip(), env.get("TLS_KEY", "").strip(), env.get("OPENSSL_BIN", "openssl")
            )
        except TlsError as err:
            tls_error = str(err)
    # Moving browsers to an HTTPS that failed would lock everyone out.
    force_https = env_flag(env, "FORCE_HTTPS") and not tls_error
    auth = AuthStore(web_dir, env)
    app = create_gateway(
        lambda: aiohttp.ClientSession(connector=aiohttp.UnixConnector(path=socket_path)),
        auth,
        log,
        force_https=force_https,
        allow=allow,
        hosts=hosts,
        proxies=proxies,
    )
    scheme = "HTTPS and HTTP" if context else "HTTP"
    moved = ", HTTP moved to HTTPS" if force_https else ""
    app[LISTENING] = f"hddfancontrol-webui {VERSION}: listening on port {port} ({scheme}{moved}) as uid {os.getuid()}"
    log("Allowed networks: " + ", ".join(str(net) for net in allow))
    if proxies:
        log("Trusted proxies: " + ", ".join(str(net) for net in proxies))
    if tls_error:
        log(f"ERROR: HTTPS is off (HFC-724): {tls_error}")
    for name in QUOTED_VARIABLES:
        if unquoted(env.get(name, "")) != env.get(name, "").strip():
            log(
                f"WARNING: the quotes around {name} are part of it: in a list of the YAML write it without them, - {name}=… (HFC-118)"
            )
    if not auth.enabled:
        log(
            "FIRST SETUP: no username and password are set. Open the web UI and enter this setup code: "
            f"{app[SETUP].code} (a new one at every start)"
        )
    return app, host, port, context


# ---------------------------
#   main
# ---------------------------
def main() -> None:  # pragma: no cover  # the process entry point; build and _serve are tested
    """Run the gateway as started by the core: the socket of the core and the web folder come in the environment."""
    write_utf8()  # what the core reads
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s", stream=sys.stdout)

    def log(text: str) -> None:
        print(text, flush=True)

    app, host, port, context = build(dict(os.environ), log)
    try:
        asyncio.run(_serve(app, host, port, context, env_flag(os.environ, "WEBUI_ACCESS_LOG")))
    except CannotListen as err:  # the core tries again, later each time
        log(f"ERROR: {err}")
        sys.exit(1)


# ---------------------------
#   _serve
# ---------------------------
async def _serve(app: web.Application, host: str, port: int, context: ssl.SSLContext | None, access_log: bool = False) -> None:
    """Serve until SIGTERM or SIGINT; with TLS, one port answers both HTTPS and HTTP (DualListener).

    Without TLS the same listener serves plain HTTP: either way an address
    outside WEBUI_ALLOW is closed at accept, before a byte is read or a
    handshake made, and the connections are limited per address and in all.

    With access_log (WEBUI_ACCESS_LOG) every request of a browser or a
    script is logged; off by default, since the page polls every few
    seconds and would bury everything else.
    """
    runner = web.AppRunner(
        app,
        access_log=logging.getLogger("aiohttp.access") if access_log else None,
        access_log_class=ClientAccessLogger,
        handle_signals=False,
    )
    malformed, server_log = MalformedRequests(app[REFUSAL_LOG]), logging.getLogger("aiohttp.server")
    server_log.addFilter(malformed)
    await runner.setup()
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for signum in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(signum, stop.set)
    listener: DualListener | None = None
    try:
        server = runner.server
        if server is None:  # setup() made it
            raise RuntimeError("the server was not made")
        listener = DualListener(server, host, port, context, admit=lambda address: admit_connection(app, address))
        try:
            await listener.start()
        except OSError as err:
            raise CannotListen(host, port, err) from err
        app[LOG](app[LISTENING])
        await stop.wait()
    finally:
        for signum in (signal.SIGINT, signal.SIGTERM):
            loop.remove_signal_handler(signum)
        if listener is not None:
            await listener.close()
        await runner.cleanup()
        server_log.removeFilter(malformed)


if __name__ == "__main__":  # pragma: no cover
    main()
