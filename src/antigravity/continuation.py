"""Transparent continuationToken multi-hop handler for Antigravity Hub 2.36.0.

Hub 2.36.0 emits ``finishReason: "CONTINUATION"`` with a candidate-level
``continuationToken`` when a single decode hop hits the per-hop cap, and also
emits mid-stream checkpoint tokens during continuation hops. Re-issuing the
same envelope with an updated requestId millisecond timestamp (same step,
contents and labels) plus ``request.continuationToken`` resumes seamlessly on
the same account.
"""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace
import json
import re
import threading
import time
from typing import Any

from .. import json_bytes

MAX_CONTINUATION_HOPS = 8
MAX_MIDSTREAM_RESUMES = 3
_SSE_BOUNDARY_RE = re.compile(r"\r?\n\r?\n")
_USAGE_FIELDS = (
    "promptTokenCount",
    "candidatesTokenCount",
    "thoughtsTokenCount",
    "cachedContentTokenCount",
    "totalTokenCount",
)


def _refresh_request_id_timestamp(request_id: str, now_ms: int) -> str:
    parts = request_id.split("/")
    if len(parts) == 5 and parts[0] == "agent" and parts[2].isdigit():
        parts[2] = str(now_ms)
        return "/".join(parts)
    return request_id


def build_continuation_body(
    original_body: bytes,
    token: str,
    *,
    now_ms: int | None = None,
) -> bytes:
    """Clone the original Cloud Code envelope for a continuation hop.

    Preserves contents, labels, sessionId and step while updating only the
    requestId millisecond timestamp and setting ``request.continuationToken``.
    """
    envelope = json.loads(original_body.decode("utf-8"))
    ts = int(time.time() * 1000) if now_ms is None else int(now_ms)
    req_id = envelope.get("requestId")
    if isinstance(req_id, str) and req_id:
        envelope["requestId"] = _refresh_request_id_timestamp(req_id, ts)
    inner = envelope.get("request")
    if not isinstance(inner, dict):
        inner = {}
        envelope["request"] = inner
    inner["continuationToken"] = token
    return json_bytes.dumps_utf8(envelope, separators=(",", ":"))


def _unwrap(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict):
        return {}
    inner = payload.get("response")
    return inner if isinstance(inner, dict) else payload


def _extract_candidate(data: dict[str, Any]) -> dict[str, Any]:
    cands = data.get("candidates")
    if isinstance(cands, list) and cands and isinstance(cands[0], dict):
        return cands[0]
    return {}


def _candidate_token(candidate: dict[str, Any]) -> str:
    tok = candidate.get("continuationToken") or candidate.get("continuation_token") or ""
    return tok if isinstance(tok, str) else ""


def _add_usage_dicts(acc: dict[str, int], incoming: Any) -> None:
    if not isinstance(incoming, dict):
        return
    for key in _USAGE_FIELDS:
        val = incoming.get(key)
        if type(val) in (int, float) and val > 0:
            acc[key] = acc.get(key, 0) + int(val)


def _synthetic_sse_error_bytes(status_code: int, raw_body: bytes) -> bytes:
    try:
        parsed = json.loads(raw_body.decode("utf-8", errors="replace"))
    except Exception:
        parsed = None
    if isinstance(parsed, dict) and isinstance(parsed.get("error"), dict):
        error = dict(parsed["error"])
        error.setdefault("code", status_code)
    else:
        error = {
            "code": status_code,
            "message": f"Antigravity continuation hop returned HTTP {status_code}",
        }
    return b"data: " + json_bytes.dumps_utf8({"error": error}, separators=(",", ":")) + b"\n\n"


