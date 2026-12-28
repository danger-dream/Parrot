"""Parrot 主入口（多家族 AI 协议代理）。

启动时：
  - 加载配置、StateStore snapshots、logs/YYYY-MM.db
  - 从持久化状态恢复 affinity / cooldown / scorer 内存表
  - 构建渠道注册表并挂 config 重载钩子
  - 构造 httpx AsyncClient
  - 启动最低限度后台任务（WAL / stale / affinity cleanup）

/v1/messages：
  - API Key 验证
  - 请求落库（pending）
  - 调 scheduler.schedule 取候选列表
  - 调 failover.run_failover 顺序重试，返回 FastAPI Response
"""

import asyncio
import os
import signal
import sys
import threading
import time
import uuid
from contextlib import asynccontextmanager, contextmanager

_PROCESS_START_NS = time.monotonic_ns()
from src import startup_timing
startup_timing.set_process_start_ns(_PROCESS_START_NS)
from src import memory_reclaim
if __name__ == "__main__":
    # Allocator thresholds must be set before imports start worker threads.
    memory_reclaim.configure()

import uvicorn
from uvicorn.server import HANDLED_SIGNALS
from fastapi import FastAPI, Request, WebSocket
from starlette.requests import ClientDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from src import (
    __version__, drain,
    affinity, apikey_guard, apikey_limiter, auth, config, cooldown,
    errors, failover, fingerprint, image_db, json_bytes, load_balancing, log_db,
    model_mapping, model_metadata, model_pricing, model_state, model_validation, network,
    network_monitor, notifier, oauth_manager, probe, provider_usage, public_ip, request_body,
    scheduler, scorer,
    state_db, status_monitor, translation, update_checker, updater,
    upstream,
)
from src.channel import registry
from src.client_ip import get_client_ip
from datetime import datetime, timezone
from src.telegram import bot as tgbot
from src.management_api import (
    ManagementOriginMiddleware,
    ManagementRuntime,
    install_management_error_handlers,
    install_management_routers,
)
from src.management_auth import (
    ApprovalError,
    ApprovalService,
    ManagementStateStore,
    SessionPolicy,
    SessionService,
)
from src.management_control import OperationRegistry, OperationStore, StoreAuditSink
from src.management_control.composition import ManagementControls
from src import mcp
from src import webui_static
from src.management_compression import ManagementCompressionMiddleware
from src.model_registry import runtime as model_registry_runtime
from src.openai import turn_queue
from src.openai.codex_constants import codex_cli_version
from src.openai.transform.guard import GuardError, guard_collection_fields
from src.transform.cc_mimicry import (
    DEVICE_ID,
    PARROT_DOWNSTREAM_BETAS_KEY,
    PARROT_CC_SESSION_ID_KEY,
    capture_cc_headers,
    PARROT_ORIGINAL_MODEL_KEY,
    PARROT_WANTS_CONTEXT_1M_KEY,
    PARROT_WANTS_FAST_MODE_KEY,
    parse_beta_header,
    request_context_1m_override,
    request_wants_fast_mode,
    strip_context_1m_model_marker,
)


# ─── 后台循环 ─────────────────────────────────────────────────────

_background_tasks: list[asyncio.Task] = []
_telegram_control_defaults: tuple[tuple[object, str, object], ...] | None = None


def _telegram_control_bindings(controls: ManagementControls):
    from src.notifications import actions as notification_actions
    observability = controls.observability
    auxiliary = controls.auxiliary
    system = controls.system
    return (
        (notification_actions, "_control", controls.oauth),
        (notification_actions, "_operations", controls.operations),
        (tgbot.main_menu, "_CONTROL", observability.status),
        (tgbot.status_menu, "_CONTROL", observability.status),
        (tgbot.stats_menu, "_CONTROL", observability.stats),
        (tgbot.menu_cache, "_STATS_CONTROL", observability.stats),
        (tgbot.logs_menu, "_CONTROL", observability.logs),
        (tgbot.media_logs_menu, "_CONTROL", observability.media),
        (tgbot.model_center_menu, "_CONTROL", controls.models),
        (tgbot.mapping_menu, "mapping_control", controls.mapping),
        (tgbot.mapping_menu, "compact_rescue", controls.mapping),
        (tgbot.load_balancing_menu, "load_balancing_control", controls.load_balancing),
        (tgbot.proxy_menu, "proxy_control", controls.proxy),
        (tgbot.channel_menu, "_CONTROL", controls.channels),
        (tgbot.apikey_menu, "_CONTROL", controls.api_keys),
        (tgbot.oauth_menu, "oauth_control", controls.oauth),
        (tgbot.oauth_menu.workbuddy_menu, "oauth_control", controls.oauth),
        (tgbot.oauth_account_models_menu, "oauth_control", controls.oauth),
        (tgbot.translation_menu, "_CONTROL", auxiliary.translation),
        (tgbot.status_alert_menu, "_CONTROL", auxiliary.status_alerts),
        (tgbot.update_menu, "_CONTROL", auxiliary.updates),
        (tgbot.image_menu, "_CONTROL", auxiliary.images),
        (tgbot.xai_imagine_menu, "_CONTROL", auxiliary.xai_media),
        (tgbot.system_menu, "_settings_control", system.settings),
        (tgbot.system_menu, "_blacklist_control", system.blacklist),
        (tgbot.system_menu, "_network_control", system.network),
        (tgbot.system_menu, "_runtime_control", controls.system_runtime),
        (tgbot.system_menu, "_load_balancing_control", controls.load_balancing),
        (tgbot.system_menu, "_retention_control", controls.telegram_retention),
    )


def _bind_telegram_management_controls(controls: ManagementControls) -> None:
    """Publish the runtime-owned controls to the already-imported TG adapters."""
    global _telegram_control_defaults
    bindings = _telegram_control_bindings(controls)
    if _telegram_control_defaults is None:
        _telegram_control_defaults = tuple(
            (module, attribute, getattr(module, attribute))
            for module, attribute, _value in bindings
        )
    for module, attribute, value in bindings:
        setattr(module, attribute, value)


def _unbind_telegram_management_controls(controls: ManagementControls | None) -> None:
    """Remove only the closing lifecycle's bindings; never retain its owner."""
    if controls is None or _telegram_control_defaults is None:
        return
    expected = {
        (id(module), attribute): value
        for module, attribute, value in _telegram_control_bindings(controls)
    }
    for module, attribute, fallback in _telegram_control_defaults:
        if getattr(module, attribute, None) is expected[(id(module), attribute)]:
            setattr(module, attribute, fallback)


class _TelegramApprovalNotifier:
    def send(self, admin_ids, notification) -> bool:
        return tgbot.send_management_approval(admin_ids, notification)


def _management_admin_ids() -> tuple[int, ...]:
    telegram = config.get().get("telegram") or {}
    values = telegram.get("adminIds") or [] if isinstance(telegram, dict) else []
    admins: list[int] = []
    for value in values:
        try:
            admins.append(int(value))
        except (TypeError, ValueError):
            continue
    return tuple(admins)


def _management_telegram_configured() -> bool:
    telegram = config.get().get("telegram") or {}
    return isinstance(telegram, dict) and bool(telegram.get("botToken"))


def _initialize_management_runtime(app: FastAPI) -> ManagementRuntime | None:
    """Build the isolated management plane; any local failure stays fail closed."""
    store = None
    controls = None
    try:
        settings = config.management_settings()
        store = ManagementStateStore(
            settings["stateDbPath"],
            clock=time.time,
            max_audit_records=settings["maxAuditRecords"],
        )
        audit_sink = StoreAuditSink(store)
        operations = OperationStore(
            max_operations=settings["maxOperations"],
            audit_sink=audit_sink,
        )
        sessions = SessionService(
            store,
            management_key=settings["managementKey"],
            policy=SessionPolicy(
                idle_timeout_seconds=settings["sessionIdleTimeoutSeconds"],
                absolute_timeout_seconds=settings["sessionAbsoluteTimeoutSeconds"],
                touch_interval_seconds=settings["sessionTouchIntervalSeconds"],
            ),
            clock=time.time,
            rate_limit_window_seconds=settings["authRateLimitWindowSeconds"],
            rate_limit_per_source=settings["authRateLimitPerSource"],
            rate_limit_global=settings["authRateLimitGlobal"],
        )
        approvals = ApprovalService(
            store,
            clock=time.time,
            ttl_seconds=settings["telegramApprovalTtlSeconds"],
            admin_ids_provider=_management_admin_ids,
            telegram_configured_provider=_management_telegram_configured,
            notifier=_TelegramApprovalNotifier(),
            rate_limit_window_seconds=settings["authRateLimitWindowSeconds"],
            rate_limit_per_source=settings["authRateLimitPerSource"],
            rate_limit_global=settings["authRateLimitGlobal"],
        )
        runtime = ManagementRuntime(
            sessions=sessions,
            approvals=approvals,
            operations=operations,
            operation_registry=OperationRegistry(operations),
            audit_sink=audit_sink,
            state_store=store,
            allowed_origins=frozenset(settings["allowedOrigins"]),
            application_version=__version__,
            documentation_url="/docs",
        )
        controls = runtime.control_owner()
        _bind_telegram_management_controls(controls)
        app.state.management_controls = controls
        app.state.management_controls_runtime = runtime
        app.state.management_runtime = runtime

        def decide(approval_id: str, telegram_user_id: int, approved: bool) -> str:
            try:
                return runtime.approvals.decide(
                    approval_id,
                    telegram_user_id=telegram_user_id,
                    approved=approved,
                ).value
            except ApprovalError as exc:
                if exc.reason == "alreadyDecided":
                    return exc.reason
                raise

        tgbot.configure_management_approval_handler(decide)
        # Warm the month statistics snapshot off the request path so the first
        # statistics / API-key page does not pay the full live-month scan.
        def _warm_statistics() -> None:
            controls.observability.stats.warm_cache()
            controls.oauth.warm_card_stats()

        warm = threading.Timer(20.0, _warm_statistics)
        warm.daemon = True
        warm.start()
        print("[management] control plane ready")
        return runtime
    except Exception as exc:
        if isinstance(controls, ManagementControls):
            _unbind_telegram_management_controls(controls)
        if store is not None:
            try:
                store.close()
            except Exception:
                pass
        app.state.management_runtime = None
        app.state.management_controls = None
        app.state.management_controls_runtime = None
        tgbot.configure_management_approval_handler(None)
        # Exception text can contain a configured path or credential; type is enough.
        print(f"[management] initialization failed closed ({type(exc).__name__})")
        return None


