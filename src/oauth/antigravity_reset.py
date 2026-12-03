"""Explicit banked quota reset. A durable dispatch intent is never replayed."""
from __future__ import annotations

import asyncio
import copy
import time
import uuid
from datetime import datetime, timezone
from typing import Callable

from .. import cooldown, oauth_manager as manager, state_db
from ..antigravity import DispatchGuardError
from ..antigravity.quota import is_account_validation_blocked
from ..management_control.errors import ManagementError, ManagementErrorCode as Code
from ..management_control.oauth.contracts import revision
from . import antigravity as provider, antigravity_summary_cache as cache
from .antigravity_summary_cache import QuotaTarget

CACHE_FRESH_MS = 120_000
_HISTORY_LIMIT = 50


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _time(value: int | None) -> str | None:
    return datetime.fromtimestamp(value / 1000, timezone.utc).isoformat() if value is not None else None


def _owner(account: dict) -> str:
    # Do not relax an uncertain item on credential rotation, delete/readd or a route change.
    return revision(("antigravity", str(account.get("email") or "").strip().casefold()))


def _item(owner: str, reset_id: str) -> str:
    return revision((owner, reset_id))


def _head(journal: dict | None) -> dict:
    actions = (journal or {}).get("actions") or []
    return actions[-1] if actions else {}


def _live_account(target: QuotaTarget) -> dict:
    account = manager.get_account(target.account_id)
    if not target.matches(account):
        raise ManagementError(Code.REVISION_CONFLICT)
    return account


def _paused(account: dict) -> bool:
    if is_account_validation_blocked(manager.get_account_key(account)):
        return True
    reason = account.get("disabled_reason")
    return reason not in (None, "quota") or (not account.get("enabled", True) and reason != "quota")


def _operation_block(journal: dict | None) -> str | None:
    head = _head(journal)
    if head.get("status") == "uncertain":
        return "uncertain"
    if head and not head.get("finishedAt"):
        return "pending"
    return None


def _offer_reason(account: dict, target: QuotaTarget, snapshot: dict, reset: dict,
                  journal: dict | None, now: datetime, *, stale: bool = False) -> str | None:
    if blocked := _operation_block(journal):
        return blocked
    if stale:
        return "stale"
    if snapshot["summary"]["bankedResetsState"] != "present":
        return "invalid"
    if _paused(account):
        return "accountPaused"
    if not snapshot["project"]:
        return "projectMissing"
    if not target.project_id or snapshot["project"] != target.project_id:
        return "projectMismatch"
    if reset["claimable"] is not True:
        return "ineligible"
    expires = reset["expireTime"]
    if not expires:
        return "expiryUnknown"
    if datetime.fromisoformat(expires) <= now:
        return "expired"
    count = reset["remainingCount"]
    if count is not None and count <= 0:
        return "countExhausted"
    if journal is not None and "consumed_count" in journal:
        consumed = journal["consumed_count"]
        if count is None or consumed is None or count >= consumed:
            # A fresh read need not be read-after-write consistent.
            return "awaitingFreshCount"
    return None


def _offer(reset: dict, blocked: str | None) -> dict:
    return {**reset, "canPlan": blocked is None, "blockedReason": blocked}


def view(account: dict) -> dict:
    target = QuotaTarget.from_account(account)
    with manager.account_generation_guard(target.state_key) as current:
        if not current:
            raise ManagementError(Code.REVISION_CONFLICT)
        live = _live_account(target)
        owner = _owner(live)
        query = state_db.quota_antigravity_summary(target.account_id) or {}
        if query.get("scope") != target.scope:
            query = {}
        snapshot = query.get("snapshot")
        error = query.get("error")
        public_snapshot = None
        if snapshot:
            now = _now()
            stale = bool(error) or not 0 <= state_db.now_ms() - snapshot["fetched_at"] < CACHE_FRESH_MS
            summary = snapshot["summary"]
            records = summary["bankedResets"]
            public_snapshot = {
                "fetchedAt": _time(snapshot["fetched_at"]), "stale": stale,
                "bankedResetsState": summary["bankedResetsState"],
                "bankedResets": [_offer(r, _offer_reason(live, target, snapshot, r,
                    state_db.antigravity_reset_load(_item(owner, r["resetId"])), now, stale=stale))
                    for r in records] if records is not None else None,
                "modelAvailabilities": summary["modelAvailabilities"],
            }
        return {
            "accountId": target.account_id, "queryStatus": "failed" if error else "success" if query else "notQueried",
            "queriedAt": _time(query.get("queried_at")), "queryError": error, "snapshot": public_snapshot,
            "actions": state_db.antigravity_reset_history(owner),
        }


