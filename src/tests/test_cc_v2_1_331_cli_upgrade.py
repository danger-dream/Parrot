"""CC v2.1.331 interactive cli mimicry upgrade and regression suite.

Verifies the v2.1.331 interactive cli specification end to end without live
network calls or real credentials:
1. CCH v2.1.282+/v2.1.331 retention of top-level `fallbacks` (including captured
   v2.1.331 SUGGESTION MODE and interactive cli corpus verification when mounted).
2. Native Claude Code downstream passthrough preservation (system[] stays intact
   with global/1h cache breakpoints, no relocation into messages[0], legacy sdk-cli
   attribution and SDK identity retained with a matching version/entrypoint UA).
3. Non-CC / OpenAI-bridge interactive cli synthesis and third-party compatible
   relay isolation.
4. OAuth `account_uuid` extraction, persistence, channel propagation, and
   `metadata.user_id` emission.
5. v2.1.331 auxiliary request classification (haiku-5-5 title side query,
   max_tokens=1 preflight probe, SUGGESTION MODE, server-side-fallback-2026-07-01,
   empty sandy-plover `[]` on official channels).
6. First-party auxiliary endpoint header alignment (`exchange_code`, `bootstrap`,
   `profile`, `usage`, `discover_claude`).
"""
from __future__ import annotations

import copy
import json
from pathlib import Path
import re
import uuid

import pytest

from src import config, oauth_manager, oauth_model_discovery as discovery
from src.channel.api_channel import ApiChannel
from src.channel.oauth_channel import OAuthChannel
from src.tests.test_cc_model_profiles import channel, decoded, fake_credentials
from src.transform import cc_mimicry as cc

CORPUS_331 = Path("/opt/src-space/rev/cc-rev/corpus/v2.1.331-full")


def _billing_text(payload: dict) -> str:
    return payload["system"][0]["text"]


def test_cch_v331_retains_top_level_fallbacks_and_matches_captured_corpus():
    # Minimal deterministic vector proving top-level `fallbacks` participates in CCH.
    base = {
        "model": "claude-opus-5-5",
        "messages": [{"role": "user", "content": [{"type": "text", "text": "hello"}]}],
        "system": [
            {"type": "text", "text": "x-anthropic-billing-header: cc_version=2.1.331.abc; cc_entrypoint=cli; cch=00000;"},
            {"type": "text", "text": cc.CLAUDE_CODE_IDENTITY_TEXT},
        ],
        "max_tokens": 128000,
        "stream": True,
    }
    with_fb = {**base, "fallbacks": "default"}
    assert cc.cch_hash_view(with_fb) != cc.cch_hash_view(base)
    assert cc.compute_cch(with_fb) != cc.compute_cch(base)
    signed = json.loads(cc.sign_body(with_fb))
    cch = re.search(r"cch=([0-9a-f]{5});", _billing_text(signed)).group(1)
    assert cch == cc.compute_cch(signed)

    # When the local v2.1.331 captured corpus is mounted, verify every signed body
    # across interactive cli, multi-turn (incl. SUGGESTION with fallbacks="default"),
    # OAuth interactive, fast mode, and MCP deferred sessions.
    if CORPUS_331.is_dir():
        verified = 0
        verified_fallbacks = 0
        for subdir in ("bodies_turn", "bodies_oai", "bodies_fast", "bodies_mcp", "bodies_fable2"):
            d = CORPUS_331 / subdir
            if not d.is_dir():
                continue
            for path in sorted(d.glob("*.bin")):
                body = json.loads(path.read_bytes())
                billing = cc._generated_billing_block(body)
                if billing is None:
                    continue
                match = re.search(r"cch=([0-9a-f]{5});", billing["text"])
                if not match:
                    continue
                assert cc.compute_cch(body) == match.group(1), f"{subdir}/{path.name}"
                verified += 1
                if "fallbacks" in body:
                    verified_fallbacks += 1
        assert verified >= 10
        assert verified_fallbacks >= 1


