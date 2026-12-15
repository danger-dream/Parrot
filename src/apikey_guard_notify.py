"""Publish downstream API Key guard decisions through the shared notification outbox."""
import asyncio
import hashlib
import re

from . import config, notifications


_CREDENTIAL = re.compile(r"(?<![a-z0-9])(?:(?:ccp-|sk-)[a-z0-9_-]{8,}|bearer\s+\S+)", re.IGNORECASE)


def _safe_context(key_name: str, reason: str) -> tuple[str, str]:
    # The caller supplies a display name and a local reason. Don't persist a
    # credential even if a name or a model mentioned in the reason contains one.
    hide_name = bool(_CREDENTIAL.search(key_name))
    hide_reason = bool(_CREDENTIAL.search(reason))
    for entry in (config.get().get("apiKeys") or {}).values():
        secret = entry.get("key") if isinstance(entry, dict) else entry
        if isinstance(secret, str) and secret:
            hide_name = hide_name or secret in key_name
            hide_reason = hide_reason or secret in reason
    return ("" if hide_name else key_name,
            "请求异常（敏感内容已隐藏）" if hide_reason else reason)


def _publish(key_name: str, event: str, details: dict) -> None:
    if event not in {"warning", "suspended", "permanent"}:
        return
    name, reason = _safe_context(key_name, details["reason"])
    facts = {"error_reason": reason, "guard_rule": details["rule"],
             "count": details["count"], "total": details["total"]}
    if name:
        facts["api_key_name"] = name
    if event != "warning":
        facts["level"] = details["level"]
    if event == "suspended":
        facts["suspended_until"] = details["until"]

    # Deduplication windows belong to the guard. Only replaying the exact same
    # decision is a duplicate, even for two pauses of equal severity and count.
    kind = "api_key.guard." + event
    event_id = hashlib.sha256((kind + ":" + details["id"]).encode()).hexdigest()[:32]
    notifications.emit(notifications.NotificationEvent(
        kind, notifications.subjects.system("API Key 异常保护"),
        notifications.Effect("confirmed", "key_" + event), facts,
        scope="system", source="apikey_guard", event_id=event_id,
        occurred_at=details["triggeredAt"] / 1000,
    ))


async def notify(key_name: str, event: str, details: dict) -> None:
    """Keep synchronous notification persistence off the request loop."""
    try:
        await asyncio.to_thread(_publish, key_name, event, details)
    except Exception as exc:
        # Notification failures must not change a committed guard decision.
        print(f"[notification] API key guard notice failed error={type(exc).__name__}")
