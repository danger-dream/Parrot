"""Recovery regressions through the real Messages ingress; all egress is mock.

Three/four-turn chains deliberately exercise the state AFTER an internal heal,
not just whether a decoder can assemble one normal response.
"""
import copy
import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from src.tests._isolation import isolate
isolate()
from src.tests import test_cc331_runtime_fixes as rt
from src.tests.test_cc331_runtime_fixes import setup_runtime
from src.tests.test_cc331_continuation import tail
from src import config, upstream, oauth_manager
from src.channel import registry
from src.anthropic import continuation as c
from src.openai import store
import server


@pytest.fixture(autouse=True)
def fresh_recovery_records(setup_runtime):
    # reinitialize=True only closes connections; it does not clear old rows.
    config.update(lambda cfg: cfg.setdefault('openai', {}).setdefault('store', {}).update(enabled=True))
    store._reset_for_test()
    yield
    store._reset_for_test()
    config.update(lambda cfg: cfg.setdefault('openai', {}).setdefault('store', {}).update(enabled=True))


def initial(stream=False):
    body = rt.native_body()
    body.update(thread={'type': 'create'}, stream=stream)
    return body


def paused(mid, content=None, token='resume-A', container=None):
    msg = rt.answer(mid)
    msg.update(content=content or [], stop_reason='max_tokens',
               stop_details={'resumption': {'type': 'available', 'token': token}})
    if container is not None:
        msg['container'] = container
    return msg


def stream(mid, events, *, token=None, container=None, stop=True):
    msg = rt.answer(mid)
    msg.update(content=[], stop_reason=None)
    if container is not None:
        msg['container'] = container
    delta = {'stop_reason': 'max_tokens' if token else 'end_turn'}
    if token:
        delta['stop_details'] = {'resumption': {'type': 'available', 'token': token}}
    wire = (rt.event('message_start', message=msg) + b''.join(events)
            + rt.event('message_delta', delta=delta, usage={'output_tokens': 20}))
    if stop:
        wire += rt.event('message_stop')
    return httpx.Response(200, headers={'content-type': 'text/event-stream'},
                          stream=rt.helpers.ChunkedByteStream([wire[i:i+19] for i in range(0, len(wire), 19)]))


def error(status=400, text='thread not found'):
    return httpx.Response(status, headers={'x-should-retry': 'false'}, json={'error': {
        'type': 'overloaded_error' if status == 529 else 'invalid_request_error', 'message': text}})


def resume(anchor='msg_pause'):
    body = tail(anchor)
    body.update(messages=[], resumption={'type': 'enabled', 'token': 'resume-A'})
    return body


