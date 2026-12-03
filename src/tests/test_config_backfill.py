from __future__ import annotations

import copy
import json
import os
import sys
from pathlib import Path

import pytest

# 测试隔离：必须在 import src.config 前重定向 config 路径
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from src.tests import _isolation

TMP = _isolation.isolate()

from src import config  # noqa: E402


@pytest.mark.parametrize('raw,expected', [
    (None, False), ({}, False), ({"logStoreBodies": False}, False),
    ({"logStoreBodies": True}, True),
])
def test_log_store_bodies_defaults_off_and_preserves_explicit_settings(tmp_path, monkeypatch, raw, expected):
    path = tmp_path / "config.json"
    monkeypatch.setattr(config, "CONFIG_PATH", str(path))
    if raw is not None:
        path.write_text(json.dumps(raw), encoding="utf-8")
    assert config._load_from_disk(persist=True)["logStoreBodies"] is expected
    assert json.loads(path.read_text(encoding="utf-8"))["logStoreBodies"] is expected
    example = Path(__file__).resolve().parents[2] / "config.example.json"
    assert json.loads(example.read_text(encoding="utf-8"))["logStoreBodies"] is False


def test_old_config_file_is_backfilled_with_new_defaults():
    original = config.get()
    old_cfg = {
        "listen": {"host": "127.0.0.1", "port": 0},
        "apiKeys": {
            "legacy-dict": {
                "key": "ccp-legacy-dict",
                "enabled": True,
                "allowedModels": ["legacy-model"],
                "allowImages": True,
                "legacyCustomField": "keep-me",
            },
            "legacy-string": "ccp-legacy-string",
        },
        "oauthAccounts": [
            {
                "provider": "xai",
                "email": "legacy-xai@example.test",
                "subject": "legacy-xai-subject",
                "enabled": True,
                "access_token": "legacy-access-token",
                "refresh_token": "legacy-refresh-token",
                "id_token": "legacy-id-token",
                "expired": "2999-01-01T00:00:00Z",
            }
        ],
        "channels": [],
        "stateDbPath": os.path.join(TMP, "state.db"),
        "logDir": os.path.join(TMP, "logs"),
        "telegram": {"botToken": "", "adminIds": []},
        "oauth": {
            "mockMode": True,
            "providers": {
                "openai": {
                    "forceCodexCLI": False,
                    "defaultModels": ["legacy-model"],
                }
            },
        },
        "xaiOAuth": {
            "apiBaseUrl": "https://api.x.ai/v1",
            "defaultModels": ["legacy-grok-model"],
            "userAgent": "legacy-xai-client",
        },
        "anysearch": {
            "enabled": True,
            "maxResults": 5,
        },
        "compactRescue": {
            "chunkTargetTokens": 12345,
        },
    }
    try:
        with open(config.path(), "w", encoding="utf-8") as f:
            json.dump(old_cfg, f, ensure_ascii=False, indent=2)
        config._cache = None
        config._mtime = 0

        loaded = config.bootstrap_and_migrate()
        with open(config.path(), "r", encoding="utf-8") as f:
            saved = json.load(f)

        # Runtime 和落盘都应该补齐新配置项。
        for cfg in (loaded, saved):
            assert cfg["compactRescue"]["chunkTargetTokens"] == 12345
            assert cfg["compactRescue"]["prompts"]["direct"].strip()
            assert "protocolBridge" in cfg
            assert cfg["protocolBridge"]["anthropicToOpenAI"]["reasoning"]["adaptiveEffort"] == "xhigh"
            assert cfg["anysearch"]["maxResults"] == 5
            assert cfg["anysearch"]["minQueryChars"] == 2
            assert cfg["anysearch"]["maxFetchUrlChars"] == 250
            assert cfg["anysearch"]["requireKnownUrlForFetch"] is True
            assert cfg["anysearch"]["maxConcurrentToolCalls"] == 0
            # Existing deployments follow the packaged current profile by default;
            # mutable version/model defaults are not embedded in Python.
            assert cfg["openaiOAuth"]["codexCliVersion"] == "0.169.0"
            assert cfg["openaiOAuth"]["codexProtocolProfile"] == "rust-v0.169.0"
            assert cfg["openaiOAuth"]["codexProfileAutoUpdate"] is True
            assert "forceCodexCLI" not in cfg["openaiOAuth"]
            assert "defaultModels" not in cfg["openaiOAuth"]
            assert "codexUpstreamUrl" not in cfg["openaiOAuth"]
            assert cfg["apiKeyConcurrency"]["defaultMaxRequestBodyBytes"] == 8 * 1024 * 1024
            assert cfg["apiKeyConcurrency"]["defaultMaxRequestBodyEvents"] == 4096
            assert cfg["apiKeyConcurrency"]["defaultMaxQueuedBodyBytesPerKey"] == 32 * 1024 * 1024
            assert cfg["apiKeyConcurrency"]["maxQueuedBodyBytes"] == 128 * 1024 * 1024
            assert cfg["apiKeyConcurrency"]["queuedBodySpoolThresholdBytes"] == 1024 * 1024
            assert cfg["apiKeyConcurrency"]["defaultMaxQueuedBodySpoolBytesPerKey"] == 512 * 1024 * 1024
            assert cfg["apiKeyConcurrency"]["maxQueuedBodySpoolBytes"] == 2 * 1024 * 1024 * 1024

            # Media models now resolve from the new map; reads do not materialize
            # old xAI fields or overwrite existing text configuration.
            assert cfg["xaiOAuth"]["apiBaseUrl"] == "https://api.x.ai/v1"
            assert "defaultModels" not in cfg["xaiOAuth"]
            assert cfg["xaiOAuth"]["userAgent"] == "legacy-xai-client"
            from src import media_config
            assert 'imageModels' not in cfg['xaiOAuth'] and 'videoModels' not in cfg['xaiOAuth']
            assert media_config.model_map('image', cfg)['xai'] == [
                "grok-imagine-image",
                "grok-imagine-image-quality",
            ]
            assert media_config.model_map('video', cfg)['xai'] == [
                "grok-imagine-video",
                "grok-imagine-video-1.5",
            ]
            assert cfg["xaiOAuth"]["videoJobTtlSeconds"] == 10800
            assert cfg["xaiOAuth"]["mediaRequestTimeoutSeconds"] == 180

            # 旧 Key 权限与白名单保持原值；视频权限只做 fail-closed 补齐。
            dict_key = cfg["apiKeys"]["legacy-dict"]
            assert dict_key["key"] == "ccp-legacy-dict"
            assert dict_key["enabled"] is True
            assert dict_key["allowedModels"] == ["legacy-model"]
            assert dict_key["allowImages"] is True
            assert dict_key["allowVideos"] is False
            assert dict_key["legacyCustomField"] == "keep-me"
            string_key = cfg["apiKeys"]["legacy-string"]
            assert string_key["key"] == "ccp-legacy-string"
            assert string_key["enabled"] is True
            assert string_key["allowedModels"] == []
            assert string_key["allowImages"] is False
            assert string_key["allowVideos"] is False

            # 配置回填不得改写既有 OAuth 凭证或身份字段。
            account = cfg["oauthAccounts"][0]
            assert account == old_cfg["oauthAccounts"][0]

            assert cfg["pricing"]["enabled"] is True
            assert cfg["pricing"]["autoUpdate"] is True
            assert cfg["pricing"]["refreshHours"] == 24
            assert cfg["pricing"]["sourceUrl"] == "https://models.dev/api.json"
            assert cfg["pricing"]["modelsUrl"] == "https://models.dev/models.json"
            assert cfg["pricing"]["channelProviders"] == {}
            assert cfg["pricing"]["aliases"] == {}
            assert cfg["pricing"]["overrides"] == {}

        # 旧路径保留兼容数据，但失效的伪装开关会被清理。
        assert "defaultModels" not in saved["oauth"]["providers"]["openai"]
        assert "forceCodexCLI" not in saved["oauth"]["providers"]["openai"]
    finally:
        with open(config.path(), "w", encoding="utf-8") as f:
            json.dump(original, f, ensure_ascii=False, indent=2)
        config._cache = None
        config._mtime = 0
        config.reload()


