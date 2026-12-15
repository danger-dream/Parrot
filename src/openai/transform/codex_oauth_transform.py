"""OAuth→Codex 上游请求体强制改造。

调用位置：
  `OpenAIOAuthChannel.build_upstream_request` 里，输入已经是 Responses API
  shape（责任方：同协议 passthrough 过 provider adapter target allowlist；
  或跨协议先过 chat_to_responses.translate_request）。本模块负责把它打成
  ChatGPT internal codex 端点 (`/backend-api/codex/responses`) 能接受的样子：

  - `store=false` 强制（OAuth 上游对 store=true 报 400）
  - `stream=true` 强制（OAuth 上游仅支持流式 SSE）
  - 输出限制/采样/缓存参数按版本化 profile 显式 passthrough/map/strip：
    unsupported 剥掉，不 400；缺失策略仍 fail closed。其余固定不支持字段
    （user / metadata / safety_identifier）继续剥除
  - 模型名：**直接透传 resolved_model**（不做任何别名映射）。
    账号层 `supports_model` 已经用账号 `models`（成功同步目录/LKG） 做了白名单
    校验，进到这里的都是合法模型名；上游无论叫 gpt-5.1 / gpt-5.5 / 下个月出的
    gpt-5.6，都原样发出去。需要特殊 wire shape 的新家族在本 transform 中按
    官方 Codex 模型元数据做最小兼容。
  - `instructions` 空 → 仅注入调用方按账户目录/profile 解析出的模型指令
  - legacy `functions` / `function_call` → `tools` / `tool_choice`
  - `input` 是字符串 → 包成 [{type:"message", role:"user", content:<str>}]
  - `input[]` 开头的 role=system 消息提取到 `instructions`；中途 system
    原位转为 developer（上游 input 不接受 system role）

工具调用续链会过滤 store=false 上游无法解析的 reasoning/item_reference/id，
并规范化 tool_choice；call_id 是官方协议的不透明关联键，始终原样保留，
避免 ChatGPT internal Codex endpoint 把本地响应 ID 当成持久化引用去查。

历史：早期版本（v0.4.x ~ v0.5.x）维护过一张 _CODEX_MODEL_MAP 翻译表，
把各种别名（gpt-5 / gpt-5-codex / gpt-5.3-xhigh 等）映射到上游规范名，
并带了"未识别名字 → 降级成 gpt-5.1"的兜底。v0.6.x 起移除：
  1) Parrot 的 channel 层已经用账号 `models`（成功同步目录/LKG） 做了白名单，
     进到 transform 的模型名本就是合法的；再翻译纯属画蛇添足。
  2) 兜底降级坑惨——新模型（如 gpt-5.5）未登记就被降成 gpt-5.1，
     导致所有账号都被上游拒绝（gpt-5.1 早就下架）。
移除 commit：见 git log；想回溯旧映射表完整内容也可以去 git history 里查。
"""

from __future__ import annotations

import json
import uuid
from typing import Any

from ...protocols.audio import AUDIO_MIME_ALIASES, canonical_audio_mime
from ..codex_constants import codex_model_uses_responses_lite
from .guard import GuardError

# 上游 codex endpoint 不认识、必须剥掉的 Responses API 字段。
_STRIP_FIELDS_FOR_CODEX = (
    # ChatGPT internal Codex endpoint 不接受这些 Responses API 通用字段
    "user",
    "metadata",
    "safety_identifier",
    # `background=false` is semantically equivalent to the Codex synchronous
    # stream path; `background=true` is rejected before this transform.
    "background",
    # OAuth Codex HTTP/SSE 强制 store=false，不能把 Responses 持久化引用直传
    # 给上游。原生 Responses WebSocket v2 例外：官方协议用它续接同一条 WS。
    "previous_response_id",
)

_CODEX_TRANSPORT_HTTP = "http"
_CODEX_TRANSPORT_WEBSOCKET = "websocket"
_CODEX_TRANSPORTS = frozenset({_CODEX_TRANSPORT_HTTP, _CODEX_TRANSPORT_WEBSOCKET})


def _is_empty_str(value: Any) -> bool:
    if value is None:
        return True
    if not isinstance(value, str):
        return True
    return value.strip() == ""


def _content_to_plain_text(content: Any) -> str:
    """把 Responses API 消息 content（可能是 str / [parts]）拍扁成纯文本。"""
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    parts: list[str] = []
    for p in content:
        if isinstance(p, dict):
            # Responses content parts 常见：input_text / output_text / text
            for key in ("text", "input_text", "output_text"):
                v = p.get(key)
                if isinstance(v, str) and v:
                    parts.append(v)
                    break
        elif isinstance(p, str):
            parts.append(p)
    return "\n".join(parts)


def _extract_system_messages(body: dict) -> str | None:
    """只将开头连续的 system 消息提到 instructions。

    Codex input 不接受 system role；中途指令转为原位 developer，避免
    动态预算等历史内容改变前置提示。
    """
    items = body.get("input")
    if not isinstance(items, list):
        return None
    keep: list[Any] = []
    sys_texts: list[str] = []
    leading = True
    for it in items:
        if (isinstance(it, dict) and it.get("type") in (None, "message")
                and it.get("role") == "system"):
            if leading:
                txt = _content_to_plain_text(it.get("content", ""))
                if txt:
                    sys_texts.append(txt)
            else:
                keep.append({**it, "role": "developer"})
            continue
        leading = False
        keep.append(it)
    body["input"] = keep
    return "\n\n".join(sys_texts) if sys_texts else None


