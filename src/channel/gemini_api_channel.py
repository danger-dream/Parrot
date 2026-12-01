"""Gemini Native (generateContent / streamGenerateContent) API 渠道。

将下游的 Anthropic Messages / OpenAI Chat / OpenAI Responses 统一转换为
内部 Responses 形态，再通过共享 ``gemini_codec`` 编码为裸 Gemini generateContent
请求体发出；上游返回的 Gemini JSON/SSE 由 ``GeminiApiAdapter`` 还原为标准
Responses 字节流后交还给 Parrot 协议运行时。
"""

from __future__ import annotations

import threading
from typing import Optional
from urllib.parse import urlencode, urlsplit, urlunsplit

from .. import json_bytes
from ..antigravity.opaque_replay import ReplayScope
from ..openai.transform import anthropic_to_responses, chat_to_responses, guard, responses_to_chat
from ..providers import gemini_codec, remote_image, registry as provider_registry
from .base import Channel, ChannelDisplay, UpstreamRequest, build_dispatch_metadata
from .compatibility import normalize_mode, normalize_models
from .oauth_helpers import request_api_key_name as _request_api_key_name
from .url_utils import resolve_gemini_upstream_url


_UA = "parrot/gemini-adapter"
_AUTH_MODES_NON_OFFICIAL: tuple[str, ...] = ("x-goog-api-key", "bearer", "query")
_AUTH_MODES_OFFICIAL: tuple[str, ...] = ("x-goog-api-key",)

_auth_lock = threading.Lock()
_preferred_auth_mode: dict[tuple[str, str], str] = {}


def is_official_google_gemini_url(base_url: str) -> bool:
    host = (urlsplit(base_url or "").hostname or "").strip().lower()
    return host == "generativelanguage.googleapis.com" or host.endswith(".googleapis.com")


def clear_auth_mode_cache() -> None:
    """Clear remembered per-channel auth mode (mainly for tests)."""
    with _auth_lock:
        _preferred_auth_mode.clear()


def _append_query_key(url: str, api_key: str) -> str:
    parts = urlsplit(url)
    extra = urlencode({"key": api_key})
    query = f"{parts.query}&{extra}" if parts.query else extra
    return urlunsplit(parts._replace(query=query))