def test_explicit_openai_oauth_key_always_beats_legacy_config():
    legacy = {
        "forceCodexCLI": False,
        "defaultModels": ["legacy-model"],
        "codexCliVersion": "0.144.0",
    }

    # A valid explicit new-path object wins even when its values equal defaults.
    explicit = copy.deepcopy(config.DEFAULT_CONFIG["openaiOAuth"])
    raw = {
        "openaiOAuth": explicit,
        "oauth": {"providers": {"openai": legacy}},
    }
    merged = config._deep_merge_defaults(config.DEFAULT_CONFIG, raw)
    config._normalize_openai_oauth_config(merged, raw)
    assert "forceCodexCLI" not in merged["openaiOAuth"]
    assert "defaultModels" not in merged["openaiOAuth"]
    assert merged["openaiOAuth"]["codexCliVersion"] == "0.169.0"
    assert merged["openaiOAuth"]["codexProtocolProfile"] == "rust-v0.169.0"

    # Key presence, not value type, controls precedence.  A malformed explicit
    # value must not silently activate the legacy identity; defaults remain
    # intentionally identity-incomplete and later Codex use fails closed.
    malformed_raw = {
        "openaiOAuth": None,
        "oauth": {"providers": {"openai": legacy}},
    }
    malformed = config._deep_merge_defaults(config.DEFAULT_CONFIG, malformed_raw)
    config._normalize_openai_oauth_config(malformed, malformed_raw)
    assert "forceCodexCLI" not in malformed["openaiOAuth"]
    assert "defaultModels" not in malformed["openaiOAuth"]
    assert malformed["openaiOAuth"]["codexCliVersion"] == "0.169.0"
    assert malformed["openaiOAuth"]["codexProtocolProfile"] == "rust-v0.169.0"


