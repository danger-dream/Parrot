"""Presentation-only fields shared across management OAuth read models."""
from datetime import datetime
from typing import Literal

from pydantic import Field

from .base import StrictSchema


class OAuthPauseWindowData(StrictSchema):
    id: str
    upstreamResetAt: datetime | None = None


class OAuthRestrictionData(StrictSchema):
    scope: Literal["account", "pool", "model", "media"]
    kind: Literal[
        "quota", "cooldown", "frozen", "rate_limit", "validation_required", "plan_excluded",
        "provider_restriction", "account_pause", "rule_pause", "manual_disabled", "auth_error",
        "provider_disabled", "rule_disabled", "account_disabled",
    ]
    action: Literal[
        "enable_account", "update_key", "relogin", "resolve_and_enable", "review_account",
        "verify_quota", "manual_clear", "contact_provider", "retry", "check_plan",
    ]
    reasonCode: str | None = None
    poolId: str | None = None
    modelId: str | None = None
    modelCount: int | None = None
    windows: list[OAuthPauseWindowData] = Field(default_factory=list)
    purpose: Literal["image", "video"] | None = None
    ruleId: str | None = None
    ruleName: str | None = None
    ruleCategory: str | None = None
    # Independent clocks. A Retry-After, inferred boundary or fallback is never upstreamResetAt.
    upstreamResetAt: datetime | None = None
    localRetryAt: datetime | None = None
    timingVaries: bool | None = None
