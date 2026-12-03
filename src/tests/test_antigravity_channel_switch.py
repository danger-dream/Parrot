"""Tests for the global Antigravity OAuth channel switch (default on + risk confirmation)."""
from __future__ import annotations

import copy
import json
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from src import affinity, config, cooldown, image_catalog, media_config, oauth_manager as om, state_db
from src.channel import registry
from src.management_control import ManagementError, ManagementErrorCode
from src.management_control.observability.common import telegram_context
from src.management_control.oauth import OAuthControl
from src.management_control.oauth.models import (
    CreateOAuthAccountCommand,
    ManualCredential,
    OAuthProvider,
    UpdateOAuthAccountCommand,
)
from src.management_control.system import DEFAULT_SETTINGS_CONTROL
from src.model_registry import offers as model_offers
from src.oauth import antigravity as ag_provider
from src.telegram.menus import oauth_menu, system_menu


def _admin_ctx():
    return telegram_context("tg:42")


def _ag_account(email: str = "ag-switch@example.test") -> dict:
    return {
        "provider": "antigravity",
        "type": "antigravity",
        "email": email,
        "project_id": "proj-switch",
        "access_token": "synthetic-at",
        "refresh_token": "synthetic-rt",
        "expired": "2999-01-01T00:00:00Z",
        "enabled": True,
        "models": ["gemini-3.1-pro-high"],
        "imageModels": ["gemini-3.1-flash-image"],
    }


def _api_channel_entry() -> dict:
    return {
        "name": "antigravity-api-proxy",
        "protocol": "openai-chat",
        "baseUrl": "https://api.example.invalid/v1",
        "apiKey": "sk-synthetic",
        "enabled": True,
        "models": [
            {"real": "gemini-3.1-pro-high", "alias": "gemini-3.1-pro-high"},
            {"real": "gemini-3.1-flash-image", "alias": "gemini-3.1-flash-image", "kind": "image"},
        ],
    }


@pytest.mark.parametrize("raw, expected", [
    (None, True),
    ({}, True),
    ({"antigravityOAuth": {}}, True),
    ({"antigravityOAuth": None}, True),
    ({"antigravityOAuth": {"tlsFingerprint": {"enabled": True, "profile": "antigravity-ls-2.36.0"}}}, True),
    ({"antigravityOAuth": {"enabled": "yes"}}, True),
    ({"antigravityOAuth": {"enabled": None}}, True),
    ({"antigravityOAuth": {"enabled": True}}, True),
    ({"antigravityOAuth": {"enabled": False}}, False),
])
def test_default_and_migrated_configs_preserve_antigravity_oauth_choice(tmp_path, monkeypatch, raw, expected):
    assert config.DEFAULT_CONFIG["antigravityOAuth"]["enabled"] is True
    assert ag_provider.is_oauth_enabled(config.DEFAULT_CONFIG) is True
    assert ag_provider.is_oauth_enabled(raw or {}) is expected

    path = tmp_path / "config.json"
    if raw is not None:
        path.write_text(json.dumps({"oauthAccounts": [_ag_account()], **raw}), encoding="utf-8")
    original = path.read_bytes() if path.exists() else None
    monkeypatch.setattr(config, "CONFIG_PATH", str(path))
    monkeypatch.setattr(config, "_cache", None)
    monkeypatch.setattr(config, "_mtime", 0.0)
    monkeypatch.setattr(config, "_reload_callbacks", [])
    monkeypatch.setattr(config, "_rejected_rewrite_version", None)

    loaded = config.get()
    assert loaded["antigravityOAuth"]["enabled"] is expected
    assert ag_provider.is_oauth_enabled() is expected
    assert DEFAULT_SETTINGS_CONTROL.get(_admin_ctx(), "channel-switches").antigravityOAuthEnabled is expected
    assert (path.read_bytes() if path.exists() else None) == original

    config.bootstrap_and_migrate()
    assert json.loads(path.read_text(encoding="utf-8"))["antigravityOAuth"]["enabled"] is expected
    assert config.reload()["antigravityOAuth"]["enabled"] is expected
    if raw is not None:
        assert config.get()["oauthAccounts"] == [_ag_account()]


