"""Claude Code messages mimicry for the empirically verified v2.1.331 interactive cli wire model.

The protocol-critical pieces in this module (fingerprint, billing attribution,
CCH hash view, body profiles and headers) are validated against captured
v2.1.280/v2.1.321/v2.1.331 fixtures.  Parrot-specific compatibility behaviour remains bounded to
this transform and private ``_parrot_*`` request context never reaches the wire.
"""

import hashlib
import json
import os
import random
import re
import uuid

import xxhash

from .. import cache_hints, json_bytes
from .. import config as _ap_config
from .cc_model_profile import canonical_model, default_thinking, model_profile


# ─── BASE_DIR / device_id 持久化 ──────────────────────────────────
# anthropic-proxy 的包目录层级：<root>/src/transform/cc_mimicry.py
# 所以 BASE_DIR = cc_mimicry.py 所在目录向上两级
BASE_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

CC_VERSION = "2.1.331"
FINGERPRINT_SALT = "59cf53e54c78"
FINGERPRINT_INDICES = (4, 7, 20)
CC_ENTRYPOINT = "cli"
USER_TYPE = "external"

CLAUDE_CODE_IDENTITY_TEXT = "You are Claude Code, Anthropic's official CLI for Claude."
CLAUDE_CODE_SDK_IDENTITY_TEXT = (
    "You are Claude Code, Anthropic's official CLI for Claude, running within the Claude Agent SDK."
)
CLAUDE_SDK_IDENTITY_TEXT = "You are a Claude agent, built on Anthropic's Claude Agent SDK."

FAST_MODE_BETA = "fast-mode-2026-02-01"
CONTEXT_1M_BETA = "context-1m-2025-08-07"
INTERLEAVED_THINKING_BETA = "interleaved-thinking-2025-05-14"
REDACT_THINKING_BETA = "redact-thinking-2026-02-12"
THINKING_TOKEN_COUNT_BETA = "thinking-token-count-2026-05-13"
CONTEXT_MANAGEMENT_BETA = "context-management-2025-06-27"
PROMPT_CACHING_SCOPE_BETA = "prompt-caching-scope-2026-01-05"
MID_CONVERSATION_SYSTEM_BETA = "mid-conversation-system-2026-04-07"
MID_CONVERSATION_TOOL_CHANGES_BETA = "mid-conversation-tool-changes-2026-07-01"
ADVISOR_TOOL_BETA = "advisor-tool-2026-03-01"
ADVANCED_TOOL_USE_BETA = "advanced-tool-use-2025-11-20"
EFFORT_BETA = "effort-2025-11-24"
SERVER_SIDE_FALLBACK_BETA = "server-side-fallback-2026-06-01"
SERVER_SIDE_FALLBACK_CATEGORY_BETA = "server-side-fallback-2026-07-01"
FALLBACK_CREDIT_BETA = "fallback-credit-2026-06-01"
# CC331 R("message_threads", ...) / R("resumption", ...); only explicit use opts in.
MESSAGE_THREADS_BETA = "message-threads-2026-08-12"
RESUMPTION_BETA = "resumption-2026-10-08"
THINKING_BINDING_CONTROLS_BETA = "thinking-binding-controls-2026-08-01"
PER_TURN_CONTROL_BETA = "per-turn-control-2026-07-01"
TIMING_BETA = "timing-2026-09-09"
INLINE_TOOLS_BETA = "inline-tools-2026-09-15"
STRUCTURED_OUTPUTS_BETA = "structured-outputs-2025-12-15"
CLAUDE_CODE_SIDE_QUERY_BETA = "claude-code-side-query-2026-09-29"
CACHE_DIAGNOSIS_BETA = "cache-diagnosis-2026-04-07"
EXTENDED_CACHE_TTL_BETA = "extended-cache-ttl-2025-04-11"
OAUTH_BETA = "oauth-2025-04-20"
THINKING_DISPLAY_UPDATES_BETA = "thinking-display-updates-2026-08-18"
TOOL_PROVENANCE_BETA = "tool-provenance-2026-10-26"
DANGEROUS_TOOL_USE_BETA = "dangerous-tool-use-2026-09-03"
AFK_MODE_BETA = "afk-mode-2026-01-31"

# Public compatibility surface: a superset used only when a caller explicitly
# supplies ``betas=``.  Normal requests select one exact profile below.
BETAS = [
    "claude-code-20250219", FAST_MODE_BETA, CONTEXT_1M_BETA,
    INTERLEAVED_THINKING_BETA, REDACT_THINKING_BETA, THINKING_TOKEN_COUNT_BETA,
    CONTEXT_MANAGEMENT_BETA, PROMPT_CACHING_SCOPE_BETA,
    MID_CONVERSATION_SYSTEM_BETA, MID_CONVERSATION_TOOL_CHANGES_BETA,
    ADVISOR_TOOL_BETA, ADVANCED_TOOL_USE_BETA, EFFORT_BETA,
    SERVER_SIDE_FALLBACK_BETA, SERVER_SIDE_FALLBACK_CATEGORY_BETA, FALLBACK_CREDIT_BETA,
    MESSAGE_THREADS_BETA, RESUMPTION_BETA,
    DANGEROUS_TOOL_USE_BETA, THINKING_BINDING_CONTROLS_BETA, PER_TURN_CONTROL_BETA, TIMING_BETA,
    INLINE_TOOLS_BETA, STRUCTURED_OUTPUTS_BETA, CLAUDE_CODE_SIDE_QUERY_BETA,
    CACHE_DIAGNOSIS_BETA, EXTENDED_CACHE_TTL_BETA, OAUTH_BETA,
    THINKING_DISPLAY_UPDATES_BETA, AFK_MODE_BETA, TOOL_PROVENANCE_BETA,
]

# v2.1.331 interactive CLI baseline profiles. Network-controlled advisor/inline
# experiments are deliberately not enabled from a single online snapshot.
_MAIN_BETAS = [
    "claude-code-20250219", INTERLEAVED_THINKING_BETA,
    CONTEXT_MANAGEMENT_BETA, PROMPT_CACHING_SCOPE_BETA,
    MID_CONVERSATION_SYSTEM_BETA, MID_CONVERSATION_TOOL_CHANGES_BETA,
    THINKING_TOKEN_COUNT_BETA, ADVANCED_TOOL_USE_BETA,
    EFFORT_BETA, THINKING_BINDING_CONTROLS_BETA,
    CACHE_DIAGNOSIS_BETA,
]
_FABLE_MAIN_BETAS = list(_MAIN_BETAS)
_OPUS_5_BETAS = list(_MAIN_BETAS)
_HAIKU_MAIN_BETAS = [
    INTERLEAVED_THINKING_BETA, THINKING_TOKEN_COUNT_BETA,
    CONTEXT_MANAGEMENT_BETA, PROMPT_CACHING_SCOPE_BETA,
    "claude-code-20250219", ADVANCED_TOOL_USE_BETA,
    THINKING_BINDING_CONTROLS_BETA, CACHE_DIAGNOSIS_BETA,
]
# Legacy haiku-4-5 title/side-query profile.
_SIDE_QUERY_BETAS = [
    INTERLEAVED_THINKING_BETA, THINKING_TOKEN_COUNT_BETA,
    CONTEXT_MANAGEMENT_BETA, PROMPT_CACHING_SCOPE_BETA,
    STRUCTURED_OUTPUTS_BETA, CACHE_DIAGNOSIS_BETA,
]
# v2.1.331 haiku-5-5 interactive title side-query profile (excluding online experiments).
_HAIKU_55_SIDE_QUERY_BETAS = [
    INTERLEAVED_THINKING_BETA, REDACT_THINKING_BETA,
    CONTEXT_MANAGEMENT_BETA, PROMPT_CACHING_SCOPE_BETA,
    PER_TURN_CONTROL_BETA, MID_CONVERSATION_TOOL_CHANGES_BETA,
    THINKING_TOKEN_COUNT_BETA, CLAUDE_CODE_SIDE_QUERY_BETA,
    EFFORT_BETA, STRUCTURED_OUTPUTS_BETA, CACHE_DIAGNOSIS_BETA,
]
# v2.1.331 non-streaming max_tokens=1 preflight/quota probe profile.
_PREFLIGHT_PROBE_BETAS = [
    INTERLEAVED_THINKING_BETA, REDACT_THINKING_BETA,
    CONTEXT_MANAGEMENT_BETA, PROMPT_CACHING_SCOPE_BETA,
]

# server.py 会把下游 HTTP 头里的 beta / 原始模型名折进 body 的私有字段，
# 这样调度 / failover / Channel 抽象不用整体改签名；transform_request 不会透传这些字段。
PARROT_DOWNSTREAM_BETAS_KEY = "_parrot_downstream_betas"
PARROT_ORIGINAL_MODEL_KEY = "_parrot_original_model"
PARROT_WANTS_CONTEXT_1M_KEY = "_parrot_wants_context_1m"
PARROT_WANTS_FAST_MODE_KEY = "_parrot_wants_fast_mode"
PARROT_CC_SESSION_ID_KEY = "_parrot_claude_code_session_id"
PARROT_CC_PROMPT_ID_KEY = "_parrot_cc_prompt_id"
PARROT_CC_WIRE_CONTEXT_KEY = "_parrot_cc_wire_context"

CC_REQUEST_CONTEXT_KEYS = frozenset({
    PARROT_CC_SESSION_ID_KEY,
    PARROT_CC_PROMPT_ID_KEY,
    PARROT_CC_WIRE_CONTEXT_KEY,
})

ONE_M_CONTEXT_TOKENS = 1_000_000

CLI_USER_AGENT = f"claude-cli/{CC_VERSION} ({USER_TYPE}, {CC_ENTRYPOINT})"
# Interactive CLI endpoints (/api/oauth/usage, /reset_rate_limits) and /v1/messages
# both emit entrypoint "cli" in v2.1.331 interactive mode.
INTERACTIVE_CLI_USER_AGENT = f"claude-cli/{CC_VERSION} ({USER_TYPE}, cli)"
# Hi() in CC 2.1.331 (@326356395): used by /api/oauth/profile, /api/claude_cli/bootstrap,
# /api/claude_code_penguin_mode, and gatewayDiscovery /v1/models.
CLAUDE_CODE_USER_AGENT = f"claude-code/{CC_VERSION}"
# Bundled Axios 1.15.2 default UA (@284994870 / @285013250) when Mt.post omits User-Agent
# (e.g. Npe /v1/oauth/token refresh), avoiding python-httpx/* leakage.
AXIOS_USER_AGENT = "axios/1.15.2"
FIRST_PARTY_ACCEPT = "application/json, text/plain, */*"
FIRST_PARTY_ACCEPT_ENCODING = "gzip, deflate, br"


def first_party_oauth_headers(token: str) -> dict[str, str]:
    """Exact header set and order emitted by CC 2.1.321 jt.* / uo() + qte() + Axios Mt."""
    return {
        "Accept": FIRST_PARTY_ACCEPT,
        "User-Agent": INTERACTIVE_CLI_USER_AGENT,
        "Authorization": f"Bearer {token}",
        "anthropic-beta": OAUTH_BETA,
        "Content-Type": "application/json",
        "Accept-Encoding": FIRST_PARTY_ACCEPT_ENCODING,
    }

ANTHROPIC_API_BASE = "https://api.anthropic.com"


def _normalize_cch_mode(value):
    mode = str(value or "dynamic").strip().lower()
    if mode in ("dynamic", "static", "disabled"):
        return mode
    return "dynamic"


def _normalize_cch_value(value):
    raw = "".join(ch for ch in str(value or "00000").strip().lower() if ch in "0123456789abcdef")
    if not raw:
        return "00000"
    return raw[:5].rjust(5, "0")


# ─── 持久 device_id ───

def _load_or_create_device_id():
    ids_file = os.path.join(_ap_config.DATA_DIR, ".anthropic_proxy_ids.json")
    if os.path.exists(ids_file):
        with open(ids_file) as f:
            return json.load(f).get("device_id", os.urandom(32).hex())
    device_id = os.urandom(32).hex()
    with open(ids_file, "w") as f:
        json.dump({"device_id": device_id}, f)
    return device_id


DEVICE_ID = _load_or_create_device_id()


