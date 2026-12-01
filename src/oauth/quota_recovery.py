"""Scoped OAuth quota recovery; this module never makes upstream requests.

A conflicting observation admits one business attempt, not an enable. The
regular channel slot is still required. Its owner releases the permit alongside
normal attempt cleanup; only a successful business terminal may resolve it.
"""
from __future__ import annotations

from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
import json
import math
import re
from urllib.parse import urlsplit

from .. import channel_state, config, cooldown, oauth_manager as manager, state_db
from ..management_control.oauth.contracts import credential_fingerprint

PROVIDERS = frozenset({"claude", "openai", "antigravity"})
ACCOUNT_WINDOWS = ("five_hour", "seven_day", "thirty_day", "sonnet", "opus")
FRESH_MS = 120_000


def _error(state: dict) -> tuple[str, dict]:
    text = str(state.get("last_error_message") or "")
    payload = text.removeprefix("HTTP 429:").strip()
    try:
        value = json.loads(payload)
        detail = value.get("error", value) if isinstance(value, dict) else None
    except ValueError:
        detail = None
    return text, detail if isinstance(detail, dict) else {}


def _finite_pause(state: dict | None, now: int) -> bool:
    until = (state or {}).get("cooldown_until")
    return type(until) is int and until > now and not state.get("rule_id")


def claude_window(state: dict) -> str | None:
    text, detail = _error(state)
    for window in ("fable", "opus", "sonnet"):
        if detail.get("code") == f"claude_{window}_quota" and detail.get("scope") == window:
            return window
    if text.startswith("HTTP 429:") and detail.get("type") == "rate_limit_error":
        msg = str(detail.get("message") or "")
        if re.search(r"\b(?:5h|5[- ]hour) usage limit\b", msg, re.I):
            return "five_hour"
        if re.search(r"\b(?:7d|7[- ]day) usage limit\b", msg, re.I):
            return "seven_day"
        if re.search(r"\busage limit\b", msg, re.I):
            return "legacy"
    return None


def _codex_window_pause(state: dict) -> bool:
    # Only with matching account-level Codex evidence, not a bare 429, spend
    # cap, metered non-Codex family or entitlement error.
    text, detail = _error(state)
    return text.startswith("HTTP 429:") and (
        text.strip() == "HTTP 429: quota exhausted"
        or ("usage_limit_reached" in (detail.get("code"), detail.get("type"))
            and detail.get("active_limit") == "codex")
    )


def _google_window(state: dict) -> bool:
    from ..antigravity.quota import CATALOG_PAUSE, REQUEST_PAUSE
    _, detail = _error(state)
    return (detail.get("code") == CATALOG_PAUSE or
            (detail.get("code") == REQUEST_PAUSE and detail.get("classification") == "quota_exhausted"))


def quota_entries(key: str, provider: str) -> dict[str, dict]:
    """Existing finite automatic quota pauses, excluding account/rule freezes."""
    now = state_db.now_ms()
    channel_key = f"oauth:{key}"
    with channel_state.mutation_lock:
        result = {}
        for entry in cooldown.active_entries(now):
            if entry["channel_key"] != channel_key or entry["model"] == cooldown.ACCOUNT_SCOPE:
                continue
            model = entry["model"]
            state = cooldown.get_exact_state(channel_key, model)
            if not _finite_pause(state, now):
                continue
            if ((provider == "claude" and claude_window(state))
                    or (provider == "openai" and _codex_window_pause(state))
                    or (provider == "antigravity" and _google_window(state))):
                result[model] = state
        return result


