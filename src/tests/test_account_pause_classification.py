"""Distinguish WorkBuddy 11140 vendor restrictions from error-rule account pauses."""

from __future__ import annotations

import time
from types import SimpleNamespace

from src import config, cooldown, failover, oauth_manager
from src.management_control.models import ModelCenterControl, ModelFilters, ModelKind, ModelSourceRef, ModelSourceType
from src.management_control.models.presentation import not_scheduled_reason
from src.management_control.oauth import OAuthAccountFilter
from src.providers.workbuddy_errors import ACCOUNT_RESTRICTED_MESSAGE
from src.telegram import ui
from src.telegram.menus import model_center_menu as models, model_center_catalog as views
from src.telegram.menus import oauth_menu as menu
from src.tests.test_workbuddy_actions import action_env
from src.tests.test_workbuddy_lifecycle import account
from src.tests.test_workbuddy_telegram import buttons, tg

ZHIPU_1308_MSG = (
    'HTTP 429: {"type":"error","error":{"type":"rate_limit_error","code":"1308",'
    '"message":"[1308][已达到 5 小时的使用上限。您的限额将在 2026-11-25 19:45:33 重置。]"}}'
)


def _install_error_rule(rule_id: str, name: str, provider: str, codes: list[str]) -> None:
    def _mutate(cfg: dict) -> None:
        rules_cfg = cfg.setdefault("errorRules", {"enabled": True, "rules": []})
        rules_cfg["enabled"] = True
        rules = [r for r in rules_cfg.get("rules") or [] if r.get("id") != rule_id]
        rules.append({
            "id": rule_id,
            "name": name,
            "enabled": True,
            "note": "",
            "when": {
                "kind": "group",
                "mode": "all",
                "items": [
                    {"kind": "cond", "field": "provider", "op": "in", "path": "", "values": [provider]},
                    {"kind": "cond", "field": "code", "op": "in", "path": "", "values": codes},
                ],
            },
            "category": "quota_exhausted",
            "steps": [{"type": "pause", "scope": "account", "mode": "message_time", "seconds": 900, "fallbackSeconds": 900}],
            "final": "next",
            "thresholds": [],
            "response": {"status": 0, "message": "", "retryAfter": True},
        })
        rules_cfg["rules"] = rules

    config.update(_mutate)


