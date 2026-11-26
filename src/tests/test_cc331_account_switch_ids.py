"""Real ASGI ingress and synthetic upstreams for account-local CC wire IDs."""
import asyncio
import copy
import json
import re
import time

import httpx
import pytest

from src.tests.test_cc331_runtime_fixes import setup_runtime, native_body, client_headers, event
from src import config, oauth_manager, state_db, upstream
from src.channel import registry
from src.transform import cc_mimicry as cc, cc_account_isolation as isolation
import server


MODEL = 'claude-opus-5-5'
SID = '11111111-1111-4111-8111-111111111111'
PID = '22222222-2222-4222-8222-222222222222'
COUNTERS = ('cc_prompt_index', 'cc_turn_index')


@pytest.fixture(autouse=True)
def fresh_wire_sessions(setup_runtime):
    cch_mode = config.get().get('cchMode', 'disabled')
    config.update(lambda cfg: cfg.update(cchMode='dynamic'))
    state_db.get_store()._mutate('claude_wire_sessions', lambda rows: rows.clear())
    yield
    config.update(lambda cfg: cfg.update(cchMode=cch_mode))


def message(mid, text):
    return {'id': mid, 'type': 'message', 'role': 'assistant', 'model': MODEL,
            'content': [{'type': 'text', 'text': text}], 'stop_reason': 'end_turn',
            'usage': {'input_tokens': 20, 'output_tokens': 5}}


def billing_fields(body):
    block, _ = cc.split_downstream_billing_block(body.get('system'))
    return dict(re.findall(r'(cc_\w+|cch)=([^;]+)', block['text'])) if block else {}


def capture(req):
    body = json.loads(req.content)
    return {'account': req.headers.get('authorization') or req.headers.get('x-api-key'),
            'headers': req.headers, 'body': body, 'identity': json.loads(body['metadata']['user_id']),
            'billing': billing_fields(body)}


def prompt(wire):
    return wire['headers']['x-claude-code-prompt-id']


def counters(wire):
    return tuple(int(wire['billing'][field]) for field in COUNTERS)


def assert_wire(wire, *, logical_sid=SID):
    sid = wire['headers']['x-claude-code-session-id']
    assert sid == wire['identity']['session_id'] and sid != logical_sid
    assert prompt(wire) == wire['billing']['cc_prompt_id'] and prompt(wire) != PID
    assert wire['billing']['cch'] == cc.compute_cch(wire['body'])
    assert wire['identity']['device_id'] != cc.DEVICE_ID


def configure_oauth(*names):
    def configure(cfg):
        cfg['channels'] = []
        cfg['channelSelection'] = 'order'
        cfg['oauthAccounts'] = [
            {'provider': 'claude', 'email': f'{name}@example.test', 'access_token': f'fake-{name}',
             'refresh_token': f'fake-refresh-{name}', 'expired': '2999-01-01T00:00:00Z',
             'enabled': True, 'weight': 100 if name == 'a' else 10,
             'claude_account_uuid': f'account-{name}', 'models': [MODEL]} for name in names]
    config.update(configure)
    registry.rebuild_from_config()


def configure_api(*, compatible=False):
    if compatible:
        registry.update_api_channel('audit-cc', {'baseUrl': 'https://compatible.example.test'})


def set_billing(body, pid=PID, *, prev='', num=87):
    text = body['system'][0]['text']
    text = re.sub(r'cc_prompt_id=[^;]+', 'cc_prompt_id=' + pid, text)
    text = re.sub(r'cc_(prompt|turn)_index=\d+', rf'cc_\1_index={num}', text)
    text = re.sub(r' cc_prev_req=[^;]+;', '', text)
    body['system'][0]['text'] = text + (f' cc_prev_req={prev};' if prev else '')


