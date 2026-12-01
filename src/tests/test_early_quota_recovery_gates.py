"""Additional quota recovery gate and backoff tests split from test_early_quota_recovery."""
from __future__ import annotations

import json
import time
from types import SimpleNamespace

import httpx
import pytest

from src import config, cooldown, oauth_manager as om, state_db
from src.antigravity.quota import apply_request_429
from src.tests.test_antigravity_oauth import _import_modules as ag_modules
from src.tests.test_antigravity_oauth import _setup as ag_setup, _add_ag_account
from src.tests.test_antigravity_quota_scope import _reset
from src.tests.test_claude_reset import env as claude_env
from src.tests.test_early_quota_recovery import (
    GOOGLE,
    Clock,
    _usage_calls,
    runtime,
)


def _iso_epoch(ts):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))


def _settings(enabled, interval=60):
    config.update(lambda cfg: cfg.update(quotaMonitor={"enabled": enabled, "intervalSeconds": interval,
                                                       "disableThresholdPercent": 95}))


def _ag_fixture():
    m = ag_modules()
    ag_setup(m)
    key = _add_ag_account(om, email="scheduler-regression@example.test", models=[GOOGLE])
    state_db.quota_delete(key)
    return m["ag"], key


def _freeze_google(key):
    expected = om.account_state_key(om.get_account(key))
    apply_request_429(expected, GOOGLE, {"error": {"status": "VALIDATION_REQUIRED"}},
                      account_key=key, expected_state_key=expected, http_status=403)


def _ag_usage_wire(monkeypatch, ag, clock, *, amount=None, group_reset=None):
    calls = []

    def load(*a, **k):
        calls.append(clock.at)
        value = amount(len(calls)) if callable(amount) else amount
        return {} if value is None else {"paidTier": {"availableCredits": [{
            "creditType": ag.CREDIT_TYPE, "creditAmount": value, "minimumCreditAmountForUsage": 1,
        }]}}

    def groups(*a, **k):
        reset = group_reset(len(calls)) if group_reset else None
        return [] if not reset else [{"buckets": [{"window": "5h", "remaining_fraction": 0.8,
                                                   "reset_time": _iso_epoch(reset)}]}]

    monkeypatch.setattr(ag, "load_code_assist_sync", load)
    monkeypatch.setattr(ag, "fetch_quota_summary_sync", groups)
    return calls


@pytest.mark.asyncio
@pytest.mark.parametrize("monitoring", [True, False], ids=["expired-window", "idle-credits"])
async def test_google_frozen_monitor_never_polls(monkeypatch, monitoring):
    ag, key = _ag_fixture()
    clock = Clock(monkeypatch, wall=True)
    _settings(monitoring)
    clock.until = 100 if monitoring else 1900
    if monitoring:
        state_db.quota_save(key, {"fetched_at": (clock.epoch - 50) * 1000, "five_hour_util": 20,
                                 "five_hour_reset": _iso_epoch(clock.epoch - 30)})
    else:
        om.set_disabled_by_quota(key, None, observation={"source": "antigravity_account_quota",
                                                          "reason": "INSUFFICIENT_G1_CREDITS_BALANCE"})
    _freeze_google(key)
    calls = _ag_usage_wire(monkeypatch, ag, clock, amount=100)
    await clock.run()
    assert calls == []
    assert cooldown.get_exact_state(f"oauth:{key}", cooldown.ACCOUNT_SCOPE)["cooldown_until"] == -1
    if not monitoring:
        assert om.get_account(key)["disabled_reason"] == "quota"


@pytest.mark.asyncio
async def test_google_quota_floor_applies_between_regular_and_due_polls(monkeypatch):
    ag, key = _ag_fixture()
    clock = Clock(monkeypatch, wall=True)
    _settings(True, interval=60)
    om.set_disabled_by_quota(key, None, observation={"source": "antigravity_account_quota",
                                                      "reason": "INSUFFICIENT_G1_CREDITS_BALANCE"})
    clock.until = 360
    calls = _ag_usage_wire(monkeypatch, ag, clock, amount=lambda n: 0 if n == 1 else 10,
                          group_reset=lambda n: clock.epoch + (60 if n == 1 else 18000))
    await clock.run()
    assert calls == [45, 345]
    assert om.get_account(key)["enabled"]


