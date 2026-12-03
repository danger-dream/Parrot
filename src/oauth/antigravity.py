"""Antigravity / Google Code Assist OAuth provider.

OAuth contract:

  - Google authorization-code flow with PKCE for new login sessions
  - authorize: https://accounts.google.com/o/oauth2/v2/auth
  - token:     https://oauth2.googleapis.com/token
  - userinfo:  https://www.googleapis.com/oauth2/v2/userinfo?alt=json
  - project:   POST daily-cloudcode-pa.googleapis.com/v1internal:loadCodeAssist (or account request_base_url)
  - onboard:   POST daily-cloudcode-pa.googleapis.com/v1internal:onboardUser
  - credits:   same loadCodeAssist, ``paidTier.availableCredits`` / ``GOOGLE_ONE_AI``

Routing and Gemini↔Responses conversion live in
``src.channel.antigravity_oauth_channel`` and the Antigravity adapter.
Tests can enable mock mode via ``oauth.mockMode`` or
``DISABLE_OAUTH_NETWORK_CALLS=1``.
"""

from __future__ import annotations

from src.safe_diagnostics import diagnose

import asyncio
import base64
import hashlib
import math
import os
import re
import secrets
import time
from datetime import datetime, timezone
from typing import Any

import httpx
from urllib.parse import parse_qs, urlencode, urlparse

from .. import network
from ..antigravity import client_profile, catalog as ag_catalog


CLIENT_ID = "1071006060591-tmhssin2h21lcre235vtolojh4g403ep.apps.googleusercontent.com"
CLIENT_SECRET = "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"
CALLBACK_PORT = 51121
REDIRECT_URI = f"http://localhost:{CALLBACK_PORT}/oauth-callback"
OFFICIAL_REDIRECT_URI = "https://antigravity.google/oauth-callback"
SCOPES = (
    "https://www.googleapis.com/auth/cloud-platform "
    "https://www.googleapis.com/auth/userinfo.email "
    "https://www.googleapis.com/auth/userinfo.profile "
    "https://www.googleapis.com/auth/cclog "
    "https://www.googleapis.com/auth/experimentsandconfigs "
    "https://www.googleapis.com/auth/aicode"
)
AUTH_ENDPOINT = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_ENDPOINT = "https://oauth2.googleapis.com/token"
USERINFO_ENDPOINT = "https://www.googleapis.com/oauth2/v2/userinfo?alt=json"
API_ENDPOINT = "https://cloudcode-pa.googleapis.com"
DAILY_API_ENDPOINT = "https://daily-cloudcode-pa.googleapis.com"
API_VERSION = "v1internal"

DEFAULT_HUB_VERSION = client_profile.HUB_VERSION
DEFAULT_HUB_PLATFORM = client_profile.HUB_PLATFORM
DEFAULT_BUILD_CL = client_profile.BUILD_CL
DEFAULT_USER_AGENT = client_profile.USER_AGENT
DEFAULT_TLS_PROFILE = "antigravity-ls-2.36.0"
OAUTH_USER_AGENT = "Go-http-client/1.1"
NODE_API_CLIENT_UA = "google-api-nodejs-client/10.3.0"
GOOG_API_CLIENT_UA = "gl-node/22.21.1"
CREDIT_TYPE = "GOOGLE_ONE_AI"
TIER_LABELS = {
    "g1-pro-tier": "Google AI Pro",
    "g1-ultra-tier": "Google AI Ultra",
    "free-tier": "免费档",
    "standard-tier": "Antigravity",
    "mock-tier": "Mock",
}

_TOKEN_HTTP_TIMEOUT = 120.0
_API_HTTP_TIMEOUT = 30.0
_ONBOARD_ATTEMPTS = 5
_ONBOARD_POLL_SECONDS = 2.0

DEFAULT_IMAGE_MODELS = (
    "gemini-3.1-flash-image",
)


def _mock_mode_enabled() -> bool:
    if os.environ.get("DISABLE_OAUTH_NETWORK_CALLS") == "1":
        return True
    from .. import config
    return bool(config.get().get("oauth", {}).get("mockMode", False))


def _ag_cfg() -> dict[str, Any]:
    try:
        from .. import config
        cfg = config.get().get("antigravityOAuth")
        if isinstance(cfg, dict):
            return cfg
        default_cfg = config.DEFAULT_CONFIG.get("antigravityOAuth")
        return default_cfg if isinstance(default_cfg, dict) else {}
    except Exception:
        return {}


ANTIGRAVITY_DISABLED_MESSAGE = (
    "Antigravity OAuth 渠道开关已关闭，请先在「系统设置 → 渠道开关」中开启"
)


class AntigravityOAuthDisabledError(RuntimeError):
    """Raised when an Antigravity OAuth request is attempted while the channel switch is off."""


def is_oauth_enabled(cfg: dict[str, Any] | None = None) -> bool:
    """Default to enabled unless the global Antigravity OAuth switch is explicitly false."""
    if cfg is None:
        section = _ag_cfg()
    else:
        section = cfg.get("antigravityOAuth") if isinstance(cfg, dict) else None
    return not isinstance(section, dict) or section.get("enabled") is not False


def require_oauth_enabled(cfg: dict[str, Any] | None = None) -> None:
    if not is_oauth_enabled(cfg):
        raise AntigravityOAuthDisabledError(ANTIGRAVITY_DISABLED_MESSAGE)


def resolve_tls_fingerprint(section: Any) -> tuple[bool, str]:
    """Resolve effective (enabled, profile) from an ``antigravityOAuth`` section.

    Only an explicit boolean ``false`` disables TLS fingerprinting. Malformed or
    missing values default to enabled with ``DEFAULT_TLS_PROFILE``, and legacy
    profiles (``""``, ``chrome131``, ``antigravity-ls-2.22.0``) converge onto
    ``DEFAULT_TLS_PROFILE``. Newer official ``antigravity-ls-X.Y.Z`` profiles
    (for example after rolling back from a newer release) fall back to
    ``DEFAULT_TLS_PROFILE`` with a warning while still using Go LS impersonation.
    Other unknown explicit profiles are preserved so callers fail closed instead
    of silently downgrading to ordinary TLS.
    """
    if not isinstance(section, dict):
        return True, DEFAULT_TLS_PROFILE
    raw_fp = section.get("tlsFingerprint")
    if not isinstance(raw_fp, dict):
        return (False if raw_fp is False else True), DEFAULT_TLS_PROFILE
    enabled = False if raw_fp.get("enabled") is False else True
    profile = str(raw_fp.get("profile") or "").strip()
    if profile in {"", "chrome131", "antigravity-ls-2.22.0"}:
        profile = DEFAULT_TLS_PROFILE
    else:
        from ..transports.fingerprint import _warn_newer_profile_once, is_newer_official_profile
        if is_newer_official_profile(profile):
            if enabled:
                _warn_newer_profile_once(profile)
            profile = DEFAULT_TLS_PROFILE
    return enabled, profile


