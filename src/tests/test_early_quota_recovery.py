"""Provider recovery through the real monitor and business ingress (fake upstreams only)."""
from __future__ import annotations

import asyncio
import copy
import json
import time
from contextlib import asynccontextmanager
from types import SimpleNamespace

import httpx
import pytest

from src import config, cooldown, failover, log_db, network, oauth_manager as om, scheduler, state_db, upstream
from src.antigravity.quota import apply_request_429
from src.channel import registry
from src.oauth import quota_recovery, quota_reset_timer
from src.openai import handler, responses_ws
from src.tests.test_antigravity_oauth import _import_modules as ag_modules
from src.tests.test_antigravity_oauth import _setup as ag_setup, _add_ag_account
from src.tests.test_antigravity_package_a import _google
from src.tests.test_antigravity_quota_scope import _catalog_payload, _reset
from src.tests.test_claude_reset import env as claude_env
from src.tests.test_codex_review_state_paths import env as openai_env, high
from src.tests.test_openai_oauth_quota import _low_wham
from src.tests.test_openai_responses_ws import FakeWebSocket, FakeUpstreamWebSocket
from src.tests.test_protocol_fake_upstreams import (
    FakeRequest, FakeOAuthResponseWs, _responses_sse_event, _responses_sse_response,
)
from src.tests.test_quota_recovery_review_fixes import quota_error


CLAUDE = "claude-opus-5"
CODEX = "gpt-5"
GOOGLE = "gemini-4-argon-medium"
CODEX_429 = 'HTTP 429: {"error":{"type":"usage_limit_reached","active_limit":"codex"}}'


@pytest.fixture(autouse=True)
def runtime(monkeypatch):
    state_db.init()
    log_db.init()
    monkeypatch.setattr(cooldown, "_entries", {})
    monkeypatch.setattr(quota_recovery, "_trials", {})
    monkeypatch.setattr(om, "_DUE_QUOTA_REFRESH_AT", {})
    monkeypatch.setattr(quota_reset_timer, "_timers", {})
    monkeypatch.setattr(config, "_reload_callbacks", [])
    registry.install_config_reload_hook()
    monkeypatch.setattr(registry, "_channels", {})
    monkeypatch.setattr(upstream, "_client", None, raising=False)
    config.update(lambda cfg: cfg.update({"channels": [], "oauthAccounts": [],
        "modelRegistry": {"enabled": False}, "apiKeys": {"test": {"key": "ccp-test", "allowedModels": [], "allowImages": True}},
        "network": {"routing": {"default": "direct"}}, "concurrency": {"enabled": True, "defaultMaxConcurrent": 0},
        "openaiOAuth": {}, "openai": {"responsesUpstreamWsForOAuth": False}}))
    yield


class Clock:
    """Advance only the monitor's clock/sleep; do not replace its selection or I/O."""
    def __init__(self, monkeypatch, *, wall=False):
        self.at = 0
        self.until = 120
        self.epoch = int(time.time())
        clock = self

        class MonitorTime:
            def __getattr__(self, name):
                return getattr(time, name)

            def monotonic(self):
                return clock.at

            def time(self):
                return clock.epoch + clock.at if wall else time.time()

        class MonitorAsync:
            def __getattr__(self, name):
                return getattr(asyncio, name)

            async def sleep(self, seconds):
                clock.at += seconds
                if clock.at >= clock.until:
                    raise asyncio.CancelledError
                await asyncio.sleep(0)

        monkeypatch.setattr(om, "time", MonitorTime())
        monkeypatch.setattr(om, "asyncio", MonitorAsync())
        config.update(lambda cfg: cfg.update(quotaMonitor={"enabled": True, "intervalSeconds": 600,
                                                            "disableThresholdPercent": 95}))

    async def run(self):
        with pytest.raises(asyncio.CancelledError):
            await om.quota_monitor_loop()


def _settings(enabled, interval=60):
    config.update(lambda cfg: cfg.update(quotaMonitor={"enabled": enabled, "intervalSeconds": interval,
                                                       "disableThresholdPercent": 95}))


def _account(key, **fields):
    config.update(lambda cfg: next(a for a in cfg["oauthAccounts"] if om._account_key(a) == key).update(fields))


def _candidates(model):
    return scheduler._filter_candidates(model, ingress_protocol="responses", body={"model": model, "input": "ping"})[0]


def _routed(key, model):
    return any(ch.key == "oauth:" + key for ch, _ in _candidates(model))


async def _request(model, *, stream=False):
    body = {"model": model, "stream": stream, "input": "ping"}
    req = FakeRequest({"Authorization": "Bearer ccp-test"}, json.dumps(body).encode())
    return await handler.handle(req, ingress_protocol="responses")


def _wham(monkeypatch, payload=None, on_usage=None):
    from src.oauth import openai as provider
    monkeypatch.setattr(provider, "_mock_mode_enabled", lambda: False)
    payload = payload if payload is not None else {"rate_limit": {
        "allowed": True, "limit_reached": False,
        "primary_window": {"used_percent": 1, "limit_window_seconds": 18000, "reset_after_seconds": 3600},
        "secondary_window": {"used_percent": 2, "limit_window_seconds": 604800, "reset_after_seconds": 3600},
    }}

    def get(url, **kwargs):
        if url == provider.WHAM_USAGE_URL:
            if on_usage:
                on_usage(kwargs)
            data = payload() if callable(payload) else payload
        else:
            assert url == provider.WHAM_RESET_CREDIT_LIST_URL, url
            data = {"available_count": 0, "data": []}
        return httpx.Response(200, json=copy.deepcopy(data), request=httpx.Request("GET", url))

    monkeypatch.setattr(network, "get_sync", get)