def _read(account: dict, target: QuotaTarget) -> tuple[dict | None, dict]:
    provider.require_oauth_enabled()
    started = time.time_ns()
    access = str(account.get("access_token") or "").strip()
    if not access:
        return None, cache.observation(target, started, error="missingToken")
    try:
        usage = provider.fetch_usage_sync(access, account_key=target.account_id, **target.wire_route())
    except provider.AntigravityOAuthDisabledError:
        raise
    except Exception as exc:
        return None, cache.observation(target, started, error=cache.safe_error(provider._safe_quota_error(exc)))
    cache.attach_observation(usage, target, started)
    return usage, usage.get("_ag_query") or cache.observation(target, started, error="invalidResponse")


def _publish_status(target: QuotaTarget, before: dict, live: dict, query: dict) -> bool:
    """Caller holds the exact account guard; publish data only, never recover."""
    if manager._quota_observation_generation(live) != manager._quota_observation_generation(before):
        return False
    return state_db.quota_save_antigravity_status(target.account_id, query, expected_state_key=target.state_key,
                                                 email=live.get("email") or "")


def refresh_status(account: dict) -> dict:
    provider.require_oauth_enabled()
    target = QuotaTarget.from_account(account)
    with manager.account_generation_guard(target.state_key) as current:
        if not current:
            raise ManagementError(Code.REVISION_CONFLICT)
        account = copy.deepcopy(_live_account(target))
    usage, query = _read(account, target)
    with manager.account_generation_guard(target.state_key) as current:
        if not current:
            raise ManagementError(Code.REVISION_CONFLICT)
        live = _live_account(target)
        if manager._quota_observation_generation(live) != manager._quota_observation_generation(account):
            raise ManagementError(Code.REVISION_CONFLICT)
        if usage is None:
            _publish_status(target, account, live, query)
        else:
            usage["_ag_query"] = query
            usage = manager.preserve_antigravity_cached_summary(target.account_id, usage)
            state_db.quota_save(target.account_id, manager.flatten_usage(usage), email=live.get("email"),
                                expected_state_key=target.state_key)
        return view(live)


def _select(account: dict, target: QuotaTarget, query: dict, reset_id: str, journal: dict | None,
            now: datetime) -> tuple[dict | None, str | None]:
    if query["error"]:
        return None, _operation_block(journal) or "queryFailed"
    snapshot = query["snapshot"]
    summary = snapshot["summary"]
    state = summary["bankedResetsState"]
    reset = next((r for r in summary["bankedResets"] or [] if r["resetId"] == reset_id), None)
    if not reset:
        return None, _operation_block(journal) or (state if state in {"invalid", "notSent"} else "notFound")
    return reset, _offer_reason(account, target, snapshot, reset, journal, now)


def prepare(account: dict, reset_id: str, *, clock: Callable[[], datetime]) -> tuple[dict, dict | None]:
    """Get a live read without Claim, materializing only a process-local plan."""
    target = QuotaTarget.from_account(account)
    owner = _owner(account)
    key = _item(owner, reset_id)
    with manager.account_generation_guard(target.state_key) as current:
        if not current:
            raise ManagementError(Code.REVISION_CONFLICT)
        account = copy.deepcopy(_live_account(target))
        if is_account_validation_blocked(target.account_id):
            return {"accountId": target.account_id, "available": False, "reason": "accountPaused",
                    "planToken": None, "expiresAt": None, "reset": None}, None
        before = state_db.antigravity_reset_load(key)
    _, query = _read(account, target)
    with manager.account_generation_guard(target.state_key) as current:
        if not current:
            raise ManagementError(Code.REVISION_CONFLICT)
        live = _live_account(target)
        latest = state_db.antigravity_reset_load(key)
        reset, blocked = _select(live, target, query, reset_id, latest, clock())
        published = False
        if latest == before and not _operation_block(latest):
            # This is still a read-only preflight. Do not replace credits, and
            # don't let a read racing a submitted Claim supersede its reply.
            published = _publish_status(target, account, live, query)
        if blocked is None and not published:
            raise ManagementError(Code.REVISION_CONFLICT)
        result = {"accountId": target.account_id, "available": blocked is None, "reason": blocked,
                  "planToken": None, "expiresAt": None, "reset": _offer(reset, blocked) if reset else None}
        if blocked:
            return result, None
        return result, {"target": target, "reset": reset, "project": query["snapshot"]["project"],
                        "head": _head(latest).get("requestId"), "owner": owner, "key": key}