def request_sync(method: str, url: str, *, single_attempt: bool = False, **kwargs):
    require_oauth_enabled()
    from .. import oauth_manager
    account_key = str(kwargs.get("proxy_channel") or "").removeprefix("oauth:")
    base, _, rpc = url.rpartition(f"/{API_VERSION}:")
    control = rpc in {"loadCodeAssist", "retrieveUserQuotaSummary", "fetchAvailableModels", "claimBankedQuotaReset"}
    headers = kwargs.get("headers") or {}
    bearer = str(headers.get("authorization") or headers.get("Authorization") or "").removeprefix("Bearer ")
    account = oauth_manager.get_account(account_key) if control and account_key and bearer else None
    state_key = oauth_manager.account_state_key(account) if account else None

    def observe(response):
        if state_key is None:
            return response
        status = getattr(response, "status_code", None)
        # Observe the original trusted RPC response, before discovery wraps
        # errors or a partial quota snapshot can be mistaken for recovery.
        if isinstance(status, int) and (200 <= status < 300 or status >= 400):
            try:
                raw = response.json()
            except (AttributeError, ValueError):
                return response
            if not isinstance(raw, dict):
                return response
            if not isinstance(raw.get("error"), dict):
                raw = raw.get("response")
                if not isinstance(raw, dict) or not isinstance(raw.get("error"), dict):
                    return response
            from ..antigravity.quota import freeze_account_validation
            from ..providers.antigravity_errors import parse_antigravity_error
            signal = parse_antigravity_error(raw, http_status=status)
            error = httpx.HTTPStatusError("Antigravity control plane rejected the request",
                                          request=httpx.Request(method, url), response=response)
            # Quota RPCs also have an established legacy validationRequired
            # diagnostic (reason in metadata or exact upstream marker).
            if (rpc in {"loadCodeAssist", "retrieveUserQuotaSummary"}
                    and _safe_quota_error(error)["validation_required"]):
                signal["classification"] = "validation_required"
            if signal["classification"] == "validation_required":
                freeze_account_validation(account_key, signal, expected_state_key=state_key,
                                          base_url=base, access_token=bearer)
                if 200 <= status < 300:
                    raise error
        return response

    def validate():
        require_oauth_enabled()
        oauth_manager.validate_antigravity_automatic_request(account_key)
        oauth_manager.validate_antigravity_business_refresh(account_key)

    validate()
    extensions = dict(kwargs.get("extensions") or {})
    if single_attempt:
        kwargs["single_attempt"] = True
    fp_enabled, fp_profile = resolve_tls_fingerprint(_ag_cfg())
    if fp_enabled:
        from ..transports.fingerprint import validate_profile
        validate_profile(fp_profile)
        from ..transports.go_tls import request_sync as go_request_sync
        previous = extensions.get("parrot_before_native_handoff")

        def native_handoff():
            validate()
            if previous is not None:
                previous()
            validate()

        extensions["parrot_before_native_handoff"] = native_handoff
        kwargs["extensions"] = extensions
        return observe(go_request_sync(method, url, **kwargs))
    previous_trace = extensions.get("trace")

    def trace(name, info):
        sending = name in {"http11.send_request_headers.started", "http2.send_request_headers.started"}
        if sending:
            validate()
        if previous_trace is not None:
            previous_trace(name, info)
        if sending:
            validate()

    extensions["trace"] = trace
    kwargs["extensions"] = extensions
    request = network.get_sync if method.upper() == "GET" else network.post_sync
    return observe(request(url, **kwargs))


def _cfg_str(*keys: str, default: str) -> str:
    cfg = _ag_cfg()
    for key in keys:
        value = cfg.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return default


def client_id() -> str:
    return _cfg_str("clientId", "client_id", default=CLIENT_ID)


def client_secret() -> str:
    return _cfg_str("clientSecret", "client_secret", default=CLIENT_SECRET)


def redirect_uri() -> str:
    return _cfg_str("redirectUri", "redirect_uri", default=REDIRECT_URI)


def scopes() -> str:
    cfg = _ag_cfg()
    value = cfg.get("scope", cfg.get("scopes"))
    if isinstance(value, list):
        joined = " ".join(str(x).strip() for x in value if str(x).strip())
        if joined:
            return joined
    if isinstance(value, str) and value.strip():
        return value.strip()
    return SCOPES


def auth_url() -> str:
    return _cfg_str("authorizationEndpoint", "authorizationUrl", "authorizeUrl",
                    default=AUTH_ENDPOINT)


def token_url() -> str:
    return _cfg_str("tokenEndpoint", "tokenUrl", default=TOKEN_ENDPOINT)


def userinfo_url() -> str:
    return _cfg_str("userinfoEndpoint", "userinfoUrl", default=USERINFO_ENDPOINT)


def api_base_url() -> str:
    return _cfg_str("apiBaseUrl", "api_base_url", "baseUrl", default=API_ENDPOINT).rstrip("/")


def daily_api_base_url() -> str:
    return _cfg_str(
        "dailyApiBaseUrl", "daily_api_base_url",
        default=DAILY_API_ENDPOINT,
    ).rstrip("/")


def request_user_agent() -> str:
    return _cfg_str("userAgent", "user_agent", default=DEFAULT_USER_AGENT)


def onboard_user_agent() -> str:
    configured = _cfg_str("onboardUserAgent", "onboard_user_agent", default="")
    if configured:
        return configured
    return request_user_agent()


def goog_api_client() -> str:
    return _cfg_str("googApiClient", "goog_api_client", default=GOOG_API_CLIENT_UA)


def image_models() -> list[str]:
    cfg = _ag_cfg()
    value = cfg.get("imageModels")
    if isinstance(value, list):
        models = [str(x).strip() for x in value if str(x).strip()]
        if models:
            return models
    return list(DEFAULT_IMAGE_MODELS)


def request_api_base_url() -> str:
    """Default Antigravity Cloud Code endpoint (personal/Pro/Ultra use daily)."""
    return daily_api_base_url()


