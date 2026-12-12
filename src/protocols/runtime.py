"""Protocol runtime primitives shared by failover transports.

Phase 9 moves protocol-specific helpers out of the HTTP/WS failover loops while
keeping their legacy behaviour.  This module intentionally contains only pure
selection/encoding/data-shape code: no network I/O, scheduler mutations, or
cooldown writes live here.
"""

from __future__ import annotations

import copy
import json
import math
import re
import time
from dataclasses import dataclass, field
from datetime import timezone
from email.utils import parsedate_to_datetime
from typing import Any, Optional
from urllib.parse import urlparse

import httpcore
import httpx

from .. import blacklist, errors
from ..providers import registry as provider_registry
from ..providers.antigravity_codec import RETRYABLE_REQUEST_FAILURE_CODES
from ..providers.antigravity_errors import parse_antigravity_429
from ..providers.workbuddy_errors import request_rejection_info
from .commit_gate import (
    is_responses_dispatch_commit_event_type,
    is_responses_visible_event_type,
)
from . import errors as protocol_errors
from . import registry as protocol_registry
from .usage import select_openai_chat_usage, select_openai_responses_usage


def toolkit_for_channel(channel) -> dict[str, Any]:
    """Return the legacy protocol toolkit dict for a channel.

    The failover loops still consume the historical dict shape.  The registry
    owns the protocol table, and unknown protocols fail loudly instead of
    silently parsing with the wrong codec.
    """
    proto = getattr(channel, "protocol", "anthropic")
    try:
        return protocol_registry.get_toolkit(proto).as_legacy_dict()
    except KeyError as exc:
        raise ValueError(
            f"no upstream toolkit registered for protocol {proto!r} "
            f"(channel={getattr(channel, 'key', '?')})"
        ) from exc


_ERR_TYPE_ANTHROPIC_TO_OPENAI = {
    errors.ErrType.API: errors.ErrTypeOpenAI.SERVER,
    errors.ErrType.TIMEOUT: errors.ErrTypeOpenAI.TIMEOUT,
    errors.ErrType.RATE_LIMIT: errors.ErrTypeOpenAI.RATE_LIMIT,
    errors.ErrType.INVALID_REQUEST: errors.ErrTypeOpenAI.INVALID_REQUEST,
    errors.ErrType.AUTH: errors.ErrTypeOpenAI.AUTH,
    errors.ErrType.PERMISSION: errors.ErrTypeOpenAI.PERMISSION,
    errors.ErrType.NOT_FOUND: errors.ErrTypeOpenAI.NOT_FOUND,
    errors.ErrType.OVERLOADED: errors.ErrTypeOpenAI.SERVER,
    errors.ErrType.REQUEST_TOO_LARGE: errors.ErrTypeOpenAI.INVALID_REQUEST,
}


def translate_error_type(anth_type: str, ingress: str) -> str:
    if ingress == "anthropic":
        return anth_type
    return _ERR_TYPE_ANTHROPIC_TO_OPENAI.get(anth_type, errors.ErrTypeOpenAI.API)


def sse_error_for_ingress(
    ingress: str,
    anth_err_type: str,
    message: str,
    *,
    code: str | None = None,
    details: dict | None = None,
) -> bytes:
    if ingress == "anthropic":
        if protocol_errors.is_context_length_code_or_message(code, message):
            message = protocol_errors.context_length_error_message_for_claude_code(message)
            code = protocol_errors.CONTEXT_LENGTH_EXCEEDED_CODE
        return errors.sse_error_line(anth_err_type, message, code=code, details=details)
    mapped = translate_error_type(anth_err_type, ingress)
    if ingress == "chat":
        return errors.sse_error_line_chat(mapped, message, code=code, details=details)
    return errors.sse_error_line_responses(mapped, message, code=code, details=details)


def json_error_for_ingress(
    ingress: str,
    status: int,
    anth_err_type: str,
    message: str,
    *,
    code: str | None = None,
    details: dict | None = None,
    headers: dict[str, str] | None = None,
):
    if isinstance(details, dict) and isinstance(details.get("root_cause"), dict) and any(
        str(name).lower() == "x-should-retry" and str(value).strip().lower() == "false"
        for name, value in (headers or {}).items()
    ):
        details = {**details, "root_cause": {
            **details["root_cause"], "retryable": False, "retry_scope": "none",
        }}
    if ingress == "anthropic":
        if protocol_errors.is_context_length_code_or_message(code, message):
            message = protocol_errors.context_length_error_message_for_claude_code(message)
            code = protocol_errors.CONTEXT_LENGTH_EXCEEDED_CODE
        return errors.json_error_response(
            status, anth_err_type, message, code=code, details=details, headers=headers,
        )
    mapped = translate_error_type(anth_err_type, ingress)
    return errors.json_error_openai(
        status, mapped, message, code=code, details=details, headers=headers,
    )


def make_stream_translator(translator_ctx: Optional[dict]):
    """Instantiate the response stream translator described by translator_ctx."""
    translator = _make_stream_translator(translator_ctx)
    if translator is not None and (translator_ctx or {}).get("response_translator") in ("anthropic_to_chat", "anthropic_to_responses"):
        from ..openai.transform.anthropic_compat import StopSequenceStream, stop_sequences
        body = translator_ctx.get("request_body") or {}
        if stop_sequences(body):
            translator = StopSequenceStream(translator, body)
    if translator is not None and (translator_ctx or {}).get("response_translator") == "chat_to_responses":
        from ..openai.transform.chat_stop import ChatStopStream, sequences
        body = translator_ctx.get("request_body") or {}
        if sequences(body):
            translator = ChatStopStream(translator, body)
    if translator is not None and (translator_ctx or {}).get("managed_search_chat_tools"):
        from ..search_tool_stream import ChatToolNames
        return ChatToolNames(translator)
    return translator


def _make_stream_translator(translator_ctx: Optional[dict]):
    if not isinstance(translator_ctx, dict):
        return None
    name = translator_ctx.get("response_translator")
    model = translator_ctx.get("model_for_response") or ""
    if name == "chat_model_alias":
        from .model_alias import ChatModelAliasStream
        return ChatModelAliasStream(model)
    if name == "chat_to_responses":
        from ..openai.transform.stream_r2c import StreamTranslator as _R2C
        return _R2C(
            model=model,
            include_usage=bool(translator_ctx.get("include_usage", False)),
        )
    if name == "responses_to_chat":
        from ..openai.transform.stream_c2r import StreamTranslator as _C2R
        if translator_ctx.get("workbuddy_replay"):
            from ..providers.workbuddy_bridge import ResponsesStream as _C2R
        return _C2R(
            model=model,
            previous_response_id=translator_ctx.get("previous_response_id"),
            api_key_name=translator_ctx.get("api_key_name"),
            channel_key=translator_ctx.get("channel_key"),
            current_input_items=translator_ctx.get("current_input_items"),
        )
    if name == "anthropic_to_chat":
        from ..openai.transform.stream_chat_to_anthropic import StreamTranslator as _C2A
        if translator_ctx.get("workbuddy_replay"):
            from ..providers.workbuddy_bridge import AnthropicStream as _C2A
        return _C2A(model=model, model_override=translator_ctx.get("response_model_override"), request_body=translator_ctx.get("request_body"))
    if name == "anthropic_to_responses":
        from ..openai.transform.stream_responses_to_anthropic import StreamTranslator as _R2A
        return _R2A(
            model=model,
            request_body=translator_ctx.get("request_body"),
            allow_reasoning_bridge=bool(
                translator_ctx.get("antigravity_anthropic_reasoning_bridge")
                or translator_ctx.get("gemini_anthropic_reasoning_bridge")
            ),
        )
    if name == "chat_to_anthropic":
        from ..openai.transform.stream_anthropic_to_chat import StreamTranslator as _A2C
        return _A2C(
            model=model,
            include_usage=bool(translator_ctx.get("include_usage", False)),
        )
    if name == "responses_to_anthropic":
        from ..openai.transform.stream_anthropic_to_responses import StreamTranslator as _A2R
        return _A2R(
            model=model,
            previous_response_id=translator_ctx.get("previous_response_id"),
            api_key_name=translator_ctx.get("api_key_name"),
            channel_key=translator_ctx.get("channel_key"),
            current_input_items=translator_ctx.get("current_input_items"),
            request_body=translator_ctx.get("request_body"),
            namespace_tool_map=translator_ctx.get("namespace_tool_map"),
            allow_unsigned_thinking=bool(translator_ctx.get("allow_unsigned_thinking")),
        )
    return None