def _restrictions(target: QuotaTarget, account: dict) -> tuple:
    channel_key = f"oauth:{target.account_id}"
    revisions = {e["model"]: (cooldown.get_exact_state(channel_key, e["model"]) or {}).get("revision")
                 for e in cooldown.active_entries() if e["channel_key"] == channel_key}
    return (account.get("enabled", True), account.get("disabled_reason"), manager._quota_observation_generation(account),
            copy.deepcopy(account.get("antigravity_quota_exhausted_until") or {}), revisions)


def _classify_claim(exc: Exception) -> tuple[str, str]:
    facts = provider._safe_quota_error(exc)
    # Only structured, explicit Google denials prove rejection. A bare proxy
    # error, 409, timeout, server error or redirect cannot authorize replay.
    denials = {400: {"INVALID_ARGUMENT", "FAILED_PRECONDITION"}, 401: {"UNAUTHENTICATED"},
               403: {"PERMISSION_DENIED", "VALIDATION_REQUIRED"}, 404: {"NOT_FOUND"},
               422: {"FAILED_PRECONDITION"}, 429: {"RESOURCE_EXHAUSTED"}}
    rejected = facts.get("status") in denials.get(facts.get("http_status"), ())
    return ("rejected" if rejected else "uncertain", cache.safe_error(facts))


def _save(key: str, journal: dict, previous: dict | None) -> None:
    try:
        saved = state_db.antigravity_reset_save(key, journal, expected=previous)
    except Exception as exc:
        # Before dispatch this stops the write. After it the durable intent
        # remains unresolved; a storage error never permits another attempt.
        raise ManagementError(Code.SERVICE_NOT_READY) from exc
    if not saved:
        raise ManagementError(Code.REVISION_CONFLICT)


def _finish(plan: dict, journal: dict, result: dict, *, consumed: bool = False) -> dict:
    value = {**journal, "actions": [*journal["actions"][:-1], result]}
    if consumed:
        value["consumed_count"] = plan["reset"]["remainingCount"]
    _save(plan["key"], value, journal)
    return value