@pytest.mark.asyncio
async def test_native_cc_cli_passthrough_preserves_system_and_global_1h_cache(monkeypatch):
    pid = str(uuid.uuid4())
    sid = str(uuid.uuid4())
    billing = (
        f"x-anthropic-billing-header: cc_version=2.1.331.f22; cc_entrypoint=cli; "
        f"cch=a923e; cc_prompt_id={pid}; cc_turn_origin=human; cc_prompt_index=1; cc_turn_index=1;"
    )
    body = {
        "model": "claude-opus-5-5",
        "system": [
            {"type": "text", "text": billing},
            {"type": "text", "text": cc.CLAUDE_CODE_IDENTITY_TEXT},
            {"type": "text", "text": "Agent core prompt", "cache_control": {"type": "ephemeral", "ttl": "1h", "scope": "global"}},
            {"type": "text", "text": "Project instructions", "cache_control": {"type": "ephemeral", "ttl": "1h"}},
        ],
        "messages": [{"role": "user", "content": [{"type": "text", "text": "inspect repo"}]}],
        "stream": True,
    }
    cc.capture_cc_headers(body, {
        "user-agent": "claude-cli/2.1.331 (external, cli)",
        "x-claude-code-session-id": sid,
        "x-claude-code-prompt-id": pid,
        "x-claude-code-request-class": "main",
    })
    body[cc.PARROT_CC_SESSION_ID_KEY] = sid
    ch = OAuthChannel({
        "email": "max@example.test",
        "models": ["claude-opus-5-5"],
        "claude_account_uuid": "acct-uuid-1234",
    })
    # UUID belongs to the live token record, not a stale Channel snapshot.
    monkeypatch.setattr(oauth_manager, "get_account", lambda _key: {"claude_account_uuid": "acct-uuid-1234"})
    req = await ch.build_upstream_request(body, "claude-opus-5-5")
    wire = decoded(req)

    # Native system blocks stay in system[]; no fake "Understood." turn injected.
    assert len(wire["system"]) == 4
    assert wire["system"][1]["text"] == cc.CLAUDE_CODE_IDENTITY_TEXT
    assert wire["system"][2]["cache_control"] == {"type": "ephemeral", "ttl": "1h", "scope": "global"}
    assert wire["system"][3]["cache_control"] == {"type": "ephemeral", "ttl": "1h"}
    assert len(wire["messages"]) == 1
    assert wire["messages"][0]["role"] == "user"
    assert "Understood." not in json.dumps(wire["messages"])

    # Billing keeps cli attribution and valid CCH; headers match interactive OAuth Max profile.
    wire_billing = _billing_text(wire)
    assert f"cc_entrypoint=cli;" in wire_billing
    wire_prompt = req.headers['x-claude-code-prompt-id']
    assert wire_prompt != pid
    assert f"cc_prompt_id={wire_prompt}; cc_turn_origin=human; cc_prompt_index=1; cc_turn_index=1;" in wire_billing
    assert req.headers["User-Agent"] == "claude-cli/2.1.331 (external, cli)"
    assert req.headers["x-claude-code-request-class"] == "main"
    assert req.headers["x-claude-code-sandy-plover"] == "[]"
    betas = req.headers["anthropic-beta"].split(",")
    assert cc.OAUTH_BETA in betas
    assert cc.TOOL_PROVENANCE_BETA in betas
    # Native omission is intentional; do not synthesize a new thinking mode.
    assert "thinking" not in wire
    assert cc.THINKING_DISPLAY_UPDATES_BETA not in betas
    assert cc.EXTENDED_CACHE_TTL_BETA in betas
    assert json.loads(wire["metadata"]["user_id"])["account_uuid"] == "acct-uuid-1234"


@pytest.mark.asyncio
async def test_legacy_sdk_cli_downstream_keeps_identity_with_matching_header():
    pid = str(uuid.uuid4())
    legacy_billing = (
        f"x-anthropic-billing-header: cc_version=2.1.321.1ed; cc_entrypoint=sdk-cli; "
        f"cch=62f03; cc_prompt_id={pid}; cc_turn_origin=sdk; cc_prompt_index=0; cc_turn_index=2;"
    )
    body = {
        "model": "claude-fable-5-2",
        "system": [
            {"type": "text", "text": legacy_billing},
            {"type": "text", "text": cc.CLAUDE_SDK_IDENTITY_TEXT},
            {"type": "text", "text": "Harness rules", "cache_control": {"type": "ephemeral", "scope": "global"}},
        ],
        "messages": [{"role": "user", "content": "fix bug"}],
        "stream": True,
    }
    req = await channel("oauth", "claude-fable-5-2").build_upstream_request(body, "claude-fable-5-2")
    wire = decoded(req)

    wire_billing = _billing_text(wire)
    # The former partial sdk->cli rewrite mixed old attribution with a new UA.
    assert "cc_version=2.1.321.1ed;" in wire_billing
    assert "cc_entrypoint=sdk-cli;" in wire_billing
    assert "cc_turn_origin=sdk;" in wire_billing
    # The first local SDK-origin input counts as a turn, not a human prompt.
    assert "cc_prompt_index=0; cc_turn_index=1;" in wire_billing
    assert cc._billing_prompt_id(wire) == req.headers['x-claude-code-prompt-id'] != pid
    assert wire["system"][1]["text"] == cc.CLAUDE_SDK_IDENTITY_TEXT
    assert wire["system"][2]["cache_control"] == {"type": "ephemeral", "scope": "global"}
    assert len(wire["messages"]) == 1
    assert req.headers["User-Agent"] == "claude-cli/2.1.321 (external, sdk-cli)"


