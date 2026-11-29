"""Merge Claude window observations without mixing sources or periods."""
from __future__ import annotations

from datetime import datetime, timezone

WINDOWS = ("five_hour", "seven_day", "sonnet", "opus", "fable")


def reset_time(value):
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return (parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)).timestamp()
    except (TypeError, ValueError, OverflowError):
        return None


def observations(row):
    value = row.get("claude_window_observations")
    return dict(value) if isinstance(value, dict) else {}


def _previous(row, clocks, window):
    clock = clocks.get(window)
    if isinstance(clock, dict):
        return int(clock.get("at") or 0), clock.get("source")
    # Old caches did not record which window a passive sample updated.
    return max(int(row.get("fetched_at") or 0),
               int(row.get("last_passive_update_at") or 0)), None


def merge_active(row, updates, data):
    observed = int(data.get("claude_observed_at") or data.get("fetched_at") or 0)
    clocks = observations(row)
    for window in WINDOWS:
        util, reset = f"{window}_util", f"{window}_reset"
        previous_at, source = _previous(row, clocks, window)
        if observed < previous_at or (observed == previous_at and source == "passive"):
            updates.pop(util, None)
            updates.pop(reset, None)
            continue
        inactive = window == "fable" and data.get("fable_inactive") is True
        deadline = reset_time(row.get(reset))
        expired = window == "fable" and deadline is not None and deadline * 1000 <= observed
        if data.get(util) is not None:
            clocks[window] = {"at": observed, "source": "active"}
        elif inactive or expired:
            updates[util] = updates[reset] = None
            clocks[window] = {"at": observed, "source": "active"}
    row["claude_window_observations"] = clocks


def merge_passive(row, patch, observed):
    clocks = observations(row)
    for window in ("five_hour", "seven_day", "fable"):
        util, reset = f"{window}_util", f"{window}_reset"
        if util not in patch and reset not in patch:
            continue
        previous_at, _ = _previous(row, clocks, window)
        if observed < previous_at:
            continue
        old_reset, new_reset = reset_time(row.get(reset)), reset_time(patch.get(reset))
        if window == "fable" and reset in patch and new_reset != old_reset and util not in patch:
            row[util] = None
        if window == "fable" and util in patch and reset not in patch and old_reset is not None and old_reset * 1000 <= observed:
            row[reset] = None
        for field in (util, reset):
            if field in patch:
                row[field] = patch[field]
        clocks[window] = {"at": observed, "source": "passive"}
    row["claude_window_observations"] = clocks
