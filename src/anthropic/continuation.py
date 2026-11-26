"""Claude continuation ownership and full-history recovery over the existing store."""
from __future__ import annotations

import copy
import hashlib
import json
import logging
import re
from dataclasses import dataclass, field
from typing import Any

from .. import affinity, channel_state
from ..openai import store
from .recovery_identity import account_identity, is_claude_oauth
from .recovery_state import MessageState, container_id, live_container

_log = logging.getLogger(__name__)
_FIELDS = ("thread", "resumption", "fallback_credit_token")
_OWNER = "_parrot_claude_recovery_owner"
_REQUIRED_OWNER = "_parrot_claude_required_owner"
_INHERITED = "_parrot_claude_inherited_state"
_ANCESTOR = "_parrot_claude_resume_ancestor"
_PRIVATE = {_OWNER, _REQUIRED_OWNER, _INHERITED, _ANCESTOR}


def ingress_body(body: dict) -> dict:
    return {key: value for key, value in body.items() if key not in _PRIVATE}

# CC 2.1.331 qX compares this template by full equality.
REPORTING_SYSTEM = '# Reporting outcomes\n\nReport what actually happened, not what you intended. When you say something is done, sent, saved, fixed, or verified, that claim must rest on a result you observed in this session — tool output, the file as it now reads, the page as it now loads — not on what the step should have produced. If you did not check, say you did not check. If any step failed, was skipped, or came back different from what you expected, say so in the first sentence of your report, before anything else, even when the rest of the work succeeded. Never quietly work around a failure in a way that makes it look resolved; a problem the user can see is recoverable, one your summary hides is not. When you stop before the task is complete, your first line says so plainly and names what is left. Do not describe partial work as done, and do not let a summary read as more certain than the evidence behind it.'


class ContinuationError(ValueError):
    status = 400
    err_type = "invalid_request_error"
    scope = "request"

    @property
    def message(self):
        return str(self)


@dataclass
class ContinuationPlan:
    owner: str = ""
    portable: dict | None = None
    required: bool = False
    refs: list[str] = field(default_factory=list)
    local: dict | None = None


def _key(body: dict, principal: str, kind: str, value: str) -> str:
    material = json.dumps([principal, kind, value], separators=(",", ":"))
    return "claude-continuation:" + hashlib.sha256(material.encode()).hexdigest()


def _refs(body: dict, principal: str) -> list[str]:
    refs = []
    thread = body.get("thread")
    if isinstance(thread, dict) and isinstance(thread.get("previous_message_id"), str):
        refs.append(_key(body, principal, "message", thread["previous_message_id"]))
    resume = body.get("resumption")
    token = resume.get("token") if isinstance(resume, dict) else None
    if isinstance(token, str) and token:
        refs.append(_key(body, principal, "token", token))
    credit = body.get("fallback_credit_token")
    if isinstance(credit, str) and credit:
        refs.append(_key(body, principal, "token", credit))
    cid = container_id(body.get("container"))
    if cid:
        refs.append(_key(body, principal, "container", cid))
    return refs


def _lookup(ref: str, principal: str):
    try:
        return store.lookup(ref, api_key_name=principal)
    except (store.ResponseNotFound, store.ResponseExpired, store.ResponseForbidden):
        return None


def _record_request(record) -> dict | None:
    if record and record.input_items:
        item = record.input_items[0]
        if isinstance(item, dict) and item.get("type") == "claude_request":
            return item.get("body") if isinstance(item.get("body"), dict) else None
    return None


def _system_blocks(value) -> list:
    from ..transform.cc_mimicry import split_downstream_billing_block
    billing, rest = split_downstream_billing_block(value)
    blocks = [{"type": "text", "text": rest}] if isinstance(rest, str) and rest else rest or []
    return copy.deepcopy(([billing] if billing else []) + blocks)


def _turn_system_kind(block) -> str:
    text = block.get("text", "") if isinstance(block, dict) else ""
    if isinstance(text, str) and text.startswith("x-anthropic-billing-header:"):
        return "billing"
    if text == REPORTING_SYSTEM:
        return "reporting"
    return ""


