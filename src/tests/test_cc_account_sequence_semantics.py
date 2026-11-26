"""Input-turn attribution, checked against CC 2.1.331 wire samples."""
import copy
import json
import re
from pathlib import Path

import httpx
import pytest

from src.tests.test_cc331_account_switch_ids import (
    setup_runtime, fresh_wire_sessions, native_body, client_headers, message,
    capture, counters, prompt, assert_wire, set_billing, SID, PID, MODEL,
)
from src import state_db, upstream
from src.channel import registry
from src.transform import cc_mimicry as cc, cc_account_isolation as isolation
import server

CORPUS = Path('/opt/src-space/rev/cc-rev/corpus/v2.1.331-full')


def positioned(body, p, t, *, pid=PID, origin='human'):
    set_billing(body, pid, num=p)
    text = body['system'][0]['text']
    text = re.sub(r'cc_turn_index=\d+', f'cc_turn_index={t}', text)
    body['system'][0]['text'] = re.sub(r'cc_turn_origin=[^;]+', 'cc_turn_origin=' + origin, text)
    body[cc.PARROT_CC_SESSION_ID_KEY] = SID
    return body


async def build(body):
    req = await registry.all_channels()[0].build_upstream_request(body, MODEL)
    return req, capture(httpx.Request('POST', req.url, headers=req.headers, content=req.body))


@pytest.mark.asyncio
async def test_official_mcp_pair_keeps_both_input_indices():
    paths = [CORPUS / 'bodies_mcp' / f'cc_body_{n}.bin' for n in (2, 3)]
    if not all(p.is_file() for p in paths):
        pytest.skip('local CC wire corpus not mounted')
    wires = []
    for path in paths:
        body = json.loads(path.read_bytes())
        body[cc.PARROT_CC_SESSION_ID_KEY] = SID
        _, wire = await build(body)
        wires.append(wire)
        assert [m['content'] for m in wire['body']['messages']] == [m['content'] for m in body['messages']]
        assert_wire(wire)
    assert [counters(w) for w in wires] == [(1, 1), (1, 1)]
    assert prompt(wires[0]) == prompt(wires[1])


@pytest.mark.asyncio
async def test_official_nonhuman_first_turn_has_zero_human_prompts():
    path = CORPUS / 'bodies_oa' / 'cc_body_1.bin'
    if not path.is_file():
        pytest.skip('local CC wire corpus not mounted')
    body = json.loads(path.read_bytes())
    body[cc.PARROT_CC_SESSION_ID_KEY] = SID
    _, wire = await build(body)
    assert counters(wire) == (0, 1)
    assert_wire(wire)