async def _close_management_runtime(app: FastAPI) -> None:
    runtime = getattr(app.state, "management_runtime", None)
    controls = getattr(app.state, "management_controls", None)
    app.state.management_runtime = None
    app.state.management_controls = None
    app.state.management_controls_runtime = None
    if isinstance(controls, ManagementControls):
        _unbind_telegram_management_controls(controls)
    tgbot.configure_management_approval_handler(None)
    if not isinstance(runtime, ManagementRuntime):
        return
    for name in (
        "management_channel_control", "management_apikey_control",
        "management_auxiliary_controls", "management_observability_controls",
        "management_system_network_controls",
    ):
        owner_name = name + "_runtime"
        if getattr(app.state, owner_name, None) is runtime:
            setattr(app.state, name, None)
            setattr(app.state, owner_name, None)
    try:
        await runtime.aclose()
    except Exception as exc:
        print(f"[management] shutdown failed ({type(exc).__name__})")


async def _wal_checkpoint_loop():
    from src import job_telemetry
    while True:
        job_telemetry.scheduled("walCheckpoint", 300)
        await asyncio.sleep(300)
        job_telemetry.started("walCheckpoint")
        wal_error = None
        try:
            log_db.checkpoint()
        except Exception as e:
            wal_error = type(e).__name__
            print(f"[log_db] checkpoint failed: {e}")
        try:
            image_db.checkpoint()
        except Exception as e:
            print(f"[image_db] checkpoint failed: {e}")
        try:
            translation.checkpoint()
        except Exception as e:
            print(f"[translation] checkpoint failed: {e}")
        job_telemetry.finished("walCheckpoint", ok=wal_error is None, error=wal_error,
                               next_delay_seconds=300)


def _finalize_state_store() -> bool:
    """Flush and close the public state facade without knowing file details."""
    try:
        result = state_db.close()
        print("[state_store] shutdown snapshots flushed")
        return result
    except Exception as exc:
        print(f"[state_store] shutdown close failed: {exc}")
        return False


async def _stale_pending_loop():
    from src import job_telemetry
    while True:
        job_telemetry.scheduled("pendingCleanup", 300)
        await asyncio.sleep(300)
        job_telemetry.started("pendingCleanup")
        pending_error = None
        try:
            cleared = await asyncio.to_thread(log_db.cleanup_stale_pending, 1800)
            if cleared:
                print(f"[log_db] cleaned {cleared} stale pending records")
        except Exception as e:
            pending_error = type(e).__name__
            print(f"[log_db] stale cleanup failed: {e}")
        job_telemetry.finished("pendingCleanup", ok=pending_error is None, error=pending_error,
                               next_delay_seconds=300)
        # 留存策略已经由 TG 二次确认后持久化；这里每天最多实际清理一次。
        # 放在后台维护线程而非请求写入路径，避免一条新请求撞上大型 VACUUM。
        try:
            retention = await asyncio.to_thread(log_db.maybe_cleanup_retention)
            if not retention.get("skipped"):
                if retention.get("ok"):
                    removed = int(retention.get("deleted_requests") or 0)
                    freed = int(retention.get("actual_free_bytes") or 0)
                    if removed or freed:
                        print(f"[log_db] retention cleanup removed {removed} requests, freed {freed} bytes")
                else:
                    print(f"[log_db] retention cleanup failed: {retention.get('reason') or retention.get('errors')}")
        except Exception as e:
            print(f"[log_db] retention cleanup failed: {e}")


async def _affinity_cleanup_loop():
    while True:
        try:
            cfg = config.get()
            interval = int(cfg.get("affinity", {}).get("cleanupIntervalSeconds", 300))
        except Exception:
            interval = 300
        from src import job_telemetry
        job_telemetry.scheduled("affinityCleanup", interval)
        await asyncio.sleep(interval)
        job_telemetry.started("affinityCleanup")
        affinity_error = None
        try:
            cleared = affinity.cleanup()
            client_cleared = affinity.client_cleanup()
            if cleared or client_cleared:
                print(f"[affinity] cleaned {cleared} fp + {client_cleared} client stale entries")
        except Exception as e:
            affinity_error = type(e).__name__
            print(f"[affinity] cleanup failed: {e}")
        job_telemetry.finished("affinityCleanup", ok=affinity_error is None, error=affinity_error)