def _restore_system(body: dict, previous: dict, full: dict) -> None:
    current = _system_blocks(body.get("system"))
    if "system" in body and (not current or any(not _turn_system_kind(block) for block in current)):
        full["system"] = copy.deepcopy(body["system"])
        return
    if "system" not in previous and "system" not in body:
        return
    blocks = _system_blocks(previous.get("system"))
    for block in blocks:
        if _turn_system_kind(block) == "billing":
            block["text"] = re.sub(
                r"\s*cc_(?:prev_req|prompt_id|turn_origin|prompt_index|turn_index)=[^;]*;",
                "", block["text"],
            )
            prompt_id = body.get("_parrot_cc_prompt_id")
            if prompt_id:
                block["text"] += f" cc_prompt_id={prompt_id};"
    for block in current:
        kind = _turn_system_kind(block)
        index = next((i for i, old in enumerate(blocks) if _turn_system_kind(old) == kind), None)
        if index is not None:
            blocks[index] = copy.deepcopy(block)
        elif kind == "billing":
            blocks.insert(0, copy.deepcopy(block))
        else:
            blocks.append(copy.deepcopy(block))
    full["system"] = blocks


def _metadata(record) -> dict:
    return next((item for item in (record.input_items if record else [])
                 if isinstance(item, dict) and item.get("type") == "claude_recovery"), {})


def _owner(record, ref: str) -> str:
    if record:
        # Pre-snapshot records still supply complete history, but their channel
        # generation is not proof that a present credential owns an opaque ref.
        return _metadata(record).get("owner") or "legacy:" + str(record.channel_key)
    bound = affinity.get(ref)
    return str(bound.get("prompt_cache_key") or "legacy:" + bound["channel_key"]) if bound else ""


def _resume_record(body: dict, principal: str):
    resume = body.get("resumption")
    token = resume.get("token") if isinstance(resume, dict) else None
    return _lookup(_key(body, principal, "token", token), principal) if token else None


def _resume_matches(body: dict, record) -> bool:
    previous = _record_request(record)
    if not previous:
        return False
    thread = body.get("thread")
    if isinstance(thread, dict) and thread.get("type") == "continue":
        return (not body.get("messages") and thread.get("previous_message_id") in _metadata(record).get("message_ids", []))
    blocks = record.output_items[0].get("content", []) if record.output_items else []
    expected = previous.get("messages", []) + ([{"role": "assistant", "content": blocks}] if blocks else [])
    return body.get("messages") == expected


def _container_for(body: dict, record) -> object:
    observed = _metadata(record).get("state", {}).get("container")
    current = body.get("container")
    if current and container_id(current) != container_id(observed):
        return current
    return observed or current or (_record_request(record) or {}).get("container")


def _server_bound(value) -> bool:
    if isinstance(value, list):
        return any(_server_bound(item) for item in value)
    if not isinstance(value, dict):
        return False
    kind = str(value.get("type") or "")
    return (kind == "container_upload" or "code_execution" in kind
            or (kind == "server_tool_use" and "code_execution" in str(value.get("name") or ""))
            or any(_server_bound(item) for item in value.values() if isinstance(item, (dict, list))))


def _restore_fields(body: dict, previous: dict, full: dict) -> None:
    _restore_system(body, previous, full)
    if "tools" not in body and "tools" in previous:
        full["tools"] = copy.deepcopy(previous["tools"])


