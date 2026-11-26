"""OpenAI 入口的统一 handler。

对应 anthropic 侧 `server.proxy_messages`；覆盖 `/v1/chat/completions`
（`ingress_protocol="chat"`）与 `/v1/responses`（`ingress_protocol="responses"`）
两条入口，共用这一份实现。

流程（与 docs/openai/08-openai-tree.md §8.1 对齐）：
  1. auth.validate → key 验证
  2. 读 body
  3. model 白名单 (allowedModels) 检查
  4. CapabilityGuard 自检（n>1 / audio / background / conversation 等）
  5. fingerprint_query（MS-7 接入；此阶段占位传 None）
  6. scheduler.schedule(ingress_protocol=...)
  7. log_db.insert_pending（无模型或所有来源明确禁用时跳过）
  8. failover.run_failover(..., ingress_protocol=...)

注：openai 家族没有 CC 伪装，并发量 / usage / 亲和 等细节与 anthropic 共用
调度 / 评分 / 冷却 基础设施。
"""

from __future__ import annotations

from src import notifications
from src.model_registry import runtime as model_registry_runtime
from src.notifications import reporting
from src.notifications.events import Effect

import asyncio
import hashlib
import json
import secrets
import time
import traceback
import uuid
from typing import Any

from fastapi import Request
from fastapi.responses import Response

from .. import (
    affinity, auth, config, error_rules, errors, failover, fingerprint, json_bytes, local_web_tools,
    log_db, model_mapping, model_validation, notifier, request_body, scheduler, translation,
)
from ..protocols import errors as protocol_errors
from ..client_ip import get_client_ip
from ..channel import registry
from ..transports.precommit_sse import run_with_keepalive
from ..transform.cc_mimicry import (
    PARROT_DOWNSTREAM_BETAS_KEY,
    PARROT_CC_SESSION_ID_KEY,
    PARROT_ORIGINAL_MODEL_KEY,
    PARROT_WANTS_CONTEXT_1M_KEY,
    capture_cc_headers,
    parse_beta_header,
    request_context_1m_override,
    strip_context_1m_model_marker,
)
from .transform.common import normalize_chat_reasoning_alias
from .transform.guard import GuardError, guard_chat_ingress, guard_responses_ingress
from .transform.responses_to_chat import resolve_current_input_items


# ─── 辅助 ─────────────────────────────────────────────────────────

def _sanitize_headers(headers: dict) -> dict:
    out: dict[str, Any] = {}
    for k, v in headers.items():
        kl = k.lower()
        if kl in ("authorization", "x-api-key", "session-id", "x-session-id"):
            out[k] = "***"
        else:
            out[k] = v
    return out


def _count_msg_tool(body: dict, ingress_protocol: str) -> tuple[int, int]:
    """返回 (msg_count, tool_count)；入 log_db 统计用。"""
    tools = body.get("tools") or []
    tool_count = len(tools) if isinstance(tools, list) else 0

    if ingress_protocol == "chat":
        msgs = body.get("messages") or []
        return (len(msgs) if isinstance(msgs, list) else 0), tool_count

    # responses
    inp = body.get("input")
    if isinstance(inp, list):
        return len(inp), tool_count
    if inp is None:
        return 0, tool_count
    # string input：一条
    return 1, tool_count


def _normalize_model_context_controls(
    body: dict,
    ingress_line: str,
    *,
    downstream_betas: list[str] | None = None,
) -> str:
    """Normalize model mapping plus explicit Max Context signals for OpenAI ingress."""
    original_model = body.get("model")
    model_mapping.apply_mapping(body, ingress_line)
    stripped_model = strip_context_1m_model_marker(body.get("model"))
    if stripped_model != body.get("model"):
        body["model"] = stripped_model
        model_mapping.apply_mapping(body, ingress_line)
    model = str(body.get("model") or "").strip()
    body["_client_visible_model"] = model
    body[PARROT_DOWNSTREAM_BETAS_KEY] = list(downstream_betas or [])
    if isinstance(original_model, str) and original_model.strip():
        body[PARROT_ORIGINAL_MODEL_KEY] = original_model.strip()
    body[PARROT_WANTS_CONTEXT_1M_KEY] = request_context_1m_override(
        body,
        downstream_betas=downstream_betas,
        original_model=original_model,
        resolved_model=model,
    )
    return model


