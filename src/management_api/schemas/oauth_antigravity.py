"""Management DTOs for status queries and confirmed AG Banked Quota Reset."""
from datetime import datetime
from typing import Literal

from pydantic import Field, SecretStr

from .base import StrictSchema

AntigravityQueryError = Literal[
    "missingToken", "invalidResponse", "timeout", "network", "validationRequired", "unauthorized",
    "forbidden", "rateLimited", "serverError", "httpError",
]
AntigravityBlockedReason = Literal[
    "stale", "invalid", "accountPaused", "projectMissing", "projectMismatch", "ineligible", "expiryUnknown",
    "expired", "countExhausted", "pending", "uncertain", "awaitingFreshCount",
]
AntigravityEffect = Literal["notAttempted", "updated", "unknown"]


class AntigravityModelAvailabilityData(StrictSchema):
    state: str | int | None = None
    explanation: str | None = None


class AntigravityResetData(StrictSchema):
    resetId: str
    displayLabel: str | None = None
    expireTime: datetime | None = None
    claimable: bool | None = None
    ineligibleReason: str | int | None = None
    remainingCount: int | None = None
    bucketIds: list[str]
    scopeLabels: list[str]
    unknownScopeCount: int = Field(default=0, ge=0)
    canPlan: bool
    blockedReason: AntigravityBlockedReason | None = None


class AntigravitySnapshotData(StrictSchema):
    fetchedAt: datetime
    stale: bool
    bankedResetsState: Literal["notSent", "empty", "present", "invalid"]
    bankedResets: list[AntigravityResetData] | None = None
    modelAvailabilities: dict[str, AntigravityModelAvailabilityData] | None = None


class AntigravityActionData(StrictSchema):
    requestId: str
    resetId: str
    status: Literal["pending", "succeeded", "rejected", "uncertain"]
    reason: AntigravityQueryError | Literal[
        "identityChanged", "newerQuotaState", "cacheWriteFailed", "catalogRefreshFailed", "recoveryFailed",
    ] | None = None
    startedAt: datetime
    finishedAt: datetime | None = None
    quotaUpdate: AntigravityEffect
    catalogUpdate: AntigravityEffect
    recovery: Literal["notAttempted", "evaluated", "unknown"]


class AntigravityViewData(StrictSchema):
    accountId: str
    queryStatus: Literal["notQueried", "success", "failed"]
    queriedAt: datetime | None = None
    queryError: AntigravityQueryError | None = None
    snapshot: AntigravitySnapshotData | None = None
    actions: list[AntigravityActionData]


class AntigravityPlanRequest(StrictSchema):
    resetId: str = Field(min_length=1, max_length=1000)


class AntigravityPlanData(StrictSchema):
    accountId: str
    available: bool
    reason: AntigravityBlockedReason | Literal["queryFailed", "notSent", "notFound"] | None = None
    planToken: str | None = None
    expiresAt: datetime | None = None
    reset: AntigravityResetData | None = None


class AntigravityExecuteRequest(StrictSchema):
    planToken: SecretStr = Field(min_length=8, max_length=500, json_schema_extra={"writeOnly": True})