def _codex_paused(openai_env, monkeypatch, *, age=5, secondary=True):
    m, key, _ = openai_env
    _account(key, models=[CODEX], enabled=True, disabled_reason=None, expired="2999-01-01T00:00:00Z",
             account_model_catalog={"schema": 1, "models": [{"id": CODEX, "useResponsesLite": False}]})
    registry.rebuild_from_config()
    ch = registry.get_channel("oauth:" + key)
    high(m, ch, secondary=secondary, observed_ms=state_db.now_ms() - age * 1000)
    cooldown.record_error(ch.key, CODEX, CODEX_429, cooldown_until=state_db.now_ms() + 3600000)
    assert om.get_account(key)["disabled_reason"] == "quota"
    assert not _routed(key, CODEX)
    return m, key, ch


@pytest.mark.asyncio
async def test_claude_monitor_respects_configured_interval_before_reset_and_recovers(claude_env, monkeypatch):
    e = claude_env
    clock = Clock(monkeypatch)
    clock.until = 660
    om.add_account({**e.entry, "email": "healthy@example.test", "access_token": "healthy-at", "models": ["claude-sonnet-5"]})
    until = quota_error(e)
    cooldown.record_error("oauth:" + e.key, "other-model", "read_timeout", cooldown_until=until)
    cooldown.record_error("oauth:" + e.key, "claude-fable-5.1", "operator freeze", cooldown_until=-1)
    assert not _routed(e.key, CLAUDE)
    observations = []
    orig_get = e.get

    def get(url, **kwargs):
        if url == om.OAUTH_USAGE_URL:
            token = kwargs["headers"].get("Authorization") or kwargs["headers"].get("authorization")
            observations.append((clock.at, token))
            if token == "Bearer fake-at" and clock.at < 645:
                data = copy.deepcopy(e.usage)
                data["seven_day"]["utilization"] = 100
                return httpx.Response(200, json=data, request=httpx.Request("GET", url))
        return orig_get(url, **kwargs)

    monkeypatch.setattr(network, "get_sync", get)
    await clock.run()
    # Before the official reset arrives, Claude must NOT be hammered every 60s; it follows the 600s monitor cadence.
    # (healthy-at hits the 60s in-memory usage cache under synthetic monotonic time; fake-at uses fresh=True at 645.)
    assert sorted(observations) == [
        (45, "Bearer fake-at"),
        (45, "Bearer healthy-at"),
        (645, "Bearer fake-at"),
    ]
    assert om.get_account(e.key)["enabled"] and _routed(e.key, CLAUDE)
    assert state_db.error_load("oauth:" + e.key, CLAUDE) is None
    assert cooldown.is_blocked("oauth:" + e.key, "other-model")
    assert cooldown.get_state("oauth:" + e.key, "claude-fable-5.1")["cooldown_until"] == -1
    assert not e.posts


def _header_pause(e, reset_epoch: int, window: str = "5h"):
    field = "five_hour" if window == "5h" else "seven_day"
    reset_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(reset_epoch))
    state_db.quota_patch_passive(e.key, {f"{field}_util": 100.0, f"{field}_reset": reset_iso})
    failover._maybe_auto_disable_by_headers(e.key, e.entry["email"], {
        f"anthropic-ratelimit-unified-{window}-utilization": "1.0",
        f"anthropic-ratelimit-unified-{window}-reset": str(reset_epoch),
    }, provider="claude", http_status=429)
    acc = om.get_account(e.key)
    assert acc["enabled"] is False and acc["disabled_reason"] == "quota"
    return reset_iso


def _usage_calls(e, monkeypatch, clock=None, *, usage=None, fail=lambda: False):
    calls = []

    def get(url, **kwargs):
        if url == om.OAUTH_USAGE_URL:
            calls.append(clock.at if clock else 1)
            if fail():
                raise httpx.ReadTimeout("fake usage timeout")
            if usage is not None:
                return httpx.Response(200, json=usage(), request=httpx.Request("GET", url))
        return e.get(url, **kwargs)

    monkeypatch.setattr(network, "get_sync", get)
    return calls


