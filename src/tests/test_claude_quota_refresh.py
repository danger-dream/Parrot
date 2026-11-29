"""Claude Fable snapshot ordering, display and refresh recovery."""
import asyncio
import copy
import time
from datetime import datetime, timezone

import pytest

from src import cooldown, oauth_manager as om, state_db
from src.anthropic.rate_limit_headers import parse_rate_limit_headers
from src.oauth import claude_usage_queries as queries
from src.tests.test_claude_reset import env, execute


def iso(value):
    return datetime.fromtimestamp(value, timezone.utc).isoformat()


def scoped(util, reset, active=False):
    return {"kind": "weekly_scoped", "is_active": active, "percent": util,
            "resets_at": reset, "scope": {"model": {"display_name": "Fable"}}}


def save(env, usage, stamp):
    data = om.flatten_usage(usage)
    data["fetched_at"] = stamp
    state_db.quota_save(env.key, data)
    return state_db.quota_load(env.key)


@pytest.mark.parametrize("expired", [False, True])
def test_inactive_snapshot_updates_display_without_becoming_routing_evidence(env, expired):
    now = time.time()
    previous = copy.deepcopy(env.usage)
    previous["limits"] = [scoped(67, iso(now + (-10 if expired else 100)), True)]
    save(env, previous, int((now - 20) * 1000))
    env.usage["limits"] = [scoped(0, iso(now + 7 * 86400))]
    row = save(env, env.usage, int(now * 1000))
    assert row["fable_util"] is None
    assert om.fable_display_from_quota_row(row) == (0, iso(now + 7 * 86400))
    assert om.fable_from_quota_row(row) == (None, None)


@pytest.mark.parametrize("expired", [False, True])
def test_missing_window_only_retires_expired_fable(env, expired):
    now = time.time()
    reset = iso(now + (-10 if expired else 100))
    previous = copy.deepcopy(env.usage)
    previous["limits"] = [scoped(67, reset, True)]
    previous["seven_day_sonnet"] = {"utilization": 100, "resets_at": reset}
    save(env, previous, int((now - 20) * 1000))
    row = save(env, env.usage, int(now * 1000))
    assert row["fable_util"] == (None if expired else 67)
    assert row["sonnet_util"] == 100
    assert om.fable_display_from_quota_row(row)[0] == (None if expired else 67)


@pytest.mark.parametrize("active", [False, True])
def test_old_active_snapshot_cannot_replace_new_passive_window(env, monkeypatch, active):
    now = time.time()
    stamp = int(now * 1000)
    previous = copy.deepcopy(env.usage)
    previous["limits"] = [scoped(67, iso(now + 10), True)]
    save(env, previous, stamp)
    monkeypatch.setattr(state_db, "now_ms", lambda: stamp + 100)
    state_db.quota_patch_passive(env.key, {"fable_util": 1, "fable_reset": iso(now + 700)})
    previous["limits"][0]["is_active"] = active
    row = save(env, previous, stamp)
    assert om.fable_display_from_quota_row(row) == (1, iso(now + 700))
    assert row["claude_window_observations"]["fable"]["at"] == stamp + 100


@pytest.mark.parametrize("field", ["reset", "util"])
def test_partial_passive_headers_do_not_mix_fable_periods(env, monkeypatch, field):
    monkeypatch.setattr(cooldown, "_entries", {})
    now = int(time.time())
    previous = copy.deepcopy(env.usage)
    previous["limits"] = [scoped(100, iso(now - 10), True)]
    save(env, previous, (now - 20) * 1000)
    headers = {"anthropic-ratelimit-unified-7d_oi-reset": str(now + 700)} if field == "reset" else {
        "anthropic-ratelimit-unified-7d_oi-utilization": "0.01"}
    state_db.quota_patch_passive(env.key, parse_rate_limit_headers(headers))
    row = state_db.quota_load(env.key)
    if field == "reset":
        assert row["fable_util"] is None
        assert om.fable_display_from_quota_row(row) == (None, None)
    else:
        assert row["fable_util"] == 1 and row["fable_reset"] is None
    om.evaluate_and_toggle_by_cached_quota(env.key)
    assert not cooldown.is_blocked(f"oauth:{env.key}", "claude-fable-5.1")


