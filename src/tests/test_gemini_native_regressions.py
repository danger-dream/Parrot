"""Gemini Native request constraints, streaming, discovery, WS and billing regressions."""
import asyncio
import json
from dataclasses import replace
from types import SimpleNamespace

import httpx
import pytest

from src.channel.gemini_api_channel import GeminiApiChannel, clear_auth_mode_cache
from src.providers import gemini_codec
from src import models_discovery, model_pricing
from src.management_control.channels.discovery import run_model_discovery
from src.management_control.channels.models import DiscoveryCommand, ChannelProtocol
from src.tests.test_openai_responses_ws import (
    _import_modules, _setup, _isolate_ws_config, FakeWebSocket,
)


def channel():
    return GeminiApiChannel({
        "name": "review-gemini", "baseUrl": "https://relay.example.test",
        "apiKey": "synthetic-test-key", "protocol": "gemini",
        "models": [{"alias": "test-model", "real": "gemini-4-neon"}],
    })


def sse(obj):
    return ("data: " + json.dumps(obj) + "\n\n").encode()


@pytest.mark.parametrize("stop_usage", [None, {"promptTokenCount": 43},
                                        {"promptTokenCount": 0, "totalTokenCount": 0}])
def test_trailing_usage_must_not_be_discarded(stop_usage):
    dec = gemini_codec.GeminiStreamToResponses(model="gemini-4-neon")
    stop = {"candidates": [{"content": {"parts": [{"text": "HELLO"}]}, "finishReason": "STOP"}]}
    if stop_usage is not None:
        stop["usageMetadata"] = stop_usage
    tail = {"usageMetadata": {"promptTokenCount": 43, "candidatesTokenCount": 5,
                             "thoughtsTokenCount": 33, "totalTokenCount": 81}}
    raw = dec.feed(sse(stop)) + dec.feed(sse(tail)) + dec.close()
    completed = [json.loads(line[6:])["response"] for line in raw.decode().splitlines()
                 if line.startswith("data: ") and '"type":"response.completed"' in line][0]
    assert completed["usage"] is not None, completed
    assert completed["usage"]["total_tokens"] == 81, completed["usage"]


@pytest.mark.asyncio
async def test_chat_allowed_tools_preserves_subset_and_auto():
    body = {
        "model": "test-model", "messages": [{"role": "user", "content": "hello"}],
        "tools": [{"type": "function", "function": {"name": name,
                  "parameters": {"type": "object", "properties": {}}}}
                  for name in ("read_record", "delete_record")],
        "tool_choice": {"type": "allowed_tools", "allowed_tools": {
            "mode": "auto", "tools": [{"type": "function", "function": {"name": "read_record"}}],
        }},
    }
    from src.protocols import matrix
    ch = channel()
    matrix.DEFAULT_MATRIX.plan("chat", "gemini", features=matrix.extract_request_features("chat", body),
                               capabilities=matrix.capabilities_for_channel(ch))
    req = await ch.build_upstream_request(body, "gemini-4-neon", ingress_protocol="chat")
    wire = json.loads(req.body)
    print("ALLOWED_TOOLS_WIRE", json.dumps(wire))
    declarations = wire["tools"][0]["functionDeclarations"]
    assert [tool["name"] for tool in declarations] == ["read_record"], wire
    assert wire["toolConfig"]["functionCallingConfig"]["mode"] == "AUTO"


@pytest.mark.asyncio
@pytest.mark.parametrize("base,path", [
    ("https://relay.example.test/v1beta", None),
    ("https://relay.example.test", "/v1beta/models"),
])
async def test_discovery_fallback_with_version_or_pasted_full_url(base, path):
    seen = []
    async def discoverer(endpoint, key, **kwargs):
        seen.append((endpoint, kwargs["auth"], kwargs["parser"]))
        if endpoint == "https://relay.example.test/v1/models":
            return ["gemini-4-neon"]
        raise models_discovery.ModelsDiscoveryError("HTTP 404", status=404)
    result = await run_model_discovery(
        SimpleNamespace(_authorize=lambda *a, **kw: None), object(),
        DiscoveryCommand(base_url=base, api_path=path, api_key="synthetic-test-key",
                         protocol=ChannelProtocol.GEMINI), discoverer=discoverer)
    print("DISCOVERY", seen, result)
    assert result.error is None, seen
    assert result.models == ("gemini-4-neon",)


@pytest.mark.asyncio
async def test_native_models_discovery_reads_next_page():
    seen = []
    def handler(req):
        seen.append(str(req.url))
        if req.url.params.get("pageToken") == "page-two":
            return httpx.Response(200, json={"models": [{"name": "models/gemini-4-carbon"}]})
        return httpx.Response(200, json={
            "models": [{"name": "models/gemini-4-neon"}], "nextPageToken": "page-two"})
    def factory(**kwargs):
        return httpx.AsyncClient(transport=httpx.MockTransport(handler))
    result = await models_discovery.discover_models(
        "https://relay.example.test/v1beta/models", "synthetic-test-key",
        auth="x-goog-api-key", parser="gemini-models", client_factory=factory)
    print("PAGINATION", seen, result)
    assert result == ["gemini-4-neon", "gemini-4-carbon"]


