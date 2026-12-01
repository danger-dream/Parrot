"""AG quota-query witnesses shared by the existing monitor and manual controls."""
from __future__ import annotations

from dataclasses import dataclass

from .. import oauth_manager as manager, state_db
from ..management_control.oauth.contracts import credential_fingerprint, revision
from . import antigravity as provider


@dataclass(frozen=True)
class QuotaTarget:
    account_id: str
    state_key: str
    base_url: str
    load_url: str
    project_id: str
    scope: str

    @classmethod
    def from_account(cls, account: dict) -> QuotaTarget:
        account_id = manager.get_account_key(account)
        state_key = manager.account_state_key(account)
        base_url = provider.effective_request_base_url(account)
        load_url = provider.load_code_assist_url(base_url=base_url)
        project_id = str(account.get("project_id") or account.get("projectId") or "")
        return cls(account_id, state_key, base_url, load_url, project_id, revision((
            account_id, state_key, base_url, load_url, project_id, provider._mock_mode_enabled(), credential_fingerprint(account),
        )))

    def matches(self, account: dict | None) -> bool:
        return bool(account and manager.provider_of(account) == "antigravity" and self == self.from_account(account))

    def wire_route(self) -> dict:
        return {"base_url": self.base_url, "load_url": self.load_url}


_ERROR_KINDS = {
    "validation_required": "validationRequired", "unauthorized": "unauthorized",
    "forbidden": "forbidden", "rate_limited": "rateLimited", "server_error": "serverError",
    "timeout": "timeout", "invalid_response": "invalidResponse", "http_error": "httpError",
    "network": "network",
}


def safe_error(error: dict) -> str:
    return _ERROR_KINDS.get(error.get("kind"), "network")


def observation(target: QuotaTarget, started_ns: int, *, summary: dict | None = None,
                project: str = "", error: str | None = None) -> dict:
    queried_at = state_db.now_ms()
    return {"scope": target.scope, "started_ns": started_ns, "queried_at": queried_at, "error": error,
            "snapshot": {"summary": summary, "fetched_at": queried_at, "project": project} if summary is not None else None}


def attach_observation(usage: dict, target: QuotaTarget, started_ns: int) -> dict:
    summary = usage.pop("_ag_quota_summary", None)
    project = usage.pop("_ag_quota_project", "")
    error = (usage.get("antigravity") or {}).get("quota_error")
    if summary is not None or error:
        usage["_ag_query"] = observation(target, started_ns, summary=summary, project=project,
                                        error=safe_error(error) if error else None)
    return usage


def record_failure(target: QuotaTarget, started_ns: int, error: str, *, generation: int | None) -> None:
    with manager.account_generation_guard(target.state_key) as current:
        account = manager.get_account(target.account_id) if current else None
        if target.matches(account) and manager._quota_observation_generation(account) == generation:
            state_db.quota_save_antigravity_status(
                target.account_id, observation(target, started_ns, error=error),
                expected_state_key=target.state_key, email=account.get("email") or "",
            )
