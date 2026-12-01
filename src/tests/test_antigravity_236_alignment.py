"""Regression tests for Antigravity Hub 2.36.0 protocol alignment."""
from __future__ import annotations

from contextlib import asynccontextmanager
import json
import uuid

import pytest

from src.antigravity import catalog as ag_catalog, continuation, request_context as ctx
from src.management_control.oauth import usage_sections
from src.oauth import antigravity as ag_oauth
from src.providers import antigravity_codec as codec, antigravity_errors as ag_err
from src.tests.test_antigravity_oauth import _add_ag_account, _import_modules, _setup
from src.tests.test_antigravity_package_a import _patch_failover_runtime


@pytest.fixture(autouse=True)
def clean_context():
    ctx.clear_for_tests()
    yield
    ctx.clear_for_tests()


def test_session_id_matches_official_236_fnv64a_captures():
    expected = {
        "176e66de-69b2-4651-8765-19140a089fde": "-778915681609196168",
        "fbaabd8a-3906-4733-836b-933c692a1d46": "1144445090570577877",
        "3db64604-6606-41f9-b661-e8ef43168c33": "5855538528750664384",
        "bb49940f-1452-4c3a-a596-3eedf513eeee": "-5309353650092546035",
    }
    for cascade_id, wire_session_id in expected.items():
        assert codec.format_session_id(cascade_id) == wire_session_id


@pytest.mark.parametrize("model,provider,exp_claude,exp_non_gemini", [
    ("gemini-4-carbon-medium", "MODEL_PROVIDER_GOOGLE", "false", "false"),
    ("claude-opus-5-5-medium", "MODEL_PROVIDER_ANTHROPIC", "true", "true"),
    ("gpt-oss-120b-medium", "MODEL_PROVIDER_OPENAI", "false", "true"),
    ("gemini-4-argon-high", "", "false", "false"),
    ("claude-sonnet-5-5-low", "", "true", "true"),
    ("gpt-oss-120b-medium", "", "false", "true"),
])
def test_labels_dynamic_family_flags_and_last_execution_id(model, provider, exp_claude, exp_non_gemini):
    assert ag_catalog.model_provider("MODEL_PROVIDER_GOOGLE") == "MODEL_PROVIDER_GOOGLE"
    assert ag_catalog.model_provider("invalid") == ""

    first = ctx.next_attempt(
        ctx.RequestContext(), principal="k1", account="acc1", base_url="https://daily.example",
        model=model, anchor="sess-1", model_enum="MODEL_PLACEHOLDER_M437", model_provider=provider,
        history_execution=0, is_user_turn=True,
    )
    lbl1 = first.labels()
    assert lbl1["used_claude"] == exp_claude
    assert lbl1["used_claude_conservative"] == exp_claude
    assert lbl1["used_non_gemini_model"] == exp_non_gemini
    assert "last_execution_id" not in lbl1

    # Tool continuation stays on execution 0 -> still no last_execution_id
    tool_cont = ctx.next_attempt(
        ctx.RequestContext(), principal="k1", account="acc1", base_url="https://daily.example",
        model=model, anchor="sess-1", model_enum="MODEL_PLACEHOLDER_M437", model_provider=provider,
        history_execution=0, is_user_turn=False,
    )
    assert "last_execution_id" not in tool_cont.labels()

    # Second user turn advances execution -> emits UUIDv4 last_execution_id
    second_user = ctx.next_attempt(
        ctx.RequestContext(), principal="k1", account="acc1", base_url="https://daily.example",
        model=model, anchor="sess-1", model_enum="MODEL_PLACEHOLDER_M437", model_provider=provider,
        history_execution=1, is_user_turn=True,
    )
    lbl3 = second_user.labels()
    assert "last_execution_id" in lbl3
    parsed_uuid = uuid.UUID(lbl3["last_execution_id"])
    assert parsed_uuid.version == 4