def apply_non_stream_response_translator(obj: dict, translator_ctx: dict) -> dict:
    """Translate an upstream non-stream response back to the ingress protocol."""
    if not isinstance(translator_ctx, dict):
        return obj
    name = translator_ctx.get("response_translator")
    from .terminal import non_stream_terminal_error
    upstream_protocol = translator_ctx.get("upstream_protocol") or {
        "chat_model_alias": "openai-chat", "chat_to_responses": "openai-responses",
        "responses_to_chat": "openai-chat", "anthropic_to_chat": "openai-chat",
        "anthropic_to_responses": "openai-responses", "chat_to_anthropic": "anthropic",
        "responses_to_anthropic": "anthropic",
    }.get(name, "")
    terminal_error = non_stream_terminal_error(obj, upstream_protocol, allow_async=not name)
    if terminal_error:
        raise ValueError(terminal_error)
    model = translator_ctx.get("model_for_response") or ""
    if name == "chat_model_alias":
        from .model_alias import chat_response
        return chat_response(obj, model)
    if name == "chat_to_responses":
        from ..openai.transform.chat_to_responses import translate_response as _t
        from ..openai.transform.chat_stop import apply_responses_stop
        return _t(apply_responses_stop(obj, translator_ctx.get("request_body")), model=model)
    if name == "responses_to_chat":
        from ..openai.transform.responses_to_chat import translate_response as _t2
        suffix = []
        if translator_ctx.get("workbuddy_replay"):
            from ..providers.workbuddy_replay import response_item
            msg = ((obj.get("choices") or [{}])[0].get("message") or {})
            item = response_item(msg)
            suffix = [item] if item else []
            obj = {**obj, "choices": [{**c, "message": {k: v for k, v in (c.get("message") or {}).items() if k not in ("reasoning", "reasoning_content")}} for c in obj.get("choices") or []]}
        return _t2(
            obj,
            model=model,
            previous_response_id=translator_ctx.get("previous_response_id"),
            api_key_name=translator_ctx.get("api_key_name"),
            channel_key=translator_ctx.get("channel_key"),
            current_input_items=translator_ctx.get("current_input_items"),
            output_suffix=suffix,
        )
    if name == "anthropic_to_chat":
        from ..openai.transform.anthropic_to_chat import translate_response as _t3
        from ..openai.transform.anthropic_compat import apply_stop_sequences
        result = _t3(obj, model=model)
        if translator_ctx.get("workbuddy_replay"):
            from ..providers.workbuddy_replay import thinking_block
            item = thinking_block(((obj.get("choices") or [{}])[0].get("message") or {}))
            if item:
                result["content"].append(item)
        return apply_stop_sequences(result, translator_ctx.get("request_body"))
    if name == "chat_to_anthropic":
        from ..openai.transform.chat_to_anthropic import translate_response as _t4
        return _t4(obj, model=model)
    if name == "anthropic_to_responses":
        from ..openai.transform.anthropic_to_responses import translate_response as _t5
        return _t5(
            obj,
            model=model,
            request_body=translator_ctx.get("request_body"),
            allow_reasoning_bridge=bool(
                translator_ctx.get("antigravity_anthropic_reasoning_bridge")
                or translator_ctx.get("gemini_anthropic_reasoning_bridge")
            ),
        )
    if name == "responses_to_anthropic":
        from ..openai.transform.responses_to_anthropic import translate_response as _t6
        return _t6(
            obj,
            model=model,
            previous_response_id=translator_ctx.get("previous_response_id"),
            api_key_name=translator_ctx.get("api_key_name"),
            channel_key=translator_ctx.get("channel_key"),
            current_input_items=translator_ctx.get("current_input_items"),
            namespace_tool_map=translator_ctx.get("namespace_tool_map"),
            allow_unsigned_thinking=bool(translator_ctx.get("allow_unsigned_thinking")),
        )
    return obj


@dataclass
class AttemptResult:
    outcome: str
    success: bool = False
    # Narrow upstream account-protection fact; set only by typed OpenAI OAuth call sites.
    openai_oauth_html_403: bool = False
    stream_started: bool = False
    response: Any = None
    http_status: Optional[int] = None
    # Final/terminal upstream route-round timing.  ``connect_ms`` is the business
    # connection metric defined by transport mode (HTTP stream→final headers,
    # HTTP non-stream→request body sent, WS→handshake return), never TCP-only.
    round_id: Optional[str] = None
    connect_ms: Optional[int] = None
    first_byte_ms: Optional[int] = None
    idle_ms: Optional[int] = None
    total_ms: Optional[int] = None
    # Outer channel-attempt elapsed is stored separately and never aliases total_ms.
    attempt_elapsed_ms: Optional[int] = None
    request_upload_ms: Optional[int] = None
    response_headers_wait_ms: Optional[int] = None
    response_body_first_byte_wait_ms: Optional[int] = None
    dns_ms: Optional[int] = None
    tcp_ms: Optional[int] = None
    proxy_tcp_ms: Optional[int] = None
    proxy_tunnel_ms: Optional[int] = None
    tls_ms: Optional[int] = None
    target_tls_ms: Optional[int] = None
    ws_handshake_ms: Optional[int] = None
    error_detail: Optional[str] = None
    error_code: Optional[str] = None
    # Original response-side deadline/semantic facts, shared across retry layers.
    error_advice: Any = None
    retry_after_seconds: Optional[float] = None
    upstream_should_retry: Optional[bool] = None
    # Explicit epoch-millisecond cooldown derived only from an authoritative 429.
    cooldown_until: Optional[int] = None
    usage: dict = field(default_factory=lambda: {
        "input_tokens": 0,
        "output_tokens": 0,
        "cache_creation": 0,
        "cache_read": 0,
    })
    # Independent from token values: an authoritative 0/0 usage is observed,
    # while a missing/malformed usage object is not.
    usage_observed: Optional[bool] = None
    full_response_text: Optional[str] = None
    assistant_response: Optional[dict] = None
    proxy_name: Optional[str] = None
    proxy_bytes_up: int = 0
    proxy_bytes_down: int = 0
    translator_ctx: Optional[dict] = None
    # Captured at the Anthropic HTTP error boundary before status normalization.
    # A semantic 400 synthesized from a 5xx/SSE error must not enable this recovery.
    anthropic_thinking_history_rejected: bool = False
    # Digests of the thinking blocks a block-attributed rejection blamed.
    anthropic_rejected_thinking_keys: frozenset = frozenset()


