"""渠道管理菜单（沿用 openai-proxy 的风格：健康图标 + 详情排版）。

callback_data 前缀：`ch:...`（渠道）；`chw:...`（添加向导）；`ch:mdl:...`（编辑模型）

状态机 action（添加向导）：
  - `ch_wiz_name`     步骤 1/5：输入名称
  - `ch_wiz_url`      步骤 2/5：输入 Base URL
  - `ch_wiz_protocol` 步骤 3/5：选择上游协议（按钮）
  - `ch_wiz_key`      步骤 4/5：输入 API Key
  - `ch_wiz_models`   步骤 5/5：输入模型列表（支持 `real:alias, ...`）
  - `ch_wiz_test`     最后：测试面板（所有协议统一走 probe）

状态机 action（编辑）：
  - `ch_edit_name:<short>`
  - `ch_edit_url:<short>`
  - `ch_edit_key:<short>`
  - `ch_edit_models:<short>`
  - `ch_edit_discovery` / `ch_edit_model_select` / `ch_edit_models`（编辑模型发现/多选/手填）
"""

from __future__ import annotations

import asyncio
import math
import threading
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Optional

from ...management_auth import AuthMethod, ManagementPrincipal
from ...management_control import ManagementContext, ManagementError
from ...management_control.channels import (
    ChannelCompatibility,
    ChannelControl,
    ChannelHealth,
    ChannelCreateCommand,
    ChannelListQuery,
    ChannelModel,
    ChannelProtocol,
    ChannelUpdateCommand,
    CompatibilityFeature,
    CompatibilityMode,
    DraftProbeCommand,
    ProbeResult,
)
from ...management_control.channels import service as _channel_service
from .. import menu_cache, states, ui
from . import main as main_menu
from .sort_primitives import (
    move_bottom as _move_bottom,
    move_down as _move_down,
    move_top as _move_top,
    move_up as _move_up,
    split_number_rows as _split_number_rows,
)


# 渠道协议取值与纯文本标签；消息正文和按钮图标由下方 helper 统一生成。
PROTOCOL_CHOICES: list[tuple[str, str]] = [
    ("anthropic", "Anthropic (/v1/messages)"),
    ("openai-chat", "OpenAI、Grok、Cursor、Antigravity Chat (/v1/chat/completions)"),
    ("openai-responses", "OpenAI、Grok、Cursor、Antigravity Responses (/v1/responses)"),
    ("gemini", "Gemini Native (:generateContent)"),
]

_PROTOCOL_LABEL = {p: label for p, label in PROTOCOL_CHOICES}
FORCE_MODE = "force"
_CONTROL = ChannelControl()
# Frozen TG harness compatibility; production paths below still call only _CONTROL.
provider_usage = _channel_service.provider_usage
probe = _channel_service.probe
_TG_PRINCIPAL = ManagementPrincipal.administrator(
    subject_id="telegram:channel-menu",
    auth_method=AuthMethod.TELEGRAM_ADMIN,
)


def _ctx(chat_id: int = 0) -> ManagementContext:
    return ManagementContext(
        request_id=f"telegram:channel:{chat_id}",
        actor=_TG_PRINCIPAL,
    )


def _all_channels(chat_id: int = 0):
    return list(_CONTROL.list_all(_ctx(chat_id)))


def _get_channel(name: str | None, chat_id: int = 0):
    if not name:
        return None
    try:
        return _CONTROL.get_channel(_ctx(chat_id), f"api:{name}")
    except ManagementError:
        return None


def _normalized_mode(value: Any) -> str:
    raw = str(value or "auto").strip().lower()
    return raw if raw in {"auto", "force"} else "auto"


def _normalized_models(value: Any) -> list[str]:
    if not isinstance(value, (list, tuple, set)):
        return []
    return list(dict.fromkeys(str(item or "").strip() for item in value if str(item or "").strip()))


def _usage_raw(ch) -> dict:
    view = getattr(ch, "provider_usage", None)
    if view is None:  # Compatibility for formatter tests that pass a domain-shaped stub.
        view = _CONTROL._usage(ch)
    return {
        "status": view.status,
        "snapshot": view.snapshot,
        "source": view.source,
        "fetched_at": view.fetched_at,
        "stale": view.stale,
        "partial": view.partial,
        "unsupported": not view.supported,
        "error": view.error,
        "error_at": view.error_at,
    }


def _control_update(name: str, patch: dict, chat_id: int = 0):
    kwargs: dict[str, Any] = {}
    direct = {
        "name": "name", "baseUrl": "base_url", "apiKey": "api_key",
        "maxConcurrent": "max_concurrent", "cc_mimicry": "cc_mimicry",
        "omitTemperature": "omit_temperature", "omitThinking": "omit_thinking",
        "enabled": "enabled", "apiPath": "api_path", "providerId": "provider_id",
        "providerPresetId": "provider_preset_id",
    }
    for key, target in direct.items():
        if key in patch:
            kwargs[target] = patch[key]
    if "protocol" in patch:
        kwargs["protocol"] = ChannelProtocol(patch["protocol"])
    if "models" in patch:
        kwargs["models"] = tuple(
            ChannelModel(real=str(item.get("real") or ""), alias=str(item.get("alias") or item.get("real") or ""))
            for item in patch["models"]
        )
    compatibility_keys = {
        "context1mMode", "context1mModels", "fastMode", "fastModels",
    }
    if compatibility_keys.intersection(patch):
        current = _CONTROL.get_channel(_ctx(chat_id), f"api:{name}").compatibility
        kwargs["compatibility"] = ChannelCompatibility(
            context_1m=CompatibilityFeature(
                mode=CompatibilityMode(patch.get("context1mMode", current.context_1m.mode)),
                models=tuple(patch.get("context1mModels", current.context_1m.models)),
            ),
            fast=CompatibilityFeature(
                mode=CompatibilityMode(patch.get("fastMode", current.fast.mode)),
                models=tuple(patch.get("fastModels", current.fast.models)),
            ),
        )
    try:
        return _CONTROL.update_channel(
            _ctx(chat_id),
            f"api:{name}",
            ChannelUpdateCommand(**kwargs),
            telegram_compatibility=True,
        )
    except ManagementError as exc:
        if exc.code.value == "RESOURCE_NOT_FOUND":
            raise KeyError(f"channel not found: {name}") from exc
        raise


def _parse_models_for_tg(raw: str) -> list[dict[str, str]]:
    return [dict(model) for model in _CONTROL.parse_models_input(raw)]


def _parse_url_for_tg(raw: str) -> tuple[str, str | None, str | None]:
    parsed = _CONTROL.parse_url(raw)
    protocol = parsed.detected_protocol.value if parsed.detected_protocol else None
    return parsed.base_url, parsed.api_path, protocol


def _create_command(data: dict, results: dict | None = None) -> ChannelCreateCommand:
    protocol = ChannelProtocol(data.get("protocol") or "anthropic")
    probes = {
        model: ProbeResult(bool(value[0]), int(value[1]), value[2], False, False)
        for model, value in (results or {}).items()
    }
    return ChannelCreateCommand(
        name=data["name"], base_url=data["baseUrl"], api_path=data.get("apiPath"),
        api_key=data["apiKey"], protocol=protocol,
        models=tuple(ChannelModel(real=item["real"], alias=item["alias"]) for item in data["models"]),
        cc_mimicry=bool(data.get("cc_mimicry", protocol is ChannelProtocol.ANTHROPIC)),
        provider_id=data.get("providerId"), provider_preset_id=data.get("providerPresetId"),
        enabled=True, initial_probe_results=probes,
    )
_PROTOCOL_FAMILY = {
    "anthropic": "anthropic",
    "openai-chat": "openai",
    "openai-responses": "openai",
    "gemini": "openai",
}


def _protocol_body_label(protocol: str) -> str:
    family = _PROTOCOL_FAMILY.get(protocol)
    if protocol == "openai-chat":
        return f"{ui.family_tag(family)} Chat (/v1/chat/completions)"
    if protocol == "openai-responses":
        return f"{ui.family_tag(family)} Responses (/v1/responses)"
    if protocol == "gemini":
        return "✨ Gemini Native (:generateContent)"
    if protocol == "anthropic":
        return f"{ui.family_tag(family)} (/v1/messages)"
    return ui.escape_html(_PROTOCOL_LABEL.get(protocol, protocol))


def _provider_body_icon(provider: str | None) -> str:
    """Rich brand icon only when providerId has an explicit configured mapping."""
    return (
        ui.provider_custom_emoji_html(provider)
        if provider and ui.provider_custom_emoji_id(provider) else ""
    )


def _protocol_compact_label(protocol: str) -> str:
    """排序等紧凑列表用：短名即可，不带品牌图标、不展开家族、不带路径。"""
    if protocol == "openai-chat":
        return "Chat"
    if protocol == "openai-responses":
        return "Responses"
    if protocol == "gemini":
        return "Gemini"
    if protocol == "anthropic":
        return "Anthropic"
    return ui.escape_html(protocol)


def _protocol_button(protocol: str, callback_data: str, *, prefix: str = "") -> dict:
    if protocol == "gemini":
        return ui.provider_button(
            prefix + "Gemini Native (:generateContent)",
            callback_data,
            "gemini",
        )
    family = _PROTOCOL_FAMILY.get(protocol, "")
    suffix = (
        " Chat (/v1/chat/completions)" if protocol == "openai-chat"
        else " Responses (/v1/responses)" if protocol == "openai-responses"
        else " (/v1/messages)" if protocol == "anthropic"
        else ""
    )
    if prefix:
        provider = "claude" if family == "anthropic" else "openai" if family else None
        return ui.provider_button(
            prefix + ui.family_label(family) + suffix,
            callback_data,
            provider,
        )
    return ui.family_button(family, callback_data, suffix=suffix)


def _protocol_of(ch) -> str:
    value = getattr(ch, "protocol", "anthropic")
    return value.value if isinstance(value, ChannelProtocol) else str(value)


_COMPAT_FEATURES = {
    "1m": {
        "mode_attr": "context_1m_mode",
        "models_attr": "context_1m_models",
        "mode_key": "context1mMode",
        "models_key": "context1mModels",
        "title": "🧠 1M 上下文标志",
    },
    "fast": {
        "mode_attr": "fast_mode",
        "models_attr": "fast_models",
        "mode_key": "fastMode",
        "models_key": "fastModels",
        "title": "⚡ Fast 模式",
    },
}


def _compat_feature_values(ch, feature: str) -> tuple[str, list[str]]:
    spec = _COMPAT_FEATURES[feature]
    return (
        _normalized_mode(getattr(ch, spec["mode_attr"], "auto")),
        _normalized_models(getattr(ch, spec["models_attr"], [])),
    )


def _compat_feature_status(ch, feature: str) -> str:
    mode, models = _compat_feature_values(ch, feature)
    if mode != FORCE_MODE:
        return "自动（透传）"
    if not models:
        return "强制 · 全部模型"
    return f"强制 · {len(models)} 个模型"


def _month_start_ts() -> float:
    return menu_cache.month_start_ts()


# ─── 异步同步桥 ──────────────────────────────────────────────────

def _run_sync(coro):
    """在当前线程内阻塞跑 async；返回结果或异常对象。

    用在不需要异步并发的辅助路径（如 OAuth refresh 内部）。
    长时间阻塞的任务（比如 probe）请用 _spawn_async_task。
    """
    try:
        return asyncio.run(coro)
    except Exception as exc:
        return exc


# 测试可以把 _SYNC_SPAWN 设为 True，让 _spawn_async_task 改为同步执行（便于断言）
_SYNC_SPAWN = False


_AUTO_DELETE_OK_AFTER_SECONDS = 8       # 测试成功：消息 8 秒后删，留点时间让用户瞥一眼
_AUTO_DELETE_FAIL_AFTER_SECONDS = 30    # 测试失败：30 秒后删，让用户看完错误原因


async def _schedule_delete_after(chat_id: int, message_id: int,
                                 delay: float = _AUTO_DELETE_OK_AFTER_SECONDS) -> None:
    """延迟 delay 秒后删除一条消息（清理测试进度消息用）。

    删除失败（消息已被用户删 / 超过 TG 48h 限制）静默忽略。
    """
    await asyncio.sleep(delay)
    try:
        ui.delete_message(chat_id, message_id)
    except Exception:
        pass


def _delete_delay(ok: bool) -> float:
    return _AUTO_DELETE_OK_AFTER_SECONDS if ok else _AUTO_DELETE_FAIL_AFTER_SECONDS


async def _finalize_and_delete(chat_id: int, message_id: int,
                               final_text: str, ok: bool) -> None:
    """测试结束后：追加"将自动删除"提示 → 延迟 → 删除。

    追加一行斜体说明让用户知道这条消息会自动消失，而不是"留在那里碍事"。
    """
    delay = _delete_delay(ok)
    reminder = f"\n\n<i>⏱ 本消息将在 {int(delay)} 秒后自动删除</i>"
    try:
        ui.edit(chat_id, message_id, final_text + reminder)
    except Exception:
        pass
    await _schedule_delete_after(chat_id, message_id, delay=delay)


def _spawn_async_task(coro_factory, name: str = "tg-task") -> None:
    """把一个 async 任务丢到独立 daemon 线程执行，不阻塞 polling 主循环。

    coro_factory 是返回 coroutine 的零参函数（不能直接传 coroutine，
    因为它会在新线程里被 asyncio.run 消费）。

    用例：probe 模型测试，最长 60s，期间不应让 TG bot 失去响应。

    测试场景：把 channel_menu._SYNC_SPAWN = True 让任务在当前线程内同步跑完，
    便于直接断言后续状态。
    """
    if _SYNC_SPAWN:
        try:
            asyncio.run(coro_factory())
        except Exception:
            import traceback
            traceback.print_exc()
        return
    def _runner():
        try:
            asyncio.run(coro_factory())
        except Exception:
            import traceback
            traceback.print_exc()
    t = threading.Thread(target=_runner, daemon=True, name=name)
    t.start()


# ─── 健康图标（风格同 openai-proxy） ─────────────────────────────

def _channel_health(ch) -> tuple[str, str]:
    """返回 (icon, short_status_text)。"""
    if not hasattr(ch, "health"):
        ch = _CONTROL.get_channel(_ctx(), getattr(ch, "key", ""))
    health = ch.health
    if health is ChannelHealth.DISABLED:
        return "⬛", "已禁用"
    if health is ChannelHealth.PERMANENT_COOLDOWN:
        return "🔴", f"永久冷却 ({ch.permanent_cooldown_count}模型)"
    if health is ChannelHealth.QUOTA_COOLDOWN:
        return "🟠", f"配额冷却 ({ch.cooldown_count}模型)"
    if health is ChannelHealth.COOLDOWN:
        return "🟠", f"冷却中 ({ch.cooldown_count}模型)"
    worst = ch.recent_success_rate
    if worst is None:
        return "⚪", "暂无数据"
    if worst >= 80:
        return "🟢", f"近期 {worst:.0f}%"
    if worst >= 50:
        return "🟡", f"近期 {worst:.0f}%"
    return "🔴", f"近期 {worst:.0f}%"