def _has_xai_oauth_candidate(model: str | None) -> bool:
    """Whether the current model can be served by an enabled xAI OAuth channel."""
    if not model:
        return False
    for ch in registry.all_channels():
        if not getattr(ch, "enabled", False):
            continue
        if getattr(ch, "disabled_reason", None):
            continue
        if getattr(ch, "type", "") != "oauth" or getattr(ch, "provider", "") != "xai":
            continue
        try:
            if model_registry_runtime.serves(ch, model) is not None:
                return True
        except Exception:
            continue
    return False


def _openai_family_models_sorted(cfg: dict) -> list[str]:
    """/v1/models 之外，仅给 no_channels 告警文案用（简化描述）。"""
    # 占位：这里给一个空实现，以免引入多余依赖
    return []


def _store_enabled() -> bool:
    cfg = config.get()
    return bool(((cfg.get("openai") or {}).get("store") or {}).get("enabled", True))


def _auto_prompt_cache_cfg() -> dict:
    cfg = config.get()
    return ((cfg.get("openai") or {}).get("autoPromptCacheKey") or {})


def _auto_prompt_cache_enabled() -> bool:
    auto = _auto_prompt_cache_cfg()
    return bool(auto.get("enabled", True))


def _auto_prompt_cache_prefix() -> str:
    auto = _auto_prompt_cache_cfg()
    return str(auto.get("prefix") or "parrot:auto:v1").strip() or "parrot:auto:v1"


def _new_auto_prompt_cache_key() -> str:
    # 随机兜底：仅在无法构造稳定会话 anchor 时使用。
    return f"{_auto_prompt_cache_prefix()}:{secrets.token_hex(16)}"


def _canon_anchor_value(value: Any) -> Any:
    """为稳定 prompt_cache_key anchor 做轻量归一化。

    保留会话开头的稳定内容，但只参与 hash，不把原文放进 key。
    """
    if isinstance(value, dict):
        return {str(k): _canon_anchor_value(value[k]) for k in sorted(value.keys(), key=str)}
    if isinstance(value, list):
        return [_canon_anchor_value(v) for v in value]
    return value


def _chat_anchor_messages(messages: Any) -> list[Any]:
    """取 chat 稳定 anchor。

    不能只取 system/developer + 第一条 user：OpenClaw 这类客户端的
    bootstrap user 可能在所有新会话里完全相同，会把不同会话锁到同一个
    prompt_cache_key。这里要求至少两条 user message，再取开头连续
    system/developer + 前两条 user；不足两条 user 时返回空，让调用方走
    随机 key + fingerprint 亲和链。
    """
    if not isinstance(messages, list):
        return []
    prefix: list[Any] = []
    users: list[Any] = []
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        role = msg.get("role")
        if not users and role in ("system", "developer"):
            prefix.append(msg)
            continue
        if role == "user":
            users.append(msg)
            if len(users) >= 2:
                break
    if len(users) < 2:
        return []
    return prefix + users[:2]


def _responses_input_anchor_items(items: Any) -> list[Any]:
    """取 responses input 内的稳定 anchor。

    真实 OpenClaw/Codex 请求常把 system 放在 input[0]，而不是顶层
    instructions。这里和 chat 入口对齐：开头连续 system/developer + 前两条
    user；不足两条 user 时返回空，避免固定 bootstrap 首条 user 跨会话锁死。
    """
    if not isinstance(items, list):
        return []
    prefix: list[Any] = []
    users: list[Any] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        role = item.get("role")
        typ = item.get("type")
        is_message = (typ in (None, "message")) and role is not None
        if not users and is_message and role in ("system", "developer"):
            prefix.append(item)
            continue
        if is_message and role == "user":
            users.append(item)
            if len(users) >= 2:
                break
    if len(users) < 2:
        return []
    return prefix + users[:2]


def _responses_anchor_items(body: dict) -> list[Any]:
    """取 responses 稳定 anchor：instructions + input 开头 system/developer + 前两条 user。

    同 chat 一样，至少需要两条 user message 才启用稳定 key，避免固定
    bootstrap 首条 user 导致跨会话锁定。
    """
    items = resolve_current_input_items(body)
    input_anchors = _responses_input_anchor_items(items)
    if not input_anchors:
        return []
    anchors: list[Any] = []
    if body.get("instructions"):
        anchors.append({"instructions": body.get("instructions")})
    anchors.extend(input_anchors)
    return anchors


