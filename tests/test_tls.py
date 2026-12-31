"""Tests of HTTPS: the certificate and the port that answers both HTTPS and HTTP."""

from __future__ import annotations

import asyncio
import contextlib
import errno
import itertools
import random
import shutil
import socket
import ssl
import stat
from pathlib import Path
from typing import Any

import aiohttp
import pytest
from aiohttp import web

from hddfancontrol_webui import tls
from hddfancontrol_webui.tls import DualListener, TlsError, make_certificate, ssl_context

needs_openssl = pytest.mark.skipif(shutil.which("openssl") is None, reason="openssl is not installed")


@needs_openssl
def test_self_signed_certificate(tmp_path: Path) -> None:
    """Without TLS_CERT and TLS_KEY a certificate is made once in config/tls, its key readable by the owner only."""
    context = ssl_context(tmp_path)
    cert, key = tmp_path / "tls" / "cert.pem", tmp_path / "tls" / "key.pem"
    assert isinstance(context, ssl.SSLContext) and cert.exists()
    assert stat.S_IMODE(key.stat().st_mode) == 0o600
    made = cert.read_bytes()
    ssl_context(tmp_path)
    assert cert.read_bytes() == made  # kept
    key.unlink()
    ssl_context(tmp_path)
    assert key.exists() and cert.read_bytes() != made  # half a pair is of no use
    # The same pair given by name.
    assert isinstance(ssl_context(tmp_path / "other", str(cert), str(key)), ssl.SSLContext)


def test_certificate_problems(tmp_path: Path) -> None:
    """Half a pair, files that are not a certificate, or no openssl: TlsError."""
    with pytest.raises(TlsError, match="both"):
        ssl_context(tmp_path, cert="/x.pem")
    bad = tmp_path / "bad.pem"
    bad.write_text("nothing")
    with pytest.raises(TlsError, match="cannot load"):
        ssl_context(tmp_path, str(bad), str(bad))
    with pytest.raises(TlsError, match="not installed"):
        ssl_context(tmp_path, openssl="no-such-openssl-program")


def test_openssl_fails(tmp_path: Path) -> None:
    """An openssl that fails, or cannot run, is reported."""
    failing = tmp_path / "openssl"
    failing.write_text("#!/bin/sh\necho broken >&2\nexit 1\n")
    failing.chmod(0o755)
    with pytest.raises(TlsError, match="broken"):
        make_certificate(tmp_path / "c.pem", tmp_path / "k.pem", str(failing))
    failing.write_text("not a script")
    with pytest.raises(TlsError, match="cannot make"):
        make_certificate(tmp_path / "c.pem", tmp_path / "k.pem", str(failing))
    failing.write_text("#!/bin/sh\nexit 0\n")
    with pytest.raises(TlsError, match="openssl ended with 0"):  # and printed nothing
        make_certificate(tmp_path / "c.pem", tmp_path / "k.pem", str(failing))
    assert not (tmp_path / "c.pem").exists() and not (tmp_path / "k.pem").exists()


