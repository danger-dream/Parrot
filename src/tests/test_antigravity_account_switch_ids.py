"""Account-local Antigravity IDs through actual ingress and failover."""
from __future__ import annotations

import copy
import json

import httpx
import pytest

from src import config, cooldown, oauth_manager, upstream
from src.antigravity import request_context
from src.channel import registry
from src.oauth import antigravity
from src.tests.test_antigravity_request_context import MODEL, ENUM
from src.tests.test_cc331_runtime_fixes import setup_runtime
import server


@pytest.fixture(autouse=True)
def account_sessions(setup_runtime):
    request_context.clear_for_tests()
    cooldown.clear_all()
    yield
    request_context.clear_for_tests()
    cooldown.clear_all()


def configure():
    def mutate(cfg):
        cfg["channels"] = []
        cfg["channelSelection"] = "order"
        cfg["antigravityOAuth"]["enabled"] = True
        cfg["antigravityOAuth"]["tlsFingerprint"]["enabled"] = False
        cfg["retry"]["transient"]["enabled"] = False
        cfg["oauthAccounts"] = [{
            "provider": "antigravity", "email": f"{name}@example.test", "project_id": f"project-{name}",
            "access_token": f"fake-{name}", "refresh_token": f"refresh-{name}",
            "expired": "2999-01-01T00:00:00Z", "enabled": True, "weight": 100 if name == "a" else 10,
            "models": [MODEL], "account_model_catalog": {
                "antigravityGenerationBaseUrl": antigravity.daily_api_base_url(),
                "models": [{"id": MODEL, "antigravitySources": [{
                    "baseUrl": antigravity.daily_api_base_url(), "modelEnum": ENUM, "thinkingLevel": 2,
                }]}],
            },
        } for name in ("a", "b")]
    config.update(mutate)
    registry.rebuild_from_config()


def identifiers(wire):
    labels = wire["request"]["labels"]
    return (wire["request"]["sessionId"], labels["cascade_id"], labels["root_cascade_id"], labels["trajectory_id"])


@pytest.mark.parametrize("ingress", ["responses", "chat", "anthropic"])
@pytest.mark.parametrize("explicit", [False, True])
@pytest.mark.parametrize("failure", [429, 503])
@pytest.mark.asyncio
async def test_account_switch_ids_and_next_turn(setup_runtime, monkeypatch, ingress, explicit, failure):
    configure()
    async def token(channel):
        return oauth_manager.get_account(channel.account_key)["access_token"]
    monkeypatch.setattr(oauth_manager, "ensure_channel_token", token)
    seen = []
    phase = 0
    def handle(req):
        wire = json.loads(req.content)
        seen.append((req.headers["authorization"], wire))
        if phase == 1 and req.headers["authorization"] == "Bearer fake-a":
            details = [{"@type": "type.googleapis.com/google.rpc.ErrorInfo", "reason": "QUOTA_EXHAUSTED"},
                       {"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": "3600s"}]
            return httpx.Response(failure, json={"error": {
                "code": failure, "status": "RESOURCE_EXHAUSTED" if failure == 429 else "UNAVAILABLE",
                "message": "quota exhausted" if failure == 429 else "temporarily unavailable",
                "details": details if failure == 429 else [],
            }})
        return httpx.Response(200, json={"response": {"candidates": [{
            "content": {"role": "model", "parts": [{"text": f"answer {phase}"}]}, "finishReason": "STOP",
        }], "usageMetadata": {"promptTokenCount": 2, "candidatesTokenCount": 3, "totalTokenCount": 5}}})
    messages = [{"role": "user", "content": "first question"}]
    body = {"model": MODEL, "stream": False}
    if explicit:
        body["metadata"] = {"session_id": "client-session-to-isolate"}
    headers = {"authorization": "Bearer audit-internal-key", "content-type": "application/json"}
    path = {"responses": "/v1/responses", "chat": "/v1/chat/completions", "anthropic": "/v1/messages"}[ingress]
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as mock:
        upstream.set_client(mock)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url="http://test") as client:
            for phase in range(4):
                if phase == 2:
                    oauth_manager.set_enabled("antigravity:a@example.test:project-a", False, "user")
                    registry.rebuild_from_config()
                if phase == 3:
                    cooldown.clear_all()
                    oauth_manager.set_enabled("antigravity:a@example.test:project-a", True)
                    oauth_manager.set_enabled("antigravity:b@example.test:project-b", False, "user")
                    registry.rebuild_from_config()
                if phase:
                    messages.extend([{"role": "assistant", "content": f"answer {phase-1}"},
                                     {"role": "user", "content": f"question {phase+1}"}])
                if ingress == "responses":
                    body.update(input=copy.deepcopy(messages), store=False)
                else:
                    body.update(messages=copy.deepcopy(messages), max_tokens=128)
                response = await client.post(path, json=body, headers=headers)
                assert response.status_code == 200, response.text
    assert [account for account, _ in seen] == ["Bearer fake-a", "Bearer fake-a", "Bearer fake-b", "Bearer fake-b", "Bearer fake-a"]
    a0, a, b, b1, a1 = [wire for _, wire in seen]
    assert identifiers(a0) == identifiers(a)
    assert identifiers(b) == identifiers(b1)
    assert all(x != y for x, y in zip(identifiers(a), identifiers(b)))
    assert all(x != y for x, y in zip(identifiers(b1), identifiers(a1)))
    if explicit:
        assert identifiers(a1) == identifiers(a)
    assert len({wire["requestId"] for _, wire in seen}) == len(seen)
    assert a["request"]["labels"]["request_id"] != b["request"]["labels"]["request_id"]
    assert b["request"]["labels"]["request_id"].endswith("-0")
    assert b1["request"]["labels"]["request_id"].endswith("-1")
    assert a["request"]["contents"] == b["request"]["contents"]
    for account, wire in seen:
        assert wire["project"] == ("project-a" if account.endswith("fake-a") else "project-b")
        assert "client-session-to-isolate" not in json.dumps(wire)