def _convert_legacy_tools(body: dict) -> bool:
    """chat completion legacy `functions` / `function_call` → `tools` / `tool_choice`。

    返回是否动过 body。
    """
    modified = False
    if "functions" in body and isinstance(body["functions"], list):
        body["tools"] = [
            {"type": "function", "function": f} for f in body["functions"]
        ]
        del body["functions"]
        modified = True
    if "function_call" in body:
        fc = body["function_call"]
        if isinstance(fc, str):
            body["tool_choice"] = fc  # "auto" / "none"
            modified = True
        elif isinstance(fc, dict):
            name = fc.get("name")
            if isinstance(name, str) and name.strip():
                body["tool_choice"] = {
                    "type": "function",
                    "function": {"name": name.strip()},
                }
                modified = True
        del body["function_call"]
    return modified


def _coerce_input_to_list(body: dict) -> bool:
    """input 是字符串 → 包成 [{type:"message", role:"user", content:<str>}]。

    Codex endpoint 的 input 必须是数组。返回是否动过 body。
    """
    v = body.get("input")
    if isinstance(v, str):
        if v.strip():
            body["input"] = [{
                "type": "message",
                "role": "user",
                "content": v,
            }]
        else:
            body["input"] = []
        return True
    return False


def _normalize_codex_tools(body: dict) -> bool:
    """把 chat-style `{type:"function", function:{name,...}}` 拍平为 Responses-style
    `{type:"function", name, parameters, ...}`（顶层字段）。

    Codex endpoint 使用 Responses API 工具结构，定义必须是顶层
    name/parameters；若收到
    ChatCompletions 历史格式会 400。本函数在 transform 末尾统一做一次，不管
    下游走哪条 ingress 都兜底。

    返回是否动过 body。副作用：丢弃既没有顶层 name、也没有合法 function
    对象的无效 function tool。
    """
    raw_tools = body.get("tools")
    if not isinstance(raw_tools, list):
        return False

    modified = False
    valid: list = []
    for tool in raw_tools:
        if not isinstance(tool, dict):
            # 非 dict 的工具保留（不是我们要处理的）
            valid.append(tool)
            continue
        ttype = str(tool.get("type") or "").strip()
        if ttype != "function":
            valid.append(tool)
            continue
        # 已是 Responses-style（顶层有 name）→ 原样保留
        top_name = tool.get("name")
        if isinstance(top_name, str) and top_name.strip():
            valid.append(tool)
            continue
        # ChatCompletions-style：{type:"function", function:{name, parameters, ...}}
        function_obj = tool.get("function")
        if not isinstance(function_obj, dict):
            # 既无顶层 name 又无 function 对象，无法表达有效工具，直接丢弃。
            modified = True
            continue
        # 把 function.* 拍平到顶层（不覆盖已有的顶层同名字段）
        for key in ("name", "description", "parameters", "strict"):
            if key in tool:
                continue
            if key in function_obj:
                tool[key] = function_obj[key]
                modified = True
        valid.append(tool)

    if modified:
        body["tools"] = valid
    return modified


def _first_non_empty_string(*values: Any) -> str:
    for value in values:
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _codex_tools_contain_type(raw_tools: Any, tool_type: str) -> bool:
    if not isinstance(raw_tools, list) or not tool_type:
        return False
    for raw in raw_tools:
        if isinstance(raw, dict) and str(raw.get("type") or "").strip() == tool_type:
            return True
    return False


def _codex_tools_contain_function_name(raw_tools: Any, name: str, namespace: str | None = None) -> bool:
    if not isinstance(raw_tools, list) or not name:
        return False
    for raw in raw_tools:
        if not isinstance(raw, dict):
            continue
        if namespace:
            if raw.get("type") == "namespace" and raw.get("name") == namespace:
                if _codex_tools_contain_function_name(raw.get("tools"), name):
                    return True
            continue
        if str(raw.get("type") or "").strip() != "function":
            continue
        tool_name = _first_non_empty_string(raw.get("name"))
        fn = raw.get("function")
        if not tool_name and isinstance(fn, dict):
            tool_name = _first_non_empty_string(fn.get("name"))
        if tool_name == name:
            return True
    return False


def _select_allowed_tools(definitions: list, choice: dict) -> tuple[list, str]:
    """Compile allowed_tools without broadening the set or its calling mode."""
    config = choice.get("allowed_tools") if isinstance(choice.get("allowed_tools"), dict) else choice
    mode = config.get("mode", "auto")
    allowed = config.get("tools")
    if mode not in ("auto", "required") or not isinstance(allowed, list):
        raise ValueError("allowed_tools requires tools[] and mode auto or required")
    matched = set()

    def select(tools, namespace=None):
        selected = []
        for tool in tools:
            if not isinstance(tool, dict):
                continue
            if tool.get("type") == "namespace":
                children = select(tool.get("tools") or [], tool.get("name"))
                if children:
                    selected.append({**tool, "tools": children})
                continue
            hits = []
            mcp_names = []
            whole_mcp_server = False
            for i, ref in enumerate(allowed):
                if not isinstance(ref, dict) or ref.get("type") != tool.get("type"):
                    continue
                if ref.get("namespace") != namespace:
                    continue
                fn = ref.get("function")
                name = ref.get("name") or (fn.get("name") if isinstance(fn, dict) else None)
                if ref.get("type") in ("function", "custom") and (not name or name != tool.get("name")):
                    continue
                if ref.get("type") == "mcp":
                    if not ref.get("server_label") or ref["server_label"] != tool.get("server_label"):
                        continue
                    if name:
                        prior = tool.get("allowed_tools")
                        prior_names = prior.get("tool_names") if isinstance(prior, dict) else prior
                        if isinstance(prior_names, list) and name not in prior_names:
                            continue
                        mcp_names.append(name)
                    else:
                        whole_mcp_server = True
                elif name and name != tool.get("name"):
                    continue
                hits.append(i)
            if hits:
                matched.update(hits)
                if tool.get("type") == "mcp" and mcp_names and not whole_mcp_server:
                    prior = tool.get("allowed_tools")
                    names = list(dict.fromkeys(mcp_names))
                    narrowed = {**prior, "tool_names": names} if isinstance(prior, dict) else names
                    tool = {**tool, "allowed_tools": narrowed}
                selected.append(tool)
        return selected

    selected = select(definitions)
    if len(matched) != len(allowed):
        raise ValueError("allowed_tools references a tool not present in the supplied definitions")
    if mode == "required" and not selected:
        raise ValueError("allowed_tools mode=required needs at least one allowed tool")
    return selected, mode if selected else "none"