def needs_model_recheck(account: dict, key: str) -> bool:
    """Model quota and account-level quota are distinct recovery targets."""
    provider = manager.provider_of(account)
    if provider not in PROVIDERS or account.get("disabled_reason") not in (None, "quota"):
        return False
    if cooldown.is_blocked(f"oauth:{key}", cooldown.ACCOUNT_SCOPE):
        return False
    disabled = set(account.get("disabledModels") or ())
    pauses = quota_entries(key, provider)
    if provider != "antigravity" or not pauses:
        return any(model not in disabled for model in pauses)

    from .. import media_config, model_state
    from ..image_catalog import is_image_name
    from ..antigravity.quota import catalog_source
    from . import antigravity

    channel_key = f"oauth:{key}"
    base = antigravity.effective_request_base_url(account)
    catalog = account.get("account_model_catalog") or {}
    text_models = set(account.get("models") or ())
    # Check media configuration independently of a concurrent Credits pause:
    # the account-level recovery must not hide a valid model recovery target.
    media_account = ({**account, "enabled": True, "disabled_reason": None}
                     if account.get("disabled_reason") == "quota" else account)
    images = (set(media_config.account_models(account, "image"))
              if media_config.oauth_state(media_account, "image")["enabled"] else set())
    for model, state in pauses.items():
        if (model in disabled or not model_state.is_global_enabled(model, source_key=channel_key)
                or not model_state.is_source_enabled(channel_key, model)):
            continue
        if model not in images and (model not in text_models or is_image_name(model)
                                    or not antigravity.model_at_generation_endpoint(account, model)):
            continue
        marker_base = _error(state)[1].get("baseUrl")
        if marker_base == base:
            return True
        if not marker_base:
            # Same legacy fallback as catalog trial recovery: an observation
            # newer than this refusal cannot prove which route rejected it.
            old = catalog_source(catalog, base, model).get("observedAt")
            if type(old) is int and old <= (state.get("last_error_at") or 0):
                return True
    return False


def _pct(value) -> float | None:
    if type(value) in (int, float) and math.isfinite(value) and 0 <= value <= 100:
        return float(value)
    return None


def _active_window(value, now: int) -> bool:
    until = manager._parse_iso(value)
    return until is None or until.timestamp() * 1000 > now


def account_windows(account: dict, row: dict, threshold: float, now: int) -> set[str]:
    """Known still-live account limits, including a partial newer observation."""
    known = {window for window in ACCOUNT_WINDOWS
             if (_pct(row.get(f"{window}_util")) or 0) >= threshold
             and _active_window(row.get(f"{window}_reset"), now)}
    observation = account.get("quota_observation") or {}
    if observation.get("source") in {"claude_response_headers", "usage_windows"}:
        known.update(window for window, item in (observation.get("windows") or {}).items()
                     if window in ACCOUNT_WINDOWS and isinstance(item, dict)
                     and _active_window(item.get("reset"), now))
    return known


def claude_current_windows(usage: dict, row: dict, observed_at: int) -> dict[str, float]:
    flat = manager.flatten_usage(usage)
    clocks = row.get("claude_window_observations") or {}
    return {window: value for window in (*ACCOUNT_WINDOWS, "fable")
            if (value := _pct(flat.get(f"{window}_util"))) is not None
            and (clock := clocks.get(window) or {}).get("at", 0) <= observed_at
            and not (clock.get("at") == observed_at and clock.get("source") == "passive")}


def _older(state: dict, before: dict | None, observed_at: int) -> bool:
    # At a millisecond tie, only the same pre-dispatch revision proves order.
    revision = state.get("revision")
    at = state.get("last_error_at")
    return type(at) is int and (at < observed_at or (
        at == observed_at and revision is not None and revision is (before or {}).get("revision")))


def recovered_claude_models(key: str, account: dict, previous: dict,
                            current: dict[str, float], before: dict[str, dict], observed_at: int,
                            threshold: float) -> list[str]:
    now = state_db.now_ms()
    low = {w for w, pct in current.items() if pct < threshold}
    windows = account_windows(account, previous, threshold, now)
    deadlines = {window: manager._parse_iso(previous.get(f"{window}_reset")) for window in windows}
    observation = account.get("quota_observation") or {}
    if observation.get("source") in {"claude_response_headers", "usage_windows"}:
        for window, item in (observation.get("windows") or {}).items():
            if window in windows and isinstance(item, dict):
                deadlines[window] = manager._parse_iso(item.get("reset")) or deadlines.get(window)
    account_deadline = manager._parse_iso(account.get("disabled_until"))
    channel_key = f"oauth:{key}"
    recovered = []
    for model, state in quota_entries(key, "claude").items():
        if not _older(state, before.get(model), observed_at) or model in (account.get("disabledModels") or []):
            continue
        window = claude_window(state)
        if window == "fable":
            continue  # Existing dedicated pool evaluator owns its state/notification.
        required = {window}
        if window == "legacy":
            required = {w for w, reset in deadlines.items()
                        if reset and int(reset.timestamp() * 1000) == state["cooldown_until"]}
            if (not required and account.get("disabled_reason") == "quota" and account_deadline
                    and int(account_deadline.timestamp() * 1000) == state["cooldown_until"]):
                required = windows or {"five_hour", "seven_day"}
        if required and manager._is_fable_model_label(model):
            required.add("fable")
        if required and required <= low:
            cooldown.clear(channel_key, model, notify_recovered=False)
            recovered.append(model)
    return recovered