@pytest.mark.asyncio
async def test_monitor_disabled_still_recovers_header_pause_at_recorded_reset(claude_env, monkeypatch):
    e = claude_env
    clock = Clock(monkeypatch)
    clock.until = 600
    config.update(lambda cfg: cfg.update(quotaMonitor={"enabled": False, "intervalSeconds": 60,
                                                        "disableThresholdPercent": 95}))
    _header_pause(e, int(time.time()) - 10)
    calls = _usage_calls(e, monkeypatch, clock)
    await clock.run()
    # One query at the first local check after the reset, not a monitor poll.
    assert calls == [60]
    assert om.get_account(e.key)["enabled"] and om.get_account(e.key)["disabled_reason"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("interval", [10, 15, 60])
async def test_monitor_round_hands_due_reset_to_timer_at_any_interval(claude_env, monkeypatch, interval):
    e = claude_env
    clock = Clock(monkeypatch)
    clock.until = 600
    config.update(lambda cfg: cfg.update(quotaMonitor={"enabled": True, "intervalSeconds": interval,
                                                        "disableThresholdPercent": 95}))
    _header_pause(e, int(time.time()) - 10)
    calls = _usage_calls(e, monkeypatch, clock)
    await clock.run()
    assert calls == [45]
    assert om.get_account(e.key)["enabled"]


@pytest.mark.asyncio
async def test_reset_check_also_restarts_the_early_recheck_interval(claude_env, monkeypatch):
    e = claude_env
    clock = Clock(monkeypatch)
    clock.until = 700
    week_epoch = int(time.time()) + 3 * 86400
    week = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(week_epoch))
    _header_pause(e, week_epoch, window="7d")
    # The 5h window resets during the 7d pause: one check, not one plus an early recheck.
    state_db.quota_patch_passive(e.key, {"five_hour_util": 50.0, "five_hour_reset": time.strftime(
        "%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 10))})

    def usage():
        data = copy.deepcopy(e.usage)
        data["seven_day"] = {"utilization": 100, "resets_at": week}
        return data

    calls = _usage_calls(e, monkeypatch, clock, usage=usage)
    await clock.run()
    assert calls == [45, 645]
    assert not om.get_account(e.key)["enabled"]


@pytest.mark.asyncio
async def test_monitor_disabled_rechecks_pause_every_thirty_minutes_for_early_reset(claude_env, monkeypatch):
    e = claude_env
    config.update(lambda cfg: cfg.update(quotaMonitor={"enabled": False, "intervalSeconds": 60,
                                                        "disableThresholdPercent": 95}))
    now = time.time()
    reset_iso = _header_pause(e, int(now) + 4 * 3600)
    om.add_account({**e.entry, "email": "healthy@example.test", "access_token": "healthy-at"})
    state = {"util": 100}

    def usage():
        data = copy.deepcopy(e.usage)
        data["five_hour"] = {"utilization": state["util"], "resets_at": reset_iso}
        return data

    calls = _usage_calls(e, monkeypatch, usage=usage)
    email = e.entry["email"]

    async def check(offset):
        return (await om.refresh_due_quota_windows_once(now_s=now + offset)).get(email)

    # A fresh pause is not queried at once, and a healthy account is never queried.
    assert await check(0) == "throttled" and await check(1799) == "throttled" and not calls
    assert await check(1800) == "still_over_quota" and len(calls) == 1
    assert await check(3599) == "throttled" and len(calls) == 1
    state["util"] = 0  # The provider reset the window early.
    assert await check(3600) == "resumed" and len(calls) == 2
    assert om.get_account(e.key)["enabled"]
    assert await check(5400) is None and len(calls) == 2


@pytest.mark.asyncio
async def test_reset_timer_never_queries_early_backs_off_and_waits_for_next_reset(claude_env, monkeypatch):
    e = claude_env
    config.update(lambda cfg: cfg.update(quotaMonitor={"enabled": False, "intervalSeconds": 60,
                                                        "disableThresholdPercent": 95}))
    reset = int(time.time()) - 100
    _header_pause(e, reset)
    state = {"fail": True, "util": 100}
    next_reset = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(reset + 18000))

    def usage():
        data = copy.deepcopy(e.usage)
        data["five_hour"] = {"utilization": state["util"], "resets_at": next_reset}
        return data

    calls = _usage_calls(e, monkeypatch, usage=usage, fail=lambda: state["fail"])
    email = e.entry["email"]

    async def check(offset):
        return (await om.refresh_due_quota_windows_once(now_s=reset + offset)).get(email)

    assert await check(-10) == "throttled" and await check(1) == "throttled" and not calls
    assert (await check(5)).startswith("fetch_failed") and len(calls) == 1
    assert await check(64) == "throttled"
    assert (await check(65)).startswith("fetch_failed") and len(calls) == 2
    assert await check(184) == "throttled" and len(calls) == 2
    state["fail"] = False
    assert await check(185) == "still_over_quota" and len(calls) == 3
    # The fresh answer names the next reset, so the timer waits for it instead of polling.
    assert await check(3600) == "throttled" and len(calls) == 3
    state["util"] = 0
    assert await check(18005) == "resumed" and len(calls) == 4
    assert om.get_account(e.key)["enabled"]
    assert await check(18100) is None and len(calls) == 4


@pytest.mark.asyncio
async def test_codex_pause_checked_at_recorded_reset_with_monitor_disabled(openai_env, monkeypatch):
    _, key, ch = _codex_paused(openai_env, monkeypatch)
    config.update(lambda cfg: cfg.update(quotaMonitor={"enabled": False, "intervalSeconds": 600,
                                                        "disableThresholdPercent": 95}))
    reset = om._parse_iso(om.get_account(key)["disabled_until"]).timestamp()
    calls = []
    _wham(monkeypatch, on_usage=lambda kwargs: calls.append(1))
    await om.refresh_due_quota_windows_once(now_s=reset - 60)
    assert not calls
    await om.refresh_due_quota_windows_once(now_s=reset + 5)
    assert len(calls) == 1
    assert _routed(key, CODEX)


@pytest.mark.asyncio
async def test_claude_due_reset_window_backs_off_instead_of_sixty_second_polling(claude_env, monkeypatch):
    e = claude_env
    quota_error(e)
    reset_iso = "2027-01-15T08:00:30Z"
    reset_ts = om._parse_iso(reset_iso).timestamp()
    state_db.quota_save(e.key, {
        "fetched_at": int((reset_ts - 60) * 1000),
        "five_hour_util": 0.0,
        "seven_day_util": 100.0,
        "seven_day_reset": reset_iso,
        "raw_data": json.dumps({"seven_day": {"utilization": 100, "resets_at": reset_iso}}),
    }, email=e.entry["email"])
    config.update(lambda cfg: cfg.update(quotaMonitor={"enabled": True, "intervalSeconds": 600,
                                                       "disableThresholdPercent": 95}))
    calls = []
    orig_get = e.get

    def get(url, **kwargs):
        if url == om.OAUTH_USAGE_URL:
            calls.append(1)
            if len(calls) == 1:
                data = copy.deepcopy(e.usage)
                data["seven_day"]["utilization"] = 100
                data["seven_day"]["resets_at"] = reset_iso
                return httpx.Response(200, json=data, request=httpx.Request("GET", url))
        return orig_get(url, **kwargs)

    monkeypatch.setattr(network, "get_sync", get)
    email = e.entry["email"]
    # Before the reset, the early recheck keeps the configured 600s cadence.
    om._DUE_QUOTA_REFRESH_AT[om.account_state_key(om.get_account(e.key))] = reset_ts - 59.0
    assert await om.refresh_due_quota_windows_once(now_s=reset_ts - 29.0) == {email: "throttled"}
    # After the reset: one check after a short grace, then backoff rather than 60s polling.
    assert await om.refresh_due_quota_windows_once(now_s=reset_ts + 2.0) == {email: "throttled"}
    assert await om.refresh_due_quota_windows_once(now_s=reset_ts + 5.0) == {email: "still_over_quota"}
    assert await om.refresh_due_quota_windows_once(now_s=reset_ts + 62.0) == {email: "throttled"}
    assert len(calls) == 1
    assert await om.refresh_due_quota_windows_once(now_s=reset_ts + 65.0) != {email: "throttled"}
    assert len(calls) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["text", "stream", "http-ws", "native-ws"])
async def test_codex_monitor_offers_one_real_business_turn_and_success_restores(openai_env, monkeypatch, mode):
    _, key, ch = _codex_paused(openai_env, monkeypatch)
    clock = Clock(monkeypatch)
    _wham(monkeypatch)
    cooldown.record_error(ch.key, "unrelated", "HTTP 401: rejected", cooldown_until=state_db.now_ms() + 600000)
    cooldown.record_error(ch.key, "permanent", CODEX_429, cooldown_until=-1)
    posts = []

    def fake_post(req):
        posts.append(req)
        assert req.url.path.endswith("/codex/responses")
        return _responses_sse_response("trial succeeded")

    events = [json.loads(line[6:]) for line in _responses_sse_response("trial succeeded").content.decode().splitlines()
              if line.startswith("data: ")]
    native = FakeUpstreamWebSocket(events)
    bridge = FakeOAuthResponseWs(events)
    if mode == "native-ws":
        async def connect(*args, **kwargs):
            return native
        monkeypatch.setattr(responses_ws, "_connect_upstream_ws", connect)
    if mode == "http-ws":
        async def connect(*args, **kwargs):
            return bridge
        monkeypatch.setattr(failover, "_connect_oauth_responses_ws", connect)
        config.update(lambda cfg: cfg.update(openai={"responsesUpstreamWsForOAuth": True}))
    async with httpx.AsyncClient(transport=httpx.MockTransport(fake_post)) as client:
        upstream.set_client(client)
        await clock.run()
        assert not posts and not native.sent and not bridge.sent
        assert om.get_account(key)["enabled"] is False
        assert cooldown.is_blocked(ch.key, CODEX) and _routed(key, CODEX)
        if mode == "text":
            from src import probe

            async def reject_probe(*args, **kwargs):
                pytest.fail("the existing background probe must not use this OAuth trial")

            monkeypatch.setattr(probe, "probe_channel_model", reject_probe)
            assert await probe.recovery_run_once() == 0
            assert not posts and _routed(key, CODEX) and not om.get_account(key)["enabled"]
        if mode == "native-ws":
            ws = FakeWebSocket({"type": "response.create", "model": CODEX, "input": "ping", "stream": True}, extra_headers={"Authorization": "Bearer ccp-test"})
            await responses_ws.handle_responses_ws(ws)
            assert len(native.sent) == 1 and any("response.completed" in frame for frame in ws.sent_texts), ws.close_calls
        else:
            response = await _request(CODEX, stream=mode == "stream")
            assert response.status_code == 200, getattr(response, "body", b"")
            if mode == "stream":
                assert b"response.completed" in b"".join([chunk async for chunk in response.body_iterator])
            assert len(bridge.sent if mode == "http-ws" else posts) == 1
    assert om.get_account(key)["enabled"] is True
    assert not cooldown.is_blocked(ch.key, CODEX) and state_db.error_load(ch.key, CODEX) is None
    assert cooldown.is_blocked(ch.key, "unrelated") and cooldown.is_blocked(ch.key, "permanent")
    assert _routed(key, CODEX)


@pytest.mark.asyncio
async def test_codex_older_headers_restore_directly_without_business_post(openai_env, monkeypatch):
    _, key, ch = _codex_paused(openai_env, monkeypatch, age=901)
    clock = Clock(monkeypatch)
    _wham(monkeypatch)
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: pytest.fail("background generation"))) as client:
        upstream.set_client(client)
        await clock.run()
    assert om.get_account(key)["enabled"] and _routed(key, CODEX)
    assert not cooldown.is_blocked(ch.key, CODEX)