@pytest.mark.asyncio
async def test_disabled_switch_blocks_antigravity_oauth_everywhere_but_preserves_api_and_freeze(monkeypatch):
    from src.openai.channel.registration import register_factories

    state_db.init()
    register_factories()
    before = copy.deepcopy(config.get())
    monkeypatch.setattr(config, "_reload_callbacks", [])
    registry.install_config_reload_hook()
    try:
        ag_acc = _ag_account()
        api_ch = _api_channel_entry()
        config.update(lambda cfg: cfg.update(
            oauthAccounts=[ag_acc],
            channels=[api_ch],
            antigravityOAuth={**cfg["antigravityOAuth"], "enabled": True},
        ))
        ag_key = om.get_account_key(ag_acc)
        ch_key = f"oauth:{ag_key}"
        assert registry.get_channel(ch_key) is not None
        assert registry.get_channel("api:antigravity-api-proxy") is not None

        # Record a permanent freeze & affinity while enabled, then turn switch OFF.
        cooldown.record_error(ch_key, cooldown.ACCOUNT_SCOPE, "VALIDATION_REQUIRED", cooldown_until=-1)
        affinity.upsert("fp-ag-switch", ch_key, "gemini-3.1-pro-high")
        assert cooldown.is_blocked(ch_key, cooldown.ACCOUNT_SCOPE)

        DEFAULT_SETTINGS_CONTROL.update_channel_switches(
            _admin_ctx(), {"antigravityOAuthEnabled": False},
        )

        # 1. Registry excludes Antigravity OAuth, keeps API channel, purges affinity, preserves freeze!
        assert registry.get_channel(ch_key) is None
        assert all(c.key != ch_key for c in registry.all_channels())
        assert registry.get_channel("api:antigravity-api-proxy") is not None
        assert affinity.get("fp-ag-switch") is None
        assert cooldown.is_blocked(ch_key, cooldown.ACCOUNT_SCOPE)

        # 2. Model registry excludes Antigravity OAuth offers while keeping API offers.
        offers = model_offers.collect(config.get())
        assert not any(o.source == ch_key for o in offers)
        assert any(o.source == "api:antigravity-api-proxy" for o in offers)

        # 3. Image catalog & media_config block Antigravity OAuth while keeping API image channel.
        img_sources = image_catalog.sources(config.get(), kind="image")
        assert not any(s.key == ch_key for s in img_sources)
        assert any(s.key == "api:antigravity-api-proxy" for s in img_sources)
        ms = media_config.oauth_state(ag_acc, "image", config.get())
        assert ms["enabled"] is False
        assert ms["independent_allowed"] is False
        assert "渠道开关已关闭" in (ms["unavailable_reason"] or "")

        # 4. All background OAuth tasks skip Antigravity with zero outbound calls.
        assert (await om.proactive_refresh_once()).get(ag_acc["email"]) == "skipped:channel_disabled"
        assert (await om.quota_monitor_once(scheduled=True)).get(ag_acc["email"]) == "skipped:channel_disabled"
        assert await om.ensure_quota_fresh(ag_key) is False
        assert (await om.refresh_account_models(ag_key))["action"] == "skipped:channel_disabled"
        assert await om.oauth_model_sync_once(force=True, trigger="background") == []

        # 5. Token refresh & low-level control-plane request fail closed.
        with pytest.raises(ag_provider.AntigravityOAuthDisabledError):
            await om.ensure_valid_token(ag_key)
        with pytest.raises(ag_provider.AntigravityOAuthDisabledError):
            ag_provider.request_sync("POST", "https://daily-cloudcode-pa.googleapis.com/v1internal:loadCodeAssist")

        # 6. OAuthControl blocks new login, manual import, re-enabling account, and manual usage refresh.
        ctrl = OAuthControl()
        ctx = _admin_ctx()
        with pytest.raises(ManagementError) as e_login:
            ctrl.start_login_flow(ctx, OAuthProvider.ANTIGRAVITY)
        assert e_login.value.code is ManagementErrorCode.INVALID_OPERATION_STATE
        with pytest.raises(ManagementError) as e_create:
            ctrl.create_account(
                ctx,
                CreateOAuthAccountCommand(
                    credential=ManualCredential(
                        provider=OAuthProvider.ANTIGRAVITY,
                        email="new@example.test",
                        access_token="at",
                        refresh_token="rt",
                    )
                ),
            )
        assert e_create.value.code is ManagementErrorCode.INVALID_OPERATION_STATE
        with pytest.raises(ManagementError) as e_enable:
            ctrl.update_account(ctx, ag_key, UpdateOAuthAccountCommand(enabled=True))
        assert e_enable.value.code is ManagementErrorCode.INVALID_OPERATION_STATE
        with pytest.raises(ManagementError) as e_status:
            ctrl.refresh_antigravity_status(ctx, ag_key)
        assert e_status.value.code is ManagementErrorCode.INVALID_OPERATION_STATE

        # 7. Re-enabling requires explicit confirmation, then restores channel while keeping freeze intact!
        with pytest.raises(ManagementError) as e_confirm:
            DEFAULT_SETTINGS_CONTROL.update_channel_switches(
                ctx, {"antigravityOAuthEnabled": True},
            )
        assert e_confirm.value.code is ManagementErrorCode.VALIDATION_FAILED
        assert registry.get_channel(ch_key) is None

        DEFAULT_SETTINGS_CONTROL.update_channel_switches(
            ctx, {"antigravityOAuthEnabled": True, "confirmAntigravityRisk": True},
        )
        assert DEFAULT_SETTINGS_CONTROL.get(ctx, "channel-switches").antigravityOAuthEnabled is True
        assert registry.get_channel(ch_key) is not None
        assert cooldown.is_blocked(ch_key, cooldown.ACCOUNT_SCOPE)
    finally:
        config.update(lambda cfg: (cfg.clear(), cfg.update(copy.deepcopy(before))))