@pytest.mark.asyncio
@pytest.mark.parametrize('kind', ['tool_use', 'thinking', 'text', 'compaction'])
async def test_four_turn_partial_resume_thread_heal_then_cross_account_history(kind):
    citation = {'type': 'char_location', 'cited_text': 'fact', 'document_index': 0,
                'document_title': 'doc', 'start_char_index': 0, 'end_char_index': 4}
    prefix = {'type': 'text', 'text': 'fact', 'citations': [citation]}
    if kind == 'tool_use':
        block = {'type': kind, 'id': 'toolu_resume', 'name': 'cc_sess_native', 'input': {}}
        first_delta = {'type': 'input_json_delta', 'partial_json': '{"path":"中'}
        next_delta = {'type': 'input_json_delta', 'partial_json': '文.txt"}'}
        expected = {**block, 'input': {'path': '中文.txt'}}
    elif kind == 'thinking':
        block = {'type': kind, 'thinking': '', 'signature': ''}
        first_delta = {'type': 'thinking_delta', 'thinking': 'before'}
        next_delta = {'type': 'thinking_delta', 'thinking': ' after'}
        expected = {**block, 'thinking': 'before after', 'signature': 'complete-signature'}
    else:
        field = 'content' if kind == 'compaction' else 'text'
        block = {'type': kind, field: ''}
        first_delta = {'type': kind + '_delta', field: 'before'}
        next_delta = {'type': kind + '_delta', field: ' after'}
        expected = {**block, field: 'before after'}
    phase = 0
    seen = []
    def handle(req):
        body = json.loads(req.content); key = req.headers.get('x-api-key')
        seen.append((phase, key, body))
        if phase == 0:
            return stream('msg_pause', [
                rt.event('content_block_start', index=0, content_block={'type': 'text', 'text': 'fact'}),
                rt.event('content_block_delta', index=0, delta={'type': 'citations_delta', 'citation': citation}),
                rt.event('content_block_stop', index=0),
                rt.event('content_block_start', index=1, content_block=block),
                rt.event('content_block_delta', index=1, delta=first_delta),
                rt.event('content_block_stop', index=1, incomplete=True)], token='resume-A')
        if phase == 1:
            if body.get('thread'): return error()
            assert key == 'fake-upstream-key' and body['resumption']['token'] == 'resume-A'
            assert body['messages'][-1] == {'role': 'assistant', 'content': [prefix]}
            events = [rt.event('content_block_start', index=0, content_block=block),
                      rt.event('content_block_delta', index=0, replayed=True, delta=first_delta),
                      rt.event('content_block_delta', index=0, delta=next_delta)]
            if kind == 'thinking':
                events += [rt.event('content_block_delta', index=0, delta={'type': 'signature_delta', 'signature': 'old-signature'}),
                           rt.event('content_block_delta', index=0, delta={'type': 'signature_delta', 'signature': 'complete-signature'})]
            events.append(rt.event('content_block_stop', index=0))
            return stream('msg_resumed', events)
        if phase == 2 and key == 'fake-upstream-key': return error(529, 'overloaded')
        if body.get('thread'): return error()
        assert key == 'fake-b'
        if phase == 2:
            assert body['resumption'] == {'type': 'enabled'}
        assert body['messages'][1]['content'] == [prefix, expected]
        assert len(body['messages']) == (3 if phase == 2 else 5)
        return httpx.Response(200, json=rt.answer('msg_after' if phase == 2 else 'msg_final'))
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as mock:
        upstream.set_client(mock)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url='http://audit') as client:
            first = await client.post('/v1/messages', json=initial(True), headers=rt.client_headers())
            assert first.status_code == 200
            record = store.lookup(c._key({}, 'audit', 'message', 'msg_pause'), api_key_name='audit')
            assert not c._metadata(record)['complete']
            open_block = c._metadata(record)['state']['open']
            assert open_block and open_block['incomplete']
            assert c.plan(tail('msg_pause'), 'audit', [(registry.all_channels()[0], 'claude-opus-5-5')]).portable is None
            phase = 1
            second_body = resume(); second_body['stream'] = True
            second = await client.post('/v1/messages', json=second_body, headers=rt.client_headers())
            assert second.status_code == 200, second.text
            rt.add_second_channel()
            phase = 2
            third_body = tail('msg_resumed')
            third_body['resumption'] = {'type': 'enabled'}
            if kind == 'tool_use':
                third_body['messages'][0]['content'] = [{'type': 'tool_result', 'tool_use_id': 'toolu_resume', 'content': 'done'}]
            third = await client.post('/v1/messages', json=third_body, headers=rt.client_headers())
            assert third.status_code == 200, third.text
            phase = 3
            fourth = await client.post('/v1/messages', json=tail('msg_after'), headers=rt.client_headers())
            assert fourth.status_code == 200, fourth.text
    assert len(seen) == 7
    assert all(key == 'fake-upstream-key' for phase, key, _ in seen if phase < 2)


