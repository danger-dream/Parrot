"""Account-scoped OAuth model discovery adapters.

The adapters only perform and validate upstream catalog requests. Persistence,
LKG selection and single-flight orchestration live in :mod:`oauth_manager`.
"""
from __future__ import annotations

from dataclasses import dataclass
import time
from typing import Any, Callable
from urllib.parse import urlencode

from . import config, network
from .antigravity import catalog as ag_catalog
from .channel.url_utils import resolve_api_endpoint
from .oauth import antigravity as antigravity_provider
from .oauth import cursor as cursor_provider
from .oauth import xai as xai_provider
from .oauth_ids import openai_workspace_id
from .openai.codex_constants import (
    codex_cli_user_agent,
    codex_models_url,
    codex_models_client_version,
    codex_protocol_profile,
)

_TIMEOUT = 20.0


class _Deadline:
    """One monotonic request budget shared by every step of an adapter."""

    def __init__(self, timeout: float):
        self.end = time.monotonic() + max(0.001, float(timeout))

    def remaining(self) -> float:
        value = self.end - time.monotonic()
        if value <= 0:
            raise TimeoutError("OAuth model discovery deadline exhausted")
        return value


@dataclass(frozen=True)
class DiscoveryResult:
    models: list[str]
    catalog: dict[str, Any]
    source: str
    # Exact client/profile identity used for this fetch, when the provider has one.
    client_version: str = ""
    profile_id: str = ""
    etag: str = ""
    not_modified: bool = False


def _unique(values: list[Any]) -> list[str]:
    return list(dict.fromkeys(
        str(value).strip() for value in values if str(value).strip()
    ))


def _json_object(response: Any) -> dict[str, Any]:
    response.raise_for_status()
    payload = response.json()
    if not isinstance(payload, dict):
        raise ValueError("model catalog response must be an object")
    return payload



def _positive(value: Any) -> int | None:
    try: parsed = int(value)
    except (TypeError, ValueError): return None
    return parsed if parsed > 0 else None


def _strings(value: Any) -> list[str]:
    if isinstance(value, str): value = [value]
    return _unique(value) if isinstance(value, list) else []


def _reasoning_efforts(value: Any) -> list[str]:
    """Normalize old string arrays and current Codex ``{effort: ...}`` arrays."""
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list):
        return []
    efforts: list[Any] = []
    for item in value:
        if isinstance(item, dict) and isinstance(item.get("effort"), str):
            efforts.append(item["effort"])
        elif isinstance(item, str):
            efforts.append(item)
    return _unique(efforts)


def _service_tiers(value: Any) -> list[dict[str, str]]:
    """Keep only public service-tier capability fields from an account catalog."""
    if not isinstance(value, list):
        return []
    result: list[dict[str, str]] = []
    seen: set[str] = set()
    for raw in value:
        if not isinstance(raw, dict):
            continue
        tier_id = str(raw.get("id") or "").strip().lower()
        if not tier_id or tier_id in seen:
            continue
        item = {"id": tier_id}
        for key in ("name", "description"):
            text = str(raw.get(key) or "").strip()
            if text:
                item[key] = text
        result.append(item)
        seen.add(tier_id)
    return result


def _record(
    model_id: Any, raw: dict, mapping: dict[str, tuple[str, ...]],
    *, preserve_explicit: frozenset[str] = frozenset(),
) -> dict[str, Any]:
    """Build the small provider-neutral persisted UI record (allow-list only)."""
    result: dict[str, Any] = {"id": str(model_id).strip()}
    for target, sources in mapping.items():
        if target in preserve_explicit:
            source = next((key for key in sources if key in raw), None)
            if source is None:
                continue
            value = raw[source]
            if value is None:
                result[target] = None
                continue
        else:
            value = next((raw.get(key) for key in sources if raw.get(key) is not None), None)
            if value is None: continue
        if target in {"contextWindow", "contextWindowMaxMode", "maxOutputTokens"}:
            value = _positive(value)
            if value is None: continue
        elif target == "serviceTiers":
            if not isinstance(value, list):
                continue
            # Preserve an explicit empty list: for a successful authenticated
            # account catalog it means the model advertised no service tier.
            value = _service_tiers(value)
        elif target == "reasoningEfforts":
            value = _reasoning_efforts(value)
            if not value and target not in preserve_explicit: continue
        elif target in {
            "inputModalities", "outputModalities", "aliases", "additionalSpeedTiers",
        }:
            value = _strings(value)
            if not value: continue
        elif target in {
            "reasoning", "supportsImages", "supportsThinking", "useResponsesLite",
            "supportVerbosity", "supportsSearchTool", "supportsReasoningSummaryParameter",
        }:
            if not isinstance(value, bool): continue
        elif isinstance(value, str):
            value = value.strip()
            if not value: continue
        result[target] = value
    return result


