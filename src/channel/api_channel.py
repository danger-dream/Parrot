"""第三方 API 渠道：兼容 Anthropic 标准的云厂商 Coding Plan。"""

from __future__ import annotations

import asyncio
import re
from typing import Optional
from urllib.parse import urlparse

from ..openai import anthropic_reasoning_replay
from ..openai.transform import chat_to_anthropic, responses_to_anthropic
from ..providers import registry as provider_registry
from ..transform import cc_account_isolation as cc_isolation, cc_mimicry, standard
from .base import Channel, ChannelDisplay, UpstreamRequest, build_dispatch_metadata
from .compatibility import forced_for_model, normalize_mode, normalize_models
from .url_utils import resolve_upstream_url


# ─── 模型别名解析 ─────────────────────────────────────────────────

_SEP_PATTERN = re.compile(r"[,，;；\s]+")
_COLON_PATTERN = re.compile(r"[:：]")


def parse_models_input(raw: str) -> list[dict]:
    """把 TG Bot 输入的模型列表解析为 [{"real":..., "alias":...}, ...]。

    格式：`<真实名>[:<别名>]`，以 ,/，/;/；/空白 分隔。
    - `gpt-5.4` → real=alias=gpt-5.4
    - `GLM-5:glm-5` → real=GLM-5, alias=glm-5
    重复的 alias 会抛 ValueError。
    """
    items = [x for x in _SEP_PATTERN.split((raw or "").strip()) if x]
    if not items:
        raise ValueError("模型列表不能为空")
    out: list[dict] = []
    seen_aliases: set[str] = set()
    for item in items:
        parts = _COLON_PATTERN.split(item)
        if len(parts) == 1:
            real = alias = parts[0].strip()
        elif len(parts) == 2:
            real = parts[0].strip()
            alias = parts[1].strip()
        else:
            raise ValueError(f"模型项格式错误：{item}")
        if not real or not alias:
            raise ValueError(f"模型项不能为空：{item}")
        if alias in seen_aliases:
            raise ValueError(f"别名重复：{alias}")
        seen_aliases.add(alias)
        out.append({"real": real, "alias": alias})
    return out


# ─── ApiChannel ──────────────────────────────────────────────────