@pytest.mark.asyncio
async def test_google_access_monitor_and_refresh_use_same_failed_poll_gate(monkeypatch):
    ag, key = _ag_fixture()
    clock = Clock(monkeypatch, wall=True)
    _settings(False)
    calls = []

    def load(*a, **k):
        calls.append(clock.at)
        if len(calls) == 1:
            raise httpx.ReadTimeout("mocked failure")
        return {"paidTier": {"availableCredits": [
            {"creditType": ag.CREDIT_TYPE, "creditAmount": "10", "minimumCreditAmountForUsage": "1"},
        ]}}

    async def refresh(*a, **k):
        return "fixture-at"

    monkeypatch.setattr(ag, "load_code_assist_sync", load)
    monkeypatch.setattr(ag, "fetch_quota_summary_sync", lambda *a, **k: [])
    # Healthy Antigravity accounts skip opportunistic access/proactive quota reads.
    assert not await om.ensure_quota_fresh(key)
    monkeypatch.setattr(om, "force_refresh", refresh)
    monkeypatch.setattr(om, "_has_pending_refresh", lambda *a: True)
    email = om.get_account(key)["email"]
    assert (await om.proactive_refresh_once())[email] == "refreshed"
    assert calls == []
    # Paused Antigravity accounts still share the 300s failure gate across scheduled checks.
    _settings(True, interval=60)
    om.set_disabled_by_quota(key, None, observation={"source": "antigravity_account_quota",
                                                      "reason": "INSUFFICIENT_G1_CREDITS_BALANCE"})
    assert (await om.quota_monitor_once(scheduled=True))[email].startswith("fetch_failed:")
    clock.at = 299
    assert (await om.quota_monitor_once(scheduled=True))[email] == "throttled"
    clock.at = 300
    assert (await om.quota_monitor_once(scheduled=True))[email] == "resumed"
    assert calls == [0, 300]


@pytest.mark.asyncio
async def test_google_new_idle_pause_does_not_reuse_healthy_poll_as_anchor(monkeypatch):
    ag, key = _ag_fixture()
    clock = Clock(monkeypatch, wall=True)
    calls = _ag_usage_wire(monkeypatch, ag, clock, amount=10)
    email = om.get_account(key)["email"]
    assert (await om.quota_monitor_once(scheduled=True))[email] == "skipped:antigravity_healthy"
    assert calls == []
    clock.at = 1800
    _settings(False)
    om.set_disabled_by_quota(key, None, observation={"source": "antigravity_account_quota",
                                                      "reason": "INSUFFICIENT_G1_CREDITS_BALANCE"})
    assert (await om.refresh_due_quota_windows_once())[email] == "throttled"
    clock.at = 3599
    assert (await om.refresh_due_quota_windows_once())[email] == "throttled"
    clock.at = 3600
    assert (await om.refresh_due_quota_windows_once())[email] == "resumed"
    assert calls == [3600]


@pytest.mark.asyncio
@pytest.mark.parametrize("amount", [0, 10], ids=["model-only-recovers", "both-recover"])
async def test_google_idle_credits_and_model_pauses_get_independent_evidence(monkeypatch, amount):
    ag, key = _ag_fixture()
    clock = Clock(monkeypatch, wall=True)
    _settings(False)
    base_url = ag.effective_request_base_url(om.get_account(key))
    state_key = om.account_state_key(om.get_account(key))
    from src.antigravity import quota as ag_quota
    marker = json.dumps({"error": {"code": ag_quota.CATALOG_PAUSE, "baseUrl": base_url}})
    now_ms = state_db.now_ms()
    until = now_ms + 4 * 3600 * 1000
    cooldown.record_quota_pause(state_key, GOOGLE, marker, cooldown_until=until)
    cooldown.record_quota_pause(state_key, "rule-model", marker, cooldown_until=until, rule_id="fixture-rule")
    cooldown.record_error(state_key, "unrelated", "read_timeout", cooldown_until=until)
    cooldown.record_error(state_key, "manual", "operator freeze", cooldown_until=-1)
    om.set_disabled_by_quota(key, None, observation={"source": "antigravity_account_quota",
                                                      "reason": "INSUFFICIENT_G1_CREDITS_BALANCE"})
    usage_calls = _ag_usage_wire(monkeypatch, ag, clock, amount=amount)
    catalog_calls = []

    async def catalog(ak, *, expected_state_key):
        catalog_calls.append(clock.at)
        account = om.get_account(ak)
        observed = cooldown.get_exact_state(state_key, GOOGLE)["last_error_at"] + 1
        # Pin a distinct, fresh catalog observation across fast test execution.
        monkeypatch.setattr(ag_quota, "time", SimpleNamespace(time=lambda: (observed + 10) / 1000))
        ag_quota.apply_fresh_catalog(account, {"antigravityGenerationBaseUrl": base_url, "models": [{"id": GOOGLE,
            "antigravitySources": [{"baseUrl": base_url, "observedAt": observed,
                                     "quotaInfo": {"remainingFraction": .8, "resetTime": _reset()}}]}]},
            expected_state_key=expected_state_key)
        return {"action": "updated"}

    monkeypatch.setattr(om, "refresh_account_models", catalog)
    email = om.get_account(key)["email"]
    assert (await om.refresh_due_quota_windows_once())[email] == "throttled"
    clock.at = 1800
    out = await om.refresh_due_quota_windows_once()
    assert out[email] == ("resumed" if amount else "still_over_quota")
    assert usage_calls == catalog_calls == [1800]
    assert om.get_account(key)["enabled"] is bool(amount)
    assert not cooldown.is_blocked(state_key, GOOGLE)
    for model in ("manual", "unrelated", "rule-model"):
        assert cooldown.is_blocked(state_key, model)


