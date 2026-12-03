"""Transport continuation regressions; all upstream I/O is simulated."""
import asyncio
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
import json

import httpx
import pytest

from src.antigravity import continuation as cont
from src.providers import antigravity_codec as codec


@dataclass
class Req:
    content: bytes
    extensions: dict = field(default_factory=dict)
    headers: dict = field(default_factory=lambda: {"authorization": "Bearer fake-only"})
    url: str = "https://upstream.invalid/v1internal:streamGenerateContent?alt=sse"


def envelope():
    return {"project": "p", "model": "gemini-4-carbon-medium", "requestId": "agent/c/1000/t/1",
            "request": {"contents": [{"role": "user", "parts": [{"text": "go"}]}],
                        "labels": {"cascade_id": "c", "last_step_index": "0"}, "sessionId": "123"}}


def payload(text="", reason=None, token=None, usage=None, *, parts=None):
    cand = {"content": {"role": "model", "parts": parts if parts is not None else [{"text": text}]}}
    if reason is not None:
        cand["finishReason"] = reason
    if token is not None:
        cand["continuationToken"] = token
    data = {"candidates": [cand]}
    if usage is not None:
        data["usageMetadata"] = usage
    return {"response": data}


def sse(*args, ending=b"\n\n", **kwargs):
    return b"data: " + json.dumps(payload(*args, **kwargs), ensure_ascii=False).encode() + ending


def usage(prompt, output):
    return {"promptTokenCount": prompt, "candidatesTokenCount": output, "totalTokenCount": prompt + output}


class Bytes(httpx.AsyncByteStream):
    def __init__(self, chunks):
        self.chunks = chunks
        self.closed = False
        self.started = asyncio.Event()

    async def __aiter__(self):
        for ch in self.chunks:
            self.started.set()
            if isinstance(ch, BaseException):
                raise ch
            if isinstance(ch, asyncio.Event):
                await ch.wait()
                continue
            yield ch

    async def aclose(self):
        self.closed = True


class Factory:
    def __init__(self, hops):
        self.hops = hops
        self.requests = []
        self.responses = []
        self.streams = []
        self.exited = []

    @asynccontextmanager
    async def __call__(self, req):
        index = len(self.requests)
        self.requests.append(req)
        spec = self.hops[index]
        if isinstance(spec, BaseException):
            raise spec
        code, chunks, headers = spec if len(spec) == 3 else (*spec, {})
        stream = Bytes(chunks)
        self.streams.append(stream)
        response = httpx.Response(code, stream=stream, headers=headers, request=httpx.Request("POST", req.url))
        self.responses.append(response)
        try:
            yield response
        finally:
            await response.aclose()
            self.exited.append(index)


def req():
    return Req(json.dumps(envelope()).encode())


def terminal(output):
    events = [json.loads(line[6:]) for line in output.decode().splitlines() if line.startswith("data: ")]
    return [e["response"] for e in events if e.get("type") in {"response.completed", "response.failed", "response.incomplete"}][-1]


async def consume(factory, *, validator=lambda: None):
    decoder = codec.GeminiStreamToResponses(model="gemini-4-carbon-medium")
    out = bytearray()
    async with cont.guarded_continuation_context(req(), factory, validator) as resp:
        async for chunk in resp.aiter_bytes():
            out.extend(decoder.feed(chunk))
    out.extend(decoder.close())
    assert len(factory.exited) == len(factory.responses)
    assert all(stream.closed for stream in factory.streams)
    return terminal(out), decoder


