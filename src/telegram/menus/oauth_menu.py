"""OAuth 多账户管理菜单。

callback_data 前缀：`oa:...`

状态机 action（Claude）：
  - `oa_login_code`：等待用户粘贴 PKCE 登录页返回的 code#state
  - `oa_set_json` ：等待用户粘贴 OAuth JSON（access_token/refresh_token/...）
状态机 action（OpenAI）：
  - `oa_openai_code`          ：等待用户粘贴 Codex CLI 登录后的回调 URL
  - `oa_openai_rt`            ：等待用户粘贴 refresh_token 字符串
  - `oa_openai_import`        ：等待用户上传/粘贴 Sub2API / CPA 导出内容
  - `oa_openai_import_confirm`：等待用户确认批量导入
状态机 action（xAI）：
  - `oa_xai_code`             ：等待用户粘贴 xAI / Grok OAuth 回调 URL
  - `oa_xai_rt`               ：等待用户粘贴 refresh_token 字符串
状态机 action（Antigravity）：
  - `oa_antigravity_code`     ：等待用户粘贴 Google / Antigravity 回调 URL
状态机 action（Cursor）：
  - `oa_cursor_login`         ：保存浏览器 PKCE 轮询会话，等待“已登录”按钮

注意：本模块所有 OAuth 远端交互都走 `oauth_manager` / `src.oauth.*`，已经有
mockMode 保护（`config.oauth.mockMode=true` 或 env DISABLE_OAUTH_NETWORK_CALLS=1）。
"""

from __future__ import annotations

from src import safe_diagnostics

import asyncio
import calendar
import concurrent.futures
import hashlib
import json
import math
import re
import secrets
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Optional
from urllib.parse import parse_qs, urlparse

from ... import model_names, quota_errors
from ...cooldown import ACCOUNT_SCOPE, describe_account_pause, is_account_restriction
from ...oauth import openai as openai_provider
from ...oauth.plan_labels import openai_plan_label, xai_plan_label
from ...management_control.oauth import CchMode, OAuthUsageDisplayMode
from ...management_control.oauth.menu_bridge import (
    OpenAIImportParseError,
    account_key as _account_key,
    antigravity_provider,
    control as oauth_control,
    notifier,
    oauth_errors,
    openai_account_identity_parts as _openai_identity_parts,
    openai_workspace_id as _openai_workspace_id,
    parse_openai_import_payload,
    split_account_key as _split_ak,
    status_monitor,
    telegram_context as _management_context,
    update_checker,
)
from .. import menu_cache, states, ui
from . import oauth_add_session as add_session
from . import main as main_menu
from . import workbuddy_oauth_menu as workbuddy_menu
from . import zhipu_oauth_menu as zhipu_menu
from . import qoder_oauth_menu as qoder_menu
from .sort_primitives import (
    move_bottom as _move_bottom,
    move_down as _move_down,
    move_top as _move_top,
    move_up as _move_up,
    split_number_rows as _split_number_rows,
)


_BJT = timezone(timedelta(hours=8))
_DETAIL_RENDER_CONTEXT = threading.local()




def _resolve_to_account_key(resolved):
    """short code 解析后可能是 account_key 或纯 email（历史/测试遗留）。
    纯 email 时回查 config 自动补 provider。"""
    if resolved is None:
        return None
    return oauth_control.resolve_account_id_or_none(resolved)


def _account_key_from_short(short: str) -> str | None:
    """Resolve an OAuth account code even after a process restart.

    ``ui.register_code`` is deterministic but its reverse map is in-memory.  Old
    Telegram messages survive restarts, so reconstruct the mapping from current
    account keys instead of falsely reporting that the account was deleted.
    """
    account_key = _resolve_to_account_key(ui.resolve_code(str(short or "")))
    if account_key and oauth_control.account_snapshot(account_key) is not None:
        return account_key
    wanted = str(short or "")
    for account in oauth_control.account_entries_snapshot():
        candidate = oauth_control.account_id_from_entry(account)
        if ui.register_code(candidate) == wanted:
            return candidate
        email = str(account.get("email") or "")
        if email and ui.register_code(email) == wanted:
            return oauth_control.account_id_from_entry(account)
    return None


def _account_display(acc: dict) -> str:
    if oauth_control.provider_of_snapshot(acc) == "zhipu":
        return zhipu_menu.account_display(acc)
    return str(acc.get("label") or acc.get("email") or "?")


def _account_email(account_key: str) -> str:
    acc = oauth_control.account_snapshot(account_key)
    if acc is not None:
        return str(acc.get("email") or "")
    return oauth_control.account_email_snapshot(account_key)


def _openai_same_email_count(acc: dict) -> int:
    """OpenAI 同邮箱 workspace 数；只用于决定 UI 是否需要消歧标签。"""
    if oauth_control.provider_of_snapshot(acc) != "openai":
        return 0
    email = str(acc.get("email") or "")
    return sum(
        1 for item in oauth_control.account_entries_snapshot()
        if oauth_control.provider_of_snapshot(item) == "openai"
        and str(item.get("email") or "") == email
    )


def _openai_workspace_label(acc: dict, *, html: bool = True, force: bool = False) -> str:
    """Human-facing OpenAI disambiguation label.

    只在同邮箱多个 workspace 时补一个极短标签。默认不展示内部 workspace id。
    """
    if oauth_control.provider_of_snapshot(acc) != "openai":
        return ""
    if not force and _openai_same_email_count(acc) <= 1:
        return ""
    name = str(acc.get("workspace_name") or "").strip()
    wtype = str(acc.get("workspace_type") or "").strip()
    plan = str(acc.get("plan_type") or "").strip()
    # OpenAI may return Team workspaces with a generic name of "Personal".
    # Keep the account type visible instead of showing a misleading Personal
    # workspace label. Curated names such as SP/AU/UK/IN/AU2 still win.
    if name and not (name.lower() == "personal" and "team" in f"{wtype} {plan}".lower()):
        text = name
    elif wtype:
        text = wtype
    else:
        text = "workspace"
    return ui.escape_html(text) if html else text

# ─── 辅助：异步调用在线程里运行 ───────────────────────────────────

def _run_sync(coro):
    """在 TG 线程里阻塞跑一个 async 函数。"""
    try:
        return asyncio.run(coro)
    except Exception as exc:
        return exc


def _message_id_from_response(response) -> int | None:
    if not isinstance(response, dict):
        return None
    payload = response.get("result") if isinstance(response.get("result"), dict) else response
    try:
        return int(payload.get("message_id")) if payload.get("message_id") is not None else None
    except (TypeError, ValueError):
        return None


def _foreground_account_model_sync(
    chat_id: int, account_key: str, *, provider: str, label: str,
    post_save: dict | None = None, entry: dict | None = None,
    usage: dict | None = None, message_id: int | None = None,
) -> dict:
    """Show progress and wait at most 20s without cancelling the 45s worker."""
    from ...notifications import subjects
    from ...notifications.operations import present
    notification_subject = subjects.account(account_key)
    progress = (
        ("🔄 <b>正在同步模型及元数据，请稍候…</b>\n\n" if provider == "zhipu" else "🔄 <b>正在同步模型，请稍候…</b>\n\n")
        + f"类型: <code>{ui.escape_html(notifier.provider_label(provider))}</code>\n"
        f"账户: <code>{ui.escape_html(label)}</code>"
    )
    progress_id = message_id
    if progress_id is None:
        progress_id = _message_id_from_response(ui.send(chat_id, progress))
    else:
        ui.edit(chat_id, progress_id, progress)

    if post_save is None:
        context = _management_context(chat_id)
        if entry is None:
            # Compatibility for model-sync-only callers; orchestration still
            # belongs to Control while this helper only renders progress.
            post_save = oauth_control.start_post_save_model_sync(context, account_key)
        else:
            post_save = oauth_control.run_post_save_account_effects(
                context, account_key, entry, usage=usage,
            )
    selection_before = post_save.get("model_selection_before") or {}
    future = post_save.get("model_sync_future")
    if future is None:
        # The frozen helper invoked selection/submit inline, so a failure before
        # a Future existed escaped to the provider's save/overwrite error flow.
        # Only failures from Future.result() belong to the asynchronous warning.
        launch_error = post_save.get("model_sync_error")
        if isinstance(launch_error, BaseException):
            raise launch_error
        raise RuntimeError(str(launch_error or "model sync did not start"))

    def finish(timeout_s=None) -> None:
        try:
            result = future.result(timeout=oauth_control.model_sync_foreground_timeout_seconds() if timeout_s is None else timeout_s)
        except concurrent.futures.TimeoutError:
            result = {"action": "error" if future.done() else "foreground_timeout", "account_key": account_key, "error": "timeout"}
        except Exception as exc:
            result = {"action": "error", "account_key": account_key, "error": safe_diagnostics.summary(exc, operation="oauth_management", stage="finish")}

        if subjects.current(notification_subject) is None:
            return  # deleted/replaced while waiting: never update a new incarnation's UI
        action = str(result.get("action") or "error")
        stages = [{"name": "账户保存", "status": "succeeded"},
                  {"name": "模型目录", "status": "succeeded" if action in {"updated", "not_modified"} else "running" if action == "foreground_timeout" else "failed"}]
        if result.get("models") is not None:
            stages[-1]["count"] = int(result["models"])
        if provider == "zhipu":
            stages.append({"name": "额度快照", "status": "failed" if post_save.get("usage_error") else "succeeded" if post_save.get("usage") is not None else "unknown"})
            stages.append({"name": "元数据", "status": (result.get("metadata_sync") or {}).get("status") or "unknown"})
        present(chat_id, progress_id, notification_subject, operation="登录/导入后模型初始化", stages=stages)
        if action == "foreground_timeout":
            # Reuse the original worker; completion updates this progress
            # message without starting another fetch or requiring a click.
            future.add_done_callback(lambda _done: finish(timeout_s=0))

    # Never hold the single Telegram polling/update thread during the 20-second
    # UX window.  This worker owns only the progress message; config was saved
    # before this helper was called and the underlying refresh has its own 45s bound.
    threading.Thread(target=finish, daemon=True, name="oauth-model-sync-ui").start()
    return {
        "action": "started",
        "account_key": account_key,
        "future": future,
        "post_save": post_save,
    }


def _overwrite_summary(entry: dict) -> str:
    provider = oauth_control.provider_of_snapshot(entry)
    label = str(entry.get("label") or entry.get("email") or "?")
    lines = [
        "检测到相同身份的 OAuth 账户。是否用本次登录结果覆盖凭据和最新资料？",
        "",
        f"类型: <code>{ui.escape_html(provider)}</code>",
        f"账户: <code>{ui.escape_html(label)}</code>",
    ]
    if provider == "openai":
        workspace = entry.get("workspace_name") or entry.get("workspace_type") or entry.get("workspace_id")
        if workspace:
            lines.append(f"工作区: <code>{ui.escape_html(str(workspace))}</code>")
    if provider == "antigravity":
        project_id = str(entry.get("project_id") or entry.get("projectId") or "").strip()
        if project_id:
            lines.append(f"Project: <code>{ui.escape_html(project_id)}</code>")
    plan = entry.get("plan_type")
    if plan:
        label = openai_plan_label(plan) if provider == "openai" else str(plan)
        lines.append(f"套餐: <code>{ui.escape_html(label)}</code>")
    lines.extend(("", "取消或会话过期不会修改现有账户。"))
    return "\n".join(lines)


def _persist_new_or_stage_overwrite(
    chat_id: int, entry: dict, *, source: str, usage: dict | None = None,
    message_id: int | None = None, relogin: dict | None = None,
) -> str:
    """Add a new identity, or stage an exact-identity (optionally bound) overwrite."""
    provider = oauth_control.provider_of_snapshot(entry)
    if provider == "openai" and not _openai_workspace_id(entry):
        raise ValueError("OpenAI token 缺少 workspace identity，无法安全判断账户")
    duplicate = oauth_control.prepare_account_save(_management_context(chat_id), entry)
    if relogin and (duplicate is None or duplicate[0] != relogin["target_key"]
                    or duplicate[1] != relogin["account"]):
        raise ValueError("登录身份与原账户不匹配，或原账户已变化；未修改或新增任何账户")
    if duplicate is None:
        added = oauth_control.add_account_entry(
            _management_context(chat_id), entry, usage=usage, defer_post_save=True,
        )
        if added.get("status") != "added":
            raise RuntimeError("账户在保存前已并发出现，请重新登录确认")
        key = _account_key(entry)
        _foreground_account_model_sync(
            chat_id, key, provider=provider,
            label=str(entry.get("label") or entry.get("email") or key),
            entry=entry, usage=usage, message_id=message_id,
        )
        return "added"
    target_key, _snapshot = duplicate
    nonce = secrets.token_urlsafe(12)
    states.set_state(chat_id, "oa_oauth_overwrite_confirm", {
        "nonce": nonce,
        "target_key": target_key,
        "provider": oauth_control.provider_of_snapshot(entry),
        "entry": entry,
        "source": source,
        "usage": usage,
        **({"relogin": relogin} if relogin else {}),
    })
    markup = ui.inline_kb([[
        ui.btn("✅ 覆盖", f"oa:overwrite:confirm:{nonce}"),
        ui.btn("❌ 取消", f"oa:overwrite:cancel:{nonce}"),
    ]])
    text = _overwrite_summary(entry)
    if message_id is None:
        ui.send_result(chat_id, text, extra_rows=[[
            ui.btn("✅ 覆盖", f"oa:overwrite:confirm:{nonce}"),
            ui.btn("❌ 取消", f"oa:overwrite:cancel:{nonce}"),
        ]], **_login_nav(relogin))
    else:
        ui.edit(chat_id, message_id, text, reply_markup=markup)
    return "staged"


def _overwrite_state(chat_id: int, nonce: str, *, consume: bool) -> dict | None:
    state = states.get_state(chat_id)
    if not state or state.get("action") != "oa_oauth_overwrite_confirm":
        return None
    data = state.get("data") or {}
    if not secrets.compare_digest(str(data.get("nonce") or ""), str(nonce or "")):
        return None
    if consume:
        state = states.pop_state(chat_id)
        return (state or {}).get("data") or None
    return data


def on_oauth_overwrite_cancel(chat_id: int, message_id: int, cb_id: str, nonce: str) -> None:
    data = _overwrite_state(chat_id, nonce, consume=True)
    if data is None:
        ui.answer_cb(cb_id, "确认会话已失效，请重新登录", show_alert=True)
        return
    if data.get("relogin"):
        return _return_from_relogin(chat_id, message_id, cb_id, data["relogin"]["payload"])
    ui.answer_cb(cb_id, "已取消")
    ui.edit(chat_id, message_id, "✅ 已取消覆盖，现有账户未作任何修改。",
            reply_markup=ui.inline_kb([[ui.btn("◀ 返回新增账户", "oa:add")]]))


@add_session.resume
def on_oauth_overwrite_confirm(chat_id: int, message_id: int, cb_id: str, nonce: str) -> None:
    from ...management_control.errors import ManagementError

    data = _overwrite_state(chat_id, nonce, consume=False)
    if data is None:
        ui.answer_cb(cb_id, "确认会话已失效，请重新登录", show_alert=True)
        return
    entry = data.get("entry") or {}
    provider = str(data.get("provider") or oauth_control.provider_of_snapshot(entry))
    if provider == "antigravity" and not _antigravity_oauth_channel_enabled():
        ui.answer_cb(cb_id, _ANTIGRAVITY_DISABLED_ALERT, show_alert=True)
        return
    # Consume before touching config so double-click can never repeat a replace.
    states.pop_state(chat_id)
    target_key = str(data.get("target_key") or "")
    usage = data.get("usage")
    try:
        result = oauth_control.replace_account_entry(
            _management_context(chat_id), target_key, entry, usage=usage,
            defer_post_save=True,
            **({"expected_account": data["relogin"]["account"]} if data.get("relogin") else {}),
        )
    except ManagementError as exc:
        ui.answer_cb(cb_id, str(exc), show_alert=True)
        return
    if result.get("status") != "replaced":
        ui.answer_cb(cb_id, "账户已变化，请重新登录", show_alert=True)
        ui.edit(chat_id, message_id, "❌ 目标账户已消失或身份发生变化；未写入本次登录结果。",
                reply_markup=ui.inline_kb([[ui.btn("◀ 返回账户", _login_cancel(data["relogin"])) if data.get("relogin") else ui.btn("◀ 重新登录", "oa:add")]]))
        return
    sync_result = _foreground_account_model_sync(
        chat_id, target_key, provider=provider,
        label=str(entry.get("label") or entry.get("email") or target_key),
        entry=entry, usage=usage, message_id=message_id,
    )
    post_save = sync_result.get("post_save") if isinstance(sync_result, dict) else {}
    quota_note = ""
    if post_save.get("usage_error") is not None:
        if provider == "cursor":
            quota_note = "\n⚠️ 新额度快照保存失败，可稍后手动刷新。"
        elif provider == "openai":
            quota_note = "\n⚠️ 新额度快照获取失败，可稍后手动刷新。"
    ui.answer_cb(cb_id, "覆盖成功")
    ui.edit(
        chat_id, message_id,
        f"✅ {_provider_tag(provider)} <b>OAuth 账户已覆盖</b>\n\n"
        f"账户: <code>{ui.escape_html(str(entry.get('label') or entry.get('email') or '?'))}</code>\n"
        "账户主键、历史统计、优先级和用户设置均保持不变。" + quota_note,
        reply_markup=ui.inline_kb([[ui.btn("◀ 返回账户", "oa:view:" + data["relogin"]["payload"])]] if data.get("relogin") else [[ui.btn("◀ 返回 OAuth 列表", "menu:oauth")]]),
    )


def _oauth_error_html(exc, *, provider: str, operation: str, indent: str = "") -> str:
    """OAuth 错误的用户友好 HTML 文案；禁止把 raw httpx 异常直出到 TG。"""
    from ...management_control.errors import ManagementError, ManagementErrorCode
    if (isinstance(exc, antigravity_provider.AntigravityOAuthDisabledError)
            or (isinstance(exc, ManagementError)
                and exc.code is ManagementErrorCode.INVALID_OPERATION_STATE
                and exc.message == antigravity_provider.ANTIGRAVITY_DISABLED_MESSAGE)):
        return indent + "🔌 " + ui.escape_html(antigravity_provider.ANTIGRAVITY_DISABLED_MESSAGE)
    return oauth_errors.format_oauth_error_html(
        exc, provider=provider, operation=operation, indent=indent,
    )


def _replace_last_with_oauth_error(
    lines: list[str], exc, *, provider: str, operation: str, indent: str = "  "
) -> None:
    lines[-1:] = _oauth_error_html(
        exc, provider=provider, operation=operation, indent=indent,
    ).splitlines()


def _save_usage_to_quota_cache(
    ak: str,
    usage: dict,
    *,
    chat_id: int,
    email: str | None = None,
    already_saved: bool = False,
):
    """Legacy seam; shared post-save orchestration may have saved it already."""
    if already_saved:
        return None
    try:
        oauth_control.save_usage_snapshot(
            _management_context(chat_id), ak, usage,
            email=email if email is not None else _account_email(ak),
        )
    except Exception as exc:
        return exc
    return None


def _fetch_and_save_usage_result_sync(
    ak: str, *, chat_id: int, email: str | None = None, on_stage=None,
) -> dict:
    """Delegate the complete refresh/save/evaluate use case to shared Control."""
    return oauth_control.refresh_usage_now(
        _management_context(chat_id),
        ak,
        email=email if email is not None else _account_email(ak),
        on_stage=on_stage,
    )


def _fetch_and_save_usage_sync(
    ak: str, *, chat_id: int, email: str | None = None,
):
    """同步拉 usage 并写 quota cache；返回 usage 或 Exception。"""
    result = _fetch_and_save_usage_result_sync(ak, chat_id=chat_id, email=email)
    return result.get("error") or result.get("usage")


def _evaluate_quota_action(
    ak: str, usage: dict, *, chat_id: int,
) -> dict | None:
    """Legacy test seam; production refresh orchestration evaluates in Control."""
    try:
        return oauth_control.evaluate_usage(_management_context(chat_id), ak, usage)
    except Exception as exc:
        safe_diagnostics.report(exc, operation="evaluate_quota_action")
        return None


def _openai_reset_credit_count_from_usage(usage: dict | None) -> int | None:
    if not isinstance(usage, dict):
        return None
    summary = (usage.get("openai") or {}).get("rate_limit_reset_credits")
    if not isinstance(summary, dict):
        summary = usage.get("rate_limit_reset_credits")
    if not isinstance(summary, dict):
        return None
    try:
        return int(summary.get("available_count"))
    except (TypeError, ValueError):
        return None


def _openai_reset_credit_count_from_row(row: dict | None) -> int | None:
    if not row:
        return None
    raw = row.get("raw_data")
    if not raw:
        return None
    try:
        usage = json.loads(raw)
    except Exception:
        return None
    return _openai_reset_credit_count_from_usage(usage)


def _openai_reset_credit_details_from_usage(usage: dict | None) -> dict | None:
    if not isinstance(usage, dict):
        return None
    openai = usage.get("openai")
    details = openai.get("rate_limit_reset_credit_details") if isinstance(openai, dict) else None
    if not isinstance(details, dict):
        details = usage.get("rate_limit_reset_credit_details")
    return details if isinstance(details, dict) else None


def _openai_reset_credit_details_from_row(row: dict | None) -> dict | None:
    if not row:
        return None
    raw = row.get("raw_data")
    if not raw:
        return None
    try:
        usage = json.loads(raw)
    except Exception:
        return None
    return _openai_reset_credit_details_from_usage(usage)


def _openai_reset_credit_label_from_row(row: dict | None, *, show_zero: bool = True) -> str:
    count = _openai_reset_credit_count_from_row(row)
    if count is None:
        return "未获取" if show_zero else ""
    if count <= 0 and not show_zero:
        return ""
    return f"{count} 次"


def _openai_reset_credit_count_from_details(details: dict | None) -> int | None:
    if not isinstance(details, dict):
        return None
    try:
        return int(details.get("available_count"))
    except (TypeError, ValueError):
        return None


def _available_openai_reset_credit_cards(usage: dict | None) -> list[dict]:
    details = _openai_reset_credit_details_from_usage(usage)
    data = details.get("data") if isinstance(details, dict) else None
    if not isinstance(data, list):
        return []
    return [
        item for item in data
        if isinstance(item, dict)
        and str(item.get("id") or "").strip()
        and str(item.get("status") or "").strip().lower() == "available"
    ]


def _fetch_openai_reset_credit_details_for_ui(account_key: str,
                                              *, cached_count: int | None = None):
    """Fetch reset-card details for detail page; skip known-zero accounts."""
    if cached_count is not None and cached_count <= 0:
        return None
    return _run_sync(oauth_control.fetch_openai_reset_credits_raw(account_key))


def _reset_credit_type_label(reset_type: str | None) -> str:
    mapping = {
        "codex_rate_limits": "Codex 额度重置",
        "codexRateLimits": "Codex 额度重置",
    }
    raw = str(reset_type or "").strip()
    return mapping.get(raw, raw or "重置卡")


def _reset_credit_status_label(status: str | None) -> str:
    mapping = {
        "available": "可用",
        "redeeming": "兑换中",
        "redeemed": "已使用",
    }
    raw = str(status or "").strip()
    return mapping.get(raw, raw or "未知状态")


def _format_reset_credit_cards_block(details, *, cached_count: int | None = None,
                                     available_count_override: int | None = None) -> str:
    if details is None:
        display_count = available_count_override if available_count_override is not None else cached_count
        if display_count is None or display_count <= 0:
            return ""
        return (
            "<b>♻️ 官方重置卡</b>\n"
            f"当前可用 <code>{display_count} 次</code>；"
            "卡片明细尚未缓存，正在后台刷新。也可以点「刷新用量/重置卡」立即拉取。"
        )
    if isinstance(details, Exception):
        display_count = available_count_override if available_count_override is not None else cached_count
        if display_count is None or display_count <= 0:
            return ""
        return "<b>♻️ 官方重置卡</b>\n" + _oauth_error_html(
            details, provider="openai", operation="rate_limit_reset_credit_details",
            indent="",
        )
    if not isinstance(details, dict):
        return ""

    available_count = _openai_reset_credit_count_from_details(details)
    display_count = available_count_override if available_count_override is not None else available_count
    data = details.get("data")
    if not isinstance(data, list):
        data = []
    if (display_count is None or display_count <= 0) and not data:
        return ""

    lines = ["<b>♻️ 官方重置卡</b>"]
    # 刚消耗 reset credit 后，wham/usage 的 available_count 是本次重绘的权威值。
    # 如果卡片明细端点存在短暂同步延迟并返回了更大的旧 count，宁可提示稍后刷新，
    # 不展示可能已经被消耗掉的旧卡片，避免 TG 详情页残留误导。
    if (
        available_count_override is not None
        and available_count is not None
        and available_count > available_count_override
    ):
        if available_count_override <= 0:
            return ""
        lines.append(
            f"当前可用 <code>{available_count_override} 次</code>；"
            "卡片明细仍在同步，稍后刷新可查看最新列表。"
        )
        return "\n".join(lines)

    if not data:
        count_text = "未获取" if display_count is None else f"{display_count} 次"
        lines.append(f"当前可用 <code>{ui.escape_html(count_text)}</code>，上游未返回卡片明细。")
        return "\n".join(lines)

    for idx, item in enumerate(data, start=1):
        if not isinstance(item, dict):
            continue
        status = ui.escape_html(_reset_credit_status_label(item.get("status")))
        reset_type = ui.escape_html(_reset_credit_type_label(item.get("reset_type")))
        lines.append(f"{idx}. {status} · {reset_type}")
        granted_at = item.get("granted_at")
        expires_at = item.get("expires_at")
        if granted_at:
            lines.append(f"   发放: <code>{_format_bjt(str(granted_at))}</code>")
        if expires_at:
            lines.append(f"   过期: <code>{_fmt_time_full(str(expires_at))}</code>")
        else:
            lines.append("   过期: <code>上游未返回</code>")

    footer_count = display_count if display_count is not None else available_count
    if footer_count is not None and footer_count > len(data):
        lines.append(f"仅展示前 <code>{len(data)}</code> 张；当前共 <code>{footer_count}</code> 张可用。")
    return "\n".join(lines)



_BACKGROUND_REFRESH_LOCK = threading.Lock()
_BACKGROUND_REFRESH_INFLIGHT: set[str] = set()
_METADATA_REFRESH_LOCK = threading.Lock()
_METADATA_REFRESH_INFLIGHT: set[str] = set()


def _access_refresh_throttle_seconds_for_ui() -> int:
    qm = oauth_control.config_snapshot().get("quotaMonitor") or {}
    try:
        return int(qm.get("accessRefreshThrottleSeconds", 180))
    except Exception:
        return 180


def _quota_monitor_enabled_for_ui() -> bool:
    qm = oauth_control.config_snapshot().get("quotaMonitor") or {}
    return bool(qm.get("enabled", False))


def _quota_cache_is_stale_for_ui(row: dict | None) -> bool:
    if not row:
        return True
    try:
        fetched_at_ms = int(row.get("fetched_at") or 0)
    except Exception:
        fetched_at_ms = 0
    if fetched_at_ms <= 0:
        return True
    age_s = (oauth_control.now_ms() - fetched_at_ms) / 1000.0
    return age_s >= _access_refresh_throttle_seconds_for_ui()


def _quota_cache_has_usage_signal(row: dict | None) -> bool:
    if not row:
        return False
    for key in (
        "five_hour_util", "seven_day_util", "thirty_day_util",
        "sonnet_util", "opus_util", "fable_util", "extra_util",
    ):
        if row.get(key) is not None:
            return True
    if oauth_control.fable_display_from_quota_row(row)[0] is not None:
        return True
    try:
        raw = json.loads(row.get("raw_data") or "{}")
    except Exception:
        raw = {}
    if isinstance(raw, dict):
        ag = raw.get("antigravity")
        if isinstance(ag, dict) and ag.get("quota_supported"):
            return True
    return False


def _should_refresh_account_for_ui(acc: dict | None) -> bool:
    if acc and oauth_control.provider_of_snapshot(acc) in {"workbuddy", "zhipu", "qoder"}:
        # WorkBuddy pages read local snapshots only, even when email is present.
        return False
    if not acc or not acc.get("email"):
        return False
    # 用户手动禁用 / auth_error 不做自动远端刷新；quota 禁用需要刷新，
    # 否则缺 cache 时会一直显示“尚未获取”，也无法自动恢复。
    return acc.get("disabled_reason") not in ("user", "auth_error")


def _refreshable_account_keys_for_ui(accounts: list[dict], *, explicit: bool = False) -> list[str]:
    return [_account_key(a) for a in accounts if _should_refresh_account_for_ui(a) or (
        explicit and oauth_control.provider_of_snapshot(a) in {"workbuddy", "zhipu", "qoder"}
        and a.get("disabled_reason") not in ("user", "auth_error")
        and (a.get("enabled", True) or a.get("disabled_reason") == "quota")
    )]


def _needs_initial_oauth_cache_sync_for_ui(account_key: str, *, include_details: bool = False) -> bool:
    # 首拉只解决“完全没有有效 usage cache”的空白页问题。已有 quota
    # 窗口数据时，即使 OpenAI reset-card 明细缺失，也不能同步覆盖旧快照；
    # 否则会把响应头实时采样的 85%/98% 等配额状态改写成 mock/新 usage，
    # 影响禁用判断。缺失的 reset-card 明细交给后台刷新或手动刷新按钮。
    row = oauth_control.quota_snapshot(account_key)
    return not _quota_cache_has_usage_signal(row)


def _needs_oauth_cache_refresh_for_ui(account_key: str) -> bool:
    row = oauth_control.quota_snapshot(account_key)
    prov = oauth_control.provider_of_snapshot(account_key)
    if row is None:
        return True

    stale = _quota_cache_is_stale_for_ui(row)
    if prov == "xai" and not _quota_cache_has_usage_signal(row):
        return True
    if prov == "antigravity" and not _quota_cache_has_usage_signal(row):
        return True
    if prov == "openai":
        count = _openai_reset_credit_count_from_row(row)
        details = _openai_reset_credit_details_from_row(row)
        # 旧缓存或 quotaMonitor 刷出的 usage 可能只有次数，没有卡片明细。
        # OpenAI 页进入时后台补齐 usage + reset-card，UI 当前仍只读缓存。
        if count is None:
            return True
        if count > 0 and details is None:
            return True
        if stale:
            return True

    if _quota_monitor_enabled_for_ui():
        return False
    return stale


def _schedule_openai_metadata_for_ui(account_keys: list[str] | str, *, force: bool = False) -> None:
    if isinstance(account_keys, str):
        keys = [account_keys]
    else:
        keys = list(account_keys or [])
    keys = [k for k in keys if k and oauth_control.provider_of_snapshot(k) == "openai"]
    if not keys:
        return
    with _METADATA_REFRESH_LOCK:
        pending = [k for k in keys if force or k not in _METADATA_REFRESH_INFLIGHT]
        for k in pending:
            _METADATA_REFRESH_INFLIGHT.add(k)
    if not pending:
        return

    def _worker() -> None:
        try:
            oauth_control.ensure_openai_metadata_fresh_sync_raw(
                pending, force=force, min_interval_seconds=3600, timeout_s=5.0,
            )
        except Exception as exc:
            safe_diagnostics.report(exc, operation="worker")
        finally:
            with _METADATA_REFRESH_LOCK:
                for k in pending:
                    _METADATA_REFRESH_INFLIGHT.discard(k)

    threading.Thread(target=_worker, daemon=True).start()


def _schedule_oauth_cache_refresh_for_ui(
    account_keys: list[str] | str, *, chat_id: int, force: bool = False,
) -> None:
    if isinstance(account_keys, str):
        keys = [account_keys]
    else:
        keys = list(account_keys or [])
    pending: list[str] = []
    with _BACKGROUND_REFRESH_LOCK:
        for ak in keys:
            if not ak:
                continue
            if not force and not _needs_oauth_cache_refresh_for_ui(ak):
                continue
            if ak in _BACKGROUND_REFRESH_INFLIGHT:
                continue
            _BACKGROUND_REFRESH_INFLIGHT.add(ak)
            pending.append(ak)
    if not pending:
        return

    def _worker() -> None:
        for ak in pending:
            try:
                email = _account_email(ak)
                result = _fetch_and_save_usage_result_sync(
                    ak, chat_id=chat_id, email=email,
                )
                if result.get("error") is not None:
                    print(f"[oauth_menu] background quota refresh failed for {ak}: {result.get('error')}")
                    continue
            except Exception as exc:
                safe_diagnostics.report(exc, operation="worker")
            finally:
                with _BACKGROUND_REFRESH_LOCK:
                    _BACKGROUND_REFRESH_INFLIGHT.discard(ak)

    threading.Thread(target=_worker, daemon=True).start()


# ─── 时间 / 用量格式化 ────────────────────────────────────────────

def _parse_iso(s: Optional[str]) -> Optional[datetime]:
    if not s:
        return None
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00"))
    except Exception:
        return None


def _format_bjt(iso_str: Optional[str]) -> str:
    dt = _parse_iso(iso_str)
    if dt is None:
        return "?"
    return dt.astimezone(_BJT).strftime("%Y-%m-%d %H:%M:%S")


def _format_reset_text(iso_str: Optional[str]) -> str:
    """配额窗口重置时间的展示文案。"""
    if not iso_str:
        return "上游未返回"
    return _format_bjt(iso_str)


def _format_remaining(iso_str: Optional[str]) -> str:
    """人类可读剩余时间：剩 3天11小时 / 剩 5小时23分 / 剩 4分钟 / 已过期。"""
    dt = _parse_iso(iso_str)
    if dt is None:
        return "?"
    delta = (dt - datetime.now(timezone.utc)).total_seconds()
    if delta <= 0:
        return "已过期"
    days = int(delta // 86400)
    hours = int((delta % 86400) // 3600)
    minutes = int((delta % 3600) // 60)
    if days > 0:
        return f"剩 {days}天{hours}小时"
    if hours > 0:
        return f"剩 {hours}小时{minutes}分"
    return f"剩 {minutes}分钟"


def _fmt_time_full(iso_str: Optional[str]) -> str:
    """RemainingTimeFormatFull: 2026-06-10 07:09:01（剩 3天11小时）"""
    dt = _parse_iso(iso_str)
    if dt is None:
        return "?"
    time_str = dt.astimezone(_BJT).strftime("%Y-%m-%d %H:%M:%S")
    remaining = _format_remaining(iso_str)
    return f"{time_str}（{remaining}）"


def _account_scope_entry(acc: dict) -> dict | None:
    ak = _account_key(acc)
    if not ak:
        return None
    key = f"oauth:{ak}"
    return next((entry for entry in oauth_control.cooldown_entries_snapshot()
                 if entry.get("channel_key") == key and entry.get("model") == ACCOUNT_SCOPE), None)


def _account_restriction(acc: dict) -> dict | None:
    entry = _account_scope_entry(acc)
    if entry is None:
        return None
    return entry if is_account_restriction(acc.get("provider"), entry) else None


def _account_pause(acc: dict) -> dict | None:
    entry = _account_scope_entry(acc)
    if entry is None or is_account_restriction(acc.get("provider"), entry):
        return None
    return entry


def _format_account_pause_label(acc: dict, entry: dict) -> str:
    info = describe_account_pause(acc.get("provider"), entry) or {}
    rule_name = info.get("rule_name")
    return f"账号暂停（{rule_name}）" if rule_name else "账号暂停"


def _format_ms_bjt(ms: int | None) -> str:
    if not ms or ms == -1:
        return ""
    return datetime.fromtimestamp(ms / 1000, _BJT).strftime("%m-%d %H:%M:%S")


def _status_icon(acc: dict) -> str:
    """账户状态 icon。"""
    reason = acc.get("disabled_reason")
    if reason == "user":
        return "🚫"
    if reason == "quota":
        return "🔒"
    if reason == "auth_error":
        return "⚠"
    if not acc.get("enabled", True):
        return "🔕"
    if _account_restriction(acc):
        return "⛔"
    if _account_pause(acc):
        return "⏸"
    if acc.get("provider") == "antigravity" and not _antigravity_oauth_channel_enabled():
        return "🔌"
    if acc.get("provider") == "zhipu" and not zhipu_menu.model_route_available(acc):
        return "❔"
    return "✅"


def _provider_tag(provider: str | None, *, full: bool = False, rich: bool = True) -> str:
    return ui.provider_tag(provider, full=full, rich=rich)


def _provider_label(provider: str | None, *, full: bool = False) -> str:
    return ui.provider_label(provider, full=full)


def _this_month_start_ts() -> float:
    """北京时间本月 00:00:00 的时间戳。"""
    return menu_cache.month_start_ts()


def _shift_calendar_month(value: datetime, months: int) -> datetime:
    """Shift an aware datetime by calendar months while preserving wall time."""
    month_index = value.year * 12 + value.month - 1 + int(months)
    year, zero_month = divmod(month_index, 12)
    month = zero_month + 1
    day = min(value.day, calendar.monthrange(year, month)[1])
    return value.replace(year=year, month=month, day=day)


def _monthly_cycle_from_anchor(anchor: datetime, now: datetime) -> tuple[datetime, datetime]:
    """Return the inferred monthly anniversary cycle containing ``now``."""
    month_delta = (now.year - anchor.year) * 12 + now.month - anchor.month
    start = _shift_calendar_month(anchor, month_delta)
    if start > now:
        month_delta -= 1
        start = _shift_calendar_month(anchor, month_delta)
    return start, _shift_calendar_month(anchor, month_delta + 1)


def _natural_month_local_period(now: datetime | None = None) -> dict:
    """Explicit reporting fallback; never present a natural month as provider billing."""
    if now is None:
        since = _this_month_start_ts()
    else:
        local = now.astimezone(_BJT)
        since = local.replace(day=1, hour=0, minute=0, second=0, microsecond=0).timestamp()
    return {
        "since": since,
        "usage_label": "本地自然月",
        "money_label": "自然月",
        "detail_title": "本地自然月使用统计",
        "stats_window": None,
        "source": "natural_month",
    }


def _oauth_local_period(account: dict | str, *, row: dict | None = None,
                        now: datetime | None = None) -> dict:
    """Resolve the honest local-stat period for one OAuth account.

    Provider period fields win. OpenAI/Claude may use an explicitly labelled
    monthly inference when upstream exposes only one subscription anchor. If no
    common account period exists, keep the old natural-month report but label it
    as an independent local reporting interval rather than a quota/billing cycle.
    """
    if isinstance(account, str):
        account_key = account
        acc = oauth_control.account_snapshot(account_key) or {}
    else:
        acc = account if isinstance(account, dict) else {}
        account_key = _account_key(acc) if acc else ""
    provider = oauth_control.provider_of_snapshot(acc or account_key)
    row = oauth_control.quota_snapshot(account_key) if row is None and account_key else row
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)

    def parse_time(value) -> datetime | None:
        parsed = _parse_iso(str(value or ""))
        if parsed is None:
            return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)

    period_start: datetime | None = None
    source = ""
    if provider == "openai":
        expiry = parse_time(acc.get("subscription_expires_at"))
        if expiry is not None:
            start = _shift_calendar_month(expiry, -1)
            if start <= now <= expiry + timedelta(minutes=5):
                period_start = start
                source = "openai_inferred_subscription"
    elif provider == "claude":
        anchor = parse_time(acc.get("subscription_created_at"))
        if anchor is not None and anchor <= now:
            period_start, _ = _monthly_cycle_from_anchor(anchor, now)
            source = "claude_inferred_subscription"
    elif provider == "xai":
        billing = _xai_raw_from_row(row).get("billing") or {}
        start = parse_time(billing.get("period_start"))
        end = parse_time(billing.get("period_end"))
        if start is not None and end is not None and end > start:
            period_start = start
        elif billing.get("period_type") == "USAGE_PERIOD_TYPE_WEEKLY" and start is not None:
            period_start = start
        if period_start is not None:
            source = "xai_official_week"
    elif provider == "cursor":
        cursor = _cursor_raw_from_row(row)
        start = parse_time(acc.get("billing_cycle_start") or cursor.get("billing_cycle_start"))
        if start is not None:
            period_start = start
            source = "cursor_official_billing"

    if period_start is None:
        return _natural_month_local_period(now)
    labels = {
        "openai": ("套餐本期", "本期", "套餐本期使用统计", "account-period"),
        "claude": ("套餐本期", "本期", "套餐本期使用统计", "account-period"),
        "xai": ("本周", "本周", "本周使用统计", "7d"),
        "cursor": ("账单本期", "账单本期", "账单本期使用统计", "account-period"),
    }
    usage_label, money_label, detail_title, stats_window = labels[provider]
    return {
        "since": period_start.timestamp(),
        "usage_label": usage_label,
        "money_label": money_label,
        "detail_title": detail_title,
        "stats_window": stats_window,
        "source": source,
    }


# Telegram HTML 会移除行首普通空格、Tab 和全角空格；子级行必须用 NBSP。
# 5h/7d 列表与详情均恢复真机校准后的七格缩进。
_USAGE_DETAIL_INDENT_LIST = "\u00a0" * 7
_USAGE_DETAIL_INDENT_BLOCK = "\u00a0" * 7

_USAGE_DISPLAY_USED = "used"
_USAGE_DISPLAY_REMAINING = "remaining"


def _usage_display_mode() -> str:
    """OAuth 用量展示口径。配置只影响 UI 展示，不改变 quota cache 存储。"""
    mode = str(oauth_control.config_snapshot().get("oauthUsageDisplayMode") or _USAGE_DISPLAY_USED).strip().lower()
    return _USAGE_DISPLAY_REMAINING if mode == _USAGE_DISPLAY_REMAINING else _USAGE_DISPLAY_USED


def _usage_display_label(mode: str | None = None) -> str:
    mode = _usage_display_mode() if mode is None else mode
    return "剩余用量" if mode == _USAGE_DISPLAY_REMAINING else "已使用量"


def _usage_display_percent(util) -> float:
    """把 state_db 中的 used% 转成当前 UI 模式下应展示的百分比。"""
    try:
        used = float(util)
    except (TypeError, ValueError):
        return 0.0
    used = max(0.0, min(100.0, used))
    if _usage_display_mode() == _USAGE_DISPLAY_REMAINING:
        return max(0.0, 100.0 - used)
    return used


def _format_usage_value_html(util, *, decimals: int = 0) -> str:
    pct = _usage_display_percent(util)
    label = "剩余" if _usage_display_mode() == _USAGE_DISPLAY_REMAINING else "已用"
    return f"{label} <b>{pct:.{decimals}f}%</b>"


def _format_usage_value_text(util, *, decimals: int = 0) -> str:
    pct = _usage_display_percent(util)
    label = "剩余" if _usage_display_mode() == _USAGE_DISPLAY_REMAINING else "已用"
    return f"{label} {pct:.{decimals}f}%"


def _format_usage_value_bar_first_html(util, *, decimals: int = 0) -> str:
    """Compact list value: label → progress bar → percentage."""
    pct = _usage_display_percent(util)
    label = "剩余" if _usage_display_mode() == _USAGE_DISPLAY_REMAINING else "已用"
    return (
        f"{label}{ui.quota_progress_html(pct)} "
        f"<b>{pct:.{decimals}f}%</b>"
    )


_USAGE_BAR_WIDTH = 10


def _usage_progress_bar(util, *, width: int = _USAGE_BAR_WIDTH) -> str:
    """Black/white quota bar using the current used/remaining display mode."""
    return ui.quota_progress_bar(_usage_display_percent(util), width=width)


def _format_usage_line_text(label: str, util, reset) -> Optional[str]:
    if util is None:
        return None
    return (
        f"{label}: {_format_usage_value_text(util)}"
        f"{ui.quota_progress_html(_usage_display_percent(util), width=_USAGE_BAR_WIDTH)} "
        f"(重置: {_format_reset_text(reset)})"
    )


def _format_usage_line_html(label: str, util, reset) -> Optional[str]:
    """Compact OAuth list quota line; details keep the full reset timestamp."""
    if util is None:
        return None
    reset_status = _format_remaining(reset) if reset else "上游未返回"
    return (
        f"{label}: {_format_usage_value_bar_first_html(util)}"
        f"（{ui.escape_html(reset_status)}）"
    )


def _quota_window_since_ts(reset_iso: str | None, window_seconds: int, *, now_ts: float | None = None) -> float:
    """Return current quota window start timestamp for local usage details.

    Upstream 5h/7d quota is windowed by its next reset time, so the local detail
    should count from `reset_at - window`. If reset is absent/invalid/stale, fall
    back to the old rolling window (`now - window`) so the UI still has data.
    """
    now_ts = time.time() if now_ts is None else now_ts
    fallback = now_ts - window_seconds
    if not reset_iso:
        return fallback
    try:
        dt = datetime.fromisoformat(str(reset_iso).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        reset_ts = dt.timestamp()
    except Exception:
        return fallback
    # Stale reset means the cache is old/odd. Future reset beyond one window plus
    # a small grace is also suspicious. In both cases keep the old rolling window.
    if reset_ts <= now_ts - 60:
        return fallback
    if reset_ts > now_ts + window_seconds + 300:
        return fallback
    return reset_ts - window_seconds


def _fmt_usd(v: float | int | None) -> str:
    return ui.fmt_usd(v)


def _fmt_credit_amount(v) -> str:
    if v is None:
        return "?"
    try:
        x = float(v)
    except (TypeError, ValueError):
        return "?"
    if abs(x - int(x)) < 1e-9:
        return f"{int(x):,}"
    return f"{x:,.2f}".rstrip("0").rstrip(".")


def _project_stats_with_used_percent(used_percent_raw, stats: dict | None, *, pricing_enabled: bool) -> dict | None:
    try:
        used_percent = float(used_percent_raw)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(used_percent) or used_percent <= 0 or used_percent > 100:
        return None
    if not isinstance(stats, dict):
        return None
    prompt = ui.prompt_total(
        stats.get("input") or 0,
        stats.get("cache_creation") or 0,
        stats.get("cache_read") or 0,
    )
    used_tokens = prompt + int(stats.get("output") or 0)
    if used_tokens <= 0:
        return None

    denominator = Decimal(str(used_percent))
    projected_tokens = int(
        (Decimal(used_tokens) * Decimal(100) / denominator).to_integral_value(
            rounding=ROUND_HALF_UP,
        )
    )
    result = {"tokens": projected_tokens, "cost_text": None}
    try:
        cost_ticks = max(0, int(stats.get("cost_ticks") or 0))
        costed_success = max(0, int(stats.get("costed_success") or 0))
    except (TypeError, ValueError, OverflowError):
        cost_ticks = costed_success = 0
    if pricing_enabled and (cost_ticks > 0 or costed_success > 0):
        projected_ticks = int(
            (Decimal(cost_ticks) * Decimal(100) / denominator).to_integral_value(
                rounding=ROUND_HALF_UP,
            )
        )
        result["cost_text"] = ui.fmt_cost({"cost_ticks": projected_ticks})
    return result


def _weekly_quota_projection(account_key: str, row: dict | None = None) -> dict | None:
    """Estimate one full weekly OAuth quota from this week's local usage.

    The denominator is strictly the provider's shared seven-day/weekly quota
    percentage (or for Antigravity, the primary active weekly quota group).
    The numerator is the matching ``WINDOW_STATS`` 7d snapshot; monthly totals
    and 5h/30d percentages must never enter this calculation.
    """
    provider = oauth_control.provider_of_snapshot(account_key)
    if provider not in {"claude", "openai", "xai", "zhipu", "antigravity"}:
        return None
    row = oauth_control.quota_snapshot(account_key) if row is None else row
    if not isinstance(row, dict):
        return None
    pricing_cfg = oauth_control.config_snapshot().get("pricing", {})
    pricing_enabled = not isinstance(pricing_cfg, dict) or bool(
        pricing_cfg.get("enabled", True)
    )
    if provider == "antigravity":
        groups = _antigravity_raw_from_row(row).get("quota_groups") or []
        best_rank: tuple[float, int] | None = None
        best_result: dict | None = None
        for idx, group in enumerate(groups):
            if not isinstance(group, dict):
                continue
            for bucket in group.get("buckets") or []:
                if not isinstance(bucket, dict) or str(bucket.get("window") or "").strip() != "weekly":
                    continue
                frac = bucket.get("remaining_fraction")
                if frac is None or isinstance(frac, bool):
                    continue
                try:
                    used_pct = round(100.0 - max(0.0, min(1.0, float(frac))) * 100.0, 4)
                except (TypeError, ValueError, OverflowError):
                    continue
                gstats = menu_cache.WINDOW_STATS.peek(
                    _window_stats_cache_key(account_key, f"ag-7d:{idx}")
                ).value
                projected = _project_stats_with_used_percent(
                    used_pct, gstats, pricing_enabled=pricing_enabled,
                )
                if projected is None:
                    continue
                rank = (used_pct, int(projected["tokens"]))
                if best_rank is None or rank > best_rank:
                    best_rank = rank
                    best_result = projected
        if best_result is not None:
            return best_result

    stats = menu_cache.WINDOW_STATS.peek(
        _window_stats_cache_key(account_key, "7d")
    ).value
    return _project_stats_with_used_percent(
        row.get("seven_day_util"), stats, pricing_enabled=pricing_enabled,
    )


def _format_period_cost_with_week_projection(account_key: str, period_stats: dict | None,
                                                money_label: str) -> str:
    """Render the account-period amount plus the strictly weekly projection."""
    line = f"💵 {money_label} {ui.fmt_cost(period_stats)}"
    projection = _weekly_quota_projection(account_key)
    if projection is None:
        return line
    line += f" · 周额度预测：{ui.fmt_tokens(projection['tokens'])}"
    if projection.get("cost_text"):
        line += f" · {projection['cost_text']}"
    return line


def _antigravity_raw_from_row(row: dict | None) -> dict:
    if not row or not row.get("raw_data"):
        return {}
    try:
        raw = json.loads(row.get("raw_data") or "{}")
    except Exception:
        return {}
    block = raw.get("antigravity") if isinstance(raw, dict) else None
    return block if isinstance(block, dict) else {}


def _antigravity_raw(account_key: str) -> dict:
    return _antigravity_raw_from_row(oauth_control.quota_snapshot(account_key))


_WINDOW_LABELS = {"5h": "5小时", "weekly": "每周", "daily": "每日", "monthly": "每月"}
# Telegram-safe indentation for quota buckets under each Antigravity model group.
_AG_QUOTA_BUCKET_INDENT = "\u00a0" * 4


def _ag_window_label(window: str) -> str:
    return _WINDOW_LABELS.get(str(window or "").strip(), str(window or "").strip() or "窗口")


def _ag_quota_value_html(frac: float | None, *, compact: bool = False) -> str:
    """Render Antigravity's remaining fraction in the selected usage mode."""
    if frac is None:
        return "<i>未知</i>"
    remaining_pct = max(0.0, min(100.0, frac * 100.0))
    if _usage_display_mode() == _USAGE_DISPLAY_REMAINING:
        label = "剩余"
        pct = remaining_pct
    else:
        label = "已用"
        pct = 100.0 - remaining_pct
    if compact:
        return f"{label}{ui.quota_progress_html(pct)} <b>{pct:.2f}%</b>"
    return f"{label} <b>{pct:.2f}%</b>{ui.quota_progress_html(pct)}"


_AG_GROUP_SHORT = {
    "gemini models": "Gemini",
    "claude and gpt models": "Claude/GPT",
}


def _ag_group_short(name: str) -> str:
    key = str(name or "").strip().lower()
    return _AG_GROUP_SHORT.get(key, str(name or "").strip() or "?")


def _ag_window_short(window: str) -> str:
    labels = {"5h": "5h", "weekly": "周", "daily": "日", "monthly": "月"}
    return labels.get(str(window or "").strip(), str(window or "").strip() or "?")


def _ag_quota_error_html(error: object) -> str:
    if not isinstance(error, dict):
        return "模型配额刷新失败"
    labels = {
        "validation_required": "需完成 Google 账号验证",
        "unauthorized": "认证已失效（401）",
        "forbidden": "访问被拒绝（403）",
        "rate_limited": "请求过于频繁（429）",
        "server_error": "Google 服务暂时异常（5xx）",
        "timeout": "请求超时",
        "network": "网络连接失败",
    }
    label = labels.get(str(error.get("kind") or ""))
    if label:
        return label
    status = error.get("http_status")
    return f"HTTP {int(status)}" if isinstance(status, int) else "模型配额刷新失败"


def _format_antigravity_quota_groups(account_key: str, *, detail: bool) -> list[str]:
    """Render retrieveUserQuotaSummary groups; mirrors Claude/OpenAI 📊 window style."""
    block = _antigravity_raw(account_key)
    groups = block.get("quota_groups") if isinstance(block, dict) else None
    error = block.get("quota_error") if isinstance(block, dict) else None
    if not isinstance(groups, list) or not groups:
        if error:
            return [f"⚠️ 模型配额: <i>{ui.escape_html(_ag_quota_error_html(error))}</i>"]
        return []
    # 列表与详情一致：分组 + 窗口剩余 + 重置时间（无描述行）
    lines: list[str] = []
    for group in groups:
        if not isinstance(group, dict):
            continue
        buckets = antigravity_provider.active_quota_buckets(group)
        if not buckets:
            continue
        name = ui.escape_html(str(group.get("display_name") or "").strip() or "?")
        lines.append(f"📊 <b>{name}</b>")
        for bucket in buckets:
            window = _ag_window_label(bucket.get("window"))
            value = _ag_quota_value_html(
                bucket.get("remaining_fraction"), compact=not detail,
            )
            reset = bucket.get("reset_time")
            line = f"{_AG_QUOTA_BUCKET_INDENT}· {window}: {value}"
            if reset:
                if detail:
                    line += f" · 重置 <code>{_fmt_time_full(reset)}</code>"
                else:
                    line += f"（{ui.escape_html(_format_remaining(reset))}）"
            lines.append(line)
    if error:
        prefix = "旧数据已保留；" if block.get("quota_groups_stale") else ""
        lines.append(f"⚠️ 模型配额: <i>{ui.escape_html(prefix + _ag_quota_error_html(error))}</i>")
    # Keep complete HTML lines. Four-account pages must stay under Telegram's
    # 4096-character hard limit even if Google adds more groups/buckets.
    budget = 2600 if detail else 650
    bounded: list[str] = []
    used = 0
    suffix = "　… <i>其余配额组已省略</i>"
    for line in lines:
        extra = len(line) + (1 if bounded else 0)
        if used + extra + len(suffix) > budget:
            bounded.append(suffix)
            break
        bounded.append(line)
        used += extra
    return bounded


def _format_antigravity_credits_block(account_key: str, *, detail: bool = False) -> str:
    """Credits line + quota window groups. Never invent percent windows or currency."""
    row = oauth_control.quota_snapshot(account_key)
    block = _antigravity_raw_from_row(row)
    lines = []
    groups_lines = _format_antigravity_quota_groups(account_key, detail=detail)
    if groups_lines:
        lines.extend(groups_lines)
    # Credits 仅在拿到确定余额时展示；Pro 订阅档上游常态不返回 creditAmount
    if block.get("known"):
        usage = antigravity_provider.format_credits_usage_text(block)
        lines.append(f"🪙 Credits: {ui.escape_html(usage)}")
    if detail:
        fetched = row.get("fetched_at") if row else None
        if fetched:
            try:
                fetched_iso = datetime.fromtimestamp(int(fetched) / 1000, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            except Exception:
                fetched_iso = ""
            if fetched_iso:
                lines.append(f"刷新: <code>{_fmt_time_full(fetched_iso)}</code>")
    if not lines:
        lines = ["📊 用量: <i>尚未获取</i>"]
    return "\n".join(lines)


def _xai_raw_from_row(row: dict | None) -> dict:
    if not row or not row.get("raw_data"):
        return {}
    try:
        raw = json.loads(row.get("raw_data") or "{}")
    except Exception:
        return {}
    xai = raw.get("xai") if isinstance(raw, dict) else None
    return xai if isinstance(xai, dict) else {}


def _xai_raw(account_key: str) -> dict:
    return _xai_raw_from_row(oauth_control.quota_snapshot(account_key))


def _xai_tier_label(xai: dict) -> str:
    user = xai.get("user") if isinstance(xai.get("user"), dict) else {}
    settings = xai.get("settings") if isinstance(xai.get("settings"), dict) else {}
    vals = []
    for v in (user.get("subscription_tier"), settings.get("subscription_tier_display")):
        s = xai_plan_label(v)
        if s and s not in vals:
            vals.append(s)
    return " / ".join(vals)


def _xai_access_parts(xai: dict) -> list[str]:
    user = xai.get("user") if isinstance(xai.get("user"), dict) else {}
    settings = xai.get("settings") if isinstance(xai.get("settings"), dict) else {}
    blocked = bool(user.get("blocked") or user.get("user_blocked_reason") or user.get("team_blocked_reasons"))
    allow_access = settings.get("allow_access")
    has_code = user.get("has_grok_code_access")
    parts = []
    if blocked:
        parts.append("⚠ 账号受限")
    elif allow_access is False:
        parts.append("⚠ 访问受限")
    elif allow_access is True or has_code is True:
        parts.append("✅ 访问正常")
    if has_code is True:
        parts.append("Grok Code 可用")
    elif has_code is False:
        parts.append("Grok Code 不可用")
    return parts


def _format_xai_provider_line(account_key: str, *, detail: bool = False) -> str:
    xai = _xai_raw(account_key)
    if not xai or xai.get("source") == "unsupported":
        return ""
    lines: list[str] = []
    tier = _xai_tier_label(xai)
    if tier:
        if detail:
            lines.append(f"🏷 套餐: <code>{ui.escape_html(tier)}</code>")
        else:
            lines.append(f"🏷 套餐: {ui.escape_html(tier)}")
    if detail:
        access = _xai_access_parts(xai)
        if access:
            icon = "⚠" if any(str(x).startswith("⚠") for x in access) else "✅"
            lines.append(f"{icon} 访问: <code>{ui.escape_html(' · '.join(access))}</code>")
    return "\n".join(lines) + ("\n" if lines and detail else "")


def _xai_used_remaining_percent(xai: dict, billing: dict) -> tuple[object, object]:
    """Map official Grok billing to used/remaining percent.

    A successful credits snapshot that has a billing window but no
    ``creditUsagePercent`` means unused quota (0% used / 100% remaining).
    Credits fetch failures stay unknown.
    """
    pct = billing.get("used_percent")
    remaining = billing.get("remaining_percent")
    errors = xai.get("errors") if isinstance(xai.get("errors"), dict) else {}
    if pct is None and not errors.get("credits"):
        if billing.get("period_type") or billing.get("period_start") or billing.get("period_end"):
            return 0.0, 100.0
    if pct is not None and remaining is None:
        try:
            remaining = 100.0 - float(pct)
        except (TypeError, ValueError):
            remaining = None
    return pct, remaining


def _format_xai_official_block(account_key: str, *, detail: bool = False) -> str:
    row = oauth_control.quota_snapshot(account_key)
    xai = _xai_raw_from_row(row)
    if not xai or xai.get("source") == "unsupported":
        return "📊 官方额度: <i>尚未获取</i>" if not detail else "<b>📊 官方账单</b>\n尚未获取（点「刷新账单」拉取）"

    billing = xai.get("billing") if isinstance(xai.get("billing"), dict) else {}
    settings = xai.get("settings") if isinstance(xai.get("settings"), dict) else {}
    period_type = billing.get("period_type")
    pct, remaining_pct = _xai_used_remaining_percent(xai, billing)
    period_start = billing.get("period_start")
    period_end = billing.get("period_end")
    quota_label = "周额度" if period_type == "USAGE_PERIOD_TYPE_WEEKLY" else "官方额度"

    def _pct_text(value) -> str:
        try:
            return f"{float(value):.2f}%"
        except (TypeError, ValueError):
            return "?"

    if not detail:
        if pct is not None:
            reset_status = _format_remaining(period_end) if period_end else "上游未返回"
            return (
                f"📊 {quota_label}: {_format_usage_value_bar_first_html(pct, decimals=2)}"
                f"（{ui.escape_html(reset_status)}）"
            )
        return f"📊 {quota_label}: <i>上游未返回额度百分比</i>"

    remaining_progress = ""
    used_progress = ""
    if pct is not None:
        if _usage_display_mode() == _USAGE_DISPLAY_REMAINING:
            remaining_progress = ui.quota_progress_html(remaining_pct)
        else:
            used_progress = ui.quota_progress_html(pct)

    lines = ["<b>📊 官方账单</b>"]
    if pct is not None:
        lines.append(
            f"{quota_label}: 剩余 <code>{_pct_text(remaining_pct)}</code>{remaining_progress}"
            f" · 已用 <code>{_pct_text(pct)}</code>{used_progress}"
        )
    else:
        lines.append(f"{quota_label}: <i>上游未返回额度百分比</i>")
    if period_start or period_end:
        lines.append(f"账期: <code>{_format_bjt(period_start)}</code> → <code>{_format_bjt(period_end)}</code>")
    if billing.get("on_demand_cap") is not None or billing.get("on_demand_used") is not None:
        lines.append(
            f"按需: 上限 <code>{_fmt_credit_amount(billing.get('on_demand_cap'))}</code>"
            f" · 已用 <code>{_fmt_credit_amount(billing.get('on_demand_used'))}</code>"
        )
    if billing.get("prepaid_balance") is not None:
        lines.append(f"预付余额: <code>{_fmt_credit_amount(billing.get('prepaid_balance'))}</code>")
    if billing.get("is_unified_billing_user") is not None:
        lines.append("统一计费: <code>是</code>" if billing.get("is_unified_billing_user") else "统一计费: <code>否</code>")
    if settings.get("default_model"):
        lines.append(f"默认模型: <code>{ui.escape_html(str(settings.get('default_model')))}</code>")
    comp_parts = []
    if settings.get("compaction_mode"):
        comp_parts.append(str(settings.get("compaction_mode")))
    if settings.get("flush_soft_threshold_tokens") is not None:
        comp_parts.append(f"flush {settings.get('flush_soft_threshold_tokens')} tokens")
    if comp_parts:
        lines.append(f"Compaction: <code>{ui.escape_html(' · '.join(comp_parts))}</code>")
    errors = xai.get("errors") if isinstance(xai.get("errors"), dict) else {}
    if errors:
        lines.append("⚠ 部分补充接口刷新失败，已保留主账单数据。")
    if row and row.get("fetched_at"):
        dt = datetime.fromtimestamp(int(row.get("fetched_at")) / 1000, tz=_BJT)
        lines.append(f"<i>更新于 {dt.strftime('%H:%M:%S')}</i>")
    return "\n".join(lines)


def _format_xai_spend_block(account_key: str, *, detail: bool = False,
                            month_stats: dict | None = None,
                            period: dict | None = None,
                            stats_loading: bool = False) -> str:
    """Grok/xAI OAuth 本地花费块，严格跟随官方当前 usage period。"""
    row = oauth_control.quota_snapshot(account_key)
    period = period or _oauth_local_period(account_key, row=row)
    pricing_cfg = oauth_control.config_snapshot().get("pricing", {})
    pricing_enabled = not isinstance(pricing_cfg, dict) or bool(
        pricing_cfg.get("enabled", True)
    )
    if month_stats is None:
        snapshot = None
        if not period.get("stats_window"):
            snapshot = menu_cache.PERIOD_STATS.peek(
                ("period", int(period["since"]))
            ).value or {}
        month_stats = _account_period_stats(
            account_key, period, month_snapshot=snapshot,
        )
    if stats_loading and month_stats is None:
        lines = ["<b>💵 Parrot 本地计费</b>"] if detail else []
        lines.append(f"💎 {period['usage_label']}: <i>统计初始化中</i>")
        lines.append(f"💵 {period['money_label']}: <i>统计初始化中</i>")
        return "\n".join(lines)
    month = month_stats or {}
    prompt = ui.prompt_total(month.get("input") or 0, month.get("cache_creation") or 0, month.get("cache_read") or 0)
    output = int(month.get("output") or 0)
    cache_read = int(month.get("cache_read") or 0)

    if detail:
        money_line = (
            f"💵 {period['money_label']}: {ui.fmt_cost(month)}"
            if pricing_enabled else f"💵 {period['money_label']}: 已关闭"
        )
    else:
        money_line = _format_period_cost_with_week_projection(
            account_key, month, period["money_label"],
        )
    usage_line = f"💎 {period['usage_label']}: ↑ {ui.fmt_tokens(prompt)} · ↓ {ui.fmt_tokens(output)}"
    if cache_read > 0:
        usage_line += f" · {ui.fmt_cache_phrase(cache_read, prompt)}"

    lines = ["<b>💵 Parrot 本地计费</b>"] if detail else []
    lines.append(usage_line)
    if month.get("avg_tps") is not None:
        lines.append(
            f"⚡️ TPS: 平均 {ui.fmt_tps(month.get('avg_tps'))} · "
            f"峰值 {ui.fmt_tps(month.get('max_tps'))} · "
            f"最低 {ui.fmt_tps(month.get('min_tps'))}"
        )
    lines.append(money_line)

    tier_counts = month.get("service_tier_counts") or {}
    if detail and isinstance(tier_counts, dict) and tier_counts:
        parts = []
        for key in ("priority", "default"):
            n = int(tier_counts.get(key) or 0)
            if n > 0:
                parts.append(f"{key} {n} 次")
        for key in sorted(k for k in tier_counts.keys() if k not in {"priority", "default"}):
            try:
                n = int(tier_counts.get(key) or 0)
            except (TypeError, ValueError):
                n = 0
            if n > 0:
                parts.append(f"{ui.escape_html(str(key))} {n} 次")
        if parts:
            lines.append("🚀 服务层级: " + " · ".join(parts))
    return "\n".join(lines)

def _cursor_raw_from_row(row: dict | None) -> dict:
    if not isinstance(row, dict):
        return {}
    raw = row.get("raw_data")
    if not isinstance(raw, str) or not raw:
        return {}
    try:
        payload = json.loads(raw)
    except Exception:
        return {}
    cursor = payload.get("cursor") if isinstance(payload, dict) else None
    return cursor if isinstance(cursor, dict) else {}


def _split_cursor_quota_pauses(account: dict, entries: list[dict]) -> tuple[list[dict], dict]:
    """Presentation-only split; hidden/disabled models remain paused in routing."""
    if oauth_control.provider_of_snapshot(account) != "cursor":
        return entries, {}
    selected = {str(model) for model in account.get("models") or []}
    disabled = oauth_control.cursor_disabled_models_snapshot(account)
    faults, groups = [], {}
    for entry in entries:
        message = entry.get("last_error_message")
        if not quota_errors.is_cursor_pool_quota_message(message):
            faults.append(entry)
            continue
        if entry.get("model") not in selected or entry.get("model") in disabled:
            continue
        try:
            payload = json.loads(message)
            info = payload.get("error") or {}
            pool = info.get("pool")
        except (TypeError, ValueError, AttributeError):
            pool = None
        if pool not in ("cursor_models", "other_models"):
            pool = "unknown"
        groups.setdefault((pool, entry.get("cooldown_until")), []).append(entry)
    return faults, groups


def _format_cursor_quota_pauses(groups: dict) -> str:
    if not groups:
        return ""
    labels = {"cursor_models": "🧭 Cursor Models / Auto",
              "other_models": "🧩 Other Models / API", "unknown": "Cursor 模型池"}
    lines = ["<b>⏸ 配额暂停（非模型故障）</b>"]
    for (pool, until), entries in groups.items():
        lines.append(f"{labels[pool]} · {len(entries)} 个已启用模型")
        if isinstance(until, (int, float)) and until > 0:
            reset = datetime.fromtimestamp(until / 1000, tz=timezone.utc).isoformat()
            lines.append(f"恢复时间: <code>{_fmt_time_full(reset)}</code>")
        for entry in entries:
            model = model_names.public_id("cursor", str(entry.get("model") or ""))
            lines.append(f"  • <code>{ui.escape_html(model)}</code>")
    lines.append("<i>仅列出受影响的已启用模型；配额暂停不代表调用失败。</i>")
    return "\n".join(lines)


def _format_cursor_usage_block(account_key: str, *, detail: bool = False) -> str:
    row = oauth_control.quota_snapshot(account_key)
    cursor = _cursor_raw_from_row(row)
    if not cursor:
        return "📊 Cursor 额度: <i>尚未获取</i>"

    def money(cents) -> str:
        try:
            return f"${float(cents) / 100:.2f}"
        except (TypeError, ValueError):
            return "—"

    used = cursor.get("total_spend_cents")
    limit = cursor.get("limit_cents")
    remaining = cursor.get("remaining_cents")
    total_util = cursor.get("total_utilization")
    auto_util = cursor.get("auto_percent_used")
    api_util = cursor.get("api_percent_used")
    reset = cursor.get("billing_cycle_end")

    lines: list[str] = []
    if limit is not None:
        remaining_mode = _usage_display_mode() == _USAGE_DISPLAY_REMAINING
        selected_amount = remaining if remaining_mode else used
        if detail:
            amount_label = "剩余" if remaining_mode else "已用"
            line = f"💳 包含额度: {amount_label} <b>{money(selected_amount)}</b> / {money(limit)}"
            if total_util is not None:
                line += (
                    f" ({_usage_display_percent(total_util):.2f}%)"
                    f"{ui.quota_progress_html(_usage_display_percent(total_util))}"
                )
            lines.append(line)
        elif total_util is not None:
            lines.append(
                f"💳 包含额度: {_format_usage_value_bar_first_html(total_util, decimals=2)}"
                f"（{money(selected_amount)} / {money(limit)}）"
            )
        else:
            amount_label = "剩余" if remaining_mode else "已用"
            lines.append(
                f"💳 包含额度: {amount_label} <b>{money(selected_amount)} / {money(limit)}</b>"
            )
    if auto_util is not None:
        if detail:
            lines.append(
                f"🧭 Cursor Models / Auto: {_format_usage_value_html(auto_util, decimals=2)}"
                f"{ui.quota_progress_html(_usage_display_percent(auto_util))}"
            )
        else:
            lines.append(
                f"🧭 Cursor: {_format_usage_value_bar_first_html(auto_util, decimals=2)}"
            )
    if api_util is not None:
        if detail:
            lines.append(
                f"🧩 Other Models / API: {_format_usage_value_html(api_util, decimals=2)}"
                f"{ui.quota_progress_html(_usage_display_percent(api_util))}"
            )
        else:
            lines.append(
                f"🧩 Other: {_format_usage_value_bar_first_html(api_util, decimals=2)}"
            )
    if detail and (auto_util is not None or api_util is not None):
        lines.append("<i>各模型池独立限制；总剩余额度不代表每个模型都可用。</i>")
    if reset:
        lines.append(f"🔄 周期重置: <code>{_fmt_time_full(reset)}</code>")
    status = cursor.get("subscription_status")
    if detail and status:
        lines.append(f"📋 订阅状态: <code>{ui.escape_html(status)}</code>")
    spend = cursor.get("spend_limit") if isinstance(cursor.get("spend_limit"), dict) else {}
    if detail and spend.get("limit_cents") is not None:
        lines.append(
            f"💰 额外消费上限: {money(spend.get('limit_cents'))} · "
            f"剩余 {money(spend.get('remaining_cents'))}"
        )
    if detail and row and row.get("fetched_at"):
        dt = datetime.fromtimestamp(row["fetched_at"] / 1000, tz=_BJT)
        lines.append(f"<i>更新于 {dt.strftime('%H:%M:%S')}</i>")
    return "\n".join(lines) if lines else "📊 Cursor 额度: <i>无有效数据</i>"


def _format_cursor_local_cost(stats: dict | None, *, model_row: bool = False) -> str:
    data = stats if isinstance(stats, dict) else {}
    actual = int(data.get("actual_costed_success") or 0)
    unpriced = int(data.get("unpriced_success") or 0)
    if actual > 0:
        amount = ui.fmt_cost(data)
        if unpriced > 0:
            return f"{amount}（Parrot 已计价 {actual} 次 · 另 {unpriced} 次未计价）"
        return amount
    return "未计价" if model_row else "未计价（Cursor 官方账单见上方）"


def _has_local_usage_or_billing(stats: dict | None) -> bool:
    if not isinstance(stats, dict):
        return False
    for name in (
        "total", "input", "output", "cache_creation", "cache_read",
        "costed_success", "unpriced_success",
    ):
        try:
            if int(stats.get(name) or 0) > 0:
                return True
        except (TypeError, ValueError, OverflowError):
            continue
    return False


def _window_stats_cache_key(account_key: str, window_name: str) -> tuple:
    # key 表达业务窗口身份而不是滚动 since 时间。无有效 reset 时 since 会持续
    # 变化；若把 since 放进 key，预热结果会在渲染前跨桶并被静默漏掉。
    return "oauth-window", account_key, window_name


def _account_period_stats(account_key: str, period: dict, *,
                          month_snapshot: dict | None = None) -> dict | None:
    """Read the cached local aggregate matching ``period`` exactly."""
    stats_window = period.get("stats_window")
    if stats_window:
        value = menu_cache.WINDOW_STATS.peek(
            _window_stats_cache_key(account_key, str(stats_window))
        ).value
        return value if isinstance(value, dict) else None
    value = ((month_snapshot or {}).get("by_channel") or {}).get(f"oauth:{account_key}")
    return value if isinstance(value, dict) else None


def _window_usage_detail(account_key: str, since_ts: float, indent: str,
                         window_name: str, stats: dict | None = None, *,
                         stats_loading: bool = False) -> Optional[str]:
    """某 OAuth 账号在 [since_ts, now] 窗口内、经 Parrot 的本地请求用量明细行。

    返回已缩进的单行文本；窗口内没有本地请求时返回 None（不堆空行）。

    口径提醒：5h/7d 百分比是上游账号「全局」配额用量；Fable 7d 是模型池
    scoped 配额。这里的 tokens / 缓存 / 平均 TPS 只统计走 Parrot 的本地日志，
    Fable 明细还会限定到该账号配置的 Fable 模型。账号若在别处也被使用，
    上游百分比与本地明细会对不上，属预期，不是 bug。
    """
    if stats is None:
        key = _window_stats_cache_key(account_key, window_name)
        cached = menu_cache.WINDOW_STATS.peek(key)
        stats = cached.value
    s = stats or {}
    if not _has_local_usage_or_billing(s):
        return None
    prompt = ui.prompt_total(s["input"], s["cache_creation"], s["cache_read"])
    parts = [f"↑{ui.fmt_tokens(prompt)} ↓{ui.fmt_tokens(s['output'])}"]
    if (s.get("cache_read") or 0) > 0:
        parts.append(ui.fmt_cache_phrase(s["cache_read"], prompt))
    if s.get("avg_tps") is not None:
        parts.append(f"均 {ui.fmt_tps(s.get('avg_tps'))}")
    if oauth_control.provider_of_snapshot(account_key) in {"claude", "openai", "xai"}:
        parts.append(ui.fmt_cost(s, decimal_places=3))
    return indent + " · ".join(parts)


def _format_openai_credits(row: dict | None, *, detail: bool = False) -> list[str]:
    """Show useful credit facts only; never infer currency, quota or availability."""
    if not row:
        return []
    codex = oauth_control.usage_from_quota_row(row).get("openai") or {}
    credits = codex.get("credits") or {}
    raw_balance = credits.get("balance")
    balance = None
    if raw_balance is not None and not isinstance(raw_balance, bool):
        try:
            parsed = Decimal(str(raw_balance).strip())
            if parsed.is_finite() and parsed >= 0:
                balance = parsed
        except (InvalidOperation, ValueError):
            pass

    if credits.get("unlimited") is True:
        value, observed_key = "不限量", "unlimited"
    elif balance is not None and balance > 0:
        amount = format(balance, ",f")
        if "." in amount:
            amount = amount.rstrip("0").rstrip(".")
        value, observed_key = f"余额 {amount} credits", "balance"
        if credits.get("has_credits") is False:
            value += " · 上游标记不可用"
    elif credits.get("has_credits") is True and balance is None:
        value, observed_key = "可用 · 余额未返回", "has_credits"
    else:
        # Explicit zero/unavailable and unknown credits do not occupy a row.
        return []

    observed_at = int((codex.get("credits_observed_at") or {}).get(observed_key) or 0)
    failed_at = int(row.get("codex_usage_failed_at") or 0)
    stale = failed_at > 0 and failed_at >= observed_at
    suffix = " · 刷新失败，旧数据" if stale else ""
    lines = [f"🪙 Credits: <b>{ui.escape_html(value)}</b>{suffix}"]
    if detail and observed_at:
        observed = datetime.fromtimestamp(observed_at / 1000, tz=_BJT)
        source = (codex.get("credits_sources") or {}).get(observed_key)
        source_label = "官方用量接口" if source == "wham_usage" else "上游响应采样"
        lines.append(f"<i>观测于 {observed:%m-%d %H:%M:%S} · {source_label}</i>")
    return lines


def _format_account_block(acc: dict, *, month_snapshot: dict | None = None,
                          stats_loading: bool = False) -> str:
    """列表中每条 OAuth 账号的统一多行展示块。"""
    email = _account_display(acc)
    ak = _account_key(acc)
    icon = _status_icon(acc)
    reason = acc.get("disabled_reason")
    prov = oauth_control.provider_of_snapshot(acc)

    # 状态 tag
    tag = ""
    if reason == "user":
        tag = " [用户禁用]"
    elif reason == "quota":
        du = acc.get("disabled_until")
        tag = " [配额禁用]" if prov in {"workbuddy", "zhipu", "qoder"} and not du else f" [配额禁用 · 预计 {_format_bjt(du)}]"
    elif reason == "auth_error":
        tag = " [认证失败]"
    elif _account_restriction(acc):
        tag = " [供应商限制]"
    elif _account_pause(acc):
        tag = " [暂停中]"
    if prov == "antigravity" and not _antigravity_oauth_channel_enabled():
        tag += " [渠道开关已关闭]"

    # 第一行：icon + email + provider
    prov_tag = " " + _provider_tag(prov) if prov else ""
    lines = [f"{icon} <code>{ui.escape_html(email)}</code>{prov_tag}{tag}"]
    row = oauth_control.quota_snapshot(ak)
    local_period = _oauth_local_period(acc, row=row)
    period_stats = _account_period_stats(
        ak, local_period, month_snapshot=month_snapshot,
    )

    # 套餐行
    if prov == "zhipu":
        lines.append(zhipu_menu.provider_line(acc))
    elif prov == "workbuddy":
        lines.append(workbuddy_menu.provider_line(acc))
    elif prov == "qoder":
        lines.append(qoder_menu.provider_line(acc))
    elif prov == "openai":
        plan = openai_plan_label(acc.get("plan_type"))
        workspace = _openai_workspace_label(acc)
        ws_suffix = f"（{ui.escape_html(workspace)}）" if workspace else ""
        plan_parts = []
        if plan:
            plan_parts.append(f"套餐: <code>{ui.escape_html(plan)}{ws_suffix}</code>")
        reset_label = _openai_reset_credit_label_from_row(row, show_zero=False)
        if reset_label:
            plan_parts.append(f"♻️ 官方重置次数: <code>{reset_label}</code>")
        if plan_parts:
            lines.append("🏷 " + " · ".join(plan_parts))
        sub_exp = acc.get("subscription_expires_at") or ""
        if sub_exp:
            lines.append(f"📅 套餐到期: <code>{_fmt_time_full(sub_exp)}</code>")
        lines.extend(_format_openai_credits(row))
    elif prov == "claude":
        cl_label = oauth_control.claude_plan_label(acc)
        if cl_label:
            lines.append(f"🏷️ 套餐: <code>{ui.escape_html(cl_label)}</code>")
    elif prov == "xai":
        plan_line = _format_xai_provider_line(ak, detail=False)
        if plan_line:
            lines.extend(plan_line.splitlines())
    elif prov == "cursor":
        plan = str(acc.get("plan_type") or "Cursor")
        records = ((acc.get("cursor_model_catalog") or {}).get("models") or [])
        variants = sum(
            len(item.get("legacy_slugs") or []) for item in records if isinstance(item, dict)
        )
        lines.append(
            f"🏷️ 套餐: <code>{ui.escape_html(plan)}</code> · "
            f"模型 <code>{len(acc.get('models') or [])}</code> · 变体 <code>{variants}</code>"
        )
    elif prov == "antigravity":
        plan = antigravity_provider.credits_tier_label(_antigravity_raw(ak)) or "?"
        text_n, image_n = _antigravity_catalog_counts(acc)
        bits = [f"套餐: <code>{ui.escape_html(plan)}</code>", f"模型 <code>{text_n}</code>"]
        if image_n:
            bits.append(f"出图 <code>{image_n}</code>")
        lines.append("🏷️ " + " · ".join(bits))

    # 用量（5h / 7d）。Claude/OpenAI 百分比来自上游全局配额；Grok
    # 展示官方当前周期额度 + Parrot 本地累计金额/token。
    _now_ts = time.time()
    if prov == "workbuddy":
        lines.extend(workbuddy_menu.usage_block(ak).splitlines())
    elif prov == "qoder":
        lines.extend(qoder_menu.usage_block(ak).splitlines())
    elif prov == "cursor":
        lines.extend(_format_cursor_usage_block(ak, detail=False).splitlines())
    elif prov == "xai":
        lines.extend(_format_xai_official_block(ak, detail=False).splitlines())
        if row and row.get("seven_day_util") is not None:
            reset = row.get("seven_day_reset")
            since_ts = _quota_window_since_ts(reset, 7 * 86400, now_ts=_now_ts)
            detail_line = _window_usage_detail(
                ak, since_ts, _USAGE_DETAIL_INDENT_LIST, "7d",
            )
            if detail_line:
                lines.append(detail_line)
        lines.extend(_format_xai_spend_block(
            ak, detail=False, month_stats=period_stats, period=local_period,
            stats_loading=stats_loading,
        ).splitlines())
    elif prov == "antigravity":
        lines.extend(_format_antigravity_credits_block(ak, detail=False).splitlines())
    elif row:
        fh_util = None if (prov == "openai" and oauth_control.is_bogus_zero_min_openai_5h(row)) else row.get("five_hour_util")
        sd_util = row.get("seven_day_util")
        if fh_util is not None:
            reset = row.get("five_hour_reset")
            line = _format_usage_line_html("📊 5h", fh_util, reset)
            if line:
                lines.append(line)
            since_ts = _quota_window_since_ts(reset, 5 * 3600, now_ts=_now_ts)
            _d = _window_usage_detail(
                ak, since_ts, _USAGE_DETAIL_INDENT_LIST, "5h",
            )
            if _d:
                lines.append(_d)
        if sd_util is not None:
            reset = row.get("seven_day_reset")
            line = _format_usage_line_html("📊 7d", sd_util, reset)
            if line:
                lines.append(line)
            since_ts = _quota_window_since_ts(reset, 7 * 86400, now_ts=_now_ts)
            _d = _window_usage_detail(
                ak, since_ts, _USAGE_DETAIL_INDENT_LIST, "7d",
            )
            if _d:
                lines.append(_d)
        td_util = row.get("thirty_day_util")
        if td_util is not None:
            reset = row.get("thirty_day_reset")
            line = _format_usage_line_html("📊 30d", td_util, reset)
            if line:
                lines.append(line)
        fable_util, fable_reset = oauth_control.fable_display_from_quota_row(row)
        if prov == "claude" and fable_util is not None:
            line = _format_usage_line_html("📊 Fable 7d", fable_util, fable_reset)
            if line:
                lines.append(line)
            since_ts = _quota_window_since_ts(fable_reset, 7 * 86400, now_ts=_now_ts)
            _d = _window_usage_detail(
                ak, since_ts, _USAGE_DETAIL_INDENT_LIST, "fable-7d",
            )
            if _d:
                lines.append(_d)
        if fh_util is None and sd_util is None and td_util is None and fable_util is None:
            if prov == "xai":
                lines.append("📊 官方额度: <i>尚未获取</i>")
            else:
                lines.append("📊 用量: <i>尚未获取</i>")
    else:
        if prov == "xai":
            lines.append("📊 官方额度: <i>尚未获取</i>")
        else:
            lines.append("📊 用量: <i>尚未获取</i>")

    if prov == "zhipu":
        lines.extend(zhipu_menu.extra_usage_lines(ak))

    # 本地累计严格使用该账户的实际/推定周期；无统一 Provider 周期时才保留
    # 明确标注的“本地自然月”，不再把自然月冒充套餐或账单周期。
    ts = period_stats
    if stats_loading and prov != "xai" and not _has_local_usage_or_billing(ts):
        lines.append(f"💎 {local_period['usage_label']}: <i>统计初始化中</i>")
    elif prov == "antigravity":
        if _has_local_usage_or_billing(ts):
            prompt = ui.prompt_total(ts["input"], ts["cache_creation"], ts["cache_read"])
            stat_line = f"💎 {local_period['usage_label']}: ↑ {ui.fmt_tokens(prompt)} · ↓ {ui.fmt_tokens(ts['output'])}"
            if (ts.get("cache_read") or 0) > 0:
                stat_line += f" · {ui.fmt_cache_phrase(ts['cache_read'], prompt)}"
            lines.append(stat_line)
            if ts.get("avg_tps") is not None:
                lines.append(
                    f"⚡ TPS: 平均 {ui.fmt_tps(ts.get('avg_tps'))} · "
                    f"峰值 {ui.fmt_tps(ts.get('max_tps'))} · "
                    f"最低 {ui.fmt_tps(ts.get('min_tps'))}"
                )
            lines.append(_format_period_cost_with_week_projection(
                ak, ts, local_period["money_label"],
            ))
        else:
            lines.append(f"💎 {local_period['usage_label']}: <i>暂无本地请求</i>")
    elif prov != "xai" and _has_local_usage_or_billing(ts):
        prompt = ui.prompt_total(ts["input"], ts["cache_creation"], ts["cache_read"])
        stat_line = f"💎 {local_period['usage_label']}: ↑ {ui.fmt_tokens(prompt)} · ↓ {ui.fmt_tokens(ts['output'])}"
        if (ts.get("cache_read") or 0) > 0:
            stat_line += f" · {ui.fmt_cache_phrase(ts['cache_read'], prompt)}"
        lines.append(stat_line)
        if ts.get("avg_tps") is not None:
            lines.append(
                f"⚡ TPS: 平均 {ui.fmt_tps(ts.get('avg_tps'))} · "
                f"峰值 {ui.fmt_tps(ts.get('max_tps'))} · "
                f"最低 {ui.fmt_tps(ts.get('min_tps'))}"
            )
        if prov == "cursor":
            # 列表只展示真实可用的本地金额；“未计价”属于诊断状态，留在详情页。
            if int(ts.get("actual_costed_success") or 0) > 0:
                lines.append(
                    f"💵 {local_period['money_label']} {_format_cursor_local_cost(ts)}"
                )
        else:
            lines.append(_format_period_cost_with_week_projection(
                ak, ts, local_period["money_label"],
            ))

    if prov == "workbuddy" and not stats_loading and not _has_local_usage_or_billing(ts):
        lines.append(f"💎 {local_period['usage_label']}: ↑ 0 · ↓ 0")
        lines.append(f"💵 {local_period['money_label']} $0.00")

    # 冷却状态
    ck = f"oauth:{ak}"
    cds = [
        e for e in oauth_control.cooldown_entries_snapshot()
        if e.get("channel_key") == ck
    ]
    account_pause = next((e for e in cds if e.get("model") == ACCOUNT_SCOPE), None)
    if account_pause:
        if is_account_restriction(acc.get("provider"), account_pause):
            lines.append("⛔ 供应商限制账户 · 暂停全部模型，请在官方客户端申诉")
        else:
            label = ui.escape_html(_format_account_pause_label(acc, account_pause))
            until_str = _format_ms_bjt(account_pause.get("cooldown_until"))
            suffix = f" · 预计 {until_str} 恢复" if until_str else ""
            lines.append(f"⏸ {label} · 暂停全部模型{suffix}")
        cds = [e for e in cds if e.get("model") != ACCOUNT_SCOPE]
    cds, quota_groups = _split_cursor_quota_pauses(acc, cds)
    if quota_groups:
        paused_n = sum(len(entries) for entries in quota_groups.values())
        lines.append(f"⏸ 配额暂停 {paused_n} 个已启用模型（非故障）")
    if cds:
        perm_n = sum(1 for e in cds if e.get("cooldown_until") == -1)
        cool_n = len(cds) - perm_n
        parts = []
        if perm_n:
            parts.append(f"🔴 永久冻结 {perm_n} 个模型")
        if cool_n:
            parts.append(f"🟠 冷却 {cool_n} 个模型")
        lines.append("⚠ " + " · ".join(parts))

    return "\n".join(lines)


def _format_usage_block(account_key: str, *, month_snapshot: dict | None = None,
                        stats_loading: bool = False) -> str:
    provider = oauth_control.provider_of_snapshot(account_key)
    row = oauth_control.quota_snapshot(account_key)
    account = oauth_control.account_snapshot(account_key) or account_key
    local_period = _oauth_local_period(account, row=row)
    period_stats = _account_period_stats(
        account_key, local_period, month_snapshot=month_snapshot,
    )
    if provider == "workbuddy":
        return workbuddy_menu.usage_block(account_key, detail=True)
    if provider == "qoder":
        return qoder_menu.usage_block(account_key, detail=True)
    if provider == "cursor":
        return _format_cursor_usage_block(account_key, detail=True)
    if provider == "antigravity":
        return _format_antigravity_credits_block(account_key, detail=True)
    if provider == "xai":
        return _format_xai_official_block(account_key, detail=True) + "\n\n" + _format_xai_spend_block(
            account_key, detail=True, month_stats=period_stats, period=local_period,
            stats_loading=stats_loading,
        )
    if not row:
        if provider == "zhipu":
            account = oauth_control.account_snapshot(account_key) or {}
            pending = "初始化完成后自动获取额度。" if not (account.get("model_key") or account.get("project_key_id")) else "尚未获取用量，可点「刷新额度」。"
            return "\n".join([pending, *zhipu_menu.extra_usage_lines(account_key, detail=True)])
        return "尚未获取用量（点「刷新用量/重置卡」试试）"

    out = _format_openai_credits(row, detail=True) if provider == "openai" else []
    _now_ts = time.time()
    _detail_window_seconds = {
        "five_hour_util": 5 * 3600,
        "seven_day_util": 7 * 86400,
    }
    usage_rows = [
        ("⏱ 5h", None if (provider == "openai" and oauth_control.is_bogus_zero_min_openai_5h(row)) else row.get("five_hour_util"), row.get("five_hour_reset"), "five_hour_util"),
        ("📅 7d", row.get("seven_day_util"), row.get("seven_day_reset"), "seven_day_util"),
        ("📆 30d", row.get("thirty_day_util"), row.get("thirty_day_reset"), "thirty_day_util"),
        ("🤖 Sonnet 7d", row.get("sonnet_util"), row.get("sonnet_reset"), None),
        ("🧠 Opus 7d", row.get("opus_util"), row.get("opus_reset"), None),
    ]
    if provider == "claude":
        fable_util, fable_reset = oauth_control.fable_display_from_quota_row(row)
        usage_rows.append(("📖 Fable 7d", fable_util, fable_reset, None))
    for label, util, reset, util_k in usage_rows:
        line = _format_usage_line_text(label, util, reset)
        if line:
            out.append(line)
            if util_k in _detail_window_seconds:
                since_ts = _quota_window_since_ts(
                    reset, _detail_window_seconds[util_k], now_ts=_now_ts,
                )
                window_name = "5h" if util_k == "five_hour_util" else "7d"
                _d = _window_usage_detail(
                    account_key, since_ts, _USAGE_DETAIL_INDENT_BLOCK, window_name,
                )
                if _d:
                    out.append(_d)

    if provider == "openai":
        codex = oauth_control.usage_from_quota_row(row).get("openai") or {}
        spend = codex.get("spend_control") or {}
        if spend.get("reached") is True:
            out.append("🔒 工作区消费上限已达到")
        for family in codex.get("additional_rate_limits") or []:
            name = ui.escape_html(str(family.get("limit_name") or family.get("limit_id") or "额外额度"))
            for key in ("primary", "secondary"):
                window = family.get(key) or {}
                minutes = window.get("window_minutes")
                if isinstance(minutes, (int, float)) and minutes > 0:
                    duration = (f"{minutes / 1440:g}d" if minutes % 1440 == 0 else
                                f"{minutes / 60:g}h" if minutes % 60 == 0 else f"{minutes:g}m")
                else:
                    duration = "主窗口" if key == "primary" else "次窗口"
                reset = window.get("reset_at")
                reset_iso = None
                if reset is not None:
                    try:
                        reset_iso = datetime.fromtimestamp(int(reset), tz=timezone.utc).isoformat()
                    except (TypeError, ValueError, OverflowError, OSError):
                        pass
                line = _format_usage_line_text(
                    f"📊 {name} {duration}", window.get("used_percent"), reset_iso,
                )
                if line:
                    out.append(line)

    ex_used = row.get("extra_used")
    ex_limit = row.get("extra_limit")
    ex_util = row.get("extra_util")
    if ex_limit and ex_limit > 0:
        if _usage_display_mode() == _USAGE_DISPLAY_REMAINING:
            remaining = max(0.0, float(ex_limit) - float(ex_used or 0))
            out.append(
                f"💰 额外: 剩余 ${remaining:.2f} / ${ex_limit:.2f} "
                f"({_usage_display_percent(ex_util):.1f}%)"
                f"{ui.quota_progress_html(_usage_display_percent(ex_util))}"
            )
        else:
            out.append(
                f"💰 额外: 已用 ${ex_used or 0:.2f} / ${ex_limit:.2f} "
                f"({_usage_display_percent(ex_util):.1f}%)"
                f"{ui.quota_progress_html(_usage_display_percent(ex_util))}"
            )

    if provider == "zhipu":
        out.extend(zhipu_menu.extra_usage_lines(account_key, detail=True))

    fetched = row.get("fetched_at")
    if fetched:
        dt = datetime.fromtimestamp(fetched / 1000, tz=_BJT)
        out.append(f"\n<i>更新于 {dt.strftime('%H:%M:%S')}</i>")
    return "\n".join(out) if out else "(无数据)"


# ─── 列表视图 ─────────────────────────────────────────────────────

_PAGE_SIZE = 4  # 每页显示账户数

_FILTER_ALL = "all"
_FILTER_AVAILABLE = "available"
_FILTER_QUOTA = "quota"
_FILTER_INVALID = "invalid"
_FILTER_LABELS = {
    _FILTER_ALL: "全部",
    _FILTER_AVAILABLE: "可用",
    _FILTER_QUOTA: "限额",
    _FILTER_INVALID: "失效",
}


def _antigravity_image_models_for_settings() -> list[str]:
    cfg = oauth_control.config_snapshot().get("antigravityOAuth")
    raw = cfg.get("imageModels") if isinstance(cfg, dict) else None
    if not isinstance(raw, list):
        return []
    return [str(x) for x in raw if str(x).strip()]


def _antigravity_catalog_counts(acc: dict) -> tuple[int, int]:
    models = acc.get("models") or []
    text_n = len([item for item in models if str(item).strip()])
    return text_n, 0


def _quota_monitor_values() -> tuple[bool, int, float]:
    qm = oauth_control.config_snapshot().get("quotaMonitor") or {}
    enabled = bool(qm.get("enabled", False))
    interval = int(qm.get("intervalSeconds", 60) or 60)
    threshold = float(qm.get("disableThresholdPercent", 95) or 95)
    return enabled, interval, threshold


def _cch_enabled() -> bool:
    # 新 UI 只保留 disabled / dynamic；历史 static 不再作为可选模式展示。
    return str(oauth_control.config_snapshot().get("cchMode", "disabled")) == "dynamic"


def _cch_status_label() -> str:
    return "✅ 已启用" if _cch_enabled() else "🚫 已关闭"


def _antigravity_tls_fingerprint_enabled() -> bool:
    from ...oauth import antigravity as ag_provider

    enabled, _ = ag_provider.resolve_tls_fingerprint(
        oauth_control.config_snapshot().get("antigravityOAuth")
    )
    return enabled


def _usage_toggle_target_label() -> str:
    target = _USAGE_DISPLAY_USED if _usage_display_mode() == _USAGE_DISPLAY_REMAINING else _USAGE_DISPLAY_REMAINING
    return _usage_display_label(target)


def _settings_text_and_kb() -> tuple[str, dict]:
    mode_label = _usage_display_label()
    quota_enabled, quota_interval, quota_threshold = _quota_monitor_values()
    quota_status = "✅ 已启用" if quota_enabled else "🚫 已停用"
    cch_enabled = _cch_enabled()
    cch_action = "关闭" if cch_enabled else "开启"
    fingerprint_enabled = _antigravity_tls_fingerprint_enabled()
    fingerprint_action = "关闭" if fingerprint_enabled else "开启"
    fingerprint_status = "✅ 已启用" if fingerprint_enabled else "🚫 已关闭"
    progress_enabled = ui.quota_progress_enabled()
    progress_status = "开启" if progress_enabled else "关闭"

    text = "\n".join([
        "⚙️ <b>OAuth 账户设置</b>",
        "",
        "模型目录与媒体设置已统一归位到模型中心；这里保留 OAuth 非模型设置。",
        "",
        "🎭 <b>CCH 模式（Claude Code 伪装）</b>",
        f"当前模式: {_cch_status_label()}",
        "控制普通请求的校验生成；原生 CC 已带校验时，修改后始终重新计算。",
        "",
        "🛡️ <b>Antigravity 指纹伪装</b>",
        f"当前状态: {fingerprint_status}",
        "",
        "📊 <b>用量显示模式</b>",
        f"当前模式: {mode_label}",
        f"黑白进度条: {progress_status}",
        "",
        "📈 <b>OAuth 配额监控</b>",
        f"状态: {quota_status}",
        f"检查间隔: <code>{quota_interval}s</code>",
        f"禁用阈值: <code>{quota_threshold:.0f}%</code>",
    ])
    rows = [
        [ui.btn("📈 配额监控", "oa:quota")],
        [ui.btn(f"📊 显示: {_usage_toggle_target_label()}", "oa:usage_mode:toggle")],
        [ui.btn(f"🎭 CCH模式：{cch_action}", "oa:cch_toggle"),
         ui.btn(f"📊 进度条: {progress_status}", "oa:progress_bar:toggle")],
        [ui.btn(f"🛡 AG指纹：{fingerprint_action}", "oa:antigravity_tls_toggle")],
        [ui.btn("🏠 返回主菜单", "menu:main"),
         ui.btn("◀ 返回OAuth账户", "menu:oauth")],
    ]
    return text, ui.inline_kb(rows)


def on_settings(chat_id: int, message_id: int, cb_id: Optional[str] = None) -> None:
    if str((states.get_state(chat_id) or {}).get("action") or "").startswith("odm_"):
        states.pop_state(chat_id)
    if cb_id is not None:
        ui.answer_cb(cb_id)
    text, kb = _settings_text_and_kb()
    ui.edit(chat_id, message_id, text, reply_markup=kb)


def on_toggle_usage_display_mode(chat_id: int, message_id: int, cb_id: str) -> None:
    old_mode = _usage_display_mode()
    new_mode = _USAGE_DISPLAY_REMAINING if old_mode == _USAGE_DISPLAY_USED else _USAGE_DISPLAY_USED

    oauth_control.update_telegram_preferences(
        _management_context(chat_id),
        usage_display_mode=OAuthUsageDisplayMode(new_mode),
    )
    ui.answer_cb(cb_id, f"已切换为{_usage_display_label(new_mode)}")
    text, kb = _settings_text_and_kb()
    ui.edit(chat_id, message_id, text, reply_markup=kb)


def on_toggle_cch_mode(chat_id: int, message_id: int, cb_id: str) -> None:
    new_mode = "disabled" if _cch_enabled() else "dynamic"
    oauth_control.update_settings(
        _management_context(chat_id), cch_mode=CchMode(new_mode),
    )
    ui.answer_cb(cb_id, "CCH 已开启" if new_mode == "dynamic" else "CCH 已关闭")
    text, kb = _settings_text_and_kb()
    ui.edit(chat_id, message_id, text, reply_markup=kb)


def on_toggle_antigravity_tls_fingerprint(
    chat_id: int, message_id: int, cb_id: str,
) -> None:
    from ...management_control.errors import ManagementError

    new_value = not _antigravity_tls_fingerprint_enabled()
    try:
        oauth_control.update_settings(
            _management_context(chat_id),
            antigravity_tls_fingerprint_enabled=new_value,
        )
    except ManagementError as exc:
        ui.answer_cb(
            cb_id,
            f"无法更新 Antigravity 指纹开关：{exc}",
            show_alert=True,
        )
        return
    ui.answer_cb(
        cb_id,
        "Antigravity 指纹伪装已开启" if new_value else "Antigravity 指纹伪装已关闭",
    )
    text, kb = _settings_text_and_kb()
    ui.edit(chat_id, message_id, text, reply_markup=kb)


def on_toggle_quota_progress_bar(chat_id: int, message_id: int, cb_id: str) -> None:
    new_value = not ui.quota_progress_enabled()
    oauth_control.update_telegram_preferences(
        _management_context(chat_id), quota_progress_bar=new_value,
    )
    ui.answer_cb(cb_id, "黑白进度条已开启" if new_value else "黑白进度条已关闭")
    text, kb = _settings_text_and_kb()
    ui.edit(chat_id, message_id, text, reply_markup=kb)


def _quota_menu_text_and_kb() -> tuple[str, dict]:
    enabled, interval, threshold = _quota_monitor_values()
    status = "✅ 已启用" if enabled else "🚫 已停用"
    toggle_label = "🚫 停用" if enabled else "✅ 启用"
    text = "\n".join([
        "📈 <b>OAuth 配额监控</b>",
        "",
        f"状态: <b>{status}</b>",
        f"检查间隔: <code>{interval}s</code>",
        f"禁用阈值: <code>{threshold:.0f}%</code>",
        "",
        "<b>说明：</b>",
        "• 启用后，每 N 秒拉一次每个 OAuth 账号的 usage",
        "• 任一指标（5h / 7d / Sonnet 7d / Opus 7d）≥ 阈值则自动禁用账号",
        "• resets_at 过后 + 全部指标 &lt; 阈值 → 自动恢复",
        "",
        "<i>⚠ 频繁请求 /api/oauth/usage 可能被 Anthropic 风控盯上；建议保持 ≥60s 间隔。</i>",
    ])
    rows = [
        [ui.btn(toggle_label, "oa:quota_toggle")],
        [ui.btn("✏ 修改间隔（秒）", "oa:edit:quota_interval"),
         ui.btn("✏ 修改阈值（%）", "oa:edit:quota_threshold")],
        [ui.btn("🏠 返回主菜单", "menu:main"),
         ui.btn("◀ 返回账户设置", "oa:settings")],
    ]
    return text, ui.inline_kb(rows)


def on_quota_menu(chat_id: int, message_id: int, cb_id: Optional[str] = None) -> None:
    if cb_id is not None:
        ui.answer_cb(cb_id)
    text, kb = _quota_menu_text_and_kb()
    ui.edit(chat_id, message_id, text, reply_markup=kb)


def on_quota_toggle(chat_id: int, message_id: int, cb_id: str) -> None:
    cur = bool((oauth_control.config_snapshot().get("quotaMonitor") or {}).get("enabled", False))
    new_val = not cur
    oauth_control.update_settings(
        _management_context(chat_id), quota_enabled=new_val,
    )
    ui.answer_cb(cb_id, "已启用" if new_val else "已停用")
    text, kb = _quota_menu_text_and_kb()
    ui.edit(chat_id, message_id, text, reply_markup=kb)


def on_edit_quota_interval(chat_id: int, message_id: int, cb_id: str) -> None:
    ui.answer_cb(cb_id)
    states.set_state(chat_id, "oa_quota_interval")
    ui.edit(
        chat_id, message_id,
        "请输入配额监控间隔（秒，正整数，建议 ≥ 60）：",
        reply_markup=ui.inline_kb([[ui.btn("❌ 取消", "oa:quota")]]),
    )


def on_quota_interval_input(chat_id: int, text: str) -> None:
    try:
        v = int((text or "").strip())
    except ValueError:
        ui.send(chat_id, "❌ 非法数字，请重新输入：")
        return
    if v < 10:
        ui.send(chat_id, "❌ 间隔不能小于 10 秒，请重新输入（建议 ≥ 60s 避免被风控）：")
        return
    if v > 86400:
        ui.send(chat_id, "❌ 间隔不能超过 86400 秒（1 天），请重新输入：")
        return
    oauth_control.update_settings(
        _management_context(chat_id), interval_seconds=v,
    )
    states.pop_state(chat_id)
    ui.send(
        chat_id, f"✅ 配额监控间隔已更新为 <code>{v}s</code>",
        reply_markup=ui.inline_kb([[ui.btn("🏠 返回主菜单", "menu:main"), ui.btn("◀ 返回账户设置", "oa:settings")]]),
    )


def on_edit_quota_threshold(chat_id: int, message_id: int, cb_id: str) -> None:
    ui.answer_cb(cb_id)
    states.set_state(chat_id, "oa_quota_threshold")
    ui.edit(
        chat_id, message_id,
        "请输入禁用阈值（百分比，1-100）：\n"
        "<i>任一指标到达阈值即禁用该账号。常见值：90 / 95 / 98 / 99</i>",
        reply_markup=ui.inline_kb([[ui.btn("❌ 取消", "oa:quota")]]),
    )


def on_quota_threshold_input(chat_id: int, text: str) -> None:
    try:
        v = float((text or "").strip().rstrip("%"))
    except ValueError:
        ui.send(chat_id, "❌ 非法数字，请重新输入（如 98）：")
        return
    if v < 1 or v > 100:
        ui.send(chat_id, "❌ 阈值需在 1-100 之间，请重新输入：")
        return

    oauth_control.update_settings(
        _management_context(chat_id), threshold_percent=v,
    )
    states.pop_state(chat_id)
    ui.send(
        chat_id, f"✅ 配额禁用阈值已更新为 <code>{v:.0f}%</code>",
        reply_markup=ui.inline_kb([[ui.btn("🏠 返回主菜单", "menu:main"), ui.btn("◀ 返回账户设置", "oa:settings")]]),
    )


def _normalize_filter(value: str | None) -> str:
    key = (value or "").strip().lower()
    return key if key in _FILTER_LABELS else _FILTER_ALL


def _filter_account(acc: dict, filter_key: str) -> bool:
    filter_key = _normalize_filter(filter_key)
    if filter_key == _FILTER_AVAILABLE:
        if acc.get("provider") == "antigravity" and not _antigravity_oauth_channel_enabled():
            return False
        if acc.get("provider") == "zhipu" and not zhipu_menu.model_route_available(acc):
            return False
        return (bool(acc.get("enabled", True)) and not acc.get("disabled_reason")
                and not _account_restriction(acc) and not _account_pause(acc))
    if filter_key == _FILTER_QUOTA:
        return acc.get("disabled_reason") == "quota"
    if filter_key == _FILTER_INVALID:
        return acc.get("disabled_reason") == "auth_error"
    return True


def _page_callback(page: int, filter_key: str = _FILTER_ALL) -> str:
    page = max(1, int(page or 1))
    filter_key = _normalize_filter(filter_key)
    if filter_key == _FILTER_ALL:
        return f"oa:page:{page}"
    return f"oa:page:{page}:{filter_key}"


def _parse_page_filter(payload: str, default_page: int = 1, default_filter: str = _FILTER_ALL) -> tuple[int, str]:
    raw = (payload or "").strip()
    filter_key = _normalize_filter(default_filter)
    if not raw or raw == "noop":
        return default_page, filter_key

    if ":" in raw:
        left, _, maybe_filter = raw.rpartition(":")
        if maybe_filter in _FILTER_LABELS:
            filter_key = maybe_filter
            raw = left

    try:
        page = int(raw)
    except (TypeError, ValueError):
        page = default_page
    return max(1, page), filter_key


def _build_pagination_row(current: int, total_pages: int, filter_key: str = _FILTER_ALL) -> list[dict]:
    """构建翻页按钮行。

    • 总页数 ≤ 10：⬅ 上一页 / ➡ 下一页
    • 总页数 > 10：页码按钮组，当前页加 [] 标记
    """
    if total_pages <= 1:
        return []

    if total_pages <= 10:
        # 上一页 / 下一页 样式（首末页按钮保留但显示为禁用态）
        btns: list[dict] = []
        if current > 1:
            btns.append(ui.btn("⬅ 上一页", _page_callback(current - 1, filter_key)))
        else:
            btns.append(ui.btn("◁ 上一页", "oa:page:noop"))
        btns.append(ui.btn(f"{current}/{total_pages}", "oa:page:noop"))
        if current < total_pages:
            btns.append(ui.btn("➡ 下一页", _page_callback(current + 1, filter_key)))
        else:
            btns.append(ui.btn("下一页 ▷", "oa:page:noop"))
        return btns

    # 页码按钮组：显示当前页附近的窗口（最多 5 个）
    window = 2
    lo = max(1, current - window)
    hi = min(total_pages, current + window)
    # 补齐到至少 5 个
    if hi - lo + 1 < 5:
        if lo == 1:
            hi = min(total_pages, lo + 4)
        else:
            lo = max(1, hi - 4)

    page_btns: list[dict] = []
    if lo > 1:
        page_btns.append(ui.btn("1", _page_callback(1, filter_key)))
        if lo > 2:
            page_btns.append(ui.btn("…", "oa:page:noop"))
    for p in range(lo, hi + 1):
        if p == current:
            page_btns.append(ui.btn(f"[{p}]", "oa:page:noop"))
        else:
            page_btns.append(ui.btn(str(p), _page_callback(p, filter_key)))
    if hi < total_pages:
        if hi < total_pages - 1:
            page_btns.append(ui.btn("…", "oa:page:noop"))
        page_btns.append(ui.btn(str(total_pages), _page_callback(total_pages, filter_key)))
    return page_btns


def _split_short_page_filter(payload: str, default_page: int = 1, default_filter: str = _FILTER_ALL) -> tuple[str, int, str]:
    """解析带可选页码/过滤条件的 callback payload。

    新格式：<short>:<page>:<filter>；旧格式：<short>:<page> / <short>。
    """
    raw = (payload or "").strip()
    filter_key = _normalize_filter(default_filter)
    if ":" not in raw:
        return raw, default_page, filter_key

    head = raw
    maybe_head, _, maybe_filter = raw.rpartition(":")
    if maybe_filter in _FILTER_LABELS:
        filter_key = maybe_filter
        head = maybe_head

    if ":" not in head:
        return head, default_page, filter_key
    short, _, page_s = head.rpartition(":")
    try:
        page = int(page_s)
    except ValueError:
        return raw, default_page, filter_key
    if page < 1:
        page = default_page
    return short, page, filter_key


def _split_short_page(payload: str, default_page: int = 1) -> tuple[str, int]:
    short, page, _ = _split_short_page_filter(payload, default_page=default_page)
    return short, page


def _callback_payload(short: str, page: int, filter_key: str = _FILTER_ALL) -> str:
    try:
        p = int(page or 1)
    except (TypeError, ValueError):
        p = 1
    filter_key = _normalize_filter(filter_key)
    if filter_key == _FILTER_ALL:
        return f"{short}:{max(1, p)}"
    return f"{short}:{max(1, p)}:{filter_key}"


def _maybe_suffix_status_banner(text: str) -> str:
    """在文本底部追加 banner：上游故障 + 新版本可用（任一存在即拼到末尾）。"""
    extras: list[str] = []
    try:
        line = status_monitor.get_active_summary()
        if line:
            extras.append(line)
    except Exception:
        pass
    try:
        line = update_checker.get_update_banner()
        if line:
            extras.append(line)
    except Exception:
        pass
    if not extras:
        return text
    return text + "\n\n" + "\n".join(extras)


def _list_text_and_kb(page: int = 1, filter_key: str = _FILTER_ALL, *,
                      month_snapshot: dict | None = None,
                      stats_loading: bool = False) -> tuple[str, dict]:
    accounts_all = oauth_control.account_entries_snapshot()
    filter_key = _normalize_filter(filter_key)
    # 常用列表只读取本地状态与主动维护的月度快照。保留既有的本地配额
    # 阈值收敛（不访问网络）；远端用量仍只由显式刷新操作负责。
    account_keys = _refreshable_account_keys_for_ui(accounts_all)
    for account_key in account_keys:
        try:
            oauth_control.evaluate_cached_quota_raw(account_key)
        except Exception as exc:
            safe_diagnostics.report(exc, operation="list_text_and_kb")
    if account_keys:
        accounts_all = oauth_control.account_entries_snapshot()
    total_all = len(accounts_all)
    channel_closed = sum(1 for a in accounts_all
                         if a.get("provider") == "antigravity" and not _antigravity_oauth_channel_enabled())
    normal = sum(1 for a in accounts_all
                 if a.get("enabled", True) and not a.get("disabled_reason")
                 and not _account_restriction(a) and not _account_pause(a)
                 and not (a.get("provider") == "antigravity" and not _antigravity_oauth_channel_enabled()))
    quota_disabled = sum(1 for a in accounts_all if a.get("disabled_reason") == "quota")
    user_disabled = sum(1 for a in accounts_all if a.get("disabled_reason") == "user")
    auth_err = sum(1 for a in accounts_all if a.get("disabled_reason") == "auth_error")
    # 只有总账户数超过一页时才需要筛选；一页内全部看得见，强制回到全部视图。
    show_filter_row = total_all > _PAGE_SIZE
    if not show_filter_row:
        filter_key = _FILTER_ALL
        accounts = list(accounts_all)
    else:
        accounts = [a for a in accounts_all if _filter_account(a, filter_key)]
    total = len(accounts)

    # 冷却统计：按 oauth:email 聚合；一个账号只要有任何模型处于冷却，就计数一次
    cd_keys_any: set[str] = set()
    cd_keys_perm: set[str] = set()
    quota_pause_keys: set[str] = set()
    accounts_by_channel = {f"oauth:{_account_key(a)}": a for a in accounts_all}
    for e in oauth_control.cooldown_entries_snapshot():
        ck = e.get("channel_key", "")
        if not ck.startswith("oauth:"):
            continue
        account = accounts_by_channel.get(ck)
        if account is not None:
            faults, groups = _split_cursor_quota_pauses(account, [e])
            if groups:
                quota_pause_keys.add(ck)
            if not faults:
                continue
        cd_keys_any.add(ck)
        if e.get("cooldown_until") == -1:
            cd_keys_perm.add(ck)
    cooling_only = len(cd_keys_any - cd_keys_perm)
    permanent = len(cd_keys_perm)

    import math
    total_pages = max(1, math.ceil(total / _PAGE_SIZE)) if total else 1
    page = max(1, min(page, total_pages))
    page_info = f" | 第 {page}/{total_pages} 页" if total_pages > 1 else ""

    summary = (
        f"🔐 <b>OAuth 账户管理</b>\n"
        f"共 {total_all} 个账户 | 正常 {normal}"
        + (f" | 🔌 渠道关闭 {channel_closed}" if channel_closed else "")
        + (f" | 配额 {quota_disabled}" if quota_disabled else "")
        + (f" | 用户禁用 {user_disabled}" if user_disabled else "")
        + (f" | 认证失败 {auth_err}" if auth_err else "")
        + (f" | ⏸ 配额暂停 {len(quota_pause_keys)}" if quota_pause_keys else "")
        + (f" | ⚠ 冷却 {cooling_only}" if cooling_only else "")
        + (f" | 🔴 永久 {permanent}" if permanent else "")
        + page_info
    )
    if filter_key != _FILTER_ALL:
        summary += f"\n当前过滤: <b>{_FILTER_LABELS.get(filter_key, '全部')}</b>"
    if stats_loading and accounts_all:
        summary += "\n⏳ Parrot 本地统计初始化中，账户管理功能可正常使用。"

    if not accounts:
        empty_hint = "暂无账户，点击下方「➕ 新增账户」添加。" if not accounts_all else "当前过滤条件下暂无账户。"
        text = summary + f"\n\n{empty_hint}"
    else:
        start = (page - 1) * _PAGE_SIZE
        end = min(start + _PAGE_SIZE, total)
        page_accounts = accounts[start:end]
        lines = [summary, ""]
        for i, acc in enumerate(page_accounts, start=start + 1):
            # 序号 + 账号多行块；序号前缀追加到块的第一行
            block = _format_account_block(
                acc, month_snapshot=month_snapshot, stats_loading=stats_loading,
            )
            first, _, rest = block.partition("\n")
            lines.append(f"{i}. {first}")
            if rest:
                lines.append(rest)
            lines.append("")
        text = "\n".join(lines).rstrip()

    # ── 按钮区 ──
    rows: list[list[dict]] = []

    # 当前页账户按钮（每行 2 个，图标在邮箱前面）
    start = (page - 1) * _PAGE_SIZE
    end = min(start + _PAGE_SIZE, total)
    page_accs = accounts[start:end]
    for idx in range(0, len(page_accs), 2):
        row_btns: list[dict] = []
        for offset, acc in enumerate(page_accs[idx:idx + 2], start=idx):
            email = _account_display(acc)
            ak = _account_key(acc)
            short = ui.register_code(ak)
            provider = oauth_control.provider_of_snapshot(acc)
            num = start + offset + 1
            row_btns.append(ui.provider_button(
                f"{num}. {email}",
                f"oa:view:{_callback_payload(short, page, filter_key)}",
                provider,
            ))
        rows.append(row_btns)

    # 翻页/排序：当前列表只有一页时不显示。
    if total_pages > 1:
        pag_row = _build_pagination_row(page, total_pages, filter_key)
        if accounts_all:
            pag_row.append(ui.btn("↕ 排序", f"oa:sort:{page}:{filter_key}"))
        if pag_row:
            rows.append(pag_row)

    # 过滤按钮：总账户数超过一页时才显示。
    if show_filter_row:
        rows.append([
            ui.btn(f"全部{'√' if filter_key == _FILTER_ALL else ''}", _page_callback(1, _FILTER_ALL)),
            ui.btn(f"可用{'√' if filter_key == _FILTER_AVAILABLE else ''}", _page_callback(1, _FILTER_AVAILABLE)),
            ui.btn(f"限额{'√' if filter_key == _FILTER_QUOTA else ''}", _page_callback(1, _FILTER_QUOTA)),
            ui.btn(f"失效{'√' if filter_key == _FILTER_INVALID else ''}", _page_callback(1, _FILTER_INVALID)),
        ])

    # 操作按钮（每页都有）
    refresh_cb = f"oa:refresh_all:{page}" if filter_key == _FILTER_ALL else f"oa:refresh_all:{page}:{filter_key}"
    rows.append([
        ui.btn("➕ 新增账户", "oa:add"),
        ui.btn("🧨 移除失效", "oa:invalid:list"),
        ui.btn("🔄 刷新用量/重置卡", refresh_cb),
    ])
    rows.append([
        ui.btn("⚙️ 账户设置", "oa:settings"),
        ui.btn("◀ 返回主菜单", "menu:main"),
    ])
    return ui.truncate(_maybe_suffix_status_banner(text)), ui.inline_kb(rows)


def _oauth_window_specs(accounts: list[dict]) -> list[tuple[tuple, str, float]]:
    specs: list[tuple[tuple, str, float]] = []
    now_ts = time.time()
    for account in accounts:
        account_key = _account_key(account)
        provider = oauth_control.provider_of_snapshot(account_key)
        row = oauth_control.quota_snapshot(account_key)
        local_period = _oauth_local_period(account, row=row)
        if local_period.get("stats_window") == "account-period":
            specs.append((
                _window_stats_cache_key(account_key, "account-period"),
                account_key,
                float(local_period["since"]),
            ))
        if not row:
            continue
        for window_name, util_key, reset_key, seconds in (
            ("5h", "five_hour_util", "five_hour_reset", 5 * 3600),
            ("7d", "seven_day_util", "seven_day_reset", 7 * 86400),
        ):
            if row.get(util_key) is None:
                continue
            since = _quota_window_since_ts(row.get(reset_key), seconds, now_ts=now_ts)
            if window_name == "7d" and provider == "xai":
                billing = (_xai_raw_from_row(row).get("billing") or {})
                if billing.get("period_type") == "USAGE_PERIOD_TYPE_WEEKLY":
                    period_start = _parse_iso(billing.get("period_start"))
                    if period_start is not None:
                        since = period_start.timestamp()
            specs.append((
                _window_stats_cache_key(account_key, window_name), account_key, since,
            ))
        if provider == "claude":
            fable_util, fable_reset = oauth_control.fable_display_from_quota_row(row)
            if fable_util is not None:
                since = _quota_window_since_ts(fable_reset, 7 * 86400, now_ts=now_ts)
                specs.append((
                    _window_stats_cache_key(account_key, "fable-7d"), account_key, since,
                ))
        if provider == "antigravity":
            groups = _antigravity_raw_from_row(row).get("quota_groups") or []
            for idx, group in enumerate(groups):
                if not isinstance(group, dict):
                    continue
                for bucket in group.get("buckets") or []:
                    if not isinstance(bucket, dict) or str(bucket.get("window") or "").strip() != "weekly":
                        continue
                    if bucket.get("remaining_fraction") is None:
                        continue
                    since = _quota_window_since_ts(bucket.get("reset_time"), 7 * 86400, now_ts=now_ts)
                    specs.append((
                        _window_stats_cache_key(account_key, f"ag-7d:{idx}"), account_key, since,
                    ))
    return specs


def _load_oauth_window_stats(account_key: str, since: float, window_name: str) -> dict:
    if window_name == "fable-7d":
        account = oauth_control.account_snapshot(account_key) or {}
        return oauth_control.tokens_for_channel_models_snapshot(
            f"oauth:{account_key}", oauth_control.claude_fable_models(account), since,
        )
    if window_name.startswith("ag-7d:"):
        from src.management_control.oauth.account_card import _antigravity_group_models
        account = oauth_control.account_snapshot(account_key) or {}
        groups = _antigravity_raw(account_key).get("quota_groups") or []
        try:
            idx = int(window_name.split(":", 1)[1])
            group = groups[idx] if 0 <= idx < len(groups) and isinstance(groups[idx], dict) else {}
        except (ValueError, IndexError):
            group = {}
        all_titles = [str(g.get("display_name") or "") for g in groups if isinstance(g, dict)]
        models = _antigravity_group_models(account, str(group.get("display_name") or ""), all_titles)
        if models:
            return oauth_control.tokens_for_channel_models_snapshot(
                f"oauth:{account_key}", list(models), since,
            )
    return oauth_control.tokens_for_channel_snapshot(f"oauth:{account_key}", since_ts=since)


def refresh_window_snapshots_now() -> bool:
    """由唯一统计调度线程刷新 OAuth quota 窗口与账户周期累计。"""
    ok = True
    for key, account_key, since in _oauth_window_specs(oauth_control.account_entries_snapshot()):
        ok = menu_cache.WINDOW_STATS.refresh_now(
            key,
            lambda target=account_key, start=since, window=str(key[-1]): _load_oauth_window_stats(
                target, start, window,
            ),
        ) and ok
    return ok


def _request_window_snapshots(
    accounts: list[dict], *, subscriber=None, on_ready=None,
    interactive: bool = False,
) -> bool:
    """请求缺失/过期的 quota/账户周期快照，并返回是否均已存在。"""
    ready = True
    for key, account_key, since in _oauth_window_specs(accounts):
        cached = menu_cache.WINDOW_STATS.peek(key)
        if not cached.fresh:
            def loader(
                target=account_key, start=since, window=str(key[-1]),
            ):
                return _load_oauth_window_stats(target, start, window)
            if cached.value is None or cached.restored:
                read = menu_cache.WINDOW_STATS.request(
                    key, loader,
                    subscriber=subscriber,
                    on_ready=on_ready,
                    interactive=interactive,
                )
            else:
                # 普通过期值仍可展示；后台更新即可，不重复编辑当前页面。
                read = menu_cache.WINDOW_STATS.request(key, loader)
        else:
            read = cached
        if read.value is None:
            ready = False
    return ready


def _needs_natural_period(accounts: list[dict]) -> bool:
    for account in accounts:
        row = oauth_control.quota_snapshot(_account_key(account))
        if not _oauth_local_period(account, row=row).get("stats_window"):
            return True
    return False


def _window_snapshots_ready(accounts: list[dict]) -> bool:
    """只判断统计值是否可展示；渲染阶段不能暗中发起查询。"""
    return all(
        menu_cache.WINDOW_STATS.peek(key).value is not None
        for key, _account_key_value, _since in _oauth_window_specs(accounts)
    )


def _list_snapshot_ready() -> bool:
    accounts = oauth_control.account_entries_snapshot()
    if not accounts:
        return True
    if _needs_natural_period(accounts):
        since = _this_month_start_ts()
        if menu_cache.PERIOD_STATS.peek(("period", int(since))).value is None:
            return False
    # 5h/7d、Fable 7d 与账户本期 Token、缓存、TPS、金额仍然全部保留；
    # 未就绪时由页面明确显示加载状态，而不是阻断账户管理。
    return _window_snapshots_ready(accounts)


def _list_stats_need_refresh() -> bool:
    accounts = oauth_control.account_entries_snapshot()
    if not accounts:
        return False
    if _needs_natural_period(accounts):
        since = _this_month_start_ts()
        if not menu_cache.PERIOD_STATS.peek(("period", int(since))).fresh:
            return True
    return any(
        not menu_cache.WINDOW_STATS.peek(key).fresh
        for key, _account_key_value, _since in _oauth_window_specs(accounts)
    )


def _render_cached_list(page: int, filter_key: str) -> tuple[str, dict]:
    since = _this_month_start_ts()
    period = menu_cache.PERIOD_STATS.peek(("period", int(since)))
    accounts = oauth_control.account_entries_snapshot()
    reads = [
        menu_cache.WINDOW_STATS.peek(key)
        for key, _account_key_value, _since in _oauth_window_specs(accounts)
    ]
    if _needs_natural_period(accounts):
        reads.append(period)
    ready = _list_snapshot_ready()
    text, kb = _list_text_and_kb(
        page=page, filter_key=filter_key, month_snapshot=period.value,
        stats_loading=not ready,
    )
    return menu_cache.with_refreshing_notice(text, *reads), kb


def _converge_cached_quota_state() -> None:
    """保留旧列表进入时基于本地配额缓存立即收敛账号状态的行为。"""
    accounts = oauth_control.account_entries_snapshot()
    for account_key in _refreshable_account_keys_for_ui(accounts):
        try:
            oauth_control.evaluate_cached_quota_raw(account_key)
        except Exception as exc:
            safe_diagnostics.report(exc, operation="converge_cached_quota_state")


def _schedule_list_stats(
    chat_id: int, message_id: int, token: int, page: int, filter_key: str, *,
    redraw_if_ready: bool = False,
) -> None:
    accounts = oauth_control.account_entries_snapshot()
    if not accounts:
        return

    def redraw(_value=None, _error=None) -> None:
        if not menu_cache.is_current_view(chat_id, message_id, token):
            return
        text, kb = _render_cached_list(page, filter_key)
        menu_cache.run_if_current(
            chat_id, message_id, token,
            lambda: ui.edit(chat_id, message_id, text, reply_markup=kb),
        )

    if _needs_natural_period(accounts):
        since = _this_month_start_ts()
        period = menu_cache.PERIOD_STATS.peek(("period", int(since)))
        if period.value is None:
            menu_cache.request_period_snapshot(
                since,
                subscriber=(chat_id, message_id, token, "oauth-list-period"),
                on_ready=redraw,
                interactive=True,
            )
        elif not period.fresh:
            menu_cache.request_period_snapshot(
                since,
                subscriber=(chat_id, message_id, token, "oauth-list-period"),
                on_ready=redraw,
                interactive=True,
            )
    _request_window_snapshots(
        accounts,
        subscriber=(chat_id, message_id, token, "oauth-list-windows"),
        on_ready=redraw,
        interactive=True,
    )
    if redraw_if_ready and _list_snapshot_ready():
        redraw()


def show(chat_id: int, message_id: int, cb_id: Optional[str] = None, page: int = 1, filter_key: str = _FILTER_ALL) -> None:
    # 这是本地状态收敛，不查统计库也不访问网络；即使统计快照还在预热，
    # 也不能丢掉旧版进入列表时立即禁用/恢复账号的语义。
    _converge_cached_quota_state()
    if cb_id is not None:
        ui.answer_cb(cb_id)
    token = menu_cache.begin_view(chat_id, message_id)
    rendered_loading = not _list_snapshot_ready()
    text, kb = _render_cached_list(page, filter_key)
    ui.edit(chat_id, message_id, text, reply_markup=kb)
    _schedule_list_stats(
        chat_id, message_id, token, page, filter_key,
        redraw_if_ready=rendered_loading,
    )


def send_new(chat_id: int, page: int = 1, filter_key: str = _FILTER_ALL) -> None:
    _converge_cached_quota_state()
    rendered_loading = not _list_snapshot_ready()
    text, kb = _render_cached_list(page, filter_key)
    response = ui.send(chat_id, text, reply_markup=kb)
    message = response.get("result") if isinstance(response, dict) and response.get("ok") else None
    if (
        isinstance(message, dict) and message.get("message_id")
        and (rendered_loading or _list_stats_need_refresh())
    ):
        message_id = int(message["message_id"])
        token = menu_cache.begin_view(chat_id, message_id)
        _schedule_list_stats(
            chat_id, message_id, token, page, filter_key,
            redraw_if_ready=rendered_loading,
        )


# ─── 账户排序 ─────────────────────────────────────────────────────

def _all_account_keys() -> list[str]:
    return [_account_key(acc) for acc in oauth_control.account_entries_snapshot()]


def _sort_state_data(chat_id: int) -> Optional[dict]:
    st = states.get_state(chat_id)
    if not st or st.get("action") != "oa_sort":
        return None
    return st.get("data") or {}


def _sort_selection_set(data: dict) -> set[int]:
    return {int(x) for x in (data.get("selected") or [])}


def _set_sort_state(chat_id: int, draft: list[str], *, page: int = 1,
                    filter_key: str = _FILTER_ALL,
                    selected: Optional[set[int]] = None) -> None:
    states.set_state(chat_id, "oa_sort", {
        "draft": list(draft),
        "page": max(1, int(page or 1)),
        "filter_key": _normalize_filter(filter_key),
        "selected": sorted(selected or []),
    })


def _sort_item_line(idx: int, account_key: str) -> str:
    acc = oauth_control.account_snapshot(account_key)
    if acc is None:
        return f"{idx}. <code>{ui.escape_html(account_key)}</code> ⚠ 已不存在"
    email = str(acc.get("email") or oauth_control.account_email_snapshot(account_key) or "?")
    prov = oauth_control.provider_of_snapshot(acc)
    tag = _provider_tag(prov)
    status = "enabled" if acc.get("enabled", True) and not acc.get("disabled_reason") else (acc.get("disabled_reason") or "disabled")
    suffix = _openai_workspace_label(acc, force=True) if prov == "openai" else ""
    suffix_text = f" · {suffix}" if suffix else ""
    return (
        f"{idx}. {tag} <code>{ui.escape_html(email)}</code>{suffix_text} "
        f"<code>{ui.escape_html(status)}</code>"
    )


def _sort_text_and_kb(draft: list[str], selected: set[int], page: int, filter_key: str) -> tuple[str, dict]:
    filter_key = _normalize_filter(filter_key)
    lines = [
        "↕ <b>OAuth 账户排序</b>",
        "",
        "当前账户顺序:",
    ]
    if not draft:
        lines.append("<i>当前没有 OAuth 账户。</i>")
    else:
        lines.extend(_sort_item_line(i, ak) for i, ak in enumerate(draft, start=1))
    lines.extend([
        "",
        "调整方式:",
        "先点下方序号勾选账户，再点置顶/置底/上移/下移。",
        "调整完成后记得点保存排序。",
        "返回时保留过滤条件和页码。",
    ])

    rows: list[list[dict]] = []
    for nums in _split_number_rows(len(draft)):
        row = []
        for n in nums:
            label = f"{n} ✅" if n in selected else str(n)
            row.append(ui.btn(label, f"oa:sort_sel:{n}"))
        rows.append(row)
    if draft:
        rows.append([
            ui.btn("🔝 置顶", "oa:sort_mv:top"),
            ui.btn("🔚 置底", "oa:sort_mv:bottom"),
            ui.btn("⬆ 上移", "oa:sort_mv:up"),
            ui.btn("⬇ 下移", "oa:sort_mv:down"),
        ])
    rows.append([ui.btn("还原", "oa:sort_reset"), ui.btn("保存排序", "oa:sort_save")])
    rows.append([
        ui.btn("◀ 返回 OAuth 列表", _page_callback(page, filter_key)),
        ui.btn("取消", "oa:sort_cancel"),
    ])
    return ui.truncate("\n".join(lines)), ui.inline_kb(rows)


def _show_sort(chat_id: int, message_id: int, cb_id: Optional[str] = None) -> None:
    data = _sort_state_data(chat_id)
    if cb_id is not None:
        ui.answer_cb(cb_id)
    if not data:
        show(chat_id, message_id)
        return
    draft = list(data.get("draft") or [])
    page = max(1, int(data.get("page") or 1))
    filter_key = _normalize_filter(data.get("filter_key") or _FILTER_ALL)
    selected = _sort_selection_set(data)
    text, kb = _sort_text_and_kb(draft, selected, page, filter_key)
    ui.edit(chat_id, message_id, text, reply_markup=kb)


def on_sort_start(chat_id: int, message_id: int, cb_id: str,
                  page: int = 1, filter_key: str = _FILTER_ALL) -> None:
    draft = _all_account_keys()
    if not draft:
        ui.answer_cb(cb_id, "当前没有账户")
        return
    _set_sort_state(chat_id, draft, page=page, filter_key=filter_key)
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
    _set_sort_state(
        chat_id, draft,
        page=data.get("page") or 1,
        filter_key=data.get("filter_key") or _FILTER_ALL,
        selected=selected,
    )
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
    _set_sort_state(
        chat_id, new_draft,
        page=data.get("page") or 1,
        filter_key=data.get("filter_key") or _FILTER_ALL,
        selected=new_sel,
    )
    _show_sort(chat_id, message_id, cb_id)


def on_sort_reset(chat_id: int, message_id: int, cb_id: str) -> None:
    data = _sort_state_data(chat_id) or {}
    page = max(1, int(data.get("page") or 1))
    filter_key = _normalize_filter(data.get("filter_key") or _FILTER_ALL)
    _set_sort_state(chat_id, _all_account_keys(), page=page, filter_key=filter_key)
    ui.answer_cb(cb_id, "已还原当前保存顺序")
    _show_sort(chat_id, message_id)


def _save_account_order(chat_id: int, draft: list[str]) -> None:
    oauth_control.reorder_accounts_preserving_unlisted(
        _management_context(chat_id), draft,
    )


def on_sort_save(chat_id: int, message_id: int, cb_id: str) -> None:
    data = _sort_state_data(chat_id)
    if not data:
        ui.answer_cb(cb_id, "会话已失效")
        show(chat_id, message_id)
        return
    draft = list(data.get("draft") or [])
    page = max(1, int(data.get("page") or 1))
    filter_key = _normalize_filter(data.get("filter_key") or _FILTER_ALL)
    _save_account_order(chat_id, draft)
    states.pop_state(chat_id)
    ui.answer_cb(cb_id, "已保存")
    ui.edit(
        chat_id, message_id,
        "✅ 已保存 OAuth 账户排序。",
        reply_markup=ui.inline_kb([
            [ui.btn("继续排序", f"oa:sort:{page}:{filter_key}"), ui.btn("返回 OAuth 列表", _page_callback(page, filter_key))],
            [ui.btn("🏠 主菜单", "menu:main")],
        ]),
    )


def on_sort_cancel(chat_id: int, message_id: int, cb_id: str) -> None:
    data = _sort_state_data(chat_id) or {}
    page = max(1, int(data.get("page") or 1))
    filter_key = _normalize_filter(data.get("filter_key") or _FILTER_ALL)
    states.pop_state(chat_id)
    show(chat_id, message_id, cb_id, page=page, filter_key=filter_key)


# ─── 账户详情 ─────────────────────────────────────────────────────

def _format_month_stats_block(account_key: str, *,
                              month_snapshot: dict | None = None,
                              by_model: list[dict] | None = None,
                              stats_loading: bool = False) -> str:
    """账户周期使用统计：总体与按模型明细必须使用同一个起点。"""
    account = oauth_control.account_snapshot(account_key) or account_key
    row = oauth_control.quota_snapshot(account_key)
    local_period = _oauth_local_period(account, row=row)
    since_ts = float(local_period["since"])
    if month_snapshot is None and not local_period.get("stats_window"):
        month_snapshot = menu_cache.PERIOD_STATS.peek(
            ("period", int(since_ts))
        ).value
    overall = _account_period_stats(
        account_key, local_period, month_snapshot=month_snapshot,
    )
    if not _has_local_usage_or_billing(overall):
        if stats_loading and overall is None:
            return (
                f"\n<b>⚡ {local_period['detail_title']}</b>\n"
                "<i>统计初始化中，账户管理功能可正常使用。</i>"
            )
        if oauth_control.provider_of_snapshot(account_key) == "antigravity":
            return f"\n<b>⚡ {local_period['detail_title']}</b>\n<i>暂无本地请求</i>"
        return ""
    is_cursor = oauth_control.provider_of_snapshot(account_key) == "cursor"
    model_loading = False
    if by_model is None:
        cached_models = menu_cache.DETAIL_STATS.peek(
            ("oauth-model", account_key, int(since_ts))
        )
        by_model = cached_models.value or []
        model_loading = cached_models.value is None

    total = overall["total"]
    succ = overall["success_count"]
    err = overall["error_count"]
    inp_prompt = ui.prompt_total(overall["input"], overall["cache_creation"], overall["cache_read"])
    out_tok = overall["output"]
    token_line = f"↑ {ui.fmt_tokens(inp_prompt)} · ↓ {ui.fmt_tokens(out_tok)}"
    if (overall.get("cache_read") or 0) > 0:
        token_line += f" · {ui.fmt_cache_phrase(overall['cache_read'], inp_prompt)}"

    lines = [
        "",
        f"<b>⚡ {local_period['detail_title']}</b>",
        f"总体: {total} 次 · ✅ {succ} · ❌ {err}",
        token_line,
        f"平均 {ui.fmt_tps(overall.get('avg_tps'))} · "
        f"峰值 {ui.fmt_tps(overall.get('max_tps'))} · "
        f"最低 {ui.fmt_tps(overall.get('min_tps'))}",
        (
            f"累计金额：{_format_cursor_local_cost(overall)}"
            if is_cursor else f"累计金额：{ui.fmt_cost(overall)}"
        ),
    ]
    if not is_cursor:
        projection = _weekly_quota_projection(account_key)
        if projection is not None:
            proj_line = f"周额度预测：{ui.fmt_tokens(projection['tokens'])}"
            if projection.get("cost_text"):
                proj_line += f" · {projection['cost_text']}"
            lines.append(proj_line)
    if model_loading:
        lines.append("")
        lines.append("按模型: <i>统计初始化中</i>")
    elif by_model:
        lines.append("")
        lines.append("按模型: Top 3")
        for ms in by_model[:3]:
            model = ui.escape_html(model_names.for_channel(f"oauth:{account_key}", ms.get("final_model") or "?"))
            m_prompt = ui.prompt_total(ms["input"], ms["cache_creation"], ms["cache_read"])
            model_line = (
                f"    {ms['total']} 次 · ✅ {ms['success_count']} · ❌ {ms['error_count']}"
                f" · ↑ {ui.fmt_tokens(m_prompt)} · ↓ {ui.fmt_tokens(ms['output'])}"
            )
            if (ms.get("cache_read") or 0) > 0:
                model_line += f" · {ui.fmt_cache_phrase(ms['cache_read'], m_prompt)}"
            lines.append(f"  • <code>{model}</code>")
            lines.append(model_line)
            if ms.get("avg_tps") is not None:
                lines.append(
                    f"    ⚡ 平均 {ui.fmt_tps(ms.get('avg_tps'))} · "
                    f"峰值 {ui.fmt_tps(ms.get('max_tps'))} · "
                    f"最低 {ui.fmt_tps(ms.get('min_tps'))}"
                )
            lines.append(
                f"    累计金额：{_format_cursor_local_cost(ms, model_row=True)}"
                if is_cursor else f"    累计金额：{ui.fmt_cost(ms)}"
            )
        if len(by_model) > 3:
            lines.append(f"  <i>… 其余 {len(by_model) - 3} 个模型未展开</i>")
    return "\n".join(lines)


def _detail_text_and_kb(account_key: str, page: int = 1, filter_key: str = _FILTER_ALL,
                        *, refresh_quota: bool = False,
                        actor_chat_id: int | None = None,
                        reset_credit_count_override: int | None = None,
                        month_snapshot: dict | None = None,
                        model_stats: list[dict] | None = None,
                        stats_loading: bool | None = None,
                        workbuddy_package_page: int = 1) -> tuple[Optional[str], Optional[dict]]:
    acc = oauth_control.account_snapshot(account_key)
    if acc is None:
        return None, None
    if stats_loading is None:
        # 显式空快照是“已知无调用”；只有完全没有快照时才是未知。
        stats_loading = (
            month_snapshot is None
            and not _oauth_detail_stats_ready(account_key)
        )
    if reset_credit_count_override is None:
        contextual = getattr(_DETAIL_RENDER_CONTEXT, "reset_credit", None)
        if contextual is not None and contextual[0] == account_key:
            reset_credit_count_override = contextual[1]
    email = _account_display(acc)

    if refresh_quota and _should_refresh_account_for_ui(acc):
        try:
            oauth_control.evaluate_cached_quota_raw(account_key)
        except Exception as exc:
            safe_diagnostics.report(exc, operation="detail_text_and_kb")
        acc = oauth_control.account_snapshot(account_key) or acc
        if _should_refresh_account_for_ui(acc):
            if actor_chat_id is None:
                raise ValueError("actor_chat_id is required when quota refresh is enabled")
            _schedule_oauth_cache_refresh_for_ui(
                account_key, chat_id=actor_chat_id,
            )
    if oauth_control.provider_of_snapshot(acc) == "openai":
        _schedule_openai_metadata_for_ui(account_key)
        acc = oauth_control.account_snapshot(account_key) or acc

    icon = _status_icon(acc)
    reason = acc.get("disabled_reason") or "—"
    reason = quota_errors.ACCOUNT_BLOCK_LABELS.get(reason, reason)
    prov = oauth_control.provider_of_snapshot(acc)
    quota_row = oauth_control.quota_snapshot(account_key)
    reset_credit_cached_count = _openai_reset_credit_count_from_row(quota_row) if prov == "openai" else None
    reset_credit_effective_count = (
        reset_credit_count_override
        if reset_credit_count_override is not None else reset_credit_cached_count
    )
    reset_credit_details = _openai_reset_credit_details_from_row(quota_row) if prov == "openai" else None
    provider_line = ""
    if prov == "zhipu":
        provider_line = zhipu_menu.provider_line(acc, detail=True) + "\n"
    elif prov == "workbuddy":
        provider_line = workbuddy_menu.provider_line(acc, detail=True) + "\n"
    elif prov == "qoder":
        provider_line = qoder_menu.provider_line(acc, detail=True) + "\n"
    elif prov == "openai":
        plan = openai_plan_label(acc.get("plan_type")) or "?"
        workspace = _openai_workspace_label(acc, force=True)
        ws_suffix = f"（{ui.escape_html(workspace)}）" if workspace and _openai_same_email_count(acc) > 1 else ""
        provider_line = f"🏷️ 套餐: <code>{ui.escape_html(plan)}{ws_suffix}</code>\n"
        detail_count = _openai_reset_credit_count_from_details(reset_credit_details)
        if reset_credit_effective_count is not None:
            reset_label = f"{reset_credit_effective_count} 次"
        elif detail_count is not None:
            reset_label = f"{detail_count} 次"
        else:
            reset_label = _openai_reset_credit_label_from_row(quota_row, show_zero=True)
        provider_line += f"♻️ 官方重置次数: <code>{ui.escape_html(reset_label)}</code>\n"
        sub_exp = acc.get("subscription_expires_at") or ""
        if sub_exp:
            provider_line += f"📅 到期: <code>{_fmt_time_full(sub_exp)}</code>\n"
    elif prov == "claude":
        cl_label = oauth_control.claude_plan_label(acc)
        provider_line = f"🏷️ 套餐: <code>{ui.escape_html(cl_label or '?')}</code>\n"
        sub_status = acc.get("subscription_status") or ""
        billing = acc.get("billing_type") or ""
        sub_created = acc.get("subscription_created_at") or ""
        if sub_status or billing:
            sub_parts = [s for s in (sub_status, billing) if s]
            provider_line += f"📋 订阅: <code>{ui.escape_html(' · '.join(sub_parts))}</code>\n"
        if sub_created:
            provider_line += f"📅 开始: <code>{_format_bjt(sub_created)}</code>\n"
    elif prov == "xai":
        provider_line = _format_xai_provider_line(account_key, detail=True)
    elif prov == "antigravity":
        project_id = str(acc.get("project_id") or acc.get("projectId") or "").strip()
        text_n, image_n = _antigravity_catalog_counts(acc)
        catalog = f"{text_n} 个文本"
        if image_n:
            catalog += f" · {image_n} 个出图"
        plan = antigravity_provider.credits_tier_label(_antigravity_raw(account_key)) or "?"
        provider_line = (
            f"🏷️ 套餐: <code>{ui.escape_html(plan)}</code>\n"
            f"🏷️ Project: <code>{ui.escape_html(project_id or '?')}</code>\n"
            f"🧬 模型目录: <code>{catalog}</code>\n"
        )
    elif prov == "cursor":
        profile_name = str(acc.get("cursor_profile_name") or "").strip()
        cursor_model_ids = {
            str(item.get("id") or "") for item in _cursor_model_records(acc)
        }
        if not cursor_model_ids:
            cursor_model_ids = {
                str(model) for model in acc.get("models") or [] if str(model)
            }
        cursor_disabled = oauth_control.cursor_disabled_models_snapshot(acc) & cursor_model_ids
        cursor_available = max(0, len(cursor_model_ids) - len(cursor_disabled))
        disabled_suffix = f" · 禁用 {len(cursor_disabled)}" if cursor_disabled else ""
        provider_line = (
            (f"👤 姓名: <code>{ui.escape_html(profile_name)}</code>\n" if profile_name else "")
            + f"🏷️ 套餐: <code>{ui.escape_html(str(acc.get('plan_type') or 'Cursor'))}</code>\n"
            f"🧬 模型目录: <code>{cursor_available} 个已启用模型{disabled_suffix}</code>\n"
            f"📚 元数据: <code>Cursor AvailableModels（账号专属）</code>\n"
        )
    else:
        provider_line = ""
    max_cc = int(acc.get("maxConcurrent", 0) or 0)
    max_cc_label = str(max_cc) if max_cc > 0 else "默认"
    prov_icon = _provider_tag(prov)
    usage_text = (
        workbuddy_menu.usage_block(account_key, detail=True, package_page=workbuddy_package_page)
        if prov == "workbuddy" else
        _format_usage_block(account_key, month_snapshot=month_snapshot, stats_loading=stats_loading)
    )
    credential_text = (
        zhipu_menu.credential_lines(acc) if prov == "zhipu" else
        f"⏳ Token: <code>{_fmt_time_full(acc.get('expired'))}</code>\n"
        f"🔄 刷新: <code>{_format_bjt(acc.get('last_refresh'))}</code>\n"
    )
    restriction = _account_restriction(acc)
    acct_pause = None if restriction else _account_pause(acc)
    status_label = (reason if acc.get("disabled_reason") or not acc.get("enabled", True)
                    else "渠道开关已关闭" if prov == "antigravity" and not _antigravity_oauth_channel_enabled()
                    else "供应商限制" if restriction else "暂停中" if acct_pause else "enabled")
    text = (
        f"{icon} <b>{ui.escape_html(email)}</b> {prov_icon}\n\n"
        f"状态: <code>{ui.escape_html(status_label)}</code>\n"
        f"{provider_line}"
        f"⚡ 并发上限: <code>{max_cc_label}</code>\n"
        f"{credential_text}"
        + (f"\n<b>📊 使用量</b>\n{usage_text}" if usage_text else "")
    )
    reset_cards_block = (
        _format_reset_credit_cards_block(
            reset_credit_details,
            cached_count=reset_credit_effective_count,
            available_count_override=reset_credit_effective_count,
        ) if prov == "openai" else ""
    )
    if reset_cards_block:
        text += "\n\n" + reset_cards_block
    if prov == "claude":
        from . import claude_reset_menu
        text += "\n\n" + claude_reset_menu.cached_block(quota_row)

    month_block = _format_month_stats_block(
        account_key, month_snapshot=month_snapshot, by_model=model_stats,
        stats_loading=stats_loading,
    )
    if month_block:
        text += "\n" + month_block

    short = ui.register_code(account_key)
    enabled = acc.get("enabled", True) and not acc.get("disabled_reason")
    toggle_label = "⏸ 停用账户" if enabled else "▶️ 启用账户"

    # 显示当前模型的冷却状态
    ck = f"oauth:{account_key}"
    cd_models = [e for e in oauth_control.cooldown_entries_snapshot() if e["channel_key"] == ck]
    if restriction:
        remaining = max(0, (restriction["cooldown_until"] - int(time.time() * 1000)) // 1000)
        text += (f"\n\n<b>⛔ 供应商限制账户（11140）</b>\n"
                 f"全部模型暂停，本地退避剩 {remaining}s（不是官方解封时间）。\n"
                 "请在官方客户端提交反馈申诉；确认解除后可点击下方按钮清除本地暂停。")
        cd_models = [e for e in cd_models if e.get("model") != ACCOUNT_SCOPE]
    elif acct_pause:
        label = ui.escape_html(_format_account_pause_label(acc, acct_pause))
        until_ms = acct_pause.get("cooldown_until")
        until_str = _format_ms_bjt(until_ms)
        remaining = max(0, (until_ms - int(time.time() * 1000)) // 1000) if until_ms and until_ms > 0 else 0
        timing = f"预计 {until_str} 恢复（剩 {remaining}s）" if until_str else f"剩 {remaining}s"
        text += f"\n\n<b>⏸ {label}</b>\n全部模型暂停，{timing}，到期后自动恢复。"
        msg = str(acct_pause.get("last_error_message") or "").strip()
        if msg:
            text += f"\n原因：<code>{ui.escape_html(msg[:220])}</code>"
        cd_models = [e for e in cd_models if e.get("model") != ACCOUNT_SCOPE]
    cd_models, quota_groups = _split_cursor_quota_pauses(acc, cd_models)
    quota_block = _format_cursor_quota_pauses(quota_groups)
    if quota_block:
        text += "\n\n" + quota_block
    if cd_models:
        text += "\n\n<b>⚠ 冷却中的模型：</b>\n"
        now_ms = int(__import__('time').time() * 1000)
        for e in cd_models:
            mdl = ui.escape_html(model_names.for_channel(ck, e["model"]))
            cu = e.get("cooldown_until")
            if cu == -1:
                text += f"  🔴 <code>{mdl}</code> — 永久冻结"
            else:
                rem = max(0, (cu - now_ms) // 1000)
                text += f"  🟠 <code>{mdl}</code> — 剩 {rem}s"
            text += f" (累计失败 {e['error_count']} 次)\n"

    payload = _callback_payload(short, page, filter_key)
    if prov == "zhipu" and acc.get("credential_mode") != "oauth":
        credential_buttons = [ui.btn("🔄 刷新连接", f"oa:zh:refresh:{short}")]
    elif oauth_control.account_authentication_failed(acc):
        credential_buttons = [ui.btn("🔐 重新登录", f"oa:relogin:{payload}")]
    elif prov == "zhipu":
        credential_buttons = [ui.btn("🔄 更新凭据", f"oa:zh:refresh:{short}")]
    else:
        credential_buttons = [ui.btn("🔄 刷新 Token", f"oa:refresh_token:{payload}")]
    if prov != "workbuddy" or workbuddy_menu.supports_credit_ui(acc):
        credential_buttons.append(ui.btn("📊 刷新额度", f"oa:refresh_usage:{payload}"))
    rows = [credential_buttons] if credential_buttons else []
    # All OAuth providers enter the same source-filtered model center.  The
    # source identity crossing this boundary is the public accountId, never the
    # legacy private account key carried by old ``oam:`` callbacks.
    from . import model_center_menu
    public_account_id = oauth_control.account_id_from_entry(acc)
    manage_models_cb = model_center_menu.source_callback(
        int(actor_chat_id or 0),
        source_type="oauth",
        source_id=public_account_id,
        origin=f"oa:view:{payload}",
    )
    rows += [
        [ui.provider_button("管理模型", manage_models_cb, prov),
         ui.btn("🚦 并发上限", f"oa:emax:{payload}")],
        [ui.btn("▶️ 限制已解除，清除暂停" if restriction else "▶️ 清除账号暂停" if acct_pause else "🧹 清模型故障", f"oa:clear_errors:{payload}"),
         ui.btn("🔗 清亲和绑定", f"oa:clear_affinity:{payload}")],
        [ui.btn(toggle_label, f"oa:toggle:{payload}"),
         ui.btn("🗑 删除账户", f"oa:delete_ask:{payload}")],
    ]
    if prov == "zhipu":
        account_actions = [ui.btn("✏️ 账户名称", f"oa:zh:name:{short}")]
        if acc.get("credential_mode") == "oauth":
            account_actions.append(ui.btn("♻️ 官方重置卡", f"oa:zh:reset:{short}"))
        rows.append(account_actions)
        if acc.get("credential_mode") == "oauth":
            if not (acc.get("model_key") or acc.get("project_key_id")):
                rows.append([ui.btn("🔄 重试初始化", f"oa:zh:initialize:{short}"),
                             ui.btn("选择团队/项目", f"oa:zh:projects:{short}")])
            else:
                rows.append([ui.btn("切换项目/团队", f"oa:zh:projects:{short}")])

    if prov == "workbuddy":
        nav = (short, max(1, int(page or 1)), filter_key)
        rows.extend(workbuddy_menu.package_page_buttons(account_key, nav, workbuddy_package_page))
        if workbuddy_menu.supports_credit_ui(acc):
            rows.append([ui.btn("🎁 签到/领额度", workbuddy_menu._cb("activity", nav))])
    if prov == "qoder" and not oauth_control.account_authentication_failed(acc):
        rows.extend(qoder_menu.detail_buttons(acc, short, max(1, int(page or 1)), filter_key))
    if prov == "claude":
        rows.append([ui.btn("♻️ 官方额度重置/状态", f"oa:claude_reset_ask:{payload}")])
    if prov == "openai":
        credit_mark = "✅" if acc.get("allowCredits") is True else "⬜"
        rows.append([ui.btn("♻️ 重置额度", f"oa:reset_quota_ask:{payload}"),
                     ui.btn(f"{credit_mark} 允许使用积分", f"oa:credits:{payload}")])
    elif acc.get("disabled_reason") == "quota":
        # Context-only recovery action; it does not disturb the normal fixed rows.
        rows.append([ui.btn("♻️ 清本地配额禁用", f"oa:reset_quota:{payload}")])
    rows.append([
        ui.btn("🏠 主菜单", "menu:main"),
        ui.btn("◀ 返回列表", _page_callback(max(1, int(page or 1)), filter_key)),
    ])
    return ui.truncate(text), ui.inline_kb(rows)


def _oauth_detail_stats_ready(account_key: str) -> bool:
    account = oauth_control.account_snapshot(account_key)
    if account is None or not _window_snapshots_ready([account]):
        return False
    row = oauth_control.quota_snapshot(account_key)
    local_period = _oauth_local_period(account, row=row)
    natural_snapshot = None
    if not local_period.get("stats_window"):
        natural = menu_cache.PERIOD_STATS.peek(("period", int(_this_month_start_ts())))
        natural_snapshot = natural.value
        if natural_snapshot is None:
            return False
    aggregate = _account_period_stats(
        account_key, local_period, month_snapshot=natural_snapshot,
    )
    if local_period.get("stats_window") and aggregate is None:
        return False
    total_calls = int((aggregate or {}).get("total") or 0)
    if total_calls == 0:
        return True
    since = float(local_period["since"])
    models = menu_cache.DETAIL_STATS.peek(("oauth-model", account_key, int(since))).value
    return models is not None and not (isinstance(models, list) and not models)


def _render_cached_detail(account_key: str, page: int, filter_key: str,
                          *, chat_id: int,
                          refresh_quota: bool = False,
                          stats_loading: bool | None = None,
                          reset_credit_count_override: int | None = None,
                          workbuddy_package_page: int = 1) -> tuple[Optional[str], Optional[dict]]:
    account = oauth_control.account_snapshot(account_key) or account_key
    row = oauth_control.quota_snapshot(account_key)
    local_period = _oauth_local_period(account, row=row)
    since = float(local_period["since"])
    natural = menu_cache.PERIOD_STATS.peek(("period", int(_this_month_start_ts())))
    models = menu_cache.DETAIL_STATS.peek(("oauth-model", account_key, int(since)))
    aggregate = _account_period_stats(
        account_key, local_period, month_snapshot=natural.value,
    )
    if stats_loading is None:
        stats_loading = not _oauth_detail_stats_ready(account_key)
    return _detail_text_and_kb(
        account_key, page=page, filter_key=filter_key,
        refresh_quota=refresh_quota, actor_chat_id=chat_id,
        reset_credit_count_override=reset_credit_count_override,
        month_snapshot=natural.value,
        model_stats=models.value,
        stats_loading=stats_loading,
        workbuddy_package_page=workbuddy_package_page,
    )


def _queue_oauth_detail_stats(
    account_key: str, *, subscriber=None, on_ready=None,
    interactive: bool = False,
) -> bool:
    """把账户周期总体/按模型统计排入中央队列；返回快照是否完整。"""
    account = oauth_control.account_snapshot(account_key)
    if account is None:
        return False
    row = oauth_control.quota_snapshot(account_key)
    local_period = _oauth_local_period(account, row=row)
    since = float(local_period["since"])

    request_kwargs = {}
    if on_ready is not None:
        request_kwargs = {
            "subscriber": subscriber,
            "on_ready": on_ready,
            "interactive": interactive,
        }
    ready = _request_window_snapshots([account], **request_kwargs)
    natural_snapshot = None
    if not local_period.get("stats_window"):
        natural_since = _this_month_start_ts()
        natural_key = ("period", int(natural_since))
        natural = menu_cache.PERIOD_STATS.peek(natural_key)
        natural_snapshot = natural.value
        if natural_snapshot is None:
            ready = False
            menu_cache.request_period_snapshot(
                natural_since,
                subscriber=subscriber,
                on_ready=on_ready,
                interactive=interactive,
            )
    channel_stats = _account_period_stats(
        account_key, local_period, month_snapshot=natural_snapshot,
    )
    # A shared natural-month snapshot with no channel row is a complete empty
    # result. Dedicated per-account windows, however, must materialize a dict.
    aggregate_ready = (
        channel_stats is not None
        if local_period.get("stats_window")
        else natural_snapshot is not None
    )
    if not aggregate_ready:
        ready = False
    total_calls = int((channel_stats or {}).get("total") or 0)

    model_key = ("oauth-model", account_key, int(since))
    model = menu_cache.DETAIL_STATS.peek(model_key)
    if model.value is None and aggregate_ready and total_calls == 0:
        # 只有总体快照已明确证明本期无调用时，空模型列表才是完整结果。
        # 冷启动时 aggregate 尚未就绪，绝不能用 [] 污染五分钟模型缓存。
        menu_cache.DETAIL_STATS.store(model_key, [])
        model = menu_cache.DETAIL_STATS.peek(model_key)

    invalid_empty = (
        total_calls > 0
        and isinstance(model.value, list)
        and not model.value
    )
    if model.value is None or invalid_empty:
        ready = False
    def model_loader(start=since):
        return oauth_control.channel_model_stats_snapshot(
            f"oauth:{account_key}", since_ts=start,
        )
    if invalid_empty or (model.value is None and aggregate_ready and total_calls > 0):
        menu_cache.DETAIL_STATS.request(
            model_key, model_loader,
            # 修复旧进程/早点击留下的新鲜空缓存；有总体调用时 [] 不可能是完整模型结果。
            force=invalid_empty,
            subscriber=subscriber,
            on_ready=on_ready,
            interactive=interactive,
        )
    elif model.value is not None and not model.fresh:
        menu_cache.DETAIL_STATS.request(model_key, model_loader)
    return ready


def _schedule_oauth_detail_stats(
    chat_id: int, message_id: int, token: int, account_key: str,
    page: int, filter_key: str, *, redraw_if_ready: bool = False,
    prefix: str = "", reset_credit_count_override: int | None = None,
    workbuddy_package_page: int = 1,
) -> None:
    def redraw(_value=None, error=None) -> None:
        if not menu_cache.is_current_view(chat_id, message_id, token):
            return
        ready = False
        if error is None:
            _queue_oauth_detail_stats(
                account_key,
                subscriber=(chat_id, message_id, token, "oauth-detail"),
                on_ready=redraw,
                interactive=True,
            )
            ready = _oauth_detail_stats_ready(account_key)
        text, kb = _render_cached_detail(
            account_key, page, filter_key, chat_id=chat_id,
            refresh_quota=False, stats_loading=not ready,
            reset_credit_count_override=reset_credit_count_override,
            workbuddy_package_page=workbuddy_package_page,
        )
        if text is not None:
            menu_cache.run_if_current(
                chat_id, message_id, token,
                lambda: ui.edit(
                    chat_id, message_id, prefix + text, reply_markup=kb,
                ),
            )

    _queue_oauth_detail_stats(
        account_key,
        subscriber=(chat_id, message_id, token, "oauth-detail"),
        on_ready=redraw,
        interactive=True,
    )
    if redraw_if_ready and _oauth_detail_stats_ready(account_key):
        redraw()


def _edit_cached_detail(
    chat_id: int, message_id: int, account_key: str,
    page: int = 1, filter_key: str = _FILTER_ALL, *,
    prefix: str = "", refresh_quota: bool = False,
    reset_credit_count_override: int | None = None,
    workbuddy_package_page: int = 1, start_view: bool = False,
) -> bool:
    """重绘详情；只有导航或冷统计才接管页面令牌和订阅。"""
    if oauth_control.account_snapshot(account_key) is None:
        return False
    cache_loading = not _oauth_detail_stats_ready(account_key)
    if reset_credit_count_override is None:
        text, kb = _render_cached_detail(
            account_key, page, filter_key, chat_id=chat_id,
            refresh_quota=refresh_quota,
            workbuddy_package_page=workbuddy_package_page,
        )
    else:
        previous = getattr(_DETAIL_RENDER_CONTEXT, "reset_credit", None)
        _DETAIL_RENDER_CONTEXT.reset_credit = (
            account_key, reset_credit_count_override,
        )
        try:
            text, kb = _render_cached_detail(
                account_key, page, filter_key, chat_id=chat_id,
                refresh_quota=refresh_quota,
                reset_credit_count_override=reset_credit_count_override,
                workbuddy_package_page=workbuddy_package_page,
            )
        finally:
            if previous is None:
                delattr(_DETAIL_RENDER_CONTEXT, "reset_credit")
            else:
                _DETAIL_RENDER_CONTEXT.reset_credit = previous
    if text is None:
        return False
    rendered_loading = cache_loading and "统计初始化中" in text
    token = None
    if start_view or rendered_loading:
        token = menu_cache.current_view_token(chat_id, message_id)
        if token is None:
            token = menu_cache.begin_view(chat_id, message_id)
    ui.edit(chat_id, message_id, prefix + text, reply_markup=kb)
    if token is not None:
        _schedule_oauth_detail_stats(
            chat_id, message_id, token, account_key, page, filter_key,
            redraw_if_ready=rendered_loading, prefix=prefix,
            reset_credit_count_override=reset_credit_count_override,
            workbuddy_package_page=workbuddy_package_page,
        )
    return True


def open_detail(chat_id: int, message_id: int, account_key: str,
                page: int = 1, filter_key: str = _FILTER_ALL) -> bool:
    """把指定消息替换为账户详情页（通知等外部入口复用）。"""
    return _edit_cached_detail(
        chat_id, message_id, account_key, page, filter_key, refresh_quota=False,
        start_view=True,
    )


def on_view(chat_id: int, message_id: int, cb_id: str, short: str, page: int = 1, filter_key: str = _FILTER_ALL) -> None:
    ak = _account_key_from_short(short)
    if ak is None or oauth_control.account_snapshot(ak) is None:
        ui.answer_cb(cb_id, "账户已不存在，请返回重试")
        return
    ui.answer_cb(cb_id)
    open_detail(chat_id, message_id, ak, page, filter_key)


# ─── 刷新 Token ──────────────────────────────────────────────────

def on_refresh_token(chat_id: int, message_id: int, cb_id: str, short: str, page: int = 1, filter_key: str = _FILTER_ALL) -> None:
    ak = _account_key_from_short(short)
    if ak is None:
        ui.answer_cb(cb_id, "短码已失效")
        return
    account = oauth_control.account_snapshot(ak)
    if account is None:
        ui.answer_cb(cb_id, "账户已不存在")
        return
    provider = oauth_control.provider_of_snapshot(account)
    if provider == "zhipu":
        return zhipu_menu.handle_callback(chat_id, message_id, cb_id, f"oa:zh:refresh:{short}")
    if oauth_control.account_authentication_failed(account):
        return on_relogin(chat_id, message_id, cb_id, short, page, filter_key)
    ui.answer_cb(cb_id, "刷新中...")

    if provider == "workbuddy" and not oauth_control.workbuddy_refresh_enabled_snapshot():
        _edit_cached_detail(
            chat_id, message_id, ak, page, filter_key,
            prefix="🛡 保护模式已阻止刷新 Token，未发出刷新请求。\n\n",
            refresh_quota=False,
        )
        return
    result = _run_sync(oauth_control.force_refresh_raw(ak))
    if isinstance(result, Exception):
        feedback = _oauth_error_html(result, provider=provider, operation="refresh_token")
        if not _edit_cached_detail(
            chat_id, message_id, ak, page, filter_key,
            prefix=feedback + "\n\n", refresh_quota=False,
        ):
            ui.send(chat_id, feedback)
        return

    email = _account_email(ak)
    usage_result = _fetch_and_save_usage_sync(
        ak, chat_id=chat_id, email=email,
    )
    if isinstance(usage_result, Exception):
        print(f"[oauth_menu] usage fetch after token refresh failed for {ak}: {usage_result}")

    model_sync_note = ""
    if provider == "cursor":
        sync_result = _run_sync(oauth_control.refresh_cursor_models_raw(
            ak, force=True, min_interval_seconds=0, timeout_s=30.0,
        ))
        if isinstance(sync_result, dict) and sync_result.get("action") == "updated":
            model_sync_note = f" · 模型 {int(sync_result.get('models') or 0)} 个"
        elif isinstance(sync_result, dict) and sync_result.get("action") == "profile_updated":
            model_sync_note = " · 账号资料已同步（模型保留原目录）"
        elif isinstance(sync_result, (dict, Exception)):
            model_sync_note = " · 模型同步失败（保留原目录）"

    _edit_cached_detail(
        chat_id, message_id, ak, page, filter_key,
        prefix=f"✅ Token 已刷新{model_sync_note}\n\n",
        refresh_quota=True,
    )


# ─── 刷新用量 / 重置卡 ─────────────────────────────────────────────

def on_refresh_usage(chat_id: int, message_id: int, cb_id: str, short: str, page: int = 1, filter_key: str = _FILTER_ALL) -> None:
    ak = _account_key_from_short(short)
    if ak is None:
        ui.answer_cb(cb_id, "短码已失效")
        return
    email = _account_email(ak)
    provider = oauth_control.provider_of_snapshot(ak)
    if provider == "zhipu":
        ui.answer_cb(cb_id, "查询中…")
        zhipu_menu.refresh_usage(chat_id, message_id, ak, page, filter_key)
        return
    if provider == "workbuddy":
        if not workbuddy_menu.supports_credit_ui(oauth_control.account_snapshot(ak) or {}):
            on_view(chat_id, message_id, cb_id, short, page, filter_key)
            return
        ui.answer_cb(cb_id, "查询中…")
        render_state = {"loading": False}

        def render_query(feedback):
            render_state["loading"] = not _oauth_detail_stats_ready(ak)
            text, kb = _render_cached_detail(
                ak, page, filter_key, chat_id=chat_id, refresh_quota=False,
                stats_loading=render_state["loading"],
            )
            return (feedback + "\n\n" + text if text else None), kb

        def resubscribe(feedback):
            if oauth_control.account_snapshot(ak) is None:
                return
            token = menu_cache.current_view_token(chat_id, message_id)
            if token is None:
                token = menu_cache.begin_view(chat_id, message_id)
            _schedule_oauth_detail_stats(
                chat_id, message_id, token, ak, page, filter_key,
                redraw_if_ready=render_state["loading"],
                prefix=feedback + "\n\n",
            )

        workbuddy_menu.start_status_query(
            chat_id, message_id, ak, render_query, control=oauth_control,
            after_render=resubscribe,
        )
        return
    if provider == "openai":
        ui.answer_cb(cb_id, "拉取 OpenAI 用量/重置卡...")
    elif provider == "xai":
        ui.answer_cb(cb_id, "拉取 Grok 官方账单...")
    elif provider == "cursor":
        ui.answer_cb(cb_id, "拉取 Cursor 额度和模型目录...")
    elif provider == "antigravity":
        ui.answer_cb(cb_id, "拉取 Antigravity quota summary / Credits...")
    else:
        ui.answer_cb(cb_id, "拉取中...")

    refresh_result = _fetch_and_save_usage_result_sync(
        ak, chat_id=chat_id, email=email,
    )
    if refresh_result.get("error") is not None:
        err = refresh_result["error"]
        feedback = _oauth_error_html(err, provider=provider, operation="fetch_usage")
        if provider == "openai":
            prefix = feedback + "\n\n⚠️ 用量刷新失败"
            if oauth_control.quota_snapshot(ak):
                prefix += "，保留上次数据"
            if _edit_cached_detail(
                chat_id, message_id, ak, page, filter_key,
                prefix=prefix + "\n\n", refresh_quota=False,
            ):
                return
        ui.send(chat_id, feedback)
        return
    usage_result = refresh_result.get("usage")
    if not isinstance(usage_result, dict):
        ui.send(chat_id, "❌ 用量刷新失败：上游未返回有效数据")
        return
    quota_action = refresh_result.get("quota_action")
    metadata_action = None
    if provider == "openai":
        metadata_action = _run_sync(oauth_control.ensure_openai_metadata_fresh_raw(
            ak, force=True, min_interval_seconds=0, timeout_s=5.0,
        ))
    elif provider == "cursor":
        metadata_action = _run_sync(oauth_control.refresh_cursor_models_raw(
            ak, force=True, min_interval_seconds=0, timeout_s=30.0,
        ))

    if provider == "openai":
        head = "✅ 已更新用量（wham/usage）"
        reset_credit_count = _openai_reset_credit_count_from_usage(usage_result)
        if reset_credit_count is not None:
            head += f"\n♻️ 重置次数: <code>{reset_credit_count}</code>"
        if refresh_result.get("reset_credit_error") is not None:
            head += "\n⚠️ 重置次数刷新失败，已更新用量；稍后可再点「刷新用量/重置卡」。"
        if isinstance(metadata_action, dict) and metadata_action.get("action") == "updated":
            fields = metadata_action.get("fields") or {}
            if fields.get("plan_type"):
                head += f"\n🏷 套餐信息已刷新: <code>{ui.escape_html(openai_plan_label(fields.get('plan_type')))}</code>"
        if quota_action and quota_action.get("action") in ("disabled", "wham_limit_disabled"):
            hit = " / ".join(quota_action.get("hit_windows") or []) or "?"
            head += f"\n🔒 已自动标记为配额禁用（超限: <code>{ui.escape_html(hit)}</code>）"
        elif quota_action and quota_action.get("action") in ("still_over_quota", "wham_limit_keep_disabled"):
            hit = " / ".join(quota_action.get("hit_windows") or []) or "?"
            head += f"\n⚠ 仍处于配额禁用（超限: <code>{ui.escape_html(hit)}</code>）"
        elif quota_action and quota_action.get("action") == "resumed":
            head += "\n♻ 额度已恢复，已自动解除配额禁用"
        _edit_cached_detail(
            chat_id, message_id, ak, page, filter_key,
            prefix=head + "\n\n", refresh_quota=False,
        )
    elif provider == "cursor":
        head = "✅ 已更新 Cursor 套餐额度"
        if isinstance(metadata_action, dict) and metadata_action.get("action") == "updated":
            head += f"\n🧬 模型目录已同步: <code>{int(metadata_action.get('models') or 0)} 个</code>"
            if metadata_action.get("profile_updated"):
                head += "\n👤 账号邮箱与姓名已同步"
        elif isinstance(metadata_action, dict) and metadata_action.get("action") == "profile_updated":
            head += "\n👤 账号邮箱与姓名已同步"
            head += "\n⚠️ 模型目录本次同步失败，保留原目录"
        elif isinstance(metadata_action, dict) and metadata_action.get("action") in {"error", "timeout", "fetch_empty"}:
            head += "\n⚠️ 额度已更新，但模型目录本次同步失败，保留原目录"
        if quota_action and quota_action.get("action") == "cursor_pool_cooldown":
            head += f"\n⏸ 已按配额暂停 <code>{int(quota_action.get('cooled_models') or 0)}</code> 个模型（含已禁用模型）"
        elif quota_action and quota_action.get("action") == "cursor_pool_recovered":
            head += f"\n♻️ 已恢复 <code>{int(quota_action.get('recovered_models') or 0)}</code> 个模型"
        elif quota_action and quota_action.get("action") == "cursor_quota_unknown":
            head += "\n⚠️ 本次未取得完整分池用量，不据此解除配额暂停"
        _edit_cached_detail(
            chat_id, message_id, ak, page, filter_key,
            prefix=head + "\n\n", refresh_quota=False,
        )
    elif provider == "xai":
        head = "✅ 已更新 Grok 官方账单"
        if quota_action and quota_action.get("action") == "disabled":
            hit = " / ".join(quota_action.get("hit_windows") or []) or "?"
            head += f"\n🔒 已自动标记为配额禁用（超限: <code>{ui.escape_html(hit)}</code>）"
        elif quota_action and quota_action.get("action") == "still_over_quota":
            hit = " / ".join(quota_action.get("hit_windows") or []) or "?"
            head += f"\n⚠ 仍处于配额禁用（超限: <code>{ui.escape_html(hit)}</code>）"
        elif quota_action and quota_action.get("action") == "resumed":
            head += "\n♻ 额度已恢复，已自动解除配额禁用"
        _edit_cached_detail(
            chat_id, message_id, ak, page, filter_key,
            prefix=head + "\n\n", refresh_quota=False,
        )
    elif provider == "antigravity":
        block = usage_result.get("antigravity") if isinstance(usage_result.get("antigravity"), dict) else {}
        summary_ok = bool(block.get("quota_groups")) and not block.get("quota_error")
        credits_ok = bool(block.get("known"))
        quota_error = block.get("quota_error")
        if summary_ok and credits_ok:
            head = "✅ Quota summary 与 Credits 均已更新"
        elif summary_ok:
            head = "✅ Quota summary 已更新"
        elif credits_ok:
            detail = _ag_quota_error_html(quota_error) if quota_error else "quota summary 无有效数据"
            head = f"⚠️ Credits 已更新；Quota summary 失败（{ui.escape_html(detail)}，部分成功）"
        else:
            detail = _ag_quota_error_html(quota_error) if quota_error else "上游未返回有效数据"
            head = f"❌ 未获取到有效 quota 数据（{ui.escape_html(detail)}）"
        if quota_action and quota_action.get("action") == "disabled":
            hit = " / ".join(quota_action.get("hit_windows") or []) or "Credits"
            head += f"\n🔒 已自动标记为配额禁用（超限: <code>{ui.escape_html(hit)}</code>）"
        elif quota_action and quota_action.get("action") == "still_over_quota":
            hit = " / ".join(quota_action.get("hit_windows") or []) or "Credits"
            head += f"\n⚠ 仍处于配额禁用（超限: <code>{ui.escape_html(hit)}</code>）"
        elif quota_action and quota_action.get("action") == "resumed":
            head += "\n♻ 额度已恢复，已自动解除配额禁用"
        _edit_cached_detail(
            chat_id, message_id, ak, page, filter_key,
            prefix=head + "\n\n", refresh_quota=False,
        )
    else:
        _edit_cached_detail(
            chat_id, message_id, ak, page, filter_key, refresh_quota=False,
        )


# ─── Cursor 模型目录 / 单模型 Max Context 默认值 ──────────────────


_CURSOR_MODEL_PAGE_SIZE = 6
_CURSOR_MODEL_REF_SEP = "\x1f"
_CURSOR_DISABLE_ACTION = "oa_cursor_disable"


def _cursor_model_records(acc: dict) -> list[dict]:
    # catalog_records re-derives variant/effort metadata from legacy_slugs so
    # persisted catalogs written by an older parser are corrected immediately.
    records = oauth_control.cursor_catalog_records_snapshot(acc)
    disabled = oauth_control.cursor_disabled_models_snapshot(acc)
    records.sort(key=lambda item: str(item.get("name") or item.get("id") or "").casefold())
    records.sort(key=lambda item: str(item.get("id") or "") in disabled)
    return records


def _cursor_model_ref(account_key: str, model_id: str) -> str:
    return ui.register_code(
        f"{account_key}{_CURSOR_MODEL_REF_SEP}{str(model_id or '').strip()}"
    )


def _resolve_cursor_model_ref(ref: str) -> tuple[str, dict, dict] | None:
    wanted = str(ref or "")
    raw = ui.resolve_code(wanted) or ""
    if _CURSOR_MODEL_REF_SEP not in raw:
        # Model detail buttons from an older process still carry a deterministic
        # hash. Rebuild the reverse mapping from the live Cursor catalogs.
        for account in oauth_control.account_entries_snapshot():
            if oauth_control.provider_of_snapshot(account) != "cursor":
                continue
            account_key = oauth_control.account_id_from_entry(account)
            for item in _cursor_model_records(account):
                model_id = str(item.get("id") or "")
                if _cursor_model_ref(account_key, model_id) == wanted:
                    raw = f"{account_key}{_CURSOR_MODEL_REF_SEP}{model_id}"
                    break
            if _CURSOR_MODEL_REF_SEP in raw:
                break
    if _CURSOR_MODEL_REF_SEP not in raw:
        return None
    account_key, model_id = raw.split(_CURSOR_MODEL_REF_SEP, 1)
    account_key = _resolve_to_account_key(account_key) or ""
    acc = oauth_control.account_snapshot(account_key) if account_key else None
    if acc is None or oauth_control.provider_of_snapshot(acc) != "cursor":
        return None
    record = next((
        item for item in _cursor_model_records(acc)
        if str(item.get("id") or "") == model_id
    ), None)
    return (account_key, acc, record) if record is not None else None


def _cursor_model_page_payload(payload: str) -> tuple[str, int]:
    short, _, page_s = str(payload or "").partition(":")
    try:
        page = max(1, int(page_s or 1))
    except ValueError:
        page = 1
    return short, page


def _cursor_model_detail_payload(payload: str) -> tuple[str, int]:
    ref, _, page_s = str(payload or "").partition(":")
    try:
        page = max(1, int(page_s or 1))
    except ValueError:
        page = 1
    return ref, page


def _cursor_effort_text(item: dict) -> str:
    efforts = [
        str(value).strip() for value in item.get("reasoning_efforts") or []
        if str(value).strip()
    ]
    return "、".join(efforts)


def _cursor_disable_state(chat_id: int) -> dict | None:
    state = states.get_state(chat_id)
    if not state or state.get("action") != _CURSOR_DISABLE_ACTION:
        return None
    return state.get("data") or {}


def _parse_cursor_disable_payload(payload: str) -> tuple[str, str]:
    short, _sep, rest = str(payload or "").partition(":")
    return short, rest


def _load_cursor_disable_state(chat_id: int, short: str) -> dict | None:
    """Return the disable editor state, rebuilding it after a process restart.

    Draft selections live in memory.  After restart the Telegram message still
    carries the account short code, so we reconstruct from the persisted
    disabled-model set instead of treating the page as dead.
    """
    account_key = _account_key_from_short(short)
    acc = oauth_control.account_snapshot(account_key) if account_key else None
    if acc is None or oauth_control.provider_of_snapshot(acc) != "cursor":
        return None
    existing = _cursor_disable_state(chat_id)
    existing_key = _resolve_to_account_key((existing or {}).get("account_key"))
    if existing and existing_key == account_key:
        return existing
    models = [str(item.get("id") or "") for item in _cursor_model_records(acc)]
    available = set(models)
    selected = oauth_control.cursor_disabled_models_snapshot(acc) & available
    _set_cursor_disable_state(
        chat_id,
        account_key,
        page=max(1, int((existing or {}).get("page") or 1)),
        selected=selected,
        models=models,
    )
    return _cursor_disable_state(chat_id)


def _set_cursor_disable_state(
    chat_id: int,
    account_key: str,
    *,
    page: int,
    selected: set[str],
    models: list[str],
) -> None:
    states.set_state(chat_id, _CURSOR_DISABLE_ACTION, {
        "account_key": account_key,
        "page": max(1, int(page or 1)),
        "models": list(models),
        "selected": sorted(selected),
    })


def _cursor_disable_text_and_kb(data: dict) -> tuple[str, dict] | None:
    account_key = _resolve_to_account_key(data.get("account_key"))
    acc = oauth_control.account_snapshot(account_key) if account_key else None
    if acc is None or oauth_control.provider_of_snapshot(acc) != "cursor":
        return None
    models = [str(model) for model in data.get("models") or [] if str(model)]
    available = set(models)
    selected = {
        str(model) for model in data.get("selected") or [] if str(model) in available
    }
    lines = [
        f"🚫 <b>{ui.escape_html(_account_display(acc))} · 批量禁用模型</b>",
        f"共 <b>{len(models)}</b> 个模型 · 将禁用 <b>{len(selected)}</b> 个",
        "",
        "点击序号切换状态，保存后立即从该 Cursor 账户的调度候选中移除。",
        "再次进入并取消选择即可恢复使用。",
    ]
    for index, model_id in enumerate(models, start=1):
        status = "🚫" if model_id in selected else "✅"
        lines.append(
            f"{index}. {status} <code>{ui.escape_html(model_names.public_id('cursor', model_id))}</code>"
        )

    short = ui.register_code(account_key)
    rows: list[list[dict]] = []
    for numbers in _split_number_rows(len(models)):
        rows.append([
            ui.btn(
                f"{number} {'🚫' if models[number - 1] in selected else '✅'}",
                f"oa:cursor_dis_sel:{short}:{number}",
            )
            for number in numbers
        ])
    if models:
        rows.append([
            ui.btn("全选", f"oa:cursor_dis_all:{short}"),
            ui.btn("清空", f"oa:cursor_dis_clear:{short}"),
        ])
    rows.append([ui.btn("💾 保存禁用设置", f"oa:cursor_dis_save:{short}")])
    rows.append([ui.btn("◀ 取消并返回", f"oa:cursor_dis_cancel:{short}")])
    return ui.truncate("\n".join(lines)), ui.inline_kb(rows)


def _show_cursor_disable(
    chat_id: int, message_id: int, cb_id: str | None = None
) -> None:
    data = _cursor_disable_state(chat_id)
    rendered = _cursor_disable_text_and_kb(data or {}) if data else None
    if rendered is None:
        ui.answer_cb(cb_id or "", "会话已失效，请重新进入 Cursor 模型目录", show_alert=True)
        return
    if cb_id is not None:
        ui.answer_cb(cb_id)
    text, kb = rendered
    ui.edit(chat_id, message_id, text, reply_markup=kb)


def on_cursor_disable_start(
    chat_id: int, message_id: int, cb_id: str, payload: str
) -> None:
    short, page = _cursor_model_page_payload(payload)
    account_key = _account_key_from_short(short)
    acc = oauth_control.account_snapshot(account_key) if account_key else None
    if acc is None or oauth_control.provider_of_snapshot(acc) != "cursor":
        ui.answer_cb(cb_id, "Cursor 账户或短码已失效", show_alert=True)
        return
    models = [str(item.get("id") or "") for item in _cursor_model_records(acc)]
    available = set(models)
    selected = oauth_control.cursor_disabled_models_snapshot(acc) & available
    _set_cursor_disable_state(
        chat_id, account_key, page=page, selected=selected, models=models,
    )
    _show_cursor_disable(chat_id, message_id, cb_id)


def on_cursor_disable_select(
    chat_id: int, message_id: int, cb_id: str, payload: str
) -> None:
    short, index_text = _parse_cursor_disable_payload(payload)
    if not index_text and short.isdigit():
        data = _cursor_disable_state(chat_id)
        index_text = short
    else:
        data = _load_cursor_disable_state(chat_id, short)
    if not data:
        ui.answer_cb(cb_id, "会话已失效，请重新进入 Cursor 模型目录", show_alert=True)
        return
    account_key = _resolve_to_account_key(data.get("account_key"))
    models = [str(model) for model in data.get("models") or [] if str(model)]
    try:
        index = int(index_text)
    except ValueError:
        index = 0
    if index < 1 or index > len(models):
        ui.answer_cb(cb_id, "模型序号已失效", show_alert=True)
        return
    model_id = models[index - 1]
    selected = {str(model) for model in data.get("selected") or []}
    if model_id in selected:
        selected.remove(model_id)
    else:
        selected.add(model_id)
    _set_cursor_disable_state(
        chat_id, account_key, page=int(data.get("page") or 1),
        selected=selected, models=models,
    )
    _show_cursor_disable(chat_id, message_id, cb_id)


def on_cursor_disable_set_all(
    chat_id: int, message_id: int, cb_id: str, *, selected_all: bool,
    payload: str = "",
) -> None:
    short, _rest = _parse_cursor_disable_payload(payload)
    data = _load_cursor_disable_state(chat_id, short) if short else _cursor_disable_state(chat_id)
    if not data:
        ui.answer_cb(cb_id, "会话已失效，请重新进入 Cursor 模型目录", show_alert=True)
        return
    account_key = _resolve_to_account_key(data.get("account_key"))
    acc = oauth_control.account_snapshot(account_key) if account_key else None
    if acc is None or oauth_control.provider_of_snapshot(acc) != "cursor":
        ui.answer_cb(cb_id, "Cursor 账户已不存在", show_alert=True)
        return
    models = [str(model) for model in data.get("models") or [] if str(model)]
    selected = set(models) if selected_all else set()
    _set_cursor_disable_state(
        chat_id, account_key, page=int(data.get("page") or 1),
        selected=selected, models=models,
    )
    _show_cursor_disable(chat_id, message_id, cb_id)


def on_cursor_disable_save(
    chat_id: int, message_id: int, cb_id: str, payload: str = "",
) -> None:
    short, _rest = _parse_cursor_disable_payload(payload)
    data = _load_cursor_disable_state(chat_id, short) if short else _cursor_disable_state(chat_id)
    if not data:
        ui.answer_cb(cb_id, "会话已失效，请重新进入 Cursor 模型目录", show_alert=True)
        return
    account_key = _resolve_to_account_key(data.get("account_key"))
    page = max(1, int(data.get("page") or 1))
    try:
        saved = oauth_control.set_cursor_disabled_models_raw(
            _management_context(chat_id), account_key or "", data.get("selected") or [],
            visible_models=data.get("models") or [],
        )
    except ValueError as exc:
        ui.answer_cb(cb_id, safe_diagnostics.summary(exc, operation="oauth_management", stage="on_cursor_disable_save"), show_alert=True)
        return
    states.pop_state(chat_id)
    ui.answer_cb(cb_id, f"已禁用 {len(saved)} 个 Cursor 模型")
    short = ui.register_code(account_key)
    on_cursor_models(chat_id, message_id, "", f"{short}:{page}")


def on_cursor_disable_cancel(
    chat_id: int, message_id: int, cb_id: str, payload: str = "",
) -> None:
    short, _rest = _parse_cursor_disable_payload(payload)
    data = (_load_cursor_disable_state(chat_id, short) if short else _cursor_disable_state(chat_id)) or {}
    account_key = _resolve_to_account_key(data.get("account_key")) or _account_key_from_short(short)
    page = max(1, int(data.get("page") or 1))
    states.pop_state(chat_id)
    if not account_key:
        ui.answer_cb(cb_id, "会话已失效", show_alert=True)
        return
    ui.answer_cb(cb_id)
    short = ui.register_code(account_key)
    on_cursor_models(chat_id, message_id, "", f"{short}:{page}")


def on_cursor_models(chat_id: int, message_id: int, cb_id: str, payload: str) -> None:
    short, page = _cursor_model_page_payload(payload)
    account_key = _account_key_from_short(short)
    acc = oauth_control.account_snapshot(account_key) if account_key else None
    if acc is None or oauth_control.provider_of_snapshot(acc) != "cursor":
        ui.answer_cb(cb_id, "Cursor 账户或短码已失效")
        return
    records = _cursor_model_records(acc)
    disabled_models = oauth_control.cursor_disabled_models_snapshot(acc)
    disabled_count = sum(
        1 for item in records if str(item.get("id") or "") in disabled_models
    )
    total_pages = max(1, math.ceil(len(records) / _CURSOR_MODEL_PAGE_SIZE))
    page = min(page, total_pages)
    start = (page - 1) * _CURSOR_MODEL_PAGE_SIZE
    selected = records[start:start + _CURSOR_MODEL_PAGE_SIZE]
    lines = [
        f"🧬 <b>{ui.escape_html(_account_display(acc))} · Cursor 模型目录</b>",
        f"共 <b>{len(records)}</b> 个模型 · 已禁用 <b>{disabled_count}</b> 个 · 第 <b>{page}/{total_pages}</b> 页",
    ]
    for offset, item in enumerate(selected, start=1):
        display_index = start + offset
        model_id = str(item.get("id") or "")
        name = model_names.display_name("cursor", model_id, item.get("name"))
        context = int(item.get("context_window") or 0)
        max_context = int(item.get("context_window_max_mode") or context)
        default_max = (
            max_context > context > 0
            and oauth_control.cursor_max_context_default_snapshot(acc, model_id)
        )
        effective_context = max_context if default_max else context
        context_suffix = "（Max Context 默认）" if default_max else ""
        effort_text = _cursor_effort_text(item)
        disabled_suffix = " · 🚫 <b>已禁用</b>" if model_id in disabled_models else ""
        lines.extend([
            "",
            f"<b>{display_index}. {ui.escape_html(name)}</b> · <code>{ui.escape_html(model_names.public_id('cursor', model_id))}</code>{disabled_suffix}",
            f"上下文：<code>{ui.fmt_tokens(effective_context)}</code>{context_suffix} · 推理 {'✅' if item.get('reasoning') else '—'} · 图片上游 {'✅' if item.get('supports_images') else '—'}",
        ])
        if effort_text:
            lines.append(f"支持思考档位：{ui.escape_html(effort_text)}")

    rows: list[list[dict]] = []
    detail_buttons: list[dict] = []
    for offset, item in enumerate(selected, start=1):
        display_index = start + offset
        ref = _cursor_model_ref(account_key, str(item.get("id") or ""))
        detail_buttons.append(ui.btn(
            str(display_index), f"oa:cursor_model:{ref}:{page}",
        ))
        if len(detail_buttons) == 6:
            rows.append(detail_buttons)
            detail_buttons = []
    if detail_buttons:
        rows.append(detail_buttons)

    prev_page = max(1, page - 1)
    next_page = min(total_pages, page + 1)
    rows.append([
        ui.btn("🏠 首页", f"oa:cursor_models:{short}:1"),
        ui.btn("◀ 上一页", f"oa:cursor_models:{short}:{prev_page}"),
        ui.btn(f"{page}/{total_pages}", f"oa:cursor_models:{short}:{page}"),
        ui.btn("下一页 ▶", f"oa:cursor_models:{short}:{next_page}"),
    ])
    rows.append([
        ui.btn("🔄 刷新额度与模型", f"oa:refresh_usage:{short}:1"),
        ui.btn("🚫 批量禁用", f"oa:cursor_disable:{short}:{page}"),
    ])
    rows.append([ui.btn("◀ 返回账户详情", f"oa:view:{short}:1")])
    if cb_id:
        ui.answer_cb(cb_id)
    ui.edit(chat_id, message_id, ui.truncate("\n".join(lines)), reply_markup=ui.inline_kb(rows))


def on_cursor_model_detail(chat_id: int, message_id: int, cb_id: str, payload: str) -> None:
    ref, page = _cursor_model_detail_payload(payload)
    resolved = _resolve_cursor_model_ref(ref)
    if resolved is None:
        ui.answer_cb(cb_id, "Cursor 模型或短码已失效")
        return
    account_key, acc, item = resolved
    model_id = str(item.get("id") or "")
    name = model_names.display_name("cursor", model_id, item.get("name"))
    model_disabled = model_id in oauth_control.cursor_disabled_models_snapshot(acc)
    context = int(item.get("context_window") or 0)
    max_context = int(item.get("context_window_max_mode") or context)
    max_output = int(item.get("max_tokens") or 0)
    has_separate_max = max_context > context > 0
    default_max = oauth_control.cursor_max_context_default_snapshot(acc, model_id)
    variants = [value for value in item.get("variants") or [] if isinstance(value, dict)]
    supports_fast = any(bool(value.get("fast")) for value in variants)
    supports_thinking = any(bool(value.get("thinking")) for value in variants)
    effort_text = _cursor_effort_text(item)

    effective_context = max_context if has_separate_max and default_max else context
    lines = [
        f"🧬 <b>{ui.escape_html(name)}</b>",
        f"账户：<code>{ui.escape_html(_account_display(acc))}</code>",
        f"模型：<code>{ui.escape_html(model_names.public_id('cursor', model_id))}</code>",
        f"使用状态：{'🚫 已禁用' if model_disabled else '✅ 已启用'}",
        "",
    ]
    if has_separate_max:
        lines.extend([
            f"默认上下文：<code>{ui.fmt_tokens(effective_context)}</code>（Max Context {'已开启' if default_max else '已关闭'}）",
            f"普通上下文：<code>{ui.fmt_tokens(context)}</code>",
            f"Max Context：<code>{ui.fmt_tokens(max_context)}</code>",
        ])
    else:
        lines.append(f"上下文：<code>{ui.fmt_tokens(context)}</code>")
        if context >= 1_000_000:
            lines.append("<i>该模型默认即为最大上下文。</i>")
    if max_output:
        lines.append(f"最大输出：<code>{ui.fmt_tokens(max_output)}</code>")
    lines.extend([
        f"推理：{'✅' if item.get('reasoning') else '—'}",
        f"图片上游：{'✅' if item.get('supports_images') else '—'}",
        f"Thinking：{'✅' if supports_thinking else '—'}",
        f"Fast：{'✅' if supports_fast else '—'}",
    ])
    if effort_text:
        lines.append(f"支持思考档位：{ui.escape_html(effort_text)}")
    lines.append("")
    rows: list[list[dict]] = []
    if has_separate_max:
        lines.extend([
            f"Max Context 默认：<b>{'已开启' if default_max else '已关闭'}</b>",
            "<i>下游显式 true/false 优先；下游未指定时采用这里保存的默认值。</i>",
        ])
        action = "关闭" if default_max else "开启"
        rows.append([ui.provider_button(
            f"{'🟢' if default_max else '⬛'} 点击{action} Max Context",
            f"oa:cursor_maxctx:{ref}:{page}",
            "cursor",
        )])
    else:
        lines.append("<i>该模型没有可单独切换的 Max Context 档位。</i>")

    account_short = ui.register_code(account_key)
    rows.append([ui.btn(f"◀ 返回第 {page} 页", f"oa:cursor_models:{account_short}:{page}")])
    if cb_id:
        ui.answer_cb(cb_id)
    ui.edit(chat_id, message_id, ui.truncate("\n".join(lines)), reply_markup=ui.inline_kb(rows))


def on_cursor_max_context_toggle(chat_id: int, message_id: int, cb_id: str, payload: str) -> None:
    ref, page = _cursor_model_detail_payload(payload)
    resolved = _resolve_cursor_model_ref(ref)
    if resolved is None:
        ui.answer_cb(cb_id, "Cursor 模型或短码已失效")
        return
    account_key, acc, item = resolved
    model_id = str(item.get("id") or "")
    current = oauth_control.cursor_max_context_default_snapshot(acc, model_id)
    try:
        saved = oauth_control.set_cursor_max_context_default_raw(
            _management_context(chat_id), account_key, model_id, not current,
        )
    except ValueError as exc:
        ui.answer_cb(cb_id, safe_diagnostics.summary(exc, operation="oauth_management", stage="on_cursor_max_context_toggle"), show_alert=True)
        return
    ui.answer_cb(cb_id, f"Max Context 默认已{'开启' if saved else '关闭'}")
    on_cursor_model_detail(chat_id, message_id, "", f"{ref}:{page}")


# ─── 清错误 / 清亲和 ─────────────────────────────────────────────

def on_clear_errors(chat_id: int, message_id: int, cb_id: str, short: str, page: int = 1, filter_key: str = _FILTER_ALL) -> None:
    ak = _account_key_from_short(short)
    if ak is None:
        ui.answer_cb(cb_id, "短码已失效")
        return
    acc_snap = oauth_control.account_snapshot(ak) or {}
    restricted = _account_restriction(acc_snap)
    paused = None if restricted else _account_pause(acc_snap)
    oauth_control.clear_errors(_management_context(chat_id), ak)
    ui.answer_cb(
        cb_id,
        "已清除本地账户暂停，不代表供应商已解除限制" if restricted
        else "已清除账号暂停与模型冷却" if paused
        else "已清除该账号的所有模型冷却",
    )
    _edit_cached_detail(chat_id, message_id, ak, page, filter_key)


def on_reset_quota_ask(chat_id: int, message_id: int, cb_id: str, short: str,
                       page: int = 1, filter_key: str = _FILTER_ALL) -> None:
    ak = _account_key_from_short(short)
    if ak is None:
        ui.answer_cb(cb_id)
        return
    if oauth_control.provider_of_snapshot(ak) != "openai":
        ui.answer_cb(cb_id)
        return

    email = _account_email(ak)
    usage_result = _fetch_and_save_usage_sync(
        ak, chat_id=chat_id, email=email,
    )
    if isinstance(usage_result, Exception):
        ui.answer_cb(cb_id)
        return
    count = _openai_reset_credit_count_from_usage(usage_result)
    payload = _callback_payload(short, page, filter_key)
    if count is None or count <= 0:
        ui.answer_cb(cb_id)
        return
    else:
        unit = "次" if count == 1 else "次"
        body = (
            f"♻️ {ui.provider_custom_emoji_html('openai')} <b>OpenAI 官方额度重置说明</b>\n\n"
            f"当前可用官方重置次数: <code>{count}</code> {unit}\n\n"
            "这一步 <b>不会消耗</b> 重置次数，只是进入最终确认页。\n\n"
            "请确认你理解：\n"
            "• 这是 OpenAI/Codex 官方 banked reset credit，不是 Parrot 本地清缓存。\n"
            "• 真正执行后会立刻向 OpenAI 发送 consume 请求，并消耗 <code>1</code> 次官方重置。\n"
            "• 该操作不可撤销；如果 OpenAI 判断没有可重置窗口，可能返回 no_credit / nothing_to_reset。\n"
            "• 成功后 Parrot 会立即刷新最新额度；只有 fresh usage 证明低于阈值，才会解除 quota 禁用并清理模型 cooldown。\n"
            "• 如果刷新失败或额度仍超限，本地 quota 限制会保留，避免误放行。\n"
            "• 不会清除 user 手动禁用或 auth_error；这些必须手动启用或重新登录。"
        )
        # OpenAI 官方要求同一次逻辑 reset 重试时复用同一个 idempotency key。
        # 先绑定到“最终确认页”按钮，最终执行按钮继续复用，避免 TG 重投/双击消耗多次。
        reset_idem = str(uuid.uuid4())
        cards = _available_openai_reset_credit_cards(usage_result)
        if len(cards) > 1:
            body += "\n\n请选择本次要消耗的重置卡："
            rows = []
            for index, card in enumerate(cards, start=1):
                credit_id = str(card.get("id") or "").strip()
                confirm_short = ui.register_code(json.dumps({
                    "account_key": ak,
                    "idempotency_key": reset_idem,
                    "stage": "confirm",
                    "credit_id": credit_id,
                }, ensure_ascii=False, separators=(",", ":")))
                confirm_payload = _callback_payload(confirm_short, page, filter_key)
                title = str(card.get("title") or _reset_credit_type_label(card.get("reset_type")))
                label = f"选择第 {index} 张 · {title}"[:64]
                rows.append([ui.btn(label, f"oa:reset_quota_confirm:{confirm_payload}")])
        else:
            credit_id = str(cards[0].get("id") or "").strip() if cards else ""
            resolved_payload = {
                "account_key": ak,
                "idempotency_key": reset_idem,
                "stage": "confirm",
                "credit_id": credit_id,
            } if credit_id else None
            confirm_short = ui.register_code(
                json.dumps(resolved_payload, ensure_ascii=False, separators=(",", ":"))
                if resolved_payload else f"{ak}|{reset_idem}|confirm"
            )
            confirm_payload = _callback_payload(confirm_short, page, filter_key)
            rows = [[ui.btn(
                "我已理解，进入最终确认（不消耗）",
                f"oa:reset_quota_confirm:{confirm_payload}",
            )]]
        rows.append([ui.btn("❌ 取消", f"oa:view:{payload}")])
    ui.edit(chat_id, message_id, body, reply_markup=ui.inline_kb(rows))


def _parse_openai_reset_payload(
    short: str,
) -> tuple[str | None, str | None, str | None, str | None]:
    resolved = ui.resolve_code(short)
    if not isinstance(resolved, str):
        return None, None, None, None
    try:
        structured = json.loads(resolved)
    except (TypeError, ValueError):
        structured = None
    if isinstance(structured, dict):
        ak = _resolve_to_account_key(str(structured.get("account_key") or ""))
        reset_idem = str(structured.get("idempotency_key") or "") or None
        stage = str(structured.get("stage") or "") or None
        credit_id = str(structured.get("credit_id") or "").strip() or None
        return ak, reset_idem, stage, credit_id
    parts = resolved.split("|")
    ak = _resolve_to_account_key(parts[0])
    reset_idem = parts[1] if len(parts) >= 2 and parts[1] else None
    stage = parts[2] if len(parts) >= 3 and parts[2] else None
    return ak, reset_idem, stage, None


def on_reset_quota_confirm(chat_id: int, message_id: int, cb_id: str, short: str,
                           page: int = 1, filter_key: str = _FILTER_ALL) -> None:
    ak, reset_idem, stage, credit_id = _parse_openai_reset_payload(short)
    if ak is None or not reset_idem or stage != "confirm":
        ui.answer_cb(cb_id, "确认信息已失效，请重新进入")
        return
    if oauth_control.provider_of_snapshot(ak) != "openai":
        ui.answer_cb(cb_id, "仅 OpenAI 有官方重置次数")
        return

    ui.answer_cb(cb_id, "请做最终确认")
    email = _account_email(ak)
    final_value = (
        json.dumps({
            "account_key": ak,
            "idempotency_key": reset_idem,
            "stage": "execute",
            "credit_id": credit_id,
        }, ensure_ascii=False, separators=(",", ":"))
        if credit_id else f"{ak}|{reset_idem}|execute"
    )
    final_short = ui.register_code(final_value)
    final_payload = _callback_payload(final_short, page, filter_key)
    cancel_payload = _callback_payload(ui.register_code(ak), page, filter_key)
    reset_label = _openai_reset_credit_label_from_row(oauth_control.quota_snapshot(ak), show_zero=True)
    body = (
        f"🚨 {ui.provider_custom_emoji_html('openai')} <b>最终确认：消耗 1 次 OpenAI 官方重置</b>\n\n"
        f"账号: <code>{ui.escape_html(email or ak)}</code>\n"
        f"当前可用官方重置次数: <code>{ui.escape_html(reset_label)}</code>\n"
        + (
            f"已选择重置卡: <code>{ui.escape_html(credit_id)}</code>\n"
            if credit_id else ""
        )
        + "\n点击下面的最终确认后，会立即调用 OpenAI 官方接口：\n"
        "<code>rate-limit-reset-credits/consume</code>\n\n"
        "结果与影响：\n"
        "• 会消耗该账号 <code>1</code> 次官方 Codex reset credit。\n"
        "• OpenAI 会重置当前符合条件的 Codex rate-limit 使用窗口。\n"
        "• 成功后 Parrot 会立即刷新最新额度；只有 fresh usage 证明低于阈值，才自动解除 quota 禁用并清理模型 cooldown。\n"
        "• 如果刷新失败或额度仍超限，本地 quota 限制会保留，避免误放行。\n"
        "• 操作不可撤销；请确认这是你当前真正要重置的账号。\n\n"
        "防误触保护：同一个最终确认按钮重复投递会复用同一个幂等 ID，不会因为 TG 重投而消耗多次。"
    )
    rows = [
        [ui.btn("🚨 最终确认：消耗 1 次官方重置", f"oa:reset_quota:{final_payload}")],
        [ui.btn("❌ 取消，返回账户详情", f"oa:view:{cancel_payload}")],
    ]
    ui.edit(chat_id, message_id, body, reply_markup=ui.inline_kb(rows))


def on_reset_quota(chat_id: int, message_id: int, cb_id: str, short: str, page: int = 1, filter_key: str = _FILTER_ALL) -> None:
    resolved = ui.resolve_code(short)
    ak, reset_idem, reset_stage, credit_id = _parse_openai_reset_payload(short)
    if ak is None:
        ak = _resolve_to_account_key(resolved)
    if ak is None:
        ui.answer_cb(cb_id, "短码已失效")
        return

    provider = oauth_control.provider_of_snapshot(ak)
    if provider == "openai":
        if not reset_idem or reset_stage != "execute":
            ui.answer_cb(cb_id, "需要先完成二次确认")
            _edit_cached_detail(
                chat_id, message_id, ak, page, filter_key,
                prefix="⚠️ <b>未执行重置</b>\nOpenAI 官方额度重置必须经过说明页和最终确认页，不能从旧按钮或直达回调直接执行。\n\n",
                refresh_quota=False,
            )
            return
        ui.answer_cb(cb_id, "正在调用 OpenAI 官方重置...")
        try:
            result = oauth_control.redeem_openai_reset_credit_now(
                _management_context(chat_id), ak, reset_idem, credit_id,
            )
        except Exception as exc:
            result = exc
        if isinstance(result, Exception):
            ui.send(chat_id, _oauth_error_html(
                result, provider="openai", operation="rate_limit_reset_credit",
            ))
            return
        outcome = result.get("outcome")
        reset_credit_count_override = None
        if outcome in ("reset", "alreadyRedeemed") and result.get("available_count") is not None:
            try:
                reset_credit_count_override = int(result.get("available_count"))
            except (TypeError, ValueError):
                reset_credit_count_override = None
        if outcome in ("reset", "alreadyRedeemed"):
            prefix = f"♻️ {ui.provider_custom_emoji_html('openai')} <b>OpenAI 官方额度重置已执行</b>\n"
            if result.get("available_count") is not None:
                prefix += f"剩余官方重置次数: <code>{result.get('available_count')}</code>\n"
            quota_action = result.get("quota_action") or {}
            action = quota_action.get("action")
            if result.get("refresh_error"):
                prefix += "⚠️ 最新额度刷新失败，未自动解除本地 quota 限制；请稍后点「刷新用量/重置卡」重新确认。\n"
            elif action == "state_update_failed_keep_disabled":
                prefix += "⚠️ 本地额度状态更新失败，未自动解除 quota 限制；请刷新用量后重新确认。\n"
            elif action == "noop_missing":
                prefix += "ℹ️ 原账号已删除或替换，未将本次结果写入新账号。\n"
            elif action == "resumed":
                prefix += "✅ 已刷新最新额度，确认低于阈值；已自动解除 quota 禁用并清理模型冷却。\n"
            elif action == "kept_enabled":
                prefix += "✅ 已刷新最新额度，账号保持可用；已清理相关模型冷却。\n"
            elif action in (
                "still_over_quota", "disabled",
                "wham_limit_keep_disabled", "wham_limit_disabled",
            ):
                hit = " / ".join(quota_action.get("hit_windows") or []) or "?"
                prefix += f"⚠️ 已刷新最新额度，但仍超限（<code>{ui.escape_html(hit)}</code>）；本地 quota 限制已保留。\n"
            elif action == "quota_unknown_keep_disabled":
                prefix += "⚠️ 最新额度没有有效窗口数据，未自动解除本地 quota 限制。\n"
            else:
                prefix += "ℹ️ 已刷新最新额度；未触发自动解禁动作。\n"
            prefix += "\n"
        elif outcome == "nothingToReset":
            prefix = "ℹ️ OpenAI 返回: 当前没有符合条件的使用窗口需要重置。\n\n"
        elif outcome == "noCredit":
            prefix = "⚠️ OpenAI 返回: 当前没有可用的官方重置次数。\n\n"
        else:
            prefix = f"⚠️ OpenAI 重置返回未知结果: <code>{ui.escape_html(str(outcome))}</code>\n\n"
        _edit_cached_detail(
            chat_id, message_id, ak, page, filter_key,
            prefix=prefix, refresh_quota=False,
            reset_credit_count_override=reset_credit_count_override,
        )
        return

    from ...management_control.errors import ManagementError

    try:
        result = oauth_control.reset_quota_now(_management_context(chat_id), ak)
    except ManagementError as exc:
        ui.answer_cb(cb_id, str(exc), show_alert=True)
        return
    action = result.get("action")
    if action == "reset":
        ui.answer_cb(cb_id, "已清本地配额禁用")
    elif action == "already_enabled":
        ui.answer_cb(cb_id, "账号已启用")
    elif action == "cleared_runtime_state":
        ui.answer_cb(cb_id, "已清理本地配额/冷却状态")
    elif action == "reset_failed":
        ui.answer_cb(cb_id, "重置失败，账号保持禁用")
    elif action == "state_conflict":
        ui.answer_cb(cb_id, "账号状态已变化，未自动启用")
    elif action == "invalid_state":
        ui.answer_cb(cb_id, "账号状态无效，未自动启用")
    elif action == "noop_user":
        ui.answer_cb(cb_id, "手动禁用不自动重置")
    elif action == "noop_auth_error":
        ui.answer_cb(cb_id, "auth_error 需重新登录")
    else:
        ui.answer_cb(cb_id, "无需重置")
    prefix = ""
    if action == "reset":
        prefix = (
            "♻️ <b>已清理本地配额禁用</b>\n"
            "已清除该账号的 quota 禁用、模型冷却和本地 quota 缓存；"
            "下一次真实请求/刷新会重新采样。\n\n"
        )
    elif action == "reset_failed":
        if result.get("required_state_cleared"):
            detail = "本地阻断已清，但账号启用未能持久化；账号仍保持禁用。"
        else:
            detail = "至少一项本地配额/冷却状态未能持久化清除；账号仍保持禁用。"
        prefix = f"⚠️ <b>本地配额重置失败</b>\n{detail}\n\n"
    _edit_cached_detail(
        chat_id, message_id, ak, page, filter_key,
        prefix=prefix, refresh_quota=False,
    )


def on_clear_affinity(chat_id: int, message_id: int, cb_id: str, short: str, page: int = 1, filter_key: str = _FILTER_ALL) -> None:
    ak = _account_key_from_short(short)
    if ak is None:
        ui.answer_cb(cb_id, "短码已失效")
        return
    oauth_control.clear_affinity(_management_context(chat_id), ak)
    ui.answer_cb(cb_id, "已清亲和")
    _edit_cached_detail(chat_id, message_id, ak, page, filter_key)


# ─── 启用 / 禁用 ──────────────────────────────────────────────────

def on_toggle(chat_id: int, message_id: int, cb_id: str, short: str, page: int = 1, filter_key: str = _FILTER_ALL) -> None:
    ak = _account_key_from_short(short)
    if ak is None:
        ui.answer_cb(cb_id, "短码已失效")
        return
    acc = oauth_control.account_snapshot(ak)
    if acc is None:
        ui.answer_cb(cb_id, "账户不存在")
        show(chat_id, message_id, page=page, filter_key=filter_key)
        return

    enabled = acc.get("enabled", True) and not acc.get("disabled_reason")
    if enabled:
        oauth_control.set_account_enabled(
            _management_context(chat_id), ak, False, reason="user",
        )
        ui.answer_cb(cb_id, "已禁用")
    else:
        from ...management_control.errors import ManagementError

        try:
            oauth_control.set_account_enabled(_management_context(chat_id), ak, True)
        except ManagementError as exc:
            ui.answer_cb(cb_id, str(exc), show_alert=True)
            return
        ui.answer_cb(cb_id, "已启用")

    _edit_cached_detail(chat_id, message_id, ak, page, filter_key)


def on_toggle_credits(chat_id: int, message_id: int, cb_id: str, short: str,
                      page: int = 1, filter_key: str = _FILTER_ALL) -> None:
    ak = _account_key_from_short(short)
    if ak is None:
        ui.answer_cb(cb_id, "短码已失效")
        return
    acc = oauth_control.account_snapshot(ak)
    if acc is None or oauth_control.provider_of_snapshot(ak) not in {"openai", "antigravity"}:
        ui.answer_cb(cb_id, "仅 OpenAI / Antigravity 账户支持此设置")
        return
    # Acknowledge before the zero-token WHAM refresh, which may take seconds.
    ui.answer_cb(cb_id, "正在切换积分设置并刷新额度…")
    try:
        result = oauth_control.toggle_openai_credits(_management_context(chat_id), ak)
    except Exception:
        ui.send(chat_id, "❌ 积分设置切换失败，请刷新详情后重试。")
        return
    _edit_cached_detail(chat_id, message_id, ak, page, filter_key)
    if result.get("error"):
        ui.send(chat_id, "⚠️ 积分开关已保存，但额度刷新失败；稍后刷新额度或等待自动检查。")


# ─── 删除（二次确认） ─────────────────────────────────────────────

def on_delete_ask(chat_id: int, message_id: int, cb_id: str, short: str, page: int = 1, filter_key: str = _FILTER_ALL) -> None:
    ak = _account_key_from_short(short)
    if ak is None:
        ui.answer_cb(cb_id, "短码已失效")
        return
    acc = oauth_control.account_snapshot(ak)
    email = (acc or {}).get("email") or _account_email(ak)
    prov = oauth_control.provider_of_snapshot(ak)
    if prov in {"workbuddy", "zhipu", "qoder"} and acc:
        email = _account_display(acc)
    prov_tag = _provider_tag(prov)
    ui.answer_cb(cb_id)
    ui.edit(
        chat_id, message_id,
        f"确认删除账户 <code>{ui.escape_html(email)}</code>（{prov_tag}）？\n"
        f"⚠ 该操作将清除此账户的所有统计与亲和绑定数据。",
        reply_markup=ui.inline_kb([[
            ui.btn("✅ 确认删除", f"oa:delete_exec:{_callback_payload(short, page, filter_key)}"),
            ui.btn("❌ 取消",     f"oa:view:{_callback_payload(short, page, filter_key)}"),
        ]]),
    )


def on_delete_exec(chat_id: int, message_id: int, cb_id: str, short: str, page: int = 1, filter_key: str = _FILTER_ALL) -> None:
    ak = _account_key_from_short(short)
    if ak is None:
        ui.answer_cb(cb_id, "短码已失效")
        show(chat_id, message_id, page=page, filter_key=filter_key)
        return
    email = _account_email(ak)
    try:
        oauth_control.delete_account(_management_context(chat_id), ak)
    except Exception as exc:
        ui.answer_cb(cb_id, "删除失败")
        ui.send(chat_id, f"❌ 删除失败: <code>{ui.escape_html(safe_diagnostics.summary(exc, operation='oauth_management', stage='on_delete_exec'))}</code>")
        return
    ui.answer_cb(cb_id, "已删除")
    extra = ""
    if oauth_control.load_balancing_initialized():
        extra = "\n已从负载均衡优先级队列中移除。"
    ui.edit(chat_id, message_id, f"✅ 已删除 <code>{ui.escape_html(email)}</code>{extra}")
    show(chat_id, message_id, page=page, filter_key=filter_key)


def _initial_update_keys_for_ui(accounts: list[dict]) -> list[str]:
    keys: list[str] = []
    for acc in accounts:
        if not _should_refresh_account_for_ui(acc):
            continue
        ak = _account_key(acc)
        # 当前卡死问题来自 OpenAI 的 wham/reset-card 慢接口；只有完全没有
        # OpenAI usage cache 时才切进度面板。已有缓存则直接显示旧值、后台刷新。
        if oauth_control.provider_of_snapshot(acc) == "openai" and _needs_initial_oauth_cache_sync_for_ui(ak):
            keys.append(ak)
    return keys


def _progress_account_block(account_key: str, idx: int, status_line: str | None = None) -> str:
    acc = oauth_control.account_snapshot(account_key) or {"email": _account_email(account_key)}
    block = _format_account_block(acc)
    first, _, rest = block.partition("\n")
    lines = [f"{idx}. {first}"]
    if rest:
        lines.append(rest)
    if status_line:
        lines.append(status_line)
    return "\n".join(lines)


def _build_oauth_update_panel(items: list[str], *, done: bool = False,
                              success_count: int = 0, fail_count: int = 0,
                              final_hint: str = "") -> str:
    title = "✅ <b>OAuth账户信息更新完成</b>" if done else "🔄 <b>正在更新OAuth账户信息</b>"
    lines = [title, ""]
    lines.extend(items or ["暂无需要更新的账户。"])
    if done:
        lines.extend(["", f"📢 用量刷新完成 / 重置卡刷新完成：成功 {success_count} 个，失败 {fail_count} 个。"])
        if final_hint:
            lines.append(final_hint)
    return ui.truncate("\n".join(lines))


def _run_oauth_update_panel(chat_id: int, progress_mid: int, account_keys: list[str],
                            *, page: int = 1, filter_key: str = _FILTER_ALL,
                            final_target_message_id: int | None = None,
                            final_detail_account_key: str | None = None,
                            delete_progress_later: bool = False,
                            send_fallback_summary: bool = False,
                            show_transition_hint: bool = True,
                            view_token: int | None = None) -> None:
    account_keys = [ak for ak in account_keys if ak]
    items = [
        _progress_account_block(ak, idx, "  等待更新...")
        for idx, ak in enumerate(account_keys, 1)
    ]
    success_count = 0
    fail_count = 0

    def _flush(done: bool = False, final_hint: str = "") -> None:
        text = _build_oauth_update_panel(
            items, done=done, success_count=success_count,
            fail_count=fail_count, final_hint=final_hint,
        )
        if progress_mid == -1:
            return
        try:
            if view_token is None:
                ui.edit(chat_id, progress_mid, text)
            else:
                menu_cache.run_if_current(
                    chat_id, progress_mid, view_token,
                    lambda: ui.edit(chat_id, progress_mid, text),
                )
        except Exception:
            pass

    def _set_item(idx0: int, ak: str, status_line: str | None) -> None:
        items[idx0] = _progress_account_block(ak, idx0 + 1, status_line)
        _flush()

    _flush()
    for idx0, ak in enumerate(account_keys):
        provider = oauth_control.provider_of_snapshot(ak)
        acquired = False
        with _BACKGROUND_REFRESH_LOCK:
            if ak not in _BACKGROUND_REFRESH_INFLIGHT:
                _BACKGROUND_REFRESH_INFLIGHT.add(ak)
                acquired = True
        if not acquired:
            _set_item(idx0, ak, "  ⌛ 已有更新任务进行中，等待结果...")
            deadline = time.time() + 120
            while time.time() < deadline:
                with _BACKGROUND_REFRESH_LOCK:
                    busy = ak in _BACKGROUND_REFRESH_INFLIGHT
                if not busy:
                    break
                time.sleep(0.5)
            if _quota_cache_has_usage_signal(oauth_control.quota_snapshot(ak)):
                success_count += 1
                _set_item(idx0, ak, "  ✅ 刷新成功")
            else:
                fail_count += 1
                _set_item(idx0, ak, "  ⚠ 等待已有更新任务超时，稍后可重试")
            continue

        def _stage(stage: str, payload=None) -> None:
            if stage == "usage_start":
                _set_item(idx0, ak, "  ⌛ 正在更新用量数据...")
            elif stage == "usage_done":
                if provider == "openai":
                    _set_item(idx0, ak, "  ⌛ 正在更新重置卡数据...")
                else:
                    _set_item(idx0, ak, "  ✅ 刷新成功")
            elif stage == "reset_start":
                _set_item(idx0, ak, "  ⌛ 正在更新重置卡数据...")
            elif stage == "reset_done":
                _set_item(idx0, ak, "  ✅ 刷新成功")
            elif stage == "reset_error":
                _set_item(idx0, ak, "  ⚠ 重置卡明细更新失败，已保留用量结果")

        try:
            result = _fetch_and_save_usage_result_sync(
                ak, chat_id=chat_id, email=_account_email(ak), on_stage=_stage,
            )
            if result.get("error") is not None:
                fail_count += 1
                err = _oauth_error_html(result["error"], provider=provider, operation="fetch_usage", indent="  ")
                items[idx0] = _progress_account_block(ak, idx0 + 1) + "\n" + err
                _flush()
                continue
            success_count += 1
            if result.get("reset_credit_error") is not None and provider == "openai":
                _set_item(idx0, ak, "  ⚠ 重置卡明细更新失败，已保留用量结果")
            else:
                _set_item(idx0, ak, "  ✅ 刷新成功")
        except Exception as exc:
            fail_count += 1
            items[idx0] = _progress_account_block(ak, idx0 + 1, f"  ❌ 更新异常: <code>{ui.escape_html(safe_diagnostics.summary(exc, operation='oauth_management', stage='run_oauth_update_panel'))[:120]}</code>")
            _flush()
        finally:
            with _BACKGROUND_REFRESH_LOCK:
                _BACKGROUND_REFRESH_INFLIGHT.discard(ak)

    final_hint = ""
    if show_transition_hint:
        final_hint = "正在打开 OAuth 列表..." if final_detail_account_key is None else "正在打开账户详情..."
    _flush(done=True, final_hint=final_hint)

    target_mid = final_target_message_id or progress_mid
    try:
        if final_detail_account_key:
            text, kb = _detail_text_and_kb(
                final_detail_account_key, page=page, filter_key=filter_key,
                refresh_quota=False, actor_chat_id=chat_id,
            )
        else:
            text, kb = _render_cached_list(page, filter_key)
        if text and target_mid != -1:
            edited = True
            if view_token is None:
                ui.edit(chat_id, target_mid, text, reply_markup=kb)
            else:
                edited = menu_cache.run_if_current(
                    chat_id, target_mid, view_token,
                    lambda: ui.edit(chat_id, target_mid, text, reply_markup=kb),
                )
            if edited and view_token is not None:
                if final_detail_account_key is None:
                    _start_oauth_list_stats_refreshes(
                        chat_id, target_mid, page, filter_key, view_token,
                    )
                else:
                    _start_oauth_detail_stats_refreshes(
                        chat_id, target_mid, final_detail_account_key,
                        page, filter_key, view_token,
                    )
    except Exception as exc:
        safe_diagnostics.report(exc, operation="run_oauth_update_panel")

    if send_fallback_summary:
        ui.send(chat_id, _build_oauth_update_panel(
            items, done=True, success_count=success_count,
            fail_count=fail_count, final_hint="",
        ))

    if delete_progress_later and progress_mid != -1:
        def _delete_later():
            try:
                ui.delete_message(chat_id, progress_mid)
            except Exception:
                pass
        threading.Timer(300.0, _delete_later).start()


def _start_oauth_update_panel(chat_id: int, progress_mid: int, account_keys: list[str],
                              *, page: int = 1, filter_key: str = _FILTER_ALL,
                              final_target_message_id: int | None = None,
                              final_detail_account_key: str | None = None,
                              delete_progress_later: bool = False,
                              send_fallback_summary: bool = False,
                              show_transition_hint: bool = True,
                              background: bool = True,
                              view_token: int | None = None) -> None:
    if not background:
        _run_oauth_update_panel(
            chat_id, progress_mid, account_keys,
            page=page, filter_key=filter_key,
            final_target_message_id=final_target_message_id,
            final_detail_account_key=final_detail_account_key,
            delete_progress_later=delete_progress_later,
            send_fallback_summary=send_fallback_summary,
            show_transition_hint=show_transition_hint,
            view_token=view_token,
        )
        return
    threading.Thread(
        target=_run_oauth_update_panel,
        args=(chat_id, progress_mid, account_keys),
        kwargs={
            "page": page,
            "filter_key": filter_key,
            "final_target_message_id": final_target_message_id,
            "final_detail_account_key": final_detail_account_key,
            "delete_progress_later": delete_progress_later,
            "send_fallback_summary": send_fallback_summary,
            "show_transition_hint": show_transition_hint,
            "view_token": view_token,
        },
        daemon=True,
    ).start()


def _refresh_all_usage_summary(usage: dict | None, *, provider: str,
                               reset_credit_error=None) -> str:
    if not isinstance(usage, dict):
        return "无数据"
    utils = oauth_control.extract_utils_percent(usage)
    tags = ["5h", "7d", "30d", "sonnet", "opus", "fable"]
    parts = []
    for tag, util in zip(tags, utils):
        if util is None:
            continue
        try:
            parts.append(f"{tag} {float(util):.0f}%")
        except (TypeError, ValueError):
            continue
    if provider == "openai":
        reset_count = _openai_reset_credit_count_from_usage(usage)
        if reset_count is not None:
            parts.append(f"重置次数 {reset_count}")
        elif reset_credit_error is not None:
            parts.append("重置次数 获取失败")
    return " / ".join(parts) if parts else "无数据"


def _run_refresh_all_legacy_panel(chat_id: int, progress_mid: int, account_keys: list[str],
                                  *, page: int = 1, filter_key: str = _FILTER_ALL,
                                  final_target_message_id: int | None = None,
                                  delete_progress_later: bool = False,
                                  send_fallback_summary: bool = False) -> None:
    """Old concise refresh-all progress format, with OpenAI reset-credit count."""
    lines: list[str] = ["🔄 <b>批量刷新 OAuth 用量</b>", ""]
    success_count = 0
    fail_count = 0

    def _flush() -> None:
        if progress_mid == -1:
            return
        try:
            ui.edit(chat_id, progress_mid, ui.truncate("\n".join(lines)))
        except Exception:
            pass

    _flush()
    for idx, ak in enumerate([k for k in account_keys if k], 1):
        provider = oauth_control.provider_of_snapshot(ak)
        email = _account_email(ak)
        prov_tag = _provider_tag(provider)
        ek = ui.escape_html(email or ak)

        lines.append(f"<b>{idx}. {ek}</b> · {prov_tag}")
        lines.append("  ⌛ 正在刷新用量...")
        _flush()

        def _stage(stage: str, payload=None) -> None:
            if stage == "reset_start":
                lines[-1] = "  ⌛ 正在刷新重置次数..."
                _flush()

        acquired = False
        with _BACKGROUND_REFRESH_LOCK:
            if ak not in _BACKGROUND_REFRESH_INFLIGHT:
                _BACKGROUND_REFRESH_INFLIGHT.add(ak)
                acquired = True
        if not acquired:
            lines[-1] = "  ⌛ 已有刷新任务进行中，等待结果..."
            _flush()
            deadline = time.time() + 120
            while time.time() < deadline:
                with _BACKGROUND_REFRESH_LOCK:
                    busy = ak in _BACKGROUND_REFRESH_INFLIGHT
                if not busy:
                    break
                time.sleep(0.5)
            row = oauth_control.quota_snapshot(ak)
            if _quota_cache_has_usage_signal(row):
                success_count += 1
                usage = None
                try:
                    usage = oauth_control.usage_from_quota_row(row) if row else None
                except Exception:
                    usage = None
                lines[-1] = f"  ✅ 刷新成功: {_refresh_all_usage_summary(usage, provider=provider)}"
            else:
                fail_count += 1
                lines[-1] = "  ⚠ 等待已有刷新任务超时，稍后可重试"
            lines.append("")
            _flush()
            continue

        try:
            result = _fetch_and_save_usage_result_sync(
                ak, chat_id=chat_id, email=email, on_stage=_stage,
            )
            if result.get("error") is not None:
                fail_count += 1
                _replace_last_with_oauth_error(
                    lines, result["error"], provider=provider, operation="fetch_usage",
                )
                lines.append("")
                _flush()
                continue

            usage = result.get("usage")
            success_count += 1
            lines[-1] = (
                "  ✅ 刷新成功: "
                + _refresh_all_usage_summary(
                    usage, provider=provider,
                    reset_credit_error=result.get("reset_credit_error"),
                )
            )
            if result.get("reset_credit_error") is not None and provider == "openai":
                lines.append("  ⚠ 重置次数刷新失败，已保留用量结果")

            quota_action = result.get("quota_action")
            if quota_action and quota_action.get("action") in ("disabled", "wham_limit_disabled"):
                hit = " / ".join(quota_action.get("hit_windows") or []) or "?"
                lines.append(f"  🔒 触发自动禁用（超限窗口: <code>{ui.escape_html(hit)}</code>）")
            elif quota_action and quota_action.get("action") in ("still_over_quota", "wham_limit_keep_disabled"):
                hit = " / ".join(quota_action.get("hit_windows") or []) or "?"
                lines.append(f"  ⚠ 仍未恢复，维持禁用（超限: <code>{ui.escape_html(hit)}</code>）")
            elif quota_action and quota_action.get("action") == "resumed":
                lines.append("  ♻ 额度已恢复，已自动解除禁用")
            elif quota_action and quota_action.get("action") == "noop_user":
                lines.append("  🚫 手动禁用中（不自动恢复）")
            elif quota_action and quota_action.get("action") == "noop_auth_error":
                lines.append("  ⚠ auth_error（不自动恢复，需重新登录）")
            elif quota_action and quota_action.get("action") == "disable_failed":
                lines.append("  ❌ 自动禁用写入失败，见 systemd 日志")
            elif quota_action and quota_action.get("action") == "resume_failed":
                lines.append("  ❌ 自动解禁写入失败，见 systemd 日志")
        except Exception as exc:
            fail_count += 1
            lines[-1] = f"  ❌ 刷新异常: <code>{ui.escape_html(safe_diagnostics.summary(exc, operation='oauth_management', stage='token_refresh'))[:120]}</code>"
        finally:
            with _BACKGROUND_REFRESH_LOCK:
                _BACKGROUND_REFRESH_INFLIGHT.discard(ak)

        lines.append("")
        _flush()

    lines.append(f"📢 用量刷新完成：成功 {success_count} 个，失败 {fail_count} 个。")
    lines.append("本消息 5 分钟后自动销毁。")
    _flush()

    try:
        list_text, list_kb = _list_text_and_kb(page=page, filter_key=filter_key)
        target_mid = final_target_message_id or progress_mid
        if list_text and target_mid != -1:
            ui.edit(chat_id, target_mid, list_text, reply_markup=list_kb)
    except Exception as exc:
        safe_diagnostics.report(exc, operation="run_refresh_all_legacy_panel")

    if send_fallback_summary:
        ui.send(chat_id, ui.truncate("\n".join(lines)))

    if delete_progress_later and progress_mid != -1:
        def _delete_later():
            try:
                ui.delete_message(chat_id, progress_mid)
            except Exception:
                pass
        threading.Timer(300.0, _delete_later).start()


# ─── 刷新全部用量 / 重置卡 ─────────────────────────────────────────────
#
# 交互：不覆盖原 OAuth 面板，而是新发一条「进度消息」追加式展示：
#   ⌛ 正在刷新 xxx 账户用量...
#   ✅ 刷新成功: 5h 12% / 7d 45%
#   🔒 触发自动禁用（超限窗口: 5h）
#   ...
#   📢 用量刷新完成，本消息 5 分钟后自动销毁。
#
# 副作用：每账户拉完 usage 后调 `evaluate_and_toggle_by_usage`：
#   • 任一窗口 util ≥ 阈值 → 按「撞哪个窗口锁哪个窗口」触发/维持 quota 禁用
#   • 全部窗口可用 & 当前是 quota 禁用 → 自动解除（因额度触发的禁用才解）
#   • user/auth_error 禁用 → 永远不动
#
# 5 分钟后后台 Timer 删除进度消息（失败静默）。

def on_refresh_all(chat_id: int, message_id: int, cb_id: str, page: int = 1, filter_key: str = _FILTER_ALL) -> None:
    ui.answer_cb(cb_id, "开始刷新用量/重置卡...")
    accounts = oauth_control.account_entries_snapshot()
    account_keys = _refreshable_account_keys_for_ui(accounts, explicit=True)
    if not account_keys:
        ui.send(chat_id, "❌ 当前无可刷新的 OAuth 账户")
        return

    resp = ui.send(chat_id, "🔄 <b>批量刷新 OAuth 用量</b>\n\n⌛ 初始化...")
    if not resp or not resp.get("ok"):
        ui.send(chat_id, "❌ 无法创建进度消息")
        return
    progress_mid = (resp.get("result") or {}).get("message_id")
    if progress_mid is None:
        progress_mid = -1

    # 真实 TG 有 message_id：后台刷新，避免 callback 长时间占住。
    # 测试/降级无 message_id：同步跑完并追加一条最终摘要，保持可断言。
    if progress_mid != -1:
        threading.Thread(
            target=_run_refresh_all_legacy_panel,
            args=(chat_id, int(progress_mid), account_keys),
            kwargs={
                "page": page,
                "filter_key": filter_key,
                "final_target_message_id": message_id,
                "delete_progress_later": True,
                "send_fallback_summary": False,
            },
            daemon=True,
        ).start()
        return

    _run_refresh_all_legacy_panel(
        chat_id, int(progress_mid), account_keys,
        page=page, filter_key=filter_key,
        final_target_message_id=message_id,
        delete_progress_later=True,
        send_fallback_summary=(progress_mid == -1),
    )


# ─── 新增账户：入口 ──────────────────────────────────────────────

def on_add_menu(chat_id: int, message_id: int, cb_id: str) -> None:
    """新增 OAuth 账户：品牌入口，单一登录方式直接进入。"""
    # 这里也是所有新增流程的「取消」落点，进入时清掉等待输入状态，避免后续文本误触发旧流程。
    add_session.clear_input(chat_id)
    ui.answer_cb(cb_id)
    ui.edit(
        chat_id, message_id,
        "<b>新增 OAuth 账户</b>\n请选择类型：\n\n本次新增代理：" + add_session.description(chat_id) +
        "\n<i>代理仅控制服务端请求，不控制浏览器出口。</i>",
        reply_markup=ui.inline_kb([
            [ui.provider_button("Anthropic", "oa:add:claude", "claude"),
             ui.provider_button("OpenAI", "oa:add:openai", "openai"),
             ui.provider_button("Grok", "oa:add:xai", "xai")],
            [ui.provider_button("Cursor", "oa:login:cursor", "cursor"),
             ui.provider_button("Antigravity", "oa:login:antigravity", "antigravity"),
             ui.provider_button("WorkBuddy", "oa:add:workbuddy", "workbuddy")],
            [ui.provider_button("智谱", "oa:zh:add", "zhipu"),
             ui.provider_button("Qoder", "oa:add:qoder", "qoder")],
            [ui.btn("⚙ 设置代理", "oa:add:proxy"),
             ui.btn("🏠 返回主菜单", "menu:main"),
             ui.btn("◀ 返回列表", "menu:oauth")],
        ]),
    )


def on_add_claude(chat_id: int, message_id: int, cb_id: str) -> None:
    """Anthropic 子菜单。"""
    add_session.clear_input(chat_id)
    ui.answer_cb(cb_id)
    ui.edit(
        chat_id, message_id,
        f"<b>新增</b> {_provider_tag('claude', full=True)} <b>OAuth 账户</b>\n请选择方式：",
        reply_markup=ui.inline_kb([
            [ui.btn("🌐 登录获取 Token", "oa:login")],
            [ui.btn("📝 手动设置 JSON",  "oa:set_json")],
            [ui.btn("◀ 上一步", "oa:add")],
        ]),
    )


def on_add_openai(chat_id: int, message_id: int, cb_id: str) -> None:
    """OpenAI 子菜单。"""
    add_session.clear_input(chat_id)
    ui.answer_cb(cb_id)
    ui.edit(
        chat_id, message_id,
        f"<b>新增</b> {_provider_tag('openai')} <b>OAuth 账户</b>\n请选择方式：\n\n"
        "<i>登录获取：浏览器打开 Codex CLI 授权页，登录后页面会重定向到一个"
        "本地 URL（通常显示「无法访问此网站」），把地址栏里整段 URL 复制回来即可。</i>\n"
        "<i>手动粘 RT：已经有 refresh_token 时直接粘字符串，代理会自动刷新"
        "并从 id_token 解出 email 等账户信息。</i>",
        reply_markup=ui.inline_kb([
            [ui.btn("🌐 登录获取 Token", "oa:login:openai")],
            [ui.btn("📝 粘贴 refresh_token", "oa:set_rt:openai")],
            [ui.btn("📄 Sub2API 文件", "oa:import:sub2api")],
            [ui.btn("📄 CPA 文件", "oa:import:cpa")],
            [ui.btn("◀ 上一步", "oa:add")],
        ]),
    )


def on_add_xai(chat_id: int, message_id: int, cb_id: str) -> None:
    add_session.clear_input(chat_id)
    ui.answer_cb(cb_id)
    ui.edit(chat_id, message_id, "<b>新增 Grok OAuth 账户</b>\n请选择方式：",
        reply_markup=ui.inline_kb([
            [ui.btn("🌐 网页登录", "oa:login:xai")],
            [ui.btn("📝 粘贴 refresh_token", "oa:set_rt:xai")],
            [ui.btn("◀ 上一步", "oa:add")],
        ]))


def on_add_workbuddy(chat_id: int, message_id: int, cb_id: str) -> None:
    add_session.clear_input(chat_id)
    ui.answer_cb(cb_id)
    ui.edit(chat_id, message_id, "<b>新增 WorkBuddy OAuth 账户</b>\n请选择账户区域：",
        reply_markup=ui.inline_kb([
            [ui.btn("中国区", "oa:wb:login")],
            [ui.btn("国际区", "oa:wb:login:global")],
            [ui.btn("◀ 上一步", "oa:add")],
        ]))


def _login_nav(relogin=None, *, provider=""):
    if relogin:
        return {"back_label": "◀ 返回账户", "back_callback": "oa:relogin_cancel:" + relogin["payload"]}
    return add_session.nav(provider)


def _login_cancel(relogin=None, *, provider=""):
    return _login_nav(relogin, provider=provider)["back_callback"]


def _login_hint(relogin=None):
    if not relogin:
        return ""
    account = relogin["account"]
    label = account.get("label") or account.get("email") or relogin["target_key"]
    return f"\n\n本次仅更新原账户 <code>{ui.escape_html(str(label))}</code>。请选择原身份；其他身份不会被替换或新增。"


def _return_from_relogin(chat_id, message_id, cb_id, payload):
    workbuddy_menu.discard_state(chat_id)
    zhipu_menu.discard_state(chat_id)
    qoder_menu.discard_state(chat_id)
    states.pop_state(chat_id)
    short, page, filter_key = _split_short_page_filter(payload)
    on_view(chat_id, message_id, cb_id, short, page=page, filter_key=filter_key)


def on_relogin(chat_id, message_id, cb_id, short, page=1, filter_key=_FILTER_ALL):
    add_session.clear_input(chat_id)
    add_session.discard(chat_id)
    key = _account_key_from_short(short)
    account = oauth_control.account_snapshot(key) if key else None
    if not account or not oauth_control.account_authentication_failed(account):
        ui.answer_cb(cb_id, "账户不存在或无需重新登录", show_alert=True)
        return
    provider = oauth_control.provider_of_snapshot(account)
    if provider == "zhipu" and account.get("credential_mode") != "oauth":
        ui.answer_cb(cb_id, "API Key 接入不支持网页登录，请使用刷新连接", show_alert=True)
        return
    relogin = {"target_key": key, "account": account,
               "payload": _callback_payload(short, page, filter_key)}
    workbuddy_menu.discard_state(chat_id)
    zhipu_menu.discard_state(chat_id)
    qoder_menu.discard_state(chat_id)
    states.pop_state(chat_id)
    if provider == "workbuddy":
        ui.answer_cb(cb_id)
        return workbuddy_menu._login_start(chat_id, message_id, realm=account.get("realm") or "cn", relogin=relogin)
    if provider == "qoder":
        ui.answer_cb(cb_id)
        return qoder_menu.start_relogin(chat_id, message_id, account, relogin)
    if provider == "zhipu":
        ui.answer_cb(cb_id)
        return zhipu_menu._login(chat_id, message_id, account["site"], relogin=relogin)
    start = {"claude": on_login_start, "openai": on_login_openai_start,
             "xai": on_login_xai_start, "cursor": on_login_cursor_start,
             "antigravity": on_login_antigravity_start}.get(provider)
    if start:
        start(chat_id, message_id, cb_id, relogin=relogin)


# ─── PKCE 登录流程 ────────────────────────────────────────────────

@add_session.start("claude")
def on_login_start(chat_id: int, message_id: int, cb_id: str, *, relogin=None) -> None:
    ui.answer_cb(cb_id)
    code_verifier, code_challenge = oauth_control.claude_pkce_generate()
    state = secrets.token_urlsafe(32)
    url = oauth_control.claude_build_login_url(code_challenge, state)

    states.set_state(chat_id, "oa_login_code", {
        **({"relogin": relogin} if relogin else {}),
        "code_verifier": code_verifier, "state": state,
    })

    ui.edit(
        chat_id, message_id,
        f"请在浏览器中打开以下链接完成 {_provider_tag('claude')} 账号登录：\n\n"
        f"<a href=\"{ui.escape_html(url)}\">点此打开登录页</a>\n\n"
        "登录后页面会显示一个 <b>authorization code</b>（通常形如 <code>abc#state</code>），"
        "请复制并发送给我。\n\n"
        "<i>（登录会话 10 分钟内有效）</i>" + _login_hint(relogin),
        reply_markup=ui.inline_kb([[ui.btn("❌ 取消", _login_cancel(relogin))]]),
    )


@add_session.resume
def on_login_code_input(chat_id: int, text: str) -> None:
    state = states.pop_state(chat_id)
    relogin = ((state or {}).get("data") or {}).get("relogin")
    nav = _login_nav(relogin)
    if not state or state.get("action") != "oa_login_code":
        ui.send_result(chat_id, "❌ 登录会话已失效，请重新发起登录流程。", **nav)
        return
    data = state.get("data") or {}

    raw = (text or "").strip()
    if not raw:
        ui.send_result(chat_id, "❌ 内容为空。请重新发起登录流程。", **nav)
        return

    # 页面通常返回 code#state 形式
    code_part = raw.split("#", 1)[0].strip()
    if not code_part:
        ui.send_result(chat_id, "❌ code 无效，请重新发起登录流程。", **nav)
        return

    target = (relogin or {}).get("target_key")
    route = {"account_key": target} if target else {}
    try:
        tok_resp = oauth_control.claude_exchange_code(
            code_part, data.get("code_verifier", ""), data.get("state", ""), **route,
        )
    except Exception as exc:
        ui.send_result(chat_id,
                       _oauth_error_html(exc, provider="claude", operation="exchange_code"),
                       **nav)
        return

    # 获取 email + 套餐信息（可选）
    email = ""
    claude_plan_info = {}
    try:
        profile = _run_sync(oauth_control.claude_fetch_profile(tok_resp.get("access_token", ""), **route))
        if isinstance(profile, dict):
            email = (profile.get("account") or {}).get("email", "") or ""
            claude_plan_info = oauth_control.claude_extract_plan(profile)
    except Exception:
        pass

    if not email:
        # 给用户一个兜底的唯一名
        email = f"unnamed-{secrets.token_hex(8)}@local"

    expires_in = int(tok_resp.get("expires_in", 28800))
    new_expired = (datetime.now(timezone.utc) + timedelta(seconds=expires_in)).strftime("%Y-%m-%dT%H:%M:%SZ")
    entry = {
        "email": email,
        "access_token": tok_resp.get("access_token", ""),
        "refresh_token": tok_resp.get("refresh_token", ""),
        "expired": new_expired,
        "last_refresh": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "type": "claude",
        "enabled": True,
        "disabled_reason": None,
        "disabled_until": None,
        "models": [],
        # §9-1：存登录响应里的 scope，供后续 refresh 带真实 scope
        "scopes": tok_resp.get("scope", "") or "",
        **claude_plan_info,
    }
    try:
        save_action = _persist_new_or_stage_overwrite(
            chat_id, entry, source="Claude OAuth 登录", relogin=relogin,
        )
    except Exception as exc:
        ui.send_result(chat_id,
                       f"❌ 保存失败: <code>{ui.escape_html(safe_diagnostics.summary(exc, operation='oauth_management', stage='account_save'))}</code>",
                       **nav)
        return
    if save_action == "staged":
        return

    lb_hint = (
        "\n\n已加入负载均衡优先级队列末尾，如需调整请进入「负载均衡」。"
        if oauth_control.load_balancing_initialized() else ""
    )
    _cl_plan = oauth_control.claude_plan_label(entry)
    _cl_sub_parts = []
    if claude_plan_info.get("subscription_status"):
        _cl_sub_parts.append(claude_plan_info["subscription_status"])
    if claude_plan_info.get("billing_type"):
        _cl_sub_parts.append(claude_plan_info["billing_type"])
    _cl_sub_line = f"\n订阅信息: <code>{ui.escape_html(' · '.join(_cl_sub_parts))}</code>" if _cl_sub_parts else ""
    _cl_created = claude_plan_info.get("subscription_created_at") or ""
    _cl_created_line = f"\n开始时间: <code>{_format_bjt(_cl_created)}</code>" if _cl_created else ""
    ui.send_result(
        chat_id,
        f"✅ {ui.provider_custom_emoji_html('claude')} <b>Anthropic OAuth 账户已添加</b>\n\n"
        f"Email: <code>{ui.escape_html(email)}</code>\n"
        f"套餐计划: <code>{ui.escape_html(_cl_plan or '?')}</code>{_cl_sub_line}{_cl_created_line}\n"
        f"过期: <code>{_fmt_time_full(new_expired)}</code>\n"
        f"来源: <code>Claude OAuth 登录</code>{lb_hint}",
        back_label="◀ 返回 OAuth 列表", back_callback="menu:oauth",
    )


# ─── 手动设置 JSON ────────────────────────────────────────────────

@add_session.start("claude")
def on_set_json_start(chat_id: int, message_id: int, cb_id: str) -> None:
    ui.answer_cb(cb_id)
    states.set_state(chat_id, "oa_set_json")
    ui.edit(
        chat_id, message_id,
        f"请粘贴 {_provider_tag('claude')} OAuth JSON（需包含 <code>email / access_token / refresh_token / expired</code>）：",
        reply_markup=ui.inline_kb([[ui.btn("❌ 取消", 'oa:add:claude')]]),
    )


@add_session.resume
def on_set_json_input(chat_id: int, text: str) -> None:
    state = states.pop_state(chat_id)
    nav = add_session.nav("claude")
    if not state or state.get("action") != "oa_set_json":
        ui.send_result(chat_id, "❌ 输入会话已失效，请重新开始。", **nav)
        return
    try:
        data = json.loads((text or "").strip())
    except Exception as exc:
        ui.send_result(chat_id,
                       f"❌ JSON 解析失败: <code>{ui.escape_html(safe_diagnostics.summary(exc, operation='oauth_management', stage='import_parse'))}</code>",
                       **nav)
        return
    if not isinstance(data, dict):
        ui.send_result(chat_id,
                       "❌ 需要一个 JSON 对象（含 email / access_token / refresh_token）",
                       **nav)
        return

    for k in ("email", "access_token", "refresh_token"):
        if not data.get(k):
            ui.send_result(chat_id, f"❌ 缺少必填字段: <code>{k}</code>", **nav)
            return

    entry = {
        "email": data["email"],
        "access_token": data["access_token"],
        "refresh_token": data["refresh_token"],
        "expired": data.get("expired", ""),
        "last_refresh": data.get("last_refresh",
                                 datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")),
        "type": data.get("type", "claude"),
        "enabled": True,
        "disabled_reason": None,
        "disabled_until": None,
        "models": list(data.get("models") or []),
    }
    try:
        save_action = _persist_new_or_stage_overwrite(
            chat_id, entry, source="Claude 手动 JSON",
        )
    except Exception as exc:
        ui.send_result(chat_id,
                       f"❌ 保存失败: <code>{ui.escape_html(safe_diagnostics.summary(exc, operation='oauth_management', stage='import_parse'))}</code>",
                       **nav)
        return
    if save_action == "staged":
        return

    lb_hint = (
        "\n已加入负载均衡优先级队列末尾，如需调整请进入「负载均衡」。"
        if oauth_control.load_balancing_initialized() else ""
    )
    ui.send_result(chat_id, f"✅ 已添加 <code>{ui.escape_html(data['email'])}</code>{lb_hint}", **nav)


# ─── Cursor 浏览器 PKCE 登录（按钮轮询）────────────────────────────


_OA_NAV_CURSOR = {"back_label": "◀ 返回新增账户", "back_callback": "oa:add"}


@add_session.start("cursor")
def on_login_cursor_start(chat_id: int, message_id: int, cb_id: str, *, relogin=None) -> None:
    ui.answer_cb(cb_id)
    try:
        params = oauth_control.cursor_generate_login()
    except Exception as exc:
        ui.send_result(
            chat_id,
            _oauth_error_html(exc, provider="cursor", operation="exchange_code"),
            **_login_nav(relogin),
        )
        return
    states.set_state(chat_id, "oa_cursor_login", {
        **({"relogin": relogin} if relogin else {}),
        "uuid": params.uuid,
        "verifier": params.verifier,
        "created_at": time.time(),
        "login_url": params.login_url,
    })
    text = (
        f"请在浏览器打开以下链接登录 {_provider_tag('cursor', full=True)}：\n\n"
        f"<a href=\"{ui.escape_html(params.login_url)}\">📱 点此打开 Cursor 登录页</a>\n\n"
        "完成登录后回到这里点击 <b>✅ 已登录</b>。Parrot 会自动获取并保存 "
        "Access Token、Refresh Token、套餐额度和当前账号可用模型。\n\n"
        "👇 长按也可复制登录地址：\n"
        f"<code>{ui.escape_html(params.login_url)}</code>\n\n"
        "<i>如果仍提示未登录，请等待几秒后再次点击；登录会话 15 分钟内有效。</i>"
    ) + _login_hint(relogin)
    ui.edit(
        chat_id,
        message_id,
        text,
        reply_markup=ui.inline_kb([
            [ui.provider_url_button("打开 Cursor 登录页", params.login_url, "cursor")],
            [ui.btn("✅ 已登录", "oa:login:cursor:done"), ui.btn("❌ 取消", _login_cancel(relogin))],
        ]),
    )


@add_session.resume
def on_login_cursor_done(chat_id: int, message_id: int, cb_id: str) -> None:
    state = states.get_state(chat_id)
    if not state or state.get("action") != "oa_cursor_login":
        ui.answer_cb(cb_id, "登录会话已失效，请重新发起", show_alert=True)
        return
    data = state.get("data") or {}
    relogin = data.get("relogin")
    if time.time() - float(data.get("created_at") or 0) > 15 * 60:
        states.pop_state(chat_id)
        ui.answer_cb(cb_id, "登录会话已过期，请重新生成", show_alert=True)
        ui.edit(
            chat_id, message_id,
            "❌ Cursor 登录会话已过期，请重新发起登录。",
            reply_markup=ui.inline_kb([[ui.btn(_login_nav(relogin)["back_label"], _login_cancel(relogin))]]),
        )
        return

    try:
        tokens = oauth_control.cursor_poll_login(
            str(data.get("uuid") or ""),
            str(data.get("verifier") or ""),
        )
    except Exception as exc:
        if oauth_control.is_cursor_auth_pending(exc):
            ui.answer_cb(cb_id, "Cursor 尚未确认登录，请完成浏览器登录后再点", show_alert=True)
            return
        ui.answer_cb(cb_id, "获取 Cursor Token 失败", show_alert=True)
        ui.edit(
            chat_id,
            message_id,
            _oauth_error_html(exc, provider="cursor", operation="exchange_code"),
            reply_markup=ui.inline_kb([[ui.btn("◀ 重新登录", "oa:relogin:" + relogin["payload"] if relogin else "oa:login:cursor"), ui.btn("❌ 取消", _login_cancel(relogin))]]),
        )
        return

    ui.answer_cb(cb_id, "登录成功，正在保存账户...")
    try:
        subject = oauth_control.cursor_subject(tokens.access_token)
        if not subject:
            raise ValueError("Cursor access token 缺少稳定 subject")
    except Exception as exc:
        ui.edit(
            chat_id, message_id,
            _oauth_error_html(exc, provider="cursor", operation="exchange_code"),
            reply_markup=ui.inline_kb([[ui.btn("◀ 重新登录", "oa:relogin:" + relogin["payload"] if relogin else "oa:login:cursor"), ui.btn("❌ 取消", _login_cancel(relogin))]]),
        )
        return
    # AvailableModels is deliberately fetched only after the account has been
    # atomically saved, by the same bounded/single-flight path as all providers.
    catalog: dict = {}
    records: list[dict] = []
    models: list[str] = []

    profile: dict = {}
    profile_error: Exception | None = None
    try:
        profile = oauth_control.cursor_profile(
            tokens.access_token, account_key=f"cursor:{subject}",
        )
    except Exception as exc:
        # Profile is display metadata; keep login usable when cursor.com has a
        # temporary failure and retry on the next model/profile sync.
        profile_error = exc

    usage: dict | None = None
    usage_error: Exception | None = None
    try:
        usage = oauth_control.cursor_usage(tokens.access_token)
    except Exception as exc:
        usage_error = exc

    cursor_usage = (usage or {}).get("cursor") if isinstance(usage, dict) else {}
    cursor_usage = cursor_usage if isinstance(cursor_usage, dict) else {}
    profile_email = str(profile.get("email") or "").strip()
    email = profile_email or oauth_control.cursor_label(subject)
    plan = str(cursor_usage.get("plan_name") or cursor_usage.get("individual_membership_type") or "Cursor")
    short_subject = hashlib.sha256(subject.encode("utf-8")).hexdigest()[:8]
    label = email if profile_email else (
        f"Cursor {plan} · {short_subject}" if plan and plan != "Cursor" else f"Cursor · {short_subject}"
    )
    expired = datetime.fromtimestamp(tokens.expires_at_ms / 1000, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    entry = {
        "email": email,
        "label": label,
        "provider": "cursor",
        "type": "cursor",
        "subject": subject,
        "sub": subject,
        "cursor_profile_name": str(profile.get("name") or "").strip(),
        "cursor_profile_id": str(profile.get("id") or "").strip(),
        "cursor_email_verified": (
            profile.get("email_verified") if isinstance(profile.get("email_verified"), bool) else None
        ),
        "access_token": tokens.access_token,
        "refresh_token": tokens.refresh_token,
        "expired": expired,
        "last_refresh": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "enabled": True,
        "disabled_reason": None,
        "disabled_until": None,
        "models": list(dict.fromkeys(models)),
        "cursor_model_catalog": catalog,
        "last_model_sync": str(catalog.get("fetched_at") or ""),
        "plan_type": plan,
        "subscription_status": cursor_usage.get("subscription_status") or "",
        "billing_cycle_start": cursor_usage.get("billing_cycle_start") or "",
        "billing_cycle_end": cursor_usage.get("billing_cycle_end") or "",
    }
    account_key = _account_key(entry)
    existed = False  # duplicate returns above and is rendered by the confirmation callback
    try:
        save_action = _persist_new_or_stage_overwrite(
            chat_id, entry, source="Cursor 浏览器登录", usage=usage, relogin=relogin,
            message_id=message_id,
        )
        if save_action == "staged":
            return
        if usage is not None:
            # Keep the frozen renderer seam observable without saving twice:
            # ``_persist_new_or_stage_overwrite`` has already delegated the full
            # usage/quota post-save use case to Control.
            _save_usage_to_quota_cache(
                account_key, usage, chat_id=chat_id, email=email, already_saved=True,
            )
    except Exception as exc:
        ui.edit(
            chat_id,
            message_id,
            f"❌ 保存 Cursor 账户失败：<code>{ui.escape_html(safe_diagnostics.summary(exc, operation='oauth_management', stage='account_save'))[:500]}</code>",
            reply_markup=ui.inline_kb([[ui.btn(_login_nav(relogin)["back_label"], _login_cancel(relogin))]]),
        )
        return

    # The shared helper already owns this message's visible progress and final
    # sync result.  Returning here keeps the polling thread free.
    states.pop_state(chat_id)


# ─── OpenAI PKCE 登录 ──────────────────────────────────────────────
#
# 与 Claude 的 on_login_start 区别：
#   1. code_verifier 是 hex(64 随机字节)，非 base64url（OpenAI 特殊要求）
#   2. 登录 URL 必须带 id_token_add_organizations / codex_cli_simplified_flow
#   3. 回调 URL 是 http://localhost:1455/auth/callback?code=...&state=...；
#      这个端口我们不会监听，浏览器会显示"无法访问此网站"，用户把地址栏
#      的 URL 整段复制回来即可。我们正则抽 code 和 state。
#   4. 拿到 token 后解 id_token 得到 email / chatgpt_account_id / plan_type。


_OA_NAV_OPENAI = {"back_label": "◀ 上一步", "back_callback": "oa:add:openai"}


def _build_openai_login_text_and_kb(url: str, *, relogin=None) -> tuple[str, dict]:
    """构建 OpenAI 登录页的文本和键盘（复用于首次生成和重新生成）。"""
    text = (
        f"请在浏览器打开以下链接登录 {_provider_tag('openai')}（ChatGPT）账号：\n\n"
        f"<a href=\"{ui.escape_html(url)}\">📱 点此打开登录页</a>\n\n"
        "👇 长按下方地址可复制（推荐用隐私浏览器打开）：\n"
        f"<code>{ui.escape_html(url)}</code>\n\n"
        "登录后浏览器会跳到 <code>http://localhost:1455/auth/callback?code=...&amp;state=...</code>"
        "（页面显示「无法访问此网站」属正常，代理不会监听这个端口）。\n"
        "请把 <b>地址栏里整段 URL</b> 复制发给我即可。\n\n"
        "<i>（登录会话 30 分钟内有效）</i>"
    )
    kb = ui.inline_kb([
        [ui.btn("🔄 重新生成登录地址", "oa:login:openai:regen")],
        [ui.btn("❌ 取消", _login_cancel(relogin))],
    ])
    return text + _login_hint(relogin), kb


@add_session.start("openai")
def on_login_openai_start(chat_id: int, message_id: int, cb_id: str, *, relogin=None) -> None:
    ui.answer_cb(cb_id)
    verifier, challenge = oauth_control.openai_pkce_generate()
    state = secrets.token_urlsafe(32)
    url = oauth_control.openai_build_login_url(challenge, state)

    states.set_state(chat_id, "oa_openai_code", {
        **({"relogin": relogin} if relogin else {}),
        "code_verifier": verifier, "state": state,
    })

    text, kb = _build_openai_login_text_and_kb(url, relogin=relogin)
    ui.edit(chat_id, message_id, text, reply_markup=kb)


@add_session.resume
def on_login_openai_regen(chat_id: int, message_id: int, cb_id: str) -> None:
    """重新生成 PKCE + 登录 URL，覆盖旧状态。"""
    state = states.get_state(chat_id)
    if not state or state.get("action") != "oa_openai_code":
        ui.answer_cb(cb_id, "登录会话已失效，请返回账户重试", show_alert=True)
        return
    on_login_openai_start(chat_id, message_id, cb_id, relogin=state["data"].get("relogin"))


def _extract_openai_code_and_state(text: str) -> tuple[str, str]:
    """从用户粘贴的内容里抽 code/state。

    支持三种形式：
      - 完整 URL：http://localhost:1455/auth/callback?code=xxx&state=yyy
      - 纯查询串：code=xxx&state=yyy
      - 单独 code#state（兼容 Claude 那条路径的习惯）
    """
    raw = (text or "").strip()
    if not raw:
        return "", ""
    # 情况 1: URL
    if raw.startswith("http://") or raw.startswith("https://"):
        try:
            parsed = urlparse(raw)
            q = parse_qs(parsed.query)
            return (q.get("code", [""])[0].strip(),
                    q.get("state", [""])[0].strip())
        except Exception:
            return "", ""
    # 情况 2: 查询串
    if "=" in raw and "code" in raw:
        q = parse_qs(raw.lstrip("?"))
        code = q.get("code", [""])[0].strip()
        st = q.get("state", [""])[0].strip()
        if code:
            return code, st
    # 情况 3: code#state
    if "#" in raw:
        code, _, st = raw.partition("#")
        return code.strip(), st.strip()
    # 情况 4: 只有 code
    return raw, ""


@add_session.resume
def on_login_openai_code_input(chat_id: int, text: str) -> None:
    state = states.pop_state(chat_id)
    relogin = ((state or {}).get("data") or {}).get("relogin")
    if not state or state.get("action") != "oa_openai_code":
        ui.send_result(chat_id, "❌ 登录会话已失效，请重新发起登录流程。",
                       **_login_nav(relogin))
        return
    data = state.get("data") or {}

    raw_callback = str(text or "").strip()
    is_callback_url = raw_callback.startswith(("http://", "https://"))
    if (
        is_callback_url
        and not oauth_control.openai_validate_callback_url(
            raw_callback, redirect_uri=str(data.get("redirect_uri") or "") or None,
        )
    ):
        ui.send_result(
            chat_id,
            "❌ 回调地址不是本次 OpenAI 登录使用的 "
            "<code>http://localhost:1455/auth/callback</code>，请重新发起登录流程。",
            **_login_nav(relogin),
        )
        return
    code, recv_state = _extract_openai_code_and_state(raw_callback)
    if not code:
        ui.send_result(chat_id, "❌ 没有抽到 code，请重新发起登录流程。",
                       **_login_nav(relogin))
        return
    # PKCE protects the code. Preserve the existing manual bare-code flow, but
    # whenever a callback/query supplies state, bind it to this TG login session.
    orig_state = str(data.get("state") or "")
    if is_callback_url and orig_state and not recv_state:
        ui.send_result(
            chat_id,
            "❌ 完整回调地址中缺少 state，请重新发起登录流程；"
            "如需手工输入，请只发送授权 code。",
            **_login_nav(relogin),
        )
        return
    if recv_state and orig_state and not secrets.compare_digest(recv_state, orig_state):
        ui.send_result(
            chat_id,
            f"❌ state 不匹配：收到 <code>{ui.escape_html(recv_state[:16])}...</code>，"
            f"期望 <code>{ui.escape_html(orig_state[:16])}...</code>。"
            "可能是会话错乱，请重新发起登录流程。",
            **_login_nav(relogin),
        )
        return

    verifier = data.get("code_verifier", "")
    try:
        tok = oauth_control.openai_exchange_code(code, verifier)
    except Exception as exc:
        ui.send_result(
            chat_id,
            _oauth_error_html(exc, provider="openai", operation="exchange_code"),
            **_login_nav(relogin),
        )
        return

    _finish_openai_add(chat_id, tok, source="login", **({"relogin": relogin} if relogin else {}))


@add_session.start("openai")
def on_set_rt_openai_start(chat_id: int, message_id: int, cb_id: str) -> None:
    ui.answer_cb(cb_id)
    states.set_state(chat_id, "oa_openai_rt")
    ui.edit(
        chat_id, message_id,
        "请粘贴 <b>refresh_token</b>（纯字符串即可，代理会立即用它刷新一次 "
        "token 并从 id_token 解出 email 等账户信息）：",
        reply_markup=ui.inline_kb([[ui.btn("❌ 取消", 'oa:add:openai')]]),
    )


@add_session.resume
def on_set_rt_openai_input(chat_id: int, text: str) -> None:
    state = states.pop_state(chat_id)
    if not state or state.get("action") != "oa_openai_rt":
        ui.send_result(chat_id, "❌ 输入会话已失效，请重新开始。", **_OA_NAV_OPENAI)
        return
    rt = (text or "").strip()
    # 宽松清洗：用户可能贴了 "refresh_token: xxx" 这类前缀
    m = re.search(r"([A-Za-z0-9_\-\.]{20,})", rt)
    rt_clean = m.group(1) if m else rt
    if not rt_clean or len(rt_clean) < 20:
        ui.send_result(chat_id,
                       "❌ refresh_token 过短或无法识别，请重新粘贴。",
                       **_OA_NAV_OPENAI)
        return
    try:
        tok = oauth_control.openai_refresh(rt_clean)
    except Exception as exc:
        ui.send_result(
            chat_id,
            _oauth_error_html(exc, provider="openai", operation="refresh_token"),
            **_OA_NAV_OPENAI,
        )
        return
    # refresh 响应里可能不带新的 refresh_token，回填用户输入的原 RT
    if not tok.get("refresh_token"):
        tok["refresh_token"] = rt_clean

    _finish_openai_add(chat_id, tok, source="rt")


def _openai_token_to_entry(tok: dict, *, fallback_email: str = "") -> tuple[dict, dict]:
    """token response → Parrot oauthAccounts entry。"""
    id_token = tok.get("id_token", "") or ""
    if not id_token:
        raise ValueError("token 响应缺少 id_token，无法识别账户")
    try:
        claims = oauth_control.openai_decode_id_token(id_token)
    except Exception as exc:
        raise ValueError(f"id_token 解码失败: {exc}") from exc

    info = oauth_control.openai_extract_user_info(claims)
    email = info.get("email") or tok.get("email") or fallback_email or ""
    if not email:
        email = f"unnamed-openai-{int(datetime.now().timestamp())}@local"

    expires_in = int(tok.get("expires_in", 28800))
    new_expired = (
        datetime.now(timezone.utc) + timedelta(seconds=expires_in)
    ).strftime("%Y-%m-%dT%H:%M:%SZ")

    workspace_id = tok.get("workspace_id") or info.get("workspace_id") or info.get("chatgpt_account_id", "")
    chatgpt_account_id = tok.get("chatgpt_account_id") or workspace_id or info.get("chatgpt_account_id", "")
    entry = {
        "email": email,
        "provider": "openai",
        "access_token": tok.get("access_token", ""),
        "refresh_token": tok.get("refresh_token", ""),
        "expired": new_expired,
        "last_refresh": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "type": "openai",
        "enabled": True,
        "disabled_reason": None,
        "disabled_until": None,
        "models": [],
        "id_token": id_token,
        "chatgpt_account_id": chatgpt_account_id,
        "workspace_id": workspace_id,
        "workspace_name": tok.get("workspace_name") or info.get("workspace_name", ""),
        "workspace_type": tok.get("workspace_type") or info.get("workspace_type", ""),
        "organization_id": tok.get("organization_id") or info.get("organization_id", ""),
        **{key: tok[key] for key in ("workspace_backend_origin", "account_routing_override")
           if key in tok},
        "plan_type": tok.get("plan_type") or info.get("plan_type", ""),
        "subscription_expires_at": tok.get("subscription_expires_at", ""),
    }
    meta = {
        "email": email,
        "expired": new_expired,
        "plan_type": entry.get("plan_type", ""),
        "subscription_expires_at": entry.get("subscription_expires_at", ""),
        "workspace_id": entry.get("workspace_id", ""),
        "workspace_name": entry.get("workspace_name", ""),
        "workspace_type": entry.get("workspace_type", ""),
    }
    return entry, meta



def _refresh_openai_rt_to_entry(refresh_token: str, *, email_hint: str = "",
                                workspace_id: str = "",
                                org_id: str = "") -> tuple[dict | None, dict | None, Exception | None]:
    """refresh_token → entry；失败时返回异常。"""
    try:
        kwargs = {"email": email_hint or None}
        if workspace_id:
            kwargs["workspace_id"] = workspace_id
        if org_id:
            kwargs["org_id"] = org_id
        tok = oauth_control.openai_refresh(refresh_token, **kwargs)
        if not tok.get("refresh_token"):
            tok["refresh_token"] = refresh_token
        entry, meta = _openai_token_to_entry(tok, fallback_email=email_hint)
        return entry, meta, None
    except Exception as exc:
        return None, None, exc


def _find_openai_account_by_email(email: str) -> dict | None:
    email = (email or "").strip()
    if not email:
        return None
    matches = [
        acc for acc in oauth_control.account_entries_snapshot()
        if oauth_control.provider_of_snapshot(acc) == "openai" and acc.get("email") == email
    ]
    return matches[0] if len(matches) == 1 else None


def _find_openai_account_by_identity(entry: dict) -> dict | None:
    """Find an existing OpenAI account by the full email+workspace identity."""
    email, workspace_id, chatgpt_account_id = _openai_identity_parts(entry)
    if not (workspace_id or chatgpt_account_id):
        return None
    for acc in oauth_control.account_entries_snapshot():
        if oauth_control.provider_of_snapshot(acc) != "openai":
            continue
        acc_email, acc_workspace_id, acc_chatgpt_account_id = _openai_identity_parts(acc)
        if (
            acc_email == email
            and acc_workspace_id == workspace_id
            and acc_chatgpt_account_id == chatgpt_account_id
        ):
            return acc
    return None


def _find_openai_existing_for_entry(entry: dict) -> dict | None:
    """Find existing OpenAI account for an incoming token entry.

    If the token exposes a workspace identity, email is display-only and must not
    be used as a duplicate key; same email can legitimately have Personal + Team
    workspaces. Email fallback is only for legacy/metadata-poor tokens that have
    no workspace/chatgpt account id.
    """
    if _openai_workspace_id(entry):
        return _find_openai_account_by_identity(entry)
    return _find_openai_account_by_email(entry.get("email", ""))


def _upsert_openai_account_entry(
    entry: dict, *, chat_id: int, preserve_existing_settings: bool = True,
) -> bool:
    """写入 OpenAI 账号。返回 True 表示替换既有账号，False 表示新增。"""
    # The authoritative identity writer already preserves account-local settings.
    # This compatibility helper is retained for existing callers, but no longer
    # edits oauthAccounts directly.
    return oauth_control.upsert_openai_account_entry(
        _management_context(chat_id), entry,
    )


def _save_openai_entry_with_duplicate_policy(
    entry: dict, *, chat_id: int,
) -> tuple[str, str]:
    """Compatibility helper for non-interactive callers; never overwrite a duplicate.

    Production Telegram paths stage duplicates through
    ``_persist_new_or_stage_overwrite``.  Keeping this helper fail-closed prevents
    old call sites/tests from reviving token-validity based skip/replace behavior.
    """
    context = _management_context(chat_id)
    if oauth_control.find_exact_identity(context, entry) is not None:
        return "duplicate", "需要用户确认覆盖"
    added = oauth_control.add_account_entry(context, entry)
    if added.get("status") != "added":
        return "duplicate", "需要用户确认覆盖"
    return "added", "新增"


def _finish_openai_add(chat_id: int, tok: dict, *, source: str, relogin=None) -> None:
    """共用保存路径：从 token 解 email/workspace → 按重复策略保存 → 回报。"""
    try:
        entry, meta = _openai_token_to_entry(tok)
        action = _persist_new_or_stage_overwrite(
            chat_id, entry, source=source, relogin=relogin,
        )
        if action == "staged":
            return
        action_msg = "新增"
    except Exception as exc:
        ui.send_result(
            chat_id,
            f"❌ 保存失败: <code>{ui.escape_html(safe_diagnostics.summary(exc, operation='oauth_management', stage='account_save'))[:500]}</code>",
            **_login_nav(relogin),
        )
        return

    quota_note = ""
    saved_acc = _find_openai_existing_for_entry(entry)
    if saved_acc is not None:
        saved_ak = _account_key(saved_acc)
        quota_row = oauth_control.quota_snapshot(saved_ak)
        try:
            usage_result = oauth_control.usage_from_quota_row(quota_row) if quota_row else None
        except Exception:
            usage_result = None
        if not isinstance(usage_result, dict):
            quota_note = "\n额度: <code>未获取成功，稍后可手动刷新</code>"
        else:
            parts = []
            for label, util in zip(("5h", "7d", "30d"), oauth_control.extract_utils_percent(usage_result)[:3]):
                if util is not None:
                    parts.append(f"{label} {util:.0f}%")
            quota_note = "\n额度: <code>" + ui.escape_html(" / ".join(parts) or "已获取") + "</code>"

    plan = openai_plan_label(meta.get("plan_type")) or "?"
    workspace = meta.get("workspace_name") or meta.get("workspace_type") or ""
    ws_line = f"工作区: <code>{ui.escape_html(workspace)}</code>\n" if workspace else ""
    sub_exp = meta.get("subscription_expires_at") or ""
    sub_line = f"订阅到期时间: <code>{_format_bjt(sub_exp)}</code>\n" if sub_exp else ""
    title = {
        "added": f"✅ {ui.provider_custom_emoji_html('openai')} <b>OpenAI OAuth 账户已添加</b>",
        "replaced": f"✅ {ui.provider_custom_emoji_html('openai')} <b>OpenAI OAuth 账户已更新</b>",
        "skipped": f"✅ {ui.provider_custom_emoji_html('openai')} <b>OpenAI OAuth 账户已存在</b>",
    }.get(action, f"✅ {ui.provider_custom_emoji_html('openai')} <b>OpenAI OAuth 账户已处理</b>")
    lb_hint = (
        "\n已加入负载均衡优先级队列末尾，如需调整请进入「负载均衡」。"
        if action == "added" and oauth_control.load_balancing_initialized() else ""
    )
    ui.send_result(
        chat_id,
        f"{title}\n\n"
        f"Email: <code>{ui.escape_html(meta.get('email') or entry.get('email') or '')}</code>\n"
        f"套餐计划: <code>{ui.escape_html(plan)}</code>\n"
        f"{sub_line}"
        f"{ws_line}"
        f"过期: <code>{_fmt_time_full(meta.get('expired'))}</code>{quota_note}\n"
        f"处理: <code>{ui.escape_html(action_msg)}</code>\n"
        f"来源: <code>{source}</code>{lb_hint}",
        **_login_nav(relogin),
    )


# ─── xAI / Grok OAuth 登录 ───────────────────────────────────────

_OA_NAV_XAI = {"back_label": "◀ 上一步", "back_callback": "oa:add:xai"}


def _build_xai_login_text_and_kb(url: str, *, relogin=None) -> tuple[str, dict]:
    redirect = oauth_control.xai_redirect_uri()
    text = (
        f"请在浏览器打开以下链接登录 {_provider_tag('xai', full=True)} 账号：\n\n"
        f"<a href=\"{ui.escape_html(url)}\">📱 点此打开登录页</a>\n\n"
        "👇 长按下方地址可复制：\n"
        f"<code>{ui.escape_html(url)}</code>\n\n"
        f"登录后浏览器会跳到 <code>{ui.escape_html(redirect)}?code=...&amp;state=...</code>"
        "（页面显示无法访问属正常，Parrot 不会监听这个端口）。\n"
        "请把 <b>地址栏里整段 URL</b> 复制发给我即可。\n\n"
        "<i>（登录会话 30 分钟内有效）</i>"
    )
    kb = ui.inline_kb([
        [ui.btn("🔄 重新生成登录地址", "oa:login:xai:regen")],
        [ui.btn("❌ 取消", _login_cancel(relogin))],
    ])
    return text + _login_hint(relogin), kb


@add_session.start("xai")
def on_login_xai_start(chat_id: int, message_id: int, cb_id: str, *, relogin=None) -> None:
    ui.answer_cb(cb_id)
    verifier, challenge = oauth_control.xai_pkce_generate()
    state = secrets.token_urlsafe(32)
    try:
        discovery = oauth_control.xai_discover()
        authorization_endpoint = discovery.get("authorization_endpoint") or oauth_control.xai_authorization_url()
        token_endpoint = discovery.get("token_endpoint") or oauth_control.xai_token_url()
        url = oauth_control.xai_build_login_url(
            challenge,
            state,
            authorization_endpoint=authorization_endpoint,
        )
    except Exception as exc:
        ui.send_result(
            chat_id,
            _oauth_error_html(exc, provider="xai", operation="discovery"),
            **_login_nav(relogin),
        )
        return

    states.set_state(chat_id, "oa_xai_code", {
        **({"relogin": relogin} if relogin else {}),
        "code_verifier": verifier,
        "state": state,
        "token_endpoint": token_endpoint,
        "redirect_uri": oauth_control.xai_redirect_uri(),
    })

    text, kb = _build_xai_login_text_and_kb(url, relogin=relogin)
    ui.edit(chat_id, message_id, text, reply_markup=kb)


@add_session.resume
def on_login_xai_regen(chat_id: int, message_id: int, cb_id: str) -> None:
    state = states.get_state(chat_id)
    if not state or state.get("action") != "oa_xai_code":
        ui.answer_cb(cb_id, "登录会话已失效，请返回账户重试", show_alert=True)
        return
    on_login_xai_start(chat_id, message_id, cb_id, relogin=state["data"].get("relogin"))


@add_session.resume
def on_login_xai_code_input(chat_id: int, text: str) -> None:
    state = states.pop_state(chat_id)
    relogin = ((state or {}).get("data") or {}).get("relogin")
    if not state or state.get("action") != "oa_xai_code":
        ui.send_result(chat_id, "❌ 登录会话已失效，请重新发起登录流程。", **_login_nav(relogin))
        return
    data = state.get("data") or {}
    code, recv_state = _extract_openai_code_and_state(text)
    if not code:
        ui.send_result(chat_id, "❌ 没有抽到 code，请重新发起登录流程。", **_login_nav(relogin))
        return
    orig_state = data.get("state", "")
    if recv_state and orig_state and recv_state != orig_state:
        ui.send_result(
            chat_id,
            f"❌ state 不匹配：收到 <code>{ui.escape_html(recv_state[:16])}...</code>，"
            f"期望 <code>{ui.escape_html(orig_state[:16])}...</code>。"
            "可能是会话错乱，请重新发起登录流程。",
            **_login_nav(relogin),
        )
        return
    try:
        tok = oauth_control.xai_exchange_code(
            code,
            data.get("code_verifier", ""),
            redirect_uri=data.get("redirect_uri") or oauth_control.xai_redirect_uri(),
            token_endpoint=data.get("token_endpoint") or oauth_control.xai_token_url(),
        )
    except Exception as exc:
        ui.send_result(
            chat_id,
            _oauth_error_html(exc, provider="xai", operation="exchange_code"),
            **_login_nav(relogin),
        )
        return

    _finish_xai_add(chat_id, tok, source="login", **({"relogin": relogin} if relogin else {}))


@add_session.start("xai")
def on_set_rt_xai_start(chat_id: int, message_id: int, cb_id: str) -> None:
    ui.answer_cb(cb_id)
    states.set_state(chat_id, "oa_xai_rt")
    ui.edit(
        chat_id, message_id,
        f"请粘贴 {_provider_tag('xai', full=True)} <b>refresh_token</b>（纯字符串即可，代理会立即刷新一次 "
        "token 并从 id_token 解出 email / subject）：",
        reply_markup=ui.inline_kb([[ui.btn("❌ 取消", 'oa:add:xai')]]),
    )


@add_session.resume
def on_set_rt_xai_input(chat_id: int, text: str) -> None:
    state = states.pop_state(chat_id)
    if not state or state.get("action") != "oa_xai_rt":
        ui.send_result(chat_id, "❌ 输入会话已失效，请重新开始。", **_OA_NAV_XAI)
        return
    rt = (text or "").strip()
    m = re.search(r"([A-Za-z0-9_\-\.]{20,})", rt)
    rt_clean = m.group(1) if m else rt
    if not rt_clean or len(rt_clean) < 20:
        ui.send_result(chat_id, "❌ refresh_token 过短或无法识别，请重新粘贴。", **_OA_NAV_XAI)
        return
    try:
        tok = oauth_control.xai_refresh(rt_clean)
    except Exception as exc:
        ui.send_result(
            chat_id,
            _oauth_error_html(exc, provider="xai", operation="refresh_token"),
            **_OA_NAV_XAI,
        )
        return
    if not tok.get("refresh_token"):
        tok["refresh_token"] = rt_clean
    _finish_xai_add(chat_id, tok, source="rt")


def _xai_token_to_entry(tok: dict, *, fallback_email: str = "") -> tuple[dict, dict]:
    id_token = tok.get("id_token", "") or ""
    info: dict = {}
    if id_token:
        try:
            info = oauth_control.xai_extract_user_info(oauth_control.xai_decode_id_token(id_token))
        except Exception as exc:
            raise ValueError(f"id_token 解码失败: {exc}") from exc

    email = tok.get("email") or info.get("email") or fallback_email or ""
    subject = tok.get("subject") or tok.get("sub") or info.get("subject") or ""
    if not email:
        email = f"unnamed-xai-{int(datetime.now().timestamp())}@local"

    expires_in = int(tok.get("expires_in", 3600) or 3600)
    new_expired = (
        datetime.now(timezone.utc) + timedelta(seconds=expires_in)
    ).strftime("%Y-%m-%dT%H:%M:%SZ")
    entry = {
        "email": email,
        "provider": "xai",
        "access_token": tok.get("access_token", ""),
        "refresh_token": tok.get("refresh_token", ""),
        "expired": new_expired,
        "last_refresh": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "type": "xai",
        "enabled": True,
        "disabled_reason": None,
        "disabled_until": None,
        "models": [],
        "id_token": id_token,
        "subject": subject,
        "sub": subject,
        "base_url": tok.get("base_url") or tok.get("baseUrl") or oauth_control.xai_api_base_url(),
        "token_endpoint": tok.get("token_endpoint") or oauth_control.xai_token_url(),
        "redirect_uri": tok.get("redirect_uri") or oauth_control.xai_redirect_uri(),
    }
    meta = {"email": email, "subject": subject, "expired": new_expired}
    return entry, meta


def _finish_xai_add(chat_id: int, tok: dict, *, source: str, relogin=None) -> None:
    try:
        entry, meta = _xai_token_to_entry(tok)
        ak = _account_key(entry)
        save_action = _persist_new_or_stage_overwrite(
            chat_id, entry, source=source, relogin=relogin,
        )
        if save_action == "staged":
            return
        existed = False
    except Exception as exc:
        ui.send_result(
            chat_id,
            f"❌ 保存失败: <code>{ui.escape_html(safe_diagnostics.summary(exc, operation='oauth_management', stage='account_save'))[:500]}</code>",
            **_login_nav(relogin),
        )
        return

    title = (f"✅ {ui.provider_custom_emoji_html('xai')} <b>Grok OAuth 账户已更新</b>" if existed
             else f"✅ {ui.provider_custom_emoji_html('xai')} <b>Grok OAuth 账户已添加</b>")
    lb_hint = (
        "\n已加入负载均衡优先级队列末尾，如需调整请进入「负载均衡」。"
        if not existed and oauth_control.load_balancing_initialized() else ""
    )
    subject_line = f"Subject: <code>{ui.escape_html(meta.get('subject') or '')}</code>\n" if meta.get("subject") else ""
    ui.send_result(
        chat_id,
        f"{title}\n\n"
        f"Email: <code>{ui.escape_html(meta.get('email') or entry.get('email') or '')}</code>\n"
        f"{subject_line}"
        f"过期: <code>{_fmt_time_full(meta.get('expired'))}</code>\n"
        "额度: <code>xAI 暂无已确认的零成本 quota 端点</code>\n"
        f"来源: <code>{ui.escape_html(source)}</code>{lb_hint}",
        **_login_nav(relogin),
    )


# ─── Antigravity / Google OAuth 登录 ───────────────────────────────

_OA_NAV_ANTIGRAVITY = {"back_label": "◀ 返回新增账户", "back_callback": "oa:add"}


def _build_antigravity_login_text_and_kb(url: str, *, relogin=None) -> tuple[str, dict]:
    redirect = (parse_qs(urlparse(url).query).get("redirect_uri") or [oauth_control.antigravity_redirect_uri()])[0]
    callback_help = (
        "登录后请复制官网页面显示的 <b>授权码</b> 发给我；不要转发给其他人。\n\n"
        if redirect == antigravity_provider.OFFICIAL_REDIRECT_URI else
        f"登录后浏览器会跳到 <code>{ui.escape_html(redirect)}?code=...&amp;state=...</code>"
        "（页面显示无法访问属正常，Parrot 不会监听这个端口）。\n"
        "请把 <b>地址栏里整段 URL</b> 复制发给我即可。\n\n"
    )
    text = (
        f"请在浏览器打开以下链接登录 {_provider_tag('antigravity', full=True)} 账号：\n\n"
        f"<a href=\"{ui.escape_html(url)}\">📱 点此打开登录页</a>\n\n"
        "👇 长按下方地址可复制：\n"
        f"<code>{ui.escape_html(url)}</code>\n\n"
        f"{callback_help}"
        "<i>（登录会话 30 分钟内有效）</i>"
    )
    kb = ui.inline_kb([
        [ui.btn("🔄 重新生成登录地址", "oa:login:antigravity:regen")],
        [ui.btn("❌ 取消", _login_cancel(relogin))],
    ])
    return text + _login_hint(relogin), kb


_ANTIGRAVITY_DISABLED_ALERT = "Antigravity OAuth 渠道开关已关闭，请先在「系统设置 → 渠道开关」中开启"


def _antigravity_oauth_channel_enabled() -> bool:
    section = oauth_control.config_snapshot().get("antigravityOAuth")
    return isinstance(section, dict) and section.get("enabled") is True


@add_session.start("antigravity")
def on_login_antigravity_start(chat_id: int, message_id: int, cb_id: str, *, relogin=None) -> None:
    if not _antigravity_oauth_channel_enabled():
        ui.answer_cb(cb_id, _ANTIGRAVITY_DISABLED_ALERT, show_alert=True)
        return
    ui.answer_cb(cb_id)
    verifier, challenge = oauth_control.antigravity_pkce_generate()
    state = secrets.token_urlsafe(32)
    redirect_uri = oauth_control.antigravity_redirect_uri()
    url = oauth_control.antigravity_build_login_url(
        state, code_challenge=challenge, redirect_uri=redirect_uri,
    )
    states.set_state(chat_id, "oa_antigravity_code", {
        **({"relogin": relogin} if relogin else {}),
        "state": state,
        "token_endpoint": oauth_control.antigravity_token_url(),
        "redirect_uri": redirect_uri,
        "code_verifier": verifier,
    })
    text, kb = _build_antigravity_login_text_and_kb(url, relogin=relogin)
    ui.edit(chat_id, message_id, text, reply_markup=kb)


@add_session.resume
def on_login_antigravity_regen(chat_id: int, message_id: int, cb_id: str) -> None:
    state = states.get_state(chat_id)
    if not state or state.get("action") != "oa_antigravity_code":
        ui.answer_cb(cb_id, "登录会话已失效，请返回账户重试", show_alert=True)
        return
    on_login_antigravity_start(chat_id, message_id, cb_id, relogin=state["data"].get("relogin"))


@add_session.resume
def on_login_antigravity_code_input(chat_id: int, text: str) -> None:
    state = states.pop_state(chat_id)
    relogin = ((state or {}).get("data") or {}).get("relogin")
    if not _antigravity_oauth_channel_enabled():
        ui.send_result(chat_id, f"🚫 {_ANTIGRAVITY_DISABLED_ALERT}", **_login_nav(relogin))
        return
    if not state or state.get("action") != "oa_antigravity_code":
        ui.send_result(chat_id, "❌ 登录会话已失效，请重新发起登录流程。", **_login_nav(relogin))
        return
    data = state.get("data") or {}
    code_only = bool(
        data.get("code_verifier")
        and data.get("redirect_uri") == antigravity_provider.OFFICIAL_REDIRECT_URI
        and re.fullmatch(r"[A-Za-z0-9_./+\-]+=*", text.strip())
    )
    try:
        parsed = {"code": text.strip()} if code_only else oauth_control.antigravity_parse_callback(text)
    except Exception as exc:
        ui.send_result(
            chat_id,
            f"❌ 没有抽到 code：<code>{ui.escape_html(safe_diagnostics.summary(exc, operation='oauth_management', stage='callback_parse'))[:300]}</code>",
            **_login_nav(relogin),
        )
        return
    code = parsed.get("code") or ""
    recv_state = parsed.get("state") or ""
    orig_state = data.get("state", "")
    if (
        not orig_state
        or (not recv_state and not code_only)
        or (recv_state and (
            # Generated states are ASCII; malformed Unicode is a mismatch,
            # not an exception from compare_digest after consuming the flow.
            not recv_state.isascii() or not orig_state.isascii()
            or not secrets.compare_digest(recv_state, orig_state)
        ))
    ):
        ui.send_result(
            chat_id,
            f"❌ state 不匹配：收到 <code>{ui.escape_html(recv_state[:16])}...</code>，"
            f"期望 <code>{ui.escape_html(orig_state[:16])}...</code>。"
            "可能是会话错乱，请重新发起登录流程。",
            **_login_nav(relogin),
        )
        return
    try:
        tok = oauth_control.antigravity_complete_login(
            code,
            code_verifier=data.get("code_verifier") or None,
            redirect_uri=data.get("redirect_uri") or oauth_control.antigravity_redirect_uri(),
            token_endpoint=data.get("token_endpoint") or oauth_control.antigravity_token_url(),
        )
    except Exception as exc:
        ui.send_result(
            chat_id,
            _oauth_error_html(exc, provider="antigravity", operation="exchange_code"),
            **_login_nav(relogin),
        )
        return
    _finish_antigravity_add(chat_id, tok, source="login", **({"relogin": relogin} if relogin else {}))


def _antigravity_token_to_entry(tok: dict) -> tuple[dict, dict]:
    email = str(tok.get("email") or "").strip()
    project_id = str(tok.get("project_id") or tok.get("projectId") or "").strip()
    if not email:
        raise ValueError("Antigravity 登录结果缺少 email")
    if not project_id:
        raise ValueError("Antigravity 登录结果缺少 project_id")
    expires_in = int(tok.get("expires_in", 3600) or 3600)
    new_expired = (
        datetime.now(timezone.utc) + timedelta(seconds=expires_in)
    ).strftime("%Y-%m-%dT%H:%M:%SZ")
    entry = {
        "email": email,
        "provider": "antigravity",
        "access_token": tok.get("access_token", ""),
        "refresh_token": tok.get("refresh_token", ""),
        "expired": new_expired,
        "last_refresh": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "type": "antigravity",
        "enabled": True,
        "disabled_reason": None,
        "disabled_until": None,
        "models": [],
        "project_id": project_id,
        "base_url": tok.get("base_url") or tok.get("baseUrl") or oauth_control.antigravity_api_base_url(),
        "token_endpoint": tok.get("token_endpoint") or oauth_control.antigravity_token_url(),
        "redirect_uri": tok.get("redirect_uri") or oauth_control.antigravity_redirect_uri(),
    }
    meta = {"email": email, "project_id": project_id, "expired": new_expired}
    return entry, meta


def _finish_antigravity_add(chat_id: int, tok: dict, *, source: str, relogin=None) -> None:
    try:
        entry, meta = _antigravity_token_to_entry(tok)
        save_action = _persist_new_or_stage_overwrite(
            chat_id, entry, source=source, relogin=relogin,
        )
        if save_action == "staged":
            return
        existed = False
    except Exception as exc:
        ui.send_result(
            chat_id,
            f"❌ 保存失败: <code>{ui.escape_html(safe_diagnostics.summary(exc, operation='oauth_management', stage='account_save'))[:500]}</code>",
            **_login_nav(relogin),
        )
        return

    title = (
        f"✅ {ui.provider_custom_emoji_html('antigravity')} <b>Antigravity OAuth 账户已更新</b>"
        if existed else
        f"✅ {ui.provider_custom_emoji_html('antigravity')} <b>Antigravity OAuth 账户已添加</b>"
    )
    lb_hint = (
        "\n已加入负载均衡优先级队列末尾，如需调整请进入「负载均衡」。"
        if not existed and oauth_control.load_balancing_initialized() else ""
    )
    ui.send_result(
        chat_id,
        f"{title}\n\n"
        f"Email: <code>{ui.escape_html(meta.get('email') or entry.get('email') or '')}</code>\n"
        f"Project: <code>{ui.escape_html(meta.get('project_id') or '')}</code>\n"
        f"过期: <code>{_fmt_time_full(meta.get('expired'))}</code>\n"
        "额度: <code>Credits 将在账户详情中刷新</code>\n"
        f"来源: <code>{ui.escape_html(source)}</code>{lb_hint}",
        **_login_nav(relogin),
    )


# ─── OpenAI 批量导入（Sub2API / CPA）───────────────────────────────

_OPENAI_IMPORT_LABELS = {
    "sub2api": "Sub2API",
    "cpa": "CPA",
}


@add_session.start("openai")
def on_import_openai_start(chat_id: int, message_id: int, cb_id: str, kind: str) -> None:
    kind = (kind or "").strip().lower()
    label = _OPENAI_IMPORT_LABELS.get(kind)
    if not label:
        ui.answer_cb(cb_id, "未知导入类型")
        return
    ui.answer_cb(cb_id)
    states.set_state(chat_id, "oa_openai_import", {"kind": kind})
    ui.edit(
        chat_id, message_id,
        f"<b>导入</b> {_provider_tag('openai')} <b>{label} 账户</b>\n\n"
        "请上传 <code>.zip</code> / <code>.json</code> 文件，或直接粘贴 JSON 文本。\n\n"
        "我会只提取 <code>email</code> 与 <code>refresh_token</code>，随后复用"
        f"「{ui.provider_tag('openai')} 粘贴 refresh_token」逻辑刷新并导入。\n\n"
        "<i>导入前会先展示识别到的邮箱列表，请确认后再写入配置。</i>",
        reply_markup=ui.inline_kb([[ui.btn("❌ 取消", "oa:import_cancel")]]),
    )


def _parse_openai_import_or_report(chat_id: int, kind: str, payload, *, filename: str = "") -> list[dict] | None:
    try:
        candidates = parse_openai_import_payload(kind, payload, filename=filename)
    except OpenAIImportParseError as exc:
        ui.send_result(
            chat_id,
            f"❌ 解析失败: <code>{ui.escape_html(safe_diagnostics.summary(exc, operation='oauth_management', stage='import_parse'))[:800]}</code>",
            back_label="◀ 返回新增账户", back_callback="oa:add",
        )
        return None
    except Exception as exc:
        ui.send_result(
            chat_id,
            f"❌ 解析失败: <code>{ui.escape_html(safe_diagnostics.summary(exc, operation='oauth_management', stage='import_parse'))[:800]}</code>",
            back_label="◀ 返回新增账户", back_callback="oa:add",
        )
        return None
    return [c.as_state_item() for c in candidates]


def _show_openai_import_preview(chat_id: int, kind: str, items: list[dict]) -> None:
    label = _OPENAI_IMPORT_LABELS.get(kind, kind.upper())
    states.set_state(chat_id, "oa_openai_import_confirm", {"kind": kind, "items": items})
    lines = [f"<b>导入</b> {_provider_tag('openai')} <b>{label} 账户</b>", "", "当前识别到："]
    max_show = 30
    for i, item in enumerate(items[:max_show], 1):
        email = item.get("email") or "?"
        source = item.get("source") or ""
        suffix = f" <i>({ui.escape_html(source)})</i>" if source and len(items) <= 10 else ""
        lines.append(f"{i}. <code>{ui.escape_html(email)}</code>{suffix}")
    if len(items) > max_show:
        lines.append(f"... 另有 {len(items) - max_show} 个")
    lines.extend(["", "是否立即导入？"])
    ui.send(
        chat_id,
        "\n".join(lines),
        reply_markup=ui.inline_kb([
            [ui.btn("❌ 取消", "oa:import_cancel"), ui.btn("✅ 导入", "oa:import_exec")],
        ]),
    )


@add_session.resume
def on_import_openai_text_input(chat_id: int, text: str) -> None:
    state = states.get_state(chat_id)
    data = (state.get("data") or {}) if state else {}
    kind = data.get("kind", "")
    if kind not in _OPENAI_IMPORT_LABELS:
        states.pop_state(chat_id)
        ui.send_result(chat_id, "❌ 导入会话已失效，请重新开始。", **_OA_NAV_OPENAI)
        return
    items = _parse_openai_import_or_report(chat_id, kind, text or "", filename="pasted-json")
    if items is None:
        return
    _show_openai_import_preview(chat_id, kind, items)


@add_session.resume
def on_import_openai_document_input(chat_id: int, msg: dict) -> None:
    state = states.get_state(chat_id)
    data = (state.get("data") or {}) if state else {}
    kind = data.get("kind", "")
    if kind not in _OPENAI_IMPORT_LABELS:
        states.pop_state(chat_id)
        ui.send_result(chat_id, "❌ 导入会话已失效，请重新开始。", **_OA_NAV_OPENAI)
        return
    doc = msg.get("document") or {}
    file_id = doc.get("file_id") or ""
    filename = doc.get("file_name") or ""
    if not file_id:
        ui.send_result(chat_id, "❌ 没有拿到文件 ID，请重新上传。", **_OA_NAV_OPENAI)
        return
    try:
        payload, tg_path = ui.download_file(file_id, max_bytes=10 * 1024 * 1024)
    except Exception as exc:
        ui.send_result(
            chat_id,
            f"❌ 文件下载失败: <code>{ui.escape_html(safe_diagnostics.summary(exc, operation='oauth_management', stage='file_download'))[:500]}</code>",
            **_OA_NAV_OPENAI,
        )
        return
    if not filename:
        filename = tg_path.rsplit("/", 1)[-1] or "uploaded-file"
    items = _parse_openai_import_or_report(chat_id, kind, payload, filename=filename)
    if items is None:
        return
    _show_openai_import_preview(chat_id, kind, items)


def on_import_openai_cancel(chat_id: int, message_id: int, cb_id: str) -> None:
    states.pop_state(chat_id)
    on_add_openai(chat_id, message_id, cb_id)


def _format_import_error(exc: Exception | None) -> str:
    if exc is None:
        return "未知错误"
    return safe_diagnostics.summary(exc, operation="oauth_management", stage="import_validate")[:240]


def _stage_openai_import_candidates(items: list[dict]) -> dict:
    """Refresh/classify candidates without persistent writes."""
    staged = {"new": [], "duplicate": [], "failed": []}
    seen: set[str] = set()
    for item in items:
        hint, rt = str(item.get("email") or "").strip(), str(item.get("refresh_token") or "").strip()
        if not rt:
            staged["failed"].append((hint or "?", "缺少 refresh_token")); continue
        entry, meta, error = _refresh_openai_rt_to_entry(rt, email_hint=hint)
        if entry is None:
            staged["failed"].append((hint or "?", _format_import_error(error))); continue
        if not _openai_workspace_id(entry):
            staged["failed"].append((entry.get("email") or hint or "?", "token 缺少 canonical workspace identity")); continue
        key = _account_key(entry)
        if key in seen:
            staged["failed"].append((entry.get("email") or hint or "?", "同批 canonical identity 重复，已去重")); continue
        seen.add(key)
        record = {"account_key": key, "entry": entry, "meta": meta}
        staged["duplicate" if oauth_control.find_exact_identity_snapshot(entry) else "new"].append(record)
    return staged


def _commit_staged_openai_import(staged: dict, *, chat_id: int) -> dict:
    context = _management_context(chat_id)
    result = {"added": [], "replaced": [], "failed": list(staged.get("failed") or []), "model_sync_keys": []}
    for record in staged.get("new") or []:
        entry = record["entry"]
        added = oauth_control.add_account_entry(
            context, entry, defer_post_save=True,
        )
        if added.get("status") != "added":
            result["failed"].append((entry.get("email") or "?", "账户已并发出现，请重新导入确认")); continue
        result["added"].append(entry.get("email") or "?")
        result["model_sync_keys"].append(record["account_key"])
        _fetch_and_save_usage_sync(
            record["account_key"], chat_id=chat_id,
            email=entry.get("email") or "",
        )
    for record in staged.get("duplicate") or []:
        entry = record["entry"]
        replacement = oauth_control.replace_account_entry(
            context, record["account_key"], entry, defer_post_save=True,
        )
        if replacement.get("status") != "replaced":
            result["failed"].append((entry.get("email") or "?", "目标账户已变化，请重新导入确认")); continue
        result["replaced"].append(entry.get("email") or "?")
        result["model_sync_keys"].append(record["account_key"])
        _fetch_and_save_usage_sync(
            record["account_key"], chat_id=chat_id,
            email=entry.get("email") or "",
        )
    return result


def _wait_import_model_sync(chat_id: int, message_id: int, result: dict) -> None:
    keys = list(dict.fromkeys(result.get("model_sync_keys") or []))
    if not keys:
        result["model_sync"] = {"success": 0, "failed": 0, "background": 0}
        return
    ui.edit(
        chat_id, message_id,
        f"🔄 <b>正在同步模型，请稍候…</b>\n\n类型: <code>OpenAI</code>\n"
        f"进度: <code>0 / {len(keys)}</code>（最多并发 3）",
    )
    context = _management_context(chat_id)
    futures = []
    for key in keys:
        post_save = oauth_control.start_post_save_model_sync(context, key)
        future = post_save.get("model_sync_future")
        if future is None:
            launch_error = post_save.get("model_sync_error")
            if isinstance(launch_error, BaseException):
                raise launch_error
            raise RuntimeError(str(launch_error or "model sync did not start"))
        futures.append(future)
    done, pending = concurrent.futures.wait(
        futures, timeout=oauth_control.model_sync_foreground_timeout_seconds(),
    )
    success = failed = 0
    for future in done:
        try:
            refresh = future.result()
            if refresh.get("action") == "updated" and int(refresh.get("models") or 0) > 0:
                success += 1
            else:
                failed += 1
        except Exception:
            failed += 1
    result["model_sync"] = {"success": success, "failed": failed, "background": len(pending)}


def _render_openai_import_result(chat_id: int, message_id: int, label: str, result: dict) -> None:
    if "model_sync" not in result and result.get("model_sync_keys"):
        ui.edit(
            chat_id, message_id,
            f"🔄 <b>正在同步模型，请稍候…</b>\n\n类型: <code>OpenAI</code>\n"
            f"进度: <code>0 / {len(set(result.get('model_sync_keys') or []))}</code>（最多并发 3）",
        )
        def finish_import_sync() -> None:
            _wait_import_model_sync(chat_id, message_id, result)
            _render_openai_import_result(chat_id, message_id, label, result)
        threading.Thread(
            target=finish_import_sync, daemon=True, name="oauth-import-model-sync-ui",
        ).start()
        return
    if "model_sync" not in result:
        result["model_sync"] = {"success": 0, "failed": 0, "background": 0}
    failed = result.get("failed") or []
    lines = [f"<b>导入</b> {_provider_tag('openai')} <b>{label} 账户完成</b>", "",
             f"✅ 新增 {len(result.get('added') or [])} 个", f"🔁 覆盖 {len(result.get('replaced') or [])} 个",
             f"❌ 失败 {len(failed)} 个"]
    sync = result.get("model_sync") or {}
    lines.append(
        f"模型同步：成功 {int(sync.get('success') or 0)}，失败 {int(sync.get('failed') or 0)}，"
        f"后台继续 {int(sync.get('background') or 0)}"
    )
    lines += [f"• <code>{ui.escape_html(str(e))}</code>：{ui.escape_html(str(m))}" for e, m in failed[:20]]
    ui.edit(chat_id, message_id, "\n".join(lines), reply_markup=ui.inline_kb([[ui.btn("◀ 返回 OAuth 列表", "menu:oauth")]]))


@add_session.resume
def on_import_openai_exec(chat_id: int, message_id: int, cb_id: str) -> None:
    state = states.pop_state(chat_id)
    if not state or state.get("action") != "oa_openai_import_confirm":
        ui.answer_cb(cb_id, "导入会话已失效", show_alert=True); return
    data = state.get("data") or {}; kind = data.get("kind", ""); items = list(data.get("items") or [])
    label = _OPENAI_IMPORT_LABELS.get(kind, kind.upper())
    if not items:
        ui.answer_cb(cb_id, "没有可导入账号", show_alert=True); return
    ui.answer_cb(cb_id, "正在解析候选…")
    staged = _stage_openai_import_candidates(items)
    if staged["duplicate"]:
        nonce = secrets.token_urlsafe(12)
        states.set_state(chat_id, "oa_openai_import_overwrite_confirm", {"nonce": nonce, "kind": kind, "staged": staged})
        ui.edit(chat_id, message_id,
                f"<b>{label} 导入二次确认</b>\n\n新增 <b>{len(staged['new'])}</b>、覆盖 <b>{len(staged['duplicate'])}</b>、失败 <b>{len(staged['failed'])}</b>。\n取消将整批零写入。是否提交？",
                reply_markup=ui.inline_kb([[ui.btn("✅ 提交", f"oa:import_overwrite:confirm:{nonce}"), ui.btn("❌ 取消", f"oa:import_overwrite:cancel:{nonce}")]]))
        return
    _render_openai_import_result(
        chat_id, message_id, label,
        _commit_staged_openai_import(staged, chat_id=chat_id),
    )


@add_session.resume
def on_import_openai_overwrite(chat_id: int, message_id: int, cb_id: str, nonce: str, *, confirm: bool) -> None:
    state = states.get_state(chat_id)
    data = (state.get("data") or {}) if state and state.get("action") == "oa_openai_import_overwrite_confirm" else {}
    if not data or not secrets.compare_digest(str(data.get("nonce") or ""), str(nonce or "")):
        ui.answer_cb(cb_id, "导入确认已失效，请重新导入", show_alert=True); return
    states.pop_state(chat_id)
    if not confirm:
        ui.answer_cb(cb_id, "已取消，整批未写入")
        ui.edit(chat_id, message_id, "✅ 已取消导入，所有候选均未写入。", reply_markup=ui.inline_kb([[ui.btn("◀ 返回新增账户", "oa:add")]])); return
    result = _commit_staged_openai_import(
        data.get("staged") or {}, chat_id=chat_id,
    )
    label = _OPENAI_IMPORT_LABELS.get(data.get("kind", ""), str(data.get("kind") or "").upper())
    ui.answer_cb(cb_id, "导入完成")
    _render_openai_import_result(chat_id, message_id, label, result)


# ─── 移除失效账户 ─────────────────────────────────────────────────

def _invalid_accounts() -> list[dict]:
    return [
        a for a in oauth_control.account_entries_snapshot()
        if (a.get("email") or oauth_control.provider_of_snapshot(a) in {"workbuddy", "zhipu", "qoder"}) and a.get("disabled_reason") == "auth_error"
    ]


def _invalid_select_token(account_key: str) -> str:
    return ui.register_code(account_key)


def _invalid_account_keys() -> list[str]:
    return [_account_key(a) for a in _invalid_accounts()]


def _render_invalid_remove(chat_id: int, message_id: int, *, selected: set[str] | None = None) -> None:
    selected = set(selected or set())
    invalid = _invalid_accounts()
    selected &= {_account_key(a) for a in invalid}

    lines = [
        "<b>移除失效账户</b>",
        "",
        "请在下方选择要移除的失效账户",
    ]
    rows: list[list[dict]] = []
    if not invalid:
        lines.append("")
        lines.append("当前没有认证失效账户。")
    else:
        for idx, acc in enumerate(invalid, 1):
            ak = _account_key(acc)
            email = _account_display(acc) if oauth_control.provider_of_snapshot(acc) in {"workbuddy", "qoder"} else acc.get("email") or "?"
            mark = "✅ " if ak in selected else "☐ "
            lines.append(f"{idx}. <code>{ui.escape_html(email)}</code>")
            rows.append([ui.btn(f"{mark}{email}", f"oa:invalid:toggle:{_invalid_select_token(ak)}")])

    rows.append([
        ui.btn("全部移除", "oa:invalid:remove_all"),
        ui.btn("移除选中", "oa:invalid:remove_selected"),
    ])
    rows.append([
        ui.btn("返回主菜单", "menu:main"),
        ui.btn("返回账户管理", "menu:oauth"),
    ])
    states.set_state(chat_id, "oa_invalid_remove", {"selected": sorted(selected)})
    ui.edit(chat_id, message_id, "\n".join(lines), reply_markup=ui.inline_kb(rows))


def on_invalid_remove_start(chat_id: int, message_id: int, cb_id: str) -> None:
    ui.answer_cb(cb_id)
    _render_invalid_remove(chat_id, message_id, selected=set())


def on_invalid_remove_toggle(chat_id: int, message_id: int, cb_id: str, short: str) -> None:
    ak = _account_key_from_short(short)
    if ak is None:
        ui.answer_cb(cb_id, "短码已失效")
        return
    if ak not in set(_invalid_account_keys()):
        ui.answer_cb(cb_id, "该账户已不在失效列表")
        _render_invalid_remove(chat_id, message_id, selected=set())
        return
    state = states.get_state(chat_id) or {}
    selected = set((state.get("data") or {}).get("selected") or [])
    if ak in selected:
        selected.remove(ak)
        ui.answer_cb(cb_id, "已取消选择")
    else:
        selected.add(ak)
        ui.answer_cb(cb_id, "已选择")
    _render_invalid_remove(chat_id, message_id, selected=selected)


def _delete_accounts_by_keys(keys: list[str], *, chat_id: int = 0) -> tuple[int, list[str]]:
    context = _management_context(chat_id)
    deleted = 0
    failed: list[str] = []
    for ak in keys:
        acc = oauth_control.account_snapshot(ak)
        email = (acc or {}).get("email") or _split_ak(ak)[1]
        try:
            oauth_control.delete_account(context, ak)
            deleted += 1
        except Exception as exc:
            failed.append(f"{email}: {exc}")
    return deleted, failed


def on_invalid_remove_exec(chat_id: int, message_id: int, cb_id: str, *, all_items: bool) -> None:
    invalid_keys = _invalid_account_keys()
    if all_items:
        targets = invalid_keys
    else:
        state = states.get_state(chat_id) or {}
        selected = set((state.get("data") or {}).get("selected") or [])
        valid = set(invalid_keys)
        targets = [ak for ak in invalid_keys if ak in selected and ak in valid]

    if not targets:
        ui.answer_cb(cb_id, "没有选择可移除的失效账户", show_alert=True)
        return

    ui.answer_cb(cb_id, "正在移除…")
    deleted, failed = _delete_accounts_by_keys(targets, chat_id=chat_id)
    states.pop_state(chat_id)

    lines = ["<b>移除失效账户完成</b>", "", f"✅ 已移除 {deleted} 个"]
    if failed:
        lines.append(f"❌ 失败 {len(failed)} 个")
        for item in failed[:20]:
            lines.append(f"• <code>{ui.escape_html(item)}</code>")
        if len(failed) > 20:
            lines.append(f"• ... 另有 {len(failed) - 20} 个")
    ui.edit(
        chat_id, message_id,
        "\n".join(lines),
        reply_markup=ui.inline_kb([
            [ui.btn("返回主菜单", "menu:main"), ui.btn("返回账户管理", "menu:oauth")],
        ]),
    )


# ─── 路由分发 ─────────────────────────────────────────────────────

def on_clear_all_errors(chat_id: int, message_id: int, cb_id: str, page: int = 1, filter_key: str = _FILTER_ALL) -> None:
    """清除所有 OAuth 账户的模型冷却（按 oauth: 前缀批量 clear）。"""
    cleared = oauth_control.clear_all_errors(_management_context(chat_id))
    ui.answer_cb(cb_id, f"已清除 {cleared} 个账户的冷却")
    show(chat_id, message_id, page=page, filter_key=filter_key)


def _redirect_legacy_cursor_callback(
    chat_id: int, message_id: int, cb_id: str, data: str,
) -> bool:
    if not data.startswith("oa:cursor_"):
        return False
    if not ui.is_admin(chat_id):
        ui.answer_cb(cb_id, "⛔ 无权限", show_alert=True)
        return True
    account_key = ""
    if data.startswith(("oa:cursor_model:", "oa:cursor_maxctx:")):
        payload = data.split(":", 2)[2]
        ref = payload.split(":", 1)[0]
        resolved = _resolve_cursor_model_ref(ref)
        if resolved is not None:
            account_key = resolved[0]
    else:
        payload = data.split(":", 2)[2] if data.count(":") >= 2 else ""
        short = payload.split(":", 1)[0]
        account_key = _account_key_from_short(short) or ""
        if not account_key:
            state = _cursor_disable_state(chat_id) or {}
            account_key = str(state.get("account_key") or "")
    account = oauth_control.account_snapshot(account_key) if account_key else None
    if account is None:
        ui.answer_cb(cb_id, "Cursor 页面已过期", show_alert=True)
        return True
    from . import model_center_menu
    short = ui.register_code(account_key)
    model_center_menu.open_source(
        chat_id, message_id, cb_id,
        source_type="oauth",
        source_id=oauth_control.account_id_from_entry(account),
        origin=f"oa:view:{short}:1:all",
    )
    return True


def handle_callback(chat_id: int, message_id: int, cb_id: str, data: str) -> bool:
    add_session.before_callback(chat_id, data)
    if data == "oa:add:proxy":
        add_session.show_picker(chat_id, message_id, cb_id)
        return True
    if data.startswith("oa:add_proxy:"):
        add_session.select(chat_id, message_id, cb_id, data[len("oa:add_proxy:"):])
        return True
    if zhipu_menu.handle_callback(chat_id, message_id, cb_id, data):
        return True
    if workbuddy_menu.handle_callback(chat_id, message_id, cb_id, data):
        return True
    if qoder_menu.handle_callback(chat_id, message_id, cb_id, data):
        return True
    if data == "menu:oauth":
        show(chat_id, message_id, cb_id)
        return True
    if data == "oa:settings":
        on_settings(chat_id, message_id, cb_id)
        return True
    if data == "oa:usage_mode:toggle":
        on_toggle_usage_display_mode(chat_id, message_id, cb_id)
        return True
    if data == "oa:cch_toggle":
        on_toggle_cch_mode(chat_id, message_id, cb_id)
        return True
    if data == "oa:antigravity_tls_toggle":
        on_toggle_antigravity_tls_fingerprint(chat_id, message_id, cb_id)
        return True
    if data == "oa:progress_bar:toggle":
        on_toggle_quota_progress_bar(chat_id, message_id, cb_id)
        return True
    if data == "oa:quota":
        on_quota_menu(chat_id, message_id, cb_id)
        return True
    if data == "oa:quota_toggle":
        on_quota_toggle(chat_id, message_id, cb_id)
        return True
    if data == "oa:edit:quota_interval":
        on_edit_quota_interval(chat_id, message_id, cb_id)
        return True
    if data == "oa:edit:quota_threshold":
        on_edit_quota_threshold(chat_id, message_id, cb_id)
        return True
    if data == "oa:refresh_all" or data.startswith("oa:refresh_all:"):
        page, filter_key = _parse_page_filter(data[len("oa:refresh_all:"):] if data.startswith("oa:refresh_all:") else "")
        on_refresh_all(chat_id, message_id, cb_id, page=page, filter_key=filter_key)
        return True
    if data.startswith("oa:page:"):
        payload = data.split(":", 2)[2]
        if payload == "noop":
            ui.answer_cb(cb_id, "当前页")
            return True
        page, filter_key = _parse_page_filter(payload)
        show(chat_id, message_id, cb_id, page=page, filter_key=filter_key)
        return True
    if data.startswith("oa:sort:"):
        page, filter_key = _parse_page_filter(data.split(":", 2)[2])
        on_sort_start(chat_id, message_id, cb_id, page=page, filter_key=filter_key)
        return True
    if data.startswith("oa:sort_sel:"):
        on_sort_select(chat_id, message_id, cb_id, data.split(":", 2)[2])
        return True
    if data.startswith("oa:sort_mv:"):
        on_sort_move(chat_id, message_id, cb_id, data.split(":", 2)[2])
        return True
    if data == "oa:sort_reset":
        on_sort_reset(chat_id, message_id, cb_id)
        return True
    if data == "oa:sort_save":
        on_sort_save(chat_id, message_id, cb_id)
        return True
    if data == "oa:sort_cancel":
        on_sort_cancel(chat_id, message_id, cb_id)
        return True
    if data == "oa:clear_all_errors" or data.startswith("oa:clear_all_errors:"):
        page, filter_key = _parse_page_filter(data[len("oa:clear_all_errors:"):] if data.startswith("oa:clear_all_errors:") else "")
        on_clear_all_errors(chat_id, message_id, cb_id, page=page, filter_key=filter_key)
        return True
    if data == "oa:add":
        on_add_menu(chat_id, message_id, cb_id)
        return True
    if data == "oa:add:claude":
        on_add_claude(chat_id, message_id, cb_id)
        return True
    if data == "oa:add:openai":
        on_add_openai(chat_id, message_id, cb_id)
        return True
    if data == "oa:add:xai":
        on_add_xai(chat_id, message_id, cb_id)
        return True
    if data == "oa:add:workbuddy":
        on_add_workbuddy(chat_id, message_id, cb_id)
        return True
    if data == "oa:login":
        on_login_start(chat_id, message_id, cb_id)
        return True
    if data == "oa:set_json":
        on_set_json_start(chat_id, message_id, cb_id)
        return True
    if data == "oa:login:cursor":
        on_login_cursor_start(chat_id, message_id, cb_id)
        return True
    if data == "oa:login:cursor:done":
        on_login_cursor_done(chat_id, message_id, cb_id)
        return True
    if data == "oa:login:openai":
        on_login_openai_start(chat_id, message_id, cb_id)
        return True
    if data == "oa:login:openai:regen":
        on_login_openai_regen(chat_id, message_id, cb_id)
        return True
    if data == "oa:set_rt:openai":
        on_set_rt_openai_start(chat_id, message_id, cb_id)
        return True
    if data == "oa:login:xai":
        on_login_xai_start(chat_id, message_id, cb_id)
        return True
    if data == "oa:login:xai:regen":
        on_login_xai_regen(chat_id, message_id, cb_id)
        return True
    if data == "oa:set_rt:xai":
        on_set_rt_xai_start(chat_id, message_id, cb_id)
        return True
    if data == "oa:login:antigravity":
        on_login_antigravity_start(chat_id, message_id, cb_id)
        return True
    if data == "oa:login:antigravity:regen":
        on_login_antigravity_regen(chat_id, message_id, cb_id)
        return True
    if data.startswith("oa:import:"):
        on_import_openai_start(chat_id, message_id, cb_id, data.rsplit(":", 1)[-1])
        return True
    if data == "oa:import_cancel":
        on_import_openai_cancel(chat_id, message_id, cb_id)
        return True
    if data == "oa:import_exec":
        on_import_openai_exec(chat_id, message_id, cb_id)
        return True
    if data.startswith("oa:import_overwrite:confirm:"):
        on_import_openai_overwrite(chat_id, message_id, cb_id, data.rsplit(":", 1)[-1], confirm=True)
        return True
    if data.startswith("oa:import_overwrite:cancel:"):
        on_import_openai_overwrite(chat_id, message_id, cb_id, data.rsplit(":", 1)[-1], confirm=False)
        return True
    if data.startswith("oa:overwrite:confirm:"):
        on_oauth_overwrite_confirm(chat_id, message_id, cb_id, data.rsplit(":", 1)[-1])
        return True
    if data.startswith("oa:overwrite:cancel:"):
        on_oauth_overwrite_cancel(chat_id, message_id, cb_id, data.rsplit(":", 1)[-1])
        return True
    if data == "oa:invalid:list":
        on_invalid_remove_start(chat_id, message_id, cb_id)
        return True
    if data.startswith("oa:invalid:toggle:"):
        on_invalid_remove_toggle(chat_id, message_id, cb_id, data.split(":", 3)[3])
        return True
    if data == "oa:invalid:remove_all":
        on_invalid_remove_exec(chat_id, message_id, cb_id, all_items=True)
        return True
    if data == "oa:invalid:remove_selected":
        on_invalid_remove_exec(chat_id, message_id, cb_id, all_items=False)
        return True

    if data.startswith("oa:relogin_cancel:"):
        _return_from_relogin(chat_id, message_id, cb_id, data.split(":", 2)[2])
        return True
    if data.startswith("oa:relogin:"):
        short, page, filter_key = _split_short_page_filter(data.split(":", 2)[2])
        on_relogin(chat_id, message_id, cb_id, short, page, filter_key)
        return True
    if data.startswith("oa:view:"):
        short, page, filter_key = _split_short_page_filter(data.split(":", 2)[2])
        on_view(chat_id, message_id, cb_id, short, page=page, filter_key=filter_key)
        return True
    if data.startswith("oa:refresh_token:"):
        short, page, filter_key = _split_short_page_filter(data.split(":", 2)[2])
        on_refresh_token(chat_id, message_id, cb_id, short, page=page, filter_key=filter_key)
        return True
    if data.startswith("oa:refresh_usage:"):
        short, page, filter_key = _split_short_page_filter(data.split(":", 2)[2])
        on_refresh_usage(chat_id, message_id, cb_id, short, page=page, filter_key=filter_key)
        return True
    if data.startswith("oa:cursor_models:"):
        on_cursor_models(chat_id, message_id, cb_id, data.split(":", 2)[2])
        return True
    if data.startswith("oa:cursor_disable:"):
        on_cursor_disable_start(chat_id, message_id, cb_id, data.split(":", 2)[2])
        return True
    if data.startswith("oa:cursor_dis_sel:"):
        on_cursor_disable_select(chat_id, message_id, cb_id, data.split(":", 2)[2])
        return True
    if data == "oa:cursor_dis_all" or data.startswith("oa:cursor_dis_all:"):
        payload = data.split(":", 2)[2] if data.startswith("oa:cursor_dis_all:") else ""
        on_cursor_disable_set_all(
            chat_id, message_id, cb_id, selected_all=True, payload=payload,
        )
        return True
    if data == "oa:cursor_dis_clear" or data.startswith("oa:cursor_dis_clear:"):
        payload = data.split(":", 2)[2] if data.startswith("oa:cursor_dis_clear:") else ""
        on_cursor_disable_set_all(
            chat_id, message_id, cb_id, selected_all=False, payload=payload,
        )
        return True
    if data == "oa:cursor_dis_save" or data.startswith("oa:cursor_dis_save:"):
        payload = data.split(":", 2)[2] if data.startswith("oa:cursor_dis_save:") else ""
        on_cursor_disable_save(chat_id, message_id, cb_id, payload)
        return True
    if data == "oa:cursor_dis_cancel" or data.startswith("oa:cursor_dis_cancel:"):
        payload = data.split(":", 2)[2] if data.startswith("oa:cursor_dis_cancel:") else ""
        on_cursor_disable_cancel(chat_id, message_id, cb_id, payload)
        return True
    if data.startswith("oa:cursor_model:"):
        on_cursor_model_detail(chat_id, message_id, cb_id, data.split(":", 2)[2])
        return True
    if data.startswith("oa:cursor_maxctx:"):
        on_cursor_max_context_toggle(chat_id, message_id, cb_id, data.split(":", 2)[2])
        return True
    if data.startswith("oa:clear_errors:"):
        short, page, filter_key = _split_short_page_filter(data.split(":", 2)[2])
        on_clear_errors(chat_id, message_id, cb_id, short, page=page, filter_key=filter_key)
        return True
    if data.startswith(("oa:claude_reset_ask:", "oa:claude_reset_confirm:", "oa:claude_reset_execute:")):
        from . import claude_reset_menu
        action, payload = data.split(":", 2)[1:]
        short, page, filter_key = _split_short_page_filter(payload)
        handler = {"claude_reset_ask": claude_reset_menu.ask,
                   "claude_reset_confirm": claude_reset_menu.confirm,
                   "claude_reset_execute": claude_reset_menu.execute}[action]
        handler(chat_id, message_id, cb_id, short, page=page, filter_key=filter_key)
        return True
    if data.startswith("oa:credits:"):
        short, page, filter_key = _split_short_page_filter(data.split(":", 2)[2])
        on_toggle_credits(chat_id, message_id, cb_id, short, page=page, filter_key=filter_key)
        return True
    if data.startswith("oa:reset_quota_ask:"):
        short, page, filter_key = _split_short_page_filter(data.split(":", 2)[2])
        on_reset_quota_ask(chat_id, message_id, cb_id, short, page=page, filter_key=filter_key)
        return True
    if data.startswith("oa:reset_quota_confirm:"):
        short, page, filter_key = _split_short_page_filter(data.split(":", 2)[2])
        on_reset_quota_confirm(chat_id, message_id, cb_id, short, page=page, filter_key=filter_key)
        return True
    if data.startswith("oa:reset_quota:"):
        short, page, filter_key = _split_short_page_filter(data.split(":", 2)[2])
        on_reset_quota(chat_id, message_id, cb_id, short, page=page, filter_key=filter_key)
        return True
    if data.startswith("oa:clear_affinity:"):
        short, page, filter_key = _split_short_page_filter(data.split(":", 2)[2])
        on_clear_affinity(chat_id, message_id, cb_id, short, page=page, filter_key=filter_key)
        return True
    if data.startswith("oa:toggle:"):
        short, page, filter_key = _split_short_page_filter(data.split(":", 2)[2])
        on_toggle(chat_id, message_id, cb_id, short, page=page, filter_key=filter_key)
        return True
    if data.startswith("oa:delete_ask:"):
        short, page, filter_key = _split_short_page_filter(data.split(":", 2)[2])
        on_delete_ask(chat_id, message_id, cb_id, short, page=page, filter_key=filter_key)
        return True
    if data.startswith("oa:delete_exec:"):
        short, page, filter_key = _split_short_page_filter(data.split(":", 2)[2])
        on_delete_exec(chat_id, message_id, cb_id, short, page=page, filter_key=filter_key)
        return True
    if data.startswith("oa:emax:"):
        short, page, filter_key = _split_short_page_filter(data.split(":", 2)[2])
        on_edit_max_concurrent(chat_id, message_id, cb_id, short, page=page, filter_key=filter_key)
        return True
    return False


def handle_text_state(chat_id: int, action: str, text: str) -> bool:
    if zhipu_menu.handle_text(chat_id, action, text):
        return True
    if qoder_menu.handle_text(chat_id, action, text):
        return True
    if action in {"oa_wb_import", "oa_wb_import_preview"}:
        workbuddy_menu.reject_removed_import(chat_id)
        return True
    if action == "oa_login_code":
        on_login_code_input(chat_id, text)
        return True
    if action == "oa_set_json":
        on_set_json_input(chat_id, text)
        return True
    if action == "oa_openai_code":
        on_login_openai_code_input(chat_id, text)
        return True
    if action == "oa_openai_rt":
        on_set_rt_openai_input(chat_id, text)
        return True
    if action == "oa_xai_code":
        on_login_xai_code_input(chat_id, text)
        return True
    if action == "oa_xai_rt":
        on_set_rt_xai_input(chat_id, text)
        return True
    if action == "oa_antigravity_code":
        on_login_antigravity_code_input(chat_id, text)
        return True
    if action == "oa_openai_import":
        on_import_openai_text_input(chat_id, text)
        return True
    if action == "oa_emax":
        on_edit_max_concurrent_input(chat_id, text)
        return True
    if action == "oa_quota_interval":
        on_quota_interval_input(chat_id, text)
        return True
    if action == "oa_quota_threshold":
        on_quota_threshold_input(chat_id, text)
        return True
    return False


def handle_document_state(chat_id: int, action: str, msg: dict) -> bool:
    if action in {"oa_wb_import", "oa_wb_import_preview"}:
        workbuddy_menu.reject_removed_import(chat_id)
        return True
    if action == "oa_openai_import":
        on_import_openai_document_input(chat_id, msg)
        return True
    return False


# ─── 并发上限编辑 ─────────────────────────────────────────────────

def on_edit_max_concurrent(chat_id: int, message_id: int, cb_id: str, short: str, page: int = 1, filter_key: str = _FILTER_ALL) -> None:
    ak = _account_key_from_short(short)
    if ak is None:
        ui.answer_cb(cb_id, "短码已失效")
        return
    ui.answer_cb(cb_id)
    states.set_state(chat_id, "oa_emax", {"account_key": ak, "short": short, "page": page, "filter_key": _normalize_filter(filter_key)})
    ui.edit(
        chat_id, message_id,
        "请输入该 OAuth 账户的并发上限（整数 ≥0）：\n"
        "• <code>0</code> = 使用全局默认（「⚙ 系统设置 → ⚡ 并发限制」里配的 defaultMaxConcurrent）\n"
        "• 正整数 = 该账户同时允许最多 N 个在途请求，超出则排队\n\n"
        "例：<code>3</code>",
        reply_markup=ui.inline_kb([[ui.btn("❌ 取消", f"oa:view:{_callback_payload(short, page, filter_key)}")]]),
    )


def on_edit_max_concurrent_input(chat_id: int, text: str) -> None:
    state = states.get_state(chat_id)
    data = (state.get("data") or {}) if state else {}
    ak = data.get("account_key")
    short = data.get("short", "")
    page = int(data.get("page") or 1)
    filter_key = _normalize_filter(data.get("filter_key"))
    if not ak:
        ui.send(chat_id, "❌ 状态已失效，请重新进入编辑")
        states.pop_state(chat_id)
        return
    try:
        v = int((text or "").strip())
        if v < 0:
            raise ValueError
    except ValueError:
        ui.send(chat_id, "❌ 需要非负整数，请重新输入：")
        return
    try:
        oauth_control.set_account_max_concurrent(_management_context(chat_id), ak, v)
    except Exception as exc:
        ui.send(chat_id, f"❌ 失败: <code>{ui.escape_html(safe_diagnostics.summary(exc, operation='oauth_management', stage='on_edit_max_concurrent_input'))}</code>")
        return
    states.pop_state(chat_id)
    label = "默认" if v == 0 else str(v)
    ui.send_result(
        chat_id, f"✅ 并发上限已更新为 <code>{label}</code>",
        extra_rows=[[ui.btn("◀ 返回账户详情", f"oa:view:{_callback_payload(short, page, filter_key)}")]],
        back_label="🏠 主菜单", back_callback="menu:main",
    )