def test_management_api_channel_switches_confirmation_and_roundtrip(tmp_path):
    from src.tests.test_webui_static_settings import API, bearer, build_app, key_session

    before = copy.deepcopy(config.get())
    try:
        config.update(lambda cfg: cfg["antigravityOAuth"].update({"enabled": False}))
        app, _runtime, _ = build_app(tmp_path)
        with TestClient(app) as client:
            headers = bearer(key_session(client).json()["data"]["credential"])

            got = client.get(f"{API}/settings/channel-switches", headers=headers)
            assert got.status_code == 200
            assert got.json()["data"]["antigravityOAuthEnabled"] is False
            rev = got.json()["data"]["revision"]

            # Enabling without risk confirmation must be rejected (422).
            rejected = client.patch(
                f"{API}/settings/channel-switches",
                json={"antigravityOAuthEnabled": True},
                headers={**headers, "If-Match": rev},
            )
            assert rejected.status_code == 422
            assert config.get()["antigravityOAuth"]["enabled"] is False

            # Enabling with confirmAntigravityRisk=True succeeds.
            enabled = client.patch(
                f"{API}/settings/channel-switches",
                json={"antigravityOAuthEnabled": True, "confirmAntigravityRisk": True},
                headers={**headers, "If-Match": rev},
            )
            assert enabled.status_code == 200
            assert enabled.json()["data"]["antigravityOAuthEnabled"] is True
            assert config.get()["antigravityOAuth"]["enabled"] is True

            # Disabling works without confirmation flag.
            disabled = client.patch(
                f"{API}/settings/channel-switches",
                json={"antigravityOAuthEnabled": False},
                headers={**headers, "If-Match": enabled.json()["data"]["revision"]},
            )
            assert disabled.status_code == 200
            assert disabled.json()["data"]["antigravityOAuthEnabled"] is False
            assert config.get()["antigravityOAuth"]["enabled"] is False
    finally:
        config.update(lambda cfg: (cfg.clear(), cfg.update(copy.deepcopy(before))))