@pytest.mark.asyncio
@pytest.mark.parametrize('mode', ['native', 'sdk', 'chat', 'responses'])
async def test_question_tool_cycle_repeat_and_identical_new_question(mode):
    tool = {'type': 'tool_use', 'id': 'toolu_sequence', 'name': 'cc_sess_native', 'input': {'n': 1}}
    history = [{'role': 'user', 'content': 'repeat'}]
    bodies = []
    for step in range(3):
        if step == 1:
            history += [{'role': 'assistant', 'content': [tool]},
                        {'role': 'user', 'content': [{'type': 'tool_result', 'tool_use_id': tool['id'], 'content': 'ok'}]}]
        if step == 2:
            history += [{'role': 'assistant', 'content': 'done'}, {'role': 'user', 'content': 'repeat'}]
        if mode in ('native', 'sdk'):
            body = native_body() if mode == 'native' else {'model': MODEL, 'max_tokens': 2048}
            body['messages'] = copy.deepcopy(history)
            if mode == 'native':
                n = 1 if step < 2 else 2
                positioned(body, n, n, pid=PID if n == 1 else '33333333-3333-4333-8333-333333333333')
            bodies.append(body)
        elif mode == 'chat':
            msgs = [{'role': 'user', 'content': 'repeat'}]
            if step:
                msgs += [{'role': 'assistant', 'tool_calls': [{'id': tool['id'], 'type': 'function', 'function': {'name': tool['name'], 'arguments': '{"n":1}'}}]},
                         {'role': 'tool', 'tool_call_id': tool['id'], 'content': 'ok'}]
            if step == 2:
                msgs += [{'role': 'assistant', 'content': 'done'}, {'role': 'user', 'content': 'repeat'}]
            bodies.append({'model': MODEL, 'messages': msgs})
        else:
            items = [{'role': 'user', 'content': 'repeat'}]
            if step:
                items += [{'type': 'function_call', 'call_id': tool['id'], 'name': tool['name'], 'arguments': '{"n":1}'},
                          {'type': 'function_call_output', 'call_id': tool['id'], 'output': 'ok'}]
            if step == 2:
                items += [{'role': 'assistant', 'content': 'done'}, {'role': 'user', 'content': 'repeat'}]
            bodies.append({'model': MODEL, 'input': items})
    seen = []
    def handle(req):
        seen.append(capture(req))
        return httpx.Response(200, json=message(f'msg_seq_{len(seen)}', 'done'))
    path = {'native': '/v1/messages', 'sdk': '/v1/messages', 'chat': '/v1/chat/completions', 'responses': '/v1/responses'}[mode]
    headers = client_headers()
    if mode != 'native':
        headers['user-agent'] = 'test-sdk/1.0'
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as mock:
        upstream.set_client(mock)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url='http://test') as client:
            for body in (bodies[0], bodies[1], bodies[1], bodies[2], bodies[2]):
                response = await client.post(path, json=body, headers=headers)
                assert response.status_code == 200, response.text
    assert [counters(w) for w in seen] == [(1, 1), (1, 1), (1, 1), (2, 2), (2, 2)]
    assert len({prompt(w) for w in seen[:3]}) == 1
    assert prompt(seen[0]) != prompt(seen[3]) == prompt(seen[4])
    for wire in seen:
        assert_wire(wire)


@pytest.mark.asyncio
async def test_automatic_input_turn_does_not_count_as_human_question():
    human = positioned(native_body(), 20, 30)
    auto = positioned(native_body(), 20, 31, pid='33333333-3333-4333-8333-333333333333', origin='task')
    tool = copy.deepcopy(auto)
    tool['messages'] += [{'role': 'assistant', 'content': [{'type': 'tool_use', 'id': 'toolu_auto', 'name': 'cc_sess_native', 'input': {}}]},
                        {'role': 'user', 'content': [{'type': 'tool_result', 'tool_use_id': 'toolu_auto', 'content': 'ok'}]}]
    next_question = positioned(native_body(), 21, 32, pid='44444444-4444-4444-8444-444444444444')
    wires = [(await build(body))[1] for body in (human, auto, tool, next_question)]
    assert [counters(w) for w in wires] == [(1, 1), (1, 2), (1, 2), (2, 3)]
    assert prompt(wires[1]) == prompt(wires[2])


def test_sdk_identical_question_on_two_known_parent_branches_is_not_one_turn():
    first = {'messages': [{'role': 'user', 'content': 'root'}], cc.PARROT_CC_SESSION_ID_KEY: SID}
    initial = isolation.allocate(first, isolation.source(first, 'audit', 'anthropic'), 'account', auxiliary=False)
    for mid in ('msg_left', 'msg_right'):
        isolation.observe(initial, {}, {'id': mid}, success=True)
    def branch(mid):
        body = {'messages': [{'role': 'user', 'content': 'same follow-up'}], 'diagnostics': {'previous_message_id': mid},
                cc.PARROT_CC_SESSION_ID_KEY: SID}
        return isolation.allocate(body, isolation.source(body, 'audit', 'anthropic'), 'account', auxiliary=False)
    left, right, left_retry = branch('msg_left'), branch('msg_right'), branch('msg_left')
    assert left.prompt != right.prompt
    assert (left.prompt_index, left.turn_index) == (2, 2)
    assert (right.prompt_index, right.turn_index) == (3, 3)
    assert (left_retry.prompt, left_retry.prompt_index, left_retry.turn_index) == (left.prompt, 2, 2)


