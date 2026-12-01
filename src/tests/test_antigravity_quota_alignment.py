"""Antigravity single-endpoint alignment and healthy-account background silence."""
from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from src import config, cooldown, oauth_manager as om, state_db
from src.oauth import antigravity as ag, quota_reset_timer
from src.tests.test_antigravity_oauth import _add_ag_account, _import_modules, _setup


@pytest.fixture(autouse=True)
def clean_state():
    state_db.init()
    cooldown.clear_all()
    om._DUE_QUOTA_REFRESH_AT.clear()
    quota_reset_timer._timers.clear()
    yield
    cooldown.clear_all()
    om._DUE_QUOTA_REFRESH_AT.clear()
    quota_reset_timer._timers.clear()


@pytest.mark.parametrize("explicit_base", [None, "https://cloudcode-pa.googleapis.com", "https://custom-ag.example"])
@pytest.mark.asyncio
async def test_all_antigravity_control_plane_reads_share_single_account_host(monkeypatch, explicit_base):
    m = _import_modules()
    _setup(m)
    config.update(lambda cfg: cfg["oauth"].update(mockMode=False))
    extra = {"request_base_url": explicit_base} if explicit_base else {}
    ak = _add_ag_account(om, email="host-align@example.test", **extra)
    expected_base = (explicit_base or ag.daily_api_base_url()).rstrip("/")
    seen: list[str] = []

    def fake_request(method, url, **kwargs):
        seen.append(url)
        if url.endswith(":loadCodeAssist"):
            payload = {
                "cloudaicompanionProject": "proj-state",
                "paidTier": {"id": "g1-pro-tier", "availableCredits": [
                    {"creditType": ag.CREDIT_TYPE, "creditAmount": "50", "minimumCreditAmountForUsage": "1"},
                ]},
            }
        elif url.endswith(":retrieveUserQuotaSummary"):
            payload = {"groups": [{"displayName": "Gemini", "buckets": [
                {"bucketId": "g-5h", "window": "5h", "remainingFraction": 0.9},
            ]}]}
        elif url.endswith(":fetchAvailableModels"):
            payload = {"models": {"gemini-4-carbon-medium": {"model": "MODEL_PLACEHOLDER_M437"}}}
        else:
            pytest.fail(f"unexpected URL: {url}")
        return httpx.Response(200, json=payload, request=httpx.Request(method, url))

    monkeypatch.setattr(ag, "request_sync", fake_request)
    monkeypatch.setattr(om, "mock_mode_enabled", lambda: False)

    # Manual quota refresh + manual model refresh must both hit only expected_base.
    usage = await om.fetch_usage_snapshot(ak)
    assert usage["antigravity"]["available"] is True
    model_result = await om.refresh_account_models(ak)
    assert model_result["action"] == "updated"

    assert seen == [
        f"{expected_base}/v1internal:loadCodeAssist",
        f"{expected_base}/v1internal:retrieveUserQuotaSummary",
        f"{expected_base}/v1internal:fetchAvailableModels",
    ]


def test_login_project_lookup_uses_daily_endpoint_by_default(monkeypatch):
    m = _import_modules()
    _setup(m)
    config.update(lambda cfg: cfg["oauth"].update(mockMode=False))
    seen: list[str] = []

    def fake_request(method, url, **kwargs):
        seen.append(url)
        return httpx.Response(200, json={"cloudaicompanionProject": "proj-login"}, request=httpx.Request(method, url))

    monkeypatch.setattr(ag, "request_sync", fake_request)
    assert ag.fetch_project_id_sync("synthetic-token") == "proj-login"
    assert seen == [f"{ag.daily_api_base_url()}/v1internal:loadCodeAssist"]


@pytest.mark.asyncio
async def test_healthy_antigravity_skips_all_automatic_quota_polls(monkeypatch):
    m = _import_modules()
    _setup(m)
    config.update(lambda cfg: cfg.update(
        oauth={"mockMode": False},
        quotaMonitor={"enabled": True, "intervalSeconds": 60, "disableThresholdPercent": 95},
    ))
    ak = _add_ag_account(om, email="healthy-silent@example.test")
    email = om.get_account(ak)["email"]
    # Seed a stale display window whose reset_time already passed.
    past = (datetime.now(timezone.utc) - timedelta(minutes=10)).strftime("%Y-%m-%dT%H:%M:%SZ")
    state_db.quota_save(ak, {
        "fetched_at": int((time.time() - 1800) * 1000),
        "five_hour_util": 50.0,
        "five_hour_reset": past,
    }, email=email)

    quota_calls: list[str] = []
    monkeypatch.setattr(ag, "request_sync", lambda method, url, **kw: quota_calls.append(url) or pytest.fail(f"unexpected call {url}"))
    monkeypatch.setattr(om, "mock_mode_enabled", lambda: False)

    # 1. Scheduled background monitor skips healthy Antigravity account.
    assert (await om.quota_monitor_once(scheduled=True))[email] == "skipped:antigravity_healthy"
    # 2. Due-window scan skips healthy Antigravity account even with expired display window.
    assert email not in await om.refresh_due_quota_windows_once()
    # 3. Access-triggered refresh skips Antigravity even when monitor is off.
    config.update(lambda cfg: cfg["quotaMonitor"].update(enabled=False))
    assert await om.ensure_quota_fresh(ak) is False
    # 4. Proactive token refresh does not piggyback a quota read for Antigravity.
    async def fake_refresh(*a, **k):
        return "new-token"
    monkeypatch.setattr(om, "force_refresh", fake_refresh)
    monkeypatch.setattr(om, "_has_pending_refresh", lambda *a: True)
    assert (await om.proactive_refresh_once())[email] == "refreshed"
    assert quota_calls == []


@pytest.mark.asyncio
async def test_paused_antigravity_still_recovers_via_single_host_background_check(monkeypatch):
    m = _import_modules()
    _setup(m)
    config.update(lambda cfg: cfg.update(
        oauth={"mockMode": False},
        quotaMonitor={"enabled": True, "intervalSeconds": 300, "disableThresholdPercent": 95},
    ))
    ak = _add_ag_account(om, email="paused-recover@example.test")
    email = om.get_account(ak)["email"]
    om.set_disabled_by_quota(ak, None, observation={
        "source": "antigravity_account_quota", "reason": "INSUFFICIENT_G1_CREDITS_BALANCE",
    })
    seen: list[str] = []

    def fake_request(method, url, **kwargs):
        seen.append(url)
        if url.endswith(":loadCodeAssist"):
            payload = {"cloudaicompanionProject": "proj-state", "paidTier": {"availableCredits": [
                {"creditType": ag.CREDIT_TYPE, "creditAmount": "100", "minimumCreditAmountForUsage": "1"},
            ]}}
        else:
            payload = {"groups": []}
        return httpx.Response(200, json=payload, request=httpx.Request(method, url))

    monkeypatch.setattr(ag, "request_sync", fake_request)
    monkeypatch.setattr(om, "mock_mode_enabled", lambda: False)

    result = await om.quota_monitor_once(scheduled=True)
    assert result[email] == "resumed"
    assert om.get_account(ak)["enabled"] is True
    assert seen == [
        f"{ag.daily_api_base_url()}/v1internal:loadCodeAssist",
        f"{ag.daily_api_base_url()}/v1internal:retrieveUserQuotaSummary",
    ]