@pytest.mark.asyncio
@pytest.mark.parametrize('streaming', [False, True])
@pytest.mark.parametrize('stateless', [False, True])
async def test_three_turn_complete_resume_keeps_original_request_once(streaming, stateless):
    seen = []
    phase = 0
    def handle(req):
        body = json.loads(req.content); seen.append(body)
        if phase < 2:
            mid = 'msg_pause' if phase == 0 else 'msg_resumed'
            text = 'prefix' if phase == 0 else 'suffix'
            if streaming:
                return stream(mid, [rt.event('content_block_start', index=0, content_block={'type': 'text', 'text': text}),
                                    rt.event('content_block_stop', index=0)], token='resume-A' if phase == 0 else None)
            return httpx.Response(200, json=paused(mid, [{'type': 'text', 'text': text}]) if phase == 0 else rt.answer(mid, text))
        if body.get('thread'): return error()
        assert len(body['messages']) == 3
        assert body['messages'][1]['content'] == [{'type': 'text', 'text': 'prefix'}, {'type': 'text', 'text': 'suffix'}]
        return httpx.Response(200, json=rt.answer('msg_final'))
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as mock:
        upstream.set_client(mock)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url='http://audit') as client:
            continuation = {**resume(), 'stream': streaming}
            if stateless:
                continuation.pop('thread')
                continuation['messages'] = initial()['messages'] + [{'role': 'assistant', 'content': [{'type': 'text', 'text': 'prefix'}]}]
            for phase, body in enumerate([initial(streaming), continuation, tail('msg_resumed')]):
                response = await client.post('/v1/messages', json=body, headers=rt.client_headers())
                assert response.status_code == 200, response.text
    assert len(seen) == 4


@pytest.mark.asyncio
@pytest.mark.parametrize('patch', [{'apiKey': 'fake-new-account'}, {'baseUrl': 'https://other.invalid'}, {'apiPath': '/new/v1/messages'}])
async def test_credential_edit_fences_token_but_full_history_heals_for_next_turns(patch):
    seen = []; phase = 0
    def handle(req):
        body = json.loads(req.content); seen.append((phase, str(req.url), req.headers.get('x-api-key'), body))
        if phase == 0: return httpx.Response(200, json=paused('msg_pause', [{'type': 'text', 'text': 'complete'}]))
        assert 'resumption' not in body and 'thread' not in body
        assert len(body['messages']) == (3 if phase == 2 else 5)
        return httpx.Response(200, json=rt.answer('msg_healed' if phase == 2 else 'msg_final'))
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as mock:
        upstream.set_client(mock)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url='http://audit') as client:
            assert (await client.post('/v1/messages', json=initial(), headers=rt.client_headers())).status_code == 200
            before = c.account_identity(registry.all_channels()[0])
            registry.update_api_channel('audit-cc', patch)
            phase = 1
            denied = await client.post('/v1/messages', json=resume(), headers=rt.client_headers())
            assert denied.status_code == 400 and len(seen) == 1
            assert c.account_identity(registry.all_channels()[0]) != before
            phase = 2
            healed = await client.post('/v1/messages', json=tail('msg_pause'), headers=rt.client_headers())
            assert healed.status_code == 200, healed.text
            # Another edit demonstrates that the rebuilt response is a fresh full chain.
            registry.update_api_channel('audit-cc', {'apiKey': 'fake-next-account'})
            phase = 3
            last = await client.post('/v1/messages', json=tail('msg_healed'), headers=rt.client_headers())
            assert last.status_code == 200, last.text
    assert len(seen) == 3


