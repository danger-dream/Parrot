"""AG replay and display policy must not change native Gemini semantics."""
from __future__ import annotations

import copy
import json

import pytest

from src.antigravity import request_context
from src.channel.gemini_api_channel import GeminiApiChannel
from src.oauth import antigravity as ag
from src.providers import antigravity_codec, gemini_codec, registry
from src.tests.test_antigravity_oauth import _add_ag_account, _import_modules, _setup


@pytest.fixture
def channels(monkeypatch):
    modules = _import_modules()
    _setup(modules)
    request_context.clear_for_tests()

    async def token(*args, **kwargs):
        return "synthetic-token"

    monkeypatch.setattr(modules["oauth_manager"], "ensure_channel_token", token)

    def make(kind):
        model = "claude-opus-5-5-medium" if kind == "ag-claude" else "gemini-4-carbon-medium"
        if kind == "native":
            return GeminiApiChannel({
                "name": "protocol-regression", "protocol": "gemini",
                "baseUrl": "https://protocol.example.invalid", "apiKey": "synthetic-token",
                "models": [{"alias": model, "real": model}],
            }), model
        key = _add_ag_account(modules["oauth_manager"], models=[model])
        return modules["AntigravityOAuthChannel"](modules["oauth_manager"].get_account(key)), model

    yield make
    request_context.clear_for_tests()


def _candidate(parts, *, reason="STOP", role="model"):
    content = {"parts": parts}
    if role:
        content["role"] = role
    candidate = {"content": content}
    if reason:
        candidate["finishReason"] = reason
    return {"candidates": [candidate]}


async def _response(channel, request, frames, *, stream, antigravity):
    out = bytearray()
    for frame in frames:
        payload = {"response": frame} if antigravity else frame
        chunk = json.dumps(payload).encode()
        if stream:
            chunk = b"data: " + chunk + b"\n\n"
        out.extend(await registry.restore_response_bytes(channel, chunk, translator_ctx=request.translator_ctx))
    out.extend(await registry.finish_response_bytes(channel, translator_ctx=request.translator_ctx))
    if not stream:
        return json.loads(out)
    events = [json.loads(line[6:]) for line in out.decode().splitlines() if line.startswith("data: {")]
    terminals = [e["response"] for e in events if e.get("type") in {
        "response.completed", "response.failed", "response.incomplete",
    }]
    assert len(terminals) == 1
    return terminals[0]


@pytest.mark.parametrize("kind", ["ag-gemini", "ag-claude", "native"])
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("first_signature", [None, "TOOL_SIG", "THOUGHT_SIG"])
@pytest.mark.asyncio
async def test_parallel_replay_keeps_thought_and_tool_signature_ownership(channels, kind, stream, first_signature):
    channel, model = channels(kind)
    body = {"model": model, "input": [{"role": "user", "content": "read both"}],
            "store": False, "stream": stream, "include": ["reasoning.encrypted_content"]}
    request = await channel.build_upstream_request(body, model)
    parts = [
        {"text": "inspect both files", "thought": True, "thoughtSignature": "THOUGHT_SIG"},
        {"functionCall": {"id": "call-a", "name": "read_file", "args": {"path": "/a"}}},
        {"functionCall": {"id": "call-b", "name": "read_file", "args": {"path": "/b"}}},
    ]
    if first_signature:
        parts[1]["thoughtSignature"] = first_signature
    output = await _response(channel, request, [_candidate(parts)], stream=stream, antigravity=kind != "native")
    assert output["status"] == "completed"
    follow = {**body, "input": [*body["input"], *output["output"],
        {"type": "function_call_output", "call_id": "call-a", "output": "alpha"},
        {"type": "function_call_output", "call_id": "call-b", "output": '{"n":2}'},
    ]}
    before = copy.deepcopy(follow)
    replay = await channel.build_upstream_request(follow, model)
    wire = json.loads(replay.body)
    contents = (wire if kind == "native" else wire["request"])["contents"]
    model_parts = contents[1]["parts"]
    calls = [part for part in model_parts if "functionCall" in part]
    assert [p["functionCall"]["id"] for p in calls] == ["call-a", "call-b"]
    assert calls[0]["thoughtSignature"] == (first_signature or (
        antigravity_codec.SKIP_THOUGHT_SIGNATURE if kind == "native" else "THOUGHT_SIG"
    ))
    assert "thoughtSignature" not in calls[1]
    # Distinct signatures must BOTH survive; clearing pending_sig alone loses data.
    assert "THOUGHT_SIG" in {part.get("thoughtSignature") for part in model_parts}
    if kind == "ag-gemini":
        assert not any(part.get("thought") for part in model_parts)
        assert [c["role"] for c in contents] == ["user", "model", "model"]
    else:
        assert model_parts[0]["text"] == "inspect both files" and model_parts[0]["thought"] is True
        assert [c["role"] for c in contents] == ["user", "model", "user"]
    responses = [p["functionResponse"] for p in contents[2]["parts"]]
    assert [r["id"] for r in responses] == ["call-a", "call-b"]
    assert responses[1]["response"] == ({"n": 2} if kind == "native" else {"output": '{"n":2}'})
    assert follow == before


