"""Gemini Native end-to-end settlement and bounded discovery."""
from __future__ import annotations

import json
import time
from types import SimpleNamespace

import httpx
import pytest

from src import model_pricing, models_discovery, scheduler
from src.channel.gemini_api_channel import clear_auth_mode_cache
from src.management_control.channels.discovery import run_model_discovery
from src.management_control.channels.models import ChannelProtocol, DiscoveryCommand
from src.tests.test_gemini_native_regressions import channel, sse
from src.tests.test_openai_responses_ws import _import_modules, _setup, _isolate_ws_config


@pytest.mark.asyncio
@pytest.mark.parametrize("ingress", ["responses", "chat", "anthropic"])
@pytest.mark.parametrize("stream", [False, True])
async def test_http_native_six_routes_settle_bound_price(monkeypatch, m, ingress, stream):
    cfg = _setup(m)
    from src.openai import store
    store.init()
    clear_auth_mode_cache()
    ch = channel()
    cfg["pricing"] = {"enabled": True}
    target = "google/gemini-review"
    cfg["modelBindings"] = {"defaults": {"test-model": {"target": target, "source": "test"}}, "scoped": {}}
    model_pricing.initialize()
    monkeypatch.setattr(model_pricing, "_catalog", {target: model_pricing.PricingEntry(2e-6, 4e-6, 0, 0)})
    monkeypatch.setattr(model_pricing, "_catalog_models", {target: {
        "id": "gemini-review", "name": "Gemini Review", "limit": {"context": 100000, "output": 10000},
        "cost": {"input": 2, "output": 4},
    }})
    monkeypatch.setattr(m["registry"], "all_channels", lambda: [ch])
    monkeypatch.setattr(m["registry"], "enabled_channels", lambda: [ch])
    monkeypatch.setattr(m["registry"], "get_channel", lambda k: ch if k == ch.key else None)
    seen = []
    obj = {"candidates": [{"content": {"parts": [{"text": "COMPLETE"}]}, "finishReason": "STOP"}],
           "usageMetadata": {"promptTokenCount": 2, "candidatesTokenCount": 1, "totalTokenCount": 3}}

    class SplitStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield sse({"candidates": obj["candidates"]})
            yield sse({"usageMetadata": obj["usageMetadata"]})

    def handler(req):
        seen.append(req)
        if req.url.params.get("key") != ch.api_key:
            return httpx.Response(401, json={"error": {"message": "Query auth required"}})
        if stream:
            return httpx.Response(200, stream=SplitStream(), headers={"content-type": "text/event-stream"})
        return httpx.Response(200, json=obj)

    body = {"model": "test-model", "stream": stream}
    if ingress == "responses":
        body["input"] = "hello"
    else:
        body["messages"] = [{"role": "user", "content": "hello"}]
        if ingress == "anthropic":
            body["max_tokens"] = 128
        else:
            body["stream_options"] = {"include_usage": True}
    rid = f"gemini-review-{ingress}-{stream}"
    ld = m["log_db"]
    ld.insert_pending(rid, "127.0.0.1", "ws-key", "test-model", stream, 1, 0, {}, body,
                      ingress_protocol=ingress)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        m["upstream"].set_client(client)
        schedule = scheduler.schedule(body, "ws-key", "127.0.0.1", ingress_protocol=ingress)
        assert schedule.candidates
        response = await m["failover"].run_failover(
            schedule, body, rid, "ws-key", "127.0.0.1", is_stream=stream,
            start_time=time.time(), ingress_protocol=ingress,
        )
        assert response.status_code == 200
        if hasattr(response, "body_iterator"):
            raw = b"".join([part async for part in response.body_iterator])
        else:
            raw = response.body
    assert b"COMPLETE" in raw
    assert len(seen) == 3
    assert ch.active_auth_mode() == "query"
    assert not m["cooldown"].is_blocked(ch.key, "gemini-4-neon")
    rows = [dict(row) for row in ld._get_conn().execute(
        "SELECT * FROM upstream_attempt_usage WHERE root_request_id=? AND outcome='success'", (rid,))]
    assert len(rows) == 1
    assert rows[0]["usage_observed"] == 1
    assert (rows[0]["input_tokens"], rows[0]["output_tokens"]) == (2, 1)
    assert rows[0]["binding_pricing_key"] == target
    assert rows[0]["cost_source"] == "estimated"
    assert rows[0]["cost_ticks"] == 80000


