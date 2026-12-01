"""Admission and retry timing for automatic account quota checks (no I/O)."""
from __future__ import annotations

from dataclasses import dataclass
import math
import threading

GRACE_SECONDS = 5.0
BACKOFF_SECONDS = (60.0, 120.0, 300.0, 600.0, 1800.0)
IDLE_RECHECK_SECONDS = 1800.0
ACCOUNT_WINDOWS = ("five_hour", "seven_day", "thirty_day", "sonnet", "opus")


@dataclass
class _Timer:
    in_flight: bool = False
    failures: int = 0
    retry_at: float = 0.0
    idle_since: float | None = None
    next_reset: float | None = None
    account_deadline: str | None = None


_timers: dict[str, _Timer] = {}
_lock = threading.Lock()


def _timestamp(value) -> float | None:
    from .. import oauth_manager as manager
    parsed = manager._parse_iso(value) if isinstance(value, str) else None
    return parsed.timestamp() if parsed is not None else None


def latest_reset(row: dict | None, threshold: float, *, after: float | None = None,
                 changed_since: dict | None = None) -> float | None:
    """Latest qualifying reset, optionally excluding windows unchanged by a check."""
    resets = []
    for window in ACCOUNT_WINDOWS:
        util_key, reset_key = f"{window}_util", f"{window}_reset"
        util = (row or {}).get(util_key)
        if type(util) not in (int, float) or not math.isfinite(util) or util < threshold:
            continue
        reset = _timestamp((row or {}).get(reset_key))
        if changed_since is not None and _timestamp(changed_since.get(reset_key)) == reset:
            continue
        if reset is not None and (after is None or reset > after):
            resets.append(reset)
    return max(resets, default=None)


def resume_at(account: dict, row: dict | None, threshold: float) -> float | None:
    """Recorded end of an account pause, if known. AG group data is display-only."""
    if account.get("enabled", True) is not False or account.get("disabled_reason") != "quota":
        return None
    until = _timestamp(account.get("disabled_until"))
    from .. import oauth_manager as manager
    if until is not None or manager.provider_of(account) == "antigravity":
        return until
    return latest_reset(row, threshold)


def followup_reset(state_key: str, account_deadline: str | None) -> float | None:
    with _lock:
        timer = _timers.get(state_key)
        if timer and timer.account_deadline == account_deadline:
            return timer.next_reset
        return None


def observe_pause(state_key: str, *, active: bool, account_paused: bool, monitoring: bool) -> None:
    with _lock:
        timer = _timers.get(state_key)
        if timer is not None:
            if not active or monitoring:
                timer.idle_since = None
            if not account_paused:
                timer.next_reset = None


def claim(state_key: str, last_attempts: dict[str, float], now: float, *, minimum: float = 0,
          idle: bool = False, reset_at: float | None = None, wall_now: float, record_poll: bool = True) -> bool:
    """Atomically admit one attempt across the monitor, due scan and access loops.

    Elapsed-time gates use a monotonic clock. Provider reset times use wall time.
    An idle pause waits a full interval regardless of prior healthy observations.
    """
    with _lock:
        timer = _timers.setdefault(state_key, _Timer())
        if idle and timer.idle_since is None:
            timer.idle_since = now
        if timer.in_flight or now < timer.retry_at:
            return False
        if reset_at is not None:
            if wall_now < reset_at + GRACE_SECONDS:
                return False
        elif idle and now - max(timer.idle_since, last_attempts.get(state_key, float("-inf"))) < IDLE_RECHECK_SECONDS:
            return False
        if now - last_attempts.get(state_key, float("-inf")) < minimum:
            return False
        if record_poll:
            last_attempts[state_key] = now
        timer.in_flight = True
        return True


def complete(state_key: str, now: float, *, retry: bool = False, retry_after: float = 0.0,
             next_reset: float | None = None, account_deadline: str | None = None,
             cancelled: bool = False) -> None:
    """Start backoff at actual completion, not at selection or dispatch."""
    with _lock:
        timer = _timers[state_key]
        timer.in_flight = False
        if cancelled:
            return
        if retry:
            delay = BACKOFF_SECONDS[min(timer.failures, len(BACKOFF_SECONDS) - 1)]
            timer.failures += 1
            timer.retry_at = now + max(delay, retry_after)
            if next_reset is not None:
                timer.next_reset, timer.account_deadline = next_reset, account_deadline
        else:
            timer.failures = 0
            timer.retry_at = 0.0
            timer.next_reset, timer.account_deadline = next_reset, account_deadline


def keep(state_keys: set[str], last_attempts: dict[str, float]) -> None:
    with _lock:
        for state_key in (set(_timers) | set(last_attempts)) - state_keys:
            timer = _timers.get(state_key)
            if timer is None or not timer.in_flight:
                _timers.pop(state_key, None)
                last_attempts.pop(state_key, None)
