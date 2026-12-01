"""Bounded, tenant/account-scoped association for top-level Hub requests."""
from __future__ import annotations

import hashlib
import json
import threading
import time
import uuid
from collections import OrderedDict
from dataclasses import dataclass, field

_CONTEXT_KEY = "_parrot_antigravity_context"
TTL_SECONDS = 6 * 3600
MAX_SESSIONS = 4096
MAX_RESPONSES = 8192
MAX_CHAINS = 8192
_guard = threading.RLock()


def _digest(*parts: str) -> str:
    return hashlib.sha256(json.dumps(parts, separators=(",", ":")).encode()).hexdigest()


def _execution_uuid(cascade: str, index: int) -> str:
    digest = bytearray(hashlib.sha256(f"execution:{cascade}:{index}".encode("utf-8")).digest()[:16])
    digest[6] = (digest[6] & 0x0F) | 0x40
    digest[8] = (digest[8] & 0x3F) | 0x80
    return str(uuid.UUID(bytes=bytes(digest)))


def _model_family_flags(model: str, model_provider: str) -> tuple[bool, bool]:
    provider = str(model_provider or "").strip().upper()
    if provider == "MODEL_PROVIDER_ANTHROPIC":
        return True, True
    if provider == "MODEL_PROVIDER_GOOGLE":
        return False, False
    if provider:
        return False, True
    lowered = str(model or "").strip().lower()
    if "claude" in lowered:
        return True, True
    if lowered.startswith("gemini-"):
        return False, False
    return False, True


@dataclass
class _Session:
    owner: str
    key: str
    model: str
    cascade: str = field(default_factory=lambda: str(uuid.uuid4()))
    trajectory: str = field(default_factory=lambda: str(uuid.uuid4()))
    round: int = -1
    step: int = 0
    execution: int = -1
    next_events: int = 1
    touched: float = field(default_factory=time.monotonic)


@dataclass
class _Round:
    session: _Session
    index: int
    execution: int = 0


@dataclass
class RequestContext:
    anchor: str = ""
    nonce: str = field(default_factory=lambda: str(uuid.uuid4()))
    rounds: dict[tuple[str, str], _Round] = field(default_factory=dict)

    def __deepcopy__(self, memo):
        return self  # Retries of one logical request share round allocation.


@dataclass(frozen=True)
class RequestIdentity:
    owner: str
    session_key: str
    cascade: str
    trajectory: str
    round: int
    step: int
    epoch_ms: int
    model_enum: str
    model: str = ""
    model_provider: str = ""
    last_execution_id: str = ""

    @property
    def request_id(self) -> str:
        return f"agent/{self.cascade}/{self.epoch_ms}/{self.trajectory}/{self.step}"

    def labels(self) -> dict[str, str]:
        if not self.model_enum:
            return {}
        used_claude, used_non_gemini = _model_family_flags(self.model, self.model_provider)
        out = {
            "cascade_id": self.cascade,
            "root_cascade_id": self.cascade,
            "trajectory_id": self.trajectory,
            "trajectory_source": "CORTEX_TRAJECTORY_SOURCE_INTERACTIVE_CASCADE",
            "request_id": f"{self.trajectory}-{self.round}",
            "last_step_index": str(self.step - 1),
            "model_enum": self.model_enum,
            "used_claude": "true" if used_claude else "false",
            "used_claude_conservative": "true" if used_claude else "false",
            "used_non_gemini_model": "true" if used_non_gemini else "false",
        }
        if self.last_execution_id:
            out["last_execution_id"] = self.last_execution_id
        return out


_sessions: OrderedDict[str, _Session] = OrderedDict()
_responses: OrderedDict[str, tuple[str, str, float]] = OrderedDict()
_chains: OrderedDict[str, tuple[str, str, float]] = OrderedDict()