@pytest.mark.asyncio
async def test_oauth_account_uuid_extraction_persistence_and_fallback(monkeypatch):
    profile = {
        "account": {"uuid": "acc-live-9999", "email": "u@example.test"},
        "organization": {
            "uuid": "org-live-8888",
            "organization_type": "claude_max",
            "rate_limit_tier": "default_claude_max_20x",
            "billing_type": "stripe_subscription",
            "subscription_status": "active",
            "has_extra_usage_enabled": True,
            "seat_tier": "max_20x",
        },
    }
    plan = oauth_manager.extract_claude_plan_info(profile)
    assert plan["claude_account_uuid"] == "acc-live-9999"
    assert plan["claude_organization_uuid"] == "org-live-8888"

    # Dynamic fallback when OAuthChannel was constructed before refresh populated account_uuid.
    ch = OAuthChannel({"email": "u@example.test", "models": ["claude-opus-5-5"]})
    monkeypatch.setattr(
        oauth_manager,
        "get_account",
        lambda key: {"email": "u@example.test", "claude_account_uuid": "acc-refreshed-7777"},
    )
    req = await ch.build_upstream_request(
        {"model": "claude-opus-5-5", "messages": [{"role": "user", "content": "hi"}]},
        "claude-opus-5-5",
    )
    wire = decoded(req)
    assert json.loads(wire["metadata"]["user_id"])["account_uuid"] == "acc-refreshed-7777"

    # Official API key channel always keeps account_uuid empty.
    api_req = await channel("api_key", "claude-opus-5-5").build_upstream_request(
        {"model": "claude-opus-5-5", "messages": [{"role": "user", "content": "hi"}]},
        "claude-opus-5-5",
    )
    api_wire = decoded(api_req)
    assert json.loads(api_wire["metadata"]["user_id"])["account_uuid"] == ""