# ─── load_config compatibility layer ─────────────────────────────
# Keep the internal snake_case keys so dynamic/static/disabled semantics remain
# compatible with existing Parrot configuration and callers.

def load_config():
    cfg = _ap_config.get()
    return {
        "cch_mode": cfg.get("cchMode", "disabled"),
        "cch_static_value": cfg.get("cchStaticValue", "00000"),
    }


# ─── Fingerprint / billing attribution ─────────────────────────────

_SYSTEM_REMINDER_RE = re.compile(
    r"^\s*<system-reminder>[\s\S]*</system-reminder>\s*$"
)


def select_fingerprint_prompt(messages) -> str:
    """Return CC v280's first valid text from the first non-meta user turn.

    Explicit ``isMeta`` flags and complete wire ``<system-reminder>`` blocks do
    not contribute.  A ``<session>...`` side-query block is ordinary text.
    """
    for msg in messages or []:
        if not isinstance(msg, dict) or msg.get("role") != "user" or msg.get("isMeta") is True:
            continue
        content = msg.get("content")
        if isinstance(content, str):
            blocks = ({"type": "text", "text": content},)
        elif isinstance(content, list):
            blocks = content
        else:
            blocks = ()
        for block in blocks:
            if not isinstance(block, dict) or block.get("type") != "text" or block.get("isMeta") is True:
                continue
            text = block.get("text")
            if not isinstance(text, str) or not text:
                continue
            if _SYSTEM_REMINDER_RE.fullmatch(text):
                continue
            return text
    return ""


def _js_utf16_selected_chars(text: str, indices=FINGERPRINT_INDICES) -> str:
    raw = text.encode("utf-16-le", errors="surrogatepass")
    units = [int.from_bytes(raw[i:i + 2], "little") for i in range(0, len(raw), 2)]
    selected = []
    for index in indices:
        if index >= len(units):
            selected.append("0")
            continue
        unit = units[index]
        # Selecting one half of a surrogate pair yields a lone JS surrogate.
        # Node/Bun's UTF-8 encoder hashes that value as U+FFFD.
        selected.append("\ufffd" if 0xD800 <= unit <= 0xDFFF else chr(unit))
    return "".join(selected)


def compute_fingerprint(messages):
    prompt_text = select_fingerprint_prompt(messages)
    chars = _js_utf16_selected_chars(prompt_text)
    material = f"{FINGERPRINT_SALT}{chars}{CC_VERSION}".encode("utf-8")
    return hashlib.sha256(material).hexdigest()[:3]


def _valid_prompt_id(value) -> str | None:
    text = str(value or "").strip()
    try:
        return str(uuid.UUID(text))
    except (ValueError, AttributeError, TypeError):
        return None


CC_REQUEST_CLASSES = frozenset({
    "main", "subagent", "workflow", "compaction", "auxiliary", "side_reply",
})


CC_FALLBACK_REQUEST_HEADERS = frozenset({
    "x-is-refusal-fallback", "x-cc-fallback-latched-by", "x-cc-fallback-from-model",
    "x-cc-fallback-category", "x-cc-fallback-trigger", "x-cc-original-request-id",
})
_CC_USER_AGENT_RE = re.compile(r"claude-cli/(\d+\.\d+\.\d+) \(external, ([a-zA-Z0-9_-]{1,32})\)")


def _bounded_header(value):
    # ASCII HTTP field values only; bound both captured and reconstructed context.
    return isinstance(value, str) and 0 < len(value) <= 512 and all(32 <= ord(c) < 127 for c in value)


def capture_cc_headers(body, headers):
    """Accept bounded client-supplied CC context, not invented telemetry.

    Session + CC identity restrict this to explicit CC ingress. These claims
    are not authentication/authorization evidence. Never forward arbitrary
    headers or a caller's private body context as trusted wire metadata.
    """
    body.pop(PARROT_CC_WIRE_CONTEXT_KEY, None)
    body.pop(PARROT_CC_SESSION_ID_KEY, None)
    body.pop(PARROT_CC_PROMPT_ID_KEY, None)
    sid = _valid_prompt_id(headers.get("x-claude-code-session-id"))
    if not sid or not str(headers.get("user-agent", "")).startswith("claude-cli/"):
        return
    context = {"cc_ingress": True}
    ua = headers.get("user-agent", "")
    if isinstance(ua, str) and _CC_USER_AGENT_RE.fullmatch(ua):
        context["user_agent"] = ua
        context["sdk_headers"] = {
            name: value for name in _STAINLESS_IDENTITY_HEADERS
            if isinstance(value := headers.get(name.lower()), str)
            and re.fullmatch(r"[A-Za-z0-9._-]{1,80}", value)
        }
    fallback = {name: headers.get(name) for name in CC_FALLBACK_REQUEST_HEADERS
                if _bounded_header(headers.get(name))}
    if fallback:
        context["fallback_headers"] = fallback
    prompt = _valid_prompt_id(headers.get("x-claude-code-prompt-id"))
    if prompt:
        body[PARROT_CC_PROMPT_ID_KEY] = prompt
    req_class = str(headers.get("x-claude-code-request-class") or "").strip().lower()
    if req_class in CC_REQUEST_CLASSES:
        context["request_class"] = req_class
    raw = headers.get("x-claude-code-sandy-plover", "")
    try:
        items = json.loads(raw) if len(raw) <= 7168 else None
        if isinstance(items, list) and len(items) <= 64 and all(
            isinstance(x, dict) and isinstance(x.get("name"), str)
            and 0 < len(x["name"].encode("utf-8")) <= 256 for x in items
        ):
            context["sandy"] = items
    except (ValueError, TypeError, UnicodeError):
        pass
    raw = headers.get("x-claude-code-prev-tool-durations", "")
    if isinstance(raw, str) and 0 < len(raw) <= 4096 and "\r" not in raw and "\n" not in raw:
        from urllib.parse import unquote
        pairs = raw.split(";")
        if len(pairs) <= 32 and all(re.fullmatch(r"[^=;]+=[0-9]+", pair) for pair in pairs):
            context["durations"] = [(unquote(pair.rsplit("=", 1)[0]), pair.rsplit("=", 1)[1]) for pair in pairs]
    if context:
        body[PARROT_CC_WIRE_CONTEXT_KEY] = context


def apply_cc_wire_context(headers, body, mapping, *, official=True):
    """Map supplied telemetry names; official CC v2.1.331 emits empty sandy-plover [] by default."""
    context = body.get(PARROT_CC_WIRE_CONTEXT_KEY) or {}
    if isinstance(context, dict) and context.get("cc_ingress") is True:
        # These are request semantics, not official-only telemetry. A compatible
        # relay receiving the explicit fallback body needs the same correlation.
        fallback = context.get("fallback_headers")
        if isinstance(fallback, dict):
            for name in CC_FALLBACK_REQUEST_HEADERS:
                if _bounded_header(fallback.get(name)):
                    headers[name] = fallback[name]
        ua = context.get("user_agent")
        if (_billing_identity(body) is None and isinstance(ua, str)
                and _CC_USER_AGENT_RE.fullmatch(ua)):
            headers["User-Agent"] = ua
        match = _CC_USER_AGENT_RE.fullmatch(ua) if isinstance(ua, str) else None
        identity = _billing_identity(body)
        sdk = context.get("sdk_headers")
        if match and (identity is None or identity == (match[1], match[2])) and isinstance(sdk, dict):
            for name in _STAINLESS_IDENTITY_HEADERS:
                value = sdk.get(name)
                if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9._-]{1,80}", value):
                    headers[name] = value
    if not official:
        return
    req_class = headers.get("x-claude-code-request-class")
    if req_class not in CC_REQUEST_CLASSES:
        return
    context = body.get(PARROT_CC_WIRE_CONTEXT_KEY) or {}
    if not isinstance(context, dict):
        context = {}
    mapping = mapping or {}
    sandy = context.get("sandy")
    if isinstance(sandy, list) and len(sandy) <= 64 and all(
        isinstance(item, dict) and isinstance(item.get("name"), str) for item in sandy
    ):
        items = [{**item, "name": mapping.get(item["name"], item["name"])} for item in sandy]
        raw = json.dumps(items, ensure_ascii=True, separators=(",", ":"))
        if len(raw) <= 7168:
            headers["x-claude-code-sandy-plover"] = raw
    else:
        headers["x-claude-code-sandy-plover"] = "[]"
    if req_class != "main":
        return
    durations = context.get("durations")
    if isinstance(durations, list) and len(durations) <= 32 and all(
        isinstance(pair, (list, tuple)) and len(pair) == 2
        and all(isinstance(v, str) for v in pair) and re.fullmatch(r"[0-9]+", pair[1]) for pair in durations
    ):
        from urllib.parse import quote
        raw = ";".join(quote(mapping.get(name, name), safe="!$&'()*+-./:_~") + "=" + value
                       for name, value in durations)
        if len(raw) <= 4096:
            headers["x-claude-code-prev-tool-durations"] = raw


def _billing_prompt_id(body):
    billing, _ = split_downstream_billing_block(body.get("system"))
    text = billing.get("text", "") if billing else ""
    match = re.search(r"(?:^|;\s*)cc_prompt_id=([^;]+)", text)
    return _valid_prompt_id(match[1]) if match else None


def _is_sdk_prompt(message):
    """A mixed tool-result + text turn is still a tool continuation."""
    if message.get("role") != "user":
        return False
    content = message.get("content")
    if isinstance(content, str):
        return bool(content.strip())
    if not isinstance(content, list):
        return False
    if any(isinstance(block, dict) and block.get("type") == "tool_result" for block in content):
        return False
    return any(isinstance(block, dict) and block.get("type") in {"text", "image", "document"}
               for block in content)


def _prompt_identity_view(message):
    """Exclude protocol cache hints only; never walk arbitrary user payloads.

    Return a separate hash view, leaving the actual message and nested image,
    document or other user data untouched.
    """
    view = {key: value for key, value in message.items() if key != "cache_control"}
    if isinstance(view.get("content"), list):
        view["content"] = [
            {key: value for key, value in block.items() if key != "cache_control"}
            if isinstance(block, dict) else block for block in view["content"]
        ]
    return view


def _sdk_turn_position(messages):
    """Count intact supplied SDK history, never HTTP attempts or tool results.

    Partial/compacted histories have no knowable absolute position. No shared
    mutable session counter: retries, forks and concurrent clients cannot race.
    """
    count = 0
    for message in messages or []:
        if not isinstance(message, dict) or message.get("isCompactSummary") or message.get("isMeta"):
            return None
        content = message.get("content")
        if isinstance(content, list) and any(isinstance(b, dict) and b.get("type") == "compaction" for b in content):
            return None
        if message.get("role") != "user":
            if count == 0:
                return None
            continue
        if _is_sdk_prompt(message):
            count += 1
        elif count == 0:
            return None
    return count or None


def _history_previous_message_id(body):
    # Only input history, never a global last message_start from a failed stream.
    if not body.get(PARROT_CC_SESSION_ID_KEY):
        return None
    for message in reversed(body.get("messages") or []):
        if not isinstance(message, dict) or message.get("role") != "assistant":
            continue
        if any(message.get(k) for k in ("isApiErrorMessage", "isVirtual", "isSynthetic")):
            continue
        # CC321's $i constant is exactly "<synthetic>". Do not guess from
        # substrings in ordinary provider model names; virtual uses isVirtual.
        if message.get("model") == "<synthetic>":
            continue
        value = message.get("id")
        if isinstance(value, str) and re.fullmatch(r"msg_[A-Za-z0-9_-]+", value):
            return value
    return None


def ensure_request_context(body: dict) -> dict:
    """Return a shallow request copy with stable logical-request CC context."""
    out = dict(body or {})
    sid = str(out.get(PARROT_CC_SESSION_ID_KEY) or "").strip()
    if not sid:
        sid = str(uuid.uuid4())
    out[PARROT_CC_SESSION_ID_KEY] = sid
    prompt_id = _billing_prompt_id(out) or _valid_prompt_id(out.get(PARROT_CC_PROMPT_ID_KEY))
    if prompt_id is None and body.get(PARROT_CC_SESSION_ID_KEY):
        history = body.get("messages") or []
        position = _sdk_turn_position(history)
        if position is not None:
            users = [m for m in history if _is_sdk_prompt(m)]
            material = json.dumps([sid, position, _prompt_identity_view(users[-1])],
                                  sort_keys=True, ensure_ascii=True)
            prompt_id = str(uuid.uuid5(uuid.NAMESPACE_URL, material))
    out[PARROT_CC_PROMPT_ID_KEY] = prompt_id or str(uuid.uuid4())
    return out