@pytest.mark.asyncio
@pytest.mark.parametrize('expired', [False, True])
async def test_container_resume_rebuild_pins_owner_and_respects_expiry_over_four_turns(expired):
    container = {'id': 'container-A', 'expires_at': (datetime.now(timezone.utc) + timedelta(days=-1 if expired else 1)).isoformat()}
    phase = 0; seen = []
    def handle(req):
        body = json.loads(req.content); key = req.headers.get('x-api-key'); seen.append((phase, key, body))
        assert key == 'fake-upstream-key'
        if phase == 0: return httpx.Response(200, json=paused('msg_pause', [{'type': 'text', 'text': 'prefix'}], container=container))
        if phase == 3: return error(529, 'overloaded')
        if body.get('thread'): return error()
        if phase == 1:
            assert ('container' not in body) if expired else body['container'] == 'container-A'
            assert body['resumption']['token'] == 'resume-A'
            return httpx.Response(200, json=rt.answer('msg_resumed', 'suffix'))
        assert len(body['messages']) == 3
        return httpx.Response(200, json=rt.answer('msg_third'))
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as mock:
        upstream.set_client(mock)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url='http://audit') as client:
            assert (await client.post('/v1/messages', json=initial(), headers=rt.client_headers())).status_code == 200
            rt.add_second_channel(first=False)
            for phase, body in [(1, resume()), (2, tail('msg_resumed'))]:
                response = await client.post('/v1/messages', json=body, headers=rt.client_headers())
                assert response.status_code == 200, response.text
            phase = 3
            final = await client.post('/v1/messages', json=tail('msg_third'), headers=rt.client_headers())
            assert final.status_code == 503
    assert len(seen) == 6


@pytest.mark.asyncio
@pytest.mark.parametrize('exact', [False, True])
async def test_reporting_system_exact_match_survives_three_turn_fallback(exact):
    reporting = c.REPORTING_SYSTEM if exact else c.REPORTING_SYSTEM[:90] + ' My complete replacement system.'
    phase = 0; seen = []
    def handle(req):
        body = json.loads(req.content); seen.append(body)
        if phase == 0: return httpx.Response(200, json=rt.answer('msg_anchor'))
        if body.get('thread'): return error()
        if exact:
            assert 'Test instructions' in json.dumps(body['system'])
            assert body['system'][-1]['text'] == reporting
        else:
            assert body['system'] in (reporting, [{'type': 'text', 'text': reporting}])
            assert 'Test instructions' not in json.dumps(body['system'])
        return httpx.Response(200, json=rt.answer('msg_second' if phase == 1 else 'msg_third'))
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as mock:
        upstream.set_client(mock)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url='http://audit') as client:
            for phase, body in enumerate([initial(), {**tail('msg_anchor'), 'system': reporting}, tail('msg_second')]):
                response = await client.post('/v1/messages', json=body, headers=rt.client_headers())
                assert response.status_code == 200, response.text
    assert len(seen) == 5


def configure_oauth():
    config.update(lambda cfg: cfg.update(channels=[], oauthAccounts=[{
        'provider': 'claude', 'email': 'recovery@example.test', 'access_token': 'fake-at-A',
        'refresh_token': 'fake-rt-A', 'expired': '2999-01-01T00:00:00Z', 'enabled': True,
        'generationId': 'recovery-oauth-generation', 'claude_account_uuid': 'account-A',
        'claude_organization_uuid': 'org-A', 'models': ['claude-opus-5-5']}]))
    registry.rebuild_from_config()


@pytest.mark.asyncio
async def test_oauth_refresh_same_verified_account_retains_resume_and_history():
    configure_oauth()
    phase = 0; seen = []
    def handle(req):
        body = json.loads(req.content); seen.append((req.headers['authorization'], body))
        if phase == 0: return httpx.Response(200, json=paused('msg_pause', [{'type': 'text', 'text': 'prefix'}]))
        assert req.headers['authorization'] == 'Bearer fake-at-refreshed'
        if phase == 1:
            assert body['resumption']['token'] == 'resume-A'
            return httpx.Response(200, json=rt.answer('msg_resumed', 'suffix'))
        if body.get('thread'): return error()
        assert len(body['messages']) == 3
        return httpx.Response(200, json=rt.answer('msg_final'))
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as mock:
        upstream.set_client(mock)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url='http://audit') as client:
            assert (await client.post('/v1/messages', json=initial(), headers=rt.client_headers())).status_code == 200
            owner = c.account_identity(registry.all_channels()[0])
            config.update(lambda cfg: cfg['oauthAccounts'][0].update(access_token='fake-at-refreshed'))
            assert owner == c.account_identity(registry.all_channels()[0])
            for phase, body in [(1, resume()), (2, tail('msg_resumed'))]:
                response = await client.post('/v1/messages', json=body, headers=rt.client_headers())
                assert response.status_code == 200, response.text
    assert len(seen) == 4