def test_parallel_tools_and_thinking_replay_align_with_236_gemini_and_claude():
    gemini_payload = {
        "model": "gemini-4-carbon-medium",
        "input": [
            {"type": "message", "role": "user", "content": "read both"},
            {"type": "reasoning", "summary": [{"type": "summary_text", "text": "thinking..."}], "encrypted_content": "SIG_GEM_1"},
            {"type": "function_call", "call_id": "call_1", "name": "read_file", "arguments": '{"Path":"/a"}'},
            {"type": "function_call", "call_id": "call_2", "name": "read_file", "arguments": '{"Path":"/b"}'},
            {"type": "function_call_output", "call_id": "call_1", "output": "alpha"},
            {"type": "function_call_output", "call_id": "call_2", "output": '{"k":1}'},
        ],
    }
    g_wire = codec.wrap_cloud_code(codec.responses_to_gemini(gemini_payload), model="gemini-4-carbon-medium", project_id="p")["request"]
    assert [c["role"] for c in g_wire["contents"]] == ["user", "model", "model"]
    # Parallel functionCalls merged into single model turn; thought prose dropped, signature attached to first call
    assert len(g_wire["contents"][1]["parts"]) == 2
    assert g_wire["contents"][1]["parts"][0]["thoughtSignature"] == "SIG_GEM_1"
    assert "thought" not in g_wire["contents"][1]["parts"][0]
    assert "thoughtSignature" not in g_wire["contents"][1]["parts"][1]
    # Parallel functionResponses merged into single role=model turn with {"output": ...}
    assert len(g_wire["contents"][2]["parts"]) == 2
    assert g_wire["contents"][2]["parts"][0]["functionResponse"]["response"] == {"output": "alpha"}
    assert g_wire["contents"][2]["parts"][1]["functionResponse"]["response"] == {"output": '{"k":1}'}

    claude_payload = {
        "model": "claude-opus-5-5-medium",
        "input": [
            {"type": "message", "role": "user", "content": "read a"},
            {"type": "reasoning", "summary": [{"type": "summary_text", "text": "claude thought"}], "encrypted_content": "SIG_CL_1"},
            {"type": "function_call", "call_id": "toolu_1", "name": "read_file", "arguments": '{"Path":"/a"}'},
            {"type": "function_call_output", "call_id": "toolu_1", "output": "alpha"},
        ],
    }
    c_wire = codec.wrap_cloud_code(codec.responses_to_gemini(claude_payload), model="claude-opus-5-5-medium", project_id="p")["request"]
    assert [c["role"] for c in c_wire["contents"]] == ["user", "model", "user"]
    assert "toolConfig" not in c_wire
    assert c_wire["contents"][1]["parts"][0] == {"text": "claude thought", "thought": True}
    assert c_wire["contents"][1]["parts"][1]["functionCall"]["id"] == "toolu_1"
    assert c_wire["contents"][1]["parts"][1]["thoughtSignature"] == "SIG_CL_1"
    assert c_wire["contents"][2]["parts"][0]["functionResponse"]["response"] == {"output": "alpha"}


class _FakeHopResponse:
    def __init__(self, chunks, *, status_code=200, fail_after=None):
        self._chunks = list(chunks)
        self.status_code = status_code
        self._fail_after = fail_after
        self.headers = {"content-type": "text/event-stream"}

    async def aiter_bytes(self, chunk_size=None):
        for idx, ch in enumerate(self._chunks):
            yield ch
            if self._fail_after is not None and idx >= self._fail_after:
                raise ConnectionResetError("midstream drop")

    async def aread(self):
        return b"".join(self._chunks)


