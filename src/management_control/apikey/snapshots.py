"""Translate API key guard, limiter and usage records into management views."""
from __future__ import annotations

from typing import Any, Mapping

from .models import ApiKeyLimiterSnapshot, ApiKeyProtection, ApiKeyUsage


def protection_snapshot(state: Mapping[str, Any] | None) -> ApiKeyProtection | None:
    if state is None:
        return None
    return ApiKeyProtection(
        id=state["id"], level=state["level"], permanent=state["permanent"],
        reason=state["reason"], triggered_at=state["triggeredAt"], until=state["until"],
        rule=state["rule"], count=state["count"], total=state["total"],
    )


def limiter_snapshot(raw: Mapping[str, Any]) -> ApiKeyLimiterSnapshot:
    return ApiKeyLimiterSnapshot(
        enabled=bool(raw.get("enabled", True)),
        in_flight=int(raw.get("in_flight") or 0),
        max_concurrent=int(raw.get("max_concurrent") or 0),
        max_queue=int(raw.get("max_queue") or 0),
        queue_wait_seconds=int(raw.get("queue_wait_seconds") or 0),
        waiting=int(raw.get("waiting") or 0),
        oldest_wait_seconds=int(raw.get("oldest_wait_seconds") or 0),
        unlimited=bool(raw.get("unlimited")),
        enabled_source=str(raw.get("enabled_source") or "global"),
        max_concurrent_source=str(raw.get("max_concurrent_source") or "global"),
        max_queue_source=str(raw.get("max_queue_source") or "global"),
        queue_wait_source=str(raw.get("queue_wait_source") or "global"),
    )


def usage_snapshot(raw: Mapping[str, Any] | None) -> ApiKeyUsage:
    row = raw or {}
    return ApiKeyUsage(
        total=int(row.get("total") or 0),
        success_count=int(row.get("success_count") or 0),
        error_count=int(row.get("error_count") or 0),
        input_tokens=int(row.get("input") or 0),
        output_tokens=int(row.get("output") or 0),
        cache_creation_tokens=int(row.get("cache_creation") or 0),
        cache_read_tokens=int(row.get("cache_read") or 0),
        avg_tps=row.get("avg_tps"),
        max_tps=row.get("max_tps"),
        min_tps=row.get("min_tps"),
        cost_ticks=int(row.get("cost_ticks") or 0),
        actual_cost_ticks=int(row.get("actual_cost_ticks") or 0),
        estimated_cost_ticks=int(row.get("estimated_cost_ticks") or 0),
        costed_success=int(row.get("costed_success") or 0),
        unpriced_success=int(row.get("unpriced_success") or 0),
    )