def _stable_prompt_cache_key(
    body: dict,
    *,
    api_key_name: str,
    client_ip: str,
    model: str,
    ingress_protocol: str,
) -> str | None:
    """基于会话 anchor 生成稳定 prompt_cache_key。

    用于 fingerprint 亲和链未命中时的 fallback，避免同一长会话中途因为
    临时 fp miss 生成新随机 key，进而打断 OpenAI prompt cache/session_id。
    """
    anchors: list[Any] = []
    if ingress_protocol == "chat":
        anchors = _chat_anchor_messages(body.get("messages") or [])
    elif ingress_protocol == "responses":
        anchors = _responses_anchor_items(body)

    anchors = [a for a in anchors if a]
    if not anchors:
        return None

    material = {
        "v": 1,
        "api_key_name": api_key_name or "",
        "client_ip": client_ip or "",
        "model": model or "",
        "ingress_protocol": ingress_protocol or "",
        "anchors": _canon_anchor_value(anchors),
    }
    raw = json.dumps(material, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]
    return f"{_auto_prompt_cache_prefix()}:stable:{digest}"


def _effective_claude_code_stable_identity(
    claude_code_session_id: str | None,
    claude_code_agent_id: str | None,
) -> tuple[str, str]:
    """选择 Claude Code 稳定链身份；孤立 agent ID 不创建 Claude 会话链。"""
    session_id = str(claude_code_session_id or "").strip()
    if not session_id:
        return "", ""
    agent_id = str(claude_code_agent_id or "").strip()
    if agent_id:
        return "claude-code-agent-id", agent_id
    return "claude-code-session-id", session_id


def _claude_code_identity_prompt_cache_key(
    claude_code_session_id: str | None,
    claude_code_agent_id: str | None = None,
    *,
    api_key_name: str,
    client_ip: str,
    model: str,
    ingress_protocol: str,
) -> str | None:
    """从 Claude Code effective identity 派生稳定的 prompt cache key。

    父 session 存在且 agent ID 非空时仅使用裸 agent ID；否则沿用父 session。
    原始 header 不进入 PCK 或上游 payload；同时沿用 stable anchor 的调用方
    隔离维度，避免不同 Key/IP/模型/入口共用缓存路由。Claude identity 优先于
    内容派生的 stable anchor，避免同一 Claude Code 链中途换 key。
    """
    identity_kind, identity = _effective_claude_code_stable_identity(
        claude_code_session_id, claude_code_agent_id,
    )
    if not identity:
        return None
    material = {
        "v": 1,
        "api_key_name": api_key_name or "",
        "client_ip": client_ip or "",
        "model": model or "",
        "ingress_protocol": ingress_protocol or "",
    }
    if identity_kind == "claude-code-agent-id":
        material["claude_code_agent_id"] = identity
        identity_label = "claude-agent"
    else:
        # 保持无 agent 请求既有的 hash 材料和 key 命名完全不变。
        material["claude_code_session_id"] = identity
        identity_label = "claude-session"
    raw = json.dumps(material, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]
    return f"{_auto_prompt_cache_prefix()}:{identity_label}:{digest}"


def _maybe_apply_auto_prompt_cache_key(
    body: dict,
    *,
    fp_query: str | None,
    api_key_name: str = "",
    client_ip: str = "",
    model: str = "",
    ingress_protocol: str = "chat",
    claude_code_session_id: str | None = None,
    claude_code_agent_id: str | None = None,
) -> str | None:
    """OpenAI 协议专用：下游未传 prompt_cache_key 时自动补一个。

    优先级：下游显式值 → fingerprint 亲和链值 → Claude Code identity key →
    稳定 anchor key → 随机兜底。成功响应后由 failover 把最终 key 绑定到
    fp_write。Claude Code 的 effective identity 必须先于内容 anchor，避免第二条
    user/tool 回灌出现后在同一稳定链中切换 prompt_cache_key。
    """
    if not isinstance(body, dict):
        return None
    existing = str(body.get("prompt_cache_key") or "").strip()
    if existing:
        return existing
    if not _auto_prompt_cache_enabled():
        return None

    key: str | None = None
    if fp_query:
        try:
            entry = affinity.get(fp_query)
        except Exception:
            entry = None
        if isinstance(entry, dict):
            val = str(entry.get("prompt_cache_key") or "").strip()
            if val:
                key = val
    if not key:
        key = _claude_code_identity_prompt_cache_key(
            claude_code_session_id,
            claude_code_agent_id,
            api_key_name=api_key_name,
            client_ip=client_ip,
            model=model,
            ingress_protocol=ingress_protocol,
        )
    if not key:
        key = _stable_prompt_cache_key(
            body,
            api_key_name=api_key_name,
            client_ip=client_ip,
            model=model,
            ingress_protocol=ingress_protocol,
        )
    if not key:
        key = _new_auto_prompt_cache_key()
    body["prompt_cache_key"] = key
    internal = body.setdefault("_internal_injected_fields", [])
    if isinstance(internal, list) and "prompt_cache_key" not in internal:
        internal.append("prompt_cache_key")
    return key