@dataclass
class PreparedNonStreamResponse:
    obj: dict | None = None
    restored: bytes | None = None
    restored_text: str = ""
    usage: dict = field(default_factory=lambda: {
        "input_tokens": 0,
        "output_tokens": 0,
        "cache_creation": 0,
        "cache_read": 0,
    })
    assistant_msg: dict = field(default_factory=dict)
    error: AttemptResult | None = None
    usage_observed: bool | None = None

    @property
    def ok(self) -> bool:
        return self.error is None and isinstance(self.obj, dict) and self.restored is not None


async def prepare_non_stream_response(
    channel,
    raw: bytes,
    *,
    dynamic_map: Optional[dict],
    connect_ms: int | None,
    total_ms: int,
    translator_ctx: Optional[dict] = None,
) -> PreparedNonStreamResponse:
    """Restore, parse, and classify a non-stream upstream response.

    Provider restoration happens before protocol parsing and before any
    cross-protocol response translator.  Scheduler scoring, DB writes, affinity,
    and response construction intentionally stay in the caller.
    """
    raw_text = bytes(raw).decode("utf-8", errors="replace")
    try:
        restored = await provider_registry.restore_response_bytes(
            channel,
            raw,
            dynamic_map=dynamic_map,
            translator_ctx=translator_ctx,
        )
        tail = await provider_registry.finish_response_bytes(
            channel,
            dynamic_map=dynamic_map,
            translator_ctx=translator_ctx,
        )
        if tail:
            if isinstance(restored, bytes):
                restored = restored + tail
            else:
                restored = str(restored) + tail.decode("utf-8", errors="replace")
    except Exception as exc:
        # Restoration is a downstream presentation concern.  Preserve the
        # exact upstream body so terminal billing can still inspect actual cost,
        # usage, and service tier even when an adapter itself fails.
        return PreparedNonStreamResponse(
            restored_text=raw_text,
            error=AttemptResult(
                outcome="transform_error",
                connect_ms=connect_ms,
                total_ms=total_ms,
                error_detail=f"response restoration failed: {exc}"[:2000],
                full_response_text=raw_text,
                translator_ctx=translator_ctx,
            ),
        )
    restored_text = (
        restored.decode("utf-8", errors="replace")
        if isinstance(restored, bytes)
        else str(restored)
    )

    try:
        obj = json.loads(restored)
    except Exception as exc:
        return PreparedNonStreamResponse(
            restored=restored,
            restored_text=restored_text,
            error=AttemptResult(
                outcome="upstream_malformed",
                connect_ms=connect_ms,
                total_ms=total_ms,
                error_detail=f"non-JSON response: {exc}",
                full_response_text=restored_text,
            ),
        )

    toolkit = toolkit_for_channel(channel)
    from .terminal import non_stream_terminal_error
    protocol = getattr(channel, "protocol", "anthropic")
    terminal_error = non_stream_terminal_error(obj, protocol, allow_async=not (translator_ctx or {}).get("response_translator"))
    if terminal_error:
        return PreparedNonStreamResponse(
            obj=obj if isinstance(obj, dict) else None,
            restored=restored, restored_text=restored_text,
            error=AttemptResult(
                outcome="upstream_malformed", connect_ms=connect_ms, total_ms=total_ms,
                error_detail=terminal_error, full_response_text=restored_text,
                translator_ctx=translator_ctx,
                usage=toolkit["extract_usage_json"](obj) if isinstance(obj, dict) else {},
            ),
        )

    if toolkit["is_upstream_error_json"](obj):
        code, msg = protocol_errors.extract_error_info(obj, fallback="upstream error")
        if protocol_errors.is_context_length_code_or_message(code, msg):
            error_detail = protocol_errors.context_length_error_message_for_claude_code(msg)
        else:
            error_detail = json.dumps(obj.get("error", obj), ensure_ascii=False)[:2000]
        return PreparedNonStreamResponse(
            obj=obj,
            restored=restored,
            restored_text=restored_text,
            error=AttemptResult(
                outcome="upstream_error_json",
                connect_ms=connect_ms,
                total_ms=total_ms,
                error_detail=error_detail[:2000],
                full_response_text=restored_text,
                translator_ctx=translator_ctx,
            ),
        )

    bl_hit = blacklist.match(restored, getattr(channel, "key", ""))
    if bl_hit:
        return PreparedNonStreamResponse(
            obj=obj,
            restored=restored,
            restored_text=restored_text,
            error=AttemptResult(
                outcome="blacklist_hit",
                connect_ms=connect_ms,
                total_ms=total_ms,
                error_detail=f"blacklist: {bl_hit}",
                full_response_text=restored_text,
            ),
        )

    if protocol == "openai-chat":
        selected = select_openai_chat_usage(obj)
    elif protocol in {"openai-responses", "gemini"}:
        selected = select_openai_responses_usage(obj)
    else:
        selected = None
    assistant_msg = {
        "role": obj.get("role", "assistant"),
        "content": obj.get("content") or [],
    }
    return PreparedNonStreamResponse(
        obj=obj,
        restored=restored,
        restored_text=restored_text,
        usage=selected.legacy_dict() if selected is not None else toolkit["extract_usage_json"](obj),
        usage_observed=selected.usage_observed if selected is not None else None,
        assistant_msg=assistant_msg,
    )


OUTCOMES_NO_COOLDOWN = frozenset({
    "success",
    "http_auth_error",
    "transform_error",
    "guard_error",
    "candidate_guard",
    "request_invalid",
    "request_rejected",
    "account_restricted",
    "response_incomplete",
    "client_disconnected",
    "connection_lifecycle",
})


def should_cooldown(outcome: str) -> bool:
    return outcome not in OUTCOMES_NO_COOLDOWN


def should_record_failure(outcome: str) -> bool:
    """Whether an unsuccessful attempt should affect channel health scoring."""
    return outcome not in {
        "candidate_guard", "request_invalid", "request_rejected", "account_restricted",
        "response_incomplete", "client_disconnected", "connection_lifecycle",
    }


_HTTP_NO_RESPONSE_DISCONNECT_DETAIL = (
    "Server disconnected without sending a response."
)


