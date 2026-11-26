"""UUID attribution uses real credential/persistence paths; only HTTP is fake.

Run through isolated_pytest.py. No service configuration or live account is used.
"""
from __future__ import annotations

import asyncio
import copy
import json
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from src import config, oauth_manager as om, state_db
from src.channel.oauth_channel import OAuthChannel
from src.management_control.oauth.backend import OAuthBackend
from src.management_control.oauth.flows import OAuthFlowService
from src.management_control.oauth.models import CompleteOAuthLoginCommand, OAuthProvider
from src.oauth import claude_reset as cr

MODEL = "claude-opus-5-5"


def entry(email="uuid@example.test", *, token="fake-at-old", account_uuid=None, org_uuid=None,
          expired="2999-01-01T00:00:00Z"):
    value = {
        "provider": "claude", "email": email, "access_token": token,
        "refresh_token": "fake-rt-" + token, "expired": expired, "models": [MODEL],
    }
    if account_uuid is not None:
        value["claude_account_uuid"] = account_uuid
    if org_uuid is not None:
        value["claude_organization_uuid"] = org_uuid
    return value


def saved(key="claude:uuid@example.test"):
    """Read the durable artifact, not only the in-memory account object."""
    return next(a for a in json.loads(Path(config.CONFIG_PATH).read_text())["oauthAccounts"]
                if om.get_account_key(a) == key)


def channel(key="claude:uuid@example.test"):
    account = om.get_account(key)
    ch = OAuthChannel(account)
    # Production registry pins the exact account generation on every Channel.
    ch.state_key = om.account_state_key(account)
    return ch


async def wire(ch):
    request = await ch.build_upstream_request(
        {"model": MODEL, "messages": [{"role": "user", "content": "hello"}]}, MODEL,
    )
    payload = json.loads(request.body)
    return request.headers["Authorization"], json.loads(payload["metadata"]["user_id"])["account_uuid"]


@pytest.fixture
def env(monkeypatch):
    state_db.init()
    config.update(lambda cfg: cfg.update(oauthAccounts=[], channels=[], oauth={"mockMode": True}))
    cr.queries._accounts.clear()
    monkeypatch.setattr(cr.queries, "MIN_INTERVAL", 0)
    monkeypatch.delenv("PARROT_NO_REFRESH", raising=False)
    monkeypatch.setattr(om, "mock_mode_enabled", lambda: False)
    monkeypatch.setattr(om.notifier, "notify_event", lambda *a, **kw: None)
    e = SimpleNamespace(
        key="claude:uuid@example.test", gets=[], posts=[], writes=[], on_profile=None,
        on_usage=None, profile_error=None,
        profile={"account": {"uuid": "acct-current", "email": "uuid@example.test"},
                 "organization": {"uuid": "org-current", "organization_type": "claude_max"}},
    )
    actual_write = config._write_atomic

    def record_write(value):
        e.writes.append(copy.deepcopy(value.get("oauthAccounts", [])))
        return actual_write(value)

    def get(url, **kw):
        e.gets.append((url, copy.deepcopy(kw)))
        if url == om.OAUTH_PROFILE_URL:
            data = copy.deepcopy(e.profile)
            effect, e.on_profile = e.on_profile, None
            if effect:
                effect()
            if e.profile_error:
                raise e.profile_error
        else:
            assert url.startswith(om.OAUTH_USAGE_URL + "?")
            data = {"cedar_ember": {"eligible": True, "grants": []}}
            effect, e.on_usage = e.on_usage, None
            if effect:
                effect()
        return httpx.Response(200, json=data, request=httpx.Request("GET", url))

    def post(url, **kw):
        e.posts.append((url, copy.deepcopy(kw)))
        assert url == om.OAUTH_TOKEN_URL
        return httpx.Response(200, json={
            "access_token": "fake-at-new", "refresh_token": "fake-rt-new", "expires_in": 3600,
            "scope": "user:profile user:inference",
        }, request=httpx.Request("POST", url))

    monkeypatch.setattr(config, "_write_atomic", record_write)
    monkeypatch.setattr(om.network, "get_sync", get)
    monkeypatch.setattr(om.network, "post_sync", post)
    return e


def login():
    service = OAuthFlowService(OAuthBackend())
    value = service._complete_provider(
        OAuthProvider.CLAUDE, {"state": "state-mock", "verifier": "verifier-mock"},
        CompleteOAuthLoginCommand(code="code-mock#state-mock"),
    )
    value["models"] = [MODEL]
    return value