def test_zhipu_error_rule_account_pause_is_not_vendor_restriction(tg, monkeypatch, request):
    from src.channel import registry

    _, ctl, _, _, _, _, _ = tg
    monkeypatch.setattr(ui, "is_admin", lambda chat: True)
    zhipu_entry = {
        "provider": "zhipu",
        "type": "zhipu",
        "site": "bigmodel",
        "credential_mode": "oauth",
        "subject": "36021726279647635",
        "organization_id": "org-1",
        "project_id": "proj-1",
        "email": "18****21@163.com",
        "label": "智谱新号Max",
        "enabled": True,
        "entitlement": "available",
        "management_status": "ready",
        "model_key": "sk-zhipu-test",
        "models": ["glm-5.3", "glm-5.4"],
    }
    config.update(lambda c: c.update(oauthAccounts=[zhipu_entry]))
    _install_error_rule("rule-zhipu-5h", "5 小时 / 周期用量用尽", "zhipu", ["1308"])
    registry.rebuild_from_config()

    key = ctl.backend.account_id(config.get()["oauthAccounts"][0])
    until = int(time.time() * 1000) + 3600_000
    cooldown.record_account_pause(f"oauth:{key}", ZHIPU_1308_MSG, cooldown_until=until, rule_id="rule-zhipu-5h", extend=True)

    # Management control detail & card facts
    ctx = menu._management_context(42)
    detail_obj = ctl.get_account(ctx, key)
    assert detail_obj.account.disabled_reason == "account_paused"
    assert not detail_obj.account.available and not detail_obj.account.invalid
    assert detail_obj.runtime_errors[0].kind == "accountPause"
    assert detail_obj.runtime_errors[0].rule_id == "rule-zhipu-5h"
    assert detail_obj.runtime_errors[0].rule_name == "5 小时 / 周期用量用尽"
    assert detail_obj.runtime_errors[0].category == "quota_exhausted"

    card = ctl._account_card(key, "zhipu", oauth_manager.get_account(key), cooldown.active_entries(), light=True)
    assert card["status_tag"] == "accountPaused"
    assert card["cooldown"]["account_paused"] is True
    assert card["cooldown"]["account_restricted"] is False
    assert card["cooldown"]["account_pause_rule_name"] == "5 小时 / 周期用量用尽"
    assert card["cooldown"]["account_pause_category"] == "quota_exhausted"
    assert all(item.account_id != key for item in ctl.list_accounts(ctx, account_filter=OAuthAccountFilter.AVAILABLE).items)

    # Telegram list & detail must not claim vendor restriction or leak __account__
    list_text, _ = menu._list_text_and_kb()
    assert "供应商限制" not in list_text and "官方客户端申诉" not in list_text
    assert "账号暂停（5 小时 / 周期用量用尽）" in list_text and "__account__" not in list_text

    detail_text, kb = menu._detail_text_and_kb(key, refresh_quota=False, actor_chat_id=42)
    assert "供应商限制" not in detail_text and "11140" not in detail_text and "__account__" not in detail_text
    assert "账号暂停（5 小时 / 周期用量用尽）" in detail_text and "1308" in detail_text
    clear_btn = next(b for b in buttons(kb) if "清除账号暂停" in b["text"])

    # Model center distinguishes account_paused from account_restricted
    monkeypatch.setattr(models, "_CONTROL", ModelCenterControl(oauth=ctl))
    monkeypatch.setattr(views.usage, "peek", lambda *a, **k: SimpleNamespace(value={}, error=None))
    models.reset_for_tests()
    request.addfinalizer(models.reset_for_tests)
    source = ModelSourceRef(ModelSourceType.OAUTH, key)
    page = models._CONTROL.list_models(models._ctx(42), filters=ModelFilters(kinds=(ModelKind.CHAT,), source=source), page=1, page_size=20)
    view = next(row for row in page.items if row.model_id.lower() == "glm-5.3")
    selected = next(row for row in view.sources if row.id == key)
    assert not selected.effective_routable
    assert selected.unavailable_reason == "account_paused"
    assert not_scheduled_reason(view, selected) == "accountPaused"

    # Clearing pause restores availability
    assert menu.handle_callback(42, 900, "cb", clear_btn["callback_data"])
    assert "不代表供应商已解除限制" not in ui.answer_cb.call_args.args[1]
    assert not cooldown.is_blocked(f"oauth:{key}", "glm-5.3")
    assert ctl.get_account(ctx, key).account.available


def test_workbuddy_error_rule_pause_distinct_from_11140_restriction(tg, monkeypatch):
    key, ctl, *_ = tg
    monkeypatch.setattr(ui, "is_admin", lambda chat: True)
    _install_error_rule("rule-wb-quota", "账户额度用尽", "workbuddy", ["14018"])
    until = int(time.time() * 1000) + 1800_000
    cooldown.record_account_pause(f"oauth:{key}", 'HTTP 429: {"code":14018,"msg":"quota"}',
                                  cooldown_until=until, rule_id="rule-wb-quota", extend=True)

    # Candidate guard must not fabricate a 11140 403 for an error-rule account pause
    ch = SimpleNamespace(provider="workbuddy", key=f"oauth:{key}", state_key=f"oauth:{key}")
    assert failover._workbuddy_account_pause_result(ch) is None

    ctx = menu._management_context(42)
    detail_obj = ctl.get_account(ctx, key)
    assert detail_obj.account.disabled_reason == "account_paused"
    assert detail_obj.runtime_errors[0].kind == "accountPause"
    assert detail_obj.runtime_errors[0].rule_name == "账户额度用尽"
    card = ctl._account_card(key, "workbuddy", oauth_manager.get_account(key), cooldown.active_entries(), light=True)
    assert card["status_tag"] == "accountPaused"
    assert card["cooldown"]["account_restricted"] is False

    list_text, _ = menu._list_text_and_kb()
    detail_text, _ = menu._detail_text_and_kb(key, refresh_quota=False, actor_chat_id=42)
    assert "供应商限制" not in list_text and "供应商限制" not in detail_text and "11140" not in detail_text
    assert "账号暂停（账户额度用尽）" in detail_text

    # Genuine 11140 restriction (without rule_id) still triggers 403 guard & restriction UI
    cooldown.clear(f"oauth:{key}", cooldown.ACCOUNT_SCOPE, notify_recovered=False)
    cooldown.record_account_pause(f"oauth:{key}", ACCOUNT_RESTRICTED_MESSAGE, cooldown_until=until)
    guarded = failover._workbuddy_account_pause_result(ch)
    assert guarded is not None and guarded.outcome == "account_restricted" and guarded.http_status == 403
    card_11140 = ctl._account_card(key, "workbuddy", oauth_manager.get_account(key), cooldown.active_entries(), light=True)
    assert card_11140["status_tag"] == "providerRestricted"
    assert card_11140["cooldown"]["account_restricted"] is True


