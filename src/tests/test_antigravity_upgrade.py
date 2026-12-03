from __future__ import annotations

import base64
import hashlib
from urllib.parse import parse_qs, urlparse

import httpx
import pytest

from src.oauth import antigravity as ag
from src.management_control.errors import ManagementError
from src.management_control.oauth.flows import OAuthFlowService
from src.management_control.oauth.models import CompleteOAuthLoginCommand, OAuthProvider
from src.tests.management_oauth_fakes import InMemoryOAuthBackend


HUB_236_USER_AGENT = "antigravity/hub/2.36.0 (aidev_client; os_type=linux; arch=amd64; cl=1031268331)"


def _flow(monkeypatch, *, official=False):
    monkeypatch.setattr(ag, "is_oauth_enabled", lambda cfg=None: True)
    backend = InMemoryOAuthBackend()
    if official:
        monkeypatch.setattr(backend, "antigravity_redirect_uri", lambda: ag.OFFICIAL_REDIRECT_URI)
    calls = []
    original = backend.antigravity_complete_login

    def complete(code, **kwargs):
        calls.append((code, kwargs))
        return original(code, **kwargs)

    monkeypatch.setattr(backend, "antigravity_complete_login", complete)
    return OAuthFlowService(backend), calls


def test_pkce_challenge_and_version_identity(monkeypatch):
    monkeypatch.setattr(ag, "_ag_cfg", lambda: {})
    verifier, challenge = ag.pkce_generate()
    assert 43 <= len(verifier) <= 128
    assert challenge == base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    query = parse_qs(urlparse(ag.build_login_url("state", code_challenge=challenge)).query)
    assert query["code_challenge"] == [challenge]
    assert query["code_challenge_method"] == ["S256"]
    assert "https://www.googleapis.com/auth/aicode" in query["scope"][0].split()
    assert query["redirect_uri"] == [ag.REDIRECT_URI]
    assert ag.DEFAULT_HUB_VERSION == "2.36.0"
    assert ag.request_user_agent() == HUB_236_USER_AGENT
    from src import config
    assert config.DEFAULT_CONFIG["antigravityOAuth"]["userAgent"] == HUB_236_USER_AGENT


def test_pkce_verifier_exchange_and_oauth_ua(monkeypatch):
    monkeypatch.setattr(ag, "_mock_mode_enabled", lambda: False)
    monkeypatch.setattr(ag, "_ag_cfg", lambda: {"enabled": True})
    calls = []

    def post(url, **kwargs):
        calls.append(kwargs)
        return httpx.Response(200, json={"access_token": "fake"}, request=httpx.Request("POST", url))

    from src.transports import go_tls

    monkeypatch.setattr(ag.network, "post_sync", post)
    monkeypatch.setattr(go_tls, "request_sync", lambda method, url, **kwargs: post(url, **kwargs))
    ag.exchange_code_sync("code", code_verifier="verifier")
    assert calls[0]["data"]["code_verifier"] == "verifier"
    assert calls[0]["headers"]["user-agent"] == "Go-http-client/1.1"
    ag.refresh_sync("refresh")
    assert "code_verifier" not in calls[1]["data"]
    assert "scope" not in calls[1]["data"]


def test_loopback_flow_keeps_state_check_and_passes_verifier(monkeypatch):
    service, calls = _flow(monkeypatch)
    flow = service.start("owner", OAuthProvider.ANTIGRAVITY)
    query = parse_qs(urlparse(flow.auth_url).query)
    assert query["code_challenge"][0]
    with pytest.raises(ManagementError):
        service.complete("owner", flow.flow_id, flow.flow_secret, CompleteOAuthLoginCommand(
            callback_url=ag.REDIRECT_URI + "?code=code",
        ))
    assert calls == []
    service.complete("owner", flow.flow_id, flow.flow_secret, CompleteOAuthLoginCommand(
        callback_url=ag.REDIRECT_URI + "?code=code&state=" + query["state"][0],
    ))
    verifier = calls[0][1]["code_verifier"]
    assert base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode() == query["code_challenge"][0]


