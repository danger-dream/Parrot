"""Downstream Key protection: shared guard, management API and Telegram prompt."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from src import apikey_guard, apikey_guard_notify, state_db
from src.management_api.dependencies import get_management_context
from src.management_auth import Capability
from src.management_control.apikey import ApiKeySource
from src.state_store import StateStore
from src.telegram import bot, states, ui
from src.telegram.menus import apikey_menu as menu
from src.tests.test_management_apikey_api import build_app, session_headers
from src.tests.test_management_apikey_control import assert_error, context, make_control


@pytest.fixture
def guard_clock(tmp_path, monkeypatch):
    # Use the real compare-and-clear and durable store. Never publish a notification.
    db = StateStore(str(tmp_path / "runtime.json"), str(tmp_path / "durable.json"))
    db.start()
    clock = [1_767_225_600_123]  # 2026-01-01 08:00:00.123 Beijing
    cfg = {"apiKeyGuard": {"warn": 1, "stop": 2, "hits": 2, "stages": [5]}}
    monkeypatch.setattr(state_db, "_store", db)
    monkeypatch.setattr(state_db, "now_ms", lambda: clock[0])
    monkeypatch.setattr(apikey_guard, "_guard", None)
    monkeypatch.setattr(apikey_guard, "config", SimpleNamespace(get=lambda: cfg))
    monkeypatch.setattr(apikey_guard_notify, "notify", AsyncMock())
    try:
        yield clock
    finally:
        db.close()


def trigger(name, *, repeated=False):
    async def record():
        await apikey_guard.failure(name, "parameter", "model-a")
        if repeated:
            await apikey_guard.success(name)
        await apikey_guard.failure(name, "parameter", "model-a")

    asyncio.run(record())
    row = apikey_guard.status(name)
    assert row is not None
    return row


def test_rotation_and_limiter_reset_keep_protection_but_deletion_forgets_it(guard_clock):
    control, _, _, _ = make_control()
    read = context(Capability.READ)
    secrets = context(Capability.SECRETS_WRITE)
    admin = context(Capability.DESTRUCTIVE)
    initial = trigger("alpha")
    key = control.get_api_key(read, "alpha")
    assert key.protection.id == initial["id"] and key.enabled
    assert_error("CAPABILITY_DENIED", lambda: control.clear_api_key_protection(
        read, "alpha", restriction_id=initial["id"], if_match=key.revision,
    ))
    control.reset_api_key_limiter(context(Capability.WRITE), "alpha")
    plan = control.plan_regeneration(secrets, "alpha")
    rotated = control.regenerate_api_key(secrets, "alpha", plan_id=plan.plan_id, plan_token=plan.plan_token)
    assert rotated.api_key.protection == key.protection
    replaced = control.replace_api_key_secret(
        secrets, "alpha", custom_secret="new-secret", if_match=rotated.api_key.revision,
    )
    assert replaced.api_key.protection == key.protection
    assert_error("REVISION_CONFLICT", lambda: control.delete_api_key(admin, "alpha", if_match=key.revision))
    assert apikey_guard.status("alpha") == initial
    control.delete_api_key(admin, "alpha", if_match=replaced.api_key.revision)
    assert apikey_guard.status("alpha") is None
    recreated = control.create_api_key(secrets, name="alpha", mode=ApiKeySource.CUSTOM, custom_secret="fresh-secret")
    assert recreated.api_key.protection is None
    assert trigger("alpha")["level"] == 1


def test_http_protection_is_readable_but_clearing_requires_current_key_and_restriction(tmp_path, guard_clock):
    app, runtime, control, config, limiter = build_app(tmp_path)
    root = "/api/management/v1/api-keys"
    path = root + "/busy/actions/clear-protection"
    headers = session_headers(runtime)
    client = TestClient(app)
    try:
        initial = trigger("busy", repeated=True)
        app.dependency_overrides[get_management_context] = lambda: context(Capability.READ)
        items = client.get(root, headers=headers).json()["data"]["items"]
        assert items[0]["protection"] is None and items[1]["protection"] == initial
        detail = client.get(root + "/busy", headers=headers).json()["data"]
        assert detail["protection"] == initial and detail["protection"]["rule"] == "repeated"
        assert detail["enabled"] is False and detail["secret"] is None
        confirmed = {**headers, "If-Match": detail["revision"]}
        body = {"restrictionId": initial["id"]}
        assert client.post(path, json=body, headers=confirmed).status_code == 403
        app.dependency_overrides.clear()
        assert client.post(path, json=body, headers=headers).json()["error"]["code"] == "CONFIRMATION_REQUIRED"
        assert client.post(path, json={}, headers=confirmed).status_code == 422
        wrong = {**headers, "If-Match": items[0]["revision"]}
        assert client.post(path, json=body, headers=wrong).json()["error"]["code"] == "REVISION_CONFLICT"
        assert apikey_guard.status("busy") == initial

        guard_clock[0] = initial["until"]
        assert client.post(path, json=body, headers=confirmed).status_code == 409
        current = trigger("busy")
        assert current["permanent"] and current["until"] is None
        assert client.get(root + "/busy", headers=headers).json()["data"]["protection"] == current
        stale = client.post(path, json=body, headers=confirmed)
        assert stale.status_code == 409 and stale.json()["error"]["code"] == "STATE_CONFLICT"
        assert apikey_guard.status("busy") == current

        body = {"restrictionId": current["id"]}
        result = client.post(path, json=body, headers=confirmed)
        assert result.status_code == 200 and "ccp-busy-secret" not in result.text
        key = result.json()["data"]
        assert key["protection"] is None and key["enabled"] is False and key["revision"] == detail["revision"]
        assert client.post(path, json=body, headers=confirmed).status_code == 409
        assert config.update_calls == 0 and not limiter.forgot
        record, = control._audit.snapshot()
        assert (record.action, record.actor, record.target) == ("apikey.protection.clear", "administrator", "busy")
        assert trigger("busy")["level"] == 1
    finally:
        runtime.close()


# One-shot prompts cannot be replayed from the archived static callbacks. These
# additional contract families are checked against the actual buttons and state.
PROTECTION_CALLBACKS = {"ak:clear:", "ak:clear_exec:"}
PROTECTION_STATES = {"ak_clear_protection"}


def _button(kb, label):
    return next(b["callback_data"] for row in kb["inline_keyboard"] for b in row if label in b["text"])


def _callback(data, *, chat=42, message=100):
    bot._handle_callback({
        "id": "cb", "data": data, "from": {"id": chat},
        "message": {"message_id": message, "chat": {"id": chat}},
    })


def test_telegram_status_and_single_use_target_bound_confirmation(guard_clock, monkeypatch):
    control, config, _, audit = make_control()
    edits, answers = [], []
    monkeypatch.setattr(menu, "_CONTROL", control)
    monkeypatch.setattr(menu, "_schedule_detail_stats", lambda *args, **kwargs: None)
    monkeypatch.setattr(states, "_states", {})
    monkeypatch.setattr(ui, "_code_to_name", {})
    monkeypatch.setattr(ui, "is_admin", lambda chat: chat in (42, 43))
    monkeypatch.setattr(ui, "answer_cb", lambda cb, text=None, **kw: answers.append(text))
    monkeypatch.setattr(ui, "edit", lambda chat, msg, text, reply_markup: edits.append((text, reply_markup)))
    paused = trigger("busy", repeated=True)
    listing, kb = menu._render_list()
    _callback(_button(kb, "busy"))
    detail, actions = edits[-1]
    for text in (listing, detail):
        assert "自动暂停" in text and "重复错误 2/3 次" in text and "第 1 次处罚" in text
        assert "请求参数错误" in text and "北京时间" in text
        assert "2026-01-01 08:00:00" in text and "2026-01-01 08:05:01" in text
    assert "手动停用" in detail
    open_prompt = _button(actions, "解除自动限制")
    _callback(open_prompt)
    prompt, kb = edits[-1]
    assert "busy" in prompt and "处罚级别将清零" in prompt and "仍将保持手动停用" in prompt
    assert "ccp-busy-secret" not in prompt
    old = _button(kb, "确认解除")
    assert {":".join(data.split(":", 2)[:2]) + ":" for data in (open_prompt, old)} == PROTECTION_CALLBACKS
    assert {states.get_state(42)["action"]} == PROTECTION_STATES
    assert len(old.encode()) <= 64 and paused["id"] not in old
    _callback(_button(kb, "取消"))
    _callback(old)
    assert "过期" in answers[-1] and apikey_guard.status("busy") == paused

    _callback(open_prompt)
    stale = _button(edits[-1][1], "确认解除")
    guard_clock[0] = paused["until"]
    permanent = trigger("busy")
    _callback(stale)
    assert "未执行解除" in answers[-1] and apikey_guard.status("busy") == permanent
    detail, actions = edits[-1]
    assert "永久禁用" in detail and "需管理员解除" in detail and "连续错误 2 次" in detail
    assert "永久禁用" in menu._render_list()[0]
    _callback(_button(actions, "解除自动限制"))
    confirm = _button(edits[-1][1], "确认解除")
    _callback(confirm, chat=99)
    _callback(confirm, chat=43)
    _callback(confirm, message=101)
    _callback(stale)
    assert not audit.snapshot() and apikey_guard.status("busy") == permanent
    _callback(confirm)
    assert "仍为手动停用" in answers[-1] and apikey_guard.status("busy") is None
    assert config.value["apiKeys"]["busy"]["enabled"] is False
    assert "解除自动限制" not in str(edits[-1])
    _callback(confirm)
    assert "过期" in answers[-1]
    record, = audit.snapshot()
    assert (record.action, record.actor, record.target) == ("apikey.protection.clear", "telegram:42", "busy")


def test_disabled_summary_counts_protected_key_once_without_changing_admin_switch(tmp_path, guard_clock, monkeypatch):
    app, runtime, control, *_ = build_app(tmp_path)
    root = '/api/management/v1/api-keys'
    headers = session_headers(runtime)
    monkeypatch.setattr(menu, '_CONTROL', control)
    try:
        with TestClient(app) as client:
            first = trigger('alpha')
            trigger('busy')  # also manually disabled
            for path in (root, root + '?pageSize=1'):
                data = client.get(path, headers=headers).json()['data']
                assert data['items'][0]['enabled']
                assert data['summary']['disabled'] == 2
            assert '停用 2' in menu._render_list()[0]
            assert apikey_guard.clear('alpha', first['id'])
            assert client.get(root, headers=headers).json()['data']['summary']['disabled'] == 1
    finally:
        runtime.close()
