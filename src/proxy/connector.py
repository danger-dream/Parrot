"""Proxy connectors: abstract base + SOCKS5 / SS2022 / Direct implementations.

Each connector creates an httpx.AsyncClient that routes traffic through the
proxy.  SS2022 uses a custom httpcore network backend; SOCKS5 uses httpx's
built-in proxy support; Direct is just a plain client.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import logging
import socket
import ssl
import threading
import time
from dataclasses import dataclass
from typing import Any, Optional
from urllib.parse import urlparse

import httpcore
import httpx
import socksio

from .. import tcp_keepalive
from ..async_owned import await_owned
from .ss2022 import (
    SSError,
    create_ss_connection,
    is_supported_ss_cipher,
    parse_ss_url,
    ss_family_label,
)


# ── Errors ───────────────────────────────────────────────────────

class ProxyConnectError(Exception):
    """Proxy itself is unreachable or broken → should failover."""


class UpstreamConnectError(Exception):
    """Proxy is fine but the upstream target is unreachable → no failover."""


# ── Stats ────────────────────────────────────────────────────────

@dataclass
class ProxyStats:
    total_attempts: int = 0
    total_successes: int = 0
    total_failures: int = 0
    last_attempt_ts: float = 0.0
    last_success_ts: float = 0.0
    last_error: str = ""
    last_latency_ms: float = 0.0
    total_bytes_up: int = 0
    total_bytes_down: int = 0



class CountingAsyncByteStream(httpx.AsyncByteStream):
    """Wrap request body streams and count uploaded bytes."""

    def __init__(self, stream, on_bytes):
        self._stream = stream
        self._on_bytes = on_bytes

    async def __aiter__(self):
        async for chunk in self._stream:
            if chunk:
                self._on_bytes(len(chunk), 0)
            yield chunk

    async def aclose(self) -> None:
        close = getattr(self._stream, "aclose", None)
        if close:
            await close()


class CountingResponseStream(httpx.AsyncByteStream):
    """Wrap response body streams and count downloaded bytes."""

    def __init__(self, stream, on_bytes):
        self._stream = stream
        self._on_bytes = on_bytes

    async def __aiter__(self):
        async for chunk in self._stream:
            if chunk:
                self._on_bytes(0, len(chunk))
            yield chunk

    async def aclose(self) -> None:
        close = getattr(self._stream, "aclose", None)
        if close:
            await close()


class CountingAsyncTransport(httpx.AsyncBaseTransport):
    """Decorates an AsyncBaseTransport and records body bytes.

    Counts HTTP request/response body bytes (not TCP/IP/TLS overhead). This is
    the stable, protocol-neutral metric Parrot can expose without proxy-server
    cooperation.
    """

    def __init__(self, inner: httpx.AsyncBaseTransport, on_bytes):
        self._inner = inner
        self._on_bytes = on_bytes

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        request.stream = CountingAsyncByteStream(request.stream, self._on_bytes)
        resp = await self._inner.handle_async_request(request)
        if hasattr(resp, "_content"):
            self._on_bytes(0, len(resp._content))
        else:
            resp.stream = CountingResponseStream(resp.stream, self._on_bytes)
        return resp

    async def aclose(self) -> None:
        close = getattr(self._inner, "aclose", None)
        if close:
            await close()


# ── Base Connector ───────────────────────────────────────────────

class Connector:
    """Base class for all proxy connectors."""

    name: str
    type: str  # "socks5" | "ss2022" | "direct"
    stats: ProxyStats

    def __init__(self, name: str, type_: str):
        self.name = name
        self.type = type_
        self.stats = ProxyStats()

    def display(self) -> str:
        return f"{self.name} ({self.type})"

    def record_bytes(self, up: int = 0, down: int = 0) -> None:
        if up:
            self.stats.total_bytes_up += int(up)
        if down:
            self.stats.total_bytes_down += int(down)

    def _counting_callback(self, extra_cb=None):
        def _cb(up: int = 0, down: int = 0):
            self.record_bytes(up, down)
            if extra_cb:
                extra_cb(int(up or 0), int(down or 0))
        return _cb

    def config_dict(self) -> dict:
        raise NotImplementedError

    def create_httpx_client(self, *, timeout: httpx.Timeout | None = None,
                            limits: httpx.Limits | None = None,
                            http2: bool = False, timing=None, **kw) -> httpx.AsyncClient:
        raise NotImplementedError

    def create_sync_httpx_client(self, *, timeout: httpx.Timeout | None = None,
                                 limits: httpx.Limits | None = None,
                                 http2: bool = False, timing=None,
                                 **kw) -> httpx.Client:
        raise NotImplementedError

    def open_sync_stream(self, host: str, port: int, *, timeout: float):
        """Open a synchronous byte stream to an upstream target."""
        raise NotImplementedError

    async def test_connectivity(self, *, timeout: float = 8.0) -> dict:
        t0 = time.time()
        self.stats.total_attempts += 1
        self.stats.last_attempt_ts = t0
        try:
            to = httpx.Timeout(connect=timeout, read=timeout, write=timeout, pool=timeout)
            async with self.create_httpx_client(timeout=to) as client:
                resp = await client.get("http://ip.sb/",
                                        headers={"User-Agent": "curl/8.0"})
                ip = resp.text.strip()
                lat = round((time.time() - t0) * 1000)
                self.stats.total_successes += 1
                self.stats.last_success_ts = time.time()
                self.stats.last_latency_ms = lat
                return {"ok": True, "ip": ip, "latency_ms": lat, "error": ""}
        except Exception as e:
            lat = round((time.time() - t0) * 1000)
            self.stats.total_failures += 1
            from .. import safe_diagnostics
            diagnostic = safe_diagnostics.report(e, provider="proxy", operation="connectivity_test", stage="request")
            self.stats.last_error = safe_diagnostics.message(diagnostic)
            return {"ok": False, "ip": "", "latency_ms": lat, "error": self.stats.last_error,
                    "diagnostic_kind": diagnostic.kind}


class SyncRoutedStream:
    """Socket-like facade over an httpcore synchronous network stream."""

    def __init__(self, stream, *, timeout: float, close_owner=None):
        self._stream = stream
        self._timeout = timeout
        self._close_owner = close_owner
        self._closed = False

    def settimeout(self, timeout: float | None) -> None:
        self._timeout = timeout

    def recv(self, size: int) -> bytes:
        try:
            return self._stream.read(size, timeout=self._timeout)
        except httpcore.ReadTimeout as exc:
            raise TimeoutError(str(exc)) from exc

    def sendall(self, data: bytes) -> None:
        try:
            self._stream.write(data, timeout=self._timeout)
        except httpcore.WriteTimeout as exc:
            raise TimeoutError(str(exc)) from exc

    def start_tls(self, context: ssl.SSLContext, *, server_hostname: str):
        try:
            self._stream = self._stream.start_tls(
                context, server_hostname=server_hostname, timeout=self._timeout,
            )
        except httpcore.ConnectTimeout as exc:
            raise TimeoutError(str(exc)) from exc
        return self

    def selected_alpn_protocol(self) -> str | None:
        ssl_object = self._stream.get_extra_info("ssl_object")
        return ssl_object.selected_alpn_protocol() if ssl_object is not None else None

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self._stream.close()
        finally:
            if self._close_owner is not None:
                self._close_owner()


# ── Direct connector ─────────────────────────────────────────────

class DirectConnector(Connector):
    def __init__(self):
        super().__init__("direct", "direct")

    def display(self) -> str:
        return "direct (直连)"

    def config_dict(self) -> dict:
        return {"type": "direct"}

    def open_sync_stream(self, host: str, port: int, *, timeout: float):
        try:
            stream = httpcore.SyncBackend().connect_tcp(host, port, timeout=timeout)
        except httpcore.ConnectTimeout as exc:
            raise TimeoutError(str(exc)) from exc
        tcp_keepalive.apply(stream.get_extra_info("socket"))
        return SyncRoutedStream(stream, timeout=timeout)

    def create_httpx_client(self, *, byte_counter=None, timing=None, **kw) -> httpx.AsyncClient:
        kw.setdefault("timeout", httpx.Timeout(10))
        limits = kw.pop("limits", None)
        http2 = bool(kw.pop("http2", False))
        if limits is None:
            transport = httpx.AsyncHTTPTransport(http2=http2)
        else:
            transport = httpx.AsyncHTTPTransport(limits=limits, http2=http2)
        tcp_keepalive.install(transport)
        if byte_counter is not None:
            transport = CountingAsyncTransport(transport, self._counting_callback(byte_counter))
        return httpx.AsyncClient(transport=transport, trust_env=False, **kw)


# ── SOCKS5 connector ────────────────────────────────────────────

class SOCKS5Connector(Connector):
    def __init__(self, name: str, url: str):
        super().__init__(name, "socks5")
        self.url = url

    def display(self) -> str:
        return f"{self.name} (SOCKS5) {_mask_url(self.url)}"

    def config_dict(self) -> dict:
        return {"type": "socks5", "url": self.url}

    def open_sync_stream(self, host: str, port: int, *, timeout: float):
        parsed = urlparse(self.url)
        if not parsed.hostname or not parsed.port:
            raise ProxyConnectError("invalid SOCKS5 proxy URL")
        try:
            stream = httpcore.SyncBackend().connect_tcp(
                parsed.hostname, parsed.port, timeout=timeout,
            )
        except httpcore.ConnectTimeout as exc:
            raise TimeoutError(str(exc)) from exc
        tcp_keepalive.apply(stream.get_extra_info("socket"))
        routed = SyncRoutedStream(stream, timeout=timeout)
        proto = socksio.SOCKS5Connection()
        methods = [socksio.SOCKS5AuthMethod.NO_AUTH_REQUIRED]
        if parsed.username is not None:
            methods.append(socksio.SOCKS5AuthMethod.USERNAME_PASSWORD)
        def read_exact(size: int) -> bytes:
            chunks = bytearray()
            while len(chunks) < size:
                chunk = routed.recv(size - len(chunks))
                if not chunk:
                    raise ProxyConnectError("SOCKS5 proxy closed during handshake")
                chunks.extend(chunk)
            return bytes(chunks)

        try:
            proto.send(socksio.SOCKS5AuthMethodsRequest(methods))
            routed.sendall(proto.data_to_send())
            method_reply = read_exact(2)
            if method_reply[0] != 5:
                raise ProxyConnectError(
                    f"invalid SOCKS5 method reply version: {method_reply[0]}"
                )
            reply = proto.receive_data(method_reply)
            if reply.method == socksio.SOCKS5AuthMethod.USERNAME_PASSWORD:
                from urllib.parse import unquote
                proto.send(socksio.SOCKS5UsernamePasswordRequest(
                    unquote(parsed.username or "").encode(),
                    unquote(parsed.password or "").encode(),
                ))
                routed.sendall(proto.data_to_send())
                auth = proto.receive_data(read_exact(2))
                if not auth.success:
                    raise ProxyConnectError("SOCKS5 authentication failed")
            elif reply.method != socksio.SOCKS5AuthMethod.NO_AUTH_REQUIRED:
                raise ProxyConnectError("SOCKS5 proxy rejected authentication methods")
            proto.send(socksio.SOCKS5CommandRequest(
                socksio.SOCKS5Command.CONNECT,
                socksio.SOCKS5AType.DOMAIN_NAME,
                host.encode("idna"),
                port,
            ))
            routed.sendall(proto.data_to_send())
            head = read_exact(4)
            if head[0] != 5:
                raise ProxyConnectError(
                    f"invalid SOCKS5 CONNECT reply version: {head[0]}"
                )
            if head[2] != 0:
                raise ProxyConnectError(
                    f"invalid SOCKS5 CONNECT reserved byte: {head[2]}"
                )
            atype = head[3]
            if atype == 1:
                tail = read_exact(4 + 2)
            elif atype == 4:
                tail = read_exact(16 + 2)
            elif atype == 3:
                length = read_exact(1)
                tail = length + read_exact(length[0] + 2)
            else:
                raise ProxyConnectError(f"invalid SOCKS5 reply address type: {atype}")
            connected = proto.receive_data(head + tail)
            if connected.reply_code != socksio.SOCKS5ReplyCode.SUCCEEDED:
                raise ProxyConnectError(f"SOCKS5 CONNECT failed: {connected.reply_code.name}")
            return routed
        except BaseException:
            routed.close()
            raise

    def create_httpx_client(self, *, byte_counter=None, timing=None, **kw) -> httpx.AsyncClient:
        kw.setdefault("timeout", httpx.Timeout(10))
        limits = kw.pop("limits", None)
        http2 = bool(kw.pop("http2", False))
        proxy = httpx.Proxy(self.url)
        if limits is None:
            transport = httpx.AsyncHTTPTransport(proxy=proxy, http2=http2)
        else:
            transport = httpx.AsyncHTTPTransport(proxy=proxy, limits=limits, http2=http2)
        tcp_keepalive.install(transport)
        if byte_counter is not None:
            transport = CountingAsyncTransport(transport, self._counting_callback(byte_counter))
        return httpx.AsyncClient(transport=transport, trust_env=False, **kw)


# ── SS2022 connector (httpcore network backend) ──────────────────

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class SS2022BridgeTerminal:
    """First terminal condition observed by an SS2022 duplex bridge."""

    direction: str
    cause: BaseException | None = None
    graceful: bool = False


class SS2022DuplexBridge:
    """Single owner for one SS2022 tunnel bridged through a socketpair.

    The application socket is owned by the bridge only until ``handoff_socket``.
    After handoff, asyncio / websockets owns that socket and this bridge never
    closes it directly.  The bridge continues to own the internal peer, both
    pump tasks, and the raw ``SS2022Connection``.
    """

    def __init__(self, conn: Any, *, byte_counter: Any = None):
        self._conn = conn
        self._byte_counter = byte_counter
        self._loop = asyncio.get_running_loop()
        self._application_socket, self._internal_socket = socket.socketpair()
        self._application_socket.setblocking(False)
        self._internal_socket.setblocking(False)
        self._handed_off = False
        self._terminal: SS2022BridgeTerminal | None = None
        self._close_error: BaseException | None = None
        self._close_task: asyncio.Task[None] | None = None
        self._closed_event = asyncio.Event()
        self._pump_tasks: tuple[asyncio.Task[None], asyncio.Task[None]] = (
            asyncio.create_task(
                self._pump_application_to_ss(),
                name="ss2022-bridge-application-to-ss",
            ),
            asyncio.create_task(
                self._pump_ss_to_application(),
                name="ss2022-bridge-ss-to-application",
            ),
        )

    @classmethod
    async def create(
        cls,
        conn: Any,
        *,
        byte_counter: Any = None,
    ) -> "SS2022DuplexBridge":
        try:
            return cls(conn, byte_counter=byte_counter)
        except BaseException:
            try:
                await conn.close()
            except Exception as close_exc:
                logger.debug(
                    "SS2022 connection close after bridge setup failure failed (%s)",
                    type(close_exc).__name__,
                )
            raise

    @property
    def terminal(self) -> SS2022BridgeTerminal | None:
        return self._terminal

    @property
    def read_termination(self):
        """Expose bounded read-end metadata without changing pump/close policy."""
        return getattr(self._conn, "read_termination", None)

    @property
    def close_error(self) -> BaseException | None:
        return self._close_error

    @property
    def closed(self) -> bool:
        return self._closed_event.is_set()

    @property
    def handed_off(self) -> bool:
        return self._handed_off

    @property
    def pump_tasks(self) -> tuple[asyncio.Task[None], asyncio.Task[None]]:
        return self._pump_tasks

    def handoff_socket(self) -> socket.socket:
        """Transfer the application socket to an asyncio transport exactly once."""
        if self._handed_off:
            raise RuntimeError("SS2022 bridge application socket already handed off")
        if self._close_task is not None:
            raise RuntimeError("SS2022 bridge is closing")
        self._handed_off = True
        return self._application_socket

    def _count(self, *, up: int = 0, down: int = 0) -> None:
        if self._byte_counter is not None:
            self._byte_counter.count(up=up, down=down)

    async def _pump_application_to_ss(self) -> None:
        try:
            while True:
                data = await self._loop.sock_recv(self._internal_socket, 65536)
                if not data:
                    await self._terminate_from_pump(
                        direction="application_to_ss_eof",
                        cause=None,
                        graceful=True,
                    )
                    return
                self._count(up=len(data))
                await self._conn.write(data)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            await self._terminate_from_pump(
                direction="application_to_ss_error",
                cause=exc,
                graceful=False,
            )

    async def _pump_ss_to_application(self) -> None:
        try:
            while True:
                data = await self._conn.read(65536)
                if not data:
                    await self._terminate_from_pump(
                        direction="ss_to_application_eof",
                        cause=None,
                        graceful=True,
                    )
                    return
                self._count(down=len(data))
                await self._loop.sock_sendall(self._internal_socket, data)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            await self._terminate_from_pump(
                direction="ss_to_application_error",
                cause=exc,
                graceful=False,
            )

    async def _terminate_from_pump(
        self,
        *,
        direction: str,
        cause: BaseException | None,
        graceful: bool,
    ) -> None:
        terminal = SS2022BridgeTerminal(
            direction=direction,
            cause=cause,
            graceful=graceful,
        )
        # A separate close supervisor owns cancellation/await of both pumps.
        # The terminating pump returns instead of awaiting a task that waits for
        # it, which avoids self-wait deadlocks while still making close complete.
        self._ensure_close_task(terminal=terminal)

    def _ensure_close_task(
        self,
        *,
        terminal: SS2022BridgeTerminal,
    ) -> asyncio.Task[None]:
        if self._terminal is None:
            self._terminal = terminal
        if self._close_task is None:
            self._close_task = asyncio.create_task(
                self._close_impl(graceful=self._terminal.graceful),
                name="ss2022-bridge-close",
            )
        return self._close_task

    async def _await_close_task(self, task: asyncio.Task[None]) -> None:
        await await_owned(task)

    @staticmethod
    def _shutdown(sock: socket.socket, how: int) -> None:
        try:
            sock.shutdown(how)
        except OSError:
            # Already shut down or closed is the expected idempotent-close case.
            return

    async def _close_impl(self, *, graceful: bool) -> None:
        try:
            # SHUT_WR is the correct graceful EOF direction: the application
            # reads EOF from its socket. Real transport failures abort both ways.
            self._shutdown(
                self._internal_socket,
                socket.SHUT_WR if graceful else socket.SHUT_RDWR,
            )

            siblings = [task for task in self._pump_tasks if not task.done()]
            for task in siblings:
                task.cancel()
            if siblings:
                await asyncio.gather(*siblings, return_exceptions=True)

            try:
                self._internal_socket.close()
            except OSError:
                pass

            # Before handoff, nobody else can close the application socket. Once
            # handed off, closing it here would race the selector transport.
            if not self._handed_off:
                self._shutdown(self._application_socket, socket.SHUT_RDWR)
                try:
                    self._application_socket.close()
                except OSError:
                    pass

            try:
                await self._conn.close()
            except Exception as exc:
                self._close_error = exc
                logger.debug(
                    "SS2022 bridge raw close failed (%s)",
                    type(exc).__name__,
                )
        finally:
            self._closed_event.set()

    async def aclose(
        self,
        *,
        cause: BaseException | None = None,
        direction: str = "owner_close",
    ) -> None:
        task = self._ensure_close_task(
            terminal=SS2022BridgeTerminal(
                direction=direction,
                cause=cause,
                graceful=cause is None,
            ),
        )
        await self._await_close_task(task)

    async def wait_closed(self) -> None:
        await self._closed_event.wait()


class _SS2022Stream(httpcore.AsyncNetworkStream):
    """Wraps an SS2022Connection as an httpcore AsyncNetworkStream.

    httpcore / httpx use this for HTTP/1.1 protocol handling + optional TLS
    upgrade (start_tls), so we don't need to implement HTTP parsing ourselves.
    """

    def __init__(self, conn: Any):
        self._conn = conn
        self._closed = False

    async def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
        if self._closed:
            return b""
        try:
            data = await asyncio.wait_for(
                self._conn.read(max_bytes), timeout=timeout)
            return data
        except asyncio.TimeoutError:
            raise httpcore.ReadTimeout("SS2022 read timeout")
        except (asyncio.IncompleteReadError, ConnectionError, OSError):
            return b""

    async def write(self, buffer: bytes, timeout: float | None = None) -> None:
        if self._closed:
            raise httpcore.WriteError("connection closed")
        try:
            await asyncio.wait_for(
                self._conn.write(buffer), timeout=timeout)
        except asyncio.TimeoutError:
            raise httpcore.WriteTimeout("SS2022 write timeout")

    async def aclose(self) -> None:
        if self._closed:
            return
        self._closed = True
        await self._conn.close()

    async def start_tls(self, ssl_context: ssl.SSLContext,
                        server_hostname: str | None = None,
                        timeout: float | None = None) -> httpcore.AsyncNetworkStream:
        """Upgrade to TLS while transferring tunnel ownership to one bridge."""
        if self._closed:
            raise httpcore.ConnectError("SS2022 stream is closed")

        bridge = await SS2022DuplexBridge.create(self._conn)
        self._closed = True
        application_socket = bridge.handoff_socket()
        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection(
                    sock=application_socket,
                    ssl=ssl_context,
                    server_hostname=server_hostname,
                ),
                timeout=timeout,
            )
        except BaseException as exc:
            # Ownership transferred when open_connection received sock=. It must
            # unregister/close that socket; the bridge only closes its own peer.
            await bridge.aclose(cause=exc, direction="tls_handshake_error")
            if isinstance(exc, asyncio.CancelledError):
                raise
            if isinstance(exc, asyncio.TimeoutError):
                raise httpcore.ConnectTimeout("SS2022 TLS handshake timeout") from exc
            if isinstance(exc, (ssl.SSLError, ConnectionError, OSError)):
                raise httpcore.ConnectError(
                    f"SS2022 TLS handshake failed: {exc}"
                ) from exc
            raise
        return _TLSOverSS2022Stream(reader, writer, bridge)

    def get_extra_info(self, info: str) -> object:
        return None


class _TLSOverSS2022Stream(httpcore.AsyncNetworkStream):
    """TLS connection whose socket transport and SS bridge close in order."""

    def __init__(self, reader, writer, bridge: SS2022DuplexBridge):
        self._reader = reader
        self._writer = writer
        self._bridge = bridge
        self._close_task: asyncio.Task[None] | None = None

    async def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
        try:
            return await asyncio.wait_for(
                self._reader.read(max_bytes), timeout=timeout)
        except asyncio.TimeoutError:
            raise httpcore.ReadTimeout("TLS read timeout")

    async def write(self, buffer: bytes, timeout: float | None = None) -> None:
        self._writer.write(buffer)
        try:
            await asyncio.wait_for(self._writer.drain(), timeout=timeout)
        except asyncio.TimeoutError:
            raise httpcore.WriteTimeout("TLS write timeout")

    @staticmethod
    def _abort_writer(writer) -> BaseException | None:
        transport = getattr(writer, "transport", None)
        abort = getattr(transport, "abort", None)
        if abort is None:
            return None
        try:
            abort()
        except Exception as exc:
            return exc
        return None

    async def _close_impl(self) -> None:
        close_error: BaseException | None = None
        try:
            self._writer.close()
            await self._writer.wait_closed()
        except Exception as exc:
            close_error = exc
            abort_error = self._abort_writer(self._writer)
            logger.debug(
                "TLS-over-SS2022 writer close failed (%s); abort=%s",
                type(exc).__name__,
                type(abort_error).__name__ if abort_error is not None else "ok",
            )
        finally:
            await self._bridge.aclose(
                cause=close_error,
                direction=(
                    "tls_stream_close_error" if close_error is not None
                    else "tls_stream_close"
                ),
            )

    async def aclose(self) -> None:
        if self._close_task is None:
            self._close_task = asyncio.create_task(
                self._close_impl(),
                name="tls-over-ss2022-close",
            )
        await await_owned(self._close_task)

    async def start_tls(self, *args, **kwargs):
        raise NotImplementedError("already TLS")

    def get_extra_info(self, info: str) -> object:
        if info == "ssl_object":
            return self._writer.get_extra_info("ssl_object")
        return None


class _SS2022Backend(httpcore.AsyncNetworkBackend):
    """httpcore network backend that establishes SS2022 tunnels."""

    def __init__(self, cipher: str, password: str, server: str, port: int,
                 timing=None):
        self._cipher = cipher
        self._password = password
        self._server = server
        self._port = port
        self._timing = timing

    async def connect_tcp(self, host: str, port: int,
                          timeout: float | None = None,
                          local_address: str | None = None,
                          socket_options=None) -> httpcore.AsyncNetworkStream:
        conn = create_ss_connection(
            self._cipher, self._password, self._server, self._port,
            timing=self._timing,
        )
        try:
            await conn.connect(host, port, timeout=timeout or 8.0)
        except TimeoutError as exc:
            raise httpcore.ConnectTimeout(
                f"SS {self._server}:{self._port}: {exc}"
            ) from exc
        except (ConnectionError, OSError, SSError) as exc:
            raise httpcore.ConnectError(
                f"SS {self._server}:{self._port}: {exc}"
            ) from exc
        return _SS2022Stream(conn)

    async def connect_unix_socket(self, path, timeout=None, socket_options=None):
        raise httpcore.UnsupportedProtocol("unix sockets not supported via SS2022")

    async def sleep(self, seconds: float) -> None:
        await asyncio.sleep(seconds)


class _SS2022LoopWorker:
    """Own one event loop used by a synchronous SS2022 HTTP transport."""

    def __init__(self):
        self._loop = asyncio.new_event_loop()
        self._started = threading.Event()
        self._closed = False
        self._lock = threading.Lock()
        self._thread = threading.Thread(
            target=self._run,
            name="ss2022-sync-worker",
            daemon=True,
        )
        self._thread.start()
        self._started.wait()

    def _run(self) -> None:
        asyncio.set_event_loop(self._loop)
        self._started.set()
        try:
            self._loop.run_forever()
        finally:
            pending = asyncio.all_tasks(self._loop)
            for task in pending:
                task.cancel()
            if pending:
                self._loop.run_until_complete(
                    asyncio.gather(*pending, return_exceptions=True)
                )
            self._loop.run_until_complete(self._loop.shutdown_asyncgens())
            self._loop.close()

    def submit(self, awaitable):
        with self._lock:
            if self._closed:
                if asyncio.iscoroutine(awaitable):
                    awaitable.close()
                raise RuntimeError("SS2022 sync worker is closed")
            future = asyncio.run_coroutine_threadsafe(awaitable, self._loop)
        try:
            return future.result()
        except concurrent.futures.CancelledError as exc:
            raise RuntimeError("SS2022 sync operation was cancelled") from exc
        except BaseException:
            # If the synchronous caller is cancelled/interrupted, propagate that
            # cancellation onto the worker loop instead of orphaning the task.
            future.cancel()
            raise

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._loop.call_soon_threadsafe(self._loop.stop)
        if threading.current_thread() is not self._thread:
            self._thread.join()


class _SyncSS2022Stream(httpcore.NetworkStream):
    """Run an async SS2022 network stream on its transport's loop worker."""

    def __init__(self, worker: _SS2022LoopWorker, stream: httpcore.AsyncNetworkStream):
        self._worker = worker
        self._stream = stream
        self._closed = False
        self._lock = threading.Lock()

    def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
        if self._closed:
            return b""
        return self._worker.submit(self._stream.read(max_bytes, timeout=timeout))

    def write(self, buffer: bytes, timeout: float | None = None) -> None:
        if self._closed:
            raise httpcore.WriteError("connection closed")
        self._worker.submit(self._stream.write(buffer, timeout=timeout))

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
        self._worker.submit(self._stream.aclose())

    def start_tls(self, ssl_context: ssl.SSLContext,
                  server_hostname: str | None = None,
                  timeout: float | None = None) -> httpcore.NetworkStream:
        with self._lock:
            if self._closed:
                raise httpcore.ConnectError("SS2022 stream is closed")
            stream = self._worker.submit(self._stream.start_tls(
                ssl_context,
                server_hostname=server_hostname,
                timeout=timeout,
            ))
            # The async plain stream transfers connection ownership to the TLS
            # stream. Mark this facade closed without closing the new owner.
            self._closed = True
        return _SyncSS2022Stream(self._worker, stream)

    def get_extra_info(self, info: str) -> object:
        async def get_info():
            return self._stream.get_extra_info(info)

        return self._worker.submit(get_info())


