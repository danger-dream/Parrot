"""Read-only display facts for the OAuth scheduling gates already in force.

A meter/current usage row is not evidence of what blocked a route. Only read
persisted gate metadata and the existing, provider-qualified cooldown markers.
This module does not refresh usage, clear gates, or consult recovery trials.
"""
from __future__ import annotations

import json
import time
from datetime import datetime, timezone
from types import SimpleNamespace

from src import cooldown, error_rules, model_names, quota_errors
from src.openai.recovery import QUOTA_CODES as CODEX_QUOTA_CODES, RATE_CODES as CODEX_RATE_CODES
from src.providers.qoder_codec import QUOTA_CODES as QODER_QUOTA_CODES
from src.providers.workbuddy_errors import error_payload as workbuddy_error

_WINDOW_IDS = ("five_hour", "seven_day", "thirty_day", "sonnet", "opus")
_CLAUDE_POOLS = {f"claude_{pool}_quota": f"claude_{pool}" for pool in ("fable", "sonnet", "opus")}
_PERSISTENT_BLOCKS = {"arrears", "plan_expired", "fair_use_limited", "key_not_allowed"}


def _date(value, *, milliseconds=False):
    try:
        if type(value) in (float, int) and value > 0:
            return datetime.fromtimestamp(value / 1000 if milliseconds or value >= 100_000_000_000 else value, timezone.utc)
        if isinstance(value, str) and "T" in value:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            return parsed.astimezone(timezone.utc) if parsed.tzinfo is not None else None
    except (ValueError, TypeError, OverflowError, OSError):
        pass
    return None


def _fact(scope, kind, action, **extras):
    return {"scope": scope, "kind": kind, "action": action,
            **{key: value for key, value in extras.items() if value is not None}}


def account_restriction(provider: str, account: dict) -> dict | None:
    """The persistent account gate only, not the legacy synthesized summary reason."""
    reason = account.get("disabled_reason")
    if account.get("enabled", True) and not reason:
        return None
    if reason == "user":
        return _fact("account", "manual_disabled", "enable_account")
    if reason == "auth_error":
        action = "update_key" if provider == "zhipu" else "relogin"
        return _fact("account", "auth_error", action)
    if provider == "zhipu" and reason in _PERSISTENT_BLOCKS:
        return _fact("account", "provider_disabled", "resolve_and_enable", reasonCode=reason)
    if reason == "error_rule":
        return _fact("account", "rule_disabled", "resolve_and_enable")
    if reason != "quota":
        return _fact("account", "account_disabled", "review_account")

    obs = account.get("quota_observation")
    obs = obs if isinstance(obs, dict) else {}
    source = obs.get("source")
    stored = obs.get("windows")
    code = None
    pool = None
    windows = []
    if provider in {"claude", "openai"} and source == "usage_windows" and isinstance(stored, dict):
        # These keys are the writer's hit set, not all windows in the usage panel.
        windows = [{"id": name, "upstreamResetAt": _date(stored[name].get("reset"))}
                   for name in _WINDOW_IDS if isinstance(stored.get(name), dict)]
        code = "quota_threshold" if windows else None
    elif provider == "claude" and source == "claude_response_headers" and isinstance(stored, dict):
        windows = [{"id": name, "upstreamResetAt": _date(stored[name].get("reset"))}
                   for name in ("five_hour", "seven_day") if isinstance(stored.get(name), dict)]
        code = "quota_exhausted" if windows else None
    elif provider == "zhipu" and source == "zhipu_quota" and isinstance(stored, list):
        # The observation tracks window IDs, not an upstream timestamp for each.
        windows = [{"id": name} for name in ("five_hour", "seven_day") if name in stored]
        code = "quota_threshold" if windows else None
    elif provider == "antigravity":
        if source == "antigravity_account_quota" and obs.get("reason") == "INSUFFICIENT_G1_CREDITS_BALANCE":
            pool, code = "antigravity_credits", "quota_exhausted"
        elif source == "antigravity_quota" and isinstance(obs.get("blocked"), list) and "Credits" in obs["blocked"]:
            pool, code = "antigravity_credits", "credits_unavailable"
    elif provider == "openai" and source == "openai_codex_headers" and isinstance(obs.get("limit_error"), dict):
        # limit_error.reset_ms may be a local fallback. Its snapshot contains
        # usage for other windows, not a list of windows that caused the gate.
        code = "quota_exhausted"
    return _fact("account", "quota", "verify_quota", reasonCode=code, windows=windows or None,
                 poolId=pool, localRetryAt=_date(account.get("disabled_until")))


