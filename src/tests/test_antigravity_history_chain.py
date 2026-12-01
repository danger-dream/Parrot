from __future__ import annotations

import json

import pytest

from src.antigravity import request_context as ctx
from src.providers import registry
from src.tests.test_antigravity_oauth import _import_modules
from src.tests.test_antigravity_request_context import channel, MODEL, attempt


@pytest.fixture(autouse=True)
def reset_context():
    ctx.clear_for_tests()
    yield
    ctx.clear_for_tests()


async def complete(ch, request, parts, *, stream=False):
    payload = {"response": {"candidates": [{
        "content": {"role": "model", "parts": parts}, "finishReason": "STOP",
    }]}}
    raw = (("data: " + json.dumps(payload) + "\n\n").encode() if stream else json.dumps(payload).encode())
    restored = await registry.restore_response_bytes(ch, raw, translator_ctx=request.translator_ctx)
    if stream:
        events = [json.loads(line[6:]) for line in restored.decode().splitlines() if line.startswith("data: ")]
        return next(e["response"] for e in events if e["type"] == "response.completed")
    return json.loads(restored)


def labels(request):
    return json.loads(request.body)["request"]["labels"]


@pytest.mark.parametrize("ingress", ["responses", "chat", "anthropic"])
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.asyncio
async def test_parallel_tool_results_continue_same_session(m, monkeypatch, ingress, stream):
    ch = await channel(m, monkeypatch)
    first_body = {"model": MODEL, "_api_key_name": "tenant", "store": False, "stream": stream}
    user = {"role": "user", "content": "Read two files"}
    if ingress == "responses":
        first_body["input"] = [user]
    else:
        first_body.update(messages=[user], max_tokens=100)
    req1 = await ch.build_upstream_request(first_body, MODEL, ingress_protocol=ingress)
    output = await complete(ch, req1, [
        {"functionCall": {"id": "call-one", "name": "read_file", "args": {"path": "one"}}},
        {"functionCall": {"id": "call-two", "name": "read_file", "args": {"path": "two"}}},
    ], stream=stream)
    calls = [item for item in output["output"] if item["type"] == "function_call"]
    assert len(calls) == 2
    body2 = dict(first_body)
    if ingress == "responses":
        body2["input"] = [user, *output["output"], *[
            {"type": "function_call_output", "call_id": item["call_id"], "output": "contents"}
            for item in calls
        ]]
    elif ingress == "chat":
        body2["messages"] = [user, {"role": "assistant", "content": None, "tool_calls": [
            {"id": item["call_id"], "type": "function", "function": {
                "name": item["name"], "arguments": item["arguments"],
            }} for item in calls
        ]}, *[{"role": "tool", "tool_call_id": item["call_id"], "content": "contents"} for item in calls]]
    else:
        body2["messages"] = [user, {"role": "assistant", "content": [
            {"type": "tool_use", "id": item["call_id"], "name": item["name"], "input": json.loads(item["arguments"])}
            for item in calls
        ]}, {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": item["call_id"], "content": "contents"} for item in calls
        ]}]
    req2 = await ch.build_upstream_request(body2, MODEL, ingress_protocol=ingress)
    assert labels(req1)["cascade_id"] == labels(req2)["cascade_id"]
    assert labels(req2)["request_id"].endswith("-1")
    assert int(labels(req2)["last_step_index"]) > int(labels(req1)["last_step_index"])


@pytest.mark.asyncio
async def test_common_tail_does_not_merge_different_conversations(m, monkeypatch):
    ch = await channel(m, monkeypatch)
    def body(topic, tail):
        return {"model": MODEL, "_api_key_name": "tenant", "messages": [
            {"role": "user", "content": topic}, {"role": "assistant", "content": "I understand"}, *tail,
        ]}
    shared = [{"role": "user", "content": "Continue"}]
    first = await ch.build_upstream_request(body("Topic A", shared), MODEL, ingress_protocol="chat")
    await complete(ch, first, [{"text": "OK"}])
    second = await ch.build_upstream_request(body("Topic B", shared), MODEL, ingress_protocol="chat")
    await complete(ch, second, [{"text": "OK"}])
    follow = await ch.build_upstream_request(body("Topic A", shared + [
        {"role": "assistant", "content": "OK"}, {"role": "user", "content": "More detail"},
    ]), MODEL, ingress_protocol="chat")
    assert labels(first)["cascade_id"] != labels(second)["cascade_id"]
    assert labels(follow)["cascade_id"] == labels(first)["cascade_id"]


def test_identical_histories_from_distinct_sessions_remain_ambiguous():
    body = {"input": "hello"}
    response = {"status": "completed", "output": [{"type": "message", "role": "assistant", "content": "hi"}]}
    first, second = attempt(anchor=""), attempt(anchor="")
    ctx.complete_response(first, response, request_body=body)
    ctx.complete_response(second, response, request_body=body)
    follow = {"input": [{"role": "user", "content": "hello"}, *response["output"], {"role": "user", "content": "continue"}]}
    identity = attempt(anchor="", chain_query=ctx.history_chain_query(follow))
    assert identity.cascade not in {first.cascade, second.cascade}


def test_full_history_normalizes_text_and_keeps_instructions_and_model_scope():
    body = {"instructions": "system-a", "input": "hello"}
    response = {"status": "completed", "output": [{"type": "message", "role": "assistant", "content": [
        {"type": "output_text", "text": "hi", "annotations": []},
    ]}]}
    first = attempt(anchor="")
    ctx.complete_response(first, response, request_body=body)
    follow = {"instructions": "system-a", "input": [
        {"role": "user", "content": [{"type": "input_text", "text": "hello"}]},
        {"role": "assistant", "content": "hi"}, {"role": "user", "content": "continue"},
    ]}
    query = ctx.history_chain_query(follow)
    other_model = attempt(anchor="", model="other-model", chain_query=query)
    assert other_model.cascade != first.cascade
    assert attempt(anchor="", chain_query=ctx.history_chain_query({**follow, "instructions": "system-b"})).cascade != first.cascade
    assert attempt(anchor="", chain_query=query).cascade == first.cascade


def test_chain_bounds_expiry_and_missing_tenant(monkeypatch):
    monkeypatch.setattr(ctx, "MAX_CHAINS", 2)
    now = [1.0]
    monkeypatch.setattr(ctx.time, "monotonic", lambda: now[0])
    response = {"status": "completed", "output": [{"type": "message", "role": "assistant", "content": "hi"}]}
    for i in range(4):
        first = attempt(anchor="")
        ctx.complete_response(first, response, request_body={"input": str(i)})
    assert len(ctx._chains) == 2
    body = {"input": [{"role": "user", "content": "3"}, *response["output"], {"role": "user", "content": "next"}]}
    query = ctx.history_chain_query(body)
    assert attempt(anchor="", principal="", chain_query=query).cascade != first.cascade
    now[0] += ctx.TTL_SECONDS + 1
    assert attempt(anchor="", chain_query=query).cascade != first.cascade
    assert not ctx._chains