@pytest.mark.parametrize("base,path,expected", [
    ("https://relay.test/proxy/v1beta", None, "https://relay.test/proxy/v1/models"),
    ("https://relay.test/proxy", "/v1beta/models", "https://relay.test/proxy/v1/models"),
    ("https://relay.test/proxy/v1alpha/models/m:generateContent", None, "https://relay.test/proxy/v1/models"),
    ("https://relay.test/proxy/models", None, "https://relay.test/proxy/v1/models"),
    ("https://relay.test/proxy/v1", None, "https://relay.test/proxy/v1/models"),
])
def test_discovery_fallback_preserves_deployment_prefix(base, path, expected):
    assert models_discovery.derive_gemini_openai_models_url(base, path) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("base,status", [
    ("https://relay.test", 403), ("https://relay.test", 429), ("https://relay.test", 500),
    ("https://generativelanguage.googleapis.com", 401),
    ("https://generativelanguage.googleapis.com", 404),
])
async def test_discovery_does_not_mask_errors_or_send_bearer_to_google(base, status):
    calls = []
    async def discoverer(endpoint, key, **kwargs):
        calls.append((endpoint, kwargs["auth"]))
        raise models_discovery.ModelsDiscoveryError(f"HTTP {status}", status=status)
    result = await run_model_discovery(
        SimpleNamespace(_authorize=lambda *a, **kw: None), object(),
        DiscoveryCommand(base_url=base, api_key="synthetic-test-key", protocol=ChannelProtocol.GEMINI),
        discoverer=discoverer,
    )
    assert result.error == f"HTTP {status}"
    assert len(calls) == 1
    assert calls[0][1] == "x-goog-api-key"


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["normal", "repeat", "size", "count", "redirect"])
async def test_native_pagination_limits_and_filtering(monkeypatch, mode):
    seen = []
    first = {"models": [{"name": "models/embedding", "supportedGenerationMethods": ["embedContent"]}],
             "nextPageToken": "a+/?&b"}
    second = {"models": [{"name": "models/gemini-review", "supportedGenerationMethods": ["generateContent"]}]}
    if mode == "size":
        first["padding"] = "a" * 400
        second["padding"] = "b" * 400
        monkeypatch.setattr(models_discovery, "MAX_RESPONSE_BYTES", 800)
    if mode == "count":
        monkeypatch.setattr(models_discovery, "MAX_MODELS", 2)
        first["models"] = [{"name": "models/gemini-a"}, {"name": "models/gemini-b"}]

    def handler(req):
        seen.append(req)
        assert req.url.host == "relay.test"
        assert req.headers["x-goog-api-key"] == "synthetic-test-key"
        if len(seen) == 1 or mode == "repeat":
            return httpx.Response(200, json=first)
        if mode == "redirect":
            return httpx.Response(302, headers={"location": "https://other.test/models"})
        assert req.url.params["pageToken"] == "a+/?&b"
        return httpx.Response(200, json=second)

    def factory(**kwargs):
        assert kwargs["follow_redirects"] is False
        return httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=False)

    async def discover():
        return await models_discovery.discover_models(
            "https://relay.test/v1beta/models", "synthetic-test-key", auth="x-goog-api-key",
            parser="gemini-models", client_factory=factory,
        )
    if mode in {"repeat", "size", "redirect"}:
        with pytest.raises(models_discovery.ModelsDiscoveryError):
            await discover()
        assert len(seen) == 2
    elif mode == "count":
        assert await discover() == ["gemini-a", "gemini-b"]
        assert len(seen) == 1
    else:
        assert await discover() == ["gemini-review"]
        assert len(seen) == 2