@pytest.mark.asyncio
@pytest.mark.parametrize('native', [True, False])
async def test_quota_failover_identifiers_and_next_turn(setup_runtime, native):
    configure_oauth('a', 'b')
    seen = []
    phase = 0

    def handle(req):
        seen.append(capture(req))
        if phase == 1 and seen[-1]['account'] == 'Bearer fake-a':
            return httpx.Response(429, headers={
                'request-id': 'req_quota_a', 'x-should-retry': 'false',
                'anthropic-ratelimit-unified-status': 'rejected',
                'anthropic-ratelimit-unified-representative-claim': 'five_hour',
                'anthropic-ratelimit-unified-5h-status': 'rejected',
                'anthropic-ratelimit-unified-5h-utilization': '1.0',
                'anthropic-ratelimit-unified-5h-reset': str(int(time.time()) + 3600),
            }, json={'type': 'error', 'error': {'type': 'rate_limit_error', 'message': '5 hour limit reached'}})
        return httpx.Response(200, headers={'request-id': f'req_success_{phase}'},
                              json=message(f'msg_success_{phase}', f'answer {phase}'))

    body = native_body() if native else {'model': MODEL, 'max_tokens': 2048,
                                            'messages': [{'role': 'user', 'content': 'first question'}]}
    headers = client_headers()
    if not native:
        headers['user-agent'] = 'test-sdk/1.0'
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as mock:
        upstream.set_client(mock)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url='http://test') as client:
            for phase in range(4):
                if phase == 3:
                    assert oauth_manager.reset_quota('claude:a@example.test')['action'] != 'reset_failed'
                    oauth_manager.set_enabled('claude:b@example.test', False, 'user')
                    registry.rebuild_from_config()
                if phase:
                    body['messages'].extend([
                        {**message(f'msg_success_{phase-1}', f'answer {phase-1}'), 'requestId': f'req_success_{phase-1}'},
                        {'role': 'user', 'content': f'question {phase+1}'},
                    ])
                if native:
                    pid = f'22222222-2222-4222-8222-{phase+1:012d}'
                    set_billing(body, pid, prev=f'req_success_{phase-1}' if phase else '')
                    headers['x-claude-code-prompt-id'] = pid
                    if phase:
                        headers['x-cc-original-request-id'] = f'req_success_{phase-1}'
                        body['diagnostics'] = {'previous_message_id': f'msg_success_{phase-1}'}
                response = await client.post('/v1/messages', json=body, headers=headers)
                assert response.status_code == 200, response.text
    assert [w['account'] for w in seen] == ['Bearer fake-a', 'Bearer fake-a', 'Bearer fake-b', 'Bearer fake-b', 'Bearer fake-a']
    a0, a, b, b1, a1 = seen
    for wire in seen:
        assert_wire(wire)
    assert a['identity']['account_uuid'] == 'account-a' and b['identity']['account_uuid'] == 'account-b'
    assert a['identity'] == a0['identity'] == a1['identity']
    assert b['identity'] == b1['identity']
    for field in ('session_id', 'device_id'):
        assert a['identity'][field] != b['identity'][field]
    assert len({prompt(w) for w in seen}) == len(seen)
    assert [counters(w) for w in seen] == [(1, 1), (2, 2), (1, 1), (2, 2), (3, 3)]
    assert a['headers']['x-client-request-id'] != b['headers']['x-client-request-id']
    assert a['headers']['x-stainless-retry-count'] == b['headers']['x-stainless-retry-count'] == '0'
    assert a['body']['diagnostics']['previous_message_id'] == 'msg_success_0'
    assert b['body'].get('diagnostics', {}).get('previous_message_id') is None
    assert b1['body']['diagnostics']['previous_message_id'] == 'msg_success_1'
    assert a1['body'].get('diagnostics', {}).get('previous_message_id') is None
    assert 'x-cc-original-request-id' not in b['headers']
    if native:
        assert a['billing']['cc_prev_req'] == 'req_success_0'
        assert 'cc_prev_req' not in b['billing'] and 'cc_prev_req' not in a1['billing']
        assert b1['billing']['cc_prev_req'] == 'req_success_1'
        assert a['body']['messages'][1]['id'] == 'msg_success_0'
        assert a['body']['messages'][1]['requestId'] == 'req_success_0'
        assert not set(('id', 'requestId')) & b['body']['messages'][1].keys()
        assert b1['body']['messages'][3]['id'] == 'msg_success_1'
        assert a['body']['tools'] == b['body']['tools'] == body['tools']
    assert [m['content'] for m in a['body']['messages']] == [m['content'] for m in b['body']['messages']]


