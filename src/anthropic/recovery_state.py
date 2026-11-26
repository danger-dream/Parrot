"""Lossless Claude message segments (CC 2.1.331 Cno/k0s).

State is private store metadata, never an Anthropic content block. Transport
termination and block completion are deliberately independent. A resume reopens
only the matching incomplete block; replayed deltas are already in that block.
"""
from __future__ import annotations

import copy
import json
from datetime import datetime, timezone


def container_id(value) -> str:
    return value if isinstance(value, str) else str(value.get("id") or "") if isinstance(value, dict) else ""


def live_container(value) -> str:
    if not isinstance(value, dict) or not container_id(value):
        return ""
    try:
        expiry = datetime.fromisoformat(value["expires_at"].replace("Z", "+00:00"))
        return container_id(value) if expiry > datetime.now(timezone.utc) else ""
    except (KeyError, TypeError, ValueError):
        return ""


def _complete_block(block: dict) -> bool:
    kind = block.get("type")
    if kind in {"tool_use", "server_tool_use", "mcp_tool_use"}:
        return isinstance(block.get("input"), dict)
    if kind == "thinking":
        return isinstance(block.get("thinking"), str) and bool(block.get("signature"))
    if kind == "redacted_thinking":
        return isinstance(block.get("data"), str)
    return True


class MessageState:
    def __init__(self, seed: dict | None = None):
        seed = copy.deepcopy(seed or {})
        self.complete = seed.get("complete", [])
        self.open = seed.get("open")
        self.abandoned = seed.get("abandoned", [])
        self.valid = seed.get("valid", True)
        self.container = seed.get("container")
        self.metadata: dict = {}
        self.awaiting_replay = bool(seed)
        self._has_seed = bool(seed)
        self._index = None
        self.ended = False
        self.got_any = False

    def apply(self, event: dict) -> None:
        typ = event.get("type")
        self.got_any = True
        if typ == "message_start":
            self.metadata.update(copy.deepcopy(event.get("message") or {}))
            self.container = self.metadata.get("container") or self.container
        elif typ == "content_block_start":
            block = copy.deepcopy(event.get("content_block") or {})
            old = self.open if self.awaiting_replay else None
            self.awaiting_replay = False
            self._index = event.get("index", 0)
            if (old and old.get("incomplete") and old["block"].get("type") == block.get("type")
                    and old["block"].get("id") == block.get("id")):
                old["incomplete"] = False
            else:
                if old and old.get("incomplete"):
                    # k0s abandons an unfinished block when the resumed segment
                    # starts a different block. Keep the partial privately, not
                    # as an executed tool call or an assistant history block.
                    self.abandoned.append(old)
                elif self.open:
                    self.valid = False
                self.open = {"block": block, "input_json": "", "incomplete": False}
        elif typ == "content_block_delta":
            if event.get("replayed") is True:
                # Without a saved ancestor this segment alone is not a full message.
                if not self._has_seed:
                    self.valid = False
                return
            if self.open is None or event.get("index", 0) != self._index:
                self.valid = False
                return
            block = self.open["block"]
            delta = event.get("delta") or {}
            kind = delta.get("type")
            fields = {"text_delta": ("text", "text"), "thinking_delta": ("thinking", "thinking"),
                      "compaction_delta": ("content", "content")}
            if kind in fields:
                field, source = fields[kind]
                block[field] = (block.get(field) or "") + (delta.get(source) or "")
            elif kind == "citations_delta":
                block.setdefault("citations", []).append(copy.deepcopy(delta.get("citation")))
            elif kind == "signature_delta":
                # k0s assigns the signature: it is not another thinking/text fragment.
                block["signature"] = delta.get("signature", "")
            elif kind == "input_json_delta":
                self.open["input_json"] += delta.get("partial_json") or ""
            else:
                self.valid = False
        elif typ == "content_block_stop":
            if self.open is None or event.get("index", 0) != self._index:
                self.valid = False
                return
            if event.get("incomplete") is True:
                self.open["incomplete"] = True
                return
            raw = self.open["input_json"]
            if raw:
                try:
                    self.open["block"]["input"] = json.loads(raw)
                except (ValueError, TypeError):
                    self.open["incomplete"] = True
                    self.valid = False
                    return
            self.valid = self.valid and _complete_block(self.open["block"])
            self.complete.append(self.open)
            self.open = None
        elif typ == "message_delta":
            delta = copy.deepcopy(event.get("delta") or {})
            self.metadata.update(delta)
            self.container = delta.get("container") or self.container
        elif typ == "message_stop":
            self.ended = True
        elif typ == "error":
            self.valid = False

    def from_json(self, message: dict) -> None:
        """JSON content contains whole blocks, never guessed partial input JSON.

        Resume JSON is a new segment, not a replay of all old complete blocks.
        A saved open block needs the SSE replay/incomplete markers to merge it;
        absent those markers, retain it and do not certify lossless portability.
        """
        self.got_any = True
        self.metadata = copy.deepcopy(message)
        self.container = message.get("container") or self.container
        if self.open:
            self.valid = False
        for block in message.get("content") or []:
            if not isinstance(block, dict):
                self.valid = False
                continue
            entry = {"block": copy.deepcopy(block), "input_json": "", "incomplete": False}
            if block.get("incomplete") is True:
                entry["incomplete"] = True
                self.open = entry
            else:
                self.valid = self.valid and _complete_block(block)
                self.complete.append(entry)
        self.ended = True

    def content(self) -> list:
        return copy.deepcopy([entry["block"] for entry in self.complete])

    def snapshot(self) -> dict:
        return copy.deepcopy({"complete": self.complete, "open": self.open, "abandoned": self.abandoned,
                              "valid": self.valid, "container": self.container})

    @property
    def portable(self) -> bool:
        return self.valid and self.open is None and self.ended

    def response(self) -> dict:
        return {**copy.deepcopy(self.metadata), "role": self.metadata.get("role", "assistant"),
                "content": self.content(), "container": copy.deepcopy(self.container)}
