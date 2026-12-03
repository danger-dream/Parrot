"""Switch consumers: local cancellation is not an upstream failure.

Run only via isolated_pytest.py. Synthetic credentials and fake HTTP/native
transports select the pre-send interleaving; production final guards still run.
"""
from __future__ import annotations

import copy
import json
import time

import pytest

from src import config, cooldown, oauth_manager as om, state_db
from src.channel import registry
from src.management_control import ManagementError, ManagementErrorCode
from src.management_control.observability.common import telegram_context
from src.management_control.oauth import OAuthControl
from src.oauth import antigravity as ag, quota_reset_timer
from src.tests.test_antigravity_channel_switch import _ag_account


@pytest.fixture
def scene(monkeypatch):
    original = copy.deepcopy(config.get())
    state_db.init()
    monkeypatch.setattr(config, "_reload_callbacks", [])
    monkeypatch.delenv("PARROT_NO_REFRESH", raising=False)
    monkeypatch.setattr(quota_reset_timer, "_timers", {})
    monkeypatch.setattr(om, "_DUE_QUOTA_REFRESH_AT", {})
    registry.install_config_reload_hook()
    account = dict(_ag_account("switch-consumer@example.test"),
                   expired="2000-01-01T00:00:00Z",
                   last_model_sync_attempt="2000-01-01T00:00:00Z",
                   last_model_sync_error="previous upstream error")
    config.update(lambda c: c.update(
        oauthAccounts=[account], channels=[], oauth={"mockMode": False},
        quotaMonitor={"enabled": True}, antigravityOAuth={**c["antigravityOAuth"], "enabled": True}))
    cooldown.clear_all()
    try:
        yield om.get_account_key(account)
    finally:
        cooldown.clear_all()
        config.update(lambda c: (c.clear(), c.update(copy.deepcopy(original))))


def close():
    config.update(lambda c: c["antigravityOAuth"].update(enabled=False))


def presend_close(monkeypatch, *, native):
    attempted, sent = [], []
    config.update(lambda c: c["antigravityOAuth"].setdefault("tlsFingerprint", {}).update(enabled=native))

    def transport(*args, **kwargs):
        attempted.append(str(args[1] if native else args[0]))
        close()  # Admission passed; no request bytes have been handed off yet.
        if native:
            kwargs["extensions"]["parrot_before_native_handoff"]()
        else:
            kwargs["extensions"]["trace"]("http11.send_request_headers.started", {})
        sent.append(args)
        raise AssertionError("closed channel must not physically send")

    if native:
        from src.transports import go_tls
        monkeypatch.setattr(go_tls, "request_sync", transport)
    else:
        monkeypatch.setattr(ag.network, "post_sync", transport)
    return attempted, sent


@pytest.fixture
def failure_notifications(monkeypatch):
    notices = []
    monkeypatch.setattr(om.reporting, "refresh_failed", lambda *a, **kw: notices.append((a, kw)))
    monkeypatch.setattr(om.reporting, "quota", lambda *a, **kw: notices.append((a, kw)))
    return notices


@pytest.mark.parametrize("native", [False, True], ids=["http", "native"])
@pytest.mark.asyncio
async def test_proactive_presend_close_skips_without_failure(scene, monkeypatch, native, failure_notifications):
    attempted, sent = presend_close(monkeypatch, native=native)
    before = copy.deepcopy(om.get_account(scene))
    result = await om.proactive_refresh_once()
    assert len(attempted) == 1 and sent == []
    assert failure_notifications == []
    assert result == {"switch-consumer@example.test": "skipped:channel_disabled"}
    assert om.get_account(scene) == before
    print("PROACTIVE", native, result, "sent=0 failed_notifications=0 account_unchanged=True")


@pytest.mark.parametrize("native", [False, True], ids=["http", "native"])
@pytest.mark.parametrize("phase", ["token", "catalog"])
@pytest.mark.asyncio
async def test_catalog_presend_close_keeps_sync_error_and_backoff(scene, monkeypatch, native, phase, failure_notifications):
    if phase == "catalog":
        config.update(lambda c: c["oauthAccounts"][0].update(expired="2999-01-01T00:00:00Z"))
    attempted, sent = presend_close(monkeypatch, native=native)
    before = copy.deepcopy(om.get_account(scene))
    assert om._model_sync_due(before)
    result = await om.oauth_model_sync_once(force=True, notify_changes=False)
    assert len(attempted) == 1 and sent == []
    assert result[0]["action"] == "skipped:channel_disabled"
    assert om.get_account(scene) == before
    assert failure_notifications == []
    # Reopening must not inherit a synthetic failure's new retry delay.
    config.update(lambda c: c["antigravityOAuth"].update(enabled=True))
    assert om._model_sync_due(om.get_account(scene))
    print("CATALOG", phase, native, result, "sent=0 sync_state_unchanged=True still_due=True")


