"""Opaque replay regressions through production Gemini and Antigravity codecs."""
import copy
import json
from types import SimpleNamespace

import pytest

from src.antigravity import opaque_replay
from src.antigravity.opaque_replay import ReplayScope
from src.channel.gemini_api_channel import GeminiApiChannel
from src.protocols.runtime import apply_non_stream_response_translator
from src.providers import antigravity_codec as codec, registry
from src.tests.test_antigravity_oauth import _import_modules, _setup, _add_ag_account

TOOLS = [{"name": "Read", "input_schema": {"type": "object"}}]


@pytest.fixture(autouse=True)
def clear_evidence():
    opaque_replay.clear_for_tests()
    yield
    opaque_replay.clear_for_tests()


async def channel(provider, monkeypatch):
    if provider == "gemini":
        model = "gemini-3-pro"
        return GeminiApiChannel({"name": "json-signatures", "protocol": "gemini", "apiKey": "fake",
            "baseUrl": "https://gemini.example.invalid", "models": [{"real": model, "alias": model}]}), model
    modules = _import_modules()
    _setup(modules)
    model = "gemini-4-carbon-medium"
    key = _add_ag_account(modules["oauth_manager"], models=[model])
    async def token(*a, **k):
        return "fake-token"
    monkeypatch.setattr(modules["oauth_manager"], "ensure_channel_token", token)
    return modules["AntigravityOAuthChannel"](modules["oauth_manager"].get_account(key)), model


def body(model, prompt, history=None, principal="tenant-a"):
    messages = [{"role": "user", "content": prompt}]
    if history:
        messages += [{"role": "assistant", "content": history}, {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": b["id"], "content": "file bytes"}
            for b in history if b["type"] == "tool_use"]}]
    return {"model": model, "max_tokens": 128, "stream": False, "tools": TOOLS,
            "_api_key_name": principal, "messages": messages}


async def output(ch, model, prompt, sig, principal):
    req = await ch.build_upstream_request(body(model, prompt, principal=principal), model, ingress_protocol="anthropic")
    payload = {"candidates": [{"content": {"role": "model", "parts": [
        {"functionCall": {"name": "Read", "args": {"path": "/shared/file"}}, "thoughtSignature": sig},
        {"functionCall": {"name": "Read", "args": {"path": "/other/file"}}},
    ]}, "finishReason": "STOP"}], "usageMetadata": {"promptTokenCount": 3, "candidatesTokenCount": 1}}
    if getattr(ch, "provider", "") == "antigravity":
        payload = {"response": payload}
    raw = await registry.restore_response_bytes(ch, json.dumps(payload).encode(), translator_ctx=req.translator_ctx)
    raw += await registry.finish_response_bytes(ch, translator_ctx=req.translator_ctx)
    obj = json.loads(raw)
    return apply_non_stream_response_translator(obj, req.translator_ctx)["content"]


@pytest.mark.parametrize("provider", ["gemini", "antigravity"])
@pytest.mark.parametrize("same_principal", [True, False])
async def test_json_sessions_keep_unique_call_ids_and_own_signatures(provider, same_principal, monkeypatch):
    ch, model = await channel(provider, monkeypatch)
    first = await output(ch, model, "A", "SIG_A", "tenant-a")
    second = await output(ch, model, "B", "SIG_B", "tenant-a" if same_principal else "tenant-b")
    replay = await ch.build_upstream_request(body(model, "A", first), model, ingress_protocol="anthropic")
    wire = json.loads(replay.body)
    wire = wire.get("request", wire)
    calls = [p for c in wire["contents"] for p in c["parts"] if "functionCall" in p]
    results = [p["functionResponse"] for c in wire["contents"] for p in c["parts"] if "functionResponse" in p]
    assert "SIG_B" not in json.dumps(wire)
    assert calls[0]["thoughtSignature"] == "SIG_A"
    assert not calls[1].get("thoughtSignature") or calls[1]["thoughtSignature"] == codec.SKIP_THOUGHT_SIGNATURE
    first_ids = {b["id"] for b in first if b["type"] == "tool_use"}
    second_ids = {b["id"] for b in second if b["type"] == "tool_use"}
    assert first_ids.isdisjoint(second_ids)
    assert {c["functionCall"]["id"] for c in calls} == first_ids == {r["id"] for r in results}