def _catalog(records: list[dict[str, Any]]) -> dict[str, Any]:
    return {"schema": 1, "models": records}


def _safe_etag(value: Any) -> str:
    text = str(value or "").strip()
    if not text or len(text) > 512 or "\r" in text or "\n" in text:
        return ""
    return text


def discover_openai(account: dict, *, timeout: float = _TIMEOUT, proxy_channel: str = "") -> DiscoveryResult:
    deadline = _Deadline(timeout)
    token = str(account.get("access_token") or "")
    if not token:
        raise ValueError("missing access token")
    provider_cfg = config.get().get("openaiOAuth") or {}
    profile = codex_protocol_profile(provider_cfg)
    client_version = profile.client_version
    query_version = codex_models_client_version(provider_cfg)
    url = f"{codex_models_url(provider_cfg)}?{urlencode({'client_version': query_version})}"
    headers = {
        "authorization": f"Bearer {token}",
        "accept": "application/json",
        "user-agent": codex_cli_user_agent(provider_cfg),
        "originator": profile.originator,
        "version": client_version,
    }
    etag = ""
    cached_catalog = account.get("account_model_catalog") or {}
    if (
        cached_catalog.get("schema") == 2
        and cached_catalog.get("clientVersion") == query_version
        and str(account.get("models_etag_client_version") or "") == client_version
        and str(account.get("models_etag_profile") or "") == profile.profile_id
    ):
        etag = _safe_etag(account.get("models_etag"))
        if etag:
            headers["If-None-Match"] = etag
    workspace = openai_workspace_id(account)
    if workspace:
        headers["ChatGPT-Account-ID"] = workspace
    response = network.get_sync(
        url, headers=headers, timeout=deadline.remaining(), proxy_purpose="oauth_openai", proxy_channel=proxy_channel,
    )
    response_headers = getattr(response, "headers", {}) or {}
    response_etag = _safe_etag(response_headers.get("etag")) or etag
    if getattr(response, "status_code", 200) == 304:
        return DiscoveryResult(
            [], {}, "upstream:codex:not-modified", client_version,
            profile.profile_id, response_etag, True,
        )
    payload = _json_object(response)
    records = payload.get("models")
    if not isinstance(records, list):
        raise ValueError("Codex model catalog has invalid models schema")
    # `hide` controls the picker, not authenticated model addressability.
    # Unknown visibility still fails closed; old boolean spellings remain valid.
    def visibility_of(item: dict) -> str:
        visibility = str(item.get("visibility") or "").strip().lower()
        if visibility:
            return visibility
        explicit = item.get("visible", item.get("is_visible", item.get("isVisible")))
        return "list" if explicit is True else "hide" if explicit is False else ""

    models = _unique([
        item.get("slug") for item in records
        if isinstance(item, dict) and item.get("slug") and visibility_of(item) in {"list", "hide"}
    ])
    if not models:
        raise ValueError("Codex model catalog is empty")
    normalized = []
    for item in records:
        if not isinstance(item, dict) or str(item.get("slug") or "").strip() not in models: continue
        record = _record(item["slug"], item, {
            "name": ("display_name", "displayName", "name"), "description": ("description", "tagline"),
            "contextWindow": ("context_window", "contextWindow"),
            "contextWindowMaxMode": ("max_context_window", "context_window_max_mode", "contextWindowMaxMode"),
            "maxOutputTokens": ("max_output_tokens", "maxOutputTokens"),
            "inputModalities": ("input_modalities", "inputModalities"), "outputModalities": ("output_modalities", "outputModalities"),
            "reasoning": ("reasoning", "supports_reasoning"),
            "reasoningEfforts": ("supported_reasoning_levels", "reasoning_levels", "reasoning_efforts", "reasoningEfforts"),
            "defaultReasoningEffort": ("default_reasoning_level", "defaultReasoningEffort"),
            "supportsImages": ("supports_images", "supportsImages"), "createdAt": ("created_at", "createdAt"),
            "serviceTiers": ("service_tiers", "serviceTiers"),
            "defaultServiceTier": ("default_service_tier", "defaultServiceTier"),
            "minimalClientVersion": ("minimal_client_version", "minimalClientVersion"),
            "additionalSpeedTiers": ("additional_speed_tiers", "additionalSpeedTiers"),
            "useResponsesLite": ("use_responses_lite", "useResponsesLite"),
            "supportVerbosity": ("support_verbosity", "supportVerbosity"),
            "supportsReasoningSummaryParameter": (
                "supports_reasoning_summary_parameter", "supportsReasoningSummaryParameter",
            ),
            "defaultVerbosity": ("default_verbosity", "defaultVerbosity"),
            "toolMode": ("tool_mode", "toolMode"),
            "shellType": ("shell_type", "shellType"),
            "supportsSearchTool": ("supports_search_tool", "supportsSearchTool"),
            "multiAgentVersion": ("multi_agent_version", "multiAgentVersion"),
            "multiAgentReasoningEffort": (
                "multi_agent_reasoning_effort", "multiAgentReasoningEffort",
            ),
        }, preserve_explicit=frozenset({
            "reasoningEfforts", "defaultReasoningEffort", "defaultVerbosity",
            "multiAgentReasoningEffort", "minimalClientVersion", "defaultServiceTier",
        }))
        if visibility_of(item) == "hide":
            record["visibility"] = "hide"
        messages = item.get("model_messages")
        if isinstance(messages, dict) and "instructions_template" in messages:
            instructions = messages["instructions_template"]
            # Official ModelsResponse promotes legacy base text when template is null.
            if instructions is None and isinstance(item.get("base_instructions"), str):
                instructions = item["base_instructions"]
            record["baseInstructions"] = instructions
        elif "base_instructions" in item:
            record["baseInstructions"] = item["base_instructions"]
        if "baseInstructions" in record and record["baseInstructions"] is not None and not isinstance(record["baseInstructions"], str):
            raise ValueError("Codex model instructions must be text or null")
        normalized.append(record)
    return DiscoveryResult(
        models, {"schema": 2, "clientVersion": query_version, "models": normalized}, "upstream:codex", client_version,
        profile.profile_id, response_etag, False,
    )