def is_connection_lifecycle_error(
    exc: BaseException | None = None,
    *,
    http_status: int | None = None,
    http_phase: str | None = None,
    ws_close_code: int | None = None,
) -> bool:
    """Identify only typed, verified transport lifecycle outcomes.

    WebSocket close codes are an independent adapter-owned signal.  HTTP is
    deliberately narrower: only a typed httpx/httpcore RemoteProtocolError at
    the pre-header phase with the exact httpcore HTTP/1.1 no-response detail is
    health-neutral.  Protocol/framing errors and generic EOF-like exceptions
    remain transport failures.
    """
    if ws_close_code is not None:
        return int(ws_close_code) in {1000, 1001, 1006}
    if http_status is not None or http_phase != "pre_headers" or exc is None:
        return False

    candidates = (exc, exc.__cause__)
    return any(
        isinstance(candidate, (httpx.RemoteProtocolError, httpcore.RemoteProtocolError))
        and str(candidate) == _HTTP_NO_RESPONSE_DISCONNECT_DETAIL
        for candidate in candidates
        if candidate is not None
    )


_URL_QUERY_SECRET_RE = re.compile(r"(?i)([?&](?:key|api_key|token)=)[^&\s'\"#]+")


def redact_url_secrets(text: str) -> str:
    if not text:
        return text
    return _URL_QUERY_SECRET_RE.sub(r"\1[redacted]", text)


def exception_text(exc: BaseException) -> str:
    """Diagnostic text for a transport exception; never an empty string.

    httpx/httpcore/websockets raise several disconnect errors without a
    message, which otherwise leaves details such as ``"transport: "``.
    """
    raw = str(exc) or type(exc).__name__
    return redact_url_secrets(raw)


def connection_lifecycle_outcome(
    exc: BaseException | None = None,
    *,
    http_status: int | None = None,
    http_phase: str | None = None,
    ws_close_code: int | None = None,
) -> str | None:
    return (
        "connection_lifecycle"
        if is_connection_lifecycle_error(
            exc,
            http_status=http_status,
            http_phase=http_phase,
            ws_close_code=ws_close_code,
        )
        else None
    )


DEFAULT_TRANSIENT_RETRY_DELAYS_S = (0.75, 1.75)
MAX_CONFIGURED_TRANSIENT_RETRIES = 5
MAX_RETRY_AFTER_SECONDS = 60.0


def retry_config(cfg: dict | None) -> dict:
    raw = (cfg if isinstance(cfg, dict) else {}).get("retry") or {}
    return raw if isinstance(raw, dict) else {}


def transient_retry_config(cfg: dict | None) -> dict:
    raw = retry_config(cfg).get("transient") or {}
    return raw if isinstance(raw, dict) else {}


def transient_retry_limit(cfg: dict | None) -> int:
    try:
        value = int(transient_retry_config(cfg).get("maxExtraAttempts", 2))
    except (TypeError, ValueError):
        value = 2
    return max(0, min(value, MAX_CONFIGURED_TRANSIENT_RETRIES))


def transient_retry_allowed(kind: str | None, cfg: dict | None) -> bool:
    if not kind:
        return False
    transient = transient_retry_config(cfg)
    if not bool(transient.get("enabled", True)):
        return False
    event_flags = transient.get("errors") or {}
    if not isinstance(event_flags, dict):
        event_flags = {}
    return bool(event_flags.get(kind, True))


def recovery_retry_allowed(name: str, cfg: dict | None) -> bool:
    recovery = retry_config(cfg).get("recovery") or {}
    if not isinstance(recovery, dict):
        recovery = {}
    return bool(recovery.get(name, True))


def configured_transient_retry_delays(cfg: dict | None) -> tuple[float, ...]:
    raw = transient_retry_config(cfg).get("backoffSeconds", DEFAULT_TRANSIENT_RETRY_DELAYS_S)
    if not isinstance(raw, (list, tuple)):
        raw = DEFAULT_TRANSIENT_RETRY_DELAYS_S
    parsed: list[float] = []
    for value in raw[:MAX_CONFIGURED_TRANSIENT_RETRIES]:
        try:
            number = float(value)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(number):
            continue
        parsed.append(max(0.0, min(number, 60.0)))
    return tuple(parsed) or DEFAULT_TRANSIENT_RETRY_DELAYS_S


def parse_retry_after_seconds(
    value: Any,
    *,
    now_ts: float | None = None,
    max_seconds: float = MAX_RETRY_AFTER_SECONDS,
) -> float | None:
    """Parse delta-seconds or an HTTP-date and clamp it to a safe wait ceiling."""
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        delay = float(text)
    except (TypeError, ValueError):
        try:
            parsed = parsedate_to_datetime(text)
        except (TypeError, ValueError, OverflowError):
            return None
        if parsed is None:
            return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        delay = parsed.timestamp() - (time.time() if now_ts is None else float(now_ts))
    if not math.isfinite(delay):
        return None
    try:
        ceiling = float(max_seconds)
    except (TypeError, ValueError):
        ceiling = MAX_RETRY_AFTER_SECONDS
    if not math.isfinite(ceiling) or ceiling < 0:
        ceiling = MAX_RETRY_AFTER_SECONDS
    return max(0.0, min(delay, ceiling))


def retry_after_cooldown_until(
    value: Any,
    *,
    now_ts: float | None = None,
) -> int | None:
    """Convert a valid bounded Retry-After value to an epoch-ms deadline."""
    base = time.time() if now_ts is None else float(now_ts)
    delay = parse_retry_after_seconds(value, now_ts=base)
    if delay is None:
        return None
    return int((base + delay) * 1000)


_RETRYABLE_TRANSIENT_OUTCOMES = frozenset({
    "http_error",
    "upstream_error_json",
    "stream_upstream_error",
})


def _is_xai_channel(channel: Any) -> bool:
    """Recognize direct xAI API/OAuth channels without guessing from model names."""
    if str(getattr(channel, "provider", "") or "").strip().lower() == "xai":
        return True
    try:
        host = (urlparse(str(getattr(channel, "base_url", "") or "")).hostname or "").lower()
    except Exception:
        return False
    return host == "api.x.ai" or host.endswith(".api.x.ai") or host == "cli-chat-proxy.grok.com"


def _is_openai_channel(channel: Any) -> bool:
    provider = str(getattr(channel, "provider", "") or "").strip().lower()
    if provider == "openai" or str(getattr(channel, "key", "") or "").startswith("oauth:openai:"):
        return True
    return str(getattr(channel, "protocol", "") or "").strip().lower().startswith("openai-")


def _upstream_error_identity(result: AttemptResult) -> tuple[str, str, bool]:
    """Extract exact lower-case (type, code, structured) attempt identity."""
    detail = str(getattr(result, "error_detail", "") or "").strip()
    obj: dict = {}
    structured = False
    start = detail.find("{")
    if start >= 0:
        try:
            parsed = json.loads(detail[start:])
            if isinstance(parsed, dict):
                obj = parsed
                structured = True
        except Exception:
            obj = {}
    error = obj.get("error") if isinstance(obj.get("error"), dict) else obj
    if not isinstance(error, dict):
        error = {}
    error_type = str(error.get("type") or obj.get("type") or "").strip().lower()
    error_code = str(
        getattr(result, "error_code", None)
        or error.get("code")
        or obj.get("code")
        or ""
    ).strip().lower()
    if not error_type and not error_code:
        # Older WS normalization stored ``server_error: message`` rather than JSON.
        match = re.match(r"^([a-z][a-z0-9_]+)\s*:", detail, flags=re.IGNORECASE)
        if match:
            error_type = match.group(1).lower()
    return error_type, error_code, structured


