"""Channel adapters: what each source offers, reported as facts only.

An adapter states, per upstream id, what the source itself calls the model,
which call traits that id fixes, and which ids are the provider's own
products. Public names, merging and listing are decided by the pipeline.
"""
from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import Any, Callable, Iterable, Mapping

from .names import EFFORTS, compare_key, display_traits, suffix_traits


@dataclass(frozen=True)
class Offer:
    source: str
    provider: str
    wire: str
    name: str
    basis: str = "id"
    traits: Mapping[str, str] = field(default_factory=dict)
    efforts: tuple[str, ...] = ()
    thinking: str = ""
    product: bool = False
    available: bool = True
    legacy: str = ""
    listed: bool = True   # False: routable by name, never shown in model lists


@dataclass(frozen=True)
class Adapter:
    """``basis``: whose word names the model - the upstream ``id``, its display ``name``, or ``both``."""
    basis: str = "id"
    products: frozenset[str] = frozenset()
    product_prefixes: tuple[str, ...] = ()
    usable: Callable[[dict, str], bool] | None = None


def _antigravity_usable(account: dict, wire: str) -> bool:
    from ..oauth import antigravity
    return antigravity.model_at_generation_endpoint(account, wire)


ADAPTERS: dict[str, Adapter] = {
    "qoder": Adapter(basis="name", products=frozenset({
        "ultimate", "performance", "fast", "efficient", "smodel", "cmodel", "auto", "default"})),
    "antigravity": Adapter(basis="name", usable=_antigravity_usable),
    "workbuddy": Adapter(basis="both", products=frozenset({
        "default-model", "fast-model", "balanced-model", "primary-model", "auto", "default"})),
    "cursor": Adapter(products=frozenset({"default"}), product_prefixes=("composer-",)),
}
_DEFAULT = Adapter()


def record_capabilities(record: Mapping[str, Any]) -> tuple[tuple[str, ...], str]:
    values = record.get("reasoningEfforts")
    if not isinstance(values, (list, tuple, set)):
        values = ()
    raw = [item.strip().lower() for item in values if isinstance(item, str) and item.strip()]
    efforts = tuple(dict.fromkeys(item if item != "extra-high" else "xhigh" for item in raw if item in EFFORTS or item == "extra-high"))
    # An explicit switch-only list is not unknown. Keep its tokens so that
    # nearest_effort finds no positive level rather than passing one through.
    if raw and set(raw) <= {"enabled", "disabled", "off"}:
        efforts = tuple(raw)
    if (record.get("qoderAlwaysThinks") is True or record.get("onlyReasoning") is True
            or record.get("canDisableThinking") is False):
        return efforts, "always"
    if {"disabled", "off"} & set(raw) or record.get("canDisableThinking") is True:
        return efforts, "toggle"
    return efforts, ""


def can_disable_thinking(provider: str, efforts: tuple[str, ...], thinking: str) -> bool:
    """An explicit switch wins. Only effort-controlled sources require an off level."""
    if thinking == "always":
        return False
    return (thinking == "toggle" or not efforts or "none" in efforts
            or provider not in {"openai", "zhipu", "api"})


def _traits(adapter: Adapter, wire: str, name: str) -> dict[str, str]:
    base, traits = display_traits(name)
    if adapter.basis == "name":
        # A name-based source may encode traits only in its id (``-disabled``);
        # trust the id's suffix only when it names the same model as the display.
        id_base, id_traits = suffix_traits(wire)
        if compare_key(id_base) == compare_key(base):
            traits = {**id_traits, **traits}
    return traits


def account_offers(account: dict) -> list[Offer]:
    from .. import oauth_manager
    from ..image_catalog import is_image_name
    from ..oauth_ids import account_key
    provider = oauth_manager.provider_of(account)
    adapter = ADAPTERS.get(provider, _DEFAULT)
    selection = oauth_manager.account_model_selection(account)
    records = {str(item.get("id")): item
               for item in [*(selection.get("records") or ()), *(selection.get("hidden_records") or ())]
               if isinstance(item, dict)}
    hidden = list(selection.get("hidden_models") or ())
    disabled = set(selection.get("disabled_models") or ())
    effective = set(selection.get("effective_models") or ()) | {wire for wire in hidden if wire not in disabled}
    source = "oauth:" + account_key(account)
    result = []
    for wire in [*(selection.get("models") or ()), *hidden]:
        wire = str(wire or "").strip()
        if not wire or is_image_name(wire):
            continue
        record = records.get(wire, {})
        name = str(record.get("name") or wire).strip()
        efforts, thinking = record_capabilities(record)
        product = wire in adapter.products or any(wire.startswith(prefix) for prefix in adapter.product_prefixes)
        usable = wire in effective and (adapter.usable is None or adapter.usable(account, wire))
        result.append(Offer(source=source, provider=provider, wire=wire, name=name, basis=adapter.basis,
                            traits=_traits(adapter, wire, name), efforts=efforts, thinking=thinking,
                            product=product, available=usable, listed=wire not in hidden))
    return result


def api_offer(source: str, wire: str, alias: str, protocol: str) -> Offer:
    """Use the serving binding, not the proxy's name or the requested model family."""
    offer = Offer(source=source, provider="api", wire=wire, name=alias, basis="name")
    # Native Anthropic APIs have a separate thinking switch. Their effort
    # list does not constrain that switch.
    if protocol not in {"openai-chat", "openai-responses"}:
        return offer
    from .capabilities import _metadata
    efforts, thinking = record_capabilities(_metadata(alias, offer))
    return replace(offer, efforts=efforts, thinking=thinking)


def channel_offers(channel: dict) -> list[Offer]:
    """API channels: the configured public alias is the admin's own name for the model."""
    from ..image_catalog import is_image_name
    name = str(channel.get("name") or "").strip()
    result = []
    for item in channel.get("models") or ():
        if isinstance(item, dict):
            wire, alias = str(item.get("real") or "").strip(), str(item.get("alias") or item.get("real") or "").strip()
        else:
            wire = alias = str(item or "").strip()
        if not wire or not alias or is_image_name(wire):
            continue
        result.append(api_offer("api:" + name, wire, alias, channel.get("protocol", "anthropic")))
    return result


def collect(cfg: Mapping[str, Any]) -> list[Offer]:
    from ..oauth import antigravity as ag_provider

    ag_enabled = ag_provider.is_oauth_enabled(cfg if isinstance(cfg, dict) else dict(cfg))
    offers: list[Offer] = []
    for account in cfg.get("oauthAccounts") or ():
        if isinstance(account, dict):
            if str(account.get("provider") or "").strip().lower() == "antigravity" and not ag_enabled:
                continue
            try:
                offers.extend(account_offers(account))
            except (KeyError, ValueError, TypeError):
                continue
    channels = cfg.get("channels") or ()
    for channel in channels.values() if isinstance(channels, Mapping) else channels:
        if isinstance(channel, dict):
            offers.extend(channel_offers(channel))
    return offers


def with_legacy(offers: Iterable[Offer], legacy: Mapping[tuple[str, str], str]) -> list[Offer]:
    """Attach today's public name of each (source, wire), when it has one."""
    return [replace(offer, legacy=legacy.get((offer.source, offer.wire), "")) for offer in offers]
