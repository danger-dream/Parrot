"""Structured OAuth list card: everything Telegram's account block shows.

Round 3. ``oauth_menu._format_account_block`` renders, per account: status
tag, plan line (provider specific), usage windows / credits, local period
usage (tokens, cache, TPS, amount, weekly projection) and cooldown counts.
This module returns the same facts as fields so the Web list never has to
call the detail endpoint per card. Everything reads cached state only; the
local-statistics aggregates use the shared non-blocking statistics cache
(``statsLoading`` mirrors TG's 「统计初始化中」).
"""

from __future__ import annotations

import calendar
import json
import math
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from src import model_state, quota_errors
from src.cooldown import ACCOUNT_SCOPE, describe_account_pause
from src.oauth import pause_display
from src.oauth.plan_labels import openai_plan_label, xai_plan_label

from .usage_sections import _time, build_usage_sections

_BJT = timezone(timedelta(hours=8))
CARD_STATS_MAX_STALE = 6 * 3600.0


def _raw(row: dict | None) -> dict:
    try:
        value = json.loads((row or {}).get("raw_data") or "{}")
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _parse(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return (parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)).astimezone(timezone.utc)


def _shift_month(value: datetime, months: int) -> datetime:
    month_index = value.month - 1 + months
    year, month = value.year + month_index // 12, month_index % 12 + 1
    return value.replace(year=year, month=month, day=min(value.day, calendar.monthrange(year, month)[1]))


def local_period(provider: str, account: dict, row: dict | None, now: datetime | None = None) -> dict:
    """TG ``_oauth_local_period``: provider period when known, else natural month."""
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    start, source = None, ""
    if provider == "openai":
        expiry = _parse(account.get("subscription_expires_at"))
        if expiry is not None:
            candidate = _shift_month(expiry, -1)
            if candidate <= now <= expiry + timedelta(minutes=5):
                start, source = candidate, "openai_inferred_subscription"
    elif provider == "claude":
        anchor = _parse(account.get("subscription_created_at"))
        if anchor is not None and anchor <= now:
            months = (now.year - anchor.year) * 12 + now.month - anchor.month
            candidate = _shift_month(anchor, months)
            if candidate > now:
                candidate = _shift_month(anchor, months - 1)
            start, source = candidate, "claude_inferred_subscription"
    elif provider == "xai":
        billing = ((_raw(row).get("xai") or {}).get("billing") or {})
        begin, end = _parse(billing.get("period_start")), _parse(billing.get("period_end"))
        if begin is not None and (end is not None and end > begin
                                  or billing.get("period_type") == "USAGE_PERIOD_TYPE_WEEKLY"):
            start, source = begin, "xai_official_week"
    elif provider == "cursor":
        begin = _parse(account.get("billing_cycle_start") or (_raw(row).get("cursor") or {}).get("billing_cycle_start"))
        if begin is not None:
            start, source = begin, "cursor_official_billing"
    if start is None:
        month = now.astimezone(_BJT).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        return {"source": "natural_month", "label": "本地自然月", "money_label": "自然月",
                "since": month.timestamp()}
    labels = {"openai": ("套餐本期", "本期"), "claude": ("套餐本期", "本期"),
              "xai": ("本周", "本周"), "cursor": ("账单本期", "账单本期")}
    label, money = labels[provider]
    return {"source": source, "label": label, "money_label": money, "since": start.timestamp()}


def window_since(reset_iso: Any, window_seconds: int, now_ts: float) -> float:
    """TG ``_quota_window_since_ts``."""
    fallback = now_ts - window_seconds
    reset = _parse(reset_iso)
    if reset is None:
        return fallback
    reset_ts = reset.timestamp()
    if reset_ts <= now_ts - 60 or reset_ts > now_ts + window_seconds + 300:
        return fallback
    return reset_ts - window_seconds


