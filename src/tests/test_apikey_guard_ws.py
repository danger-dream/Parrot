"""API Key protection at the external Responses and Realtime request boundaries."""
from __future__ import annotations

import asyncio
import json
from collections import OrderedDict
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call

import httpx
import pytest
from websockets.exceptions import InvalidStatus

from src import apikey_guard, scheduler, search_tool_policy
from src.openai import realtime, responses_ws as ws
from src.tests import test_openai_realtime as rt
from src.tests import test_openai_responses_ws as fx
from src.tests._config_isolation import isolated_config
from src.transports.http_runtime import OpenedHttpResponse


pytestmark = pytest.mark.asyncio
PAUSE = apikey_guard.Block(429, "此 API Key 已暂停使用。原因：连续请求参数错误。解禁时间：2026-12-15 10:05:00（北京时间）。", 173)
DISABLED = apikey_guard.Block(403, "此 API Key 已永久禁用。原因：多次触发异常请求保护。如需再次使用，请联系管理员。")
CREATE = {"type": "response.create", "model": "test-model", "input": "test"}


def done(rid):
    return [{"type": "response.created", "response": {"id": rid}},
            {"type": "response.completed", "response": {"id": rid, "output": [],
             "status": "completed", "usage": {"input_tokens": 2, "output_tokens": 1}}}]


@pytest.fixture(autouse=True)
def isolate_replay(monkeypatch):
    monkeypatch.setattr(search_tool_policy, "_REPLAY", OrderedDict())


@pytest.fixture
def env(isolated_config, monkeypatch):
    m = fx._import_modules()
    cfg = fx._setup(m)
    cfg["apiKeys"]["realtime-key"] = {"key": "sk-realtime", "allowedModels": []}
    cfg["apiKeyConcurrency"] = {"enabled": False}
    cfg["concurrency"]["enabled"] = False
    monkeypatch.setattr(m["registry"], "_channels", {})
    fx._make_channel(m)
    blocked = {}
    monkeypatch.setattr(apikey_guard, "restriction", blocked.get)
    monkeypatch.setattr(apikey_guard, "success", AsyncMock())
    monkeypatch.setattr(apikey_guard, "failure", AsyncMock())
    monkeypatch.setattr(ws.notifications, "routing_unavailable", Mock())
    monkeypatch.setattr(ws, "_connect_upstream_ws", AsyncMock(side_effect=AssertionError("unexpected WS connect")))
    monkeypatch.setattr(realtime, "_connect_realtime_upstream", AsyncMock(side_effect=AssertionError("unexpected connect")))
    return SimpleNamespace(m=m, cfg=cfg, blocked=blocked)


async def run(client):
    await asyncio.wait_for(ws.handle_responses_ws(client), 4)
    return [json.loads(frame) for frame in client.sent_texts]


def check_block(event, block):
    assert event["type"] == "error" and event["status"] == block.status
    assert event["error"]["message"] == block.message
    assert event["error"]["code"] == block.code
    assert event.get("retry_after") == block.retry_after


async def test_real_guard_shares_one_key_across_protocols_and_can_be_cleared(isolated_config, monkeypatch):
    from src import apikey_guard_notify
    m = fx._import_modules()
    cfg = fx._setup(m)
    key = "guard-ws-integration"
    cfg["apiKeys"] = {key: {"key": "sk-ws", "allowedModels": []}}
    cfg["apiKeyGuard"] = {"enabled": True, "warn": 1, "stop": 2}
    monkeypatch.setattr(m["registry"], "_channels", {})
    fx._make_channel(m)
    monkeypatch.setattr(apikey_guard_notify, "notify", AsyncMock())
    wire = fx.FakeUpstreamWebSocket(done("recovered"))
    monkeypatch.setattr(ws, "_connect_upstream_ws", AsyncMock(return_value=wire))
    try:
        client = rt.FakeRealtimeWebSocket(authorization="Bearer sk-ws", query_params={})
        await realtime.handle_realtime_ws(client, path="/v1/realtime")
        assert client.close_calls[0][0] == 4400 and apikey_guard.status(key) is None
        trigger = fx.FakeWebSocket({"type": "response.create"})
        await run(trigger)
        assert trigger.close_calls[0][0] == 4400
        row = apikey_guard.status(key)
        assert row["count"] == 2
        event, = await run(fx.FakeWebSocket(CREATE))
        assert event["status"] == 429 and "北京时间" in event["message"]
        assert apikey_guard.status(key) == row and not wire.sent
        assert apikey_guard.clear(key, row["id"])
        assert (await run(fx.SequentialFakeWebSocket(CREATE)))[-1]["type"] == "response.completed"
        assert len(wire.sent) == 1
    finally:
        apikey_guard.forget(key)


