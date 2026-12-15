"""Authenticated MCP ingress, independent tool accounting and HTTP interoperability."""
import asyncio
from unittest.mock import AsyncMock, call

import httpx
import mcp_types
import pytest
from starlette.responses import JSONResponse

from src.tests.test_mcp_regressions import HEADERS, app_server, context, reset, rpc
from src import apikey_guard, apikey_guard_notify, apikey_limiter, config, log_db, search_service, state_db
from src.mcp import catalog, server as ms
from src.openai import images_openai_compat as images, images_runtime
from src.xai import imagine


LIST = {'jsonrpc': '2.0', 'id': 1, 'method': 'tools/list'}


@pytest.fixture(autouse=True)
def guard(reset, monkeypatch):
    state_db.init()
    apikey_guard.forget('audit')
    monkeypatch.setattr(apikey_guard_notify, 'notify', AsyncMock())
    config.update(lambda cfg: cfg.update({
        'apiKeyGuard': {'warn': 1, 'stop': 2, 'stages': [5]},
        'image_models': {'openai': ['audit-image', 'offline']},
        'video_models': {'xai': ['audit-video']},
    }))
    monkeypatch.setattr(catalog, 'image_sources', lambda: ['audit-image'])
    monkeypatch.setattr(catalog, 'video_sources', lambda: ['audit-video'])
    yield
    apikey_guard.forget('audit')


def tool(name, **arguments):
    return ms.on_call_tool(context(), mcp_types.CallToolRequestParams(name=name, arguments=arguments))


@pytest.mark.asyncio
async def test_shared_threshold_original_error_then_http_rejection(monkeypatch):
    import server as root

    app, server = app_server()
    app.add_middleware(root._DrainHttpMiddleware)
    app.post('/v1/images/generations')(images.handle_generations)
    poll = AsyncMock(return_value=JSONResponse({'status': 'pending'}))
    monkeypatch.setattr(imagine, 'handle_video_result', poll)
    async with server.session_manager.run(), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url='https://audit.invalid', headers=HEADERS,
    ) as client:
        # One image call enters the HTTP handler internally but counts only once.
        bad_image = rpc('image_generate', {'source': 'audit-image', 'prompt': 'private text', 'n': -1})
        first = await client.post('/mcp/', json=bad_image)
        assert first.status_code == 200 and first.json()['result']['isError']
        assert 'invalid n' in first.text and not apikey_guard.restriction('audit')
        assert 'tools' in (await client.post('/mcp/', json=LIST)).json()['result']
        status = await client.post('/mcp/', json=rpc('video_status', {'request_id': 'task'}))
        assert not status.json()['result']['isError']
        second = await client.post('/v1/images/generations', json={'model': 'audit-image'})
        assert second.status_code == 400 and second.json()['error']['param'] == 'prompt'
        before = apikey_guard.status('audit')
        assert before['level'] == 1 and before['count'] == 2
        for payload in (LIST, bad_image):
            blocked = await client.post('/mcp/', json=payload)
            assert blocked.status_code == 429 and 0 < int(blocked.headers['Retry-After']) <= 300
            assert '北京时间' in blocked.json()['error']['message']
            assert 'private text' not in blocked.text and 'audit-test-secret' not in blocked.text
        assert (await client.post('/mcp/', json=LIST, headers={'Authorization': 'Bearer wrong'})).status_code == 401
        assert apikey_guard.status('audit') == before


@pytest.mark.asyncio
async def test_disabled_key_gate_rejects_without_consuming_body(monkeypatch):
    app, server = app_server()
    block = apikey_guard.Block(403, '已永久禁用。如需再次使用，请联系管理员。')
    monkeypatch.setattr(apikey_guard, 'restriction', lambda key: block if key == 'audit' else None)

    async def content():
        pytest.fail('restricted key read by SDK')
        yield b''

    async with server.session_manager.run(), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url='https://audit.invalid',
    ) as client:
        response = await client.post('/mcp/', content=content(), headers={'x-api-key': 'audit-test-secret'})
        assert response.status_code == 403 and response.json()['error']['message'] == block.message
        assert 'retry-after' not in response.headers


@pytest.mark.asyncio
async def test_queue_rechecks_before_dispatch_on_first_call_failure(monkeypatch):
    config.update(lambda cfg: cfg['apiKeyConcurrency'].update(defaultMaxQueue=1, defaultQueueWaitSeconds=5))
    assert (await tool('web_search', timeout_seconds=-1)).is_error
    entered, release = asyncio.Event(), asyncio.Event()
    original = ms._dispatch

    async def dispatch(name, args, **kwargs):
        if args['query'] != '':
            pytest.fail('queued call reached execution')
        entered.set()
        await release.wait()
        return await original(name, args, **kwargs)

    monkeypatch.setattr(ms, '_dispatch', dispatch)
    tasks = [asyncio.create_task(tool('web_search', query=''))]
    try:
        await asyncio.wait_for(entered.wait(), 2)
        tasks.append(asyncio.create_task(tool('web_search', query='queued')))
        for _ in range(100):
            if apikey_limiter.key_snapshot('audit')['waiting']:
                break
            await asyncio.sleep(0.01)
        assert apikey_limiter.key_snapshot('audit')['waiting'] == 1
        release.set()
        first, queued = await asyncio.wait_for(asyncio.gather(*tasks), 3)
        assert first.is_error and 'invalid_search_input' in first.content[0].text
        assert queued.is_error and queued.content[0].text == apikey_guard.restriction('audit').message
        assert apikey_limiter.key_snapshot('audit')['in_flight'] == 0
        assert any(row['error_code'] == 'api_key_restricted' and row['status'] == 'denied'
                   for row in log_db.mcp_call_entries(0))
    finally:
        release.set()
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


