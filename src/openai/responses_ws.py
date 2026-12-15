"""OpenAI / Codex Responses WebSocket ingress.

This endpoint is intentionally narrow: it supports the Responses WebSocket
transport used by Codex for model communication. It doesn't implement the
separate audio Realtime API.

Downstream protocol:
  - WebSocket upgrade on /v1/responses
  - Client sends JSON frames shaped like Codex ResponsesWsRequest:
      {"type":"response.create", ...payload...}
      {"type":"response.processed", "response_id":"..."}
  - Server relays upstream Responses event JSON frames back as WebSocket text.

The implementation reuses Parrot's existing OpenAI routing/auth/scheduler stack
as much as possible while keeping the actual transport as a transparent WS relay.
"""

from __future__ import annotations

from src import notifications
from src.model_registry import runtime as model_registry_runtime
from src.notifications import reporting
from src.notifications.events import Effect

import asyncio
from src import drain
import copy
import json
import re
import os
import random
import time
import traceback
import uuid
from dataclasses import dataclass, field
from typing import Any, Optional

import httpx
import websockets
from fastapi import WebSocket
from starlette.websockets import WebSocketDisconnect, WebSocketState

from ..oauth import quota_recovery
from websockets.exceptions import InvalidStatus, InvalidHandshake

from .. import (
    affinity, apikey_guard, apikey_limiter, auth, blacklist, channel_state, concurrency, config, cooldown, fingerprint, local_web_tools,
    log_db, memory_reclaim, model_mapping, model_pricing, model_reroute, model_state, model_validation, network, notifier, oauth_manager, scheduler, scorer, translation, upstream,
)
from ..channel.base import Channel, UpstreamRequest, build_dispatch_metadata
from ..channel.openai_oauth_channel import OpenAIOAuthChannel, _provider_cfg as _openai_oauth_provider_cfg
from . import compaction_owner, turn_queue
from .codex_constants import codex_responses_direct_installation_header
from .codex_identity import (
    ACCOUNT_CONTEXTS_KEY,
    TURN_LEASES_KEY,
    RequestIdentityContext,
    acquire_request_turn_serialization,
    capture_turn_state,
    capture_turn_state_event,
    next_request_identity_context,
    project_snapshot,
    release_request_turn_serialization,
)
from .recovery import capture_error_advice, remaining_retry_delay, rebuild_full_request, WS_RESET_CODES
from .codex_identity_mapper import ProtocolIdentityMap
from ..client_ip import get_client_ip
from ..openai.transform.guard import GuardError, guard_responses_ingress
from ..openai.transform.responses_to_chat import resolve_current_input_items
from ..proxy.connector import SS2022Connector, SOCKS5Connector
from ..providers import registry as provider_registry
from ..channel.gemini_api_channel import GeminiApiChannel
from ..protocols import finalize as finalize_policy
from ..protocols import errors as protocol_errors
from ..protocols.output_repetition import OUTPUT_REPETITION_CODE
from ..protocols.runtime import (
    configured_transient_retry_delays,
    exception_text,
    format_responses_ws_error,
    is_responses_ws_visible_event_type,
    is_html_error_document,
    parse_retry_after_seconds,
    retry_after_cooldown_until,
    recovery_retry_allowed,
    responses_ws_http_status_from_attempt,
    retryable_transient_error_kind,
    transient_retry_allowed,
    transient_retry_limit,
    ws_close_code_for_http_status,
)
from ..transports import (
    BusinessTimeoutError,
    RoundTimeouts,
    WsAttemptTiming,
    await_ws_owned,
    close_proxy_client,
    close_response_context,
    connect_upstream_ws,
    finalize_opened_http_response,
    http_url_to_ws,
    next_nonempty_http_chunk,
    open_response_with_proxy_chain,
    legacy_socks5_connector,
    open_socket_via_ss2022,
    read_next_responses_ws_step,
    read_until_first_responses_ws_visible_event,
    resolve_ws_route_chain,
    wait_ws_round_io,
    WsProxyBytes,
    ws_event_type,
    ws_frame_size,
    ws_route_kwargs,
)
from .handler import (
    _count_msg_tool,
    _maybe_apply_auto_prompt_cache_key,
    _model_never_supported,
    _sanitize_headers,
)
from .responses_ws_runtime import (
    codex_ws_message,
    dump_frame,
    flatten_ws_response_headers,
    identity_expose_frame,
    identity_log_text,
    loads_frame,
    map_ws_create_frame_for_upstream,
    merge_responses_ws_headers,
    order_codex_ws_frame,
    request_body_from_ws_create,
    sync_prompt_cache_key_to_ws_create,
    sync_translated_body_to_ws_create,
)

# Headers used by Codex Responses WS. Identity carriers are re-projected from the
# selected OAuth snapshot below; downstream turn-state is intentionally never
# forwarded because it is scoped to one upstream account and turn.
_FORWARD_CLIENT_HEADERS = {
    "x-codex-beta-features",
    "x-codex-turn-metadata",
    "x-codex-parent-thread-id",
    "x-codex-window-id",
    "x-openai-memgen-request",
    "x-openai-subagent",
    "x-responsesapi-include-timing-metrics",
    "x-client-request-id",
}


_WsProxyBytes = WsProxyBytes


def _native_identity_carriers(obj: dict, websocket: WebSocket) -> dict[str, dict]:
    """Retain native lookup carriers, with isolated logical sessions per lane."""
    carriers = {
        "client_metadata": dict(obj.get("client_metadata") or {})
        if isinstance(obj.get("client_metadata"), dict) else {},
        "headers": {
            str(key): str(value)
            for key, value in websocket.headers.items()
            if str(key).lower() in {
                "session-id", "session_id", "x-codex-turn-metadata",
            }
        },
    }
    if isinstance(websocket, _ResponsesWsLane) and websocket.stream_id is not None:
        # OAuth serializes turns by logical thread. Named lanes must not share
        # that lock/window just because the physical socket has one session-id.
        # This internal lookup anchor is hashed; it is never projected raw.
        carriers["client_metadata"]["session_id"] = websocket.identity_anchor
    return carriers


@dataclass
class _WsAttemptResult:
    ok: bool = False
    connected: bool = False
    # Narrow typed OpenAI OAuth upstream account-protection fact.
    openai_oauth_html_403: bool = False
    closed_after_accept: bool = False
    # Upstream dispatch commitment is distinct from client-visible output.
    dispatch_committed: bool = False
    outcome: str = "transport_error"
    error_detail: str = ""
    error_code: Optional[str] = None
    http_status: Optional[int] = None
    error_advice: Any = None
    retry_after_seconds: Optional[float] = None
    cooldown_until: Optional[int] = None
    round_id: Optional[str] = None
    connect_ms: Optional[int] = None
    first_byte_ms: Optional[int] = None
    idle_ms: Optional[int] = None
    total_ms: Optional[int] = None
    response_completed: bool = False
    request_finalized: bool = False
    usage: dict = field(default_factory=lambda: {
        "input_tokens": 0,
        "output_tokens": 0,
        "cache_creation": 0,
        "cache_read": 0,
    })
    usage_observed: Optional[bool] = None
    response_text: str = ""
    response_signals: model_reroute.ResponseModelSignals | None = None
    http_header_model: str | None = None
    response_id: Optional[str] = None
    output_items: list[dict] = field(default_factory=list)
    proxy_name: Optional[str] = None
    proxy_bytes: _WsProxyBytes = field(default_factory=_WsProxyBytes)
    upstream_protocol: str = "openai-responses"
    upstream_transport: str = "ws"
    translator_ctx: Optional[dict] = None
    quota_trial_failed: bool = False


@dataclass
class _WsTurnCapacity:
    """API Key and channel capacity owned by one active WS response turn."""

    api_key_lease: apikey_limiter.ApiKeyLease | None = None
    channel_key: str = ""
    channel_held: bool = False
    quota_trial: quota_recovery.Trial | None = None

    def claim_quota(self, ch: Channel, model: str, *, generates: bool) -> bool:
        allowed, trial = quota_recovery.route(ch, model, claim=generates)
        if not allowed or (trial is not None and not generates):
            return False
        self.quota_trial = trial
        return True

    def release_channel(self) -> None:
        if not self.channel_held:
            return
        self.channel_held = False
        quota_recovery.release(self.quota_trial)
        self.quota_trial = None
        concurrency.release(self.channel_key)

    async def release_api_key(self) -> None:
        lease = self.api_key_lease
        self.api_key_lease = None
        if lease is not None:
            await lease.release()

    async def release(self) -> None:
        self.release_channel()
        await self.release_api_key()

    async def acquire_api_key(self, api_key_name: str) -> None:
        if self.api_key_lease is not None:
            raise RuntimeError("websocket turn already owns an API Key lease")
        self.api_key_lease = await apikey_limiter.acquire(api_key_name, None)

    async def acquire_channel(
        self, channel: Channel, model: str, *, queue_wait_seconds: float, generates: bool,
    ) -> scheduler.RouteFailure | None:
        if self.channel_held:
            raise RuntimeError("websocket turn already owns a channel slot")
        channel_key = channel_state.effect_key(channel)
        selected = await concurrency.acquire_from_candidates(
            [(channel_key, channel_key)],
            max(0.0, float(queue_wait_seconds)),
        )
        if selected is None:
            return scheduler.queue_failure(queue_wait_seconds)
        self.channel_key = selected[0]
        self.channel_held = True
        if not self.claim_quota(channel, model, generates=generates):
            self.release_channel()
            return scheduler.RouteFailure(503, "upstream_unavailable", "The active upstream channel is no longer available.")
        return None

    async def cleanup_after_attempt(
        self,
        shared_api_key_lease: apikey_limiter.ApiKeyLease | None,
    ) -> None:
        """Release attempt-local ownership while preserving the first-turn lease.

        The handler owns the initial API Key lease across pre-visible failover
        candidates. Any lease reacquired for a later sequential turn belongs to
        this session and must be released if the upstream attempt exits early.
        """

        self.release_channel()
        if self.api_key_lease is not shared_api_key_lease:
            await self.release_api_key()


def _retry_after_from_headers(headers: Any) -> float | None:
    from .recovery import retry_delay
    try:
        raw = headers.get("Retry-After")
    except Exception:
        raw = None
    return retry_delay(raw)


def _attach_ws_retry_after(result: _WsAttemptResult, headers: Any, channel=None) -> _WsAttemptResult:
    return capture_error_advice(result, headers=headers, codex=isinstance(channel, OpenAIOAuthChannel))


def _transient_retry_delay_seconds(
    retry_ordinal: int,
    cfg: dict,
    *,
    retry_after_seconds: float | None = None,
) -> float:
    if retry_after_seconds is not None:
        from .recovery import retry_delay
        parsed = retry_delay(retry_after_seconds)
        if parsed is not None:
            return parsed
    delays = configured_transient_retry_delays(cfg)
    index = min(max(0, int(retry_ordinal)), len(delays) - 1)
    return delays[index] + random.uniform(0.0, 0.25)


async def _wait_for_transient_retry(
    retry_ordinal: int,
    cfg: dict,
    deadline_ts: float,
    *,
    retry_after_seconds: float | None = None,
) -> float | None:
    delay = _transient_retry_delay_seconds(
        retry_ordinal,
        cfg,
        retry_after_seconds=retry_after_seconds,
    )
    if delay > 60 or (deadline_ts > 0 and time.time() + delay >= deadline_ts):
        return None
    await asyncio.sleep(delay)
    return delay


async def _persist_ws_route_round(
    route_attempt_id,
    timing: WsAttemptTiming,
    proxy_bytes: _WsProxyBytes,
    *,
    outcome: str,
    error_detail: str | None = None,
    terminal: bool,
):
    snapshot = (
        timing.finish(outcome, error_detail)
        if terminal
        else timing.snapshot(terminal=False)
    )
    if route_attempt_id is not None:
        try:
            await await_ws_owned(asyncio.to_thread(
                log_db.update_proxy_attempt,
                route_attempt_id,
                started_at=snapshot.started_at,
                connect_ms=snapshot.connection_ms,
                first_byte_ms=snapshot.first_byte_ms,
                idle_ms=snapshot.idle_ms,
                total_ms=snapshot.total_ms,
                ws_handshake_ms=snapshot.ws_handshake_ms,
                ended_at=snapshot.ended_at if terminal else None,
                outcome=outcome,
                error_detail=(error_detail or "")[:4000] if error_detail else None,
                bytes_up=proxy_bytes.up,
                bytes_down=proxy_bytes.down,
            ))
        except Exception:
            pass
    return snapshot


def _apply_ws_snapshot(result: _WsAttemptResult, timing: WsAttemptTiming, *, terminal: bool) -> _WsAttemptResult:
    snapshot = timing.snapshot(terminal=terminal)
    result.round_id = snapshot.round_id
    result.connect_ms = snapshot.connection_ms
    result.first_byte_ms = snapshot.first_byte_ms
    result.idle_ms = snapshot.idle_ms
    result.total_ms = snapshot.total_ms
    return result


def _apply_http_snapshot(result: _WsAttemptResult, opened, *, terminal: bool) -> _WsAttemptResult:
    if opened.timing is None:
        return result
    snapshot = opened.timing.snapshot(terminal=terminal)
    result.round_id = snapshot.round_id
    result.connect_ms = snapshot.connection_ms
    result.first_byte_ms = snapshot.first_byte_ms
    result.idle_ms = snapshot.idle_ms
    result.total_ms = snapshot.total_ms
    return result


def _sync_http_proxy_bytes(result_bytes: _WsProxyBytes, opened) -> None:
    result_bytes.up = int(opened.proxy_bytes.get("up") or 0)
    result_bytes.down = int(opened.proxy_bytes.get("down") or 0)


class _WsTracker:
    """Collect usage/output metadata from upstream WS text frames."""

    def __init__(self, *, normalize_max_output_incomplete: bool = True) -> None:
        self.normalize_max_output_incomplete = normalize_max_output_incomplete
        self.usage = {"input_tokens": 0, "output_tokens": 0, "cache_creation": 0, "cache_read": 0}
        self.usage_observed = False
        self.actual_service_tier: Optional[str] = None
        self.actual_cost_ticks: Optional[int] = None
        self._billing_event_type: Optional[str] = None
        self.response_completed = False
        self.response_incomplete = False
        self.response_id: Optional[str] = None
        self.response_failed = False
        self.request_failed = False
        self.last_event: dict[str, Any] | None = None
        self.response_signals = model_reroute.ResponseModelSignals()
        self.stream_error_message: Optional[str] = None
        self.stream_error_code: Optional[str] = None
        self.response_text_parts: list[str] = []
        self._frames: list[str] = []
        self._output_builder = upstream.ResponsesSSEAssistantBuilder()

    def feed_text(self, text: str) -> None:
        if not text or upstream.output_repetition_error_event(self) is not None:
            return
        self._frames.append(text)
        try:
            evt = json.loads(text)
        except Exception:
            return
        if not isinstance(evt, dict):
            return
        self.last_event = evt
        self.response_signals = model_reroute.merge_response_signals(
            self.response_signals, model_reroute.extract_response_signals(evt),
        )
        typ = str(evt.get("type") or "")
        normalized = model_pricing.normalize_response_billing(evt)
        # Use the canonical envelope walk, not a separate root/response-only
        # gate. Presence is independent of invalid service-tier metadata.
        from ..protocols.usage import openai_envelope_containers
        usage_present = any("usage" in part for part in openai_envelope_containers(evt))
        if normalized.service_tier is not None:
            self.actual_service_tier = normalized.service_tier
        if normalized.actual_cost_ticks is not None:
            self.actual_cost_ticks = normalized.actual_cost_ticks
        if usage_present or normalized.service_tier is not None:
            self._billing_event_type = typ or "response.in_progress"
        if usage_present:
            self.usage_observed = normalized.usage_observed
            self.usage = {
                "input_tokens": normalized.input_tokens,
                "output_tokens": normalized.output_tokens,
                "cache_creation": normalized.cache_creation_tokens,
                "cache_read": normalized.cache_read_tokens,
            } if self.usage_observed else {
                "input_tokens": 0,
                "output_tokens": 0,
                "cache_creation": 0,
                "cache_read": 0,
            }
        if upstream.observe_output_repetition(self, evt):
            return
        self._output_builder.feed((f"event: {typ}\ndata: " + json.dumps(evt, ensure_ascii=False) + "\n\n").encode("utf-8"))
        if typ == "error" or isinstance(evt.get("error"), dict):
            self.response_failed = True
            self.stream_error_message = _format_ws_error(evt)
            self.stream_error_code = protocol_errors.extract_error_info(evt)[0]
            request_failure = protocol_errors.responses_request_failure_info(evt)
            if request_failure is not None:
                self.request_failed = True
                self.stream_error_code, request_message = request_failure
                self.stream_error_message = request_message
            return
        if typ == "response.failed":
            self.response_failed = True
            self.stream_error_message = _format_ws_error(evt)
            self.stream_error_code = protocol_errors.extract_error_info(evt)[0]
            request_failure = protocol_errors.responses_request_failure_info(evt)
            if request_failure is not None:
                self.request_failed = True
                self.stream_error_code, request_message = request_failure
                self.stream_error_message = request_message
        elif typ == "response.incomplete":
            # Output budget exhaustion and filtering are real incomplete results,
            # not success and not an input context-length failure. Keep the old
            # constructor keyword for callers, but never rewrite this evidence.
            self.response_incomplete = True
            reason = protocol_errors.responses_incomplete_reason(evt)
            self.stream_error_message = f"response incomplete: {reason or 'unknown reason'}"
        elif typ == "response.completed":
            self.response_completed = True

        if typ in ("response.completed", "response.failed", "response.incomplete"):
            resp = evt.get("response")
            if isinstance(resp, dict) and isinstance(resp.get("id"), str):
                self.response_id = resp.get("id")

        if typ == "response.output_text.delta":
            delta = evt.get("delta")
            if isinstance(delta, str) and delta:
                self.response_text_parts.append(delta)

    def get_output_items(self) -> list[dict]:
        # Share identity deduplication and stable stream ordering with HTTP/SSE.
        # Terminal snapshots supplement values, never reorder displayed items.
        return self._output_builder.get_output_items()

    def get_full_response(self) -> str:
        return model_pricing.preserve_billing_evidence_tail(
            "\n".join(self._frames),
            usage=self.usage,
            usage_observed=self.usage_observed,
            service_tier=self.actual_service_tier,
            actual_cost_ticks=self.actual_cost_ticks,
            event_type=self._billing_event_type,
        )


# Local ingress budgets, independent of execution/admission capacity. Never
# await queue space in the one socket reader: cancels must remain readable.
_WS_LANE_QUEUE_BYTES = 4 * 1024 * 1024
_WS_CONNECTION_QUEUE_BYTES = 16 * 1024 * 1024


class _WsIngressQueue(asyncio.Queue):
    def __init__(self, lane, maxsize):
        super().__init__(maxsize=maxsize)
        self.lane = lane

    def _put(self, item):
        size = len(json.dumps(item, ensure_ascii=False).encode("utf-8"))
        lane = self.lane
        if (lane.queued_bytes + size > _WS_LANE_QUEUE_BYTES
                or lane.connection.queued_bytes + size > _WS_CONNECTION_QUEUE_BYTES):
            raise asyncio.QueueFull
        # Admission belongs to the queue, not the dispatcher: every accepted
        # create owns its lease even when enqueued by another internal caller.
        is_create = getattr(lane, "creates", None) is self
        work = drain.enter_work() if is_create else None
        try:
            super()._put((size, item, work))
        except BaseException:
            if work is not None:
                work.close()
            raise
        lane.queued_bytes += size
        lane.connection.queued_bytes += size
        if is_create:
            lane.ready.set()

    def _get(self):
        size, item, work = super()._get()
        self.lane.queued_bytes -= size
        self.lane.connection.queued_bytes -= size
        # Create consumers take ownership of the lease together with the frame.
        return (item, work) if work is not None else item

    def clear(self):
        while not self.empty():
            entry = self.get_nowait()
            if getattr(self.lane, "creates", None) is self:
                _frame, work = entry
                work.close()
        if getattr(self.lane, "creates", None) is self:
            self.lane.ready.clear()


class _ResponsesWsLane:
    """One ordered downstream lane, isolated from other upstream sessions.

    The existing session runner remains the owner of routing, accounting,
    transport cleanup and native continuation. Creates and controls have separate
    queues so an active-turn reader can never consume the next queued create.
    """

    def __init__(self, connection, stream_id):
        self.connection = connection
        self.stream_id = stream_id
        self.identity_anchor = str(uuid.uuid4())
        self.headers = connection.websocket.headers
        self.client = connection.websocket.client
        self.scope = getattr(connection.websocket, "scope", {})
        self.application_state = WebSocketState.CONNECTED
        self.queued_bytes = 0
        self.current_work = None
        self.creates = _WsIngressQueue(self, 32)
        self.controls = _WsIngressQueue(self, 64)
        self.acks = _WsIngressQueue(self, 64)
        self.processed_ids = {}
        self.processed_sender = None
        self.ready = asyncio.Event()
        self.task = None
        self.session_task = None
        self.waiting_for_turn = False
        self.epoch = 0
        self.owns_slot = False
        self.terminal_sent = False
        self.dispatched = False
        self.cancel_requested = False
        self.tracker = _WsTracker()
        self.history = None
        self.parent_id = None
        self.parent_owner = None
        self.latest_response_id = None
        self.active_response_id = None

    async def accept(self):
        self.application_state = WebSocketState.CONNECTED

    def release_slot(self):
        if self.current_work is not None:
            self.current_work.close()
            self.current_work = None
        if self.owns_slot:
            self.owns_slot = False
            self.connection.slots.release()
        self.active_response_id = None

    async def receive_create(self):
        self.release_slot()
        await self.ready.wait()
        # Keep queued bytes charged while waiting for an execution slot. Idle
        # lanes must not reserve slots, and slot waiters must not unbudget bodies.
        await self.connection.slots.acquire()
        self.owns_slot = True
        frame, self.current_work = self.creates.get_nowait()
        if self.creates.empty():
            self.ready.clear()
        self.terminal_sent = False
        self.dispatched = False
        self.tracker = _WsTracker()
        frame = copy.deepcopy(frame)
        # stream_id is consumed by this transport. Each upstream connection has
        # only one implicit lane; older WS servers need no multiplexing support.
        frame.pop("stream_id", None)
        previous_id = frame.get("previous_response_id")
        parent = self.connection.history.get(previous_id) if isinstance(previous_id, str) else None
        self.parent_id = previous_id if isinstance(previous_id, str) else None
        self.parent_owner = parent[0] if parent is not None else None
        current = frame.get("input", [])
        if isinstance(current, str):
            current = [{"role": "user", "content": current}]
        self.history = None
        if parent is not None and isinstance(current, list):
            owner, epoch, items = parent
            self.history = copy.deepcopy(items) + copy.deepcopy(current)
            if owner is not self or epoch != self.epoch:
                # Cross-lane fork or an HTTP/reconnected session cannot reuse
                # connection-local upstream state. Replay the *complete* input;
                # request-level instructions are intentionally not inherited.
                frame["input"] = copy.deepcopy(self.history)
                frame.pop("previous_response_id", None)
        elif not frame.get("previous_response_id"):
            self.history = copy.deepcopy(current) if isinstance(current, list) else None
        return {"type": "websocket.receive", "text": _dump_frame(frame)}

    async def receive(self):
        return await self.controls.get()

    async def send_text(self, text):
        obj = _loads_frame(text)
        if isinstance(obj, dict):
            obj = dict(obj)
            obj.pop("stream_id", None)
            if self.stream_id is not None:
                obj["stream_id"] = self.stream_id
            self.tracker.feed_text(_dump_frame(obj))
            response = obj.get("response")
            if isinstance(response, dict) and isinstance(response.get("id"), str):
                self.active_response_id = response["id"]
            typ = obj.get("type")
            if typ in {"response.completed", "response.incomplete", "response.failed", "error"}:
                self.terminal_sent = True
                if self.active_response_id:
                    self.processed_ids[self.active_response_id] = self.epoch
                    while len(self.processed_ids) > 64:
                        self.processed_ids.pop(next(iter(self.processed_ids)))
            if typ in {"response.failed", "error"} and self.parent_owner is self:
                # Failed same-lane continuation invalidates its local parent;
                # a failed fork must leave the source lane's cache untouched.
                self.connection.history.pop(self.parent_id, None)
                if self.latest_response_id == self.parent_id:
                    self.latest_response_id = None
            if typ in {"response.completed", "response.incomplete"}:
                rid = self.tracker.response_id
                if rid and self.history is not None:
                    if self.latest_response_id:
                        self.connection.history.pop(self.latest_response_id, None)
                    self.latest_response_id = rid
                    self.connection.history[rid] = (
                        self, self.epoch,
                        self.history + self.tracker.get_output_items(),
                    )
            text = _dump_frame(obj)
        async with self.connection.send_lock:
            await self.connection.websocket.send_text(text)
        self.connection.activity.set()

    async def send_bytes(self, data):
        await self.send_text(data.decode("utf-8"))

    async def close(self, code=1000, reason=""):
        if self.stream_id is None and set(self.connection.lanes) == {None}:
            # Preserve legacy single-lane close codes (including HTTP bridges).
            await self.connection.websocket.close(code=code, reason=reason)
            self.application_state = WebSocketState.DISCONNECTED
            self.controls.clear()
            self.controls.put_nowait({"type": "websocket.disconnect", "code": code})
            self.connection.activity.set()
            return
        # A lane failure must not close other lanes. Surface pre-terminal close
        # failures as request-scoped errors rather than silently losing a turn.
        if code != 1000 and not self.terminal_sent:
            await _send_request_invalid_error_frame(
                self, reason or "websocket lane closed", code="websocket_lane_closed",
                status=code - 4000 if 4400 <= code <= 4599 else 502,
            )
        self.application_state = WebSocketState.DISCONNECTED
        self.controls.clear()
        self.controls.put_nowait({"type": "websocket.disconnect", "code": code})

    async def _forward_acks(self):
        while True:
            frame = await self.acks.get()
            epoch = self.processed_ids.get(frame.get("response_id"), self.epoch)
            if epoch != self.epoch or self.processed_sender is None:
                continue  # Locally terminated/HTTP sessions have nothing to release.
            try:
                await asyncio.wait_for(self.processed_sender(_dump_frame(frame)), timeout=10)
            except Exception:
                # An ACK never starts work; a retired upstream needs no ACK.
                pass

    def _turn_wait_changed(self, waiting: bool) -> None:
        self.waiting_for_turn = waiting
        self.connection.activity.set()

    async def run(self):
        ack_task = asyncio.create_task(self._forward_acks())
        try:
            while not self.connection.closed:
                await self.ready.wait()
                self.epoch += 1
                self.application_state = WebSocketState.CONNECTED
                self.controls.clear()
                self.processed_sender = None
                self.cancel_requested = False
                with turn_queue.observe_wait(self._turn_wait_changed):
                    self.session_task = asyncio.create_task(_handle_responses_ws_lane(self))
                try:
                    await self.session_task
                    if self.cancel_requested and not self.terminal_sent and not self.connection.closed:
                        await _send_request_invalid_error_frame(
                            self, "Response cancelled by client.", code="response_cancelled",
                        )
                except asyncio.CancelledError:
                    if not self.cancel_requested or self.connection.closed:
                        raise
                    await _send_request_invalid_error_frame(
                        self, "Response cancelled by client.", code="response_cancelled",
                    )
                except Exception:
                    traceback.print_exc()
                    await _send_terminal_error_frame(self, "Internal websocket lane error.", 500)
                finally:
                    self.release_slot()
                    self.session_task = None
                    self.connection.activity.set()
        finally:
            ack_task.cancel()
            await asyncio.gather(ack_task, return_exceptions=True)
            self.release_slot()
            self.creates.clear()
            self.controls.clear()
            self.acks.clear()