def test_official_code_flow_is_actor_bound_one_shot_and_pkce_bound(monkeypatch):
    service, calls = _flow(monkeypatch, official=True)
    flow = service.start("owner", OAuthProvider.ANTIGRAVITY)
    command = CompleteOAuthLoginCommand(code="4/valid-code")
    with pytest.raises(ManagementError):
        service.complete("other", flow.flow_id, flow.flow_secret, command)
    with pytest.raises(ManagementError):
        service.complete("owner", flow.flow_id, "wrong-secret", command)
    assert calls == []
    service.complete("owner", flow.flow_id, flow.flow_secret, command)
    assert calls[0][0] == "4/valid-code"
    assert calls[0][1]["redirect_uri"] == ag.OFFICIAL_REDIRECT_URI
    verifier = calls[0][1]["code_verifier"]
    challenge = parse_qs(urlparse(flow.auth_url).query)["code_challenge"][0]
    assert base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode() == challenge
    with pytest.raises(ManagementError):
        service.complete("owner", flow.flow_id, flow.flow_secret, command)
    assert len(calls) == 1


@pytest.mark.parametrize("command", [
    CompleteOAuthLoginCommand(code="4/code", state="wrong-state"),
    CompleteOAuthLoginCommand(callback_url=ag.OFFICIAL_REDIRECT_URI + "?code=code"),
    CompleteOAuthLoginCommand(callback_url=ag.OFFICIAL_REDIRECT_URI + "?code=code&state=wrong"),
])
def test_official_flow_does_not_bypass_state_for_url_or_wrong_state(monkeypatch, command):
    service, calls = _flow(monkeypatch, official=True)
    flow = service.start("owner", OAuthProvider.ANTIGRAVITY)
    with pytest.raises(ManagementError):
        service.complete("owner", flow.flow_id, flow.flow_secret, command)
    assert calls == []


def test_loopback_flow_rejects_bare_code(monkeypatch):
    service, calls = _flow(monkeypatch)
    flow = service.start("owner", OAuthProvider.ANTIGRAVITY)
    with pytest.raises(ManagementError):
        service.complete("owner", flow.flow_id, flow.flow_secret, CompleteOAuthLoginCommand(code="4/code"))
    assert calls == []


def test_quota_uses_project_from_load_response(monkeypatch):
    monkeypatch.setattr(ag, "load_code_assist_sync", lambda *args, **kwargs: {
        "cloudaicompanionProject": "project-a", "paidTier": {},
    })
    calls = []
    monkeypatch.setattr(ag, "fetch_quota_summary_sync", lambda token, **kwargs: calls.append(kwargs) or [])
    ag.fetch_usage_sync("fake-token", account_key="account")
    assert calls == [{"account_key": "account", "project_id": "project-a"}]


def test_quota_body_carries_only_known_project(monkeypatch):
    monkeypatch.setattr(ag, "_mock_mode_enabled", lambda: False)
    monkeypatch.setattr(ag, "_ag_cfg", lambda: {"enabled": True})
    calls = []

    def post(url, **kwargs):
        calls.append({"url": url, **kwargs})
        return httpx.Response(200, json={}, request=httpx.Request("POST", url))

    from src.transports import go_tls

    monkeypatch.setattr(ag.network, "post_sync", post)
    monkeypatch.setattr(go_tls, "request_sync", lambda method, url, **kwargs: post(url, **kwargs))
    ag.fetch_quota_summary_sync("token", project_id="project-a")
    ag.fetch_quota_summary_sync("token")
    assert [item["json"] for item in calls] == [{"project": "project-a"}, {}]
    assert all(item["url"] == f"{ag.daily_api_base_url()}/{ag.API_VERSION}:retrieveUserQuotaSummary" for item in calls)