def discover_claude(account: dict, *, timeout: float = _TIMEOUT, proxy_channel: str = "") -> DiscoveryResult:
    from .transform.cc_mimicry import CLAUDE_CODE_USER_AGENT, CC_VERSION
    deadline = _Deadline(timeout)
    token = str(account.get("access_token") or "")
    if not token:
        raise ValueError("missing access token")
    url = "https://api.anthropic.com/v1/models?limit=1000"
    headers = {
        "authorization": f"Bearer {token}",
        "accept": "application/json",
        "anthropic-version": "2023-06-01",
        "anthropic-beta": "oauth-2025-04-20",
        "user-agent": CLAUDE_CODE_USER_AGENT,
    }
    all_records: list[dict] = []
    seen_urls: set[str] = set()
    while url:
        if url in seen_urls:
            raise ValueError("Claude model catalog pagination loop")
        seen_urls.add(url)
        payload = _json_object(network.get_sync(
            url, headers=headers, timeout=deadline.remaining(), proxy_purpose="oauth_anthropic", proxy_channel=proxy_channel,
        ))
        data = payload.get("data")
        if not isinstance(data, list):
            raise ValueError("Claude model catalog has invalid data schema")
        all_records.extend(item for item in data if isinstance(item, dict))
        if not payload.get("has_more"):
            break
        cursor = payload.get("last_id")
        if not isinstance(cursor, str) or not cursor:
            raise ValueError("Claude model catalog is missing pagination cursor")
        from urllib.parse import quote
        url = "https://api.anthropic.com/v1/models?limit=1000&after_id=" + quote(cursor, safe="")
    models = _unique([item.get("id") for item in all_records if item.get("id")])
    if not models:
        raise ValueError("Claude model catalog is empty")
    normalized = []
    for item in all_records:
        model_id = item.get("id")
        if not model_id: continue
        caps = item.get("capabilities") if isinstance(item.get("capabilities"), dict) else {}
        merged = dict(item); supported = caps.get("supported")
        if isinstance(supported, dict):
            if isinstance(supported.get("reasoning"), bool): merged["reasoning"] = supported["reasoning"]
            if isinstance(supported.get("vision"), bool): merged["supportsImages"] = supported["vision"]
        reasoning_cap, effort_cap, vision_cap = caps.get("reasoning"), caps.get("effort"), caps.get("vision")
        if isinstance(reasoning_cap, dict) and isinstance(reasoning_cap.get("supported"), bool):
            merged["reasoning"] = reasoning_cap["supported"]
        if isinstance(vision_cap, dict) and isinstance(vision_cap.get("supported"), bool):
            merged["supportsImages"] = vision_cap["supported"]
        efforts = caps.get("effort_levels", caps.get("reasoning_efforts"))
        if isinstance(effort_cap, dict):
            if effort_cap.get("supported") is True: merged["reasoning"] = True
            efforts = effort_cap.get("levels", effort_cap.get("values", efforts))
        if efforts is not None: merged["reasoningEfforts"] = efforts
        normalized.append(_record(model_id, merged, {
            "name": ("display_name", "displayName", "name"), "description": ("description",),
            "contextWindow": ("max_input_tokens", "context_window", "contextWindow"),
            "maxOutputTokens": ("max_tokens", "max_output_tokens", "maxOutputTokens"),
            "reasoning": ("reasoning",), "reasoningEfforts": ("reasoningEfforts",),
            "supportsImages": ("supportsImages",), "createdAt": ("created_at", "createdAt"),
        }))
    return DiscoveryResult(models, _catalog(normalized), "upstream:anthropic", client_version=CC_VERSION)


