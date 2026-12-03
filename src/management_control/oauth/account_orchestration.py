"""Shared OAuth identity, usage, and credential post-save orchestration."""

from __future__ import annotations

import asyncio
import copy
from threading import Thread

from src.management_auth.principal import Capability
from src.management_control.context import ManagementContext
from src.management_control.errors import ErrorField, ManagementError, ManagementErrorCode

from .models import OAuthProvider


# Telegram's 「🔐 重新登录」 supports every provider (oauth_menu.on_relogin).
_RELOGIN_PROVIDERS = frozenset(OAuthProvider)


class OAuthAccountOrchestrationControlMixin:
    """Transport-neutral account validation and post-save business effects."""

    @staticmethod
    def account_authentication_failed(account: dict) -> bool:
        """Only explicit authentication failures, not expiry/quota/network errors."""
        return account.get("disabled_reason") == "auth_error" or (
            account.get("provider") == "workbuddy" and account.get("workbuddy_relogin_required") is True
        ) or (
            account.get("provider") == "qoder" and account.get("qoder_relogin_required") is True
        ) or (
            account.get("provider") == "zhipu" and account.get("credential_mode") == "oauth"
            and account.get("management_status") == "relogin_required"
        )

    def _start_login_flow_for_provider(
        self, context, provider, *, realm=None, client_profile=None, site=None,
        relogin_account_id=None, pat=None, login_method="device", proxy_target=None,
    ):
        """Dispatch provider login after the public entry's capability check.

        Qoder owns device preparation/PAT options; other providers retain their
        existing login routing, error translation and audit ordering.
        """
        if provider is OAuthProvider.QODER or pat is not None:
            return self._start_qoder_login(context, provider, realm=realm, pat=pat, relogin_account_id=relogin_account_id,
                                           login_method=login_method, proxy_target=proxy_target)
        if login_method != "device":
            raise ManagementError(ManagementErrorCode.UNSUPPORTED_VALUE)
        relogin, realm, client_profile, site = self._prepare_login_context(
            provider, realm=realm, client_profile=client_profile, site=site,
            relogin_account_id=relogin_account_id,
        )
        from src.oauth import add_context
        # TG parity: a new account may pin its proxy route from the add page;
        # a relogin always keeps the existing account's routing.
        attempt = self._login_proxy_attempt(provider, proxy_target, relogin)
        with add_context.bind(None if relogin else attempt):
            if provider is OAuthProvider.ZHIPU:
                return self._flows.zhipu.start(context.actor.subject_id, site=site, **({"relogin": relogin} if relogin else {}))
            try:
                flow = (self._flows.workbuddy.start(context.actor.subject_id, realm=realm, client_profile=client_profile, relogin=relogin)
                        if relogin and provider is OAuthProvider.WORKBUDDY
                        else self._flows.start(context.actor.subject_id, provider, realm=realm, client_profile=client_profile)
                        if provider is OAuthProvider.WORKBUDDY
                        else self._flows.start(context.actor.subject_id, provider, relogin=relogin))
            except ManagementError:
                raise
            except Exception as exc:
                raise ManagementError(
                    ManagementErrorCode.UPSTREAM_ERROR, retryable=True,
                ) from exc
        self._audit(context, "oauth.login.start", provider.value)
        return flow

    @staticmethod
    def _login_proxy_attempt(provider, proxy_target, relogin):
        """Validate an add-page proxy selection exactly like Telegram/Qoder."""
        from src.oauth import add_context
        if proxy_target is None:
            return add_context.current()
        from src.proxy import manager
        manager.init()
        names = manager.expand_target(proxy_target) if isinstance(proxy_target, str) else None
        if relogin or not names or not all(manager.get_connector(name) is not None for name in names):
            raise ManagementError(ManagementErrorCode.VALIDATION_FAILED,
                fields=[ErrorField("proxyTarget", "INVALID_TARGET",
                                   "Unknown proxy target, or proxy selection with relogin")])
        return add_context.AddAttempt(target=proxy_target, provider=provider.value)

    def _prepare_login_context(self, provider: OAuthProvider, *, realm=None, client_profile=None,
                               site=None, relogin_account_id=None):
        """Validate the bound account and restore its login location before I/O.

        The public Control entry owns authorization and audit. Keep the exact
        account snapshot (including generation) for the flow's commit-time CAS.
        """
        relogin = None
        if relogin_account_id is not None:
            account = copy.deepcopy(self._account(relogin_account_id))
            if (self.backend.provider_of(account) != provider.value
                    or (provider is not OAuthProvider.QODER and not self.account_authentication_failed(account))
                    or provider not in _RELOGIN_PROVIDERS
                    or (provider is OAuthProvider.ZHIPU and account.get("credential_mode") != "oauth")):
                raise ManagementError(ManagementErrorCode.INVALID_OPERATION_STATE)
            relogin = {"target_key": relogin_account_id, "account": account}
            if provider is OAuthProvider.WORKBUDDY:
                realm = account.get("realm") or "cn"
                client_profile = account.get("workbuddy_client_profile") or "cli"
            elif provider is OAuthProvider.QODER:
                realm = account.get("realm") or "global"
            elif provider is OAuthProvider.ZHIPU:
                site = account["site"]
        if provider is OAuthProvider.ZHIPU:
            if site not in {"bigmodel", "zai"} or realm is not None or client_profile is not None:
                raise ManagementError(ManagementErrorCode.UNSUPPORTED_VALUE)
        else:
            if site is not None:
                raise ManagementError(ManagementErrorCode.UNSUPPORTED_VALUE)
            if provider is OAuthProvider.WORKBUDDY:
                realm = realm or "cn"
                from ...oauth.workbuddy.common import login_profile
                try:
                    client_profile = login_profile(realm, client_profile)
                    if relogin is None and client_profile == "ide":
                        raise ValueError("Legacy profile is only available for existing accounts")
                except ValueError:
                    raise ManagementError(ManagementErrorCode.UNSUPPORTED_VALUE,
                        fields=[ErrorField("clientProfile", "REGION_PROFILE_MISMATCH", "Unsupported WorkBuddy login region/profile")])
            elif provider is OAuthProvider.QODER:
                realm = realm or "global"
                if realm not in {"global", "cn"} or client_profile is not None:
                    raise ManagementError(ManagementErrorCode.UNSUPPORTED_VALUE)
            elif realm is not None or client_profile is not None:
                raise ManagementError(ManagementErrorCode.UNSUPPORTED_VALUE)
        return relogin, realm, client_profile, site

    def _ensure_legacy_identity_safe(self, entry: dict) -> None:
        """Preserve frozen XAI/Cursor email-fallback identity protection."""
        provider = self.backend.provider_of(entry)
        if provider not in {"xai", "cursor"}:
            return
        email = str(entry.get("email") or "")
        incoming_subject = str(entry.get("subject") or entry.get("sub") or "")
        for account in self.backend.list_accounts():
            if (
                self.backend.provider_of(account) != provider
                or str(account.get("email") or "") != email
            ):
                continue
            old_subject = str(account.get("subject") or account.get("sub") or "")
            if bool(old_subject) != bool(incoming_subject):
                raise ManagementError(
                    ManagementErrorCode.IDENTITY_CONFLICT,
                    f"{provider} legacy email fallback 会改变 canonical identity，请先移除或迁移旧账户",
                    fields=(ErrorField("credential", "LEGACY_IDENTITY_MIGRATION", email),),
                )

    def prepare_account_save(
        self,
        context: ManagementContext,
        entry: dict,
    ) -> tuple[str, dict] | None:
        """Validate identity before a caller stages any overwrite confirmation.

        This preflight does not write or reserve an account. Add/replace retain
        their commit-time guard because the account set can change while waiting.
        """
        self._require(context, Capability.SECRETS_WRITE)
        self._ensure_legacy_identity_safe(entry)
        return self.backend.find_exact_identity(entry)

    @staticmethod
    def _run_coroutine_sync(factory):
        """Run a coroutine from sync Control code, even under a caller event loop."""
        try:
            asyncio.get_running_loop()
            in_loop = True
        except RuntimeError:
            in_loop = False
        if not in_loop:
            # Outside ``except``: never chain provider failures to the probe.
            return asyncio.run(factory())
        result: list[object] = []
        failure: list[BaseException] = []

        def run() -> None:
            try:
                result.append(asyncio.run(factory()))
            except BaseException as exc:
                failure.append(exc)

        thread = Thread(target=run, daemon=True, name="oauth-control-async")
        thread.start()
        thread.join()
        if failure:
            raise failure[0]
        return result[0]

    @staticmethod
    def _notify_usage_stage(on_stage, name: str, payload=None) -> None:
        if on_stage is None:
            return
        try:
            on_stage(name, payload)
        except Exception:
            pass

    def _save_and_evaluate_usage(
        self,
        account_id: str,
        usage: dict,
        *,
        email: str | None = None,
        tolerate_evaluation_error: bool = False,
    ) -> tuple[dict, dict | None]:
        from src import oauth_manager
        bound = oauth_manager._exact_operation_target.get()
        if bound is not None:
            with oauth_manager.account_generation_guard(bound[1]) as current:
                if not current:
                    raise ValueError("OAuth account generation was deleted")
                oauth_manager.validate_usage_commit(account_id)
                return self._commit_usage(account_id, usage, email=email, tolerate_evaluation_error=tolerate_evaluation_error)
        return self._commit_usage(account_id, usage, email=email, tolerate_evaluation_error=tolerate_evaluation_error)

    def _commit_usage(self, account_id, usage, *, email=None, tolerate_evaluation_error=False):
        preserved = self.backend.preserve_antigravity_summary(account_id, usage)
        self.backend.quota_save(
            account_id,
            self.backend.flatten_usage(preserved),
            email=email if email is not None else self.backend.account_email(account_id),
        )
        try:
            quota_action = self.backend.evaluate_quota(account_id, preserved)
        except Exception as exc:
            if not tolerate_evaluation_error:
                raise
            print(f"[oauth-control] quota evaluate failed for {account_id}: {exc}")
            quota_action = None
        return preserved, quota_action

    def _refresh_usage_account(
        self,
        account_id: str,
        *,
        email: str | None = None,
        on_stage=None,
        tolerate_evaluation_error: bool = False,
    ) -> dict:
        """Own fetch, provider enrichment, persistence and quota evaluation."""
        account = self.backend.get_account(account_id)
        if account and self.backend.provider_of(account) == "antigravity":
            from src.oauth import antigravity as ag_provider
            if not ag_provider.is_oauth_enabled():
                raise ManagementError(
                    ManagementErrorCode.INVALID_OPERATION_STATE,
                    ag_provider.ANTIGRAVITY_DISABLED_MESSAGE,
                )
        provider = self.backend.provider_of(account_id)
        details = None
        detail_error = None
        if on_stage is None:
            usage = self._run_coroutine_sync(
                lambda: self.backend.fetch_usage_snapshot(account_id)
            )
        else:
            self._notify_usage_stage(on_stage, "usage_start")
            usage = self._run_coroutine_sync(
                lambda: self.backend.fetch_usage(account_id)
            )
            preserved = self.backend.preserve_antigravity_summary(account_id, usage)
            self.backend.quota_save(
                account_id,
                self.backend.flatten_usage(preserved),
                email=email if email is not None else self.backend.account_email(account_id),
            )
            usage = preserved
            self._notify_usage_stage(on_stage, "usage_done", usage)
            if provider == "openai":
                summary = (usage.get("openai") or {}).get("rate_limit_reset_credits")
                if not isinstance(summary, dict):
                    summary = usage.get("rate_limit_reset_credits")
                try:
                    available_count = int(summary.get("available_count")) if isinstance(summary, dict) else None
                except (TypeError, ValueError):
                    available_count = None
                if available_count is None or available_count > 0:
                    self._notify_usage_stage(on_stage, "reset_start", usage)
                try:
                    usage = self._run_coroutine_sync(
                        lambda: self.backend.enrich_openai_reset_credit_details(
                            account_id, usage,
                        )
                    )
                    details = (usage.get("openai") or {}).get("rate_limit_reset_credits")
                    if not isinstance(details, dict):
                        details = usage.get("rate_limit_reset_credits")
                    self._notify_usage_stage(on_stage, "reset_done", details)
                except Exception as exc:
                    detail_error = exc
                    usage = self.backend.preserve_openai_reset_details(account_id, usage)
                    details = (usage.get("openai") or {}).get("rate_limit_reset_credits")
                    if not isinstance(details, dict):
                        details = usage.get("rate_limit_reset_credits")
                    self._notify_usage_stage(on_stage, "reset_error", exc)

        usage, quota_action = self._save_and_evaluate_usage(
            account_id,
            usage,
            email=email,
            tolerate_evaluation_error=tolerate_evaluation_error,
        )
        return {
            "usage": usage,
            "reset_credit_details": details,
            "reset_credit_error": detail_error,
            "quota_action": quota_action,
        }

    def refresh_usage_now(
        self,
        context: ManagementContext,
        account_id: str,
        *,
        email: str | None = None,
        on_stage=None,
    ) -> dict:
        """Synchronous compatibility use case used by Telegram progress UI."""
        self._require(context, Capability.WRITE)
        self._legacy_account(account_id)
        try:
            result = self._refresh_usage_account(
                account_id,
                email=email,
                on_stage=on_stage,
                tolerate_evaluation_error=True,
            )
        except Exception as exc:
            return {"error": exc}
        self._audit(context, "oauth.usage.refresh", account_id)
        return result

    def save_and_evaluate_usage(
        self,
        context: ManagementContext,
        account_id: str,
        usage: dict,
        *,
        email: str | None = None,
    ) -> dict:
        """Persist an already-fetched provider snapshot and evaluate quota once."""
        self._require(context, Capability.WRITE)
        self._legacy_account(account_id)
        saved, quota_action = self._save_and_evaluate_usage(
            account_id,
            usage,
            email=email,
            tolerate_evaluation_error=True,
        )
        self._audit(context, "oauth.usage.snapshot.save", account_id)
        return {"usage": saved, "quota_action": quota_action}

    def _start_post_save_model_sync(self, account_id: str) -> dict:
        effects: dict = {
            "model_sync_future": None,
            "model_selection_before": None,
            "model_sync_error": None,
        }
        try:
            effects["model_selection_before"] = self.backend.account_model_selection(account_id)
            effects["model_sync_future"] = self.backend.start_account_model_refresh(account_id)
        except Exception as exc:
            effects["model_sync_error"] = exc
        return effects

    def start_post_save_model_sync(
        self,
        context: ManagementContext,
        account_id: str,
    ) -> dict:
        """Start the shared model-sync portion for legacy progress renderers."""
        self._require(context, Capability.WRITE)
        self._legacy_account(account_id)
        return self._start_post_save_model_sync(account_id)

    def _post_save_account_effects(
        self,
        account_id: str,
        entry: dict,
        *,
        usage: dict | None = None,
    ) -> dict:
        """Start model sync and run provider quota work after one successful save.

        Failures are observations rather than rollback triggers, matching the
        frozen handlers where the credential save remains committed and the UI
        reports that model/usage refresh can be retried later.
        """
        provider = self.backend.provider_of(entry)
        if provider == "zhipu":
            return self._post_save_zhipu_effects(account_id, entry, usage=usage)
        effects = self._start_post_save_model_sync(account_id)
        effects.update(usage=None, usage_error=None, quota_action=None, enrichment_error=None)

        if provider not in {"openai", "cursor", "workbuddy", "qoder"}:
            return effects
        try:
            if usage is None:
                refreshed = self._refresh_usage_account(
                    account_id,
                    email=str(entry.get("email") or self.backend.account_email(account_id)),
                    tolerate_evaluation_error=True,
                )
            else:
                saved, quota_action = self._save_and_evaluate_usage(
                    account_id,
                    usage,
                    email=str(entry.get("email") or self.backend.account_email(account_id)),
                    tolerate_evaluation_error=True,
                )
                refreshed = {"usage": saved, "quota_action": quota_action}
            effects.update(
                usage=refreshed.get("usage"),
                quota_action=refreshed.get("quota_action"),
            )
        except Exception as exc:
            effects["usage_error"] = exc
        return effects

    def run_post_save_account_effects(
        self,
        context: ManagementContext,
        account_id: str,
        entry: dict,
        *,
        usage: dict | None = None,
    ) -> dict:
        """Run the shared post-save use case when a renderer defers its start."""
        self._require(context, Capability.SECRETS_WRITE)
        self._legacy_account(account_id)
        return self._post_save_account_effects(account_id, entry, usage=usage)

    def _refresh_usage_worker(
        self,
        account_ids: list[str],
        *,
        continue_on_error: bool = False,
    ) -> dict:
        from src.oauth import antigravity as ag_provider

        results = []
        refreshed = failed = skipped = 0
        for account_id in account_ids:
            if (
                continue_on_error
                and self.backend.provider_of(account_id) == "antigravity"
                and not ag_provider.is_oauth_enabled()
            ):
                skipped += 1
                results.append({"accountId": account_id, "status": "skipped", "reason": "channel_disabled"})
                continue
            try:
                self._refresh_usage_account(account_id)
            except Exception as exc:
                if not continue_on_error:
                    raise
                if (isinstance(exc, ManagementError)
                        and exc.code is ManagementErrorCode.INVALID_OPERATION_STATE
                        and exc.message == ag_provider.ANTIGRAVITY_DISABLED_MESSAGE):
                    skipped += 1
                    results.append({"accountId": account_id, "status": "skipped", "reason": "channel_disabled"})
                    continue
                failed += 1
                results.append({"accountId": account_id, "status": "failed"})
                continue
            if (
                self.backend.provider_of(account_id) == "claude"
                and callable(getattr(self.backend, "claude_reset_status", None))
            ):
                try:
                    self._run_coroutine_sync(
                        lambda aid=account_id: self.backend.claude_reset_status(aid, "cedar_ember")
                    )
                except Exception:
                    pass
            refreshed += 1
            results.append({"accountId": account_id, "status": "refreshed"})
        out = {
            "accounts": results,
            "total": len(results),
            "refreshed": refreshed,
            "failed": failed,
        }
        if skipped:
            out["skipped"] = skipped
        return out

    def get_settings(self, context: ManagementContext):
        from src.management_control.oauth.models import CchMode, OAuthSettings
        from src.management_control.oauth.control import _revision

        self._require(context, Capability.READ)
        enabled, interval, threshold, mode, fingerprint_enabled = self.backend.get_settings()
        raw = (enabled, interval, threshold, mode, fingerprint_enabled)
        return OAuthSettings(
            enabled, interval, threshold, CchMode(mode), fingerprint_enabled, _revision(raw),
        )

    def update_settings(
        self,
        context: ManagementContext,
        *,
        quota_enabled: bool | None = None,
        interval_seconds: int | None = None,
        threshold_percent: float | None = None,
        cch_mode=None,
        antigravity_tls_fingerprint_enabled: bool | None = None,
        expected_revision: str | None = None,
    ):
        from src.management_auth.principal import AuthMethod

        self._require(context, Capability.WRITE)
        if context.actor.auth_method is AuthMethod.TELEGRAM_ADMIN:
            current = self.get_settings(context)
            if expected_revision and expected_revision != current.revision:
                raise ManagementError(ManagementErrorCode.REVISION_CONFLICT)
            if interval_seconds is not None and not 10 <= interval_seconds <= 86400:
                raise ManagementError(ManagementErrorCode.VALIDATION_FAILED)
            if threshold_percent is not None and not 1 <= threshold_percent <= 100:
                raise ManagementError(ManagementErrorCode.VALIDATION_FAILED)
            self.backend.update_settings(
                quota_enabled=quota_enabled,
                interval_seconds=interval_seconds,
                threshold_percent=threshold_percent,
                cch_mode=cch_mode.value if cch_mode else None,
                antigravity_tls_fingerprint_enabled=antigravity_tls_fingerprint_enabled,
            )
            self._audit(context, "oauth.settings.update", "oauthSettings")
            return self.get_settings(context)
        try:
            current = self.get_settings(context)
            if expected_revision and expected_revision != current.revision:
                raise ManagementError(ManagementErrorCode.REVISION_CONFLICT)
            if interval_seconds is not None and not 10 <= interval_seconds <= 86400:
                raise ManagementError(ManagementErrorCode.VALIDATION_FAILED)
            if threshold_percent is not None and not 1 <= threshold_percent <= 100:
                raise ManagementError(ManagementErrorCode.VALIDATION_FAILED)
            expected = (
                current.quota_monitor_enabled,
                current.quota_monitor_interval_seconds,
                current.quota_monitor_threshold_percent,
                current.cch_mode.value,
                current.antigravity_tls_fingerprint_enabled,
            )
            outcome = self.backend.update_settings_conditional(
                expected,
                quota_enabled=quota_enabled,
                interval_seconds=interval_seconds,
                threshold_percent=threshold_percent,
                cch_mode=cch_mode.value if cch_mode else None,
                antigravity_tls_fingerprint_enabled=antigravity_tls_fingerprint_enabled,
            )
            self._raise_conditional_status(outcome)
            result = self.get_settings(context)
        except BaseException:
            self._audit(context, "oauth.settings.update", "oauthSettings", "failed")
            raise
        self._audit(context, "oauth.settings.update", "oauthSettings")
        return result
