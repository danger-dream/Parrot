"""OpenAI (ChatGPT / Codex CLI) OAuth provider。

对齐 openai/codex 上游 (codex-rs/login) 当前实现：
  - PKCE: code_verifier 是 **base64url_no_pad(64 随机字节)**（与官方 Codex 一致；
    历史版本曾用 hex 也能跑，但已切回官方编码以避免上游 fingerprint 收紧时翻车）
  - Authorize URL 必带 `id_token_add_organizations=true` +
    `codex_cli_simplified_flow=true` + `originator=codex_cli_rs`，scope 含
    `api.connectors.read api.connectors.invoke`
  - exchange_code 用 **form-urlencoded**
  - **refresh 用 JSON**，只发 `{client_id, grant_type, refresh_token}`，不带 scope
    （Codex 已在 codex-rs/login/src/auth/manager.rs 把刷新切到 JSON 且去掉 scope）
  - email / chatgpt_account_id / organizations 从 id_token payload 解码拿到
    （**不验 JWT 签名**，仅校验 exp）

上游请求（responses）与用量（response 头）在本模块之外完成：
  - 请求构造：src/channel/openai_oauth_channel.py (Commit 2)
  - 响应头解析：parse_rate_limit_headers (见下)
"""

from __future__ import annotations

from src.safe_diagnostics import diagnose

import asyncio
import base64
import hashlib
import inspect
import json
import math
import os
import secrets
import time
from typing import Any
from urllib.parse import urlencode, urlsplit

from .. import network
from ._jwt_payload import decode_jwt_payload as _decode_jwt_payload


# ─── OAuth 常量（Codex CLI 授权协议）──────────────────────────────

CLIENT_ID = "app_EMoamEEZ73f0CkXaXp7hrann"
AUTHORIZE_URL = "https://auth.openai.com/oauth/authorize"
TOKEN_URL = "https://auth.openai.com/oauth/token"
REVOKE_URL = "https://auth.openai.com/oauth/revoke"
REDIRECT_URI = "http://localhost:1455/auth/callback"

SCOPES_AUTHORIZE = (
    "openid profile email offline_access "
    "api.connectors.read api.connectors.invoke"
)
# 刷新时 Codex 官方实现完全不传 scope（refresh 默认继承原 scope）。
# 历史 SCOPES_REFRESH 仅在 mockMode 下作为响应里的占位字段使用。
SCOPES_REFRESH = "openid profile email"

# Codex CLI identity is resolved per request so provider config hot reloads stay coherent.
from ..openai.codex_constants import (
    codex_cli_user_agent,
    codex_originator,
    codex_workspace_routing_patch,
)

# 运行期请求超时（换 token / 刷 token）。
_TOKEN_HTTP_TIMEOUT = 120.0
_REVOKE_HTTP_TIMEOUT = 10.0

# Current Codex ChatGPT backend route.  The older dated
# ``accounts/check/v4-2023-04-27`` shape remains accepted by the normalizer below.
ACCOUNTS_CHECK_URL = "https://chatgpt.com/backend-api/wham/accounts/check"
_ACCOUNTS_CHECK_TIMEOUT = 15.0

# ChatGPT/Codex 私有用量端点。它不是 OpenAI public API；只用于主动 quota
# 刷新/后台 monitor。业务请求返回的 x-codex-* 响应头仍由 failover 实时采样。
WHAM_USAGE_URL = "https://chatgpt.com/backend-api/wham/usage"
WHAM_RESET_CREDIT_LIST_URL = "https://chatgpt.com/backend-api/wham/rate-limit-reset-credits"
WHAM_RESET_CREDIT_CONSUME_URL = "https://chatgpt.com/backend-api/wham/rate-limit-reset-credits/consume"
_WHAM_USAGE_TIMEOUT = 30.0
_WHAM_RESET_CREDIT_LIST_TIMEOUT = 5.0
_WHAM_RESET_CREDIT_TIMEOUT = 10.0
_MONTHLY_QUOTA_WINDOW_THRESHOLD_SECONDS = 8 * 86400


# ─── mock 开关（与 oauth_manager.mock_mode_enabled 同语义） ────────

def _mock_mode_enabled() -> bool:
    if os.environ.get("DISABLE_OAUTH_NETWORK_CALLS") == "1":
        return True
    from .. import config  # 延迟导入，避免循环依赖
    return bool(config.get().get("oauth", {}).get("mockMode", False))


def _mock_id_token(email: str | None = None, *, account_id: str | None = None,
                   org_id: str | None = None) -> str:
    """为 mockMode 构造一个合法结构的 id_token（3 段 base64）。

    payload 包含 Parrot 测试和账户解析所需字段；签名部分留空，因为 mock
    路径只验证结构，不做 JWT 验签。
    """
    header = {"alg": "none", "typ": "JWT"}
    if not email:
        email = f"mock-openai-{secrets.token_hex(4)}@local"
    if not account_id:
        account_id = f"mock-acct-{secrets.token_hex(4)}"
    if not org_id:
        org_id = "org-mock"
    payload = {
        "sub": f"user-{secrets.token_hex(4)}",
        "email": email,
        "email_verified": True,
        "iss": "https://auth.openai.com",
        "aud": [CLIENT_ID],
        "exp": int(time.time()) + 3600,
        "iat": int(time.time()),
        "https://api.openai.com/auth": {
            "chatgpt_account_id": account_id,
            "chatgpt_user_id": f"mock-user-{secrets.token_hex(4)}",
            "chatgpt_plan_type": "plus",
            "user_id": f"user-{secrets.token_hex(4)}",
            "poid": org_id,
            "organizations": [
                {"id": org_id, "role": "owner", "title": "Mock Org",
                 "is_default": True},
            ],
        },
    }

    def _b64(obj: dict) -> str:
        raw = json.dumps(obj, separators=(",", ":")).encode()
        return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()

    return f"{_b64(header)}.{_b64(payload)}."


def _mock_token_response(email: str | None = None, *, workspace_id: str | None = None,
                         org_id: str | None = None) -> dict:
    return {
        "access_token": "mock-openai-access-" + secrets.token_hex(8),
        "refresh_token": "mock-openai-refresh-" + secrets.token_hex(8),
        "id_token": _mock_id_token(email, account_id=workspace_id, org_id=org_id),
        "token_type": "Bearer",
        "expires_in": 28800,
        "scope": SCOPES_AUTHORIZE,
    }


# ─── PKCE ────────────────────────────────────────────────────────

def pkce_generate() -> tuple[str, str]:
    """返回 (code_verifier, code_challenge)。

    与 openai/codex (codex-rs/login/src/pkce.rs) 对齐：
      verifier  = base64url_no_pad(64 随机字节)  → 86 字符
      challenge = base64url_no_pad(sha256(verifier))
    """
    verifier = base64.urlsafe_b64encode(secrets.token_bytes(64)).rstrip(b"=").decode()
    digest = hashlib.sha256(verifier.encode()).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode()
    return verifier, challenge


def validate_callback_url(value: str, *, redirect_uri: str | None = None) -> bool:
    """Accept only the exact loopback redirect issued for this PKCE flow."""
    try:
        actual = urlsplit(str(value or "").strip())
        expected = urlsplit(redirect_uri or REDIRECT_URI)
        return bool(
            actual.scheme == expected.scheme
            and actual.hostname == expected.hostname
            and actual.port == expected.port
            and actual.path == expected.path
            and not actual.username
            and not actual.password
        )
    except (TypeError, ValueError):
        return False


def build_login_url(code_challenge: str, state: str,
                    *, redirect_uri: str | None = None) -> str:
    params = {
        "response_type": "code",
        "client_id": CLIENT_ID,
        "redirect_uri": redirect_uri or REDIRECT_URI,
        "scope": SCOPES_AUTHORIZE,
        "state": state,
        "code_challenge": code_challenge,
        "code_challenge_method": "S256",
        # OpenAI / Codex CLI 特有
        "id_token_add_organizations": "true",
        "codex_cli_simplified_flow": "true",
        # 与 codex-rs/login/src/server.rs:508 对齐：authorize URL 必带 originator
        "originator": codex_originator(),
    }
    return f"{AUTHORIZE_URL}?{urlencode(params)}"


# ─── code → token ─────────────────────────────────────────────────

@diagnose('openai', '', 'token_exchange', emit=False)
def _post_token_form(data: dict) -> dict:
    """同步 POST form-urlencoded 到 token 端点（用于 authorization_code 换 token）。"""
    resp = network.post_sync(
        TOKEN_URL,
        data=data,
        headers={
            "content-type": "application/x-www-form-urlencoded",
            "accept": "application/json",
            "user-agent": codex_cli_user_agent(),
            # 与 codex-rs/login/src/auth/default_client.rs:234 对齐：Codex HTTP 都带 originator
            "originator": codex_originator(),
        },
        timeout=_TOKEN_HTTP_TIMEOUT,
        proxy_purpose="oauth_openai",
    )
    resp.raise_for_status()
    return resp.json()