def effective_request_base_url(account: dict) -> str:
    """One selector for generation, discovery and endpoint-scoped quota evidence."""
    from .. import config
    cfg = {**(config.DEFAULT_CONFIG.get("antigravityOAuth") or {}), **_ag_cfg()}
    stored = str(account.get("request_base_url") or account.get("requestBaseUrl") or "").rstrip("/")
    prod = str(cfg.get("apiBaseUrl") or api_base_url()).rstrip("/")
    legacy = str(account.get("base_url") or account.get("baseUrl") or "").rstrip("/")
    if not stored and legacy and legacy not in {API_ENDPOINT, prod}:
        stored = legacy
    return str(stored or cfg.get("dailyApiBaseUrl") or request_api_base_url()).rstrip("/")


def model_at_generation_endpoint(account: dict, model: str) -> bool:
    """Source-aware discoveries are route-specific; source-less manual IDs stay valid."""
    catalog = account.get("account_model_catalog") or {}
    records = catalog.get("models") if isinstance(catalog, dict) else None
    record = next((r for r in records if isinstance(r, dict) and r.get("id") == model), None) if isinstance(records, list) else None
    if ag_catalog.disabled(model, record or {}):
        return False
    if not record:
        return not (
            isinstance(catalog, dict)
            and catalog.get("antigravityCatalogComplete") is True
            and catalog.get("antigravityGenerationBaseUrl") == effective_request_base_url(account)
        )
    if "antigravitySources" not in record:
        return True
    base = effective_request_base_url(account)
    if catalog.get("antigravityGenerationBaseUrl") != base:
        return False
    sources = record.get("antigravitySources")
    return isinstance(sources, list) and any(
        isinstance(source, dict) and source.get("baseUrl") == base
        and source.get("disabled") is not True for source in sources
    )


def _source_generation_metadata(source: dict) -> dict:
    result = {}
    enum = ag_catalog.model_enum(source.get("modelEnum"))
    if enum:
        result["modelEnum"] = enum
    provider_enum = ag_catalog.model_provider(source.get("modelProvider"))
    if provider_enum:
        result["modelProvider"] = provider_enum
    level = ag_catalog.thinking_level(source.get("thinkingLevel"))
    if level is not None:
        result["thinkingLevel"] = level
    for field in ("maxOutputTokens", "minThinkingBudget"):
        value = source.get(field)
        if type(value) is int and value > 0:
            result[field] = value
    return result


def generation_endpoint_models(account: dict) -> dict[str, dict]:
    """All enabled model metadata observed at the account's active generation endpoint."""
    catalog = account.get("account_model_catalog") or {}
    base = effective_request_base_url(account)
    if not isinstance(catalog, dict) or catalog.get("antigravityGenerationBaseUrl") != base:
        return {}
    records = catalog.get("models")
    if not isinstance(records, list):
        return {}
    out: dict[str, dict] = {}
    for record in records:
        if not isinstance(record, dict):
            continue
        model = str(record.get("id") or "").strip()
        if not model or ag_catalog.disabled(model, record):
            continue
        sources = record.get("antigravitySources")
        for source in sources if isinstance(sources, list) else []:
            if not isinstance(source, dict) or source.get("baseUrl") != base or source.get("disabled") is True:
                continue
            out[model] = _source_generation_metadata(source)
            break
    return out


def generation_model_metadata(account: dict, model: str) -> dict:
    if not model_at_generation_endpoint(account, model):
        return {}
    return dict(generation_endpoint_models(account).get(model) or {})


def model_enum_at_generation_endpoint(account: dict, model: str) -> str:
    return generation_model_metadata(account, model).get("modelEnum", "")


def generate_content_url() -> str:
    return f"{request_api_base_url()}/{API_VERSION}:generateContent"


def stream_generate_content_url() -> str:
    return f"{request_api_base_url()}/{API_VERSION}:streamGenerateContent?alt=sse"


def load_code_assist_url(account: dict | None = None, *, base_url: str | None = None) -> str:
    base = base_url or (effective_request_base_url(account) if isinstance(account, dict) else request_api_base_url())
    return f"{base}/{API_VERSION}:loadCodeAssist"


def _quota_account(account_key: str = "", account: dict | None = None) -> dict | None:
    if isinstance(account, dict):
        return account
    if not account_key:
        return None
    try:
        from .. import oauth_manager
        found = oauth_manager.get_account(account_key)
        return found if isinstance(found, dict) else None
    except Exception:
        return None


def retrieve_user_quota_url(account: dict | None = None) -> str:
    base = effective_request_base_url(account) if isinstance(account, dict) else request_api_base_url()
    return f"{base}/{API_VERSION}:retrieveUserQuota"


def retrieve_user_quota_summary_url(account: dict | None = None) -> str:
    base = effective_request_base_url(account) if isinstance(account, dict) else request_api_base_url()
    return f"{base}/{API_VERSION}:retrieveUserQuotaSummary"


def onboard_user_url() -> str:
    return f"{daily_api_base_url()}/{API_VERSION}:onboardUser"


# ─── authorize / callback ───────────────────────────────────────


def pkce_generate() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode("ascii")
    return verifier, challenge


def build_login_url(
    state: str,
    *,
    code_challenge: str | None = None,
    redirect_uri: str | None = None,
    authorization_endpoint: str | None = None,
) -> str:
    endpoint = (authorization_endpoint or auth_url()).strip()
    params = {
        "access_type": "offline",
        "client_id": client_id(),
        "prompt": "consent",
        "redirect_uri": redirect_uri or redirect_uri_or_default(),
        "response_type": "code",
        "scope": scopes(),
        "state": state,
    }
    if code_challenge:
        params.update(code_challenge=code_challenge, code_challenge_method="S256")
    return f"{endpoint}?{urlencode(params)}"


def redirect_uri_or_default(value: str | None = None) -> str:
    raw = str(value or "").strip()
    return raw or redirect_uri()


@diagnose('antigravity', 'login_complete', 'callback_parse')
def parse_callback_url(raw: str) -> dict[str, str]:
    """Extract ``code`` / ``state`` / ``error`` from a pasted localhost callback URL."""
    text = str(raw or "").strip()
    if not text:
        raise ValueError("empty Antigravity callback URL")
    parsed = urlparse(text)
    query = parse_qs(parsed.query, keep_blank_values=False)
    if not query and parsed.fragment:
        query = parse_qs(parsed.fragment, keep_blank_values=False)
    out = {
        "code": (query.get("code") or [""])[0].strip(),
        "state": (query.get("state") or [""])[0].strip(),
        "error": (query.get("error") or [""])[0].strip(),
        "error_description": (query.get("error_description") or [""])[0].strip(),
    }
    if out["error"]:
        detail = out["error_description"] or out["error"]
        raise ValueError(f"Antigravity OAuth denied: {detail}")
    if not out["code"]:
        raise ValueError("Antigravity callback URL is missing code")
    return out


