"""Antigravity exact-model quota gates, separate from display-only quota groups.

Only a successful discovery commit supplies catalog evidence. A request
refusal can be verified by one real request, not lifted by a model listing.
No group/family mapping is inferred.
"""
from __future__ import annotations

import json
import math
import time
from datetime import datetime
from typing import Any

from ..providers.antigravity_errors import parse_antigravity_429, parse_antigravity_error, parse_google_duration

CATALOG_PAUSE = "antigravity_catalog_quota"
REQUEST_PAUSE = "antigravity_model_429"
MAX_RESET_SECONDS = 45 * 24 * 3600
CATALOG_FRESH_MS = 5 * 60_000


def normalize_quota_info(raw: Any) -> dict:
    """Keep only validated, documented model quota fields (not opaque metadata)."""
    if not isinstance(raw, dict):
        return {}
    out = {}
    fraction = raw.get("remainingFraction")
    if type(fraction) in (int, float) and 0 <= fraction <= 1 and math.isfinite(fraction):
        out["remainingFraction"] = fraction
    reset = raw.get("resetTime")
    if isinstance(reset, str) and len(reset) <= 128:
        try:
            dt = datetime.fromisoformat(reset.replace("Z", "+00:00"))
            if dt.tzinfo is not None:
                out["resetTime"] = reset
        except ValueError:
            pass
    return out


def _marker(state: dict) -> dict:
    try:
        payload = json.loads(state.get("last_error_message") or "")
        error = payload.get("error")
        return error if isinstance(error, dict) else {}
    except (ValueError, TypeError, AttributeError):
        return {}


def is_quota_pause_marker(state: dict | None) -> bool:
    if not isinstance(state, dict):
        return False
    return _marker(state).get("code") in {CATALOG_PAUSE, REQUEST_PAUSE}


def is_validation_pause_marker(state: dict | None) -> bool:
    if not isinstance(state, dict):
        return False
    marker = _marker(state)
    return (
        marker.get("code") == "antigravity_request_rejection"
        and marker.get("classification") in {"validation_required", "account_restricted"}
    )


def is_account_validation_blocked(account_key: str) -> bool:
    """Return True when this account is paused at ACCOUNT_SCOPE for VALIDATION_REQUIRED."""
    if not account_key:
        return False
    from .. import channel_state, cooldown

    resolved = channel_state.resolve(f"oauth:{account_key}")
    state = cooldown.get_exact_state(resolved, cooldown.ACCOUNT_SCOPE)
    if not is_validation_pause_marker(state):
        return False
    until = state.get("cooldown_until")
    if until == -1:
        return True
    return isinstance(until, (int, float)) and int(until) > int(time.time() * 1000)


def guard_account_validation(account_key: str) -> None:
    """Reject a prepared text or image request at the actual dispatch boundary."""
    if is_account_validation_blocked(account_key):
        from . import DispatchGuardError
        raise DispatchGuardError(403, "permission_error", "Antigravity account requires verification",
                                 code="antigravity_validation_required", scope="candidate")


def freeze_account_validation(
    account_key: str, signal: dict, *, expected_state_key: str | None = None,
    base_url: str | None = None, access_token: str | None = None,
) -> None:
    """Persist trusted validation evidence for the account/route that received it."""
    classification = signal.get("classification")
    if classification not in {"validation_required", "account_restricted"}:
        return
    from .. import channel_state, cooldown, oauth_manager
    from ..oauth import antigravity as provider

    with oauth_manager.account_generation_guard(expected_state_key) as current:
        if not current:
            return
        if expected_state_key is not None:
            account_key = channel_state.resolve(expected_state_key).removeprefix("oauth:")
        account = oauth_manager.get_account(account_key)
        if not account or oauth_manager.provider_of(account) != "antigravity":
            return
        base = provider.effective_request_base_url(account)
        if ((base_url is not None and base_url != base)
                or (access_token is not None and str(account.get("access_token") or "").strip() != access_token)):
            return
        key = expected_state_key or f"oauth:{account_key}"
        state = cooldown.get_exact_state(key, cooldown.ACCOUNT_SCOPE) or {}
        if state.get("cooldown_until") == -1:
            return  # Preserve an existing operator/rule freeze or recorded challenge.
        message = json.dumps({"error": {
            "code": "antigravity_request_rejection", "classification": classification,
            "baseUrl": base, "diagnostic": signal["diagnostic"],
        }}, separators=(",", ":"))
        cooldown.record_error(key, cooldown.ACCOUNT_SCOPE, message, cooldown_until=-1)