class _ResponsesWsConnection:
    """Single reader, bounded active responses, per-lane FIFO and local cache."""

    def __init__(self, websocket, *, auth_context=None):
        self.websocket = websocket
        self.auth_context = auth_context
        self.lanes = {}
        self.history = {}
        self.queued_bytes = 0
        self.slots = asyncio.Semaphore(16)
        self.send_lock = asyncio.Lock()
        self.activity = asyncio.Event()
        self.closed = False

    async def dispatch(self, raw):
        try:
            frame = _loads_frame(raw)
        except Exception:
            frame = None
        key_name = self.auth_context[0] if self.auth_context else None
        sid = frame.get("stream_id") if isinstance(frame, dict) else None
        valid_sid = isinstance(sid, str) and re.fullmatch(r"[A-Za-z0-9_.-]{1,256}", sid) is not None
        control = isinstance(frame, dict) and frame.get("type") in ("response.cancel", "response.processed")
        if key_name and not control:
            # Don't enqueue a new request while blocked. Use a separate error
            # target: a previous in-flight turn must retain its tracker/history.
            block = apikey_guard.restriction(key_name)
            if block is not None:
                await _send_key_restriction(_ResponsesWsLane(self, sid if valid_sid else None), block)
                return
        if not isinstance(frame, dict):
            if key_name:
                await apikey_guard.failure(key_name, "format")
            if not self.lanes:
                await _close_downstream(self.websocket, 4400, "first websocket frame must be a JSON object")
            else:
                await _send_request_invalid_error_frame(
                    _ResponsesWsLane(self, None), "websocket frame must be a JSON object",
                )
            return
        if not self.lanes and frame.get("type") != "response.create":
            if key_name and not control:
                await apikey_guard.failure(key_name, "format")
            if "stream_id" not in frame:
                await _close_downstream(self.websocket, 4400, "first websocket frame must be response.create")
                return
        if "stream_id" in frame and not valid_sid:
            if key_name and frame.get("type") == "response.create":
                model = frame.get("model")
                await apikey_guard.failure(key_name, "parameter", model if isinstance(model, str) else "")
            await _send_request_invalid_error_frame(
                _ResponsesWsLane(self, None), "Invalid stream_id: expected 1–256 letters, numbers, '_', '-' or '.'.",
                code="invalid_stream_id", param="stream_id",
            )
            return
        if frame.get("type") == "response.create":
            if sid not in self.lanes:
                if sid is not None and sum(key is not None for key in self.lanes) >= 32:
                    target = _ResponsesWsLane(self, sid)
                    await _send_request_invalid_error_frame(
                        target, "This connection has reached 32 named streams; reuse a stream_id.",
                        code="websocket_stream_limit_reached", param="stream_id",
                    )
                    return
                lane = self.lanes[sid] = _ResponsesWsLane(self, sid)
                lane.task = asyncio.create_task(lane.run())
            lane = self.lanes[sid]
            try:
                lane.creates.put_nowait(frame)
            except drain.AdmissionClosed:
                await _send_request_invalid_error_frame(
                    _ResponsesWsLane(self, sid), "Parrot is restarting; please retry shortly.",
                    code="server_restarting", status=503)
                return
            except asyncio.QueueFull:
                await _send_request_invalid_error_frame(_ResponsesWsLane(self, sid), "WebSocket pending request budget exceeded.",
                    code="websocket_queue_full", status=429)
                return
            lane.ready.set()
            return
        rid = frame.get("response_id")
        processed = frame.get("type") == "response.processed"
        lane = self.lanes.get(sid)
        if "stream_id" not in frame and rid:
            matches = [value for value in self.lanes.values() if value.active_response_id == rid or (processed and rid in value.processed_ids)]
            lane = matches[0] if len(matches) == 1 else None
        if lane is None or (rid and lane.active_response_id != rid and not (processed and rid in lane.processed_ids)):
            await _send_request_invalid_error_frame(
                _ResponsesWsLane(self, sid), "No matching active response for this control frame.",
                param="response_id" if rid else "stream_id",
            )
            return
        if frame.get("type") == "response.cancel":
            if lane.owns_slot and not lane.terminal_sent and lane.session_task is not None:
                lane.cancel_requested = True
                lane.session_task.cancel()
            else:
                await _send_request_invalid_error_frame(lane, "No response is in progress.", param="type")
            return
        frame.pop("stream_id", None)
        try:
            if processed:
                lane.acks.put_nowait(frame)
            else:
                lane.controls.put_nowait({"type": "websocket.receive", "text": _dump_frame(frame)})
        except asyncio.QueueFull:
            await _send_request_invalid_error_frame(_ResponsesWsLane(self, sid), "WebSocket pending control budget exceeded.",
                code="websocket_queue_full", status=429)

    def _cancel_lanes(self):
        # Fan out before awaiting reader cleanup: a ready persistence worker
        # must not dispatch another upstream turn after the connection cancels.
        self.closed = True
        tasks = [lane.task for lane in self.lanes.values() if lane.task is not None]
        for task in tasks:
            if not task.done() and not task.cancelling():
                task.cancel()
        return tasks

    async def run(self):
        # Reads are connection-owned, never concurrent across lane workers.
        # Re-arm at a turn boundary to apply the between-turn idle timeout.
        reader = None
        try:
            while True:
                if self.websocket.application_state == WebSocketState.DISCONNECTED:
                    return
                if reader is None:
                    reader = asyncio.create_task(self.websocket.receive())
                self.activity.clear()
                activity = asyncio.create_task(self.activity.wait())
                timeout = 30.0 if not self.lanes else float((config.get().get("timeouts") or {}).get("total", 600))
                try:
                    done, _ = await asyncio.wait(
                        {reader, activity}, timeout=timeout, return_when=asyncio.FIRST_COMPLETED,
                    )
                except asyncio.CancelledError:
                    self._cancel_lanes()
                    raise
                finally:
                    activity.cancel()
                    await asyncio.gather(activity, return_exceptions=True)
                if not done:
                    # A contended session has its own deadline and must surface
                    # its error frame before the between-turn idle close.
                    if self.activity.is_set() or any(lane.waiting_for_turn for lane in self.lanes.values()):
                        continue
                    await _close_downstream(
                        self.websocket, 1000 if self.lanes else 4400,
                        "websocket session idle timeout" if self.lanes else "timeout waiting for first websocket frame",
                    )
                    return
                # The receive may complete while the activity waiter is being
                # joined. Never discard that frame when re-arming at a terminal.
                if reader in done or reader.done():
                    msg = reader.result()
                    reader = None
                    if msg.get("type") == "websocket.disconnect":
                        return
                    raw = msg.get("text") if msg.get("text") is not None else msg.get("bytes")
                    if raw is not None:
                        await self.dispatch(raw)
                elif all(not lane.owns_slot or lane.terminal_sent for lane in self.lanes.values()):
                    reader.cancel()
                    await asyncio.gather(reader, return_exceptions=True)
                    reader = None
        except WebSocketDisconnect:
            pass
        finally:
            tasks = self._cancel_lanes()
            if reader is not None:
                reader.cancel()
                tasks.append(reader)

            async def finish_connection():
                await asyncio.gather(*tasks, return_exceptions=True)
                for lane in self.lanes.values():
                    lane.release_slot()
                    lane.creates.clear()
                self.history.clear()

            # Reader exceptions and repeated ASGI cancellation must not let the
            # physical owner return before lane finalizers return their leases.
            await await_ws_owned(finish_connection())


async def _send_key_restriction(websocket: WebSocket, block: apikey_guard.Block) -> None:
    if isinstance(websocket, _ResponsesWsLane):
        # No upstream continuation was attempted: its parent is still valid.
        websocket.parent_owner = None
    await _send_terminal_error_frame(websocket, block.message, block.status,
                                     code=block.code, retry_after=block.retry_after)


async def reject_restricted_connection(websocket: WebSocket, key_name: str) -> bool:
    """Reject an authenticated Responses or Realtime handshake with a full error.

    Closing before accept would turn this into an opaque HTTP 403; a WebSocket
    close reason alone is also too short for the reason and Beijing deadline.
    """
    block = apikey_guard.restriction(key_name)
    if block is None:
        return False
    await websocket.accept()
    await _send_key_restriction(websocket, block)
    await _close_downstream(websocket, 4000 + block.status, block.message)
    return True


async def handle_responses_ws(websocket: WebSocket) -> None:
    """Authenticate once, then multiplex named and implicit default lanes."""
    _key, _models, err = auth.validate(websocket.headers)
    if err:
        await websocket.close(code=4401, reason=_trim_reason(err))
        return
    if await reject_restricted_connection(websocket, _key):
        return
    await websocket.accept()
    await _ResponsesWsConnection(websocket, auth_context=(_key, _models, None)).run()


async def _handle_responses_ws_lane(websocket: WebSocket) -> None:
    """Run the existing routing/transport session for one isolated lane."""

    start_time = time.time()
    start_monotonic = time.monotonic()
    request_id = str(uuid.uuid4())
    accepted = False
    client_ip = _websocket_client_ip(websocket)

    key_name, allowed_models, err = (
        websocket.connection.auth_context
        if isinstance(websocket, _ResponsesWsLane) and websocket.connection.auth_context is not None
        else auth.validate(websocket.headers)
    )
    if err:
        await websocket.close(code=4401, reason=_trim_reason(err))
        return

    # A WebSocket server cannot read data frames until it accepts the upgrade.
    # Auth / protocol checks happen before this point; model-specific validation
    # follows after the first response.create frame.
    await websocket.accept()
    accepted = True

    try:
        first_message = (
            await websocket.receive_create() if isinstance(websocket, _ResponsesWsLane)
            else await asyncio.wait_for(websocket.receive(), timeout=30.0)
        )
    except asyncio.TimeoutError:
        await websocket.close(code=4400, reason="timeout waiting for first websocket frame")
        return
    except WebSocketDisconnect:
        return

    if first_message.get("type") == "websocket.disconnect":
        return
    block = apikey_guard.restriction(key_name)
    if block is not None:  # The frame may have waited in the lane or for a slot.
        await _send_key_restriction(websocket, block)
        return

    if first_message.get("text") is not None:
        first_payload_raw: str | bytes = first_message["text"]
    elif first_message.get("bytes") is not None:
        first_payload_raw = first_message["bytes"]
    else:
        await apikey_guard.failure(key_name, "format")
        await websocket.close(code=4400, reason="first websocket frame must be text or bytes")
        return

    try:
        first_obj = _loads_frame(first_payload_raw)
    except Exception as exc:
        await apikey_guard.failure(key_name, "format")
        await websocket.close(code=4400, reason=_trim_reason(f"invalid json: {exc}"))
        return

    if not isinstance(first_obj, dict):
        await apikey_guard.failure(key_name, "format")
        await websocket.close(code=4400, reason="first websocket frame must be a JSON object")
        return
    if first_obj.get("type") != "response.create":
        await apikey_guard.failure(key_name, "format")
        await websocket.close(code=4400, reason="first websocket frame must be response.create")
        return

    body = _request_body_from_ws_create(first_obj)
    body.pop("_parrot_search_round", None)
    body.pop("_parrot_search_original_tools", None)
    # Native Codex carriers are lookup anchors only. They are retained under an
    # internal key, hashed by the identity resolver, and never forwarded raw.
    body["_codex_native_identity"] = _native_identity_carriers(
        first_obj, websocket
    )

    try:
        body["model"] = model_validation.require_explicit_model(body)
    except model_validation.ExplicitModelError as exc:
        await apikey_guard.failure(key_name, "parameter")
        await websocket.close(code=4400, reason=_trim_reason(exc.message))
        return
    from .. import api_key_policy
    denial = api_key_policy.check(key_name, body["model"], "openai-responses")
    if denial is not None:
        await _send_downstream(websocket, _dump_frame(denial.ws_frame()))
        await _close_downstream(websocket, 4403, "Local model policy denied this request")
        return
    _ingress_line = "openai-responses"
    model_mapping.apply_client_mapping(body, _ingress_line)
    body["_client_visible_model"] = str(body.get("model") or "").strip()

    model = body.get("model")
    if allowed_models and not model_registry_runtime.permits(allowed_models, model):
        await apikey_guard.failure(key_name, "forbidden_model", model)
        await websocket.close(
            code=4403,
            reason=_trim_reason(
                f"model '{model}' is not allowed for this API key "
                f"(allowed: {', '.join(allowed_models) or 'none'})"
            ),
        )
        return

    from .. import search_tool_policy
    # A reconnect must recover managed history/tools before guard and scheduling,
    # just like HTTP ingress and subsequent search turns.
    body = search_tool_policy.restore_replay(body, "responses", key_name)

    try:
        # previous_response_id is native upstream-WS state, independent of
        # Parrot's optional local HTTP response store.
        guard_responses_ingress(body, store_enabled=True)
    except GuardError as ge:
        if ge.param != "previous_response_id":
            await apikey_guard.failure(key_name, "parameter", model)
        await websocket.close(code=_ws_close_code_for_http(ge.status), reason=_trim_reason(ge.message))
        return
    if body.get("background") is True:
        await apikey_guard.failure(key_name, "parameter", model)
        await websocket.close(code=4400, reason=_trim_reason("background async response is not supported on Responses WebSocket"))
        return

    from .. import search_tool_policy
    try:
        search_tool_policy.validate(body)
    except GuardError as exc:
        if exc.code != "search_policy_disabled":
            await apikey_guard.failure(key_name, "parameter", model)
        await _send_request_invalid_error_frame(websocket, exc.message, param=exc.param)
        return

    # WS transport is streaming by definition. Ensure the upstream payload matches
    # Responses WS expectations even if the client omitted stream.
    body["stream"] = True
    body["_api_key_name"] = key_name or ""

    input_items = resolve_current_input_items(body)
    fp_query = fingerprint.fingerprint_query_responses(key_name or "", client_ip, input_items)
    _maybe_apply_auto_prompt_cache_key(
        body,
        fp_query=fp_query,
        api_key_name=key_name or "",
        client_ip=client_ip,
        model=model,
        ingress_protocol="responses",
    )

    msg_count, tool_count = _count_msg_tool(body, "responses")
    reasoning_effort = log_db.extract_reasoning_effort(body, "responses_ws")
    req_headers = _sanitize_headers(dict(websocket.headers))
    fast_mode = log_db.extract_fast_mode(body, "responses_ws", req_headers)
    log_body = {k: v for k, v in body.items() if not (isinstance(k, str) and k.startswith("_"))}

    async def insert_pending():
        await asyncio.to_thread(
            log_db.insert_pending,
            request_id, client_ip, key_name, model, True, msg_count, tool_count,
            req_headers, log_body, fingerprint=fp_query, ingress_protocol="responses_ws",
            reasoning_effort=reasoning_effort,
            fast_mode=fast_mode,
        )

    try:
        result = scheduler.schedule(
            body,
            api_key_name=key_name or "",
            client_ip=client_ip,
            ingress_protocol="responses",
            fp_query=fp_query,
        )
        model_never_supported = _model_never_supported(model) if not result else False
        skip_log = scheduler.skip_no_route_log(model, result, model_never_supported=model_never_supported)
    except Exception:
        await insert_pending()
        raise
    if not skip_log:
        await insert_pending()
    if result.affinity_hit:
        await asyncio.to_thread(log_db.update_pending, request_id, affinity_hit=1)

    if not result:
        kind = scheduler.client_error_kind(result, body, unknown=model_never_supported)
        if kind:
            await apikey_guard.failure(key_name, kind, model)
        failure = scheduler.route_failure(result, model, unknown=model_never_supported)
        if not skip_log:
            await asyncio.to_thread(
                log_db.finish_error, request_id, failure.message, 0,
                http_status=failure.status, affinity_hit=(1 if result.affinity_hit else 0),
                total_ms=None, request_elapsed_ms=int((time.monotonic() - start_monotonic) * 1000),
            )
        if failure.notify:
            print(f"[scheduler] no channels ingress=responses_ws model={model}: {result.exclusion_summary()}")
            notifications.routing_unavailable(ingress="responses_ws", model=model, exclusions=result.exclusions,
                                               api_key_name=key_name, request_id="" if skip_log else request_id)
        await _send_route_failure(websocket, failure)
        return

    try:
        key_lease = await apikey_limiter.acquire(key_name or "", None)
    except apikey_limiter.ApiKeyLimitError as exc:
        await asyncio.to_thread(
            log_db.finish_error, request_id, exc.message, 0,
            http_status=429, affinity_hit=(1 if result.affinity_hit else 0),
            total_ms=None,
            request_elapsed_ms=int((time.monotonic() - start_monotonic) * 1000),
        )
        await websocket.close(code=4429, reason=_trim_reason(exc.message))
        return

    ts = time.strftime("%H:%M:%S", time.localtime(start_time))
    first_list = result.candidates or result.saturated
    chosen = first_list[0][0].key if first_list else "?"
    sat_note = " queued" if (not result.candidates and result.saturated) else ""
    print(f"[{ts}] {client_ip} {key_name} → responses_ws:{model} "
          f"(msgs={msg_count}, tools={tool_count}) "
          f"{'★' if result.affinity_hit else ''}first={chosen}{sat_note}")

    handed_off = False
    try:
        try:
            # The acquired lease owns translation too, including cancellation.
            block = apikey_guard.restriction(key_name)
            if block is not None:
                await _reject_pending_key(websocket, block, request_id, start_monotonic)
                return
            body = await translation.translate_body(body, ingress_protocol="responses", route=result)
            _sync_translated_body_to_ws_create(first_obj, body)
            handed_off = True
            accepted = await _run_ws_failover(
                websocket, first_obj=first_obj,
                schedule_result=result, body=body, request_id=request_id,
                allowed_models=allowed_models,
                api_key_name=key_name or "", client_ip=client_ip,
                start_time=start_time, start_monotonic=start_monotonic,
                fp_query=fp_query, api_key_lease=key_lease,
            )
        except asyncio.CancelledError:
            if not handed_off:
                await await_ws_owned(asyncio.to_thread(
                    log_db.finish_error, request_id, "client disconnected", 0,
                    http_status=499, status="cancelled", total_ms=None,
                    request_elapsed_ms=int((time.monotonic() - start_monotonic) * 1000),
                ))
            raise
        except Exception as exc:
            traceback.print_exc()
            request_elapsed_ms = int((time.monotonic() - start_monotonic) * 1000)
            await asyncio.to_thread(
                log_db.finish_error, request_id, f"unexpected: {exc}", 0,
                http_status=500, total_ms=None,
                request_elapsed_ms=request_elapsed_ms,
                affinity_hit=(1 if result.affinity_hit else 0),
            )
            if not accepted and websocket.application_state != WebSocketState.DISCONNECTED:
                try:
                    await websocket.close(code=4500, reason=_trim_reason(f"internal: {exc}"))
                except Exception:
                    pass
    finally:
        await key_lease.release()


async def _finish_cancelled_before_ws_candidate_transition(
    result: _WsAttemptResult,
    ch: Channel,
    resolved_model: str,
    request_id: str,
    retry_count: int,
    affinity_hit: int,
    start_monotonic: float,
) -> None:
    """Terminalize a request cancelled after its pre-accept attempt returned."""

    if result.request_finalized:
        return
    result.request_finalized = True
    await await_ws_owned(asyncio.to_thread(
        log_db.finish_error,
        request_id,
        "client disconnected",
        retry_count,
        final_channel_key=ch.key,
        final_channel_type=ch.type,
        final_model=resolved_model,
        connect_ms=result.connect_ms,
        first_token_ms=result.first_byte_ms,
        idle_ms=result.idle_ms,
        total_ms=result.total_ms,
        final_round_id=result.round_id,
        request_elapsed_ms=int((time.monotonic() - start_monotonic) * 1000),
        http_status=499,
        response_signals=getattr(result, "response_signals", None),
        http_header_model=getattr(result, "http_header_model", None),
        response_body=result.response_text or None,
        affinity_hit=affinity_hit,
        upstream_protocol=getattr(ch, "protocol", "openai-responses"),
        upstream_transport=result.upstream_transport,
        proxy_name=result.proxy_name,
        proxy_bytes_up=result.proxy_bytes.up,
        proxy_bytes_down=result.proxy_bytes.down,
        status="cancelled",
        usage=result.usage,
        usage_observed=result.usage_observed,
    ))


async def _finish_cancelled_before_ws_attempt_handoff(
    *,
    ch: Channel,
    resolved_model: str,
    request_id: str,
    retry_count: int,
    affinity_hit: int,
    start_monotonic: float,
    attempt_started_monotonic: float,
    attempt_id,
    proxy_name: str | None,
    upstream_transport: str,
) -> None:
    """Settle a WS ingress attempt whose transport owner was not entered yet."""

    result = _WsAttemptResult(
        outcome="cancelled",
        error_detail="cancelled before upstream attempt handoff",
        proxy_name=proxy_name,
        upstream_protocol=getattr(ch, "protocol", "openai-responses"),
        upstream_transport=upstream_transport,
    )
    if attempt_id is not None:
        await asyncio.to_thread(
            log_db.update_retry_attempt,
            attempt_id,
            attempt_elapsed_ms=int(
                (time.monotonic() - attempt_started_monotonic) * 1000
            ),
            ended_at=time.time(),
            outcome="cancelled",
            error_detail="cancelled before upstream attempt handoff",
            proxy_name=proxy_name,
            bytes_up=0,
            bytes_down=0,
            settle=False,
        )
    await _finish_cancelled_before_ws_candidate_transition(
        result,
        ch,
        resolved_model,
        request_id,
        retry_count,
        affinity_hit,
        start_monotonic,
    )