def discover_xai(account: dict, *, timeout: float = _TIMEOUT, proxy_channel: str = "") -> DiscoveryResult:
    deadline = _Deadline(timeout)
    token = str(account.get("access_token") or "")
    if not token: raise ValueError("missing access token")
    base = str(account.get("base_url") or account.get("baseUrl") or xai_provider.api_base_url())
    headers = {"authorization": f"Bearer {token}", "accept": "application/json"}
    catalog_url = resolve_api_endpoint(base, "/language-models", preserve_custom_path=True)
    payload = _json_object(network.get_sync(catalog_url, headers=headers, timeout=deadline.remaining(), proxy_purpose="oauth_xai", proxy_channel=proxy_channel))
    records = payload.get("data", payload.get("models"))
    if not isinstance(records, list): raise ValueError("xAI model catalog has invalid schema")
    def model_id(item):
        if isinstance(item, dict):
            for field in ("id", "name"):
                value = item.get(field)
                if isinstance(value, str) and value.strip():
                    return value.strip()
        return ""

    # A non-empty list is not a verified catalog: never stringify None, bools,
    # objects or numbers into fake IDs, and keep catalog records aligned to IDs.
    records = [item for item in records if model_id(item)]
    models = _unique([model_id(item) for item in records])
    if not models: raise ValueError("xAI model catalog has no verified language models")
    enrichment: dict[str, dict] = {}
    try:
        models_url = resolve_api_endpoint(base, "/models", preserve_custom_path=True)
        extra = _json_object(network.get_sync(models_url, headers=headers, timeout=deadline.remaining(), proxy_purpose="oauth_xai", proxy_channel=proxy_channel))
        values = extra.get("data", extra.get("models"))
        if isinstance(values, list):
            enrichment = {model_id(item): item for item in values if model_id(item)}
    except Exception: pass
    normalized = []
    for item in records:
        name = model_id(item); merged = dict(item); supplement = enrichment.get(name) or {}
        if merged.get("context_length") is None and supplement.get("context_length") is not None: merged["context_length"] = supplement["context_length"]
        normalized.append(_record(name, merged, {
            "name": ("display_name", "name"), "description": ("description", "tagline"),
            "contextWindow": ("context_length", "context_window", "contextWindow"),
            "inputModalities": ("input_modalities", "inputModalities", "modalities"), "outputModalities": ("output_modalities", "outputModalities"),
            "reasoning": ("reasoning", "supports_reasoning"), "supportsImages": ("supports_images", "supportsImages"),
            "aliases": ("aliases",), "createdAt": ("created_at", "createdAt"),
        }))
    return DiscoveryResult(models, _catalog(normalized), "upstream:xai-language-models")


