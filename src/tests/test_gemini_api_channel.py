"""Tests for Gemini Native (generateContent) API channel, codec, probe, discovery, and protocol matrix."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest

from src import models_discovery, probe
from src.channel import registry
from src.channel.gemini_api_channel import (
    GeminiApiChannel,
    clear_auth_mode_cache,
    is_official_google_gemini_url,
)
from src.channel.url_utils import (
    detect_suffix_protocol,
    resolve_gemini_upstream_url,
    split_base_url,
    validate_api_path_for_protocol,
)
from src.management_control.channels.discovery import run_model_discovery
from src.management_control.channels.models import ChannelProtocol, DiscoveryCommand
from src.protocols import matrix, registry as protocol_registry, runtime as protocol_runtime
from src.providers import gemini_codec, registry as provider_registry
from src.providers.catalog import get_preset


@pytest.fixture(autouse=True)
def _clean_auth_cache():
    clear_auth_mode_cache()
    yield
    clear_auth_mode_cache()


def _make_channel(
    *,
    name: str = "gemini-test",
    base_url: str = "https://gateway.example.com",
    api_path: str | None = None,
    api_key: str = "sk-test-key",
    provider_id: str | None = None,
    omit_temperature: bool = False,
    omit_thinking: bool = False,
) -> GeminiApiChannel:
    return GeminiApiChannel({
        "name": name,
        "baseUrl": base_url,
        "apiPath": api_path,
        "apiKey": api_key,
        "protocol": "gemini",
        "providerId": provider_id,
        "omitTemperature": omit_temperature,
        "omitThinking": omit_thinking,
        "models": [
            {"real": "gemini-4-neon", "alias": "gemini-4-neon"},
            {"real": "gemini-2.5-pro", "alias": "gemini-2.5-pro"},
        ],
    })


# ─── URL parsing & resolution ────────────────────────────────────────


def test_gemini_url_detection_split_and_resolution():
    assert detect_suffix_protocol(
        "https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-pro:generateContent"
    ) == "gemini"
    assert detect_suffix_protocol(
        "https://anyrouter.top/v1beta/models/gemini-4-neon:streamGenerateContent"
    ) == "gemini"

    base, path = split_base_url("https://anyrouter.top/v1beta/models/gemini-4-neon:generateContent")
    assert base == "https://anyrouter.top"
    assert path == "/v1beta/models"
    assert validate_api_path_for_protocol(path, "gemini") is None
    assert validate_api_path_for_protocol("/v1/messages", "gemini") is not None

    assert resolve_gemini_upstream_url("https://anyrouter.top", None, "gemini-4-neon", stream=False) == (
        "https://anyrouter.top/v1beta/models/gemini-4-neon:generateContent"
    )
    assert resolve_gemini_upstream_url("https://anyrouter.top", None, "gemini-4-neon", stream=True) == (
        "https://anyrouter.top/v1beta/models/gemini-4-neon:streamGenerateContent?alt=sse"
    )
    assert resolve_gemini_upstream_url(
        "https://generativelanguage.googleapis.com/v1beta", None, "gemini-2.5-pro", stream=False
    ) == "https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-pro:generateContent"
    assert resolve_gemini_upstream_url(
        "https://proxy.example.com/custom/v1", None, "gemini-4-neon", stream=False
    ) == "https://proxy.example.com/custom/v1/models/gemini-4-neon:generateContent"
    assert resolve_gemini_upstream_url(
        "https://anyrouter.top", "/v1beta/models", "gemini-4-carbon", stream=True
    ) == "https://anyrouter.top/v1beta/models/gemini-4-carbon:streamGenerateContent?alt=sse"


# ─── Codec: native thinking, adjacent-role merge, omit flags, streaming usage ──


def test_native_gemini_codec_strips_antigravity_policies_and_merges_roles():
    # gemini-4-neon must NOT inherit Antigravity's fixed_thinking override.
    neon_body = gemini_codec.responses_to_gemini({
        "model": "gemini-4-neon",
        "input": [
            {"type": "message", "role": "user", "content": "hi"},
            {"type": "reasoning", "summary": [{"type": "summary_text", "text": "plan"}]},
            {"type": "function_call", "call_id": "c1", "name": "f1", "arguments": '{"a":1}'},
            {"type": "function_call", "call_id": "c2", "name": "f2", "arguments": '{"b":2}'},
            {"type": "function_call_output", "call_id": "c1", "output": "r1"},
            {"type": "function_call_output", "call_id": "c2", "output": "r2"},
        ],
        "temperature": 0.4,
        "reasoning": {"effort": "low", "summary": "auto"},
    })
    assert neon_body["generationConfig"]["thinkingConfig"] == {
        "thinkingLevel": "low",
        "includeThoughts": True,
    }
    # Consecutive model parts (reasoning + 2 functionCalls) and user parts (2 functionResponses) are merged.
    assert [c["role"] for c in neon_body["contents"]] == ["user", "model", "user"]
    assert len(neon_body["contents"][1]["parts"]) == 3
    assert len(neon_body["contents"][2]["parts"]) == 2
    # First functionCall without thoughtSignature gets bypass marker; sibling remains unsigned.
    assert neon_body["contents"][1]["parts"][1]["thoughtSignature"] == gemini_codec.SKIP_THOUGHT_SIGNATURE
    assert "thoughtSignature" not in neon_body["contents"][1]["parts"][2]

    # gemini-2.5 uses thinkingBudget instead of thinkingLevel.
    v25_body = gemini_codec.responses_to_gemini({
        "model": "gemini-2.5-pro",
        "input": "hello",
        "reasoning": {"effort": "medium", "summary": "auto"},
    })
    assert v25_body["generationConfig"]["thinkingConfig"] == {
        "thinkingBudget": 8192,
        "includeThoughts": True,
    }

    # omit_temperature and omit_thinking drop those fields cleanly.
    omitted = gemini_codec.responses_to_gemini(
        {
            "model": "gemini-4-neon",
            "input": "hello",
            "temperature": 0.7,
            "reasoning": {"effort": "low"},
        },
        omit_temperature=True,
        omit_thinking=True,
    )
    assert "generationConfig" not in omitted


def test_stream_zero_usage_terminal_defers_for_trailing_real_usage():
    """Regression: gateways like new-api emit finishReason=STOP with zero usage, then a final frame with real usage."""
    dec = gemini_codec.GeminiStreamToResponses(model="gemini-4-neon")
    sse = (
        'data: {"candidates":[{"content":{"role":"model","parts":[{"text":"HELLO"}]},"finishReason":null,"index":0}],'
        '"usageMetadata":{"promptTokenCount":0,"candidatesTokenCount":0,"totalTokenCount":0}}\n\n'
        'data: {"candidates":[{"content":{"role":"model","parts":[]},"finishReason":"STOP","index":0}],'
        '"usageMetadata":{"promptTokenCount":0,"candidatesTokenCount":0,"totalTokenCount":0}}\n\n'
        'data: {"candidates":[{"content":{"role":"model","parts":[]},"finishReason":"STOP","index":0}],'
        '"usageMetadata":{"promptTokenCount":43,"candidatesTokenCount":5,"thoughtsTokenCount":33,"totalTokenCount":81}}\n\n'
    ).encode("utf-8")

    restored = dec.feed(sse) + dec.close()
    text = restored.decode("utf-8")
    assert "event: response.completed" in text
    assert dec.usage == {
        "input_tokens": 43,
        "output_tokens": 38,
        "total_tokens": 81,
        "input_tokens_details": {"cached_tokens": 0},
        "output_tokens_details": {"reasoning_tokens": 33},
    }
    # Verify the emitted response.completed payload also carries the real usage.
    completed_line = next(
        ln[6:] for ln in text.splitlines()
        if ln.startswith("data: ") and '"type":"response.completed"' in ln
    )
    completed = json.loads(completed_line)["response"]
    assert completed["usage"]["input_tokens"] == 43
    assert completed["usage"]["output_tokens"] == 38
    assert completed["usage"]["total_tokens"] == 81


# ─── Protocol matrix, toolkit, adapter, and 3-ingress builds ─────────


def test_protocol_matrix_toolkit_and_three_ingress_builds():
    ch = _make_channel()
    assert provider_registry.adapter_for_channel(ch).name == "gemini-api"
    assert protocol_registry.get_toolkit("gemini").name == "gemini"

    caps = matrix.capabilities_for_channel(ch)
    assert caps.protocol == "gemini"
    for ingress in ("anthropic", "chat", "responses"):
        plan = matrix.DEFAULT_MATRIX.plan(ingress, "gemini", capabilities=caps)
        assert plan.upstream_protocol == "gemini"
        assert "responses_to_gemini" in plan.required_transforms

    async def _run():
        # 1. Responses ingress
        r_req = await ch.build_upstream_request(
            {"model": "gemini-4-neon", "input": "ping", "stream": True},
            "gemini-4-neon",
            ingress_protocol="responses",
        )
        assert r_req.url == "https://gateway.example.com/v1beta/models/gemini-4-neon:streamGenerateContent?alt=sse"
        assert r_req.headers["x-goog-api-key"] == "sk-test-key"
        assert "authorization" not in r_req.headers
        assert json.loads(r_req.body)["contents"][0]["parts"][0]["text"] == "ping"
        assert r_req.translator_ctx["gemini_stream"] is not None

        # 2. Chat ingress
        c_req = await ch.build_upstream_request(
            {
                "model": "gemini-4-neon",
                "messages": [{"role": "user", "content": "hi chat"}],
                "stream": False,
            },
            "gemini-4-neon",
            ingress_protocol="chat",
        )
        assert c_req.url == "https://gateway.example.com/v1beta/models/gemini-4-neon:generateContent"
        assert c_req.translator_ctx["response_translator"] == "chat_to_responses"
        gemini_resp = json.dumps({
            "candidates": [{
                "content": {"role": "model", "parts": [{"text": "hello chat"}]},
                "finishReason": "STOP",
            }],
            "usageMetadata": {"promptTokenCount": 5, "candidatesTokenCount": 2, "totalTokenCount": 7},
        }).encode("utf-8")
        restored_bytes = await provider_registry.restore_response_bytes(
            ch, gemini_resp, translator_ctx=c_req.translator_ctx,
        )
        chat_out = protocol_runtime.apply_non_stream_response_translator(
            json.loads(restored_bytes), c_req.translator_ctx,
        )
        assert chat_out["choices"][0]["message"]["content"] == "hello chat"
        assert chat_out["usage"]["prompt_tokens"] == 5

        # 3. Anthropic ingress with thinking bridge
        a_req = await ch.build_upstream_request(
            {
                "model": "gemini-4-neon",
                "max_tokens": 256,
                "system": "be brief",
                "messages": [{"role": "user", "content": "hi anthropic"}],
                "stream": False,
            },
            "gemini-4-neon",
            ingress_protocol="anthropic",
        )
        assert a_req.translator_ctx["response_translator"] == "anthropic_to_responses"
        assert a_req.translator_ctx["gemini_anthropic_reasoning_bridge"] is True
        gemini_resp_with_thought = json.dumps({
            "candidates": [{
                "content": {
                    "role": "model",
                    "parts": [
                        {"text": "thinking...", "thought": True, "thoughtSignature": "sig-123"},
                        {"text": "hello anthropic"},
                    ],
                },
                "finishReason": "STOP",
            }],
            "usageMetadata": {"promptTokenCount": 8, "candidatesTokenCount": 3, "thoughtsTokenCount": 4, "totalTokenCount": 15},
        }).encode("utf-8")
        restored_a = await provider_registry.restore_response_bytes(
            ch, gemini_resp_with_thought, translator_ctx=a_req.translator_ctx,
        )
        anth_out = protocol_runtime.apply_non_stream_response_translator(
            json.loads(restored_a), a_req.translator_ctx,
        )
        assert anth_out["stop_reason"] == "end_turn"
        assert any(b.get("type") == "text" and b.get("text") == "hello anthropic" for b in anth_out["content"])
        assert any(b.get("type") == "thinking" for b in anth_out["content"])

    asyncio.run(_run())


# ─── Auth mode policy & probe fallback ───────────────────────────────


def test_official_google_never_uses_bearer_and_third_party_falls_back():
    official = _make_channel(
        name="google-official",
        base_url="https://generativelanguage.googleapis.com/v1beta",
        provider_id="google-ai-studio",
    )
    assert is_official_google_gemini_url(official.base_url) is True
    assert official.allowed_auth_modes() == ("x-goog-api-key",)
    assert official.next_fallback_auth_mode({"x-goog-api-key"}) is None

    third_party = _make_channel(name="third-party", base_url="https://relay.example.com")
    assert third_party.allowed_auth_modes() == ("x-goog-api-key", "bearer", "query")
    assert third_party.next_fallback_auth_mode({"x-goog-api-key"}) == "bearer"
    assert third_party.next_fallback_auth_mode({"x-goog-api-key", "bearer"}) == "query"
    assert third_party.next_fallback_auth_mode({"x-goog-api-key", "bearer", "query"}) is None


def test_probe_gemini_channel_falls_back_on_401_and_remembers_mode(monkeypatch):
    ch = _make_channel(name="bearer-only-relay", base_url="https://bearer-only.example.com")
    seen_headers: list[dict[str, str]] = []

    class _FakeClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, headers=None, content=None):
            seen_headers.append(dict(headers or {}))
            if "authorization" not in {k.lower() for k in (headers or {})}:
                return httpx.Response(401, json={"error": {"message": "need bearer"}})
            return httpx.Response(200, json={
                "candidates": [{"content": {"role": "model", "parts": [{"text": "2"}]}, "finishReason": "STOP"}],
            })

    monkeypatch.setattr(probe.network, "async_client", lambda **kw: _FakeClient())

    ok, _ms, reason = asyncio.run(probe.probe_channel_model(ch, "gemini-4-neon"))
    assert ok is True, reason
    assert len(seen_headers) == 2
    assert "x-goog-api-key" in seen_headers[0]
    assert seen_headers[1].get("authorization") == "Bearer sk-test-key"
    # Auth mode is remembered for subsequent calls.
    assert ch.active_auth_mode() == "bearer"


# ─── Model discovery & catalog preset ────────────────────────────────


def test_gemini_model_discovery_native_and_openai_fallback():
    preset = get_preset("google-ai-studio", "native")
    assert preset is not None
    assert "gemini" in preset.protocols
    assert preset.models_auth == "x-goog-api-key"
    assert preset.models_parser == "gemini-models"

    parsed = models_discovery._parse_gemini_models({
        "models": [
            {"name": "models/gemini-2.5-pro", "supportedGenerationMethods": ["generateContent", "countTokens"]},
            {"name": "models/text-embedding-004", "supportedGenerationMethods": ["embedContent"]},
            {"name": "models/gemini-4-neon"},
        ],
    })
    assert parsed == ["gemini-2.5-pro", "gemini-4-neon"]

    assert models_discovery.derive_custom_gemini_models_url("https://anyrouter.top") == "https://anyrouter.top/v1beta/models"
    assert models_discovery.derive_custom_gemini_models_url("https://generativelanguage.googleapis.com/v1beta") == (
        "https://generativelanguage.googleapis.com/v1beta/models"
    )

    calls: list[tuple[str, str, str]] = []

    async def _fake_discoverer(endpoint, api_key, *, auth="bearer", parser="openai-data-id", **_kw):
        calls.append((endpoint, auth, parser))
        if endpoint.endswith("/v1beta/models"):
            raise models_discovery.ModelsDiscoveryError("HTTP 404", status=404)
        return ["gemini-4-neon", "gemini-4-carbon"]

    dummy_control = SimpleNamespace(_authorize=lambda *a, **kw: None)
    cmd = DiscoveryCommand(
        base_url="https://anyrouter.top",
        api_key="sk-test",
        protocol=ChannelProtocol.GEMINI,
    )
    res = asyncio.run(run_model_discovery(dummy_control, object(), cmd, discoverer=_fake_discoverer))
    assert res.error is None
    assert res.models == ("gemini-4-neon", "gemini-4-carbon")
    assert calls == [
        ("https://anyrouter.top/v1beta/models", "x-goog-api-key", "gemini-models"),
        ("https://anyrouter.top/v1/models", "bearer", "openai-data-id"),
    ]


def test_registry_instantiates_gemini_api_channel():
    assert registry._channel_factories.get("gemini") is GeminiApiChannel


def test_url_secret_redaction_and_google_array_error_handling():
    exc = RuntimeError("ReadTimeout for url 'https://relay.example.com/v1beta/models/gemini-4-neon:generateContent?key=sk-secret123456789'")
    redacted = protocol_runtime.exception_text(exc)
    assert "sk-secret123456789" not in redacted
    assert "?key=[redacted]" in redacted

    # Google streaming endpoints may return JSON array error payloads: [{"error": {...}}].
    dec = gemini_codec.GeminiStreamToResponses(model="gemini-4-neon")
    raw_err = json.dumps([{
        "error": {"code": 400, "message": "Invalid argument in contents", "status": "INVALID_ARGUMENT"},
    }]).encode("utf-8")
    out = json.loads(dec.feed(raw_err))
    assert out["status"] == "failed"
    assert out["error"]["code"] == "INVALID_ARGUMENT"
    assert "Invalid argument" in out["error"]["message"]
    assert dec.google_error is not None


def test_responses_ws_supports_gemini_via_sse_bridge():
    from src.openai import responses_ws
    ch = _make_channel()
    assert responses_ws._is_ws_capable_channel(ch) is True
    assert responses_ws._responses_ws_upstream_transport(ch) == "sse"


def test_full_failover_pipeline_three_ingresses_and_401_auth_fallback(monkeypatch):
    """End-to-end through scheduler -> failover.run_failover -> http_runtime -> GeminiApiAdapter -> log_db/affinity."""
    from src import affinity, config, cooldown, failover, log_db, scheduler, scorer, state_db, upstream
    from src.openai import store as openai_store

    state_db.init()
    log_db.init()
    openai_store.init()

    ch = _make_channel(name="gemini-e2e", base_url="https://relay.example.com")
    seen_requests: list[tuple[str, dict[str, str], dict]] = []
    require_bearer = {"enabled": False}

    def _handler(request: httpx.Request) -> httpx.Response:
        hdrs = {k.lower(): v for k, v in request.headers.items()}
        payload = json.loads(request.content.decode("utf-8"))
        seen_requests.append((str(request.url), hdrs, payload))
        if require_bearer["enabled"] and hdrs.get("authorization") != "Bearer sk-test-key":
            return httpx.Response(401, json={"error": {"message": "bearer required"}})
        if ":streamGenerateContent" in str(request.url):
            sse = (
                'data: {"candidates":[{"content":{"role":"model","parts":[{"text":"think","thought":true,"thoughtSignature":"sig-1"}]},"finishReason":null,"index":0}],'
                '"usageMetadata":{"promptTokenCount":0,"candidatesTokenCount":0,"totalTokenCount":0}}\n\n'
                'data: {"candidates":[{"content":{"role":"model","parts":[{"text":"PIPELINE_OK"}]},"finishReason":null,"index":0}],'
                '"usageMetadata":{"promptTokenCount":0,"candidatesTokenCount":0,"totalTokenCount":0}}\n\n'
                'data: {"candidates":[{"content":{"role":"model","parts":[]},"finishReason":"STOP","index":0}],'
                '"usageMetadata":{"promptTokenCount":0,"candidatesTokenCount":0,"totalTokenCount":0}}\n\n'
                'data: {"candidates":[{"content":{"role":"model","parts":[]},"finishReason":"STOP","index":0}],'
                '"usageMetadata":{"promptTokenCount":21,"candidatesTokenCount":4,"thoughtsTokenCount":10,"totalTokenCount":35}}\n\n'
            ).encode("utf-8")
            return httpx.Response(200, content=sse, headers={"content-type": "text/event-stream"})
        return httpx.Response(
            200,
            json={
                "candidates": [{
                    "content": {"role": "model", "parts": [{"text": "PIPELINE_NON_STREAM"}]},
                    "finishReason": "STOP",
                }],
                "usageMetadata": {"promptTokenCount": 11, "candidatesTokenCount": 3, "totalTokenCount": 14},
            },
        )

    transport = httpx.MockTransport(_handler)
    mock_client = httpx.AsyncClient(transport=transport)

    async def _run():
        # Install our single GeminiApiChannel in registry
        monkeypatch.setattr(registry, "all_channels", lambda: [ch])
        monkeypatch.setattr(registry, "enabled_channels", lambda: [ch])
        monkeypatch.setattr(registry, "get_channel", lambda k: ch if k == ch.key else None)
        upstream.set_client(mock_client)
        monkeypatch.setattr(failover, "_pick_non_direct_proxy_name", lambda *a, **kw: None)

        async def _consume(resp) -> bytes:
            if hasattr(resp, "body_iterator"):
                buf = bytearray()
                async for part in resp.body_iterator:
                    buf.extend(part if isinstance(part, bytes) else str(part).encode("utf-8"))
                return bytes(buf)
            return bytes(resp.body)

        try:
            # 1. Responses streaming through full failover + http_runtime commit gate
            r_body = {"model": "gemini-4-neon", "input": "hello", "stream": True}
            sched = scheduler.schedule(r_body, "test-key", "127.0.0.1", ingress_protocol="responses")
            assert sched.candidates and sched.candidates[0][0] is ch
            resp = await failover.run_failover(
                sched, r_body, "req-resp-stream", "test-key", "127.0.0.1",
                is_stream=True, start_time=1.0, ingress_protocol="responses",
            )
            assert resp.status_code == 200
            raw = (await _consume(resp)).decode("utf-8")
            assert "event: response.completed" in raw
            assert "PIPELINE_OK" in raw
            assert '"total_tokens":35' in raw

            # 2. Chat streaming through full failover
            c_body = {
                "model": "gemini-4-neon",
                "messages": [{"role": "user", "content": "hi"}],
                "stream": True,
                "stream_options": {"include_usage": True},
            }
            sched_c = scheduler.schedule(c_body, "test-key", "127.0.0.1", ingress_protocol="chat")
            resp_c = await failover.run_failover(
                sched_c, c_body, "req-chat-stream", "test-key", "127.0.0.1",
                is_stream=True, start_time=1.0, ingress_protocol="chat",
            )
            assert resp_c.status_code == 200
            raw_c = (await _consume(resp_c)).decode("utf-8")
            assert "PIPELINE_OK" in raw_c
            assert "[DONE]" in raw_c

            # 3. Anthropic streaming through full failover (with thinking bridge)
            a_body = {
                "model": "gemini-4-neon",
                "max_tokens": 128,
                "messages": [{"role": "user", "content": "hi"}],
                "stream": True,
            }
            sched_a = scheduler.schedule(a_body, "test-key", "127.0.0.1", ingress_protocol="anthropic")
            resp_a = await failover.run_failover(
                sched_a, a_body, "req-anth-stream", "test-key", "127.0.0.1",
                is_stream=True, start_time=1.0, ingress_protocol="anthropic",
            )
            assert resp_a.status_code == 200
            raw_a = (await _consume(resp_a)).decode("utf-8")
            assert "event: message_start" in raw_a
            assert "PIPELINE_OK" in raw_a
            assert "event: message_stop" in raw_a

            # 4. 401 auth fallback through full failover (x-goog-api-key -> bearer) without cooling down channel
            clear_auth_mode_cache()
            require_bearer["enabled"] = True
            before_count = len(seen_requests)
            r_ns = {"model": "gemini-4-neon", "input": "auth fallback", "stream": False}
            sched_4 = scheduler.schedule(r_ns, "test-key", "127.0.0.1", ingress_protocol="responses")
            resp_4 = await failover.run_failover(
                sched_4, r_ns, "req-401-fallback", "test-key", "127.0.0.1",
                is_stream=False, start_time=1.0, ingress_protocol="responses",
            )
            assert resp_4.status_code == 200
            out_4 = json.loads(await _consume(resp_4))
            assert out_4["output_text"] == "PIPELINE_NON_STREAM"
            # Two upstream calls: first x-goog-api-key (401), then bearer (200)
            assert len(seen_requests) - before_count == 2
            assert "x-goog-api-key" in seen_requests[before_count][1]
            assert seen_requests[before_count + 1][1].get("authorization") == "Bearer sk-test-key"
            assert ch.active_auth_mode() == "bearer"
            assert not cooldown.is_blocked(ch.key, "gemini-4-neon")
        finally:
            await mock_client.aclose()

    asyncio.run(_run())