@asynccontextmanager
async def lifespan(app: FastAPI):
    lifespan_started_ns = startup_timing.now_ns()
    startup_timing.log("lifespan.begin")
    # Validate paths, acquire the single-writer lock, and complete any legacy
    # transition before mutable/network lifecycle setup begins.
    with startup_timing.phase("lifespan.state-db-init"):
        state_db.init()
    with startup_timing.phase("lifespan.config-migrate"):
        config.bootstrap_and_migrate()
    # Config migration establishes versioned identities; mirror each one into the
    # minimal durable tombstone registry before any outbound OAuth traffic.
    from src.openai.codex_identity import sync_configured_identity_tombstones
    with startup_timing.phase("lifespan.identity-tombstones"):
        sync_configured_identity_tombstones(config.get().get("oauthAccounts", []))

    # 出站网络层必须在任何后续 OAuth/TG/status/update 请求前初始化。
    with startup_timing.phase("lifespan.network-init"):
        network.init()
    with startup_timing.phase("lifespan.system-dns-bootstrap"):
        network.bootstrap_system_dns_once()
    with startup_timing.phase("lifespan.log-db-init"):
        log_db.init()
    with startup_timing.phase("lifespan.image-db-init"):
        image_db.init()
    with startup_timing.phase("lifespan.translation-init"):
        translation.init()
    # Management state is isolated from inference state; failure leaves the
    # mounted management router in explicit SERVICE_NOT_READY mode.
    with startup_timing.phase("lifespan.management-init"):
        _initialize_management_runtime(app)
    management_close_started = False
    try:
        with startup_timing.phase("lifespan.cleanup-stale-pending"):
            await asyncio.to_thread(log_db.cleanup_stale_pending, 1800)
        # 手工编辑 config 后重启的按天留存策略也应尽快收敛；默认永久保留时只做
        # 一个轻量判断，不会触碰任何日志数据。
        try:
            with startup_timing.phase("lifespan.retention-cleanup"):
                retention = await asyncio.to_thread(log_db.maybe_cleanup_retention)
            if retention.get("ok") and not retention.get("skipped"):
                removed = int(retention.get("deleted_requests") or 0)
                freed = int(retention.get("actual_free_bytes") or 0)
                if removed or freed:
                    print(f"[log_db] startup retention cleanup removed {removed} requests, freed {freed} bytes")
            elif not retention.get("ok"):
                print(f"[log_db] startup retention cleanup failed: {retention.get('reason') or retention.get('errors')}")
        except Exception as exc:
            print(f"[log_db] startup retention cleanup failed: {exc}")

        # 老数据 provider 字段回填（无 provider 字段的账户默认 claude；幂等）
        try:
            with startup_timing.phase("lifespan.oauth-provider-migration"):
                migrated = oauth_manager.migrate_provider_field()
            if migrated:
                print(f"[oauth] migrated provider='claude' for {migrated} legacy account(s)")
        except Exception as exc:
            print(f"[oauth] provider field migration failed: {exc}")

        # 联合主键迁移：email → account_key (=f"{provider}:{email}")。幂等，已迁移过直接跳过。
        try:
            with startup_timing.phase("lifespan.oauth-composite-key-migration"):
                _ck_result = oauth_manager.bootstrap_composite_key_migration()
            if _ck_result.get("skipped"):
                print(f"[oauth] composite-key migration: skipped ({_ck_result.get('reason')})")
            else:
                print(
                    f"[oauth] composite-key migration: quota_rows={_ck_result['migrated_quota_rows']},"
                    f" channel_rows={_ck_result['migrated_channel_rows']}"
                )
        except Exception as _exc:
            print(f"[oauth] composite-key migration FAILED: {_exc}")
            raise

        # OpenAI OAuth workspace identity migration：openai:<email> → openai:<workspace_id>
        # Only unique email→workspace mappings are migrated; ambiguous same-email
        # workspaces remain unresolved so old keys cannot silently hit the wrong team.
        try:
            with startup_timing.phase("lifespan.oauth-workspace-key-migration"):
                _ow_result = oauth_manager.bootstrap_openai_workspace_key_migration()
            _state = _ow_result.get("state") or {}
            if _state.get("skipped"):
                print(f"[oauth] openai workspace-key migration: skipped ({_state.get('reason')})")
            else:
                print(
                    f"[oauth] openai workspace-key migration: mappings={_ow_result.get('mapping_count', 0)},"
                    f" state_quota={_state.get('quota_rows', 0)},"
                    f" state_channels={_state.get('channel_rows', 0)},"
                    f" log_rows={(_ow_result.get('logs') or {}).get('request_log_rows', 0)}"
                    f"+{(_ow_result.get('logs') or {}).get('retry_chain_rows', 0)},"
                    f" image_rows={(_ow_result.get('images') or {}).get('call_rows', 0)}"
                    f"+{(_ow_result.get('images') or {}).get('attempt_rows', 0)}"
                )
        except Exception as _exc:
            print(f"[oauth] openai workspace-key migration FAILED: {_exc}")
            raise

        # Domain mirrors restore from the authoritative in-memory StateStore.
        with startup_timing.phase("lifespan.affinity-restore"):
            affinity.init()
        with startup_timing.phase("lifespan.client-affinity-restore"):
            affinity.client_init()
        with startup_timing.phase("lifespan.cooldown-restore"):
            cooldown.init()
        with startup_timing.phase("lifespan.scorer-restore"):
            scorer.init()

        # OpenAI 家族 factory 注入（必须在 rebuild_from_config 之前，否则带 protocol=openai-*
        # 的 channel entry 会回落到 ApiChannel 并被 assert 拒绝）
        from src.openai.channel.registration import register_factories as _openai_register_factories
        with startup_timing.phase("lifespan.openai-factory-registration"):
            _openai_register_factories()

        # OpenAI previous_response_id Store（independent SQLite）
        from src.openai import store as openai_store
        with startup_timing.phase("lifespan.openai-store-init"):
            openai_store.init()

        # Cursor OAuth channels reuse the normal HTTP/SSE failover path through a
        # process-private loopback bridge. It must exist before registry construction.
        from src.cursor_bridge import runtime as cursor_bridge_runtime
        with startup_timing.phase("lifespan.cursor-bridge-start"):
            cursor_bridge_runtime.ensure_started()

        # 渠道注册表 + priority 统一顺序迁移 + 热加载钩子。
        with startup_timing.phase("lifespan.registry-rebuild"):
            registry.rebuild_from_config()
        _lb_cfg = config.get()
        if (
            str(_lb_cfg.get("channelSelection") or "smart").lower() == "priority"
            and not ((_lb_cfg.get("loadBalancing") or {}).get("channelPriorityOrder") or [])
        ):
            with startup_timing.phase("lifespan.priority-order-migration"):
                migrated_order = load_balancing.initialize_priority_orders()
            print(
                f"[load-balancing] migrated legacy family priorities to "
                f"{len(migrated_order)} unified channel entries"
            )
        with startup_timing.phase("lifespan.config-reload-hook"):
            registry.install_config_reload_hook()
        from src.model_registry import runtime as model_registry
        with startup_timing.phase("lifespan.model-registry-migration"):
            try:
                registry_notes = model_registry.migrate_if_needed()
            except Exception as exc:
                # Switches stay as they are; routing keeps working, an admin has to look.
                registry_notes = None
                model_registry.alert(f"启动时的开关与元数据迁移失败，未做任何改动：{type(exc).__name__}: {exc}")
        if registry_notes is not None:
            registry.rebuild_from_config()
            print(f"[model-registry] switches and metadata re-keyed by model; {len(registry_notes)} notes")
            for note in registry_notes:
                print(f"[model-registry]   {note}")

        # API Provider 用量在 Telegram 启动前启动唯一 coordinator 并预热一次。
        # 预热只进入共享队列，不等待网络；禁用语义与 OAuth 主动刷新一致。
        if provider_usage.is_enabled():
            with startup_timing.phase("lifespan.provider-usage-start"):
                await provider_usage.start()
            with startup_timing.phase("lifespan.provider-usage-schedule"):
                _provider_usage_startup = provider_usage.schedule_startup_refresh()
            print(
                "[provider_usage] startup refresh: "
                f"channels={_provider_usage_startup['supported_channels']} "
                f"accounts={_provider_usage_startup['supported_accounts']} "
                f"scheduled={_provider_usage_startup['scheduled_accounts']}"
            )
        else:
            startup_timing.log("lifespan.provider-usage-start", status="skipped")

        # httpx 客户端
        with startup_timing.phase("lifespan.http-client-create"):
            upstream.create_client()
        try:
            with startup_timing.phase("lifespan.pricing-initialize"):
                model_pricing.initialize()
            with startup_timing.phase("lifespan.model-metadata-migration"):
                migrated = model_metadata.migrate_legacy_config()
            if migrated["bindings"] or migrated["compression"]:
                print(
                    "[Metadata] migrated legacy config: "
                    f"bindings={migrated['bindings']} compression={migrated['compression']}"
                )
        except Exception as exc:
            # 金额统计是旁路能力，价格表异常不能阻断代理启动；后台刷新仍会继续尝试恢复。
            print(f"[Pricing] local catalog load failed: {exc}")

        # 后台获取公网 IPv4（用于主菜单显示外网 BaseURL，失败则不显示）
        with startup_timing.phase("lifespan.public-ip-schedule"):
            public_ip.fetch_async()

        cfg = config.get()
        # Telegram Bot（M6）
        tg_token = cfg.get("telegram", {}).get("botToken") or ""
        tg_admins = cfg.get("telegram", {}).get("adminIds") or []
        if tg_token:
            with startup_timing.phase("lifespan.telegram-init"):
                tgbot.init(tg_token, tg_admins)
            with startup_timing.phase("lifespan.telegram-start"):
                tg_ready = tgbot.start()
            startup_timing.log(
                "lifespan.telegram-result",
                status="ready" if tg_ready else "failed",
            )
        else:
            startup_timing.log("lifespan.telegram-start", status="skipped")

        background_started_ns = startup_timing.now_ns()
        _background_tasks.append(asyncio.create_task(_wal_checkpoint_loop()))
        _background_tasks.append(asyncio.create_task(_stale_pending_loop()))
        _background_tasks.append(asyncio.create_task(_affinity_cleanup_loop()))
        # PARROT_NO_REFRESH only disables token rotation inside the refresh loop
        # and central token acquisition guard. Usage/models and opted-in check-in
        # remain available; none requires rotating shared credentials.
        _background_tasks.append(asyncio.create_task(oauth_manager.proactive_refresh_loop()))
        _background_tasks.append(asyncio.create_task(oauth_manager.quota_monitor_loop()))
        _background_tasks.append(asyncio.create_task(oauth_manager.oauth_model_sync_loop()))
        _background_tasks.append(asyncio.create_task(probe.recovery_loop()))
        _background_tasks.append(asyncio.create_task(status_monitor.monitor_loop()))
        _background_tasks.append(asyncio.create_task(network_monitor.monitor_loop()))
        _background_tasks.append(asyncio.create_task(update_checker.update_loop()))
        _background_tasks.append(asyncio.create_task(model_pricing.refresh_loop()))
        startup_timing.log(
            "lifespan.background-tasks-create",
            started_ns=background_started_ns,
            count=len(_background_tasks),
        )
        updater.start()
        update_checker.start()
        # 自更新：若进程是被自更新重启拉起的，恢复流程做健康检查/回滚
        try:
            with startup_timing.phase("lifespan.updater-resume"):
                updater.resume_after_restart()
        except Exception as _exc:
            print(f"[updater] resume_after_restart failed: {_exc}")
        _background_tasks.append(asyncio.create_task(openai_store.cleanup_loop()))
        _background_tasks.append(asyncio.create_task(translation.cleanup_loop()))
        from src import search_tool_policy
        _background_tasks.append(asyncio.create_task(search_tool_policy.replay_cleanup_loop()))

        # MCP 会话管理器与现有 lifespan 同生命周期；关闭时不在此处 join，
        # 由 finally 的 drain 流程统一等待在途请求。
        mcp_lifespan = None
        if _MCP_SERVER is not None:
            try:
                with startup_timing.phase("lifespan.mcp-session-manager"):
                    mcp_lifespan = _MCP_SERVER.session_manager.run()
                    await mcp_lifespan.__aenter__()
            except Exception as exc:
                mcp_lifespan = None
                mcp.mount._set_state(mounted=False, reason=f"session manager failed: {type(exc).__name__}")
                print(f"[mcp] session manager failed to start: {type(exc).__name__}")
        else:
            startup_timing.log("lifespan.mcp-session-manager", status="skipped")

        if memory_reclaim.is_enabled():
            memory_reclaim.freeze_startup()
            _background_tasks.append(asyncio.create_task(memory_reclaim.reclaim_loop()))

        print(f"Parrot 🦜 v{__version__} (multi-family AI protocol proxy) ready")
        print(f"  device_id: {DEVICE_ID[:16]}...")
        print(f"  listen: http://{cfg['listen']['host']}:{cfg['listen']['port']}/v1/messages")
        print(f"  api_keys: {len(cfg.get('apiKeys', {}))}")
        print(f"  oauth_accounts: {len(cfg.get('oauthAccounts', []))}")
        print(f"  api_channels: {len(cfg.get('channels', []))}")
        print(f"  registry: {registry.channel_count()} channels")
        print(f"  codex_cli_version: {codex_cli_version()}")
        print(f"  cch_mode: {cfg.get('cchMode')}")
        print(f"  oauth_mock: {cfg.get('oauth', {}).get('mockMode', False)}")
        print(f"  timeouts: {cfg.get('timeouts')}")
        print(f"  telegram: {'enabled' if tg_token else 'disabled'} ({len(tg_admins)} admin(s))")
        startup_timing.log(
            "lifespan.http-ready",
            started_ns=lifespan_started_ns,
            version=__version__,
        )

        try:
            yield
        finally:
            if mcp_lifespan is not None:
                try:
                    await mcp_lifespan.__aexit__(None, None, None)
                except Exception:
                    pass
            drain.begin("lifespan_shutdown")
            updater.begin_shutdown()
            update_checker.begin_shutdown()
            timeout = drain.remaining_seconds()
            drained = await drain.wait_for_zero(timeout)
            if not drained:
                print(f"[drain] lifespan shutdown timeout active={drain.active_count()} timeout={timeout}s")
            for t in _background_tasks:
                t.cancel()
            await asyncio.gather(*_background_tasks, return_exceptions=True)
            await apikey_limiter.shutdown_spooling()
            await tgbot.stop_async()
            management_close_started = True
            await _close_management_runtime(app)
            # Provider workers may mutate state; stop them before the final snapshot.
            await provider_usage.stop()
            # Cancelling to_thread wrappers does not stop their workers.
            # Join update/check workers before taking their StateStore away.
            await update_checker.stop()
            await updater.stop()
            try:
                await upstream.close_client()
                cursor_bridge_runtime.stop()
            finally:
                _finalize_state_store()
    finally:
        if not management_close_started:
            management_close_started = True
            await _close_management_runtime(app)


