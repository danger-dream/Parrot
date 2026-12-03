"""Antigravity TLS/HTTP/1.1 impersonation entry backed by ``parrot-go-tls-client``.

All enabled Antigravity TLS fingerprint traffic uses the official Go LS backend.
Browser/curl_cffi profiles have been retired; missing or mismatched native
libraries fail closed with ``FingerprintBackendUnavailable`` instead of silently
downgrading to ordinary TLS.
"""

from __future__ import annotations

import re
import threading
from typing import Any, Callable

import httpx

from ..antigravity.client_profile import HUB_VERSION

GO_LS_PROFILE = f"antigravity-ls-{HUB_VERSION}"
_SUPPORTED_GO_LS_PROFILES = frozenset({GO_LS_PROFILE, "antigravity-ls-2.22.0"})
_SEMVER_RE = re.compile(r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)")
_OFFICIAL_LS_PROFILE_RE = re.compile(
    r"^antigravity-ls-(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$"
)
_hub_match = _SEMVER_RE.match(HUB_VERSION)
if not _hub_match:
    raise ValueError(f"invalid Antigravity HUB_VERSION: {HUB_VERSION!r}")
_CURRENT_HUB_VERSION = tuple(int(part) for part in _hub_match.groups())
_warned_newer_profiles: set[str] = set()
_warn_lock = threading.Lock()


class FingerprintBackendUnavailable(RuntimeError):
    """The configured impersonation backend cannot be constructed."""


def is_newer_official_profile(profile: str | None) -> bool:
    """Return True when profile is a newer official ``antigravity-ls-X.Y.Z`` tag."""
    value = str(profile or "").strip()
    match = _OFFICIAL_LS_PROFILE_RE.fullmatch(value)
    if not match:
        return False
    return tuple(int(part) for part in match.groups()) > _CURRENT_HUB_VERSION


def _warn_newer_profile_once(value: str) -> None:
    with _warn_lock:
        if value in _warned_newer_profiles:
            return
        _warned_newer_profiles.add(value)
    print(
        f"[antigravity] TLS fingerprint profile {value!r} is newer than "
        f"supported {GO_LS_PROFILE}; falling back to {GO_LS_PROFILE}"
    )


def backend_available() -> bool:
    return backend_error() is None


def backend_error() -> str | None:
    from . import go_tls

    try:
        go_tls._default_native_client_type()
    except BaseException as exc:
        return f"{type(exc).__name__}: {exc}"
    return None


def validate_profile(profile: str) -> str:
    value = str(profile or "").strip()
    if value in _SUPPORTED_GO_LS_PROFILES:
        return value
    if is_newer_official_profile(value):
        _warn_newer_profile_once(value)
        return GO_LS_PROFILE
    raise ValueError(
        f"unsupported TLS fingerprint profile {value!r}; "
        f"only official Antigravity Go LS profile ({GO_LS_PROFILE}) is supported"
    )


def supports_route(route_type: str) -> bool:
    """Return whether the Go LS backend can preserve this Parrot route's exit semantics."""
    return str(route_type or "direct") in {"direct", "socks5", "ss2022"}


def normalize_proxy_url(proxy: str) -> str:
    """Keep Parrot's SOCKS5 remote-DNS behavior when handing a route to native transports."""
    value = str(proxy or "")
    if value.lower().startswith("socks5://"):
        return "socks5h://" + value[len("socks5://"):]
    return value


def create_impersonated_client(
    profile: str,
    *,
    timeout: httpx.Timeout,
    proxy: str = "",
    proxy_auth: tuple[str, str] | None = None,
    trust_env: bool = False,
    byte_counter: Callable[[int, int], None] | None = None,
    route_owner: Any | None = None,
) -> httpx.AsyncClient:
    """Construct an official Go LS client; reject retired or unknown profiles."""
    validate_profile(profile)
    from .go_tls import create_client

    return create_client(
        timeout=timeout,
        proxy=proxy,
        proxy_auth=proxy_auth,
        trust_env=trust_env,
        byte_counter=byte_counter,
        route_owner=route_owner,
    )