@pytest.mark.asyncio
@pytest.mark.parametrize("terminal", ["cancel", "quota_429", "transport", "newer_denial", "user", "auth_error", "rotation", "replacement"])
async def test_codex_trial_claim_is_single_and_late_completion_cannot_erase_new_state(openai_env, monkeypatch, terminal):
    m, key, ch = _codex_paused(openai_env, monkeypatch)
    clock = Clock(monkeypatch)
    _wham(monkeypatch)
    submitted = asyncio.Event()
    resolve = asyncio.Event()
    posts = []

    async def fake_post(req):
        posts.append(req)
        submitted.set()
        await resolve.wait()
        if terminal == "quota_429":
            return httpx.Response(429, headers={"x-codex-active-limit": "codex"},
                json={"error": {"type": "usage_limit_reached", "resets_at": int(time.time()) + 300}})
        if terminal == "transport":
            raise httpx.ReadError("synthetic disconnect", request=req)
        return _responses_sse_response("late terminal")

    async with httpx.AsyncClient(transport=httpx.MockTransport(fake_post)) as client:
        upstream.set_client(client)
        await clock.run()
        assert not posts
        previous_generation = om.get_account(key)["quota_observation_generation"]
        task = asyncio.create_task(_request(CODEX))
        try:
            await asyncio.wait_for(submitted.wait(), 2)
            assert len(posts) == 1 and not _routed(key, CODEX)
            contenders = await asyncio.gather(*(_request(CODEX) for _ in range(4)))
            assert all(r.status_code == 503 for r in contenders) and len(posts) == 1
            if terminal == "cancel":
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            else:
                if terminal == "newer_denial":
                    high(m, ch, secondary=True, observed_ms=state_db.now_ms() + 1)
                    cooldown.record_error(ch.key, CODEX, CODEX_429, cooldown_until=state_db.now_ms() + 9900000)
                elif terminal in {"user", "auth_error"}:
                    om.set_enabled(key, False, reason=terminal)
                elif terminal == "rotation":
                    _account(key, access_token="rotated-test-access", refresh_token="rotated-test-refresh")
                elif terminal == "replacement":
                    account = copy.deepcopy(om.get_account(key))
                    om.delete_account(key)
                    account.pop("generationId", None)
                    om.add_account(account)
                    om.set_disabled_by_quota(key, _reset(2))
                    cooldown.record_error(ch.key, CODEX, "new replacement rejection", cooldown_until=state_db.now_ms() + 9900000)
                resolve.set()
                response = await task
                assert (response.status_code == 200) is (terminal not in {"quota_429", "transport"})
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        acc = om.get_account(key)
        assert not acc["enabled"] and not _routed(key, CODEX)
        assert acc["disabled_reason"] == (terminal if terminal in {"user", "auth_error"} else "quota")
        assert cooldown.is_blocked(ch.key, CODEX) and len(posts) == 1
        response = await _request(CODEX)
        assert response.status_code == 503 and len(posts) == 1
        if terminal == "quota_429":
            assert acc["quota_observation"]["limit_error"]["code"] == "usage_limit_reached"
            assert acc["quota_observation_generation"] > previous_generation
        if terminal == "replacement":
            assert om.account_state_key(acc) != ch.state_key
            assert "replacement" in cooldown.get_state(ch.key, CODEX)["last_error_message"]