@pytest.mark.asyncio
@pytest.mark.parametrize('as_string', [False, True])
async def test_compaction_message_and_position_are_one_account_local_reference(as_string):
    from src.tests.test_cc331_account_switch_ids import billing_fields
    first = positioned(native_body(), 91, 99)
    req, initial = await build(first)
    isolation.observe(req.cc_isolation, {'request-id': 'req_before_compaction'}, {'id': 'msg_before_compaction'}, success=True)
    next_body = positioned(native_body(), 92, 100, pid='55555555-5555-4555-8555-555555555555')
    next_body['messages'][0]['content'] = 'Keep cc_prev_msg=msg_before_compaction; cc_prev_turn_index=99; in this text'
    next_body['system'][0]['text'] += ' cc_prev_msg=msg_before_compaction; cc_prev_prompt_index=91; cc_prev_turn_index=99;'
    if as_string:
        next_body['system'] = next_body['system'][0]['text'] + '\n' + cc.CLAUDE_CODE_IDENTITY_TEXT
    _, same = await build(copy.deepcopy(next_body))
    fields = billing_fields(same['body'])
    assert fields.get('cc_prev_msg') == 'msg_before_compaction'
    assert (fields.get('cc_prev_prompt_index'), fields.get('cc_prev_turn_index')) == ('1', '1')
    assert counters(same) == (2, 2)
    content = same['body']['messages'][-1]['content']
    text = content if isinstance(content, str) else ''.join(b.get('text', '') for b in content)
    assert text == next_body['messages'][0]['content']
    assert_wire(same)
    registry.update_api_channel('audit-cc', {'apiKey': 'fake-b'})
    _, other = await build(copy.deepcopy(next_body))
    assert counters(other) == (1, 1)
    assert not {'cc_prev_msg', 'cc_prev_prompt_index', 'cc_prev_turn_index'} & billing_fields(other['body']).keys()
    content = other['body']['messages'][-1]['content']
    text = content if isinstance(content, str) else ''.join(b.get('text', '') for b in content)
    assert text == next_body['messages'][0]['content']
    assert_wire(other)


@pytest.mark.asyncio
async def test_compaction_indices_without_verified_message_are_not_forwarded():
    for suffix in ('cc_prev_prompt_index=91; cc_prev_turn_index=99;',
                   'cc_prev_msg=msg_unknown; cc_prev_prompt_index=91; cc_prev_turn_index=99;'):
        body = positioned(native_body(), 92, 100)
        body['system'][0]['text'] += ' ' + suffix
        _, wire = await build(body)
        assert not any(name in wire['billing'] for name in ('cc_prev_msg', 'cc_prev_prompt_index', 'cc_prev_turn_index'))


def test_long_input_session_retains_identity_and_recent_numbers_after_window_eviction():
    def reserve(n):
        body = positioned(native_body(), n + 1, n + 1, pid=f'22222222-2222-4222-8222-{n:012d}')
        body['messages'][0]['content'] = f'question {n}'
        return isolation.allocate(body, isolation.source(body, 'audit', 'anthropic'), 'account', auxiliary=False)
    first = reserve(0)
    for n in range(1, 270):
        current = reserve(n)
        assert (current.session, current.device) == (first.session, first.device)
        assert (current.prompt_index, current.turn_index) == (n + 1, n + 1)
    assert state_db.close()
    state_db.init()
    last, retry = reserve(270), reserve(270)
    assert last == retry
    assert (last.prompt_index, last.turn_index) == (271, 271)
    row = state_db.get_store().get('claude_wire_sessions', last.scope)
    assert len(row['turns']) == len(row['prompts']) == 256
    assert first.sequence_key not in row['turns']
    old = reserve(0)
    assert (old.session, old.device, old.prompt) == (first.session, first.device, first.prompt)
    assert (old.prompt_index, old.turn_index) == (272, 272)
