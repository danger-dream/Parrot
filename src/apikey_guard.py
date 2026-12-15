"""Downstream API key protection. Only explicit ingress decisions are chargeable."""
from __future__ import annotations

import asyncio
import contextvars
import hashlib
import logging
import threading
import uuid
from collections import Counter, deque
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from . import config, errors, state_db

_log = logging.getLogger(__name__)
_DOMAIN = 'api_key_restrictions'
_BEIJING = timezone(timedelta(hours=8))
_REASONS = {
    'format': '请求格式错误',
    'parameter': '请求参数错误',
    'unknown_model': '请求的模型不存在',
    'forbidden_model': '没有该模型的调用权限',
    'reasoning': '模型不支持所选的推理设置',
}


@dataclass(slots=True)
class Outcome:
    kind: str = ''
    model: str = ''
    request_id: str = ''
    completed: bool = False


_current: contextvars.ContextVar[Outcome | None] = contextvars.ContextVar('key_guard_outcome', default=None)


@contextmanager
def observation():
    outcome = Outcome()
    token = _current.set(outcome)
    try:
        yield outcome
    finally:
        _current.reset(token)


def mark_error(kind: str, model: str = '') -> None:
    outcome = _current.get()
    if outcome is not None and kind in _REASONS and not outcome.kind:
        outcome.kind, outcome.model = kind, model


def bind_request(request_id: str) -> None:
    outcome = _current.get()
    if outcome is not None and not outcome.request_id:
        outcome.request_id = request_id


def mark_completed(request_id: str) -> None:
    outcome = _current.get()
    if outcome is not None and outcome.request_id == request_id:
        outcome.completed = True


@dataclass(frozen=True, slots=True)
class Block:
    status: int
    message: str
    retry_after: int | None = None

    @property
    def headers(self) -> dict[str, str]:
        if self.retry_after is None:
            return dict(errors.NO_RETRY_HEADERS)
        return {'Retry-After': str(self.retry_after)}

    @property
    def code(self) -> str:
        return 'api_key_suspended' if self.status == 429 else 'api_key_disabled'


def http_response(block: Block, *, anthropic: bool = False):
    writer = errors.json_error_response if anthropic else errors.json_error_openai
    types = errors.ErrType if anthropic else errors.ErrTypeOpenAI
    return writer(block.status, types.RATE_LIMIT if block.status == 429 else types.PERMISSION,
                  block.message, code=block.code, headers=block.headers)


@dataclass(slots=True)
class _Window:
    run: deque = field(default_factory=deque)
    recent: deque = field(default_factory=deque)
    counts: Counter = field(default_factory=Counter)
    warned: dict = field(default_factory=dict)
    run_warning: int = 0

    def record(self, now: int, rules: dict, kind: str, model: str):
        cutoff = now - rules['window'] * 60_000
        while self.recent and self.recent[0][0] <= cutoff:
            _, expired = self.recent.popleft()
            if expired is not None:
                self.counts[expired] -= 1
                if not self.counts[expired]:
                    del self.counts[expired]
                    self.warned.pop(expired, None)

        # Never retain arbitrary request fields or reflect a user-provided model in a message.
        group = None
        if kind:
            name = model.strip() if isinstance(model, str) else ''
            group = kind, hashlib.sha256(name.encode('utf-8', 'replace')).digest()
        self.recent.append((now, group))
        if group is None:
            self.run.clear()
            return None

        self.counts[group] += 1
        self.run.append(now)
        span = rules['span'] * 60_000
        while self.run and self.run[0] <= now - span:
            self.run.popleft()
        consecutive = len(self.run)
        hits, total = self.counts[group], len(self.recent)
        repeated = hits >= rules['hits']
        stop_run = consecutive >= rules['stop']
        stop_repeat = repeated and hits * 100 >= rules['percent'] * total
        warn_run = consecutive >= rules['warn'] and now >= self.run_warning
        warn_repeat = repeated and (group not in self.warned or self.warned[group] <= cutoff)
        if not (stop_run or stop_repeat or warn_run or warn_repeat):
            return None
        if warn_run:
            self.run_warning = now + span
        if warn_repeat:
            self.warned[group] = now
        if stop_run or (warn_run and not stop_repeat):
            reason = f"{rules['span']} 分钟内连续 {consecutive} 次请求出错，最近一次：{_REASONS[kind]}"
            return 'continuous', consecutive, consecutive, reason, stop_run
        reason = f"{rules['window']} 分钟内共 {total} 次请求，其中 {hits} 次出现同一错误：{_REASONS[kind]}"
        return 'repeated', hits, total, reason, stop_repeat