class _HopObserver:
    """Lightweight SSE block inspector tracking continuation tokens per hop."""

    def __init__(self) -> None:
        self.buf = ""
        self.finish_reason = ""
        self.continuation_token = ""
        self.checkpoint_token = ""
        self.saw_function_call = False
        self.saw_error = False

    def feed(self, chunk: bytes) -> None:
        if not chunk:
            return
        self.buf += chunk.decode("utf-8", errors="replace")
        while True:
            match = _SSE_BOUNDARY_RE.search(self.buf)
            if match is None:
                break
            block = self.buf[:match.start()]
            self.buf = self.buf[match.end():]
            self._inspect_block(block)

    def flush(self) -> None:
        leftover = self.buf.strip()
        self.buf = ""
        if leftover:
            self._inspect_block(leftover)

    def _inspect_block(self, block: str) -> None:
        lines = []
        for raw in block.splitlines():
            line = raw.strip("\r")
            if line.startswith("data:"):
                lines.append(line[5:].lstrip())
        if not lines:
            return
        raw_text = "\n".join(lines).strip()
        if not raw_text or raw_text == "[DONE]":
            return
        try:
            payload = json.loads(raw_text)
        except Exception:
            return
        if not isinstance(payload, dict):
            return
        if payload.get("error") is not None:
            self.saw_error = True
        data = _unwrap(payload)
        if data.get("error") is not None:
            self.saw_error = True
        cand = _extract_candidate(data)
        if not cand:
            return
        tok = _candidate_token(cand)
        if tok:
            self.checkpoint_token = tok
        reason = cand.get("finishReason") or cand.get("finish_reason") or ""
        if isinstance(reason, str) and reason and reason != "FINISH_REASON_UNSPECIFIED":
            self.finish_reason = reason
            if reason == "CONTINUATION" and tok:
                self.continuation_token = tok
        content = cand.get("content")
        parts = content.get("parts") if isinstance(content, dict) else None
        if isinstance(parts, list):
            for part in parts:
                if isinstance(part, dict) and (part.get("functionCall") or part.get("function_call")):
                    self.saw_function_call = True


def _guarded_request(request: Any, validate: Any):
    extensions = dict(request.extensions or {})
    trace = extensions.get("trace")
    handed_off = threading.Event()

    def native_handoff():
        validate()
        handed_off.set()

    extensions["parrot_before_native_handoff"] = native_handoff

    async def guarded_trace(name, info):
        first_headers = not handed_off.is_set() and name in {
            "http11.send_request_headers.started", "http2.send_request_headers.started",
        }
        if first_headers:
            validate()
        if trace is not None:
            await trace(name, info)
        if first_headers:
            validate()
            handed_off.set()

    extensions["trace"] = guarded_trace
    return replace(request, extensions=extensions)