def _reconstruct(body: dict, record, *, resuming: bool = False) -> dict | None:
    previous = _record_request(record)
    thread = body.get("thread")
    meta = _metadata(record)
    if not previous or not isinstance(thread, dict) or thread.get("type") != "continue":
        return None
    if not record.output_items or not isinstance(record.output_items[0], dict):
        return None
    assistant = record.output_items[0]
    if assistant.get("role") != "assistant" or not isinstance(assistant.get("content"), list):
        return None
    if meta and (not meta.get("state", {}).get("valid") or (not resuming and not meta.get("complete"))):
        return None
    full = copy.deepcopy(body)
    full[_INHERITED] = copy.deepcopy(meta)
    # _0s: replay only complete blocks, keeping the open partial in private state.
    blocks = assistant["content"]
    full["messages"] = copy.deepcopy(previous.get("messages", [])) + (
        [{"role": "assistant", "content": copy.deepcopy(blocks)}] if blocks or not resuming else []
    ) + ([] if resuming else copy.deepcopy(body.get("messages", [])))
    _restore_fields(body, previous, full)
    full.pop("thread", None)
    # Enabling future resumption without a token is a request option, not an
    # account-bound reference. Keep it when rebuilding on a healthy account.
    if not resuming and isinstance(full.get("resumption"), dict) and full["resumption"].get("token"):
        full.pop("resumption", None)
    container = _container_for(body, record)
    if container_id(container):
        # _0s/S0s only auto-inherit a server-observed, unexpired container.
        live = live_container(container)
        if live:
            full["container"] = live
        elif resuming or "container" not in body:
            full.pop("container", None)
    return full


def plan(body: dict, principal: str, candidates: list[tuple[Any, str]]) -> ContinuationPlan:
    refs = _refs(body, principal)
    if not refs:
        thread = body.get("thread")
        if isinstance(thread, dict) and thread.get("type") == "create":
            portable = copy.deepcopy(body)
            portable.pop("thread", None)
            return ContinuationPlan(portable=portable, local=portable)
        return ContinuationPlan()
    records = [_lookup(ref, principal) for ref in refs]
    owners = {_owner(record, ref) for ref, record in zip(refs, records)}
    if "" in owners:
        raise ContinuationError("Claude continuation history is unavailable and its upstream account cannot be identified")
    if len(owners) > 1:
        raise ContinuationError("Claude continuation references belong to different upstream accounts")
    owner = next(iter(owners))
    resume_record = _resume_record(body, principal)
    has_resume = bool((body.get("resumption") or {}).get("token"))
    has_opaque = has_resume or bool(body.get("fallback_credit_token"))
    if has_resume:
        local = _reconstruct(body, resume_record, resuming=True) if _resume_matches(body, resume_record) else None
    else:
        local = next((full for record in records if (full := _reconstruct(body, record)) is not None), None)
    pinned = has_opaque or any(container_id(_container_for(body, record)) or _metadata(record).get("server_bound")
                               for record in records)
    portable = None if pinned else local
    eligible = [(ch, model) for ch, model in candidates if getattr(ch, "protocol", "") == "anthropic"]
    if portable is None and not any(account_identity(ch) == owner and getattr(ch, "cc_mimicry", True)
                                    for ch, _ in eligible):
        raise ContinuationError("The upstream account holding this Claude continuation is unavailable")
    return ContinuationPlan(owner, portable, True, refs, local)


def candidates_for(plan: ContinuationPlan, candidates: list[tuple[Any, str]]) -> list[tuple[Any, str]]:
    if not plan.required:
        return candidates
    eligible = [(ch, model) for ch, model in candidates if getattr(ch, "protocol", "") == "anthropic"
                and (plan.portable is not None or (account_identity(ch) == plan.owner
                                                   and getattr(ch, "cc_mimicry", True)))]
    return sorted(eligible, key=lambda item: account_identity(item[0]) != plan.owner)


def rebuild(plan: ContinuationPlan, body: dict) -> dict:
    source = plan.local if plan.local is not None else plan.portable
    full = {**source, **{k: v for k, v in body.items() if k.startswith("_parrot_") and k not in _PRIVATE}}
    context = full.get("_parrot_cc_wire_context")
    full["_parrot_cc_wire_context"] = {**(context if isinstance(context, dict) else {}), "reconstructed": True}
    from ..transform import cc_mimicry
    removed_betas = {beta for field, beta in (
        ("thread", cc_mimicry.MESSAGE_THREADS_BETA), ("resumption", cc_mimicry.RESUMPTION_BETA),
        ("fallback_credit_token", cc_mimicry.FALLBACK_CREDIT_BETA),
    ) if field not in full}
    if cc_mimicry.PARROT_DOWNSTREAM_BETAS_KEY in full:
        full[cc_mimicry.PARROT_DOWNSTREAM_BETAS_KEY] = [
            beta for beta in cc_mimicry.parse_beta_header(full[cc_mimicry.PARROT_DOWNSTREAM_BETAS_KEY])
            if beta not in removed_betas
        ]
    return full


