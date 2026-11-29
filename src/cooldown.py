"""错误阶梯冷却：`(channel_key, model)` 独立计数。

阶梯默认 [1, 3, 5, 10, 15, 0] 分钟；`0` = 永久拉黑（cooldown_until = -1）。
连续失败 → 递进下一阶；普通请求成功会清理 grace/已到期错误，但不会提前解除仍生效的冷却。

内存 + StateStore snapshots 双层。init() 启动时从 StateStore snapshots 恢复。
"""

from __future__ import annotations

from src import notifications
from src.notifications import reporting
from src.notifications.events import Effect

import threading
import time
from types import SimpleNamespace
from typing import Optional

from . import channel_state, config, model_names, notifier, quota_errors, state_db


ACCOUNT_SCOPE = "__account__"
_INF = -1  # StateStore snapshots 中用 -1 表示永久

_lock = channel_state.mutation_lock
_entries: dict[tuple[str, str], dict] = {}  # (channel_key, model) -> state
_initialized = False


def init() -> None:
    global _initialized
    if _initialized:
        return
    rows = state_db.error_load_all()
    channel_cfg = {
        f"api:{entry.get('name')}": entry
        for entry in (config.get().get("channels") or [])
        if isinstance(entry, dict) and entry.get("name")
    }
    upgraded_quota = 0
    recovered_transport = 0
    with _lock:
        loaded_entries = {}
        for row in rows:
            channel_key = row["channel_key"]
            model = row["model"]
            message = row["last_error_message"]
            cooldown_until = row["cooldown_until"]

            # Upgrade an already-recorded Zhipu 1310 from the old one-minute
            # ladder cooldown to its still-future upstream reset time.  This is
            # scoped by the configured BigModel host and exact stored 429/code,
            # so ordinary rate limits and other providers remain untouched.
            entry = channel_cfg.get(channel_key) or {}
            if cooldown_until != _INF and str(message or "").lstrip().startswith("HTTP 429:"):
                reset_ms = quota_errors.zhipu_1310_reset_ms(
                    SimpleNamespace(
                        base_url=entry.get("baseUrl") or "",
                        provider=entry.get("provider") or "",
                    ),
                    http_status=429,
                    error_detail=message,
                )
                if reset_ms is None:
                    reset_ms = _usage_window_reset_ms(channel_key, message, entry)
                if reset_ms is not None and (
                    cooldown_until is None or int(cooldown_until) < reset_ms
                ):
                    cooldown_until = reset_ms
                    state_db.error_save(
                        channel_key,
                        model,
                        int(row["error_count"] or 0),
                        cooldown_until,
                        message,
                    )
                    upgraded_quota += 1

            # Older versions persisted OAuth network timeouts as permanent.
            # Only recognizable internal timeout diagnostics qualify; never
            # infer authentication, quota, operator or unknown errors as healthy.
            if (
                cooldown_until == _INF
                and channel_key.startswith("oauth:")
                and _legacy_transport_timeout(message)
            ):
                cooldown_until = _now_ms() + _transport_retry_minutes() * 60_000
                state_db.error_save(
                    channel_key, model, int(row["error_count"] or 0),
                    cooldown_until, message,
                )
                recovered_transport += 1

            key = (channel_key, model)
            loaded_entries[key] = {
                "error_count": int(row["error_count"] or 0),
                "cooldown_until": cooldown_until,
                "last_error_message": message,
                "rule_id": row.get("rule_id"),
                "last_error_at": row.get("last_error_at"),
                "revision": object(),
            }
        # Publish only after every required migration write succeeds.
        _entries.clear()
        _entries.update(loaded_entries)
    _initialized = True
    suffix = f"; upgraded {upgraded_quota} quota cooldown(s) to their reset time" if upgraded_quota else ""
    if recovered_transport:
        suffix += f"; scheduled finite retries for {recovered_transport} OAuth transport cooldown(s)"
    print(f"[cooldown] loaded {len(rows)} entries from StateStore snapshots{suffix}")


