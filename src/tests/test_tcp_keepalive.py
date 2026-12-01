"""Upstream connections enable TCP keepalive on every route (real local sockets)."""
from __future__ import annotations

import asyncio
from contextlib import closing
import socket

import httpx
import pytest

from src import network, tcp_keepalive
from src.proxy.connector import DirectConnector, SOCKS5Connector


async def _serve(handler):
    server = await asyncio.start_server(handler, "127.0.0.1", 0)
    return server, server.sockets[0].getsockname()[1]


async def _http_ok(reader, writer):
    await reader.readuntil(b"\r\n\r\n")
    writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")
    await writer.drain()


async def _socks5(reader, writer):
    """Minimal SOCKS5 CONNECT that answers the HTTP request itself."""
    head = await reader.readexactly(2)
    await reader.readexactly(head[1])
    writer.write(b"\x05\x00")
    request = await reader.readexactly(4)
    if request[3] == 1:
        await reader.readexactly(6)
    elif request[3] == 3:
        await reader.readexactly((await reader.readexactly(1))[0] + 2)
    writer.write(b"\x05\x00\x00\x01\x7f\x00\x00\x01\x00\x00")
    await _http_ok(reader, writer)


def _expected():
    return {(level, name): value for level, name, value in tcp_keepalive.socket_options()}


def _record(monkeypatch):
    seen = []
    original = tcp_keepalive.apply

    def apply(sock):
        original(sock)
        if sock is not None:
            seen.append({key: sock.getsockopt(*key) for key in _expected()})

    monkeypatch.setattr(tcp_keepalive, "apply", apply)
    return seen


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["network_direct", "network_socks5", "connector_direct", "connector_socks5"])
async def test_every_async_route_sets_keepalive_on_its_tcp_connection(monkeypatch, route):
    seen = _record(monkeypatch)
    origin, origin_port = await _serve(_http_ok)
    proxy, proxy_port = await _serve(_socks5)
    socks_url = f"socks5://127.0.0.1:{proxy_port}"
    monkeypatch.setattr(network, "_configured_proxy_chain_or_none", lambda **kw: None)
    monkeypatch.setattr(network, "active_socks5_url",
                        lambda: socks_url if route == "network_socks5" else None)
    if route.startswith("network"):
        client = network.async_client(timeout=5)
    elif route == "connector_direct":
        client = DirectConnector().create_httpx_client(timeout=5)
    else:
        client = SOCKS5Connector("s", socks_url).create_httpx_client(timeout=5)
    async with client, origin, proxy:
        response = await client.get(f"http://127.0.0.1:{origin_port}/")
    assert response.text == "ok"
    assert seen == [_expected()]
    assert _expected()[(socket.SOL_SOCKET, socket.SO_KEEPALIVE)] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["direct", "legacy_socks5", "chain_socks5", "http_proxy", "raw_direct", "raw_socks5"])
async def test_sync_routes_set_keepalive_on_the_physical_peer(monkeypatch, route):
    from src.tests.conftest import _ORIG_TO_THREAD

    monkeypatch.setattr(asyncio, "to_thread", _ORIG_TO_THREAD)
    seen = _record(monkeypatch)
    origin, origin_port = await _serve(_http_ok)
    proxy, proxy_port = await _serve(_socks5)
    socks_url = f"socks5://127.0.0.1:{proxy_port}"
    socks = SOCKS5Connector("s", socks_url)
    chain = [("s", socks)] if route == "chain_socks5" else None
    monkeypatch.setattr(network, "_configured_proxy_chain_or_none", lambda **kw: chain)
    monkeypatch.setattr(network, "active_socks5_url", lambda: socks_url if route == "legacy_socks5" else None)
    if route == "http_proxy":
        monkeypatch.setenv("http_proxy", f"http://127.0.0.1:{origin_port}")
        for name in ("no_proxy", "NO_PROXY"):
            monkeypatch.delenv(name, raising=False)

    def run():
        if route.startswith("raw_"):
            connector = socks if route == "raw_socks5" else DirectConnector()
            with closing(connector.open_sync_stream("127.0.0.1", origin_port, timeout=2)) as stream:
                stream.sendall(b"GET / HTTP/1.1\r\nHost: fixture\r\n\r\n")
                assert stream.recv(256).startswith(b"HTTP/1.1 200")
        else:
            url = "http://example.invalid/" if route == "http_proxy" else f"http://127.0.0.1:{origin_port}/"
            with network.sync_client(timeout=2, trust_env=route == "http_proxy") as client:
                assert client.get(url).text == "ok"

    async with origin, proxy:
        await asyncio.to_thread(run)
    assert seen == [_expected()]


def test_options_match_the_detection_budget():
    options = _expected()
    if hasattr(socket, "TCP_KEEPIDLE"):
        assert options[(socket.IPPROTO_TCP, socket.TCP_KEEPIDLE)] == 15
        assert options[(socket.IPPROTO_TCP, socket.TCP_KEEPINTVL)] == 5
        assert options[(socket.IPPROTO_TCP, socket.TCP_KEEPCNT)] == 3
    if hasattr(socket, "TCP_USER_TIMEOUT"):
        assert options[(socket.IPPROTO_TCP, socket.TCP_USER_TIMEOUT)] == 30_000


def test_unsupported_option_is_skipped():
    class Sock:
        def __init__(self):
            self.set = []

        def setsockopt(self, *option):
            if option[1] == getattr(socket, "TCP_USER_TIMEOUT", -1):
                raise OSError("unsupported")
            self.set.append(option)

    sock = Sock()
    tcp_keepalive.apply(sock)
    tcp_keepalive.apply(None)
    assert (socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1) in sock.set
