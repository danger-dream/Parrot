"""When to check a quota pause again; this module never makes upstream requests.

A check becomes due shortly after the recorded reset. A check that does not end
the pause waits for the next known reset or backs off, so an exhausted or
failing account never turns into a fixed-interval query loop.
"""
from __future__ import annotations

from dataclasses import dataclass
import math

GRACE_SECONDS = 5.0
BACKOFF_SECONDS = (60.0, 120.0, 300.0, 600.0, 1800.0)
ACCOUNT_WINDOWS = ("five_hour", "seven_day", "thirty_day", "sonnet", "opus")


@dataclass
class _Timer:
    target: float
    next_at: float
    failures: int = 0


_timers: dict[str, _Timer] = {}


def _timestamp(value) -> float | None:
    from .. import oauth_manager as manager
    parsed = manager._parse_iso(value) if isinstance(value, str) else None
    return parsed.timestamp() if parsed is not None else None


def latest_reset(row: dict | None, threshold: float, *, after: float | None = None) -> float | None:
    """Latest reset among cached account windows at or over the pause threshold."""
    resets = []
    for window in ACCOUNT_WINDOWS:
        util = (row or {}).get(f"{window}_util")
        if type(util) not in (int, float) or not math.isfinite(util) or util < threshold:
            continue
        reset = _timestamp((row or {}).get(f"{window}_reset"))
        if reset is not None and (after is None or reset > after):
            resets.append(reset)
    return max(resets, default=None)


def resume_at(account: dict, row: dict | None, threshold: float) -> float | None:
    """Recorded end of an account-level quota pause, if one is known."""
    if account.get("enabled", True) is not False or account.get("disabled_reason") != "quota":
        return None
    until = _timestamp(account.get("disabled_until"))
    return until if until is not None else latest_reset(row, threshold)


def due(state_key: str, target: float, now: float) -> bool:
    timer = _timers.get(state_key)
    if timer is None or timer.target != target:
        timer = _timers[state_key] = _Timer(target, target + GRACE_SECONDS)
    return now >= timer.next_at


def attempted(state_key: str, now: float, *, next_reset: float | None = None,
              retry_at: float | None = None) -> None:
    """Schedule the next check after one that did not end the pause."""
    timer = _timers.get(state_key)
    if timer is None:
        return
    if next_reset is not None and next_reset > now:
        timer.next_at, timer.failures = next_reset + GRACE_SECONDS, 0
        return
    delay = BACKOFF_SECONDS[min(timer.failures, len(BACKOFF_SECONDS) - 1)]
    timer.failures += 1
    timer.next_at = max(now + delay, retry_at or 0.0)


def finished(state_key: str) -> None:
    _timers.pop(state_key, None)


def keep(state_keys: set[str]) -> None:
    for state_key in set(_timers) - state_keys:
        _timers.pop(state_key, None)