def _quota_channel(channel_key: str, entry: dict | None = None) -> SimpleNamespace:
    """Upstream identity the quota parsers check; OAuth keys carry their provider."""
    if channel_key.startswith("oauth:"):
        return SimpleNamespace(provider=channel_key.split(":")[1], base_url="")
    if entry is None:
        entry = next((item for item in config.get().get("channels") or []
                      if isinstance(item, dict) and f"api:{item.get('name')}" == channel_key), {})
    return SimpleNamespace(provider=entry.get("provider") or "", base_url=entry.get("baseUrl") or "")


def _usage_window_reset_ms(channel_key: str, message: str | None, entry: dict | None = None) -> int | None:
    """Upstream reset of an exhausted usage window (WorkBuddy 6004, Zhipu 1308/1316-1321), else None."""
    reset = quota_errors.workbuddy_usage_limit_reset_ms(channel_key, message)
    if reset is None and str(message or "").lstrip().startswith("HTTP 429:"):
        reset = quota_errors.zhipu_usage_window_reset_ms(
            _quota_channel(channel_key, entry), http_status=429, error_detail=message,
        )
    return reset


def _windows() -> list[int]:
    cfg = config.get()
    w = cfg.get("errorWindows") or [1, 3, 5, 10, 15, 0]
    return [int(x) for x in w]


def _transport_retry_minutes() -> int:
    """Use the configured finite ceiling, never a permanent transport ban."""
    return max((value for value in _windows() if value > 0), default=15)


def _legacy_transport_timeout(message: str | None) -> bool:
    # Persisted rows predate typed finalization hints. Fail closed on arbitrary
    # prose: accept only complete, recognized internal timeout diagnostics.
    if not isinstance(message, str):
        return False
    tokens = {
        "connection_timeout", "upload_timeout", "http_connect_timeout", "connect_timeout",
        "first_byte_timeout", "idle_timeout", "total_timeout",
        "pool_timeout", "write_timeout", "read_timeout", "transport_timeout",
    }
    return message in tokens or message in {
        f"{token} while opening upstream response" for token in tokens
    }


def _grace_count(channel_key: str) -> int:
    """OAuth 渠道的"宽容次数"：前 N 次失败不入冷却，只累计计数。

    避免单 OAuth 账号因偶发 timeout 就被冷却（导致所有 Claude 模型不可用）。
    第 N+1 次失败起按 errorWindows 阶梯。普通成功会清理 grace 计数；若已进入
    active cooldown，则保留到自然到期，避免在途成功提前重开渠道。
    API 渠道不启用 grace（失败第一次就进冷却）。
    """
    if channel_key.startswith("oauth:"):
        return int(config.get().get("oauthGraceCount", 3))
    return 0


def _now_ms() -> int:
    return int(time.time() * 1000)


def _model_keys(channel_key: str, model: str) -> list[tuple[str, str]]:
    provider = model_names.channel_provider(channel_key)
    if provider != "zhipu":
        return [(channel_key, model)] if (channel_key, model) in _entries else []
    identity = model_names.canonical_id(provider, model)
    return [key for key in _entries if key[0] == channel_key
            and model_names.canonical_id(provider, key[1]) == identity]


def _entry_key(channel_key: str, model: str) -> tuple[str, str]:
    keys = _model_keys(channel_key, model)
    if not keys:
        return channel_key, model_names.canonical_id(model_names.channel_provider(channel_key), model)
    def priority(key):
        state = _entries[key]
        until = state.get("cooldown_until")
        return (float("inf") if until == _INF else until or 0, state.get("error_count") or 0)
    return max(keys, key=priority)


def get_state(channel_key: str, model: str) -> Optional[dict]:
    """返回当前冷却状态。不判断是否过期，仅按内存结构返回。"""
    with _lock:
        channel_key = channel_state.resolve(channel_key)
        account = _entries.get((channel_key, ACCOUNT_SCOPE))
        state = account if account and _was_actively_blocked(account, _now_ms()) else _entries.get(_entry_key(channel_key, model))
        return _public_state(state) if state else None


def _public_state(state: dict) -> dict:
    return {key: value for key, value in state.items() if key not in {"revision", "last_error_at"}}


def get_exact_state(channel_key: str, model: str) -> Optional[dict]:
    """Read a model's own record, without the account-pause overlay."""
    with _lock:
        channel_key = channel_state.resolve(channel_key)
        state = _entries.get(_entry_key(channel_key, model))
        return dict(state) if state else None