def _channel_monthly_lines(
    ch: Any, stats: dict | None, *, stats_loading: bool = False,
) -> list[str]:
    """渠道列表中的 OAuth 风格本地月度统计块；所有指标使用同一月度口径。"""
    lines = [f"🏷️ 模型：<code>{len(ch.models)}</code> 个"]
    if stats_loading and stats is None:
        lines.append("💎 Parrot 月度：<i>统计初始化中</i>")
        return lines
    if not isinstance(stats, dict) or int(stats.get("total") or 0) <= 0:
        lines.append("💎 Parrot 月度：<i>暂无调用</i>")
        return lines

    total = int(stats.get("total") or 0)
    success = int(stats.get("success_count") or 0)
    errors = int(stats.get("error_count") or 0)
    prompt = ui.prompt_total(
        stats.get("input"), stats.get("cache_creation"), stats.get("cache_read"),
    )
    monthly = f"💎 Parrot 月度：↑ {ui.fmt_tokens(prompt)} · ↓ {ui.fmt_tokens(stats.get('output'))}"
    if (stats.get("cache_read") or 0) > 0:
        monthly += f" · {ui.fmt_cache_phrase(stats.get('cache_read'), prompt)}"
    lines.append(monthly)

    rate = success / total * 100 if total > 0 else 0.0
    requests = f"📨 请求：{total:,} 次 · 成功率 {rate:.1f}%"
    if errors > 0:
        requests += f" · 失败 {errors:,} 次"
    lines.append(requests)

    if stats.get("avg_tps") is not None:
        tps = f"⚡ TPS：平均 {ui.fmt_tps(stats.get('avg_tps'))}"
        if stats.get("max_tps") is not None:
            tps += f" · 峰值 {ui.fmt_tps(stats.get('max_tps'))}"
        if stats.get("min_tps") is not None:
            tps += f" · 最低 {ui.fmt_tps(stats.get('min_tps'))}"
        lines.append(tps)

    lines.append(f"💵 费用：{ui.fmt_cost(stats, decimal_places=3)}")
    return lines


def _mask_key(key: str) -> str:
    if not key:
        return ""
    if len(key) <= 10:
        return key[0] + "***"
    return key[:6] + "***" + key[-4:]


_USAGE_BJT = timezone(timedelta(hours=8))


def _usage_dt(value: Any) -> datetime | None:
    if value in (None, "") or isinstance(value, bool):
        return None
    try:
        number = float(value)
        if abs(number) >= 100_000_000_000:
            return datetime.fromtimestamp(number / 1000, _USAGE_BJT)
    except (TypeError, ValueError, OverflowError, OSError):
        pass
    text = str(value).strip().replace(" UTC", "+00:00")
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=_USAGE_BJT)
        return dt.astimezone(_USAGE_BJT)
    except ValueError:
        return None


def _usage_time(ms: Any, *, detail: bool = False) -> str:
    dt = _usage_dt(ms)
    if not dt:
        return "未知"
    if dt.date() == datetime.now(_USAGE_BJT).date():
        return ("今天 " if detail else "") + dt.strftime("%H:%M")
    return dt.strftime("%m-%d %H:%M")


def _usage_updated(ms: Any) -> str:
    dt = _usage_dt(ms)
    return dt.strftime("%H:%M:%S") if dt else "未知"


def _usage_number(value: Any, *, compact: bool = False) -> str:
    try:
        n = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return ui.escape_html(str(value if value is not None else "?"))
    if compact and abs(n) >= 1000:
        return ui.escape_html(ui.fmt_tokens(float(n)))
    if n == n.to_integral_value():
        return f"{int(n):,}"
    return f"{n.normalize():f}"


def _usage_value(item: dict) -> str:
    value = _usage_number(item.get("value"))
    currency = ui.escape_html(str(item.get("currency") or ""))
    return f"{value} {currency}".strip()


def _usage_item(items: list[dict], item_id: str, *old_labels: str) -> dict | None:
    return next((x for x in items if x.get("id") == item_id), None) or next(
        (x for x in items if x.get("label") in old_labels), None)


def _window_pct(item: dict) -> float | None:
    pct = item.get("used_percent")
    if isinstance(pct, (int, float)): return float(pct)
    try:
        total, used = Decimal(str(item.get("total"))), Decimal(str(item.get("used")))
        return float(used / total * 100) if total else None
    except (InvalidOperation, TypeError, ValueError):
        return None


def _window_line(item: dict, *, detail: bool, icon: str = "📊") -> str:
    label = ui.escape_html(str(item.get("label") or "额度窗口"))
    pct = _window_pct(item)
    used, total = item.get("used"), item.get("total")
    if used is not None and total is not None and item.get("id") == "mcp_month":
        core = f"已用 <b>{_usage_number(used)} / {_usage_number(total)}</b>"
        if pct is not None:
            core += f"（{pct:g}%）{ui.quota_progress_html(pct)}"
    elif pct is not None:
        core = f"已用 <b>{pct:g}%</b>{ui.quota_progress_html(pct)}"
    elif used is not None and total is not None:
        core = f"已用 <b>{_usage_number(used)} / {_usage_number(total)}</b>"
    else:
        core = ui.escape_html(str(item.get("status") or "已获取"))
    reset = item.get("reset_at") or item.get("end_at")
    if reset:
        core += f" · 重置 <code>{_usage_time(reset, detail=detail)}</code>"
    return f"{icon} {label}：{core}"


def _status_text(status: str | None, *, has_snapshot: bool = False) -> str | None:
    if has_snapshot:
        return {"partial": "⚠️ 部分数据暂未获取",
                "stale_error": "⚠️ 最近一次更新失败，当前显示上次数据"}.get(status)
    return {"error": "⚠️ 上游用量获取失败"}.get(status)


def _usage_summary(ch) -> str | None:
    view = _usage_raw(ch)
    if view["unsupported"]:
        return None
    status, snap = view.get("status"), view.get("snapshot") or {}
    if not snap:
        return _status_text(status) or "上游用量尚未获取"
    source = snap.get("source") or view.get("source")
    if source == "zhipu-coding" and not snap.get("version"):
        return "上游额度暂无法展示"
    lines: list[str] = []
    if source == "zhipu-coding":
        windows = snap.get("windows") or []
        for item_id, old, icon in (("tokens_5h", "5 小时额度", "📊"), ("tokens_7d", "7 天额度", "📅"), ("mcp_month", "月 MCP 额度", "🛠")):
            item = _usage_item(windows, item_id, old)
            if item: lines.append(_window_line(item, detail=False, icon=icon))
    elif source == "openrouter":
        balances = snap.get("balances") or []
        remaining, limit = _usage_item(balances, "key_remaining", "Key 剩余额度"), _usage_item(balances, "key_limit", "Key 额度上限")
        if remaining:
            core = f"🔑 Key 剩余：<b>{_usage_value(remaining)}</b>"
            if limit: core += f" / {_usage_value(limit)}"
            lines.append(core)
        usage = []
        for item_id, label in (("usage_daily", "今日用量"), ("usage_weekly", "本周用量"), ("usage_monthly", "本月用量")):
            item = _usage_item(balances, item_id, label)
            if item: usage.append(f"{label.replace('用量', '')} {_usage_value(item)}")
        if usage: lines.append("📈 " + " · ".join(usage))
    elif snap.get("balances"):
        balances = snap.get("balances") or []
        primary = _usage_item(balances, "available", "可用余额") or _usage_item(balances, "total", "总余额") or balances[0]
        lines.append(f"💰 {ui.escape_html(str(primary.get('label') or '余额'))}：<b>{_usage_value(primary)}</b>")
        total = _usage_item(balances, "total", "总余额")
        if total and total is not primary: lines[0] += f" / 总额 {_usage_value(total)}"
    else:
        for item in (snap.get("windows") or [])[:2]:
            lines.append(_window_line(item, detail=False))
    warning = _status_text(status, has_snapshot=True)
    if warning: lines.insert(0, warning)
    return "\n".join(lines or ["📊 上游额度已获取"])


def _usage_detail_lines(ch) -> list[str]:
    view = _usage_raw(ch)
    if view["unsupported"]:
        return ["<b>☁️ 上游账户额度</b>", "当前 Provider/Preset 暂不支持只读查询。"]
    status, snap = view.get("status"), view.get("snapshot") or {}
    lines = ["<b>☁️ 上游账户额度</b>"]
    warning = _status_text(status, has_snapshot=True)
    if warning: lines.append(warning)
    if not snap:
        lines.append(_status_text(status) or "上游用量尚未获取")
        if view.get("error"): lines.append(f"错误：{ui.escape_html(str(view['error']))}")
        return lines
    source = snap.get("source") or view.get("source")
    if source == "zhipu-coding" and not snap.get("version"):
        lines.append("当前上游额度数据暂无法展示。")
    elif source == "zhipu-coding":
        windows = snap.get("windows") or []
        for item_id, old, icon in (("tokens_5h", "5 小时额度", "⏱"), ("tokens_7d", "7 天额度", "📅"), ("mcp_month", "月 MCP 额度", "🛠")):
            item = _usage_item(windows, item_id, old)
            if item:
                line = _window_line(item, detail=True, icon=icon)
                if item_id == "mcp_month" and " · 重置 " in line:
                    line = line.replace(" · 重置 ", "\n   重置 ")
                lines.append(line)
        counters = snap.get("counters") or []
        model_items = [x for x in counters if x.get("group") == "model"]
        if model_items:
            lines += ["", "<b>📈 近 24 小时模型用量</b>"]
            calls = _usage_item(model_items, "model_calls", "模型调用总数")
            tokens = _usage_item(model_items, "trend_tokens", "Token 用量合计")
            if calls: lines.append(f"模型调用：<code>{_usage_number(calls.get('value'))} 次</code>")
            if tokens: lines.append(f"Token 用量：<code>{_usage_number(tokens.get('value'), compact=True)}</code>")
            dist = [x for x in model_items if x.get("kind") == "distribution" or str(x.get("label", "")).startswith("模型 ·")][:8]
            denom = Decimal(str(dist[0].get("distribution_total"))) if dist and dist[0].get("distribution_total") is not None else sum((Decimal(str(x.get("value") or 0)) for x in dist), Decimal(0))
            if dist and denom:
                bits = [f"{ui.escape_html(str(x.get('label')).removeprefix('模型 · '))} {Decimal(str(x.get('value'))) / denom * 100:.1f}%" for x in dist]
                lines.append("模型分布：" + " · ".join(bits))
            if "model_scope_mismatch" in (snap.get("notices") or []):
                lines.append("<i>上游趋势总量与模型分项为不同统计口径，未直接相加。</i>")
        tool_items = [x for x in counters if x.get("group") == "tool"]
        if tool_items:
            lines += ["", "<b>🔧 近 24 小时工具调用</b>"]
            for item in tool_items[:9]:
                try:
                    if Decimal(str(item.get("value"))) == 0: continue
                except (InvalidOperation, ValueError):
                    continue
                lines.append(f"{ui.escape_html(str(item.get('label')))}：<code>{_usage_number(item.get('value'))} 次</code>")
    elif source == "openrouter":
        balances = snap.get("balances") or []
        remaining, limit = _usage_item(balances, "key_remaining", "Key 剩余额度"), _usage_item(balances, "key_limit", "Key 额度上限")
        if remaining: lines.append(f"🔑 Key 剩余额度：<code>{_usage_value(remaining)}</code>" + (f" / <code>{_usage_value(limit)}</code>" if limit else ""))
        for item_id, label in (("usage_daily", "今日用量"), ("usage_weekly", "本周用量"), ("usage_monthly", "本月用量"), ("usage_total", "累计用量"), ("byok_usage", "BYOK 用量")):
            item = _usage_item(balances, item_id, label)
            if item: lines.append(f"📈 {label}：<code>{_usage_value(item)}</code>")
    elif snap.get("balances"):
        for item in snap.get("balances") or []:
            lines.append(f"💰 {ui.escape_html(str(item.get('label') or '余额'))}：<code>{_usage_value(item)}</code>")
    else:
        for item in snap.get("windows") or []:
            lines.append(_window_line(item, detail=True))
    for notice in snap.get("notices") or []:
        if notice != "model_scope_mismatch" and not str(notice).startswith("额度重置:"):
            lines.append(f"<i>{ui.escape_html(str(notice))}</i>")
    if view.get("fetched_at"): lines += ["", f"<i>更新于 {_usage_updated(view['fetched_at'])}</i>"]
    if view.get("error"): lines.append(f"错误：{ui.escape_html(str(view['error']))}")
    return lines


def _schedule_usage(channels: list[Any], *, force: bool = False) -> None:
    for ch in channels:
        try:
            _CONTROL.schedule_provider_usage_hint(_ctx(), ch.id, force=force)
        except ManagementError:
            pass


# ─── 渠道列表 ─────────────────────────────────────────────────────

_PAGE_SIZE = 4


def _page_callback(page: int) -> str:
    try:
        page = int(page or 1)
    except Exception:
        page = 1
    return f"ch:page:{max(1, page)}"


def _parse_page_payload(payload: str, default_page: int = 1) -> int:
    if not payload:
        return max(1, int(default_page or 1))
    try:
        return max(1, int(payload))
    except Exception:
        return max(1, int(default_page or 1))


def _build_pagination_row(current: int, total_pages: int) -> list[dict]:
    current = max(1, min(int(current or 1), max(1, total_pages)))
    if total_pages <= 1:
        return []
    if total_pages <= 10:
        btns: list[dict] = []
        if current > 1:
            btns.append(ui.btn("⬅ 上一页", _page_callback(current - 1)))
        else:
            btns.append(ui.btn("◁ 上一页", "ch:page:noop"))
        btns.append(ui.btn(f"{current}/{total_pages}", "ch:page:noop"))
        if current < total_pages:
            btns.append(ui.btn("➡ 下一页", _page_callback(current + 1)))
        else:
            btns.append(ui.btn("下一页 ▷", "ch:page:noop"))
        return btns

    window = 2
    lo = max(1, current - window)
    hi = min(total_pages, current + window)
    if hi - lo < 4:
        if lo == 1:
            hi = min(total_pages, lo + 4)
        elif hi == total_pages:
            lo = max(1, hi - 4)

    btns: list[dict] = []
    if lo > 1:
        btns.append(ui.btn("1", _page_callback(1)))
        if lo > 2:
            btns.append(ui.btn("…", "ch:page:noop"))
    for p in range(lo, hi + 1):
        if p == current:
            btns.append(ui.btn(f"[{p}]", "ch:page:noop"))
        else:
            btns.append(ui.btn(str(p), _page_callback(p)))
    if hi < total_pages:
        if hi < total_pages - 1:
            btns.append(ui.btn("…", "ch:page:noop"))
        btns.append(ui.btn(str(total_pages), _page_callback(total_pages)))
    return btns


def _split_short_page(payload: str, default_page: int = 1) -> tuple[str, int]:
    raw = payload or ""
    if ":" not in raw:
        return raw, max(1, int(default_page or 1))
    short, _, page_s = raw.rpartition(":")
    try:
        page = int(page_s)
    except Exception:
        return raw, max(1, int(default_page or 1))
    if page < 1:
        page = default_page
    return short, max(1, int(page or 1))


def _callback_payload(short: str, page: int) -> str:
    try:
        page = int(page or 1)
    except Exception:
        page = 1
    return f"{short}:{max(1, page)}"


