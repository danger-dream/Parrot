"""Gemini thought signatures on function calls: Anthropic block order and replay."""
import copy
import itertools
import json

import pytest
from fastapi.responses import StreamingResponse

from src import local_web_tools as web, search_tool_policy as policy
from src.antigravity import opaque_replay
from src.antigravity.opaque_replay import ReplayScope
from src.channel.gemini_api_channel import GeminiApiChannel
from src.openai.transform.stream_responses_to_anthropic import StreamTranslator
from src.protocols import runtime as protocol_runtime
from src.providers import registry as provider_registry
from src.providers.antigravity_codec import SKIP_THOUGHT_SIGNATURE, GeminiStreamToResponses
from src.tests.test_search_tool_policy import request, settings  # noqa: F401
from src.upstream import SSEAssistantBuilder

TOOLS = [{"name": "Read", "input_schema": {"type": "object"}}, {"name": "Grep", "input_schema": {"type": "object"}}]
PARTS = {
    "text": lambda i: {"text": f"text{i}"},
    "thought": lambda i: {"text": f"think{i}", "thought": True, "thoughtSignature": f"SIG{i}"},
    "signature": lambda i: {"text": "", "thought": True, "thoughtSignature": f"SIG{i}"},
    "call": lambda i: {"functionCall": {"name": "Read", "args": {"n": i}}},
    "signed_call": lambda i: {"functionCall": {"name": "Read", "args": {"n": i}}, "thoughtSignature": f"SIG{i}"},
}


def _gemini(parts, *, finish="STOP", per_part=False):
    chunks = ([[part] for part in parts] if per_part else [parts])
    frames = [{"candidates": [{"content": {"role": "model", "parts": chunk}}]} for chunk in chunks]
    if finish:
        frames.append({"candidates": [{"content": {"role": "model", "parts": []}, "finishReason": finish}],
                       "usageMetadata": {"promptTokenCount": 1, "candidatesTokenCount": 1}})
    encoder = GeminiStreamToResponses(model="gemini-3-pro")
    return b"".join(encoder.feed(f"data: {json.dumps(frame)}\n\n".encode()) for frame in frames) + encoder.close()


def _anthropic(parts, *, bridge=True, body=None, **kwargs):
    translator = StreamTranslator(model="gemini-3-pro", request_body=body or {"tools": TOOLS},
                                  allow_reasoning_bridge=bridge)
    responses = _gemini(parts, **kwargs)
    return b"".join(translator.feed(responses)) + b"".join(translator.close())


def _events(raw):
    for block in raw.decode().split("\n\n"):
        for line in block.splitlines():
            if line.startswith("data:"):
                yield json.loads(line[5:])


def _blocks(raw):
    """Assert Anthropic's sequential block lifecycle and return the started blocks."""
    open_index, blocks = None, []
    for event in _events(raw):
        kind = event["type"]
        if kind == "content_block_start":
            assert open_index is None, f"block {event['index']} started while {open_index} is open"
            assert event["index"] == len(blocks)
            open_index = event["index"]
            blocks.append(event["content_block"])
        elif kind in ("content_block_delta", "content_block_stop"):
            assert event["index"] == open_index
            if kind == "content_block_stop":
                open_index = None
        elif kind == "message_delta":
            assert open_index is None
    assert open_index is None
    return blocks


def test_signed_call_emits_redacted_thinking_before_its_tool_use():
    raw = _anthropic([PARTS["signed_call"](0)])
    blocks = _blocks(raw)
    assert [b["type"] for b in blocks] == ["redacted_thinking", "tool_use"]
    assert blocks[0]["data"] == "SIG0"
    builder = SSEAssistantBuilder()
    builder.feed(raw)
    assert builder.state.valid
    assert [b["type"] for b in builder.get_assistant()["content"]] == ["redacted_thinking", "tool_use"]
    assert builder.get_assistant()["content"][1]["input"] == {"n": 0}


def test_parallel_calls_keep_signature_before_first_call():
    raw = _anthropic([PARTS["signed_call"](0), {"functionCall": {"name": "Grep", "args": {"p": 1}}}])
    blocks = _blocks(raw)
    assert [(b["type"], b.get("name") or b.get("data")) for b in blocks] == [
        ("redacted_thinking", "SIG0"), ("tool_use", "Read"), ("tool_use", "Grep")]


def test_unbridged_call_still_opens_tool_block_on_added():
    added = (b'event: response.output_item.added\ndata: {"type":"response.output_item.added","output_index":0,'
             b'"item":{"type":"function_call","id":"fc_1","call_id":"call_1","name":"Read","arguments":""}}\n\n')
    plain = list(_events(b"".join(StreamTranslator(model="m", request_body={"tools": TOOLS}).feed(added))))
    bridged = list(_events(b"".join(StreamTranslator(model="m", request_body={"tools": TOOLS},
                                                     allow_reasoning_bridge=True).feed(added))))
    assert [e["type"] for e in plain] == ["message_start", "content_block_start"]
    assert [e["type"] for e in bridged] == []


@pytest.mark.parametrize("per_part", [False, True])
@pytest.mark.parametrize("finish", ["STOP", "MAX_TOKENS", None])
@pytest.mark.parametrize("bridge", [True, False])
def test_every_short_gemini_sequence_keeps_blocks_sequential(per_part, finish, bridge):
    for size in (1, 2, 3):
        for combo in itertools.product(PARTS, repeat=size):
            raw = _anthropic([PARTS[kind](i) for i, kind in enumerate(combo)],
                             bridge=bridge, finish=finish, per_part=per_part)
            if any(event["type"] == "error" for event in _events(raw)):
                continue
            blocks = _blocks(raw)
            tools = [i for i, b in enumerate(blocks) if b["type"] == "tool_use"]
            calls = [i for i, kind in enumerate(combo) if kind in ("call", "signed_call")]
            assert len(tools) == len(calls), combo
            if not bridge:
                continue
            for position, i in enumerate(calls):
                if combo[i] == "signed_call":
                    signature = next(j for j, b in enumerate(blocks)
                                     if f"SIG{i}" in (b.get("data"), b.get("signature")))
                    assert signature < tools[position], combo