@diagnose('openai', '', 'token_refresh', emit=False)
def _post_token_json(data: dict, *, proxy_channel: str = "") -> dict:
    """同步 POST application/json 到 token 端点。

    Codex 当前的 refresh_token 走 JSON
    （codex-rs/login/src/auth/manager.rs:817-829）。
    """
    resp = network.post_sync(
        TOKEN_URL,
        json=data,
        headers={
            "content-type": "application/json",
            "accept": "application/json",
            "user-agent": codex_cli_user_agent(),
            "originator": codex_originator(),
        },
        timeout=_TOKEN_HTTP_TIMEOUT,
        proxy_purpose="oauth_openai",
        proxy_channel=proxy_channel,
    )
    resp.raise_for_status()
    return resp.json()



def _extract_org_id_from_token(token: str | None) -> str:
    """从 access_token/id_token payload 里提取 OpenAI poid/org id（不验签）。"""
    if not token:
        return ""
    try:
        claims = decode_id_token(token)
    except Exception:
        return ""
    openai_auth = claims.get("https://api.openai.com/auth") or {}
    if not isinstance(openai_auth, dict):
        return ""
    return str(openai_auth.get("poid") or "")


def _extract_plan_type(account: dict) -> str:
    plan = account.get("plan_type") or account.get("subscription_plan")
    if isinstance(plan, str) and plan:
        return plan
    acct = account.get("account")
    if isinstance(acct, dict):
        plan = acct.get("plan_type") or acct.get("subscription_plan")
        if isinstance(plan, str) and plan:
            return plan
    ent = account.get("entitlement")
    if isinstance(ent, dict):
        plan = ent.get("subscription_plan")
        if isinstance(plan, str) and plan:
            return plan
    return ""


def _extract_subscription_expires_at(account: dict) -> str:
    ent = account.get("entitlement")
    if isinstance(ent, dict):
        expires_at = ent.get("expires_at")
        if isinstance(expires_at, str):
            return expires_at
    return ""


def _extract_account_workspace_id(account: dict, *, account_id: str = "") -> str:
    for key in ("workspace_id", "chatgpt_account_id", "account_id", "id"):
        value = account.get(key)
        if isinstance(value, str) and value:
            return value
    acct = account.get("account")
    if isinstance(acct, dict):
        for key in ("workspace_id", "chatgpt_account_id", "account_id", "id"):
            value = acct.get(key)
            if isinstance(value, str) and value:
                return value
    workspace = account.get("workspace")
    if isinstance(workspace, dict):
        for key in ("workspace_id", "chatgpt_account_id", "account_id", "id"):
            value = workspace.get(key)
            if isinstance(value, str) and value:
                return value
    # accounts/check 的 accounts 通常是 workspace/account id → payload 的映射，
    # 真实 workspace id 可能只出现在映射 key 上；但 org-* key 是组织 id，
    # 不能拿来当 chatgpt-account-id。
    if account_id and not str(account_id).startswith("org-"):
        return str(account_id)
    return ""


def _extract_workspace_name(account: dict) -> str:
    for obj in (account.get("workspace"), account.get("account"), account):
        if not isinstance(obj, dict):
            continue
        for key in ("workspace_name", "account_name", "display_name", "name", "title"):
            value = obj.get(key)
            if isinstance(value, str) and value:
                return value
    return ""


def _infer_workspace_type(*, plan_type: str = "", account: dict | None = None,
                          org: dict | None = None) -> str:
    for obj in (account, account.get("account") if isinstance(account, dict) else None, org):
        if not isinstance(obj, dict):
            continue
        for key in ("workspace_type", "account_type", "type", "plan_category", "structure"):
            value = obj.get(key)
            if isinstance(value, str) and value:
                return value
    p = (plan_type or "").lower()
    if any(x in p for x in ("team", "business")):
        return "team"
    if any(x in p for x in ("enterprise", "edu")):
        return "enterprise"
    if any(x in p for x in ("plus", "pro", "free")):
        return "personal"
    return ""


def _extract_email_from_account(account: dict) -> str:
    for obj in (account, account.get("account"), account.get("user"), account.get("profile")):
        if not isinstance(obj, dict):
            continue
        email = obj.get("email")
        if isinstance(email, str) and email:
            return email
    return ""


def _account_check_candidate(account: dict, *, account_id: str = "") -> dict:
    plan_type = _extract_plan_type(account)
    workspace_id = _extract_account_workspace_id(account, account_id=account_id)
    workspace_routing = codex_workspace_routing_patch(account)
    org_id = str(account.get("organization_id") or account.get("org_id") or "")
    if not org_id:
        for obj in (account.get("account"), account.get("workspace")):
            if not isinstance(obj, dict):
                continue
            org_id = str(obj.get("organization_id") or obj.get("org_id") or "")
            if org_id:
                break
    if not org_id and str(account.get("id") or "").startswith("org-"):
        org_id = str(account.get("id") or "")
    if not org_id and str(account_id or "").startswith("org-"):
        org_id = str(account_id or "")
    return {
        "workspace_id": workspace_id,
        "chatgpt_account_id": workspace_id,
        "workspace_name": _extract_workspace_name(account),
        "workspace_type": _infer_workspace_type(plan_type=plan_type, account=account),
        "organization_id": org_id,
        "plan_type": plan_type,
        "subscription_expires_at": _extract_subscription_expires_at(account),
        **workspace_routing,
        "email": _extract_email_from_account(account),
        "is_default": bool((account.get("account") or {}).get("is_default"))
        if isinstance(account.get("account"), dict) else False,
    }


def _candidate_matches(info: dict, *, workspace_id: str = "", org_id: str = "") -> bool:
    if workspace_id and str(info.get("workspace_id") or "") == workspace_id:
        return True
    if workspace_id and str(info.get("chatgpt_account_id") or "") == workspace_id:
        return True
    if org_id and str(info.get("organization_id") or "") == org_id:
        return True
    return False


def _fetch_accounts_check_payload_sync(access_token: str, *, workspace_id: str = "",
                                       proxy_channel: str = "") -> dict | None:
    if not access_token or _mock_mode_enabled():
        return None
    try:
        resp = network.get_sync(
            ACCOUNTS_CHECK_URL,
            headers={
                "authorization": f"Bearer {access_token}",
                "accept": "application/json",
                "user-agent": codex_cli_user_agent(),
                **({"ChatGPT-Account-ID": workspace_id} if workspace_id else {}),
            },
            timeout=_ACCOUNTS_CHECK_TIMEOUT,
            proxy_purpose="oauth_openai",
            proxy_channel=proxy_channel,
        )
        resp.raise_for_status()
        return resp.json()
    except Exception:
        return None


def _accounts_check_candidates(payload: dict, *, email: str | None = None) -> list[dict]:
    """把 accounts/check payload 规范化为候选列表。

    仅供选择“当前 token 对应 workspace”的补全信息使用；不会在保存层全量展开。
    """
    accounts = payload.get("accounts") if isinstance(payload, dict) else None
    if not isinstance(accounts, (dict, list)):
        return []

    wanted_email = str(email or "").strip().lower()
    default_account_id = str(payload.get("default_account_id") or "")
    ordering = payload.get("account_ordering")
    ordering_index = {
        str(value): index for index, value in enumerate(ordering)
    } if isinstance(ordering, list) else {}
    if isinstance(accounts, dict):
        account_items = list(accounts.items())
        if ordering_index:
            account_items.sort(
                key=lambda item: ordering_index.get(str(item[0]), len(ordering_index))
            )
    else:
        account_items = [
            (str(raw.get("id") or raw.get("account_id") or ""), raw)
            for raw in accounts if isinstance(raw, dict)
        ]

    out: list[dict] = []
    seen: set[tuple[str, str, str]] = set()
    for raw_id, raw in account_items:
        if not isinstance(raw, dict):
            continue
        info = _account_check_candidate(raw, account_id=str(raw_id or ""))
        if default_account_id and str(info.get("workspace_id") or "") == default_account_id:
            info["is_default"] = True
        cand_email = str(info.get("email") or "").strip().lower()
        if wanted_email and cand_email and cand_email != wanted_email:
            continue
        # 至少要有一个可用识别字段；否则上层无法安全匹配当前 workspace。
        if not (info.get("workspace_id") or info.get("organization_id") or info.get("plan_type")):
            continue
        key = (
            str(info.get("workspace_id") or ""),
            str(info.get("organization_id") or ""),
            str(info.get("plan_type") or ""),
        )
        if key in seen:
            continue
        seen.add(key)
        out.append(info)
    return out


