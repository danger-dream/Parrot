"""Real loopback regressions for explicit routes and credential-bound transports.

No live proxies/accounts: every HTTP, TLS, WS and Shadowsocks peer is local.
"""
from __future__ import annotations

import asyncio
import base64
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
import ipaddress
import os
import socket
import ssl
from types import SimpleNamespace

import httpx
import pytest
import websockets
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

from src import config, network
from src.proxy.connector import SS2022Connector
from src.tests import test_ss_aead as ss_fixture
from src.transports import fingerprint, go_tls, http_runtime, ws_runtime

AUTH = {"Authorization": "Bearer SYNTHETIC-TRANSPORT-TEST"}
CIPHER = "2022-blake3-aes-128-gcm"
PASSWORD = base64.b64encode(b"synthetic-key-16").decode()


@pytest.fixture(autouse=True)
def local_environment(monkeypatch):
    for key in list(os.environ):
        if key.lower().endswith("_proxy") or key in (
            "CURL_CA_BUNDLE", "REQUESTS_CA_BUNDLE", "SSL_CERT_FILE", "SSL_CERT_DIR",
        ):
            monkeypatch.delenv(key, raising=False)
    from src.tests.conftest import _ORIG_TO_THREAD
    monkeypatch.setattr(asyncio, "to_thread", _ORIG_TO_THREAD)


@pytest.fixture
def closed_port():
    # Reserve but don't listen: no race with another process taking this port.
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        yield sock.getsockname()[1]


@pytest.fixture
def local_tls(tmp_path):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "loopback-test")])
    cert = (
        x509.CertificateBuilder().subject_name(name).issuer_name(name)
        .public_key(key.public_key()).serial_number(x509.random_serial_number())
        .not_valid_before(datetime.now(timezone.utc) - timedelta(days=1))
        .not_valid_after(datetime.now(timezone.utc) + timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), True)
        .add_extension(x509.SubjectAlternativeName([
            x509.IPAddress(ipaddress.ip_address(ip)) for ip in ("127.0.0.1", "127.0.0.2")
        ]), False).sign(key, hashes.SHA256())
    )
    pem, private = tmp_path / "cert.pem", tmp_path / "key.pem"
    pem.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    private.write_bytes(key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ))
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(pem, private)
    ctx.set_alpn_protocols(["http/1.1"])
    return ctx, str(pem)


@asynccontextmanager
async def http_server(*, tls=None, response=None):
    response = response or b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok"
    seen = []
    tasks = set()

    async def serve(reader, writer):
        task = asyncio.current_task()
        tasks.add(task)
        try:
            seen.append(await reader.readuntil(b"\r\n\r\n"))
            writer.write(response)
            await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except (ConnectionError, ssl.SSLError):
                pass
            tasks.discard(task)

    server = await asyncio.start_server(serve, "127.0.0.1", 0, ssl=tls)
    try:
        yield f"{'https' if tls else 'http'}://127.0.0.1:{server.sockets[0].getsockname()[1]}", seen
    finally:
        server.close()
        await server.wait_closed()
        for task in list(tasks):
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("trust_env", [False, True])
@pytest.mark.parametrize("no_proxy", ["NO_PROXY", "no_proxy"])
async def test_go_tls_explicit_proxy_cannot_be_bypassed(
    local_tls, closed_port, monkeypatch, trust_env, no_proxy,
):
    from pathlib import Path

    ctx, pem = local_tls
    ca_pem = Path(pem).read_text(encoding="ascii")
    monkeypatch.setenv(no_proxy, "127.0.0.1")
    async with http_server(tls=ctx) as (url, seen):
        async with go_tls.create_client(
            timeout=httpx.Timeout(2),
            proxy=f"socks5://127.0.0.1:{closed_port}",
            trust_env=trust_env,
            ca_pem=ca_pem,
        ) as client:
            with pytest.raises(httpx.ConnectError):
                await client.get(url, headers=AUTH)
        assert seen == []