@pytest.mark.asyncio
@pytest.mark.parametrize("split", [False, True])
async def test_nonstream_runtime_consumes_continuation(split):
    from src.transports.http_runtime import read_non_stream_body
    fac = Factory([(200, [json.dumps(payload("A", "CONTINUATION", "T2", usage(10, 2))).encode()]),
                   (200, [json.dumps(payload("B", "STOP", usage=usage(20, 3))).encode()])])
    if split:
        fac.hops = [(code, [bytes([b]) for b in chunks[0]]) for code, chunks in fac.hops]
    request = req()
    request.url = "https://upstream.invalid/v1internal:generateContent"
    ctx = cont.guarded_continuation_context(request, fac, lambda: None)
    resp = await ctx.__aenter__()
    read = await read_non_stream_body(ctx, resp, connect_ms=0)
    decoded = codec.gemini_to_responses(json.loads(read.raw), model="gemini-4-carbon-medium")
    assert decoded["status"] == "completed", (decoded["error"], len(fac.requests))
    assert decoded["output_text"] == "AB"
    assert len(fac.requests) == 2
    assert decoded["usage"]["input_tokens"] == 30
    assert decoded["usage"]["output_tokens"] == 5
    assert fac.exited == [0, 1]


@pytest.mark.asyncio
@pytest.mark.parametrize("tail", [b'data: {"response":{"candidates":[', b''])
async def test_checkpoint_frame_boundary_survives_resume(tail):
    # Both partial JSON and complete data without a blank delimiter at EOF.
    first = sse("A", token="CHECK", ending=b"\n\n" if tail else b"\n")
    chunks = [first, tail, httpx.ReadError("drop")] if tail else [first]
    fac = Factory([(200, chunks), (200, [sse("B", "STOP")])])
    result, _ = await consume(fac)
    assert len(fac.requests) == 2
    assert result["status"] == "completed", result["error"]
    assert result["output_text"] == "AB"


@pytest.mark.asyncio
async def test_200_error_with_retry_after_is_not_content_rejection():
    from src.failover import _antigravity_error_evidence, _attach_retry_after_from_response
    from src.protocols.runtime import AttemptResult
    decoder = codec.GeminiStreamToResponses(model="m")
    raw = {"error": {"code": 429, "status": "RESOURCE_EXHAUSTED", "message": "retry later"}}
    decoder.feed(b"data: " + json.dumps(raw).encode() + b"\n\n")
    attempt = AttemptResult(outcome="stream_upstream_error", http_status=200,
                            translator_ctx={"antigravity_stream": decoder})
    _attach_retry_after_from_response(attempt, httpx.Response(200, headers={"Retry-After": "5"}))
    assert attempt.retry_after_seconds == 5
    _, signal = _antigravity_error_evidence(attempt)
    assert signal["classification"] != "content_rejected", signal
    assert signal["stop_failover"] is False


@pytest.mark.asyncio
async def test_continuation_429_retains_retry_after():
    from src.failover import _antigravity_error_evidence, _attach_retry_after_from_response
    from src.protocols.runtime import AttemptResult
    raw = {"error": {"code": 429, "status": "RESOURCE_EXHAUSTED", "message": "retry later"}}
    fac = Factory([(200, [sse("A", "CONTINUATION", "NEXT")]),
                   (429, [json.dumps(raw).encode()], {"Retry-After": "5"})])
    result, decoder = await consume(fac)
    attempt = AttemptResult(outcome="stream_upstream_error", http_status=200,
                            translator_ctx={"antigravity_stream": decoder})
    _attach_retry_after_from_response(attempt, fac.responses[-1])
    assert attempt.retry_after_seconds == 5
    _, signal = _antigravity_error_evidence(attempt)
    assert signal["classification"] != "content_rejected", signal


@pytest.mark.asyncio
async def test_nonstream_aread_only_helper_works():
    fac = Factory([(200, [json.dumps(payload("A", "CONTINUATION", "NEXT", usage(10, 2))).encode()]),
                   (200, [json.dumps(payload("B", "STOP", usage=usage(20, 3))).encode()])])
    async with cont.guarded_continuation_context(req(), fac, lambda: None) as resp:
        result = codec.gemini_to_responses(json.loads(await resp.aread()), model="m")
    assert result["status"] == "completed"
    assert result["output_text"] == "AB"
    assert result["usage"]["input_tokens"] == 30
    assert len(fac.exited) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("ending", [b"\n\n", b"\r\n\r\n"])
