"""Effective downstream API Key guard settings shared by the engine and management."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any


DEFAULTS: dict[str, Any] = {
    "enabled": True,
    "span": 1,
    "warn": 5,
    "stop": 10,
    "window": 5,
    "hits": 20,
    "percent": 50,
    "stages": [5, 30, 120],
    "reset": 24,
}

INTEGER_RANGES = {
    "span": (1, 60),          # minutes
    "warn": (1, 9999),
    "stop": (2, 10000),
    "window": (1, 1440),      # minutes
    "hits": (2, 10000),
    "percent": (1, 100),
    "reset": (1, 8760),       # hours since the last suspension
}
MAX_STAGES = 8
MAX_STAGE_MINUTES = 43200


def read(cfg: Mapping[str, Any]) -> dict[str, Any]:
    """Read a detached, valid projection without modifying the config snapshot."""
    raw = cfg.get("apiKeyGuard")
    if not isinstance(raw, Mapping):
        raw = {}
    result = DEFAULTS.copy()
    if type(raw.get("enabled")) is bool:
        result["enabled"] = raw["enabled"]
    for key, (low, high) in INTEGER_RANGES.items():
        value = raw.get(key)
        if type(value) is int and low <= value <= high:
            result[key] = value

    stages = raw.get("stages")
    if (isinstance(stages, list) and 1 <= len(stages) <= MAX_STAGES
            and all(type(v) is int and 1 <= v <= MAX_STAGE_MINUTES for v in stages)
            and all(a <= b for a, b in zip(stages, stages[1:]))):
        result["stages"] = stages

    # Manual file edits can invalidate a pair even if both values are in range.
    if result["warn"] >= result["stop"]:
        result["warn"], result["stop"] = DEFAULTS["warn"], DEFAULTS["stop"]
    if result["reset"] * 60 <= result["stages"][-1]:
        result["reset"], result["stages"] = DEFAULTS["reset"], DEFAULTS["stages"]
    result["stages"] = list(result["stages"])
    return result
