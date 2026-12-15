"""The same downstream key across real HTTP ingress, state snapshots and management."""
from __future__ import annotations

import asyncio
import uuid

import httpx
import pytest

from src import apikey_guard as guard, apikey_guard_notify, state_db
from src.state_store import StateStore
from src.tests.test_codex_request_context import _body, _events, _prepare
from src.tests.test_openai_responses_ws import (
    FakeOAuthHttpWs, _import_modules, _isolate_ws_config, _retry_chain,
)

pytestmark = pytest.mark.asyncio
KEY = 'ws-key'


@pytest.fixture
def env(m, tmp_path, monkeypatch):
    cfg, channel = _prepare(m, monkeypatch, 'ws', 'none')
    cfg['apiKeys'][KEY]['allowedProtocols'] = []
    cfg['apiKeys']['another'] = {'key': 'sk-other'}
    cfg['apiKeyGuard'] = {}
    now, events = [1_800_000_000_100], []
    monkeypatch.setattr(state_db, 'now_ms', lambda: now[0])
    monkeypatch.setattr(guard, '_guard', None)
    store = None

    def reopen():
        nonlocal store
        if store is not None:
            store.close()
        store = StateStore(str(tmp_path / 'temp.json'), str(tmp_path / 'guard.json'))
        store.start()
        monkeypatch.setattr(state_db, '_store', store)

    async def notice(key, event, details):
        events.append((key, event, details))

    reopen()
    monkeypatch.setattr(apikey_guard_notify, 'notify', notice)
    try:
        yield cfg, now, events, reopen, channel
    finally:
        store.close()


def api():
    import server
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app),
                             base_url='http://test', headers={'Authorization': 'Bearer sk-ws'})


async def test_stages_restart_old_confirmation_and_clear(env, tmp_path):
    cfg, now, events, reopen, _ = env
    for level, minutes in enumerate((5, 30, 120, None), 1):
        assert not guard.status(KEY)
        await asyncio.gather(*(guard.failure(KEY, 'parameter', 'sk-private-model') for _ in range(16)))
        row = guard.status(KEY)
        assert row['level'] == level and row['count'] == 10 and row['rule'] == 'continuous'
        assert 'sk-private' not in (tmp_path / 'guard.json').read_text()
        assert not guard.status('another')
        reopen()
        assert row == guard.status(KEY)
        assert not guard.clear(KEY, 'stale')
        await guard.success(KEY)
        await guard.failure(KEY, 'format')
        assert len(events) == 2 * level
        assert events[-2][1] == 'warning'
        if minutes:
            assert events[-1][1] == 'suspended'
            assert row['until'] == now[0] + 60_000 * minutes
            assert guard.restriction(KEY).retry_after == minutes * 60
            now[0] = row['until'] - 1
            assert guard.restriction(KEY).retry_after == 1
            now[0] += 1
        else:
            assert events[-1][1] == 'permanent'
            now[0] += 10 * 86_400_000
            block = guard.restriction(KEY)
            assert block.status == 403 and '联系管理员' in block.message and '解禁时间' not in block.message
            assert guard.clear(KEY, row['id'])
            reopen()
            assert not guard.status(KEY)
    for _ in range(10):
        await guard.failure(KEY, 'format')
    assert guard.status(KEY)['level'] == 1


@pytest.mark.parametrize('extra, expected', [(0, 'suspended'), (1, 'warning')])
async def test_exact_ratio_and_warning_coalescing(env, extra, expected):
    cfg, now, events, *_ = env
    for _ in range(extra):
        await guard.failure(KEY, 'parameter', 'other')
    for _ in range(20):
        await guard.success(KEY)
        await guard.failure(KEY, 'reasoning', 'my-model')
    (key, event, row), = events
    assert (key, event, row['count'], row['total']) == (KEY, expected, 20, 40 + extra)
    assert bool(guard.status(KEY)) == (not extra)
    for _ in range(4):
        await guard.success(KEY)
    await guard.failure(KEY, 'reasoning', 'my-model')
    assert len(events) == 1
    now[0] += 300_000
    await guard.failure(KEY, 'reasoning', 'my-model')
    assert not guard.status(KEY) and len(events) == 1