app = FastAPI(lifespan=lifespan)
app.state.management_runtime = None
app.state.management_controls = None
app.state.management_controls_runtime = None
from src.management_api.routers.agy_panel import router as agy_panel_router
from src.management_api.router import register_management_router
register_management_router(agy_panel_router)
install_management_routers(app)
install_management_error_handlers(app)
# Browser WebUI static build under /ui/ (gated per request by management.webUi.enabled).
WEBUI_HOST = webui_static.install_webui(app, enabled=lambda: config.web_ui_enabled())

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)
# Gzip only for /api/management/ and /ui/ (see src/management_compression.py).
app.add_middleware(ManagementCompressionMiddleware)
from src.channel.middleware import AgyAcpHarnessUAMiddleware as _AgyAcpHarnessUAMiddleware
app.add_middleware(_AgyAcpHarnessUAMiddleware)


def _install_mcp(app: FastAPI) -> None:
    """挂载 MCP 服务与媒体下载端点。

    无论开关状态都挂载：关闭时由占位应用返回 503，使端点行为可预期，
    而不是随配置变化出现 404。构建失败只影响 MCP 本身，不影响主服务启动。
    """
    mcp_path = mcp.PATH
    try:
        server = mcp.server.build_server()
        asgi = mcp.mount.build_asgi_app(server)
        app.mount(mcp_path, asgi)
        mcp.mount._set_state(mounted=True, path=mcp_path, reason=None)
        return server
    except Exception as exc:
        app.mount(mcp_path, mcp.mount.DisabledMCPApp())
        mcp.mount._set_state(mounted=False, path=mcp_path,
                             reason=f"build failed: {type(exc).__name__}")
        print(f"[mcp] build failed; endpoint stays disabled: {type(exc).__name__}")
        return None


_MCP_SERVER = _install_mcp(app)


_API_KEY_LIMITED_HTTP_PATHS = {
    "/v1/messages",
    "/v1/chat/completions",
    "/v1/responses",
    "/v1/images/generate",
    "/v1/images/edit",
    "/v1/images/generations",
    "/images/generations",
    "/v1/images/edits",
    "/images/edits",
    "/v1/videos",
    "/v1/videos/generations",
    "/v1/videos/edits",
    "/v1/videos/extensions",
    # Codex WebRTC call creation uses the ChatGPT-backend-shaped request body;
    # WebSocket realtime sessions acquire their API-key lease in their handler.
    "/backend-api/codex/realtime/calls",
}


def _is_api_key_limited_http_request(method: str, path: str) -> bool:
    if method.upper() == "POST":
        return path in _API_KEY_LIMITED_HTTP_PATHS
    if method.upper() == "GET" and path.startswith("/v1/videos/"):
        request_id = path[len("/v1/videos/"):]
        return bool(request_id and "/" not in request_id)
    return False


def _api_key_limit_error_response(path: str, exc: apikey_limiter.ApiKeyLimitError):
    if path == "/v1/messages":
        resp = errors.json_error_response(429, errors.ErrType.RATE_LIMIT, exc.message)
    else:
        resp = errors.json_error_openai(429, errors.ErrTypeOpenAI.RATE_LIMIT, exc.message)
    for k, v in exc.headers.items():
        resp.headers[k] = v
    if exc.retry_after is not None:
        resp.headers["Retry-After"] = str(exc.retry_after)
    return resp


def _request_body_limit_error_response(
    path: str, exc: apikey_limiter.RequestBodyTooLarge,
):
    """Map per-request limits to 413 and shared queue pressure to 429."""
    aggregate_pressure = exc.reason in {"key_aggregate", "process_aggregate"}
    status = 429 if aggregate_pressure else 413
    if path == "/v1/messages":
        resp = errors.json_error_response(
            status,
            errors.ErrType.RATE_LIMIT if aggregate_pressure else errors.ErrType.REQUEST_TOO_LARGE,
            str(exc),
            code="queued_body_capacity" if aggregate_pressure else "request_too_large",
        )
    else:
        resp = errors.json_error_openai(
            status,
            errors.ErrTypeOpenAI.RATE_LIMIT if aggregate_pressure else errors.ErrTypeOpenAI.INVALID_REQUEST,
            str(exc),
            code="queued_body_capacity" if aggregate_pressure else "request_too_large",
        )
    if aggregate_pressure:
        resp.headers["Retry-After"] = "1"
    else:
        resp.headers["x-should-retry"] = "false"
    return resp


def _queued_body_spool_error_response(
    path: str, exc: apikey_limiter.QueuedBodySpoolError,
):
    """Return a retryable stable error without exposing spool OS details."""
    message = "queued request body spool is temporarily unavailable"
    if path == "/v1/messages":
        resp = errors.json_error_response(
            503, errors.ErrType.OVERLOADED, message, code="queued_body_spool_unavailable",
        )
    else:
        resp = errors.json_error_openai(
            503, errors.ErrTypeOpenAI.SERVER, message,
            code="queued_body_spool_unavailable",
        )
    resp.headers["Retry-After"] = "1"
    return resp


def _find_request_body_limit_error(exc: BaseException) -> apikey_limiter.RequestBodyTooLarge | None:
    """Unwrap Starlette/AnyIO task-group errors without version-specific APIs."""
    if isinstance(exc, apikey_limiter.RequestBodyTooLarge):
        return exc
    for nested in getattr(exc, "exceptions", ()) or ():
        found = _find_request_body_limit_error(nested)
        if found is not None:
            return found
    cause = getattr(exc, "__cause__", None)
    if cause is not None and cause is not exc:
        found = _find_request_body_limit_error(cause)
        if found is not None:
            return found
    context = getattr(exc, "__context__", None)
    if context is not None and context is not exc:
        return _find_request_body_limit_error(context)
    return None


