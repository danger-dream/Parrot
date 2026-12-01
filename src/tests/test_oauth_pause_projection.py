"""OAuth display facts are the existing gates, not a second classifier from usage bars."""
from datetime import datetime, timedelta, timezone
import json
from urllib.parse import quote

import pytest

from src.cooldown import ACCOUNT_SCOPE
from src.oauth import pause_display as pause
from src.tests.test_management_oauth_api import ACCOUNT_ID, auth_client
from src.tests.test_model_center_source_overrides import center, domain_client  # noqa: F401 (fixtures)


NOW = datetime(2026, 11, 29, 8, tzinfo=timezone.utc)
MS = int(NOW.timestamp() * 1000)
LATER = NOW + timedelta(hours=3)
UNTIL = int(LATER.timestamp() * 1000)


def entry(model, *, until=UNTIL, rule=None, message=None):
    return {"model": model, "cooldown_until": until, "rule_id": rule,
            "last_error_message": json.dumps({"error": message}) if isinstance(message, dict) else message}


@pytest.mark.parametrize("provider,observation,reason,pool,window", [
    ("claude", {"source": "usage_windows", "windows": {"seven_day": {"reset": LATER.isoformat()}}},
     "quota_threshold", None, "seven_day"),
    ("claude", {"source": "claude_response_headers", "windows": {"five_hour": {"reset": LATER.isoformat()}}},
     "quota_exhausted", None, "five_hour"),
    ("xai", None, None, None, None),
    ("openai", {"source": "openai_codex_headers", "limit_error": {"reset_ms": UNTIL},
                "windows": {"five_hour": {"used_pct": 100}}}, "quota_exhausted", None, None),
    ("antigravity", {"source": "antigravity_account_quota", "reason": "INSUFFICIENT_G1_CREDITS_BALANCE"},
     "quota_exhausted", "antigravity_credits", None),
    ("workbuddy", None, None, None, None),
    ("zhipu", {"source": "zhipu_quota", "windows": ["five_hour"]}, "quota_threshold", None, "five_hour"),
])
def test_account_gate_uses_only_recorded_cause(provider, observation, reason, pool, window):
    fact = pause.account_restriction(provider, {"enabled": False, "disabled_reason": "quota",
                                                "disabled_until": LATER.isoformat(), "quota_observation": observation})
    assert (fact["scope"], fact["kind"], fact.get("reasonCode"), fact.get("poolId")) == ("account", "quota", reason, pool)
    assert fact["localRetryAt"] == LATER and "upstreamResetAt" not in fact
    assert [w["id"] for w in fact.get("windows", [])] == ([window] if window else [])
    assert bool(fact.get("windows") and fact["windows"][0].get("upstreamResetAt")) is (provider == "claude")


@pytest.mark.parametrize("provider,model,marker,kind,scope,official", [
    ("cursor", "gpt", {"code": "cursor_quota_pool", "pool": "other_models", "resets_at": LATER.isoformat()}, "quota", "pool", True),
    ("claude", "fable", {"code": "claude_fable_quota", "resets_at": LATER.isoformat()}, "quota", "pool", False),
    ("antigravity", "gemini", {"code": "antigravity_catalog_quota"}, "quota", "model", True),
    ("antigravity", "gemini", {"code": "antigravity_model_429", "classification": "quota_exhausted"}, "quota", "model", False),
    ("antigravity", "gemini", {"code": "antigravity_model_429", "classification": "rate_limit"}, "rate_limit", "model", False),
    ("openai", "gpt", {"type": "usage_not_included"}, "plan_excluded", "model", False),
    ("xai", "grok", "quota exhausted cursor_quota_pool resets in 7 days", "cooldown", "model", False),
    ("workbuddy", ACCOUNT_SCOPE, None, "provider_restriction", "account", False),
    ("zhipu", "glm", {"code": "1311"}, "plan_excluded", "model", False),
    ("qoder", "auto", {"code": "110", "type": "insufficient_quota"}, "quota", "model", False),
    ("qoder", "auto", {"code": "10605", "type": "overloaded_error"}, "cooldown", "model", False),
])
def test_exact_entry_not_an_account_disable_and_no_guessed_clock(provider, model, marker, kind, scope, official):
    assert pause.account_restriction(provider, {"enabled": True, "remaining": 0}) is None
    fact = pause.runtime_restriction(provider, entry(model, message=marker), now_ms=MS)
    assert (fact["kind"], fact["scope"]) == (kind, scope)
    assert fact["localRetryAt"] == LATER
    assert fact.get("upstreamResetAt") == (LATER if official else None)
    assert fact.get("modelId") == (None if scope == "account" else model)