def old_codex_models(key: str, account: dict, previous: dict, before: dict[str, dict],
                     usage: dict, observed_at: int, threshold: float,
                     windows: set[str]) -> dict[str, object]:
    low = {w for w, pct in manager._fresh_wham_window_utils(usage).items()
           if pct is not None and pct < threshold}
    required = windows | account_windows(account, previous, threshold, state_db.now_ms())
    if not required:
        required = {"five_hour", "seven_day"}
    if not required <= low:
        return {}
    deadlines: set[int] = set()
    if account.get("disabled_reason") == "quota":
        for value in (account.get("disabled_until"), *(previous.get(f"{w}_reset") for w in required)):
            if deadline := manager._parse_iso(value):
                deadlines.add(int(deadline.timestamp() * 1000))
        deadlines.update(item["reset_ms"] for w in required
                         for item in manager._codex_window_candidates(key, previous).get(w, [])
                         if item["reset_ms"] is not None and item["pct"] >= threshold)
    return {model: state["revision"] for model, state in quota_entries(key, "openai").items()
            if _older(state, before.get(model), observed_at)
            and (model not in (account.get("disabledModels") or []))
            and (state["last_error_message"].strip() != "HTTP 429: quota exhausted"
                 or any(abs(state["cooldown_until"] - deadline) <= 2_000 for deadline in deadlines))}


def clear_codex_models(key: str, revisions: dict[str, object]) -> None:
    """Compare exact revisions; preserve every new/unrelated model restriction."""
    channel_key = f"oauth:{key}"
    for model, revision in revisions.items():
        state = cooldown.get_exact_state(channel_key, model) or {}
        if state.get("revision") is revision and _finite_pause(state, state_db.now_ms()):
            cooldown.clear(channel_key, model, notify_recovered=False)


def openai_wham_corresponds(account: dict) -> bool:
    # The official WHAM query is for a Codex workspace. A custom generation
    # relay or a separate API family has no proven mapping to that response.
    from ..openai.codex_constants import apply_codex_workspace_routing

    route = endpoint(account)
    if route is None:
        return False
    base, _, workspace = route
    target, routing_headers = apply_codex_workspace_routing(base, {}, account)
    url = urlsplit(target)
    return (bool(workspace) and not routing_headers and url.scheme == "https"
            and url.netloc in {"chatgpt.com", "chat.openai.com"}
            and url.path.rstrip("/") == "/backend-api/codex" and not (url.query or url.fragment))


def endpoint(account: dict) -> tuple | None:
    """Snapshot the generation route if it is known, for recovery only."""
    provider = manager.provider_of(account)
    if provider == "antigravity":
        from . import antigravity
        return antigravity.effective_request_base_url(account), account.get("project_id")
    if provider == "openai":
        from ..openai.codex_constants import CodexConfigurationError, codex_backend_base_url, codex_workspace_routing
        try:
            base = codex_backend_base_url()
        except CodexConfigurationError:
            # A data-only refresh does not require a working generation route.
            # Unknown is not evidence for clearing a model gate or for a trial.
            return None
        return base, codex_workspace_routing(account), manager._openai_workspace_id(account)
    return ()