@needs_openssl
def test_a_pair_left_empty_is_made_again(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """openssl left two empty files on a full disk, without an error: HTTPS was off at every start from then on."""
    folder = tmp_path / "tls"
    folder.mkdir()
    for names in (["cert.pem", "key.pem"], ["cert.pem"], ["key.pem"]):
        for name in names:
            (folder / name).write_text("")
        assert isinstance(ssl_context(tmp_path), ssl.SSLContext), names
        (folder / "cert.pem").unlink()
    (folder / "key.pem").unlink()

    def full(path: Path, text: str) -> None:
        raise OSError(errno.ENOSPC, "No space left on device")

    with monkeypatch.context() as patch:
        patch.setattr(tls, "write_atomic", full)
        with pytest.raises(TlsError, match="cannot write the certificate: .*No space left"):
            ssl_context(tmp_path)
    assert list(folder.iterdir()) == []
    assert isinstance(ssl_context(tmp_path), ssl.SSLContext)  # there is room again
    # Two files that hold something may be the user's: they are never replaced.
    (folder / "key.pem").write_text("nothing")
    with pytest.raises(TlsError, match="delete both"):
        ssl_context(tmp_path)
    assert (folder / "key.pem").read_text() == "nothing"


@needs_openssl
async def test_one_port_for_https_and_http(tmp_path: Path) -> None:
    """The same port answers HTTPS and HTTP; silent, closed and broken connections are dropped."""

    async def handler(request: web.Request) -> web.Response:
        return web.Response(text=f"secure={request.secure}")

    server = web.Server(handler)
    listener = DualListener(server, "127.0.0.1", 0, ssl_context(tmp_path))
    with pytest.raises(RuntimeError):
        _ = listener.port
    await listener.start()
    port = listener.port
    # The client trusts the certificate just made (its names include 127.0.0.1): verification stays on.
    trusted = ssl.create_default_context(cafile=str(tmp_path / "tls" / "cert.pem"))
    async with aiohttp.ClientSession() as session:
        async with session.get(f"https://127.0.0.1:{port}/", ssl=trusted) as response:
            assert await response.text() == "secure=True"
        async with session.get(f"http://127.0.0.1:{port}/") as response:
            assert await response.text() == "secure=False"
    # A connection closed at once, and a TLS handshake that is garbage.
    _, writer = await asyncio.open_connection("127.0.0.1", port)
    writer.close()
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    writer.write(b"\x16\x03\x01garbage-not-a-client-hello" * 4)
    await writer.drain()
    assert await asyncio.wait_for(reader.read(), 5) is not None
    writer.close()
    # A connection that sends nothing is still waiting when the listener closes.
    _, silent = await asyncio.open_connection("127.0.0.1", port)
    await asyncio.sleep(0.05)
    await listener.close()
    silent.close()
    await server.shutdown()


async def test_silent_connection_times_out(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A connection that sends nothing is closed after SNIFF_TIMEOUT_S."""
    monkeypatch.setattr(tls, "SNIFF_TIMEOUT_S", 0.05)

    async def handler(request: web.Request) -> web.Response:
        return web.Response(text="ok")

    server = web.Server(handler)
    listener = DualListener(server, "127.0.0.1", 0, ssl.create_default_context(ssl.Purpose.CLIENT_AUTH))
    await listener.start()
    reader, writer = await asyncio.open_connection("127.0.0.1", listener.port)
    assert await asyncio.wait_for(reader.read(), 5) == b""
    writer.close()
    await listener.close()
    await server.shutdown()


async def test_refused_addresses_are_closed_before_anything_is_read() -> None:
    """An address admit() refuses is closed at once: no byte is read, no TLS handshake, the server never sees it."""
    seen: list[str] = []
    handled: list[str] = []

    async def handler(request: web.Request) -> web.Response:
        handled.append(request.path)
        return web.Response(text="ok")

    def admit(address: str) -> bool:
        seen.append(address)
        return False

    server = web.Server(handler)
    listener = DualListener(server, "127.0.0.1", 0, None, admit=admit)
    await listener.start()
    reader, writer = await asyncio.open_connection("127.0.0.1", listener.port)
    writer.write(b"GET / HTTP/1.1\r\nHost: x\r\n\r\n")
    with contextlib.suppress(ConnectionResetError):
        assert await asyncio.wait_for(reader.read(), 5) == b""
    writer.close()
    assert seen == ["127.0.0.1"] and handled == []
    await listener.close()
    await server.shutdown()


async def test_plain_http_without_tls() -> None:
    """Without a context the listener serves plain HTTP only, with the same limits."""

    async def handler(request: web.Request) -> web.Response:
        return web.Response(text=f"secure={request.secure}")

    server = web.Server(handler)
    listener = DualListener(server, "127.0.0.1", 0, None)
    await listener.start()
    async with aiohttp.ClientSession() as session:
        async with session.get(f"http://127.0.0.1:{listener.port}/") as response:
            assert await response.text() == "secure=False"
    await listener.close()
    await server.shutdown()


@pytest.mark.skipif(not socket.has_dualstack_ipv6(), reason="no IPv6 here")
async def test_every_address_is_ipv4_too() -> None:
    """With WEBUI_HOST=:: the port took IPv6 clients only: the browsers and the health check of the container found it closed."""
    seen: list[str] = []

    async def handler(request: web.Request) -> web.Response:
        return web.Response(text="ok")

    def admit(address: str) -> bool:
        seen.append(address)
        return True

    server = web.Server(handler)
    listener = DualListener(server, "::", 0, None, admit=admit)
    await listener.start()
    async with aiohttp.ClientSession() as session:
        async with session.get(f"http://127.0.0.1:{listener.port}/") as response:
            assert await response.text() == "ok"
    assert seen == ["::ffff:127.0.0.1"]
    await listener.close()
    await server.shutdown()


async def test_connections_are_limited_per_address_and_in_all(monkeypatch: pytest.MonkeyPatch) -> None:
    """Past MAX_CONNECTIONS_PER_ADDRESS (or MAX_CONNECTIONS) a new connection is closed at once; a closed one frees its place."""
    monkeypatch.setattr(tls, "MAX_CONNECTIONS_PER_ADDRESS", 2)

    async def handler(request: web.Request) -> web.Response:
        return web.Response(text="ok")

    server = web.Server(handler)
    listener = DualListener(server, "127.0.0.1", 0, None)
    await listener.start()
    port = listener.port
    held = [await asyncio.open_connection("127.0.0.1", port) for _ in range(2)]
    await asyncio.sleep(0.1)
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    with contextlib.suppress(ConnectionResetError):
        assert await asyncio.wait_for(reader.read(), 5) == b""
    writer.close()
    held[0][1].close()
    for _ in range(100):
        if listener.open_connections() < 2:
            break
        await asyncio.sleep(0.02)
    async with aiohttp.ClientSession() as session:
        async with session.get(f"http://127.0.0.1:{port}/") as response:
            assert await response.text() == "ok"
    monkeypatch.setattr(tls, "MAX_CONNECTIONS_PER_ADDRESS", 100)
    monkeypatch.setattr(tls, "MAX_CONNECTIONS", 1)  # the second held connection fills it
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    with contextlib.suppress(ConnectionResetError):
        assert await asyncio.wait_for(reader.read(), 5) == b""
    writer.close()
    held[1][1].close()
    for _ in range(100):
        if listener.open_connections() == 0:
            break
        await asyncio.sleep(0.02)
    assert listener.open_connections() == 0 and not listener._open  # nothing is kept of an address that left
    await listener.close()
    await server.shutdown()


async def test_it_goes_on_accepting_after_an_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """Out of file descriptors accept() fails: it is tried again, or nobody would reach the page until the next start."""
    loop, waits = asyncio.get_running_loop(), []
    sleep, accept = asyncio.sleep, loop.sock_accept

    async def failing(sock: Any) -> Any:
        if len(waits) < 2:
            raise OSError(errno.EMFILE, "Too many open files")
        return await accept(sock)

    async def quick(seconds: float) -> None:
        waits.append(seconds)
        await sleep(0)

    async def handler(request: web.Request) -> web.Response:
        return web.Response(text="ok")

    monkeypatch.setattr(loop, "sock_accept", failing)
    monkeypatch.setattr(tls.asyncio, "sleep", quick)
    server = web.Server(handler)
    listener = DualListener(server, "127.0.0.1", 0, None)
    await listener.start()
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=5)) as session:
        async with session.get(f"http://127.0.0.1:{listener.port}/") as response:
            assert await response.text() == "ok"
    assert waits == [1, 1]  # not at once, which would keep the processor busy
    await listener.close()
    await server.shutdown()


async def test_a_slow_reader_holds_the_answer_back() -> None:
    """An answer waits for whoever reads it: a CSV of the whole history must not pile up in the memory of the gateway."""
    pieces, sent = 400, []

    async def handler(request: web.Request) -> web.StreamResponse:
        response = web.StreamResponse()
        await response.prepare(request)
        for number in range(pieces):
            await response.write(bytes(65536))
            sent.append(number)
        return response

    server = web.Server(handler)
    listener = DualListener(server, "127.0.0.1", 0, None)
    await listener.start()
    reader, writer = await asyncio.open_connection("127.0.0.1", listener.port)
    writer.write(b"GET / HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n")
    for _ in range(100):  # until nothing more is sent
        before = len(sent)
        await asyncio.sleep(0.05)
        if len(sent) == before > 0:
            break
    assert 0 < len(sent) < pieces
    assert len(await asyncio.wait_for(reader.read(), 20)) > pieces * 65536 and len(sent) == pieces  # then it all comes
    writer.close()
    await listener.close()
    await server.shutdown()


@needs_openssl
async def test_silence_after_the_handshake_times_out(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Over TLS the first request must come in time too: a handshake alone does not hold a place."""
    monkeypatch.setattr(tls, "REQUEST_TIMEOUT_S", 0.2)

    async def handler(request: web.Request) -> web.Response:
        return web.Response(text="ok")

    server = web.Server(handler)
    listener = DualListener(server, "127.0.0.1", 0, ssl_context(tmp_path))
    await listener.start()
    trusted = ssl.create_default_context(cafile=str(tmp_path / "tls" / "cert.pem"))
    reader, writer = await asyncio.open_connection("127.0.0.1", listener.port, ssl=trusted)
    with contextlib.suppress(ConnectionResetError):
        assert await asyncio.wait_for(reader.read(), 5) == b""
    writer.close()
    await listener.close()
    await server.shutdown()


async def test_the_first_request_must_come_in_time(monkeypatch: pytest.MonkeyPatch) -> None:
    """A first request still incomplete after REQUEST_TIMEOUT_S is dropped; a slow answer to a complete one is not."""
    monkeypatch.setattr(tls, "REQUEST_TIMEOUT_S", 0.2)

    async def handler(request: web.Request) -> web.Response:
        body = await request.read()
        await asyncio.sleep(0.4)  # longer than the timeout: the request itself was complete
        return web.Response(text=f"got {len(body)}")

    server = web.Server(handler)
    listener = DualListener(server, "127.0.0.1", 0, None)
    await listener.start()
    port = listener.port
    # Headers that never end.
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    writer.write(b"GET / HTTP/1.1\r\nHost: x\r\n")
    with contextlib.suppress(ConnectionResetError):
        assert await asyncio.wait_for(reader.read(), 5) == b""
    writer.close()
    # A body shorter than its Content-Length.
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    writer.write(b"POST / HTTP/1.1\r\nHost: x\r\nContent-Length: 10\r\n\r\nabc")
    with contextlib.suppress(ConnectionResetError):
        assert await asyncio.wait_for(reader.read(), 5) == b""
    writer.close()
    # Complete, in two pieces: answered after the timeout all the same.
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    writer.write(b"POST / HTTP/1.1\r\nHost: x\r\nContent-Length: 3\r\nConnection: close\r\n\r\n")
    await asyncio.sleep(0.05)
    writer.write(b"abc")
    answer = await asyncio.wait_for(reader.read(), 5)
    assert answer.startswith(b"HTTP/1.1 200") and answer.endswith(b"got 3")
    writer.close()
    await listener.close()
    await server.shutdown()


async def test_every_request_must_come_in_time(monkeypatch: pytest.MonkeyPatch) -> None:
    """The deadline holds for each request of a connection, chunked bodies too; the wait between requests is not one."""
    monkeypatch.setattr(tls, "REQUEST_TIMEOUT_S", 0.3)

    async def handler(request: web.Request) -> web.Response:
        body = await request.read()
        return web.Response(text=f"got {len(body)}")

    server = web.Server(handler)
    listener = DualListener(server, "127.0.0.1", 0, None)
    await listener.start()
    port = listener.port

    async def answer(reader: asyncio.StreamReader) -> bytes:
        head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 5)
        length = int(next(line.split(b":")[1] for line in head.split(b"\r\n") if line.lower().startswith(b"content-length")))
        return await asyncio.wait_for(reader.readexactly(length), 5)

    async def dropped(reader: asyncio.StreamReader) -> bool:
        with contextlib.suppress(ConnectionResetError):
            return await asyncio.wait_for(reader.read(), 5) == b""
        return True

    # A chunked body, complete in pieces (with a trailer): answered.
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    writer.write(b"POST / HTTP/1.1\r\nHost: x\r\nTransfer-Encoding: chunked\r\n\r\n3\r\nabc\r\n")
    await asyncio.sleep(0.05)
    writer.write(b"2;ext=1\r\nde\r\n0\r\nX-Trailer: 1\r\n\r\n")
    assert await answer(reader) == b"got 5"
    # The connection then waits longer than the deadline between two requests: that is not one.
    await asyncio.sleep(0.5)
    writer.write(b"GET / HTTP/1.1\r\nHost: x\r\n\r\n")
    assert await answer(reader) == b"got 0"
    # A second request that never ends is dropped like a first one.
    writer.write(b"GET / HTTP/1.1\r\nHost: x\r\n")
    assert await dropped(reader)
    writer.close()
    # A chunked body that never ends: dropped.
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    writer.write(b"POST / HTTP/1.1\r\nHost: x\r\nTransfer-Encoding: chunked\r\n\r\n5\r\nab")
    assert await dropped(reader)
    writer.close()
    # Two requests sent at once (pipelined): both answered.
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    writer.write(b"POST / HTTP/1.1\r\nHost: x\r\nContent-Length: 2\r\n\r\nhiGET / HTTP/1.1\r\nHost: x\r\n\r\n")
    assert await answer(reader) == b"got 2" and await answer(reader) == b"got 0"
    writer.close()
    await listener.close()
    await server.shutdown()


def test_requests_are_told_apart_wherever_they_are_cut() -> None:
    """The time that a client has begins and ends with each request, however the network cuts them."""
    chance = random.Random(1)

    def request() -> bytes:
        body = chance.randbytes(chance.choice((0, 1, 3, 40)))
        kind = chance.choice(("no body", "its length", "chunks"))
        if kind == "no body":
            return b"GET / HTTP/1.1\r\nHost: x\r\n\r\n"
        if kind == "its length":
            return b"POST / HTTP/1.1\r\nContent-Length: %d\r\n\r\n" % len(body) + body
        chunks = b""
        while body:
            size = chance.randint(1, len(body))
            chunks += b"%x%b\r\n%b\r\n" % (size, chance.choice((b"", b";ext=1", b" ")), body[:size])
            body = body[size:]
        trailers = chance.choice((b"", b"A: b\r\n", b"A: b\r\nC: d\r\n"))
        return b"POST / HTTP/1.1\r\nTransfer-Encoding: chunked\r\n\r\n" + chunks + b"0\r\n" + trailers + b"\r\n"

    for _ in range(500):
        requests = [request() for _ in range(chance.randint(1, 4))]
        ends = set(itertools.accumulate(map(len, requests)))
        stream, watch, given, events = b"".join(requests), tls._RequestWatch(), 0, []
        while given < len(stream):
            size = chance.choice((1, 2, 3, 7, 50, 1000))
            events += watch.feed(stream[given : given + size])
            given = min(given + size, len(stream))
            assert watch.busy is (given not in ends) and not watch.off, (stream, given)
        assert events == [True, False] * len(requests)


async def test_nothing_is_left_of_a_listener_that_was_closed() -> None:
    """Neither the port, which the next start needs, nor a connection that has said nothing yet."""
    listener = DualListener(web.Server(lambda request: web.Response()), "127.0.0.1", 0, None)
    await listener.start()
    port = listener.port
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    for _ in range(500):
        if listener.open_connections():
            break
        await asyncio.sleep(0.01)
    assert listener.open_connections() == 1
    await listener.close()
    with contextlib.suppress(ConnectionResetError):
        assert await asyncio.wait_for(reader.read(), 5) == b""
    writer.close()
    assert listener.open_connections() == 0 and not listener._pending
    with pytest.raises(ConnectionRefusedError):
        await asyncio.open_connection("127.0.0.1", port)
    again = DualListener(web.Server(lambda request: web.Response()), "127.0.0.1", port, None)
    await again.start()
    await again.close()


def test_request_watch_framing() -> None:
    """Requests are told complete by their framing; one it cannot follow stops the watch (aiohttp refuses it)."""
    watch = tls._RequestWatch()
    assert watch.feed(b"GET / HTTP/1.1\r\nHost: x\r") == [True] and watch.busy
    assert watch.feed(b"\n\r\n") == [False] and not watch.busy
    # Byte by byte, a chunked body with a trailer.
    events: list[bool] = []
    for byte in b"POST / HTTP/1.1\r\nTransfer-Encoding: chunked\r\n\r\n4\r\nwiki\r\n0\r\nA: b\r\n\r\n":
        events += watch.feed(bytes([byte]))
    assert events == [True, False]
    bad = tls._RequestWatch()
    bad.feed(b"POST / HTTP/1.1\r\nTransfer-Encoding: chunked\r\n\r\nzz\r\n")
    assert bad.off
    long_head = tls._RequestWatch()
    long_head.feed(b"GET / HTTP/1.1\r\nX: " + b"a" * (tls.MAX_HEAD_BYTES + 1))
    assert long_head.off
    long_line = tls._RequestWatch()
    long_line.feed(b"POST / HTTP/1.1\r\nTransfer-Encoding: chunked\r\n\r\n" + b"1" * (tls.MAX_LINE_BYTES + 1))
    assert long_line.off
