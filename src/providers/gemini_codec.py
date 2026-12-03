"""Shared Gemini Native generateContent <-> OpenAI Responses codec.

Reuses the battle-tested Gemini request/response/SSE translation from
``antigravity_codec`` without Cloud Code envelopes or Antigravity-specific
thinking/account policies.
"""

from __future__ import annotations

from typing import Any

from ..antigravity.opaque_replay import ReplayScope
from . import antigravity_codec as _base
from .antigravity_codec import (
    REQUEST_FAILURE_CODES,
    RETRYABLE_REQUEST_FAILURE_CODES,
    SKIP_THOUGHT_SIGNATURE,
    request_failure_info,
)


class GeminiStreamToResponses(_base.GeminiStreamToResponses):
    """Native gateways can publish final usage after the generation finishReason."""

    def __init__(self, **kwargs):
        super().__init__(defer_completion=True, antigravity_policy=False, **kwargs)


def gemini_to_responses(
    payload: dict, *, model: str, namespace_tool_map: Any = None,
    opaque_scope: ReplayScope | None = None,
) -> dict[str, Any]:
    """Native model prose is not an Antigravity control-plane notice."""
    return _base.gemini_to_responses(
        payload, model=model, namespace_tool_map=namespace_tool_map,
        opaque_scope=opaque_scope, antigravity_policy=False,
    )


def prepare_responses_request(payload: dict, *, api_key_name: str = "") -> tuple[dict, Any]:
    return _base.prepare_responses_request(
        payload,
        api_key_name=api_key_name,
        provider_label="Gemini",
        code_prefix="gemini",
    )


def _merge_adjacent_contents(contents: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Merge consecutive turns with the same role for strict native Gemini endpoints."""
    merged: list[dict[str, Any]] = []
    for entry in contents:
        if not isinstance(entry, dict):
            continue
        role = entry.get("role")
        parts = entry.get("parts")
        if not isinstance(parts, list) or not parts:
            continue
        if merged and merged[-1].get("role") == role:
            merged[-1]["parts"].extend(parts)
        else:
            merged.append({"role": role, "parts": list(parts)})
    return merged


def responses_to_gemini(
    payload: dict,
    *,
    model: str | None = None,
    omit_temperature: bool = False,
    omit_thinking: bool = False,
    opaque_scope: ReplayScope | None = None,
    namespace_tool_map: Any = None,
) -> dict[str, Any]:
    """Convert an internal Responses payload into a bare Gemini generateContent body."""
    effective_model = str(model or payload.get("model") or "")
    gemini = _base.responses_to_gemini(
        payload, antigravity_policy=False, opaque_scope=opaque_scope, namespace_tool_map=namespace_tool_map,
    )
    if isinstance(gemini.get("contents"), list):
        gemini["contents"] = _merge_adjacent_contents(gemini["contents"])

    _base._sanitize_request_schemas(gemini, model=effective_model)
    _base._sanitize_thought_signatures(gemini)
    _base._sanitize_function_responses(gemini)

    gen = gemini.get("generationConfig")
    if isinstance(gen, dict):
        if omit_temperature:
            gen.pop("temperature", None)
        if omit_thinking:
            gen.pop("thinkingConfig", None)
        if not gen:
            gemini.pop("generationConfig", None)
    return gemini


def restore_gemini_bytes(
    chunk: bytes,
    *,
    converter: GeminiStreamToResponses | None,
    flush: bool = False,
) -> bytes:
    return _base.restore_antigravity_bytes(
        chunk, converter=converter, flush=flush, antigravity_policy=False,
    )


__all__ = [
    "GeminiStreamToResponses",
    "REQUEST_FAILURE_CODES",
    "RETRYABLE_REQUEST_FAILURE_CODES",
    "SKIP_THOUGHT_SIGNATURE",
    "gemini_to_responses",
    "prepare_responses_request",
    "request_failure_info",
    "responses_to_gemini",
    "restore_gemini_bytes",
]
