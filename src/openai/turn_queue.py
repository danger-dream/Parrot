"""Admission for a contended Codex turn, outside the upstream round clock."""
from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass

from ..async_owned import await_owned


class AdmissionStopped(Exception):
    def __init__(self, disconnected: bool):
        self.status = 499 if disconnected else 504
        self.outcome = 'client_disconnected' if disconnected else 'queue_timeout'
        self.code = 'client_disconnected' if disconnected else 'session_queue_timeout'
        super().__init__('Client disconnected while waiting for the previous turn.' if disconnected else
                         'Request deadline exceeded while waiting for the previous turn in this session.')


class _HttpClient:
    def __init__(self, receive):
        self.receive = receive
        self.lock = asyncio.Lock()
        self.complete = False
        self.gone = False

    async def __call__(self):
        # A StreamingResponse may already own receive. Only one consumer may
        # read the ASGI channel, and both must observe the same disconnect.
        async with self.lock:
            if self.gone:
                return {'type': 'http.disconnect'}
            message = await self.receive()
            if message['type'] == 'http.disconnect':
                self.gone = True
            elif message['type'] == 'http.request' and not message.get('more_body'):
                self.complete = True
            return message

    async def wait(self):
        while not self.gone:
            try:
                await self()
            except OSError:
                self.gone = True


_client: ContextVar[_HttpClient | None] = ContextVar('codex_http_client', default=None)


@contextmanager
def http_client(receive):
    owner = _HttpClient(receive)
    token = _client.set(owner)
    try:
        yield owner
    finally:
        _client.reset(token)


_on_wait: ContextVar[Callable[[bool], None] | None] = ContextVar('codex_wait_observer', default=None)


@contextmanager
def observe_wait(callback: Callable[[bool], None]):
    token = _on_wait.set(callback)
    try:
        yield
    finally:
        _on_wait.reset(token)


@dataclass
class _Admission:
    deadline: float | None
    waited_ms: int | None = None

    def check(self):
        client = _client.get()
        if client and client.gone:
            raise AdmissionStopped(True)
        if self.deadline is not None and time.monotonic() >= self.deadline:
            raise AdmissionStopped(False)


_current: ContextVar[_Admission | None] = ContextVar('codex_admission', default=None)


async def prepare(build, attempt_id, start_monotonic: float, total: float):
    """Keep admission facts local to this attempt, never in the wire body."""
    admission = _Admission(start_monotonic + total if total > 0 else None)
    token = _current.set(admission)
    try:
        result = await build
    finally:
        _current.reset(token)
        if admission.waited_ms is not None and attempt_id is not None:
            from .. import log_db
            await await_owned(asyncio.to_thread(log_db.update_retry_attempt, attempt_id,
                                                session_wait_ms=admission.waited_ms, settle=False))
    if admission.waited_ms is not None:
        admission.check()
    return result


async def acquire(lock: asyncio.Lock, *, contended: bool):
    admission = _current.get()
    if admission is None or not contended:
        await lock.acquire()
        return
    started = time.monotonic()
    client = _client.get()
    acquired = False
    waiter = None
    notify = _on_wait.get()
    if notify:
        notify(True)
    try:
        admission.check()
        waiter = asyncio.create_task(lock.acquire())
        tasks = [waiter]
        if client and client.complete:
            tasks.append(asyncio.create_task(client.wait()))
        try:
            remaining = None if admission.deadline is None else max(0, admission.deadline - started)
            done, _ = await asyncio.wait(tasks, timeout=remaining, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
            await await_owned(asyncio.gather(*tasks, return_exceptions=True))
        admission.check()
        if waiter not in done:
            raise AdmissionStopped(False)
        acquired = waiter.result()
    finally:
        if notify:
            notify(False)
        admission.waited_ms = max(0, round((time.monotonic() - started) * 1000))
        # A simultaneous cancel, release and disconnect must not strand a lock.
        if not acquired and waiter is not None and waiter.done() and not waiter.cancelled() and waiter.result():
            lock.release()


async def finish_stopped(error, *, request_id, attempt_id, channel, model, retry_count,
                         start_monotonic, attempt_start_monotonic, affinity_hit, transport):
    from .. import log_db

    def finish():
        now = time.monotonic()
        if attempt_id is not None:
            log_db.update_retry_attempt(
                attempt_id, ended_at=time.time(), outcome=error.outcome, error_detail=str(error),
                attempt_elapsed_ms=int((now - attempt_start_monotonic) * 1000), settle=False,
            )
        log_db.finish_error(
            request_id, str(error), retry_count, http_status=error.status,
            status='cancelled' if error.status == 499 else 'error',
            final_channel_key=channel.key, final_channel_type=channel.type, final_model=model,
            request_elapsed_ms=int((now - start_monotonic) * 1000), affinity_hit=affinity_hit,
            upstream_protocol=channel.protocol, upstream_transport=transport,
        )

    await await_owned(asyncio.to_thread(finish))