_ANTIGRAVITY_EXCLUDED_CATALOG_IDS = frozenset({
    # Antigravity IDE-internal/experimental entries.
    # They are not ordinary requestable account models.
    "chat_20706",
    "chat_23310",
    "tab_flash_lite_preview",
    "tab_jump_flash_lite_preview",
    "gemini-2.5-flash-thinking",
    "gemini-2.5-pro",
})


def _antigravity_is_text(record: dict, image_model_ids: set[str], *, include_disabled: bool = False) -> bool:
    """Accept upstream account models unless metadata positively says non-text.

    Antigravity's real catalog usually has no generic ``capabilities`` or
    ``modality`` field, so a positive allow-list would incorrectly couple live
    account discovery to the stateless configured fallback model list.
    """
    model_id = str(record.get("id") or "").strip()
    if (
        not model_id
        or model_id in image_model_ids
        or model_id in _ANTIGRAVITY_EXCLUDED_CATALOG_IDS
        or record.get("isInternal") is True
        or (not include_disabled and ag_catalog.disabled(model_id, record))
    ):
        return False

    kind = str(record.get("type") or record.get("modality") or "").lower()
    if kind in {"image", "image_generation", "video", "video_generation"}:
        return False

    caps = record.get("capabilities") or record.get("supportedGenerationMethods")
    text_caps = {"text", "chat", "completion", "responses", "generatecontent", "streamgeneratecontent"}
    non_text_caps = {"image", "image_generation", "video", "video_generation"}
    if isinstance(caps, dict):
        has_text = any(caps.get(k) is True for k in (
            "text", "chat", "completion", "responses", "generateContent", "streamGenerateContent",
        ))
        has_non_text = any(caps.get(k) is True for k in (
            "image", "image_generation", "video", "video_generation",
        ))
        if has_non_text and not has_text:
            return False
    elif isinstance(caps, list):
        normalized = {str(x).lower() for x in caps}
        if normalized & non_text_caps and not normalized & text_caps:
            return False
    return True


def _retain_other_ag_sources(account: dict, base: str, models: dict, images: dict) -> None:
    """An exact refresh replaces active-route evidence, not other route metadata."""
    previous = account.get("account_model_catalog") or {}
    for record in previous.get("models") or []:
        if not isinstance(record, dict) or not record.get("id"):
            continue
        sources = [s for s in (record.get("antigravitySources") or [])
                   if isinstance(s, dict) and s.get("baseUrl") and s["baseUrl"] != base]
        if sources:
            row = models.setdefault(record["id"], dict(record, antigravitySources=[]))
            row["antigravitySources"] = [*sources, *row["antigravitySources"]]
    for model, records in (previous.get("antigravityImageQuotaSources") or {}).items():
        sources = [s for s in records if isinstance(s, dict) and s.get("baseUrl") and s["baseUrl"] != base]
        if sources:
            images[model] = [*sources, *images.get(model, [])]