def test_control_plane_selects_go_for_converged_profiles_and_fails_closed_on_unknown(monkeypatch):
    import sys
    from types import SimpleNamespace
    calls = []
    monkeypatch.setitem(sys.modules, "src.transports.go_tls", SimpleNamespace(
        request_sync=lambda method, url, **kwargs: calls.append(("go", method, kwargs)) or "go-result",
    ))
    monkeypatch.setattr(ag.network, "post_sync", lambda url, **kwargs: calls.append(("old", "POST", kwargs)) or "old-result")
    for setting, expected in [
        ({"enabled": False, "profile": ag.DEFAULT_TLS_PROFILE}, "old-result"),
        ({"enabled": False, "profile": "chrome131"}, "old-result"),
        ({"enabled": True, "profile": ""}, "go-result"),
        ({"enabled": True, "profile": "chrome131"}, "go-result"),
        ({"enabled": True, "profile": " chrome131 "}, "go-result"),
        ({"enabled": True, "profile": "antigravity-ls-2.22.0"}, "go-result"),
        ({"enabled": True, "profile": ag.DEFAULT_TLS_PROFILE}, "go-result"),
        ({"enabled": True, "profile": " " + ag.DEFAULT_TLS_PROFILE + "\t"}, "go-result"),
        ({"enabled": False, "profile": " " + ag.DEFAULT_TLS_PROFILE + " "}, "old-result"),
    ]:
        monkeypatch.setattr(ag, "_ag_cfg", lambda: {"enabled": True, "tlsFingerprint": setting})
        assert ag.request_sync("POST", "https://example.invalid", json={}, proxy_purpose="oauth_antigravity", proxy_channel="oauth:account") == expected
        assert calls[-1][2]["proxy_channel"] == "oauth:account"

    before = len(calls)
    monkeypatch.setattr(ag, "_ag_cfg", lambda: {"enabled": True, "tlsFingerprint": {"enabled": True, "profile": "operator-custom"}})
    with pytest.raises(ValueError, match="unsupported TLS fingerprint profile"):
        ag.request_sync("POST", "https://example.invalid", json={})
    assert len(calls) == before


@pytest.mark.parametrize("method", ["GET", "POST"])
def test_padded_ls_profile_matches_generation_and_never_falls_back(monkeypatch, method):
    import sys
    from types import SimpleNamespace
    from src.channel import antigravity_oauth_channel as channel
    from src.transports.fingerprint import FingerprintBackendUnavailable

    setting = {"enabled": True, "tlsFingerprint": {"enabled": True, "profile": " " + ag.DEFAULT_TLS_PROFILE + " "}}
    monkeypatch.setattr(ag, "_ag_cfg", lambda: setting)
    monkeypatch.setattr(channel, "_provider_cfg", lambda: setting)
    monkeypatch.setattr(channel.oauth_manager, "account_state_key", lambda account: "test-state")
    generated = channel.AntigravityOAuthChannel({"email": "test@example.invalid", "project_id": "test-project"})
    assert generated.tls_fingerprint == ag.DEFAULT_TLS_PROFILE
    calls = []

    def unavailable(*args, **kwargs):
        calls.append("go")
        raise FingerprintBackendUnavailable("synthetic missing backend")

    monkeypatch.setitem(sys.modules, "src.transports.go_tls", SimpleNamespace(request_sync=unavailable))
    monkeypatch.setattr(ag.network, "get_sync", lambda *args, **kwargs: calls.append("ordinary"))
    monkeypatch.setattr(ag.network, "post_sync", lambda *args, **kwargs: calls.append("ordinary"))
    with pytest.raises(FingerprintBackendUnavailable):
        ag.request_sync(method, "https://example.invalid/control")
    assert calls == ["go"]