@pytest.mark.asyncio
@pytest.mark.parametrize('compatible', [False, True])
async def test_native_retry_tool_turn_and_references_in_final_wire(setup_runtime, compatible):
    configure_api(compatible=compatible)
    config.update(lambda cfg: cfg.update(retryPolicy={'transientRetries': 1}))
    seen = []
    block = {'type': 'tool_use', 'id': 'toolu_stable', 'name': 'cc_sess_native',
             'input': {'requestId': 'req_fake', 'id': 'msg_fake', 'tool': 'sessions_keep'}}

    def handle(req):
        seen.append(capture(req))
        if len(seen) == 1:
            return httpx.Response(529, headers={'request-id': 'req_original'}, json={
                'type': 'error', 'error': {'type': 'overloaded_error', 'message': 'overloaded'}})
        if len(seen) in (2, 3):
            msg = {**message('msg_tool', ''), 'content': [block], 'stop_reason': 'tool_use'}
            data = event('message_start', message={**msg, 'content': []}) + event('content_block_start', index=0, content_block=block)
            data += event('content_block_stop', index=0) + event('message_delta', delta={'stop_reason': 'tool_use'}, usage={'output_tokens': 5}) + event('message_stop')
            return httpx.Response(200, headers={'request-id': 'req_tool', 'content-type': 'text/event-stream'}, content=data)
        return httpx.Response(200, headers={'request-id': 'req_next'}, json=message('msg_next', 'answer'))

    first = native_body(); first['stream'] = True
    set_billing(first, prev='req_unproven')
    # Extra attribution fields in both a repeated field and a repeated block
    # are never interpreted as an exception to isolation.
    first['system'][0]['text'] += ' cc_prompt_index=911; CC_PREV_REQ = req_fake;'
    first['system'].append({'type': 'text', 'text': 'x-anthropic-billing-header: cc_prompt_id=' + PID + '; cc_prompt_index=912; cc_turn_index=913; cc_prev_req=req_fake;'})
    result = {'type': 'tool_result', 'tool_use_id': 'toolu_stable', 'content': 'keep req_fake and msg_fake verbatim'}
    tool = copy.deepcopy(first); tool['stream'] = False
    tool['messages'] += [{'role': 'assistant', 'id': 'msg_tool', 'requestId': 'req_tool', 'content': [block]},
                         {'role': 'user', 'content': [result]}]
    tool['diagnostics'] = {'previous_message_id': 'msg_tool', 'other': 'intact'}
    set_billing(tool, prev='req_tool')
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as mock:
        upstream.set_client(mock)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url='http://test') as client:
            calls = [(first, client_headers()),
                     (first, {**client_headers(), 'x-cc-original-request-id': 'req_original'}),
                     (tool, {**client_headers(), 'x-cc-original-request-id': 'req_original'}),
                     (tool, {**client_headers(), 'x-cc-original-request-id': 'req_unknown'})]
            for body, headers in calls:
                response = await client.post('/v1/messages', json=body, headers=headers)
                assert response.status_code == 200, response.text
    assert len(seen) == 5
    for wire in seen:
        assert_wire(wire)
        assert wire['account'] == ('Bearer fake-upstream-key' if compatible else 'fake-upstream-key')
        text = json.dumps(wire['body']['system'])
        assert not re.search(r'cc_(?:prompt|turn)_index=(?:911|912|913);', text)
        assert all(forbidden not in text for forbidden in (PID, 'req_unproven', 'req_fake'))
    assert [counters(w) for w in seen] == [(1, 1)] * 5
    assert len({prompt(w) for w in seen}) == 1
    assert seen[0]['body'] == seen[1]['body'] == seen[2]['body']
    assert seen[2]['headers'].get('x-cc-original-request-id') == 'req_original'
    assert all('x-cc-original-request-id' not in w['headers'] for w in seen[3:])
    assert seen[3]['billing']['cc_prev_req'] == 'req_tool'
    assert seen[3]['body']['diagnostics'] == {'previous_message_id': 'msg_tool', 'other': 'intact'}
    assert seen[3]['body']['messages'][-2] == tool['messages'][-2]
    assert seen[3]['body']['messages'][-1]['content'] == [result]
    assert seen[3]['body']['tools'] == tool['tools']


