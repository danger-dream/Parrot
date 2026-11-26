import copy
import json

import httpx
import pytest

from src.tests._isolation import isolate
isolate()
from src.tests import test_protocol_fake_upstreams as helpers
from src import config, upstream, drain, apikey_limiter
from src.openai import store
from src.anthropic import continuation
from src.channel import registry
from src.transform import cc_mimicry as cc
import server


@pytest.fixture(autouse=True)
def setup_runtime(monkeypatch):
    modules = helpers._import_modules()
    helpers._setup(modules)
    drain.reset_for_tests()
    apikey_limiter._slots.clear()
    store._reset_for_test(reinitialize=True)
    store.init()
    monkeypatch.setenv('PARROT_NO_REFRESH', '1')
    def mutate(cfg):
        cfg['apiKeys'] = {'audit': {'key': 'audit-internal-key'}}
        cfg['oauthAccounts'] = []
        cfg['channels'] = [{
            'name': 'audit-cc', 'type': 'api', 'protocol': 'anthropic',
            'baseUrl': 'https://api.anthropic.com', 'apiKey': 'fake-upstream-key',
            'enabled': True, 'cc_mimicry': True, 'generationId': 'audit-generation-a',
            'models': [{'alias': 'claude-opus-5-5', 'real': 'claude-opus-5-5'}],
        }]
    config.update(mutate)
    registry.rebuild_from_config()
    yield
    store._reset_for_test(reinitialize=True)
    drain.reset_for_tests()


def native_body():
    return {
        'model': 'claude-opus-5-5', 'max_tokens': 2048,
        'system': [
            {'type': 'text', 'text': 'x-anthropic-billing-header: cc_version=2.1.331.abc; cc_entrypoint=cli; cch=00000; cc_prompt_id=22222222-2222-4222-8222-222222222222; cc_turn_origin=human; cc_prompt_index=1; cc_turn_index=1;'},
            {'type': 'text', 'text': cc.CLAUDE_CODE_IDENTITY_TEXT},
            {'type': 'text', 'text': 'Test instructions', 'cache_control': {'type': 'ephemeral', 'scope': 'global'}},
        ],
        'messages': [{'role': 'user', 'content': [{'type': 'text', 'text': 'Read the test file'}]}],
        'tools': [{'name': 'cc_sess_native', 'description': 'test', 'input_schema': {'type': 'object'}}],
        'thinking': {'type': 'adaptive', 'display': 'updates'},
        'stream': False,
    }


def event(typ, **kw):
    return ('event: '+typ+'\ndata: '+json.dumps({'type': typ, **kw}, ensure_ascii=False)+'\n\n').encode()


@pytest.mark.asyncio
@pytest.mark.parametrize('streaming', [False, True])
async def test_actual_ingress_native_tool_identity_and_fallback_request_headers(streaming):
    sid = '11111111-1111-4111-8111-111111111111'
    pid = '22222222-2222-4222-8222-222222222222'
    body = native_body()
    body['stream'] = streaming
    captured = []
    upstream_headers = {'request-id': 'req_audit'}
    fallback_request_headers = {
        'x-is-refusal-fallback': 'true', 'x-cc-fallback-latched-by': 'refusal',
        'x-cc-fallback-from-model': 'claude-opus-5-5', 'x-cc-fallback-category': 'capacity',
        'x-cc-fallback-trigger': 'overloaded', 'x-cc-original-request-id': 'req_original',
    }
    block = {'type': 'tool_use', 'id': 'toolu_audit', 'name': 'cc_sess_native', 'input': {'path': '中文.txt'}}
    msg = {'id': 'msg_audit', 'type': 'message', 'role': 'assistant', 'model': body['model'],
           'content': [block], 'stop_reason': 'tool_use', 'stop_sequence': None,
           'usage': {'input_tokens': 20, 'output_tokens': 5}}
    wire_stream = (event('message_start', message={**msg, 'content': [], 'stop_reason': None})
                   + event('content_block_start', index=0, content_block=block)
                   + event('content_block_stop', index=0)
                   + event('message_delta', delta={'stop_reason': 'tool_use', 'stop_sequence': None}, usage={'output_tokens': 5})
                   + event('message_stop'))
    def handle(req):
        captured.append({'body': json.loads(req.content), 'headers': dict(req.headers)})
        if streaming:
            return httpx.Response(200, headers={**upstream_headers, 'content-type': 'text/event-stream'},
                stream=helpers.ChunkedByteStream([wire_stream[i:i+7] for i in range(0, len(wire_stream), 7)]))
        return httpx.Response(200, json=msg, headers=upstream_headers)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as mock:
        upstream.set_client(mock)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url='http://audit') as client:
            resp = await client.post('/v1/messages', json=body, headers={
                'x-api-key': 'audit-internal-key', 'user-agent': cc.CLI_USER_AGENT,
                'x-claude-code-session-id': sid, 'x-claude-code-prompt-id': pid,
                'x-claude-code-request-class': 'main',
                'x-claude-code-sandy-plover': '[{"name":"cc_sess_native"}]',
                'x-claude-code-prev-tool-durations': 'cc_sess_native=25',
                **fallback_request_headers,
            })
    assert resp.status_code == 200, resp.text
    assert len(captured) == 1
    request = captured[0]
    assert request['body']['tools'][0]['name'] == 'cc_sess_native'
    out_sid = request['headers']['x-claude-code-session-id']
    assert out_sid != sid
    assert json.loads(request['body']['metadata']['user_id'])['session_id'] == out_sid
    assert request['headers']['x-claude-code-prompt-id'] != pid
    assert request['headers']['x-claude-code-prev-tool-durations'] == 'cc_sess_native=25'
    if streaming:
        out = [json.loads(line[6:]) for line in resp.text.splitlines() if line.startswith('data: ')]
        actual = next(x['content_block']['name'] for x in out if x['type'] == 'content_block_start')
    else:
        actual = resp.json()['content'][0]['name']
    assert actual == 'cc_sess_native'
    assert resp.headers['request-id'] == 'req_audit'
    lost = [name for name in fallback_request_headers if name not in request['headers']]
    assert lost == ['x-cc-original-request-id']


