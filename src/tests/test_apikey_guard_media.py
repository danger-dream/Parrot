"""Media ingress attribution and first-send checks. No external I/O."""
import asyncio

import httpx
import pytest

from src import apikey_guard, channel_state, concurrency, config
from src.tests.test_media_followup_video import pending_job
from src.tests.test_xai_imagine import _build_app, _install_channel, _setup
from src.xai import imagine


IMAGE = '/v1/images/generations'
VIDEO = '/v1/videos'
IM = 'grok-imagine-image'
VM = 'grok-imagine-video'


async def observed(path, *, method='POST', **kwargs):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=_build_app()),
                                 base_url='http://testserver',
                                 headers={'Authorization': 'Bearer sk-media'}) as client:
        with apikey_guard.observation() as outcome:
            response = await client.request(method, path, **kwargs)
    return response, (outcome.kind, outcome.model)


@pytest.mark.asyncio
@pytest.mark.parametrize('path,kwargs,expected', [
    (IMAGE, {'content': b'{'}, ('format', '')),
    (VIDEO, {'content': b'not json'}, ('format', '')),
    (VIDEO, {'json': []}, ('format', '')),
    (IMAGE, {'headers': {'Content-Type': 'multipart/form-data'}, 'content': b'x'}, ('format', '')),
    (IMAGE, {'files': {'prompt': (None, 'x'), 'model': (None, IM), 'n': (None, 'bad')}}, ('parameter', IM)),
    (IMAGE, {'json': {'model': IM, 'prompt': False}}, ('parameter', IM)),
    (IMAGE, {'json': {'model': IM, 'prompt': 'x', 'n': 11}}, ('parameter', IM)),
    (IMAGE, {'json': {'model': 'paint', 'prompt': 'x', 'size': 'bad'}}, ('parameter', 'paint')),
    ('/v1/images/edits', {'json': {'model': IM, 'prompt': 'x', 'image': 'bad'}}, ('parameter', IM)),
    (VIDEO, {'json': {'model': 'clip', 'prompt': 'x', 'size': 'bad'}}, ('parameter', 'clip')),
    ('/v1/videos/extensions', {'json': {}}, ('parameter', '')),
    (IMAGE, {'json': {'model': 'missing', 'prompt': 'x'}}, ('unknown_model', 'missing')),
    ('/v1/videos/edits', {'json': {'model': 'missing'}}, ('unknown_model', 'missing')),
])
async def test_explicit_caller_error_uses_request_model(path, kwargs, expected):
    _install_channel()
    config._cache['modelMapping'] = {'global': {'clip': VM, 'paint': IM}}
    response, error = await observed(path, **kwargs)
    assert response.status_code == 400
    assert error == expected


@pytest.mark.asyncio
@pytest.mark.parametrize('path,model', [(IMAGE, IM), (VIDEO, VM)])
async def test_model_grant_is_distinct_from_source_or_admin_unavailability(path, model):
    payload = {'model': model, 'prompt': 'x'}
    response, error = await observed(path, json=payload)
    assert response.status_code == 503 and error == ('', '')
    config._cache['modelMapping'] = {'global': {'stale': 'no-target'}}
    response, error = await observed(path, json={**payload, 'model': 'stale'})
    assert response.status_code == 400 and error == ('', '')
    _install_channel()
    config._cache['apiKeys']['media-key']['allowedModels'] = ['another']
    response, error = await observed(path, json=payload)
    assert response.status_code == 403 and error == ('forbidden_model', model)
    config._cache['apiKeys']['media-key']['allowedModels'] = []
    config._cache['modelCenter'] = {'disabledModels': [model]}
    response, error = await observed(path, json=payload)
    assert response.status_code == 403 and error == ('', '')


@pytest.mark.asyncio
async def test_admin_limits_and_unavailable_reference_do_not_count(monkeypatch):
    config._cache['images'].update(maxPromptChars=1, maxInputImageBytes=2)
    response, error = await observed(IMAGE, json={'model': IM, 'prompt': 'long'})
    assert response.status_code == 400 and error == ('', '')
    payload = {'model': IM, 'prompt': 'x', 'image': 'data:image/png;base64,QUJDRA=='}
    response, error = await observed('/v1/images/edits', json=payload)
    assert response.status_code == 400 and error == ('', '')

    async def unavailable(url):
        raise ValueError('resource unavailable')

    from src import image_artifacts
    _install_channel()
    monkeypatch.setattr(image_artifacts, 'inline_local_reference', unavailable)
    payload['image'] = 'https://reference.invalid/img'
    response, error = await observed('/v1/images/edits', json=payload)
    assert response.status_code == 400 and error == ('', '')


@pytest.mark.asyncio
@pytest.mark.parametrize('path,model', [(IMAGE, IM), (VIDEO, VM)])
async def test_upstream_400_is_not_evidence(monkeypatch, path, model):
    _install_channel()

    async def upstream(*args, **kwargs):
        return httpx.Response(400, json={'error': {'type': 'invalid_request_error', 'message': 'bad model'}})

    monkeypatch.setattr(imagine, '_request_upstream', upstream)
    response, error = await observed(path, json={'model': model, 'prompt': 'x'})
    assert response.status_code == 400 and error == ('', '')


@pytest.mark.asyncio
@pytest.mark.parametrize('path,model', [(IMAGE, IM), (VIDEO, VM), (VIDEO + '/job', None)])
async def test_recheck_after_credential_wait_and_release_slot(monkeypatch, path, model):
    channel = _install_channel()
    if not model:
        pending_job(channel)
    channel.max_concurrent = 1
    config._cache['concurrency'] = {'enabled': True, 'defaultMaxConcurrent': 1}
    refreshing, resume = asyncio.Event(), asyncio.Event()
    block = apikey_guard.Block(429, '已暂停，请等待。', 18)

    async def headers():
        refreshing.set()
        await resume.wait()
        return {}

    async def unexpected(*args, **kwargs):
        pytest.fail('restricted key reached upstream')

    monkeypatch.setattr(channel, 'build_media_headers', headers)
    monkeypatch.setattr(imagine, '_request_upstream', unexpected)
    kwargs = {'json': {'model': model, 'prompt': 'x'}} if model else {'method': 'GET'}
    task = asyncio.create_task(observed(path, **kwargs))
    try:
        await asyncio.wait_for(refreshing.wait(), 2)
        monkeypatch.setattr(apikey_guard, 'restriction', lambda key: block if key == 'media-key' else None)
        resume.set()
        response, error = await asyncio.wait_for(task, 2)
        assert response.status_code == 429 and error == ('', '')
        assert response.headers['retry-after'] == '18'
        assert response.json()['error']['message'] == block.message
        assert concurrency._slots[channel_state.effect_key(channel)].in_flight == 0
    finally:
        resume.set()
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