@pytest.mark.asyncio
async def test_continuation_streaming_multi_hop_and_midstream_resume():
    orig_env = {
        "project": "p1",
        "requestId": "agent/c1/1000/t1/1",
        "model": "gemini-4-carbon-medium",
        "userAgent": "antigravity",
        "requestType": "agent",
        "request": {
            "contents": [{"role": "user", "parts": [{"text": "go"}]}],
            "labels": {"cascade_id": "c1", "last_step_index": "0"},
            "sessionId": "-778915681609196168",
        },
    }

    from dataclasses import dataclass

    @dataclass
    class FakeReq:
        content: bytes
        extensions: dict

    hop_requests = []
    hops = [
        _FakeHopResponse([
            b'data: {"response":{"candidates":[{"content":{"role":"model","parts":[{"text":"Part 1 "}]}}],"usageMetadata":{"promptTokenCount":100,"candidatesTokenCount":10,"totalTokenCount":110}}}\n\n',
            b'data: {"response":{"candidates":[{"content":{"role":"model","parts":[{"text":"","thoughtSignature":"SIG1"}]},"finishReason":"CONTINUATION","continuationToken":"TOK_HOP_2"}],"usageMetadata":{"promptTokenCount":100,"candidatesTokenCount":20,"totalTokenCount":120}}}\n\n',
        ]),
        # Hop 2 drops mid-stream after emitting a checkpoint token
        _FakeHopResponse([
            b'data: {"response":{"candidates":[{"content":{"role":"model","parts":[{"text":"Part 2 "}]},"continuationToken":"TOK_CHK_2"}],"usageMetadata":{"promptTokenCount":120,"candidatesTokenCount":15,"totalTokenCount":135}}}\n\n',
        ], fail_after=0),
        # Hop 3 resumes from TOK_CHK_2 and finishes cleanly
        _FakeHopResponse([
            b'data: {"response":{"candidates":[{"content":{"role":"model","parts":[{"text":"Part 3"}]},"finishReason":"STOP"}],"usageMetadata":{"promptTokenCount":130,"candidatesTokenCount":10,"totalTokenCount":140}}}\n\n',
        ]),
    ]

    def factory(req):
        hop_requests.append(json.loads(req.content.decode("utf-8")))
        resp = hops[len(hop_requests) - 1]

        @asynccontextmanager
        async def _cm():
            yield resp

        return _cm()

    req = FakeReq(content=json.dumps(orig_env).encode("utf-8"), extensions={})
    conv = codec.GeminiStreamToResponses(model="gemini-4-carbon-medium")
    out = bytearray()
    async with continuation.guarded_continuation_context(req, factory, lambda: None) as resp:
        async for chunk in resp.aiter_bytes():
            out.extend(conv.feed(chunk))
    out.extend(conv.close())

    assert len(hop_requests) == 3
    assert "continuationToken" not in hop_requests[0]["request"]
    assert hop_requests[1]["request"]["continuationToken"] == "TOK_HOP_2"
    assert hop_requests[1]["requestId"].endswith("/t1/1")
    assert hop_requests[1]["requestId"] != hop_requests[0]["requestId"]
    assert hop_requests[1]["request"]["labels"] == orig_env["request"]["labels"]
    assert hop_requests[2]["request"]["continuationToken"] == "TOK_CHK_2"

    text = out.decode("utf-8")
    assert "Part 1 " in text and "Part 2 " in text and "Part 3" in text
    assert "event: response.completed" in text
    assert conv.usage["output_tokens"] == 30  # hop 1 (20) + final hop (10)
    assert conv.usage["input_tokens"] == 230  # hop 1 (100) + final hop (130)