def _responses_items(body: dict | None) -> list[dict]:
    if not isinstance(body, dict):
        return []
    raw = body.get("input")
    if isinstance(raw, list):
        return [item for item in raw if isinstance(item, dict)]
    if isinstance(raw, str) and raw:
        return [{"role": "user", "content": raw}]
    return []


def history_progress(body: dict | None) -> tuple[int, int]:
    """Estimate prior (rounds, steps) from a Responses-shaped request body."""
    items = [
        item for item in _responses_items(body)
        if item.get("role") not in {"system", "developer"}
    ]
    if len(items) < 3:
        return 0, 0
    prior = items[:-1]
    assistant_turns = sum(
        1 for item in prior
        if item.get("role") == "assistant" or item.get("type") == "function_call"
    )
    return max(1, assistant_turns), len(prior)


def history_execution_info(body: dict | None) -> tuple[int, bool]:
    """Return (execution_index, is_new_user_turn) matching Hub 2.36.0 semantics.

    Only user-authored turns advance execution; tool-result continuations stay
    on the preceding execution so last_execution_id appears starting at the
    second user prompt in a cascade.
    """
    items = [
        item for item in _responses_items(body)
        if item.get("role") not in {"system", "developer"}
    ]
    if not items:
        return 0, False
    user_turns = sum(
        1 for item in items
        if item.get("role") == "user" and item.get("type") != "function_call_output"
    )
    last = items[-1]
    is_user_turn = last.get("role") == "user" and last.get("type") != "function_call_output"
    return max(0, user_turns - 1), is_user_turn


def _chain_content(content) -> list:
    from ..providers.antigravity_codec import _part_from_content_item

    out = []
    parts = content if isinstance(content, list) else [content] if isinstance(content, str) else []
    for value in parts:
        if isinstance(value, str):
            value = {"type": "text", "text": value}
        elif isinstance(value, dict):
            if value.get("type") in {"input_text", "output_text", "text"}:
                value = {"type": "text", "text": str(value.get("text") or "")}
            elif value.get("type") in {"input_image", "output_image", "image_url"}:
                part = _part_from_content_item(value)
                if part and "inlineData" in part:
                    value = {"type": "image", **part["inlineData"]}
        if isinstance(value, dict) and value.get("type") == "text":
            if not value["text"]:
                continue
            if out and isinstance(out[-1], dict) and out[-1].get("type") == "text":
                out[-1]["text"] += value["text"]
                continue
        out.append(value)
    return out


def _chain_items(items: list[dict], *, ingress: str, namespace_tool_map=None) -> list[dict]:
    from ..fingerprint import _normalize_resp_item
    from ..openai.transform.responses_to_anthropic import restore_output_item
    from ..providers.antigravity_codec import _parse_args

    normalized = []
    assistant_content = []
    assistant_calls = []

    def flush_chat_turn():
        if assistant_content:
            normalized.append({"role": "assistant", "content": _chain_content(assistant_content)})
            assistant_content.clear()
        normalized.extend(assistant_calls)
        assistant_calls.clear()

    for item in items:
        if not isinstance(item, dict):
            continue
        if not item.get("namespace") and namespace_tool_map is not None:
            item = restore_output_item(item, namespace_tool_map)
        value = _normalize_resp_item(item)
        if value is None:
            continue
        if "role" in value:
            value["content"] = _chain_content(value.get("content"))
        if value.get("type") == "function_call":
            # The wire consumes protobuf Structs, not the client JSON spelling.
            value["arguments"] = _parse_args(item.get("arguments"))
            if item.get("namespace"):
                value["namespace"] = item["namespace"]
        if ingress == "chat":
            # Chat aggregates assistant text and replays its calls separately;
            # the Chat message cannot express their original interleaving.
            if value.get("role") == "assistant":
                assistant_content.extend(value["content"])
                continue
            if value.get("type") == "function_call":
                assistant_calls.append(value)
                continue
            flush_chat_turn()
        normalized.append(value)
    flush_chat_turn()
    return normalized


