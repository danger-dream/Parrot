"""TCP keepalive for upstream connections.

Probe an idle TCP peer before the business read deadline where the platform
can. TCP_USER_TIMEOUT also bounds unacknowledged data on kernels supporting
it. A proxied socket only probes its immediate peer, not the rest of the route.
"""
from __future__ import annotations

import socket
import typing

import httpcore

IDLE_SECONDS = 15
INTERVAL_SECONDS = 5
PROBES = 3
USER_TIMEOUT_MS = 30_000


def socket_options() -> list[tuple[int, int, int]]:
    options = [(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)]
    idle = getattr(socket, "TCP_KEEPIDLE", None) or getattr(socket, "TCP_KEEPALIVE", None)
    for name, value in ((idle, IDLE_SECONDS),
                        (getattr(socket, "TCP_KEEPINTVL", None), INTERVAL_SECONDS),
                        (getattr(socket, "TCP_KEEPCNT", None), PROBES),
                        (getattr(socket, "TCP_USER_TIMEOUT", None), USER_TIMEOUT_MS)):
        if name is not None:
            options.append((socket.IPPROTO_TCP, name, value))
    return options


def apply(sock: socket.socket | None) -> None:
    if sock is None:
        return
    for option in socket_options():
        try:
            sock.setsockopt(*option)
        except (OSError, ValueError):
            pass  # Platforms without an option keep the others.


class _AsyncBackend(httpcore.AsyncNetworkBackend):
    def __init__(self, inner: httpcore.AsyncNetworkBackend):
        self._inner = inner

    async def connect_tcp(self, host: str, port: int, timeout: float | None = None,
                          local_address: str | None = None,
                          socket_options: typing.Iterable | None = None) -> httpcore.AsyncNetworkStream:
        stream = await self._inner.connect_tcp(host, port, timeout=timeout, local_address=local_address,
                                               socket_options=socket_options)
        apply(stream.get_extra_info("socket"))
        return stream

    async def connect_unix_socket(self, path: str, timeout: float | None = None,
                                  socket_options: typing.Iterable | None = None) -> httpcore.AsyncNetworkStream:
        return await self._inner.connect_unix_socket(path, timeout=timeout, socket_options=socket_options)

    async def sleep(self, seconds: float) -> None:
        await self._inner.sleep(seconds)


class _SyncBackend(httpcore.NetworkBackend):
    def __init__(self, inner: httpcore.NetworkBackend):
        self._inner = inner

    def connect_tcp(self, host: str, port: int, timeout: float | None = None,
                    local_address: str | None = None,
                    socket_options: typing.Iterable | None = None) -> httpcore.NetworkStream:
        stream = self._inner.connect_tcp(host, port, timeout=timeout, local_address=local_address,
                                         socket_options=socket_options)
        apply(stream.get_extra_info("socket"))
        return stream

    def connect_unix_socket(self, path: str, timeout: float | None = None,
                            socket_options: typing.Iterable | None = None) -> httpcore.NetworkStream:
        return self._inner.connect_unix_socket(path, timeout=timeout, socket_options=socket_options)

    def sleep(self, seconds: float) -> None:
        self._inner.sleep(seconds)


def install(transport) -> None:
    """Enable keepalive on new TCP connections of either httpx transport.

    Wrapping the pool's network backend covers direct, HTTP proxy and SOCKS
    proxy pools alike; httpcore's SOCKS pool ignores ``socket_options``.
    """
    pool = getattr(transport, "_pool", None)
    backend = getattr(pool, "_network_backend", None)
    if isinstance(backend, (_AsyncBackend, _SyncBackend)):
        return
    if isinstance(backend, httpcore.AsyncNetworkBackend):
        pool._network_backend = _AsyncBackend(backend)
    elif isinstance(backend, httpcore.NetworkBackend):
        pool._network_backend = _SyncBackend(backend)


def install_client(client) -> None:
    install(getattr(client, "_transport", None))
    for transport in getattr(client, "_mounts", {}).values():
        install(transport)