def _normalize_codex_tool_choice(body: dict) -> bool:
    """把 tool_choice 规范化成 Codex endpoint 接受的结构。

    function 类型统一为 {type:function, name:<name>}；若指向不存在的工具，
    降级为 "auto"，避免上游 400。
    """
    choice = body.get("tool_choice")
    if not isinstance(choice, dict):
        return False
    choice_type = _first_non_empty_string(choice.get("type"))
    if not choice_type:
        return False
    if choice_type == "allowed_tools":
        try:
            selected, mode = _select_allowed_tools(body.get("tools") or [], choice)
        except ValueError as exc:
            raise GuardError(400, "invalid_request_error", str(exc), param="tool_choice", scope="candidate") from exc
        body["tools"] = selected
        body["tool_choice"] = mode
        return True
    if choice_type == "function":
        fn = choice.get("function")
        name = _first_non_empty_string(choice.get("name"))
        if not name and isinstance(fn, dict):
            name = _first_non_empty_string(fn.get("name"))
        if not name or not _codex_tools_contain_function_name(body.get("tools"), name, choice.get("namespace")):
            body["tool_choice"] = "auto"
            return True
        modified = False
        if choice.get("name") != name:
            choice["name"] = name
            modified = True
        if "function" in choice:
            choice.pop("function", None)
            modified = True
        return modified
    if _codex_tools_contain_type(body.get("tools"), choice_type):
        return False
    body["tool_choice"] = "auto"
    return True


_CODEX_TOOL_CALL_TYPES = {
    "function_call",
    "tool_call",
    "local_shell_call",
    "tool_search_call",
    "custom_tool_call",
    "mcp_tool_call",
    "function_call_output",
    "mcp_tool_call_output",
    "custom_tool_call_output",
    "tool_search_output",
}

_CODEX_TOOL_OUTPUT_TYPES = {
    "function_call_output",
    "mcp_tool_call_output",
    "custom_tool_call_output",
    "tool_search_output",
}

_CODEX_INPUT_ITEM_TYPES_REQUIRING_NAME = {
    "function_call",
    "custom_tool_call",
    "mcp_tool_call",
}


def _is_codex_tool_call_item_type(item_type: str) -> bool:
    return item_type in _CODEX_TOOL_CALL_TYPES


def _is_codex_tool_output_item_type(item_type: str) -> bool:
    return item_type in _CODEX_TOOL_OUTPUT_TYPES


def _codex_input_item_requires_name(item_type: str) -> bool:
    return item_type in _CODEX_INPUT_ITEM_TYPES_REQUIRING_NAME


def _has_tools_signal(body: dict) -> bool:
    tools = body.get("tools")
    return isinstance(tools, list) and len(tools) > 0


def _strip_orphaned_tool_fields(body: dict) -> None:
    """当 tools 为空数组或缺失时，清理 tool_choice 和 parallel_tool_calls。

    某些上游（如 xAI、DeepSeek）在收到 tools=[] + tool_choice="auto" 时会 400。
    Codex CLI 在无工具时不发 tool_choice，这里对齐该行为。
    """
    tools = body.get("tools")
    if isinstance(tools, list) and len(tools) > 0:
        return
    # tools 缺失或为空数组 → 清理孤立的 tool_choice / parallel_tool_calls
    body.pop("tool_choice", None)
    body.pop("parallel_tool_calls", None)
    if isinstance(tools, list) and len(tools) == 0:
        body.pop("tools", None)


def _has_tool_choice_signal(body: dict) -> bool:
    choice = body.get("tool_choice")
    if choice is None:
        return False
    if isinstance(choice, str):
        return choice.strip() not in ("", "auto", "none")
    return isinstance(choice, dict) and bool(choice)


def _needs_tool_continuation(body: dict) -> bool:
    if _first_non_empty_string(body.get("previous_response_id")):
        return True
    if _has_tools_signal(body) or _has_tool_choice_signal(body):
        return True
    inp = body.get("input")
    if not isinstance(inp, list):
        return False
    for item in inp:
        if not isinstance(item, dict):
            continue
        typ = str(item.get("type") or "")
        if _is_codex_tool_call_item_type(typ) or typ == "item_reference":
            return True
    return False


def _normalize_codex_tool_role_messages(input_items: list[Any]) -> tuple[list[Any], bool]:
    """把 role=tool 的 message 规范成 function_call_output。"""
    modified = False
    out: list[Any] = []
    for item in input_items:
        if not isinstance(item, dict):
            out.append(item)
            continue
        role = str(item.get("role") or "").strip()
        if role != "tool":
            out.append(item)
            continue
        call_id = _first_non_empty_string(item.get("call_id"), item.get("tool_call_id"), item.get("id"))
        if not call_id:
            fallback = dict(item)
            fallback["role"] = "user"
            fallback.pop("tool_call_id", None)
            fallback.pop("call_id", None)
            out.append(fallback)
            modified = True
            continue
        normalized = {
            "type": "function_call_output",
            "call_id": call_id,
            "output": _content_to_plain_text(item.get("content", "")),
        }
        name = _first_non_empty_string(item.get("name"), item.get("tool_name"))
        if name:
            normalized["name"] = name
        out.append(normalized)
        modified = True
    return out, modified


def _stringify_codex_content_text(value: Any) -> str:
    if isinstance(value, str):
        return value
    if value is None:
        return ""
    try:
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    except Exception:
        return str(value)


def _canonical_codex_audio_data_url(audio_url: str) -> str:
    text = audio_url.strip()
    if text[:5].lower() != "data:":
        return text
    header, sep, payload = text[5:].partition(",")
    if not sep:
        return text
    mime, semi, rest = header.partition(";")
    canonical = AUDIO_MIME_ALIASES.get(mime.strip().lower())
    if not canonical:
        return text
    return f"data:{canonical}{semi}{rest},{payload}"


