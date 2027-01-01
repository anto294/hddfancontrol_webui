"""The gateway: network filter, first setup, login, CSRF, headers, HTTPS and the way to the core."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import logging
import os
import signal
import socket
import threading
import time
import types
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path
from typing import Any

import aiohttp
import pytest
import yarl
from aiohttp import web
from aiohttp.test_utils import TestClient, make_mocked_request
from multidict import CIMultiDict

from hddfancontrol_webui import auth as auth_module
from hddfancontrol_webui import gateway as gateway_module
from hddfancontrol_webui import twofactor
from hddfancontrol_webui.auth import PLAIN_COOKIE, AuthStore
from hddfancontrol_webui.const import HEADER_CLIENT, HEADER_PROGRAM, HEADER_USER, LOGIN_CODE
from hddfancontrol_webui.gateway import (
    AUTH,
    BASIC_CHECKS,
    LOGIN_TURNS,
    LOGINS,
    PASSWORD_CHECKS,
    SETUP,
    TOKEN,
    TWO_FACTOR,
    LoginLimiter,
    ResetCode,
    allowed,
    client_of,
    create_gateway,
    host_allowed,
    parse_allow,
    parse_hosts,
    parse_proxies,
)
from hddfancontrol_webui.twofactor import app_code

FETCH = {"X-Requested-With": "fetch"}
CREDENTIALS = {"WEBUI_USERNAME": "anto", "WEBUI_PASSWORD": "a-long-password"}
GOOD = {"username": "anto", "password": "a-long-password"}

Client = TestClient[Any, Any]


class Gateway:
    """A gateway in front of a fake core on a Unix socket, with what the core received and the log.

    The fake core sends /api/history.csv in two pieces, the second once go_on is set; csv_end says how it ended.
    """

    def __init__(self, client: Client, seen: list[dict[str, Any]], lines: list[str], go_on: asyncio.Event) -> None:
        """Keep the client and the records."""
        self.client = client
        self.seen = seen
        self.lines = lines
        self.go_on = go_on


GatewayMaker = Callable[..., Awaitable[Gateway]]


@pytest.fixture
async def make_gateway(aiohttp_client: Any, tmp_path: Path) -> AsyncIterator[GatewayMaker]:
    """Build a gateway; the fake core answers every path with what it received."""
    runners: list[web.AppRunner] = []
    seen: list[dict[str, Any]] = []
    go_on = asyncio.Event()

    async def csv(request: web.Request) -> web.StreamResponse:
        answer = web.StreamResponse(
            headers={"Content-Type": "text/csv; charset=utf-8", "Content-Disposition": 'attachment; filename="h.csv"'}
        )
        await answer.prepare(request)
        if request.method == "HEAD":
            return answer
        await answer.write(b"a,b\n")
        await go_on.wait()
        if "cut" in request.query:
            assert request.transport is not None
            request.transport.abort()
            return answer
        with contextlib.suppress(ConnectionResetError):  # as the core does
            await answer.write(b"1,2\n" * 100_000)
        return answer

    async def echo(request: web.Request) -> web.StreamResponse:
        body = await request.read()
        record = {
            "method": request.method,
            "path": request.path_qs,
            "headers": dict(request.headers),
            "body": body.decode(),
        }
        seen.append(record)
        if request.path == "/api/history.csv":
            return await csv(request)
        if request.path == "/api/silent":
            await go_on.wait()
        return web.json_response({"core": True, "path": request.path_qs}, status=418 if request.path == "/api/teapot" else 200)

    async def make(
        env: dict[str, str] | None = None,
        force_https: bool = False,
        allow: str | None = None,
        core: bool = True,
        hosts: tuple[str, ...] | None = (),
        proxies: str = "",
    ) -> Gateway:
        socket_path = tmp_path / f"core{len(runners)}.sock"
        if core:
            core_app = web.Application()
            core_app.router.add_route("*", "/{tail:.*}", echo)
            runner = web.AppRunner(core_app)
            await runner.setup()
            await web.UnixSite(runner, str(socket_path)).start()
            runners.append(runner)
        lines: list[str] = []
        web_dir = tmp_path / f"web{len(runners)}"
        web_dir.mkdir(exist_ok=True)
        app = create_gateway(
            lambda: aiohttp.ClientSession(connector=aiohttp.UnixConnector(path=str(socket_path))),
            AuthStore(web_dir, env or {}),
            lines.append,
            force_https=force_https,
            allow=parse_allow(allow),
            hosts=hosts,
            proxies=parse_proxies(proxies),
        )
        client: Client = await aiohttp_client(app)
        return Gateway(client, seen, lines, go_on)

    yield make
    go_on.set()
    for runner in runners:
        await runner.cleanup()


@pytest.fixture(autouse=True)
def _no_delay(monkeypatch: pytest.MonkeyPatch) -> None:
    """No pause after a wrong password in the tests."""
    monkeypatch.setattr(gateway_module, "AUTH_FAILURE_DELAY", 0)


async def logged_in(make_gateway: GatewayMaker, **kwargs: Any) -> Gateway:
    """A gateway with credentials, and a client with a session."""
    gw = await make_gateway(CREDENTIALS, **kwargs)
    assert (await gw.client.post("/api/login", json=GOOD, headers=FETCH)).status == 200
    return gw


def test_parse_allow_and_allowed() -> None:
    """Private networks by default, "all" for every address, mapped IPv4 counted as IPv4; a typo raises."""
    default = parse_allow(None)
    assert allowed("192.168.1.10", default) and allowed("100.101.1.1", default) and allowed("fd00::1", default)
    assert allowed("::ffff:10.0.0.5", default) and allowed("fe80::1%eth0", default)
    assert not allowed("8.8.8.8", default) and not allowed("2001:db8::1", default)
    assert not allowed(None, default) and not allowed("not-an-address", default)
    assert allowed("8.8.8.8", parse_allow("all")) and allowed("2001:db8::1", parse_allow("ALL"))
    only = parse_allow("192.168.1.0/24, 10.1.2.3")
    assert allowed("192.168.1.99", only) and allowed("10.1.2.3", only) and not allowed("10.1.2.4", only)
    assert allowed("127.0.0.1", only) and allowed("::1", only)  # loopback always (the health check)
    more = parse_allow("private, 2a02:1210::/64")
    assert allowed("192.168.1.10", more) and allowed("2a02:1210::5", more) and not allowed("8.8.8.8", more)
    assert set(default) <= set(more)
    # As the log writes it with WEBUI_HOST=::.
    copied = parse_allow("::ffff:203.0.113.9")
    assert allowed("::ffff:203.0.113.9", copied) and allowed("203.0.113.9", copied) and not allowed("203.0.113.8", copied)
    with pytest.raises(ValueError):
        parse_allow("192.168.1.0/33")


async def test_network_filter(make_gateway: GatewayMaker, monkeypatch: pytest.MonkeyPatch) -> None:
    """An address outside WEBUI_ALLOW gets a bare 403, logged once."""
    gw = await make_gateway(CREDENTIALS, allow="10.0.0.0/8")
    real = gateway_module.allowed
    # The test client is on loopback, which is always allowed: count it as a stranger here.
    monkeypatch.setattr(
        gateway_module, "allowed", lambda address, networks: address != "127.0.0.1" and real(address, networks)
    )
    for _ in range(2):
        response = await gw.client.get("/login")
        assert response.status == 403 and await response.text() == "Forbidden"
    assert sum("not in WEBUI_ALLOW" in line for line in gw.lines) == 1
    monkeypatch.setattr(gateway_module, "allowed", real)
    assert (await gw.client.get("/login")).status == 200


def test_parse_proxies() -> None:
    """Addresses and networks by commas or spaces, none by default; a name, a word and every address raise."""
    assert parse_proxies(None) == () == parse_proxies(" ")
    found = parse_proxies("172.18.0.5, 10.9.0.0/24 fd00::5 ::ffff:192.168.1.10")
    assert [str(network) for network in found] == ["172.18.0.5/32", "10.9.0.0/24", "fd00::5/128", "192.168.1.10/32"]
    for bad in ("nginx", "private", "all", "172.18.0.0/33", "0.0.0.0/0", "172.18.0.5 ::/0", "::ffff:0:0/96"):
        with pytest.raises(ValueError):
            parse_proxies(bad)


@pytest.mark.parametrize(
    ("peer", "forwarded", "client"),
    [
        ("172.18.0.5", ["192.168.1.7"], "192.168.1.7"),
        # What the client wrote stands before what the proxy added, in the same header or in one of its own.
        ("172.18.0.5", ["10.0.0.1, 127.0.0.1, 192.168.1.7"], "192.168.1.7"),
        ("172.18.0.5", ["10.0.0.1", "192.168.1.7"], "192.168.1.7"),
        ("172.18.0.5", ["172.18.0.5, 192.168.1.7"], "192.168.1.7"),
        # Two trusted proxies in a row.
        ("172.18.0.5", ["192.168.1.7, 10.9.0.2"], "192.168.1.7"),
        ("172.18.0.5", ["10.0.0.1, 192.168.1.7", "10.9.0.2"], "192.168.1.7"),
        # Nothing but trusted proxies: a browser on the machine of one of them.
        ("172.18.0.5", ["10.9.0.3, 10.9.0.2"], "10.9.0.3"),
        ("172.18.0.5", ["172.18.0.5"], "172.18.0.5"),
        # The ways to write an address.
        ("::ffff:172.18.0.5", ["::ffff:192.168.1.7"], "192.168.1.7"),
        ("172.18.0.5", ["192.168.1.7:51000"], "192.168.1.7"),
        ("172.18.0.5", ["2001:DB8::7"], "2001:db8::7"),
        ("172.18.0.5", ["[2001:db8::7]:51000"], "2001:db8::7"),
        ("172.18.0.5", ["fe80::1%eth0"], "fe80::1"),
        # A proxy that says nothing, or no address: what stands before it is not believed either.
        ("172.18.0.5", [], None),
        ("172.18.0.5", [""], None),
        ("172.18.0.5", ["192.168.1.7, unknown"], None),
        ("172.18.0.5", ["192.168.1.7,"], None),
        ("172.18.0.5", ["192.168.1.7, unknown, 10.9.0.2"], "10.9.0.2"),
        # Nobody else is believed.
        ("172.18.0.6", ["192.168.1.7"], None),
        ("192.168.1.7", ["172.18.0.5"], None),
        ("", ["192.168.1.7"], None),
    ],
)
def test_client_of(peer: str, forwarded: list[str], client: str | None) -> None:
    """X-Forwarded-For counts from its end, up to the first address that is no trusted proxy, and only when one sent it."""
    assert client_of(peer, forwarded, parse_proxies("172.18.0.5 10.9.0.0/24")) == client
    assert client_of(peer, forwarded, ()) is None


async def _logins(gw: Gateway, forwarded: str, password: str = "wrong") -> int:
    """The status of a login with this X-Forwarded-For."""
    body = {"username": "anto", "password": password}
    return (await gw.client.post("/api/login", json=body, headers={**FETCH, "X-Forwarded-For": forwarded})).status


async def test_a_trusted_proxy_says_who_the_client_is(make_gateway: GatewayMaker, monkeypatch: pytest.MonkeyPatch) -> None:
    """The limit on wrong passwords, the log and the audit of the core go by the address of the browser, not by the proxy's."""
    monkeypatch.setattr(gateway_module, "LOGIN_SLOW_BASE", 0)
    gw = await make_gateway(CREDENTIALS, proxies="127.0.0.1")
    for n in range(10):  # another forged address each time, before that of the proxy
        assert await _logins(gw, f"10.6.6.{n}, 192.168.1.7") == 401
    assert await _logins(gw, "10.6.6.99, 192.168.1.7", GOOD["password"]) == 429
    assert await _logins(gw, "192.168.1.8", GOOD["password"]) == 200
    assert sum(line == "Wrong login for 'anto' (HFC-701) (from 192.168.1.7)" for line in gw.lines) == 10
    assert gw.lines[-1] == "Login of anto (from 192.168.1.8)"
    assert (await gw.client.get("/api/status", headers={"X-Forwarded-For": "192.168.1.8"})).status == 200
    assert gw.seen[-1]["headers"][HEADER_CLIENT] == "192.168.1.8"
    # HAProxy adds a line of its own after that of the client.
    two = CIMultiDict([("X-Forwarded-For", "10.6.6.6"), ("X-Forwarded-For", "192.168.1.9")])
    assert (await gw.client.get("/api/status", headers=two)).status == 200
    assert gw.seen[-1]["headers"][HEADER_CLIENT] == "192.168.1.9"
    assert (await gw.client.get("/api/status")).status == 200  # a program on the machine of the proxy
    assert gw.seen[-1]["headers"][HEADER_CLIENT] == "127.0.0.1"
    assert not any("WARNING" in line for line in gw.lines)


async def test_made_up_addresses_behind_a_proxy_wait(make_gateway: GatewayMaker, monkeypatch: pytest.MonkeyPatch) -> None:
    """A new address for each wrong password, as some proxies allow, makes the logins through that proxy slower, not the others."""
    gw = await make_gateway(CREDENTIALS, proxies="127.0.0.1")
    monkeypatch.setattr(gw.client.app[LOGINS], "_max", 2)
    monkeypatch.setattr(gateway_module, "LOGIN_SLOW_BASE", 0.3)
    loop = asyncio.get_running_loop()
    for n in range(2):
        assert await _logins(gw, f"192.168.1.{n}") == 401
    started = loop.time()
    assert await _logins(gw, "192.168.1.9", GOOD["password"]) == 200  # slowed, not refused
    assert loop.time() - started >= 0.3
    monkeypatch.setattr(gateway_module, "LOGIN_SLOW_BASE", 30.0)
    started = loop.time()
    assert (await gw.client.post("/api/login", json=GOOD, headers=FETCH)).status == 200  # from the machine of the proxy itself
    assert loop.time() - started < 20  # at once, but for a busy machine