def _find_queued_body_spool_error(
    exc: BaseException,
) -> apikey_limiter.QueuedBodySpoolError | None:
    """Unwrap task-group errors containing a spool failure."""
    if isinstance(exc, apikey_limiter.QueuedBodySpoolError):
        return exc
    for nested in getattr(exc, "exceptions", ()) or ():
        found = _find_queued_body_spool_error(nested)
        if found is not None:
            return found
    cause = getattr(exc, "__cause__", None)
    if cause is not None and cause is not exc:
        found = _find_queued_body_spool_error(cause)
        if found is not None:
            return found
    context = getattr(exc, "__context__", None)
    if context is not None and context is not exc:
        return _find_queued_body_spool_error(context)
    return None


def _with_asgi_response_headers(
    message: Message, headers: dict[str, str],
) -> Message:
    """Return an ASGI response-start event with limiter headers replaced."""
    if message.get("type") != "http.response.start" or not headers:
        return message
    replacement_names = {name.lower().encode("latin-1") for name in headers}
    raw_headers = [
        (name, value) for name, value in message.get("headers", [])
        if name.lower() not in replacement_names
    ]
    raw_headers.extend(
        (name.lower().encode("latin-1"), value.encode("latin-1"))
        for name, value in headers.items()
    )
    updated = dict(message)
    updated["headers"] = raw_headers
    return updated


class _LocalModelPolicyDenied(Exception):
    """Pre-queue policy response, never a limiter/upstream failure."""

    def __init__(self, response):
        self.response = response
        super().__init__("local model policy denied this request")


class _DrainHttpMiddleware:
    """Pure ASGI drain/API-key middleware with explicit receive ownership.

    A queued request's watcher exclusively owns the original receive callable.
    Once admission finishes and watcher cleanup has completed, the lease's
    replaying receive callable is passed to FastAPI. Response completion or any
    cancellation path releases both leases exactly once.
    """

    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(
        self, scope: Scope, receive: Receive, send: Send,
    ) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        path = str(scope.get("path") or "")
        if drain.is_draining() and not drain.allow_path_during_drain(path):
            await drain.reject_response()(scope, receive, send)
            return

        # Health checks must not keep a draining process alive.
        if drain.allow_path_during_drain(path):
            await self.app(scope, receive, send)
            return

        method = str(scope.get("method") or "")
        try:
            drain_lease = await drain.enter(f"http {method} {path}")
        except drain.AdmissionClosed:
            await drain.reject_response()(scope, receive, send)
            return
        key_lease: apikey_limiter.ApiKeyLease | None = None
        policy_body_guard = None
        response_started = False
        response_status = 0
        is_sse = False
        observation = None
        released = False
        payload_bytes = next(
            (int(value) for name, value in scope.get("headers") or ()
             if name == b"content-length" and value.isdigit()),
            0,
        )

        async def release_all() -> None:
            nonlocal released
            if released:
                return
            released = True
            memory_reclaim.note(payload_bytes)
            try:
                if key_lease is not None:
                    await key_lease.release()
            finally:
                try:
                    if policy_body_guard is not None:
                        await policy_body_guard.abandon()
                finally:
                    await drain_lease.aclose()

        async def send_wrapped(message: Message) -> None:
            nonlocal response_started, payload_bytes, response_status, is_sse
            payload_bytes += len(message.get("body") or b"")
            if message.get("type") == "http.response.start":
                response_started = True
                response_status = message['status']
                is_sse = any(k.lower() == b'content-type' and v.lower().startswith(b'text/event-stream')
                             for k, v in message.get('headers', ()))
                if key_lease is not None:
                    message = _with_asgi_response_headers(
                        message, key_lease.response_headers,
                    )
            await send(message)
            if (
                message.get("type") == "http.response.body"
                and not message.get("more_body", False)
            ):
                if observation is not None:
                    if observation.kind and 400 <= response_status < 500:
                        await apikey_guard.failure(key_name, observation.kind, observation.model)
                    elif 200 <= response_status < 300 and (not is_sse or observation.completed):
                        await apikey_guard.success(key_name)
                await release_all()

        async def send_error(response) -> None:
            await release_all()
            await response(scope, receive, send)

        try:
            request = Request(scope, receive=receive)
            ingress = None
            key_name = None
            if _is_api_key_limited_http_request(method, path):
                key_name, _allowed_models, err = auth.validate(request.headers)
                if not err and key_name:
                    block = apikey_guard.restriction(key_name)
                    if block is not None:
                        await send_error(apikey_guard.http_response(block, anthropic=path == "/v1/messages"))
                        return
                    from src import api_key_policy
                    ingress = {"/v1/messages": "anthropic", "/v1/chat/completions": "openai-chat",
                               "/v1/responses": "openai-responses"}.get(path)
                    async def check_before_queue():
                        nonlocal policy_body_guard
                        policy_body_guard = apikey_limiter._body_preserving_receive(
                            request, key_name, apikey_limiter._resolve_limits(key_name), raw_receive=receive,
                        )
                        requested_model = await policy_body_guard.inspect_model()
                        if requested_model is not None:
                            denial = api_key_policy.check(key_name, requested_model, ingress)
                            if denial is not None:
                                raise _LocalModelPolicyDenied(denial.http_response(ingress))
                        return policy_body_guard

                    # The limiter invokes this only on its locked saturated path;
                    # immediate admission keeps the original unbuffered receive.
                    acquire_kwargs = (
                        {"before_queue": check_before_queue}
                        if ingress and api_key_policy.has_rules(key_name) else {}
                    )
                    key_lease = await apikey_limiter.acquire(
                        key_name, request, receive=receive, **acquire_kwargs,
                    )
                    if (block := apikey_guard.restriction(key_name)) is not None:
                        await send_error(apikey_guard.http_response(block, anthropic=path == "/v1/messages"))
                        return
            downstream_receive = (
                key_lease.receive
                if key_lease is not None and key_lease.receive is not None
                else receive
            )
            if key_name and method.upper() == 'POST':
                with apikey_guard.observation() as observation:
                    if ingress:
                        with turn_queue.http_client(downstream_receive) as client_receive:
                            await self.app(scope, client_receive, send_wrapped)
                    else:
                        await self.app(scope, downstream_receive, send_wrapped)
            else:
                await self.app(scope, downstream_receive, send_wrapped)
        except _LocalModelPolicyDenied as exc:
            await send_error(exc.response)
        except ClientDisconnect:
            if response_started:
                raise
            # The peer left while its request body was still arriving; nothing
            # can be delivered, and release_all() below frees every lease.
            if policy_body_guard is None or key_lease is not None:
                print(f"[http] client disconnected before the request body was complete: {method} {path}")
            return
        except apikey_limiter.ApiKeyLimitError as exc:
            if response_started:
                raise
            await send_error(_api_key_limit_error_response(path, exc))
        except apikey_limiter.RequestBodyTooLarge as exc:
            if response_started:
                raise
            await send_error(_request_body_limit_error_response(path, exc))
        except apikey_limiter.QueuedBodySpoolError as exc:
            if response_started:
                raise
            await send_error(_queued_body_spool_error_response(path, exc))
        except BaseException as exc:
            if response_started:
                raise
            body_limit_error = _find_request_body_limit_error(exc)
            if body_limit_error is not None:
                await send_error(_request_body_limit_error_response(path, body_limit_error))
                return
            spool_error = _find_queued_body_spool_error(exc)
            if spool_error is not None:
                await send_error(_queued_body_spool_error_response(path, spool_error))
                return
            raise
        finally:
            await release_all()


app.add_middleware(_DrainHttpMiddleware)
# Added last so it rejects management browser origins before wildcard inference
# CORS and before request-body/concurrency middleware can consume the request.
app.add_middleware(ManagementOriginMiddleware)


def _model_never_supported(model: str) -> bool:
    """model 在当前任何渠道（包括已禁用）里都不可能被路由 → True。
    用于把"模型不存在"与"模型存在但全都冷却"区分开。"""
    from src.model_registry import runtime as model_registry
    for ch in registry.all_channels():
        if model_registry.serves(ch, model):
            return False
    return True


def _first_route_channel_and_model(result) -> tuple[object | None, str | None]:
    for ch, resolved in list(getattr(result, "candidates", []) or []) + list(getattr(result, "saturated", []) or []):
        return ch, resolved
    return None, None


def _sanitize_headers(headers: dict) -> dict:
    out = {}
    for k, v in headers.items():
        kl = k.lower()
        if kl in ("authorization", "x-api-key"):
            out[k] = "***"
        else:
            out[k] = v
    return out