def request_context_from(body: dict) -> dict:
    return {
        key: body[key]
        for key in CC_REQUEST_CONTEXT_KEYS
        if isinstance(body, dict) and key in body
    }


def build_system_blocks(
    messages,
    *,
    inject_cache=True,
    fingerprint_value=None,
    prompt_id=None,
    workload=None,
    is_subagent=False,
    prev_req=None,
    turn_origin="human",
    is_auxiliary=False,
):
    fp = fingerprint_value or compute_fingerprint(messages)
    version = f"{CC_VERSION}.{fp}"
    cfg = load_config()
    cch_mode = _normalize_cch_mode(cfg.get("cch_mode", "dynamic"))
    blocks = []
    if cch_mode != "disabled":
        parts = [f"cc_version={version}", f"cc_entrypoint={CC_ENTRYPOINT}"]
        if cch_mode == "dynamic":
            parts.append("cch=00000")
        elif cch_mode == "static":
            parts.append(f"cch={_normalize_cch_value(cfg.get('cch_static_value', '00000'))}")
        if isinstance(workload, str) and workload.strip():
            parts.append(f"cc_workload={workload.strip()}")
        if is_subagent is True:
            parts.append("cc_is_subagent=true")
        if isinstance(prev_req, str) and re.fullmatch(r"req_[A-Za-z0-9_-]{1,36}", prev_req):
            parts.append(f"cc_prev_req={prev_req}")
        if not is_auxiliary:
            valid_prompt_id = _valid_prompt_id(prompt_id)
            if valid_prompt_id:
                parts.append(f"cc_prompt_id={valid_prompt_id}")
            if isinstance(turn_origin, str) and re.fullmatch(r"[a-z][a-z_]{0,31}", turn_origin):
                parts.append(f"cc_turn_origin={turn_origin}")
        attribution = "x-anthropic-billing-header: " + "; ".join(parts) + ";"
        blocks.append({"type": "text", "text": attribution})
    cc_block = {
        "type": "text",
        "text": CLAUDE_CODE_IDENTITY_TEXT,
    }
    if inject_cache:
        cc_block["cache_control"] = {"type": "ephemeral"}
    blocks.append(cc_block)
    return blocks


_CC_IDENTITY_TEXTS = frozenset({
    CLAUDE_CODE_IDENTITY_TEXT,
    CLAUDE_CODE_SDK_IDENTITY_TEXT,
    CLAUDE_SDK_IDENTITY_TEXT,
})
_CC_LEGACY_SDK_IDENTITIES = frozenset({
    CLAUDE_CODE_SDK_IDENTITY_TEXT,
    CLAUDE_SDK_IDENTITY_TEXT,
})


def _is_native_cc_system(user_system) -> bool:
    """Return True when downstream system[] already carries a native Claude Code identity block."""
    if not isinstance(user_system, list) or not user_system:
        return False
    for block in user_system[:2]:
        if isinstance(block, dict) and block.get("type") == "text":
            text = str(block.get("text") or "").strip()
            if text in _CC_IDENTITY_TEXTS:
                return True
    return False


def _normalize_native_cc_system(user_system) -> list:
    """Native identity and cache placement belong to the caller, including SDK identity."""
    import copy
    return copy.deepcopy(user_system)


def _is_native_cc_client(body, *, native_cc_system: bool, downstream_billing, tool_names: list[str]) -> bool:
    """Return True only when strong ingress/body signals prove a genuine Claude Code client."""
    if any(name.startswith(prefix) for name in tool_names for prefix in TOOL_NAME_REWRITES):
        return False
    if native_cc_system and downstream_billing is not None:
        return True
    context = body.get(PARROT_CC_WIRE_CONTEXT_KEY) if isinstance(body, dict) else None
    if isinstance(context, dict) and context.get("cc_ingress") is True:
        # Quota probes and inherited thread requests may omit both fields.
        return native_cc_system or downstream_billing is not None or (
            not body.get("system") and not body.get("tools")
        )
    return False


def _billing_identity(body):
    """Read a bounded version/entrypoint pair; never reconstruct the fingerprint."""
    billing, _ = split_downstream_billing_block((body or {}).get("system"))
    if billing is None:
        return None
    text = billing.get("text", "")
    version = re.search(r"\bcc_version=(\d+\.\d+\.\d+)(?:\.[0-9a-f]+)?;", text)
    entrypoint = re.search(r"\bcc_entrypoint=([a-zA-Z0-9_-]{1,32});", text)
    if version and entrypoint:
        return version[1], entrypoint[1]
    return None


def split_downstream_billing_block(system):
    """Split a leading client attribution from the downstream system prompt.

    Returns ``(billing_block, remaining_system)``.  Only the first system text
    block is considered, matching where Claude Code emits the attribution.
    """
    if isinstance(system, str):
        rest = cache_hints.strip_leading_anthropic_billing_header(system)
        if rest == system:
            return None, system
        return {"type": "text", "text": re.split(r"\r\n|\r|\n", system, maxsplit=1)[0]}, rest
    if not isinstance(system, list) or not system:
        return None, system
    first = system[0]
    if not (isinstance(first, dict) and first.get("type") == "text"
            and isinstance(first.get("text"), str)):
        return None, system
    rest = cache_hints.strip_leading_anthropic_billing_header(first["text"])
    if rest == first["text"]:
        return None, system
    remaining = list(system[1:])
    if rest:
        billing = {"type": "text", "text": re.split(r"\r\n|\r|\n", first["text"], maxsplit=1)[0]}
        remaining.insert(0, {**first, "text": rest})
    else:
        billing = dict(first)
    return billing, remaining


def inject_user_system_to_messages(messages, user_system):
    if not user_system:
        if messages and messages[0].get("role") != "user":
            messages = list(messages)
            messages.insert(0, {"role": "user", "content": [{"type": "text", "text": "..."}]})
        return messages
    system_text = user_system if isinstance(user_system, str) else ""
    if isinstance(user_system, list):
        parts = []
        for block in user_system:
            if isinstance(block, dict) and block.get("type") == "text":
                parts.append(block.get("text", ""))
            elif isinstance(block, str):
                parts.append(block)
        system_text = "\n\n".join(parts)
    if not system_text.strip():
        if messages and messages[0].get("role") != "user":
            messages = list(messages)
            messages.insert(0, {"role": "user", "content": [{"type": "text", "text": "..."}]})
        return messages
    messages = list(messages)
    blocks = [{"type": "text", "text": system_text}]
    if isinstance(user_system, list) and any(isinstance(b, dict) and b.get("cache_control") for b in user_system):
        blocks = [dict(b) if isinstance(b, dict) else {"type": "text", "text": b}
                  for b in user_system if isinstance(b, str) or isinstance(b, dict) and b.get("type") == "text"]
    messages.insert(0, {"role": "user", "content": blocks})
    messages.insert(1, {"role": "assistant", "content": [{"type": "text", "text": "Understood."}]})
    return messages



# ─── Message/content block normalization ───
# Top-level request tools are a tagged union, so unknown `type` values must be
# stripped there. Message content blocks are also tagged by `type`, but unlike
# tools they can contain JSON Schema-like nested payloads (tool input/result
# content, images, documents, citations). Keep normalization shallow: only clean
# known API-bound content block wrappers and never recurse into arbitrary nested
# JSON.

_CONTENT_BLOCK_ALLOWED_KEYS = {
    "text": {"type", "text", "citations", "cache_control"},
    "image": {"type", "source", "cache_control"},
    "document": {"type", "source", "title", "context", "citations", "cache_control"},
    "search_result": {"type", "source", "title", "content", "citations", "cache_control"},
    "tool_use": {"type", "id", "name", "input", "cache_control"},
    "tool_result": {"type", "tool_use_id", "content", "is_error", "cache_control", "cache_reference"},
    "thinking": {"type", "thinking", "signature", "cache_control"},
    "redacted_thinking": {"type", "data", "cache_control"},
    "server_tool_use": {"type", "id", "name", "input", "cache_control"},
    "web_search_tool_result": {"type", "tool_use_id", "content", "cache_control"},
    "web_fetch_tool_result": {"type", "tool_use_id", "content", "cache_control"},
    "code_execution_tool_result": {"type", "tool_use_id", "content", "cache_control"},
    "bash_code_execution_tool_result": {"type", "tool_use_id", "content", "cache_control"},
    "text_editor_code_execution_tool_result": {"type", "tool_use_id", "content", "cache_control"},
    "mcp_tool_use": {"type", "id", "name", "input", "server_name", "cache_control"},
    "mcp_tool_result": {"type", "tool_use_id", "content", "cache_control"},
    "container_upload": {"type", "file_id", "cache_control"},
    "tool_search_tool_result": {"type", "tool_use_id", "content", "cache_control"},
    "compaction": {"type", "content", "cache_control"},
}
_MESSAGE_ALLOWED_KEYS = {"role", "content", "name", "output_config"}


def _normalize_content_block(block):
    if not isinstance(block, dict):
        return block
    btype = block.get("type")
    allowed = _CONTENT_BLOCK_ALLOWED_KEYS.get(btype)
    if allowed is None:
        # Unknown content block tags should pass through. They may be newly added
        # Anthropic beta blocks; stripping fields here would be more dangerous
        # than letting upstream validate them.
        return dict(block)
    out = {k: v for k, v in block.items() if k in allowed}
    if btype == "tool_use" and "caller" in block:
        # Claude Code strips tool-search-only caller unless the tool-search beta
        # is active. Parrot does not currently enable that beta on inbound
        # history, so keep the safe standard API shape.
        out.pop("caller", None)
    if btype in ("tool_use", "server_tool_use", "mcp_tool_use") and isinstance(out.get("input"), str):
        try:
            out["input"] = json.loads(out["input"]) if out["input"] else {}
        except Exception:
            pass
    return out


def _normalize_message_for_api(msg):
    if not isinstance(msg, dict):
        return msg
    out = {k: v for k, v in msg.items() if k in _MESSAGE_ALLOWED_KEYS}
    content = out.get("content")
    if isinstance(content, list):
        out["content"] = [_normalize_content_block(block) for block in content]
    return out


def _normalize_messages_for_api(messages):
    return [_normalize_message_for_api(msg) for msg in (messages or [])]

# ─── Cache breakpoints ────────────────────────────────────────────

def _inject_cache_on_msg(msg):
    msg = dict(msg)
    content = msg.get("content")
    if isinstance(content, list) and content:
        content = list(content)
        last_block = dict(content[-1])
        last_block["cache_control"] = {"type": "ephemeral", "ttl": "1h"}
        content[-1] = last_block
        msg["content"] = content
    elif isinstance(content, str):
        msg["content"] = [{"type": "text", "text": content, "cache_control": {"type": "ephemeral", "ttl": "1h"}}]
    return msg


def _msg_has_cache_control(msg):
    """检查消息的 content block 中是否已有 cache_control"""
    content = msg.get("content")
    if isinstance(content, list):
        for block in content:
            if isinstance(block, dict) and "cache_control" in block:
                return True
    return False


def _strip_message_cache_control(messages):
    """移除客户端在 messages 中设置的所有 cache_control 标记。
    客户端会在最后一条 user message 上设置 cache_control，当下一轮对话中该消息
    不再是最后一条时，标记消失导致内容块变化，使前缀缓存失效。
    由代理统一管理 cache_control 可确保前缀在连续请求间保持稳定。"""
    result = []
    for msg in messages:
        content = msg.get("content")
        if isinstance(content, list):
            changed = False
            for block in content:
                if isinstance(block, dict) and "cache_control" in block:
                    changed = True
                    break
            if changed:
                msg = dict(msg)
                new_content = []
                for block in content:
                    if isinstance(block, dict) and "cache_control" in block:
                        block = {k: v for k, v in block.items() if k != "cache_control"}
                    new_content.append(block)
                msg["content"] = new_content
            result.append(msg)
        else:
            result.append(msg)
    return result