def discover_antigravity(account: dict, *, timeout: float = _TIMEOUT, proxy_channel: str = "",
                         exact_base_url: str | None = None) -> DiscoveryResult:
    deadline = _Deadline(timeout)
    token = str(account.get("access_token") or "")
    project_id = str(account.get("project_id") or account.get("projectId") or "")
    if not token or not project_id:
        raise ValueError("missing access token or project_id")
    headers = {
        "authorization": f"Bearer {token}",
        "content-type": "application/json",
        "user-agent": antigravity_provider.request_user_agent(),
        "accept-encoding": "gzip",
    }
    body = {"project": project_id}
    from . import media_config
    image_model_ids = set(antigravity_provider.image_models()) | set(media_config.account_models(account, "image"))
    image_sources: dict[str, list[dict]] = {}
    merged: dict[str, dict[str, Any]] = {}
    last_error: Exception | None = None
    from .antigravity.quota import normalize_quota_info
    active_base = (exact_base_url or antigravity_provider.effective_request_base_url(account)).rstrip("/")
    known_endpoints = (
        ("prod", antigravity_provider.api_base_url().rstrip("/")),
        ("daily", antigravity_provider.daily_api_base_url().rstrip("/")),
    )
    endpoint_name = next((name for name, base in known_endpoints if base == active_base), "custom")
    endpoints = [(endpoint_name, active_base)]
    active_models: set[str] | None = None
    active_error: Exception | None = None
    for endpoint, base in endpoints:
        try:
            observed_at = int(time.time() * 1000)
            payload = _json_object(antigravity_provider.request_sync(
                "POST", base.rstrip("/") + "/v1internal:fetchAvailableModels",
                headers=headers, json=body, timeout=deadline.remaining(),
                proxy_purpose="oauth_antigravity", proxy_channel=proxy_channel,
            ))
            raw = payload.get("models")
            if not isinstance(raw, dict):
                raise ValueError("Antigravity model catalog has invalid models schema")
            records = []
            for model_id, value in raw.items():
                if not isinstance(model_id, str) or not model_id.strip() or not isinstance(value, dict):
                    raise ValueError("Antigravity model catalog has incomplete model records")
                record = dict(value)
                record["id"] = model_id.strip()
                if record["id"] in image_model_ids and record.get("isInternal") is not True:
                    # Keep only quota/route evidence: image models must not
                    # re-enter the chat inventory or change image availability.
                    image_sources.setdefault(record["id"], []).append({
                        "baseUrl": base, "observedAt": observed_at,
                        "disabled": ag_catalog.disabled(record["id"], record),
                        "quotaInfo": normalize_quota_info(record.get("quotaInfo")),
                    })
                records.append(record)
            records = [item for item in records
                       if _antigravity_is_text(item, image_model_ids, include_disabled=True)]
            wanted = {item["id"] for item in records
                      if not ag_catalog.disabled(item["id"], item)}
            for item in records:
                model_id = item["id"]
                # Keep every source observation, but only the active endpoint
                # supplies effective metadata for shared models. Replacing the
                # whole record avoids borrowing fields absent from that endpoint;
                # dict assignment preserves the model's first-seen position.
                sources = list(merged.get(model_id, {}).get("antigravitySources", []))
                source = {"endpoint": endpoint, "baseUrl": base.rstrip("/"),
                          "observedAt": observed_at}
                if ag_catalog.disabled(model_id, item):
                    source["disabled"] = True
                enum = ag_catalog.model_enum(item.get("model"))
                if enum:
                    source["modelEnum"] = enum
                provider_enum = ag_catalog.model_provider(item.get("modelProvider"))
                if provider_enum:
                    source["modelProvider"] = provider_enum
                level = ag_catalog.thinking_level(item.get("thinkingLevel"))
                if level is not None:
                    source["thinkingLevel"] = level
                for field in ("maxOutputTokens", "minThinkingBudget"):
                    value = item.get(field)
                    if type(value) is int and value > 0:
                        source[field] = value
                quota = normalize_quota_info(item.get("quotaInfo"))
                if quota:
                    source["quotaInfo"] = quota
                sources.append(source)
                if model_id not in merged or base == active_base:
                    merged[model_id] = _record(model_id, item, {
                        "name": ("displayName", "name"), "description": ("description",), "tagline": ("tag", "tagline"),
                        "contextWindow": ("maxTokens", "contextWindow"), "maxOutputTokens": ("maxOutputTokens",),
                        "reasoning": ("supportsThinking",), "supportsThinking": ("supportsThinking",), "supportsImages": ("supportsImages",),
                        "inputModalities": ("inputModalities",), "outputModalities": ("outputModalities",),
                    })
                    if source.get("disabled"):
                        merged[model_id]["disabled"] = True
                    if enum:
                        merged[model_id]["modelEnum"] = enum
                    if level is not None:
                        merged[model_id]["antigravityThinkingLevel"] = level
                merged[model_id]["antigravitySources"] = sources
            if base == active_base:
                active_models = wanted
        except Exception as exc:
            last_error = exc
            if base == active_base:
                active_error = exc
    if active_models is not None:
        if exact_base_url is not None:
            _retain_other_ag_sources(account, exact_base_url, merged, image_sources)
        for model_id, record in merged.items():
            record["antigravityAvailability"] = (
                "generation" if model_id in active_models else
                "disabled" if record.get("disabled") is True else "discovery_only"
            )
        catalog = _catalog(list(merged.values()))
        if image_sources:
            catalog["antigravityImageQuotaSources"] = image_sources
        catalog["antigravityGenerationBaseUrl"] = active_base
        catalog["antigravityCatalogComplete"] = True
        return DiscoveryResult([model for model in merged if model in active_models], catalog, "upstream:antigravity")
    if active_error is not None:
        raise active_error
    raise last_error or ValueError("Antigravity model discovery failed")