def _chain_digest(body: dict | None, items: list[dict]) -> str:
    return _digest(json.dumps(
        {"instructions": (body or {}).get("instructions") or "", "input": items},
        sort_keys=True, ensure_ascii=False, separators=(",", ":"),
    ))


def history_chain_query(body: dict | None, *, ingress: str = "responses", namespace_tool_map=None) -> str:
    """Match the complete history before the current user/tool-result batch."""
    items = _chain_items(_responses_items(body), ingress=ingress, namespace_tool_map=namespace_tool_map)
    end = len(items)
    while end and (items[end - 1].get("role") == "user"
                   or items[end - 1].get("type") == "function_call_output"):
        end -= 1
    if end == len(items) or not end:
        return ""
    last = items[end - 1]
    if last.get("role") != "assistant" and last.get("type") != "function_call":
        return ""
    return _chain_digest(body, items[:end])


def history_chain_write(body: dict | None, response: dict | None, *, ingress: str = "responses",
                        namespace_tool_map=None) -> str:
    if not isinstance(response, dict):
        return ""
    items = _responses_items(body)
    output = response.get("output")
    if not items or not isinstance(output, list) or not output:
        return ""
    normalized_output = _chain_items(output, ingress=ingress)
    if not normalized_output:
        return ""
    if ingress == "chat":
        return _chain_digest(body, _chain_items(items + output, ingress=ingress))
    # Responses output already contains public namespaces. Normalize the
    # prepared input in that same space without reinterpreting output names.
    normalized_input = _chain_items(items, ingress=ingress, namespace_tool_map=namespace_tool_map)
    return _chain_digest(body, normalized_input + normalized_output)


def _session_anchor(body: dict) -> str:
    from ..cache_hints import anthropic_session_id
    session = anthropic_session_id(body)
    if session:
        return session
    if body.get("previous_response_id"):
        return ""  # The channel validates Store ownership before using this link.
    injected = body.get("_internal_injected_fields")
    if isinstance(injected, list) and "prompt_cache_key" in injected:
        return ""
    key = body.get("prompt_cache_key")
    return key.strip() if isinstance(key, str) else ""


def ensure_context(body: dict) -> dict:
    if isinstance(body.get(_CONTEXT_KEY), RequestContext):
        return body
    return {**body, _CONTEXT_KEY: RequestContext(anchor=_session_anchor(body))}


def context_of(body: dict) -> RequestContext:
    value = body.get(_CONTEXT_KEY)
    return value if isinstance(value, RequestContext) else RequestContext(anchor=_session_anchor(body))


def _prune(now: float) -> None:
    while _sessions:
        first = next(iter(_sessions))
        if len(_sessions) <= MAX_SESSIONS and now - _sessions[first].touched < TTL_SECONDS:
            break
        _sessions.popitem(last=False)
    while _responses:
        first = next(iter(_responses))
        if len(_responses) <= MAX_RESPONSES and now - _responses[first][2] < TTL_SECONDS:
            break
        _responses.popitem(last=False)
    while _chains:
        first = next(iter(_chains))
        if len(_chains) <= MAX_CHAINS and now - _chains[first][2] < TTL_SECONDS:
            break
        _chains.popitem(last=False)