def test_bound_gemini_tariff_is_used():
    binding = model_pricing.PricingBinding(
        channel_key="api:review-gemini", channel_type="api", upstream_protocol="openai-responses",
        client_visible_model="test-model", outbound_model_id="gemini-4-neon",
        provider_id="google", model_id="gemini-4-neon", pricing_key="google/gemini-4-neon",
        binding_source="metadata_manual", source_revision="test",
        tariff=model_pricing.PricingEntry(2e-6, 4e-6, 0, 0), tariff_source="models.dev",
        binding_json="{}", binding_version="test",
    )
    control = model_pricing.estimate_cost_from_binding(binding, input_tokens=100, output_tokens=50)
    actual = model_pricing.estimate_cost_from_binding(replace(binding, upstream_protocol="gemini"),
                                                     input_tokens=100, output_tokens=50)
    print("PRICE_CONTROL", control, "PRICE_GEMINI", actual)
    assert control is not None
    assert actual == control


@pytest.mark.asyncio
@pytest.mark.parametrize("auth_mode", ["x-goog-api-key", "bearer", "query"])
@pytest.mark.parametrize("wire_format", ["sse", "json", "error-array"])
async def test_ws_gemini_native_stream_and_auth_fallback(monkeypatch, m, auth_mode, wire_format):
    _setup(m)
    from src.openai import store
    store.init()
    clear_auth_mode_cache()
    ch = channel()
    monkeypatch.setattr(m["registry"], "all_channels", lambda: [ch])
    monkeypatch.setattr(m["registry"], "enabled_channels", lambda: [ch])
    monkeypatch.setattr(m["registry"], "get_channel", lambda k: ch if k == ch.key else None)
    seen = []
    def handler(req):
        seen.append({k: v for k, v in req.headers.items() if k in ("authorization", "x-goog-api-key")})
        authorized = {
            "x-goog-api-key": req.headers.get("x-goog-api-key") == ch.api_key,
            "bearer": req.headers.get("authorization") == "Bearer " + ch.api_key,
            "query": req.url.params.get("key") == ch.api_key,
        }[auth_mode]
        if not authorized:
            return httpx.Response(401, json={"error": {"message": "Authentication required"}})
        if wire_format == "error-array":
            return httpx.Response(200, json=[{"error": {"code": 400, "status": "INVALID_ARGUMENT",
                                                       "message": "Invalid contents"}}])
        obj = {
            "candidates": [{"content": {"parts": [{"text": "WS_OK"}]}, "finishReason": "STOP"}],
            "usageMetadata": {"promptTokenCount": 2, "candidatesTokenCount": 1, "totalTokenCount": 3},
        }
        if wire_format == "json":
            return httpx.Response(200, json=obj)
        usage = obj.pop("usageMetadata")
        return httpx.Response(200, content=sse(obj) + sse({"usageMetadata": usage}),
                              headers={"content-type": "text/event-stream"})
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        m["upstream"].set_client(client)
        ws = FakeWebSocket({"type": "response.create", "model": "test-model", "input": "hello"})
        await asyncio.wait_for(m["responses_ws"].handle_responses_ws(ws), timeout=5)
    print("WS_REQUESTS", seen, "WS_OUTPUT", ws.sent_texts, "WS_CLOSE", ws.close_calls)
    terminal = "response.failed" if wire_format == "error-array" else "response.completed"
    events = [json.loads(text) for text in ws.sent_texts]
    completed = next(event["response"] for event in events if event.get("type") == terminal)
    if wire_format != "error-array":
        assert completed["usage"]["total_tokens"] == 3
        assert "WS_OK" in json.dumps(completed)
    assert len(seen) == ("x-goog-api-key", "bearer", "query").index(auth_mode) + 1
    assert ch.active_auth_mode() == auth_mode
    assert not m["cooldown"].is_blocked(ch.key, "gemini-4-neon")


@pytest.mark.asyncio
async def test_ws_query_auth_transport_error_is_redacted_in_logs(monkeypatch, m):
    _setup(m)
    clear_auth_mode_cache()
    ch = channel()
    ch.remember_auth_mode("query")
    monkeypatch.setattr(m["registry"], "all_channels", lambda: [ch])
    monkeypatch.setattr(m["registry"], "enabled_channels", lambda: [ch])
    monkeypatch.setattr(m["registry"], "get_channel", lambda k: ch if k == ch.key else None)

    class BrokenStream(httpx.AsyncByteStream):
        def __init__(self, url):
            self.url = url
        async def __aiter__(self):
            yield sse({"candidates": [{"content": {"parts": [{"text": "partial"}]}}]})
            raise httpx.ReadError("response read failed for " + self.url)

    def handler(req):
        return httpx.Response(200, stream=BrokenStream(str(req.url)),
                              headers={"content-type": "text/event-stream"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        m["upstream"].set_client(client)
        ws = FakeWebSocket({"type": "response.create", "model": "test-model", "input": "hello"})
        await asyncio.wait_for(m["responses_ws"].handle_responses_ws(ws), timeout=5)
    rows = [dict(row) for row in m["log_db"]._get_conn().execute(
        "SELECT error_detail FROM retry_chain WHERE channel_key=?", (ch.key,))]
    print("WS_LOG_REDACTION", rows)
    assert rows
    assert ch.api_key not in json.dumps(rows)