# ─── token exchange / refresh ───────────────────────────────────


def _post_token_form(token_endpoint: str, data: dict, *, proxy_channel: str = "") -> dict:
    resp = request_sync("POST",
        token_endpoint,
        data=data,
        headers={
            "content-type": "application/x-www-form-urlencoded",
            "user-agent": OAUTH_USER_AGENT,
            "accept-encoding": "gzip",
        },
        timeout=_TOKEN_HTTP_TIMEOUT,
        proxy_purpose="oauth_antigravity",
        proxy_channel=proxy_channel,
    )
    resp.raise_for_status()
    payload = resp.json()
    return payload if isinstance(payload, dict) else {}


def _attach_identity_fields(
    data: dict,
    *,
    token_endpoint: str | None = None,
    redirect_uri: str | None = None,
    email: str | None = None,
    project_id: str | None = None,
) -> dict:
    out = dict(data or {})
    if email and not out.get("email"):
        out["email"] = email
    if project_id and not out.get("project_id"):
        out["project_id"] = project_id
    out.setdefault("base_url", api_base_url())
    out.setdefault("token_endpoint", token_endpoint or token_url())
    out.setdefault("redirect_uri", redirect_uri_or_default(redirect_uri))
    return out


def _mock_token_response(
    email: str | None = None,
    *,
    project_id: str | None = None,
) -> dict:
    return _attach_identity_fields(
        {
            "access_token": "mock-antigravity-access-" + secrets.token_hex(8),
            "refresh_token": "mock-antigravity-refresh-" + secrets.token_hex(8),
            "token_type": "Bearer",
            "expires_in": 3600,
            "scope": scopes(),
            "email": email or f"mock-ag-{secrets.token_hex(4)}@gmail.com",
            "project_id": project_id or f"mock-project-{secrets.token_hex(4)}",
        },
    )


@diagnose('antigravity', 'login_complete', 'token_exchange')
def exchange_code_sync(
    code: str,
    *,
    code_verifier: str | None = None,
    redirect_uri: str | None = None,
    token_endpoint: str | None = None,
) -> dict:
    if _mock_mode_enabled():
        return _mock_token_response()
    endpoint = token_endpoint or token_url()
    form = {
        "grant_type": "authorization_code",
        "code": str(code or "").strip(),
        "redirect_uri": redirect_uri_or_default(redirect_uri),
        "client_id": client_id(),
        "client_secret": client_secret(),
    }
    if code_verifier:
        form["code_verifier"] = code_verifier
    data = _post_token_form(endpoint, form)
    return _attach_identity_fields(
        data,
        token_endpoint=endpoint,
        redirect_uri=redirect_uri_or_default(redirect_uri),
    )


async def exchange_code(
    code: str,
    *,
    code_verifier: str | None = None,
    redirect_uri: str | None = None,
    token_endpoint: str | None = None,
) -> dict:
    return await asyncio.to_thread(
        exchange_code_sync,
        code,
        code_verifier=code_verifier,
        redirect_uri=redirect_uri,
        token_endpoint=token_endpoint,
    )


@diagnose('antigravity', 'refresh', 'token_refresh', expected=(AntigravityOAuthDisabledError,))
def refresh_sync(
    refresh_token: str,
    *,
    token_endpoint: str | None = None,
    email: str | None = None,
    project_id: str | None = None,
    account_key: str = "",
) -> dict:
    if _mock_mode_enabled():
        return _mock_token_response(email, project_id=project_id)
    endpoint = token_endpoint or token_url()
    data = _post_token_form(endpoint, {
        "grant_type": "refresh_token",
        "client_id": client_id(),
        "client_secret": client_secret(),
        "refresh_token": refresh_token,
    }, proxy_channel=f"oauth:{account_key}" if account_key else "")
    return _attach_identity_fields(
        data,
        token_endpoint=endpoint,
        email=email,
        project_id=project_id,
    )


async def refresh(
    refresh_token: str,
    *,
    token_endpoint: str | None = None,
    email: str | None = None,
    project_id: str | None = None,
) -> dict:
    return await asyncio.to_thread(
        refresh_sync,
        refresh_token,
        token_endpoint=token_endpoint,
        email=email,
        project_id=project_id,
    )


# ─── userinfo / project discovery ───────────────────────────────


def extract_project_id(data: Any) -> str:
    """Read cloudaicompanionProject / projectId / project."""
    if not isinstance(data, dict):
        return ""
    for key in ("cloudaicompanionProject", "projectId", "project"):
        value = data.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
        if isinstance(value, dict):
            nested = value.get("id")
            if isinstance(nested, str) and nested.strip():
                return nested.strip()
    return ""


def default_tier_id(load_resp: dict | None) -> str:
    data = load_resp if isinstance(load_resp, dict) else {}
    tiers = data.get("allowedTiers")
    if isinstance(tiers, list):
        for raw in tiers:
            if not isinstance(raw, dict):
                continue
            if raw.get("isDefault") is True:
                tid = str(raw.get("id") or "").strip()
                if tid:
                    return tid
    current = data.get("currentTier")
    if isinstance(current, dict):
        tid = str(current.get("id") or "").strip()
        if tid:
            return tid
    return "free-tier"


def _auth_headers(access_token: str, *, user_agent: str | None = None,
                  extra: dict[str, str] | None = None,
                  include_content_type: bool = True) -> dict[str, str]:
    headers = {
        "Authorization": f"Bearer {access_token}",
        "User-Agent": user_agent or request_user_agent(),
        "Accept-Encoding": "gzip",
    }
    if include_content_type:
        headers["Content-Type"] = "application/json"
    if extra:
        headers.update(extra)
    return headers


@diagnose('antigravity', '', 'profile_fetch', emit=False)
def fetch_userinfo_sync(access_token: str) -> dict:
    if _mock_mode_enabled():
        return {"email": f"mock-ag-{secrets.token_hex(4)}@gmail.com"}
    token = str(access_token or "").strip()
    if not token:
        raise ValueError("antigravity userinfo: missing access token")
    resp = request_sync("GET",
        userinfo_url(),
        headers=_auth_headers(token, user_agent=OAUTH_USER_AGENT, include_content_type=False),
        timeout=_API_HTTP_TIMEOUT,
        proxy_purpose="oauth_antigravity",
    )
    resp.raise_for_status()
    data = resp.json()
    if not isinstance(data, dict):
        raise ValueError("antigravity userinfo: unexpected response")
    email = str(data.get("email") or "").strip()
    if not email:
        raise ValueError("antigravity userinfo: response missing email")
    return {"email": email, "id": data.get("id"), "name": data.get("name")}