@pytest.mark.asyncio
async def test_continuation_non_streaming_merges_parts_and_usage():
    orig_env = {
        "project": "p1",
        "requestId": "agent/c1/1000/t1/1",
        "model": "gemini-4-carbon-medium",
        "request": {"contents": [{"role": "user", "parts": [{"text": "go"}]}]},
    }
    from dataclasses import dataclass

    @dataclass
    class FakeReq:
        content: bytes
        extensions: dict

    hop_bodies = []
    responses = [
        _FakeHopResponse([json.dumps({"response": {
            "candidates": [{"content": {"role": "model", "parts": [{"text": "A"}]}, "finishReason": "CONTINUATION", "continuationToken": "T2"}],
            "usageMetadata": {"promptTokenCount": 50, "candidatesTokenCount": 10, "totalTokenCount": 60},
        }}).encode()]),
        _FakeHopResponse([json.dumps({"response": {
            "candidates": [{"content": {"role": "model", "parts": [{"text": "B"}]}, "finishReason": "STOP"}],
            "usageMetadata": {"promptTokenCount": 60, "candidatesTokenCount": 15, "totalTokenCount": 75},
        }}).encode()]),
    ]

    def factory(req):
        hop_bodies.append(json.loads(req.content.decode()))
        r = responses[len(hop_bodies) - 1]

        @asynccontextmanager
        async def _cm():
            yield r

        return _cm()

    async with continuation.guarded_continuation_context(FakeReq(json.dumps(orig_env).encode(), {}), factory, lambda: None) as resp:
        merged = json.loads((await resp.aread()).decode())

    assert len(hop_bodies) == 2 and hop_bodies[1]["request"]["continuationToken"] == "T2"
    cand = merged["response"]["candidates"][0]
    assert cand["finishReason"] == "STOP"
    assert [p["text"] for p in cand["content"]["parts"]] == ["A", "B"]
    assert merged["response"]["usageMetadata"]["candidatesTokenCount"] == 25
    assert merged["response"]["usageMetadata"]["promptTokenCount"] == 110


def test_content_rejected_429_stops_failover_without_cooling():
    bare_429 = {"error": {"code": 429, "status": "RESOURCE_EXHAUSTED", "message": "Resource exhausted."}}
    sig = ag_err.parse_antigravity_error(bare_429, http_status=429)
    assert sig["classification"] == "content_rejected"
    assert sig["stop_failover"] is True
    assert not sig["quota_exhausted"]

    # When HTTP Retry-After is present, it is NOT a detail-less content rejection.
    with_ra = ag_err.parse_antigravity_error(bare_429, http_status=429, retry_after="5")
    assert with_ra["classification"] == "unknown"
    assert with_ra["stop_failover"] is False