@pytest.mark.parametrize("prefix", [b"", b"\n"])
async def test_regular_hops_preserve_identity_account_and_usage(ending, prefix):
    # Split each UTF-8 byte to cover arbitrary network chunk boundaries.
    f1 = prefix + sse("中文A", "CONTINUATION", "NEXT", usage(10, 2), ending=ending)
    f2 = prefix + sse("中文B", "STOP", usage=usage(20, 3), ending=ending)
    fac = Factory([(200, [bytes([b]) for b in f1]), (200, [bytes([b]) for b in f2])])
    result, _ = await consume(fac)
    assert result["status"] == "completed"
    assert result["output_text"] == "中文A中文B"
    assert result["usage"]["input_tokens"] == 30
    assert result["usage"]["output_tokens"] == 5
    a, b = [json.loads(r.content) for r in fac.requests]
    assert b["request"].pop("continuationToken") == "NEXT"
    assert b["request"] == a["request"]
    assert b["requestId"].split("/")[3:] == a["requestId"].split("/")[3:]
    assert b["requestId"] != a["requestId"]
    assert fac.requests[0].headers == fac.requests[1].headers
    assert fac.exited == [0, 1]


@pytest.mark.asyncio
@pytest.mark.parametrize("ending", [[], [httpx.ReadTimeout("timeout")], [httpx.ReadError("drop")]])
async def test_checkpoint_clean_frame_recovers_eof_timeout_error(ending):
    fac = Factory([(200, [sse("A", token="CHECK"), *ending]), (200, [sse("B", "STOP")])])
    result, _ = await consume(fac)
    assert result["output_text"] == "AB"
    assert result["status"] == "completed"


@pytest.mark.asyncio
@pytest.mark.parametrize("reason,parts,extra", [
    ("STOP", None, []),
    ("MAX_TOKENS", None, []),
    (None, [{"functionCall": {"name": "run", "args": {}}}], []),
    (None, None, [b'data: {"error":{"code":500}}\n\n']),
])
async def test_terminal_tools_errors_do_not_resume(reason, parts, extra):
    fac = Factory([(200, [sse("A", reason, "CHECK", parts=parts), *extra])])
    result, _ = await consume(fac)
    assert len(fac.requests) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("kind,count", [("hops", 9), ("checkpoints", 4)])
async def test_hop_and_resume_limits_fail_not_complete(kind, count):
    reason = "CONTINUATION" if kind == "hops" else None
    fac = Factory([(200, [sse(str(i), reason, f"T{i}")]) for i in range(count)])
    result, _ = await consume(fac)
    assert len(fac.requests) == count
    assert result["status"] == "failed"


@pytest.mark.asyncio
async def test_cancel_midread_closes_and_does_not_resume():
    block = asyncio.Event()
    fac = Factory([(200, [sse("A", token="CHECK"), block])])
    task = asyncio.create_task(consume(fac))
    for _ in range(10):
        await asyncio.sleep(0)
        if fac.streams and fac.streams[0].started.is_set():
            break
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert len(fac.requests) == 1
    assert fac.streams[0].closed
    assert fac.exited == [0]