def _openai_http_affinity_keys(
    headers: Any,
    body: dict,
    *,
    api_key_name: str,
    client_ip: str,
    model: str,
    ingress_protocol: str,
) -> tuple[str | None, str | None]:
    """Return ``(effective, legacy_transcript)`` OpenAI affinity keys.

    A stable ``session-id`` header wins over a client-explicit
    ``prompt_cache_key``, followed by Claude Code's effective identity.  A child
    agent ID replaces its parent session ID only when both headers exist.  When no
    stable identity exists the historical transcript fingerprint remains authoritative.
    Stable identifiers are hashed with the API-key tenant/protocol/model boundary
    before they are used as affinity keys.
    """
    if ingress_protocol == "chat":
        legacy = fingerprint.fingerprint_query_chat(
            api_key_name or "", client_ip, body.get("messages") or [],
        )
    else:
        legacy = fingerprint.fingerprint_query_responses(
            api_key_name or "", client_ip, resolve_current_input_items(body),
        )

    session_id = str(headers.get("session-id") or "").strip()
    claude_code_session_id = str(
        headers.get("x-claude-code-session-id") or ""
    ).strip()
    claude_code_agent_id = str(
        headers.get("x-claude-code-agent-id") or ""
    ).strip()
    claude_identity_kind, claude_identity = _effective_claude_code_stable_identity(
        claude_code_session_id, claude_code_agent_id,
    )
    explicit_pck = ""
    client_fields = body.get("_client_body_fields")
    if (
        (isinstance(client_fields, list) and "prompt_cache_key" in client_fields)
        or (client_fields is None and "prompt_cache_key" in body)
    ):
        explicit_pck = str(body.get("prompt_cache_key") or "").strip()

    if session_id:
        stable_kind, stable_value = "session-id", session_id
    elif explicit_pck:
        stable_kind, stable_value = "prompt_cache_key", explicit_pck
    elif claude_identity:
        stable_kind, stable_value = claude_identity_kind, claude_identity
    else:
        stable_kind, stable_value = "", ""
    stable = fingerprint.stable_openai_affinity_key(
        api_key_name or "", ingress_protocol, model, stable_kind, stable_value,
    ) if stable_value else None
    return stable or legacy, legacy


def _bridge_legacy_openai_affinity(
    stable_fp_query: str | None,
    legacy_fp_query: str | None,
    *,
    prompt_cache_key: str | None = None,
    requested_model: str | None = None,
) -> bool:
    """Bind an unbound stable key from this request's exact legacy transcript.

    Client-level soft affinity is deliberately not consulted: it is useful for
    cache locality but is not proof of encrypted-content ownership.
    """
    if not stable_fp_query or stable_fp_query == legacy_fp_query:
        return False
    if affinity.get(stable_fp_query) is not None:
        return False
    legacy = affinity.get(legacy_fp_query) if legacy_fp_query else None
    if not isinstance(legacy, dict):
        return False
    channel_key = str(legacy.get("channel_key") or "")
    bound_model = str(legacy.get("model") or "")
    if not channel_key or not bound_model:
        return False
    if requested_model:
        bound_channel = registry.get_channel(channel_key)
        try:
            resolved = model_registry_runtime.serves(bound_channel, requested_model) if bound_channel else None
        except Exception:
            resolved = None
        if resolved != bound_model:
            return False
    explicit_pck = str(prompt_cache_key or "").strip()
    affinity.upsert(
        stable_fp_query,
        channel_key,
        bound_model,
        prompt_cache_key=(explicit_pck or legacy.get("prompt_cache_key")),
    )
    return True


# ─── 主入口 ───────────────────────────────────────────────────────