@pytest.mark.asyncio
@pytest.mark.parametrize('opaque', [False, True])
async def test_oauth_account_switch_during_build_never_sends_old_opaque(monkeypatch, opaque):
    configure_oauth()
    phase = 0; seen = []
    def handle(req):
        body = json.loads(req.content); seen.append((req.headers['authorization'], body))
        if phase == 0: return httpx.Response(200, json=paused('msg_pause', [{'type': 'text', 'text': 'prefix'}]))
        assert req.headers['authorization'] == 'Bearer fake-at-B'
        assert 'thread' not in body and 'resumption' not in body
        return httpx.Response(200, json=rt.answer('msg_new'))
    original = oauth_manager.ensure_channel_token
    changed = False
    async def ensure(ch):
        nonlocal changed
        if phase and not changed:
            changed = True
            config.update(lambda cfg: cfg['oauthAccounts'][0].update(access_token='fake-at-B', claude_account_uuid='account-B'))
        return await original(ch)
    monkeypatch.setattr(oauth_manager, 'ensure_channel_token', ensure)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as mock:
        upstream.set_client(mock)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url='http://audit') as client:
            assert (await client.post('/v1/messages', json=initial(), headers=rt.client_headers())).status_code == 200
            phase = 1
            response = await client.post('/v1/messages', json=resume() if opaque else tail('msg_pause'), headers=rt.client_headers())
            assert response.status_code == (400 if opaque else 200), response.text
    assert len(seen) == (1 if opaque else 2)


@pytest.mark.asyncio
async def test_eof_after_pause_token_can_resume_partial_then_recover_history():
    block = {'type': 'tool_use', 'id': 'toolu_eof', 'name': 'cc_sess_native', 'input': {}}
    phase = 0; seen = []
    def handle(req):
        body = json.loads(req.content); seen.append(body)
        if phase == 0:
            return stream('msg_pause', [
                rt.event('content_block_start', index=0, content_block=block),
                rt.event('content_block_delta', index=0, delta={'type': 'input_json_delta', 'partial_json': '{"x":'}),
                rt.event('content_block_stop', index=0, incomplete=True)], token='resume-A', stop=False)
        if phase == 1:
            return stream('msg_resumed', [
                rt.event('content_block_start', index=0, content_block=block),
                rt.event('content_block_delta', index=0, replayed=True, delta={'type': 'input_json_delta', 'partial_json': '{"x":'}),
                rt.event('content_block_delta', index=0, delta={'type': 'input_json_delta', 'partial_json': '1}'}),
                rt.event('content_block_stop', index=0)])
        if body.get('thread'): return error()
        assert body['messages'][1]['content'] == [{**block, 'input': {'x': 1}}]
        return httpx.Response(200, json=rt.answer('msg_final'))
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as mock:
        upstream.set_client(mock)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url='http://audit') as client:
            first = await client.post('/v1/messages', json=initial(True), headers=rt.client_headers())
            assert 'upstream stream ended without a terminal response event' in first.text
            rec = store.lookup(c._key({}, 'audit', 'token', 'resume-A'), api_key_name='audit')
            assert not c._metadata(rec)['complete'] and c._record_request(rec)
            # Simulate the original account becoming healthy after the transport
            # cooldown; opaque state must not bypass cooldown or move to B.
            from src import cooldown
            cooldown.clear(registry.all_channels()[0].key)
            for phase, body in [(1, {**resume(), 'stream': True}), (2, tail('msg_resumed'))]:
                response = await client.post('/v1/messages', json=body, headers=rt.client_headers())
                assert response.status_code == 200, response.text
    assert len(seen) == 4


