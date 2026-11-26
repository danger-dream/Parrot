"""Provider adapter base classes.

Provider adapters isolate upstream/provider quirks from protocol codecs.  Phase 5
starts with response restoration because that ordering is already critical in
Parrot: provider restore must happen before protocol parsing and response
translation.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional, Protocol

from .capabilities import (
    ANTHROPIC_OAUTH_CAPABILITIES,
    ANTHROPIC_STANDARD_CAPABILITIES,
    ANTIGRAVITY_OAUTH_CAPABILITIES,
    CC_MIMICRY_CAPABILITIES,
    CURSOR_OAUTH_CAPABILITIES,
    GEMINI_API_CAPABILITIES,
    OPENAI_API_CAPABILITIES,
    OPENAI_CODEX_CAPABILITIES,
    XAI_OAUTH_CAPABILITIES,
    WORKBUDDY_OAUTH_CAPABILITIES,
    QODER_OAUTH_CAPABILITIES,
    ZHIPU_OAUTH_CAPABILITIES,
    ProviderCapabilities,
)
from . import antigravity_codec, gemini_codec


class RestorableChannel(Protocol):
    async def restore_response(self, chunk: bytes, dynamic_map: Optional[dict] = None) -> bytes: ...


@dataclass(frozen=True)
class ProviderAttemptContext:
    channel: RestorableChannel
    dynamic_map: Optional[dict] = None
    translator_ctx: Optional[dict] = None


class ProviderAdapter:
    name = "provider-base"
    capabilities = ProviderCapabilities(
        adapter_name=name,
        family="unknown",
        protocols=frozenset(),
        transports=frozenset(),
    )

    def filter_request_payload(self, payload: dict, *, protocol: str, bridge: bool = False) -> dict:
        """Apply this provider's target payload allowlist for a protocol.

        Absence of an allowlist means the adapter does not own that payload
        shape; callers receive a shallow copy instead of a validator error.
        """
        if not isinstance(payload, dict):
            return {}
        if self.name != "workbuddy-oauth":
            from .workbuddy_replay import strip_foreign
            payload = strip_foreign(payload, protocol)
        if protocol == "openai-responses":
            from ..openai.anthropic_reasoning_replay import without_native_items
            payload = without_native_items(payload)
        allow = self.capabilities.request_allowlist(protocol, bridge=bridge)
        if allow is None:
            return dict(payload)
        return {k: v for k, v in payload.items() if k in allow}

    async def restore_response_bytes(self, chunk: bytes, ctx: ProviderAttemptContext) -> bytes:
        """Restore upstream response bytes before protocol decoding.

        The default implementation delegates to the existing Channel method so
        Phase 5 is behaviour-preserving.  Dynamic maps stay per-attempt via the
        context and never move back onto channel instances.
        """
        return await ctx.channel.restore_response(chunk, dynamic_map=ctx.dynamic_map)

    async def finish_response_bytes(self, ctx: ProviderAttemptContext) -> bytes:
        """Flush provider-owned buffering at HTTP EOF; unchanged providers no-op."""
        return b""


class AnthropicStandardAdapter(ProviderAdapter):
    name = "anthropic-standard"
    capabilities = ANTHROPIC_STANDARD_CAPABILITIES


class CcMimicryAdapter(ProviderAdapter):
    name = "cc-mimicry"
    capabilities = CC_MIMICRY_CAPABILITIES


class AnthropicOAuthAdapter(ProviderAdapter):
    name = "anthropic-oauth"
    capabilities = ANTHROPIC_OAUTH_CAPABILITIES


class OpenAIApiAdapter(ProviderAdapter):
    name = "openai-api"
    capabilities = OPENAI_API_CAPABILITIES

    async def finish_response_bytes(self, ctx: ProviderAttemptContext) -> bytes:
        if ctx is not None and ctx.dynamic_map:
            from .. import search_tool_wire
            return search_tool_wire.flush_bytes(ctx.dynamic_map)
        return b""


class CursorOAuthAdapter(ProviderAdapter):
    name = "cursor-oauth"
    capabilities = CURSOR_OAUTH_CAPABILITIES


class ZhipuOAuthAdapter(ProviderAdapter):
    name = "zhipu-oauth"
    capabilities = ZHIPU_OAUTH_CAPABILITIES

    async def restore_response_bytes(self, chunk: bytes, ctx: ProviderAttemptContext) -> bytes:
        decoder = (ctx.translator_ctx or {}).get("zhipu_stream")
        return decoder.feed(chunk) if decoder is not None else chunk


class WorkBuddyOAuthAdapter(ProviderAdapter):
    name = "workbuddy-oauth"
    capabilities = WORKBUDDY_OAUTH_CAPABILITIES

    async def restore_response_bytes(self, chunk: bytes, ctx: ProviderAttemptContext) -> bytes:
        converter = (ctx.translator_ctx or {}).get("workbuddy_stream")
        if converter is None:
            raise ValueError("WorkBuddy response requires its per-attempt stream decoder")
        return converter.feed(chunk)

    async def finish_response_bytes(self, ctx: ProviderAttemptContext) -> bytes:
        converter = (ctx.translator_ctx or {}).get("workbuddy_stream")
        return converter.finish() if converter is not None else b""


class QoderOAuthAdapter(ProviderAdapter):
    name = "qoder-oauth"
    capabilities = QODER_OAUTH_CAPABILITIES

    async def restore_response_bytes(self, chunk: bytes, ctx: ProviderAttemptContext) -> bytes:
        converter = (ctx.translator_ctx or {}).get("qoder_stream")
        if converter is None:
            raise ValueError("Qoder response requires its per-attempt stream decoder")
        return converter.feed(chunk)

    async def finish_response_bytes(self, ctx: ProviderAttemptContext) -> bytes:
        converter = (ctx.translator_ctx or {}).get("qoder_stream")
        return converter.finish() if converter is not None else b""


class OpenAICodexAdapter(ProviderAdapter):
    name = "openai-codex"
    capabilities = OPENAI_CODEX_CAPABILITIES


class XAIOAuthAdapter(ProviderAdapter):
    name = "xai-oauth"
    capabilities = XAI_OAUTH_CAPABILITIES


class AntigravityOAuthAdapter(ProviderAdapter):
    name = "antigravity-oauth"
    capabilities = ANTIGRAVITY_OAUTH_CAPABILITIES

    async def restore_response_bytes(self, chunk: bytes, ctx: ProviderAttemptContext) -> bytes:
        translator_ctx = ctx.translator_ctx if ctx is not None else None
        converter = None
        if isinstance(translator_ctx, dict):
            converter = translator_ctx.get("antigravity_stream")
        return antigravity_codec.restore_antigravity_bytes(chunk, converter=converter)

    async def finish_response_bytes(self, ctx: ProviderAttemptContext) -> bytes:
        converter = (ctx.translator_ctx or {}).get("antigravity_stream")
        if converter is None or converter.closed:
            return b""
        return antigravity_codec.restore_antigravity_bytes(b"", converter=converter, flush=True)


class GeminiApiAdapter(ProviderAdapter):
    name = "gemini-api"
    capabilities = GEMINI_API_CAPABILITIES

    async def restore_response_bytes(self, chunk: bytes, ctx: ProviderAttemptContext) -> bytes:
        translator_ctx = ctx.translator_ctx if ctx is not None else None
        converter = None
        if isinstance(translator_ctx, dict):
            converter = translator_ctx.get("gemini_stream")
        return gemini_codec.restore_gemini_bytes(chunk, converter=converter)

    async def finish_response_bytes(self, ctx: ProviderAttemptContext) -> bytes:
        converter = (ctx.translator_ctx or {}).get("gemini_stream")
        if converter is None or converter.closed:
            return b""
        return gemini_codec.restore_gemini_bytes(b"", converter=converter, flush=True)