@pytest.mark.parametrize("kind", ["ag-gemini", "native"])
@pytest.mark.parametrize("name,output", [
    ("codex_apps_search", '{"output":"literal search result"}'),
    ("", '{"output":""}'),
])
@pytest.mark.asyncio
async def test_standalone_tool_unwrap_is_antigravity_only(channels, kind, name, output):
    channel, model = channels(kind)
    request = await channel.build_upstream_request({"model": model, "input": [
        {"type": "function_call_output", "id": "fco_search", "call_id": "fco_search", "name": name, "output": output},
    ]}, model)
    wire = json.loads(request.body)
    contents = (wire if kind == "native" else wire["request"])["contents"]
    text = str(json.loads(output)) if kind == "native" else json.loads(output)["output"]
    expected = f"[{name}]\n{text}" if name else text
    assert contents == ([{"role": "user", "parts": [{"text": expected}]}] if expected else [])


NOTICES = [
    ("Request is blocked due to the account restrictions for PUP.", "antigravity_account_restricted"),
    ("This version of Antigravity is no longer supported. Please update.", "antigravity_client_unsupported"),
    ("Old Model is no longer available. Please switch to New Model.", "antigravity_model_retired"),
]


@pytest.mark.parametrize("kind", ["ag-gemini", "native"])
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("role", [None, "model"])
@pytest.mark.parametrize("text,code", NOTICES)
@pytest.mark.asyncio
async def test_channel_notice_policy_is_provider_scoped(channels, kind, stream, role, text, code):
    channel, model = channels(kind)
    request = await channel.build_upstream_request({"model": model, "input": "explain this notice", "stream": stream, "store": False}, model)
    frames = [_candidate([{"text": text}], reason=None if stream else "STOP", role=role)]
    if stream:
        frames.append(_candidate([], role=role))
    response = await _response(channel, request, frames, stream=stream, antigravity=kind != "native")
    is_notice = kind != "native" and role is None and (stream or code != "antigravity_model_retired")
    if is_notice:
        assert response["status"] == "failed"
        assert response["error"]["code"] == code
        assert response["output_text"] == ""
    else:
        assert response["status"] == "completed"
        assert response["error"] is None
        assert response["output_text"] == text
    decoder = request.translator_ctx["gemini_stream" if kind == "native" else "antigravity_stream"]
    assert decoder.account_restricted is (is_notice and code == "antigravity_account_restricted")


@pytest.mark.parametrize("text,code", NOTICES)
@pytest.mark.parametrize("entry", ["direct", "without-converter"])
def test_nonstream_helpers_obey_same_provider_policy(text, code, entry):
    # Retirement notices intentionally have no finishReason in the AG contract.
    payload = _candidate([{"text": text}], reason=None if code == "antigravity_model_retired" else "STOP", role=None)
    def convert(module):
        if entry == "direct":
            return module.gemini_to_responses(payload, model="test-model")
        restore = module.restore_gemini_bytes if module is gemini_codec else module.restore_antigravity_bytes
        return json.loads(restore(json.dumps(payload).encode(), converter=None))
    native = convert(gemini_codec)
    antigravity = convert(antigravity_codec)
    assert native["output_text"] == text
    assert not native["error"] or not native["error"]["code"].startswith("antigravity_")
    assert antigravity["output_text"] == "" and antigravity["error"]["code"] == code


@pytest.mark.parametrize("kind", ["ag-gemini", "native"])
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.asyncio
async def test_real_google_errors_still_fail_on_both_channels(channels, kind, stream):
    channel, model = channels(kind)
    request = await channel.build_upstream_request({"model": model, "input": "hello", "store": False, "stream": stream}, model)
    response = await _response(channel, request, [{"error": {"code": 403, "status": "PERMISSION_DENIED", "message": "denied"}}],
                               stream=stream, antigravity=kind != "native")
    assert response["status"] == "failed" and response["error"]["code"] == "PERMISSION_DENIED"


@pytest.mark.parametrize("detail", [False, True])
@pytest.mark.parametrize("weekly,disabled,show_five", [(0, False, False), (0.8, True, False), (0.8, False, True)])
def test_telegram_and_web_share_active_quota_buckets(monkeypatch, detail, weekly, disabled, show_five):
    from src.management_control.oauth import usage_sections
    from src.telegram.menus import oauth_menu
    usage = ag.empty_usage()
    ag.apply_quota_groups(usage, ag.parse_quota_summary({"groups": [{"displayName": "Gemini Models", "buckets": [
        {"bucketId": "week", "window": "weekly", "remainingFraction": weekly},
        {"bucketId": "five", "window": "5h", "remainingFraction": 1, "disabled": disabled},
    ]}]}))
    before = copy.deepcopy(usage)
    monkeypatch.setattr(oauth_menu, "_antigravity_raw", lambda key: usage["antigravity"])
    tg = "\n".join(oauth_menu._format_antigravity_quota_groups("probe", detail=detail))
    sections = [section for section in usage_sections._antigravity(usage) if section]
    windows = {item["label"] for section in sections for item in section["items"]}
    assert "每周" in tg and "7 天" in windows
    assert ("5小时" in tg) == ("5 小时" in windows) == show_five
    assert usage == before  # Display filtering must not alter raw quota/routing evidence.