@dataclass
class Trial:
    state_key: str
    provider: str
    model: str | None  # None: OpenAI's primary, account-wide Codex window family
    credential: str
    route: tuple
    generation: int
    observed_at: int
    revisions: dict[str, object]
    windows: frozenset[str] = field(default_factory=frozenset)
    claimed: bool = False
    in_flight: bool = False
    dispatched: bool = False
    other_codex_family: bool = False
    finished_at: int = 0
    attempt_model: str = ""


_trials: dict[tuple[str, str | None], Trial] = {}
_current_trial = ContextVar("oauth_quota_trial", default=None)


def offer(account: dict, *, model: str | None, observed_at: int,
          revisions: dict[str, object], windows: set[str] | None = None) -> None:
    """Publish read-only evidence; never dispatch or extend an older offer."""
    now = state_db.now_ms()
    generation = manager._quota_observation_generation(account)
    if generation is None or not 0 <= now - observed_at <= FRESH_MS:
        return
    state_key = manager.account_state_key(account)
    with channel_state.mutation_lock:
        route = endpoint(account)
        if route is None:
            return
        old = _trials.get((state_key, model))
        if old and (old.in_flight or observed_at <= max(old.observed_at, old.finished_at)):
            return
        for scope, trial in tuple(_trials.items()):
            if not trial.in_flight and now - max(trial.observed_at, trial.finished_at) > FRESH_MS:
                _trials.pop(scope)
        _trials[(state_key, model)] = Trial(state_key, manager.provider_of(account), model,
            credential_fingerprint(account), route, generation, observed_at,
            dict(revisions), frozenset(windows or ()))


def _account(state_key: str) -> tuple[str, dict | None]:
    key = channel_state.resolve(state_key).removeprefix("oauth:")
    return key, manager.get_account(key)


def _same_scope(trial: Trial, account: dict) -> bool:
    return (manager._quota_observation_generation(account) == trial.generation
            and credential_fingerprint(account) == trial.credential and endpoint(account) == trial.route
            and account.get("disabled_reason") == ("quota" if trial.provider == "openai" else None))


def _same_blocker(trial: Trial, model: str) -> bool:
    state = cooldown.get_exact_state(trial.state_key, model) or {}
    return (state.get("revision") is trial.revisions.get(model)
            or (not cooldown.is_blocked(trial.state_key, model)
                and (state.get("last_error_at") or 0) < trial.observed_at))


def accepts_response_signals(trial: Trial | None) -> bool:
    """A late trial reply cannot publish effects against newer local state."""
    if trial is None:
        return True
    with manager.account_generation_guard(trial.state_key) as current:
        if not current or not trial.in_flight:
            return False
        _, account = _account(trial.state_key)
        return (_same_scope(trial, account) and _same_blocker(trial, trial.attempt_model)
                and not cooldown.is_blocked(trial.state_key, cooldown.ACCOUNT_SCOPE))


def observe_codex_family(snap: dict) -> None:
    trial = _current_trial.get()
    if trial is not None and snap.get("active_limit") not in {None, "codex"}:
        trial.other_codex_family = True  # Success on an explicitly separate limit proves nothing about Codex.