async def _run_ws_failover(
    websocket: WebSocket,
    *,
    first_obj: dict,
    schedule_result,
    body: dict,
    request_id: str,
    api_key_name: str,
    client_ip: str,
    start_time: float,
    start_monotonic: float,
    fp_query: Optional[str],
    allowed_models: list[str] | None = None,
    api_key_lease: apikey_limiter.ApiKeyLease | None = None,
    skip_request_log: bool = False,
) -> bool:
    from .. import search_tool_policy

    def for_candidate(channel, model):
        if isinstance(channel, OpenAIOAuthChannel):
            body.setdefault(TURN_LEASES_KEY, {})
        choice = (getattr(schedule_result, "call_choices", None) or {}).get((channel.key, model))
        candidate = model_registry_runtime.apply(body, choice, "responses")
        if candidate is body:
            return first_obj, body
        # Native WS sends the create frame; the HTTP fallback sends the body.
        frame = dict(first_obj)
        _sync_translated_body_to_ws_create(frame, candidate)
        return frame, candidate

    search_declared = any(search_tool_policy.kind(tool) for tool, _ in search_tool_policy.declarations(body))
    pairs = schedule_result.candidates or schedule_result.saturated
    native_ws = bool(pairs and _responses_ws_upstream_transport(pairs[0][0]) == "ws")
    if body.get("generate") is not False and (search_tool_policy.needs_loop(body) or (search_declared and not native_ws)):
        return await _run_search_ws_session(
            websocket, body=body, schedule_result=schedule_result,
            request_id=request_id, api_key_name=api_key_name, client_ip=client_ip,
            start_time=start_time, start_monotonic=start_monotonic,
            allowed_models=allowed_models, api_key_lease=api_key_lease,
            skip_request_log=skip_request_log,
        )
    cfg = config.get()
    deadline_ts = 0.0  # legacy transport argument; every upstream route owns its round total
    total_timeout_s = float((cfg.get("timeouts") or {}).get("total", 600))
    retry_deadline_ts = start_time + total_timeout_s
    queue_wait_s = float((cfg.get("concurrency") or {}).get("queueWaitSeconds", 30))

    affinity_hit = 1 if schedule_result.affinity_hit else 0
    client_visible_model = str(
        body.get("_client_visible_model") or body.get("model") or ""
    ).strip()
    client_key = getattr(schedule_result, "client_key", None)

    pending = [
        (ch, m) for ch, m in list(schedule_result.candidates)
        if _is_ws_capable_channel(ch)
    ]
    saturated_extras: list[tuple[Channel, str]] = []
    refreshed_once: set[str] = set()
    gemini_auth_tried: dict[str, set[str]] = {}
    gemini_auth_override: dict[str, str] = {}
    transient_limit = transient_retry_limit(cfg)
    transient_retries_used = 0
    retry_count = 0
    attempt_order = 0
    last_result: Optional[_WsAttemptResult] = None
    failed_candidate_statuses: list[int] = []
    local_candidate_error: str | None = None
    local_candidate_param = "max_output_tokens"
    last_ch: Optional[Channel] = None
    last_model: Optional[str] = None
    accepted = websocket.application_state == WebSocketState.CONNECTED

    idx = 0
    while idx < len(pending):
        ch, resolved_model = pending[idx]
        attempt_order += 1
        last_ch, last_model = ch, resolved_model

        acquired = await concurrency.try_acquire(channel_state.effect_key(ch))
        if not acquired:
            saturated_extras.append((ch, resolved_model))
            idx += 1
            continue

        turn_capacity = _WsTurnCapacity(
            api_key_lease=api_key_lease,
            channel_key=channel_state.effect_key(ch),
            channel_held=True,
        )
        attempt_proxy = _pick_non_direct_proxy_name(ch, resolved_model)
        attempt_started_monotonic = time.monotonic()
        attempt_id = None
        attempt_handed_off = False
        upstream_transport = _responses_ws_upstream_transport(ch)
        try:
            async def _record_attempt() -> None:
                nonlocal attempt_id
                attempt_id = await asyncio.to_thread(
                    log_db.record_retry_attempt,
                    request_id, attempt_order, ch.key, ch.type, resolved_model,
                    time.time(), proxy_name=attempt_proxy,
                    upstream_protocol=getattr(ch, "protocol", "openai-responses"),
                    client_visible_model=client_visible_model,
                )

            await await_ws_owned(_record_attempt())
            if attempt_proxy:
                await await_ws_owned(asyncio.to_thread(
                    log_db.update_pending, request_id, proxy_name=attempt_proxy,
                ))

            body["_codex_turn_serialization_required"] = True
            attempt_frame, attempt_body = for_candidate(ch, resolved_model)
            if isinstance(ch, GeminiApiChannel) and ch.key in gemini_auth_override:
                attempt_body = {**attempt_body, "_parrot_gemini_auth_mode": gemini_auth_override[ch.key]}
            attempt_handed_off = True
            result = await _try_ws_channel(
                websocket, first_obj=attempt_frame,
                ch=ch, resolved_model=resolved_model, body=attempt_body,
                allowed_models=allowed_models,
                deadline_ts=deadline_ts, start_time=start_time,
                request_id=request_id, retry_count_so_far=retry_count,
                affinity_hit=affinity_hit, api_key_name=api_key_name,
                client_ip=client_ip, fp_query=fp_query, client_key=client_key,
                retry_attempt_id=attempt_id,
                start_monotonic=start_monotonic,
                attempt_start_monotonic=attempt_started_monotonic,
                turn_capacity=turn_capacity,
            )
            if not result.ok and not result.request_finalized:
                result.quota_trial_failed |= quota_recovery.failed(turn_capacity.quota_trial, ch, resolved_model, result)
        except asyncio.CancelledError:
            if not attempt_handed_off:
                await await_ws_owned(_finish_cancelled_before_ws_attempt_handoff(
                    ch=ch,
                    resolved_model=resolved_model,
                    request_id=request_id,
                    retry_count=retry_count,
                    affinity_hit=affinity_hit,
                    start_monotonic=start_monotonic,
                    attempt_started_monotonic=attempt_started_monotonic,
                    attempt_id=attempt_id,
                    proxy_name=attempt_proxy,
                    upstream_transport=upstream_transport,
                ))
            raise
        finally:
            await turn_capacity.cleanup_after_attempt(api_key_lease)
            release_request_turn_serialization(body)

        if result.proxy_name is None:
            result.proxy_name = attempt_proxy
        last_result = result
        accepted = accepted or result.closed_after_accept or result.ok or result.connected

        try:
            if not result.request_finalized:
                await await_ws_owned(asyncio.to_thread(
                    log_db.update_retry_attempt,
                    attempt_id,
                    final_round_id=result.round_id,
                    connect_ms=result.connect_ms,
                    first_byte_ms=result.first_byte_ms,
                    idle_ms=result.idle_ms,
                    total_ms=result.total_ms,
                    attempt_elapsed_ms=int(
                        (time.monotonic() - attempt_started_monotonic) * 1000
                    ),
                    ended_at=time.time(),
                    outcome=result.outcome,
                    error_detail=(result.error_detail or "")[:4000] if result.error_detail else None,
                    proxy_name=result.proxy_name,
                    bytes_up=result.proxy_bytes.up,
                    bytes_down=result.proxy_bytes.down,
                    response_body=result.response_text or None,
                    usage=result.usage,
                    usage_observed=result.usage_observed,
                ))
        except asyncio.CancelledError:
            await _finish_cancelled_before_ws_candidate_transition(
                result, ch, resolved_model, request_id, retry_count,
                affinity_hit, start_monotonic,
            )
            raise

        if result.outcome == "client_disconnected":
            # Cancellation is request-global. Never dispatch the abandoned
            # response.create to another candidate account.
            if not result.request_finalized:
                await _finalize_ws_attempt_after_accept(
                    result, ch, resolved_model, request_id, retry_count,
                    affinity_hit, start_time, start_monotonic,
                )
                result.request_finalized = True
            return accepted
        if (isinstance(ch, GeminiApiChannel) and result.http_status == 401
                and not result.closed_after_accept
                and result.outcome not in {"guard_error", "candidate_guard"}):
            used_mode = str((result.translator_ctx or {}).get("gemini_auth_mode")
                            or gemini_auth_override.get(ch.key) or ch.active_auth_mode())
            tried = gemini_auth_tried.setdefault(ch.key, set())
            tried.add(used_mode)
            next_mode = ch.next_fallback_auth_mode(tried)
            if next_mode:
                gemini_auth_override[ch.key] = next_mode
                retry_count += 1
                continue
        if result.ok:
            return accepted
        if result.closed_after_accept:
            if not result.request_finalized:
                await _finalize_ws_attempt_after_accept(
                    result, ch, resolved_model, request_id, retry_count,
                    affinity_hit, start_time, start_monotonic,
                )
            return accepted
        if result.outcome == "request_invalid":
            msg = result.error_detail or protocol_errors.responses_max_output_context_error_message()
            if result.http_status == 413:
                await _send_request_invalid_error_frame(
                    websocket, msg, code="message_too_big", status=413,
                )
            else:
                await _send_context_length_error_frame(websocket, msg)
            await _close_downstream(
                websocket,
                _ws_close_code_for_http(int(result.http_status or 400)),
                _trim_reason(msg),
            )
            if not result.request_finalized:
                await _finalize_ws_attempt_after_accept(
                    result, ch, resolved_model, request_id, retry_count,
                    affinity_hit, start_time, start_monotonic,
                )
            return accepted

        from ..failover import apply_antigravity_service_pause
        if apply_antigravity_service_pause(ch, resolved_model, result):
            failed_candidate_statuses.append(403)
            retry_count += 1
            idx += 1
            continue

        if (
            not result.quota_trial_failed
            and recovery_retry_allowed("oauthRefresh", cfg)
            and os.environ.get("PARROT_NO_REFRESH") != "1"
            and ch.type == "oauth"
            and getattr(ch, "provider", "") != "zhipu"
            and (getattr(ch, "provider", "") not in {"workbuddy", "qoder"} or result.http_status == 401)
            and result.http_status in (401, 403)
            and not result.openai_oauth_html_403
            and getattr(getattr(result, "error_advice", None), "kind", "") not in {
                "usage_limit", "quota", "entitlement", "rate_limit",
            }
            and ch.key not in refreshed_once
        ):
            refreshed_once.add(ch.key)
            ak = getattr(ch, "account_key", None) or getattr(ch, "email", "")
            notification_observation = reporting.observation(ak)
            try:
                expected = getattr(ch, "state_key", None)
                observed = (result.translator_ctx or {}).get("oauth_refresh")
                await oauth_manager.force_refresh(ak, **({"expected_state_key": expected} if expected else {}),
                                                  **({"observation": observed} if observed else {}))
                with oauth_manager.account_generation_guard(expected) as current:
                    if not current:
                        raise ValueError("OAuth account generation was deleted")
                print(f"[responses_ws] OAuth 401/403 on {ch.key}, refreshed; retrying same channel")
                retry_count += 1
                continue
            except Exception as exc:
                print(f"[responses_ws] OAuth refresh failed for {ch.key}: {exc}")
                from .. import oauth_refresh_failure
                refresh_error, effect = oauth_refresh_failure.apply(
                    ak, exc, expected_state_key=getattr(ch, "state_key", None), provider=getattr(ch, "provider", ""),
                    observation=(result.translator_ctx or {}).get("oauth_refresh"))
                if effect is not None:
                    reporting.refresh_failed(ak, refresh_error, effect, source="responses_ws", observation=notification_observation)

        transient_kind = retryable_transient_error_kind(ch, result)
        if (
            not result.quota_trial_failed and transient_retries_used < transient_limit
            and transient_retry_allowed(transient_kind, cfg)
        ):
            delay = await _wait_for_transient_retry(
                transient_retries_used,
                cfg,
                retry_deadline_ts,
                retry_after_seconds=remaining_retry_delay(result),
            )
            if delay is not None:
                transient_retries_used += 1
                retry_count += 1
                print(
                    f"[responses_ws] transient {transient_kind} on "
                    f"{ch.key}/{resolved_model}; retrying same channel "
                    f"({transient_retries_used}/{transient_limit}) after {delay:.2f}s"
                )
                continue

        from ..failover import _apply_codex_error_policy
        codex_handled = result.quota_trial_failed or _apply_codex_error_policy(ch, resolved_model, result)

        # Same-candidate OAuth/transient retries reach this point only once, so
        # the terminal aggregate counts actual failed candidates rather than
        # transport rounds. Zero denotes the narrow generic HTML403 marker.
        if result.outcome == "candidate_guard":
            local_candidate_error = result.error_detail
            local_candidate_param = "generate" if result.error_code == "unsupported_generate" else "max_output_tokens"
        else:
            failed_candidate_statuses.append(
                0 if result.openai_oauth_html_403 else _http_status_from_ws_outcome(result)
            )
        if not result.openai_oauth_html_403 and not codex_handled:
            finalize_policy.apply_error_health_effects(
                finalize_policy.error_plan(
                    result.outcome,
                    failure_policy="runtime",
                    http_status=result.http_status,
                ),
                scorer=scorer,
                cooldown=cooldown,
                channel_key=channel_state.effect_key(ch),
                model=resolved_model,
                error_detail=result.error_detail,
                connect_ms=result.connect_ms,
                cooldown_until=(result.cooldown_until if result.http_status == 429 else None),
            )
        retry_count += 1
        idx += 1

    saturated_all = [
        (ch, m) for ch, m in list(schedule_result.saturated)
        if _is_ws_capable_channel(ch)
    ] + saturated_extras
    if saturated_all:
        seen = set()
        deduped: list[tuple[Channel, str]] = []
        for ch, m in saturated_all:
            k = (ch.key, m)
            if k in seen:
                continue
            seen.add(k)
            deduped.append((ch, m))
        saturated_all = deduped
        queue_timeout = queue_wait_s  # queue wait is outside every upstream round
        if queue_timeout > 0:
            acquired = await concurrency.acquire_from_candidates(
                [(channel_state.effect_key(ch), (ch, m)) for ch, m in saturated_all],
                queue_timeout,
            )
            if acquired is not None:
                _ch_key, payload = acquired
                ch, resolved_model = payload  # type: ignore[assignment]
                attempt_order += 1
                last_ch, last_model = ch, resolved_model
                turn_capacity = _WsTurnCapacity(
                    api_key_lease=api_key_lease,
                    channel_key=channel_state.effect_key(ch),
                    channel_held=True,
                )
                attempt_proxy = _pick_non_direct_proxy_name(ch, resolved_model)
                attempt_started_monotonic2 = time.monotonic()
                attempt_id = None
                attempt_handed_off2 = False
                upstream_transport = _responses_ws_upstream_transport(ch)
                try:
                    async def _record_queued_attempt() -> None:
                        nonlocal attempt_id
                        attempt_id = await asyncio.to_thread(
                            log_db.record_retry_attempt,
                            request_id, attempt_order, ch.key, ch.type,
                            resolved_model, time.time(), proxy_name=attempt_proxy,
                            upstream_protocol=getattr(ch, "protocol", "openai-responses"),
                            client_visible_model=client_visible_model,
                        )

                    await await_ws_owned(_record_queued_attempt())
                    body["_codex_turn_serialization_required"] = True
                    attempt_frame, attempt_body = for_candidate(ch, resolved_model)
                    attempt_handed_off2 = True
                    result = await _try_ws_channel(
                        websocket, first_obj=attempt_frame,
                        ch=ch, resolved_model=resolved_model, body=attempt_body,
                        allowed_models=allowed_models,
                        deadline_ts=deadline_ts, start_time=start_time,
                        request_id=request_id, retry_count_so_far=retry_count,
                        affinity_hit=affinity_hit, api_key_name=api_key_name,
                        client_ip=client_ip, fp_query=fp_query, client_key=client_key,
                        retry_attempt_id=attempt_id,
                        start_monotonic=start_monotonic,
                        attempt_start_monotonic=attempt_started_monotonic2,
                        turn_capacity=turn_capacity,
                    )
                    if not result.ok and not result.request_finalized:
                        result.quota_trial_failed |= quota_recovery.failed(turn_capacity.quota_trial, ch, resolved_model, result)
                except asyncio.CancelledError:
                    if not attempt_handed_off2:
                        await await_ws_owned(_finish_cancelled_before_ws_attempt_handoff(
                            ch=ch,
                            resolved_model=resolved_model,
                            request_id=request_id,
                            retry_count=retry_count,
                            affinity_hit=affinity_hit,
                            start_monotonic=start_monotonic,
                            attempt_started_monotonic=attempt_started_monotonic2,
                            attempt_id=attempt_id,
                            proxy_name=attempt_proxy,
                            upstream_transport=upstream_transport,
                        ))
                    raise
                finally:
                    await turn_capacity.cleanup_after_attempt(api_key_lease)
                    release_request_turn_serialization(body)
                if result.proxy_name is None:
                    result.proxy_name = attempt_proxy
                last_result = result
                accepted = accepted or result.closed_after_accept or result.ok or result.connected
                try:
                    if not result.request_finalized:
                        await await_ws_owned(asyncio.to_thread(
                            log_db.update_retry_attempt,
                            attempt_id,
                            final_round_id=result.round_id,
                            connect_ms=result.connect_ms,
                            first_byte_ms=result.first_byte_ms,
                            idle_ms=result.idle_ms,
                            total_ms=result.total_ms,
                            attempt_elapsed_ms=int(
                                (time.monotonic() - attempt_started_monotonic2) * 1000
                            ),
                            ended_at=time.time(),
                            outcome=result.outcome,
                            error_detail=(result.error_detail or "")[:4000] if result.error_detail else None,
                            proxy_name=result.proxy_name,
                            bytes_up=result.proxy_bytes.up,
                            bytes_down=result.proxy_bytes.down,
                            response_body=result.response_text or None,
                            usage=result.usage,
                            usage_observed=result.usage_observed,
                        ))
                except asyncio.CancelledError:
                    await _finish_cancelled_before_ws_candidate_transition(
                        result, ch, resolved_model, request_id, retry_count,
                        affinity_hit, start_monotonic,
                    )
                    raise
                if result.outcome == "client_disconnected":
                    if not result.request_finalized:
                        await _finalize_ws_attempt_after_accept(
                            result, ch, resolved_model, request_id, retry_count,
                            affinity_hit, start_time, start_monotonic,
                        )
                        result.request_finalized = True
                    return accepted
                if result.ok:
                    return accepted
                if result.closed_after_accept:
                    if not result.request_finalized:
                        await _finalize_ws_attempt_after_accept(
                            result, ch, resolved_model, request_id, retry_count,
                            affinity_hit, start_time, start_monotonic,
                        )
                    return accepted
                if result.outcome == "request_invalid":
                    msg = (
                        result.error_detail
                        or protocol_errors.responses_max_output_context_error_message()
                    )
                    if result.http_status == 413:
                        await _send_request_invalid_error_frame(
                            websocket, msg, code="message_too_big", status=413,
                        )
                    else:
                        await _send_context_length_error_frame(websocket, msg)
                    await _close_downstream(
                        websocket,
                        _ws_close_code_for_http(int(result.http_status or 400)),
                        _trim_reason(msg),
                    )
                    if not result.request_finalized:
                        await _finalize_ws_attempt_after_accept(
                            result, ch, resolved_model, request_id, retry_count,
                            affinity_hit, start_time, start_monotonic,
                        )
                    return accepted
                if result.outcome == "candidate_guard":
                    local_candidate_error = result.error_detail
                    local_candidate_param = "generate" if result.error_code == "unsupported_generate" else "max_output_tokens"
                else:
                    failed_candidate_statuses.append(
                        0 if result.openai_oauth_html_403 else _http_status_from_ws_outcome(result)
                    )
                if not result.openai_oauth_html_403:
                    _apply_ws_error_health(result, ch, resolved_model)
                retry_count += 1
        else:
            acquired = None
        if acquired is None:
            failure = scheduler.queue_failure(queue_wait_s)
            if not skip_request_log:
                await asyncio.to_thread(
                    log_db.finish_error, request_id, failure.message, retry_count,
                    http_status=failure.status, affinity_hit=affinity_hit, total_ms=None,
                    request_elapsed_ms=int((time.monotonic() - start_monotonic) * 1000),
                )
            await _send_route_failure(websocket, failure)
            return accepted

    err = (last_result.error_detail if last_result else "no candidates") or "unknown"
    only_local_rejections = local_candidate_error is not None and not failed_candidate_statuses
    http_status = 400 if only_local_rejections else _aggregate_failed_candidate_status(failed_candidate_statuses)
    all_html403 = bool(failed_candidate_statuses) and set(failed_candidate_statuses) == {0}
    downstream_message = (
        "Upstream candidates failed"
        if all_html403
        else _safe_terminal_failure_message(
            http_status, attempted=bool(failed_candidate_statuses),
        )
    )
    if only_local_rejections:
        # The guard's source/outbound suffix belongs only in the private ledger.
        downstream_message = (local_candidate_error or "Request exceeds the effective route token budget").split(" source=", 1)[0]
    if not skip_request_log:
        await asyncio.to_thread(
            log_db.finish_error,
            request_id, err[:4000], retry_count,
            final_channel_key=(last_ch.key if last_ch else None),
            final_channel_type=(last_ch.type if last_ch else None),
            final_model=last_model,
            connect_ms=(last_result.connect_ms if last_result else None),
            first_token_ms=(last_result.first_byte_ms if last_result else None),
            idle_ms=(last_result.idle_ms if last_result else None),
            total_ms=(last_result.total_ms if last_result else None),
            final_round_id=(last_result.round_id if last_result else None),
            request_elapsed_ms=int((time.monotonic() - start_monotonic) * 1000),
            http_status=http_status,
            affinity_hit=affinity_hit,
            response_signals=getattr(last_result, "response_signals", None),
            http_header_model=getattr(last_result, "http_header_model", None),
            response_body=(last_result.response_text or None) if last_result else None,
            usage=(last_result.usage if last_result else None),
            usage_observed=(last_result.usage_observed if last_result else None),
            upstream_protocol=(getattr(last_ch, "protocol", "openai-responses") if last_ch else None),
            upstream_transport=(last_result.upstream_transport if last_result and last_ch is not None else ("ws" if last_ch is not None else None)),
            proxy_name=(last_result.proxy_name if last_result else None),
            proxy_bytes_up=(last_result.proxy_bytes.up if last_result else None),
            proxy_bytes_down=(last_result.proxy_bytes.down if last_result else None),
        )
    if only_local_rejections:
        if "context_length_exceeded" in downstream_message:
            await _send_context_length_error_frame(websocket, downstream_message)
        else:
            await _send_request_invalid_error_frame(
                websocket, downstream_message, param=local_candidate_param,
            )
    else:
        await _send_terminal_error_frame(websocket, downstream_message, http_status)
    await _close_downstream(
        websocket, _ws_close_code_for_http(http_status), downstream_message,
    )
    return accepted


async def _reject_pending_key(websocket, block, request_id, start_monotonic) -> None:
    """Finish a pending request stopped after its API Key queue, before any attempt."""
    await await_ws_owned(asyncio.to_thread(
        log_db.finish_error, request_id, block.message, 0, http_status=block.status,
        total_ms=None, request_elapsed_ms=int((time.monotonic() - start_monotonic) * 1000),
    ))
    await _send_key_restriction(websocket, block)


class _RestrictedTurn(Exception):
    """An unsent create stopped locally, not a failed upstream attempt."""
    outcome = "api_key_restricted"

    def __init__(self, block: apikey_guard.Block):
        self.block = block
        self.status = block.status
        self.code = block.code
        super().__init__(block.message)


def _check_before_dispatch(websocket, key_name: str, *, dispatch: bool = False) -> None:
    # A retry or recovery belongs to the same external request. A later block
    # must not replace the result of a create that already left Parrot.
    lane = isinstance(websocket, _ResponsesWsLane)
    if lane and websocket.dispatched:
        return
    block = apikey_guard.restriction(key_name)
    if block is not None:
        raise _RestrictedTurn(block)
    if dispatch and lane:
        websocket.dispatched = True


async def _stop_waiting_turn(websocket, exc, ch, model, request_id, attempt_id, retry_count,
                             start_monotonic, attempt_start_monotonic, affinity_hit, transport):
    await turn_queue.finish_stopped(
        exc, request_id=request_id, attempt_id=attempt_id, channel=ch, model=model,
        retry_count=retry_count, start_monotonic=start_monotonic,
        attempt_start_monotonic=attempt_start_monotonic, affinity_hit=affinity_hit, transport=transport,
    )
    if isinstance(exc, _RestrictedTurn):
        await _send_key_restriction(websocket, exc.block)
    else:
        await _send_route_failure(websocket, scheduler.RouteFailure(exc.status, exc.code, str(exc)))
    return _WsAttemptResult(
        closed_after_accept=True, request_finalized=True, outcome=exc.outcome,
        error_code=exc.code, error_detail=str(exc), http_status=exc.status, upstream_transport=transport,
    )