class _SyncSS2022Backend(httpcore.NetworkBackend):
    """Synchronous httpcore backend backed by the existing async SS protocol."""

    def __init__(self, worker: _SS2022LoopWorker, async_backend: _SS2022Backend):
        self._worker = worker
        self._async_backend = async_backend

    def connect_tcp(self, host: str, port: int,
                    timeout: float | None = None,
                    local_address: str | None = None,
                    socket_options=None) -> httpcore.NetworkStream:
        stream = self._worker.submit(self._async_backend.connect_tcp(
            host,
            port,
            timeout=timeout,
            local_address=local_address,
            socket_options=socket_options,
        ))
        return _SyncSS2022Stream(self._worker, stream)

    def connect_unix_socket(self, path, timeout=None, socket_options=None):
        return self._worker.submit(self._async_backend.connect_unix_socket(
            path, timeout=timeout, socket_options=socket_options,
        ))

    def sleep(self, seconds: float) -> None:
        self._worker.submit(self._async_backend.sleep(seconds))


class _SyncSS2022Transport(httpx.BaseTransport):
    """Close the HTTP pool before stopping its dedicated event-loop worker."""

    def __init__(self, transport: httpx.HTTPTransport, worker: _SS2022LoopWorker):
        self._transport = transport
        self._worker = worker
        self._closed = False
        self._lock = threading.Lock()

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        return self._transport.handle_request(request)

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
        try:
            self._transport.close()
        finally:
            self._worker.close()