@pytest.mark.asyncio
@pytest.mark.parametrize("weekly", [None, 100])
async def test_codex_wham_missing_or_exhausted_other_window_never_admits_trial(openai_env, monkeypatch, weekly):
    _, key, ch = _codex_paused(openai_env, monkeypatch)
    clock = Clock(monkeypatch)
    rate_limit = {"primary_window": {"used_percent": 1, "limit_window_seconds": 18000}}
    if weekly is not None:
        rate_limit["secondary_window"] = {"used_percent": weekly, "limit_window_seconds": 604800}
    _wham(monkeypatch, {"rate_limit": rate_limit})
    await clock.run()
    assert not om.get_account(key)["enabled"] and not _routed(key, CODEX)
    assert cooldown.is_blocked(ch.key, CODEX)


@pytest.mark.asyncio
@pytest.mark.parametrize("race", ["rotation", "newer_quota"])
async def test_claude_monitor_keeps_newer_state_when_low_usage_is_in_flight(claude_env, monkeypatch, race):
    e = claude_env
    quota_error(e)
    orig_get = e.get
    attempts = []

    def get(url, **kwargs):
        if url == om.OAUTH_USAGE_URL:
            attempts.append(1)
            if race == "rotation":
                if len(attempts) > 1:
                    raise httpx.ReadTimeout("no fresh evidence for rotated credentials")
                _account(e.key, refresh_token="new-test-token")
            else:
                stamp = int(time.time()) + 86400
                failover._maybe_auto_disable_by_headers(e.key, e.entry["email"], {
                    "anthropic-ratelimit-unified-5h-utilization": "1.0",
                    "anthropic-ratelimit-unified-5h-reset": str(stamp),
                }, provider="claude", http_status=429)
        return orig_get(url, **kwargs)

    monkeypatch.setattr(network, "get_sync", get)
    await om.refresh_due_quota_windows_once()
    assert not _routed(e.key, CLAUDE)
    assert not om.get_account(e.key)["enabled"]
    assert cooldown.is_blocked("oauth:" + e.key, CLAUDE)
    assert not e.posts
    assert len(attempts) == (2 if race == "rotation" else 1)


GOOGLE_IMAGE = "gemini-3.1-flash-image"