@pytest.mark.asyncio
async def test_open_failure_yields_failed_and_releases_first():
    fac = Factory([(200, [sse("A", "CONTINUATION", "NEXT")]), httpx.ConnectError("offline")])
    result, _ = await consume(fac)
    assert result["status"] == "failed"
    assert result["error"]["code"] == "502"
    assert fac.exited == [0]


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["connect", "cancel"])
async def test_shared_pool_lease_is_released_when_initial_enter_fails(monkeypatch, failure):
    from src.transports.http import HttpStreamRequest
    from src.transports.http_runtime import _SharedStreamContext
    from src.upstream_client import SharedClientPool
    from src import upstream
    block, started = asyncio.Event(), asyncio.Event()
    async def handler(request):
        started.set()
        if failure == "cancel":
            await block.wait()
        raise httpx.ConnectError("mock connect failure")
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    pool = SharedClientPool(lambda: client)
    pool.start()
    leases = []
    def acquire():
        lease = pool.acquire()
        leases.append(lease)
        return lease
    monkeypatch.setattr(upstream, "acquire_client", acquire)
    hook = cont.guarded_continuation_context
    request = HttpStreamRequest("POST", req().url, {}, req().content, 10, 10)
    ctx = hook(request, _SharedStreamContext, lambda: None)
    task = asyncio.create_task(ctx.__aenter__())
    await started.wait()
    if failure == "cancel":
        task.cancel()
    with pytest.raises(asyncio.CancelledError if failure == "cancel" else httpx.ConnectError):
        await task
    # The outer runtime calls __aexit__ even after opening failed.
    await ctx.__aexit__(None, None, None)
    users_left = leases[0]._entry.users if leases[0]._entry is not None else 0
    closing = asyncio.create_task(pool.close())
    await asyncio.sleep(0.02)
    closed_without_repair = closing.done()
    # Repair only this isolated test pool so a confirmed leak cannot hang pytest.
    for lease in leases:
        lease.release()
    await closing
    assert users_left == 0, (failure, users_left, closed_without_repair)
    assert closed_without_repair


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["connect", "cancel"])
async def test_shared_pool_lease_released_when_next_hop_enter_fails(monkeypatch, failure):
    from src.transports.http import HttpStreamRequest
    from src.transports.http_runtime import _SharedStreamContext
    from src.upstream_client import SharedClientPool
    from src import upstream
    calls = 0
    opening, block = asyncio.Event(), asyncio.Event()
    async def handler(request):
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(200, stream=Bytes([sse("A", "CONTINUATION", "NEXT")]))
        opening.set()
        if failure == "cancel":
            await block.wait()
        raise httpx.ConnectError("mock next-hop failure")
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    pool = SharedClientPool(lambda: client)
    pool.start()
    leases = []
    def acquire():
        lease = pool.acquire()
        leases.append(lease)
        return lease
    monkeypatch.setattr(upstream, "acquire_client", acquire)
    request = HttpStreamRequest("POST", req().url, {}, req().content, 10, 10)
    async def run():
        async with cont.guarded_continuation_context(request, _SharedStreamContext, lambda: None) as response:
            return b"".join([chunk async for chunk in response.aiter_bytes()])
    task = asyncio.create_task(run())
    await opening.wait()
    if failure == "cancel":
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        assert b'"code":502' in await task
    users_left = leases[-1]._entry.users if leases[-1]._entry is not None else 0
    for lease in leases:
        lease.release()
    await pool.close()
    assert users_left == 0


@pytest.mark.asyncio
async def test_completed_continuation_frame_can_resume_after_disconnect():
    fac = Factory([(200, [sse("A", "CONTINUATION", "NEXT"), httpx.ReadError("drop after complete terminal frame")]),
                   (200, [sse("B", "STOP")])])
    result, _ = await consume(fac)
    assert result["status"] == "completed"
    assert result["output_text"] == "AB"


@pytest.mark.asyncio
async def test_business_idle_deadline_not_swallowed_by_checkpoint_resume():
    from src.transports.http_runtime import next_nonempty_http_chunk
    from src.transports.timing import UpstreamRoundTiming, RoundTimeouts, BusinessTimeoutError
    fac = Factory([(200, [sse("A", token="CHECK"), asyncio.Event()])])
    timeouts = RoundTimeouts(connection=1, first_byte=1, idle=0.02, total=1)
    timing = UpstreamRoundTiming(request_mode="http_stream")
    timing.mark_connection_complete()
    async with cont.guarded_continuation_context(req(), fac, lambda: None) as response:
        iterator = response.aiter_bytes()
        await next_nonempty_http_chunk(iterator, timing, timeouts)
        with pytest.raises(BusinessTimeoutError) as exc:
            await next_nonempty_http_chunk(iterator, timing, timeouts)
        assert exc.value.outcome == "idle_timeout"
    assert len(fac.requests) == 1
    assert fac.streams[0].closed