def bounded_account_quota_error(result: AttemptResult, channel: Any = None) -> dict[str, str] | None:
    """Recognize only explicit account/billing exhaustion signals.

    HTTP 402 is authoritative balance exhaustion. Generic 403/429 responses
    deliberately remain unclassified so their existing OAuth refresh and retry
    behaviour is unchanged.
    """
    try:
        status = int(getattr(result, "http_status", None) or 0)
    except (TypeError, ValueError):
        return None
    if str(getattr(channel, "provider", "")) == "workbuddy":
        from ..providers.workbuddy_errors import quota_code
        code = quota_code(result)
        if code:
            return {"classification": "balance_exhausted", "code": code,
                    "message": "WorkBuddy account quota exhausted"}
    if status not in (402, 403, 429):
        return None
    if status == 429 and str(getattr(channel, "provider", "")) == "antigravity":
        signal = parse_antigravity_429(result.full_response_text or result.error_detail)
        if not signal["account_quota_exhausted"]:
            return None
        return {"classification": "quota_exhausted", "code": "INSUFFICIENT_G1_CREDITS_BALANCE",
                "message": str(result.error_detail or "")}
    advice = getattr(result, "error_advice", None)
    if advice is not None and advice.kind in {"usage_limit", "quota"}:
        return {"classification": "quota_exhausted", "code": advice.code,
                "message": str(getattr(result, "error_detail", "") or "")}

    detail = str(getattr(result, "error_detail", "") or "").strip()[:4000]
    error_type, error_code, _ = _upstream_error_identity(result)
    message = detail
    start = detail.find("{")
    if start >= 0:
        try:
            obj = json.loads(detail[start:])
        except Exception:
            obj = None
        if isinstance(obj, dict):
            error_obj = obj.get("error") if isinstance(obj.get("error"), dict) else obj
            if isinstance(error_obj, dict):
                message = str(error_obj.get("message") or obj.get("message") or detail)

    if status == 429:
        unified = (getattr(result, "translator_ctx", None) or {}).get("anthropic_unified_limit")
        if isinstance(unified, dict) and unified.get("status") == "rejected" and not unified.get("is_using_overage"):
            claim = str(unified.get("representative_claim") or "").strip().lower()
            if claim in {
                "five_hour",
                "seven_day",
                "seven_day_overage_included",
                "seven_day_opus",
                "seven_day_sonnet",
            }:
                return {
                    "classification": "quota_exhausted",
                    "code": claim,
                    "message": message,
                }

    low = " ".join((error_type, error_code, message.lower(), detail.lower()))

    matched = status == 402
    if status == 429:
        matched = error_code in {
            "quota_exhausted",
            "QUOTA_EXHAUSTED",
            "insufficient_quota",
            "billing_hard_limit_reached",
            "billing_limit_reached",
            "billing_not_active",
            "credits_exhausted",
            "credit_balance_exhausted",
            "api_key_spend_limit_exceeded",
            "organization_spend_limit_exceeded",
            "project_spend_limit_exceeded",
            "organization_usage_limit_exceeded",
            "usage_limit_reached",
            "INSUFFICIENT_G1_CREDITS_BALANCE",
        } or error_type in {"insufficient_quota", "billing_error"}
        if not matched:
            matched = any(marker in low for marker in (
                "exceeded your current quota",
                "insufficient quota",
                "check your plan and billing details",
                "billing hard limit",
                "billing limit has been reached",
                "out of credits",
                "no credits remaining",
                "not enough credits",
                "credit balance is too low",
                "usage credits are required",
                "quota_exhausted",
                "quota exhausted",
                "insufficient_g1_credits_balance",
                "insufficient g1 credits",
            ))
    elif status == 403:
        matched = error_code in {
            "quota_exhausted",
            "insufficient_quota",
            "billing_hard_limit_reached",
            "billing_limit_reached",
            "billing_not_active",
            "credits_exhausted",
            "credit_balance_exhausted",
        } or error_type in {"insufficient_quota", "billing_error"}
        if not matched:
            matched = any(marker in low for marker in (
                "used all credits",
                "used all your credits",
                "all credits have been used",
                "credits exhausted",
                "monthly spending limit",
                "monthly spend limit",
                "monthly budget has been reached",
            ))
    if not matched:
        return None
    return {
        "classification": "balance_exhausted" if status == 402 else "quota_exhausted",
        "code": error_code or error_type or ("payment_required" if status == 402 else ""),
        "message": message,
    }


def retryable_transient_error_kind(channel: Any, result: AttemptResult) -> str | None:
    """Classify the small allowlist of safe pre-commit same-candidate retries.

    Returned values are config keys under ``retry.transient.errors``.  Generic
    5xx/503 responses deliberately return ``None``.
    """
    if (getattr(result, "success", False) or getattr(result, "stream_started", False)
            or getattr(result, "upstream_should_retry", None) is False):
        return None
    # Already a request fault (no health effect, no alternate account); only
    # the bounded same-candidate replay remains.
    if (getattr(result, "outcome", None) == "request_invalid"
            and str(getattr(channel, "provider", "")) == "antigravity"
            and getattr(result, "error_code", None) in RETRYABLE_REQUEST_FAILURE_CODES):
        return "antigravityToolCallFailure"
    if getattr(result, "outcome", None) not in _RETRYABLE_TRANSIENT_OUTCOMES:
        return None
    if str(getattr(channel, "provider", "")) == "workbuddy":
        from ..providers.workbuddy_errors import quota_code
        if quota_code(result):
            return None
    try:
        status = int(getattr(result, "http_status", None) or 0)
    except (TypeError, ValueError):
        status = 0
    error_type, error_code, structured = _upstream_error_identity(result)
    if _is_openai_channel(channel) and (
        error_code in {"rate_limit_exceeded", "slow_down"}
        or error_type in {"rate_limit_exceeded", "slow_down"}
    ):
        return "openaiRateLimit"

    # Cloud Code RetryInfo below three seconds is explicitly safe for a bounded
    # same-owner retry. Longer delays are handled as model cooldown/quota state.
    if status == 429 and str(getattr(channel, "provider", "")) == "antigravity":
        google = parse_antigravity_429(
            getattr(result, "full_response_text", None) or getattr(result, "error_detail", None)
        )
        delay = google.get("retry_after")
        if (not google.get("quota_exhausted") and
                str(google.get("reason") or "").upper() == "RATE_LIMIT_EXCEEDED" and
                isinstance(delay, (int, float)) and delay < 3):
            return "antigravityRateLimit"
    # xAI's REST 503 is the counterpart of its SDK UNAVAILABLE signal.  Check it
    # before generic OpenAI-compatible ``server_error`` classification.
    if status == 503 and _is_xai_channel(channel):
        return "xaiUnavailable"
    if error_code in {"server_is_overloaded", "policy_capacity_unavailable"} or (
        not structured and error_type in {"server_is_overloaded", "policy_capacity_unavailable"}
    ):
        return "openaiServerOverloaded"
    if status == 529 or error_type == "overloaded_error" or error_code == "overloaded_error":
        return "claudeOverloaded"
    if _is_openai_channel(channel) and (
        error_code == "server_error"
        or (not structured and error_type == "server_error")
    ):
        return "openaiServerError"
    return None