def _history(raw):
    blocks, inputs = _blocks(raw), {}
    for event in _events(raw):
        if event["type"] == "content_block_delta" and event["delta"]["type"] == "input_json_delta":
            inputs[event["index"]] = inputs.get(event["index"], "") + event["delta"]["partial_json"]
    return [dict(b, input=json.loads(inputs.get(i) or "{}")) if b["type"] == "tool_use" else b
            for i, b in enumerate(blocks)]


async def _gemini_api_round(channel, history=()):
    messages = [{"role": "user", "content": "go"}]
    if history:
        messages += [{"role": "assistant", "content": list(history)}, {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": b["id"], "content": "ok"} for b in history if b["type"] == "tool_use"]}]
    body = {"model": "gemini-4-neon", "max_tokens": 64, "stream": True, "tools": TOOLS, "messages": messages}
    return await channel.build_upstream_request(body, "gemini-4-neon", ingress_protocol="anthropic")


def _model_parts(request):
    parts = [p for c in json.loads(request.body)["contents"] if c["role"] == "model" for p in c["parts"]]
    return [(p["functionCall"]["name"] if "functionCall" in p else "thought" if p.get("thought") else "text",
             p.get("thoughtSignature")) for p in parts]


@pytest.mark.parametrize("cache", ["same_route", "empty", "other_route"])
async def test_gemini_api_replays_tool_signature_on_its_call(cache):
    opaque_replay.clear_for_tests()
    channel = GeminiApiChannel({"name": "gemini-replay", "baseUrl": "https://gateway.example.com", "apiKey": "sk-test",
                                "protocol": "gemini", "models": [{"real": "gemini-4-neon", "alias": "gemini-4-neon"}]})
    first = await _gemini_api_round(channel)
    frames = [{"candidates": [{"content": {"role": "model", "parts": [
        {"functionCall": {"name": "Read", "args": {"file_path": "/a"}}, "thoughtSignature": "SIG_REAL"},
        {"functionCall": {"name": "Grep", "args": {"pattern": "x"}}}]}, "finishReason": "STOP"}],
        "usageMetadata": {"promptTokenCount": 1, "candidatesTokenCount": 1}}]
    upstream = b"".join(f"data: {json.dumps(frame)}\n\n".encode() for frame in frames)
    responses = await provider_registry.restore_response_bytes(channel, upstream, translator_ctx=first.translator_ctx)
    responses += await provider_registry.finish_response_bytes(channel, translator_ctx=first.translator_ctx)
    translator = protocol_runtime.make_stream_translator(first.translator_ctx)
    history = _history(b"".join(translator.feed(responses)) + b"".join(translator.close()))
    assert [b["type"] for b in history] == ["redacted_thinking", "tool_use", "tool_use"]

    if cache == "empty":
        opaque_replay.clear_for_tests()
    elif cache == "other_route":
        opaque_replay.clear_for_tests()
        ReplayScope("", "another-account", "https://other.example.com").observe(
            {"type": "function_call", "call_id": history[1]["id"], "name": "Read",
             "arguments": '{"file_path":"/a"}', "encrypted_content": "SIG_REAL"})
    parts = _model_parts(await _gemini_api_round(channel, history))
    if cache == "same_route":
        assert parts == [("Read", "SIG_REAL"), ("Grep", None)]
    elif cache == "empty":
        # Unknown provenance keeps the previous conservative wire shape.
        assert parts == [("thought", "SIG_REAL"), ("Read", SKIP_THOUGHT_SIGNATURE), ("Grep", None)]
    else:
        assert parts == [("Read", SKIP_THOUGHT_SIGNATURE), ("Grep", None)]


async def test_managed_search_executes_a_signed_gemini_call(monkeypatch):
    body = request("anthropic", hosted=True)
    body["stream"] = True
    name = next(iter(policy.compile_request(request("anthropic", hosted=True), "anthropic")[1].values())).name
    searches, invoked = [], []

    async def execute(calls, **kw):
        searches.extend(calls)
        return [web.LocalToolResult(c.id, "private search result") for c in calls]
    monkeypatch.setattr(web, "execute_local_tool_calls", execute)

    async def invoke(current):
        invoked.append(copy.deepcopy(current))
        parts = ([{"functionCall": {"name": name, "args": {"query": "Python docs"}}, "thoughtSignature": "SIG_A"}]
                 if len(invoked) == 1 else [{"text": "Found Python docs"}])
        raw = _anthropic(parts, body=current)

        async def source():
            yield raw
        return StreamingResponse(source(), media_type="text/event-stream")

    response = policy.stream(body, "anthropic", invoke)
    raw = b""
    async for chunk in response.body_iterator:
        raw += chunk
    assert len(searches) == 1 and len(invoked) == 2
    replayed = invoked[1]["messages"][-2]["content"]
    assert [b["type"] for b in replayed] == ["redacted_thinking", "tool_use"]
    assert replayed[0]["data"] == "SIG_A"
    assert [b["type"] for b in _blocks(raw)] == ["redacted_thinking", "text"]