async def fetch_userinfo(access_token: str) -> dict:
    return await asyncio.to_thread(fetch_userinfo_sync, access_token)


@diagnose('antigravity', '', 'project_lookup', emit=False)
def load_code_assist_sync(access_token: str, *, account_key: str = "", url: str = "") -> dict:
    if _mock_mode_enabled():
        return {
            "cloudaicompanionProject": f"mock-project-{secrets.token_hex(4)}",
            "paidTier": {
                "id": "mock-tier",
                "availableCredits": [{
                    "creditType": CREDIT_TYPE,
                    "creditAmount": "100",
                    "minimumCreditAmountForUsage": "1",
                }],
            },
        }
    token = str(access_token or "").strip()
    if not token:
        raise ValueError("antigravity loadCodeAssist: missing access token")
    resp = request_sync("POST",
        url or load_code_assist_url(_quota_account(account_key)),
        json={"metadata": {"ideType": "ANTIGRAVITY"}},
        headers=_auth_headers(token),
        timeout=_API_HTTP_TIMEOUT,
        proxy_purpose="oauth_antigravity",
        proxy_channel=f"oauth:{account_key}" if account_key else "",
    )
    resp.raise_for_status()
    data = resp.json()
    return data if isinstance(data, dict) else {}


async def load_code_assist(access_token: str) -> dict:
    return await asyncio.to_thread(load_code_assist_sync, access_token)


@diagnose('antigravity', '', 'project_lookup', emit=False)
def onboard_user_sync(access_token: str, tier_id: str | None = None) -> str:
    if _mock_mode_enabled():
        return f"mock-project-{secrets.token_hex(4)}"
    token = str(access_token or "").strip()
    if not token:
        raise ValueError("antigravity onboardUser: missing access token")
    body = {
        "tierId": (tier_id or "free-tier").strip() or "free-tier",
        "metadata": {
            "ideType": "ANTIGRAVITY",
            "ideVersion": DEFAULT_HUB_VERSION,
            "ideName": "antigravity",
        },
    }
    last_error = "onboard user did not complete"
    for _attempt in range(1, _ONBOARD_ATTEMPTS + 1):
        resp = request_sync("POST",
            onboard_user_url(),
            json=body,
            headers=_auth_headers(
                token,
                user_agent=onboard_user_agent(),
            ),
            timeout=_API_HTTP_TIMEOUT,
            proxy_purpose="oauth_antigravity",
        )
        if resp.status_code != 200:
            error = RuntimeError("antigravity onboardUser HTTP failure")
            error.status_code = resp.status_code
            raise error
        data = resp.json() if resp.content else {}
        if isinstance(data, dict) and data.get("done") is True:
            nested = data.get("response") if isinstance(data.get("response"), dict) else data
            project_id = extract_project_id(nested)
            if project_id:
                return project_id
            raise RuntimeError("antigravity onboardUser: no project_id in response")
        last_error = "antigravity onboardUser not done"
        time.sleep(_ONBOARD_POLL_SECONDS)
    raise RuntimeError(f"{last_error} after {_ONBOARD_ATTEMPTS} attempts")


async def onboard_user(access_token: str, tier_id: str | None = None) -> str:
    return await asyncio.to_thread(onboard_user_sync, access_token, tier_id)


@diagnose('antigravity', '', 'project_lookup', emit=False)
def fetch_project_id_sync(access_token: str) -> str:
    load_resp = load_code_assist_sync(access_token)
    project_id = extract_project_id(load_resp)
    if project_id:
        return project_id
    project_id = onboard_user_sync(access_token, default_tier_id(load_resp))
    if not project_id:
        raise RuntimeError("antigravity: project id not found in loadCodeAssist or onboardUser")
    return project_id


async def fetch_project_id(access_token: str) -> str:
    return await asyncio.to_thread(fetch_project_id_sync, access_token)


@diagnose('antigravity', 'login_complete', 'login')
def complete_login_sync(
    code: str,
    *,
    code_verifier: str | None = None,
    redirect_uri: str | None = None,
    token_endpoint: str | None = None,
) -> dict:
    """Exchange code, resolve email + project_id. Fail-closed without project_id."""
    tokens = exchange_code_sync(
        code, code_verifier=code_verifier,
        redirect_uri=redirect_uri, token_endpoint=token_endpoint,
    )
    access_token = str(tokens.get("access_token") or "").strip()
    if not access_token:
        raise RuntimeError("antigravity login: token response missing access_token")
    if _mock_mode_enabled() and tokens.get("email") and tokens.get("project_id"):
        return tokens
    info = fetch_userinfo_sync(access_token)
    email = str(info.get("email") or "").strip()
    if not email:
        raise RuntimeError("antigravity login: userinfo missing email")
    project_id = fetch_project_id_sync(access_token)
    if not project_id:
        raise RuntimeError("antigravity login: missing project_id")
    return _attach_identity_fields(
        tokens,
        token_endpoint=token_endpoint or token_url(),
        redirect_uri=redirect_uri,
        email=email,
        project_id=project_id,
    )


async def complete_login(
    code: str,
    *,
    code_verifier: str | None = None,
    redirect_uri: str | None = None,
    token_endpoint: str | None = None,
) -> dict:
    return await asyncio.to_thread(
        complete_login_sync,
        code,
        code_verifier=code_verifier,
        redirect_uri=redirect_uri,
        token_endpoint=token_endpoint,
    )


# ─── credits / usage ────────────────────────────────────────────