def _payload(message):
    if not isinstance(message, str) or len(message) > 16_384:
        return {}, False
    message = message.strip()
    http_429 = message.startswith("HTTP 429:")
    try:
        obj = json.loads(message.removeprefix("HTTP 429:").strip() if http_429 else message)
    except (ValueError, RecursionError):
        return {}, False
    return (obj if isinstance(obj, dict) else {}), http_429


def _rule(rule_id):
    if not rule_id:
        return {}
    found = error_rules.find_rule(str(rule_id))
    return {"ruleId": str(rule_id), "ruleName": str(found.rule.get("name") or "") or None,
            "ruleCategory": found.category or None} if found else {"ruleId": str(rule_id)}


def runtime_restriction(provider: str, entry: dict, *, now_ms: int | None = None) -> dict | None:
    """Classify one *exact* pair. Account overlays must be separate entries."""
    now = int(time.time() * 1000) if now_ms is None else now_ms
    until = entry.get("cooldown_until")
    if type(until) not in (int, float) or (until != -1 and not until > now):
        return None
    model = entry.get("model")
    if not model:
        return None
    scope = "account" if model == cooldown.ACCOUNT_SCOPE else "model"
    target = {"modelId": model} if scope == "model" else {}
    rule = _rule(entry.get("rule_id"))
    if until == -1:
        return _fact(scope, "frozen", "manual_clear", **target, **rule)
    local = _date(until, milliseconds=True)
    if scope == "account":
        if cooldown.is_account_restriction(provider, entry):
            return _fact(scope, "provider_restriction", "contact_provider", localRetryAt=local)
        return _fact(scope, "rule_pause" if rule else "account_pause", "retry", localRetryAt=local, **rule)

    message = entry.get("last_error_message")
    payload, http_429 = _payload(message)
    response = payload.get("response") if isinstance(payload.get("response"), dict) else payload
    err = response.get("error") if isinstance(response.get("error"), dict) else response
    code = str(err.get("code") or err.get("type") or "")
    common = {**target, "localRetryAt": local, **rule}

    # Validated business errors: dates come from the documented upstream
    # payload, not from the stored deadline (which can come from a rule).
    rule_id = rule.get("ruleId")
    if (provider == "workbuddy" and str(workbuddy_error(payload).get("code") or "") == "6004"
            and ((http_429 and not rule_id) or rule_id == "preset.workbuddy-model-usage-limit")):
        reset = quota_errors.workbuddy_usage_limit_reset_ms("oauth:workbuddy:", message, now_ms=now)
        return _fact(scope, "quota", "verify_quota", reasonCode="quota_exhausted",
                     upstreamResetAt=_date(reset, milliseconds=True), **common)
    if provider == "zhipu":
        if code == "1311" and rule_id in (None, "preset.zhipu-plan-excluded"):
            return _fact(scope, "plan_excluded", "check_plan", **common)
        if code in {"1310", "1308", "1316", "1317", "1318", "1319", "1320", "1321"}:
            preset = "preset.zhipu-period-quota" if code == "1310" else "preset.zhipu-usage-window"
            if (http_429 and not rule_id) or rule_id == preset:
                channel = SimpleNamespace(provider="zhipu")
                parse = quota_errors.zhipu_1310_reset_ms if code == "1310" else quota_errors.zhipu_usage_window_reset_ms
                reset = parse(channel, http_status=429, error_detail=message, now_ms=now)
                return _fact(scope, "quota", "verify_quota", reasonCode="quota_exhausted",
                             upstreamResetAt=_date(reset, milliseconds=True), **common)
    if rule:
        # A rule name/category may describe the response, not the enforced scope
        # or how the deadline was obtained. Do not reinterpret a custom rule.
        return _fact(scope, "rule_pause", "retry", **common)

    # Internal markers written at the point a provider-specific gate is applied.
    if provider == "cursor" and code == "cursor_quota_pool":
        pool = err.get("pool")
        pool = pool if pool in ("cursor_models", "other_models") else None
        return _fact("pool" if pool else scope, "quota", "verify_quota", reasonCode="quota_threshold",
                     poolId=pool, upstreamResetAt=_date(err.get("resets_at")) if pool else None, **common)
    if provider == "claude" and code in _CLAUDE_POOLS:
        # The marker's resets_at also represents fallback time, indistinguishable here.
        return _fact("pool", "quota", "verify_quota", poolId=_CLAUDE_POOLS[code], **common)
    if provider == "antigravity":
        if code == "antigravity_catalog_quota":
            # Only recorded from a bounded upstream quotaInfo.resetTime.
            return _fact(scope, "quota", "verify_quota", reasonCode="quota_exhausted", upstreamResetAt=local, **common)
        if code == "antigravity_model_429" and err.get("classification") == "quota_exhausted":
            return _fact(scope, "quota", "verify_quota", reasonCode="quota_exhausted", **common)
        if code == "antigravity_model_429" and err.get("classification") == "rate_limit":
            return _fact(scope, "rate_limit", "retry", **common)
        if code == "antigravity_request_rejection" and err.get("classification") == "validation_required":
            return _fact(scope, "validation_required", "review_account", **common)
    if provider == "openai":
        identities = {code, str(err.get("type") or "")}
        if "usage_not_included" in identities:
            return _fact(scope, "plan_excluded", "check_plan", **common)
        if identities & CODEX_QUOTA_CODES or "usage_limit_reached" in identities:
            return _fact(scope, "quota", "verify_quota", reasonCode="quota_exhausted", **common)
        if identities & CODEX_RATE_CODES:
            return _fact(scope, "rate_limit", "retry", **common)
    if provider == "qoder" and err.get("type") == "insufficient_quota" and code in QODER_QUOTA_CODES:
        return _fact(scope, "quota", "verify_quota", reasonCode="quota_exhausted", **common)
    return _fact(scope, "cooldown", "retry", **common)


