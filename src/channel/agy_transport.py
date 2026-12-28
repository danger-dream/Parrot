"""Async bridge to the ``agytransport`` Go helper (agy 1.6.4 TLS + HTTP/1.1 wire).

Owns only physical I/O. Parrot retains routing, token refresh, timeouts, retries,
protocol translation and billing. Supports prompt cancellation (client disconnect)
by propagating cancel_id to the Go helper and dropping the pooled connection.
"""
from __future__ import annotations

import asyncio
import base64
import contextlib
import inspect
import json
import os
import subprocess
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import AsyncIterator, Optional

DEFAULT_BINARY = "/opt/agy-cli-fp/agytransport"


class AgyTransportError(RuntimeError):
    def __init__(self, message: str, *, pre_dispatch: bool = False, code: str = "transport"):
        super().__init__(message)
        self.pre_dispatch = pre_dispatch
        self.code = code


class AgyStreamCancelled(AgyTransportError):
    pass


@dataclass
class _InFlight:
    req_id: str
    queue: asyncio.Queue
    loop: asyncio.AbstractEventLoop
    status: int = 0
    headers: list[tuple[str, str]] = field(default_factory=list)
    done: bool = False
    error: str = ""
    pre_dispatch: bool = False


async def _aclose_stream(gen: AsyncIterator) -> None:
    aclose = getattr(gen, "aclose", None)
    if aclose is not None:
        with contextlib.suppress(Exception):
            r = aclose()
            if inspect.isawaitable(r):
                await r