@pytest.mark.parametrize("fingerprint, expected", [
    ({}, {"enabled": True, "profile": ag.DEFAULT_TLS_PROFILE}),
    ({"profile": ag.DEFAULT_TLS_PROFILE}, {"enabled": True, "profile": ag.DEFAULT_TLS_PROFILE}),
    ({"enabled": True}, {"enabled": True, "profile": ag.DEFAULT_TLS_PROFILE}),
    ({"enabled": False}, {"enabled": False, "profile": ag.DEFAULT_TLS_PROFILE}),
    ({"enabled": True, "profile": "chrome131"}, {"enabled": True, "profile": ag.DEFAULT_TLS_PROFILE}),
    ({"enabled": False, "profile": "chrome131"}, {"enabled": False, "profile": ag.DEFAULT_TLS_PROFILE}),
    ({"enabled": True, "profile": " chrome131 "}, {"enabled": True, "profile": ag.DEFAULT_TLS_PROFILE}),
    ({"enabled": True, "profile": "antigravity-ls-2.22.0"}, {"enabled": True, "profile": ag.DEFAULT_TLS_PROFILE}),
    ({"enabled": False, "profile": ag.DEFAULT_TLS_PROFILE}, {"enabled": False, "profile": ag.DEFAULT_TLS_PROFILE}),
    ({"enabled": True, "profile": " " + ag.DEFAULT_TLS_PROFILE + " "}, {"enabled": True, "profile": " " + ag.DEFAULT_TLS_PROFILE + " "}),
    ({"enabled": True, "profile": "operator-profile", "extra": "keep"}, {"enabled": True, "profile": "operator-profile", "extra": "keep"}),
])
def test_existing_disk_profile_migration_preserves_credentials_and_custom_settings(tmp_path, monkeypatch, fingerprint, expected):
    import json
    from src import config

    old_scope = ag.SCOPES.removesuffix(" https://www.googleapis.com/auth/aicode")
    account = {"provider": "antigravity", "email": "test@example.invalid", "project_id": "test-project",
               "access_token": "synthetic-at", "refresh_token": "synthetic-rt", "scopes": old_scope,
               "models": ["selected"], "account_model_catalog": {"models": [{"id": "selected"}]}}
    custom = {"userAgent": "operator-client", "scope": ["custom-scope"],
              "redirectUri": "https://example.invalid/callback", "tokenEndpoint": "https://example.invalid/token"}
    raw = {"oauth": {"mockMode": True}, "oauthAccounts": [account],
           "antigravityOAuth": {**custom, "tlsFingerprint": fingerprint}}
    path = tmp_path / "existing.json"
    path.write_text(json.dumps(raw), encoding="utf-8")
    monkeypatch.setattr(config, "CONFIG_PATH", str(path))
    loaded = config._load_from_disk(persist=True)
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert loaded["antigravityOAuth"]["tlsFingerprint"] == expected
    assert loaded["oauthAccounts"] == saved["oauthAccounts"] == [account]
    assert all(loaded["antigravityOAuth"][key] == value for key, value in custom.items())
    assert saved == loaded
    serialized = path.read_bytes()
    assert config._load_from_disk(persist=True) == loaded
    assert path.read_bytes() == serialized


def test_minimal_enabled_legacy_file_get_converges_control_plane_to_go(tmp_path, monkeypatch):
    import json
    import sys
    from types import SimpleNamespace
    from src import config

    path = tmp_path / "legacy.json"
    path.write_text('{"antigravityOAuth":{"enabled":true,"tlsFingerprint":{"enabled":true}}}', encoding="utf-8")
    monkeypatch.setattr(config, "CONFIG_PATH", str(path))
    monkeypatch.setattr(config, "_cache", None)
    monkeypatch.setattr(config, "_mtime", 0.0)
    monkeypatch.setattr(config, "_reload_callbacks", [])
    monkeypatch.setattr(config, "_rejected_rewrite_version", None)
    calls = []
    monkeypatch.setattr(ag.network, "post_sync", lambda *a, **kw: pytest.fail("enabled legacy file must converge to Go"))
    monkeypatch.setitem(sys.modules, "src.transports.go_tls", SimpleNamespace(
        request_sync=lambda *a, **kw: calls.append("go"),
    ))
    original_bytes = path.read_bytes()
    assert config.get()["antigravityOAuth"]["tlsFingerprint"] == {"enabled": True, "profile": ag.DEFAULT_TLS_PROFILE}
    ag.request_sync("POST", "https://example.invalid/control")
    assert calls == ["go"]
    assert path.read_bytes() == original_bytes
    config.bootstrap_and_migrate()
    assert json.loads(path.read_text(encoding="utf-8"))["antigravityOAuth"]["tlsFingerprint"] == {
        "enabled": True, "profile": ag.DEFAULT_TLS_PROFILE,
    }
    assert config.reload()["antigravityOAuth"]["tlsFingerprint"]["profile"] == ag.DEFAULT_TLS_PROFILE