async def _try_ws_channel(
    websocket: WebSocket,
    *,
    first_obj: dict,
    ch: Channel,
    resolved_model: str,
    body: dict,
    allowed_models: list[str] | None,
    deadline_ts: float,
    start_time: float,
    request_id: str,
    retry_count_so_far: int,
    affinity_hit: int,
    api_key_name: str,
    client_ip: str,
    fp_query: Optional[str],
    client_key: Optional[str],
    retry_attempt_id,
    start_monotonic: float,
    attempt_start_monotonic: float,
    turn_capacity: _WsTurnCapacity,
) -> _WsAttemptResult:
    ch_proto = getattr(ch, "protocol", "anthropic")
    if ch_proto not in ("openai-responses", "gemini"):
        return _WsAttemptResult(
            outcome="guard_error",
            error_detail="Responses WebSocket requires an openai-responses or gemini upstream channel",
            http_status=400,
            upstream_protocol=ch_proto,
        )

    generates = first_obj.get("generate") is not False and body.get("generate") is not False
    if not turn_capacity.claim_quota(ch, resolved_model, generates=generates):
        return _WsAttemptResult(outcome="candidate_guard", http_status=429,
                                error_detail="OAuth quota pause is still active", upstream_protocol=ch_proto)

    cfg = config.get()
    timeouts = cfg.get("timeouts") or {}
    connect_timeout = int(timeouts.get("connect", 10))
    first_byte_timeout = int(timeouts.get("firstByte", 30))
    idle_timeout = int(timeouts.get("idle", 120))
    queue_wait_s = float((cfg.get("concurrency") or {}).get("queueWaitSeconds", 30))

    if _responses_ws_upstream_transport(ch) == "sse":
        return await _try_sse_channel(
            websocket, first_obj=first_obj, ch=ch, resolved_model=resolved_model, body=body,
            deadline_ts=deadline_ts, start_time=start_time, request_id=request_id,
            retry_count_so_far=retry_count_so_far, affinity_hit=affinity_hit,
            api_key_name=api_key_name, client_ip=client_ip, fp_query=fp_query, client_key=client_key,
            retry_attempt_id=retry_attempt_id,
            start_monotonic=start_monotonic,
            attempt_start_monotonic=attempt_start_monotonic,
            quota_trial=turn_capacity.quota_trial,
        )

    try:
        _check_before_dispatch(websocket, api_key_name)
        upstream_req = await turn_queue.prepare(
            _build_ws_upstream_request(ch, body, resolved_model, websocket=websocket),
            retry_attempt_id, start_monotonic, float(timeouts.get("total", 600)),
        )
    except (turn_queue.AdmissionStopped, _RestrictedTurn) as exc:
        return await _stop_waiting_turn(websocket, exc, ch, resolved_model, request_id, retry_attempt_id,
                                        retry_count_so_far, start_monotonic, attempt_start_monotonic, affinity_hit, "ws")
    except asyncio.CancelledError:
        await await_ws_owned(_finish_cancelled_before_ws_attempt_handoff(
            ch=ch,
            resolved_model=resolved_model,
            request_id=request_id,
            retry_count=retry_count_so_far,
            affinity_hit=affinity_hit,
            start_monotonic=start_monotonic,
            attempt_started_monotonic=attempt_start_monotonic,
            attempt_id=retry_attempt_id,
            proxy_name=None,
            upstream_transport="ws",
        ))
        raise
    except Exception as exc:
        if hasattr(exc, "status") and hasattr(exc, "message"):
            outcome = "candidate_guard" if getattr(exc, "scope", "request") == "candidate" else "guard_error"
            return _WsAttemptResult(
                outcome=outcome,
                error_detail=str(getattr(exc, "message", exc))[:2000],
                http_status=int(getattr(exc, "status", 400)),
                upstream_protocol=ch_proto,
            )
        traceback.print_exc()
        return _WsAttemptResult(
            outcome="transform_error",
            error_detail=f"transform error: {exc}",
            upstream_protocol=ch_proto,
        )

    route_chain = _resolve_ws_route_chain(ch, resolved_model)
    round_timeouts = RoundTimeouts.from_config(timeouts)
    last_error: Optional[_WsAttemptResult] = None
    route_order = 0
    session_result: _WsAttemptResult | None = None
    owns_recovery_attempt = False

    for route_name, connector in route_chain:
        last_error = None
        route_order += 1
        proxy_bytes = _WsProxyBytes()
        proxy_name_used = None if connector is None else route_name
        route_log_name = route_name if connector is not None else "direct"
        route_type = str(getattr(connector, "type", "direct") or "direct")
        round_id = str(uuid.uuid4())
        route_attempt_id = None
        timing = WsAttemptTiming(
            route_type=route_type, round_id=round_id,
            request_id=request_id, proxy_name=route_log_name,
        )
        route_state = {"dispatched": False}
        relay_state: dict[str, Any] = {}
        upstream_ws = None
        try:
            async def _record_route_attempt() -> None:
                nonlocal route_attempt_id
                route_attempt_id = await asyncio.to_thread(
                    log_db.record_proxy_attempt,
                    request_id,
                    retry_attempt_id,
                    route_order,
                    route_log_name,
                    time.time(),
                    round_id=round_id,
                    transport="ws",
                    request_mode="ws",
                )

            try:
                await await_ws_owned(_record_route_attempt())
            except Exception:
                route_attempt_id = None
            _check_before_dispatch(websocket, api_key_name)
            if connector is not None:
                connector.stats.total_attempts += 1
                connector.stats.last_attempt_ts = time.time()
            upstream_ws = await _connect_upstream_ws(
                upstream_req.url,
                headers=upstream_req.headers,
                connector=connector,
                proxy_bytes=proxy_bytes,
                open_timeout=round_timeouts.connection + 0.5,
                timing=timing,
                round_timeouts=round_timeouts,
                **({"reject_redirects": True} if turn_capacity.quota_trial or (upstream_req.translator_ctx or {}).get(
                    "codex_workspace_routed") else {}),
            )
            if not timing.connection_complete:
                timing.mark_handshake_complete()
            open_snapshot = await _persist_ws_route_round(
                route_attempt_id,
                timing,
                proxy_bytes,
                outcome="open",
                terminal=False,
            )
            connect_ms = open_snapshot.connection_ms
            if connector is not None:
                connector.stats.total_successes += 1
                connector.stats.last_success_ts = time.time()
                connector.stats.last_latency_ms = int(connect_ms or 0)
            # Headers from a successful WS upgrade carry quota and per-turn state.
            ws_response = getattr(upstream_ws, "response", None)
            with quota_recovery.bound(turn_capacity.quota_trial):
                _maybe_record_codex_ws_snapshot(ch, ws_response, upstream_req.translator_ctx)
            capture_turn_state(
                upstream_req.translator_ctx,
                getattr(ws_response, "headers", None),
            )

            session_request_id = request_id
            turn_number = 1
            recovered_turns: set[int] = set()
            replay_previous = None
            identity_session: dict[str, Any] = {}
            while True:
                _check_before_dispatch(websocket, api_key_name)
                relay_result = await _relay_ws_session(
                    websocket, upstream_ws,
                    first_obj=first_obj,
                    ch=ch,
                    resolved_model=resolved_model,
                    body=body,
                    request_id=request_id,
                    retry_count_so_far=retry_count_so_far,
                    affinity_hit=affinity_hit,
                    api_key_name=api_key_name,
                    client_ip=client_ip,
                    fp_query=fp_query,
                    client_key=client_key,
                    start_time=start_time,
                    start_monotonic=start_monotonic,
                    attempt_start_monotonic=attempt_start_monotonic,
                    deadline_ts=deadline_ts,
                    connect_ms=connect_ms,
                    first_byte_timeout=first_byte_timeout,
                    idle_timeout=idle_timeout,
                    proxy_name=proxy_name_used,
                    proxy_bytes=proxy_bytes,
                    translator_ctx=upstream_req.translator_ctx,
                    timing=timing,
                    round_timeouts=round_timeouts,
                    route_attempt_id=route_attempt_id,
                    retry_attempt_id=retry_attempt_id,
                    on_dispatch=lambda: route_state.__setitem__("dispatched", True),
                    relay_state=relay_state,
                    close_downstream_on_terminal=False,
                    allow_failover_before_visible=(turn_number == 1),
                    identity_session=identity_session,
                    quota_trial=turn_capacity.quota_trial,
                    wire_url=upstream_req.url,
                )
                if not relay_result.ok and not relay_result.request_finalized:
                    relay_result.quota_trial_failed |= quota_recovery.failed(turn_capacity.quota_trial, ch, resolved_model, relay_result)
                if not timing.terminal:
                    await _persist_ws_route_round(
                        route_attempt_id,
                        timing,
                        proxy_bytes,
                        outcome=relay_result.outcome,
                        error_detail=relay_result.error_detail,
                        terminal=True,
                    )
                _apply_ws_snapshot(relay_result, timing, terminal=True)
                _attach_ws_retry_after(
                    relay_result,
                    getattr(getattr(upstream_ws, "response", None), "headers", None),
                    ch,
                )
                if (relay_result.error_code in WS_RESET_CODES
                        and not relay_result.dispatch_committed
                        and not relay_result.closed_after_accept):
                    full = None
                    if (turn_number not in recovered_turns
                            and not relay_result.quota_trial_failed
                            and recovery_retry_allowed("codexWebsocketRecovery", cfg)):
                        full = rebuild_full_request(body, api_key_name=api_key_name,
                                                    channel_key=ch.key, model=resolved_model,
                                                    previous=replay_previous)
                    if full is not None:
                        recovered_turns.add(turn_number)
                        # The server explicitly rejected this create. Finalize
                        # its attempt, not the logical request; no health penalty.
                        await await_ws_owned(asyncio.to_thread(
                            log_db.update_retry_attempt, retry_attempt_id,
                            final_round_id=relay_result.round_id, ended_at=time.time(),
                            outcome="connection_lifecycle", error_detail=relay_result.error_detail,
                            response_body=relay_result.response_text or None,
                            bytes_up=proxy_bytes.up, bytes_down=proxy_bytes.down, settle=False,
                        ))
                        await upstream_ws.close()
                        release_request_turn_serialization(body)
                        body = full
                        relay_state = {"turn_body": body}
                        first_obj = {key: value for key, value in body.items() if not key.startswith("_")}
                        first_obj["type"] = "response.create"
                        identity_session = {}
                        retry_count_so_far += 1
                        attempt_start_monotonic = time.monotonic()
                        owns_recovery_attempt = True
                        retry_attempt_id = None
                        async def record_recovery_attempt():
                            nonlocal retry_attempt_id
                            retry_attempt_id = await asyncio.to_thread(
                                log_db.record_retry_attempt, request_id, retry_count_so_far + 1,
                                ch.key, ch.type, resolved_model, time.time(), proxy_name=proxy_name_used,
                                upstream_protocol=ch_proto,
                                client_visible_model=str(body.get("_client_visible_model") or body.get("model") or resolved_model),
                            )
                        await await_ws_owned(record_recovery_attempt())
                        proxy_bytes = _WsProxyBytes()
                        round_id = str(uuid.uuid4())
                        timing = WsAttemptTiming(route_type=route_type, round_id=round_id,
                                                 request_id=request_id, proxy_name=route_log_name)
                        route_attempt_id = None
                        async def record_recovery_route():
                            nonlocal route_attempt_id
                            route_attempt_id = await asyncio.to_thread(
                                log_db.record_proxy_attempt, request_id, retry_attempt_id, 1,
                                route_log_name, time.time(), round_id=round_id, transport="ws", request_mode="ws",
                            )
                        await await_ws_owned(record_recovery_route())
                        route_state = {"dispatched": False}
                        relay_state = {"turn_body": body}
                        upstream_req = await turn_queue.prepare(
                            _build_ws_upstream_request(ch, body, resolved_model, websocket=websocket),
                            retry_attempt_id, start_monotonic, round_timeouts.total,
                        )
                        upstream_ws = await _connect_upstream_ws(
                            upstream_req.url, headers=upstream_req.headers, connector=connector,
                            proxy_bytes=proxy_bytes, open_timeout=round_timeouts.connection + 0.5,
                            timing=timing, round_timeouts=round_timeouts,
                            **({"reject_redirects": True} if turn_capacity.quota_trial or (upstream_req.translator_ctx or {}).get("codex_workspace_routed") else {}),
                        )
                        if not timing.connection_complete:
                            timing.mark_handshake_complete()
                        connect_ms = timing.snapshot().connection_ms
                        ws_response = getattr(upstream_ws, "response", None)
                        with quota_recovery.bound(turn_capacity.quota_trial):
                            _maybe_record_codex_ws_snapshot(ch, ws_response, upstream_req.translator_ctx)
                        capture_turn_state(upstream_req.translator_ctx, getattr(ws_response, "headers", None))
                        continue
                    # An opaque/expired history anchor belongs to the caller.
                    # Preserve the precise error rather than dispatching it on
                    # another account or pretending a missing prefix is empty.
                    await _send_request_invalid_error_frame(
                        websocket, relay_result.error_detail, code=relay_result.error_code,
                        status=int(relay_result.http_status or 400),
                    )
                    relay_result.closed_after_accept = True
                    await await_ws_owned(asyncio.to_thread(
                        log_db.update_retry_attempt, retry_attempt_id,
                        final_round_id=relay_result.round_id, ended_at=time.time(),
                        outcome="connection_lifecycle", error_detail=relay_result.error_detail,
                        response_body=relay_result.response_text or None,
                        bytes_up=proxy_bytes.up, bytes_down=proxy_bytes.down, settle=False,
                    ))
                    await _finalize_ws_attempt_after_accept(
                        relay_result, ch, resolved_model, request_id, retry_count_so_far,
                        affinity_hit, start_time, start_monotonic,
                    )
                    relay_result.request_finalized = True
                    await _close_downstream(websocket, 1000, "")
                    return session_result or relay_result
                if session_result is None and relay_result.request_finalized:
                    session_result = relay_result
                if relay_result.request_finalized:
                    # A completed/failed turn no longer counts as in flight while
                    # the persistent socket waits for another response.create.
                    await turn_capacity.release()
                can_continue = bool(
                    relay_result.request_finalized
                    and relay_result.error_code != OUTPUT_REPETITION_CODE
                    and (
                        relay_result.ok
                        or relay_result.outcome in {
                            "stream_upstream_error", "upstream_error_json",
                            "request_invalid", "request_rejected",
                            "response_incomplete",
                        }
                    )
                )
                if not can_continue:
                    if session_result is not None and relay_result is not session_result:
                        if not relay_result.request_finalized:
                            await _finalize_ws_attempt_after_accept(
                                relay_result,
                                ch,
                                resolved_model,
                                request_id,
                                retry_count_so_far,
                                affinity_hit,
                                start_time,
                                start_monotonic,
                            )
                            relay_result.request_finalized = True
                            await _close_downstream(
                                websocket,
                                _ws_close_code_for_http(
                                    _http_status_from_ws_outcome(relay_result)
                                ),
                                _trim_reason(
                                    relay_result.error_detail
                                    or relay_result.outcome
                                ),
                            )
                        return session_result
                    if relay_result.ok or relay_result.closed_after_accept:
                        return relay_result
                    last_error = relay_result
                    break

                if relay_result.ok and relay_result.response_id:
                    full = rebuild_full_request(body, api_key_name=api_key_name,
                                                channel_key=ch.key, model=resolved_model,
                                                previous=replay_previous)
                    replay_previous = (relay_result.response_id, full, relay_result.output_items) if full is not None else None
                from .. import search_tool_policy
                if relay_result.ok and relay_result.response_id:
                    replay_body = search_tool_policy.restore_replay(body, "responses", api_key_name)
                    replay_body = dict(replay_body)
                    search_tool_policy._append(replay_body, {"output": relay_result.output_items}, [], "responses")
                    search_tool_policy._remember(replay_body, "responses", api_key_name, [relay_result.response_id])

                while True:
                    next_turn = await _receive_next_response_create(
                        websocket,
                        channel=ch,
                        allowed_models=allowed_models,
                        api_key_name=api_key_name,
                        client_ip=client_ip,
                        # Between turns there is no in-flight response; use the
                        # round total budget rather than the much shorter
                        # streaming idle timer.
                        session_idle_timeout=round_timeouts.total,
                    )
                    if next_turn is None:
                        return session_result or relay_result
                    first_obj, body, fp_query = next_turn
                    if body.get("generate") is not False and search_tool_policy.needs_loop(body):
                        # Prior turn capacity is already released. Move this
                        # new search turn to the common runner; do not send an
                        # internally compiled function down the native relay.
                        body = search_tool_policy.restore_replay(body, "responses", api_key_name)
                        new_id, new_time, new_mono = str(uuid.uuid4()), time.time(), time.monotonic()
                        route, skip_log = await _schedule_search_turn(
                            websocket, body, new_id, api_key_name, client_ip, fp_query,
                        )
                        await _run_search_ws_session(websocket, body=body, schedule_result=route,
                            request_id=new_id, api_key_name=api_key_name, client_ip=client_ip,
                            start_time=new_time, start_monotonic=new_mono, allowed_models=allowed_models,
                            skip_request_log=skip_log)
                        return session_result or relay_result
                    requested_model = str(body.get("model") or "")
                    registry_choice = None
                    unified = model_registry_runtime.current() is not None
                    if unified:
                        registry_choice = model_registry_runtime.route_on(
                            ch, requested_model, body, "responses", api_key_name)
                        next_resolved_model = registry_choice.offer.wire if registry_choice else None
                    else:
                        next_resolved_model = ch.supports_model(requested_model)
                        if next_resolved_model:
                            registry_choice, rejection = model_registry_runtime.legacy_choice(ch, next_resolved_model, body, "responses")
                            if rejection:
                                await _record_active_model_rejection(body, api_key_name, client_ip, fp_query)
                                await _send_request_invalid_error_frame(websocket, rejection, param="reasoning.effort")
                                continue
                    try:
                        route_names = {
                            name for name, _ in _resolve_ws_route_chain(
                                ch, next_resolved_model,
                            )
                        } if next_resolved_model is not None else set()
                    except Exception:
                        route_names = set()
                    if (
                        next_resolved_model is not None
                        and bool(getattr(ch, "enabled", True))
                        and (unified
                             or all(model_state.is_global_enabled(model, source_key=ch.key)
                                    and model_state.is_source_enabled(ch.key, model)
                                    for model in model_mapping.request_model_names(body, next_resolved_model)))
                        and route_name in route_names
                    ):
                        resolved_model = next_resolved_model
                        if registry_choice is not None:
                            body = model_registry_runtime.apply(body, registry_choice, "responses")
                        break
                    if next_resolved_model is None:
                        await _record_active_model_rejection(body, api_key_name, client_ip, fp_query)
                    await _send_request_invalid_error_frame(
                        websocket,
                        f"model '{requested_model}' is not available on "
                        "the active upstream websocket route",
                        param="model",
                    )

                next_turn_start_time = time.time()
                next_turn_start_monotonic = time.monotonic()
                msg_count, tool_count = _count_msg_tool(body, "responses")
                req_headers = _sanitize_headers(dict(websocket.headers))
                log_body = {
                    key: value for key, value in body.items()
                    if not (isinstance(key, str) and key.startswith("_"))
                }
                reasoning_effort = log_db.extract_reasoning_effort(
                    body, "responses_ws",
                )
                fast_mode = log_db.extract_fast_mode(
                    body, "responses_ws", req_headers,
                )

                try:
                    await turn_capacity.acquire_api_key(api_key_name)
                except apikey_limiter.ApiKeyLimitError as exc:
                    await _close_downstream(
                        websocket, 4429, _trim_reason(exc.message),
                    )
                    return session_result or relay_result

                block = apikey_guard.restriction(api_key_name)
                if block is not None:
                    await turn_capacity.release_api_key()
                    await _send_key_restriction(websocket, block)
                    return session_result or relay_result

                # Translation is request-scoped, not connection-scoped. Apply it
                # after the active route is known for every sequential create.
                body = await translation.translate_body(
                    body,
                    ingress_protocol="responses",
                    route=(ch, resolved_model),
                )
                _sync_translated_body_to_ws_create(first_obj, body)

                failure = await turn_capacity.acquire_channel(
                    ch, resolved_model, queue_wait_seconds=queue_wait_s,
                    generates=first_obj.get("generate") is not False and body.get("generate") is not False,
                )
                if failure:
                    await turn_capacity.release_api_key()
                    await _reject_active_turn(websocket, failure, f"{session_request_id}:ws:{turn_number + 1}",
                                              client_ip, api_key_name, log_body, fp_query,
                                              next_turn_start_time, next_turn_start_monotonic)
                    return session_result or relay_result

                turn_number += 1
                request_id = f"{session_request_id}:ws:{turn_number}"
                start_time = next_turn_start_time
                start_monotonic = next_turn_start_monotonic
                attempt_start_monotonic = time.monotonic()
                retry_count_so_far = 0
                affinity_hit = 0
                retry_attempt_id = None
                route_attempt_id = None
                proxy_bytes = _WsProxyBytes()
                round_id = str(uuid.uuid4())
                route_state = {"dispatched": False}
                relay_state = {"awaiting_turn": True}

                await await_ws_owned(asyncio.to_thread(
                    log_db.insert_pending,
                    request_id,
                    client_ip,
                    api_key_name,
                    requested_model,
                    True,
                    msg_count,
                    tool_count,
                    req_headers,
                    log_body,
                    fingerprint=fp_query,
                    ingress_protocol="responses_ws",
                    reasoning_effort=reasoning_effort,
                    fast_mode=fast_mode,
                ))

                async def _record_turn_attempt() -> None:
                    nonlocal retry_attempt_id
                    retry_attempt_id = await asyncio.to_thread(
                        log_db.record_retry_attempt,
                        request_id,
                        1,
                        ch.key,
                        ch.type,
                        resolved_model,
                        time.time(),
                        proxy_name=proxy_name_used,
                        upstream_protocol=getattr(
                            ch, "protocol", "openai-responses",
                        ),
                        client_visible_model=str(
                            body.get("_client_visible_model") or requested_model
                        ),
                    )

                await await_ws_owned(_record_turn_attempt())
                _check_before_dispatch(websocket, api_key_name)
                if isinstance(ch, OpenAIOAuthChannel):
                    current = next_request_identity_context(identity_session["context"], body)
                    relay_state["turn_body"] = body
                    body["_codex_turn_serialization_required"] = True
                    await turn_queue.prepare(
                        acquire_request_turn_serialization(body, current), retry_attempt_id,
                        start_monotonic, round_timeouts.total,
                    )
                    identity_session["context"] = current
                timing = WsAttemptTiming(
                    route_type=route_type, round_id=round_id,
                    request_id=request_id, proxy_name=route_log_name,
                )

                async def _record_turn_route() -> None:
                    nonlocal route_attempt_id
                    route_attempt_id = await asyncio.to_thread(
                        log_db.record_proxy_attempt,
                        request_id,
                        retry_attempt_id,
                        1,
                        route_log_name,
                        time.time(),
                        round_id=round_id,
                        transport="ws",
                        request_mode="ws",
                    )

                relay_state.pop("awaiting_turn", None)
                await await_ws_owned(_record_turn_route())
                timing.mark_handshake_complete()
                open_snapshot = await _persist_ws_route_round(
                    route_attempt_id,
                    timing,
                    proxy_bytes,
                    outcome="open",
                    terminal=False,
                )
                connect_ms = open_snapshot.connection_ms
        except (turn_queue.AdmissionStopped, _RestrictedTurn) as exc:
            if route_attempt_id is not None and not timing.terminal:
                await _persist_ws_route_round(route_attempt_id, timing, proxy_bytes, outcome=exc.outcome,
                                              error_detail=str(exc), terminal=True)
            stopped = await _stop_waiting_turn(websocket, exc, ch, resolved_model, request_id, retry_attempt_id,
                                               retry_count_so_far, start_monotonic, attempt_start_monotonic, affinity_hit, "ws")
            return session_result or stopped
        except asyncio.CancelledError:
            if relay_state.get("awaiting_turn"):
                await await_ws_owned(_finish_cancelled_before_ws_attempt_handoff(
                    ch=ch, resolved_model=resolved_model, request_id=request_id, retry_count=retry_count_so_far,
                    affinity_hit=affinity_hit, start_monotonic=start_monotonic,
                    attempt_started_monotonic=attempt_start_monotonic, attempt_id=retry_attempt_id,
                    proxy_name=proxy_name_used, upstream_transport="ws",
                ))
                raise

            async def finish_cancelled_round() -> None:
                captured = None
                sync_result = relay_state.get("sync_result")
                if callable(sync_result):
                    try:
                        captured = sync_result()
                    except Exception:
                        captured = None
                response_body = (
                    captured.response_text if captured is not None else None
                ) or None
                usage = captured.usage if captured is not None else None
                usage_observed = (
                    captured.usage_observed if captured is not None else None
                )
                if upstream_ws is not None:
                    try:
                        await upstream_ws.close()
                    except BaseException:
                        pass
                if (
                    timing.terminal
                    and captured is not None
                    and captured.request_finalized
                ):
                    return
                if timing.terminal:
                    cancelled_snapshot = timing.snapshot(terminal=True)
                else:
                    cancelled_snapshot = await _persist_ws_route_round(
                        route_attempt_id,
                        timing,
                        proxy_bytes,
                        outcome="cancelled",
                        error_detail="cancelled",
                        terminal=True,
                    )
                if (
                    retry_attempt_id is not None
                    and not relay_state.get("retry_finalized", False)
                ):
                    try:
                        await asyncio.to_thread(
                            log_db.update_retry_attempt,
                            retry_attempt_id,
                            final_round_id=cancelled_snapshot.round_id,
                            connect_ms=cancelled_snapshot.connection_ms,
                            first_byte_ms=cancelled_snapshot.first_byte_ms,
                            idle_ms=cancelled_snapshot.idle_ms,
                            total_ms=cancelled_snapshot.total_ms,
                            attempt_elapsed_ms=int((time.monotonic() - attempt_start_monotonic) * 1000),
                            ended_at=time.time(),
                            outcome="cancelled",
                            error_detail="cancelled",
                            proxy_name=proxy_name_used,
                            bytes_up=proxy_bytes.up,
                            bytes_down=proxy_bytes.down,
                            response_body=response_body,
                            usage=usage,
                            usage_observed=usage_observed,
                            settle=False,
                        )
                    except Exception:
                        pass
                try:
                    await asyncio.to_thread(
                        log_db.finish_error,
                        request_id,
                        "client disconnected",
                        retry_count_so_far,
                        final_channel_key=ch.key,
                        final_channel_type=ch.type,
                        final_model=resolved_model,
                        connect_ms=cancelled_snapshot.connection_ms,
                        first_token_ms=cancelled_snapshot.first_byte_ms,
                        idle_ms=cancelled_snapshot.idle_ms,
                        total_ms=cancelled_snapshot.total_ms,
                        final_round_id=cancelled_snapshot.round_id,
                        request_elapsed_ms=int((time.monotonic() - start_monotonic) * 1000),
                        http_status=499,
                        affinity_hit=affinity_hit,
                        response_signals=getattr(captured, "response_signals", None),
                        http_header_model=getattr(captured, "http_header_model", None),
                        response_body=response_body,
                        usage=usage,
                        usage_observed=usage_observed,
                        upstream_protocol=ch_proto,
                        upstream_transport="ws",
                        proxy_name=proxy_name_used,
                        proxy_bytes_up=proxy_bytes.up,
                        proxy_bytes_down=proxy_bytes.down,
                        status="cancelled",
                    )
                except Exception:
                    pass

            await await_ws_owned(finish_cancelled_round())
            upstream_ws = None
            raise
        except GuardError as exc:
            last_error = _WsAttemptResult(
                outcome="candidate_guard" if getattr(exc, "scope", "request") == "candidate" else "request_invalid",
                error_detail=exc.message, error_code=getattr(exc, "code", None), http_status=exc.status,
                proxy_name=proxy_name_used, proxy_bytes=proxy_bytes, upstream_protocol=ch_proto,
            )
        except BusinessTimeoutError as exc:
            last_error = _WsAttemptResult(
                outcome=exc.outcome,
                error_detail=exc.outcome,
                proxy_name=proxy_name_used,
                proxy_bytes=proxy_bytes,
                upstream_protocol=ch_proto,
            )
        except asyncio.TimeoutError as exc:
            last_error = _WsAttemptResult(
                outcome="transport_timeout",
                error_detail=f"websocket transport timeout: {exc}"[:2000],
                proxy_name=proxy_name_used,
                proxy_bytes=proxy_bytes,
                upstream_protocol=ch_proto,
            )
        except InvalidStatus as exc:
            invalid_response = getattr(exc, "response", None)
            status = int(getattr(invalid_response, "status_code", 0) or 0)
            detail = _invalid_status_detail(exc)
            last_error = _WsAttemptResult(
                outcome="http_auth_error" if status in (401, 403) else "http_error",
                error_detail=detail,
                http_status=status or None,
                openai_oauth_html_403=(
                    isinstance(ch, OpenAIOAuthChannel)
                    and status == 403
                    and is_html_error_document(getattr(invalid_response, "body", None))
                ),
                proxy_name=proxy_name_used,
                proxy_bytes=proxy_bytes,
                upstream_protocol=ch_proto,
            )
            capture_error_advice(last_error, headers=getattr(invalid_response, "headers", None),
                                 payload=getattr(invalid_response, "body", None),
                                 codex=isinstance(ch, OpenAIOAuthChannel))
        except Exception as exc:
            connected = timing.connection_complete
            detail = f"{'websocket relay' if connected else 'connect'} error: {exc}"
            last_error = _WsAttemptResult(
                outcome="transport_error" if connected else "connect_error",
                error_detail=detail[:2000],
                proxy_name=proxy_name_used,
                proxy_bytes=proxy_bytes,
                upstream_protocol=ch_proto,
            )
        finally:
            if last_error is not None:
                last_error.translator_ctx = {**(upstream_req.translator_ctx or {}), **(last_error.translator_ctx or {})}
            active_turn_body = relay_state.get("turn_body")
            if active_turn_body is not None:
                release_request_turn_serialization(active_turn_body)
            if last_error is not None and not timing.terminal:
                await _persist_ws_route_round(
                    route_attempt_id,
                    timing,
                    proxy_bytes,
                    outcome=last_error.outcome,
                    error_detail=last_error.error_detail,
                    terminal=True,
                )
                _apply_ws_snapshot(last_error, timing, terminal=True)
            if upstream_ws is not None:
                try:
                    await upstream_ws.close()
                except Exception:
                    pass
        if last_error is not None and (session_result is not None or owns_recovery_attempt):
            # This attempt belongs to the active turn, not the first create held
            # by the outer candidate loop. Never replay or rewrite that first turn.
            async def finish_failed_session_turn():
                await asyncio.to_thread(
                    log_db.update_retry_attempt, retry_attempt_id,
                    final_round_id=last_error.round_id, ended_at=time.time(),
                    outcome=last_error.outcome, error_detail=last_error.error_detail,
                    response_body=last_error.response_text or None,
                    bytes_up=proxy_bytes.up, bytes_down=proxy_bytes.down, settle=False,
                )
                await _finalize_ws_attempt_after_accept(
                    last_error, ch, resolved_model, request_id, retry_count_so_far,
                    affinity_hit, start_time, start_monotonic,
                )
                last_error.request_finalized = True
                last_error.closed_after_accept = True
            await await_ws_owned(finish_failed_session_turn())
            await _send_terminal_error_frame(websocket, "Upstream connection recovery failed", _http_status_from_ws_outcome(last_error))
            await _close_downstream(websocket, 1011, "Upstream connection recovery failed")
            return session_result or last_error
        if (isinstance(ch, OpenAIOAuthChannel) and last_error is not None
                and last_error.http_status == 426 and not route_state["dispatched"]
                and first_obj.get("generate") is not False
                and recovery_retry_allowed("codexHttpFallback", cfg)):
            full = rebuild_full_request(body, api_key_name=api_key_name,
                                        channel_key=ch.key, model=resolved_model)
            if full is not None and full.get("generate") is not False:
                release_request_turn_serialization(body)
                return await _run_codex_sse_fallback_session(
                    websocket, ch=ch, resolved_model=resolved_model, body=full,
                    allowed_models=allowed_models, deadline_ts=deadline_ts,
                    start_time=start_time, start_monotonic=start_monotonic,
                    request_id=request_id, retry_count_so_far=retry_count_so_far,
                    affinity_hit=affinity_hit, api_key_name=api_key_name,
                    client_ip=client_ip, fp_query=fp_query, client_key=client_key,
                    retry_attempt_id=retry_attempt_id,
                    attempt_start_monotonic=attempt_start_monotonic, turn_capacity=turn_capacity,
                )
        if connector is not None and last_error is not None:
            connector.stats.total_failures += 1
            connector.stats.last_error = (last_error.error_detail or last_error.outcome)[:200]
        # A typed HTML403 advances the outer candidate exactly once; don't
        # repeat the same account over another proxy route.
        if last_error is not None and last_error.openai_oauth_html_403:
            return last_error
        # Once a create frame may have left Parrot, retrying another proxy route
        # would create a second billable upstream request under one ledger row.
        if last_error is not None and route_state["dispatched"]:
            return last_error
        continue

    return last_error or _WsAttemptResult(
        outcome="proxy_connect_error",
        error_detail="proxy route has no usable target",
        upstream_protocol=ch_proto,
    )