class AgyHelperSupervisor:
    """Owns one long-lived Go helper process and multiplexes requests over its stdio."""

    def __init__(self, binary: str | None = None):
        self.binary = binary or os.environ.get("AGY_CLI_TRANSPORT_BIN", DEFAULT_BINARY)
        self._proc: Optional[subprocess.Popen] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._lock = threading.RLock()
        self._pending: dict[str, _InFlight] = {}

    def _register(self, rid: str) -> _InFlight:
        loop = asyncio.get_running_loop()
        with self._lock:
            if self._proc is not None and (self._loop is not loop or self._proc.poll() is not None):
                self._retire_locked('agytransport helper exited')
            if self._proc is None:
                self._start_locked(loop)
            if rid in self._pending:
                raise ValueError(f'duplicate in-flight request id: {rid}')
            st = _InFlight(req_id=rid, queue=asyncio.Queue(), loop=loop)
            self._pending[rid] = st
            return st

    def _start_locked(self, loop: asyncio.AbstractEventLoop) -> None:
        self._proc = subprocess.Popen(
            [self.binary],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env=os.environ.copy(),
            text=True,
            bufsize=1,
        )
        self._loop = loop
        threading.Thread(target=self._reader_loop, args=(self._proc, loop),
                         daemon=True, name='agy-helper-reader').start()

    def _reader_loop(self, proc: subprocess.Popen, loop: asyncio.AbstractEventLoop) -> None:
        reason = "agytransport helper exited or stdout EOF"
        try:
            while True:
                line = proc.stdout.readline()
                if not line:
                    break
                line = line.strip()
                if not line:
                    continue
                try:
                    d = json.loads(line)
                except Exception:
                    continue
                rid = d.get("id")
                with self._lock:
                    if self._proc is not proc:
                        return
                    st = self._pending.get(rid)
                    if st is None:
                        continue
                    if "status" in d:
                        st.status = int(d["status"])
                        st.headers = [(str(k), str(v)) for k, v in d.get("headers", [])]
                        loop.call_soon_threadsafe(st.queue.put_nowait, ("head", None))
                    if "data" in d:
                        raw = base64.b64decode(d["data"])
                        loop.call_soon_threadsafe(st.queue.put_nowait, ("data", raw))
                    if d.get("error"):
                        st.error = str(d["error"])
                        st.pre_dispatch = bool(d.get("pre_dispatch"))
                    if d.get("done") or d.get("error"):
                        st.done = True
                        loop.call_soon_threadsafe(st.queue.put_nowait, ("end", None))
        except Exception as exc:
            reason = f"agytransport reader error: {exc}"
        finally:
            with self._lock:
                if self._proc is proc:
                    self._retire_locked(reason)
            proc.wait()

    def _retire_locked(self, reason: str) -> None:
        proc, self._proc = self._proc, None
        if proc is not None and proc.poll() is None:
            proc.kill()
        pending, self._pending = self._pending, {}
        for st in pending.values():
            if not st.done:
                st.error = reason
                st.done = True
                with contextlib.suppress(RuntimeError):  # The previous loop may already be closed.
                    st.loop.call_soon_threadsafe(st.queue.put_nowait, ('end', None))

    def close(self) -> None:
        with self._lock:
            self._retire_locked('helper supervisor closed')

    def _unregister(self, rid: str) -> None:
        with self._lock:
            self._pending.pop(rid, None)

    def _send_stdin(self, payload: dict) -> None:
        with self._lock:
            proc = self._proc
            # An awaited trace can span a process replacement. Never send that
            # request to the replacement without a matching pending entry.
            if payload['id'] not in self._pending:
                raise AgyTransportError('helper exited before dispatch', pre_dispatch=True, code='connect')
            try:
                proc.stdin.write(json.dumps(payload, separators=(',', ':')) + '\n')
                proc.stdin.flush()
            except OSError as exc:
                reason = f'failed writing to agytransport stdin: {exc}'
                self._retire_locked(reason)
                raise AgyTransportError(reason) from exc

    def _cancel_remote(self, rid: str) -> None:
        with self._lock:
            if rid not in self._pending:
                return
            try:
                self._proc.stdin.write(json.dumps({'cancel_id': rid}) + '\n')
                self._proc.stdin.flush()
            except OSError as exc:
                self._retire_locked(f'failed cancelling agytransport request: {exc}')

    async def post_stream(
        self,
        *,
        url: str,
        headers: list[tuple[str, str]] | list[list[str]],
        body: bytes,
        account_key: str = "default",
        timeout_sec: float = 120.0,
        proxy: str = "",
        cancel_event: Optional[asyncio.Event] = None,
        trace_cb: Optional[object] = None,
    ) -> AsyncIterator[tuple[str, object]]:
        rid = f"agy-{uuid.uuid4().hex}"
        st = self._register(rid)

        async def call_trace(name: str) -> None:
            if trace_cb is not None:
                r = trace_cb(name, {})
                if inspect.isawaitable(r):
                    await r

        try:
            if cancel_event is not None and cancel_event.is_set():
                raise AgyStreamCancelled("cancelled before dispatch")

            await call_trace("http11.send_request_headers.started")
            msg = {
                "id": rid,
                "method": "POST",
                "url": url,
                "headers": [[str(k), str(v)] for k, v in headers],
                "body": base64.b64encode(body).decode() if body else "",
                "account_key": account_key,
                "timeout_sec": max(1, int(timeout_sec)),
            }
            if proxy:
                msg["proxy"] = proxy
            self._send_stdin(msg)
            await call_trace("http11.send_request_headers.complete")
            await call_trace("http11.receive_response_headers.started")

            deadline = time.monotonic() + timeout_sec + 5.0
            local_q: asyncio.Queue = asyncio.Queue()

            async def pump_to_local():
                while True:
                    item = await st.queue.get()
                    await local_q.put(item)
                    if item[0] == "end":
                        break

            pump_task = asyncio.create_task(pump_to_local())
            cancel_wait_task = asyncio.create_task(cancel_event.wait()) if cancel_event is not None else None
            local_wait_task: Optional[asyncio.Task] = None
            try:
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise AgyTransportError("timeout waiting for agytransport response")
                    local_wait_task = asyncio.create_task(local_q.get())
                    tasks = [local_wait_task] + ([cancel_wait_task] if cancel_wait_task is not None else [])
                    done, _pending = await asyncio.wait(tasks, timeout=min(1.0, remaining), return_when=asyncio.FIRST_COMPLETED)
                    if local_wait_task not in done:
                        local_wait_task.cancel()
                        with contextlib.suppress(BaseException):
                            await local_wait_task
                        local_wait_task = None
                        if cancel_event is not None and cancel_event.is_set():
                            raise AgyStreamCancelled("cancelled by caller")
                        continue

                    kind, val = local_wait_task.result()
                    local_wait_task = None
                    if kind == "head":
                        await call_trace("http11.receive_response_headers.complete")
                        yield ("head", (st.status, list(st.headers)))
                    elif kind == "data":
                        yield ("data", val)
                    elif kind == "end":
                        if st.error:
                            raise AgyTransportError(st.error, pre_dispatch=st.pre_dispatch)
                        return
            finally:
                for t in (local_wait_task, pump_task, cancel_wait_task):
                    if t is not None and not t.done():
                        t.cancel()
                        with contextlib.suppress(BaseException):
                            await t
        finally:
            # Ensure Go side aborts and closes/drops the connection whenever we stop consuming early
            # (client disconnect, failover break, exception or normal completion before done).
            if not st.done:
                self._cancel_remote(rid)
            self._unregister(rid)


_SUPERVISOR: Optional[AgyHelperSupervisor] = None
_SUP_LOCK = threading.Lock()


def get_supervisor() -> AgyHelperSupervisor:
    global _SUPERVISOR
    with _SUP_LOCK:
        if _SUPERVISOR is None:
            _SUPERVISOR = AgyHelperSupervisor()
        return _SUPERVISOR