def test_pricing_source_migration_only_rewrites_the_former_builtin_default():
    legacy = {
        "pricing": {
            "sourceUrl": (
                "https://raw.githubusercontent.com/BerriAI/litellm/main/"
                "model_prices_and_context_window.json"
            )
        }
    }
    assert config._normalize_pricing_sources(legacy) is True
    assert legacy["pricing"]["sourceUrl"] == "https://models.dev/api.json"
    assert legacy["pricing"]["modelsUrl"] == "https://models.dev/models.json"

    custom = {"pricing": {"sourceUrl": "https://example.test/models-dev-api.json"}}
    assert config._normalize_pricing_sources(custom) is False
    assert custom["pricing"]["sourceUrl"] == "https://example.test/models-dev-api.json"


def test_read_paths_never_write_or_create_config_file(tmp_path, monkeypatch):
    missing = tmp_path / "missing-config.json"
    monkeypatch.setattr(config, "CONFIG_PATH", str(missing))
    monkeypatch.setattr(config, "_cache", None)
    monkeypatch.setattr(config, "_mtime", 0.0)
    monkeypatch.setattr(config, "_reload_callbacks", [])
    monkeypatch.setattr(config, "_rejected_rewrite_version", None)

    loaded_missing = config.get()
    assert loaded_missing["listen"]["port"] == 22122
    assert not missing.exists()
    assert config.reload()["listen"]["port"] == 22122
    assert not missing.exists()

    legacy = tmp_path / "legacy-config.json"
    raw = {
        "listen": {"host": "127.0.0.1", "port": 22122},
        "apiKeys": {"legacy": "ccp-legacy"},
        "antigravityOAuth": {
            "enabled": True,
            "tlsFingerprint": {"enabled": True, "profile": "antigravity-ls-2.22.0"},
        },
    }
    raw_bytes = json.dumps(raw, indent=2).encode("utf-8")
    legacy.write_bytes(raw_bytes)
    before_mtime = legacy.stat().st_mtime_ns

    monkeypatch.setattr(config, "CONFIG_PATH", str(legacy))
    monkeypatch.setattr(config, "_cache", None)
    monkeypatch.setattr(config, "_mtime", 0.0)

    loaded = config.get()
    assert loaded["antigravityOAuth"]["tlsFingerprint"]["profile"] == "antigravity-ls-2.36.0"
    assert loaded["apiKeys"]["legacy"]["key"] == "ccp-legacy"
    assert legacy.read_bytes() == raw_bytes
    assert legacy.stat().st_mtime_ns == before_mtime
    assert not (tmp_path / "legacy-config.json.bak.1").exists()

    reloaded = config.reload()
    assert reloaded == loaded
    assert legacy.read_bytes() == raw_bytes
    assert legacy.stat().st_mtime_ns == before_mtime
    assert not (tmp_path / "legacy-config.json.bak.1").exists()

    migrated = config.bootstrap_and_migrate()
    persisted = json.loads(legacy.read_text(encoding="utf-8"))
    assert persisted == migrated
    assert persisted["antigravityOAuth"]["tlsFingerprint"]["profile"] == "antigravity-ls-2.36.0"
    assert persisted["apiKeys"]["legacy"]["key"] == "ccp-legacy"
    assert (tmp_path / "legacy-config.json.bak.1").exists()


def test_update_before_startup_migration_does_not_poison_missing_management_key(
    tmp_path, monkeypatch,
):
    path = tmp_path / "legacy-no-mgmt.json"
    path.write_text(json.dumps({"listen": {"host": "127.0.0.1", "port": 22122}}), encoding="utf-8")
    monkeypatch.setattr(config, "CONFIG_PATH", str(path))
    monkeypatch.setattr(config, "_cache", None)
    monkeypatch.setattr(config, "_mtime", 0.0)
    monkeypatch.setattr(config, "_reload_callbacks", [])
    monkeypatch.setattr(config, "_rejected_rewrite_version", None)

    assert "managementKey" not in config.get()["management"]
    config.update(lambda cfg: cfg["listen"].update({"port": 22123}))
    after_update = json.loads(path.read_text(encoding="utf-8"))
    assert after_update["listen"]["port"] == 22123
    assert "managementKey" not in after_update["management"]

    migrated = config.bootstrap_and_migrate()
    key = migrated["management"]["managementKey"]
    assert key.startswith("pmk_") and len(key) == 68
    assert json.loads(path.read_text(encoding="utf-8"))["management"]["managementKey"] == key