def is_retryable_overload_error(channel: Any, result: AttemptResult) -> bool:
    """Backward-compatible overload predicate (excludes generic OpenAI server_error)."""
    return retryable_transient_error_kind(channel, result) in {
        "openaiServerOverloaded", "claudeOverloaded", "xaiUnavailable",
    }


def is_html_error_document(body: Any) -> bool:
    """Return whether a readable body begins with an HTML document marker.

    Provider/channel identity and HTTP status intentionally stay at call sites.
    Content-Type is deliberately irrelevant: mislabeled JSON must not match and
    HTML remains detectable when the header is absent or wrong.
    """
    if isinstance(body, (bytes, bytearray)):
        try:
            text = bytes(body).decode("utf-8")
        except UnicodeDecodeError:
            return False
    elif isinstance(body, str):
        text = body
    else:
        return False
    prefix = text.lstrip("\ufeff\t\n\r\v\f ").casefold()
    return prefix.startswith("<!doctype html") or prefix.startswith("<html")


def failover_final_http_status(result: Any | None) -> int:
    """HTTP status for the final all-candidates-failed JSON response."""
    outcome = getattr(result, "outcome", None)
    if outcome in (
        "connection_timeout", "upload_timeout", "http_connect_timeout", "pool_timeout",
        "write_timeout", "read_timeout", "transport_timeout",
        "connect_timeout", "first_byte_timeout", "idle_timeout", "total_timeout",
    ):
        return 504
    if outcome in ("connect_error", "transport_error", "connection_lifecycle"):
        return 502
    if outcome == "candidate_guard":
        return int(getattr(result, "http_status", None) or 400)
    return 503


def upstream_ws_http_status_from_attempt(result: Any) -> int:
    """HTTP-style status for OpenAI OAuth Responses upstream WS attempts."""
    http_status = getattr(result, "http_status", None)
    if http_status is not None:
        return int(http_status)
    outcome = getattr(result, "outcome", None)
    if outcome in (
        "connection_timeout", "upload_timeout", "http_connect_timeout", "pool_timeout",
        "write_timeout", "read_timeout", "transport_timeout",
        "connect_timeout", "first_byte_timeout", "idle_timeout", "total_timeout",
    ):
        return 504
    if outcome in ("blacklist_hit", "upstream_error_json", "stream_upstream_error"):
        return 503
    if outcome in (
        "guard_error", "candidate_guard", "request_invalid",
        "request_rejected", "response_incomplete",
    ):
        return 400
    return 502


def responses_ws_http_status_from_attempt(result: Any | None) -> int:
    """HTTP-style status used by the downstream /v1/responses WS ingress."""
    if result is not None and getattr(result, "http_status", None):
        return int(getattr(result, "http_status"))
    outcome = getattr(result, "outcome", None) if result is not None else None
    if outcome in (
        "connection_timeout", "upload_timeout", "http_connect_timeout", "pool_timeout",
        "write_timeout", "read_timeout", "transport_timeout",
        "connect_timeout", "first_byte_timeout", "idle_timeout", "total_timeout",
    ):
        return 504
    if outcome in ("connect_error", "transport_error", "connection_lifecycle", "upstream_closed", "closed_before_first_byte"):
        return 502
    if outcome == "client_disconnected":
        return 499
    if outcome in (
        "guard_error", "candidate_guard", "request_invalid",
        "request_rejected", "response_incomplete",
    ):
        return 400
    return 503


def ws_close_code_for_http_status(status: int) -> int:
    if status == 400:
        return 4400
    if status == 401:
        return 4401
    if status == 403:
        return 4403
    if status == 404:
        return 4404
    if status == 429:
        return 4429
    if status == 504:
        return 4504
    return 4500 if status >= 500 else 4400


def format_responses_ws_error(evt: dict) -> str:
    """Return the legacy human-readable detail for a Responses WS error event."""
    if protocol_errors.is_responses_max_output_incomplete(evt):
        return protocol_errors.responses_max_output_context_error_message(
            protocol_errors.responses_incomplete_reason(evt)
        )
    err = evt.get("error")
    if isinstance(evt.get("response"), dict) and isinstance(evt["response"].get("error"), dict):
        err = evt["response"]["error"]
    if isinstance(err, dict):
        code = err.get("code") or err.get("type") or err.get("error_type")
        message = err.get("message") or err.get("reason") or "upstream websocket error"
        code_s, msg_s = protocol_errors.extract_error_info({"error": err}, fallback="upstream websocket error")
        if protocol_errors.is_context_length_code_or_message(code_s or code, msg_s):
            return protocol_errors.context_length_error_message_for_claude_code(msg_s)
        return f"{code}: {message}" if code and str(code) not in str(message) else str(message)
    message = evt.get("message") or evt.get("reason") or "upstream websocket error"
    code = evt.get("code") or evt.get("error_type") or evt.get("type")
    code_s, msg_s = protocol_errors.extract_error_info(evt, fallback="upstream websocket error")
    if protocol_errors.is_context_length_code_or_message(code_s or code, msg_s):
        return protocol_errors.context_length_error_message_for_claude_code(msg_s)
    return f"{code}: {message}" if code and code != "error" and str(code) not in str(message) else str(message)


def responses_ws_error_detail(data: str | bytes) -> tuple[Optional[int], str]:
    """Extract HTTP-ish status and short detail from a Responses WS error frame."""
    if not isinstance(data, str):
        return None, "upstream websocket error"
    try:
        obj = json.loads(data)
    except Exception:
        return None, data[:2000]
    if not isinstance(obj, dict):
        return None, str(obj)[:2000]

    if protocol_errors.is_responses_max_output_incomplete(obj):
        return None, protocol_errors.responses_max_output_context_error_message(
            protocol_errors.responses_incomplete_reason(obj)
        )

    err: Any = obj.get("error")
    if isinstance(obj.get("response"), dict) and isinstance(obj["response"].get("error"), dict):
        err = obj["response"]["error"]

    status = obj.get("status")
    if isinstance(err, dict):
        status = err.get("status") or status
        detail = format_responses_ws_error(obj)
    else:
        msg = obj.get("message") or obj.get("reason") or json.dumps(obj, ensure_ascii=False)
        detail = str(msg)

    try:
        status_i = int(status) if status is not None else None
    except Exception:
        status_i = None
    return status_i, detail[:2000]


def parse_wrapped_responses_ws_error(text: str) -> Optional[dict]:
    """Parse a top-level Responses WS ``type:error`` frame before accept."""
    try:
        obj = json.loads(text)
    except Exception:
        return None
    if not isinstance(obj, dict) or obj.get("type") != "error":
        return None
    status = obj.get("status") or obj.get("status_code")
    raw_err = obj.get("error")
    err = raw_err if isinstance(raw_err, dict) else obj
    code = err.get("code") or err.get("type") or obj.get("code")
    message = err.get("message") or obj.get("message") or text[:2000]
    return {"status": int(status) if isinstance(status, int) else None, "code": code, "message": message}


def is_retryable_responses_ws_error_before_accept(err: dict) -> bool:
    status = err.get("status")
    code = str(err.get("code") or "")
    if code in {"websocket_connection_limit_reached", "previous_response_not_found"}:
        return True
    return isinstance(status, int) and status in (401, 403, 429, 500, 502, 503, 504)