@pytest.mark.asyncio
async def test_v331_auxiliary_requests_haiku55_preflight_and_suggestion():
    # 1. Haiku 5.5 title side query
    title_body = {
        "model": "claude-haiku-5-5",
        "messages": [{"role": "user", "content": "<session>coding conversation</session>\n\nWrite the title"}],
        "output_config": {
            "effort": "medium",
            "format": {
                "type": "json_schema",
                "schema": {"type": "object", "properties": {"title": {"type": "string"}}, "required": ["title"]},
            },
        },
        "stream": True,
    }
    req_title = await channel("oauth", "claude-haiku-5-5").build_upstream_request(title_body, "claude-haiku-5-5")
    wire_title = decoded(req_title)
    assert req_title.headers["x-claude-code-request-class"] == "auxiliary"
    assert "x-claude-code-prompt-id" not in req_title.headers
    assert req_title.headers["x-claude-code-sandy-plover"] == "[]"
    assert "cc_prompt_id" not in _billing_text(wire_title)
    assert "cc_turn_origin" not in _billing_text(wire_title)
    assert "thinking" not in wire_title
    betas_title = req_title.headers["anthropic-beta"].split(",")
    assert betas_title[0] == cc.OAUTH_BETA
    assert cc.CLAUDE_CODE_SIDE_QUERY_BETA in betas_title
    assert cc.REDACT_THINKING_BETA in betas_title
    assert cc.TOOL_PROVENANCE_BETA in betas_title

    # 2. Non-streaming max_tokens=1 model-switch preflight probe
    probe_body = {
        "model": "claude-fable-5-2",
        "max_tokens": 1,
        "messages": [{"role": "user", "content": "Hi"}],
    }
    req_probe = await channel("oauth", "claude-fable-5-2").build_upstream_request(probe_body, "claude-fable-5-2")
    # A quota/probe without system must remain a minimal Messages request.
    wire_probe = json.loads(req_probe.body)
    assert "system" not in wire_probe
    assert req_probe.headers["x-claude-code-request-class"] == "auxiliary"
    assert "x-claude-code-prompt-id" not in req_probe.headers
    assert req_probe.headers["x-claude-code-sandy-plover"] == "[]"
    assert wire_probe["max_tokens"] == 1
    assert "thinking" not in wire_probe
    assert "output_config" not in wire_probe
    assert "context_management" not in wire_probe
    assert "diagnostics" not in wire_probe
    assert req_probe.headers["anthropic-beta"].split(",") == [
        "claude-code-20250219",
        cc.OAUTH_BETA,
        cc.INTERLEAVED_THINKING_BETA,
        cc.REDACT_THINKING_BETA,
        cc.CONTEXT_MANAGEMENT_BETA,
        cc.PROMPT_CACHING_SCOPE_BETA,
    ]

    # 3. SUGGESTION MODE request with fallbacks="default"
    suggestion_body = {
        "model": "claude-opus-5-5",
        "messages": [
            {"role": "user", "content": "first question"},
            {"role": "assistant", "content": "first answer"},
            {"role": "user", "content": "SUGGESTION MODE: Suggest what the user might naturally type next."},
        ],
        "fallbacks": "default",
        "stream": True,
    }
    req_sug = await channel("oauth", "claude-opus-5-5").build_upstream_request(suggestion_body, "claude-opus-5-5")
    wire_sug = decoded(req_sug)
    assert req_sug.headers["x-claude-code-request-class"] == "auxiliary"
    assert "x-claude-code-prompt-id" not in req_sug.headers
    assert "cc_prompt_id" not in _billing_text(wire_sug)
    assert wire_sug["fallbacks"] == "default"
    betas_sug = req_sug.headers["anthropic-beta"].split(",")
    assert cc.SERVER_SIDE_FALLBACK_CATEGORY_BETA in betas_sug
    assert cc.SERVER_SIDE_FALLBACK_BETA not in betas_sug
    assert cc.FALLBACK_CREDIT_BETA in betas_sug


@pytest.mark.asyncio
async def test_auto_mode_safeguards_and_betas_follow_explicit_request_on_all_channels():
    safeguards = [{
        "type": "dangerous_tool_use",
        "classifier_context": {"v": 1, "permission_mode": "auto", "platform": "linux"},
    }]
    base = {
        "model": "claude-opus-5-5",
        "messages": [{"role": "user", "content": "check file"}],
        "safeguards": safeguards,
        "stream": True,
    }

    # 1. Official OAuth + Auto Mode (Fast OFF): passes safeguards + dangerous-tool-use + afk-mode, NO fast-mode
    req_off = await channel("oauth", "claude-opus-5-5").build_upstream_request(copy.deepcopy(base), "claude-opus-5-5")
    wire_off = decoded(req_off)
    betas_off = req_off.headers["anthropic-beta"].split(",")
    assert wire_off["safeguards"] == safeguards
    assert "speed" not in wire_off
    assert cc.DANGEROUS_TOOL_USE_BETA in betas_off
    assert cc.AFK_MODE_BETA in betas_off
    assert cc.FAST_MODE_BETA not in betas_off
    assert betas_off.index(cc.DANGEROUS_TOOL_USE_BETA) < betas_off.index(cc.THINKING_BINDING_CONTROLS_BETA)
    assert betas_off.index(cc.THINKING_DISPLAY_UPDATES_BETA) < betas_off.index(cc.AFK_MODE_BETA) < betas_off.index(cc.CACHE_DIAGNOSIS_BETA)

    # 2. Official OAuth + Auto Mode + Fast ON: adds ONLY fast-mode-2026-02-01 + speed="fast"
    fast_body = {**copy.deepcopy(base), "speed": "fast", cc.PARROT_WANTS_FAST_MODE_KEY: True}
    req_on = await channel("oauth", "claude-opus-5-5").build_upstream_request(fast_body, "claude-opus-5-5")
    wire_on = decoded(req_on)
    betas_on = req_on.headers["anthropic-beta"].split(",")
    assert wire_on["safeguards"] == safeguards
    assert wire_on["speed"] == "fast"
    assert list(wire_on).index("output_config") < list(wire_on).index("speed") < list(wire_on).index("diagnostics")
    assert set(betas_on) - set(betas_off) == {cc.FAST_MODE_BETA}
    assert betas_on.index(cc.THINKING_DISPLAY_UPDATES_BETA) < betas_on.index(cc.FAST_MODE_BETA) < betas_on.index(cc.AFK_MODE_BETA)

    # 3. Official OAuth + Fast ON WITHOUT Auto Mode: fast-mode ONLY, never synthesizes dangerous-tool-use/afk-mode
    fast_no_auto = {
        "model": "claude-opus-5-5",
        "messages": [{"role": "user", "content": "fast only"}],
        "speed": "fast",
        cc.PARROT_WANTS_FAST_MODE_KEY: True,
        "stream": True,
    }
    req_fast_only = await channel("oauth", "claude-opus-5-5").build_upstream_request(fast_no_auto, "claude-opus-5-5")
    wire_fast_only = decoded(req_fast_only)
    betas_fast_only = req_fast_only.headers["anthropic-beta"].split(",")
    assert "safeguards" not in wire_fast_only
    assert cc.FAST_MODE_BETA in betas_fast_only
    assert cc.DANGEROUS_TOOL_USE_BETA not in betas_fast_only
    assert cc.AFK_MODE_BETA not in betas_fast_only

    # 4. Compatible is a transport, not permission to erase an explicit capability.
    req_compat = await channel("compatible", "claude-opus-5-5").build_upstream_request(copy.deepcopy(base), "claude-opus-5-5")
    wire_compat = decoded(req_compat)
    betas_compat = req_compat.headers["anthropic-beta"].split(",")
    assert wire_compat["safeguards"] == safeguards
    assert cc.DANGEROUS_TOOL_USE_BETA in betas_compat
    assert cc.AFK_MODE_BETA in betas_compat


