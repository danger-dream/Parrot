"""故障转移主循环。

设计（docs/07）：
  - 向下游发送任何字节前为"可切换"区（未发首包）；发出后锁定当前渠道。
  - 流式首包成功解析通过 safety check（黑名单、上游 error JSON）才开始回写下游。
  - 四段超时独立：connect / first_byte / idle / total。
  - OAuth 渠道 401/403 尝试 force_refresh 后同渠道重试一次；刷失败标 auth_error。
"""

from __future__ import annotations

from src import notifications
from src.notifications import reporting
from src.notifications.events import Effect

import asyncio
import json
import math
import os
import random
import re
import time
import traceback
import uuid
from contextlib import asynccontextmanager, nullcontext
from dataclasses import dataclass
from typing import Optional, Any

import httpx
import websockets
from fastapi.responses import JSONResponse, Response, StreamingResponse
from websockets.exceptions import InvalidStatus

import threading

from . import (
    affinity, apikey_guard, blacklist, channel_state, compact_rescue, concurrency, config, cooldown, error_rule_effects, error_rules,
    errors, fingerprint,
    local_web_tools, log_db, model_mapping, model_metadata, model_pricing, model_reroute, model_state, notifier, oauth_errors, oauth_manager, quota_errors, scorer, state_db,
    token_counter, upstream,
)
from .channel.base import Channel, UpstreamDispatchMetadata
from .oauth import quota_recovery
from .providers.workbuddy_errors import QUOTA_CODES as WORKBUDDY_QUOTA_CODES
from .channel.openai_oauth_channel import OpenAIOAuthChannel
from .transform import cc_account_isolation as cc_isolation, cc_mimicry
from .openai import compaction_owner, deepseek_reasoning, reasoning_replay, turn_queue
from .openai.recovery import capture_error_advice, remaining_retry_delay, rebuild_full_request, WS_RESET_CODES
from .openai.transform.guard import GuardError
from .openai.codex_identity import (
    ACCOUNT_CONTEXTS_KEY,
    TURN_LEASES_KEY,
    capture_turn_state_event,
    release_request_turn_serialization,
)
from .openai.codex_identity_mapper import ProtocolIdentityMap
from .openai.responses_ws_runtime import (
    codex_ws_message,
    flatten_ws_response_headers,
    identity_expose_frame,
    identity_log_text,
    order_codex_ws_frame,
    prepare_oauth_responses_ws_request_parts,
)
from .proxy.connector import SOCKS5Connector, SS2022Connector
from .oauth import openai as openai_provider
from .providers import registry as provider_registry
from .providers.antigravity_errors import (
    GoogleErrorObservation, parse_antigravity_429, parse_antigravity_error, safe_error_message, present_error,
)
from .protocols import finalize as finalize_policy
from .protocols import errors as protocol_errors
from .protocols.usage import openai_envelope_containers
from .protocols.runtime import (
    AttemptResult,
    DEFAULT_TRANSIENT_RETRY_DELAYS_S,
    MAX_CONFIGURED_TRANSIENT_RETRIES,
    apply_non_stream_response_translator,
    bounded_account_quota_error,
    configured_transient_retry_delays,
    connection_lifecycle_outcome,
    exception_text,
    failover_final_http_status,
    is_context_1m_credit_error,
    is_responses_ws_visible_event_type,
    json_error_for_ingress,
    parse_retry_after_seconds,
    retry_after_cooldown_until,
    prepare_non_stream_response,
    recovery_retry_allowed,
    is_context_length_exceeded_error,
    is_invalid_encrypted_content_error,
    is_html_error_document,
    retryable_transient_error_kind,
    responses_ws_error_detail,
    transient_retry_allowed,
    transient_retry_limit,
    request_invalid_result_if_needed,
    workbuddy_request_rejection,
    antigravity_request_failure,
    retry_body_without_encrypted_content,
    retry_body_without_context_1m,
    sse_error_for_ingress,
    upstream_ws_http_status_from_attempt,
)
from .scheduler import ScheduleResult, queue_failure
from .transports import (
    aggregate_stream_as_non_stream_response,
    close_proxy_client,
    close_response_context,
    finalize_opened_http_response,
    http_url_to_ws,
    open_response_with_proxy_chain,
    prepare_stream_response_start,
    read_next_responses_ws_step,
    read_until_first_responses_ws_visible_event,
    read_http_error_response,
    read_next_stream_step,
    read_non_stream_body,
    ManagedWsConnection,
    BusinessTimeoutError,
    RoundTimeouts,
    WsAttemptTiming,
    WsProxyBytes,
    await_ws_owned,
    connect_upstream_ws,
    legacy_socks5_connector,
    open_socket_via_ss2022,
    resolve_ws_route_chain,
    wait_ws_round_io,
    ws_event_type,
    ws_frame_size,
)
from .transports import policy as transport_policy
from .transports.http_runtime import request_body_bytes, upload_min_kbps
from .transports.timing import upload_budget_seconds


# ─── OpenAI Codex 响应头 snapshot 节流 ───────────────────────────
#
# ChatGPT internal API 把 rate-limit 放在每次请求的 response header 里，没有
# 独立 usage 端点。为避免每次请求都写一次 state_db，按账号/数据族 30s 节流。
# 快照持久化属于旁路能力，异常不得影响主请求链路。

_CODEX_SNAPSHOT_WRITE_INTERVAL_S = 30.0
_codex_snapshot_last: dict[str, float] = {}
_codex_snapshot_family_last: dict[str, dict[str, float]] = {}
_codex_snapshot_lock = threading.Lock()
_codex_snapshot_inflight: set[str] = set()


def _live_oauth_effect(function):
    """Short response-side effects cannot cross a delete/re-add boundary."""
    from functools import wraps
    @wraps(function)
    def guarded(ch, *args, **kwargs):
        with oauth_manager.account_generation_guard(getattr(ch, "state_key", None)) as current:
            if current:
                return function(ch, *args, **kwargs)
    return guarded


@_live_oauth_effect
def _maybe_record_codex_snapshot(
    ch: Channel, resp: Any, translator_ctx: dict | None = None,
    *, snapshot: dict | None = None,
) -> None:
    if (not isinstance(ch, OpenAIOAuthChannel)
            or not quota_recovery.accepts_response_signals(quota_recovery.current_trial())):
        return
    try:
        if resp is not None:
            oauth_manager.observe_openai_response_metadata(
                ch.account_key, resp.headers, translator_ctx,
            )
        snap = snapshot or (
            openai_provider.parse_rate_limit_headers(dict(resp.headers))
            if resp is not None else None
        )
        if not snap:
            return
        quota_recovery.observe_codex_family(snap)
        account_key = getattr(ch, "account_key", None) or ch.email
        email = ch.email

        # Auto-disable is based on this response, not on whether the auxiliary
        # SQLite snapshot can be persisted. A BUSY/FULL/READONLY cache must
        # never leave an explicitly over-limit account enabled.
        _maybe_auto_disable_by_codex_snapshot(account_key, email, snap)
        if resp is None or getattr(resp, "status_code", getattr(resp, "status", 200)) < 400:
            from .openai import credit_notifications
            credit_notifications.observe(account_key, snapshot=snap)

        # throttle bucket 用 account_key 作 key；OpenAI 同一邮箱可能有多个
        # workspace，不能按 email 合并。只在成功写入后推进 last；inflight
        # 防止多个并发响应同时穿透，但写失败会立刻允许下一次重试。
        now = time.time()
        # Independent families (and partial credits) must not consume each
        # other's sample. Filter the snapshot before writing so a new reserve
        # sample does not also refresh a throttled codex window's clock.
        families = {
            str(item["limit_id"]): item for item in snap.get("rate_limits") or []
            if isinstance(item, dict) and item.get("limit_id")
            and (item.get("primary") or item.get("secondary") or item.get("limit_name"))
        }
        components = set(families)
        has_default_window = any(
            snap.get(f"{name}_{suffix}") is not None
            for name in ("primary", "secondary")
            for suffix in ("used_pct", "reset_sec", "reset_at", "window_min")
        )
        if has_default_window or snap.get("primary_over_secondary_pct") is not None:
            components.add("codex")
        credits = snap.get("credits") or {}
        components.update(f"credits:{key}" for key, value in credits.items() if value is not None)
        if snap.get("rate_limit_reached_type") is not None:
            components.add("reached")
        # Do not retain an older positive credit sample for 30s after depletion.
        # Positive balances still use normal sampling; only terminal credit
        # facts bypass the throttle for opted-in accounts.
        credit_depleted = credits.get("has_credits") is False
        try:
            balance = float(credits["balance"])
            credit_depleted |= balance <= 0
        except (KeyError, TypeError, ValueError):
            pass
        urgent_credits = credit_depleted and (oauth_manager.get_account(account_key) or {}).get("allowCredits") is True
        with _codex_snapshot_lock:
            last = _codex_snapshot_last.get(account_key)
            clocks = _codex_snapshot_family_last.get(account_key, {}) if last is not None else {}
            sampled = {
                key for key in components
                if key not in clocks or last is None
                or now - min(last, clocks[key]) >= _CODEX_SNAPSHOT_WRITE_INTERVAL_S
            }
            if urgent_credits:
                sampled.update(key for key in components if key.startswith("credits:"))
            if not sampled or account_key in _codex_snapshot_inflight:
                return
            _codex_snapshot_inflight.add(account_key)
        snap = dict(snap)
        snap["rate_limits"] = [item for key, item in families.items() if key in sampled]
        snap["additional_rate_limits"] = [
            item for item in snap["rate_limits"] if item["limit_id"] != "codex"
        ]
        if "codex" not in sampled:
            for name in ("primary", "secondary"):
                for suffix in ("used_pct", "reset_sec", "reset_at", "window_min"):
                    snap.pop(f"{name}_{suffix}", None)
            snap.pop("primary_over_secondary_pct", None)
        snap["credits"] = {
            key: value for key, value in credits.items() if f"credits:{key}" in sampled
        }
        if "reached" not in sampled:
            snap.pop("rate_limit_reached_type", None)
        try:
            normalized = openai_provider.normalize_codex_snapshot(snap)
            state_db.quota_save_openai_snapshot(
                account_key, snap, normalized, email=email,
            )
        except BaseException:
            # Do not advance the throttle bucket: a following response should
            # retry the cache write instead of waiting 30 seconds.
            raise
        else:
            with _codex_snapshot_lock:
                written_at = time.time()
                _codex_snapshot_last[account_key] = written_at
                _codex_snapshot_family_last[account_key] = {
                    **clocks, **dict.fromkeys(sampled, written_at),
                }
        finally:
            with _codex_snapshot_lock:
                _codex_snapshot_inflight.discard(account_key)
    except Exception as exc:
        print(f"[failover] codex response metadata record failed: {type(exc).__name__}")


# ─── Anthropic 响应头被动采样 snapshot 节流 ──────────────────────
#
# Anthropic 在每次成功响应的响应头里带 5h/7d rate-limit utilization，
# 比主动拉 /api/oauth/usage
# 新鲜得多且无 rate-limit 成本。与 Codex 节流机制对称：按 account_key 30s
# 节流，避免每次请求都写 state_db。
#
# 注意：这条路径**只更新 five_hour_* / seven_day_* 四个字段**，不碰主动拉
# 才有的 sonnet/opus/extra 维度；详见 state_db.quota_patch_passive。

_ANTHROPIC_SNAPSHOT_WRITE_INTERVAL_S = 30.0
_anthropic_snapshot_last: dict[str, float] = {}
_anthropic_snapshot_lock = threading.Lock()
_anthropic_snapshot_inflight: set[str] = set()


@_live_oauth_effect
def _maybe_record_anthropic_snapshot(ch: Channel, resp: httpx.Response) -> None:
    # 延迟 import 避免循环依赖
    from .channel.oauth_channel import OAuthChannel
    from .anthropic.rate_limit_headers import (
        is_window_exceeded,
        parse_rate_limit_headers,
        parse_unified_limit_signal,
    )

    if not isinstance(ch, OAuthChannel):
        return
    try:
        headers = dict(resp.headers)
        patch = parse_rate_limit_headers(headers) or {}
        unified = parse_unified_limit_signal(headers)
        status_code = getattr(resp, "status_code", 200)

        if (
            status_code == 429
            and unified is not None
            and unified.get("status") == "rejected"
            and not unified.get("is_using_overage")
        ):
            rep_claim = unified.get("representative_claim")
            u_reset = unified.get("reset_iso")
            if rep_claim == "five_hour":
                patch.setdefault("five_hour_util", 100.0)
                if u_reset:
                    patch.setdefault("five_hour_reset", u_reset)
            elif rep_claim == "seven_day":
                patch.setdefault("seven_day_util", 100.0)
                if u_reset:
                    patch.setdefault("seven_day_reset", u_reset)
            elif rep_claim == "seven_day_overage_included":
                patch.setdefault("fable_util", 100.0)
                if u_reset:
                    patch.setdefault("fable_reset", u_reset)

        if not patch and unified is None:
            return
        account_key = getattr(ch, "account_key", None) or ch.email
        email = ch.email

        # Keep realtime disable/model-cooldown independent from the best-effort quota cache.
        _maybe_auto_disable_by_headers(
            account_key, ch.email, headers,
            provider="claude",
            http_status=status_code,
        )

        if not patch:
            return

        urgent = (
            status_code == 429
            or is_window_exceeded(headers, "5h")
            or is_window_exceeded(headers, "7d")
            or is_window_exceeded(headers, "7d_oi")
        )
        now = time.time()
        with _anthropic_snapshot_lock:
            last = _anthropic_snapshot_last.get(account_key, 0.0)
            if (
                (not urgent and now - last < _ANTHROPIC_SNAPSHOT_WRITE_INTERVAL_S)
                or account_key in _anthropic_snapshot_inflight
            ):
                return
            _anthropic_snapshot_inflight.add(account_key)
        try:
            state_db.quota_patch_passive(account_key, patch, email=email)
        except BaseException:
            raise
        else:
            with _anthropic_snapshot_lock:
                _anthropic_snapshot_last[account_key] = time.time()
        finally:
            with _anthropic_snapshot_lock:
                _anthropic_snapshot_inflight.discard(account_key)
    except Exception as exc:
        print(f"[failover] anthropic snapshot record failed for "
              f"{getattr(ch, 'email', '?')}: {exc}")


def forget_anthropic_snapshot(account_key_or_email: str) -> None:
    """账户删除时清 Anthropic 节流桶，避免内存无限累积。

    与 forget_codex_snapshot 对称：同时按 account_key 与拆出的 email 两个 key
    清理（兼容性保险）。
    """
    if not account_key_or_email:
        return
    key = account_key_or_email
    email = oauth_manager.account_key_to_email(key) if ":" in key else key
    with _anthropic_snapshot_lock:
        _anthropic_snapshot_last.pop(email, None)
        _anthropic_snapshot_last.pop(key, None)
        _anthropic_snapshot_inflight.discard(email)
        _anthropic_snapshot_inflight.discard(key)


# ─── 响应头超限自动禁用（2026-04-20 新增） ───────────────────────
#
# 两家 OAuth 都在每次请求时从响应头解析出 rate-limit 状态。与 `quota_monitor_loop`
# 的轮询判断相比，响应头判断是**实时**的——一旦某次请求返回已超限的头，就可以
# 立即把账号标 quota disabled，避免下一次请求再打过去被 429。
#
# 触发条件：
#   - Anthropic: surpassed-threshold=true OR utilization>=1.0（任一窗口）
#   - OpenAI  : primary/secondary used_percent ≥ disableThresholdPercent (default 95)
#
# 幂等：账号已是 disabled_reason="quota" 时不重复通知或移动恢复时间，但仍
# 持久化最新 observation generation，供并发恢复 CAS 使用。
# auth_error / user 禁用的账号不碰（保留原始禁用原因）。


def _get_quota_disable_threshold_pct() -> float:
    cfg = config.get()
    qm = cfg.get("quotaMonitor") or {}
    try:
        return float(qm.get("disableThresholdPercent", 95))
    except Exception:
        return 95.0


