from __future__ import annotations

from src.oauth.openai import normalize_wham_usage


def test_wham_weekly_shape_remains_5h_and_7d():
    usage = normalize_wham_usage({
        "plan_type": "team",
        "rate_limit": {
            "primary_window": {
                "used_percent": 1,
                "limit_window_seconds": 5 * 3600,
                "reset_after_seconds": 3600,
            },
            "secondary_window": {
                "used_percent": 4,
                "limit_window_seconds": 7 * 86400,
                "reset_after_seconds": 7 * 86400,
            },
        },
        "credits": {},
    })

    assert usage["five_hour"]["utilization"] == 1.0
    assert usage["seven_day"]["utilization"] == 4.0
    assert usage["openai"]["thirty_day"] == {}


def test_wham_single_monthly_window_is_exposed_as_30d_not_7d():
    usage = normalize_wham_usage({
        "plan_type": "team",
        "rate_limit": {
            "primary_window": {
                "used_percent": 8,
                "limit_window_seconds": 2628000,
                "reset_after_seconds": 2628000,
            },
        },
        "credits": {},
    })

    assert usage["five_hour"] == {}
    assert usage["seven_day"] == {}
    assert usage["openai"]["thirty_day"]["utilization"] == 8.0
    assert usage["openai"]["thirty_day"]["window_seconds"] == 2628000


def test_wham_five_hour_plus_monthly_windows_stay_semantically_distinct():
    usage = normalize_wham_usage({
        "plan_type": "team",
        "rate_limit": {
            "primary_window": {
                "used_percent": 3,
                "limit_window_seconds": 5 * 3600,
                "reset_after_seconds": 3600,
            },
            "secondary_window": {
                "used_percent": 8,
                "limit_window_seconds": 43800 * 60,
                "reset_after_seconds": 43800 * 60,
            },
        },
        "credits": {},
    })

    assert usage["five_hour"]["utilization"] == 3.0
    assert usage["seven_day"] == {}
    assert usage["openai"]["thirty_day"]["utilization"] == 8.0
    assert usage["openai"]["thirty_day"]["window_seconds"] == 2628000


def test_wham_monthly_primary_plus_five_hour_secondary_is_order_independent():
    usage = normalize_wham_usage({
        "plan_type": "team",
        "rate_limit": {
            "primary_window": {
                "used_percent": 8,
                "limit_window_seconds": 43800 * 60,
                "reset_after_seconds": 43800 * 60,
            },
            "secondary_window": {
                "used_percent": 3,
                "limit_window_seconds": 5 * 3600,
                "reset_after_seconds": 3600,
            },
        },
        "credits": {},
    })

    assert usage["five_hour"]["utilization"] == 3.0
    assert usage["seven_day"] == {}
    assert usage["openai"]["thirty_day"]["utilization"] == 8.0


def test_full_wham_clears_stale_omitted_30d_and_hides_it_while_preserving_active_30d():
    import json
    from src import oauth_manager as om, state_db
    from src.oauth import openai as openai_provider
    from src.management_control.oauth import usage_sections

    state_db.init()
    key = "openai:prolite@example.invalid:ws-prolite"
    prolite_wham = openai_provider.normalize_wham_usage({
        "plan_type": "prolite",
        "rate_limit": {
            "allowed": True,
            "limit_reached": False,
            "primary_window": {
                "used_percent": 30,
                "limit_window_seconds": 7 * 86400,
                "reset_after_seconds": 360000,
            },
        },
        "credits": {},
    })
    stale_row = {
        "fetched_at": state_db.now_ms(),
        "five_hour_util": 0.0,
        "five_hour_reset": "2026-11-12T06:02:46Z",
        "seven_day_util": 30.0,
        "seven_day_reset": prolite_wham["seven_day"]["resets_at"],
        "thirty_day_util": 0.0,
        "thirty_day_reset": "2026-11-17T10:07:48Z",
        "raw_data": json.dumps(prolite_wham),
    }

    # Even before the next quota_save, display must hide omitted stale 30d/5h zombie windows.
    section = usage_sections._windows("openai", stale_row, backend=None)
    assert [it["label"] for it in section["items"]] == ["7 天"]

    # On quota_save with a full WHAM payload omitting 30d/5h, stale columns are cleared.
    state_db.quota_save(key, stale_row, email="prolite@example.invalid")
    state_db.quota_save(key, om.flatten_usage(prolite_wham), email="prolite@example.invalid")
    saved = state_db.quota_load(key)
    assert saved["seven_day_util"] == 30.0
    assert saved["thirty_day_util"] is None and saved["thirty_day_reset"] is None
    assert saved["five_hour_util"] is None and saved["five_hour_reset"] is None

    # Expired non-zero 30d window is also cleared once its reset time has passed.
    state_db.quota_save(key, {
        **om.flatten_usage(prolite_wham),
        "thirty_day_util": 55.0,
        "thirty_day_reset": "2020-01-01T00:00:00Z",
    }, email="prolite@example.invalid")
    state_db.quota_save(key, om.flatten_usage(prolite_wham), email="prolite@example.invalid")
    saved_after_expired = state_db.quota_load(key)
    assert saved_after_expired["thirty_day_util"] is None

    # Unexpired non-zero 30d window MUST stay preserved & visible against partial omitted reads.
    state_db.quota_save(key, {
        **om.flatten_usage(prolite_wham),
        "thirty_day_util": 99.0,
        "thirty_day_reset": "2099-02-01T00:00:00Z",
    }, email="prolite@example.invalid")
    state_db.quota_save(key, om.flatten_usage(prolite_wham), email="prolite@example.invalid")
    active = state_db.quota_load(key)
    assert active["thirty_day_util"] == 99.0
    assert active["thirty_day_reset"] == "2099-02-01T00:00:00Z"
    active_section = usage_sections._windows("openai", active, backend=None)
    assert [it["label"] for it in active_section["items"]] == ["7 天", "30 天"]
