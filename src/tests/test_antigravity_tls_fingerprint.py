from __future__ import annotations

import sys
from types import SimpleNamespace

import httpx
import pytest

from src import config
from src.transports import fingerprint, go_tls


def test_default_is_enabled_and_route_boundary_is_explicit():
    setting = config.DEFAULT_CONFIG["antigravityOAuth"]["tlsFingerprint"]
    assert setting == {"enabled": True, "profile": "antigravity-ls-2.36.0"}
    assert fingerprint.supports_route("direct")
    assert fingerprint.supports_route("socks5")
    assert fingerprint.supports_route("ss2022")
    assert not fingerprint.supports_route("http")
    assert fingerprint.normalize_proxy_url("socks5://127.0.0.1:1080") == "socks5h://127.0.0.1:1080"
    assert fingerprint.normalize_proxy_url("http://127.0.0.1:8080") == "http://127.0.0.1:8080"


def test_profile_validation_only_accepts_official_go_ls_profiles():
    assert fingerprint.validate_profile("antigravity-ls-2.36.0") == "antigravity-ls-2.36.0"
    assert fingerprint.validate_profile(" antigravity-ls-2.22.0 ") == "antigravity-ls-2.22.0"
    for rejected in (
        "chrome131", "", "   ", "bad profile", "firefox120",
        "antigravity-ls-2.35.0", "antigravity-ls-2.99", "antigravity-ls-2.99.0-custom",
        "operator-custom",
    ):
        with pytest.raises(ValueError, match="unsupported TLS fingerprint profile"):
            fingerprint.validate_profile(rejected)


def test_newer_official_go_ls_profile_falls_back_to_current_profile_with_single_warning(
    monkeypatch, capsys,
):
    monkeypatch.setattr(fingerprint, "_warned_newer_profiles", set())
    assert fingerprint.is_newer_official_profile("antigravity-ls-2.37.0") is True
    assert fingerprint.is_newer_official_profile("antigravity-ls-3.0.0") is True
    assert fingerprint.is_newer_official_profile("antigravity-ls-2.36.0") is False
    assert fingerprint.is_newer_official_profile("antigravity-ls-2.35.9") is False
    assert fingerprint.is_newer_official_profile("antigravity-ls-2.37.0-custom") is False
    assert go_tls.is_go_ls_profile("antigravity-ls-2.37.0") is True
    assert go_tls.is_go_ls_profile("antigravity-ls-2.35.0") is False

    assert fingerprint.validate_profile(" antigravity-ls-2.37.0 ") == go_tls.PROFILE
    out1 = capsys.readouterr().out
    assert "antigravity-ls-2.37.0" in out1
    assert f"falling back to {go_tls.PROFILE}" in out1

    assert fingerprint.validate_profile("antigravity-ls-2.37.0") == go_tls.PROFILE
    assert capsys.readouterr().out == ""

    captured = {}
    monkeypatch.setattr(go_tls, "create_client", lambda **kw: (captured.update(kw), "go-client")[1])
    result = fingerprint.create_impersonated_client(
        "antigravity-ls-2.99.0",
        timeout=httpx.Timeout(1.0),
    )
    assert result == "go-client"
    assert "antigravity-ls-2.99.0" in capsys.readouterr().out


def test_create_impersonated_client_rejects_retired_browser_profile():
    with pytest.raises(ValueError, match="unsupported TLS fingerprint profile"):
        fingerprint.create_impersonated_client("chrome131", timeout=httpx.Timeout(1))


def test_create_impersonated_client_routes_go_ls_profile(monkeypatch):
    captured = {}

    def fake_create_client(**kwargs):
        captured.update(kwargs)
        return "go-client"

    monkeypatch.setattr(go_tls, "create_client", fake_create_client)
    timeout = httpx.Timeout(2.0)
    result = fingerprint.create_impersonated_client(
        go_tls.PROFILE,
        timeout=timeout,
        proxy="socks5://127.0.0.1:1080",
        proxy_auth=("u", "p"),
        trust_env=False,
    )
    assert result == "go-client"
    assert captured["timeout"] is timeout
    assert captured["proxy"] == "socks5://127.0.0.1:1080"
    assert captured["proxy_auth"] == ("u", "p")
    assert captured["trust_env"] is False


def test_backend_availability_tracks_go_native_backend(monkeypatch):
    assert fingerprint.backend_available() is True
    assert fingerprint.backend_error() is None

    monkeypatch.setitem(
        sys.modules,
        "parrot_go_tls_client",
        SimpleNamespace(Client=object, __version__="0.3.1"),
    )
    assert fingerprint.backend_available() is False
    err = fingerprint.backend_error()
    assert err is not None and "0.3.2" in err