@pytest.mark.asyncio
@pytest.mark.parametrize('streaming', [False, True])
async def test_large_json_sse_citations_and_compaction_survive_three_turns(streaming):
    text = ''.join(f'{i:06x}:较长响应。' for i in range(60000))
    citation = {'type': 'char_location', 'cited_text': 'fact', 'document_index': 0,
                'document_title': 'doc', 'start_char_index': 0, 'end_char_index': 4}
    blocks = [{'type': 'text', 'text': text, 'citations': [citation]},
              {'type': 'compaction', 'content': 'real summary'},
              {'type': 'redacted_thinking', 'data': 'opaque-redacted'},
              {'type': 'server_tool_use', 'id': 'srv_1', 'name': 'web_search', 'input': {'query': 'fact'}},
              {'type': 'web_search_tool_result', 'tool_use_id': 'srv_1', 'content': [{'type': 'web_search_result', 'url': 'https://invalid.test', 'title': 't', 'encrypted_content': 'opaque-result'}]}]
    phase = 0; seen = []
    def handle(req):
        body = json.loads(req.content); seen.append(body)
        if phase == 0:
            msg = rt.answer('msg_large'); msg['content'] = blocks
            if not streaming: return httpx.Response(200, json=msg)
            events = [rt.event('message_start', message={**msg, 'content': [], 'stop_reason': None}),
                      rt.event('content_block_start', index=0, content_block={'type': 'text', 'text': ''}),
                      rt.event('content_block_delta', index=0, delta={'type': 'text_delta', 'text': text}),
                      rt.event('content_block_delta', index=0, delta={'type': 'citations_delta', 'citation': citation}),
                      rt.event('content_block_stop', index=0),
                      rt.event('content_block_start', index=1, content_block={'type': 'compaction', 'content': ''}),
                      rt.event('content_block_delta', index=1, delta={'type': 'compaction_delta', 'content': 'real summary'}),
                      rt.event('content_block_stop', index=1)]
            for i, block in enumerate(blocks[2:], 2):
                events += [rt.event('content_block_start', index=i, content_block=block), rt.event('content_block_stop', index=i)]
            events += [rt.event('message_delta', delta={'stop_reason': 'end_turn'}, usage={'output_tokens': 1000}), rt.event('message_stop')]
            wire = b''.join(events)
            return httpx.Response(200, headers={'content-type': 'text/event-stream'},
                                  stream=rt.helpers.ChunkedByteStream([wire[i:i+65537] for i in range(0, len(wire), 65537)]))
        if body.get('thread'): return error()
        assert body['messages'][1]['content'] == blocks
        assert len(body['messages']) == (3 if phase == 1 else 5)
        return httpx.Response(200, json=rt.answer('msg_next' if phase == 1 else 'msg_final'))
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as mock:
        upstream.set_client(mock)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url='http://audit') as client:
            for phase, body in enumerate([initial(streaming), tail('msg_large'), tail('msg_next')]):
                response = await client.post('/v1/messages', json=body, headers=rt.client_headers())
                assert response.status_code == 200, response.text[:1000]
    assert len(text.encode()) > 1000000 and len(seen) == 5


@pytest.mark.asyncio
@pytest.mark.parametrize('token_source', ['fallback_credit_token', 'resumption'])
async def test_fallback_credit_preserves_owner_and_later_history(token_source):
    phase = 0; seen = []
    def handle(req):
        body = json.loads(req.content); key = req.headers.get('x-api-key'); seen.append((phase, key, body))
        if phase == 0:
            msg = rt.answer('msg_anchor')
            msg['stop_details'] = {token_source: 'credit-A' if token_source == 'fallback_credit_token' else {'type': 'available_on_other_model', 'token': 'credit-A'}}
            return httpx.Response(200, json=msg)
        if phase == 1:
            assert key == 'fake-upstream-key' and body['fallback_credit_token'] == 'credit-A'
            return httpx.Response(200, json=rt.answer('msg_fallback'))
        if key == 'fake-upstream-key': return error(529, 'overloaded')
        assert 'fallback_credit_token' not in body and 'thread' not in body
        assert len(body['messages']) == 5
        return httpx.Response(200, json=rt.answer('msg_final'))
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as mock:
        upstream.set_client(mock)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url='http://audit') as client:
            assert (await client.post('/v1/messages', json=initial(), headers=rt.client_headers())).status_code == 200
            rt.add_second_channel(first=False)
            for phase, body in [(1, {**tail('msg_anchor'), 'fallback_credit_token': 'credit-A'}), (2, tail('msg_fallback'))]:
                response = await client.post('/v1/messages', json=body, headers=rt.client_headers())
                assert response.status_code == 200, response.text
    assert len(seen) == 4