def execute(plan: dict, *, expires_at: datetime, clock: Callable[[], datetime]) -> dict:
    """The caller already consumed the actor-bound plan before invoking any I/O."""
    target: QuotaTarget = plan["target"]
    reset_id = plan["reset"]["resetId"]
    deadline = min(expires_at, datetime.fromisoformat(plan["reset"]["expireTime"]))
    with manager.account_generation_guard(target.state_key) as current:
        if not current:
            raise ManagementError(Code.REVISION_CONFLICT)
        account = copy.deepcopy(_live_account(target))
        if clock() >= deadline or _paused(account) or provider._mock_mode_enabled():
            raise ManagementError(Code.INVALID_OPERATION_STATE)
        previous = state_db.antigravity_reset_load(plan["key"])
        if _head(previous).get("requestId") != plan["head"] or _operation_block(previous):
            raise ManagementError(Code.REVISION_CONFLICT)
    _, query = _read(account, target)
    with manager.account_generation_guard(target.state_key) as current:
        if not current:
            raise ManagementError(Code.REVISION_CONFLICT)
        live = _live_account(target)
        if state_db.antigravity_reset_load(plan["key"]) != previous:
            raise ManagementError(Code.REVISION_CONFLICT)
        if not _publish_status(target, account, live, query):
            raise ManagementError(Code.REVISION_CONFLICT)
        now = clock()
        if now >= deadline:
            raise ManagementError(Code.INVALID_OPERATION_STATE)
        if query["error"]:
            raise ManagementError(Code.UPSTREAM_TIMEOUT if query["error"] == "timeout" else Code.UPSTREAM_ERROR)
        selected, blocked = _select(live, target, query, reset_id, previous, now)
        if blocked or selected != plan["reset"] or query["snapshot"]["project"] != plan["project"]:
            raise ManagementError(Code.REVISION_CONFLICT)
        started = time.time_ns()
        restrictions = _restrictions(target, live)
        record = {
            "requestId": str(uuid.uuid4()), "resetId": reset_id, "status": "pending", "reason": None,
            "startedAt": _now().isoformat(), "finishedAt": None, "quotaUpdate": "notAttempted",
            "catalogUpdate": "notAttempted", "recovery": "notAttempted",
        }
        prior_actions = (previous or {}).get("actions", [])
        journal = {**(previous or {}), "owner": plan["owner"], "actions": [*prior_actions, record][-_HISTORY_LIMIT:]}
        # Durable CAS under the existing account-generation guard is the
        # dispatch boundary. A crash after it is uncertain unless a local
        # last-send guard explicitly proves that dispatch did not happen.
        _save(plan["key"], journal, previous)
    try:
        summary = provider.claim_banked_quota_reset_sync(
            str(account["access_token"]).strip(), account_key=target.account_id, base_url=target.base_url,
            project_id=plan["project"], reset_id=reset_id, request_id=record["requestId"],
        )
    except Exception as exc:
        if isinstance(exc, provider.AntigravityOAuthDisabledError):
            # The local switch guard runs before sending Claim. Close the
            # journal without consuming/locking the card or inventing an
            # upstream error; the existing rejected response is retryable
            # through a fresh plan after the channel is enabled again.
            status, reason = "rejected", None
        elif isinstance(exc, DispatchGuardError) and exc.code == "antigravity_validation_required":
            # This is the local last-send guard, so no Claim reached Google.
            status, reason = "rejected", "validationRequired"
        else:
            status, reason = _classify_claim(exc)
        result = {**record, "status": status, "reason": reason, "finishedAt": _now().isoformat()}
        _finish(plan, journal, result)
        return result

    result = {**record, "status": "succeeded", "quotaUpdate": "unknown", "catalogUpdate": "unknown", "recovery": "unknown"}
    # Persist consumption before any fallible account/cache/catalog effect.
    journal = _finish(plan, journal, result, consumed=True)
    effects = _update_after_claim(target, account, restrictions, summary, started, plan["project"])
    result = {**result, **effects, "finishedAt": _now().isoformat()}
    _finish(plan, journal, result)
    return result


def _update_after_claim(target: QuotaTarget, account: dict, restrictions: tuple, summary: dict,
                        started: int, project: str) -> dict:
    def conflict() -> str | None:
        live = manager.get_account(target.account_id)
        if not target.matches(live):
            return "identityChanged"
        observed = _restrictions(target, live)
        if (observed[:-1] != restrictions[:-1]
                or any(value is not restrictions[-1].get(model) for model, value in observed[-1].items())
                or (state_db.quota_antigravity_summary(target.account_id) or {}).get("started_ns", 0) > started):
            return "newerQuotaState"
        return None

    try:
        with manager.account_generation_guard(target.state_key) as current:
            reason = conflict() if current else "identityChanged"
            if reason:
                return {"reason": reason}
            usage = provider.empty_usage()
            row = state_db.quota_load(target.account_id) or {}
            if row.get("account_key") == target.account_id and (row.get("antigravity_summary") or {}).get("usage_scope") == target.scope:
                usage = manager._raw_usage_from_flat(row) or usage
            usage.setdefault("antigravity", {}).pop("quota_error", None)
            provider.apply_quota_groups(usage, summary["groups"])
            usage["_ag_query"] = cache.observation(target, started, summary=summary, project=project)
            saved = state_db.quota_save(target.account_id, manager.flatten_usage(usage), email=account.get("email"),
                                        expected_state_key=target.state_key)
            if not saved:
                return {"reason": "cacheWriteFailed"}
    except Exception:
        return {"reason": "cacheWriteFailed"}
    try:
        effects = asyncio.run(manager.refresh_antigravity_catalog_after_reset(
            target.account_id, account, base_url=target.base_url, expected_state_key=target.state_key, conflict=conflict,
        ))
    except Exception:
        effects = {"reason": "catalogRefreshFailed"}
    return {"quotaUpdate": "updated", **effects}