class ApiChannel(Channel):
    """第三方兼容 Anthropic 标准的渠道。"""

    type = "api"

    def __init__(self, entry: dict):
        self.name = entry["name"]
        self.key = f"api:{self.name}"
        self.display_name = self.name
        self.base_url = (entry.get("baseUrl") or "").rstrip("/")
        # apiPath：若用户把完整路径（形如 `/api/coding/paas/v4/chat/completions`）填到
        # baseUrl，registry.add/update_api_channel 会把末段识别为协议后缀并拆分存到这里。
        # 运行期若非空 → 直接 `base_url + api_path`；否则走 default `/v1/xxx` 拼接。
        self.api_path = entry.get("apiPath") or None
        self.api_key = entry.get("apiKey", "")
        self.provider_id = entry.get("providerId") or None
        self.provider_preset_id = entry.get("providerPresetId") or None
        self.models: list[dict] = list(entry.get("models") or [])
        self.cc_mimicry = bool(entry.get("cc_mimicry", True))
        self.enabled = bool(entry.get("enabled", True))
        self.disabled_reason = entry.get("disabled_reason")
        # 并发限制：0 或缺省 → 用 concurrency.defaultMaxConcurrent（仍 0 则不限）
        try:
            self.max_concurrent = int(entry.get("maxConcurrent", 0) or 0)
        except (TypeError, ValueError):
            self.max_concurrent = 0
        # 是否在向上游发送前剔除 temperature 字段。部分第三方 Claude 中转对
        # 新模型（如 claude-opus-4-7）废弃了 temperature 参数，传任何值都会 400。
        # 默认 False，保持现网行为不变；按渠道开启。
        self.omit_temperature = bool(entry.get("omitTemperature", False))
        # 是否在向上游发送前剔除 thinking 字段（含相关 beta header）。
        # 部分第三方 Claude 中转把 thinking.enabled 当不支持参数 → 400。
        # 默认 False；按渠道开启。
        self.omit_thinking = bool(entry.get("omitThinking", False))
        # 能力型兼容策略：auto 只透传下游明确意图；force 由 Parrot 对全部
        # 模型（models=[]）或指定真实上游模型主动补齐能力属性。
        self.context_1m_mode = normalize_mode(entry.get("context1mMode"))
        self.context_1m_models = normalize_models(entry.get("context1mModels"))
        self.fast_mode = normalize_mode(entry.get("fastMode"))
        self.fast_models = normalize_models(entry.get("fastModels"))
        # ApiChannel 只处理 anthropic 协议；openai-* 会被 registry factory 分派到
        # src/openai/channel/api_channel.py::OpenAIApiChannel。这里做防御性 assert
        # 保证配置中的 protocol 与实际类一致，避免误配置造成难查 bug。
        self.protocol = entry.get("protocol", "anthropic")
        assert self.protocol == "anthropic", (
            f"ApiChannel expects protocol='anthropic', got {self.protocol!r} "
            f"(should be dispatched to OpenAIApiChannel by registry factory)"
        )

    # ─── 模型匹配 ─────────────────────────────────────────────────

    def supports_model(self, requested_model: str) -> Optional[str]:
        for m in self.models:
            if m.get("alias") == requested_model:
                return m.get("real")
        return None

    def list_client_models(self) -> list[str]:
        return [m.get("alias", "") for m in self.models if m.get("alias")]

    def forces_context_1m(self, resolved_model: str) -> bool:
        return forced_for_model(
            self.context_1m_mode, self.context_1m_models, resolved_model,
        )

    def forces_fast_mode(self, resolved_model: str) -> bool:
        return forced_for_model(self.fast_mode, self.fast_models, resolved_model)

    # ─── 请求构造 ─────────────────────────────────────────────────

    async def build_upstream_request(
        self, requested_body: dict, resolved_model: str,
        *, ingress_protocol: str = "anthropic",
    ) -> UpstreamRequest:
        # Logical CC context is created by failover and must survive bridge
        # translation, whose public payload allowlist intentionally drops private keys.
        drop_thinking_history = bool(requested_body.get(anthropic_reasoning_replay.DROP_HISTORY_KEY))
        cc_request_context = cc_mimicry.request_context_from(requested_body)
        origin = requested_body.get(cc_isolation.SOURCE)
        if self.cc_mimicry and not isinstance(origin, cc_isolation.Source):
            origin = cc_isolation.source(requested_body, "", ingress_protocol)
        # Phase 8: OpenAI-family ingress can route to Anthropic upstream through
        # request/response translators while unsafe feature gaps stay guarded by matrix.
        translator_ctx: Optional[dict] = None
        if ingress_protocol == "chat":
            stream_opts = requested_body.get("stream_options") or {}
            include_usage = bool(stream_opts.get("include_usage")) if isinstance(stream_opts, dict) else False
            requested_body = chat_to_anthropic.translate_request(requested_body)
            translator_ctx = {
                "ingress": "chat",
                "upstream_protocol": "anthropic",
                "response_translator": "chat_to_anthropic",
                "model_for_response": resolved_model,
                "include_usage": include_usage,
            }
        elif ingress_protocol == "responses":
            from ..openai import store as _store
            api_key_name = str(requested_body.get("_api_key_name") or "")
            previous_response_id = requested_body.get("previous_response_id")
            current_input_items = responses_to_anthropic.resolve_current_input_items(requested_body)
            responses_request_body = dict(requested_body)
            namespace_tool_map = responses_to_anthropic.NamespaceToolMap()
            requested_body = responses_to_anthropic.translate_request(
                requested_body, api_key_name=api_key_name, store_enabled=_store.is_enabled(),
                namespace_tool_map=namespace_tool_map, target_model=resolved_model,
            )
            translator_ctx = {
                "ingress": "responses",
                "upstream_protocol": "anthropic",
                "response_translator": "responses_to_anthropic",
                "model_for_response": resolved_model,
                "previous_response_id": previous_response_id,
                "api_key_name": api_key_name,
                "channel_key": self.key,
                "current_input_items": current_input_items,
                "request_body": responses_request_body,
                "namespace_tool_map": namespace_tool_map,
            }
        elif ingress_protocol != "anthropic":
            raise ValueError(
                f"ApiChannel got unsupported ingress_protocol={ingress_protocol!r}; "
                "ProtocolMatrix should have guarded this route."
            )

        if cc_request_context:
            requested_body.update(cc_request_context)
        body_with_model = provider_registry.filter_request_payload(
            self,
            {**requested_body, "model": resolved_model},
            protocol="anthropic",
            bridge=translator_ctx is not None,
        )

        # 自动模式只透传下游明确能力意图；强制模式则在最终上游协议层补齐。
        downstream_betas = body_with_model.get(cc_mimicry.PARROT_DOWNSTREAM_BETAS_KEY)
        original_model = body_with_model.get(cc_mimicry.PARROT_ORIGINAL_MODEL_KEY)
        internal_context_1m = body_with_model.get(
            cc_mimicry.PARROT_WANTS_CONTEXT_1M_KEY
        )
        if isinstance(internal_context_1m, bool):
            # 1M 权限回退会显式写 False；必须优先于原始模型标记/下游 beta。
            wants_context_1m = internal_context_1m
        else:
            wants_context_1m = cc_mimicry.request_wants_context_1m(
                body_with_model,
                downstream_betas=downstream_betas,
                original_model=original_model,
                resolved_model=resolved_model,
            )
        wants_fast_mode = cc_mimicry.request_wants_fast_mode(
            body_with_model, downstream_betas=downstream_betas,
        )
        if self.forces_context_1m(resolved_model):
            wants_context_1m = True
            body_with_model[cc_mimicry.PARROT_WANTS_CONTEXT_1M_KEY] = True
        if self.forces_fast_mode(resolved_model):
            wants_fast_mode = True
        if wants_fast_mode:
            # Fast 的 Anthropic wire 形态要求 body.speed 与 beta 同时存在；
            # 下游只从 header 表达意图时也在转换前补内部信号。
            body_with_model[cc_mimicry.PARROT_WANTS_FAST_MODE_KEY] = True

        dynamic_map: Optional[dict] = None
        wire = None
        if self.cc_mimicry:
            official_anthropic = (
                self.provider_id == "anthropic"
                or urlparse(self.base_url).hostname == "api.anthropic.com"
            )
            auth_scheme = "api_key" if official_anthropic else "bearer"
            auth_mode = "api_key" if official_anthropic else "compatible"
            side_query = cc_mimicry._is_side_query_request(body_with_model, resolved_model)
            req_class = cc_mimicry._resolve_request_class(
                body_with_model, resolved_model, side_query=side_query,
            )
            from ..anthropic.recovery_identity import account_identity
            wire_account = account_identity(self, generation_bound=False)
            wire = await asyncio.to_thread(cc_isolation.allocate, body_with_model, origin, wire_account,
                                           auxiliary=req_class == "auxiliary")
            sid = body_with_model[cc_mimicry.PARROT_CC_SESSION_ID_KEY] = wire.session
            body_with_model[cc_mimicry.PARROT_CC_PROMPT_ID_KEY] = wire.prompt
            payload, dynamic_map = cc_mimicry.transform_request(
                body_with_model, email="", session_id=sid, auth_mode=auth_mode,
                side_query=side_query, device_id=wire.device)
            cc_isolation.isolate_payload(payload, wire)
            cc_isolation.isolate_fallback_context(body_with_model, wire)
            if self.omit_temperature:
                payload.pop("temperature", None)
            if self.omit_thinking:
                payload.pop("thinking", None)
                # thinking 关掉后 context_management.clear_thinking_* 也没意义
                cm = payload.get("context_management")
                if isinstance(cm, dict):
                    edits = [e for e in (cm.get("edits") or [])
                             if not (isinstance(e, dict) and str(e.get("type", "")).startswith("clear_thinking_"))]
                    if edits:
                        payload["context_management"] = {**cm, "edits": edits}
                    else:
                        payload.pop("context_management", None)
            if drop_thinking_history:
                anthropic_reasoning_replay.drop_thinking_history(payload)
            else:
                anthropic_reasoning_replay.drop_known_rejected_thinking(payload, self.key)
                if translator_ctx and translator_ctx.get("response_translator") == "responses_to_anthropic":
                    responses_to_anthropic.repair_tool_thinking(payload, current_input_items)
            signed = cc_mimicry.sign_body(payload, source_body=body_with_model)
            # omit_thinking 时过滤 thinking 类 beta；build_upstream_headers 内部还会
            # 再剔除 oauth-2025-04-20（messages 不带）。§7.5：复用统一 header 构造，
            # 补齐 Stainless 整层 + x-app + session-id，避免两处手拼漂移。
            # Official Anthropic API keys use x-api-key.  Existing third-party
            # Anthropic-compatible channels retain their established Bearer shape.
            betas = None if not self.omit_thinking else [
                b for b in cc_mimicry.BETAS if "thinking" not in b
            ]
            headers = cc_mimicry.build_upstream_headers(
                self.api_key, session_id=sid, betas=betas,
                auth_scheme=auth_scheme, auth_mode=auth_mode,
                model=resolved_model, payload=payload,
                prompt_id=body_with_model.get(cc_mimicry.PARROT_CC_PROMPT_ID_KEY),
                downstream_betas=downstream_betas, original_model=original_model,
                wants_context_1m=wants_context_1m,
                wants_fast_mode=wants_fast_mode,
                allow_any_model_context_1m=True, side_query=side_query,
                request_class=req_class)
            cc_mimicry.apply_cc_wire_context(headers, body_with_model, dynamic_map, official=official_anthropic)
        else:
            payload = standard.standard_transform(body_with_model)
            if self.omit_temperature:
                payload.pop("temperature", None)
            if self.omit_thinking:
                payload.pop("thinking", None)
            if drop_thinking_history:
                anthropic_reasoning_replay.drop_thinking_history(payload)
            else:
                anthropic_reasoning_replay.drop_known_rejected_thinking(payload, self.key)
                if translator_ctx and translator_ctx.get("response_translator") == "responses_to_anthropic":
                    responses_to_anthropic.repair_tool_thinking(payload, current_input_items)
            signed = standard.serialize(payload)
            headers = {
                "Content-Type": "application/json",
                "x-api-key": self.api_key,
                "anthropic-version": "2023-06-01",
            }
            outgoing_betas = cc_mimicry.parse_beta_header(downstream_betas)
            if self.omit_thinking:
                outgoing_betas = [b for b in outgoing_betas if "thinking" not in b]
            if wants_context_1m and cc_mimicry.CONTEXT_1M_BETA not in outgoing_betas:
                outgoing_betas.append(cc_mimicry.CONTEXT_1M_BETA)
            if wants_fast_mode and cc_mimicry.FAST_MODE_BETA not in outgoing_betas:
                outgoing_betas.append(cc_mimicry.FAST_MODE_BETA)
            if outgoing_betas:
                headers["anthropic-beta"] = ",".join(dict.fromkeys(outgoing_betas))

        return UpstreamRequest(
            url=resolve_upstream_url(self.base_url, self.api_path, "/v1/messages"),
            headers=headers,
            body=signed,
            dynamic_tool_map=(cc_mimicry.ToolNameRestoreMap(dynamic_map)
                              if self.cc_mimicry and payload.get("stream") else dynamic_map),
            translator_ctx=translator_ctx,
            dispatch_metadata=build_dispatch_metadata(payload, "anthropic", headers),
            cc_isolation=wire,
        )

    async def restore_response(self, chunk: bytes,
                               dynamic_map: Optional[dict] = None) -> bytes:
        if self.cc_mimicry or dynamic_map is not None:
            return cc_mimicry._restore_tool_names_in_chunk(chunk, dynamic_map)
        return chunk

    def display(self) -> ChannelDisplay:
        return ChannelDisplay(
            key=self.key,
            type="api",
            display_name=self.name,
            enabled=self.enabled,
            disabled_reason=self.disabled_reason,
            models=self.list_client_models(),
        )