def _valid(trial: Trial, account: dict, key: str, model: str, *, finishing: bool = False) -> bool:
    from .. import model_state

    if (not _same_scope(trial, account)
            or (not finishing and state_db.now_ms() - trial.observed_at > FRESH_MS)
            or model in (account.get("disabledModels") or [])
            or not model_state.is_source_enabled(f"oauth:{key}", model)
            or not model_state.is_global_enabled(model, source_key=f"oauth:{key}")
            or cooldown.is_blocked(trial.state_key, cooldown.ACCOUNT_SCOPE)):
        return False
    if not _same_blocker(trial, model):
        return False
    if trial.provider == "antigravity":
        state = cooldown.get_exact_state(trial.state_key, model) or {}
        from ..antigravity.quota import catalog_source, normalize_quota_info
        catalog = account.get("account_model_catalog") or {}
        source = catalog_source(catalog, trial.route[0], model)
        quota = normalize_quota_info(source.get("quotaInfo"))
        return (account.get("enabled", True) and not account.get("disabled_reason")
                and state.get("revision") is trial.revisions.get(model)
                and not source.get("disabled") and (quota.get("remainingFraction") or 0) > 0
                and _active_window(quota.get("resetTime"), state_db.now_ms()))
    row = state_db.quota_load(key) or {}
    usage = manager._raw_usage_from_flat(row)
    threshold = float((config.get().get("quotaMonitor") or {}).get("disableThresholdPercent", 95))
    now = state_db.now_ms()
    low = manager._fresh_wham_window_utils(usage)
    if any(item["pct"] >= threshold and (item["observed_ms"] or 0) >= trial.observed_at
           and (item["reset_ms"] is None or item["reset_ms"] > now)
           for group in manager._codex_window_candidates(key, row).values() for item in group):
        return False
    return (account.get("enabled") is False and account.get("disabled_reason") == "quota"
            and not manager._explicit_openai_wham_limit(usage)
            and not manager._openai_credit_hard_limit({**usage, "openai": {
                **(usage.get("openai") or {}), "rate_limit_reached_type": state_db.quota_openai_refusal(row)}})
            and all(low.get(w) is not None and low[w] < threshold for w in trial.windows)
            and not any(pct is not None and pct >= threshold for pct in low.values())
            and not (account_windows(account, row, threshold, now) - trial.windows))


def route(channel, model: str, *, claim: bool = False, manual_media: bool = False) -> tuple[bool, Trial | None]:
    """Side-effect-free candidate check, or atomic admission after channel acquire."""
    public = getattr(channel, "key", "")
    state_key = getattr(channel, "state_key", None)
    if not state_key or not public.startswith(("oauth:openai:", "oauth:antigravity:")):
        return True, None  # Other routes keep their existing policy.
    with manager.account_generation_guard(state_key) as current:
        if not current:
            return False, None
        key, account = _account(state_key)
        reason = account.get("disabled_reason")
        enabled = account.get("enabled", True) and not reason
        if (enabled or (manual_media and reason == "user")) and not cooldown.is_blocked(state_key, model):
            return True, None
        if manual_media and public.startswith("oauth:openai:"):
            return False, None  # /codex/images is not a Responses window witness.
        trial = _trials.get((state_key, model if public.startswith("oauth:antigravity:") else None))
        if trial is None or trial.claimed or not _valid(trial, account, key, model):
            return False, None
        if claim:
            trial.claimed = trial.in_flight = True
            trial.attempt_model = model
        return True, trial


@contextmanager
def bound(trial: Trial | None):
    token = _current_trial.set(trial)
    try:
        yield
    finally:
        _current_trial.reset(token)


def current_trial(channel=None, model: str | None = None) -> Trial | None:
    trial = _current_trial.get()
    if trial is not None and channel is not None and (
        trial.state_key != channel_state.effect_key(channel) or trial.attempt_model != model
    ):
        return None
    return trial


def _matches_generation_url(trial: Trial, account: dict, url: str) -> bool:
    wire = urlsplit(url)
    if trial.provider == "openai":
        from ..openai.codex_constants import apply_codex_workspace_routing
        expected, _ = apply_codex_workspace_routing(trial.route[0].rstrip("/") + "/responses", {}, account)
        return wire._replace(scheme="https" if wire.scheme == "wss" else wire.scheme) == urlsplit(expected)
    base = urlsplit(trial.route[0])
    return (wire.scheme == base.scheme and wire.netloc == base.netloc and not wire.fragment
            and wire.path in {base.path.rstrip("/") + "/v1internal:" + method
                              for method in ("generateContent", "streamGenerateContent")})


def dispatch(trial: Trial, *, wire_url: str, wire_credentials: dict | None = None) -> bool:
    """Spend the permit exactly once, just before model I/O (not before build)."""
    with manager.account_generation_guard(trial.state_key) as current:
        if not current or not trial.in_flight or trial.dispatched:
            return False
        key, account = _account(trial.state_key)
        if (not _valid(trial, account, key, trial.attempt_model)
                or not _matches_generation_url(trial, account, wire_url)):
            return False
        if (not wire_credentials or wire_credentials.get("state_key") != trial.state_key
                or not manager.refresh_observation_matches(account, wire_credentials)):
            return False
        trial.dispatched = True
        return True