@pytest.mark.asyncio
async def test_native_cc_client_preserves_verbatim_tool_names_while_non_cc_keeps_aliases():
    pid = str(uuid.uuid4())
    sid = str(uuid.uuid4())
    billing = (
        f"x-anthropic-billing-header: cc_version=2.1.331.676; cc_entrypoint=cli; "
        f"cch=1f202; cc_prompt_id={pid}; cc_turn_origin=human; cc_prompt_index=1; cc_turn_index=1;"
    )
    cc_tools = [
        {"name": "Bash", "description": "run bash", "input_schema": {"type": "object"}},
        {"name": "Read", "description": "read file", "input_schema": {"type": "object"}},
        {"name": "mcp__github__search", "description": "mcp tool", "input_schema": {"type": "object"}},
    ]
    native_body = {
        "model": "claude-opus-5-5",
        "system": [
            {"type": "text", "text": billing},
            {"type": "text", "text": cc.CLAUDE_CODE_SDK_IDENTITY_TEXT},
            {"type": "text", "text": "Harness rules", "cache_control": {"type": "ephemeral", "scope": "global"}},
        ],
        "tools": cc_tools,
        "messages": [
            {"role": "user", "content": "run check"},
            {"role": "system", "content": [{"type": "text", "text": "# Environment", "cache_control": {"type": "ephemeral"}}], "output_config": {"effort": "medium"}},
            {"role": "assistant", "content": [{"type": "tool_use", "id": "u1", "name": "Bash", "input": {"cmd": "ls"}}]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "u1", "content": "ok"}]},
        ],
        "stream": True,
    }
    cc.capture_cc_headers(native_body, {
        "user-agent": "claude-cli/2.1.331 (external, cli)",
        "x-claude-code-session-id": sid,
        "x-claude-code-prompt-id": pid,
        "x-claude-code-sandy-plover": '[{"name":"Bash"},{"name":"mcp__github__search","mcp":true}]',
        "x-claude-code-prev-tool-durations": "Bash=42",
    })
    native_body[cc.PARROT_CC_SESSION_ID_KEY] = sid
    req_native = await channel("oauth", "claude-opus-5-5").build_upstream_request(native_body, "claude-opus-5-5")
    wire_native = decoded(req_native)
    assert [t["name"] for t in wire_native["tools"]] == ["Bash", "Read", "mcp__github__search"]
    assert wire_native["messages"][1]["output_config"] == {"effort": "medium"}
    assert wire_native["messages"][2]["content"][0]["name"] == "Bash"
    assert wire_native["system"][1]["text"] == cc.CLAUDE_CODE_SDK_IDENTITY_TEXT
    assert json.loads(req_native.headers["x-claude-code-sandy-plover"]) == [
        {"name": "Bash"},
        {"name": "mcp__github__search", "mcp": True},
    ]
    assert req_native.headers["x-claude-code-prev-tool-durations"] == "Bash=42"

    # Non-CC client (no native CC system / billing) still gets Tool_<sha256> aliasing.
    non_cc_body = {
        "model": "claude-opus-5-5",
        "system": "You are a custom assistant.",
        "tools": [{"name": "Bash", "input_schema": {"type": "object"}}, {"name": "sessions_list", "input_schema": {"type": "object"}}],
        "messages": [{"role": "user", "content": "hi"}],
        "stream": True,
    }
    req_non_cc = await channel("oauth", "claude-opus-5-5").build_upstream_request(non_cc_body, "claude-opus-5-5")
    wire_non_cc = decoded(req_non_cc)
    assert all(t["name"].startswith("Tool_") for t in wire_non_cc["tools"])


