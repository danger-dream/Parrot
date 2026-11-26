"""Recovery ownership is an account/credential snapshot, not a channel label.

The existing generation still fences deletion/late writes. A hash is stored,
not credentials; API key or endpoint edits cannot prove account continuity.
OAuth's verified profile UUID permits ordinary access-token refreshes.
"""
from __future__ import annotations

import hashlib
import json

from .. import channel_state


def is_claude_oauth(channel) -> bool:
    # Other providers may implement Anthropic messages, but do not issue Claude
    # native thread/resumption tokens and must not require this OAuth snapshot.
    from ..channel.oauth_channel import OAuthChannel
    return isinstance(channel, OAuthChannel)


def account_identity(channel, *, account: dict | None = None, access_token: str | None = None,
                     generation_bound: bool = True) -> str:
    if getattr(channel, "protocol", "") != "anthropic":
        return ""
    generation = channel_state.effect_key(channel)
    if is_claude_oauth(channel):
        from .. import oauth_manager
        from ..transform.cc_mimicry import ANTHROPIC_API_BASE
        if account is None:
            account_key = channel_state.resolve(generation).removeprefix("oauth:")
            account = oauth_manager.get_account(account_key) or {}
        uuid = str(account.get("claude_account_uuid") or "").strip()
        if uuid:
            credential = ["verified-account", uuid, str(account.get("claude_organization_uuid") or "")]
        else:
            credential = ["unverified-token", access_token if access_token is not None else account.get("access_token", "")]
        material = [generation, "oauth", ANTHROPIC_API_BASE, credential]
    else:
        material = [generation, "api", getattr(channel, "base_url", ""),
                    getattr(channel, "api_path", None), getattr(channel, "api_key", "")]
    if not generation_bound:
        # Wire attribution follows a proven credential across channel aliases;
        # functional recovery keeps its independent deletion/generation fence.
        material = material[1:]
    return "claude-account:" + hashlib.sha256(json.dumps(material, separators=(",", ":")).encode()).hexdigest()