def test_same_period_reset_only_preserves_value(env):
    reset = iso(time.time() + 700)
    state_db.quota_save(env.key, {"fable_util": 67, "fable_reset": reset})
    state_db.quota_patch_passive(env.key, {"fable_reset": reset})
    assert state_db.quota_load(env.key)["fable_util"] == 67


def test_old_inflight_usage_cannot_undo_new_passive_observation(env, monkeypatch):
    monkeypatch.setattr(cooldown, "_entries", {})
    clock = [state_db.now_ms()]
    monkeypatch.setattr(state_db, "now_ms", lambda: clock[0])
    env.usage["limits"] = [scoped(100, iso(time.time() + 700), True)]
    def get(url, **kwargs):
        response = env.get(url, **kwargs)
        clock[0] += 100
        state_db.quota_patch_passive(env.key, {"fable_util": 1, "fable_reset": iso(time.time() + 1000)})
        return response
    from src.oauth import claude_reset
    monkeypatch.setattr(claude_reset.network, "get_sync", get)
    env.control.refresh_usage_now(env.ctx, env.key)
    assert state_db.quota_load(env.key)["fable_util"] == 1
    assert not cooldown.is_blocked(f"oauth:{env.key}", "claude-fable-5.1")


def test_inactive_zero_does_not_clear_live_fable_cooldown(env, monkeypatch):
    monkeypatch.setattr(cooldown, "_entries", {})
    env.usage["limits"] = [scoped(100, iso(time.time() + 700), True)]
    account = om.get_account(env.key)
    om._evaluate_claude_fable_pool(env.key, account, env.usage, threshold=95, fresh=True)
    env.usage["limits"][0].update(is_active=False, percent=0)
    env.control.refresh_usage_now(env.ctx, env.key)
    assert cooldown.is_blocked(f"oauth:{env.key}", "claude-fable-5.1")
    assert om.fable_display_from_quota_row(state_db.quota_load(env.key))[0] == 0


@pytest.mark.parametrize("with_progress", [False, True])
def test_manual_refresh_bypasses_short_cache(env, with_progress):
    env.usage["limits"] = [scoped(67, iso(time.time() + 100), True)]
    asyncio.run(om.fetch_usage_snapshot(env.key))
    env.usage["limits"][0]["percent"] = 0
    stages = []
    result = env.control.refresh_usage_now(
        env.ctx, env.key, on_stage=(lambda *args: stages.append(args)) if with_progress else None)
    assert "error" not in result
    assert len(env.gets) == 2
    assert result["usage"]["claude_usage_query"]["cached"] is False
    assert state_db.quota_load(env.key)["fable_util"] == 0


def test_due_refresh_reads_inactive_window_and_bypasses_old_query_cache(env, monkeypatch):
    now = time.time()
    monkeypatch.setattr(om, "_DUE_QUOTA_REFRESH_AT", {})
    env.usage["limits"] = [scoped(67, iso(now - 10))]
    env.control.refresh_usage_now(env.ctx, env.key)
    assert om.has_due_quota_window_reset(env.key, now_s=now)
    env.usage["limits"] = [scoped(0, iso(now + 700))]
    asyncio.run(om.refresh_due_quota_windows_once(now_s=now))
    assert len(env.gets) == 2
    assert om.fable_display_from_quota_row(state_db.quota_load(env.key))[0] == 0
    assert not om.has_due_quota_window_reset(env.key, now_s=now)


def test_due_refresh_still_throttles_unchanged_expired_window(env, monkeypatch):
    now = time.time()
    monkeypatch.setattr(om, "_DUE_QUOTA_REFRESH_AT", {})
    env.usage["limits"] = [scoped(67, iso(now - 10))]
    env.control.refresh_usage_now(env.ctx, env.key)
    asyncio.run(om.refresh_due_quota_windows_once(now_s=now))
    count = len(env.gets)
    result = asyncio.run(om.refresh_due_quota_windows_once(now_s=now + 10))
    assert result["reset@example.test"] == "throttled"
    assert len(env.gets) == count


