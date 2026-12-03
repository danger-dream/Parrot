"""Account/endpoint provenance for opaque Antigravity history fields.

Clients continue to see their original tool IDs and reasoning signatures.
Explicit history uses bounded observations of server-decoded output; the
Responses Store also carries provenance for its own trusted output records.
Never infer an owner for an unseen field from a client-supplied marker.
"""
from __future__ import annotations

import hashlib
import json
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass

_TTL_SECONDS = 6 * 3600
_MAX_EVIDENCE = 32768
_MAX_CACHED_SIGNATURE = 16384  # For bridges that cannot echo tool signatures.
_lock = threading.Lock()


@dataclass(frozen=True)
class _Origin:
    route: str
    kind: str
    native: bool = False
    signature: str = ""
    signature_conflict: bool = False


_AMBIGUOUS = _Origin("", "", native=True)
_recent: OrderedDict[str, tuple[_Origin, float]] = OrderedDict()


def _digest(*values) -> str:
    data = json.dumps(values, sort_keys=True, ensure_ascii=True, separators=(",", ":"))
    return hashlib.sha256(data.encode()).hexdigest()


def _prune(now: float) -> None:
    while _recent:
        _, at = next(iter(_recent.values()))
        if len(_recent) <= _MAX_EVIDENCE and now - at < _TTL_SECONDS:
            return
        _recent.popitem(last=False)


def _set(key: str, origin: _Origin, now: float, *, shape: bool = False) -> None:
    previous = _recent.get(key)
    if previous and previous[0].route != origin.route:
        origin = _AMBIGUOUS
    elif previous and shape and (
        previous[0].signature_conflict
        or previous[0].signature != origin.signature
    ):
        # Same route is not the same response. Keep a tombstone until expiry;
        # never pick the newest signature for an ID/shape reused by a peer turn.
        # Retain route/native facts so a collision alone does not remap IDs.
        origin = _Origin(origin.route, origin.kind, native=origin.native or previous[0].native,
                         signature_conflict=True)
    elif previous and previous[0].signature and not origin.signature:
        origin = previous[0]
    _recent[key] = (origin, now)
    _recent.move_to_end(key)


_SIGNATURE_KEYS = ("encrypted_content", "thoughtSignature", "thought_signature")
_TOOL_KEYS = ("functionCall", "function_call", "functionResponse", "function_response")


def _without_signature(item: dict) -> dict:
    updated = {k: v for k, v in item.items() if k not in _SIGNATURE_KEYS}
    for name in _TOOL_KEYS:
        nested = updated.get(name)
        if isinstance(nested, dict):
            updated[name] = {k: v for k, v in nested.items() if k not in _SIGNATURE_KEYS}
    return updated