@pytest.mark.asyncio
async def test_upstream_no_retry_prevents_duplicate_attempt_and_reaches_client():
    config.update(lambda cfg: cfg.__setitem__('retryPolicy', {'transientRetries': 0}))
    calls = []
    def handle(req):
        calls.append(1)
        return httpx.Response(529, headers={'x-should-retry': 'false'}, json={
            'type': 'error', 'error': {'type': 'overloaded_error', 'message': 'overloaded'}})
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as mock:
        upstream.set_client(mock)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url='http://audit') as client:
            resp = await client.post('/v1/messages', json=native_body(), headers={'x-api-key': 'audit-internal-key'})
    assert resp.status_code == 503, resp.text
    assert resp.headers['x-should-retry'] == 'false'
    assert len(calls) == 1


def add_second_channel(*, first=True):
    def mutate(cfg):
        cfg['channelSelection'] = 'order'
        one = copy.deepcopy(cfg['channels'][0])
        two = {**copy.deepcopy(one), 'name': 'audit-b', 'apiKey': 'fake-b', 'generationId': 'audit-generation-b'}
        cfg['channels'] = [one, two] if first else [two, one]
    config.update(mutate)
    registry.rebuild_from_config()


def client_headers():
    return {'x-api-key': 'audit-internal-key', 'user-agent': cc.CLI_USER_AGENT,
            'x-claude-code-session-id': '11111111-1111-4111-8111-111111111111',
            'x-claude-code-request-class': 'main'}


def answer(message_id, text='answer'):
    return {'id': message_id, 'type': 'message', 'role': 'assistant', 'model': 'claude-opus-5-5',
            'content': [{'type': 'text', 'text': text}], 'stop_reason': 'end_turn',
            'usage': {'input_tokens': 8, 'output_tokens': 2}}


@pytest.mark.asyncio
async def test_no_retry_still_fails_over_to_healthy_channel():
    add_second_channel()
    seen = []
    def handle(req):
        key = req.headers.get('x-api-key')
        seen.append(key)
        if key == 'fake-upstream-key':
            return httpx.Response(529, headers={'x-should-retry': 'false'}, json={
                'type': 'error', 'error': {'type': 'overloaded_error', 'message': 'overloaded'}})
        return httpx.Response(200, json=answer('msg_alternate'))
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as mock:
        upstream.set_client(mock)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url='http://audit') as client:
            resp = await client.post('/v1/messages', json=native_body(), headers=client_headers())
    assert resp.status_code == 200, resp.text
    assert seen == ['fake-upstream-key', 'fake-b']
    assert 'x-should-retry' not in resp.headers