def exact_entries(provider: str, entries) -> dict[str, dict]:
    """Mirror the cooldown store's canonical alias preference without an account overlay."""
    result = {}

    def priority(entry):
        until = entry.get("cooldown_until")
        return (float("inf") if until == -1 else until or 0, entry.get("error_count") or 0)

    for entry in entries:
        model = entry.get("model")
        if model:
            identity = model if model == cooldown.ACCOUNT_SCOPE else model_names.canonical_id(provider, model)
            if identity not in result or priority(entry) > priority(result[identity]):
                result[identity] = entry
    return result


def summarize(restrictions) -> tuple[dict, ...]:
    """Reduce exact active pairs to compact groups (no assigned model names)."""
    accounts, groups = [], {}
    for item in restrictions:
        if item["scope"] == "account":
            accounts.append(item)
            continue
        key = tuple(item.get(name) for name in ("scope", "kind", "reasonCode", "poolId", "ruleId"))
        if key not in groups:
            groups[key] = {k: value for k, value in item.items() if k != "modelId"}
            groups[key]["modelCount"] = 1
            continue
        group = groups[key]
        group["modelCount"] += 1
        for field in ("upstreamResetAt", "localRetryAt"):
            if group.get(field) != item.get(field):
                group.pop(field, None)
                group["timingVaries"] = True
    return tuple(accounts + list(groups.values()))


def media_restrictions(provider: str, account: dict, kind: str, *, state: dict, image_until=None) -> tuple[dict, ...]:
    """Only the gates the existing media authorization/preview actually uses."""
    result = []
    fact = account_restriction(provider, account)
    if fact and (fact["kind"] != "manual_disabled" or not state.get("purpose_enabled")):
        result.append(fact)
    until = _date(image_until)
    if kind == "image" and until and until > datetime.now(timezone.utc):
        result.append(_fact("media", "cooldown", "retry", purpose="image", localRetryAt=until))
    return tuple(result)
