"""Regression counterexamples from the independent CC331 protocol audit.

Actual channel builders, fake credentials, no HTTP dispatch. Synthetic cases are
labelled; optional corpus fixtures verify real wire fields without live accounts.
"""
from __future__ import annotations

import copy
import json
import re
from pathlib import Path
from types import SimpleNamespace

import pytest

from src.providers import registry as providers
from src.tests.test_cc_model_profiles import channel, fake_credentials
from src.transform import cc_mimicry as cc

SID = "11111111-1111-4111-8111-111111111111"
PID = "22222222-2222-4222-8222-222222222222"
MODEL = "claude-opus-5-5"
AUTH = ["oauth", "api_key", "compatible"]
CORPUS = Path("/opt/src-space/rev/cc-rev/corpus/v2.1.331-full")
AUTO = [{"type": "dangerous_tool_use", "classifier_context": {"permission_mode": "auto"}}]


def ingress(body, *, version="2.1.331", entrypoint="cli", request_class="main", extra=None):
    cc.capture_cc_headers(body, {
        "user-agent": f"claude-cli/{version} (external, {entrypoint})",
        "x-claude-code-session-id": SID,
        "x-claude-code-request-class": request_class,
        **(extra or {}),
    })
    body[cc.PARROT_CC_SESSION_ID_KEY] = SID
    return body


def native(*, version="2.1.331", entrypoint="cli"):
    return {
        "model": MODEL, "max_tokens": 128000,
        "system": [
            {"type": "text", "text": f"x-anthropic-billing-header: cc_version={version}.abc; cc_entrypoint={entrypoint}; cch=12345; cc_prompt_id={PID}; cc_turn_origin=sdk; cc_prompt_index=0; cc_turn_index=2;"},
            {"type": "text", "text": cc.CLAUDE_SDK_IDENTITY_TEXT},
        ],
        "messages": [{"role": "user", "content": [{"type": "text", "text": "hello"}]}],
        "stream": True,
    }


def non_attribution_billing(text):
    return re.sub(r"\s*(?:cch|cc_prompt_id|cc_prompt_index|cc_turn_index|cc_prev_req)=[^;]*;", "", text)


async def build(body, auth="oauth"):
    before = copy.deepcopy(body)
    req = await channel(auth, body["model"]).build_upstream_request(body, body["model"])
    assert body == before
    p = json.loads(req.body)
    assert not any(k.startswith("_parrot_") for k in p)
    return p, req.headers


@pytest.mark.asyncio
@pytest.mark.parametrize("auth", AUTH)
@pytest.mark.parametrize("version", ["2.1.280", "2.1.282", "2.1.321", "2.1.331"])
async def test_native_identity_and_version_specific_signature(auth, version):
    b = native(version=version, entrypoint="sdk-cli")
    b["fallbacks"] = [{"model": "claude-opus-4-8"}]
    b["thinking"] = {"type": "adaptive", "display": "omitted"}
    p, h = await build(b, auth)
    old = b["system"][0]["text"]
    actual = p["system"][0]["text"]
    assert non_attribution_billing(actual) == non_attribution_billing(old)
    assert cc._billing_prompt_id(p) == h['x-claude-code-prompt-id'] != PID
    assert p["system"][1:] == b["system"][1:]
    assert h["User-Agent"] == f"claude-cli/{version} (external, sdk-cli)"
    assert p["thinking"] == b["thinking"]
    signature = re.search(r"cch=([0-9a-f]{5});", actual)[1]
    assert signature == cc.compute_cch(p, legacy_drop_fallbacks=version == "2.1.280")
    assert cc.compute_cch(p, legacy_drop_fallbacks=True) != cc.compute_cch(p)


@pytest.mark.asyncio
@pytest.mark.parametrize("auth", AUTH)
@pytest.mark.parametrize("with_cache", [False, True])
async def test_native_tools_messages_and_cache_are_not_augmented(auth, with_cache):
    b = native()
    b["tools"] = [{"name": "Write", "input_schema": {"type": "object"}, "defer_loading": True}]
    if with_cache:
        b["system"][1]["cache_control"] = {"type": "ephemeral", "ttl": "1h", "scope": "global"}
        b["messages"][0]["content"][0]["cache_control"] = {"type": "ephemeral"}
    p, h = await build(b, auth)
    for key in ["tools", "messages"]:
        assert p[key] == b[key]
    assert p["system"][1:] == b["system"][1:]
    assert "thinking" not in p and "output_config" not in p
    assert (cc.EXTENDED_CACHE_TTL_BETA in h["anthropic-beta"]) is with_cache