class GeminiApiChannel(Channel):
    """API Key 鉴权的 Gemini Native generateContent 渠道。"""

    type = "api"
    cc_mimicry = False
    protocol = "gemini"

    def __init__(self, entry: dict):
        self.name = entry["name"]
        self.key = f"api:{self.name}"
        self.display_name = self.name
        self.base_url = (entry.get("baseUrl") or "").rstrip("/")
        self.api_path = entry.get("apiPath") or None
        self.api_key = entry.get("apiKey", "")
        self.provider_id = entry.get("providerId") or None
        self.provider_preset_id = entry.get("providerPresetId") or None
        self.models: list[dict] = list(entry.get("models") or [])
        self.enabled = bool(entry.get("enabled", True))
        self.disabled_reason = entry.get("disabled_reason")
        try:
            self.max_concurrent = max(0, int(entry.get("maxConcurrent", 0) or 0))
        except (TypeError, ValueError):
            self.max_concurrent = 0
        self.protocol = entry.get("protocol", "gemini")
        if self.protocol != "gemini":
            raise ValueError(f"GeminiApiChannel expects protocol='gemini', got {self.protocol!r}")
        self.omit_temperature = bool(entry.get("omitTemperature", False))
        self.omit_thinking = bool(entry.get("omitThinking", False))
        self.context_1m_mode = normalize_mode(entry.get("context1mMode"))
        self.context_1m_models = normalize_models(entry.get("context1mModels"))
        self.fast_mode = normalize_mode(entry.get("fastMode"))
        self.fast_models = normalize_models(entry.get("fastModels"))

    # ─── 模型匹配 ─────────────────────────────────────────────────

    def supports_model(self, requested_model: str) -> Optional[str]:
        for m in self.models:
            if m.get("alias") == requested_model:
                return m.get("real")
        return None

    def list_client_models(self) -> list[str]:
        return [m.get("alias", "") for m in self.models if m.get("alias")]

    # ─── 鉴权模式自适应 ───────────────────────────────────────────

    def _auth_cache_key(self) -> tuple[str, str]:
        return (getattr(self, "state_key", None) or self.key, self.base_url)

    def allowed_auth_modes(self) -> tuple[str, ...]:
        if self.provider_id == "google-ai-studio" or is_official_google_gemini_url(self.base_url):
            return _AUTH_MODES_OFFICIAL
        return _AUTH_MODES_NON_OFFICIAL

    def active_auth_mode(self) -> str:
        allowed = self.allowed_auth_modes()
        if len(allowed) == 1:
            return allowed[0]
        with _auth_lock:
            saved = _preferred_auth_mode.get(self._auth_cache_key())
        return saved if saved in allowed else allowed[0]

    def remember_auth_mode(self, mode: str) -> None:
        allowed = self.allowed_auth_modes()
        if mode not in allowed or len(allowed) == 1:
            return
        with _auth_lock:
            _preferred_auth_mode[self._auth_cache_key()] = mode

    def next_fallback_auth_mode(self, tried_modes: set[str]) -> Optional[str]:
        for mode in self.allowed_auth_modes():
            if mode not in tried_modes:
                return mode
        return None

    def _apply_auth(self, url: str, *, stream: bool, auth_mode: str) -> tuple[str, dict[str, str]]:
        headers: dict[str, str] = {
            "content-type": "application/json",
            "accept": "text/event-stream" if stream else "application/json",
            "user-agent": _UA,
        }
        if auth_mode == "bearer":
            if self.api_key:
                headers["authorization"] = f"Bearer {self.api_key}"
            return url, headers
        if auth_mode == "query":
            if self.api_key:
                url = _append_query_key(url, self.api_key)
            return url, headers
        # Official default: x-goog-api-key
        if self.api_key:
            headers["x-goog-api-key"] = self.api_key
        return url, headers

    # ─── 请求构造 ─────────────────────────────────────────────────

    async def build_upstream_request(
        self,
        requested_body: dict,
        resolved_model: str,
        *,
        ingress_protocol: str = "responses",
    ) -> UpstreamRequest:
        if ingress_protocol not in ("anthropic", "chat", "responses"):
            raise ValueError(
                "GeminiApiChannel only serves anthropic / openai-chat / "
                f"openai-responses ingress; got {ingress_protocol!r}."
            )

        stream = bool(requested_body.get("stream"))
        auth_mode = str(requested_body.get("_parrot_gemini_auth_mode") or "").strip().lower()
        if auth_mode not in self.allowed_auth_modes():
            auth_mode = self.active_auth_mode()

        if ingress_protocol in ("chat", "responses"):
            requested_body = await remote_image.prepare_antigravity_images(requested_body)

        translator_ctx: dict
        local_store_context = None
        api_key_name = _request_api_key_name(requested_body)
        # Tool-call thought signatures are echoed by Anthropic clients as
        # separate redacted_thinking blocks; restore them onto this route's calls.
        opaque_scope = ReplayScope(api_key_name, getattr(self, "state_key", None) or self.key, self.base_url)

        if ingress_protocol == "responses":
            payload = requested_body
            local_store_context = {
                "api_key_name": api_key_name,
                "channel_key": self.key,
                "parent_id": requested_body.get("previous_response_id"),
                "current_input_items": responses_to_chat.resolve_current_input_items(requested_body),
            }
            translator_ctx = {
                "ingress": "responses",
                "upstream_protocol": "openai-responses",
                "model_for_response": resolved_model,
            }
        elif ingress_protocol == "chat":
            guard.guard_chat_to_responses(requested_body)
            payload = chat_to_responses.translate_request(requested_body)
            stream_opts = requested_body.get("stream_options") or {}
            include_usage = bool(stream_opts.get("include_usage")) if isinstance(stream_opts, dict) else False
            translator_ctx = {
                "ingress": "chat",
                "upstream_protocol": "openai-responses",
                "response_translator": "chat_to_responses",
                "model_for_response": resolved_model,
                "include_usage": include_usage,
                "request_body": requested_body,
            }
        else:
            payload = anthropic_to_responses.translate_request(
                requested_body,
                target_model=resolved_model,
                codex_oauth=False,
                allow_reasoning_effort=True,
            )
            translator_ctx = {
                "ingress": "anthropic",
                "upstream_protocol": "openai-responses",
                "response_translator": "anthropic_to_responses",
                "model_for_response": resolved_model,
                "request_body": requested_body,
                "gemini_anthropic_reasoning_bridge": True,
            }

        payload, namespace_tool_map = gemini_codec.prepare_responses_request(
            payload, api_key_name=api_key_name,
        )
        payload["model"] = resolved_model
        payload = await remote_image.prepare_antigravity_images(payload, tool_outputs=True)
        payload = provider_registry.filter_request_payload(
            self, payload, protocol="openai-responses",
        )
        gemini = gemini_codec.responses_to_gemini(
            payload,
            model=resolved_model,
            omit_temperature=self.omit_temperature,
            omit_thinking=self.omit_thinking,
            opaque_scope=opaque_scope,
            namespace_tool_map=namespace_tool_map,
        )

        translator_ctx["gemini_auth_mode"] = auth_mode
        translator_ctx["gemini_stream"] = gemini_codec.GeminiStreamToResponses(
            model=resolved_model,
            request_body=requested_body if ingress_protocol == "responses" else payload,
            namespace_tool_map=namespace_tool_map,
            local_store_context=local_store_context,
            opaque_scope=opaque_scope,
        )
        translator_ctx["gemini_stream_requested"] = stream

        base_endpoint = resolve_gemini_upstream_url(
            self.base_url, self.api_path, resolved_model, stream=stream,
        )
        url, headers = self._apply_auth(base_endpoint, stream=stream, auth_mode=auth_mode)

        return UpstreamRequest(
            url=url,
            headers=headers,
            body=json_bytes.dumps_utf8(gemini, separators=(",", ":")),
            dynamic_tool_map=None,
            translator_ctx=translator_ctx,
            dispatch_metadata=build_dispatch_metadata(
                payload, "openai-responses", headers, wire_payload=gemini,
            ),
        )

    async def restore_response(
        self, chunk: bytes, dynamic_map: Optional[dict] = None,
    ) -> bytes:
        return chunk

    def display(self) -> ChannelDisplay:
        return ChannelDisplay(
            key=self.key,
            type="api",
            display_name=self.display_name,
            enabled=self.enabled,
            disabled_reason=self.disabled_reason,
            models=self.list_client_models(),
        )