def _normalize_codex_audio_part(part: dict[str, Any]) -> tuple[dict[str, Any], bool]:
    """Normalize Chat/Responses input_audio shapes to Codex ``{type, audio_url}``."""
    if part.get("type") != "input_audio":
        return part, False
    audio_url = part.get("audio_url")
    if isinstance(audio_url, str) and audio_url.strip():
        canonical_url = _canonical_codex_audio_data_url(audio_url)
        normalized = {"type": "input_audio", "audio_url": canonical_url}
        return normalized, normalized != part

    nested = part.get("input_audio")
    source = nested if isinstance(nested, dict) else part
    nested_url = source.get("audio_url")
    if isinstance(nested_url, str) and nested_url.strip():
        return {"type": "input_audio", "audio_url": _canonical_codex_audio_data_url(nested_url)}, True

    data = source.get("data")
    if isinstance(data, str) and data.strip():
        raw_data = data.strip()
        if raw_data[:5].lower() == "data:":
            url = _canonical_codex_audio_data_url(raw_data)
        else:
            mime = canonical_audio_mime(source.get("format") or source.get("mime_type") or source.get("mimeType"))
            url = f"data:{mime};base64,{raw_data}"
        return {"type": "input_audio", "audio_url": url}, True

    if part.get("file_id") is not None or (isinstance(nested, dict) and nested.get("file_id") is not None):
        return part, False

    raise GuardError(
        400,
        "invalid_request_error",
        "input_audio requires non-empty audio_url or input_audio.data",
        param="input",
        scope="request",
    )


def _normalize_codex_input_audio(input_items: list[Any]) -> tuple[list[Any], bool]:
    """Normalize input_audio items in messages, tool outputs and top-level input."""
    modified = False
    out: list[Any] = []
    for item in input_items:
        if not isinstance(item, dict):
            out.append(item)
            continue
        if item.get("type") == "input_audio":
            norm_item, changed = _normalize_codex_audio_part(item)
            modified = modified or changed
            out.append(norm_item)
            continue
        new_item = item
        item_modified = False
        for field in ("content", "output"):
            parts = item.get(field)
            if not isinstance(parts, list):
                continue
            new_parts = list(parts)
            field_modified = False
            for idx, part in enumerate(parts):
                if isinstance(part, dict) and part.get("type") == "input_audio":
                    norm_part, changed = _normalize_codex_audio_part(part)
                    if changed:
                        new_parts[idx] = norm_part
                        field_modified = True
            if field_modified:
                if not item_modified:
                    new_item = dict(item)
                    item_modified = True
                new_item[field] = new_parts
        if item_modified:
            modified = True
        out.append(new_item)
    return out, modified


def _normalize_codex_message_content_text(input_items: list[Any]) -> tuple[list[Any], bool]:
    """Codex endpoint 要求 content parts 的 text 是字符串。"""
    modified = False
    out: list[Any] = []
    for item in input_items:
        if not isinstance(item, dict) or not isinstance(item.get("content"), list):
            out.append(item)
            continue
        new_item = item
        new_parts = list(item["content"])
        item_modified = False
        for idx, part in enumerate(new_parts):
            if not isinstance(part, dict) or "text" not in part or isinstance(part.get("text"), str):
                continue
            new_part = dict(part)
            new_part["text"] = _stringify_codex_content_text(part.get("text"))
            new_parts[idx] = new_part
            item_modified = True
        if item_modified:
            new_item = dict(item)
            new_item["content"] = new_parts
            modified = True
        out.append(new_item)
    return out, modified