@pytest.mark.asyncio
@pytest.mark.parametrize("trust_env,bypass", [(False, False), (True, False), (True, True)])
async def test_go_tls_direct_and_opt_in_environment_are_distinct(local_tls, monkeypatch, trust_env, bypass):
    from pathlib import Path

    ctx, pem = local_tls
    ca_pem = Path(pem).read_text(encoding="ascii")
    proxy_seen: list[bytes] = []

    async def handle_connect(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        try:
            head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=2)
            proxy_seen.append(head)
            writer.write(b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
            await writer.drain()
        except Exception:
            pass
        finally:
            writer.close()

    proxy_server = await asyncio.start_server(handle_connect, "127.0.0.1", 0)
    proxy_port = proxy_server.sockets[0].getsockname()[1]
    try:
        async with http_server(tls=ctx) as (url, origin_seen):
            monkeypatch.setenv("https_proxy", f"http://127.0.0.1:{proxy_port}")
            if bypass:
                monkeypatch.setenv("NO_PROXY", "127.0.0.1")
            async with go_tls.create_client(
                timeout=httpx.Timeout(2), trust_env=trust_env, ca_pem=ca_pem,
            ) as client:
                if trust_env and not bypass:
                    with pytest.raises(httpx.HTTPError):
                        await client.get(url, headers=AUTH)
                else:
                    assert (await client.get(url, headers=AUTH)).status_code == 200
            if trust_env and not bypass:
                assert len(proxy_seen) == 1 and not origin_seen
                assert proxy_seen[0].startswith(b"CONNECT 127.0.0.1:")
            else:
                assert len(origin_seen) == 1 and not proxy_seen
    finally:
        proxy_server.close()
        await proxy_server.wait_closed()


async def connect_ws(entry, url):
    kwargs = dict(headers=AUTH, connector=None, proxy_bytes=None, open_timeout=2)
    if entry == "runtime":
        return await ws_runtime.connect_upstream_ws(url, **kwargs)
    from src import failover
    from src.openai import responses_ws
    connect = (responses_ws._connect_upstream_ws if entry == "responses"
               else failover._connect_oauth_responses_ws)
    return await connect(
        url, **kwargs, timing=ws_runtime.WsAttemptTiming(route_type="direct"),
        round_timeouts=ws_runtime.RoundTimeouts(2, 2, 2, 5),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("entry", ["runtime", "responses", "failover"])
async def test_ws_production_defaults_reject_cross_origin_redirect(local_tls, monkeypatch, entry):
    ctx, pem = local_tls
    monkeypatch.setenv("SSL_CERT_FILE", pem)
    seen = []

    async def target(ws):
        seen.append(ws.request.headers.get("Authorization"))
        await ws.send("local")

    async with websockets.serve(target, "127.0.0.2", 0, ssl=ctx) as server:
        target_url = f"wss://127.0.0.2:{server.sockets[0].getsockname()[1]}/next"
        # Normal trusted WSS must continue to work through each real entry.
        ws = await connect_ws(entry, target_url)
        try:
            assert await ws.recv() == "local"
        finally:
            await ws.close()
        response = (
            f"HTTP/1.1 302 Found\r\nLocation: {target_url}\r\n"
            "Content-Length: 0\r\nConnection: close\r\n\r\n"
        ).encode()
        async with http_server(tls=ctx, response=response) as (url, source_seen):
            with pytest.raises(websockets.InvalidStatus) as caught:
                ws = await connect_ws(entry, url.replace("https:", "wss:"))
                # Also close if a regression unexpectedly follows the redirect.
                await ws.close()
            assert caught.value.response.status_code == 302
            assert len(source_seen) == 1
        assert seen == [AUTH["Authorization"]]


@pytest.mark.asyncio
@pytest.mark.parametrize("raw", ["", "   ", "socks5://127.0.0.1:bad", "http://127.0.0.1:1234"])
@pytest.mark.parametrize("transport", ["http", "ws"])
async def test_enabled_invalid_legacy_never_reaches_direct(monkeypatch, raw, transport):
    cfg = {"network": {"socks5": {"enabled": True, "url": raw},
                       "routing": {"default": "direct", "directFallback": False}}}
    monkeypatch.setattr(config, "get", lambda: cfg)
    channel = SimpleNamespace(key="oauth:claude:test", account_key="claude:test", protocol="anthropic")
    async with http_server() as (url, seen):
        with pytest.raises(ValueError):
            if transport == "http":
                async with network.async_client() as client:
                    await client.get(url, headers=AUTH)
            else:
                routes = ws_runtime.resolve_ws_route_chain(channel, "model")
                # The vulnerable resolver returns direct; demonstrate real I/O
                # if validation is ever swallowed again, not just list equality.
                await ws_runtime.connect_upstream_ws(
                    url.replace("http:", "ws:"), headers=AUTH, connector=routes[0][1],
                    proxy_bytes=None, open_timeout=2,
                )
        assert not seen


@pytest.mark.asyncio
@pytest.mark.parametrize("legacy", [{}, {"enabled": False, "url": "bad"}])
async def test_unconfigured_or_disabled_legacy_retains_direct(monkeypatch, legacy):
    monkeypatch.setattr(config, "get", lambda: {"network": {"socks5": legacy}})
    channel = SimpleNamespace(key="oauth:claude:test", protocol="anthropic")
    assert ws_runtime.resolve_ws_route_chain(channel, "model") == [("direct", None)]
    async with http_server() as (url, seen):
        async with network.async_client() as client:
            assert (await client.get(url)).status_code == 200
        assert len(seen) == 1


@pytest.mark.asyncio
async def test_go_tls_ss_bridge_cannot_be_bypassed(local_tls, closed_port, monkeypatch):
    from pathlib import Path

    ctx, pem = local_tls
    ca_pem = Path(pem).read_text(encoding="ascii")
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    connector = SS2022Connector("local", "127.0.0.1", closed_port, CIPHER, PASSWORD)
    async with http_server(tls=ctx) as (url, seen):
        target = httpx.URL(url)
        lease = await connector.acquire_curl_proxy(target.host, target.port, timeout=1)
        async with go_tls.create_client(
            timeout=httpx.Timeout(2), proxy=lease.proxy_url,
            proxy_auth=lease.proxy_auth, trust_env=False, route_owner=lease,
            ca_pem=ca_pem,
        ) as client:
            with pytest.raises(httpx.HTTPError):
                await client.get(url, headers=AUTH)
            assert lease.connect_failed and not lease.tunnel_established
        assert lease.closed and not seen


@pytest.mark.asyncio
async def test_go_tls_real_ss_tls_uses_bridge_despite_no_proxy(local_tls, monkeypatch):
    from pathlib import Path

    ctx, pem = local_tls
    ca_pem = Path(pem).read_text(encoding="ascii")
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    server, port = await ss_fixture._start_ss_proxy(
        lambda r, w: ss_fixture._handle_ss2022_client(r, w, CIPHER, PASSWORD),
    )
    try:
        connector = SS2022Connector("local", "127.0.0.1", port, CIPHER, PASSWORD)
        async with http_server(tls=ctx) as (url, seen):
            target = httpx.URL(url)
            lease = await connector.acquire_curl_proxy(target.host, target.port, timeout=1)
            async with go_tls.create_client(
                timeout=httpx.Timeout(2), proxy=lease.proxy_url,
                proxy_auth=lease.proxy_auth, trust_env=False, route_owner=lease,
                ca_pem=ca_pem,
            ) as client:
                assert (await client.get(url, headers=AUTH)).status_code == 200
                assert lease.tunnel_established and not lease.connect_failed
            assert lease.closed and len(seen) == 1
            assert AUTH["Authorization"].encode() in seen[0]
            assert PASSWORD.encode() not in seen[0]
            assert b"proxy-authorization" not in seen[0].lower()
    finally:
        server.close()
        await server.wait_closed()


@pytest.mark.asyncio
async def test_current_cc_real_ss_tls_and_dead_proxy_stays_closed(local_tls, closed_port, monkeypatch):
    ctx, pem = local_tls
    server, port = await ss_fixture._start_ss_proxy(
        lambda r, w: ss_fixture._handle_ss2022_client(r, w, CIPHER, PASSWORD),
    )
    cfg = {"network": {
        "proxies": {"cc-ss": {"type": "ss2022", "server": "127.0.0.1", "port": port,
                              "cipher": CIPHER, "password": PASSWORD}},
        "routing": {"default": "direct", "directFallback": False, "providers": {"claude": "cc-ss"}},
    }}
    monkeypatch.setattr(config, "get", lambda: cfg)
    channel = SimpleNamespace(key="oauth:claude:test", account_key="claude:test",
                              provider="claude", protocol="anthropic", tls_fingerprint=None)
    try:
        async with http_server(tls=ctx) as (url, seen):
            connector = SS2022Connector("local", "127.0.0.1", port, CIPHER, PASSWORD)
            async with connector.create_httpx_client(timeout=2) as client:
                with pytest.raises(httpx.ConnectError):
                    await client.get(url)
            assert not seen
            monkeypatch.setenv("SSL_CERT_FILE", pem)

            async def opening():
                return await http_runtime.open_response_with_proxy_chain(
                    channel=channel, resolved_model="test-model",
                    upstream_req=SimpleNamespace(method="GET", url=url, headers=AUTH, body=b""),
                    connect_timeout=1, first_byte_timeout=1, idle_timeout=1, total_timeout=3,
                    response_mode="non_stream", request_id=None,
                )

            opened = await opening()
            assert opened.ok and opened.proxy_name == "cc-ss"
            try:
                await opened.response.aread()
            finally:
                await http_runtime.close_response_context(opened.ctx)
                await http_runtime.close_proxy_client(opened.proxy_client)
            assert len(seen) == 1 and AUTH["Authorization"].encode() in seen[0]
            assert PASSWORD.encode() not in seen[0]
            assert b"proxy-authorization" not in seen[0].lower()
            # New config object to exercise normal manager generation detection.
            cfg = {"network": {**cfg["network"], "proxies": {"cc-ss": {
                **cfg["network"]["proxies"]["cc-ss"], "port": closed_port,
            }}}}
            failed = await opening()
            assert not failed.ok and len(seen) == 1
            await http_runtime._drain_proxy_attempt_persistence()
    finally:
        server.close()
        await server.wait_closed()