def next_attempt(
    context: RequestContext, *, principal: str, account: str, base_url: str,
    model: str, anchor: str = "", previous_response_id: str = "", model_enum: str = "",
    model_provider: str = "", chain_query: str = "", history_rounds: int = 0,
    history_steps: int = 0, history_execution: int | None = None, is_user_turn: bool = False,
) -> RequestIdentity:
    owner = _digest(principal, account, base_url)
    now = time.monotonic()
    with _guard:
        _prune(now)
        round_key = (owner, model)
        current = context.rounds.get(round_key)
        if current is None:
            # A missing tenant/anchor never merges callers by their opening text.
            key = _digest(owner, "anchor", anchor) if principal and anchor else _digest(owner, "request", context.nonce)
            session = None
            if principal and previous_response_id and not anchor:
                linked = _responses.get(_digest(owner, previous_response_id))
                if linked:
                    candidate = _sessions.get(linked[0])
                    if candidate and candidate.cascade == linked[1] and candidate.model == model:
                        session = candidate
                        key = candidate.key
            if session is None and principal and chain_query and not anchor:
                linked = _chains.get(_digest(owner, model, chain_query))
                if linked:
                    candidate = _sessions.get(linked[0])
                    if candidate and candidate.cascade == linked[1] and candidate.model == model:
                        session = candidate
                        key = candidate.key
            if session is None:
                session = _sessions.get(key)
            if session is None or session.model != model:
                init_step = max(0, int(history_steps)) if history_steps > 0 else 0
                init_exec = max(0, int(history_execution)) if history_execution is not None else -1
                session = _Session(
                    owner=owner, key=key, model=model,
                    step=init_step, execution=init_exec,
                )
                _sessions[key] = session
            else:
                if session.round >= 0:
                    session.step += session.next_events
                if is_user_turn:
                    session.execution = max(0, session.execution + 1)
                elif session.execution < 0:
                    session.execution = 0
            if history_steps > 0:
                session.step = max(session.step, int(history_steps))
            if history_execution is not None:
                session.execution = max(session.execution, int(history_execution))
            elif session.execution < 0:
                session.execution = 0
            session.next_events = 1
            session.round += 1
            current = _Round(session, session.round, session.execution)
            context.rounds[round_key] = current
        session = current.session
        session.step += 1
        session.touched = now
        if _sessions.get(session.key) is session:
            _sessions.move_to_end(session.key)
        last_exec_id = _execution_uuid(session.cascade, current.execution - 1) if current.execution > 0 else ""
        identity = RequestIdentity(
            owner, session.key, session.cascade, session.trajectory,
            current.index, session.step, int(time.time() * 1000), model_enum,
            model=model, model_provider=model_provider, last_execution_id=last_exec_id,
        )
        _prune(now)
        return identity


def complete_response(
    identity: RequestIdentity,
    response: dict,
    *,
    request_body: dict | None = None, ingress: str = "responses", namespace_tool_map=None,
) -> None:
    if response.get("status") not in {"completed", "incomplete"}:
        return
    events = sum(item.get("type") == "function_call" for item in response.get("output", []) if isinstance(item, dict))
    chain_fp = (history_chain_write(request_body, response, ingress=ingress, namespace_tool_map=namespace_tool_map)
                if request_body is not None else "")
    now = time.monotonic()
    with _guard:
        session = _sessions.get(identity.session_key)
        if session is not None and session.cascade == identity.cascade:
            if session.round == identity.round:
                session.next_events = max(1, events)
            if chain_fp:
                ckey = _digest(identity.owner, session.model, chain_fp)
                linked = _chains.get(ckey)
                # Identical histories from independent sessions are ambiguous.
                if linked is not None and linked[:2] != (session.key, session.cascade):
                    _chains[ckey] = ("", "", now)
                else:
                    _chains[ckey] = (session.key, session.cascade, now)
                _chains.move_to_end(ckey)
                _prune(now)


def remember_response(response_id: str, identity: RequestIdentity) -> None:
    now = time.monotonic()
    with _guard:
        _prune(now)
        session = _sessions.get(identity.session_key)
        if session is None or session.cascade != identity.cascade:
            return
        key = _digest(identity.owner, response_id)
        _responses[key] = (session.key, session.cascade, now)
        _responses.move_to_end(key)
        _prune(now)


def clear_for_tests() -> None:
    from . import opaque_replay
    opaque_replay.clear_for_tests()
    with _guard:
        _sessions.clear()
        _responses.clear()
        _chains.clear()