def discover_cursor(account: dict, *, timeout: float = _TIMEOUT, proxy_channel: str = "") -> DiscoveryResult:
    token = str(account.get("access_token") or "")
    if not token:
        raise ValueError("missing access token")
    if proxy_channel:
        payload = cursor_provider.fetch_model_catalog_sync(
            token, account_key=proxy_channel.removeprefix("oauth:"),
        )
    else:
        payload = cursor_provider.fetch_model_catalog_sync(token)
    records = payload.get("models") if isinstance(payload, dict) else None
    if not isinstance(records, list):
        raise ValueError("Cursor model catalog has invalid schema")
    models = _unique([item.get("id") for item in records if isinstance(item, dict) and item.get("id")])
    if not models:
        raise ValueError("Cursor model catalog is empty")
    return DiscoveryResult(models, payload, "upstream:cursor")


def discover_workbuddy(account: dict, *, timeout: float = _TIMEOUT, proxy_channel: str = "") -> DiscoveryResult:
    from .oauth import workbuddy
    from .oauth.workbuddy import common
    records = workbuddy.fetch_models_sync(
        account, account_key=proxy_channel.removeprefix("oauth:"), timeout=timeout,
    )
    profile = common.profile_of(account)
    if common.is_legacy(account):
        version = "2.63.2"
    elif profile == common.GLOBAL_PROFILE:
        version = common.GLOBAL_CATALOG_VERSION
    elif profile == common.WORKBUDDY_CLI_PROFILE:
        version = common.WORKBUDDY_CLI_VERSION
    else:
        version = common.CLI_VERSION
    return DiscoveryResult([item["id"] for item in records], _catalog(records), "upstream:workbuddy",
                           client_version=version, profile_id=profile)


def discover_qoder(account: dict, *, timeout: float = _TIMEOUT, proxy_channel: str = "") -> DiscoveryResult:
    from .oauth.qoder import common, fetch_models_sync
    records = fetch_models_sync(account, account_key=proxy_channel.removeprefix("oauth:"), timeout=timeout)
    return DiscoveryResult([item["id"] for item in records], _catalog(records), "upstream:qoder",
                           client_version=common.COSY_VERSION, profile_id="qoder-" + common.realm_of(account))


def discover_zhipu(account: dict, *, timeout: float = _TIMEOUT, proxy_channel: str = "") -> DiscoveryResult:
    from .oauth.zhipu.catalog import fetch_models
    records = fetch_models(account, account_key=proxy_channel.removeprefix("oauth:"), timeout=timeout)
    from .oauth.zhipu.common import VERSION
    return DiscoveryResult([item["id"] for item in records], _catalog(records), "upstream:zhipu", client_version=VERSION)


ADAPTERS: dict[str, Callable[..., DiscoveryResult]] = {
    "openai": discover_openai,
    "claude": discover_claude,
    "xai": discover_xai,
    "antigravity": discover_antigravity,
    "cursor": discover_cursor,
    "workbuddy": discover_workbuddy,
    "zhipu": discover_zhipu,
    "qoder": discover_qoder,
}


def discover(account: dict, *, timeout: float = _TIMEOUT, proxy_channel: str = "") -> DiscoveryResult:
    from .oauth import normalize_provider
    provider = normalize_provider(account.get("provider") or account.get("type"))
    try:
        adapter = ADAPTERS[provider]
    except KeyError as exc:
        raise ValueError(f"unsupported OAuth model provider: {provider}") from exc
    return adapter(account, timeout=timeout, proxy_channel=proxy_channel)