def clear_quota_pauses_for_credits(account_key: str) -> int:
    """Clear only exact-model quota pauses (never manual freezes or non-quota errors)."""
    from .. import channel_state, config, cooldown

    cleared = 0
    with config.serialized_updates(), channel_state.mutation_lock:
        resolved = channel_state.resolve(f"oauth:{account_key}")
        for entry in cooldown.snapshot():
            if entry["channel_key"] != resolved or entry["model"] == cooldown.ACCOUNT_SCOPE:
                continue
            model = entry["model"]
            state = cooldown.get_exact_state(resolved, model) or {}
            if state.get("cooldown_until") != -1 and not state.get("rule_id") and is_quota_pause_marker(state):
                until = state.get("cooldown_until")
                if isinstance(until, (int, float)) and until > int(time.time() * 1000):
                    _record_model_quota_exhausted_until(account_key, model, int(until))
                cooldown.clear(resolved, model, notify_recovered=False)
                cleared += 1
    return cleared


def _catalog_model_exhausted(account: dict, model: str) -> bool:
    from ..oauth import antigravity as provider

    base = provider.effective_request_base_url(account)
    catalog = account.get("account_model_catalog")
    if not isinstance(catalog, dict) or catalog.get("antigravityGenerationBaseUrl") != base:
        return False
    now = int(time.time() * 1000)
    for record in catalog.get("models") or []:
        if not isinstance(record, dict) or record.get("id") != model:
            continue
        sources = record.get("antigravitySources")
        if not isinstance(sources, list):
            return False
        source = next((s for s in sources if isinstance(s, dict) and s.get("baseUrl") == base), None)
        if not isinstance(source, dict):
            return False
        quota = normalize_quota_info(source.get("quotaInfo"))
        fraction = quota.get("remainingFraction")
        if fraction is None or fraction > 0.01:
            return False
        reset = quota.get("resetTime")
        if not reset:
            return True
        try:
            until = int(datetime.fromisoformat(reset.replace("Z", "+00:00")).timestamp() * 1000)
        except ValueError:
            return False
        return until > now
    return False


def should_inject_credits(
    account_key: str, model: str, *, force: bool = False,
) -> bool:
    """Return True when GOOGLE_ONE_AI credits should be injected for this model.

     Mirrors OpenAI's allowCredits design:
    - requires explicit per-account ``allowCredits=True`` and known/supported credits;
    - injects only when the model's normal quota is exhausted (either ``force=True``
      on a 429 retry or an active quota_exhausted window / catalog 0% observation).
    """
    from .. import oauth_manager, channel_state
    from ..oauth import quota_recovery

    trial = quota_recovery.current_trial()
    if (trial and trial.provider == "antigravity" and trial.attempt_model == model
            and channel_state.resolve(trial.state_key) == f"oauth:{account_key}"):
        return False  # Trial is evidence about included quota only.
    if not oauth_manager.antigravity_credits_usable(account_key):
        return False
    if force:
        return True
    account = oauth_manager.get_account(account_key) or {}
    now_ms = int(time.time() * 1000)
    exhausted_map = account.get("antigravity_quota_exhausted_until")
    if isinstance(exhausted_map, dict):
        until = exhausted_map.get(model)
        if isinstance(until, (int, float)) and until > now_ms:
            return True
    return _catalog_model_exhausted(account, model)


def _record_model_quota_exhausted_until(account_key: str, model: str, until_ms: int) -> None:
    from .. import config, oauth_manager

    def mutate(cfg: dict) -> None:
        for acc in cfg.get("oauthAccounts", []):
            if oauth_manager.provider_of(acc) == "antigravity" and oauth_manager._canonical_key(acc) == account_key:
                mapping = acc.get("antigravity_quota_exhausted_until")
                if not isinstance(mapping, dict):
                    mapping = {}
                now_ms = int(time.time() * 1000)
                mapping = {
                    k: int(v) for k, v in mapping.items()
                    if isinstance(k, str) and isinstance(v, (int, float)) and int(v) > now_ms
                }
                prev = mapping.get(model, 0)
                mapping[model] = max(int(until_ms), int(prev))
                acc["antigravity_quota_exhausted_until"] = mapping
                break

    try:
        config.update(mutate)
    except Exception:
        pass


def can_retry_429_with_credits(
    account_key: str, raw: Any, *, already_used_credits: bool = False,
) -> bool:
    """Whether a pre-commit 429 should immediately retry on the same account with GOOGLE_ONE_AI."""
    from .. import oauth_manager

    if already_used_credits:
        return False
    signal = parse_antigravity_429(raw)
    if signal["account_quota_exhausted"] or not signal["quota_exhausted"]:
        return False
    return oauth_manager.antigravity_credits_usable(account_key)