@pytest.mark.asyncio
@pytest.mark.parametrize("auth", AUTH)
async def test_non_native_synthesis_keeps_aliases_and_cache_policy(auth):
    b = {"model": MODEL, "system": "custom instructions",
         "tools": [{"name": "Bash", "input_schema": {"type": "object"}}],
         "messages": [{"role": "user", "content": "hello"}]}
    p, h = await build(b, auth)
    assert "cc_version=2.1.331." in p["system"][0]["text"]
    assert "cc_entrypoint=cli;" in p["system"][0]["text"]
    assert p["system"][1]["text"] == cc.CLAUDE_CODE_IDENTITY_TEXT
    assert p["tools"][0]["name"].startswith("Tool_")
    assert "cache_control" in p["tools"][0]
    assert p["thinking"]["display"] == ("omitted" if auth == "compatible" else "updates")
    assert h["User-Agent"] == cc.CLI_USER_AGENT


@pytest.mark.asyncio
@pytest.mark.parametrize("auth", AUTH)
@pytest.mark.parametrize("kind", ["thread", "resumption", "fallback_credit_token"])
async def test_explicit_recovery_body_and_beta_reach_channel_wire(auth, kind):
    # Shapes from CC331 @340724546 and @340951000, not live issued tokens.
    values = {"thread": {"type": "continue", "previous_message_id": "msg_previous"},
              "resumption": {"type": "enabled", "token": "fake-resume-token"},
              "fallback_credit_token": "fake-credit-token"}
    betas = {"thread": cc.MESSAGE_THREADS_BETA, "resumption": cc.RESUMPTION_BETA,
             "fallback_credit_token": cc.FALLBACK_CREDIT_BETA}
    b = ingress({"model": MODEL, "max_tokens": 100, "messages": [], "stream": True, kind: values[kind]})
    p, h = await build(b, auth)
    assert kind in p, "explicit recovery field was lost during request construction"
    assert p[kind] == values[kind]
    assert p["messages"] == []
    assert "system" not in p  # thread inherits system; no fabricated billing/history.
    assert betas[kind] in h["anthropic-beta"].split(",")
    assert all(other not in p for other in values if other != kind)


def test_recovery_allowlist_for_native_and_bridge_is_bounded():
    b = {"model": MODEL, "messages": [], "thread": {"type": "create"},
         "resumption": {"type": "enabled"}, "fallback_credit_token": "fake",
         "safeguards": AUTO, "unknown_request_extension": "not allowed"}
    for bridge in (False, True):
        ch = SimpleNamespace(protocol="anthropic", type="api", cc_mimicry=True)
        out = providers.filter_request_payload(ch, b, protocol="anthropic", bridge=bridge)
        assert set(b) - {"unknown_request_extension"} <= set(out)
        assert "unknown_request_extension" not in out


@pytest.mark.asyncio
@pytest.mark.parametrize("auth", AUTH)
@pytest.mark.parametrize("model", ["claude-haiku-4-5", "claude-haiku-5-5", "claude-fable-5-2"])
@pytest.mark.parametrize("kind", ["quota", "Hi"])
async def test_real_probe_shapes_stay_minimal(auth, model, kind):
    b = {"model": model, "max_tokens": 1, "messages": [{"role": "user", "content": kind}]}
    if kind == "Hi":
        b["system"] = [{"type": "text", "text": cc.CLAUDE_CODE_IDENTITY_TEXT}]
        b["messages"][0]["content"] = [{"type": "text", "text": "Hi", "cache_control": {"type": "ephemeral"}}]
    p, h = await build(b, auth)
    assert set(p) == set(b) | {"metadata"}
    for key in b:
        assert p[key] == b[key]
    betas = h["anthropic-beta"].split(",")
    assert ("claude-code-20250219" in betas) is (model == "claude-fable-5-2")
    assert cc.THINKING_TOKEN_COUNT_BETA not in betas
    assert cc.TOOL_PROVENANCE_BETA not in betas
    assert cc.THINKING_DISPLAY_UPDATES_BETA not in betas


