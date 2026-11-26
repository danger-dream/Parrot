from __future__ import annotations

import asyncio
from types import SimpleNamespace

import httpx
import pytest

from src import config, state_db
from src.channel import registry
from src.models_discovery import ModelsDiscoveryError, derive_custom_models_url, discover_models
from src.providers.catalog import PROVIDER_CATALOG, get_preset
from src.openai.channel.api_channel import OpenAIApiChannel
from src.telegram import states, ui
from src.telegram.menus import channel_menu, channel_wizard


def _factory(handler):
    transport = httpx.MockTransport(handler)
    def make(**kwargs):
        kwargs.pop("proxy_purpose", None)
        kwargs.pop("proxy_provider", None)
        kwargs.pop("proxy_channel", None)
        return httpx.AsyncClient(transport=transport, **kwargs)
    return make


def test_catalog_exact_endpoints_and_shape():
    assert [b.id for b in PROVIDER_CATALOG] == [
        "zhipu", "kimi", "deepseek", "openai", "anthropic",
        "iflytek", "alibaba-bailian", "volcengine-ark", "tencent-cloud", "jd-cloud",
        "baidu-qianfan", "xiaomi-mimo", "opencode-go", "ctyun-xirang",
        "ollama-cloud", "openrouter", "minimax", "siliconflow", "google-ai-studio",
    ]
    g_studio = get_preset("google-ai-studio", "api")
    assert g_studio.models_url == "https://generativelanguage.googleapis.com/v1beta/openai/models"
    assert g_studio.protocols["openai-chat"] == "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions"
    coding = get_preset("zhipu", "coding-cn")
    # 模型目录必须用返回 {"data":[{"id":...}]} 的标准 /models 端点：/api/v1/models
    # 返回 {"models":[{"slug":...}]}，与 openai-data-id 解析器不匹配。
    assert coding.models_url == "https://open.bigmodel.cn/api/coding/paas/v4/models"
    assert coding.protocols["openai-chat"] == "https://open.bigmodel.cn/api/coding/paas/v4/chat/completions"
    assert coding.cc_mimicry is True
    kimi = get_preset("kimi", "code")
    assert kimi.models_url is None
    assert kimi.static_models == ("k3", "k3-256k", "kimi-for-coding", "kimi-for-coding-highspeed")
    assert "api.kimi.com" in kimi.protocols["anthropic"]
    deepseek = get_preset("deepseek", "standard")
    assert deepseek.models_url == "https://api.deepseek.com/models"
    assert set(deepseek.protocols) == {"anthropic", "openai-chat", "openai-responses"}

    assert len(get_preset("openai", "global").protocols) == 2
    assert get_preset("openai", "eu").protocols["openai-responses"] == "https://eu.api.openai.com/v1/responses"
    assert get_preset("anthropic", "api").models_auth == "anthropic-x-api-key"
    assert get_preset("alibaba-bailian", "api-sg").models_parser == "dashscope-output-model"
    assert get_preset("iflytek", "astron-coding").protocols["openai-responses"].endswith("/v1/responses")
    assert get_preset("tencent-cloud", "tokenhub-global").models_url == "https://tokenhub-intl.tencentmaas.com/v1/models"
    assert get_preset("baidu-qianfan", "token-team").models_url is None
    assert get_preset("xiaomi-mimo", "token-eu").protocols["anthropic"].startswith("https://token-plan-ams")
    assert set(get_preset("opencode-go", "responses").protocols) == {"openai-responses"}
    assert get_preset("ollama-cloud", "cloud").protocols["openai-responses"] == "https://ollama.com/v1/responses"
    assert get_preset("minimax", "token-cn").cc_mimicry is True
    assert "openai-responses" not in get_preset("siliconflow", "api-global").protocols

    brand_ids = [brand.id for brand in PROVIDER_CATALOG]
    assert len(brand_ids) == len(set(brand_ids))
    for brand in PROVIDER_CATALOG:
        preset_ids = [preset.id for preset in brand.presets]
        assert preset_ids and len(preset_ids) == len(set(preset_ids))
        for preset in brand.presets:
            assert preset.protocols
            assert set(preset.protocols) <= {"anthropic", "openai-chat", "openai-responses", "gemini"}
            assert all(url.startswith("https://") for url in preset.protocols.values())
            if preset.models_url:
                assert preset.models_url.startswith("https://")


def test_custom_models_url_derivation():
    assert derive_custom_models_url("https://x.test") == "https://x.test/v1/models"
    assert derive_custom_models_url("https://x.test/v1") == "https://x.test/v1/models"
    assert derive_custom_models_url("https://x.test", "/v1/chat/completions") == "https://x.test/v1/models"
    assert derive_custom_models_url("https://x.test/api", "/v1/messages") == "https://x.test/api/v1/models"