def _filter_codex_input(
    input_items: list[Any],
    *,
    preserve_references: bool,
    preserve_reasoning_ids: bool = False,
) -> list[Any]:
    known_call_ids: set[str] = set()
    for candidate in input_items:
        if not isinstance(candidate, dict):
            continue
        candidate_type = str(candidate.get("type") or "")
        if _is_codex_tool_call_item_type(candidate_type) and not _is_codex_tool_output_item_type(candidate_type):
            for raw_id in (candidate.get("call_id"), candidate.get("id")):
                cid = _first_non_empty_string(raw_id)
                if cid:
                    known_call_ids.add(cid)
        elif candidate_type == "item_reference":
            cid = _first_non_empty_string(candidate.get("id"))
            if cid:
                known_call_ids.add(cid)

    filtered: list[Any] = []
    for item in input_items:
        if not isinstance(item, dict):
            filtered.append(item)
            continue
        typ = str(item.get("type") or "")

        # Fix A（透传快路径）：store=false 下，裸 reasoning / rs_* 持久化引用上游
        # 无法读取，仍丢弃；但带合法 encrypted_content 的 reasoning 块要保留透传——
        # 上游 chatgpt.com 通过 encrypted_content 自解密续接推理链（agent 多步工具
        # 链场景必需）。判据：encrypted_content 为非空字符串。对齐 codex 原版
        # history.rs 只保留带 encrypted_content 的 reasoning 块的过滤逻辑。
        if typ == "reasoning":
            enc = item.get("encrypted_content")
            if not (isinstance(enc, str) and enc.strip()):
                continue
            rs = dict(item)
            # HTTP/SSE store=false 上游不接受持久化 reasoning id / rs_* 引用，
            # 剥掉避免按 ID 查存储而 404。原生 WS v2 则保留官方 frame identity，
            # 供同一连接内 previous_response_id 续接。
            if not preserve_reasoning_ids:
                rs.pop("id", None)
            filtered.append(rs)
            continue

        # Codex compaction is an indivisible owner-bound artifact.  Its id and
        # encrypted_content are both required for replay and must survive even
        # when ordinary server-side item references are disabled (store=false).
        if typ == "compaction":
            filtered.append(dict(item))
            continue

        if typ == "item_reference":
            if not preserve_references:
                continue
            # This is an existing/server item identity, not a call_id.  Responses
            # accepts an opaque string here, so preserve it exactly.
            filtered.append(dict(item))
            continue

        new_item = dict(item)

        if _is_codex_tool_call_item_type(typ):
            call_id = _first_non_empty_string(new_item.get("call_id"))
            item_name = _first_non_empty_string(new_item.get("name"), new_item.get("tool_name"))
            if _is_codex_tool_output_item_type(typ):
                if call_id:
                    # Codex Desktop injects standalone page context (e.g.
                    # codex_apps_open_page) as function_call_output with an fco_*
                    # item id and no preceding function_call.  If an unmated fco_*
                    # id was placed in call_id, strip call_id and keep a name so
                    # upstream accepts it as a standalone named output item.
                    if call_id not in known_call_ids and (
                        call_id.startswith("fco_") or item_name.startswith("codex_apps_")
                    ):
                        new_item.pop("call_id", None)
                        if not item_name:
                            new_item["name"] = "codex_apps_context"
                else:
                    # Do not copy a standalone named/fco_* output item's own id
                    # into call_id; for ordinary unnamed tool outputs (including
                    # multi-turn previous_response_id continuations), backfill
                    # call_id from id.
                    cand_id = _first_non_empty_string(new_item.get("id"))
                    if (
                        cand_id
                        and not cand_id.startswith("fco_")
                        and not item_name.startswith("codex_apps_")
                        and (not item_name or cand_id in known_call_ids)
                    ):
                        new_item["call_id"] = cand_id
                    else:
                        new_item.pop("call_id", None)
            else:
                if not call_id:
                    call_id = _first_non_empty_string(new_item.get("id"))
                    if call_id:
                        new_item["call_id"] = call_id
            # Responses call_id is an opaque correlation key.  In particular,
            # values that don't start with ``fc`` must still link a call to its
            # function_call_output exactly as supplied by the client/provider.
        else:
            new_item.pop("call_id", None)

        if _codex_input_item_requires_name(typ) and not _first_non_empty_string(new_item.get("name")):
            name = _first_non_empty_string(new_item.get("tool_name"))
            fn = new_item.get("function")
            if not name and isinstance(fn, dict):
                name = _first_non_empty_string(fn.get("name"))
            new_item["name"] = name or "tool"

        if not preserve_references:
            new_item.pop("id", None)

        filtered.append(new_item)
    return filtered


def _normalize_codex_input(
    body: dict,
    *,
    preserve_references: bool = False,
) -> bool:
    inp = body.get("input")
    if not isinstance(inp, list):
        return False
    modified = False
    normalized, changed = _normalize_codex_tool_role_messages(inp)
    modified = modified or changed
    normalized, changed = _normalize_codex_input_audio(normalized)
    modified = modified or changed
    normalized, changed = _normalize_codex_message_content_text(normalized)
    modified = modified or changed
    filtered = _filter_codex_input(
        normalized,
        preserve_references=(preserve_references or _needs_tool_continuation(body)),
        preserve_reasoning_ids=preserve_references,
    )
    if filtered != inp:
        modified = True
    body["input"] = filtered
    return modified


def _has_responses_lite_input_prefix(raw_input: Any) -> bool:
    """Return whether input already starts with the official Lite tools prefix."""
    if not isinstance(raw_input, list) or not raw_input:
        return False
    first = raw_input[0]
    return bool(
        isinstance(first, dict)
        and first.get("type") == "additional_tools"
        and first.get("role") == "developer"
    )


def _has_base_instructions_input_prefix(raw_input: Any) -> bool:
    """Return whether input already starts with an official base-instructions item."""
    if not isinstance(raw_input, list) or not raw_input:
        return False
    first = raw_input[0]
    if not isinstance(first, dict):
        return False
    metadata = first.get("internal_chat_message_metadata_passthrough")
    return bool(
        first.get("type") == "message"
        and first.get("role") == "developer"
        and isinstance(metadata, dict)
        and metadata.get("content_item_kinds") == ["model.base_instructions"]
    )


def _has_official_lite_prefix(raw_input: Any) -> bool:
    """Codex 0.169+ omits an empty tools prefix; incremental tools live in history."""
    return (
        _has_responses_lite_input_prefix(raw_input)
        or _has_base_instructions_input_prefix(raw_input)
    )


# Serde declaration order of ResponsesApiRequest / ResponseCreateWsRequest:
# routing fields precede potentially multi-megabyte input.
_CODEX_REQUEST_FIELD_ORDER = (
    "type", "model", "stream", "service_tier", "previous_response_id", "input",
    "tools", "tool_choice", "parallel_tool_calls", "reasoning", "store",
    "stream_options", "include", "prompt_cache_key", "prompt_cache_options",
    "text", "generate", "client_metadata", "access_programs", "request_country",
)


def order_codex_request_fields(body: dict) -> dict:
    """Return the body with official Codex field order; other keys keep theirs."""
    ordered = {key: body[key] for key in _CODEX_REQUEST_FIELD_ORDER if key in body}
    ordered.update((key, value) for key, value in body.items() if key not in ordered)
    return ordered


