"""API 渠道探测。

两个用途：
  1. TG Bot "测试模型" 面板：验证渠道是否可用（单次调用，带进度更新）
  2. 后台 cooldown_probe_loop：对处于 cooldown 的 (ch, model) 做探测，成功即解除

⚠ OAuth 渠道**不做探测**（避免消耗配额 + 触发风控）。
OAuth 的恢复由 `quota_monitor_once` 负责（通过用量判断 < 95% 后解禁）。
"""

from __future__ import annotations

from src import safe_diagnostics

import asyncio
import json
import re
import time
from datetime import datetime, timezone, timedelta
from typing import Awaitable, Callable, Optional

import httpx

from . import channel_state, config, cooldown, network, quota_errors
from .channel import registry
from .channel.base import Channel
from .protocols.runtime import exception_text
from .protocols.terminal import non_stream_terminal_error
from .proxy.routing_types import provider_for_channel


ProgressCallback = Callable[[str], Awaitable[None]]

# 智谱 429 错误消息中的重置时间格式
_RESET_AT_RE = re.compile(
    r"reset\s+at\s+(\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2})",
    re.IGNORECASE,
)

# 智谱 5h / 7d 窗口名到 timedelta 的映射
_WINDOW_MAP = {
    "5 hour": timedelta(hours=5),
    "5h": timedelta(hours=5),
    "7 day": timedelta(days=7),
    "7d": timedelta(days=7),
    "24 hour": timedelta(hours=24),
    "24h": timedelta(hours=24),
}

_WINDOW_NAME_RE = re.compile(
    r"Usage limit reached for\s+(5 hour|5h|7 day|7d|24 hour|24h)\.",
    re.IGNORECASE,
)


def _parse_429_reset_time(reason: str) -> Optional[int]:
    """从 429 错误消息中尝试解析重置时间。

    支持两种格式：
    1. 绝对时间: "Your limit will reset at 2026-04-20 22:43:35"
       → 返回对应 UTC+8 的毫秒时间戳
    2. 相对窗口: "Usage limit reached for 5 hour."
       → 返回 now + 窗口时长的毫秒时间戳
    """
    # 1. 尝试绝对时间
    m = _RESET_AT_RE.search(reason)
    if m:
        try:
            dt = datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S")
            # 智谱返回的是北京时间
            from datetime import timezone, timedelta
            bjt = timezone(timedelta(hours=8))
            dt = dt.replace(tzinfo=bjt)
            return int(dt.timestamp() * 1000)
        except Exception:
            pass

    # 2. 尝试相对窗口
    m = _WINDOW_NAME_RE.search(reason)
    if m:
        window = _WINDOW_MAP.get(m.group(1).lower())
        if window:
            return int((time.time() + window.total_seconds()) * 1000)

    return None


# ─── 单次 probe ──────────────────────────────────────────────────

def _probe_payload_for(ch: Channel, *, max_tokens: int, user_message: str) -> tuple[dict, str]:
    """按 ch.protocol 构造探测 body + 推导 ingress_protocol。

    返回的 body 直接喂给 ch.build_upstream_request(body, model, ingress_protocol=...)，
    同协议透传路径会把它原样（白名单过滤后）发给上游。
    """
    proto = getattr(ch, "protocol", "anthropic")
    if proto in ("openai-responses", "gemini"):
        body = {
            "model": "",
            "input": user_message,
            "max_output_tokens": max_tokens,
            "stream": False,
        }
        return body, "responses"
    if proto == "openai-chat":
        body = {
            "model": "",
            "messages": [{"role": "user", "content": user_message}],
            "max_tokens": max_tokens,
            "temperature": 0,
            "stream": False,
        }
        return body, "chat"
    # anthropic（默认）
    body = {
        "model": "",
        "max_tokens": max_tokens,
        "temperature": 0,
        "stream": False,
        "messages": [{"role": "user", "content": user_message}],
    }
    return body, "anthropic"