def test_zhipu_model_catalog_endpoints_match_the_parser():
    """智谱各预设的模型目录必须指向能返回 data/id 的标准 /models 端点。

    回归点：早先指向 {host}/api/v1/models，该端点返回 {"models":[{"slug":...}]}，
    openai-data-id 解析器读不出来，同步一律失败；而且它只是部分内部清单
    （实测 glm-4.6 可用却不在其中）。目录端点应与该套餐的 API 面一致。
    """
    expected = {
        "coding-cn": "https://open.bigmodel.cn/api/coding/paas/v4/models",
        "coding-global": "https://api.z.ai/api/coding/paas/v4/models",
        "api-cn": "https://open.bigmodel.cn/api/paas/v4/models",
        "api-global": "https://api.z.ai/api/paas/v4/models",
    }
    for preset_id, url in expected.items():
        preset = get_preset("zhipu", preset_id)
        assert preset.models_url == url, preset_id
        # 解析器必须与端点格式配套
        assert preset.models_parser == "openai-data-id", preset_id
        # 不得再指回内部 v1 目录
        assert not preset.models_url.endswith("/api/v1/models"), preset_id
        # 目录端点与该预设的 openai-chat API 面同源
        assert preset.protocols["openai-chat"].startswith(
            preset.models_url[: -len("/models")]), preset_id


def test_slug_shaped_catalog_is_rejected_not_silently_empty():
    """{"models":[{"slug":...}]} 必须明确报格式不支持，而不是当成空目录。

    这正是智谱同步失败的形态：格式不匹配若被当成"没有模型"，会把已有目录
    误判为空，比报错更危险。
    """
    def slug_shaped(request):
        return httpx.Response(200, json={"models": [
            {"slug": "glm-5.3", "supported_in_api": True},
        ]})

    with pytest.raises(ModelsDiscoveryError):
        asyncio.run(discover_models(
            "https://api.z.ai/api/v1/models", "k", client_factory=_factory(slug_shaped)))


def test_discovery_stable_dedupe_auth_and_redirect_refusal():
    seen = {}
    def ok(request):
        seen["authorization"] = request.headers.get("authorization")
        return httpx.Response(200, json={"data": [{"id": "b"}, {"id": "a"}, {"id": "b"}, {"id": ""}]})
    models = asyncio.run(discover_models("https://x.test/v1/models", "secret-key", client_factory=_factory(ok)))
    assert models == ["b", "a"] and seen["authorization"] == "Bearer secret-key"

    def anthropic(request):
        seen["x-api-key"] = request.headers.get("x-api-key")
        seen["anthropic-version"] = request.headers.get("anthropic-version")
        return httpx.Response(200, json={"data": [{"id": "claude-test"}]})
    models = asyncio.run(discover_models(
        "https://api.anthropic.com/v1/models?limit=1000", "anthropic-secret",
        auth="anthropic-x-api-key", client_factory=_factory(anthropic),
    ))
    assert models == ["claude-test"]
    assert seen["x-api-key"] == "anthropic-secret"
    assert seen["anthropic-version"] == "2023-06-01"

    def dashscope(request):
        return httpx.Response(200, json={
            "success": True,
            "output": {"models": [{"model": "qwen-a"}, {"model": "qwen-b"}, {"model": "qwen-a"}]},
        })
    models = asyncio.run(discover_models(
        "https://dashscope.aliyuncs.com/api/v1/models", "dashscope-secret",
        parser="dashscope-output-model", client_factory=_factory(dashscope),
    ))
    assert models == ["qwen-a", "qwen-b"]

    def gemini_openai(request):
        return httpx.Response(200, json={
            "object": "list",
            "data": [
                {"id": "models/gemini-4-argon", "object": "model"},
                {"id": "models/gemini-3.8-flash", "object": "model"},
                {"id": "gemini-4-argon", "object": "model"},
            ],
        })
    g_models = asyncio.run(discover_models(
        "https://generativelanguage.googleapis.com/v1beta/openai/models", "ai-studio-key",
        provider="google-ai-studio", client_factory=_factory(gemini_openai),
    ))
    assert g_models == ["gemini-4-argon", "gemini-3.8-flash"]

    def redirect(request):
        return httpx.Response(302, headers={"location": "https://other.test/models"})
    with pytest.raises(ModelsDiscoveryError, match="重定向") as exc:
        asyncio.run(discover_models("https://x.test/models", "never-leak", client_factory=_factory(redirect)))
    assert "never-leak" not in str(exc.value)


