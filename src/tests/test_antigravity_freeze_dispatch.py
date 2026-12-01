from __future__ import annotations

from contextlib import asynccontextmanager
from types import SimpleNamespace

import httpx
import pytest

from src import cooldown, image_catalog, state_db
from src.antigravity import DispatchGuardError, images, quota
from src.channel import registry
from src.channel.antigravity_oauth_channel import AntigravityOAuthChannel
from src.openai import images_openai_compat as compat
from src.tests.test_antigravity_oauth import _import_modules
from src.tests.test_antigravity_request_context import channel, MODEL
from src.tests.test_images_unified import setup
from src.transports.http import HttpStreamRequest


@pytest.fixture(autouse=True)
def clear_cooldown():
    state_db.init()
    cooldown.clear_all()
    yield
    cooldown.clear_all()


def freeze(ch):
    quota.apply_request_429(ch.state_key, MODEL, {"error": {
        "status": "PERMISSION_DENIED", "details": [{
            "@type": "type.googleapis.com/google.rpc.ErrorInfo", "reason": "VALIDATION_REQUIRED",
        }],
    }}, account_key=ch.account_key, expected_state_key=ch.state_key, http_status=403)
    assert quota.is_account_validation_blocked(ch.account_key)


@pytest.mark.asyncio
async def test_text_rechecks_freeze_after_token_wait(m, monkeypatch):
    ch = await channel(m, monkeypatch)
    async def token(*args, **kwargs):
        freeze(ch)
        return "fixture-token"
    monkeypatch.setattr(m["oauth_manager"], "ensure_channel_token", token)
    with pytest.raises(DispatchGuardError) as error:
        await ch.build_upstream_request({"model": MODEL, "input": "hello"}, MODEL)
    assert error.value.code == "antigravity_validation_required"


@pytest.mark.asyncio
@pytest.mark.parametrize("native", [False, True])
async def test_text_rechecks_freeze_at_physical_handoff(m, monkeypatch, native):
    ch = await channel(m, monkeypatch)
    request = await ch.build_upstream_request({"model": MODEL, "input": "hello"}, MODEL)
    sent = []
    @asynccontextmanager
    async def physical(raw):
        freeze(ch)
        if native:
            raw.extensions["parrot_before_native_handoff"]()
        else:
            await raw.extensions["trace"]("http11.send_request_headers.started", {})
        sent.append(True)
        yield httpx.Response(200)
    raw = HttpStreamRequest("POST", request.url, request.headers, request.body, 5, 5)
    with pytest.raises(DispatchGuardError) as error:
        async with request.stream_context_hook(raw, physical):
            pass
    assert error.value.code == "antigravity_validation_required"
    assert not sent


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["token", "client", "headers"])
async def test_plain_images_recheck_freeze_before_send(setup, monkeypatch, stage):
    account = next(a for a in setup[0]["oauthAccounts"] if a["provider"] == "antigravity")
    ch = AntigravityOAuthChannel(account)
    ch.tls_fingerprint = None
    source = next(s for s in image_catalog.sources() if s.provider == "antigravity")
    monkeypatch.setattr(registry, "_channels", {ch.key: ch})
    async def headers():
        if stage == "token":
            freeze(ch)
        return {}
    monkeypatch.setattr(ch, "build_media_headers", headers)
    sent = []
    class Transport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request):
            if stage == "headers":
                freeze(ch)
            await request.extensions["trace"]("http11.send_request_headers.started", {})
            sent.append(True)
            return httpx.Response(200, json={})
    @asynccontextmanager
    async def client(**kwargs):
        async with httpx.AsyncClient(transport=Transport()) as session:
            if stage == "client":
                freeze(ch)
            yield session
    monkeypatch.setattr(images.network, "async_client", client)
    parsed = compat._ParsedRequest(model=source.model, prompt="boat")
    with pytest.raises(DispatchGuardError) as error:
        await images.request(source, parsed, prompt="boat", n=1, action="generate", cfg={})
    assert error.value.code == "antigravity_validation_required"
    assert not sent


@pytest.mark.asyncio
@pytest.mark.parametrize("native", [False, True])
async def test_fingerprinted_images_recheck_freeze_at_handoff(m, monkeypatch, native):
    import src.transports as transports
    ch = await channel(m, monkeypatch)
    sent = []
    @asynccontextmanager
    async def physical(raw):
        freeze(ch)
        if native:
            raw.extensions["parrot_before_native_handoff"]()
        else:
            await raw.extensions["trace"]("http11.send_request_headers.started", {})
        sent.append(True)
        yield httpx.Response(200)
    async def open_response(**kwargs):
        req = kwargs["upstream_req"]
        raw = HttpStreamRequest("POST", req.url, req.headers, req.body, 5, 5)
        try:
            if req.stream_context_hook:
                async with req.stream_context_hook(raw, physical):
                    pass
            else:
                sent.append(True)
        except DispatchGuardError as error:
            return SimpleNamespace(ok=False, error=SimpleNamespace(
                error_detail=error.message, outcome="candidate_guard", error_code=error.code,
            ))
        pytest.fail("image request was not rejected before physical dispatch")
    monkeypatch.setattr(transports, "open_response_with_proxy_chain", open_response)
    with pytest.raises(DispatchGuardError) as error:
        await images._fingerprinted_post(ch, model="gemini-3.1-flash-image", url="https://fixture.invalid/image", headers={}, body=b"{}", timeout_seconds=5)
    assert error.value.code == "antigravity_validation_required"
    assert not sent


@pytest.mark.asyncio
@pytest.mark.parametrize("native", [False, True])
@pytest.mark.parametrize("automatic", [False, True])
async def test_control_plane_checks_freeze_at_handoff_but_keeps_manual_reads(m, monkeypatch, native, automatic):
    from contextlib import nullcontext
    from src.oauth import antigravity as provider
    from src.transports import go_tls
    ch = await channel(m, monkeypatch)
    om = m["oauth_manager"]
    monkeypatch.setattr(provider, "_ag_cfg", lambda: {
        "enabled": True,
        "tlsFingerprint": {"enabled": native, "profile": provider.DEFAULT_TLS_PROFILE},
    })
    sent = []
    def physical(*args, **kwargs):
        freeze(ch)
        extensions = kwargs.get("extensions") or {}
        if native:
            callback = extensions.get("parrot_before_native_handoff")
            if callback:
                callback()
        else:
            callback = extensions.get("trace")
            if callback:
                callback("http11.send_request_headers.started", {})
        sent.append(True)
        return httpx.Response(200)
    monkeypatch.setattr(go_tls, "request_sync", physical)
    monkeypatch.setattr(provider.network, "post_sync", physical)
    work = om._automatic_antigravity_work(om.get_account(ch.account_key)) if automatic else nullcontext()
    with work:
        if automatic:
            with pytest.raises(om._AutomaticAccountUnavailable, match="validation_required"):
                provider.request_sync("POST", "https://fixture.invalid/quota", proxy_channel=ch.key)
            assert not sent
        else:
            assert provider.request_sync("POST", "https://fixture.invalid/quota", proxy_channel=ch.key).status_code == 200
            assert sent == [True]