def _select_accounts_check_candidate(candidates: list[dict], *, workspace_id: str = "",
                                     org_id: str = "") -> dict | None:
    identity_given = bool(workspace_id or org_id)
    if workspace_id:
        for info in candidates:
            if _candidate_matches(info, workspace_id=workspace_id, org_id=""):
                return info

    if org_id:
        for info in candidates:
            if _candidate_matches(info, workspace_id="", org_id=org_id):
                return info

    # 如果当前 token 已带 workspace/org 身份，但 accounts/check 没匹配上，
    # 不要 fallback 到 default/paid/any，避免把 Personal 的 plan/name 错写到 Team。
    if identity_given:
        return None

    default_c: dict | None = None
    paid_c: dict | None = None
    any_c: dict | None = None
    for info in candidates:
        if not info.get("plan_type"):
            continue
        if _candidate_matches(info, workspace_id=workspace_id, org_id=org_id):
            return info
        if any_c is None:
            any_c = info
        if info.get("is_default") is True:
            default_c = info
        if str(info.get("plan_type") or "").lower() != "free" and paid_c is None:
            paid_c = info

    return default_c or paid_c or any_c


@diagnose('openai', 'metadata', 'profile_fetch', emit=False)
def fetch_accounts_check_sync(access_token: str, *, org_id: str | None = None,
                              workspace_id: str | None = None,
                              email: str | None = None,
                              proxy_channel: str = "") -> dict | None:
    """调用 ChatGPT accounts/check 补全 plan / subscription 信息。

    这是 best-effort 辅助能力：失败、结构不符合预期、无 plan 时均返回 None，
    调用方继续使用 id_token 里的信息，不影响 token 刷新主流程。
    """
    org_id = str(org_id or _extract_org_id_from_token(access_token) or "")
    workspace_id = str(workspace_id or "")
    payload = _fetch_accounts_check_payload_sync(
        access_token, workspace_id=workspace_id, proxy_channel=proxy_channel,
    )
    if not payload:
        return None
    try:
        candidates = _accounts_check_candidates(payload, email=email)
        return _select_accounts_check_candidate(
            candidates, workspace_id=workspace_id, org_id=org_id,
        )
    except (TypeError, ValueError, AttributeError):
        # Optional metadata must not discard a successfully rotated token pair.
        return None


def enrich_token_response_sync(data: dict, *, workspace_id: str | None = None,
                               org_id: str | None = None,
                               proxy_channel: str = "") -> dict:
    """用 accounts/check 补全 token 响应中的 plan / subscription 信息。"""
    if not isinstance(data, dict) or not data.get("access_token"):
        return data

    selected_org_id = org_id or _extract_org_id_from_token(data.get("access_token")) or ""
    selected_workspace_id = workspace_id or ""
    selected_email = ""
    if data.get("id_token"):
        try:
            info = extract_user_info(decode_id_token(data["id_token"]))
            selected_org_id = selected_org_id or str(info.get("organization_id") or "")
            selected_workspace_id = selected_workspace_id or str(
                info.get("workspace_id") or info.get("chatgpt_account_id") or ""
            )
            selected_email = str(info.get("email") or "")
        except Exception:
            selected_org_id = selected_org_id or ""
    info = fetch_accounts_check_sync(
        data.get("access_token", ""),
        org_id=selected_org_id,
        workspace_id=selected_workspace_id,
        email=selected_email,
        proxy_channel=proxy_channel,
    )
    if not info:
        return data

    enriched = dict(data)
    for key in (
        # chatgpt_account_id/workspace_id 必须来自 token/id_token 本身；
        # accounts/check 只用于按当前 identity 补 plan/name/subscription，不能改主键。
        "workspace_name", "workspace_type",
        "organization_id", "plan_type", "subscription_expires_at", "email",
    ):
        val = info.get(key)
        if val:
            enriched[key] = val
    enriched.update(codex_workspace_routing_patch(info))
    return enriched

@diagnose('openai', 'login_complete', 'token_exchange')
def exchange_code_sync(code: str, code_verifier: str,
                       *, redirect_uri: str | None = None) -> dict:
    """同步版：换 token。mockMode 下返回假 token 响应。"""
    if _mock_mode_enabled():
        return _mock_token_response()
    return enrich_token_response_sync(_post_token_form({
        "grant_type": "authorization_code",
        "client_id": CLIENT_ID,
        "code": code,
        "redirect_uri": redirect_uri or REDIRECT_URI,
        "code_verifier": code_verifier,
    }))


async def exchange_code(code: str, code_verifier: str,
                        *, redirect_uri: str | None = None) -> dict:
    return await asyncio.to_thread(
        exchange_code_sync, code, code_verifier, redirect_uri=redirect_uri
    )


@diagnose('openai', 'refresh', 'token_refresh')
def refresh_sync(refresh_token: str, *, email: str | None = None,
                 workspace_id: str | None = None,
                 org_id: str | None = None,
                 account_key: str = "") -> dict:
    """同步版：用 refresh_token 换新 access_token。

    email 仅用于 mockMode 伪造 id_token 时保持 email 一致，真实 HTTP 不用。
    """
    if _mock_mode_enabled():
        return _mock_token_response(email, workspace_id=workspace_id, org_id=org_id)
    # 与 codex-rs/login/src/auth/manager.rs:817 对齐：refresh 走 JSON，仅 3 字段，不带 scope。
    proxy_channel = f"oauth:{account_key}" if account_key else ""
    return enrich_token_response_sync(_post_token_json({
        "client_id": CLIENT_ID,
        "grant_type": "refresh_token",
        "refresh_token": refresh_token,
    }, proxy_channel=proxy_channel), workspace_id=workspace_id, org_id=org_id,
        proxy_channel=proxy_channel)


async def refresh(refresh_token: str, *, email: str | None = None,
                  workspace_id: str | None = None,
                  org_id: str | None = None) -> dict:
    return await asyncio.to_thread(
        refresh_sync, refresh_token,
        email=email, workspace_id=workspace_id, org_id=org_id,
    )


def revoke_sync(*, refresh_token: str = "", access_token: str = "",
                account_key: str = "") -> bool:
    """Best-effort-compatible Codex logout revocation.

    Prefer the refresh token, falling back to the access token.  Callers own
    local credential deletion and must continue it when this request fails.
    """
    token = str(refresh_token or access_token or "")
    if not token or _mock_mode_enabled():
        return False
    token_kind = "refresh_token" if refresh_token else "access_token"
    body = {"token": token, "token_type_hint": token_kind}
    if token_kind == "refresh_token":
        body["client_id"] = CLIENT_ID
    resp = network.post_sync(
        REVOKE_URL,
        json=body,
        headers={
            "content-type": "application/json",
            "accept": "application/json",
            "user-agent": codex_cli_user_agent(),
            "originator": codex_originator(),
        },
        timeout=_REVOKE_HTTP_TIMEOUT,
        proxy_purpose="oauth_openai",
        proxy_channel=f"oauth:{account_key}" if account_key else "",
    )
    resp.raise_for_status()
    return True


async def revoke(*, refresh_token: str = "", access_token: str = "",
                 account_key: str = "") -> bool:
    return await asyncio.to_thread(
        revoke_sync, refresh_token=refresh_token, access_token=access_token,
        account_key=account_key,
    )


# ─── ChatGPT/Codex quota: wham/usage ─────────────────────────────

def _coerce_float(v: Any) -> float | None:
    try:
        if v is None:
            return None
        parsed = float(v)
    except (TypeError, ValueError):
        return None
    return parsed if math.isfinite(parsed) else None


def _clamp_percent(value: float | None) -> float | None:
    return None if value is None else max(0.0, min(100.0, value))


def _coerce_int(v: Any) -> int | None:
    try:
        if v is None:
            return None
        return int(v)
    except (TypeError, ValueError):
        return None


_CODEX_MAX_RESET_HORIZON_SECONDS = 45 * 86400
_CODEX_EARLIEST_RESET_SECONDS = 946684800  # 2000-01-01; not a relative duration.