def test_discovery_safe_errors_and_bounded_body():
    secret = "top-secret"
    def html(request):
        return httpx.Response(500, text=f"<html>{secret}</html>")
    with pytest.raises(ModelsDiscoveryError) as exc:
        asyncio.run(discover_models("https://x.test/models", secret, client_factory=_factory(html)))
    assert secret not in str(exc.value) and "html" not in str(exc.value).lower()

    def bad_schema(request): return httpx.Response(200, json={"models": [secret]})
    with pytest.raises(ModelsDiscoveryError, match="格式"):
        asyncio.run(discover_models("https://x.test/models", secret, client_factory=_factory(bad_schema)))


def test_registry_provider_identity_and_runtime_compatibility():
    state_db.init()
    def clear(c): c["channels"] = []
    config.update(clear); registry.rebuild_from_config()
    registry.add_api_channel({"name": "known", "baseUrl": "https://x.test", "apiKey": "key",
        "protocol": "anthropic", "models": [{"real": "m", "alias": "m"}],
        "providerId": "future-brand", "providerPresetId": "future-preset"})
    entry = config.get()["channels"][0]
    assert entry["providerId"] == "future-brand" and entry["providerPresetId"] == "future-preset"
    ch = registry.get_channel("api:known")
    assert ch.provider_id == "future-brand" and ch.provider_preset_id == "future-preset" and ch.enabled
    registry.update_api_channel("known", {"name": "renamed", "apiKey": "new-key"})
    renamed = config.get()["channels"][0]
    assert renamed["providerId"] == "future-brand" and renamed["providerPresetId"] == "future-preset"

    old = OpenAIApiChannel({"name": "old", "baseUrl": "https://old.test", "apiKey": "key",
        "protocol": "openai-chat", "models": [{"real": "m", "alias": "m"}]})
    assert old.provider_id is None and old.provider_preset_id is None