@pytest.mark.asyncio
async def test_third_party_compatible_channel_stays_conservatively_isolated():
    ch = channel("compatible", "claude-opus-5-5")
    body = {
        "model": "claude-opus-5-5",
        "messages": [{"role": "user", "content": "hello"}],
        "fallbacks": "default",
    }
    req = await ch.build_upstream_request(body, "claude-opus-5-5")
    wire = decoded(req)
    betas = req.headers["anthropic-beta"].split(",")

    assert wire["thinking"] == {"type": "adaptive", "display": "omitted"}
    assert cc.THINKING_DISPLAY_UPDATES_BETA not in betas
    assert cc.TOOL_PROVENANCE_BETA not in betas
    # Explicit category syntax requires its category beta, regardless of transport.
    assert cc.SERVER_SIDE_FALLBACK_BETA not in betas
    assert cc.SERVER_SIDE_FALLBACK_CATEGORY_BETA in betas
    assert "x-claude-code-sandy-plover" not in req.headers


def test_auxiliary_endpoints_three_tier_ua_alignment(monkeypatch):
    post_calls = []
    get_calls = []

    class Resp:
        def raise_for_status(self): pass
        def json(self): return {"data": [{"id": "claude-opus-5-5"}], "has_more": False, "access_token": "at"}

    monkeypatch.setattr(oauth_manager, "mock_mode_enabled", lambda: False)
    monkeypatch.setattr(oauth_manager.network, "post_sync", lambda url, **kw: (post_calls.append((url, kw)), Resp())[1])
    monkeypatch.setattr(oauth_manager.network, "get_sync", lambda url, **kw: (get_calls.append((url, kw)), Resp())[1])
    monkeypatch.setattr(discovery.network, "get_sync", lambda url, **kw: (get_calls.append((url, kw)), Resp())[1])

    # Tier 3: bare axios UA for authorization_code exchange
    oauth_manager.exchange_code("code-1", "verifier-1", "state-1")
    assert post_calls[0][0] == oauth_manager.OAUTH_TOKEN_URL
    assert post_calls[0][1]["headers"] == {
        "Accept": cc.FIRST_PARTY_ACCEPT,
        "Content-Type": "application/json",
        "User-Agent": cc.AXIOS_USER_AGENT,
        "Accept-Encoding": cc.FIRST_PARTY_ACCEPT_ENCODING,
    }

    # Tier 2: claude-code/2.1.331 for profile, bootstrap (with params), and /v1/models
    oauth_manager._profile_sync("tok")
    oauth_manager._bootstrap_sync("tok", model="claude-fable-5-2")
    discovery.discover_claude({"access_token": "tok"})

    assert get_calls[0][1]["headers"]["User-Agent"] == "claude-code/2.1.331"
    assert "anthropic-beta" not in get_calls[0][1]["headers"]
    assert get_calls[0][1]["headers"]["Cache-Control"] == "no-cache"

    assert get_calls[1][1]["headers"]["User-Agent"] == "claude-code/2.1.331"
    assert get_calls[1][1]["headers"]["anthropic-beta"] == cc.OAUTH_BETA
    assert get_calls[1][1]["params"] == {"entrypoint": "cli", "model": "claude-fable-5-2"}

    assert get_calls[2][1]["headers"]["user-agent"] == "claude-code/2.1.331"
    assert get_calls[2][1]["headers"]["anthropic-beta"] == cc.OAUTH_BETA