def test_manual_refresh_respects_query_429_cooldown(env, monkeypatch):
    import httpx
    from src.oauth import claude_reset
    def fail(url, **kwargs):
        env.gets.append((url, kwargs))
        return httpx.Response(429, headers={"Retry-After": "120"}, request=httpx.Request("GET", url))
    monkeypatch.setattr(claude_reset.network, "get_sync", fail)
    assert "error" in env.control.refresh_usage_now(env.ctx, env.key)
    second = env.control.refresh_usage_now(env.ctx, env.key)
    assert isinstance(second["error"], queries.CoolingDown)
    assert len(env.gets) == 1


@pytest.mark.parametrize("missing_fable", [False, True])
def test_reset_recovers_account_but_preserves_unproven_fable_cooldown(env, monkeypatch, missing_fable):
    from src import config, scheduler
    from src.channel import registry
    monkeypatch.setattr(cooldown, "_entries", {})
    monkeypatch.setattr(config, "_reload_callbacks", [])
    registry.install_config_reload_hook()
    registry.rebuild_from_config()
    reset = iso(time.time() + 700)
    env.usage["seven_day"]["utilization"] = 100
    env.usage["limits"] = [scoped(100, reset, True)]
    state_db.quota_save(env.key, om.flatten_usage(env.usage))
    om._evaluate_claude_fable_pool(env.key, om.get_account(env.key), env.usage, threshold=95, fresh=True)
    om.set_disabled_by_quota(env.key, env.usage["seven_day"]["resets_at"])
    def effect():
        env.usage["seven_day"]["utilization"] = 0
        if missing_fable:
            env.usage.pop("limits")
        else:
            env.usage["limits"] = [scoped(0, iso(time.time() + 1000))]
    env.post_effect = effect
    result = execute(env)
    assert result["result"] == "reset"
    assert result["quota_action"]["action"] == "resumed"
    assert state_db.quota_load(env.key)["seven_day_util"] == 0
    assert om.get_account(env.key)["enabled"] is True
    assert cooldown.is_blocked(f"oauth:{env.key}", "claude-fable-5.1")
    assert scheduler._filter_candidates("claude-opus-5")[0]
    assert not scheduler._filter_candidates("claude-fable-5.1")[0]


def test_reset_saves_known_windows_even_if_account_recovery_is_unknown(env):
    env.usage["five_hour"]["utilization"] = 100
    env.usage["seven_day"]["utilization"] = 90
    state_db.quota_save(env.key, om.flatten_usage(env.usage))
    om.set_disabled_by_quota(env.key, env.usage["five_hour"]["resets_at"])
    def effect():
        env.usage.pop("five_hour")
        env.usage["seven_day"]["utilization"] = 0
    env.post_effect = effect
    result = execute(env)
    assert result["quota_action"]["action"] == "quota_unknown_keep_disabled"
    row = state_db.quota_load(env.key)
    assert row["five_hour_util"] == 100 and row["seven_day_util"] == 0
    assert om.get_account(env.key)["disabled_reason"] == "quota"


def test_concurrent_manual_refreshes_share_fresh_query(env, monkeypatch):
    import threading
    from concurrent.futures import Future, ThreadPoolExecutor
    from src.oauth import claude_reset
    entered, release, joined = threading.Event(), threading.Event(), threading.Event()
    class QueryFuture(Future):
        def result(self, *args, **kwargs):
            joined.set()
            return super().result(*args, **kwargs)
    monkeypatch.setattr(queries, "Future", QueryFuture)
    def get(url, **kwargs):
        entered.set()
        assert release.wait(5)
        return env.get(url, **kwargs)
    monkeypatch.setattr(claude_reset.network, "get_sync", get)
    with ThreadPoolExecutor(2) as pool:
        first = pool.submit(asyncio.run, env.control.backend.fetch_usage(env.key))
        assert entered.wait(5)
        second = pool.submit(asyncio.run, env.control.backend.fetch_usage(env.key))
        assert joined.wait(5)
        release.set()
        first_value, second_value = first.result(), second.result()
        assert first_value["five_hour"] == second_value["five_hour"]
        assert first_value["claude_usage_query"]["cached"] is False
        assert second_value["claude_usage_query"]["cached"] is True
    assert len(env.gets) == 1