class ReplayScope:
    def __init__(self, principal: str, account: str, base_url: str):
        self.principal = principal
        self.route = _digest("antigravity-route", account, base_url)
        self.native_items: set[str] = set()
        self._stored_items: dict[tuple[str, str, str], _Origin] = {}

    def _key(self, kind: str, *values) -> str:
        return _digest(self.principal, kind, *values)

    def _call_keys(self, item: dict) -> tuple[str, str, str]:
        from ..providers.antigravity_codec import _parse_args

        call_id = str(item.get("call_id") or item.get("id") or "")
        return (
            self._key("item", item.get("id"), call_id),
            self._key("shape", call_id, item.get("namespace"), item.get("name"), _parse_args(item.get("arguments"))),
            self._key("call", call_id),
        )

    def observe(self, item: dict, *, native: bool = False, partial: bool = False) -> None:
        self._observe(item, self.route, native=native, partial=partial)
        if native and item.get("id"):
            self.native_items.add(item["id"])

    def _observe(self, item: dict, route: str, *, native: bool, partial: bool = False) -> _Origin:
        from ..providers.antigravity_codec import SKIP_THOUGHT_SIGNATURE, _part_thought_signature

        kind = str(item.get("type") or "")
        sig = _part_thought_signature(item)
        if sig == SKIP_THOUGHT_SIGNATURE:
            sig = ""
        origin = _Origin(route, kind, native, sig if len(sig) <= _MAX_CACHED_SIGNATURE else "")
        now = time.monotonic()
        with _lock:
            _prune(now)
            if sig:
                _set(self._key("signature", sig), _Origin(route, kind), now)
                if kind == "reasoning" and item.get("id"):
                    _set(self._key("reasoning-item", item["id"], sig), _Origin(route, kind), now)
            if kind == "function_call" and (native or sig):
                exact, shape, alias = self._call_keys(item)
                _set(exact, origin, now)
                if not partial:
                    _set(shape, origin, now, shape=True)
                if native:
                    # Alias-only evidence may determine a route, but never
                    # supply a signature for a different function or args.
                    _set(alias, _Origin(route, kind, native=True), now)
            _prune(now)
        return origin

    @staticmethod
    def _stored_key(item: dict) -> tuple[str, str, str]:
        from ..providers.antigravity_codec import _part_thought_signature

        kind = str(item.get("type") or "")
        ref = str(item.get("call_id") or "") if kind == "function_call" else _part_thought_signature(item)
        return kind, str(item.get("id") or ""), ref

    def import_stored(self, record) -> None:
        route, native_items = record.antigravity_origin or ("", ())
        if not route:
            return
        for item in record.output_items:
            if not isinstance(item, dict) or item.get("type") not in {"reasoning", "function_call"}:
                continue
            item_id = str(item.get("id") or "")
            if item_id:
                self._stored_items[self._stored_key(item)] = self._observe(item, route, native=item_id in native_items)

    def rewrite(self, items: list, namespace_tool_map=None) -> list:
        from ..openai.transform.responses_to_anthropic import restore_output_item
        from ..providers.antigravity_codec import _part_thought_signature

        wire_ids: dict[str, str] = {}
        out = []
        with _lock:
            _prune(time.monotonic())

            def observed(key: str) -> _Origin | None:
                value = _recent.get(key)
                return value[0] if value else None

            def foreign(origin: _Origin | None) -> bool:
                return origin is not None and origin.route != self.route

            def local_id(call_id: str) -> str:
                return "call_" + _digest("antigravity-replay-call", self.principal, self.route, call_id)[:32]

            for item in items:
                if not isinstance(item, dict):
                    out.append(item)
                    continue
                kind = item.get("type")
                if kind in {"reasoning", "function_call"}:
                    stored = self._stored_items.get(self._stored_key(item))
                    signature = _part_thought_signature(item)
                    sig_origin = observed(self._key("signature", signature)) if signature else None
                if kind == "reasoning":
                    # Anthropic can echo a tool signature as a redacted block.
                    # Restore it on the call below, not as a duplicate thought.
                    if sig_origin and sig_origin.kind == "function_call" and not (item.get("summary") or item.get("content")):
                        continue
                    exact = observed(self._key("reasoning-item", item.get("id"), signature)) if signature else None
                    if signature and foreign(stored or exact or sig_origin):
                        item = _without_signature(item)
                elif kind == "function_call":
                    original = str(item.get("call_id") or item.get("id") or "")
                    public = restore_output_item(item, namespace_tool_map)
                    exact, shape, alias = self._call_keys(public)
                    exact_origin = stored or observed(exact)
                    origin = exact_origin or observed(shape) or observed(alias)
                    exact_signature = exact_origin and exact_origin.signature == signature
                    if signature and (foreign(origin) or (not exact_signature and foreign(sig_origin))):
                        item = _without_signature(item)
                    elif not signature and origin and origin.route == self.route and origin.signature:
                        item = {**item, "encrypted_content": origin.signature}
                    if original:
                        mapped = local_id(original) if origin and origin.native and foreign(origin) else original
                        wire_ids[original] = mapped
                        if mapped != original:
                            item = {**item, "call_id": mapped}
                elif kind == "function_call_output":
                    original = str(item.get("call_id") or "")
                    mapped = wire_ids.get(original)
                    if mapped is None and original and foreign(observed(self._key("call", original))):
                        mapped = local_id(original)
                    if mapped is not None and mapped != original:
                        item = {**item, "call_id": mapped}
                out.append(item)
        return out


def clear_for_tests() -> None:
    with _lock:
        _recent.clear()