async def test_reset_live_edits_consecutive_boundary_and_overlapping_rules(env):
    cfg, now, events, *_ = env
    rules = cfg['apiKeyGuard']
    rules.update(warn=1, stop=2, hits=3, stages=[2])
    await guard.failure(KEY, 'format')
    now[0] += 60_000
    await guard.failure(KEY, 'format')
    assert not guard.status(KEY)
    await guard.failure(KEY, 'format')
    assert [e for _, e, _ in events] == ['warning', 'warning', 'suspended']
    row = guard.status(KEY)
    rules.update(enabled=False, stages=[1])
    await guard.failure('another', 'format')
    assert guard.status(KEY) == row and row['until'] == now[0] + 120_000
    now[0] += 24 * 3_600_000
    for _ in range(5):
        await guard.failure(KEY, 'parameter')
    assert not guard.status(KEY)
    rules['enabled'] = True
    await guard.failure(KEY, 'parameter')
    await guard.failure(KEY, 'parameter')
    assert guard.restriction(KEY).retry_after == 60
    guard.forget(KEY)
    assert not guard.status(KEY)


async def test_http_whole_key_permanent_and_admin_release(env, tmp_path):
    from src.tests.test_management_apikey_api import build_app, session_headers
    cfg, now, events, *_ = env
    cfg['apiKeyGuard'].update(warn=1, stop=2, stages=[1])
    async with api() as client:
        assert (await client.post('/v1/messages', content=b'{')).status_code == 400
        assert (await client.get('/v1/models')).status_code == 200
        assert (await client.post('/v1/chat/completions', json={'model': 'forbidden'})).status_code == 403
        row = guard.status(KEY)
        for path in ('/v1/messages', '/v1/chat/completions', '/v1/responses', '/v1/images/edits', '/v1/videos'):
            reply = await client.post(path, json={})
            assert reply.status_code == 429 and reply.headers['retry-after'] == '60'
            assert '北京时间' in reply.text and '模型的调用权限' in reply.text
        assert (await client.get('/v1/models')).status_code == 429
        assert (await client.get('/v1/models', headers={'Authorization': 'Bearer sk-other'})).status_code == 200
        assert (await client.get('/v1/models', headers={'Authorization': 'Bearer bad'})).status_code == 401
        assert guard.status(KEY) == row
        now[0] = row['until']
        for _ in range(2):
            assert (await client.post('/v1/responses', json=[])).status_code == 400
        reply = await client.post('/v1/responses', json={})
        assert reply.status_code == 403 and '请联系管理员' in reply.text and 'retry-after' not in reply.headers
        app, runtime, *_ = build_app(tmp_path, initial_config=cfg)
        root = '/api/management/v1/api-keys/' + KEY
        try:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test',
                                         headers=session_headers(runtime)) as admin:
                detail = (await admin.get(root)).json()['data']
                headers = {'If-Match': detail['revision']}
                path = root + '/actions/clear-protection'
                stale = await admin.post(path, headers=headers, json={'restrictionId': row['id']})
                assert stale.status_code == 409 and guard.status(KEY)['permanent']
                result = await admin.post(path, headers=headers, json={'restrictionId': detail['protection']['id']})
                assert result.status_code == 200 and not guard.status(KEY)
            assert (await client.get('/v1/models')).status_code == 200
        finally:
            runtime.close()


@pytest.mark.parametrize('unified', [False, True])
async def test_request_reasoning_errors_keep_original_log_and_status(env, m, monkeypatch, unified):
    from src.tests.test_reasoning_routing import LEVELS, install
    cfg, _, events, *_ = env
    cfg['apiKeys'][KEY]['allowedModels'] = []
    cfg['apiKeyGuard'].update(warn=1, stop=2)
    install(monkeypatch, unified, api=[('proxy', 'openai-responses', LEVELS)])
    async with api() as client:
        for path, fields in [('/v1/responses', {'input': 'hi', 'reasoning': {'effort': 'none'}}),
                             ('/v1/chat/completions', {'messages': [], 'reasoning_effort': 'none'})]:
            result = await client.post(path, json={'model': 'm-1', **fields})
            assert result.status_code == 400 and 'none' in result.text
        assert '推理设置' in guard.status(KEY)['reason']
        assert [e[1] for e in events] == ['warning', 'suspended']
        rows = m['log_db']._get_conn().execute('SELECT status,http_status FROM request_log ORDER BY id DESC LIMIT 2')
        assert [tuple(row) for row in rows] == [('error', 400), ('error', 400)]


async def test_unknown_model_but_not_disabled_source(env, m):
    cfg, _, events, *_ = env
    cfg['apiKeys'][KEY]['allowedModels'] = []
    cfg['apiKeyGuard'].update(warn=1, stop=2)
    cfg['modelCenter'] = {'disabledModels': ['test-model']}
    async with api() as client:
        denied = await client.post('/v1/responses', json={'model': 'test-model', 'input': 'hi'})
        assert denied.status_code >= 400 and not events
        unknown = await client.post('/v1/responses', json={'model': 'not-real', 'input': 'hi'})
        assert unknown.status_code == 404 and '模型不存在' in events[0][2]['reason']
        assert not guard.status(KEY)