@contextlib.asynccontextmanager
async def open_agy_stream(
    request,
    *,
    acl_request: Optional[dict] = None,
    account_key: str = "default",
    timeout_sec: float = 300.0,
    on_acl_success: Optional[object] = None,
    proxy: str = "",
    cancel_event: Optional[asyncio.Event] = None,
):
    """Drop-in physical stream context manager yielding an ``httpx.Response``."""
    import httpx

    sup = get_supervisor()
    extensions = dict(getattr(request, "extensions", {}) or {})
    trace_cb = extensions.get("trace")

    handoff_cb = extensions.get("parrot_before_native_handoff")
    if callable(handoff_cb):
        handoff_cb()

    if cancel_event is not None and cancel_event.is_set():
        raise httpx.ConnectError("cancelled before dispatch", request=request)

    if acl_request:
        acl_gen = sup.post_stream(
            url=acl_request["url"],
            headers=acl_request["headers"],
            body=acl_request["body"],
            account_key=account_key,
            timeout_sec=15.0,
            proxy=proxy,
            cancel_event=cancel_event,
            trace_cb=trace_cb,
        )
        acl_status = 0
        try:
            async for kind, val in acl_gen:
                if kind == "head":
                    acl_status = int(val[0])
        except AgyStreamCancelled as exc:
            raise httpx.ConnectError(str(exc), request=request) from exc
        finally:
            await _aclose_stream(acl_gen)
        if not (200 <= acl_status < 300):
            err_body = json.dumps({"error": {"code": acl_status, "message": f"ACL prewrite failed: HTTP {acl_status}"}}).encode()
            resp = httpx.Response(
                status_code=403 if acl_status == 0 else acl_status,
                headers={"content-type": "application/json"},
                stream=httpx.ByteStream(err_body),
                request=request,
            )
            yield resp
            return
        if callable(on_acl_success):
            on_acl_success()

    data_queue: asyncio.Queue = asyncio.Queue(maxsize=64)
    pump_task: Optional[asyncio.Task] = None

    class _QueueStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            while True:
                item = await data_queue.get()
                if item is None:
                    return
                kind, val = item
                if kind == "data":
                    if val:
                        yield val
                elif kind == "error":
                    raise httpx.ReadError(str(val), request=request)

        async def aclose(self):
            if pump_task is not None and not pump_task.done():
                pump_task.cancel()
                with contextlib.suppress(BaseException):
                    await pump_task

    head_event = asyncio.Event()
    head_result: dict = {}

    async def pump():
        agen = sup.post_stream(
            url=str(request.url),
            headers=list(request.headers.items()),
            body=request.content if isinstance(request.content, bytes) else bytes(request.content or b""),
            account_key=account_key,
            timeout_sec=timeout_sec,
            proxy=proxy,
            cancel_event=cancel_event,
            trace_cb=trace_cb,
        )
        try:
            async for kind, val in agen:
                if kind == "head":
                    head_result["status"] = int(val[0])
                    head_result["headers"] = list(val[1])
                    head_event.set()
                elif kind == "data":
                    await data_queue.put(("data", val))
            await data_queue.put(None)
        except AgyStreamCancelled as exc:
            if not head_event.is_set():
                head_result["error"] = str(exc)
                head_result["pre_dispatch"] = True
                head_event.set()
            else:
                with contextlib.suppress(asyncio.QueueFull):
                    data_queue.put_nowait(("error", str(exc)))
                data_queue.put_nowait(None)
        except Exception as exc:
            if not head_event.is_set():
                head_result["error"] = str(exc)
                head_result["pre_dispatch"] = bool(getattr(exc, "pre_dispatch", False))
                head_event.set()
            else:
                await data_queue.put(("error", str(exc)))
            await data_queue.put(None)
        finally:
            await _aclose_stream(agen)

    pump_task = asyncio.create_task(pump(), name="agy-transport-pump")
    try:
        await head_event.wait()
        if "error" in head_result:
            err = head_result["error"]
            pre = bool(head_result.get("pre_dispatch", False))
            exc = (httpx.ConnectError(err, request=request) if pre else httpx.ProtocolError(err, request=request))
            exc.parrot_dispatched = not pre
            raise exc

        resp_headers = {k.lower(): v for k, v in head_result["headers"]}
        resp_headers.pop("content-length", None)
        resp_headers.pop("transfer-encoding", None)
        content_encoding = str(resp_headers.get("content-encoding", "")).lower()
        if content_encoding == "gzip":
            resp_headers.pop("content-encoding", None)
            inner_iter = _QueueStream().__aiter__()
            import zlib
            d = zlib.decompressobj(16 + zlib.MAX_WBITS)

            class _GzipStream(httpx.AsyncByteStream):
                async def __aiter__(self):
                    async for chunk in inner_iter:
                        out = d.decompress(chunk)
                        if out:
                            yield out

                async def aclose(self):
                    await _QueueStream().aclose()

            stream_obj = _GzipStream()
        else:
            stream_obj = _QueueStream()

        response = httpx.Response(
            status_code=int(head_result["status"]),
            headers=resp_headers,
            stream=stream_obj,
            request=httpx.Request(request.method, request.url),
        )
        yield response
    finally:
        if pump_task is not None and not pump_task.done():
            pump_task.cancel()
            with contextlib.suppress(BaseException):
                await pump_task