def is_blocked(channel_key: str, model: str) -> bool:
    """(channel, model) 是否处于冷却中（永久或未过期的 cooldown_until）。"""
    with _lock:
        channel_key = channel_state.resolve(channel_key)
        state = get_state(channel_key, model)
    if not state:
        return False
    cd = state.get("cooldown_until")
    if cd is None:
        return False
    if cd == _INF:
        return True
    return cd > _now_ms()


def _ladder_min_interval_ms() -> int:
    try:
        return int(config.get().get("cooldownLadderMinIntervalSeconds", 30)) * 1000
    except Exception:
        return 30_000


def _permanent_min_age_ms() -> int:
    try:
        return int(config.get().get("cooldownPermanentMinAgeSeconds", 300)) * 1000
    except Exception:
        return 300_000


def record_error(channel_key: str, model: str, message: str | None = None,
               *, cooldown_until: int | None = None,
               transient_transport: bool = False,
               rule_id: str | None = None) -> dict:
    """记一次失败，按阶梯推进 cooldown_until。返回更新后的状态。

    防爆发式冷却三道闸（2026-04-21 新增）：
      1. 已处于冷却期（非永久）：不推进阶梯，仅更新 last_error_message 和 count
         → 客户端在冷却期内重试不会把阶梯打穿
      2. 距上次 ladder 推进 < cooldownLadderMinIntervalSeconds：不推进
         → 并发 in-flight 请求一批次失败不会连推多档
      3. 首次推进到永久档时，若 first_error_at 距今 < cooldownPermanentMinAgeSeconds：
         回退到倒数第二档（而非永久） → 短时爆发式失败不会变永久；
         真正持续故障（跨越 5 分钟仍失败）才会永久

    调用方显式传 `cooldown_until`（如 429 解析出 reset ms）时，绕过三道闸直接落盘。
    `transient_transport=True` 仅由内部结果分类传入：OAuth 自动永久档改用
    最大有限窗口；不覆盖显式期限或已有永久冻结，也不改变 API 渠道策略。

    若本次推进让该 (channel, model) **首次进入永久冷却**，触发"channel_permanent"事件通知。
    """
    # Attempt identities are opaque generation keys; reset parsers need the
    # public channel key to recognize the provider.
    usage_reset = _usage_window_reset_ms(channel_state.resolve(channel_key), message)
    if usage_reset is not None and (
        cooldown_until is None or (cooldown_until != _INF and cooldown_until < usage_reset)
    ):
        cooldown_until = usage_reset
    windows = _windows()
    ladder_min_interval = _ladder_min_interval_ms()
    permanent_min_age = _permanent_min_age_ms()
    explicit_cooldown = cooldown_until
    just_became_permanent = False
    now = _now_ms()

    with _lock:
        if channel_state.is_deleted(channel_key):
            return {}
        channel_key = channel_state.resolve(channel_key)
        if channel_state.is_deleted(channel_key):
            return {}
        model = _entry_key(channel_key, model)[1]
        grace = _grace_count(channel_key)
        existing = _entries.get((channel_key, model))
        state = dict(existing) if existing is not None else {
            "error_count": 0,
            "cooldown_until": None,
            "last_error_message": None,
            "first_error_at": None,
            "last_advance_at": 0,
        }
        prev_cd = state.get("cooldown_until")
        prev_count = int(state.get("error_count", 0))
        new_count = prev_count + 1

        # first_error_at：第一次失败时落地，之后只在成功清零后重置（由 clear 负责）
        first_error_at = state.get("first_error_at") or now
        last_advance_at = int(state.get("last_advance_at") or 0)

        # 已处于冷却期（非永久）
        already_cooling = (prev_cd is not None
                          and prev_cd != _INF
                          and prev_cd > now
                          and explicit_cooldown is None)
        # 距上次推进太近
        too_soon = (explicit_cooldown is None
                    and last_advance_at > 0
                    and (now - last_advance_at) < ladder_min_interval)

        if explicit_cooldown is not None:
            # 显式指定（429 reset）：直接使用，算一次推进
            cooldown_until = explicit_cooldown
            last_advance_at = now
        elif transient_transport and prev_cd == _INF:
            # An in-flight network error cannot undo or relabel an existing
            # permanent/manual freeze. Legacy recovery happens only at init.
            cooldown_until = prev_cd
            message = state.get("last_error_message")
        elif already_cooling or too_soon:
            # 不推进阶梯，保留原 cooldown_until
            cooldown_until = prev_cd
        elif new_count <= grace:
            # 仍在宽容期：只累计 error_count，不进冷却（也不发通知）
            cooldown_until = None
        else:
            # 已超出宽容期：用扣除 grace 后的次数索引 errorWindows
            ladder_idx = min(new_count - 1 - grace, len(windows) - 1)
            minutes = windows[ladder_idx]
            if minutes == 0 and transient_transport and channel_key.startswith("oauth:"):
                minutes = _transport_retry_minutes()
            if minutes == 0:
                # 准备进永久：检查 first_error_at 年龄
                age_ms = now - first_error_at
                if age_ms < permanent_min_age:
                    # 时间窗不够长，回退到倒数第二档（若末位是 0 且只有这一档，用 15）
                    fallback_idx = len(windows) - 2 if len(windows) >= 2 else -1
                    fallback_min = windows[fallback_idx] if fallback_idx >= 0 else 0
                    if fallback_min <= 0:
                        fallback_min = 15  # 兜底
                    cooldown_until = now + fallback_min * 60 * 1000
                else:
                    cooldown_until = _INF
            else:
                cooldown_until = now + minutes * 60 * 1000
            last_advance_at = now

        # 检测"首次进入永久"
        if cooldown_until == _INF and prev_cd != _INF:
            just_became_permanent = True
        state["error_count"] = new_count
        state["cooldown_until"] = cooldown_until
        state["last_error_message"] = message
        state["first_error_at"] = first_error_at
        state["last_advance_at"] = last_advance_at
        state["rule_id"] = rule_id
        state["last_error_at"] = _now_ms()
        state["revision"] = object()
        # Persist before publishing the copied state, while holding the same
        # lock used by clear(). This makes record and clear linearisable and a
        # failed save cannot create a memory-only cooldown.
        with state_db.optional_write_timeout():
            state_db.error_save(channel_key, model, new_count, cooldown_until, message, rule_id=rule_id)
        _entries[(channel_key, model)] = state
        result = _public_state(state)
        notification_subject = notifications.subjects.channel(channel_key) if just_became_permanent else None

    if just_became_permanent:
        ek = notifier.escape_html
        notifications.channel_event("channel.model.frozen", channel_key, {"model": model, "count": new_count, "error_code": "repeated_upstream_failure"}, Effect("confirmed", "model_paused"), source="cooldown", scope_ref=model, subject=notification_subject)
    return result