@pytest.mark.parametrize("block", [PAUSE, DISABLED])
@pytest.mark.parametrize("endpoint", ["responses", "realtime", "sideband"])
async def test_blocked_handshakes_send_untruncated_errors_without_work(env, monkeypatch, block, endpoint):
    env.blocked.update({"ws-key": block, "realtime-key": block})
    monkeypatch.setattr(ws.apikey_limiter, "acquire", AsyncMock())
    if endpoint == "responses":
        client = fx.FakeWebSocket(CREATE)
        await run(client)
    else:
        client = rt.FakeRealtimeWebSocket()
        await realtime.handle_realtime_ws(client, path="/v1/live", live_call_id="call" if endpoint == "sideband" else None)
    check_block(json.loads(client.sent_texts[0]), block)
    assert client.close_calls[0][0] == 4000 + block.status
    assert len(client.close_calls[0][1].encode()) <= 123
    ws.apikey_limiter.acquire.assert_not_called()
    apikey_guard.failure.assert_not_called()
    apikey_guard.success.assert_not_called()


@pytest.mark.parametrize("fallback", [False, True])
async def test_reused_connection_finishes_inflight_then_blocks_and_recovers(env, monkeypatch, fallback):
    frame = dict(CREATE, stream_id="lane")
    wire = fx.FakeUpstreamWebSocket(done("a") + done("b"))
    connect = AsyncMock(return_value=wire)
    if fallback:
        fx._make_oauth_channel_for_failover(env.m)
        connect.side_effect = InvalidStatus(SimpleNamespace(status_code=426, headers={}, body=b"upgrade unavailable"))
        replies = iter([done("a"), done("b")])

        async def open_http(**kwargs):
            data = b"".join(fx._response_sse_event(event["type"], event) for event in next(replies))
            response = httpx.Response(200, content=data, request=httpx.Request("POST", "https://example.test"))
            return OpenedHttpResponse(ctx=AsyncMock(), response=response, connect_ms=1)

        monkeypatch.setattr(ws, "open_response_with_proxy_chain", AsyncMock(side_effect=open_http))
    monkeypatch.setattr(ws, "_connect_upstream_ws", connect)

    class Client(fx.SequentialFakeWebSocket):
        async def send_text(self, text):
            await super().send_text(text)
            event = json.loads(text)
            if event["type"] == "response.created" and event["response"]["id"] == "a":
                env.blocked["ws-key"] = PAUSE
            elif event["type"] == "error":
                env.blocked.clear()

    client = Client(frame, dict(frame, model="forbidden"), frame)
    events = await run(client)
    assert [e["type"] for e in events] == ["response.created", "response.completed", "error",
                                            "response.created", "response.completed"]
    check_block(events[2], PAUSE)
    assert all(e["stream_id"] == "lane" for e in events)
    assert not client.close_calls
    connect.assert_awaited_once()
    assert (ws.open_response_with_proxy_chain.await_count if fallback else len(wire.sent)) == 2
    assert apikey_guard.success.await_args_list == [call("ws-key")] * 2
    apikey_guard.failure.assert_not_called()


async def test_warmup_cannot_dilute_errors(env, monkeypatch):
    wire = fx.FakeUpstreamWebSocket(done("warmup") + done("answer"))
    monkeypatch.setattr(ws, "_connect_upstream_ws", AsyncMock(return_value=wire))
    events = await run(fx.SequentialFakeWebSocket(dict(CREATE, generate=False), CREATE))
    assert [e["response"]["id"] for e in events if e["type"] == "response.completed"] == ["warmup", "answer"]
    apikey_guard.success.assert_awaited_once_with("ws-key")
    apikey_guard.failure.assert_not_called()


