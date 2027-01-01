"""Alerts: when they start and end, what is logged and what is sent where."""

from __future__ import annotations

import asyncio
import ipaddress
import json
import math
import shutil
import socket
import sqlite3
import threading
import time
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from aiohttp import web
from aiohttp.abc import AbstractResolver, ResolveResult
from aiohttp.test_utils import TestServer

from hddfancontrol_webui import alerts as alerts_module
from hddfancontrol_webui import fancontrol
from hddfancontrol_webui import notify as notify_module
from hddfancontrol_webui.alerts import (
    GIVE_UP_S,
    LATE_S,
    NOTE_GRACE_S,
    RAISED_KEY,
    UNSURE_TRIES,
    URGENT_KINDS,
    Alerts,
    render,
)
from hddfancontrol_webui.hardware import Hardware
from hddfancontrol_webui.history import History
from hddfancontrol_webui.monitor import FAN_STALL_SECONDS, FAN_WRITE_SECONDS, SPUN_KEY, ZERO_SECONDS, Monitor
from hddfancontrol_webui.notify import NotifyError, send
from hddfancontrol_webui.settings import NOTIFY_LANGUAGES, Settings, from_dict
from hddfancontrol_webui.tls import ssl_context

from .simulation import Clock, SimulatedLoop
from .test_monitor import DRIVE, RECENT, make_monitor

PWM1 = "/sys/class/hwmon/hwmon2/pwm1"
# The hot alert of sda (tests/conftest.py), by its stable name.
HOT = "hot:/dev/disk/by-id/wwn-0x5000c500e0000001"


@pytest.fixture
def allow_loopback(monkeypatch: pytest.MonkeyPatch) -> None:
    """Let send() reach the test servers on 127.0.0.1, which it refuses otherwise (the NAS itself)."""
    real = notify_module.forbidden_ip
    monkeypatch.setattr(notify_module, "forbidden_ip", lambda ip: not ip.is_loopback and real(ip))


@pytest.fixture
async def receiver(aiohttp_server: Any, allow_loopback: None) -> tuple[TestServer, list[dict[str, Any]]]:
    """A server that keeps what it is sent; /fail answers 500."""
    received: list[dict[str, Any]] = []

    async def take(request: web.Request) -> web.Response:
        received.append({"path": request.path, "headers": dict(request.headers), "body": await request.text()})
        if request.path == "/redirect":
            raise web.HTTPTemporaryRedirect("/elsewhere")
        return web.Response(status=500 if request.path == "/fail" else 200)

    app = web.Application()
    app.router.add_post("/{tail:.*}", take)
    return await aiohttp_server(app), received


async def test_send_formats(receiver: tuple[TestServer, list[dict[str, Any]]]) -> None:
    """ntfy gets the text and headers, Gotify and JSON get a JSON body."""
    server, received = receiver
    await send(str(server.make_url("/topic")), "ntfy", "Caldo è", True)
    assert received[0]["body"] == "Caldo è"
    assert received[0]["headers"]["Priority"] == "high" and received[0]["headers"]["Title"] == "hddfancontrol"
    await send(str(server.make_url("/message")), "gotify", "ok", False)
    assert json.loads(received[1]["body"]) == {"title": "hddfancontrol", "message": "ok", "priority": 4}
    await send(str(server.make_url("/hook")), "json", "x", True)
    assert json.loads(received[2]["body"])["level"] == "alert"
    with pytest.raises(NotifyError, match="HTTP 500"):
        await send(str(server.make_url("/fail")), "ntfy", "x", True)
    with pytest.raises(NotifyError):
        await send("http://127.0.0.1:1/", "ntfy", "x", True)


@pytest.mark.skipif(shutil.which("openssl") is None, reason="openssl is not installed")
async def test_a_certificate_that_is_not_trusted_is_told(aiohttp_server: Any, allow_loopback: None, tmp_path: Path) -> None:
    """A server of the LAN with a certificate of its own: whoever reads "cannot connect" would look for a wrong address."""
    server = await aiohttp_server(web.Application(), ssl=ssl_context(tmp_path))
    with pytest.raises(NotifyError, match="the certificate of the server is not trusted") as failed:
        await send(str(server.make_url("/topic")), "ntfy", "x", True)
    assert failed.value.again and not failed.value.unsure


@pytest.mark.parametrize("fmt", ["ntfy", "gotify", "json"])
async def test_send_never_follows_a_redirect(receiver: tuple[TestServer, list[dict[str, Any]]], fmt: str) -> None:
    """A redirect is a failure: the message is not sent on to wherever the server points."""
    server, received = receiver
    with pytest.raises(NotifyError, match="HTTP 307"):
        await send(str(server.make_url("/redirect")), fmt, "x", True)
    assert [r["path"] for r in received] == ["/redirect"]


async def test_send_errors_say_little(caplog: pytest.LogCaptureFixture, allow_loopback: None) -> None:
    """The error shown in the web UI's log is generic; the detail (without the address's secrets) is in Python's log."""
    with pytest.raises(NotifyError) as failed:
        await send("http://127.0.0.1:1/message?token=s3cret", "gotify", "x", True)
    assert str(failed.value) == "cannot connect"
    assert "s3cret" not in caplog.text and "127.0.0.1:1" in caplog.text

    caplog.clear()
    with pytest.raises(NotifyError):
        await send("http://anto:pa55word@127.0.0.1:1/hook", "json", "x", True)
    # Only the host and port: the user and password of the address never reach the log.
    assert "pa55word" not in caplog.text and "anto" not in caplog.text and "127.0.0.1:1" in caplog.text
    assert notify_module._without_query("bad http://u:p@h:1/x?t=1 y") == "bad http://h:1/x y"
    assert notify_module._where("http://[fd00::1]:8080/x") == "[fd00::1]:8080" and notify_module._where("nope") == "?"


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1:1/",
        "http://[::1]:1/",
        "http://169.254.169.254/latest/meta-data",
        "http://[fe80::1]:1/",
        "http://0.0.0.0:1/",
        "http://[::ffff:127.0.0.1]:1/",
        "http://224.0.0.1:1/",
        "http://localhost:1/",  # a name: checked on what it resolves to
        "http://127.1:1/",  # an old way to write 127.0.0.1
    ],
)
async def test_send_refuses_the_nas_itself_and_link_local(url: str, caplog: pytest.LogCaptureFixture) -> None:
    """Loopback, link-local, unspecified and multicast addresses (and IPv4 mapped on them) are never connected to."""
    with pytest.raises(NotifyError) as refused:
        await send(url, "json", "x", True)
    assert refused.value.code == notify_module.NOTIFY_FORBIDDEN and "forbidden" in caplog.text