async def _run_codex_sse_turn(websocket, **kwargs):
    """Keep native WS cancellation/overlap semantics while one HTTP turn runs."""
    async def watch_downstream():
        while True:
            message = await websocket.receive()
            if message.get("type") == "websocket.disconnect":
                return
            raw = message.get("text") or message.get("bytes")
            if raw is None:
                continue
            try:
                frame = _loads_frame(raw)
            except Exception:
                frame = None
            detail = ("a response is already in progress on this websocket"
                      if isinstance(frame, dict) and frame.get("type") == "response.create"
                      else "this websocket control frame is unavailable on the HTTP fallback")
            await _send_request_invalid_error_frame(websocket, detail, param="type")

    reader = asyncio.create_task(watch_downstream())
    async def stop_reader():
        # Cancel before publishing a terminal frame, so the next create cannot
        # be consumed by this turn's overlap detector.
        reader.cancel()
        await asyncio.gather(reader, return_exceptions=True)

    task = asyncio.create_task(_try_sse_channel(
        websocket, **kwargs, keep_downstream_open=True, on_terminal=stop_reader,
    ))
    try:
        done, _ = await asyncio.wait({task, reader}, return_when=asyncio.FIRST_COMPLETED)
        if task in done or reader.cancelled():
            return await task
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        return _WsAttemptResult(outcome="client_disconnected", request_finalized=True,
                                closed_after_accept=True, upstream_transport="sse")
    finally:
        reader.cancel()
        if not task.done():
            task.cancel()
        await asyncio.gather(reader, task, return_exceptions=True)


async def _run_codex_sse_fallback_session(
    websocket, *, ch, resolved_model, body, allowed_models, deadline_ts,
    start_time, start_monotonic, request_id, retry_count_so_far, affinity_hit,
    api_key_name, client_ip, fp_query, client_key, retry_attempt_id,
    attempt_start_monotonic, turn_capacity,
):
    """Keep the downstream WS session while a rejected upgrade uses HTTP.

    Only the latest complete request/output is retained in this connection's
    memory; this is neither a new persistent transcript store nor cross-account
    continuation. Normal per-turn capacity, billing and cancellation owners stay
    in force.
    """
    cfg = config.get()
    session_id = request_id
    sequence = 1
    first_result = None
    previous = None
    total = float((cfg.get("timeouts") or {}).get("total", 600))
    while True:
        try:
            result = await _run_codex_sse_turn(
                websocket, first_obj={"type": "response.create", **body},
                ch=ch, resolved_model=resolved_model, body=body, deadline_ts=deadline_ts,
                start_time=start_time, start_monotonic=start_monotonic,
                request_id=request_id, retry_count_so_far=retry_count_so_far,
                affinity_hit=affinity_hit, api_key_name=api_key_name, client_ip=client_ip,
                fp_query=fp_query, client_key=client_key, retry_attempt_id=retry_attempt_id,
                attempt_start_monotonic=attempt_start_monotonic,
                quota_trial=turn_capacity.quota_trial,
            )
        finally:
            release_request_turn_serialization(body)
        can_continue = result.request_finalized and result.outcome in {
            "success", "response_incomplete", "stream_upstream_error", "request_rejected", "request_invalid",
        }
        if not can_continue:
            if first_result is None:
                return result  # pre-commit failure still belongs to outer failover
            if not result.request_finalized:
                await asyncio.to_thread(log_db.update_retry_attempt, retry_attempt_id,
                    ended_at=time.time(), outcome=result.outcome, error_detail=result.error_detail,
                    response_body=result.response_text or None, settle=False)
                await _finalize_ws_attempt_after_accept(result, ch, resolved_model, request_id,
                    retry_count_so_far, affinity_hit, start_time, start_monotonic)
                await _send_terminal_error_frame(websocket, result.error_detail, int(result.http_status or 502))
                await _close_downstream(websocket, 1011, "upstream request failed")
            return first_result
        first_result = first_result or result
        if result.ok and result.response_id:
            previous = (result.response_id, body, result.output_items)
        previous_context = (result.translator_ctx or {}).get("codex_identity_context")
        await turn_capacity.release()
        while True:
            next_turn = await _receive_next_response_create(
                websocket, channel=ch, allowed_models=allowed_models, api_key_name=api_key_name,
                client_ip=client_ip, session_idle_timeout=total,
            )
            if next_turn is None:
                return first_result
            _first, next_body, next_fp = next_turn
            requested_model = str(next_body.get("model") or "")
            registry_choice = None
            if model_registry_runtime.current() is not None:
                registry_choice = model_registry_runtime.route_on(
                    ch, requested_model, next_body, "responses", api_key_name)
                next_model = registry_choice.offer.wire if registry_choice else None
                if registry_choice is not None:
                    next_body = model_registry_runtime.apply(next_body, registry_choice, "responses")
            else:
                next_model = ch.supports_model(requested_model)
                if next_model:
                    legacy, rejection = model_registry_runtime.legacy_choice(ch, next_model, next_body, "responses")
                    if rejection:
                        await _record_active_model_rejection(next_body, api_key_name, client_ip, next_fp)
                        await _send_request_invalid_error_frame(websocket, rejection, param="reasoning.effort")
                        continue
                    next_body = model_registry_runtime.apply(next_body, legacy, "responses")
            if (next_model is None or not ch.enabled
                    or (registry_choice is None
                        and not all(model_state.is_global_enabled(model, source_key=ch.key)
                                    and model_state.is_source_enabled(ch.key, model)
                                    for model in model_mapping.request_model_names(next_body, next_model)))):
                if next_model is None:
                    await _record_active_model_rejection(next_body, api_key_name, client_ip, next_fp)
                await _send_request_invalid_error_frame(websocket, "model is not available on the active route", param="model")
                continue
            full = rebuild_full_request(next_body, api_key_name=api_key_name,
                channel_key=ch.key, model=next_model,
                previous=previous if next_model == resolved_model else None)
            from .. import search_tool_policy
            if full is None or full.get("generate") is False or search_tool_policy.needs_loop(full):
                await _send_request_invalid_error_frame(websocket,
                    "This continuation cannot be reconstructed on the HTTP fallback; send a complete request.",
                    code="previous_response_not_found" if full is None else "invalid_request_error")
                continue
            break
        sequence += 1
        request_id = f"{session_id}:ws:{sequence}"
        resolved_model, body, fp_query = next_model, full, next_fp
        body["_codex_turn_serialization_required"] = True
        if isinstance(previous_context, RequestIdentityContext):
            context = next_request_identity_context(previous_context, body)
            body.setdefault(ACCOUNT_CONTEXTS_KEY, {})[context.account_identity.owner_digest] = context
        start_time, start_monotonic = time.time(), time.monotonic()
        deadline_ts = start_time + total
        retry_count_so_far, affinity_hit = 0, 0
        try:
            await turn_capacity.acquire_api_key(api_key_name)
        except apikey_limiter.ApiKeyLimitError as exc:
            await _close_downstream(websocket, 4429, _trim_reason(exc.message))
            return first_result
        block = apikey_guard.restriction(api_key_name)
        if block is not None:
            await turn_capacity.release_api_key()
            await _send_key_restriction(websocket, block)
            return first_result
        failure = await turn_capacity.acquire_channel(ch, resolved_model, generates=True,
            queue_wait_seconds=float((cfg.get("concurrency") or {}).get("queueWaitSeconds", 30)))
        if failure:
            await turn_capacity.release_api_key()
            await _reject_active_turn(websocket, failure, request_id, client_ip, api_key_name,
                                      body, fp_query, start_time, start_monotonic)
            return first_result
        body = await translation.translate_body(body, ingress_protocol="responses", route=(ch, resolved_model))
        msg_count, tool_count = _count_msg_tool(body, "responses")
        retry_attempt_id = None
        attempt_start_monotonic = time.monotonic()
        async def record_fallback_turn():
            nonlocal retry_attempt_id
            headers = _sanitize_headers(dict(websocket.headers))
            await asyncio.to_thread(log_db.insert_pending,
                request_id, client_ip, api_key_name, requested_model, True,
                msg_count, tool_count, headers,
                {key: value for key, value in body.items() if not key.startswith("_")},
                fingerprint=fp_query, ingress_protocol="responses_ws",
                reasoning_effort=log_db.extract_reasoning_effort(body, "responses_ws"),
                fast_mode=log_db.extract_fast_mode(body, "responses_ws", headers))
            retry_attempt_id = await asyncio.to_thread(log_db.record_retry_attempt,
                request_id, 1, ch.key, ch.type, resolved_model, time.time(),
                upstream_protocol="openai-responses", client_visible_model=requested_model)
        try:
            await await_ws_owned(record_fallback_turn())
        except asyncio.CancelledError:
            await await_ws_owned(_finish_cancelled_before_ws_attempt_handoff(
                ch=ch, resolved_model=resolved_model, request_id=request_id,
                retry_count=retry_count_so_far, affinity_hit=affinity_hit,
                start_monotonic=start_monotonic,
                attempt_started_monotonic=attempt_start_monotonic,
                attempt_id=retry_attempt_id, proxy_name=None, upstream_transport="sse",
            ))
            raise


def _responses_ws_upstream_transport(ch: Channel) -> str:
    """Return the upstream transport for Responses WS ingress.

    Existing behavior is WebSocket.  An explicit channel hint can route the
    WebSocket ingress to a normal HTTP/SSE Responses upstream, used by the
    protocol-runtime transport bridge tests and by providers that do not expose
    Responses WebSocket.
    """
    if isinstance(ch, OpenAIOAuthChannel):
        return "ws"
    if getattr(ch, "provider", "") == "xai" or getattr(ch, "protocol", "") == "gemini":
        return "sse"
    value = str(getattr(ch, "responses_ws_upstream_transport", "ws") or "ws").strip().lower()
    return "sse" if value in ("sse", "http-sse", "http_sse") else "ws"