@pytest.mark.asyncio
async def test_oauth_actual_token_snapshot_stable_refresh_and_inflight_account_switch(setup_runtime, monkeypatch):
    configure_oauth('a')
    seen = []
    original_ensure = oauth_manager.ensure_channel_token
    switch = False

    def update_token(cfg, token, uuid):
        cfg['oauthAccounts'][0].update(access_token=token, claude_account_uuid=uuid)

    async def race(ch):
        nonlocal switch
        token = await original_ensure(ch)
        if switch:
            switch = False
            config.update(lambda cfg: update_token(cfg, 'fake-b', 'account-b'))
        return token

    monkeypatch.setattr(oauth_manager, 'ensure_channel_token', race)
    def handle(req):
        seen.append(capture(req))
        return httpx.Response(200, headers={'request-id': 'req_known'}, json=message('msg_known', 'answer'))

    first = native_body()
    second = copy.deepcopy(first)
    second['diagnostics'] = {'previous_message_id': 'msg_known'}
    set_billing(second, prev='req_known', num=1)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as mock:
        upstream.set_client(mock)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url='http://test') as client:
            async def post(body, headers=client_headers()):
                response = await client.post('/v1/messages', json=body, headers=headers)
                assert response.status_code == 200, response.text
            await post(first)
            config.update(lambda cfg: update_token(cfg, 'fake-a-refreshed', 'account-a'))
            await post(second)
            await post(first, {**client_headers(), 'x-claude-code-session-id': 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa'})
            switch = True
            await post(second)
    a0, a1, a_other, b0 = seen
    for wire in seen:
        assert_wire(wire)
    assert [w['account'] for w in seen] == ['Bearer fake-a', 'Bearer fake-a-refreshed', 'Bearer fake-a-refreshed', 'Bearer fake-b']
    assert a0['identity'] == a1['identity']
    assert prompt(a0) == prompt(a1) and counters(a0) == counters(a1) == (1, 1)
    assert a0['identity']['session_id'] != a_other['identity']['session_id']
    assert a0['identity']['device_id'] == a_other['identity']['device_id']
    assert a1['billing']['cc_prev_req'] == 'req_known'
    assert b0['identity']['account_uuid'] == 'account-b'
    assert b0['identity']['device_id'] != a0['identity']['device_id']
    assert b0['identity']['session_id'] != a0['identity']['session_id'] and prompt(b0) != prompt(a0)
    assert 'cc_prev_req' not in b0['billing'] and 'diagnostics' not in b0['body']
    assert counters(b0) == (1, 1)


@pytest.mark.asyncio
@pytest.mark.parametrize('mode', ['messages', 'chat', 'responses'])
@pytest.mark.parametrize('edit', [{'apiKey': 'fake-replacement'}, {'baseUrl': 'https://compatible.example.test'}])
async def test_all_ingresses_namespace_principal_and_api_credential(setup_runtime, mode, edit):
    config.update(lambda c: (c.update(protocolBridge={'enabled': True}),
                             c['apiKeys'].update(other={'key': 'other-test-key'})))
    seen = []
    def handle(req):
        seen.append(capture(req))
        return httpx.Response(200, headers={'request-id': 'req_bridged'}, json=message('msg_bridged', 'answer'))
    body = {
        'model': MODEL,
        # None of these JSON values are trusted dispatch or principal context.
        isolation.SOURCE: {'principal': 'other', 'session': 'spoofed'},
        '_api_key_name': 'other', '_parrot_api_key_name': 'other',
        cc.PARROT_CC_PROMPT_ID_KEY: '33333333-3333-4333-8333-333333333333',
        cc.PARROT_CC_SESSION_ID_KEY: '44444444-4444-4444-8444-444444444444',
        cc.PARROT_CC_WIRE_CONTEXT_KEY: {'cc_ingress': True, 'fallback_headers': {'x-cc-original-request-id': 'req_forged'}},
    }
    route = {'messages': '/v1/messages', 'chat': '/v1/chat/completions', 'responses': '/v1/responses'}[mode]
    if mode == 'responses':
        body.update(input='same question', max_output_tokens=2048)
    else:
        body.update(messages=[{'role': 'user', 'content': 'same question'}], max_tokens=2048)
    headers = {**client_headers(), 'user-agent': 'synthetic-sdk/1.0'}
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as mock:
        upstream.set_client(mock)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url='http://test') as client:
            async def send(h, b=body):
                response = await client.post(route, json=b, headers=h)
                assert response.status_code == 200, response.text
            await send(headers)
            await send(headers)
            await send({**headers, 'x-api-key': 'other-test-key'})
            spoof_sid = '44444444-4444-4444-8444-444444444444'
            await send({**headers, 'x-claude-code-session-id': spoof_sid})
            # Without this header, injected private sid must not select the
            # existing real namespace of the same name.
            await send({k: v for k, v in headers.items() if k != 'x-claude-code-session-id'})
            registry.update_api_channel('audit-cc', edit)
            await send(headers)
    a, replay, other, explicit, injected, changed = seen
    for w in seen:
        assert_wire(w)
        assert counters(w) == (1, 1)
        assert 'x-cc-original-request-id' not in w['headers']
        assert not any(k.startswith('_parrot_') for k in w['body'])
    assert a['identity'] == replay['identity'] and prompt(a) == prompt(replay)
    assert a['identity']['device_id'] == other['identity']['device_id']
    assert len({w['identity']['session_id'] for w in (a, other, explicit, injected, changed)}) == 5
    assert len({prompt(w) for w in (a, other, explicit, injected, changed)}) == 5
    assert changed['identity']['device_id'] != a['identity']['device_id']


@pytest.mark.asyncio
async def test_same_session_concurrent_branches_and_reopen_without_counter_regression(setup_runtime):
    seen = []
    async def handle(req):
        wire = capture(req); seen.append(wire)
        last = wire['body']['messages'][-1]['content']
        label = last if isinstance(last, str) else last[-1]['text']
        if label == 'left':  # force reply completion to differ from reservation order
            await asyncio.sleep(.05)
        return httpx.Response(200, headers={'request-id': f'req_{label}'}, json=message(f'msg_{label}', 'answer'))

    def ask(text, *, previous=None):
        body = native_body()
        body['system'][0]['text'] = re.sub(r' cc_prompt_id=[^;]+;', '', body['system'][0]['text'])
        body['messages'][0]['content'] = [{'type': 'text', 'text': text}]
        if previous:
            body['diagnostics'] = {'previous_message_id': f'msg_{previous}'}
            body['system'][0]['text'] += f' cc_prev_req=req_{previous};'
        return body

    from pathlib import Path
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as mock:
        upstream.set_client(mock)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url='http://test') as client:
            async def post(body):
                response = await client.post('/v1/messages', json=body, headers=client_headers())
                assert response.status_code == 200, response.text
            await post(ask('root'))
            await asyncio.gather(post(ask('left', previous='root')), post(ask('right', previous='root')),
                                 post(ask('right', previous='root')))
            assert state_db.close()
            state_db.init()
            await post(ask('right', previous='root'))
            await post(ask('after', previous='right'))
            assert state_db.close()
            # Local synthetic storage only. A verified stale runtime backup
            # must not cause an old session_id/rolled-back index pair.
            runtime_path = Path(state_db._paths()[0])
            import tempfile
            assert runtime_path.is_relative_to(Path(tempfile.gettempdir()))
            assert any(part.startswith('parrot-isolated-pytest-') for part in runtime_path.parts)
            assert Path(str(runtime_path) + '.bak').is_file()
            runtime_path.write_text('simulated torn snapshot')
            state_db.init()
            await post(ask('recovered', previous='after'))
    old = seen[:-1]; recovered = seen[-1]
    groups = {}
    for wire in seen:
        assert_wire(wire)
        groups.setdefault(wire['body']['messages'][-1]['content'][-1]['text'], []).append(wire)
    left, right = groups['left'][0], groups['right'][0]
    assert {counters(left), counters(right)} == {(2, 2), (3, 3)}
    assert prompt(left) != prompt(right)
    assert all(counters(w) == counters(right) and prompt(w) == prompt(right) for w in groups['right'])
    assert all(w['billing']['cc_prev_req'] == 'req_root' for w in groups['right'])
    assert counters(groups['after'][0]) == (4, 4)
    assert groups['after'][0]['body']['diagnostics']['previous_message_id'] == 'msg_right'
    assert len({w['identity']['session_id'] for w in old}) == 1
    assert len({w['identity']['device_id'] for w in seen}) == 1
    assert recovered['identity']['session_id'] != old[0]['identity']['session_id'] and counters(recovered) == (1, 1)
    assert 'diagnostics' not in recovered['body'] and 'cc_prev_req' not in recovered['billing']