@pytest.mark.parametrize("initial", [None, {}, {"antigravityOAuth": {}}, {"antigravityOAuth": {"tlsFingerprint": {"enabled": True, "profile": "chrome131"}}}])
def test_new_and_upgraded_files_converge_to_current_ls_profile(tmp_path, monkeypatch, initial):
    import json
    from src import config

    path = tmp_path / "config.json"
    if initial is not None:
        path.write_text(json.dumps(initial), encoding="utf-8")
    monkeypatch.setattr(config, "CONFIG_PATH", str(path))
    loaded = config._load_from_disk(persist=True)
    assert loaded["antigravityOAuth"]["tlsFingerprint"] == {
        "enabled": True, "profile": ag.DEFAULT_TLS_PROFILE,
    }
    assert json.loads(path.read_text(encoding="utf-8")) == loaded
    assert config._load_from_disk(persist=True) == loaded
    assert config.DEFAULT_CONFIG["antigravityOAuth"]["tlsFingerprint"] == {
        "enabled": True, "profile": ag.DEFAULT_TLS_PROFILE,
    }


@pytest.mark.parametrize("saved_ua, stock", [
    pytest.param("antigravity/hub/2.9.1 darwin/arm64", True, id="stock-2.9.1"),
    pytest.param("antigravity/hub/2.22.0 (aidev_client; os_type=linux; arch=amd64; cl=995734886)", True, id="stock-2.22.0"),
    pytest.param("antigravity/hub/2.23.1 (aidev_client; os_type=linux; arch=amd64; cl=998881661)", True, id="stock-2.23.1"),
    pytest.param("antigravity/hub/2.32.1 (aidev_client; os_type=linux; arch=amd64; cl=1021296516)", True, id="stock-2.32.1"),
    pytest.param("custom-client", False, id="custom"),
    pytest.param("antigravity/hub/2.23.1 (aidev_client; os_type=linux; arch=amd64; cl=998881662)", False, id="custom-build"),
    pytest.param("antigravity/hub/2.32.1 (aidev_client; os_type=linux; arch=amd64; cl=1021296516) operator", False, id="custom-suffix"),
])
def test_stock_identity_migration_preserves_accounts_and_operator_overrides(tmp_path, monkeypatch, saved_ua, stock):
    import json
    from src import config

    old_scope = ag.SCOPES.removesuffix(" https://www.googleapis.com/auth/aicode")
    # Exercise the existing scope migration on an older stock file alongside
    # modern stock UAs that can coexist with an operator-specified scope.
    migrate_scope = saved_ua == "antigravity/hub/2.9.1 darwin/arm64"
    account = {"access_token": "stored", "refresh_token": "stored-refresh", "scopes": old_scope}
    overrides = {
        "redirectUri": "https://operator.example.invalid/callback",
        "apiBaseUrl": "https://operator.example.invalid/prod",
        "dailyApiBaseUrl": "https://operator.example.invalid/daily",
        "tlsFingerprint": {"enabled": False, "profile": ag.DEFAULT_TLS_PROFILE},
    }
    path = tmp_path / "existing.json"
    monkeypatch.setattr(config, "CONFIG_PATH", str(path))
    # Start with a fully initialized file so that UA-only migrations must
    # trigger their own write, independent of the default backfill.
    saved = config._load_from_disk(persist=True)
    saved["oauth"]["mockMode"] = True
    saved["oauthAccounts"] = [account]
    saved["antigravityOAuth"].update(
        **overrides, userAgent=saved_ua, scope=old_scope if migrate_scope else "custom-scope",
    )
    path.write_text(json.dumps(saved), encoding="utf-8")
    monkeypatch.setattr(config, "_cache", None)
    monkeypatch.setattr(config, "_mtime", 0.0)
    monkeypatch.setattr(config, "_reload_callbacks", [])
    monkeypatch.setattr(config, "_rejected_rewrite_version", None)
    expected_ua = HUB_236_USER_AGENT if stock else saved_ua
    assert ag.request_user_agent() == expected_ua
    loaded = config.bootstrap_and_migrate()
    section = loaded["antigravityOAuth"]
    assert section["userAgent"] == expected_ua
    assert section["scope"] == (ag.SCOPES if migrate_scope else "custom-scope")
    assert {key: section[key] for key in overrides} == overrides
    assert loaded["oauthAccounts"] == [account]
    assert json.loads(path.read_text(encoding="utf-8")) == loaded
    serialized = path.read_bytes()
    assert config.reload() == loaded
    assert path.read_bytes() == serialized