@safe_diagnostics.diagnose("channels", "probe", "request", emit=False)
async def probe_channel_model(
    ch: Channel, model: str, timeout_s: Optional[float] = None,
) -> tuple[bool, int, Optional[str]]:
    """对 (channel, model) 做一次探测请求。

    返回 (ok, elapsed_ms, reason)。reason 仅在失败时有值。
    - 仅支持 ApiChannel（含 OpenAIApiChannel）；OAuthChannel 直接返回
      (False, 0, "oauth not probable")
    - 按 ch.protocol 自动构造 anthropic / openai-chat / openai-responses 三种 payload
    - 超时由 timeout_s 参数或 config.probe.timeoutSeconds 决定
    """
    if ch.type != "api":
        return False, 0, "oauth not probable"

    cfg = config.get()
    probe_cfg = cfg.get("probe") or {}
    timeout = float(timeout_s if timeout_s is not None else probe_cfg.get("timeoutSeconds", 60))
    max_tokens = int(probe_cfg.get("maxTokens", 50))
    user_message = str(probe_cfg.get("userMessage", "1+1=?"))

    body, ingress = _probe_payload_for(ch, max_tokens=max_tokens, user_message=user_message)
    body["model"] = model  # 会由 build_upstream_request 替换为 resolved_model
    proto = getattr(ch, "protocol", "anthropic")
    is_gemini = proto == "gemini"

    t0 = time.time()
    tried_auth_modes: set[str] = set()
    auth_mode_override: Optional[str] = None

    async with network.async_client(
        timeout=httpx.Timeout(timeout),
        proxy_channel=ch.key,
        proxy_model=model,
        proxy_provider=provider_for_channel(ch),
    ) as client:
        while True:
            attempt_body = (
                {**body, "_parrot_gemini_auth_mode": auth_mode_override}
                if auth_mode_override else body
            )
            try:
                upstream_req = await ch.build_upstream_request(attempt_body, model, ingress_protocol=ingress)
            except Exception as exc:
                safe_diagnostics.report(exc, provider="channels", operation="probe", stage="request_build")
                return False, 0, f"transform error: {exc}"

            used_auth_mode = str((upstream_req.translator_ctx or {}).get("gemini_auth_mode") or "")
            try:
                resp = await asyncio.wait_for(
                    client.post(
                        upstream_req.url,
                        headers=upstream_req.headers,
                        content=upstream_req.body,
                    ),
                    timeout=timeout,
                )
            except asyncio.TimeoutError as exc:
                safe_diagnostics.report(exc)
                return False, int((time.time() - t0) * 1000), f"timeout > {timeout}s"
            except httpx.ConnectTimeout as exc:
                safe_diagnostics.report(exc)
                return False, int((time.time() - t0) * 1000), f"connect timeout > {timeout}s"
            except httpx.ConnectError as exc:
                safe_diagnostics.report(exc)
                return False, int((time.time() - t0) * 1000), f"connect error: {exception_text(exc)}"
            except httpx.TimeoutException as exc:
                safe_diagnostics.report(exc)
                return False, int((time.time() - t0) * 1000), f"timeout: {exception_text(exc)}"
            except Exception as exc:
                safe_diagnostics.report(exc)
                return False, int((time.time() - t0) * 1000), f"transport: {exception_text(exc)}"

            if is_gemini:
                from .channel.gemini_api_channel import GeminiApiChannel
                if isinstance(ch, GeminiApiChannel):
                    if resp.status_code != 401 and used_auth_mode:
                        ch.remember_auth_mode(used_auth_mode)
                    elif resp.status_code == 401 and used_auth_mode:
                        tried_auth_modes.add(used_auth_mode)
                        nxt = ch.next_fallback_auth_mode(tried_auth_modes)
                        if nxt:
                            auth_mode_override = nxt
                            continue
            break

        elapsed_ms = int((time.time() - t0) * 1000)

        if resp.status_code != 200:
            error = RuntimeError("probe HTTP failure")
            error.status_code = resp.status_code
            safe_diagnostics.report(error)
            return False, elapsed_ms, f"HTTP {resp.status_code}: {resp.text[:200]}"

        try:
            obj = resp.json()
        except Exception as exc:
            safe_diagnostics.report(exc, stage="response")
            return False, elapsed_ms, f"non-JSON response: {resp.text[:200]}"

        if isinstance(obj, dict) and (
            obj.get("type") == "error" or isinstance(obj.get("error"), dict)
        ):
            error = RuntimeError("probe business failure")
            error.kind = "business"
            error.response_status = 200
            detail = obj.get("error") if isinstance(obj.get("error"), dict) else obj
            error.code = detail.get("code", "unrecognized")
            safe_diagnostics.report(error, stage="response")
            return False, elapsed_ms, f"upstream error: {json.dumps(obj.get('error', obj))[:200]}"

        # A health/info endpoint can also return HTTP 200 JSON. Recovery needs
        # a consumable model terminal, not just reachability. Reuse the runtime
        # check; empty text, tool calls and length/incomplete remain legitimate.
        check_obj = obj
        if is_gemini:
            from .providers import gemini_codec
            check_obj = gemini_codec.gemini_to_responses(obj, model=model)
        terminal_error = non_stream_terminal_error(
            check_obj, proto, allow_async=False,
        )
        if terminal_error:
            error = ValueError("probe response has no terminal")
            error.kind = "invalid_data"
            safe_diagnostics.report(error, stage="response")
            return False, elapsed_ms, terminal_error

        return True, elapsed_ms, None