async def _try_sse_channel(
    websocket: WebSocket,
    *,
    first_obj: dict,
    ch: Channel,
    resolved_model: str,
    body: dict,
    deadline_ts: float,
    start_time: float,
    request_id: str,
    retry_count_so_far: int,
    affinity_hit: int,
    api_key_name: str,
    client_ip: str,
    fp_query: Optional[str],
    client_key: Optional[str],
    retry_attempt_id,
    start_monotonic: float,
    attempt_start_monotonic: float,
    keep_downstream_open: bool = False,
    on_terminal=None,
    quota_trial: quota_recovery.Trial | None = None,
) -> _WsAttemptResult:
    ch_proto = getattr(ch, "protocol", "anthropic")
    if first_obj.get("generate") is False or body.get("generate") is False:
        return _WsAttemptResult(outcome="candidate_guard", http_status=400,
            error_code="unsupported_generate",
            error_detail="generate:false requires a native Responses WebSocket upstream",
            upstream_protocol=ch_proto)
    cfg = config.get()
    timeouts = cfg.get("timeouts") or {}
    connect_timeout = int(timeouts.get("connect", 10))
    first_byte_timeout = int(timeouts.get("firstByte", 30))
    idle_timeout = int(timeouts.get("idle", 120))
    total_timeout = int(timeouts.get("total", 600))
    proxy_bytes = _WsProxyBytes()

    try:
        from .. import failover as failover_runtime

        _check_before_dispatch(websocket, api_key_name)
        # The caller releases leases through body even when budget preparation
        # creates a shallow request copy. Share the actual lease map explicitly.
        if isinstance(ch, OpenAIOAuthChannel) and body.get("_codex_turn_serialization_required"):
            body.setdefault(TURN_LEASES_KEY, {})
        http_body = dict(body)
        http_body["stream"] = True
        http_body = failover_runtime._apply_candidate_prompt_rules(
            ch, resolved_model, http_body,
            ingress_protocol="responses",
            api_key_name=api_key_name,
        )
        http_body = failover_runtime._candidate_budget_body(ch, resolved_model, http_body)
        with quota_recovery.bound(quota_trial):
            upstream_req = await turn_queue.prepare(
                ch.build_upstream_request(http_body, resolved_model, ingress_protocol="responses"),
                retry_attempt_id, start_monotonic, total_timeout,
            )
        oauth_manager.observe_request_credentials(ch, upstream_req)
        quota_recovery.guard_http_dispatch(quota_trial, upstream_req)
        failover_runtime._validate_wire_payload_budget(
            ch,
            resolved_model,
            http_body,
            upstream_req.body,
            getattr(upstream_req, "dispatch_metadata", None),
        )
        await await_ws_owned(asyncio.to_thread(
            log_db.update_pending_fast_mode_from_upstream,
            request_id, upstream_req.body, upstream_req.headers,
            dispatch_metadata=getattr(upstream_req, "dispatch_metadata", None),
        ))
        _check_before_dispatch(websocket, api_key_name, dispatch=True)
    except (turn_queue.AdmissionStopped, _RestrictedTurn) as exc:
        return await _stop_waiting_turn(websocket, exc, ch, resolved_model, request_id, retry_attempt_id,
                                        retry_count_so_far, start_monotonic, attempt_start_monotonic, affinity_hit, "sse")
    except asyncio.CancelledError:
        await await_ws_owned(_finish_cancelled_before_ws_attempt_handoff(
            ch=ch,
            resolved_model=resolved_model,
            request_id=request_id,
            retry_count=retry_count_so_far,
            affinity_hit=affinity_hit,
            start_monotonic=start_monotonic,
            attempt_started_monotonic=attempt_start_monotonic,
            attempt_id=retry_attempt_id,
            proxy_name=None,
            upstream_transport="sse",
        ))
        raise
    except Exception as exc:
        if hasattr(exc, "status") and hasattr(exc, "message"):
            outcome = "candidate_guard" if getattr(exc, "scope", "request") == "candidate" else "guard_error"
            return _WsAttemptResult(
                outcome=outcome,
                error_detail=str(getattr(exc, "message", exc))[:2000],
                http_status=int(getattr(exc, "status", 400)),
                upstream_protocol=ch_proto,
                upstream_transport="sse",
            )
        traceback.print_exc()
        return _WsAttemptResult(
            outcome="transform_error",
            error_detail=f"transform error: {exc}",
            upstream_protocol=ch_proto,
            upstream_transport="sse",
        )

    try:
        opened = await open_response_with_proxy_chain(
            channel=ch,
            resolved_model=resolved_model,
            upstream_req=upstream_req,
            connect_timeout=connect_timeout,
            first_byte_timeout=first_byte_timeout,
            idle_timeout=idle_timeout,
            total_timeout=total_timeout,
            response_mode="stream",
            request_id=request_id,
            retry_attempt_id=retry_attempt_id,
        )
    except asyncio.CancelledError:
        async def finish_cancelled_open() -> None:
            if retry_attempt_id is not None:
                await asyncio.to_thread(
                    log_db.update_retry_attempt,
                    retry_attempt_id,
                    attempt_elapsed_ms=int(
                        (time.monotonic() - attempt_start_monotonic) * 1000
                    ),
                    ended_at=time.time(),
                    outcome="cancelled",
                    error_detail=(
                        "upstream SSE bridge cancelled before response headers"
                    ),
                    settle=False,
                )
            await asyncio.to_thread(
                log_db.finish_error,
                request_id,
                "client disconnected",
                retry_count_so_far,
                final_channel_key=ch.key,
                final_channel_type=ch.type,
                final_model=resolved_model,
                request_elapsed_ms=int(
                    (time.monotonic() - start_monotonic) * 1000
                ),
                http_status=499,
                affinity_hit=affinity_hit,
                upstream_protocol=getattr(ch, "protocol", "openai-responses"),
                upstream_transport="sse",
                status="cancelled",
            )

        try:
            await await_ws_owned(finish_cancelled_open())
        except BaseException:
            pass
        raise
    if opened.error is not None:
        error = opened.error
        return _WsAttemptResult(
            outcome=error.outcome,
            error_detail=error.error_detail,
            error_code=error.error_code,
            http_status=error.http_status,
            openai_oauth_html_403=error.openai_oauth_html_403,
            translator_ctx=upstream_req.translator_ctx,
            retry_after_seconds=error.retry_after_seconds,
            round_id=error.round_id,
            connect_ms=error.connect_ms,
            first_byte_ms=error.first_byte_ms,
            idle_ms=error.idle_ms,
            total_ms=error.total_ms,
            proxy_name=error.proxy_name,
            proxy_bytes=_WsProxyBytes(error.proxy_bytes_up, error.proxy_bytes_down),
            upstream_protocol=ch_proto,
            upstream_transport="sse",
        )

    response = opened.response
    if isinstance(ch, OpenAIOAuthChannel):
        with quota_recovery.bound(quota_trial):
            failover_runtime._maybe_record_codex_snapshot(ch, response, upstream_req.translator_ctx)
        capture_turn_state(upstream_req.translator_ctx, response.headers)
    status = int(response.status_code)
    if isinstance(ch, GeminiApiChannel) and status != 401:
        ch.remember_auth_mode((upstream_req.translator_ctx or {}).get("gemini_auth_mode") or ch.active_auth_mode())
    _sync_http_proxy_bytes(proxy_bytes, opened)
    connect_ms = opened.connect_ms
    if status >= 400:
        parts: list[bytes] = []
        body_bytes = b""
        outcome = "http_auth_error" if status in (401, 403) else "http_error"
        detail = response.reason_phrase or f"HTTP {status}"
        try:
            aiter = response.aiter_bytes()
            while True:
                parts.append(await next_nonempty_http_chunk(
                    aiter, opened.timing, opened.round_timeouts,
                ))
        except StopAsyncIteration:
            if opened.timing is not None:
                opened.timing.mark_io_complete()
            body_bytes = b"".join(parts)
            detail = body_bytes.decode("utf-8", errors="replace")[:2000] or detail
        except asyncio.CancelledError:
            response_text = b"".join(parts).decode("utf-8", errors="replace")
            timing_snapshot = await await_ws_owned(
                finalize_opened_http_response(
                    opened,
                    "cancelled",
                    "HTTP error response read cancelled",
                )
            )
            _sync_http_proxy_bytes(proxy_bytes, opened)
            normalized = model_pricing.normalize_response_billing(response_text)
            usage = {
                "input_tokens": normalized.input_tokens,
                "output_tokens": normalized.output_tokens,
                "cache_creation": normalized.cache_creation_tokens,
                "cache_read": normalized.cache_read_tokens,
            }

            async def finish_cancelled_error_response() -> None:
                await close_response_context(opened.ctx)
                await close_proxy_client(opened.proxy_client)
                await asyncio.to_thread(
                    log_db.update_retry_attempt,
                    retry_attempt_id,
                    final_round_id=(
                        timing_snapshot.round_id if timing_snapshot is not None else None
                    ),
                    connect_ms=(
                        timing_snapshot.connection_ms
                        if timing_snapshot is not None else connect_ms
                    ),
                    first_byte_ms=(
                        timing_snapshot.first_byte_ms
                        if timing_snapshot is not None else None
                    ),
                    idle_ms=(timing_snapshot.idle_ms if timing_snapshot is not None else None),
                    total_ms=(timing_snapshot.total_ms if timing_snapshot is not None else None),
                    attempt_elapsed_ms=int(
                        (time.monotonic() - attempt_start_monotonic) * 1000
                    ),
                    ended_at=time.time(),
                    outcome="cancelled",
                    error_detail="HTTP error response read cancelled",
                    proxy_name=opened.proxy_name,
                    bytes_up=proxy_bytes.up,
                    bytes_down=proxy_bytes.down,
                    response_body=response_text or None,
                    usage=usage,
                    usage_observed=normalized.usage_observed,
                    settle=False,
                )
                await asyncio.to_thread(
                    log_db.finish_error,
                    request_id,
                    "client disconnected",
                    retry_count_so_far,
                    final_channel_key=ch.key,
                    final_channel_type=ch.type,
                    final_model=resolved_model,
                    connect_ms=(
                        timing_snapshot.connection_ms
                        if timing_snapshot is not None else connect_ms
                    ),
                    first_token_ms=(
                        timing_snapshot.first_byte_ms
                        if timing_snapshot is not None else None
                    ),
                    idle_ms=(timing_snapshot.idle_ms if timing_snapshot is not None else None),
                    total_ms=(timing_snapshot.total_ms if timing_snapshot is not None else None),
                    final_round_id=(
                        timing_snapshot.round_id if timing_snapshot is not None else None
                    ),
                    request_elapsed_ms=int(
                        (time.monotonic() - start_monotonic) * 1000
                    ),
                    http_status=499,
                    affinity_hit=affinity_hit,
                    http_header_model=model_reroute.header_model(getattr(response, "headers", None)),
                    response_body=response_text or None,
                    usage=usage,
                    usage_observed=normalized.usage_observed,
                    upstream_protocol=getattr(ch, "protocol", "openai-responses"),
                    upstream_transport="sse",
                    proxy_name=opened.proxy_name,
                    proxy_bytes_up=proxy_bytes.up,
                    proxy_bytes_down=proxy_bytes.down,
                    status="cancelled",
                )

            await await_ws_owned(finish_cancelled_error_response())
            raise
        except BusinessTimeoutError as exc:
            outcome = exc.outcome
            detail = exc.outcome
        except httpx.TimeoutException as exc:
            outcome = "transport_timeout"
            detail = f"HTTP response transport timeout: {exception_text(exc)}"
        except Exception as exc:
            detail = f"HTTP error response read failed: {exception_text(exc)}"
        if not body_bytes and parts:
            body_bytes = b"".join(parts)
        response_text = body_bytes.decode("utf-8", errors="replace")
        result = _WsAttemptResult(
            outcome=outcome,
            error_detail=f"HTTP {status}: {detail}"[:2000],
            http_status=status,
            translator_ctx=upstream_req.translator_ctx,
            openai_oauth_html_403=(
                isinstance(ch, OpenAIOAuthChannel)
                and status == 403
                and is_html_error_document(body_bytes)
            ),
            response_text=response_text,
            proxy_name=opened.proxy_name,
            proxy_bytes=proxy_bytes,
            upstream_protocol=ch_proto,
            upstream_transport="sse",
            retry_after_seconds=_retry_after_from_headers(response.headers),
            http_header_model=model_reroute.header_model(getattr(response, "headers", None)),
        )
        capture_error_advice(result, headers=response.headers, payload=response_text,
                             codex=isinstance(ch, OpenAIOAuthChannel))
        _sync_http_proxy_bytes(proxy_bytes, opened)
        await finalize_opened_http_response(
            opened,
            result.outcome,
            result.error_detail,
        )
        _apply_http_snapshot(result, opened, terminal=True)
        await close_response_context(opened.ctx)
        await close_proxy_client(opened.proxy_client)
        return result

    result = _WsAttemptResult(
        connected=True,
        outcome="connected",
        http_status=status,
        connect_ms=connect_ms,
        proxy_name=opened.proxy_name,
        proxy_bytes=proxy_bytes,
        upstream_protocol=ch_proto,
        upstream_transport="sse",
        translator_ctx=upstream_req.translator_ctx,
        retry_after_seconds=_retry_after_from_headers(response.headers),
        http_header_model=model_reroute.header_model(getattr(response, "headers", None)),
    )
    identity_snapshot = (upstream_req.translator_ctx or {}).get("codex_identity_snapshot")
    identity_map = (ProtocolIdentityMap.from_request(body, identity_snapshot)
                    if identity_snapshot is not None else ProtocolIdentityMap())
    tracker = _WsTracker()
    pending: list[str] = []
    committed = False
    dispatch_committed = False
    buf = b""

    def restored_sse(data: bytes) -> bytes:
        if isinstance(ch, GeminiApiChannel) and data.lstrip().startswith(b"{"):
            obj = json.loads(data)
            event = "response." + str(obj.get("status") or "failed")
            return ("data: " + _dump_frame({"type": event, "response": obj}) + "\n\n").encode("utf-8")
        return data

    async def restored_chunks():
        raw_aiter = response.aiter_bytes()
        while True:
            try:
                raw = await next_nonempty_http_chunk(raw_aiter, opened.timing, opened.round_timeouts)
            except StopAsyncIteration:
                tail = await provider_registry.finish_response_bytes(
                    ch, dynamic_map=upstream_req.dynamic_tool_map, translator_ctx=upstream_req.translator_ctx,
                )
                if tail:
                    yield restored_sse(tail)
                return
            restored = await provider_registry.restore_response_bytes(
                ch, raw, dynamic_map=upstream_req.dynamic_tool_map, translator_ctx=upstream_req.translator_ctx,
            )
            if restored:
                yield restored_sse(restored)

    aiter = restored_chunks()
    round_terminalized = False

    async def terminalize_round(outcome: str, error_detail: str | None) -> None:
        nonlocal round_terminalized
        if round_terminalized:
            return
        await finalize_opened_http_response(opened, outcome, error_detail)
        _apply_http_snapshot(result, opened, terminal=True)
        _sync_http_proxy_bytes(proxy_bytes, opened)
        round_terminalized = True

    def sync_tracker_result() -> _WsAttemptResult:
        """Preserve SSE frames before the outer attempt can be settled."""
        result.response_completed = tracker.response_completed
        result.usage = dict(tracker.usage)
        result.usage_observed = tracker.usage_observed
        result.response_signals = tracker.response_signals
        result.response_text = tracker.get_full_response()
        result.response_id = tracker.response_id
        result.output_items = tracker.get_output_items()
        return result

    async def _persist_accepted_sse_request() -> _WsAttemptResult:
        if result.request_finalized:
            return result
        sync_tracker_result()
        await terminalize_round(result.outcome, result.error_detail)
        if retry_attempt_id is not None:
            await asyncio.to_thread(
                log_db.update_retry_attempt,
                retry_attempt_id,
                final_round_id=result.round_id,
                connect_ms=result.connect_ms,
                first_byte_ms=result.first_byte_ms,
                idle_ms=result.idle_ms,
                total_ms=result.total_ms,
                attempt_elapsed_ms=int(
                    (time.monotonic() - attempt_start_monotonic) * 1000
                ),
                ended_at=time.time(),
                outcome=result.outcome,
                error_detail=(result.error_detail or "")[:4000] or None,
                proxy_name=opened.proxy_name,
                bytes_up=proxy_bytes.up,
                bytes_down=proxy_bytes.down,
                settle=False,
            )
        request_elapsed_ms = int((time.monotonic() - start_monotonic) * 1000)
        if result.ok:
            total_ms = result.total_ms
            if tracker.response_completed:
                if body.get("generate") is not False and first_obj.get("generate") is not False:
                    await apikey_guard.success(api_key_name)
                quota_recovery.successful(quota_trial, channel_state.effect_key(ch), resolved_model)
            finalize_policy.apply_success_health_effects(
                finalize_policy.success_plan(),
                scorer=scorer,
                cooldown=cooldown,
                channel_key=channel_state.effect_key(ch),
                model=resolved_model,
                connect_ms=result.connect_ms,
                first_byte_ms=result.first_byte_ms,
                total_ms=total_ms,
            )
            _write_responses_affinity(
                api_key_name=api_key_name,
                client_ip=client_ip,
                body=body,
                response_id=result.response_id,
                output_items=result.output_items,
                channel_key=channel_state.effect_key(ch),
                resolved_model=resolved_model,
                client_key=client_key,
                translator_ctx=result.translator_ctx,
            )
            compaction_owner.persist_observed_safe(
                ch, body, {"output": result.output_items},
                path=f"downstream_responses_ws_{result.upstream_transport}_finalize",
            )
            await await_ws_owned(asyncio.to_thread(
                log_db.finish_success,
                request_id, ch.key, ch.type, resolved_model,
                input_tokens=result.usage["input_tokens"],
                output_tokens=result.usage["output_tokens"],
                cache_creation_tokens=result.usage["cache_creation"],
                cache_read_tokens=result.usage["cache_read"],
                connect_ms=result.connect_ms,
                first_token_ms=result.first_byte_ms,
                idle_ms=result.idle_ms,
                total_ms=result.total_ms,
                final_round_id=result.round_id,
                request_elapsed_ms=request_elapsed_ms,
                retry_count=retry_count_so_far,
                affinity_hit=affinity_hit,
                response_signals=getattr(result, "response_signals", None),
                http_header_model=getattr(result, "http_header_model", None),
                response_body=result.response_text,
                http_status=status,
                usage_observed=result.usage_observed,
                upstream_protocol=getattr(ch, "protocol", "openai-responses"),
                upstream_transport="sse",
                proxy_name=opened.proxy_name,
                proxy_bytes_up=proxy_bytes.up,
                proxy_bytes_down=proxy_bytes.down,
            ))
        else:
            result.quota_trial_failed |= quota_recovery.failed(quota_trial, ch, resolved_model, result)
            _apply_ws_error_health(result, ch, resolved_model)
            await await_ws_owned(asyncio.to_thread(
                log_db.finish_error,
                request_id,
                (result.error_detail or result.outcome)[:4000],
                retry_count_so_far,
                final_channel_key=ch.key,
                final_channel_type=ch.type,
                final_model=resolved_model,
                connect_ms=result.connect_ms,
                first_token_ms=result.first_byte_ms,
                idle_ms=result.idle_ms,
                total_ms=result.total_ms,
                final_round_id=result.round_id,
                request_elapsed_ms=request_elapsed_ms,
                http_status=result.http_status or _http_status_from_ws_outcome(result),
                affinity_hit=affinity_hit,
                response_signals=getattr(result, "response_signals", None),
                http_header_model=getattr(result, "http_header_model", None),
                response_body=result.response_text or None,
                usage=result.usage,
                usage_observed=result.usage_observed,
                upstream_protocol=getattr(ch, "protocol", "openai-responses"),
                upstream_transport="sse",
                proxy_name=opened.proxy_name,
                proxy_bytes_up=proxy_bytes.up,
                proxy_bytes_down=proxy_bytes.down,
            ))
        result.request_finalized = True
        return result

    repetition_resources_closed = False

    async def finalize_and_return() -> _WsAttemptResult:
        if on_terminal is not None:
            await on_terminal()
        # Protect route, retry and request writes as one owner, not individually.
        async def settle():
            nonlocal repetition_resources_closed
            settled = await _persist_accepted_sse_request()
            if upstream.output_repetition_error_event(tracker) is not None and not repetition_resources_closed:
                repetition_resources_closed = True
                await close_response_context(opened.ctx)
                await close_proxy_client(opened.proxy_client)
            return settled
        return await await_ws_owned(settle())

    async def commit_pending() -> None:
        nonlocal committed
        if committed:
            return
        committed = True
        result.closed_after_accept = True
        _apply_http_snapshot(result, opened, terminal=False)
        for item in pending:
            await _send_downstream(websocket, _identity_expose_frame(item, identity_map))
        pending.clear()

    try:
        while True:
            try:
                chunk = await anext(aiter)
            except StopAsyncIteration:
                if opened.timing is not None:
                    opened.timing.mark_io_complete()
                if tracker.response_completed:
                    result.ok = True
                    result.outcome = "success"
                    await finalize_and_return()
                    if committed and not keep_downstream_open:
                        await _close_downstream(websocket, 1000, "")
                    return result
                result.outcome = "upstream_closed" if (committed or dispatch_committed) else "closed_before_first_byte"
                result.error_detail = "upstream SSE ended before response.completed"
                if committed or dispatch_committed:
                    await finalize_and_return()
                    if not committed:
                        await commit_pending()
                    await _close_downstream(websocket, 1011, _trim_reason(result.error_detail))
                    return await finalize_and_return()
                return sync_tracker_result()
            except BusinessTimeoutError as exc:
                result.outcome = exc.outcome
                result.error_detail = exc.outcome
                if committed or dispatch_committed:
                    await finalize_and_return()
                    if not committed:
                        await commit_pending()
                    await _close_downstream(websocket, 4504, result.error_detail)
                    return await finalize_and_return()
                return sync_tracker_result()
            except httpx.TimeoutException as exc:
                result.outcome = "transport_timeout"
                result.error_detail = f"upstream SSE transport timeout: {exception_text(exc)}"
                if committed or dispatch_committed:
                    await finalize_and_return()
                    if not committed:
                        await commit_pending()
                    await _close_downstream(websocket, 4504, result.error_detail)
                    return await finalize_and_return()
                return sync_tracker_result()
            except Exception as exc:
                result.outcome = "transport_error" if (committed or dispatch_committed) else "closed_before_first_byte"
                result.error_detail = f"read upstream SSE: {exception_text(exc)}"[:2000]
                if committed or dispatch_committed:
                    await finalize_and_return()
                    if not committed:
                        await commit_pending()
                    await _close_downstream(websocket, 1011, _trim_reason(result.error_detail))
                    return await finalize_and_return()
                return sync_tracker_result()

            _sync_http_proxy_bytes(proxy_bytes, opened)
            buf += chunk
            buf = buf.replace(b"\r\n", b"\n")
            buf, blocks = upstream.split_sse_events(buf)
            for block in blocks:
                event_name, data = upstream.parse_sse_event_bytes(block)
                if data is None:
                    continue
                if event_name and not data.get("type"):
                    data = dict(data)
                    data["type"] = event_name
                from .. import search_tool_wire
                data = search_tool_wire.restore_object(data, upstream_req.dynamic_tool_map)
                frame_text = _dump_frame(data)
                _capture_codex_response_event(ch, upstream_req.translator_ctx, frame_text, quota_trial=quota_trial)
                tracker.feed_text(frame_text)
                if repetition_error := upstream.output_repetition_error_event(tracker):
                    data = repetition_error
                    frame_text = _dump_frame(repetition_error)
                event_type = _ws_event_type(frame_text)
                if event_type == "response.created":
                    dispatch_committed = True
                if tracker.response_completed and opened.timing is not None:
                    opened.timing.mark_io_complete()

                if tracker.response_failed:
                    if opened.timing is not None:
                        opened.timing.mark_io_complete()
                    is_context_error = (
                        tracker.stream_error_code == protocol_errors.CONTEXT_LENGTH_EXCEEDED_CODE
                    )
                    is_request_failure = tracker.request_failed
                    if isinstance(ch, GeminiApiChannel):
                        decoder = (upstream_req.translator_ctx or {}).get("gemini_stream")
                        observation = getattr(decoder, "google_error", None)
                        is_request_failure = is_request_failure or bool(
                            getattr(decoder, "request_failure", None)
                            or (observation is not None and observation.signal()["stop_failover"])
                        )
                    result.outcome = (
                        "request_invalid" if is_context_error
                        else "request_rejected" if is_request_failure
                        else "stream_upstream_error" if event_type == "response.failed"
                        else "upstream_error_json"
                    )
                    result.http_status = 400 if (is_context_error or is_request_failure) else result.http_status
                    result.error_code = tracker.stream_error_code
                    result.error_detail = tracker.stream_error_message or frame_text[:2000]
                    capture_error_advice(result, headers=response.headers, payload=data,
                                         codex=isinstance(ch, OpenAIOAuthChannel))
                    if event_type == "response.failed" or committed or dispatch_committed or is_context_error:
                        await finalize_and_return()
                        if not committed:
                            if not is_context_error:
                                pending.append(frame_text)
                            await commit_pending()
                        elif not is_context_error:
                            await _send_downstream(websocket, _identity_expose_frame(frame_text, identity_map))
                        if is_context_error:
                            await _send_context_length_error_frame(websocket, result.error_detail)
                        if not keep_downstream_open:
                            await _close_downstream(
                                websocket,
                                4400 if is_context_error else 1011,
                                _trim_reason(result.error_detail),
                            )
                        return await finalize_and_return()
                    return sync_tracker_result()

                visible = _is_ws_visible_event_type(event_type)
                if visible:
                    bl_hit = blacklist.match(frame_text, ch.key)
                    if bl_hit:
                        result.outcome = "blacklist_hit"
                        result.error_detail = f"blacklist: {bl_hit}"
                        if committed or dispatch_committed:
                            await finalize_and_return()
                            if not committed:
                                await commit_pending()
                            await _close_downstream(websocket, 1011, _trim_reason(result.error_detail))
                            return await finalize_and_return()
                        return sync_tracker_result()

                if tracker.response_incomplete:
                    result.outcome = "response_incomplete"
                    # The HTTP exchange succeeded; generation is incomplete.
                    result.http_status = status
                    result.error_detail = "response incomplete: " + str(protocol_errors.responses_incomplete_reason(data) or "unknown reason")
                    if opened.timing is not None:
                        opened.timing.mark_io_complete()
                    await finalize_and_return()
                    if not committed:
                        pending.append(frame_text)
                        await commit_pending()
                    else:
                        await _send_downstream(websocket, _identity_expose_frame(frame_text, identity_map))
                    if not keep_downstream_open:
                        await _close_downstream(websocket, 1000, "")
                    return result

                if tracker.response_completed:
                    result.ok = True
                    result.outcome = "success"
                    await finalize_and_return()
                    if not committed:
                        pending.append(frame_text)
                        await commit_pending()
                    else:
                        await _send_downstream(websocket, _identity_expose_frame(frame_text, identity_map))
                    if not keep_downstream_open:
                        await _close_downstream(websocket, 1000, "")
                    return result

                if not committed:
                    pending.append(frame_text)
                    if visible:
                        await commit_pending()
                    continue

                await _send_downstream(websocket, _identity_expose_frame(frame_text, identity_map))
    except WebSocketDisconnect:
        if result.request_finalized:
            return result
        result.outcome = "client_disconnected"
        result.error_detail = "client disconnected"
        if committed:
            return await finalize_and_return()
        return sync_tracker_result()
    except asyncio.CancelledError:
        async def finish_cancelled_bridge() -> None:
            if result.request_finalized:
                return
            result.outcome = "cancelled"
            result.error_detail = "upstream SSE bridge cancelled"
            sync_tracker_result()
            await terminalize_round(result.outcome, result.error_detail)
            result.request_finalized = True
            try:
                await asyncio.to_thread(
                    log_db.update_retry_attempt,
                    retry_attempt_id,
                    final_round_id=result.round_id,
                    connect_ms=result.connect_ms,
                    first_byte_ms=result.first_byte_ms,
                    idle_ms=result.idle_ms,
                    total_ms=result.total_ms,
                    attempt_elapsed_ms=int((time.monotonic() - attempt_start_monotonic) * 1000),
                    ended_at=time.time(),
                    outcome="cancelled",
                    error_detail=result.error_detail,
                    proxy_name=opened.proxy_name,
                    bytes_up=proxy_bytes.up,
                    bytes_down=proxy_bytes.down,
                    response_body=result.response_text or None,
                    usage=result.usage,
                    usage_observed=result.usage_observed,
                    settle=False,
                )
                await asyncio.to_thread(
                    log_db.finish_error,
                    request_id,
                    "client disconnected",
                    retry_count_so_far,
                    final_channel_key=ch.key,
                    final_channel_type=ch.type,
                    final_model=resolved_model,
                    connect_ms=result.connect_ms,
                    first_token_ms=result.first_byte_ms,
                    idle_ms=result.idle_ms,
                    total_ms=result.total_ms,
                    final_round_id=result.round_id,
                    request_elapsed_ms=int((time.monotonic() - start_monotonic) * 1000),
                    http_status=499,
                    affinity_hit=affinity_hit,
                    response_signals=getattr(result, "response_signals", None),
                    http_header_model=getattr(result, "http_header_model", None),
                    response_body=result.response_text or None,
                    usage=result.usage,
                    usage_observed=result.usage_observed,
                    upstream_protocol=getattr(ch, "protocol", "openai-responses"),
                    upstream_transport="sse",
                    proxy_name=opened.proxy_name,
                    proxy_bytes_up=proxy_bytes.up,
                    proxy_bytes_down=proxy_bytes.down,
                    status="cancelled",
                )
            except Exception:
                pass

        await await_ws_owned(finish_cancelled_bridge())
        raise
    finally:
        if not round_terminalized:
            await terminalize_round(result.outcome, result.error_detail)
        try:
            await await_ws_owned(close_response_context(opened.ctx))
            await await_ws_owned(close_proxy_client(opened.proxy_client))
        except BaseException:
            pass


async def _record_active_model_rejection(body, api_key_name, client_ip, fp_query) -> None:
    # A pinned socket only knows its own capabilities. Attribute a rejected
    # model/effort only if a fresh route would also fail for a pure local reason.
    # Do not dispatch the continuation on another channel.
    model = body["model"]
    try:
        route = scheduler.schedule(body, api_key_name=api_key_name, client_ip=client_ip,
                                   ingress_protocol="responses", fp_query=fp_query)
        if route:
            return
        kind = scheduler.client_error_kind(route, body, unknown=_model_never_supported(model))
    except Exception:
        # Ambiguous diagnostic only: never turn this into a transport failure
        # (the active upstream still belongs to the previous completed turn).
        return
    if kind:
        await apikey_guard.failure(api_key_name, kind, model)


async def _receive_next_response_create(
    websocket: WebSocket,
    *,
    channel: Channel | None,
    allowed_models: list[str] | None,
    api_key_name: str,
    client_ip: str,
    session_idle_timeout: float,
) -> tuple[dict, dict, str | None] | None:
    """Wait for the next sequential turn on an accepted Responses socket."""

    while True:
        try:
            msg = (
                await websocket.receive_create() if isinstance(websocket, _ResponsesWsLane)
                else await asyncio.wait_for(
                    websocket.receive(), timeout=max(0.001, float(session_idle_timeout)),
                )
            )
        except asyncio.TimeoutError:
            await _close_downstream(
                websocket, 1000, "websocket session idle timeout",
            )
            return None
        except WebSocketDisconnect:
            return None
        if msg.get("type") == "websocket.disconnect":
            return None
        block = apikey_guard.restriction(api_key_name)
        if block is not None:
            await _send_key_restriction(websocket, block)
            continue
        if msg.get("text") is not None:
            raw: str | bytes = msg["text"]
        elif msg.get("bytes") is not None:
            raw = msg["bytes"]
        else:
            continue
        try:
            obj = _loads_frame(raw)
        except Exception as exc:
            await apikey_guard.failure(api_key_name, "format")
            await _send_request_invalid_error_frame(
                websocket, f"invalid json: {exc}", param=None,
            )
            continue
        if not isinstance(obj, dict) or obj.get("type") != "response.create":
            if not isinstance(obj, dict) or obj.get("type") not in ("response.processed", "response.cancel"):
                await apikey_guard.failure(api_key_name, "format")
            await _send_request_invalid_error_frame(
                websocket, "next websocket frame must be response.create",
                param="type",
            )
            continue
        # A new turn must honor live grants even when it reuses an upstream
        # WS or Codex HTTP fallback session. Do not migrate its state to another
        # channel, and do not interrupt the already-started preceding turn.
        if channel is not None and not auth.channel_allowed(api_key_name, channel.key):
            await _send_request_invalid_error_frame(
                websocket,
                "the active upstream channel is no longer allowed for this API key",
                code="permission_denied",
                status=403,
            )
            continue
        body = _request_body_from_ws_create(obj)
        body.pop("_parrot_search_round", None)
        body.pop("_parrot_search_original_tools", None)
        body["_codex_native_identity"] = _native_identity_carriers(obj, websocket)
        try:
            body["model"] = model_validation.require_explicit_model(body)
        except model_validation.ExplicitModelError as exc:
            await apikey_guard.failure(api_key_name, "parameter")
            await _close_downstream(websocket, 4400, exc.message)
            return None
        from .. import api_key_policy
        denial = api_key_policy.check(api_key_name, body["model"], "openai-responses")
        if denial is not None:
            await _send_downstream(websocket, _dump_frame(denial.ws_frame()))
            continue
        model_mapping.apply_client_mapping(body, "openai-responses")
        body["_client_visible_model"] = str(body.get("model") or "").strip()
        model = body.get("model")
        if allowed_models and not model_registry_runtime.permits(allowed_models, model):
            await apikey_guard.failure(api_key_name, "forbidden_model", model)
            await _send_request_invalid_error_frame(
                websocket,
                f"model '{model}' is not allowed for this API key",
                param="model",
            )
            continue
        try:
            # Sequential WS v2 continuation is owned by the active upstream
            # connection, not by Parrot's optional local HTTP response store.
            guard_responses_ingress(body, store_enabled=True)
        except GuardError as exc:
            if exc.param != "previous_response_id":
                await apikey_guard.failure(api_key_name, "parameter", model)
            await _send_request_invalid_error_frame(websocket, exc.message, param=exc.param)
            continue
        try:
            if isinstance(channel, OpenAIOAuthChannel):
                body = channel.apply_request_field_policies(body, "responses")
        except GuardError as exc:
            await _send_request_invalid_error_frame(websocket, exc.message, param=exc.param)
            continue
        if body.get("background") is True:
            await apikey_guard.failure(api_key_name, "parameter", model)
            await _send_request_invalid_error_frame(
                websocket,
                "background async response is not supported on Responses WebSocket",
                param="background",
            )
            continue
        from .. import search_tool_policy
        try:
            search_tool_policy.validate(body)
        except GuardError as exc:
            if exc.code != "search_policy_disabled":
                await apikey_guard.failure(api_key_name, "parameter", model)
            await _send_request_invalid_error_frame(websocket, exc.message, param=exc.param)
            continue
        body["stream"] = True
        body["_api_key_name"] = api_key_name
        input_items = resolve_current_input_items(body)
        fp_query = fingerprint.fingerprint_query_responses(
            api_key_name, client_ip, input_items,
        )
        _maybe_apply_auto_prompt_cache_key(
            body,
            fp_query=fp_query,
            api_key_name=api_key_name,
            client_ip=client_ip,
            model=model,
            ingress_protocol="responses",
        )
        _sync_prompt_cache_key_to_ws_create(obj, body)
        return obj, body, fp_query