def test_login_profile_real_save_and_request_uuid(env):
    om.add_account(login())
    assert saved()["claude_account_uuid"] == "acct-current"
    assert saved()["claude_organization_uuid"] == "org-current"
    config.reload()
    assert asyncio.run(wire(channel())) == ("Bearer fake-at-new", "acct-current")
    assert len(env.posts) == 1
    assert [url for url, _ in env.gets] == [om.OAUTH_PROFILE_URL]


@pytest.mark.asyncio
@pytest.mark.parametrize("old_uuid", [None, "acct-stale"])
async def test_refresh_updates_uuid_on_already_selected_channel(env, old_uuid):
    om.add_account(entry(account_uuid=old_uuid, expired="2000-01-01T00:00:00Z"))
    selected = channel()
    assert await wire(selected) == ("Bearer fake-at-new", "acct-current")
    assert saved()["claude_account_uuid"] == "acct-current"
    assert saved()["claude_organization_uuid"] == "org-current"
    assert len(env.posts) == 1
    assert [url for url, _ in env.gets] == [om.OAUTH_PROFILE_URL]


def test_relogin_real_save_updates_old_nonempty_channel(env):
    om.add_account(entry(account_uuid="acct-before-login"))
    selected = channel()
    result = om.replace_exact_identity(env.key, login(), authenticated_login=True)
    assert result["status"] == "replaced"
    assert saved()["generationId"] == om.get_account(env.key)["generationId"]
    assert om.account_state_key(om.get_account(env.key)) == selected.state_key
    assert saved()["claude_account_uuid"] == "acct-current"
    assert asyncio.run(wire(selected)) == ("Bearer fake-at-new", "acct-current")


@pytest.mark.asyncio
async def test_normal_account_rotation_pairs_each_token_with_its_uuid(env):
    for name in ("a", "b"):
        om.add_account(entry(email=f"{name}@example.test", token=f"fake-at-{name}", account_uuid=f"acct-{name}"))
    a, b = (channel(f"claude:{name}@example.test") for name in ("a", "b"))
    assert [await wire(ch) for ch in (a, b, a)] == [
        ("Bearer fake-at-a", "acct-a"), ("Bearer fake-at-b", "acct-b"), ("Bearer fake-at-a", "acct-a"),
    ]
    assert not env.gets and not env.posts


@pytest.mark.asyncio
async def test_legacy_valid_token_without_uuid_does_not_fail_or_force_refresh(env):
    om.add_account(entry())
    assert await wire(channel()) == ("Bearer fake-at-old", "")
    assert not env.gets and not env.posts


@pytest.mark.asyncio
async def test_channel_recovers_credential_commit_after_ensure_returns(env, monkeypatch):
    om.add_account(entry(account_uuid="acct-before"))
    selected = channel()
    real_ensure = om.ensure_channel_token
    seen = []

    async def ensure(ch):
        token = await real_ensure(ch)
        seen.append(token)
        if len(seen) == 1:
            assert om.replace_exact_identity(env.key, entry(
                token="fake-at-concurrent", account_uuid="acct-concurrent",
            ))["status"] == "replaced"
        return token

    monkeypatch.setattr(om, "ensure_channel_token", ensure)
    assert await wire(selected) == ("Bearer fake-at-concurrent", "acct-concurrent")
    assert seen == ["fake-at-old", "fake-at-concurrent"]
    assert not env.gets and not env.posts


@pytest.mark.asyncio
@pytest.mark.parametrize("retire_after_ensure", [False, True])
async def test_retired_channel_cannot_read_recreated_identity(env, monkeypatch, retire_after_ensure):
    om.add_account(entry(account_uuid="acct-before"))
    selected = channel()

    def recreate():
        om.delete_account(env.key)
        om.add_account(entry(token="fake-at-replacement", account_uuid="acct-replacement"))

    if retire_after_ensure:
        real_ensure = om.ensure_channel_token

        async def ensure(ch):
            token = await real_ensure(ch)
            recreate()
            return token

        monkeypatch.setattr(om, "ensure_channel_token", ensure)
    else:
        recreate()
    with pytest.raises(ValueError, match="generation was deleted"):
        await wire(selected)
    assert saved()["access_token"] == "fake-at-replacement"
    assert saved()["claude_account_uuid"] == "acct-replacement"
    assert not env.gets and not env.posts