@pytest.mark.parametrize("native", [False, True], ids=["http", "native"])
@pytest.mark.parametrize("entry", ["scheduled", "unscheduled", "due"])
@pytest.mark.parametrize("phase", ["token", "quota_rpc"])
@pytest.mark.asyncio
async def test_quota_presend_close_cancels_without_backoff(scene, monkeypatch, native, entry, phase, failure_notifications):
    om.set_disabled_by_quota(scene, None, observation={
        "source": "antigravity_account_quota", "reason": "INSUFFICIENT_G1_CREDITS_BALANCE"})
    if phase == "quota_rpc":
        config.update(lambda c: c["oauthAccounts"][0].update(expired="2999-01-01T00:00:00Z"))
    attempted, sent = presend_close(monkeypatch, native=native)
    before = copy.deepcopy(om.get_account(scene))
    cache_before = state_db.quota_load(scene)
    state_key = om.account_state_key(before)
    # Preserve existing failure history, but admit this otherwise due attempt.
    timer = quota_reset_timer._Timer(failures=2, retry_at=0.0)
    quota_reset_timer._timers[state_key] = timer
    previous_timer = copy.deepcopy(timer)
    if entry == "due":
        result = await om.refresh_due_quota_windows_once()
    else:
        result = await om.quota_monitor_once(scheduled=entry == "scheduled")
    assert len(attempted) == 1 and sent == []
    assert result == {"switch-consumer@example.test": "skipped:channel_disabled"}
    assert timer == previous_timer and not timer.in_flight
    assert om.get_account(scene) == before
    assert state_db.quota_load(scene) == cache_before
    assert failure_notifications == []
    print("QUOTA", entry, phase, native, result, "sent=0 failures=2 retry_at=0 cache/account_unchanged=True")


@pytest.mark.parametrize("native", [False, True], ids=["http", "native"])
def test_manual_token_presend_close_is_local_rejection(scene, monkeypatch, native, failure_notifications):
    attempted, sent = presend_close(monkeypatch, native=native)
    before = copy.deepcopy(om.get_account(scene))
    with pytest.raises(ManagementError) as caught:
        OAuthControl().refresh_token(telegram_context("tg:42"), scene)
    assert len(attempted) == 1 and sent == []
    assert caught.value.code is ManagementErrorCode.INVALID_OPERATION_STATE
    assert caught.value.retryable is False
    assert om.get_account(scene) == before and failure_notifications == []
    print("MANUAL_TOKEN", native, caught.value.code.value, "sent=0 retryable=False")


def wait(store, ctx, operation):
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        current = store.get(ctx, operation.id)
        if current.status.value not in {"queued", "running"}:
            return current
        time.sleep(.005)
    pytest.fail("model-center sync did not finish")


@pytest.mark.parametrize("all_sources", [False, True], ids=["single", "all"])
def test_model_center_closed_sync_is_local_rejection(scene, monkeypatch, all_sources, failure_notifications):
    from src.management_control.models import ModelCenterControl, ModelSourceRef, ModelSourceType
    from src.management_control.operations import OperationStore
    calls = []
    monkeypatch.setattr(ag, "request_sync", lambda *a, **kw: calls.append(a))
    close()
    before = copy.deepcopy(om.get_account(scene))
    ctx = telegram_context("tg:42")
    store = OperationStore(max_workers=1)
    try:
        control = ModelCenterControl(operations=store, oauth=OAuthControl())
        source = None if all_sources else ModelSourceRef(ModelSourceType.OAUTH, scene)
        current = wait(store, ctx, control.start_upstream_sync(ctx, source))
        # Keep the existing per-source batch contract: a local refusal is not
        # an upstream failure or an uncertain remote operation.
        row, = current.result["items"]
        assert row["errorCode"] == "INVALID_OPERATION_STATE"
        assert "远端操作结果未确认" not in row.get("errorMessage", "")
        assert calls == [] and failure_notifications == []
        assert om.get_account(scene) == before
        print("MODEL_CENTER_CLOSED", all_sources, json.dumps(current.result, ensure_ascii=False), "sent=0")
    finally:
        store.close()


def test_notification_closed_sync_is_local_rejection(scene, monkeypatch, failure_notifications):
    calls = []
    monkeypatch.setattr(ag, "request_sync", lambda *a, **kw: calls.append(a))
    close()
    before = copy.deepcopy(om.get_account(scene))
    with pytest.raises(ManagementError) as caught:
        OAuthControl().notification_operation(telegram_context("tg:42"), scene, before, "sync_models")
    assert caught.value.code is ManagementErrorCode.INVALID_OPERATION_STATE
    assert not caught.value.retryable
    assert calls == [] and failure_notifications == [] and om.get_account(scene) == before
    print("NOTIFICATION_SYNC_CLOSED", caught.value.code.value, "sent=0")