async def test_triggering_create_keeps_original_error_and_is_counted_once(env, monkeypatch):
    wire = fx.FakeUpstreamWebSocket(done("first"))
    monkeypatch.setattr(ws, "_connect_upstream_ws", AsyncMock(return_value=wire))
    apikey_guard.failure.side_effect = lambda key, *_: env.blocked.update({key: DISABLED})
    client = fx.SequentialFakeWebSocket(CREATE, dict(CREATE, tools={}), CREATE)
    events = await run(client)
    assert events[-2]["status"] == 400 and events[-2]["error"]["param"] == "tools"
    check_block(events[-1], DISABLED)
    apikey_guard.failure.assert_awaited_once_with("ws-key", "parameter", "test-model")
    apikey_guard.success.assert_awaited_once_with("ws-key")
    assert len(wire.sent) == 1


@pytest.mark.parametrize("frame, expected", [
    ([], ("format",)), ({"type": "response.create"}, ("parameter",)),
    (dict(CREATE, model="private"), ("forbidden_model", "private")),
    (dict(CREATE, background=True), ("parameter", "test-model")),
    (dict(CREATE, stream_id=[]), ("parameter", "test-model")),
])
async def test_local_frame_errors_only_once(env, frame, expected):
    await run(fx.SequentialFakeWebSocket(frame))
    apikey_guard.failure.assert_awaited_once_with("ws-key", *expected)
    apikey_guard.success.assert_not_called()
    ws._connect_upstream_ws.assert_not_called()


@pytest.mark.parametrize("reused", [False, True])
@pytest.mark.parametrize("reasons, expected", [
    ([], "unknown_model"), (["reasoning_unsupported"], "reasoning"),
    (["reasoning_unsupported", "disabled"], None), (["cooldown"], None), (["protocol_guard"], None),
])
async def test_route_attribution_requires_unambiguous_cause(env, monkeypatch, reused, reasons, expected):
    env.cfg["apiKeys"]["ws-key"]["allowedModels"] = []
    route = scheduler.ScheduleResult([], None, False,
        guard_errors=["local rejection"] if "reasoning_unsupported" in reasons or "protocol_guard" in reasons else [],
        exclusions=[{"channel": str(i), "reason": reason} for i, reason in enumerate(reasons)])
    schedule = scheduler.schedule
    monkeypatch.setattr(scheduler, "schedule", lambda body, **kw: route if body["model"] == "missing" else schedule(body, **kw))
    monkeypatch.setattr(ws, "_connect_upstream_ws", AsyncMock(return_value=fx.FakeUpstreamWebSocket(done("a"))))
    client = fx.SequentialFakeWebSocket(*([CREATE] if reused else []), dict(CREATE, model="missing"))
    events = await run(client)
    assert events[-1]["type"] == "error"
    assert apikey_guard.success.await_count == int(reused)
    if expected:
        apikey_guard.failure.assert_awaited_once_with("ws-key", expected, "missing")
    else:
        apikey_guard.failure.assert_not_called()


async def test_admin_policy_auth_disconnect_and_upstream_errors_are_not_client_errors(env, monkeypatch):
    await run(fx.FakeWebSocket({}, extra_headers={"authorization": "Bearer invalid"}))
    monkeypatch.setattr(ws.local_web_tools, "_settings", lambda: {"hostedMode": "disabled"})
    events = await run(fx.SequentialFakeWebSocket(dict(CREATE, tools=[{"type": "web_search"}])))
    assert "disabled" in events[0]["message"]
    wire = fx.FakeUpstreamWebSocket([done("a")[0], {"type": "response.failed", "response": {
        "id": "a", "error": {"type": "invalid_request_error", "message": "bad request", "code": "invalid_parameter"}}}])
    monkeypatch.setattr(ws, "_connect_upstream_ws", AsyncMock(return_value=wire))
    assert (await run(fx.SequentialFakeWebSocket(CREATE)))[-1]["type"] == "response.failed"
    await run(fx.DisconnectBeforeVisibleWebSocket(CREATE))
    apikey_guard.failure.assert_not_called()
    apikey_guard.success.assert_not_called()