def _num(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip()
    if not text:
        return None
    try:
        return float(text)
    except (TypeError, ValueError):
        return None


def parse_credits(load_resp: Any) -> dict[str, Any]:
    """Parse loadCodeAssist credits.

    Plan rule: a missing/non-array
    ``availableCredits`` is *unknown*, not ``available=false``.
    Google often returns paid-tier name + minimum without ``creditAmount``.
    """
    if not isinstance(load_resp, dict):
        return {"known": False, "quota_supported": True, "source": "loadCodeAssist"}
    paid = load_resp.get("paidTier")
    if not isinstance(paid, dict):
        paid = {}
    current_tier = load_resp.get("currentTier")
    current_tier_id = ""
    current_tier_name = ""
    if isinstance(current_tier, dict):
        current_tier_id = str(current_tier.get("id") or "").strip()
        current_tier_name = str(current_tier.get("name") or "").strip()
    tier = str(paid.get("id") or current_tier_id or "").strip()
    tier_name = str(paid.get("name") or current_tier_name or "").strip() or None
    tier_description = str(paid.get("description") or "").strip() or None
    credits = paid.get("availableCredits")
    unknown = {
        "known": False,
        "quota_supported": True,
        "source": "loadCodeAssist",
        "tier": tier or None,
        "tier_name": tier_name,
        "tier_description": tier_description,
    }
    if not isinstance(credits, list):
        return unknown
    seen_minimum = None
    for item in credits:
        if not isinstance(item, dict):
            continue
        if str(item.get("creditType") or "").strip().upper() != CREDIT_TYPE:
            continue
        amount = _num(item.get("creditAmount"))
        minimum = _num(item.get("minimumCreditAmountForUsage"))
        if minimum is not None and seen_minimum is None:
            seen_minimum = minimum
        if amount is None or minimum is None:
            continue
        return {
            "known": True,
            "quota_supported": True,
            "source": "loadCodeAssist",
            "tier": tier or None,
            "tier_name": tier_name,
            "tier_description": tier_description,
            "credit_type": CREDIT_TYPE,
            "credit_amount": amount,
            "minimum_credit_amount": minimum,
            "available": amount >= minimum,
        }
    if seen_minimum is not None:
        unknown["credit_type"] = CREDIT_TYPE
        unknown["minimum_credit_amount"] = seen_minimum
    return unknown


def empty_usage() -> dict:
    return {
        "five_hour": {},
        "seven_day": {},
        "seven_day_sonnet": {},
        "seven_day_opus": {},
        "extra_usage": {"is_enabled": False},
        "antigravity": {
            "source": "unsupported",
            "quota_supported": True,
            "known": False,
        },
    }


def credits_tier_label(block: dict | None) -> str:
    """Human-readable plan name. Prefer Google's paidTier.name over the raw id."""
    if not isinstance(block, dict):
        return ""
    name = str(block.get("tier_name") or "").strip()
    if name:
        return name
    tier_id = str(block.get("tier") or "").strip()
    if not tier_id:
        return ""
    return TIER_LABELS.get(tier_id, "")


def format_credit_amount(value: object) -> str:
    if value is None:
        return "?"
    try:
        number = float(value)
    except (TypeError, ValueError):
        return "?"
    if abs(number - int(number)) < 1e-9:
        return f"{int(number):,}"
    return f"{number:,.2f}".rstrip("0").rstrip(".")


def format_credits_usage_text(block: dict | None) -> str:
    """Compact Credits wording, same shape as other OAuth 📊 lines."""
    if not isinstance(block, dict) or not block:
        return "尚未获取"
    if block.get("known"):
        status = "可用" if block.get("available") else "已耗尽"
        return (
            f"{format_credit_amount(block.get('credit_amount'))}"
            f"（最低 {format_credit_amount(block.get('minimum_credit_amount'))}）"
            f" · {status}"
        )
    minimum = block.get("minimum_credit_amount")
    if minimum is not None:
        return "剩余 0 积分"
    return "尚未获取"


# ─── quota buckets（retrieveUserQuota 家族） ─────────────────────


def _parse_reset_time(value: Any) -> str:
    text = str(value or "").strip()
    return text if text.endswith("Z") or "+" in text[10:] else text


def parse_quota_summary(summary_resp: Any) -> list[dict[str, Any]]:
    """Parse retrieveUserQuotaSummary into display-friendly group dicts.

    Each group: {display_name, description, buckets: [{bucket_id, window,
    display_name, reset_time, remaining_fraction, description}]}.
    Missing fields are dropped, never invented.
    """
    if not isinstance(summary_resp, dict):
        return []
    groups_out: list[dict[str, Any]] = []
    raw_groups = summary_resp.get("groups")
    if not isinstance(raw_groups, list):
        raw_groups = []
    if isinstance(summary_resp.get("buckets"), list):
        raw_groups = [*raw_groups, {"buckets": summary_resp["buckets"]}]
    for raw_group in raw_groups:
        if not isinstance(raw_group, dict):
            continue
        buckets_out = []
        raw_buckets = raw_group.get("buckets")
        for raw in raw_buckets if isinstance(raw_buckets, list) else []:
            if not isinstance(raw, dict):
                continue
            bucket = {
                "bucket_id": str(raw.get("bucketId") or "").strip(),
                "window": str(raw.get("window") or "").strip(),
                "display_name": str(raw.get("displayName") or "").strip(),
                "reset_time": _parse_reset_time(raw.get("resetTime")),
                "remaining_fraction": _num(raw.get("remainingFraction")),
                "description": str(raw.get("description") or "").strip(),
            }
            frac = bucket["remaining_fraction"]
            if isinstance(raw.get("remainingFraction"), bool) or frac is None or not math.isfinite(frac) or not 0 <= frac <= 1:
                bucket.pop("remaining_fraction")
            amount = _num(raw.get("remainingAmount"))
            if not isinstance(raw.get("remainingAmount"), bool) and amount is not None and math.isfinite(amount) and amount >= 0:
                bucket["remaining_amount"] = amount
            if isinstance(raw.get("disabled"), bool):
                bucket["disabled"] = raw["disabled"]
            # Unmapped/partial buckets are still useful for display, never gates.
            buckets_out.append(bucket)
        if not buckets_out:
            continue
        groups_out.append({
            "display_name": str(raw_group.get("displayName") or "").strip() or "?",
            "description": str(raw_group.get("description") or "").strip(),
            "buckets": buckets_out,
        })
    return groups_out


class InvalidQuotaSummary(ValueError):
    """A reply does not match the quota summary envelope."""


def _proto_enum(value: Any) -> str | int | None:
    return value if type(value) in (str, int) else None


def _quota_text(value: Any) -> str | None:
    return value if isinstance(value, str) else None


def _quota_timestamp(value: Any) -> str | None:
    if not isinstance(value, str) or "T" not in value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed.astimezone(timezone.utc).isoformat().replace("+00:00", "Z") if parsed.tzinfo else None
    except (ValueError, OverflowError):
        return None


def _scope_labels(summary: dict) -> dict[str, list[str]]:
    """Only join exact IDs to official labels, retaining their group context."""
    grouped: dict[str, list[str]] = {}
    standalone: dict[str, list[str]] = {}
    groups = summary.get("groups")
    sources = groups if isinstance(groups, list) else []
    for group in [*sources, {"buckets": summary.get("buckets")}]:
        if not isinstance(group, dict) or not isinstance(group.get("buckets"), list):
            continue
        group_label = (_quota_text(group.get("displayName")) or "").strip()
        for bucket in group["buckets"]:
            bucket_id = bucket.get("bucketId") if isinstance(bucket, dict) else None
            if not isinstance(bucket_id, str) or not bucket_id:
                continue
            bucket_label = (_quota_text(bucket.get("displayName")) or "").strip()
            parts = list(dict.fromkeys(label for label in (group_label, bucket_label) if label))
            if parts:
                labels = grouped if group_label else standalone
                labels.setdefault(bucket_id, []).append(" · ".join(parts))
    return {**standalone, **grouped}


def _parse_banked_resets(summary: dict) -> tuple[str, list[dict] | None]:
    if "bankedResets" not in summary:
        return "notSent", None
    raw = summary["bankedResets"]
    if not isinstance(raw, list):
        return "invalid", None
    if not raw:
        return "empty", []
    labels = _scope_labels(summary)
    records: list[dict] = []
    seen: set[str] = set()
    malformed = False
    for item in raw:
        reset_id = item.get("resetId") if isinstance(item, dict) else None
        if not isinstance(reset_id, str) or not reset_id.strip() or len(reset_id) > 1000 or reset_id in seen:
            malformed = True
            continue
        seen.add(reset_id)
        count = item.get("remainingCount")
        if isinstance(count, str) and re.fullmatch(r"-?[0-9]{1,10}", count):
            count = int(count)
        raw_buckets = item.get("bucketIds", [])
        if not isinstance(raw_buckets, list) or any(not isinstance(v, str) or not v for v in raw_buckets):
            malformed = True
        bucket_ids = [v for v in raw_buckets if isinstance(v, str) and v] if isinstance(raw_buckets, list) else []
        records.append({
            "resetId": reset_id,
            "displayLabel": _quota_text(item.get("displayLabel")),
            "expireTime": _quota_timestamp(item.get("expireTime")),
            "claimable": item["claimable"] if type(item.get("claimable")) is bool else None,
            "ineligibleReason": _proto_enum(item.get("ineligibleReason")),
            "remainingCount": count if type(count) is int and -(2**31) <= count < 2**31 else None,
            "bucketIds": bucket_ids,
            "scopeLabels": list(dict.fromkeys(name for v in bucket_ids for name in labels.get(v, []))),
            "unknownScopeCount": sum(v not in labels for v in bucket_ids),
        })
        if "remainingCount" in item and records[-1]["remainingCount"] is None:
            malformed = True
    return ("invalid" if malformed else "present"), records


def parse_quota_summary_details(summary: Any) -> dict[str, Any]:
    """Parse the full known response. Unknown fields/enum values are forward-compatible."""
    if not isinstance(summary, dict) or "error" in summary:
        raise InvalidQuotaSummary("invalid Antigravity quota summary")
    reset_state, resets = _parse_banked_resets(summary)
    availability = summary.get("modelAvailabilities")
    return {
        "description": _quota_text(summary.get("description")),
        "groups": parse_quota_summary(summary),
        "bankedResetsState": reset_state,
        "bankedResets": resets,
        "modelAvailabilities": {
            model: {"state": _proto_enum(item.get("state")), "explanation": _quota_text(item.get("explanation"))}
            for model, item in availability.items() if isinstance(model, str) and isinstance(item, dict)
        } if isinstance(availability, dict) else None,
    }


class QuotaSummaryGroups(list[dict[str, Any]]):
    """Legacy display list with the full parsed response available to new callers."""

    def __init__(self, summary: dict[str, Any]) -> None:
        super().__init__(summary["groups"])
        self.summary = summary


def active_quota_buckets(group: dict) -> list[dict[str, Any]]:
    """Filter out server-disabled buckets and 5h buckets superseded by an exhausted weekly bucket."""
    raw_buckets = [b for b in (group.get("buckets") or []) if isinstance(b, dict)]
    weekly_exhausted = any(
        b.get("window") == "weekly"
        and b.get("disabled") is not True
        and isinstance(b.get("remaining_fraction"), (int, float))
        and not isinstance(b.get("remaining_fraction"), bool)
        and b["remaining_fraction"] <= 0
        for b in raw_buckets
    )
    out: list[dict[str, Any]] = []
    for bucket in raw_buckets:
        if bucket.get("disabled") is True:
            continue
        if weekly_exhausted and bucket.get("window") == "5h":
            continue
        out.append(bucket)
    return out


def _worst_window(groups: list[dict], window: str) -> tuple[float | None, str | None]:
    """Return (min remaining fraction, its reset time) across groups for a window."""
    worst: float | None = None
    worst_reset: str | None = None
    for group in groups:
        for bucket in active_quota_buckets(group):
            if bucket.get("window") != window:
                continue
            frac = bucket.get("remaining_fraction")
            if frac is None:
                continue
            if worst is None or frac < worst:
                worst = frac
                reset = bucket.get("reset_time") or ""
                worst_reset = reset or worst_reset
    if worst is None:
        return None, None
    return worst, worst_reset


def _safe_quota_error(exc: Exception) -> dict[str, Any]:
    """Return a cache/UI-safe classification without tokens or validation URLs."""
    response = getattr(exc, "response", None)
    http_status = getattr(response, "status_code", None)
    payload: Any = None
    if response is not None:
        try:
            payload = response.json()
        except Exception:
            payload = None
    error = payload.get("error") if isinstance(payload, dict) else None
    if not isinstance(error, dict) and isinstance(payload, dict) and isinstance(payload.get("response"), dict):
        error = payload["response"].get("error")
    error = error if isinstance(error, dict) else {}
    status = str(error.get("status") or "").strip() or None
    code = error.get("code")
    if http_status is None and isinstance(code, int):
        http_status = code
    message = str(error.get("message") or "").strip()
    reasons: list[str] = []
    details = error.get("details")
    for detail in details if isinstance(details, list) else []:
        if not isinstance(detail, dict):
            continue
        for candidate in (detail.get("reason"), (detail.get("metadata") or {}).get("reason")
                          if isinstance(detail.get("metadata"), dict) else None):
            value = str(candidate or "").strip().upper()
            if value and value not in reasons:
                reasons.append(value)
    validation = (
        status == "VALIDATION_REQUIRED"
        or "VALIDATION_REQUIRED" in reasons
        or "VALIDATION_REQUIRED" in message.upper()
    )
    name = type(exc).__name__.lower()
    if validation:
        kind = "validation_required"
    elif http_status == 401:
        kind = "unauthorized"
    elif http_status == 403:
        kind = "forbidden"
    elif http_status == 429:
        kind = "rate_limited"
    elif isinstance(http_status, int) and http_status >= 500:
        kind = "server_error"
    elif isinstance(exc, TimeoutError) or "timeout" in name:
        kind = "timeout"
    elif isinstance(exc, ValueError):
        kind = "invalid_response"
    elif http_status is not None:
        kind = "http_error"
    else:
        kind = "network"
    # Google messages occasionally embed a one-shot validation URL. Never cache it.
    safe_message = re.sub(r"https?://\S+", "[链接已隐藏]", message)[:240] or None
    out = {
        "kind": kind,
        "http_status": http_status if isinstance(http_status, int) else None,
        "status": status,
        "code": code if isinstance(code, (int, str)) else None,
        "message": safe_message,
        "validation_required": validation,
    }
    if validation:
        out["hint"] = "需先在 Google 完成账号验证后重试"
    return {key: value for key, value in out.items() if value is not None}


def fetch_quota_summary_sync(
    access_token: str, *, account_key: str = "", project_id: str = "", base_url: str = "",
) -> QuotaSummaryGroups:
    """Call v1internal:retrieveUserQuotaSummary, retaining field presence."""
    token = str(access_token or "").strip()
    if not token:
        raise ValueError("antigravity retrieveUserQuotaSummary: missing access token")
    if _mock_mode_enabled():
        return QuotaSummaryGroups({**parse_quota_summary_details({}), "groups": [{
            "display_name": "Gemini Models",
            "description": "Mock group",
            "buckets": [
                {"bucket_id": "gemini-5h", "window": "5h", "display_name": "Five Hour Limit Remaining",
                 "reset_time": "2099-01-01T00:00:00Z", "remaining_fraction": 0.75, "description": "mock"},
                {"bucket_id": "gemini-weekly", "window": "weekly", "display_name": "Weekly Limit Remaining",
                 "reset_time": "2099-01-07T00:00:00Z", "remaining_fraction": 0.9, "description": "mock"},
            ],
        }]})
    resp = request_sync("POST",
        f"{base_url}/{API_VERSION}:retrieveUserQuotaSummary" if base_url
        else retrieve_user_quota_summary_url(_quota_account(account_key)),
        json={"project": project_id} if project_id else {},
        headers=_auth_headers(token),
        timeout=_API_HTTP_TIMEOUT,
        proxy_purpose="oauth_antigravity",
        proxy_channel=f"oauth:{account_key}" if account_key else "",
    )
    resp.raise_for_status()
    return QuotaSummaryGroups(parse_quota_summary_details(resp.json()))


def claim_banked_quota_reset_sync(access_token: str, *, account_key: str, base_url: str,
                                  project_id: str, reset_id: str, request_id: str) -> dict:
    """Send one Claim to the already verified route. Never redirect or retry."""
    if _mock_mode_enabled() or not all((access_token, base_url, project_id, reset_id, request_id)):
        raise ValueError("Antigravity Claim route or credentials unavailable")
    from ..antigravity.quota import guard_account_validation

    def validate():
        guard_account_validation(account_key)

    def trace(name, _info):
        if name in {"http11.send_request_headers.started", "http2.send_request_headers.started"}:
            validate()

    validate()
    response = request_sync(
        "POST", f"{base_url}/{API_VERSION}:claimBankedQuotaReset", single_attempt=True,
        extensions={"trace": trace, "parrot_before_native_handoff": validate},
        headers=_auth_headers(access_token),
        json={"project": project_id, "resetId": reset_id, "requestId": request_id},
        timeout=_API_HTTP_TIMEOUT, proxy_purpose="oauth_antigravity", proxy_channel=f"oauth:{account_key}",
    )
    response.raise_for_status()
    data = response.json()
    if not isinstance(data, dict) or "error" in data:
        raise InvalidQuotaSummary("invalid Antigravity Claim response")
    return parse_quota_summary_details(data.get("quotaSummary"))


def _usage_from_credits(credits: dict) -> dict:
    usage = empty_usage() or {}
    usage["antigravity"] = {
        "source": credits.get("source") or "loadCodeAssist",
        "quota_supported": True,
        "known": bool(credits.get("known")),
        "tier": credits.get("tier"),
        "tier_name": credits.get("tier_name"),
        "tier_description": credits.get("tier_description"),
        "credit_type": credits.get("credit_type") or CREDIT_TYPE,
        "credit_amount": credits.get("credit_amount"),
        "minimum_credit_amount": credits.get("minimum_credit_amount"),
        "available": credits.get("available"),
    }
    return usage


def apply_quota_groups(usage: dict, groups: list[dict]) -> None:
    """Replace the legacy display projection without treating groups as routing gates."""
    block = usage.setdefault("antigravity", {})
    block.pop("quota_groups", None)
    block.pop("quota_groups_stale", None)
    usage["five_hour"] = {}
    usage["seven_day"] = {}
    if groups:
        block["quota_groups"] = list(groups)
        # Display-only worst-window summary. QuotaSummaryGroup has no model
        # membership: this aggregate must never become an account routing gate.
        fh_frac, fh_reset = _worst_window(groups, "5h")
        wk_frac, wk_reset = _worst_window(groups, "weekly")
        if fh_frac is not None:
            usage["five_hour"] = {
                "utilization": round((1.0 - fh_frac) * 100.0, 4),
                "resets_at": fh_reset,
                "remaining_fraction": fh_frac,
            }
        if wk_frac is not None:
            usage["seven_day"] = {
                "utilization": round((1.0 - wk_frac) * 100.0, 4),
                "resets_at": wk_reset,
                "remaining_fraction": wk_frac,
            }


def fetch_usage_sync(access_token: str, *, account_key: str = "", base_url: str = "", load_url: str = "") -> dict:
    quota_args = {"account_key": account_key} if account_key else {}
    load_resp = load_code_assist_sync(access_token, **quota_args, **({"url": load_url} if load_url else {}))
    usage = _usage_from_credits(parse_credits(load_resp))
    # Best-effort quota summary; failure here must not break credits usage.
    project_id = extract_project_id(load_resp)
    if project_id:
        quota_args["project_id"] = project_id
    if base_url:
        quota_args["base_url"] = base_url
    usage["_ag_quota_project"] = project_id
    try:
        groups = fetch_quota_summary_sync(access_token, **quota_args)
        if isinstance(groups, QuotaSummaryGroups):
            usage["_ag_quota_summary"] = groups.summary
        apply_quota_groups(usage, groups)
    except AntigravityOAuthDisabledError:
        # A local cancellation is not an upstream quota observation.
        raise
    except Exception as exc:
        usage["antigravity"]["quota_error"] = _safe_quota_error(exc)
    return usage


async def fetch_usage(access_token: str, *, account_key: str = "", **quota_route) -> dict:
    return await asyncio.to_thread(fetch_usage_sync, access_token, account_key=account_key, **quota_route)
