"""Continuation recovery preserves explicit instructions and account ownership."""
import copy
import json
import httpx
import pytest
from src.tests._isolation import isolate
isolate()
from src.tests import test_cc331_runtime_fixes as existing
from src.tests.test_cc331_runtime_fixes import setup_runtime
from src import upstream, affinity, channel_state
from src.anthropic import continuation as c
from src.channel import registry
from src.openai import store
import server

def tail(anchor='msg_anchor'):
    return {'model': 'claude-opus-5-5', 'max_tokens': 2048, 'stream': False,
            'thread': {'type': 'continue', 'previous_message_id': anchor},
            'messages': [{'role': 'user', 'content': 'followup'}]}

@pytest.mark.asyncio
@pytest.mark.parametrize('known_anchor', [False, True])
async def test_unknown_token_does_not_borrow_another_reference_owner(known_anchor):
    if known_anchor:
        ch = next(iter(registry.all_channels()))
        initial = existing.native_body()
        initial['thread'] = {'type': 'create'}
        c.observe(ch, initial, existing.answer('msg_anchor'), principal='audit', model=initial['model'], complete=True)
        existing.add_second_channel()
        body = tail()
    else:
        body = existing.native_body()
    body['resumption'] = {'type': 'enabled', 'token': 'opaque-from-unobserved-account'}
    seen = []
    def handle(req):
        seen.append({'key': req.headers.get('x-api-key'), 'body': json.loads(req.content)})
        return httpx.Response(400, json={'type': 'error', 'error': {'type': 'invalid_request_error', 'message': 'invalid token'}})
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as mock:
        upstream.set_client(mock)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url='http://audit') as client:
            resp = await client.post('/v1/messages', json=body, headers=existing.client_headers())
    assert seen == []
    assert resp.status_code == 400
    assert resp.headers['x-should-retry'] == 'false'

@pytest.mark.asyncio
@pytest.mark.parametrize('code,message', [
    ('thread_already_continued', 'This thread has already been continued'),
    ('thread_fingerprint_mismatch', 'Thread fingerprint mismatch; differing field(s): system'),
])
async def test_known_recoverable_thread_400_rebuilds_inside_proxy(code, message):
    initial = existing.native_body()
    initial['thread'] = {'type': 'create'}
    seen = []
    def handle(req):
        body = json.loads(req.content)
        seen.append(body)
        if body.get('thread', {}).get('type') == 'create':
            return httpx.Response(200, json=existing.answer('msg_anchor'))
        if body.get('thread'):
            return httpx.Response(400, json={'type': 'error', 'error': {
                'type': 'invalid_request_error', 'message': message, 'details': {'error_code': code}}})
        return httpx.Response(200, json=existing.answer('msg_recovered'))
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as mock:
        upstream.set_client(mock)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url='http://audit') as client:
            first = await client.post('/v1/messages', json=initial, headers=existing.client_headers())
            assert first.status_code == 200
            current = tail()
            plan = c.plan(current, 'audit', [(ch, current['model']) for ch in registry.all_channels()])
            assert plan.portable is not None
            resp = await client.post('/v1/messages', json=current, headers=existing.client_headers())
    assert resp.status_code == 200, resp.text
    assert len(seen) == 3
    assert 'thread' not in seen[-1]
    assert [msg['role'] for msg in seen[-1]['messages']] == ['user', 'assistant', 'user']

@pytest.mark.parametrize('same_owner', [False, True])
def test_duplicate_observation_preserves_owner_and_complete_history(same_owner):
    old = next(iter(registry.all_channels()))
    body = existing.native_body()
    body['thread'] = {'type': 'create'}
    msg = existing.answer('msg_repeated')
    c.observe(old, body, msg, principal='audit', model=body['model'], complete=True)
    ref = c._key(body, 'audit', 'message', msg['id'])
    before = store.lookup(ref, api_key_name='audit')
    replacement = copy.copy(old)
    if not same_owner:
        replacement.state_key = 'api-generation:replacement-for-review'
    unknown = tail('msg_missing_ancestor')
    c.observe(replacement, unknown, msg, principal='audit', model=body['model'], complete=True)
    after = store.lookup(ref, api_key_name='audit')
    binding = affinity.get(ref)
    assert before.input_items and before.channel_key == channel_state.effect_key(old)
    assert after.input_items == before.input_items
    assert after.channel_key == before.channel_key
    assert binding['prompt_cache_key'] == c.account_identity(old)
    plan = c.plan(tail(msg['id']), 'audit', [(old, body['model'])])
    assert plan.portable is not None and plan.owner == c.account_identity(old)