def test_generation_preserves_existing_credit_and_id_policy():
    from src.providers.antigravity_codec import wrap_cloud_code
    result = wrap_cloud_code({"contents": []}, model="gemini-test", project_id="project")
    assert "enabledCreditTypes" not in result
    assert "userPromptId" not in result
    assert result["requestId"].startswith("agent-")
    assert -(1 << 63) <= int(result["request"]["sessionId"]) < (1 << 63)


@pytest.mark.parametrize("raw_payload, expected_enabled", [
    ({"antigravityOAuth": None}, True),
    ({"antigravityOAuth": "broken"}, True),
    ({"antigravityOAuth": {"tlsFingerprint": None}}, True),
    ({"antigravityOAuth": {"tlsFingerprint": True}}, True),
    ({"antigravityOAuth": {"tlsFingerprint": "invalid"}}, True),
    ({"antigravityOAuth": {"tlsFingerprint": {"enabled": None}}}, True),
    ({"antigravityOAuth": {"tlsFingerprint": {"enabled": "yes"}}}, True),
    ({"antigravityOAuth": {"tlsFingerprint": False}}, False),
    ({"antigravityOAuth": {"tlsFingerprint": {"enabled": False}}}, False),
])
def test_malformed_antigravity_and_tls_fingerprint_config_never_silently_downgrade(
    tmp_path, monkeypatch, raw_payload, expected_enabled,
):
    import json
    from src import config
    from src.channel import antigravity_oauth_channel as ag_channel
    from src.management_control.oauth.backend import OAuthBackend
    from src.telegram.menus import oauth_menu
    from src.transports import go_tls

    path = tmp_path / "malformed.json"
    path.write_text(json.dumps(raw_payload), encoding="utf-8")
    monkeypatch.setattr(config, "CONFIG_PATH", str(path))
    monkeypatch.setattr(config, "_cache", None)
    monkeypatch.setattr(config, "_mtime", 0.0)
    monkeypatch.setattr(config, "_reload_callbacks", [])
    monkeypatch.setattr(config, "_rejected_rewrite_version", None)

    original_bytes = path.read_bytes()
    loaded = config.get()
    assert loaded["antigravityOAuth"]["tlsFingerprint"] == {
        "enabled": expected_enabled,
        "profile": ag.DEFAULT_TLS_PROFILE,
    }
    assert path.read_bytes() == original_bytes
    loaded = config.bootstrap_and_migrate()
    assert json.loads(path.read_text(encoding="utf-8"))["antigravityOAuth"]["tlsFingerprint"] == {
        "enabled": expected_enabled,
        "profile": ag.DEFAULT_TLS_PROFILE,
    }
    # Second reload is idempotent.
    serialized = path.read_bytes()
    assert config.reload() == loaded
    assert path.read_bytes() == serialized

    # Channel, control plane, Web settings, and TG menu all agree with each other.
    monkeypatch.setattr(ag_channel.oauth_manager, "account_state_key", lambda _acc: "state-key")
    ch = ag_channel.AntigravityOAuthChannel({"email": "u@example.invalid", "project_id": "p"})
    assert ch.tls_fingerprint == (ag.DEFAULT_TLS_PROFILE if expected_enabled else None)

    backend = OAuthBackend()
    assert backend._settings_from(raw_payload)[4] is expected_enabled
    assert backend._settings_from(loaded)[4] is expected_enabled
    monkeypatch.setattr(oauth_menu.oauth_control, "config_snapshot", lambda: raw_payload)
    assert oauth_menu._antigravity_tls_fingerprint_enabled() is expected_enabled

    calls = []
    monkeypatch.setattr(ag, "is_oauth_enabled", lambda cfg=None: True)
    monkeypatch.setattr(go_tls, "request_sync", lambda *a, **kw: calls.append("go") or "ok")
    monkeypatch.setattr(ag.network, "post_sync", lambda *a, **kw: calls.append("ordinary") or "ok")
    ag.request_sync("POST", "https://example.invalid/control")
    assert calls == (["go"] if expected_enabled else ["ordinary"])