@pytest.mark.asyncio
@pytest.mark.parametrize('streaming', [False, True])
@pytest.mark.parametrize('scenario', ['owner', 'expired', 'alternate'])
async def test_thread_continuation_is_owned_or_rebuilt_inside_proxy(streaming, scenario):
    initial = native_body()
    initial['thread'] = {'type': 'create'}
    initial['stream'] = streaming
    seen = []
    phase = 'create'
    rejected = False
    def handle(req):
        nonlocal rejected
        body = json.loads(req.content)
        key = req.headers.get('x-api-key')
        seen.append((key, body))
        if phase == 'create':
            msg = answer('msg_anchor', 'original answer')
            if streaming:
                data = (event('message_start', message={**msg, 'content': [], 'stop_reason': None})
                        + event('content_block_start', index=0, content_block=msg['content'][0])
                        + event('content_block_stop', index=0)
                        + event('message_delta', delta={'stop_reason': 'end_turn'}, usage={'output_tokens': 2})
                        + event('message_stop'))
                return httpx.Response(200, headers={'content-type': 'text/event-stream'},
                                      stream=helpers.ChunkedByteStream([data[i:i+9] for i in range(0, len(data), 9)]))
            return httpx.Response(200, json=msg)
        if scenario == 'expired' and body.get('thread') and not rejected:
            rejected = True
            return httpx.Response(400, headers={'x-should-retry': 'false'},
                                  json={'type': 'error', 'error': {'type': 'invalid_request_error', 'message': 'thread not found'}})
        if scenario == 'alternate' and key == 'fake-upstream-key':
            return httpx.Response(529, headers={'x-should-retry': 'false'},
                                  json={'type': 'error', 'error': {'type': 'overloaded_error', 'message': 'overloaded'}})
        return httpx.Response(200, json=answer('msg_next'))
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as mock:
        upstream.set_client(mock)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url='http://audit') as client:
            first = await client.post('/v1/messages', json=initial, headers=client_headers())
            assert first.status_code == 200, first.text
            phase = 'continue'
            add_second_channel(first=False)
            tail = {'model': 'claude-opus-5-5', 'thread': {'type': 'continue', 'previous_message_id': 'msg_anchor'},
                    'messages': [{'role': 'user', 'content': 'followup'}], 'max_tokens': 2048, 'stream': False}
            second = await client.post('/v1/messages', json=tail, headers={
                **client_headers(), 'x-claude-code-prompt-id': '33333333-3333-4333-8333-333333333333'})
    assert second.status_code == 200, second.text
    assert seen[1][0] == 'fake-upstream-key'
    assert seen[1][1]['thread'] == tail['thread']
    assert seen[1][1]['messages'] == tail['messages']
    if scenario == 'owner':
        assert len(seen) == 2
    else:
        assert len(seen) == 3
        final = seen[-1][1]
        assert 'thread' not in final
        assert [m['role'] for m in final['messages']] == ['user', 'assistant', 'user']
        assert final['messages'][0]['content'][0]['text'] == 'Read the test file'
        assert final['messages'][1]['content'][0]['text'] == 'original answer'
        assert final['messages'][2]['content'] == 'followup'
        assert final['tools'][0]['name'] == 'cc_sess_native'
        billing = final['system'][0]['text']
        assert 'cc_version=2.1.331.abc;' in billing
        wire_prompt = cc._billing_prompt_id(final)
        assert wire_prompt and wire_prompt not in ('33333333-3333-4333-8333-333333333333',
                                                    '22222222-2222-4222-8222-222222222222')
        assert seen[-1][0] == ('fake-b' if scenario == 'alternate' else 'fake-upstream-key')


def test_continuation_token_owner_is_principal_and_generation_scoped():
    ch = next(iter(registry.all_channels()))
    body = native_body()
    body['resumption'] = {'type': 'enabled'}
    msg = {**answer('msg_token'), 'stop_details': {'resumption_token': 'opaque-token'}}
    continuation.observe(ch, body, msg, principal='audit', model=body['model'], complete=True)
    resume = {**body, 'resumption': {'type': 'enabled', 'token': 'opaque-token'}}
    add_second_channel()
    channels = [(c, body['model']) for c in registry.all_channels()]
    plan = continuation.plan(resume, 'audit', channels)
    assert [c.key for c, _ in continuation.candidates_for(plan, channels)] == [ch.key]
    assert plan.portable is None
    with pytest.raises(continuation.ContinuationError):
        continuation.plan(resume, 'other-principal', channels)
    replacement = copy.copy(ch)
    replacement.state_key = 'api-generation:replacement'
    with pytest.raises(continuation.ContinuationError):
        continuation.plan(resume, 'audit', [(replacement, body['model'])])


@pytest.mark.asyncio
@pytest.mark.parametrize('final', ['next', 'respond'])
async def test_error_rule_cannot_retry_an_explicitly_nonretryable_upstream(final):
    from src.tests.test_error_rules import _rule, _set_rules
    from src.error_rule_catalog import cond, retry
    _set_rules([_rule(cond('status', 'in', values=['529']), id='busy', category='upstream_busy',
                      steps=[retry(0, 2)], final=final,
                      response={'status': 503, 'message': 'busy'})])
    seen = []
    def handle(req):
        seen.append(req)
        return httpx.Response(529, headers={'x-should-retry': 'false'},
                              json={'error': {'type': 'overloaded_error', 'message': 'busy'}})
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as mock:
        upstream.set_client(mock)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url='http://audit') as client:
            resp = await client.post('/v1/messages', json=native_body(), headers=client_headers())
    assert len(seen) == 1
    assert resp.status_code == 503
    assert resp.headers['x-should-retry'] == 'false'