@pytest.mark.asyncio
async def test_http200_roleless_restricted_and_retired_notices(monkeypatch):
    m = _import_modules()
    _setup(m)
    from src import cooldown, failover, scheduler
    from src.protocols.runtime import AttemptResult

    om = m["oauth_manager"]
    ak1 = _add_ag_account(om, email="pup1@fake.invalid", project="p1", models=["gemini-4-carbon-medium"])
    ak2 = _add_ag_account(om, email="pup2@fake.invalid", project="p2", models=["gemini-4-carbon-medium"])
    ch1 = m["AntigravityOAuthChannel"](om.get_account(ak1))
    ch2 = m["AntigravityOAuthChannel"](om.get_account(ak2))

    conv = codec.GeminiStreamToResponses(model="gemini-4-carbon-medium")
    frame = (
        b'data: {"response":{"candidates":[{"content":{"parts":[{"text":"Request is blocked due to the account restrictions for Prohibited Use Policy (PUP) violations."}]}}]}}\n\n'
    )
    out = (conv.feed(frame) + conv.close()).decode("utf-8")
    assert conv.account_restricted is True
    assert conv.local_error_code == "antigravity_account_restricted"
    assert "event: response.failed" in out
    assert "Prohibited Use Policy" not in out

    # Verify retired & unsupported notices
    conv_ret = codec.GeminiStreamToResponses(model="old-model")
    out_ret = (conv_ret.feed(
        b'data: {"response":{"candidates":[{"content":{"parts":[{"text":"Old Model is no longer available. Please switch to New Model."}]}}]}}\n\n'
    ) + conv_ret.close()).decode("utf-8")
    assert conv_ret.local_error_code == "antigravity_model_retired"
    assert "event: response.failed" in out_ret

    conv_unsup = codec.GeminiStreamToResponses(model="gemini-4-carbon-medium")
    out_unsup = (conv_unsup.feed(
        b'data: {"response":{"candidates":[{"content":{"parts":[{"text":"This version of Antigravity is no longer supported. Please download..."}]}}]}}\n\n'
    ) + conv_unsup.close()).decode("utf-8")
    assert conv_unsup.local_error_code == "antigravity_client_unsupported"
    assert "event: response.failed" in out_unsup

    # End-to-end failover: account_restricted freezes ch1, then succeeds on ch2
    get = m["config"].get
    _patch_failover_runtime(monkeypatch, failover)
    monkeypatch.setattr(m["config"], "get", get)
    calls = []

    async def attempt(ch, *a, **k):
        calls.append(ch.key)
        if len(calls) == 1:
            return AttemptResult(
                outcome="stream_upstream_error", http_status=200,
                translator_ctx={"antigravity_stream": conv},
            )
        from fastapi.responses import JSONResponse
        return AttemptResult(outcome="success", success=True, http_status=200, response=JSONResponse({"ok": True}))

    import time
    monkeypatch.setattr(failover, "_try_channel", attempt)
    route = scheduler.ScheduleResult([(ch1, "gemini-4-carbon-medium"), (ch2, "gemini-4-carbon-medium")], None, False)
    res = await failover.run_failover(
        route, {"model": "gemini-4-carbon-medium", "input": "hi"}, "req-pup", "key", "127.0.0.1", False, time.time(),
        ingress_protocol="responses",
    )
    assert res.status_code == 200
    assert calls == [ch1.key, ch2.key]
    assert cooldown.is_blocked(ch1.key, cooldown.ACCOUNT_SCOPE)

    # End-to-end failover: detail-less 429 content_rejected stops failover without cooling ch2
    calls2 = []
    bare_raw = json.dumps({"error": {"code": 429, "status": "RESOURCE_EXHAUSTED", "message": "Resource exhausted."}})

    async def attempt_bare_429(ch, *a, **k):
        calls2.append(ch.key)
        return AttemptResult(outcome="http_error", http_status=429, error_detail=bare_raw, full_response_text=bare_raw)

    monkeypatch.setattr(failover, "_try_channel", attempt_bare_429)
    ak3 = _add_ag_account(om, email="pup3@fake.invalid", project="p3", models=["gemini-4-carbon-medium"])
    ch3 = m["AntigravityOAuthChannel"](om.get_account(ak3))
    route2 = scheduler.ScheduleResult([(ch2, "gemini-4-carbon-medium"), (ch3, "gemini-4-carbon-medium")], None, False)
    res2 = await failover.run_failover(
        route2, {"model": "gemini-4-carbon-medium", "input": "hi"}, "req-cr", "key", "127.0.0.1", False, time.time(),
        ingress_protocol="responses",
    )
    assert calls2 == [ch2.key]
    assert res2.status_code == 429
    assert not cooldown.is_blocked(ch2.key, "gemini-4-carbon-medium")


def test_quota_summary_filters_disabled_and_exhausted_weekly_5h_buckets():
    raw = {
        "groups": [
            {
                "displayName": "Gemini Models",
                "buckets": [
                    {"bucketId": "gemini-weekly", "window": "weekly", "remainingFraction": 0.0, "resetTime": "2099-01-07T00:00:00Z"},
                    {"bucketId": "gemini-5h", "window": "5h", "remainingFraction": 1.0, "resetTime": "2099-01-01T05:00:00Z"},
                ],
            },
            {
                "displayName": "Claude and GPT",
                "buckets": [
                    {"bucketId": "3p-weekly", "window": "weekly", "remainingFraction": 0.8, "resetTime": "2099-01-07T00:00:00Z"},
                    {"bucketId": "3p-5h", "window": "5h", "remainingFraction": 1.0, "disabled": True, "resetTime": "2099-01-01T05:00:00Z"},
                ],
            },
        ]
    }
    groups = ag_oauth.parse_quota_summary(raw)
    usage = ag_oauth.empty_usage()
    ag_oauth.apply_quota_groups(usage, groups)
    # Both 5h buckets are inactive (one superseded by weekly=0, one disabled=True)
    assert usage["five_hour"] == {}
    assert usage["seven_day"]["utilization"] == 100.0

    sections = usage_sections._antigravity(usage)
    gem_labels = [it["label"] for it in sections[0]["items"]]
    tp_labels = [it["label"] for it in sections[1]["items"]]
    assert gem_labels == ["7 天"]
    assert tp_labels == ["7 天"]