async def test_the_check_is_on_the_address_connected_to(
    receiver: tuple[TestServer, list[dict[str, Any]]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A name is checked on what the connection itself resolved, not on a separate lookup: no DNS rebinding.

    The name below resolves (in this test) to the receiver on 127.0.0.1:
    delivered while loopback is allowed, refused once it is not, without
    a byte reaching the server.
    """
    server, received = receiver

    class Fake(AbstractResolver):
        """Every name is 127.0.0.1, like a rebinding DNS server would answer."""

        async def resolve(self, host: str, port: int = 0, family: int = socket.AF_INET) -> list[ResolveResult]:
            return [{"hostname": host, "host": "127.0.0.1", "port": port, "family": socket.AF_INET, "proto": 0, "flags": 0}]

        async def close(self) -> None:
            return None

    monkeypatch.setattr(notify_module, "_new_resolver", Fake)
    url = f"http://ntfy.example:{server.port}/topic"
    await send(url, "ntfy", "x", False)
    assert [r["path"] for r in received] == ["/topic"]
    monkeypatch.undo()  # loopback is forbidden again; the fake resolver is gone too
    monkeypatch.setattr(notify_module, "_new_resolver", Fake)
    with pytest.raises(NotifyError) as refused:
        await send(url, "ntfy", "x", False)
    assert refused.value.code == notify_module.NOTIFY_FORBIDDEN and len(received) == 1


async def test_guarded_resolver_keeps_the_allowed_addresses() -> None:
    """Of a name's addresses, the forbidden ones are dropped; the LAN's are kept."""

    class Mixed(AbstractResolver):
        """A name with a loopback, a link-local and a LAN address."""

        async def resolve(self, host: str, port: int = 0, family: int = socket.AF_INET) -> list[ResolveResult]:
            return [
                {"hostname": host, "host": ip, "port": port, "family": socket.AF_INET, "proto": 0, "flags": 0}
                for ip in ("127.0.0.1", "169.254.1.1", "192.168.1.10", "fe80::1%eth0")
            ]

        async def close(self) -> None:
            return None

    guarded = notify_module._GuardedResolver(Mixed())
    assert [r["host"] for r in await guarded.resolve("nas.lan", 80)] == ["192.168.1.10"]
    await guarded.close()
    assert not notify_module.forbidden_ip(ipaddress.ip_address("fd00::1"))
    assert notify_module.forbidden_ip(ipaddress.ip_address("::ffff:169.254.169.254"))


async def test_alerts_start_and_end() -> None:
    """A new condition is logged and sent once; its end is logged and sent too."""
    sent: list[tuple[str, str, str, bool]] = []
    logs: list[str] = []

    async def sender(url: str, fmt: str, text: str, urgent: bool) -> None:
        sent.append((url, fmt, text, urgent))

    settings = Settings(notify_url="https://ntfy.sh/x", notify_language="it")
    alerts = Alerts(lambda: settings, logs.append, sender)
    hot = {"hot:sda": ("drive_hot", {"drive": "sda", "temp": "51", "max": "50"})}
    await alerts.update(hot)
    await alerts.update(hot)
    await alerts.flush()
    assert len(sent) == 1 and sent[0][3] is True and "51 °C" in sent[0][2] and "massima" in sent[0][2]
    assert logs == ["ALERT: sda is at 51 °C, at or above the maximum of 50 °C. (HFC-304)"]
    assert alerts.status()[0]["kind"] == "drive_hot"
    await alerts.update({})
    await alerts.flush()
    assert sent[1][3] is False and sent[1][2].startswith("Tornato alla normalità")
    assert logs[1].startswith("Over: ") and alerts.status() == []
    await alerts.test()
    assert "prova" in sent[2][2]


async def test_alerts_without_address_or_with_a_failing_one() -> None:
    """No address: only logged. A failing service is logged, never raised."""
    logs: list[str] = []

    async def failing(url: str, fmt: str, text: str, urgent: bool) -> None:
        raise NotifyError("down")

    settings = Settings()
    alerts = Alerts(lambda: settings, logs.append, failing)
    await alerts.update({"safety": ("safety", {})})
    assert len(logs) == 1 and logs[0].startswith("ALERT: Every fan runs at full speed for safety: ")
    with pytest.raises(NotifyError):
        await alerts.test()
    settings = Settings(notify_url="https://x.example/")
    await alerts.update({})
    await alerts.flush()
    assert logs[-1] == "WARNING: cannot send the notification (HFC-801): down"
    await alerts.stop()


async def test_a_message_that_cannot_be_delivered_now_is_tried_again(monkeypatch: pytest.MonkeyPatch) -> None:
    """After a power cut the NAS is up before the router: what it has to say goes out as soon as it can, in order, with its time.

    It was lost with the first try, and an alert that stays on is told once.
    """
    monkeypatch.setattr(alerts_module, "RETRY_S", 0.01)
    monkeypatch.setattr(alerts_module, "RETRY_MAX_S", 0.02)
    tries: list[tuple[str, str]] = []
    logs: list[str] = []
    clock, down = {"now": 1_800_000_000.0, "up": 50.0}, {"on": True}

    async def sender(url: str, fmt: str, text: str, urgent: bool) -> None:
        tries.append((url, text))
        if down["on"]:
            raise NotifyError("cannot connect", again=True)

    async def tried(count: int) -> None:
        for _ in range(500):
            if len(tries) >= count:
                return
            await asyncio.sleep(0.01)
        raise AssertionError(tries)

    settings = Settings(notify_url="https://x.example/a")
    alerts = Alerts(lambda: settings, logs.append, sender, clock=lambda: clock["now"], uptime=lambda: clock["up"])
    await alerts.update({"hot:sda": ("drive_hot", {"drive": "sda", "temp": "51", "max": "50"})})
    await alerts.update({})
    await tried(4)
    assert {text for _, text in tries} == {tries[0][1]} and tries[0][1].startswith("sda is at 51")  # the second one waits
    # The clock was set meanwhile, and the address is another one: that of now, and the time by the clock of now.
    clock["now"], clock["up"] = 1_900_000_000.0, 50.0 + LATE_S
    settings = Settings(notify_url="https://x.example/b")
    down["on"] = False
    tries.clear()
    await alerts.flush()
    late = time.strftime("[%Y-%m-%d %H:%M] ", time.localtime(1_900_000_000.0 - LATE_S))
    assert [url for url, _ in tries] == ["https://x.example/b"] * 2
    assert tries[0][1].startswith(f"{late}sda is at 51") and tries[1][1].startswith(f"{late}Back to normal")
    assert [line for line in logs if "notification" in line] == [
        "WARNING: cannot send the notification, trying again (HFC-801): cannot connect",
        "The notification that could not be sent was delivered",
    ]
    await alerts.stop()


def test_the_next_message_is_tried_at_once_and_puts_off_no_other_try() -> None:
    """Each one began the pause again, twice as long: a server that was back in some minutes got them all half an hour later."""
    clock = Clock()
    begin, tries = clock.now, []

    async def sender(url: str, fmt: str, text: str, urgent: bool) -> None:
        tries.append(round(clock.now - begin))
        raise NotifyError("cannot connect", again=True)

    async def some_minutes() -> None:
        alerts = Alerts(lambda: Settings(notify_url="https://x.example/"), lambda _: None, sender, uptime=lambda: clock.now)
        for at in (0, 10, 20, 100, 104):
            await asyncio.sleep(begin + at - clock.now)
            await alerts.update({f"hot:{at}": ("drive_hot", {"drive": "sda", "temp": "51", "max": "50"})})
        await asyncio.sleep(begin + 300 - clock.now)
        await alerts.stop()

    loop = SimulatedLoop(clock)
    loop.run_until_complete(some_minutes())
    loop.close()
    # 15 s after the first try, then after 30, 60 and 120 more, and with each message.
    assert tries == [0, 10, 15, 20, 45, 100, 104, 105, 225]


async def test_a_message_is_given_up_in_the_end(monkeypatch: pytest.MonkeyPatch) -> None:
    """When it is a day old, when the server says that trying again is of no use, or when nobody wants messages any more."""
    monkeypatch.setattr(alerts_module, "RETRY_S", 0.01)
    tries: list[str] = []
    logs: list[str] = []
    clock, error = {"up": 0.0}, NotifyError("HTTP 503", again=True)

    async def sender(url: str, fmt: str, text: str, urgent: bool) -> None:
        tries.append(text)
        raise error

    settings = Settings(notify_url="https://x.example/")
    alerts = Alerts(lambda: settings, logs.append, sender, uptime=lambda: clock["up"])
    await alerts.update({"safety": ("safety", {})})
    await asyncio.sleep(0.05)
    assert len(tries) >= 2 and len(logs) == 2  # the alert, and the first failure alone
    clock["up"] = GIVE_UP_S
    await alerts.flush()
    assert logs[-1] == "WARNING: cannot send the notification (HFC-801): HTTP 503"
    tries.clear()
    error = NotifyError("HTTP 404")
    await alerts.update({})
    await alerts.flush()
    assert len(tries) == 1 and logs[-1] == "WARNING: cannot send the notification (HFC-801): HTTP 404"
    error = NotifyError("cannot connect", again=True)
    await alerts.update({"safety": ("safety", {})})
    await asyncio.sleep(0.03)
    settings = Settings()
    await alerts.flush()
    assert logs[-1] == "WARNING: cannot send the notification, trying again (HFC-801): cannot connect"
    await alerts.stop()


@pytest.mark.parametrize(
    ("answer", "copies"),
    [
        (b"HTTP/1.1 500 x", 1),
        (b"thanks", 1),  # no HTTP
        (None, 1),  # no answer at all
        (b"", UNSURE_TRIES),  # the connection is closed: Docker does so too, for a container that starts
    ],
)
async def test_a_message_that_may_have_arrived_does_not_come_all_day(
    answer: bytes | None, copies: int, allow_loopback: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A webhook that works and never answers, or with an error, gets each message once, and the next one does not wait.

    Tried again for a day like one that did not leave, a message came some
    fifty times, and the others stayed behind it until the day after.
    """
    monkeypatch.setattr(notify_module, "NOTIFY_TIMEOUT", 0.3)
    monkeypatch.setattr(alerts_module, "RETRY_S", 0.01)
    got: list[str] = []

    async def take(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        got.append(json.loads((await reader.readuntil(b"}")).split(b"\r\n\r\n")[1])["message"])
        if answer is None:
            await reader.read()  # until whoever asks goes away
        elif answer:
            writer.write(answer + b"\r\nContent-Length: 0\r\n\r\n")
        writer.close()

    server = await asyncio.start_server(take, "127.0.0.1", 0)
    settings = Settings(notify_url=f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}/", notify_format="json")
    logs: list[str] = []
    alerts = Alerts(lambda: settings, logs.append)
    await alerts.update({"hot:sda": ("drive_hot", {"drive": "sda", "temp": "51", "max": "50"})})
    await alerts.update({})
    async with asyncio.timeout(10):
        await alerts.flush()
    assert [text[:14] for text in got] == ["sda is at 51 °"] * copies + ["Back to normal"] * copies
    assert len([line for line in logs if line.startswith("WARNING: cannot send the notification (HFC-801):")]) == 2  # given up
    await alerts.stop()
    server.close()


async def test_a_server_that_cannot_be_reached_in_time(monkeypatch: pytest.MonkeyPatch) -> None:
    """The DNS does not answer, as while the router starts: nothing was sent, so it is tried again for as long as it takes."""

    class Silent(AbstractResolver):
        """A DNS server that is not there."""

        async def resolve(self, host: str, port: int = 0, family: int = socket.AF_INET) -> list[ResolveResult]:
            await asyncio.sleep(60)
            return []

        async def close(self) -> None:
            return None

    monkeypatch.setattr(notify_module, "_new_resolver", Silent)
    monkeypatch.setattr(notify_module, "NOTIFY_TIMEOUT", 0.05)
    with pytest.raises(NotifyError, match="cannot connect") as failed:
        await send("http://ntfy.example/topic", "ntfy", "x", True)
    assert failed.value.again and not failed.value.unsure


async def test_a_new_try_respects_the_quiet_hours(monkeypatch: pytest.MonkeyPatch) -> None:
    """They begin while a message cannot be delivered: one that is not urgent goes with those of the night, at their end."""
    monkeypatch.setattr(alerts_module, "RETRY_S", 0.01)
    sent: list[str] = []
    evening = time.mktime((2026, 12, 26, 21, 59, 0, 0, 0, -1))
    clock, down = {"now": evening}, {"on": True}

    async def sender(url: str, fmt: str, text: str, urgent: bool) -> None:
        if down["on"]:
            raise NotifyError("cannot connect", again=True)
        sent.append(text)

    settings = Settings(notify_url="https://x.example/", notify_quiet="* 22-23,0-6 * * *")
    alerts = Alerts(lambda: settings, lambda _: None, sender, clock=lambda: clock["now"], uptime=lambda: clock["now"])
    worn = {"wear:p": ("fan_wear", {"fan": "Back", "percent": "17"})}
    await alerts.update(worn)
    await asyncio.sleep(0.03)
    clock["now"] += 3600
    hot = {"hot:sda": ("drive_hot", {"drive": "sda", "temp": "51", "max": "50"})}
    await alerts.update({**worn, **hot})
    await asyncio.sleep(0.03)
    down["on"] = False
    await alerts.flush()
    assert len(sent) == 1 and sent[0].startswith("sda is at 51")
    clock["now"] = evening + 9 * 3600 + 60
    await alerts.update({**worn, **hot})
    await alerts.flush()
    assert len(sent) == 2 and "[2026-12-26 21:59] Back" in sent[1]
    await alerts.stop()


async def test_the_next_message_and_a_new_address_do_not_wait() -> None:
    """The pause between two tries gets long: another message, or an address put right, ends it."""
    tries: list[str] = []

    async def sender(url: str, fmt: str, text: str, urgent: bool) -> None:
        tries.append(url)
        raise NotifyError("cannot connect", again=True)

    settings = Settings(notify_url="https://x.example/a")
    alerts = Alerts(lambda: settings, lambda _: None, sender)
    for address, conditions in (("a", {"safety": ("safety", {})}), ("a", {}), ("a", {}), ("b", {}), ("b", {})):
        settings = Settings(notify_url=f"https://x.example/{address}")
        await alerts.update(conditions)
        await asyncio.sleep(0.02)
    assert tries == ["https://x.example/a", "https://x.example/a", "https://x.example/b"]
    await alerts.stop()


async def test_no_reminders_pile_up_behind_a_message(monkeypatch: pytest.MonkeyPatch) -> None:
    """Hours without a line give the late message and one reminder, not one for each of those hours."""
    monkeypatch.setattr(alerts_module, "RETRY_S", 0.01)
    sent: list[str] = []
    clock, down = {"now": local(12)}, {"on": True}

    async def sender(url: str, fmt: str, text: str, urgent: bool) -> None:
        if down["on"]:
            raise NotifyError("cannot connect", again=True)
        sent.append(text)

    settings = Settings(notify_url="https://x.example/", notify_repeat_h=1)
    alerts = Alerts(lambda: settings, lambda _: None, sender, clock=lambda: clock["now"], uptime=lambda: clock["now"])
    hot = {"hot:sda": ("drive_hot", {"drive": "sda", "temp": "51", "max": "50"})}
    for _ in range(6):
        await alerts.update(hot)
        await asyncio.sleep(0.03)
        clock["now"] += 3600
    down["on"] = False
    await alerts.flush()
    assert len(sent) == 1 and sent[0].startswith("[2026-03-02 12:00] sda is at 51")
    for _ in range(2):  # the second look has nothing to add
        await alerts.update(hot)
        await alerts.flush()
    assert len(sent) == 2 and sent[1].startswith("Still going on after 6 h: sda")
    await alerts.stop()


@pytest.mark.parametrize(
    ("status", "again"),
    [(502, True), (503, True), (530, True), (429, True), (408, True), (500, False), (504, False), (404, False), (301, False)],
)
async def test_what_may_work_later(allow_loopback: None, status: int, again: bool) -> None:
    """A server that has no time, or a proxy with nobody behind it (530: Cloudflare), may take the message later.

    One that refuses it will refuse it tomorrow too, and one that had an error may have taken it all the same.
    """

    async def answer(_: web.Request) -> web.Response:
        return web.Response(status=status)

    app = web.Application()
    app.router.add_post("/", answer)
    async with TestServer(app) as server:
        with pytest.raises(NotifyError) as caught:
            await send(str(server.make_url("/")), "json", "text", True)
        assert caught.value.again is again
        address = str(server.make_url("/"))
    with pytest.raises(NotifyError) as gone:
        await send(address, "json", "text", True)  # nobody listens there any more
    assert gone.value.again


async def test_slow_notifications_do_not_hold_the_monitor_up() -> None:
    """update() returns at once; messages go out in order; a full queue drops and logs."""
    gate = asyncio.Event()
    sent: list[str] = []
    logs: list[str] = []

    async def slow(url: str, fmt: str, text: str, urgent: bool) -> None:
        await gate.wait()
        if "boom" in text:
            raise ValueError("odd")
        sent.append(text)

    settings = Settings(notify_url="https://x.example/")
    alerts = Alerts(lambda: settings, logs.append, slow)
    conditions = {f"hot:sd{c}": ("drive_hot", {"drive": f"sd{c}", "temp": "51", "max": "50"}) for c in "abc"}
    await asyncio.wait_for(alerts.update(conditions), 1)
    assert sent == []
    await alerts.update({"hot:boom": ("drive_hot", {"drive": "boom", "temp": "51", "max": "50"})})
    gate.set()
    await alerts.flush()
    # The three starts, then (boom failing in between) the three ends.
    assert [text.split()[0] for text in sent] == ["sda", "sdb", "sdc", "Back", "Back", "Back"]
    assert any("ValueError" in line for line in logs)
    # A queue that is full while the server hangs.
    alerts._queue = asyncio.Queue(1)
    await alerts.update({"x": ("safety", {}), "y": ("safety", {}), "z": ("safety", {})})
    assert any("dropped" in line for line in logs)
    await alerts.stop()
    assert alerts_module.QUEUE_SIZE == 100


def test_render_falls_back_to_english() -> None:
    """A text missing in a language is the English one; an unknown key is itself."""
    assert render("it", "alert.safety", {}).startswith("Tutte le ventole")
    assert render("en", "alert.nothing", {}) == "alert.nothing"


def conditions_monitor(tmp_path: Path, fake_sys: Path, fake_dev: Path, **settings: Any) -> Monitor:
    """A monitor whose sda sample is fresh, with alerts that only log."""
    doc = {"drives": [DRIVE], "monitor_drives": [DRIVE], "pwms": [{"path": PWM1, "start": 200, "stop": 60}]}
    monitor = make_monitor(tmp_path, fake_sys, fake_dev, from_dict({**doc, **settings}))
    monitor.alerts = Alerts(monitor._settings, lambda _: None)
    monitor._labels = lambda: {PWM1: "Front fan"}
    return monitor


def test_the_hot_alert_counts_the_sensors_that_are_measured(
    tmp_path: Path, fake_sys: Path, fake_dev: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With an extra sensor missing, the last measure of a sample is a drive: the alert counts those of sensors()."""
    sensor = {"path": "/sys/class/hwmon/hwmon5/temp1_input", "temp_min": 40, "temp_max": 80}
    monitor = conditions_monitor(tmp_path, fake_sys, fake_dev, drives=[DRIVE, "/dev/sdb"], hwmons=[sensor])
    monkeypatch.setattr("hddfancontrol_webui.monitor.FRESH_SAMPLE_SECONDS", 10**9)
    line = {"time_utc": RECENT, "measures": [{"device": "sdb", "temp_celcius": 30.0}, {"device": "sda", "temp_celcius": 55.0}]}
    monitor.temp_log.path.write_text(json.dumps(line) + "\n")
    # Counted on the settings, the hot drive is taken for the sensor: no alert.
    assert HOT not in monitor.conditions({})
    monitor._sensors = lambda: 0
    assert monitor.conditions({})[HOT][0] == "drive_hot"
    summary = monitor.summary()
    assert summary is not None and "sdb 30°C, sda 55°C" in summary[1]
    monitor.history.close()


async def test_a_drive_that_says_only_zero_degrees_has_no_sensor(
    tmp_path: Path, fake_sys: Path, fake_dev: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A RAID volume, or a drive without a sensor, keeps its fans at the minimum however hot it gets: an alert says so.

    Never for a drive that has said anything else, however cold its place
    is, nor for one that sleeps; and the alert lasts over a restart of
    hddfancontrol, but not once the fans do not follow that drive any more.
    """
    monkeypatch.setattr("hddfancontrol_webui.monitor.FRESH_SAMPLE_SECONDS", 10**9)
    zero = "no_temp:/dev/disk/by-id/wwn-0x5000c500e0000001"
    monitor = conditions_monitor(tmp_path, fake_sys, fake_dev, drives=[DRIVE, "/dev/sdb"])
    clock = {"minute": 0}

    def look(sda: float | None, sdb: float | None, minutes: int = 1) -> set[str]:
        """The alerts of this kind after a sample with these temperatures, some minutes after the one before."""
        clock["minute"] += minutes
        measures = [{"device": "sda ST4000VN006", "temp_celcius": sda}, {"device": "sdb", "temp_celcius": sdb}]
        line = {"time_utc": f"{RECENT[:10]}T00:{clock['minute']:02}:00Z", "measures": measures}
        with monitor.temp_log.path.open("a") as log:
            log.write(json.dumps(line) + "\n")
        return zeros()

    def zeros() -> set[str]:
        """The alerts of this kind now."""
        found = monitor.conditions({}, now=1000.0 + 60 * clock["minute"])
        return {key for key, (kind, _) in found.items() if kind == "drive_no_temp"}

    assert look(None, 30.0) == look(None, 30.0, 4) == set()  # asleep it says nothing
    assert look(0.0, 30.0) == look(None, 30.0) == set()  # not yet
    assert look(0.0, 0.0) == {zero}  # sdb has a sensor: it was at 30
    assert look(None, 0.0, 10) == {zero}
    monitor.temp_log.fence()  # hddfancontrol starts again: no sample for now
    clock["minute"] += 1
    assert zeros() == {zero}
    assert monitor.alerts is not None
    await monitor.alerts.update(monitor.conditions({}, now=1000.0 + 60 * clock["minute"]))
    assert monitor.alerts.active[zero]["params"] == {"drive": "sda ST4000VN006"}
    assert "drive_no_temp" not in URGENT_KINDS and ZERO_SECONDS + 300 < NOTE_GRACE_S  # a note on it lasts over a restart
    with monkeypatch.context() as patch:
        others = [drive for drive in monitor.hardware.drives(full=False) if drive.name != "sda"]
        patch.setattr(monitor.hardware, "drives", lambda full=True: others)
        assert zeros() == set()  # it is told that it is gone
    settings = monitor._settings()
    monitor._settings = lambda: replace(settings, pwms=())
    assert zeros() == set()  # no fan follows it
    monitor._settings = lambda: settings
    assert look(21.0, 30.0) == look(0.0, 30.0) == look(0.0, 30.0, 10) == set()  # it has a sensor after all
    monitor._measured.clear()
    assert look(0.0, 30.0) == set() and look(0.0, 30.0, 3) == {zero}
    clock["minute"] += 1
    line = {"time_utc": f"{RECENT[:10]}T00:{clock['minute']:02}:00Z", "measures": [{"device": "sdb", "temp_celcius": 30.0}]}
    with monitor.temp_log.path.open("a") as log:
        log.write(json.dumps(line) + "\n")
    assert zeros() == set() and monitor._zero_since == {}  # taken out of the drives that control the fans
    monitor.history.close()


def test_a_restart_while_the_sample_is_read_makes_no_sensor_a_hot_drive(
    tmp_path: Path, fake_sys: Path, fake_dev: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The sensors are counted before the sample is read: one fewer from then on, a hot processor is still no drive.

    A restart of hddfancontrol between the two leaves the count of the run
    that wrote the sample, or no sample at all; never a new count for an
    old sample.
    """
    monitor = conditions_monitor(tmp_path, fake_sys, fake_dev, drive_temp_min=30, drive_temp_max=50, target_temp=35)
    monkeypatch.setattr("hddfancontrol_webui.monitor.FRESH_SAMPLE_SECONDS", 10**9)
    measures = [{"device": "sda", "temp_celcius": 40.0}, {"device": "coretemp.0/1", "temp_celcius": 88.0}]
    (tmp_path / "temps.jsonl").write_text(json.dumps({"time_utc": RECENT, "measures": measures}) + "\n")
    counts = {"sensors": 1}
    monitor._sensors = lambda: counts["sensors"]
    latest = monitor.temp_log.latest

    def restarted() -> dict[str, Any] | None:
        """The last sample of a run whose sensors were counted just before it ended."""
        counts["sensors"] = 0
        return latest()

    monkeypatch.setattr(monitor.temp_log, "latest", restarted)
    assert not [key for key in monitor.conditions({}) if key.startswith("hot:")]
    counts["sensors"] = 1
    summary = monitor.summary()
    assert summary is not None and "controlled: sda 40°C (hottest sda 40°C) | sensors: coretemp.0/1 88°C" in summary[1]
    monitor.history.close()


def test_conditions_hot_drive_at_the_ceiling(
    tmp_path: Path, fake_sys: Path, fake_dev: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The ceiling of the fan controller raises drive_hot even under a higher maximum of the settings."""
    monitor = conditions_monitor(tmp_path, fake_sys, fake_dev, drive_temp_min=30, drive_temp_max=50, target_temp=35)
    monkeypatch.setattr("hddfancontrol_webui.monitor.FRESH_SAMPLE_SECONDS", 10**9)
    monkeypatch.setattr("hddfancontrol_webui.fancontrol.DRIVE_CEILING", 39.0)  # the sample says 40
    assert monitor.conditions({})[HOT] == ("drive_hot", {"drive": "sda", "temp": "40", "max": "39"})
    monitor.history.close()


def test_a_failed_probe_does_not_end_the_hot_alert(
    tmp_path: Path, fake_sys: Path, fake_dev: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A null reading of a hot drive (a probe that failed during a scrub) keeps drive_hot for NULL_HOLD_INTERVALS, like the fans.

    Without the hold, the alert ended at the null and a new urgent one
    started at the next sample.
    """
    from datetime import datetime, timedelta

    monitor = conditions_monitor(tmp_path, fake_sys, fake_dev, drive_temp_min=30, drive_temp_max=40, target_temp=35)
    monkeypatch.setattr("hddfancontrol_webui.monitor.FRESH_SAMPLE_SECONDS", 10**9)
    assert HOT in monitor.conditions({})
    log = tmp_path / "temps.jsonl"
    first = datetime.fromisoformat(json.loads(log.read_text().splitlines()[-1])["time_utc"])
    interval = monitor._settings().interval_s

    def sample(seconds: float) -> None:
        when = (first + timedelta(seconds=seconds)).isoformat()
        line = {"time_utc": when, "measures": [{"device": "sda", "temp_celcius": None}]}
        log.write_text(log.read_text() + json.dumps(line) + "\n")

    sample(interval)  # one failed probe: still hot
    assert monitor.conditions({})[HOT][1]["temp"] == "40"
    sample(interval * (fancontrol.NULL_HOLD_INTERVALS + 2))  # asleep for good: the alert may end
    assert HOT not in monitor.conditions({})
    monitor.history.close()


def test_a_restart_of_fan_control_does_not_end_the_hot_alert(
    tmp_path: Path, fake_sys: Path, fake_dev: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Saving the settings hides the samples so far: the hot alert waits for the next one instead of ending."""
    monitor = conditions_monitor(tmp_path, fake_sys, fake_dev, drive_temp_min=30, drive_temp_max=40, target_temp=35)
    monkeypatch.setattr("hddfancontrol_webui.monitor.FRESH_SAMPLE_SECONDS", 10**9)
    assert monitor.alerts is not None
    monitor.temp_log.fence()
    assert HOT not in monitor.conditions({}, now=0.0)  # nothing was hot before: nothing is held
    monitor.temp_log._fence, monitor.temp_log._key = (0, 0), None
    kind, params = monitor.conditions({}, now=0.0)[HOT]
    monitor.alerts.active[HOT] = {"kind": kind, "params": params, "since": 0}
    monitor.alerts.active["safety"] = {"kind": "safety", "params": {}, "since": 0}
    monitor.temp_log.fence()
    assert monitor.temp_log.latest() is None
    found = monitor.conditions({}, now=60.0)
    assert found[HOT] == (kind, params) and "safety" not in found
    assert HOT not in monitor.conditions({}, now=float(10**9 + 60))  # no sample for too long: it says nothing any more
    monitor._settings = lambda: from_dict({})
    assert HOT not in monitor.conditions({}, now=60.0)  # no drive is controlled any more
    monitor.history.close()


def test_a_host_that_slept_does_not_end_the_hot_alert(
    tmp_path: Path, fake_sys: Path, fake_dev: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The host slept, or its clock was set: the last sample looks old, but says no less than before. The next one counts."""
    clock = {"now": 1_800_000_000.0}
    monkeypatch.setattr("hddfancontrol_webui.monitor.time.time", lambda: clock["now"])
    monitor = conditions_monitor(tmp_path, fake_sys, fake_dev, drive_temp_max=50)

    def measured(temp: float) -> None:
        """hddfancontrol writes a sample."""
        when = datetime.fromtimestamp(clock["now"], UTC).isoformat()
        with monitor.temp_log.path.open("a") as log:
            log.write(json.dumps({"time_utc": when, "measures": [{"device": "sda ST", "temp_celcius": temp}]}) + "\n")

    measured(55.0)
    kind, params = monitor.conditions({}, now=0.0)[HOT]
    assert monitor.alerts is not None
    monitor.alerts.active[HOT] = {"kind": kind, "params": params, "since": 0}
    clock["now"] += 8 * 3600
    assert monitor.conditions({}, now=30.0)[HOT] == (kind, params)
    measured(30.0)
    assert HOT not in monitor.conditions({}, now=60.0)
    # A sample that is old by every clock says nothing.
    measured(55.0)
    assert HOT in monitor.conditions({}, now=90.0)
    clock["now"] += 8 * 3600
    assert HOT not in monitor.conditions({}, now=90.0 + 8 * 3600)
    monitor.history.close()


def test_conditions_hot_drive(tmp_path: Path, fake_sys: Path, fake_dev: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A fresh sample at the maximum raises drive_hot; it ends only under the maximum minus the margin."""
    monitor = conditions_monitor(tmp_path, fake_sys, fake_dev, drive_temp_min=30, drive_temp_max=40, target_temp=35)
    monkeypatch.setattr("hddfancontrol_webui.monitor.FRESH_SAMPLE_SECONDS", 10**9)
    found = monitor.conditions({})
    assert found[HOT] == ("drive_hot", {"drive": "sda", "temp": "40", "max": "40"})
    assert monitor.alerts is not None
    monitor.alerts.active[HOT] = {"kind": "drive_hot", "params": {}, "since": 0}
    monitor._settings = lambda: from_dict({"drives": [DRIVE], "drive_temp_min": 30, "drive_temp_max": 41, "target_temp": 35})
    assert HOT in monitor.conditions({})  # 40 > 41 - 2: still on
    # A drive's own maximum counts over the common one.
    monitor.alerts.active.clear()
    own = {DRIVE: {"max": 39}}
    monitor._settings = lambda: from_dict({"drives": [DRIVE], "drive_temp_min": 30, "drive_temp_max": 50, "drive_limits": own})
    assert monitor.conditions({})[HOT][1]["max"] == "39"
    # The same for a drive given by its by-path name, as the fan controller reads it.
    by_path = fake_dev / "disk" / "by-path"
    by_path.mkdir()
    (by_path / "pci-0000:00:17.0-ata-1").symlink_to("../../sda")
    path = "/dev/disk/by-path/pci-0000:00:17.0-ata-1"
    own = {path: {"max": 60}}
    monitor._settings = lambda: from_dict(
        {"drives": [path], "drive_temp_min": 30, "drive_temp_max": 40, "target_temp": 35, "drive_limits": own}
    )
    assert HOT not in monitor.conditions({})  # 40 under its own 60
    monkeypatch.setattr("hddfancontrol_webui.monitor.FRESH_SAMPLE_SECONDS", 1)
    assert HOT not in monitor.conditions({})  # an old sample says nothing
    monitor.history.close()


async def test_a_hot_drive_measured_seldom_is_one_alert(
    tmp_path: Path, fake_sys: Path, fake_dev: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With an interval of 15 minutes the last sample is older than 10 most of the time: it still says what is known.

    The alert was over 10 minutes after each sample, and started again at
    the next: two messages per interval, one of them untrue.
    """
    start = 1_800_000_000
    clock = {"now": start}
    monkeypatch.setattr("hddfancontrol_webui.monitor.time.time", lambda: clock["now"])
    monitor = conditions_monitor(tmp_path, fake_sys, fake_dev)
    monitor._settings = lambda: from_dict({"drives": [DRIVE], "drive_temp_max": 50, "interval_s": 900})
    began: list[int] = []
    alerts = Alerts(monitor._settings, lambda line: began.append(clock["now"] - start), clock=lambda: clock["now"])
    monitor.alerts = alerts
    for now in range(0, 2700, 30):
        clock["now"] = start + now
        if now % 900 == 0:
            when = datetime.fromtimestamp(clock["now"], UTC).isoformat()
            sample = {"time_utc": when, "measures": [{"device": "sda ST", "temp_celcius": 55.0}]}
            monitor.temp_log.path.write_text(json.dumps(sample) + "\n")
        await alerts.update(monitor.conditions({}, now=clock["now"]))
    assert began == [0]  # and it was never over
    clock["now"] = start + 1800 + 2700  # three intervals without a sample
    await alerts.update(monitor.conditions({}, now=clock["now"]))
    assert began == [0, 4500] and not alerts.active
    monitor.history.close()


def test_conditions_stalled_fan(tmp_path: Path, fake_sys: Path, fake_dev: Path) -> None:
    """A fan seen turning that shows 0 RPM well over its stop value is stalled after a while."""
    monitor = conditions_monitor(tmp_path, fake_sys, fake_dev)
    monitor.record_once()
    assert not monitor.conditions({"mode": "running"}, now=0)  # seen turning at 812 RPM
    (fake_sys / "class/hwmon/hwmon2/fan1_input").write_text("0\n")
    (fake_sys / "class/hwmon/hwmon2/pwm1").write_text("200\n")
    monitor.record_once()
    assert "stalled:" + PWM1 not in monitor.conditions({"mode": "running"}, now=10)
    found = monitor.conditions({"mode": "running"}, now=10 + FAN_STALL_SECONDS)
    assert found["stalled:" + PWM1] == ("fan_stalled", {"fan": "Front fan", "percent": "78"})
    assert not monitor.conditions({"mode": "pwm_test"}, now=1000)  # the PWM test stops fans on purpose
    (fake_sys / "class/hwmon/hwmon2/pwm1").write_text("100\n")  # under halfway between stop and start
    monitor.record_once()
    assert not monitor.conditions({"mode": "running"}, now=2000)
    (fake_sys / "class/hwmon/hwmon2/pwm1").write_text("200\n")
    monitor.record_once()
    assert not monitor.conditions({"mode": "running"}, now=3000)  # the time counts from now
    assert "stalled:" + PWM1 in monitor.conditions({"mode": "running"}, now=3000 + FAN_STALL_SECONDS)
    monitor.history.close()


def test_a_fan_stopped_before_the_start_is_stalled(tmp_path: Path, fake_sys: Path, fake_dev: Path) -> None:
    """A fan seen turning in an earlier run, and stopped when the web UI starts, raises fan_stalled; one never seen does not."""
    speed = fake_sys / "class/hwmon/hwmon2/fan1_input"
    (fake_sys / "class/hwmon/hwmon2/pwm1").write_text("200\n")
    speed.write_text("0\n")

    def stalled(**settings: Any) -> bool:
        """Start a web UI on the same history.db: does it tell the fan stalled?"""
        monitor = conditions_monitor(tmp_path, fake_sys, fake_dev, **settings)
        monitor.record_once()
        monitor.conditions({"mode": "running"}, now=0)
        found = monitor.conditions({"mode": "running"}, now=FAN_STALL_SECONDS)
        monitor.history.close()
        return any(key.startswith("stalled:") for key in found)

    chip = "/sys/devices/platform/nct6775.656"
    fan = {"path": PWM1, "start": 200, "stop": 60, "chip": chip}
    assert not stalled(pwms=[fan])  # never seen turning: it may have no speed sensor
    speed.write_text("800\n")
    assert not stalled(pwms=[fan])
    speed.write_text("0\n")
    assert stalled(pwms=[fan])
    # Another output found at the same path after a boot is another fan.
    assert not stalled(pwms=[{**fan, "chip": "/sys/devices/platform/it87.2624"}])
    # Taken out of the settings (just above), the first one starts afresh.
    assert not stalled(pwms=[fan])
    speed.write_text("800\n")
    assert not stalled(pwms=[fan])
    speed.write_text("0\n")
    # Set by the environment, its chip is not known until the start of fan control: not forgotten meanwhile.
    assert not stalled(pwms=[{**fan, "chip": None}])
    assert stalled(pwms=[fan])


def test_the_fan_of_another_chip_is_not_the_chosen_one(tmp_path: Path, fake_sys: Path, fake_dev: Path) -> None:
    """While the chip of a fan is gone, the fan found at its path neither marks it as seen turning nor as stalled."""
    speed = fake_sys / "class/hwmon/hwmon2/fan1_input"
    (fake_sys / "class/hwmon/hwmon2/pwm1").write_text("200\n")
    gone = {"path": PWM1, "start": 200, "stop": 60, "chip": "/sys/devices/platform/it87.2624"}
    monitor = conditions_monitor(tmp_path, fake_sys, fake_dev, pwms=[gone])
    status = {"mode": "fans_missing", "missing_pwms": [PWM1]}
    monitor.record_once()  # it turns at 812 RPM, but it is the fan of the nct6775
    monitor.conditions(status, now=0)
    assert monitor.history.get_meta(SPUN_KEY) is None
    monitor.history.set_meta(SPUN_KEY, json.dumps([gone["chip"] + "|pwm1"]))
    monitor._spun = None
    speed.write_text("0\n")
    monitor.record_once()
    monitor.conditions(status, now=0)
    assert "stalled:" + PWM1 not in monitor.conditions(status, now=FAN_STALL_SECONDS)
    assert "it87" in (monitor.history.get_meta(SPUN_KEY) or "")  # still chosen: not forgotten
    monitor.history.close()


def test_the_texts_are_read_at_the_start(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """When there is something to say, their disk may not answer: from then on nobody opens them again."""
    before = {lang: render(lang, "alert.drive_missing", {"drive": "sda"}) for lang in NOTIFY_LANGUAGES}
    assert len(set(before.values())) == len(NOTIFY_LANGUAGES)
    alerts_module.texts.cache_clear()
    Alerts(Settings, lambda _: None)
    monkeypatch.setattr(alerts_module, "I18N_DIR", tmp_path)
    assert {lang: render(lang, "alert.drive_missing", {"drive": "sda"}) for lang in NOTIFY_LANGUAGES} == before
    assert not any(key.startswith("tab.") for key in alerts_module.texts("it"))  # only what the messages are made of


async def test_the_alerts_go_out_while_the_database_does_not_answer(
    tmp_path: Path, fake_sys: Path, fake_dev: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With a /config that hangs only the history is lost: what starts and ends is told, and what SMART said counts on."""
    monkeypatch.setattr("hddfancontrol_webui.monitor.FRESH_SAMPLE_SECONDS", 10**9)
    logged: list[str] = []
    sent: list[str] = []
    answers = threading.Event()

    async def sender(url: str, fmt: str, text: str, urgent: bool) -> None:
        sent.append(text)

    def sample(minute: int, temp: float) -> None:
        when = f"{RECENT[:10]}T00:{minute:02}:00Z"
        line = {"time_utc": when, "measures": [{"device": "sda", "temp_celcius": temp}]}
        with monitor.temp_log.path.open("a") as log:  # as hddfancontrol does: written over, it may look the same as before
            log.write(json.dumps(line) + "\n")

    monitor = conditions_monitor(tmp_path, fake_sys, fake_dev, drive_temp_max=50, notify_url="http://192.0.2.1/x")
    monitor.alerts = Alerts(monitor._settings, logged.append, sender, store=monitor.history)
    monitor.history.save_smart(DRIVE, {"status": "failing", "warnings": []})
    sample(1, 30.0)
    await monitor._record_step()
    assert set(monitor.alerts.active) == {f"smart:{DRIVE}"}
    with pytest.raises(TimeoutError):
        monitor.history._disk.call(lambda: answers.wait(5), 0.1)
    (fake_sys / "class/hwmon/hwmon2/fan1_input").write_text("0\n")
    for minute, temp, active in ((2, 55.0, {f"smart:{DRIVE}", HOT}), (3, 30.0, {f"smart:{DRIVE}"})):
        sample(minute, temp)
        monitor._written_at = -math.inf  # another half a minute later
        with pytest.raises(sqlite3.OperationalError, match="does not answer"):
            await monitor._record_step()  # the history cannot be written, which the loop logs
        assert set(monitor.alerts.active) == active
    await monitor.alerts.flush()
    assert len(sent) == 3 and "sda" in sent[1] and "55" in sent[1] and "sda" in sent[2]
    assert monitor._fans[PWM1][1] == 0  # read now, for the alert of a fan that stops
    assert sum("cannot keep the notes" in line for line in logged) == 1
    answers.set()
    assert monitor.history._disk._late is not None and monitor.history._disk._late.result(5)
    await monitor._record_step()
    assert monitor.history.get_meta(RAISED_KEY) is not None
    await monitor.alerts.stop()
    monitor.history.close()


def test_the_fans_seen_turning_are_read_again_when_the_database_answers(
    tmp_path: Path, fake_sys: Path, fake_dev: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Asked at the start of a run and not read, those of the runs before are not lost, nor written over."""
    monitor = conditions_monitor(tmp_path, fake_sys, fake_dev)
    logged: list[str] = []
    monitor._log = logged.append
    monitor.history.set_meta(SPUN_KEY, json.dumps([PWM1]))
    (fake_sys / "class/hwmon/hwmon2/fan1_input").write_text("0\n")
    monitor.record_once()
    read = monitor.history.get_meta

    def hanging(key: str) -> str | None:
        raise sqlite3.OperationalError("the disk does not answer")

    monkeypatch.setattr(monitor.history, "get_meta", hanging)
    for _ in range(2):
        assert monitor._seen_turning(monitor._settings()) == set()  # it stands still, and nobody knows of it
    assert len(logged) == 1 and "does not answer" in logged[0]
    monkeypatch.setattr(monitor.history, "get_meta", read)
    assert monitor._seen_turning(monitor._settings()) == {PWM1} and "works again" in logged[-1]
    monitor.history.close()


def test_the_fans_seen_turning_are_kept_whatever_happens(tmp_path: Path, fake_sys: Path, fake_dev: Path) -> None:
    """Not forgotten while settings.json is broken; a bad value or a failed write never stops the alerts."""
    monitor = conditions_monitor(tmp_path, fake_sys, fake_dev)
    logged: list[str] = []
    monitor._log = logged.append
    monitor.history.set_meta(SPUN_KEY, "7")
    monitor.record_once()
    save = monitor.history.set_meta

    def full(key: str, value: str) -> None:
        raise sqlite3.OperationalError("database or disk is full")

    monitor.history.set_meta = full  # type: ignore[method-assign]  # the disk is full
    for _ in range(2):
        assert monitor._seen_turning(monitor._settings()) == {PWM1}
    assert len(logged) == 1 and "disk is full" in logged[0]
    monitor.history.set_meta = save  # type: ignore[method-assign]
    monitor.conditions({"mode": "running"})
    assert json.loads(monitor.history.get_meta(SPUN_KEY) or "") == [PWM1] and "works again" in logged[-1]
    # The environment that stands in for a broken settings.json lists no fan.
    monitor._settings_ok = lambda: False
    assert monitor._seen_turning(Settings()) == {PWM1}
    monitor._settings_ok = lambda: True
    assert monitor._seen_turning(Settings()) == set()
    assert monitor.history.get_meta(SPUN_KEY) == "[]"
    monitor.history.close()


def test_conditions_a_fan_that_cannot_be_written(tmp_path: Path, fake_sys: Path, fake_dev: Path) -> None:
    """Writes that fail for a while raise an urgent alert, for the fans under control only."""
    monitor = conditions_monitor(tmp_path, fake_sys, fake_dev)

    def told(seconds: float, path: str = PWM1, **status: Any) -> dict[str, Any]:
        """The alerts of writes to path that failed for so long."""
        fans = {"auto": {}, "unwritable": {path: {"error": "Input/output error", "seconds": seconds}}}
        found = monitor.conditions({"mode": "running", "fans": fans, **status})
        return {key: value for key, value in found.items() if key.startswith("unwritable:")}

    assert not told(FAN_WRITE_SECONDS - 1)
    alert = told(FAN_WRITE_SECONDS)["unwritable:" + PWM1]
    assert alert == ("fan_unwritable", {"fan": "Front fan", "error": "Input/output error"})
    assert alert[0] in URGENT_KINDS
    text = render("en", "alert." + alert[0], alert[1])
    assert text.startswith("Front fan cannot be controlled") and "(Input/output error)" in text
    assert not told(3600, path="/sys/class/hwmon/hwmon2/pwm2")  # only moved by a slider
    assert not told(3600, missing_pwms=[PWM1])  # its missing chip is told instead
    settings = from_dict({"pwms": [{"path": PWM1, "start": 200, "stop": 60}]})
    monitor._settings = lambda: settings  # without a drive, no fan is controlled
    assert not told(3600)
    monitor.history.close()


def test_conditions_safety_smart_missing(tmp_path: Path, fake_sys: Path, fake_dev: Path) -> None:
    """Fan safety, bad SMART and lost fan chips are alerts too."""
    monitor = conditions_monitor(tmp_path, fake_sys, fake_dev)
    monitor.history.save_smart(DRIVE, {"status": "failing"})
    monitor.history.save_smart("/dev/disk/by-id/ata-Old", {"status": "warning"})
    status = {"fans": {"safety": True, "auto": {}}, "missing_pwms": [PWM1, "/sys/class/hwmon/hwmon9/pwm3"]}
    found = monitor.conditions(status)
    assert found["safety"] == ("safety", {})
    assert found["smart:" + DRIVE] == (
        "smart_failing",
        {"drive": "ST4000VN006 (sda)", "warnings": [], "counts": {"failed": []}},
    )
    assert "smart:/dev/disk/by-id/ata-Old" not in found  # not monitored
    assert found["fans_missing"] == ("fans_missing", {"fans": "Front fan, pwm3"})
    # An extra sensor that is not on the host: told, but nothing that needs a hand in the quiet hours.
    assert "sensors_missing" not in found
    lost = ["/sys/class/hwmon/hwmon5/temp1_input", "/sys/class/hwmon/hwmon9/temp2_input"]
    assert monitor.conditions({"missing_hwmons": lost})["sensors_missing"] == ("sensors_missing", {"sensors": ", ".join(lost)})
    assert "sensors_missing" not in URGENT_KINDS
    # A control loop that failed runs the fans at full speed: that is an alert too.
    assert "safety" in monitor.conditions({"fans": {"error": "boom", "auto": {}}})
    monitor._labels = lambda: {}
    assert monitor._fan_name(PWM1) == "nct6798 pwm1"
    monitor.history.close()


def test_conditions_drive_left_out(tmp_path: Path, fake_sys: Path, fake_dev: Path) -> None:
    """With LEAVE_OUT_DEAD_DRIVES the alert says that the fans go on, of a drive that is gone and of one that does not answer."""
    gone = "/dev/disk/by-id/ata-Gone_123"
    monitor = conditions_monitor(tmp_path, fake_sys, fake_dev)
    fans = {"pwms": [{"path": PWM1, "start": 200, "stop": 60}]}
    settings = {"drives": [DRIVE, gone, "/dev/nvme0n1"], "monitor_drives": [DRIVE, gone], **fans}
    monitor._settings = lambda: from_dict(settings)
    monitor.history.save_smart(DRIVE, {"status": "error", "messages": ["Read Device Identity failed"]})
    # At once, before the look of the supervisor that leaves it out: never first the one that says "full speed".
    assert monitor.conditions({"leave_out": True})["missing:" + gone] == ("fan_drive_left_out", {"drive": "ata-Gone_123"})
    found = monitor.conditions({"leave_out": True, "missing_drives": [DRIVE, gone]})
    assert found["missing:" + DRIVE] == ("fan_drive_left_out", {"drive": "ST4000VN006 (sda)"})
    assert found["missing:" + gone][0] == "fan_drive_left_out" and "smart_error:" + DRIVE in found
    assert "fan_drive_left_out" in URGENT_KINDS
    # With no other drive left the fans are at full speed all the same.
    none_left = monitor.conditions({"leave_out": True, "missing_drives": [DRIVE, gone, "/dev/nvme0n1"]})
    assert {none_left["missing:" + drive][0] for drive in (DRIVE, gone, "/dev/nvme0n1")} == {"fan_drive_missing"}
    # Without fans nobody goes on with anything, and a drive that is there is not told as gone.
    without = from_dict({**settings, "pwms": []})
    monitor._settings = lambda: without
    alone = monitor.conditions({"leave_out": True, "missing_drives": [DRIVE, gone]})
    assert alone["missing:" + gone][0] == "drive_missing" and "missing:" + DRIVE not in alone
    monitor.history.close()


def test_conditions_missing_drive_and_unreadable_smart(tmp_path: Path, fake_sys: Path, fake_dev: Path) -> None:
    """A monitored drive gone from the host, or whose SMART data cannot be read, raises an alert."""
    gone = "/dev/disk/by-id/ata-Gone_123"
    nvme = "/dev/disk/by-id/nvme-Samsung_980_S64"
    monitor = conditions_monitor(tmp_path, fake_sys, fake_dev)
    monitor._settings = lambda: from_dict({"drives": [DRIVE], "monitor_drives": [DRIVE, gone, nvme, "/dev/sda"]})
    monitor.history.save_smart(gone, {"status": "error", "messages": ["No such device"]})
    monitor.history.save_smart(nvme, {"status": "error", "messages": ["Smartctl open device failed"]})
    found = monitor.conditions({})
    assert found["missing:" + gone] == ("drive_missing", {"drive": "ata-Gone_123"})
    # The fans follow it: they are at full speed, and it cannot be archived before it is taken out of their drives.
    fans = {"pwms": [{"path": PWM1, "start": 200, "stop": 60}]}
    followed = from_dict({"drives": [DRIVE, gone, "ata"], "monitor_drives": [DRIVE], **fans})
    monitor._settings = lambda: followed
    assert monitor.conditions({})["missing:" + gone] == ("fan_drive_missing", {"drive": "ata-Gone_123"})
    assert "fan_drive_missing" in URGENT_KINDS
    # With /sys read only nobody drives the fans: only a monitored drive is told of, and not of full speed.
    assert "missing:" + gone not in monitor.conditions({"mode": "read_only"})
    without_fans = from_dict({"drives": [DRIVE, gone], "monitor_drives": [DRIVE, gone]})
    monitor._settings = lambda: without_fans
    assert monitor.conditions({})["missing:" + gone][0] == "drive_missing"
    assert "smart_error:" + gone not in found  # missing says it all
    assert found["smart_error:" + nvme] == (
        "smart_error",
        {"drive": "Samsung 980 (nvme0n1)", "error": "Smartctl open device failed"},
    )
    assert "missing:/dev/sda" not in found and "missing:" + DRIVE not in found
    # Without any drive in /dev, nothing is said about missing drives.
    monitor.hardware = Hardware(tmp_path / "nothing", fake_sys)
    assert not any(key.startswith("missing:") for key in monitor.conditions({}))
    monitor.history.close()


async def test_notes_on_alerts(tmp_path: Path) -> None:
    """A note hides an alert until it gets worse or ends; it survives a restart in the database."""
    settings = Settings()
    store = History(tmp_path / "history.db")
    alerts = Alerts(lambda: settings, lambda _: None, store=store)
    smart = {"drive": "sda", "warnings": ["crc_errors"], "counts": {"crc_errors": 5}}
    await alerts.update(
        {"smart:a": ("smart_warning", smart), "hot:sda": ("drive_hot", {"drive": "sda", "temp": "51", "max": "50"})}
    )
    assert alerts.ack("smart:a") and alerts.ack("hot:sda")
    assert not alerts.ack("nothing") and not alerts.ack("banner:no_auth")
    await alerts.update(
        {"smart:a": ("smart_warning", smart), "hot:sda": ("drive_hot", {"drive": "sda", "temp": "52", "max": "50"})}
    )
    assert all(a["acknowledged"] for a in alerts.status())  # a new temperature is the same alert
    alerts.unack("smart:a")
    assert {a["key"]: a["acknowledged"] for a in alerts.status()} == {"smart:a": False, "hot:sda": True}
    assert set(store.notes()) == {"hot:sda"}  # or it would be noted again after a restart
    assert alerts.ack("smart:a")

    awake = {"now": 1000.0}
    again = Alerts(lambda: settings, lambda _: None, store=store, awake=lambda: awake["now"])
    assert set(again.acks) == {"smart:a", "hot:sda"}
    worse = {**smart, "counts": {"crc_errors": 6}}
    await again.update({"smart:a": ("smart_warning", worse)})
    assert again.status()[0]["acknowledged"] is False  # one more CRC error: shown again
    awake["now"] += NOTE_GRACE_S
    await again.update({"smart:a": ("smart_warning", worse)})
    assert "hot:sda" not in again.acks and "hot:sda" not in store.notes()  # the hot alert ended while it was off
    again.unack("smart:a")
    again.unack("smart:a")
    assert set(store.notes()) == set()
    store.close()


async def test_a_restart_keeps_the_notes(tmp_path: Path) -> None:
    """An alert taken note of stays hidden after a restart, though the first looks do not see it yet.

    The first look comes before the first sample and the fan wear check: it
    deleted the notes of these alerts, which showed again a moment later.
    """
    settings = Settings()
    store = History(tmp_path / "history.db")
    wear = {"wear:p": ("fan_wear", {"fan": "Back", "percent": "17"})}
    hot = {"hot:sda": ("drive_hot", {"drive": "sda", "temp": "51", "max": "50"})}
    first = Alerts(lambda: settings, lambda _: None, store=store)
    await first.update({**wear, **hot})
    assert first.ack("wear:p") and first.ack("hot:sda")

    awake, slept = {"now": 0.0}, 8 * 3600.0  # the host goes to sleep right after the start: nobody looks meanwhile
    clocks: dict[str, Callable[[], float]] = {
        "uptime": lambda: awake["now"] + (slept if awake["now"] else 0),
        "awake": lambda: awake["now"],
    }
    again = Alerts(lambda: settings, lambda _: None, store=store, **clocks)
    await again.update({})
    assert set(store.notes()) == {"wear:p", "hot:sda"}  # a second restart right away keeps them too
    awake["now"] = 10.0
    await again.update({})
    assert set(store.notes()) == {"wear:p", "hot:sda"}
    awake["now"] = 30.0
    await again.update({**wear, **hot})
    assert all(a["acknowledged"] for a in again.status())
    # Once back, the note ends with its alert as always, also before the end of the wait.
    awake["now"] = 60.0
    await again.update(wear)
    assert set(again.acks) == set(store.notes()) == {"wear:p"}
    await again.update({**wear, **hot})
    assert [a["acknowledged"] for a in again.status()] == [True, False]
    store.close()


async def test_notes_are_read_as_soon_as_they_can_be(tmp_path: Path) -> None:
    """A database that cannot be opened at the start (a full /config) stops nothing; its notes and counts come later.

    Until then what was taken note of shows again. A note of this run counts
    more than the one saved, and those of alerts that are over end after
    the same wait as at a start.
    """
    settings = Settings()
    path = tmp_path / "history.db"
    wear = {"wear:p": ("fan_wear", {"fan": "Back", "percent": "17"})}
    crc = {"smart:a": ("smart_warning", {"drive": "a", "counts": {"crc_errors": 5}})}
    worse = {"smart:a": ("smart_warning", {"drive": "a", "counts": {"crc_errors": 6}})}
    store = History(path)
    first = Alerts(lambda: settings, lambda _: None, store=store, clock=lambda: 1000.0)
    await first.update({**wear, **crc, "gone": ("safety", {})})
    assert all(first.ack(key) for key in ("wear:p", "smart:a", "gone"))
    store.close()

    aside = path.rename(tmp_path / "aside")
    path.mkdir()
    store, awake = History(path), {"now": 0.0}
    again = Alerts(lambda: settings, lambda _: None, store=store, clock=lambda: 2000.0, awake=lambda: awake["now"])
    await again.update({**wear, **worse})
    assert [alert["acknowledged"] for alert in again.status()] == [False, False]
    again.acks["smart:a"] = again.signature("smart:a", *worse["smart:a"])  # noted, though it could not be saved
    path.rmdir()
    aside.rename(path)
    awake["now"] = 5000.0
    await again.update({**wear, **worse})
    assert [alert["acknowledged"] for alert in again.status()] == [True, True]
    assert set(again.acks) == {"wear:p", "smart:a", "gone"}
    assert again.raised == [(1000.0, "fan_wear"), (1000.0, "smart_warning"), (1000.0, "safety")] + [
        (2000.0, "fan_wear"),
        (2000.0, "smart_warning"),
    ]
    assert json.loads(store.get_meta(RAISED_KEY) or "") == [[ts, kind] for ts, kind in again.raised]
    awake["now"] += NOTE_GRACE_S
    await again.update({**wear, **worse})
    assert set(again.acks) == set(store.notes()) == {"wear:p", "smart:a"}
    store.close()


async def test_notes_follow_the_drive_and_not_its_letter(tmp_path: Path) -> None:
    """After a boot sda can be sdb: the note of a by-id drive stays, one under a name that can move does not pass on."""
    settings = Settings()
    store = History(tmp_path / "history.db")
    disk = "smart:/dev/disk/by-id/ata-A"

    def smart(name: str, count: int = 5) -> tuple[str, dict[str, Any]]:
        return "smart_warning", {"drive": name, "warnings": ["crc_errors"], "counts": {"crc_errors": count}}

    first = Alerts(lambda: settings, lambda _: None, store=store)
    await first.update({disk: smart("ST4000 (sda)"), "smart:/dev/sda": smart("ST4000 (sda)")})
    assert first.ack(disk) and first.ack("smart:/dev/sda")
    # As 0.14.1 saved it, with the name of the drive.
    store.save_note(disk, json.dumps(smart("ST4000 (sda)")[1], sort_keys=True))
    for number, odd in enumerate(("[1", "[1]", "1", "{}")):  # a damaged note never stops the start
        store.save_note(f"smart:odd{number}", odd)

    again = Alerts(lambda: settings, lambda _: None, store=store)
    await again.update({disk: smart("ST4000 (sdb)"), "smart:/dev/sda": smart("WD80 (sda)")})
    assert {a["key"]: a["acknowledged"] for a in again.status()} == {disk: True, "smart:/dev/sda": False}
    await again.update({disk: smart("ST4000 (sdb)", count=6)})
    assert again.status()[0]["acknowledged"] is False  # a new error still shows
    store.close()


async def test_a_warning_that_becomes_a_failure_is_a_new_alert(tmp_path: Path) -> None:
    """A drive with a SMART warning that now fails is sent and shown, also over a note and with the same counts.

    Only the parameters of the alert changed before: nothing was sent, the
    page still called it a warning, and a note could hide it.
    """
    sent: list[tuple[str, bool]] = []

    async def sender(url: str, fmt: str, text: str, urgent: bool) -> None:
        sent.append((text, urgent))

    settings = Settings(notify_url="https://x.example/")
    store = History(tmp_path / "history.db")
    key = "smart:/dev/disk/by-id/ata-A"
    params = {"drive": "sda", "warnings": ["pending_sectors"], "counts": {"pending_sectors": 1}}
    alerts = Alerts(lambda: settings, lambda _: None, sender, store=store)
    await alerts.update({key: ("smart_warning", params)})
    assert alerts.ack(key)
    await alerts.update({key: ("smart_failing", params)})
    await alerts.flush()
    assert len(sent) == 2 and sent[1] == (render("en", "alert.smart_failing", params), True)
    assert [(a["kind"], a["acknowledged"]) for a in alerts.status()] == [("smart_failing", False)]
    assert [kind for _, kind in alerts.raised] == ["smart_warning", "smart_failing"]
    # The same when it happened while the web UI was off: the note was on the warning.
    again = Alerts(lambda: settings, lambda _: None, sender, store=store)
    await again.update({key: ("smart_failing", params)})
    assert again.status()[0]["acknowledged"] is False
    # A note on the failure holds, and survives a restart.
    assert again.ack(key)
    await again.update({key: ("smart_failing", params)})
    third = Alerts(lambda: settings, lambda _: None, sender, store=store)
    await third.update({key: ("smart_failing", params)})
    assert again.status()[0]["acknowledged"] and third.status()[0]["acknowledged"]
    for each in (alerts, again, third):
        await each.stop()
    store.close()


async def test_a_restart_does_not_send_what_was_taken_note_of(tmp_path: Path) -> None:
    """After a restart an alert taken note of is not sent again, unless it is urgent or got worse."""
    sent: list[str] = []

    async def sender(url: str, fmt: str, text: str, urgent: bool) -> None:
        sent.append(text.split(":")[0])

    settings = Settings(notify_url="https://x.example/")
    store = History(tmp_path / "history.db")

    def smart(drive: str, count: int = 1) -> tuple[str, dict[str, Any]]:
        return "smart_warning", {"drive": drive, "warnings": ["crc_errors"], "counts": {"crc_errors": count}}

    hot = ("drive_hot", {"drive": "hot", "temp": "51", "max": "50"})
    conditions = {"smart:a": smart("known"), "smart:b": smart("worse"), "smart:c": smart("new"), "hot:d": hot}
    first = Alerts(lambda: settings, lambda _: None, sender, store=store)
    await first.update(conditions)
    await first.flush()
    assert len(sent) == 4
    for key in ("smart:a", "smart:b", "hot:d"):
        assert first.ack(key)
    sent.clear()

    again = Alerts(lambda: settings, lambda _: None, sender, store=store)
    await again.update({**conditions, "smart:b": smart("worse", 2)})
    await again.flush()
    assert len(sent) == 3 and "known" not in sent
    assert [a["acknowledged"] for a in again.status()] == [True, False, False, True]
    for alerts in (first, again):
        await alerts.stop()
    store.close()


def test_render_writes_a_temperature_as_the_language_does() -> None:
    """The temperatures of a message have the comma of the languages that write it; a name keeps its points."""
    params = {"drive": "WD 4.0", "temp": "48.5", "max": "48"}
    assert render("en", "alert.drive_hot", params) == "WD 4.0 is at 48.5 °C, at or above the maximum of 48 °C. (HFC-304)"
    assert (
        render("it", "alert.drive_hot", params)
        == "WD 4.0 è a 48,5 °C: ha raggiunto o superato la temperatura massima di 48 °C. (HFC-304)"
    )
    assert "48.5 °C" in render("ja", "alert.drive_hot", params)


def test_render_smart_problems() -> None:
    """SMART warning codes become the sentences of the web UI."""
    text = render("it", "alert.smart_warning", {"drive": "sda", "warnings": ["crc_errors"]})
    assert text == "sda: Errori CRC dell'interfaccia: controlla il cavo. (HFC-427) (SMART)"


def local(hour: int, day: int = 2) -> float:
    """A timestamp at this local hour (of a fixed day)."""
    return time.mktime((2026, 3, day, hour, 0, 0, 0, 0, -1))


async def test_reminders_and_quiet_hours() -> None:
    """An alert still on is sent again; in the quiet hours only urgent starts go out, the rest after them."""
    sent: list[tuple[str, bool]] = []
    clock = {"now": local(12)}

    async def sender(url: str, fmt: str, text: str, urgent: bool) -> None:
        sent.append((text, urgent))

    settings = Settings(notify_url="https://x.example/", notify_repeat_h=2, notify_quiet="* 22-23,0-6 * * *")
    alerts = Alerts(lambda: settings, lambda _: None, sender, clock=lambda: clock["now"], uptime=lambda: clock["now"])
    hot = {"hot:sda": ("drive_hot", {"drive": "sda", "temp": "51", "max": "50"})}
    stalled = {"stalled:p": ("fan_stalled", {"fan": "Back", "percent": "60"})}
    await alerts.update({**hot, **stalled})
    clock["now"] += 3600
    await alerts.update({**hot, **stalled})
    await alerts.flush()
    assert len(sent) == 2  # no reminder before 2 h
    clock["now"] += 3600
    alerts.ack("stalled:p")  # taken note of: no reminder
    await alerts.update({**hot, **stalled})
    await alerts.flush()
    assert len(sent) == 3 and sent[-1][0].startswith("Still going on after 2 h: sda")
    # Quiet hours: the end of the stalled fan waits, a new hot drive goes out at once.
    clock["now"] = local(23)
    await alerts.update({**hot, "hot:sdb": ("drive_hot", {"drive": "sdb", "temp": "52", "max": "50"})})
    await alerts.flush()
    # The new hot drive and the reminder of the old one (both urgent) go out; the end of the stalled fan waits.
    assert any(text.startswith("sdb") for text, _ in sent[-2:]) and not any("Back to normal" in text for text, _ in sent)
    alerts.send_summary("Weekly summary")
    clock["now"] = local(8, day=3)
    await alerts.update({**hot})
    await alerts.flush()
    held = next(text for text, _ in sent if text.startswith("During"))
    assert held.startswith("During the quiet hours (2):") and "Back" in held and "Weekly summary" in held
    assert [kind for _, kind in alerts.raised] == ["drive_hot", "fan_stalled", "drive_hot"]
    await alerts.stop()


async def test_a_clock_that_is_set_reminds_of_nothing() -> None:
    """A host without a battery for its clock starts years behind: set right, it told every alert again, on for 55556 hours."""
    sent: list[str] = []
    clock = {"now": 1_600_000_000.0, "up": 40.0}

    async def sender(url: str, fmt: str, text: str, urgent: bool) -> None:
        sent.append(text)

    settings = Settings(notify_url="https://x.example/", notify_repeat_h=1)
    alerts = Alerts(lambda: settings, lambda _: None, sender, clock=lambda: clock["now"], uptime=lambda: clock["up"])
    hot = {"hot:sda": ("drive_hot", {"drive": "sda", "temp": "51", "max": "50"})}

    async def look(set_by: float, later: float) -> int:
        clock["now"] += set_by + later
        clock["up"] += later
        await alerts.update(hot)
        await alerts.flush()
        return len(sent)

    assert await look(0, 0) == 1 and await look(2e8, 30) == 1 and await look(-3600, 3500) == 1
    assert await look(0, 70) == 2 and sent[1].startswith("Still going on after 1 h: sda")
    assert await look(0, 3600) == 3 and sent[2].startswith("Still going on after 2 h: sda")
    await alerts.stop()


def test_the_clock_of_the_alerts_goes_on_while_the_host_sleeps() -> None:
    """time.monotonic stops then: a message that waited over a night would be sent as one of a minute before."""
    assert alerts_module.since_boot() >= time.monotonic() - 1
    assert Alerts(Settings, lambda _: None)._uptime is alerts_module.since_boot


async def test_a_reminder_that_is_not_urgent_waits_for_the_morning() -> None:
    """In the quiet hours only what is urgent is said again. What was held is no urgent message, and neither is a summary."""
    sent: list[tuple[str, bool]] = []
    clock = {"now": local(21)}

    async def sender(url: str, fmt: str, text: str, urgent: bool) -> None:
        sent.append((text, urgent))

    settings = Settings(notify_url="https://x.example/", notify_repeat_h=2, notify_quiet="* 22-23,0-6 * * *")
    alerts = Alerts(lambda: settings, lambda _: None, sender, clock=lambda: clock["now"], uptime=lambda: clock["now"])
    hot = {"hot:sda": ("drive_hot", {"drive": "sda", "temp": "51", "max": "50"})}
    slower = {"wear:p": ("fan_wear", {"fan": "Back", "percent": "20"})}

    async def look(hour: int, day: int, conditions: dict[str, Any]) -> list[tuple[str, bool]]:
        sent.clear()
        clock["now"] = local(hour, day=day)
        await alerts.update(conditions)
        await alerts.flush()
        return [(text.split(":")[0], urgent) for text, urgent in sent]

    assert len(await look(21, 2, {**hot, **slower})) == 2
    assert await look(23, 2, {**hot, **slower}) == [("Still going on after 2 h", True)] and "sda" in sent[0][0]
    assert await look(3, 3, slower) == []  # the hot drive is over: held
    morning = await look(8, 3, slower)
    assert sorted(morning) == [("During the quiet hours (1)", False), ("Still going on after 11 h", True)]
    sent.clear()
    alerts.send_summary("Weekly summary")
    await alerts.flush()
    assert sent == [("Weekly summary", False)]
    await alerts.stop()


async def test_a_long_message_goes_out_in_parts() -> None:
    """ntfy takes 4096 bytes: a night of alerts in Hindi is more, and a server that takes no files refused all of it."""
    sent: list[str] = []

    async def sender(url: str, fmt: str, text: str, urgent: bool) -> None:
        sent.append(text)

    clock = {"now": local(23)}
    settings = Settings(notify_url="https://x.example/", notify_language="hi", notify_quiet="* 22-23,0-6 * * *")
    alerts = Alerts(lambda: settings, lambda _: None, sender, clock=lambda: clock["now"], uptime=lambda: clock["now"])
    worn = {f"wear:{n}": ("fan_wear", {"fan": f"Fan {n}", "percent": "17"}) for n in range(20)}
    await alerts.update(worn)
    clock["now"] = local(8, day=3)
    await alerts.update(worn)
    await alerts.flush()
    assert len(sent) == 2 and all(len(text.encode()) <= alerts_module.MESSAGE_BYTES for text in sent)
    lines = "\n".join(sent).split("\n")
    assert len(lines) == 21 and all(f"Fan {n} " in lines[n + 1] for n in range(20))  # in order, none cut or lost
    await alerts.stop()


def test_the_parts_of_a_message(monkeypatch: pytest.MonkeyPatch) -> None:
    """Cut between two lines, or within one that is too long by itself, but never within a character."""
    monkeypatch.setattr(alerts_module, "MESSAGE_BYTES", 10)
    assert alerts_module.parts("short") == ["short"] and alerts_module.parts("") == [""]
    assert alerts_module.parts("12345\n6789\nabc") == ["12345\n6789", "abc"]
    assert alerts_module.parts("a\n" + "à" * 12 + "\nb") == ["a", "à" * 5, "à" * 5, "àà\nb"]


def test_quiet_hours_expression() -> None:
    """The quiet hours are the minutes the expression matches; empty means none."""
    from hddfancontrol_webui.alerts import in_quiet_hours

    settings = Settings(notify_quiet="* 13-14 * * mon-fri")  # 2 March 2026 is a Monday
    assert in_quiet_hours(settings, local(14)) and not in_quiet_hours(settings, local(15))
    assert not in_quiet_hours(settings, local(14, day=7))
    assert not in_quiet_hours(Settings(), local(3))


async def test_raised_alerts_are_kept_for_a_month_across_restarts(tmp_path: Path) -> None:
    """The starts of alerts count in a monthly summary, also after a restart."""
    from hddfancontrol_webui.history import History

    store = History(tmp_path / "history.db")
    clock = {"now": 1_000_000.0}
    alerts = Alerts(Settings, lambda _: None, store=store, clock=lambda: clock["now"])
    await alerts.update({"hot:sda": ("drive_hot", {"drive": "sda", "temp": "51", "max": "50"})})
    clock["now"] += 20 * 86400
    await alerts.update({})
    assert [kind for _, kind in alerts.raised] == ["drive_hot"]  # 20 days later: still counted
    again = Alerts(Settings, lambda _: None, store=store, clock=lambda: clock["now"])
    assert again.raised == alerts.raised
    clock["now"] += 13 * 86400
    await again.update({})
    assert again.raised == []
    assert Alerts(Settings, lambda _: None, store=store).raised == []
    # A start timed by a clock that was a year ahead would count in every summary until then.
    ahead = clock["now"] + 365 * 86400
    store.set_meta("alerts_raised", json.dumps([[clock["now"], "drive_hot"], [ahead, "drive_hot"]]))
    third = Alerts(Settings, lambda _: None, store=store, clock=lambda: clock["now"])
    await third.update({})
    assert third.raised == [(clock["now"], "drive_hot")]
    await third.stop()
    store.set_meta("alerts_raised", "not json")
    assert Alerts(Settings, lambda _: None, store=store).raised == []
    await alerts.stop()
    await again.stop()
    store.close()


async def test_quiet_hours_keep_a_few_lines_and_a_count() -> None:
    """A night of flapping alerts keeps HELD_LINES lines in memory and counts the rest; one message at the end."""
    from hddfancontrol_webui import alerts as alerts_module

    sent: list[str] = []

    async def sender(url: str, fmt: str, text: str, urgent: bool) -> None:
        sent.append(text)

    settings = Settings(notify_url="https://ntfy.sh/x", notify_quiet="* * * * *")
    alerts = Alerts(lambda: settings, lambda _: None, sender)
    for number in range(5000):
        alerts._notify(settings, "summary", f"line {number}", urgent=False)
    assert len(alerts._held) == alerts_module.HELD_LINES and alerts._held_count == 5000
    settings = Settings(notify_url="https://ntfy.sh/x")
    alerts._send_held(settings)
    await alerts.flush()
    assert len(sent) == 1 and "5000" in sent[0] and "line 0" in sent[0] and "line 4999" not in sent[0]
    assert sent[0].endswith("…") and alerts._held == [] and alerts._held_count == 0
    await alerts.stop()


async def test_an_alert_that_comes_and_goes_keeps_a_bounded_record(tmp_path: Path) -> None:
    """A flapping alert (a fan near the stall limit) must not grow the stored starts without end.

    The list is rewritten in meta at every new start: at one start a minute
    for a month it would reach tens of thousands of entries, more than a
    megabyte written every minute.
    """
    from hddfancontrol_webui.alerts import RAISED_MAX
    from hddfancontrol_webui.history import History

    store = History(tmp_path / "history.db")
    clock = {"now": 1_000_000.0}
    alerts = Alerts(Settings, lambda _: None, store=store, clock=lambda: clock["now"])
    stalled = {"stall:pwm1": ("fan_stalled", {"fan": "pwm1"})}
    for _ in range(3 * RAISED_MAX):
        clock["now"] += 30
        await alerts.update(stalled)
        clock["now"] += 30
        await alerts.update({})
    assert len(alerts.raised) == RAISED_MAX
    assert alerts.raised[-1][0] == clock["now"] - 30  # the newest are kept
    assert len(store.get_meta("alerts_raised") or "") < 64 * 1024
    await alerts.stop()
    store.close()
