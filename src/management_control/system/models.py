"""Typed transport-neutral DTOs for system settings and content blacklist."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class RetryErrors:
    openaiServerOverloaded: bool
    openaiServerError: bool
    claudeOverloaded: bool
    xaiUnavailable: bool


@dataclass(frozen=True, slots=True)
class RetryRecovery:
    oauthRefresh: bool
    invalidEncryptedContent: bool
    claudeContext1mFallback: bool


@dataclass(frozen=True, slots=True)
class RetryTransient:
    enabled: bool
    maxExtraAttempts: int
    backoffSeconds: tuple[float, ...]
    errors: RetryErrors


@dataclass(frozen=True, slots=True)
class RetrySettings:
    transient: RetryTransient
    recovery: RetryRecovery
    revision: str


@dataclass(frozen=True, slots=True)
class TimeoutSettings:
    connect: int
    firstByte: int
    idle: int
    total: int
    uploadMinKBps: int
    revision: str


@dataclass(frozen=True, slots=True)
class ErrorCooldownSettings:
    errorWindows: tuple[int, ...]
    oauthGraceCount: int
    ladderMinIntervalSeconds: int
    permanentMinAgeSeconds: int
    revision: str


@dataclass(frozen=True, slots=True)
class ScoringSettings:
    emaAlpha: float
    recentWindow: int
    errorPenaltyFactor: int
    explorationRate: float
    revision: str


@dataclass(frozen=True, slots=True)
class AffinitySettings:
    ttlMinutes: int
    revision: str


@dataclass(frozen=True, slots=True)
class CchSettings:
    mode: str
    revision: str


@dataclass(frozen=True, slots=True)
class ConcurrencySettings:
    enabled: bool
    queueWaitSeconds: int
    defaultMaxConcurrent: int
    revision: str


@dataclass(frozen=True, slots=True)
class ApiKeyConcurrencySettings:
    enabled: bool
    defaultMaxConcurrent: int
    defaultMaxQueue: int
    defaultQueueWaitSeconds: int
    revision: str


@dataclass(frozen=True, slots=True)
class ApiKeyGuardSettings:
    enabled: bool
    span: int
    warn: int
    stop: int
    window: int
    hits: int
    percent: int
    stages: tuple[int, ...]
    reset: int
    revision: str


@dataclass(frozen=True, slots=True)
class QuotaMonitorSettings:
    enabled: bool
    intervalSeconds: int
    thresholdPercent: float
    revision: str


from dataclasses import make_dataclass
from src.notifications.catalog import settings_entries
NotificationEvents = make_dataclass("NotificationEvents", [(public, bool) for public, _ in settings_entries()], frozen=True, slots=True)


@dataclass(frozen=True, slots=True)
class NotificationSettings:
    enabled: bool
    events: NotificationEvents
    revision: str


@dataclass(frozen=True, slots=True)
class OpenAiWebSocketSettings:
    responsesUpstreamWsForOAuth: bool
    revision: str


@dataclass(frozen=True, slots=True)
class WebUiSettings:
    enabled: bool
    publicUrl: str
    revision: str


@dataclass(frozen=True, slots=True)
class ChannelSwitchSettings:
    antigravityOAuthEnabled: bool
    revision: str


@dataclass(frozen=True, slots=True)
class ChannelBlacklist:
    channelId: str
    terms: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class ContentBlacklist:
    default: tuple[str, ...]
    byChannel: tuple[ChannelBlacklist, ...]
    revision: str
