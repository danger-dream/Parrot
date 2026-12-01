"""Transport-neutral permissions, audit and single confirmation for AG resets."""
from datetime import datetime

import anyio

from src.async_owned import await_owned

from src.management_auth import Capability
from src.management_control.errors import ManagementError, ManagementErrorCode as Code

_KIND = "antigravity-reset"


class AntigravityControlMixin:
    def _antigravity_account(self, account_id: str) -> dict:
        account = self._account(account_id)
        if self.backend.provider_of(account) != "antigravity":
            raise ManagementError(Code.UNSUPPORTED_VALUE)
        return account

    def get_antigravity(self, context, account_id: str) -> dict:
        self._require(context, Capability.READ)
        return self.backend.antigravity_reset_view(self._antigravity_account(account_id))

    @staticmethod
    def _require_antigravity_enabled() -> None:
        from src.oauth import antigravity as ag_provider
        if not ag_provider.is_oauth_enabled():
            raise ManagementError(
                Code.INVALID_OPERATION_STATE,
                ag_provider.ANTIGRAVITY_DISABLED_MESSAGE,
            )

    def refresh_antigravity_status(self, context, account_id: str) -> dict:
        self._require(context, Capability.WRITE)
        self._require_antigravity_enabled()
        value = self.backend.antigravity_reset_refresh(self._antigravity_account(account_id))
        self._audit(context, "oauth.antigravity.refresh-status", account_id,
                    "failed" if value["queryStatus"] == "failed" else "succeeded")
        return value

    def plan_antigravity_reset(self, context, account_id: str, reset_id: str) -> dict:
        self._require(context, Capability.DESTRUCTIVE)
        self._require_antigravity_enabled()
        result, payload = self.backend.antigravity_reset_prepare(self._antigravity_account(account_id), reset_id, clock=self._clock)
        if payload is not None:
            token, plan = self._antigravity_reset_plans.create(actor_subject_id=context.actor.subject_id,
                kind=_KIND, revision=payload["target"].scope, payload=payload)
            result.update(planToken=token, expiresAt=min(plan.expires_at, datetime.fromisoformat(payload["reset"]["expireTime"])))
        self._audit(context, "oauth.antigravity-reset.plan", account_id, "succeeded" if payload else "unavailable")
        return result

    async def execute_antigravity_reset_async(self, context, account_id: str, token: str) -> dict:
        return await await_owned(anyio.to_thread.run_sync(self.execute_antigravity_reset, context, account_id, token))

    def execute_antigravity_reset(self, context, account_id: str, token: str) -> dict:
        self._require(context, Capability.DESTRUCTIVE)
        self._require_antigravity_enabled()
        owner = {"actor_subject_id": context.actor.subject_id, "kind": _KIND}
        plan = self._antigravity_reset_plans.inspect(token, **owner)
        if plan.payload["target"].account_id != account_id:
            raise ManagementError(Code.INVALID_OPERATION_STATE)
        plan = self._antigravity_reset_plans.consume(token, **owner)
        try:
            result = self.backend.antigravity_reset_execute(plan.payload, expires_at=plan.expires_at, clock=self._clock)
        except Exception:
            self._audit(context, "oauth.antigravity-reset.execute", account_id, "failed")
            raise
        self._audit(context, "oauth.antigravity-reset.execute", account_id, result["status"])
        return result