def _prepare_responses_lite_tool_choice(body: dict, thread_context: str | None) -> None:
    """Compile constrained choices to Lite's string choice + tool definitions.

    A named function becomes the sole available definition with `required`;
    `none` also clears available definitions. Never turn a constraint into auto.
    Incremental WS may inherit definitions for required/none. A named choice
    needs a full request: appending a restricted additional_tools item cannot
    prove that earlier definitions behind previous_response_id were revoked.
    """
    choice = body.get("tool_choice", "auto")
    if choice == "auto":
        return
    items = body.get("input")
    prefixes = [
        item for item in items
        if isinstance(item, dict) and item.get("type") == "additional_tools"
    ] if isinstance(items, list) else []
    definitions = [tool for item in prefixes for tool in (item.get("tools") or [])]
    if not prefixes:
        definitions = body.get("tools") or []
    if choice == "required":
        if not definitions and not body.get("previous_response_id"):
            raise ValueError("Lite tool_choice=required needs available tools")
        return
    if choice == "none":
        if body.get("previous_response_id") and not prefixes:
            # The string constraint disables inherited tools too; no synthetic
            # context update is necessary for a native delta.
            body.pop("tools", None)
            return
        selected = []
    elif isinstance(choice, dict) and choice.get("type") == "allowed_tools":
        if body.get("previous_response_id"):
            raise ValueError("Lite allowed_tools on a WS continuation requires a full request without previous_response_id")
        selected, mode = _select_allowed_tools(definitions, choice)
        body["tool_choice"] = mode
    elif isinstance(choice, dict):
        if body.get("previous_response_id"):
            raise ValueError("Lite named tool_choice on a WS continuation requires a full request without previous_response_id")
        kind = choice.get("type")
        function = choice.get("function")
        name = choice.get("name") or (function.get("name") if isinstance(function, dict) else None)
        namespace = choice.get("namespace")

        def matches(tool: Any) -> bool:
            return bool(isinstance(tool, dict) and tool.get("type") == kind
                        and (kind != "function" or name)
                        and (not name or tool.get("name") == name))

        selected = []
        for tool in definitions:
            if not isinstance(tool, dict):
                continue
            if tool.get("type") == "namespace":
                if namespace and tool.get("name") != namespace:
                    continue
                children = [child for child in tool.get("tools", []) if matches(child)]
                if children:
                    selected.append({**tool, "tools": children})
            elif not namespace and matches(tool):
                selected.append(tool)
        if len(selected) != 1 or kind == "allowed_tools":
            raise ValueError("Lite named tool_choice requires one matching explicit tool definition; resend tools or a full Lite prefix")
        body["tool_choice"] = "required"
    else:
        raise ValueError("Unsupported Lite tool_choice; use auto, none, required or a declared tool")

    body["tools"] = selected
    if prefixes:
        context = str(thread_context or "").strip()
        if not context:
            raise ValueError("Responses Lite tool changes require thread/session context")
        namespace = uuid.uuid5(uuid.NAMESPACE_OID, context)
        tools_json = json.dumps(selected, ensure_ascii=False, separators=(",", ":"))
        tool_id = f"at_{uuid.uuid5(namespace, tools_json)}"
        body["input"] = [({**item, "tools": selected, "id": tool_id}
                          if isinstance(item, dict) and item.get("type") == "additional_tools"
                          else item) for item in items]


def _apply_responses_lite_body(
    body: dict,
    *,
    thread_context: str | None,
    add_input_prefix: bool = True,
    existing_prefix_is_authoritative: bool = False,
    omit_empty_tools: bool = False,
) -> None:
    """Adapt Codex request body to official Responses Lite wire shape.

    Codex models.json marks selected models with ``use_responses_lite=true``.
    The official client moves tools and instructions into developer input items,
    clears top-level instructions/tools, and disables parallel tool calls.

    An existing legal prefix is authoritative on HTTP and WebSocket alike. Native
    incremental WS frames refer to the warmup prefix through ``previous_response_id``;
    ``add_input_prefix=False`` therefore retains their delta input exactly.
    """
    explicit_tools = "tools" in body
    tools = body.pop("tools", None)
    if not isinstance(tools, list):
        tools = []
    # A WS continuation may update tools without resending instructions/history.
    add_input_prefix = add_input_prefix or explicit_tools

    instructions = body.get("instructions")
    _coerce_input_to_list(body)
    existing_input = body.get("input")
    if not isinstance(existing_input, list):
        existing_input = []

    if add_input_prefix and not (
        existing_prefix_is_authoritative
        and _has_official_lite_prefix(existing_input)
    ):
        context = str(thread_context or "").strip()
        if not context:
            raise ValueError(
                "Responses Lite prefix generation requires explicit thread/session context"
            )
        prefix_namespace = uuid.uuid5(uuid.NAMESPACE_OID, context)
        prefix: list[dict[str, Any]] = []
        if tools or not omit_empty_tools:
            tools_json = json.dumps(
                tools, ensure_ascii=False, separators=(",", ":")
            )
            prefix.append({
                "id": f"at_{uuid.uuid5(prefix_namespace, tools_json)}",
                "type": "additional_tools",
                "role": "developer",
                "tools": tools,
            })
        if isinstance(instructions, str) and instructions.strip():
            prefix.append({
                "id": f"msg_{uuid.uuid5(prefix_namespace, instructions)}",
                "type": "message",
                "role": "developer",
                "content": [{"type": "input_text", "text": instructions}],
                "internal_chat_message_metadata_passthrough": {
                    "content_item_kinds": ["model.base_instructions"],
                },
            })
        body["input"] = prefix + existing_input
    else:
        body["input"] = existing_input

    body.pop("instructions", None)
    # Official default is auto; explicit string constraints remain authoritative
    # after definitions move into additional_tools.
    body.setdefault("tool_choice", "auto")
    body["parallel_tool_calls"] = False
    reasoning = body.get("reasoning")
    if not isinstance(reasoning, dict):
        reasoning = {}
    reasoning["context"] = "all_turns"
    body["reasoning"] = reasoning