def credit_retry_available(
    raw: Any, *, account_key: str, expected_state_key: str | None = None,
    used_credits: bool = False, http_status: int = 429,
) -> bool:
    """Whether :func:`apply_request_429` would retry with credits; reads only, records nothing."""
    from .. import channel_state, oauth_manager

    if used_credits:
        return False
    signal = parse_antigravity_error(raw, http_status=http_status)
    if signal["stop_failover"] or signal["account_quota_exhausted"] or not signal["quota_exhausted"]:
        return False
    if expected_state_key is not None:
        account_key = channel_state.resolve(expected_state_key).removeprefix("oauth:")
    return oauth_manager.antigravity_credits_usable(account_key)


def apply_request_429(
    channel_key: str, model: str, raw: Any, *, account_key: str,
    expected_state_key: str | None = None, retry_after: Any = None,
    used_credits: bool = False, http_status: int = 429,
    base_url: str | None = None, allow_credit_retry: bool = True,
) -> bool:
    """Shared text/image 429 and validation-challenge policy.

    ``http_status`` defaults to 429 for existing callers; challenges can supply
    their actual 403. Unknown/challenge pauses are not quota markers and cannot
    be cleared by enabling credits. Caller owns pre-commit retry limits.

    Returns True when the caller should immediately retry on the same account
    with ``enabledCreditTypes=["GOOGLE_ONE_AI"]`` instead of advancing to the
    next candidate.
    """
    from .. import channel_state, config, cooldown, oauth_manager
    from ..oauth import antigravity as provider

    signal = parse_antigravity_error(raw, http_status=http_status, retry_after=retry_after)
    if signal["stop_failover"]:
        return False  # Request errors must not penalize accounts or spend credits.
    if signal["classification"] == "validation_required":
        freeze_account_validation(account_key, signal, expected_state_key=expected_state_key, base_url=base_url)
        return False
    with oauth_manager.account_generation_guard(expected_state_key) as current:
        if not current:
            return False
        if expected_state_key is not None:
            account_key = channel_state.resolve(expected_state_key).removeprefix("oauth:")
        account = oauth_manager.get_account(account_key)
        base = provider.effective_request_base_url(account) if account else None
        if (base_url is not None and base != base_url) or is_account_validation_blocked(account_key):
            return False  # A stale route or response must not change a validation freeze.
        if signal["account_quota_exhausted"]:
            try:
                oauth_manager.set_disabled_by_quota(account_key, None, observation={
                    "source": "antigravity_account_quota",
                    "reason": "INSUFFICIENT_G1_CREDITS_BALANCE",
                })
            except Exception as exc:
                # Preserve failover on a failed account-state write; never log
                # the upstream body or credentials here.
                print(f"[antigravity] quota disable failed: {type(exc).__name__}")
            return False
        delay = signal.get("retry_after")
        if delay is None:
            delay = parse_google_duration(retry_after)
        if delay is None or not 0 < delay <= MAX_RESET_SECONDS:
            windows = [int(w) for w in (config.get().get("errorWindows") or [1, 3, 5, 10, 15, 0]) if int(w) > 0]
            if signal["classification"] == "quota_exhausted":
                # Quota exhaustion without an explicit reset keeps the maximum
                # finite window; never permanent.
                delay = min(MAX_RESET_SECONDS, max(windows, default=15) * 60)
            else:
                # Transient/RPM 429s from Cloud Code often omit retryDelay;
                # start at the shortest finite window instead of locking 15m.
                delay = min(MAX_RESET_SECONDS, min(windows, default=1) * 60)
        until = int((time.time() + delay) * 1000)
        if (allow_credit_retry and signal["quota_exhausted"] and not used_credits
                and oauth_manager.antigravity_credits_usable(account_key)):
            _record_model_quota_exhausted_until(account_key, model, until)
            return True
        state = cooldown.get_state(channel_state.resolve(channel_key), model) or {}
        previous_until = state.get("cooldown_until")
        # In-flight errors cannot shorten another restriction or undo a manual
        # permanent freeze. Replacing our catalog pause with a refusal is safe:
        # subsequent listings will no longer own its recovery.
        if previous_until == -1:
            return False
        if (cooldown.is_blocked(channel_key, model)
                and _marker(state).get("code") not in {CATALOG_PAUSE, REQUEST_PAUSE}):
            return False
        if isinstance(previous_until, int) and (allow_credit_retry or _marker(state).get("code") != REQUEST_PAUSE):
            until = max(until, previous_until)
        code = REQUEST_PAUSE if signal["classification"] in {
            "quota_exhausted", "rate_limit",
        } else "antigravity_request_rejection"
        message = json.dumps({"error": {
            "code": code, "classification": signal["classification"], "baseUrl": base,
            "diagnostic": signal["diagnostic"],
        }}, separators=(",", ":"))
        cooldown.record_error(channel_key, model, message, cooldown_until=until)
        return False


