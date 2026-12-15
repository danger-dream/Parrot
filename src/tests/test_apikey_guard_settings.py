"""Regression tests for the shared API Key guard settings and the management API."""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from src import config
from src.apikey_guard_settings import DEFAULTS, read
from src.tests.management_system_network_support import bearer, build_p6_app, create_session


PATH = "/api/management/v1/settings/api-key-guard"


def test_defaults_and_read_are_detached_from_config_and_template():
    expected = {
        "enabled": True, "span": 1, "warn": 5, "stop": 10,
        "window": 5, "hits": 20, "percent": 50, "stages": [5, 30, 120], "reset": 24,
    }
    example = Path(__file__).resolve().parents[2] / "config.example.json"
    assert json.loads(example.read_text(encoding="utf-8"))["apiKeyGuard"] == expected
    assert config.DEFAULT_CONFIG["apiKeyGuard"] == DEFAULTS == expected
    for cfg in ({}, {"apiKeyGuard": None}, {"apiKeyGuard": []}, config.DEFAULT_CONFIG):
        projected = read(cfg)
        assert projected == expected
        projected["stages"].append(999)
        assert read(cfg) == expected
    assert DEFAULTS == expected


def test_malformed_file_values_keep_independent_fields_and_never_escape_the_projection():
    cfg = {"apiKeyGuard": {
        "enabled": False, "span": True, "warn": 7, "stop": 7, "window": 45,
        "hits": "10", "percent": 5.5, "stages": [1, 60], "reset": 1, "unknown": "private",
    }}
    before = copy.deepcopy(cfg)
    assert read(cfg) == {**DEFAULTS, "enabled": False, "window": 45}
    assert cfg == before
    for stages in ([], [False], [1.2], [3, 2], [0], [43201], [1] * 9, "5,30,120"):
        assert read({"apiKeyGuard": {"enabled": "false", "stages": stages}}) == DEFAULTS


def test_guard_get_patch_revision_and_hot_reload(tmp_path, monkeypatch):
    # Exercise config.update and its callbacks, with a legacy file private to this test.
    path = tmp_path / "settings.json"
    legacy = '{"apiKeyConcurrency":{"enabled":false}}'
    path.write_text(legacy, encoding="utf-8")
    monkeypatch.setattr(config, "CONFIG_PATH", str(path))
    monkeypatch.setattr(config, "_cache", None)
    monkeypatch.setattr(config, "_mtime", 0.0)
    monkeypatch.setattr(config, "_rejected_rewrite_version", None)
    seen = []
    monkeypatch.setattr(config, "_reload_callbacks", [lambda cfg: seen.append(read(cfg))])
    app, _, fixture = build_p6_app(tmp_path)
    fixture.controls.settings.config = config
    with TestClient(app) as client:
        headers = bearer(create_session(client))
        original = client.get(PATH, headers=headers).json()["data"]
        revision = original.pop("revision")
        assert original == DEFAULTS
        assert path.read_text(encoding="utf-8") == legacy
        seen.clear()

        patch = {"enabled": False, "warn": 2, "stop": 4, "stages": [5, 10], "reset": 1}
        expected = {**DEFAULTS, **patch}
        response = client.patch(PATH, headers={**headers, "If-Match": revision}, json=patch)
        assert response.status_code == 200, response.text
        saved = response.json()["data"]
        assert saved["revision"] != revision
        assert saved == {**expected, "revision": saved["revision"]}
        assert seen == [expected]
        assert read(config.get()) == expected
        persisted = json.loads(path.read_text(encoding="utf-8"))
        assert persisted["apiKeyGuard"] == expected
        assert persisted["apiKeyConcurrency"]["enabled"] is False

        stale = client.patch(PATH, headers={**headers, "If-Match": revision}, json={"enabled": True})
        assert stale.status_code == 409
        assert stale.json()["error"]["code"] == "REVISION_CONFLICT"
        assert seen == [expected]
        assert read(config.reload()) == expected
        assert client.get(PATH, headers=headers).json()["data"] == saved


@pytest.mark.parametrize("values", [
    {"span": 1, "warn": 1, "stop": 2, "window": 1, "hits": 2, "percent": 1, "stages": [1], "reset": 1},
    {"span": 60, "warn": 9999, "stop": 10000, "window": 1440, "hits": 10000, "percent": 100,
     "stages": [43200] * 8, "reset": 8760},
])
def test_guard_accepts_inclusive_bounds_and_equal_durations(tmp_path, values):
    app, _, fixture = build_p6_app(tmp_path)
    with TestClient(app) as client:
        headers = bearer(create_session(client))
        response = client.patch(PATH, headers=headers, json=values)
        assert response.status_code == 200, response.text
        assert read(fixture.config.value) == {**DEFAULTS, **values}
        # Only one side changes; the current server values, not the defaults, are decisive.
        invalid = {"warn": values["stop"]} if values["stop"] == 2 else {"reset": 720}
        assert client.patch(PATH, headers=headers, json=invalid).status_code == 422
        assert fixture.config.updates == 1


def test_guard_rejects_invalid_sparse_updates_atomically(tmp_path):
    app, _, fixture = build_p6_app(tmp_path)
    invalid = [
        {}, {"extra": True}, {"revision": "ignored"}, {"enabled": None}, {"enabled": 1},
        {"enabled": "false"}, {"span": True}, {"span": 1.0}, {"span": "1"}, {"hits": None},
        {"stages": None}, {"stages": []}, {"stages": [1] * 9}, {"stages": "5,30"},
        {"stages": [0]}, {"stages": [43201]}, {"stages": [True]}, {"stages": ["1"]}, {"stages": [1.5]},
        {"stages": [5, 4]}, {"warn": 10}, {"stop": 5}, {"enabled": False, "warn": 8, "stop": 7},
        {"reset": 2}, {"stages": [1440]}, {"stages": [61], "reset": 1},
    ]
    for name, low, high in (("span", 1, 60), ("warn", 1, 9999), ("stop", 2, 10000),
                            ("window", 1, 1440), ("hits", 2, 10000), ("percent", 1, 100), ("reset", 1, 8760)):
        invalid.extend(({name: low - 1}, {name: high + 1}))
    with TestClient(app) as client:
        headers = bearer(create_session(client))
        before = copy.deepcopy(fixture.config.value)
        for patch in invalid:
            response = client.patch(PATH, headers=headers, json=patch)
            assert response.status_code == 422, (patch, response.text)
            assert response.json()["error"]["code"] == "VALIDATION_FAILED"
        assert fixture.config.updates == 0
        assert fixture.config.value == before