# ─── 带进度的 probe（TG Bot 测试面板用） ──────────────────────────

async def probe_with_progress(
    ch: Channel, model: str,
    progress_cb: Optional[ProgressCallback] = None,
    timeout_s: Optional[float] = None,
    progress_interval: int = 10,
) -> tuple[bool, int, Optional[str]]:
    """同 probe_channel_model，但会周期性回调 progress_cb 报告"调用时长 > Xs..."。

    每 progress_interval 秒调用一次 progress_cb（若非 None）。
    """
    async def _ticker():
        """每 interval 秒报一次进度。"""
        sec = progress_interval
        while True:
            await asyncio.sleep(progress_interval)
            if progress_cb is not None:
                try:
                    await progress_cb(f"调用时长超过 {sec}s...")
                except Exception as exc:
                    print(f"[probe] progress_cb failed: {exc}")
            sec += progress_interval

    ticker_task = asyncio.create_task(_ticker()) if progress_cb is not None else None
    try:
        ok, elapsed, reason = await probe_channel_model(ch, model, timeout_s=timeout_s)
        return ok, elapsed, reason
    finally:
        if ticker_task is not None:
            ticker_task.cancel()
            try:
                await ticker_task
            except (asyncio.CancelledError, Exception):
                pass


# ─── 后台 cooldown 恢复 ───────────────────────────────────────────