def _apply_base_instructions_input_prefix(
    body: dict,
    *,
    thread_context: str | None,
    add_input_prefix: bool = True,
    existing_prefix_is_authoritative: bool = False,
) -> None:
    """Move base instructions into a developer input item for standard Responses.

    Matches Codex c9253c4977 (#51156): standard Responses requests drop top-level
    ``instructions`` and prepend the same deterministic ``msg_<uuid5>`` developer
    message used by Responses Lite, while keeping top-level ``tools`` and standard
    ``parallel_tool_calls`` / ``reasoning`` behavior.
    """
    instructions = body.get("instructions")
    _coerce_input_to_list(body)
    existing_input = body.get("input")
    if not isinstance(existing_input, list):
        existing_input = []

    if (
        add_input_prefix
        and not (
            existing_prefix_is_authoritative
            and _has_base_instructions_input_prefix(existing_input)
        )
        and isinstance(instructions, str)
        and instructions.strip()
    ):
        context = str(thread_context or "").strip()
        if not context:
            raise ValueError(
                "Codex base instructions prefix generation requires explicit thread/session context"
            )
        prefix_namespace = uuid.uuid5(uuid.NAMESPACE_OID, context)
        body["input"] = [{
            "id": f"msg_{uuid.uuid5(prefix_namespace, instructions)}",
            "type": "message",
            "role": "developer",
            "content": [{"type": "input_text", "text": instructions}],
            "internal_chat_message_metadata_passthrough": {
                "content_item_kinds": ["model.base_instructions"],
            },
        }, *existing_input]
    else:
        body["input"] = existing_input

    body.pop("instructions", None)