@pytest.mark.asyncio
async def test_string_billing_and_standard_passthrough_scope(setup_runtime):
    body = native_body()
    body['system'] = (body['system'][0]['text'] + ' cc_prompt_index=999; cc_prev_req=req_unknown;\r'
                      'x-anthropic-billing-header: cc_prev_req=req_secondary;\n' + cc.CLAUDE_CODE_IDENTITY_TEXT)
    body['metadata'] = {'user_id': 'standard-client-metadata'}
    seen = []
    def handle(req):
        seen.append((req.headers, json.loads(req.content)))
        return httpx.Response(200, json=message('msg_r', 'answer'))
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as mock:
        upstream.set_client(mock)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url='http://test') as client:
            for standard in (False, True):
                if standard:
                    registry.update_api_channel('audit-cc', {'cc_mimicry': False})
                response = await client.post('/v1/messages', json=body, headers=client_headers())
                assert response.status_code == 200, response.text
    cc_header, cc_body = seen[0]; std_header, std_body = seen[1]
    assert 'x-claude-code-session-id' not in std_header
    assert 'standard-client-metadata' in json.dumps(std_body['metadata'])
    assert 'cc_prev_req=req_unknown' in std_body['system']
    assert 'cc_prev_req=req_unknown' not in cc_body['system'] and 'cc_prompt_index=999;' not in cc_body['system']
    assert 'cc_prev_req=req_secondary;' not in cc_body['system']
    assert cc_body['system'].endswith(cc.CLAUDE_CODE_IDENTITY_TEXT)
    assert billing_fields(cc_body)['cc_prompt_id'] == cc_header['x-claude-code-prompt-id']
    assert billing_fields(cc_body)['cch'] == cc.compute_cch(cc_body)