def test_telegram_channel_switch_requires_confirmation_and_blocks_login_when_off(monkeypatch):
    before = copy.deepcopy(config.get())
    try:
        config.update(lambda cfg: cfg["antigravityOAuth"].update({"enabled": False}))
        answers = []
        edits = []
        monkeypatch.setattr(system_menu.ui, "answer_cb", lambda cb, text="", show_alert=False: answers.append((text, show_alert)))
        monkeypatch.setattr(system_menu.ui, "edit", lambda cid, mid, text, reply_markup=None: edits.append((text, reply_markup)))
        monkeypatch.setattr(oauth_menu.ui, "answer_cb", lambda cb, text="", show_alert=False: answers.append((text, show_alert)))

        # Login callback blocked with alert when switch is off.
        oauth_menu.on_login_antigravity_start(42, 100, "cb-login")
        assert answers[-1][1] is True and "渠道开关已关闭" in answers[-1][0]

        # Open channel switches menu -> shows disabled and confirm button.
        assert system_menu.handle_callback(42, 100, "cb-show", "sys:show:channel_switches") is True
        assert "已关闭" in edits[-1][0]

        # Click enable -> shows risk confirmation page without enabling yet!
        assert system_menu.handle_callback(42, 100, "cb-ask", "sys:chsw:ag_confirm") is True
        assert "疑似会被" in edits[-1][0]
        assert ag_provider.is_oauth_enabled() is False

        # Confirm enable -> actually enables.
        assert system_menu.handle_callback(42, 100, "cb-yes", "sys:chsw:ag_enable") is True
        assert ag_provider.is_oauth_enabled() is True
        assert "已启用" in edits[-1][0]

        # Disable -> turns off immediately.
        assert system_menu.handle_callback(42, 100, "cb-off", "sys:chsw:ag_disable") is True
        assert ag_provider.is_oauth_enabled() is False
    finally:
        config.update(lambda cfg: (cfg.clear(), cfg.update(copy.deepcopy(before))))


@pytest.mark.asyncio
async def test_p1_midflight_close_blocks_dispatch_images_and_reset_without_cache_pollution(monkeypatch):
    from src import oauth_manager
    from src.antigravity import DispatchGuardError, images as ag_images
    from src.channel.antigravity_oauth_channel import AntigravityOAuthChannel
    from src.oauth import antigravity as ag_provider, antigravity_reset

    before = copy.deepcopy(config.get())
    try:
        ag_acc = {
            "provider": "antigravity",
            "email": "midflight@example.invalid",
            "project_id": "proj-mid",
            "access_token": "at-mid",
            "refresh_token": "rt-mid",
            "expired": "2099-01-01T00:00:00Z",
            "enabled": True,
            "models": ["gemini-3-flash"],
        }
        config.update(lambda cfg: cfg.update({
            "antigravityOAuth": {"enabled": True},
            "oauthAccounts": [ag_acc],
        }))
        ag_key = oauth_manager.get_account_key(ag_acc)
        ch = AntigravityOAuthChannel(ag_acc)
        # Flip switch off while channel instance already exists.
        config.update(lambda cfg: cfg["antigravityOAuth"].update({"enabled": False}))

        with pytest.raises(DispatchGuardError):
            await ch.build_upstream_request(
                {"model": "gemini-3-flash", "input": "hi"},
                "gemini-3-flash",
                ingress_protocol="responses",
            )
        # Verify already-built native request also fails validate_dispatch when switch is off.
        with pytest.raises(DispatchGuardError):
            ch.validate_dispatch("gemini-3-flash", ("gemini-3-flash",))

        # Remote reference download must not be invoked when switch is off.
        downloaded = []
        async def _boom(*args, **kwargs):
            downloaded.append(args)
            raise AssertionError("reference_bytes must not run when switch is off")

        monkeypatch.setattr(ag_images.image_artifacts, "reference_bytes", _boom)
        with pytest.raises(ag_provider.AntigravityOAuthDisabledError):
            await ag_images.prepare_edit_inputs(
                type("Parsed", (), {"input_images": ["https://example.com/a.png"], "mask_url": None})(),
            )
        assert downloaded == []

        # Reset status query must refuse without polluting cache with failed/network.
        saved_cache = []
        monkeypatch.setattr(antigravity_reset, "_publish_status", lambda *a, **kw: saved_cache.append((a, kw)))
        with pytest.raises(ag_provider.AntigravityOAuthDisabledError):
            antigravity_reset.refresh_status(ag_acc)
        assert saved_cache == []
    finally:
        config.update(lambda cfg: (cfg.clear(), cfg.update(copy.deepcopy(before))))