@pytest.mark.parametrize("state,expected_icon,expected_tag", [
    ("healthy", "🔌", ""),
    ("user", "🚫", "用户禁用"),
    ("quota", "🔒", "配额禁用"),
    ("auth_error", "⚠", "认证失败"),
    ("account_pause", "⏸", "暂停中"),
    ("model_frozen", "🔌", "永久冻结 1 个模型"),
])
def test_telegram_closed_list_renders_channel_and_retains_reasons(scene, state, expected_icon, expected_tag):
    from src.telegram.menus import oauth_menu as menu
    if state in {"user", "quota", "auth_error"}:
        config.update(lambda c: c["oauthAccounts"][0].update(enabled=False, disabled_reason=state))
    elif state == "account_pause":
        cooldown.record_account_pause(f"oauth:{scene}", "retained rule pause", cooldown_until=state_db.now_ms() + 600000,
                                      rule_id="switch-consumer-rule")
    elif state == "model_frozen":
        cooldown.record_error(f"oauth:{scene}", "gemini-3.1-pro-high", "retained failure", cooldown_until=-1)
    before = copy.deepcopy(om.get_account(scene))
    errors = copy.deepcopy(OAuthControl().cooldown_entries_snapshot())
    close()
    text, kb = menu._list_text_and_kb(stats_loading=True)
    first_line = next(line for line in text.splitlines() if "<code>switch-consumer@example.test</code>" in line)
    assert "正常 0" in text and "渠道关闭 1" in text
    assert first_line.startswith("1. " + expected_icon)
    assert "[渠道开关已关闭]" in first_line
    assert expected_tag in text
    assert om.get_account(scene) == before and OAuthControl().cooldown_entries_snapshot() == errors
    assert menu._filter_account(om.get_account(scene), menu._FILTER_AVAILABLE) is False
    # Actual rendering, not just status helpers; show the delivered HTML in logs.
    print("TG_LIST", state, text, "\nTG_KEYBOARD", json.dumps(kb, ensure_ascii=False))


def test_telegram_open_list_still_renders_normal(scene):
    from src.telegram.menus import oauth_menu as menu
    text, _ = menu._list_text_and_kb(stats_loading=True)
    assert "正常 1" in text and "渠道关闭" not in text
    assert "1. ✅ <code>switch-consumer@example.test</code>" in text


def test_manual_real_upstream_failure_is_not_hidden(scene, monkeypatch):
    async def failed(*a, **kw):
        raise RuntimeError("synthetic upstream failure")
    control = OAuthControl()
    monkeypatch.setattr(control.backend, "force_refresh", failed)
    with pytest.raises(ManagementError) as caught:
        control.refresh_token(telegram_context("tg:42"), scene)
    assert caught.value.code is ManagementErrorCode.UPSTREAM_ERROR
    assert caught.value.retryable


@pytest.mark.parametrize("native", [False, True], ids=["http", "native"])
@pytest.mark.parametrize("all_accounts", [False, True], ids=["single", "all"])
def test_manual_usage_presend_close_is_local_or_skipped(scene, monkeypatch, native, all_accounts, failure_notifications):
    from src.management_control.operations import OperationStore
    attempted, sent = presend_close(monkeypatch, native=native)
    before = copy.deepcopy(om.get_account(scene))
    cache_before = state_db.quota_load(scene)
    control, ctx = OAuthControl(), telegram_context("tg:42")
    store = OperationStore(max_workers=1)
    try:
        operation = (control.refresh_all_usage(ctx, store) if all_accounts
                     else control.refresh_usage(ctx, scene, store))
        current = wait(store, ctx, operation)
        assert len(attempted) == 1 and sent == []
        if all_accounts:
            assert current.result["failed"] == 0 and current.result["skipped"] == 1
            assert current.result["accounts"] == [{"accountId": scene, "status": "skipped", "reason": "channel_disabled"}]
        else:
            assert current.error.code is ManagementErrorCode.INVALID_OPERATION_STATE
            assert not current.error.retryable
        assert failure_notifications == [] and om.get_account(scene) == before
        assert state_db.quota_load(scene) == cache_before
        print("MANUAL_USAGE", all_accounts, native, "sent=0 local_rejection_or_skip=True cache_unchanged=True")
    finally:
        store.close()