class _ContinuationResponse:
    """Proxy over an httpx-like response that follows Antigravity CONTINUATION hops."""

    def __init__(self, first_ctx: Any, first_resp: Any, *, original_request: Any, factory: Any, validate: Any):
        self._active_ctx = first_ctx
        self._resp = first_resp
        self._original_request = original_request
        self._factory = factory
        self._validate = validate
        self._cached_content: bytes | None = None

    def __getattr__(self, name: str) -> Any:
        return getattr(self._resp, name)

    @property
    def content(self) -> bytes:
        if self._cached_content is not None:
            return self._cached_content
        return self._resp.content

    async def _close_active(self) -> None:
        ctx = self._active_ctx
        self._active_ctx = None
        if ctx is not None:
            await ctx.__aexit__(None, None, None)

    async def _open_next_hop(self, token: str):
        self._validate()
        next_body = build_continuation_body(self._original_request.content, token)
        next_req = _guarded_request(replace(self._original_request, content=next_body), self._validate)
        next_ctx = self._factory(next_req)
        next_resp = await next_ctx.__aenter__()
        return next_ctx, next_resp

    async def _iter_with_continuation(self, method_name: str, chunk_size: int | None = None):
        if self._resp.status_code != 200 or not isinstance(self._original_request.content, (bytes, bytearray)):
            iterator = getattr(self._resp, method_name)(chunk_size=chunk_size) if chunk_size is not None else getattr(self._resp, method_name)()
            async for chunk in iterator:
                yield chunk
            return

        hops = 0
        mid_resumes = 0
        current_resp = self._resp
        while True:
            observer = _HopObserver()
            stream_exc: Exception | None = None
            try:
                iterator = getattr(current_resp, method_name)(chunk_size=chunk_size) if chunk_size is not None else getattr(current_resp, method_name)()
                async for chunk in iterator:
                    observer.feed(chunk)
                    yield chunk
                observer.flush()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                stream_exc = exc

            next_token = ""
            if (
                stream_exc is None
                and observer.finish_reason == "CONTINUATION"
                and observer.continuation_token
                and not observer.saw_error
                and hops < MAX_CONTINUATION_HOPS
            ):
                hops += 1
                mid_resumes = 0
                next_token = observer.continuation_token
            elif (
                not observer.finish_reason
                and not observer.saw_error
                and not observer.saw_function_call
                and observer.checkpoint_token
                and mid_resumes < MAX_MIDSTREAM_RESUMES
            ):
                mid_resumes += 1
                next_token = observer.checkpoint_token

            if not next_token:
                if stream_exc is not None:
                    raise stream_exc
                return

            await self._close_active()
            try:
                next_ctx, next_resp = await self._open_next_hop(next_token)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                yield _synthetic_sse_error_bytes(502, json.dumps({"error": {"code": 502, "message": str(exc)}}).encode())
                return
            self._active_ctx = next_ctx
            self._resp = next_resp
            current_resp = next_resp
            if next_resp.status_code != 200:
                err_body = await next_resp.aread()
                yield _synthetic_sse_error_bytes(next_resp.status_code, err_body)
                return

    async def aiter_bytes(self, chunk_size: int | None = None):
        async for chunk in self._iter_with_continuation("aiter_bytes", chunk_size=chunk_size):
            yield chunk

    async def aiter_raw(self, chunk_size: int | None = None):
        async for chunk in self._iter_with_continuation("aiter_raw", chunk_size=chunk_size):
            yield chunk

    async def aread(self) -> bytes:
        raw = await self._resp.aread()
        if self._resp.status_code != 200 or not isinstance(self._original_request.content, (bytes, bytearray)):
            self._cached_content = raw
            return raw
        try:
            payload = json.loads(raw.decode("utf-8"))
        except Exception:
            self._cached_content = raw
            return raw
        data = _unwrap(payload)
        cand = _extract_candidate(data)
        reason = cand.get("finishReason") or cand.get("finish_reason") or ""
        token = _candidate_token(cand)
        if reason != "CONTINUATION" or not token:
            self._cached_content = raw
            return raw

        merged_parts: list[Any] = list(((cand.get("content") or {}).get("parts")) or [])
        usage_acc: dict[str, int] = {}
        _add_usage_dicts(usage_acc, data.get("usageMetadata") or data.get("usage_metadata"))
        final_payload = payload
        final_data = data
        final_cand = cand
        hops = 0
        while reason == "CONTINUATION" and token and hops < MAX_CONTINUATION_HOPS:
            hops += 1
            await self._close_active()
            next_ctx, next_resp = await self._open_next_hop(token)
            self._active_ctx = next_ctx
            self._resp = next_resp
            next_raw = await next_resp.aread()
            if next_resp.status_code != 200:
                self._cached_content = next_raw
                return next_raw
            try:
                next_payload = json.loads(next_raw.decode("utf-8"))
            except Exception:
                self._cached_content = next_raw
                return next_raw
            next_data = _unwrap(next_payload)
            next_cand = _extract_candidate(next_data)
            next_parts = ((next_cand.get("content") or {}).get("parts")) or []
            if isinstance(next_parts, list):
                merged_parts.extend(next_parts)
            _add_usage_dicts(usage_acc, next_data.get("usageMetadata") or next_data.get("usage_metadata"))
            final_payload = next_payload
            final_data = next_data
            final_cand = next_cand
            reason = next_cand.get("finishReason") or next_cand.get("finish_reason") or ""
            token = _candidate_token(next_cand)

        out_cand = dict(final_cand)
        out_content = dict(out_cand.get("content") or {"role": "model"})
        out_content["parts"] = merged_parts
        out_cand["content"] = out_content
        out_data = dict(final_data)
        out_data["candidates"] = [out_cand]
        if usage_acc:
            out_data["usageMetadata"] = usage_acc
        if isinstance(final_payload, dict) and isinstance(final_payload.get("response"), dict):
            out_payload = dict(final_payload)
            out_payload["response"] = out_data
        else:
            out_payload = out_data
        self._cached_content = json_bytes.dumps_utf8(out_payload, separators=(",", ":"))
        return self._cached_content

    async def aclose(self) -> None:
        await self._close_active()


@asynccontextmanager
async def guarded_continuation_context(request: Any, factory: Any, validate: Any):
    """Guarded stream/non-stream context with transparent Hub 2.36.0 continuation."""
    validate()
    first_ctx = factory(_guarded_request(request, validate))
    first_resp = await first_ctx.__aenter__()
    proxy = _ContinuationResponse(
        first_ctx, first_resp, original_request=request, factory=factory, validate=validate,
    )
    try:
        yield proxy
    finally:
        await proxy._close_active()