@pytest.mark.asyncio
async def test_private_state_cannot_be_injected_and_store_history_api_isolated():
    body = initial()
    body.update({c._OWNER: 'attacker', c._REQUIRED_OWNER: 'attacker',
                 c._INHERITED: {'state': {'container': 'invented'}},
                 c._ANCESTOR: {'input_items': [{'type': 'claude_request', 'body': {'messages': [{'role': 'user', 'content': 'invented'}]}}]}})
    calls = []
    def handle(req):
        wire = json.loads(req.content); calls.append(wire)
        assert not any(key.startswith('_parrot_claude') for key in wire)
        return httpx.Response(200, json=rt.answer('msg_private'))
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as mock:
        upstream.set_client(mock)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url='http://audit') as client:
            assert (await client.post('/v1/messages', json=body, headers=rt.client_headers())).status_code == 200
            ref = c._key({}, 'audit', 'message', 'msg_private')
            rec = store.lookup(ref, api_key_name='audit')
            assert c._metadata(rec)['owner'] == c.account_identity(registry.all_channels()[0])
            assert not c._metadata(rec)['state']['container']
            config.update(lambda cfg: cfg['apiKeys'].update(other={'key': 'other-fake-key'}))
            for same in (False, True):
                headers = rt.client_headers() if same else {'x-api-key': 'other-fake-key'}
                get = await client.get('/v1/responses/' + ref, headers=headers)
                response = await client.post('/v1/responses', json={'model': body['model'], 'previous_response_id': ref, 'input': 'next'}, headers=headers)
                assert get.status_code == 404
                assert response.status_code == (400 if same else 403), response.text
                assert 'Test instructions' not in response.text
    assert len(calls) == 1


def test_store_disable_stops_new_history_not_existing_reads():
    ch = registry.all_channels()[0]
    c.observe(ch, initial(), rt.answer('msg_kept'), principal='audit', model=ch.models[0]['real'], complete=True)
    config.update(lambda cfg: cfg.setdefault('openai', {}).setdefault('store', {}).update(enabled=False))
    assert c.plan(tail('msg_kept'), 'audit', [(ch, 'claude-opus-5-5')]).portable is not None
    c.observe(ch, initial(), rt.answer('msg_not_stored'), principal='audit', model='claude-opus-5-5', complete=True)
    with pytest.raises(store.ResponseNotFound):
        store.lookup(c._key({}, 'audit', 'message', 'msg_not_stored'), api_key_name='audit')


@pytest.mark.asyncio
async def test_cno_original_message_id_alias_tracks_resumed_whole_answer_four_turns():
    phase = 0; seen = []
    def handle(req):
        body = json.loads(req.content); seen.append(body)
        if phase == 0: return httpx.Response(200, json=paused('msg_pause', [{'type': 'text', 'text': 'prefix'}]))
        if phase == 1: return httpx.Response(200, json=rt.answer('msg_resumed', 'suffix'))
        if body.get('thread'): return error()
        assert body['messages'][1]['content'] == [{'type': 'text', 'text': 'prefix'}, {'type': 'text', 'text': 'suffix'}]
        assert len(body['messages']) == (3 if phase == 2 else 5)
        return httpx.Response(200, json=rt.answer('msg_alias_next' if phase == 2 else 'msg_final'))
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as mock:
        upstream.set_client(mock)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url='http://audit') as client:
            # Cno does not emit the resumed message_start: use its original id.
            for phase, body in enumerate([initial(), resume(), tail('msg_pause'), tail('msg_alias_next')]):
                response = await client.post('/v1/messages', json=body, headers=rt.client_headers())
                assert response.status_code == 200, response.text
            old_token = store.lookup(c._key({}, 'audit', 'token', 'resume-A'), api_key_name='audit')
            assert old_token.output_items[0]['content'] == [{'type': 'text', 'text': 'prefix'}]
    assert len(seen) == 6