@pytest.mark.asyncio
@pytest.mark.parametrize("retry_after", ["5", "0", None])
async def test_retry_after_application_error_should_try_next_account(monkeypatch, retry_after):
    import time
    from fastapi.responses import JSONResponse
    from src import failover, scheduler
    from src.protocols.runtime import AttemptResult
    from src.tests.test_antigravity_package_a import _patch_failover_runtime, FailoverChannel
    _patch_failover_runtime(monkeypatch, failover)
    monkeypatch.setattr(failover.cooldown, "record_error", lambda *a, **k: None)
    a, b = FailoverChannel("review:a"), FailoverChannel("review:b")
    calls = []
    async def attempt(ch, *args, **kwargs):
        calls.append(ch.key)
        if ch is a:
            from src.transports.http_runtime import read_non_stream_body
            headers = {"Retry-After": retry_after} if retry_after is not None else {}
            raw = b'{"error":{"code":429,"status":"RESOURCE_EXHAUSTED"}}'
            fac = Factory([(200, [raw], headers)])
            ctx = cont.guarded_continuation_context(req(), fac, lambda: None)
            upstream_response = await ctx.__aenter__()
            read = await read_non_stream_body(ctx, upstream_response, connect_ms=0)
            decoder = codec.GeminiStreamToResponses(model="m")
            decoder.feed(read.raw)
            result = AttemptResult(outcome="upstream_error_json", http_status=200,
                                   translator_ctx={"antigravity_stream": decoder})
            failover._attach_retry_after_from_response(result, upstream_response)
            assert result.retry_after_seconds == (float(retry_after) if retry_after is not None else None)
            return result
        return AttemptResult(outcome="success", success=True, http_status=200, response=JSONResponse({"ok": True}))
    monkeypatch.setattr(failover, "_try_channel", attempt)
    response = await failover.run_failover(scheduler.ScheduleResult([(a, "m"), (b, "m")], None, False),
        {"model": "m"}, "review-ra", "key", "ip", False, time.time(), ingress_protocol="responses")
    assert calls == ([a.key, b.key] if retry_after is not None else [a.key])
    assert response.status_code == (200 if retry_after is not None else 429)


@pytest.mark.asyncio
async def test_business_total_deadline_remains_one_budget_across_hops():
    from src.transports.http_runtime import next_nonempty_http_chunk
    from src.transports.timing import UpstreamRoundTiming, RoundTimeouts, BusinessTimeoutError
    fac = Factory([(200, [sse("A", "CONTINUATION", "NEXT")]), (200, [asyncio.Event()])])
    timeouts = RoundTimeouts(connection=1, first_byte=1, idle=1, total=0.02)
    timing = UpstreamRoundTiming(request_mode="http_stream")
    timing.mark_connection_complete()
    async with cont.guarded_continuation_context(req(), fac, lambda: None) as response:
        iterator = response.aiter_bytes()
        await next_nonempty_http_chunk(iterator, timing, timeouts)
        with pytest.raises(BusinessTimeoutError) as exc:
            await next_nonempty_http_chunk(iterator, timing, timeouts)
        assert exc.value.outcome == "total_timeout"
    assert len(fac.requests) == 2
    assert fac.exited == [0, 1]


@pytest.mark.asyncio
async def test_early_consumer_close_releases_without_opening_next_hop():
    fac = Factory([(200, [sse("A", "CONTINUATION", "NEXT")])])
    async with cont.guarded_continuation_context(req(), fac, lambda: None) as response:
        async for chunk in response.aiter_bytes():
            break
    assert fac.exited == [0]
    assert len(fac.requests) == 1


@pytest.mark.asyncio
async def test_followup_guard_blocks_dispatch_and_keeps_original_trace():
    validated, traced = [], []
    reject = False
    def validate():
        validated.append(1)
        if reject:
            raise RuntimeError("route changed")
    async def trace(name, info):
        traced.append(name)
    request = req()
    request.extensions["trace"] = trace
    fac = Factory([(200, [sse("A", "CONTINUATION", "NEXT")])])
    async with cont.guarded_continuation_context(request, fac, validate) as response:
        physical = fac.requests[0]
        await physical.extensions["trace"]("http11.send_request_headers.started", {})
        assert traced == ["http11.send_request_headers.started"]
        assert len(validated) == 3
        reject = True
        out = b"".join([chunk async for chunk in response.aiter_bytes()])
    assert len(fac.requests) == 1
    assert b'"code":502' in out
    assert fac.exited == [0]