def _list_text_and_kb(page: int = 1, *, snapshot: dict | None = None,
                      stats_loading: bool = False) -> tuple[str, dict]:
    chans = _all_channels()
    total = len(chans)
    total_pages = max(1, math.ceil(total / _PAGE_SIZE)) if total else 1
    page = max(1, min(int(page or 1), total_pages))
    page_info = f" | 第 {page}/{total_pages} 页" if total_pages > 1 else ""

    lines = [f"📡 <b>渠道管理</b>", f"共 {total} 个{page_info}"]
    if total == 0:
        lines.append("\n暂无渠道，点「➕ 添加渠道」创建。")

    by_channel = (snapshot or {}).get("by_channel") or {}

    start = (page - 1) * _PAGE_SIZE
    end = start + _PAGE_SIZE
    page_chans = chans[start:end]

    rows: list[list[dict]] = []
    current: list[dict] = []
    for idx, ch in enumerate(page_chans, start=start + 1):
        icon, status = _channel_health(ch)
        provider = str(getattr(ch, "provider_id", None) or "")
        brand_icon = _provider_body_icon(provider)
        brand_prefix = f"{brand_icon} " if brand_icon else ""
        ch_stats = by_channel.get(ch.key)
        lines.append("")
        lines.append(f"{idx}. {brand_prefix}{icon} <b>{ui.escape_html(ch.display_name)}</b> — {ui.escape_html(status)}")
        local_lines = _channel_monthly_lines(
            ch, ch_stats, stats_loading=stats_loading,
        )
        lines.append("  " + local_lines[0])
        usage_line = _usage_summary(ch)
        if usage_line:
            lines.extend("  " + line for line in usage_line.splitlines())
        lines.extend("  " + line for line in local_lines[1:])
        short = ui.register_code(ch.display_name)
        current.append(ui.provider_button(
            f"{idx}. {icon} {ch.display_name}",
            f"ch:view:{_callback_payload(short, page)}",
            provider,
        ))
        if len(current) >= 2:
            rows.append(current)
            current = []
    if current:
        rows.append(current)

    pag_row = _build_pagination_row(page, total_pages)
    if total > 0:
        pag_row.append(ui.btn("↕ 排序", f"ch:sort:{page}"))
    if pag_row:
        rows.append(pag_row)

    rows.append([
        ui.btn("➕ 添加渠道", "chw:start"),
        ui.btn("🧹 清全部错误", f"ch:clear_errors_all:{page}"),
    ])
    rows.append([
        ui.btn("🔗 清全部亲和", f"ch:clear_affinity_all:{page}"),
        ui.btn("◀ 返回主菜单", "menu:main"),
    ])

    text = ui.truncate("\n".join(lines))
    return text, ui.inline_kb(rows)


def _render_cached_list(page: int) -> tuple[str, dict]:
    since = _month_start_ts()
    cached = menu_cache.PERIOD_STATS.peek(("period", int(since)))
    text, kb = _list_text_and_kb(
        page=page,
        snapshot=cached.value,
        stats_loading=cached.value is None,
    )
    return menu_cache.with_refreshing_notice(text, cached), kb


def _list_stats_ready(chat_id: int = 0) -> bool:
    if not _all_channels(chat_id):
        return True
    since = _month_start_ts()
    return menu_cache.PERIOD_STATS.peek(("period", int(since))).value is not None


def _schedule_list_stats(
    chat_id: int, message_id: int, token: int, page: int, *,
    redraw_if_ready: bool = False,
) -> None:
    if not _all_channels(chat_id):
        return
    since = _month_start_ts()
    cached = menu_cache.PERIOD_STATS.peek(("period", int(since)))
    if cached.fresh:
        if redraw_if_ready:
            text, kb = _render_cached_list(page)
            menu_cache.run_if_current(
                chat_id, message_id, token,
                lambda: ui.edit(chat_id, message_id, text, reply_markup=kb),
            )
        return

    def redraw(_value=None, _error=None) -> None:
        if not menu_cache.is_current_view(chat_id, message_id, token):
            return
        text, kb = _render_cached_list(page)
        menu_cache.run_if_current(
            chat_id, message_id, token,
            lambda: ui.edit(chat_id, message_id, text, reply_markup=kb),
        )

    menu_cache.request_period_snapshot(
        since,
        subscriber=(chat_id, message_id, token, "channel-period"),
        on_ready=redraw,
        interactive=True,
    )
    if redraw_if_ready and _list_stats_ready(chat_id):
        redraw()


def show(chat_id: int, message_id: int, cb_id: Optional[str] = None, page: int = 1) -> None:
    if cb_id is not None:
        ui.answer_cb(cb_id)
    token = menu_cache.begin_view(chat_id, message_id)
    rendered_loading = not _list_stats_ready(chat_id)
    text, kb = _render_cached_list(page)
    ui.edit(chat_id, message_id, text, reply_markup=kb)
    _schedule_list_stats(
        chat_id, message_id, token, page, redraw_if_ready=rendered_loading,
    )
    # 页面已经完成渲染后才排队；Provider 网络永不位于 Telegram handler 等待路径。
    _schedule_usage(_all_channels(chat_id)[(page - 1) * _PAGE_SIZE:page * _PAGE_SIZE])


def send_new(chat_id: int, page: int = 1) -> None:
    rendered_loading = not _list_stats_ready(chat_id)
    text, kb = _render_cached_list(page)
    response = ui.send(chat_id, text, reply_markup=kb)
    message = response.get("result") if isinstance(response, dict) and response.get("ok") else None
    channels = _all_channels(chat_id)
    since = _month_start_ts()
    cached = menu_cache.PERIOD_STATS.peek(("period", int(since)))
    if (
        isinstance(message, dict) and message.get("message_id") and channels
        and (rendered_loading or not cached.fresh)
    ):
        message_id = int(message["message_id"])
        token = menu_cache.begin_view(chat_id, message_id)
        _schedule_list_stats(
            chat_id, message_id, token, page,
            redraw_if_ready=rendered_loading,
        )
    _schedule_usage(_all_channels(chat_id)[(page - 1) * _PAGE_SIZE:page * _PAGE_SIZE])


# ─── 渠道排序 ─────────────────────────────────────────────────────

def _api_channel_names() -> list[str]:
    return [ch.display_name for ch in _all_channels()]


def _sort_state_data(chat_id: int) -> Optional[dict]:
    st = states.get_state(chat_id)
    if not st or st.get("action") != "ch_sort":
        return None
    return st.get("data") or {}


def _sort_selection_set(data: dict) -> set[int]:
    return {int(x) for x in (data.get("selected") or [])}


def _set_sort_state(chat_id: int, draft: list[str], page: int = 1,
                    selected: Optional[set[int]] = None) -> None:
    states.set_state(chat_id, "ch_sort", {
        "draft": list(draft),
        "page": max(1, int(page or 1)),
        "selected": sorted(selected or []),
    })


def _sort_item_line(idx: int, name: str) -> str:
    ch = _get_channel(name)
    if ch is None:
        return f"{idx}. <code>{ui.escape_html(name)}</code> ⚠ 已不存在"
    icon, status = _channel_health(ch)
    protocol = _protocol_of(ch)
    return (
        f"{idx}. {icon} <code>{ui.escape_html(ch.display_name)}</code> · "
        f"{_protocol_compact_label(protocol)} · {ui.escape_html(status)}"
    )


def _sort_text_and_kb(draft: list[str], selected: set[int], page: int) -> tuple[str, dict]:
    lines = [
        "↕ <b>渠道排序</b>",
        "",
        "当前渠道顺序:",
    ]
    if not draft:
        lines.append("<i>当前没有 API 渠道。</i>")
    else:
        lines.extend(_sort_item_line(i, name) for i, name in enumerate(draft, start=1))
    lines.extend([
        "",
        "调整方式:",
        "先点下方序号勾选渠道，再点置顶/置底/上移/下移。",
        "调整完成后记得点保存排序。",
    ])

    rows: list[list[dict]] = []
    for nums in _split_number_rows(len(draft)):
        row = []
        for n in nums:
            label = f"{n} ✅" if n in selected else str(n)
            row.append(ui.btn(label, f"ch:sort_sel:{n}"))
        rows.append(row)
    if draft:
        rows.append([
            ui.btn("🔝 置顶", "ch:sort_mv:top"),
            ui.btn("🔚 置底", "ch:sort_mv:bottom"),
            ui.btn("⬆ 上移", "ch:sort_mv:up"),
            ui.btn("⬇ 下移", "ch:sort_mv:down"),
        ])
    rows.append([ui.btn("还原", "ch:sort_reset"), ui.btn("保存排序", "ch:sort_save")])
    rows.append([ui.btn("◀ 返回渠道列表", _page_callback(page)), ui.btn("取消", "ch:sort_cancel")])
    return ui.truncate("\n".join(lines)), ui.inline_kb(rows)


def _show_sort(chat_id: int, message_id: int, cb_id: Optional[str] = None) -> None:
    data = _sort_state_data(chat_id)
    if cb_id is not None:
        ui.answer_cb(cb_id)
    if not data:
        show(chat_id, message_id)
        return
    draft = list(data.get("draft") or [])
    page = _parse_page_payload(str(data.get("page") or 1))
    selected = _sort_selection_set(data)
    text, kb = _sort_text_and_kb(draft, selected, page)
    ui.edit(chat_id, message_id, text, reply_markup=kb)


def on_sort_start(chat_id: int, message_id: int, cb_id: str, page: int = 1) -> None:
    draft = _api_channel_names()
    if not draft:
        ui.answer_cb(cb_id, "当前没有渠道")
        return
    _set_sort_state(chat_id, draft, page=page)
    _show_sort(chat_id, message_id, cb_id)


def on_sort_select(chat_id: int, message_id: int, cb_id: str, idx_str: str) -> None:
    data = _sort_state_data(chat_id)
    if not data:
        ui.answer_cb(cb_id, "会话已失效")
        show(chat_id, message_id)
        return
    draft = list(data.get("draft") or [])
    try:
        idx = int(idx_str)
    except ValueError:
        ui.answer_cb(cb_id, "无效序号")
        return
    if idx < 1 or idx > len(draft):
        ui.answer_cb(cb_id, "序号越界")
        return
    selected = _sort_selection_set(data)
    if idx in selected:
        selected.remove(idx)
    else:
        selected.add(idx)
    _set_sort_state(chat_id, draft, page=data.get("page") or 1, selected=selected)
    _show_sort(chat_id, message_id, cb_id)


def on_sort_move(chat_id: int, message_id: int, cb_id: str, op: str) -> None:
    data = _sort_state_data(chat_id)
    if not data:
        ui.answer_cb(cb_id, "会话已失效")
        show(chat_id, message_id)
        return
    draft = list(data.get("draft") or [])
    selected = _sort_selection_set(data)
    if not selected:
        ui.answer_cb(cb_id, "请先勾选序号")
        return
    if op == "top":
        new_draft = _move_top(draft, selected)
        new_sel = set(range(1, len(selected) + 1))
    elif op == "bottom":
        new_draft = _move_bottom(draft, selected)
        start = len(new_draft) - len(selected) + 1
        new_sel = set(range(start, len(new_draft) + 1))
    elif op == "up":
        new_draft, new_sel = _move_up(draft, selected)
    elif op == "down":
        new_draft, new_sel = _move_down(draft, selected)
    else:
        ui.answer_cb(cb_id, "未知移动操作")
        return
    _set_sort_state(chat_id, new_draft, page=data.get("page") or 1, selected=new_sel)
    _show_sort(chat_id, message_id, cb_id)


def on_sort_reset(chat_id: int, message_id: int, cb_id: str) -> None:
    data = _sort_state_data(chat_id) or {}
    page = _parse_page_payload(str(data.get("page") or 1))
    _set_sort_state(chat_id, _api_channel_names(), page=page)
    ui.answer_cb(cb_id, "已还原当前保存顺序")
    _show_sort(chat_id, message_id)


def _save_api_channel_order(draft: list[str]) -> None:
    context = _ctx()
    revision = _CONTROL.list_channels(context, ChannelListQuery()).order_revision
    _CONTROL.reorder_channels(
        context, tuple(f"api:{name}" for name in draft), expected_revision=revision,
    )


def on_sort_save(chat_id: int, message_id: int, cb_id: str) -> None:
    data = _sort_state_data(chat_id)
    if not data:
        ui.answer_cb(cb_id, "会话已失效")
        show(chat_id, message_id)
        return
    draft = list(data.get("draft") or [])
    page = _parse_page_payload(str(data.get("page") or 1))
    _save_api_channel_order(draft)
    states.pop_state(chat_id)
    ui.answer_cb(cb_id, "已保存")
    ui.edit(
        chat_id, message_id,
        "✅ 已保存渠道排序。",
        reply_markup=ui.inline_kb([
            [ui.btn("继续排序", f"ch:sort:{page}"), ui.btn("返回渠道列表", _page_callback(page))],
            [ui.btn("🏠 主菜单", "menu:main")],
        ]),
    )


def on_sort_cancel(chat_id: int, message_id: int, cb_id: str) -> None:
    data = _sort_state_data(chat_id) or {}
    page = _parse_page_payload(str(data.get("page") or 1))
    states.pop_state(chat_id)
    show(chat_id, message_id, cb_id, page=page)


# ─── 渠道详情 ─────────────────────────────────────────────────────