@pytest.mark.asyncio
@pytest.mark.parametrize('system', ['This turn must answer in Chinese.', [{'type': 'text', 'text': 'New instructions'}], []])
async def test_explicit_system_replaces_inherited_system_on_fallback(system):
    initial = existing.native_body()
    initial['thread'] = {'type': 'create'}
    seen = []
    def handle(req):
        body = json.loads(req.content)
        key = req.headers.get('x-api-key')
        seen.append({'key': key, 'body': body})
        if body.get('thread', {}).get('type') == 'create':
            return httpx.Response(200, json=existing.answer('msg_anchor'))
        if key == 'fake-upstream-key':
            return httpx.Response(529, headers={'x-should-retry': 'false'}, json={'type': 'error', 'error': {'type': 'overloaded_error', 'message': 'overloaded'}})
        return httpx.Response(200, json=existing.answer('msg_next'))
    current = tail()
    current['system'] = system
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as mock:
        upstream.set_client(mock)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url='http://audit') as client:
            first = await client.post('/v1/messages', json=initial, headers=existing.client_headers())
            assert first.status_code == 200
            existing.add_second_channel()
            resp = await client.post('/v1/messages', json=current, headers=existing.client_headers())
    assert resp.status_code == 200, resp.text
    assert len(seen) == 3
    assert seen[1]['body']['system'] == current['system']
    assert seen[2]['body']['system'] == current['system']


@pytest.mark.asyncio
@pytest.mark.parametrize('standard_channel', [False, True])
async def test_create_unsupported_is_rebuilt_stateless_with_matching_betas(standard_channel):
    from src import config
    from src.transform import cc_mimicry as cc
    if standard_channel:
        config.update(lambda cfg: cfg['channels'][0].update(cc_mimicry=False))
        registry.rebuild_from_config()
    body = existing.native_body()
    body['thread'] = {'type': 'create'}
    seen = []
    def handle(req):
        payload = json.loads(req.content)
        betas = req.headers.get('anthropic-beta', '')
        seen.append((payload, betas))
        if payload.get('thread') or cc.MESSAGE_THREADS_BETA in betas:
            return httpx.Response(400, headers={'x-should-retry': 'false'}, json={'error': {
                'type': 'invalid_request_error', 'message': 'unsupported request',
                'details': {'error_code': 'thread_unsupported_request'}}})
        return httpx.Response(200, json=existing.answer('msg_stateless'))
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as mock:
        upstream.set_client(mock)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url='http://audit') as client:
            resp = await client.post('/v1/messages', json=body, headers={**existing.client_headers(),
                'anthropic-beta': cc.MESSAGE_THREADS_BETA + ',' + cc.INLINE_TOOLS_BETA})
    assert resp.status_code == 200, resp.text
    assert len(seen) == (1 if standard_channel else 2)
    final, betas = seen[-1]
    assert 'thread' not in final
    assert cc.MESSAGE_THREADS_BETA not in betas
    assert cc.INLINE_TOOLS_BETA in betas
    expected_messages = copy.deepcopy(body['messages'])
    if standard_channel:
        expected_messages[-1]['content'][-1]['cache_control'] = {'type': 'ephemeral'}
    assert final['messages'] == expected_messages
    assert final['tools'][0]['name'] == body['tools'][0]['name']


@pytest.mark.parametrize('string_prefix', [False, True])
def test_repeated_continuation_retains_full_history_and_merges_only_turn_system(string_prefix):
    old = next(iter(registry.all_channels()))
    initial = existing.native_body()
    initial['thread'] = {'type': 'create'}
    if string_prefix:
        initial['system'] = '\n'.join(block['text'] for block in initial['system'])
    c.observe(old, initial, existing.answer('msg_anchor'), principal='audit', model=initial['model'], complete=True)
    current = tail()
    billing = {'type': 'text', 'text': 'x-anthropic-billing-header: cc_version=2.1.331.abc; cc_entrypoint=cli; cch=00000; cc_prompt_id=new;'}
    reporting = {'type': 'text', 'text': c.REPORTING_SYSTEM}
    current['system'] = [billing, reporting]
    plan = c.plan(current, 'audit', [(old, initial['model'])])
    full = c.rebuild(plan, current)
    assert len(full['messages']) == 3
    assert full['system'][0] == billing
    assert 'Test instructions' in json.dumps(full['system'])
    assert full['system'][-1] == reporting
    c.observe(old, current, existing.answer('msg_second'), principal='audit', model=initial['model'], complete=True)
    final = c.plan(tail('msg_second'), 'audit', [(old, initial['model'])]).portable
    assert len(final['messages']) == 5
    assert [msg['role'] for msg in final['messages']] == ['user', 'assistant', 'user', 'assistant', 'user']
    assert final['tools'] == initial['tools']


def test_ingress_cannot_invent_internal_reconstruction_marker():
    from src.transform import cc_mimicry as cc
    body = {'_parrot_cc_wire_context': {'reconstructed': True}}
    cc.capture_cc_headers(body, existing.client_headers())
    assert 'reconstructed' not in body['_parrot_cc_wire_context']