def _google_paused(monkeypatch, *, model=GOOGLE, clock=None, request_refusal=True, route_case="same"):
    m = ag_modules()
    ag_setup(m)
    ag = m["ag"]
    config.update(lambda cfg: cfg["antigravityOAuth"].update(tlsFingerprint={"enabled": False}))
    key = _add_ag_account(om, models=[GOOGLE], imageModels=[GOOGLE_IMAGE])
    monkeypatch.setattr(om, "mock_mode_enabled", lambda: False)
    # usage's credit and quota-group reads are both data-only and never prove a model's recovery.
    summaries = []
    monkeypatch.setattr(ag, "load_code_assist_sync", lambda *a, **kw: summaries.append(1) or {})
    monkeypatch.setattr(ag, "fetch_quota_summary_sync", lambda *a, **kw: [])
    calls = []
    clock = clock or SimpleNamespace(at=645)

    def catalog(method, url, **kw):
        assert method == "POST" and url.endswith(":fetchAvailableModels"), url
        daily = url.startswith(ag.daily_api_base_url())
        calls.append((clock.at, daily))
        fraction = .8 if clock.at >= 645 and (route_case != "other_host" or not daily) else 0
        if route_case == "other_host" and not daily:
            fraction = .8
        payload = _catalog_payload(fraction, _reset())
        image = {"type": "image", "quotaInfo": {"remainingFraction": fraction, "resetTime": _reset()}}
        payload["models"][GOOGLE_IMAGE] = image
        if route_case == "missing_window" and clock.at >= 645 and daily:
            payload["models"][model]["quotaInfo"].pop("resetTime", None)
        return httpx.Response(200, json=payload, request=httpx.Request(method, url))

    monkeypatch.setattr(ag, "request_sync", catalog)
    registry.rebuild_from_config()
    ch = registry.get_channel("oauth:" + key)
    if request_refusal:
        assert not apply_request_429(ch.state_key, model, _google("18000s", "QUOTA_EXHAUSTED"),
                                     account_key=key, expected_state_key=ch.state_key, base_url=ch.base_url)
    return key, ch, calls, summaries


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["catalog_only", "request_refusal", "other_host", "missing_window"])
async def test_google_monitor_refreshes_exact_model_without_waiting_six_hours(monkeypatch, mode):
    clock = Clock(monkeypatch)
    clock.until = 660
    key, ch, catalogs, summaries = _google_paused(monkeypatch, clock=clock, request_refusal=(mode != "catalog_only"), route_case=mode)
    config.update(lambda cfg: cfg.update(quotaMonitor={"enabled": True, "intervalSeconds": 600}))
    if mode == "catalog_only":
        # Seed the catalog-owned cooldown, just as the ordinary model sync does.
        initial = await om.refresh_account_models(key)
        assert initial["action"] == "updated"
        assert cooldown.is_blocked(ch.key, GOOGLE)
        catalogs.clear()
    assert not _routed(key, GOOGLE)
    posts = []

    def fake_post(req):
        posts.append(req)
        assert str(req.url).startswith(ch.base_url)
        wire = json.loads(req.content)
        assert wire["model"] == GOOGLE and "enabledCreditTypes" not in wire
        return httpx.Response(200, json={"response": {"candidates": [{
            "content": {"role": "model", "parts": [{"text": "available"}]}, "finishReason": "STOP",
        }]}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(fake_post)) as client:
        upstream.set_client(client)
        await clock.run()
        # Before the official reset arrives, Antigravity follows the 600s monitor cadence and queries only its active endpoint.
        assert catalogs == [(45, True), (645, True)] and len(summaries) == 2
        assert not posts
        if mode in {"other_host", "missing_window"}:
            assert not _routed(key, GOOGLE) and cooldown.is_blocked(ch.key, GOOGLE)
        elif mode == "catalog_only":
            assert _routed(key, GOOGLE) and not cooldown.is_blocked(ch.key, GOOGLE)
        else:
            assert _routed(key, GOOGLE) and cooldown.is_blocked(ch.key, GOOGLE)
            response = await _request(GOOGLE)
            assert response.status_code == 200, getattr(response, "body", b"")
            assert len(posts) == 1 and not cooldown.is_blocked(ch.key, GOOGLE)
        assert om.get_account(key)["enabled"] and not om.get_account(key).get("allowCredits")


@pytest.mark.asyncio
@pytest.mark.parametrize("terminal", ["image", "quota_429", "bad_image", "cancel", "newer_429"])
async def test_google_image_conflict_uses_same_single_trial_and_never_injects_credits(monkeypatch, terminal):
    from fastapi import FastAPI
    from src.openai import images_openai_compat
    from src.tests.test_images_unified import b64

    clock = Clock(monkeypatch)
    clock.until = 660
    key, ch, _, _ = _google_paused(monkeypatch, model=GOOGLE_IMAGE, clock=clock)
    config.update(lambda cfg: cfg.setdefault("images", {}).update(enabled=True, cacheEnabled=False))
    await clock.run()
    assert GOOGLE_IMAGE not in om.get_account(key)["models"]
    assert cooldown.is_blocked(ch.key, GOOGLE_IMAGE)
    # Arm the existing explicit paid opt-in; a trial neither injects it nor
    # uses the real-error credit retry even when paid credits are usable.
    _account(key, allowCredits=True,
             antigravity_quota_exhausted_until={GOOGLE_IMAGE: state_db.now_ms() + 3600000})
    state_db.quota_save(key, om.flatten_usage({"antigravity": {"known": True, "available": True}}))
    assert om.antigravity_credits_usable(key)
    release = asyncio.Event()
    sent = asyncio.Event()
    calls = []

    async def image_upstream(req):
        assert req.url.path.endswith(":generateContent"), req.url
        calls.append(req)
        wire = json.loads(req.content)
        assert wire["model"] == GOOGLE_IMAGE and "enabledCreditTypes" not in wire
        sent.set()
        await release.wait()
        if terminal == "quota_429":
            return httpx.Response(429, content=_google("120s", "QUOTA_EXHAUSTED"))
        data = b64() if terminal != "bad_image" else "aGVsbG8="
        return httpx.Response(200, json={"response": {"candidates": [{"content": {"parts": [
            {"inlineData": {"mimeType": "image/png", "data": data}}
        ]}}]}})

    transport = httpx.MockTransport(image_upstream)

    @asynccontextmanager
    async def fake_client(**kwargs):
        async with httpx.AsyncClient(transport=transport) as client:
            yield client

    monkeypatch.setattr(network, "async_client", fake_client)
    app = FastAPI()
    app.add_api_route("/v1/images/generations", images_openai_compat.handle_generations, methods=["POST"])
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
        async def request():
            return await client.post("/v1/images/generations", headers={"Authorization": "Bearer ccp-test"},
                                     json={"model": GOOGLE_IMAGE, "prompt": "draw", "size": "48x32"})
        first = asyncio.create_task(request())
        try:
            await asyncio.wait_for(sent.wait(), 2)
            second = await request()
            assert second.status_code == 503 and len(calls) == 1
            if terminal == "cancel":
                first.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await first
            else:
                if terminal == "newer_429":
                    apply_request_429(ch.state_key, GOOGLE_IMAGE, _google("21000s", "QUOTA_EXHAUSTED"),
                                      account_key=key, expected_state_key=ch.state_key, allow_credit_retry=False)
                release.set()
                response = await first
                assert (response.status_code == 200) is (terminal in {"image", "newer_429"}), response.text
        finally:
            if not first.done():
                first.cancel()
                await asyncio.gather(first, return_exceptions=True)
        if terminal != "image":
            assert (await request()).status_code == 503
    assert len(calls) == 1
    assert cooldown.is_blocked(ch.key, GOOGLE_IMAGE) is (terminal != "image")
    if terminal == "quota_429":
        assert 0 < cooldown.get_state(ch.key, GOOGLE_IMAGE)["cooldown_until"] - state_db.now_ms() <= 120000
    if terminal == "newer_429":
        assert cooldown.get_state(ch.key, GOOGLE_IMAGE)["cooldown_until"] - state_db.now_ms() > 20000000
    assert om.get_account(key)["allowCredits"] is True  # Operator opt-in was not changed.


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["text", "stream", "http-ws", "http-ws-stream", "native-ws"])
@pytest.mark.parametrize("terminal", ["incomplete", "quota_429"])
async def test_codex_only_completed_terminal_resolves_trial(openai_env, monkeypatch, mode, terminal):
    _, key, ch = _codex_paused(openai_env, monkeypatch)
    clock = Clock(monkeypatch)
    _wham(monkeypatch)
    events = [json.loads(line[6:]) for line in _responses_sse_response().content.decode().splitlines() if line.startswith("data: ")]
    events[-1] = ({"type": "response.incomplete", "response": {"id": "resp_sse", "status": "incomplete",
                  "incomplete_details": {"reason": "max_output_tokens"}}} if terminal == "incomplete" else
                  {"type": "response.failed", "status": 429, "headers": {"x-codex-active-limit": "codex"},
                   "response": {"id": "resp_sse", "status": "failed", "error": {
                       "code": "usage_limit_reached", "resets_at": int(time.time()) + 180}}})
    calls = []
    native = FakeUpstreamWebSocket(events)
    bridge = FakeOAuthResponseWs(events)
    if mode == "native-ws":
        async def connect(*args, **kwargs):
            return native
        monkeypatch.setattr(responses_ws, "_connect_upstream_ws", connect)
    elif mode.startswith("http-ws"):
        async def connect(*args, **kwargs):
            return bridge
        monkeypatch.setattr(failover, "_connect_oauth_responses_ws", connect)
        config.update(lambda cfg: cfg.update(openai={"responsesUpstreamWsForOAuth": True}))

    def fake_post(req):
        calls.append(req)
        payload = b"".join(_responses_sse_event(event["type"], event) for event in events)
        return httpx.Response(200, content=payload, headers={"content-type": "text/event-stream"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(fake_post)) as client:
        upstream.set_client(client)
        await clock.run()
        initial_generation = om.get_account(key)["quota_observation_generation"]
        assert _routed(key, CODEX) and not calls
        if mode == "native-ws":
            ws = FakeWebSocket({"type": "response.create", "model": CODEX, "input": "ping", "stream": True},
                               extra_headers={"Authorization": "Bearer ccp-test"})
            await asyncio.wait_for(responses_ws.handle_responses_ws(ws), 3)
            assert len(native.sent) == 1
        else:
            response = await _request(CODEX, stream=mode.endswith("stream"))
            if hasattr(response, "body_iterator"):
                async for _ in response.body_iterator:
                    pass
            assert len(bridge.sent if mode.startswith("http-ws") else calls) == 1
    account = om.get_account(key)
    assert not account["enabled"] and cooldown.is_blocked(ch.key, CODEX) and not _routed(key, CODEX)
    if terminal == "quota_429":
        assert account["quota_observation_generation"] > initial_generation
        assert account["quota_observation"]["limit_error"]["code"] == "usage_limit_reached"
    else:
        assert account["quota_observation_generation"] == initial_generation


@pytest.mark.asyncio
@pytest.mark.parametrize("terminal", ["eof", "disconnect"])
async def test_codex_sse_visible_prefix_alone_does_not_restore(openai_env, monkeypatch, terminal):
    from src.tests.test_protocol_fake_upstreams import TerminalThenHangByteStream

    _, key, ch = _codex_paused(openai_env, monkeypatch)
    clock = Clock(monkeypatch)
    _wham(monkeypatch)
    prefix = _responses_sse_response().content.split(b"event: response.completed", 1)[0]
    calls = []

    def fake_post(req):
        calls.append(req)
        body = {"stream": TerminalThenHangByteStream(prefix)} if terminal == "disconnect" else {"content": prefix}
        return httpx.Response(200, **body, headers={"content-type": "text/event-stream"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(fake_post)) as client:
        upstream.set_client(client)
        await clock.run()
        response = await _request(CODEX, stream=True)
        assert response.status_code == 200
        iterator = response.body_iterator
        for _ in range(8):
            if b"response.output_text.delta" in await asyncio.wait_for(anext(iterator), 2):
                break
        else:
            pytest.fail("no stream prefix was relayed")
        if terminal == "disconnect":
            await iterator.aclose()
        else:
            assert b"ended without a terminal" in b"".join([chunk async for chunk in iterator])
    assert len(calls) == 1 and not _routed(key, CODEX)
    assert not om.get_account(key)["enabled"] and cooldown.is_blocked(ch.key, CODEX)


@pytest.mark.asyncio
@pytest.mark.parametrize("age", [5, 901])
async def test_codex_wham_does_not_apply_to_different_workspace_route(openai_env, monkeypatch, age):
    _, key, ch = _codex_paused(openai_env, monkeypatch, age=age)
    _account(key, workspace_backend_origin="https://gov.chatgpt.com", account_routing_override="us_cr")
    clock = Clock(monkeypatch)
    _wham(monkeypatch)
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: pytest.fail("mismatched endpoint dispatch"))) as client:
        upstream.set_client(client)
        await clock.run()
        assert (await _request(CODEX)).status_code == 503
    assert not om.get_account(key)["enabled"] and cooldown.is_blocked(ch.key, CODEX)