@pytest.mark.asyncio
async def test_fallback_next_reset_survives_local_scans(claude_env, monkeypatch):
    e = claude_env
    clock = Clock(monkeypatch, wall=True)
    _settings(False)
    om.set_disabled_by_quota(e.key, None)
    state_db.quota_save(e.key, {"fetched_at": (clock.epoch - 60) * 1000,
                              "five_hour_util": 100.0, "five_hour_reset": _iso_epoch(clock.epoch - 30)})
    next_reset = 4 * 3600
    calls = _usage_calls(e, monkeypatch, clock, usage=lambda: {"five_hour": {
        "utilization": 0 if clock.at >= next_reset else 100,
        "resets_at": _iso_epoch(clock.epoch + next_reset),
    }})
    email = e.entry["email"]
    assert (await om.refresh_due_quota_windows_once())[email] == "still_over_quota"
    for clock.at in (15, 1800, next_reset + 4):
        assert (await om.refresh_due_quota_windows_once())[email] == "throttled"
    clock.at = next_reset + 5
    assert (await om.refresh_due_quota_windows_once())[email] == "resumed"
    assert calls == [0, next_reset + 5]


@pytest.mark.asyncio
async def test_due_backoff_measured_from_actual_later_account_failure(claude_env, monkeypatch):
    e = claude_env
    clock = Clock(monkeypatch, wall=True)
    _settings(False)
    clock.until = 235
    other = {**e.entry, "email": "second@example.test", "access_token": "second-at"}
    om.add_account(other)
    key2 = om.get_account_key(other)
    for key in (e.key, key2):
        om.set_disabled_by_quota(key, _iso_epoch(clock.epoch - 30))
    calls = {e.key: [], key2: []}

    async def snapshot(key, **kw):
        calls[key].append(clock.at)
        if len(calls[key]) == 1:
            clock.at += 55 if key == e.key else 30
        raise httpx.ReadTimeout("mocked timeout")

    monkeypatch.setattr(om, "fetch_usage_snapshot", snapshot)
    await clock.run()
    assert calls[e.key] == [60, 175]
    assert calls[key2] == [115, 205]  # failure completes at 145, so the next eligible scan is 205


@pytest.mark.asyncio
async def test_workbuddy_monitor_delegates_reset_and_honors_new_cycle(monkeypatch):
    from src.oauth.workbuddy import auth, common
    clock = Clock(monkeypatch, wall=True)
    _settings(True, interval=10)
    clock.until = 125
    entry = auth.normalize_credential({"realm": "cn", "uid": "quota-review", "enterprise_id": "team",
                                      "access_token": "fixture-at", "refresh_token": "fixture-rt"})
    om.add_account(entry)
    key = om.get_account_key(entry)
    om.set_disabled_by_quota(key, _iso_epoch(clock.epoch - 40))
    next_end = _iso_epoch(clock.epoch + 86400)
    calls = []

    async def token(*a, **k):
        return "fixture-at"

    def request(account, path, **kwargs):
        if path.endswith("/get-enterprise-user-usage"):
            calls.append(clock.at)
            return {"credit": 10, "limitNum": 10, "cycleResetTime": next_end}
        if path.endswith("/get-user-resource"):
            return {"Response": {"Data": {"TotalCount": 0, "Accounts": None}}}
        if "checkin" in path or path.endswith("/get-payment-type"):
            return {}
        pytest.fail(f"unexpected WorkBuddy RPC: {path}")

    rounds = []
    run_regular = om.quota_monitor_once

    async def observed_regular(**kwargs):
        outcome = await run_regular(**kwargs)
        rounds.append(list(outcome.values()))
        return outcome

    monkeypatch.setattr(om, "ensure_valid_token", token)
    monkeypatch.setattr(common, "request", request)
    monkeypatch.setattr(om, "quota_monitor_once", observed_regular)
    await clock.run()
    assert rounds[0] == ["reset_timer"]
    assert calls == [45]
    assert om.get_account(key)["disabled_until"] == next_end
    assert om.get_account(key)["disabled_reason"] == "quota"