def test_p1_bypass_write_paths_blocked_when_switch_closed(monkeypatch):
    from datetime import datetime, timezone
    from src import oauth_manager, state_db
    from src.management_auth.principal import AuthMethod, Capability, ManagementPrincipal
    from src.management_control.context import ManagementContext
    from src.management_control.errors import ManagementError, ManagementErrorCode
    from src.management_control.oauth import OAuthControl
    from src.telegram import states
    from src.telegram.menus import oauth_menu

    state_db.init()
    before = copy.deepcopy(config.get())
    try:
        ag_acc = {
            "provider": "antigravity",
            "email": "bypass@example.invalid",
            "project_id": "proj-bypass",
            "access_token": "at-old",
            "refresh_token": "rt-old",
            "expired": "2099-01-01T00:00:00Z",
            "enabled": False,
            "disabled_reason": "quota",
            "models": ["gemini-3-flash"],
        }
        config.update(lambda cfg: cfg.update({
            "antigravityOAuth": {"enabled": True},
            "oauthAccounts": [ag_acc],
        }))
        ag_key = oauth_manager.get_account_key(ag_acc)
        ctrl = OAuthControl()
        ctx = ManagementContext(
            actor=ManagementPrincipal(
                subject_id="test-admin",
                auth_method=AuthMethod.MANAGEMENT_KEY,
                roles=frozenset({"admin"}),
                issued_at=datetime.now(timezone.utc),
                capabilities=frozenset({Capability.READ, Capability.WRITE, Capability.SECRETS_WRITE, Capability.DESTRUCTIVE}),
            ),
            request_id="req-bypass",
        )
        # Stage a 409 replace plan while switch is ON.
        incoming = dict(ag_acc, access_token="at-new")
        with pytest.raises(Exception) as exc_info:
            ctrl._replace_conflict(ctx, account_id=ag_key, old_account=ag_acc, entry=incoming)
        token = exc_info.value.plan_token

        # Turn switch OFF before committing plan or calling legacy/TG paths.
        config.update(lambda cfg: cfg["antigravityOAuth"].update({"enabled": False}))
        with pytest.raises(ManagementError) as err:
            ctrl._commit_replace_plan(ctx, token)
        assert err.value.code is ManagementErrorCode.INVALID_OPERATION_STATE
        # Plan must NOT be consumed when blocked by switch.
        assert ctrl._replace_plans.inspect(token, actor_subject_id=ctx.actor.subject_id, kind="replace") is not None

        # Legacy add_account_entry must also be blocked.
        with pytest.raises(ManagementError) as add_err:
            ctrl.add_account_entry(ctx, dict(ag_acc, email="new-bypass@example.invalid"))
        assert add_err.value.code is ManagementErrorCode.INVALID_OPERATION_STATE

        # TG toggle enable and clear-quota-disabled must reject without mutating enabled.
        answers = []
        monkeypatch.setattr(oauth_menu.ui, "answer_cb", lambda cb, text="", show_alert=False: answers.append((text, show_alert)))
        short = oauth_menu.ui.register_code(ag_key)
        oauth_menu.on_toggle(42, 100, "cb-tog", short)
        assert answers[-1][1] is True and "渠道开关已关闭" in answers[-1][0]
        assert oauth_manager.get_account(ag_key)["enabled"] is False

        oauth_menu.handle_callback(42, 100, "cb-clr", f"oa:clear_err:{short}")
        assert answers[-1][1] is True and "渠道开关已关闭" in answers[-1][0]
        assert oauth_manager.get_account(ag_key)["enabled"] is False
        assert oauth_manager.get_account(ag_key)["disabled_reason"] == "quota"
        states.clear_all()
    finally:
        config.update(lambda cfg: (cfg.clear(), cfg.update(copy.deepcopy(before))))