@pytest.mark.asyncio
@pytest.mark.parametrize("auth", AUTH)
@pytest.mark.parametrize("explicit_main", [False, True])
async def test_main_structured_haiku_does_not_become_title(auth, explicit_main):
    b = {"model": "claude-haiku-5-5", "messages": [{"role": "user", "content": "answer JSON"}],
         "output_config": {"format": {"type": "json_schema", "schema": {
             "type": "object", "properties": {"answer": {"type": "string"}}, "required": ["answer"]}}},
         "thinking": {"type": "adaptive", "display": "updates"},
         "fallbacks": "default", "safeguards": AUTO}
    if explicit_main:
        ingress(b)
        # Even the exact title schema must not override explicit main.
        b["output_config"] = copy.deepcopy(cc._SIDE_QUERY_OUTPUT_CONFIG)
        b["messages"][0]["content"] = "<session>coding conversation</session>\nWrite the title"
    p, h = await build(b, auth)
    betas = h["anthropic-beta"].split(",")
    assert h["x-claude-code-request-class"] == "main"
    assert cc.CLAUDE_CODE_SIDE_QUERY_BETA not in betas
    for beta in [cc.STRUCTURED_OUTPUTS_BETA, cc.THINKING_DISPLAY_UPDATES_BETA,
                 cc.SERVER_SIDE_FALLBACK_CATEGORY_BETA, cc.DANGEROUS_TOOL_USE_BETA, cc.AFK_MODE_BETA]:
        assert beta in betas
    assert p["output_config"] == b["output_config"]


@pytest.mark.asyncio
@pytest.mark.parametrize("auth", AUTH)
async def test_one_token_user_contract_not_mistaken_for_probe(auth):
    b = {"model": MODEL, "max_tokens": 1, "messages": [{"role": "user", "content": "Answer Y or N"}],
         "output_config": {"format": {"type": "json_schema", "schema": {"type": "string", "enum": ["Y", "N"]}}},
         "fallbacks": "default"}
    p, h = await build(b, auth)
    assert h["x-claude-code-request-class"] == "main"
    assert cc.STRUCTURED_OUTPUTS_BETA in h["anthropic-beta"]
    assert cc.SERVER_SIDE_FALLBACK_CATEGORY_BETA in h["anthropic-beta"]
    assert p["output_config"] == b["output_config"]


@pytest.mark.asyncio
@pytest.mark.parametrize("auth", AUTH)
async def test_title_base_still_links_explicit_capabilities(auth):
    b = {"model": "claude-haiku-5-5", "messages": [{"role": "user", "content": "<session>coding conversation</session>\nWrite the title"}],
         "output_config": copy.deepcopy(cc._SIDE_QUERY_OUTPUT_CONFIG),
         "thinking": {"type": "adaptive", "display": "updates"}, "fallbacks": "default", "safeguards": AUTO}
    p, h = await build(b, auth)
    assert cc._resolve_request_class(b) == "auxiliary"
    betas = h["anthropic-beta"].split(",")
    for beta in [cc.CLAUDE_CODE_SIDE_QUERY_BETA, cc.THINKING_DISPLAY_UPDATES_BETA,
                 cc.SERVER_SIDE_FALLBACK_CATEGORY_BETA, cc.DANGEROUS_TOOL_USE_BETA]:
        assert beta in betas
    assert p["thinking"] == b["thinking"]


@pytest.mark.asyncio
@pytest.mark.parametrize("auth", AUTH)
async def test_inline_tool_definition_and_per_turn_capabilities(auth):
    b = native()
    # phl @336187707: tool_addition may carry a by-value definition.
    b["messages"].append({"role": "system", "content": [{"type": "tool_addition", "tool": {
        "type": "tool_definition", "definition": {"name": "mcp__audit__lookup", "input_schema": {"type": "object"}}}}],
        "output_config": {"effort": "medium"}})
    p, h = await build(b, auth)
    assert p["messages"] == b["messages"]
    for beta in [cc.INLINE_TOOLS_BETA, cc.PER_TURN_CONTROL_BETA, cc.MID_CONVERSATION_TOOL_CHANGES_BETA]:
        assert beta in h["anthropic-beta"]
    b["messages"].pop()
    b[cc.PARROT_DOWNSTREAM_BETAS_KEY] = cc.INLINE_TOOLS_BETA
    _, h = await build(b, auth)
    assert cc.INLINE_TOOLS_BETA in h["anthropic-beta"]