class _Guard:
    def __init__(self, store):
        self.store = store
        self.records = store.items(_DOMAIN)
        self.windows: dict[str, _Window] = {}
        self.lock = threading.Lock()
        self.install = threading.Lock()
        self.policy = None

    def active(self, key: str, now: int) -> dict | None:
        row = self.records.get(key)
        if row and (row['permanent'] or now < row['until']):
            return row.copy()
        return None

    def observe(self, key: str, kind: str, model: str, rules: dict):
        with self.lock:
            if self.policy != rules:
                self.windows.clear()
                self.policy = rules
            now = state_db.now_ms()
            if not rules['enabled'] or self.active(key, now):
                return None
            if key not in self.windows:
                self.windows[key] = _Window()
            decision = self.windows[key].record(now, rules, kind, model)
            if decision is None:
                return None
            rule, count, total, reason, stop = decision
            row = dict(id=uuid.uuid4().hex, level=0, permanent=False, reason=reason,
                       triggeredAt=now, until=None, rule=rule, count=count, total=total)
            if not stop:
                return 'warning', row
            previous = self.records.get(key)
            level = 1
            if previous and now - previous['triggeredAt'] < rules['reset'] * 3_600_000:
                level += previous['level']
            permanent = level > len(rules['stages'])
            until = None if permanent else now + rules['stages'][level-1] * 60_000
            row.update(level=level, permanent=permanent, until=until)
            self.records[key] = row
            del self.windows[key]
            return ('permanent' if permanent else 'suspended'), row

    def persist(self, key: str, row: dict) -> None:
        # Admission sees the block immediately. Disk sync never holds the request-path lock.
        with self.install:
            with self.lock:
                if self.records.get(key) is not row:
                    return
            self.store._mutate(_DOMAIN, lambda rows: rows.__setitem__(key, row), strict=True)

    def remove(self, key: str, expected: str | None) -> bool:
        with self.install:
            with self.lock:
                row = self.records.get(key)
                if expected is not None and (not self.active(key, state_db.now_ms()) or row['id'] != expected):
                    return False
                if row is None:
                    self.windows.pop(key, None)
                    return False
            self.store._mutate(_DOMAIN, lambda rows: rows.pop(key, None), strict=True)
            with self.lock:
                if self.records.get(key) is not row:
                    return False
                del self.records[key]
                self.windows.pop(key, None)
                return True


_guard: _Guard | None = None
_init_lock = threading.Lock()


def _runtime() -> _Guard | None:
    global _guard
    try:
        store = state_db.get_store()
    except RuntimeError:
        return None
    with _init_lock:
        if _guard is None or _guard.store is not store:
            _guard = _Guard(store)
        return _guard


def status(key_name: str) -> dict | None:
    guard = _runtime()
    if guard is None:
        return None
    with guard.lock:
        return guard.active(key_name, state_db.now_ms())


def restriction(key_name: str) -> Block | None:
    row = status(key_name)
    if not row:
        return None
    reason = row['reason']
    if row['permanent']:
        return Block(403, f'此 API Key 已永久禁用。原因：多次触发异常请求保护，最近一次为{reason}。如需再次使用，请联系管理员。')
    remaining = row['until'] - state_db.now_ms()
    if remaining <= 0:
        return None
    until = datetime.fromtimestamp((row['until'] + 999) // 1000, _BEIJING)
    return Block(429, f'此 API Key 已暂停使用。原因：{reason}。解禁时间：{until:%Y-%m-%d %H:%M:%S}（北京时间）。',
                 (remaining + 999) // 1000)


def clear(key_name: str, restriction_id: str) -> bool:
    guard = _runtime()
    return bool(guard and restriction_id and guard.remove(key_name, restriction_id))


def forget(key_name: str) -> None:
    guard = _runtime()
    if guard is not None:
        guard.remove(key_name, None)


async def _record(key_name: str, kind: str, model: str) -> None:
    if not key_name:
        return
    guard = _runtime()
    if guard is None:
        return
    from . import apikey_guard_settings
    decision = guard.observe(key_name, kind, model, apikey_guard_settings.read(config.get()))
    if decision is None:
        return
    event, row = decision
    if event != 'warning':
        try:
            await asyncio.to_thread(guard.persist, key_name, row)
        except Exception:
            _log.exception('Could not persist API key restriction %s; still enforcing in memory', row['id'])
    try:
        from . import apikey_guard_notify
        await apikey_guard_notify.notify(key_name, event, row.copy())
    except Exception:
        _log.exception('Could not publish API key protection event %s', row['id'])


async def failure(key_name: str, kind: str, model: str = '') -> None:
    if kind in _REASONS:
        await _record(key_name, kind, model)


async def success(key_name: str) -> None:
    await _record(key_name, '', '')
