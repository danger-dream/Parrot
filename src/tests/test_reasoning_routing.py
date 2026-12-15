"""Reasoning decisions with actual channel offers and isolated, synthetic bindings."""
import json

import pytest

from src import config, scheduler
from src.channel import registry
from src.channel.zhipu_oauth_channel import ZhipuOAuthChannel
from src.model_registry import offers, pipeline, runtime
from src.oauth.zhipu import endpoint_routing, signing
from src.openai.channel.api_channel import OpenAIApiChannel
from src.openai.transform.guard import GuardError
from src.tests.test_zhipu_provider import credential


LEVELS = {"reasoningEfforts": ["low", "high", "max"]}
OFF = [
    ("chat", {"reasoning_effort": "none"}),
    ("responses", {"reasoning": {"effort": "none"}}),
    ("chat", {"reasoning_effort": "off"}),
    ("responses", {"reasoning": {"effort": "disabled"}}),
    ("anthropic", {"thinking": {"type": "disabled"}}),
    ("anthropic", {"output_config": {"effort": "none"}}),
]


def install(monkeypatch, unified, *, api=(), zhipu=None):
    channels, entries, accounts, scoped = [], [], [], {}
    for name, protocol, metadata in api:
        entry = {"name": name, "protocol": protocol, "baseUrl": "https://example.invalid",
                 "models": [{"real": "wire-1", "alias": "m-1"}]}
        entries.append(entry)
        channel = OpenAIApiChannel(entry)
        channels.append(channel)
        if metadata is not None:
            # Bind the wire, not the alias: permission to disable is scoped to this source.
            scoped[channel.key] = {"wire-1": {"outboundModel": "wire-1", "target": "openai/test",
                                             "autoSnapshot": {"metadata": metadata}}}
    if zhipu is not None:
        account = credential(models=["M-1"], account_model_catalog={"models": [{"id": "M-1", **zhipu}]})
        account["zcode_device_id"] = "test-device"
        accounts.append(account)
        channels.append(ZhipuOAuthChannel(account))
    cfg = dict(config.get(), channels=entries, oauthAccounts=accounts, modelCenter={}, channelSelection="order",
               modelBindings={"scoped": scoped}, modelMetadataOverrides={}, modelRegistry={"enabled": unified})
    monkeypatch.setattr(config, "get", lambda: cfg)
    monkeypatch.setattr(registry, "_channels", {channel.key: channel for channel in channels})
    monkeypatch.setattr(runtime, "_registry", None)
    if unified:
        monkeypatch.setattr(runtime, "_registry", pipeline.build(offers.collect(cfg), catalog=pipeline.CatalogIndex([])))
    return channels


def schedule(control, ingress="chat", model="m-1"):
    return scheduler.schedule({"model": model, **control}, "", "", ingress_protocol=ingress)


@pytest.mark.parametrize("unified", [False, True])
@pytest.mark.parametrize("ingress,control", OFF)
def test_no_candidate_for_off_before_dispatch(monkeypatch, unified, ingress, control):
    channels = install(monkeypatch, unified, api=[("proxy", "openai-responses", LEVELS)], zhipu=LEVELS)
    result = schedule(control, ingress)
    assert not result and "none" in result.guard_error and "low, high, max" in result.guard_error
    assert result.exclusions == [{"channel": c.key, "reason": "reasoning_unsupported"} for c in channels]


@pytest.mark.parametrize("suffix", ["none", "disabled", "nothinking"])
def test_off_shortcut_uses_the_same_capabilities(monkeypatch, suffix):
    install(monkeypatch, True, api=[("proxy", "openai-chat", LEVELS)], zhipu=LEVELS)
    result = schedule({}, model="m-1-" + suffix)
    assert not result and "none" in result.guard_error


@pytest.mark.parametrize("unified", [False, True])
def test_switches_override_levels_and_unknown_still_passes(monkeypatch, unified):
    allowed = {"reasoningEfforts": ["none", "low"]}
    install(monkeypatch, unified, api=[
        ("always", "openai-chat", dict(allowed, canDisableThinking=False)),
        ("level", "openai-chat", allowed),
        ("toggle", "openai-responses", dict(LEVELS, canDisableThinking=True)),
        ("unknown", "openai-responses", None),
    ])
    body = {"reasoning_effort": "none"}
    result = schedule(body)
    assert [ch.name for ch, _ in result.candidates] == ["level", "toggle", "unknown"]
    assert not result.guard_error
    for choice in result.call_choices.values():
        assert runtime.apply(body, choice, "chat") == body