@pytest.mark.parametrize("proxies", ["", "172.18.0.5"])
async def test_nobody_else_says_who_the_client_is(make_gateway: GatewayMaker, proxies: str) -> None:
    """X-Forwarded-For of an address that is no trusted proxy changes nothing: neither the limit, nor the log."""
    gw = await make_gateway(CREDENTIALS, proxies=proxies)
    for n in range(10):
        assert await _logins(gw, f"192.168.1.{n}") == 401
    assert await _logins(gw, "192.168.1.99", GOOD["password"]) == 429
    assert set(gw.lines) == {"Wrong login for 'anto' (HFC-701) (from 127.0.0.1)"}


async def test_webui_allow_holds_behind_a_trusted_proxy(make_gateway: GatewayMaker) -> None:
    """A browser that WEBUI_ALLOW does not let in gets a bare 403 through the proxy too, logged once with both addresses."""
    gw = await make_gateway(CREDENTIALS, allow="192.168.1.0/24", proxies="127.0.0.1")
    for path in ("/login", "/login", "/healthz", "/static/style.css"):
        refused = await gw.client.get(path, headers={"X-Forwarded-For": "192.168.1.5, 203.0.113.9"})
        assert refused.status == 403 and await refused.text() == "Forbidden"
    assert gw.lines == ["Refused 203.0.113.9, through the proxy 127.0.0.1: not in WEBUI_ALLOW (HFC-722)"]
    assert (await gw.client.get("/login", headers={"X-Forwarded-For": "192.168.1.5"})).status == 200


async def test_a_proxy_that_does_not_name_its_clients_is_in_the_log(make_gateway: GatewayMaker) -> None:
    """Its requests count as its own, with one warning; a request without a sign of a proxy, or from its own machine, gives none."""
    gw = await make_gateway(CREDENTIALS, proxies="127.0.0.1")
    for quiet in ({}, {"X-Forwarded-For": "127.0.0.1", "X-Forwarded-Proto": "https"}):
        assert (await gw.client.get("/login", headers=quiet)).status == 200
    assert gw.lines == []
    for headers in ({"X-Forwarded-Proto": "https"}, {"X-Forwarded-For": "unknown"}, {"X-Real-IP": "192.168.1.7"}):
        assert (await gw.client.get("/login", headers=headers)).status == 200
    assert gw.lines == [
        "WARNING: the proxy 127.0.0.1 does not say whose requests it passes on: they count as its own. "
        "Let it write the address of the browser in X-Forwarded-For (HFC-727)"
    ]


def test_refused_hint() -> None:
    """A refused global IPv6 address gets the /64 to allow; others nothing."""
    hint = gateway_module.refused_hint("2a02:1210:2c00:aa00:1:2:3:4")
    assert "WEBUI_ALLOW=private 2a02:1210:2c00:aa00::/64" in hint
    assert gateway_module.refused_hint("8.8.8.8") == "" == gateway_module.refused_hint("::ffff:8.8.8.8")
    assert gateway_module.refused_hint("fd00::1") == ""
    assert gateway_module.refused_hint("?") == ""


async def test_first_setup(make_gateway: GatewayMaker) -> None:
    """Without credentials only the setup answers; the code of the log creates them and logs in, once."""
    gw = await make_gateway()
    client = gw.client
    code = client.app[SETUP].code
    assert code is not None and len(code) == 19
    assert (await (await client.get("/api/auth")).json())["enabled"] is False
    page = await client.get("/", allow_redirects=False)
    assert page.status == 302 and page.headers["Location"] == "/login"
    api = await client.get("/api/status")
    assert api.status == 401 and (await api.json())["error"] == "setup_required"
    assert (await client.get("/login")).status == 200
    assert gw.seen == []  # nothing reached the core
    body = {"code": "0000-0000-0000-0000", "username": "anto", "password": "a-long-password"}
    wrong = await client.post("/api/setup", json=body, headers=FETCH)
    assert wrong.status == 401 and (await wrong.json())["error"] == "wrong_setup_code"
    assert (await client.post("/api/setup", json={"code": code}, headers=FETCH)).status == 400
    short = await client.post("/api/setup", json={**body, "code": code, "password": "short"}, headers=FETCH)
    assert (await short.json())["error"] == "password_too_short"
    # Dashes, spaces and case do not matter.
    typed = code.upper().replace("-", " ")
    ok = await client.post("/api/setup", json={**body, "code": typed}, headers=FETCH)
    assert ok.status == 200 and (await ok.json())["source"] == "file"
    assert (await client.get("/api/status")).status == 200  # logged in
    again = await client.post("/api/setup", json={**body, "code": typed}, headers=FETCH)
    assert again.status == 409
    assert client.app[SETUP].code is None and not client.app[SETUP].check(typed)
    assert any("First setup done" in line for line in gw.lines) and any("Wrong setup code" in line for line in gw.lines)


async def test_setup_code_attempts_are_limited(make_gateway: GatewayMaker, monkeypatch: pytest.MonkeyPatch) -> None:
    """Too many wrong setup codes from one address are refused without a check."""
    gw = await make_gateway()
    monkeypatch.setattr(gw.client.app[LOGINS], "_max", 2)
    body = {"code": "x", "username": "anto", "password": "a-long-password"}
    for _ in range(2):
        assert (await gw.client.post("/api/setup", json=body, headers=FETCH)).status == 401
    body["code"] = gw.client.app[SETUP].code
    assert (await gw.client.post("/api/setup", json=body, headers=FETCH)).status == 429


