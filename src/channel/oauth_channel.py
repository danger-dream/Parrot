"""OAuth 渠道：调 api.anthropic.com，走完整 CC 伪装链路。"""

from __future__ import annotations

import asyncio
from typing import Optional

from .. import oauth_manager
from ..openai import anthropic_reasoning_replay
from ..openai.transform import chat_to_anthropic, responses_to_anthropic
from ..providers import registry as provider_registry
from ..transform import cc_account_isolation as cc_isolation, cc_mimicry
from .base import Channel, ChannelDisplay, UpstreamRequest, build_dispatch_metadata


class OAuthChannel(Channel):
    """代表一个 OAuth 账户。"""

    type = "oauth"
    cc_mimicry = True  # OAuth 强制，不从 config 读
    protocol = "anthropic"  # OAuth 永远是 anthropic 家族，显式声明

    def __init__(self, account: dict):
        from ..oauth_ids import account_key as _account_key
        self.email = account["email"]
        self.account_key = _account_key(account)   # provider:email
        self.key = f"oauth:{self.account_key}"
        self.display_name = self.email
        self.enabled = bool(account.get("enabled", True))
        self.disabled_reason = account.get("disabled_reason")
        try:
            self.max_concurrent = int(account.get("maxConcurrent", 0) or 0)
        except (TypeError, ValueError):
            self.max_concurrent = 0

        # Only the account's successful catalog/LKG supplies ordinary routes.
        selected = list(account.get("models") or [])
        disabled = {
            str(model).strip() for model in account.get("disabledModels") or []
            if str(model).strip()
        }
        self.models: list[str] = [model for model in selected if model not in disabled]

    def supports_model(self, requested_model: str) -> Optional[str]:
        return requested_model if requested_model in self.models else None

    def list_client_models(self) -> list[str]:
        return list(self.models)

    async def build_upstream_request(
        self, requested_body: dict, resolved_model: str,
        *, ingress_protocol: str = "anthropic",
    ) -> UpstreamRequest:
        drop_thinking_history = bool(requested_body.get(anthropic_reasoning_replay.DROP_HISTORY_KEY))
        cc_request_context = cc_mimicry.request_context_from(requested_body)
        origin = requested_body.get(cc_isolation.SOURCE)
        if not isinstance(origin, cc_isolation.Source):
            origin = cc_isolation.source(requested_body, "", ingress_protocol)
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
                f"OAuthChannel got unsupported ingress_protocol={ingress_protocol!r}; "
                "ProtocolMatrix should have guarded this route."
            )

        if cc_request_context:
            requested_body.update(cc_request_context)
        # OAuth：确保 token 有效 → 走完整 CC 伪装 → 拼 OAuth headers
        while True:
            access_token = await oauth_manager.ensure_channel_token(self)
            # A selected Channel can outlive refresh/re-login. Pair attribution
            # with this token's live record, never the Channel's old UUID.
            with oauth_manager.account_generation_guard(getattr(self, "state_key", None)) as current:
                if not current:
                    raise ValueError("OAuth account generation was deleted")
                latest = oauth_manager.get_account(self.account_key) or {}
                if latest.get("access_token") and latest["access_token"] != access_token:
                    # A concurrent credential commit won after ensure returned.
                    # Re-validate that credential instead of mixing identities.
                    continue
                account_uuid = str(latest.get("claude_account_uuid") or "").strip()
                from ..anthropic.recovery_identity import account_identity
                recovery_identity = account_identity(self, account=latest, access_token=access_token)
                wire_account = account_identity(self, account=latest, access_token=access_token, generation_bound=False)
                break

        body_with_model = provider_registry.filter_request_payload(
            self,
            {**requested_body, "model": resolved_model},
            protocol="anthropic",
            bridge=translator_ctx is not None,
        )
        side_query = cc_mimicry._is_side_query_request(body_with_model, resolved_model)
        req_class = cc_mimicry._resolve_request_class(
            body_with_model, resolved_model, side_query=side_query,
        )
        wire = await asyncio.to_thread(cc_isolation.allocate, body_with_model, origin, wire_account,
                                       auxiliary=req_class == "auxiliary")
        sid = body_with_model[cc_mimicry.PARROT_CC_SESSION_ID_KEY] = wire.session
        body_with_model[cc_mimicry.PARROT_CC_PROMPT_ID_KEY] = wire.prompt
        payload, dynamic_map = cc_mimicry.transform_request(
            body_with_model, email=self.email, session_id=sid, auth_mode="oauth",
            side_query=side_query, account_uuid=account_uuid, device_id=wire.device)
        cc_isolation.isolate_payload(payload, wire)
        cc_isolation.isolate_fallback_context(body_with_model, wire)
        if drop_thinking_history:
            anthropic_reasoning_replay.drop_thinking_history(payload)
        else:
            anthropic_reasoning_replay.drop_known_rejected_thinking(payload, self.key)
            if translator_ctx and translator_ctx.get("response_translator") == "responses_to_anthropic":
                responses_to_anthropic.repair_tool_thinking(payload, current_input_items)
        signed = cc_mimicry.sign_body(payload, source_body=body_with_model)
        downstream_betas = body_with_model.get(cc_mimicry.PARROT_DOWNSTREAM_BETAS_KEY)
        original_model = body_with_model.get(cc_mimicry.PARROT_ORIGINAL_MODEL_KEY)
        wants_context_1m = body_with_model.get(cc_mimicry.PARROT_WANTS_CONTEXT_1M_KEY)
        wants_fast_mode = body_with_model.get(cc_mimicry.PARROT_WANTS_FAST_MODE_KEY)
        headers = cc_mimicry.build_upstream_headers(
            access_token, session_id=sid, auth_scheme="bearer", auth_mode="oauth",
            model=resolved_model, payload=payload,
            prompt_id=body_with_model.get(cc_mimicry.PARROT_CC_PROMPT_ID_KEY),
            downstream_betas=downstream_betas, original_model=original_model,
            wants_context_1m=wants_context_1m,
            wants_fast_mode=wants_fast_mode, side_query=side_query,
            request_class=req_class)
        cc_mimicry.apply_cc_wire_context(headers, body_with_model, dynamic_map)

        return UpstreamRequest(
            url=f"{cc_mimicry.ANTHROPIC_API_BASE}/v1/messages?beta=true",
            headers=headers,
            body=signed,
            dynamic_tool_map=(cc_mimicry.ToolNameRestoreMap(dynamic_map)
                              if payload.get("stream") else dynamic_map),
            translator_ctx=translator_ctx,
            dispatch_metadata=build_dispatch_metadata(payload, "anthropic", headers),
            claude_recovery_identity=recovery_identity,
            cc_isolation=wire,
        )

    async def restore_response(self, chunk: bytes,
                               dynamic_map: Optional[dict] = None) -> bytes:
        return cc_mimicry._restore_tool_names_in_chunk(chunk, dynamic_map)

    def display(self) -> ChannelDisplay:
        return ChannelDisplay(
            key=self.key,
            type="oauth",
            display_name=self.email,
            enabled=self.enabled,
            disabled_reason=self.disabled_reason,
            models=self.list_client_models(),
        )