def for_channel(plan: ContinuationPlan, body: dict, channel) -> dict:
    current = account_identity(channel)
    if plan.portable is not None and (
        (plan.required and current != plan.owner) or not getattr(channel, "cc_mimicry", True)
    ):
        body = rebuild(plan, body)
    # Capture per-attempt intent; the actual OAuth snapshot is checked after build.
    return {**body, _OWNER: current,
            _REQUIRED_OWNER: plan.owner if plan.required and (plan.portable is None or _refs(body, "")) else ""}


def after_rebuild(plan: ContinuationPlan) -> ContinuationPlan:
    # A same-account thread->stateless resumption retains its opaque owner fence.
    return ContinuationPlan(owner=plan.owner, required=True, refs=plan.refs) if plan.portable is None else ContinuationPlan()


def bind_dispatch(channel, body: dict, request, *, principal: str) -> tuple[dict, bool]:
    """Validate the credential snapshot BEFORE sending, including refresh races.

    Return a rebuilt body when an ordinary full history can heal a changed
    account. The caller rebuilds/signs that body once, then binds again.
    """
    if getattr(channel, "protocol", "") != "anthropic":
        return body, False
    if is_claude_oauth(channel):
        actual = getattr(request, "claude_recovery_identity", "")
        if not actual:
            raise ContinuationError("Claude OAuth request is missing its verified recovery identity snapshot")
    else:
        actual = account_identity(channel)
    required = body.get(_REQUIRED_OWNER)
    if required and required != actual:
        current = plan(body, principal, [(channel, body.get("model", ""))])
        if current.portable is None:
            raise ContinuationError("The upstream account holding this Claude continuation changed before dispatch")
        full = rebuild(current, body)
        full[_REQUIRED_OWNER] = ""
        full[_OWNER] = actual
        return full, True
    ancestor = _resume_record(body, principal)
    captured = ({"input_items": copy.deepcopy(ancestor.input_items), "output_items": copy.deepcopy(ancestor.output_items),
                 "channel_key": ancestor.channel_key} if ancestor else None)
    return {**body, _OWNER: actual, _ANCESTOR: captured}, False


def can_recover(plan: ContinuationPlan, result) -> bool:
    if (plan.portable is None and plan.local is None) or result.http_status not in {400, 404, 409, 410}:
        return False
    text = " ".join(str(value or "") for value in (
        result.error_detail, result.error_code, result.full_response_text,
    )).lower()
    if any(code in text for code in ("thread_already_continued", "thread_fingerprint_mismatch", "thread_unsupported_request")):
        return True
    return "thread" in text and any(word in text for word in ("expired", "not found", "not_found", "gone", "invalid", "unknown"))


def _response_state(response, seed: dict | None = None) -> MessageState:
    if isinstance(response, dict):
        state = MessageState(seed)
        state.from_json(response)
        return state
    from ..upstream import SSEAssistantBuilder
    builder = SSEAssistantBuilder(seed)
    if isinstance(response, str):
        builder.feed(response.encode())
    return builder.state


def _response_object(response) -> dict:
    return _response_state(response).response()