def is_responses_ws_visible_event_type(event_type: str | None) -> bool:
    return is_responses_visible_event_type(event_type)


def is_responses_ws_dispatch_commit_event_type(event_type: str | None) -> bool:
    return is_responses_dispatch_commit_event_type(event_type)


def is_invalid_encrypted_content_error(error_detail: Optional[str]) -> bool:
    """OpenAI/Codex encrypted_content validation failures are request-scoped."""
    low = str(error_detail or "").lower()
    if not low:
        return False
    return (
        "invalid_encrypted_content" in low
        or ("encrypted content" in low and (
            "could not be verified" in low
            or "could not be decrypted" in low
            or "could not be decrypted or parsed" in low
        ))
    )


_CONTEXT_OVERFLOW_HINT_RE = re.compile(
    r"context.*(?:overflow|too\s+(?:large|long)|exceed|limit|max(?:imum)?|tokens)"
    r"|context window.*(?:exceed|over|limit|max(?:imum)?|requested|sent|tokens)"
    r"|prompt.*(?:too\s+(?:large|long)|exceed|over|limit|max(?:imum)?)"
    r"|(?:request|input).*(?:context|window|length|token).*"
    r"(?:too\s+(?:large|long)|exceed|over|limit|max(?:imum)?)",
    re.IGNORECASE,
)


def _looks_like_rate_limit_or_quota(text: str) -> bool:
    return any(
        marker in text
        for marker in (
            "rate limit",
            "rate_limit",
            "requests per minute",
            "tokens per minute",
            "request per minute",
            "token per minute",
            "quota",
        )
    ) or re.search(r"\b(?:rpm|tpm)\b", text) is not None


def is_context_length_exceeded_error(error_detail: Optional[str]) -> bool:
    """Return True for provider/client errors meaning the prompt is too large."""
    raw = str(error_detail or "")
    low = raw.lower()
    if not low:
        return False

    # Groq and some OpenAI-compatible providers use token wording for TPM/RPM
    # rate limits. Those must remain ordinary upstream/rate-limit failures.
    if _looks_like_rate_limit_or_quota(low):
        return False

    precise_markers = (
        "context_length_exceeded",
        "context_window_exceeded",
        "model_context_window_exceeded",
        "request_too_large",
    )
    if any(marker in low for marker in precise_markers):
        return True

    direct_phrases = (
        "request exceeds the maximum size",
        "context length exceeded",
        "maximum context length",
        "prompt is too long",
        "prompt too long",
        "exceeds model context window",
        "model token limit",
        "exceed context limit",
        "exceeds the model's maximum context",
        "input is too long for this model",
        "input too long for the model",
        "input exceeds the maximum number of tokens",
    )
    if any(phrase in low for phrase in direct_phrases):
        return True

    has_request_size_exceeds = "request size exceeds" in low
    has_context_window = (
        "context window" in low
        or "context length" in low
        or "maximum context length" in low
    )
    if has_request_size_exceeds and has_context_window:
        return True
    if "input length" in low and "exceed" in low and "context" in low:
        return True
    if "max_tokens" in low and "exceed" in low and "context" in low:
        return True
    if "413" in low and "too large" in low:
        return True
    if any(phrase in raw for phrase in ("上下文过长", "上下文超出", "上下文长度超", "超出最大上下文", "请压缩上下文")):
        return True

    return bool(_CONTEXT_OVERFLOW_HINT_RE.search(raw))


def _request_invalid_status(result: AttemptResult) -> int:
    if isinstance(result.http_status, int) and 400 <= result.http_status < 500:
        return int(result.http_status)
    return 400


def _mark_request_invalid(result: AttemptResult, status: int) -> AttemptResult:
    result.outcome = "request_invalid"
    result.http_status = int(status)
    if result.response is None:
        result.stream_started = False
    return result


def _structured_request_invalid_error_info(
    result: AttemptResult,
) -> tuple[str | None, str] | None:
    """Return code/message only for an explicit structured request fault."""
    status = result.http_status
    if status is not None and status not in {200, 400, 409, 413, 422} and status < 500:
        return None
    raw = str(result.error_detail or "").strip()
    start = raw.find("{")
    if start < 0:
        return None
    try:
        payload = json.loads(raw[start:])
    except Exception:
        # Google streaming endpoints may wrap errors in a JSON array: [{"error": {...}}].
        arr_start = raw.find("[")
        if arr_start < 0:
            return None
        try:
            arr = json.loads(raw[arr_start:])
        except Exception:
            return None
        payload = arr[0] if isinstance(arr, list) and arr and isinstance(arr[0], dict) else None
    if not isinstance(payload, dict):
        return None
    return protocol_errors.request_invalid_error_info(payload)


def workbuddy_request_rejection(
    channel,
    *,
    http_status: int | None,
    response_text: str | None = None,
    translator_ctx: dict | None = None,
) -> tuple[str, str] | None:
    """Require provider identity and an explicit request rejection.

    HTTP rejection is scoped to 400. For a successful SSE transport, trust only
    the WorkBuddy decoder's per-attempt observation of that exact error frame.
    Authentication, quota, unknown statuses and other vendors keep their policy.
    """
    if getattr(channel, "provider", None) != "workbuddy":
        return None
    if http_status == 400:
        try:
            payload = json.loads(response_text or "")
        except (ValueError, TypeError):
            return None
        return request_rejection_info(payload)
    if http_status is None or http_status == 200:
        decoder = (translator_ctx or {}).get("workbuddy_stream")
        return getattr(decoder, "request_rejection", None)
    return None


def antigravity_request_failure(
    channel,
    *,
    http_status: int | None,
    translator_ctx: dict | None = None,
) -> tuple[str, str] | None:
    """Trust only this attempt's Gemini/Antigravity decoder, never response text."""
    is_ag = getattr(channel, "provider", None) == "antigravity"
    is_gemini = getattr(channel, "protocol", None) == "gemini"
    if (not is_ag and not is_gemini) or http_status not in (None, 200):
        return None
    ctx = translator_ctx or {}
    decoder = ctx.get("antigravity_stream") if is_ag else ctx.get("gemini_stream")
    return getattr(decoder, "request_failure", None)


def workbuddy_account_restricted(result, channel) -> bool:
    if getattr(channel, "provider", None) != "workbuddy" or result.success:
        return False
    from ..providers.workbuddy_errors import ACCOUNT_RESTRICTED_CODE, error_payload
    if result.http_status == 403:
        try:
            code = error_payload(json.loads(result.full_response_text or "")).get("code")
        except (ValueError, TypeError):
            return False
        return type(code) in (int, str) and str(code) == ACCOUNT_RESTRICTED_CODE
    if result.http_status in (None, 200):
        decoder = (result.translator_ctx or {}).get("workbuddy_stream")
        return getattr(decoder, "account_restricted", False) is True
    return False