@pytest.mark.asyncio
async def test_resume_can_abandon_incomplete_tool_as_k0s_without_inventing_execution():
    block = {'type': 'tool_use', 'id': 'toolu_abandoned', 'name': 'cc_sess_native', 'input': {}}
    phase = 0; seen = []
    def handle(req):
        body = json.loads(req.content); seen.append(body)
        if phase == 0:
            return stream('msg_pause', [rt.event('content_block_start', index=0, content_block=block),
                rt.event('content_block_delta', index=0, delta={'type': 'input_json_delta', 'partial_json': '{"x":'}),
                rt.event('content_block_stop', index=0, incomplete=True)], token='resume-A')
        if phase == 1:
            return stream('msg_resumed', [rt.event('content_block_start', index=0, content_block={'type': 'text', 'text': 'alternative answer'}),
                                        rt.event('content_block_stop', index=0)])
        if body.get('thread'): return error()
        assert body['messages'][1]['content'] == [{'type': 'text', 'text': 'alternative answer'}]
        return httpx.Response(200, json=rt.answer('msg_final'))
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as mock:
        upstream.set_client(mock)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url='http://audit') as client:
            for phase, body in enumerate([initial(True), {**resume(), 'stream': True}, tail('msg_pause')]):
                response = await client.post('/v1/messages', json=body, headers=rt.client_headers())
                assert response.status_code == 200, response.text
            rec = store.lookup(c._key({}, 'audit', 'message', 'msg_resumed'), api_key_name='audit')
            assert c._metadata(rec)['state']['abandoned'][0]['input_json'] == '{"x":'
            assert c._metadata(rec)['complete']
    assert len(seen) == 4


@pytest.mark.asyncio
@pytest.mark.parametrize('kind', ['unknown_delta', 'invalid_json', 'unsigned_thinking'])
async def test_unproven_content_stays_original_account_instead_of_fake_full_history(kind):
    phase = 0; seen = []
    def handle(req):
        body = json.loads(req.content); key = req.headers.get('x-api-key'); seen.append((key, body))
        assert key == 'fake-upstream-key'
        if phase == 0:
            if kind == 'unsigned_thinking':
                msg = rt.answer('msg_uncertain'); msg['content'] = [{'type': 'thinking', 'thinking': 'not signed'}]
                return httpx.Response(200, json=msg)
            block = {'type': 'text', 'text': ''} if kind == 'unknown_delta' else {'type': 'tool_use', 'id': 'toolu_bad', 'name': 'cc_sess_native', 'input': {}}
            delta = {'type': 'future_content_delta', 'value': 'not understood'} if kind == 'unknown_delta' else {'type': 'input_json_delta', 'partial_json': '{"x":'}
            return stream('msg_uncertain', [rt.event('content_block_start', index=0, content_block=block),
                rt.event('content_block_delta', index=0, delta=delta), rt.event('content_block_stop', index=0)])
        return error(529, 'overloaded')
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as mock:
        upstream.set_client(mock)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url='http://audit') as client:
            first = await client.post('/v1/messages', json=initial(kind != 'unsigned_thinking'), headers=rt.client_headers())
            assert first.status_code == 200
            rt.add_second_channel(first=False)
            p = c.plan(tail('msg_uncertain'), 'audit', [(ch, 'claude-opus-5-5') for ch in registry.all_channels()])
            assert p.portable is None and p.local is None
            phase = 1
            response = await client.post('/v1/messages', json=tail('msg_uncertain'), headers=rt.client_headers())
            assert response.status_code == 503, response.text
    assert len(seen) == 2