class SS2022Connector(Connector):
    def __init__(self, name: str, server: str, port: int,
                 cipher: str, password: str):
        if not is_supported_ss_cipher(cipher):
            raise ValueError(f"unsupported cipher: {cipher}")
        super().__init__(name, "ss2022")
        self.server = server
        self.port = port
        self.cipher = cipher
        self.password = password

    def display(self) -> str:
        return f"{self.name} ({ss_family_label(self.cipher)}) {self.server}:{self.port}"

    def config_dict(self) -> dict:
        return {
            "type": "ss2022",
            "server": self.server,
            "port": self.port,
            "cipher": self.cipher,
            "password": self.password,
        }

    async def acquire_curl_proxy(
        self,
        host: str,
        port: int,
        *,
        timeout: float,
        timing=None,
    ):
        """Return one target-locked loopback CONNECT lease for a curl attempt."""
        from .ss2022_curl_bridge import SS2022CurlProxyLease

        return await SS2022CurlProxyLease.create(
            cipher=self.cipher,
            password=self.password,
            ss_server=self.server,
            ss_port=self.port,
            target_host=host,
            target_port=port,
            connect_timeout=timeout,
            timing=timing,
        )

    def create_httpx_client(self, *, byte_counter=None, timing=None, **kw) -> httpx.AsyncClient:
        kw.setdefault("timeout", httpx.Timeout(10))
        limits = kw.pop("limits", None)
        http2 = bool(kw.pop("http2", False))
        backend = _SS2022Backend(
            self.cipher, self.password, self.server, self.port, timing=timing,
        )
        # Inject our network backend into httpx's transport pool.
        if limits is None:
            base_transport = httpx.AsyncHTTPTransport(http2=http2)
        else:
            base_transport = httpx.AsyncHTTPTransport(limits=limits, http2=http2)
        old_pool = base_transport._pool
        base_transport._pool = httpcore.AsyncConnectionPool(
            ssl_context=old_pool._ssl_context,
            network_backend=backend,
            max_connections=old_pool._max_connections,
            max_keepalive_connections=old_pool._max_keepalive_connections,
            keepalive_expiry=old_pool._keepalive_expiry,
            http1=old_pool._http1,
            http2=http2,
            retries=old_pool._retries,
            local_address=old_pool._local_address,
            socket_options=old_pool._socket_options,
        )
        transport = base_transport
        if byte_counter is not None:
            transport = CountingAsyncTransport(transport, self._counting_callback(byte_counter))
        return httpx.AsyncClient(transport=transport, trust_env=False, **kw)

    def open_sync_stream(self, host: str, port: int, *, timeout: float):
        worker = _SS2022LoopWorker()
        try:
            backend = _SyncSS2022Backend(worker, _SS2022Backend(
                self.cipher, self.password, self.server, self.port,
            ))
            stream = backend.connect_tcp(host, port, timeout=timeout)
            return SyncRoutedStream(stream, timeout=timeout, close_owner=worker.close)
        except httpcore.ConnectTimeout as exc:
            worker.close()
            raise TimeoutError(str(exc)) from exc
        except BaseException:
            worker.close()
            raise

    def create_sync_httpx_client(self, *, timing=None, **kw) -> httpx.Client:
        kw.setdefault("timeout", httpx.Timeout(10))
        limits = kw.pop("limits", None)
        http2 = bool(kw.pop("http2", False))
        verify = kw.pop("verify", True)
        cert = kw.pop("cert", None)
        worker = _SS2022LoopWorker()
        try:
            async_backend = _SS2022Backend(
                self.cipher, self.password, self.server, self.port, timing=timing,
            )
            backend = _SyncSS2022Backend(worker, async_backend)
            transport_options = {
                "http2": http2,
                "verify": verify,
                "cert": cert,
                "trust_env": False,
            }
            if limits is not None:
                transport_options["limits"] = limits
            base_transport = httpx.HTTPTransport(**transport_options)
            old_pool = base_transport._pool
            base_transport._pool = httpcore.ConnectionPool(
                ssl_context=old_pool._ssl_context,
                network_backend=backend,
                max_connections=old_pool._max_connections,
                max_keepalive_connections=old_pool._max_keepalive_connections,
                keepalive_expiry=old_pool._keepalive_expiry,
                http1=old_pool._http1,
                http2=http2,
                retries=old_pool._retries,
                local_address=old_pool._local_address,
                socket_options=old_pool._socket_options,
            )
            transport = _SyncSS2022Transport(base_transport, worker)
            return httpx.Client(transport=transport, trust_env=False, **kw)
        except BaseException:
            worker.close()
            raise