@pytest.mark.asyncio
@pytest.mark.parametrize("code", [401, 403, 429, 500])
async def test_initial_non200_never_resumes(code):
    fac = Factory([(code, [sse("A", "CONTINUATION", "NEXT")])])
    async with cont.guarded_continuation_context(req(), fac, lambda: None) as response:
        raw = b"".join([chunk async for chunk in response.aiter_bytes()])
        assert response.status_code == code
    assert len(fac.requests) == 1
    assert raw == sse("A", "CONTINUATION", "NEXT")
    assert fac.exited == [0]


@pytest.mark.asyncio
@pytest.mark.parametrize("hop", [0, 1])
async def test_repeated_cancel_waits_for_failed_open_cleanup(hop):
    opening, cleaning, finish_cleanup = asyncio.Event(), asyncio.Event(), asyncio.Event()
    contexts = []

    class OwnedContext:
        def __init__(self, request):
            self.index = len(contexts)
            contexts.append(self)
            self.released = False
            self.exits = 0

        async def __aenter__(self):
            if self.index == hop:
                opening.set()
                await asyncio.Event().wait()
            return httpx.Response(200, stream=Bytes([sse("A", "CONTINUATION", "NEXT")]))

        async def __aexit__(self, *args):
            self.exits += 1
            if self.index == hop:
                cleaning.set()
                await finish_cleanup.wait()
            self.released = True

    async def run():
        async with cont.guarded_continuation_context(req(), OwnedContext, lambda: None) as response:
            async for _ in response.aiter_bytes():
                pass

    task = asyncio.create_task(run())
    try:
        await asyncio.wait_for(opening.wait(), 1)
        task.cancel()
        await asyncio.wait_for(cleaning.wait(), 1)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
    finally:
        finish_cleanup.set()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert all(ctx.released and ctx.exits == 1 for ctx in contexts)


@pytest.mark.asyncio
@pytest.mark.parametrize("wire", ["json", "sse"])
async def test_fragment_activity_is_visible_before_a_whole_document_or_event(wire):
    from src.transports.http_runtime import next_nonempty_http_chunk
    from src.transports.timing import RoundTimeouts, UpstreamRoundTiming
    data = json.dumps(payload("done", "STOP")).encode() if wire == "json" else sse("done", "STOP")
    chunks = [data[:1], data[1:10], data[10:]]
    fac = Factory([(200, chunks)])
    clock = [1.0]
    timing = UpstreamRoundTiming(request_mode="http_stream", clock=lambda: clock[0])
    timing.mark_connection_complete()
    timeouts = RoundTimeouts(connection=1, first_byte=1, idle=1, total=10)
    async with cont.guarded_continuation_context(req(), fac, lambda: None) as response:
        it = response.aiter_bytes()
        decoder = codec.GeminiStreamToResponses(model="m")
        out = bytearray()
        # The first and second chunks do not finish a frame/document. Each must
        # produce harmless activity now, rather than waiting for an entire hop.
        for _ in chunks:
            clock[0] += 0.75
            out.extend(decoder.feed(await next_nonempty_http_chunk(it, timing, timeouts)))
        async for part in it:
            out.extend(decoder.feed(part))
        out.extend(decoder.close())
    result = json.loads(out) if wire == "json" else terminal(out)
    assert result["status"] == "completed"
    assert result["output_text"] == "done"


@pytest.mark.asyncio
@pytest.mark.parametrize("wire", ["json", "sse"])
@pytest.mark.parametrize("deadline", ["idle", "total"])
async def test_partial_frame_stall_obeys_business_deadline(wire, deadline):
    from src.transports.http_runtime import read_non_stream_body
    from src.transports.timing import RoundTimeouts, UpstreamRoundTiming
    first = b'{"response":' if wire == "json" else b'data: {"response":'
    fac = Factory([(200, [first, asyncio.Event()])])
    timeouts = RoundTimeouts(connection=1, first_byte=1,
                             idle=0.02 if deadline == "idle" else 1,
                             total=0.02 if deadline == "total" else 1)
    timing = UpstreamRoundTiming(request_mode="http_non_stream")
    timing.mark_connection_complete()
    ctx = cont.guarded_continuation_context(req(), fac, lambda: None)
    response = await ctx.__aenter__()
    result = await read_non_stream_body(ctx, response, connect_ms=0, timing=timing, round_timeouts=timeouts)
    assert result.error.outcome == f"{deadline}_timeout"
    assert fac.exited == [0]
    assert fac.streams[0].closed
    assert len(fac.requests) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("tail", [b'data: {"response":', b'data: {"text":"\xe4\xb8'])