def _rolling_window_seconds(used_percent: Any, since: float, seconds: int, now_ts: float) -> int | None:
    """Unused windows (0% used, e.g. Antigravity buckets whose resetTime is poll_ts + window)
    and windows without a reset time roll with the clock and must keep one stable cache key."""
    if since == now_ts - seconds:
        return seconds
    if used_percent is not None and not isinstance(used_percent, bool):
        try:
            if float(used_percent) <= 0:
                return seconds
        except (TypeError, ValueError, OverflowError):
            pass
    return None


def card_stats_key(account_id: str, since: float, rolling_seconds: int | None = None,
                   scope: str | None = None) -> tuple:
    """Statistics-cache key of one card figure.

    A window without a usable reset time (Claude sends none while the 5h window is unused) rolls
    with the clock, so it gets one stable key instead of a new one every minute that would never
    finish loading. Anchored windows use minute granularity: re-read reset times jitter by seconds.
    """
    head = ("oauth-card", account_id) + ((scope,) if scope else ())
    if rolling_seconds:
        return head + ("rolling", int(rolling_seconds))
    return head + (int(since // 60),)


def stats_view(raw: dict | None) -> dict | None:
    if not isinstance(raw, dict):
        return None
    number = lambda key: int(raw.get(key) or 0)
    prompt = number("input") + number("cache_creation") + number("cache_read")
    return {
        "total": number("total"),
        "success_count": number("success_count"),
        "error_count": number("error_count"),
        "input_tokens": number("input"),
        "output_tokens": number("output"),
        "cache_creation_tokens": number("cache_creation"),
        "cache_read_tokens": number("cache_read"),
        "prompt_tokens": prompt,
        "cache_read_ratio": (number("cache_read") / prompt) if prompt > 0 else None,
        "average_tokens_per_second": raw.get("avg_tps"),
        "maximum_tokens_per_second": raw.get("max_tps"),
        "minimum_tokens_per_second": raw.get("min_tps"),
        "cost_ticks": number("cost_ticks"),
        "actual_cost_ticks": number("actual_cost_ticks"),
        "estimated_cost_ticks": number("estimated_cost_ticks"),
        "actual_costed_success": number("actual_costed_success"),
        "costed_success": number("costed_success"),
        "unpriced_success": number("unpriced_success"),
    }


def project_window_quota(used_percent: Any, stats_7d: dict | None) -> dict | None:
    """Project one full 100% quota from a 7-day window's used percentage and matching local stats."""
    if not isinstance(stats_7d, dict):
        return None
    try:
        used = float(used_percent)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(used) or used <= 0 or used > 100:
        return None
    tokens = int(stats_7d.get("prompt_tokens") or 0) + int(stats_7d.get("output_tokens") or 0)
    if tokens <= 0:
        return None
    denominator = Decimal(str(used))
    project = lambda value: int((Decimal(value) * 100 / denominator).to_integral_value(rounding=ROUND_HALF_UP))
    cost_ticks = int(stats_7d.get("cost_ticks") or 0)
    costed = cost_ticks > 0 or int(stats_7d.get("costed_success") or 0) > 0
    return {"tokens": project(tokens), "cost_ticks": project(cost_ticks) if costed else None}


def weekly_projection(
    provider: str,
    row: dict | None,
    stats_7d: dict | None,
    *,
    sections: tuple | list = (),
    windows: dict | None = None,
) -> dict | None:
    """TG ``_weekly_quota_projection``: one full weekly quota from this week's usage."""
    if provider == "antigravity":
        best_rank: tuple[float, int] | None = None
        best_projection: dict | None = None
        if sections and isinstance(windows, dict):
            for sec in sections:
                if not isinstance(sec, dict):
                    continue
                sec_id = str(sec.get("id") or "")
                if not sec_id.startswith("antigravityGroup"):
                    continue
                for entry in sec.get("items") or []:
                    if not isinstance(entry, dict) or entry.get("label") != "7 天":
                        continue
                    wstats = (windows.get(f"{sec_id}:7 天") or {}).get("stats")
                    projected = project_window_quota(entry.get("used_percent"), wstats)
                    if projected is None:
                        continue
                    rank = (float(entry.get("used_percent") or 0.0), int(projected["tokens"]))
                    if best_rank is None or rank > best_rank:
                        best_rank = rank
                        best_projection = projected
        if best_projection is not None:
            return best_projection
        if isinstance(row, dict) and stats_7d:
            return project_window_quota(row.get("seven_day_util"), stats_7d)
        return None
    if provider not in {"claude", "openai", "xai", "zhipu"} or not isinstance(row, dict) or not stats_7d:
        return None
    return project_window_quota(row.get("seven_day_util"), stats_7d)


_WINDOW_LABELS = {"5 小时": "fiveHour", "7 天": "sevenDay", "Fable 7 天": "fable"}
_AG_WINDOW_SECONDS = {"5 小时": 5 * 3600, "7 天": 7 * 86400, "每日": 86400, "每月": 30 * 86400}


def _antigravity_group_models(account: dict, group_title: str, all_titles: list[str]) -> tuple[str, ...]:
    """Return the exact wire model IDs belonging to an Antigravity quota group."""
    configured = [str(m).strip() for m in account.get("models") or [] if str(m).strip()]
    catalog_ids = [
        str(r.get("id") or "").strip()
        for r in ((account.get("account_model_catalog") or {}).get("models") or [])
        if isinstance(r, dict) and str(r.get("id") or "").strip()
    ]
    universe = sorted(set(configured) | set(catalog_ids))
    title_low = str(group_title or "").strip().lower()
    has_separate_argon = any("argon" in str(t).lower() for t in all_titles)
    if "argon" in title_low:
        matched = [m for m in universe if "argon" in m.lower()]
        for bare in ("gemini-4-argon", "gemini-4-argon-low", "gemini-4-argon-medium", "gemini-4-argon-high"):
            if bare not in matched:
                matched.append(bare)
        return tuple(matched)
    if "claude" in title_low or "gpt" in title_low or "3p" in title_low:
        return tuple(m for m in universe if "claude" in m.lower() or "gpt" in m.lower())
    if "gemini" in title_low:
        matched = [
            m for m in universe
            if "gemini" in m.lower() and (not has_separate_argon or "argon" not in m.lower())
        ]
        if not has_separate_argon:
            if any("argon" in m.lower() for m in matched):
                for bare in ("gemini-4-argon", "gemini-4-argon-low", "gemini-4-argon-medium", "gemini-4-argon-high"):
                    if bare not in matched:
                        matched.append(bare)
            elif "gemini-4-argon" not in matched:
                matched.append("gemini-4-argon")
        if any("carbon" in m.lower() for m in matched):
            for bare in ("gemini-4-carbon", "gemini-4-carbon-low", "gemini-4-carbon-medium", "gemini-4-carbon-high"):
                if bare not in matched:
                    matched.append(bare)
        return tuple(matched)
    return ()


def _with_window_local(sections, windows: dict) -> tuple:
    """TG prints the local Parrot usage under each 5h / 7d bar: attach it as ``local``."""
    out = []
    for section in sections:
        sec_id = str(section.get("id") or "")
        if sec_id == "windows":
            items = []
            for entry in section["items"]:
                window = windows.get(_WINDOW_LABELS.get(entry.get("label"), ""))
                items.append({**entry, "local": window.get("stats") if window else None})
            out.append({**section, "items": items})
        elif sec_id.startswith("antigravityGroup"):
            items = []
            for entry in section["items"]:
                wkey = f"{sec_id}:{entry.get('label')}"
                window = windows.get(wkey)
                items.append({**entry, "local": window.get("stats") if window else None})
            out.append({**section, "items": items})
        else:
            out.append(section)
    return tuple(out)


def runtime_errors(provider: str, account_id: str, account: dict, entries: list, backend) -> list[dict]:
    """TG 冷却中的模型 / 配额暂停 / 供应商限制, with kind, pool and error count."""
    key = f"oauth:{account_id}"
    selected = {str(model) for model in account.get("models") or []}
    disabled = set(backend.cursor_disabled_models(account)) if provider == "cursor" else set()
    out = []
    for entry in entries:
        if not isinstance(entry, dict) or entry.get("channel_key") != key:
            continue
        message = entry.get("last_error_message")
        kind, pool = "fault", None
        rule_id, rule_name, category = None, None, None
        if entry.get("model") == ACCOUNT_SCOPE:
            info = describe_account_pause(provider, entry) or {}
            kind = str(info.get("kind") or "accountPause")
            rule_id = info.get("rule_id")
            rule_name = info.get("rule_name")
            category = info.get("category")
        elif provider == "cursor" and quota_errors.is_cursor_pool_quota_message(message):
            kind = "quotaPause"
            try:
                pool = (json.loads(message).get("error") or {}).get("pool")
            except (TypeError, ValueError, AttributeError):
                pool = None
            pool = pool if pool in ("cursor_models", "other_models") else "unknown"
            if entry.get("model") not in selected or entry.get("model") in disabled:
                kind = "quotaPauseHidden"  # TG omits hidden/disabled models from the group
        out.append({"model": entry.get("model"), "kind": kind, "pool": pool,
                    "error_count": int(entry.get("error_count") or 0),
                    "rule_id": rule_id, "rule_name": rule_name, "category": category})
    return out


class OAuthAccountCardMixin:
    """Adds ``card`` to summaries (list page items and the detail's account)."""

    def _with_cards(self, summaries, context=None, *, blocking: bool = False, cooldowns=None):
        from src.management_auth import AuthMethod
        if context is not None and context.actor.auth_method is AuthMethod.TELEGRAM_ADMIN:
            return list(summaries)  # Telegram renders from its own caches
        if cooldowns is None:
            try:
                cooldowns = list(self.backend.cooldown_entries())
            except Exception:
                cooldowns = []
        entries = {}
        for entry in cooldowns:
            if isinstance(entry, dict):
                entries.setdefault(entry.get("channel_key"), []).append(entry)
        out = []
        for summary in summaries:
            account = self.backend.get_account_exact(summary.account_id)
            key = f"oauth:{summary.account_id}"
            restrictions, card = summary.restrictions, None
            if account is not None:
                try:
                    restrictions = self._display_restrictions(summary, account, key, entries.get(key, ()))
                except Exception:
                    pass  # Keep the account gates even when catalogue/config reads fail.
                try:
                    card = self._account_card(summary.account_id, summary.provider.value, account, cooldowns,
                                              blocking=blocking)
                except Exception:
                    pass  # presentation only; never fail the list
            out.append(replace(summary, card=card, restrictions=restrictions))
        return out

    def _display_restrictions(self, summary, account, key, entries):
        from src.model_registry import runtime as model_registry

        provider = summary.provider.value
        facts = [pause_display.account_restriction(provider, account)]
        selection = self.backend.account_model_selection(account)
        models = set(selection.get("models") or ()) | set(selection.get("hidden_models") or ())
        models -= set(selection.get("disabled_models") or ())
        now_ms = self.backend.now_ms()
        for model, entry in pause_display.exact_entries(provider, entries).items():
            if model != ACCOUNT_SCOPE and (model not in models or not model_state.is_global_enabled(
                    model_registry.model_of(key, model) or model, source_key=key)):
                continue
            facts.append(pause_display.runtime_restriction(provider, entry, now_ms=now_ms))
        return pause_display.summarize(fact for fact in facts if fact)

    def warm_card_stats(self) -> None:
        """Compute every account's list-card statistics once, off the request path."""
        try:
            cooldowns = list(self.backend.cooldown_entries())
        except Exception:
            cooldowns = []
        for account in self.backend.list_accounts():
            try:
                account_id = self.backend.account_id(account)
                provider = self.backend.provider_of(account)
                self._account_card(account_id, provider, account, cooldowns, blocking=True)
            except Exception:
                continue

    def _now_utc(self) -> datetime:
        clock = getattr(self, "_clock", None)
        try:
            value = clock() if clock is not None else None
        except Exception:
            value = None
        return value if isinstance(value, datetime) and value.tzinfo else datetime.now(timezone.utc)

    def _local_stats(self, account_id: str, since: float, blocking: bool = False, *,
                     rolling_seconds: int | None = None, models: tuple[str, ...] | None = None,
                     scope: str | None = None) -> tuple[dict | None, bool]:
        """``models`` limits the figure to those models (TG's Fable 7d line); ``scope`` names it in the key."""
        from src.management_control.stats_cache import STATS_CACHE, cached
        from .backend import OAuthBackend

        channel = f"oauth:{account_id}"
        if models is None:
            loader = lambda: self.backend.tokens_for_channel(channel, since) or {}
        else:
            loader = lambda: self.backend.tokens_for_channel_models(channel, list(models), since) or {}
        key = card_stats_key(account_id, since, rolling_seconds, scope)
        if type(self.backend) is OAuthBackend and blocking:
            value, loading = cached(key, loader), False  # single-account detail
        elif type(self.backend) is OAuthBackend:
            # Each figure costs a scan of the account's attempts; showing the last value (refreshed
            # in the background) beats an empty card whenever the page was not opened for a while.
            value, loading = STATS_CACHE.peek_or_refresh(key, loader, max_stale_seconds=CARD_STATS_MAX_STALE)
        else:
            value, loading = loader(), False
        return stats_view(value), loading

    def _fable_window(self, account_id: str, account: dict, row: dict, now_ts: float, blocking: bool) -> dict:
        """Local usage of the account's Fable models inside the Fable 7d window (TG ``fable-7d``)."""
        try:
            util, reset = self.backend.fable_display_from_quota_row(row)
            models = tuple(self.backend.claude_fable_models(account))
        except Exception:
            return {}
        if util is None:
            return {}
        seconds = 7 * 86400
        since = window_since(reset, seconds, now_ts)
        rolling = _rolling_window_seconds(util, since, seconds, now_ts)
        stats, loading = self._local_stats(account_id, since, blocking, rolling_seconds=rolling,
                                           models=models, scope="fable")
        return {"fable": {"since": datetime.fromtimestamp(since, timezone.utc), "stats": stats,
                          "stats_loading": loading}}

    def _antigravity_windows(self, account_id: str, account: dict, sections: tuple, now_ts: float, blocking: bool) -> dict:
        """Local usage per Antigravity quota group/window (Gemini, Claude/GPT, Gemini 4 Argon)."""
        group_sections = [s for s in sections if isinstance(s, dict) and str(s.get("id") or "").startswith("antigravityGroup")]
        if not group_sections:
            return {}
        all_titles = [str(s.get("title") or "") for s in group_sections]
        out: dict[str, dict] = {}
        for sec in group_sections:
            sec_id = str(sec.get("id") or "")
            models = _antigravity_group_models(account, str(sec.get("title") or ""), all_titles)
            if not models:
                continue
            for entry in sec.get("items") or []:
                if not isinstance(entry, dict):
                    continue
                label = str(entry.get("label") or "")
                seconds = _AG_WINDOW_SECONDS.get(label)
                if not seconds:
                    continue
                reset = entry.get("resets_at")
                since = window_since(reset, seconds, now_ts)
                rolling = _rolling_window_seconds(entry.get("used_percent"), since, seconds, now_ts)
                wkey = f"{sec_id}:{label}"
                try:
                    stats, loading = self._local_stats(
                        account_id, since, blocking, rolling_seconds=rolling,
                        models=models, scope=wkey,
                    )
                except Exception:
                    continue
                out[wkey] = {
                    "since": datetime.fromtimestamp(since, timezone.utc),
                    "stats": stats,
                    "stats_loading": loading,
                }
        return out

    def _plan_facts(self, provider: str, account: dict, row: dict) -> dict:
        raw = _raw(row)
        facts: dict[str, Any] = {}
        if provider == "openai":
            plan = openai_plan_label(account.get("plan_type"))
            email = str(account.get("email") or "")
            same = sum(1 for item in self.backend.list_accounts()
                       if self.backend.provider_of(item) == "openai" and str(item.get("email") or "") == email)
            name, wtype = str(account.get("workspace_name") or "").strip(), str(account.get("workspace_type") or "").strip()
            label = None
            if same > 1:
                label = (name if name and not (name.lower() == "personal" and "team" in f"{wtype} {account.get('plan_type') or ''}".lower())
                         else wtype or "workspace")
            summary = ((raw.get("openai") or {}).get("rate_limit_reset_credits")
                       or raw.get("rate_limit_reset_credits") or {})
            try:
                resets = int(summary.get("available_count")) if isinstance(summary, dict) else None
            except (TypeError, ValueError):
                resets = None
            facts.update(label=plan or None, workspace_label=label, reset_credit_count=resets,
                         expires_at=_time(account.get("subscription_expires_at")),
                         credits=self._openai_credit_facts(row))
        elif provider == "claude":
            cedar = raw.get("cedar_ember") if isinstance(raw.get("cedar_ember"), dict) else None
            resets = None
            if cedar is not None:
                if cedar.get("eligible") is True:
                    resets = sum(
                        g.get("resets_left", 0)
                        for g in (cedar.get("grants") or [])
                        if isinstance(g, dict) and not g.get("paused")
                        and type(g.get("resets_left")) is int and g.get("resets_left") > 0
                    )
                else:
                    resets = 0
            facts.update(label=self.backend.claude_plan_label(account) or None,
                         status=account.get("subscription_status") or None,
                         billing_type=account.get("billing_type") or None,
                         started_at=_time(account.get("subscription_created_at")),
                         reset_credit_count=resets)
        elif provider == "xai":
            xai = raw.get("xai") if isinstance(raw.get("xai"), dict) else {}
            labels = []
            for value in ((xai.get("user") or {}).get("subscription_tier"),
                          (xai.get("settings") or {}).get("subscription_tier_display")):
                text = xai_plan_label(value)
                if text and text not in labels:
                    labels.append(text)
            user = xai.get("user") if isinstance(xai.get("user"), dict) else {}
            settings = xai.get("settings") if isinstance(xai.get("settings"), dict) else {}
            blocked = bool(user.get("blocked") or user.get("user_blocked_reason") or user.get("team_blocked_reasons"))
            state = ("blocked" if blocked else "limited" if settings.get("allow_access") is False
                     else "ok" if settings.get("allow_access") is True or user.get("has_grok_code_access") is True else None)
            code = user.get("has_grok_code_access")
            facts.update(label=" / ".join(labels) or None, tier=" / ".join(labels) or None,
                         access={"state": state, "grok_code": code if isinstance(code, bool) else None}
                         if state or isinstance(code, bool) else None)
        elif provider == "cursor":
            records = ((account.get("cursor_model_catalog") or {}).get("models") or [])
            facts.update(label=str(account.get("plan_type") or "Cursor"),
                         variant_count=sum(len(item.get("legacy_slugs") or []) for item in records if isinstance(item, dict)))
        elif provider == "antigravity":
            from src.oauth import antigravity
            block = raw.get("antigravity") if isinstance(raw.get("antigravity"), dict) else {}
            tier = antigravity.credits_tier_label(block) or None
            facts.update(label=tier, tier=tier,
                         text_model_count=len([m for m in account.get("models") or [] if str(m).strip()]),
                         image_model_count=0)  # TG _antigravity_catalog_counts: images not counted
        elif provider == "zhipu":
            from src.model_state import state_snapshot
            selection = self.backend.account_model_selection(account)
            models = set(selection.get("models") or [])
            try:
                global_disabled = len(models & set(state_snapshot(self.backend.config_snapshot())["disabledModels"]))
            except Exception:
                global_disabled = None
            facts.update(label=("团队" if account.get("plan_scope") == "team" else "个人") + " Coding Plan",
                         global_disabled_model_count=global_disabled,
                         organization_id=account.get("organization_id") or None,
                         project_id=account.get("project_id") or None,
                         site=account.get("site") or None,
                         credential_mode="api_key" if account.get("credential_mode") == "api_key" else "oauth",
                         entitlement=account.get("entitlement") or None,
                         management_status=account.get("management_status") or None,
                         setup_incomplete=not (account.get("model_key") or account.get("project_key_id")))
        elif provider == "workbuddy":
            kind = account.get("workbuddy_account_type") or ""
            scope = {"personal": "个人", "pro": "个人 Pro", "ultimate": "企业版", "exclusive": "专享版",
                     "premise": "私有部署"}.get(kind) or ("类型未知" if kind else "企业" if account.get("enterprise_id") else "个人")
            facts.update(label=scope, region="cn" if account.get("realm") == "cn" else "global",
                         account_type=kind or None)
        elif provider == "qoder":
            facts.update(auth_method="pat" if account.get("qoder_auth_method") == "pat" else "device",
                         device_chat=bool(account.get("qoder_device_chat")), region=account.get("realm") or None)
        return facts

    def _openai_credit_facts(self, row: dict) -> dict | None:
        """TG ``_format_openai_credits`` observation facts (observedAt / source / stale)."""
        codex = (_raw(row).get("openai") or {})
        credits = codex.get("credits") if isinstance(codex.get("credits"), dict) else {}
        if not credits:
            return None
        key = ("unlimited" if credits.get("unlimited") is True
               else "balance" if credits.get("balance") not in (None, "", 0, "0") else "has_credits")
        observed = int((codex.get("credits_observed_at") or {}).get(key) or 0)
        failed = int((row or {}).get("codex_usage_failed_at") or 0)
        source = (codex.get("credits_sources") or {}).get(key)
        return {"observed_at": _time(observed) if observed else None,
                "source": ("official_usage" if source == "wham_usage" else "response_sample") if source else None,
                "stale": failed > 0 and failed >= observed}

    def _cooldown_facts(self, provider: str, account_id: str, account: dict, cooldowns: list) -> dict:
        key = f"oauth:{account_id}"
        entries = [e for e in cooldowns if isinstance(e, dict) and e.get("channel_key") == key]
        account_entry = next((e for e in entries if e.get("model") == ACCOUNT_SCOPE), None)
        pause_info = describe_account_pause(provider, account_entry) if account_entry else None
        paused = account_entry is not None
        restricted = bool(pause_info and pause_info.get("kind") == "accountRestriction")
        pause_until = (_time(account_entry.get("cooldown_until"))
                       if account_entry and account_entry.get("cooldown_until") not in (None, -1) else None)
        entries = [e for e in entries if e.get("model") != ACCOUNT_SCOPE]
        quota_paused = 0
        if provider == "cursor":
            selected = {str(model) for model in account.get("models") or []}
            disabled = set(self.backend.cursor_disabled_models(account))
            faults = []
            for entry in entries:
                if quota_errors.is_cursor_pool_quota_message(entry.get("last_error_message")):
                    if entry.get("model") in selected and entry.get("model") not in disabled:
                        quota_paused += 1
                    continue
                faults.append(entry)
            entries = faults
        permanent = sum(1 for e in entries if e.get("cooldown_until") == -1)
        return {
            "account_paused": paused,
            "account_restricted": restricted,
            "account_pause_rule_name": pause_info.get("rule_name") if pause_info and not restricted else None,
            "account_pause_until": pause_until if paused else None,
            "account_pause_category": pause_info.get("category") if pause_info and not restricted else None,
            "quota_paused_models": quota_paused,
            "permanent_models": permanent,
            "cooling_models": len(entries) - permanent,
        }

    def _account_card(self, account_id: str, provider: str, account: dict, cooldowns: list, *,
                      light: bool = False, blocking: bool = False) -> dict:
        """``light`` skips local statistics (used per source on the model detail)."""
        row = self.backend.quota_load(account_id) or {}
        reason = account.get("disabled_reason")
        status = ("userDisabled" if reason == "user" else "quotaDisabled" if reason == "quota"
                  else "authFailed" if reason == "auth_error" else None)
        cooldown = self._cooldown_facts(provider, account_id, account, cooldowns)
        if status is None and cooldown["account_restricted"]:
            status = "providerRestricted"
        elif status is None and cooldown["account_paused"]:
            status = "accountPaused"
        snapshot = (self.backend.workbuddy_snapshot(account_id) if provider == "workbuddy"
                    else self.backend.qoder_snapshot(account_id) if provider == "qoder" else None)
        zhipu = self.backend.zhipu_snapshot(account_id) if provider == "zhipu" else None
        sections = build_usage_sections(provider, row, self.backend, zhipu_snapshot=zhipu, provider_snapshot=snapshot)
        if light:
            return {"status_tag": status, "plan": self._plan_facts(provider, account, row),
                    "usage_sections": sections, "usage_fetched_at": _time(row.get("fetched_at")),
                    "cooldown": cooldown}
        now = self._now_utc()
        period = local_period(provider, account, row, now)
        period_stats, loading = self._local_stats(account_id, period["since"], blocking)
        now_ts = now.timestamp()
        windows = {}
        if provider in {"claude", "openai", "zhipu", "xai"}:
            from src.oauth.openai import is_bogus_zero_min_openai_5h
            for name, util_key, reset_key, seconds in (("fiveHour", "five_hour_util", "five_hour_reset", 5 * 3600),
                                                       ("sevenDay", "seven_day_util", "seven_day_reset", 7 * 86400)):
                if row.get(util_key) is None or (provider == "xai" and name == "fiveHour"):
                    continue
                if provider == "openai" and name == "fiveHour" and is_bogus_zero_min_openai_5h(row):
                    continue
                since = window_since(row.get(reset_key), seconds, now_ts)
                rolling = _rolling_window_seconds(row.get(util_key), since, seconds, now_ts)
                stats, window_loading = self._local_stats(account_id, since, blocking, rolling_seconds=rolling)
                windows[name] = {"since": datetime.fromtimestamp(since, timezone.utc), "stats": stats,
                                 "stats_loading": window_loading}
        if provider == "claude":
            windows.update(self._fable_window(account_id, account, row, now_ts, blocking))
        if provider == "antigravity":
            windows.update(self._antigravity_windows(account_id, account, sections, now_ts, blocking))
        projection = weekly_projection(
            provider, row, (windows.get("sevenDay") or {}).get("stats"),
            sections=sections, windows=windows,
        )
        sections = _with_window_local(sections, windows)
        return {
            "status_tag": status,
            "plan": self._plan_facts(provider, account, row),
            "usage_sections": sections,
            "usage_fetched_at": _time(row.get("fetched_at")),
            "local_period": {
                "source": period["source"], "label": period["label"], "money_label": period["money_label"],
                "since": datetime.fromtimestamp(period["since"], timezone.utc),
                "stats": period_stats, "stats_loading": loading,
            },
            "window_stats": windows,
            "weekly_projection": projection,
            "cooldown": cooldown,
        }


    def _enrich_detail(self, detail, account: dict):
        """Round 3: detail = the TG detail facts (plan, honest-period stats,
        window local usage, weekly projection, typed runtime errors)."""
        from .models import OAuthLocalStats
        card = detail.account.card or {}
        period = card.get("local_period") or {}
        stats = period.get("stats")
        local = detail.local_stats
        if stats:
            from src.model_pricing import TICKS_PER_USD
            local = OAuthLocalStats(
                request_count=stats["total"], input_tokens=stats["input_tokens"], output_tokens=stats["output_tokens"],
                cost_usd=stats["cost_ticks"] / TICKS_PER_USD if stats["costed_success"] else None,
                details={**stats, "period_label": period.get("label"), "period_source": period.get("source"),
                         "money_label": period.get("money_label"), "since": period.get("since")},
            )
        return replace(
            detail, local_stats=local,
            usage_sections=card.get("usage_sections", detail.usage_sections),
            plan=card.get("plan"), weekly_projection=card.get("weekly_projection"),
            window_stats=card.get("window_stats"), last_refresh_at=_time(account.get("last_refresh")),
        )