# ── Factory ──────────────────────────────────────────────────────

def connector_from_config(name: str, cfg: dict) -> Connector:
    t = cfg.get("type", "")
    if t == "direct":
        return DirectConnector()
    if t == "socks5":
        return SOCKS5Connector(name, cfg["url"])
    if t == "ss2022":
        return SS2022Connector(name, cfg["server"], cfg["port"],
                               cfg["cipher"], cfg["password"])
    raise ValueError(f"unknown proxy type: {t}")


def parse_proxy_url(text: str) -> dict:
    """Parse a proxy URL (ss:// or socks5://) into a config dict + optional name."""
    s = text.strip()
    if s.lower().startswith("ss://"):
        info = parse_ss_url(s)
        return {
            "type": "ss2022",
            "server": info["server"],
            "port": info["port"],
            "cipher": info["cipher"],
            "password": info["password"],
            "name": info.get("name", ""),
        }
    low = s.lower()
    if low.startswith(("socks5://", "socks5h://", "socks://")) or "://" not in s:
        if "://" not in s:
            s = "socks5://" + s
        elif low.startswith("socks://"):
            s = "socks5://" + s[8:]
        elif low.startswith("socks5h://"):
            s = "socks5://" + s[10:]
        p = urlparse(s)
        if not p.hostname or not p.port:
            raise ValueError("SOCKS5 URL must include host and port")
        name = p.fragment.strip() if p.fragment else ""
        clean = "socks5://"
        if p.username is not None:
            clean += p.username
            if p.password is not None:
                clean += f":{p.password}"
            clean += "@"
        host = f"[{p.hostname}]" if ":" in p.hostname else p.hostname
        clean += f"{host}:{p.port}"
        return {"type": "socks5", "url": clean, "name": name}
    raise ValueError(f"unsupported proxy URL: {s}")


def _mask_url(url: str) -> str:
    try:
        p = urlparse(url)
        if p.password:
            return url.replace(f":{p.password}@", ":***@", 1)
        return url
    except Exception:
        return url
