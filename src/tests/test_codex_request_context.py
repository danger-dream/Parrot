"""Codex identity survives candidate copies, retries and compaction responses."""
from __future__ import annotations

import asyncio
import json
import time
import uuid
from types import SimpleNamespace

import httpx
import pytest
from websockets.exceptions import InvalidStatus

from src.tests.test_openai_responses_ws import (
    FakeOAuthHttpWs,
    _call_failover_responses,
    _import_modules,
    _isolate_ws_config,
    _make_oauth_channel_for_failover,
    _setup,
    _valid_encrypted_content,
)
from src.openai import codex_identity, compaction_owner


def _prepare(m, monkeypatch, transport, transform):
    cfg = _setup(m)
    cfg.setdefault("openai", {})["responsesUpstreamWsForOAuth"] = transport == "ws"
    ch = _make_oauth_channel_for_failover(m)
    monkeypatch.setattr(codex_identity, "_THREAD_LOCKS", {})
    if transform in ("rewrite", "both"):
        cfg["promptRules"] = {"enabled": True, "rules": [{
            "id": "context-copy", "name": "context copy", "enabled": True,
            "targets": ["system"],
            "action": {"type": "replace", "mode": "literal", "pattern": "ORIGINAL", "replacement": "REWRITTEN"},
        }]}
    if transform in ("clamp", "both"):
        monkeypatch.setattr(m["failover"].model_metadata, "max_output_tokens", lambda *a, **kw: 64)

    async def token(_):
        return "tok"

    monkeypatch.setattr(m["failover"].oauth_manager, "ensure_valid_token", token)
    return cfg, ch


def _body(anchor, *, stream=False):
    return {"model": "test-model", "input": "hello", "stream": stream,
            "prompt_cache_key": anchor, "instructions": "ORIGINAL", "max_output_tokens": 128}


def _events(output=None):
    return [
        {"type": "response.created", "response": {"id": "resp_context", "model": "test-model"}},
        {"type": "response.completed", "response": {
            "id": "resp_context", "model": "test-model", "status": "completed",
            "output": output or [], "usage": {"input_tokens": 1, "output_tokens": 1},
        }},
    ]


def _sse(events):
    content = "".join("event: " + event["type"] + "\ndata: " + json.dumps(event) + "\n\n" for event in events)
    return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=content.encode())


async def _consume(response):
    assert response.status_code == 200, getattr(response, "body", None)
    if hasattr(response, "body_iterator"):
        return b"".join([chunk async for chunk in response.body_iterator])
    return response.body


def _assert_wire(wire):
    assert not any(key.startswith("_") for key in wire)