def test_toggle_switch_rejects_unknown_profile_and_converges_legacy_profile(tmp_path, monkeypatch):
    import json
    from src import config
    from src.management_control.errors import ManagementErrorCode
    from src.management_control.oauth.backend import OAuthBackend
    from src.telegram.menus import oauth_menu

    path = tmp_path / "toggle.json"
    path.write_text(
        json.dumps({"antigravityOAuth": {"tlsFingerprint": {"enabled": False, "profile": "operator-custom"}}}),
        encoding="utf-8",
    )
    monkeypatch.setattr(config, "CONFIG_PATH", str(path))
    monkeypatch.setattr(config, "_cache", None)
    monkeypatch.setattr(config, "_mtime", 0.0)
    monkeypatch.setattr(config, "_reload_callbacks", [])
    monkeypatch.setattr(config, "_rejected_rewrite_version", None)
    config.get()

    backend = OAuthBackend()
    expected = backend.get_settings()
    assert expected[4] is False

    # Web conditional update rejects enabling an unknown profile and leaves disk unchanged.
    with pytest.raises(ManagementError) as caught:
        backend.update_settings_conditional(expected, antigravity_tls_fingerprint_enabled=True)
    assert caught.value.code is ManagementErrorCode.VALIDATION_FAILED
    assert config.get()["antigravityOAuth"]["tlsFingerprint"] == {
        "enabled": False,
        "profile": "operator-custom",
    }

    # Direct update_settings also rejects it.
    with pytest.raises(ManagementError) as caught2:
        backend.update_settings(antigravity_tls_fingerprint_enabled=True)
    assert caught2.value.code is ManagementErrorCode.VALIDATION_FAILED
    assert config.get()["antigravityOAuth"]["tlsFingerprint"]["enabled"] is False

    # TG toggle surfaces an alert instead of falsely reporting success.
    alerts = []
    edits = []
    monkeypatch.setattr(oauth_menu.ui, "answer_cb", lambda cb_id, text="", show_alert=False: alerts.append((text, show_alert)))
    monkeypatch.setattr(oauth_menu.ui, "edit", lambda *a, **kw: edits.append(a))
    oauth_menu.on_toggle_antigravity_tls_fingerprint(123, 456, "cb-1")
    assert len(alerts) == 1 and alerts[0][1] is True and "无法更新" in alerts[0][0]
    assert edits == []
    assert config.get()["antigravityOAuth"]["tlsFingerprint"]["enabled"] is False

    # Legacy chrome131 while disabled converges cleanly to 2.36.0 when re-enabled.
    config.update(lambda cfg: cfg["antigravityOAuth"]["tlsFingerprint"].update({"enabled": False, "profile": "chrome131"}))
    outcome = backend.update_settings_conditional(backend.get_settings(), antigravity_tls_fingerprint_enabled=True)
    assert outcome["status"] == "updated"
    assert config.get()["antigravityOAuth"]["tlsFingerprint"] == {
        "enabled": True,
        "profile": ag.DEFAULT_TLS_PROFILE,
    }