def _channel_model_lines(ch, model_stats: list[dict] | None = None,
                         *, stats_loading: bool = False) -> list[str]:
    if not hasattr(ch, "performance_by_model"):
        ch = _CONTROL.get_channel(_ctx(), getattr(ch, "key", ""))
    lines = []
    now = int(time.time() * 1000)
    perfs = ch.performance_by_model
    cd_map = ch.cooldown_by_model

    # 本月每个 model 的 TPS / 次数只读后台缓存。
    if model_stats is None:
        cached = menu_cache.DETAIL_STATS.peek(("channel-model", ch.key, int(_month_start_ts())))
        model_stats = cached.value or []
        stats_loading = stats_loading or cached.value is None
    if stats_loading:
        lines.append("  ⏳ 本月统计初始化中，管理功能可正常使用。")
    stats_by_model = {s["final_model"]: s for s in model_stats}

    for m in ch.models:
        alias = m.get("alias")
        real = m.get("real")
        line = f"  • <code>{ui.escape_html(alias)}</code>"
        if real != alias:
            line += f" → <code>{ui.escape_html(real)}</code>"
        perf = perfs.get(real)
        cd = cd_map.get(real)

        quota_cooling = bool(cd and cd.quota)
        if cd:
            if cd.cooldown_until == -1:
                line += " 🔴 <b>永久冷却</b>"
            elif quota_cooling:
                line += " 🟠 <b>配额冷却</b>"
            else:
                remaining = max(0, (cd.cooldown_until - now) // 1000)
                line += f" 🟠 冷却 {remaining}s"
        else:
            if perf and perf.recent_requests > 0:
                rate = (perf.recent_success_count / perf.recent_requests) * 100
                icon = "🟢" if rate >= 80 else ("🟡" if rate >= 50 else "🔴")
                line += f" {icon} {rate:.0f}%"
            else:
                line += " ⚪ 暂无数据"
        lines.append(line)
        if quota_cooling:
            reset_text = datetime.fromtimestamp(
                int(cd.cooldown_until) / 1000, tz=_USAGE_BJT,
            ).strftime("%Y-%m-%d %H:%M:%S")
            lines.append("    原因: 周/月额度已用尽（1310）")
            lines.append(f"    恢复: <code>{reset_text}</code> 北京时间")
            lines.append("    调度: 恢复前自动跳过本渠道模型")

        if perf and perf.total_requests > 0:
            stats_line = (
                f"    请求 {perf.total_requests} · "
                f"连接 {perf.avg_connect_ms}ms · "
                f"首字 {perf.avg_first_byte_ms}ms · "
                f"score {perf.score}"
            )
            lines.append(stats_line)

        ms = stats_by_model.get(real)
        if ms:
            m_prompt = ui.prompt_total(ms.get("input"), ms.get("cache_creation"), ms.get("cache_read"))
            token_line = f"    ↑ {ui.fmt_tokens(m_prompt)} · ↓ {ui.fmt_tokens(ms.get('output'))}"
            if (ms.get("cache_read") or 0) > 0:
                token_line += f" · {ui.fmt_cache_phrase(ms.get('cache_read'), m_prompt)}"
            lines.append(token_line)
            if ms.get("avg_tps") is not None:
                lines.append(
                    f"    ⚡ TPS: 平均 {ui.fmt_tps(ms['avg_tps'])} · "
                    f"峰值 {ui.fmt_tps(ms.get('max_tps'))} · "
                    f"最低 {ui.fmt_tps(ms.get('min_tps'))}"
                )
            lines.append(f"    💵 {ui.fmt_cost(ms, decimal_places=3)}")
    return lines


def _detail_text_and_kb(name: str, page: int = 1, *,
                        chat_id: int = 0,
                        model_stats: list[dict] | None = None,
                        stats_loading: bool | None = None) -> tuple[Optional[str], Optional[dict]]:
    ch = _get_channel(name)
    if ch is None or ch.type != "api":
        return None, None
    if stats_loading is None:
        period, _channel_stats, models = _detail_snapshots(ch)
        stats_loading = period.value is None or models.value is None

    icon, status = _channel_health(ch)
    enabled = ch.enabled and not ch.disabled_reason
    protocol = _protocol_of(ch)
    provider = str(getattr(ch, "provider_id", None) or "")
    brand_icon = _provider_body_icon(provider)
    brand_prefix = f"{brand_icon} " if brand_icon else ""

    api_path = getattr(ch, "api_path", None)
    # 展示完整 URL：apiPath 非空时拼完整，否则只给 baseUrl
    url_display = ch.base_url + api_path if api_path else ch.base_url
    lines = [
        f"{brand_prefix}{icon} <b>{ui.escape_html(ch.display_name)}</b>",
        "",
        f"🔗 URL: <code>{ui.escape_html(url_display)}</code>",
        f"🔑 Key: <code>{ui.escape_html(ch.api_key_masked_hint or '')}</code>",
    ]
    # 只在非 anthropic 时显示协议行，避免对现有 anthropic 渠道造成视觉噪声
    if protocol != "anthropic":
        lines.append(f"🔌 协议: {_protocol_body_label(protocol)}")
    lines += [
        f"🎭 CC 伪装: <code>{'开启' if ch.cc_mimicry else '关闭'}</code>",
        "🧩 兼容剔除: "
        f"<code>temperature {'开' if getattr(ch, 'omit_temperature', False) else '关'}"
        f" · thinking {'开' if getattr(ch, 'omit_thinking', False) else '关'}</code>",
    ]
    if protocol == "anthropic":
        lines.append(
            f"🧠 1M 上下文: <code>{_compat_feature_status(ch, '1m')}</code>"
        )
    lines += [
        f"⚡ Fast 模式: <code>{_compat_feature_status(ch, 'fast')}</code>",
        f"⚡ 并发上限: <code>{getattr(ch, 'max_concurrent', 0) or '默认'}</code>",
        f"{'✅' if enabled else '⬛'} 状态: <code>{'enabled' if enabled else (ch.disabled_reason or 'disabled')}</code>",
        "",
    ]
    lines.extend(_usage_detail_lines(ch))
    lines += [
        "",
        "<b>📈 Parrot 本地统计</b>",
        f"<b>📋 模型 ({len(ch.models)} 个)</b>",
    ]
    lines.extend(_channel_model_lines(ch, model_stats, stats_loading=stats_loading))

    # 亲和绑定数
    bound = ch.affinity_count
    lines.append("")
    lines.append(f"🔗 亲和绑定: {bound} 个会话")

    short = ui.register_code(ch.display_name)
    payload = _callback_payload(short, page)
    toggle_label = "⬛ 禁用" if enabled else "✅ 启用"
    from . import model_center_menu
    manage_models_cb = model_center_menu.source_callback(
        chat_id,
        source_type="api",
        source_id=ch.id,
        origin=f"ch:view:{payload}",
    )
    rows = [
        [ui.provider_button("管理模型", manage_models_cb, provider)],
        [ui.btn("🧪 测试模型", f"ch:test:{short}"), ui.btn("✏ 编辑", f"ch:edit:{short}")],
        [ui.btn("🧹 清错误", f"ch:clear_errors:{payload}"),
         ui.btn("🔗 清亲和", f"ch:clear_affinity:{payload}")],
    ]
    if ch.provider_usage.supported:
        rows.append([ui.btn("🔄 刷新上游用量", f"ch:usage:{payload}")])
    rows += [
        [ui.btn(toggle_label, f"ch:toggle:{payload}"),
         ui.btn("🗑 删除", f"ch:del:{payload}")],
        [ui.btn("◀ 返回列表", _page_callback(page))],
    ]
    return ui.truncate("\n".join(lines)), ui.inline_kb(rows)


def _detail_snapshots(ch) -> tuple[object, dict | None, object]:
    since = _month_start_ts()
    period = menu_cache.PERIOD_STATS.peek(("period", int(since)))
    channel_stats = (
        (period.value.get("by_channel") or {}).get(ch.key)
        if period.value is not None else None
    )
    models = menu_cache.DETAIL_STATS.peek(("channel-model", ch.key, int(since)))
    return period, channel_stats, models


def _detail_stats_ready(ch) -> bool:
    period, channel_stats, models = _detail_snapshots(ch)
    if period.value is None:
        return False
    if int((channel_stats or {}).get("total") or 0) == 0:
        return True
    return models.value is not None


def _schedule_detail_stats(
    chat_id: int, message_id: int, token: int, name: str, page: int, *,
    redraw_if_ready: bool = False,
) -> None:
    ch = _get_channel(name, chat_id)
    if ch is None:
        return
    since = _month_start_ts()
    detail_key = ("channel-model", ch.key, int(since))

    def redraw(_value=None, error=None) -> None:
        if not menu_cache.is_current_view(chat_id, message_id, token):
            return
        current = _get_channel(name, chat_id)
        if current is None:
            return
        period, _channel_stats, models = _detail_snapshots(current)
        text, kb = _detail_text_and_kb(
            name, page=page, chat_id=chat_id, model_stats=models.value,
            stats_loading=period.value is None or models.value is None,
        )
        if text is not None:
            menu_cache.run_if_current(
                chat_id, message_id, token,
                lambda: ui.edit(chat_id, message_id, text, reply_markup=kb),
            )
        if error is None:
            subscribe()

    def subscribe() -> None:
        current = _get_channel(name, chat_id)
        if current is None:
            return
        period, channel_stats, models = _detail_snapshots(current)
        if period.value is None:
            read = menu_cache.request_period_snapshot(
                since,
                subscriber=(chat_id, message_id, token, "channel-detail-period"),
                on_ready=redraw,
                interactive=True,
            )
            if read.fresh and read.value is not None:
                redraw(read.value, None)
            return
        if models.value is None and not int((channel_stats or {}).get("total") or 0):
            menu_cache.DETAIL_STATS.store(detail_key, [])
            redraw([], None)
            return
        if models.value is None:
            read = menu_cache.DETAIL_STATS.request(
                detail_key,
                lambda: _CONTROL.channel_model_stats(
                    _ctx(chat_id), current.key, since_ts=since,
                ),
                subscriber=(chat_id, message_id, token, "channel-detail-models"),
                on_ready=redraw,
                interactive=True,
            )
            if read.fresh and read.value is not None:
                redraw(read.value, None)
        elif not models.fresh:
            menu_cache.DETAIL_STATS.request(
                detail_key,
                lambda: _CONTROL.channel_model_stats(
                    _ctx(chat_id), current.key, since_ts=since,
                ),
            )

    subscribe()
    current = _get_channel(name, chat_id)
    if redraw_if_ready and current is not None and _detail_stats_ready(current):
        redraw()


def _edit_cached_detail(
    chat_id: int, message_id: int, name: str, page: int = 1, *,
    start_view: bool = False,
) -> bool:
    """重绘详情；只有导航或冷统计才接管页面令牌和订阅。"""
    ch = _get_channel(name, chat_id)
    if ch is None:
        return False
    _period, _channel_stats, models = _detail_snapshots(ch)
    cache_loading = not _detail_stats_ready(ch)
    model_stats = models.value
    if model_stats is None and not cache_loading:
        # 总体快照已明确本期零调用时，缺失模型行就是已知空集。
        model_stats = []
    text, kb = _detail_text_and_kb(
        name, page=page, chat_id=chat_id, model_stats=model_stats,
        stats_loading=cache_loading,
    )
    if text is None:
        return False
    rendered_loading = cache_loading and "统计初始化中" in text
    token = None
    if start_view or rendered_loading:
        token = menu_cache.current_view_token(chat_id, message_id)
        if token is None:
            token = menu_cache.begin_view(chat_id, message_id)
    ui.edit(chat_id, message_id, text, reply_markup=kb)
    if token is not None:
        _schedule_detail_stats(
            chat_id, message_id, token, name, page,
            redraw_if_ready=rendered_loading,
        )
    return True


def on_view(chat_id: int, message_id: int, cb_id: str, payload: str) -> None:
    short, page = _split_short_page(payload)
    name = ui.resolve_code(short)
    if not name:
        ui.answer_cb(cb_id, "短码已失效")
        show(chat_id, message_id, page=page)
        return
    if _get_channel(name) is None:
        ui.answer_cb(cb_id, "渠道不存在")
        return
    ui.answer_cb(cb_id)
    open_detail(chat_id, message_id, name, page)


def open_detail(chat_id: int, message_id: int, name: str, page: int = 1) -> bool:
    """把指定消息替换为渠道详情页（通知等外部入口复用）。"""
    ch = _get_channel(name)
    if ch is None or not _edit_cached_detail(
        chat_id, message_id, name, page, start_view=True,
    ):
        return False
    try:
        _CONTROL.schedule_provider_usage_hint(_ctx(chat_id), ch.id)
    except ManagementError:
        pass
    return True


def on_usage_refresh(chat_id: int, message_id: int, cb_id: str, payload: str) -> None:
    short, page = _split_short_page(payload)
    name = ui.resolve_code(short)
    ch = _get_channel(name, chat_id)
    if ch is None:
        ui.answer_cb(cb_id, "渠道不存在")
        return
    queued = bool(_CONTROL.schedule_provider_usage(
        _ctx(chat_id), ch.id, force=True,
    ).queued)
    ui.answer_cb(cb_id, "已请求更新" if queued else "暂时无需重复更新")
    _edit_cached_detail(chat_id, message_id, name, page)


# ─── 启停 / 清错误 / 清亲和 / 删除 ───────────────────────────────

def on_toggle(chat_id: int, message_id: int, cb_id: str, payload: str) -> None:
    short, page = _split_short_page(payload)
    name = ui.resolve_code(short)
    if not name:
        ui.answer_cb(cb_id, "短码已失效")
        return
    ch = _get_channel(name)
    if ch is None:
        ui.answer_cb(cb_id, "渠道不存在")
        return
    new_enabled = not (ch.enabled and not ch.disabled_reason)
    _control_update(name, {"enabled": new_enabled}, chat_id)
    ui.answer_cb(cb_id, "已启用" if new_enabled else "已禁用")
    _edit_cached_detail(chat_id, message_id, name, page)


def on_clear_errors(chat_id: int, message_id: int, cb_id: str, payload: str) -> None:
    short, page = _split_short_page(payload)
    name = ui.resolve_code(short)
    if not name:
        ui.answer_cb(cb_id, "短码已失效")
        return
    try:
        _CONTROL.clear_channel_errors(
            _ctx(chat_id), f"api:{name}", telegram_compatibility=True,
        )
    except ManagementError:
        pass
    ui.answer_cb(cb_id, "已清除")
    _edit_cached_detail(chat_id, message_id, name, page)


def on_clear_affinity(chat_id: int, message_id: int, cb_id: str, payload: str) -> None:
    short, page = _split_short_page(payload)
    name = ui.resolve_code(short)
    if not name:
        ui.answer_cb(cb_id, "短码已失效")
        return
    try:
        _CONTROL.clear_channel_affinity(
            _ctx(chat_id), f"api:{name}", telegram_compatibility=True,
        )
    except ManagementError:
        pass
    ui.answer_cb(cb_id, "已清空亲和")
    _edit_cached_detail(chat_id, message_id, name, page)


def on_clear_errors_all(chat_id: int, message_id: int, cb_id: str, page: int = 1) -> None:
    _CONTROL.clear_all_errors(_ctx(chat_id))
    ui.answer_cb(cb_id, "已全部清除")
    show(chat_id, message_id, page=page)


def on_clear_affinity_all(chat_id: int, message_id: int, cb_id: str, page: int = 1) -> None:
    _CONTROL.clear_all_affinity(_ctx(chat_id), telegram_compatibility=True)
    ui.answer_cb(cb_id, "已全部清空")
    show(chat_id, message_id, page=page)


def on_delete_ask(chat_id: int, message_id: int, cb_id: str, payload: str) -> None:
    short, page = _split_short_page(payload)
    name = ui.resolve_code(short)
    if not name:
        ui.answer_cb(cb_id, "短码已失效")
        return
    ch = _get_channel(name)
    if ch is None:
        ui.answer_cb(cb_id, "渠道不存在")
        return
    ui.answer_cb(cb_id)
    ui.edit(
        chat_id, message_id,
        "⚠ <b>确认删除渠道？</b>\n\n"
        f"• 名称: <code>{ui.escape_html(ch.display_name)}</code>\n"
        f"• URL: <code>{ui.escape_html((ch.base_url + getattr(ch, 'api_path', '')) if getattr(ch, 'api_path', None) else ch.base_url)}</code>\n"
        f"• 模型: {len(ch.models)} 个\n\n"
        "此操作会同时清除该渠道所有统计、冷却、亲和数据，不可恢复。",
        reply_markup=ui.inline_kb([[
            ui.btn("✅ 确认删除", f"ch:del_exec:{_callback_payload(short, page)}"),
            ui.btn("❌ 取消",     f"ch:view:{_callback_payload(short, page)}"),
        ]]),
    )


def on_delete_exec(chat_id: int, message_id: int, cb_id: str, payload: str) -> None:
    short, page = _split_short_page(payload)
    name = ui.resolve_code(short)
    if not name:
        ui.answer_cb(cb_id, "短码已失效")
        show(chat_id, message_id, page=page)
        return
    ch = _get_channel(name, chat_id)
    try:
        result = (
            _CONTROL.delete_channel(
                _ctx(chat_id), f"api:{name}", expected_revision=ch.revision,
            )
            if ch is not None else None
        )
    except ManagementError:
        result = None
    if result and result.deleted:
        ui.answer_cb(cb_id, "已删除")
        extra = ""
        if result.load_balancing_initialized:
            extra = "\n已从负载均衡优先级队列中移除。"
        ui.edit(chat_id, message_id, f"✅ 已删除 <code>{ui.escape_html(name)}</code>{extra}")
        show(chat_id, message_id, page=page)
    else:
        ui.answer_cb(cb_id, "删除失败")


# ─── 添加向导 ─────────────────────────────────────────────────────

_WIZ_NAV = [ui.btn("❌ 取消", "chw:cancel")]


def wiz_start(chat_id: int, message_id: int, cb_id: str) -> None:
    ui.answer_cb(cb_id)
    states.set_state(chat_id, "ch_wiz_name", {})
    ui.edit(
        chat_id, message_id,
        "➕ <b>添加渠道（1/5）</b>\n\n请输入渠道名称（将显示在列表中；空格、中文均可）：",
        reply_markup=ui.inline_kb([_WIZ_NAV]),
    )


def wiz_cancel(chat_id: int, message_id: int, cb_id: str) -> None:
    ui.answer_cb(cb_id, "已取消")
    states.pop_state(chat_id)
    show(chat_id, message_id)


def wiz_on_name_input(chat_id: int, text: str) -> None:
    name = (text or "").strip()
    if not name:
        ui.send(chat_id, "❌ 名称不能为空，请重新输入：")
        return
    if len(name) > 64:
        ui.send(chat_id, "❌ 名称过长（上限 64 字符），请重新输入：")
        return
    if _CONTROL.channel_name_exists(_ctx(chat_id), name):
        ui.send(chat_id, f"❌ 渠道名称 <code>{ui.escape_html(name)}</code> 已存在，请换一个：")
        return

    states.set_state(chat_id, "ch_wiz_url", {"name": name})
    ui.send(
        chat_id,
        "✅ 名称已设置\n\n"
        "➕ <b>添加渠道（2/5）</b>\n\n"
        "请输入上游 <b>Base URL</b>（需以 <code>http://</code> 或 <code>https://</code> 开头）\n\n"
        "<i>只需填上游域名或 API 根路径，代理会根据下一步所选协议自动追加对应子路径：</i>\n"
        "• Anthropic → <code>/v1/messages</code>\n"
        "• OpenAI Chat → <code>/v1/chat/completions</code>\n"
        "• OpenAI Responses → <code>/v1/responses</code>\n\n"
        "<i>如果上游接口路径非标准（比如智谱 Coding Plan 的 "
        "<code>/api/coding/paas/v4/chat/completions</code>），"
        "直接把<b>完整调用路径</b>贴进来即可，系统会自动识别并拆分。</i>\n\n"
        "示例：<code>https://api.example.com</code>",
        reply_markup=ui.inline_kb([_WIZ_NAV]),
    )


def wiz_on_url_input(chat_id: int, text: str) -> None:
    url = (text or "").strip().rstrip("/")
    if not (url.startswith("http://") or url.startswith("https://")):
        ui.send(chat_id, "❌ URL 需以 http:// 或 https:// 开头，请重新输入：")
        return
    state = states.get_state(chat_id)
    if not state:
        ui.send(chat_id, "❌ 会话过期，请重新添加")
        return
    data = state["data"]
    # 自动识别完整路径：末段命中 messages/completions/responses 则拆分
    try:
        split_base, split_path, _ = _parse_url_for_tg(url)
    except ValueError as exc:
        ui.send(chat_id, f"❌ URL 无效：{ui.escape_html(str(exc))}")
        return
    data["baseUrl"] = split_base
    if split_path:
        data["apiPath"] = split_path
    else:
        data.pop("apiPath", None)
    states.set_state(chat_id, "ch_wiz_protocol", data)
    _wiz_send_protocol_panel(chat_id)


def _wiz_send_protocol_panel(chat_id: int) -> None:
    rows = [[_protocol_button(proto, f"chw:proto:{proto}")] for proto, _label in PROTOCOL_CHOICES]
    rows.append(_WIZ_NAV)
    state = states.get_state(chat_id) or {}
    data = state.get("data") or {}
    api_path = data.get("apiPath")
    head = "✅ URL 已设置\n\n"
    if api_path:
        # 提示已自动拆分，建议用户按 apiPath 末段对应的协议选
        _, _, detected = _parse_url_for_tg(data.get("baseUrl", "") + api_path)
        detected_label = _PROTOCOL_LABEL.get(detected, "?") if detected else "?"
        head = (
            "✅ URL 已设置（检测到完整路径，已自动拆分）\n"
            f"     • baseUrl: <code>{ui.escape_html(data.get('baseUrl',''))}</code>\n"
            f"     • apiPath: <code>{ui.escape_html(api_path)}</code>\n"
            f"     • 建议协议: {_protocol_body_label(detected) if detected else ui.escape_html(detected_label)}\n\n"
        )
    ui.send(
        chat_id,
        head +
        "➕ <b>添加渠道（3/5）</b>\n\n"
        "请选择该渠道的上游协议：\n\n"
        f"• {ui.family_tag('anthropic')} — 对接 Claude 风格 <code>/v1/messages</code>，支持 CC 伪装（默认）\n"
        f"• {ui.family_tag('openai')} Chat — 对接 <code>/v1/chat/completions</code> 兼容上游（DeepSeek、智谱等）\n"
        f"• {ui.family_tag('openai')} Responses — 对接 <code>/v1/responses</code>（gpt-5 / o 系列 / 新 Responses API）",
        reply_markup=ui.inline_kb(rows),
    )


def _wiz_proceed_to_key_step(chat_id: int, message_id: int, data: dict, protocol: str) -> None:
    """进入步骤 4（输入 API Key），公共逻辑。"""
    data["protocol"] = protocol
    states.set_state(chat_id, "ch_wiz_key", data)
    ui.edit(
        chat_id, message_id,
        f"✅ 协议：{_protocol_body_label(protocol)}\n\n"
        "➕ <b>添加渠道（4/5）</b>\n\n请输入该渠道的 API Key：",
        reply_markup=ui.inline_kb([_WIZ_NAV]),
    )


def wiz_on_protocol_select(chat_id: int, message_id: int, cb_id: str, protocol: str) -> None:
    if protocol not in _PROTOCOL_LABEL:
        ui.answer_cb(cb_id, "无效协议")
        return
    state = states.get_state(chat_id)
    if not state or state.get("action") != "ch_wiz_protocol":
        ui.answer_cb(cb_id, "会话已过期")
        return
    data = state["data"]
    api_path = data.get("apiPath")
    detected = _parse_url_for_tg(data.get("baseUrl", "") + api_path)[2] if api_path else None
    # apiPath 识别的协议 != 用户选的协议 → 弹确认面板
    if api_path and detected and detected != protocol:
        ui.answer_cb(cb_id)
        detected_label = _PROTOCOL_LABEL.get(detected, detected)
        chosen_label = _PROTOCOL_LABEL.get(protocol, protocol)
        ui.edit(
            chat_id, message_id,
            "⚠ <b>协议与路径不匹配</b>\n\n"
            f"您选择的协议：{_protocol_body_label(protocol)}\n"
            f"识别到的路径：<code>{ui.escape_html(api_path)}</code>\n"
            f"路径对应协议：{_protocol_body_label(detected)}\n\n"
            "如何处理？",
            reply_markup=ui.inline_kb([
                [_protocol_button(
                    detected, f"chw:proto_adopt:{detected}", prefix="✅ 使用 ",
                )],
                [_protocol_button(
                    protocol, f"chw:proto_force:{protocol}", prefix="⚠ 坚持 ",
                )],
                [ui.btn("◀ 返回修改 URL", "chw:back_to_url")],
            ]),
        )
        return
    ui.answer_cb(cb_id, _PROTOCOL_LABEL[protocol])
    _wiz_proceed_to_key_step(chat_id, message_id, data, protocol)


def wiz_proto_adopt(chat_id: int, message_id: int, cb_id: str, protocol: str) -> None:
    """冲突解决：采用 apiPath 对应的协议。"""
    if protocol not in _PROTOCOL_LABEL:
        ui.answer_cb(cb_id, "无效协议")
        return
    state = states.get_state(chat_id)
    if not state or state.get("action") != "ch_wiz_protocol":
        ui.answer_cb(cb_id, "会话已过期")
        return
    ui.answer_cb(cb_id, f"已采用 {_PROTOCOL_LABEL[protocol]}")
    _wiz_proceed_to_key_step(chat_id, message_id, state["data"], protocol)


def wiz_proto_force(chat_id: int, message_id: int, cb_id: str, protocol: str) -> None:
    """冲突解决：坚持用户选的协议，清空自动拆分的 apiPath。"""
    if protocol not in _PROTOCOL_LABEL:
        ui.answer_cb(cb_id, "无效协议")
        return
    state = states.get_state(chat_id)
    if not state or state.get("action") != "ch_wiz_protocol":
        ui.answer_cb(cb_id, "会话已过期")
        return
    data = state["data"]
    data.pop("apiPath", None)
    ui.answer_cb(cb_id, "已清空自定义路径")
    _wiz_proceed_to_key_step(chat_id, message_id, data, protocol)


def wiz_back_to_url(chat_id: int, message_id: int, cb_id: str) -> None:
    """冲突解决：返回步骤 2 重新输入 URL。"""
    ui.answer_cb(cb_id)
    state = states.get_state(chat_id)
    if not state:
        return
    data = state["data"]
    data.pop("baseUrl", None)
    data.pop("apiPath", None)
    states.set_state(chat_id, "ch_wiz_url", data)
    ui.edit(
        chat_id, message_id,
        "请重新输入 <b>Base URL</b>（需以 <code>http://</code> 或 <code>https://</code> 开头）：",
        reply_markup=ui.inline_kb([_WIZ_NAV]),
    )


def wiz_on_key_input(chat_id: int, text: str) -> None:
    key = (text or "").strip()
    if len(key) < 5:
        ui.send(chat_id, "❌ API Key 过短，请重新输入：")
        return
    state = states.get_state(chat_id)
    if not state:
        ui.send(chat_id, "❌ 会话过期，请重新添加")
        return
    data = state["data"]
    data["apiKey"] = key
    states.set_state(chat_id, "ch_wiz_models", data)
    ui.send(
        chat_id,
        "✅ API Key 已设置\n\n"
        "➕ <b>添加渠道（5/5）</b>\n\n"
        "请输入模型列表。格式 <code>真实名[:别名]</code>，以 ,/，/;/； 分隔。\n\n"
        "示例：\n"
        "<code>GLM-5:glm-5, GLM-5-Turbo:glm-5-turbo</code>\n"
        "<code>gpt-5.4; gpt-5.3-codex:codex</code>\n\n"
        "不写别名则别名=真实名；别名不可重复。",
        reply_markup=ui.inline_kb([_WIZ_NAV]),
    )


def wiz_on_models_input(chat_id: int, text: str) -> None:
    try:
        models = _parse_models_for_tg(text or "")
    except ValueError as exc:
        ui.send(chat_id, f"❌ {ui.escape_html(str(exc))}\n请重新输入：")
        return
    state = states.get_state(chat_id)
    if not state:
        ui.send(chat_id, "❌ 会话过期，请重新添加")
        return
    data = state["data"]
    data["models"] = models
    data["test_results"] = {}   # real_model → (ok, elapsed_ms, reason)
    states.set_state(chat_id, "ch_wiz_test", data)
    _wiz_send_test_panel(chat_id, data)


def _wiz_test_kb(data: dict) -> dict:
    rows: list[list[dict]] = []
    # 每行放 1-2 个模型按钮
    current: list[dict] = []
    for i, m in enumerate(data["models"]):
        real = m["real"]
        status = data.get("test_results", {}).get(real)
        label = m["alias"] if m["alias"] == real else f"{m['alias']}({real})"
        if status is None:
            prefix = "🧪 "
        elif status[0]:
            prefix = "✅ "
        else:
            prefix = "❌ "
        current.append(ui.btn(f"{prefix}{label}", f"chw:test:{i}"))
        if len(current) >= 2:
            rows.append(current)
            current = []
    if current:
        rows.append(current)
    rows.append([
        ui.btn("🧪 测试全部模型", "chw:test_all"),
        ui.btn("⏭ 跳过测试", "chw:skip_test"),
    ])
    # 至少一个测试成功才允许保存
    any_ok = any(r[0] for r in data.get("test_results", {}).values())
    save_row = []
    if any_ok:
        save_row.append(ui.btn("💾 保存渠道", "chw:save"))
    save_row.append(ui.btn("◀ 返回上一步", "chw:back"))
    rows.append(save_row)
    rows.append([ui.btn("❌ 取消", "chw:cancel")])
    return ui.inline_kb(rows)


def _wiz_test_intro(data: dict) -> str:
    """渲染与测试键盘同页的有界结果正文。"""
    from . import channel_wizard
    return channel_wizard.test_intro(data)


def _wiz_send_test_panel(chat_id: int, data: dict) -> None:
    ui.send(chat_id, _wiz_test_intro(data), reply_markup=_wiz_test_kb(data))


def _wiz_refresh_test_panel(chat_id: int, msg_id: int, data: dict) -> None:
    ui.edit(chat_id, msg_id, _wiz_test_intro(data), reply_markup=_wiz_test_kb(data))


def wiz_back_to_models(chat_id: int, message_id: int, cb_id: str) -> None:
    """返回到步骤 4（重新输入模型列表）。"""
    ui.answer_cb(cb_id)
    state = states.get_state(chat_id)
    if not state or "data" not in state:
        wiz_cancel(chat_id, message_id, cb_id)
        return
    data = state["data"]
    # 清除测试结果
    data.pop("test_results", None)
    states.set_state(chat_id, "ch_wiz_models", data)
    ui.edit(
        chat_id, message_id,
        "请重新输入模型列表（格式同上）：",
        reply_markup=ui.inline_kb([_WIZ_NAV]),
    )


# ─── 测试：单个模型 / 全部 / 跳过 ─────────────────────────────────

def _make_temp_channel(data: dict) -> DraftProbeCommand:
    protocol = ChannelProtocol(data.get("protocol") or "anthropic")
    return DraftProbeCommand(
        name=data["name"], base_url=data["baseUrl"], api_path=data.get("apiPath"),
        api_key=data["apiKey"], protocol=protocol, model="",
        provider_id=data.get("providerId"), provider_preset_id=data.get("providerPresetId"),
        cc_mimicry=bool(data.get("cc_mimicry", protocol is ChannelProtocol.ANTHROPIC)),
    )


async def _probe_with_progress_async(chat_id: int, msg_id: int, header: str,
                                     ch, real_model: str) -> tuple[bool, int, Optional[str], str]:
    """在 async 上下文中跑 probe + 进度更新。

    完成后 edit 同一条消息显示结果。返回 (ok, elapsed_ms, reason, final_text)。
    final_text 供调用方在此基础上追加"将自动删除"提示。
    """
    state = {"text": header}

    async def progress_cb(line: str) -> None:
        state["text"] += f"\n{line}"
        ui.edit(chat_id, msg_id, state["text"])

    try:
        if isinstance(ch, DraftProbeCommand):
            result = await _CONTROL.probe_draft(
                _ctx(chat_id),
                DraftProbeCommand(
                    name=ch.name, base_url=ch.base_url, api_path=ch.api_path,
                    api_key=ch.api_key, protocol=ch.protocol, model=real_model,
                    provider_id=ch.provider_id,
                    provider_preset_id=ch.provider_preset_id,
                    cc_mimicry=ch.cc_mimicry,
                ),
                progress_cb=progress_cb,
                telegram_compatibility=True,
            )
        else:
            result = await _CONTROL.probe_existing(
                _ctx(chat_id), ch.id, real_model, progress_cb=progress_cb,
            )
    except Exception as exc:
        state["text"] += f"\n[×] 测试异常：{ui.escape_html(str(exc))}"
        ui.edit(chat_id, msg_id, state["text"])
        return False, 0, str(exc), state["text"]

    ok, elapsed, reason = result.ok, result.elapsed_ms, result.reason
    if ok:
        state["text"] += f"\n[√] 模型测试成功，耗时: {elapsed}ms"
        if result.cooldown_cleared:
            if result.permanent_cooldown_cleared:
                state["text"] += "\n[✓] 已自动解除永久冷却"
            else:
                state["text"] += "\n[✓] 已自动清除冷却与失败计数"
    else:
        state["text"] += f"\n[×] 模型测试失败，失败原因: {ui.escape_html(reason or '未知错误')}"
    ui.edit(chat_id, msg_id, state["text"])
    return ok, elapsed, reason, state["text"]


def _run_test_with_progress(chat_id: int, msg_id: int, header: str,
                            ch, real_model: str) -> tuple[bool, int, Optional[str]]:
    """同步包装：仅在添加向导的"逐个测试"路径中使用，因为后续要更新 test_results。

    长时间阻塞的"全部测试"和"已存在渠道测试全部"已改为后台线程模式，
    不再走这里。
    """
    return _run_sync(
        _probe_with_progress_async(chat_id, msg_id, header, ch, real_model)
    )


def wiz_test_single(chat_id: int, message_id: int, cb_id: str, idx_str: str) -> None:
    """后台线程跑单模型测试，TG polling 不阻塞。"""
    ui.answer_cb(cb_id, "测试已开始")
    state = states.get_state(chat_id)
    if not state or state.get("action") != "ch_wiz_test":
        ui.send(chat_id, "❌ 会话已过期，请重新添加")
        return
    data = state["data"]
    try:
        idx = int(idx_str)
        m = data["models"][idx]
    except (ValueError, IndexError):
        return

    ch = _make_temp_channel(data)
    real, alias = m["real"], m["alias"]

    header = (
        f"🧪 正在测试 [{ui.escape_html(data['name'])}] 渠道 "
        f"{ui.escape_html(alias)} 模型…\n（最长 60s，期间可继续操作）"
    )
    msg = ui.send(chat_id, header)
    if not msg or not msg.get("ok"):
        return
    progress_msg_id = msg["result"]["message_id"]

    async def _run():
        ok, elapsed, reason, final_text = await _probe_with_progress_async(
            chat_id, progress_msg_id, header, ch, real,
        )
        cur = states.get_state(chat_id)
        if cur and cur.get("action") == "ch_wiz_test":
            cur_data = cur["data"]
            cur_data.setdefault("test_results", {})[real] = (ok, elapsed, reason)
            states.set_state(chat_id, "ch_wiz_test", cur_data)
            _wiz_refresh_test_panel(chat_id, message_id, cur_data)
        await _finalize_and_delete(chat_id, progress_msg_id, final_text, ok)

    _spawn_async_task(_run, name=f"wiz-test-{chat_id}-{idx}")


def wiz_test_all(chat_id: int, message_id: int, cb_id: str) -> None:
    """后台线程批量测试所有模型，TG polling 不阻塞。"""
    ui.answer_cb(cb_id, "测试已开始")
    state = states.get_state(chat_id)
    if not state or state.get("action") != "ch_wiz_test":
        ui.send(chat_id, "❌ 会话已过期，请重新添加")
        return
    data = state["data"]
    ch = _make_temp_channel(data)

    msg = ui.send(
        chat_id,
        f"🧪 开始测试 [{ui.escape_html(data['name'])}] 全部 {len(data['models'])} 个模型…\n"
        "（每个模型最长 60s，期间可继续操作其他菜单）"
    )
    if not msg or not msg.get("ok"):
        return
    progress_msg_id = msg["result"]["message_id"]

    async def _run_all():
        accumulated = ""
        results: dict[str, tuple[bool, int, Optional[str]]] = {}
        for m in data["models"]:
            real, alias = m["real"], m["alias"]
            header_line = (f"{accumulated}\n\n" if accumulated else "") + (
                f"🧪 正在测试 [{ui.escape_html(data['name'])}] 渠道 "
                f"{ui.escape_html(alias)} 模型…"
            )
            ok, elapsed, reason, _ = await _probe_with_progress_async(
                chat_id, progress_msg_id, header_line, ch, real,
            )
            results[real] = (ok, elapsed, reason)
            accumulated = header_line + (
                f"\n[√] 模型测试成功，耗时: {elapsed}ms" if ok
                else f"\n[×] 模型测试失败，失败原因: {ui.escape_html(reason or '未知错误')}"
            )
        # 测试完成后回写状态机 + 刷新原测试面板
        cur = states.get_state(chat_id)
        if cur and cur.get("action") == "ch_wiz_test":
            cur_data = cur["data"]
            cur_data.setdefault("test_results", {}).update(results)
            states.set_state(chat_id, "ch_wiz_test", cur_data)
            _wiz_refresh_test_panel(chat_id, message_id, cur_data)
        if results:
            all_ok = all(v[0] for v in results.values())
            await _finalize_and_delete(chat_id, progress_msg_id, accumulated, all_ok)

    _spawn_async_task(_run_all, name=f"wiz-test-all-{chat_id}")


def wiz_skip_test(chat_id: int, message_id: int, cb_id: str) -> None:
    ui.answer_cb(cb_id, "跳过测试，已保存")
    state = states.get_state(chat_id)
    if not state:
        return
    data = state["data"]
    protocol = data.get("protocol") or "anthropic"
    try:
        result = _CONTROL.create_channel(_ctx(chat_id), _create_command(data))
    except Exception as exc:
        ui.send(chat_id, f"❌ 保存失败: <code>{ui.escape_html(str(exc))}</code>")
        return
    states.pop_state(chat_id)
    lb_hint = (
        "\n\n已加入负载均衡优先级队列末尾，如需调整请进入「负载均衡」。"
        if result.load_balancing_initialized else ""
    )
    ui.edit(
        chat_id, message_id,
        f"✅ <b>渠道已保存（跳过测试）</b>\n\n"
        f"名称: <code>{ui.escape_html(data['name'])}</code>\n"
        f"协议: <code>{ui.escape_html(_PROTOCOL_LABEL[protocol])}</code>\n"
        f"所有模型标记为「可用」，后台 probe 会持续验证真实可用性。{lb_hint}",
        reply_markup=ui.inline_kb([
            [ui.btn("◀ 返回渠道列表", "menu:channel"),
             ui.btn("🏠 主菜单", "menu:main")],
        ]),
    )


def wiz_save(chat_id: int, message_id: int, cb_id: str) -> None:
    state = states.get_state(chat_id)
    if not state:
        ui.answer_cb(cb_id, "会话过期")
        return
    data = state["data"]
    protocol = data.get("protocol") or "anthropic"
    results = data.get("test_results") or {}
    any_ok = any(v[0] for v in results.values())
    if not any_ok:
        ui.answer_cb(cb_id, "需要至少一个模型测试成功", show_alert=True)
        return
    try:
        result = _CONTROL.create_channel(
            _ctx(chat_id), _create_command(data, results),
        )
    except Exception as exc:
        ui.send(chat_id, f"❌ 保存失败: <code>{ui.escape_html(str(exc))}</code>")
        ui.answer_cb(cb_id, "失败")
        return

    states.pop_state(chat_id)
    ui.answer_cb(cb_id, "已保存")
    ok_names = [m["alias"] for m in data["models"] if (results.get(m["real"]) or (False,))[0]]
    fail_names = [m["alias"] for m in data["models"] if not (results.get(m["real"]) or (False,))[0]]
    ok_display = ", ".join(ui.escape_html(n) for n in ok_names) or "-"
    fail_display = ", ".join(ui.escape_html(n) for n in fail_names)
    summary = (
        f"✅ <b>渠道已保存</b>: <code>{ui.escape_html(data['name'])}</code>\n\n"
        f"协议: <code>{ui.escape_html(_PROTOCOL_LABEL[protocol])}</code>\n"
        f"可用模型 ({len(ok_names)}): {ok_display}\n"
    )
    if fail_names:
        summary += f"不可用（已加入冷却） ({len(fail_names)}): {fail_display}"
    if result.load_balancing_initialized:
        summary += "\n\n已加入负载均衡优先级队列末尾，如需调整请进入「负载均衡」。"
    # edit 同一消息显示结果 + 导航；用户点击按钮返回列表，避免双消息
    ui.edit(chat_id, message_id, summary, reply_markup=ui.inline_kb([
        [ui.btn("◀ 返回渠道列表", "menu:channel"),
         ui.btn("🏠 主菜单", "menu:main")],
    ]))


# ─── 测试面板（已存在渠道；不影响 cooldown） ────────────────────

def on_test_panel(chat_id: int, message_id: int, cb_id: str, short: str) -> None:
    ui.answer_cb(cb_id)
    name = ui.resolve_code(short)
    ch = _get_channel(name, chat_id)
    if ch is None:
        ui.edit(chat_id, message_id, "⚠ 渠道不存在",
                reply_markup=ui.inline_kb([[ui.btn("◀ 返回", "menu:channel")]]))
        return
    rows: list[list[dict]] = []
    current: list[dict] = []
    for i, m in enumerate(ch.models):
        label = m["alias"] if m["alias"] == m["real"] else f"{m['alias']}({m['real']})"
        current.append(ui.btn(f"🧪 {label}", f"ch:t1:{short}:{i}"))
        if len(current) >= 2:
            rows.append(current)
            current = []
    if current:
        rows.append(current)
    rows.append([ui.btn("🧪 测试全部", f"ch:tall:{short}")])
    rows.append([ui.btn("◀ 返回详情", f"ch:view:{short}")])
    ui.edit(
        chat_id, message_id,
        f"🧪 <b>测试 [{ui.escape_html(ch.display_name)}]</b>\n\n"
        f"模型: {len(ch.models)} 个\n<i>本次测试不会修改冷却状态，只反映联通性。</i>",
        reply_markup=ui.inline_kb(rows),
    )


def on_test_single(chat_id: int, message_id: int, cb_id: str, short: str, idx_str: str) -> None:
    """后台线程测单个模型，不阻塞 polling。"""
    ui.answer_cb(cb_id, "测试已开始")
    name = ui.resolve_code(short)
    ch = _get_channel(name, chat_id)
    if ch is None:
        return
    try:
        idx = int(idx_str)
        m = ch.models[idx]
    except (ValueError, IndexError):
        return
    header = (
        f"🧪 正在测试 [{ui.escape_html(ch.display_name)}] 渠道 "
        f"{ui.escape_html(m['alias'])} 模型…\n（最长 60s，期间可继续操作）"
    )
    sent = ui.send(chat_id, header)
    if not sent or not sent.get("ok"):
        return
    progress_msg_id = sent["result"]["message_id"]

    async def _run():
        ok, _, _, final_text = await _probe_with_progress_async(
            chat_id, progress_msg_id, header, ch, m["real"],
        )
        await _finalize_and_delete(chat_id, progress_msg_id, final_text, ok)

    _spawn_async_task(_run, name=f"chtest-{chat_id}-{idx}")


def on_test_all(chat_id: int, message_id: int, cb_id: str, short: str) -> None:
    """后台线程批量测试已存在渠道的所有模型，不阻塞 polling。"""
    ui.answer_cb(cb_id, "测试已开始")
    name = ui.resolve_code(short)
    ch = _get_channel(name, chat_id)
    if ch is None:
        return
    sent = ui.send(
        chat_id,
        f"🧪 开始测试 [{ui.escape_html(ch.display_name)}] 全部 {len(ch.models)} 个模型…\n"
        "（每个模型最长 60s，期间可继续操作其他菜单）"
    )
    if not sent or not sent.get("ok"):
        return
    progress_msg_id = sent["result"]["message_id"]

    async def _run_all():
        accumulated = ""
        all_ok = True
        for m in ch.models:
            header = (accumulated + "\n\n" if accumulated else "") + (
                f"🧪 正在测试 [{ui.escape_html(ch.display_name)}] 渠道 "
                f"{ui.escape_html(m['alias'])} 模型…"
            )
            ok, elapsed, reason, _ = await _probe_with_progress_async(
                chat_id, progress_msg_id, header, ch, m["real"],
            )
            if not ok:
                all_ok = False
            accumulated = header + (
                f"\n[√] 模型测试成功，耗时: {elapsed}ms" if ok
                else f"\n[×] 模型测试失败，失败原因: {ui.escape_html(reason or '未知错误')}"
            )
        if ch.models:
            await _finalize_and_delete(chat_id, progress_msg_id, accumulated, all_ok)

    _spawn_async_task(_run_all, name=f"chtest-all-{chat_id}")


# ─── 编辑（文本输入） ─────────────────────────────────────────────

def on_edit_menu(chat_id: int, message_id: int, cb_id: str, short: str) -> None:
    st = states.get_state(chat_id)
    if st and st.get("action") in ("ch_edit_models", "ch_edit_model_select", "ch_edit_discovery"):
        states.pop_state(chat_id)
    ui.answer_cb(cb_id)
    name = ui.resolve_code(short)
    ch = _get_channel(name, chat_id)
    if ch is None:
        return
    cc_label = "🎭 切换 CC 伪装（当前: 开）" if ch.cc_mimicry else "🎭 切换 CC 伪装（当前: 关）"
    protocol = _protocol_of(ch)
    rows = [
        [ui.btn("✏ 名称",   f"ch:ename:{short}"),
         ui.btn("✏ URL",    f"ch:eurl:{short}")],
        [ui.btn("✏ API Key", f"ch:ekey:{short}"),
         ui.btn("✏ 模型列表", f"ch:emodels:{short}")],
        [ui.btn(f"⚡ 并发上限（{getattr(ch, 'max_concurrent', 0) or '默认'}）",
                f"ch:emax:{short}"),
         ui.btn("🧩 渠道兼容配置", f"ch:cmp:{short}")],
        [ui.btn(f"🔌 切换协议（当前: {_PROTOCOL_LABEL.get(protocol, protocol)}）",
                f"ch:eproto:{short}")],
    ]
    # openai-* 家族下 CC 伪装按钮无效（内部强制 False），隐藏以减少困惑
    if protocol == "anthropic":
        rows.append([ui.btn(cc_label, f"ch:ecc:{short}")])
    rows.append([ui.btn("◀ 返回详情", f"ch:view:{short}")])
    ui.edit(
        chat_id, message_id,
        f"✏ <b>编辑 [{ui.escape_html(ch.display_name)}]</b>\n\n选择要修改的字段：",
        reply_markup=ui.inline_kb(rows),
    )


def _resolve_compat_channel(short: str):
    name = ui.resolve_code(short)
    ch = _get_channel(name)
    return name, ch


def _render_compat_menu(chat_id: int, message_id: int, short: str) -> None:
    _, ch = _resolve_compat_channel(short)
    if ch is None:
        return
    protocol = _protocol_of(ch)
    temp_on = bool(getattr(ch, "omit_temperature", False))
    thinking_on = bool(getattr(ch, "omit_thinking", False))
    lines = [
        f"🧩 <b>渠道兼容配置 [{ui.escape_html(ch.display_name)}]</b>",
        "",
        "这些设置只修改该渠道的最终上游请求，不影响其他渠道。",
        "能力项的 <b>自动</b> 表示透传；<b>强制</b> 表示由 Parrot 对命中模型主动开启。",
        "",
        f"🌡 剔除 temperature：<code>{'开启' if temp_on else '关闭'}</code>",
        f"🧠 剔除 thinking：<code>{'开启' if thinking_on else '关闭'}</code>",
    ]
    if protocol == "anthropic":
        lines.append(f"🧠 1M 上下文：<code>{_compat_feature_status(ch, '1m')}</code>")
    lines.append(f"⚡ Fast 模式：<code>{_compat_feature_status(ch, 'fast')}</code>")

    rows = [[
        ui.btn(f"🌡 temperature：{'开' if temp_on else '关'}", f"ch:eomit:{short}"),
        ui.btn(f"🧠 thinking：{'开' if thinking_on else '关'}", f"ch:ethink:{short}"),
    ]]
    if protocol == "anthropic":
        rows.append([
            ui.btn("🧠 1M 上下文", f"ch:cf:{short}:1m"),
            ui.btn("⚡ Fast 模式", f"ch:cf:{short}:fast"),
        ])
    else:
        rows.append([ui.btn("⚡ Fast 模式", f"ch:cf:{short}:fast")])
    rows.append([ui.btn("◀ 返回渠道编辑", f"ch:edit:{short}")])
    ui.edit(chat_id, message_id, "\n".join(lines), reply_markup=ui.inline_kb(rows))


def on_compat_menu(chat_id: int, message_id: int, cb_id: str, short: str) -> None:
    ui.answer_cb(cb_id)
    _render_compat_menu(chat_id, message_id, short)


def _compat_model_label(model: dict, selected: bool, all_models: bool) -> str:
    real = str(model.get("real") or "")
    alias = str(model.get("alias") or real)
    display = alias if alias == real else f"{alias} → {real}"
    if len(display) > 48:
        display = display[:45] + "…"
    marker = "○" if all_models else ("✅" if selected else "⬜")
    return f"{marker} {display}"


def _render_compat_feature(
    chat_id: int, message_id: int, short: str, feature: str,
) -> None:
    if feature not in _COMPAT_FEATURES:
        return
    _, ch = _resolve_compat_channel(short)
    if ch is None:
        return
    if feature == "1m" and _protocol_of(ch) != "anthropic":
        _render_compat_menu(chat_id, message_id, short)
        return

    spec = _COMPAT_FEATURES[feature]
    mode, selected_models = _compat_feature_values(ch, feature)
    all_models = not selected_models
    scope = "全部模型（含今后新增）" if all_models else f"仅 {len(selected_models)} 个已选模型"
    if feature == "1m":
        behavior = (
            "自动：只透传下游已经请求的 1M 标志。\n"
            "强制：命中范围时主动加入 <code>context-1m-2025-08-07</code>。"
        )
    else:
        behavior = (
            "自动：只透传下游已经请求的 Fast。\n"
            "强制：Anthropic 写入 <code>speed=fast + fast-mode beta</code>；"
            "OpenAI 写入 <code>service_tier=priority</code>。"
        )
    lines = [
        f"{spec['title']} <b>[{ui.escape_html(ch.display_name)}]</b>",
        "",
        f"当前模式：<code>{'强制' if mode == FORCE_MODE else '自动（透传）'}</code>",
        f"模型范围：<code>{scope}</code>",
        "",
        behavior,
        "未命中范围的模型始终保持自动透传，不会被强制关闭。",
    ]
    if mode != FORCE_MODE:
        lines += ["", "<i>模型范围可预先选择，切到强制模式后生效。</i>"]

    rows = [[
        ui.btn(f"{'●' if mode != FORCE_MODE else '○'} 自动（透传）", f"ch:cm:{short}:{feature}:auto"),
        ui.btn(f"{'●' if mode == FORCE_MODE else '○'} 强制", f"ch:cm:{short}:{feature}:force"),
    ]]
    rows.append([
        ui.btn(
            f"{'●' if all_models else '○'} 全部模型（当前及未来）",
            f"ch:ca:{short}:{feature}",
        )
    ])
    for idx, model in enumerate(ch.models):
        real = str(model.get("real") or "")
        rows.append([
            ui.btn(
                _compat_model_label(model, real in selected_models, all_models),
                f"ch:ct:{short}:{feature}:{idx}",
            )
        ])
    rows.append([ui.btn("◀ 返回兼容配置", f"ch:cmp:{short}")])
    ui.edit(chat_id, message_id, "\n".join(lines), reply_markup=ui.inline_kb(rows))


def on_compat_feature(
    chat_id: int, message_id: int, cb_id: str, short: str, feature: str,
) -> None:
    ui.answer_cb(cb_id)
    _render_compat_feature(chat_id, message_id, short, feature)


def on_compat_feature_mode(
    chat_id: int, message_id: int, cb_id: str,
    short: str, feature: str, mode: str,
) -> None:
    name, ch = _resolve_compat_channel(short)
    if ch is None or feature not in _COMPAT_FEATURES:
        ui.answer_cb(cb_id, "渠道或设置不存在")
        return
    if feature == "1m" and _protocol_of(ch) != "anthropic":
        ui.answer_cb(cb_id, "仅 Anthropic 渠道支持 1M 标志")
        return
    normalized = _normalized_mode(mode)
    spec = _COMPAT_FEATURES[feature]
    _control_update(name, {spec["mode_key"]: normalized}, chat_id)
    ui.answer_cb(cb_id, "已设为强制" if normalized == FORCE_MODE else "已设为自动透传")
    _render_compat_feature(chat_id, message_id, short, feature)


def on_compat_feature_all_models(
    chat_id: int, message_id: int, cb_id: str, short: str, feature: str,
) -> None:
    name, ch = _resolve_compat_channel(short)
    if ch is None or feature not in _COMPAT_FEATURES:
        ui.answer_cb(cb_id, "渠道或设置不存在")
        return
    if feature == "1m" and _protocol_of(ch) != "anthropic":
        ui.answer_cb(cb_id, "仅 Anthropic 渠道支持 1M 标志")
        return
    spec = _COMPAT_FEATURES[feature]
    _control_update(name, {spec["models_key"]: []}, chat_id)
    ui.answer_cb(cb_id, "已设为全部模型")
    _render_compat_feature(chat_id, message_id, short, feature)


def on_compat_feature_toggle_model(
    chat_id: int, message_id: int, cb_id: str,
    short: str, feature: str, idx_text: str,
) -> None:
    name, ch = _resolve_compat_channel(short)
    if ch is None or feature not in _COMPAT_FEATURES:
        ui.answer_cb(cb_id, "渠道或设置不存在")
        return
    if feature == "1m" and _protocol_of(ch) != "anthropic":
        ui.answer_cb(cb_id, "仅 Anthropic 渠道支持 1M 标志")
        return
    try:
        model = ch.models[int(idx_text)]
        real = str(model.get("real") or "").strip()
    except (ValueError, IndexError, TypeError):
        ui.answer_cb(cb_id, "模型不存在")
        return
    if not real:
        ui.answer_cb(cb_id, "模型名为空")
        return

    spec = _COMPAT_FEATURES[feature]
    _, selected = _compat_feature_values(ch, feature)
    if not selected:
        # 从“全部模型”点某个模型时，直接切成“仅此模型”。
        selected = [real]
    elif real in selected:
        if len(selected) == 1:
            ui.answer_cb(cb_id, "至少保留一个；如需全部请点“全部模型”")
            return
        selected = [m for m in selected if m != real]
    else:
        selected.append(real)
    _control_update(name, {spec["models_key"]: selected}, chat_id)
    ui.answer_cb(cb_id, "已更新模型范围")
    _render_compat_feature(chat_id, message_id, short, feature)


def on_edit_protocol(chat_id: int, message_id: int, cb_id: str, short: str) -> None:
    ui.answer_cb(cb_id)
    name = ui.resolve_code(short)
    ch = _get_channel(name, chat_id)
    if ch is None:
        return
    current = _protocol_of(ch)
    api_path = getattr(ch, "api_path", None)
    rows: list[list[dict]] = []
    for proto, _label in PROTOCOL_CHOICES:
        marker = "● " if proto == current else ""
        rows.append([_protocol_button(
            proto, f"ch:seproto:{short}:{proto}", prefix=marker,
        )])
    rows.append([ui.btn("◀ 返回编辑", f"ch:edit:{short}")])
    extra = ""
    if api_path:
        extra = (
            f"\n<i>⚠ 当前渠道带有自定义 apiPath: <code>{ui.escape_html(api_path)}</code>。"
            "若切换到与该路径末段不匹配的协议，系统会拒绝保存；"
            "可在「✏ URL」里先把 baseUrl 改成无后缀的形式，再来切换协议。</i>"
        )
    ui.edit(
        chat_id, message_id,
        f"🔌 <b>切换协议 [{ui.escape_html(ch.display_name)}]</b>\n\n"
        f"当前：{_protocol_body_label(current)}\n\n"
        f"<i>切换到 {ui.family_tag('openai')} 家族会自动关闭 CC 伪装；"
        f"切回 {ui.family_tag('anthropic')} 将恢复。\n"
        "注意：切换协议不自动更新 Base URL / API Key / 模型列表，请按需要另行修改。</i>"
        + extra,
        reply_markup=ui.inline_kb(rows),
    )


def on_edit_url_switch(chat_id: int, message_id: int, cb_id: str, short: str) -> None:
    """冲突解决：用新 URL + 切换协议。"""
    state = states.get_state(chat_id)
    if not state or state.get("action") != "ch_edit_url_confirm":
        ui.answer_cb(cb_id, "会话已过期")
        return
    data = state["data"]
    if data.get("short") != short:
        ui.answer_cb(cb_id, "短码不匹配")
        return
    name = ui.resolve_code(short)
    if not name:
        ui.answer_cb(cb_id, "短码已失效")
        return
    try:
        # 同时更新 baseUrl + apiPath + protocol；显式带 apiPath 让 registry 信任 UI
        _control_update(name, {
            "baseUrl": data["new_base"],
            "apiPath": data["new_path"],
            "protocol": data["detected"],
        })
    except Exception as exc:
        ui.answer_cb(cb_id, "失败")
        ui.send(chat_id, f"❌ 更新失败: <code>{ui.escape_html(str(exc))}</code>")
        return
    states.pop_state(chat_id)
    ui.answer_cb(cb_id, "已更新并切换协议")
    ui.send_result(
        chat_id, "✅ URL 已更新，协议已自动切换",
        extra_rows=[
            [ui.btn("◀ 返回渠道详情", f"ch:view:{short}")],
            [ui.btn("📋 返回渠道列表", "menu:channel")],
        ],
        back_label="🏠 返回主菜单", back_callback="menu:main",
    )


def on_edit_url_basesonly(chat_id: int, message_id: int, cb_id: str, short: str) -> None:
    """冲突解决：只用 baseUrl，清空 apiPath 以适配当前协议。"""
    state = states.get_state(chat_id)
    if not state or state.get("action") != "ch_edit_url_confirm":
        ui.answer_cb(cb_id, "会话已过期")
        return
    data = state["data"]
    if data.get("short") != short:
        ui.answer_cb(cb_id, "短码不匹配")
        return
    name = ui.resolve_code(short)
    if not name:
        ui.answer_cb(cb_id, "短码已失效")
        return
    try:
        # 只留 baseUrl，清空 apiPath（显式传 None）
        _control_update(name, {
            "baseUrl": data["new_base"],
            "apiPath": None,
        })
    except Exception as exc:
        ui.answer_cb(cb_id, "失败")
        ui.send(chat_id, f"❌ 更新失败: <code>{ui.escape_html(str(exc))}</code>")
        return
    states.pop_state(chat_id)
    ui.answer_cb(cb_id, "已保留协议，清空自定义路径")
    ui.send_result(
        chat_id, "✅ URL 已更新（只使用 baseUrl，协议未变）",
        extra_rows=[
            [ui.btn("◀ 返回渠道详情", f"ch:view:{short}")],
            [ui.btn("📋 返回渠道列表", "menu:channel")],
        ],
        back_label="🏠 返回主菜单", back_callback="menu:main",
    )


def on_set_protocol(chat_id: int, message_id: int, cb_id: str, short: str, protocol: str) -> None:
    name = ui.resolve_code(short)
    if not name:
        ui.answer_cb(cb_id, "短码已失效")
        return
    if protocol not in _PROTOCOL_LABEL:
        ui.answer_cb(cb_id, "无效协议")
        return
    try:
        _control_update(name, {"protocol": protocol}, chat_id)
    except Exception as exc:
        ui.answer_cb(cb_id, "切换失败")
        ui.send(chat_id, f"❌ 切换失败: <code>{ui.escape_html(str(exc))}</code>")
        return
    ui.answer_cb(cb_id, f"已切换至 {_PROTOCOL_LABEL[protocol]}")
    on_edit_menu(chat_id, message_id, "-", short)


def _edit_prompt(chat_id: int, message_id: int, short: str, field: str, prompt: str) -> None:
    states.set_state(chat_id, f"ch_edit_{field}", {"short": short})
    ui.edit(chat_id, message_id, prompt,
            reply_markup=ui.inline_kb([[ui.btn("❌ 取消", f"ch:view:{short}")]]))


def on_edit_name(chat_id: int, message_id: int, cb_id: str, short: str) -> None:
    ui.answer_cb(cb_id)
    _edit_prompt(chat_id, message_id, short, "name", "请输入新的渠道名称：")


def on_edit_url(chat_id: int, message_id: int, cb_id: str, short: str) -> None:
    ui.answer_cb(cb_id)
    _edit_prompt(
        chat_id, message_id, short, "url",
        "请输入新的 Base URL（http:// 或 https://）：\n\n"
        "<i>如果上游接口路径非标准（比如智谱 Coding Plan 的 "
        "<code>/api/coding/paas/v4/chat/completions</code>），"
        "直接贴完整调用路径即可，系统会自动识别并拆分；"
        "否则系统会根据协议自动追加 <code>/v1/xxx</code>。</i>",
    )


def on_edit_key(chat_id: int, message_id: int, cb_id: str, short: str) -> None:
    ui.answer_cb(cb_id)
    _edit_prompt(chat_id, message_id, short, "key", "请输入新的 API Key：")


def on_edit_models(chat_id: int, message_id: int, cb_id: str, short: str) -> None:
    from . import channel_wizard
    channel_wizard.edit_start_models(chat_id, message_id, cb_id, short)


def on_edit_max_concurrent(chat_id: int, message_id: int, cb_id: str, short: str) -> None:
    ui.answer_cb(cb_id)
    _edit_prompt(
        chat_id, message_id, short, "max",
        "请输入该渠道的并发上限（整数 ≥0）：\n"
        "• <code>0</code> = 使用全局默认（「⚙ 系统设置 → ⚡ 并发限制」里配的 defaultMaxConcurrent）\n"
        "• 正整数 = 该渠道同时允许最多 N 个在途请求，超出则排队\n\n"
        "例：<code>5</code>",
    )


def on_edit_cc_toggle(chat_id: int, message_id: int, cb_id: str, short: str) -> None:
    name = ui.resolve_code(short)
    ch = _get_channel(name, chat_id)
    if ch is None:
        ui.answer_cb(cb_id, "渠道不存在")
        return
    try:
        _control_update(name, {"cc_mimicry": not ch.cc_mimicry}, chat_id)
    except Exception as exc:
        ui.answer_cb(cb_id, "切换失败")
        ui.send(chat_id, f"❌ 切换失败: {ui.escape_html(str(exc))}")
        return
    ui.answer_cb(cb_id, "已切换")
    on_edit_menu(chat_id, message_id, "-", short)


def on_edit_omit_temperature_toggle(
    chat_id: int, message_id: int, cb_id: str, short: str,
) -> None:
    name = ui.resolve_code(short)
    ch = _get_channel(name, chat_id)
    if ch is None:
        ui.answer_cb(cb_id, "渠道不存在")
        return
    current = bool(getattr(ch, "omit_temperature", False))
    try:
        _control_update(name, {"omitTemperature": not current}, chat_id)
    except Exception as exc:
        ui.answer_cb(cb_id, "切换失败")
        ui.send(chat_id, f"❌ 切换失败: {ui.escape_html(str(exc))}")
        return
    ui.answer_cb(cb_id, "已切换")
    _render_compat_menu(chat_id, message_id, short)


def on_edit_omit_thinking_toggle(
    chat_id: int, message_id: int, cb_id: str, short: str,
) -> None:
    name = ui.resolve_code(short)
    ch = _get_channel(name, chat_id)
    if ch is None:
        ui.answer_cb(cb_id, "渠道不存在")
        return
    current = bool(getattr(ch, "omit_thinking", False))
    try:
        _control_update(name, {"omitThinking": not current}, chat_id)
    except Exception as exc:
        ui.answer_cb(cb_id, "切换失败")
        ui.send(chat_id, f"❌ 切换失败: {ui.escape_html(str(exc))}")
        return
    ui.answer_cb(cb_id, "已切换")
    _render_compat_menu(chat_id, message_id, short)


def _do_edit(chat_id: int, short: str, field: str, value: Any) -> tuple[bool, str]:
    name = ui.resolve_code(short)
    if not name:
        return False, "短码已失效"
    try:
        patch = {field: value}
        if field == "name":
            patch = {"name": value}
        elif field == "baseUrl":
            patch = {"baseUrl": value}
        elif field == "apiKey":
            patch = {"apiKey": value}
        elif field == "models":
            patch = {"models": value}
        elif field == "maxConcurrent":
            patch = {"maxConcurrent": value}
        _control_update(name, patch, chat_id)
    except Exception as exc:
        return False, str(exc)
    return True, patch.get("name", name) if field == "name" else name


def handle_edit_text(chat_id: int, action: str, text: str) -> bool:
    state = states.get_state(chat_id)
    if state is None:
        return False
    short = (state.get("data") or {}).get("short", "")

    def _ok_result(msg: str, target_short: str) -> None:
        ui.send_result(
            chat_id, msg,
            extra_rows=[
                [ui.btn("◀ 返回渠道详情", f"ch:view:{target_short}")],
                [ui.btn("📋 返回渠道列表", "menu:channel")],
            ],
            back_label="🏠 返回主菜单", back_callback="menu:main",
        )

    if action == "ch_edit_name":
        new_name = (text or "").strip()
        if not new_name:
            ui.send(chat_id, "❌ 名称不能为空，请重新输入：")
            return True
        if len(new_name) > 64:
            ui.send(chat_id, "❌ 名称过长（上限 64 字符），请重新输入：")
            return True
        ok, result = _do_edit(chat_id, short, "name", new_name)
        if not ok:
            ui.send(chat_id, f"❌ {ui.escape_html(result)}")
            return True
        states.pop_state(chat_id)
        new_short = ui.register_code(new_name)   # 旧短码失效，新短码生成
        _ok_result(f"✅ 名称已改为 <code>{ui.escape_html(new_name)}</code>", new_short)
        return True
    if action == "ch_edit_url":
        url = (text or "").strip().rstrip("/")
        if not (url.startswith("http://") or url.startswith("https://")):
            ui.send(chat_id, "❌ URL 需以 http:// 或 https:// 开头，请重新输入：")
            return True
        # 先判断是否需要进入冲突解决：先 split，看识别出的协议与当前 channel 协议
        try:
            split_base, split_path, _ = _parse_url_for_tg(url)
        except ValueError as exc:
            ui.send(chat_id, f"❌ URL 无效：{ui.escape_html(str(exc))}")
            return True
        ch = _get_channel(ui.resolve_code(short), chat_id)
        current_proto = _protocol_of(ch) if ch else "anthropic"
        detected = _parse_url_for_tg(url)[2] if split_path else None
        if split_path and detected and detected != current_proto:
            # 冲突：记下候选 url + 两个分支信息，让用户按钮选
            states.set_state(chat_id, "ch_edit_url_confirm", {
                "short": short,
                "url": url,
                "new_base": split_base,
                "new_path": split_path,
                "detected": detected,
                "current_proto": current_proto,
            })
            current_label = _PROTOCOL_LABEL.get(current_proto, current_proto)
            detected_label = _PROTOCOL_LABEL.get(detected, detected)
            ui.send(
                chat_id,
                "⚠ <b>协议与新 URL 路径不匹配</b>\n\n"
                f"新 URL 路径：<code>{ui.escape_html(split_path)}</code>\n"
                f"路径对应协议：<b>{ui.escape_html(detected_label)}</b>\n"
                f"当前渠道协议：<code>{ui.escape_html(current_label)}</code>\n\n"
                "如何处理？",
                reply_markup=ui.inline_kb([
                    [ui.btn(f"✅ 更新 URL 并切换协议为 {detected_label}",
                            f"ch:eurl_switch:{short}")],
                    [ui.btn(f"⚠ 保持 {current_label}，只保留 baseUrl（清空路径）",
                            f"ch:eurl_basesonly:{short}")],
                    [ui.btn("❌ 取消", f"ch:edit:{short}")],
                ]),
            )
            return True
        # 无冲突：直接交给 registry（它会自动联动 apiPath）
        ok, result = _do_edit(chat_id, short, "baseUrl", url)
        if not ok:
            ui.send(chat_id, f"❌ {ui.escape_html(result)}")
            return True
        states.pop_state(chat_id)
        _ok_result("✅ URL 已更新", short)
        return True
    if action == "ch_edit_key":
        key = (text or "").strip()
        if len(key) < 5:
            ui.send(chat_id, "❌ API Key 过短，请重新输入：")
            return True
        ok, result = _do_edit(chat_id, short, "apiKey", key)
        if not ok:
            ui.send(chat_id, f"❌ {ui.escape_html(result)}")
            return True
        states.pop_state(chat_id)
        _ok_result("✅ API Key 已更新", short)
        return True
    if action == "ch_edit_max":
        try:
            v = int((text or "").strip())
            if v < 0:
                raise ValueError
        except ValueError:
            ui.send(chat_id, "❌ 需要非负整数，请重新输入：")
            return True
        ok, result = _do_edit(chat_id, short, "maxConcurrent", v)
        if not ok:
            ui.send(chat_id, f"❌ {ui.escape_html(result)}")
            return True
        states.pop_state(chat_id)
        label = "默认" if v == 0 else str(v)
        _ok_result(f"✅ 并发上限已更新为 <code>{label}</code>", short)
        return True
    if action == "ch_edit_models":
        try:
            models = _parse_models_for_tg(text or "")
        except ValueError as exc:
            ui.send(chat_id, f"❌ {ui.escape_html(str(exc))}\n请重新输入：")
            return True
        ok, result = _do_edit(chat_id, short, "models", models)
        if not ok:
            ui.send(chat_id, f"❌ {ui.escape_html(result)}")
            return True
        states.pop_state(chat_id)
        _ok_result(f"✅ 模型列表已更新（{len(models)} 个）", short)
        return True
    return False


# 分级 provider / models discovery 向导覆盖旧的手填实现；保留本文件中的测试/保存流程。
from . import channel_wizard as _channel_wizard
wiz_on_name_input = _channel_wizard.wiz_on_name_input
wiz_on_url_input = _channel_wizard.wiz_on_url_input
wiz_on_protocol_select = _channel_wizard.wiz_on_protocol_select
wiz_on_key_input = _channel_wizard.wiz_on_key_input
wiz_on_models_input = _channel_wizard.wiz_on_models_input
wiz_back_to_url = _channel_wizard.wiz_back_to_url
wiz_back_to_models = _channel_wizard.wiz_back_to_models
_wiz_test_kb = _channel_wizard.test_kb

# ─── 路由分发 ─────────────────────────────────────────────────────

def handle_callback(chat_id: int, message_id: int, cb_id: str, data: str) -> bool:
    if data == "menu:channel":
        show(chat_id, message_id, cb_id)
        return True
    if data.startswith("ch:page:"):
        payload = data[len("ch:page:"):]
        if payload == "noop":
            ui.answer_cb(cb_id)
            return True
        show(chat_id, message_id, cb_id, page=_parse_page_payload(payload))
        return True
    if data.startswith("ch:sort:"):
        on_sort_start(chat_id, message_id, cb_id, page=_parse_page_payload(data[len("ch:sort:"):]))
        return True
    if data.startswith("ch:sort_sel:"):
        on_sort_select(chat_id, message_id, cb_id, data.split(":", 2)[2]); return True
    if data.startswith("ch:sort_mv:"):
        on_sort_move(chat_id, message_id, cb_id, data.split(":", 2)[2]); return True
    if data == "ch:sort_reset":
        on_sort_reset(chat_id, message_id, cb_id); return True
    if data == "ch:sort_save":
        on_sort_save(chat_id, message_id, cb_id); return True
    if data == "ch:sort_cancel":
        on_sort_cancel(chat_id, message_id, cb_id); return True
    if data.startswith("ch:clear_errors_all"):
        payload = data[len("ch:clear_errors_all"):].lstrip(":")
        on_clear_errors_all(chat_id, message_id, cb_id, page=_parse_page_payload(payload)); return True
    if data.startswith("ch:clear_affinity_all"):
        payload = data[len("ch:clear_affinity_all"):].lstrip(":")
        on_clear_affinity_all(chat_id, message_id, cb_id, page=_parse_page_payload(payload)); return True

    # 向导
    if data == "chw:start":  wiz_start(chat_id, message_id, cb_id); return True
    if data == "chw:cancel": wiz_cancel(chat_id, message_id, cb_id); return True
    if data == "chw:noop": ui.answer_cb(cb_id); return True
    if data.startswith("chw:brands:"):
        _channel_wizard.wiz_show_brands(chat_id, message_id, cb_id, int(data.rsplit(":", 1)[1])); return True
    if data.startswith("chw:brand:"):
        parts = data.split(":"); _channel_wizard.wiz_select_brand(chat_id, message_id, cb_id, int(parts[2]), int(parts[3])); return True
    if data.startswith("chw:preset:"):
        _channel_wizard.wiz_select_preset(chat_id, message_id, cb_id, int(data.rsplit(":", 1)[1])); return True
    if data == "chw:preset_back": _channel_wizard.wiz_preset_back(chat_id, message_id, cb_id); return True
    if data == "chw:manual": _channel_wizard.wiz_manual(chat_id, message_id, cb_id); return True
    if data == "chw:key_back": _channel_wizard.wiz_key_back(chat_id, message_id, cb_id); return True
    if data == "chw:discover_retry": _channel_wizard.wiz_discovery_retry(chat_id, message_id, cb_id); return True
    if data.startswith("chw:mp:"):
        _channel_wizard.wiz_model_page(chat_id, message_id, cb_id, int(data.rsplit(":", 1)[1])); return True
    if data.startswith("chw:mt:"):
        parts = data.split(":"); _channel_wizard.wiz_model_toggle(chat_id, message_id, cb_id, int(parts[2]), int(parts[3])); return True
    if data == "chw:mall": _channel_wizard.wiz_model_bulk(chat_id, message_id, cb_id, False); return True
    if data == "chw:minvert": _channel_wizard.wiz_model_bulk(chat_id, message_id, cb_id, True); return True
    if data == "chw:mconfirm": _channel_wizard.wiz_model_confirm(chat_id, message_id, cb_id); return True
    if data.startswith("chw:tp:"):
        _channel_wizard.wiz_test_page(chat_id, message_id, cb_id, int(data.rsplit(":", 1)[1])); return True
    if data == "chw:back":   wiz_back_to_models(chat_id, message_id, cb_id); return True
    if data == "chw:test_all": wiz_test_all(chat_id, message_id, cb_id); return True
    if data == "chw:skip_test": wiz_skip_test(chat_id, message_id, cb_id); return True
    if data == "chw:save":   wiz_save(chat_id, message_id, cb_id); return True
    if data.startswith("chw:test:"):
        wiz_test_single(chat_id, message_id, cb_id, data.split(":", 2)[2]); return True
    if data.startswith("chw:proto_adopt:"):
        wiz_proto_adopt(chat_id, message_id, cb_id, data.split(":", 2)[2]); return True
    if data.startswith("chw:proto_force:"):
        wiz_proto_force(chat_id, message_id, cb_id, data.split(":", 2)[2]); return True
    if data == "chw:back_to_url":
        wiz_back_to_url(chat_id, message_id, cb_id); return True
    if data.startswith("chw:proto:"):
        wiz_on_protocol_select(chat_id, message_id, cb_id, data.split(":", 2)[2]); return True

    # 渠道详情相关
    if data.startswith("ch:usage:"):
        on_usage_refresh(chat_id, message_id, cb_id, data.split(":", 2)[2]); return True
    if data.startswith("ch:view:"):
        on_view(chat_id, message_id, cb_id, data.split(":", 2)[2]); return True
    if data.startswith("ch:toggle:"):
        on_toggle(chat_id, message_id, cb_id, data.split(":", 2)[2]); return True
    if data.startswith("ch:clear_errors:"):
        on_clear_errors(chat_id, message_id, cb_id, data.split(":", 2)[2]); return True
    if data.startswith("ch:clear_affinity:"):
        on_clear_affinity(chat_id, message_id, cb_id, data.split(":", 2)[2]); return True
    if data.startswith("ch:del_exec:"):
        on_delete_exec(chat_id, message_id, cb_id, data.split(":", 2)[2]); return True
    if data.startswith("ch:del:"):
        on_delete_ask(chat_id, message_id, cb_id, data.split(":", 2)[2]); return True

    # 测试（已存在渠道）
    if data.startswith("ch:test:"):
        on_test_panel(chat_id, message_id, cb_id, data.split(":", 2)[2]); return True
    if data.startswith("ch:t1:"):
        parts = data.split(":")
        if len(parts) >= 4:
            on_test_single(chat_id, message_id, cb_id, parts[2], parts[3]); return True
    if data.startswith("ch:tall:"):
        on_test_all(chat_id, message_id, cb_id, data.split(":", 2)[2]); return True

    # 编辑
    if data.startswith("ch:edit:"):
        on_edit_menu(chat_id, message_id, cb_id, data.split(":", 2)[2]); return True
    if data.startswith("ch:ename:"):
        on_edit_name(chat_id, message_id, cb_id, data.split(":", 2)[2]); return True
    if data.startswith("ch:eurl_switch:"):
        on_edit_url_switch(chat_id, message_id, cb_id, data.split(":", 2)[2]); return True
    if data.startswith("ch:eurl_basesonly:"):
        on_edit_url_basesonly(chat_id, message_id, cb_id, data.split(":", 2)[2]); return True
    if data.startswith("ch:eurl:"):
        on_edit_url(chat_id, message_id, cb_id, data.split(":", 2)[2]); return True
    if data.startswith("ch:ekey:"):
        on_edit_key(chat_id, message_id, cb_id, data.split(":", 2)[2]); return True
    if data.startswith("ch:emodels:"):
        on_edit_models(chat_id, message_id, cb_id, data.split(":", 2)[2]); return True
    if data == "ch:mdl:noop":
        ui.answer_cb(cb_id); return True
    if data == "ch:mdl:all":
        _channel_wizard.edit_model_bulk(chat_id, message_id, cb_id, False); return True
    if data == "ch:mdl:inv":
        _channel_wizard.edit_model_bulk(chat_id, message_id, cb_id, True); return True
    if data == "ch:mdl:ok":
        _channel_wizard.edit_model_confirm(chat_id, message_id, cb_id); return True
    if data == "ch:mdl:manual":
        _channel_wizard.edit_model_manual(chat_id, message_id, cb_id); return True
    if data == "ch:mdl:retry":
        _channel_wizard.edit_discovery_retry(chat_id, message_id, cb_id); return True
    if data == "ch:mdl:backsel":
        _channel_wizard.edit_model_back_select(chat_id, message_id, cb_id); return True
    if data.startswith("ch:mdl:p:"):
        _channel_wizard.edit_model_page(chat_id, message_id, cb_id, int(data.rsplit(":", 1)[1])); return True
    if data.startswith("ch:mdl:t:"):
        parts = data.split(":")
        _channel_wizard.edit_model_toggle(chat_id, message_id, cb_id, int(parts[3]), int(parts[4])); return True
    if data.startswith("ch:ecc:"):
        on_edit_cc_toggle(chat_id, message_id, cb_id, data.split(":", 2)[2]); return True
    if data.startswith("ch:cmp:"):
        on_compat_menu(chat_id, message_id, cb_id, data.split(":", 2)[2]); return True
    if data.startswith("ch:cf:"):
        parts = data.split(":")
        if len(parts) == 4:
            on_compat_feature(chat_id, message_id, cb_id, parts[2], parts[3]); return True
    if data.startswith("ch:cm:"):
        parts = data.split(":")
        if len(parts) == 5:
            on_compat_feature_mode(chat_id, message_id, cb_id, parts[2], parts[3], parts[4]); return True
    if data.startswith("ch:ca:"):
        parts = data.split(":")
        if len(parts) == 4:
            on_compat_feature_all_models(chat_id, message_id, cb_id, parts[2], parts[3]); return True
    if data.startswith("ch:ct:"):
        parts = data.split(":")
        if len(parts) == 5:
            on_compat_feature_toggle_model(chat_id, message_id, cb_id, parts[2], parts[3], parts[4]); return True
    if data.startswith("ch:eomit:"):
        on_edit_omit_temperature_toggle(chat_id, message_id, cb_id, data.split(":", 2)[2]); return True
    if data.startswith("ch:ethink:"):
        on_edit_omit_thinking_toggle(chat_id, message_id, cb_id, data.split(":", 2)[2]); return True
    if data.startswith("ch:emax:"):
        on_edit_max_concurrent(chat_id, message_id, cb_id, data.split(":", 2)[2]); return True
    if data.startswith("ch:eproto:"):
        on_edit_protocol(chat_id, message_id, cb_id, data.split(":", 2)[2]); return True
    if data.startswith("ch:seproto:"):
        parts = data.split(":")
        if len(parts) >= 4:
            on_set_protocol(chat_id, message_id, cb_id, parts[2], parts[3]); return True

    return False


def handle_text_state(chat_id: int, action: str, text: str) -> bool:
    if action == "ch_wiz_name":
        wiz_on_name_input(chat_id, text); return True
    if action == "ch_wiz_url":
        wiz_on_url_input(chat_id, text); return True
    if action == "ch_wiz_key":
        wiz_on_key_input(chat_id, text); return True
    if action == "ch_wiz_models":
        wiz_on_models_input(chat_id, text); return True
    if action.startswith("ch_edit_"):
        return handle_edit_text(chat_id, action, text)
    return False