def is_account_restriction(provider: str | None, entry: dict | None) -> bool:
    """Whether an ``ACCOUNT_SCOPE`` cooldown entry is WorkBuddy's 11140 restriction."""
    from .providers.workbuddy_errors import is_account_restriction_entry
    return is_account_restriction_entry(provider, entry)


def describe_account_pause(provider: str | None, entry: dict | None) -> dict | None:
    """Classify an ``ACCOUNT_SCOPE`` entry as vendor restriction vs. generic/rule pause."""
    if not isinstance(entry, dict):
        return None
    model = entry.get("model")
    if model is not None and model != ACCOUNT_SCOPE:
        return None
    if is_account_restriction(provider, entry):
        return {
            "kind": "accountRestriction",
            "rule_id": None,
            "rule_name": None,
            "category": None,
        }
    rule_id = entry.get("rule_id")
    rule_name: str | None = None
    category: str | None = None
    if rule_id:
        from . import error_rules
        found = error_rules.find_rule(str(rule_id))
        if found is not None:
            rule_name = str(found.rule.get("name") or "") or None
            category = str(found.category or "") or None
    return {
        "kind": "accountPause",
        "rule_id": str(rule_id) if rule_id else None,
        "rule_name": rule_name,
        "category": category,
    }


def _channel_provider_for_key(channel_key: str) -> str | None:
    if channel_key.startswith("oauth:"):
        parts = channel_key.split(":", 2)
        return parts[1] if len(parts) > 1 and parts[1] else None
    return None