async def test_clean_eof_partial_tail_is_discarded_only_when_resuming(tail):
    fac = Factory([(200, [sse("A", token="CHECK"), tail]), (200, [sse("B", "STOP")])])
    result, _ = await consume(fac)
    assert result["status"] == "completed"
    assert result["output_text"] == "AB"
    no_checkpoint = Factory([(200, [sse("A"), tail])])
    result, _ = await consume(no_checkpoint)
    assert result["status"] == "failed"
    assert len(no_checkpoint.requests) == 1


@pytest.mark.asyncio
async def test_complete_events_are_delivered_before_stream_eof():
    blocked = asyncio.Event()
    fac = Factory([(200, [sse("A"), sse("B"), blocked])])
    async with cont.guarded_continuation_context(req(), fac, lambda: None) as response:
        iterator = response.aiter_bytes()
        assert await asyncio.wait_for(anext(iterator), 1) == sse("A")
        assert await asyncio.wait_for(anext(iterator), 1) == sse("B")
    assert fac.exited == [0]


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["single", "limit", "error", "cancel"])
async def test_nonstream_runtime_terminal_error_limit_and_cancellation(kind):
    from src.transports.http_runtime import read_non_stream_body
    first = json.dumps(payload("A", "CONTINUATION", "NEXT")).encode()
    if kind == "single":
        fac = Factory([(200, [json.dumps(payload("OK", "STOP")).encode()])])
    elif kind == "limit":
        fac = Factory([(200, [first])] * (cont.MAX_CONTINUATION_HOPS + 1))
    elif kind == "error":
        fac = Factory([(200, [first]), (429, [b'{"error":{"code":429,"status":"RESOURCE_EXHAUSTED"}}'])])
    else:
        fac = Factory([(200, [first]), (200, [b'{"response":', asyncio.Event()])])
    ctx = cont.guarded_continuation_context(req(), fac, lambda: None)
    response = await ctx.__aenter__()
    task = asyncio.create_task(read_non_stream_body(ctx, response, connect_ms=0))
    if kind == "cancel":
        while len(fac.streams) < 2 or not fac.streams[1].started.is_set():
            await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        # read_non_stream_body intentionally leaves cancellation cleanup to owner.
        await ctx.__aexit__(None, None, None)
    else:
        read = await task
        assert read.error is None
        result = codec.gemini_to_responses(json.loads(read.raw), model="m")
        assert result["status"] == ("completed" if kind == "single" else "failed")
        if kind == "single":
            assert result["output_text"] == "OK"
        elif kind == "limit":
            assert len(fac.requests) == cont.MAX_CONTINUATION_HOPS + 1
        else:
            assert result["error"]["code"] == "RESOURCE_EXHAUSTED"
    assert all(s.closed for s in fac.streams)
    assert len(fac.exited) == len(fac.responses)


@pytest.mark.asyncio
@pytest.mark.parametrize("reader", ["aiter_raw", "aread", "runtime"])
@pytest.mark.parametrize("chunks", [
    [b"OK"],
    [b"O", b"K"],
    [b" \t\r\n", b"OK\n", b"\r\n"],
    [b" \t", b"\r\n"],
    [b"d", b"a", b"ta"],  # EOF while the putative SSE field is incomplete.
    [b"d", b"a", b"t", b"abase unavailable"],
    [b"e", b"vent", b"ually unavailable\n\n"],
    [b"<html>", b"proxy error</html>"],
    [b"\xff\x00raw\x80"],
])
async def test_unrecognized_wire_response_is_byte_exact(reader, chunks):
    from src.transports.http_runtime import read_non_stream_body
    # Even a misleading content-type does not turn a plaintext body into SSE.
    fac = Factory([(200, chunks, {"content-type": "text/event-stream"})])
    ctx = cont.guarded_continuation_context(req(), fac, lambda: None)
    response = await ctx.__aenter__()
    if reader == "runtime":
        read = await read_non_stream_body(ctx, response, connect_ms=0)
        assert read.error is None
        raw = read.raw
    else:
        try:
            if reader == "aread":
                raw = await response.aread()
                assert await response.aread() == raw  # Cached read remains exact.
            else:
                raw = b"".join([chunk async for chunk in response.aiter_raw()])
        finally:
            await ctx.__aexit__(None, None, None)
    assert raw == b"".join(chunks)
    assert len(fac.requests) == 1
    assert fac.exited == [0]
    assert fac.streams[0].closed