@pytest.mark.asyncio
async def test_reset_profile_backfills_both_uuids_and_persists_without_auth_recovery(env):
    om.add_account(entry())
    config.update(lambda cfg: cfg["oauthAccounts"][0].update(
        enabled=False, disabled_reason="auth_error", disabled_until="2999-01-01T00:00:00Z",
    ))
    selected = channel()
    result = await cr.status(env.key)
    durable = saved()
    assert durable["claude_account_uuid"] == "acct-current"
    assert durable["claude_organization_uuid"] == result["organization_uuid"] == "org-current"
    assert durable["enabled"] is False and durable["disabled_reason"] == "auth_error"
    assert durable["disabled_until"] == "2999-01-01T00:00:00Z"
    config.reload()
    assert await wire(selected) == ("Bearer fake-at-old", "acct-current")
    assert len([url for url, _ in env.gets if url == om.OAUTH_PROFILE_URL]) == 1
    assert not env.posts


@pytest.mark.asyncio
async def test_reset_with_existing_organization_keeps_original_request_count(env):
    om.add_account(entry(org_uuid="org-known"))
    result = await cr.status(env.key)
    assert result["organization_uuid"] == "org-known"
    assert [url for url, _ in env.gets] == [om.OAUTH_USAGE_URL + "?cedar_ember=1&skip_spend=1"]
    assert not env.posts


@pytest.mark.asyncio
async def test_partial_profile_preserves_existing_nonempty_account_uuid(env):
    om.add_account(entry(account_uuid="acct-known"))
    env.profile["account"] = {}
    result = await cr.status(env.key)
    assert saved()["claude_account_uuid"] == "acct-known"
    assert saved()["claude_organization_uuid"] == result["organization_uuid"] == "org-current"


@pytest.mark.asyncio
async def test_profile_without_organization_still_saves_real_account_uuid(env):
    om.add_account(entry())
    env.profile["organization"] = {}
    result = await cr.status(env.key)
    assert saved()["claude_account_uuid"] == "acct-current"
    assert not saved().get("claude_organization_uuid")
    assert result["organization_uuid"] == ""
    assert await wire(channel()) == ("Bearer fake-at-old", "acct-current")


@pytest.mark.asyncio
@pytest.mark.parametrize("race_at", ["profile", "usage"])
async def test_reset_discards_old_credential_observations_and_recovers(env, race_at):
    om.add_account(entry())
    env.profile["account"]["uuid"] = "acct-must-not-save"
    env.profile["organization"]["uuid"] = "org-must-not-save"

    def rotate():
        assert om.replace_exact_identity(env.key, entry(token="fake-at-concurrent"))["status"] == "replaced"
        env.profile = {"account": {"uuid": "acct-concurrent"}, "organization": {"uuid": "org-concurrent"}}

    setattr(env, "on_" + race_at, rotate)
    result = await cr.status(env.key)
    assert result["organization_uuid"] == saved()["claude_organization_uuid"] == "org-concurrent"
    assert saved()["claude_account_uuid"] == "acct-concurrent"
    assert saved()["access_token"] == "fake-at-concurrent"
    assert all(a.get("claude_account_uuid") != "acct-must-not-save"
               and a.get("claude_organization_uuid") != "org-must-not-save"
               for snapshot in env.writes for a in snapshot)
    usage_tokens = [kw["headers"]["Authorization"] for url, kw in env.gets if url != om.OAUTH_PROFILE_URL]
    assert usage_tokens == ["Bearer fake-at-old", "Bearer fake-at-concurrent"]
    profile_tokens = [kw["headers"]["Authorization"] for url, kw in env.gets if url == om.OAUTH_PROFILE_URL]
    assert profile_tokens == (["Bearer fake-at-old"] if race_at == "profile" else []) + ["Bearer fake-at-concurrent"]
    assert not env.posts


@pytest.mark.asyncio
async def test_reset_profile_cannot_write_into_deleted_and_readded_generation(env):
    om.add_account(entry())
    expected = om.account_state_key(om.get_account(env.key))

    def recreate():
        om.delete_account(env.key)
        om.add_account(entry(token="fake-at-replacement", account_uuid="acct-replacement", org_uuid="org-replacement"))

    env.on_profile = recreate
    with pytest.raises(ValueError, match="stale_generation"):
        await cr.status(env.key)
    assert om.account_state_key(om.get_account(env.key)) != expected
    assert saved()["access_token"] == "fake-at-replacement"
    assert saved()["claude_account_uuid"] == "acct-replacement"
    assert saved()["claude_organization_uuid"] == "org-replacement"
    assert all(a.get("claude_account_uuid") != "acct-current" and a.get("claude_organization_uuid") != "org-current"
               for snapshot in env.writes for a in snapshot)
    assert state_db.quota_load(env.key) is None
    assert not env.posts