def record_account_pause(channel_key: str, message: str, *, cooldown_until: int,
                         rule_id: str | None = None, extend: bool = False) -> dict:
    with _lock:
        resolved = channel_state.resolve(channel_key)
        provider = _channel_provider_for_key(resolved)
        current = get_state(channel_key, ACCOUNT_SCOPE)
        if current and _was_actively_blocked(current, _now_ms()):
            cur_is_restriction = is_account_restriction(provider, current)
            new_is_restriction = provider == "workbuddy" and not rule_id
            # Never downgrade an active WorkBuddy 11140 vendor restriction to an error-rule pause.
            if cur_is_restriction and not new_is_restriction:
                return current
            cur_until = current.get("cooldown_until")
            # Upgrading a rule pause to a 11140 restriction keeps the longer deadline.
            if new_is_restriction and not cur_is_restriction:
                if cur_until == _INF:
                    effective_until = cur_until
                elif isinstance(cur_until, (int, float)) and cur_until > cooldown_until:
                    effective_until = int(cur_until)
                else:
                    effective_until = cooldown_until
                return record_quota_pause(channel_key, ACCOUNT_SCOPE, message,
                                          cooldown_until=effective_until, rule_id=None)
            if (not extend or cur_until == _INF
                    or (isinstance(cur_until, (int, float)) and cur_until >= cooldown_until)):
                return current
        return record_quota_pause(channel_key, ACCOUNT_SCOPE, message,
                                  cooldown_until=cooldown_until, rule_id=rule_id)


def record_quota_pause(channel_key: str, model: str, message: str,
                       *, cooldown_until: int, rule_id: str | None = None) -> dict:
    """Persist a bounded quota pause without recording a request failure.

    Shares the existing scheduling/expiry state with cooldowns. Keep prior
    failure counts and ladder timestamps unchanged; no schema migration or
    guessed correction of historical counts is performed.
    """
    if cooldown_until <= _now_ms():
        raise ValueError("quota pause requires a future reset time")
    with _lock:
        if channel_state.is_deleted(channel_key):
            return {}
        channel_key = channel_state.resolve(channel_key)
        if channel_state.is_deleted(channel_key):
            return {}
        model = _entry_key(channel_key, model)[1]
        state = dict(_entries.get((channel_key, model)) or {
            "error_count": 0,
            "first_error_at": None,
            "last_advance_at": 0,
        })
        state["cooldown_until"] = cooldown_until
        state["last_error_message"] = message
        state["rule_id"] = rule_id
        state["last_error_at"] = _now_ms()
        state["revision"] = object()
        with state_db.optional_write_timeout():
            state_db.error_save(
                channel_key, model, int(state.get("error_count") or 0),
                cooldown_until, message, rule_id=rule_id,
            )
        _entries[(channel_key, model)] = state
        return _public_state(state)


def _was_actively_blocked(state: dict, now: int) -> bool:
    """判断 entry 当前是否真的处于"在冷却"（永久 / cooldown_until > now）。"""
    cd = state.get("cooldown_until")
    if cd is None:
        return False
    return cd == _INF or cd > now


def clear_on_success(channel_key: str, model: str) -> bool:
    """Silently clear non-blocking error state after an ordinary request success.

    A request that succeeds while a cooldown is still active was already in
    flight before that cooldown committed.  It is not proof that the rate or
    health incident recovered, so it must neither reopen the channel early nor
    emit ``channel_recovered``.  Grace-only and naturally expired entries are
    safe to remove; an explicit recovery probe or operator action must use
    :func:`clear` to override an active cooldown.

    Returns ``True`` only when an existing non-blocking entry was removed.
    """
    now = _now_ms()
    with _lock:
        if channel_state.is_deleted(channel_key):
            return False
        channel_key = channel_state.resolve(channel_key)
        if channel_state.is_deleted(channel_key):
            return False
        entry = get_state(channel_key, model)
        if entry is None or _was_actively_blocked(entry, now):
            return False
        subject = notifications.subjects.channel(channel_key)
        clear(channel_key, model, notify_recovered=False)
        for event_type in ("model.quota.blocked", "model.entitlement.blocked"):
            notifications.resolve_silently(event_type, subject, scope="model", scope_ref=model)
        return True