async def handle(request: Request, *, ingress_protocol: str) -> Response:
    if ingress_protocol not in ("chat", "responses"):
        return errors.json_error_openai(
            500, errors.ErrTypeOpenAI.SERVER,
            f"invalid ingress_protocol: {ingress_protocol}",
        )

    start_time = time.time()
    start_monotonic = time.monotonic()
    request_id = str(uuid.uuid4())
    client_ip = get_client_ip(request)

    # 1. auth
    key_name, allowed_models, err = auth.validate(request.headers)
    if err:
        return errors.json_error_openai(
            401, errors.ErrTypeOpenAI.AUTH, err, headers=errors.NO_RETRY_HEADERS,
        )

    # 2. body
    try:
        raw = await request_body.read_decoded_request_body(request)
    except request_body.RequestBodyDecodeError as exc:
        return errors.json_error_openai(
            exc.status,
            errors.ErrTypeOpenAI.INVALID_REQUEST,
            exc.message,
            code=exc.code,
            headers=errors.NO_RETRY_HEADERS,
        )
    try:
        body = json_bytes.loads_utf8(raw) if raw else {}
    except Exception as exc:
        return errors.json_error_openai(
            400, errors.ErrTypeOpenAI.INVALID_REQUEST, f"invalid json: {exc}",
            headers=errors.NO_RETRY_HEADERS,
        )
    if not isinstance(body, dict):
        return errors.json_error_openai(
            400, errors.ErrTypeOpenAI.INVALID_REQUEST, "request body must be a JSON object",
            headers=errors.NO_RETRY_HEADERS,
        )
    try:
        body["model"] = model_validation.require_explicit_model(body)
    except model_validation.ExplicitModelError as exc:
        return errors.json_error_openai(
            400, errors.ErrTypeOpenAI.INVALID_REQUEST, exc.message, param=exc.param,
            headers=errors.NO_RETRY_HEADERS,
        )
    if ingress_protocol == "chat":
        from ..providers.workbuddy_replay import capture_chat_fields
        capture_chat_fields(body)
        normalize_chat_reasoning_alias(body)

    # Preserve the original client-provided field set before Parrot mutates the
    # body (mapping, internal _api_key_name, auto prompt_cache_key, ...).
    # Cross-protocol guards use this to reject user-explicit fields that have no
    # safe equivalent while allowing internal compatibility hints.
    body["_client_body_fields"] = sorted(str(k) for k in body.keys() if isinstance(k, str))

    # 2.1 模型映射：
    #     - body.model 已要求下游显式提供
    #     - body.model 命中别名 → 改写成真实名（只解一层）
    #     - `[1m]` / `~1000000` 等显式 Max Context marker 在映射前后归一
    #     后续白名单/调度/channel 全按 canonical 名走，1M 意图单独保存。
    #     ingress_protocol 这里是 "chat"/"responses"，需要转成配置里的
    #     完整 ingress line 名。
    _ingress_line = (
        "openai-chat" if ingress_protocol == "chat" else "openai-responses"
    )
    downstream_betas = parse_beta_header(request.headers.get("anthropic-beta"))
    requested_model = body["model"]
    model = _normalize_model_context_controls(
        body, _ingress_line, downstream_betas=downstream_betas,
    )

    from .. import api_key_policy
    denial = api_key_policy.check(key_name, requested_model, _ingress_line, effective=model)
    if denial is not None:
        return denial.http_response(_ingress_line)

    # 3. model 白名单
    if not model:
        return errors.json_error_openai(
            400, errors.ErrTypeOpenAI.INVALID_REQUEST, "model is required",
            headers=errors.NO_RETRY_HEADERS,
        )
    if allowed_models and not model_registry_runtime.permits(allowed_models, model):
        return errors.json_error_openai(
            403, errors.ErrTypeOpenAI.PERMISSION,
            f"model '{model}' is not allowed for this API key "
            f"(allowed: {', '.join(allowed_models) or 'none'})",
            headers=errors.NO_RETRY_HEADERS,
        )

    # 4. CapabilityGuard
    try:
        if ingress_protocol == "chat":
            guard_chat_ingress(body)
        else:
            guard_responses_ingress(body, store_enabled=_store_enabled())
    except GuardError as ge:
        return errors.json_error_openai(
            ge.status, ge.err_type, ge.message, param=ge.param,
            headers=errors.NO_RETRY_HEADERS if errors.is_non_retryable_http_status(ge.status) else None,
        )

    from .. import search_tool_policy
    body.pop(search_tool_policy.ROUND_KEY, None)
    body.pop("_parrot_search_original_tools", None)
    try:
        search_tool_policy.validate(body)
    except GuardError as ge:
        return errors.json_error_openai(
            ge.status, ge.err_type, ge.message, param=ge.param,
            headers=errors.NO_RETRY_HEADERS if errors.is_non_retryable_http_status(ge.status) else None,
        )

    body = search_tool_policy.restore_replay(body, ingress_protocol, key_name)

    # OpenAI 默认非流式（与 anthropic 默认流式相反）
    is_stream = bool(body.get("stream", False))
    msg_count, tool_count = _count_msg_tool(body, ingress_protocol)

    # 传递 api_key_name 给 OpenAIApiChannel.build_upstream_request（通过 body 内嵌字段）。
    # 下划线前缀 + 不在 CHAT/RESPONSES_REQ_ALLOWED 白名单里 → filter_*_passthrough 不会转发给上游。
    body["_api_key_name"] = key_name or ""
    from ..oauth.zhipu.request_context import capture_headers as capture_zcode_headers
    capture_zcode_headers(body, request.headers)
    from ..providers.workbuddy_context import capture_headers as capture_workbuddy_headers
    capture_workbuddy_headers(body, request.headers)
    capture_cc_headers(body, request.headers)
    claude_session_id = str(
        request.headers.get("x-claude-code-session-id") or ""
    ).strip()
    if claude_session_id:
        body[PARROT_CC_SESSION_ID_KEY] = claude_session_id

    # 5. fingerprint_query（会话亲和）。稳定 session-id header 优先，其次
    # 下游显式 prompt_cache_key、Claude Code effective identity；没有稳定标识时
    # 保持旧 transcript fingerprint。
    fp_query, legacy_fp_query = _openai_http_affinity_keys(
        request.headers,
        body,
        api_key_name=key_name or "",
        client_ip=client_ip,
        model=model,
        ingress_protocol=ingress_protocol,
    )
    _bridge_legacy_openai_affinity(
        fp_query,
        legacy_fp_query,
        prompt_cache_key=(
            str(body.get("prompt_cache_key") or "").strip()
            if "prompt_cache_key" in (body.get("_client_body_fields") or [])
            else None
        ),
        requested_model=model,
    )

    # 5.1 OpenAI 专用 prompt cache 路由 hint：下游没传时基于亲和链自动补。
    #     Anthropic/其他协议不走本 handler，不受影响。
    _maybe_apply_auto_prompt_cache_key(
        body,
        fp_query=fp_query,
        api_key_name=key_name or "",
        client_ip=client_ip,
        model=model,
        ingress_protocol=ingress_protocol,
        claude_code_session_id=request.headers.get("x-claude-code-session-id"),
        claude_code_agent_id=request.headers.get("x-claude-code-agent-id"),
    )

    reasoning_effort = log_db.extract_reasoning_effort(body, ingress_protocol)
    req_headers = _sanitize_headers(dict(request.headers))
    fast_mode = log_db.extract_fast_mode(body, ingress_protocol, req_headers)
    log_body = {k: v for k, v in body.items() if not (isinstance(k, str) and k.startswith("_"))}

    async def insert_pending():
        await asyncio.to_thread(
            log_db.insert_pending,
            request_id, client_ip, key_name, model, is_stream, msg_count, tool_count,
            req_headers, log_body, fingerprint=fp_query,
            ingress_protocol=ingress_protocol,
            reasoning_effort=reasoning_effort,
            fast_mode=fast_mode,
        )

    # 6. 调度（ingress_protocol 决定家族过滤；fp_query 决定亲和命中）
    try:
        result = scheduler.schedule(
            body, api_key_name=key_name or "", client_ip=client_ip,
            ingress_protocol=ingress_protocol, fp_query=fp_query,
        )
        model_never_supported = _model_never_supported(model) if not result and not result.guard_error else False
        skip_log = scheduler.skip_no_route_log(model, result, model_never_supported=model_never_supported)
    except Exception:
        await insert_pending()
        raise

    # 7. pending 日志；内部 metadata 不写入正文。
    if not skip_log:
        await insert_pending()
    if result.affinity_hit:
        await asyncio.to_thread(log_db.update_pending, request_id, affinity_hit=1)

    if not result:
        guard_msg = getattr(result, "guard_error", None)
        if guard_msg:
            msg = f"Request cannot be safely routed: {guard_msg}"
            await asyncio.to_thread(
                log_db.finish_error, request_id, msg, 0,
                http_status=400, affinity_hit=(1 if result.affinity_hit else 0),
                total_ms=int((time.monotonic() - start_monotonic) * 1000),
            )
            return errors.json_error_openai(
                400, errors.ErrTypeOpenAI.INVALID_REQUEST, msg,
                headers=errors.NO_RETRY_HEADERS,
            )

        msg = f"No available upstream channels for model: {model} (ingress={ingress_protocol})"
        exclusion_summary = result.exclusion_summary()
        print(
            f"[scheduler] no channels ingress={ingress_protocol} model={model}: "
            f"{exclusion_summary}"
        )
        ruled = error_rules.unavailable_response(result.exclusions, model)
        if ruled is not None:
            # Every candidate is paused and an error rule says what to answer meanwhile.
            if not skip_log:
                await asyncio.to_thread(
                    log_db.finish_error, request_id, ruled["message"], 0,
                    http_status=ruled["status"], affinity_hit=(1 if result.affinity_hit else 0),
                    total_ms=int((time.monotonic() - start_monotonic) * 1000),
                )
            return errors.json_error_openai(
                ruled["status"], protocol_errors.legacy_openai_error_type_for_http_status(ruled["status"]),
                ruled["message"], headers=error_rules.response_headers(ruled),
            )
        # Resolve once so the log and downstream response describe the same error.
        err_type = errors.ErrTypeOpenAI.NOT_FOUND if model_never_supported \
            else errors.ErrTypeOpenAI.SERVER
        status = 404 if err_type == errors.ErrTypeOpenAI.NOT_FOUND else 503
        if not skip_log:
            await asyncio.to_thread(
                log_db.finish_error, request_id, msg, 0,
                http_status=status, affinity_hit=(1 if result.affinity_hit else 0),
                total_ms=int((time.monotonic() - start_monotonic) * 1000),
            )
        # 节流告警
        ek = notifier.escape_html
        notifications.routing_unavailable(ingress=ingress_protocol, model=model, exclusions=result.exclusions, api_key_name=key_name, request_id="" if skip_log else request_id)
        return errors.json_error_openai(
            status, err_type, msg,
            headers=errors.NO_RETRY_HEADERS if errors.is_non_retryable_http_status(status) else None,
        )

    ts = time.strftime("%H:%M:%S", time.localtime(start_time))
    _first_list = result.candidates or result.saturated
    chosen = _first_list[0][0].key if _first_list else "?"
    sat_note = " queued" if (not result.candidates and result.saturated) else ""
    print(f"[{ts}] {client_ip} {key_name} → {ingress_protocol}:{model} "
          f"(msgs={msg_count}, tools={tool_count}) "
          f"{'★' if result.affinity_hit else ''}first={chosen}{sat_note}")

    # 7.5 翻译层
    body = await translation.translate_body(body, ingress_protocol=ingress_protocol, route=result)

    # 7. failover
    async def invoke_failover():
        try:
            return await failover.run_failover(
                result, body, request_id, key_name or "", client_ip,
                is_stream=is_stream, start_time=start_time,
                ingress_protocol=ingress_protocol,
                start_monotonic=start_monotonic,
            )
        except Exception as exc:
            traceback.print_exc()
            total_ms = int((time.monotonic() - start_monotonic) * 1000)
            await asyncio.to_thread(
                log_db.finish_error, request_id, f"unexpected: {exc}", 0,
                http_status=500, total_ms=total_ms,
                affinity_hit=(1 if result.affinity_hit else 0),
            )
            return errors.json_error_openai(
                500, errors.ErrTypeOpenAI.SERVER, f"internal: {exc}",
            )

    if ingress_protocol == "responses" and is_stream and any(
        getattr(channel, "protocol", "anthropic") == "anthropic"
        for channel, _model in list(result.candidates) + list(result.saturated)
    ):
        return await run_with_keepalive(invoke_failover)
    return await invoke_failover()


def _model_never_supported(model: str) -> bool:
    """model 在任何渠道（含禁用）中都不存在 → True。

    与 server._model_never_supported 等价，但独立一份以免 server 导入 openai
    形成循环依赖。任一实现改动应同步。
    """
    for ch in registry.all_channels():
        if model_registry_runtime.serves(ch, model):
            return False
    return True