async def _relay_ws_session(
    websocket: WebSocket,
    upstream_ws,
    *,
    first_obj: dict,
    ch: Channel,
    resolved_model: str,
    body: dict,
    request_id: str,
    retry_count_so_far: int,
    affinity_hit: int,
    api_key_name: str,
    client_ip: str,
    fp_query: Optional[str],
    client_key: Optional[str],
    start_time: float,
    start_monotonic: float,
    attempt_start_monotonic: float,
    deadline_ts: float,
    connect_ms: int,
    first_byte_timeout: int,
    idle_timeout: int,
    proxy_name: Optional[str],
    proxy_bytes: _WsProxyBytes,
    translator_ctx: Optional[dict],
    timing: WsAttemptTiming,
    round_timeouts: RoundTimeouts,
    route_attempt_id,
    retry_attempt_id,
    on_dispatch,
    relay_state: dict[str, Any],
    close_downstream_on_terminal: bool = True,
    allow_failover_before_visible: bool = True,
    identity_session: dict[str, Any] | None = None,
    quota_trial: quota_recovery.Trial | None = None,
    wire_url: str = "",
) -> _WsAttemptResult:
    tracker = _WsTracker()
    result = _WsAttemptResult(
        connected=True,
        outcome="connected",
        connect_ms=connect_ms,
        proxy_name=proxy_name,
        proxy_bytes=proxy_bytes,
        upstream_protocol=getattr(ch, "protocol", "openai-responses"),
        translator_ctx=translator_ctx,
    )

    # ── Authoritative identity snapshot (one logical session, one new turn) ──
    identity_session = identity_session if identity_session is not None else {}
    base_context = (translator_ctx or {}).get("codex_identity_context")
    if isinstance(ch, OpenAIOAuthChannel):
        if not isinstance(base_context, RequestIdentityContext):
            raise ValueError("native Codex WS is missing its identity context")
        current_context = identity_session.get("context") or base_context
        identity_session["context"] = current_context
        # Success persistence reads the attempt body, including on sequential
        # creates that don't rebuild the channel request. Share its actual turn
        # context so confirmed compaction advances this session's next window.
        body.setdefault(ACCOUNT_CONTEXTS_KEY, {})[
            current_context.account_identity.owner_digest
        ] = current_context
        identity_snapshot = current_context.snapshot()
        translator_ctx = dict(translator_ctx or {})
        translator_ctx["codex_identity_context"] = current_context
        translator_ctx["codex_identity_snapshot"] = identity_snapshot
        result.translator_ctx = translator_ctx
        _identity_map = ProtocolIdentityMap.from_request(body, identity_snapshot)
    else:
        identity_snapshot = None
        _identity_map = ProtocolIdentityMap()

    def _apply_identity_snapshot_to_frame(obj: dict) -> dict:
        if identity_snapshot is None:
            return obj
        _, projected = project_snapshot(
            identity_snapshot,
            {},
            obj,
            direct_installation_header=False,
            create_client_metadata=True,
        )
        assert projected is not None
        return projected

    def sync_tracker_result() -> _WsAttemptResult:
        """Hydrate attempt facts before any immutable settlement can run."""
        if tracker.response_incomplete:
            # The WS upgrade/transport succeeded; only generation is incomplete.
            result.http_status = 101
        result.response_completed = tracker.response_completed
        result.usage = dict(tracker.usage)
        result.usage_observed = tracker.usage_observed
        result.response_signals = tracker.response_signals
        result.response_text = _identity_log_text(
            tracker.get_full_response(), _identity_map,
        )
        result.response_id = tracker.response_id
        result.output_items = tracker.get_output_items()
        return result

    # The caller owns cancellation finalization. Expose the active turn body and
    # a synchronous snapshot so cancellation releases both transport and queue.
    relay_state["turn_body"] = body
    relay_state["sync_result"] = sync_tracker_result
    relay_state["retry_finalized"] = False

    async def _persist_accepted_ws_request() -> _WsAttemptResult:
        if result.request_finalized:
            return result
        sync_tracker_result()
        await _persist_ws_route_round(
            route_attempt_id,
            timing,
            proxy_bytes,
            outcome=result.outcome,
            error_detail=result.error_detail,
            terminal=True,
        )
        _apply_ws_snapshot(result, timing, terminal=True)
        if retry_attempt_id is not None:
            async def settle_retry_attempt() -> None:
                await asyncio.to_thread(
                    log_db.update_retry_attempt,
                    retry_attempt_id,
                    final_round_id=result.round_id,
                    connect_ms=result.connect_ms,
                    first_byte_ms=result.first_byte_ms,
                    idle_ms=result.idle_ms,
                    total_ms=result.total_ms,
                    attempt_elapsed_ms=int(
                        (time.monotonic() - attempt_start_monotonic) * 1000
                    ),
                    ended_at=time.time(),
                    outcome=result.outcome,
                    error_detail=(result.error_detail or "")[:4000] or None,
                    proxy_name=proxy_name,
                    bytes_up=proxy_bytes.up,
                    bytes_down=proxy_bytes.down,
                    settle=False,
                )
                relay_state["retry_finalized"] = True

            await await_ws_owned(settle_retry_attempt())
        request_elapsed_ms = int((time.monotonic() - start_monotonic) * 1000)

        if result.ok:
            if tracker.response_completed:
                if body.get("generate") is not False and first_obj.get("generate") is not False:
                    await apikey_guard.success(api_key_name)
                quota_recovery.successful(quota_trial, channel_state.effect_key(ch), resolved_model)
            finalize_policy.apply_success_health_effects(
                finalize_policy.success_plan(),
                scorer=scorer,
                cooldown=cooldown,
                channel_key=channel_state.effect_key(ch),
                model=resolved_model,
                connect_ms=result.connect_ms,
                first_byte_ms=result.first_byte_ms,
                total_ms=result.total_ms,
            )
            _write_responses_affinity(
                api_key_name=api_key_name,
                client_ip=client_ip,
                body=body,
                response_id=result.response_id,
                output_items=result.output_items,
                channel_key=channel_state.effect_key(ch),
                resolved_model=resolved_model,
                client_key=client_key,
                translator_ctx=result.translator_ctx,
            )
            compaction_owner.persist_observed_safe(
                ch, body, {"output": result.output_items},
                path=f"downstream_responses_ws_{result.upstream_transport}_finalize",
            )
            await await_ws_owned(asyncio.to_thread(
                log_db.finish_success,
                request_id, ch.key, ch.type, resolved_model,
                input_tokens=result.usage["input_tokens"],
                output_tokens=result.usage["output_tokens"],
                cache_creation_tokens=result.usage["cache_creation"],
                cache_read_tokens=result.usage["cache_read"],
                connect_ms=result.connect_ms,
                first_token_ms=result.first_byte_ms,
                idle_ms=result.idle_ms,
                total_ms=result.total_ms,
                final_round_id=result.round_id,
                request_elapsed_ms=request_elapsed_ms,
                retry_count=retry_count_so_far,
                affinity_hit=affinity_hit,
                response_signals=getattr(result, "response_signals", None),
                http_header_model=getattr(result, "http_header_model", None),
                response_body=result.response_text,
                http_status=101,
                usage_observed=result.usage_observed,
                upstream_protocol=getattr(ch, "protocol", "openai-responses"),
                upstream_transport=result.upstream_transport,
                proxy_name=proxy_name,
                proxy_bytes_up=proxy_bytes.up,
                proxy_bytes_down=proxy_bytes.down,
            ))
        else:
            result.quota_trial_failed |= quota_recovery.failed(quota_trial, ch, resolved_model, result)
            _apply_ws_error_health(result, ch, resolved_model)
            await await_ws_owned(asyncio.to_thread(
                log_db.finish_error,
                request_id,
                (result.error_detail or result.outcome)[:4000],
                retry_count_so_far,
                final_channel_key=ch.key,
                final_channel_type=ch.type,
                final_model=resolved_model,
                connect_ms=result.connect_ms,
                first_token_ms=result.first_byte_ms,
                idle_ms=result.idle_ms,
                total_ms=result.total_ms,
                final_round_id=result.round_id,
                request_elapsed_ms=request_elapsed_ms,
                http_status=_http_status_from_ws_outcome(result),
                affinity_hit=affinity_hit,
                response_signals=getattr(result, "response_signals", None),
                http_header_model=getattr(result, "http_header_model", None),
                response_body=result.response_text or None,
                usage=result.usage,
                usage_observed=result.usage_observed,
                upstream_protocol=getattr(ch, "protocol", "openai-responses"),
                upstream_transport=result.upstream_transport,
                proxy_name=proxy_name,
                proxy_bytes_up=proxy_bytes.up,
                proxy_bytes_down=proxy_bytes.down,
                status=(
                    "cancelled"
                    if result.outcome in ("cancelled", "client_disconnected")
                    else "error"
                ),
            ))
        result.request_finalized = True
        release_request_turn_serialization(body)
        return result

    repetition_upstream_closed = False

    async def finalize_accepted_request() -> _WsAttemptResult:
        async def settle():
            nonlocal repetition_upstream_closed
            settled = await _persist_accepted_ws_request()
            if upstream.output_repetition_error_event(tracker) is not None and not repetition_upstream_closed:
                repetition_upstream_closed = True
                try:
                    await upstream_ws.close(code=1011)
                except Exception:
                    pass
            return settled
        return await await_ws_owned(settle())

    # Send first frame upstream before accepting downstream. If upstream rejects
    # before a downstream-visible event, the attempt can still fail over.
    try:
        from .. import failover as failover_runtime
        rewritten_first = failover_runtime._apply_candidate_prompt_rules(
            ch, resolved_model, first_obj,
            ingress_protocol="responses",
            api_key_name=api_key_name,
        )
        first_upstream_obj = _map_ws_create_frame_for_upstream(rewritten_first, resolved_model, channel=ch)
        first_upstream_obj = _apply_identity_snapshot_to_frame(first_upstream_obj)
        dispatch_metadata = build_dispatch_metadata(
            first_upstream_obj,
            getattr(ch, "protocol", "openai-responses"),
        )

        # Clamp an oversized requested output to this route's maxOutputTokens
        # before the safety-net budget check, mirroring the HTTP paths.
        first_upstream_obj = failover_runtime._clamp_wire_output_limit(
            ch, resolved_model, body, first_upstream_obj, dispatch_metadata,
        )
        failover_runtime._validate_wire_payload_budget(
            ch, resolved_model, body, first_upstream_obj, dispatch_metadata,
        )
        await asyncio.to_thread(
            log_db.record_upstream_dispatch,
            request_id,
            retry_attempt_id,
            first_upstream_obj,
            dispatch_metadata=dispatch_metadata,
        )
        payload_to_send: str | bytes = _dump_frame(
            order_codex_ws_frame(first_upstream_obj, channel=ch)
        )
        quota_recovery.guard_dispatch(quota_trial, translator_ctx, wire_url=wire_url)
        _check_before_dispatch(websocket, api_key_name, dispatch=True)
        on_dispatch()
        proxy_bytes.count(up=_frame_size(payload_to_send))
        await wait_ws_round_io(
            upstream_ws.send(codex_ws_message(payload_to_send, channel=ch)),
            timing=timing,
            round_timeouts=round_timeouts,
        )
    except _RestrictedTurn:
        raise
    except GuardError as exc:
        result.outcome = (
            "candidate_guard" if getattr(exc, "scope", "request") == "candidate"
            else "guard_error"
        )
        result.error_detail = str(getattr(exc, "message", exc))[:2000]
        result.error_code = getattr(exc, "code", None)
        result.http_status = int(getattr(exc, "status", 400))
        sync_tracker_result()
        return _apply_ws_snapshot(result, timing, terminal=True)
    except BusinessTimeoutError as exc:
        result.outcome = exc.outcome
        result.error_detail = exc.outcome
        sync_tracker_result()
        return _apply_ws_snapshot(result, timing, terminal=True)
    except asyncio.TimeoutError as exc:
        result.outcome = "transport_timeout"
        result.error_detail = f"send first websocket frame transport timeout: {exc}"
        sync_tracker_result()
        return _apply_ws_snapshot(result, timing, terminal=True)
    except Exception as exc:
        result.outcome = "transport_error"
        result.error_detail = f"send first websocket frame: {exc}"
        return sync_tracker_result()

    async def downstream_to_upstream() -> None:
        while True:
            msg = await websocket.receive()
            if msg.get("type") == "websocket.disconnect":
                code = int(msg.get("code") or 1000)
                try:
                    await upstream_ws.close(code=code)
                except Exception:
                    pass
                return
            if msg.get("text") is not None:
                data: str | bytes = msg["text"]
                is_text = True
            elif msg.get("bytes") is not None:
                data = msg["bytes"]
                is_text = False
            else:
                continue
            try:
                obj = _loads_frame(data)
            except Exception:
                obj = None
            if isinstance(obj, dict) and obj.get("type") == "response.create":
                # The connection mux queues creates outside this private
                # single-lane relay. Defensive guard for direct internal callers:
                # never mix a second turn into this tracker/upstream response.
                detail = "a response is already in progress on this websocket"
                await await_ws_owned(_send_request_invalid_error_frame(
                    websocket, detail, param="type",
                ))
                continue
            proxy_bytes.count(up=_frame_size(data))
            await wait_ws_round_io(
                upstream_ws.send(data, text=is_text),
                timing=timing,
                round_timeouts=round_timeouts,
            )

    if isinstance(websocket, _ResponsesWsLane):
        websocket.processed_sender = upstream_ws.send
    owned_tasks = set()
    try:
        pending_visible: list[str | bytes] = []
        first_wait = round_timeouts.first_byte
        first_read_task = asyncio.create_task(_recv_until_first_visible_ws_event(
            upstream_ws, tracker, pending_visible, ch.key, first_wait,
            channel=ch, deadline_ts=deadline_ts, idle_timeout=idle_timeout,
            result=result, proxy_bytes=proxy_bytes,
            translator_ctx=translator_ctx,
            timing=timing, round_timeouts=round_timeouts,
            timeout_label_seconds=first_byte_timeout,
            commit_retryable_errors=not allow_failover_before_visible,
            quota_trial=quota_trial,
        ))
        active_downstream_task = asyncio.create_task(downstream_to_upstream())
        owned_tasks.update((first_read_task, active_downstream_task))
        try:
            done, _ = await asyncio.wait(
                {first_read_task, active_downstream_task},
                return_when=asyncio.FIRST_COMPLETED,
            )
        except asyncio.CancelledError:
            first_read_task.cancel()
            active_downstream_task.cancel()
            await asyncio.gather(
                first_read_task, active_downstream_task,
                return_exceptions=True,
            )
            raise

        if first_read_task not in done:
            first_read_task.cancel()
            await asyncio.gather(first_read_task, return_exceptions=True)
            exc = active_downstream_task.exception()
            if exc is None or isinstance(exc, WebSocketDisconnect):
                result.outcome = "client_disconnected"
                result.error_detail = "client disconnected"
            else:
                result.outcome = "transport_error"
                result.error_detail = f"websocket relay error: {exc}"
            return sync_tracker_result()

        try:
            first_visible = first_read_task.result()
        except asyncio.TimeoutError:
            active_downstream_task.cancel()
            await asyncio.gather(active_downstream_task, return_exceptions=True)
            result.outcome = "first_byte_timeout"
            result.error_detail = f"first websocket event timeout > {first_byte_timeout}s"
            return sync_tracker_result()
        except websockets.ConnectionClosed as exc:
            active_downstream_task.cancel()
            await asyncio.gather(active_downstream_task, return_exceptions=True)
            result.outcome = "closed_before_first_byte"
            result.error_detail = f"upstream closed before first visible websocket event: {exc}"
            return sync_tracker_result()
        except Exception as exc:
            active_downstream_task.cancel()
            await asyncio.gather(active_downstream_task, return_exceptions=True)
            result.outcome = "closed_before_first_byte"
            result.error_detail = f"upstream closed before first visible websocket event: {exc}"
            return sync_tracker_result()

        if first_visible is None:
            # Stop the active-turn reader before exposing a terminal frame. A
            # response.create arriving after that frame belongs to the next turn
            # and must be consumed by _receive_next_response_create instead.
            active_downstream_task.cancel()
            await asyncio.gather(active_downstream_task, return_exceptions=True)
            if result.ok or result.closed_after_accept:
                # A terminal Responses frame can contain complete output without a
                # preceding delta. Buffered metadata also includes response.created,
                # which commits dispatch without being classified as visible output.
                if pending_visible:
                    result.closed_after_accept = True
                    _apply_ws_snapshot(result, timing, terminal=False)
                await finalize_accepted_request()
                if pending_visible:
                    for item in pending_visible:
                        try:
                            await _send_downstream(
                                websocket,
                                _identity_expose_frame(item, _identity_map),
                            )
                        except WebSocketDisconnect:
                            # The upstream terminal is already durable; a failed
                            # downstream send must not become a new channel failure.
                            return result
                if result.outcome == "request_invalid":
                    if result.http_status == 413:
                        await _send_request_invalid_error_frame(
                            websocket, result.error_detail, code="message_too_big", status=413,
                        )
                    else:
                        await _send_context_length_error_frame(
                            websocket, result.error_detail,
                        )
                # Per-request typed errors can usually leave the persistent upstream
                # socket reusable. A committed context/size failure is closed here so
                # both peers receive an unambiguous turn termination; transport and
                # blacklist failures also destroy the session.
                must_close_connection = bool(
                    result.outcome in {
                        "connection_lifecycle", "upstream_closed", "blacklist_hit",
                        "transport_error", "transport_timeout", "first_byte_timeout",
                        "connection_timeout", "idle_timeout", "total_timeout",
                    }
                    or result.outcome == "request_invalid"
                )
                if close_downstream_on_terminal or must_close_connection:
                    if result.ok:
                        await _close_downstream(websocket, 1000, "")
                    else:
                        close_code = _ws_close_code_for_http(
                            _http_status_from_ws_outcome(result)
                        )
                        if result.outcome == "connection_lifecycle":
                            close_code = 1011
                        await _close_downstream(
                            websocket,
                            close_code,
                            _trim_reason(result.error_detail or result.outcome),
                        )
                return await finalize_accepted_request()
            return sync_tracker_result()

        _apply_ws_snapshot(result, timing, terminal=False)
        result.closed_after_accept = True
        for item in pending_visible:
            await _send_downstream(websocket, _identity_expose_frame(item, _identity_map))

        async def upstream_to_downstream() -> None:
            nonlocal result
            while True:
                step = await read_next_responses_ws_step(
                    upstream_ws,
                    tracker,
                    channel_key=ch.key,
                    deadline_ts=deadline_ts,
                    idle_timeout=idle_timeout,
                    proxy_bytes=proxy_bytes,
                    frame_transform=lambda frame: _identity_expose_frame(frame, _identity_map),
                    skip_event_types=(),
                    blacklist_before_error=True,
                    on_text_frame=lambda frame: _capture_codex_response_event(
                        ch, translator_ctx, frame, quota_trial=quota_trial,
                    ),
                    timing=timing,
                    round_timeouts=round_timeouts,
                )
                if step.outcome in (
                    "connection_timeout", "first_byte_timeout", "idle_timeout",
                    "total_timeout", "transport_timeout",
                ):
                    result.outcome = step.outcome
                    result.error_detail = step.error_detail
                    await finalize_accepted_request()
                    await _close_downstream(websocket, 4504, result.error_detail)
                    return
                if step.outcome in ("upstream_closed", "connection_lifecycle"):
                    result.outcome = step.outcome
                    result.error_detail = step.error_detail
                    await finalize_accepted_request()
                    # 1006 is reserved and cannot be sent in a close frame.
                    downstream_close_code = (
                        step.close_code if step.close_code in (1000, 1001) else 1011
                    )
                    await _close_downstream(
                        websocket, downstream_close_code, step.close_reason,
                    )
                    return
                if step.outcome == "blacklist_hit":
                    result.outcome = "blacklist_hit"
                    result.error_detail = step.error_detail
                    await finalize_accepted_request()
                    await _close_downstream(websocket, 1011, _trim_reason(result.error_detail))
                    return
                if step.outcome == "request_invalid":
                    result.outcome = "request_invalid"
                    result.http_status = int(step.http_status or 400)
                    result.error_code = step.error_code
                    result.error_detail = step.error_detail or protocol_errors.responses_max_output_context_error_message()
                    await finalize_accepted_request()
                    if result.http_status == 413:
                        await _send_request_invalid_error_frame(
                            websocket, result.error_detail, code="message_too_big", status=413,
                        )
                    else:
                        await _send_context_length_error_frame(websocket, result.error_detail)
                    if close_downstream_on_terminal or (
                        step.data is None and result.http_status == 413
                    ):
                        await _close_downstream(
                            websocket,
                            _ws_close_code_for_http(result.http_status),
                            _trim_reason(result.error_detail),
                        )
                    return
                terminal_error = step.outcome in {
                    "stream_upstream_error", "request_rejected", "response_incomplete",
                }
                if terminal_error:
                    result.outcome = step.outcome
                    result.error_code = step.error_code
                    result.http_status = step.http_status
                    result.error_detail = step.error_detail
                    await finalize_accepted_request()
                elif step.outcome == "success":
                    result.ok = True
                    result.outcome = "success"
                    await finalize_accepted_request()
                if step.data is not None and not step.skip_downstream:
                    await _send_downstream(websocket, step.data)
                if terminal_error:
                    close_code = 1011 if step.data is not None else step.close_code
                    close_reason = _trim_reason(result.error_detail) if step.data is not None else step.close_reason
                    if close_downstream_on_terminal:
                        await _close_downstream(websocket, close_code, close_reason)
                    return
                if step.outcome == "success":
                    close_code = 1000 if step.data is not None else step.close_code
                    close_reason = "" if step.data is not None else step.close_reason
                    if close_downstream_on_terminal:
                        await _close_downstream(websocket, close_code, close_reason)
                    return
                if step.skip_downstream:
                    continue

        t_down = active_downstream_task
        t_up = asyncio.create_task(upstream_to_downstream())
        owned_tasks.add(t_up)
        tasks = {t_down, t_up}
        try:
            done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        except asyncio.CancelledError:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
        if (
            t_down in done
            and result.outcome == "connected"
            and not tracker.response_completed
            and not tracker.response_failed
        ):
            result.outcome = "client_disconnected"
            result.error_detail = "client disconnected"
        for task in done:
            exc = task.exception()
            if exc is None or result.request_finalized:
                continue
            if isinstance(exc, WebSocketDisconnect):
                if tracker.response_completed:
                    result.ok = True
                    result.outcome = "success"
                elif tracker.response_failed:
                    result.outcome = "stream_upstream_error"
                    result.error_detail = tracker.stream_error_message or "upstream stream error"
                else:
                    result.outcome = "client_disconnected"
                    result.error_detail = "client disconnected"
                continue
            if isinstance(exc, BusinessTimeoutError):
                result.outcome = exc.outcome
                result.error_detail = exc.outcome
                continue
            result.outcome = "transport_error"
            result.error_detail = f"websocket relay error: {exc}"

        return await finalize_accepted_request()

    finally:
        for task in owned_tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*owned_tasks, return_exceptions=True)


async def _schedule_search_turn(websocket, body, request_id, api_key_name, client_ip, fp_query):
    msg_count, tool_count = _count_msg_tool(body, "responses")
    headers = _sanitize_headers(dict(websocket.headers))
    log_body = {k: v for k, v in body.items() if not k.startswith("_")}

    async def insert_pending():
        await asyncio.to_thread(
            log_db.insert_pending, request_id, client_ip, api_key_name,
            body.get("model"), True, msg_count, tool_count, headers, log_body,
            fingerprint=fp_query, ingress_protocol="responses_ws",
        )

    try:
        route = scheduler.schedule(
            body, api_key_name=api_key_name, client_ip=client_ip,
            ingress_protocol="responses", fp_query=fp_query,
        )
        model = str(body.get("model") or "")
        unknown = _model_never_supported(model) if not route else False
        skip_log = scheduler.skip_no_route_log(model, route, model_never_supported=unknown)
        if not route:
            kind = scheduler.client_error_kind(route, body, unknown=unknown)
            if kind:
                await apikey_guard.failure(api_key_name, kind, model)
    except Exception:
        await insert_pending()
        raise
    if not skip_log:
        await insert_pending()
    return route, skip_log


