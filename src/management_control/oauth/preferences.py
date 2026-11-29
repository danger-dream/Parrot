"""Transport-neutral Telegram OAuth presentation preferences."""
from __future__ import annotations

from src.management_auth.principal import AuthMethod, Capability
from src.management_control.context import ManagementContext
from src.management_control.errors import ManagementError, ManagementErrorCode

from .contracts import revision as _revision
from .models import OAuthUsageDisplayMode, TelegramOAuthPreferences


class OAuthPreferencesControlMixin:
    def get_telegram_preferences(self, context: ManagementContext) -> TelegramOAuthPreferences:
        self._require(context, Capability.READ)
        mode, progress = self.backend.get_preferences()
        return TelegramOAuthPreferences(OAuthUsageDisplayMode(mode), progress, _revision((mode, progress)))

    def update_telegram_preferences(
        self,
        context: ManagementContext,
        *,
        usage_display_mode: OAuthUsageDisplayMode | None = None,
        quota_progress_bar: bool | None = None,
        expected_revision: str | None = None,
    ) -> TelegramOAuthPreferences:
        self._require(context, Capability.WRITE)
        if context.actor.auth_method is AuthMethod.TELEGRAM_ADMIN:
            current = self.get_telegram_preferences(context)
            if expected_revision and expected_revision != current.revision:
                raise ManagementError(ManagementErrorCode.REVISION_CONFLICT)
            self.backend.update_preferences(
                usage_display_mode=(
                    usage_display_mode.value if usage_display_mode else None
                ),
                quota_progress_bar=quota_progress_bar,
            )
            self._audit(
                context, "oauth.telegram-preferences.update",
                "telegramOAuthPreferences",
            )
            return self.get_telegram_preferences(context)
        try:
            current = self.get_telegram_preferences(context)
            if expected_revision and expected_revision != current.revision:
                raise ManagementError(ManagementErrorCode.REVISION_CONFLICT)
            expected = (
                current.usage_display_mode.value,
                current.quota_progress_bar,
            )
            outcome = self.backend.update_preferences_conditional(
                expected,
                usage_display_mode=usage_display_mode.value if usage_display_mode else None,
                quota_progress_bar=quota_progress_bar,
            )
            self._raise_conditional_status(outcome)
            result = self.get_telegram_preferences(context)
        except BaseException:
            self._audit(
                context, "oauth.telegram-preferences.update",
                "telegramOAuthPreferences", "failed",
            )
            raise
        self._audit(context, "oauth.telegram-preferences.update", "telegramOAuthPreferences")
        return result