@pytest.mark.parametrize("unified", [False, True])
def test_exact_level_precedes_adaptation_without_adding_defaults(monkeypatch, unified):
    install(monkeypatch, unified, api=[("adapt", "openai-chat", LEVELS),
                                       ("exact", "openai-responses", {"reasoningEfforts": ["medium", "high"]})])
    body = {"reasoning": {"effort": "medium", "summary": "auto"}}
    result = schedule(body, "responses")
    assert [ch.name for ch, _ in result.candidates] == ["exact", "adapt"]
    fallback = result.call_choices[("api:adapt", "wire-1")]
    assert runtime.apply(body, fallback, "responses") == {"reasoning": {"effort": "low", "summary": "auto"}}
    assert body["reasoning"]["effort"] == "medium"
    for control in ({}, {"reasoning_effort": "persistent"}, {"reasoning_effort": "ultra"}):
        result = schedule(control)
        assert len(result.candidates) == 2
        for choice in result.call_choices.values():
            assert runtime.apply(control, choice, "chat") == control


@pytest.mark.asyncio
@pytest.mark.parametrize("ingress,control", OFF)
async def test_api_known_none_survives_the_protocol_bridge(monkeypatch, ingress, control):
    channel, = install(monkeypatch, True, api=[("proxy", "openai-responses", {"reasoningEfforts": ["none", "high"]})])
    body = {"model": "m-1", **control}
    body.update({"input": "hi"} if ingress == "responses" else {"messages": [{"role": "user", "content": "hi"}]})
    result = schedule(body, ingress)
    assert result.candidates == [(channel, "wire-1")], result.exclusions
    choice = result.call_choices[(channel.key, "wire-1")]
    request = await channel.build_upstream_request(runtime.apply(body, choice, ingress), "wire-1", ingress_protocol=ingress)
    assert json.loads(request.body)["reasoning"]["effort"] == "none"


def test_bridge_cannot_round_none_up_if_capabilities_changed_after_selection():
    channel = OpenAIApiChannel({"name": "proxy", "protocol": "openai-responses"})
    payload = {"reasoning": {"effort": "none", "summary": "auto"}}
    channel._apply_anthropic_model_compat(payload, "gpt-5-synthetic", efforts=["low", "high"])
    assert payload["reasoning"] == {"effort": "none", "summary": "auto"}


@pytest.mark.parametrize("unified", [False, True])
def test_zhipu_switch_only_directory_is_not_an_unknown_level_list(monkeypatch, unified):
    install(monkeypatch, unified, zhipu={"reasoningEfforts": ["disabled", "enabled"]})
    assert schedule({"reasoning_effort": "none"})
    assert schedule({"reasoning_effort": "enabled"})
    assert not schedule({"reasoning_effort": "high"})


@pytest.mark.asyncio
@pytest.mark.parametrize("ingress,control", OFF)
async def test_zhipu_terminal_guard_and_native_disable_switch(monkeypatch, ingress, control):
    async def no_network(self):
        pass

    monkeypatch.setattr(endpoint_routing.EndpointRouter, "ensure_fresh", no_network)
    body = {"model": "m-1", **control}
    body.update({"input": "hi"} if ingress == "responses" else {"messages": [{"role": "user", "content": "hi"}]})
    channel, = install(monkeypatch, False, zhipu=LEVELS)
    with pytest.raises(GuardError, match="Unsupported Zhipu reasoning effort"):
        await channel.build_upstream_request(body, "m-1", ingress_protocol=ingress)
    channel, = install(monkeypatch, False, zhipu={"reasoningEfforts": ["disabled", "high"]})
    result = schedule(body, ingress)
    assert result.candidates == [(channel, "m-1")]
    try:
        request = await channel.build_upstream_request(body, "m-1", ingress_protocol=ingress)
        payload = json.loads(request.body)
        assert payload["thinking"] == {"type": "disabled"}
        assert "effort" not in payload.get("output_config", {})
    finally:
        signing.forget(channel.account_key)
        endpoint_routing.forget(channel.account_key)