def test_record_account_pause_extend_behavior(tg):
    key, *_ = tg
    now = int(time.time() * 1000)
    first = now + 60_000
    longer = now + 300_000
    longest = now + 600_000
    shorter = now + 30_000

    # Default extend=False preserves existing active pause (WorkBuddy 11140 concurrent guard)
    cooldown.record_account_pause(f"oauth:{key}", ACCOUNT_RESTRICTED_MESSAGE, cooldown_until=first)
    cooldown.record_account_pause(f"oauth:{key}", ACCOUNT_RESTRICTED_MESSAGE, cooldown_until=longer)
    assert cooldown.get_state(f"oauth:{key}", cooldown.ACCOUNT_SCOPE)["cooldown_until"] == first

    # An error rule pause must never downgrade an active WorkBuddy 11140 vendor restriction
    cooldown.record_account_pause(f"oauth:{key}", ZHIPU_1308_MSG, cooldown_until=longer, rule_id="rule-wb-quota", extend=True)
    state = cooldown.get_state(f"oauth:{key}", cooldown.ACCOUNT_SCOPE)
    assert state["cooldown_until"] == first and not state.get("rule_id")
    assert cooldown.is_account_restriction("workbuddy", state)

    # For rule pauses, extend=True extends to a later deadline and never shortens it
    cooldown.clear(f"oauth:{key}", cooldown.ACCOUNT_SCOPE, notify_recovered=False)
    cooldown.record_account_pause(f"oauth:{key}", ZHIPU_1308_MSG, cooldown_until=first, rule_id="rule-wb-quota", extend=True)
    cooldown.record_account_pause(f"oauth:{key}", ZHIPU_1308_MSG, cooldown_until=longer, rule_id="rule-wb-quota", extend=True)
    state = cooldown.get_state(f"oauth:{key}", cooldown.ACCOUNT_SCOPE)
    assert state["cooldown_until"] == longer and state["rule_id"] == "rule-wb-quota"
    cooldown.record_account_pause(f"oauth:{key}", "shorter", cooldown_until=shorter, rule_id="rule-short", extend=True)
    assert cooldown.get_state(f"oauth:{key}", cooldown.ACCOUNT_SCOPE)["cooldown_until"] == longer

    # A genuine 11140 restriction upgrades an active rule pause while preserving the longer deadline
    cooldown.record_account_pause(f"oauth:{key}", ACCOUNT_RESTRICTED_MESSAGE, cooldown_until=first)
    upgraded = cooldown.get_state(f"oauth:{key}", cooldown.ACCOUNT_SCOPE)
    assert upgraded["cooldown_until"] == longer and not upgraded.get("rule_id")
    assert cooldown.is_account_restriction("workbuddy", upgraded)

    # And upgrading to a later 11140 deadline advances it
    cooldown.clear(f"oauth:{key}", cooldown.ACCOUNT_SCOPE, notify_recovered=False)
    cooldown.record_account_pause(f"oauth:{key}", ZHIPU_1308_MSG, cooldown_until=first, rule_id="rule-wb-quota", extend=True)
    cooldown.record_account_pause(f"oauth:{key}", ACCOUNT_RESTRICTED_MESSAGE, cooldown_until=longest)
    upgraded2 = cooldown.get_state(f"oauth:{key}", cooldown.ACCOUNT_SCOPE)
    assert upgraded2["cooldown_until"] == longest and not upgraded2.get("rule_id")