@pytest.mark.asyncio
@pytest.mark.parametrize('eof', [False, True])
async def test_opaque_resume_keeps_original_prompt_without_wire_history_guess(setup_runtime, eof):
    from src import cooldown
    from src.tests import test_cc331_recovery_state as recovery
    seen = []; phase = 0
    prefix = {'type': 'text', 'text': 'prefix answer'}
    def handle(req):
        wire = capture(req); seen.append(wire)
        if phase == 0:
            if eof:
                return recovery.stream('msg_pause', [event('content_block_start', index=0, content_block=prefix),
                                                     event('content_block_stop', index=0)], token='resume-A', stop=False)
            return httpx.Response(200, json=recovery.paused('msg_pause', [prefix], 'resume-A'))
        if phase == 1:
            assert wire['body']['resumption']['token'] == 'resume-A'
            return httpx.Response(200, json=message('msg_resumed', 'suffix answer'))
        return httpx.Response(200, json=message('msg_followup', 'new answer'))
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as mock:
        upstream.set_client(mock)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url='http://test') as client:
            first = await client.post('/v1/messages', json=recovery.initial(eof), headers=client_headers())
            assert first.status_code == 200
            if eof:
                assert 'upstream stream ended without a terminal response event' in first.text
                cooldown.clear(registry.all_channels()[0].key)
            phase = 1
            body = recovery.resume()
            if not eof:
                body.pop('thread')
                body['messages'] = recovery.initial()['messages'] + [{'role': 'assistant', 'content': [prefix]}]
            resumed = await client.post('/v1/messages', json=body, headers=client_headers())
            assert resumed.status_code == 200, resumed.text
            phase = 2
            next_body = native_body()
            set_billing(next_body, 'ffffffff-ffff-4fff-8fff-ffffffffffff')
            next_turn = await client.post('/v1/messages', json=next_body, headers=client_headers())
            assert next_turn.status_code == 200, next_turn.text
    original, resumed, next_turn = seen
    assert original['identity'] == resumed['identity'] == next_turn['identity']
    assert prompt(resumed) == prompt(original) != prompt(next_turn)
    assert counters(original) == (1, 1)
    assert 'cc_turn_index' not in resumed['billing']  # token-only resume has no billing block
    assert counters(next_turn) == (2, 2)


def _tool_turn_body(step, prompt_id=PID):
    body = native_body()
    set_billing(body, prompt_id)
    body[cc.PARROT_CC_SESSION_ID_KEY] = SID
    if step:
        tool_id = f'toolu_{step}'
        body['messages'].extend([
            {'role': 'assistant', 'content': [{'type': 'tool_use', 'id': tool_id,
                                              'name': 'cc_sess_native', 'input': {'step': step}}]},
            {'role': 'user', 'content': [{'type': 'tool_result', 'tool_use_id': tool_id, 'content': 'done'}]},
        ])
    return body