def observe(channel, body: dict, response, *, principal: str, model: str, complete: bool) -> None:
    if getattr(channel, "protocol", "") != "anthropic":
        return
    context = body.get("_parrot_cc_wire_context") or {}
    if not any(name in body for name in (*_FIELDS, "container")) and not (context.get("cc_ingress") or context.get("reconstructed")):
        return
    generation = channel_state.effect_key(channel)
    if channel_state.is_deleted(generation):
        return
    try:
        owner = body.get(_OWNER) or account_identity(channel)
        from types import SimpleNamespace
        captured = body.get(_ANCESTOR)
        ancestor = SimpleNamespace(**captured) if isinstance(captured, dict) else _resume_record(body, principal)
        ancestor_meta = _metadata(ancestor)
        seed = ancestor_meta.get("state") if ancestor_meta.get("owner") == owner and _resume_matches(body, ancestor) else None
        state = _response_state(response, seed)
        thread = body.get("thread")
        prior = (_lookup(_key(body, principal, "message", thread.get("previous_message_id", "")), principal)
                 if isinstance(thread, dict) and thread.get("type") == "continue" else None)
        inherited = body.get(_INHERITED) or {}
        state.container = state.container or _container_for(body, prior) or inherited.get("state", {}).get("container")
        obj = state.response()
        refs = []
        if isinstance(obj.get("id"), str):
            refs.append(_key(body, principal, "message", obj["id"]))
        if seed:
            # Cno suppresses resumed message_start downstream. Clients may keep
            # the first message id for the combined answer: heal those aliases
            # too, but NEVER overwrite old token snapshots with a later segment.
            refs.extend(_key(body, principal, "message", mid) for mid in ancestor_meta.get("message_ids", []))
        refs = list(dict.fromkeys(refs))
        details = obj.get("stop_details") or {}
        if isinstance(details, dict):
            for name in ("fallback_credit_token", "resumption_token", "resumption"):
                token = details.get(name)
                if isinstance(token, dict):
                    token = token.get("token")
                if isinstance(token, str) and token:
                    refs.append(_key(body, principal, "token", token))
        cid = container_id(state.container) or container_id(body.get("container"))
        if cid:
            refs.append(_key(body, principal, "container", cid))
        if not refs:
            return
        full = body
        thread = body.get("thread")
        has_resume = bool((body.get("resumption") or {}).get("token"))
        if has_resume and seed is not None:
            # The response is the merged assistant of the original request, not
            # another turn after the partial assistant sent in _0s.messages.
            full = copy.deepcopy(_record_request(ancestor))
            if full is not None:
                _restore_fields(body, full, full)
                full.update({key: copy.deepcopy(value) for key, value in body.items()
                             if not key.startswith("_") and key not in (*_FIELDS, "messages", "system", "tools", "container")})
        elif has_resume:
            # Missing/mismatched ancestors cannot certify a segment as the whole answer.
            full = None
        elif isinstance(thread, dict) and thread.get("type") == "continue":
            full = next((rebuilt for ref in _refs(body, principal)
                         if (rebuilt := _reconstruct(body, _lookup(ref, principal))) is not None), None)
        inputs = []
        if full is not None:
            clean = {k: copy.deepcopy(v) for k, v in full.items()
                     if not k.startswith("_") and k not in _FIELDS}
            inputs.append({"type": "claude_request", "body": clean})
        inputs.append({"type": "claude_recovery", "owner": owner,
                       "message_ids": list(dict.fromkeys((ancestor_meta.get("message_ids", []) if seed else []) +
                                                         ([obj["id"]] if isinstance(obj.get("id"), str) else []))),
                       "state": state.snapshot(), "complete": bool(complete and state.portable),
                       "server_bound": bool(inherited.get("server_bound") or _metadata(prior).get("server_bound") or _metadata(ancestor).get("server_bound")
                                            or _server_bound(full) or _server_bound(obj))})
        assistant = {"role": "assistant", "content": state.content()}
        with channel_state.mutation_lock:
            if channel_state.is_deleted(generation):
                return
            for ref in refs:
                previous = _lookup(ref, principal)
                previous_owner = _owner(previous, ref)
                if previous_owner and previous_owner != owner:
                    _log.warning("Claude continuation reference observed on a different upstream account; keeping its owner")
                    continue
                affinity.upsert(ref, generation, model, prompt_cache_key=owner)
                # A token observed before a transport EOF can still resume the
                # saved partial. Never label that snapshot as complete history.
                if not store.is_enabled() or (_record_request(previous) is not None and full is None):
                    continue
                if _metadata(previous).get("complete") and not (complete and state.portable):
                    ids = _metadata(previous).get("message_ids", [])
                    if not seed or not ids or ids[-1] == obj.get("id"):
                        continue
                store.save(ref, None, api_key_name=principal, model=model,
                           channel_key=generation, input_items=inputs, output_items=[assistant])
    except Exception:
        _log.warning("Claude continuation history could not be saved", exc_info=True)