@pytest.mark.parametrize("second_signature", ["SIG_B", ""])
def test_shape_collision_never_selects_latest_other_response_and_store_is_exact(second_signature):
    scope = ReplayScope("tenant", "account", "https://endpoint.invalid")
    first = {"type": "function_call", "id": "fc_A", "call_id": "native-call", "name": "Read", "arguments": "{}", "encrypted_content": "SIG_A"}
    second = {**first, "id": "fc_B", "encrypted_content": second_signature}
    scope.observe(first, native=True)
    scope.observe(second, native=True)
    echoed = {k: v for k, v in first.items() if k not in {"id", "encrypted_content"}}
    result = scope.rewrite([echoed, {"type": "function_call_output", "call_id": "native-call", "output": "done"}])
    assert not result[0].get("encrypted_content")
    assert result[0]["call_id"] == result[1]["call_id"] == "native-call"
    # A later observation cannot clear the ambiguity, but Store provenance wins.
    scope.observe(second, native=True)
    assert not scope.rewrite([echoed])[0].get("encrypted_content")
    stored = ReplayScope("tenant", "account", "https://endpoint.invalid")
    stored.import_stored(SimpleNamespace(antigravity_origin=(scope.route, ("fc_A",)), output_items=[first]))
    assert stored.rewrite([{k: v for k, v in first.items() if k != "encrypted_content"}])[0]["encrypted_content"] == "SIG_A"


@pytest.mark.parametrize("model", ["gemini-4-carbon-medium", "claude-opus-5-5-medium"])
@pytest.mark.parametrize("following_signature", ["", "TOOL_SIG"])
@pytest.mark.parametrize("first_text", ["first", ""])
async def test_adjacent_reasoning_signatures_survive_real_channel_replay(model, following_signature, first_text, monkeypatch):
    modules = _import_modules()
    _setup(modules)
    key = _add_ag_account(modules["oauth_manager"], models=[model])
    ch = modules["AntigravityOAuthChannel"](modules["oauth_manager"].get_account(key))
    async def token(*a, **k):
        return "fake-token"
    monkeypatch.setattr(modules["oauth_manager"], "ensure_channel_token", token)
    parts = [{"text": "prelude", "thought": True},
             {"text": first_text, "thought": True, "thoughtSignature": "SIG_A"},
             {"text": "second", "thought": True, "thoughtSignature": "SIG_B"},
             {"functionCall": {"id": "native-a", "name": "Read", "args": {}}, **({"thoughtSignature": following_signature} if following_signature else {})},
             {"functionCall": {"id": "native-b", "name": "Read", "args": {"n": 2}}}]
    decoded = codec.gemini_to_responses({"candidates": [{"content": {"role": "model", "parts": parts}, "finishReason": "STOP"}]}, model=model)
    request = {"model": model, "store": False, "_api_key_name": "tenant", "input": [
        {"role": "user", "content": "read"}, *decoded["output"],
        {"type": "function_call_output", "call_id": "native-a", "output": "done"},
        {"type": "function_call_output", "call_id": "native-b", "output": "done"}]}
    before = copy.deepcopy(request)
    built = await ch.build_upstream_request(request, model)
    out = [p for c in json.loads(built.body)["request"]["contents"] for p in c["parts"]]
    signatures = [p["thoughtSignature"] for p in out if p.get("thoughtSignature")]
    assert signatures == ["SIG_A", "SIG_B", *(["TOOL_SIG"] if following_signature else [])]
    calls = [p for p in out if "functionCall" in p]
    assert calls[0]["thoughtSignature"] == (following_signature or "SIG_B")
    assert not calls[1].get("thoughtSignature")
    if "claude" in model:
        assert "thoughtSignature" not in next(p for p in out if p.get("text") == "prelude")
    assert request == before