@app.get("/health")
async def health():
    """运维健康检查。不需要 API Key。

    返回：
      status: ok / degraded / error
      ok 条件：registry 已构建 + 至少一个 enabled 渠道（或 enabled OAuth）
      degraded: 存在 enabled 渠道但全部冷却
      error: 无任何 enabled 渠道，或共享 HTTP 运行时不可用
      仅运行时不可用时新增 HTTP 503；原渠道/冷却/排空响应语义保持不变。
      检查本地生命周期状态，不构建客户端、不发起上游探测。
    """
    cfg = config.get()
    chs = registry.all_channels()
    enabled_total = sum(1 for ch in chs if ch.enabled and not ch.disabled_reason)
    status = "ok" if enabled_total > 0 else "error"
    if enabled_total > 0:
        # 检查是否所有都在 cooldown
        active = 0
        for ch in chs:
            if not ch.enabled or ch.disabled_reason:
                continue
            models = getattr(ch, "models", [])
            # OAuth providers may expose raw IDs or real/alias mappings (WorkBuddy).
            # Cooldown is keyed by the upstream ID, never the public alias/object.
            model_list = [m.get("real") if isinstance(m, dict) else m for m in models]
            if any(isinstance(m, str) and m and not cooldown.is_blocked(ch.key, m)
                   for m in model_list):
                active += 1
                break
        if active == 0 and enabled_total > 0:
            status = "degraded"
    oauth_count = len(cfg.get("oauthAccounts") or [])
    api_count = len(cfg.get("channels") or [])
    client_state = upstream.client_health()
    runtime_unavailable = not client_state["ready"]
    if runtime_unavailable:
        status = "error"
    draining = drain.is_draining()
    result = {
        "status": "draining" if draining else status,
        "upstream_client": client_state,
        "drain": drain.status_snapshot(),
        "channels": {
            "total": len(chs),
            "enabled": enabled_total,
            "oauth": oauth_count,
            "api": api_count,
        },
        "affinity_bound": affinity.count(),
        "client_affinity_bound": affinity.client_count(),
        "device_id": DEVICE_ID[:16] + "...",
        "version": __version__,
    }
    if runtime_unavailable and not draining:
        return JSONResponse(result, status_code=503)
    return result


@app.get("/v1/models")
async def list_models(request: Request):
    """Anthropic 标准 /v1/models：返回当前代理可见的模型清单。

    - 需要 API Key 验证（和 /v1/messages 一致）
    - 若 Key 有 allowedModels 白名单，再和全局模型列表取交集
    - 否则返回所有启用渠道聚合的去重模型列表
    """
    key_name, allowed_models, err = auth.validate(request.headers)
    if err:
        return errors.json_error_response(
            401, errors.ErrType.AUTH, err, headers=errors.NO_RETRY_HEADERS,
        )

    if (block := apikey_guard.restriction(key_name)) is not None:
        return apikey_guard.http_response(block, anthropic=True)

    from src import image_catalog, model_names
    scoped = auth.allowed_channels(key_name) is not None
    image_models = (image_catalog.available_models(api_key_name=key_name) if scoped
                    else image_catalog.available_models()) if auth.images_allowed(key_name) else []
    from src.model_registry import runtime as model_registry
    # The unified registry applies the key's allowlist itself, by model; it needs the key even when unscoped.
    keyed = scoped or model_registry.current() is not None
    text_models = registry.available_models(api_key_name=key_name) if keyed else registry.available_models()
    known_image_models = image_catalog.models()
    all_models = sorted({
        model for model in text_models + image_models
        if model not in known_image_models or model in image_models
    })
    registry_models = set(text_models) if model_registry.current() is not None else set()
    if allowed_models:
        allowed_set = set(allowed_models)
        # Registry models were already matched to the allowlist by model, not spelling.
        visible = [m for m in all_models if m in allowed_set or m in registry_models]
        compatible = registry.available_model_spellings(allowed_models, api_key_name=key_name)
        identities = {model_names.canonical_id("zhipu", model) for model in visible}
        for model in sorted(compatible):
            identity = model_names.canonical_id("zhipu", model)
            if identity not in identities:
                visible.append(model)
                identities.add(identity)
        visible.sort()
    else:
        visible = all_models

    # 共享的 /v1/models 不知道客户端后续会调用 messages/chat/responses
    # 中的哪一个入口，因此只能额外暴露真正跨入口生效的 global 别名。
    # legacy anthropic/openai-* 专属别名仍可在各自入口使用，但不能混入
    # 这份共享清单，否则客户端会看到在其他入口无法路由的模型名。
    visible_set = set(visible)
    alias_seen: set[str] = set()
    global_map = model_mapping.get_global_map()
    compatible_targets = registry.available_model_spellings(global_map.values(), api_key_name=key_name)
    text_aliases = registry.available_model_aliases(global_map, api_key_name=key_name)
    image_aliases = image_catalog.available_model_aliases(global_map, api_key_name=key_name)
    for _alias, _real in global_map.items():
        if _alias in visible_set:
            continue
        if _real in image_models:
            if _alias in image_aliases and (
                not allowed_models or _alias in allowed_set or _real in allowed_set
            ):
                alias_seen.add(_alias)
            continue
        if _real not in visible_set and not (
            _real in compatible_targets and (not allowed_models or _real in allowed_set)
        ):
            continue
        if _alias not in text_aliases:
            continue
        # Key 有白名单时, 别名必须显式授权 (白名单按真名语义, 但下游看到的
        # 是别名, 这里做 strict 检查: 白名单里如果没别名就不暴露)
        if allowed_models and _alias not in allowed_set:
            continue
        alias_seen.add(_alias)
    if alias_seen:
        visible = sorted(visible_set | alias_seen)

    # Anthropic 的 created_at 字段有真实的模型发布时间，我们没有，用启动后
    # 的一个稳定占位符（保持响应结构兼容，字段不为 null）。
    placeholder_ts = datetime(2025, 1, 1, tzinfo=timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )
    from src.model_registry import capabilities
    unified = model_registry.current()

    def declared(name: str) -> dict:
        if name in image_models:
            return {}
        target = global_map.get(name, name)
        if unified is not None:
            found = unified.lookup(target)
            return capabilities.describe(found[0], key_name) if found else {}
        return capabilities.describe(target, key_name)

    data = [
        {"type": "model", "id": m, "display_name": model_registry.display_name(m), "created_at": placeholder_ts,
         **declared(m)}
        for m in visible
    ]
    return {
        "data": data,
        "first_id": data[0]["id"] if data else None,
        "last_id": data[-1]["id"] if data else None,
        "has_more": False,
    }


@app.post("/v1/chat/completions")
async def proxy_chat_completions(request: Request):
    """OpenAI Chat Completions 入口。详细流程在 src/openai/handler.py。"""
    from src.openai.handler import handle
    return await handle(request, ingress_protocol="chat")


@app.post("/v1/responses")
async def proxy_responses(request: Request):
    """OpenAI Responses 入口。详细流程在 src/openai/handler.py。"""
    from src.openai.handler import handle
    return await handle(request, ingress_protocol="responses")


@app.websocket("/v1/responses")
async def proxy_responses_websocket(websocket: WebSocket):
    """OpenAI/Codex Responses WebSocket 入口（非语音 Realtime）。"""
    if drain.is_draining():
        await websocket.close(code=1013, reason="Parrot is draining for graceful restart")
        return
    from src.openai.responses_ws import handle_responses_ws
    try:
        async with drain.active("ws /v1/responses"):
            await handle_responses_ws(websocket)
    except drain.AdmissionClosed:
        await websocket.close(code=1013, reason="Parrot is restarting; please retry shortly")


@app.websocket("/v1/realtime")
async def proxy_realtime_websocket(websocket: WebSocket):
    """Codex Realtime V1/V2 transparent WebSocket relay."""
    if drain.is_draining():
        await websocket.close(code=1013, reason="Parrot is draining for graceful restart")
        return
    from src.openai.realtime import handle_realtime_ws
    try:
        async with drain.active("ws /v1/realtime"):
            await handle_realtime_ws(websocket, path="/v1/realtime")
    except drain.AdmissionClosed:
        await websocket.close(code=1013, reason="Parrot is restarting; please retry shortly")


@app.websocket("/v1/live")
async def proxy_realtime_live_websocket(websocket: WebSocket):
    """Codex Realtime V3 transparent WebSocket relay."""
    if drain.is_draining():
        await websocket.close(code=1013, reason="Parrot is draining for graceful restart")
        return
    from src.openai.realtime import handle_realtime_ws
    try:
        async with drain.active("ws /v1/live"):
            await handle_realtime_ws(websocket, path="/v1/live")
    except drain.AdmissionClosed:
        await websocket.close(code=1013, reason="Parrot is restarting; please retry shortly")


@app.websocket("/v1/live/{call_id}")
async def proxy_realtime_live_sideband_websocket(websocket: WebSocket, call_id: str):
    """Codex Realtime V3 WebRTC sideband relay for an existing call."""
    if drain.is_draining():
        await websocket.close(code=1013, reason="Parrot is draining for graceful restart")
        return
    from src.openai.realtime import handle_realtime_ws
    try:
        async with drain.active("ws /v1/live/{call_id}"):
            await handle_realtime_ws(websocket, path=f"/v1/live/{call_id}", live_call_id=call_id)
    except drain.AdmissionClosed:
        await websocket.close(code=1013, reason="Parrot is restarting; please retry shortly")


@app.post("/backend-api/codex/realtime/calls")
async def proxy_realtime_call(request: Request):
    """Codex backend-shaped WebRTC call creation relay."""
    from src.openai.realtime import handle_realtime_call
    return await handle_realtime_call(request)