def guard_dispatch(trial: Trial | None, translator_ctx: dict | None, *, wire_url: str) -> None:
    if trial is not None and not dispatch(trial, wire_url=wire_url,
                                          wire_credentials=(translator_ctx or {}).get("oauth_refresh")):
        from ..antigravity import DispatchGuardError
        raise DispatchGuardError(429, "rate_limit_error", "OAuth quota recovery attempt is no longer available",
                                 code="oauth_quota_trial_unavailable", scope="candidate")


def guard_http_dispatch(trial: Trial | None, upstream_request) -> None:
    if trial is None:
        return
    original_hook = upstream_request.stream_context_hook

    @asynccontextmanager
    async def guarded(request, physical_context):
        guard_dispatch(trial, upstream_request.translator_ctx, wire_url=str(request.url))
        context = original_hook(request, physical_context) if original_hook else physical_context(request)
        async with context as response:
            yield response

    upstream_request.stream_context_hook = guarded


def release(trial: Trial | None) -> None:
    if trial is not None:
        with channel_state.mutation_lock:
            if not trial.in_flight:
                return
            trial.in_flight = False
            if trial.dispatched:
                trial.finished_at = state_db.now_ms()
            else:
                trial.claimed = False


def failed(trial: Trial | None, channel, model: str, result) -> bool:
    """Record authoritative new provider signals; never replay/spend a trial.

    A transport failure, cancellation or malformed reply supplies no evidence
    of available quota. The old pause remains and this observation is spent.
    """
    if trial is None or not trial.dispatched or model != trial.attempt_model or trial.state_key != channel_state.effect_key(channel):
        return False
    from .. import failover, safe_diagnostics
    with manager.account_generation_guard(trial.state_key) as current:
        if not current:
            return True
        if not accepts_response_signals(trial):
            return True
        key, _ = _account(trial.state_key)
        try:
            if trial.provider == "openai":
                from ..openai.recovery import capture_error_advice
                capture_error_advice(result, codex=True)
                with bound(trial):
                    failover._apply_codex_error_policy(channel, model, result)
            else:
                from ..antigravity.quota import apply_request_429
                raw, signal = failover._antigravity_error_evidence(result)
                if signal["classification"] in {"quota_exhausted", "account_quota_exhausted", "validation_required", "rate_limit"}:
                    apply_request_429(trial.state_key, model, raw, account_key=key,
                        expected_state_key=trial.state_key, base_url=trial.route[0], allow_credit_retry=False,
                        retry_after=getattr(result, "retry_after_seconds", None),
                        http_status=signal["diagnostic"].get("http_status", 429))
        except Exception as exc:
            safe_diagnostics.report(exc, operation="oauth_quota_trial", stage="failure")
    return True


def successful(trial: Trial | None, channel_key: str, model: str) -> None:
    if trial is None or channel_key != trial.state_key or model != trial.attempt_model or not trial.dispatched:
        return
    from ..notifications import reporting
    from .. import safe_diagnostics
    with manager.account_generation_guard(trial.state_key) as current:
        if not current or not trial.in_flight or trial.other_codex_family:
            return
        key, account = _account(trial.state_key)
        if not _valid(trial, account, key, model, finishing=True):
            return
        try:
            if trial.provider == "antigravity":
                cooldown.clear(trial.state_key, model, notify_recovered=False)
            else:
                state_db.quota_invalidate_openai_reset_observations(
                    key, before_ms=trial.observed_at - 1, refreshed_windows=set(trial.windows),
                    expected_state_key=trial.state_key,
                )
                clear_codex_models(key, trial.revisions)
                decision = manager.set_enabled(key, True, expected_disabled_reason="quota",
                                                expected_quota_observation_generation=trial.generation)
                if decision.get("state") == "enabled":
                    reporting.quota(key, recovered=True)
        except Exception as exc:
            safe_diagnostics.report(exc, operation="oauth_quota_trial", stage="success")