def catalog_source(catalog: dict, base: str, model: str) -> dict:
    if catalog.get("antigravityGenerationBaseUrl") != base:
        return {}
    image_sources = catalog.get("antigravityImageQuotaSources") or {}
    sources = image_sources.get(model) if isinstance(image_sources, dict) else None
    if sources is None:
        for record in catalog.get("models") or []:
            if isinstance(record, dict) and record.get("id") == model:
                sources = record.get("antigravitySources")
                break
    return next((s for s in sources if isinstance(s, dict) and s.get("baseUrl") == base), {}) if isinstance(sources, list) else {}


def apply_fresh_catalog(account: dict, catalog: dict, *, expected_state_key: str, allow_credits: bool = True) -> None:
    """Act only on exact model quota from the unchanged generation endpoint.

    No valid future reset => display only, matching existing scoped quota policy.
    Endpoint presence alone (including a missing quotaInfo) proves no recovery.
    """
    from .. import channel_state, cooldown, media_config, oauth_manager
    from ..oauth import antigravity as provider, quota_recovery

    with oauth_manager.account_generation_guard(expected_state_key) as current:
        if not current:
            return
        key = channel_state.resolve(expected_state_key).removeprefix("oauth:")
        live = oauth_manager.get_account(key) or {}
        account_paused = live.get("disabled_reason") == "quota" and not live.get("enabled", True)
        if not account_paused and (not live.get("enabled", True) or live.get("disabled_reason")):
            return
        credits_usable = allow_credits and oauth_manager.antigravity_credits_usable(key)
        base = provider.effective_request_base_url(live)
        # Route changes during discovery invalidate quota applicability, not the
        # retained source metadata. Never choose a host from the catalog.
        if base != provider.effective_request_base_url(account) or catalog.get("antigravityGenerationBaseUrl") != base:
            return
        now = int(time.time() * 1000)
        models = set(live.get("models") or [])
        if media_config.oauth_state(live, "image")["enabled"]:
            models.update(media_config.account_models(live, "image"))
        for model in models.difference(live.get("disabledModels") or []):
            source = catalog_source(catalog, base, model)
            if source.get("disabled"):
                continue
            observed = source.get("observedAt")
            if type(observed) is not int or not 0 <= now - observed <= CATALOG_FRESH_MS:
                continue
            quota = normalize_quota_info(source.get("quotaInfo"))
            fraction = quota.get("remainingFraction")
            if fraction is None:
                continue
            if cooldown.is_blocked(expected_state_key, cooldown.ACCOUNT_SCOPE):
                continue
            state = cooldown.get_exact_state(expected_state_key, model) or {}
            if state.get("cooldown_until") == -1 or state.get("rule_id"):
                continue
            last_error_at = state.get("last_error_at")
            if type(last_error_at) is int and last_error_at >= observed:
                continue  # Even a same-ms refusal wins over a listing.
            marker = _marker(state)
            owned = marker.get("code") == CATALOG_PAUSE and marker.get("baseUrl") == base
            reset = quota.get("resetTime")
            until = int(datetime.fromisoformat(reset.replace("Z", "+00:00")).timestamp() * 1000) if reset else 0
            valid_window = 0 < until - now <= MAX_RESET_SECONDS * 1000
            if fraction > 0 or credits_usable:
                if owned and (valid_window or credits_usable):
                    cooldown.clear(expected_state_key, model, notify_recovered=False)
                elif (not account_paused and fraction > 0 and valid_window and isinstance(last_error_at, int)
                      and marker.get("code") == REQUEST_PAUSE and marker.get("classification") == "quota_exhausted"
                      and cooldown.is_blocked(expected_state_key, model)):
                    # Older markers did not record their route. Require a
                    # preceding successful catalog for this exact route/model;
                    # a first listing after a route change cannot retarget it.
                    old_source = catalog_source(account.get("account_model_catalog") or {}, base, model)
                    same_route = marker.get("baseUrl") == base or (
                        not marker.get("baseUrl") and type(old_source.get("observedAt")) is int
                        and old_source["observedAt"] <= last_error_at)
                    if same_route:
                        quota_recovery.offer(live, model=model, observed_at=observed,
                                             revisions={model: state["revision"]})
                continue
            if (cooldown.is_blocked(expected_state_key, model) and not owned) or not valid_window:
                continue
            message = json.dumps({"error": {"code": CATALOG_PAUSE, "baseUrl": base}}, separators=(",", ":"))
            cooldown.record_quota_pause(expected_state_key, model, message, cooldown_until=until)