def test_p2_concurrent_switch_returns_422_and_lb_preserves_hidden_antigravity_order(monkeypatch):
    from datetime import datetime, timezone
    from src import load_balancing, oauth_manager, state_db
    from src.channel import registry
    from src.management_auth.principal import AuthMethod, Capability, ManagementPrincipal
    from src.management_control.context import ManagementContext
    from src.management_control.errors import ManagementError, ManagementErrorCode
    from src.management_control.system.settings import SettingsControl

    state_db.init()
    before = copy.deepcopy(config.get())
    try:
        api_a = {"name": "api-a", "type": "openai-chat", "baseUrl": "https://a.invalid", "apiKey": "k", "enabled": True, "models": ["gpt-4o"]}
        api_b = {"name": "api-b", "type": "openai-chat", "baseUrl": "https://b.invalid", "apiKey": "k", "enabled": True, "models": ["gpt-4o"]}
        ag_acc = {
            "provider": "antigravity",
            "email": "lb@example.invalid",
            "project_id": "proj-lb",
            "access_token": "at-lb",
            "refresh_token": "rt-lb",
            "expired": "2099-01-01T00:00:00Z",
            "enabled": True,
            "models": ["gpt-4o"],
        }
        ag_key = "oauth:" + oauth_manager.get_account_key(ag_acc)
        config.update(lambda cfg: cfg.update({
            "antigravityOAuth": {"enabled": True},
            "channels": [api_a, api_b],
            "oauthAccounts": [ag_acc],
            "loadBalancing": {
                "initialized": True,
                "channelPriorityOrder": ["api:api-a", ag_key, "api:api-b"],
                "modelPriorityOrders": {"gpt-4o": ["api:api-a", ag_key, "api:api-b"]},
            },
        }))
        registry.rebuild_from_config()

        # Concurrent toggle simulation: switch turned off before atomic config.update runs.
        ctrl = SettingsControl()
        ctx = ManagementContext(
            actor=ManagementPrincipal(
                subject_id="test-admin",
                auth_method=AuthMethod.MANAGEMENT_KEY,
                roles=frozenset({"admin"}),
                issued_at=datetime.now(timezone.utc),
                capabilities=frozenset({Capability.READ, Capability.WRITE}),
            ),
            request_id="req-race",
        )
        config.update(lambda cfg: cfg["antigravityOAuth"].update({"enabled": False}))
        with pytest.raises(ManagementError) as race_err:
            ctrl.update_channel_switches(
                ctx,
                {"antigravity_oauth_enabled": True, "confirm_antigravity_risk": False},
            )
        assert race_err.value.code is ManagementErrorCode.VALIDATION_FAILED

        # While switch is OFF, reorder visible API channels [api-b, api-a].
        registry.rebuild_from_config()
        assert registry.get_channel(ag_key) is None
        load_balancing.save_channel_order(["api:api-b", "api:api-a"])
        load_balancing.save_model_order("gpt-4o", ["api:api-b", "api:api-a"])

        # Re-enable switch -> hidden AG account must remain preserved at its relative slot (index 1, not dropped to tail).
        lb = config.get()["loadBalancing"]
        assert lb["channelPriorityOrder"] == ["api:api-b", ag_key, "api:api-a"]
        assert lb["modelPriorityOrders"]["gpt-4o"] == ["api:api-b", ag_key, "api:api-a"]
    finally:
        config.update(lambda cfg: (cfg.clear(), cfg.update(copy.deepcopy(before))))
        registry.rebuild_from_config()