@pytest.mark.parametrize("stage", ["key", "channel", "session", "handshake", "wire", "sse"])
async def test_recheck_after_wait_releases_capacity_without_penalizing_upstream(env, monkeypatch, stage):
    lease = SimpleNamespace(release=AsyncMock())
    wire = fx.FakeUpstreamWebSocket(done("unused"))

    def block_after(point, value=None):
        if stage == point:
            env.blocked["ws-key"] = PAUSE
        return value

    async def prepare(build, *args):
        value = await build
        return block_after("session" if stage != "sse" else "sse", value)

    async def queue(candidates, *_):
        return block_after("channel", candidates[0])

    monkeypatch.setattr(ws.apikey_limiter, "acquire", AsyncMock(side_effect=lambda *_: block_after("key", lease)))
    monkeypatch.setattr(ws.concurrency, "try_acquire", AsyncMock(return_value=stage != "channel"))
    monkeypatch.setattr(ws.concurrency, "acquire_from_candidates", queue)
    monkeypatch.setattr(ws.concurrency, "release", Mock())
    monkeypatch.setattr(ws.turn_queue, "prepare", prepare)
    monkeypatch.setattr(ws.log_db, "record_upstream_dispatch", lambda *a, **kw: block_after("wire"))
    monkeypatch.setattr(ws, "_connect_upstream_ws", AsyncMock(side_effect=lambda *a, **kw: block_after("handshake", wire)))
    monkeypatch.setattr(ws, "open_response_with_proxy_chain", AsyncMock())
    monkeypatch.setattr(ws.finalize_policy, "apply_error_health_effects", Mock())
    if stage == "sse":
        monkeypatch.setattr(ws, "_responses_ws_upstream_transport", lambda _: "sse")
    events = await run(fx.SequentialFakeWebSocket(CREATE))
    assert len(events) == 1
    check_block(events[0], PAUSE)
    assert not wire.sent
    ws.open_response_with_proxy_chain.assert_not_called()
    assert ws._connect_upstream_ws.await_count == int(stage in ("handshake", "wire"))
    lease.release.assert_awaited_once()
    assert ws.concurrency.release.call_count == int(stage != "key")
    assert fx._last_request_log(env.m)["http_status"] == 429
    ws.finalize_policy.apply_error_health_effects.assert_not_called()
    apikey_guard.success.assert_not_called()
    apikey_guard.failure.assert_not_called()


async def test_search_subrequests_do_not_duplicate_ws_success(env, monkeypatch):
    from fastapi.responses import JSONResponse
    from src import failover, search_service
    from src.tests.test_search_tool_policy import reply, request

    async def invoke(route, body, *_args, **_kw):
        name = body["tools"][0]["name"] if failover.run_failover.await_count == 1 else None
        return JSONResponse(reply("responses", name))

    monkeypatch.setattr(failover, "run_failover", AsyncMock(side_effect=invoke))
    monkeypatch.setattr(search_service, "search", AsyncMock(return_value={"query": "Python docs", "results": []}))
    events = await run(fx.SequentialFakeWebSocket(dict(request(), type="response.create")))
    assert events[-1]["type"] == "response.completed"
    assert failover.run_failover.await_count == 2 and search_service.search.await_count == 1
    apikey_guard.success.assert_awaited_once_with("ws-key")
    apikey_guard.failure.assert_not_called()


async def test_reused_turn_stops_after_channel_wait_without_rewriting_first(env, monkeypatch):
    wire = fx.FakeUpstreamWebSocket(done("a") + done("b"))
    monkeypatch.setattr(ws, "_connect_upstream_ws", AsyncMock(return_value=wire))

    async def queue(candidates, *_):
        env.blocked["ws-key"] = DISABLED
        return candidates[0]

    monkeypatch.setattr(ws.concurrency, "acquire_from_candidates", queue)
    events = await run(fx.SequentialFakeWebSocket(CREATE, CREATE))
    assert [event["type"] for event in events] == ["response.created", "response.completed", "error"]
    check_block(events[-1], DISABLED)
    assert len(wire.sent) == 1
    assert fx._last_request_log(env.m)["http_status"] == 403
    apikey_guard.success.assert_awaited_once_with("ws-key")
    apikey_guard.failure.assert_not_called()