@pytest.mark.parametrize("provider,code,wording", [
    ("workbuddy", "6004", "您的使用量已超出频率限制，将在 {reset} UTC+8 重置"),
    ("zhipu", "1308", "已达到 5 小时的使用上限。您的限额将在 {reset} 重置。"),
])
def test_provider_window_requires_trusted_provenance_not_clock_equality(provider, code, wording):
    reset = LATER.astimezone(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M:%S")
    message = json.dumps({"error": {"code": code, "message": wording.format(reset=reset)}}, ensure_ascii=False)
    # Identical timestamps alone cannot prove that the writer attached this upstream signal.
    legacy = pause.runtime_restriction(provider, entry("only-model", message=message), now_ms=MS)
    assert legacy["kind"] == "cooldown" and "upstreamResetAt" not in legacy
    trusted = "HTTP 429: " + message
    quota = pause.runtime_restriction(provider, entry("only-model", until=UNTIL + 60_000, message=trusted), now_ms=MS)
    assert (quota["kind"], quota["localRetryAt"], quota["upstreamResetAt"]) == ("quota", LATER + timedelta(minutes=1), LATER)
    ruled = pause.runtime_restriction(provider, entry("only-model", rule="custom-rule", message=trusted), now_ms=MS)
    assert ruled["kind"] == "rule_pause" and "upstreamResetAt" not in ruled


def test_unknown_past_and_protected_states_are_not_quota():
    assert pause.runtime_restriction("xai", entry("grok", until=MS), now_ms=MS) is None
    permanent = pause.runtime_restriction("cursor", entry("gpt", until=-1, message={"code": "cursor_quota_pool"}), now_ms=MS)
    assert permanent == {"scope": "model", "kind": "frozen", "action": "manual_clear", "modelId": "gpt"}
    rule = pause.runtime_restriction("workbuddy", entry(ACCOUNT_SCOPE, rule="deleted-rule"), now_ms=MS)
    assert (rule["kind"], rule["ruleId"], rule.get("upstreamResetAt")) == ("rule_pause", "deleted-rule", None)
    for reason, kind, action in (("user", "manual_disabled", "enable_account"), ("auth_error", "auth_error", "update_key")):
        fact = pause.account_restriction("zhipu", {"enabled": False, "disabled_reason": reason,
                                                  "disabled_until": LATER.isoformat()})
        assert (fact["kind"], fact["action"], fact.get("localRetryAt")) == (kind, action, None)
    past = pause.account_restriction("claude", {"enabled": False, "disabled_reason": "quota", "disabled_until": NOW.isoformat()})
    assert past["kind"] == "quota" and past["localRetryAt"] == NOW and "windows" not in past


def test_summary_groups_use_exact_active_pairs_without_making_up_pool_end():
    rows = [entry("gemini-a", message={"code": "antigravity_catalog_quota"}),
            entry("gemini-b", until=UNTIL + 60_000, message={"code": "antigravity_catalog_quota"})]
    (group,) = pause.summarize(pause.runtime_restriction("antigravity", e, now_ms=MS) for e in rows)
    assert group["modelCount"] == 2 and group["timingVaries"]
    assert "upstreamResetAt" not in group and "localRetryAt" not in group and "modelId" not in group


def test_management_lists_account_and_model_restrictions_without_overlay_or_guessing(tmp_path):
    client, headers, _, _, backend = auth_client(tmp_path)
    try:
        until = int((datetime.now(timezone.utc) + timedelta(days=1)).timestamp() * 1000)
        key = f"oauth:{ACCOUNT_ID}"
        backend.cooldowns.append({**entry(ACCOUNT_SCOPE, until=until, rule="fixture-rule"), "channel_key": key})
        saved = {**entry("gpt-alpha", until=until, message="quota supposedly exhausted"), "channel_key": key}
        backend.cooldowns.append(saved)
        # The other OpenAI row is frozen and disabled in configuration. Its own
        # runtime state still survives the exact account/model projection.
        url = "/api/management/v1/oauth/accounts/" + quote(ACCOUNT_ID, safe="")
        detail = client.get(url, headers=headers)
        assert detail.status_code == 200, detail.text
        d = detail.json()["data"]
        assert d["account"]["enabled"] is True
        assert [r["kind"] for r in d["account"]["restrictions"]] == ["rule_pause", "cooldown"]
        facts = {e["modelId"]: e["restriction"] for e in d["runtimeErrors"]}
        assert facts[None]["scope"] == "account" and facts[None]["ruleId"] == "fixture-rule"
        assert facts["gpt-beta"]["kind"] == "frozen"
        assert facts["gpt-alpha"]["upstreamResetAt"] is None
        models = client.get(url + "/models", headers=headers)
        assert models.status_code == 200, models.text
        selected = {r["modelId"]: r for r in models.json()["data"]["items"]}
        assert [(f["scope"], f["kind"]) for f in selected["gpt-alpha"]["restrictions"]] == [("account", "rule_pause"), ("model", "cooldown")]
        assert [f["kind"] for f in selected["gpt-beta"]["restrictions"]] == ["rule_pause", "frozen"]
        assert selected["gpt-beta"]["disabled"] is True
        assert saved["last_error_message"] == "quota supposedly exhausted"
    finally:
        client.__exit__(None, None, None)


def test_model_center_and_runtime_share_exact_oauth_fact_without_changing_api(center):
    from src import cooldown, oauth_manager
    from src.management_api.routers.status import router as status_router

    client, admin, _, accounts, _ = center
    client.app.include_router(status_router, prefix="/api/management/v1")
    account_id = oauth_manager.get_account_key(accounts[0])
    channel_id = "oauth:" + account_id
    until = int((datetime.now(timezone.utc) + timedelta(minutes=30)).timestamp() * 1000)
    cooldown.record_account_pause(channel_id, "test rule", cooldown_until=until, rule_id="fixture-rule")
    cooldown.record_error(channel_id, "hy3", "unclassified", cooldown_until=-1)
    cooldown.record_error("api:paid", "hy3", "unclassified API failure", cooldown_until=until)

    def get(path, **params):
        result = client.get("/api/management/v1" + path, headers=admin, params=params)
        assert result.status_code == 200, result.text
        return result.json()["data"]

    listed = get("/models", type="chat", text="hy3")[0]
    detailed = get("/models/" + quote(listed["resourceKey"], safe=""))
    for view in (listed, detailed):
        oauth = next(s for s in view["sources"] if s["id"] == account_id)
        paid = next(s for s in view["sources"] if s["id"] == "api:paid")
        assert [r["kind"] for r in oauth["restrictions"]] == ["rule_pause", "frozen"]
        assert paid["restrictions"] is None
    live = next(c for c in get("/runtime/status")["channels"] if c["id"] == channel_id)
    pairs = {(c["channelId"], c["model"]): c for c in get("/runtime/cooldowns")}
    for row in live["cooldowns"]:
        assert row["restriction"] == pairs[channel_id, row["model"]]["restriction"]
    assert pairs["api:paid", "hy3"]["restriction"] is None


@pytest.mark.parametrize("provider,kind", [("antigravity", "image"), ("xai", "image"), ("xai", "video"), ("openai", "image")])
def test_media_projects_exact_runtime_gates_without_blocking_other_models(monkeypatch, provider, kind):
    from src import cooldown, media_config, oauth_manager
    from src.management_control.auxiliary.media import oauth_media_restrictions

    account = {"provider": provider, "email": "display@example.invalid", "enabled": True}
    key = "oauth:" + oauth_manager.get_account_key(account)
    until = int((datetime.now(timezone.utc) + timedelta(hours=1)).timestamp() * 1000)
    rows = [{**entry("media-a", until=until), "channel_key": key},
            {**entry("unrelated-chat", until=until), "channel_key": key}]
    monkeypatch.setattr(cooldown, "active_entries", lambda: rows)
    monkeypatch.setattr(media_config, "account_models", lambda *args: ["media-a", "media-b"])
    state = {"purpose_enabled": True}
    facts = oauth_media_restrictions(account, kind, {}, state=state)
    assert [(f["modelId"], f["kind"]) for f in facts] == [("media-a", "cooldown")]
    assert not oauth_media_restrictions(account, kind, {}, state=state, model="media-b")
    rows.append({**entry(ACCOUNT_SCOPE, until=until, rule="fixture-rule"), "channel_key": key})
    exact = oauth_media_restrictions(account, kind, {}, state=state, model="media-b")
    assert [(f["scope"], f["kind"]) for f in exact] == [("account", "rule_pause")]


@pytest.mark.parametrize("provider,kind", [("antigravity", "image"), ("xai", "image"), ("xai", "video"), ("openai", "image")])
def test_media_api_partial_all_expired_and_account_pause_agree(center, provider, kind):
    from src import config, cooldown, oauth_manager
    from src.management_api.routers.media_settings import router

    client, headers, _, _, _ = center
    client.app.include_router(router, prefix="/api/management/v1")
    account = {"provider": provider, "email": "media@example.invalid", "enabled": True,
               "access_token": "fixture", "workspace_id": "fixture", "project_id": "fixture"}
    config.update(lambda cfg: cfg.update(oauthAccounts=[account], modelCenter={},
        antigravityOAuth={**dict(cfg.get("antigravityOAuth") or {}), "enabled": True},
        image_models={provider: ["media-a", "media-b"]}, video_models={provider: ["media-a", "media-b"]}))
    key = "oauth:" + oauth_manager.get_account_key(account)
    until = int((datetime.now(timezone.utc) + timedelta(hours=1)).timestamp() * 1000)

    def sources():
        response = client.get(f"/api/management/v1/media/{kind}/sources", headers=headers)
        assert response.status_code == 200, response.text
        return next(s for s in response.json()["data"]["sources"] if s["sourceId"] == key)

    def models():
        response = client.get("/api/management/v1/models", params={"type": kind}, headers=headers)
        assert response.status_code == 200, response.text
        return {m["modelId"]: m["sources"][0]["restrictions"] for m in response.json()["data"] if m["sources"]}

    cooldown.record_error(key, "unrelated-chat", "fixture", cooldown_until=until)
    assert sources()["restrictions"] == []
    cooldown.record_error(key, "media-a", "fixture", cooldown_until=until)
    partial = sources()
    assert partial["effectiveAvailable"] is True
    assert [f["modelId"] for f in partial["restrictions"]] == ["media-a"]
    by_model = models()
    assert by_model["media-a"][0]["kind"] == "cooldown" and by_model["media-b"] == []
    cooldown.record_error(key, "media-b", "fixture", cooldown_until=until)
    assert sources()["effectiveAvailable"] is False
    cooldown.clear(key, model="media-b", notify_recovered=False)
    cooldown.record_error(key, "media-a", "expired", cooldown_until=1)
    assert sources()["effectiveAvailable"] is True and sources()["restrictions"] == []
    cooldown.record_account_pause(key, "fixture", cooldown_until=until, rule_id="fixture-rule")
    assert sources()["effectiveAvailable"] is False
    assert sources()["restrictions"][0]["scope"] == "account"
    assert all(f[0]["scope"] == "account" for f in models().values())


def test_media_keeps_independent_authorization_and_scopes_its_own_retry():
    manual = {"enabled": False, "disabled_reason": "user"}
    assert not pause.media_restrictions("openai", manual, "image", state={"purpose_enabled": True})
    assert pause.media_restrictions("openai", manual, "image", state={"purpose_enabled": False})[0]["kind"] == "manual_disabled"
    at = datetime.now(timezone.utc) + timedelta(hours=2)
    (fact,) = pause.media_restrictions("openai", manual, "image", state={"purpose_enabled": True}, image_until=at.timestamp())
    assert fact == {"scope": "media", "purpose": "image", "kind": "cooldown", "action": "retry", "localRetryAt": at}
    assert not pause.media_restrictions("xai", {"enabled": True}, "video", state={"purpose_enabled": True}, image_until=at.timestamp())