@app.post("/v1/images/generate")
async def proxy_images_generate(request: Request):
    """Parrot 封装版图片生成入口：prompt + 可选 size。"""
    from src.openai.images_simple import handle_generate
    return await handle_generate(request)


@app.post("/v1/images/edit")
async def proxy_images_edit(request: Request):
    """Parrot 封装版图片编辑入口：prompt + image + 可选 size。"""
    from src.openai.images_simple import handle_edit
    return await handle_edit(request)


@app.get("/v1/images/assets/{token}", include_in_schema=False)
async def download_image_asset(request: Request, token: str):
    """Expiring bearer-capability URL; no management path or credentials."""
    from src.image_artifacts import download
    return await download(request, token)


@app.get(mcp.MEDIA_PATH + "/{token}", include_in_schema=False)
async def download_mcp_media(request: Request, token: str):
    """MCP 工具返回的媒体资源（图片与视频）。能力 URL，无需额外鉴权。"""
    from src.image_artifacts import download_mcp_media as _download
    return await _download(request, token)


# Unified Images API: configured OAuth/API source selected by model.
@app.post(
    "/v1/images/generations",
    summary="OpenAI-compatible image generation",
    description=(
        "Standard OpenAI `/v1/images/generations` endpoint. Accepts `prompt`, "
        "`model`, `n`, `size`, `response_format`, `quality`, `background`, "
        "`output_format`, `moderation`, `style`, `output_compression`, "
        "final images. Model selects a configured OAuth/API image source. "
        "Codex requests split n into at most n sequential generations (n <= 10). "
        "Exact sizes use non-cropping contain/padding when necessary; URL results expire after one hour."
    ),
    tags=["images"],
)
@app.post("/images/generations", include_in_schema=False)
async def proxy_images_generations_openai(request: Request):
    from src.openai.images_openai_compat import handle_generations
    return await handle_generations(request)


@app.post(
    "/v1/images/edits",
    summary="OpenAI-compatible image edit",
    description=(
        "Standard OpenAI `/v1/images/edits` endpoint. Supports JSON or "
        "`multipart/form-data` body. Accepts a single `image` or multiple "
        "`images[]` plus an optional `mask`. Same option fields as "
        "generations are passed through."
    ),
    tags=["images"],
)
@app.post("/images/edits", include_in_schema=False)
async def proxy_images_edits_openai(request: Request):
    from src.openai.images_openai_compat import handle_edits
    return await handle_edits(request)


@app.post(
    "/v1/videos/generations",
    summary="Generate a video with xAI Imagine",
    tags=["videos"],
)
@app.post("/v1/videos", include_in_schema=False)
async def proxy_xai_video_generation(request: Request):
    from src.xai.imagine import handle_video_create
    return await handle_video_create(request, action="generate")


@app.post(
    "/v1/videos/edits",
    summary="Edit a video with xAI Imagine",
    tags=["videos"],
)
async def proxy_xai_video_edit(request: Request):
    from src.xai.imagine import handle_video_create
    return await handle_video_create(request, action="edit")


@app.post(
    "/v1/videos/extensions",
    summary="Extend a video with xAI Imagine",
    tags=["videos"],
)
async def proxy_xai_video_extension(request: Request):
    from src.xai.imagine import handle_video_create
    return await handle_video_create(request, action="extend")


@app.get(
    "/v1/videos/{request_id}",
    summary="Get an xAI Imagine video task",
    tags=["videos"],
)
async def proxy_xai_video_result(request: Request, request_id: str):
    from src.xai.imagine import handle_video_result
    return await handle_video_result(request, request_id)


@app.post("/v1/messages")
async def proxy_messages(request: Request):
    start_time = time.time()
    start_monotonic = time.monotonic()
    request_id = str(uuid.uuid4())
    apikey_guard.bind_request(request_id)
    client_ip = get_client_ip(request)

    # 1. API Key 验证
    key_name, allowed_models, err = auth.validate(request.headers)
    if err:
        return errors.json_error_response(
            401, errors.ErrType.AUTH, err, headers=errors.NO_RETRY_HEADERS,
        )

    # 2. 读请求体
    try:
        raw = await request_body.read_decoded_request_body(request)
    except request_body.RequestBodyDecodeError as exc:
        if exc.status != 413:
            apikey_guard.mark_error('format')
        return errors.json_error_response(
            exc.status,
            errors.ErrType.REQUEST_TOO_LARGE if exc.status == 413 else errors.ErrType.INVALID_REQUEST,
            exc.message,
            code=exc.code,
            headers=errors.NO_RETRY_HEADERS,
        )
    try:
        body = json_bytes.loads_utf8(raw) if raw else {}
    except Exception as e:
        apikey_guard.mark_error('format')
        return errors.json_error_response(
            400, errors.ErrType.INVALID_REQUEST, f"invalid json: {e}",
            headers=errors.NO_RETRY_HEADERS,
        )

    if not isinstance(body, dict):
        apikey_guard.mark_error('format')
        return errors.json_error_response(
            400, errors.ErrType.INVALID_REQUEST, "request body must be a JSON object",
            headers=errors.NO_RETRY_HEADERS,
        )
    try:
        body["model"] = model_validation.require_explicit_model(body)
    except model_validation.ExplicitModelError as exc:
        apikey_guard.mark_error('parameter')
        return errors.json_error_response(
            400, errors.ErrType.INVALID_REQUEST, exc.message,
            headers=errors.NO_RETRY_HEADERS,
        )

    from src import search_tool_policy
    body.pop(search_tool_policy.ROUND_KEY, None)
    body.pop("_parrot_search_original_tools", None)
    from src.openai.transform.guard import GuardError as SearchPolicyError
    try:
        search_tool_policy.validate(body)
    except SearchPolicyError as exc:
        if exc.code != 'search_policy_disabled':
            apikey_guard.mark_error('parameter', body.get('model'))
        return errors.json_error_response(
            400, errors.ErrType.INVALID_REQUEST, exc.message,
            headers=errors.NO_RETRY_HEADERS,
        )

    # 2.1 保存下游显式能力信号，再做模型映射：
    #     - anthropic-beta 可显式请求 context-1m；
    #     - 原始模型名可能是 `sonnet[1m]` / `*-1m` / `*-context-1m` 这类 1M 别名；
    #     - `max_tokens` 是输出上限，不参与 1M context 判断。
    downstream_betas = parse_beta_header(request.headers.get("anthropic-beta"))
    original_model = body.get("model")

    # 模型映射：
    #     - body.model 已在上方要求为下游显式非空字符串
    #     - body.model 命中别名 → 改写成真实名（只解一层）
    #     - body.model 带 [1m]/-1m/context-1m → 剥 marker 后再给映射表二次机会
    #     后续白名单/调度/channel 全按真实名走；显式 1M 意图由私有字段单独传递。
    model_mapping.apply_client_mapping(body, "anthropic")
    stripped_model = strip_context_1m_model_marker(body.get("model"))
    if stripped_model != body.get("model"):
        body["model"] = stripped_model
        model_mapping.apply_mapping(body, "anthropic")

    model = body.get("model")
    body["_client_visible_model"] = str(model or "").strip()
    explicit_context_1m = request_context_1m_override(
        body,
        downstream_betas=downstream_betas,
        original_model=original_model,
        resolved_model=model,
    )
    explicit_fast_mode = request_wants_fast_mode(
        body,
        downstream_betas=downstream_betas,
    )
    body[PARROT_DOWNSTREAM_BETAS_KEY] = downstream_betas
    if isinstance(original_model, str) and original_model.strip():
        body[PARROT_ORIGINAL_MODEL_KEY] = original_model.strip()
    # True/False = 下游显式覆盖；None = 交给渠道/模型默认策略。
    body[PARROT_WANTS_CONTEXT_1M_KEY] = explicit_context_1m
    # True = 下游显式要求 Claude Fast mode；None = 不启用。
    body[PARROT_WANTS_FAST_MODE_KEY] = explicit_fast_mode or None
    if not model:
        return errors.json_error_response(
            400, errors.ErrType.INVALID_REQUEST, "model is required",
            headers=errors.NO_RETRY_HEADERS,
        )

    from src import api_key_policy
    denial = api_key_policy.check(key_name, original_model, "anthropic", effective=model)
    if denial is not None:
        return denial.http_response("anthropic")

    # 模型白名单检查：allowed_models 为空 = 无限制；非空则必须命中
    if allowed_models and not model_registry_runtime.permits(allowed_models, model):
        apikey_guard.mark_error('forbidden_model', model)
        return errors.json_error_response(
            403, errors.ErrType.PERMISSION,
            f"Model '{model}' is not allowed for this API key "
            f"(allowed: {', '.join(allowed_models) or 'none'})",
            headers=errors.NO_RETRY_HEADERS,
        )

    try:
        guard_collection_fields(body, "messages", "tools")
    except GuardError as exc:
        apikey_guard.mark_error('parameter', model)
        return errors.json_error_response(
            400, errors.ErrType.INVALID_REQUEST, exc.message,
            headers=errors.NO_RETRY_HEADERS,
        )

    is_stream = bool(body.get("stream", False))
    messages = body.get("messages") or []
    tools = body.get("tools") or []

    # 3. 调度：先计算指纹（供 log_db 记录）
    fp_query = fingerprint.fingerprint_query(key_name or "", client_ip, messages)

    # 4. pending 日志内容在添加内部路由信息前准备。
    reasoning_effort = log_db.extract_reasoning_effort(body, "anthropic")
    req_headers = _sanitize_headers(dict(request.headers))
    log_body = {k: v for k, v in body.items() if not (isinstance(k, str) and k.startswith("_parrot_"))}

    async def insert_pending():
        await asyncio.to_thread(
            log_db.insert_pending,
            request_id, client_ip, key_name, model, is_stream,
            len(messages), len(tools), req_headers, log_body,
            fingerprint=fp_query,
            ingress_protocol="anthropic",
            reasoning_effort=reasoning_effort,
            fast_mode=explicit_fast_mode,
        )

    try:
        # Internal-only routing/cache hints for downstream channel builders.  These
        # fields are stripped by provider allowlists and never sent upstream.
        body["_parrot_api_key_name"] = key_name or ""
        body["_parrot_client_ip"] = client_ip or ""
        from src.oauth.zhipu.request_context import capture_headers as capture_zcode_headers
        capture_zcode_headers(body, request.headers)
        from src.providers.workbuddy_context import capture_headers as capture_workbuddy_headers
        capture_workbuddy_headers(body, request.headers)
        capture_cc_headers(body, request.headers)
        claude_session_id = str(request.headers.get("x-claude-code-session-id") or "").strip()
        if claude_session_id:
            body[PARROT_CC_SESSION_ID_KEY] = claude_session_id

        # 5. 调度
        result = scheduler.schedule(body, api_key_name=key_name, client_ip=client_ip)
        model_never_supported = _model_never_supported(model) if not result and not result.guard_error else False
        skip_log = scheduler.skip_no_route_log(model, result, model_never_supported=model_never_supported)
    except Exception:
        await insert_pending()
        raise
    if not skip_log:
        await insert_pending()

    # pending 时更新 affinity_hit（亲和命中本身需要调度之后才知道）
    if result.affinity_hit:
        await asyncio.to_thread(log_db.update_pending, request_id, affinity_hit=1)

    if not result:
        from src import notifications
        from src.protocols import errors as protocol_errors
        failure = scheduler.route_failure(result, model, unknown=model_never_supported)
        apikey_guard.mark_error(scheduler.client_error_kind(result, body, unknown=model_never_supported), model)
        if not skip_log:
            await asyncio.to_thread(
                log_db.finish_error, request_id, failure.message, 0,
                http_status=failure.status, affinity_hit=(1 if result.affinity_hit else 0),
                total_ms=int((time.monotonic() - start_monotonic) * 1000),
            )
        if failure.notify:
            print(f"[scheduler] no channels ingress=anthropic model={model}: {result.exclusion_summary()}")
            notifications.routing_unavailable(ingress="anthropic", model=model, exclusions=result.exclusions,
                                               api_key_name=key_name, request_id="" if skip_log else request_id)
        return errors.json_error_response(
            failure.status, protocol_errors.legacy_anthropic_error_type_for_http_status(failure.status),
            failure.message, code=failure.code, headers=failure.headers,
        )

    # Local token estimates are advisory, not a request-wide hard input cap.
    # Adapters may discard opaque history before sending it, and only the
    # upstream can judge its tokenizer's actual input limit. Output clamping
    # and compact-rescue planning remain in their per-candidate paths.

    ts = time.strftime("%H:%M:%S", time.localtime(start_time))
    _first_list = result.candidates or result.saturated
    chosen = _first_list[0][0].key if _first_list else "?"
    sat_note = " queued" if (not result.candidates and result.saturated) else ""
    print(f"[{ts}] {client_ip} {key_name} → {model} (msgs={len(messages)}, tools={len(tools)}) "
          f"{'★' if result.affinity_hit else ''}first={chosen}{sat_note}")

    # 5.5 翻译层：对 body 中的 user/system 消息做翻译（默认关闭；失败静默回退原文）
    body = await translation.translate_body(body, ingress_protocol="anthropic", route=result)

    # 6. 故障转移 + 上游调用
    try:
        response = await failover.run_failover(
            result, body, request_id, key_name, client_ip,
            is_stream=is_stream, start_time=start_time,
            start_monotonic=start_monotonic,
        )
    except Exception as e:
        import traceback; traceback.print_exc()
        total_ms = int((time.monotonic() - start_monotonic) * 1000)
        await asyncio.to_thread(
            log_db.finish_error, request_id, f"unexpected: {e}", 0,
            http_status=500, total_ms=total_ms,
            affinity_hit=(1 if result.affinity_hit else 0),
        )
        return errors.json_error_response(500, errors.ErrType.API, f"internal: {e}")

    return response