@pytest.mark.parametrize("where", ["key", "headers", "success", "upstream"])
async def test_realtime_connection_admission_and_single_success(env, monkeypatch, where):
    rt._install_oauth_channel(env.m, env.cfg)
    lease = SimpleNamespace(release=AsyncMock())

    async def acquire(*_):
        if where == "key":
            env.blocked["realtime-key"] = PAUSE
        return lease

    async def headers(*_, **kw):
        if where == "headers":
            env.blocked["realtime-key"] = PAUSE
        return {}

    monkeypatch.setattr(realtime.apikey_limiter, "acquire", acquire)
    monkeypatch.setattr(realtime, "_build_realtime_headers", headers)
    connect = AsyncMock(return_value=rt.FakeUpstreamWebSocket(), side_effect=OSError() if where == "upstream" else None)
    monkeypatch.setattr(realtime, "_connect_realtime_upstream", connect)
    client = rt.FakeRealtimeWebSocket()
    await asyncio.wait_for(realtime.handle_realtime_ws(client, path="/v1/realtime"), 3)
    lease.release.assert_awaited_once()
    if where in ("key", "headers"):
        connect.assert_not_called()
        check_block(json.loads(client.sent_texts[0]), PAUSE)
    assert apikey_guard.success.await_count == int(where == "success")
    apikey_guard.failure.assert_not_called()


async def test_http_call_rechecks_after_preparing_credentials(env, monkeypatch):
    rt._install_oauth_channel(env.m, env.cfg)

    async def headers(*_, **kw):
        env.blocked["realtime-key"] = PAUSE
        return {}

    monkeypatch.setattr(realtime, "_build_realtime_headers", headers)
    monkeypatch.setattr(realtime, "_post_realtime_call", AsyncMock())
    request = rt._request_for_call(b'{"session":{"model":"allowed"}}')
    with apikey_guard.observation() as outcome:
        response = await realtime.handle_realtime_call(request)
    assert response.status_code == 429 and response.headers["Retry-After"] == str(PAUSE.retry_after)
    assert json.loads(response.body)["error"]["message"] == PAUSE.message and not outcome.kind
    realtime._post_realtime_call.assert_not_called()


async def test_realtime_ws_local_attribution_excludes_unauthenticated(env):
    env.cfg["apiKeys"]["realtime-key"]["allowedModels"] = ["allowed"]
    for params in ({"authorization": None}, {"query_params": {}}, {"query_params": {"model": "private"}}):
        await realtime.handle_realtime_ws(rt.FakeRealtimeWebSocket(**params), path="/v1/realtime")
    assert apikey_guard.failure.await_args_list == [call("realtime-key", "parameter"),
                                                    call("realtime-key", "forbidden_model", "private")]
    apikey_guard.success.assert_not_called()


@pytest.mark.parametrize("body, status, kind, model", [
    (b"{", 400, "format", ""), (b"[]", 400, "format", ""), (b"{}", 400, "parameter", ""),
    (b'{"session":{}}', 400, "parameter", ""),
    (b'{"session":{"model":"private"}}', 403, "forbidden_model", "private"),
    (b'{"session":{"model":"allowed"}}', 400, "", ""),
])
async def test_http_call_only_marks_explicit_local_errors(env, monkeypatch, body, status, kind, model):
    env.cfg["apiKeys"]["realtime-key"]["allowedModels"] = ["allowed"]
    rt._install_oauth_channel(env.m, env.cfg)
    monkeypatch.setattr(realtime, "_build_realtime_headers", AsyncMock(return_value={}))
    monkeypatch.setattr(realtime, "_post_realtime_call", AsyncMock(return_value=httpx.Response(400, content=b"upstream")))
    with apikey_guard.observation() as outcome:
        response = await realtime.handle_realtime_call(rt._request_for_call(body))
    assert response.status_code == status
    assert (outcome.kind, outcome.model) == (kind, model)
    assert realtime._post_realtime_call.await_count == int(not kind)
    apikey_guard.failure.assert_not_called()
    apikey_guard.success.assert_not_called()


@pytest.mark.parametrize('reused', [False, True])
async def test_retired_alias_target_is_not_a_client_mistake(env, monkeypatch, reused):
    env.cfg['apiKeys']['ws-key']['allowedModels'] = []
    env.cfg['modelMapping'] = {'global': {'alias': 'retired-model'}}
    monkeypatch.setattr(ws, '_connect_upstream_ws', AsyncMock(return_value=fx.FakeUpstreamWebSocket(done('a'))))
    client = fx.SequentialFakeWebSocket(*([CREATE] if reused else []), dict(CREATE, model='alias'))
    events = await run(client)
    assert events[-1]['type'] == 'error'
    assert apikey_guard.success.await_count == int(reused)
    apikey_guard.failure.assert_not_called()
