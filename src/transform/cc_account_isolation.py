"""Account-local outbound attribution for the two CC Messages builders.

The source contains logical downstream identity. Allocation happens only after
selecting the actual credential; nothing here changes functional Claude state.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import hmac
import json
import logging
import re
import secrets
import time
import uuid

from .. import state_db

SOURCE = "_parrot_cc_isolation_source"
_SEED_DOMAIN = "claude_device_seed"
_SESSIONS = "claude_wire_sessions"
_MAX_SESSIONS = 512
_MAX_TURNS = 256
_MAX_PROMPTS = 256
_MAX_REFS = 256
_IDLE_SECONDS = 7 * 86400
_TOUCH_INTERVAL = 60
_LOG = logging.getLogger(__name__)
# Standalone builder calls (without a started app) cannot persist state. They
# still never emit the caller's IDs or the old public process-wide device ID.
_STANDALONE_SEED = secrets.token_bytes(32)
_BILLING = re.compile(r"(?:^|(?<=\r))([ \t]*x-anthropic-billing-header:[ \t]*)([^\r\n]*)", re.I | re.M)
_FIELD = re.compile(r"^(\s*)(cc_prompt_id|cc_prompt_index|cc_turn_index|cc_prev_req|cc_prev_msg|cc_prev_prompt_index|cc_prev_turn_index)\s*=\s*(.*?)\s*$", re.I)
_MSG_FIELDS = ("id", "messageId", "message_id")
_REQ_FIELDS = ("requestId", "request_id")


def _hash(*parts) -> str:
    encoded = json.dumps(parts, ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()


def _ref(value, prefix):
    return value if isinstance(value, str) and re.fullmatch(prefix + r"_[A-Za-z0-9_-]{1,120}", value) else ""


def _derived_uuid(namespace: str, purpose: str, value: str) -> str:
    return str(uuid.uuid5(uuid.UUID(namespace), purpose + ":" + value))


@dataclass(frozen=True)
class History:
    prompt: str
    turn: str
    previous: str
    resume: str


def _resume_ref(token):
    return _hash('resumption', token) if isinstance(token, str) and token else ''


def _history(body):
    from .cc_mimicry import _is_sdk_prompt, _prompt_identity_view
    messages = body.get("messages") or []
    thread = body.get("thread")
    anchor = _ref(thread.get("previous_message_id"), "msg") if isinstance(thread, dict) else ""
    projection = []
    prompt_end = 0
    prompt_branch = previous = ""
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        content = msg.get("content")
        if (msg.get("role") == "assistant" and msg.get("model") != "<synthetic>"
                and not any(msg.get(k) for k in ("isApiErrorMessage", "isVirtual", "isSynthetic"))):
            previous = _ref(msg.get("id"), "msg") or previous
        # Use content and role only: annotations/IDs do not create a new turn.
        projection.append(_prompt_identity_view({"role": msg.get("role"), "content": content}))
        if _is_sdk_prompt(msg) and not any(msg.get(k) for k in ("isMeta", "isVirtual", "isCompactSummary")):
            prompt_end, prompt_branch = len(projection), previous
    diagnostics = body.get("diagnostics")
    diagnostic_parent = _ref(diagnostics.get("previous_message_id"), "msg") if isinstance(diagnostics, dict) else ""
    prompt_parent = anchor or prompt_branch or (diagnostic_parent if prompt_end == len(projection) else "")
    prompt = _hash("prompt", projection[:prompt_end], prompt_parent) if prompt_end else ""
    branch = previous = anchor or previous or diagnostic_parent
    # An opaque continuation is not forwarded by this module. Its presence
    # can distinguish two logical wire turns without copying the actual token.
    resume = body.get("resumption")
    token = resume.get("token") if isinstance(resume, dict) else None
    return History(prompt, _hash("turn", projection, branch, token), previous, _resume_ref(token))


@dataclass(frozen=True)
class Source:
    principal: str
    session: str
    explicit_prompt: str
    history: History | None
    nonce: str
    position: tuple[int, int] | None = None
    human: bool = True


def source(body, principal: str, ingress: str) -> Source:
    from . import cc_mimicry as cc
    billing, _ = cc.split_downstream_billing_block(body.get("system"))
    text = billing.get("text", "") if billing else ""
    fields = {}
    for name, value in re.findall(r"\b(cc_prompt_index|cc_turn_index|cc_turn_origin)=([^;]+)", text):
        fields.setdefault(name, value)
    position = None
    try:
        p, t = int(fields["cc_prompt_index"]), int(fields["cc_turn_index"])
        if 0 <= p <= t <= 10_000_000 and t >= 1:
            position = (p, t)
    except (KeyError, ValueError):
        pass
    origin = fields.get("cc_turn_origin")
    human = origin.strip() == "human" if origin is not None else not (position and position[0] == 0)
    return Source(principal, str(body.get(cc.PARROT_CC_SESSION_ID_KEY) or uuid.uuid4()),
                  cc._billing_prompt_id(body) or cc._valid_prompt_id(body.get(cc.PARROT_CC_PROMPT_ID_KEY)) or "",
                  _history(body) if ingress == "anthropic" else None, str(uuid.uuid4()), position, human)


@dataclass(frozen=True)
class Dispatch:
    scope: str
    session: str
    prompt_key: str
    turn_key: str
    prompt: str
    device: str
    prompt_index: int | None
    turn_index: int | None
    # No provider IDs or credentials are stored here, only per-session hashes.
    refs: dict
    sequence_key: str = ""

    def position_for(self, value):
        value = _ref(value, "msg")
        seen = self.refs.get(_hash(value)) if value else None
        if seen and seen[1] and len(seen) >= 5:
            return seen[3], seen[4]
        return None

    def allows(self, value, prefix, *, original=False):
        value = _ref(value, prefix)
        seen = self.refs.get(_hash(value)) if value else None
        return bool(seen and (seen[2] == self.turn_key if original else seen[1]))


def _device_seed(store):
    record = store.get(_SEED_DOMAIN, "root")
    if record is None:
        record = store._mutate(_SEED_DOMAIN, lambda rows: rows.setdefault("root", {"seed": secrets.token_hex(32)}))
    return bytes.fromhex(record["seed"])


def _touch(row, now):
    # Coalesce retry/auxiliary/response-only activity to avoid flushing the
    # entire runtime snapshot for every otherwise unchanged dispatch.
    if now - row["touched"] >= _TOUCH_INTERVAL:
        row["touched"] = now


def _turn_number(reservation):
    return reservation[0] if isinstance(reservation, list) else reservation


def _prompt_recency(reservation):
    # Old snapshots recorded only the prompt's insertion index.
    return (reservation[1], reservation[0]) if isinstance(reservation, list) else (0, reservation)


def _reserve_turn(row, prompt, turn, now, *, human=True):
    prompts, turns = row["prompts"], row["turns"]
    # Rows from before eviction could use their size as a counter. Read them
    # without rotating the session and start maintaining high-water marks.
    row.setdefault("prompt_total", len(prompts))
    row.setdefault("turn_total", len(turns))
    previous_turn = turns.get(turn)
    previous_prompt = prompts.get(prompt)
    prompt_index = (previous_turn[1] if isinstance(previous_turn, list)
                    else previous_prompt[0] if isinstance(previous_prompt, list) else previous_prompt)
    if prompt_index is None:
        row["prompt_total"] += int(human)
        prompt_index = row["prompt_total"]
    if previous_turn is None:
        row["turn_total"] += 1
        turn_index = row["turn_total"]
        row["touched"] = max(row["touched"], now)
    else:
        turn_index = _turn_number(previous_turn)
    turns[turn] = [turn_index, prompt_index]
    prompts[prompt] = [prompt_index, row["turn_total"]]
    if len(turns) > _MAX_TURNS:
        # Snapshot JSON sorts keys; recency must not depend on dict order.
        del turns[min(turns, key=lambda key: _turn_number(turns[key]))]
    if len(prompts) > _MAX_PROMPTS:
        del prompts[min(prompts, key=lambda key: _prompt_recency(prompts[key]))]
    return prompt_index, turn_index


def allocate(body, origin: Source, account: str, *, auxiliary: bool) -> Dispatch:
    history = origin.history or _history(body)
    logical_prompt = origin.explicit_prompt or history.prompt
    scope = _hash("cc-wire-scope-v1", origin.principal, account, origin.session)
    try:
        store = state_db.get_store()
    except RuntimeError:
        device = hmac.digest(_STANDALONE_SEED, account.encode(), "sha256").hex()
        sid = _derived_uuid(origin.nonce, "standalone-session", scope)
        return Dispatch(scope, sid, "", "", _derived_uuid(sid, "prompt", logical_prompt), device,
                        None if auxiliary else int(origin.human), None if auxiliary else 1, {})
    device = hmac.digest(_device_seed(store), account.encode(), "sha256").hex()
    now = time.time()

    def reserve(rows):
        row = rows.get(scope)
        if not row or row.get("sequence_version") != 2 or row["touched"] + _IDLE_SECONDS < now:
            if scope not in rows and len(rows) >= _MAX_SESSIONS:
                oldest, _ = min(rows.peek_items(), key=lambda pair: pair[1]["touched"])
                del rows[oldest]
            row = {"id": str(uuid.uuid4()), "sequence_version": 2,
                   "touched": now, "prompts": {}, "turns": {}, "refs": {}}
        local = row["refs"].get(_hash(history.previous)) if history.previous else None
        resumed = row["refs"].get(history.resume) if history.resume else None
        # Tool-only and resume inputs can continue the original prompt, but
        # only using a prior response observed in THIS account/session.
        key = ((resumed[0] if resumed else "") or logical_prompt
               or (local[0] if local and local[1] else "") or history.turn)
        turn = _hash(key, history.turn)
        # CC turnPosition belongs to an input turn, not each model/tool cycle.
        # Keep the model-call key separate for refusal/fallback correlation.
        inherited = resumed or (local if not logical_prompt and local and local[1] else None)
        if inherited and len(inherited) >= 6:
            sequence = inherited[5]
        elif origin.position is not None:
            sequence = _hash("input-turn", key, origin.position[1])
        else:
            sequence = _hash("input-turn", key)
        _touch(row, now)
        prompt_index, turn_index = (None, None) if auxiliary else _reserve_turn(
            row, key, sequence, now, human=origin.human)
        rows[scope] = row
        sid = row["id"]
        return Dispatch(scope, sid, key, turn, _derived_uuid(sid, "prompt", key), device,
                        prompt_index, turn_index, row["refs"], sequence)

    dispatch = store._mutate(_SESSIONS, reserve)
    # A reservation is persisted before wire send, including repeat callers
    # racing with the first allocation. A backup recovery discards this domain.
    store.flush("runtime", strict=True)
    return dispatch


def observe(dispatch, headers, response=None, *, success=False):
    if not isinstance(dispatch, Dispatch):
        return
    response = response or {}
    request_id = _ref(headers.get("request-id") or headers.get("x-request-id"), "req")
    message_id = _ref(response.get("id"), "msg") if success else ""
    refs = [_hash(value) for value in (request_id, message_id) if value]
    details = response.get("stop_details")
    if isinstance(details, dict):
        for name in ("resumption_token", "resumption"):
            token = details.get(name)
            tag = _resume_ref(token.get("token") if isinstance(token, dict) else token)
            if tag:
                refs.append(tag)
    try:
        store = state_db.get_store()

        def remember(rows):
            row = rows.get(dispatch.scope)
            if not row or row["id"] != dispatch.session:
                return  # a late reply of an expired/evicted session
            _touch(row, time.time())
            for key in refs:
                old = row["refs"].get(key)
                if old and (old[2] != dispatch.turn_key or old[1] or not success):
                    continue
                row["refs"][key] = [dispatch.prompt_key, success, dispatch.turn_key,
                                    dispatch.prompt_index, dispatch.turn_index, dispatch.sequence_key]
            while len(row["refs"]) > _MAX_REFS:
                del row["refs"][next(iter(row["refs"]))]
            rows[dispatch.scope] = row

        store._mutate(_SESSIONS, remember)
    except Exception:
        _LOG.warning("Claude outbound predecessor ownership could not be saved", exc_info=True)


def _billing_text(text, dispatch):
    def rewrite(match):
        counters = ({"cc_prompt_id": dispatch.prompt, "cc_prompt_index": dispatch.prompt_index,
                     "cc_turn_index": dispatch.turn_index} if dispatch.prompt_index is not None else {})
        fields = [_FIELD.fullmatch(part) for part in match[2].split(";")]
        previous = next((field[3] for field in fields if field and field[2].lower() == "cc_prev_msg"), "")
        position = dispatch.position_for(previous)
        if position is not None and all(isinstance(value, int) for value in position):
            counters.update(cc_prev_msg=previous, cc_prev_prompt_index=position[0], cc_prev_turn_index=position[1])
        kept = []
        predecessor = False
        for part in match[2].split(";"):
            field = _FIELD.fullmatch(part)
            if not field:
                if part.strip():
                    kept.append(part)
                continue
            key = field[2].lower()
            if key == "cc_prev_req":
                if not predecessor and dispatch.allows(field[3], "req"):
                    kept.append(f"{field[1]}{key}={field[3]}")
                    predecessor = True
            elif key in counters:
                kept.append(f"{field[1]}{key}={counters.pop(key)}")
        kept.extend(f" {key}={value}" for key, value in counters.items())
        return match[1] + (";".join(kept).lstrip() + ";" if kept else "")

    # Preserve surrounding prose byte for byte, including multiline systems.
    return _BILLING.sub(rewrite, text)


def isolate_payload(payload, dispatch: Dispatch):
    system = payload.get("system")
    if isinstance(system, str):
        payload["system"] = _billing_text(system, dispatch)
    elif isinstance(system, list):
        payload["system"] = [
            {**block, "text": _billing_text(block["text"], dispatch)}
            if isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str)
            else _billing_text(block, dispatch) if isinstance(block, str) else block for block in system
        ]
    diagnostics = payload.get("diagnostics")
    if isinstance(diagnostics, dict) and "previous_message_id" in diagnostics:
        diagnostics = dict(diagnostics)
        if diagnostics["previous_message_id"] is not None and not dispatch.allows(diagnostics["previous_message_id"], "msg"):
            diagnostics.pop("previous_message_id")
        if diagnostics:
            payload["diagnostics"] = diagnostics
        else:
            payload.pop("diagnostics", None)
    for msg in payload.get("messages") or []:
        if isinstance(msg, dict):
            for fields, prefix in ((_MSG_FIELDS, "msg"), (_REQ_FIELDS, "req")):
                for field in fields:
                    if msg.get(field) is not None and not dispatch.allows(msg[field], prefix):
                        msg.pop(field)


def isolate_fallback_context(body, dispatch: Dispatch):
    from .cc_mimicry import PARROT_CC_WIRE_CONTEXT_KEY
    context = body.get(PARROT_CC_WIRE_CONTEXT_KEY)
    fallback = context.get("fallback_headers") if isinstance(context, dict) else None
    if not isinstance(fallback, dict):
        return
    known = dict(fallback)
    for key in ("x-cc-original-request-id", "x-cc-fallback-latched-by"):
        value = fallback.get(key)
        if value and (key == "x-cc-original-request-id" or _ref(value, "req")):
            if not dispatch.allows(value, "req", original=True):
                known.pop(key)
    body[PARROT_CC_WIRE_CONTEXT_KEY] = {**context, "fallback_headers": known}