_ANTHROPIC_TOOL_ALLOWED_KEYS = {
    "name",
    "description",
    "input_schema",
    "cache_control",
    "strict",
    "eager_input_streaming",
    "defer_loading",
    "ownership_metadata",
}
_ANTHROPIC_SERVER_TOOL_TYPE_PREFIXES = (
    "web_search_",
    "web_fetch_",
    "computer_",
    "text_editor_",
    "bash_",
    "memory_",
    "advisor_",
    "code_execution_",
    "tool_search_",
)


def _is_anthropic_server_tool(tool):
    """Return True for Anthropic built-in/server-tool union variants.

    Normal client tools built by Claude Code are plain objects with name,
    description and input_schema; they do not include a top-level type. Some
    SDK/proxy clients accidentally send OpenAI-style or namespace-tagged tools
    (`type: "function"`, `type: "namespace"`) to the Anthropic endpoint.
    Anthropic validates `tools[]` as a tagged union, so an unknown top-level
    `type` triggers: Input tag 'namespace' ... does not match any expected.

    Keep Anthropic tagged variants intact, including future native types. Only
    known foreign function/namespace wrappers are normalized as client tools.
    """
    if not isinstance(tool, dict):
        return False
    t = tool.get("type")
    return isinstance(t, str) and bool(t) and t not in {"function", "namespace", "custom"}


def _normalize_anthropic_tool(tool, *, preserve_cache_control=False):
    """Normalize one downstream Anthropic tool to the CC-compatible API shape.

    Mirrors Claude Code's toolToAPISchema choke point: standard custom tools are
    serialized with only name/description/input_schema plus approved optional
    beta/cache fields. Native tagged tool variants retain their complete shape;
    only known foreign wrapper tags are removed.
    """
    if not isinstance(tool, dict):
        return tool
    if _is_anthropic_server_tool(tool):
        if preserve_cache_control:
            return dict(tool)
        return {k: v for k, v in tool.items() if k != "cache_control"}

    normalized = {
        k: v for k, v in tool.items()
        if k in _ANTHROPIC_TOOL_ALLOWED_KEYS and (preserve_cache_control or k != "cache_control")
    }

    # OpenAI/chat-style compatibility: {type:function,function:{name,description,parameters}}
    fn = tool.get("function")
    if isinstance(fn, dict):
        normalized.setdefault("name", fn.get("name"))
        if "description" in fn:
            normalized.setdefault("description", fn.get("description"))
        if "parameters" in fn and "input_schema" not in normalized:
            normalized["input_schema"] = fn.get("parameters")

    if "input_schema" not in normalized and "parameters" in tool:
        normalized["input_schema"] = tool.get("parameters")

    # Anthropic client tools require an object input schema. If a malformed
    # namespace/function wrapper omitted it, provide the minimal object schema
    # rather than forwarding an unknown union tag that produces a hard 400.
    if not isinstance(normalized.get("input_schema"), dict):
        normalized["input_schema"] = {"type": "object", "properties": {}}

    return normalized


def _strip_tool_cache_control(tools, *, preserve_cache_control=False):
    """移除客户端在 tools 上设置的 cache_control，并规范化普通 client tools。"""
    return [_normalize_anthropic_tool(tool, preserve_cache_control=preserve_cache_control) for tool in tools]


def add_cache_breakpoints(messages):
    """注入缓存断点。断点位置：倒数第二个 user turn + 最后一条消息。
    加上 system + tools 共 4 个断点（上限）。
    注意：调用前应先 _strip_message_cache_control 清除客户端标记。"""
    if not messages:
        return messages
    messages = [dict(m) for m in messages]

    # 1. 最后一条消息
    messages[-1] = _inject_cache_on_msg(messages[-1])

    # 2. 倒数第二个 user turn：缓存多轮对话历史
    #    确保会话前缀在连续请求间可被复用
    if len(messages) >= 4:
        user_count = 0
        for i in range(len(messages) - 1, -1, -1):
            if messages[i].get("role") == "user":
                user_count += 1
                if user_count == 2:
                    messages[i] = _inject_cache_on_msg(messages[i])
                    break

    return messages


# ─── Metadata ──────────────────────────────────────────────────────

def build_metadata(email="", session_id=None, account_uuid="", *, device_id=None):
    # CC 2.1.331 ict() (@333243270): fill account_uuid from OAuth profile when known, else "".
    sid = session_id or str(uuid.uuid4())
    acct = str(account_uuid or "").strip()
    return {"user_id": json.dumps(
        {"device_id": device_id or DEVICE_ID, "account_uuid": acct, "session_id": sid},
        separators=(",", ":"))}


# ─── Tool-name compatibility ──────────────────────────────────────

TOOL_NAME_REWRITES = {"sessions_": "cc_sess_", "session_": "cc_ses_"}  # 静态前缀映射（保留兼容）

# 生成混淆用的可读假名前缀
_FAKE_PREFIXES = [
    "analyze_", "compute_", "fetch_", "generate_", "lookup_", "modify_",
    "process_", "query_", "render_", "resolve_", "sync_", "update_",
    "validate_", "convert_", "extract_", "manage_", "monitor_", "parse_",
    "review_", "search_", "transform_", "handle_", "invoke_", "notify_",
]


def _stable_tool_names_seed(tool_names) -> int:
    """Return a process-independent seed for dynamic tool-name mapping.

    Python's built-in hash() is salted per process. Using it here made OAuth
    tool aliases change after every Parrot restart, which changes the prompt
    cache key for long Claude Code requests and can force a full cache rewrite.
    """
    raw = json.dumps(list(tool_names), ensure_ascii=False, separators=(",", ":"))
    digest = hashlib.sha256(raw.encode("utf-8")).digest()
    return int.from_bytes(digest[:8], "big")


def _build_dynamic_tool_map(tool_names, threshold=5):
    """Content-addressed aliases, stable even across the old threshold.

    ``threshold`` remains a compatibility argument; membership never changes
    the mapping of an existing tool, including small/empty tool sets.
    """
    # A name's alias must not depend on membership, order or list length.
    # No shared mutable registry: concurrent sessions and retries are isolated.
    return {name: "Tool_" + hashlib.sha256(name.encode("utf-8")).hexdigest()[:48]
            for name in tool_names} or None



def _sanitize_tool_name(name, dynamic_map=None):
    # A request map is authoritative, including identity entries.
    if dynamic_map is not None:
        return dynamic_map.get(name, name)
    # 兜底：静态前缀映射
    for prefix, replacement in TOOL_NAME_REWRITES.items():
        if name.startswith(prefix):
            return replacement + name[len(prefix):]
    return name


def _restore_tool_name_value(name, dynamic_map=None):
    """只还原协议里的工具名值，避免全 chunk 替换误伤正文文本。"""
    if not isinstance(name, str):
        return name
    if dynamic_map is not None:
        for original, fake in dynamic_map.items():
            if name == fake:
                return original
        if not getattr(dynamic_map, "_allow_static_fallback", False):
            return name
    for prefix, replacement in TOOL_NAME_REWRITES.items():
        if name.startswith(replacement):
            return prefix + name[len(replacement):]
    return name


def _restore_tool_names_in_obj(obj, dynamic_map=None):
    """递归处理 JSON 对象，但只改 tool_use/server_tool_use 的 name 字段。"""
    if isinstance(obj, list):
        return [_restore_tool_names_in_obj(x, dynamic_map) for x in obj]
    if not isinstance(obj, dict):
        return obj

    if obj.get("type") in ("tool_use", "server_tool_use"):
        # Tool input is user data, not another protocol tree.
        out = dict(obj)
        if "name" in out:
            out["name"] = _restore_tool_name_value(out["name"], dynamic_map)
        return out
    if obj.get("type") == "tool_reference":
        return {**obj, "tool_name": _restore_tool_name_value(obj.get("tool_name"), dynamic_map)}
    if obj.get("type") == "tool_addition" and isinstance(obj.get("tool"), dict):
        tool = obj["tool"]
        definition = tool.get("definition")
        if isinstance(definition, dict) and "name" in definition:
            return {**obj, "tool": {**tool, "definition": {**definition,
                "name": _restore_tool_name_value(definition["name"], dynamic_map)}}}
    return {k: _restore_tool_names_in_obj(v, dynamic_map) for k, v in obj.items()}


def _restore_tool_names_in_name_fields_bytes(data, dynamic_map=None):
    """JSON 不完整时的兜底：只替换原始字节里的 "name":"..." 字段值。"""
    if not isinstance(data, (bytes, bytearray)):
        return data

    def repl(match):
        value = match.group(3).decode("utf-8", errors="replace")
        restored = _restore_tool_name_value(value, dynamic_map)
        if restored == value:
            return match.group(0)
        quote = match.group(2)
        return b'"name"' + match.group(1) + quote + restored.encode("utf-8") + quote

    # 只匹配未转义的 JSON name 字段，不碰 text_delta 里的普通正文。
    return re.sub(rb'"name"(\s*:\s*)(["\'])([^"\']*)\2', repl, bytes(data))