@pytest.mark.asyncio
async def test_long_tool_loop_keeps_wire_identity_and_input_turn():
    from src.anthropic.recovery_identity import account_identity

    channel = registry.all_channels()[0]
    account = account_identity(channel, generation_bound=False)

    async def build(step):
        body = _tool_turn_body(step)
        body[isolation.SOURCE] = isolation.source(body, 'audit', 'anthropic')
        req = await channel.build_upstream_request(body, MODEL)
        wire = capture(httpx.Request('POST', req.url, headers=req.headers, content=req.body))
        assert_wire(wire)
        return req.cc_isolation, wire

    first, initial_wire = await build(0)
    for step in range(1, 270):
        body = _tool_turn_body(step)
        turn = isolation.allocate(body, isolation.source(body, 'audit', 'anthropic'), account, auxiliary=False)
        assert (turn.session, turn.device, turn.prompt) == (first.session, first.device, first.prompt)
        assert (turn.prompt_index, turn.turn_index) == (1, 1)

    assert state_db.close()
    state_db.init()
    last, last_wire = await build(270)
    retry, retry_wire = await build(270)
    assert initial_wire['identity'] == last_wire['identity'] == retry_wire['identity']
    assert prompt(initial_wire) == prompt(last_wire) == prompt(retry_wire)
    assert counters(last_wire) == counters(retry_wire) == (1, 1)
    assert last.turn_key == retry.turn_key
    row = state_db.get_store().get('claude_wire_sessions', last.scope)
    assert len(row['turns']) == 1 and first.sequence_key in row['turns']

    # Tool requests do not exhaust the input-turn reservation window.
    _, old_replay = await build(0)
    assert old_replay['identity'] == initial_wire['identity']
    assert prompt(old_replay) == prompt(initial_wire) and counters(old_replay) == (1, 1)


def test_prompt_window_evicts_inactive_entries_not_an_active_tool_prompt(monkeypatch):
    monkeypatch.setattr(isolation, '_MAX_PROMPTS', 3)

    def reserve(step, n):
        body = _tool_turn_body(step, f'22222222-2222-4222-8222-{n:012d}')
        return isolation.allocate(body, isolation.source(body, 'audit', 'anthropic'), 'synthetic', auxiliary=False)

    a, b, c = (reserve(0, n) for n in (1, 2, 3))
    reserve(1, 1)  # prompt 1 is still active, despite being the earliest allocated
    d = reserve(0, 4)
    later_a = reserve(2, 1)
    row = state_db.get_store().get('claude_wire_sessions', a.scope)
    assert [a.prompt_index, b.prompt_index, c.prompt_index, d.prompt_index] == [1, 2, 3, 4]
    assert (later_a.session, later_a.prompt, later_a.prompt_index, later_a.turn_index) == (a.session, a.prompt, 1, 1)
    assert len(row['prompts']) == 3 and b.prompt_key not in row['prompts']
    # The recent turn itself still knows both numbers even if the prompt's
    # separate reservation was evicted.
    b_retry = reserve(0, 2)
    assert (b_retry.prompt_index, b_retry.turn_index) == (2, 2)
    e = reserve(0, 5)
    assert (e.prompt_index, e.turn_index) == (5, 5)


@pytest.mark.parametrize('activity', ['retry', 'auxiliary', 'observation'])
def test_recent_activity_refreshes_idle_time_without_allocating_turn(monkeypatch, activity):
    from types import SimpleNamespace

    now = 2_000_000_000.0
    monkeypatch.setattr(isolation, 'time', SimpleNamespace(time=lambda: now))
    body = _tool_turn_body(0)
    origin = isolation.source(body, 'audit', 'anthropic')
    first = isolation.allocate(body, origin, 'synthetic', auxiliary=False)
    started = now
    now += 120
    if activity == 'observation':
        isolation.observe(first, {}, success=True)  # activity even without an advisory ID
    else:
        dispatch = isolation.allocate(body, origin, 'synthetic', auxiliary=activity == 'auxiliary')
        assert dispatch.session == first.session
        expected = None if activity == 'auxiliary' else 1
        assert (dispatch.prompt_index, dispatch.turn_index) == (expected, expected)

    now = started + isolation._IDLE_SECONDS + 30
    second = isolation.allocate(body, origin, 'synthetic', auxiliary=False)
    assert (second.session, second.device, second.prompt) == (first.session, first.device, first.prompt)
    assert (second.prompt_index, second.turn_index) == (1, 1)
    now += isolation._IDLE_SECONDS + 1
    expired = isolation.allocate(body, origin, 'synthetic', auxiliary=False)
    assert expired.session != first.session and expired.device == first.device
    assert (expired.prompt_index, expired.turn_index) == (1, 1)
