import copy
import json

import httpx
import pytest

from src.tests.test_cc331_runtime_fixes import setup_runtime, native_body, client_headers, add_second_channel
from src import upstream
from src.protocols.runtime import json_error_for_ingress
import server


@pytest.mark.parametrize('ingress', ['anthropic', 'chat', 'responses'])
@pytest.mark.parametrize('directive', [None, 'true', 'false'])
def test_terminal_retry_details_follow_headers_without_mutating_attempts(ingress, directive):
    original = {'root_cause': {'classification': 'upstream_server_error', 'retryable': True, 'retry_scope': 'request'},
                'attempts': [{'retryable': True, 'retry_scope': 'next_candidate'}]}
    before = copy.deepcopy(original)
    headers = {'X-Should-Retry': directive} if directive else None
    resp = json_error_for_ingress(ingress, 503, 'api_error', 'upstream busy', details=original, headers=headers)
    details = json.loads(resp.body)['error']['details']
    assert details['root_cause']['retryable'] is (directive != 'false')
    assert details['root_cause']['retry_scope'] == ('none' if directive == 'false' else 'request')
    assert details['attempts'] == before['attempts']
    assert original == before


@pytest.mark.asyncio
@pytest.mark.parametrize('second_succeeds', [True, False])
async def test_actual_ingress_no_retry_still_allows_next_account_but_terminal_details_match(setup_runtime, second_succeeds):
    add_second_channel()
    calls = []
    def handle(req):
        calls.append(req.headers.get('x-api-key'))
        if calls[-1] == 'fake-b' and second_succeeds:
            return httpx.Response(200, json={
                'id': 'msg_success', 'type': 'message', 'role': 'assistant', 'model': 'claude-opus-5-5',
                'content': [{'type': 'text', 'text': 'ok'}], 'stop_reason': 'end_turn',
                'usage': {'input_tokens': 10, 'output_tokens': 2}})
        return httpx.Response(529, headers={'x-should-retry': 'false'}, json={
            'type': 'error', 'error': {'type': 'overloaded_error', 'message': 'busy'}})
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as mock:
        upstream.set_client(mock)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url='http://test') as client:
            resp = await client.post('/v1/messages', json=native_body(), headers=client_headers())
    assert calls == ['fake-upstream-key', 'fake-b']
    if second_succeeds:
        assert resp.status_code == 200
    else:
        assert resp.status_code == 503
        assert resp.headers['x-should-retry'] == 'false'
        root = resp.json()['error']['details']['root_cause']
        assert root['retryable'] is False
        assert root['retry_scope'] == 'none'