def test_newer_official_profile_rollback_uses_current_go_ls_and_keeps_disk_value(
    tmp_path, monkeypatch, capsys,
):
    import json
    from src import config
    from src.channel import antigravity_oauth_channel as ag_channel
    from src.management_control.oauth.backend import OAuthBackend
    from src.transports import fingerprint, go_tls

    monkeypatch.setattr(fingerprint, "_warned_newer_profiles", set())
    newer = "antigravity-ls-2.40.0"
    path = tmp_path / "rollback.json"
    path.write_text(
        json.dumps({
            "antigravityOAuth": {
                "enabled": True,
                "tlsFingerprint": {"enabled": True, "profile": newer},
            }
        }),
        encoding="utf-8",
    )
    monkeypatch.setattr(config, "CONFIG_PATH", str(path))
    monkeypatch.setattr(config, "_cache", None)
    monkeypatch.setattr(config, "_mtime", 0.0)
    monkeypatch.setattr(config, "_reload_callbacks", [])
    monkeypatch.setattr(config, "_rejected_rewrite_version", None)

    # Read and startup migration both preserve the newer official profile on disk.
    loaded = config.get()
    assert loaded["antigravityOAuth"]["tlsFingerprint"] == {"enabled": True, "profile": newer}
    migrated = config.bootstrap_and_migrate()
    assert migrated["antigravityOAuth"]["tlsFingerprint"] == {"enabled": True, "profile": newer}
    assert json.loads(path.read_text(encoding="utf-8"))["antigravityOAuth"]["tlsFingerprint"] == {
        "enabled": True,
        "profile": newer,
    }

    # Control plane, generation channel, and management backend all converge to Go LS.
    monkeypatch.setattr(ag_channel.oauth_manager, "account_state_key", lambda _acc: "state-key")
    ch = ag_channel.AntigravityOAuthChannel({"email": "u@example.invalid", "project_id": "p"})
    assert ch.tls_fingerprint == ag.DEFAULT_TLS_PROFILE

    calls = []
    monkeypatch.setattr(go_tls, "request_sync", lambda *a, **kw: calls.append("go") or "ok")
    monkeypatch.setattr(ag.network, "post_sync", lambda *a, **kw: calls.append("ordinary") or "ok")
    assert ag.request_sync("POST", "https://example.invalid/control") == "ok"
    assert calls == ["go"]

    out = capsys.readouterr().out
    assert newer in out and f"falling back to {ag.DEFAULT_TLS_PROFILE}" in out

    # Disabling a newer official profile emits no extra warning and re-enabling is accepted.
    assert ag.resolve_tls_fingerprint({"tlsFingerprint": {"enabled": False, "profile": "antigravity-ls-2.41.0"}}) == (
        False,
        ag.DEFAULT_TLS_PROFILE,
    )
    assert capsys.readouterr().out == ""

    backend = OAuthBackend()
    outcome = backend.update_settings_conditional(backend.get_settings(), antigravity_tls_fingerprint_enabled=False)
    assert outcome["status"] == "updated"
    outcome2 = backend.update_settings_conditional(backend.get_settings(), antigravity_tls_fingerprint_enabled=True)
    assert outcome2["status"] == "updated"
    assert config.get()["antigravityOAuth"]["tlsFingerprint"] == {"enabled": True, "profile": newer}
