"""Authoritative adapters from OAuth controls to the existing domain modules."""

from __future__ import annotations

import asyncio
import copy
import json
from typing import Iterable

from src import affinity, config, cooldown, load_balancing, log_db, oauth_manager, state_db
from src.cursor_bridge import catalog as cursor_model_catalog
from src.oauth import antigravity as antigravity_provider
from src.oauth import cursor as cursor_provider
from src.oauth import openai as openai_provider
from src.oauth import xai as xai_provider
from src.oauth.openai_import import OpenAIImportCandidate, parse_openai_import_payload
from ..errors import ManagementError, ManagementErrorCode


class OAuthBackend:
    """Small, patch-friendly wrapper over the repository's existing OAuth APIs."""

    def __init__(self, *, settings_control=None) -> None:
        if settings_control is None:
            from ..system.settings import DEFAULT_SETTINGS_CONTROL
            settings_control = DEFAULT_SETTINGS_CONTROL
        self._settings_control = settings_control

    def config_snapshot(self) -> dict:
        return copy.deepcopy(config.get())

    def list_accounts(self) -> list[dict]:
        return oauth_manager.list_accounts()

    def get_account(self, account_id: str) -> dict | None:
        return oauth_manager.get_account(account_id)

    def get_account_exact(self, account_id: str) -> dict | None:
        """Management IDs accept only exact canonical equality, never TG aliases."""
        matches = [
            account for account in oauth_manager.list_accounts()
            if oauth_manager.get_account_key(account) == account_id
        ]
        return matches[0] if len(matches) == 1 else None

    def account_id(self, account: dict) -> str:
        return oauth_manager.get_account_key(account)

    def provider_of(self, account_or_id: dict | str) -> str:
        return oauth_manager.provider_of(account_or_id)

    def resolve_account_id(self, value: str | None) -> str | None:
        return oauth_manager.resolve_account_key(value)

    def resolve_account_id_or_none(self, value: str | None) -> str | None:
        try:
            return oauth_manager.resolve_account_key(value)
        except oauth_manager.AmbiguousOAuthAccountKey:
            return None

    def account_email(self, account_id: str) -> str:
        return oauth_manager.account_key_to_email(account_id)

    def find_exact_identity(self, entry: dict) -> tuple[str, dict] | None:
        return oauth_manager.find_exact_identity(entry)

    def add_account_if_absent(self, entry: dict) -> dict:
        try:
            return oauth_manager.add_account_if_identity_absent(entry)
        except antigravity_provider.AntigravityOAuthDisabledError:
            raise ManagementError(ManagementErrorCode.INVALID_OPERATION_STATE,
                                  antigravity_provider.ANTIGRAVITY_DISABLED_MESSAGE) from None

    def commit_import_conditional(
        self,
        expected_accounts: list[dict],
        candidates: tuple[dict, ...],
        choices: dict[str, str],
    ) -> dict:
        """Delegate one-candidate import CAS/publication to the OAuth domain."""
        try:
            return oauth_manager.commit_import_batch_if_unchanged(
                expected_accounts, candidates, choices,
            )
        except antigravity_provider.AntigravityOAuthDisabledError:
            raise ManagementError(ManagementErrorCode.INVALID_OPERATION_STATE,
                                  antigravity_provider.ANTIGRAVITY_DISABLED_MESSAGE) from None

    def replace_exact_identity(self, account_id: str, entry: dict) -> dict:
        try:
            return oauth_manager.replace_exact_identity(account_id, entry)
        except antigravity_provider.AntigravityOAuthDisabledError:
            raise ManagementError(ManagementErrorCode.INVALID_OPERATION_STATE,
                                  antigravity_provider.ANTIGRAVITY_DISABLED_MESSAGE) from None

    def replace_exact_identity_conditional(
        self, account_id: str, entry: dict, expected_account: dict | None, *, authenticated_login: bool = False,
    ) -> dict:
        try:
            return oauth_manager.replace_exact_identity(
                account_id, entry, expected_account=expected_account, authenticated_login=authenticated_login,
            )
        except antigravity_provider.AntigravityOAuthDisabledError:
            raise ManagementError(ManagementErrorCode.INVALID_OPERATION_STATE,
                                  antigravity_provider.ANTIGRAVITY_DISABLED_MESSAGE) from None

    def delete_account(self, account_id: str) -> None:
        oauth_manager.delete_account(account_id)

    def delete_account_conditional(self, account_id: str, expected_account: dict) -> dict:
        return oauth_manager.delete_account_if_unchanged(account_id, expected_account)

    def delete_invalid_accounts_conditional(
        self,
        expected_accounts: tuple[tuple[str, dict], ...],
    ) -> dict:
        """Delegate one-candidate config/LB delete and post-publish cleanup."""
        return oauth_manager.delete_invalid_accounts_batch_if_unchanged(
            expected_accounts,
        )

    def update_account_conditional(
        self,
        account_id: str,
        expected_account: dict,
        *,
        display_name: str | None = None,
        enabled: bool | None = None,
        max_concurrent: int | None = None,
        allow_credits: bool | None = None,
    ) -> dict:
        def mutate(account: dict) -> None:
            # This callback runs inside the domain config.update transaction.
            if enabled is True and self.provider_of(account) == "antigravity":
                if not antigravity_provider.is_oauth_enabled():
                    raise ManagementError(ManagementErrorCode.INVALID_OPERATION_STATE,
                                          antigravity_provider.ANTIGRAVITY_DISABLED_MESSAGE)
            if display_name is not None:
                if display_name:
                    account["label"] = display_name
                else:
                    account.pop("label", None)
            if enabled is not None:
                account["enabled"] = bool(enabled)
                account["disabled_reason"] = None if enabled else "user"
                account["disabled_until"] = None
                account.pop("quota_observation", None)
            if max_concurrent is not None:
                account["maxConcurrent"] = max(0, int(max_concurrent or 0))
            if allow_credits is not None:
                account["allowCredits"] = allow_credits

        return oauth_manager.mutate_account_if_unchanged(
            account_id, expected_account, mutate,
        )

    def update_account_models_conditional(
        self,
        account_id: str,
        expected_account: dict,
        *,
        visible_models: set[str],
        disabled_models: set[str],
    ) -> dict:
        def mutate(account: dict) -> None:
            hidden = oauth_manager.account_disabled_models(account) - visible_models
            field = (
                "cursor_disabled_models"
                if oauth_manager.provider_of(account) == "cursor"
                else "disabledModels"
            )
            account[field] = sorted(hidden | disabled_models)

        return oauth_manager.mutate_account_if_unchanged(
            account_id, expected_account, mutate,
        )

    def update_cursor_model_setting_conditional(
        self,
        account_id: str,
        expected_account: dict,
        *,
        model_id: str,
        enabled: bool,
    ) -> dict:
        def mutate(account: dict) -> None:
            disabled = oauth_manager.cursor_max_context_disabled_models(account)
            if enabled:
                disabled.discard(model_id)
            else:
                disabled.add(model_id)
            account["cursor_max_context_disabled_models"] = sorted(disabled)
            account.pop("cursor_max_context_models", None)

        return oauth_manager.mutate_account_if_unchanged(
            account_id, expected_account, mutate,
        )

    def set_enabled(
        self,
        account_id: str,
        enabled: bool,
        *,
        reason: str | None = None,
    ) -> None:
        try:
            oauth_manager.set_enabled(account_id, enabled, reason=reason)
        except antigravity_provider.AntigravityOAuthDisabledError:
            raise ManagementError(ManagementErrorCode.INVALID_OPERATION_STATE,
                                  antigravity_provider.ANTIGRAVITY_DISABLED_MESSAGE) from None

    def update_max_concurrent(self, account_id: str, value: int) -> None:
        oauth_manager.update_max_concurrent(account_id, value)

    async def force_refresh(self, account_id: str) -> str:
        return await oauth_manager.force_refresh(account_id)

    async def fetch_usage(self, account_id: str) -> dict:
        try:
            if oauth_manager.provider_of(account_id) == "claude":
                return await oauth_manager.fetch_usage(account_id, fresh=True)
            return await oauth_manager.fetch_usage(account_id)
        except antigravity_provider.AntigravityOAuthDisabledError:
            raise ManagementError(ManagementErrorCode.INVALID_OPERATION_STATE,
                                  antigravity_provider.ANTIGRAVITY_DISABLED_MESSAGE) from None

    async def fetch_usage_snapshot(self, account_id: str) -> dict:
        try:
            if oauth_manager.provider_of(account_id) == "claude":
                return await oauth_manager.fetch_usage_snapshot(account_id, fresh=True)
            return await oauth_manager.fetch_usage_snapshot(account_id)
        except antigravity_provider.AntigravityOAuthDisabledError:
            raise ManagementError(ManagementErrorCode.INVALID_OPERATION_STATE,
                                  antigravity_provider.ANTIGRAVITY_DISABLED_MESSAGE) from None

    def flatten_usage(self, usage: dict) -> dict:
        return oauth_manager.flatten_usage(usage)

    def usage_from_quota_row(self, row: dict) -> dict:
        return oauth_manager.usage_from_quota_row(row)

    def preserve_antigravity_summary(self, account_id: str, usage: dict) -> dict:
        return oauth_manager.preserve_antigravity_cached_summary(account_id, usage)

    def preserve_openai_reset_details(self, account_id: str, usage: dict) -> dict:
        return oauth_manager.preserve_openai_reset_credit_details(account_id, usage)

    def evaluate_quota(self, account_id: str, usage: dict) -> dict | None:
        return oauth_manager.evaluate_and_toggle_by_usage(account_id, usage)

    def evaluate_cached_quota(self, account_id: str) -> dict | None:
        return oauth_manager.evaluate_and_toggle_by_cached_quota(account_id)

    def quota_load(self, account_id: str) -> dict | None:
        return state_db.quota_load(account_id)

    def quota_save(self, account_id: str, usage: dict, *, email: str | None = None) -> None:
        state_db.quota_save(account_id, usage, email=email)

    def now_ms(self) -> int:
        return state_db.now_ms()

    def cooldown_entries(self) -> list[dict]:
        return cooldown.active_entries()

    def cooldown_state(self, channel_key: str, model_id: str) -> dict | None:
        return cooldown.get_state(channel_key, model_id)

    def clear_errors(self, account_id: str, model_id: str | None = None) -> None:
        cooldown.clear(f"oauth:{account_id}", model_id)

    def clear_all_errors(self) -> int:
        channel_keys = sorted({
            entry["channel_key"]
            for entry in cooldown.active_entries()
            if str(entry.get("channel_key") or "").startswith("oauth:")
        })
        for channel_key in channel_keys:
            cooldown.clear(channel_key, model=None)
        return len(channel_keys)

    def clear_affinity(self, account_id: str) -> None:
        channel_key = f"oauth:{account_id}"
        affinity.delete_by_channel(channel_key)
        affinity.client_delete_by_channel(channel_key)

    def account_model_selection(self, account_or_id: dict | str) -> dict:
        return oauth_manager.account_model_selection(account_or_id)

    def account_disabled_models(self, account_or_id: dict | str) -> set[str]:
        return oauth_manager.account_disabled_models(account_or_id)

    def set_account_model_disabled(self, account_id: str, model_id: str, disabled: bool) -> bool:
        return oauth_manager.set_account_model_disabled(account_id, model_id, disabled)

    def set_account_disabled_models(
        self,
        account_id: str,
        models: Iterable[str],
        *,
        visible_models: Iterable[str] | None = None,
    ) -> set[str]:
        return oauth_manager.set_account_disabled_models(
            account_id, models, visible_models=visible_models,
        )

    def cursor_disabled_models(self, account_or_id: dict | str) -> set[str]:
        return oauth_manager.cursor_disabled_models(account_or_id)

    def set_cursor_disabled_models(
        self,
        account_id: str,
        models: Iterable[str],
        *,
        visible_models: Iterable[str] | None = None,
    ) -> set[str]:
        return oauth_manager.set_cursor_disabled_models(
            account_id, models, visible_models=visible_models,
        )

    def cursor_max_context_default(self, account_or_id: dict | str, model_id: str) -> bool:
        return oauth_manager.cursor_max_context_default(account_or_id, model_id)

    def set_cursor_max_context_default(self, account_id: str, model_id: str, enabled: bool) -> bool:
        return oauth_manager.set_cursor_max_context_default(account_id, model_id, enabled)

    async def refresh_account_models(self, account_id: str, *, expected_state_key: str | None = None) -> dict:
        return await oauth_manager.refresh_account_models(account_id, expected_state_key=expected_state_key)

    def start_account_model_refresh(self, account_id: str):
        return oauth_manager.start_account_model_refresh(account_id)

    def antigravity_reset_view(self, account: dict) -> dict:
        from src.oauth import antigravity_reset
        return antigravity_reset.view(account)

    def antigravity_reset_refresh(self, account: dict) -> dict:
        from src.oauth import antigravity_reset
        try:
            return antigravity_reset.refresh_status(account)
        except antigravity_provider.AntigravityOAuthDisabledError:
            raise ManagementError(ManagementErrorCode.INVALID_OPERATION_STATE,
                                  antigravity_provider.ANTIGRAVITY_DISABLED_MESSAGE) from None

    def antigravity_reset_prepare(self, account: dict, reset_id: str, *, clock):
        from src.oauth import antigravity_reset
        try:
            return antigravity_reset.prepare(account, reset_id, clock=clock)
        except antigravity_provider.AntigravityOAuthDisabledError:
            raise ManagementError(ManagementErrorCode.INVALID_OPERATION_STATE,
                                  antigravity_provider.ANTIGRAVITY_DISABLED_MESSAGE) from None

    def antigravity_reset_execute(self, plan: dict, *, expires_at, clock) -> dict:
        from src.oauth import antigravity_reset
        try:
            return antigravity_reset.execute(plan, expires_at=expires_at, clock=clock)
        except antigravity_provider.AntigravityOAuthDisabledError:
            raise ManagementError(ManagementErrorCode.INVALID_OPERATION_STATE,
                                  antigravity_provider.ANTIGRAVITY_DISABLED_MESSAGE) from None

    async def claude_reset_status(self, account_id: str, program: str) -> dict:
        from src.oauth import claude_reset
        try:
            return await claude_reset.status(account_id, program)
        except ValueError as exc:
            if str(exc) != "stale_credentials":
                raise
            return await claude_reset.status(account_id, program)

    def claude_reset_eligibility(self, status: dict, program: str, grant_id: str | None = None):
        from src.oauth import claude_reset
        return claude_reset.eligibility(status, program, grant_id)

    def claude_reset_select_grant(self, status: dict, grant_id: str | None = None):
        from src.oauth import claude_reset
        return claude_reset.select_cedar_grant(status, grant_id)

    async def claude_reset_redeem(self, account_id: str, program: str, **kwargs) -> dict:
        from src.oauth import claude_reset
        return await claude_reset.redeem(account_id, program, **kwargs)

    def reset_quota(self, account_id: str) -> dict:
        return oauth_manager.reset_quota(account_id)

    async def redeem_openai_reset_credit(self, account_id: str, idempotency_key: str,
                                         credit_id: str | None = None) -> dict:
        kwargs = {"credit_id": credit_id} if credit_id else {}
        return await oauth_manager.redeem_openai_rate_limit_reset_credit(
            account_id, idempotency_key=idempotency_key, **kwargs,
        )

    def reorder_accounts_conditional(
        self, expected_account_ids: list[str], account_ids: list[str],
    ) -> dict:
        return oauth_manager.reorder_accounts_if_unchanged(
            expected_account_ids, account_ids,
        )

    def reorder_accounts(self, account_ids: list[str]) -> None:
        wanted = list(account_ids)

        def mutate(cfg: dict) -> None:
            accounts = cfg.get("oauthAccounts", [])
            by_id = {oauth_manager.get_account_key(account): account for account in accounts}
            cfg["oauthAccounts"] = [by_id[item] for item in wanted]

        config.update(mutate)

    def reorder_accounts_preserving_unlisted(self, account_ids: list[str]) -> None:
        order = {account_id: index for index, account_id in enumerate(account_ids)}

        def mutate(cfg: dict) -> None:
            accounts = list(cfg.get("oauthAccounts") or [])
            ordered = [
                account for account in accounts
                if oauth_manager.get_account_key(account) in order
            ]
            ordered.sort(
                key=lambda account: order.get(
                    oauth_manager.get_account_key(account), 10**9,
                )
            )
            rest = [
                account for account in accounts
                if oauth_manager.get_account_key(account) not in order
            ]
            cfg["oauthAccounts"] = ordered + rest

        config.update(mutate)

    def update_account_display_name(self, account_id: str, display_name: str | None) -> None:
        def mutate(cfg: dict) -> None:
            for account in cfg.get("oauthAccounts", []):
                if oauth_manager.get_account_key(account) != account_id:
                    continue
                if display_name:
                    account["label"] = display_name
                else:
                    account.pop("label", None)
                return
            raise ValueError("OAuth account not found")

        config.update(mutate)

    @staticmethod
    def _settings_from(cfg: dict) -> tuple[bool, int, float, str, bool]:
        quota = cfg.get("quotaMonitor") or {}
        raw_mode = str(cfg.get("cchMode") or "disabled").strip().lower()
        # Frozen TG treats every historical/non-dynamic value (including
        # ``static``) as disabled.  Keep that fallback at the API boundary.
        mode = raw_mode if raw_mode in {"disabled", "dynamic"} else "disabled"
        from ...oauth import antigravity as ag_provider

        fp_enabled, _ = ag_provider.resolve_tls_fingerprint(cfg.get("antigravityOAuth"))
        return (
            bool(quota.get("enabled", False)),
            int(quota.get("intervalSeconds", 60) or 60),
            float(quota.get("disableThresholdPercent", 95) or 95),
            mode,
            fp_enabled,
        )

    def get_settings(self) -> tuple[bool, int, float, str, bool]:
        return self._settings_from(config.get())

    def _quota_mutator(self, quota_enabled, interval_seconds, threshold_percent):
        return self._settings_control.quota_monitor_mutator({
            key: value for key, value in (
                ("enabled", quota_enabled),
                ("intervalSeconds", interval_seconds),
                ("thresholdPercent", threshold_percent),
            ) if value is not None
        })

    @staticmethod
    def _apply_antigravity_tls_fingerprint(cfg: dict, enabled: bool) -> None:
        from ...oauth import antigravity as ag_provider
        from ...transports import fingerprint as tls_fingerprint

        _, resolved_profile = ag_provider.resolve_tls_fingerprint(cfg.get("antigravityOAuth"))
        if enabled:
            try:
                tls_fingerprint.validate_profile(resolved_profile)
            except ValueError as exc:
                raise ManagementError(
                    ManagementErrorCode.VALIDATION_FAILED,
                    str(exc),
                ) from exc
        antigravity = cfg.get("antigravityOAuth")
        if not isinstance(antigravity, dict):
            antigravity = copy.deepcopy(config.DEFAULT_CONFIG["antigravityOAuth"])
            cfg["antigravityOAuth"] = antigravity
        fp_section = antigravity.get("tlsFingerprint")
        if not isinstance(fp_section, dict):
            fp_section = {"enabled": True, "profile": ag_provider.DEFAULT_TLS_PROFILE}
            antigravity["tlsFingerprint"] = fp_section
        raw_profile = str(fp_section.get("profile") or "").strip()
        if raw_profile in {"", "chrome131", "antigravity-ls-2.22.0"}:
            fp_section["profile"] = ag_provider.DEFAULT_TLS_PROFILE
        fp_section["enabled"] = bool(enabled)

    def update_settings_conditional(
        self,
        expected: tuple[bool, int, float, str, bool],
        *,
        quota_enabled: bool | None = None,
        interval_seconds: int | None = None,
        threshold_percent: float | None = None,
        cch_mode: str | None = None,
        antigravity_tls_fingerprint_enabled: bool | None = None,
    ) -> dict:
        result = {"status": "revision_conflict"}
        mutate_quota = self._quota_mutator(quota_enabled, interval_seconds, threshold_percent)

        def mutate(cfg: dict) -> None:
            if self._settings_from(cfg) != expected:
                return
            if antigravity_tls_fingerprint_enabled is not None:
                self._apply_antigravity_tls_fingerprint(cfg, bool(antigravity_tls_fingerprint_enabled))
            mutate_quota(cfg)
            if cch_mode is not None:
                cfg["cchMode"] = cch_mode
            result["status"] = "updated"

        config.update(mutate, skip_if_unchanged=True)
        return result

    def update_settings(
        self,
        *,
        quota_enabled: bool | None = None,
        interval_seconds: int | None = None,
        threshold_percent: float | None = None,
        cch_mode: str | None = None,
        antigravity_tls_fingerprint_enabled: bool | None = None,
    ) -> None:
        mutate_quota = self._quota_mutator(quota_enabled, interval_seconds, threshold_percent)

        def mutate(cfg: dict) -> None:
            if antigravity_tls_fingerprint_enabled is not None:
                self._apply_antigravity_tls_fingerprint(cfg, bool(antigravity_tls_fingerprint_enabled))
            mutate_quota(cfg)
            if cch_mode is not None:
                cfg["cchMode"] = cch_mode

        config.update(mutate)

    @staticmethod
    def _preferences_from(cfg: dict) -> tuple[str, bool]:
        raw_mode = str(cfg.get("oauthUsageDisplayMode") or "used").strip().lower()
        mode = raw_mode if raw_mode in {"used", "remaining"} else "used"
        return mode, bool(cfg.get("quotaProgressBar", True))

    def get_preferences(self) -> tuple[str, bool]:
        return self._preferences_from(config.get())

    def update_preferences_conditional(
        self,
        expected: tuple[str, bool],
        *,
        usage_display_mode: str | None = None,
        quota_progress_bar: bool | None = None,
    ) -> dict:
        result = {"status": "revision_conflict"}

        def mutate(cfg: dict) -> None:
            if self._preferences_from(cfg) != expected:
                return
            if usage_display_mode is not None:
                cfg["oauthUsageDisplayMode"] = usage_display_mode
            if quota_progress_bar is not None:
                cfg["quotaProgressBar"] = bool(quota_progress_bar)
            result["status"] = "updated"

        config.update(mutate, skip_if_unchanged=True)
        return result

    def update_preferences(
        self,
        *,
        usage_display_mode: str | None = None,
        quota_progress_bar: bool | None = None,
    ) -> None:
        def mutate(cfg: dict) -> None:
            if usage_display_mode is not None:
                cfg["oauthUsageDisplayMode"] = usage_display_mode
            if quota_progress_bar is not None:
                cfg["quotaProgressBar"] = bool(quota_progress_bar)

        config.update(mutate)

    def parse_import(
        self, kind: str, payload, *, filename: str = "",
    ) -> list[OpenAIImportCandidate]:
        if kind == "zhipu":
            import json
            value = json.loads(payload)
            values = value if isinstance(value, list) else [value]
            if not values or len(values) > 1000 or not all(isinstance(item, dict) for item in values):
                raise ValueError("Invalid Zhipu import")
            return [dict(item, provider="zhipu") for item in values]
        return parse_openai_import_payload(kind, payload, filename=filename)

    def cursor_catalog_records(self, account: dict) -> list[dict]:
        return cursor_model_catalog.catalog_records(account)

    def cursor_catalog_record(self, account: dict, model_id: str) -> dict | None:
        return cursor_model_catalog.find_record(account, model_id)

    def channel_model_stats(self, *args, **kwargs):
        return log_db.channel_model_stats(*args, **kwargs)

    def tokens_for_channel(self, *args, **kwargs):
        return log_db.tokens_for_channel(*args, **kwargs)

    def tokens_for_channel_models(self, *args, **kwargs):
        return log_db.tokens_for_channel_models(*args, **kwargs)

    def load_balancing_initialized(self) -> bool:
        return load_balancing.is_initialized()

    def sync_channel_added(self, channel_key: str, family: str) -> None:
        load_balancing.sync_channel_added(channel_key, family)

    async def enrich_openai_reset_credit_details(self, *args, **kwargs):
        return await oauth_manager.enrich_openai_reset_credit_details(*args, **kwargs)

    async def fetch_openai_reset_credits(self, *args, **kwargs):
        return await oauth_manager.fetch_openai_rate_limit_reset_credits(*args, **kwargs)

    def ensure_openai_metadata_fresh_sync(self, *args, **kwargs):
        return oauth_manager.ensure_openai_metadata_fresh_sync(*args, **kwargs)

    async def ensure_openai_metadata_fresh(self, *args, **kwargs):
        return await oauth_manager.ensure_openai_metadata_fresh(*args, **kwargs)

    async def refresh_cursor_models(self, *args, **kwargs):
        return await oauth_manager.refresh_cursor_models(*args, **kwargs)

    def fable_display_from_quota_row(self, *args, **kwargs):
        return oauth_manager.fable_display_from_quota_row(*args, **kwargs)

    def is_bogus_zero_min_openai_5h(self, *args, **kwargs):
        from ...oauth.openai import is_bogus_zero_min_openai_5h
        return is_bogus_zero_min_openai_5h(*args, **kwargs)

    def claude_plan_label(self, *args, **kwargs):
        return oauth_manager.claude_plan_label(*args, **kwargs)

    def claude_fable_models(self, *args, **kwargs):
        return oauth_manager.claude_fable_models(*args, **kwargs)

    def extract_utils_percent(self, *args, **kwargs):
        return oauth_manager.extract_utils_percent(*args, **kwargs)

    def model_sync_foreground_timeout_seconds(self) -> float:
        return float(oauth_manager.OAUTH_MODEL_SYNC_FOREGROUND_TIMEOUT_SECONDS)

    @staticmethod
    def is_cursor_auth_pending(exc: BaseException) -> bool:
        return isinstance(exc, cursor_provider.CursorAuthPending)

    # Provider calls remain separate so flows can preserve provider-specific
    # protocol behavior while keeping adapters out of provider modules. Resolve
    # attributes at call time so the repository's fake-provider tests keep working.
    def claude_pkce_generate(self): return oauth_manager.pkce_generate()
    def claude_build_login_url(self, *args, **kwargs): return oauth_manager.build_login_url(*args, **kwargs)
    def claude_exchange_code(self, *args, **kwargs): return oauth_manager.exchange_code(*args, **kwargs)
    async def claude_fetch_profile(self, *args, **kwargs): return await oauth_manager.fetch_profile(*args, **kwargs)
    def claude_extract_plan(self, *args, **kwargs): return oauth_manager.extract_claude_plan_info(*args, **kwargs)
    def openai_pkce_generate(self): return openai_provider.pkce_generate()
    def openai_build_login_url(self, *args, **kwargs): return openai_provider.build_login_url(*args, **kwargs)
    def openai_validate_callback_url(self, *args, **kwargs): return openai_provider.validate_callback_url(*args, **kwargs)
    def openai_exchange_code(self, *args, **kwargs): return openai_provider.exchange_code_sync(*args, **kwargs)
    def openai_refresh(self, *args, **kwargs): return openai_provider.refresh_sync(*args, **kwargs)
    def openai_decode_id_token(self, *args, **kwargs): return openai_provider.decode_id_token(*args, **kwargs)
    def openai_extract_user_info(self, *args, **kwargs): return openai_provider.extract_user_info(*args, **kwargs)
    def xai_pkce_generate(self): return xai_provider.pkce_generate()
    def xai_discover(self): return xai_provider.discover_sync()
    def xai_build_login_url(self, *args, **kwargs): return xai_provider.build_login_url(*args, **kwargs)
    def xai_exchange_code(self, *args, **kwargs): return xai_provider.exchange_code_sync(*args, **kwargs)
    def xai_refresh(self, *args, **kwargs): return xai_provider.refresh_sync(*args, **kwargs)
    def xai_decode_id_token(self, *args, **kwargs): return xai_provider.decode_id_token(*args, **kwargs)
    def xai_extract_user_info(self, *args, **kwargs): return xai_provider.extract_user_info(*args, **kwargs)
    def xai_authorization_url(self): return xai_provider.authorization_url()
    def xai_token_url(self): return xai_provider.token_url()
    def xai_redirect_uri(self): return xai_provider.redirect_uri()
    def xai_api_base_url(self): return xai_provider.api_base_url()
    def cursor_generate_login(self): return cursor_provider.generate_login()
    def cursor_poll_login(self, *args, **kwargs): return cursor_provider.poll_login_once(*args, **kwargs)
    def cursor_subject(self, *args, **kwargs): return cursor_provider.subject_from_access_token(*args, **kwargs)
    def cursor_profile(self, *args, **kwargs): return cursor_provider.fetch_profile_sync(*args, **kwargs)
    def cursor_usage(self, *args, **kwargs): return cursor_provider.fetch_usage_sync(*args, **kwargs)
    def cursor_label(self, *args, **kwargs): return cursor_provider.account_label(*args, **kwargs)
    def antigravity_pkce_generate(self): return antigravity_provider.pkce_generate()
    def antigravity_build_login_url(self, *args, **kwargs): return antigravity_provider.build_login_url(*args, **kwargs)
    def antigravity_complete_login(self, *args, **kwargs): return antigravity_provider.complete_login_sync(*args, **kwargs)
    def antigravity_parse_callback(self, *args, **kwargs): return antigravity_provider.parse_callback_url(*args, **kwargs)
    def antigravity_token_url(self): return antigravity_provider.token_url()
    def antigravity_redirect_uri(self): return antigravity_provider.redirect_uri()
    def antigravity_api_base_url(self): return antigravity_provider.api_base_url()

    def zhipu_start_login(self, *, site):
        from src.oauth.zhipu.auth import start_login_sync
        return start_login_sync(site=site)

    def zhipu_start_callback_login(self, *, site):
        from src.oauth.zhipu.auth import start_callback_login_sync
        return start_callback_login_sync(site=site)

    def zhipu_accept_callback(self, payload, callback_url):
        from src.oauth.zhipu.auth import accept_callback_sync
        return accept_callback_sync(payload, callback_url)

    def zhipu_poll_login(self, payload):
        from src.oauth.zhipu.auth import poll_login_sync
        return poll_login_sync(payload)

    def zhipu_select_project(self, entry, choice):
        # Scope selection is local. Subscription/Key reads belong AFTER saving.
        from src.oauth.zhipu import auth
        old_scope = tuple(entry.get(key) for key in ("organization_id", "project_id", "plan_scope"))
        new_scope = tuple(choice[key] for key in ("organization_id", "project_id", "plan_scope"))
        if old_scope != new_scope:
            for key in ("model_key", "project_key_id", "entitlement", "management_status"):
                entry.pop(key, None)  # Never carry a Key/seat from another project.
        entry.update({key: choice[key] for key in ("organization_id", "project_id", "plan_scope")})
        return auth.normalize_credential(entry)

    def zhipu_prepare_credential(self, value):
        # Importing valid credentials must not depend on a management API read.
        return self.zhipu_normalize_credential(value)

    def zhipu_login_entry(self, entry):
        """Reuse only an already chosen scope for this same authenticated identity."""
        from src import channel_state
        if entry.get("organization_id") or entry.get("project_id"):
            return entry
        def same(account):
            return (account and account.get("provider") == "zhipu" and account.get("credential_mode") == "oauth"
                    and account.get("site") == entry.get("site") and account.get("subject") == entry.get("subject"))
        key = self.account_id(entry)
        prior = self.get_account_exact(key)
        if not prior:
            prior = self.get_account_exact(channel_state.resolve("oauth:" + key).removeprefix("oauth:"))
        if not same(prior):
            candidates = [a for a in self.list_accounts() if same(a) and a.get("plan_scope") == "personal"]
            prior = candidates[0] if len(candidates) == 1 else None
        if same(prior):
            entry = dict(entry, **{k: prior[k] for k in ("organization_id", "project_id", "plan_scope") if k in prior})
        return entry

    def zhipu_project_choices(self, account, account_id):
        from src.oauth.zhipu.auth import project_choices
        return project_choices(account, account_key=account_id)

    def zhipu_default_personal_project(self, choices):
        from src.oauth.zhipu.auth import default_personal_project
        return default_personal_project(choices)

    def zhipu_enrich_account(self, account_id):
        from src.oauth.zhipu.runtime import enrich_account
        return enrich_account(account_id)

    def zhipu_bind_project(self, account_id, source, entry):
        from src.oauth.zhipu.runtime import bind_project
        return bind_project(account_id, source, entry)

    def zhipu_normalize_credential(self, value):
        from src.oauth.zhipu.auth import normalize_credential
        return normalize_credential(value)

    def zhipu_snapshot(self, account_id):
        from src.oauth.zhipu.runtime import public_snapshot
        return public_snapshot(self.get_account_exact(account_id), self.quota_load(account_id))

    def zhipu_reset_status(self, *args):
        from src.oauth.zhipu.runtime import fetch_reset_status
        return fetch_reset_status(*args)

    def zhipu_inspect_action(self, *args, **kwargs):
        from src.oauth.zhipu.actions import inspect
        return inspect(*args, **kwargs)

    def zhipu_execute_action(self, *args, **kwargs):
        from src.oauth.zhipu.actions import execute
        return execute(*args, **kwargs)

    def zhipu_action_history(self, account):
        from src.oauth.zhipu.actions import history
        return history(account)

    def workbuddy_start_login(self, *, realm="cn", client_profile=None):
        from src.oauth.workbuddy import start_login_sync
        return start_login_sync(realm=realm, client_profile=client_profile)

    def workbuddy_poll_login(self, payload):
        from src.oauth.workbuddy import poll_login_sync
        return poll_login_sync(payload)

    def workbuddy_effects_enabled(self):
        from src.oauth.workbuddy import effects_allowed
        return effects_allowed()

    def workbuddy_refresh_enabled(self):
        from src.oauth.workbuddy import refresh_allowed
        return refresh_allowed()

    def workbuddy_snapshot(self, account_id: str):
        from src.oauth.workbuddy.runtime import public_snapshot
        return public_snapshot(self.get_account_exact(account_id), self.quota_load(account_id))

    def workbuddy_inspect_action(self, account_id, action, **kwargs):
        from src.oauth.workbuddy.actions import inspect
        return inspect(account_id, action, **kwargs)

    def workbuddy_execute_action(self, account_id, action, **kwargs):
        from src.oauth.workbuddy.actions import execute
        return execute(account_id, action, **kwargs)

    def workbuddy_reconcile_pending(self, account_id):
        from src.oauth.workbuddy.actions import reconcile_pending
        return reconcile_pending(account_id)

    def workbuddy_action_history(self, account_id, *, limit=50):
        from src.oauth.workbuddy.actions import history
        return history(account_id, limit=limit)

    def workbuddy_credential_generation(self, account):
        from src.oauth.workbuddy.runtime import credential_fingerprint
        return credential_fingerprint(account)

    def qoder_start_login(self, *, realm="global", profile):
        from src.oauth.qoder import start_login_sync
        return start_login_sync(realm=realm, profile=profile)

    def qoder_poll_login(self, payload):
        from src.oauth.qoder import poll_login_sync
        return poll_login_sync(payload)

    def qoder_pat_login(self, pat, *, realm="global", profile, pending=None):
        from src.oauth.qoder import pat_login_sync
        return pat_login_sync(pat, realm=realm, profile=profile, pending=pending)

    def qoder_refresh_enabled(self):
        from src.oauth.qoder import refresh_allowed
        return refresh_allowed()

    def qoder_snapshot(self, account_id: str):
        """Redacted local view: identity, last usage, last daily claim; never tokens."""
        from src.oauth.qoder import actions, billing, route_label, device_identity, runtime
        account = self.get_account_exact(account_id) or {}
        try:
            usage = json.loads((self.quota_load(account_id) or {}).get("raw_data") or "{}").get("qoder") or {}
        except (ValueError, TypeError, AttributeError):
            usage = {}
        supported, reason = billing.checkin_supported(account) if account else (False, "account_missing")
        return {
            **{key: account.get(key) for key in ("realm", "uid", "email", "nickname", "label")},
            "route": route_label(account) if account.get("realm") in {"global", "cn"} else "",
            "auth_method": account.get("qoder_auth_method") or "device",
            "device_chat": account.get("qoder_device_chat") is True,
            "relogin_required": account.get("qoder_relogin_required") is True,
            "auto_checkin": account.get("qoder_auto_checkin") is True,
            "checkin_supported": supported, "checkin_unsupported_reason": reason or None,
            "checkin": actions.record(account_id),
            "device": device_identity.summary(account, account_key=account_id),
            "refresh_status": {pair: runtime.refresh_status(account, account_id, pair) for pair in ("job", "device")},
            "proxy": device_identity.route_selection(account_id),
            "usage": {key: copy.deepcopy(usage.get(key)) for key in ("plan", "until", "pools", "fetched_at", "status") if key in usage},
        }

    def qoder_checkin(self, account_id):
        from src.oauth.qoder.actions import checkin_now
        return checkin_now(account_id, source="manual")

    def qoder_update_settings(self, account_id, current, auto_checkin):
        return oauth_manager.mutate_account_if_unchanged(account_id, current,
            lambda account: account.update(qoder_auto_checkin=auto_checkin))

    def workbuddy_update_settings(self, account_id, current, auto_checkin):
        return oauth_manager.mutate_account_if_unchanged(account_id, current,
            lambda account: account.update(workbuddy_auto_checkin=auto_checkin))