@pytest.mark.asyncio
@pytest.mark.parametrize("auth", AUTH)
@pytest.mark.parametrize("auto", [False, True])
@pytest.mark.parametrize("fast", [False, True])
async def test_auto_and_fast_are_independent_on_all_transports(auth, auto, fast):
    b = {"model": MODEL, "messages": [{"role": "user", "content": "hello"}]}
    if auto:
        b["safeguards"] = AUTO
    if fast:
        b["speed"] = "fast"
    p, h = await build(b, auth)
    assert ("safeguards" in p) is auto
    assert (cc.DANGEROUS_TOOL_USE_BETA in h["anthropic-beta"]) is auto
    assert (cc.AFK_MODE_BETA in h["anthropic-beta"]) is auto
    assert (p.get("speed") == "fast") is fast
    assert (cc.FAST_MODE_BETA in h["anthropic-beta"]) is fast


@pytest.mark.asyncio
@pytest.mark.parametrize("auth", AUTH)
async def test_category_and_list_fallbacks_keep_matching_beta(auth):
    for value, beta in [("default", cc.SERVER_SIDE_FALLBACK_CATEGORY_BETA),
                        ([{"model": "claude-opus-4-8"}], cc.SERVER_SIDE_FALLBACK_BETA)]:
        b = {"model": MODEL, "messages": [{"role": "user", "content": "hello"}], "fallbacks": value}
        p, h = await build(b, auth)
        assert p["fallbacks"] == value
        betas = set(h["anthropic-beta"].split(","))
        assert betas & {cc.SERVER_SIDE_FALLBACK_BETA, cc.SERVER_SIDE_FALLBACK_CATEGORY_BETA} == {beta}


@pytest.mark.asyncio
@pytest.mark.parametrize("auth", AUTH)
@pytest.mark.parametrize("request_class", ["main", "auxiliary"])
async def test_fallback_headers_bounded_capture_and_forward(auth, request_class):
    fields = {"x-is-refusal-fallback": "1", "x-cc-fallback-latched-by": "refusal",
              "x-cc-fallback-from-model": "claude-opus-5-5", "x-cc-fallback-category": "default",
              "x-cc-fallback-trigger": "overloaded", "x-cc-original-request-id": "req_original"}
    b = ingress(native(), request_class=request_class, extra={**fields, "x-arbitrary": "must not pass"})
    _, h = await build(b, auth)
    assert 'x-cc-original-request-id' not in h  # unobserved, unlike non-ID fallback hints
    assert all(h[k] == v for k, v in fields.items() if k != 'x-cc-original-request-id')
    assert "x-arbitrary" not in h


@pytest.mark.parametrize("bad", ["bad\r\nInjected: yes", "x" * 513, "bad\x00", "é"])
def test_fallback_header_revalidates_capture_and_apply(bad):
    b = ingress(native(), extra={"x-cc-original-request-id": bad})
    assert "x-cc-original-request-id" not in b[cc.PARROT_CC_WIRE_CONTEXT_KEY].get("fallback_headers", {})
    b[cc.PARROT_CC_WIRE_CONTEXT_KEY]["fallback_headers"] = {"x-cc-original-request-id": bad, "Authorization": "secret"}
    h = {"x-claude-code-request-class": "main"}
    cc.apply_cc_wire_context(h, b, {}, official=False)
    assert "x-cc-original-request-id" not in h and "Authorization" not in h


def test_unproven_ingress_cannot_forward_fallback_headers():
    b = {cc.PARROT_CC_WIRE_CONTEXT_KEY: {"fallback_headers": {"x-cc-original-request-id": "forged"}}}
    cc.capture_cc_headers(b, {"user-agent": "other-client", "x-cc-original-request-id": "req_bad"})
    assert cc.PARROT_CC_WIRE_CONTEXT_KEY not in b


