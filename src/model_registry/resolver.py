"""Resolve a requested model name and choose each source's upstream id for it."""
from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
from typing import Callable, Mapping

from .names import EFFORTS, fold, nearest_effort, suffix_traits
from .offers import Offer, can_disable_thinking
from .pipeline import Registry

DEFAULT_EFFORT = "high"


@dataclass(frozen=True)
class Resolution:
    model: str
    traits: Mapping[str, str]
    via: str             # id | alias | shortcut


@dataclass(frozen=True)
class Choice:
    offer: Offer
    effort: str | None
    thinking: str | None
    explicit: bool = False   # the level came from the name or the body, not a default
    adapted: bool = False


def resolve(registry: Registry, name: str) -> Resolution | None:
    """Exact ids and aliases win; only then is a trailing ``-high`` / ``-thinking`` read as a shortcut."""
    name = str(name or "").strip()
    found = registry.lookup(name)
    if found:
        return Resolution(found[0], dict(found[1]), "id" if name == found[0] else "alias")
    base, traits = suffix_traits(name)
    if not traits or base == fold(name):
        return None
    found = registry.lookup(base)
    if not found:
        return None
    fixed = dict(found[1])
    if any(fixed.get(kind, value) != value for kind, value in traits.items()):
        return None
    return Resolution(found[0], {**fixed, **traits}, "shortcut")


def _fixed_thinking(offer: Offer) -> str | None:
    """Whether this upstream id always or never thinks; an id fixed to an effort level thinks."""
    if "thinking" in offer.traits:
        return offer.traits["thinking"]
    if offer.traits.get("effort") == "none":
        return "off"
    if "effort" in offer.traits or offer.thinking == "always":
        return "on"
    return None


def choose(registry: Registry, resolution: Resolution, usable: Callable[[Offer], bool], *,
           effort: str | None = None, thinking: str | None = None,
           default_effort: str | None = None) -> list[Choice]:
    """One choice per source that can serve the request, in registry order.

    A name's traits and the body's parameters must already agree (the caller
    rejects a conflict). Without any effort, ``default_effort`` - the model's
    own default or the global ``high`` - is fitted to each source's levels.
    """
    explicit = resolution.traits.get("effort") or effort
    wanted = explicit or default_effort or DEFAULT_EFFORT
    think = resolution.traits.get("thinking") or thinking
    by_source: OrderedDict[str, list[Offer]] = OrderedDict()
    for offer in registry.models[resolution.model].offers:
        if usable(offer):
            by_source.setdefault(offer.source, []).append(offer)
    result = []
    for offers in by_source.values():
        choice = choose_in_source(offers, wanted, bool(explicit), "off" if explicit == "none" else think)
        if choice is not None:
            result.append(choice)
    return result


def _can_stop(offer: Offer) -> bool:
    fixed = _fixed_thinking(offer)
    if fixed:
        return fixed == "off"
    return can_disable_thinking(offer.provider, offer.efforts, offer.thinking)


def choose_in_source(offers: list[Offer], wanted: str, explicit: bool, think: str | None) -> Choice | None:
    if think == "off":
        available = [offer for offer in offers if _can_stop(offer)]
        if not available:
            return None
        offer = next((o for o in available if _fixed_thinking(o) == "off"), available[0])
        return Choice(offer, None, "off", explicit)
    offers = [offer for offer in offers if _fixed_thinking(offer) != "off"]
    fixed = [offer for offer in offers if "effort" in offer.traits]
    free = [offer for offer in offers if "effort" not in offer.traits]
    exact = next((offer for offer in fixed if offer.traits["effort"] == wanted), None)
    if exact is not None:
        return Choice(exact, wanted, think, explicit)
    if free:
        offer = next((o for o in free if explicit and wanted in o.efforts), free[0])
        # Binding metadata constrains explicit requests; an API proxy still
        # owns its default when the caller did not specify an intensity.
        if offer.provider == "api" and not explicit:
            return Choice(offer, None, think)
        alias = wanted not in EFFORTS or (wanted == "ultra" and offer.provider in {"openai", "api"})
        if not offer.efforts or (explicit and alias):
            return Choice(offer, wanted if explicit else None, think, explicit)
        # A positive intensity must never be rounded to off, or vice versa.
        levels = [v for v in offer.efforts if v != "none"] if wanted != "none" else offer.efforts
        level = nearest_effort(wanted, levels)
        if explicit and not level:
            return None
        return Choice(offer, level, think, explicit, adapted=explicit and level != wanted)
    if fixed and not explicit:
        level = nearest_effort(wanted, [offer.traits["effort"] for offer in fixed])
        return next(Choice(offer, level, think) for offer in fixed if offer.traits["effort"] == level)
    return None