async def test_a_wrong_code_before_the_setup_does_not_count_after_it(
    make_gateway: GatewayMaker, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Whoever got it wrong once and then right begins with the usual number of tries."""
    client = (await make_gateway()).client
    monkeypatch.setattr(client.app[LOGINS], "_max", 2)
    assert (await client.post("/api/setup", json={**GOOD, "code": "x"}, headers=FETCH)).status == 401
    assert (await client.post("/api/setup", json={**GOOD, "code": client.app[SETUP].code}, headers=FETCH)).status == 200
    client.session.cookie_jar.clear()
    assert (await client.post("/api/login", json={**GOOD, "password": "nope"}, headers=FETCH)).status == 401
    assert (await client.post("/api/login", json=GOOD, headers=FETCH)).status == 200


async def test_wrong_codes_to_reset_the_login_count_as_wrong_logins(
    make_gateway: GatewayMaker, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Else it would be a place to try for ever without being noticed."""
    client = (await make_gateway(CREDENTIALS)).client
    monkeypatch.setattr(client.app[LOGINS], "_max", 2)
    for _ in range(2):
        assert (await client.put("/api/reset", json={"code": "0000"}, headers=FETCH)).status == 401
    assert (await client.post("/api/login", json=GOOD, headers=FETCH)).status == 429


async def test_login_flow_and_forwarding(make_gateway: GatewayMaker) -> None:
    """Pages and the API need a login; then requests reach the core with who sent them, and nothing a client forged."""
    gw = await make_gateway(CREDENTIALS)
    client = gw.client
    page = await client.get("/", allow_redirects=False)
    assert page.status == 302 and page.headers["Location"] == "/login"
    assert (await client.get("/login")).status == 200
    style = await client.get("/static/style.css")
    assert style.status == 200 and style.headers["Cache-Control"] == "no-cache"
    assert (await client.get("/static/i18n/it.json")).status == 200
    assert (await client.get("/static/app.js", allow_redirects=False)).status == 302
    unauthorized = await client.get("/api/status")
    assert unauthorized.status == 401 and unauthorized.headers["Cache-Control"] == "no-store"
    assert (await (await client.get("/api/auth")).json())["username"] == ""  # nothing before the login
    assert (await client.post("/api/login", json={"username": "anto", "password": "no"}, headers=FETCH)).status == 401
    assert (await client.post("/api/login", json=[], headers=FETCH)).status == 400
    # An integer past Python's limit of digits is a ValueError of the parser: a 400, not a 500 with a traceback.
    huge = await client.post("/api/login", data="9" * 60000, headers={**FETCH, "Content-Type": "application/json"})
    assert huge.status == 400 and (await huge.json())["error"] == "invalid_json"
    # Nor half a surrogate pair, nor a charset that does not exist.
    for body, charset in (
        ('{"username": "\\ud800", "password": "x"}', "utf-8"),
        ('{"username": "a", "password": "x"}', "foo"),
    ):
        content = {**FETCH, "Content-Type": f"application/json; charset={charset}"}
        odd = await client.post("/api/login", data=body, headers=content)
        assert odd.status == 400 and (await odd.json())["error"] == "invalid_json"
    ok = await client.post("/api/login", json=GOOD, headers=FETCH)
    cookie = ok.headers["Set-Cookie"]
    assert ok.status == 200 and "HttpOnly" in cookie and "SameSite=Strict" in cookie
    assert (await client.get("/login", allow_redirects=False)).status == 302
    assert (await client.get("/")).status == 200
    forged = {HEADER_USER: "root", HEADER_CLIENT: "1.2.3.4", "X-Webui-Auth": "{}", "X-Other": "x"}
    response = await client.post("/api/restart?a=1", json={"x": 1}, headers={**FETCH, **forged})
    assert (await response.json()) == {"core": True, "path": "/api/restart?a=1"}
    got = gw.seen[-1]
    assert got["method"] == "POST" and json.loads(got["body"]) == {"x": 1}
    assert got["headers"][HEADER_USER] == "anto" and got["headers"][HEADER_CLIENT] == "127.0.0.1"
    assert all(name not in got["headers"] for name in ("X-Other", "X-Webui-Auth", "Cookie"))
    assert "auth" not in await (await client.get("/api/status")).json()  # the core's answer, as it is
    teapot = await client.get("/api/teapot")
    assert teapot.status == 418
    assert (await client.get("/elsewhere")).status == 404
    assert any("Login of anto" in line for line in gw.lines) and any("Wrong login" in line for line in gw.lines)
    token = cookie.partition("=")[2].partition(";")[0]
    assert client.app[AUTH].session_valid(token)
    out = await client.post("/api/logout", headers=FETCH)
    assert "Max-Age=0" in out.headers["Set-Cookie"] and (await client.get("/api/status")).status == 401
    # The session is over, not only forgotten by this browser: whoever has a copy of the cookie is out too.
    assert not client.app[AUTH].session_valid(token)


async def test_a_body_that_is_no_form_is_refused(make_gateway: GatewayMaker) -> None:
    """A field that is missing or no text is a 400, never an error of ours with its traceback; and no folder is listed."""
    setup, gw = await make_gateway(), await logged_in(make_gateway)
    forms: tuple[tuple[Client, str, str, dict[str, Any]], ...] = (
        (setup.client, "POST", "/api/setup", {"code": "x", "username": "a", "password": "b"}),
        (gw.client, "POST", "/api/login", dict(GOOD)),
        (gw.client, "PUT", "/api/auth", {"username": "a", "password": "b", "current": "c", "code": "d"}),
        (gw.client, "PUT", "/api/reset", {"username": "a", "password": "b", "code": "c"}),
        (gw.client, "POST", "/api/auth/token", {"current": "a", "code": "b"}),
        (gw.client, "PUT", "/api/auth/two-factor", {"code": "a"}),
    )
    for client, method, path, form in forms:
        for body in ([], "text", 5, *({**form, key: value} for key in form for value in (5, None, [], {}))):
            answer = await client.request(method, path, json=body, headers=FETCH)
            assert (answer.status, (await answer.json())["error"]) == (400, "invalid_document"), (path, body)
    for folder in ("/static/", "/static/i18n/"):
        answer = await gw.client.get(folder)
        assert answer.status in (403, 404) and "json" not in await answer.text()


async def test_every_wrong_guess_waits(make_gateway: GatewayMaker, monkeypatch: pytest.MonkeyPatch) -> None:
    """A wrong password or code is answered AUTH_FAILURE_DELAY later, wherever it is asked for."""
    login, setup, stored = await make_gateway(CREDENTIALS), await make_gateway(), await make_gateway()
    first = {**GOOD, "code": stored.client.app[SETUP].code}
    assert (await stored.client.post("/api/setup", json=first, headers=FETCH)).status == 200
    waited: list[float] = []
    real = asyncio.sleep

    async def sleep(delay: float, result: Any = None) -> Any:
        waited.append(delay)
        return await real(0 if delay == 1234.5 else delay, result)

    monkeypatch.setattr(gateway_module, "AUTH_FAILURE_DELAY", 1234.5)
    monkeypatch.setattr(asyncio, "sleep", sleep)
    wrong = {**GOOD, "password": "not-the-password"}
    basic = "Basic " + base64.b64encode(b"anto:not-the-password").decode()
    answers = [
        await login.client.post("/api/login", json=wrong, headers=FETCH),
        await login.client.get("/metrics", headers={"Authorization": basic}),
        await setup.client.post("/api/setup", json={**wrong, "code": "0000"}, headers=FETCH),
        await stored.client.put("/api/auth", json={**GOOD, "current": "not-the-password"}, headers=FETCH),
        await stored.client.put("/api/reset", json={**wrong, "code": "0000"}, headers=FETCH),
    ]
    assert [answer.status for answer in answers] == [401, 401, 401, 400, 401] and waited.count(1234.5) == 5


async def test_headers(make_gateway: GatewayMaker) -> None:
    """Every answer has the security headers and no server version."""
    gw = await make_gateway(CREDENTIALS)
    for path in ("/login", "/nope", "/api/status"):
        response = await gw.client.get(path, allow_redirects=False)
        headers = response.headers
        assert "frame-ancestors 'none'" in headers["Content-Security-Policy"], path
        assert "form-action 'none'" in headers["Content-Security-Policy"], path
        assert headers["X-Content-Type-Options"] == "nosniff" and headers["Cross-Origin-Opener-Policy"] == "same-origin"
        assert "camera=()" in headers["Permissions-Policy"] and headers["Server"] == "hddfancontrol-webui"
        assert headers["Referrer-Policy"] == "no-referrer" and headers["X-Frame-Options"] == "DENY"
        assert headers["Cross-Origin-Resource-Policy"] == "same-origin"


async def test_a_long_answer_is_passed_on_as_it_comes(make_gateway: GatewayMaker) -> None:
    """The CSV reaches the browser while the core still writes it, never held whole, with the headers of every answer."""
    gw = await logged_in(make_gateway)
    response = await asyncio.wait_for(gw.client.get("/api/history.csv"), 5)
    headers = response.headers
    assert response.status == 200 and response.content_type == "text/csv" and "h.csv" in headers["Content-Disposition"]
    assert "Content-Length" not in headers and headers["Cache-Control"] == "no-store"
    assert "frame-ancestors 'none'" in headers["Content-Security-Policy"] and headers["Server"] == "hddfancontrol-webui"
    assert headers["X-Content-Type-Options"] == "nosniff"
    assert await asyncio.wait_for(response.content.readexactly(4), 5) == b"a,b\n"
    gw.go_on.set()
    assert await response.read() == b"1,2\n" * 100_000
    head = await gw.client.head("/api/history.csv")
    assert head.status == 200 and await head.read() == b"" and "h.csv" in head.headers["Content-Disposition"]
    assert (await gw.client.get("/api/status")).status == 200


async def test_a_long_answer_cut_short_is_not_taken_for_whole(
    make_gateway: GatewayMaker, caplog: pytest.LogCaptureFixture
) -> None:
    """The core stops in the middle: the download fails in the browser too, instead of ending as if nothing was missing."""
    gw = await logged_in(make_gateway)
    response = await gw.client.get("/api/history.csv?cut=1")
    assert response.status == 200
    gw.go_on.set()
    with pytest.raises(aiohttp.ClientError):
        await response.read()
    assert "The core stopped in the middle of an answer" in caplog.text and "Traceback" not in caplog.text
    assert (await gw.client.get("/api/status")).status == 200


async def test_a_browser_that_leaves_a_download_is_no_error(
    make_gateway: GatewayMaker, caplog: pytest.LogCaptureFixture
) -> None:
    """Whoever asked goes away before the end: nothing in the log, and the gateway goes on."""
    gw = await logged_in(make_gateway)
    gw.client.server.handler.handler_cancellation = False  # only the server of the tests cancels the handler then
    response = await gw.client.get("/api/history.csv")
    assert await response.content.readexactly(4) == b"a,b\n"
    response.close()
    await asyncio.sleep(0.05)
    gw.go_on.set()
    await asyncio.sleep(0.1)
    assert (await gw.client.get("/api/status")).status == 200
    assert caplog.text == ""


async def test_a_silent_core_is_given_up(make_gateway: GatewayMaker, monkeypatch: pytest.MonkeyPatch) -> None:
    """A core that takes a request and never answers: a 502 after CORE_TIMEOUT_S, not a page that waits for ever."""
    monkeypatch.setattr(gateway_module, "CORE_TIMEOUT_S", 0.2)
    gw = await logged_in(make_gateway)
    response = await asyncio.wait_for(gw.client.get("/api/silent"), 5)
    assert response.status == 502 and (await response.json())["error"] == "core_unavailable"


async def test_csrf(make_gateway: GatewayMaker) -> None:
    """A change without the header, or from another origin, is refused before the core."""
    gw = await logged_in(make_gateway)
    assert (await gw.client.post("/api/restart")).status == 403
    assert (await gw.client.post("/api/restart", headers={**FETCH, "Origin": "http://evil.example"})).status == 403
    assert (await gw.client.post("/api/restart", headers={**FETCH, "Origin": "http://["})).status == 403  # not a 500
    assert gw.seen == []
    assert (await gw.client.post("/api/restart", headers=FETCH)).status == 200


@pytest.mark.parametrize(
    ("host", "forwarded", "origin"),
    [
        (
            "fans.example.com:8443",
            None,
            "https://fans.example.com:8443",
        ),  # the proxy passes the browser's Host: Caddy, Traefik
        ("fans.example.com", None, "https://fans.example.com"),
        ("nas.lan", None, "https://nas.lan:8443"),  # without the port: Nginx Proxy Manager before 2.17
        ("[fd00::1]", None, "https://[fd00::1]:8443"),
        ("webui:28462", "nas.lan:8443", "https://nas.lan:8443"),  # its own name, and the browser's: Apache
        ("webui:28462", "nas.lan, proxy.lan", "https://nas.lan"),
        ("webui:28462", None, "https://fans.example.com:8443"),  # its own name alone: nginx, with WEBUI_HOSTS
        ("webui:28462", None, "https://a.lab.example.org"),
        ("NAS.lan:28462", None, "http://nas.lan:28462"),
    ],
)
async def test_a_change_gets_through_a_reverse_proxy(
    make_gateway: GatewayMaker, host: str, forwarded: str | None, origin: str
) -> None:
    """Whatever name the proxy passes, the page of the web UI is known as its own."""
    gw = await make_gateway(CREDENTIALS, hosts=parse_hosts("fans.example.com *.lab.example.org"))
    headers = {**FETCH, "Host": host, "Origin": origin} | ({} if forwarded is None else {"X-Forwarded-Host": forwarded})
    assert (await gw.client.post("/api/login", json=GOOD, headers=headers)).status == 200
    assert not [line for line in gw.lines if line.startswith("Refused")]


@pytest.mark.parametrize("webui_hosts", ["fans.example.com", "any"])
async def test_a_page_that_is_not_ours_changes_nothing(make_gateway: GatewayMaker, webui_hosts: str) -> None:
    """Another site, another port of the NAS or a name that only looks like ours is refused; the log says it once."""
    gw = await make_gateway(CREDENTIALS, hosts=parse_hosts(webui_hosts))
    host = "nas.lan:28462"
    for origin in (
        "http://evil.example",
        "http://nas.lan:8080",  # another app of the same NAS
        "http://nas.lan",
        "http://nas.lan:284620",
        "http://nas.lan.evil.example:28462",
        "http://192.168.1.77",  # a name of the LAN is not one of the web UI's
        "https://xfans.example.com",
        "https://fans.example.com.evil.example",
        "null",
        "http://[",
        "",
    ):
        for _ in range(2):
            headers = {**FETCH, "Host": host, "Origin": origin, "X-Forwarded-Host": ""}
            response = await gw.client.post("/api/login", json=GOOD, headers=headers)
            assert response.status == 403 and (await response.json())["error"] == "csrf", origin
        assert len([line for line in gw.lines if line.startswith(f"Refused a change: the page is {origin!r}, ")]) == 1
    assert gw.seen == []
    refused = [line for line in gw.lines if line.startswith("Refused")]
    assert refused[0] == (
        "Refused a change: the page is 'http://evil.example', the request came to 'nas.lan:28462' "
        "(HFC-721). If a reverse proxy is in between, let it pass the Host of the browser, or set WEBUI_HOSTS=evil.example"
    )
    assert refused[-1].endswith("let it pass the Host of the browser")  # no name to set
    # A page without an address of its own, as long as a header may be, leaves a line of the usual length.
    await gw.client.post("/api/login", json=GOOD, headers={**FETCH, "Origin": "https://" + "x" * 7000 + ".example"})
    assert len(gw.lines[-1]) < 400


async def test_requests_of_other_sites_never_reach_the_api(make_gateway: GatewayMaker) -> None:
    """A browser marks a request sent by a page of another site (another port of the NAS too): no API, no metrics, even a GET.

    An <img> of another app on the same host could otherwise keep manual
    control alive by asking for the status. The pages of the web UI, a
    link typed or followed, and scripts (no header) are not concerned.
    """
    gw = await logged_in(make_gateway)
    for site in ("same-site", "cross-site"):
        for method, path in (("GET", "/api/status"), ("GET", "/metrics"), ("POST", "/api/restart")):
            response = await gw.client.request(method, path, headers={**FETCH, "Sec-Fetch-Site": site})
            assert response.status == 403 and (await response.json())["error"] == "csrf", (site, path)
    assert gw.seen == []
    for site in ("same-origin", "none"):
        assert (await gw.client.get("/api/status", headers={"Sec-Fetch-Site": site})).status == 200
    assert (await gw.client.get("/api/status")).status == 200
    assert (await gw.client.get("/login", headers={"Sec-Fetch-Site": "cross-site"})).status == 200  # a page may be linked


async def test_basic_auth_and_metrics(make_gateway: GatewayMaker, monkeypatch: pytest.MonkeyPatch) -> None:
    """Scripts and Prometheus send Basic credentials; wrong ones count as wrong logins."""
    gw = await make_gateway(CREDENTIALS)
    good = "Basic " + base64.b64encode(b"anto:a-long-password").decode()
    bad, worse, worst = ("Basic " + base64.b64encode(f"anto:{x}".encode()).decode() for x in "xyz")
    assert (await gw.client.get("/metrics")).status == 401
    assert (await gw.client.get("/metrics", headers={"Authorization": good})).status == 200
    monkeypatch.setattr(gw.client.app[LOGINS], "_max", 3)
    # A right one in between forgives nothing: whoever guesses may have the address of a program, behind a proxy.
    for header, status in ((bad, 401), (good, 200), (worse, 401), (good, 200), ("Basic !", 401), (good, 429), (worst, 429)):
        assert (await gw.client.get("/api/status", headers={"Authorization": header})).status == status
    gw.client.app[LOGINS].succeeded("127.0.0.1")  # as a login does
    assert (await gw.client.get("/metrics", headers={"Authorization": good})).status == 200


async def test_only_the_page_is_an_open_page(make_gateway: GatewayMaker) -> None:
    """A program that read the status with the password kept manual control alive for good, as a page that is never closed."""
    gw = await make_gateway(CREDENTIALS)
    client = gw.client
    await said(client.post("/api/login", json=GOOD, headers=FETCH))
    token = (await said(client.post("/api/auth/token", json={"current": GOOD["password"]}, headers=FETCH)))["token"]
    session = client.session.cookie_jar.filter_cookies(client.make_url("/"))
    client.session.cookie_jar.clear()
    basic = {"Authorization": "Basic " + base64.b64encode(b"anto:a-long-password").decode()}
    bearer = {"Authorization": f"Bearer {token}"}
    gw.seen.clear()
    for cookies, headers in (
        (session, FETCH),  # the page
        ({}, {**basic, **FETCH}),  # the page, behind a proxy that logs in
        (session, {}),  # the address typed in a browser
        ({}, basic),
        ({}, bearer),
        ({}, {**bearer, **FETCH}),  # a panel that only reads cannot begin manual control, nor keep that of others
    ):
        assert (await client.get("/api/status", headers=headers, cookies=cookies)).status == 200
    assert [HEADER_PROGRAM in record["headers"] for record in gw.seen] == [False, False, True, True, True, True]


async def test_an_old_token_keeps_nobody_from_logging_in(make_gateway: GatewayMaker, monkeypatch: pytest.MonkeyPatch) -> None:
    """A program goes on with the token of before: ten times, and its address, that of a proxy too, was blocked for its owner."""
    gw = await make_gateway(CREDENTIALS)
    client, limiter = gw.client, gw.client.app[LOGINS]
    monkeypatch.setattr(gateway_module, "AUTH_FAILURE_DELAY", 0)
    monkeypatch.setattr(limiter, "_max", 2)
    await said(client.post("/api/login", json=GOOD, headers=FETCH))
    current = {"current": GOOD["password"]}
    old, new = [(await said(client.post("/api/auth/token", json=current, headers=FETCH)))["token"] for _ in range(2)]
    client.session.cookie_jar.clear()
    gw.lines.clear()

    def basic(text: str) -> str:
        return "Basic " + base64.b64encode(text.encode()).decode()

    assert (await client.get("/metrics", headers={"Authorization": f"Bearer {new}"})).status == 200
    # As Bearer, as the password of what knows no other, and what a proxy has for itself.
    for header, told in (
        (f"Bearer {old}", "wrong_token"),
        (basic(f"x:{old}"), "wrong_token"),
        ("Negotiate YII", "unauthorized"),
        ("Bearer eyJhbGciOiJSUzI1NiJ9.e30.x", "wrong_token"),
    ):
        for _ in range(3):
            assert await said(client.get("/api/status", headers={"Authorization": header}), 401) == told
    assert limiter._failures == {} and limiter._global == []
    assert len(gw.lines) == 1 and "Wrong access token" in gw.lines[0]  # once an hour, not at every request
    # Whatever has another shape is a password, and a wrong one counts.
    for wrong in (old[:-1], f"{old}x", old.replace("hfc_", "hfd_")):
        assert (
            await said(client.get("/api/status", headers={"Authorization": basic(f"x:{wrong}")}), 401) == "wrong_credentials"
        )
        assert len(limiter._failures["127.0.0.1"]) == 1
        limiter.succeeded("127.0.0.1")
    assert await said(client.post("/api/login", json=GOOD, headers=FETCH)) == {"ok": True}


async def test_a_program_with_the_old_password_keeps_nobody_from_logging_in(
    make_gateway: GatewayMaker, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It makes the same guess at every request: once, for whoever counts them. Another one is another guess."""
    gw = await make_gateway(CREDENTIALS)
    client, limiter = gw.client, gw.client.app[LOGINS]
    monkeypatch.setattr(gateway_module, "AUTH_FAILURE_DELAY", 0)
    monkeypatch.setattr(limiter, "_max", 3)
    clock = {"now": time.monotonic()}
    monkeypatch.setattr(gateway_module.time, "monotonic", lambda: clock["now"])

    async def tried(password: str) -> int:
        header = {"Authorization": "Basic " + base64.b64encode(f"anto:{password}".encode()).decode()}
        return (await client.get("/api/status", headers=header)).status

    def told() -> int:
        return sum("Wrong HTTP Basic credentials" in line for line in gw.lines)

    assert [await tried("the-old-one") for _ in range(6)] == [401] * 6
    assert len(limiter._failures["127.0.0.1"]) == len(limiter._global) == told() == 1
    await said(client.post("/api/login", json=GOOD, headers=FETCH))  # its owner, from the same address
    client.session.cookie_jar.clear()
    clock["now"] += 3601
    assert [await tried("the-old-one") for _ in range(3)] == [401] * 3
    assert told() == 2 and not limiter._recent("127.0.0.1", clock["now"])  # still there, and said once an hour
    # Two programs with a password of before each, one after the other, are no guessers either.
    assert [await tried(password) for password in ("older", "the-old-one") * 3] == [401] * 6
    assert len(limiter._failures["127.0.0.1"]) == 1 and told() == 3
    # Whoever tries other ones is stopped, also at one of them that was tried before.
    assert [await tried(password) for password in ("a", "b", "c", "a", "a-long-password")] == [401, 401, 429, 429, 429]
    assert await said(client.post("/api/login", json=GOOD, headers=FETCH), 429) == "too_many_attempts"


def test_the_guesses_that_are_remembered_are_few(monkeypatch: pytest.MonkeyPatch) -> None:
    """Of many clients, and of each: a table that is full starts again, and a guess counts once more at worst."""
    monkeypatch.setattr(gateway_module, "LOGIN_MAX_ADDRESSES", 2)
    limiter = LoginLimiter(max_failures=2)
    assert [limiter.repeated("a", guess) for guess in "xyxyzx"] == [False, False, True, True, False, False]
    assert limiter.repeated("::ffff:10.0.0.1", "x") is False and limiter.repeated("10.0.0.1", "x") is True
    assert limiter.repeated("a", "x") is True and limiter.repeated("c", "x") is False
    assert limiter.repeated("a", "x") is False
    assert limiter.repeated("a", "the-old-one") is False and "the-old-one" not in repr(vars(limiter))


async def test_a_program_asks_for_several_things_at_once(make_gateway: GatewayMaker, monkeypatch: pytest.MonkeyPatch) -> None:
    """A client has one password check at a time: they share it, or wait for it. They got 429, with the right password too."""
    gw = await make_gateway(CREDENTIALS)
    app = gw.client.app
    good, other = ("Basic " + base64.b64encode(f"anto{space}:a-long-password".encode()).decode() for space in ("", " "))
    bad = "Basic " + base64.b64encode(b"anto:x").decode()
    checks: list[str] = []
    real = app[AUTH].check_basic
    monkeypatch.setattr(app[AUTH], "check_basic", lambda header: checks.append(header) or real(header))
    look, barrier = gateway_module._basic_right, asyncio.Barrier(1)

    async def together(request: web.Request, header: str) -> bool | None:
        await barrier.wait()  # until all of them have come
        return await look(request, header)

    monkeypatch.setattr(gateway_module, "_basic_right", together)

    async def at_once(*headers: str) -> list[int]:
        """The answers to requests that come at the same moment."""
        nonlocal barrier
        barrier = asyncio.Barrier(len(headers))
        ask = [gw.client.get("/api/status", headers={"Authorization": header}) for header in headers]
        return [answer.status for answer in await asyncio.gather(*ask)]

    assert await at_once(good, good, good) == [200] * 3 and checks == [good]
    assert await at_once(good) == [200] and checks == [good] * 2  # nothing is kept for later
    # Three times the same guess is one: it is counted, and written in the log, once.
    assert await at_once(bad, bad, bad) == [401] * 3 and checks[2:] == [bad]
    assert [len(times) for times in app[LOGINS]._failures.values()] == [1]
    assert len([line for line in gw.lines if "Wrong HTTP Basic credentials" in line]) == 1
    # Two different ones are two checks, one after the other.
    assert await at_once(good, other) == [200, 200] and sorted(checks[3:]) == sorted([good, other]) and app[BASIC_CHECKS] == {}
    # And whoever logs in from the address of a program waits for its check: "try again in 15 minutes" would be wrong.
    begun, go_on = threading.Event(), threading.Event()

    def slow(header: str) -> bool:
        begun.set()
        return go_on.wait(5) and real(header)

    monkeypatch.setattr(app[AUTH], "check_basic", slow)
    program = asyncio.create_task(at_once(good))
    await asyncio.to_thread(begun.wait, 5)
    login = asyncio.create_task(said(gw.client.post("/api/login", json=GOOD, headers=FETCH)))
    await asyncio.sleep(0.05)
    assert not login.done()
    go_on.set()
    assert await program == [200] and await login == {"ok": True}
    monkeypatch.setattr(app[AUTH], "check_basic", lambda header: checks.append(header) or real(header))
    # Whoever leaves while they are being checked does not end the check of the others.
    first, second = (asyncio.create_task(look(make_mocked_request("GET", "/", app=app), good)) for _ in range(2))
    await asyncio.sleep(0)
    first.cancel()
    assert await second is True and first.cancelled()


async def test_change_credentials(make_gateway: GatewayMaker, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Credentials made at the setup can be changed with the current password, with a session only.

    Every other session ends, on the event loop after the change: a request
    of a stolen session running meanwhile cannot put its session back.
    """
    import threading

    gw = await make_gateway()
    client = gw.client
    ended: list[threading.Thread] = []
    real_end = AuthStore.end_all_sessions

    def end(self: AuthStore) -> None:
        ended.append(threading.current_thread())
        real_end(self)

    monkeypatch.setattr(AuthStore, "end_all_sessions", end)
    stolen = client.app[AUTH].new_session()
    code = client.app[SETUP].code
    await client.post("/api/setup", json={"code": code, **GOOD}, headers=FETCH)
    assert len(ended) == 1 and not client.app[AUTH].session_valid(stolen)
    stolen = client.app[AUTH].new_session()
    assert (await client.put("/api/auth", json={"username": 1}, headers=FETCH)).status == 400
    wrong = await client.put(
        "/api/auth", json={"username": "x", "password": "another-password", "current": "no"}, headers=FETCH
    )
    assert (await wrong.json())["error"] == "wrong_password"
    body = {"username": "new", "password": "another-password", "current": "a-long-password"}
    ok = await client.put("/api/auth", json=body, headers=FETCH)
    assert ok.status == 200 and (await ok.json())["username"] == "new"
    assert len(ended) == 2 and all(thread is threading.main_thread() for thread in ended)
    assert not client.app[AUTH].session_valid(stolen)
    assert (await (await client.get("/api/auth")).json())["username"] == "new"  # still logged in
    removed = await client.delete("/api/auth", json={"current": "another-password"}, headers=FETCH)
    assert removed.status == 405 and gw.seen == []  # credentials cannot be removed, and the core never sees it
    client.session.cookie_jar.clear()
    assert (await client.put("/api/auth", json=body, headers=FETCH)).status == 401
    assert any("Credentials changed" in line for line in gw.lines)


class Phone:
    """The app on the phone, and the clock of the NAS, which goes on by a step at every code."""

    def __init__(self) -> None:
        """Nothing scanned yet."""
        self.now, self.secret = 1_800_000_000.0, ""

    def time(self) -> float:
        """What the NAS takes for the time."""
        return self.now

    monotonic = time

    def code(self) -> str:
        """The next code that the app shows."""
        self.now += 30
        return app_code(base64.b32decode(self.secret), int(self.now) // 30)


@pytest.fixture
def phone(monkeypatch: pytest.MonkeyPatch) -> Phone:
    """A phone whose app has what the page shows as a QR code."""
    phone = Phone()
    monkeypatch.setattr(twofactor, "time", phone)
    return phone


async def said(answer: Awaitable[Any], status: int = 200) -> Any:
    """The document of an answer with this status; of an error, its code."""
    response = await answer
    assert response.status == status, await response.text()
    data = await response.json()
    return data if status == 200 else data["error"]


async def turn_on(client: Client, phone: Phone) -> list[str]:
    """Turn the two-factor login on, as the page does; return the recovery codes."""
    begun = await said(client.post("/api/auth/two-factor", json={"current": GOOD["password"]}, headers=FETCH))
    phone.secret = begun["secret"]
    assert begun["secret"] in begun["address"] and len(begun["qr"]) == len(begun["qr"][0]) >= 41 and begun["time"] > 0
    recovery: list[str] = (await said(client.put("/api/auth/two-factor", json={"code": phone.code()}, headers=FETCH)))[
        "recovery"
    ]
    return recovery


@pytest.mark.parametrize("from_env", [True, False])
async def test_the_two_factor_login(make_gateway: GatewayMaker, tmp_path: Path, phone: Phone, from_env: bool) -> None:
    """With credentials of either kind: turned on with a code of the app, asked for at every login, turned off with one."""
    gateway = await make_gateway(CREDENTIALS if from_env else {})
    client, auth = gateway.client, gateway.client.app[AUTH] if gateway.client.app else None
    assert auth is not None
    if not from_env:
        auth.set_credentials(GOOD["username"], GOOD["password"], "")
    assert (await said(client.get("/api/auth")))["two_factor"] == {"enabled": False}
    await said(client.post("/api/login", json=GOOD, headers=FETCH))
    other = auth.new_session()
    wrong = client.post("/api/auth/two-factor", json={"current": "wrong"}, headers=FETCH)
    assert await said(wrong, 400) == "wrong_password"
    recovery = await turn_on(client, phone)
    state = await said(client.get("/api/auth"))
    assert state["two_factor"] == {"enabled": True, "since": int(phone.now), "recovery": 10} and state["token"] is None
    assert not auth.session_valid(other) and (await client.get("/api/status")).status == 200  # this one goes on
    for again in (
        client.post("/api/auth/two-factor", json={}, headers=FETCH),
        client.put("/api/auth/two-factor", json={"code": "1"}, headers=FETCH),
    ):
        assert await said(again, 409) == "two_factor_on"
    # The login: nothing tells which part was wrong, but the log.
    client.session.cookie_jar.clear()
    assert await said(client.get("/api/auth")) == {
        "enabled": True,
        "source": "environment" if from_env else "file",
        "username": "",
        "two_factor": {"enabled": True},
    }
    assert await said(client.post("/api/login", json=GOOD, headers=FETCH), 401) == "code_required"
    for body in (
        {**GOOD, "code": "000000"},
        {**GOOD, "password": "wrong", "code": phone.code()},
        {**GOOD, "username": "x", "code": recovery[0]},
    ):
        assert await said(client.post("/api/login", json=body, headers=FETCH), 401) == "wrong_code_or_credentials"
    warnings = [line for line in gateway.lines if "right password with a wrong code" in line]
    assert len(warnings) == 1 and (await client.get("/api/status")).status == 401
    code = phone.code()
    await said(client.post("/api/login", json={**GOOD, "code": code}, headers=FETCH))
    assert (await client.get("/api/status")).status == 200
    client.session.cookie_jar.clear()
    assert (
        await said(client.post("/api/login", json={**GOOD, "code": code}, headers=FETCH), 401) == "wrong_code_or_credentials"
    )
    await said(client.post("/api/login", json={**GOOD, "code": recovery[0]}, headers=FETCH))
    logins = [line for line in gateway.lines if line.startswith("Login of anto")]
    assert "recovery" not in logins[-2] and "with a recovery code, 9 left" in logins[-1]
    # Every change of the login: with the password and a code.
    changes = [("POST", "/api/auth/recovery"), ("POST", "/api/auth/two-factor/off"), ("POST", "/api/auth/token")]
    for method, url in changes if from_env else (*changes, ("PUT", "/api/auth")):
        new = {"username": "new", "password": "another-password"} if method == "PUT" else {}
        for proof, error in (
            ({"current": GOOD["password"]}, "code_required"),
            ({"current": GOOD["password"], "code": "000000"}, "wrong_code"),
            ({"current": "wrong", "code": phone.code()}, "wrong_password"),
            ({"current": 1}, "invalid_document"),
        ):
            assert await said(client.request(method, url, json={**new, **proof}, headers=FETCH), 400) == error, (url, proof)
        client.app[LOGINS]._failures.clear()  # ten by now
    if not from_env:
        # New credentials that cannot be used do not use the code up.
        short = {"username": "anto", "password": "short", "current": GOOD["password"], "code": phone.code()}
        assert await said(client.put("/api/auth", json=short, headers=FETCH), 400) == "password_too_short"
        await said(client.put("/api/auth", json={**short, "password": GOOD["password"]}, headers=FETCH))
    proof = {"current": GOOD["password"], "code": phone.code()}
    codes = (await said(client.post("/api/auth/recovery", json=proof, headers=FETCH)))["recovery"]
    assert len(codes) == 10 and not set(codes) & set(recovery)
    assert (await said(client.get("/api/auth")))["two_factor"]["recovery"] == 10
    off = client.post("/api/auth/two-factor/off", json={**proof, "code": codes[3]}, headers=FETCH)
    assert (await said(off))["two_factor"] == {"enabled": False, "since": None, "recovery": 0}
    assert await said(client.post("/api/auth/recovery", json={}, headers=FETCH), 409) == "two_factor_off"
    client.session.cookie_jar.clear()
    await said(client.post("/api/login", json=GOOD, headers=FETCH))
    log = "\n".join(gateway.lines)
    assert phone.secret not in log and not any(code in log for code in (*recovery, *codes))
    for line in ("turned on", "turned off", "New recovery codes"):
        assert line in log


async def test_a_two_factor_login_that_was_not_confirmed(make_gateway: GatewayMaker, phone: Phone) -> None:
    """A wrong code of the app, or one that comes too late: it stays off, and the login as it was."""
    client = (await make_gateway(CREDENTIALS)).client
    await said(client.post("/api/login", json=GOOD, headers=FETCH))
    assert await said(client.put("/api/auth/two-factor", json={"code": "123456"}, headers=FETCH), 400) == "two_factor_expired"
    begun = await said(client.post("/api/auth/two-factor", json={"current": GOOD["password"]}, headers=FETCH))
    phone.secret = begun["secret"]
    assert await said(client.put("/api/auth/two-factor", json={"code": "nonsense"}, headers=FETCH), 400) == "wrong_code"
    assert await said(client.put("/api/auth/two-factor", json={"code": 1}, headers=FETCH), 400) == "invalid_document"
    code = phone.code()
    phone.now += 3600
    assert await said(client.put("/api/auth/two-factor", json={"code": code}, headers=FETCH), 400) == "two_factor_expired"
    assert (await said(client.get("/api/auth")))["two_factor"]["enabled"] is False
    client.session.cookie_jar.clear()
    await said(client.post("/api/login", json=GOOD, headers=FETCH))


async def test_too_many_wrong_codes(make_gateway: GatewayMaker, phone: Phone, monkeypatch: pytest.MonkeyPatch) -> None:
    """Somebody knows the password and guesses the code: from then on only a recovery code lets the owner in."""
    monkeypatch.setattr(twofactor, "MAX_FAILURES", 2)
    client = (await make_gateway(CREDENTIALS)).client
    await said(client.post("/api/login", json=GOOD, headers=FETCH))
    recovery = await turn_on(client, phone)
    for _ in range(2):
        await said(client.post("/api/login", json={**GOOD, "code": "000000"}, headers=FETCH), 401)
    assert await said(client.post("/api/login", json={**GOOD, "code": phone.code()}, headers=FETCH), 403) == "code_locked"
    body = {"current": GOOD["password"], "code": phone.code()}
    assert await said(client.post("/api/auth/two-factor/off", json=body, headers=FETCH), 400) == "code_locked"
    await said(client.post("/api/login", json={**GOOD, "code": recovery[0]}, headers=FETCH))
    await said(client.post("/api/login", json={**GOOD, "code": phone.code()}, headers=FETCH))


async def test_programs_and_the_two_factor_login(make_gateway: GatewayMaker, phone: Phone) -> None:
    """The access token reads, and nothing else; a password alone is a way around the second step no more."""
    gateway = await make_gateway(CREDENTIALS)
    client = gateway.client
    basic = {"Authorization": "Basic " + base64.b64encode(b"anto:a-long-password").decode()}
    assert (
        await said(client.post("/api/auth/token", json={"current": GOOD["password"]}, headers={**FETCH, **basic}), 401)
        == "unauthorized"
    )
    await said(client.post("/api/login", json=GOOD, headers=FETCH))
    made = await said(client.post("/api/auth/token", json={"current": GOOD["password"]}, headers=FETCH))
    recovery = await turn_on(client, phone)
    assert (await said(client.get("/api/auth")))["token"] == made["created"]
    client.session.cookie_jar.clear()
    pages = len(gateway.seen)
    bearer = {"Authorization": f"Bearer {made['token']}"}
    as_password = {"Authorization": "Basic " + base64.b64encode(f"x:{made['token']}".encode()).decode()}
    for headers in (bearer, as_password):
        for url in ("/metrics", "/api/status"):
            assert (await client.get(url, headers=headers)).status == 200
        assert await said(client.put("/api/settings", json={}, headers={**headers, **FETCH}), 403) == "token_read_only"
        # Nothing about the login with it: it takes a session.
        for method, url in (("POST", "/api/auth/token"), ("DELETE", "/api/auth/token"), ("POST", "/api/auth/two-factor/off")):
            assert await said(client.request(method, url, json={}, headers={**headers, **FETCH}), 403) == "token_read_only"
        assert (await said(client.get("/api/auth", headers=headers)))["username"] == ""
    gateway.lines.clear()
    for url in ("/metrics", "/api/status", "/api/hardware"):
        assert await said(client.get(url, headers=basic), 401) == "token_required"
    assert (
        await client.get("/", headers=basic, allow_redirects=False)
    ).status == 302  # a proxy may add credentials of its own
    assert len(gateway.lines) == 1 and "need the access token" in gateway.lines[0]
    # A token that is wrong is told so, and not that a token is needed.
    old = ("Bearer nonsense", "Basic " + base64.b64encode(f"x:hfc_{'A' * 43}".encode()).decode())
    for header in old:
        assert await said(client.get("/metrics", headers={"Authorization": header}), 401) == "wrong_token"
    assert len(gateway.lines) == 2 and "Wrong access token" in gateway.lines[1]
    # The core learns that it is no open page (manual control ends with the last one), and nothing else.
    seen = [record["headers"] for record in gateway.seen]
    assert all((HEADER_PROGRAM in headers) is (n >= pages) for n, headers in enumerate(seen))
    assert len(seen) == pages + 4 and "Authorization" not in seen[-1]
    await said(client.post("/api/login", json={**GOOD, "code": recovery[0]}, headers=FETCH))
    state = await said(client.delete("/api/auth/token", headers=FETCH))
    assert state["token"] is None
    client.session.cookie_jar.clear()
    assert (await client.get("/metrics", headers=bearer)).status == 401


@pytest.mark.parametrize("from_env", [True, False])
async def test_a_login_that_nobody_can_pass_is_reset(
    make_gateway: GatewayMaker, phone: Phone, from_env: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With a code that only the log of the container has: new credentials, and no second step nor token any more."""
    gateway = await make_gateway(CREDENTIALS if from_env else {})
    client = gateway.client
    assert client.app is not None
    auth = client.app[AUTH]
    if from_env:
        assert await said(client.post("/api/reset", headers=FETCH), 409) == "auth_from_env"  # nothing to reset
    else:
        assert await said(client.post("/api/reset", headers=FETCH), 409) == "setup_required"
        auth.set_credentials(GOOD["username"], GOOD["password"], "")
    await said(client.post("/api/login", json=GOOD, headers=FETCH))
    await said(client.post("/api/auth/token", json={"current": GOOD["password"]}, headers=FETCH))
    await turn_on(client, phone)
    client.session.cookie_jar.clear()
    gateway.lines.clear()
    body = {"username": "new", "password": "another-password", "code": "0000-0000-0000-0000"}
    assert await said(client.put("/api/reset", json=body, headers=FETCH), 401) == "wrong_reset_code"  # nobody asked yet
    for _ in range(3):  # whoever asks again gets no other code, and no other line in the log
        assert await said(client.post("/api/reset", headers=FETCH)) == {"ok": True}
    stolen = auth.new_session()
    asked = [line for line in gateway.lines if line.startswith("LOGIN RESET")]
    found = LOGIN_CODE.search(asked[0])
    assert len(asked) == 1 and found is not None and "127.0.0.1" in asked[0]
    assert ("two-factor login off" in asked[0]) is from_env
    code = found.group()
    if not from_env:
        assert (
            await said(client.put("/api/reset", json={**body, "password": "short", "code": code}, headers=FETCH), 400)
            == "password_too_short"
        )
    assert await said(client.put("/api/reset", json={**body, "code": 1}, headers=FETCH), 400) == "invalid_document"
    assert auth.session_valid(stolen)  # nothing has changed so far
    state = await said(client.put("/api/reset", json={**body, "code": f" {code.upper()} "}, headers=FETCH))
    assert state["two_factor"]["enabled"] is False
    assert not auth.session_valid(stolen)  # whoever had the login is out
    if from_env:
        assert (await client.get("/api/status")).status == 401  # the login is asked for, with the old password
        await said(client.post("/api/login", json=GOOD, headers=FETCH))
    else:
        assert (await client.get("/api/status")).status == 200 and state["username"] == "new"
        client.session.cookie_jar.clear()
        assert await said(client.post("/api/login", json=GOOD, headers=FETCH), 401) == "wrong_credentials"
        await said(client.post("/api/login", json={"username": "new", "password": "another-password"}, headers=FETCH))
    assert (await said(client.get("/api/auth")))["token"] is None
    assert await said(client.put("/api/reset", json={**body, "code": code}, headers=FETCH), 401) == "wrong_reset_code"  # once
    assert any("Login reset:" in line for line in gateway.lines)


@pytest.mark.parametrize("from_env", [True, False])
async def test_who_tried_many_passwords_can_still_reset_the_login(
    make_gateway: GatewayMaker, phone: Phone, from_env: bool
) -> None:
    """That is how somebody who forgot the password gets there. Wrong codes fill no log, and do not end the right one."""
    gateway = await make_gateway(CREDENTIALS if from_env else {})
    client = gateway.client
    assert client.app is not None
    if not from_env:
        client.app[AUTH].set_credentials(GOOD["username"], GOOD["password"], "")
    await said(client.post("/api/login", json=GOOD, headers=FETCH))
    await turn_on(client, phone)
    client.session.cookie_jar.clear()
    for _ in range(gateway_module.LOGIN_MAX_FAILURES):
        await said(client.post("/api/login", json={**GOOD, "code": "forgotten"}, headers=FETCH), 401)
    blocked = client.post("/api/login", json={**GOOD, "code": phone.code()}, headers=FETCH)
    assert await said(blocked, 429) == "too_many_attempts"
    await said(client.post("/api/reset", headers=FETCH))
    found = LOGIN_CODE.search(gateway.lines[-1])
    assert found is not None
    lines = len(gateway.lines)
    new = {"username": "new", "password": "another-password"}
    for _ in range(30):
        wrong = client.put("/api/reset", json={**new, "code": "0000-0000-0000-0000"}, headers=FETCH)
        assert await said(wrong, 401) == "wrong_reset_code"
    assert len(gateway.lines) == lines
    await said(client.put("/api/reset", json={**new, "code": found.group()}, headers=FETCH))
    client.session.cookie_jar.clear()
    await said(client.post("/api/login", json=GOOD if from_env else new, headers=FETCH))  # blocked no more


def test_the_code_of_a_reset_ends(monkeypatch: pytest.MonkeyPatch) -> None:
    """After a quarter of an hour, or once used, never for the wrong ones; then another one can be asked for."""
    now = 1000.0
    monkeypatch.setattr(gateway_module, "time", types.SimpleNamespace(monotonic=lambda: now))
    reset = ResetCode()
    assert not reset.check("") and not reset.check("0000-0000-0000-0000")
    code = reset.ask()
    assert code is not None and LOGIN_CODE.fullmatch(code) and reset.ask() is None and reset.check(code)
    now += gateway_module.RESET_S
    assert not reset.check(code)
    second = reset.ask()
    assert second is not None and second != code
    assert not any(reset.check("0000-0000-0000-0000") for _ in range(1000)) and reset.check(second)
    reset.used()
    assert not reset.check(second) and reset.ask() is not None


async def test_what_changes_the_login_can_fail(
    make_gateway: GatewayMaker, phone: Phone, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A disk that is full: the answer says so, and nothing changed."""
    client = (await make_gateway(CREDENTIALS)).client
    await said(client.post("/api/login", json=GOOD, headers=FETCH))
    begun = await said(client.post("/api/auth/two-factor", json={"current": GOOD["password"]}, headers=FETCH))
    phone.secret = begun["secret"]

    def full(*_args: Any) -> None:
        raise OSError(28, "No space left on device")

    with monkeypatch.context() as patch:
        patch.setattr(twofactor, "write_atomic", full)
        patch.setattr(auth_module, "write_atomic", full)
        patch.setattr(auth_module.AccessToken, "remove", full)
        assert await said(client.put("/api/auth/two-factor", json={"code": phone.code()}, headers=FETCH), 500) == "save_failed"
        assert (
            await said(client.post("/api/auth/token", json={"current": GOOD["password"]}, headers=FETCH), 500) == "save_failed"
        )
        error = await said(client.delete("/api/auth/token", headers=FETCH), 500)
        assert error == "save_failed"
    assert (await said(client.get("/api/auth")))["two_factor"]["enabled"] is False
    await said(client.put("/api/auth/two-factor", json={"code": phone.code()}, headers=FETCH))


async def test_a_new_first_setup_forgets_the_second_step(make_gateway: GatewayMaker, phone: Phone) -> None:
    """Whoever deleted the credentials by hand may have lost the phone too."""
    client = (await make_gateway({})).client
    assert client.app is not None
    auth, setup = client.app[AUTH], client.app[SETUP]
    code = setup.code
    auth.set_credentials(GOOD["username"], GOOD["password"], "")
    await said(client.post("/api/login", json=GOOD, headers=FETCH))
    await turn_on(client, phone)
    auth._file = None  # as after a restart without the file
    state = await said(client.post("/api/setup", json={**GOOD, "code": code}, headers=FETCH))
    assert state["two_factor"]["enabled"] is False
    client.session.cookie_jar.clear()
    await said(client.post("/api/login", json=GOOD, headers=FETCH))


@pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        ("PUT", "/api/auth", {"username": "thief", "password": "another-password", "current": GOOD["password"]}),
        ("POST", "/api/auth/token", {"current": GOOD["password"]}),
        ("DELETE", "/api/auth/token", None),
        ("POST", "/api/auth/two-factor", {"current": GOOD["password"]}),
        ("PUT", "/api/auth/two-factor", {"code": ""}),  # that of the app
    ],
)
async def test_what_waits_behind_the_end_of_its_session_changes_nothing(
    make_gateway: GatewayMaker, phone: Phone, method: str, path: str, body: dict[str, str] | None
) -> None:
    """A new password or a reset ends every session: a request that was waiting for its turn just then went on all the same."""
    client = (await make_gateway()).client
    assert client.app is not None
    auth, second, token = client.app[AUTH], client.app[TWO_FACTOR], client.app[TOKEN]
    auth.set_credentials(GOOD["username"], GOOD["password"], "")
    given, phone.secret = token.make(), second.begin()
    if body and "code" in body:
        body = {"code": phone.code()}
    cookie = f"{PLAIN_COOKIE}_{client.port}"  # a browser sends it to every port of a host
    session = {"Cookie": f"{cookie}={auth.new_session()}", **FETCH}
    async with client.app[PASSWORD_CHECKS]:
        change = asyncio.create_task(client.request(method, path, json=body, headers=session))
        await asyncio.sleep(0.1)
        assert not change.done()  # not even to delete the token while another one may be made
        auth.end_all_sessions()
    assert await said(change, 401) == "unauthorized"
    assert auth.check(**GOOD) and token.check(f"Bearer {given}") and not second.enabled
    session["Cookie"] = f"{cookie}={auth.new_session()}"
    assert (await client.request(method, path, json=body, headers=session)).status == 200  # with an open one all is well


async def test_wrong_current_password_counts_as_a_wrong_login(
    make_gateway: GatewayMaker, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With a session, guessing the current password still meets the login limit."""
    gw = await make_gateway()
    client = gw.client
    await client.post("/api/setup", json={"code": client.app[SETUP].code, **GOOD}, headers=FETCH)
    monkeypatch.setattr(client.app[LOGINS], "_max", 1)
    guess = {"username": "x", "password": "another-password", "current": "guess"}
    assert (await client.put("/api/auth", json=guess, headers=FETCH)).status == 400
    blocked = await client.put("/api/auth", json={**guess, "current": "a-long-password"}, headers=FETCH)
    assert blocked.status == 429 and (await blocked.json())["error"] == "too_many_attempts"


async def test_credentials_from_the_environment_cannot_change(make_gateway: GatewayMaker) -> None:
    """WEBUI_USERNAME and WEBUI_PASSWORD win, and are read only."""
    gw = await logged_in(make_gateway)
    body = {"username": "x", "password": "another-password", "current": "a-long-password"}
    assert (await (await gw.client.put("/api/auth", json=body, headers=FETCH)).json())["error"] == "auth_from_env"


async def test_password_checks_run_one_at_a_time(make_gateway: GatewayMaker, monkeypatch: pytest.MonkeyPatch) -> None:
    """A burst of logins never runs two scrypt checks at once."""
    gw = await make_gateway(CREDENTIALS)
    lock = threading.Lock()
    running = {"now": 0, "most": 0}

    def slow_check(username: str, password: str) -> bool:
        with lock:
            running["now"] += 1
            running["most"] = max(running["most"], running["now"])
        time.sleep(0.02)
        with lock:
            running["now"] -= 1
        return True

    monkeypatch.setattr(gw.client.app[AUTH], "check", slow_check)
    # Five clients at once (the test client has one address: each request plays another).
    clients = iter(f"10.0.0.{n}" for n in range(1, 100))
    monkeypatch.setattr(LoginLimiter, "client", staticmethod(lambda address: next(clients)))
    answers = await asyncio.gather(*(gw.client.post("/api/login", json=GOOD, headers=FETCH) for _ in range(5)))
    assert all(answer.status == 200 for answer in answers) and running["most"] == 1


async def test_parallel_guesses_of_one_client_wait_for_each_other(
    make_gateway: GatewayMaker, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Of 30 wrong logins sent at once by one client a few are looked at, one by one, and never more than its limit."""
    gw = await make_gateway(CREDENTIALS)
    checks: list[str] = []
    real = gw.client.app[AUTH].check

    def counted(username: str, password: str) -> bool:
        checks.append(password)
        time.sleep(0.05)
        return bool(real(username, password))

    monkeypatch.setattr(gw.client.app[AUTH], "check", counted)
    bad = {"username": "anto", "password": "nope"}
    answers = await asyncio.gather(*(gw.client.post("/api/login", json=bad, headers=FETCH) for _ in range(30)))
    statuses = sorted(answer.status for answer in answers)
    assert len(checks) == LOGIN_TURNS and statuses == [401] * LOGIN_TURNS + [429] * (30 - LOGIN_TURNS)
    limiter = gw.client.app[LOGINS]
    monkeypatch.setattr(limiter, "_max", LOGIN_TURNS + 2)  # those left are two, and each waits with others
    answers = await asyncio.gather(*(gw.client.post("/api/login", json=bad, headers=FETCH) for _ in range(30)))
    assert len(checks) == LOGIN_TURNS + 2 and sorted(answer.status for answer in answers) == [401] * 2 + [429] * 28
    assert not limiter._asking and not limiter._turns  # nothing is kept of who has gone


async def test_the_limit_is_checked_again_in_the_queue(make_gateway: GatewayMaker, monkeypatch: pytest.MonkeyPatch) -> None:
    """A check that waited for its turn is refused if the client went over the limit meanwhile."""
    gw = await make_gateway(CREDENTIALS)
    limiter = gw.client.app[LOGINS]
    monkeypatch.setattr(limiter, "_max", 1)
    await gw.client.app[PASSWORD_CHECKS].acquire()  # another check is running
    waiting = asyncio.ensure_future(gw.client.post("/api/login", json=GOOD, headers=FETCH))
    await asyncio.sleep(0.05)
    limiter.failed("127.0.0.1")  # meanwhile, a wrong password of this client was counted
    gw.client.app[PASSWORD_CHECKS].release()
    assert (await waiting).status == 429


async def test_too_many_wrong_passwords(make_gateway: GatewayMaker, monkeypatch: pytest.MonkeyPatch) -> None:
    """An address that sends too many wrong passwords is refused without a check; a right one resets the count."""
    gw = await make_gateway(CREDENTIALS)
    client = gw.client
    limiter = client.app[LOGINS]
    monkeypatch.setattr(limiter, "_max", 2)
    bad = {"username": "anto", "password": "nope"}
    assert (await client.post("/api/login", json=bad, headers=FETCH)).status == 401
    assert (await client.post("/api/login", json=GOOD, headers=FETCH)).status == 200
    for _ in range(2):
        assert (await client.post("/api/login", json=bad, headers=FETCH)).status == 401
    blocked = await client.post("/api/login", json=GOOD, headers=FETCH)
    assert blocked.status == 429 and (await blocked.json())["error"] == "too_many_attempts"
    client.session.cookie_jar.clear()  # no session: only the Basic credentials count
    basic = "Basic " + base64.b64encode(b"anto:a-long-password").decode()
    assert (await client.get("/api/status", headers={"Authorization": basic})).status == 429
    limiter.succeeded("127.0.0.1")
    assert (await client.get("/api/status", headers={"Authorization": basic})).status == 200


def test_login_limiter_window_and_size(monkeypatch: pytest.MonkeyPatch) -> None:
    """Failures expire after the window; the table of addresses stays bounded."""
    clock = {"now": 1000.0}
    monkeypatch.setattr(gateway_module.time, "monotonic", lambda: clock["now"])
    monkeypatch.setattr(gateway_module, "LOGIN_MAX_ADDRESSES", 2)
    limiter = LoginLimiter(max_failures=1, window=10)
    limiter.failed("a")
    assert limiter.blocked("a")
    clock["now"] += 11
    assert not limiter.blocked("a")
    limiter.failed("b")
    limiter.failed("c")
    limiter.failed("d")  # the table is full of recent failures: not counted
    assert limiter.blocked("b") and limiter.blocked("c") and not limiter.blocked("d")
    clock["now"] += 11
    limiter.failed("d")  # expired entries make room
    assert limiter.blocked("d")


async def test_dot_segments_never_pass_as_public(make_gateway: GatewayMaker) -> None:
    """A path with . or .. parts is refused before the login check, however it is written."""
    gw = await make_gateway(CREDENTIALS)
    # The test client resolves a literal ".." itself (curl --path-as-is does not): the encoded forms reach the server.
    for path in ("/static/i18n/%2e%2e/app.js", "/static/i18n/..%2fapp.js", "/static/i18n/%2e/../app.js", "/static/%2E/app.js"):
        response = await gw.client.get(yarl.URL(path, encoded=True))
        assert response.status == 404, path
    for path in ("/static/i18n/en.json", "/static/codes.json"):  # the login page has texts and codes of its own
        assert (await gw.client.get(path)).status == 200, path


def test_login_limiter_refuses_an_address_and_only_slows_its_64() -> None:
    """An IPv6 address is refused alone; its /64 (often a whole LAN) is counted too, but only slowed down, never refused.

    A host of the LAN that guesses must not lock its neighbours out, nor
    can it guess at full speed by taking a new address of the /64 for
    every ten tries. A right password of one address resets that address
    alone.
    """
    limiter = LoginLimiter(max_failures=2, window=10)
    attacker, owner = "fd00:1:2:3::1", "fd00:1:2:3::2"
    assert limiter.delay(owner) == 0
    limiter.failed(attacker)
    limiter.failed(attacker)
    assert limiter.blocked(attacker) and limiter.blocked("fd00:1:2:3:0:0:0:1")  # the same address, written otherwise
    assert not limiter.blocked(owner) and limiter.delay(owner) > 0
    assert limiter.delay("fd00:1:2:4::1") == 0 and not limiter.blocked("fd00:1:2:4::1")
    limiter.succeeded(owner)
    assert limiter.blocked(attacker) and limiter.delay(owner) > 0
    limiter.succeeded(attacker)
    assert not limiter.blocked(attacker)
    # The slowdown grows with the failures of the /64, up to LOGIN_SLOW_MAX.
    first = limiter.delay(owner)
    for n in range(40):
        limiter.failed(f"fd00:1:2:3::{n + 10:x}")
    assert first < limiter.delay(owner) <= gateway_module.LOGIN_SLOW_MAX
    limiter.failed("192.168.1.10")
    limiter.failed("192.168.1.10")
    assert limiter.blocked("192.168.1.10") and not limiter.blocked("192.168.1.11")
    assert limiter.blocked("::ffff:192.168.1.10") and limiter.delay("192.168.1.11") == 0
    assert LoginLimiter.client("not an address") == "not an address"


def test_login_limiter_slows_down_who_comes_through_one_proxy() -> None:
    """A new address for each try, which a proxy that passes on any X-Forwarded-For allows, only waits longer; nobody is refused."""
    limiter = LoginLimiter(max_failures=2, window=10)
    for n in range(4):
        assert limiter.delay(f"192.168.1.{n}", "172.18.0.5") == (0 if n < 2 else gateway_module.LOGIN_SLOW_BASE)
        limiter.failed(f"192.168.1.{n}", "172.18.0.5")
    assert limiter.delay("192.168.1.9", "172.18.0.5") == 2 * gateway_module.LOGIN_SLOW_BASE
    assert limiter.delay("fd00::9", "172.18.0.5") == 2 * gateway_module.LOGIN_SLOW_BASE
    assert not limiter.blocked("192.168.1.9") and not limiter.blocked("192.168.1.3")
    # Neither directly, nor through another proxy.
    assert limiter.delay("192.168.1.9") == 0 == limiter.delay("192.168.1.9", "172.18.0.6")


def test_login_limiter_counts_an_ipv4_mapped_address_as_ipv4() -> None:
    """::ffff:a.b.c.d (a dual-stack socket) is the IPv4 client a.b.c.d, not a /64 shared by every IPv4 host."""
    assert LoginLimiter.client("::ffff:192.168.1.10") == "192.168.1.10"
    limiter = LoginLimiter(max_failures=1, window=10)
    limiter.failed("::ffff:192.168.1.10")
    assert limiter.blocked("192.168.1.10") and not limiter.blocked("::ffff:192.168.1.11")


def test_login_limiter_slows_down_past_the_global_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    """Past the global limit nobody is refused: clients that failed wait longer and longer, the others not at all."""
    clock = {"now": 1000.0}
    monkeypatch.setattr(gateway_module.time, "monotonic", lambda: clock["now"])
    monkeypatch.setattr(gateway_module, "LOGIN_SLOW_STEP", 2)
    limiter = LoginLimiter(max_failures=10, window=10, max_global=3)
    assert [limiter.failed(f"10.0.0.{i}") for i in range(1, 4)] == [False, False, True]
    assert not limiter.blocked("10.0.0.1") and not limiter.blocked("10.0.0.99")
    assert limiter.delay("10.0.0.99") == 0  # no failure of its own: the owner logging in
    assert limiter.delay("10.0.0.1") == gateway_module.LOGIN_SLOW_BASE
    for i in range(4, 8):
        limiter.failed(f"10.0.0.{i}")
    assert limiter.delay("10.0.0.1") == 4 * gateway_module.LOGIN_SLOW_BASE  # doubled every LOGIN_SLOW_STEP failures
    for i in range(8, 60):
        limiter.failed(f"10.0.0.{i}")
    assert limiter.delay("10.0.0.1") == gateway_module.LOGIN_SLOW_MAX
    clock["now"] += 11
    assert limiter.delay("10.0.0.1") == 0


def test_login_limiter_slows_down_unknown_clients_when_its_table_is_full(monkeypatch: pytest.MonkeyPatch) -> None:
    """A client the full table could not hold may have failed: past the global limit it waits too."""
    monkeypatch.setattr(gateway_module, "LOGIN_MAX_ADDRESSES", 2)
    limiter = LoginLimiter(max_failures=10, window=100, max_global=2)
    for address in ("10.0.0.1", "10.0.0.2", "10.0.0.3"):
        limiter.failed(address)
    assert limiter.delay("10.0.0.3") > 0 and limiter.delay("10.0.0.4") > 0


async def test_past_the_global_limit_the_right_password_still_logs_in(
    make_gateway: GatewayMaker, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Wrong passwords from many clients slow down those clients, never refuse the owner; one line in the log."""
    gw = await make_gateway(CREDENTIALS)
    limiter = gw.client.app[LOGINS]
    monkeypatch.setattr(limiter, "_max_global", 2)
    monkeypatch.setattr(gateway_module, "LOGIN_SLOW_BASE", 0.3)
    bad = {"username": "anto", "password": "nope"}
    limiter.failed("10.9.9.9")  # another client
    assert (await gw.client.post("/api/login", json=bad, headers=FETCH)).status == 401
    assert any("slowed down" in line for line in gw.lines)
    loop = asyncio.get_running_loop()
    started = loop.time()
    assert (await gw.client.post("/api/login", json=GOOD, headers=FETCH)).status == 200  # slowed, not refused
    assert loop.time() - started >= 0.3
    monkeypatch.setattr(LoginLimiter, "client", staticmethod(lambda address: "10.1.1.1"))  # a client without failures
    monkeypatch.setattr(gateway_module, "LOGIN_SLOW_BASE", 30.0)
    started = loop.time()
    assert (await gw.client.post("/api/login", json=GOOD, headers=FETCH)).status == 200
    assert loop.time() - started < 20  # at once, but for a busy machine


async def test_https_and_plain_http_have_a_session_cookie_each(make_gateway: GatewayMaker) -> None:
    """A browser that has the Secure cookie of HTTPS takes no other of its name from plain HTTP: the login there would not last.

    Over HTTPS (here behind a proxy that says so) it is Secure, with the prefix that a browser checks.
    """
    gw = await make_gateway(CREDENTIALS)
    proxied = await gw.client.post("/api/login", json=GOOD, headers={**FETCH, "X-Forwarded-Proto": "https, http"})
    plain = await gw.client.post("/api/login", json=GOOD, headers=FETCH)
    gw.client.session.cookie_jar.clear()  # which cookies go with a request is said below
    secure, other = proxied.headers["Set-Cookie"], plain.headers["Set-Cookie"]
    # A cookie with this prefix is taken only with Secure, for the whole host and with no domain.
    assert (
        secure.startswith(f"__Host-hfc_session_{gw.client.port}=")
        and "; Secure" in secure
        and "; Path=/;" in secure
        and "Domain" not in secure
    )
    assert other.startswith(f"hfc_session_http_{gw.client.port}=") and "Secure" not in other
    both = [cookie.partition(";")[0] for cookie in (secure, other)]
    for cookies in (both[0], both[1], "; ".join(both)):
        assert (await gw.client.get("/api/status", headers={"Cookie": cookies})).status == 200
    out = await gw.client.post("/api/logout", headers={**FETCH, "Cookie": "; ".join(both)})
    ended = out.headers.getall("Set-Cookie")
    names = [f"{name}_{gw.client.port}" for name in ("__Host-hfc_session", "hfc_session_http")]
    assert [cookie.partition("=")[0] for cookie in ended] == names
    assert all("Max-Age=0" in cookie and "Path=/" in cookie for cookie in ended) and ["Secure" in c for c in ended] == [
        True,
        False,
    ]
    for cookie in both:
        assert (await gw.client.get("/api/status", headers={"Cookie": cookie})).status == 401


async def test_two_web_uis_at_one_name(make_gateway: GatewayMaker) -> None:
    """On two ports of it, as two NAS behind SSH tunnels: a login to one does not take the session of the other away."""
    one, two = [(await make_gateway(CREDENTIALS)).client for _ in range(2)]
    async with aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True)) as browser:
        for client in (one, two):
            answer = await browser.post(client.make_url("/api/login"), json=GOOD, headers=FETCH)
            assert answer.status == 200
        for client in (one, two):
            assert (await browser.get(client.make_url("/api/status"))).status == 200
        await browser.post(one.make_url("/api/logout"), headers=FETCH)
        assert [(await browser.get(client.make_url("/api/status"))).status for client in (one, two)] == [401, 200]
    # Without a port, as behind a reverse proxy, the names are without it too.
    answer = await one.post("/api/login", json=GOOD, headers={**FETCH, "Host": "fans.lan"})
    assert answer.headers["Set-Cookie"].startswith("hfc_session_http=")


async def test_web_app_manifest(make_gateway: GatewayMaker) -> None:
    """The manifest and its icons are public (the browser fetches them without the session) and typed."""
    gw = await make_gateway(CREDENTIALS)
    response = await gw.client.get("/static/manifest.webmanifest")
    assert response.status == 200 and response.content_type == "application/manifest+json"
    manifest = json.loads(await response.text())
    assert manifest["display"] == "standalone" and manifest["start_url"] == "/"
    for item in manifest["icons"]:
        assert (await gw.client.get(item["src"], allow_redirects=False)).status == 200


@pytest.mark.parametrize(
    "host",
    [
        "192.168.1.10",
        "192.168.1.10:8080",
        "[fd00::1]:8080",
        "[::1]",
        "localhost:8080",
        "truenas",
        "hddfancontrol_webui:28462",  # the name of a container, which nginx passes on
        "my_nas.lan",
        "truenas.local",
        "nas.lan",
        "nas.home.arpa",
        "nas.internal",
        "nas.localdomain",
        "truenas.fritz.box",
        "nas.home",
        "truenas.tail1234.ts.net",
        "NAS.LAN.",
        "nas.example.com",
        "a.nas.example.org",
    ],
)
async def test_host_names_of_the_lan_and_of_webui_hosts(make_gateway: GatewayMaker, host: str) -> None:
    """IP addresses, names of the LAN, routers and VPNs, and the names of WEBUI_HOSTS reach the web UI."""
    gw = await make_gateway(CREDENTIALS, hosts=parse_hosts("nas.example.com, *.nas.example.org"))
    assert (await gw.client.get("/login", headers={"Host": host})).status == 200


def test_webui_hosts_lets_in_no_other_name() -> None:
    """A name lets in itself, "*." only what is under it, and neither a name that only looks like them."""
    names = parse_hosts("nas.example.com, *.lab.example.org")
    assert host_allowed("nas.example.com", names) and host_allowed("a.b.lab.example.org", names)
    for other in (
        "x.nas.example.com",
        "xnas.example.com",
        "example.com",
        "lab.example.org",
        "xlab.example.org",
        "nas.example.net",
    ):
        assert not host_allowed(other, names), other


async def test_other_host_names_are_refused(make_gateway: GatewayMaker) -> None:
    """An Internet name gets a bare 403, logged once with the WEBUI_HOSTS to set; /healthz still answers; no Host is 400."""
    gw = await make_gateway(CREDENTIALS)
    for _ in range(3):
        refused = await gw.client.get("/login", headers={"Host": "rebind.attacker.example:8080"})
        assert refused.status == 403 and await refused.text() == "Forbidden"
    assert [line for line in gw.lines if "rebind.attacker.example" in line] == [
        "Refused the host name 'rebind.attacker.example': not a name of the LAN. "
        "If it is yours, set WEBUI_HOSTS=rebind.attacker.example (HFC-726)"
    ]
    assert (await gw.client.get("/api/login", headers={"Host": "nas.example.org"})).status == 403
    assert (await gw.client.get("/healthz", headers={"Host": "rebind.attacker.example"})).status != 403
    for bad in ("", "a b", "[zz::1]", "x" * 300, "user@host"):
        for _ in range(2):
            assert (await gw.client.get("/login", headers={"Host": bad})).status == 400, bad
    assert [line for line in gw.lines if "not a valid host name" in line] == [
        f"Refused a request for {bad!r}: not a valid host name (HFC-726)" for bad in ("a b", "[zz::1]", "x" * 100, "user@host")
    ]


async def test_refusals_logged_are_capped_per_hour(make_gateway: GatewayMaker, monkeypatch: pytest.MonkeyPatch) -> None:
    """Random host names (or addresses) cannot flood the log: past REFUSED_LOG_MAX lines an hour they are counted, then summed up."""
    clock = {"now": 10000.0}
    monkeypatch.setattr(gateway_module.time, "monotonic", lambda: clock["now"])
    monkeypatch.setattr(gateway_module, "REFUSED_LOG_MAX", 3)
    gw = await make_gateway(CREDENTIALS)
    for n in range(10):
        assert (await gw.client.get("/login", headers={"Host": f"x{n}.attacker.example"})).status == 403
    refused = [line for line in gw.lines if line.startswith("Refused")]
    assert len(refused) == 3
    assert sum("are counted, not logged" in line for line in gw.lines) == 1
    clock["now"] += gateway_module.REFUSED_LOG_PERIOD
    assert (await gw.client.get("/login", headers={"Host": "late.attacker.example"})).status == 403
    assert any("7 more refused requests were not logged" in line for line in gw.lines)
    assert gw.lines[-1].startswith("Refused the host name 'late.attacker.example'")


async def test_webui_hosts_any_turns_the_check_off(make_gateway: GatewayMaker) -> None:
    """WEBUI_HOSTS=any lets every name in (a reverse proxy that checks names itself)."""
    gw = await make_gateway(CREDENTIALS, hosts=parse_hosts("any"))
    assert (await gw.client.get("/login", headers={"Host": "nas.example.com"})).status == 200


def test_parse_hosts() -> None:
    """Names by commas or spaces, lower case, *. for subdomains; any is None; a bad one is a ValueError."""
    assert parse_hosts(None) == () and parse_hosts("A.example.com, *.b.example.com.") == ("a.example.com", "*.b.example.com")
    assert parse_hosts("x.example any") is None
    for bad in ("a b@c", "http://x", "x.example:8080", "*."):
        with pytest.raises(ValueError):
            parse_hosts(bad)


def test_build_reads_webui_hosts(tmp_path: Path) -> None:
    """build takes WEBUI_HOSTS; a bad value is logged and only the names of the LAN are allowed."""
    lines: list[str] = []
    env = {"HFC_CORE_SOCKET": str(tmp_path / "s"), "HFC_WEB_DIR": str(tmp_path), "ENABLE_TLS": "false", **CREDENTIALS}
    app, _, _, _ = gateway_module.build({**env, "WEBUI_HOSTS": "nas.example.com"}, lines.append)
    assert app[gateway_module.HOSTS] == ("nas.example.com",)
    app, _, _, _ = gateway_module.build({**env, "WEBUI_HOSTS": "bad@name"}, lines.append)
    assert app[gateway_module.HOSTS] == () and any("WEBUI_HOSTS is not valid" in line for line in lines)


def test_build_tells_of_quotes_around_the_password(tmp_path: Path) -> None:
    """They are part of it, as a password may have them; but a login without them fails, and nothing would say why."""
    lines: list[str] = []
    env = {"HFC_CORE_SOCKET": str(tmp_path / "s"), "HFC_WEB_DIR": str(tmp_path), "ENABLE_TLS": "false", **CREDENTIALS}
    gateway_module.build(env, lines.append)
    assert not any("quotes" in line for line in lines)
    app, _, _, _ = gateway_module.build({**env, "WEBUI_PASSWORD": '"a-password"'}, lines.append)
    assert app[gateway_module.AUTH].check(CREDENTIALS["WEBUI_USERNAME"], '"a-password"')
    assert [line for line in lines if "quotes around WEBUI_PASSWORD are part of it" in line] and not any(
        "a-pass" in line for line in lines
    )


def test_build_reads_webui_trusted_proxies(tmp_path: Path) -> None:
    """build takes WEBUI_TRUSTED_PROXIES and says it in the log; a bad value is logged and no proxy is trusted."""
    env = {"HFC_CORE_SOCKET": str(tmp_path / "s"), "HFC_WEB_DIR": str(tmp_path), "ENABLE_TLS": "false", **CREDENTIALS}
    lines: list[str] = []
    app, _, _, _ = gateway_module.build({**env, "WEBUI_TRUSTED_PROXIES": "172.18.0.5"}, lines.append)
    assert app[gateway_module.PROXIES] == parse_proxies("172.18.0.5") and "Trusted proxies: 172.18.0.5/32" in lines
    for text in ("", "nginx", "172.18.0.5 0.0.0.0/0"):
        lines.clear()
        app, _, _, _ = gateway_module.build({**env, "WEBUI_TRUSTED_PROXIES": text}, lines.append)
        assert app[gateway_module.PROXIES] == () and not any("Trusted proxies" in line for line in lines)
        assert any("WEBUI_TRUSTED_PROXIES is not valid" in line for line in lines) is bool(text)


async def test_force_https(make_gateway: GatewayMaker) -> None:
    """With force_https, plain HTTP gets the page that moves the browser to HTTPS, or 403 for the API; not /healthz."""
    gw = await make_gateway(CREDENTIALS, force_https=True)
    client = gw.client
    # A forged Host never reaches the page (400), and the page builds no redirect from it either.
    assert (await client.get("/settings", headers={"Host": "evil.example@good"})).status == 400
    page = await client.get("/settings?x=1", headers={"Host": "nas.lan:8080"}, allow_redirects=False)
    assert page.status == 200 and "/static/https.js" in await page.text()
    assert "Location" not in page.headers and "Content-Security-Policy" in page.headers
    assert (await client.head("/settings")).status == 200  # as some monitors ask whether a page is there
    api = await client.get("/api/status")
    assert api.status == 403 and (await api.json())["error"] == "https_required"
    assert (await client.post("/api/login", json={})).status == 403
    assert (await client.get("/metrics")).status == 403
    for path in ("/healthz", "/static/https.js", "/static/style.css"):
        assert (await client.get(path)).status == 200, path
    proxied = await client.post("/api/login", json=GOOD, headers={**FETCH, "X-Forwarded-Proto": "https"})
    assert proxied.status == 200 and "Strict-Transport-Security" not in proxied.headers


async def test_healthz_and_core_down(make_gateway: GatewayMaker) -> None:
    """/healthz says ok only when the core answers; a request the core cannot take is a 502."""
    up = await make_gateway(CREDENTIALS)
    assert (await up.client.get("/healthz")).status == 200
    down = await make_gateway(CREDENTIALS, core=False)
    assert (await down.client.get("/healthz")).status == 503
    await down.client.post("/api/login", json=GOOD, headers=FETCH)
    response = await down.client.get("/api/status")
    assert response.status == 502 and (await response.json())["error"] == "core_unavailable"


def test_build_from_the_environment(tmp_path: Path) -> None:
    """build reads the core's socket, the folder, the port, the networks and TLS; problems fall back safely."""
    lines: list[str] = []
    env = {"HFC_CORE_SOCKET": str(tmp_path / "s"), "HFC_WEB_DIR": str(tmp_path), "WEBUI_PORT": "9999", "ENABLE_TLS": "false"}
    app, host, port, context = gateway_module.build(env, lines.append)
    assert (host, port, context) == ("0.0.0.0", 9999, None)
    assert any("FIRST SETUP" in line and str(app[SETUP].code) in line for line in lines)
    lines.clear()
    bad = {**env, "WEBUI_ALLOW": "10.0.0.0/33", "ENABLE_TLS": "true", "FORCE_HTTPS": "true", "TLS_CERT": "/nope"}
    bad.update(CREDENTIALS)
    app, _, _, context = gateway_module.build(bad, lines.append)
    assert context is None and app[gateway_module.FORCE_HTTPS] is False
    assert app[gateway_module.ALLOW] == parse_allow(None)
    assert any("WEBUI_ALLOW is not valid" in line for line in lines) and any("HTTPS is off" in line for line in lines)
    assert not any("FIRST SETUP" in line for line in lines)


def test_the_port_falls_back_to_the_usual_one(tmp_path: Path) -> None:
    """An empty or wrong WEBUI_PORT ended the gateway at each start: no web UI, and a traceback over and over."""
    env = {"HFC_CORE_SOCKET": str(tmp_path / "s"), "HFC_WEB_DIR": str(tmp_path), "ENABLE_TLS": "false", "WEBUI_HOST": " "}
    for text, port, wrong in (
        ("", 28462, False),
        (" 9999 ", 9999, False),
        ("65535", 65535, False),
        *((text, 28462, True) for text in ("abc", "0", "65536", "-1", "99999999999", "80.5", "²", "9" * 5000)),
    ):
        lines: list[str] = []
        assert gateway_module.build({**env, "WEBUI_PORT": text}, lines.append)[1:3] == ("0.0.0.0", port), text
        assert any("WEBUI_PORT is not a port" in line and "using 28462" in line for line in lines) is wrong, text


async def test_a_port_that_cannot_be_opened_is_one_line(tmp_path: Path) -> None:
    """A port that another program has left a traceback at each try, after a line that said it was listening."""
    env = {"HFC_CORE_SOCKET": str(tmp_path / "s"), "HFC_WEB_DIR": str(tmp_path), "ENABLE_TLS": "false"}
    with socket.create_server(("127.0.0.1", 0)) as taken:
        port = taken.getsockname()[1]
        for host, why in (
            ("127.0.0.1", "Address already in use. Another program has it: set WEBUI_PORT to a free one (HFC-728)"),
            ("192.0.2.1", "Cannot assign requested address. Look at WEBUI_HOST and WEBUI_PORT (HFC-728)"),
        ):
            lines: list[str] = []
            app, *where, context = gateway_module.build({**env, "WEBUI_HOST": host, "WEBUI_PORT": str(port)}, lines.append)
            with pytest.raises(gateway_module.CannotListen) as error:
                await gateway_module._serve(app, *where, context)
            assert str(error.value) == f"cannot listen on {host} port {port}: {why}"
            assert not any("listening" in line for line in lines)
    missing = OSError(-2, "Name or service not known (while attempting to bind on address ('nas', 80))")
    told = "cannot listen on nas port 80: Name or service not known. Look at WEBUI_HOST and WEBUI_PORT (HFC-728)"
    assert str(gateway_module.CannotListen("nas", 80, missing)) == told


def test_https_is_on_by_default(tmp_path: Path) -> None:
    """Without ENABLE_TLS the gateway serves HTTPS too, with a self-signed pair; without openssl, HTTP only and an error."""
    lines: list[str] = []
    env = {"HFC_CORE_SOCKET": str(tmp_path / "s"), "HFC_WEB_DIR": str(tmp_path), **CREDENTIALS}
    app, _, _, context = gateway_module.build(env, lines.append)
    assert context is not None and (tmp_path / "tls" / "cert.pem").exists()
    assert "(HTTPS and HTTP)" in app[gateway_module.LISTENING]
    lines.clear()
    other = tmp_path / "other"
    other.mkdir()
    _, _, _, context = gateway_module.build(
        {**env, "HFC_WEB_DIR": str(other), "OPENSSL_BIN": "/nonexistent/openssl"}, lines.append
    )
    assert context is None and any("HTTPS is off" in line for line in lines)  # the fans and the login come first


async def test_serve_until_sigterm(tmp_path: Path, unused_tcp_port: int) -> None:
    """_serve answers on its port, over HTTP and (with a context) HTTPS, until SIGTERM."""
    import ssl

    from hddfancontrol_webui.tls import ssl_context

    for context in (None, ssl_context(tmp_path)):
        lines: list[str] = []
        env = {"HFC_CORE_SOCKET": str(tmp_path / "s"), "HFC_WEB_DIR": str(tmp_path), "WEBUI_PASSWORD": "a-long-password"}
        app, _, _, _ = gateway_module.build(env, lines.append)
        task = asyncio.create_task(gateway_module._serve(app, "127.0.0.1", unused_tcp_port, context, context is None))
        scheme = "https" if context else "http"
        trusted = ssl.create_default_context(cafile=str(tmp_path / "tls" / "cert.pem")) if context else None
        async with aiohttp.ClientSession() as session:
            for _ in range(100):
                try:
                    async with session.get(f"{scheme}://127.0.0.1:{unused_tcp_port}/login", ssl=trusted) as response:
                        assert response.status == 200
                        break
                except aiohttp.ClientConnectionError:
                    await asyncio.sleep(0.02)
            else:
                raise AssertionError("the gateway did not answer")
        os.kill(os.getpid(), signal.SIGTERM)
        await asyncio.wait_for(task, 10)


async def test_serve_refuses_strangers_before_reading(
    tmp_path: Path, unused_tcp_port: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An address outside WEBUI_ALLOW is closed at accept, before a byte or a handshake, and logged once; also without TLS."""

    real = gateway_module.allowed
    monkeypatch.setattr(
        gateway_module, "allowed", lambda address, networks: address != "127.0.0.1" and real(address, networks)
    )
    lines: list[str] = []
    env = {
        "HFC_CORE_SOCKET": str(tmp_path / "s"),
        "HFC_WEB_DIR": str(tmp_path),
        "WEBUI_PASSWORD": "a-long-password",
        "ENABLE_TLS": "false",
    }
    app, _, _, context = gateway_module.build(env, lines.append)
    assert context is None
    task = asyncio.create_task(gateway_module._serve(app, "127.0.0.1", unused_tcp_port, context))
    for _ in range(100):
        try:
            reader, writer = await asyncio.open_connection("127.0.0.1", unused_tcp_port)
            break
        except OSError:
            await asyncio.sleep(0.02)
    else:
        raise AssertionError("the gateway did not listen")
    writer.write(b"GET /login HTTP/1.1\r\nHost: localhost\r\n\r\n")
    # Closed at once: an empty read, or a reset when the closing raced with the request.
    with contextlib.suppress(ConnectionResetError):
        assert await asyncio.wait_for(reader.read(), 5) == b""  # not even a 403: nothing was read
    writer.close()
    assert sum("Refused 127.0.0.1" in line for line in lines) == 1
    os.kill(os.getpid(), signal.SIGTERM)
    await asyncio.wait_for(task, 10)


async def test_serve_lets_in_a_trusted_proxy_for_its_clients(
    tmp_path: Path, unused_tcp_port: int, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A proxy that WEBUI_ALLOW does not name may connect, and only the requests of clients that it names are served.

    The access log has the address of the client, also after a request with a body.
    """
    real = gateway_module.allowed
    monkeypatch.setattr(
        gateway_module, "allowed", lambda address, networks: address != "127.0.0.1" and real(address, networks)
    )
    caplog.set_level(logging.INFO, logger="aiohttp.access")
    lines: list[str] = []
    env = {
        "HFC_CORE_SOCKET": str(tmp_path / "s"),
        "HFC_WEB_DIR": str(tmp_path),
        "WEBUI_TRUSTED_PROXIES": "127.0.0.1",
        "ENABLE_TLS": "false",
        **CREDENTIALS,
    }
    app, _, _, context = gateway_module.build(env, lines.append)
    task = asyncio.create_task(gateway_module._serve(app, "127.0.0.1", unused_tcp_port, context, True))
    for _ in range(500):
        if any("listening on port" in line for line in lines):
            break
        await asyncio.sleep(0.01)
    url, named = f"http://127.0.0.1:{unused_tcp_port}", {"X-Forwarded-For": "192.168.1.7"}
    async with aiohttp.ClientSession() as session:
        async with session.post(f"{url}/api/login", json=GOOD, headers={**FETCH, **named}) as response:
            assert response.status == 200
        for headers, status in ((named, 200), ({}, 403), ({"X-Forwarded-For": "203.0.113.9"}, 403)):
            async with session.get(f"{url}/login", headers=headers) as response:
                assert response.status == status
    os.kill(os.getpid(), signal.SIGTERM)
    await asyncio.wait_for(task, 10)
    assert "Login of anto (from 192.168.1.7)" in lines
    assert [line for line in lines if line.startswith("Refused")] == [
        "Refused 127.0.0.1: not in WEBUI_ALLOW (HFC-722)",
        "Refused 203.0.113.9, through the proxy 127.0.0.1: not in WEBUI_ALLOW (HFC-722)",
    ]
    written = [record.getMessage() for record in caplog.records if record.name == "aiohttp.access"]
    assert [line.split(" ", 1)[0] for line in written] == ["192.168.1.7", "192.168.1.7", "127.0.0.1", "203.0.113.9"]
    assert '"POST /api/login HTTP/1.1" 200' in written[0]


async def test_requests_that_are_no_http_leave_one_line(
    tmp_path: Path, unused_tcp_port: int, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """aiohttp logged a traceback for each: a few hundred, before any login, pushed everything else out of the log.

    Nor do its answers, which none of our code sees, name Python or aiohttp.
    """
    lines: list[str] = []
    env = {
        "HFC_CORE_SOCKET": str(tmp_path / "s"),
        "HFC_WEB_DIR": str(tmp_path),
        "WEBUI_PASSWORD": "a-long-password",
        "ENABLE_TLS": "false",
    }
    app, _, _, context = gateway_module.build(env, lines.append)
    task = asyncio.create_task(gateway_module._serve(app, "127.0.0.1", unused_tcp_port, context))
    before = len(lines)

    async def answer(request: bytes) -> bytes:
        for _ in range(100):
            with contextlib.suppress(ConnectionRefusedError):
                reader, writer = await asyncio.open_connection("127.0.0.1", unused_tcp_port)
                with contextlib.closing(writer), contextlib.suppress(ConnectionResetError):
                    writer.write(request)
                    return await asyncio.wait_for(reader.read(), 5)
            await asyncio.sleep(0.02)
        raise AssertionError("no answer")

    for request in (b"GET / HTTP/x\r\n\r\n", b"GET /" + b"a" * 9000 + b" HTTP/1.1\r\n\r\n", b"GET /\r\n\r\n"):
        text = await answer(request)
        assert b" 400 " in text.split(b"\r\n")[0]
        assert b"Server: hddfancontrol-webui\r\n" in text and b"aiohttp/" not in text
    assert "listening on port" in lines[before]
    assert lines[before + 1 :] == ["Refused a request of 127.0.0.1: it is no valid HTTP, BadStatusLine (HFC-725)"]
    assert not [record for record in caplog.records if record.name == "aiohttp.server"]
    logging.getLogger("aiohttp.server").error("Error handling request from %s", "x", exc_info=ValueError("a bug of ours"))
    assert [record.name for record in caplog.records if record.name == "aiohttp.server"] == ["aiohttp.server"]
    os.kill(os.getpid(), signal.SIGTERM)
    await asyncio.wait_for(task, 10)
    assert not logging.getLogger("aiohttp.server").filters


async def test_the_gateway_only_ever_sees_notify_url_masked(
    aiohttp_client: Any, tmp_path: Path, fake_sys: Path, fake_dev: Path, make_script: Any
) -> None:
    """Through the gateway, with the real core behind it, the token of notify_url never comes back; the round trip keeps it."""
    from hddfancontrol_webui.fancontrol import FanController, PwmWriter
    from hddfancontrol_webui.hardware import Hardware
    from hddfancontrol_webui.history import History
    from hddfancontrol_webui.labels import Labels
    from hddfancontrol_webui.monitor import Monitor
    from hddfancontrol_webui.sensors import SensorReport
    from hddfancontrol_webui.settings import SettingsStore
    from hddfancontrol_webui.supervisor import LogBuffer, Supervisor
    from hddfancontrol_webui.templog import TempLog
    from hddfancontrol_webui.web import create_app

    secret = "https://ntfy.example/alerts-topic-s3cret?auth=tk_s3cret"
    config = tmp_path / "config"
    log_path = config / "templog" / "temps.jsonl"
    log_path.parent.mkdir(parents=True)
    temp_log = TempLog(log_path)
    supervisor = Supervisor(
        SettingsStore(config, {"NOTIFY_URL": secret}),
        LogBuffer(echo=False),
        log_path,
        FanController(PwmWriter(fake_sys), temp_log.latest, lambda _: None),
        hddfancontrol=make_script("hddfancontrol", "time.sleep(60)"),
        hdidle=make_script("hd-idle", "time.sleep(60)"),
        hardware=Hardware(fake_dev, fake_sys),
    )
    hardware = supervisor.hardware
    assert hardware is not None
    history = History(config / "history.db")

    async def read(device: str) -> dict[str, Any]:
        return {}

    async def scan() -> SensorReport:
        return SensorReport(state="done")

    monitor = Monitor(history, temp_log, hardware, lambda: supervisor.settings, read)
    core = create_app(supervisor, hardware, temp_log, history, monitor, Labels(config), scan, peers=None)
    socket_path = tmp_path / "core.sock"
    runner = web.AppRunner(core)
    await runner.setup()
    await web.UnixSite(runner, str(socket_path)).start()
    web_dir = tmp_path / "web"
    web_dir.mkdir()
    gateway = create_gateway(
        lambda: aiohttp.ClientSession(connector=aiohttp.UnixConnector(path=str(socket_path))),
        AuthStore(web_dir, CREDENTIALS),
        lambda _: None,
        allow=parse_allow(None),
    )
    client: Client = await aiohttp_client(gateway)
    assert (await client.post("/api/login", json=GOOD, headers=FETCH)).status == 200
    try:
        answer = await client.get("/api/settings")
        text = await answer.text()
        assert answer.status == 200 and "s3cret" not in text
        shown = json.loads(text)["settings"]
        assert shown["notify_url"].startswith("https://ntfy.example/")
        saved = await client.put("/api/settings", json=shown, headers=FETCH)
        assert saved.status == 200 and "s3cret" not in await saved.text()
        assert supervisor.settings.notify_url == secret
    finally:
        await supervisor.stop()
        history.close()
        await runner.cleanup()