@pytest.mark.asyncio
async def test_only_explicit_tool_errors_count(monkeypatch):
    failure, success = AsyncMock(), AsyncMock()
    monkeypatch.setattr(apikey_guard, 'failure', failure)
    monkeypatch.setattr(apikey_guard, 'success', success)
    assert (await tool('web_fetch', url='https://audit.invalid', max_chars=1)).is_error
    assert (await tool('image_edit', prompt='x')).is_error
    assert (await tool('image_generate', source='missing', prompt='x')).is_error
    assert (await tool('video_generate', source='audit-video', size='bad', prompt='x')).is_error
    config.update(lambda cfg: cfg['apiKeys']['audit'].update(allowedModels=['different']))
    assert (await tool('video_generate', source='audit-video', prompt='x')).is_error
    assert (await tool('image_generate', model='audit-image', prompt='x')).is_error
    assert failure.await_args_list == [
        call('audit', 'parameter', ''), call('audit', 'parameter', 'audit-image'),
        call('audit', 'unknown_model', 'missing'), call('audit', 'parameter', 'audit-video'),
        call('audit', 'forbidden_model', 'audit-video'), call('audit', 'forbidden_model', 'audit-image'),
    ]
    failure.reset_mock()
    # Auto (no grant), offline model, disabled tool, polling, local backend
    # configuration or an upstream 400: none can be charged to the caller.
    assert (await tool('image_generate', prompt='x')).is_error
    config.update(lambda cfg: cfg['apiKeys']['audit'].update(allowedModels=[]))
    assert (await tool('image_generate', source='offline', prompt='x')).is_error
    config.update(lambda cfg: cfg['mcp']['tools'].update(image_edit=False))
    assert (await tool('image_edit', prompt='x')).is_error
    assert (await tool('video_status', timeout_seconds=-1)).is_error
    config.update(lambda cfg: cfg.setdefault('search', {}).update(minQueryChars=10, maxFetchUrlChars=19))
    assert (await tool('web_search', query='probe')).is_error
    assert (await tool('web_fetch', url='https://audit.invalid/page')).is_error
    monkeypatch.setattr(search_service, 'search', AsyncMock(side_effect=search_service.SearchError(
        'backend', code='invalid_search_backend', status_code=400)))
    assert (await tool('web_search', query='probe')).is_error
    upstream_error = JSONResponse({'error': {'message': 'bad size'}}, status_code=400)
    monkeypatch.setattr(images_runtime, 'execute', AsyncMock(return_value=upstream_error))
    assert (await tool('image_generate', prompt='x')).is_error
    failure.assert_not_awaited()
    success.assert_not_awaited()
    result = {'model': 'audit-image', 'data': [{'url': 'https://audit.invalid/output'}]}
    monkeypatch.setattr(images_runtime, 'execute', AsyncMock(return_value=JSONResponse(result)))
    assert not (await tool('image_generate', prompt='x')).is_error
    success.assert_awaited_once_with('audit')


@pytest.mark.asyncio
async def test_protocol_errors_before_tool_execution_count_once(monkeypatch):
    failure = AsyncMock()
    monkeypatch.setattr(apikey_guard, 'failure', failure)
    app, server = app_server()
    async with server.session_manager.run(), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url='https://audit.invalid', headers=HEADERS,
    ) as client:
        malformed = await client.post('/mcp/', content=b'{', headers={'Content-Type': 'application/json'})
        assert malformed.json()['error']['code'] == mcp_types.PARSE_ERROR
        failure.assert_awaited_once_with('audit', 'format')
        invalid = await client.post('/mcp/', json=rpc('web_search', ['bad type']))
        assert invalid.json()['error']['code'] == mcp_types.INVALID_PARAMS
        assert failure.await_args_list == [call('audit', 'format')] * 2

        # The modern SDK maps INVALID_PARAMS to HTTP 400 rather than 200.
        # The gate and the SDK hook still have disjoint counting boundaries.
        from mcp_types.version import LATEST_MODERN_VERSION
        bad = rpc('web_search', ['bad type'])
        bad['params']['_meta'] = {mcp_types.PROTOCOL_VERSION_META_KEY: LATEST_MODERN_VERSION,
                                  mcp_types.CLIENT_CAPABILITIES_META_KEY: {}}
        headers = {'MCP-Protocol-Version': LATEST_MODERN_VERSION,
                   'MCP-Method': 'tools/call', 'MCP-Name': 'web_search'}
        modern = await client.post('/mcp/', json=bad, headers=headers)
        assert modern.status_code == 400 and modern.json()['error']['code'] == mcp_types.INVALID_PARAMS
        assert failure.await_args_list == [call('audit', 'format')] * 3