def test_p2_disabled_ui_availability_model_center_and_refresh_actions(monkeypatch):
    from datetime import datetime, timezone
    from src import oauth_manager, state_db
    from src.channel import registry
    from src.management_auth.principal import AuthMethod, Capability, ManagementPrincipal
    from src.management_control.context import ManagementContext
    from src.management_control.errors import ManagementError, ManagementErrorCode
    from src.management_control.models.control import ModelCenterControl
    from src.management_control.oauth import OAuthControl
    from src.management_control.operations import OperationStore

    state_db.init()
    before = copy.deepcopy(config.get())
    try:
        ag_acc = {
            "provider": "antigravity",
            "email": "ui-state@example.invalid",
            "project_id": "proj-ui",
            "access_token": "at-ui",
            "refresh_token": "rt-ui",
            "expired": "2099-01-01T00:00:00Z",
            "enabled": True,
            "models": ["gemini-ag-only"],
        }
        config.update(lambda cfg: cfg.update({
            "antigravityOAuth": {"enabled": False},
            "channels": [],
            "oauthAccounts": [ag_acc],
        }))
        registry.rebuild_from_config()
        ag_id = oauth_manager.get_account_key(ag_acc)
        ctx = ManagementContext(
            actor=ManagementPrincipal(
                subject_id="test-admin",
                auth_method=AuthMethod.MANAGEMENT_KEY,
                roles=frozenset({"admin"}),
                issued_at=datetime.now(timezone.utc),
                capabilities=frozenset({Capability.READ, Capability.WRITE, Capability.SECRETS_WRITE}),
            ),
            request_id="req-ui",
        )
        ctrl = OAuthControl()
        listed = ctrl.list_accounts(ctx)
        row = next(item for item in listed.items if item.account_id == ag_id)
        assert row.available is False
        assert row.disabled_reason == "渠道开关已关闭"

        # Single-account refresh_token / refresh_usage / sync_models must return 409 INVALID_OPERATION_STATE.
        store = OperationStore()
        for fn in (
            lambda: ctrl.refresh_token(ctx, ag_id),
            lambda: ctrl.refresh_usage(ctx, ag_id, store),
            lambda: ctrl.sync_models(ctx, ag_id, store),
        ):
            with pytest.raises(ManagementError) as err:
                fn()
            assert err.value.code is ManagementErrorCode.INVALID_OPERATION_STATE

        # Batch refresh_all_usage worker skips disabled AG instead of counting as failed.
        batch = ctrl._refresh_usage_worker([ag_id], continue_on_error=True)
        assert batch["failed"] == 0
        assert batch["skipped"] == 1
        assert batch["accounts"][0]["status"] == "skipped"

        # Model center must report effective_routable=False and unavailable_reason="channel_disabled".
        mc = ModelCenterControl(oauth=ctrl)
        model_list = mc.list_models(ctx)
        m = next(item for item in model_list.items if item.model_id == "gemini-ag-only")
        assert m.sources[0].effective_routable is False
        assert m.sources[0].unavailable_reason == "channel_disabled"
    finally:
        config.update(lambda cfg: (cfg.clear(), cfg.update(copy.deepcopy(before))))
        registry.rebuild_from_config()