def _cool_claude_fable_models(
    account_key: str,
    acc: dict | None,
    headers: dict | None,
    *,
    unified: dict | None = None,
    resolved_model: str | None = None,
    fallback_until_ms: int | None = None,
    allow_fallback_pause: bool = False,
) -> bool:
    """Cool only Fable models on one Claude OAuth account without penalizing account health."""
    from datetime import datetime, timezone
    from .anthropic.rate_limit_headers import (
        H_7D_OI_RESET,
        _get_ci,
        _parse_reset_epoch_s,
        _parse_reset_iso,
        parse_rate_limit_headers,
    )

    hdrs = headers or {}
    reset_epoch_s = _parse_reset_epoch_s(_get_ci(hdrs, H_7D_OI_RESET))
    reset_iso = _parse_reset_iso(_get_ci(hdrs, H_7D_OI_RESET))
    if reset_epoch_s is None and isinstance(unified, dict) and unified.get("reset_epoch_s") is not None:
        reset_epoch_s = int(unified["reset_epoch_s"])
        reset_iso = unified.get("reset_iso") or reset_iso

    now_ms_val = int(time.time() * 1000)
    reset_ms = (
        reset_epoch_s * 1000
        if reset_epoch_s is not None and reset_epoch_s * 1000 > now_ms_val
        else None
    )
    if reset_ms is None and fallback_until_ms is not None and int(fallback_until_ms) > now_ms_val:
        reset_ms = int(fallback_until_ms)
    if reset_ms is None and allow_fallback_pause:
        reset_ms = quota_errors.finite_pause_until_ms(now_ms=now_ms_val)
    if reset_ms is None:
        return False

    if not reset_iso:
        reset_iso = datetime.fromtimestamp(reset_ms / 1000.0, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    patch = parse_rate_limit_headers(hdrs) or {}
    utilization = patch.get("fable_util") if patch.get("fable_util") is not None else 100.0

    models = set(oauth_manager.claude_fable_models(acc or {}))
    if resolved_model and oauth_manager._is_fable_model_label(resolved_model):
        models.add(resolved_model)
    elif not models and resolved_model:
        models.add(resolved_model)
    if not models:
        return False

    message = json.dumps({
        "error": {
            "code": "claude_fable_quota",
            "message": "Claude Fable scoped quota reached configured threshold",
            "scope": "fable",
            "utilization": utilization,
            "resets_at": reset_iso,
        }
    }, ensure_ascii=False, separators=(",", ":"))
    channel_key = f"oauth:{account_key}"
    cooled_new: list[str] = []
    for model_name in sorted(models):
        was_blocked = cooldown.is_blocked(channel_key, model_name)
        cooldown.record_quota_pause(channel_key, model_name, message, cooldown_until=reset_ms)
        if not was_blocked:
            cooled_new.append(model_name)
    if cooled_new:
        try:
            reporting.model_quota(
                account_key,
                pool="fable",
                models=cooled_new,
                used=utilization,
                threshold=100.0,
                reset_at=reset_iso,
            )
        except Exception:
            pass
    return True


def _maybe_auto_disable_by_headers(account_key: str, email: str,
                                   headers: dict, *, provider: str,
                                   http_status: int | None = None) -> None:
    """Anthropic 路径：5h/7d 超限整号禁用；仅 7d_oi(Fable) 超限时只冷却 Fable 模型。"""
    from . import oauth_manager
    from .anthropic.rate_limit_headers import (
        H_5H_RESET,
        H_7D_RESET,
        _get_ci,
        _parse_reset_iso,
        is_window_exceeded,
        parse_unified_limit_signal,
    )

    acc = oauth_manager.get_account(account_key)
    if acc is None:
        return

    unified = parse_unified_limit_signal(headers)
    is_429 = (http_status == 429)
    if unified is not None and unified.get("is_using_overage") and not is_429:
        return

    unified_rejected = bool(unified and unified.get("status") == "rejected")
    rep_claim = unified.get("representative_claim") if unified else None

    hit_5h = is_window_exceeded(headers, "5h") or (unified_rejected and rep_claim == "five_hour")
    hit_7d = is_window_exceeded(headers, "7d") or (unified_rejected and rep_claim == "seven_day")
    if not (hit_5h or hit_7d):
        hit_7d_oi = is_window_exceeded(headers, "7d_oi") or (
            unified_rejected and rep_claim == "seven_day_overage_included"
        )
        if hit_7d_oi:
            _cool_claude_fable_models(
                account_key,
                acc,
                headers,
                unified=unified,
                allow_fallback_pause=is_429,
            )
        return

    if acc.get("disabled_reason") not in (None, "quota"):
        return

    # 撞哪个窗口锁哪个窗口：只在撞到的窗口里取 reset；两个都撞则取 max。
    # 不会出现「只 5h 撞了却用 7d reset 锁 7 天」的不合理情况。
    reset_5h = (
        _parse_reset_iso(_get_ci(headers, H_5H_RESET))
        or (unified.get("reset_iso") if unified and rep_claim in (None, "five_hour") else None)
    ) if hit_5h else None
    reset_7d = (
        _parse_reset_iso(_get_ci(headers, H_7D_RESET))
        or (unified.get("reset_iso") if unified and rep_claim in (None, "seven_day") else None)
    ) if hit_7d else None
    latest = reset_5h
    if reset_7d and (latest is None or reset_7d > latest):
        latest = reset_7d

    now = state_db.now_ms()
    try:
        decision = oauth_manager.set_disabled_by_quota(account_key, latest, observation={
            "source": "claude_response_headers", "windows": {
                name: {"observed_at": now, "reset": reset}
                for name, hit, reset in (("five_hour", hit_5h, reset_5h), ("seven_day", hit_7d, reset_7d)) if hit
            },
        })
    except Exception as exc:
        print(f"[failover] auto-disable failed for {account_key}: {exc}")
        return
    if decision.get("state") == "disabled":
        reporting.quota(account_key, windows=[w for w, hit in (("5h", hit_5h), ("7d", hit_7d)) if hit],
                        threshold=100, reset_at=latest, source="claude_response_headers")


def _maybe_auto_disable_by_codex_snapshot(account_key: str, email: str,
                                          snap: dict) -> None:
    """OpenAI window gate, with account-local credit opt-in and shared availability."""
    from . import oauth_manager

    acc = oauth_manager.get_account(account_key)
    if acc is None or acc.get("disabled_reason") not in (None, "quota"):
        return

    if oauth_manager.openai_credits_usable(account_key, snapshot=snap):
        return

    threshold = _get_quota_disable_threshold_pct()
    def active_pct(name):
        reset_at = snap.get(f"{name}_reset_at")
        if isinstance(reset_at, (int, float)) and reset_at <= time.time():
            return None
        return snap.get(f"{name}_used_pct")
    primary_pct = active_pct("primary")
    secondary_pct = active_pct("secondary")
    over_threshold = False
    over_windows = []
    if primary_pct is not None and primary_pct >= threshold:
        over_threshold = True
        over_windows.append(f"primary {primary_pct:.0f}%")
    if secondary_pct is not None and secondary_pct >= threshold:
        over_threshold = True
        over_windows.append(f"secondary {secondary_pct:.0f}%")
    if not over_threshold:
        # Credit-only depletion fragments must reapply a cached exhausted
        # subscription gate immediately, before/independent of sample throttling.
        if acc.get("allowCredits") is True and (snap.get("credits") or snap.get("rate_limit_reached_type")):
            usage = oauth_manager.usage_from_quota_row(state_db.quota_load(account_key) or {})
            block = usage["openai"]
            times = block.setdefault("credits_observed_at", {})
            observed = snap.get("fetched_at") or state_db.now_ms()
            for key, value in (snap.get("credits") or {}).items():
                if value is not None and observed >= times.get(key, 0):
                    block["credits"][key] = value
                    times[key] = observed
            if snap.get("rate_limit_reached_type") is not None:
                block["rate_limit_reached_type"] = snap["rate_limit_reached_type"]
            oauth_manager.evaluate_and_toggle_by_usage(account_key, usage, fresh=False)
        return

    # 撞哪个窗口锁哪个窗口：只在实际超阈的窗口里取 reset_sec。
    # 不会出现「只 primary 撞了却用 secondary reset 锁到周末」的不合理情况。
    from datetime import datetime, timezone, timedelta
    reset_candidates = []
    _window_map = {
        "primary":   ("primary_used_pct",   "primary_reset_sec"),
        "secondary": ("secondary_used_pct", "secondary_reset_sec"),
    }
    for _name, (_pct_key, _sec_key) in _window_map.items():
        _pct = active_pct(_name)
        if _pct is None or _pct < threshold:
            continue
        _sec = snap.get(_sec_key)
        if _sec is None:
            continue
        try:
            reset_candidates.append(
                datetime.now(timezone.utc) + timedelta(seconds=int(_sec))
            )
        except Exception:
            pass
    latest_iso = None
    if reset_candidates:
        latest = max(reset_candidates)
        latest_iso = latest.strftime("%Y-%m-%dT%H:%M:%SZ")

    try:
        disable_result = oauth_manager.set_disabled_by_quota(
            account_key,
            latest_iso,
            observation=oauth_manager.codex_quota_observation(snap),
        )
    except Exception as exc:
        print(f"[failover] auto-disable (codex) failed for {account_key}: {exc}")
        return

    # A quota-disabled account still records a new generation/observation for
    # recovery CAS, but only the transition from enabled emits a notification.
    if (disable_result or {}).get("state") != "disabled":
        return

    def window_label(name):
        minutes = snap.get(name + "_window_min")
        prefix = "主窗口" if name == "primary" else "次窗口"
        if type(minutes) not in (int, float) or minutes <= 0:
            return prefix
        if minutes == 43800:
            return prefix + "（月额度 · 730小时）"
        duration = f"{minutes / 1440:g}天" if minutes % 1440 == 0 else f"{minutes / 60:g}小时" if minutes % 60 == 0 else f"{minutes:g}分钟"
        return prefix + "（" + duration + "额度）"
    metrics = [{"metric_id": name, "display_name": window_label(name), "kind": "percent", "used": value, "unit": "%"}
               for name, value in (("primary", primary_pct), ("secondary", secondary_pct)) if value is not None]
    reporting.quota(account_key, windows=over_windows, metrics=metrics,
                    threshold=threshold, reset_at=latest_iso, source="codex_response_snapshot")


def forget_codex_snapshot(account_key_or_email: str) -> None:
    """账户删除时清本地节流桶，避免内存无限累积。

    入参既接受 account_key，也接受纯 email（兼容老调用）。OpenAI 新 key
    是 workspace identity；同时清 email 与 key 两种历史桶。
    """
    if not account_key_or_email:
        return
    key = account_key_or_email
    email = oauth_manager.account_key_to_email(key) if ":" in key else key
    with _codex_snapshot_lock:
        _codex_snapshot_last.pop(email, None)
        _codex_snapshot_last.pop(key, None)
        _codex_snapshot_family_last.pop(email, None)
        _codex_snapshot_family_last.pop(key, None)
        _codex_snapshot_inflight.discard(email)
        _codex_snapshot_inflight.discard(key)


def _openai_prompt_cache_key_from_body(ingress_protocol: str, body: Optional[dict]) -> Optional[str]:
    """仅 OpenAI 协议使用的自动 prompt_cache_key 传递值。"""
    if ingress_protocol not in ("chat", "responses") or not isinstance(body, dict):
        return None
    val = str(body.get("prompt_cache_key") or "").strip()
    return val or None


def _write_affinity_non_stream(
    ingress_protocol: str,
    api_key_name: Optional[str],
    client_ip: str,
    messages: list,
    assistant_msg_anthropic: dict,
    body: Optional[dict],
    out_obj: dict,
    channel_key: str,
    resolved_model: str,
    client_key: Optional[str] = None,
    fp_query: Optional[str] = None,
) -> None:
    """成功完成非流式请求后按 ingress 走对应家族的 fingerprint_write。"""
    fp_write: Optional[str] = None
    if ingress_protocol == "anthropic":
        fp_write = fingerprint.fingerprint_write(
            api_key_name or "", client_ip or "", messages, assistant_msg_anthropic,
        )
    elif ingress_protocol == "chat":
        ds_choice = (out_obj.get("choices") or [{}])[0] if isinstance(out_obj, dict) else {}
        ds_msg = (ds_choice or {}).get("message") or {}
        fp_write = fingerprint.fingerprint_write_chat(
            api_key_name or "", client_ip or "",
            (body or {}).get("messages") or [], ds_msg,
        )
    elif ingress_protocol == "responses":
        ds_output = out_obj.get("output") or [] if isinstance(out_obj, dict) else []
        cur_input = _responses_current_input_items(body or {})
        fp_write = fingerprint.fingerprint_write_responses(
            api_key_name or "", client_ip or "", cur_input, ds_output,
        )
    prompt_cache_key = _openai_prompt_cache_key_from_body(ingress_protocol, body)
    # Stable session fp_query must follow the channel that actually succeeded.
    # This is also safe for legacy transcript fp_query and closes the stale-owner
    # window during failover; fp_write remains the forward transcript bridge.
    if fp_query:
        affinity.upsert(
            fp_query, channel_key, resolved_model,
            prompt_cache_key=prompt_cache_key,
        )
    if fp_write:
        affinity.upsert(
            fp_write, channel_key, resolved_model,
            prompt_cache_key=prompt_cache_key,
        )
    # 同步更新 client-level soft affinity
    if client_key:
        affinity.client_upsert(client_key, channel_key, resolved_model)


def _responses_current_input_items(body: dict) -> list:
    """延迟 import 的 responses_to_chat.resolve_current_input_items 代理，避免模块顶层循环。"""
    try:
        from .openai.transform.responses_to_chat import resolve_current_input_items
        return resolve_current_input_items(body)
    except Exception:
        return []


def _maybe_save_native_responses_store(
    response_obj: Any,
    *,
    body: Optional[dict],
    api_key_name: Optional[str],
    channel_key: Optional[str],
    model: str,
) -> None:
    """Persist native Responses output locally so fallback routes can replay it.

    Native Responses providers may keep their own server-side state, but Parrot
    still needs a local copy to preserve `previous_response_id` semantics if a
    later turn falls back to Chat/Anthropic or another provider.
    """
    if not api_key_name or not isinstance(response_obj, dict):
        return
    if channel_key and channel_state.is_deleted(channel_key):
        return
    if channel_key:
        channel_key = channel_state.resolve(channel_key)
        if channel_key.startswith("oauth:antigravity:"):
            # The AG decoder owns this Store write, including endpoint
            # provenance and the caller's explicit store:false preference.
            return
    response_id = response_obj.get("id")
    output_items = response_obj.get("output")
    if not isinstance(response_id, str) or not response_id:
        return
    if not isinstance(output_items, list):
        return
    request_body = body or {}
    try:
        from .openai import store as openai_store
        if not openai_store.is_enabled():
            return
        openai_store.save(
            response_id=response_id,
            parent_id=str(request_body.get("previous_response_id") or "") or None,
            api_key_name=api_key_name or "",
            model=model,
            channel_key=channel_key,
            input_items=_responses_current_input_items(request_body),
            output_items=output_items,
        )
    except Exception as exc:
        should_log = True
        try:
            ek = notifier.escape_html
            should_log = notifications.store_failed(model=model, api_key_name=api_key_name, response_id=response_id, error=exc, source="native_responses")
        except Exception:
            pass
        if should_log:
            traceback.print_exc()


def _apply_non_stream_response_translator(obj: dict, translator_ctx: dict) -> dict:
    return apply_non_stream_response_translator(obj, translator_ctx)


def _translate_non_stream_response_or_error(
    obj: dict, translator_ctx: Optional[dict], *, full_response_text: str,
    **attempt_fields,
) -> tuple[Optional[dict], Optional[AttemptResult]]:
    """Validate/translate before any successful response is persisted or exposed.

    Invalid model-generated arguments are an upstream response error, not a bad
    client request or an input-context failure. Keep the original wire evidence
    for normal attempt/failover error settlement, including observed billing.
    """
    from .openai.transform.tool_arguments import ToolArgumentsError

    try:
        return _apply_non_stream_response_translator(obj, translator_ctx or {}), None
    except ToolArgumentsError as exc:
        return None, AttemptResult(
            outcome="upstream_error_json", http_status=502,
            error_code="invalid_tool_arguments", error_detail=exc.message,
            full_response_text=full_response_text, translator_ctx=translator_ctx,
            **attempt_fields,
        )


def _sse_error_for_ingress(
    ingress: str,
    anth_err_type: str,
    message: str,
    *,
    code: Optional[str] = None,
    details: Optional[dict] = None,
) -> bytes:
    return sse_error_for_ingress(ingress, anth_err_type, message, code=code, details=details)


def _json_error_for_ingress(
    ingress: str,
    status: int,
    anth_err_type: str,
    message: str,
    *,
    code: Optional[str] = None,
    details: Optional[dict] = None,
    headers: Optional[dict[str, str]] = None,
):
    return json_error_for_ingress(
        ingress, status, anth_err_type, message, code=code, details=details, headers=headers,
    )


def _is_invalid_encrypted_content_error(error_detail: Optional[str]) -> bool:
    return is_invalid_encrypted_content_error(error_detail)


def _is_context_length_exceeded_error(error_detail: Optional[str]) -> bool:
    return is_context_length_exceeded_error(error_detail)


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


def _workbuddy_account_pause_result(channel) -> AttemptResult | None:
    """Recheck a selected candidate without extending or penalizing its pause.

    The state lock is held only by is_blocked(), never across build/transport I/O.
    Already-dispatched requests remain owned by their existing finalizers.
    """
    if getattr(channel, "provider", None) != "workbuddy":
        return None
    key = channel_state.effect_key(channel)
    if not cooldown.is_blocked(key, cooldown.ACCOUNT_SCOPE):
        return None
    if not cooldown.is_account_restriction("workbuddy", cooldown.get_state(key, cooldown.ACCOUNT_SCOPE)):
        return None
    from .providers.workbuddy_errors import ACCOUNT_RESTRICTED_CODE, ACCOUNT_RESTRICTED_MESSAGE
    result = AttemptResult(
        outcome="account_restricted", http_status=403,
        error_code=ACCOUNT_RESTRICTED_CODE, error_detail=ACCOUNT_RESTRICTED_MESSAGE,
    )
    result._workbuddy_restriction_applied = True
    result._workbuddy_pause_guard = True
    return result


def _request_invalid_result_if_needed(result: AttemptResult, channel=None) -> AttemptResult:
    if isinstance(channel, OpenAIOAuthChannel) and result.error_code in WS_RESET_CODES:
        result.outcome = "connection_lifecycle"
        return result
    result = request_invalid_result_if_needed(result, channel=channel)
    if result.outcome == "account_restricted" and not getattr(result, "_workbuddy_restriction_applied", False):
        from .providers.workbuddy_errors import ACCOUNT_RESTRICTED_COOLDOWN_SECONDS
        with oauth_manager.account_generation_guard(getattr(channel, "state_key", None)) as current:
            if current:
                cooldown.record_account_pause(
                    channel_state.effect_key(channel), result.error_detail,
                    cooldown_until=int((time.time() + ACCOUNT_RESTRICTED_COOLDOWN_SECONDS) * 1000),
                )
        result._workbuddy_restriction_applied = True
    return result


def _maybe_cache_codex_reasoning_replay(translator_ctx: Optional[dict], response_obj: Any) -> None:
    """Best-effort cache of Codex Responses output items for stateless replay."""
    try:
        reasoning_replay.cache_from_translator_ctx(translator_ctx, response_obj)
    except Exception as exc:
        print(f"[failover] codex reasoning replay cache failed: {exc}")


def _maybe_cache_deepseek_reasoning(ch: Channel, model: str, response_obj: Any) -> None:
    """Cache terminal DeepSeek reasoning for later tool-call replay."""
    try:
        is_deepseek = getattr(ch, "_is_deepseek", None)
        if not callable(is_deepseek) or not is_deepseek(model):
            return
        if getattr(ch, "protocol", "") == "openai-responses":
            deepseek_reasoning.cache_from_responses_response(response_obj, model=model)
        else:
            deepseek_reasoning.cache_from_chat_response(response_obj, model=model)
    except Exception as exc:
        print(f"[failover] deepseek reasoning replay cache failed: {exc}")


def _maybe_clear_codex_reasoning_replay(translator_ctx: Optional[dict]) -> bool:
    """Clear replay scope after upstream rejects encrypted reasoning state."""
    try:
        if reasoning_replay.delete_from_translator_ctx(translator_ctx):
            print("[failover] cleared codex reasoning replay scope after invalid encrypted_content")
            return True
    except Exception as exc:
        print(f"[failover] codex reasoning replay clear failed: {exc}")
    return False


def _retry_body_without_encrypted_content(body: dict, *, preserve_anthropic: bool = False) -> tuple[dict, int]:
    return retry_body_without_encrypted_content(body, preserve_anthropic=preserve_anthropic)


def _invalid_ec_cleanup_retry_allowed(body: dict, message: str, cfg: dict,
                                      already_retried: bool) -> bool:
    """Compaction is indivisible; reasoning-only EC keeps legacy recovery."""
    return bool(
        _recovery_retry_allowed("invalidEncryptedContent", cfg)
        and _is_invalid_encrypted_content_error(message)
        and not compaction_owner.has_complete_compaction(body)
        and not already_retried
    )


def _attempt_body_for_channel(
    body: dict,
    channel_key: str,
    bound_channel_key: Optional[str],
    portable_body: Optional[dict] = None,
) -> dict:
    """Return the body safe for one candidate without mutating request state."""
    if compaction_owner.has_complete_compaction(body):
        if not bound_channel_key or channel_key != bound_channel_key:
            raise compaction_owner.CompactionRouteError(
                "compaction_owner_mismatch", "refusing to send compaction without its exact owner",
            )
        return body
    if channel_key == bound_channel_key:
        return body
    if portable_body is not None:
        return portable_body
    if bound_channel_key:
        stripped, _ = _retry_body_without_encrypted_content(body, preserve_anthropic=True)
        return stripped
    return body


def _positive_output_limit(body: dict) -> tuple[str | None, int | None]:
    shapes: list[dict] = [body]
    nested = body.get("response")
    if isinstance(nested, dict):
        shapes.insert(0, nested)
    for shape in shapes:
        for key in ("max_output_tokens", "max_completion_tokens", "max_tokens"):
            value = shape.get(key)
            if isinstance(value, bool):
                continue
            try:
                parsed = int(value)
            except (TypeError, ValueError):
                continue
            if parsed > 0:
                return key, parsed
    return None, None


def _validate_candidate_model_enabled(ch: Channel, client_model: str) -> None:
    if not model_state.is_global_enabled(client_model, source_key=ch.key):
        raise GuardError(
            400, "invalid_request_error", "Model is disabled",
            param="model", scope="candidate",
        )
    if not model_state.is_source_enabled(str(ch.key), client_model):
        raise GuardError(
            400, "invalid_request_error", "Model is disabled for this source",
            param="model", scope="candidate",
        )


def _with_clamped_output_limit(body: dict, key: str, limit: int) -> dict:
    """Candidate-local clamp preserving Anthropic's explicit thinking bounds."""
    out = dict(body)
    nested = body.get("response")
    target = out
    if isinstance(nested, dict) and key in nested:
        target = out["response"] = dict(nested)
    target[key] = limit
    thinking = target.get("thinking")
    if key == "max_tokens" and isinstance(thinking, dict) and thinking.get("type") == "enabled":
        budget = thinking.get("budget_tokens")
        if isinstance(budget, int) and not isinstance(budget, bool) and budget >= limit and limit > 1024:
            target["thinking"] = {**thinking, "budget_tokens": limit - 1}
        # Below the enabled-thinking floor, preserve the client's requirement.
        # Reject only after translation/explicit omitThinking policy has run:
        # another candidate may support thinking, or this one may use adaptive.
    return out


def _candidate_budget_body(ch: Channel, resolved_model: str, body: dict) -> dict:
    """Recheck source preferences, then clamp requested output per candidate.

    Any request whose positive output limit exceeds this route's effective
    maxOutputTokens is clamped down to that limit before translation: OAuth
    sources (e.g. Cursor) silently crop output above their native cap, so a
    client asking for a catalog maximum is compatible, not invalid. The final
    wire-payload budget check in _validate_wire_payload_budget still rejects
    whatever could not be clamped here (missing/invalid output fields).
    """
    client_model = str(body.get("_client_visible_model") or body.get("model") or resolved_model).strip()
    for model in model_mapping.request_model_names(body, resolved_model):
        _validate_candidate_model_enabled(ch, model)
    limit = model_metadata.max_output_tokens(
        client_model,
        scope_key=str(ch.key),
        outbound_model=resolved_model,
    )
    key, requested = _positive_output_limit(body)
    if limit is None or key is None or requested is None or requested <= limit:
        return body
    return _with_clamped_output_limit(body, key, limit)


def _clamp_wire_output_limit(
    ch: Channel,
    resolved_model: str,
    requested_body: dict,
    wire_payload: dict,
    dispatch_metadata: UpstreamDispatchMetadata | None,
) -> dict:
    """Clamp an already-built wire payload's output limit to the route cap.

    Mirrors _candidate_budget_body for payloads produced by a translation
    layer (e.g. WS response.create frames): a positive output limit above
    this route's effective maxOutputTokens is lowered instead of rejected,
    matching how OAuth sources silently crop oversized output.
    """
    client_model = str(
        requested_body.get("_client_visible_model")
        or requested_body.get("model")
        or resolved_model
    ).strip()
    outbound_model = str(
        getattr(dispatch_metadata, "outbound_model_id", "") or resolved_model
    ).strip()
    limit = model_metadata.max_output_tokens(
        client_model,
        scope_key=str(ch.key),
        outbound_model=outbound_model,
    )
    key, requested = _positive_output_limit(wire_payload)
    if limit is None or key is None or requested is None or requested <= limit:
        return wire_payload
    return _with_clamped_output_limit(wire_payload, key, limit)


def _wire_payload(value: bytes | str | dict) -> dict | None:
    if isinstance(value, dict):
        return value
    try:
        decoded = value.decode("utf-8") if isinstance(value, bytes) else value
        payload = json.loads(decoded)
    except (UnicodeDecodeError, TypeError, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


def _validate_wire_payload_budget(
    ch: Channel,
    resolved_model: str,
    requested_body: dict,
    wire_body: bytes | str | dict,
    dispatch_metadata: UpstreamDispatchMetadata | None,
) -> model_metadata.EffectiveRequestBudget | None:
    """Check final input and output independently before candidate transport."""

    for model in model_mapping.request_model_names(requested_body, resolved_model):
        _validate_candidate_model_enabled(ch, model)
    outbound_model = str(getattr(dispatch_metadata, "outbound_model_id", "") or "").strip()
    if outbound_model:
        _validate_candidate_model_enabled(ch, outbound_model)
    # Channel-serialized bytes come from the payload the metadata was built
    # from; frames and dicts may be rewritten afterwards and are read directly.
    payload = getattr(dispatch_metadata, "budget_shape", None) if isinstance(wire_body, bytes) else None
    if payload is None:
        if getattr(ch, "provider", "") == "workbuddy" and isinstance(wire_body, bytes) and wire_body.startswith(b"\x1f\x8b"):
            import gzip
            wire_body = gzip.decompress(wire_body)
        payload = _wire_payload(wire_body)
    if payload is None:
        # All current inference channels are structured JSON. Preserve the
        # compatibility policy for an unknown future body instead of guessing.
        return None
    key, output_limit = _positive_output_limit(payload)
    nested = payload.get("response")
    final_request = nested if isinstance(nested, dict) and key in nested else payload
    thinking = final_request.get("thinking")
    # These bounds belong to the final Anthropic protocol, not the ingress
    # shape. DeepSeek Chat, for example, uses thinking.enabled without a budget.
    if (
        getattr(ch, "protocol", None) == "anthropic"
        and key == "max_tokens" and output_limit is not None and output_limit <= 1024
        and isinstance(thinking, dict) and thinking.get("type") == "enabled"
    ):
        raise GuardError(
            400, "invalid_request_error",
            "Enabled thinking requires max_tokens > 1024; "
            f"this route's output cap is {output_limit}",
            param="thinking.budget_tokens", scope="candidate",
        )
    client_model = str(
        requested_body.get("_client_visible_model")
        or requested_body.get("model")
        or resolved_model
    ).strip()
    outbound_model = str(
        getattr(dispatch_metadata, "outbound_model_id", "") or resolved_model
    ).strip()
    reserve = (
        model_metadata.compact_buffer_tokens()
        if requested_body.get(compact_rescue.INTERNAL_FLAG) is True
        else 0
    )
    budget = model_metadata.effective_request_budget(
        client_model,
        scope_key=str(ch.key),
        outbound_model=outbound_model,
        request_shape=payload,
        protocol_reserve_tokens=reserve,
        use_max_context=_channel_uses_max_context(ch, requested_body, resolved_model),
    )
    if not budget.output_within_limit:
        # Safety net only: ordinary requests are already clamped per candidate
        # in _candidate_budget_body. A payload that still overflows here means
        # the translation layer produced or preserved an oversized output field
        # that could not be clamped from the requested body.
        raise GuardError(
            400,
            "invalid_request_error",
            "Requested output exceeds this route's effective maxOutputTokens: "
            f"requested={budget.requested_output_tokens} max={budget.max_output_tokens} "
            f"source={ch.key} outbound={outbound_model}",
            param="max_tokens",
            scope="candidate",
        )
    # Input length is deliberately NOT enforced here: providers tokenize
    # differently and tiktoken is only a local estimate. The upstream remains
    # the authority; its real context_length_exceeded errors flow through the
    # established failover / compact-rescue handling.
    return budget


def _is_context_1m_credit_error(result: AttemptResult, resolved_model: str, body: dict) -> bool:
    return is_context_1m_credit_error(result, resolved_model, body)


def _retry_body_without_context_1m(body: dict) -> dict:
    return retry_body_without_context_1m(body)


def _channel_forces_context_1m(ch: Channel, resolved_model: str) -> bool:
    check = getattr(ch, "forces_context_1m", None)
    return bool(callable(check) and check(resolved_model))


def _channel_uses_max_context(ch: Channel | None, body: dict, resolved_model: str) -> bool:
    check = getattr(ch, "uses_max_context", None)
    if not callable(check):
        return False
    try:
        return bool(check(body, resolved_model))
    except Exception:
        return False


def _pick_non_direct_proxy_name(ch: Channel, resolved_model: str) -> str | None:
    return transport_policy.pick_non_direct_proxy_name(ch, resolved_model)


def _proxy_byte_snapshot(proxy_bytes: Optional[dict]) -> tuple[int, int]:
    return transport_policy.proxy_byte_snapshot(proxy_bytes)


def _request_stage_kwargs(result: AttemptResult | None) -> dict:
    if result is None:
        return {}
    return {
        "request_upload_ms": result.request_upload_ms,
        "response_headers_wait_ms": result.response_headers_wait_ms,
        "response_body_first_byte_wait_ms": result.response_body_first_byte_wait_ms,
    }


def _scorer_connect_ms(result: AttemptResult | None):
    """Drop only the identifiable legacy header-timeout pseudo sample."""
    if result is None:
        return None
    return log_db.compatible_connect_ms(
        result.connect_ms,
        outcome=result.outcome,
        error_detail=result.error_detail,
        stage_timing_present=result.response_headers_wait_ms is not None,
    )


def _timing_stage_kwargs(timing, *, terminal: bool) -> dict:
    if timing is None:
        return {}
    snapshot = timing.snapshot(terminal=terminal)
    return {
        "request_upload_ms": snapshot.request_upload_ms,
        "response_headers_wait_ms": snapshot.response_headers_wait_ms,
        "response_body_first_byte_wait_ms": snapshot.response_body_first_byte_wait_ms,
    }


def _should_use_responses_upstream_ws(
    ch: Channel,
    *,
    ingress_protocol: str,
    cfg: Optional[dict] = None,
) -> bool:
    return transport_policy.should_use_responses_upstream_ws(
        ch,
        ingress_protocol=ingress_protocol,
        cfg=cfg,
    )


# ─── 辅助 ─────────────────────────────────────────────────────────

def _elapsed_ms(start_monotonic: float) -> int:
    return max(0, int((time.monotonic() - start_monotonic) * 1000))


_EMAIL_RE = re.compile(r"\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b", re.IGNORECASE)
_BEARER_RE = re.compile(r"(?i)\bbearer\s+[^\s,;\"']+")
_SECRET_RE = re.compile(r"(?i)\b(?:sk|sess|key)-[A-Za-z0-9_-]{8,}\b")
_FIELD_SECRET_RE = re.compile(
    r"(?i)(?:\b(?:api[_-]?key|access[_-]?token|refresh[_-]?token|authorization|credential)"
    r"\s*[:=]\s*[^\s,;]+|([?&](?:key|api_key|token)=)[^&\s'\"#]+)"
)


def _sanitize_upstream_message(value: Any) -> str:
    """Extract one readable, bounded message without nested JSON or credentials."""
    text = str(value or "").strip()
    text = re.sub(r"^HTTP\s+\d{3}\s*:\s*", "", text, flags=re.IGNORECASE)
    code_message = text
    for _ in range(2):
        candidate = code_message.strip()
        start = candidate.find("{")
        if start < 0:
            break
        try:
            obj = json.loads(candidate[start:])
        except Exception:
            break
        if not isinstance(obj, dict):
            break
        error_obj = obj.get("error")
        if isinstance(error_obj, dict):
            next_value = (
                error_obj.get("message") or error_obj.get("detail")
                or obj.get("message") or obj.get("detail")
            )
        elif isinstance(error_obj, str):
            next_value = error_obj
        else:
            next_value = obj.get("message") or obj.get("detail")
        if next_value is None:
            code_message = "Upstream returned an error"
            break
        code_message = str(next_value)
    leftover = code_message.lstrip()
    if leftover.startswith(("{", "[")):
        try:
            parsed = json.loads(leftover)
        except Exception:
            parsed = None
        if isinstance(parsed, (dict, list)):
            code_message = "Upstream returned an error"
    code_message = _BEARER_RE.sub("Bearer [redacted]", code_message)
    code_message = _FIELD_SECRET_RE.sub("credential=[redacted]", code_message)
    code_message = _SECRET_RE.sub("[redacted credential]", code_message)
    code_message = _EMAIL_RE.sub("[redacted account]", code_message)
    code_message = re.sub(r"\s+", " ", code_message).strip()
    return (code_message or "Unknown upstream error")[:500]


def _antigravity_error_evidence(result: AttemptResult):
    """Read server-owned decoder state, never a client-supplied diagnostic dict."""
    from .providers.antigravity_codec import GeminiStreamToResponses, REQUEST_FAILURE_CODES
    decoder = (result.translator_ctx or {}).get("antigravity_stream")
    observation = decoder.google_error if isinstance(decoder, GeminiStreamToResponses) else None
    if isinstance(observation, GoogleErrorObservation):
        return {"error": observation.error}, present_error(observation.signal(
            retry_after=getattr(result, "retry_after_seconds", None),
        ))
    raw = (getattr(result, "full_response_text", None) or getattr(result, "response_text", None)
           or result.error_detail)
    # The decoder exists before connection setup; its presence is not evidence
    # that any HTTP response was received. Committed streams pass upstream_status.
    signal = parse_antigravity_error(
        raw, http_status=result.http_status, retry_after=getattr(result, "retry_after_seconds", None),
    )
    failure = decoder.request_failure if isinstance(decoder, GeminiStreamToResponses) else None
    if failure and failure[0] in REQUEST_FAILURE_CODES:
        signal["diagnostic"]["generation_code"] = failure[0]
    from .providers.antigravity_errors import LOCAL_ERROR_MESSAGES
    local_code = decoder.local_error_code if isinstance(decoder, GeminiStreamToResponses) else None
    if isinstance(decoder, GeminiStreamToResponses) and getattr(decoder, "account_restricted", False):
        signal["classification"] = "account_restricted"
        local_code = "antigravity_account_restricted"
    elif local_code in {"antigravity_model_retired", "antigravity_client_unsupported"}:
        signal["stop_failover"] = True
    if not local_code and signal["classification"] == "unknown":
        if isinstance(result.error_code, str) and result.error_code in LOCAL_ERROR_MESSAGES:
            local_code = result.error_code
        else:
            local_code = ("timeout" if "timeout" in result.outcome else
                          "transport_error" if result.outcome in {"connect_error", "proxy_connect_error", "connection_lifecycle"} else result.outcome)
    if local_code == "transform_error" and not isinstance(decoder, GeminiStreamToResponses):
        local_code = "request_transform_error"
    return raw, present_error(signal, local_code=local_code)


def _service_disabled_observation(ch, model, result, raw, signal):
    return error_rules.observation_from_parts(
        phase="stream" if signal["diagnostic"].get("http_status") == 200 else "http",
        status=403, outcome=result.outcome, provider="antigravity", channel_type=ch.type,
        channel_key=ch.key, model=model, body=json.dumps(raw) if isinstance(raw, dict) else str(raw),
    )


def apply_antigravity_service_pause(ch, model, result) -> bool:
    """WS and already committed streams cannot run the HTTP replay loop."""
    if getattr(ch, "provider", "") != "antigravity" or result.http_status not in (200, 403):
        return False
    raw, signal = _antigravity_error_evidence(result)
    if signal["classification"] != "service_disabled":
        return False
    obs = _service_disabled_observation(ch, model, result, raw, signal)
    found = error_rules.match(obs)
    if found and found.id == "preset.antigravity-service-disabled":
        message = safe_error_message(signal)
        error_rule_effects.record_hit(ch, model, found, obs, message=message)
        error_rule_effects.run_steps(ch, model, found, obs, found.steps, message=message)
    return True


def _freeze_antigravity_validation(channel, signal: dict) -> bool:
    if signal["classification"] not in {"validation_required", "account_restricted"}:
        return False
    from .antigravity.quota import freeze_account_validation
    freeze_account_validation(channel.account_key, signal,
                              expected_state_key=getattr(channel, "state_key", None),
                              base_url=getattr(channel, "base_url", None))
    return True


def _structured_attempt_error(
    result: AttemptResult,
    ordinal: int,
    channel: Optional[Channel] = None,
) -> dict:
    quota = bounded_account_quota_error(result, channel)
    workbuddy_quota = (getattr(channel, "provider", "") == "workbuddy" and quota is not None
                       and quota.get("code") in WORKBUDDY_QUOTA_CODES)
    status = int(result.http_status) if isinstance(result.http_status, int) else None
    detail = str(result.error_detail or "")
    code = str(result.error_code or "").strip() or None
    if code is None:
        start = detail.find("{")
        if start >= 0:
            try:
                obj = json.loads(detail[start:])
            except Exception:
                obj = None
            if isinstance(obj, dict):
                error_obj = obj.get("error") if isinstance(obj.get("error"), dict) else obj
                if isinstance(error_obj, dict):
                    raw_code = error_obj.get("code") or error_obj.get("type") or obj.get("code")
                    code = str(raw_code).strip() if raw_code is not None else None
    if code and (
        len(code) > 120
        or _EMAIL_RE.search(code)
        or _SECRET_RE.search(code)
        or _FIELD_SECRET_RE.search(code)
    ):
        code = None
    if result.openai_oauth_html_403:
        classification = "upstream_http_error"
    elif quota is not None:
        classification = quota["classification"]
        if workbuddy_quota:
            code = quota["code"]
    elif result.outcome in ("request_invalid", "guard_error", "candidate_guard"):
        classification = "invalid_request"
    elif status == 401:
        classification = "authentication_error"
    elif status == 403:
        classification = "permission_error"
    elif status == 429:
        classification = "rate_limit_error"
    elif status is not None and status >= 500:
        classification = "upstream_server_error"
    elif status is not None and not 200 <= status < 300:
        classification = "upstream_http_error"
    elif "timeout" in str(result.outcome or ""):
        classification = "timeout"
    elif result.outcome in (
        "connect_error", "transport_error", "proxy_connect_error", "connection_lifecycle",
        "closed_before_first_byte", "stream_truncated", "upstream_closed",
    ):
        # A 2xx status only says the response started; the body failure is the cause.
        classification = "transport_error"
    else:
        classification = str(result.outcome or "upstream_error")

    ag_signal = None
    if getattr(channel, "provider", "") == "antigravity":
        _, ag_signal = _antigravity_error_evidence(result)
        # Do not expose an arbitrary upstream code/message through the generic
        # final-error builder. Raw response/error_detail remain in internal logs.
        code = ag_signal["public_code"]
        if ag_signal["account_quota_exhausted"]:
            classification = "quota_exhausted"
    transient_kind = retryable_transient_error_kind(channel, result) if channel is not None else None
    if quota is not None:
        retryable, retry_scope = ((False, "none") if workbuddy_quota
                                  else (True, "next_candidate"))
    elif transient_kind:
        retryable, retry_scope = True, "same_candidate"
    elif classification == "invalid_request":
        retryable, retry_scope = False, "none"
    else:
        retryable, retry_scope = True, "next_candidate"
    return {
        "attempt": int(ordinal),
        "status": status,
        "classification": classification,
        "code": code,
        "message": (
            safe_error_message(ag_signal) if ag_signal is not None else
            "Upstream returned an HTTP 403 response"
            if result.openai_oauth_html_403
            else _sanitize_upstream_message(
                quota.get("message") if quota is not None else detail
            )
        ),
        "retryable": retryable,
        "retry_scope": retry_scope,
        "openai_oauth_html_403": result.openai_oauth_html_403,
    }


def _committed_stream_failure_details(
    channel: Optional[Channel],
    outcome: str,
    message: str,
    *,
    http_status: Optional[int] = None,
    code: Optional[str] = None,
    translator_ctx: Optional[dict] = None,
    full_response_text: Optional[str] = None,
) -> dict:
    """Terminal details for a stream whose bytes already reached downstream.

    Earlier failed candidates are omitted: they did not end this response, and
    their higher-priority classifications must not replace the committed cause.
    """
    result = AttemptResult(
        outcome=outcome, error_detail=message, http_status=http_status, error_code=code,
        translator_ctx=translator_ctx, full_response_text=full_response_text,
    )
    return _structured_failure_details([_structured_attempt_error(result, 1, channel)])


def _structured_failure_details(attempts: list[dict]) -> dict:
    safe_attempts = [dict(item) for item in attempts]
    if not safe_attempts:
        safe_attempts = [{
            "attempt": 0,
            "status": None,
            "classification": "no_candidates",
            "code": None,
            "message": "No upstream candidate produced a response",
            "retryable": False,
            "retry_scope": "none",
        }]
    priority = {
        "invalid_request": 100,
        "balance_exhausted": 96,
        "quota_exhausted": 95,
        "authentication_error": 90,
        "permission_error": 85,
        "rate_limit_error": 80,
        "upstream_http_error": 75,
        "upstream_server_error": 70,
        "timeout": 60,
        "transport_error": 50,
    }
    root_attempt = max(
        safe_attempts,
        key=lambda item: priority.get(str(item.get("classification") or ""), 40),
    )
    root_cause = {
        key: root_attempt.get(key)
        for key in ("status", "classification", "code", "message")
    }
    # Attempt entries describe Parrot's internal candidate progression.  The
    # terminal root cause instead tells the downstream whether replaying the
    # whole Parrot request is useful after every candidate has been exhausted.
    if root_cause.get("classification") in {"balance_exhausted", "quota_exhausted"}:
        root_cause.update(retryable=False, retry_scope="none")
    elif bool(root_attempt.get("retryable")):
        root_cause.update(retryable=True, retry_scope="request")
    else:
        root_cause.update(retryable=False, retry_scope="none")
    status_text = f" {root_cause['status']}" if root_cause.get("status") is not None else ""
    summary = (
        f"Upstream{status_text} {root_cause['classification']}: "
        f"{root_cause['message']}"
    )
    if len(safe_attempts) > 1:
        summary += f" ({len(safe_attempts)} upstream attempts failed)"
    return {
        "summary": summary[:700],
        "root_cause": root_cause,
        "attempts": safe_attempts,
    }


# Only explicit transient provider signals are retried on the same candidate.
# The request-scoped budget prevents candidate count from multiplying retries.
_DEFAULT_TRANSIENT_RETRY_DELAYS_S = DEFAULT_TRANSIENT_RETRY_DELAYS_S
_MAX_CONFIGURED_TRANSIENT_RETRIES = MAX_CONFIGURED_TRANSIENT_RETRIES


def _effective_retry_cfg(cfg: Optional[dict] = None) -> dict:
    return cfg if isinstance(cfg, dict) else config.get()


def _transient_retry_limit(cfg: Optional[dict] = None) -> int:
    return transient_retry_limit(_effective_retry_cfg(cfg))


def _transient_retry_allowed(kind: str | None, cfg: Optional[dict] = None) -> bool:
    return transient_retry_allowed(kind, _effective_retry_cfg(cfg))


def _recovery_retry_allowed(name: str, cfg: Optional[dict] = None) -> bool:
    return recovery_retry_allowed(name, _effective_retry_cfg(cfg))


def _configured_transient_retry_delays() -> tuple[float, ...]:
    return configured_transient_retry_delays(config.get())


def _overload_retry_delay_seconds(retry_ordinal: int) -> float:
    """Compatibility-named delay hook, now shared by all transient retry kinds."""
    delays = _configured_transient_retry_delays()
    index = min(max(0, int(retry_ordinal)), len(delays) - 1)
    return delays[index] + random.uniform(0.0, 0.25)


async def _wait_for_overload_retry(
    retry_ordinal: int,
    deadline_ts: float,
    *,
    retry_after_seconds: float | None = None,
) -> float | None:
    """Wait Retry-After or configured jittered backoff within the request deadline."""
    if retry_after_seconds is None:
        delay = _overload_retry_delay_seconds(retry_ordinal)
    else:
        from .openai.recovery import retry_delay
        parsed = retry_delay(retry_after_seconds)
        delay = (
            _overload_retry_delay_seconds(retry_ordinal)
            if parsed is None
            else parsed
        )
    if delay > 60 or (deadline_ts > 0 and time.time() + delay >= deadline_ts):
        return None
    await asyncio.sleep(delay)
    return delay


def _antigravity_credits_used(retried: set[tuple[str, str]], key: tuple[str, str], result) -> bool:
    return key in retried or bool((result.translator_ctx or {}).get("antigravity_used_credits"))


def _apply_codex_error_policy(ch: Channel, resolved_model: str, result) -> bool:
    """Use existing account quota/CAS and channel-model cooldown, never guessed families."""
    if not isinstance(ch, OpenAIOAuthChannel):
        return False
    advice = getattr(result, "error_advice", None)
    if advice is None or advice.kind not in {"usage_limit", "quota", "entitlement", "rate_limit"}:
        return False
    if getattr(result, "_codex_policy_applied", False):
        return True
    result._codex_policy_applied = True
    if advice.quota_snapshot:
        _maybe_record_codex_snapshot(ch, None, snapshot=advice.quota_snapshot)
    now = time.time()
    reset = advice.reset_at
    until = int(reset * 1000) if reset is not None and reset > now else advice.cooldown_until
    if until is None or until <= int(now * 1000):
        until = int((now + (60 if advice.kind == "rate_limit" else 600)) * 1000)
    with oauth_manager.account_generation_guard(getattr(ch, "state_key", None)) as current:
        if not current:
            return True
        if ((advice.kind == "usage_limit" and advice.active_limit == "codex")
                or (advice.kind == "quota" and advice.active_limit in (None, "codex"))):
            from datetime import datetime, timezone
            observation = oauth_manager.codex_quota_observation(advice.quota_snapshot or {})
            observation["limit_error"] = {
                "code": advice.code, "observed_at": int(advice.observed_at * 1000),
                "reset_ms": until,
            }
            oauth_manager.set_disabled_by_quota(
                ch.account_key, datetime.fromtimestamp(until / 1000, timezone.utc).isoformat(),
                observation=observation,
            )
        else:
            # This is the existing (channel, requested-model) retry gate, not a
            # new persistent family-to-model mapping or account health failure.
            cooldown.record_error(channel_state.effect_key(ch), resolved_model,
                                  result.error_detail, cooldown_until=until)
    return True


@dataclass(frozen=True)
class _RuleStep:
    kind: str  # "retry" | "next" | "final" | "pass"
    response: dict | None = None


async def _apply_error_rule(
    found: "error_rules.RuleMatch", obs: "error_rules.ErrorObservation", ch: Channel,
    resolved_model: str, result: AttemptResult, *, progress: dict[tuple[str, str], list[int]],
    deadline_ts: float, can_retry: bool,
) -> _RuleStep:
    """Walk a matched rule's steps; built-in handlers only see attempts it passes through.

    A retry step is a checkpoint: the attempt is resent, and only when that
    retry fails into the same rule again does the walk continue past it.
    """
    message = result.error_detail or ""
    connect_ms = _scorer_connect_ms(result)
    position = progress.setdefault((found.id, ch.key), [0, 0, 0])  # step index, retries used, latest pause end
    hit = error_rule_effects.record_hit(ch, resolved_model, found, obs, message=message, connect_ms=connect_ms)
    if hit["until"]:
        position[2] = max(position[2], hit["until"])
    if hit["stopped"]:
        can_retry = False
    steps = found.steps
    while position[0] < len(steps):
        step = steps[position[0]]
        if step["type"] == "retry":
            if can_retry and position[1] < step["times"]:
                delay = float(step["delaySeconds"])
                if not (deadline_ts > 0 and time.time() + delay >= deadline_ts):
                    position[1] += 1
                    print(f"[error_rules] 「{found.rule['name']}」 on {ch.key}/{resolved_model}; "
                          f"retrying same channel ({position[1]}/{step['times']}) after {delay:g}s")
                    if delay:
                        await asyncio.sleep(delay)
                    return _RuleStep("retry")
            position[0] += 1
            position[1] = 0
            continue
        run = [step]
        while position[0] + len(run) < len(steps) and steps[position[0] + len(run)]["type"] != "retry":
            run.append(steps[position[0] + len(run)])
        done = error_rule_effects.run_steps(ch, resolved_model, found, obs, run, message=message,
                                            connect_ms=connect_ms)
        if done["until"]:
            position[2] = max(position[2], done["until"])
        position[0] += len(run)
    until = position[2] or None
    response = error_rules.client_response(found.rule, obs=obs, model=resolved_model, until_ms=until)
    if response and found.category == "quota_exhausted" and response["status"] == 429:
        response["code"] = found.category
    paused = f" until {error_rules.format_reset_at(until)}" if until else ""
    print(f"[error_rules] {found.layer} rule 「{found.rule['name']}」 handled {ch.key}/{resolved_model}: "
          f"{found.category}{paused} → {found.final}")
    if found.final == "pass":
        return _RuleStep("pass")
    if found.final == "respond":
        return _RuleStep("final", response)
    return _RuleStep("next", response)


def _rule_response_headers(response: dict) -> dict[str, str]:
    headers: dict[str, str] = {}
    if response.get("retryAfter"):
        headers["Retry-After"] = str(int(response["retryAfter"]))
    elif errors.is_non_retryable_http_status(int(response["status"])):
        headers["x-should-retry"] = "false"
    return headers


async def _finish_with_rule_response(
    response: dict | None, *, request_id: str, retry_count: int, ch: Channel, resolved_model: str,
    result: AttemptResult, affinity_hit: int, ingress_protocol: str, start_monotonic: float,
):
    """End the request on a rule that stops failover; without a configured answer, relay the upstream's."""
    if response is None:
        status = int(result.http_status or 502)
        message = result.error_detail or "upstream error"
        headers = errors.NO_RETRY_HEADERS if errors.is_non_retryable_http_status(status) else None
    else:
        status = int(response["status"])
        message = response["message"]
        headers = _rule_response_headers(response) or None
    if result.upstream_should_retry is False:
        headers = {**(headers or {}), "x-should-retry": "false"}
    await asyncio.to_thread(
        log_db.finish_error, request_id, (result.error_detail or message)[:4000], retry_count,
        final_channel_key=ch.key, final_channel_type=ch.type, final_model=resolved_model,
        connect_ms=result.connect_ms, first_token_ms=result.first_byte_ms,
        idle_ms=result.idle_ms, total_ms=result.total_ms,
        final_round_id=result.round_id, request_elapsed_ms=_elapsed_ms(start_monotonic),
        http_status=status, affinity_hit=affinity_hit,
        response_body=result.full_response_text,
        usage=result.usage, usage_observed=result.usage_observed,
        upstream_protocol=getattr(ch, "protocol", "anthropic"),
        **_request_stage_kwargs(result),
    )
    return _json_error_for_ingress(
        ingress_protocol, status,
        protocol_errors.legacy_anthropic_error_type_for_http_status(status),
        message[:2000],
        code=(response or {}).get("code") or getattr(result, "error_code", None),
        headers=headers,
    )


def _err_type_from_outcome(outcome: str, http_status: Optional[int]) -> str:
    return protocol_errors.classify_attempt_outcome(outcome, http_status).anthropic_error_type


def _apply_claude_oauth_429_policy(
    ch: Channel,
    resolved_model: str,
    result: AttemptResult,
    *,
    quota_exhaustion: dict | None = None,
) -> bool:
    """Isolate Claude OAuth 5h/7d account exhaustion vs Fable/7d_oi/scoped model quota."""
    from datetime import datetime, timezone
    from .channel.oauth_channel import OAuthChannel
    from .anthropic.rate_limit_headers import (
        is_window_exceeded,
        parse_unified_limit_signal,
    )

    if not isinstance(ch, OAuthChannel) or result.http_status != 429:
        return False
    if getattr(result, "_claude_oauth_429_applied", False):
        return True

    ctx = result.translator_ctx or {}
    headers = ctx.get("anthropic_ratelimit_headers") or {}
    unified = ctx.get("anthropic_unified_limit") or parse_unified_limit_signal(headers)
    account_key = getattr(ch, "account_key", None) or ch.email
    acc = oauth_manager.get_account(account_key) or {}

    unified_rejected = bool(unified and unified.get("status") == "rejected")
    rep_claim = unified.get("representative_claim") if isinstance(unified, dict) else None

    hit_5h = is_window_exceeded(headers, "5h") or (unified_rejected and rep_claim == "five_hour")
    hit_7d = is_window_exceeded(headers, "7d") or (unified_rejected and rep_claim == "seven_day")
    if hit_5h or hit_7d:
        result._claude_oauth_429_applied = True
        with oauth_manager.account_generation_guard(getattr(ch, "state_key", None)) as current:
            if current:
                _maybe_auto_disable_by_headers(
                    account_key,
                    ch.email,
                    headers,
                    provider="claude",
                    http_status=429,
                )
        return True

    detail_low = f"{result.full_response_text or ''} {result.error_detail or ''}".lower()
    is_fable_req = oauth_manager._is_fable_model_label(resolved_model)
    hit_7d_oi = is_window_exceeded(headers, "7d_oi") or rep_claim == "seven_day_overage_included"
    fable_credit_wall = is_fable_req and (
        quota_exhaustion is not None
        or any(
            marker in detail_low
            for marker in (
                "usage credits are required",
                "extra usage",
                "fable limit",
                "fable quota",
                "overage",
            )
        )
        or bool(isinstance(unified, dict) and unified.get("overage_disabled_reason"))
    )
    if hit_7d_oi or fable_credit_wall:
        result._claude_oauth_429_applied = True
        with oauth_manager.account_generation_guard(getattr(ch, "state_key", None)) as current:
            if current:
                _cool_claude_fable_models(
                    account_key,
                    acc,
                    headers,
                    unified=unified,
                    resolved_model=resolved_model,
                    fallback_until_ms=result.cooldown_until,
                    allow_fallback_pause=True,
                )
        return True

    if rep_claim in {"seven_day_opus", "seven_day_sonnet"}:
        result._claude_oauth_429_applied = True
        now_ms_val = int(time.time() * 1000)
        reset_epoch_s = unified.get("reset_epoch_s") if isinstance(unified, dict) else None
        reset_ms = (
            int(reset_epoch_s) * 1000
            if reset_epoch_s is not None and int(reset_epoch_s) * 1000 > now_ms_val
            else (
                int(result.cooldown_until)
                if result.cooldown_until is not None and int(result.cooldown_until) > now_ms_val
                else quota_errors.finite_pause_until_ms(now_ms=now_ms_val)
            )
        )
        reset_iso = (
            (unified.get("reset_iso") if isinstance(unified, dict) else None)
            or datetime.fromtimestamp(reset_ms / 1000.0, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        )
        family_tok = "opus" if rep_claim == "seven_day_opus" else "sonnet"
        scoped_models = {
            m.strip()
            for m in (acc.get("models") or [])
            if isinstance(m, str) and m.strip() and family_tok in m.lower()
        }
        if resolved_model:
            scoped_models.add(resolved_model)
        msg = json.dumps({
            "error": {
                "code": f"claude_{family_tok}_quota",
                "message": f"Claude {family_tok.title()} scoped weekly quota exhausted",
                "scope": family_tok,
                "resets_at": reset_iso,
            }
        }, ensure_ascii=False, separators=(",", ":"))
        with oauth_manager.account_generation_guard(getattr(ch, "state_key", None)) as current:
            if current:
                for model_name in sorted(scoped_models):
                    cooldown.record_quota_pause(
                        channel_state.effect_key(ch),
                        model_name,
                        msg,
                        cooldown_until=reset_ms,
                    )
        return True

    return False


def _is_anthropic_protocol_channel(channel: Channel | None) -> bool:
    if channel is None:
        return False
    from .channel.oauth_channel import OAuthChannel
    if isinstance(channel, OAuthChannel):
        return True
    if str(getattr(channel, "protocol", "") or "").strip().lower() == "anthropic":
        return True
    return str(getattr(channel, "provider", "") or "").strip().lower() in {"claude", "anthropic"}


def _attach_retry_after_from_response(
    result: AttemptResult,
    response: httpx.Response | None,
    channel: Channel | None = None,
) -> AttemptResult:
    if isinstance(channel, OpenAIOAuthChannel) or getattr(channel, "provider", "") == "openai":
        return capture_error_advice(result, headers=getattr(response, "headers", None),
                                    codex=isinstance(channel, OpenAIOAuthChannel))
    if response is not None and _is_anthropic_protocol_channel(channel):
        from .anthropic.rate_limit_headers import _get_ci, parse_unified_limit_signal
        try:
            resp_headers = dict(response.headers)
        except Exception:
            resp_headers = {}
        rl_headers = {
            str(k).lower(): v
            for k, v in resp_headers.items()
            if str(k).lower().startswith("anthropic-ratelimit-")
        }
        retry_directive = str(_get_ci(resp_headers, "x-should-retry") or "").strip().lower()
        if retry_directive in {"true", "false"}:
            result.upstream_should_retry = retry_directive == "true"
        unified = parse_unified_limit_signal(resp_headers)
        if rl_headers or unified is not None:
            ctx = dict(result.translator_ctx or {})
            if rl_headers:
                ctx["anthropic_ratelimit_headers"] = rl_headers
            if unified is not None:
                ctx["anthropic_unified_limit"] = unified
            result.translator_ctx = ctx
    else:
        resp_headers = None
        unified = None

    if result.retry_after_seconds is None and response is not None:
        try:
            raw = response.headers.get("Retry-After")
        except Exception:
            raw = None
        parsed = parse_retry_after_seconds(raw)
        if parsed is not None:
            result.retry_after_seconds = parsed
            if result.http_status == 429:
                result.cooldown_until = retry_after_cooldown_until(raw)

    if result.retry_after_seconds is None and response is not None and _is_anthropic_protocol_channel(channel):
        from .anthropic.rate_limit_headers import _get_ci
        import math as _math
        hdrs = resp_headers if resp_headers is not None else {}
        raw_ms = _get_ci(hdrs, "retry-after-ms")
        if raw_ms is not None:
            try:
                ms_val = float(str(raw_ms).strip())
            except (TypeError, ValueError, OverflowError):
                ms_val = None
            if ms_val is not None and _math.isfinite(ms_val) and ms_val >= 0:
                sec_val = ms_val / 1000.0
                result.retry_after_seconds = parse_retry_after_seconds(sec_val)
                if result.http_status == 429 and 0 < sec_val <= 45 * 24 * 3600:
                    result.cooldown_until = int((time.time() + sec_val) * 1000)
        if result.retry_after_seconds is None and isinstance(unified, dict) and unified.get("reset_epoch_s") is not None:
            now_ts = time.time()
            reset_s = int(unified["reset_epoch_s"])
            delta_s = float(reset_s) - now_ts
            if -60.0 <= delta_s <= 45 * 24 * 3600:
                clamped_s = max(0.0, delta_s)
                result.retry_after_seconds = parse_retry_after_seconds(clamped_s)
                if result.http_status == 429 and delta_s > 0:
                    result.cooldown_until = reset_s * 1000

    if str(getattr(channel, "provider", "")) == "antigravity" and result.http_status == 429:
        google = parse_antigravity_429(result.full_response_text or result.error_detail)
        if google.get("quota_exhausted") and not result.error_code:
            result.error_code = str(google.get("reason") or "quota_exhausted")
        delay = google.get("retry_after")
        if result.retry_after_seconds is None and isinstance(delay, (int, float)):
            result.retry_after_seconds = parse_retry_after_seconds(delay)
            # Short delays retain bounded same-owner retry; long waits still
            # describe this request's model, not the whole account.
            if 3 <= float(delay) <= 45 * 24 * 3600:
                result.cooldown_until = int((time.time() + float(delay)) * 1000)
    return result


def _response_body_text(response: Response) -> str | None:
    body = getattr(response, "body", None)
    if isinstance(body, str):
        return body
    if isinstance(body, (bytes, bytearray)):
        return bytes(body).decode("utf-8", errors="replace")
    return None


def _anthropic_json_from_response(response: Response) -> tuple[dict | None, str | None]:
    raw = _response_body_text(response) or ""
    if not raw:
        return None, "empty compact rescue response"
    try:
        obj = json.loads(raw)
    except Exception as exc:
        return None, f"invalid compact rescue response json: {exc}"
    if not isinstance(obj, dict):
        return None, "compact rescue response is not an object"
    if obj.get("type") == "error" or obj.get("error") is not None:
        err = obj.get("error") if isinstance(obj.get("error"), dict) else obj
        return None, str(err.get("message") or "compact rescue upstream error")
    if not 200 <= response.status_code < 300:
        return None, f"compact rescue upstream HTTP {response.status_code}"
    if not isinstance(obj.get("content"), list):
        return None, "invalid compact rescue message content"
    return obj, None


def _compact_response_log_fields(response: Response, fallback_model: str) -> dict[str, Any]:
    fields: dict[str, Any] = {
        "final_model": fallback_model,
        "input_tokens": 0,
        "output_tokens": 0,
        "cache_creation_tokens": 0,
        "cache_read_tokens": 0,
    }
    raw = _response_body_text(response)
    if not raw:
        return fields
    try:
        obj = json.loads(raw)
    except Exception:
        return fields
    if not isinstance(obj, dict):
        return fields
    model = str(obj.get("model") or "").strip()
    if model:
        fields["final_model"] = model
    usage = obj.get("usage") if isinstance(obj.get("usage"), dict) else {}
    fields["input_tokens"] = int(usage.get("input_tokens") or 0)
    fields["output_tokens"] = int(usage.get("output_tokens") or 0)
    fields["cache_creation_tokens"] = int(
        usage.get("cache_creation_input_tokens")
        or usage.get("cache_creation_tokens")
        or 0
    )
    fields["cache_read_tokens"] = int(
        usage.get("cache_read_input_tokens")
        or usage.get("cache_read_tokens")
        or 0
    )
    return fields


async def _finish_compact_success(
    request_id: str,
    body: dict,
    response: Response,
    start_monotonic: float,
    *,
    retry_count: int,
    affinity_hit: int,
) -> None:
    request_elapsed_ms = _elapsed_ms(start_monotonic)
    raw_body = _response_body_text(response)
    fields = _compact_response_log_fields(
        response,
        fallback_model=str(body.get("model") or "compact"),
    )
    await asyncio.to_thread(
        log_db.finish_success,
        request_id,
        "compact-rescue",
        "internal",
        fields["final_model"],
        input_tokens=fields["input_tokens"],
        output_tokens=fields["output_tokens"],
        cache_creation_tokens=fields["cache_creation_tokens"],
        cache_read_tokens=fields["cache_read_tokens"],
        total_ms=None,
        request_elapsed_ms=request_elapsed_ms,
        retry_count=max(0, retry_count),
        affinity_hit=affinity_hit,
        response_body=raw_body,
        upstream_protocol="compact-rescue",
    )


async def _run_compact_direct_rescue_with_compression_model(
    body: dict,
    request_id: str,
    api_key_name: Optional[str],
    client_ip: str,
    *,
    ingress_protocol: str,
) -> tuple[Response | None, str | None]:
    """Try Claude Code compact with the configured large compression model.

    This is the fast path before map-reduce: if the configured compression
    model's metadata says it can fit the entire compact input plus safety
    buffer, call it directly. Summary output is bounded independently. Any
    failure returns (None, reason) so callers can fall back to segmented map-reduce.
    """
    compression_model = model_metadata.get_compression_model()
    if not compression_model:
        return None, "no compression model configured"

    from . import scheduler as scheduler_mod

    probe_body, _ = compact_rescue.sanitized_compact_base(body)
    probe_body.update({
        "model": compression_model,
        "stream": False,
        "_client_visible_model": compression_model,
    })
    route = scheduler_mod.schedule(
        probe_body,
        api_key_name=api_key_name or "",
        client_ip=client_ip,
        ingress_protocol=ingress_protocol,
    )
    if not route:
        return None, f"compression model {compression_model} has no available route"
    first_routes = list(route.candidates) + list(route.saturated)
    metadata_channel, metadata_outbound = first_routes[0]
    scope_key = str(metadata_channel.key)
    reserve = model_metadata.summary_reserve_tokens(
        compression_model, scope_key=scope_key, outbound_model=metadata_outbound,
    )
    direct_body = compact_rescue.build_direct_summary_body(
        body,
        model=compression_model,
        max_tokens=reserve,
    )
    direct_body["_client_visible_model"] = compression_model

    prompt_tokens = token_counter.count_request_tokens(direct_body, model=compression_model)
    use_max_context = _channel_uses_max_context(
        metadata_channel, body, str(metadata_outbound or compression_model),
    )
    if not model_metadata.can_fit_for_compact(
        compression_model, prompt_tokens,
        scope_key=scope_key, outbound_model=metadata_outbound,
        use_max_context=use_max_context,
    ):
        required = model_metadata.required_context_for_compact(
            prompt_tokens, compression_model,
            scope_key=scope_key, outbound_model=metadata_outbound,
        )
        window = model_metadata.context_window(
            compression_model,
            scope_key=scope_key,
            outbound_model=metadata_outbound,
            use_max_context=use_max_context,
        )
        trigger = model_metadata.compact_trigger_tokens(
            compression_model,
            scope_key=scope_key,
            outbound_model=metadata_outbound,
            use_max_context=use_max_context,
        )
        safe_limit = model_metadata.safe_prompt_limit(
            compression_model,
            scope_key=scope_key,
            outbound_model=metadata_outbound,
            use_max_context=use_max_context,
        )
        return (
            None,
            f"compression model {compression_model} prompt exceeds compact limit: "
            f"prompt={prompt_tokens} limit={safe_limit} trigger={trigger} "
            f"required={required} window={window}",
        )

    print(
        f"[compact-rescue] direct compression request={request_id} "
        f"model={compression_model} prompt_tokens≈{prompt_tokens}"
    )
    response = await run_failover(
        route,
        direct_body,
        f"{request_id}:compact:direct",
        api_key_name,
        client_ip,
        False,
        time.time(),
        ingress_protocol=ingress_protocol,
    )
    obj, err = _anthropic_json_from_response(response)
    if err or obj is None:
        return None, f"compression model failed: {err}"
    text = compact_rescue.extract_anthropic_message_text(obj).strip()
    if not text:
        return None, f"compression model produced empty summary: {compact_rescue.empty_summary_diagnostics(obj)}"
    print(
        f"[compact-rescue] direct compression succeeded request={request_id} "
        f"summary_chars={len(text)}"
    )
    return response, None


def _schedule_compact_compression_model_for_map_reduce(
    body: dict,
    api_key_name: Optional[str],
    client_ip: str,
    *,
    ingress_protocol: str,
) -> tuple[str | None, ScheduleResult | None, str | None]:
    """Return a route for compact segment/reduce calls using compressionModel.

    Even when the full compact prompt cannot fit the compression model for a
    single direct call, the configured compression model should still own the
    segmented map-reduce work.  Only fall back to the original model route when
    no compression model or no route is available.
    """
    compression_model = model_metadata.get_compression_model()
    if not compression_model:
        return None, None, "no compression model configured"

    from . import scheduler as scheduler_mod

    probe_body, _meta = compact_rescue.sanitized_compact_base(body)
    probe_body["stream"] = False
    probe_body["model"] = compression_model
    probe_body["_client_visible_model"] = compression_model
    probe_body["max_tokens"] = compact_rescue.reduce_max_tokens()
    probe_body.pop("max_output_tokens", None)
    route = scheduler_mod.schedule(
        probe_body,
        api_key_name=api_key_name or "",
        client_ip=client_ip,
        ingress_protocol=ingress_protocol,
    )
    if not route:
        return compression_model, None, f"compression model {compression_model} has no available route"
    first_routes = list(route.candidates) + list(route.saturated)
    metadata_channel, metadata_outbound = first_routes[0]
    binding = model_metadata.resolve_binding(
        compression_model,
        scope_key=str(metadata_channel.key),
        outbound_model=str(metadata_outbound),
    )
    if binding is None:
        return (
            compression_model,
            None,
            f"compression model {compression_model} has no effective metadata binding",
        )
    return compression_model, route, None


async def _run_compact_map_reduce_rescue(
    schedule_result: ScheduleResult,
    body: dict,
    request_id: str,
    api_key_name: Optional[str],
    client_ip: str,
    is_stream: bool,
    start_time: float,
    start_monotonic: float,
    *,
    ingress_protocol: str,
    affinity_hit: int,
) -> Response:
    messages = body.get("messages") if isinstance(body.get("messages"), list) else []
    direct_response, direct_skip_reason = await _run_compact_direct_rescue_with_compression_model(
        body,
        request_id,
        api_key_name,
        client_ip,
        ingress_protocol=ingress_protocol,
    )
    if direct_response is not None:
        await _finish_compact_success(
            request_id,
            body,
            direct_response,
            start_monotonic,
            retry_count=0,
            affinity_hit=affinity_hit,
        )
        if is_stream:
            return local_web_tools.maybe_wrap_anthropic_json_response_as_sse(direct_response)
        return direct_response
    if direct_skip_reason:
        print(f"[compact-rescue] direct compression skipped request={request_id}: {direct_skip_reason}")

    map_reduce_model, map_reduce_route, map_reduce_skip_reason = _schedule_compact_compression_model_for_map_reduce(
        body,
        api_key_name,
        client_ip,
        ingress_protocol=ingress_protocol,
    )
    if map_reduce_route is not None and map_reduce_model:
        print(
            f"[compact-rescue] map-reduce using compression model request={request_id} "
            f"model={map_reduce_model}"
        )
    elif map_reduce_skip_reason:
        print(f"[compact-rescue] map-reduce compression model skipped request={request_id}: {map_reduce_skip_reason}")
    active_schedule_result = map_reduce_route or schedule_result
    active_model = map_reduce_model if map_reduce_route is not None else str(body.get("model") or "")
    active_routes = list(active_schedule_result.candidates) + list(active_schedule_result.saturated)
    active_channel, active_outbound = active_routes[0] if active_routes else (None, None)
    active_scope = str(getattr(active_channel, "key", "") or "")
    bound_output_limit = model_metadata.max_output_tokens(
        active_model,
        scope_key=active_scope,
        outbound_model=str(active_outbound or ""),
    )
    bound_prompt_limit = model_metadata.safe_prompt_limit(
        active_model,
        scope_key=active_scope,
        outbound_model=str(active_outbound or ""),
        use_max_context=_channel_uses_max_context(
            active_channel, body, str(active_outbound or active_model),
        ),
    )
    segment_target = compact_rescue.chunk_target_tokens()
    if map_reduce_route is not None and bound_prompt_limit is not None:
        segment_target = max(1, min(segment_target, bound_prompt_limit))

    chunks = compact_rescue.split_messages_for_compact(
        messages,
        target_tokens=segment_target,
        model=active_model,
    )
    print(
        f"[compact-rescue] map-reduce request={request_id} "
        f"messages={len(messages)} chunks={len(chunks)} "
        f"target_tokens={compact_rescue.chunk_target_tokens()} "
        f"model={active_model or body.get('model')}"
    )
    try:
        async def run_segment(idx: int, count: int, key: str, chunk: list[Any]) -> tuple[str, str]:
            chunk_body = compact_rescue.build_segment_summary_body(
                body,
                chunk,
                segment_index=idx,
                segment_count=count,
            )
            if map_reduce_route is not None and map_reduce_model:
                chunk_body["model"] = map_reduce_model
            chunk_body["_client_visible_model"] = active_model
            if bound_output_limit is not None:
                chunk_body["max_tokens"] = min(
                    int(chunk_body.get("max_tokens") or bound_output_limit),
                    bound_output_limit,
                )
            sub_id = f"{request_id}:compact:{key}"
            response = await run_failover(
                active_schedule_result,
                chunk_body,
                sub_id,
                api_key_name,
                client_ip,
                False,
                time.time(),
                ingress_protocol=ingress_protocol,
            )
            obj, err = _anthropic_json_from_response(response)
            if err or obj is None:
                raise RuntimeError(err)
            text = compact_rescue.extract_anthropic_message_text(obj).strip()
            if not text:
                details = compact_rescue.empty_summary_diagnostics(obj)
                print(f"[compact-rescue] segment request={sub_id} produced empty summary: {details}")
                return "", details
            print(f"[compact-rescue] segment {idx}/{count} request={sub_id} summary chars={len(text)}")
            return text, ""

        concurrency = compact_rescue.segment_concurrency()
        print(
            f"[compact-rescue] running {len(chunks)} segment summaries in parallel "
            f"concurrency={'unlimited' if concurrency <= 0 else concurrency}"
        )
        slots = asyncio.Semaphore(concurrency) if concurrency > 0 else nullcontext()

        async def run_batch(jobs: list[tuple[int, str, list[Any]]], count: int) -> list[tuple[str, str]]:
            async def limited(idx: int, key: str, chunk: list[Any]) -> tuple[str, str]:
                async with slots:
                    return await run_segment(idx, count, key, chunk)

            results = await asyncio.gather(*(limited(*job) for job in jobs), return_exceptions=True)
            # A real error in any sibling must not be obscured by an empty summary.
            completed = []
            for (_, key, _), result in zip(jobs, results):
                if isinstance(result, Exception):
                    raise RuntimeError(f"segment {key}/{len(chunks)} failed: {result}") from result
                if isinstance(result, BaseException):
                    raise result
                completed.append(result)
            return completed

        jobs = [(idx, str(idx), chunk) for idx, chunk in enumerate(chunks, start=1)]
        results = await run_batch(jobs, len(chunks))
        summaries: list[str] = []
        retries = []
        for (idx, key, chunk), (text, details) in zip(jobs, results):
            if text:
                summaries.append(text)
                continue
            halves = compact_rescue.bisect_compact_segment(chunk, model=active_model)
            if not halves:
                raise RuntimeError(f"segment {idx}/{len(chunks)} produced empty summary; no safe split: {details}")
            # Reserve the two positions in chronology. The child call ids stay
            # tied to their original segment even as the prompt indices change.
            for part, half in enumerate(halves, start=1):
                retries.append((len(summaries) + 1, f"{key}.{part}", half))
                summaries.append("")

        # Exactly one retry round, with the same slots and no replay of successes.
        if retries:
            print(f"[compact-rescue] split retry request={request_id} parts={len(retries)}")
            retry_results = await run_batch(retries, len(summaries))
            for (idx, key, _), (text, details) in zip(retries, retry_results):
                if not text:
                    raise RuntimeError(f"segment {key} produced empty summary after split retry: {details}")
                summaries[idx - 1] = text

        reduce_body = compact_rescue.build_reduce_summary_body(body, summaries)
        if map_reduce_route is not None and map_reduce_model:
            reduce_body["model"] = map_reduce_model
        reduce_body["_client_visible_model"] = active_model
        if bound_output_limit is not None:
            reduce_body["max_tokens"] = min(
                int(reduce_body.get("max_tokens") or bound_output_limit),
                bound_output_limit,
            )
        final_response = await run_failover(
            active_schedule_result,
            reduce_body,
            f"{request_id}:compact:reduce",
            api_key_name,
            client_ip,
            False,
            time.time(),
            ingress_protocol=ingress_protocol,
        )
        obj, err = _anthropic_json_from_response(final_response)
        if err or obj is None:
            raise RuntimeError(f"reduce failed: {err}")
        text = compact_rescue.extract_anthropic_message_text(obj).strip()
        if not text:
            raise RuntimeError(f"reduce produced empty summary: {compact_rescue.empty_summary_diagnostics(obj)}")
        await _finish_compact_success(
            request_id,
            body,
            final_response,
            start_monotonic,
            retry_count=len(chunks) + len(retries),
            affinity_hit=affinity_hit,
        )
        if is_stream:
            return local_web_tools.maybe_wrap_anthropic_json_response_as_sse(final_response)
        return final_response
    except Exception as exc:
        msg = f"compact rescue failed: {exc}"
        request_elapsed_ms = _elapsed_ms(start_monotonic)
        await asyncio.to_thread(
            log_db.finish_error,
            request_id,
            msg[:4000],
            0,
            final_channel_key="compact-rescue",
            final_channel_type="internal",
            final_model=str(body.get("model") or "compact"),
            total_ms=None,
            request_elapsed_ms=request_elapsed_ms,
            http_status=500,
            affinity_hit=affinity_hit,
            upstream_protocol="compact-rescue",
        )
        return _json_error_for_ingress(ingress_protocol, 500, errors.ErrType.API, msg)


# ─── 主入口 ───────────────────────────────────────────────────────


class _PendingStreamResponseOwner:
    """Own stream resources until the Response is attached for ASGI consumption."""

    def __init__(self, abort_callback) -> None:
        self._abort_callback = abort_callback
        self._abort_task: asyncio.Task | None = None
        self._transferred = False

    def transfer(self) -> None:
        if self._abort_task is not None:
            raise RuntimeError("cannot transfer an aborting stream response")
        self._transferred = True

    async def abort(self) -> None:
        if self._transferred:
            return
        if self._abort_task is None:
            self._abort_task = asyncio.create_task(self._abort_callback())
        await await_ws_owned(self._abort_task)


def _set_pending_stream_owner(result: AttemptResult, abort_callback) -> AttemptResult:
    result._pending_stream_owner = _PendingStreamResponseOwner(abort_callback)
    result.response._parrot_abort_unconsumed_stream = abort_callback
    return result


async def _abort_pending_stream_result(result: AttemptResult | None) -> None:
    owner = getattr(result, "_pending_stream_owner", None)
    if owner is None:
        return
    try:
        await await_ws_owned(owner.abort())
    except BaseException:
        # Preserve the exception that triggered the abort. Resource/log cleanup is
        # internally best-effort and must not replace caller cancellation.
        pass


def _transfer_pending_stream_result(result: AttemptResult) -> None:
    owner = getattr(result, "_pending_stream_owner", None)
    if owner is not None:
        owner.transfer()


async def _finish_cancelled_failover_attempt(
    *,
    request_id: str,
    retry_count: int,
    ch: Channel,
    resolved_model: str,
    attempt_id,
    attempt_started_monotonic: float,
    start_monotonic: float,
    affinity_hit: int,
    proxy_name: str | None,
    upstream_transport: str,
    result: AttemptResult | None = None,
    terminalize_retry: bool = True,
) -> None:
    """Settle the orchestration-owned attempt before propagating cancellation."""

    if result is None:
        result = AttemptResult(
            outcome="cancelled",
            error_detail="cancelled before upstream attempt handoff",
            proxy_name=proxy_name,
        )
    if terminalize_retry and attempt_id is not None:
        await asyncio.to_thread(
            log_db.update_retry_attempt,
            attempt_id,
            final_round_id=result.round_id,
            connect_ms=result.connect_ms,
            first_byte_ms=result.first_byte_ms,
            idle_ms=result.idle_ms,
            total_ms=result.total_ms,
            attempt_elapsed_ms=_elapsed_ms(attempt_started_monotonic),
            ended_at=time.time(),
            outcome="cancelled",
            error_detail="cancelled before upstream attempt handoff",
            proxy_name=proxy_name or result.proxy_name,
            bytes_up=int(getattr(result, "proxy_bytes_up", 0) or 0),
            bytes_down=int(getattr(result, "proxy_bytes_down", 0) or 0),
            response_body=getattr(result, "full_response_text", None),
            usage=getattr(result, "usage", None),
            usage_observed=getattr(result, "usage_observed", None),
            settle=False,
        )
    await asyncio.to_thread(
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
        request_elapsed_ms=_elapsed_ms(start_monotonic),
        http_status=499,
        affinity_hit=affinity_hit,
        response_signals=getattr(result, "response_signals", None),
        http_header_model=getattr(result, "http_header_model", None),
        response_body=getattr(result, "full_response_text", None),
        usage=getattr(result, "usage", None),
        usage_observed=getattr(result, "usage_observed", None),
        upstream_protocol=getattr(ch, "protocol", "anthropic"),
        upstream_transport=upstream_transport,
        proxy_name=proxy_name or result.proxy_name,
        proxy_bytes_up=int(getattr(result, "proxy_bytes_up", 0) or 0),
        proxy_bytes_down=int(getattr(result, "proxy_bytes_down", 0) or 0),
        status="cancelled",
        **_request_stage_kwargs(result),
    )


class _KeyRestricted(Exception):
    outcome = "api_key_restricted"

    def __init__(self, block: apikey_guard.Block):
        super().__init__(block.message)
        self.block = block
        self.status = block.status


def _check_queued_key(api_key_name: str | None) -> None:
    if api_key_name and (block := apikey_guard.restriction(api_key_name)) is not None:
        raise _KeyRestricted(block)


async def run_failover(
    schedule_result: ScheduleResult,
    body: dict,
    request_id: str,
    api_key_name: Optional[str],
    client_ip: str,
    is_stream: bool,
    start_time: float,
    ingress_protocol: str = "anthropic",
    start_monotonic: float | None = None,
    skip_request_log: bool = False,
) -> Response:
    """执行调度候选的顺序重试。返回 FastAPI Response。

    内部完成：
      - retry_chain 插入 / 更新
      - scorer / cooldown 更新（成功清零、失败记入）
      - affinity 命中 touch；成功后（non-stream 或 stream 全量完成）写入新绑定
      - log_db 的 finish_success / finish_error
    """
    from . import search_tool_policy
    if not body.get(search_tool_policy.ROUND_KEY):
        body = search_tool_policy.restore_replay(body, ingress_protocol, api_key_name)
        try:
            search_tool_policy.validate(body)
        except GuardError as exc:
            return _json_error_for_ingress(
                ingress_protocol,
                exc.status,
                errors.ErrType.INVALID_REQUEST,
                exc.message,
                headers=errors.NO_RETRY_HEADERS if errors.is_non_retryable_http_status(exc.status) else None,
            )
        if search_tool_policy.needs_loop(body):
            search_route = schedule_result
            async def invoke_search_round(round_body):
                nonlocal search_route
                response = await run_failover(
                    search_route, round_body, request_id, api_key_name, client_ip,
                    bool(round_body.get("stream")), start_time, ingress_protocol=ingress_protocol,
                    start_monotonic=start_monotonic, skip_request_log=skip_request_log,
                )
                search_route = search_tool_policy.advance_route(search_route, response)
                return response
            if is_stream:
                return search_tool_policy.stream(
                    body, ingress_protocol, invoke_search_round,
                    request_id=request_id, api_key_name=api_key_name,
                )
            return await search_tool_policy.run(
                body, ingress_protocol, invoke_search_round,
                request_id=request_id, api_key_name=api_key_name,
            )

    if start_monotonic is None:
        # Legacy callers start outer elapsed at entry; wall time never enters durations.
        start_monotonic = time.monotonic()
    candidates = list(schedule_result.candidates)
    from .anthropic import continuation as claude_continuation
    if ingress_protocol == "anthropic":
        body = claude_continuation.ingress_body(body)
    initial_saturated = list(schedule_result.saturated)
    all_initial_candidates = candidates + initial_saturated
    try:
        claude_plan = (claude_continuation.plan(body, api_key_name or "", all_initial_candidates)
                       if ingress_protocol == "anthropic" else claude_continuation.ContinuationPlan())
    except claude_continuation.ContinuationError as exc:
        if not skip_request_log:
            await asyncio.to_thread(log_db.finish_error, request_id, str(exc), 0, http_status=400)
        return _json_error_for_ingress(ingress_protocol, 400, errors.ErrType.INVALID_REQUEST,
                                      str(exc), headers=errors.NO_RETRY_HEADERS)
    candidates = claude_continuation.candidates_for(claude_plan, candidates)
    initial_saturated = claude_continuation.candidates_for(claude_plan, initial_saturated)
    all_initial_candidates = candidates + initial_saturated
    claude_history_recovered = False
    if any(getattr(channel, "provider", "") == "antigravity" for channel, _model in all_initial_candidates):
        from .antigravity.request_context import ensure_context
        body = ensure_context(body)
    if any(bool(getattr(channel, "cc_mimicry", False)) for channel, _model in all_initial_candidates):
        # Capture the authenticated principal and original branch before either
        # bridge translation or recovery rebuild changes the public payload.
        origin = cc_isolation.source(body, api_key_name or "", ingress_protocol)
        body = cc_mimicry.ensure_request_context(body)
        body[cc_isolation.SOURCE] = origin
    if any(getattr(channel, "provider", "") == "zhipu" for channel, _model in all_initial_candidates):
        from .oauth.zhipu.request_context import ensure_request_context
        body = ensure_request_context(body, api_key_name=api_key_name)
    if any(getattr(channel, "provider", "") == "workbuddy" for channel, _model in all_initial_candidates):
        from .providers.workbuddy_context import ensure_context
        body = ensure_context(body, request_id=request_id, api_key_name=api_key_name or "")
    codex_contexts = None
    if any(isinstance(channel, OpenAIOAuthChannel) for channel, _model in all_initial_candidates):
        codex_contexts = body.setdefault(ACCOUNT_CONTEXTS_KEY, {})
    client_visible_model = str(
        body.get("_client_visible_model") or body.get("model") or ""
    ).strip()
    affinity_hit = 1 if schedule_result.affinity_hit else 0
    fp_query = schedule_result.fp_query
    client_key = getattr(schedule_result, "client_key", None)
    bound_channel_key = getattr(schedule_result, "bound_channel_key", None)
    encrypted_content_count = int(
        getattr(schedule_result, "encrypted_content_count", 0) or 0
    )
    portable_body: Optional[dict] = None
    request_has_compaction = compaction_owner.has_complete_compaction(body)
    if encrypted_content_count > 0 and not request_has_compaction:
        stripped_body, removed_ec = _retry_body_without_encrypted_content(body, preserve_anthropic=True)
        if removed_ec > 0:
            portable_body = stripped_body

    cfg = config.get()
    timeouts = cfg.get("timeouts") or {}
    total_timeout = int(timeouts.get("total", 600))
    deadline_ts = start_time + total_timeout

    if ingress_protocol == "anthropic" and compact_rescue.is_claude_code_compact_request(body):
        try:
            await asyncio.to_thread(
                log_db.update_pending,
                request_id,
                msg_count=len(body.get("messages") or []),
                tool_count=0,
                reasoning_effort=None,
            )
        except Exception:
            pass
        if is_stream:
            task = asyncio.create_task(_run_compact_map_reduce_rescue(
                schedule_result,
                body,
                request_id,
                api_key_name,
                client_ip,
                False,
                start_time,
                start_monotonic,
                ingress_protocol=ingress_protocol,
                affinity_hit=affinity_hit,
            ))
            return local_web_tools.stream_anthropic_response_task_with_pings(task)
        return await _run_compact_map_reduce_rescue(
            schedule_result,
            body,
            request_id,
            api_key_name,
            client_ip,
            False,
            start_time,
            start_monotonic,
            ingress_protocol=ingress_protocol,
            affinity_hit=affinity_hit,
        )

    retry_count = 0
    # Shared across the whole request: changing candidates must not replenish
    # the configured same-candidate transient retry budget.
    transient_retry_limit = _transient_retry_limit(cfg)
    transient_retries_used = 0
    # Same-channel retries granted by error rules, per (rule, channel).
    rule_progress: dict[tuple[str, str], list[int]] = {}
    # Pass-through rules run their steps once per (rule, channel) in a request; retries only count.
    passthrough_ran: set[tuple[str, str]] = set()
    # Client-facing answer of the rule that handled the latest failed attempt.
    last_rule_response: dict | None = None
    earliest_quota: error_rules.RulePause | None = None
    refreshed_once: set[str] = set()
    zhipu_pat_retried = False
    codex_ws_recovered: set[str] = set()
    codex_http_fallback: set[str] = set()
    retried_without_context_1m: set[tuple[str, str]] = set()
    retried_with_antigravity_credits: set[tuple[str, str]] = set()
    gemini_auth_tried: dict[str, set[str]] = {}
    gemini_auth_override: dict[str, str] = {}
    retried_without_encrypted_content = False
    retried_without_anthropic_thinking = False
    last_result: Optional[AttemptResult] = None
    structured_attempts: list[dict] = []
    rate_limit_retry_afters: list[float] = []
    # 跟踪真实最后尝试的渠道（不同于"候选列表最后一条"，因为 OAuth 重刷会重试同 ch）
    last_ch_key: Optional[str] = None
    last_ch_type: Optional[str] = None
    last_model: Optional[str] = None
    last_ch_protocol: Optional[str] = None

    # 把 candidates 改成可扩展的 list（OAuth 刷 token 后重试同渠道）
    pending = list(candidates)  # 仍从首位取
    idx = 0
    attempt_order = 0
    # 并发饱和的候选：scheduler filter 挑出来的 + main loop 中竞态占满的
    saturated_extras: list[tuple[Channel, str]] = []

    queued_candidates = initial_saturated
    while True:
        slot_reserved = False
        reserved_alternates = []
        if idx >= len(pending):
            # Waiting only acquires capacity. Once admitted, a queued candidate
            # uses the same attempt, recovery, settlement and release path below.
            # Consume the original wait set once; a retry that loses capacity
            # may enqueue that same candidate again without replenishing retries.
            waiting = queued_candidates + saturated_extras
            queued_candidates = []
            saturated_extras = []
            if not waiting:
                break
            seen = set()
            candidate_keys = []
            for queued_ch, queued_model in waiting:
                identity = (queued_ch.key, queued_model)
                if identity not in seen:
                    seen.add(identity)
                    candidate_keys.append((
                        channel_state.effect_key(queued_ch), (queued_ch, queued_model),
                    ))
            cc_cfg = cfg.get("concurrency") or {}
            queue_wait_s = float(cc_cfg.get("queueWaitSeconds", 30))
            # Queue time remains outside each upstream round's total budget.
            reserved = (await concurrency.acquire_from_candidates(candidate_keys, queue_wait_s)
                        if queue_wait_s > 0 else None)
            if reserved is None:
                failure = queue_failure(queue_wait_s)
                await asyncio.to_thread(
                    log_db.finish_error, request_id, failure.message, retry_count,
                    final_channel_key=None, final_channel_type=None, final_model=None,
                    connect_ms=None, first_token_ms=None, total_ms=None,
                    request_elapsed_ms=_elapsed_ms(start_monotonic),
                    http_status=429, affinity_hit=affinity_hit, upstream_protocol=None,
                )
                return _json_error_for_ingress(
                    ingress_protocol, 429, "rate_limit_error", failure.message, code=failure.code,
                )
            _reserved_key, candidate = reserved
            reserved_alternates = [pair for pair in waiting
                                   if (pair[0].key, pair[1]) != (candidate[0].key, candidate[1])]
            pending.append(candidate)
            slot_reserved = True

        ch, resolved_model = pending[idx]
        from .antigravity import argon
        argon_tier_selection = (
            getattr(ch, "provider", "") == "antigravity"
            and body.get("model") == argon.BASE and resolved_model in argon.VARIANTS
            and client_visible_model == argon.BASE
        )
        attempt_visible_model = resolved_model if argon_tier_selection else client_visible_model
        attempt_order += 1
        last_ch_key, last_ch_type, last_model = ch.key, ch.type, resolved_model
        last_ch_protocol = getattr(ch, "protocol", "anthropic")

        # 并发 slot 获取（快速路径；filter 过但竞态满了 → 放到 saturated 备选）
        acquired = slot_reserved or await concurrency.try_acquire(channel_state.effect_key(ch))
        if not acquired:
            # 竞态：filter 时还有位置，现在满了 → 作为排队备选
            # 注：_filter_candidates 已把饱和的挑走，这里主要兜底并发 filter 后瞬间占满的情况
            saturated_extras.append((ch, resolved_model))
            idx += 1
            continue

        # The normal slot and the scoped half-open admission have different
        # purposes: a stale candidate/queued caller must not bypass a new pause.
        allowed, trial = quota_recovery.route(ch, resolved_model, claim=body.get("generate") is not False)
        if not allowed or (trial is not None and body.get("generate") is False):
            concurrency.release(channel_state.effect_key(ch))
            queued_candidates.extend(reserved_alternates)
            idx += 1
            continue
        paused_result = _workbuddy_account_pause_result(ch)
        release_done = False
        slot_phase_complete = False
        pending_stream_result: AttemptResult | None = None
        attempt_body: dict | None = None

        def _release_once(_key=channel_state.effect_key(ch), _trial=trial):
            nonlocal release_done
            if release_done:
                return
            release_done = True
            if attempt_body is not None:
                release_request_turn_serialization(attempt_body)
            quota_recovery.release(_trial)
            concurrency.release(_key)

        attempt_id = None
        attempt_handed_off = False
        attempt_started_monotonic = time.monotonic()
        _attempt_proxy: str | None = _pick_non_direct_proxy_name(ch, resolved_model)
        use_responses_ws = ch.key not in codex_http_fallback and _should_use_responses_upstream_ws(
            ch, ingress_protocol=ingress_protocol, cfg=cfg,
        )
        try:
            _check_queued_key(api_key_name)

            async def _record_attempt() -> None:
                nonlocal attempt_id
                attempt_id = await asyncio.to_thread(
                    log_db.record_retry_attempt,
                    request_id, attempt_order, ch.key, ch.type, resolved_model,
                    time.time(), proxy_name=_attempt_proxy,
                    upstream_protocol=getattr(ch, "protocol", "anthropic"),
                    client_visible_model=attempt_visible_model,
                )

            # The assignment runs in the owned task so cancellation cannot lose the
            # handle of a worker that still inserts the retry row.
            await await_ws_owned(_record_attempt())
            if _attempt_proxy:
                await await_ws_owned(asyncio.to_thread(
                    log_db.update_pending, request_id, proxy_name=_attempt_proxy,
                ))

            effective_is_stream = is_stream
            attempt_body = _attempt_body_for_channel(
                body, ch.key, bound_channel_key, portable_body,
            )
            attempt_body = claude_continuation.for_channel(claude_plan, attempt_body, ch)
            registry_choice = (getattr(schedule_result, "call_choices", None) or {}).get((ch.key, resolved_model))
            if registry_choice is not None:
                from .model_registry import runtime as model_registry
                attempt_body = model_registry.apply(attempt_body, registry_choice, ingress_protocol)
            if argon_tier_selection:
                # Keep the trusted scheduling model for AG's late permission
                # checks. Wire/response/billing still use the resolved tier.
                attempt_body = {**attempt_body, "_client_visible_model": resolved_model}
            if (ch.key, resolved_model) in retried_with_antigravity_credits:
                attempt_body = {**attempt_body, "_parrot_antigravity_use_credits": True}
            if ch.key in gemini_auth_override:
                attempt_body = {**attempt_body, "_parrot_gemini_auth_mode": gemini_auth_override[ch.key]}
            attempt_body["_codex_turn_serialization_required"] = True
            if isinstance(ch, OpenAIOAuthChannel):
                # Replay recovery can deep-copy the body; identity still belongs to the request.
                attempt_body[ACCOUNT_CONTEXTS_KEY] = codex_contexts
                # Share leases with the shallow copies made by prompt rules and budget clamping.
                attempt_body[TURN_LEASES_KEY] = {}
            attempt_handed_off = True
            with quota_recovery.bound(trial):
                if paused_result is not None:
                    result = paused_result
                elif use_responses_ws:
                    result = await _try_openai_oauth_responses_ws_channel(
                        ch, resolved_model, attempt_body, effective_is_stream, deadline_ts, start_time,
                        fp_query, attempt_body.get("messages") or [], api_key_name, client_ip,
                        request_id, retry_count, affinity_hit, client_key=client_key,
                        retry_attempt_id=attempt_id,
                        start_monotonic=start_monotonic,
                        attempt_start_monotonic=attempt_started_monotonic,
                        terminal_release=_release_once,
                    )
                else:
                    result = await _try_channel(
                        ch, resolved_model, attempt_body, effective_is_stream, deadline_ts, start_time,
                        fp_query, attempt_body.get("messages") or [], api_key_name, client_ip,
                        request_id, retry_count, affinity_hit,
                        ingress_protocol=ingress_protocol,
                        client_key=client_key,
                        retry_attempt_id=attempt_id,
                        start_monotonic=start_monotonic,
                        attempt_start_monotonic=attempt_started_monotonic,
                        terminal_release=_release_once,
                    )
            result = _request_invalid_result_if_needed(result, ch)
            ag_signal = None
            ag_validation = False
            if getattr(ch, "provider", "") == "antigravity" and not result.success:
                ag_raw, ag_signal = _antigravity_error_evidence(result)
                ag_validation = _freeze_antigravity_validation(ch, ag_signal)
                # Application errors inside a 200 JSON/SSE envelope carry their
                # original identities in the decoder, not in translated text.
                if not result.stream_started and ag_signal["diagnostic"].get("http_status") == 200:
                    semantic_status = {
                        "request_rejected": 400, "validation_required": 403,
                        "account_restricted": 403, "service_disabled": 403, "content_rejected": 429,
                        "quota_exhausted": 429, "account_quota_exhausted": 429,
                        "rate_limit": 429,
                    }.get(ag_signal["classification"])
                    if semantic_status is None:
                        semantic_status = {
                            "antigravity_model_retired": 404,
                            "antigravity_client_unsupported": 502,
                        }.get(ag_signal["diagnostic"].get("local_code"))
                    if semantic_status is None and isinstance(ag_raw, dict) and isinstance(ag_raw.get("error"), dict) and ag_raw["error"].get("code") == 429:
                        semantic_status = 429  # Unknown rate rejection: bounded pause, never credits.
                    if semantic_status is not None:
                        result.http_status = semantic_status
                    if result.retry_after_seconds is None:
                        result.retry_after_seconds = ag_signal["retry_after"]
                result.translator_ctx = {
                    **(result.translator_ctx or {}),
                    "antigravity_error": ag_signal["diagnostic"],
                }
                if ag_signal["stop_failover"]:
                    result.outcome = "guard_error"
            trial_failed = not (result.success or result.stream_started) and quota_recovery.failed(trial, ch, resolved_model, result)
            pending_stream_result = result
            last_result = result
            quota_exhaustion = bounded_account_quota_error(result, ch)
            if ag_signal is not None and not ag_signal["account_quota_exhausted"]:
                quota_exhaustion = None
            if ag_signal and ag_signal["classification"] == "service_disabled":
                rule_obs = _service_disabled_observation(ch, resolved_model, result, ag_raw, ag_signal)
            else:
                rule_obs = error_rules.observe(ch, resolved_model, result)
            rule_chain = [] if ag_validation else error_rules.match_chain(rule_obs)
            rule_match = error_rules.decisive(rule_chain)
            if not result.success and not result.stream_started:
                structured_attempts.append(
                    _structured_attempt_error(result, attempt_order, ch),
                )
                if (
                    result.http_status == 429
                    and quota_exhaustion is None
                    and isinstance(result.retry_after_seconds, (int, float))
                    and result.retry_after_seconds > 0
                ):
                    rate_limit_retry_afters.append(float(result.retry_after_seconds))
            if _attempt_proxy and not result.proxy_name:
                result.proxy_name = _attempt_proxy

            retry_update = asyncio.to_thread(
                log_db.update_retry_attempt,
                attempt_id,
                final_round_id=result.round_id,
                connect_ms=result.connect_ms,
                first_byte_ms=result.first_byte_ms,
                idle_ms=result.idle_ms,
                attempt_elapsed_ms=(
                    None if result.stream_started else _elapsed_ms(attempt_started_monotonic)
                ),
                request_upload_ms=result.request_upload_ms,
                response_headers_wait_ms=result.response_headers_wait_ms,
                response_body_first_byte_wait_ms=result.response_body_first_byte_wait_ms,
                total_ms=result.total_ms,
                ended_at=(None if result.stream_started else time.time()),
                outcome=("open" if result.stream_started else result.outcome),
                error_detail=(result.error_detail or "")[:4000] if result.error_detail else None,
                proxy_name=result.proxy_name,
                bytes_up=int(getattr(result, "proxy_bytes_up", 0) or 0),
                bytes_down=int(getattr(result, "proxy_bytes_down", 0) or 0),
                response_body=getattr(result, "full_response_text", None),
                usage=getattr(result, "usage", None),
                usage_observed=getattr(result, "usage_observed", None),
            )
            try:
                await await_ws_owned(retry_update)
            except asyncio.CancelledError:
                if not result.success and not result.stream_started:
                    await await_ws_owned(_finish_cancelled_failover_attempt(
                        request_id=request_id,
                        retry_count=retry_count,
                        ch=ch,
                        resolved_model=resolved_model,
                        attempt_id=attempt_id,
                        attempt_started_monotonic=attempt_started_monotonic,
                        start_monotonic=start_monotonic,
                        affinity_hit=affinity_hit,
                        proxy_name=result.proxy_name,
                        upstream_transport=("ws" if use_responses_ws else "http"),
                        result=result,
                        terminalize_retry=False,
                    ))
                raise
            slot_phase_complete = True
        except (turn_queue.AdmissionStopped, _KeyRestricted) as exc:
            await turn_queue.finish_stopped(
                exc, request_id=request_id, attempt_id=attempt_id, channel=ch, model=resolved_model,
                retry_count=retry_count, start_monotonic=start_monotonic,
                attempt_start_monotonic=attempt_started_monotonic, affinity_hit=affinity_hit,
                transport="ws" if use_responses_ws else "http",
            )
            if isinstance(exc, _KeyRestricted):
                return apikey_guard.http_response(exc.block, anthropic=ingress_protocol == "anthropic")
            return _json_error_for_ingress(
                ingress_protocol, exc.status, errors.ErrType.TIMEOUT, str(exc), code=exc.code,
            )
        except asyncio.CancelledError:
            if not attempt_handed_off:
                await await_ws_owned(_finish_cancelled_failover_attempt(
                    request_id=request_id,
                    retry_count=retry_count,
                    ch=ch,
                    resolved_model=resolved_model,
                    attempt_id=attempt_id,
                    attempt_started_monotonic=attempt_started_monotonic,
                    start_monotonic=start_monotonic,
                    affinity_hit=affinity_hit,
                    proxy_name=_attempt_proxy,
                    upstream_transport=("ws" if use_responses_ws else "http"),
                ))
            raise
        finally:
            if not slot_phase_complete:
                await _abort_pending_stream_result(pending_stream_result)
                _release_once()

        # No later await may retain a completed non-stream/error upstream slot.
        if not result.stream_started:
            _release_once()

        if getattr(ch, "protocol", "") == "gemini":
            from .channel.gemini_api_channel import GeminiApiChannel
            if isinstance(ch, GeminiApiChannel) and (
                result.success
                or result.stream_started
                or (result.http_status is not None and result.http_status != 401)
            ):
                used_mode = str(
                    (result.translator_ctx or {}).get("gemini_auth_mode")
                    or gemini_auth_override.get(ch.key)
                    or ch.active_auth_mode()
                )
                ch.remember_auth_mode(used_mode)

        if result.success or result.stream_started:
            # Non-stream success is also rebound at the orchestration boundary so
            # every successful candidate (including specialized transports) moves
            # the stable session owner.  Streaming success rebinds on completion.
            if result.success and not result.stream_started and fp_query:
                affinity.upsert(
                    fp_query, channel_state.effect_key(ch), resolved_model,
                    prompt_cache_key=_openai_prompt_cache_key_from_body(ingress_protocol, body),
                )
            # 成功已完成；或已发首包但出错（已用 SSE error 收尾）
            # 注意：scorer / cooldown / affinity / log_db 在 _try_channel 内完成
            # 并发 slot release 挂到响应体 finally：stream 消费完 / 客户端断开都会释放
            try:
                if result.success and body.get(search_tool_policy.ROUND_KEY):
                    result.response._parrot_search_candidate = (ch, resolved_model)
                    result.response._parrot_search_attempt_handle = attempt_id
                _attach_release_to_response(result.response, _release_once)
                _transfer_pending_stream_result(result)
                return result.response
            except BaseException:
                await _abort_pending_stream_result(result)
                _release_once()
                raise
        # 非成功：立即释放 slot，进入下一候选
        _release_once()

        if ag_validation or (
            getattr(ch, "provider", "") == "antigravity"
            and result.outcome == "candidate_guard"
            and result.error_code == "antigravity_validation_required"
        ):
            # Neither a verified challenge nor a local pre-dispatch freeze is
            # a reason to refresh a token, apply a generic rule, or retry A.
            queued_candidates.extend(reserved_alternates)
            retry_count += 1
            idx += 1
            continue

        if getattr(result, "_workbuddy_pause_guard", False):
            # No upstream attempt was dispatched. Do not refresh, retry this
            # candidate, or execute any health effect for an existing pause.
            # Queue admission selected only one slot, not the whole wait set.
            queued_candidates.extend(reserved_alternates)
            retry_count += 1
            idx += 1
            continue

        if trial_failed and result.outcome not in {"request_invalid", "guard_error"}:
            queued_candidates.extend(reserved_alternates)
            retry_count += 1
            idx += 1
            continue

        # Accepted Zhipu bodies cannot be replayed, even before downstream
        # output. Still pass through the normal terminal request-error mapping;
        # stopping retries must not turn an already classified 400 into 503.
        zhipu_body_started = False
        if getattr(ch, "provider", "") == "zhipu":
            observed = (result.translator_ctx or {}).get("zhipu_auth") or {}
            zhipu_body_started = observed.get("phase") == "response_body"
            if zhipu_body_started and result.http_status == 401 and not observed.get("quota"):
                from .oauth.zhipu.runtime import mark_model_auth_error
                await asyncio.to_thread(mark_model_auth_error, ch, observed)

        if isinstance(ch, OpenAIOAuthChannel) and use_responses_ws:
            recovery_code = result.error_code in WS_RESET_CODES
            fallback = result.http_status == 426
            allowed = _recovery_retry_allowed(
                "codexHttpFallback" if fallback else "codexWebsocketRecovery", cfg,
            )
            if allowed and ((recovery_code and ch.key not in codex_ws_recovered)
                            or (fallback and ch.key not in codex_http_fallback)):
                full = rebuild_full_request(body, api_key_name=api_key_name or "",
                                            channel_key=ch.key, model=resolved_model)
                if full is not None and not (fallback and full.get("generate") is False):
                    body = full
                    if fallback:
                        codex_http_fallback.add(ch.key)
                    else:
                        codex_ws_recovered.add(ch.key)
                    retry_count += 1
                    continue
            if recovery_code:
                # An unresolved state anchor cannot be retried on another account.
                result.outcome = "request_invalid"

        if (not claude_history_recovered and not result.stream_started
                and claude_continuation.can_recover(claude_plan, result)):
            body = claude_continuation.rebuild(claude_plan, body)
            claude_plan = claude_continuation.after_rebuild(claude_plan)
            claude_history_recovered = True
            retry_count += 1
            continue

        if (
            getattr(ch, "protocol", "") == "gemini"
            and not result.success and not result.stream_started
            and result.http_status == 401
            and result.outcome not in {"guard_error", "candidate_guard"}
        ):
            from .channel.gemini_api_channel import GeminiApiChannel
            if isinstance(ch, GeminiApiChannel):
                used_mode = str(
                    (result.translator_ctx or {}).get("gemini_auth_mode")
                    or gemini_auth_override.get(ch.key)
                    or ch.active_auth_mode()
                )
                tried = gemini_auth_tried.setdefault(ch.key, set())
                tried.add(used_mode)
                nxt = ch.next_fallback_auth_mode(tried)
                if nxt:
                    gemini_auth_override[ch.key] = nxt
                    retry_count += 1
                    print(
                        f"[failover] Gemini API auth {used_mode!r} got 401 on {ch.key}/{resolved_model}; "
                        f"retrying same channel with {nxt!r}"
                    )
                    continue

        from .openai import anthropic_reasoning_replay
        if (
            not retried_without_anthropic_thinking
            and not zhipu_body_started
            and ingress_protocol in {"responses", "anthropic"}
            and getattr(ch, "protocol", "") == "anthropic"
            and not result.success and not result.stream_started
            and result.outcome not in {"guard_error", "candidate_guard"}
            and _recovery_retry_allowed("claudeThinkingFallback", cfg)
            and result.anthropic_thinking_history_rejected
        ):
            retried_without_anthropic_thinking = True
            remembered = anthropic_reasoning_replay.remember_rejected_history(
                ch.key, result.anthropic_rejected_thinking_keys,
            )
            body = anthropic_reasoning_replay.retry_request(body)
            if portable_body is not None:
                portable_body = anthropic_reasoning_replay.retry_request(portable_body)
            retry_count += 1
            print(f"[failover] thinking history rejected for {ch.key}/{resolved_model}; retrying once without thinking history"
                  + (f", {remembered} rejected block(s) dropped on later requests" if remembered else ""))
            continue

        if not result.success and not result.stream_started:
            last_rule_response = None
        if (
            rule_match is not None and ag_signal is not None and result.http_status == 429
            and str(getattr(ch, "provider", "")) == "antigravity"
        ):
            # Spending credits the account allows is a recovery, like the replays above: it
            # goes before the rules, which see the attempt again only if that retry fails too.
            from .antigravity.quota import apply_request_429, credit_retry_available
            ag_credits_key = (ch.key, resolved_model)
            ag_kwargs = dict(
                account_key=ch.account_key, expected_state_key=getattr(ch, "state_key", None),
                used_credits=_antigravity_credits_used(retried_with_antigravity_credits, ag_credits_key, result),
                http_status=ag_signal["diagnostic"].get("http_status"),
            )
            if not (getattr(ch, "custom_backend", "") == "agy-acp-cli") and credit_retry_available(ag_raw, **ag_kwargs) and apply_request_429(
                channel_state.effect_key(ch), resolved_model, ag_raw,
                retry_after=result.retry_after_seconds, base_url=getattr(ch, "base_url", None), **ag_kwargs,
            ):
                retried_with_antigravity_credits.add(ag_credits_key)
                print(f"[failover] Antigravity model quota exhausted on {ch.key}/{resolved_model}; "
                      "retrying same channel with GOOGLE_ONE_AI credits before error rules")
                retry_count += 1
                continue

        # Same-channel recoveries also go before the rules: a rule sees the attempt
        # only when no recovery applies or the recovery was already used.
        # 下游请求内容错误（例如坏 encrypted_content）：对坏 EC 做一次同渠道降级重试：
        # 剥掉本次请求 input 里的 encrypted_content，让下游 transcript owner 在成功
        # 响应中拿到新的 EC。
        if (
            result.outcome == "request_invalid"
            and not zhipu_body_started
            and _invalid_ec_cleanup_retry_allowed(
                body, result.error_detail or "invalid request", cfg, retried_without_encrypted_content,
            )
        ):
            cleared_replay = _maybe_clear_codex_reasoning_replay(result.translator_ctx)
            retry_body, removed_ec = _retry_body_without_encrypted_content(body)
            if removed_ec > 0 or cleared_replay:
                retried_without_encrypted_content = True
                body = retry_body
                retry_count += 1
                print(
                    f"[failover] invalid encrypted_content for {ch.key}/{resolved_model}; "
                    f"retrying same channel without {removed_ec} encrypted_content item(s)"
                )
                continue

        # The terminal branches below settle these before a recovery could apply.
        recovery_closed = (
            zhipu_body_started
            or result.outcome in ("guard_error", "request_invalid")
            or (ag_signal is not None and ag_signal["classification"] in {"validation_required", "account_restricted", "service_disabled"})
        )

        # Only a raw request-setup model 401 may reject a PAT. A mapped 2xx
        # business error/SSE error is already response-body and cannot replay.
        zhipu_pat_failed = False
        if not recovery_closed and getattr(ch, "provider", "") == "zhipu":
            from .oauth.zhipu import runtime as zhipu_runtime
            from .oauth.zhipu.response import replayable_rejection
            observed = (result.translator_ctx or {}).get("zhipu_auth") or {}
            if (not zhipu_pat_retried and observed.get("mode") == "oauth"
                    and replayable_rejection(result) and quota_exhaustion is None
                    and _recovery_retry_allowed("oauthRefresh", cfg)
                    and os.environ.get("PARROT_NO_REFRESH") != "1"
                    and getattr(getattr(result, "error_advice", None), "kind", "") not in {
                        "usage_limit", "quota", "entitlement", "rate_limit"}):
                zhipu_pat_retried = True
                try:
                    await asyncio.to_thread(zhipu_runtime.recover_project_token, ch.account_key, observed)
                    retry_count += 1
                    continue  # Rebuild body/auth/signer; request context survives.
                except Exception:
                    # Management auth errors set relogin_required under CAS;
                    # neither those nor a network failure prove model rejection
                    # of a newly issued token. Never disable based on the old 401.
                    zhipu_pat_failed = True

        # 未发首包失败：判断是否 OAuth 401/403 可刷一次
        if (
            not recovery_closed
            and _recovery_retry_allowed("oauthRefresh", cfg)
            and os.environ.get("PARROT_NO_REFRESH") != "1"
            and ch.type == "oauth"
            and getattr(ch, "provider", "") != "zhipu"
            and result.http_status in (401, 403)
            and not (getattr(ch, "custom_backend", "") == "agy-acp-cli" and result.http_status == 403)
            and (getattr(ch, "provider", "") not in {"workbuddy", "qoder"} or result.http_status == 401)
            and not result.openai_oauth_html_403
            and quota_exhaustion is None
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
                business = getattr(ch, "provider", "") == "antigravity"
                with (oauth_manager.antigravity_business_refresh(ak) if business else nullcontext()):
                    await oauth_manager.force_refresh(ak, **({"expected_state_key": expected} if expected else {}),
                                                      **({"observation": observed} if observed else {}))
                with oauth_manager.account_generation_guard(expected) as current:
                    if not current:
                        raise ValueError("OAuth account generation was deleted")
                print(f"[failover] OAuth 401/403 on {ch.key}, refreshed; retrying same channel")
                retry_count += 1
                continue
            except Exception as exc:
                from .antigravity import DispatchGuardError
                if isinstance(exc, DispatchGuardError) and exc.code == "antigravity_validation_required":
                    queued_candidates.extend(reserved_alternates)
                    retry_count += 1
                    idx += 1
                    continue
                print(f"[failover] OAuth refresh failed for {ch.key}: {exc}")
                with oauth_manager.account_generation_guard(getattr(ch, "state_key", None)) as current:
                    if not current:
                        retry_count += 1
                        idx += 1
                        continue
                from . import oauth_refresh_failure
                refresh_error, effect = oauth_refresh_failure.apply(
                    ak, exc, expected_state_key=getattr(ch, "state_key", None), provider=getattr(ch, "provider", ""),
                    observation=(result.translator_ctx or {}).get("oauth_refresh"))
                if effect is not None:
                    reporting.refresh_failed(ak, refresh_error, effect, source="request", observation=notification_observation)
                # fallthrough 到规则与普通失败处理

        # 自动透传的 1M entitlement 不足不是渠道故障：同渠道去掉 context-1m
        # 重试一次；渠道明确强制 1M 时不能反向撤销该兼容策略。
        context_retry_key = (ch.key, resolved_model)
        if (
            not recovery_closed
            and _recovery_retry_allowed("claudeContext1mFallback", cfg)
            and not _channel_forces_context_1m(ch, resolved_model)
            and _is_context_1m_credit_error(result, resolved_model, body)
            and context_retry_key not in retried_without_context_1m
        ):
            retried_without_context_1m.add(context_retry_key)
            body = _retry_body_without_context_1m(body)
            print(f"[failover] context-1m rejected for {ch.key}/{resolved_model}; retrying same channel without context-1m")
            retry_count += 1
            continue

        if rule_match is not None:
            try:
                # Labelled only now: the protocol recoveries above may take the attempt first.
                if attempt_id is not None:
                    await asyncio.to_thread(log_db.update_retry_attempt, attempt_id,
                                            error_rule_id=rule_match.id, error_category=rule_match.category)
                for observer in rule_chain:
                    if observer is not rule_match:
                        # Pass-through rules ahead of the deciding one only mark, count and notify.
                        error_rule_effects.record_hit(ch, resolved_model, observer, rule_obs,
                                                      message=result.error_detail or "",
                                                      connect_ms=_scorer_connect_ms(result))
                        if (observer.id, ch.key) in passthrough_ran:
                            continue
                        passthrough_ran.add((observer.id, ch.key))
                        error_rule_effects.run_steps(ch, resolved_model, observer, rule_obs,
                                                     [s for s in observer.steps if s["type"] != "retry"],
                                                     message=result.error_detail or "",
                                                     connect_ms=_scorer_connect_ms(result))
                step = await _apply_error_rule(
                    rule_match, rule_obs, ch, resolved_model, result,
                    progress=rule_progress, deadline_ts=deadline_ts,
                    can_retry=not zhipu_body_started and result.upstream_should_retry is not False,
                )
            except asyncio.CancelledError:
                # The client left while a retry step was waiting; the entrypoints only catch Exception.
                await await_ws_owned(_finish_cancelled_failover_attempt(
                    request_id=request_id, retry_count=retry_count, ch=ch, resolved_model=resolved_model,
                    attempt_id=attempt_id, attempt_started_monotonic=attempt_started_monotonic,
                    start_monotonic=start_monotonic, affinity_hit=affinity_hit, proxy_name=result.proxy_name,
                    upstream_transport=("ws" if use_responses_ws else "http"), result=result,
                    terminalize_retry=False,
                ))
                raise
            if step.kind == "retry":
                retry_count += 1
                continue
            if step.kind == "final":
                return await _finish_with_rule_response(
                    step.response, request_id=request_id, retry_count=retry_count, ch=ch,
                    resolved_model=resolved_model, result=result, affinity_hit=affinity_hit,
                    ingress_protocol=ingress_protocol, start_monotonic=start_monotonic,
                )
            if step.kind == "next":
                last_rule_response = step.response
                if step.response and step.response.get("code") == "quota_exhausted" and step.response.get("retryAfter"):
                    until = rule_progress[(rule_match.id, ch.key)][2]
                    if earliest_quota is None or until < earliest_quota.until:
                        earliest_quota = error_rules.RulePause(until, rule_match, resolved_model, rule_obs)
                if zhipu_body_started:
                    break
                retry_count += 1
                idx += 1
                continue

        # 请求级 guard 错误：所有 openai 候选语义一致，切也无用，直接短路 4xx
        if result.outcome == "guard_error":
            status = int(result.http_status or 400)
            msg = safe_error_message(ag_signal) if ag_signal is not None else (result.error_detail or "request rejected by guard")
            # err_type 直接从 status 反推（保持与 classify_http_status 一致）
            anth_err_type = protocol_errors.legacy_anthropic_error_type_for_http_status(status)
            request_elapsed_ms = _elapsed_ms(start_monotonic)
            await asyncio.to_thread(
                log_db.finish_error, request_id,
                ((result.error_detail or msg) if ag_signal is not None else msg)[:4000], retry_count,
                final_channel_key=ch.key, final_channel_type=ch.type, final_model=resolved_model,
                connect_ms=None, first_token_ms=None, total_ms=None,
                request_elapsed_ms=request_elapsed_ms,
                http_status=status, affinity_hit=affinity_hit,
                upstream_protocol=getattr(ch, "protocol", "anthropic"),
            )
            return _json_error_for_ingress(
                ingress_protocol,
                status,
                anth_err_type,
                msg,
                code=ag_signal["public_code"] if ag_signal is not None else None,
                headers=errors.NO_RETRY_HEADERS if errors.is_non_retryable_http_status(status) else None,
            )

        # 下游请求内容错误：不要冷却渠道；坏 EC 的降级重试已在规则之前做过，这里返回 400。
        if result.outcome == "request_invalid":
            msg = result.error_detail or "invalid request"
            transient_kind = retryable_transient_error_kind(ch, result)
            if (
                transient_retries_used < transient_retry_limit
                and _transient_retry_allowed(transient_kind, cfg)
            ):
                delay = await _wait_for_overload_retry(transient_retries_used, deadline_ts)
                if delay is not None:
                    transient_retries_used += 1
                    retry_count += 1
                    print(
                        f"[failover] {transient_kind} on {ch.key}/{resolved_model}; "
                        f"retrying same channel ({transient_retries_used}/"
                        f"{transient_retry_limit}) after {delay:.2f}s"
                    )
                    continue
            status = int(result.http_status or 400)
            request_elapsed_ms = _elapsed_ms(start_monotonic)
            await asyncio.to_thread(
                log_db.finish_error, request_id,
                ((result.error_detail or msg) if ag_signal is not None else msg)[:4000], retry_count,
                final_channel_key=ch.key, final_channel_type=ch.type, final_model=resolved_model,
                connect_ms=result.connect_ms, first_token_ms=result.first_byte_ms,
                idle_ms=result.idle_ms, total_ms=result.total_ms,
                final_round_id=result.round_id, request_elapsed_ms=request_elapsed_ms,
                http_status=status, affinity_hit=affinity_hit,
                response_signals=getattr(result, "response_signals", None),
                http_header_model=getattr(result, "http_header_model", None),
                response_body=result.full_response_text,
                usage=result.usage,
                usage_observed=result.usage_observed,
                upstream_protocol=getattr(ch, "protocol", "anthropic"),
                **_request_stage_kwargs(result),
            )
            return _json_error_for_ingress(
                ingress_protocol,
                status,
                protocol_errors.legacy_anthropic_error_type_for_http_status(status),
                safe_error_message(ag_signal) if ag_signal is not None else msg,
                code=(
                    ag_signal["public_code"] if ag_signal is not None else getattr(result, "error_code", None)
                    or (
                        protocol_errors.CONTEXT_LENGTH_EXCEEDED_CODE
                        if _is_context_length_exceeded_error(msg)
                        else None
                    )
                ),
                headers=errors.NO_RETRY_HEADERS if errors.is_non_retryable_http_status(status) else None,
            )

        if zhipu_body_started:
            break  # No transient retry, PAT recovery or alternate candidate.

        # The PAT recovery ran before the rules; a 401 it did not resolve marks the model.
        if getattr(ch, "provider", "") == "zhipu":
            from .oauth.zhipu import runtime as zhipu_runtime
            observed = (result.translator_ctx or {}).get("zhipu_auth") or {}
            if (not zhipu_pat_failed and not observed.get("quota")
                    and result.http_status == 401 and not result.stream_started
                    and observed.get("status") == 401 and observed.get("phase") == "request_setup"):
                await asyncio.to_thread(zhipu_runtime.mark_model_auth_error, ch, observed)

        # OpenAI server_is_overloaded/server_error, Claude overloaded_error/529,
        # and direct xAI 503 are explicit transient signals.  The slot is already
        # released, so backoff does not occupy channel concurrency.  Intermediate
        # retries do not score/cool down; the terminal failure below does so once.
        transient_kind = retryable_transient_error_kind(ch, result)
        if ag_signal is not None and result.http_status == 429:
            delay = ag_signal["retry_after"]
            transient_kind = (
                "antigravityRateLimit" if ag_signal["classification"] == "rate_limit"
                and isinstance(delay, (int, float)) and delay < 3 else None
            )  # No generic overload retries for unknown Google 429s.
        if (
            quota_exhaustion is None
            and transient_retries_used < transient_retry_limit
            and _transient_retry_allowed(transient_kind, cfg)
        ):
            delay = await _wait_for_overload_retry(
                transient_retries_used,
                deadline_ts,
                retry_after_seconds=remaining_retry_delay(result),
            )
            if delay is not None:
                transient_retries_used += 1
                retry_count += 1
                print(
                    f"[failover] transient {transient_kind} on {ch.key}/{resolved_model}; "
                    f"retrying same channel ({transient_retries_used}/"
                    f"{transient_retry_limit}) after {delay:.2f}s"
                )
                continue

        # AG terminal 429s share one exact-model policy with images. This runs
        # after the existing short retry budget and only before stream commit.
        if str(getattr(ch, "provider", "")) == "antigravity" and result.http_status == 429:
            from .antigravity.quota import apply_request_429
            ag_credits_key = (ch.key, resolved_model)
            used_credits = _antigravity_credits_used(retried_with_antigravity_credits, ag_credits_key, result)
            should_retry_credits = apply_request_429(
                channel_state.effect_key(ch), resolved_model,
                ag_raw,
                allow_credit_retry=not (getattr(ch, "custom_backend", "") == "agy-acp-cli"),
                account_key=ch.account_key,
                expected_state_key=getattr(ch, "state_key", None),
                retry_after=result.retry_after_seconds,
                used_credits=used_credits,
                http_status=ag_signal["diagnostic"].get("http_status"),
                base_url=getattr(ch, "base_url", None),
            )
            if should_retry_credits and ag_credits_key not in retried_with_antigravity_credits:
                retried_with_antigravity_credits.add(ag_credits_key)
                print(
                    f"[failover] Antigravity model quota exhausted on {ch.key}/{resolved_model}; "
                    "retrying same channel with GOOGLE_ONE_AI credits"
                )
                retry_count += 1
                continue
            retry_count += 1
            idx += 1
            continue

        # Explicit quota/entitlement/rate errors use bounded existing gates,
        # not the generic failure ladder or an account health penalty.
        if _apply_codex_error_policy(ch, resolved_model, result):
            retry_count += 1
            idx += 1
            continue

        if _apply_claude_oauth_429_policy(
            ch, resolved_model, result, quota_exhaustion=quota_exhaustion,
        ):
            retry_count += 1
            idx += 1
            continue

        # 普通失败处理；HTML 403 只推进候选，不归咎账号或渠道健康。
        if not result.openai_oauth_html_403:
            plan = finalize_policy.error_plan(
                result.outcome,
                failure_policy="runtime",
                http_status=result.http_status,
            )
            finalize_policy.apply_error_health_effects(
                plan,
                scorer=scorer,
                cooldown=cooldown,
                channel_key=channel_state.effect_key(ch),
                model=resolved_model,
                error_detail=result.error_detail,
                connect_ms=_scorer_connect_ms(result),
                cooldown_until=(result.cooldown_until if result.http_status == 429 else None),
            )
        retry_count += 1
        idx += 1

    # 全失败
    err_detail = (last_result.error_detail if last_result else "no candidates") or "unknown"
    err_type = _err_type_from_outcome(
        last_result.outcome if last_result else "no_candidates",
        last_result.http_status if last_result else None,
    )
    # 状态码（设计 doc §10.1）：
    #   - 全候选耗尽 → 503 api_error（默认）
    #   - 最后一次是连接/首字/总超时 → 504 timeout_error
    #   - 最后一次是连接/传输错误 → 502 api_error
    status = failover_final_http_status(last_result)
    classifications = {
        str(item.get("classification") or "") for item in structured_attempts
    }
    if structured_attempts and all(
        bool(item.get("openai_oauth_html_403")) for item in structured_attempts
    ):
        status = 403
        err_type = "api_error"
    elif structured_attempts and {
        item.get("status") for item in structured_attempts
    } == {404}:
        status = 404
        err_type = protocol_errors.legacy_anthropic_error_type_for_http_status(404)
    elif structured_attempts and classifications <= {"authentication_error", "permission_error"}:
        statuses = {item.get("status") for item in structured_attempts}
        status = 401 if statuses == {401} else 403
    elif structured_attempts and classifications == {"balance_exhausted"}:
        status = 402
        if (getattr(ch, "provider", "") == "workbuddy" and quota_exhaustion is not None
                and quota_exhaustion.get("code") in WORKBUDDY_QUOTA_CODES):
            err_type = "api_error"
    elif structured_attempts and classifications == {"rate_limit_error"}:
        status = 429
    if last_result and last_result.outcome == "candidate_guard":
        status = int(last_result.http_status or 400)
        err_type = protocol_errors.legacy_anthropic_error_type_for_http_status(status)
    failure_details = _structured_failure_details(structured_attempts)
    msg = str(failure_details["summary"])
    code = failure_details["root_cause"].get("code")
    if last_rule_response and last_rule_response.get("code") == "quota_exhausted":
        code = "quota_exhausted"
        if earliest_quota and last_rule_response.get("retryAfter"):
            last_rule_response = error_rules.unavailable_response(
                schedule_result.exclusions, body.get("model") or earliest_quota.model,
                discovered_quota=earliest_quota,
            )
    if last_rule_response is not None:
        # The rule that handled the final failure owns the client-facing answer.
        status = int(last_rule_response["status"])
        err_type = protocol_errors.legacy_anthropic_error_type_for_http_status(status)
        msg = last_rule_response["message"]

    request_elapsed_ms = _elapsed_ms(start_monotonic)
    if not skip_request_log:
        await asyncio.to_thread(
            log_db.finish_error, request_id, err_detail[:4000], retry_count,
            final_channel_key=last_ch_key,
            final_channel_type=last_ch_type,
            final_model=last_model,
            connect_ms=(last_result.connect_ms if last_result else None),
            first_token_ms=(last_result.first_byte_ms if last_result else None),
            idle_ms=(last_result.idle_ms if last_result else None),
            total_ms=(last_result.total_ms if last_result else None),
            final_round_id=(last_result.round_id if last_result else None),
            request_elapsed_ms=request_elapsed_ms,
            http_status=status, affinity_hit=affinity_hit,
            response_signals=getattr(last_result, "response_signals", None),
            http_header_model=getattr(last_result, "http_header_model", None),
            response_body=(last_result.full_response_text if last_result else None),
            usage=(last_result.usage if last_result else None),
            usage_observed=(last_result.usage_observed if last_result else None),
            upstream_protocol=last_ch_protocol,
            proxy_name=(last_result.proxy_name if last_result else None),
            proxy_bytes_up=(last_result.proxy_bytes_up if last_result else None),
            proxy_bytes_down=(last_result.proxy_bytes_down if last_result else None),
            **_request_stage_kwargs(last_result),
        )
    terminal_headers: dict[str, str] = {}
    if (last_result is not None and last_result.upstream_should_retry is False) or errors.is_non_retryable_http_status(status) or (
        bool(structured_attempts)
        and failure_details["root_cause"].get("retryable") is False
    ):
        terminal_headers["x-should-retry"] = "false"
    elif status == 429 and rate_limit_retry_afters:
        min_ra = min(rate_limit_retry_afters)
        if min_ra > 0:
            terminal_headers["Retry-After"] = str(min(86400 * 7, max(1, math.ceil(min_ra))))
    if last_rule_response is not None:
        terminal_headers = _rule_response_headers(last_rule_response)
        if last_result is not None and last_result.upstream_should_retry is False:
            terminal_headers["x-should-retry"] = "false"

    return _json_error_for_ingress(
        ingress_protocol,
        status,
        err_type,
        msg,
        code=code,
        details=failure_details,
        headers=terminal_headers or None,
    )


# ─── 并发 slot release 辅助 ──────────────────────────────────────

def _attach_release_to_response(response: Response, release_fn) -> None:
    """把 release_fn 挂到 StreamingResponse 的 body_iterator finally 上。

    - StreamingResponse：wrap body_iterator，async for 结束后（含 CancelledError）
      调 release_fn；这样客户端断开 / 流正常完成 / 异常 都会释放。
    - 非 StreamingResponse（JSONResponse 等）：立即调用 release_fn。
    """
    if not isinstance(response, StreamingResponse):
        try:
            release_fn()
        except Exception:
            pass
        return
    original = response.body_iterator
    abort_unconsumed = getattr(response, "_parrot_abort_unconsumed_stream", None)
    if abort_unconsumed is not None:
        async def _abort_unconsumed():
            try:
                await await_ws_owned(abort_unconsumed())
            finally:
                release_fn()
        response._parrot_abort_unconsumed_stream = _abort_unconsumed

    async def _wrapped():
        try:
            async for chunk in original:
                yield chunk
        finally:
            # Closing an async-generator wrapper while it is suspended at
            # ``yield`` does not automatically aclose the wrapped iterator.
            # Propagate ownership explicitly so its request-log finalizer and
            # upstream response-context cleanup always run.
            try:
                aclose = getattr(original, "aclose", None)
                if callable(aclose):
                    try:
                        await await_ws_owned(aclose())
                    except Exception:
                        pass
            finally:
                try:
                    release_fn()
                except Exception:
                    pass

    response.body_iterator = _wrapped()


# ─── OpenAI OAuth Responses: HTTP ingress → WS upstream ───────────────

_WsProxyBytes = WsProxyBytes


_oauth_ws_close_tasks: set[asyncio.Task] = set()


def _has_oauth_ws_terminal(tracker) -> bool:
    event = getattr(tracker, "last_event", None) or {}
    return event.get("type") in (
        "response.completed", "response.failed", "response.incomplete",
    )


def _close_completed_oauth_ws(upstream_ws, terminal_release=None) -> None:
    """Release a finished HTTP turn without waiting for its one-shot WS close.

    Keep the actual close owner alive until the transport's existing close
    timeout/SS2022 bridge cleanup finishes, including during task cancellation.
    Native WS sessions and interrupted HTTP turns keep their synchronous owners.
    """
    if terminal_release is not None:
        try:
            terminal_release()
        except Exception:
            pass

    async def close() -> None:
        try:
            await await_ws_owned(upstream_ws.close())
        except Exception as exc:
            # Never expose exception arguments: they may contain upstream data.
            print(f"[failover] terminal WS close failed: {type(exc).__name__}")

    task = asyncio.create_task(close(), name="oauth-responses-terminal-close")
    _oauth_ws_close_tasks.add(task)
    task.add_done_callback(_oauth_ws_close_tasks.discard)


def _http_url_to_ws(url: str) -> str:
    return http_url_to_ws(url)


async def _persist_ws_route_round(
    proxy_attempt_id,
    timing: WsAttemptTiming,
    proxy_bytes: _WsProxyBytes,
    *,
    outcome: str,
    error_detail: str | None = None,
    terminal: bool,
):
    """Persist one WS route from its authoritative snapshot."""

    snapshot = (
        timing.finish(outcome, error_detail)
        if terminal
        else timing.snapshot(terminal=False)
    )
    if proxy_attempt_id is not None:
        try:
            await await_ws_owned(asyncio.to_thread(
                log_db.update_proxy_attempt,
                proxy_attempt_id,
                started_at=snapshot.started_at,
                connect_ms=snapshot.connection_ms,
                first_byte_ms=snapshot.first_byte_ms,
                idle_ms=snapshot.idle_ms,
                ws_handshake_ms=snapshot.ws_handshake_ms,
                total_ms=snapshot.total_ms,
                ended_at=snapshot.ended_at if terminal else None,
                outcome=outcome,
                error_detail=(error_detail or "")[:4000] if error_detail else None,
                bytes_up=proxy_bytes.up,
                bytes_down=proxy_bytes.down,
            ))
        except Exception:
            pass
    return snapshot


async def _finalize_ws_attempt_result(
    result: AttemptResult,
    *,
    proxy_attempt_id,
    timing: WsAttemptTiming,
    proxy_bytes: _WsProxyBytes,
) -> AttemptResult:
    if not timing.terminal:
        await _persist_ws_route_round(
            proxy_attempt_id,
            timing,
            proxy_bytes,
            outcome=result.outcome,
            error_detail=result.error_detail,
            terminal=True,
        )
    timing.apply_to(result)
    result.proxy_bytes_up = proxy_bytes.up
    result.proxy_bytes_down = proxy_bytes.down
    return result


def _resolve_ws_route_chain_for_channel(ch: Channel, resolved_model: str) -> list[tuple[str, Any | None]]:
    return resolve_ws_route_chain(ch, resolved_model)


def _legacy_socks5_connector() -> SOCKS5Connector | None:
    return legacy_socks5_connector()


_ManagedWsConnection = ManagedWsConnection


async def _open_socket_via_ss2022(
    url: str,
    connector: SS2022Connector,
    proxy_bytes: _WsProxyBytes,
    *,
    timeout: float,
):
    return await open_socket_via_ss2022(url, connector, proxy_bytes, timeout=timeout)


async def _connect_oauth_responses_ws(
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
    from .transports.ws_runtime import RejectRedirectConnect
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
        fake_resp = type("_WsResp", (), {"headers": headers})()
        _maybe_record_codex_snapshot(ch, fake_resp, translator_ctx)
    except Exception as exc:
        print(f"[failover] codex WS metadata record failed: {type(exc).__name__}")


def _maybe_record_codex_rate_limits_event(ch: Channel | None, event: dict) -> None:
    """Consume Codex WS rate-limit events internally; never forward to HTTP clients."""
    if not isinstance(ch, OpenAIOAuthChannel) or not isinstance(event, dict):
        return
    candidates = []
    for key in ("rate_limits", "rateLimits", "limits", "headers", "data"):
        val = event.get(key)
        if isinstance(val, dict):
            candidates.append(val)
    candidates.append(event)
    try:
        current = openai_provider.parse_rate_limit_event(event)
        if current:
            _maybe_record_codex_snapshot(ch, None, snapshot=current)
            return
        # Backward compatibility for older flat/headers-shaped events.
        for src in candidates:
            flat = {str(k).lower(): v for k, v in src.items()}
            headerish = {
                "x-codex-primary-used-percent": flat.get("x-codex-primary-used-percent") or flat.get("primary_used_pct") or flat.get("primary_used_percent"),
                "x-codex-primary-reset-after-seconds": flat.get("x-codex-primary-reset-after-seconds") or flat.get("primary_reset_sec") or flat.get("primary_reset_after_seconds"),
                "x-codex-primary-window-minutes": flat.get("x-codex-primary-window-minutes") or flat.get("primary_window_min") or flat.get("primary_window_minutes"),
                "x-codex-secondary-used-percent": flat.get("x-codex-secondary-used-percent") or flat.get("secondary_used_pct") or flat.get("secondary_used_percent"),
                "x-codex-secondary-reset-after-seconds": flat.get("x-codex-secondary-reset-after-seconds") or flat.get("secondary_reset_sec") or flat.get("secondary_reset_after_seconds"),
                "x-codex-secondary-window-minutes": flat.get("x-codex-secondary-window-minutes") or flat.get("secondary_window_min") or flat.get("secondary_window_minutes"),
                "x-codex-primary-over-secondary-limit-percent": flat.get("x-codex-primary-over-secondary-limit-percent") or flat.get("primary_over_secondary_pct") or flat.get("primary_over_secondary_limit_percent"),
            }
            snap = openai_provider.parse_rate_limit_headers(headerish)
            if snap:
                _maybe_record_codex_snapshot(ch, None, snapshot=snap)
                return
    except Exception as exc:
        print(f"[failover] codex WS rate_limits event record failed: {type(exc).__name__}")


def _capture_codex_response_event(
    ch: Channel | None, translator_ctx: dict | None, frame: str | bytes,
) -> bool:
    captured = capture_turn_state_event(translator_ctx, frame)
    if isinstance(ch, OpenAIOAuthChannel):
        with oauth_manager.account_generation_guard(getattr(ch, "state_key", None)) as current:
            if current:
                oauth_manager.observe_openai_response_event(
                    ch.account_key, frame, translator_ctx,
                )
    return captured


def _frame_size(data: str | bytes) -> int:
    return ws_frame_size(data)


def _ws_event_type(data: str | bytes) -> str:
    return ws_event_type(data)


def _ws_error_detail(data: str | bytes) -> tuple[Optional[int], str]:
    return responses_ws_error_detail(data)


def _is_ws_visible_event_type(event_type: str) -> bool:
    return is_responses_ws_visible_event_type(event_type)


class _WsResponsesTracker:
    def __init__(self, channel: OpenAIOAuthChannel | None = None) -> None:
        self.channel = channel
        self.quota_trial = quota_recovery.current_trial()
        self.usage = {"input_tokens": 0, "output_tokens": 0, "cache_creation": 0, "cache_read": 0}
        self.usage_observed = False
        self.actual_service_tier: Optional[str] = None
        self.actual_cost_ticks: Optional[int] = None
        self._billing_event_type: Optional[str] = None
        self.response_completed = False
        self.response_failed = False
        self.request_failed = False
        self.last_event: dict[str, Any] | None = None
        self.response_signals = model_reroute.ResponseModelSignals()
        self.stream_error_message: Optional[str] = None
        self.stream_error_code: Optional[str] = None
        self._frames: list[str] = []
        self._output_builder = upstream.ResponsesSSEAssistantBuilder()
        self._response_obj: Optional[dict] = None

    def feed_text(self, text: str) -> None:
        if not text or upstream.output_repetition_error_event(self) is not None:
            return
        try:
            evt = json.loads(text)
        except Exception:
            self._frames.append(text)
            return
        if not isinstance(evt, dict):
            self._frames.append(text)
            return
        self.last_event = evt
        self.response_signals = model_reroute.merge_response_signals(
            self.response_signals, model_reroute.extract_response_signals(evt),
        )
        if isinstance(self.channel, OpenAIOAuthChannel):
            oauth_manager.observe_openai_response_event(
                self.channel.account_key, evt,
            )
        typ = str(evt.get("type") or "")
        if typ == "codex.rate_limits":
            with quota_recovery.bound(self.quota_trial):
                _maybe_record_codex_rate_limits_event(self.channel, evt)
            return
        self._frames.append(text)
        response_obj = evt.get("response") if isinstance(evt.get("response"), dict) else None
        usage_present = any(
            "usage" in container for container in openai_envelope_containers(evt)
        )
        normalized = model_pricing.normalize_response_billing(evt)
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
            _status, self.stream_error_message = _ws_error_detail(text)
            self.stream_error_code = protocol_errors.extract_error_info(evt)[0]
            request_failure = protocol_errors.responses_request_failure_info(evt)
            if request_failure is not None:
                self.request_failed = True
                self.stream_error_code, self.stream_error_message = request_failure
            return
        if typ == "response.failed":
            self.response_failed = True
            _status, self.stream_error_message = _ws_error_detail(text)
            self.stream_error_code = protocol_errors.extract_error_info(evt)[0]
            request_failure = protocol_errors.responses_request_failure_info(evt)
            if request_failure is not None:
                self.request_failed = True
                self.stream_error_code, self.stream_error_message = request_failure
        elif typ == "response.incomplete":
            # Transport completed; the response snapshot below retains status
            # incomplete. This is not grounds for context compaction/failover.
            self.response_completed = True
        elif typ == "response.completed":
            self.response_completed = True

        if typ in ("response.completed", "response.failed", "response.incomplete"):
            resp = response_obj
            if isinstance(resp, dict):
                self._response_obj = resp

    def get_output_items(self) -> list[dict]:
        # WS and SSE share item/call identity merging; compact terminal arrays
        # must never be interpreted as the stream's sparse output_index map.
        return self._output_builder.get_output_items()

    def to_full_json(self, *, fallback_model: str) -> dict:
        base = dict(self._response_obj or {})
        base["output"] = self.get_output_items()
        base.setdefault("object", "response")
        base.setdefault("status", "completed" if self.response_completed else "incomplete")
        base.setdefault("model", fallback_model)
        if self.usage_observed:
            cache_read = int(self.usage.get("cache_read") or 0)
            cache_write = int(self.usage.get("cache_creation") or 0)
            input_details = {"cached_tokens": cache_read}
            if cache_write:
                input_details["cache_write_tokens"] = cache_write
            base.setdefault("usage", {
                "input_tokens": int(self.usage.get("input_tokens") or 0) + cache_write + cache_read,
                "output_tokens": int(self.usage.get("output_tokens") or 0),
                "input_tokens_details": input_details,
            })
        return base

    def get_full_response(self) -> str:
        return model_pricing.preserve_billing_evidence_tail(
            "\n".join(self._frames),
            usage=self.usage,
            usage_observed=self.usage_observed,
            service_tier=self.actual_service_tier,
            actual_cost_ticks=self.actual_cost_ticks,
            event_type=self._billing_event_type,
        )


def _hydrate_oauth_ws_attempt_result(
    result: AttemptResult,
    tracker: _WsResponsesTracker,
    *,
    identity_state: ProtocolIdentityMap | None = None,
    proxy_name: str | None = None,
    proxy_bytes: _WsProxyBytes | None = None,
    translator_ctx: dict | None = None,
) -> AttemptResult:
    """Copy observed WS facts before immutable attempt settlement."""

    result.usage = dict(tracker.usage)
    result.usage_observed = tracker.usage_observed
    result.response_signals = tracker.response_signals
    response_text = tracker.get_full_response()
    if identity_state is not None:
        response_text = identity_log_text(response_text, identity_state)
    result.full_response_text = response_text or None
    result.proxy_name = proxy_name
    if proxy_bytes is not None:
        result.proxy_bytes_up = proxy_bytes.up
        result.proxy_bytes_down = proxy_bytes.down
    result.translator_ctx = translator_ctx
    return result


def _safe_int(v: Any, default: int = 0) -> int:
    try:
        return int(v)
    except Exception:
        return default


def _ws_http_status_from_outcome(result: AttemptResult) -> int:
    return upstream_ws_http_status_from_attempt(result)


def _invalid_ws_status_detail(exc: InvalidStatus) -> tuple[Optional[int], str]:
    resp = getattr(exc, "response", None)
    status = int(getattr(resp, "status_code", 0) or 0) or None
    body = b""
    try:
        body = getattr(resp, "body", b"") or b""
    except Exception:
        body = b""
    text = body.decode("utf-8", errors="replace") if isinstance(body, (bytes, bytearray)) else str(body or "")
    return status, (f"HTTP {status}: {text}" if status else str(exc))[:2000]


_large_body_noticed: dict[tuple[str, str], float] = {}
_LARGE_BODY_NOTICE_GAP_S = 600.0


def _note_large_request_body(
    ch: Channel, resolved_model: str, wire_body, *,
    connect_timeout: float, api_key_name: Optional[str], request_id: str,
) -> None:
    """Surface a body that needs a stretched upload budget (see RoundTimeouts.upload)."""

    size = request_body_bytes(wire_body)
    min_kbps = upload_min_kbps()
    budget = upload_budget_seconds(size, connection=connect_timeout, min_kbps=min_kbps)
    if budget <= connect_timeout:
        return
    # A long conversation resends the same growing body every turn: log and notify
    # once per key and model per window (the notification store dedupes again).
    key = (str(api_key_name or ""), str(resolved_model))
    now = time.monotonic()
    if now - _large_body_noticed.get(key, -_LARGE_BODY_NOTICE_GAP_S) < _LARGE_BODY_NOTICE_GAP_S:
        return
    _large_body_noticed[key] = now
    size_mb = round(size / 1048576, 1)
    print(f"[upload] {api_key_name or '-'} → {ch.key}/{resolved_model}: request body {size_mb} MB, "
          f"upload allowed {budget:.0f}s at ≥{min_kbps:g} KB/s")
    notifications.large_request_body(
        model=resolved_model, api_key_name=api_key_name, request_id=request_id,
        size_mb=size_mb, upload_seconds=int(round(budget)),
    )


def _apply_candidate_prompt_rules(
    ch: Channel,
    resolved_model: str,
    body: dict,
    *,
    ingress_protocol: str,
    api_key_name: Optional[str] = None,
) -> dict:
    from . import prompt_rules
    ch_key = str(getattr(ch, "key", "") or "")
    provider = str(getattr(ch, "provider", "") or getattr(ch, "provider_id", "") or "")
    if getattr(ch, "custom_backend", "") == "agy-acp-cli":
        provider = "antigravity-cli"
    if not provider and ch_key.startswith("oauth:"):
        parts = ch_key.split(":")
        if len(parts) >= 2:
            provider = parts[1]
    try:
        rewritten, report = prompt_rules.apply_to_request(
            body,
            ingress_protocol=ingress_protocol,
            requested_model=str(body.get("model") or ""),
            resolved_model=resolved_model,
            channel_key=ch_key,
            channel_name=str(getattr(ch, "display_name", "") or ""),
            provider=provider,
            api_key_name=str(api_key_name or body.get("_api_key_name") or ""),
        )
    except Exception as exc:
        print(f"[prompt_rules] unexpected error for {ch_key}/{resolved_model}, bypassing rules: {exc}")
        return body
    if report.changed:
        ids = ",".join(f"{h.rule_id}({h.replacements})" for h in report.hits)
        print(f"[prompt_rules] {ch_key}/{resolved_model}: {report.total_replacements} rewrite(s) [{ids}]")
    return rewritten


async def _build_oauth_responses_ws_upstream_request(
    ch: OpenAIOAuthChannel,
    body: dict,
    resolved_model: str,
    *,
    api_key_name: Optional[str] = None,
) -> tuple[
    str, dict[str, str], str, Optional[dict], ProtocolIdentityMap,
    UpstreamDispatchMetadata | None,
]:
    # 复用 OAuth channel 的鉴权 / session 隔离 / header 构造；只把 URL 改成 WS，
    # body 用 response.create frame 单独生成，避免把 HTTP JSON body 直接发成 WS frame。
    body = _apply_candidate_prompt_rules(
        ch, resolved_model, body, ingress_protocol="responses", api_key_name=api_key_name,
    )
    body = _candidate_budget_body(ch, resolved_model, body)
    req = await ch.build_upstream_request(
        body, resolved_model, ingress_protocol="responses",
        defer_device_fingerprint=True,
        responses_transport="websocket",
    )
    ws_url, headers, frame, identity_state = prepare_oauth_responses_ws_request_parts(
        req,
        body,
        resolved_model,
        channel=ch,
    )
    _validate_wire_payload_budget(
        ch, resolved_model, body, frame, req.dispatch_metadata,
    )
    oauth_manager.observe_request_credentials(ch, req, headers=headers)
    return (
        ws_url, headers, frame, req.translator_ctx, identity_state,
        req.dispatch_metadata,
    )


async def _try_openai_oauth_responses_ws_channel(
    ch: Channel, resolved_model: str, body: dict,
    is_stream: bool, deadline_ts: float, start_time: float,
    fp_query: Optional[str], messages: list,
    api_key_name: Optional[str], client_ip: str,
    request_id: str, retry_count_so_far: int, affinity_hit: int,
    *, client_key: Optional[str] = None,
    retry_attempt_id: int | None = None,
    start_monotonic: float | None = None,
    attempt_start_monotonic: float | None = None,
    terminal_release=None,
) -> AttemptResult:
    if start_monotonic is None:
        start_monotonic = time.monotonic()
    if attempt_start_monotonic is None:
        attempt_start_monotonic = time.monotonic()
    if not isinstance(ch, OpenAIOAuthChannel):
        return AttemptResult(outcome="guard_error", error_detail="Responses WS upstream requires OpenAI OAuth channel", http_status=400)

    cfg = config.get()
    timeouts = cfg.get("timeouts") or {}
    connect_timeout = int(timeouts.get("connect", 10))
    first_byte_timeout = int(timeouts.get("firstByte", 30))
    idle_timeout = int(timeouts.get("idle", 120))

    try:
        (
            ws_url, ws_headers, first_frame, translator_ctx, identity_state,
            dispatch_metadata,
        ) = await turn_queue.prepare(
            _build_oauth_responses_ws_upstream_request(ch, body, resolved_model, api_key_name=api_key_name),
            retry_attempt_id, start_monotonic, float(timeouts.get("total", 600)),
        )
    except turn_queue.AdmissionStopped:
        raise
    except asyncio.CancelledError:
        await await_ws_owned(_finish_cancelled_failover_attempt(
            request_id=request_id,
            retry_count=retry_count_so_far,
            ch=ch,
            resolved_model=resolved_model,
            attempt_id=retry_attempt_id,
            attempt_started_monotonic=attempt_start_monotonic,
            start_monotonic=start_monotonic,
            affinity_hit=affinity_hit,
            proxy_name=None,
            upstream_transport="ws",
        ))
        raise
    except Exception as exc:
        if hasattr(exc, "status") and hasattr(exc, "err_type") and hasattr(exc, "message"):
            outcome = "candidate_guard" if getattr(exc, "scope", "request") == "candidate" else "guard_error"
            return AttemptResult(
                outcome=outcome,
                error_detail=str(getattr(exc, "message", exc))[:2000],
                error_code=getattr(exc, "code", None),
                http_status=int(getattr(exc, "status", 400)),
            )
        return AttemptResult(outcome="transform_error", error_detail=f"transform error: {exc}")

    _check_queued_key(api_key_name)
    round_timeouts = RoundTimeouts.from_config(timeouts)
    last_error: Optional[AttemptResult] = None
    proxy_attempt_order = 0
    for route_name, connector in _resolve_ws_route_chain_for_channel(ch, resolved_model):
        last_error = None
        proxy_name = None if connector is None else route_name
        route_log_name = route_name if connector is not None else "direct"
        route_type = str(getattr(connector, "type", "direct") or "direct")
        proxy_bytes = _WsProxyBytes()
        route_selected_at = time.time()
        round_id = str(uuid.uuid4())
        proxy_attempt_order += 1
        proxy_attempt_id = None
        upstream_ws = None
        timing = WsAttemptTiming(
            route_type=route_type, round_id=round_id,
            request_id=request_id, proxy_name=route_log_name,
        )
        route_state = {"dispatched": False}
        tracker = _WsResponsesTracker(ch)
        tracker.preserve_incomplete = (translator_ctx or {}).get("response_translator") == "anthropic_to_responses"
        try:
            async def _record_route_attempt() -> None:
                nonlocal proxy_attempt_id
                proxy_attempt_id = await asyncio.to_thread(
                    log_db.record_proxy_attempt,
                    request_id,
                    retry_attempt_id,
                    proxy_attempt_order,
                    route_log_name,
                    time.time(),
                    round_id=round_id,
                    transport="ws",
                    request_mode="ws",
                )

            try:
                await await_ws_owned(_record_route_attempt())
            except Exception:
                proxy_attempt_id = None
            if connector is not None:
                connector.stats.total_attempts += 1
                connector.stats.last_attempt_ts = route_selected_at
            upstream_ws = await _connect_oauth_responses_ws(
                ws_url,
                headers=ws_headers,
                connector=connector,
                proxy_bytes=proxy_bytes,
                open_timeout=round_timeouts.connection + 0.5,
                timing=timing,
                round_timeouts=round_timeouts,
                **({"reject_redirects": True}
                   if quota_recovery.current_trial() or (translator_ctx or {}).get("codex_workspace_routed") else {}),
            )
            if not timing.connection_complete:
                timing.mark_handshake_complete()
            open_snapshot = await _persist_ws_route_round(
                proxy_attempt_id,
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
            ws_response = getattr(upstream_ws, "response", None)
            _maybe_record_codex_ws_snapshot(ch, ws_response, translator_ctx)
            from .openai.codex_identity import capture_turn_state, project_snapshot
            if capture_turn_state(
                translator_ctx,
                getattr(ws_response, "headers", None),
            ):
                identity_context = (translator_ctx or {}).get("codex_identity_context")
                if identity_context is not None:
                    refreshed_snapshot = identity_context.snapshot()
                    frame_obj = json.loads(first_frame)
                    _, projected_frame = project_snapshot(
                        refreshed_snapshot,
                        {},
                        frame_obj,
                        direct_installation_header=False,
                        create_client_metadata=True,
                    )
                    assert projected_frame is not None
                    first_frame = json.dumps(
                        order_codex_ws_frame(projected_frame),
                        ensure_ascii=False, separators=(",", ":"),
                    )
            result = await _consume_oauth_responses_ws(
                upstream_ws,
                tracker=tracker,
                first_frame=first_frame,
                dispatch_metadata=dispatch_metadata,
                ch=ch,
                resolved_model=resolved_model,
                is_stream=is_stream,
                deadline_ts=deadline_ts,
                start_time=start_time,
                start_monotonic=start_monotonic,
                connect_ms=connect_ms,
                first_byte_timeout=first_byte_timeout,
                idle_timeout=idle_timeout,
                request_id=request_id,
                messages=messages,
                api_key_name=api_key_name,
                client_ip=client_ip,
                fp_query=fp_query,
                retry_count_so_far=retry_count_so_far,
                affinity_hit=affinity_hit,
                translator_ctx=translator_ctx,
                body=body,
                identity_state=identity_state,
                client_key=client_key,
                proxy_name=proxy_name,
                proxy_bytes=proxy_bytes,
                timing=timing,
                round_timeouts=round_timeouts,
                proxy_attempt_id=proxy_attempt_id,
                retry_attempt_id=retry_attempt_id,
                attempt_start_monotonic=attempt_start_monotonic,
                on_dispatch=lambda: route_state.__setitem__("dispatched", True),
                terminal_release=terminal_release,
                wire_url=ws_url,
            )
            result = _attach_retry_after_from_response(
                result, getattr(upstream_ws, "response", None), ch,
            )
            if result.stream_started and isinstance(result.response, StreamingResponse):
                # The post-commit generator owns WS + round terminalization.
                upstream_ws = None
                timing.apply_to(result, terminal=False)
                return result
            result = await _finalize_ws_attempt_result(
                result,
                proxy_attempt_id=proxy_attempt_id,
                timing=timing,
                proxy_bytes=proxy_bytes,
            )
            if _has_oauth_ws_terminal(tracker):
                if not result.success:
                    quota_recovery.failed(quota_recovery.current_trial(ch, resolved_model), ch, resolved_model, result)
                _close_completed_oauth_ws(upstream_ws, terminal_release)
                upstream_ws = None
            return result
        except asyncio.CancelledError:
            if upstream_ws is not None:
                try:
                    await await_ws_owned(upstream_ws.close())
                except BaseException:
                    pass
                upstream_ws = None

            # One owned task: a repeated cancellation must not skip the
            # request/retry records after the route round is finalized.
            async def finish_cancelled_attempt() -> None:
                cancelled = AttemptResult(
                    outcome="cancelled",
                    error_detail="cancelled",
                    proxy_name=proxy_name,
                )
                _hydrate_oauth_ws_attempt_result(
                    cancelled,
                    tracker,
                    identity_state=identity_state,
                    proxy_name=proxy_name,
                    proxy_bytes=proxy_bytes,
                    translator_ctx=translator_ctx,
                )
                cancelled = await _finalize_ws_attempt_result(
                    cancelled,
                    proxy_attempt_id=proxy_attempt_id,
                    timing=timing,
                    proxy_bytes=proxy_bytes,
                )
                if retry_attempt_id is not None:
                    await asyncio.to_thread(
                        log_db.update_retry_attempt,
                        retry_attempt_id,
                        final_round_id=cancelled.round_id,
                        connect_ms=cancelled.connect_ms,
                        first_byte_ms=cancelled.first_byte_ms,
                        idle_ms=cancelled.idle_ms,
                        total_ms=cancelled.total_ms,
                        attempt_elapsed_ms=_elapsed_ms(attempt_start_monotonic),
                        ended_at=time.time(),
                        outcome="cancelled",
                        error_detail="cancelled",
                        proxy_name=proxy_name,
                        bytes_up=proxy_bytes.up,
                        bytes_down=proxy_bytes.down,
                        response_body=cancelled.full_response_text,
                        usage=cancelled.usage,
                        usage_observed=cancelled.usage_observed,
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
                    connect_ms=cancelled.connect_ms,
                    first_token_ms=cancelled.first_byte_ms,
                    idle_ms=cancelled.idle_ms,
                    total_ms=cancelled.total_ms,
                    final_round_id=cancelled.round_id,
                    request_elapsed_ms=_elapsed_ms(start_monotonic),
                    http_status=499,
                    response_signals=getattr(cancelled, "response_signals", None),
                    response_body=cancelled.full_response_text,
                    usage=cancelled.usage,
                    usage_observed=cancelled.usage_observed,
                    affinity_hit=affinity_hit,
                    upstream_protocol="openai-responses",
                    upstream_transport="ws",
                    proxy_name=proxy_name,
                    proxy_bytes_up=proxy_bytes.up,
                    proxy_bytes_down=proxy_bytes.down,
                    status="cancelled",
                )

            await await_ws_owned(finish_cancelled_attempt())
            raise
        except BusinessTimeoutError as exc:
            last_error = AttemptResult(
                outcome=exc.outcome,
                error_detail=exc.outcome,
                proxy_name=proxy_name,
            )
        except asyncio.TimeoutError as exc:
            last_error = AttemptResult(
                outcome="transport_timeout",
                error_detail=f"websocket transport timeout: {exception_text(exc)}"[:2000],
                proxy_name=proxy_name,
            )
        except InvalidStatus as exc:
            invalid_response = getattr(exc, "response", None)
            status, detail = _invalid_ws_status_detail(exc)
            last_error = AttemptResult(
                outcome="http_auth_error" if status in (401, 403) else "http_error",
                error_detail=detail,
                http_status=status,
                openai_oauth_html_403=(
                    status == 403
                    and is_html_error_document(getattr(invalid_response, "body", None))
                ),
                proxy_name=proxy_name,
            )
            last_error = _attach_retry_after_from_response(last_error, invalid_response, ch)
        except Exception as exc:
            connected = timing.connection_complete
            last_error = AttemptResult(
                outcome="transport_error" if connected else "connect_error",
                error_detail=f"{'websocket relay' if connected else 'connect'} error: {exception_text(exc)}"[:2000],
                proxy_name=proxy_name,
            )
        finally:
            if last_error is not None:
                last_error.translator_ctx = {**(translator_ctx or {}), **(last_error.translator_ctx or {})}
            if last_error is not None and not timing.terminal:
                await _finalize_ws_attempt_result(
                    last_error,
                    proxy_attempt_id=proxy_attempt_id,
                    timing=timing,
                    proxy_bytes=proxy_bytes,
                )
            if upstream_ws is not None:
                try:
                    await upstream_ws.close()
                except Exception:
                    pass
        if connector is not None and last_error is not None:
            connector.stats.total_failures += 1
            connector.stats.last_error = (last_error.error_detail or last_error.outcome)[:200]
        # A typed HTML403 is an account-protection signal: advance the outer
        # candidate exactly once rather than trying another proxy route.
        if last_error is not None and last_error.openai_oauth_html_403:
            return last_error
        # Do not replay one logical retry row over another proxy route after a
        # create frame may have reached the upstream.
        if last_error is not None and route_state["dispatched"]:
            return last_error
        continue

    return last_error or AttemptResult(outcome="proxy_connect_error", error_detail="proxy route has no usable target")


async def _consume_oauth_responses_ws(
    upstream_ws,
    *,
    tracker: _WsResponsesTracker,
    first_frame: str,
    dispatch_metadata: UpstreamDispatchMetadata | None,
    ch: OpenAIOAuthChannel,
    resolved_model: str,
    is_stream: bool,
    deadline_ts: float,
    start_time: float,
    start_monotonic: float,
    connect_ms: int,
    first_byte_timeout: int,
    idle_timeout: int,
    request_id: str,
    messages: list,
    api_key_name: Optional[str],
    client_ip: str,
    fp_query: Optional[str],
    retry_count_so_far: int,
    affinity_hit: int,
    translator_ctx: Optional[dict],
    body: Optional[dict],
    identity_state: ProtocolIdentityMap,
    client_key: Optional[str],
    proxy_name: Optional[str],
    proxy_bytes: _WsProxyBytes,
    timing: WsAttemptTiming,
    round_timeouts: RoundTimeouts,
    proxy_attempt_id,
    retry_attempt_id,
    attempt_start_monotonic: float,
    on_dispatch,
    terminal_release=None,
    wire_url: str = "",
) -> AttemptResult:
    try:
        await asyncio.to_thread(
            log_db.record_upstream_dispatch,
            request_id,
            retry_attempt_id,
            first_frame,
            dispatch_metadata=dispatch_metadata,
        )
        try:
            quota_recovery.guard_dispatch(quota_recovery.current_trial(ch, resolved_model), translator_ctx, wire_url=wire_url)
        except GuardError as exc:
            return AttemptResult(outcome="candidate_guard", http_status=exc.status,
                                 error_detail=exc.message, error_code=exc.code)
        on_dispatch()
        proxy_bytes.count(up=_frame_size(first_frame))
        await wait_ws_round_io(
            upstream_ws.send(codex_ws_message(first_frame)),
            timing=timing,
            round_timeouts=round_timeouts,
        )
    except BusinessTimeoutError as exc:
        return AttemptResult(
            outcome=exc.outcome,
            error_detail=exc.outcome,
            connect_ms=connect_ms,
            proxy_name=proxy_name,
            proxy_bytes_up=proxy_bytes.up,
            proxy_bytes_down=proxy_bytes.down,
            translator_ctx=translator_ctx,
        )
    except asyncio.TimeoutError as exc:
        return AttemptResult(
            outcome="transport_timeout",
            error_detail=f"send first websocket frame transport timeout: {exception_text(exc)}",
            connect_ms=connect_ms,
            proxy_name=proxy_name,
            proxy_bytes_up=proxy_bytes.up,
            proxy_bytes_down=proxy_bytes.down,
            translator_ctx=translator_ctx,
        )
    except Exception as exc:
        return AttemptResult(
            outcome="transport_error",
            error_detail=f"send first websocket frame: {exc}",
            connect_ms=connect_ms,
            proxy_name=proxy_name,
            proxy_bytes_up=proxy_bytes.up,
            proxy_bytes_down=proxy_bytes.down,
            translator_ctx=translator_ctx,
        )

    if is_stream:
        return await _consume_oauth_responses_ws_stream(
            upstream_ws,
            tracker=tracker,
            ch=ch,
            resolved_model=resolved_model,
            deadline_ts=deadline_ts,
            start_time=start_time,
            start_monotonic=start_monotonic,
            connect_ms=connect_ms,
            first_byte_timeout=first_byte_timeout,
            idle_timeout=idle_timeout,
            request_id=request_id,
            messages=messages,
            api_key_name=api_key_name,
            client_ip=client_ip,
            fp_query=fp_query,
            retry_count_so_far=retry_count_so_far,
            affinity_hit=affinity_hit,
            translator_ctx=translator_ctx,
            body=body,
            identity_state=identity_state,
            client_key=client_key,
            proxy_name=proxy_name,
            proxy_bytes=proxy_bytes,
            timing=timing,
            round_timeouts=round_timeouts,
            proxy_attempt_id=proxy_attempt_id,
            retry_attempt_id=retry_attempt_id,
            attempt_start_monotonic=attempt_start_monotonic,
            terminal_release=terminal_release,
        )
    return await _consume_oauth_responses_ws_non_stream(
        upstream_ws,
        tracker=tracker,
        ch=ch,
        resolved_model=resolved_model,
        deadline_ts=deadline_ts,
        start_time=start_time,
        start_monotonic=start_monotonic,
        connect_ms=connect_ms,
        first_byte_timeout=first_byte_timeout,
        idle_timeout=idle_timeout,
        request_id=request_id,
        messages=messages,
        api_key_name=api_key_name,
        client_ip=client_ip,
        fp_query=fp_query,
        retry_count_so_far=retry_count_so_far,
        affinity_hit=affinity_hit,
        translator_ctx=translator_ctx,
        body=body,
        identity_state=identity_state,
        client_key=client_key,
        proxy_name=proxy_name,
        proxy_bytes=proxy_bytes,
        timing=timing,
        round_timeouts=round_timeouts,
        proxy_attempt_id=proxy_attempt_id,
        retry_attempt_id=retry_attempt_id,
        attempt_start_monotonic=attempt_start_monotonic,
    )


async def _recv_oauth_ws_until_visible(
    upstream_ws,
    tracker: _WsResponsesTracker,
    *,
    ch: Channel,
    deadline_ts: float,
    first_wait: float,
    idle_timeout: int,
    proxy_bytes: _WsProxyBytes,
    start_time: float,
    start_monotonic: float,
    translator_ctx: Optional[dict],
    timing: WsAttemptTiming,
    round_timeouts: RoundTimeouts,
) -> tuple[list[str | bytes], Optional[AttemptResult], Optional[int]]:
    step = await read_until_first_responses_ws_visible_event(
        upstream_ws,
        tracker,
        channel_key=ch.key,
        deadline_ts=deadline_ts,
        first_wait=first_wait,
        idle_timeout=idle_timeout,
        proxy_bytes=proxy_bytes,
        start_time=start_time,
        start_monotonic=start_monotonic,
        parse_wrapped_errors=False,
        timeout_detail_mode="packet_or_visible",
        timeout_label_seconds=first_wait,
        use_tracker_error_detail=False,
        on_text_frame=lambda frame: _capture_codex_response_event(ch, translator_ctx, frame),
        timing=timing,
        round_timeouts=round_timeouts,
    )
    if step.outcome is None or step.ok:
        return step.pending, None, step.first_packet_ms
    return step.pending, AttemptResult(
        outcome=step.outcome,
        error_detail=step.error_detail,
        error_code=step.error_code,
        error_advice=step.error_advice,
        http_status=step.http_status,
        # response.created commits upstream dispatch even though it isn't
        # downstream-visible output. Treat a later error as committed so the
        # outer scheduler cannot replay the logical request on another account.
        stream_started=(step.stream_started or step.dispatch_committed),
    ), step.first_packet_ms


def _identity_expose_frame(data: str | bytes, state: ProtocolIdentityMap) -> str | bytes:
    return identity_expose_frame(data, state)


def _identity_log_text(text: str, state: ProtocolIdentityMap) -> str:
    return identity_log_text(text, state)


def _ws_json_to_responses_sse(data: str | bytes) -> bytes | None:
    if isinstance(data, bytes):
        return data
    typ = _ws_event_type(data)
    if typ == "codex.rate_limits":
        return None
    prefix = f"event: {typ}\n" if typ else ""
    return prefix.encode("utf-8") + b"data: " + data.encode("utf-8") + b"\n\n"


async def _consume_oauth_responses_ws_non_stream(
    upstream_ws,
    *,
    tracker: _WsResponsesTracker,
    ch: OpenAIOAuthChannel,
    resolved_model: str,
    deadline_ts: float,
    start_time: float,
    start_monotonic: float,
    connect_ms: int,
    first_byte_timeout: int,
    idle_timeout: int,
    request_id: str,
    messages: list,
    api_key_name: Optional[str],
    client_ip: str,
    fp_query: Optional[str],
    retry_count_so_far: int,
    affinity_hit: int,
    translator_ctx: Optional[dict],
    body: Optional[dict],
    identity_state: ProtocolIdentityMap,
    client_key: Optional[str],
    proxy_name: Optional[str],
    proxy_bytes: _WsProxyBytes,
    timing: WsAttemptTiming,
    round_timeouts: RoundTimeouts,
    proxy_attempt_id,
    retry_attempt_id,
    attempt_start_monotonic: float,
) -> AttemptResult:
    first_wait = round_timeouts.first_byte
    first_chunks, pre_error, first_packet_ms = await _recv_oauth_ws_until_visible(
        upstream_ws, tracker, ch=ch, deadline_ts=deadline_ts,
        first_wait=first_wait, idle_timeout=idle_timeout, proxy_bytes=proxy_bytes,
        start_time=start_time, start_monotonic=start_monotonic,
        translator_ctx=translator_ctx,
        timing=timing, round_timeouts=round_timeouts,
    )
    first_byte_ms = timing.snapshot().first_byte_ms

    def hydrate(result: AttemptResult) -> AttemptResult:
        result.connect_ms = connect_ms
        result.first_byte_ms = first_byte_ms
        return _hydrate_oauth_ws_attempt_result(
            result,
            tracker,
            identity_state=identity_state,
            proxy_name=proxy_name,
            proxy_bytes=proxy_bytes,
            translator_ctx=translator_ctx,
        )

    async def finalize_terminal_error(result: AttemptResult) -> AttemptResult:
        # No downstream bytes have been emitted for this HTTP non-stream call.
        # ``stream_started`` from the shared pre-visible helper means the
        # upstream terminal frame was protocol-visible, not that an HTTP body
        # was committed. Return a normal failed attempt so outer failover owns
        # channel selection, root finalization, and the month-bound handle.
        result.stream_started = False
        return hydrate(result)

    if pre_error is not None and not pre_error.stream_started:
        return hydrate(pre_error)

    # ``response.failed`` may set the helper's stream flag, but this non-stream
    # caller has not committed anything downstream and can still fail over.
    if pre_error is not None:
        return await finalize_terminal_error(pre_error)

    while not tracker.response_completed and not tracker.response_failed:
        step = await read_next_responses_ws_step(
            upstream_ws,
            tracker,
            channel_key=ch.key,
            deadline_ts=deadline_ts,
            idle_timeout=idle_timeout,
            proxy_bytes=proxy_bytes,
            closed_error_detail="upstream websocket closed",
            check_blacklist=False,
            on_text_frame=lambda frame: _capture_codex_response_event(ch, translator_ctx, frame),
            timing=timing,
            round_timeouts=round_timeouts,
        )
        if step.outcome in (
            "connection_timeout", "first_byte_timeout", "idle_timeout",
            "total_timeout", "transport_timeout",
        ):
            return await finalize_terminal_error(AttemptResult(
                outcome=step.outcome,
                error_detail=step.error_detail,
                http_status=504,
            ))
        if step.outcome in ("upstream_closed", "connection_lifecycle"):
            return await finalize_terminal_error(AttemptResult(
                outcome=step.outcome,
                error_detail=step.error_detail or "upstream websocket closed",
                http_status=(502 if step.outcome == "upstream_closed" else None),
            ))
        if step.outcome in ("stream_upstream_error", "request_rejected"):
            return await finalize_terminal_error(AttemptResult(
                outcome=step.outcome,
                error_detail=step.error_detail or "upstream stream error",
                http_status=400 if step.outcome == "request_rejected" else 503,
            ))
        if step.outcome == "request_invalid":
            return await finalize_terminal_error(AttemptResult(
                outcome="request_invalid",
                error_detail=(
                    step.error_detail
                    or protocol_errors.responses_max_output_context_error_message()
                ),
                http_status=400,
            ))
        if step.outcome == "success":
            break
        if step.skip_downstream:
            continue

    obj = tracker.to_full_json(fallback_model=resolved_model)
    if identity_state.enabled:
        try:
            exposed = identity_expose_frame(
                json.dumps(obj, ensure_ascii=False, separators=(",", ":")),
                identity_state,
            )
            obj = json.loads(exposed if isinstance(exposed, str) else exposed.decode("utf-8", errors="replace"))
        except Exception:
            pass
    usage = upstream.extract_usage_responses_json(obj)
    out_obj, translation_error = _translate_non_stream_response_or_error(
        obj, translator_ctx,
        full_response_text=_identity_log_text(tracker.get_full_response(), identity_state),
        usage=usage,
    )
    if translation_error is not None:
        return await finalize_terminal_error(translation_error)
    timing_snapshot = await _persist_ws_route_round(
        proxy_attempt_id, timing, proxy_bytes,
        outcome="success", terminal=True,
    )
    request_elapsed_ms = _elapsed_ms(start_monotonic)
    total_ms = timing_snapshot.total_ms
    if (tracker.last_event or {}).get("type") == "response.completed":
        quota_recovery.successful(quota_recovery.current_trial(ch, resolved_model), channel_state.effect_key(ch), resolved_model)
    finalize_policy.apply_success_health_effects(
        finalize_policy.success_plan(),
        scorer=scorer,
        cooldown=cooldown,
        channel_key=channel_state.effect_key(ch),
        model=resolved_model,
        connect_ms=connect_ms,
        first_byte_ms=first_byte_ms,
        total_ms=total_ms,
    )
    compaction_owner.persist_observed_safe(
        ch, body, obj, path="oauth_upstream_ws_non_stream",
    )
    _write_affinity_non_stream(
        "responses", api_key_name, client_ip, messages,
        {"role": "assistant", "content": obj.get("output") or []},
        body, out_obj, ch.key, resolved_model, client_key=client_key,
        fp_query=fp_query,
    )
    await await_ws_owned(asyncio.to_thread(
        log_db.finish_success, request_id, ch.key, ch.type, resolved_model,
        input_tokens=usage["input_tokens"], output_tokens=usage["output_tokens"],
        cache_creation_tokens=usage["cache_creation"], cache_read_tokens=usage["cache_read"],
        connect_ms=timing_snapshot.connection_ms,
        first_token_ms=timing_snapshot.first_byte_ms,
        idle_ms=timing_snapshot.idle_ms,
        total_ms=timing_snapshot.total_ms,
        final_round_id=timing_snapshot.round_id,
        request_elapsed_ms=request_elapsed_ms,
        retry_count=retry_count_so_far, affinity_hit=affinity_hit,
        response_signals=tracker.response_signals,
        response_body=_identity_log_text(tracker.get_full_response(), identity_state), http_status=200,
        usage_observed=tracker.usage_observed,
        upstream_protocol="openai-responses", upstream_transport="ws",
        proxy_name=proxy_name, proxy_bytes_up=proxy_bytes.up, proxy_bytes_down=proxy_bytes.down,
    ))
    return AttemptResult(
        outcome="success", success=True,
        response=JSONResponse(content=out_obj, status_code=200),
        http_status=200,
        round_id=timing_snapshot.round_id,
        connect_ms=timing_snapshot.connection_ms,
        first_byte_ms=timing_snapshot.first_byte_ms,
        idle_ms=timing_snapshot.idle_ms,
        total_ms=timing_snapshot.total_ms,
        usage=usage,
        usage_observed=tracker.usage_observed,
        full_response_text=_identity_log_text(tracker.get_full_response(), identity_state),
        proxy_name=proxy_name, proxy_bytes_up=proxy_bytes.up, proxy_bytes_down=proxy_bytes.down,
        translator_ctx=translator_ctx,
    )


async def _finalize_oauth_ws_error(
    result: AttemptResult,
    ch: Channel,
    resolved_model: str,
    request_id: str,
    retry_count_so_far: int,
    affinity_hit: int,
    start_time: float,
    start_monotonic: float,
    connect_ms: int,
    first_byte_ms: Optional[int],
    tracker: _WsResponsesTracker,
    proxy_name: Optional[str],
    proxy_bytes: _WsProxyBytes,
    identity_state: ProtocolIdentityMap,
    timing: WsAttemptTiming,
    trial: quota_recovery.Trial | None = None,
) -> None:
    result = _request_invalid_result_if_needed(result, ch)
    capture_error_advice(result, payload=tracker.last_event or tracker.get_full_response(), codex=isinstance(ch, OpenAIOAuthChannel))
    codex_handled = (quota_recovery.failed(trial, ch, resolved_model, result)
                     or _apply_codex_error_policy(ch, resolved_model, result))
    plan = finalize_policy.error_plan(
        "connection_lifecycle" if codex_handled else result.outcome,
        failure_policy="cooldown_only",
        http_status=result.http_status,
    )
    finalize_policy.apply_error_health_effects(
        plan,
        scorer=scorer,
        cooldown=cooldown,
        channel_key=channel_state.effect_key(ch),
        model=resolved_model,
        error_detail=result.error_detail,
        connect_ms=connect_ms,
    )
    timing_snapshot = timing.snapshot(terminal=True)
    request_elapsed_ms = _elapsed_ms(start_monotonic)
    await asyncio.shield(asyncio.to_thread(
        log_db.finish_error,
        request_id, (result.error_detail or result.outcome or "upstream websocket error")[:4000],
        retry_count_so_far,
        final_channel_key=ch.key, final_channel_type=ch.type, final_model=resolved_model,
        connect_ms=timing_snapshot.connection_ms,
        first_token_ms=timing_snapshot.first_byte_ms,
        idle_ms=timing_snapshot.idle_ms,
        total_ms=timing_snapshot.total_ms,
        final_round_id=timing_snapshot.round_id,
        request_elapsed_ms=request_elapsed_ms,
        http_status=_ws_http_status_from_outcome(result), affinity_hit=affinity_hit,
        response_signals=tracker.response_signals,
        response_body=_identity_log_text(tracker.get_full_response(), identity_state) or None,
        usage=tracker.usage,
        usage_observed=tracker.usage_observed,
        upstream_protocol="openai-responses", upstream_transport="ws",
        proxy_name=proxy_name, proxy_bytes_up=proxy_bytes.up, proxy_bytes_down=proxy_bytes.down,
    ))


async def _consume_oauth_responses_ws_stream(
    upstream_ws,
    *,
    tracker: _WsResponsesTracker,
    ch: OpenAIOAuthChannel,
    resolved_model: str,
    deadline_ts: float,
    start_time: float,
    start_monotonic: float,
    connect_ms: int,
    first_byte_timeout: int,
    idle_timeout: int,
    request_id: str,
    messages: list,
    api_key_name: Optional[str],
    client_ip: str,
    fp_query: Optional[str],
    retry_count_so_far: int,
    affinity_hit: int,
    translator_ctx: Optional[dict],
    body: Optional[dict],
    identity_state: ProtocolIdentityMap,
    client_key: Optional[str],
    proxy_name: Optional[str],
    proxy_bytes: _WsProxyBytes,
    timing: WsAttemptTiming,
    round_timeouts: RoundTimeouts,
    proxy_attempt_id,
    retry_attempt_id,
    attempt_start_monotonic: float,
    terminal_release=None,
) -> AttemptResult:
    trial = quota_recovery.current_trial(ch, resolved_model)
    first_wait = round_timeouts.first_byte
    first_chunks, pre_error, first_packet_ms = await _recv_oauth_ws_until_visible(
        upstream_ws, tracker, ch=ch, deadline_ts=deadline_ts,
        first_wait=first_wait, idle_timeout=idle_timeout, proxy_bytes=proxy_bytes,
        start_time=start_time, start_monotonic=start_monotonic,
        translator_ctx=translator_ctx,
        timing=timing, round_timeouts=round_timeouts,
    )
    first_byte_ms = timing.snapshot().first_byte_ms

    def hydrate(result: AttemptResult) -> AttemptResult:
        result.connect_ms = connect_ms
        result.first_byte_ms = first_byte_ms
        return _hydrate_oauth_ws_attempt_result(
            result,
            tracker,
            identity_state=identity_state,
            proxy_name=proxy_name,
            proxy_bytes=proxy_bytes,
            translator_ctx=translator_ctx,
        )

    if pre_error is not None and not pre_error.stream_started:
        return hydrate(pre_error)

    state = {"finalized": False}

    async def persist_terminal(outcome: str, error_detail: str | None = None):
        snapshot = await _persist_ws_route_round(
            proxy_attempt_id,
            timing,
            proxy_bytes,
            outcome=outcome,
            error_detail=error_detail,
            terminal=True,
        )
        if retry_attempt_id is not None:
            try:
                await asyncio.to_thread(
                    log_db.update_retry_attempt,
                    retry_attempt_id,
                    final_round_id=snapshot.round_id,
                    connect_ms=snapshot.connection_ms,
                    first_byte_ms=snapshot.first_byte_ms,
                    idle_ms=snapshot.idle_ms,
                    total_ms=snapshot.total_ms,
                    attempt_elapsed_ms=_elapsed_ms(attempt_start_monotonic),
                    ended_at=time.time(),
                    outcome=outcome,
                    error_detail=(error_detail or "")[:4000] if error_detail else None,
                    proxy_name=proxy_name,
                    bytes_up=proxy_bytes.up,
                    bytes_down=proxy_bytes.down,
                    settle=False,
                )
            except Exception:
                pass
        return snapshot

    async def finalize_success() -> None:
        if state["finalized"]:
            return
        timing_snapshot = await persist_terminal("success")
        request_elapsed_ms = _elapsed_ms(start_monotonic)
        total_ms = timing_snapshot.total_ms
        usage = tracker.usage
        if (tracker.last_event or {}).get("type") == "response.completed":
            quota_recovery.successful(trial, channel_state.effect_key(ch), resolved_model)
        finalize_policy.apply_success_health_effects(
            finalize_policy.success_plan(),
            scorer=scorer,
            cooldown=cooldown,
            channel_key=channel_state.effect_key(ch),
            model=resolved_model,
            connect_ms=connect_ms,
            first_byte_ms=first_byte_ms,
            total_ms=total_ms,
        )
        compaction_owner.persist_observed_safe(
            ch, body, tracker.to_full_json(fallback_model=resolved_model),
            path="oauth_upstream_ws_stream_finalize",
        )
        _write_affinity_non_stream(
            "responses", api_key_name, client_ip, messages,
            {"role": "assistant", "content": tracker.get_output_items()},
            body, tracker.to_full_json(fallback_model=resolved_model), ch.key, resolved_model,
            client_key=client_key, fp_query=fp_query,
        )
        # encrypted_content 透明透传：上游产出的 reasoning 只返回给下游，
        # Parrot 不做本地持久化或后续回填。
        await asyncio.shield(asyncio.to_thread(
            log_db.finish_success,
            request_id, ch.key, ch.type, resolved_model,
            input_tokens=usage["input_tokens"], output_tokens=usage["output_tokens"],
            cache_creation_tokens=usage["cache_creation"], cache_read_tokens=usage["cache_read"],
            connect_ms=timing_snapshot.connection_ms,
            first_token_ms=timing_snapshot.first_byte_ms,
            idle_ms=timing_snapshot.idle_ms,
            total_ms=timing_snapshot.total_ms,
            final_round_id=timing_snapshot.round_id,
            request_elapsed_ms=request_elapsed_ms,
            retry_count=retry_count_so_far, affinity_hit=affinity_hit,
            response_signals=tracker.response_signals,
            response_body=_identity_log_text(tracker.get_full_response(), identity_state), http_status=200,
            usage_observed=tracker.usage_observed,
            upstream_protocol="openai-responses", upstream_transport="ws",
            proxy_name=proxy_name, proxy_bytes_up=proxy_bytes.up, proxy_bytes_down=proxy_bytes.down,
        ))
        state["finalized"] = True

    async def finalize_error(result: AttemptResult) -> None:
        if state["finalized"]:
            return
        await persist_terminal(result.outcome, result.error_detail)
        # encrypted_content 只做透明透传；无本地 cache 需要清理。
        await _finalize_oauth_ws_error(
            result, ch, resolved_model, request_id, retry_count_so_far,
            affinity_hit, start_time, start_monotonic, connect_ms, first_byte_ms,
            tracker, proxy_name, proxy_bytes, identity_state, timing, trial,
        )
        if upstream.output_repetition_error_event(tracker) is not None:
            try:
                await upstream_ws.close(code=1011)
            except Exception:
                pass
        state["finalized"] = True

    async def finalize_disconnect() -> None:
        if state["finalized"]:
            return
        if repetition_error := upstream.output_repetition_error_event(tracker):
            await finalize_error(AttemptResult(
                outcome="stream_upstream_error", error_detail=tracker.stream_error_message,
                error_code=repetition_error["error"]["code"], http_status=503,
            ))
            return
        timing_snapshot = await persist_terminal(
            "client_disconnected", "client disconnected",
        )
        request_elapsed_ms = _elapsed_ms(start_monotonic)
        await asyncio.to_thread(
            log_db.finish_error,
            request_id, "client disconnected", retry_count_so_far,
            final_channel_key=ch.key, final_channel_type=ch.type, final_model=resolved_model,
            connect_ms=timing_snapshot.connection_ms,
            first_token_ms=timing_snapshot.first_byte_ms,
            idle_ms=timing_snapshot.idle_ms,
            total_ms=timing_snapshot.total_ms,
            final_round_id=timing_snapshot.round_id,
            request_elapsed_ms=request_elapsed_ms,
            http_status=499, affinity_hit=affinity_hit,
            response_signals=tracker.response_signals,
            response_body=_identity_log_text(tracker.get_full_response(), identity_state) or None,
            status="cancelled",
            usage=tracker.usage,
            usage_observed=tracker.usage_observed,
            upstream_protocol="openai-responses", upstream_transport="ws",
            proxy_name=proxy_name, proxy_bytes_up=proxy_bytes.up, proxy_bytes_down=proxy_bytes.down,
        )
        state["finalized"] = True

    async def stream_generator():
        interrupted = False
        try:
            # A terminal-only first batch is already a complete upstream result.
            if pre_error is not None:
                await await_ws_owned(finalize_error(pre_error))
            elif tracker.response_completed:
                await await_ws_owned(finalize_success())
            for data in first_chunks:
                out = _ws_json_to_responses_sse(_identity_expose_frame(data, identity_state))
                if out is not None:
                    yield out
            if state["finalized"]:
                return
            while True:
                if tracker.response_completed:
                    await await_ws_owned(finalize_success())
                    return
                if tracker.response_failed:
                    is_context_error = (
                        tracker.stream_error_code == protocol_errors.CONTEXT_LENGTH_EXCEEDED_CODE
                    )
                    msg = tracker.stream_error_message or (
                        protocol_errors.responses_max_output_context_error_message()
                        if is_context_error else "upstream stream error"
                    )
                    is_request_failure = tracker.request_failed
                    await await_ws_owned(finalize_error(AttemptResult(
                        outcome=(
                            "request_invalid" if is_context_error else
                            "request_rejected" if is_request_failure else
                            "stream_upstream_error"
                        ),
                        error_detail=msg,
                        http_status=400 if (is_context_error or is_request_failure) else 503,
                    )))
                    if is_context_error:
                        yield _sse_error_for_ingress(
                            "responses",
                            errors.ErrType.INVALID_REQUEST,
                            msg,
                            code=protocol_errors.CONTEXT_LENGTH_EXCEEDED_CODE,
                            details=_committed_stream_failure_details(
                                ch, "request_invalid", msg, http_status=400,
                                code=protocol_errors.CONTEXT_LENGTH_EXCEEDED_CODE,
                            ),
                        )
                    return
                step = await read_next_responses_ws_step(
                    upstream_ws,
                    tracker,
                    channel_key=ch.key,
                    deadline_ts=deadline_ts,
                    idle_timeout=idle_timeout,
                    proxy_bytes=proxy_bytes,
                    closed_error_detail="upstream websocket closed",
                    blacklist_before_error=False,
                    on_text_frame=lambda frame: _capture_codex_response_event(ch, translator_ctx, frame),
                    timing=timing,
                    round_timeouts=round_timeouts,
                )
                if step.outcome in (
                    "connection_timeout", "first_byte_timeout", "idle_timeout",
                    "total_timeout", "transport_timeout",
                ):
                    err = AttemptResult(
                        outcome=step.outcome,
                        error_detail=step.error_detail,
                        http_status=504,
                    )
                    await await_ws_owned(finalize_error(err))
                    yield _sse_error_for_ingress(
                        "responses", errors.ErrType.TIMEOUT,
                        err.error_detail or step.outcome,
                        details=_committed_stream_failure_details(
                            ch, step.outcome, err.error_detail or step.outcome,
                        ),
                    )
                    return
                if step.outcome in ("upstream_closed", "connection_lifecycle"):
                    err = AttemptResult(
                        outcome=step.outcome,
                        error_detail=step.error_detail,
                        http_status=(502 if step.outcome == "upstream_closed" else None),
                    )
                    await await_ws_owned(finalize_error(err))
                    yield _sse_error_for_ingress(
                        "responses", errors.ErrType.API, err.error_detail or "upstream websocket closed",
                        details=_committed_stream_failure_details(
                            ch, step.outcome, err.error_detail or "upstream websocket closed",
                        ),
                    )
                    return
                if step.outcome == "blacklist_hit":
                    err = AttemptResult(outcome="blacklist_hit", error_detail=step.error_detail, http_status=503)
                    await await_ws_owned(finalize_error(err))
                    yield _sse_error_for_ingress(
                        "responses", errors.ErrType.API, err.error_detail or "blacklist",
                        details=_committed_stream_failure_details(
                            ch, "blacklist_hit", err.error_detail or "blacklist",
                        ),
                    )
                    return
                if step.outcome == "request_invalid":
                    err = AttemptResult(
                        outcome="request_invalid",
                        error_detail=step.error_detail or protocol_errors.responses_max_output_context_error_message(),
                        http_status=400,
                    )
                    await await_ws_owned(finalize_error(err))
                    invalid_code = (
                        protocol_errors.CONTEXT_LENGTH_EXCEEDED_CODE
                        if _is_context_length_exceeded_error(err.error_detail)
                        else None
                    )
                    yield _sse_error_for_ingress(
                        "responses",
                        errors.ErrType.INVALID_REQUEST,
                        err.error_detail or "invalid request",
                        code=invalid_code,
                        details=_committed_stream_failure_details(
                            ch, "request_invalid", err.error_detail or "invalid request",
                            http_status=400, code=invalid_code,
                        ),
                    )
                    return
                if step.outcome in ("stream_upstream_error", "request_rejected"):
                    await await_ws_owned(finalize_error(AttemptResult(
                        outcome=step.outcome,
                        error_detail=step.error_detail or "upstream stream error",
                        http_status=400 if step.outcome == "request_rejected" else 503,
                    )))
                elif step.outcome == "success":
                    await await_ws_owned(finalize_success())
                if step.data is not None and not step.skip_downstream:
                    out = _ws_json_to_responses_sse(_identity_expose_frame(step.data, identity_state))
                    if out is not None:
                        yield out
                if state["finalized"]:
                    return
                if step.skip_downstream:
                    continue
        except (asyncio.CancelledError, GeneratorExit):
            interrupted = True
            if not state["finalized"]:
                await await_ws_owned(finalize_disconnect())
            raise
        except Exception as exc:
            interrupted = True
            if state["finalized"]:
                raise
            lifecycle = connection_lifecycle_outcome(exc)
            outcome = lifecycle or "transport_error"
            await await_ws_owned(finalize_error(AttemptResult(
                outcome=outcome,
                error_detail=f"websocket stream error: {exception_text(exc)}"[:2000],
                http_status=None if lifecycle else 502,
            )))
            # The exception text stays in the private log.
            public_message = "upstream websocket stream error"
            yield _sse_error_for_ingress(
                "responses", errors.ErrType.API, public_message,
                details=_committed_stream_failure_details(ch, outcome, public_message),
            )
        finally:
            if not interrupted and state["finalized"] and _has_oauth_ws_terminal(tracker):
                _close_completed_oauth_ws(upstream_ws, terminal_release)
            else:
                try:
                    await await_ws_owned(upstream_ws.close())
                except BaseException:
                    pass

    response = StreamingResponse(
        stream_generator(),
        status_code=200,
        media_type="text/event-stream",
    )
    result = AttemptResult(
        outcome="success",
        success=True,
        stream_started=True,
        response=response,
        http_status=200,
        connect_ms=connect_ms,
        first_byte_ms=first_byte_ms,
        proxy_name=proxy_name,
        proxy_bytes_up=proxy_bytes.up,
        proxy_bytes_down=proxy_bytes.down,
        translator_ctx=translator_ctx,
    )

    async def abort_before_response_handoff() -> None:
        try:
            if not state["finalized"]:
                await finalize_disconnect()
        finally:
            try:
                await upstream_ws.close()
            except BaseException:
                pass

    return _set_pending_stream_owner(result, abort_before_response_handoff)


# ─── 单渠道尝试 ──────────────────────────────────────────────────

async def _try_channel(
    ch: Channel, resolved_model: str, body: dict,
    is_stream: bool, deadline_ts: float, start_time: float,
    fp_query: Optional[str], messages: list,
    api_key_name: Optional[str], client_ip: str,
    request_id: str, retry_count_so_far: int, affinity_hit: int,
    *, ingress_protocol: str = "anthropic",
    client_key: Optional[str] = None,
    retry_attempt_id: int | None = None,
    start_monotonic: float | None = None,
    attempt_start_monotonic: float | None = None,
    terminal_release=None,
) -> AttemptResult:
    if start_monotonic is None:
        start_monotonic = time.monotonic()
    if attempt_start_monotonic is None:
        attempt_start_monotonic = time.monotonic()
    cfg = config.get()
    timeouts = cfg.get("timeouts") or {}
    connect_timeout = int(timeouts.get("connect", 10))
    first_byte_timeout = int(timeouts.get("firstByte", 30))
    idle_timeout = int(timeouts.get("idle", 30))
    total_timeout = int(timeouts.get("total", 600))

    paused_result = _workbuddy_account_pause_result(ch)
    if paused_result is not None:
        return paused_result

    # 1. 构造上游请求；Parrot-owned compact output is clamped per
    # candidate, then the final structured wire payload is checked before any
    # transport or dispatch-price freeze.
    try:
        body = _apply_candidate_prompt_rules(
            ch, resolved_model, body,
            ingress_protocol=ingress_protocol,
            api_key_name=api_key_name,
        )
        body = _candidate_budget_body(ch, resolved_model, body)
        build = ch.build_upstream_request(body, resolved_model, ingress_protocol=ingress_protocol)
        upstream_req = (await turn_queue.prepare(build, retry_attempt_id, start_monotonic, total_timeout)
                        if isinstance(ch, OpenAIOAuthChannel) else await build)
        if ingress_protocol == "anthropic" and getattr(ch, "protocol", "") == "anthropic":
            from .anthropic import continuation as claude_continuation
            body, rebuild_request = claude_continuation.bind_dispatch(
                ch, body, upstream_req, principal=api_key_name or "",
            )
            if rebuild_request:
                upstream_req = await ch.build_upstream_request(
                    body, resolved_model, ingress_protocol=ingress_protocol,
                )
                body, _ = claude_continuation.bind_dispatch(
                    ch, body, upstream_req, principal=api_key_name or "",
                )
        oauth_manager.observe_request_credentials(ch, upstream_req)
        _validate_wire_payload_budget(
            ch,
            resolved_model,
            body,
            upstream_req.body,
            getattr(upstream_req, "dispatch_metadata", None),
        )
        await await_ws_owned(asyncio.to_thread(
            log_db.update_pending_fast_mode_from_upstream,
            request_id, upstream_req.body, upstream_req.headers,
            dispatch_metadata=getattr(upstream_req, "dispatch_metadata", None),
        ))
    except asyncio.CancelledError:
        await await_ws_owned(_finish_cancelled_failover_attempt(
            request_id=request_id,
            retry_count=retry_count_so_far,
            ch=ch,
            resolved_model=resolved_model,
            attempt_id=retry_attempt_id,
            attempt_started_monotonic=attempt_start_monotonic,
            start_monotonic=start_monotonic,
            affinity_hit=affinity_hit,
            proxy_name=None,
            upstream_transport="http",
        ))
        raise
    except turn_queue.AdmissionStopped:
        raise
    except Exception as exc:
        # GuardError（OpenAI 跨变体死角）带 .status / .err_type / .message 属性；
        # scope=request 表示请求级 guard，可短路到客户端 4xx；scope=candidate
        # 表示当前 provider/model 不支持，后续候选可能支持，不能短路整个 failover。
        if hasattr(exc, "status") and hasattr(exc, "err_type") and hasattr(exc, "message"):
            outcome = "candidate_guard" if getattr(exc, "scope", "request") == "candidate" else "guard_error"
            return AttemptResult(
                outcome=outcome,
                error_detail=str(getattr(exc, "message", exc))[:2000],
                error_code=getattr(exc, "code", None),
                http_status=int(getattr(exc, "status", 400)),
            )
        traceback.print_exc()
        return AttemptResult(
            outcome="transform_error",
            error_detail=f"transform error: {exc}",
            http_status=None,
        )

    _check_queued_key(api_key_name)
    # Build/token lookup and its logging await can outlive another request's
    # restriction observation. Check again before entering the transport owner.
    paused_result = _workbuddy_account_pause_result(ch)
    if paused_result is not None:
        return paused_result

    _note_large_request_body(
        ch, resolved_model, upstream_req.body,
        connect_timeout=connect_timeout, api_key_name=api_key_name, request_id=request_id,
    )

    if getattr(ch, "provider", None) == "workbuddy":
        original_hook = getattr(upstream_req, "stream_context_hook", None)

        @asynccontextmanager
        async def guarded_context(request, physical_context):
            nonlocal paused_result
            # Route selection and route-log persistence may also await. The
            # existing raw-context seam runs after them, immediately before the
            # physical request starts; it also covers a later proxy-route retry.
            paused_result = _workbuddy_account_pause_result(ch)
            if paused_result is not None:
                from .antigravity import DispatchGuardError
                raise DispatchGuardError(403, errors.ErrType.PERMISSION,
                                         paused_result.error_detail, scope="candidate")
            context = (original_hook(request, physical_context) if original_hook
                       else physical_context(request))
            async with context as response:
                yield response

        upstream_req.stream_context_hook = guarded_context

    quota_recovery.guard_http_dispatch(quota_recovery.current_trial(ch, resolved_model), upstream_req)

    # 与本次请求一一对应的工具名映射；不再依赖 channel 实例属性，避免并发覆盖
    dynamic_map = upstream_req.dynamic_tool_map
    cancel_state: dict[str, Any] = {}

    def observed_result(result: AttemptResult) -> AttemptResult:
        # Body readers/parsers may return a new error without translator_ctx.
        # Preserve the raw Zhipu response boundary on every transport/result
        # exit, including empty/malformed bodies and unexpected exceptions.
        source_ctx = upstream_req.translator_ctx or {}
        if source_ctx.get("oauth_refresh"):
            result.translator_ctx = {**(result.translator_ctx or {}), "oauth_refresh": source_ctx["oauth_refresh"]}
        if getattr(ch, "provider", "") == "zhipu":
            result.translator_ctx = {
                **source_ctx, **(result.translator_ctx or {}),
                "zhipu_auth": source_ctx.get("zhipu_auth") or {},
            }
        return result

    async def finish_cancelled_http_attempt(
        result: AttemptResult,
        *,
        proxy_name: str | None = None,
        proxy_bytes: dict | None = None,
    ) -> None:
        await _preserve_antigravity_partial_response(
            result, ch, cancel_state, upstream_req.translator_ctx,
        )
        raw_buf = cancel_state.get("raw_buf")
        parts = cancel_state.get("parts")
        partial = (
            bytes(raw_buf)
            if isinstance(raw_buf, (bytes, bytearray)) and raw_buf
            else b"".join(parts)
            if isinstance(parts, list) and all(
                isinstance(item, (bytes, bytearray)) for item in parts
            )
            else b""
        )
        if not partial:
            tracker = cancel_state.get("tracker")
            if tracker is not None:
                try:
                    tracked = tracker.get_full_response()
                except Exception:
                    tracked = None
                if isinstance(tracked, str):
                    partial = tracked.encode("utf-8", errors="replace")
                elif isinstance(tracked, (bytes, bytearray)):
                    partial = bytes(tracked)
        if partial and not result.full_response_text:
            result.full_response_text = partial.decode("utf-8", errors="replace")
            normalized = model_pricing.normalize_response_billing(
                result.full_response_text
            )
            result.usage = {
                "input_tokens": normalized.input_tokens,
                "output_tokens": normalized.output_tokens,
                "cache_creation": normalized.cache_creation_tokens,
                "cache_read": normalized.cache_read_tokens,
            }
            if (
                normalized.cache_creation_5m_tokens is not None
                and normalized.cache_creation_1h_tokens is not None
            ):
                result.usage["cache_creation_5m"] = normalized.cache_creation_5m_tokens
                result.usage["cache_creation_1h"] = normalized.cache_creation_1h_tokens
            result.usage_observed = normalized.usage_observed
        bytes_up, bytes_down = _proxy_byte_snapshot(proxy_bytes)
        if retry_attempt_id is not None:
            await asyncio.to_thread(
                log_db.update_retry_attempt,
                retry_attempt_id,
                final_round_id=result.round_id,
                connect_ms=result.connect_ms,
                first_byte_ms=result.first_byte_ms,
                idle_ms=result.idle_ms,
                total_ms=result.total_ms,
                attempt_elapsed_ms=_elapsed_ms(attempt_start_monotonic),
                ended_at=time.time(),
                outcome="cancelled",
                error_detail="upstream HTTP round cancelled",
                proxy_name=proxy_name,
                bytes_up=bytes_up,
                bytes_down=bytes_down,
                response_body=result.full_response_text,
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
            request_elapsed_ms=_elapsed_ms(start_monotonic),
            http_status=499,
            affinity_hit=affinity_hit,
            response_signals=getattr(result, "response_signals", None),
            http_header_model=getattr(result, "http_header_model", None),
            response_body=result.full_response_text,
            usage=result.usage,
            usage_observed=result.usage_observed,
            upstream_protocol=getattr(ch, "protocol", "anthropic"),
            proxy_name=proxy_name,
            proxy_bytes_up=bytes_up,
            proxy_bytes_down=bytes_down,
            status="cancelled",
            **_request_stage_kwargs(result),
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
            response_mode=(
                "stream"
                if is_stream or getattr(ch, "upstream_stream_only", False)
                else "non_stream"
            ),
            request_id=request_id,
            retry_attempt_id=retry_attempt_id,
        )
    except asyncio.CancelledError:
        cancelled = AttemptResult(
            outcome="cancelled",
            error_detail="upstream HTTP round cancelled before response headers",
        )
        try:
            await await_ws_owned(finish_cancelled_http_attempt(cancelled))
        except Exception:
            traceback.print_exc()
        raise
    if opened.error is not None:
        if paused_result is not None:
            # Keep the transport owner's round/timing/cleanup facts, but retain
            # the account-local guard identity instead of a generic 403 guard.
            opened.error.outcome = paused_result.outcome
            opened.error.error_code = paused_result.error_code
            opened.error._workbuddy_pause_guard = True
            opened.error._workbuddy_restriction_applied = True
        return observed_result(opened.error)

    ctx = opened.ctx
    upstream_resp = opened.response
    connect_ms = opened.connect_ms
    _timing = opened.timing
    _proxy_name_used = opened.proxy_name
    _proxy_bytes = opened.proxy_bytes
    _proxy_client = opened.proxy_client
    if getattr(ch, "provider", "") == "cursor" and upstream_resp.status_code in (401, 403):
        # Only our authenticated loopback bridge owns this metadata. Its Bearer
        # header is NOT the Cursor H2 credential that actually failed.
        try:
            observation = json.loads(upstream_resp.headers.get("X-Parrot-OAuth-Observation", "null"))
            if isinstance(observation, dict) and observation.get("state_key") and observation.get("access_fingerprint"):
                upstream_req.translator_ctx = {**(upstream_req.translator_ctx or {}), "oauth_refresh": observation}
        except (ValueError, TypeError):
            pass

    try:
        # 1.5 响应头 snapshot 采样：成功/失败分支前都先记一次
        _maybe_record_codex_snapshot(ch, upstream_resp, upstream_req.translator_ctx)
        _maybe_record_anthropic_snapshot(ch, upstream_resp)
        if isinstance(ch, OpenAIOAuthChannel):
            from .openai.codex_identity import capture_turn_state
            capture_turn_state(upstream_req.translator_ctx, upstream_resp.headers)

        # 2. HTTP 状态码检查
        cc_wire = getattr(upstream_req, "cc_isolation", None)
        if upstream_resp.status_code >= 400:
            if cc_wire is not None:
                await asyncio.to_thread(cc_isolation.observe, cc_wire, upstream_resp.headers)
            result = await read_http_error_response(
                ctx,
                upstream_resp,
                connect_ms=connect_ms,
                timing=_timing,
                round_timeouts=opened.round_timeouts,
                proxy_name=_proxy_name_used,
                proxy_bytes=_proxy_bytes,
                translator_ctx=upstream_req.translator_ctx,
                partial_state=cancel_state,
            )
            # HTTP errors share this branch for stream and non-stream requests.
            # Freeze the actual transport rejection before generic request-fault
            # normalization can turn a wrapped 5xx into a semantic 400.
            from .openai import anthropic_reasoning_replay
            result.anthropic_thinking_history_rejected = (
                not result.success and not result.stream_started
                and getattr(ch, "protocol", "") == "anthropic"
                and anthropic_reasoning_replay.is_thinking_rejection(
                    upstream_resp.status_code, result.error_detail or "",
                )
            )
            if (result.anthropic_thinking_history_rejected
                    and anthropic_reasoning_replay.is_block_rejection(
                        upstream_resp.status_code, result.error_detail or "")):
                try:
                    sent = json.loads(upstream_req.body)
                except (TypeError, ValueError):
                    sent = None
                result.anthropic_rejected_thinking_keys = (
                    anthropic_reasoning_replay.thinking_block_keys(sent)
                )
            result = _attach_retry_after_from_response(result, upstream_resp, ch)
            result.openai_oauth_html_403 = (
                isinstance(ch, OpenAIOAuthChannel)
                and result.http_status == 403
                and is_html_error_document(result.full_response_text)
            )
            result = _request_invalid_result_if_needed(result, ch)
            result = await _finalize_http_attempt(opened, result)
            await _close_proxy_client(_proxy_client)
            return observed_result(result)

        # 3. 非流式分支
        if not is_stream:
            result = await _consume_non_stream(
                ctx, upstream_resp, ch, resolved_model, dynamic_map,
                connect_ms, start_time, request_id,
                messages, api_key_name, client_ip,
                fp_query, retry_count_so_far, affinity_hit,
                ingress_protocol=ingress_protocol,
                translator_ctx=upstream_req.translator_ctx,
                body=body,
                cc_wire=cc_wire,
                client_key=client_key,
                proxy_name=_proxy_name_used,
                proxy_bytes=_proxy_bytes,
                timing=_timing,
                round_timeouts=opened.round_timeouts,
                start_monotonic=start_monotonic,
                cancel_state=cancel_state,
            )
            result = _attach_retry_after_from_response(result, upstream_resp, ch)
            result = await _finalize_http_attempt(opened, result)
            await _close_proxy_client(_proxy_client)
            return observed_result(result)

        # 4. 流式分支
        result = await _consume_stream(
            ctx, upstream_resp, ch, resolved_model, dynamic_map,
            connect_ms, start_time, deadline_ts,
            first_byte_timeout, idle_timeout,
            request_id, messages, api_key_name, client_ip,
            fp_query, retry_count_so_far, affinity_hit,
            client_key=client_key,
            ingress_protocol=ingress_protocol,
            translator_ctx=upstream_req.translator_ctx,
            body=body,
            cc_wire=cc_wire,
            proxy_name=_proxy_name_used,
            proxy_bytes=_proxy_bytes,
            proxy_client=_proxy_client,
            timing=_timing,
            round_timeouts=opened.round_timeouts,
            opened_response=opened,
            retry_attempt_id=retry_attempt_id,
            start_monotonic=start_monotonic,
            attempt_start_monotonic=attempt_start_monotonic,
            cancel_state=cancel_state,
            terminal_release=terminal_release,
        )
        result = _attach_retry_after_from_response(result, upstream_resp, ch)
        if not result.stream_started:
            result = await _finalize_http_attempt(opened, result)
            await _close_proxy_client(_proxy_client)
        return observed_result(result)
    except asyncio.CancelledError:
        # This attempt was handed off, so nobody else terminalizes it. Settle it
        # as one owned task: a repeated cancellation (e.g. a disconnect fanned
        # out by a wrapper's gather) must not skip the request/retry records.
        async def settle_cancelled() -> None:
            await _safe_exit(ctx)
            await _close_proxy_client(_proxy_client)
            cancelled = AttemptResult(
                outcome="cancelled",
                error_detail="upstream HTTP round cancelled before downstream commit",
            )
            cancelled = await _finalize_http_attempt(opened, cancelled)
            try:
                await finish_cancelled_http_attempt(
                    cancelled,
                    proxy_name=_proxy_name_used,
                    proxy_bytes=_proxy_bytes,
                )
            except Exception:
                traceback.print_exc()

        await await_ws_owned(settle_cancelled())
        raise
    except Exception as exc:
        traceback.print_exc()
        try:
            await _safe_exit(ctx)
        except Exception:
            pass
        await _close_proxy_client(_proxy_client)
        lifecycle = connection_lifecycle_outcome(exc)
        result = AttemptResult(
            outcome=lifecycle or "transport_error",
            error_detail=f"unexpected: {exception_text(exc)}",
        )
        return observed_result(await _finalize_http_attempt(opened, result))


async def _finalize_http_attempt(opened, result: AttemptResult) -> AttemptResult:
    result.http_header_model = model_reroute.header_model(getattr(getattr(opened, "response", None), "headers", None))
    await finalize_opened_http_response(opened, result.outcome, result.error_detail)
    if opened.timing is not None:
        opened.timing.apply_to(result, terminal=False)
    return result


async def _safe_exit(ctx) -> None:
    await close_response_context(ctx)


async def _close_proxy_client(client) -> None:
    await close_proxy_client(client)


# ─── 非流式 ──────────────────────────────────────────────────────

async def _preserve_antigravity_partial_response(
    result: AttemptResult, ch: Channel, partial_state: dict | None,
    translator_ctx: dict | None,
) -> None:
    """Carry complete JSON-hop evidence through failure/cancel settlement.

    Only the transport-owned continuation witness is eligible; never parse a
    truncated active hop or trust a client-supplied usage/provenance marker.
    The original failure outcome remains authoritative.
    """
    raw = (partial_state or {}).get("continuation_partial_body")
    if getattr(ch, "provider", "") != "antigravity" or not isinstance(raw, bytes) or not raw:
        return
    from .providers.antigravity_codec import GeminiStreamToResponses
    source = (translator_ctx or {}).get("antigravity_stream")
    # The live decoder may already be finished when cancellation interrupts a
    # later finalize await. Decode the witness independently, without saving a
    # Store record or advancing request identity from a failed partial response.
    partial_ctx = {
        "antigravity_stream": GeminiStreamToResponses(
            model=getattr(source, "model", "antigravity"),
            namespace_tool_map=getattr(source, "namespace_tool_map", None),
            opaque_scope=getattr(source, "opaque_scope", None),
        ),
    }
    prepared = await prepare_non_stream_response(
        ch, raw, dynamic_map=None, connect_ms=result.connect_ms,
        total_ms=result.total_ms or 0, translator_ctx=partial_ctx,
    )
    result.full_response_text = prepared.restored_text
    result.translator_ctx = translator_ctx
    normalized = model_pricing.normalize_response_billing(prepared.restored_text)
    result.usage = {
        "input_tokens": normalized.input_tokens,
        "output_tokens": normalized.output_tokens,
        "cache_creation": normalized.cache_creation_tokens,
        "cache_read": normalized.cache_read_tokens,
    }
    result.usage_observed = normalized.usage_observed


async def _consume_non_stream(
    ctx, upstream_resp: httpx.Response, ch: Channel, resolved_model: str,
    dynamic_map: Optional[dict],
    connect_ms: int | None, start_time: float, request_id: str,
    messages: list, api_key_name: Optional[str], client_ip: str,
    fp_query: Optional[str], retry_count_so_far: int, affinity_hit: int,
    *, ingress_protocol: str = "anthropic",
    translator_ctx: Optional[dict] = None,
    body: Optional[dict] = None,
    cc_wire: cc_isolation.Dispatch | None = None,
    client_key: Optional[str] = None,
    proxy_name: Optional[str] = None,
    proxy_bytes: Optional[dict] = None,
    timing=None,
    round_timeouts=None,
    start_monotonic: float | None = None,
    cancel_state: dict[str, Any] | None = None,
) -> AttemptResult:
    if start_monotonic is None:
        start_monotonic = time.monotonic()
    if (translator_ctx or {}).get("response_translator") == "chat_to_responses":
        translator_ctx = {**translator_ctx, "request_body": body or translator_ctx.get("request_body") or {}}
    # stream-only 上游分流：OpenAI OAuth (chatgpt.com/backend-api/codex) 只返回 SSE，
    # 下游若请求非流式，这里把 SSE 聚合成完整 JSON 再走原有 translator / 落库链路。
    if getattr(ch, "upstream_stream_only", False):
        return await _consume_stream_as_non_stream(
            ctx, upstream_resp, ch, resolved_model, dynamic_map,
            connect_ms, start_time, request_id,
            messages, api_key_name, client_ip,
            fp_query, retry_count_so_far, affinity_hit,
            ingress_protocol=ingress_protocol,
            translator_ctx=translator_ctx,
            body=body,
            client_key=client_key,
            proxy_name=proxy_name,
            proxy_bytes=proxy_bytes,
            timing=timing,
            round_timeouts=round_timeouts,
            start_monotonic=start_monotonic,
            cancel_state=cancel_state,
        )

    body_read = await read_non_stream_body(
        ctx,
        upstream_resp,
        connect_ms=connect_ms,
        timing=timing,
        round_timeouts=round_timeouts,
        partial_state=cancel_state,
    )
    if body_read.error is not None:
        await _preserve_antigravity_partial_response(
            body_read.error, ch, cancel_state, translator_ctx,
        )
        return body_read.error
    raw = body_read.raw or b""
    resp_headers = body_read.response_headers
    timing_snapshot = timing.snapshot(terminal=True) if timing is not None else None
    first_byte_ms = timing_snapshot.first_byte_ms if timing_snapshot is not None else None

    request_elapsed_ms = _elapsed_ms(start_monotonic)
    round_total_ms = timing_snapshot.total_ms if timing_snapshot is not None else None
    prepared = await prepare_non_stream_response(
        ch,
        raw,
        dynamic_map=dynamic_map,
        connect_ms=connect_ms,
        total_ms=round_total_ms,
        translator_ctx=translator_ctx,
    )
    if prepared.error is not None:
        return timing.apply_to(prepared.error) if timing is not None else prepared.error
    obj = prepared.obj or {}
    restored_text = prepared.restored_text

    # 成功：记录并构造响应
    usage = prepared.usage
    # assistant_msg 仅给亲和 fingerprint_write 用，且目前 fingerprint_write 只支持
    # anthropic 家族；openai 的亲和由 MS-7 补上。这里保持 anthropic 形状即可。
    assistant_msg = prepared.assistant_msg
    out_obj, translation_error = _translate_non_stream_response_or_error(
        obj, translator_ctx, full_response_text=raw.decode("utf-8", errors="replace"),
        usage=usage, usage_observed=prepared.usage_observed,
        connect_ms=connect_ms, first_byte_ms=first_byte_ms,
        total_ms=round_total_ms, proxy_name=proxy_name,
        proxy_bytes_up=_proxy_byte_snapshot(proxy_bytes)[0],
        proxy_bytes_down=_proxy_byte_snapshot(proxy_bytes)[1],
    )
    if translation_error is not None:
        return timing.apply_to(translation_error) if timing is not None else translation_error

    trial = quota_recovery.current_trial(ch, resolved_model)
    if trial is not None and (trial.provider != "openai" or obj.get("status") == "completed"):
        quota_recovery.successful(trial, channel_state.effect_key(ch), resolved_model)
    finalize_policy.apply_success_health_effects(
        finalize_policy.success_plan(),
        scorer=scorer,
        cooldown=cooldown,
        channel_key=channel_state.effect_key(ch),
        model=resolved_model,
        connect_ms=connect_ms,
        first_byte_ms=first_byte_ms,
        total_ms=round_total_ms,
    )

    # Owner persistence is auxiliary to the successful upstream response. A DB
    # failure is warned but must not turn this non-stream response into an error.
    compaction_owner.persist_observed_safe(ch, body, obj, path="http_non_stream")
    if cc_wire is not None:
        await asyncio.to_thread(cc_isolation.observe, cc_wire, upstream_resp.headers, obj, success=True)
    from .anthropic import continuation as claude_continuation
    await asyncio.to_thread(claude_continuation.observe, ch, body or {}, obj,
                            principal=api_key_name or "", model=resolved_model, complete=True)

    # 落库（用**上游原始响应体**，方便排错；翻译后的下游响应体由 JSONResponse 现场构造）
    await asyncio.to_thread(
        log_db.finish_success, request_id, ch.key, ch.type, resolved_model,
        input_tokens=usage["input_tokens"], output_tokens=usage["output_tokens"],
        cache_creation_tokens=usage["cache_creation"], cache_read_tokens=usage["cache_read"],
        usage_observed=prepared.usage_observed,
        connect_ms=connect_ms, first_token_ms=first_byte_ms,
        idle_ms=(timing_snapshot.idle_ms if timing_snapshot is not None else None),
        total_ms=round_total_ms,
        final_round_id=(timing_snapshot.round_id if timing_snapshot is not None else None),
        request_elapsed_ms=request_elapsed_ms,
        retry_count=retry_count_so_far, affinity_hit=affinity_hit,
        http_header_model=model_reroute.header_model(getattr(upstream_resp, "headers", None)),
        response_body=restored_text,
        http_status=upstream_resp.status_code,
        upstream_protocol=getattr(ch, "protocol", "anthropic"),
        proxy_name=proxy_name,
        proxy_bytes_up=_proxy_byte_snapshot(proxy_bytes)[0],
        proxy_bytes_down=_proxy_byte_snapshot(proxy_bytes)[1],
        **_timing_stage_kwargs(timing, terminal=True),
    )

    # 跨变体：把上游 JSON 反向成 ingress 期望的格式；同协议 translator_ctx=None 即原样
    _maybe_cache_deepseek_reasoning(ch, resolved_model, obj)
    _maybe_cache_codex_reasoning_replay(translator_ctx, obj)
    if ingress_protocol == "responses" and getattr(ch, "protocol", "") == "openai-responses" and not (getattr(ch, "custom_backend", "") == "agy-acp-cli"):
        _maybe_save_native_responses_store(
            obj,
            body=body,
            api_key_name=api_key_name,
            channel_key=channel_state.effect_key(ch),
            model=resolved_model,
        )

    if ingress_protocol == "anthropic" and isinstance(out_obj, dict) and out_obj.get("type") == "message":
        assistant_msg = out_obj

    # 亲和写入（按 ingress 选 fingerprint_write 的参数空间与函数）
    _write_affinity_non_stream(ingress_protocol, api_key_name, client_ip,
                                messages, assistant_msg, body, out_obj,
                                channel_state.effect_key(ch), resolved_model,
                                client_key=client_key, fp_query=fp_query)

    response = JSONResponse(
        content=out_obj,
        status_code=upstream_resp.status_code,
        headers=resp_headers,
    )
    result = AttemptResult(
        outcome="success", success=True, response=response,
        connect_ms=connect_ms, first_byte_ms=first_byte_ms,
        idle_ms=(timing_snapshot.idle_ms if timing_snapshot is not None else None),
        total_ms=round_total_ms, http_status=upstream_resp.status_code,
        usage=usage, usage_observed=prepared.usage_observed, assistant_response=assistant_msg,
        full_response_text=restored_text,
        proxy_name=proxy_name,
        proxy_bytes_up=_proxy_byte_snapshot(proxy_bytes)[0],
        proxy_bytes_down=_proxy_byte_snapshot(proxy_bytes)[1],
        translator_ctx=translator_ctx,
    )
    return timing.apply_to(result) if timing is not None else result



# ─── Stream-only 上游 → 非流式聚合 ─────────────────────────────────

async def _consume_stream_as_non_stream(
    ctx, upstream_resp: httpx.Response, ch: Channel, resolved_model: str,
    dynamic_map: Optional[dict],
    connect_ms: int | None, start_time: float, request_id: str,
    messages: list, api_key_name: Optional[str], client_ip: str,
    fp_query: Optional[str], retry_count_so_far: int, affinity_hit: int,
    *, ingress_protocol: str = "anthropic",
    translator_ctx: Optional[dict] = None,
    body: Optional[dict] = None,
    client_key: Optional[str] = None,
    proxy_name: Optional[str] = None,
    proxy_bytes: Optional[dict] = None,
    timing=None,
    round_timeouts=None,
    start_monotonic: float | None = None,
    cancel_state: dict[str, Any] | None = None,
) -> AttemptResult:
    """处理 upstream_stream_only=True 渠道的非流式下游请求。

    读取上游 SSE → 按 Chat/Responses 协议聚合为对应完整 JSON → 走与
    _consume_non_stream 一致的 translator / 黑名单 / 落库 / 亲和链路。
    """
    if start_monotonic is None:
        start_monotonic = time.monotonic()
    total_timeout = int(round_timeouts.total) if round_timeouts is not None else 600
    first_byte_timeout = int(round_timeouts.first_byte) if round_timeouts is not None else 30
    idle_timeout = int(round_timeouts.idle) if round_timeouts is not None else 30

    # Stream-only providers may expose Responses (Codex/xAI), Chat (WorkBuddy), or Gemini.
    assert getattr(ch, "protocol", "") in {"openai-responses", "openai-chat", "gemini"}, \
        f"unsupported stream-only upstream protocol: {getattr(ch, 'protocol', None)!r}"

    prepared = await aggregate_stream_as_non_stream_response(
        ctx,
        upstream_resp,
        ch,
        resolved_model,
        dynamic_map=dynamic_map,
        connect_ms=connect_ms,
        start_time=start_time,
        deadline_ts=0.0,  # legacy argument; round_timeouts is authoritative
        total_timeout=total_timeout,
        first_byte_timeout=first_byte_timeout,
        idle_timeout=idle_timeout,
        timing=timing,
        round_timeouts=round_timeouts,
        translator_ctx=translator_ctx,
        partial_state=cancel_state,
    )
    if prepared.error is not None:
        return timing.apply_to(prepared.error) if timing is not None else prepared.error

    obj = prepared.obj or {}
    resp_headers = prepared.response_headers
    usage = prepared.usage
    assistant_msg = prepared.assistant_msg
    first_byte_ms = prepared.first_byte_ms
    timing_snapshot = timing.snapshot(terminal=True) if timing is not None else None
    round_total_ms = prepared.total_ms
    request_elapsed_ms = _elapsed_ms(start_monotonic)
    response_body_text = prepared.response_body_text
    out_obj, translation_error = _translate_non_stream_response_or_error(
        obj, translator_ctx, full_response_text=response_body_text,
        usage=usage, usage_observed=prepared.usage_observed,
        connect_ms=connect_ms, first_byte_ms=first_byte_ms,
        total_ms=round_total_ms, proxy_name=proxy_name,
        proxy_bytes_up=_proxy_byte_snapshot(proxy_bytes)[0],
        proxy_bytes_down=_proxy_byte_snapshot(proxy_bytes)[1],
    )
    if translation_error is not None:
        return timing.apply_to(translation_error) if timing is not None else translation_error

    trial = quota_recovery.current_trial(ch, resolved_model)
    if trial is not None and (trial.provider != "openai" or prepared.responses_completed):
        quota_recovery.successful(trial, channel_state.effect_key(ch), resolved_model)
    finalize_policy.apply_success_health_effects(
        finalize_policy.success_plan(),
        scorer=scorer,
        cooldown=cooldown,
        channel_key=channel_state.effect_key(ch),
        model=resolved_model,
        connect_ms=connect_ms,
        first_byte_ms=first_byte_ms,
        total_ms=round_total_ms,
    )

    compaction_owner.persist_observed_safe(
        ch, body, obj, path="http_sse_aggregate",
    )
    await asyncio.to_thread(
        log_db.finish_success, request_id, ch.key, ch.type, resolved_model,
        input_tokens=usage["input_tokens"], output_tokens=usage["output_tokens"],
        cache_creation_tokens=usage["cache_creation"], cache_read_tokens=usage["cache_read"],
        usage_observed=prepared.usage_observed,
        connect_ms=connect_ms, first_token_ms=first_byte_ms,
        idle_ms=(timing_snapshot.idle_ms if timing_snapshot is not None else None),
        total_ms=round_total_ms,
        final_round_id=(timing_snapshot.round_id if timing_snapshot is not None else None),
        request_elapsed_ms=request_elapsed_ms,
        retry_count=retry_count_so_far, affinity_hit=affinity_hit,
        http_header_model=model_reroute.header_model(getattr(upstream_resp, "headers", None)),
        response_body=response_body_text,
        http_status=upstream_resp.status_code,
        upstream_protocol=getattr(ch, "protocol", "anthropic"),
        proxy_name=proxy_name,
        proxy_bytes_up=_proxy_byte_snapshot(proxy_bytes)[0],
        proxy_bytes_down=_proxy_byte_snapshot(proxy_bytes)[1],
        **_timing_stage_kwargs(timing, terminal=True),
    )

    # 6) 走跨变体 translator（如果 ingress 是 chat，上游 responses JSON 要翻译成 chat.completion JSON）
    _maybe_cache_deepseek_reasoning(ch, resolved_model, obj)
    _maybe_cache_codex_reasoning_replay(translator_ctx, obj)
    if ingress_protocol == "responses" and getattr(ch, "protocol", "") == "openai-responses" and not (getattr(ch, "custom_backend", "") == "agy-acp-cli"):
        _maybe_save_native_responses_store(
            obj,
            body=body,
            api_key_name=api_key_name,
            channel_key=ch.key,
            model=resolved_model,
        )
    if ingress_protocol == "anthropic" and isinstance(out_obj, dict) and out_obj.get("type") == "message":
        assistant_msg = out_obj

    # 亲和写入（与 _consume_non_stream 一致）
    _write_affinity_non_stream(ingress_protocol, api_key_name, client_ip,
                                messages, assistant_msg, body, out_obj,
                                channel_state.effect_key(ch), resolved_model,
                                client_key=client_key, fp_query=fp_query)

    response = JSONResponse(
        content=out_obj,
        status_code=upstream_resp.status_code,
        # The SSE upstream was aggregated; downstream MIME must describe the JSON.
        headers={**resp_headers, "content-type": "application/json"},
    )
    result = AttemptResult(
        outcome="success", success=True, response=response,
        connect_ms=connect_ms, first_byte_ms=first_byte_ms,
        idle_ms=(timing_snapshot.idle_ms if timing_snapshot is not None else None),
        total_ms=round_total_ms,
        http_status=upstream_resp.status_code,
        usage=usage, usage_observed=prepared.usage_observed, assistant_response=assistant_msg,
        full_response_text=response_body_text,
        proxy_name=proxy_name,
        proxy_bytes_up=_proxy_byte_snapshot(proxy_bytes)[0],
        proxy_bytes_down=_proxy_byte_snapshot(proxy_bytes)[1],
        translator_ctx=translator_ctx,
    )
    return timing.apply_to(result) if timing is not None else result


# ─── 流式 ────────────────────────────────────────────────────────


async def _read_until_first_downstream_chunk(
    aiter,
    ch: Channel,
    dynamic_map: Optional[dict],
    tracker,
    builder,
    deadline_ts: float,
    idle_timeout: int,
    *,
    protocol: str,
    first_chunk: bytes,
    stream_translator=None,
    translator_ctx: Optional[dict] = None,
) -> tuple[list[bytes], Optional[dict]]:
    from .transports.http_runtime import _read_until_first_downstream_chunk as _runtime_read

    return await _runtime_read(
        aiter,
        ch,
        dynamic_map,
        tracker,
        builder,
        deadline_ts,
        idle_timeout,
        protocol=protocol,
        first_chunk=first_chunk,
        stream_translator=stream_translator,
        translator_ctx=translator_ctx,
    )


def _downstream_stream_protocol(ingress_protocol: str) -> str:
    from .transports.http_runtime import _downstream_stream_protocol as _runtime_protocol

    return _runtime_protocol(ingress_protocol)


async def _consume_stream(
    ctx, upstream_resp: httpx.Response, ch: Channel, resolved_model: str,
    dynamic_map: Optional[dict],
    connect_ms: int | None, start_time: float, deadline_ts: float,
    first_byte_timeout: int, idle_timeout: int,
    request_id: str, messages: list, api_key_name: Optional[str], client_ip: str,
    fp_query: Optional[str], retry_count_so_far: int, affinity_hit: int,
    *, ingress_protocol: str = "anthropic",
    translator_ctx: Optional[dict] = None,
    body: Optional[dict] = None,
    client_key: Optional[str] = None,
    proxy_name: Optional[str] = None,
    proxy_bytes: Optional[dict] = None,
    proxy_client=None,
    timing=None,
    round_timeouts=None,
    opened_response=None,
    cc_wire: cc_isolation.Dispatch | None = None,
    retry_attempt_id: int | None = None,
    start_monotonic: float | None = None,
    attempt_start_monotonic: float | None = None,
    cancel_state: dict[str, Any] | None = None,
    terminal_release=None,
) -> AttemptResult:
    trial = quota_recovery.current_trial(ch, resolved_model)
    if start_monotonic is None:
        start_monotonic = time.monotonic()
    if attempt_start_monotonic is None:
        attempt_start_monotonic = start_monotonic
    if (translator_ctx or {}).get("response_translator") == "chat_to_responses":
        translator_ctx = {**translator_ctx, "request_body": body or translator_ctx.get("request_body") or {}}
    if (body or {}).get("_parrot_search_round") and getattr(ch, "protocol", "") == "openai-chat":
        # Chat names are delta strings. Complete only tool fragments before an
        # ingress bridge commits an immutable Responses/Anthropic tool name.
        translator_ctx = {**(translator_ctx or {}), "managed_search_chat_tools": True}
    stream_start = await prepare_stream_response_start(
        ctx,
        upstream_resp,
        ch,
        dynamic_map=dynamic_map,
        connect_ms=connect_ms,
        deadline_ts=deadline_ts,
        first_byte_timeout=first_byte_timeout,
        idle_timeout=idle_timeout,
        ingress_protocol=ingress_protocol,
        timing=timing,
        round_timeouts=round_timeouts,
        translator_ctx=translator_ctx,
        partial_state=cancel_state,
    )
    if stream_start.error is not None:
        return timing.apply_to(stream_start.error) if timing is not None else stream_start.error

    aiter = stream_start.aiter
    tracker = stream_start.tracker
    builder = stream_start.builder
    stream_translator = stream_start.stream_translator
    first_downstream_chunks = stream_start.first_downstream_chunks
    first_byte_ms = stream_start.first_byte_ms
    resp_headers = stream_start.response_headers
    upstream_status = int(stream_start.upstream_status or upstream_resp.status_code)
    ch_proto = getattr(ch, "protocol", "anthropic")
    if ch_proto == "anthropic":
        from .anthropic import continuation as claude_continuation
        await asyncio.to_thread(claude_continuation.observe, ch, body or {}, tracker.get_full_response(),
                                principal=api_key_name or "", model=resolved_model, complete=False)

    # 3. 通过检查 → 开始向下游发 ★
    state: dict = {"finalized": False}
    # In-process trusted classification for managed-search projection. Never
    # infer a vendor/status from an arbitrary provider's numeric error code.
    workbuddy_stream_error: dict = {}
    stream_resources_closed = False
    terminal_slot_released = False

    async def _close_stream_resources() -> None:
        nonlocal stream_resources_closed
        if stream_resources_closed:
            return
        if ch_proto == "anthropic":
            if cc_wire is not None:
                # An EOF can still leave an actual resumption token. Remember
                # its prompt only; it does not certify a successful predecessor.
                await await_ws_owned(asyncio.to_thread(cc_isolation.observe, cc_wire, upstream_resp.headers,
                                                       builder.state.metadata))
            from .anthropic import continuation as claude_continuation
            await await_ws_owned(asyncio.to_thread(
                claude_continuation.observe, ch, body or {}, tracker.get_full_response(),
                principal=api_key_name or "", model=resolved_model, complete=False,
            ))
        await _safe_exit(ctx)
        await _close_proxy_client(proxy_client)
        stream_resources_closed = True

    def _release_terminal_slot_once() -> None:
        nonlocal terminal_slot_released
        if terminal_slot_released or terminal_release is None:
            return
        terminal_slot_released = True
        try:
            terminal_release()
        except Exception:
            pass

    async def _close_terminal_resources_and_release() -> None:
        try:
            await _close_stream_resources()
        finally:
            _release_terminal_slot_once()

    def _responses_terminal_received() -> bool:
        """Responses 的显式终态就是 I/O 边界，不再额外等待 HTTP EOF。

        部分兼容上游会在 response.completed/failed/incomplete 后保持连接；继续
        等 EOF 会长期占用共享连接池，而且客户端收到终态后断开还会把正常请求
        带进 cancellation 收尾路径。
        """
        return (
            ch_proto in ("openai-responses", "gemini")
            and bool(getattr(tracker, "saw_stream_end", False))
        )

    def _responses_terminal_error_received() -> bool:
        return (
            _responses_terminal_received()
            and bool(getattr(tracker, "saw_stream_error", False))
        )

    def _chat_done_received() -> bool:
        return ch_proto == "openai-chat" and bool(getattr(tracker, "done_received", False))

    def _explicit_terminal_received() -> bool:
        # Chat finish_reason can precede a separate usage frame: wait for DONE.
        return (
            _responses_terminal_received()
            or _chat_done_received()
            or (ch_proto == "anthropic" and bool(getattr(tracker, "saw_stream_end", False)))
        )

    async def _finish_stream_timing(outcome: str, error_detail: str | None = None):
        if timing is None:
            return None
        if opened_response is not None:
            return await finalize_opened_http_response(
                opened_response,
                outcome,
                error_detail,
            )
        return timing.finish(outcome, error_detail)

    async def _persist_stream_retry_attempt(snapshot, outcome: str, error_detail: str | None = None):
        if snapshot is None or retry_attempt_id is None:
            return
        await asyncio.shield(asyncio.to_thread(
            log_db.update_retry_attempt,
            retry_attempt_id,
            final_round_id=snapshot.round_id,
            connect_ms=snapshot.connect_ms,
            first_byte_ms=snapshot.first_byte_ms,
            idle_ms=snapshot.idle_ms,
            attempt_elapsed_ms=_elapsed_ms(attempt_start_monotonic),
            request_upload_ms=snapshot.request_upload_ms,
            response_headers_wait_ms=snapshot.response_headers_wait_ms,
            response_body_first_byte_wait_ms=snapshot.response_body_first_byte_wait_ms,
            total_ms=snapshot.total_ms,
            ended_at=time.time(),
            outcome=outcome,
            error_detail=(error_detail or "")[:4000] if error_detail else None,
            proxy_name=proxy_name,
            bytes_up=_proxy_byte_snapshot(proxy_bytes)[0],
            bytes_down=_proxy_byte_snapshot(proxy_bytes)[1],
            settle=False,
        ))

    async def _persist_stream_retry(outcome: str, error_detail: str | None = None):
        snapshot = await _finish_stream_timing(outcome, error_detail)
        await _persist_stream_retry_attempt(snapshot, outcome, error_detail)
        return snapshot

    async def _finalize_success():
        if state["finalized"]:
            return
        request_elapsed_ms = _elapsed_ms(start_monotonic)
        timing_preview = timing.snapshot(terminal=True) if timing is not None else None
        round_total_ms = timing_preview.total_ms if timing_preview is not None else None

        if trial is not None and (trial.provider != "openai" or getattr(tracker, "saw_completed", False)):
            quota_recovery.successful(trial, channel_state.effect_key(ch), resolved_model)
        finalize_policy.apply_success_health_effects(
            finalize_policy.success_plan(
                cache_reasoning_replay=(
                    getattr(ch, "protocol", "anthropic") in ("openai-responses", "gemini")
                    and hasattr(builder, "to_full_json")
                )
            ),
            scorer=scorer,
            cooldown=cooldown,
            channel_key=channel_state.effect_key(ch),
            model=resolved_model,
            connect_ms=connect_ms,
            first_byte_ms=first_byte_ms,
            total_ms=round_total_ms,
        )

        upstream_protocol = getattr(ch, "protocol", "anthropic")
        if upstream_protocol == "anthropic":
            if cc_wire is not None:
                await asyncio.to_thread(cc_isolation.observe, cc_wire, upstream_resp.headers,
                                        builder.state.metadata, success=True)
            from .anthropic import continuation as claude_continuation
            await asyncio.to_thread(claude_continuation.observe, ch, body or {}, tracker.get_full_response(),
                                    principal=api_key_name or "", model=resolved_model, complete=True)
        if upstream_protocol == "openai-chat" and hasattr(builder, "get_assistant"):
            _maybe_cache_deepseek_reasoning(ch, resolved_model, {
                "model": resolved_model,
                "choices": [{"message": builder.get_assistant()}],
            })
        if upstream_protocol in ("openai-responses", "gemini") and hasattr(builder, "to_full_json"):
            try:
                native_response_obj = builder.to_full_json(fallback_model=resolved_model)
                compaction_owner.persist_observed_safe(
                    ch, body, native_response_obj, path="http_sse_stream_finalize",
                )
                _maybe_cache_deepseek_reasoning(ch, resolved_model, native_response_obj)
                _maybe_cache_codex_reasoning_replay(translator_ctx, native_response_obj)
                if ingress_protocol == "responses" and upstream_protocol == "openai-responses" and not (getattr(ch, "custom_backend", "") == "agy-acp-cli"):
                    _maybe_save_native_responses_store(
                        native_response_obj,
                        body=body,
                        api_key_name=api_key_name,
                        channel_key=channel_state.effect_key(ch),
                        model=resolved_model,
                    )
            except Exception:
                pass

        # 亲和写入：按 ingress 走对应家族的 fingerprint_write。
        # 4 种组合都覆盖：anthropic / 同协议 chat-chat / 同协议 resp-resp /
        # 跨变体 resp→chat / 跨变体 chat→resp。跨变体用对应 translator 累积的
        # 下游形状做 fingerprint_write，保证与下次请求的 fingerprint_query 同形。
        ch_proto = getattr(ch, "protocol", "anthropic")
        fp_write: Optional[str] = None
        if ingress_protocol == "anthropic":
            if ch_proto in ("openai-chat", "openai-responses", "gemini") and stream_translator is not None:
                try:
                    assistant_msg = getattr(stream_translator, "get_downstream_anthropic_assistant")()
                except Exception:
                    assistant_msg = {"role": "assistant", "content": []}
            else:
                assistant_msg = builder.get_assistant()
            fp_write = fingerprint.fingerprint_write(
                api_key_name or "", client_ip or "", messages, assistant_msg,
            )
        elif ingress_protocol == "chat" and ch_proto == "anthropic":
            try:
                assistant_msg = (getattr(stream_translator, "get_downstream_chat_assistant")()
                                 if stream_translator else {"role": "assistant", "content": None})
            except Exception:
                assistant_msg = {"role": "assistant", "content": None}
            fp_write = fingerprint.fingerprint_write_chat(
                api_key_name or "", client_ip or "",
                (body or {}).get("messages") or [], assistant_msg,
            )
        elif ingress_protocol == "chat" and ch_proto == "openai-chat":
            assistant_msg = builder.get_assistant()
            fp_write = fingerprint.fingerprint_write_chat(
                api_key_name or "", client_ip or "",
                (body or {}).get("messages") or [], assistant_msg,
            )
        elif ingress_protocol == "chat" and ch_proto in ("openai-responses", "gemini"):
            # stream_r2c translator 累积的下游 chat assistant 形状
            try:
                assistant_msg = (getattr(stream_translator, "get_downstream_chat_assistant")()
                                 if stream_translator else {"role": "assistant", "content": None})
            except Exception:
                assistant_msg = {"role": "assistant", "content": None}
            fp_write = fingerprint.fingerprint_write_chat(
                api_key_name or "", client_ip or "",
                (body or {}).get("messages") or [], assistant_msg,
            )
        elif ingress_protocol == "responses" and ch_proto == "anthropic":
            try:
                output_items = (getattr(stream_translator, "get_downstream_responses_output")()
                                if stream_translator else [])
            except Exception:
                output_items = []
            cur_input = _responses_current_input_items(body or {})
            fp_write = fingerprint.fingerprint_write_responses(
                api_key_name or "", client_ip or "", cur_input, output_items,
            )
        elif ingress_protocol == "responses" and ch_proto in ("openai-responses", "gemini"):
            # builder 是 ResponsesSSEAssistantBuilder
            output_items = builder.get_output_items() if hasattr(builder, "get_output_items") else []
            cur_input = _responses_current_input_items(body or {})
            fp_write = fingerprint.fingerprint_write_responses(
                api_key_name or "", client_ip or "", cur_input, output_items,
            )
        elif ingress_protocol == "responses" and ch_proto == "openai-chat":
            # stream_c2r translator._collect_output_items() 给出翻译后的下游 output items
            try:
                output_items = getattr(stream_translator, "_collect_output_items")() if stream_translator else []
            except Exception:
                output_items = []
            cur_input = _responses_current_input_items(body or {})
            fp_write = fingerprint.fingerprint_write_responses(
                api_key_name or "", client_ip or "", cur_input, output_items,
            )
        prompt_cache_key = _openai_prompt_cache_key_from_body(ingress_protocol, body)
        if fp_query:
            affinity.upsert(
                fp_query, channel_state.effect_key(ch), resolved_model,
                prompt_cache_key=prompt_cache_key,
            )
        if fp_write:
            affinity.upsert(
                fp_write, channel_state.effect_key(ch), resolved_model,
                prompt_cache_key=prompt_cache_key,
            )
        # 同步更新 client-level soft affinity
        if client_key:
            affinity.client_upsert(
                client_key, channel_state.effect_key(ch), resolved_model,
            )

        # shield：客户端断开导致的 CancelledError 不应中断 DB 写入，否则
        # 日志会残留 pending。(参见 _finalize_client_cancelled 早退守卫)
        timing_snapshot = await _persist_stream_retry("success")
        await asyncio.shield(asyncio.to_thread(
            log_db.finish_success,
            request_id, ch.key, ch.type, resolved_model,
            input_tokens=tracker.usage["input_tokens"],
            output_tokens=tracker.usage["output_tokens"],
            cache_creation_tokens=tracker.usage["cache_creation"],
            cache_read_tokens=tracker.usage["cache_read"],
            connect_ms=connect_ms, first_token_ms=first_byte_ms,
            idle_ms=(timing_snapshot.idle_ms if timing_snapshot is not None else None),
            total_ms=(timing_snapshot.total_ms if timing_snapshot is not None else None),
            final_round_id=(timing_snapshot.round_id if timing_snapshot is not None else None),
            request_elapsed_ms=request_elapsed_ms,
            retry_count=retry_count_so_far, affinity_hit=affinity_hit,
            http_header_model=model_reroute.header_model(getattr(upstream_resp, "headers", None)),
            response_body=tracker.get_full_response(),
            http_status=upstream_status,
            usage_observed=tracker.usage_observed,
            upstream_protocol=getattr(ch, "protocol", "anthropic"),
            proxy_name=proxy_name,
            proxy_bytes_up=_proxy_byte_snapshot(proxy_bytes)[0],
            proxy_bytes_down=_proxy_byte_snapshot(proxy_bytes)[1],
            **_timing_stage_kwargs(timing, terminal=True),
        ))
        state["finalized"] = True

    def _workbuddy_stream_rejection():
        if not getattr(tracker, "saw_stream_error", False):
            return None
        return workbuddy_request_rejection(
            ch, http_status=upstream_status, translator_ctx=translator_ctx,
        )

    def _qoder_stream_mapping():
        if getattr(ch, "provider", "") != "qoder":
            return None
        return getattr((translator_ctx or {}).get("qoder_stream"), "error_mapping", None)

    def _terminal_details(outcome, message, code=None):
        # The persisted terminal facts, when present, are the classification of record.
        terminal = state.get("terminal_error")
        if terminal is not None:
            outcome, message, status, terminal_code = terminal
            code = terminal_code or code
        else:
            status = upstream_status
        return _committed_stream_failure_details(
            ch, outcome, message, http_status=status, code=code,
            translator_ctx=translator_ctx, full_response_text=tracker.get_full_response(),
        )

    def _public_sse_error(protocol, err_type, message, *, code=None, outcome=None):
        outcome = outcome or ("timeout" if err_type == "timeout_error" else "request_invalid" if err_type == "invalid_request_error" else "transport_error")
        details = _terminal_details(outcome, message, code)
        if getattr(ch, "provider", "") == "antigravity":
            _, signal = _antigravity_error_evidence(AttemptResult(
                outcome=outcome, http_status=upstream_status, translator_ctx=translator_ctx,
            ))
            message = safe_error_message(signal)
            code = signal["public_code"]
        return _sse_error_for_ingress(protocol, err_type, message, code=code, details=details)

    def _workbuddy_responses_error(chunks):
        if getattr(ch, "provider", "") == "antigravity":
            # Only the outgoing terminal is sanitized. Tracker/DB retain the
            # original response, and no stream that has committed is replayed.
            _, signal = _antigravity_error_evidence(AttemptResult(outcome="stream_upstream_error", http_status=upstream_status, translator_ctx=translator_ctx))
            public_error = {"type": "api_error", "code": signal["public_code"],
                            "message": safe_error_message(signal),
                            "details": _terminal_details("stream_upstream_error", safe_error_message(signal))}
            tail, blocks = upstream.split_sse_events(b"".join(chunks))
            output = []
            for block in blocks:
                event, data = upstream.parse_sse_event_bytes(block)
                if not isinstance(data, dict):
                    output.append(block + b"\n\n")
                    continue
                response = data.get("response")
                if isinstance(response, dict) and isinstance(response.get("error"), dict):
                    response = {**response, "error": public_error}
                    metadata = response.get("provider_metadata")
                    if isinstance(metadata, dict) and isinstance(metadata.get("gemini"), dict):
                        response["provider_metadata"] = {**metadata, "gemini": {
                            "error": signal["diagnostic"],
                        }}
                    data = {**data, "response": response}
                elif isinstance(data.get("error"), dict) or event == "error":
                    data = {"type": "error", "error": public_error}
                else:
                    output.append(block + b"\n\n")
                    continue
                output.append((f"event: {event}\n" if event else "").encode() + b"data: " +
                              json.dumps(data, ensure_ascii=False).encode() + b"\n\n")
            return [*output, *([tail] if tail else [])]
        mapped = _qoder_stream_mapping()
        if mapped is not None:
            error = mapped["error"]
            return [_public_sse_error(ingress_protocol, error["type"], error["message"], code=error.get("code"))]
        if ingress_protocol != "responses" or not workbuddy_stream_error:
            return chunks
        error = workbuddy_stream_error["error"]
        canonical = _public_sse_error(
            ingress_protocol, error["type"], error["message"], code=error["code"],
        )
        # Preserve visible output/item closures, but replace the FIRST mapped
        # terminal. Consumers may stop there; an extra error after response.failed
        # is too late to preserve the vendor's request/account classification.
        tail, blocks = upstream.split_sse_events(b"".join(chunks))
        prefix = []
        for block in blocks:
            event, data = upstream.parse_sse_event_bytes(block)
            kind = (data or {}).get("type") or event
            if kind == "response.failed" and isinstance((data or {}).get("response"), dict):
                # Keep partial output/usage and the original sequence number.
                # This provider-local trusted error bypasses only the generic
                # business-code mapping, not other vendors' Responses mapping.
                data = {**data, "response": {**data["response"], "error": {
                    **error, "details": _terminal_details(
                        "request_invalid" if workbuddy_stream_error.get("http_status") == 400 else "account_restricted",
                        error["message"], error["code"],
                    ),
                }}}
                return [*prefix, b"event: response.failed\ndata: " +
                        json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode() + b"\n\n"]
            if kind in {"error", "response.incomplete", "response.completed"}:
                return [*prefix, canonical]
            prefix.append(block + b"\n\n")
        return [*prefix, *([tail] if tail else []), canonical]

    async def _emit_error_and_finalize(err_type: str, message: str, outcome: str):
        if state["finalized"]:
            return
        # Includes cancellation after observing a vendor rejection. An HTTP 200
        # SSE transport must not turn this request fault into a health failure.
        rejection = _workbuddy_stream_rejection()
        generation_failure = antigravity_request_failure(
            ch, http_status=upstream_status, translator_ctx=translator_ctx,
        )
        terminal_code = None
        if rejection is not None:
            outcome, message, terminal_code = "request_invalid", rejection[1], rejection[0]
        elif generation_failure is not None:
            outcome, message, terminal_code = "request_invalid", generation_failure[1], generation_failure[0]
        mapped = _qoder_stream_mapping()
        terminal_status = upstream_status
        if mapped is not None:
            terminal_status = mapped["status"]
            message = mapped["error"]["message"]
            terminal_code = mapped["error"].get("code")
            outcome = ("request_invalid" if terminal_status == 400 else
                       "quota_exhausted" if terminal_status == 429 else "stream_upstream_error")
        request_elapsed_ms = _elapsed_ms(start_monotonic)

        # 已发首包的普通上游错误视为本次渠道失败；但上下文/请求级错误
        # 不是渠道健康问题，即使在流中途才被上游明确揭示，也按 runtime
        # request_invalid 语义处理，避免误伤渠道评分/冷却。
        failure_policy = "runtime" if outcome == "request_invalid" or mapped is not None else "post_commit_stream"
        quota_result = AttemptResult(outcome=outcome, error_detail=message,
                                     http_status=terminal_status, full_response_text=tracker.get_full_response(),
                                     translator_ctx=translator_ctx)
        quota_result = _request_invalid_result_if_needed(quota_result, ch)
        ag_frozen = False
        if getattr(ch, "provider", "") == "antigravity":
            _, signal = _antigravity_error_evidence(quota_result)
            ag_frozen = _freeze_antigravity_validation(ch, signal)
            if signal["classification"] == "service_disabled":
                ag_frozen = apply_antigravity_service_pause(ch, resolved_model, quota_result)
        if quota_result.outcome == "account_restricted":
            outcome, message, failure_policy = quota_result.outcome, quota_result.error_detail, "runtime"
            terminal_code = quota_result.error_code
        state["terminal_error"] = (
            outcome, message,
            400 if outcome == "request_invalid" else 403 if outcome == "account_restricted" else terminal_status,
            terminal_code,
        )
        if rejection is not None or quota_result.outcome == "account_restricted":
            workbuddy_stream_error.update(
                http_status=400 if rejection is not None else 403,
                error={"type": errors.ErrType.INVALID_REQUEST if rejection is not None else errors.ErrType.PERMISSION,
                       "code": rejection[0] if rejection is not None else quota_result.error_code,
                       "message": message},
            )
        capture_error_advice(quota_result, headers=getattr(upstream_resp, "headers", None),
                             codex=isinstance(ch, OpenAIOAuthChannel))
        codex_handled = (quota_recovery.failed(trial, ch, resolved_model, quota_result)
                         or _apply_codex_error_policy(ch, resolved_model, quota_result))
        plan = finalize_policy.error_plan(
            "connection_lifecycle" if codex_handled or ag_frozen else outcome,
            failure_policy=failure_policy,
            http_status=(400 if outcome == "request_invalid" else 403 if outcome == "account_restricted" else terminal_status),
        )
        finalize_policy.apply_error_health_effects(
            plan,
            scorer=scorer,
            cooldown=cooldown,
            channel_key=channel_state.effect_key(ch),
            model=resolved_model,
            error_detail=message,
            connect_ms=connect_ms,
        )

        timing_snapshot = await _persist_stream_retry(outcome, message)
        await asyncio.shield(asyncio.to_thread(
            log_db.finish_error,
            request_id, message, retry_count_so_far,
            final_channel_key=ch.key, final_channel_type=ch.type, final_model=resolved_model,
            connect_ms=connect_ms, first_token_ms=first_byte_ms,
            idle_ms=(timing_snapshot.idle_ms if timing_snapshot is not None else None),
            total_ms=(timing_snapshot.total_ms if timing_snapshot is not None else None),
            final_round_id=(timing_snapshot.round_id if timing_snapshot is not None else None),
            request_elapsed_ms=request_elapsed_ms,
            http_status=(400 if outcome == "request_invalid" else 403 if outcome == "account_restricted" else terminal_status),
            affinity_hit=affinity_hit,
            http_header_model=model_reroute.header_model(getattr(upstream_resp, "headers", None)),
            response_body=tracker.get_full_response(),
            usage=tracker.usage,
            usage_observed=tracker.usage_observed,
            upstream_protocol=getattr(ch, "protocol", "anthropic"),
            proxy_name=proxy_name,
            proxy_bytes_up=_proxy_byte_snapshot(proxy_bytes)[0],
            proxy_bytes_down=_proxy_byte_snapshot(proxy_bytes)[1],
            **_timing_stage_kwargs(timing, terminal=True),
        ))
        state["finalized"] = True

    async def _finalize_client_cancelled():
        """客户端断开：不计 cooldown/scorer，仅记日志便于审计。

        tracker.saw_stream_end=True 表示上游已送达收尾事件
        （anthropic message_stop / chat [DONE] or finish_reason / responses completed 等）。
        这种情况服务端视角已成功完成，client 只是没收完最后几帧就断，归 success。

        tracker.saw_stream_error=True 表示上游 stream 内已给出终态错误
        （event:error / response.failed / chat error chunk）。这种情况下若下游收到
        error 帧后立刻断开，不能再把 DB 误标成 "client disconnected"。
        """
        if state["finalized"]:
            return
        cancel_plan = finalize_policy.client_cancelled_plan(
            saw_stream_error=bool(getattr(tracker, "saw_stream_error", False)),
            saw_stream_end=bool(getattr(tracker, "saw_stream_end", False)),
        )
        if cancel_plan.terminal == "error":
            msg = getattr(tracker, "stream_error_message", None) or "upstream stream error"
            await _emit_error_and_finalize("api_error", msg, outcome="stream_upstream_error")
            return
        if cancel_plan.terminal == "success":
            await _finalize_success()
            return
        request_elapsed_ms = _elapsed_ms(start_monotonic)
        # The outer request record is the user-visible terminal truth.  Persist
        # it before the retry-chain bookkeeping: a disconnect can interrupt the
        # latter after it has been written, which otherwise leaves request_log
        # pending until the stale-record cleaner falsely calls it a crash.
        timing_snapshot = await _finish_stream_timing(
            "client_disconnected", "client disconnected",
        )
        await await_ws_owned(asyncio.to_thread(
            log_db.finish_error,
            request_id, "client disconnected", retry_count_so_far,
            final_channel_key=ch.key, final_channel_type=ch.type, final_model=resolved_model,
            connect_ms=connect_ms, first_token_ms=first_byte_ms,
            idle_ms=(timing_snapshot.idle_ms if timing_snapshot is not None else None),
            total_ms=(timing_snapshot.total_ms if timing_snapshot is not None else None),
            final_round_id=(timing_snapshot.round_id if timing_snapshot is not None else None),
            request_elapsed_ms=request_elapsed_ms,
            http_status=499, affinity_hit=affinity_hit,
            http_header_model=model_reroute.header_model(getattr(upstream_resp, "headers", None)),
            response_body=tracker.get_full_response(), status="cancelled",
            usage=tracker.usage,
            usage_observed=tracker.usage_observed,
            upstream_protocol=getattr(ch, "protocol", "anthropic"),
            proxy_name=proxy_name,
            proxy_bytes_up=_proxy_byte_snapshot(proxy_bytes)[0],
            proxy_bytes_down=_proxy_byte_snapshot(proxy_bytes)[1],
            **_timing_stage_kwargs(timing, terminal=True),
        ))
        state["finalized"] = True
        await _persist_stream_retry_attempt(
            timing_snapshot, "client_disconnected", "client disconnected",
        )

    async def _finalize_terminal_success() -> list[bytes]:
        """Persist success and release upstream resources before terminal output."""

        terminal_chunks: list[bytes] = []
        if stream_translator is not None:
            terminal_chunks = list(stream_translator.close())
        upstream.observe_downstream_error(tracker, terminal_chunks)
        async def settle_terminal() -> None:
            if getattr(tracker, "saw_stream_error", False):
                await _emit_error_and_finalize("api_error", tracker.stream_error_message or "response conversion failed", outcome="stream_upstream_error")
            else:
                await _finalize_success()
            await _close_terminal_resources_and_release()

        await await_ws_owned(settle_terminal())
        return terminal_chunks

    async def _finalize_terminal_error(err_type: str, message: str, outcome: str) -> None:
        """Persist an explicit stream error and release resources before output."""

        async def settle_terminal() -> None:
            await _emit_error_and_finalize(err_type, message, outcome)
            await _close_terminal_resources_and_release()

        await await_ws_owned(settle_terminal())

    async def stream_generator():
        """把首包 + 后续 chunk 转发给下游，同时在中途错误时用 SSE error event 收尾。"""
        if state["finalized"]:
            return
        try:
            # 首个实际下游 chunk 已在返回 StreamingResponse 前确定，确保
            # failover 锁定点等于“下游真的会收到字节”。
            if (
                getattr(tracker, "saw_stream_error", False)
                and getattr(tracker, "stream_error_code", None) == protocol_errors.CONTEXT_LENGTH_EXCEEDED_CODE
            ):
                msg = (
                    getattr(tracker, "stream_error_message", None)
                    or protocol_errors.responses_max_output_context_error_message()
                )
                await _finalize_terminal_error(
                    errors.ErrType.INVALID_REQUEST,
                    msg,
                    outcome="request_invalid",
                )
                yield _public_sse_error(
                    ingress_protocol,
                    errors.ErrType.INVALID_REQUEST,
                    msg,
                    code=protocol_errors.CONTEXT_LENGTH_EXCEEDED_CODE,
                )
                return

            if getattr(tracker, "saw_stream_error", False):
                msg = getattr(tracker, "stream_error_message", None) or "upstream stream error"
                await _finalize_terminal_error(
                    "api_error", msg, outcome="stream_upstream_error",
                )
                for out in _workbuddy_responses_error(first_downstream_chunks):
                    yield out
                return

            # Every explicit terminal frame is a valid client stop boundary,
            # including Chat DONE and Anthropic message_stop. Persist before
            # exposing it; the consumer need not pull again or wait for HTTP EOF.
            if _explicit_terminal_received():
                terminal_chunks = await _finalize_terminal_success()
                for out in first_downstream_chunks:
                    yield out
                for out in terminal_chunks:
                    yield out
                return

            for out in first_downstream_chunks:
                yield out

            # 后续 chunk，带 first-byte / idle / total 超时
            while True:
                step = await read_next_stream_step(
                    aiter=aiter,
                    channel=ch,
                    dynamic_map=dynamic_map,
                    tracker=tracker,
                    builder=builder,
                    stream_translator=stream_translator,
                    deadline_ts=deadline_ts,
                    start_time=start_time,
                    idle_timeout=idle_timeout,
                    timing=timing,
                    round_timeouts=round_timeouts,
                    translator_ctx=translator_ctx,
                    upstream_status=upstream_status,
                )
                if step.kind == "end":
                    break
                if step.kind == "error":
                    if step.err_type == "timeout_error":
                        err_type = errors.ErrType.TIMEOUT
                    elif step.err_type == "invalid_request_error" or step.outcome == "request_invalid":
                        err_type = errors.ErrType.INVALID_REQUEST
                    else:
                        err_type = errors.ErrType.API
                    msg = step.message or "stream error"
                    if _responses_terminal_error_received() or step.error_code is not None:
                        await _finalize_terminal_error(
                            err_type,
                            msg,
                            outcome=step.outcome or "transport_error",
                        )
                    else:
                        await await_ws_owned(_emit_error_and_finalize(
                            err_type,
                            msg,
                            outcome=step.outcome or "transport_error",
                        ))
                    yield _public_sse_error(
                        ingress_protocol,
                        err_type,
                        msg,
                        outcome=step.outcome,
                        code=step.error_code or (
                            protocol_errors.CONTEXT_LENGTH_EXCEEDED_CODE
                            if step.outcome == "request_invalid" and _is_context_length_exceeded_error(msg)
                            else None
                        ),
                    )
                    return
                if step.kind == "blacklist":
                    msg = step.message or "blacklist"
                    await await_ws_owned(_emit_error_and_finalize(
                        errors.ErrType.API,
                        msg,
                        outcome="blacklist_hit",
                    ))
                    yield _public_sse_error(ingress_protocol, errors.ErrType.API, msg)
                    return

                # Error frames also let the client stop immediately. Preserve
                # their payload, but complete accounting before exposing them.
                if getattr(tracker, "saw_stream_error", False):
                    msg = getattr(tracker, "stream_error_message", None) or "upstream stream error"
                    await _finalize_terminal_error(
                        "api_error", msg, outcome="stream_upstream_error",
                    )
                    for out in _workbuddy_responses_error(step.downstream_chunks):
                        yield out
                    return

                if _explicit_terminal_received():
                    terminal_chunks = await _finalize_terminal_success()
                    for out in step.downstream_chunks:
                        yield out
                    for out in terminal_chunks:
                        yield out
                    return

                for out in step.downstream_chunks:
                    yield out

            if not getattr(tracker, "saw_stream_end", False):
                # A transport EOF after visible output cannot be retried without
                # duplicating client-visible text, but it is still not success.
                # Surface a stream error and keep the request/channel logs honest
                # instead of fabricating finish_reason=stop.
                msg = "upstream stream ended without a terminal response event; response may be incomplete"
                await await_ws_owned(_emit_error_and_finalize(
                    errors.ErrType.API,
                    msg,
                    outcome="stream_truncated",
                ))
                yield _public_sse_error(ingress_protocol, errors.ErrType.API, msg, outcome="stream_truncated")
                return

            # 上游已正常收尾 → 先让 translator 生成终态帧/完成内部副作用，
            # 再落库 success，最后 yield 终态帧。这样 close()/Store 阶段若异常，
            # 不会先把日志标成成功；而 success 已落库后客户端在终态帧期间断开，
            # state["finalized"] 也会避免误标成 client disconnected。
            terminal_chunks = await _finalize_terminal_success()
            for out in terminal_chunks:
                yield out
        except asyncio.CancelledError:
            # 客户端断开（或上层取消）：不归咎上游，不记 cooldown/scorer。
            # 独立 terminal task 必须先完成持久化，再向上重新抛取消。
            await await_ws_owned(_finalize_client_cancelled())
            raise
        except GeneratorExit:
            # StreamingResponse/ASGI 主动 aclose async generator 时可能使用
            # GeneratorExit 而不是 CancelledError，语义同样是下游结束消费。
            await await_ws_owned(_finalize_client_cancelled())
            raise
        except BaseException as exc:
            await await_ws_owned(_emit_error_and_finalize(
                "api_error", f"stream error: {exception_text(exc)}",
                outcome=connection_lifecycle_outcome(
                    exc,
                    http_status=upstream_status,
                    http_phase="response_body",
                ) or "transport_error",
            ))
            raise
        finally:
            await await_ws_owned(_close_stream_resources())

    sresp = StreamingResponse(
        stream_generator(),
        status_code=upstream_status,
        headers=resp_headers,
        media_type=upstream_resp.headers.get("content-type", "text/event-stream"),
    )

    if getattr(ch, "provider", None) == "workbuddy":
        sresp._parrot_workbuddy_stream_error = workbuddy_stream_error

    result = AttemptResult(
        outcome="success", success=True, stream_started=True,
        response=sresp, http_status=upstream_status,
        connect_ms=connect_ms, first_byte_ms=first_byte_ms,
        proxy_name=proxy_name,
        proxy_bytes_up=_proxy_byte_snapshot(proxy_bytes)[0],
        proxy_bytes_down=_proxy_byte_snapshot(proxy_bytes)[1],
    )
    if timing is not None:
        timing.apply_to(result, terminal=False)

    async def abort_before_response_handoff() -> None:
        try:
            await _finalize_client_cancelled()
        finally:
            await _close_stream_resources()

    return _set_pending_stream_owner(result, abort_before_response_handoff)
