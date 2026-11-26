"""Provider adapter selection.

Selection is intentionally lightweight and mirrors today's Channel classes:
- Anthropic API with cc_mimicry=false → standard
- Anthropic API with cc_mimicry=true  → CC mimicry
- Anthropic OAuth                      → Anthropic OAuth
- OpenAI API channels                  → OpenAI API
- OpenAI OAuth/Codex channels          → OpenAI Codex
- xAI OAuth/Grok channels              → xAI OAuth
- Cursor OAuth/AgentService channels    → Cursor OAuth
- Antigravity OAuth channels           → Antigravity OAuth
"""

from __future__ import annotations

from typing import Optional

from .base import (
    AnthropicOAuthAdapter,
    AnthropicStandardAdapter,
    AntigravityOAuthAdapter,
    CcMimicryAdapter,
    CursorOAuthAdapter,
    GeminiApiAdapter,
    OpenAIApiAdapter,
    OpenAICodexAdapter,
    XAIOAuthAdapter,
    WorkBuddyOAuthAdapter,
    QoderOAuthAdapter,
    ZhipuOAuthAdapter,
    ProviderAdapter,
    ProviderAttemptContext,
)

_ANTHROPIC_STANDARD = AnthropicStandardAdapter()
_CC_MIMICRY = CcMimicryAdapter()
_ANTHROPIC_OAUTH = AnthropicOAuthAdapter()
_OPENAI_API = OpenAIApiAdapter()
_CURSOR_OAUTH = CursorOAuthAdapter()
_OPENAI_CODEX = OpenAICodexAdapter()
_XAI_OAUTH = XAIOAuthAdapter()
_ANTIGRAVITY_OAUTH = AntigravityOAuthAdapter()
_GEMINI_API = GeminiApiAdapter()
_WORKBUDDY_OAUTH = WorkBuddyOAuthAdapter()
_QODER_OAUTH = QoderOAuthAdapter()
_ZHIPU_OAUTH = ZhipuOAuthAdapter()


def adapter_for_channel(channel) -> ProviderAdapter:
    protocol = getattr(channel, "protocol", "anthropic")
    ch_type = getattr(channel, "type", "api")

    if protocol == "gemini":
        return _GEMINI_API

    if protocol.startswith("openai-"):
        if ch_type == "oauth":
            provider = getattr(channel, "provider", "")
            if provider == "xai":
                return _XAI_OAUTH
            if provider == "cursor":
                return _CURSOR_OAUTH
            if provider == "antigravity":
                return _ANTIGRAVITY_OAUTH
            if provider == "workbuddy":
                return _WORKBUDDY_OAUTH
            if provider == "qoder":
                return _QODER_OAUTH
            return _OPENAI_CODEX
        return _OPENAI_API

    if ch_type == "oauth":
        if getattr(channel, "provider", "") == "zhipu":
            return _ZHIPU_OAUTH
        return _ANTHROPIC_OAUTH

    if bool(getattr(channel, "cc_mimicry", False)):
        return _CC_MIMICRY

    return _ANTHROPIC_STANDARD


def capabilities_for_channel(channel):
    return adapter_for_channel(channel).capabilities


def filter_request_payload(channel, payload: dict, *, protocol: str, bridge: bool = False) -> dict:
    from ..search_native_tools import adapt_payload
    return adapter_for_channel(channel).filter_request_payload(
        adapt_payload(channel, payload),
        protocol=protocol,
        bridge=bridge,
    )


async def restore_response_bytes(
    channel,
    chunk: bytes,
    *,
    dynamic_map: Optional[dict] = None,
    translator_ctx: Optional[dict] = None,
) -> bytes:
    ctx = ProviderAttemptContext(
        channel=channel,
        dynamic_map=dynamic_map,
        translator_ctx=translator_ctx,
    )
    return await adapter_for_channel(channel).restore_response_bytes(chunk, ctx)


async def finish_response_bytes(
    channel,
    *,
    dynamic_map: Optional[dict] = None,
    translator_ctx: Optional[dict] = None,
) -> bytes:
    """Return the provider's final restored bytes before protocol EOF handling."""
    ctx = ProviderAttemptContext(
        channel=channel, dynamic_map=dynamic_map, translator_ctx=translator_ctx,
    )
    return await adapter_for_channel(channel).finish_response_bytes(ctx)