@pytest.mark.parametrize('finish', ['completed', 'failed'])
async def test_http_stream_requires_successful_terminal(env, m, monkeypatch, finish):
    cfg, _, notices, *_ = env
    cfg['apiKeyGuard'].update(warn=1, stop=2)
    events = _events()
    if finish == 'failed':
        events[-1] = {'type': 'response.failed', 'response': {
            'id': 'resp_context', 'status': 'failed',
            'error': {'code': 'invalid_request_error', 'message': 'upstream rejected'}}}

    async def connect(*args, **kwargs):
        return FakeOAuthHttpWs(events)

    monkeypatch.setattr(m['failover'], '_connect_oauth_responses_ws', connect)
    async with api() as client:
        assert (await client.post('/v1/responses', json={})).status_code == 400
        result = await client.post('/v1/responses', json=_body(uuid.uuid4().hex, stream=True))
        assert not guard.status(KEY)
        if finish == 'completed':
            assert 'response.completed' in result.text and result.status_code == 200
        else:
            assert 'response.failed' in result.text or result.status_code >= 400
        assert (await client.post('/v1/responses', json={})).status_code == 400
        assert bool(guard.status(KEY)) == (finish == 'failed')


@pytest.mark.parametrize('queue', ['key', 'codex'])
async def test_already_waiting_when_key_suspended(env, m, monkeypatch, queue):
    from src.openai import codex_identity
    cfg, _, events, _, ch = env
    cfg['apiKeyGuard'].update(warn=1, stop=2)
    cfg['apiKeyConcurrency'] = {'enabled': True, 'defaultMaxConcurrent': 1, 'defaultMaxQueue': 1}
    body = _body(uuid.uuid4().hex, stream=True)
    calls = []
    limiter = m['apikey_limiter']
    busy = {**body, '_api_key_name': KEY, '_client_body_fields': sorted(body),
            '_codex_turn_serialization_required': True}

    async def connect(*args, **kwargs):
        calls.append(True)
        return FakeOAuthHttpWs(_events())

    monkeypatch.setattr(m['failover'], '_connect_oauth_responses_ws', connect)
    async with api() as client:
        if queue == 'key':
            lease = await limiter.acquire(KEY)
            waiting = lambda: limiter.key_snapshot(KEY)['waiting'] == 1
        else:
            await ch.build_upstream_request(busy, 'test-model', ingress_protocol='responses')
            waiting = lambda: any(e.users == 2 for e in codex_identity._THREAD_LOCKS.values())
        task = asyncio.create_task(client.post('/v1/responses', json=body))
        try:
            async with asyncio.timeout(5):
                while not waiting():
                    assert not task.done() and not calls
                    await asyncio.sleep(.005)
                for _ in range(2):
                    await guard.failure(KEY, 'format')
        finally:
            if queue == 'key':
                await lease.release()
            else:
                codex_identity.release_request_turn_serialization(busy)
        reply = await asyncio.wait_for(task, 3)
        assert reply.status_code == 429 and '北京时间' in reply.text
        assert not calls and not codex_identity.active_thread_turn_queue_count()
        assert limiter.key_snapshot(KEY)['in_flight'] == 0
        assert len(events) == 2
        if queue == 'codex':
            req_id, status = m['log_db']._get_conn().execute('SELECT request_id,http_status FROM request_log ORDER BY id DESC LIMIT 1').fetchone()
            attempt, = _retry_chain(m, req_id)
            assert status == 429 and attempt['dispatched_at'] is None


@pytest.mark.parametrize('path', ['/v1/messages', '/v1/responses', '/v1/chat/completions'])
async def test_missing_target_of_configured_alias_is_not_the_callers_fault(env, path):
    cfg, _, events, *_ = env
    cfg['apiKeys'][KEY]['allowedModels'] = []
    cfg['apiKeyGuard'].update(warn=1, stop=2)
    cfg['modelMapping'] = {'global': {'alias': 'retired-model'}}
    async with api() as client:
        response = await client.post(path, json={'model': 'alias', 'messages': []})
        assert response.status_code == 404 and 'retired-model' in response.text
        assert not events
        direct = {'model': 'retired-model', 'messages': [], '_parrot_model_alias': 'alias',
                  '_parrot_model_alias_target': 'retired-model'}
        assert (await client.post(path, json=direct)).status_code == 404
        assert len(events) == 1 and events[0][1] == 'warning'