def request_invalid_result_if_needed(result: AttemptResult, *, channel=None) -> AttemptResult:
    if workbuddy_account_restricted(result, channel):
        from ..providers.workbuddy_errors import ACCOUNT_RESTRICTED_CODE, ACCOUNT_RESTRICTED_MESSAGE
        result.outcome = "account_restricted"
        result.http_status = 403
        result.error_code = ACCOUNT_RESTRICTED_CODE
        result.error_detail = ACCOUNT_RESTRICTED_MESSAGE
        return result
    if not result.success and not result.stream_started:
        rejection = workbuddy_request_rejection(
            channel, http_status=result.http_status,
            response_text=result.full_response_text,
            translator_ctx=result.translator_ctx,
        )
        if rejection is not None:
            result.error_code, result.error_detail = rejection
            return _mark_request_invalid(result, 400)
        failure = antigravity_request_failure(
            channel, http_status=result.http_status, translator_ctx=result.translator_ctx,
        )
        if failure is not None:
            result.error_code, result.error_detail = failure
            return _mark_request_invalid(result, 400)
    # Candidate-local guards retain their established alternate-candidate path.
    if result.outcome in {"candidate_guard", "guard_error"}:
        return result
    # Authentication, payment, and rate-limit statuses are authoritative and
    # cannot be stolen by generic body markers.
    if result.http_status in {401, 402, 403, 429}:
        return result
    request_error = _structured_request_invalid_error_info(result)
    if request_error is not None:
        result.error_code, result.error_detail = request_error
        if protocol_errors.is_context_length_code_or_message(
            result.error_code, result.error_detail,
        ):
            result.error_code = protocol_errors.CONTEXT_LENGTH_EXCEEDED_CODE
            context_detail = str(result.error_detail or "")
            if protocol_errors.CONTEXT_LENGTH_EXCEEDED_CODE not in context_detail:
                context_detail = (
                    f"{protocol_errors.CONTEXT_LENGTH_EXCEEDED_CODE}: {context_detail}"
                )
            result.error_detail = protocol_errors.context_length_error_message_for_claude_code(
                context_detail,
            )
        elif protocol_errors.is_zhipu_content_policy_code_or_message(
            result.error_code, result.error_detail,
        ):
            result.error_code = protocol_errors.ZHIPU_CONTENT_POLICY_CODE
        return _mark_request_invalid(result, _request_invalid_status(result))
    # Use the same explicit history-error recognizer as the one-shot recovery.
    # Nonstandard Anthropic 400 bodies remain request faults after retry exhaustion,
    # not channel-health failures. Never reclassify a successful/committed attempt.
    if (not result.success and not result.stream_started
            and getattr(channel, "protocol", None) == "anthropic"):
        from ..openai.anthropic_reasoning_replay import is_thinking_rejection
        if is_thinking_rejection(result.http_status, result.error_detail or ""):
            return _mark_request_invalid(result, 400)
    # Text-only compatibility recognizers are limited to status-less and the
    # request-like HTTP statuses accepted above. Status alone is deliberately
    # insufficient: 400/409/413/422 are all used by compatible upstreams for
    # ambiguous channel/state/rate failures. In particular, ordinary 5xx
    # messages never become request faults without an explicit structured marker.
    status = result.http_status
    text_classification_allowed = status is None or status in {200, 400, 409, 413, 422}
    if text_classification_allowed and is_invalid_encrypted_content_error(result.error_detail):
        return _mark_request_invalid(result, _request_invalid_status(result))
    if text_classification_allowed and is_context_length_exceeded_error(result.error_detail):
        return _mark_request_invalid(result, _request_invalid_status(result))
    if text_classification_allowed and protocol_errors.is_zhipu_content_policy_code_or_message(
        result.error_code, result.error_detail,
    ):
        result.error_code = protocol_errors.ZHIPU_CONTENT_POLICY_CODE
        return _mark_request_invalid(result, _request_invalid_status(result))
    return result


def _strip_encrypted_content_items(items: list, *, preserve_anthropic: bool) -> tuple[list, int]:
    """Clean Responses input-like items in an already deep-copied request.

    Only protocol item/content slots are traversed. Tool arguments, schemas,
    provider metadata and arbitrary JSON may use the same keys and type values
    as the protocol; their shape alone does not make them replay state.
    """
    from ..providers.workbuddy_replay import is_carrier
    from ..openai.anthropic_reasoning_replay import is_native_carrier

    out, removed = [], 0
    for item in items:
        if not isinstance(item, dict):
            out.append(item)
            continue
        kind = item.get("type")
        if kind == "encrypted_content":
            removed += 1
            continue
        content_key = None
        if kind == "reasoning":
            carrier = item.get("encrypted_content")
            # Provider-tagged replay is indivisible, including any extensions.
            if is_carrier(carrier) or (preserve_anthropic and is_native_carrier(carrier)):
                out.append(item)
                continue
            if "encrypted_content" in item:
                item.pop("encrypted_content")
                removed += 1
            content_key = "content"
        elif kind == "message" or (kind is None and item.get("role") in ("user", "assistant", "system", "developer")):
            content_key = "content"
        elif kind in ("function_call_output", "custom_tool_call_output"):
            content_key = "output"
        parts = item.get(content_key) if content_key else None
        if isinstance(parts, list):
            kept = [part for part in parts if not (
                isinstance(part, dict) and part.get("type") == "encrypted_content"
            )]
            removed += len(parts) - len(kept)
            item[content_key] = kept
        out.append(item)
    return out, removed


def retry_body_without_encrypted_content(body: dict, *, preserve_anthropic: bool = False) -> tuple[dict, int]:
    """Deep-copy a request and remove ciphertext only at protocol locations.

    Responses input/instructions contain reasoning items and typed content
    blocks. Other request data (including Chat/Anthropic messages, tool inputs
    and schemas) is not a Responses replay container. Reasoning summaries and
    adjacent message/tool items remain portable. WorkBuddy carriers always
    survive; tagged Anthropic carriers survive when requested by routing.
    """
    copied = copy.deepcopy(body)
    removed = 0
    for field in ("input", "instructions"):
        if isinstance(copied.get(field), list):
            copied[field], count = _strip_encrypted_content_items(
                copied[field], preserve_anthropic=preserve_anthropic,
            )
            removed += count
    return copied, removed


def is_context_1m_credit_error(result: AttemptResult, resolved_model: str, body: dict) -> bool:
    """Whether a context-1m entitlement error should retry without context-1m."""
    if result.http_status != 429:
        return False
    if result.outcome not in ("http_error", "upstream_error_json"):
        return False
    if "usage credits are required for long context requests" not in (result.error_detail or "").lower():
        return False
    from ..transform import cc_mimicry
    if not cc_mimicry.model_supports_context_1m(resolved_model):
        return False
    if body.get(cc_mimicry.PARROT_WANTS_CONTEXT_1M_KEY) is True:
        return True
    return cc_mimicry.request_wants_context_1m(
        body,
        downstream_betas=body.get(cc_mimicry.PARROT_DOWNSTREAM_BETAS_KEY),
        original_model=body.get(cc_mimicry.PARROT_ORIGINAL_MODEL_KEY),
        resolved_model=resolved_model,
    )


def retry_body_without_context_1m(body: dict) -> dict:
    from ..transform import cc_mimicry
    retry_body = dict(body)
    retry_body[cc_mimicry.PARROT_WANTS_CONTEXT_1M_KEY] = False
    return retry_body
