"""Pure ASGI middleware that captures the inbound harness User-Agent per request.

Uses a ContextVar so `AgyAcpCliChannel.build_upstream_request` (which runs in the same
asyncio context during `await`ed failover attempts) can read the exact downstream
client's User-Agent and project it into `host_path=<harness>/<version>`.
"""
from __future__ import annotations

import asyncio
from contextvars import ContextVar

from src.openai import turn_queue
from .agy_acp_cli_channel import INBOUND_HARNESS_UA

_start_watch = ContextVar('agy_start_disconnect_watch', default=None)


def watch_client_disconnect():
    start = _start_watch.get()
    if start is not None:
        start()


class AgyAcpHarnessUAMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            return await self.app(scope, receive, send)
        ua = ""
        for k, v in scope.get("headers") or []:
            if k == b"user-agent":
                ua = v.decode("latin-1", "replace")
                break
        token = INBOUND_HARNESS_UA.set(ua)
        owner = asyncio.current_task()
        watcher = None
        disconnected = object()
        finished = False

        async def watch(client):
            # Parrot serializes ASGI receive and remembers disconnects for other readers.
            await client.wait()
            if not finished and not owner.cancelling():
                owner.cancel(disconnected)

        def start():
            nonlocal watcher
            client = turn_queue._client.get()
            if watcher is None and client is not None and client.complete:
                watcher = asyncio.create_task(watch(client))

        async def forward(message):
            nonlocal finished
            if message['type'] == 'http.response.body' and not message.get('more_body'):
                finished = True
            await send(message)

        watch_token = _start_watch.set(start)
        try:
            await self.app(scope, receive, forward)
        except asyncio.CancelledError as exc:
            if exc.args != (disconnected,):
                raise
        finally:
            finished = True
            _start_watch.reset(watch_token)
            INBOUND_HARNESS_UA.reset(token)
            if watcher is not None:
                watcher.cancel()
                await asyncio.gather(watcher, return_exceptions=True)