@pytest.mark.asyncio
@pytest.mark.parametrize("age, action", [(5, "still_over_quota"), (901, "quota_unknown_keep_disabled")])
async def test_codex_unknown_generation_endpoint_refreshes_usage_without_recovery(openai_env, monkeypatch, age, action):
    _, key, ch = _codex_paused(openai_env, monkeypatch, age=age)
    # Leave the data-only adapter usable while the generation route cannot be resolved.
    _settings(True)
    cfg = {**config.get(), "openaiOAuth": {}}
    monkeypatch.setattr(config, "get", lambda: cfg)
    calls = []

    async def snapshot(account_key):
        calls.append(account_key)
        return _low_wham()

    monkeypatch.setattr(om, "fetch_usage_snapshot", snapshot)
    assert await om.refresh_due_quota_windows_once() == {ch.email: action}
    assert calls == [key] and json.loads(state_db.quota_load(key)["raw_data"]) == _low_wham()
    assert not om.get_account(key)["enabled"] and cooldown.is_blocked(ch.key, CODEX)
    assert quota_recovery.route(ch, CODEX) == (False, None)


@pytest.mark.asyncio
async def test_codex_monitor_respects_configured_interval_before_reset(openai_env, monkeypatch):
    _, key, ch = _codex_paused(openai_env, monkeypatch)
    clock = Clock(monkeypatch)
    clock.until = 660
    observations = []

    def payload():
        observations.append(clock.at)
        used = 100 if clock.at < 645 else 2
        return {"rate_limit": {
            "allowed": used < 100, "limit_reached": used >= 100,
            "primary_window": {"used_percent": 1, "limit_window_seconds": 18000, "reset_after_seconds": 3600},
            "secondary_window": {"used_percent": used, "limit_window_seconds": 604800, "reset_after_seconds": 86400},
        }}

    _wham(monkeypatch, payload=payload)
    await clock.run()
    # 0 is the one-shot startup preload; after t=45, OpenAI follows the 600s monitor cadence instead of polling every 60s.
    assert observations == [0, 45, 645]
    assert _routed(key, CODEX)


@pytest.mark.asyncio
async def test_codex_completion_from_explicit_other_family_does_not_resolve_trial(openai_env, monkeypatch):
    _, key, ch = _codex_paused(openai_env, monkeypatch)
    clock = Clock(monkeypatch)
    _wham(monkeypatch)
    calls = []

    def other_family(req):
        calls.append(req)
        response = _responses_sse_response()
        response.headers["x-codex-active-limit"] = "reserve"
        return response

    async with httpx.AsyncClient(transport=httpx.MockTransport(other_family)) as client:
        upstream.set_client(client)
        await clock.run()
        assert _routed(key, CODEX) and not calls
        assert (await _request(CODEX)).status_code == 200 and len(calls) == 1
        assert (await _request(CODEX)).status_code == 503 and len(calls) == 1
    assert not om.get_account(key)["enabled"] and cooldown.is_blocked(ch.key, CODEX)