@pytest.mark.asyncio
@pytest.mark.parametrize("transport", ["http", "ws"])
@pytest.mark.parametrize("transform", ["none", "rewrite", "clamp", "both"])
@pytest.mark.parametrize("stream", [False, True])
async def test_request_copy_preserves_confirmed_compaction_window(m, monkeypatch, transport, transform, stream):
    _, ch = _prepare(m, monkeypatch, transport, transform)
    anchor = "compaction-" + uuid.uuid4().hex
    compaction = {"type": "compaction", "id": "cmp_" + uuid.uuid4().hex, "encrypted_content": "opaque-cipher"}
    metadata = []

    def output():
        return [compaction] if len(metadata) == 1 else []

    def handle(request):
        _assert_wire(json.loads(request.content))
        metadata.append(json.loads(request.headers["x-codex-turn-metadata"]))
        return _sse(_events(output()))

    class Socket(FakeOAuthHttpWs):
        async def send(self, data, **kwargs):
            wire = json.loads(data)
            _assert_wire(wire)
            metadata.append(json.loads(wire["client_metadata"]["x-codex-turn-metadata"]))
            self._events = [json.dumps(event) for event in _events(output())]
            await super().send(data, **kwargs)

    async def connect(*args, **kwargs):
        return Socket([])

    monkeypatch.setattr(m["failover"], "_connect_oauth_responses_ws", connect)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        monkeypatch.setattr(m["upstream"], "acquire_client", lambda: SimpleNamespace(client=client, release=lambda: None))
        for _ in range(2):
            body = _body(anchor, stream=stream)
            response, _ = await asyncio.wait_for(_call_failover_responses(m, ch, body), timeout=2)
            await _consume(response)
            assert codex_identity.active_thread_turn_queue_count() == 0
            assert body["instructions"] == "ORIGINAL"
            assert body["max_output_tokens"] == 128

    ref = compaction_owner.complete_refs({"output": [compaction]})[0]
    owner = m["state_db"].compaction_owner_load(ref.compaction_id, ref.content_digest)
    assert [item["window_number"] for item in metadata] == [0, 1]
    assert metadata[0]["context_window_id"] != metadata[1]["context_window_id"]
    assert metadata[0]["session_id"] == metadata[1]["session_id"]
    assert metadata[0]["turn_id"] != metadata[1]["turn_id"]
    assert owner["logical_session_id"] == metadata[0]["session_id"]
    assert owner["window_advanced_to"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("transport", ["http", "ws"])
@pytest.mark.parametrize("transform", ["none", "rewrite", "clamp", "both"])
async def test_same_account_retry_preserves_turn_identity(m, monkeypatch, transport, transform):
    _, ch = _prepare(m, monkeypatch, transport, transform)
    monkeypatch.delenv("PARROT_NO_REFRESH", raising=False)

    async def refresh(*args, **kwargs):
        return "tok"

    monkeypatch.setattr(m["failover"].oauth_manager, "force_refresh", refresh)
    snapshots, lease_maps, calls = [], [], []
    original_build = ch.build_upstream_request

    async def build(body, *args, **kwargs):
        req = await original_build(body, *args, **kwargs)
        snapshots.append(req.translator_ctx["codex_identity_snapshot"])
        lease_maps.append(body[codex_identity.TURN_LEASES_KEY])
        _assert_wire(json.loads(req.body))
        return req

    monkeypatch.setattr(ch, "build_upstream_request", build)

    def handle(request):
        calls.append("http")
        if len(calls) == 1:
            return httpx.Response(401, json={"error": {"message": "expired token"}})
        return _sse(_events())

    async def connect(*args, **kwargs):
        calls.append("ws")
        if len(calls) == 1:
            raise InvalidStatus(SimpleNamespace(status_code=401, reason_phrase="Unauthorized",
                headers={}, body=b'{"error":{"message":"expired token"}}'))
        return FakeOAuthHttpWs(_events())

    monkeypatch.setattr(m["failover"], "_connect_oauth_responses_ws", connect)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        monkeypatch.setattr(m["upstream"], "acquire_client", lambda: SimpleNamespace(client=client, release=lambda: None))
        response, _ = await asyncio.wait_for(_call_failover_responses(m, ch, _body(uuid.uuid4().hex)), timeout=2)
        await _consume(response)

    assert codex_identity.active_thread_turn_queue_count() == 0
    assert len(calls) == len(snapshots) == 2
    assert snapshots[0] == snapshots[1]
    assert lease_maps[0] is not lease_maps[1]
    assert all(lease.released for leases in lease_maps for lease in leases.values())


@pytest.mark.asyncio
@pytest.mark.parametrize("transport", ["http", "ws"])
@pytest.mark.parametrize("portable", [False, True])
async def test_failover_contexts_are_shared_per_request_but_isolated_per_account(m, monkeypatch, transport, portable):
    from src.scheduler import ScheduleResult

    cfg, first = _prepare(m, monkeypatch, transport, "both")
    first_account = cfg["oauthAccounts"][0]
    other = _make_oauth_channel_for_failover(m, name="other@example.com")
    cfg["oauthAccounts"].append(first_account)
    monkeypatch.setattr(m["failover"], "_transient_retry_limit", lambda cfg: 0)
    builds, calls = [], []

    def track(channel):
        original = channel.build_upstream_request

        async def build(body, *args, **kwargs):
            req = await original(body, *args, **kwargs)
            snapshot = req.translator_ctx["codex_identity_snapshot"]
            builds.append((channel.key, snapshot, body[codex_identity.ACCOUNT_CONTEXTS_KEY]))
            assert codex_identity.active_thread_turn_queue_count() == 1
            _assert_wire(json.loads(req.body))
            return req

        monkeypatch.setattr(channel, "build_upstream_request", build)

    track(first)
    track(other)

    def handle(request):
        calls.append("http")
        if len(calls) <= 2:
            return httpx.Response(500, json={"error": {"message": "upstream unavailable"}})
        return _sse(_events())

    async def connect(*args, **kwargs):
        calls.append("ws")
        if len(calls) <= 2:
            raise InvalidStatus(SimpleNamespace(status_code=500, reason_phrase="Unavailable",
                headers={}, body=b'{"error":{"message":"upstream unavailable"}}'))
        return FakeOAuthHttpWs(_events())

    monkeypatch.setattr(m["failover"], "_connect_oauth_responses_ws", connect)
    body = _body(uuid.uuid4().hex)
    body["_api_key_name"] = "ws-key"
    if portable:
        body["input"] = [{"type": "reasoning", "encrypted_content": _valid_encrypted_content()},
                         {"type": "message", "role": "user", "content": "hello"}]
    route = ScheduleResult(
        candidates=[(first, "test-model"), (other, "test-model"), (first, "test-model")],
        saturated=[], affinity_hit=False, fp_query=None, client_key="client:1",
        bound_channel_key=first.key if portable else None,
        encrypted_content_count=1 if portable else 0,
    )
    request_id = "context-failover-" + uuid.uuid4().hex
    m["log_db"].insert_pending(request_id, "1.2.3.4", "ws-key", "test-model", False,
        1, 0, {}, body, ingress_protocol="responses")
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        monkeypatch.setattr(m["upstream"], "acquire_client", lambda: SimpleNamespace(client=client, release=lambda: None))
        response = await asyncio.wait_for(m["failover"].run_failover(
            route, body, request_id, "ws-key", "1.2.3.4", False, time.time(), ingress_protocol="responses",
        ), timeout=2)
        await _consume(response)

    assert len(calls) == len(builds) == 3
    assert [item[0] for item in builds] == [first.key, other.key, first.key]
    assert builds[0][1] == builds[2][1]
    assert builds[0][1].owner_digest != builds[1][1].owner_digest
    assert builds[0][1].session_id != builds[1][1].session_id
    assert builds[0][1].turn_id != builds[1][1].turn_id
    contexts = body[codex_identity.ACCOUNT_CONTEXTS_KEY]
    assert len(contexts) == 2
    assert all(item[2] is contexts for item in builds)
    assert codex_identity.active_thread_turn_queue_count() == 0


@pytest.mark.asyncio
@pytest.mark.parametrize('transport', ['http', 'ws'])
@pytest.mark.parametrize('stop', ['timeout', 'disconnect', 'release'])
async def test_contended_turn_admission(m, monkeypatch, transport, stop):
    from src.tests.test_openai_responses_ws import _retry_chain, _attempt_usage
    cfg, ch = _prepare(m, monkeypatch, transport, 'both')
    cfg['timeouts']['total'] = 1 if stop == 'timeout' else 30
    anchor = uuid.uuid4().hex
    busy = {**_body(anchor), '_api_key_name': 'ws-key', '_codex_turn_serialization_required': True}
    await ch.build_upstream_request(busy, 'test-model', ingress_protocol='responses')
    calls = []

    def handle(request):
        calls.append('http')
        return _sse(_events())

    async def connect(*args, **kwargs):
        calls.append('ws')
        return FakeOAuthHttpWs(_events())

    monkeypatch.setattr(m['failover'], '_connect_oauth_responses_ws', connect)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        monkeypatch.setattr(m['upstream'], 'acquire_client', lambda: SimpleNamespace(client=client, release=lambda: None))
        inbox = asyncio.Queue()
        if stop == 'disconnect':
            from src.openai.turn_queue import http_client
            with http_client(inbox.get) as receive:
                inbox.put_nowait({'type': 'http.request', 'body': b'{}'})
                assert (await receive())['body'] == b'{}'
                task = asyncio.create_task(_call_failover_responses(m, ch, _body(anchor)))
        else:
            task = asyncio.create_task(_call_failover_responses(m, ch, _body(anchor)))
        try:
            async with asyncio.timeout(3):
                while not any(e.users == 2 for e in codex_identity._THREAD_LOCKS.values()):
                    assert not task.done(), task.result() if task.done() else None
                    await asyncio.sleep(.005)
                await asyncio.sleep(.035)
                if stop == 'disconnect':
                    inbox.put_nowait({'type': 'http.disconnect'})
                elif stop == 'release':
                    codex_identity.release_request_turn_serialization(busy)
                response, req_id = await task
        finally:
            codex_identity.release_request_turn_serialization(busy)
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    attempt, = _retry_chain(m, req_id)
    assert attempt['session_wait_ms'] >= 30
    assert not codex_identity.active_thread_turn_queue_count()
    if stop == 'release':
        assert calls == [transport] and response.status_code == 200
    else:
        assert not calls and not _attempt_usage(m, req_id) and attempt['dispatched_at'] is None
        assert response.status_code == (499 if stop == 'disconnect' else 504)
        assert attempt['outcome'] == ('client_disconnected' if stop == 'disconnect' else 'queue_timeout')
        row = m['log_db']._get_conn().execute('SELECT status,http_status FROM request_log WHERE request_id=?', (req_id,)).fetchone()
        assert tuple(row) == (('cancelled', 499) if stop == 'disconnect' else ('error', 504))


@pytest.mark.asyncio
@pytest.mark.parametrize('stop', ['timeout', 'disconnect'])
async def test_native_ws_wait_never_dispatches_abandoned_turn(m, monkeypatch, stop):
    from src.tests.test_openai_responses_ws import FakeWebSocket, _retry_chain
    cfg, ch = _prepare(m, monkeypatch, 'ws', 'none')
    cfg['timeouts']['total'] = 1 if stop == 'timeout' else 30
    anchor = uuid.uuid4().hex
    busy = {**_body(anchor), '_api_key_name': 'ws-key', '_codex_turn_serialization_required': True,
            '_client_body_fields': ['prompt_cache_key'], 'client_metadata': {'session_id': anchor}}
    ws = FakeWebSocket({'type': 'response.create', **_body(anchor, stream=True),
                        'client_metadata': {'session_id': anchor}})
    await ch.build_upstream_request(busy, 'test-model', ingress_protocol='responses')
    calls = []

    async def connect(*args, **kwargs):
        calls.append('ws')
        return FakeOAuthHttpWs(_events())

    monkeypatch.setattr(m['responses_ws'], '_connect_upstream_ws', connect)
    task = asyncio.create_task(m['responses_ws'].handle_responses_ws(ws))
    try:
        async with asyncio.timeout(3):
            while not any(e.users == 2 for e in codex_identity._THREAD_LOCKS.values()):
                assert not task.done() and not calls
                await asyncio.sleep(.005)
            await asyncio.sleep(.035)
            if stop == 'disconnect':
                ws._closed.set()
            await task
    finally:
        codex_identity.release_request_turn_serialization(busy)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert not calls and not codex_identity.active_thread_turn_queue_count()
    req_id, status = m['log_db']._get_conn().execute('SELECT request_id,http_status FROM request_log ORDER BY id DESC LIMIT 1').fetchone()
    assert status == (499 if stop == 'disconnect' else 504)
    attempt, = _retry_chain(m, req_id)
    assert attempt['session_wait_ms'] >= 30 and attempt['dispatched_at'] is None
    if stop == 'timeout':
        assert any('session_queue_timeout' in frame for frame in ws.sent_texts)


@pytest.mark.asyncio
@pytest.mark.parametrize('stop', ['timeout', 'disconnect', 'release'])
async def test_reused_ws_queues_only_the_new_turn(m, monkeypatch, stop):
    from src.tests.test_openai_responses_ws import FakeUpstreamWebSocket, _attempt_usage, _retry_chain
    from src.tests.test_protocol_audit_ws_regressions import Client, create, terminal
    cfg, ch = _prepare(m, monkeypatch, 'ws', 'none')
    cfg['timeouts']['total'] = 1 if stop == 'timeout' else 30
    anchor = uuid.uuid4().hex
    meta = {'prompt_cache_key': anchor, 'client_metadata': {'session_id': anchor}}
    busy = {**_body(anchor), **meta, '_api_key_name': 'ws-key', '_codex_turn_serialization_required': True,
            '_client_body_fields': ['prompt_cache_key']}
    ws = Client()
    upstream = FakeUpstreamWebSocket([terminal('first'), terminal('second')])
    connects = []

    async def connect(*args, **kwargs):
        connects.append(True)
        return upstream

    monkeypatch.setattr(m['responses_ws'], '_connect_upstream_ws', connect)
    task = asyncio.create_task(m['responses_ws'].handle_responses_ws(ws))
    try:
        async with asyncio.timeout(4):
            ws.send(create(text='first', **meta))
            await ws.until(lambda event: event['type'] == 'response.completed')
            await ch.build_upstream_request(busy, 'test-model', ingress_protocol='responses')
            ws.send(create(text='second', **meta))
            while not any(e.users == 2 for e in codex_identity._THREAD_LOCKS.values()):
                assert not task.done() and len(upstream.sent) == 1
                await asyncio.sleep(.005)
            await asyncio.sleep(.035)
            if stop == 'release':
                codex_identity.release_request_turn_serialization(busy)
                await ws.until(lambda event: event['type'] == 'response.completed')
            elif stop == 'timeout':
                await ws.until(lambda event: event['type'] == 'error')
            ws.disconnect()
            await task
    finally:
        codex_identity.release_request_turn_serialization(busy)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert not codex_identity.active_thread_turn_queue_count()
    assert len(connects) == 1 and len(upstream.sent) == (2 if stop == 'release' else 1)
    rows = m['log_db']._get_conn().execute('SELECT request_id,status,http_status FROM request_log ORDER BY id DESC LIMIT 2').fetchall()
    req_id, status, http = rows[0]
    assert req_id == rows[1][0] + ':ws:2' and rows[1][1] == 'success'
    attempt, = _retry_chain(m, req_id)
    assert attempt['session_wait_ms'] >= 30
    if stop == 'release':
        assert status == 'success' and attempt['total_ms'] < attempt['attempt_elapsed_ms']
    else:
        assert http == (499 if stop == 'disconnect' else 504)
        assert not _attempt_usage(m, req_id) and attempt['dispatched_at'] is None


@pytest.mark.asyncio
async def test_http_disconnect_while_queued_at_responses_ingress(m, monkeypatch):
    import server
    from src.tests.test_openai_responses_ws import _attempt_usage, _retry_chain

    cfg, ch = _prepare(m, monkeypatch, 'ws', 'none')
    cfg['apiKeyConcurrency'] = {'enabled': True, 'defaultMaxConcurrent': 2}
    anchor = uuid.uuid4().hex
    body = _body(anchor, stream=True)
    busy = {**body, '_api_key_name': 'ws-key', '_client_body_fields': sorted(body),
            '_codex_turn_serialization_required': True}
    await ch.build_upstream_request(busy, 'test-model', ingress_protocol='responses')
    inbox = asyncio.Queue()
    payload = json.dumps(body).encode()
    inbox.put_nowait({'type': 'http.request', 'body': payload[:12], 'more_body': True})
    inbox.put_nowait({'type': 'http.request', 'body': payload[12:]})
    calls = []
    sent = []

    async def send(message):
        sent.append(message)

    async def connect(*args, **kwargs):
        calls.append(True)
        return FakeOAuthHttpWs(_events())

    monkeypatch.setattr(m['failover'], '_connect_oauth_responses_ws', connect)
    scope = {'type': 'http', 'http_version': '1.1', 'scheme': 'http', 'method': 'POST',
             'path': '/v1/responses', 'query_string': b'', 'client': ('127.0.0.1', 12345),
             'headers': [(b'authorization', b'Bearer sk-ws'), (b'content-type', b'application/json')]}
    task = asyncio.create_task(server.app(scope, inbox.get, send))
    try:
        async with asyncio.timeout(3):
            while not any(e.users == 2 for e in codex_identity._THREAD_LOCKS.values()):
                assert not task.done() and not calls, sent
                await asyncio.sleep(.005)
            inbox.put_nowait({'type': 'http.disconnect'})
            await task
    finally:
        codex_identity.release_request_turn_serialization(busy)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert not calls and not codex_identity.active_thread_turn_queue_count()
    req_id, status = m['log_db']._get_conn().execute('SELECT request_id,http_status FROM request_log ORDER BY id DESC LIMIT 1').fetchone()
    assert status == 499 and not _attempt_usage(m, req_id)
    attempt, = _retry_chain(m, req_id)
    assert attempt['session_wait_ms'] is not None and attempt['dispatched_at'] is None