@pytest.mark.parametrize("native", [False, True], ids=["http", "native"])
@pytest.mark.parametrize("action", ["sync_models", "refresh_token", "refresh_usage"])
def test_notification_operation_preserves_local_rejection(scene, monkeypatch, native, action, failure_notifications):
    from src.management_control.operations import OperationStore
    from src.notifications import actions, subjects
    from src.notifications.events import Effect, NotificationEvent
    config.update(lambda c: c.setdefault("telegram", {}).update(adminIds=[42]))
    attempted, sent = presend_close(monkeypatch, native=native)
    before = copy.deepcopy(om.get_account(scene))
    if action == "sync_models":
        close()
        sample = NotificationEvent("operation.attention", subjects.account(before), Effect("confirmed", "saved"),
            {"operation": "同步", "result": "未完成", "stages": [{"name": "模型目录", "status": "failed"}]})
    elif action == "refresh_token":
        sample = NotificationEvent("account.auth.refresh_failed", subjects.account(before), Effect("confirmed", "not_disabled"),
            {"error_code": "fixture", "retryable": True, "auth_error": False})
    else:
        sample = NotificationEvent("account.quota.blocked", subjects.account(before), Effect("confirmed", "account_paused"),
            {"windows": ["five_hour"]})
    store = OperationStore(max_workers=1)
    monkeypatch.setattr(actions, "_control", OAuthControl())
    monkeypatch.setattr(actions, "_operations", store)
    monkeypatch.setattr(actions, "_active", {})
    monkeypatch.setattr(actions, "_listeners", {})
    ctx = actions._context(42)
    try:
        receipt = actions.execute(sample.record(), action, 42)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            current = store.get(ctx, receipt["id"])
            if current.status.value not in {"queued", "running"}:
                break
            time.sleep(.005)
        else:
            pytest.fail("notification operation did not finish")
        assert current.error.code is ManagementErrorCode.INVALID_OPERATION_STATE
        assert not current.error.retryable
        # OperationStore intentionally publishes stable codes, not raw messages.
        assert current.error.message == "INVALID_OPERATION_STATE"
        assert len(attempted) == (0 if action == "sync_models" else 1) and sent == []
        assert failure_notifications == [] and om.get_account(scene) == before
        print("NOTIFICATION_OPERATION", action, native, current.error.code.value, "sent=0 failed_notifications=0")
    finally:
        store.close()


@pytest.mark.parametrize("native", [False, True], ids=["http", "native"])
@pytest.mark.asyncio
async def test_local_close_does_not_emit_upstream_failure_diagnostic(scene, monkeypatch, native, caplog):
    attempted, sent = presend_close(monkeypatch, native=native)
    await om.proactive_refresh_once()
    assert len(attempted) == 1 and sent == []
    assert not [r for r in caplog.records if r.name == "src.safe_diagnostics" and "management_failure" in r.message]


@pytest.mark.parametrize("native", [False, True], ids=["http", "native"])
@pytest.mark.parametrize("action", ["token", "usage"])
def test_telegram_manual_presend_close_renders_local_refusal(scene, monkeypatch, native, action, caplog, failure_notifications):
    from src import oauth_refresh_failure
    from src.telegram.menus import oauth_menu as menu
    attempted, sent = presend_close(monkeypatch, native=native)
    before = copy.deepcopy(om.get_account(scene))
    applied, rendered = [], []
    apply = oauth_refresh_failure.apply

    def observed(*args, **kwargs):
        applied.append(args)
        return apply(*args, **kwargs)

    monkeypatch.setattr(oauth_refresh_failure, "apply", observed)
    monkeypatch.setattr(menu.ui, "answer_cb", lambda *a, **kw: None)
    monkeypatch.setattr(menu.ui, "send", lambda chat, text, **kw: rendered.append(text))
    monkeypatch.setattr(menu.ui, "edit", lambda chat, mid, text, **kw: rendered.append(text))
    def edit_detail(*args, **kwargs):
        rendered.append(kwargs.get("prefix", ""))
        return True
    monkeypatch.setattr(menu, "_edit_cached_detail", edit_detail)
    short = menu.ui.register_code(scene)
    if action == "token":
        menu.on_refresh_token(42, 10, "fixture-callback", short)
    else:
        menu.on_refresh_usage(42, 10, "fixture-callback", short)
    assert len(attempted) == 1 and sent == []
    assert applied == [] and failure_notifications == []
    text = "\n".join(rendered)
    assert "渠道开关已关闭" in text
    assert "刷新失败" not in text and "远端操作结果未确认" not in text
    assert not [r for r in caplog.records if r.name == "src.safe_diagnostics" and "management_failure" in r.message]
    assert om.get_account(scene) == before
    print("TG_MANUAL_CLOSE", action, native, text, "sent=0 failure_apply=0 failed_notifications=0")