def clear(channel_key: str, model: Optional[str] = None, *,
          notify_recovered: bool = True,
          resolve_alias: bool = True) -> None:
    """清除冷却。model=None 清该 channel 下所有模型。

    对每个清除前真的在冷却的条目，默认触发 ``channel_recovered`` 事件。
    调用方若还要提交更高层状态（例如先清 cooldown 再持久化启用 OAuth 账号），
    可用 ``notify_recovered=False`` 抑制这个中间态通知，由最终提交点统一回执。
    """
    now = _now_ms()
    recovered: list[tuple[str, str, bool]] = []   # (ck, model, was_permanent)
    with _lock:
        # Attempt completion uses the default resolving path and must be gated.
        # Lifecycle maintenance passes resolve_alias=False after tombstoning so
        # it can still atomically delete the retired generation's logical rows.
        if resolve_alias and channel_state.is_deleted(channel_key):
            return
        if resolve_alias:
            channel_key = channel_state.resolve(channel_key)
        if model is None:
            keys = [k for k in _entries if k[0] == channel_key]
        else:
            keys = _model_keys(channel_key, model)
        for k in keys:
            entry = _entries.get(k)
            if entry and _was_actively_blocked(entry, now):
                was_perm = entry.get("cooldown_until") == _INF
                recovered.append((notifications.subjects.channel(k[0]), k[1], was_perm))
        # Persistent deletion is the commit point. If it fails, leave every
        # in-memory entry intact so current-process and restart behavior agree.
        with state_db.optional_write_timeout():
            if model is None or not keys:
                state_db.error_delete(channel_key, model)
            elif len(keys) == 1:
                state_db.error_delete(*keys[0])
            else:
                state_db.error_delete_models(channel_key, [key[1] for key in keys])
        for k in keys:
            _entries.pop(k, None)

    if notify_recovered:
        ek = notifier.escape_html
        for subject, mdl, was_perm in recovered:
            tag = "永久冻结" if was_perm else "冷却"
            reporting.channel_recovered(subject, mdl, tag)


def clear_all() -> None:
    with _lock:
        with state_db.optional_write_timeout():
            state_db.error_delete(None, None)
        _entries.clear()


def rename_channel(old_key: str, new_key: str, *, persist: bool = True) -> None:
    if old_key == new_key:
        return
    with _lock:
        if persist:
            with state_db.optional_write_timeout():
                state_db.error_rename_channel(old_key, new_key)
        old_items = [(k, v) for k, v in _entries.items() if k[0] == old_key]
        for (_, model), state in old_items:
            _entries.pop((old_key, model), None)
            _entries[(new_key, model)] = state


def active_entries(now_ms: Optional[int] = None) -> list[dict]:
    """当前仍在冷却期的条目（供 probe recovery 循环用）。"""
    now = now_ms if now_ms is not None else _now_ms()
    out: list[dict] = []
    with _lock:
        for (ck, m), state in _entries.items():
            cd = state.get("cooldown_until")
            if cd is None:
                continue
            if cd != _INF and cd <= now:
                continue
            out.append({
                "channel_key": ck,
                "model": m,
                "error_count": int(state.get("error_count", 0)),
                "cooldown_until": cd,
                "last_error_message": state.get("last_error_message"),
                "rule_id": state.get("rule_id"),
            })
    return out


def snapshot() -> list[dict]:
    """调试/TG 展示用（包括已过期的条目）。"""
    now = _now_ms()
    with _lock:
        out = []
        for (ck, m), state in _entries.items():
            cd = state.get("cooldown_until")
            if cd == _INF:
                remaining = "permanent"
            elif cd is None:
                remaining = None
            elif cd > now:
                remaining = f"{max(0, (cd - now) // 1000)}s"
            else:
                remaining = "expired"
            out.append({
                "channel_key": ck,
                "model": m,
                "error_count": int(state.get("error_count", 0)),
                "cooldown_until": cd,
                "remaining": remaining,
                "last_error_message": state.get("last_error_message"),
            })
        return out