@pytest.mark.asyncio
@pytest.mark.parametrize("auth", AUTH)
@pytest.mark.parametrize("shape", ["empty", "billing_only", "partial_assistant"])
async def test_stateful_resume_inherits_omitted_system_tools_and_defaults(auth, shape):
    # CC331 _0s returns messages=[] + thread, or original messages + partial assistant.
    # Deliberately no CC headers: recovery semantics must not depend on that heuristic.
    b = {"model": MODEL, "max_tokens": 100, "messages": [], "stream": True,
         "thread": {"type": "continue", "previous_message_id": "msg_previous"},
         "resumption": {"type": "enabled", "token": "fake-token"}}
    if shape == "billing_only":
        b["system"] = native()["system"][:1]
    if shape == "partial_assistant":
        b.pop("thread")
        b["messages"] = [{"role": "assistant", "content": [{"type": "text", "text": "partial reply"}]}]
    p, h = await build(b, auth)
    assert set(p) == set(b) | {"metadata"}
    assert p["messages"] == b["messages"]
    for key in ["thinking", "context_management", "output_config", "diagnostics", "tools", "cache_control"]:
        assert key not in p
    assert ("system" in p) is ("system" in b)
    assert cc.RESUMPTION_BETA in h["anthropic-beta"]


@pytest.mark.asyncio
async def test_explicit_main_probe_shape_and_plain_title_schema_stay_main():
    for b in [ingress({"model": MODEL, "max_tokens": 1, "messages": [{"role": "user", "content": "Hi"}]}),
              {"model": "claude-haiku-5-5", "messages": [{"role": "user", "content": "Make a book title"}],
               "output_config": copy.deepcopy(cc._SIDE_QUERY_OUTPUT_CONFIG)}]:
        _, h = await build(b)
        assert h["x-claude-code-request-class"] == "main"
        assert cc.CLAUDE_CODE_SIDE_QUERY_BETA not in h["anthropic-beta"]


@pytest.mark.asyncio
@pytest.mark.parametrize("has_cch", [False, True])
async def test_native_string_system_is_resigned_without_changing_identity_or_user_text(has_cch):
    b = native(version="2.1.280", entrypoint="sdk-cli")
    billing = b["system"][0]["text"]
    if not has_cch:
        billing = billing.replace(" cch=12345;", "")
    b["system"] = billing + "\n\nKeep literal cch=abcde in user text"
    b["fallbacks"] = "default"
    ingress(b, version="2.1.280", entrypoint="sdk-cli")
    p, h = await build(b)
    assert isinstance(p["system"], str)
    assert p["system"].endswith("\n\nKeep literal cch=abcde in user text")
    signature = re.search(r"cch=([0-9a-f]{5});", p["system"])[1]
    assert signature == cc.compute_cch(p, legacy_drop_fallbacks=True)
    assert h["User-Agent"] == "claude-cli/2.1.280 (external, sdk-cli)"


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["bodies_cli/cc_body_1", "bodies_fast/cc_body_1", "bodies_fast/cc_body_3", "bodies_full/cc_body_62",
                                  "bodies_matrix/cc_body_5860", "bodies_netns/cc_body_1", "bodies_turn/cc_body_5"])
async def test_captured_audit_counterexamples_preserve_body_fields(name):
    path = CORPUS / (name + ".bin")
    if not path.is_file():
        pytest.skip("optional captured corpus not mounted")
    raw = json.loads(path.read_bytes())
    b = copy.deepcopy(raw)
    headers = {}
    for line in path.with_suffix(".headers.txt").read_text().splitlines():
        key, sep, value = line.partition(":")
        if sep:
            headers[key.lower()] = value.strip()
    cc.capture_cc_headers(b, headers)
    b[cc.PARROT_CC_SESSION_ID_KEY] = SID
    b[cc.PARROT_DOWNSTREAM_BETAS_KEY] = headers.get("anthropic-beta", "")
    auth = "oauth" if cc.OAUTH_BETA in b[cc.PARROT_DOWNSTREAM_BETAS_KEY] else "api_key"
    p, h = await build(b, auth)
    expected = copy.deepcopy(raw)
    diagnostics = expected.get('diagnostics')
    if isinstance(diagnostics, dict) and diagnostics.get('previous_message_id') is not None:
        diagnostics.pop('previous_message_id')
        if not diagnostics:
            expected.pop('diagnostics')
    assert set(p) == set(expected)
    for key in expected:
        if key == "metadata":
            continue  # upstream account/session rebinding is deliberately owned by channel.
        if key == "system":
            assert p[key][1:] == raw[key][1:]
            assert non_attribution_billing(p[key][0]['text']) == non_attribution_billing(raw[key][0]['text'])
        else:
            assert p[key] == expected[key], key
    assert h["User-Agent"] == headers["user-agent"]