# ─── 启动 ─────────────────────────────────────────────────────────


class _DrainAwareServer(uvicorn.Server):
    """Uvicorn server whose signals are routed through Parrot drain first.

    Uvicorn 0.44 installs signal handlers through `capture_signals()`.  We
    override that path rather than `install_signal_handlers()` (removed in newer
    uvicorn) so SIGTERM/SIGINT first enters Parrot drain and only flips
    `should_exit` after active requests have finished or timed out.
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._drain_loop: asyncio.AbstractEventLoop | None = None
        self._drain_shutdown_task: asyncio.Task | None = None
        if self.config.timeout_graceful_shutdown is None:
            self.config.timeout_graceful_shutdown = drain.shutdown_timeout_seconds()

    @contextmanager
    def capture_signals(self):  # pragma: no cover - exercised by live process
        if threading.current_thread() is not threading.main_thread():
            yield
            return
        original_handlers = {sig: signal.signal(sig, self.handle_exit) for sig in HANDLED_SIGNALS}
        try:
            yield
        finally:
            for sig, handler in original_handlers.items():
                signal.signal(sig, handler)

    def handle_exit(self, sig: int, frame) -> None:  # pragma: no cover - exercised by live process
        signame = signal.Signals(sig).name
        if self._drain_shutdown_task is not None and not self._drain_shutdown_task.done():
            print(f"[drain] received {signame} again; forcing immediate shutdown")
            drain.expedite()
            self._drain_shutdown_task.cancel()
            self.should_exit = True
            return
        if self.should_exit:
            drain.expedite()
            return
        drain.begin(f"signal:{signame}")
        updater.begin_shutdown()
        update_checker.begin_shutdown()
        loop = self._drain_loop
        if loop is None or not loop.is_running():
            self.should_exit = True
            return
        loop.call_soon_threadsafe(self._start_drain_shutdown_task, signame)

    def _start_drain_shutdown_task(self, signame: str) -> None:
        if self._drain_shutdown_task is not None and not self._drain_shutdown_task.done():
            return
        self._drain_shutdown_task = asyncio.create_task(self._stop_after_drain(signame))

    async def _stop_after_drain(self, signame: str) -> None:
        timeout = drain.remaining_seconds()
        active = drain.active_count()
        if active:
            print(f"[drain] received {signame}; waiting active={active} timeout={timeout}s")
        drained = await drain.wait_for_zero(timeout)
        if drained:
            print(f"[drain] drained; stopping server signame={signame}")
        else:
            print(f"[drain] timeout; forcing server stop signame={signame} active={drain.active_count()}")
        self.should_exit = True

    async def shutdown(self, sockets=None) -> None:
        """Share the drain deadline; cancel/join requests before lifespan flush.

        Uvicorn's stock shutdown cancels tasks but does not join their finalizers.
        A second signal expedites requests, never skips durable-state cleanup.
        """
        drain.begin("uvicorn_shutdown")
        updater.begin_shutdown()
        update_checker.begin_shutdown()
        for listener in self.servers:
            listener.close()
        for sock in sockets or ():
            sock.close()
        for connection in list(self.server_state.connections):
            connection.shutdown()
        try:
            await asyncio.wait_for(self._wait_tasks_to_complete(), drain.remaining_seconds())
        except asyncio.TimeoutError:
            tasks = list(self.server_state.tasks)
            for task in tasks:
                task.cancel("Parrot drain deadline exceeded")
            await asyncio.gather(*tasks, return_exceptions=True)
        await self.lifespan.shutdown()


async def _serve_with_graceful_drain(server: uvicorn.Server) -> None:
    if isinstance(server, _DrainAwareServer):
        server._drain_loop = asyncio.get_running_loop()
    await server.serve()


def main() -> None:
    startup_timing.log("process.module-load", started_ns=_PROCESS_START_NS)
    cfg = config.get()
    uvicorn_config = uvicorn.Config(
        app,
        host=cfg["listen"]["host"],
        port=cfg["listen"]["port"],
        log_level="warning",
        access_log=False,
    )
    server = _DrainAwareServer(uvicorn_config)
    asyncio.run(_serve_with_graceful_drain(server))


if __name__ == "__main__":
    main()