def test_provider_and_preset_picker_buttons_use_catalog_brand_custom_icons(monkeypatch):
    provided = {
        "openai", "anthropic", "ollama-cloud", "kimi", "deepseek", "zhipu",
        "minimax", "alibaba-bailian", "tencent-cloud", "jd-cloud",
        "volcengine-ark", "baidu-qianfan", "xiaomi-mimo", "ctyun-xirang",
        "openrouter",
    }
    unsupported = {"google-ai-studio", "iflytek", "opencode-go", "siliconflow"}
    catalog = SimpleNamespace(providers=tuple(PROVIDER_CATALOG))
    monkeypatch.setattr(channel_wizard, "_catalog", lambda *_args, **_kwargs: catalog)

    buttons = []
    for page in range(2):
        keyboard = channel_wizard._providers_kb(page)
        buttons.extend(
            button for row in keyboard["inline_keyboard"] for button in row
            if str(button.get("callback_data", "")).startswith("chw:brand:")
        )
    assert len(buttons) == len(PROVIDER_CATALOG)
    for button in buttons:
        index = int(button["callback_data"].split(":")[2])
        brand = PROVIDER_CATALOG[index]
        assert button["text"] == brand.display_name
        if brand.id in provided:
            assert button["icon_custom_emoji_id"] == ui.provider_custom_emoji_id(brand.id)
        else:
            assert brand.id in unsupported
            assert "icon_custom_emoji_id" not in button

    edits = []
    monkeypatch.setattr(channel_wizard.ui, "answer_cb", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(
        channel_wizard.ui, "edit",
        lambda *args, **kwargs: edits.append((args, kwargs)),
    )
    openai_index = next(
        index for index, brand in enumerate(PROVIDER_CATALOG) if brand.id == "openai"
    )
    states.set_state(7, "ch_wiz_url", {"name": "brand channel"})
    channel_wizard.wiz_select_brand(7, 99, "cb", openai_index, 0)
    text = edits[-1][0][2]
    preset_buttons = [
        button for row in edits[-1][1]["reply_markup"]["inline_keyboard"]
        for button in row
        if str(button.get("callback_data", "")).startswith("chw:preset:")
    ]
    expected = ui.provider_custom_emoji_id("openai")
    assert expected in text and preset_buttons
    assert all(button["icon_custom_emoji_id"] == expected for button in preset_buttons)
    assert [button["text"] for button in preset_buttons] == [
        preset.display_name for preset in PROVIDER_CATALOG[openai_index].presets
    ]
    states.clear_all()


def test_provider_selection_protocol_filter_static_models_and_pagination(monkeypatch):
    calls = []
    monkeypatch.setattr(channel_wizard.ui, "edit", lambda *a, **k: calls.append((a, k)) or {"ok": True})
    monkeypatch.setattr(channel_wizard.ui, "send", lambda *a, **k: calls.append((a, k)) or {"ok": True, "result": {"message_id": 9}})
    monkeypatch.setattr(channel_wizard.ui, "answer_cb", lambda *a, **k: None)
    states.clear_all()
    data = {"name": "kimi"}
    # Kimi Code static fallback; preset protocols are the only rendered choices.
    states.set_state(7, "ch_wiz_url", data)
    channel_wizard._apply_preset(7, 99, data, 1, 0)
    state = states.get_state(7)
    assert state["action"] == "ch_wiz_protocol"
    channel_wizard.send_protocol_panel(7, 99)
    callbacks = [b["callback_data"] for row in calls[-1][1]["reply_markup"]["inline_keyboard"] for b in row]
    assert "chw:proto:anthropic" in callbacks and "chw:proto:openai-chat" in callbacks
    assert "chw:proto:openai-responses" not in callbacks
    channel_wizard.wiz_on_protocol_select(7, 99, "cb", "openai-responses")
    assert states.get_state(7)["action"] == "ch_wiz_protocol"

    channel_wizard.wiz_on_protocol_select(7, 99, "cb", "anthropic")
    monkeypatch.setattr(channel_menu, "_SYNC_SPAWN", True)
    calls.clear()
    channel_wizard.wiz_on_key_input(7, "static-key")
    state = states.get_state(7)
    assert state["action"] == "ch_wiz_model_select"
    assert state["data"]["discovered_models"][0] == "k3"
    assert state["data"]["models_source"] == "static"
    assert all("正在发现模型" not in str(call[0]) for call in calls)
    assert "内置参考模型" in calls[-1][0][1]
    callbacks = [b["callback_data"] for row in calls[-1][1]["reply_markup"]["inline_keyboard"] for b in row]
    assert "chw:manual" in callbacks and "chw:discover_retry" not in callbacks

    state["data"]["discovered_models"] = [f"m{i}" for i in range(23)]
    state["data"]["selected_models"] = []
    kb = channel_wizard.model_kb(state["data"])["inline_keyboard"]
    model_buttons = [b for row in kb for b in row if b.get("callback_data", "").startswith("chw:mt:")]
    assert len(model_buttons) == 10
    state["data"]["models"] = [{"real": f"m{i}", "alias": f"m{i}"} for i in range(23)]
    state["data"]["test_results"] = {}
    test_buttons = [b for row in channel_wizard.test_kb(state["data"])["inline_keyboard"] for b in row
                    if b.get("callback_data", "").startswith("chw:test:")]
    assert len(test_buttons) == 10


@pytest.mark.parametrize("page, expected_count", [(0, 10), (1, 10), (2, 3)])
def test_test_panel_body_and_keyboard_are_paginated(page, expected_count):
    models = [{"real": f"real-{i:02d}-END", "alias": f"alias-{i:02d}-END"} for i in range(23)]
    data = {
        "name": "many-models",
        "models": models,
        "test_page": page,
        "test_results": {
            model["real"]: (i % 2 == 0, i + 1, f"failure-{i:02d}-END")
            for i, model in enumerate(models)
        },
    }

    text = channel_menu._wiz_test_intro(data)
    assert "模型: 23 个" in text
    assert f"第 {page + 1}/3 页" in text
    start = page * 10
    current = range(start, min(start + 10, 23))
    other = set(range(23)) - set(current)
    for i in current:
        assert f"<code>alias-{i:02d}-END</code>" in text
    for i in other:
        assert f"<code>alias-{i:02d}-END</code>" not in text

    buttons = [
        button
        for row in channel_wizard.test_kb(data)["inline_keyboard"]
        for button in row
        if button.get("callback_data", "").startswith("chw:test:")
    ]
    assert len(buttons) == expected_count


def test_test_panel_omits_untested_models_from_body():
    models = [{"real": f"real-{i:02d}", "alias": f"alias-{i:02d}"} for i in range(23)]
    data = {
        "name": "partial-results",
        "models": models,
        "test_page": 1,
        "test_results": {"real-10": (True, 12, None), "real-11": (False, 0, "failed")},
    }
    text = channel_wizard.test_intro(data)
    assert "<code>alias-10</code>" in text
    assert "<code>alias-11</code>" in text
    assert "<code>alias-12</code>" not in text


def test_test_panel_entry_and_refresh_paths_use_paginated_body(monkeypatch):
    models = [f"confirm-{i:02d}-END" for i in range(23)]
    data = {
        "name": "confirm-many",
        "discovered_models": models,
        "selected_models": list(models),
        "models_mode": "discovered",
    }
    states.clear_all()
    states.set_state(70, "ch_wiz_model_select", data)
    edits = []
    sends = []
    monkeypatch.setattr(channel_wizard.ui, "answer_cb", lambda *a, **k: None)
    monkeypatch.setattr(channel_wizard.ui, "edit", lambda *a, **k: edits.append((a, k)))
    monkeypatch.setattr(channel_wizard.ui, "send", lambda *a, **k: sends.append((a, k)))

    channel_wizard.wiz_model_confirm(70, 90, "confirm-cb")
    confirm_text = edits[-1][0][2]
    assert "第 1/3 页" in confirm_text
    assert "<code>confirm-10-END</code>" not in confirm_text

    test_data = states.get_state(70)["data"]
    test_data["test_results"] = {model: (True, i, None) for i, model in enumerate(models)}
    test_data["test_page"] = 2
    channel_menu._wiz_send_test_panel(70, test_data)
    channel_menu._wiz_refresh_test_panel(70, 90, test_data)
    assert "第 3/3 页" in sends[-1][0][1]
    assert "<code>confirm-22-END</code>" in sends[-1][0][1]
    assert sends[-1][0][1] == edits[-1][0][2]


def test_model_and_test_page_callbacks_write_state(monkeypatch):
    states.clear_all()
    edits = []
    answers = []
    monkeypatch.setattr(channel_wizard.ui, "edit", lambda *a, **k: edits.append((a, k)))
    monkeypatch.setattr(channel_wizard.ui, "answer_cb", lambda *a, **k: answers.append((a, k)))
    original_set_state = states.set_state
    writes = []

    def tracked_set_state(chat_id, action, data=None):
        writes.append((chat_id, action, dict(data or {})))
        return original_set_state(chat_id, action, data)

    original_set_state(71, "ch_wiz_model_select", {
        "discovered_models": [f"m{i}" for i in range(23)],
        "selected_models": [],
        "model_page": 0,
    })
    monkeypatch.setattr(channel_wizard.states, "set_state", tracked_set_state)
    channel_wizard.wiz_model_page(71, 91, "model-cb", 99)
    assert writes[-1][0:2] == (71, "ch_wiz_model_select")
    assert writes[-1][2]["model_page"] == 2
    assert states.get_state(71)["data"]["model_page"] == 2

    original_set_state(72, "ch_wiz_test", {
        "name": "paging",
        "models": [{"real": f"m{i}", "alias": f"m{i}"} for i in range(23)],
        "test_results": {},
        "test_page": 0,
    })
    channel_wizard.wiz_test_page(72, 92, "test-cb", 99)
    assert writes[-1][0:2] == (72, "ch_wiz_test")
    assert writes[-1][2]["test_page"] == 2
    assert states.get_state(72)["data"]["test_page"] == 2
    assert [call[0][0] for call in answers[-2:]] == ["model-cb", "test-cb"]
    assert len(edits) == 2


def test_preset_without_official_models_endpoint_goes_directly_manual(monkeypatch):
    from types import SimpleNamespace
    states.clear_all(); sent = []
    preset = SimpleNamespace(models_url=None, models_auth="bearer",
                             models_parser="openai-data-id", static_models=())
    monkeypatch.setattr(channel_wizard, "get_preset", lambda *a: preset)
    async def unexpected(*a, **k):
        raise AssertionError("provider preset must not derive an undocumented /models URL")
    monkeypatch.setattr(channel_wizard, "discover_models", unexpected)
    monkeypatch.setattr(channel_wizard.ui, "send", lambda *a, **k: sent.append((a, k)))
    data = {"name": "manual-models", "providerId": "p", "providerPresetId": "q",
            "baseUrl": "https://provider.test", "protocol": "openai-chat"}
    states.set_state(10, "ch_wiz_key", data)
    channel_wizard.wiz_on_key_input(10, "secret")
    state = states.get_state(10)
    assert state["action"] == "ch_wiz_models"
    assert state["data"]["models_source"] == "manual"
    assert state["data"]["discovery_retry_available"] is False
    assert "已直接进入手动输入" in sent[-1][0][1]
    assert "正在发现模型" not in sent[-1][0][1]


def test_network_failure_uses_labeled_static_fallback_with_manual_and_retry(monkeypatch):
    from types import SimpleNamespace
    states.clear_all(); edits = []
    preset = SimpleNamespace(models_url="https://x.test/models", models_auth="bearer",
                             models_parser="openai-data-id", static_models=("fallback-a", "fallback-b"))
    monkeypatch.setattr(channel_wizard, "get_preset", lambda *a: preset)
    async def fail(*a, **k): raise ModelsDiscoveryError("safe failure")
    monkeypatch.setattr(channel_wizard, "discover_models", fail)
    monkeypatch.setattr(channel_menu, "_SYNC_SPAWN", True)
    monkeypatch.setattr(channel_wizard.ui, "edit", lambda *a, **k: edits.append((a, k)))
    monkeypatch.setattr(channel_wizard.ui, "send", lambda *a, **k: None)
    data = {"name": "fallback", "providerId": "p", "providerPresetId": "q",
            "baseUrl": "https://x.test", "apiKey": "secret", "protocol": "anthropic"}
    channel_wizard.start_discovery(9, 1, data)
    state = states.get_state(9)
    assert state["action"] == "ch_wiz_model_select"
    assert state["data"]["discovered_models"] == ["fallback-a", "fallback-b"]
    assert state["data"]["models_source"] == "static"
    assert state["data"]["discovery_error"] == "safe failure"
    assert state["data"]["discovery_retry_available"] is True
    assert "可能不是最新版本" in edits[-1][0][2]
    callbacks = [b["callback_data"] for row in edits[-1][1]["reply_markup"]["inline_keyboard"] for b in row]
    assert "chw:manual" in callbacks and "chw:discover_retry" in callbacks


def test_network_failure_without_static_enters_manual_and_retry_can_succeed(monkeypatch):
    from types import SimpleNamespace
    states.clear_all(); edits = []; answers = []
    preset = SimpleNamespace(models_url="https://x.test/models", models_auth="bearer",
                             models_parser="openai-data-id", static_models=())
    monkeypatch.setattr(channel_wizard, "get_preset", lambda *a: preset)
    outcomes = [ModelsDiscoveryError("HTTP 401"), ["fresh-model"]]
    async def discover(*a, **k):
        outcome = outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome
    monkeypatch.setattr(channel_wizard, "discover_models", discover)
    monkeypatch.setattr(channel_menu, "_SYNC_SPAWN", True)
    monkeypatch.setattr(channel_wizard.ui, "edit", lambda *a, **k: edits.append((a, k)))
    monkeypatch.setattr(channel_wizard.ui, "send", lambda *a, **k: None)
    monkeypatch.setattr(channel_wizard.ui, "answer_cb", lambda *a, **k: answers.append((a, k)))
    data = {"name": "manual-fallback", "providerId": "p", "providerPresetId": "q",
            "baseUrl": "https://x.test", "apiKey": "secret", "protocol": "openai-chat"}
    channel_wizard.start_discovery(11, 1, data)
    state = states.get_state(11)
    assert state["action"] == "ch_wiz_models"
    assert state["data"]["models_source"] == "manual"
    assert state["data"]["discovery_retry_available"] is True
    assert "已切换为手动输入" in edits[-1][0][2]

    channel_wizard.wiz_discovery_retry(11, 1, "retry-cb")
    state = states.get_state(11)
    assert state["action"] == "ch_wiz_model_select"
    assert state["data"]["discovered_models"] == ["fresh-model"]
    assert state["data"]["models_source"] == "live"
    assert "discovery_error" not in state["data"]
    assert state["data"]["discovery_retry_available"] is False
    assert answers[-1][0][0] == "retry-cb"


def test_late_discovery_generation_cannot_overwrite(monkeypatch):
    states.clear_all(); factories = []
    monkeypatch.setattr(channel_menu, "_spawn_async_task", lambda factory, name="": factories.append(factory))
    monkeypatch.setattr(channel_wizard.ui, "edit", lambda *a, **k: None)
    monkeypatch.setattr(channel_wizard.ui, "send", lambda *a, **k: None)
    data = {"name": "race", "baseUrl": "https://x.test", "apiKey": "secret", "protocol": "anthropic"}
    channel_wizard.start_discovery(8, 1, data)
    first_generation = states.get_state(8)["data"]["discovery_generation"]
    # 返回 Key/新动作使旧 generation 失效，再执行迟到任务。
    states.set_state(8, "ch_wiz_key", {**data, "discovery_generation": first_generation + 1})
    async def immediate(*a, **k): return ["late-model"]
    monkeypatch.setattr(channel_wizard, "discover_models", immediate)
    asyncio.run(factories[0]())
    state = states.get_state(8)
    assert state["action"] == "ch_wiz_key" and "discovered_models" not in state["data"]


def _reset_api_channels():
    state_db.init()
    def clear(c):
        c["channels"] = []
    config.update(clear)
    registry.rebuild_from_config()


def _add_edit_channel(**extra):
    _reset_api_channels()
    entry = {
        "name": "edit-ch",
        "baseUrl": "https://x.test",
        "apiKey": "secret-key",
        "protocol": "anthropic",
        "models": [
            {"real": "old-a", "alias": "alias-a"},
            {"real": "local-only", "alias": "kept"},
        ],
    }
    entry.update(extra)
    registry.add_api_channel(entry)
    return channel_wizard.ui.register_code("edit-ch")


def _patch_wizard_ui(monkeypatch):
    edits, sends, answers, results = [], [], [], []
    monkeypatch.setattr(channel_wizard.ui, "edit", lambda *a, **k: edits.append((a, k)) or {"ok": True})
    monkeypatch.setattr(channel_wizard.ui, "send", lambda *a, **k: sends.append((a, k)) or {"ok": True, "result": {"message_id": 9}})
    monkeypatch.setattr(channel_wizard.ui, "answer_cb", lambda *a, **k: answers.append((a, k)))
    monkeypatch.setattr(channel_wizard.ui, "send_result", lambda *a, **k: results.append((a, k)))
    return edits, sends, answers, results


def test_edit_model_callbacks_are_routed(monkeypatch):
    hits = []
    monkeypatch.setattr(channel_wizard, "edit_start_models", lambda *a, **k: hits.append(("start", a)))
    monkeypatch.setattr(channel_wizard, "edit_model_confirm", lambda *a, **k: hits.append(("ok", a)))
    monkeypatch.setattr(channel_wizard, "edit_model_toggle", lambda *a, **k: hits.append(("toggle", a)))
    monkeypatch.setattr(channel_menu.ui, "answer_cb", lambda *a, **k: None)
    assert channel_menu.handle_callback(7, 99, "cb", "ch:emodels:abcd") is True
    assert hits[-1] == ("start", (7, 99, "cb", "abcd"))
    assert channel_menu.handle_callback(7, 99, "cb", "ch:mdl:ok") is True
    assert hits[-1][0] == "ok"
    assert channel_menu.handle_callback(7, 99, "cb", "ch:mdl:t:3:1") is True
    assert hits[-1] == ("toggle", (7, 99, "cb", 3, 1))
    assert channel_menu.handle_callback(7, 99, "cb", "ch:mdl:noop") is True


def test_edit_live_discovery_prechecks_existing_and_keeps_local(monkeypatch):
    from types import SimpleNamespace
    short = _add_edit_channel(providerId="p", providerPresetId="q")
    edits, *_ = _patch_wizard_ui(monkeypatch)
    preset = SimpleNamespace(
        models_url="https://x.test/models", models_auth="bearer",
        models_parser="openai-data-id", static_models=(),
    )
    monkeypatch.setattr(channel_wizard, "get_preset", lambda *a: preset)
    async def live(*a, **k):
        return ["old-a", "new-b"]
    monkeypatch.setattr(channel_wizard, "discover_models", live)
    monkeypatch.setattr(channel_menu, "_SYNC_SPAWN", True)
    states.clear_all()
    channel_wizard.edit_start_models(7, 99, "cb", short)
    state = states.get_state(7)
    assert state["action"] == "ch_edit_model_select"
    assert state["data"]["discovered_models"] == ["old-a", "new-b", "local-only"]
    assert state["data"]["selected_models"] == ["old-a", "local-only"]
    assert state["data"]["models_source"] == "live"
    assert "已从上游获取 3 个模型" in edits[-1][0][2]
    labels = [b["text"] for row in edits[-1][1]["reply_markup"]["inline_keyboard"] for b in row]
    assert any(text.startswith("✅ old-a") for text in labels)
    assert any("⬜ new-b · 新" in text for text in labels)
    assert any(text.startswith("✅ local-only") for text in labels)
    callbacks = [b["callback_data"] for row in edits[-1][1]["reply_markup"]["inline_keyboard"] for b in row]
    assert "ch:mdl:ok" in callbacks and "ch:mdl:manual" in callbacks
    assert "ch:mdl:retry" not in callbacks


def test_edit_static_preset_skips_loading(monkeypatch):
    from types import SimpleNamespace
    short = _add_edit_channel(providerId="p", providerPresetId="q")
    edits, *_ = _patch_wizard_ui(monkeypatch)
    preset = SimpleNamespace(
        models_url=None, models_auth="bearer",
        models_parser="openai-data-id", static_models=("k3", "old-a"),
    )
    monkeypatch.setattr(channel_wizard, "get_preset", lambda *a: preset)
    async def unexpected(*a, **k):
        raise AssertionError("static preset must not fetch")
    monkeypatch.setattr(channel_wizard, "discover_models", unexpected)
    states.clear_all()
    channel_wizard.edit_start_models(7, 99, "cb", short)
    state = states.get_state(7)
    assert state["action"] == "ch_edit_model_select"
    assert state["data"]["models_source"] == "static"
    assert state["data"]["discovered_models"] == ["k3", "old-a", "local-only"]
    assert state["data"]["selected_models"] == ["old-a", "local-only"]
    assert all("正在发现模型" not in str(call[0]) for call in edits)
    assert "内置参考模型" in edits[-1][0][2]
    callbacks = [b["callback_data"] for row in edits[-1][1]["reply_markup"]["inline_keyboard"] for b in row]
    assert "ch:mdl:manual" in callbacks and "ch:mdl:retry" not in callbacks


def test_edit_preset_without_models_goes_manual(monkeypatch):
    from types import SimpleNamespace
    short = _add_edit_channel(providerId="p", providerPresetId="q")
    edits, *_ = _patch_wizard_ui(monkeypatch)
    preset = SimpleNamespace(
        models_url=None, models_auth="bearer",
        models_parser="openai-data-id", static_models=(),
    )
    monkeypatch.setattr(channel_wizard, "get_preset", lambda *a: preset)
    async def unexpected(*a, **k):
        raise AssertionError("provider preset must not derive an undocumented /models URL")
    monkeypatch.setattr(channel_wizard, "discover_models", unexpected)
    states.clear_all()
    channel_wizard.edit_start_models(7, 99, "cb", short)
    state = states.get_state(7)
    assert state["action"] == "ch_edit_models"
    assert state["data"]["models_source"] == "manual"
    assert state["data"]["discovery_retry_available"] is False
    assert "已直接进入手动输入" in edits[-1][0][2]
    assert "正在发现模型" not in edits[-1][0][2]
    assert "old-a:alias-a" in edits[-1][0][2]


def test_edit_live_failure_falls_back_to_static(monkeypatch):
    from types import SimpleNamespace
    short = _add_edit_channel(providerId="p", providerPresetId="q")
    edits, *_ = _patch_wizard_ui(monkeypatch)
    preset = SimpleNamespace(
        models_url="https://x.test/models", models_auth="bearer",
        models_parser="openai-data-id", static_models=("fallback-a", "old-a"),
    )
    monkeypatch.setattr(channel_wizard, "get_preset", lambda *a: preset)
    async def fail(*a, **k):
        raise ModelsDiscoveryError("safe failure")
    monkeypatch.setattr(channel_wizard, "discover_models", fail)
    monkeypatch.setattr(channel_menu, "_SYNC_SPAWN", True)
    states.clear_all()
    channel_wizard.edit_start_models(7, 99, "cb", short)
    state = states.get_state(7)
    assert state["action"] == "ch_edit_model_select"
    assert state["data"]["discovered_models"] == ["fallback-a", "old-a", "local-only"]
    assert state["data"]["models_source"] == "static"
    assert state["data"]["discovery_error"] == "safe failure"
    assert state["data"]["discovery_retry_available"] is True
    assert "可能不是最新版本" in edits[-1][0][2]
    callbacks = [b["callback_data"] for row in edits[-1][1]["reply_markup"]["inline_keyboard"] for b in row]
    assert "ch:mdl:manual" in callbacks and "ch:mdl:retry" in callbacks


def test_edit_custom_channel_uses_derived_models_url(monkeypatch):
    short = _add_edit_channel()
    _patch_wizard_ui(monkeypatch)
    seen = {}
    async def live(url, key, **k):
        seen["url"] = url
        seen["key"] = key
        return ["old-a"]
    monkeypatch.setattr(channel_wizard, "discover_models", live)
    monkeypatch.setattr(channel_menu, "_SYNC_SPAWN", True)
    states.clear_all()
    channel_wizard.edit_start_models(7, 99, "cb", short)
    assert seen == {"url": "https://x.test/v1/models", "key": "secret-key"}
    state = states.get_state(7)
    assert state["action"] == "ch_edit_model_select"
    assert state["data"]["models_source"] == "live"
    assert state["data"]["discovered_models"] == ["old-a", "local-only"]


def test_edit_confirm_preserves_aliases_and_saves(monkeypatch):
    short = _add_edit_channel()
    _patch_wizard_ui(monkeypatch)
    states.clear_all()
    states.set_state(7, "ch_edit_model_select", {
        "short": short,
        "name": "edit-ch",
        "discovered_models": ["old-a", "new-b", "local-only"],
        "selected_models": ["old-a", "local-only"],
        "existing_models": [
            {"real": "old-a", "alias": "alias-a"},
            {"real": "local-only", "alias": "kept"},
        ],
    })
    channel_wizard.edit_model_confirm(7, 99, "cb")
    entry = config.get()["channels"][0]
    assert entry["models"] == [
        {"real": "old-a", "alias": "alias-a"},
        {"real": "local-only", "alias": "kept"},
    ]
    assert states.get_state(7) is None


def test_edit_menu_invalidates_inflight_discovery(monkeypatch):
    short = _add_edit_channel(providerId="p", providerPresetId="q")
    factories = []
    monkeypatch.setattr(channel_menu, "_spawn_async_task", lambda factory, name="": factories.append(factory))
    _patch_wizard_ui(monkeypatch)
    states.clear_all()
    data = channel_wizard._edit_channel_data(registry.get_channel("api:edit-ch"), short)
    channel_wizard.edit_start_discovery(7, 99, data)
    assert states.get_state(7)["action"] == "ch_edit_discovery"
    channel_menu.on_edit_menu(7, 99, "cb", short)
    assert states.get_state(7) is None
    async def late(*a, **k):
        return ["late-model"]
    monkeypatch.setattr(channel_wizard, "discover_models", late)
    asyncio.run(factories[0]())
    assert states.get_state(7) is None