def apply_codex_oauth_transform(
    body: dict,
    *,
    resolved_model: str | None = None,
    session_key: str | None = None,
    base_instructions: str | None = None,
    default_reasoning_effort: str | None = None,
    default_verbosity: str | None = None,
    support_verbosity: bool | None = None,
    supports_reasoning_summary_parameter: bool | None = None,
    supported_reasoning_efforts: tuple[str, ...] | list[str] | None = None,
    multi_agent_reasoning_effort: str | None = None,
    ultra_reasoning_effort_fallback: bool = False,
    persistent_reasoning_effort_disabled: bool = False,
    instructions_in_input: bool = False,
    omit_empty_lite_tools_prefix: bool = False,
    lite_thread_context: str | None = None,
    transport: str = _CODEX_TRANSPORT_HTTP,
    use_responses_lite: bool | None = None,
    request_field_policies: dict[str, str] | None = None,
) -> dict:
    """就地改造 body，返回同一对象。

    参数:
      body: Responses API shape（字符串 input 也容忍；见上）
      resolved_model: 调度层已对齐后的模型名（账号白名单已校验过的合法名字）；
        transform **原样透传**给上游，不做任何别名映射。
      session_key: 历史兼容参数。v0.21.3 起 encrypted_content 只做透明透传，
        不再由 Parrot 维护本地 replay/backfill，因此这里不再使用。
      base_instructions/default_*: 调用方按账户目录优先、选中 profile 次之
        解析出的模型策略；本模块没有模型名或版本 fallback。
      lite_thread_context: 新建 Lite prefix 时使用的显式线程/会话 namespace。
      transport: ``http`` 保持 OAuth store=false 的 HTTP/SSE 规则；
        ``websocket`` 启用官方 Responses WebSocket v2 的续接语义。
      use_responses_lite: 账户目录或选中 profile 的显式决策。
      request_field_policies: 选中 profile 对输出/采样/缓存字段的显式策略。
    """
    if transport not in _CODEX_TRANSPORTS:
        raise ValueError(f"unsupported Codex Responses transport: {transport!r}")
    native_responses_ws = transport == _CODEX_TRANSPORT_WEBSOCKET

    # 1) 模型名：**直接透传**。resolved_model 已由账号 supports_model 把关；
    #    不做任何别名/兜底映射，避免新模型未登记被错误降级。
    if resolved_model:
        body["model"] = resolved_model
    elif _is_empty_str(body.get("model")):
        raise ValueError("Codex request requires an explicit resolved model")
    responses_lite = codex_model_uses_responses_lite(
        body.get("model"), use_responses_lite,
    )

    # 2) store / stream 强制
    body["store"] = False
    body["stream"] = True

    # 2.5) 主动注入 include=reasoning.encrypted_content（对齐 codex 原版 client.rs）。
    # store=false 下上游**仅在显式 include 时**才返回 reasoning 的 encrypted_content；
    # v3 自缓存的捕获完全依赖上游返回它，因此绝不能依赖下游带这个开关（不信任下游）。
    # 无条件确保它在 include 列表里。
    _inc = body.get("include")
    if not isinstance(_inc, list):
        _inc = []
    if "reasoning.encrypted_content" not in _inc:
        _inc = list(_inc) + ["reasoning.encrypted_content"]
    body["include"] = _inc

    # 3) Output/sampling/cache controls are profile-owned. unsupported strips
    # the field so Codex-incompatible client limits do not fail the request.
    # Missing policy still fails closed.
    policies = request_field_policies or {}
    # Codex 0.169+ sends only prompt_cache_options.ttl (30m/12h); older audited
    # profiles carry no policy and never send the field.
    cache_options = body.pop("prompt_cache_options", None)
    if policies.get("prompt_cache_options") == "passthrough" and isinstance(cache_options, dict):
        ttl = cache_options.get("ttl")
        if ttl in ("30m", "12h"):
            body["prompt_cache_options"] = {"ttl": ttl}
    controlled_fields = (
        "max_output_tokens", "max_completion_tokens", "max_tokens",
        "temperature", "top_p", "frequency_penalty", "presence_penalty",
        "prompt_cache_retention",
    )
    for field in controlled_fields:
        if field not in body:
            continue
        policy = policies.get(field)
        if policy == "unsupported":
            body.pop(field, None)
            continue
        if policy is None:
            raise ValueError(
                f"{field} is not supported by the selected Codex protocol profile"
            )
        if policy == "map:max_output_tokens":
            if field != "max_output_tokens" and "max_output_tokens" not in body:
                body["max_output_tokens"] = body[field]
            if field != "max_output_tokens":
                body.pop(field, None)
        elif policy != "passthrough":
            raise ValueError(f"invalid Codex request field policy for {field}")

    # Strip fixed unsupported fields. previous_response_id only belongs to the
    # HTTP/SSE store=false limitation; native WS v2 references the prior response.
    for k in _STRIP_FIELDS_FOR_CODEX:
        if native_responses_ws and k == "previous_response_id":
            continue
        body.pop(k, None)

    # 4) legacy functions / function_call → tools / tool_choice
    _convert_legacy_tools(body)

    # 4.5) tools 结构规范化：chat-style {type:function, function:{name,...}}
    #      拍平为 Responses-style {type:function, name, ...}。ingress 无论
    #      是 chat（由 chat_to_responses 翻译后一般已扁平，但防御性再跑一遍）
    #      还是 responses（下游可能直接用 ChatCompletions 格式）都要兜底。
    _normalize_codex_tools(body)
    if responses_lite:
        try:
            _prepare_responses_lite_tool_choice(body, lite_thread_context)
        except ValueError as exc:
            raise GuardError(
                400, "invalid_request_error", str(exc),
                param="tool_choice", scope="candidate",
            ) from exc
    else:
        _normalize_codex_tool_choice(body)
        _strip_orphaned_tool_fields(body)

    # 5) input 字符串 → 数组；只把开头的 system 消息提到 instructions
    _coerce_input_to_list(body)
    sys_text = _extract_system_messages(body)
    if sys_text:
        orig = body.get("instructions")
        if _is_empty_str(orig):
            body["instructions"] = sys_text
        else:
            body["instructions"] = f"{orig}\n\n{sys_text}"

    # 5.5) HTTP/SSE store=false normally filters persisted references. Native WS
    # v2 item identity belongs to its previous_response_id continuation protocol.
    # An already-formed official Lite or base-instructions prefix is likewise
    # authoritative and carries deterministic at_/msg_ identities generated by
    # Codex, so preserve it whole.
    lite_prefixed = bool(
        responses_lite and _has_official_lite_prefix(body.get("input"))
    )
    base_instructions_prefixed = bool(
        instructions_in_input
        and not responses_lite
        and _has_base_instructions_input_prefix(body.get("input"))
    )
    _normalize_codex_input(
        body,
        preserve_references=(
            native_responses_ws or lite_prefixed or base_instructions_prefixed
        ),
    )

    # 5.6) Model defaults only fill omitted caller fields.  Empty/invalid explicit
    # values remain caller-owned and are left for normal request validation.
    reasoning = body.get("reasoning")
    if not isinstance(reasoning, dict):
        if "reasoning" not in body and default_reasoning_effort:
            reasoning = {"effort": default_reasoning_effort}
            body["reasoning"] = reasoning
    elif "effort" not in reasoning and default_reasoning_effort:
        reasoning["effort"] = default_reasoning_effort

    text = body.get("text")
    if not isinstance(text, dict):
        if "text" not in body and default_verbosity:
            body["text"] = {"verbosity": default_verbosity}
    elif "verbosity" not in text and default_verbosity:
        text["verbosity"] = default_verbosity

    # Model-owned request capabilities follow client.rs. Keep structured output
    # even when verbosity is unavailable. Older pinned profiles with no capability
    # declaration retain their previous passthrough behavior.
    if support_verbosity is False and isinstance(body.get("text"), dict):
        body["text"].pop("verbosity", None)
        if not body["text"]:
            body.pop("text")
    reasoning = body.get("reasoning")
    if isinstance(reasoning, dict) and (
        supports_reasoning_summary_parameter is False
        or (supports_reasoning_summary_parameter is True and reasoning.get("summary") == "none")
    ):
        reasoning.pop("summary", None)

    # Ultra and Persistent are local Codex effort aliases rather than native
    # Responses API wire efforts. Align with ModelInfo::resolve_reasoning_effort:
    # Ultra resolves through effective account-first levels; Persistent maps to
    # "disabled" on profiles that enable the 0.177+ translation.
    reasoning = body.get("reasoning")
    if isinstance(reasoning, dict):
        effort_value = str(reasoning.get("effort") or "").strip().lower()
        if effort_value == "ultra":
            supported = [
                str(value or "").strip().lower()
                for value in (supported_reasoning_efforts or ())
                if str(value or "").strip()
            ]
            target = str(multi_agent_reasoning_effort or "").strip().lower()
            if ultra_reasoning_effort_fallback and "ultra" in supported:
                if target not in supported or target in {"ultra", "persistent"}:
                    target = "max" if "max" in supported else next(
                        (
                            value
                            for value in reversed(supported)
                            if value not in {"ultra", "persistent"}
                        ),
                        "medium",
                    )
            elif "ultra" not in supported or not target or target not in supported:
                raise ValueError(
                    "reasoning effort 'ultra' requires explicit model-scoped "
                    "reasoningEfforts and multiAgentReasoningEffort policy"
                )
            reasoning["effort"] = target
        elif persistent_reasoning_effort_disabled and effort_value == "persistent":
            reasoning["effort"] = "disabled"

    # 6) Official full requests with input-prefixed instructions already carry
    # instructions in their developer prefix; incremental WS frames refer to that
    # prefix via previous_response_id. Neither may gain profile instructions on a
    # repeated transform.
    ws_incremental = bool(
        native_responses_ws
        and (responses_lite or instructions_in_input)
        and _first_non_empty_string(body.get("previous_response_id"))
    )
    if _is_empty_str(body.get("instructions")) and not (
        ws_incremental or lite_prefixed or base_instructions_prefixed
    ):
        if isinstance(base_instructions, str) and base_instructions.strip():
            body["instructions"] = base_instructions
        else:
            body.pop("instructions", None)

    if responses_lite:
        _apply_responses_lite_body(
            body,
            thread_context=lite_thread_context,
            add_input_prefix=not ws_incremental,
            existing_prefix_is_authoritative=lite_prefixed,
            omit_empty_tools=omit_empty_lite_tools_prefix,
        )
    elif instructions_in_input:
        _apply_base_instructions_input_prefix(
            body,
            thread_context=lite_thread_context,
            add_input_prefix=not ws_incremental,
            existing_prefix_is_authoritative=base_instructions_prefixed,
        )

    return body