async def recovery_run_once() -> int:
    """遍历所有冷却中的 (ch, model)，对 API 渠道做 probe，成功则清除。

    返回清除的条数。

    429 优化：解析错误消息中的重置时间，在那之前跳过 probe 避免刷屏。
    """
    cfg = config.get()
    recovery_cfg = cfg.get("cooldownRecovery") or {}
    if not recovery_cfg.get("enabled", True):
        return 0
    timeout_s = float(recovery_cfg.get("timeoutSeconds", 15))

    cleared = 0
    now_ms = int(time.time() * 1000)
    for entry in cooldown.active_entries():
        # Explicit long-lived quota cooldowns already carry an authoritative reset
        # time.  Do not turn the generic recovery loop into a 30-second quota poll.
        if quota_errors.active_quota_cooldown(entry, now_ms=now_ms):
            continue
        # An error rule that pauses until a known moment (in its steps or its
        # thresholds) owns the recovery time; ladder-only rules are probed as usual.
        if entry.get("rule_id"):
            from . import error_rules
            found = error_rules.find_rule(entry["rule_id"])
            if found is not None and any(s["mode"] != "ladder" for s in found.pause_steps()):
                continue

        ch = registry.get_channel(entry["channel_key"])
        if ch is None or ch.type != "api" or not ch.enabled:
            continue

        # 智谱 1311（套餐不含该模型）没有上游给出的放开时间，但也不会在冷却窗口内
        # 变化。若照常探测，恢复循环会每 30 秒打一次上游、每次都必然失败（实测半
        # 小时 73 次）。窗口到期后该条目自然离开 active_entries，届时由真实请求或
        # 下一轮探测验证，套餐放开即可自动恢复。
        if quota_errors.is_zhipu_channel(ch) and quota_errors.is_zhipu_plan_excluded_message(
                entry.get("last_error_message")):
            continue

        # 如果 cooldown_until 在未来且是 429 类型，尝试解析重置时间
        cu = entry.get("cooldown_until")
        if cu is not None and cu > now_ms:
            last_msg = entry.get("last_error_message", "")
            if "429" in last_msg or "rate" in last_msg.lower() or "limit" in last_msg.lower():
                reset_ms = _parse_429_reset_time(last_msg)
                if reset_ms is not None and reset_ms > now_ms:
                    # 还有较长时间才重置，跳过 probe
                    remain_min = (reset_ms - now_ms) / 60000
                    if remain_min > 5:
                        continue

        ok, elapsed_ms, reason = await probe_channel_model(ch, entry["model"], timeout_s=timeout_s)
        if ok:
            cooldown.clear(channel_state.effect_key(ch), entry["model"])
            cleared += 1
            print(f"[probe] cleared cooldown for {ch.key}:{entry['model']} ({elapsed_ms}ms)")
        else:
            # 429：解析重置时间并更新 cooldown_until
            if reason and "HTTP 429" in reason:
                reset_ms = _parse_429_reset_time(reason)
                if reset_ms is not None and reset_ms > now_ms:
                    remain_min = (reset_ms - now_ms) / 60000
                    bjt = timezone(timedelta(hours=8))
                    reset_str = datetime.fromtimestamp(reset_ms / 1000, tz=bjt).strftime("%H:%M:%S")
                    print(f"[probe] rate-limited {ch.key}:{entry['model']} — reset at {reset_str} (≈{remain_min:.0f}m)")
                    cooldown.record_error(
                        channel_state.effect_key(ch), entry["model"], reason,
                        cooldown_until=reset_ms,
                    )
                    continue

            # 其他失败：只打日志，不额外记 cooldown（本身就在 cooldown 中）。
            # 只打印失败类别（如 "HTTP 500"），上游正文不进日志。
            kind = (reason or "unknown").split(":", 1)[0][:40]
            print(f"[probe] recovery check still failing for {ch.key}:{entry['model']} ({kind}); "
                  "see management_failure diagnostics")
    return cleared


async def recovery_loop() -> None:
    """后台任务：每 intervalSeconds 触发一次 run_once。"""
    while True:
        try:
            cfg = config.get()
            recovery_cfg = cfg.get("cooldownRecovery") or {}
            if not recovery_cfg.get("enabled", True):
                await asyncio.sleep(30)
                continue
            interval = int(recovery_cfg.get("intervalSeconds", 30))
        except Exception:
            interval = 30
        from . import job_telemetry
        job_telemetry.scheduled("cooldownProbe", interval)
        await asyncio.sleep(interval)
        job_telemetry.started("cooldownProbe")
        probe_error = None
        try:
            await recovery_run_once()
        except Exception as exc:
            probe_error = type(exc).__name__
            print(f"[probe] recovery_run_once error: {exc}")
        job_telemetry.finished("cooldownProbe", ok=probe_error is None, error=probe_error,
                               next_delay_seconds=interval)