def _codex_integer_seconds(value: Any) -> int | None:
    """Parse integral seconds without silently truncating floats or accepting bools."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value) if math.isfinite(value) and value.is_integer() else None
    if isinstance(value, str):
        text = value.strip()
        if text and text.isascii() and text.isdecimal():
            try:
                return int(text)
            except ValueError:
                pass
    return None


def parse_codex_reset_at(value: Any, *, observed_at: Any = None,
                         window_minutes: Any = None) -> int | None:
    """Accept plausible absolute Unix seconds (never infer milliseconds).

    `observed_at` is Unix *seconds*, not the millisecond observation clock used
    by quota persistence. A past real timestamp is retained so recovery can
    identify an expired window. The optional window length does not change the
    unit or 45-day upper bound (5h, 7d and 30d windows all fit).
    """
    clock = time.time() if observed_at is None else observed_at
    if isinstance(clock, float) and math.isfinite(clock):
        now = int(clock)  # Unix observation seconds may contain a fractional part.
    else:
        now = _codex_integer_seconds(clock)
    ts = _codex_integer_seconds(value)
    if (now is None or ts is None
            or not _CODEX_EARLIEST_RESET_SECONDS <= now < 10_000_000_000):
        return None
    if _CODEX_EARLIEST_RESET_SECONDS <= ts <= now + _CODEX_MAX_RESET_HORIZON_SECONDS:
        return ts
    return None


def _codex_reset_after(value: Any, *, observed_at: int) -> int | None:
    """Validate a relative fallback before it can become an absolute reset."""
    after = _codex_integer_seconds(value)
    if after is None or not 0 <= after <= _CODEX_MAX_RESET_HORIZON_SECONDS:
        return None
    if parse_codex_reset_at(observed_at + after, observed_at=observed_at) is None:
        return None
    return after


def _iso_from_epoch_or_after(*, reset_at: Any = None,
                             reset_after_seconds: Any = None) -> str | None:
    now = int(time.time())
    ts = parse_codex_reset_at(reset_at, observed_at=now)
    if ts is None:
        after = _codex_reset_after(reset_after_seconds, observed_at=now)
        if after is None:
            return None
        ts = now + after
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))


def _wham_window_block(win: dict | None) -> dict:
    if not isinstance(win, dict):
        return {}
    util = _clamp_percent(_coerce_float(win.get("used_percent")))
    if util is None:
        return {}
    return {
        "utilization": util,
        "resets_at": _iso_from_epoch_or_after(
            reset_at=win.get("reset_at"),
            reset_after_seconds=win.get("reset_after_seconds"),
        ),
        "limit_window_seconds": _coerce_int(win.get("limit_window_seconds")),
    }


def _wham_snapshot_window(win: Any) -> dict | None:
    """Map a WHAM window to the same snapshot shape used by headers/WS events."""
    if not isinstance(win, dict):
        return None
    used = _clamp_percent(_coerce_float(win.get("used_percent")))
    seconds = _coerce_int(win.get("limit_window_seconds"))
    now = int(time.time())
    reset_at = parse_codex_reset_at(win.get("reset_at"), observed_at=now)
    reset_after = _codex_reset_after(win.get("reset_after_seconds"), observed_at=now)
    if reset_at is None and reset_after is not None:
        reset_at = now + reset_after
    elif reset_at is not None:
        reset_after = max(0, reset_at - now)
    if used is None and seconds is None and reset_at is None:
        return None
    return {
        "used_percent": used,
        "window_minutes": int(seconds / 60) if seconds is not None else None,
        "reset_at": reset_at,
        "reset_after_seconds": reset_after,
    }


def _rate_limit_reached_kind(value: Any) -> str | None:
    if isinstance(value, dict):
        value = value.get("type")
    text = str(value or "").strip()
    return text or None


def _wham_window_looks_monthly(win: dict) -> bool:
    """Return True when a WHAM window is clearly longer than a weekly quota."""
    sec = _coerce_int(win.get("limit_window_seconds"))
    if sec is not None:
        return sec > _MONTHLY_QUOTA_WINDOW_THRESHOLD_SECONDS

    resets_at = win.get("resets_at")
    if isinstance(resets_at, str) and resets_at:
        try:
            from datetime import datetime, timezone

            dt = datetime.fromisoformat(resets_at.replace("Z", "+00:00"))
            return (
                dt - datetime.now(timezone.utc)
            ).total_seconds() > _MONTHLY_QUOTA_WINDOW_THRESHOLD_SECONDS
        except Exception:
            return False
    return False


def normalize_wham_usage(payload: dict) -> dict:
    """把 ChatGPT `backend-api/wham/usage` 响应规范成通用 usage 结构。

    wham 返回 primary_window / secondary_window；真实观测 primary=5h、
    secondary=7d，但这里仍优先按 limit_window_seconds 做小窗/大窗映射，
    避免把字段名硬编码成业务语义。
    """
    rate = payload.get("rate_limit") if isinstance(payload, dict) else None
    if not isinstance(rate, dict):
        rate = {}

    windows: list[tuple[str, int | None, dict]] = []
    for name in ("primary_window", "secondary_window"):
        raw = rate.get(name)
        block = _wham_window_block(raw)
        if not block:
            continue
        windows.append((name, block.get("limit_window_seconds"), block))

    five_hour: dict = {}
    seven_day: dict = {}
    thirty_day: dict = {}
    monthly_windows = [item for item in windows if _wham_window_looks_monthly(item[2])]
    if monthly_windows:
        # A payload can contain 5h+30d or 7d+30d. Classify the monthly window
        # before applying the legacy small/large 5h/7d ordering; otherwise the
        # large window is mislabeled as 7d. If malformed input repeats a monthly
        # semantic, retain the higher utilization fail-closed.
        monthly = max(
            monthly_windows,
            key=lambda item: float(item[2].get("utilization") or 0),
        )
        thirty_day = dict(monthly[2])
        remaining = [item for item in windows if item not in monthly_windows]
        if remaining:
            name, sec, block = remaining[0]
            if sec is not None:
                if sec <= 6 * 3600:
                    five_hour = dict(block)
                else:
                    seven_day = dict(block)
            elif name == "primary_window":
                five_hour = dict(block)
            else:
                seven_day = dict(block)
    elif len(windows) >= 2:
        # 有窗口长度时，小窗口归 5h，大窗口归 7d。缺长度的排到后面；
        # 两个都缺时按 wham 当前语义 fallback：primary=5h、secondary=7d。
        if any(sec is not None for _, sec, _ in windows):
            ordered = sorted(windows, key=lambda item: item[1] if item[1] is not None else 10**18)
        else:
            ordered = windows
        five_hour = dict(ordered[0][2])
        seven_day = dict(ordered[-1][2])
    elif len(windows) == 1:
        name, sec, block = windows[0]
        # 单窗口时仍尽量按窗口长度判断；缺长度则按字段名做保守 fallback。
        if sec is not None:
            if sec <= 6 * 3600:
                five_hour = dict(block)
            else:
                seven_day = dict(block)
        elif name == "primary_window":
            five_hour = dict(block)
        else:
            seven_day = dict(block)

    if thirty_day.get("limit_window_seconds") is not None:
        thirty_day["window_seconds"] = thirty_day.get("limit_window_seconds")

    # 内部辅助字段不写进通用展示路径。
    for block in (five_hour, seven_day, thirty_day):
        block.pop("limit_window_seconds", None)

    credits = payload.get("credits") if isinstance(payload, dict) else None
    if not isinstance(credits, dict):
        credits = {}
    credit_balance = _coerce_float(credits.get("balance"))
    extra_enabled = bool(
        credits.get("has_credits")
        or credits.get("unlimited")
        or credit_balance is not None
    )

    reset_credits = payload.get("rate_limit_reset_credits") if isinstance(payload, dict) else None
    if not isinstance(reset_credits, dict):
        reset_credits = None
    reset_credit_count = _coerce_int((reset_credits or {}).get("available_count"))
    reset_credit_summary = (
        {"available_count": reset_credit_count}
        if reset_credit_count is not None else None
    )

    rate_limits = [{
        "limit_id": "codex",
        "limit_name": None,
        "primary": _wham_snapshot_window(rate.get("primary_window")),
        "secondary": _wham_snapshot_window(rate.get("secondary_window")),
        "normal_model_slug": None,
    }]
    additional = payload.get("additional_rate_limits") if isinstance(payload, dict) else None
    if isinstance(additional, list):
        for item in additional:
            if not isinstance(item, dict):
                continue
            details = item.get("rate_limit")
            if not isinstance(details, dict):
                details = {}
            limit_id = str(item.get("metered_feature") or item.get("limit_id") or "").strip()
            limit_name = str(item.get("limit_name") or "").strip()
            if not (limit_id or limit_name):
                continue
            rate_limits.append({
                "limit_id": (limit_id or limit_name).lower().replace("-", "_"),
                "limit_name": limit_name or None,
                "primary": _wham_snapshot_window(details.get("primary_window")),
                "secondary": _wham_snapshot_window(details.get("secondary_window")),
                "normal_model_slug": str(item.get("normal_model_slug") or "") or None,
            })

    raw_spend = payload.get("spend_control") if isinstance(payload, dict) else None
    spend = {}
    if isinstance(raw_spend, dict):
        if isinstance(raw_spend.get("reached"), bool):
            spend["reached"] = raw_spend["reached"]
        if isinstance(raw_spend.get("individual_limit"), dict):
            spend["individual_limit"] = dict(raw_spend["individual_limit"])

    return {
        "five_hour": five_hour,
        "seven_day": seven_day,
        "seven_day_sonnet": {},
        "seven_day_opus": {},
        "extra_usage": {
            "is_enabled": extra_enabled,
            "used_credits": 0,
            "monthly_limit": 0,
            "utilization": 0,
            "balance": credit_balance,
            "unlimited": bool(credits.get("unlimited")),
            "overage_limit_reached": bool(credits.get("overage_limit_reached")),
        },
        "openai": {
            "source": "wham_usage",
            "plan_type": payload.get("plan_type") if isinstance(payload, dict) else None,
            "allowed": rate.get("allowed"),
            "limit_reached": rate.get("limit_reached"),
            "spend_control": spend,
            "overage_limit_reached": credits.get("overage_limit_reached") is True,
            "rate_limit_reached_type": _rate_limit_reached_kind(
                payload.get("rate_limit_reached_type") if isinstance(payload, dict) else None
            ),
            # Normalization also maps missing/invalid values to None. Only a
            # literal upstream null can discharge an older cached refusal.
            "rate_limit_reached_type_explicit_null": (
                isinstance(payload, dict)
                and "rate_limit_reached_type" in payload
                and payload["rate_limit_reached_type"] is None
            ),
            "credits": {
                "has_credits": credits.get("has_credits")
                if isinstance(credits.get("has_credits"), bool) else None,
                "unlimited": credits.get("unlimited")
                if isinstance(credits.get("unlimited"), bool) else None,
                "balance": credits.get("balance"),
            },
            "rate_limits": rate_limits,
            "additional_rate_limits": rate_limits[1:],
            "thirty_day": thirty_day,
            "rate_limit_reset_credits": reset_credit_summary,
        },
    }


def _mock_wham_payload() -> dict:
    now = int(time.time())
    return {
        "user_id": "mock-user",
        "account_id": "mock-acct",
        "email": "mock-openai@local",
        "plan_type": "plus",
        "rate_limit": {
            "allowed": True,
            "limit_reached": False,
            "primary_window": {
                "used_percent": 1,
                "limit_window_seconds": 18000,
                "reset_after_seconds": 3600,
                "reset_at": now + 3600,
            },
            "secondary_window": {
                "used_percent": 3,
                "limit_window_seconds": 604800,
                "reset_after_seconds": 604800,
                "reset_at": now + 604800,
            },
        },
        "credits": {"has_credits": False, "unlimited": False},
        "rate_limit_reset_credits": {"available_count": 2},
    }


def _mock_rate_limit_reset_credits_payload() -> dict:
    now = int(time.time())
    return {
        "available_count": 2,
        "total_earned_count": 2,
        "credits": [
            {
                "id": "mock-reset-credit-1",
                "reset_type": "codex_rate_limits",
                "status": "available",
                "granted_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 86400)),
                "expires_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now + 30 * 86400)),
            },
            {
                "id": "mock-reset-credit-2",
                "reset_type": "codex_rate_limits",
                "status": "available",
                "granted_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 2 * 86400)),
                "expires_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now + 29 * 86400)),
            },
        ],
    }


def fetch_wham_usage_sync(access_token: str, *, account_id: str | None = None,
                          account_key: str = "") -> dict:
    """主动拉 ChatGPT/Codex quota。

    失败会抛异常；调用方必须把失败视为“额度未知”，不能用旧/空数据恢复
    quota disabled 账号。响应头实时 quota 仍由 failover/openai 子模块采样。
    """
    if _mock_mode_enabled():
        return normalize_wham_usage(_mock_wham_payload())

    headers = {
        "authorization": f"Bearer {access_token}",
        "accept": "application/json",
        "user-agent": codex_cli_user_agent(),
    }
    # Codex 官方 BackendClient 会把 ChatGPT account/workspace id 一并带到
    # usage 请求里。单工作区账号通常只靠 Bearer 也能成功，但多工作区账号
    # 最好显式路由到当前账户，避免刷新到错误 workspace 或被上游收紧鉴权。
    if account_id:
        headers["ChatGPT-Account-ID"] = account_id

    resp = network.get_sync(
        WHAM_USAGE_URL,
        headers=headers,
        timeout=_WHAM_USAGE_TIMEOUT,
        proxy_purpose="oauth_openai",
        proxy_channel=f"oauth:{account_key}" if account_key else "",
    )
    resp.raise_for_status()
    return normalize_wham_usage(resp.json())


async def fetch_wham_usage(access_token: str, *, account_id: str | None = None,
                           account_key: str = "") -> dict:
    kwargs = {"account_id": account_id}
    try:
        params = inspect.signature(fetch_wham_usage_sync).parameters.values()
        accepts_account_key = any(
            p.kind is inspect.Parameter.VAR_KEYWORD or
            (p.name == "account_key" and p.kind is not inspect.Parameter.POSITIONAL_ONLY)
            for p in params
        )
    except (TypeError, ValueError):
        # Opaque extension/builtin: prefer one modern invocation over a
        # potentially duplicated request triggered by catching TypeError.
        accepts_account_key = True
    if accepts_account_key:
        kwargs["account_key"] = account_key
    return await asyncio.to_thread(fetch_wham_usage_sync, access_token, **kwargs)


def _normalize_reset_credit_timestamp(value: Any) -> str | None:
    if value in (None, ""):
        return None
    if isinstance(value, (int, float)):
        return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(int(value)))
    return str(value)


def normalize_rate_limit_reset_credits(payload: dict) -> dict:
    """Normalize WHAM rate-limit reset credit detail payload.

    The upstream endpoint returns `credits` with `granted_at` / `expires_at`
    RFC3339 strings and an authoritative `available_count`. It intentionally
    returns details for at most the first 10 available cards and has no cursor.
    Keep only the fields Parrot needs for display / explicit redemption UX.
    """
    if not isinstance(payload, dict):
        payload = {}

    data: list[dict] = []
    credits = payload.get("credits")
    if isinstance(credits, list):
        for item in credits:
            if not isinstance(item, dict):
                continue
            normalized = {
                "id": str(item.get("id") or ""),
                "reset_type": str(item.get("reset_type") or ""),
                "status": str(item.get("status") or ""),
                "granted_at": _normalize_reset_credit_timestamp(item.get("granted_at")),
                "expires_at": _normalize_reset_credit_timestamp(item.get("expires_at")),
            }
            for key in ("title", "description"):
                text = str(item.get(key) or "").strip()
                if text:
                    normalized[key] = text
            data.append(normalized)

    available_count = _coerce_int(payload.get("available_count"))
    if available_count is None:
        available_count = len(data)
    return {
        "available_count": available_count,
        "data": data,
    }


def fetch_rate_limit_reset_credits_sync(access_token: str, *,
                                        account_id: str | None = None,
                                        account_key: str = "") -> dict:
    """Fetch available OpenAI/Codex reset-credit cards from ChatGPT WHAM.

    This mirrors openai/codex `list_rate_limit_reset_credits`: Parrot uses its
    own OAuth account token and optional ChatGPT-Account-ID routing header; it
    never reads the local Codex CLI auth file.
    """
    if not access_token:
        raise ValueError("access_token must not be empty")

    if _mock_mode_enabled():
        return normalize_rate_limit_reset_credits(_mock_rate_limit_reset_credits_payload())

    headers = {
        "authorization": f"Bearer {access_token}",
        "accept": "application/json",
        "user-agent": codex_cli_user_agent(),
    }
    if account_id:
        headers["ChatGPT-Account-ID"] = account_id

    resp = network.get_sync(
        WHAM_RESET_CREDIT_LIST_URL,
        headers=headers,
        timeout=_WHAM_RESET_CREDIT_LIST_TIMEOUT,
        proxy_purpose="oauth_openai",
        proxy_channel=f"oauth:{account_key}" if account_key else "",
    )
    resp.raise_for_status()
    return normalize_rate_limit_reset_credits(resp.json())


async def fetch_rate_limit_reset_credits(access_token: str, *,
                                         account_id: str | None = None,
                                         account_key: str = "") -> dict:
    return await asyncio.to_thread(
        fetch_rate_limit_reset_credits_sync, access_token,
        account_id=account_id, account_key=account_key,
    )


_RESET_CREDIT_OUTCOME_MAP = {
    "reset": "reset",
    "nothing_to_reset": "nothingToReset",
    "no_credit": "noCredit",
    "already_redeemed": "alreadyRedeemed",
}


def consume_rate_limit_reset_credit_sync(access_token: str, *,
                                         idempotency_key: str,
                                         account_id: str | None = None,
                                         credit_id: str | None = None,
                                         account_key: str = "") -> dict:
    """Consume one official OpenAI/Codex banked rate-limit reset credit.

    This is the upstream reset-credit path added by openai/codex:
    POST /backend-api/wham/rate-limit-reset-credits/consume with
    {"redeem_request_id": <idempotency_key>}.
    """
    if not idempotency_key:
        raise ValueError("idempotency_key must not be empty")

    if _mock_mode_enabled():
        return {
            "outcome": "reset",
            "code": "reset",
            "windows_reset": 1,
            "idempotency_key": idempotency_key,
            **({"credit_id": str(credit_id)} if credit_id else {}),
        }

    headers = {
        "authorization": f"Bearer {access_token}",
        "accept": "application/json",
        "content-type": "application/json",
        "user-agent": codex_cli_user_agent(),
    }
    if account_id:
        headers["ChatGPT-Account-ID"] = account_id

    body = {"redeem_request_id": idempotency_key}
    selected_credit_id = str(credit_id or "").strip()
    if selected_credit_id:
        body["credit_id"] = selected_credit_id
    resp = network.post_sync(
        WHAM_RESET_CREDIT_CONSUME_URL,
        headers=headers,
        json=body,
        timeout=_WHAM_RESET_CREDIT_TIMEOUT,
        proxy_purpose="oauth_openai",
        proxy_channel=f"oauth:{account_key}" if account_key else "",
    )
    resp.raise_for_status()
    data = resp.json()
    code = str(data.get("code") or "").strip()
    outcome = _RESET_CREDIT_OUTCOME_MAP.get(code, code)
    return {
        "outcome": outcome,
        "code": code,
        "windows_reset": _coerce_int(data.get("windows_reset")) or 0,
        "idempotency_key": idempotency_key,
        "raw": data,
    }


async def consume_rate_limit_reset_credit(access_token: str, *,
                                          idempotency_key: str,
                                          account_id: str | None = None,
                                          credit_id: str | None = None,
                                          account_key: str = "") -> dict:
    return await asyncio.to_thread(
        consume_rate_limit_reset_credit_sync, access_token,
        idempotency_key=idempotency_key, account_id=account_id,
        credit_id=credit_id, account_key=account_key,
    )


# ─── id_token 解码 ───────────────────────────────────────────────

class IDTokenError(ValueError):
    pass


def decode_id_token(id_token: str, *, verify_exp: bool = False,
                    skew_seconds: int = 120) -> dict:
    """解码 id_token JWT 的 payload（**不验签**）。

    仅在 verify_exp=True 时校验 exp（允许 120s 时钟偏差）。默认不校验——
    OAuth 流程里我们立即使用它抽取 email 等字段，对 exp 不敏感。
    """
    return _decode_jwt_payload(
        id_token, verify_exp, skew_seconds, IDTokenError, base64, json, time,
    )


def extract_user_info(id_token_claims: dict) -> dict:
    """从 id_token claims 抽取账户元信息。

    返回字段：email, chatgpt_account_id, organization_id, plan_type,
    organizations（原始列表，便于后续调试）。缺失项为空字符串 / 空列表。
    """
    email = str(id_token_claims.get("email") or "")
    openai_auth = id_token_claims.get("https://api.openai.com/auth") or {}
    if not isinstance(openai_auth, dict):
        openai_auth = {}

    chatgpt_account_id = str(openai_auth.get("chatgpt_account_id") or "")
    workspace_id = str(openai_auth.get("workspace_id") or chatgpt_account_id or "")
    plan_type = str(openai_auth.get("chatgpt_plan_type") or "")
    organizations = openai_auth.get("organizations") or []
    if not isinstance(organizations, list):
        organizations = []

    organization_id = ""
    selected_org: dict | None = None
    for org in organizations:
        if isinstance(org, dict) and org.get("is_default"):
            selected_org = org
            organization_id = str(org.get("id") or "")
            break
    if not organization_id and organizations:
        first = organizations[0]
        if isinstance(first, dict):
            selected_org = first
            organization_id = str(first.get("id") or "")

    workspace_name = ""
    if selected_org:
        workspace_name = str(
            selected_org.get("workspace_name")
            or selected_org.get("name")
            or selected_org.get("title")
            or ""
        )
    workspace_type = _infer_workspace_type(plan_type=plan_type, org=selected_org)

    return {
        "email": email,
        "chatgpt_account_id": chatgpt_account_id,
        "workspace_id": workspace_id,
        "workspace_name": workspace_name,
        "workspace_type": workspace_type,
        "organization_id": organization_id,
        "plan_type": plan_type,
        "organizations": organizations,
    }


# ─── 响应头解析：Codex rate limit ─────────────────────────────────

def _parse_float(headers: dict, key: str) -> float | None:
    v = headers.get(key)
    if v is None:
        return None
    try:
        parsed = float(v)
    except (TypeError, ValueError):
        return None
    return parsed if math.isfinite(parsed) else None


def _parse_int(headers: dict, key: str) -> int | None:
    v = headers.get(key)
    if v is None:
        return None
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def _parse_bool(headers: dict, key: str) -> bool | None:
    value = headers.get(key)
    if isinstance(value, bool):
        return value
    text = str(value or "").strip().lower()
    if text in {"true", "1"}:
        return True
    if text in {"false", "0"}:
        return False
    return None


def _normalize_limit_id(value: Any) -> str:
    return str(value or "").strip().lower().replace("-", "_")


def _is_empty_zero_minute_window(minutes: int | None, used: float | None) -> bool:
    """Codex single-window plans (e.g. prolite) emit a dummy secondary header with
    ``window_minutes=0`` and ``used_percent=0``. Never treat a 0-minute placeholder as a real window."""
    return minutes is not None and minutes <= 0 and (used is None or used <= 0)


def _parse_iso_ts(value: Any) -> float | None:
    if not isinstance(value, str) or not value.strip():
        return None
    from datetime import datetime, timezone
    try:
        dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except (ValueError, TypeError):
        return None


def _wham_payload_has_windows(raw: dict | None) -> bool:
    if not isinstance(raw, dict):
        return False
    openai = raw.get("openai")
    if not isinstance(openai, dict) or openai.get("source") != "wham_usage":
        return False
    limits = openai.get("rate_limits")
    return isinstance(limits, list) and len(limits) > 0


def _wham_omits_window(raw: dict, window: str) -> bool:
    block = (raw.get("openai") or {}).get("thirty_day") if window == "thirty_day" else raw.get(window)
    return not (isinstance(block, dict) and _coerce_float(block.get("utilization")) is not None)


def is_stale_omitted_openai_window(
    row: dict | None,
    window: str,
    *,
    raw: dict | None = None,
    now_s: float | None = None,
) -> bool:
    """Return True when a cached OpenAI window is absent from the latest full WHAM
    response and can safely be dropped without weakening active quota protection."""
    if not isinstance(row, dict) or window not in ("five_hour", "seven_day", "thirty_day"):
        return False
    if raw is None:
        raw_text = row.get("raw_data")
        if isinstance(raw_text, str) and raw_text:
            try:
                parsed = json.loads(raw_text)
                raw = parsed if isinstance(parsed, dict) else None
            except (TypeError, ValueError):
                raw = None
    if not _wham_payload_has_windows(raw) or not _wham_omits_window(raw, window):
        return False
    util = _coerce_float(row.get(f"{window}_util"))
    if util is None:
        return False
    if util <= 0:
        return True
    reset_ts = _parse_iso_ts(row.get(f"{window}_reset"))
    if reset_ts is not None:
        return reset_ts <= (time.time() if now_s is None else float(now_s))
    return False


def is_bogus_zero_min_openai_5h(row: dict | None) -> bool:
    """Return True when a persisted ``five_hour_util == 0`` row came from a 0-minute placeholder header."""
    if not isinstance(row, dict):
        return False
    fh = _coerce_float(row.get("five_hour_util"))
    if fh is None or fh > 0:
        return False
    for raw_name in ("secondary", "primary"):
        wmin = _coerce_int(row.get(f"codex_{raw_name}_window_min"))
        used = _coerce_float(row.get(f"codex_{raw_name}_used_pct"))
        if _is_empty_zero_minute_window(wmin, used):
            return True
    try:
        obs = json.loads(row.get("codex_window_observations") or "{}").get("five_hour")
        if isinstance(obs, dict) and _is_empty_zero_minute_window(
            _coerce_int(obs.get("window_min")), _coerce_float(obs.get("used_pct")),
        ):
            return True
    except (TypeError, ValueError):
        pass
    return False


def _header_rate_limit_window(flat: dict, prefix: str, name: str,
                              now_seconds: int) -> dict | None:
    used = _clamp_percent(_parse_float(flat, f"{prefix}-{name}-used-percent"))
    minutes = _parse_int(flat, f"{prefix}-{name}-window-minutes")
    if _is_empty_zero_minute_window(minutes, used):
        return None
    reset_at = parse_codex_reset_at(
        flat.get(f"{prefix}-{name}-reset-at"), observed_at=now_seconds,
        window_minutes=minutes,
    )
    legacy_after = _codex_reset_after(
        flat.get(f"{prefix}-{name}-reset-after-seconds"), observed_at=now_seconds,
    )
    if used is None and minutes is None and reset_at is None and legacy_after is None:
        return None
    reset_after = (
        max(0, reset_at - now_seconds) if reset_at is not None else legacy_after
    )
    return {
        "used_percent": used,
        "window_minutes": minutes,
        "reset_at": reset_at,
        "reset_after_seconds": reset_after,
    }


def _header_rate_limit_family(flat: dict, limit_name: str,
                              now_seconds: int) -> dict | None:
    normalized_header_name = str(limit_name or "codex").strip().lower().replace("_", "-")
    prefix = f"x-{normalized_header_name}"
    primary = _header_rate_limit_window(flat, prefix, "primary", now_seconds)
    secondary = _header_rate_limit_window(flat, prefix, "secondary", now_seconds)
    parsed_name = str(flat.get(f"{prefix}-limit-name") or "").strip() or None
    if primary is None and secondary is None and parsed_name is None:
        return None
    return {
        "limit_id": _normalize_limit_id(normalized_header_name),
        "limit_name": parsed_name,
        "primary": primary,
        "secondary": secondary,
    }


def _apply_default_family_fields(snap: dict, family: dict) -> None:
    for name in ("primary", "secondary"):
        window = family.get(name) if isinstance(family, dict) else None
        snap[f"{name}_used_pct"] = window.get("used_percent") if window else None
        snap[f"{name}_reset_sec"] = window.get("reset_after_seconds") if window else None
        snap[f"{name}_reset_at"] = window.get("reset_at") if window else None
        snap[f"{name}_window_min"] = window.get("window_minutes") if window else None


def parse_rate_limit_headers(headers: Any) -> dict | None:
    """Normalize current and legacy Codex response-header quota protocols.

    The legacy top-level fields remain for existing persistence/disable logic.
    ``rate_limits`` additionally retains all dynamic families (for example
    ``x-gpt-reserve-*``), absolute reset timestamps, credits and reached type.
    """
    if headers is None or not hasattr(headers, "items"):
        return None
    flat = {str(k).lower(): v for k, v in headers.items()}
    now_seconds = int(time.time())

    family_names = {"codex"}
    for header_name in flat:
        for suffix in ("-primary-used-percent", "-secondary-used-percent"):
            if header_name.startswith("x-") and header_name.endswith(suffix):
                family = header_name[2:-len(suffix)]
                if family:
                    family_names.add(family)

    families: list[dict] = []
    for family_name in sorted(family_names, key=lambda value: (value != "codex", value)):
        family = _header_rate_limit_family(flat, family_name, now_seconds)
        if family is not None:
            families.append(family)

    has_credits = _parse_bool(flat, "x-codex-credits-has-credits")
    unlimited = _parse_bool(flat, "x-codex-credits-unlimited")
    balance_value = flat.get("x-codex-credits-balance")
    balance = str(balance_value).strip() if balance_value is not None else None
    if balance == "":
        balance = None
    credits = None
    if has_credits is not None or unlimited is not None or balance is not None:
        credits = {
            "has_credits": has_credits,
            "unlimited": unlimited,
            "balance": balance,
        }

    reached = str(flat.get("x-codex-rate-limit-reached-type") or "").strip() or None
    primary_over_secondary = _parse_float(
        flat, "x-codex-primary-over-secondary-limit-percent"
    )
    active_limit = _normalize_limit_id(flat.get("x-codex-active-limit")) or None
    if (not families and credits is None and reached is None
            and primary_over_secondary is None and active_limit is None):
        return None

    snap: dict[str, Any] = {
        "active_limit": active_limit,
        "primary_over_secondary_pct": primary_over_secondary,
        "credits": credits,
        "rate_limit_reached_type": reached,
        "rate_limits": families,
        "additional_rate_limits": [
            family for family in families if family.get("limit_id") != "codex"
        ],
        "fetched_at": int(time.time() * 1000),
    }
    default = next(
        (family for family in families if family.get("limit_id") == "codex"), None
    )
    if default is not None:
        _apply_default_family_fields(snap, default)
    else:
        _apply_default_family_fields(snap, {})
    return snap


def parse_rate_limit_event(event: Any) -> dict | None:
    """Normalize a current nested ``codex.rate_limits`` WebSocket event."""
    if not isinstance(event, dict) or event.get("type") != "codex.rate_limits":
        return None
    details = event.get("rate_limits")
    if not isinstance(details, dict):
        details = {}

    def event_window(value: Any) -> dict | None:
        if not isinstance(value, dict):
            return None
        used = _clamp_percent(_coerce_float(value.get("used_percent")))
        minutes = _coerce_int(value.get("window_minutes"))
        if _is_empty_zero_minute_window(minutes, used):
            return None
        now = int(time.time())
        reset_at = parse_codex_reset_at(
            value.get("reset_at"), observed_at=now, window_minutes=minutes,
        )
        legacy_after = _codex_reset_after(value.get("reset_after_seconds"), observed_at=now)
        if used is None and minutes is None and reset_at is None and legacy_after is None:
            return None
        return {
            "used_percent": used,
            "window_minutes": minutes,
            "reset_at": reset_at,
            "reset_after_seconds": (
                max(0, reset_at - now) if reset_at is not None else legacy_after
            ),
        }

    limit_id = _normalize_limit_id(
        event.get("metered_limit_name") or event.get("limit_name") or "codex"
    ) or "codex"
    family = {
        "limit_id": limit_id,
        "limit_name": None,
        "primary": event_window(details.get("primary")),
        "secondary": event_window(details.get("secondary")),
    }
    raw_credits = event.get("credits")
    credits = None
    if isinstance(raw_credits, dict):
        credits = {
            "has_credits": raw_credits.get("has_credits")
            if isinstance(raw_credits.get("has_credits"), bool) else None,
            "unlimited": raw_credits.get("unlimited")
            if isinstance(raw_credits.get("unlimited"), bool) else None,
            "balance": str(raw_credits.get("balance")).strip()
            if raw_credits.get("balance") not in (None, "") else None,
        }
    if family["primary"] is None and family["secondary"] is None and credits is None:
        # Older Parrot-compatible events used flat *_used_pct keys. Let the
        # caller's legacy adapter handle those rather than recording an empty
        # current-protocol snapshot.
        return None
    snap: dict[str, Any] = {
        "primary_over_secondary_pct": None,
        "credits": credits,
        "rate_limit_reached_type": None,
        "plan_type": event.get("plan_type"),
        "rate_limits": [family],
        "additional_rate_limits": [family] if limit_id != "codex" else [],
        "fetched_at": int(time.time() * 1000),
    }
    _apply_default_family_fields(snap, family if limit_id == "codex" else {})
    return snap


def merge_codex_rate_limits(*sources: tuple[Any, int]) -> list[dict]:
    """Merge partial families using their own observation clocks, not row age.

    Window clocks survive updates to another window/family. Legacy relative
    resets are anchored once at the observation time before caching/display.
    """
    merged: dict[str, dict] = {}
    for limits, fallback_ms in sources:
        if not isinstance(limits, list):
            continue
        for raw in limits:
            if not isinstance(raw, dict) or not raw.get("limit_id"):
                continue
            limit_id = str(raw["limit_id"])
            observed = _coerce_int(raw.get("observed_at"))
            if observed is None:
                observed = fallback_ms
            current = merged.setdefault(limit_id, {"limit_id": limit_id})
            if observed >= current.get("observed_at", -1):
                for key in ("limit_name", "normal_model_slug"):
                    if raw.get(key) is not None:
                        current[key] = raw[key]
                current["observed_at"] = observed
            for name in ("primary", "secondary"):
                window = raw.get(name)
                if not isinstance(window, dict):
                    continue
                window = dict(window)
                window_ms = _coerce_int(window.get("observed_at"))
                if window_ms is None:
                    window_ms = observed
                previous = current.get(name) or {}
                if window_ms < previous.get("observed_at", -1):
                    continue
                observed_seconds = window_ms // 1000
                reset_at = parse_codex_reset_at(
                    window.get("reset_at"), observed_at=observed_seconds,
                    window_minutes=window.get("window_minutes"),
                )
                after = _codex_reset_after(
                    window.get("reset_after_seconds"), observed_at=observed_seconds,
                )
                if reset_at is None and after is not None:
                    reset_at = observed_seconds + after
                elif reset_at is not None:
                    after = max(0, reset_at - observed_seconds)
                window["reset_at"] = reset_at
                window["reset_after_seconds"] = after

                previous_reset = parse_codex_reset_at(
                    previous.get("reset_at"), observed_at=observed_seconds,
                )
                previous_minutes = previous.get("window_minutes")
                previous_duration = _coerce_int(previous_minutes)
                new_minutes = window.get("window_minutes")
                changed_period = (
                    (previous_reset is not None and reset_at is not None
                     and reset_at != previous_reset)
                    or (previous_minutes is not None and new_minutes is not None
                        and previous_minutes != new_minutes)
                    or (previous_reset is not None and previous_reset <= observed_seconds)
                    # Without a reset anchor, a window older than its entire
                    # duration cannot be a partial observation of this cycle.
                    or (previous_reset is None and previous_duration is not None and previous_duration > 0
                        and window_ms - previous.get("observed_at", window_ms)
                        >= previous_duration * 60_000)
                )
                # Preserve older fields only within the same unexpired cycle.
                # In particular, never re-anchor its relative reset to this newer
                # used-percent observation: its absolute reset is the evidence.
                combined = {} if changed_period else dict(previous)
                for key, value in window.items():
                    if value is not None:
                        combined[key] = value
                if changed_period:
                    for key in ("reset_at", "reset_after_seconds", "window_minutes"):
                        if window.get(key) is None:
                            combined.pop(key, None)
                combined["observed_at"] = window_ms
                current[name] = combined
    return list(merged.values())


def codex_snapshot_window_map(snap: dict) -> dict[str, str]:
    """Map Codex primary/secondary headers to semantic 5h/7d/30d windows.

    Keep this mapping in one place: quota persistence and recovery must agree
    about which fresh WHAM window can supersede each response-header window.
    WHAM treats windows longer than eight days as monthly; use the same boundary
    here so observed 43200/43800-minute Codex windows map to ``thirty_day``
    instead of being mislabeled as ``seven_day``.
    """
    p_win = _coerce_int(snap.get("primary_window_min"))
    s_win = _coerce_int(snap.get("secondary_window_min"))
    monthly_min = _MONTHLY_QUOTA_WINDOW_THRESHOLD_SECONDS // 60
    p_monthly = p_win is not None and p_win > monthly_min
    s_monthly = s_win is not None and s_win > monthly_min

    if p_monthly or s_monthly:
        if p_monthly and s_monthly:
            return {"primary": "thirty_day", "secondary": "thirty_day"}
        if p_monthly:
            secondary = "five_hour" if s_win is None or s_win <= 360 else "seven_day"
            return {"primary": "thirty_day", "secondary": secondary}
        primary = "five_hour" if p_win is None or p_win <= 360 else "seven_day"
        return {"primary": primary, "secondary": "thirty_day"}

    use_5h_from_primary = False
    if p_win is not None and s_win is not None:
        if p_win < s_win:
            use_5h_from_primary = True
        else:
            pass
    elif p_win is not None:
        if p_win <= 360:
            use_5h_from_primary = True
        else:
            pass
    elif s_win is not None:
        if s_win <= 360:
            pass   # secondary 是 5h → primary 侧归 7d
        else:
            use_5h_from_primary = True
    else:
        pass        # 两边都没有 window_min：回落

    if use_5h_from_primary:
        return {"primary": "five_hour", "secondary": "seven_day"}
    return {"primary": "seven_day", "secondary": "five_hour"}


_CODEX_SEMANTIC_WINDOWS = ("five_hour", "seven_day", "thirty_day")


def sanitize_codex_window_observations(value: Any) -> dict[str, dict]:
    """Return valid per-semantic Codex evidence from persisted JSON/config."""
    if not isinstance(value, dict):
        return {}

    sanitized: dict[str, dict] = {}
    for semantic in _CODEX_SEMANTIC_WINDOWS:
        raw = value.get(semantic)
        if not isinstance(raw, dict):
            continue

        raw_name = raw.get("raw_name")
        if raw_name not in ("primary", "secondary"):
            continue
        used_pct = raw.get("used_pct")
        if isinstance(used_pct, bool):
            continue
        try:
            used_pct = float(used_pct)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(used_pct):
            continue

        observed_at = raw.get("observed_at")
        if isinstance(observed_at, bool):
            continue
        try:
            observed_at = int(observed_at)
        except (TypeError, ValueError, OverflowError):
            continue
        if observed_at < 0:
            continue

        item: dict[str, int | float | str] = {
            "raw_name": raw_name,
            "used_pct": used_pct,
            "observed_at": observed_at,
        }
        for field in ("reset_sec", "reset_at", "window_min"):
            field_value = raw.get(field)
            if field_value is None or isinstance(field_value, bool):
                continue
            try:
                field_value = int(field_value)
            except (TypeError, ValueError, OverflowError):
                continue
            if field_value >= 0:
                item[field] = field_value
        if _is_empty_zero_minute_window(item.get("window_min"), used_pct):  # type: ignore[arg-type]
            continue
        sanitized[semantic] = item
    return sanitized


def merge_codex_window_observations(*values: Any) -> dict[str, dict]:
    """Merge partial Codex snapshots without erasing unobserved windows."""
    merged: dict[str, dict] = {}
    for value in values:
        for semantic, candidate in sanitize_codex_window_observations(value).items():
            current = merged.get(semantic)
            if (
                current is None
                or candidate["observed_at"] >= current["observed_at"]
            ):
                merged[semantic] = candidate
    return merged


def codex_snapshot_window_observations(
    snap: dict, *, observed_at: Any = None,
) -> dict[str, dict]:
    """Normalize one raw Codex snapshot into timestamped semantic evidence."""
    if not isinstance(snap, dict):
        return {}
    if observed_at is None:
        observed_at = snap.get("fetched_at")
    if isinstance(observed_at, bool):
        return {}
    try:
        observed_at = int(observed_at)
    except (TypeError, ValueError, OverflowError):
        return {}
    if observed_at < 0:
        return {}

    window_map = codex_snapshot_window_map(snap)
    observations: dict[str, dict] = {}
    for raw_name in ("primary", "secondary"):
        used_pct = snap.get(f"{raw_name}_used_pct")
        if isinstance(used_pct, bool):
            continue
        try:
            used_pct = float(used_pct)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(used_pct):
            continue

        item: dict[str, int | float | str] = {
            "raw_name": raw_name,
            "used_pct": used_pct,
            "observed_at": observed_at,
        }
        for suffix in ("reset_sec", "reset_at", "window_min"):
            raw_value = snap.get(f"{raw_name}_{suffix}")
            if raw_value is None or isinstance(raw_value, bool):
                continue
            try:
                raw_value = int(raw_value)
            except (TypeError, ValueError, OverflowError):
                continue
            if raw_value >= 0:
                item[suffix] = raw_value
        if _is_empty_zero_minute_window(item.get("window_min"), used_pct):  # type: ignore[arg-type]
            continue

        semantic = window_map[raw_name]
        current = observations.get(semantic)
        if current is None or used_pct > current["used_pct"]:
            observations[semantic] = item
    return observations


def normalize_codex_snapshot(snap: dict) -> dict:
    """把 primary/secondary 响应头窗口映射到 5h/7d/30d。

    策略：有 window_minutes 时，较小窗口归为 5h、较大归为 7d；只有一边
    window_minutes 时按 ≤360 min 判 5h。超过 8 天的已知长窗口归为 30d；
    两边都缺 → 回落把 primary 当 7d。返回各实际出现语义窗口的 ``*_util``
    与 ``*_reset_sec`` 字段，沿用 oauth_quota_cache 的通用列名。
    """
    window_map = codex_snapshot_window_map(snap)

    normalized: dict[str, Any] = {}
    for raw_name in ("primary", "secondary"):
        semantic = window_map[raw_name]
        util_key = f"{semantic}_util"
        reset_key = f"{semantic}_reset_sec"
        util = snap.get(f"{raw_name}_used_pct")
        reset = snap.get(f"{raw_name}_reset_sec")
        win_min = _coerce_int(snap.get(f"{raw_name}_window_min"))
        if _is_empty_zero_minute_window(win_min, _coerce_float(util)):
            continue
        if util is None and reset is None:
            # window_min identifies semantics but is not quota evidence by
            # itself. Do not erase a fresher active WHAM value when utilization
            # and reset headers are both absent.
            continue

        # Duplicate semantic windows are malformed but possible. Keep the
        # higher utilization fail-closed instead of letting field order lower
        # the persisted quota evidence.
        current = normalized.get(util_key)
        if util is not None and (util_key not in normalized or current is None):
            normalized[util_key] = util
            normalized[reset_key] = reset
        elif util is not None:
            try:
                replace = float(util) > float(current)
            except (TypeError, ValueError):
                replace = False
            if replace:
                normalized[util_key] = util
                normalized[reset_key] = reset
        elif reset_key not in normalized:
            normalized[reset_key] = reset
    return normalized