async def _run_search_ws_session(
    websocket, *, body, schedule_result, request_id, api_key_name, client_ip,
    start_time, start_monotonic, allowed_models, api_key_lease=None, skip_request_log=False,
):
    """Search sockets use exactly the HTTP ownership/continuation state machine.

    The scheduler still chooses each actual candidate/transport; no function is
    exposed until all Parrot-owned calls in that round have been consumed.
    """
    from .. import failover as runtime, search_tool_policy
    lease = api_key_lease
    while True:
        if not schedule_result and not skip_request_log:
            failure = scheduler.route_failure(schedule_result, str(body.get("model") or ""))
            try:
                await asyncio.to_thread(log_db.finish_error, request_id, failure.message, 0,
                                        http_status=failure.status, total_ms=None,
                                        request_elapsed_ms=int((time.monotonic() - start_monotonic) * 1000))
                await _send_route_failure(websocket, failure)
            finally:
                if lease is not None:
                    await lease.release()
            return True
        if lease is None:
            try:
                lease = await apikey_limiter.acquire(api_key_name, None)
            except apikey_limiter.ApiKeyLimitError as exc:
                await _send_request_invalid_error_frame(websocket, exc.message, status=429)
                return True
        if schedule_result and (block := apikey_guard.restriction(api_key_name)) is not None:
            try:
                await _reject_pending_key(websocket, block, request_id, start_monotonic)
            finally:
                await lease.release()
            return True
        if body.get("generate") is False:
            # A later warmup cannot stay on the HTTP search runner. Return
            # ownership to native WS routing, which can also reject HTTP-only
            # candidates without dispatching a billable generation.
            try:
                return await _run_ws_failover(
                    websocket, first_obj={"type": "response.create", **{
                        key: value for key, value in body.items() if not key.startswith("_")}},
                    schedule_result=schedule_result, body=body, request_id=request_id,
                    api_key_name=api_key_name, client_ip=client_ip, start_time=start_time,
                    start_monotonic=start_monotonic, fp_query=None,
                    allowed_models=allowed_models, api_key_lease=lease,
                    skip_request_log=skip_request_log,
                )
            finally:
                await lease.release()
        async def invoke(round_body):
            nonlocal schedule_result
            response = await runtime.run_failover(
                schedule_result, round_body, request_id, api_key_name, client_ip,
                bool(round_body.get("stream")), start_time, ingress_protocol="responses",
                start_monotonic=start_monotonic, skip_request_log=skip_request_log,
            )
            schedule_result = search_tool_policy.advance_route(schedule_result, response)
            return response
        managed = search_tool_policy.needs_loop(body)

        async def relay_response():
            response = None
            terminal_seen = False
            buf = b""
            try:
                if managed:
                    response = search_tool_policy.stream(
                        body, "responses", invoke, request_id=request_id, api_key_name=api_key_name,
                    )
                else:
                    # No private round to hide: forward actual SSE immediately.
                    response = await invoke({**body, "stream": True})
                if not hasattr(response, "body_iterator"):
                    obj = json.loads(response.body)
                    if response.status_code >= 400:
                        controls_task.cancel()
                        await asyncio.gather(controls_task, return_exceptions=True)
                        await _send_downstream(websocket, _dump_frame({"type": "error", **obj}))
                        return False
                    iterator = local_web_tools._iter_openai_response_sse(obj)
                else:
                    iterator = response.body_iterator
                async for chunk in iterator:
                    buf += chunk if isinstance(chunk, bytes) else chunk.encode()
                    buf, blocks = upstream.split_sse_events(buf.replace(b"\r\n", b"\n"))
                    for block in blocks:
                        _event, data = upstream.parse_sse_event_bytes(block)
                        if data is not None:
                            if data.get("type") in {"response.completed", "response.failed", "response.incomplete", "error"}:
                                # Stop the active-turn reader before publishing
                                # terminal output; the client may immediately
                                # start the next sequential response.
                                controls_task.cancel()
                                await asyncio.gather(controls_task, return_exceptions=True)
                                if not terminal_seen and data["type"] == "response.completed":
                                    await apikey_guard.success(api_key_name)
                                terminal_seen = True
                            await _send_downstream(websocket, _dump_frame(data))
                            if not managed and data.get("type") == "response.completed":
                                saved = dict(body)
                                search_tool_policy._append(saved, data.get("response") or {}, [], "responses")
                                reference = str((data.get("response") or {}).get("id") or "")
                                search_tool_policy._remember(saved, "responses", api_key_name, [reference])
                return True
            finally:
                if hasattr(response, "body_iterator") and hasattr(response.body_iterator, "aclose"):
                    await response.body_iterator.aclose()

        async def receive_controls():
            # Keep reading even while a private search/model round produces no
            # visible bytes. Otherwise disconnects retain the work and leases.
            while True:
                msg = await websocket.receive()
                if msg.get("type") == "websocket.disconnect":
                    return "disconnect"
                raw = msg.get("text") if msg.get("text") is not None else msg.get("bytes")
                try:
                    obj = _loads_frame(raw) if raw is not None else None
                except Exception:
                    obj = None
                typ = obj.get("type") if isinstance(obj, dict) else None
                if typ == "response.cancel":
                    return "cancel"
                if typ == "response.processed":
                    continue
                await _send_request_invalid_error_frame(
                    websocket,
                    "a response is already in progress on this websocket"
                    if typ == "response.create" else "unsupported websocket control frame",
                    param="type",
                )

        relay_task = asyncio.create_task(relay_response())
        controls_task = asyncio.create_task(receive_controls())
        tasks = {relay_task, controls_task}
        try:
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            if controls_task in done and not controls_task.cancelled():
                control = controls_task.result()
                relay_task.cancel()
                await asyncio.gather(relay_task, return_exceptions=True)
                if control == "cancel":
                    await _close_downstream(websocket, 1000, "response cancelled")
                return True
            if not await relay_task:
                return True
        except WebSocketDisconnect:
            return True
        finally:
            for pending in tasks:
                if not pending.done():
                    pending.cancel()
            try:
                await asyncio.gather(*tasks, return_exceptions=True)
            finally:
                await lease.release()
                lease = None
        next_turn = await _receive_next_response_create(
            websocket, channel=None, allowed_models=allowed_models,
            api_key_name=api_key_name, client_ip=client_ip,
            session_idle_timeout=float((config.get().get("timeouts") or {}).get("idle", 120)),
        )
        if next_turn is None:
            return True
        _obj, body, fp_query = next_turn
        body = search_tool_policy.restore_replay(body, "responses", api_key_name)
        start_time, start_monotonic, request_id = time.time(), time.monotonic(), str(uuid.uuid4())
        schedule_result, skip_request_log = await _schedule_search_turn(
            websocket, body, request_id, api_key_name, client_ip, fp_query,
        )


async def _build_ws_upstream_request(
    ch: Channel,
    body: dict,
    resolved_model: str,
    *,
    websocket: WebSocket,
) -> UpstreamRequest:
    if isinstance(ch, OpenAIOAuthChannel):
        # Reuse the OAuth channel's Codex transform/header logic. This returns
        # an HTTP UpstreamRequest; for WS we only need its URL base + headers.
        req = await ch.build_upstream_request(
            body, resolved_model, ingress_protocol="responses",
            defer_device_fingerprint=True,
            responses_transport="websocket",
        )
        ws_url = _http_url_to_ws(req.url)
        headers = _merge_ws_headers(
            req.headers,
            websocket,
            preserve_upstream_user_agent=True,
        )
        # Re-project after generic WS header merging so native downstream
        # identity/turn-state carriers cannot overwrite the selected OAuth scope.
        snapshot = (req.translator_ctx or {}).get("codex_identity_snapshot")
        if snapshot is None:
            raise ValueError("native Codex WS is missing its identity snapshot")
        headers, _ = project_snapshot(
            snapshot,
            headers,
            None,
            direct_installation_header=codex_responses_direct_installation_header(
                ws_url, _openai_oauth_provider_cfg(),
            ),
            create_client_metadata=False,
        )
        oauth_manager.observe_request_credentials(ch, req, headers=headers)
        return UpstreamRequest(
            url=ws_url,
            headers=headers,
            body=b"",
            translator_ctx=dict(req.translator_ctx or {}),
            dispatch_metadata=req.dispatch_metadata,
        )

    # Third-party OpenAI Responses API channel. Only same-protocol channels are
    # valid here; chat upstream cannot speak Responses WS.
    req = await ch.build_upstream_request(body, resolved_model, ingress_protocol="responses")
    headers = _merge_ws_headers(req.headers, websocket)
    oauth_manager.observe_request_credentials(ch, req, headers=headers)
    return UpstreamRequest(
        url=_http_url_to_ws(req.url),
        headers=headers,
        body=b"",
        dynamic_tool_map=req.dynamic_tool_map,
        translator_ctx=req.translator_ctx,
        dispatch_metadata=req.dispatch_metadata,
    )


def _merge_ws_headers(
    upstream_headers: dict[str, str],
    websocket: WebSocket,
    *,
    preserve_upstream_user_agent: bool = False,
) -> dict[str, str]:
    return merge_responses_ws_headers(
        upstream_headers,
        websocket.headers,
        forward_client_headers=_FORWARD_CLIENT_HEADERS,
        preserve_upstream_user_agent=preserve_upstream_user_agent,
    )


def _http_url_to_ws(url: str) -> str:
    return http_url_to_ws(url)


async def _connect_upstream_ws(
    url: str,
    *,
    headers: dict[str, str],
    connector,
    proxy_bytes: _WsProxyBytes,
    open_timeout: float,
    timing: WsAttemptTiming,
    round_timeouts: RoundTimeouts,
    reject_redirects: bool = False,
):
    from ..transports.ws_runtime import RejectRedirectConnect
    return await connect_upstream_ws(
        url,
        headers=headers,
        connector=connector,
        proxy_bytes=proxy_bytes,
        open_timeout=open_timeout,
        timing=timing,
        round_timeouts=round_timeouts,
        open_socket_func=_open_socket_via_ss2022,
        connect_func=RejectRedirectConnect if reject_redirects else None,
    )


async def _open_socket_via_ss2022(
    url: str,
    connector: SS2022Connector,
    proxy_bytes: _WsProxyBytes,
    *,
    timeout: float,
):
    return await open_socket_via_ss2022(
        url, connector, proxy_bytes, timeout=timeout,
    )


def _ws_proxy_route_kwargs(ch: Channel, resolved_model: str) -> dict:
    return ws_route_kwargs(ch, resolved_model)


def _resolve_ws_route_chain(ch: Channel, resolved_model: str) -> list[tuple[str, Any | None]]:
    return resolve_ws_route_chain(ch, resolved_model)


def _legacy_socks5_connector() -> SOCKS5Connector | None:
    return legacy_socks5_connector()


def _pick_non_direct_proxy_name(ch: Channel, resolved_model: str) -> str | None:
    try:
        from ..proxy import manager as pm
        pm.init()
        if pm.is_configured():
            target = pm.resolve_proxy_target(**_ws_proxy_route_kwargs(ch, resolved_model))
            for name in pm.expand_target(target):
                conn = pm.get_connector(name)
                if conn is not None and getattr(conn, "type", "") != "direct":
                    return name
    except Exception:
        pass
    if _legacy_socks5_connector() is not None:
        return "legacy-socks5"
    return None


def _maybe_record_codex_ws_snapshot(
    ch: Channel, ws_response: Any, translator_ctx: dict | None = None,
) -> None:
    if not isinstance(ch, OpenAIOAuthChannel) or ws_response is None:
        return
    try:
        headers_obj = getattr(ws_response, "headers", None)
        if not headers_obj:
            return
        headers = flatten_ws_response_headers(headers_obj)
        from .. import failover
        # Reuse HTTP failover's response-header path so passive quota snapshot,
        # threshold auto-disable, and notification behavior stay identical.
        fake_resp = type("_WsResp", (), {"headers": headers})()
        failover._maybe_record_codex_snapshot(ch, fake_resp, translator_ctx)
    except Exception as exc:
        print(f"[responses_ws] codex metadata record failed: {type(exc).__name__}")


def _capture_codex_response_event(
    ch: Channel | None, translator_ctx: dict | None, frame: str | bytes, *,
    quota_trial: quota_recovery.Trial | None = None,
) -> bool:
    captured = capture_turn_state_event(translator_ctx, frame)
    if isinstance(ch, OpenAIOAuthChannel):
        oauth_manager.observe_openai_response_event(
            ch.account_key, frame, translator_ctx,
        )
        # Both first-visible and accepted-stream readers use this callback.
        # Keep native WS passthrough unchanged while sharing the same guarded
        # quota observation path as HTTP->WS (including family sampling).
        try:
            event = json.loads(frame)
        except (TypeError, ValueError, UnicodeDecodeError):
            event = None
        if isinstance(event, dict) and event.get("type") == "codex.rate_limits":
            from .. import failover
            with quota_recovery.bound(quota_trial):
                failover._maybe_record_codex_rate_limits_event(ch, event)
    return captured


def _apply_ws_error_health(result, ch, resolved_model) -> None:
    from ..failover import _apply_codex_error_policy, apply_antigravity_service_pause
    if apply_antigravity_service_pause(ch, resolved_model, result):
        return
    capture_error_advice(result, codex=isinstance(ch, OpenAIOAuthChannel))
    if getattr(result, "quota_trial_failed", False) or _apply_codex_error_policy(ch, resolved_model, result):
        return
    if result.error_code in WS_RESET_CODES:
        result.outcome = "connection_lifecycle"
    finalize_policy.apply_error_health_effects(
        finalize_policy.error_plan(result.outcome, failure_policy="runtime", http_status=result.http_status),
        scorer=scorer, cooldown=cooldown, channel_key=channel_state.effect_key(ch),
        model=resolved_model, error_detail=result.error_detail, connect_ms=result.connect_ms,
        cooldown_until=(result.cooldown_until if result.http_status == 429 else None),
    )


async def _finalize_ws_attempt_after_accept(
    result: _WsAttemptResult,
    ch: Channel,
    resolved_model: str,
    request_id: str,
    retry_count_so_far: int,
    affinity_hit: int,
    start_time: float,
    start_monotonic: float,
) -> None:
    _apply_ws_error_health(result, ch, resolved_model)
    await asyncio.shield(asyncio.to_thread(
        log_db.finish_error,
        request_id,
        (result.error_detail or result.outcome)[:4000],
        retry_count_so_far,
        final_channel_key=ch.key,
        final_channel_type=ch.type,
        final_model=resolved_model,
        connect_ms=result.connect_ms,
        first_token_ms=result.first_byte_ms,
        idle_ms=result.idle_ms,
        total_ms=result.total_ms,
        final_round_id=result.round_id,
        request_elapsed_ms=int((time.monotonic() - start_monotonic) * 1000),
        http_status=_http_status_from_ws_outcome(result),
        affinity_hit=affinity_hit,
        response_signals=getattr(result, "response_signals", None),
        http_header_model=getattr(result, "http_header_model", None),
        response_body=result.response_text or None,
        usage=result.usage,
        usage_observed=result.usage_observed,
        upstream_protocol=getattr(ch, "protocol", "openai-responses"),
        upstream_transport=result.upstream_transport,
        proxy_name=result.proxy_name,
        proxy_bytes_up=result.proxy_bytes.up,
        proxy_bytes_down=result.proxy_bytes.down,
        status=(
            "cancelled"
            if result.outcome in ("cancelled", "client_disconnected")
            else "error"
        ),
    ))


def _write_responses_affinity(
    *,
    api_key_name: str,
    client_ip: str,
    body: dict,
    response_id: Optional[str],
    output_items: list[dict],
    channel_key: str,
    resolved_model: str,
    client_key: Optional[str],
    translator_ctx: Optional[dict] = None,
) -> None:
    try:
        if channel_state.is_deleted(channel_key):
            return
        channel_key = channel_state.resolve(channel_key)
        cur_input = resolve_current_input_items(body or {})
        fp_write = fingerprint.fingerprint_write_responses(
            api_key_name or "", client_ip or "", cur_input, output_items,
        )
        prompt_cache_key = str((body or {}).get("prompt_cache_key") or "") or None
        if fp_write:
            affinity.upsert(
                fp_write, channel_key, resolved_model,
                prompt_cache_key=prompt_cache_key,
            )
        if response_id:
            try:
                from ..openai import store as openai_store
                if openai_store.is_enabled():
                    openai_store.save(
                        str(response_id),
                        str((body or {}).get("previous_response_id") or "") or None,
                        api_key_name=api_key_name or "",
                        model=resolved_model,
                        channel_key=channel_key,
                        input_items=cur_input,
                        output_items=output_items,
                    )
            except Exception:
                pass
        if client_key:
            affinity.client_upsert(client_key, channel_key, resolved_model)
    except Exception:
        pass


def _request_body_from_ws_create(obj: dict) -> dict:
    return request_body_from_ws_create(obj)


def _sync_prompt_cache_key_to_ws_create(obj: dict, body: dict) -> None:
    sync_prompt_cache_key_to_ws_create(obj, body)


def _sync_translated_body_to_ws_create(obj: dict, body: dict) -> None:
    sync_translated_body_to_ws_create(obj, body)


def _map_ws_create_frame_for_upstream(obj: dict, model: str, *, channel: Channel | None = None) -> dict:
    return map_ws_create_frame_for_upstream(obj, model, channel=channel)


def _loads_frame(raw: str | bytes) -> Any:
    memory_reclaim.note(len(raw))
    return loads_frame(raw)


def _dump_frame(obj: dict) -> str:
    return dump_frame(obj)


def _identity_expose_frame(data: str | bytes, state: ProtocolIdentityMap) -> str | bytes:
    return identity_expose_frame(data, state)


def _identity_log_text(text: str, state: ProtocolIdentityMap) -> str:
    return identity_log_text(text, state)


async def _send_downstream(websocket: WebSocket, data: str | bytes) -> None:
    if isinstance(data, bytes):
        await websocket.send_bytes(data)
    else:
        await websocket.send_text(data)


async def _send_request_invalid_error_frame(
    websocket: WebSocket,
    message: str,
    *,
    code: str = "invalid_request_error",
    param: str | None = None,
    status: int = 400,
) -> None:
    if websocket.application_state == WebSocketState.DISCONNECTED:
        return
    try:
        await _send_downstream(websocket, _dump_frame({
            "type": "error",
            "status": int(status),
            "error": {
                "type": "invalid_request_error",
                "code": code,
                "message": message,
                **({"param": param} if param is not None else {}),
            },
            # Compatibility fields for older Parrot/OpenAI-compatible clients.
            "code": code,
            "message": message,
            "param": param,
            "sequence_number": 0,
            "error_type": "invalid_request_error",
        }))
    except Exception:
        pass


async def _send_context_length_error_frame(websocket: WebSocket, message: str) -> None:
    await _send_request_invalid_error_frame(
        websocket,
        message,
        code=protocol_errors.CONTEXT_LENGTH_EXCEEDED_CODE,
    )


async def _reject_active_turn(websocket, failure, request_id, client_ip, api_key_name,
                              body, fp_query, start_time, start_monotonic):
    headers = _sanitize_headers(dict(websocket.headers))
    msg_count, tool_count = _count_msg_tool(body, "responses")

    def record():
        log_db.insert_pending(
            request_id, client_ip, api_key_name, body.get("model"), True, msg_count, tool_count, headers,
            {k: v for k, v in body.items() if not k.startswith("_")}, fingerprint=fp_query,
            ingress_protocol="responses_ws", created_at=start_time,
            reasoning_effort=log_db.extract_reasoning_effort(body, "responses_ws"),
            fast_mode=log_db.extract_fast_mode(body, "responses_ws", headers),
        )
        log_db.finish_error(request_id, failure.message, 0, http_status=failure.status, total_ms=None,
                            request_elapsed_ms=int((time.monotonic() - start_monotonic) * 1000))

    await await_ws_owned(asyncio.to_thread(record))
    await _send_route_failure(websocket, failure)


async def _send_route_failure(websocket, failure: scheduler.RouteFailure) -> None:
    if failure.status == 400:
        await _send_request_invalid_error_frame(websocket, failure.message, code=failure.code)
    else:
        await _send_terminal_error_frame(websocket, failure.message, failure.status,
                                         code=failure.code, retry_after=failure.retry_after)
    await _close_downstream(websocket, 4000 + failure.status, failure.message)


async def _send_terminal_error_frame(
    websocket: WebSocket, message: str, http_status: int, *, code: str | None = None, retry_after: int | None = None,
) -> None:
    if websocket.application_state == WebSocketState.DISCONNECTED:
        return
    error_type = (
        "authentication_error" if http_status == 401 else
        "permission_error" if http_status == 403 else
        "payment_required" if http_status == 402 else
        "not_found_error" if http_status == 404 else
        "rate_limit_error" if http_status == 429 else
        "api_error"
    )
    try:
        await _send_downstream(websocket, _dump_frame({
            "type": "error",
            "status": int(http_status),
            **({"retry_after": retry_after} if retry_after else {}),
            "error": {
                "type": error_type,
                "code": code or error_type,
                "message": message,
            },
            "code": code or error_type,
            "message": message,
            "param": None,
            "sequence_number": 0,
            "error_type": error_type,
        }))
    except Exception:
        pass


async def _close_downstream(websocket: WebSocket, code: int, reason: str = "") -> None:
    if websocket.application_state == WebSocketState.DISCONNECTED:
        return
    try:
        await websocket.close(code=code, reason=_trim_reason(reason))
    except Exception:
        pass


def _frame_size(data: str | bytes) -> int:
    return ws_frame_size(data)


def _safe_int(v: Any, default: int = 0) -> int:
    try:
        return int(v)
    except Exception:
        return default


def _format_ws_error(evt: dict) -> str:
    return format_responses_ws_error(evt)


def _ws_event_type(data: str | bytes) -> str:
    return ws_event_type(data)


def _is_ws_visible_event_type(event_type: str) -> bool:
    # Keep the WS lock boundary aligned with HTTP/SSE Responses failover:
    # metadata/control events are not enough; only real assistant/tool output
    # makes the attempt irreversible.
    return is_responses_ws_visible_event_type(event_type)


async def _recv_until_first_visible_ws_event(
    upstream_ws,
    tracker: _WsTracker,
    pending_visible: list[str | bytes],
    channel_key: str,
    first_wait: float,
    *,
    channel: Channel | None,
    deadline_ts: float,
    idle_timeout: int,
    result: _WsAttemptResult,
    proxy_bytes: _WsProxyBytes,
    translator_ctx: Optional[dict],
    timing: WsAttemptTiming,
    round_timeouts: RoundTimeouts,
    timeout_label_seconds: float | int | None = None,
    commit_retryable_errors: bool = False,
    quota_trial: quota_recovery.Trial | None = None,
) -> str | bytes | None:
    step = await read_until_first_responses_ws_visible_event(
        upstream_ws,
        tracker,
        channel_key=channel_key,
        deadline_ts=deadline_ts,
        first_wait=first_wait,
        idle_timeout=idle_timeout,
        proxy_bytes=proxy_bytes,
        parse_wrapped_errors=True,
        commit_retryable_errors=commit_retryable_errors,
        timeout_detail_mode="event",
        timeout_label_seconds=timeout_label_seconds if timeout_label_seconds is not None else first_wait,
        use_tracker_error_detail=True,
        on_text_frame=lambda frame: _capture_codex_response_event(
            channel, translator_ctx, frame, quota_trial=quota_trial,
        ),
        timing=timing,
        round_timeouts=round_timeouts,
    )
    pending_visible.extend(step.pending)
    _apply_ws_snapshot(result, timing, terminal=False)
    if step.ok:
        result.ok = True
        result.outcome = "success"
    elif step.outcome is not None:
        result.outcome = step.outcome
        result.error_detail = step.error_detail
        result.error_code = step.error_code
        result.http_status = step.http_status
        result.error_advice = step.error_advice
        if step.error_advice is not None:
            result.retry_after_seconds = remaining_retry_delay(step)
            result.cooldown_until = step.error_advice.cooldown_until
    if step.dispatch_committed:
        result.dispatch_committed = True
    if step.closed_after_accept:
        result.closed_after_accept = True
    return step.visible_frame


def _invalid_status_detail(exc: InvalidStatus) -> str:
    resp = getattr(exc, "response", None)
    status = getattr(resp, "status_code", None)
    body = ""
    try:
        body = getattr(resp, "body", b"") or b""
        if isinstance(body, bytes):
            body = body.decode("utf-8", errors="replace")
    except Exception:
        body = ""
    return f"HTTP {status}: {body[:1000]}" if status else str(exc)


def _http_status_from_ws_outcome(result: Optional[_WsAttemptResult]) -> int:
    return responses_ws_http_status_from_attempt(result)


def _aggregate_failed_candidate_status(statuses: list[int]) -> int:
    """Apply finite terminal rules; zero is the narrow HTML403 generic marker."""
    if not statuses:
        return 503
    if set(statuses) == {0}:
        return 403
    unique = {status for status in statuses if status != 0}
    if unique == {401}:
        return 401
    if unique <= {401, 403}:
        return 403
    if unique == {402}:
        return 402
    if unique == {404}:
        return 404
    if unique == {429}:
        return 429
    return 503


def _safe_terminal_failure_message(http_status: int, *, attempted: bool) -> str:
    if not attempted:
        return "No upstream candidates are available"
    summaries = {
        401: "All upstream candidates rejected authentication",
        402: "All upstream candidates reported insufficient balance",
        403: "All upstream candidates denied permission",
        404: "All upstream candidates reported the requested resource was not found",
        429: "All upstream candidates are rate limited",
    }
    return summaries.get(http_status, "Upstream candidates failed")


def _ws_close_code_for_http(status: int) -> int:
    return ws_close_code_for_http_status(status)


def _trim_reason(reason: str, limit: int = 120) -> str:
    # WebSocket close reason is capped at 123 bytes. Keep a little margin.
    text = str(reason or "")
    raw = text.encode("utf-8", errors="replace")
    if len(raw) <= limit:
        return text
    return raw[:limit].decode("utf-8", errors="ignore")


def _websocket_client_ip(websocket: WebSocket) -> str:
    try:
        return get_client_ip(websocket)
    except Exception:
        try:
            return websocket.client.host if websocket.client else "?"
        except Exception:
            return "?"


def _is_ws_capable_channel(ch: Channel) -> bool:
    # WebSocket /v1/responses can only connect to upstreams that speak
    # OpenAI Responses WS. HTTP/SSE can translate responses↔chat, but there is
    # no equivalent WS transport for /v1/chat/completions; filter those
    # candidates before retry accounting/scoring so they are not treated as
    # failed channels.
    return getattr(ch, "protocol", "anthropic") in ("openai-responses", "gemini")