@pytest.mark.asyncio
@pytest.mark.parametrize("chunks", [[b"O", b"K"], [b"d", b"at"]])
async def test_raw_fallback_preserves_transport_error_and_partial_bytes(chunks):
    from src.transports.http_runtime import _read_response_bytes
    error = httpx.ReadError("raw response disconnected")
    fac = Factory([(200, [*chunks, error])])
    partial = {}
    async with cont.guarded_continuation_context(req(), fac, lambda: None) as response:
        with pytest.raises(httpx.ReadError) as raised:
            await _read_response_bytes(response, None, None, partial_state=partial)
    assert raised.value is error
    assert b"".join(partial["parts"]) == b"".join(chunks)
    assert fac.exited == [0]
    assert fac.streams[0].closed


@pytest.mark.asyncio
async def test_raw_response_delivered_before_eof_without_added_activity():
    fac = Factory([(200, [b"OK", asyncio.Event()])])
    async with cont.guarded_continuation_context(req(), fac, lambda: None) as response:
        assert await asyncio.wait_for(anext(response.aiter_bytes()), 1) == b"OK"
    assert fac.exited == [0]


@pytest.mark.asyncio
@pytest.mark.parametrize("prelude", [b"event: message\n", b"id: 1\n", b"retry: 100\n", b": keepalive\n\n"])
async def test_split_sse_field_prefix_still_supports_continuation(prelude):
    first = prelude + sse("A", "CONTINUATION", "NEXT")
    fac = Factory([(200, [bytes([b]) for b in first]), (200, [sse("B", "STOP")])])
    result, _ = await consume(fac)
    assert result["status"] == "completed"
    assert result["output_text"] == "AB"
    assert len(fac.requests) == 2


@pytest.mark.asyncio
async def test_raw_next_hop_does_not_receive_sse_comments_or_delimiters():
    first = sse("A", "CONTINUATION", "NEXT")
    fac = Factory([(200, [first]), (200, [b"O", b"K"])])
    async with cont.guarded_continuation_context(req(), fac, lambda: None) as response:
        raw = b"".join([chunk async for chunk in response.aiter_bytes()])
    assert raw == first + b"OK"
    assert fac.exited == [0, 1]


@pytest.mark.asyncio
@pytest.mark.parametrize("prefix", [b"d", b"e", b"i", b"r"])
async def test_undecided_field_prefix_preserves_byte_activity_and_idle_deadline(prefix):
    from src.transports.http_runtime import next_nonempty_http_chunk
    from src.transports.timing import RoundTimeouts, UpstreamRoundTiming, BusinessTimeoutError
    fac = Factory([(200, [prefix, asyncio.Event()])])
    timing = UpstreamRoundTiming(request_mode="http_stream")
    timing.mark_connection_complete()
    timeouts = RoundTimeouts(connection=1, first_byte=1, idle=0.02, total=1)
    async with cont.guarded_continuation_context(req(), fac, lambda: None) as response:
        iterator = response.aiter_bytes()
        assert await next_nonempty_http_chunk(iterator, timing, timeouts) == prefix
        with pytest.raises(BusinessTimeoutError) as raised:
            await next_nonempty_http_chunk(iterator, timing, timeouts)
        assert raised.value.outcome == "idle_timeout"
    assert fac.exited == [0]
    assert fac.streams[0].closed