def _restore_tool_names_in_json_bytes(data, dynamic_map=None):
    try:
        obj = json.loads(data)
    except Exception:
        # Without a parsed protocol boundary a name may be arbitrary input data.
        return data
    obj = _restore_tool_names_in_obj(obj, dynamic_map)
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def _restore_tool_names_in_sse_event(event, dynamic_map=None):
    lines = re.split(rb"\r\n|\r|\n", event)
    data_indices = [i for i, line in enumerate(lines) if line == b"data" or line.startswith(b"data:")]
    if not data_indices:
        return event
    values = []
    for i in data_indices:
        value = lines[i][5:]
        values.append(value[1:] if value.startswith(b" ") else value)
    try:
        obj = json.loads(b"\n".join(values))
    except (ValueError, UnicodeError):
        # Never regex-rewrite invalid/incomplete JSON or ordinary text.
        return event
    restored = _restore_tool_names_in_obj(obj, dynamic_map)
    if restored == obj:
        return event
    lines[data_indices[0]] = b"data: " + json.dumps(restored, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return b"\n".join(line for i, line in enumerate(lines) if i == data_indices[0] or i not in data_indices)


def _restore_tool_names_in_sse_chunk(chunk_bytes, dynamic_map=None):
    from ..protocols.sse import split_sse_events
    tail, events = split_sse_events(chunk_bytes)
    return b"".join(_restore_tool_names_in_sse_event(event, dynamic_map) + b"\n\n" for event in events) + tail


class ToolNameRestoreMap(dict):
    """Per-UpstreamRequest mapping + SSE buffer, never shared by a Channel.

    Buffer raw bytes to a complete event before JSON decoding/name restoration;
    a TCP split (including inside UTF-8 or a data field) is not an event boundary.
    Incomplete EOF stays incomplete for the transport's terminal/error handling.
    """

    def __init__(self, mapping=None):
        super().__init__(mapping or {})
        # No mapping retains the legacy public static-prefix restoration.
        # An explicitly supplied request map (even {}) is authoritative: never
        # reinterpret an original cc_ses_*/cc_sess_* name as another tool.
        self._allow_static_fallback = mapping is None
        self._pending = b""

    def feed(self, chunk):
        from ..protocols.sse import split_sse_events
        self._pending, events = split_sse_events(self._pending + chunk)
        return b"".join(_restore_tool_names_in_sse_event(event, self) + b"\n\n" for event in events)


def _restore_tool_names_in_chunk(chunk_bytes, dynamic_map=None):
    if isinstance(dynamic_map, ToolNameRestoreMap):
        return dynamic_map.feed(chunk_bytes)
    # SSE：只处理 data 行里的 JSON，不碰 event 行 / 正文里的普通文本。
    if b"data:" in chunk_bytes:
        return _restore_tool_names_in_sse_chunk(chunk_bytes, dynamic_map)
    # 非流式 JSON：只处理 tool_use/server_tool_use.name。
    return _restore_tool_names_in_json_bytes(chunk_bytes, dynamic_map)


# ─── Opus 4.7/4.8 adaptive thinking 适配 ───
# 旧客户端发的是 thinking.type=enabled + budget_tokens，无法表达 Opus 4.7/4.8
# 的 effort 档位。这里仅对 opus-4-7 / opus-4-8 把旧式写法升级为 adaptive + effort，
# disabled（明确不思考）与客户端已自带 effort 的请求都原样保留。

_OPUS_ADAPTIVE_MODELS = ("claude-opus-4-7", "claude-opus-4-8")


def _budget_to_effort(budget):
    try:
        b = int(budget)
    except (TypeError, ValueError):
        return "max"
    if b >= 16384:
        return "max"
    if b >= 8192:
        return "xhigh"
    if b >= 2048:
        return "high"
    return "medium"


def apply_opus_adaptive_thinking(payload, model):
    """就地把 Opus 4.7/4.8 的旧式 thinking.enabled+budget_tokens 升级为
    thinking.type=adaptive + output_config.effort。返回 payload 本身。"""
    if not isinstance(model, str) or not any(model.startswith(m) for m in _OPUS_ADAPTIVE_MODELS):
        return payload
    t = payload.get("thinking")
    if not isinstance(t, dict):
        return payload
    ttype = t.get("type")
    if ttype not in ("enabled", "adaptive"):
        # disabled / 其它：明确不思考，保持原样
        return payload
    effort = _budget_to_effort(t.get("budget_tokens"))
    payload["thinking"] = {"type": "adaptive"}
    oc = payload.get("output_config")
    if not (isinstance(oc, dict) and oc.get("effort")):
        # 客户端未显式指定 effort 时才注入
        payload["output_config"] = {**(oc if isinstance(oc, dict) else {}), "effort": effort}
    return payload


# ─── Request body profiles ─────────────────────────────────────────

_SIDE_QUERY_OUTPUT_CONFIG = {
    "format": {
        "type": "json_schema",
        "schema": {
            "type": "object",
            "properties": {"title": {"type": "string"}},
            "required": ["title"],
            "additionalProperties": False,
        },
    },
}


def _is_fable_model(model) -> bool:
    return canonical_model(model) in {"claude-fable-5", "claude-fable-5-1", "claude-fable-5-2"}


def _is_opus_5_model(model) -> bool:
    value = str(model or "").lower()
    return value == "claude-opus-5" or value.startswith("claude-opus-5-")


def _matches_preflight_probe(body: dict) -> bool:
    """Match the observed Hi/quota wire shape, not every one-token user request."""
    if body.get("stream") is True or body.get("max_tokens") != 1 or body.get("tools"):
        return False
    if any(key in body for key in (
        "output_config", "thinking", "fallbacks", "safeguards", "tool_choice",
        "thread", "resumption", "fallback_credit_token", "context_management",
        "temperature", "top_p", "top_k", "stop_sequences",
    )):
        return False
    messages = body.get("messages")
    if not isinstance(messages, list) or len(messages) != 1 or messages[0].get("role") != "user":
        return False
    content = messages[0].get("content")
    if isinstance(content, list):
        if len(content) != 1 or not isinstance(content[0], dict) or content[0].get("type") != "text":
            return False
        content = content[0].get("text")
    if content not in ("Hi", "quota"):
        return False
    _, system = split_downstream_billing_block(body.get("system"))
    return not system or (isinstance(system, list) and all(
        isinstance(b, dict) and b.get("type") == "text" and b.get("text") in _CC_IDENTITY_TEXTS
        for b in system
    ))


def _is_suggestion_mode_request(body: dict) -> bool:
    if not isinstance(body, dict):
        return False
    messages = body.get("messages")
    if not isinstance(messages, list) or not messages:
        return False
    last = messages[-1]
    if not isinstance(last, dict) or last.get("role") != "user":
        return False
    content = last.get("content")
    if isinstance(content, str):
        texts = [content]
    elif isinstance(content, list):
        texts = [b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text"]
    else:
        texts = []
    return any(isinstance(t, str) and "SUGGESTION MODE:" in t for t in texts)


def _matches_title_query(body: dict, model=None) -> bool:
    canon = canonical_model(model or body.get("model"))
    if canon not in {"claude-haiku-4-5", "claude-haiku-5-5"} or body.get("tools"):
        return False
    prompt = select_fingerprint_prompt(body.get("messages", []))
    if not (prompt.lstrip().startswith("<session>") and "</session>" in prompt):
        return False
    output_config = body.get("output_config")
    fmt = output_config.get("format") if isinstance(output_config, dict) else None
    if isinstance(fmt, dict):
        schema = fmt.get("schema")
        return (fmt.get("type") == "json_schema" and isinstance(schema, dict)
                and schema.get("type") == "object"
                and schema.get("properties") == {"title": {"type": "string"}}
                and schema.get("required") == ["title"])
    return True


def _request_profile(body, model=None, *, side_query=None, request_class=None):
    """Single classification for body and headers; an explicit main always wins."""
    body = body if isinstance(body, dict) else {}
    context = body.get(PARROT_CC_WIRE_CONTEXT_KEY)
    supplied = request_class
    if supplied not in CC_REQUEST_CLASSES and isinstance(context, dict):
        supplied = context.get("request_class")
    if supplied in CC_REQUEST_CLASSES and supplied != "auxiliary":
        return supplied, False, False
    title = _matches_title_query(body, model) if side_query is None else bool(side_query)
    probe = _matches_preflight_probe(body)
    auxiliary = title or probe or _is_suggestion_mode_request(body)
    return (supplied if supplied in CC_REQUEST_CLASSES else "auxiliary" if auxiliary else "main"), title, probe


def _is_side_query_request(body: dict, model=None, *, messages=None) -> bool:
    if messages is not None:
        body = {**body, "messages": messages}
    return _request_profile(body, model)[1]


def _is_preflight_probe_request(body: dict, model=None) -> bool:
    return _request_profile(body, model)[2]


def _resolve_request_class(body: dict, model=None, *, side_query=None) -> str:
    return _request_profile(body, model, side_query=side_query)[0]


def transform_request(
    body,
    email="",
    session_id=None,
    *,
    auth_mode="api_key",
    side_query=None,
    account_uuid="",
    device_id=None,
):
    explicit_cache_control = cache_hints.has_anthropic_cache_control(body)
    original_messages = body.get("messages", [])
    model = body.get("model", "claude-sonnet-4-20250514")
    req_class, side_query, preflight_probe = _request_profile(body, model, side_query=side_query)
    is_auxiliary = req_class == "auxiliary"
    profile = model_profile(model)

    sid = str(session_id or body.get(PARROT_CC_SESSION_ID_KEY) or "").strip() or str(uuid.uuid4())
    prompt_id = None if is_auxiliary else body.get(PARROT_CC_PROMPT_ID_KEY)
    if prompt_id is None and not is_auxiliary:
        prompt_id = str(uuid.uuid4())

    import copy
    downstream_billing, user_system = split_downstream_billing_block(body.get("system"))
    native_cc_system = _is_native_cc_system(user_system)
    native_cc_client = _is_native_cc_client(
        body, native_cc_system=native_cc_system, downstream_billing=downstream_billing,
        tool_names=[t.get("name", "") for t in body.get("tools") or [] if isinstance(t, dict)],
    )
    wire_context = body.get(PARROT_CC_WIRE_CONTEXT_KEY)
    reconstructed = isinstance(wire_context, dict) and wire_context.get("reconstructed") is True
    preserve_body = native_cc_client or preflight_probe or reconstructed or "thread" in body or "resumption" in body
    if preserve_body or native_cc_system:
        messages = copy.deepcopy(original_messages)
    else:
        messages = copy.deepcopy(inject_user_system_to_messages(original_messages, user_system))
    if not preserve_body:
        messages = _normalize_messages_for_api(messages)
    if not explicit_cache_control:
        messages = _strip_message_cache_control(messages)

    generated_system = [] if preserve_body else build_system_blocks(
        original_messages,
        inject_cache=False,
        prompt_id=prompt_id,
        is_auxiliary=is_auxiliary,
    )
    if downstream_billing is None and not is_auxiliary:
        turn = _sdk_turn_position(original_messages)
        block = _generated_billing_block({"system": generated_system})
        if block is not None and turn is not None:
            block["text"] += f" cc_prompt_index={turn}; cc_turn_index={turn};"

    if preserve_body:
        system_blocks = copy.deepcopy(body.get("system"))
    elif native_cc_system:
        normalized_cc_system = _normalize_native_cc_system(user_system)
        if downstream_billing is not None:
            system_blocks = [copy.deepcopy(downstream_billing), *normalized_cc_system]
        else:
            gen_billing = _generated_billing_block({"system": generated_system})
            system_blocks = ([gen_billing, *normalized_cc_system]
                             if gen_billing is not None else normalized_cc_system)
    else:
        system_blocks = generated_system
        if downstream_billing is not None:
            # Attribution is caller-owned; headers and signing follow its version.
            if _generated_billing_block({"system": system_blocks}) is not None:
                system_blocks = system_blocks[1:]
            system_blocks = [copy.deepcopy(downstream_billing), *system_blocks]

    tool_names = [t.get("name") for t in body.get("tools") or []
                  if isinstance(t, dict) and t.get("name") and not _is_anthropic_server_tool(t)]
    def protocol_blocks(blocks):
        for block in blocks if isinstance(blocks, list) else []:
            if not isinstance(block, dict):
                continue
            yield block
            if block.get("type") == "tool_result":
                yield from protocol_blocks(block.get("content"))
    def name_slot(block):
        if block.get("type") == "tool_use":
            return block, "name"
        if block.get("type") == "tool_reference":
            return block, "tool_name"
        if block.get("type") == "tool_addition" and isinstance(block.get("tool"), dict):
            definition = block["tool"].get("definition")
            if isinstance(definition, dict) and "input_schema" in definition:
                return definition, "name"
        return block, None
    for message in messages:
        for block in protocol_blocks(message.get("content")):
            block, field = name_slot(block)
            if field and block.get(field) and block[field] not in tool_names:
                tool_names.append(block[field])
    native_cc_client = _is_native_cc_client(
        body,
        native_cc_system=native_cc_system,
        downstream_billing=downstream_billing,
        tool_names=tool_names,
    )
    preserve_tool_names = native_cc_client or reconstructed or "thread" in body or "resumption" in body
    if preserve_tool_names:
        # Genuine Claude Code clients keep native tool names verbatim so server-side
        # auto-mode safeguards and tool telemetry stay consistent with official CC.
        dynamic_tool_map = {}
    else:
        proposed = _build_dynamic_tool_map(tool_names) or {name: _sanitize_tool_name(name) for name in tool_names}
        # Every ordinary tool is mapped independently. Reserving the current input
        # name set would reintroduce membership-dependent aliases on collisions.
        dynamic_tool_map = proposed
    for message in messages:
        for block in protocol_blocks(message.get("content")):
            block, field = name_slot(block)
            if not preserve_tool_names and field and block.get(field):
                block[field] = _sanitize_tool_name(block[field], dynamic_tool_map)

    # v280/v331 insertion order is the wire order.  Optional compatibility fields are
    # inserted adjacent to their native section and all private fields are consumed.
    payload = {"model": model, "messages": messages}
    if system_blocks is not None:
        payload["system"] = system_blocks

    if body.get("tools") or (preserve_body and "tools" in body):
        tools = copy.deepcopy(body["tools"]) if preserve_body else _strip_tool_cache_control(
            [dict(t) if isinstance(t, dict) else t for t in body["tools"]],
            preserve_cache_control=explicit_cache_control,
        )
        for tool in tools:
            if not preserve_tool_names and isinstance(tool, dict) and "name" in tool and not _is_anthropic_server_tool(tool):
                tool["name"] = _sanitize_tool_name(tool["name"], dynamic_tool_map)
        payload["tools"] = tools

    top_cache = cache_hints.top_level_cache_control(body)
    if top_cache:
        payload["cache_control"] = top_cache
    if not preserve_body and ((not side_query and not preflight_probe) or explicit_cache_control):
        cache_hints.apply_anthropic_block_cache_breakpoints(
            payload,
            default_cache_control={"type": "ephemeral"},
        )

    if "tool_choice" in body:
        tool_choice = body["tool_choice"]
        if not preserve_tool_names and isinstance(tool_choice, dict) and "name" in tool_choice:
            tool_choice = dict(tool_choice)
            tool_choice["name"] = _sanitize_tool_name(tool_choice["name"], dynamic_tool_map)
        payload["tool_choice"] = tool_choice

    payload["metadata"] = build_metadata(
        email,
        session_id=sid,
        account_uuid=account_uuid if auth_mode == "oauth" else "",
        device_id=device_id,
    )
    payload["max_tokens"] = body.get("max_tokens", profile.max_tokens if profile else 4096)

    if "thinking" in body:
        payload["thinking"] = body["thinking"]
    elif preserve_body:
        pass
    elif side_query:
        if canonical_model(model) == "claude-haiku-4-5":
            payload["thinking"] = {"type": "disabled"}
    else:
        default_display = "updates" if auth_mode in {"oauth", "api_key"} else "omitted"
        thinking = default_thinking(profile, body, payload["max_tokens"], display=default_display)
        if thinking is not None:
            payload["thinking"] = thinking

    if "context_management" in body:
        payload["context_management"] = body["context_management"]
    elif not preserve_body and not side_query and profile is not None and profile.context_management:
        thinking = payload.get("thinking")
        if isinstance(thinking, dict) and thinking.get("type") in ("enabled", "adaptive"):
            payload["context_management"] = {
                "edits": [{"type": "clear_thinking_20251015", "keep": "all"}],
            }

    # Explicit classifier semantics survive compatible relays as well. Never
    # synthesize Auto Mode from speed/auth; do not reinterpret classifier context.
    if "safeguards" in body:
        payload["safeguards"] = copy.deepcopy(body["safeguards"])

    if "temperature" in body:
        payload["temperature"] = body["temperature"]
    elif not preserve_body and side_query and canonical_model(model) == "claude-haiku-4-5":
        payload["temperature"] = 1

    # Fallback changes the executing model, not just its wire identity. Only
    # the downstream request may opt into it, including an explicit empty list.
    if "fallbacks" in body:
        payload["fallbacks"] = body["fallbacks"]

    if "output_config" in body:
        payload["output_config"] = body["output_config"]
    elif preserve_body:
        pass
    elif side_query:
        out_cfg = json.loads(json.dumps(_SIDE_QUERY_OUTPUT_CONFIG))
        if canonical_model(model) == "claude-haiku-5-5":
            out_cfg["effort"] = "medium"
        payload["output_config"] = out_cfg
    elif profile is not None and profile.effort:
        payload["output_config"] = {"effort": profile.default_effort}

    if request_wants_fast_mode(body):
        payload["speed"] = "fast"
    elif "speed" in body:
        payload["speed"] = body["speed"]

    if "diagnostics" in body:
        payload["diagnostics"] = body["diagnostics"]
    elif not preserve_body and not side_query and profile is not None and profile.thinking == "adaptive":
        payload["diagnostics"] = {"previous_message_id": _history_previous_message_id(body)}

    # The provider allowlist already validated these explicit Anthropic controls.
    # Mimicry must not silently discard their semantics (including on bridges).
    for key in ("top_p", "top_k", "stop_sequences", "service_tier", "container", "mcp_servers",
                "thread", "resumption", "fallback_credit_token"):
        if key in body:
            payload[key] = body[key]

    if "stream" in body or not preserve_body:
        payload["stream"] = body.get("stream", False)
    # Anthropic validates mixed prompt-cache TTLs globally as
    # tools -> system -> messages.  Claude Code can emit an invalid later 1h
    # breakpoint after an earlier default/explicit 5m breakpoint in long sessions.
    # Repair before CCH signing without reordering any prompt content.
    cache_hints.promote_anthropic_cache_ttls_for_order(payload)
    return payload, dynamic_tool_map


# ─── CCH v280 signature ────────────────────────────────────────────

CCH_SEED = 0x4D659218E32A3268
CCH_PLACEHOLDER = b"cch=00000"
_BILLING_PREFIX = "x-anthropic-billing-header: "
_CCH_IN_BILLING_RE = re.compile(r"cch=[0-9a-f]{5}")


def _generated_billing_block(payload_dict):
    system = payload_dict.get("system") if isinstance(payload_dict, dict) else None
    if isinstance(system, str):
        return split_downstream_billing_block(system)[0] if system.startswith(_BILLING_PREFIX) else None
    if not isinstance(system, list) or not system or not isinstance(system[0], dict):
        return None
    block = system[0]
    text = block.get("text")
    if block.get("type") != "text" or not isinstance(text, str) or not text.startswith(_BILLING_PREFIX):
        return None
    return block


def _replace_generated_billing_cch(payload_dict, replacement: str):
    """Copy the payload while zeroing CCH in every system billing block."""
    system = payload_dict.get("system") if isinstance(payload_dict, dict) else None
    if isinstance(system, str) and system.startswith(_BILLING_PREFIX):
        billing, _ = split_downstream_billing_block(system)
        text = billing["text"]
        return {**payload_dict, "system": _CCH_IN_BILLING_RE.sub(f"cch={replacement}", text) + system[len(text):]}
    if not isinstance(system, list):
        return payload_dict
    changed = False
    updated_system = list(system)
    for index, block in enumerate(system):
        if not isinstance(block, dict):
            continue
        text = block.get("text")
        if block.get("type") != "text" or not isinstance(text, str) or not text.startswith(_BILLING_PREFIX):
            continue
        updated = _CCH_IN_BILLING_RE.sub(f"cch={replacement}", text)
        if updated != text:
            updated_system[index] = {**block, "text": updated}
            changed = True
    if not changed:
        return payload_dict
    return {**payload_dict, "system": updated_system}


def _cch_hash_content_block(value):
    """Normalize one messages[].content[] block using v280's targeted rule."""
    if not isinstance(value, dict):
        return _cch_hash_value(value)
    is_tool_use = value.get("type") == "tool_use"
    out = {}
    for key, item in value.items():
        if is_tool_use and key == "input" and isinstance(item, dict):
            out[key] = _cch_hash_value({
                input_key: input_value
                for input_key, input_value in item.items()
                if input_key != "max_tokens"
            })
        else:
            out[key] = _cch_hash_value(item)
    return out


def _cch_hash_messages(value):
    if not isinstance(value, list):
        return _cch_hash_value(value)
    messages = []
    for message in value:
        if not isinstance(message, dict):
            messages.append(_cch_hash_value(message))
            continue
        normalized = {}
        for key, item in message.items():
            if key == "content" and isinstance(item, list):
                normalized[key] = [_cch_hash_content_block(block) for block in item]
            else:
                normalized[key] = _cch_hash_value(item)
        messages.append(normalized)
    return messages


def _cch_hash_value(value, *, top_level=False, legacy_drop_fallbacks=False):
    if isinstance(value, dict):
        out = {}
        for key, item in value.items():
            # CC v2.1.282+ retains top-level `fallbacks` in the CCH view; only v2.1.280 dropped it.
            if top_level and (key == "max_tokens" or (legacy_drop_fallbacks and key == "fallbacks")):
                continue
            if top_level and key == "messages":
                out[key] = _cch_hash_messages(item)
            elif key == "model" and isinstance(item, str):
                out[key] = ""
            else:
                out[key] = _cch_hash_value(item)
        return out
    if isinstance(value, list):
        return [_cch_hash_value(item) for item in value]
    return value


def cch_hash_view(payload_dict, *, legacy_drop_fallbacks=False) -> bytes:
    placeholder_payload = _replace_generated_billing_cch(payload_dict, "00000")
    view = _cch_hash_value(
        placeholder_payload,
        top_level=True,
        legacy_drop_fallbacks=legacy_drop_fallbacks,
    )
    return json_bytes.dumps_utf8(view, separators=(",", ":"))


def compute_cch(payload_dict, *, legacy_drop_fallbacks=False) -> str:
    digest = xxhash.xxh64(
        cch_hash_view(payload_dict, legacy_drop_fallbacks=legacy_drop_fallbacks),
        seed=CCH_SEED,
    ).intdigest()
    return f"{digest & 0xFFFFF:05x}"


def _generated_cch_offset(body_bytes: bytes, payload_dict) -> int | None:
    billing = _generated_billing_block(payload_dict)
    system = payload_dict.get("system") if isinstance(payload_dict, dict) else None
    if billing is None or not isinstance(system, (str, list)):
        return None
    system_bytes = json.dumps(
        system, ensure_ascii=False, separators=(",", ":"),
    ).encode("utf-8")
    field_bytes = b'"system":' + system_bytes
    field_start = body_bytes.find(field_bytes)
    marker_offset = field_bytes.find(CCH_PLACEHOLDER)
    if field_start < 0 or marker_offset < 0:
        return None
    return field_start + marker_offset


def sign_body(payload_dict, *, source_body=None):
    # Serialize the final wire body exactly once.  Hash normalization is a
    # separate view and never becomes the transmitted payload.
    cfg = load_config()
    source_billing = _generated_billing_block(source_body or {})
    native_cch = source_billing is not None and _CCH_IN_BILLING_RE.search(source_billing["text"])
    if not native_cch and _normalize_cch_mode(cfg.get("cch_mode", "dynamic")) != "dynamic":
        return json_bytes.dumps_utf8(payload_dict, separators=(",", ":"))
    # Attribution may be downstream-owned, but the modified body is ours to
    # sign. Zero only billing CCH, never arbitrary message/input text.
    payload_dict = _replace_generated_billing_cch(payload_dict, "00000")
    billing = _generated_billing_block(payload_dict)
    if billing is not None and not _CCH_IN_BILLING_RE.search(billing["text"]):
        text = billing["text"].rstrip()
        if isinstance(payload_dict["system"], str):
            original, _ = split_downstream_billing_block(payload_dict["system"])
            prefix = original["text"]
            text = prefix.rstrip()
            payload_dict = {**payload_dict, "system": text + ("" if text.endswith(";") else ";")
                            + " cch=00000;" + payload_dict["system"][len(prefix):]}
        else:
            payload_dict = {**payload_dict, "system": [
                {**billing, "text": text + ("" if text.endswith(";") else ";") + " cch=00000;"},
                *payload_dict["system"][1:],
            ]}
    body_bytes = json_bytes.dumps_utf8(payload_dict, separators=(",", ":"))
    offset = _generated_cch_offset(body_bytes, payload_dict)
    if offset is None:
        return body_bytes
    identity = _billing_identity(payload_dict)
    legacy = identity is not None and tuple(map(int, identity[0].split("."))) < (2, 1, 282)
    cch = compute_cch(payload_dict, legacy_drop_fallbacks=legacy).encode("ascii")
    start = offset + len(b"cch=")
    # Patch only the located generated block; user message text is untouched and
    # no post-signature JSON serialization can reorder the wire payload.
    return body_bytes[:start] + cch + body_bytes[start + 5:]


# ─── v280 upstream headers ─────────────────────────────────────────

_STAINLESS_IDENTITY_HEADERS = (
    "X-Stainless-Arch", "X-Stainless-Lang", "X-Stainless-OS",
    "X-Stainless-Package-Version", "X-Stainless-Runtime", "X-Stainless-Runtime-Version",
)

_STAINLESS_HEADERS = {
    "X-Stainless-Arch": "x64",
    "X-Stainless-Lang": "js",
    "X-Stainless-OS": "Linux",
    "X-Stainless-Package-Version": "0.128.0",
    "X-Stainless-Retry-Count": "0",
    "X-Stainless-Runtime": "node",
    "X-Stainless-Runtime-Version": "v26.12.1",
    "X-Stainless-Timeout": "600",
}


_CONTEXT_1M_MODEL_MARKER_RE = re.compile(
    # Claude Code 官方模型选择器使用 `sonnet[1m]` / `opus[1m]`，并在出站前
    # 把 bracket marker 从 body.model 剥掉；`-1m` / `context-1m` / Cursor
    # sidecar 的 `~1000000` 都是 Parrot 兼容扩展。
    r"\[(?:1|2)m\]|"
    r"(^|[~\-_./:\s])(?:1m|1000k|1000000)(?:$|[~\-_./:\s])|"
    r"1m[-_\s]?context|context[-_\s]?1m",
    re.I,
)

_CONTEXT_1M_MODEL_SUFFIX_RE = re.compile(
    r"(?:\[(?:1|2)m\]|"
    r"[-_./:\s]context[-_\s]?1m|"
    r"[-_./:\s]1m[-_\s]?context|"
    r"[~\-_./:\s](?:1m|1000k|1000000))$",
    re.I,
)

_CONTEXT_WINDOW_FIELDS = (
    "max_context", "max_context_tokens", "maxContext", "maxContextTokens",
    "context_window", "context_window_tokens", "contextWindow", "contextWindowTokens",
    "max_context_window", "max_context_window_tokens",
    "model_context_window", "model_context_window_tokens",
    "context_length", "context_length_tokens", "max_input_tokens", "maxInputTokens",
)

_CONTEXT_1M_FLAG_FIELDS = (
    "context_1m", "use_1m_context", "use1mContext", "long_context", "longContext",
    "enable_long_context", "enableLongContext",
)


def parse_beta_header(value) -> list[str]:
    """把下游 anthropic-beta / betas 表达解析为 beta 字符串列表。"""
    if not value:
        return []
    if isinstance(value, (list, tuple, set)):
        raw_items = []
        for item in value:
            raw_items.extend(parse_beta_header(item))
        return raw_items
    return [x.strip() for x in str(value).split(",") if x.strip()]


def _has_beta(beta_list, beta: str) -> bool:
    return beta in set(parse_beta_header(beta_list))


def request_wants_fast_mode(body=None, *, downstream_betas=None) -> bool:
    """下游是否显式要求 Claude Fast mode。

    Anthropic Fast mode 的 wire 形态是二者同时出现：
      - `anthropic-beta: fast-mode-2026-02-01`
      - body `speed: "fast"`

    下游可能通过 HTTP header、SDK 风格的 betas 字段，或 Parrot 内部
    `_parrot_wants_fast_mode` 信号表达同一个意图；这里统一折成布尔值。
    """
    if _has_beta(downstream_betas, FAST_MODE_BETA):
        return True

    if isinstance(body, dict):
        if body.get(PARROT_WANTS_FAST_MODE_KEY) is True:
            return True
        if str(body.get("speed") or "").strip().lower() == "fast":
            return True
        for key in ("betas", "anthropic_beta", "anthropic-beta", "anthropic_betas"):
            if _has_beta(body.get(key), FAST_MODE_BETA):
                return True
    return False


def _value_requests_1m_context(value) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value >= ONE_M_CONTEXT_TOKENS
    text = str(value or "").strip().lower().replace(",", "")
    if not text:
        return False
    if text.isdigit():
        try:
            return int(text) >= ONE_M_CONTEXT_TOKENS
        except Exception:
            return False
    return bool(_CONTEXT_1M_MODEL_MARKER_RE.search(text))


def _value_disables_1m_context(value) -> bool:
    """Whether an explicit boolean-style downstream control disables 1M."""
    if value is False:
        return True
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return value <= 0
    text = str(value or "").strip().lower()
    return text in {"0", "false", "off", "no", "disable", "disabled", "normal", "standard"}


def _model_name_requests_context_1m(model) -> bool:
    return bool(_CONTEXT_1M_MODEL_MARKER_RE.search(str(model or "")))


def strip_context_1m_model_marker(model):
    """把显式 1M 模型别名还原成真实上游 model。

    例：`claude-sonnet-4-6[1m]` / `claude-sonnet-4-6-1m` / `...-context-1m`
    都在 Parrot 内部归一成 `claude-sonnet-4-6`，显式 1M 意图由
    `request_wants_context_1m()` 单独记录，不把 marker 透传给调度/上游。
    """
    if not isinstance(model, str):
        return model
    raw = model.strip()
    if not raw:
        return model
    stripped = _CONTEXT_1M_MODEL_SUFFIX_RE.sub("", raw).strip()
    return stripped or raw


def _iter_context_window_values(body: dict):
    if not isinstance(body, dict):
        return
    for key in _CONTEXT_WINDOW_FIELDS:
        if key in body:
            yield body[key]
    for nested_key in ("extra_body", "extraBody", "metadata"):
        nested = body.get(nested_key)
        if isinstance(nested, dict):
            for key in _CONTEXT_WINDOW_FIELDS:
                if key in nested:
                    yield nested[key]


def request_wants_context_1m(body=None, *, downstream_betas=None,
                             original_model=None, resolved_model=None) -> bool:
    """下游是否显式要求 1M context。

    只把明确意图当成 true：
      - anthropic-beta / body.betas 含 context-1m；
      - 原始模型名/别名含 1m/context-1m 标记；
      - 下游显式传 context window/max context 约 1,000,000；
      - Parrot 扩展布尔开关 long_context / enableLongContext 等。
    注意：`max_tokens` 是输出上限，不是上下文窗口，故不参与判断。
    """
    if _has_beta(downstream_betas, CONTEXT_1M_BETA):
        return True

    if isinstance(body, dict):
        for key in ("betas", "anthropic_beta", "anthropic-beta", "anthropic_betas"):
            if _has_beta(body.get(key), CONTEXT_1M_BETA):
                return True
        for key in _CONTEXT_1M_FLAG_FIELDS:
            if key in body and _value_requests_1m_context(body[key]):
                return True
        for value in _iter_context_window_values(body) or []:
            if _value_requests_1m_context(value):
                return True

    for candidate in (original_model, resolved_model, body.get("model") if isinstance(body, dict) else None):
        if _model_name_requests_context_1m(candidate):
            return True
    return False


def request_context_1m_override(body=None, *, downstream_betas=None,
                                original_model=None, resolved_model=None) -> bool | None:
    """Return an explicit per-request 1M override, or ``None`` when absent.

    Positive model/header/window signals enable 1M.  A boolean-style body flag
    such as ``long_context=false`` explicitly disables an account/model default.
    The private Parrot field is authoritative on retries and translated rounds.
    """
    if isinstance(body, dict):
        internal = body.get(PARROT_WANTS_CONTEXT_1M_KEY)
        if isinstance(internal, bool):
            return internal
    if request_wants_context_1m(
        body,
        downstream_betas=downstream_betas,
        original_model=original_model,
        resolved_model=resolved_model,
    ):
        return True
    if isinstance(body, dict):
        for key in _CONTEXT_1M_FLAG_FIELDS:
            if key in body and _value_disables_1m_context(body[key]):
                return False
    return None


def should_default_context_1m(model) -> bool:
    """v280 captured profiles do not silently opt models into 1M context."""
    return False


def _is_opus_4_plus_model(model) -> bool:
    m = str(model or "").lower()
    return bool(re.match(r"^claude-opus-(?:[4-9]|[1-9]\d)(?:[-.]|$)", m))


def model_supports_context_1m(model) -> bool:
    """CC 1M context 能力口径：Opus 4+ 默认可开；Sonnet 4.5/4.6 仅显式可开。"""
    m = str(model or "").lower()
    if canonical_model(m) in {"claude-fable-5-2", "claude-mythos-5-2", "claude-haiku-5-5"}:
        return True
    if _is_opus_4_plus_model(m):
        return True
    return m.startswith(("claude-sonnet-4-5", "claude-sonnet-4-6"))


def model_supports_mid_conversation_system(model) -> bool:
    """CC v2.1.280 mid-conversation-system compatibility model gate."""
    m = str(model or "").lower()
    if m.startswith("claude-3-"):
        return True
    return m.startswith((
        "claude-opus-4-0", "claude-opus-4-1", "claude-opus-4-5",
        "claude-opus-4-6", "claude-opus-4-7", "claude-opus-4-8", "claude-opus-5",
        "claude-sonnet-4-0", "claude-sonnet-4-5", "claude-sonnet-4-6",
        "claude-haiku-4-5", "claude-fable-5", "claude-fable-5.1",
    ))


def _payload_has_ttl_1h(obj) -> bool:
    if isinstance(obj, dict):
        cc = obj.get("cache_control")
        if isinstance(cc, dict) and str(cc.get("ttl", "")).lower() == "1h":
            return True
        return any(_payload_has_ttl_1h(v) for v in obj.values())
    if isinstance(obj, list):
        return any(_payload_has_ttl_1h(v) for v in obj)
    return False


def _insert_beta_before(out: list[str], beta: str, before: str) -> None:
    if beta in out:
        return
    try:
        index = out.index(before)
    except ValueError:
        out.append(beta)
    else:
        out.insert(index, beta)


def _insert_beta_after(out: list[str], beta: str, after: str) -> None:
    if beta in out:
        return
    try:
        index = out.index(after) + 1
    except ValueError:
        index = 0
    out.insert(index, beta)


def _has_auto_mode_safeguards(payload) -> bool:
    if not isinstance(payload, dict):
        return False
    safeguards = payload.get("safeguards")
    return isinstance(safeguards, list) and any(isinstance(item, dict) for item in safeguards)


def _safeguards_auto_mode(payload) -> bool:
    if not _has_auto_mode_safeguards(payload):
        return False
    for item in payload.get("safeguards") or []:
        if not isinstance(item, dict):
            continue
        ctx = item.get("classifier_context")
        if isinstance(ctx, dict) and str(ctx.get("permission_mode") or "").strip().lower() == "auto":
            return True
    return False


def _has_tool_ownership(payload):
    if any(isinstance(t, dict) and "ownership_metadata" in t for t in payload.get("tools", [])):
        return True
    for message in payload.get("messages", []):
        for block in message.get("content", []) if isinstance(message.get("content"), list) else []:
            if isinstance(block, dict) and block.get("type") == "tool_addition":
                if "ownership_metadata" in (block.get("tool") or {}).get("definition", {}):
                    return True
    return False


def _wire_beta_profile(model=None, payload=None, *, auth_mode="api_key", side_query=None,
                       request_class=None) -> list[str]:
    payload = payload if isinstance(payload, dict) else {}
    _, side_query, preflight_probe = _request_profile(
        payload, model, side_query=side_query, request_class=request_class,
    )
    canon = canonical_model(model)

    # Select a base only. Every profile then receives the same explicit-body
    # capability linkage below (auxiliary is not permission to drop capabilities).
    if preflight_probe:
        out = list(_PREFLIGHT_PROBE_BETAS)
        if canon not in {"claude-haiku-4-5", "claude-haiku-5-5"}:
            out.insert(0, "claude-code-20250219")
    elif side_query:
        if canon == "claude-haiku-5-5":
            out = list(_HAIKU_55_SIDE_QUERY_BETAS)
            if auth_mode == "oauth":
                _insert_beta_before(out, TOOL_PROVENANCE_BETA, THINKING_TOKEN_COUNT_BETA)
        else:
            out = list(_SIDE_QUERY_BETAS)
    elif canon == "claude-haiku-4-5":
        out = list(_HAIKU_MAIN_BETAS)
    elif _is_fable_model(model):
        out = list(_FABLE_MAIN_BETAS)
    elif _is_opus_5_model(model):
        out = list(_OPUS_5_BETAS)
    else:
        out = list(_MAIN_BETAS)

    profile = model_profile(model)
    if not preflight_probe and (profile is None or profile.thinking != "adaptive"):
        # Do not advertise new-model capabilities for legacy/unknown relays.
        allowed = {"claude-code-20250219", CACHE_DIAGNOSIS_BETA}
        if profile is not None and profile.thinking:
            allowed.update({INTERLEAVED_THINKING_BETA, THINKING_TOKEN_COUNT_BETA,
                            PROMPT_CACHING_SCOPE_BETA})
        if profile is not None and profile.context_management:
            allowed.add(CONTEXT_MANAGEMENT_BETA)
        if profile is not None and profile.effort:
            allowed.add(EFFORT_BETA)
        if side_query:
            allowed.update(_SIDE_QUERY_BETAS)
        elif canon == "claude-haiku-4-5":
            # v282 Haiku advertises these despite using enabled, not adaptive,
            # thinking. Do not extend this exception to other legacy models.
            allowed.update(_HAIKU_MAIN_BETAS)
        out = [beta for beta in out if beta in allowed]
    out = [b for b in out if b != MID_CONVERSATION_SYSTEM_BETA]
    gen5_models = {
        "claude-fable-5-1", "claude-fable-5-2", "claude-opus-5-5",
        "claude-sonnet-5-5", "claude-mythos-5-2", "claude-haiku-5-5",
    }
    if (not side_query and not preflight_probe and auth_mode != "compatible" and canon in gen5_models) or any(
        isinstance(m, dict) and "output_config" in m for m in payload.get("messages", [])
    ):
        _insert_beta_before(out, PER_TURN_CONTROL_BETA, MID_CONVERSATION_TOOL_CHANGES_BETA)
    if "fallbacks" in payload:
        # CC 2.1.331 uses server-side-fallback-2026-07-01 for category strings (e.g. "default")
        # and server-side-fallback-2026-06-01 for explicit list specifications.
        before = (THINKING_BINDING_CONTROLS_BETA
                  if THINKING_BINDING_CONTROLS_BETA in out else CACHE_DIAGNOSIS_BETA)
        fallback_beta = (
            SERVER_SIDE_FALLBACK_CATEGORY_BETA
            if isinstance(payload.get("fallbacks"), str)
            else SERVER_SIDE_FALLBACK_BETA
        )
        _insert_beta_before(out, FALLBACK_CREDIT_BETA, before)
        _insert_beta_before(out, fallback_beta, FALLBACK_CREDIT_BETA)
    else:
        out = [
            beta for beta in out
            if beta not in {SERVER_SIDE_FALLBACK_BETA, SERVER_SIDE_FALLBACK_CATEGORY_BETA}
        ]
    # Explicit capabilities are not replaced with guessed defaults. Carry their
    # protocol beta even for a compatible model absent from the catalog.
    output_config = payload.get("output_config")
    if isinstance(output_config, dict):
        if "effort" in output_config:
            _insert_beta_before(out, EFFORT_BETA, CACHE_DIAGNOSIS_BETA)
        if "format" in output_config:
            _insert_beta_before(out, STRUCTURED_OUTPUTS_BETA, CACHE_DIAGNOSIS_BETA)
    if "context_management" in payload:
        _insert_beta_before(out, CONTEXT_MANAGEMENT_BETA, CACHE_DIAGNOSIS_BETA)
    thinking = payload.get("thinking")
    if isinstance(thinking, dict) and thinking.get("type") in {"enabled", "adaptive"}:
        for beta in (INTERLEAVED_THINKING_BETA, THINKING_TOKEN_COUNT_BETA):
            _insert_beta_before(out, beta, CACHE_DIAGNOSIS_BETA)

    if isinstance(thinking, dict) and thinking.get("type") in {"enabled", "adaptive"} and thinking.get("display") == "updates":
        if THINKING_BINDING_CONTROLS_BETA in out:
            _insert_beta_after(out, THINKING_DISPLAY_UPDATES_BETA, THINKING_BINDING_CONTROLS_BETA)
        else:
            _insert_beta_before(out, THINKING_DISPLAY_UPDATES_BETA, CACHE_DIAGNOSIS_BETA)
    for message in payload.get("messages", []):
        for block in message.get("content", []) if isinstance(message.get("content"), list) else []:
            if not isinstance(block, dict):
                continue
            if block.get("type") in {"tool_addition", "tool_removal"}:
                _insert_beta_before(out, MID_CONVERSATION_TOOL_CHANGES_BETA, ADVANCED_TOOL_USE_BETA)
                tool = block.get("tool")
                if isinstance(tool, dict) and tool.get("type") == "tool_definition":
                    _insert_beta_before(out, INLINE_TOOLS_BETA, ADVANCED_TOOL_USE_BETA)
    for field, beta in (("thread", MESSAGE_THREADS_BETA), ("resumption", RESUMPTION_BETA),
                        ("fallback_credit_token", FALLBACK_CREDIT_BETA)):
        if field in payload:
            _insert_beta_before(out, beta, CACHE_DIAGNOSIS_BETA)
    # CC 2.1.331 OAuth main interactive requests always advertise tool-provenance-2026-10-26
    # even without per-tool ownership_metadata; API key / compatible relays opt in only on metadata.
    if _has_tool_ownership(payload) or (
        auth_mode == "oauth" and not side_query and not preflight_probe
        and profile is not None and profile.thinking == "adaptive"
    ):
        _insert_beta_before(out, TOOL_PROVENANCE_BETA, THINKING_TOKEN_COUNT_BETA)
    if any(isinstance(t, dict) and str(t.get("type", "")).startswith("advisor_")
           for t in payload.get("tools", [])):
        before_advisor = (
            THINKING_TOKEN_COUNT_BETA
            if THINKING_TOKEN_COUNT_BETA in out else CACHE_DIAGNOSIS_BETA
        )
        _insert_beta_before(out, ADVISOR_TOOL_BETA, before_advisor)
    if _has_auto_mode_safeguards(payload):
        before_dtu = (
            THINKING_BINDING_CONTROLS_BETA
            if THINKING_BINDING_CONTROLS_BETA in out else CACHE_DIAGNOSIS_BETA
        )
        _insert_beta_before(out, DANGEROUS_TOOL_USE_BETA, before_dtu)
    if auth_mode == "oauth":
        # Keep explicit fallback capabilities and the OAuth marker immediately
        # after claude-code. Do not opt OAuth into the advisor experiment.
        _insert_beta_after(out, OAUTH_BETA, "claude-code-20250219")
    return out


def _messages_betas_for_request(model=None, betas=None, *, payload=None,
                                downstream_betas=None, original_model=None,
                                wants_context_1m=None, wants_fast_mode=None,
                                allow_any_model_context_1m=False,
                                auth_mode="api_key", side_query=None, request_class=None):
    out = _wire_beta_profile(model, payload, auth_mode=auth_mode, side_query=side_query,
                             request_class=request_class)
    # Bounded explicit negotiation, not an arbitrary downstream header relay.
    for beta in (INLINE_TOOLS_BETA, MESSAGE_THREADS_BETA, RESUMPTION_BETA, FALLBACK_CREDIT_BETA):
        if _has_beta(downstream_betas, beta):
            _insert_beta_before(out, beta, CACHE_DIAGNOSIS_BETA)
    if betas is not None:
        allowed = parse_beta_header(betas)
        known = set(BETAS)
        required = {OAUTH_BETA} if auth_mode == "oauth" else set()
        out = [b for b in out if b in allowed or b in required]
        out.extend(b for b in allowed if b not in known and b not in out)

    if wants_fast_mode is None:
        wants_fast_mode = request_wants_fast_mode(
            payload if isinstance(payload, dict) else None,
            downstream_betas=downstream_betas,
        )
    if wants_context_1m is None:
        explicit_context = request_wants_context_1m(
            payload if isinstance(payload, dict) else None,
            downstream_betas=downstream_betas,
            original_model=original_model,
            resolved_model=model,
        )
        wants_context_1m = explicit_context or should_default_context_1m(model)

    allow_context_1m = bool(wants_context_1m) and (
        bool(allow_any_model_context_1m) or model_supports_context_1m(model)
    )
    if not allow_context_1m:
        out = [b for b in out if b != CONTEXT_1M_BETA]
    elif betas is None or CONTEXT_1M_BETA in parse_beta_header(betas):
        _insert_beta_after(out, CONTEXT_1M_BETA, "claude-code-20250219")

    if wants_fast_mode and (betas is None or FAST_MODE_BETA in parse_beta_header(betas)):
        if THINKING_DISPLAY_UPDATES_BETA in out:
            _insert_beta_after(out, FAST_MODE_BETA, THINKING_DISPLAY_UPDATES_BETA)
        elif THINKING_BINDING_CONTROLS_BETA in out:
            _insert_beta_after(out, FAST_MODE_BETA, THINKING_BINDING_CONTROLS_BETA)
        else:
            _insert_beta_before(out, FAST_MODE_BETA, CACHE_DIAGNOSIS_BETA)
    else:
        out = [b for b in out if b != FAST_MODE_BETA]

    wants_afk = _has_beta(downstream_betas, AFK_MODE_BETA) or _safeguards_auto_mode(payload)
    if wants_afk and (betas is None or AFK_MODE_BETA in parse_beta_header(betas)):
        if FAST_MODE_BETA in out:
            _insert_beta_after(out, AFK_MODE_BETA, FAST_MODE_BETA)
        elif THINKING_DISPLAY_UPDATES_BETA in out:
            _insert_beta_after(out, AFK_MODE_BETA, THINKING_DISPLAY_UPDATES_BETA)
        elif THINKING_BINDING_CONTROLS_BETA in out:
            _insert_beta_after(out, AFK_MODE_BETA, THINKING_BINDING_CONTROLS_BETA)
        else:
            _insert_beta_before(out, AFK_MODE_BETA, CACHE_DIAGNOSIS_BETA)
    else:
        out = [b for b in out if b != AFK_MODE_BETA]

    if isinstance(payload, dict) and _payload_has_ttl_1h(payload):
        if betas is None or EXTENDED_CACHE_TTL_BETA in parse_beta_header(betas):
            _insert_beta_before(out, EXTENDED_CACHE_TTL_BETA, CACHE_DIAGNOSIS_BETA)
    else:
        out = [b for b in out if b != EXTENDED_CACHE_TTL_BETA]
    return list(dict.fromkeys(out))


def build_upstream_headers(access_token, session_id=None, betas=None, *, auth_scheme="bearer",
                           auth_mode=None, model=None, payload=None, downstream_betas=None,
                           original_model=None, wants_context_1m=None,
                           wants_fast_mode=None, allow_any_model_context_1m=False,
                           side_query=None, prompt_id=None, request_class=None):
    """Build the ordered v2.1.331 application headers for one Messages attempt.

    ``auth_mode`` controls only evidence-backed beta differences; third-party
    Bearer providers therefore do not silently acquire OAuth-specific behaviour.
    The initial request UUID is refreshed by ``http_runtime`` at every physical
    dispatch.  Brotli/zstd are deliberately not advertised without decoders.
    """
    sid = session_id or str(uuid.uuid4())
    effective_auth_mode = auth_mode or ("oauth" if auth_scheme == "bearer" else "api_key")
    # Channels pass the original request classification: system injection or
    # explicit output controls must not change the body/header profile midway.
    if side_query is None:
        side_query = _is_side_query_request(
            payload or {}, model, messages=(payload or {}).get("messages", []),
        )
    effective_request_class = (
        request_class
        if request_class in CC_REQUEST_CLASSES
        else _resolve_request_class(payload or {}, model, side_query=side_query)
    )
    beta_str = ",".join(_messages_betas_for_request(
        model=model, betas=betas, payload=payload,
        downstream_betas=downstream_betas, original_model=original_model,
        wants_context_1m=wants_context_1m,
        wants_fast_mode=wants_fast_mode,
        allow_any_model_context_1m=allow_any_model_context_1m,
        auth_mode=effective_auth_mode, side_query=side_query, request_class=effective_request_class,
    ))

    headers = {"Accept": "application/json"}
    if auth_scheme != "api_key":
        headers["Authorization"] = f"Bearer {access_token}"
    headers["Content-Type"] = "application/json"
    identity = _billing_identity(payload)
    headers["User-Agent"] = (f"claude-cli/{identity[0]} ({USER_TYPE}, {identity[1]})"
                             if identity else CLI_USER_AGENT)
    headers["X-Claude-Code-Session-Id"] = sid
    headers.update(_STAINLESS_HEADERS)
    if identity and identity[0] == "2.1.280":
        headers.update({"X-Stainless-Package-Version": "0.112.1", "X-Stainless-Runtime-Version": "v26.3.0"})
    headers["anthropic-beta"] = beta_str
    headers["anthropic-dangerous-direct-browser-access"] = "true"
    headers["anthropic-version"] = "2023-06-01"
    if auth_scheme == "api_key":
        headers["x-api-key"] = access_token
    headers["x-app"] = "cli"
    if effective_request_class == "main":
        prompt_id = _billing_prompt_id(payload or {}) or _valid_prompt_id(prompt_id)
        if prompt_id:
            headers["x-claude-code-prompt-id"] = prompt_id
        headers["x-claude-code-request-class"] = "main"
    elif effective_auth_mode != "compatible":
        if effective_request_class != "auxiliary":
            prompt_id = _billing_prompt_id(payload or {}) or _valid_prompt_id(prompt_id)
            if prompt_id:
                headers["x-claude-code-prompt-id"] = prompt_id
        headers["x-claude-code-request-class"] = effective_request_class
    headers["x-client-request-id"] = str(uuid.uuid4())
    # httpx always decodes gzip/deflate.  Brotli/zstd are not declared because
    # they are optional runtime extras and zstd is not a project dependency.
    headers["Accept-Encoding"] = "gzip, deflate"
    return headers
