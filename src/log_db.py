"""按月分库的业务日志。

文件名 logs/YYYY-MM.db，按北京时间判断月份。
六张表：
  - request_log             请求摘要（供统计与列表）
  - request_detail          大字段（headers / body / response_body）
  - retry_chain             重试链（每个渠道尝试一条记录）
  - upstream_attempt_usage  每次真实上游调用的不可变结算事实
  - proxy_chain             代理链（每个渠道尝试内的代理切换明细）
  - local_web_log           Parrot 本地 WebSearch/WebFetch 执行明细（历史表，停止写入）
  - search_call_log         搜索来源的每次真实上游调用与结算事实（独立顶层表）
  - mcp_call_log            MCP 服务的每次工具调用事实（独立顶层表）

写操作由 `_write_lock` 序列化；跨月自动切换连接。
"""

import copy
import hashlib
import heapq
import json
import os
import re
import shutil
import sqlite3
import threading
import time
import weakref
import zlib
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from functools import cmp_to_key
from pathlib import Path
from typing import Any, Literal

from . import config, json_bytes, model_metadata, model_pricing, model_reroute
from . import request_events
from .channel.base import UpstreamDispatchMetadata

_BJT = timezone(timedelta(hours=8))
_local = threading.local()
# 可重入：_get_conn 在新线程首次创建连接时自身需持锁做 CREATE TABLE，
# 而上层写函数先取锁再调 _get_conn；非重入锁会死锁。
_write_lock = threading.RLock()
_initialized = False
_log_dir: str | None = None
# Stale rows created before this process started were orphaned by a restart;
# later ones were abandoned by a live request path.
_PROCESS_STARTED_AT = time.time()

# 日志留存清理在独立锁下串行运行；真正删除 / VACUUM 时还会持有
# _write_lock，避免与请求流水写入交错。
_retention_lock = threading.Lock()
_retention_auto_lock = threading.Lock()
_last_retention_cleanup_key: tuple[int, str] | None = None

# 每线程仍通过 _local 缓存连接；额外登记是为了整月删除前可以关闭旧月的
# 空闲写连接，使 unlink 后磁盘空间能够立即回收，而不是等 worker 线程退出。
_write_conn_registry_lock = threading.Lock()
_write_conn_registry: dict[str, list[sqlite3.Connection]] = {}
# Owner thread per registered connection. A thread-local connection outlives its thread only
# through the registry, so connections of finished threads are closed when the next one opens
# (worker pools retire idle threads; without this every new thread leaked a file descriptor).
_write_conn_owner: dict[int, threading.Thread] = {}


def _prune_finished_thread_connections_locked() -> None:
    """Close registered connections whose owner thread has exited. Caller holds the registry lock."""
    for path, conns in list(_write_conn_registry.items()):
        keep = []
        for conn in conns:
            owner = _write_conn_owner.get(id(conn))
            if owner is not None and not owner.is_alive():
                _write_conn_owner.pop(id(conn), None)
                try:
                    conn.close()
                except Exception:
                    pass
            else:
                keep.append(conn)
        _write_conn_registry[path] = keep
_retired_log_paths: set[str] = set()

_MONTH_LOG_NAME_RE = re.compile(r"^(?P<year>\d{4})-(?P<month>\d{2})\.db$")
_RETENTION_MODE_FOREVER = "forever"
_RETENTION_MODE_DAYS = "days"
_RETENTION_CHILD_TABLES = ("request_detail", "retry_chain", "proxy_chain", "local_web_log")
_RETENTION_CALL_TABLES = {"search_call_log": "started_at", "mcp_call_log": "created_at"}
# SQLite VACUUM 在最坏情况下会临时占用约两倍原库空间；额外留出 10%（至少 512 MiB）
# 以容纳 WAL / 并发写入等波动。
_RETENTION_VACUUM_MIN_MARGIN_BYTES = 512 * 1024 * 1024


@dataclass(frozen=True)
class LogDbRef:
    """A concrete monthly database identity captured when a row is created."""

    month: str
    path: str


@dataclass(frozen=True)
class RequestLogHandle:
    request_id: str
    db: LogDbRef


@dataclass(frozen=True)
class RowLogHandle:
    table: Literal["retry_chain", "proxy_chain", "local_web_log", "search_call_log", "mcp_call_log"]
    row_id: int
    request_id: str
    db: LogDbRef

    def __int__(self) -> int:
        """Compatibility for old tests/diagnostics; production updates use handle."""

        return self.row_id


class HistoricalLogError(RuntimeError):
    """A historical month couldn't be queried read-only and must not be skipped."""


class RetentionPlanError(RuntimeError):
    """A retention plan cannot be safely executed in the current log state."""


# Compatibility lookup for call sites migrated incrementally.  The authoritative
# value is still the immutable handle returned by insert_pending; S5/S6 thread it
# explicitly through active request paths.
# The request lease (or explicit caller) owns the handle, not this index.
# Abandoned callers must not pin old months forever.
_request_handles: weakref.WeakValueDictionary[str, RequestLogHandle] = weakref.WeakValueDictionary()
# Weak references protect in-flight independent calls without retaining abandoned
# callers forever. Access is serialized by _write_lock, like _request_handles.
_active_call_handles: weakref.WeakValueDictionary[tuple[str, str, int], RowLogHandle] = weakref.WeakValueDictionary()


def _release_request_handle(request_id: str) -> None:
    _request_handles.pop(request_id, None)
    from . import drain
    drain.release_log_handle(request_id)


def _track_call_handle(handle: RowLogHandle) -> RowLogHandle:
    _active_call_handles[(handle.db.path, handle.table, handle.row_id)] = handle
    return handle


def _release_call_handle(handle: RowLogHandle) -> None:
    _active_call_handles.pop((handle.db.path, handle.table, handle.row_id), None)


def _active_call_ids(path: str, table: str) -> list[int]:
    return [handle.row_id for handle in list(_active_call_handles.values())
            if handle.db.path == path and handle.table == table]


def _resolve_log_dir() -> str:
    cfg = config.get()
    rel = cfg.get("logDir", "logs")
    if os.path.isabs(rel):
        return rel
    # Relative paths anchor to DATA_DIR (container: /app/data; source install: BASE_DIR).
    return os.path.join(config.DATA_DIR, rel)


def _store_log_bodies() -> bool:
    """Return whether full request/response payloads may be persisted."""

    return config.get().get("logStoreBodies", False) is not False


def _schema_sql() -> str:
    return """
    CREATE TABLE IF NOT EXISTS request_log (
      id                    INTEGER PRIMARY KEY AUTOINCREMENT,
      request_id            TEXT UNIQUE NOT NULL,
      created_at            REAL NOT NULL,
      finished_at           REAL,
      client_ip             TEXT,
      api_key_name          TEXT,
      requested_model       TEXT,
      final_channel_key     TEXT,
      final_channel_type    TEXT,
      final_model           TEXT,
      status                TEXT DEFAULT 'pending',
      http_status           INTEGER,
      error_message         TEXT,
      is_stream             INTEGER DEFAULT 1,
      msg_count             INTEGER DEFAULT 0,
      tool_count            INTEGER DEFAULT 0,
      input_tokens          INTEGER DEFAULT 0,
      output_tokens         INTEGER DEFAULT 0,
      cache_creation_tokens INTEGER DEFAULT 0,
      cache_read_tokens     INTEGER DEFAULT 0,
      -- Four business metrics from the final/terminal upstream route round.
      connect_time_ms       INTEGER,
      first_token_time_ms   INTEGER,
      idle_time_ms          INTEGER,
      total_time_ms         INTEGER,
      final_round_id        TEXT,
      -- Downstream/request lifecycle display only; never a business round total.
      request_elapsed_ms    INTEGER,
      request_upload_ms     INTEGER,
      response_headers_wait_ms INTEGER,
      response_body_first_byte_wait_ms INTEGER,
      retry_count           INTEGER DEFAULT 0,
      affinity_hit          INTEGER DEFAULT 0,
      fingerprint           TEXT,
      -- 入口协议：anthropic（/v1/messages）/ chat / responses。insert_pending 阶段确定。
      ingress_protocol      TEXT,
      -- 选中渠道的上游协议：anthropic / openai-chat / openai-responses。finish_* 阶段确定。
      upstream_protocol     TEXT,
      -- 上游传输层：http / ws。下游 WS 与 HTTP→WS 上游转换都用 ws 标记。
      upstream_transport    TEXT,
      -- 出站代理名称（proxy subsystem）。NULL / 空 = 直连。
      proxy_name            TEXT,
      -- 代理层字节数：统计经由该代理转发的上游 body bytes（请求 + 响应）。
      proxy_bytes_up        INTEGER DEFAULT 0,
      proxy_bytes_down      INTEGER DEFAULT 0,
      reasoning_effort      TEXT,
      fast_mode             INTEGER DEFAULT 0,
      -- Actual upstream tier observed at terminal response; request intent is separate.
      actual_service_tier   TEXT,
      -- Effective upstream model when it differs from the routed model. OpenAI OAuth
      -- reports a reroute here; API channels expose a dated snapshot name.
      upstream_actual_model TEXT,
      -- Conflicting OpenAI OAuth model signals; no effective model is asserted.
      model_signal_conflict TEXT,
      -- JSON of the upstream safety-review facts (use_cases / reasons / retry_model).
      safety_review         TEXT,
      -- Downstream request summary only; attempt accounting lives separately.
      usage_observed        INTEGER
    );
    CREATE INDEX IF NOT EXISTS idx_log_created ON request_log(created_at);
    CREATE INDEX IF NOT EXISTS idx_log_status ON request_log(status);
    CREATE INDEX IF NOT EXISTS idx_log_apikey ON request_log(api_key_name);
    CREATE INDEX IF NOT EXISTS idx_log_channel ON request_log(final_channel_key);
    CREATE INDEX IF NOT EXISTS idx_log_model ON request_log(requested_model);

    CREATE TABLE IF NOT EXISTS request_detail (
      request_id       TEXT PRIMARY KEY,
      request_headers  TEXT,
      request_body     TEXT,
      response_body    TEXT,
      -- 正文按 logBodyRetention 清理的时间；NULL = 未清理（含从未保存正文）。
      purged_at        REAL
    );

    CREATE TABLE IF NOT EXISTS retry_chain (
      id              INTEGER PRIMARY KEY AUTOINCREMENT,
      request_id      TEXT NOT NULL,
      attempt_order   INTEGER NOT NULL,
      channel_key     TEXT NOT NULL,
      channel_type    TEXT NOT NULL,
      model           TEXT NOT NULL,
      client_visible_model TEXT,
      started_at      REAL NOT NULL,
      -- Final/terminal route-round summary for this channel attempt.
      final_round_id  TEXT,
      connect_ms      INTEGER,
      first_byte_ms   INTEGER,
      idle_ms         INTEGER,
      request_upload_ms INTEGER,
      response_headers_wait_ms INTEGER,
      response_body_first_byte_wait_ms INTEGER,
      total_ms        INTEGER,
      -- Outer channel-attempt display duration; never added to round total.
      attempt_elapsed_ms INTEGER,
      session_wait_ms INTEGER,
      ended_at        REAL,
      outcome         TEXT,
      error_detail    TEXT,
      proxy_name      TEXT,
      bytes_up        INTEGER DEFAULT 0,
      bytes_down      INTEGER DEFAULT 0,
      -- Set immediately before the transport owns/sends the upstream request.
      dispatched_at   REAL,
      outbound_service_tier TEXT,
      upstream_protocol TEXT,
      binding_provider_id TEXT,
      binding_model_id TEXT,
      binding_pricing_key TEXT,
      binding_source TEXT,
      binding_json TEXT,
      binding_version TEXT,
      binding_revision TEXT,
      -- Cursor internal bridge response fact; never forwarded downstream.
      cursor_conversation_id TEXT,
      -- Error rule (user or preset) that handled this failed attempt.
      error_rule_id   TEXT,
      error_category  TEXT
    );
    CREATE INDEX IF NOT EXISTS idx_retry_req ON retry_chain(request_id);

    -- Immutable settlement facts: exactly one row per real upstream retry attempt.
    -- request_log remains the downstream-request summary for backward compatibility.
    CREATE TABLE IF NOT EXISTS upstream_attempt_usage (
      id                    INTEGER PRIMARY KEY AUTOINCREMENT,
      retry_attempt_id      INTEGER UNIQUE NOT NULL,
      root_request_id       TEXT NOT NULL,
      call_request_id       TEXT NOT NULL,
      attempt_order         INTEGER NOT NULL,
      channel_key           TEXT NOT NULL,
      channel_type          TEXT NOT NULL,
      model                 TEXT NOT NULL,
      pricing_model         TEXT,
      binding_provider_id   TEXT,
      binding_model_id      TEXT,
      binding_pricing_key   TEXT,
      binding_source        TEXT,
      binding_json          TEXT,
      binding_version       TEXT,
      binding_revision      TEXT,
      outcome               TEXT,
      usage_observed        INTEGER NOT NULL DEFAULT 0,
      input_tokens          INTEGER NOT NULL DEFAULT 0,
      output_tokens         INTEGER NOT NULL DEFAULT 0,
      cache_creation_tokens INTEGER NOT NULL DEFAULT 0,
      cache_creation_5m_tokens INTEGER,
      cache_creation_1h_tokens INTEGER,
      cache_read_tokens     INTEGER NOT NULL DEFAULT 0,
      service_tier          TEXT,
      outbound_service_tier TEXT,
      upstream_protocol     TEXT,
      dispatch_state        TEXT NOT NULL DEFAULT 'unknown',
      pricing_snapshot_json TEXT,
      pricing_version       TEXT,
      cost_source           TEXT NOT NULL,
      cost_ticks            INTEGER,
      settled_at            REAL NOT NULL,
      -- Inert compatibility columns from the removed Cursor event mechanism.
      -- Readers and writers use only the immutable live facts above.
      cursor_conversation_id TEXT,
      cursor_event_key       TEXT,
      cursor_event_timestamp_ms INTEGER,
      cursor_event_model     TEXT,
      cursor_event_kind      TEXT,
      cursor_event_input_tokens INTEGER,
      cursor_event_output_tokens INTEGER,
      cursor_event_cache_creation_tokens INTEGER,
      cursor_event_cache_read_tokens INTEGER,
      cursor_event_cost_ticks INTEGER,
      cursor_event_request_units REAL,
      cursor_event_reconciled_at REAL,
      cursor_event_superseded INTEGER NOT NULL DEFAULT 0
    );
    CREATE INDEX IF NOT EXISTS idx_attempt_usage_root ON upstream_attempt_usage(root_request_id);
    CREATE INDEX IF NOT EXISTS idx_attempt_usage_channel ON upstream_attempt_usage(channel_key);
    CREATE INDEX IF NOT EXISTS idx_attempt_usage_model ON upstream_attempt_usage(model);

    CREATE TABLE IF NOT EXISTS proxy_chain (
      id              INTEGER PRIMARY KEY AUTOINCREMENT,
      request_id      TEXT NOT NULL,
      retry_attempt_id INTEGER,
      attempt_order   INTEGER NOT NULL,
      -- proxy_chain is the route-round detail table; direct is stored explicitly.
      round_id        TEXT,
      transport       TEXT,
      request_mode    TEXT,
      proxy_name      TEXT NOT NULL,
      started_at      REAL NOT NULL,
      connect_ms      INTEGER,
      first_byte_ms   INTEGER,
      idle_ms         INTEGER,
      total_ms        INTEGER,
      dns_ms          INTEGER,
      tcp_ms          INTEGER,
      proxy_tcp_ms    INTEGER,
      proxy_tunnel_ms INTEGER,
      tls_ms          INTEGER,
      target_tls_ms   INTEGER,
      ws_handshake_ms INTEGER,
      request_upload_ms INTEGER,
      response_headers_wait_ms INTEGER,
      response_body_first_byte_wait_ms INTEGER,
      ended_at        REAL,
      outcome         TEXT,
      error_detail    TEXT,
      bytes_up        INTEGER DEFAULT 0,
      bytes_down      INTEGER DEFAULT 0
    );
    CREATE INDEX IF NOT EXISTS idx_proxy_chain_req ON proxy_chain(request_id);

    CREATE TABLE IF NOT EXISTS local_web_log (
      id              INTEGER PRIMARY KEY AUTOINCREMENT,
      request_id      TEXT NOT NULL,
      round_no        INTEGER DEFAULT 0,
      tool_name       TEXT NOT NULL,
      query           TEXT,
      url             TEXT,
      started_at      REAL NOT NULL,
      ended_at        REAL,
      status          TEXT,
      result_count    INTEGER DEFAULT 0,
      content_bytes   INTEGER DEFAULT 0,
      content_chars   INTEGER DEFAULT 0,
      error_message   TEXT
    );
    CREATE INDEX IF NOT EXISTS idx_local_web_req ON local_web_log(request_id);

    CREATE TABLE IF NOT EXISTS search_call_log (
      id                    INTEGER PRIMARY KEY AUTOINCREMENT,
      call_id               TEXT NOT NULL,
      attempt_no            INTEGER NOT NULL DEFAULT 0,
      origin                TEXT NOT NULL DEFAULT 'managed_round',
      request_id            TEXT,
      round_no              INTEGER DEFAULT 0,
      source_id             TEXT NOT NULL,
      source_type           TEXT NOT NULL,
      source_name           TEXT NOT NULL DEFAULT '',
      operation             TEXT NOT NULL DEFAULT 'search',
      credential_kind       TEXT NOT NULL DEFAULT '',
      credential_label      TEXT NOT NULL DEFAULT '',
      account_key           TEXT NOT NULL DEFAULT '',
      credential_index      INTEGER,
      model                 TEXT NOT NULL DEFAULT '',
      query                 TEXT,
      url                   TEXT,
      started_at            REAL NOT NULL,
      ended_at              REAL,
      status                TEXT NOT NULL DEFAULT 'running',
      error_code            TEXT,
      elapsed_ms            INTEGER,
      result_count          INTEGER NOT NULL DEFAULT 0,
      content_chars         INTEGER NOT NULL DEFAULT 0,
      input_tokens          INTEGER NOT NULL DEFAULT 0,
      output_tokens         INTEGER NOT NULL DEFAULT 0,
      cache_creation_tokens INTEGER NOT NULL DEFAULT 0,
      cache_read_tokens     INTEGER NOT NULL DEFAULT 0,
      usage_observed        INTEGER NOT NULL DEFAULT 0,
      pricing_model         TEXT,
      cost_source           TEXT NOT NULL DEFAULT 'unpriced',
      cost_ticks            INTEGER,
      settled_at            REAL
    );
    CREATE INDEX IF NOT EXISTS idx_search_call_started ON search_call_log(started_at);
    CREATE INDEX IF NOT EXISTS idx_search_call_source ON search_call_log(source_id, started_at);
    CREATE INDEX IF NOT EXISTS idx_search_call_req ON search_call_log(request_id);

    CREATE TABLE IF NOT EXISTS mcp_call_log (
      id               INTEGER PRIMARY KEY AUTOINCREMENT,
      call_id          TEXT NOT NULL,
      created_at       REAL NOT NULL,
      api_key_name     TEXT,
      client_name      TEXT,
      client_version   TEXT,
      protocol_version TEXT,
      tool_name        TEXT NOT NULL,
      params_json      TEXT,
      status           TEXT NOT NULL DEFAULT 'running',
      error_code       TEXT,
      error_message    TEXT,
      elapsed_ms       INTEGER,
      source_id        TEXT,
      source_type      TEXT,
      model            TEXT,
      provider         TEXT,
      account_key      TEXT,
      result_count     INTEGER NOT NULL DEFAULT 0,
      result_bytes     INTEGER NOT NULL DEFAULT 0,
      media_tokens     TEXT,
      video_request_id TEXT,
      input_tokens     INTEGER NOT NULL DEFAULT 0,
      output_tokens    INTEGER NOT NULL DEFAULT 0,
      cost_ticks       INTEGER
    );
    CREATE INDEX IF NOT EXISTS idx_mcp_call_started ON mcp_call_log(created_at);
    CREATE INDEX IF NOT EXISTS idx_mcp_call_key ON mcp_call_log(api_key_name, created_at);
    CREATE INDEX IF NOT EXISTS idx_mcp_call_tool ON mcp_call_log(tool_name, created_at);
    CREATE INDEX IF NOT EXISTS idx_mcp_call_id ON mcp_call_log(call_id);

    -- MCP 工具返回内容的大字段，与 mcp_call_log 分表，理由同 request_detail：
    -- 列表与统计只扫摘要表，不把工具返回的正文一起读出来。写入受
    -- logStoreBodies 控制，与实时日志正文同一开关。
    CREATE TABLE IF NOT EXISTS mcp_call_detail (
      call_id          TEXT PRIMARY KEY,
      created_at       REAL NOT NULL,
      result_body      TEXT,
      purged_at        REAL
    );
    CREATE INDEX IF NOT EXISTS idx_mcp_call_detail_started ON mcp_call_detail(created_at);
    """


def init() -> None:
    global _initialized, _log_dir
    if _initialized:
        return
    _log_dir = _resolve_log_dir()
    os.makedirs(_log_dir, exist_ok=True)
    # 预热当月连接
    _get_conn()
    _initialized = True
    path, _ = _current_db_path()
    print(f"[log_db] Using {path}")


def _db_ref_for_timestamp(timestamp: float | None = None) -> LogDbRef:
    assert _log_dir is not None
    dt = datetime.now(_BJT) if timestamp is None else datetime.fromtimestamp(float(timestamp), tz=_BJT)
    month = dt.strftime("%Y-%m")
    return LogDbRef(month=month, path=os.path.join(_log_dir, f"{month}.db"))


def _current_db_path() -> tuple[str, str]:
    ref = _db_ref_for_timestamp()
    return ref.path, ref.month


def _request_handle(value: str | RequestLogHandle) -> RequestLogHandle:
    if isinstance(value, RequestLogHandle):
        return value
    request_id = str(value)
    with _write_lock:
        known = _request_handles.get(request_id)
        if known is None and ":compact:" in request_id:
            root_id = request_id.split(":compact:", 1)[0]
            root = _request_handles.get(root_id)
            if root is not None:
                # Compact child calls have their own retry/proxy rows but must
                # remain in the parent's concrete monthly DB across rollover.
                known = RequestLogHandle(request_id=request_id, db=root.db)
    if known is not None:
        return known
    # Compatibility only for pre-handle callers that didn't originate through
    # insert_pending in this process.  New production paths pass the handle.
    return RequestLogHandle(request_id=request_id, db=_db_ref_for_timestamp())


def _row_handle(
    value: int | RowLogHandle,
    *,
    table: Literal["retry_chain", "proxy_chain", "local_web_log", "search_call_log", "mcp_call_log"],
    request: RequestLogHandle | None = None,
) -> RowLogHandle:
    if isinstance(value, RowLogHandle):
        if value.table != table:
            raise ValueError(f"row handle table mismatch: {value.table!r} != {table!r}")
        return value
    # A legacy integer carries no monthly identity. When the caller also has a
    # concrete request handle, bind the row to that request's DB rather than the
    # wall-clock month; standalone legacy updates retain their current-month rule.
    return RowLogHandle(
        table=table,
        row_id=int(value),
        request_id=request.request_id if request is not None else "",
        db=request.db if request is not None else _db_ref_for_timestamp(),
    )


def retain_request_handle(
    request_id: str,
    row_handle: RowLogHandle,
) -> RequestLogHandle:
    """Rebind a multi-round request after an intermediate finish popped it.

    Local WebSearch rounds are individually successful upstream calls, so the
    normal success logger removes the in-memory handle before orchestration
    knows another round is required. Rebinding to the completed attempt's DB
    keeps all later rounds in the original month without retaining terminal
    requests indefinitely.
    """

    root_request_id = _billing_root_request_id(str(request_id))
    handle = RequestLogHandle(request_id=root_request_id, db=row_handle.db)
    with _write_lock:
        _request_handles[root_request_id] = handle
        from . import drain
        drain.retain_log_handle(handle)
    return handle


def _ensure_migrations(conn: sqlite3.Connection) -> None:
    """对已存在的 request_log 表按需追加新列（老月份 DB 升级入口）。

    SQLite ADD COLUMN 无 IF NOT EXISTS 语法，需要先查 PRAGMA table_info。
    本函数调用方必须在持 `_write_lock` 的前提下调用；幂等，老列齐全时零开销。
    """
    cols = {row[1] for row in conn.execute("PRAGMA table_info(request_log)").fetchall()}
    changed = False
    if "ingress_protocol" not in cols:
        conn.execute("ALTER TABLE request_log ADD COLUMN ingress_protocol TEXT")
        changed = True
    if "upstream_protocol" not in cols:
        conn.execute("ALTER TABLE request_log ADD COLUMN upstream_protocol TEXT")
        changed = True
    if "upstream_transport" not in cols:
        conn.execute("ALTER TABLE request_log ADD COLUMN upstream_transport TEXT")
        changed = True
    if "proxy_name" not in cols:
        conn.execute("ALTER TABLE request_log ADD COLUMN proxy_name TEXT")
        changed = True
    if "reasoning_effort" not in cols:
        conn.execute("ALTER TABLE request_log ADD COLUMN reasoning_effort TEXT")
        changed = True
    if "proxy_bytes_up" not in cols:
        conn.execute("ALTER TABLE request_log ADD COLUMN proxy_bytes_up INTEGER DEFAULT 0")
        changed = True
    if "proxy_bytes_down" not in cols:
        conn.execute("ALTER TABLE request_log ADD COLUMN proxy_bytes_down INTEGER DEFAULT 0")
        changed = True
    if "fast_mode" not in cols:
        conn.execute("ALTER TABLE request_log ADD COLUMN fast_mode INTEGER DEFAULT 0")
        changed = True
    for col in (
        "idle_time_ms",
        "request_elapsed_ms",
        "request_upload_ms",
        "response_headers_wait_ms",
        "response_body_first_byte_wait_ms",
    ):
        if col not in cols:
            conn.execute(f"ALTER TABLE request_log ADD COLUMN {col} INTEGER")
            changed = True
    if "final_round_id" not in cols:
        conn.execute("ALTER TABLE request_log ADD COLUMN final_round_id TEXT")
        changed = True
    if "actual_service_tier" not in cols:
        conn.execute("ALTER TABLE request_log ADD COLUMN actual_service_tier TEXT")
        changed = True
    if "upstream_actual_model" not in cols:
        conn.execute("ALTER TABLE request_log ADD COLUMN upstream_actual_model TEXT")
        changed = True
    if "model_signal_conflict" not in cols:
        conn.execute("ALTER TABLE request_log ADD COLUMN model_signal_conflict TEXT")
        changed = True
    if "safety_review" not in cols:
        conn.execute("ALTER TABLE request_log ADD COLUMN safety_review TEXT")
        changed = True
    if "usage_observed" not in cols:
        conn.execute(
            "ALTER TABLE request_log ADD COLUMN usage_observed INTEGER"
        )
        changed = True

    attempt_usage_cols = {
        row[1] for row in conn.execute("PRAGMA table_info(upstream_attempt_usage)").fetchall()
    }
    if not attempt_usage_cols:
        conn.executescript("""
        CREATE TABLE IF NOT EXISTS upstream_attempt_usage (
          id INTEGER PRIMARY KEY AUTOINCREMENT, retry_attempt_id INTEGER UNIQUE NOT NULL,
          root_request_id TEXT NOT NULL, call_request_id TEXT NOT NULL,
          attempt_order INTEGER NOT NULL, channel_key TEXT NOT NULL,
          channel_type TEXT NOT NULL, model TEXT NOT NULL, pricing_model TEXT,
          binding_provider_id TEXT, binding_model_id TEXT, binding_pricing_key TEXT,
          binding_source TEXT, binding_json TEXT, binding_version TEXT,
          binding_revision TEXT,
          outcome TEXT, usage_observed INTEGER NOT NULL DEFAULT 0,
          input_tokens INTEGER NOT NULL DEFAULT 0, output_tokens INTEGER NOT NULL DEFAULT 0,
          cache_creation_tokens INTEGER NOT NULL DEFAULT 0,
          cache_creation_5m_tokens INTEGER, cache_creation_1h_tokens INTEGER,
          cache_read_tokens INTEGER NOT NULL DEFAULT 0,
          service_tier TEXT, outbound_service_tier TEXT,
          upstream_protocol TEXT,
          dispatch_state TEXT NOT NULL DEFAULT 'unknown',
          pricing_snapshot_json TEXT, pricing_version TEXT,
          cost_source TEXT NOT NULL, cost_ticks INTEGER, settled_at REAL NOT NULL,
          cursor_conversation_id TEXT, cursor_event_key TEXT,
          cursor_event_timestamp_ms INTEGER, cursor_event_model TEXT,
          cursor_event_kind TEXT, cursor_event_input_tokens INTEGER,
          cursor_event_output_tokens INTEGER,
          cursor_event_cache_creation_tokens INTEGER,
          cursor_event_cache_read_tokens INTEGER, cursor_event_cost_ticks INTEGER,
          cursor_event_request_units REAL, cursor_event_reconciled_at REAL,
          cursor_event_superseded INTEGER NOT NULL DEFAULT 0
        );
        CREATE INDEX IF NOT EXISTS idx_attempt_usage_root ON upstream_attempt_usage(root_request_id);
        CREATE INDEX IF NOT EXISTS idx_attempt_usage_channel ON upstream_attempt_usage(channel_key);
        CREATE INDEX IF NOT EXISTS idx_attempt_usage_model ON upstream_attempt_usage(model);
        """)
        changed = True
    else:
        # Recover from any interrupted/partial migration. Table existence alone
        # does not imply that the immutable settlement schema is complete.
        for col, ddl in (
            ("retry_attempt_id", "ALTER TABLE upstream_attempt_usage ADD COLUMN retry_attempt_id INTEGER"),
            ("root_request_id", "ALTER TABLE upstream_attempt_usage ADD COLUMN root_request_id TEXT NOT NULL DEFAULT ''"),
            ("call_request_id", "ALTER TABLE upstream_attempt_usage ADD COLUMN call_request_id TEXT NOT NULL DEFAULT ''"),
            ("attempt_order", "ALTER TABLE upstream_attempt_usage ADD COLUMN attempt_order INTEGER NOT NULL DEFAULT 0"),
            ("channel_key", "ALTER TABLE upstream_attempt_usage ADD COLUMN channel_key TEXT NOT NULL DEFAULT ''"),
            ("channel_type", "ALTER TABLE upstream_attempt_usage ADD COLUMN channel_type TEXT NOT NULL DEFAULT ''"),
            ("model", "ALTER TABLE upstream_attempt_usage ADD COLUMN model TEXT NOT NULL DEFAULT ''"),
            ("pricing_model", "ALTER TABLE upstream_attempt_usage ADD COLUMN pricing_model TEXT"),
            ("binding_provider_id", "ALTER TABLE upstream_attempt_usage ADD COLUMN binding_provider_id TEXT"),
            ("binding_model_id", "ALTER TABLE upstream_attempt_usage ADD COLUMN binding_model_id TEXT"),
            ("binding_pricing_key", "ALTER TABLE upstream_attempt_usage ADD COLUMN binding_pricing_key TEXT"),
            ("binding_source", "ALTER TABLE upstream_attempt_usage ADD COLUMN binding_source TEXT"),
            ("binding_json", "ALTER TABLE upstream_attempt_usage ADD COLUMN binding_json TEXT"),
            ("binding_version", "ALTER TABLE upstream_attempt_usage ADD COLUMN binding_version TEXT"),
            ("binding_revision", "ALTER TABLE upstream_attempt_usage ADD COLUMN binding_revision TEXT"),
            ("outcome", "ALTER TABLE upstream_attempt_usage ADD COLUMN outcome TEXT"),
            ("usage_observed", "ALTER TABLE upstream_attempt_usage ADD COLUMN usage_observed INTEGER NOT NULL DEFAULT 0"),
            ("input_tokens", "ALTER TABLE upstream_attempt_usage ADD COLUMN input_tokens INTEGER NOT NULL DEFAULT 0"),
            ("output_tokens", "ALTER TABLE upstream_attempt_usage ADD COLUMN output_tokens INTEGER NOT NULL DEFAULT 0"),
            ("cache_creation_tokens", "ALTER TABLE upstream_attempt_usage ADD COLUMN cache_creation_tokens INTEGER NOT NULL DEFAULT 0"),
            ("cache_creation_5m_tokens", "ALTER TABLE upstream_attempt_usage ADD COLUMN cache_creation_5m_tokens INTEGER"),
            ("cache_creation_1h_tokens", "ALTER TABLE upstream_attempt_usage ADD COLUMN cache_creation_1h_tokens INTEGER"),
            ("cache_read_tokens", "ALTER TABLE upstream_attempt_usage ADD COLUMN cache_read_tokens INTEGER NOT NULL DEFAULT 0"),
            ("service_tier", "ALTER TABLE upstream_attempt_usage ADD COLUMN service_tier TEXT"),
            ("outbound_service_tier", "ALTER TABLE upstream_attempt_usage ADD COLUMN outbound_service_tier TEXT"),
            ("upstream_protocol", "ALTER TABLE upstream_attempt_usage ADD COLUMN upstream_protocol TEXT"),
            ("dispatch_state", "ALTER TABLE upstream_attempt_usage ADD COLUMN dispatch_state TEXT NOT NULL DEFAULT 'unknown'"),
            ("pricing_snapshot_json", "ALTER TABLE upstream_attempt_usage ADD COLUMN pricing_snapshot_json TEXT"),
            ("pricing_version", "ALTER TABLE upstream_attempt_usage ADD COLUMN pricing_version TEXT"),
            ("cost_source", "ALTER TABLE upstream_attempt_usage ADD COLUMN cost_source TEXT NOT NULL DEFAULT 'unpriced'"),
            ("cost_ticks", "ALTER TABLE upstream_attempt_usage ADD COLUMN cost_ticks INTEGER"),
            ("settled_at", "ALTER TABLE upstream_attempt_usage ADD COLUMN settled_at REAL NOT NULL DEFAULT 0"),
            ("cursor_conversation_id", "ALTER TABLE upstream_attempt_usage ADD COLUMN cursor_conversation_id TEXT"),
            ("cursor_event_key", "ALTER TABLE upstream_attempt_usage ADD COLUMN cursor_event_key TEXT"),
            ("cursor_event_timestamp_ms", "ALTER TABLE upstream_attempt_usage ADD COLUMN cursor_event_timestamp_ms INTEGER"),
            ("cursor_event_model", "ALTER TABLE upstream_attempt_usage ADD COLUMN cursor_event_model TEXT"),
            ("cursor_event_kind", "ALTER TABLE upstream_attempt_usage ADD COLUMN cursor_event_kind TEXT"),
            ("cursor_event_input_tokens", "ALTER TABLE upstream_attempt_usage ADD COLUMN cursor_event_input_tokens INTEGER"),
            ("cursor_event_output_tokens", "ALTER TABLE upstream_attempt_usage ADD COLUMN cursor_event_output_tokens INTEGER"),
            ("cursor_event_cache_creation_tokens", "ALTER TABLE upstream_attempt_usage ADD COLUMN cursor_event_cache_creation_tokens INTEGER"),
            ("cursor_event_cache_read_tokens", "ALTER TABLE upstream_attempt_usage ADD COLUMN cursor_event_cache_read_tokens INTEGER"),
            ("cursor_event_cost_ticks", "ALTER TABLE upstream_attempt_usage ADD COLUMN cursor_event_cost_ticks INTEGER"),
            ("cursor_event_request_units", "ALTER TABLE upstream_attempt_usage ADD COLUMN cursor_event_request_units REAL"),
            ("cursor_event_reconciled_at", "ALTER TABLE upstream_attempt_usage ADD COLUMN cursor_event_reconciled_at REAL"),
            ("cursor_event_superseded", "ALTER TABLE upstream_attempt_usage ADD COLUMN cursor_event_superseded INTEGER NOT NULL DEFAULT 0"),
        ):
            if col not in attempt_usage_cols:
                conn.execute(ddl)
                changed = True
    conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_attempt_usage_retry ON upstream_attempt_usage(retry_attempt_id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_attempt_usage_root ON upstream_attempt_usage(root_request_id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_attempt_usage_channel ON upstream_attempt_usage(channel_key)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_attempt_usage_model ON upstream_attempt_usage(model)")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_attempt_cursor_conversation "
        "ON upstream_attempt_usage(channel_key, cursor_conversation_id)"
    )
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_attempt_cursor_event "
        "ON upstream_attempt_usage(cursor_event_key) "
        "WHERE cursor_event_key IS NOT NULL"
    )
    # retry_chain migration
    retry_cols = {row[1] for row in conn.execute("PRAGMA table_info(retry_chain)").fetchall()}
    if retry_cols and "proxy_name" not in retry_cols:
        conn.execute("ALTER TABLE retry_chain ADD COLUMN proxy_name TEXT")
        changed = True
    if retry_cols and "bytes_up" not in retry_cols:
        conn.execute("ALTER TABLE retry_chain ADD COLUMN bytes_up INTEGER DEFAULT 0")
        changed = True
    if retry_cols and "bytes_down" not in retry_cols:
        conn.execute("ALTER TABLE retry_chain ADD COLUMN bytes_down INTEGER DEFAULT 0")
        changed = True
    if retry_cols:
        for col in (
            "idle_ms",
            "attempt_elapsed_ms",
            "session_wait_ms",
            "request_upload_ms",
            "response_headers_wait_ms",
            "response_body_first_byte_wait_ms",
            "total_ms",
        ):
            if col not in retry_cols:
                conn.execute(f"ALTER TABLE retry_chain ADD COLUMN {col} INTEGER")
                changed = True
        if "final_round_id" not in retry_cols:
            conn.execute("ALTER TABLE retry_chain ADD COLUMN final_round_id TEXT")
            changed = True
    if retry_cols and "outbound_service_tier" not in retry_cols:
        conn.execute("ALTER TABLE retry_chain ADD COLUMN outbound_service_tier TEXT")
        changed = True
    if retry_cols and "dispatched_at" not in retry_cols:
        conn.execute("ALTER TABLE retry_chain ADD COLUMN dispatched_at REAL")
        changed = True
    if retry_cols:
        for col in (
            "upstream_protocol", "client_visible_model",
            "binding_provider_id", "binding_model_id",
            "binding_pricing_key", "binding_source", "binding_json",
            "binding_version", "binding_revision", "cursor_conversation_id",
            "error_rule_id", "error_category",
        ):
            if col not in retry_cols:
                conn.execute(f"ALTER TABLE retry_chain ADD COLUMN {col} TEXT")
                changed = True
        if "started_at" in retry_cols:
            conn.execute("CREATE INDEX IF NOT EXISTS idx_retry_started ON retry_chain(started_at)")
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_retry_cursor_conversation "
            "ON retry_chain(channel_key, cursor_conversation_id)"
        )

    proxy_cols = {row[1] for row in conn.execute("PRAGMA table_info(proxy_chain)").fetchall()}
    if not proxy_cols:
        conn.execute("""CREATE TABLE IF NOT EXISTS proxy_chain (
          id              INTEGER PRIMARY KEY AUTOINCREMENT,
          request_id      TEXT NOT NULL,
          retry_attempt_id INTEGER,
          attempt_order   INTEGER NOT NULL,
          round_id        TEXT,
          transport       TEXT,
          request_mode    TEXT,
          proxy_name      TEXT NOT NULL,
          started_at      REAL NOT NULL,
          connect_ms      INTEGER,
          first_byte_ms   INTEGER,
          idle_ms         INTEGER,
          total_ms        INTEGER,
          dns_ms          INTEGER,
          tcp_ms          INTEGER,
          proxy_tcp_ms    INTEGER,
          proxy_tunnel_ms INTEGER,
          tls_ms          INTEGER,
          target_tls_ms   INTEGER,
          ws_handshake_ms INTEGER,
          request_upload_ms INTEGER,
          response_headers_wait_ms INTEGER,
          response_body_first_byte_wait_ms INTEGER,
          ended_at        REAL,
          outcome         TEXT,
          error_detail    TEXT,
          bytes_up        INTEGER DEFAULT 0,
          bytes_down      INTEGER DEFAULT 0
        )""")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_proxy_chain_req ON proxy_chain(request_id)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_proxy_chain_round ON proxy_chain(round_id)")
        changed = True
    else:
        for col, ddl in (
            ("retry_attempt_id", "ALTER TABLE proxy_chain ADD COLUMN retry_attempt_id INTEGER"),
            ("attempt_order", "ALTER TABLE proxy_chain ADD COLUMN attempt_order INTEGER DEFAULT 0"),
            ("round_id", "ALTER TABLE proxy_chain ADD COLUMN round_id TEXT"),
            ("transport", "ALTER TABLE proxy_chain ADD COLUMN transport TEXT"),
            ("request_mode", "ALTER TABLE proxy_chain ADD COLUMN request_mode TEXT"),
            ("connect_ms", "ALTER TABLE proxy_chain ADD COLUMN connect_ms INTEGER"),
            ("first_byte_ms", "ALTER TABLE proxy_chain ADD COLUMN first_byte_ms INTEGER"),
            ("idle_ms", "ALTER TABLE proxy_chain ADD COLUMN idle_ms INTEGER"),
            ("total_ms", "ALTER TABLE proxy_chain ADD COLUMN total_ms INTEGER"),
            ("dns_ms", "ALTER TABLE proxy_chain ADD COLUMN dns_ms INTEGER"),
            ("tcp_ms", "ALTER TABLE proxy_chain ADD COLUMN tcp_ms INTEGER"),
            ("proxy_tcp_ms", "ALTER TABLE proxy_chain ADD COLUMN proxy_tcp_ms INTEGER"),
            ("proxy_tunnel_ms", "ALTER TABLE proxy_chain ADD COLUMN proxy_tunnel_ms INTEGER"),
            ("tls_ms", "ALTER TABLE proxy_chain ADD COLUMN tls_ms INTEGER"),
            ("target_tls_ms", "ALTER TABLE proxy_chain ADD COLUMN target_tls_ms INTEGER"),
            ("ws_handshake_ms", "ALTER TABLE proxy_chain ADD COLUMN ws_handshake_ms INTEGER"),
            ("request_upload_ms", "ALTER TABLE proxy_chain ADD COLUMN request_upload_ms INTEGER"),
            ("response_headers_wait_ms", "ALTER TABLE proxy_chain ADD COLUMN response_headers_wait_ms INTEGER"),
            ("response_body_first_byte_wait_ms", "ALTER TABLE proxy_chain ADD COLUMN response_body_first_byte_wait_ms INTEGER"),
            ("bytes_up", "ALTER TABLE proxy_chain ADD COLUMN bytes_up INTEGER DEFAULT 0"),
            ("bytes_down", "ALTER TABLE proxy_chain ADD COLUMN bytes_down INTEGER DEFAULT 0"),
        ):
            if col not in proxy_cols:
                conn.execute(ddl)
                changed = True
        conn.execute("CREATE INDEX IF NOT EXISTS idx_proxy_chain_req ON proxy_chain(request_id)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_proxy_chain_round ON proxy_chain(round_id)")

    local_web_cols = {row[1] for row in conn.execute("PRAGMA table_info(local_web_log)").fetchall()}
    if not local_web_cols:
        conn.execute("""CREATE TABLE IF NOT EXISTS local_web_log (
          id              INTEGER PRIMARY KEY AUTOINCREMENT,
          request_id      TEXT NOT NULL,
          round_no        INTEGER DEFAULT 0,
          tool_name       TEXT NOT NULL,
          query           TEXT,
          url             TEXT,
          started_at      REAL NOT NULL,
          ended_at        REAL,
          status          TEXT,
          result_count    INTEGER DEFAULT 0,
          content_bytes   INTEGER DEFAULT 0,
          content_chars   INTEGER DEFAULT 0,
          error_message   TEXT
        )""")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_local_web_req ON local_web_log(request_id)")
        changed = True
    else:
        for col, ddl in (
            ("round_no", "ALTER TABLE local_web_log ADD COLUMN round_no INTEGER DEFAULT 0"),
            ("query", "ALTER TABLE local_web_log ADD COLUMN query TEXT"),
            ("url", "ALTER TABLE local_web_log ADD COLUMN url TEXT"),
            ("ended_at", "ALTER TABLE local_web_log ADD COLUMN ended_at REAL"),
            ("status", "ALTER TABLE local_web_log ADD COLUMN status TEXT"),
            ("result_count", "ALTER TABLE local_web_log ADD COLUMN result_count INTEGER DEFAULT 0"),
            ("content_bytes", "ALTER TABLE local_web_log ADD COLUMN content_bytes INTEGER DEFAULT 0"),
            ("content_chars", "ALTER TABLE local_web_log ADD COLUMN content_chars INTEGER DEFAULT 0"),
            ("error_message", "ALTER TABLE local_web_log ADD COLUMN error_message TEXT"),
        ):
            if col not in local_web_cols:
                conn.execute(ddl)
                changed = True
        conn.execute("CREATE INDEX IF NOT EXISTS idx_local_web_req ON local_web_log(request_id)")
    # 正文保留策略的清理标记；ADD COLUMN 只改 schema，不重写已有数据页。
    for table in ("request_detail", "mcp_call_detail"):
        detail_cols = {row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
        if detail_cols and "purged_at" not in detail_cols:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN purged_at REAL")
            changed = True
    if changed:
        conn.commit()


def _get_conn_for_ref(ref: LogDbRef) -> sqlite3.Connection:
    """Return a write connection permanently bound to ``ref.path``.

    Connections are cached per thread *by path*, so a request that crosses the
    Beijing month boundary can still update its original DB.  We intentionally
    don't close the old-month connection just because the wall month changed.
    """

    if _log_dir is None:
        raise RuntimeError("log_db.init() not called")
    with _write_conn_registry_lock:
        if ref.path in _retired_log_paths:
            # 整月留存清理已经删除过这个文件；绝不能因旧 RequestLogHandle
            # 或跨月迟到写入而创建一个同名空库。
            raise RetentionPlanError(f"log database was removed by retention cleanup: {ref.path}")
    cache = getattr(_local, "write_conns", None)
    if cache is None:
        cache = {}
        _local.write_conns = cache
    conn = cache.get(ref.path)
    if conn is not None:
        # 留存清理可从其它 worker 线程关闭旧月的闲置连接。其 thread-local
        # cache 仍可能留着对象，先探测并丢弃已关闭连接。
        try:
            conn.execute("SELECT 1")
        except sqlite3.ProgrammingError:
            cache.pop(ref.path, None)
            conn = None
    if conn is None:
        # Journal-mode negotiation is itself a schema-level write. Serialize the
        # COMPLETE cold open, not just CREATE/migrations: concurrent DELETE→WAL
        # upgrades can fail immediately with SQLITE_BUSY despite busy_timeout.
        with _write_lock:
            with _write_conn_registry_lock:
                if ref.path in _retired_log_paths:
                    # Retention may have won while this cold opener waited.
                    raise RetentionPlanError(f"log database was removed by retention cleanup: {ref.path}")
            # check_same_thread=False allows retention to close retired idle
            # connections under this lock; ordinary access remains thread-local.
            # No statement cache: a cached statement keeps SQLite's copy of its
            # last bound request/response body until that SQL runs again.
            conn = sqlite3.connect(ref.path, timeout=10, check_same_thread=False, cached_statements=0)
            try:
                conn.row_factory = sqlite3.Row
                conn.execute("PRAGMA journal_mode=WAL")
                conn.execute("PRAGMA synchronous=NORMAL")
                conn.execute("PRAGMA busy_timeout=5000")
                conn.executescript(_schema_sql())
                _ensure_migrations(conn)
                conn.commit()
            except BaseException:
                conn.close()
                raise
            try:
                _install_stats_triggers(conn, ref.path)
            except Exception as exc:
                # Without the triggers this file's closed days are never cached.
                _stats_untracked_paths.add(_stats_path_key(ref.path))
                print(f"[log_db] statistics write tracking unavailable: {exc}")
            cache[ref.path] = conn
            with _write_conn_registry_lock:
                _prune_finished_thread_connections_locked()
                _write_conn_registry.setdefault(ref.path, []).append(conn)
                _write_conn_owner[id(conn)] = threading.current_thread()
    # Legacy introspection compatibility only; write routing never reads these.
    _local.conn = conn
    _local.month = ref.month
    return conn


def _get_conn() -> sqlite3.Connection:
    """Return the current-month write connection for non-request maintenance."""

    return _get_conn_for_ref(_db_ref_for_timestamp())


def _open_readonly(path: str) -> sqlite3.Connection:
    try:
        uri = f"{Path(path).resolve().as_uri()}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=10)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only=ON")
        conn.execute("PRAGMA busy_timeout=5000")
        return conn
    except Exception as exc:
        raise HistoricalLogError(f"cannot open historical log read-only: {path}: {exc}") from exc


def _get_conn_for_month(month: str) -> sqlite3.Connection | None:
    """Open an existing month read-only; this function never runs migrations."""

    if _log_dir is None:
        return None
    path = os.path.join(_log_dir, f"{month}.db")
    if not os.path.exists(path):
        return None
    return _open_readonly(path)


def migrate_month_schema(month: str) -> None:
    """Explicit write migration entry; ordinary historical reads never call it."""

    if _log_dir is None:
        raise RuntimeError("log_db.init() not called")
    path = os.path.join(_log_dir, f"{month}.db")
    if not os.path.exists(path):
        raise FileNotFoundError(path)
    conn = sqlite3.connect(path, timeout=10)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=5000")
        with _write_lock:
            conn.executescript(_schema_sql())
            _ensure_migrations(conn)
            conn.commit()
    finally:
        conn.close()
        _invalidate_summary_prefixes()


def checkpoint() -> None:
    # 留存清理/压缩会长期独占写锁；checkpoint 是最佳努力维护，不应因此阻塞
    # FastAPI event loop。抢不到锁时交给下一轮即可。
    if not _write_lock.acquire(blocking=False):
        return
    try:
        try:
            _get_conn().execute("PRAGMA wal_checkpoint(TRUNCATE)")
        except sqlite3.OperationalError:
            pass
    finally:
        _write_lock.release()


# ─── 请求日志留存 ───────────────────────────────────────────────────


def retention_policy(cfg: dict | None = None) -> dict[str, Any]:
    """返回 fail-closed 的请求日志留存策略。

    缺失、类型错误或非法天数一律按 ``forever`` 处理，避免手工改坏 config 后
    意外触发历史日志删除。
    """

    cfg = cfg if isinstance(cfg, dict) else config.get()
    raw = cfg.get("logRetention") if isinstance(cfg, dict) else None
    if not isinstance(raw, dict):
        return {"mode": _RETENTION_MODE_FOREVER, "days": None}
    if raw.get("mode") != _RETENTION_MODE_DAYS:
        return {"mode": _RETENTION_MODE_FOREVER, "days": None}
    value = raw.get("days")
    if isinstance(value, bool):
        return {"mode": _RETENTION_MODE_FOREVER, "days": None}
    try:
        days = int(value)
    except (TypeError, ValueError):
        return {"mode": _RETENTION_MODE_FOREVER, "days": None}
    if isinstance(value, float) and not value.is_integer():
        return {"mode": _RETENTION_MODE_FOREVER, "days": None}
    if days < 1:
        return {"mode": _RETENTION_MODE_FOREVER, "days": None}
    return {"mode": _RETENTION_MODE_DAYS, "days": days}


def update_retention_settings(
    *,
    mode: str | None = None,
    days: Any = None,
    log_store_bodies: bool | None = None,
    expected_policy: dict[str, Any] | None = None,
    expected_log_store_bodies: bool | None = None,
) -> dict[str, Any]:
    """Atomically persist a safe retention-policy/body-storage patch.

    The retention lock serializes this mutation with plan application.  Both
    fields are applied to one ``config.update`` candidate so a persistence
    failure cannot publish either half.  Destructive policy transitions remain
    exclusive to ``plan_retention`` / ``apply_retention_plan``.
    """

    if mode not in {None, _RETENTION_MODE_FOREVER, _RETENTION_MODE_DAYS}:
        raise RetentionPlanError("日志留存模式无效")
    if mode == _RETENTION_MODE_FOREVER and days is not None:
        raise RetentionPlanError("永久保留模式不能设置保留天数")
    target_days = _require_retention_days(days) if mode == _RETENTION_MODE_DAYS else None
    if log_store_bodies is not None and not isinstance(log_store_bodies, bool):
        raise RetentionPlanError("日志正文保存设置必须是布尔值")

    if not _retention_lock.acquire(blocking=False):
        return {"ok": False, "error": "busy", "reason": "已有日志留存清理正在执行，请完成后再修改。"}
    try:
        before = config.get()
        before_policy = retention_policy(before)
        before_bodies = before.get("logStoreBodies", False) is not False
        if expected_policy is not None:
            normalized_expected = retention_policy({"logRetention": expected_policy})
            if normalized_expected != before_policy:
                return {
                    "ok": False,
                    "error": "revision_conflict",
                    "reason": "日志留存设置在保存前已被修改",
                }
        if expected_log_store_bodies is not None and bool(expected_log_store_bodies) != before_bodies:
            return {
                "ok": False,
                "error": "revision_conflict",
                "reason": "日志正文保存设置在保存前已被修改",
            }

        target_policy = before_policy if mode is None else {
            "mode": mode,
            "days": target_days if mode == _RETENTION_MODE_DAYS else None,
        }
        dangerous = (
            before_policy["mode"] == _RETENTION_MODE_FOREVER
            and target_policy["mode"] == _RETENTION_MODE_DAYS
        ) or (
            before_policy["mode"] == _RETENTION_MODE_DAYS
            and target_policy["mode"] == _RETENTION_MODE_DAYS
            and int(target_policy["days"]) < int(before_policy["days"])
        )
        if dangerous:
            return {
                "ok": False,
                "error": "plan_required",
                "reason": "缩短日志留存期必须先扫描并确认清理计划",
            }

        target_bodies = before_bodies if log_store_bodies is None else log_store_bodies
        policy_changed = target_policy != before_policy
        bodies_changed = target_bodies != before_bodies
        if not policy_changed and not bodies_changed:
            return {
                "ok": True,
                "changed": False,
                "policy": before_policy,
                "log_store_bodies": before_bodies,
            }

        stale = False

        def mutate(candidate: dict[str, Any]) -> None:
            nonlocal stale
            live_policy = retention_policy(candidate)
            live_bodies = candidate.get("logStoreBodies", False) is not False
            if live_policy != before_policy or live_bodies != before_bodies:
                stale = True
                raise RetentionPlanError("日志留存设置在保存前已被修改")
            if policy_changed:
                candidate["logRetention"] = dict(target_policy)
            if bodies_changed:
                candidate["logStoreBodies"] = target_bodies

        try:
            saved = config.update(mutate)
        except RetentionPlanError as exc:
            if stale:
                return {"ok": False, "error": "revision_conflict", "reason": str(exc)}
            return {"ok": False, "error": "persist_failed", "reason": f"保存日志留存设置失败：{exc}"}
        except Exception as exc:
            return {"ok": False, "error": "persist_failed", "reason": f"保存日志留存设置失败：{exc}"}

        if policy_changed:
            if target_policy["mode"] == _RETENTION_MODE_FOREVER:
                global _last_retention_cleanup_key
                with _retention_auto_lock:
                    _last_retention_cleanup_key = None
            else:
                _mark_retention_cleanup(int(target_policy["days"]), time.time())
        return {
            "ok": True,
            "changed": True,
            "policy": retention_policy(saved),
            "log_store_bodies": saved.get("logStoreBodies", False) is not False,
        }
    finally:
        _retention_lock.release()


def set_retention_forever() -> dict[str, Any]:
    """关闭自动留存清理（不删除现有日志）。"""

    global _last_retention_cleanup_key
    if not _retention_lock.acquire(blocking=False):
        return {"ok": False, "reason": "已有日志留存清理正在执行，请完成后再切换。"}
    try:
        config.update(lambda cfg: cfg.__setitem__(
            "logRetention", {"mode": _RETENTION_MODE_FOREVER, "days": None},
        ))
        with _retention_auto_lock:
            _last_retention_cleanup_key = None
        return {"ok": True, "policy": retention_policy()}
    except Exception as exc:
        return {"ok": False, "reason": f"保存日志留存设置失败：{exc}"}
    finally:
        _retention_lock.release()


def extend_retention_days(days: Any) -> dict[str, Any]:
    """在已启用按天留存时延长保留天数，不触发即时清理。

    仅允许 ``new_days > current_days``。缩短留存期会扩大删除范围，必须经由
    ``plan_retention()`` / ``apply_retention_plan()`` 的双重确认路径处理。
    """

    new_days = _require_retention_days(days)
    if not _retention_lock.acquire(blocking=False):
        return {"ok": False, "reason": "已有日志留存清理正在执行，请完成后再修改。"}
    try:
        current = retention_policy()
        if current["mode"] != _RETENTION_MODE_DAYS:
            return {"ok": False, "reason": "当前不是按天留存模式，请重新进入数据留存页面。"}
        old_days = int(current["days"])
        if new_days <= old_days:
            return {
                "ok": False,
                "reason": "延长保留天数必须大于当前值；缩短留存期请走清理预览确认。",
            }
        config.update(lambda cfg: cfg.__setitem__(
            "logRetention", {"mode": _RETENTION_MODE_DAYS, "days": new_days},
        ))
        # 延长留存期不会产生新的删除范围；今天不必再触发一次自动扫描，明日会按
        # 新天数继续日常收敛。此前已经被旧策略清理的数据当然无法恢复。
        _mark_retention_cleanup(new_days, time.time())
        return {
            "ok": True,
            "old_days": old_days,
            "days": new_days,
            "policy": retention_policy(),
        }
    except Exception as exc:
        return {"ok": False, "reason": f"保存日志留存设置失败：{exc}"}
    finally:
        _retention_lock.release()


def retention_cleanup_busy() -> bool:
    return _retention_lock.locked()


def _require_retention_days(value: Any) -> int:
    if isinstance(value, bool):
        raise RetentionPlanError("保留天数必须是大于等于 1 的整数")
    try:
        days = int(value)
    except (TypeError, ValueError) as exc:
        raise RetentionPlanError("保留天数必须是大于等于 1 的整数") from exc
    if isinstance(value, float) and not value.is_integer():
        raise RetentionPlanError("保留天数必须是大于等于 1 的整数")
    if days < 1:
        raise RetentionPlanError("保留天数必须是大于等于 1 的整数")
    return days


def _monthly_log_files() -> list[tuple[str, str]]:
    """列出严格符合 YYYY-MM.db 的月度业务日志文件。

    不匹配的 .db（例如用户另外放在 logDir 的库）永远不纳入留存计划，避免
    配置错误扩大删除范围。
    """

    if _log_dir is None or not os.path.isdir(_log_dir):
        return []
    out: list[tuple[str, str]] = []
    for entry in os.scandir(_log_dir):
        if not entry.is_file(follow_symlinks=False):
            continue
        match = _MONTH_LOG_NAME_RE.fullmatch(entry.name)
        if not match:
            continue
        try:
            year = int(match.group("year"))
            month_num = int(match.group("month"))
            datetime(year, month_num, 1, tzinfo=_BJT)
        except (TypeError, ValueError, OverflowError):
            continue
        out.append((entry.name[:-3], entry.path))
    return sorted(out)


def _log_bundle_bytes(path: str) -> int:
    total = 0
    for suffix in ("", "-wal", "-shm"):
        try:
            total += int(os.path.getsize(path + suffix))
        except OSError:
            pass
    return total


def _existing_tables(conn: sqlite3.Connection) -> set[str]:
    return {
        str(row[0])
        for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    }


def _read_retention_metadata(path: str, cutoff: float) -> dict[str, Any]:
    conn = _open_readonly(path)
    try:
        tables = _existing_tables(conn)
        if "request_log" not in tables:
            raise RetentionPlanError("缺少 request_log 表")
        columns = {
            str(row[1])
            for row in conn.execute("PRAGMA table_info(request_log)").fetchall()
        }
        if "request_id" not in columns or "created_at" not in columns:
            raise RetentionPlanError("request_log 缺少 request_id 或 created_at 列")
        row = conn.execute(
            """SELECT COUNT(*) AS total_requests,
                      SUM(CASE WHEN created_at < ? THEN 1 ELSE 0 END) AS expired_requests
                 FROM request_log""",
            (float(cutoff),),
        ).fetchone()
        independent_total = independent_expired = 0
        for table, timestamp in _RETENTION_CALL_TABLES.items():
            if table not in tables:
                continue
            counts = conn.execute(
                f"SELECT COUNT(*), SUM(CASE WHEN {timestamp} < ? THEN 1 ELSE 0 END) FROM {table}",
                (float(cutoff),),
            ).fetchone()
            independent_total += int(counts[0] or 0)
            independent_expired += int(counts[1] or 0)
        if "mcp_call_detail" in tables:
            # A detail follows its call's start time, even if the result was
            # written much later; orphaned historical details use their own time.
            timestamp = (
                "COALESCE((SELECT created_at FROM mcp_call_log m "
                "WHERE m.call_id=mcp_call_detail.call_id LIMIT 1), mcp_call_detail.created_at)"
                if "mcp_call_log" in tables else "created_at"
            )
            counts = conn.execute(
                f"SELECT COUNT(*), SUM(CASE WHEN {timestamp} < ? THEN 1 ELSE 0 END) FROM mcp_call_detail",
                (float(cutoff),),
            ).fetchone()
            independent_total += int(counts[0] or 0)
            independent_expired += int(counts[1] or 0)
        page_size = int(conn.execute("PRAGMA page_size").fetchone()[0] or 0)
        page_count = int(conn.execute("PRAGMA page_count").fetchone()[0] or 0)
        freelist_pages = int(conn.execute("PRAGMA freelist_count").fetchone()[0] or 0)
        return {
            "live_bytes": page_size * max(0, page_count - freelist_pages),
            "total_requests": int(row["total_requests"] or 0),
            "expired_requests": int(row["expired_requests"] or 0),
            "total_independent_rows": independent_total,
            "expired_independent_rows": independent_expired,
            "page_size": page_size,
            "freelist_bytes": page_size * freelist_pages,
        }
    finally:
        conn.close()


def _retention_target_signature(plan: dict[str, Any]) -> str:
    payload = {
        "days": int(plan.get("days") or 0),
        "cutoff": f"{float(plan.get('cutoff') or 0):.6f}",
        "items": [
            {
                "month": str(item.get("month") or ""),
                "action": str(item.get("action") or ""),
                "expired_requests": int(item.get("expired_requests") or 0),
                "expired_independent_rows": int(item.get("expired_independent_rows") or 0),
            }
            for item in (plan.get("items") or [])
        ],
    }
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _retention_preflight(items: list[dict[str, Any]]) -> dict[str, Any]:
    """估算边界月删除后能否压缩；只用于展示，绝不阻止保存策略或删除。

    删除本身不需要额外空间。当前写入月永远不压缩（释放的页由后续写入复用）；
    其它边界月在删除后按实际存活数据（page_count − freelist_count）决定是否
    用 VACUUM INTO 压缩。这里用删除前的存活大小作为上界估算，整月文件会先删，
    其体积计入预期可用空间。
    """

    partial = [item for item in items if item.get("action") == "trim_and_vacuum"]
    result: dict[str, Any] = {
        "ok": True,
        "available_bytes": 0,
        "full_delete_credit_bytes": 0,
        "effective_available_bytes": 0,
        "required_bytes": 0,
        "reason": "",
        "compaction": [],
    }
    if not partial or _log_dir is None:
        return result
    try:
        free_bytes = int(shutil.disk_usage(_log_dir).free)
    except OSError as exc:
        result["reason"] = f"读取日志目录磁盘空间失败：{exc}；删除后若空间不足将暂不压缩"
        return result
    full_credit = sum(
        _log_bundle_bytes(str(item["path"]))
        for item in items
        if item.get("action") == "delete_file"
    )
    effective = free_bytes + full_credit
    required = 0
    for item in partial:
        if item.get("active"):
            result["compaction"].append({
                "month": item.get("month"), "will_compact": False, "required_bytes": 0,
                "reason": "当前写入月不压缩：释放的空间会被后续写入复用",
            })
            continue
        live = int(item.get("live_bytes") or item.get("db_bytes") or 0)
        need = live + max(_RETENTION_VACUUM_MIN_MARGIN_BYTES, live // 10)
        required = max(required, need)
        enough = effective >= need
        result["compaction"].append({
            "month": item.get("month"), "will_compact": enough, "required_bytes": need,
            "reason": "" if enough else "可用空间可能不足：将只删除记录，暂不压缩",
        })
    result.update({
        "available_bytes": free_bytes,
        "full_delete_credit_bytes": full_credit,
        "effective_available_bytes": effective,
        "required_bytes": required,
    })
    return result


def _build_retention_plan(
    days: int,
    cutoff: float,
    reference_ts: float,
    *,
    base_policy: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """根据固定 cutoff 扫描待删数据；不会写入或删除任何文件。"""

    days = _require_retention_days(days)
    reference_ts = float(reference_ts)
    cutoff = float(cutoff)
    policy = retention_policy() if base_policy is None else retention_policy({"logRetention": base_policy})
    plan: dict[str, Any] = {
        "days": days,
        "cutoff": cutoff,
        "reference_ts": reference_ts,
        "created_at": time.time(),
        "base_policy": policy,
        "items": [],
        "errors": [],
        "scanned_months": 0,
        "scanned_bytes": 0,
        "scanned_requests": 0,
    }
    if _log_dir is None:
        plan["errors"].append("日志目录尚未初始化")
        plan["preflight"] = {"ok": False, "reason": "日志目录尚未初始化"}
        plan["signature"] = _retention_target_signature(plan)
        return plan

    active_month = datetime.fromtimestamp(reference_ts, tz=_BJT).strftime("%Y-%m")
    for month, path in _monthly_log_files():
        bundle_bytes = _log_bundle_bytes(path)
        plan["scanned_months"] += 1
        plan["scanned_bytes"] += bundle_bytes
        try:
            meta = _read_retention_metadata(path, cutoff)
        except Exception as exc:
            plan["errors"].append(f"{month}.db 无法安全扫描：{exc}")
            continue
        total_requests = int(meta["total_requests"])
        expired_requests = int(meta["expired_requests"])
        plan["scanned_requests"] += total_requests
        independent_total = int(meta["total_independent_rows"])
        independent_expired = int(meta["expired_independent_rows"])
        if expired_requests + independent_expired <= 0:
            continue
        # 当前写入月份绝不 unlink：即使它所有现有记录都已过期，仍可能有
        # thread-local 连接在后续请求中继续使用该文件，必须原地清理并压缩。
        action = (
            "delete_file"
            if (expired_requests == total_requests
                and independent_expired == independent_total
                and month != active_month)
            else "trim_and_vacuum"
        )
        plan["items"].append({
            "month": month,
            "path": path,
            "action": action,
            "cutoff": cutoff,
            "db_bytes": int(os.path.getsize(path)),
            "bundle_bytes": bundle_bytes,
            "total_requests": total_requests,
            "expired_requests": expired_requests,
            "total_independent_rows": independent_total,
            "expired_independent_rows": independent_expired,
            "freelist_bytes": int(meta["freelist_bytes"]),
            "live_bytes": int(meta["live_bytes"]),
            "active": month == active_month,
        })

    plan["preflight"] = (
        {"ok": False, "reason": "扫描存在错误，不能执行删除"}
        if plan["errors"] else _retention_preflight(plan["items"])
    )
    plan["signature"] = _retention_target_signature(plan)
    return plan


def plan_retention(days: int, now_ts: float | None = None) -> dict[str, Any]:
    """生成按天留存的只读清理计划，用于 TG 的第二次确认页。"""

    now = time.time() if now_ts is None else float(now_ts)
    days = _require_retention_days(days)
    return _build_retention_plan(
        days,
        now - days * 86400,
        now,
        base_policy=retention_policy(),
    )


def _revalidate_retention_plan(plan: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(plan, dict):
        raise RetentionPlanError("清理计划格式无效")
    days = _require_retention_days(plan.get("days"))
    try:
        cutoff = float(plan["cutoff"])
        reference_ts = float(plan["reference_ts"])
    except (KeyError, TypeError, ValueError) as exc:
        raise RetentionPlanError("清理计划缺少时间边界") from exc
    base_policy = plan.get("base_policy")
    if not isinstance(base_policy, dict):
        raise RetentionPlanError("清理计划缺少原始策略快照")
    fresh = _build_retention_plan(days, cutoff, reference_ts, base_policy=base_policy)
    if fresh.get("errors"):
        raise RetentionPlanError("；".join(str(x) for x in fresh["errors"]))
    if fresh.get("signature") != plan.get("signature"):
        raise RetentionPlanError("日志数据在确认期间发生变化，请重新扫描后再确认")
    # 压缩空间只决定删除后是否压缩，不再阻止确认后的删除。
    return fresh


def _emit_retention_progress(progress, event: dict[str, Any]) -> None:
    if not callable(progress):
        return
    try:
        progress(event)
    except Exception as exc:
        # 进度消息失败不应中断已经确认的清理任务。
        print(f"[log_db] retention progress callback failed: {exc}")


def _has_active_handle_for_path(path: str) -> bool:
    return (any(handle.db.path == path for handle in _request_handles.values())
            or any(handle.db.path == path for handle in list(_active_call_handles.values())))


def _close_cached_write_connections(path: str) -> None:
    """关闭已无活跃请求的旧月连接，供整库删除前调用。

    调用方必须持有 _write_lock。连接创建时已明确 check_same_thread=False；
    正常业务仍保持 thread-local 使用方式，这里只在历史库退役时跨线程 close。
    """

    with _write_conn_registry_lock:
        conns = list(_write_conn_registry.pop(path, []))
        for conn in conns:
            _write_conn_owner.pop(id(conn), None)
    for conn in conns:
        try:
            conn.close()
        except Exception:
            pass
    local_cache = getattr(_local, "write_conns", None)
    if isinstance(local_cache, dict):
        local_cache.pop(path, None)


def _mark_log_path_retired(path: str) -> None:
    with _write_conn_registry_lock:
        _retired_log_paths.add(path)


def _delete_whole_retention_month(item: dict[str, Any]) -> dict[str, Any]:
    """删除完整过期月库及 WAL/SHM；调用方必须持有 _write_lock。"""

    path = str(item["path"])
    if _has_active_handle_for_path(path):
        raise RetentionPlanError(f"{item['month']}.db 仍有活跃请求，拒绝删除")
    if not os.path.exists(path):
        raise RetentionPlanError(f"{item['month']}.db 已不存在，请重新扫描")
    before_bytes = _log_bundle_bytes(path)
    _close_cached_write_connections(path)
    removed_files: list[str] = []
    try:
        os.unlink(path)
        removed_files.append(path)
    except Exception as exc:
        raise RetentionPlanError(f"删除 {item['month']}.db 失败：{exc}") from exc
    # 主库已经不在后必须立即 retire，哪怕某个 sidecar 因临时系统错误尚未删掉，
    # 也不能允许旧 handle 重新创建同名空库。
    _mark_log_path_retired(path)
    sidecar_errors: list[str] = []
    for suffix in ("-wal", "-shm"):
        sidecar = path + suffix
        try:
            os.unlink(sidecar)
            removed_files.append(sidecar)
        except FileNotFoundError:
            pass
        except OSError as exc:
            sidecar_errors.append(f"{os.path.basename(sidecar)}: {exc}")
    error = "；".join(sidecar_errors)
    return {
        "month": item["month"],
        "action": "delete_file",
        "ok": not bool(error),
        "deleted_requests": int(item.get("expired_requests") or 0),
        "deleted_independent_rows": int(item.get("expired_independent_rows") or 0),
        "before_bytes": before_bytes,
        "after_bytes": _log_bundle_bytes(path),
        "removed_files": len(removed_files),
        "compacted": False,
        "error": error,
    }


def _trim_retention_month(
    item: dict[str, Any],
    *,
    progress=None,
    index: int = 0,
    total: int = 0,
) -> dict[str, Any]:
    """精确删除边界月过期记录及关联明细，并 VACUUM 回收物理空间。"""

    path = str(item["path"])
    before_bytes = _log_bundle_bytes(path)
    result = {
        "month": item["month"],
        "action": "trim_and_vacuum",
        "ok": False,
        "deleted_requests": 0,
        "deleted_independent_rows": 0,
        "before_bytes": before_bytes,
        "after_bytes": before_bytes,
        "removed_files": 0,
        "compacted": False,
        "error": "",
    }
    conn: sqlite3.Connection | None = None
    committed = False
    try:
        conn = sqlite3.connect(path, timeout=10, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=5000")
        tables = _existing_tables(conn)
        if "request_log" not in tables:
            raise RetentionPlanError("缺少 request_log 表")
        columns = {
            str(row[1])
            for row in conn.execute("PRAGMA table_info(request_log)").fetchall()
        }
        if "request_id" not in columns or "created_at" not in columns:
            raise RetentionPlanError("request_log 缺少 request_id 或 created_at 列")

        _emit_retention_progress(progress, {
            "phase": "trim_delete", "item": item, "index": index, "total": total,
        })
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("CREATE TEMP TABLE _parrot_retention_ids (request_id TEXT PRIMARY KEY)")
        conn.execute(
            "INSERT INTO _parrot_retention_ids(request_id) "
            "SELECT request_id FROM request_log WHERE created_at < ?",
            (float(item["cutoff"]),),
        )
        conn.executemany(
            "DELETE FROM _parrot_retention_ids WHERE request_id=?",
            [(h.request_id,) for h in list(_request_handles.values()) if h.db.path == path],
        )
        target_count = int(conn.execute("SELECT COUNT(*) FROM _parrot_retention_ids").fetchone()[0] or 0)
        if "upstream_attempt_usage" in tables:
            conn.execute(
                "DELETE FROM upstream_attempt_usage WHERE root_request_id IN "
                "(SELECT request_id FROM _parrot_retention_ids)"
            )
        for table in _RETENTION_CHILD_TABLES:
            if table in tables:
                if table in {"retry_chain", "proxy_chain", "local_web_log"}:
                    # Compact rescue creates internal child call IDs of the
                    # form ``<root>:compact:<segment>`` without request_log
                    # parents. Delete those rows with their retained root.
                    conn.execute(
                        f"DELETE FROM {table} WHERE EXISTS ("
                        "SELECT 1 FROM _parrot_retention_ids r WHERE "
                        f"{table}.request_id=r.request_id OR "
                        f"substr({table}.request_id,1,length(r.request_id)+9)="
                        "r.request_id||':compact:'"
                        ")"
                    )
                else:
                    conn.execute(
                        f"DELETE FROM {table} WHERE request_id IN "
                        "(SELECT request_id FROM _parrot_retention_ids)"
                    )
        conn.execute(
            "DELETE FROM request_log WHERE request_id IN "
            "(SELECT request_id FROM _parrot_retention_ids)"
        )
        # Independent calls expire by their own start time, not request_id.
        # Keep live handles even across rollover; abandoned callers disappear
        # from the weak registry and can be cleaned on the next retention run.
        conn.execute("CREATE TEMP TABLE _parrot_active_calls (table_name TEXT, row_id INTEGER)")
        conn.executemany(
            "INSERT INTO _parrot_active_calls VALUES (?,?)",
            [(table, row_id) for table in _RETENTION_CALL_TABLES
             for row_id in _active_call_ids(path, table)],
        )
        independent_deleted = 0
        if "mcp_call_detail" in tables:
            if "mcp_call_log" in tables:
                predicate = (
                    "EXISTS (SELECT 1 FROM mcp_call_log m WHERE m.call_id=mcp_call_detail.call_id "
                    "AND m.created_at < ? AND m.id NOT IN (SELECT row_id FROM _parrot_active_calls "
                    "WHERE table_name='mcp_call_log')) OR (created_at < ? AND NOT EXISTS "
                    "(SELECT 1 FROM mcp_call_log m WHERE m.call_id=mcp_call_detail.call_id))"
                )
                args = (float(item["cutoff"]), float(item["cutoff"]))
            else:
                predicate, args = "created_at < ?", (float(item["cutoff"]),)
            independent_deleted += conn.execute(
                f"DELETE FROM mcp_call_detail WHERE {predicate}", args,
            ).rowcount
        for table, timestamp in _RETENTION_CALL_TABLES.items():
            if table in tables:
                independent_deleted += conn.execute(
                    f"DELETE FROM {table} WHERE {timestamp} < ? AND id NOT IN "
                    "(SELECT row_id FROM _parrot_active_calls WHERE table_name=?)",
                    (float(item["cutoff"]), table),
                ).rowcount
        conn.execute("DROP TABLE _parrot_active_calls")
        conn.commit()
        committed = True
        result["deleted_requests"] = target_count
        result["deleted_independent_rows"] = independent_deleted
        try:
            conn.execute("DROP TABLE IF EXISTS _parrot_retention_ids")
        except Exception:
            pass

        if target_count or independent_deleted:
            # 删除不依赖压缩：当前写入月永远不压缩（空闲页由后续写入复用）；其它
            # 月份在释放日志写锁后由 apply_retention_plan 按实际存活数据决定是否
            # 用 VACUUM INTO 压缩，空间不足时如实说明“已删除、暂未压缩”。
            is_active = bool(item.get("active")) or path == _current_db_path()[0]
            if is_active:
                result["compaction_reason"] = "当前写入月不压缩：释放的空间会被后续写入复用"
            else:
                result["needs_compaction"] = True
        result["ok"] = not bool(result["error"])
    except Exception as exc:
        if conn is not None and conn.in_transaction:
            try:
                conn.rollback()
            except Exception:
                pass
        if committed:
            result["error"] = result["error"] or f"历史记录已删除，但后续处理失败：{exc}"
        else:
            result["error"] = f"清理 {item['month']}.db 失败：{exc}"
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
        result["after_bytes"] = _log_bundle_bytes(path)
    return result


def _execute_retention_plan(plan: dict[str, Any], progress=None) -> dict[str, Any]:
    """在已持有 _write_lock 的前提下执行已重验过的留存计划。"""

    items = list(plan.get("items") or [])
    before_free = 0
    if _log_dir is not None:
        try:
            before_free = int(shutil.disk_usage(_log_dir).free)
        except OSError:
            pass
    results: list[dict[str, Any]] = []
    # 先删完整月份，既快速释放空间，也让后续边界月 VACUUM 有更充足余量。
    ordered = sorted(items, key=lambda item: 0 if item.get("action") == "delete_file" else 1)
    for index, item in enumerate(ordered, start=1):
        _emit_retention_progress(progress, {
            "phase": "item_start", "item": item, "index": index, "total": len(ordered),
        })
        if item.get("action") == "delete_file":
            try:
                result = _delete_whole_retention_month(item)
            except Exception as exc:
                result = {
                    "month": item.get("month"), "action": "delete_file", "ok": False,
                    "deleted_requests": 0, "before_bytes": _log_bundle_bytes(str(item.get("path") or "")),
                    "after_bytes": _log_bundle_bytes(str(item.get("path") or "")),
                    "removed_files": 0, "compacted": False, "error": str(exc),
                }
        else:
            result = _trim_retention_month(item, progress=progress, index=index, total=len(ordered))
        results.append(result)
        _emit_retention_progress(progress, {
            "phase": "item_done", "item": item, "result": result,
            "index": index, "total": len(ordered),
        })

    after_free = before_free
    if _log_dir is not None:
        try:
            after_free = int(shutil.disk_usage(_log_dir).free)
        except OSError:
            pass
    logical_before = sum(int(row.get("before_bytes") or 0) for row in results)
    logical_after = sum(int(row.get("after_bytes") or 0) for row in results)
    errors = [str(row.get("error")) for row in results if row.get("error")]
    return {
        "ok": not errors,
        "items": results,
        "deleted_requests": sum(int(row.get("deleted_requests") or 0) for row in results),
        "deleted_independent_rows": sum(int(row.get("deleted_independent_rows") or 0) for row in results),
        "full_months_deleted": sum(1 for row in results if row.get("ok") and row.get("action") == "delete_file"),
        "logical_bytes_removed": max(0, logical_before - logical_after),
        "actual_free_bytes": max(0, after_free - before_free),
        "before_free_bytes": before_free,
        "errors": errors,
    }


def _compact_trimmed_months(result: dict[str, Any], plan: dict[str, Any], progress=None) -> None:
    """在释放日志写锁后压缩已裁剪的非当前月；结果如实写回各项。"""

    pending = [row for row in result.get("items") or [] if row.get("needs_compaction")]
    if not pending:
        return
    from . import log_body_retention

    by_month = {str(item.get("month")): item for item in plan.get("items") or []}
    total = len(result.get("items") or [])
    active_month = datetime.fromtimestamp(float(plan.get("reference_ts") or time.time()), tz=_BJT).strftime("%Y-%m")
    for row in pending:
        item = by_month.get(str(row.get("month"))) or {}
        index = list(result["items"]).index(row) + 1
        _emit_retention_progress(progress, {
            "phase": "trim_vacuum", "item": item, "index": index, "total": total,
        })
        compaction = log_body_retention.compact_month(
            str(item.get("path") or ""), str(row.get("month")), reference_month=active_month,
        )
        row.pop("needs_compaction", None)
        row["compacted"] = bool(compaction.get("compacted"))
        if not row["compacted"] and compaction.get("action") != "not_needed":
            row["compaction_reason"] = str(compaction.get("reason") or "未压缩")
        row["after_bytes"] = int(compaction.get("after_bytes") or row.get("after_bytes") or 0)
    logical_before = sum(int(row.get("before_bytes") or 0) for row in result["items"])
    logical_after = sum(int(row.get("after_bytes") or 0) for row in result["items"])
    result["logical_bytes_removed"] = max(0, logical_before - logical_after)
    if _log_dir is not None:
        try:
            after_free = int(shutil.disk_usage(_log_dir).free)
            result["actual_free_bytes"] = max(0, after_free - int(result.get("before_free_bytes") or 0))
        except OSError:
            pass


def _mark_retention_cleanup(days: int, reference_ts: float) -> None:
    global _last_retention_cleanup_key
    day = datetime.fromtimestamp(float(reference_ts), tz=_BJT).strftime("%Y-%m-%d")
    with _retention_auto_lock:
        _last_retention_cleanup_key = (int(days), day)


def apply_retention_plan(
    plan: dict[str, Any],
    *,
    activate_policy: bool = False,
    progress=None,
) -> dict[str, Any]:
    """重验并执行留存计划。

    ``activate_policy=True`` 仅供 TG 第二次确认使用：预检、重验均通过后才将
    config 持久化为按天留存，随后立刻执行；若执行中途出错，策略仍保持生效，
    由后续维护轮次继续收敛，不会出现“已删数据但配置回到永久保留”的假象。
    """

    if not _retention_lock.acquire(blocking=False):
        return {"ok": False, "config_saved": False, "reason": "已有日志留存清理正在执行"}
    try:
        with _write_lock:
            try:
                fresh = _revalidate_retention_plan(plan)
            except Exception as exc:
                return {"ok": False, "config_saved": False, "reason": str(exc)}
            config_saved = False
            expected = retention_policy({"logRetention": plan.get("base_policy")})
            if retention_policy() != expected:
                return {
                    "ok": False,
                    "config_saved": False,
                    "reason": "留存策略在确认期间已被修改，请重新扫描后再确认",
                }
            if activate_policy:
                try:
                    days = int(fresh["days"])
                    config.update(lambda cfg: cfg.__setitem__(
                        "logRetention", {"mode": _RETENTION_MODE_DAYS, "days": days},
                    ))
                    config_saved = True
                except Exception as exc:
                    return {"ok": False, "config_saved": False, "reason": f"保存留存策略失败：{exc}"}
            result = _execute_retention_plan(fresh, progress=progress)
            result["config_saved"] = config_saved
            result["days"] = int(fresh["days"])
            _mark_retention_cleanup(int(fresh["days"]), float(fresh["reference_ts"]))
        # VACUUM INTO 可能耗时数分钟：只在本身的替换瞬间持有日志写锁，
        # 不让请求流水写入等待整个压缩过程。
        _compact_trimmed_months(result, fresh, progress)
        return result
    finally:
        _invalidate_summary_prefixes()
        _retention_lock.release()


def maybe_cleanup_retention(now_ts: float | None = None) -> dict[str, Any]:
    """按已保存策略每天最多执行一次自动到期清理。"""

    now = time.time() if now_ts is None else float(now_ts)
    # 正文保留策略独立于整行留存：只在后台线程启动分批清理，这里不等待。
    try:
        from . import log_body_retention
        body = log_body_retention.maybe_start_daily(now)
        if not body.get("ok"):
            print(f"[log_db] body retention schedule failed: {body.get('reason')}")
    except Exception as exc:
        print(f"[log_db] body retention schedule failed: {exc}")
    policy = retention_policy()
    if policy["mode"] != _RETENTION_MODE_DAYS:
        return {"ok": True, "skipped": True, "reason": "永久保留"}
    days = int(policy["days"])
    day = datetime.fromtimestamp(now, tz=_BJT).strftime("%Y-%m-%d")
    global _last_retention_cleanup_key
    with _retention_auto_lock:
        if _last_retention_cleanup_key == (days, day):
            return {"ok": True, "skipped": True, "reason": "今日已检查"}
        # 即便预检失败也不要每 5 分钟反复触发一次大型扫描 / VACUUM；明日会重试。
        _last_retention_cleanup_key = (days, day)
    try:
        plan = plan_retention(days, now_ts=now)
        result = apply_retention_plan(plan, activate_policy=False)
        result["automatic"] = True
        return result
    except Exception as exc:
        return {"ok": False, "automatic": True, "reason": f"自动日志留存清理失败：{exc}"}



def migrate_channel_keys(mapping: dict[str, str]) -> dict:
    """Rename channel keys across all monthly log DBs.

    `mapping` maps full channel keys, e.g. `oauth:openai:email` →
    `oauth:openai:workspace`. Idempotent and best-effort for existing DB files.
    """
    stats = {
        "request_log_rows": 0,
        "retry_chain_rows": 0,
        "attempt_usage_rows": 0,
        "db_files": 0,
    }
    if not mapping or _log_dir is None or not os.path.isdir(_log_dir):
        return stats

    for name in sorted(os.listdir(_log_dir)):
        if not name.endswith(".db"):
            continue
        path = os.path.join(_log_dir, name)
        try:
            conn = sqlite3.connect(path, timeout=10)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA busy_timeout=5000")
        except Exception:
            continue
        try:
            with _write_lock:
                _ensure_migrations(conn)
                changed = 0
                for old_key, new_key in mapping.items():
                    if not old_key or not new_key or old_key == new_key:
                        continue
                    cur = conn.execute(
                        "UPDATE request_log SET final_channel_key=? WHERE final_channel_key=?",
                        (new_key, old_key),
                    )
                    stats["request_log_rows"] += int(cur.rowcount or 0)
                    changed += int(cur.rowcount or 0)
                    cur = conn.execute(
                        "UPDATE retry_chain SET channel_key=? WHERE channel_key=?",
                        (new_key, old_key),
                    )
                    stats["retry_chain_rows"] += int(cur.rowcount or 0)
                    changed += int(cur.rowcount or 0)
                    cur = conn.execute(
                        "UPDATE upstream_attempt_usage SET channel_key=? WHERE channel_key=?",
                        (new_key, old_key),
                    )
                    stats["attempt_usage_rows"] += int(cur.rowcount or 0)
                    changed += int(cur.rowcount or 0)
                if changed:
                    conn.commit()
                    stats["db_files"] += 1
        except Exception as exc:
            print(f"[log_db] channel key migration skipped {name}: {exc}")
        finally:
            try:
                conn.close()
            except Exception:
                pass
    _invalidate_summary_prefixes()
    return stats


# ─── 写入 ──────────────────────────────────────────────────────────

# Long request bodies are stored zlib-compressed as BLOBs behind this marker;
# older rows and short bodies stay TEXT.  Read them through decode_log_body().
_BODY_CODEC_MAGIC = b"PZ1\x00"
_BODY_COMPRESS_MIN_BYTES = 4096


def _encode_log_body(text: str | None) -> str | bytes | None:
    if text is None:
        return None
    try:
        raw = text.encode("utf-8")
    except UnicodeEncodeError:
        return text  # stored (or rejected) exactly as before
    if len(raw) < _BODY_COMPRESS_MIN_BYTES:
        return text
    packed = _BODY_CODEC_MAGIC + zlib.compress(raw, 1)
    return packed if len(packed) < len(raw) else text


def _encode_log_body_value(value: Any) -> str | bytes:
    """Store ``json.dumps(value, ensure_ascii=False)`` exactly as _encode_log_body would."""
    try:
        raw = json_bytes.dumps_utf8(value)
    except UnicodeEncodeError:
        return json.dumps(value, ensure_ascii=False)
    if len(raw) < _BODY_COMPRESS_MIN_BYTES:
        return raw.decode("utf-8")
    packed = _BODY_CODEC_MAGIC + zlib.compress(raw, 1)
    return packed if len(packed) < len(raw) else raw.decode("utf-8")


def decode_log_body(value: Any) -> Any:
    """A stored request body as written: compressed rows are inflated to text."""
    if isinstance(value, (bytes, bytearray, memoryview)):
        data = bytes(value)
        if data.startswith(_BODY_CODEC_MAGIC):
            return zlib.decompress(data[len(_BODY_CODEC_MAGIC):]).decode("utf-8")
    return value


def _render_detail_row(row) -> dict | None:
    if not row:
        return None
    rendered = dict(row)
    if "request_body" in rendered:
        rendered["request_body"] = decode_log_body(rendered["request_body"])
    return rendered


def insert_pending(
    request_id: str,
    client_ip: str,
    api_key_name: str | None,
    requested_model: str | None,
    is_stream: bool,
    msg_count: int,
    tool_count: int,
    request_headers: dict | None,
    request_body: dict | None,
    fingerprint: str | None = None,
    ingress_protocol: str = "anthropic",
    reasoning_effort: str | None = None,
    fast_mode: bool | None = None,
    created_at: float | None = None,
) -> RequestLogHandle:
    created = time.time() if created_at is None else float(created_at)
    handle = RequestLogHandle(request_id=request_id, db=_db_ref_for_timestamp(created))
    store_bodies = _store_log_bodies()
    fast_value = 1 if (extract_fast_mode(request_body, ingress_protocol, request_headers) if fast_mode is None else fast_mode) else 0
    # Serialized and compressed before taking the log write lock.
    stored_headers = (
        json.dumps(request_headers, ensure_ascii=False) if store_bodies and request_headers else None
    )
    stored_body = _encode_log_body_value(request_body) if store_bodies and request_body else None
    with _write_lock:
        conn = _get_conn_for_ref(handle.db)
        conn.execute(
            """INSERT INTO request_log
               (request_id, created_at, client_ip, api_key_name, requested_model,
                status, is_stream, msg_count, tool_count, fingerprint,
                ingress_protocol, reasoning_effort, fast_mode)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                request_id, created, client_ip, api_key_name, requested_model,
                "pending", 1 if is_stream else 0, msg_count, tool_count,
                # log 表只存 16 字符（节省空间）；它是 affinity 表 32 字符指纹的前缀，
                # 排查时可用 `log.fingerprint || '%'` 做前缀匹配反查 cache_affinities。
                fingerprint[:16] if fingerprint else None,
                ingress_protocol or "anthropic",
                reasoning_effort,
                fast_value,
            ),
        )
        conn.execute(
            """INSERT INTO request_detail (request_id, request_headers, request_body)
               VALUES (?,?,?)""",
            (request_id, stored_headers, stored_body),
        )
        conn.commit()
        _request_handles[request_id] = handle
        from . import drain
        drain.retain_log_handle(handle)
    if request_events.active():
        _publish_request_event("started", {
            "id": request_id,
            "createdAt": created,
            "apiKeyName": api_key_name,
            "requestedModel": requested_model,
            "protocol": ingress_protocol or "anthropic",
            "isStream": bool(is_stream),
            "clientIp": client_ip,
            "reasoningEffort": reasoning_effort,
            "fastMode": bool(fast_value),
        })
    return handle


def _publish_request_event(kind: str, payload: dict[str, Any]) -> None:
    """O(1), non-blocking, never-raising live-observer notification."""
    try:
        request_events.publish(kind, payload)
    except Exception:
        pass


@dataclass
class _HeldFinish:
    db: LogDbRef | None = None
    status: str | None = None
    finished_at: float | None = None
    final: bool = False


# A managed search finishes its row once per model round. While its root id is
# held, round finishes keep the row pending and remember their outcome; the
# owner writes the final status once and announces the request once.
_held_finished: dict[str, _HeldFinish] = {}
_held_finished_lock = threading.Lock()


def hold_finished_event(request_id: str) -> None:
    """Keep a multi-round request pending and unannounced until it is released."""
    with _held_finished_lock:
        _held_finished.setdefault(_billing_root_request_id(str(request_id)), _HeldFinish())


def release_finished_event(request_id: str) -> None:
    """Settle a held request and announce it once if any round finished it."""
    root_request_id = _billing_root_request_id(str(request_id))
    with _held_finished_lock:
        held = _held_finished.pop(root_request_id, None)
    if held is None or held.db is None:
        return
    if not held.final and held.status is not None:
        # No logical finalizer ran (e.g. the first round failed): the last
        # round's outcome is the request's outcome.
        with _write_lock:
            conn = _get_conn_for_ref(held.db)
            conn.execute(
                "UPDATE request_log SET status=?, finished_at=? WHERE request_id=? AND status='pending'",
                (held.status, held.finished_at, root_request_id),
            )
            conn.commit()
    if not held.final and held.status == "success":
        from . import apikey_guard
        apikey_guard.mark_completed(root_request_id)
    if request_events.active():
        _publish_request_event("finished", {"id": root_request_id, "month": held.db.month})


def _round_terminal(request_id: str, status: str, finished_at: float) -> tuple[str, float | None]:
    """Status and finish time a round writes; a held request stays pending."""
    with _held_finished_lock:
        held = _held_finished.get(request_id)
        if held is None:
            return status, finished_at
        held.status, held.finished_at = status, finished_at
    return "pending", None


def _announce_finished(handle: RequestLogHandle, *, final: bool = False) -> None:
    with _held_finished_lock:
        held = _held_finished.get(handle.request_id)
        if held is not None:
            held.db = handle.db
            held.final = held.final or final
            return
    if request_events.active():
        _publish_request_event("finished", {
            "id": handle.request_id, "month": handle.db.month,
        })


def update_pending(request_id: str | RequestLogHandle, **fields: Any) -> None:
    """在 pending 阶段追加一些字段（如 fingerprint / affinity_hit）。"""
    if not fields:
        return
    allowed = {
        "fingerprint", "affinity_hit", "requested_model",
        "msg_count", "tool_count", "proxy_name", "reasoning_effort", "fast_mode",
    }
    cols, vals = [], []
    for k, v in fields.items():
        if k not in allowed:
            continue
        cols.append(f"{k}=?")
        if k == "fingerprint" and v is not None:
            v = v[:16]
        vals.append(v)
    if not cols:
        return
    handle = _request_handle(request_id)
    vals.append(handle.request_id)
    with _write_lock:
        conn = _get_conn_for_ref(handle.db)
        conn.execute(
            f"UPDATE request_log SET {', '.join(cols)} WHERE request_id=?",
            vals,
        )
        conn.commit()


def record_retry_attempt(
    request_id: str | RequestLogHandle, attempt_order: int,
    channel_key: str, channel_type: str, model: str,
    started_at: float,
    proxy_name: str | None = None,
    outbound_service_tier: str | None = None,
    upstream_protocol: str | None = None,
    client_visible_model: str | None = None,
) -> RowLogHandle:
    """Insert one outer channel attempt and return a month-bound row handle."""
    request = _request_handle(request_id)
    with _write_lock:
        conn = _get_conn_for_ref(request.db)
        cur = conn.execute(
            """INSERT INTO retry_chain
               (request_id, attempt_order, channel_key, channel_type, model,
                client_visible_model, started_at, proxy_name,
                outbound_service_tier, upstream_protocol)
               VALUES (?,?,?,?,?,?,?,?,?,?)""",
            (
                request.request_id, attempt_order, channel_key, channel_type, model,
                str(client_visible_model or model).strip(), started_at, proxy_name,
                outbound_service_tier,
                str(upstream_protocol or "").strip().lower() or None,
            ),
        )
        conn.commit()
        row = RowLogHandle(
            table="retry_chain", row_id=int(cur.lastrowid),
            request_id=request.request_id, db=request.db,
        )
    if request_events.active():
        _publish_request_event("updated", {
            "id": request.request_id,
            "channelId": channel_key,
            "model": model,
            # attempt_order is 1-based; retries are the attempts beyond the first.
            "retryCount": max(0, int(attempt_order) - 1),
            **({"proxyName": proxy_name} if proxy_name else {}),
        })
    return row


def _outbound_payload(request_body: Any) -> dict[str, Any] | None:
    """Parse exactly one complete outbound JSON payload."""
    obj = request_body
    if isinstance(obj, (bytes, bytearray)):
        try:
            obj = json.loads(bytes(obj).decode("utf-8"))
        except Exception:
            return None
    elif isinstance(obj, str):
        try:
            obj = json.loads(obj)
        except Exception:
            return None
    return obj if isinstance(obj, dict) else None


def _outbound_service_tier(
    request_body: Any,
    upstream_protocol: str | None = None,
) -> str | None:
    """Freeze the billable mode from one resolved outbound payload.

    Anthropic ``speed=fast`` selects the Fast token tariff and is independent
    from Anthropic ``service_tier`` capacity routing. OpenAI protocols continue
    to use ``service_tier`` as their tariff fact.
    """
    obj = _outbound_payload(request_body)
    if obj is None:
        return None
    protocol = str(upstream_protocol or "").strip().lower()
    speed = obj.get("speed")
    if (
        protocol == "anthropic"
        and isinstance(speed, str)
        and speed.strip().lower() == "fast"
    ):
        return "fast"
    value = obj.get("service_tier")
    if isinstance(value, str) and value.strip():
        return value.strip().lower()
    if "service_tier" in obj and value is not None:
        return None
    if protocol in {"anthropic", "openai-chat", "openai-responses", "gemini"}:
        return "default"
    return None


def _outbound_model_id(request_body: Any) -> str:
    obj = _outbound_payload(request_body)
    if obj is None:
        return ""
    value = obj.get("model")
    if not isinstance(value, str):
        response = obj.get("response")
        value = response.get("model") if isinstance(response, dict) else None
    return value.strip() if isinstance(value, str) else ""


def _mark_retry_attempt_dispatch_locked(
    conn: sqlite3.Connection,
    handle: RowLogHandle,
    request_body: Any,
    dispatch_metadata: UpstreamDispatchMetadata | None,
    dispatched_at: float | None,
) -> bool:
    attempt = conn.execute(
        "SELECT * FROM retry_chain WHERE id=?", (handle.row_id,),
    ).fetchone()
    if attempt is None or attempt["dispatched_at"] is not None:
        return False
    protocol = str(attempt["upstream_protocol"] or "").strip().lower() or None
    if dispatch_metadata is None:
        tier = _outbound_service_tier(request_body, protocol)
        outbound_model = _outbound_model_id(request_body)
    else:
        tier = dispatch_metadata.outbound_service_tier
        outbound_model = dispatch_metadata.outbound_model_id
    binding = model_pricing.build_pricing_binding(
        channel_key=str(attempt["channel_key"] or ""),
        channel_type=str(attempt["channel_type"] or ""),
        upstream_protocol=protocol,
        outbound_model_id=outbound_model,
        client_visible_model=str(
            attempt["client_visible_model"] or attempt["model"] or outbound_model
        ),
    )
    conn.execute(
        """UPDATE retry_chain SET
               outbound_service_tier=?, dispatched_at=?,
               binding_provider_id=?, binding_model_id=?,
               binding_pricing_key=?, binding_source=?, binding_json=?,
               binding_version=?, binding_revision=?
           WHERE id=? AND dispatched_at IS NULL""",
        (
            tier, time.time() if dispatched_at is None else float(dispatched_at),
            binding.provider_id, binding.model_id,
            binding.pricing_key, binding.binding_source, binding.binding_json,
            binding.binding_version, binding.source_revision, handle.row_id,
        ),
    )
    return True


def mark_retry_attempt_dispatch(
    attempt_id: int | RowLogHandle,
    request_body: Any = None,
    *,
    dispatch_metadata: UpstreamDispatchMetadata | None = None,
    dispatched_at: float | None = None,
) -> None:
    """Atomically freeze dispatch time, exact route/model/tier, and tariff binding.

    Legacy callers may still provide only ``request_body``.  New request paths
    pass the structured metadata carried by ``UpstreamRequest`` and never parse
    the serialized body here.
    """

    handle = _row_handle(attempt_id, table="retry_chain")
    with _write_lock:
        conn = _get_conn_for_ref(handle.db)
        changed = _mark_retry_attempt_dispatch_locked(
            conn, handle, request_body, dispatch_metadata, dispatched_at,
        )
        if changed:
            conn.commit()


def _billing_root_request_id(call_request_id: str) -> str:
    """Map Compact's internal call ids back to the downstream request."""

    marker = ":compact:"
    return call_request_id.split(marker, 1)[0] if marker in call_request_id else call_request_id


def _strict_tracker_usage(
    usage: Any,
) -> tuple[tuple[int, int, int, int], tuple[int, int] | None, bool]:
    if not isinstance(usage, dict):
        return (0, 0, 0, 0), None, False
    required = ("input_tokens", "output_tokens")
    if any(name not in usage for name in required):
        return (0, 0, 0, 0), None, False
    raw = (
        usage.get("input_tokens"),
        usage.get("output_tokens"),
        usage.get("cache_creation", usage.get("cache_creation_tokens", 0)),
        usage.get("cache_read", usage.get("cache_read_tokens", 0)),
    )
    parsed = tuple(model_pricing._strict_nonnegative_int(value) for value in raw)
    if any(value is None for value in parsed):
        return (0, 0, 0, 0), None, False
    tokens = tuple(int(value) for value in parsed)
    split: tuple[int, int] | None = None
    if "cache_creation_5m" in usage and "cache_creation_1h" in usage:
        parsed_split = (
            model_pricing._strict_nonnegative_int(usage.get("cache_creation_5m")),
            model_pricing._strict_nonnegative_int(usage.get("cache_creation_1h")),
        )
        if all(value is not None for value in parsed_split):
            candidate = tuple(int(value) for value in parsed_split)
            if sum(candidate) == tokens[2]:
                split = candidate  # type: ignore[assignment]
    return tokens, split, True


def _usage_values(
    usage: dict | None,
    usage_observed: bool | None,
    normalized,
) -> tuple[tuple[int, int, int, int], tuple[int, int] | None, bool]:
    """Select authoritative tracker usage before compatibility body fallback."""
    if usage_observed is not None:
        if not usage_observed:
            return (0, 0, 0, 0), None, False
        tokens, split, valid = _strict_tracker_usage(usage)
        if (
            valid
            and split is None
            and not normalized.usage_invalid
            and normalized.usage_observed
            and tokens == (
                normalized.input_tokens,
                normalized.output_tokens,
                normalized.cache_creation_tokens,
                normalized.cache_read_tokens,
            )
            and normalized.cache_creation_5m_tokens is not None
            and normalized.cache_creation_1h_tokens is not None
            and normalized.cache_creation_5m_tokens
            + normalized.cache_creation_1h_tokens == tokens[2]
        ):
            split = (
                normalized.cache_creation_5m_tokens,
                normalized.cache_creation_1h_tokens,
            )
        return tokens, split, bool(valid)
    if normalized.usage_invalid:
        return (0, 0, 0, 0), None, False
    if normalized.usage_observed:
        tokens = (
            normalized.input_tokens, normalized.output_tokens,
            normalized.cache_creation_tokens, normalized.cache_read_tokens,
        )
        split = None
        if (
            normalized.cache_creation_5m_tokens is not None
            and normalized.cache_creation_1h_tokens is not None
            and normalized.cache_creation_5m_tokens
            + normalized.cache_creation_1h_tokens == normalized.cache_creation_tokens
        ):
            split = (
                normalized.cache_creation_5m_tokens,
                normalized.cache_creation_1h_tokens,
            )
        return tokens, split, True
    tokens, split, valid = _strict_tracker_usage(usage)
    # Legacy callers lacked an observation bit; only non-zero values can prove
    # observation. Explicit all-zero requires usage_observed=True.
    return tokens, split, bool(valid and any(tokens))


def _attempt_priority_mode(
    *,
    upstream_protocol: str | None,
    provider_id: str | None,
    actual_service_tier: str | None,
    outbound_service_tier: str | None,
) -> bool | None:
    """Resolve one attempt's billable Fast/Priority mode.

    Anthropic ``service_tier`` describes capacity routing and must never
    override the independently dispatched ``speed=fast`` tariff. OpenAI's
    terminal service tier remains authoritative when present.
    """
    protocol = str(upstream_protocol or "").strip().lower()
    is_anthropic = protocol == "anthropic" or str(provider_id or "").lower() == "anthropic"
    if is_anthropic:
        return str(outbound_service_tier or "").strip().lower() == "fast"
    return model_pricing.priority_from_service_tier(
        actual_service_tier or outbound_service_tier
    )


def _validated_attempt_binding(attempt: sqlite3.Row):
    binding = model_pricing.pricing_binding_from_json(
        attempt["binding_json"], attempt["binding_version"],
    )
    if binding is None:
        return None
    if (
        binding.channel_key != str(attempt["channel_key"] or "")
        or binding.channel_type != str(attempt["channel_type"] or "")
        or binding.provider_id != attempt["binding_provider_id"]
        or binding.model_id != str(attempt["binding_model_id"] or "")
        or binding.pricing_key != attempt["binding_pricing_key"]
        or binding.binding_source != str(attempt["binding_source"] or "")
        or binding.source_revision != attempt["binding_revision"]
    ):
        return None
    return binding


def _settle_retry_attempt_locked(
    conn: sqlite3.Connection,
    attempt_id: int,
    *,
    outcome: str | None = None,
    response_body: Any = None,
    usage: dict | None = None,
    usage_observed: bool | None = None,
    final: bool = False,
) -> bool:
    """Insert one immutable normalized settlement row (idempotent)."""

    if conn.execute(
        "SELECT 1 FROM upstream_attempt_usage WHERE retry_attempt_id=?",
        (int(attempt_id),),
    ).fetchone():
        return False
    attempt = conn.execute(
        "SELECT * FROM retry_chain WHERE id=?", (int(attempt_id),)
    ).fetchone()
    if attempt is None:
        return False
    resolved_outcome = str(outcome or attempt["outcome"] or "")
    normalized = model_pricing.normalize_response_billing(response_body)
    tokens, cache_creation_split, observed = _usage_values(
        usage, usage_observed, normalized,
    )
    root_request_id = _billing_root_request_id(str(attempt["request_id"]))
    actual_tier = normalized.service_tier
    outbound_tier = (
        str(attempt["outbound_service_tier"] or "").strip().lower() or None
    )
    tier = actual_tier or outbound_tier
    attempt_keys = set(attempt.keys())
    upstream_protocol = (
        str(attempt["upstream_protocol"] or "").strip().lower()
        if "upstream_protocol" in attempt_keys else ""
    )
    if not upstream_protocol:
        root = conn.execute(
            "SELECT upstream_protocol FROM request_log WHERE request_id=?",
            (root_request_id,),
        ).fetchone()
        upstream_protocol = str((root[0] if root else "") or "").strip().lower()
    binding = _validated_attempt_binding(attempt)
    pricing_model = binding.pricing_key if binding is not None else None
    priority = _attempt_priority_mode(
        upstream_protocol=upstream_protocol,
        provider_id=(binding.provider_id if binding is not None else None),
        actual_service_tier=actual_tier,
        outbound_service_tier=outbound_tier,
    )
    # Provider-specific actuals use the independently persisted provider fact,
    # never a pricing-key prefix or a channel display/name heuristic.
    actual_ticks = (
        normalized.actual_cost_ticks
        if binding is not None and binding.provider_id == "xai"
        else None
    )
    if attempt["dispatched_at"] is not None:
        dispatch_state = "sent"
    elif resolved_outcome in {
        "candidate_guard", "guard_error", "transform_error", "queue_timeout",
        "connect_error", "proxy_connect_error", "connection_timeout", "upload_timeout",
        "http_connect_timeout", "pool_timeout", "cancelled",
        "client_disconnected",
    }:
        dispatch_state = "not_sent"
    else:
        dispatch_state = "unknown"
    if dispatch_state == "not_sent":
        return False

    cost_source = "unpriced"
    cost_ticks: int | None = None
    pricing_snapshot_json: str | None = None
    pricing_version: str | None = None
    if dispatch_state == "sent" and actual_ticks is not None and binding is not None:
        cost_source, cost_ticks = "actual", actual_ticks
        pricing_snapshot_json = json.dumps(
            {
                "schema": 2,
                "source": "upstream_actual",
                "provider_id": binding.provider_id,
                "binding_version": binding.binding_version,
            },
            sort_keys=True, separators=(",", ":"),
        )
        pricing_version = "upstream-actual-v2:" + binding.binding_version.split(":", 1)[-1]
    elif (
        dispatch_state == "sent"
        and observed
        and priority is not None
        and binding is not None
    ):
        settled = model_pricing.estimate_cost_from_binding(
            binding,
            input_tokens=tokens[0], output_tokens=tokens[1],
            cache_creation_tokens=tokens[2], cache_read_tokens=tokens[3],
            cache_creation_5m_tokens=(
                cache_creation_split[0] if cache_creation_split is not None else None
            ),
            cache_creation_1h_tokens=(
                cache_creation_split[1] if cache_creation_split is not None else None
            ),
            priority=bool(priority),
        )
        if settled is not None:
            estimate, pricing_snapshot_json, pricing_version = settled
            cost_source, cost_ticks = "estimated", estimate.total_ticks

    conn.execute(
        """INSERT OR IGNORE INTO upstream_attempt_usage
           (retry_attempt_id, root_request_id, call_request_id, attempt_order,
            channel_key, channel_type, model, pricing_model,
            binding_provider_id, binding_model_id, binding_pricing_key,
            binding_source, binding_json, binding_version, binding_revision,
            outcome, usage_observed,
            input_tokens, output_tokens, cache_creation_tokens,
            cache_creation_5m_tokens, cache_creation_1h_tokens, cache_read_tokens,
            service_tier, outbound_service_tier, upstream_protocol, dispatch_state,
            pricing_snapshot_json, pricing_version,
            cost_source, cost_ticks, settled_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            int(attempt_id), root_request_id, str(attempt["request_id"]),
            int(attempt["attempt_order"] or 0), str(attempt["channel_key"] or ""),
            str(attempt["channel_type"] or ""), str(attempt["model"] or ""),
            pricing_model,
            attempt["binding_provider_id"], attempt["binding_model_id"],
            attempt["binding_pricing_key"], attempt["binding_source"],
            attempt["binding_json"], attempt["binding_version"],
            attempt["binding_revision"],
            resolved_outcome, 1 if observed else 0,
            tokens[0], tokens[1], tokens[2],
            cache_creation_split[0] if cache_creation_split is not None else None,
            cache_creation_split[1] if cache_creation_split is not None else None,
            tokens[3], tier, outbound_tier, upstream_protocol or None, dispatch_state,
            pricing_snapshot_json, pricing_version,
            cost_source, cost_ticks, time.time(),
        ),
    )
    if final and actual_tier:
        conn.execute(
            "UPDATE request_log SET actual_service_tier=? WHERE request_id=?",
            (actual_tier, root_request_id),
        )
    return True


def settle_retry_attempt(
    attempt_id: int | RowLogHandle,
    *,
    outcome: str | None = None,
    response_body: Any = None,
    usage: dict | None = None,
    usage_observed: bool | None = None,
    final: bool = False,
) -> bool:
    handle = _row_handle(attempt_id, table="retry_chain")
    with _write_lock:
        conn = _get_conn_for_ref(handle.db)
        inserted = _settle_retry_attempt_locked(
            conn, handle.row_id, outcome=outcome, response_body=response_body,
            usage=usage, usage_observed=usage_observed, final=final,
        )
        conn.commit()
        return inserted


def _settle_latest_retry_locked(
    conn: sqlite3.Connection, request_id: str, **kwargs: Any
) -> bool:
    row = conn.execute(
        """SELECT r.id, r.outcome FROM retry_chain r
           LEFT JOIN upstream_attempt_usage a ON a.retry_attempt_id=r.id
           WHERE r.request_id=? AND a.id IS NULL
           ORDER BY r.attempt_order DESC, r.id DESC LIMIT 1""",
        (request_id,),
    ).fetchone()
    if not row:
        return False
    attempt_outcome = str(row["outcome"] or "").strip()
    if attempt_outcome and attempt_outcome != "open":
        kwargs["outcome"] = attempt_outcome
    return _settle_retry_attempt_locked(conn, int(row["id"]), **kwargs)


def update_retry_attempt(
    attempt_id: int | RowLogHandle,
    final_round_id: str | None = None,
    connect_ms: int | None = None,
    first_byte_ms: int | None = None,
    idle_ms: int | None = None,
    attempt_elapsed_ms: int | None = None,
    request_upload_ms: int | None = None,
    response_headers_wait_ms: int | None = None,
    response_body_first_byte_wait_ms: int | None = None,
    total_ms: int | None = None,
    ended_at: float | None = None,
    outcome: str | None = None,
    error_detail: str | None = None,
    proxy_name: str | None = None,
    bytes_up: int | None = None,
    bytes_down: int | None = None,
    response_body: Any = None,
    usage: dict | None = None,
    usage_observed: bool | None = None,
    settle: bool = True,
    error_rule_id: str | None = None,
    error_category: str | None = None,
    session_wait_ms: int | None = None,
) -> None:
    fields, vals = [], []
    if final_round_id is not None:
        fields.append("final_round_id=?"); vals.append(final_round_id)
    if error_rule_id is not None:
        fields.append("error_rule_id=?"); vals.append(error_rule_id)
        fields.append("error_category=?"); vals.append(error_category)
    if connect_ms is not None:
        fields.append("connect_ms=?"); vals.append(connect_ms)
    if first_byte_ms is not None:
        fields.append("first_byte_ms=?"); vals.append(first_byte_ms)
    for name, value in (
        ("idle_ms", idle_ms),
        ("attempt_elapsed_ms", attempt_elapsed_ms),
        ("session_wait_ms", session_wait_ms),
        ("request_upload_ms", request_upload_ms),
        ("response_headers_wait_ms", response_headers_wait_ms),
        ("response_body_first_byte_wait_ms", response_body_first_byte_wait_ms),
        ("total_ms", total_ms),
    ):
        if value is not None:
            fields.append(f"{name}=?"); vals.append(int(value))
    if ended_at is not None:
        fields.append("ended_at=?"); vals.append(ended_at)
    if outcome is not None:
        fields.append("outcome=?"); vals.append(outcome)
    if error_detail is not None:
        fields.append("error_detail=?"); vals.append(error_detail)
    if proxy_name is not None:
        fields.append("proxy_name=?"); vals.append(proxy_name)
    if bytes_up is not None:
        fields.append("bytes_up=?"); vals.append(int(bytes_up or 0))
    if bytes_down is not None:
        fields.append("bytes_down=?"); vals.append(int(bytes_down or 0))
    if not fields:
        return
    handle = _row_handle(attempt_id, table="retry_chain")
    vals.append(handle.row_id)
    with _write_lock:
        conn = _get_conn_for_ref(handle.db)
        conn.execute(
            f"UPDATE retry_chain SET {', '.join(fields)} WHERE id=?",
            vals,
        )
        # Success is finalized by finish_success(), which has the authoritative
        # terminal body/usage. ``open`` is non-terminal. Intermediate failures
        # settle here because failover may continue and never call finish_error
        # for that particular upstream attempt.
        if settle and outcome is not None and outcome not in {"open", "success"}:
            _settle_retry_attempt_locked(
                conn, handle.row_id, outcome=outcome, response_body=response_body,
                usage=usage, usage_observed=usage_observed, final=False,
            )
        conn.commit()


# Attempt outcomes that are not an upstream answer (local guards, client side).
_NON_UPSTREAM_OUTCOMES = (
    "success", "open", "client_disconnected", "cancelled", "guard_error",
    "candidate_guard", "transform_error", "queue_timeout",
)


def _window_conns(since_ts: float) -> list[tuple[sqlite3.Connection, bool]]:
    """Monthly DBs covering ``since_ts``..now, with whether they carry rule columns."""
    out: list[tuple[sqlite3.Connection, bool]] = []
    seen: set[str] = set()
    for ts in (since_ts, time.time()):
        ref = _db_ref_for_timestamp(ts)
        if ref.path in seen or not os.path.exists(ref.path):
            continue
        seen.add(ref.path)
        try:
            conn = _get_conn_for_ref(ref)
        except RetentionPlanError:
            continue
        out.append((conn, "error_rule_id" in _table_columns(conn, "retry_chain")))
    return out


def error_rule_hit_stats(since_ts: float) -> dict[str, dict[str, Any]]:
    """Per error-rule hit count and latest hit time since ``since_ts``."""
    stats: dict[str, dict[str, Any]] = {}
    for conn, has_rules in _window_conns(since_ts):
        if not has_rules:
            continue
        rows = conn.execute(
            "SELECT error_rule_id AS rid, COUNT(*) AS n, MAX(started_at) AS last_at FROM retry_chain "
            "WHERE started_at >= ? AND error_rule_id IS NOT NULL GROUP BY error_rule_id",
            (float(since_ts),),
        ).fetchall()
        for row in rows:
            entry = stats.setdefault(row["rid"], {"count": 0, "lastAt": None})
            entry["count"] += int(row["n"] or 0)
            if row["last_at"] and (entry["lastAt"] is None or row["last_at"] > entry["lastAt"]):
                entry["lastAt"] = float(row["last_at"])
    return stats


def recent_upstream_failures(since_ts: float, limit: int = 1000) -> list[dict[str, Any]]:
    """Latest failed upstream attempts (newest first), excluding local and client outcomes."""
    lim = max(1, min(int(limit or 1000), 5000))
    marks = ",".join("?" * len(_NON_UPSTREAM_OUTCOMES))
    rows: list[dict[str, Any]] = []
    for conn, has_rules in _window_conns(since_ts):
        rule_cols = "error_rule_id, error_category" if has_rules else "NULL AS error_rule_id, NULL AS error_category"
        found = conn.execute(
            f"SELECT started_at, request_id, channel_key, channel_type, model, outcome, error_detail, {rule_cols} "
            f"FROM retry_chain WHERE started_at >= ? AND outcome IS NOT NULL AND outcome NOT IN ({marks}) "
            "ORDER BY started_at DESC LIMIT ?",
            (float(since_ts), *_NON_UPSTREAM_OUTCOMES, lim),
        ).fetchall()
        rows.extend(dict(row) for row in found)
    rows.sort(key=lambda row: row["started_at"] or 0, reverse=True)
    return rows[:lim]


def record_proxy_attempt(
    request_id: str | RequestLogHandle,
    retry_attempt_id: int | RowLogHandle | None,
    attempt_order: int,
    proxy_name: str,
    started_at: float,
    *,
    round_id: str | None = None,
    transport: str | None = None,
    request_mode: str | None = None,
) -> RowLogHandle:
    """Insert one real route round (including ``direct``) with a bound handle."""
    request = _request_handle(request_id)
    retry_id: int | None = None
    if retry_attempt_id is not None:
        retry = _row_handle(
            retry_attempt_id, table="retry_chain", request=request,
        )
        if retry.db != request.db:
            raise ValueError("retry and route round must belong to the same monthly DB")
        retry_id = retry.row_id
    with _write_lock:
        conn = _get_conn_for_ref(request.db)
        cur = conn.execute(
            """INSERT INTO proxy_chain
               (request_id, retry_attempt_id, attempt_order, round_id, transport,
                request_mode, proxy_name, started_at)
               VALUES (?,?,?,?,?,?,?,?)""",
            (
                request.request_id, retry_id, attempt_order, round_id, transport,
                request_mode, proxy_name, started_at,
            ),
        )
        conn.commit()
        row = RowLogHandle(
            table="proxy_chain", row_id=int(cur.lastrowid),
            request_id=request.request_id, db=request.db,
        )
    if request_events.active():
        _publish_request_event("updated", {"id": request.request_id})
    return row


def update_proxy_attempt(
    proxy_attempt_id: int | RowLogHandle,
    started_at: float | None = None,
    connect_ms: int | None = None,
    first_byte_ms: int | None = None,
    idle_ms: int | None = None,
    total_ms: int | None = None,
    dns_ms: int | None = None,
    tcp_ms: int | None = None,
    proxy_tcp_ms: int | None = None,
    proxy_tunnel_ms: int | None = None,
    tls_ms: int | None = None,
    target_tls_ms: int | None = None,
    ws_handshake_ms: int | None = None,
    request_upload_ms: int | None = None,
    response_headers_wait_ms: int | None = None,
    response_body_first_byte_wait_ms: int | None = None,
    ended_at: float | None = None,
    outcome: str | None = None,
    error_detail: str | None = None,
    bytes_up: int | None = None,
    bytes_down: int | None = None,
) -> None:
    fields, vals = [], []
    if started_at is not None:
        fields.append("started_at=?"); vals.append(float(started_at))
    if connect_ms is not None:
        fields.append("connect_ms=?"); vals.append(connect_ms)
    for name, value in (
        ("first_byte_ms", first_byte_ms),
        ("idle_ms", idle_ms),
        ("total_ms", total_ms),
        ("dns_ms", dns_ms),
        ("tcp_ms", tcp_ms),
        ("proxy_tcp_ms", proxy_tcp_ms),
        ("proxy_tunnel_ms", proxy_tunnel_ms),
        ("tls_ms", tls_ms),
        ("target_tls_ms", target_tls_ms),
        ("ws_handshake_ms", ws_handshake_ms),
        ("request_upload_ms", request_upload_ms),
        ("response_headers_wait_ms", response_headers_wait_ms),
        ("response_body_first_byte_wait_ms", response_body_first_byte_wait_ms),
    ):
        if value is not None:
            fields.append(f"{name}=?"); vals.append(int(value))
    if ended_at is not None:
        fields.append("ended_at=?"); vals.append(ended_at)
    if outcome is not None:
        fields.append("outcome=?"); vals.append(outcome)
    if error_detail is not None:
        fields.append("error_detail=?"); vals.append(error_detail)
    if bytes_up is not None:
        fields.append("bytes_up=?"); vals.append(int(bytes_up or 0))
    if bytes_down is not None:
        fields.append("bytes_down=?"); vals.append(int(bytes_down or 0))
    if not fields:
        return
    handle = _row_handle(proxy_attempt_id, table="proxy_chain")
    vals.append(handle.row_id)
    with _write_lock:
        conn = _get_conn_for_ref(handle.db)
        conn.execute(
            f"UPDATE proxy_chain SET {', '.join(fields)} WHERE id=?",
            vals,
        )
        conn.commit()




def record_local_web_call(
    request_id: str | RequestLogHandle,
    round_no: int,
    tool_name: str,
    query: str | None = None,
    url: str | None = None,
    started_at: float | None = None,
) -> RowLogHandle:
    request = _request_handle(request_id)
    with _write_lock:
        conn = _get_conn_for_ref(request.db)
        cur = conn.execute(
            """INSERT INTO local_web_log
               (request_id, round_no, tool_name, query, url, started_at, status)
               VALUES (?,?,?,?,?,?,?)""",
            (
                request.request_id, int(round_no or 0), tool_name,
                query, url, float(started_at or time.time()), "running",
            ),
        )
        conn.commit()
        return RowLogHandle(
            table="local_web_log", row_id=int(cur.lastrowid),
            request_id=request.request_id, db=request.db,
        )


def finish_local_web_call(
    log_id: int | RowLogHandle,
    *,
    status: str,
    result_count: int = 0,
    content_bytes: int = 0,
    content_chars: int = 0,
    error_message: str | None = None,
    ended_at: float | None = None,
) -> None:
    handle = _row_handle(log_id, table="local_web_log")
    with _write_lock:
        conn = _get_conn_for_ref(handle.db)
        conn.execute(
            """UPDATE local_web_log SET
               ended_at=?, status=?, result_count=?, content_bytes=?, content_chars=?, error_message=?
               WHERE id=?""",
            (
                float(ended_at or time.time()), status, int(result_count or 0),
                int(content_bytes or 0), int(content_chars or 0),
                (error_message[:4000] if isinstance(error_message, str) else error_message),
                handle.row_id,
            ),
        )
        conn.commit()


def local_web_count(request_id: str | RequestLogHandle) -> int:
    handle = _request_handle(request_id)
    row = _get_conn_for_ref(handle.db).execute(
        "SELECT COUNT(*) AS n FROM local_web_log WHERE request_id=?",
        (handle.request_id,),
    ).fetchone()
    return int(row["n"] or 0) if row else 0


# ─── 搜索来源调用日志（独立顶层表）────────────────────────────────────
#
# 与 `local_web_log` 的区别：后者是「某次请求干了什么」的附属明细，随请求一起
# 留存清理；本表记录**搜索来源的每一次真实上游调用与结算事实**，是独立业务面，
# 有自己的来源/账户/模型/费用维度，与请求日志解耦（request_id 可为空）。

_SEARCH_ROWS = (
    "id", "call_id", "attempt_no", "origin", "request_id", "round_no",
    "source_id", "source_type", "source_name", "operation",
    "credential_kind", "credential_label", "account_key", "credential_index",
    "model", "query", "url", "started_at", "ended_at", "status", "error_code",
    "elapsed_ms", "result_count", "content_chars",
    "input_tokens", "output_tokens", "cache_creation_tokens", "cache_read_tokens",
    "usage_observed", "pricing_model", "cost_source", "cost_ticks", "settled_at",
)


def record_search_call(
    *,
    call_id: str,
    attempt_no: int = 0,
    origin: str = "managed_round",
    request_id: str | None = None,
    round_no: int = 0,
    source_id: str,
    source_type: str,
    source_name: str = "",
    operation: str = "search",
    credential_kind: str = "",
    credential_label: str = "",
    account_key: str = "",
    credential_index: int | None = None,
    model: str = "",
    query: str | None = None,
    url: str | None = None,
    started_at: float | None = None,
    db: LogDbRef | None = None,
) -> RowLogHandle:
    """Open one search-call row; the settlement update closes it.

    Lives in whichever monthly DB is current at start, and never depends on a
    request_log parent existing.
    """
    ref = db if db is not None else _db_ref_for_timestamp(started_at)
    with _write_lock:
        conn = _get_conn_for_ref(ref)
        cur = conn.execute(
            """INSERT INTO search_call_log
               (call_id, attempt_no, origin, request_id, round_no,
                source_id, source_type, source_name, operation,
                credential_kind, credential_label, account_key, credential_index,
                model, query, url, started_at, status)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                str(call_id), int(attempt_no or 0), str(origin or ""),
                (str(request_id) if request_id else None), int(round_no or 0),
                str(source_id), str(source_type), str(source_name or ""),
                str(operation or "search"),
                str(credential_kind or ""), str(credential_label or ""),
                str(account_key or ""), credential_index,
                str(model or ""),
                (str(query)[:4000] if isinstance(query, str) else None),
                (str(url)[:4000] if isinstance(url, str) else None),
                float(started_at or time.time()), "running",
            ),
        )
        conn.commit()
        return _track_call_handle(RowLogHandle(
            table="search_call_log", row_id=int(cur.lastrowid),
            request_id=str(request_id or ""), db=ref,
        ))


def _exa_reported_cost_ticks(response_body: Any) -> int | None:
    """Exa's explicit total only; never infer a fee from credits or subtotals."""
    cost = response_body.get("costDollars") if isinstance(response_body, dict) else None
    total = cost.get("total") if isinstance(cost, dict) else None
    if type(total) not in (int, float):
        return None
    try:
        amount = Decimal(str(total))
        if not amount.is_finite() or amount < 0:
            return None
        ticks = int((amount * model_pricing.TICKS_PER_USD).quantize(
            Decimal("1"), rounding=ROUND_HALF_UP))
        return ticks if 0 <= ticks <= 2**63 - 1 else None
    except (InvalidOperation, ValueError, OverflowError):
        return None


def finish_search_call(
    handle: int | RowLogHandle,
    *,
    status: str,
    error_code: str | None = None,
    elapsed_ms: int | None = None,
    result_count: int = 0,
    content_chars: int = 0,
    response_body: Any = None,
    model: str | None = None,
    provider: str | None = None,
    ended_at: float | None = None,
) -> None:
    """Close one search-call row with its outcome and settlement facts.

    Billing reuses the exact same normalization as the request chain
    (``normalize_response_billing`` + ``estimate_cost``) so search cost is
    comparable with every other upstream call. A missing usage object stays
    ``unpriced``: it is never converted into a fabricated zero-cost settlement.
    """
    row_handle = _row_handle(handle, table="search_call_log")
    normalized = model_pricing.normalize_response_billing(response_body)
    tokens, cache_split, observed = _usage_values(None, None, normalized)
    pricing_model: str | None = None
    cost_source = "unpriced"
    cost_ticks: int | None = None
    # REST search can report money without any model-token usage. Preserve an
    # explicit Exa total (including zero), without inventing token counters/fees.
    exa_ticks = _exa_reported_cost_ticks(response_body) if provider == "exa" else None
    if exa_ticks is not None:
        observed = True
        cost_source, cost_ticks = "actual", exa_ticks
    # xAI reports an authoritative settled cost; prefer it over any estimate.
    elif observed and normalized.actual_cost_ticks is not None and str(provider or "") == "xai":
        cost_source, cost_ticks = "actual", int(normalized.actual_cost_ticks)
    elif observed and model:
        priority = model_pricing.priority_from_service_tier(normalized.service_tier)
        estimate = (model_pricing.estimate_cost(
            str(model),
            input_tokens=tokens[0], output_tokens=tokens[1],
            cache_creation_tokens=tokens[2], cache_read_tokens=tokens[3],
            priority=priority,
        ) if priority is not None else None)
        if priority is not None and estimate is None and cache_split is not None and tokens[2] > 0:
            # Use the same exact 5m/1h settlement as ordinary upstream calls.
            # The persisted account/source supplies the binding scope; never
            # manufacture a provider or pick a TTL from the aggregate count.
            with _write_lock:
                row = _get_conn_for_ref(row_handle.db).execute(
                    "SELECT account_key, source_id, source_type FROM search_call_log WHERE id=?",
                    (row_handle.row_id,),
                ).fetchone()
            estimate = None
            if row is not None:
                account = str(row["account_key"] or "")
                binding = model_pricing.build_pricing_binding(
                    channel_key=f"oauth:{account}" if account else f"search:{row['source_id']}",
                    channel_type="oauth" if account else "api",
                    upstream_protocol="anthropic" if row["source_type"] == "anthropic" else "openai-responses",
                    outbound_model_id=str(model),
                )
                settled = model_pricing.estimate_cost_from_binding(
                    binding, input_tokens=tokens[0], output_tokens=tokens[1],
                    cache_creation_tokens=tokens[2], cache_read_tokens=tokens[3],
                    cache_creation_5m_tokens=cache_split[0], cache_creation_1h_tokens=cache_split[1],
                    priority=bool(priority),
                )
                if settled is not None:
                    estimate = settled[0]
        if estimate is not None:
            pricing_model = estimate.pricing_model
            cost_source, cost_ticks = "estimated", int(estimate.total_ticks)
    with _write_lock:
        conn = _get_conn_for_ref(row_handle.db)
        conn.execute(
            """UPDATE search_call_log SET
               ended_at=?, status=?, error_code=?, elapsed_ms=?,
               result_count=?, content_chars=?,
               input_tokens=?, output_tokens=?, cache_creation_tokens=?, cache_read_tokens=?,
               usage_observed=?, model=COALESCE(?, model),
               pricing_model=?, cost_source=?, cost_ticks=?, settled_at=?
               WHERE id=?""",
            (
                float(ended_at or time.time()), str(status or ""),
                (str(error_code)[:200] if error_code else None),
                (int(elapsed_ms) if elapsed_ms is not None else None),
                int(result_count or 0), int(content_chars or 0),
                tokens[0], tokens[1], tokens[2], tokens[3],
                1 if observed else 0,
                (str(model) if model else None),
                pricing_model, str(cost_source or "unpriced"), cost_ticks,
                float(ended_at or time.time()), row_handle.row_id,
            ),
        )
        conn.commit()
        _release_call_handle(row_handle)


def search_call_stats(since_ts: float, *, source_id: str | None = None) -> list[dict]:
    """Aggregate search calls per source since ``since_ts`` (cross-month).

    Success counts, attempts, latency and settled cost only. No credential or
    query text is aggregated.
    """
    by_source: dict[str, dict] = {}
    for conn, close_fn in _iter_month_conns_all(since_ts):
        try:
            if "search_call_log" not in _existing_tables(conn):
                continue
            sql = (
                "SELECT source_id, source_type,"
                " MAX(source_name) AS source_name, COUNT(*) AS attempts,"
                " SUM(CASE WHEN status='success' THEN 1 ELSE 0 END) AS success,"
                " SUM(CASE WHEN status='error' THEN 1 ELSE 0 END) AS failed,"
                " SUM(CASE WHEN status='running' THEN 1 ELSE 0 END) AS running,"
                " SUM(COALESCE(elapsed_ms,0)) AS elapsed_sum,"
                " SUM(CASE WHEN elapsed_ms IS NOT NULL THEN 1 ELSE 0 END) AS elapsed_n,"
                " SUM(COALESCE(result_count,0)) AS result_count,"
                " SUM(COALESCE(input_tokens,0)) AS input_tokens,"
                " SUM(COALESCE(output_tokens,0)) AS output_tokens,"
                " SUM(COALESCE(cache_creation_tokens,0)) AS cache_creation_tokens,"
                " SUM(COALESCE(cache_read_tokens,0)) AS cache_read_tokens,"
                " SUM(COALESCE(cost_ticks,0)) AS cost_ticks,"
                " SUM(CASE WHEN usage_observed=1 THEN 1 ELSE 0 END) AS usage_observed,"
                " MAX(started_at) AS last_at"
                " FROM search_call_log WHERE started_at>=?"
            )
            args: list = [float(since_ts)]
            if source_id:
                sql += " AND source_id=?"
                args.append(str(source_id))
            sql += " GROUP BY source_id, source_type"
            rows = conn.execute(sql, tuple(args)).fetchall()
        except (sqlite3.OperationalError, HistoricalLogError):
            continue
        finally:
            close_fn()
        for row in rows:
            key = str(row["source_id"])
            bucket = by_source.setdefault(key, {
                "source_id": key, "source_type": str(row["source_type"] or ""),
                "source_name": str(row["source_name"] or ""),
                "attempts": 0, "success": 0, "failed": 0, "running": 0,
                "elapsed_sum": 0, "elapsed_n": 0, "result_count": 0,
                "input_tokens": 0, "output_tokens": 0,
                "cache_creation_tokens": 0, "cache_read_tokens": 0,
                "cost_ticks": 0, "usage_observed": 0, "last_at": 0.0,
            })
            bucket["source_type"] = bucket["source_type"] or str(row["source_type"] or "")
            bucket["source_name"] = bucket["source_name"] or str(row["source_name"] or "")
            for field in ("attempts", "success", "failed", "running", "elapsed_sum",
                          "elapsed_n", "result_count", "input_tokens", "output_tokens",
                          "cache_creation_tokens", "cache_read_tokens", "cost_ticks",
                          "usage_observed"):
                bucket[field] += int(row[field] or 0)
            bucket["last_at"] = max(bucket["last_at"], float(row["last_at"] or 0.0))
    return sorted(by_source.values(), key=lambda item: item["attempts"], reverse=True)


def _call_log_page(
    table: str, timestamp: str, since_ts: float, *, filters: dict,
    limit: int, offset: int,
) -> list[dict]:
    """Merge narrow indexed cursors; hydrate only the requested page's bodies.

    Table/column names come only from the two private call sites below. Each
    monthly cursor is bounded by the global prefix, with one lookahead per
    source in the heap. Closing the stack also closes partially read cursors.
    """
    limit = max(1, min(int(limit or 50), 500))
    offset = max(0, int(offset or 0))
    where = [f"{timestamp}>=?"]
    args: list[Any] = [float(since_ts)]
    for field, value in filters.items():
        if value:
            where.append(f"{field}=?")
            args.append(str(value))

    def stream(conn, cursor):
        for row in cursor:
            yield conn, row

    with ExitStack() as stack:
        streams = []
        for conn, close_fn in _iter_month_conns_all(since_ts):
            stack.callback(close_fn)
            try:
                if table not in _existing_tables(conn):
                    continue
                stack.enter_context(_management_search_snapshot(conn))
                cursor = conn.execute(
                    f"SELECT id, {timestamp} FROM {table} WHERE {' AND '.join(where)} "
                    f"ORDER BY {timestamp} DESC, id DESC LIMIT ?",
                    (*args, min(offset + limit, (1 << 63) - 1)),
                )
                stack.callback(cursor.close)
                streams.append(stream(conn, cursor))
            except (sqlite3.OperationalError, HistoricalLogError):
                continue
        selected = []
        merged = heapq.merge(
            *streams,
            key=lambda item: (float(item[1][timestamp] or 0.0), int(item[1]["id"])),
            reverse=True,
        )
        for index, (conn, row) in enumerate(merged):
            if index < offset:
                continue
            selected.append((conn, int(row["id"])))
            if len(selected) == limit:
                break
        ids_by_conn: dict[sqlite3.Connection, list[int]] = {}
        for conn, row_id in selected:
            ids_by_conn.setdefault(conn, []).append(row_id)
        hydrated = {}
        for conn, ids in ids_by_conn.items():
            placeholders = ','.join('?' for _ in ids)
            for row in conn.execute(f"SELECT * FROM {table} WHERE id IN ({placeholders})", ids):
                hydrated[(conn, int(row["id"]))] = dict(row)
        return [hydrated[key] for key in selected]


def search_call_entries(
    since_ts: float,
    *,
    source_id: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> list[dict]:
    """Recent search-call rows (newest first) for the log viewer."""
    return _call_log_page(
        "search_call_log", "started_at", since_ts,
        filters={"source_id": source_id}, limit=limit, offset=offset,
    )


# ── MCP 工具调用事实 ────────────────────────────────────────────────────────
#
# 与 request_log / search_call_log / image_call_logs 并列的独立事实表：它记录
# "客户怎么使用 MCP"，包括那些**没有产生任何上游调用**的调用（工具被禁用、
# Key 无权限、参数非法）。这些在按上游调用记账的表里根本不存在，这正是本表
# 独立存在的理由。真实上游调用仍由各自的表记录，用 call_id 关联。

def _mcp_params_json(params: Any, max_chars: int = 8000) -> str:
    """Bound a diagnostic snapshot without turning it into invalid JSON.

    Ordinary parameters are byte-for-byte unchanged. Oversized string values
    retain previews and short sibling fields (model, count, etc.). If even the
    container structure exceeds the budget, use an explicitly marked preview.
    """
    text = json.dumps(params, ensure_ascii=False, default=str)
    if len(text) <= max_chars:
        return text
    value = json.loads(text)

    def clip(item, limit):
        if isinstance(item, str):
            return item if len(item) <= limit else item[:limit] + "… [truncated]"
        if isinstance(item, dict):
            return {key: clip(child, limit) for key, child in item.items()}
        if isinstance(item, list):
            return [clip(child, limit) for child in item]
        return item

    def encode(limit):
        return json.dumps(clip(value, limit), ensure_ascii=False)

    best = encode(0)
    if len(best) > max_chars:
        # Huge arrays/key sets cannot be bounded by clipping their values.
        def encode(limit):
            return json.dumps({"_parrot_truncated": True, "preview": text[:limit]}, ensure_ascii=False)
        best = encode(0)
    low, high = 0, max_chars
    while low <= high:
        middle = (low + high) // 2
        candidate = encode(middle)
        if len(candidate) <= max_chars:
            best, low = candidate, middle + 1
        else:
            high = middle - 1
    return best


def record_mcp_call(
    *,
    call_id: str,
    tool_name: str,
    api_key_name: str | None = None,
    client_name: str | None = None,
    client_version: str | None = None,
    protocol_version: str | None = None,
    params: Any = None,
    started_at: float | None = None,
) -> RowLogHandle:
    """Open one MCP tool-call row. Logging never breaks the tool call itself."""
    ref = _db_ref_for_timestamp(started_at)
    payload: str | None = None
    if params is not None:
        try:
            payload = _mcp_params_json(params)
        except Exception:
            payload = None
    with _write_lock:
        conn = _get_conn_for_ref(ref)
        cur = conn.execute(
            """INSERT INTO mcp_call_log
               (call_id, created_at, api_key_name, client_name, client_version,
                protocol_version, tool_name, params_json, status)
               VALUES (?,?,?,?,?,?,?,?,?)""",
            (
                str(call_id), float(started_at or time.time()),
                (str(api_key_name) if api_key_name else None),
                (str(client_name)[:200] if client_name else None),
                (str(client_version)[:100] if client_version else None),
                (str(protocol_version)[:64] if protocol_version else None),
                str(tool_name), payload, "running",
            ),
        )
        conn.commit()
        return _track_call_handle(RowLogHandle(table="mcp_call_log", row_id=int(cur.lastrowid),
                            request_id=str(call_id), db=ref))


def finish_mcp_call(
    handle: int | RowLogHandle | None,
    *,
    status: str,
    error_code: str | None = None,
    error_message: str | None = None,
    elapsed_ms: int | None = None,
    source_id: str | None = None,
    source_type: str | None = None,
    model: str | None = None,
    provider: str | None = None,
    account_key: str | None = None,
    result_count: int = 0,
    result_bytes: int = 0,
    media_tokens: Any = None,
    video_request_id: str | None = None,
    input_tokens: int = 0,
    output_tokens: int = 0,
    cost_ticks: int | None = None,
    ended_at: float | None = None,
) -> None:
    """Close one MCP tool-call row with its outcome."""
    if handle is None:
        return
    row_handle = _row_handle(handle, table="mcp_call_log")
    tokens_payload = None
    if media_tokens:
        tokens_payload = json.dumps(list(media_tokens), ensure_ascii=False)[:4000]
    with _write_lock:
        conn = _get_conn_for_ref(row_handle.db)
        conn.execute(
            """UPDATE mcp_call_log SET
               status=?, error_code=?, error_message=?, elapsed_ms=?,
               source_id=?, source_type=?, model=?, provider=?, account_key=?,
               result_count=?, result_bytes=?, media_tokens=?, video_request_id=?,
               input_tokens=?, output_tokens=?, cost_ticks=?
               WHERE id=?""",
            (
                str(status), error_code,
                (str(error_message)[:4000] if error_message else None),
                (int(elapsed_ms) if elapsed_ms is not None else None),
                (str(source_id) if source_id else None),
                (str(source_type) if source_type else None),
                (str(model) if model else None),
                (str(provider) if provider else None),
                (str(account_key) if account_key else None),
                int(result_count or 0), int(result_bytes or 0),
                tokens_payload,
                (str(video_request_id) if video_request_id else None),
                int(input_tokens or 0), int(output_tokens or 0),
                (int(cost_ticks) if cost_ticks is not None else None),
                row_handle.row_id,
            ),
        )
        conn.commit()
        _release_call_handle(row_handle)


def save_mcp_call_detail(
    handle: int | RowLogHandle | None,
    result_body: Any = None,
    *,
    created_at: float | None = None,
) -> None:
    """Persist the tool's returned content for one MCP call.

    Only the content the model actually saw is stored (``_model_visible_search_result``
    output for search, the tool result for media).  Writes are gated by the same
    ``logStoreBodies`` switch as the request/response bodies, so turning it off
    stops new content from being kept without touching existing rows.
    """
    if handle is None or result_body is None:
        return
    if not _store_log_bodies():
        return
    row_handle = _row_handle(handle, table="mcp_call_log")
    if isinstance(result_body, (dict, list)):
        try:
            text = json.dumps(result_body, ensure_ascii=False, default=str)
        except Exception:
            return
    else:
        text = str(result_body)
    ref = row_handle.db or _db_ref_for_timestamp(created_at)
    with _write_lock:
        conn = _get_conn_for_ref(ref)
        conn.execute(
            """INSERT INTO mcp_call_detail (call_id, created_at, result_body)
               VALUES (?,?,?)
               ON CONFLICT(call_id) DO UPDATE SET result_body=excluded.result_body""",
            (str(row_handle.request_id), float(created_at or time.time()), text),
        )
        conn.commit()


def mcp_call_detail(call_id: str) -> dict | None:
    """Read one MCP call's stored content, or ``None`` when not retained."""
    key = str(call_id or "")
    if not key:
        return None
    for conn, close_fn in _iter_month_conns_all(0.0):
        try:
            if "mcp_call_detail" not in _existing_tables(conn):
                continue
            purged_expr = (
                "purged_at" if "purged_at" in _table_columns(conn, "mcp_call_detail")
                else "NULL AS purged_at"
            )
            row = conn.execute(
                f"SELECT call_id, created_at, result_body, {purged_expr} "
                "FROM mcp_call_detail WHERE call_id=?",
                (key,),
            ).fetchone()
        except (sqlite3.OperationalError, HistoricalLogError):
            continue
        finally:
            close_fn()
        if row is not None:
            return dict(row)
    return None


def mcp_call_entry(call_id: str, *, since_ts: float = 0.0) -> dict | None:
    """One exact call summary, independent of list pagination.

    The management control owns authorization. Historical reads stay read-only;
    idx_mcp_call_id bounds each monthly lookup to the requested identity.
    """
    key = str(call_id or "")
    if not key:
        return None
    for conn, close_fn in _iter_month_conns_all(since_ts):
        try:
            if "mcp_call_log" not in _existing_tables(conn):
                continue
            row = conn.execute(
                "SELECT * FROM mcp_call_log WHERE call_id=? AND created_at>=? LIMIT 1",
                (key, float(since_ts)),
            ).fetchone()
            if row is not None:
                return dict(row)
        except (sqlite3.OperationalError, HistoricalLogError):
            continue
        finally:
            close_fn()
    return None


def mcp_call_entries(
    since_ts: float,
    *,
    api_key_name: str | None = None,
    tool_name: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> list[dict]:
    """Recent MCP tool-call rows (newest first) for the log viewer."""
    return _call_log_page(
        "mcp_call_log", "created_at", since_ts,
        filters={"api_key_name": api_key_name, "tool_name": tool_name},
        limit=limit, offset=offset,
    )


def mcp_call_stats(since_ts: float) -> list[dict]:
    """Aggregate MCP calls per tool since ``since_ts`` (cross-month).

    Only counts and latency are aggregated here; parameter text and credentials
    are never aggregated, matching the search-call statistics口径.
    """
    by_tool: dict[str, dict] = {}
    for conn, close_fn in _iter_month_conns_all(since_ts):
        try:
            if "mcp_call_log" not in _existing_tables(conn):
                continue
            rows = conn.execute(
                "SELECT tool_name,"
                " COUNT(*) AS calls,"
                " SUM(CASE WHEN status='success' THEN 1 ELSE 0 END) AS success,"
                " SUM(CASE WHEN status='error' THEN 1 ELSE 0 END) AS failed,"
                " SUM(COALESCE(elapsed_ms,0)) AS elapsed_sum,"
                " SUM(CASE WHEN elapsed_ms IS NOT NULL THEN 1 ELSE 0 END) AS elapsed_n,"
                " MAX(created_at) AS last_at"
                " FROM mcp_call_log WHERE created_at>=? GROUP BY tool_name",
                (float(since_ts),),
            ).fetchall()
        except (sqlite3.OperationalError, HistoricalLogError):
            continue
        finally:
            close_fn()
        for row in rows:
            key = str(row["tool_name"])
            bucket = by_tool.setdefault(key, {
                "tool_name": key, "calls": 0, "success": 0, "failed": 0,
                "elapsed_sum": 0, "elapsed_n": 0, "last_at": 0.0,
            })
            for field in ("calls", "success", "failed", "elapsed_sum", "elapsed_n"):
                bucket[field] += int(row[field] or 0)
            bucket["last_at"] = max(bucket["last_at"], float(row["last_at"] or 0.0))
    return sorted(by_tool.values(), key=lambda item: item["calls"], reverse=True)


def mcp_call_status_counts(since_ts: float) -> dict[str, int]:
    """Count MCP calls per status since ``since_ts`` (cross-month).

    ``stats()`` only splits success/error per tool, but the log also carries
    ``denied`` (refused before any upstream call), ``timeout`` and ``running``.
    The summary needs each bucket explicitly rather than inferring it by
    subtraction, otherwise refusals and timeouts silently disappear.
    """
    counts: dict[str, int] = {}
    for conn, close_fn in _iter_month_conns_all(since_ts):
        try:
            if "mcp_call_log" not in _existing_tables(conn):
                continue
            rows = conn.execute(
                "SELECT status, COUNT(*) AS n FROM mcp_call_log"
                " WHERE created_at>=? GROUP BY status",
                (float(since_ts),),
            ).fetchall()
        except (sqlite3.OperationalError, HistoricalLogError):
            continue
        finally:
            close_fn()
        for row in rows:
            key = str(row["status"] or "")
            counts[key] = counts.get(key, 0) + int(row["n"] or 0)
    return counts


def finish_managed_search_request(
    handle: RequestLogHandle,
    *,
    status: str,
    http_status: int | None,
    error_message: str | None = None,
    response_body: str | None = None,
) -> None:
    """Finalize the logical search request, not another model billing attempt.

    Model rounds already settled their own immutable usage. Reusing
    finish_success/finish_error here would overwrite their dispatch facts or
    try to bill the aggregated response again. A concrete handle also keeps
    this final update in the original month after the round released its binding.
    """
    if not isinstance(handle, RequestLogHandle):
        raise TypeError("managed search finalization requires a concrete request handle")
    if status not in ("success", "error", "cancelled"):
        raise ValueError("invalid managed search terminal status")
    with _write_lock:
        conn = _get_conn_for_ref(handle.db)
        conn.execute(
            """UPDATE request_log SET status=?, finished_at=?, http_status=?,
               error_message=? WHERE request_id=?""",
            (status, time.time(), http_status, error_message, handle.request_id),
        )
        if _store_log_bodies():
            # A cancellation has no final body: do not retain a hidden tool-call
            # round as if it were the response delivered to the client.
            conn.execute(
                "UPDATE request_detail SET response_body=? WHERE request_id=?",
                (response_body, handle.request_id),
            )
        conn.commit()
    if status == "success":
        from . import apikey_guard
        apikey_guard.mark_completed(handle.request_id)
    _announce_finished(handle, final=True)


def finish_success(
    request_id: str | RequestLogHandle,
    final_channel_key: str,
    final_channel_type: str,
    final_model: str,
    input_tokens: int = 0,
    output_tokens: int = 0,
    cache_creation_tokens: int = 0,
    cache_read_tokens: int = 0,
    connect_ms: int | None = None,
    first_token_ms: int | None = None,
    idle_ms: int | None = None,
    total_ms: int | None = None,
    final_round_id: str | None = None,
    request_elapsed_ms: int | None = None,
    retry_count: int = 0,
    affinity_hit: int = 0,
    response_body: str | None = None,
    http_status: int = 200,
    upstream_protocol: str | None = None,
    upstream_transport: str | None = None,
    proxy_name: str | None = None,
    proxy_bytes_up: int | None = None,
    proxy_bytes_down: int | None = None,
    request_upload_ms: int | None = None,
    response_headers_wait_ms: int | None = None,
    response_body_first_byte_wait_ms: int | None = None,
    usage_observed: bool | None = None,
    response_signals: model_reroute.ResponseModelSignals | None = None,
    http_header_model: str | None = None,
) -> None:
    handle = _request_handle(request_id)
    with _write_lock:
        conn = _get_conn_for_ref(handle.db)
        normalized_billing = model_pricing.normalize_response_billing(response_body)
        actual_model, safety_review, model_signal_conflict = _upstream_observation(
            response_body, final_model,
            channel_key=final_channel_key, channel_type=final_channel_type,
            upstream_protocol=str(upstream_protocol or ""),
            response_signals=response_signals, http_header_model=http_header_model,
        )
        supplied_usage = {
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "cache_creation": cache_creation_tokens,
            "cache_read": cache_read_tokens,
        }
        _tokens, _supplied_split, supplied_valid = _strict_tracker_usage(supplied_usage)
        if usage_observed is not None:
            observed = bool(usage_observed and supplied_valid)
        elif normalized_billing.usage_invalid:
            observed = False
        else:
            observed = bool(normalized_billing.usage_observed or any(_tokens))
        round_status, round_finished_at = _round_terminal(handle.request_id, "success", time.time())
        conn.execute(
            """UPDATE request_log SET
                 status=?, finished_at=?, http_status=?,
                 final_channel_key=?, final_channel_type=?, final_model=?,
                 input_tokens=?, output_tokens=?,
                 cache_creation_tokens=?, cache_read_tokens=?,
                 connect_time_ms=?, first_token_time_ms=?, idle_time_ms=?, total_time_ms=?,
                 final_round_id=?, request_elapsed_ms=?,
                 retry_count=?, affinity_hit=?, upstream_protocol=?, upstream_transport=?, proxy_name=?,
                 proxy_bytes_up=?, proxy_bytes_down=?,
                 request_upload_ms=?, response_headers_wait_ms=?,
                 response_body_first_byte_wait_ms=?, usage_observed=?,
                 actual_service_tier=?,
                 upstream_actual_model=?, safety_review=?, model_signal_conflict=?
               WHERE request_id=?""",
            (
                round_status, round_finished_at, http_status,
                final_channel_key, final_channel_type, final_model,
                input_tokens, output_tokens,
                cache_creation_tokens, cache_read_tokens,
                connect_ms, first_token_ms, idle_ms, total_ms,
                final_round_id, request_elapsed_ms,
                retry_count, affinity_hit, upstream_protocol, upstream_transport, proxy_name,
                int(proxy_bytes_up or 0), int(proxy_bytes_down or 0),
                request_upload_ms, response_headers_wait_ms,
                response_body_first_byte_wait_ms,
                1 if observed else 0,
                normalized_billing.service_tier,
                actual_model, safety_review, model_signal_conflict,
                handle.request_id,
            ),
        )
        if response_body is not None and _store_log_bodies():
            conn.execute(
                "UPDATE request_detail SET response_body=? WHERE request_id=?",
                (response_body, handle.request_id),
            )
        _settle_latest_retry_locked(
            conn, handle.request_id, outcome="success", response_body=response_body,
            usage=supplied_usage,
            usage_observed=usage_observed, final=True,
        )
        conn.commit()
        if _request_handles.get(handle.request_id) == handle:
            _release_request_handle(handle.request_id)
    if round_status == "success":
        from . import apikey_guard
        apikey_guard.mark_completed(handle.request_id)
    _announce_finished(handle)

    if actual_model or model_signal_conflict:
        _notify_upstream_observation(
            handle,
            actual_model=actual_model,
            final_channel_key=final_channel_key,
            final_channel_type=final_channel_type,
            outbound_model=final_model,
            model_signal_conflict=model_signal_conflict,
        )


def finish_error(
    request_id: str | RequestLogHandle,
    error_message: str,
    retry_count: int = 0,
    final_channel_key: str | None = None,
    final_channel_type: str | None = None,
    final_model: str | None = None,
    connect_ms: int | None = None,
    first_token_ms: int | None = None,
    idle_ms: int | None = None,
    total_ms: int | None = None,
    final_round_id: str | None = None,
    request_elapsed_ms: int | None = None,
    http_status: int | None = None,
    response_body: str | None = None,
    affinity_hit: int = 0,
    upstream_protocol: str | None = None,
    upstream_transport: str | None = None,
    proxy_name: str | None = None,
    proxy_bytes_up: int | None = None,
    proxy_bytes_down: int | None = None,
    request_upload_ms: int | None = None,
    response_headers_wait_ms: int | None = None,
    response_body_first_byte_wait_ms: int | None = None,
    status: str = "error",
    usage: dict | None = None,
    usage_observed: bool | None = None,
    response_signals: model_reroute.ResponseModelSignals | None = None,
    http_header_model: str | None = None,
) -> None:
    terminal_status = "cancelled" if status == "cancelled" else "error"
    handle = _request_handle(request_id)
    with _write_lock:
        conn = _get_conn_for_ref(handle.db)
        normalized_billing = model_pricing.normalize_response_billing(response_body)
        actual_model, safety_review, model_signal_conflict = _upstream_observation(
            response_body, final_model,
            channel_key=str(final_channel_key or ""),
            channel_type=str(final_channel_type or ""),
            upstream_protocol=str(upstream_protocol or ""),
            response_signals=response_signals, http_header_model=http_header_model,
        )
        _error_tokens, _error_split, error_usage_valid = _strict_tracker_usage(usage)
        if usage_observed is not None:
            observed = bool(usage_observed and error_usage_valid)
        elif normalized_billing.usage_invalid:
            observed = False
        else:
            observed = bool(normalized_billing.usage_observed)
        round_status, round_finished_at = _round_terminal(handle.request_id, terminal_status, time.time())
        conn.execute(
            """UPDATE request_log SET
                 status=?, finished_at=?, error_message=?, http_status=?,
                 final_channel_key=?, final_channel_type=?, final_model=?,
                 connect_time_ms=?, first_token_time_ms=?, idle_time_ms=?, total_time_ms=?,
                 final_round_id=?, request_elapsed_ms=?,
                 retry_count=?, affinity_hit=?, upstream_protocol=?, upstream_transport=?, proxy_name=?,
                 proxy_bytes_up=?, proxy_bytes_down=?,
                 request_upload_ms=?, response_headers_wait_ms=?,
                 response_body_first_byte_wait_ms=?, usage_observed=?,
                 actual_service_tier=?,
                 upstream_actual_model=?, safety_review=?, model_signal_conflict=?
               WHERE request_id=?""",
            (
                round_status, round_finished_at, error_message, http_status,
                final_channel_key, final_channel_type, final_model,
                connect_ms, first_token_ms, idle_ms, total_ms,
                final_round_id, request_elapsed_ms,
                retry_count, affinity_hit, upstream_protocol, upstream_transport, proxy_name,
                int(proxy_bytes_up or 0), int(proxy_bytes_down or 0),
                request_upload_ms, response_headers_wait_ms,
                response_body_first_byte_wait_ms,
                1 if observed else 0,
                normalized_billing.service_tier,
                actual_model, safety_review, model_signal_conflict,
                handle.request_id,
            ),
        )
        if response_body is not None and _store_log_bodies():
            conn.execute(
                "UPDATE request_detail SET response_body=? WHERE request_id=?",
                (response_body, handle.request_id),
            )
        _settle_latest_retry_locked(
            conn, handle.request_id, outcome=terminal_status, response_body=response_body,
            usage=usage, usage_observed=usage_observed, final=True,
        )
        conn.commit()
        if _request_handles.get(handle.request_id) == handle:
            _release_request_handle(handle.request_id)
    _announce_finished(handle)

    if actual_model or model_signal_conflict:
        _notify_upstream_observation(
            handle,
            actual_model=actual_model,
            final_channel_key=str(final_channel_key or ""),
            final_channel_type=str(final_channel_type or ""),
            outbound_model=str(final_model or ""),
            model_signal_conflict=model_signal_conflict,
        )


def _pricing_model_channel_rows(
    conn,
    *,
    model_expr: str,
    channel_expr: str,
    where_sql: str,
    where_args: tuple,
) -> list[sqlite3.Row]:
    """Resolve the model/channel pairs shared by both pricing classifiers."""
    return conn.execute(
        f"""SELECT DISTINCT {model_expr} AS pricing_model,
                            {channel_expr} AS pricing_channel
             FROM request_log WHERE {where_sql}""",
        where_args,
    ).fetchall()


def _long_context_case_sql(
    conn,
    *,
    model_expr: str,
    channel_expr: str,
    prompt_expr: str,
    where_sql: str,
    where_args: tuple,
    pricing_settings,
    pricing_pairs: list[sqlite3.Row] | None = None,
) -> tuple[str, tuple]:
    """Build a small CASE that classifies long context before token SUM()."""

    rows = pricing_pairs if pricing_pairs is not None else _pricing_model_channel_rows(
        conn,
        model_expr=model_expr,
        channel_expr=channel_expr,
        where_sql=where_sql,
        where_args=where_args,
    )
    clauses: list[str] = []
    args: list[Any] = []
    for row in rows:
        model = str(row["pricing_model"] or "?")
        channel = str(row["pricing_channel"] or "?")
        binding = model_metadata.resolve_binding(
            model, scope_key=channel, outbound_model=model,
        )
        threshold = (
            model_pricing.long_context_threshold(
                binding.target, pricing_settings=pricing_settings,
            )
            if binding is not None else 0
        )
        if threshold <= 0:
            continue
        clauses.append(
            f"WHEN {model_expr}=? AND {channel_expr}=? AND {prompt_expr}>? THEN 1"
        )
        args.extend((model, channel, threshold))
    if not clauses:
        return "0", ()
    return "CASE " + " ".join(clauses) + " ELSE 0 END", tuple(args)


def _cache_ttl_known_case_sql(
    conn,
    *,
    model_expr: str,
    channel_expr: str,
    cache_creation_expr: str,
    where_sql: str,
    where_args: tuple,
    pricing_settings,
    pricing_pairs: list[sqlite3.Row] | None = None,
) -> tuple[str, tuple]:
    """Classify requests whose cache-write TTL cannot be reconstructed."""

    rows = pricing_pairs if pricing_pairs is not None else _pricing_model_channel_rows(
        conn,
        model_expr=model_expr,
        channel_expr=channel_expr,
        where_sql=where_sql,
        where_args=where_args,
    )
    ambiguous_pairs: list[tuple[str, str]] = []
    for row in rows:
        model = str(row["pricing_model"] or "?")
        channel = str(row["pricing_channel"] or "?")
        binding = model_metadata.resolve_binding(
            model, scope_key=channel, outbound_model=model,
        )
        if binding is not None and model_pricing.has_ambiguous_cache_write_ttl(
            binding.target, pricing_settings=pricing_settings,
        ):
            ambiguous_pairs.append((model, channel))
    if not ambiguous_pairs:
        return "1", ()
    clauses = " OR ".join(
        f"({model_expr}=? AND {channel_expr}=?)" for _ in ambiguous_pairs
    )
    args = tuple(value for pair in ambiguous_pairs for value in pair)
    return (
        f"CASE WHEN ({clauses}) AND {cache_creation_expr}>0 THEN 0 ELSE 1 END",
        args,
    )


def _estimate_cost_into(bucket: dict, row, *, row_count: int, pricing_settings) -> None:
    row_keys = row.keys() if hasattr(row, "keys") else ()
    if (
        "usage_semantics_known" in row_keys
        and not bool(row["usage_semantics_known"])
    ) or (
        "cache_ttl_known" in row_keys and not bool(row["cache_ttl_known"])
    ):
        _add_unpriced(bucket, row_count)
        return
    forced_long_context = (
        bool(row["long_context"]) if "long_context" in row_keys else None
    )
    raw_model = str(row["pricing_model"] or "?")
    channel = (
        str(row["pricing_channel"] or "")
        if "pricing_channel" in row_keys else ""
    )
    visible_model = (
        str(row["model_key"] or raw_model)
        if "model_key" in row_keys else raw_model
    )
    binding = model_metadata.resolve_binding(
        visible_model, scope_key=channel, outbound_model=raw_model,
    )
    estimate = model_pricing.estimate_cost(
        binding.target if binding is not None else "",
        input_tokens=row["input_tokens"] or 0,
        output_tokens=row["output_tokens"] or 0,
        cache_creation_tokens=row["cache_creation_tokens"] or 0,
        cache_read_tokens=row["cache_read_tokens"] or 0,
        priority=bool(row["fast_mode"]),
        long_context=forced_long_context,
        pricing_settings=pricing_settings,
    )
    if estimate is None:
        _add_unpriced(bucket, row_count)
        return
    _add_cost(bucket, estimate.total_ticks, row_count, actual=False)


def _add_attempt_cost_row(bucket: dict, row) -> None:
    source = str(row["cost_source"] or "unpriced")
    if source == "actual":
        _add_cost(bucket, int(row["cost_ticks"] or 0), 1, actual=True)
    elif source == "estimated":
        _add_cost(bucket, int(row["cost_ticks"] or 0), 1, actual=False)
    else:
        _add_unpriced(bucket, 1)


_ATTEMPT_USAGE_REQUIRED_COLUMNS = {
    "id", "retry_attempt_id", "root_request_id", "call_request_id",
    "channel_key", "channel_type", "model", "outcome",
    "usage_observed", "input_tokens", "output_tokens",
    "cache_creation_tokens", "cache_read_tokens", "cost_source", "cost_ticks",
}


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    try:
        return {
            str(row[1])
            for row in conn.execute(f"PRAGMA table_info({table})").fetchall()
        }
    except sqlite3.Error:
        return set()


def _attempt_table_ready(conn: sqlite3.Connection) -> bool:
    return _ATTEMPT_USAGE_REQUIRED_COLUMNS.issubset(
        _table_columns(conn, "upstream_attempt_usage")
    )



def _effective_attempt_exprs(
    conn: sqlite3.Connection,
    *,
    alias: str = "a",
) -> dict[str, str]:
    """Return immutable live attempt usage expressions.

    Historical Cursor event columns are deliberately ignored. They remain in the
    schema only so existing monthly databases can still be opened safely.
    """
    _ = conn
    prefix = f"{alias}." if alias else ""
    return {
        "included": "1",
        "usage_observed": f"{prefix}usage_observed",
        "input": f"{prefix}input_tokens",
        "output": f"{prefix}output_tokens",
        "cache_creation": f"{prefix}cache_creation_tokens",
        "cache_read": f"{prefix}cache_read_tokens",
    }


def _effective_attempt_row(row: sqlite3.Row | dict) -> dict[str, Any]:
    """Expose stored live usage unchanged, ignoring historical event facts."""
    return dict(row)


def _final_observed_attempt_sql(
    conn: sqlite3.Connection,
    *,
    request_alias: str = "request_log",
) -> str:
    """Whether the ledger contains the root request's final observed usage.

    If only an earlier failed attempt was settled, ``request_log`` still owns
    the successful final-route Token facts and must not be subtracted.
    """
    cols = _table_columns(conn, "upstream_attempt_usage")
    required = {
        "root_request_id", "call_request_id", "channel_key", "model",
        "outcome", "usage_observed",
    }
    if not required.issubset(cols):
        return "0"
    return (
        "EXISTS (SELECT 1 FROM upstream_attempt_usage final_a "
        f"WHERE final_a.root_request_id={request_alias}.request_id "
        "AND final_a.outcome='success' AND final_a.usage_observed=1 "
        f"AND COALESCE(final_a.model,'')=COALESCE({request_alias}.final_model,"
        f"{request_alias}.requested_model,'') AND ("
        f"(final_a.call_request_id={request_alias}.request_id AND "
        f"COALESCE(final_a.channel_key,'')="
        f"COALESCE({request_alias}.final_channel_key,'')) OR "
        f"(COALESCE({request_alias}.final_channel_key,'')='compact-rescue' AND "
        "final_a.call_request_id IN ("
        f"{request_alias}.request_id||':compact:direct',"
        f"{request_alias}.request_id||':compact:reduce')))"
        ")"
    )


def _retry_dispatch_ready(conn: sqlite3.Connection) -> bool:
    return {
        "id", "request_id", "channel_key", "model", "dispatched_at",
    }.issubset(_table_columns(conn, "retry_chain"))


def _retry_root_expr(alias: str = "r") -> str:
    marker = ":compact:"
    return (
        f"CASE WHEN instr({alias}.request_id, '{marker}')>0 "
        f"THEN substr({alias}.request_id, 1, instr({alias}.request_id, '{marker}')-1) "
        f"ELSE {alias}.request_id END"
    )


def _until_sql(until_ts: float | None, column: str = "created_at") -> tuple[str, tuple]:
    """Optional exclusive upper bound for a ``created_at >= ?`` window."""
    if until_ts is None:
        return "", ()
    return f" AND {column}<?", (float(until_ts),)


def _prefer_request_first_join(since_ts: float) -> bool:
    """Use date-first probes only for a proper subset of the live month."""
    month_start = datetime.now(_BJT).replace(
        day=1, hour=0, minute=0, second=0, microsecond=0,
    ).timestamp()
    return float(since_ts) > month_start


def _channel_window_request_first(
    conn: sqlite3.Connection, where: str, where_args: tuple, since_ts: float,
) -> bool:
    """Whether a channel window's attempt/retry joins should start from the window's requests.

    Those ledgers index only the attempt channel, so starting there visits the
    channel's whole month even for a 5h window; the window's requests (every
    channel) are the smaller side for short windows of busy channels.
    """
    if where.strip() != "final_channel_key=?" or not _attempt_rows_exist(conn):
        return False
    channel_rows = int(conn.execute(
        "SELECT COUNT(*) FROM upstream_attempt_usage WHERE channel_key=?", where_args,
    ).fetchone()[0] or 0)
    window_rows = int(conn.execute(
        "SELECT COUNT(*) FROM (SELECT 1 FROM request_log WHERE created_at>=? LIMIT ?)",
        (since_ts, channel_rows + 1),
    ).fetchone()[0] or 0)
    return window_rows <= channel_rows


def _attempt_exclusion_sql(conn: sqlite3.Connection) -> str:
    """Exclude legacy fallback when immutable or dispatch facts exist."""

    parts: list[str] = []
    if _attempt_table_ready(conn):
        parts.append(
            "NOT EXISTS (SELECT 1 FROM upstream_attempt_usage au "
            "WHERE au.root_request_id=request_log.request_id)"
        )
    if _retry_dispatch_ready(conn):
        # Probe the existing request_id index instead of rebuilding the complete
        # dispatched-root set for every pricing/fallback statement.  Compact child
        # IDs map to their root; an exact compact child must not exclude itself.
        parts.append(
            "NOT EXISTS (SELECT 1 FROM retry_chain rd "
            "WHERE rd.request_id=request_log.request_id "
            "AND instr(rd.request_id, ':compact:')=0 "
            "AND rd.dispatched_at IS NOT NULL)"
        )
        parts.append(
            "NOT EXISTS (SELECT 1 FROM retry_chain rd "
            "WHERE rd.request_id>=request_log.request_id||':compact:' "
            "AND rd.request_id<request_log.request_id||':compact;' "
            "AND rd.dispatched_at IS NOT NULL)"
        )
    return ("AND " + " AND ".join(parts) + " ") if parts else ""


def _missing_dispatch_rows(
    conn: sqlite3.Connection,
    *,
    select_sql: str,
    where_sql: str,
    args: tuple,
    group_by_sql: str | None = None,
    request_first: bool = False,
) -> list[sqlite3.Row]:
    """Return dispatched retry rows that crashed before immutable settlement."""

    if not _retry_dispatch_ready(conn):
        return []
    ledger_join = (
        "LEFT JOIN upstream_attempt_usage a ON a.retry_attempt_id=r.id"
        if _attempt_table_ready(conn) else ""
    )
    missing_predicate = "AND a.id IS NULL" if _attempt_table_ready(conn) else ""
    if request_first:
        retry_join = (
            "request_log CROSS JOIN retry_chain r ON ("
            "r.request_id=request_log.request_id OR ("
            "r.request_id>=request_log.request_id||':compact:' AND "
            "r.request_id<request_log.request_id||':compact;'))"
        )
    else:
        root_expr = _retry_root_expr("r")
        retry_join = (
            "retry_chain r JOIN request_log "
            f"ON request_log.request_id={root_expr}"
        )
    return conn.execute(
        f"""SELECT {select_sql}
            FROM {retry_join}
            {ledger_join}
            WHERE r.dispatched_at IS NOT NULL {missing_predicate}
              AND ({where_sql})
            {f'GROUP BY {group_by_sql}' if group_by_sql else ''}""",
        args,
    ).fetchall()


def _request_pricing_exprs(
    conn: sqlite3.Connection,
    *,
    alias: str = "request_log",
) -> dict[str, str]:
    """Return read-only expressions that tolerate pre-pricing monthly schemas."""

    cols = _table_columns(conn, "request_log")
    prefix = f"{alias}." if alias else ""

    def col(name: str, fallback: str) -> str:
        return f"{prefix}{name}" if name in cols else fallback

    usage_observed = col("usage_observed", "NULL")
    upstream_protocol = col("upstream_protocol", "NULL")
    actual_service_tier = col("actual_service_tier", "NULL")
    # Legacy request rows have no immutable outbound-tier fact. Never promote
    # downstream fast_mode intent into a provider tariff; only a tier observed
    # on the upstream response is trustworthy here. New rows use the attempt
    # ledger and therefore do not reach this compatibility expression.
    fast_mode = (
        f"CASE WHEN LOWER(COALESCE({actual_service_tier}, '')) "
        "IN ('priority','fast') THEN 1 ELSE 0 END"
    )
    tier_known = (
        f"CASE WHEN {actual_service_tier} IS NULL "
        f"OR LOWER(TRIM(COALESCE({actual_service_tier}, ''))) "
        "IN ('','default','standard','auto','priority','fast') THEN 1 ELSE 0 END"
    )
    token_total = " + ".join(
        f"COALESCE({col(name, '0')}, 0)"
        for name in (
            "input_tokens", "output_tokens",
            "cache_creation_tokens", "cache_read_tokens",
        )
    )
    cache_read = f"COALESCE({col('cache_read_tokens', '0')}, 0)"
    usage_known = (
        f"CASE WHEN {usage_observed}=0 THEN 0 "
        f"WHEN {usage_observed} IS NULL AND ({token_total})=0 THEN 0 "
        f"WHEN {usage_observed} IS NULL AND {cache_read}>0 "
        f"AND COALESCE({upstream_protocol}, '')='' THEN 0 "
        f"WHEN ({tier_known})=0 THEN 0 ELSE 1 END"
    )
    return {
        "usage_observed": usage_observed,
        "upstream_protocol": upstream_protocol,
        "actual_service_tier": actual_service_tier,
        "fast_mode": fast_mode,
        "usage_known": usage_known,
    }


def _attempt_rows_exist(conn: sqlite3.Connection) -> bool:
    if not _attempt_table_ready(conn):
        return False
    try:
        return conn.execute("SELECT 1 FROM upstream_attempt_usage LIMIT 1").fetchone() is not None
    except sqlite3.OperationalError:
        return False


_COST_TICKS_SUM_TOKEN = "__parrot_cost_ticks_sum__"
_EXACT_INT_SUM_FUNCTION = "_parrot_exact_int_sum"
# Retain the cost-specific name for existing callers and regression probes.
_EXACT_COST_TICKS_SUM_FUNCTION = _EXACT_INT_SUM_FUNCTION
_TOKEN_SUM_TOKENS = {
    "inp": "__parrot_input_tokens_sum__",
    "outp": "__parrot_output_tokens_sum__",
    "cc": "__parrot_cache_creation_tokens_sum__",
    "cr": "__parrot_cache_read_tokens_sum__",
}


class _ExactIntSum:
    """SQLite aggregate that returns arbitrary-precision integers as text."""

    def __init__(self) -> None:
        self.total = 0

    def step(self, value: Any) -> None:
        self.total += int(value or 0)

    def finalize(self) -> str:
        # sqlite3 cannot marshal Python integers outside signed int64. Decimal
        # text preserves the exact total for the caller's subsequent int().
        return str(self.total)


def _cost_aggregate_rows(
    conn,
    sql_template: str,
    args,
    *,
    cost_ticks_expr: str,
) -> list[sqlite3.Row]:
    """Use native SUM normally; retry a query only after exact overflow.

    The fallback remains SQL-grouped and materializes only aggregate result rows.
    It is registered and executed only after SQLite reports signed-int64 overflow.
    """

    clamped = (
        f"CASE WHEN {cost_ticks_expr}>0 THEN {cost_ticks_expr} ELSE 0 END"
    )
    sql = sql_template.replace(_COST_TICKS_SUM_TOKEN, f"SUM({clamped})")
    try:
        return conn.execute(sql, args).fetchall()
    except sqlite3.OperationalError as exc:
        if "integer overflow" not in str(exc).casefold():
            raise
    conn.create_aggregate(_EXACT_COST_TICKS_SUM_FUNCTION, 1, _ExactIntSum)
    exact_sql = sql_template.replace(
        _COST_TICKS_SUM_TOKEN,
        f"{_EXACT_COST_TICKS_SUM_FUNCTION}({clamped})",
    )
    return conn.execute(exact_sql, args).fetchall()


def _token_aggregate_rows(
    conn: sqlite3.Connection,
    sql_template: str,
    args: tuple,
    *,
    expressions: dict[str, str],
) -> list[sqlite3.Row]:
    """Group token totals natively, retrying with exact text sums on overflow."""

    sql = sql_template
    for name, expression in expressions.items():
        sql = sql.replace(_TOKEN_SUM_TOKENS[name], f"SUM({expression})")
    try:
        return conn.execute(sql, args).fetchall()
    except sqlite3.OperationalError as exc:
        if "integer overflow" not in str(exc).casefold():
            raise
    conn.create_aggregate(_EXACT_INT_SUM_FUNCTION, 1, _ExactIntSum)
    exact_sql = sql_template
    for name, expression in expressions.items():
        exact_sql = exact_sql.replace(
            _TOKEN_SUM_TOKENS[name],
            f"{_EXACT_INT_SUM_FUNCTION}({expression})",
        )
    return conn.execute(exact_sql, args).fetchall()


def _summary_attempt_union_rows(
    conn: sqlite3.Connection,
    since_ts: float,
    family: str | None,
    until_ts: float | None = None,
) -> list[dict]:
    """Token, cost and legacy model-route groups from one attempt scan, unsplit.

    Model-route groups also carry their raw GROUP BY values (``raw_*``) so
    windows can be merged without folding NULL into the displayed ``'?'``.
    """
    if not _attempt_rows_exist(conn):
        return []
    until_sql, until_args = _until_sql(until_ts, "request_log.created_at")
    effective = _effective_attempt_exprs(conn, alias="a")
    protocol_expr = _attempt_protocol_expr(conn)
    materialized = "MATERIALIZED " if sqlite3.sqlite_version_info >= (3, 35, 0) else ""
    attempt_join = (
        "request_log CROSS JOIN upstream_attempt_usage a "
        "ON a.root_request_id=request_log.request_id"
        if _prefer_request_first_join(since_ts) else
        "upstream_attempt_usage a JOIN request_log "
        "ON request_log.request_id=a.root_request_id"
    )
    template = f"""WITH base AS {materialized}(
        SELECT a.channel_key AS attempt_channel,
               a.channel_type AS channel_type,
               request_log.final_channel_key AS final_channel,
               request_log.requested_model AS requested_model,
               request_log.api_key_name AS api_key_name,
               {protocol_expr} AS family_protocol,
               a.service_tier AS service_tier,
               a.cost_source AS cost_source,
               a.cost_ticks AS cost_ticks,
               ({effective['included']}) AS included,
               ({effective['usage_observed']}) AS usage_observed,
               a.call_request_id AS call_request_id,
               ({effective['input']}) AS input_tokens,
               ({effective['output']}) AS output_tokens,
               ({effective['cache_creation']}) AS cache_creation_tokens,
               ({effective['cache_read']}) AS cache_read_tokens
          FROM {attempt_join}
         WHERE request_log.created_at>=?{until_sql}{_attempt_family_where(conn, family)}
    )
    SELECT 0 AS aggregate_kind,
           attempt_channel AS channel_key,
           requested_model AS model_key,
           api_key_name AS apikey_key,
           family_protocol,
           {_TOKEN_SUM_TOKENS['inp']} AS inp,
           {_TOKEN_SUM_TOKENS['outp']} AS outp,
           {_TOKEN_SUM_TOKENS['cc']} AS cc,
           {_TOKEN_SUM_TOKENS['cr']} AS cr,
           SUM(CASE WHEN cache_creation_tokens>0 THEN 1 ELSE 0 END) AS cc_rows,
           SUM(CASE WHEN cache_read_tokens>0 THEN 1 ELSE 0 END) AS cr_rows,
           NULL AS service_tier, NULL AS cost_source,
           0 AS row_count, 0 AS cost_ticks,
           NULL AS map_model, NULL AS channel_type,
           NULL AS raw_model, NULL AS raw_channel, NULL AS raw_channel_type,
           NULL AS raw_protocol
      FROM base
     WHERE usage_observed=1 AND included=1
       AND COALESCE(call_request_id, '')<>''
     GROUP BY attempt_channel, requested_model, api_key_name, family_protocol
    UNION ALL
    SELECT 1,
           COALESCE(attempt_channel, final_channel, '?'),
           COALESCE(requested_model, '?'), COALESCE(api_key_name, '?'),
           family_protocol,
           0, 0, 0, 0, 0, 0,
           service_tier, cost_source, COUNT(*), {_COST_TICKS_SUM_TOKEN},
           NULL, NULL, NULL, NULL, NULL, NULL
      FROM base
     GROUP BY COALESCE(attempt_channel, final_channel, '?'),
              COALESCE(requested_model, '?'), COALESCE(api_key_name, '?'),
              family_protocol, service_tier, cost_source
    UNION ALL
    SELECT 2, COALESCE(attempt_channel, '?'), NULL, NULL,
           COALESCE(family_protocol, ''),
           0, 0, 0, 0, 0, 0, NULL, NULL, COUNT(*), 0,
           COALESCE(requested_model, '?'), COALESCE(channel_type, '?'),
           requested_model, attempt_channel, channel_type, family_protocol
      FROM base
     GROUP BY requested_model, attempt_channel, channel_type, family_protocol"""
    expressions = {
        "inp": "input_tokens", "outp": "output_tokens",
        "cc": "cache_creation_tokens", "cr": "cache_read_tokens",
    }
    clamped_cost = "CASE WHEN cost_ticks>0 THEN cost_ticks ELSE 0 END"
    sql = template.replace(_COST_TICKS_SUM_TOKEN, f"SUM({clamped_cost})")
    for name, expression in expressions.items():
        sql = sql.replace(_TOKEN_SUM_TOKENS[name], f"SUM({expression})")
    args = (since_ts, *until_args, *_family_params(family))
    try:
        rows = conn.execute(sql, args).fetchall()
    except sqlite3.OperationalError as exc:
        if "integer overflow" not in str(exc).casefold():
            raise
        conn.create_aggregate(_EXACT_INT_SUM_FUNCTION, 1, _ExactIntSum)
        exact_sql = template.replace(
            _COST_TICKS_SUM_TOKEN,
            f"{_EXACT_INT_SUM_FUNCTION}({clamped_cost})",
        )
        for name, expression in expressions.items():
            exact_sql = exact_sql.replace(
                _TOKEN_SUM_TOKENS[name],
                f"{_EXACT_INT_SUM_FUNCTION}({expression})",
            )
        rows = conn.execute(exact_sql, args).fetchall()
    return [dict(row) for row in rows]


def _split_summary_attempt_rows(
    rows: list[dict],
) -> tuple[list[dict], list[dict], list[dict]]:
    """Token groups, cost groups and legacy model-route groups of one union."""
    token_rows = [row for row in rows if int(row["aggregate_kind"] or 0) == 0]
    cost_rows = [row for row in rows if int(row["aggregate_kind"] or 0) == 1]
    mapping_rows = [
        {
            "model": row["map_model"] or "?", "ck": row["channel_key"] or "?",
            "ct": row["channel_type"] or "?",
            "proto": row["family_protocol"] or "", "cnt": int(row["row_count"] or 0),
        }
        for row in rows if int(row["aggregate_kind"] or 0) == 2
    ]
    return token_rows, cost_rows, mapping_rows


def _model_attempt_aggregate_rows(
    conn: sqlite3.Connection,
    since_ts: float,
    *,
    attempt_where: str,
    model_expr: str,
    where_args: tuple,
) -> tuple[list[sqlite3.Row], list[sqlite3.Row]]:
    """Build per-model token and cost groups from one filtered attempt scan."""
    if not _attempt_rows_exist(conn):
        return ([], [])
    effective = _effective_attempt_exprs(conn, alias="a")
    materialized = "MATERIALIZED " if sqlite3.sqlite_version_info >= (3, 35, 0) else ""
    template = f"""WITH base AS {materialized}(
        SELECT {model_expr} AS model,
               a.cost_source AS cost_source,
               a.cost_ticks AS cost_ticks,
               ({effective['included']}) AS included,
               ({effective['usage_observed']}) AS usage_observed,
               a.call_request_id AS call_request_id,
               ({effective['input']}) AS input_tokens,
               ({effective['output']}) AS output_tokens,
               ({effective['cache_creation']}) AS cache_creation_tokens,
               ({effective['cache_read']}) AS cache_read_tokens
          FROM upstream_attempt_usage a
          JOIN request_log ON request_log.request_id=a.root_request_id
         WHERE ({attempt_where}) AND request_log.created_at>=?
    )
    SELECT 0 AS aggregate_kind, model,
           {_TOKEN_SUM_TOKENS['inp']} AS inp,
           {_TOKEN_SUM_TOKENS['outp']} AS outp,
           {_TOKEN_SUM_TOKENS['cc']} AS cc,
           {_TOKEN_SUM_TOKENS['cr']} AS cr,
           NULL AS cost_source, 0 AS row_count, 0 AS cost_ticks
      FROM base
     WHERE usage_observed=1 AND included=1
       AND COALESCE(call_request_id, '')<>''
     GROUP BY model
    UNION ALL
    SELECT 1, model, 0, 0, 0, 0, cost_source, COUNT(*),
           {_COST_TICKS_SUM_TOKEN}
      FROM base
     GROUP BY model, cost_source"""
    expressions = {
        "inp": "input_tokens", "outp": "output_tokens",
        "cc": "cache_creation_tokens", "cr": "cache_read_tokens",
    }
    clamped_cost = "CASE WHEN cost_ticks>0 THEN cost_ticks ELSE 0 END"
    sql = template.replace(_COST_TICKS_SUM_TOKEN, f"SUM({clamped_cost})")
    for name, expression in expressions.items():
        sql = sql.replace(_TOKEN_SUM_TOKENS[name], f"SUM({expression})")
    args = where_args + (since_ts,)
    try:
        rows = conn.execute(sql, args).fetchall()
    except sqlite3.OperationalError as exc:
        if "integer overflow" not in str(exc).casefold():
            raise
        conn.create_aggregate(_EXACT_INT_SUM_FUNCTION, 1, _ExactIntSum)
        exact_sql = template.replace(
            _COST_TICKS_SUM_TOKEN,
            f"{_EXACT_INT_SUM_FUNCTION}({clamped_cost})",
        )
        for name, expression in expressions.items():
            exact_sql = exact_sql.replace(
                _TOKEN_SUM_TOKENS[name],
                f"{_EXACT_INT_SUM_FUNCTION}({expression})",
            )
        rows = conn.execute(exact_sql, args).fetchall()
    return (
        [row for row in rows if int(row["aggregate_kind"] or 0) == 0],
        [row for row in rows if int(row["aggregate_kind"] or 0) == 1],
    )


def _filtered_cost_facts(
    conn,
    since_ts: float,
    where: str,
    where_args: tuple,
    *,
    family: str | None = None,
    channel_request_first: bool = False,
    until_ts: float | None = None,
    fine: bool = False,
) -> dict[str, list[dict] | None]:
    """The grouped SQL behind _accumulate_filtered_costs (xAI rows are read live).

    ``fine`` estimate groups must go through _coarse_estimate_rows before use.
    """
    pricing_settings = model_pricing.settings()
    pricing_exprs = _request_pricing_exprs(conn)
    attempt_exclusion = _attempt_exclusion_sql(conn)
    fast_expr, fine_select, fine_group = _estimate_fast_columns(conn, pricing_exprs, fine)
    channel_where = where.strip() == "final_channel_key=?"
    # Unary + keeps the inner ledger lookup on its request-id index.
    channel_mark = "+" if channel_where and channel_request_first else ""
    until_sql, until_args = _until_sql(until_ts, "request_log.created_at")
    facts: dict[str, list[dict] | None] = {"attempt_costs": None, "missing": [], "estimates": []}

    if _attempt_rows_exist(conn):
        attempt_where = f"{channel_mark}a.channel_key=?" if channel_where else where
        attempt_join = (
            "request_log CROSS JOIN upstream_attempt_usage a "
            "ON a.root_request_id=request_log.request_id"
            if channel_mark else
            "upstream_attempt_usage a JOIN request_log "
            "ON request_log.request_id=a.root_request_id"
        )
        # Settlement rows already contain their immutable actual/estimated result;
        # aggregate the ledger in SQLite instead of materializing every attempt.
        rows = _cost_aggregate_rows(
            conn,
            f"""SELECT a.cost_source, COUNT(*) AS row_count,
                       {_COST_TICKS_SUM_TOKEN} AS cost_ticks
                  FROM {attempt_join}
                 WHERE ({attempt_where}) AND request_log.created_at >= ?{until_sql}
                 {_attempt_family_where(conn, family)}
                 GROUP BY a.cost_source""",
            where_args + (since_ts, *until_args, *_family_params(family)),
            cost_ticks_expr="a.cost_ticks",
        )
        facts["attempt_costs"] = [dict(row) for row in rows]
    missing_where = f"{channel_mark}r.channel_key=?" if channel_where else where
    retry_family_where = _attempt_family_where(
        conn, family, table="retry_chain", alias="r",
    )
    facts["missing"] = [dict(row) for row in _missing_dispatch_rows(
        conn,
        select_sql="COUNT(*) AS row_count",
        where_sql=(
            f"{missing_where} AND request_log.created_at>=?{until_sql}{retry_family_where}"
        ),
        args=where_args + (since_ts, *until_args, *_family_params(family)),
        # A channel window starts from request_log only when the window is the
        # smaller side, and then its channel predicate is unindexable: probing
        # that channel's entire retry history per request starved the sole TG
        # statistics scheduler on production-sized ledgers.
        request_first=(
            channel_request_first if channel_where
            else _prefer_request_first_join(since_ts)
        ),
    )]

    model_expr = "COALESCE(final_model, requested_model, '?')"
    channel_expr = "COALESCE(final_channel_key, '?')"
    prompt_expr = (
        "COALESCE(input_tokens, 0) + COALESCE(cache_creation_tokens, 0) "
        "+ COALESCE(cache_read_tokens, 0)"
    )
    standard_where = (
        f"({where}) AND created_at >= ?{_until_sql(until_ts)[0]}{_family_where_for_conn(conn, family)} "
        "AND status='success' "
        f"{attempt_exclusion}"
        "AND COALESCE(final_channel_key, '') NOT LIKE 'oauth:xai:%'"
    )
    standard_args = where_args + (since_ts, *until_args, *_family_params(family))
    pricing_pairs = _pricing_model_channel_rows(
        conn,
        model_expr=model_expr,
        channel_expr=channel_expr,
        where_sql=standard_where,
        where_args=standard_args,
    )
    long_case, long_args = _long_context_case_sql(
        conn,
        model_expr=model_expr,
        channel_expr=channel_expr,
        prompt_expr=prompt_expr,
        where_sql=standard_where,
        where_args=standard_args,
        pricing_settings=pricing_settings,
        pricing_pairs=pricing_pairs,
    )
    cache_ttl_case, cache_ttl_args = _cache_ttl_known_case_sql(
        conn,
        model_expr=model_expr,
        channel_expr=channel_expr,
        cache_creation_expr="COALESCE(cache_creation_tokens, 0)",
        where_sql=standard_where,
        where_args=standard_args,
        pricing_settings=pricing_settings,
        pricing_pairs=pricing_pairs,
    )
    rows = conn.execute(
        f"""SELECT
               {model_expr} AS pricing_model,
               {channel_expr} AS pricing_channel,
               {fast_expr} AS fast_mode,
               {long_case} AS long_context,
               {cache_ttl_case} AS cache_ttl_known,
               MIN({pricing_exprs['usage_known']}) AS usage_semantics_known,
               COUNT(*) AS row_count,
               SUM(input_tokens) AS input_tokens,
               SUM(output_tokens) AS output_tokens,
               SUM(cache_creation_tokens) AS cache_creation_tokens,
               SUM(cache_read_tokens) AS cache_read_tokens{fine_select}
             FROM request_log
             WHERE {standard_where}
             GROUP BY pricing_model, pricing_channel, fast_mode, long_context, cache_ttl_known,
                      {pricing_exprs['usage_known']}{fine_group}""",
        long_args + cache_ttl_args + standard_args,
    ).fetchall()
    facts["estimates"] = [dict(row) for row in rows]
    return facts


def _accumulate_filtered_costs(
    conn,
    since_ts: float,
    where: str,
    where_args: tuple,
    bucket: dict,
    *,
    family: str | None = None,
    channel_request_first: bool = False,
    facts: dict | None = None,
) -> None:
    """Accumulate cost for one hard-coded request_log filter into bucket.

    ``channel_request_first`` (see _channel_window_request_first) drives a
    channel window's ledger joins from the window's requests.  ``facts`` (see
    _filtered_cost_facts) replaces the grouped SQL; xAI rows are read live.
    """
    pricing_settings = model_pricing.settings()
    if not pricing_settings.enabled:
        return
    if facts is None:
        facts = _filtered_cost_facts(
            conn, since_ts, where, where_args,
            family=family, channel_request_first=channel_request_first,
        )
    pricing_exprs = _request_pricing_exprs(conn)
    attempt_exclusion = _attempt_exclusion_sql(conn)

    for row in facts["attempt_costs"] or ():
        count = int(row["row_count"] or 0)
        source = str(row["cost_source"] or "unpriced")
        if source == "actual":
            _add_cost(bucket, int(row["cost_ticks"] or 0), count, actual=True)
        elif source == "estimated":
            _add_cost(bucket, int(row["cost_ticks"] or 0), count, actual=False)
        else:
            _add_unpriced(bucket, count)
    if facts["missing"]:
        _add_unpriced(bucket, int(facts["missing"][0]["row_count"] or 0))
    for row in facts["estimates"]:
        _estimate_cost_into(
            bucket,
            row,
            row_count=int(row["row_count"] or 0),
            pricing_settings=pricing_settings,
        )

    tables = _existing_tables(conn)
    if "request_detail" in tables:
        detail_join = "LEFT JOIN request_detail USING (request_id)"
        response_expr = f"substr(request_detail.response_body, -{_XAI_COST_BODY_TAIL_CHARS})"
    else:
        detail_join = ""
        response_expr = "NULL"
    rows = conn.execute(
        f"""SELECT
               request_log.status AS status,
               COALESCE(request_log.final_model, request_log.requested_model, '?') AS pricing_model,
               COALESCE(request_log.final_channel_key, '?') AS pricing_channel,
               COALESCE({pricing_exprs['fast_mode']}, 0) AS fast_mode,
               request_log.input_tokens AS input_tokens,
               request_log.output_tokens AS output_tokens,
               request_log.cache_creation_tokens AS cache_creation_tokens,
               request_log.cache_read_tokens AS cache_read_tokens,
               {pricing_exprs['usage_known']} AS usage_semantics_known,
               {response_expr} AS response_body
             FROM request_log
             {detail_join}
             WHERE ({where}) AND request_log.created_at >= ?{_family_where_for_conn(conn, family)}
               AND request_log.status IN ('success','error','cancelled')
               {attempt_exclusion}
               AND COALESCE(request_log.final_channel_key, '') LIKE 'oauth:xai:%'""",
        where_args + (since_ts, *_family_params(family)),
    )
    for row in rows:
        normalized = model_pricing.normalize_response_billing(row["response_body"])
        actual_ticks = normalized.actual_cost_ticks
        if actual_ticks is not None:
            _add_cost(bucket, actual_ticks, 1, actual=True)
        elif normalized.usage_invalid:
            _add_unpriced(bucket, 1)
        elif row["status"] == "success":
            _estimate_cost_into(
                bucket,
                row,
                row_count=1,
                pricing_settings=pricing_settings,
            )
        elif row["response_body"]:
            _add_unpriced(bucket, 1)


def _accumulate_grouped_costs(
    conn,
    since_ts: float,
    where: str,
    where_args: tuple,
    group_expr: str,
    attempt_group_expr: str,
    missing_group_expr: str,
    buckets: dict[str, dict],
    *,
    missing_request_first: bool | None = None,
    attempt_cost_rows: list[sqlite3.Row] | None = None,
) -> None:
    """Accumulate costs by one trusted SQL grouping expression."""
    pricing_settings = model_pricing.settings()
    if not pricing_settings.enabled:
        return

    channel_attempts = where.strip() == "final_channel_key=?"
    if _attempt_rows_exist(conn):
        if attempt_cost_rows is None:
            attempt_where = "a.channel_key=?" if channel_attempts else where
            rows = _cost_aggregate_rows(
                conn,
                f"""SELECT {attempt_group_expr} AS grp_key, a.cost_source,
                           COUNT(*) AS row_count,
                           {_COST_TICKS_SUM_TOKEN} AS cost_ticks
                      FROM upstream_attempt_usage a
                      JOIN request_log ON request_log.request_id=a.root_request_id
                     WHERE ({attempt_where}) AND request_log.created_at >= ?
                     GROUP BY grp_key, a.cost_source""",
                where_args + (since_ts,),
                cost_ticks_expr="a.cost_ticks",
            )
        else:
            rows = attempt_cost_rows
        for row in rows:
            key = (
                row["grp_key"] if "grp_key" in row.keys() else row["model"]
            ) or "?"
            bucket = buckets.setdefault(key, _new_token_stats_agg())
            count = int(row["row_count"] or 0)
            source = str(row["cost_source"] or "unpriced")
            if source == "actual":
                _add_cost(bucket, int(row["cost_ticks"] or 0), count, actual=True)
            elif source == "estimated":
                _add_cost(bucket, int(row["cost_ticks"] or 0), count, actual=False)
            else:
                _add_unpriced(bucket, count)

    pricing_exprs = _request_pricing_exprs(conn)
    attempt_exclusion = _attempt_exclusion_sql(conn)
    missing_where = "r.channel_key=?" if channel_attempts else where
    missing_rows = _missing_dispatch_rows(
        conn,
        select_sql=f"{missing_group_expr} AS grp_key, COUNT(*) AS row_count",
        where_sql=f"{missing_where} AND request_log.created_at>=?",
        args=where_args + (since_ts,),
        group_by_sql=missing_group_expr,
        request_first=(
            (_prefer_request_first_join(since_ts) and not channel_attempts)
            if missing_request_first is None
            else missing_request_first
        ),
    )
    for row in missing_rows:
        key = row["grp_key"] or "?"
        _add_unpriced(
            buckets.setdefault(key, _new_token_stats_agg()),
            int(row["row_count"] or 0),
        )
    model_expr = "COALESCE(final_model, requested_model, '?')"
    channel_expr = "COALESCE(final_channel_key, '?')"
    prompt_expr = (
        "COALESCE(input_tokens, 0) + COALESCE(cache_creation_tokens, 0) "
        "+ COALESCE(cache_read_tokens, 0)"
    )
    standard_where = (
        f"({where}) AND created_at >= ? AND status='success' "
        f"{attempt_exclusion}"
        "AND COALESCE(final_channel_key, '') NOT LIKE 'oauth:xai:%'"
    )
    standard_args = where_args + (since_ts,)
    pricing_pairs = _pricing_model_channel_rows(
        conn,
        model_expr=model_expr,
        channel_expr=channel_expr,
        where_sql=standard_where,
        where_args=standard_args,
    )
    long_case, long_args = _long_context_case_sql(
        conn,
        model_expr=model_expr,
        channel_expr=channel_expr,
        prompt_expr=prompt_expr,
        where_sql=standard_where,
        where_args=standard_args,
        pricing_settings=pricing_settings,
        pricing_pairs=pricing_pairs,
    )
    cache_ttl_case, cache_ttl_args = _cache_ttl_known_case_sql(
        conn,
        model_expr=model_expr,
        channel_expr=channel_expr,
        cache_creation_expr="COALESCE(cache_creation_tokens, 0)",
        where_sql=standard_where,
        where_args=standard_args,
        pricing_settings=pricing_settings,
        pricing_pairs=pricing_pairs,
    )
    rows = conn.execute(
        f"""SELECT
               {group_expr} AS grp_key,
               {model_expr} AS pricing_model,
               {channel_expr} AS pricing_channel,
               COALESCE({pricing_exprs['fast_mode']}, 0) AS fast_mode,
               {long_case} AS long_context,
               {cache_ttl_case} AS cache_ttl_known,
               MIN({pricing_exprs['usage_known']}) AS usage_semantics_known,
               COUNT(*) AS row_count,
               SUM(input_tokens) AS input_tokens,
               SUM(output_tokens) AS output_tokens,
               SUM(cache_creation_tokens) AS cache_creation_tokens,
               SUM(cache_read_tokens) AS cache_read_tokens
             FROM request_log
             WHERE {standard_where}
             GROUP BY grp_key, pricing_model, pricing_channel, fast_mode, long_context,
                      cache_ttl_known,
                      {pricing_exprs['usage_known']}""",
        long_args + cache_ttl_args + standard_args,
    ).fetchall()
    for row in rows:
        key = row["grp_key"] or "?"
        bucket = buckets.setdefault(key, _new_token_stats_agg())
        _estimate_cost_into(
            bucket,
            row,
            row_count=int(row["row_count"] or 0),
            pricing_settings=pricing_settings,
        )

    tables = _existing_tables(conn)
    if "request_detail" in tables:
        detail_join = "LEFT JOIN request_detail USING (request_id)"
        response_expr = f"substr(request_detail.response_body, -{_XAI_COST_BODY_TAIL_CHARS})"
    else:
        detail_join = ""
        response_expr = "NULL"
    rows = conn.execute(
        f"""SELECT
               request_log.status AS status,
               {group_expr} AS grp_key,
               COALESCE(request_log.final_model, request_log.requested_model, '?') AS pricing_model,
               COALESCE(request_log.final_channel_key, '?') AS pricing_channel,
               COALESCE({pricing_exprs['fast_mode']}, 0) AS fast_mode,
               request_log.input_tokens AS input_tokens,
               request_log.output_tokens AS output_tokens,
               request_log.cache_creation_tokens AS cache_creation_tokens,
               request_log.cache_read_tokens AS cache_read_tokens,
               {pricing_exprs['usage_known']} AS usage_semantics_known,
               {response_expr} AS response_body
             FROM request_log
             {detail_join}
             WHERE ({where}) AND request_log.created_at >= ?
               AND request_log.status IN ('success','error','cancelled')
               {attempt_exclusion}
               AND COALESCE(request_log.final_channel_key, '') LIKE 'oauth:xai:%'""",
        where_args + (since_ts,),
    )
    for row in rows:
        key = row["grp_key"] or "?"
        bucket = buckets.setdefault(key, _new_token_stats_agg())
        normalized = model_pricing.normalize_response_billing(row["response_body"])
        actual_ticks = normalized.actual_cost_ticks
        if actual_ticks is not None:
            _add_cost(bucket, actual_ticks, 1, actual=True)
        elif normalized.usage_invalid:
            _add_unpriced(bucket, 1)
        elif row["status"] == "success":
            _estimate_cost_into(
                bucket,
                row,
                row_count=1,
                pricing_settings=pricing_settings,
            )
        elif row["response_body"]:
            _add_unpriced(bucket, 1)


def _attempt_cost_for_request(request_id: str, created_at: Any = None) -> dict | None:
    if not request_id or _log_dir is None:
        return None
    conn = None
    close = False
    try:
        if created_at is not None:
            month = datetime.fromtimestamp(float(created_at), _BJT).strftime("%Y-%m")
            conn = _get_conn_for_month(month)
            close = conn is not None
        if conn is None:
            conn = _get_conn()
        rows = (
            conn.execute(
                """SELECT * FROM upstream_attempt_usage
                   WHERE root_request_id=? ORDER BY id""",
                (request_id,),
            ).fetchall()
            if _attempt_table_ready(conn) else []
        )
        missing = _missing_dispatch_rows(
            conn,
            select_sql="r.id",
            where_sql=f"{_retry_root_expr('r')}=?",
            args=(request_id,),
        )
        if not rows and not missing:
            return None
        out = _new_cost_agg()
        for item in rows:
            _add_attempt_cost_row(out, item)
        _add_unpriced(out, len(missing))
        return out
    except (sqlite3.Error, ValueError, TypeError, HistoricalLogError):
        # A lookup failure must not fall through to a plausible single-request
        # legacy estimate: the inaccessible DB may contain several billable
        # attempts. Preserve uncertainty explicitly.
        out = _new_cost_agg()
        _add_unpriced(out, 1)
        return out
    finally:
        if close and conn is not None:
            conn.close()


def _legacy_cost_for_log(row: dict | None) -> dict:
    """Backward-compatible request-row pricing when no attempt facts exist."""
    out = _new_cost_agg()
    if not isinstance(row, dict):
        return out
    pricing_settings = model_pricing.settings()
    if not pricing_settings.enabled:
        return out

    channel_key = str(row.get("final_channel_key") or "")
    if channel_key.lower().startswith("oauth:xai:"):
        normalized = model_pricing.normalize_response_billing(row.get("response_body"))
        actual_ticks = normalized.actual_cost_ticks
        if actual_ticks is not None:
            _add_cost(out, actual_ticks, 1, actual=True)
            return out
        if normalized.usage_invalid:
            _add_unpriced(out, 1)
            return out
        if row.get("status") != "success" and row.get("response_body"):
            _add_unpriced(out, 1)
            return out
    if row.get("status") != "success":
        return out
    if row.get("usage_observed") is not None and not bool(row.get("usage_observed")):
        _add_unpriced(out, 1)
        return out
    if row.get("usage_observed") is None and not any(
        int(row.get(name) or 0)
        for name in (
            "input_tokens", "output_tokens",
            "cache_creation_tokens", "cache_read_tokens",
        )
    ):
        _add_unpriced(out, 1)
        return out
    if (row.get("cache_read_tokens") or 0) > 0 and not row.get("upstream_protocol"):
        _add_unpriced(out, 1)
        return out
    binding = model_metadata.resolve_binding(
        str(row.get("requested_model") or row.get("final_model") or "?"),
        scope_key=channel_key,
        outbound_model=str(row.get("final_model") or ""),
    )
    priority = model_pricing.priority_from_service_tier(
        row.get("actual_service_tier")
    )
    if priority is None:
        _add_unpriced(out, 1)
        return out
    estimate = model_pricing.estimate_cost(
        binding.target if binding is not None else "",
        input_tokens=row.get("input_tokens") or 0,
        output_tokens=row.get("output_tokens") or 0,
        cache_creation_tokens=row.get("cache_creation_tokens") or 0,
        cache_read_tokens=row.get("cache_read_tokens") or 0,
        priority=priority,
        pricing_settings=pricing_settings,
    )
    if estimate is None:
        _add_unpriced(out, 1)
    else:
        _add_cost(out, estimate.total_ticks, 1, actual=False)
    return out


def cost_for_log(row: dict | None) -> dict:
    """Return aggregate cost for every real upstream attempt of one request."""

    if not isinstance(row, dict):
        return _new_cost_agg()
    attempt_cost = _attempt_cost_for_request(
        str(row.get("request_id") or ""), row.get("created_at")
    )
    return attempt_cost if attempt_cost is not None else _legacy_cost_for_log(row)


def _batch_attempt_costs(
    conn: sqlite3.Connection,
    request_ids: list[str],
) -> dict[str, dict]:
    """Read immutable and missing-settlement costs for one page in two queries."""

    if not request_ids:
        return {}
    placeholders = ",".join("?" for _ in request_ids)
    costs: dict[str, dict] = {}
    if _attempt_table_ready(conn):
        rows = _cost_aggregate_rows(
            conn,
            f"""SELECT root_request_id, cost_source, COUNT(*) AS row_count,
                       {_COST_TICKS_SUM_TOKEN} AS cost_ticks
                  FROM upstream_attempt_usage
                 WHERE root_request_id IN ({placeholders})
                 GROUP BY root_request_id, cost_source""",
            request_ids,
            cost_ticks_expr="cost_ticks",
        )
        for row in rows:
            request_id = str(row["root_request_id"] or "")
            bucket = costs.setdefault(request_id, _new_cost_agg())
            count = int(row["row_count"] or 0)
            source = str(row["cost_source"] or "unpriced")
            if source == "actual":
                _add_cost(bucket, int(row["cost_ticks"] or 0), count, actual=True)
            elif source == "estimated":
                _add_cost(bucket, int(row["cost_ticks"] or 0), count, actual=False)
            else:
                _add_unpriced(bucket, count)

    if _retry_dispatch_ready(conn):
        root = _retry_root_expr("r")
        ledger_join = (
            "LEFT JOIN upstream_attempt_usage a ON a.retry_attempt_id=r.id"
            if _attempt_table_ready(conn) else ""
        )
        missing = "AND a.id IS NULL" if _attempt_table_ready(conn) else ""
        rows = conn.execute(
            f"""SELECT {root} AS root_request_id, COUNT(*) AS row_count
                  FROM retry_chain r
                 {ledger_join}
                 WHERE r.dispatched_at IS NOT NULL {missing}
                   AND {root} IN ({placeholders})
                 GROUP BY {root}""",
            request_ids,
        ).fetchall()
        for row in rows:
            request_id = str(row["root_request_id"] or "")
            _add_unpriced(
                costs.setdefault(request_id, _new_cost_agg()),
                int(row["row_count"] or 0),
            )
    return costs


def costs_for_logs(rows: list[dict]) -> dict[str, dict]:
    """Batch the exact ``cost_for_log`` semantics by concrete monthly DB."""

    valid_rows = [row for row in rows if isinstance(row, dict)]
    if not valid_rows:
        return {}
    if _log_dir is None:
        return {
            str(row.get("request_id") or ""): _legacy_cost_for_log(row)
            for row in valid_rows
        }

    grouped: dict[str | None, list[dict]] = {}
    failed: set[str] = set()
    for row in valid_rows:
        request_id = str(row.get("request_id") or "")
        if not request_id:
            continue
        created_at = row.get("created_at")
        try:
            month = (
                datetime.fromtimestamp(float(created_at), _BJT).strftime("%Y-%m")
                if created_at is not None else None
            )
        except (TypeError, ValueError, OverflowError, OSError):
            failed.add(request_id)
            continue
        grouped.setdefault(month, []).append(row)

    facts: dict[str, dict] = {}
    _current_path, current_month = _current_db_path()
    for month, month_rows in grouped.items():
        conn: sqlite3.Connection | None = None
        close = False
        ids = list(dict.fromkeys(str(row.get("request_id") or "") for row in month_rows))
        try:
            if month is not None and month != current_month:
                conn = _get_conn_for_month(month)
                close = conn is not None
            if conn is None:
                conn = _get_conn()
            facts.update(_batch_attempt_costs(conn, ids))
        except (sqlite3.Error, ValueError, TypeError, HistoricalLogError):
            failed.update(ids)
        finally:
            if close and conn is not None:
                conn.close()

    result: dict[str, dict] = {}
    for row in valid_rows:
        request_id = str(row.get("request_id") or "")
        if request_id in failed:
            value = _new_cost_agg()
            _add_unpriced(value, 1)
        elif request_id in facts:
            value = facts[request_id]
        else:
            value = _legacy_cost_for_log(row)
        result[request_id] = value
    return result


_LIFETIME_FIELDS = (
    "total", "success_count", "error_count",
    "input_tokens", "output_tokens", "cache_creation", "cache_read",
    "cost_ticks", "actual_cost_ticks", "estimated_cost_ticks",
    "actual_costed_success", "estimated_costed_success",
    "costed_success", "unpriced_success",
)
_lifetime_cache_lock = threading.Lock()
_lifetime_sealed_cache: dict[str, tuple[tuple[Any, ...], str, dict]] = {}


def _empty_lifetime_stats() -> dict:
    out = {
        "total": 0, "success_count": 0, "error_count": 0,
        "input_tokens": 0, "output_tokens": 0,
        "cache_creation": 0, "cache_read": 0,
    }
    out.update(_new_cost_agg())
    return out


def _merge_lifetime_stats(target: dict, delta: dict) -> None:
    for field in _LIFETIME_FIELDS:
        target[field] = int(target.get(field) or 0) + int(delta.get(field) or 0)


def _lifetime_pricing_signature() -> str:
    """Cover mutable pricing/binding inputs without volatile OAuth quota state."""

    cfg = config.get()
    pricing_settings = model_pricing.settings(cfg)
    if pricing_settings.enabled:
        # Normal startup already initializes this local-only catalog.  Ensure a
        # direct/test caller cannot cache the first month under the transient
        # "none" revision immediately before estimate_cost initializes it.
        ensure_catalog = getattr(model_pricing, "_ensure_catalog", None)
        if callable(ensure_catalog):
            ensure_catalog()
    accounts = []
    for account in cfg.get("oauthAccounts") or []:
        if not isinstance(account, dict):
            continue
        account_catalog = account.get("account_model_catalog") or {}
        cursor_catalog = account.get("cursor_model_catalog") or {}
        accounts.append({
            "provider": account.get("provider") or account.get("type"),
            "email": account.get("email"),
            "workspace_id": account.get("workspace_id"),
            "chatgpt_account_id": account.get("chatgpt_account_id"),
            "subject": account.get("subject") or account.get("sub"),
            "project_id": account.get("project_id") or account.get("projectId"),
            "models": account.get("models"),
            "account_models": (
                account_catalog.get("models")
                if isinstance(account_catalog, dict) else None
            ),
            "cursor_models": (
                cursor_catalog.get("models")
                if isinstance(cursor_catalog, dict) else None
            ),
        })
    payload = {
        "pricing": cfg.get("pricing"),
        "modelBindings": cfg.get("modelBindings"),
        "modelMetadata": cfg.get("modelMetadata"),
        "oauthModelCatalogs": accounts,
        "catalogRevision": getattr(model_pricing, "_catalog_revision", "none"),
    }
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _file_stat_signature(path: str) -> tuple[Any, ...] | None:
    try:
        stat = os.stat(path, follow_symlinks=False)
    except FileNotFoundError:
        return None
    # Some filesystems expose timestamps too coarsely for two commits in one
    # clock tick. SQLite's fixed header carries its durable change counter; a
    # WAL commit changes the file tail. Hashing only these bounded regions adds
    # proof of change without scanning a potentially huge historical database.
    try:
        with open(path, "rb") as handle:
            head = handle.read(128)
            if stat.st_size > 256:
                handle.seek(max(0, stat.st_size - 128))
            tail = handle.read(128)
        edge_digest = hashlib.sha256(head + tail).digest()
    except OSError:
        edge_digest = None
    return (
        int(stat.st_dev), int(stat.st_ino), int(stat.st_size),
        int(stat.st_mtime_ns), int(stat.st_ctime_ns), edge_digest,
    )


def _sealed_month_signature(path: str, conn: sqlite3.Connection) -> tuple[Any, ...]:
    """Identity for late writes, WAL settlements, replacements and schema edits."""

    schema = int(conn.execute("PRAGMA schema_version").fetchone()[0] or 0)
    user = int(conn.execute("PRAGMA user_version").fetchone()[0] or 0)
    return (
        str(Path(path).resolve()),
        _file_stat_signature(path),
        _file_stat_signature(path + "-wal"),
        schema,
        user,
    )


def _sealed_read_signature(path: str, conn: sqlite3.Connection) -> tuple[Any, ...]:
    signature = list(_sealed_month_signature(path, conn))
    wal = signature[2]
    if wal is not None:
        # SQLite may chmod the WAL even on a read-only open. Its ctime alone
        # does not signal a commit; keep inode/size/mtime and the content digest.
        # A missing or empty WAL has no frames and describes the same DB state.
        signature[2] = None if wal[2] == 0 else wal[:4] + wal[5:]
    return tuple(signature)



def _aggregate_lifetime_month(conn: sqlite3.Connection) -> dict:
    """Aggregate one SQLite snapshot; attempt costs stay SQL-grouped."""
    return _apply_lifetime_facts(conn, _lifetime_window_facts(conn))


def _lifetime_month_facts(
    conn: sqlite3.Connection, since_ts: float = 0.0, until_ts: float | None = None,
) -> dict:
    """Additive lifetime facts of one month file's ``[since, until)`` (xAI rows read live)."""
    request_cols = _table_columns(conn, "request_log")
    cost_schema_ready = {
        "requested_model", "final_model", "input_tokens", "output_tokens",
        "cache_creation_tokens", "cache_read_tokens",
    }.issubset(request_cols)
    window, window_args = "", ()
    if since_ts or until_ts is not None:
        until_sql, until_args = _until_sql(until_ts)
        window, window_args = f" WHERE created_at >= ?{until_sql}", (since_ts, *until_args)
    row = conn.execute(
        f"""SELECT
             COUNT(*) AS total,
             SUM(CASE WHEN status='success' THEN 1 ELSE 0 END) AS succ,
             SUM(CASE WHEN status='error' THEN 1 ELSE 0 END) AS err,
             SUM(input_tokens) AS inp,
             SUM(output_tokens) AS outp,
             SUM(cache_creation_tokens) AS cc,
             SUM(cache_read_tokens) AS cr
           FROM request_log{window}""",
        window_args,
    ).fetchone()
    facts: dict[str, Any] = {
        "overall": dict(row) if row else None,
        "cost_schema_ready": cost_schema_ready,
        "delta": None,
        "costs": None,
    }
    if cost_schema_ready:
        facts["delta"] = _attempt_token_delta_for_filter(conn, "1=1", (), since_ts, until_ts=until_ts)
        if model_pricing.settings().enabled:
            facts["costs"] = _filtered_cost_facts(
                conn, since_ts, "1=1", (), until_ts=until_ts, fine=True,
            )
    return facts


def _merge_lifetime_facts(parts: list[dict]) -> dict:
    overall = None
    for part in parts:
        row = part["overall"]
        if row is None:
            continue
        overall = dict(row) if overall is None else {
            key: _sql_sum(overall[key], row[key]) for key in overall
        }
    deltas = [part["delta"] for part in parts]
    costs = [part["costs"] for part in parts]
    merged_costs = None
    if all(value is not None for value in costs):
        attempt_costs = [value["attempt_costs"] for value in costs]
        missing = [row for value in costs for row in value["missing"]]
        merged_costs = {
            "attempt_costs": None if any(value is None for value in attempt_costs) else _merge_grouped_rows(
                (row for rows in attempt_costs for row in rows), ("cost_source",), ("row_count", "cost_ticks"),
            ),
            # One ungrouped COUNT(*) row per window whenever the retry ledger exists.
            "missing": [{"row_count": sum(int(row["row_count"] or 0) for row in missing)}] if missing else [],
            "estimates": _merge_grouped_rows(
                (row for value in costs for row in value["estimates"]),
                (*_LIFETIME_ESTIMATE_KEYS, "fast_mode"),
                ("row_count", "input_tokens", "output_tokens", "cache_creation_tokens", "cache_read_tokens"),
            ),
        }
    return {
        "overall": overall,
        "cost_schema_ready": parts[0]["cost_schema_ready"],
        "delta": None if any(value is None for value in deltas) else tuple(
            sum(values) for values in zip(*deltas)
        ),
        "costs": merged_costs,
    }


def _apply_lifetime_facts(conn: sqlite3.Connection, facts: dict) -> dict:
    out = _empty_lifetime_stats()
    row = facts["overall"]
    if row:
        out["total"] = int(row["total"] or 0)
        out["success_count"] = int(row["succ"] or 0)
        out["error_count"] = int(row["err"] or 0)
        out["input_tokens"] = int(row["inp"] or 0)
        out["output_tokens"] = int(row["outp"] or 0)
        out["cache_creation"] = int(row["cc"] or 0)
        out["cache_read"] = int(row["cr"] or 0)
    if facts["cost_schema_ready"]:
        delta = facts["delta"]
        out["input_tokens"] += delta[0]
        out["output_tokens"] += delta[1]
        out["cache_creation"] += delta[2]
        out["cache_read"] += delta[3]
        costs = facts["costs"]
        if costs is not None:
            estimates = _coarse_estimate_rows(costs["estimates"], _LIFETIME_ESTIMATE_KEYS)
            if estimates is None:
                estimates = _filtered_cost_facts(conn, 0, "1=1", ())["estimates"]
            costs = {**costs, "estimates": estimates}
        _accumulate_filtered_costs(conn, 0, "1=1", (), out, facts=costs)
    elif model_pricing.settings().enabled:
        _add_unpriced(out, int(row["succ"] or 0) if row else 0)
    return out


def _sealed_lifetime_month(path: str, pricing_signature: str) -> dict:
    file_before_open = _file_stat_signature(path)
    conn = _open_readonly(path)
    try:
        before = _sealed_read_signature(path, conn)
        stable_open = file_before_open == before[1] and before[1] is not None
        cached = _lifetime_sealed_cache.get(path)
        if stable_open and cached is not None and cached[0] == before and cached[1] == pricing_signature:
            return dict(cached[2])
        value = _aggregate_lifetime_month(conn)
        after = _sealed_read_signature(path, conn)
        # Cache only a provably stable snapshot. A concurrent late settlement is
        # returned as SQLite observed it but forces the next call to recompute.
        if (
            stable_open and before == after
            and pricing_signature == _lifetime_pricing_signature()
        ):
            _lifetime_sealed_cache[path] = (after, pricing_signature, dict(value))
        else:
            _lifetime_sealed_cache.pop(path, None)
        return value
    finally:
        conn.close()


def _reset_lifetime_cache_for_tests() -> None:
    with _lifetime_cache_lock:
        _lifetime_sealed_cache.clear()


def stats_lifetime() -> dict:
    """Aggregate lifetime totals, caching only unchanged non-current DB files.

    The lock is the shared TG/Management single-flight.  The current Beijing
    month is deliberately aggregated on every call and therefore never becomes
    stale through this cache.
    """

    out = _empty_lifetime_stats()
    if _log_dir is None or not os.path.isdir(_log_dir):
        return out
    with _lifetime_cache_lock:
        current_path, _ = _current_db_path()
        pricing_signature = _lifetime_pricing_signature()
        sealed_paths: set[str] = set()
        for name in sorted(os.listdir(_log_dir)):
            if not name.endswith(".db"):
                continue
            path = os.path.join(_log_dir, name)
            try:
                if path == current_path:
                    value = _aggregate_lifetime_month(_get_conn())
                else:
                    sealed_paths.add(path)
                    value = _sealed_lifetime_month(path, pricing_signature)
                _merge_lifetime_stats(out, value)
            except Exception as exc:
                raise HistoricalLogError(f"stats_lifetime failed for {name}: {exc}") from exc
        for path in set(_lifetime_sealed_cache) - sealed_paths:
            _lifetime_sealed_cache.pop(path, None)
    return out


def tokens_for_channel(channel_key: str, since_ts: float) -> dict:
    """跨月聚合某 channel_key 在 since_ts 之后的统计（含 TPS）。

    返回字段：
      - total / success_count / error_count          次数
      - input / output / cache_creation / cache_read tokens
      - avg_tps / max_tps / min_tps                  生成速度（可能为 None）
    """
    return _aggregate_by_filter(
        "final_channel_key=?", (channel_key,), since_ts,
    )


def tokens_for_apikey(api_key_name: str, since_ts: float) -> dict:
    """跨月聚合某 API Key 在 since_ts 之后的统计（字段同 tokens_for_channel）。"""
    return _aggregate_by_filter(
        "api_key_name=?", (api_key_name,), since_ts,
    )


def _extract_xai_response_from_response_body(body: str | None) -> dict | None:
    """从 xAI/Grok response body 中提取最终 response 对象。

    xAI OAuth channel 在 Parrot 内按 upstream_stream_only 处理，即使下游非流式，
    request_detail.response_body 里也常保存为 SSE event stream；最终 usage/cost 与
    实际 service_tier 位于 `response.completed` 的 `response` 对象。这里同时兼容
    普通 JSON 响应。
    """
    if not body:
        return None

    def _response_from_obj(obj: Any) -> dict | None:
        if not isinstance(obj, dict):
            return None
        resp = obj.get("response")
        if isinstance(resp, dict):
            return resp
        if isinstance(obj.get("usage"), dict) or obj.get("service_tier") is not None:
            return obj
        return None

    text = str(body).strip()
    if not text:
        return None
    try:
        obj = json.loads(text)
        resp = _response_from_obj(obj)
        if resp:
            return resp
    except Exception:
        pass

    latest: dict | None = None
    for line in text.splitlines():
        if not line.startswith("data:"):
            continue
        data = line[5:].strip()
        if not data or data == "[DONE]":
            continue
        try:
            obj = json.loads(data)
        except Exception:
            continue
        resp = _response_from_obj(obj)
        if resp:
            latest = resp
    return latest


def xai_cost_for_channel(channel_key: str, since_ts: float = 0) -> dict:
    """聚合某 xAI/Grok OAuth channel 的 Parrot 本地调用金额与 tokens。

    金额来自 xAI 响应 usage.cost_in_usd_ticks，换算：USD=ticks/1e10。
    tokens 仍以 request_log 已归一化字段为准（input 不含 cache_read，UI 再合计）。
    """
    out: dict[str, Any] = {
        "total": 0, "success_count": 0, "error_count": 0,
        "input": 0, "output": 0, "cache_creation": 0, "cache_read": 0,
        "cost_rows": 0,
        "service_tier_counts": {},
        "tps_num_tokens": 0, "tps_denom_ms": 0,
        "max_tps": None, "min_tps": None,
    }
    out.update(_new_cost_agg())
    if _log_dir is None or not os.path.isdir(_log_dir):
        tps = _finalize_tps(out)
        out.update(tps)
        out["cost_usd"] = 0.0
        return out

    include_cost = model_pricing.settings().enabled
    for conn, close_fn in _iter_month_conns_all(since_ts):
        try:
            attempt_table_ready = _attempt_table_ready(conn)
            pricing_exprs = _request_pricing_exprs(conn, alias="l")
            has_ledger_expr = (
                "EXISTS (SELECT 1 FROM upstream_attempt_usage a "
                "WHERE a.root_request_id=l.request_id)"
                if attempt_table_ready else "0"
            )
            fact_checks: list[str] = []
            if attempt_table_ready:
                fact_checks.append(has_ledger_expr)
            if _retry_dispatch_ready(conn):
                fact_checks.append(
                    "EXISTS (SELECT 1 FROM retry_chain rd "
                    f"WHERE rd.dispatched_at IS NOT NULL AND {_retry_root_expr('rd')}=l.request_id)"
                )
            has_billing_fact_expr = " OR ".join(fact_checks) if fact_checks else "0"
            has_detail = "request_detail" in _existing_tables(conn)
            response_expr = (
                f"substr(d.response_body, -{_XAI_COST_BODY_TAIL_CHARS})"
                if include_cost and has_detail
                else "NULL"
            )
            detail_join = (
                "LEFT JOIN request_detail d USING(request_id)"
                if include_cost and has_detail else ""
            )
            rows = conn.execute(
                f"""SELECT
                     l.status,
                     l.is_stream,
                     l.first_token_time_ms,
                     l.total_time_ms,
                     l.input_tokens, l.output_tokens,
                     l.cache_creation_tokens, l.cache_read_tokens,
                     COALESCE(l.final_model, l.requested_model, '?') AS pricing_model,
                     COALESCE(l.final_channel_key, '?') AS pricing_channel,
                     COALESCE({pricing_exprs['fast_mode']}, 0) AS fast_mode,
                     {pricing_exprs['usage_known']} AS usage_semantics_known,
                     {has_ledger_expr} AS has_attempt_usage,
                     {has_billing_fact_expr} AS has_billing_fact,
                     {response_expr} AS response_body
                   FROM request_log l
                   {detail_join}
                   WHERE l.final_channel_key=? AND l.created_at >= ?""",
                (channel_key, since_ts),
            )
            for r in rows:
                out["total"] += 1
                if r["status"] == "success":
                    out["success_count"] += 1
                elif r["status"] == "error":
                    out["error_count"] += 1
                if not bool(r["has_attempt_usage"]):
                    out["input"] += int(r["input_tokens"] or 0)
                    out["output"] += int(r["output_tokens"] or 0)
                    out["cache_creation"] += int(r["cache_creation_tokens"] or 0)
                    out["cache_read"] += int(r["cache_read_tokens"] or 0)
                output_tokens = int(r["output_tokens"] or 0)
                total_ms = int(r["total_time_ms"] or 0)
                first_ms = r["first_token_time_ms"]
                denom_ms = 0
                if r["status"] == "success" and output_tokens > 0:
                    if int(r["is_stream"] or 0) == 1 and first_ms is not None and total_ms > int(first_ms or 0):
                        denom_ms = total_ms - int(first_ms or 0)
                    elif int(r["is_stream"] or 0) == 0 and total_ms > 0:
                        denom_ms = total_ms
                if denom_ms > 0:
                    out["tps_num_tokens"] += output_tokens
                    out["tps_denom_ms"] += denom_ms
                    tps = output_tokens * 1000.0 / denom_ms
                    out["max_tps"] = tps if out.get("max_tps") is None else max(float(out["max_tps"]), tps)
                    out["min_tps"] = tps if out.get("min_tps") is None else min(float(out["min_tps"]), tps)
                if include_cost and not bool(r["has_billing_fact"]):
                    resp = _extract_xai_response_from_response_body(r["response_body"])
                    if isinstance(resp, dict):
                        tier = str(resp.get("service_tier") or "").strip().lower()
                        if tier:
                            counts = out.setdefault("service_tier_counts", {})
                            counts[tier] = int(counts.get(tier) or 0) + 1
                    normalized = model_pricing.normalize_response_billing(
                        r["response_body"]
                    )
                    ticks = normalized.actual_cost_ticks
                    if ticks is not None:
                        _add_cost(out, ticks, 1, actual=True)
                        out["cost_rows"] += 1
                    elif normalized.usage_invalid:
                        _add_unpriced(out, 1)
                    elif r["status"] == "success":
                        before_costed = int(out["costed_success"] or 0)
                        _estimate_cost_into(
                            out,
                            r,
                            row_count=1,
                            pricing_settings=model_pricing.settings(),
                        )
                        out["cost_rows"] += max(
                            0, int(out["costed_success"] or 0) - before_costed,
                        )
                    elif r["response_body"]:
                        _add_unpriced(out, 1)
            attempts = (
                conn.execute(
                    """SELECT a.* FROM upstream_attempt_usage a
                       JOIN request_log l ON l.request_id=a.root_request_id
                       WHERE a.channel_key=? AND l.created_at>=?""",
                    (channel_key, since_ts),
                )
                if attempt_table_ready else ()
            )
            # Compatibility parsing remains per attempt, but cursor iteration
            # keeps memory bounded for channels with long histories.
            for a in attempts:
                if bool(a["usage_observed"]):
                    out["input"] += int(a["input_tokens"] or 0)
                    out["output"] += int(a["output_tokens"] or 0)
                    out["cache_creation"] += int(a["cache_creation_tokens"] or 0)
                    out["cache_read"] += int(a["cache_read_tokens"] or 0)
                tier = str(a["service_tier"] or "").strip().lower()
                if tier:
                    counts = out.setdefault("service_tier_counts", {})
                    counts[tier] = int(counts.get(tier) or 0) + 1
                if include_cost:
                    _add_attempt_cost_row(out, a)
                    if a["cost_source"] in {"actual", "estimated"}:
                        out["cost_rows"] += 1
            if include_cost:
                missing = _missing_dispatch_rows(
                    conn,
                    select_sql="r.id",
                    where_sql="r.channel_key=? AND request_log.created_at>=?",
                    args=(channel_key, since_ts),
                    # r.channel_key is the selective predicate; retry-first avoids
                    # multiplying every recent request by the channel retry range.
                    request_first=False,
                )
                _add_unpriced(out, len(missing))
        except Exception as exc:
            raise HistoricalLogError(f"xai_cost_for_channel failed: {exc}") from exc
        finally:
            try:
                close_fn()
            except Exception:
                pass

    tps = _finalize_tps(out)
    out.update(tps)
    out["cost_usd"] = float(out["cost_ticks"] or 0) / 10_000_000_000
    return out


def _attempt_token_delta_for_filter(
    conn: sqlite3.Connection, where: str, where_args: tuple, since_ts: float,
    *, request_first: bool = False, until_ts: float | None = None,
) -> tuple[int, int, int, int]:
    """Replace final-request tokens with all observed attempt tokens.

    ``request_first`` (channel windows only, see _channel_window_request_first)
    drives the attempt join from the window's requests.
    """

    if not _attempt_rows_exist(conn):
        return (0, 0, 0, 0)
    until_sql, until_args = _until_sql(until_ts, "request_log.created_at")
    old = conn.execute(
        f"""SELECT SUM(input_tokens) AS inp, SUM(output_tokens) AS outp,
                   SUM(cache_creation_tokens) AS cc, SUM(cache_read_tokens) AS cr
            FROM request_log
            WHERE {where} AND created_at >= ?{until_sql}
              AND {_final_observed_attempt_sql(conn)}""",
        where_args + (since_ts, *until_args),
    ).fetchone()
    request_first = request_first and where.strip() == "final_channel_key=?"
    if where.strip() == "final_channel_key=?":
        attempt_where = "+a.channel_key=?" if request_first else "a.channel_key=?"
    else:
        attempt_where = where.replace("api_key_name", "request_log.api_key_name")
        attempt_where = attempt_where.replace("requested_model", "request_log.requested_model")
    effective = _effective_attempt_exprs(conn, alias="a")
    attempt_join = (
        "request_log CROSS JOIN upstream_attempt_usage a "
        "ON a.root_request_id=request_log.request_id"
        if request_first else
        "upstream_attempt_usage a JOIN request_log "
        "ON request_log.request_id=a.root_request_id"
    )
    new = conn.execute(
        f"""SELECT SUM({effective['input']}) AS inp,
                   SUM({effective['output']}) AS outp,
                   SUM({effective['cache_creation']}) AS cc,
                   SUM({effective['cache_read']}) AS cr
            FROM {attempt_join}
            WHERE {attempt_where} AND request_log.created_at >= ?{until_sql}
              AND ({effective['usage_observed']})=1
              AND ({effective['included']})=1
              AND COALESCE(a.call_request_id, '')<>''""",
        where_args + (since_ts, *until_args),
    ).fetchone()
    return tuple(
        int((new[key] if new else 0) or 0) - int((old[key] if old else 0) or 0)
        for key in ("inp", "outp", "cc", "cr")
    )


def _replace_model_tokens_with_attempts(
    conn: sqlite3.Connection,
    *,
    since_ts: float,
    request_where: str,
    attempt_where: str,
    attempt_group_expr: str,
    where_args: tuple,
    buckets: dict[str, dict],
    attempt_rows: list[sqlite3.Row] | None = None,
) -> None:
    """Replace final-response model tokens with observed per-attempt tokens."""

    if not _attempt_rows_exist(conn):
        return
    old_rows = conn.execute(
        f"""SELECT COALESCE(final_model, requested_model, '?') AS model,
                   SUM(input_tokens) AS inp, SUM(output_tokens) AS outp,
                   SUM(cache_creation_tokens) AS cc, SUM(cache_read_tokens) AS cr
            FROM request_log
            WHERE {request_where} AND created_at>=?
              AND {_final_observed_attempt_sql(conn)}
            GROUP BY model""",
        where_args + (since_ts,),
    ).fetchall()
    if attempt_rows is None:
        effective = _effective_attempt_exprs(conn, alias="a")
        new_rows = conn.execute(
            f"""SELECT {attempt_group_expr} AS model,
                       SUM({effective['input']}) AS inp,
                       SUM({effective['output']}) AS outp,
                       SUM({effective['cache_creation']}) AS cc,
                       SUM({effective['cache_read']}) AS cr
                FROM upstream_attempt_usage a
                JOIN request_log ON request_log.request_id=a.root_request_id
                WHERE {attempt_where} AND request_log.created_at>=?
                  AND ({effective['usage_observed']})=1
                  AND ({effective['included']})=1
                  AND COALESCE(a.call_request_id, '')<>''
                GROUP BY model""",
            where_args + (since_ts,),
        ).fetchall()
    else:
        new_rows = attempt_rows

    def apply(row, sign: int) -> None:
        bucket = buckets.setdefault(row["model"] or "?", _new_token_stats_agg())
        for key, column in (
            ("input", "inp"), ("output", "outp"),
            ("cache_creation", "cc"), ("cache_read", "cr"),
        ):
            bucket[key] += sign * int(row[column] or 0)

    for row in old_rows:
        apply(row, -1)
    for row in new_rows:
        apply(row, 1)


def _summary_root_token_rows(
    conn: sqlite3.Connection, since_ts: float, family: str | None,
    until_ts: float | None = None,
) -> list[dict]:
    """Final-request token groups that the attempt ledger replaces."""
    until_sql, until_args = _until_sql(until_ts, "request_log.created_at")
    request_protocol_expr = (
        "request_log.upstream_protocol"
        if "upstream_protocol" in _table_columns(conn, "request_log") else "NULL"
    )
    rows = _token_aggregate_rows(
        conn,
        f"""SELECT request_log.final_channel_key AS channel_key,
                   request_log.requested_model AS model_key,
                   request_log.api_key_name AS apikey_key,
                   {request_protocol_expr} AS family_protocol,
                   {_TOKEN_SUM_TOKENS['inp']} AS inp,
                   {_TOKEN_SUM_TOKENS['outp']} AS outp,
                   {_TOKEN_SUM_TOKENS['cc']} AS cc,
                   {_TOKEN_SUM_TOKENS['cr']} AS cr,
                   SUM(CASE WHEN request_log.cache_creation_tokens>0 THEN 1 ELSE 0 END) AS cc_rows,
                   SUM(CASE WHEN request_log.cache_read_tokens>0 THEN 1 ELSE 0 END) AS cr_rows
            FROM request_log
            WHERE request_log.created_at >= ?{until_sql}{_family_where_for_conn(conn, family)}
              AND {_final_observed_attempt_sql(conn)}
            GROUP BY channel_key, model_key, apikey_key, family_protocol""",
        (since_ts, *until_args, *_family_params(family)),
        expressions={
            "inp": "request_log.input_tokens",
            "outp": "request_log.output_tokens",
            "cc": "request_log.cache_creation_tokens",
            "cr": "request_log.cache_read_tokens",
        },
    )
    return [dict(row) for row in rows]


def _summary_attempt_token_rows(
    conn: sqlite3.Connection, since_ts: float, family: str | None,
    until_ts: float | None = None,
) -> list[dict]:
    """Observed attempt token groups (the summary without cost shares no scan)."""
    until_sql, until_args = _until_sql(until_ts, "request_log.created_at")
    attempt_protocol_expr = _attempt_protocol_expr(conn)
    effective = _effective_attempt_exprs(conn, alias="a")
    attempt_join = (
        "request_log CROSS JOIN upstream_attempt_usage a "
        "ON a.root_request_id=request_log.request_id"
        if _prefer_request_first_join(since_ts) else
        "upstream_attempt_usage a JOIN request_log "
        "ON request_log.request_id=a.root_request_id"
    )
    rows = _token_aggregate_rows(
        conn,
        f"""SELECT a.channel_key, request_log.requested_model AS model_key,
                   request_log.api_key_name AS apikey_key,
                   {attempt_protocol_expr} AS family_protocol,
                   {_TOKEN_SUM_TOKENS['inp']} AS inp,
                   {_TOKEN_SUM_TOKENS['outp']} AS outp,
                   {_TOKEN_SUM_TOKENS['cc']} AS cc,
                   {_TOKEN_SUM_TOKENS['cr']} AS cr,
                   SUM(CASE WHEN {effective['cache_creation']}>0 THEN 1 ELSE 0 END) AS cc_rows,
                   SUM(CASE WHEN {effective['cache_read']}>0 THEN 1 ELSE 0 END) AS cr_rows
            FROM {attempt_join}
            WHERE request_log.created_at >= ?{until_sql}{_attempt_family_where(conn, family)}
              AND ({effective['usage_observed']})=1
              AND ({effective['included']})=1
              AND COALESCE(a.call_request_id, '')<>''
            GROUP BY a.channel_key, model_key, apikey_key, family_protocol""",
        (since_ts, *until_args, *_family_params(family)),
        expressions={
            "inp": effective["input"],
            "outp": effective["output"],
            "cc": effective["cache_creation"],
            "cr": effective["cache_read"],
        },
    )
    return [dict(row) for row in rows]


def _replace_summary_tokens_with_attempts(
    conn: sqlite3.Connection, since_ts: float, family: str | None,
    overall: dict, by_channel: dict, by_model: dict, by_apikey: dict,
    family_targets: dict[str, tuple[dict, dict, dict, dict]] | None = None,
    attempt_rows: list[dict] | None = None,
    root_rows: list[dict] | None = None,
) -> None:
    if not _attempt_rows_exist(conn):
        return
    roots = (
        root_rows if root_rows is not None
        else _summary_root_token_rows(conn, since_ts, family)
    )

    def apply_root(row, sign: int, targets: tuple[dict, dict, dict, dict]) -> None:
        target_overall, target_channels, target_models, target_apikeys = targets
        vals = (
            int(row["inp"] or 0), int(row["outp"] or 0),
            int(row["cc"] or 0), int(row["cr"] or 0),
        )
        target_overall["total_input_tokens"] += sign * vals[0]
        target_overall["total_output_tokens"] += sign * vals[1]
        target_overall["total_cache_creation"] += sign * vals[2]
        target_overall["total_cache_read"] += sign * vals[3]
        # The attempt ledger corrects *token* totals only. Cache hit/write
        # *request* counts stay request-level (successful requests whose
        # response read/wrote cache, see the base SUM(CASE ...) columns):
        # swapping root rows for attempt rows here counted every retried
        # attempt (and failed requests) and could exceed successCount.
        for bucket in (
            target_channels.setdefault(row["channel_key"] or "?", _new_group_agg()),
            target_models.setdefault(row["model_key"] or "?", _new_group_agg()),
            target_apikeys.setdefault(row["apikey_key"] or "?", _new_group_agg()),
        ):
            bucket["total_prompt_tokens"] += sign * (vals[0] + vals[2] + vals[3])
            bucket["total_output_tokens"] += sign * vals[1]
            bucket["total_cache_creation"] += sign * vals[2]
            bucket["total_cache_read"] += sign * vals[3]

    all_targets = (overall, by_channel, by_model, by_apikey)
    for row in roots:
        apply_root(row, -1, all_targets)
        fam = _family_from_protocol(row["family_protocol"])
        if family_targets and fam in family_targets:
            apply_root(row, -1, family_targets[fam])

    attempts = (
        attempt_rows if attempt_rows is not None
        else _summary_attempt_token_rows(conn, since_ts, family)
    )
    for row in attempts:
        apply_root(row, 1, all_targets)
        fam = _family_from_protocol(row["family_protocol"])
        if family_targets and fam in family_targets:
            apply_root(row, 1, family_targets[fam])


def _aggregate_by_filter(where: str, where_args: tuple, since_ts: float) -> dict:
    """按给定 WHERE 条件跨月聚合；where 不含 created_at 过滤。"""
    out: dict[str, Any] = _new_token_stats_agg()
    if _log_dir is None or not os.path.isdir(_log_dir):
        return _pack_stats(out)

    for conn, close_fn in _iter_month_conns_all(since_ts):
        try:
            row = conn.execute(
                f"""SELECT
                     COUNT(*) AS total,
                     SUM(CASE WHEN status='success' THEN 1 ELSE 0 END) AS success_count,
                     SUM(CASE WHEN status='error' THEN 1 ELSE 0 END) AS error_count,
                     SUM(input_tokens) AS inp,
                     SUM(output_tokens) AS outp,
                     SUM(cache_creation_tokens) AS cc,
                     SUM(cache_read_tokens) AS cr,
                     {_tps_agg_sql()}
                   FROM request_log
                   WHERE {where} AND created_at >= ?""",
                where_args + (since_ts,),
            ).fetchone()
            if row:
                out["total"] += int(row["total"] or 0)
                out["success_count"] += int(row["success_count"] or 0)
                out["error_count"] += int(row["error_count"] or 0)
                out["input"] += int(row["inp"] or 0)
                out["output"] += int(row["outp"] or 0)
                out["cache_creation"] += int(row["cc"] or 0)
                out["cache_read"] += int(row["cr"] or 0)
                _merge_tps(out, row)
            request_first = _channel_window_request_first(conn, where, where_args, since_ts)
            delta = _attempt_token_delta_for_filter(
                conn, where, where_args, since_ts, request_first=request_first,
            )
            out["input"] += delta[0]
            out["output"] += delta[1]
            out["cache_creation"] += delta[2]
            out["cache_read"] += delta[3]
            _accumulate_filtered_costs(
                conn, since_ts, where, where_args, out,
                channel_request_first=request_first,
            )
        except Exception as exc:
            raise HistoricalLogError(f"aggregate query failed: {exc}") from exc
        finally:
            try:
                close_fn()
            except Exception:
                pass
    return _pack_stats(out)


def _pack_stats(raw: dict) -> dict:
    """把 _aggregate_by_filter 的内部累加结构 finalize 为对外格式。"""
    tps = _finalize_tps(raw)
    return {
        "total": raw["total"],
        "success_count": raw["success_count"],
        "error_count": raw["error_count"],
        "input": raw["input"],
        "output": raw["output"],
        "cache_creation": raw["cache_creation"],
        "cache_read": raw["cache_read"],
        "avg_tps": tps["avg_tps"],
        "max_tps": tps["max_tps"],
        "min_tps": tps["min_tps"],
        "cost_ticks": raw.get("cost_ticks", 0),
        "actual_cost_ticks": raw.get("actual_cost_ticks", 0),
        "estimated_cost_ticks": raw.get("estimated_cost_ticks", 0),
        "actual_costed_success": raw.get("actual_costed_success", 0),
        "estimated_costed_success": raw.get("estimated_costed_success", 0),
        "costed_success": raw.get("costed_success", 0),
        "unpriced_success": raw.get("unpriced_success", 0),
    }


def _new_token_stats_agg() -> dict:
    bucket = {
        "total": 0, "success_count": 0, "error_count": 0,
        "input": 0, "output": 0, "cache_creation": 0, "cache_read": 0,
        "tps_num_tokens": 0, "tps_denom_ms": 0,
        "max_tps": None, "min_tps": None,
    }
    bucket.update(_new_cost_agg())
    return bucket


def _channel_model_stats_raw(channel_key: str, since_ts: float) -> dict[str, dict]:
    """Return per-model raw aggregates before TPS finalization."""
    by_model: dict[str, dict] = {}
    if _log_dir is None or not os.path.isdir(_log_dir):
        return by_model

    for conn, close_fn in _iter_month_conns_all(since_ts):
        try:
            rows = conn.execute(
                f"""SELECT
                     COALESCE(final_model, '?') AS model,
                     COUNT(*) AS total,
                     SUM(CASE WHEN status='success' THEN 1 ELSE 0 END) AS success_count,
                     SUM(CASE WHEN status='error' THEN 1 ELSE 0 END) AS error_count,
                     SUM(input_tokens) AS inp,
                     SUM(output_tokens) AS outp,
                     SUM(cache_creation_tokens) AS cc,
                     SUM(cache_read_tokens) AS cr,
                     {_tps_agg_sql()}
                   FROM request_log
                   WHERE final_channel_key=? AND created_at >= ?
                   GROUP BY COALESCE(final_model, '?')""",
                (channel_key, since_ts),
            ).fetchall()
            for r in rows:
                key = r["model"] or "?"
                bucket = by_model.setdefault(key, _new_token_stats_agg())
                bucket["total"] += int(r["total"] or 0)
                bucket["success_count"] += int(r["success_count"] or 0)
                bucket["error_count"] += int(r["error_count"] or 0)
                bucket["input"] += int(r["inp"] or 0)
                bucket["output"] += int(r["outp"] or 0)
                bucket["cache_creation"] += int(r["cc"] or 0)
                bucket["cache_read"] += int(r["cr"] or 0)
                _merge_tps(bucket, r)
            shared_attempt_tokens, shared_attempt_costs = _model_attempt_aggregate_rows(
                conn,
                since_ts,
                attempt_where="a.channel_key=?",
                model_expr="COALESCE(a.model, '?')",
                where_args=(channel_key,),
            )
            _replace_model_tokens_with_attempts(
                conn,
                since_ts=since_ts,
                request_where="final_channel_key=?",
                attempt_where="a.channel_key=?",
                attempt_group_expr="COALESCE(a.model, '?')",
                where_args=(channel_key,),
                buckets=by_model,
                attempt_rows=shared_attempt_tokens,
            )
            _accumulate_grouped_costs(
                conn,
                since_ts,
                "final_channel_key=?",
                (channel_key,),
                "COALESCE(final_model, '?')",
                "COALESCE(a.model, '?')",
                "COALESCE(r.model, '?')",
                by_model,
                attempt_cost_rows=shared_attempt_costs,
            )
        except Exception as exc:
            raise HistoricalLogError(f"channel_model_stats failed: {exc}") from exc
        finally:
            try:
                close_fn()
            except Exception:
                pass
    return by_model


def _merge_token_stats_agg(target: dict, source: dict) -> None:
    for key in (
        "total", "success_count", "error_count",
        "input", "output", "cache_creation", "cache_read",
        "tps_num_tokens", "tps_denom_ms",
        "cost_ticks", "actual_cost_ticks", "estimated_cost_ticks",
        "actual_costed_success", "estimated_costed_success",
        "costed_success", "unpriced_success",
    ):
        target[key] = int(target.get(key) or 0) + int(source.get(key) or 0)
    for key, pick in (("max_tps", max), ("min_tps", min)):
        value = source.get(key)
        if value is None:
            continue
        current = target.get(key)
        target[key] = float(value) if current is None else pick(float(current), float(value))


# Model-center usage deliberately has its own narrow, cost-free batch path.
# Keep raw TPS weights until the selected execution routes have been merged.
_model_center_usage_lock = threading.Lock()
_model_center_usage_sealed: dict[str, tuple[tuple, dict]] = {}


def _aggregate_model_center_usage_month(conn: sqlite3.Connection) -> dict:
    """All execution routes in one month; counts/TPS are root-request facts.

    Token replacement follows _replace_model_tokens_with_attempts, but groups
    every channel/model together instead of scanning once per visible model.
    Unknown final routes stay unknown (never resolve historical requested aliases).
    """
    buckets: dict[tuple[str, str], dict] = {}
    expressions = {
        "inp": "input_tokens", "outp": "output_tokens",
        "cc": "cache_creation_tokens", "cr": "cache_read_tokens",
    }
    token_sql = ", ".join(f"{_TOKEN_SUM_TOKENS[k]} AS {k}" for k in expressions)

    def apply(rows, sign=1, *, requests=False):
        for row in rows:
            key = (row["channel"] or "?", row["model"] or "?")
            bucket = buckets.setdefault(key, _new_token_stats_agg())
            for field, column in (("input", "inp"), ("output", "outp"),
                                  ("cache_creation", "cc"), ("cache_read", "cr")):
                bucket[field] += sign * int(row[column] or 0)
            if requests:
                for field in ("total", "success_count", "error_count"):
                    bucket[field] += int(row[field] or 0)
                _merge_tps(bucket, row)

    # All three reads see the same SQLite snapshot, including late settlements.
    with _management_search_snapshot(conn):
        apply(_token_aggregate_rows(
            conn,
            f"""SELECT COALESCE(final_channel_key, '?') AS channel,
                       COALESCE(final_model, '?') AS model,
                       COUNT(*) AS total,
                       SUM(CASE WHEN status='success' THEN 1 ELSE 0 END) AS success_count,
                       SUM(CASE WHEN status='error' THEN 1 ELSE 0 END) AS error_count,
                       {token_sql}, {_tps_agg_sql()}
                FROM request_log GROUP BY channel, model""",
            (), expressions=expressions,
        ), requests=True)
        if _attempt_rows_exist(conn):
            apply(_token_aggregate_rows(
                conn,
                f"""SELECT COALESCE(final_channel_key, '?') AS channel,
                           COALESCE(final_model, '?') AS model, {token_sql}
                    FROM request_log WHERE {_final_observed_attempt_sql(conn)}
                    GROUP BY channel, model""",
                (), expressions=expressions,
            ), -1)
            effective = _effective_attempt_exprs(conn, alias="a")
            apply(_token_aggregate_rows(
                conn,
                f"""SELECT COALESCE(a.channel_key, '?') AS channel,
                           COALESCE(a.model, '?') AS model, {token_sql}
                    FROM upstream_attempt_usage a
                    JOIN request_log ON request_log.request_id=a.root_request_id
                    WHERE ({effective['usage_observed']})=1
                      AND ({effective['included']})=1
                      AND COALESCE(a.call_request_id, '')<>''
                    GROUP BY channel, model""",
                (), expressions={
                    "inp": effective["input"], "outp": effective["output"],
                    "cc": effective["cache_creation"], "cr": effective["cache_read"],
                },
            ))
    return buckets


def _sealed_model_center_usage_month(path: str) -> dict:
    file_before = _file_stat_signature(path)
    conn = _open_readonly(path)
    try:
        before = _sealed_read_signature(path, conn)
        stable = file_before == before[1] and before[1] is not None
        cached = _model_center_usage_sealed.get(path)
        if stable and cached is not None and cached[0] == before:
            return cached[1]
        value = _aggregate_model_center_usage_month(conn)
        after = _sealed_read_signature(path, conn)
        if stable and before == after:
            _model_center_usage_sealed[path] = (after, value)
        else:
            _model_center_usage_sealed.pop(path, None)
        return value
    finally:
        conn.close()


def model_center_usage_snapshot() -> dict[tuple[str, str], dict]:
    """Retained lifetime usage by (final channel, executed model), not aliases.

    One batch per month, independent of catalog size, pages and source filters.
    Strict monthly source enumeration includes the live month exactly once;
    unchanged sealed months reuse bounded-signature validated raw aggregates.
    A failed month fails the whole refresh, so SWR keeps the last good snapshot.
    """
    result: dict[tuple[str, str], dict] = {}
    if _log_dir is None or not os.path.isdir(_log_dir):
        return result
    with _model_center_usage_lock:
        sealed_paths: set[str] = set()
        for source in _management_log_sources():
            month, path, live = source
            try:
                if live:
                    partial = _aggregate_model_center_usage_month(_get_conn())
                else:
                    sealed_paths.add(path)
                    partial = _sealed_model_center_usage_month(path)
                for key, raw in partial.items():
                    _merge_token_stats_agg(result.setdefault(key, _new_token_stats_agg()), raw)
            except Exception as exc:
                raise HistoricalLogError(f"model_center_usage failed for {month}: {exc}") from exc
        for path in set(_model_center_usage_sealed) - sealed_paths:
            _model_center_usage_sealed.pop(path, None)
    return result


def channel_model_stats(channel_key: str, since_ts: float) -> list[dict]:
    """跨月按 final_model 分组聚合某渠道下每个模型的统计（含 TPS）。

    用于渠道详情/ OAuth 账户详情的"按模型展开"视图。
    每条 dict 含 final_model + tokens_for_channel 的所有字段。
    """
    out = []
    for model, raw in _channel_model_stats_raw(channel_key, since_ts).items():
        d = _pack_stats(raw)
        d["final_model"] = model
        out.append(d)
    # 按请求量降序；方便 UI 直接渲染
    out.sort(key=lambda x: x["total"], reverse=True)
    return out


def tokens_for_channel_models(channel_key: str, models: list[str], since_ts: float) -> dict:
    """Aggregate one channel's actual per-attempt usage for selected models."""
    wanted = {
        model.strip().casefold()
        for model in models
        if isinstance(model, str) and model.strip()
    }
    merged = _new_token_stats_agg()
    if not wanted:
        return _pack_stats(merged)
    for model, raw in _channel_model_stats_raw(channel_key, since_ts).items():
        if str(model).casefold() in wanted:
            _merge_token_stats_agg(merged, raw)
    return _pack_stats(merged)


def apikey_model_stats(api_key_name: str, since_ts: float) -> list[dict]:
    """跨月按 final_model 分组聚合某 API Key 下每个模型的统计（含 TPS）。

    用于 API Key 详情页的「按模型展开」视图，口径/字段与 channel_model_stats 一致：
    每条 dict 含 final_model + tokens_for_channel 的所有字段，按 total 降序。
    """
    by_model: dict[str, dict] = {}
    if _log_dir is None or not os.path.isdir(_log_dir):
        return []

    for conn, close_fn in _iter_month_conns_all(since_ts):
        try:
            rows = conn.execute(
                f"""SELECT
                     COALESCE(final_model, '?') AS model,
                     COUNT(*) AS total,
                     SUM(CASE WHEN status='success' THEN 1 ELSE 0 END) AS success_count,
                     SUM(CASE WHEN status='error' THEN 1 ELSE 0 END) AS error_count,
                     SUM(input_tokens) AS inp,
                     SUM(output_tokens) AS outp,
                     SUM(cache_creation_tokens) AS cc,
                     SUM(cache_read_tokens) AS cr,
                     {_tps_agg_sql()}
                   FROM request_log
                   WHERE api_key_name=? AND created_at >= ?
                   GROUP BY COALESCE(final_model, '?')""",
                (api_key_name, since_ts),
            ).fetchall()
            for r in rows:
                key = r["model"] or "?"
                bucket = by_model.setdefault(key, _new_token_stats_agg())
                bucket["total"] += int(r["total"] or 0)
                bucket["success_count"] += int(r["success_count"] or 0)
                bucket["error_count"] += int(r["error_count"] or 0)
                bucket["input"] += int(r["inp"] or 0)
                bucket["output"] += int(r["outp"] or 0)
                bucket["cache_creation"] += int(r["cc"] or 0)
                bucket["cache_read"] += int(r["cr"] or 0)
                _merge_tps(bucket, r)
            shared_attempt_tokens, shared_attempt_costs = _model_attempt_aggregate_rows(
                conn,
                since_ts,
                attempt_where="request_log.api_key_name=?",
                model_expr="COALESCE(a.model, '?')",
                where_args=(api_key_name,),
            )
            _replace_model_tokens_with_attempts(
                conn,
                since_ts=since_ts,
                request_where="api_key_name=?",
                attempt_where="request_log.api_key_name=?",
                attempt_group_expr="COALESCE(a.model, '?')",
                where_args=(api_key_name,),
                buckets=by_model,
                attempt_rows=shared_attempt_tokens,
            )
            _accumulate_grouped_costs(
                conn,
                since_ts,
                "api_key_name=?",
                (api_key_name,),
                "COALESCE(final_model, '?')",
                "COALESCE(a.model, '?')",
                "COALESCE(r.model, '?')",
                by_model,
                missing_request_first=True,
                attempt_cost_rows=shared_attempt_costs,
            )
        except Exception as exc:
            raise HistoricalLogError(f"apikey_model_stats failed: {exc}") from exc
        finally:
            try:
                close_fn()
            except Exception:
                pass

    out = []
    for model, raw in by_model.items():
        d = _pack_stats(raw)
        d["final_model"] = model
        out.append(d)
    out.sort(key=lambda x: x["total"], reverse=True)
    return out


def channels_by_requested_model(
    since_ts: float,
    *,
    precomputed_attempt_rows: list[dict] | None = None,
    precomputed_missing_rows: list[dict] | None = None,
) -> dict[str, list[dict]]:
    """按 requested_model 汇总真实 attempt 的渠道、类型和协议家族.

    没有 attempt/dispatch 事实的旧请求才回退到最终渠道。
    """
    acc: dict[str, dict[tuple[str, str, str], int]] = {}
    if _log_dir is None or not os.path.isdir(_log_dir):
        return {}
    used_precomputed_attempts = False
    used_precomputed_missing = False
    for conn, close_fn in _iter_month_conns_all(since_ts):
        try:
            batches: list[Any] = []
            if _attempt_table_ready(conn):
                if precomputed_attempt_rows is not None and not used_precomputed_attempts:
                    batches.extend(precomputed_attempt_rows)
                    used_precomputed_attempts = True
                else:
                    protocol_expr = _attempt_protocol_expr(conn)
                    batches.extend(conn.execute(
                        f"""SELECT COALESCE(request_log.requested_model, '?') AS model,
                                   COALESCE(a.channel_key, '?') AS ck,
                                   COALESCE(a.channel_type, '?') AS ct,
                                   COALESCE({protocol_expr}, '') AS proto,
                                   COUNT(*) AS cnt
                              FROM request_log
                              CROSS JOIN upstream_attempt_usage a
                                ON a.root_request_id=request_log.request_id
                             WHERE request_log.created_at >= ?
                             GROUP BY request_log.requested_model,
                                      a.channel_key, a.channel_type,
                                      {protocol_expr}""",
                        (since_ts,),
                    ).fetchall())

            retry_protocol_expr = _attempt_protocol_expr(
                conn, table="retry_chain", alias="r",
            )
            retry_cols = _table_columns(conn, "retry_chain")
            retry_channel_type = (
                "COALESCE(r.channel_type, '?')"
                if "channel_type" in retry_cols else "'?'"
            )
            if precomputed_missing_rows is not None and not used_precomputed_missing:
                batches.extend(precomputed_missing_rows)
                used_precomputed_missing = True
            else:
                batches.extend(_missing_dispatch_rows(
                    conn,
                    select_sql=(
                        "COALESCE(request_log.requested_model, '?') AS model, "
                        "COALESCE(r.channel_key, '?') AS ck, "
                        f"{retry_channel_type} AS ct, "
                        f"COALESCE({retry_protocol_expr}, '') AS proto, "
                        "1 AS cnt"
                    ),
                    where_sql="request_log.created_at>=?",
                    args=(since_ts,),
                    request_first=_prefer_request_first_join(since_ts),
                ))

            request_protocol = (
                "COALESCE(upstream_protocol, '')"
                if "upstream_protocol" in _table_columns(conn, "request_log")
                else "''"
            )
            batches.extend(conn.execute(
                f"""SELECT COALESCE(requested_model, '?') AS model,
                          COALESCE(final_channel_key, '?') AS ck,
                          COALESCE(final_channel_type, '?') AS ct,
                          {request_protocol} AS proto,
                          COUNT(*) AS cnt
                     FROM request_log
                    WHERE created_at >= ?
                      AND final_channel_key IS NOT NULL
                      {_attempt_exclusion_sql(conn)}
                    GROUP BY requested_model, final_channel_key,
                             final_channel_type, {request_protocol}""",
                (since_ts,),
            ).fetchall())
            for row in batches:
                model = row["model"]
                bucket = acc.setdefault(model, {})
                key = (row["ck"], row["ct"], row["proto"] or "")
                bucket[key] = bucket.get(key, 0) + int(row["cnt"] or 0)
        except Exception as exc:
            raise HistoricalLogError(f"channels_by_requested_model failed: {exc}") from exc
        finally:
            try:
                close_fn()
            except Exception:
                pass

    out: dict[str, list[dict]] = {}
    for model, mapping in acc.items():
        items = [
            {
                "key": key,
                "type": channel_type,
                "upstream_protocol": protocol or None,
                "count": count,
            }
            for (key, channel_type, protocol), count in mapping.items()
        ]
        items.sort(key=lambda item: item["count"], reverse=True)
        out[model] = items
    return out


def tps_by_channel_model(since_ts: float) -> dict[tuple[str, str], float]:
    """跨月聚合 {(channel_key, model): avg_tps}，用于"最快渠道"区 lookup。"""
    acc: dict[tuple[str, str], dict] = {}
    if _log_dir is None or not os.path.isdir(_log_dir):
        return {}
    for conn, close_fn in _iter_month_conns_all(since_ts):
        try:
            rows = conn.execute(
                f"""SELECT final_channel_key AS ck, final_model AS m,
                     {_tps_agg_sql()}
                   FROM request_log
                   WHERE final_channel_key IS NOT NULL AND final_model IS NOT NULL
                     AND created_at >= ?
                   GROUP BY final_channel_key, final_model""",
                (since_ts,),
            ).fetchall()
            for r in rows:
                key = (r["ck"], r["m"])
                bucket = acc.setdefault(key, {
                    "tps_num_tokens": 0, "tps_denom_ms": 0,
                    "max_tps": None, "min_tps": None,
                })
                _merge_tps(bucket, r)
        except Exception as exc:
            raise HistoricalLogError(f"tps_by_channel_model failed: {exc}") from exc
        finally:
            try:
                close_fn()
            except Exception:
                pass

    return {
        k: _finalize_tps(v)["avg_tps"]
        for k, v in acc.items()
        if _finalize_tps(v)["avg_tps"] is not None
    }


def _iter_month_conns_all(since_ts: float):
    """从 since_ts 所在月起到当月止，产出 (conn, close_fn) 序列。

    与 _iter_month_conns 不同的是：后者假设每个 conn 只会在同一轮被用；
    这里每个 conn 可能跨多个查询（channel_model_stats 等），所以统一 close。
    当月连接用 thread-local 共享连接，close_fn=noop。
    """
    if _log_dir is None:
        return
    current_path, _ = _current_db_path()
    start_dt = datetime.fromtimestamp(since_ts, tz=_BJT)
    now_dt = datetime.now(_BJT)

    cursor = (start_dt.year, start_dt.month)
    end = (now_dt.year, now_dt.month)
    while cursor <= end:
        y, m = cursor
        path = os.path.join(_log_dir, f"{y:04d}-{m:02d}.db")
        if cursor == end and path == current_path:
            yield _get_conn(), lambda: None
        elif os.path.exists(path):
            # Historical reads are fail-closed and read-only.  Missing nullable
            # columns are handled by projection helpers; incompatible required
            # schema raises HistoricalLogError instead of silently dropping a month.
            c = _open_readonly(path)
            yield c, c.close
        if m == 12:
            cursor = (y + 1, 1)
        else:
            cursor = (y, m + 1)


def cleanup_stale_pending(timeout_seconds: int = 1800) -> int:
    """Terminalize stale requests in every monthly DB, including rollover roots.

    A request is permanently bound to its creation month. After a process crash
    near a Beijing month boundary, scanning only the current DB would leave the
    old-month root pending forever. Historical files are therefore opened for
    this narrow maintenance update without running schema migrations.
    """

    cutoff = time.time() - timeout_seconds
    finished_at = time.time()
    cleaned = 0
    finished_events: list[tuple[str, str]] = []
    with _write_lock:
        current_ref = _db_ref_for_timestamp()
        for month, path in _monthly_log_files():
            conn: sqlite3.Connection | None = None
            close_conn = False
            stale_ids: list[str] = []
            try:
                if path == current_ref.path:
                    conn = _get_conn_for_ref(current_ref)
                else:
                    conn = sqlite3.connect(path, timeout=10)
                    conn.row_factory = sqlite3.Row
                    conn.execute("PRAGMA busy_timeout=5000")
                    close_conn = True

                tables = _existing_tables(conn)
                if "request_log" not in tables:
                    continue
                request_cols = _table_columns(conn, "request_log")
                if not {
                    "request_id", "created_at", "status", "finished_at",
                    "error_message", "http_status",
                }.issubset(request_cols):
                    print(f"[log_db] stale cleanup skipped incompatible {month}.db")
                    continue

                disconnect_checks: list[str] = []
                retry_cols = _table_columns(conn, "retry_chain")
                if {"request_id", "outcome"}.issubset(retry_cols):
                    disconnect_checks.append(
                        "EXISTS (SELECT 1 FROM retry_chain rc WHERE "
                        f"{_retry_root_expr('rc')}=request_log.request_id "
                        "AND rc.outcome='client_disconnected')"
                    )
                proxy_cols = _table_columns(conn, "proxy_chain")
                if {"request_id", "outcome"}.issubset(proxy_cols):
                    disconnect_checks.append(
                        "EXISTS (SELECT 1 FROM proxy_chain pc WHERE "
                        f"{_retry_root_expr('pc')}=request_log.request_id "
                        "AND pc.outcome='client_disconnected')"
                    )
                disconnected = " OR ".join(disconnect_checks) or "0"
                stale_ids = [
                    str(row[0])
                    for row in conn.execute(
                        "SELECT request_id FROM request_log "
                        "WHERE status='pending' AND created_at < ?",
                        (cutoff,),
                    ).fetchall()
                ]
                active_ids = {h.request_id for h in list(_request_handles.values()) if h.db.path == path}
                # A held managed search has no bound handle while its tools run.
                with _held_finished_lock:
                    active_ids.update(_held_finished)
                stale_ids = [rid for rid in stale_ids if rid not in active_ids]
                if not stale_ids:
                    continue
                cur = conn.executemany(
                    f"""UPDATE request_log
                       SET status=CASE WHEN ({disconnected}) THEN 'cancelled' ELSE 'error' END,
                           error_message=CASE WHEN ({disconnected})
                               THEN 'client disconnected'
                               WHEN created_at < ? THEN 'process crashed (stale pending)'
                               ELSE 'request never finalized (stale pending)' END,
                           http_status=CASE WHEN ({disconnected}) THEN 499 ELSE http_status END,
                           finished_at=?
                       WHERE status='pending' AND request_id=?""",
                    [(_PROCESS_STARTED_AT, finished_at, rid) for rid in stale_ids],
                )
                conn.commit()
                cleaned += max(0, int(cur.rowcount or 0))
                for request_id in stale_ids:
                    known = _request_handles.get(request_id)
                    if known is not None and known.db.path == path:
                        _request_handles.pop(request_id, None)
                if cur.rowcount:
                    finished_events.extend((request_id, month) for request_id in stale_ids)
            except Exception as exc:
                if conn is not None and conn.in_transaction:
                    try:
                        conn.rollback()
                    except Exception:
                        pass
                # Stale cleanup is best-effort maintenance; one damaged archive
                # must not prevent startup or cleanup of the remaining months.
                print(f"[log_db] stale cleanup skipped {month}.db: {exc}")
            finally:
                if close_conn and conn is not None:
                    try:
                        conn.close()
                    except Exception:
                        pass
    if finished_events and request_events.active():
        for request_id, month in finished_events:
            _publish_request_event("finished", {"id": request_id, "month": month, "stale": True})
    return cleaned


# ─── 查询 ──────────────────────────────────────────────────────────


# 家族过滤 SQL 片段：当 family 指定时返回 `AND upstream_protocol IN (...)`，否则空串。
# upstream_protocol 由 finish_success / finish_error 写入；pending / 未落盘的请求
# 归类会缺失（它们也确实没真正产生流量），因此家族聚合的 total 会比不过滤时略小。
_FAMILY_UPSTREAM: dict[str, tuple[str, ...]] = {
    "anthropic": ("anthropic",),
    "openai":    ("openai-chat", "openai-responses", "gemini"),
}


def _family_where(family: str | None) -> str:
    if not family or family not in _FAMILY_UPSTREAM:
        return ""
    protos = _FAMILY_UPSTREAM[family]
    placeholders = ",".join("?" * len(protos))
    return f" AND upstream_protocol IN ({placeholders})"


def _family_where_for_conn(
    conn: sqlite3.Connection,
    family: str | None,
) -> str:
    """Family filter that remains valid for read-only pre-protocol months."""
    if not family or family not in _FAMILY_UPSTREAM:
        return ""
    if "upstream_protocol" in _table_columns(conn, "request_log"):
        return _family_where(family)
    placeholders = ",".join("?" * len(_FAMILY_UPSTREAM[family]))
    return f" AND NULL IN ({placeholders})"


def _family_params(family: str | None) -> tuple:
    if not family or family not in _FAMILY_UPSTREAM:
        return ()
    return _FAMILY_UPSTREAM[family]


def _family_from_protocol(protocol: str | None) -> str | None:
    value = str(protocol or "")
    for family, protocols in _FAMILY_UPSTREAM.items():
        if value in protocols:
            return family
    return None


def _attempt_protocol_expr(
    conn: sqlite3.Connection,
    *,
    table: str = "upstream_attempt_usage",
    alias: str = "a",
    request_alias: str = "request_log",
) -> str:
    """Concrete attempt protocol with root fallback for migrated rows."""
    attempt_cols = _table_columns(conn, table)
    request_cols = _table_columns(conn, "request_log")
    if "upstream_protocol" in attempt_cols and "upstream_protocol" in request_cols:
        return (
            f"COALESCE(NULLIF({alias}.upstream_protocol, ''), "
            f"{request_alias}.upstream_protocol)"
        )
    if "upstream_protocol" in attempt_cols:
        return f"NULLIF({alias}.upstream_protocol, '')"
    if "upstream_protocol" in request_cols:
        return f"{request_alias}.upstream_protocol"
    return "NULL"


def _attempt_family_where(
    conn: sqlite3.Connection,
    family: str | None,
    *,
    table: str = "upstream_attempt_usage",
    alias: str = "a",
    request_alias: str = "request_log",
) -> str:
    """Filter concrete attempts by their own protocol."""
    if not family or family not in _FAMILY_UPSTREAM:
        return ""
    protocol_expr = _attempt_protocol_expr(
        conn, table=table, alias=alias, request_alias=request_alias,
    )
    placeholders = ",".join("?" * len(_FAMILY_UPSTREAM[family]))
    return f" AND {protocol_expr} IN ({placeholders})"


_XAI_COST_BODY_TAIL_CHARS = 262_144
_RECENT_COLS_BASE = (
    "request_id, created_at, api_key_name, requested_model, "
    "final_channel_key, final_channel_type, final_model, "
    "status, http_status, error_message, is_stream, "
    "input_tokens, output_tokens, cache_creation_tokens, cache_read_tokens, "
    "connect_time_ms, first_token_time_ms, idle_time_ms, total_time_ms, "
    "final_round_id, request_elapsed_ms, "
    "request_upload_ms, response_headers_wait_ms, response_body_first_byte_wait_ms, "
    "retry_count, affinity_hit, "
    "ingress_protocol, upstream_protocol, upstream_transport, proxy_name, proxy_bytes_up, proxy_bytes_down, "
    "reasoning_effort, fast_mode, actual_service_tier, usage_observed, "
    "upstream_actual_model, safety_review, model_signal_conflict, "
)
_RECENT_COLS_SUFFIX = (
    "(SELECT COUNT(*) FROM local_web_log lw WHERE lw.request_id=request_log.request_id) AS local_web_count"
)


def _recent_cols(*, include_cost: bool | None = None) -> str:
    if include_cost is None:
        include_cost = model_pricing.settings().enabled
    if include_cost:
        response_expr = (
            "CASE WHEN COALESCE(request_log.final_channel_key, '') LIKE 'oauth:xai:%' "
            "THEN (SELECT substr(response_body, -"
            f"{_XAI_COST_BODY_TAIL_CHARS}"
            ") FROM request_detail rd WHERE rd.request_id=request_log.request_id) "
            "ELSE NULL END AS response_body, "
        )
    else:
        response_expr = "NULL AS response_body, "
    return _RECENT_COLS_BASE + response_expr + _RECENT_COLS_SUFFIX


def _compatible_recent_cols(
    conn: sqlite3.Connection,
    *,
    include_cost: bool | None = None,
) -> str:
    """Project nullable timing and pricing columns for historical DBs."""
    cols = {row[1] for row in conn.execute("PRAGMA table_info(request_log)").fetchall()}
    tables = {
        row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()
    }
    if "request_detail" not in tables:
        include_cost = False
    sql = _recent_cols(include_cost=include_cost)
    for name in (
        "idle_time_ms", "final_round_id", "request_elapsed_ms",
        "request_upload_ms", "response_headers_wait_ms",
        "response_body_first_byte_wait_ms", "ingress_protocol",
        "upstream_protocol", "upstream_transport", "proxy_name",
        "proxy_bytes_up", "proxy_bytes_down", "reasoning_effort", "fast_mode",
        "actual_service_tier", "usage_observed",
        "upstream_actual_model", "safety_review", "model_signal_conflict",
    ):
        if name not in cols:
            sql = sql.replace(name, f"NULL AS {name}")
    if "local_web_log" not in tables:
        sql = sql.replace(
            "(SELECT COUNT(*) FROM local_web_log lw WHERE lw.request_id=request_log.request_id) AS local_web_count",
            "0 AS local_web_count",
        )
    return sql


def _request_connect_sql(conn: sqlite3.Connection) -> str:
    """Return a read-only compatibility expression for historical bad values."""
    cols = {row[1] for row in conn.execute("PRAGMA table_info(request_log)").fetchall()}
    legacy = (
        "status='error' "
        "AND lower(COALESCE(error_message,'')) LIKE '%first byte timeout%' "
        "AND lower(COALESCE(error_message,'')) LIKE '%response header%'"
    )
    if "response_headers_wait_ms" in cols:
        legacy += " AND response_headers_wait_ms IS NULL"
    return f"CASE WHEN ({legacy}) THEN NULL ELSE connect_time_ms END"

def _aggregate_proxy_month(conn: sqlite3.Connection, since: float) -> list[dict]:
    """Return the existing per-month raw aggregates without changing their SQL."""
    request_cols = {
        row[1] for row in conn.execute("PRAGMA table_info(request_log)").fetchall()
    }
    tables = {
        row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()
    }
    batches: list[Any] = []

    # Modern rows are route-round facts. This attributes an immutable
    # attempt's tokens to the proxy that actually owned its terminal
    # round, rather than copying the root request's final proxy onto
    # every upstream call in a failover chain.
    proxy_cols: set[str] = set()
    route_stats_available = "proxy_chain" in tables
    if route_stats_available:
        proxy_cols = {
            row[1] for row in conn.execute(
                "PRAGMA table_info(proxy_chain)"
            ).fetchall()
        }
        route_stats_available = {
            "request_id", "proxy_name", "started_at",
        } <= proxy_cols

    if route_stats_available:
        retry_cols = (
            {
                row[1] for row in conn.execute(
                    "PRAGMA table_info(retry_chain)"
                ).fetchall()
            }
            if "retry_chain" in tables else set()
        )
        usage_cols = (
            {
                row[1] for row in conn.execute(
                    "PRAGMA table_info(upstream_attempt_usage)"
                ).fetchall()
            }
            if "upstream_attempt_usage" in tables else set()
        )
        can_join_retry = (
            "retry_chain" in tables
            and {"id", "final_round_id"} <= retry_cols
            and {"retry_attempt_id", "round_id"} <= proxy_cols
        )
        can_join_usage = (
            can_join_retry
            and "upstream_attempt_usage" in tables
            and {
                "id", "retry_attempt_id", "input_tokens",
                "output_tokens", "cache_creation_tokens",
                "cache_read_tokens",
            } <= usage_cols
        )
        can_join_root = (
            "final_round_id" in request_cols and "round_id" in proxy_cols
        )

        joins: list[str] = []
        if can_join_retry:
            joins.append(
                "LEFT JOIN retry_chain r ON r.id=pc.retry_attempt_id "
                        "AND r.final_round_id=pc.round_id"
            )
        if can_join_usage:
            joins.append(
                "LEFT JOIN upstream_attempt_usage a "
                        "ON a.retry_attempt_id=r.id"
            )
        if can_join_root:
            joins.append(
                "LEFT JOIN request_log q ON q.request_id=pc.request_id "
                        "AND q.final_round_id=pc.round_id"
            )
        else:
            joins.append("LEFT JOIN request_log q ON 1=0")

        def route_col(name: str) -> str:
            return f"pc.{name}" if name in proxy_cols else "NULL"

        def route_token(name: str) -> str:
            root = f"q.{name}" if name in request_cols else "0"
            if can_join_usage:
                return (
                    f"CASE WHEN a.id IS NOT NULL THEN a.{name} "
                            f"WHEN q.request_id IS NOT NULL THEN {root} ELSE 0 END"
                )
            return f"CASE WHEN q.request_id IS NOT NULL THEN {root} ELSE 0 END"

        outcome = route_col("outcome")
        error_detail = route_col("error_detail")
        raw_connect = route_col("connect_ms")
        first = route_col("first_byte_ms")
        idle = route_col("idle_ms")
        total = route_col("total_ms")
        bytes_up = route_col("bytes_up")
        bytes_down = route_col("bytes_down")
        legacy_header_timeout = (
            f"((lower(COALESCE({outcome},''))='first_byte_timeout' "
                    f"OR lower(COALESCE({error_detail},'')) "
                    f"LIKE '%first byte timeout%') "
                    f"AND lower(COALESCE({error_detail},'')) "
                    f"LIKE '%response header%' AND {total} IS NULL)"
        )
        connect = (
            f"CASE WHEN {legacy_header_timeout} THEN NULL "
                    f"ELSE {raw_connect} END"
        )
        route_rows = conn.execute(f"""
                    SELECT pc.proxy_name,
                           COUNT(*) AS requests,
                           SUM(CASE WHEN {outcome}='success'
                                    OR ({outcome}='open' AND q.status='success')
                                    THEN 1 ELSE 0 END) AS successes,
                           SUM(CASE WHEN {outcome} IS NOT NULL
                                        AND {outcome} NOT IN ('open','success')
                                    OR ({outcome}='open' AND q.status IN ('error','cancelled'))
                                    THEN 1 ELSE 0 END) AS failures,
                           COALESCE(SUM({route_token('input_tokens')}), 0) AS input_tokens,
                           COALESCE(SUM({route_token('output_tokens')}), 0) AS output_tokens,
                           COALESCE(SUM({route_token('cache_creation_tokens')}), 0) AS cache_creation_tokens,
                           COALESCE(SUM({route_token('cache_read_tokens')}), 0) AS cache_read_tokens,
                           COALESCE(SUM(COALESCE({bytes_up}, 0)), 0) AS bytes_up,
                           COALESCE(SUM(COALESCE({bytes_down}, 0)), 0) AS bytes_down,
                           SUM(CASE WHEN {connect} IS NOT NULL THEN {connect} ELSE 0 END) AS connect_sum,
                           SUM(CASE WHEN {connect} IS NOT NULL THEN 1 ELSE 0 END) AS connect_n,
                           SUM(CASE WHEN {first} IS NOT NULL THEN {first} ELSE 0 END) AS first_sum,
                           SUM(CASE WHEN {first} IS NOT NULL THEN 1 ELSE 0 END) AS first_n,
                           SUM(CASE WHEN {idle} IS NOT NULL THEN {idle} ELSE 0 END) AS idle_sum,
                           SUM(CASE WHEN {idle} IS NOT NULL THEN 1 ELSE 0 END) AS idle_n,
                           SUM(CASE WHEN {total} IS NOT NULL THEN {total} ELSE 0 END) AS total_sum,
                           SUM(CASE WHEN {total} IS NOT NULL THEN 1 ELSE 0 END) AS total_n
                    FROM proxy_chain pc
                    {' '.join(joins)}
                    WHERE pc.proxy_name IS NOT NULL
                      AND pc.proxy_name NOT IN ('', 'direct')
                      AND pc.started_at >= ?
                    GROUP BY pc.proxy_name
                """, (since,)).fetchall()
        batches.extend(route_rows)

    # Historical rows may predate route-round or attempt-ledger data.
    # Keep their original request-level projection, but exclude modern
    # requests already represented above so tokens/bytes are not doubled.
    connect_expr = _request_connect_sql(conn)
    idle_sum_expr = (
        "SUM(CASE WHEN idle_time_ms IS NOT NULL THEN idle_time_ms ELSE 0 END)"
        if "idle_time_ms" in request_cols else "0"
    )
    idle_n_expr = (
        "SUM(CASE WHEN idle_time_ms IS NOT NULL THEN 1 ELSE 0 END)"
        if "idle_time_ms" in request_cols else "0"
    )
    legacy_only = (
        "AND NOT EXISTS (SELECT 1 FROM proxy_chain pc_old "
                "WHERE pc_old.request_id=request_log.request_id)"
        if route_stats_available else ""
    )
    legacy_rows = conn.execute(f"""
                SELECT proxy_name,
                       COUNT(*) AS requests,
                       SUM(CASE WHEN status='success' THEN 1 ELSE 0 END) AS successes,
                       SUM(CASE WHEN status='error' THEN 1 ELSE 0 END) AS failures,
                       COALESCE(SUM(input_tokens), 0) AS input_tokens,
                       COALESCE(SUM(output_tokens), 0) AS output_tokens,
                       COALESCE(SUM(cache_creation_tokens), 0) AS cache_creation_tokens,
                       COALESCE(SUM(cache_read_tokens), 0) AS cache_read_tokens,
                       COALESCE(SUM(proxy_bytes_up), 0) AS bytes_up,
                       COALESCE(SUM(proxy_bytes_down), 0) AS bytes_down,
                       SUM(CASE WHEN {connect_expr} IS NOT NULL THEN {connect_expr} ELSE 0 END) AS connect_sum,
                       SUM(CASE WHEN {connect_expr} IS NOT NULL THEN 1 ELSE 0 END) AS connect_n,
                       SUM(CASE WHEN first_token_time_ms IS NOT NULL THEN first_token_time_ms ELSE 0 END) AS first_sum,
                       SUM(CASE WHEN first_token_time_ms IS NOT NULL THEN 1 ELSE 0 END) AS first_n,
                       {idle_sum_expr} AS idle_sum,
                       {idle_n_expr} AS idle_n,
                       SUM(CASE WHEN total_time_ms IS NOT NULL THEN total_time_ms ELSE 0 END) AS total_sum,
                       SUM(CASE WHEN total_time_ms IS NOT NULL THEN 1 ELSE 0 END) AS total_n
                FROM request_log
                WHERE proxy_name IS NOT NULL AND proxy_name != '' AND created_at >= ?
                  {legacy_only}
                GROUP BY proxy_name
            """, (since,)).fetchall()
    batches.extend(legacy_rows)

    return [dict(row) for row in batches]


_proxy_stats_cache_lock = threading.Lock()
_proxy_stats_sealed_cache: dict[str, tuple[tuple[Any, ...], tuple[dict, ...]]] = {}


def _reset_proxy_stats_cache_for_tests() -> None:
    with _proxy_stats_cache_lock:
        _proxy_stats_sealed_cache.clear()


def _proxy_stats_month_signature(path: str, conn: sqlite3.Connection) -> tuple[Any, ...]:
    return _sealed_read_signature(path, conn)

def _sealed_proxy_stats_month(path: str) -> list[dict]:
    """Reuse unchanged historical sums/counts, single-flight across TG/API reads."""
    with _proxy_stats_cache_lock:
        # The iterator's connection may have been opened before waiting for the
        # lock. Open our own snapshot after fingerprinting, so a replaced file
        # cannot label an old connection's rows with the replacement's identity.
        file_before_open = _file_stat_signature(path)
        conn = _open_readonly(path)
        try:
            before = _proxy_stats_month_signature(path, conn)
            stable_open = file_before_open == before[1] and before[1] is not None
            cached = _proxy_stats_sealed_cache.get(path)
            if stable_open and cached is not None and cached[0] == before:
                return [dict(row) for row in cached[1]]
            value = _aggregate_proxy_month(conn, 0.0)
            after = _proxy_stats_month_signature(path, conn)
            if stable_open and before == after:
                _proxy_stats_sealed_cache[path] = (
                    after, tuple(dict(row) for row in value),
                )
            else:
                # Late settlements or replacement during this read must cause
                # the next caller to recompute, not freeze a mixed snapshot.
                _proxy_stats_sealed_cache.pop(path, None)
            return value
        finally:
            conn.close()


def _proxy_stats_month(
    conn: sqlite3.Connection, since: float, sealed_paths: set[str],
) -> list[dict]:
    # Arbitrary time windows retain their exact uncached query semantics. This
    # also bounds the cache to one entry per historical file, not per timestamp.
    if since != 0.0:
        return _aggregate_proxy_month(conn, since)
    raw_path = next(
        (str(row[2]) for row in conn.execute("PRAGMA database_list").fetchall()
         if row[1] == "main"),
        "",
    )
    if not raw_path:
        return _aggregate_proxy_month(conn, since)
    path = str(Path(raw_path).resolve())
    current_path, _ = _current_db_path()
    if path == str(Path(current_path).resolve()):
        return _aggregate_proxy_month(conn, since)
    sealed_paths.add(path)
    return _sealed_proxy_stats_month(path)


def proxy_stats(limit: int = 20, since_ts: float | None = None) -> list[dict]:
    """Aggregate proxy usage stats across monthly log DBs.

    Unchanged historical months share a process-local cache for full-history
    reads. The current Beijing month and filtered reads are always fresh.

    Includes the requested proxy metrics:
      requests/successes/failures, tokens, connect/first-byte/idle/total
      sum+sample-count pairs and averages, plus proxied request/response bytes.
    """
    lim = max(1, int(limit or 20))
    since = 0.0 if since_ts is None else float(since_ts)
    acc: dict[str, dict] = {}
    sealed_paths: set[str] = set()
    if _log_dir is None or not os.path.isdir(_log_dir):
        return []

    for conn, close_fn in _iter_month_conns_all(since):
        try:
            batches = _proxy_stats_month(conn, since, sealed_paths)

            for r in batches:
                name = r["proxy_name"]
                if not name:
                    continue
                b = acc.setdefault(name, {
                    "proxy_name": name,
                    "requests": 0, "successes": 0, "failures": 0,
                    "input_tokens": 0, "output_tokens": 0,
                    "cache_creation_tokens": 0, "cache_read_tokens": 0,
                    "bytes_up": 0, "bytes_down": 0,
                    "connect_sum": 0, "connect_n": 0,
                    "first_sum": 0, "first_n": 0,
                    "idle_sum": 0, "idle_n": 0,
                    "total_sum": 0, "total_n": 0,
                })
                for k in ("requests", "successes", "failures", "input_tokens", "output_tokens",
                          "cache_creation_tokens", "cache_read_tokens", "bytes_up", "bytes_down",
                          "connect_sum", "connect_n", "first_sum", "first_n",
                          "idle_sum", "idle_n", "total_sum", "total_n"):
                    b[k] += int(r[k] or 0)
        except Exception as exc:
            raise HistoricalLogError(f"proxy_stats failed: {exc}") from exc
        finally:
            try:
                close_fn()
            except Exception:
                pass

    if since == 0.0:
        with _proxy_stats_cache_lock:
            for path in set(_proxy_stats_sealed_cache) - sealed_paths:
                _proxy_stats_sealed_cache.pop(path, None)

    out: list[dict] = []
    for b in acc.values():
        total_tokens = int(b["input_tokens"] + b["output_tokens"] +
                           b["cache_creation_tokens"] + b["cache_read_tokens"])
        total_bytes = int(b["bytes_up"] + b["bytes_down"])
        out.append({
            "proxy_name": b["proxy_name"],
            "requests": int(b["requests"]),
            "successes": int(b["successes"]),
            "failures": int(b["failures"]),
            "input_tokens": int(b["input_tokens"]),
            "output_tokens": int(b["output_tokens"]),
            "cache_creation_tokens": int(b["cache_creation_tokens"]),
            "cache_read_tokens": int(b["cache_read_tokens"]),
            "total_tokens": total_tokens,
            "bytes_up": int(b["bytes_up"]),
            "bytes_down": int(b["bytes_down"]),
            "total_bytes": total_bytes,
            "connect_sum_ms": int(b["connect_sum"]),
            "connect_sample_count": int(b["connect_n"]),
            "first_byte_sum_ms": int(b["first_sum"]),
            "first_byte_sample_count": int(b["first_n"]),
            "idle_sum_ms": int(b["idle_sum"]),
            "idle_sample_count": int(b["idle_n"]),
            "total_sum_ms": int(b["total_sum"]),
            "total_sample_count": int(b["total_n"]),
            "avg_connect_ms": int(b["connect_sum"] / b["connect_n"]) if b["connect_n"] else 0,
            "avg_first_byte_ms": int(b["first_sum"] / b["first_n"]) if b["first_n"] else 0,
            "avg_idle_ms": int(b["idle_sum"] / b["idle_n"]) if b["idle_n"] else 0,
            "avg_total_ms": int(b["total_sum"] / b["total_n"]) if b["total_n"] else 0,
        })
    out.sort(key=lambda x: (x["requests"], x["total_bytes"]), reverse=True)
    return out[:lim]


# ─── 每秒生成 tokens (TPS) 的 SQL 片段 ─────────────────────────────
# 口径：成功请求；stream 有 first_token_time_ms 时取生成阶段（total-first）；
#      非 stream 回退整体耗时。聚合用"加权平均"= Σtokens / Σdenom_ms × 1000。
_TPS_COND = (
    "status='success' AND output_tokens > 0 AND ("
    "(is_stream=1 AND first_token_time_ms IS NOT NULL "
    "AND total_time_ms > first_token_time_ms) "
    "OR (is_stream=0 AND total_time_ms > 0))"
)
_TPS_DENOM_MS_EXPR = (
    "CASE WHEN is_stream=1 AND first_token_time_ms IS NOT NULL "
    "AND total_time_ms > first_token_time_ms "
    "THEN (total_time_ms - first_token_time_ms) "
    "ELSE total_time_ms END"
)
_TPS_VALUE_EXPR = f"(output_tokens*1000.0 / {_TPS_DENOM_MS_EXPR})"


def _tps_agg_sql() -> str:
    """返回 4 列聚合 SQL：tps_num_tokens / tps_denom_ms / max_tps / min_tps。
    调用方把它塞进 SELECT 列表里。"""
    return (
        f"SUM(CASE WHEN {_TPS_COND} THEN output_tokens ELSE 0 END) AS tps_num_tokens,\n"
        f"SUM(CASE WHEN {_TPS_COND} THEN {_TPS_DENOM_MS_EXPR} ELSE 0 END) AS tps_denom_ms,\n"
        f"MAX(CASE WHEN {_TPS_COND} THEN {_TPS_VALUE_EXPR} ELSE NULL END) AS max_tps,\n"
        f"MIN(CASE WHEN {_TPS_COND} THEN {_TPS_VALUE_EXPR} ELSE NULL END) AS min_tps"
    )


def _merge_tps(agg: dict, row) -> None:
    """把单条 SQL row 的 tps 聚合合并到 agg（跨月累加）。
    agg 维持 num_tokens / denom_ms / max_tps / min_tps 四个键。"""
    agg["tps_num_tokens"] = (agg.get("tps_num_tokens") or 0) + int(row["tps_num_tokens"] or 0)
    agg["tps_denom_ms"] = (agg.get("tps_denom_ms") or 0) + int(row["tps_denom_ms"] or 0)
    mt = row["max_tps"]
    if mt is not None:
        cur = agg.get("max_tps")
        agg["max_tps"] = float(mt) if cur is None else max(float(cur), float(mt))
    mn = row["min_tps"]
    if mn is not None:
        cur = agg.get("min_tps")
        agg["min_tps"] = float(mn) if cur is None else min(float(cur), float(mn))


def _finalize_tps(agg: dict) -> dict:
    """把 tps 聚合结构 finalize 为 {avg_tps, max_tps, min_tps}。"""
    denom = int(agg.get("tps_denom_ms") or 0)
    num = int(agg.get("tps_num_tokens") or 0)
    avg = (num * 1000.0 / denom) if denom > 0 else None
    return {
        "avg_tps": avg,
        "max_tps": agg.get("max_tps"),
        "min_tps": agg.get("min_tps"),
    }


def _recent_logs_where(
    channel_key: str | None = None,
    model: str | None = None,
    status: str | None = None,
    api_keys: list[str] | None = None,
    models: list[str] | None = None,
    channel_keys: list[str] | None = None,
) -> tuple[str, list]:
    conds, vals = [], []
    if channel_key:
        conds.append("final_channel_key=?"); vals.append(channel_key)
    if model:
        conds.append("(requested_model=? OR final_model=?)"); vals.extend([model, model])
    if status:
        conds.append("status=?"); vals.append(status)
    api_keys = [str(x) for x in (api_keys or []) if str(x)]
    if api_keys:
        conds.append("api_key_name IN (" + ",".join(["?"] * len(api_keys)) + ")")
        vals.extend(api_keys)
    models = [str(x) for x in (models or []) if str(x)]
    if models:
        placeholders = ",".join(["?"] * len(models))
        conds.append(f"(requested_model IN ({placeholders}) OR final_model IN ({placeholders}))")
        vals.extend(models)
        vals.extend(models)
    channel_keys = [str(x) for x in (channel_keys or []) if str(x)]
    if channel_keys:
        conds.append("final_channel_key IN (" + ",".join(["?"] * len(channel_keys)) + ")")
        vals.extend(channel_keys)
    where = ("WHERE " + " AND ".join(conds)) if conds else ""
    return where, vals


def _is_response_header_first_byte_timeout(outcome: object, error_detail: object) -> bool:
    """Identify the historical branch that mislabeled header wait as connect.

    Text/outcome, rather than a numeric threshold, is used so a legitimate slow
    connection is never discarded merely because it took about 90 seconds.
    """
    outcome_text = str(outcome or "").strip().lower()
    detail_text = str(error_detail or "").strip().lower()
    return (
        (outcome_text == "first_byte_timeout" or "first byte timeout" in detail_text)
        and "response header" in detail_text
    )


def compatible_connect_ms(
    connect_ms: object,
    *,
    outcome: object,
    error_detail: object,
    stage_timing_present: bool,
):
    """Return a connect sample only when it is not the identifiable legacy bug.

    Old response-header timeout rows have the precise timeout outcome/message but
    no newly-added stage timing.  New rows carry a measured header-wait (or proxy
    attempt total), so a real slow connect is retained.  No numeric cutoff is
    used.  This helper is also used at the live scorer boundary as defense in
    depth; it never rewrites a persisted row.
    """
    if not stage_timing_present and _is_response_header_first_byte_timeout(outcome, error_detail):
        return None
    return connect_ms


def _sanitize_request_timing(row: object) -> dict:
    item = dict(row)  # sqlite3.Row or an ordinary mapping
    item["connect_time_ms"] = compatible_connect_ms(
        item.get("connect_time_ms"),
        outcome=item.get("status"),
        error_detail=item.get("error_message"),
        stage_timing_present=item.get("response_headers_wait_ms") is not None,
    )
    return item


def _sanitize_retry_timing(row: object) -> dict:
    item = dict(row)
    item["connect_ms"] = compatible_connect_ms(
        item.get("connect_ms"),
        outcome=item.get("outcome"),
        error_detail=item.get("error_detail"),
        stage_timing_present=item.get("response_headers_wait_ms") is not None,
    )
    return item


def _sanitize_proxy_timing(row: object) -> dict:
    item = dict(row)
    item["connect_ms"] = compatible_connect_ms(
        item.get("connect_ms"),
        outcome=item.get("outcome"),
        error_detail=item.get("error_detail"),
        stage_timing_present=item.get("total_ms") is not None,
    )
    return item


_MANAGEMENT_TEXT_BATCH_SIZE = 128


def _management_logs_where(
    *,
    statuses: list[str] | None,
    api_keys: list[str] | None,
    models: list[str] | None,
    channel_keys: list[str] | None,
    protocols: list[str] | None,
    started_at: float | None,
    ended_at: float | None,
    available_columns: set[str] | None = None,
) -> tuple[str, list[Any]]:
    """Build the trusted structured predicate for the Management log list.

    Historical databases are opened read-only and may predate nullable fields
    such as ``ingress_protocol``.  A filter on an absent field cannot match that
    month; it must not trigger a migration or silently broaden the predicate.
    """

    conditions: list[str] = []
    values: list[Any] = []

    def has_column(column: str) -> bool:
        return available_columns is None or column in available_columns

    def add_values(column: str, raw_values: list[str] | None) -> None:
        normalized = [str(value) for value in (raw_values or []) if str(value)]
        if not normalized:
            return
        if not has_column(column):
            conditions.append("0")
            return
        conditions.append(f"{column} IN ({','.join('?' for _ in normalized)})")
        values.extend(normalized)

    add_values("status", statuses)
    add_values("api_key_name", api_keys)
    normalized_models = [str(value) for value in (models or []) if str(value)]
    if normalized_models:
        model_columns = [
            column for column in ("requested_model", "final_model")
            if has_column(column)
        ]
        if not model_columns:
            conditions.append("0")
        else:
            placeholders = ",".join("?" for _ in normalized_models)
            conditions.append("(" + " OR ".join(
                f"{column} IN ({placeholders})" for column in model_columns
            ) + ")")
            for _column in model_columns:
                values.extend(normalized_models)
    add_values("final_channel_key", channel_keys)
    add_values("ingress_protocol", protocols)
    if started_at is not None:
        if has_column("created_at"):
            conditions.append("created_at>=?")
            values.append(float(started_at))
        else:
            conditions.append("0")
    if ended_at is not None:
        if has_column("created_at"):
            conditions.append("created_at<=?")
            values.append(float(ended_at))
        else:
            conditions.append("0")
    return (("WHERE " + " AND ".join(conditions)) if conditions else ""), values


def _casefold_collation(left: object, right: object) -> int:
    a = str(left or "").casefold()
    b = str(right or "").casefold()
    return (a > b) - (a < b)


def _management_candidate_tie_order(
    conn: sqlite3.Connection,
    *,
    projection: str,
    statuses: list[str] | None,
    api_keys: list[str] | None,
    models: list[str] | None,
    channel_keys: list[str] | None,
) -> str:
    """Return the actual frozen recent_logs() order for equal timestamps.

    The frozen selector pushed only one status (but every API-key, model and
    channel filter) into ``recent_logs()``.  Ask this connection's planner about
    that exact projected, descending and bounded candidate statement so
    persistent ``sqlite_stat1`` data participates without reading any log row.
    """

    clean_statuses = [str(value) for value in (statuses or []) if str(value)]
    where, values = _recent_logs_where(
        status=clean_statuses[0] if len(clean_statuses) == 1 else None,
        api_keys=api_keys,
        models=models,
        channel_keys=channel_keys,
    )
    plan = conn.execute(
        f"EXPLAIN QUERY PLAN SELECT {projection} FROM request_log {where} "
        "ORDER BY created_at DESC LIMIT ? OFFSET ?",
        values + [1, 0],
    ).fetchall()
    details = [str(row[3]) for row in plan]
    request_steps = [
        detail for detail in details
        if re.match(r"^(?:SEARCH|SCAN) request_log(?: |$)", detail)
    ]
    if len(request_steps) != 1:
        raise RuntimeError(
            "unsupported frozen recent_logs query plan: " + " | ".join(details)
        )

    request_step = request_steps[0]
    uses_temp_sort = any(
        "USE TEMP B-TREE FOR ORDER BY" in detail for detail in details
    )
    index_orders = {
        "idx_log_created": "id DESC",
        "idx_log_status": "status ASC, id ASC",
        "idx_log_apikey": "api_key_name ASC, id ASC",
        "idx_log_channel": "final_channel_key ASC, id ASC",
    }
    selected = [
        (index, order)
        for index, order in index_orders.items()
        if re.search(
            rf"\bUSING (?:COVERING )?INDEX {re.escape(index)}\b",
            request_step,
        )
    ]
    if len(selected) == 1:
        index, order = selected[0]
        expected_temp_sort = index != "idx_log_created"
        if uses_temp_sort == expected_temp_sort:
            return order
    elif (
        not selected
        and re.fullmatch(r"SCAN request_log", request_step)
        and uses_temp_sort
    ):
        # A forward rowid table scan feeds SQLite's stable created_at sorter.
        return "id ASC"

    # An automatic/custom/multi-index plan has no tie order represented by the
    # supported schema mapping.  Fail closed instead of inventing another
    # planner model and silently returning different page members.
    raise RuntimeError(
        "unsupported frozen recent_logs query plan: " + " | ".join(details)
    )


def _management_logs_order(
    sort: str,
    descending: bool,
    *,
    candidate_tie_order: str = "id DESC",
) -> str:
    direction = "DESC" if descending else "ASC"
    if sort == "status":
        primary = "COALESCE(status,'')"
    elif sort == "latency":
        primary = "COALESCE(total_time_ms,0)"
    elif sort == "model":
        primary = (
            "CASE WHEN requested_model IS NULL OR requested_model='' "
            "THEN COALESCE(final_model,'') ELSE requested_model END "
            "COLLATE PARROT_CASEFOLD"
        )
    else:
        primary = "created_at"
    # The old Python selector was stable over recent_logs(created_at DESC).
    # Preserve the actual candidate scan's tie order rather than imposing one
    # id direction on both indexed-filter and created-at-index paths.
    if primary == "created_at":
        return f"created_at {direction}, {candidate_tie_order}"
    return f"{primary} {direction}, created_at DESC, {candidate_tie_order}"


def _management_text_matches(row: dict[str, Any], query: str) -> bool:
    needle = query.casefold()
    return any(
        needle in str(row.get(name) or "").casefold()
        for name in (
            "request_id", "requested_model", "final_model",
            "final_channel_key", "api_key_name", "error_message",
        )
    )


def _management_log_sources() -> list[tuple[str, str | None, bool]]:
    """Return every retained strict monthly log file and the live current DB.

    The ``None`` path is only a compatibility seam for isolated in-memory tests
    that replace ``_get_conn`` before calling ``init``.  Production paths always
    use strict, validated ``YYYY-MM.db`` names from ``_monthly_log_files``.
    """

    if _log_dir is None:
        return [("", None, True)]
    current = _db_ref_for_timestamp()
    sources = [
        (month, path, path == current.path)
        for month, path in _monthly_log_files()
    ]
    if not any(path == current.path for _month, path, _live in sources):
        sources.append((current.month, current.path, True))
    return sorted(sources, key=lambda item: item[0])


def _open_management_log_source(
    source: tuple[str, str | None, bool],
) -> tuple[sqlite3.Connection, bool]:
    _month, path, live = source
    if live or path is None:
        return _get_conn(), False
    return _open_readonly(path), True


def _management_query_parts(
    conn: sqlite3.Connection,
    *,
    statuses: list[str] | None,
    api_keys: list[str] | None,
    models: list[str] | None,
    channel_keys: list[str] | None,
    protocols: list[str] | None,
    started_at: float | None,
    ended_at: float | None,
    sort: str,
    descending: bool,
) -> tuple[str, list[Any], str, str]:
    conn.create_collation("PARROT_CASEFOLD", _casefold_collation)
    columns = _table_columns(conn, "request_log")
    where, values = _management_logs_where(
        statuses=statuses,
        api_keys=api_keys,
        models=models,
        channel_keys=channel_keys,
        protocols=protocols,
        started_at=started_at,
        ended_at=ended_at,
        available_columns=columns,
    )
    projection = _compatible_recent_cols(conn)
    tie_order = _management_candidate_tie_order(
        conn,
        projection=projection,
        statuses=statuses,
        api_keys=api_keys,
        models=models,
        channel_keys=channel_keys,
    )
    order = _management_logs_order(
        sort, bool(descending), candidate_tie_order=tie_order,
    )
    return where, values, projection, order


@contextmanager
def _management_search_snapshot(conn: sqlite3.Connection):
    # SAVEPOINT also works when a caller already owns a transaction. RELEASE
    # never commits that outer transaction; this helper executes only reads.
    conn.execute("SAVEPOINT parrot_management_search")
    try:
        yield
    finally:
        conn.execute("RELEASE SAVEPOINT parrot_management_search")


_MANAGEMENT_SEARCH_COLS = (
    "request_id, created_at, api_key_name, requested_model, final_model, "
    "final_channel_key, error_message, status, total_time_ms"
)


def _management_hydrate_page(
    conn: sqlite3.Connection, projection: str, request_ids: list[str],
) -> dict[str, dict]:
    """Read display-only facts for at most the selected page, retaining order outside SQL."""
    rows: dict[str, dict] = {}
    for start in range(0, len(request_ids), 256):
        batch = request_ids[start:start + 256]
        placeholders = ",".join("?" for _ in batch)
        for row in conn.execute(
            f"SELECT {projection} FROM request_log WHERE request_id IN ({placeholders})",
            batch,
        ).fetchall():
            rows[str(row["request_id"])] = _sanitize_request_timing(row)
    if any(request_id not in rows for request_id in request_ids):
        raise HistoricalLogError("selected search page changed within its read snapshot")
    return rows


def _management_logs_page_one(
    conn: sqlite3.Connection,
    *,
    statuses: list[str] | None,
    api_keys: list[str] | None,
    models: list[str] | None,
    channel_keys: list[str] | None,
    protocols: list[str] | None,
    query: str | None,
    started_at: float | None,
    ended_at: float | None,
    sort: str,
    descending: bool,
    size: int,
    offset: int,
) -> tuple[list[dict], int]:
    """Keep the frozen one-month query plan and page boundaries unchanged."""

    where, values, projection, order = _management_query_parts(
        conn,
        statuses=statuses,
        api_keys=api_keys,
        models=models,
        channel_keys=channel_keys,
        protocols=protocols,
        started_at=started_at,
        ended_at=ended_at,
        sort=sort,
        descending=descending,
    )
    if not query:
        count_row = conn.execute(
            f"SELECT COUNT(*) AS n FROM request_log {where}", values,
        ).fetchone()
        cursor = conn.execute(
            f"SELECT {projection} FROM request_log {where} "
            f"ORDER BY {order} LIMIT ? OFFSET ?",
            values + [size, offset],
        )
        return (
            [_sanitize_request_timing(row) for row in cursor.fetchall()],
            int(count_row["n"] or 0) if count_row else 0,
        )

    with _management_search_snapshot(conn):
        cursor = conn.execute(
            f"SELECT {_MANAGEMENT_SEARCH_COLS} FROM request_log {where} ORDER BY {order}", values,
        )
        matched = 0
        page_ids: list[str] = []
        while True:
            batch = cursor.fetchmany(_MANAGEMENT_TEXT_BATCH_SIZE)
            if not batch:
                break
            for raw in batch:
                row = _sanitize_request_timing(raw)
                if not _management_text_matches(row, query):
                    continue
                if offset <= matched < offset + size:
                    page_ids.append(str(row["request_id"]))
                matched += 1
        hydrated = _management_hydrate_page(conn, projection, page_ids)
        return [hydrated[request_id] for request_id in page_ids], matched


def _management_stream(cursor: sqlite3.Cursor):
    """Yield a sorted SQLite cursor with bounded Python memory."""

    while True:
        batch = cursor.fetchmany(_MANAGEMENT_TEXT_BATCH_SIZE)
        if not batch:
            return
        for row in batch:
            yield _sanitize_request_timing(row)


def _management_scalar_compare(left: Any, right: Any) -> int:
    try:
        return (left > right) - (left < right)
    except TypeError:
        a = str(left or "")
        b = str(right or "")
        return (a > b) - (a < b)


def _management_merge_value(row: dict[str, Any], sort: str) -> Any:
    if sort == "status":
        return str(row.get("status") or "")
    if sort == "latency":
        return row.get("total_time_ms") or 0
    if sort == "model":
        return str(
            row.get("requested_model") or row.get("final_model") or ""
        ).casefold()
    return row.get("created_at") or 0


def _management_merge_compare(
    left: tuple[dict[str, Any], str],
    right: tuple[dict[str, Any], str],
    *,
    sort: str,
    descending: bool,
) -> int:
    """Compare heads from per-month frozen orders for a global stable merge."""

    left_row, left_month = left
    right_row, right_month = right
    primary = _management_scalar_compare(
        _management_merge_value(left_row, sort),
        _management_merge_value(right_row, sort),
    )
    if primary:
        return -primary if descending else primary
    if sort != "createdAt":
        created = _management_scalar_compare(
            left_row.get("created_at") or 0,
            right_row.get("created_at") or 0,
        )
        if created:
            return -created
    # Separate monthly rowids can collide.  The month is a deterministic final
    # cross-file tie-break; within each file the cursor retains the exact frozen
    # planner-derived id/index order.
    month_order = _management_scalar_compare(left_month, right_month)
    return -month_order


def _management_text_projection(conn: sqlite3.Connection) -> str:
    columns = _table_columns(conn, "request_log")
    if "request_id" not in columns:
        raise sqlite3.OperationalError("request_log.request_id is required")
    return ", ".join(
        name if name in columns else f"NULL AS {name}"
        for name in (
            "request_id", "requested_model", "final_model",
            "final_channel_key", "api_key_name", "error_message",
        )
    )


def _management_count_on_conn(
    conn: sqlite3.Connection,
    *,
    statuses: list[str] | None,
    api_keys: list[str] | None,
    models: list[str] | None,
    channel_keys: list[str] | None,
    protocols: list[str] | None,
    query: str | None,
    started_at: float | None,
    ended_at: float | None,
) -> int:
    columns = _table_columns(conn, "request_log")
    where, values = _management_logs_where(
        statuses=statuses,
        api_keys=api_keys,
        models=models,
        channel_keys=channel_keys,
        protocols=protocols,
        started_at=started_at,
        ended_at=ended_at,
        available_columns=columns,
    )
    if not query:
        row = conn.execute(
            f"SELECT COUNT(*) AS n FROM request_log {where}", values,
        ).fetchone()
        return int(row["n"] or 0) if row else 0
    cursor = conn.execute(
        f"SELECT {_management_text_projection(conn)} FROM request_log {where}",
        values,
    )
    total = 0
    while True:
        batch = cursor.fetchmany(_MANAGEMENT_TEXT_BATCH_SIZE)
        if not batch:
            return total
        total += sum(
            1 for row in batch if _management_text_matches(dict(row), query)
        )


def management_logs_count(
    *,
    statuses: list[str] | None = None,
    api_keys: list[str] | None = None,
    models: list[str] | None = None,
    channel_keys: list[str] | None = None,
    protocols: list[str] | None = None,
    query: str | None = None,
    started_at: float | None = None,
    ended_at: float | None = None,
) -> int:
    """Count matching Management logs across all strict retained month DBs."""

    total = 0
    for source in _management_log_sources():
        conn, close = _open_management_log_source(source)
        try:
            total += _management_count_on_conn(
                conn,
                statuses=statuses,
                api_keys=api_keys,
                models=models,
                channel_keys=channel_keys,
                protocols=protocols,
                query=query,
                started_at=started_at,
                ended_at=ended_at,
            )
        except sqlite3.Error as exc:
            month, _path, live = source
            if live:
                raise
            raise HistoricalLogError(
                f"management log count failed for {month}.db: {exc}"
            ) from exc
        finally:
            if close:
                conn.close()
    return total


def management_logs_page(
    *,
    statuses: list[str] | None = None,
    api_keys: list[str] | None = None,
    models: list[str] | None = None,
    channel_keys: list[str] | None = None,
    protocols: list[str] | None = None,
    query: str | None = None,
    started_at: float | None = None,
    ended_at: float | None = None,
    sort: str = "createdAt",
    descending: bool = True,
    page: int = 1,
    page_size: int = 50,
) -> tuple[list[dict], int]:
    """Return a globally sorted Management page across retained month DBs.

    Structured counts remain SQL aggregates.  Each month supplies at most the
    requested global prefix for ordinary pages, and a heap merges those sorted
    cursors.  Unicode free-text search must inspect all matching candidates to
    report an exact total, but does so in bounded batches without materializing
    the complete result set in Python.
    """

    size = max(1, int(page_size or 50))
    offset = max(0, (max(1, int(page or 1)) - 1) * size)
    sources = _management_log_sources()
    if len(sources) == 1:
        source = sources[0]
        conn, close = _open_management_log_source(source)
        try:
            return _management_logs_page_one(
                conn,
                statuses=statuses,
                api_keys=api_keys,
                models=models,
                channel_keys=channel_keys,
                protocols=protocols,
                query=query,
                started_at=started_at,
                ended_at=ended_at,
                sort=sort,
                descending=descending,
                size=size,
                offset=offset,
            )
        except sqlite3.Error as exc:
            month, _path, live = source
            if live:
                raise
            raise HistoricalLogError(
                f"management log page failed for {month}.db: {exc}"
            ) from exc
        finally:
            if close:
                conn.close()

    opened: list[tuple[sqlite3.Connection, bool]] = []
    snapshots = ExitStack()
    search_sources: dict[str, tuple[sqlite3.Connection, str]] = {}
    page_refs: list[tuple[str, str]] = []
    heap: list[tuple[Any, int, dict[str, Any], str, Any]] = []
    key_factory = cmp_to_key(lambda left, right: _management_merge_compare(
        left, right, sort=sort, descending=bool(descending),
    ))
    total = 0
    serial = 0
    target = offset + size
    try:
        for source in sources:
            month, _path, _live = source
            conn, close = _open_management_log_source(source)
            opened.append((conn, close))
            if query:
                snapshots.enter_context(_management_search_snapshot(conn))
            where, values, projection, order = _management_query_parts(
                conn,
                statuses=statuses,
                api_keys=api_keys,
                models=models,
                channel_keys=channel_keys,
                protocols=protocols,
                started_at=started_at,
                ended_at=ended_at,
                sort=sort,
                descending=descending,
            )
            parameters = list(values)
            limit = ""
            if not query:
                count_row = conn.execute(
                    f"SELECT COUNT(*) AS n FROM request_log {where}", values,
                ).fetchone()
                total += int(count_row["n"] or 0) if count_row else 0
                limit = " LIMIT ?"
                parameters.append(target)
            if query:
                search_sources[month] = (conn, projection)
            candidate_projection = _MANAGEMENT_SEARCH_COLS if query else projection
            cursor = conn.execute(
                f"SELECT {candidate_projection} FROM request_log {where} "
                f"ORDER BY {order}{limit}",
                parameters,
            )
            stream = iter(_management_stream(cursor))
            first = next(stream, None)
            if first is not None:
                serial += 1
                heapq.heappush(
                    heap,
                    (key_factory((first, month)), serial, first, month, stream),
                )

        matched = 0
        page_rows: list[dict] = []
        while heap:
            _key, _seq, row, month, stream = heapq.heappop(heap)
            if not query or _management_text_matches(row, query):
                if offset <= matched < target:
                    page_rows.append(row)
                    if query:
                        page_refs.append((month, str(row["request_id"])))
                matched += 1
            following = next(stream, None)
            if following is not None:
                serial += 1
                heapq.heappush(
                    heap,
                    (key_factory((following, month)), serial, following, month, stream),
                )
            if not query and matched >= target:
                break
        if query:
            hydrated = {
                month: _management_hydrate_page(
                    conn, projection,
                    [request_id for source_month, request_id in page_refs if source_month == month],
                )
                for month, (conn, projection) in search_sources.items()
            }
            page_rows = [hydrated[month][request_id] for month, request_id in page_refs]
        return page_rows, matched if query else total
    except sqlite3.Error as exc:
        raise HistoricalLogError(f"management log page failed: {exc}") from exc
    finally:
        try:
            snapshots.close()
        finally:
            for conn, close in opened:
                if close:
                    try:
                        conn.close()
                    except Exception:
                        pass


def management_log_rows(
    request_ids: list[str], *, month: str | None = None,
) -> list[dict[str, Any]]:
    """Read exact list-projection rows for known IDs from one monthly DB.

    Rows are identical to ``management_logs_page`` items (same projection and
    timing sanitation), so callers can reuse the list DTO mapping. Used by the
    live event stream off the request path; never migrates a sealed month.
    """

    ids = list(dict.fromkeys(str(value) for value in request_ids if value))
    if not ids:
        return []
    close = False
    if _log_dir is None:
        conn = _get_conn()
    else:
        current = _db_ref_for_timestamp()
        if month and month != current.month:
            conn = _get_conn_for_month(month)
            if conn is None:
                return []
            close = True
        else:
            conn = _get_conn()
    try:
        projection = _compatible_recent_cols(conn)
        rows: list[dict[str, Any]] = []
        for start in range(0, len(ids), 256):
            batch = ids[start:start + 256]
            placeholders = ",".join("?" for _ in batch)
            rows.extend(
                _sanitize_request_timing(row)
                for row in conn.execute(
                    f"SELECT {projection} FROM request_log "
                    f"WHERE request_id IN ({placeholders})",
                    batch,
                ).fetchall()
            )
        return rows
    finally:
        if close:
            conn.close()


def _management_filter_options_on_conn(
    conn: sqlite3.Connection,
) -> dict[str, dict[str, int]]:
    columns = _table_columns(conn, "request_log")
    if "request_id" not in columns:
        raise sqlite3.OperationalError("request_log.request_id is required")
    fields = {
        "apiKeys": "api_key_name",
        "channels": "final_channel_key",
        "statuses": "status",
        "protocols": "ingress_protocol",
    }
    result: dict[str, dict[str, int]] = {name: {} for name in fields}
    for public, column in fields.items():
        if column not in columns:
            continue
        rows = conn.execute(
            f"""SELECT {column} AS value, COUNT(*) AS count
                  FROM request_log
                 WHERE {column} IS NOT NULL AND {column}!=''
                 GROUP BY {column}
                 ORDER BY count DESC, value ASC"""
        ).fetchall()
        result[public] = {
            str(row["value"]): int(row["count"] or 0) for row in rows
        }

    model_queries: list[str] = []
    if "requested_model" in columns:
        model_queries.append(
            "SELECT requested_model AS value, COUNT(*) AS count "
            "FROM request_log WHERE requested_model IS NOT NULL "
            "AND requested_model!='' GROUP BY requested_model"
        )
    if "final_model" in columns:
        distinct_from_requested = (
            " AND (requested_model IS NULL OR requested_model='' "
            "OR final_model!=requested_model)"
            if "requested_model" in columns else ""
        )
        model_queries.append(
            "SELECT final_model AS value, COUNT(*) AS count "
            "FROM request_log WHERE final_model IS NOT NULL "
            f"AND final_model!=''{distinct_from_requested} GROUP BY final_model"
        )
    result["models"] = {}
    if model_queries:
        model_rows = conn.execute(
            "SELECT value, SUM(count) AS count FROM ("
            + " UNION ALL ".join(model_queries)
            + ") GROUP BY value ORDER BY count DESC, value ASC"
        ).fetchall()
        result["models"] = {
            str(row["value"]): int(row["count"] or 0) for row in model_rows
        }
    return result


_filter_options_cache_lock = threading.Lock()
_filter_options_sealed_cache: dict[str, tuple[tuple[Any, ...], dict]] = {}


def _reset_filter_options_cache_for_tests() -> None:
    with _filter_options_cache_lock:
        _filter_options_sealed_cache.clear()


def _sealed_filter_options_month(path: str) -> dict[str, dict[str, int]]:
    with _filter_options_cache_lock:
        file_before_open = _file_stat_signature(path)
        conn = _open_readonly(path)
        try:
            before = _sealed_read_signature(path, conn)
            stable_open = file_before_open == before[1] and before[1] is not None
            cached = _filter_options_sealed_cache.get(path)
            if stable_open and cached is not None and cached[0] == before:
                return copy.deepcopy(cached[1])
            value = _management_filter_options_on_conn(conn)
            after = _sealed_read_signature(path, conn)
            if stable_open and before == after:
                _filter_options_sealed_cache[path] = (after, copy.deepcopy(value))
            else:
                _filter_options_sealed_cache.pop(path, None)
            return value
        finally:
            conn.close()


def management_log_filter_options() -> dict[str, list[dict[str, Any]]]:
    """Aggregate filter option counts across every retained strict month DB."""

    aggregate: dict[str, dict[str, int]] = {
        "apiKeys": {}, "channels": {}, "statuses": {}, "protocols": {},
        "models": {},
    }
    sealed_paths: set[str] = set()
    for source in _management_log_sources():
        conn, close = _open_management_log_source(source)
        try:
            if source[2] or source[1] is None:
                partial = _management_filter_options_on_conn(conn)
            else:
                sealed_paths.add(source[1])
                partial = _sealed_filter_options_month(source[1])
            for public, values in partial.items():
                target = aggregate[public]
                for value, count in values.items():
                    target[value] = target.get(value, 0) + count
        except sqlite3.Error as exc:
            month, _path, live = source
            if live:
                raise
            raise HistoricalLogError(
                f"management log filter options failed for {month}.db: {exc}"
            ) from exc
        finally:
            if close:
                conn.close()
    with _filter_options_cache_lock:
        for path in set(_filter_options_sealed_cache) - sealed_paths:
            _filter_options_sealed_cache.pop(path, None)
    return {
        public: [
            {"value": value, "count": count}
            for value, count in sorted(
                values.items(), key=lambda item: (-item[1], item[0]),
            )
        ]
        for public, values in aggregate.items()
    }


def recent_logs(
    limit: int = 20,
    channel_key: str | None = None,
    model: str | None = None,
    status: str | None = None,
    offset: int = 0,
    api_keys: list[str] | None = None,
    models: list[str] | None = None,
    channel_keys: list[str] | None = None,
) -> list[dict]:
    where, vals = _recent_logs_where(
        channel_key, model, status,
        api_keys=api_keys, models=models, channel_keys=channel_keys,
    )
    lim = max(1, int(limit or 20))
    off = max(0, int(offset or 0))
    conn = _get_conn()
    sql = f"SELECT {_compatible_recent_cols(conn)} FROM request_log {where} ORDER BY created_at DESC LIMIT ? OFFSET ?"
    vals.extend([lim, off])
    rows = conn.execute(sql, vals).fetchall()
    return [_sanitize_request_timing(r) for r in rows]


def recent_logs_count(
    channel_key: str | None = None,
    model: str | None = None,
    status: str | None = None,
    api_keys: list[str] | None = None,
    models: list[str] | None = None,
    channel_keys: list[str] | None = None,
) -> int:
    where, vals = _recent_logs_where(
        channel_key, model, status,
        api_keys=api_keys, models=models, channel_keys=channel_keys,
    )
    row = _get_conn().execute(f"SELECT COUNT(*) AS n FROM request_log {where}", vals).fetchone()
    return int(row["n"] or 0) if row else 0


def recent_log_values(kind: str, limit: int = 120) -> list[str]:
    """Distinct recent values for log filters (current month)."""
    lim = max(1, min(int(limit or 120), 500))
    if kind == "apikey":
        sql = """SELECT api_key_name AS v, COUNT(*) AS n FROM request_log
                 WHERE api_key_name IS NOT NULL AND api_key_name != ''
                 GROUP BY api_key_name ORDER BY n DESC, v ASC LIMIT ?"""
        vals = (lim,)
    elif kind == "model":
        sql = """SELECT v, COUNT(*) AS n FROM (
                   SELECT requested_model AS v FROM request_log
                    WHERE requested_model IS NOT NULL AND requested_model != ''
                   UNION ALL
                   SELECT final_model AS v FROM request_log
                    WHERE final_model IS NOT NULL AND final_model != ''
                 ) GROUP BY v ORDER BY n DESC, v ASC LIMIT ?"""
        vals = (lim,)
    elif kind == "channel":
        sql = """SELECT final_channel_key AS v, COUNT(*) AS n FROM request_log
                 WHERE final_channel_key IS NOT NULL AND final_channel_key != ''
                 GROUP BY final_channel_key ORDER BY n DESC, v ASC LIMIT ?"""
        vals = (lim,)
    else:
        return []
    rows = _get_conn().execute(sql, vals).fetchall()
    return [str(r["v"] or "") for r in rows if str(r["v"] or "")]


def log_detail(request_id: str) -> dict:
    conn = _get_conn()
    log_row = conn.execute(
        "SELECT * FROM request_log WHERE request_id=?",
        (request_id,),
    ).fetchone()
    # The live month connection always ran _ensure_migrations, so purged_at exists.
    detail_row = conn.execute(
        "SELECT request_headers, request_body, response_body, purged_at "
        "FROM request_detail WHERE request_id=?",
        (request_id,),
    ).fetchone()
    chain_rows = conn.execute(
        "SELECT * FROM retry_chain WHERE request_id=? ORDER BY attempt_order ASC",
        (request_id,),
    ).fetchall()
    # compact-rescue main rows delegate real upstream work to child request_ids
    # like '<rid>:compact:direct' / ':compact:1'.  Surface those in details so
    # the UI shows the actual compression model/channel instead of an empty
    # execution chain.
    if not chain_rows and log_row and dict(log_row).get("final_channel_key") == "compact-rescue":
        chain_rows = conn.execute(
            "SELECT * FROM retry_chain WHERE request_id LIKE ? ORDER BY request_id ASC, attempt_order ASC",
            (request_id + ":%",),
        ).fetchall()
    proxy_rows = conn.execute(
        "SELECT * FROM proxy_chain WHERE request_id=? ORDER BY attempt_order ASC, id ASC",
        (request_id,),
    ).fetchall()
    local_web_rows = conn.execute(
        "SELECT * FROM local_web_log WHERE request_id=? ORDER BY round_no ASC, id ASC",
        (request_id,),
    ).fetchall()
    billing_rows = conn.execute(
        """SELECT * FROM upstream_attempt_usage
            WHERE root_request_id=?
            ORDER BY settled_at ASC, id ASC""",
        (request_id,),
    ).fetchall()
    effective_billing = [_effective_attempt_row(row) for row in billing_rows]
    rendered_log = _sanitize_request_timing(log_row) if log_row else None
    rendered_detail = _render_detail_row(detail_row)
    if rendered_log is not None:
        # Preserve the historical LEFT JOIN response contract without selecting
        # the large body twice: when present, both views share one materialization.
        rendered_log["response_body"] = (
            rendered_detail["response_body"] if rendered_detail is not None else None
        )
    return {
        "log": rendered_log,
        "detail": rendered_detail,
        "retry_chain": [_sanitize_retry_timing(r) for r in chain_rows],
        "proxy_chain": [_sanitize_proxy_timing(r) for r in proxy_rows],
        "local_web_log": [dict(r) for r in local_web_rows],
        "billing_attempts": effective_billing,
    }


def _empty_log_detail() -> dict[str, Any]:
    return {
        "log": None,
        "detail": None,
        "retry_chain": [],
        "proxy_chain": [],
        "local_web_log": [],
        "billing_attempts": [],
    }


def _management_historical_log_detail(
    conn: sqlite3.Connection,
    request_id: str,
) -> dict[str, Any] | None:
    """Read one exact historical ID without migrating the sealed month."""

    tables = _existing_tables(conn)
    if "request_log" not in tables:
        raise sqlite3.OperationalError("request_log table is required")
    log_row = conn.execute(
        "SELECT * FROM request_log WHERE request_id=?", (request_id,),
    ).fetchone()
    if log_row is None:
        return None

    detail_row = None
    if "request_detail" in tables:
        detail_columns = _table_columns(conn, "request_detail")
        if "request_id" not in detail_columns:
            raise sqlite3.OperationalError("request_detail.request_id is required")
        detail_projection = ", ".join(
            name if name in detail_columns else f"NULL AS {name}"
            for name in ("request_headers", "request_body", "response_body", "purged_at")
        )
        detail_row = conn.execute(
            f"SELECT {detail_projection} FROM request_detail WHERE request_id=?",
            (request_id,),
        ).fetchone()

    chain_rows: list[sqlite3.Row] = []
    if "retry_chain" in tables:
        retry_columns = _table_columns(conn, "retry_chain")
        if "request_id" not in retry_columns:
            raise sqlite3.OperationalError("retry_chain.request_id is required")
        retry_order = "attempt_order ASC" if "attempt_order" in retry_columns else "rowid ASC"
        chain_rows = conn.execute(
            f"SELECT * FROM retry_chain WHERE request_id=? ORDER BY {retry_order}",
            (request_id,),
        ).fetchall()
        if not chain_rows and dict(log_row).get("final_channel_key") == "compact-rescue":
            chain_rows = conn.execute(
                "SELECT * FROM retry_chain WHERE request_id LIKE ? "
                f"ORDER BY request_id ASC, {retry_order}",
                (request_id + ":%",),
            ).fetchall()

    proxy_rows: list[sqlite3.Row] = []
    if "proxy_chain" in tables:
        proxy_columns = _table_columns(conn, "proxy_chain")
        if "request_id" not in proxy_columns:
            raise sqlite3.OperationalError("proxy_chain.request_id is required")
        proxy_order = []
        if "attempt_order" in proxy_columns:
            proxy_order.append("attempt_order ASC")
        proxy_order.append("id ASC" if "id" in proxy_columns else "rowid ASC")
        proxy_rows = conn.execute(
            "SELECT * FROM proxy_chain WHERE request_id=? ORDER BY "
            + ", ".join(proxy_order),
            (request_id,),
        ).fetchall()

    local_web_rows: list[sqlite3.Row] = []
    if "local_web_log" in tables:
        local_columns = _table_columns(conn, "local_web_log")
        if "request_id" not in local_columns:
            raise sqlite3.OperationalError("local_web_log.request_id is required")
        local_order = []
        if "round_no" in local_columns:
            local_order.append("round_no ASC")
        local_order.append("id ASC" if "id" in local_columns else "rowid ASC")
        local_web_rows = conn.execute(
            "SELECT * FROM local_web_log WHERE request_id=? ORDER BY "
            + ", ".join(local_order),
            (request_id,),
        ).fetchall()

    billing_rows: list[sqlite3.Row] = []
    if "upstream_attempt_usage" in tables:
        billing_columns = _table_columns(conn, "upstream_attempt_usage")
        if "root_request_id" not in billing_columns:
            raise sqlite3.OperationalError(
                "upstream_attempt_usage.root_request_id is required"
            )
        billing_order = []
        if "settled_at" in billing_columns:
            billing_order.append("settled_at ASC")
        billing_order.append("id ASC" if "id" in billing_columns else "rowid ASC")
        billing_rows = conn.execute(
            "SELECT * FROM upstream_attempt_usage WHERE root_request_id=? ORDER BY "
            + ", ".join(billing_order),
            (request_id,),
        ).fetchall()

    rendered_log = _sanitize_request_timing(log_row)
    rendered_detail = _render_detail_row(detail_row)
    rendered_log["response_body"] = (
        rendered_detail["response_body"] if rendered_detail is not None else None
    )
    return {
        "log": rendered_log,
        "detail": rendered_detail,
        "retry_chain": [_sanitize_retry_timing(row) for row in chain_rows],
        "proxy_chain": [_sanitize_proxy_timing(row) for row in proxy_rows],
        "local_web_log": [dict(row) for row in local_web_rows],
        "billing_attempts": [_effective_attempt_row(row) for row in billing_rows],
    }


def management_log_detail(request_id: str) -> dict[str, Any]:
    """Find one exact Management log ID across strict retained month DBs.

    ``log_detail`` intentionally remains current-month-only for the frozen
    Telegram adapter.  This separate entry point gives Management detail/body
    routes historical reach without changing TG navigation semantics.
    """

    for source in reversed(_management_log_sources()):
        month, _path, live = source
        conn, close = _open_management_log_source(source)
        try:
            if live:
                value = log_detail(request_id)
                if value.get("log") is not None:
                    return value
            else:
                value = _management_historical_log_detail(conn, request_id)
                if value is not None:
                    return value
        except sqlite3.Error as exc:
            if live:
                raise
            raise HistoricalLogError(
                f"management log detail failed for {month}.db: {exc}"
            ) from exc
        finally:
            if close:
                conn.close()
    return _empty_log_detail()


def _iter_month_conns(since_ts: float):
    """返回 [(conn, close_fn)]，覆盖 since_ts..now 的所有月份（含当月）。"""
    current_path, current_month = _current_db_path()
    conns: list = []
    # 当月：用 thread-local 连接（可读可写）
    conns.append((_get_conn(), lambda: None))
    # 跨月：从 since_ts 月到上月（**不含**当月，当月已由上面的连接负责）
    start_dt = datetime.fromtimestamp(since_ts, tz=_BJT)
    now_dt = datetime.now(_BJT)
    cursor = (start_dt.year, start_dt.month)
    current = (now_dt.year, now_dt.month)
    while cursor < current:
        y, mm = cursor
        m = f"{y:04d}-{mm:02d}"
        c = _get_conn_for_month(m)
        if c is not None:
            conns.append((c, c.close))
        # 下一月
        if mm == 12:
            cursor = (y + 1, 1)
        else:
            cursor = (y, mm + 1)
    return conns


_GROUP_BY_COLS = {
    "channel": "COALESCE(final_channel_key, '?')",
    "model":   "COALESCE(requested_model, '?')",
    "apikey":  "COALESCE(api_key_name, '?')",
}


def _usage_missing_rows(
    conn, since_ts: float, family: str | None, until_ts: float | None = None,
) -> list[dict]:
    """Dispatched retries that never settled, grouped like the summary buckets."""
    until_sql, until_args = _until_sql(until_ts, "request_log.created_at")
    retry_protocol_expr = _attempt_protocol_expr(
        conn, table="retry_chain", alias="r",
    )
    retry_cols = _table_columns(conn, "retry_chain")
    retry_channel_type = (
        "COALESCE(r.channel_type, '?')"
        if "channel_type" in retry_cols else "'?'"
    )
    rows = _missing_dispatch_rows(
        conn,
        select_sql=(
            "COALESCE(r.channel_key, '?') AS channel_key, "
            "COALESCE(request_log.requested_model, '?') AS model_key, "
            "COALESCE(request_log.api_key_name, '?') AS apikey_key, "
            f"{retry_protocol_expr} AS family_protocol, "
            f"{retry_channel_type} AS channel_type, COUNT(*) AS row_count"
        ),
        where_sql=(
            "request_log.created_at>=?"
            + until_sql
            + _attempt_family_where(
                conn, family, table="retry_chain", alias="r",
            )
        ),
        args=(since_ts, *until_args, *_family_params(family)),
        request_first=_prefer_request_first_join(since_ts),
        group_by_sql=(
            "COALESCE(r.channel_key, '?'), "
            "COALESCE(request_log.requested_model, '?'), "
            "COALESCE(request_log.api_key_name, '?'), "
            f"{retry_protocol_expr}, {retry_channel_type}"
        ),
    )
    return [dict(row) for row in rows]


def _estimate_fast_columns(conn, pricing_exprs: dict, fine: bool) -> tuple[str, str, str]:
    """``(fast_mode expr, extra SELECT, extra GROUP BY)`` of an estimate query.

    ``GROUP BY fast_mode`` resolves to the request_log column when it exists,
    while the selected ``fast_mode`` is the computed flag of one row of that
    group.  ``fine`` also groups by the computed flag and exposes the grouped
    column, so windows merge exactly (see _coarse_estimate_rows).
    """
    fast_expr = f"COALESCE({pricing_exprs['fast_mode']}, 0)"
    if not fine:
        return fast_expr, "", ""
    raw_fast = (
        "request_log.fast_mode"
        if "fast_mode" in _table_columns(conn, "request_log") else fast_expr
    )
    return fast_expr, f", {raw_fast} AS raw_fast_mode", f", {fast_expr}"


def _coarse_estimate_rows(rows: list[dict], key_cols: tuple[str, ...]) -> list[dict] | None:
    """The estimate query's own groups from ``fine`` rows, or None when a group
    mixes computed fast flags (SQLite would show an arbitrary row's flag)."""
    merged: dict[tuple, dict] = {}
    sums = ("row_count", "input_tokens", "output_tokens", "cache_creation_tokens", "cache_read_tokens")
    for row in rows:
        key = tuple(row[col] for col in key_cols)
        target = merged.get(key)
        if target is None:
            merged[key] = dict(row)
            continue
        if target["fast_mode"] != row["fast_mode"]:
            return None
        for col in sums:
            target[col] = _sql_sum(target[col], row[col])
    out = sorted(
        merged.values(),
        key=lambda row: tuple(_sqlite_sort_key(row[col]) for col in key_cols),
    )
    for row in out:
        del row["raw_fast_mode"]
    return out


def _usage_estimate_rows(
    conn, since_ts: float, family: str | None, until_ts: float | None = None,
    *, pricing_pairs: list | None = None, fine: bool = False,
) -> list[dict]:
    """Successful non-xAI requests grouped by everything their price depends on.

    ``pricing_pairs`` may be any superset of the window's (model, channel) pairs.
    """
    pricing_settings = model_pricing.settings()
    pricing_exprs = _request_pricing_exprs(conn)
    attempt_exclusion = _attempt_exclusion_sql(conn)
    fast_expr, fine_select, fine_group = _estimate_fast_columns(conn, pricing_exprs, fine)
    until_sql, until_args = _until_sql(until_ts)
    # 非 xAI 请求可以先按四个展示维度 + 实际计价模型 + fast/priority 聚合，
    # 避免把整段历史逐行搬进 Python。
    model_expr = "COALESCE(final_model, requested_model, '?')"
    channel_expr = "COALESCE(final_channel_key, '?')"
    prompt_expr = (
        "COALESCE(input_tokens, 0) + COALESCE(cache_creation_tokens, 0) "
        "+ COALESCE(cache_read_tokens, 0)"
    )
    standard_where = (
        f"created_at >= ?{until_sql}{_family_where(family)} AND status='success' "
        f"{attempt_exclusion}"
        "AND COALESCE(final_channel_key, '') NOT LIKE 'oauth:xai:%'"
    )
    standard_args = (since_ts, *until_args, *_family_params(family))
    if pricing_pairs is None:
        pricing_pairs = _pricing_model_channel_rows(
            conn,
            model_expr=model_expr,
            channel_expr=channel_expr,
            where_sql=standard_where,
            where_args=standard_args,
        )
    long_case, long_args = _long_context_case_sql(
        conn,
        model_expr=model_expr,
        channel_expr=channel_expr,
        prompt_expr=prompt_expr,
        where_sql=standard_where,
        where_args=standard_args,
        pricing_settings=pricing_settings,
        pricing_pairs=pricing_pairs,
    )
    cache_ttl_case, cache_ttl_args = _cache_ttl_known_case_sql(
        conn,
        model_expr=model_expr,
        channel_expr=channel_expr,
        cache_creation_expr="COALESCE(cache_creation_tokens, 0)",
        where_sql=standard_where,
        where_args=standard_args,
        pricing_settings=pricing_settings,
        pricing_pairs=pricing_pairs,
    )
    rows = conn.execute(
        f"""SELECT
               {model_expr} AS pricing_model,
               COALESCE(final_channel_key, '?') AS channel_key,
               COALESCE(requested_model, '?') AS model_key,
               COALESCE(api_key_name, '?') AS apikey_key,
               upstream_protocol AS family_protocol,
               {fast_expr} AS fast_mode,
               {long_case} AS long_context,
               {cache_ttl_case} AS cache_ttl_known,
               MIN({pricing_exprs['usage_known']}) AS usage_semantics_known,
               COUNT(*) AS row_count,
               SUM(input_tokens) AS input_tokens,
               SUM(output_tokens) AS output_tokens,
               SUM(cache_creation_tokens) AS cache_creation_tokens,
               SUM(cache_read_tokens) AS cache_read_tokens{fine_select}
             FROM request_log
             WHERE {standard_where}
             GROUP BY pricing_model, channel_key, model_key, apikey_key,
                      family_protocol, fast_mode, long_context, cache_ttl_known,
                      {pricing_exprs['usage_known']}{fine_group}""",
        long_args + cache_ttl_args + standard_args,
    ).fetchall()
    return [dict(row) for row in rows]


def _accumulate_usage_costs(
    conn,
    since_ts: float,
    family: str | None,
    overall: dict,
    by_channel: dict[str, dict],
    by_model: dict[str, dict],
    by_apikey: dict[str, dict],
    family_targets: dict[str, tuple[dict, dict, dict, dict]] | None = None,
    object_cost_targets: tuple[dict[str, dict], dict[str, dict]] | None = None,
    attempt_cost_rows: list[dict] | None = None,
    missing_mapping_rows: list[dict] | None = None,
    missing_dispatch_rows: list[dict] | None = None,
    estimate_rows: list[dict] | None = None,
) -> None:
    """把成功请求的 USD 金额合并进统计桶。

    普通渠道按模型价格表分组估算；xAI OAuth 若响应携带官方
    ``cost_in_usd_ticks`` 则优先采用真实金额，缺失时再回退估算。
    预先采集的分组行（``*_rows``）代替对应 SQL；xAI 行始终按整个窗口实时读取。
    """

    pricing_settings = model_pricing.settings()
    if not pricing_settings.enabled:
        return
    pricing_exprs = _request_pricing_exprs(conn)
    attempt_exclusion = _attempt_exclusion_sql(conn)

    def buckets(channel_key: str, model_key: str, apikey_key: str,
                family_protocol: str | None = None) -> tuple[dict, ...]:
        targets: list[dict] = [
            overall,
            by_channel.setdefault(channel_key or "?", _new_group_agg()),
            by_model.setdefault(model_key or "?", _new_group_agg()),
            by_apikey.setdefault(apikey_key or "?", _new_group_agg()),
        ]
        fam = _family_from_protocol(family_protocol)
        if family_targets and fam in family_targets:
            fam_overall, fam_channels, fam_models, fam_apikeys = family_targets[fam]
            targets.extend((
                fam_overall,
                fam_channels.setdefault(channel_key or "?", _new_group_agg()),
                fam_models.setdefault(model_key or "?", _new_group_agg()),
                fam_apikeys.setdefault(apikey_key or "?", _new_group_agg()),
            ))
        return tuple(targets)

    def object_buckets(channel_key: str, apikey_key: str) -> tuple[dict, ...]:
        if object_cost_targets is None:
            return ()
        object_channels, object_apikeys = object_cost_targets
        return (
            object_channels.setdefault(channel_key or "?", _new_cost_agg()),
            object_apikeys.setdefault(apikey_key or "?", _new_cost_agg()),
        )

    if _attempt_rows_exist(conn):
        if attempt_cost_rows is None:
            attempt_protocol_expr = _attempt_protocol_expr(conn)
            attempt_join = (
                "request_log CROSS JOIN upstream_attempt_usage a "
                "ON a.root_request_id=request_log.request_id"
                if _prefer_request_first_join(since_ts) else
                "upstream_attempt_usage a JOIN request_log "
                "ON request_log.request_id=a.root_request_id"
            )
            attempt_rows = _cost_aggregate_rows(
                conn,
                f"""SELECT
                           COALESCE(a.channel_key, request_log.final_channel_key, '?') AS channel_key,
                           COALESCE(request_log.requested_model, '?') AS model_key,
                           COALESCE(request_log.api_key_name, '?') AS apikey_key,
                           {attempt_protocol_expr} AS family_protocol,
                           a.service_tier, a.cost_source, COUNT(*) AS row_count,
                           {_COST_TICKS_SUM_TOKEN} AS cost_ticks
                      FROM {attempt_join}
                     WHERE request_log.created_at >= ?{_attempt_family_where(conn, family)}
                     GROUP BY channel_key, model_key, apikey_key, family_protocol,
                              a.service_tier, a.cost_source""",
                (since_ts, *_family_params(family)),
                cost_ticks_expr="a.cost_ticks",
            )
        else:
            attempt_rows = attempt_cost_rows
        for row in attempt_rows:
            count = int(row["row_count"] or 0)
            source = str(row["cost_source"] or "unpriced")
            targets = buckets(
                row["channel_key"], row["model_key"],
                row["apikey_key"], row["family_protocol"],
            )
            object_targets = object_buckets(row["channel_key"], row["apikey_key"])
            tier = str(row["service_tier"] or "").strip().lower()
            if tier:
                for target in targets:
                    tier_counts = target.setdefault("service_tier_counts", {})
                    tier_counts[tier] = int(tier_counts.get(tier) or 0) + count
            for target in (*targets, *object_targets):
                if source == "actual":
                    _add_cost(target, int(row["cost_ticks"] or 0), count, actual=True)
                elif source == "estimated":
                    _add_cost(target, int(row["cost_ticks"] or 0), count, actual=False)
                else:
                    _add_unpriced(target, count)
    missing_rows = (
        missing_dispatch_rows if missing_dispatch_rows is not None
        else _usage_missing_rows(conn, since_ts, family)
    )
    if missing_mapping_rows is not None:
        missing_mapping_rows.extend({
            "model": row["model_key"] or "?",
            "ck": row["channel_key"] or "?",
            "ct": row["channel_type"] or "?",
            "proto": row["family_protocol"] or "",
            "cnt": int(row["row_count"] or 0),
        } for row in missing_rows)
    for row in missing_rows:
        count = int(row["row_count"] or 0)
        for target in buckets(row["channel_key"], row["model_key"], row["apikey_key"], row["family_protocol"]):
            _add_unpriced(target, count)
        for target in object_buckets(row["channel_key"], row["apikey_key"]):
            _add_unpriced(target, count)

    def apply_estimate(row, *, row_count: int) -> None:
        targets = buckets(
            row["channel_key"], row["model_key"], row["apikey_key"],
            row["family_protocol"] if "family_protocol" in row.keys() else None,
        )
        row_keys = row.keys() if hasattr(row, "keys") else ()
        if "usage_semantics_known" in row_keys and not bool(row["usage_semantics_known"]):
            for target in targets:
                _add_unpriced(target, row_count)
            return
        if "cache_ttl_known" in row_keys and not bool(row["cache_ttl_known"]):
            for target in targets:
                _add_unpriced(target, row_count)
            return
        forced_long_context = (
            bool(row["long_context"]) if "long_context" in row_keys else None
        )
        outbound_model = str(row["pricing_model"] or row["model_key"] or "?")
        binding = model_metadata.resolve_binding(
            str(row["model_key"] or outbound_model),
            scope_key=str(row["channel_key"] or ""),
            outbound_model=outbound_model,
        )
        estimate = model_pricing.estimate_cost(
            binding.target if binding is not None else "",
            input_tokens=row["input_tokens"] or 0,
            output_tokens=row["output_tokens"] or 0,
            cache_creation_tokens=row["cache_creation_tokens"] or 0,
            cache_read_tokens=row["cache_read_tokens"] or 0,
            priority=bool(row["fast_mode"]),
            long_context=forced_long_context,
            pricing_settings=pricing_settings,
        )
        if estimate is None:
            for target in targets:
                _add_unpriced(target, row_count)
            return
        for target in targets:
            _add_cost(target, estimate.total_ticks, row_count, actual=False)

    estimated_rows = (
        estimate_rows if estimate_rows is not None
        else _usage_estimate_rows(conn, since_ts, family)
    )
    object_estimates: tuple[dict[tuple, dict], dict[tuple, dict]] = ({}, {})
    for row in estimated_rows:
        apply_estimate(row, row_count=int(row["row_count"] or 0))
        if object_cost_targets is None:
            continue
        # 旧 tokens_for_channel/tokens_for_apikey 以 outbound pricing_model 为
        # visible model，并在对象内跨 requested alias/API key 合并后估价。
        # 这里复用同一批 SQL 事实，在 Python 中恢复那一精确分组，避免再次扫库。
        common = (
            row["pricing_model"], row["channel_key"], int(row["fast_mode"] or 0),
            int(row["long_context"] or 0), int(row["cache_ttl_known"] or 0),
            int(row["usage_semantics_known"] or 0),
        )
        for index, object_key in enumerate((row["channel_key"], row["apikey_key"])):
            merge_key = (object_key or "?", *common)
            merged = object_estimates[index].setdefault(merge_key, {
                "pricing_model": row["pricing_model"],
                "pricing_channel": row["channel_key"],
                "fast_mode": row["fast_mode"],
                "long_context": row["long_context"],
                "cache_ttl_known": row["cache_ttl_known"],
                "usage_semantics_known": row["usage_semantics_known"],
                "row_count": 0, "input_tokens": 0, "output_tokens": 0,
                "cache_creation_tokens": 0, "cache_read_tokens": 0,
            })
            merged["row_count"] += int(row["row_count"] or 0)
            for token_key in (
                "input_tokens", "output_tokens", "cache_creation_tokens", "cache_read_tokens",
            ):
                merged[token_key] += int(row[token_key] or 0)
    if object_cost_targets is not None:
        for index, merged_rows in enumerate(object_estimates):
            target_map = object_cost_targets[index]
            for merge_key, merged in merged_rows.items():
                _estimate_cost_into(
                    target_map.setdefault(merge_key[0], _new_cost_agg()),
                    merged,
                    row_count=int(merged["row_count"] or 0),
                    pricing_settings=pricing_settings,
                )

    # xAI 的真实费用位于响应 usage 中，只能按请求读取 detail；正常统计页不会
    # 扫描其它渠道的大响应正文。
    has_detail = "request_detail" in _existing_tables(conn)
    detail_join = "LEFT JOIN request_detail USING (request_id)" if has_detail else ""
    response_expr = (
        f"substr(request_detail.response_body, -{_XAI_COST_BODY_TAIL_CHARS})"
        if has_detail else "NULL"
    )
    xai_rows = conn.execute(
        f"""SELECT
               request_log.status AS status,
               COALESCE(request_log.final_model, request_log.requested_model, '?') AS pricing_model,
               COALESCE(request_log.final_channel_key, '?') AS channel_key,
               COALESCE(request_log.requested_model, '?') AS model_key,
               COALESCE(request_log.api_key_name, '?') AS apikey_key,
               request_log.upstream_protocol AS family_protocol,
               COALESCE({pricing_exprs['fast_mode']}, 0) AS fast_mode,
               request_log.input_tokens AS input_tokens,
               request_log.output_tokens AS output_tokens,
               request_log.cache_creation_tokens AS cache_creation_tokens,
               request_log.cache_read_tokens AS cache_read_tokens,
               {pricing_exprs['usage_known']} AS usage_semantics_known,
               {response_expr} AS response_body
             FROM request_log
             {detail_join}
             WHERE request_log.created_at >= ?{_family_where(family)}
               AND request_log.status IN ('success','error','cancelled')
               {attempt_exclusion}
               AND COALESCE(request_log.final_channel_key, '') LIKE 'oauth:xai:%'""",
        (since_ts, *_family_params(family)),
    )
    for row in xai_rows:
        targets = buckets(
            row["channel_key"], row["model_key"], row["apikey_key"], row["family_protocol"],
        )
        response = _extract_xai_response_from_response_body(row["response_body"])
        tier = response.get("service_tier") if isinstance(response, dict) else None
        for target in targets:
            _add_service_tier(target, tier)
        object_targets = object_buckets(row["channel_key"], row["apikey_key"])
        normalized = model_pricing.normalize_response_billing(row["response_body"])
        actual_ticks = normalized.actual_cost_ticks
        if actual_ticks is not None:
            for target in (*targets, *object_targets):
                _add_cost(target, actual_ticks, 1, actual=True)
            continue
        if normalized.usage_invalid or (
            row["status"] != "success" and row["response_body"]
        ):
            for target in (*targets, *object_targets):
                _add_unpriced(target, 1)
        elif row["status"] == "success":
            apply_estimate(row, row_count=1)
            if object_targets:
                # xAI legacy estimate is per request in旧口径；不做跨请求合并。
                for target in object_targets:
                    _estimate_cost_into(
                        target, row, row_count=1, pricing_settings=pricing_settings,
                    )


def _new_summary_month_agg(collect_families: bool) -> tuple:
    overall_agg = _new_overall_agg()
    by_channel: dict[str, dict] = {}
    by_model: dict[str, dict] = {}
    by_apikey: dict[str, dict] = {}
    recent_errors: list[dict] = []
    recent_calls: list[dict] = []
    recent_cache_misses: list[dict] = []
    family_aggs: dict[str, tuple[dict, dict, dict, dict]] = {
        fam: (_new_overall_agg(), {}, {}, {}) for fam in _FAMILY_UPSTREAM
    } if collect_families else {}
    object_cost_maps: tuple[dict[str, dict], dict[str, dict]] | None = (
        ({}, {}) if collect_families else None
    )
    model_channel_attempt_rows: list[dict] | None = [] if collect_families else None
    model_channel_missing_rows: list[dict] | None = [] if collect_families else None

    return (
        overall_agg, by_channel, by_model, by_apikey,
        recent_errors, recent_calls, recent_cache_misses,
        family_aggs, object_cost_maps,
        model_channel_attempt_rows, model_channel_missing_rows,
    )


def _cache_eligible_sql(conn: sqlite3.Connection) -> str:
    """A positive prompt proves input on legacy rows, never override an explicit unknown."""
    observed = _request_pricing_exprs(conn)["usage_observed"]
    return (
        f"status='success' AND COALESCE({observed}, 1)=1 "
        "AND (input_tokens>0 OR cache_creation_tokens>0 OR cache_read_tokens>0)"
    )


def _aggregate_summary_month(
    conn: sqlite3.Connection, since_ts: float, family: str | None,
    include_cost: bool, need_groups: bool, collect_families: bool,
) -> tuple:
    """Unfinalized per-month sums/counts, extrema, cost buckets and recent rows."""
    if need_groups and collect_families:
        # The grouped family snapshot (menus, statistics pages) reads mergeable
        # GROUP BY facts, so the live month can reuse its closed days.
        facts = _summary_window_facts(conn, since_ts, include_cost)
        return _apply_summary_facts(conn, since_ts, include_cost, facts)
    raw = _new_summary_month_agg(collect_families)
    (overall_agg, by_channel, by_model, by_apikey, recent_errors, recent_calls, recent_cache_misses, family_aggs, object_cost_maps, model_channel_attempt_rows, model_channel_missing_rows) = raw

    cache_eligible = _cache_eligible_sql(conn)

    def _agg_group(target: dict, conn, col_expr: str) -> None:
        connect_expr = _request_connect_sql(conn)
        rows = conn.execute(
            f"""SELECT {col_expr} AS grp_key,
                 COUNT(*) AS total,
                 SUM(CASE WHEN status='success' THEN 1 ELSE 0 END) AS success_count,
                 SUM(CASE WHEN status='error' THEN 1 ELSE 0 END) AS error_count,
                 SUM(CASE WHEN status='pending' THEN 1 ELSE 0 END) AS pending_count,
                 SUM(retry_count) AS total_retries,
                 SUM(CASE WHEN retry_count > 0 THEN 1 ELSE 0 END) AS retried_requests,
                 SUM(CASE WHEN affinity_hit=1 THEN 1 ELSE 0 END) AS affinity_hits,
                 SUM(CASE WHEN {cache_eligible} THEN 1 ELSE 0 END) AS cache_eligible_requests,
                 SUM(CASE WHEN {cache_eligible} AND cache_read_tokens > 0 THEN 1 ELSE 0 END) AS hit_requests,
                 SUM(CASE WHEN status='success' AND cache_creation_tokens > 0 THEN 1 ELSE 0 END) AS write_requests,
                 SUM(CASE WHEN {cache_eligible} AND cache_read_tokens > 0 THEN 1 ELSE 0 END) AS success_with_cache_hit,
                 SUM(CASE WHEN status='success' AND cache_creation_tokens > 0 THEN 1 ELSE 0 END) AS success_with_cache_write,
                 SUM(input_tokens) AS total_input_tokens,
                 SUM(input_tokens + cache_creation_tokens + cache_read_tokens) AS total_prompt_tokens,
                 SUM(output_tokens) AS total_output_tokens,
                 SUM(cache_creation_tokens) AS total_cache_creation,
                 SUM(cache_read_tokens) AS total_cache_read,
                 SUM(CASE WHEN status='success' AND {connect_expr} IS NOT NULL THEN {connect_expr} ELSE 0 END) AS sum_connect_ms,
                 SUM(CASE WHEN status='success' AND {connect_expr} IS NOT NULL THEN 1 ELSE 0 END) AS cnt_connect,
                 SUM(CASE WHEN status='success' AND is_stream=1 AND first_token_time_ms IS NOT NULL THEN first_token_time_ms ELSE 0 END) AS sum_first_token_ms,
                 SUM(CASE WHEN status='success' AND is_stream=1 AND first_token_time_ms IS NOT NULL THEN 1 ELSE 0 END) AS cnt_first_token,
                 {_tps_agg_sql()}
               FROM request_log WHERE created_at >= ?{_family_where(family)}
               GROUP BY grp_key""",
            (since_ts, *_family_params(family)),
        ).fetchall()
        for r in rows:
            k = r["grp_key"] or "?"
            bucket = target.setdefault(k, _new_group_agg())
            _accumulate_group(bucket, r)
            _merge_tps(bucket, r)

    connect_expr = _request_connect_sql(conn)
    if family_aggs and not need_groups:
        family_rows = conn.execute(
            f"""SELECT upstream_protocol AS family_protocol,
                         COUNT(*) AS total,
                         SUM(CASE WHEN status='success' THEN 1 ELSE 0 END) AS success_count,
                         SUM(CASE WHEN status='error' THEN 1 ELSE 0 END) AS error_count,
                         SUM(CASE WHEN status='pending' THEN 1 ELSE 0 END) AS pending_count,
                         SUM(retry_count) AS total_retries,
                         SUM(CASE WHEN retry_count > 0 THEN 1 ELSE 0 END) AS retried_requests,
                         SUM(CASE WHEN affinity_hit=1 THEN 1 ELSE 0 END) AS affinity_hits,
                         SUM(CASE WHEN {cache_eligible} THEN 1 ELSE 0 END) AS cache_eligible_requests,
                         SUM(CASE WHEN {cache_eligible} AND cache_read_tokens > 0 THEN 1 ELSE 0 END) AS success_with_cache_hit,
                         SUM(CASE WHEN status='success' AND cache_creation_tokens > 0 THEN 1 ELSE 0 END) AS success_with_cache_write,
                         SUM(input_tokens) AS total_input_tokens,
                         SUM(output_tokens) AS total_output_tokens,
                         SUM(cache_creation_tokens) AS total_cache_creation,
                         SUM(cache_read_tokens) AS total_cache_read,
                         SUM(CASE WHEN status='success' AND {connect_expr} IS NOT NULL THEN {connect_expr} ELSE 0 END) AS sum_connect_ms,
                         SUM(CASE WHEN status='success' AND {connect_expr} IS NOT NULL THEN 1 ELSE 0 END) AS cnt_connect,
                         SUM(CASE WHEN status='success' AND is_stream=1 AND first_token_time_ms IS NOT NULL THEN first_token_time_ms ELSE 0 END) AS sum_first_token_ms,
                         SUM(CASE WHEN status='success' AND is_stream=1 AND first_token_time_ms IS NOT NULL THEN 1 ELSE 0 END) AS cnt_first_token,
                         SUM(CASE WHEN status='success' AND total_time_ms IS NOT NULL THEN total_time_ms ELSE 0 END) AS sum_total_ms,
                         SUM(CASE WHEN status='success' AND total_time_ms IS NOT NULL THEN 1 ELSE 0 END) AS cnt_total,
                         {_tps_agg_sql()}
                       FROM request_log WHERE created_at >= ?
                       GROUP BY family_protocol""",
            (since_ts,),
        ).fetchall()
        for family_row in family_rows:
            # Include unknown/empty protocols in the unfiltered overall just as
            # the former standalone aggregate did.
            _accumulate(overall_agg, family_row)
            _merge_tps(overall_agg, family_row)
            fam = _family_from_protocol(family_row["family_protocol"])
            if fam not in family_aggs:
                continue
            fam_overall = family_aggs[fam][0]
            _accumulate(fam_overall, family_row)
            _merge_tps(fam_overall, family_row)
    elif not family_aggs:
        row = conn.execute(
            f"""SELECT
                         COUNT(*) AS total,
                         SUM(CASE WHEN status='success' THEN 1 ELSE 0 END) AS success_count,
                         SUM(CASE WHEN status='error' THEN 1 ELSE 0 END) AS error_count,
                         SUM(CASE WHEN status='pending' THEN 1 ELSE 0 END) AS pending_count,
                         SUM(retry_count) AS total_retries,
                         SUM(CASE WHEN retry_count > 0 THEN 1 ELSE 0 END) AS retried_requests,
                         SUM(CASE WHEN affinity_hit=1 THEN 1 ELSE 0 END) AS affinity_hits,
                         SUM(CASE WHEN {cache_eligible} THEN 1 ELSE 0 END) AS cache_eligible_requests,
                         SUM(CASE WHEN {cache_eligible} AND cache_read_tokens > 0 THEN 1 ELSE 0 END) AS success_with_cache_hit,
                         SUM(CASE WHEN status='success' AND cache_creation_tokens > 0 THEN 1 ELSE 0 END) AS success_with_cache_write,
                         SUM(input_tokens) AS total_input_tokens,
                         SUM(output_tokens) AS total_output_tokens,
                         SUM(cache_creation_tokens) AS total_cache_creation,
                         SUM(cache_read_tokens) AS total_cache_read,
                         SUM(CASE WHEN status='success' AND {connect_expr} IS NOT NULL THEN {connect_expr} ELSE 0 END) AS sum_connect_ms,
                         SUM(CASE WHEN status='success' AND {connect_expr} IS NOT NULL THEN 1 ELSE 0 END) AS cnt_connect,
                         SUM(CASE WHEN status='success' AND is_stream=1 AND first_token_time_ms IS NOT NULL THEN first_token_time_ms ELSE 0 END) AS sum_first_token_ms,
                         SUM(CASE WHEN status='success' AND is_stream=1 AND first_token_time_ms IS NOT NULL THEN 1 ELSE 0 END) AS cnt_first_token,
                         SUM(CASE WHEN status='success' AND total_time_ms IS NOT NULL THEN total_time_ms ELSE 0 END) AS sum_total_ms,
                         SUM(CASE WHEN status='success' AND total_time_ms IS NOT NULL THEN 1 ELSE 0 END) AS cnt_total,
                         {_tps_agg_sql()}
                       FROM request_log WHERE created_at >= ?{_family_where(family)}""",
            (since_ts, *_family_params(family)),
        ).fetchone()
        _accumulate(overall_agg, row)
        _merge_tps(overall_agg, row)

    if need_groups:
        _agg_group(by_channel, conn, _GROUP_BY_COLS["channel"])
        _agg_group(by_model,   conn, _GROUP_BY_COLS["model"])
        _agg_group(by_apikey,  conn, _GROUP_BY_COLS["apikey"])
    shared_attempt_tokens: list[dict] | None = None
    shared_attempt_costs: list[dict] | None = None
    if include_cost and need_groups:
        shared_attempt_tokens, shared_attempt_costs, shared_mapping_rows = (
            _split_summary_attempt_rows(_summary_attempt_union_rows(conn, since_ts, family))
        )
        if model_channel_attempt_rows is not None:
            model_channel_attempt_rows.extend(shared_mapping_rows)
    _replace_summary_tokens_with_attempts(
        conn, since_ts, family, overall_agg,
        by_channel, by_model, by_apikey,
        family_targets=family_aggs or None,
        attempt_rows=shared_attempt_tokens,
    )
    if include_cost:
        if need_groups:
            _accumulate_usage_costs(
                conn,
                since_ts,
                family,
                overall_agg,
                by_channel,
                by_model,
                by_apikey,
                family_targets=family_aggs or None,
                object_cost_targets=object_cost_maps,
                attempt_cost_rows=shared_attempt_costs,
                missing_mapping_rows=model_channel_missing_rows,
            )
        else:
            _accumulate_filtered_costs(
                conn,
                since_ts,
                "1=1",
                (),
                overall_agg,
                family=family,
            )

    if not need_groups:
        return raw
    _collect_summary_recent(conn, since_ts, family, include_cost, raw)
    return raw


def _collect_summary_recent(
    conn: sqlite3.Connection, since_ts: float, family: str | None,
    include_cost: bool, raw: tuple,
) -> None:
    """The newest error / call / cache-miss rows of the window (always live)."""
    recent_errors, recent_calls, recent_cache_misses = raw[4], raw[5], raw[6]
    for r in conn.execute(
        """SELECT created_at, api_key_name, requested_model,
                          final_channel_key, error_message,
                          ingress_protocol, upstream_protocol, upstream_transport
                   FROM request_log WHERE status='error' AND created_at >= ?{_family_where_sql}
                   ORDER BY created_at DESC LIMIT 5""".format(_family_where_sql=_family_where(family)),
        (since_ts, *_family_params(family)),
    ).fetchall():
        recent_errors.append(dict(r))

    recent_rows = conn.execute(
        f"""SELECT {_compatible_recent_cols(conn, include_cost=include_cost)}
                   FROM request_log WHERE created_at >= ?{_family_where(family)}
                   ORDER BY created_at DESC LIMIT 3""",
        (since_ts, *_family_params(family)),
    ).fetchall()
    recent_calls.extend(
        _sanitize_request_timing(row) for row in recent_rows
    )

    # 先排除无法判断缓存命中的记录，再取最近 3 条。
    # pricing 关闭时不能为了菜单读取任何响应正文。
    recent_pricing_exprs = _request_pricing_exprs(conn)
    has_request_detail = "request_detail" in _existing_tables(conn)
    cache_miss_response_expr = (
        "CASE WHEN COALESCE(final_channel_key, '') LIKE 'oauth:xai:%' "
                "THEN (SELECT substr(response_body, -"
                f"{_XAI_COST_BODY_TAIL_CHARS}"
                ") FROM request_detail rd "
                "WHERE rd.request_id=request_log.request_id) "
                "ELSE NULL END AS response_body"
        if include_cost and has_request_detail
        else "NULL AS response_body"
    )
    for r in conn.execute(
        f"""SELECT request_id, created_at, api_key_name, requested_model,
                          final_model, final_channel_key, is_stream, msg_count, tool_count,
                          input_tokens, output_tokens,
                          cache_creation_tokens, cache_read_tokens,
                          connect_time_ms, first_token_time_ms, total_time_ms,
                          retry_count, affinity_hit,
                          COALESCE({recent_pricing_exprs['fast_mode']}, 0) AS fast_mode,
                          {recent_pricing_exprs['actual_service_tier']} AS actual_service_tier,
                          {recent_pricing_exprs['usage_observed']} AS usage_observed,
                          {recent_pricing_exprs['upstream_protocol']} AS upstream_protocol,
                          'success' AS status,
                          {cache_miss_response_expr}
                   FROM request_log
                   WHERE created_at >= ?{_family_where(family)}
                     AND {_cache_eligible_sql(conn)} AND cache_read_tokens=0
                   ORDER BY created_at DESC LIMIT 3""",
        (since_ts, *_family_params(family)),
    ).fetchall():
        recent_cache_misses.append(dict(r))


def _merge_summary_bucket(target: dict, source: dict) -> None:
    """Merge raw additive facts and extrema, never finalized averages."""
    for key, value in source.items():
        if key == "service_tier_counts":
            tiers = target.setdefault(key, {})
            for tier, count in value.items():
                tiers[tier] = tiers.get(tier, 0) + count
        elif key in ("max_tps", "min_tps"):
            if value is not None:
                previous = target.get(key)
                target[key] = value if previous is None else (
                    max(previous, value) if key == "max_tps" else min(previous, value)
                )
        else:
            target[key] = (target.get(key) or 0) + (value or 0)


def _merge_summary_map(target: dict, source: dict) -> None:
    for key, value in source.items():
        if key not in target:
            # Preserve insertion order and absence of optional extrema/tier keys.
            target[key] = copy.deepcopy(value)
        else:
            _merge_summary_bucket(target[key], value)


def _merge_summary_month(target: tuple, source: tuple) -> None:
    _merge_summary_bucket(target[0], source[0])
    for index in (1, 2, 3):
        _merge_summary_map(target[index], source[index])
    for index in (4, 5, 6):
        target[index].extend(source[index])
    for family, values in source[7].items():
        destinations = target[7][family]
        _merge_summary_bucket(destinations[0], values[0])
        for index in (1, 2, 3):
            _merge_summary_map(destinations[index], values[index])
    if source[8] is not None:
        for index in (0, 1):
            _merge_summary_map(target[8][index], source[8][index])
    if source[9] is not None:
        target[9].extend(copy.deepcopy(source[9]))
    if source[10] is not None:
        target[10].extend(copy.deepcopy(source[10]))


# ─── Grouped summary facts (mergeable across adjacent windows) ─────────────

_SUMMARY_GROUP_SUMS = (
    "total", "success_count", "error_count", "pending_count",
    "total_retries", "retried_requests", "affinity_hits", "cache_eligible_requests",
    "hit_requests", "write_requests",
    "success_with_cache_hit", "success_with_cache_write",
    "total_input_tokens", "total_prompt_tokens", "total_output_tokens",
    "total_cache_creation", "total_cache_read",
    "sum_connect_ms", "cnt_connect", "sum_first_token_ms", "cnt_first_token",
    "sum_total_ms", "cnt_total", "tps_num_tokens", "tps_denom_ms",
)
_SUMMARY_TOKEN_SUMS = ("inp", "outp", "cc", "cr", "cc_rows", "cr_rows")
_SUMMARY_TOKEN_KEYS = ("channel_key", "model_key", "apikey_key", "family_protocol")
_SUMMARY_ESTIMATE_KEYS = (
    "pricing_model", "channel_key", "model_key", "apikey_key", "family_protocol",
    "raw_fast_mode", "long_context", "cache_ttl_known", "usage_semantics_known",
)
_LIFETIME_ESTIMATE_KEYS = (
    "pricing_model", "pricing_channel", "raw_fast_mode", "long_context",
    "cache_ttl_known", "usage_semantics_known",
)
_SUMMARY_ATTEMPT_KEYS = {
    0: _SUMMARY_TOKEN_KEYS,
    1: (*_SUMMARY_TOKEN_KEYS, "service_tier", "cost_source"),
    2: ("raw_model", "raw_channel", "raw_channel_type", "raw_protocol"),
}
# name -> (GROUP BY columns in order, SUM columns); other columns depend on the key.
_SUMMARY_FACT_SPECS = {
    "groups": (
        ("family_protocol", "grp_channel", "grp_model", "grp_apikey", "grp_pricing_model"),
        _SUMMARY_GROUP_SUMS,
    ),
    "roots": (_SUMMARY_TOKEN_KEYS, _SUMMARY_TOKEN_SUMS),
    "attempt_tokens": (_SUMMARY_TOKEN_KEYS, _SUMMARY_TOKEN_SUMS),
    "missing": ((*_SUMMARY_TOKEN_KEYS, "channel_type"), ("row_count",)),
    # ``fine`` estimate groups (see _estimate_fast_columns).
    "estimates": (
        (*_SUMMARY_ESTIMATE_KEYS, "fast_mode"),
        ("row_count", "input_tokens", "output_tokens", "cache_creation_tokens", "cache_read_tokens"),
    ),
}


def _sqlite_sort_key(value: Any) -> tuple:
    """SQLite's default ordering: NULL, numbers, text (BINARY), blobs."""
    if value is None:
        return (0, 0)
    if isinstance(value, (int, float)):
        return (1, value)
    if isinstance(value, str):
        return (2, value.encode("utf-8", "surrogatepass"))
    return (3, bytes(value))


def _sql_sum(left: Any, right: Any) -> Any:
    """SUM() of two partial sums: NULL only if both are; exact-text sums stay text."""
    if left is None:
        return right
    if right is None:
        return left
    total = int(left) + int(right)
    return str(total) if isinstance(left, str) or isinstance(right, str) else total


def _merge_grouped_rows(
    rows, key_cols: tuple[str, ...], sum_cols: tuple[str, ...], *,
    max_cols: tuple[str, ...] = (), min_cols: tuple[str, ...] = (),
) -> list[dict]:
    """GROUP BY rows of adjacent windows merged into the rows of their union.

    The result is in GROUP BY order (ascending keys, as SQLite emits groups),
    so every consumer inserts keys in the same order as one query would.
    """
    merged: dict[tuple, dict] = {}
    for row in rows:
        key = tuple(row[col] for col in key_cols)
        target = merged.get(key)
        if target is None:
            merged[key] = dict(row)
            continue
        for col in sum_cols:
            target[col] = _sql_sum(target[col], row[col])
        for col in max_cols:
            if row[col] is not None and (target[col] is None or row[col] > target[col]):
                target[col] = row[col]
        for col in min_cols:
            if row[col] is not None and (target[col] is None or row[col] < target[col]):
                target[col] = row[col]
    return sorted(
        merged.values(),
        key=lambda row: tuple(_sqlite_sort_key(row[col]) for col in key_cols),
    )


def _summary_group_rows(
    conn: sqlite3.Connection, since_ts: float, until_ts: float | None = None,
) -> list[dict]:
    """Request totals per (protocol, channel, model, API key, priced model) in one scan."""
    until_sql, until_args = _until_sql(until_ts)
    connect_expr = _request_connect_sql(conn)
    cache_eligible = _cache_eligible_sql(conn)
    rows = conn.execute(
        f"""SELECT upstream_protocol AS family_protocol,
             {_GROUP_BY_COLS['channel']} AS grp_channel,
             {_GROUP_BY_COLS['model']} AS grp_model,
             {_GROUP_BY_COLS['apikey']} AS grp_apikey,
             COALESCE(final_model, requested_model, '?') AS grp_pricing_model,
             COUNT(*) AS total,
             SUM(CASE WHEN status='success' THEN 1 ELSE 0 END) AS success_count,
             SUM(CASE WHEN status='error' THEN 1 ELSE 0 END) AS error_count,
             SUM(CASE WHEN status='pending' THEN 1 ELSE 0 END) AS pending_count,
             SUM(retry_count) AS total_retries,
             SUM(CASE WHEN retry_count > 0 THEN 1 ELSE 0 END) AS retried_requests,
             SUM(CASE WHEN affinity_hit=1 THEN 1 ELSE 0 END) AS affinity_hits,
             SUM(CASE WHEN {cache_eligible} THEN 1 ELSE 0 END) AS cache_eligible_requests,
             SUM(CASE WHEN {cache_eligible} AND cache_read_tokens > 0 THEN 1 ELSE 0 END) AS hit_requests,
             SUM(CASE WHEN status='success' AND cache_creation_tokens > 0 THEN 1 ELSE 0 END) AS write_requests,
             SUM(CASE WHEN {cache_eligible} AND cache_read_tokens > 0 THEN 1 ELSE 0 END) AS success_with_cache_hit,
             SUM(CASE WHEN status='success' AND cache_creation_tokens > 0 THEN 1 ELSE 0 END) AS success_with_cache_write,
             SUM(input_tokens) AS total_input_tokens,
             SUM(input_tokens + cache_creation_tokens + cache_read_tokens) AS total_prompt_tokens,
             SUM(output_tokens) AS total_output_tokens,
             SUM(cache_creation_tokens) AS total_cache_creation,
             SUM(cache_read_tokens) AS total_cache_read,
             SUM(CASE WHEN status='success' AND {connect_expr} IS NOT NULL THEN {connect_expr} ELSE 0 END) AS sum_connect_ms,
             SUM(CASE WHEN status='success' AND {connect_expr} IS NOT NULL THEN 1 ELSE 0 END) AS cnt_connect,
             SUM(CASE WHEN status='success' AND is_stream=1 AND first_token_time_ms IS NOT NULL THEN first_token_time_ms ELSE 0 END) AS sum_first_token_ms,
             SUM(CASE WHEN status='success' AND is_stream=1 AND first_token_time_ms IS NOT NULL THEN 1 ELSE 0 END) AS cnt_first_token,
             SUM(CASE WHEN status='success' AND total_time_ms IS NOT NULL THEN total_time_ms ELSE 0 END) AS sum_total_ms,
             SUM(CASE WHEN status='success' AND total_time_ms IS NOT NULL THEN 1 ELSE 0 END) AS cnt_total,
             {_tps_agg_sql()}
           FROM request_log WHERE created_at >= ?{until_sql}
           GROUP BY family_protocol, grp_channel, grp_model, grp_apikey, grp_pricing_model""",
        (since_ts, *until_args),
    ).fetchall()
    return [dict(row) for row in rows]


def _fold_summary_group_rows(rows: list[dict], key_col: str) -> list[dict]:
    """One dimension's (protocol, key) groups, as its own GROUP BY would return them."""
    carried = (*_SUMMARY_GROUP_SUMS, "max_tps", "min_tps")
    return _merge_grouped_rows(
        (
            {"family_protocol": row["family_protocol"], "grp_key": row[key_col],
             **{col: row[col] for col in carried}}
            for row in rows
        ),
        ("family_protocol", "grp_key"), _SUMMARY_GROUP_SUMS,
        max_cols=("max_tps",), min_cols=("min_tps",),
    )


def _apply_summary_family_groups(raw: tuple, rows: list[dict], target_index: int) -> None:
    overall_agg, family_aggs = raw[0], raw[7]
    main_target = raw[target_index]
    # The former unfiltered GROUP BY inserted keys in SQLite's lexical group
    # order.  Preserve that order because equal-token rows use stable sorting.
    for key in sorted({r["grp_key"] or "?" for r in rows}):
        main_target.setdefault(key, _new_group_agg())
    for r in rows:
        key = r["grp_key"] or "?"
        # The protocol-split rows are additive.  Reuse them for the unfiltered
        # dimension instead of scanning request_log once more for the same key.
        main_bucket = main_target.setdefault(key, _new_group_agg())
        _accumulate_group(main_bucket, r)
        _merge_tps(main_bucket, r)
        fam = _family_from_protocol(r["family_protocol"])
        if target_index == 1:
            _accumulate(overall_agg, r)
            _merge_tps(overall_agg, r)
            if fam in family_aggs:
                _accumulate(family_aggs[fam][0], r)
                _merge_tps(family_aggs[fam][0], r)
        if fam not in family_aggs:
            continue
        target = family_aggs[fam][target_index]
        bucket = target.setdefault(key, _new_group_agg())
        _accumulate_group(bucket, r)
        _merge_tps(bucket, r)


def _collect_summary_facts(
    conn: sqlite3.Connection, since_ts: float, until_ts: float | None, include_cost: bool,
) -> dict[str, list[dict] | None]:
    """Every GROUP BY behind the grouped family snapshot of ``[since, until)``.

    Rows that need response bodies (xAI billing) and the recent-row samples
    are not facts: they are read live for the whole window when applied.
    """
    has_attempts = _attempt_rows_exist(conn)
    facts: dict[str, list[dict] | None] = {
        "groups": _summary_group_rows(conn, since_ts, until_ts),
        "roots": _summary_root_token_rows(conn, since_ts, None, until_ts) if has_attempts else [],
        "attempts": None, "attempt_tokens": None, "missing": None, "estimates": None,
    }
    if include_cost:
        # Every (priced model, channel) of the window: a superset of the pairs
        # the price classifiers need, whose extra CASE arms match no row.
        pricing_pairs = [
            {"pricing_model": model, "pricing_channel": channel}
            for model, channel in dict.fromkeys(
                (row["grp_pricing_model"], row["grp_channel"]) for row in facts["groups"]
            )
        ]
        facts["attempts"] = _summary_attempt_union_rows(conn, since_ts, None, until_ts)
        facts["missing"] = _usage_missing_rows(conn, since_ts, None, until_ts)
        facts["estimates"] = _usage_estimate_rows(
            conn, since_ts, None, until_ts, pricing_pairs=pricing_pairs, fine=True,
        )
    else:
        facts["attempt_tokens"] = (
            _summary_attempt_token_rows(conn, since_ts, None, until_ts) if has_attempts else []
        )
    return facts


def _merge_summary_facts(parts: list[dict]) -> dict[str, list[dict] | None]:
    out: dict[str, list[dict] | None] = {}
    for name, (key_cols, sum_cols) in _SUMMARY_FACT_SPECS.items():
        values = [part[name] for part in parts]
        if any(value is None for value in values):
            out[name] = None
            continue
        extrema = {"max_cols": ("max_tps",), "min_cols": ("min_tps",)} if name == "groups" else {}
        out[name] = _merge_grouped_rows(
            (row for rows in values for row in rows), key_cols, sum_cols, **extrema,
        )
    attempts = [part["attempts"] for part in parts]
    if any(value is None for value in attempts):
        out["attempts"] = None
    else:
        # UNION ALL emits each aggregate kind's groups in turn.
        out["attempts"] = [
            row
            for kind, key_cols in _SUMMARY_ATTEMPT_KEYS.items()
            for row in _merge_grouped_rows(
                (row for rows in attempts for row in rows
                 if int(row["aggregate_kind"] or 0) == kind),
                key_cols, (*_SUMMARY_TOKEN_SUMS, "row_count", "cost_ticks"),
            )
        ]
    return {name: out[name] for name in parts[0]}


def _apply_summary_facts(
    conn: sqlite3.Connection, since_ts: float, include_cost: bool, facts: dict,
) -> tuple:
    """The grouped family snapshot month built from its facts and live rows."""
    raw = _new_summary_month_agg(True)
    (overall_agg, by_channel, by_model, by_apikey, _errors, _calls, _misses, family_aggs, object_cost_maps, model_channel_attempt_rows, model_channel_missing_rows) = raw
    for key_col, target_index in (("grp_channel", 1), ("grp_model", 2), ("grp_apikey", 3)):
        _apply_summary_family_groups(
            raw, _fold_summary_group_rows(facts["groups"], key_col), target_index,
        )
    attempt_tokens = facts["attempt_tokens"]
    attempt_costs = None
    if include_cost:
        attempt_tokens, attempt_costs, mapping_rows = _split_summary_attempt_rows(facts["attempts"])
        model_channel_attempt_rows.extend(mapping_rows)
    _replace_summary_tokens_with_attempts(
        conn, since_ts, None, overall_agg,
        by_channel, by_model, by_apikey,
        family_targets=family_aggs or None,
        attempt_rows=attempt_tokens,
        root_rows=facts["roots"],
    )
    if include_cost:
        estimate_rows = _coarse_estimate_rows(facts["estimates"], _SUMMARY_ESTIMATE_KEYS)
        if estimate_rows is None:
            estimate_rows = _usage_estimate_rows(conn, since_ts, None)
        _accumulate_usage_costs(
            conn,
            since_ts,
            None,
            overall_agg,
            by_channel,
            by_model,
            by_apikey,
            family_targets=family_aggs or None,
            object_cost_targets=object_cost_maps,
            attempt_cost_rows=attempt_costs,
            missing_mapping_rows=model_channel_missing_rows,
            missing_dispatch_rows=facts["missing"],
            estimate_rows=estimate_rows,
        )
    _collect_summary_recent(conn, since_ts, None, include_cost, raw)
    return raw


# ─── Closed days of the live month ─────────────────────────────────────────
#
# The grouped facts of [month start, today 00:00) are kept per log file and
# combined with a live read of today.  Every cached fact is a GROUP BY result
# merged exactly (see _merge_grouped_rows), and costs are still estimated once
# on the merged groups, so the snapshot equals a single full-window read.
#
# Writers invalidate it precisely: request-log write connections carry TEMP
# triggers that report writes to requests created before the cached boundary
# (in-flight requests crossing midnight, late settlements, cleanup), and
# maintenance on other connections (retention, key migration) invalidates
# explicitly.  A cached range is also re-checked against its row count/max id,
# the file identity, the pricing/binding signature and a one-hour age limit.

_SUMMARY_PREFIX_MAX_AGE = 3600.0
_summary_prefix_lock = threading.Lock()
_summary_prefix_cache: dict[tuple, dict[str, Any]] = {}
_stats_write_generation: dict[str, int] = {}
_stats_cached_before: dict[str, float] = {}
_stats_untracked_paths: set[str] = set()
_stats_maintenance_epoch = 0
_stats_lookup_lock = threading.Lock()
_stats_lookup_conns: dict[str, sqlite3.Connection] = {}


def _stats_path_key(path: str) -> str:
    return str(Path(path).resolve())


def _bump_stats_generation(path_key: str) -> None:
    _stats_write_generation[path_key] = _stats_write_generation.get(path_key, 0) + 1


def _note_stats_write(path_key: str, created_at: Any) -> None:
    """Trigger callback for request_log rows; never raises inside a write."""
    try:
        if created_at is not None and float(created_at) < _stats_cached_before.get(path_key, float("-inf")):
            _bump_stats_generation(path_key)
    except Exception:
        _bump_stats_generation(path_key)


def _note_stats_request_write(path_key: str, request_id: Any) -> None:
    """Trigger callback for attempt/retry rows; never raises inside a write.

    The root request's creation time is read on a separate read-only
    connection, so the trigger SQL references no other table (a renamed or
    rebuilt table can never make a log write fail).  Unknown means invalidate.
    """
    boundary = _stats_cached_before.get(path_key)
    if boundary is None or request_id is None:
        return
    try:
        root = str(request_id).split(":compact:", 1)[0]
        with _stats_lookup_lock:
            lookup = _stats_lookup_conns.get(path_key)
            if lookup is None:
                _close_stats_lookups_locked()
                # Runs inside a write: never wait long, a busy read just invalidates.
                lookup = sqlite3.connect(
                    f"{Path(path_key).as_uri()}?mode=ro", uri=True, timeout=1,
                    check_same_thread=False,
                )
                _stats_lookup_conns[path_key] = lookup
            row = lookup.execute(
                "SELECT created_at FROM request_log WHERE request_id=?", (root,),
            ).fetchone()
        if row is None or row[0] is None or float(row[0]) < boundary:
            _bump_stats_generation(path_key)
    except Exception:
        _bump_stats_generation(path_key)


def _close_stats_lookups_locked() -> None:
    for lookup in _stats_lookup_conns.values():
        try:
            lookup.close()
        except Exception:
            pass
    _stats_lookup_conns.clear()


def _invalidate_summary_prefixes() -> None:
    """For writes on connections without the triggers (retention, key migration)."""
    global _stats_maintenance_epoch
    _stats_maintenance_epoch += 1
    # Retention may have removed or replaced a file this lookup still holds open.
    with _stats_lookup_lock:
        _close_stats_lookups_locked()


def _install_stats_triggers(conn: sqlite3.Connection, path: str) -> None:
    """Report writes that touch requests already inside a cached closed range."""
    path_key = _stats_path_key(path)
    conn.create_function(
        "parrot_stats_touch", 1,
        lambda created_at: _note_stats_write(path_key, created_at),
    )
    conn.create_function(
        "parrot_stats_touch_request", 1,
        lambda request_id: _note_stats_request_write(path_key, request_id),
    )
    touches = {
        "request_log": ("parrot_stats_touch", "created_at"),
        "upstream_attempt_usage": ("parrot_stats_touch_request", "root_request_id"),
        "retry_chain": ("parrot_stats_touch_request", "request_id"),
    }
    tables = _existing_tables(conn)
    for table, (function, column) in touches.items():
        if table not in tables:
            continue
        for event, rows in (("INSERT", ("NEW",)), ("UPDATE", ("OLD", "NEW")), ("DELETE", ("OLD",))):
            body = " ".join(f"SELECT {function}({row}.{column});" for row in rows)
            conn.execute(
                f"CREATE TEMP TRIGGER IF NOT EXISTS parrot_stats_{table}_{event.lower()} "
                f"AFTER {event} ON main.{table} BEGIN {body} END"
            )


def _summary_prefix_fingerprint(conn: sqlite3.Connection, since_ts: float, until_ts: float) -> tuple:
    row = conn.execute(
        "SELECT COUNT(*), MAX(id) FROM request_log WHERE created_at >= ? AND created_at < ?",
        (since_ts, until_ts),
    ).fetchone()
    return (int(row[0] or 0), row[1])


def _file_identity(path: str) -> tuple | None:
    try:
        stat = os.stat(path)
    except OSError:
        return None
    return (stat.st_dev, stat.st_ino)


def _summary_prefix_plan(conn: sqlite3.Connection, since_ts: float) -> tuple[str, float] | None:
    """``(path, today 00:00)`` when the window is this month (or all of it) on the live file."""
    if _log_dir is None or os.environ.get("PARROT_STATS_CACHE", "1") == "0":
        return None
    raw_path = next(
        (str(row[2]) for row in conn.execute("PRAGMA database_list").fetchall() if row[1] == "main"),
        "",
    )
    if not raw_path:
        return None
    current_path, _ = _current_db_path()
    path = _stats_path_key(raw_path)
    if path != _stats_path_key(current_path) or path in _stats_untracked_paths:
        return None
    month, today = _live_month_bounds()
    if float(since_ts) not in (0.0, month) or today <= float(since_ts):
        return None
    return path, today


def _live_month_bounds() -> tuple[float, float]:
    """Beijing ``(month start, today 00:00)``."""
    now = datetime.now(_BJT)
    return (
        now.replace(day=1, hour=0, minute=0, second=0, microsecond=0).timestamp(),
        now.replace(hour=0, minute=0, second=0, microsecond=0).timestamp(),
    )


def _cached_window_prefix(
    conn: sqlite3.Connection, path: str, kind: str, since_ts: float, until_ts: float,
    include_cost: bool, collect,
) -> dict | None:
    """``collect(conn, since, until)`` of the closed range, or None while it
    cannot be cached (pending requests)."""
    key = (path, kind, float(since_ts), float(until_ts), bool(include_cost))
    signature = _lifetime_pricing_signature() if include_cost else ""
    with _summary_prefix_lock:
        entry = _summary_prefix_cache.get(key)
        if (
            entry is not None
            and entry["generation"] == (_stats_write_generation.get(path, 0), _stats_maintenance_epoch)
            and entry["signature"] == signature
            and entry["identity"] == _file_identity(path)
            and time.monotonic() - entry["stored_at"] < _SUMMARY_PREFIX_MAX_AGE
            and entry["fingerprint"] == _summary_prefix_fingerprint(conn, since_ts, until_ts)
        ):
            return entry["facts"]
        _summary_prefix_cache.pop(key, None)
        pending = conn.execute(
            "SELECT 1 FROM request_log WHERE status='pending' "
            "AND created_at >= ? AND created_at < ? LIMIT 1",
            (since_ts, until_ts),
        ).fetchone()
        if pending is not None:
            return None
        # Raise the reported boundary first; then every write that touches the
        # range either committed before the generation is read (writers commit
        # under _write_lock) or bumps the generation afterwards.
        _stats_cached_before[path] = max(_stats_cached_before.get(path, float("-inf")), float(until_ts))
        with _write_lock:
            generation = (_stats_write_generation.get(path, 0), _stats_maintenance_epoch)
        identity = _file_identity(path)
        facts = collect(conn, since_ts, until_ts)
        fingerprint = _summary_prefix_fingerprint(conn, since_ts, until_ts)
        stable = (
            generation == (_stats_write_generation.get(path, 0), _stats_maintenance_epoch)
            and identity == _file_identity(path)
            and signature == (_lifetime_pricing_signature() if include_cost else "")
        )
        if stable:
            for stale in [
                k for k in _summary_prefix_cache
                if k[:2] == (path, kind) and k[3] != float(until_ts)
            ]:
                _summary_prefix_cache.pop(stale, None)
            _summary_prefix_cache[key] = {
                "generation": generation, "signature": signature, "identity": identity,
                "fingerprint": fingerprint, "stored_at": time.monotonic(), "facts": facts,
            }
        return facts


def _summary_window_facts(
    conn: sqlite3.Connection, since_ts: float, include_cost: bool,
) -> dict[str, list[dict] | None]:
    plan = _summary_prefix_plan(conn, since_ts)
    if plan is not None:
        path, until_ts = plan
        prefix = _cached_window_prefix(
            conn, path, "summary", since_ts, until_ts, include_cost,
            lambda c, since, until: _collect_summary_facts(c, since, until, include_cost),
        )
        if prefix is not None:
            live = _collect_summary_facts(conn, until_ts, None, include_cost)
            return _merge_summary_facts([prefix, live])
    return _collect_summary_facts(conn, since_ts, None, include_cost)


def _lifetime_window_facts(conn: sqlite3.Connection) -> dict:
    plan = _summary_prefix_plan(conn, 0.0)
    if plan is not None:
        path, until_ts = plan
        prefix = _cached_window_prefix(
            conn, path, "lifetime", 0.0, until_ts, True, _lifetime_month_facts,
        )
        if prefix is not None:
            return _merge_lifetime_facts([prefix, _lifetime_month_facts(conn, until_ts, None)])
    return _lifetime_month_facts(conn)


_summary_cache_lock = threading.Lock()
_summary_sealed_cache: dict[tuple, tuple[tuple[Any, ...], str, tuple]] = {}


def _reset_summary_cache_for_tests() -> None:
    with _summary_cache_lock:
        _summary_sealed_cache.clear()
    with _summary_prefix_lock:
        _summary_prefix_cache.clear()
    _invalidate_summary_prefixes()


def _sealed_summary_month(
    path: str, family: str | None, include_cost: bool,
    need_groups: bool, collect_families: bool,
) -> tuple:
    # Bounded key space: known families and boolean query shapes only. Pricing
    # revisions replace the value rather than growing another cache dimension.
    key = (path, family, include_cost, need_groups, collect_families)
    with _summary_cache_lock:
        pricing = _lifetime_pricing_signature() if include_cost else ""
        file_before_open = _file_stat_signature(path)
        conn = _open_readonly(path)
        try:
            before = _sealed_read_signature(path, conn)
            stable_open = file_before_open == before[1] and before[1] is not None
            cached = _summary_sealed_cache.get(key)
            if stable_open and cached is not None and cached[:2] == (before, pricing):
                return copy.deepcopy(cached[2])
            value = _aggregate_summary_month(
                conn, 0.0, family, include_cost, need_groups, collect_families,
            )
            after = _sealed_read_signature(path, conn)
            pricing_after = _lifetime_pricing_signature() if include_cost else ""
            if stable_open and before == after and pricing == pricing_after:
                _summary_sealed_cache[key] = (after, pricing, copy.deepcopy(value))
            else:
                _summary_sealed_cache.pop(key, None)
            return value
        finally:
            conn.close()


def _summary_month(
    conn: sqlite3.Connection, since_ts: float, family: str | None,
    include_cost: bool, need_groups: bool, collect_families: bool,
    sealed_paths: set[str],
) -> tuple:
    # Moving/nonzero windows keep their existing live SQL. This change targets
    # full-history repeats without caching unbounded timestamp combinations.
    if since_ts == 0.0 and _log_dir is not None and family in (None, *_FAMILY_UPSTREAM):
        raw_path = next(
            (str(row[2]) for row in conn.execute("PRAGMA database_list").fetchall()
             if row[1] == "main"),
            "",
        )
        if raw_path:
            path = str(Path(raw_path).resolve())
            current_path, _ = _current_db_path()
            if path != str(Path(current_path).resolve()):
                sealed_paths.add(path)
                return _sealed_summary_month(
                    path, family, include_cost, need_groups, collect_families,
                )
    return _aggregate_summary_month(
        conn, since_ts, family, include_cost, need_groups, collect_families,
    )


def stats_summary(
    since_ts: float,
    group_by: str | None = None,
    summary_top_limit: int = 3,
    group_limit: int = 10,
    family: str | None = None,
    include_cost: bool = True,
    include_family_slices: bool = False,
) -> dict:
    """跨月统计聚合。

    返回结构：
      {
        "overall": {汇总字段},
        "by_channel": [{"key": str, "metrics": {...}}, ...],   # group_by=None: top {summary_top_limit}
        "by_model":   [...],                                    # group_by="model": 展开 top {group_limit}
        "by_apikey":  [...],
        "recent_errors":       [...],   # 5 条
        "recent_calls":        [...],   # 3 条
        "recent_cache_misses": [...],   # 3 条有输入量且未读缓存的成功请求
      }

    group_by 决定哪个维度展开到 group_limit；其它两个维度保持 summary_top_limit。
    group_by=None 时三个维度都只取 summary_top_limit。
    """
    include_cost = bool(include_cost and model_pricing.settings().enabled)
    conns = _iter_month_conns(since_ts)
    need_groups = bool(summary_top_limit > 0 or group_by in _GROUP_BY_COLS)
    collect_families = bool(include_family_slices and family is None)
    raw = _new_summary_month_agg(collect_families)
    (overall_agg, by_channel, by_model, by_apikey, recent_errors, recent_calls, recent_cache_misses, family_aggs, object_cost_maps, model_channel_attempt_rows, model_channel_missing_rows) = raw
    sealed_paths: set[str] = set()
    try:
        for conn, _ in conns:
            partial = _summary_month(
                conn, since_ts, family, include_cost, need_groups, collect_families,
                sealed_paths,
            )
            _merge_summary_month(raw, partial)
    finally:
        for conn, close_fn in conns:
            try:
                close_fn()
            except Exception:
                pass

    if since_ts == 0.0:
        with _summary_cache_lock:
            for key in list(_summary_sealed_cache):
                if key[0] not in sealed_paths:
                    _summary_sealed_cache.pop(key, None)

    recent_errors.sort(key=lambda r: r["created_at"], reverse=True)
    recent_errors = recent_errors[:5]
    recent_calls.sort(key=lambda r: r["created_at"], reverse=True)
    recent_calls = recent_calls[:3]
    recent_cache_misses.sort(key=lambda r: r["created_at"], reverse=True)
    recent_cache_misses = recent_cache_misses[:3]

    def _finalize_dim(agg: dict[str, dict], top: int) -> list[dict]:
        out = [{"key": k, "metrics": _finalize_group(v)} for k, v in agg.items()]
        out.sort(key=lambda g: g["metrics"]["total_prompt_tokens"] or 0, reverse=True)
        return out[:top]

    # 按 group_by 决定每个维度的展开数量
    channel_top = group_limit if group_by == "channel" else summary_top_limit
    model_top   = group_limit if group_by == "model"   else summary_top_limit
    apikey_top  = group_limit if group_by == "apikey"  else summary_top_limit

    result = {
        "overall": _finalize_overall(overall_agg),
        "by_channel": _finalize_dim(by_channel, channel_top),
        "by_model":   _finalize_dim(by_model,   model_top),
        "by_apikey":  _finalize_dim(by_apikey,  apikey_top),
        "recent_errors": recent_errors,
        "recent_calls": recent_calls,
        "recent_cache_misses": recent_cache_misses,
    }
    if family_aggs:
        result["family_results"] = {
            fam: {
                "overall": _finalize_overall(targets[0]),
                "by_channel": _finalize_dim(targets[1], channel_top),
                "by_model": _finalize_dim(targets[2], model_top),
                "by_apikey": _finalize_dim(targets[3], apikey_top),
                "recent_errors": [],
                "recent_calls": [],
                "recent_cache_misses": [],
            }
            for fam, targets in family_aggs.items()
        }
        result["object_cost_maps"] = object_cost_maps
        if include_cost:
            result["model_channel_attempt_rows"] = model_channel_attempt_rows
            result["model_channel_missing_rows"] = model_channel_missing_rows
    return result


def _token_stats_from_group(metrics: dict) -> dict:
    """把 stats_summary 的分组字段无损映射为对象统计字段。"""
    cache_creation = int(metrics.get("total_cache_creation") or 0)
    cache_read = int(metrics.get("total_cache_read") or 0)
    prompt = int(metrics.get("total_prompt_tokens") or 0)
    return {
        "total": int(metrics.get("total") or 0),
        "success_count": int(metrics.get("success_count") or 0),
        "error_count": int(metrics.get("error_count") or 0),
        "input": prompt - cache_creation - cache_read,
        "output": int(metrics.get("total_output_tokens") or 0),
        "cache_creation": cache_creation,
        "cache_read": cache_read,
        "avg_tps": metrics.get("avg_tps"),
        "max_tps": metrics.get("max_tps"),
        "min_tps": metrics.get("min_tps"),
        "cost_ticks": int(metrics.get("cost_ticks") or 0),
        "actual_cost_ticks": int(metrics.get("actual_cost_ticks") or 0),
        "estimated_cost_ticks": int(metrics.get("estimated_cost_ticks") or 0),
        "actual_costed_success": int(metrics.get("actual_costed_success") or 0),
        "estimated_costed_success": int(metrics.get("estimated_costed_success") or 0),
        "costed_success": int(metrics.get("costed_success") or 0),
        "unpriced_success": int(metrics.get("unpriced_success") or 0),
        "service_tier_counts": dict(metrics.get("service_tier_counts") or {}),
    }


def stats_period_snapshot(since_ts: float, *, include_cost: bool = True) -> dict:
    """构建菜单共享的 period 快照。

    all/anthropic/openai 与 channel/model/apikey 切片在同一轮连接遍历中完成；
    attempt ledger、金额估算和 xAI actual cost 事实只处理一次。对象 map 与旧
    ``tokens_for_channel`` / ``tokens_for_apikey`` 使用相同 token、TPS 和计费桶。
    """
    # 菜单对象规模远小于此上限；取完整维度后由 UI 自己切 Top N。
    summary = stats_summary(
        since_ts,
        summary_top_limit=1_000_000,
        group_limit=1_000_000,
        include_cost=include_cost,
        include_family_slices=True,
    )
    families = summary.pop("family_results", {})
    object_cost_maps = summary.pop("object_cost_maps", ({}, {})) or ({}, {})
    model_channel_attempt_rows = summary.pop("model_channel_attempt_rows", None)
    model_channel_missing_rows = summary.pop("model_channel_missing_rows", None)
    by_channel = {
        str(row.get("key") or "?"): _token_stats_from_group(row.get("metrics") or {})
        for row in summary.get("by_channel") or []
    }
    by_apikey = {
        str(row.get("key") or "?"): _token_stats_from_group(row.get("metrics") or {})
        for row in summary.get("by_apikey") or []
    }
    cost_fields = tuple(_new_cost_agg())
    for target_map, exact_costs in zip((by_channel, by_apikey), object_cost_maps):
        for key, stats in target_map.items():
            exact = exact_costs.get(key) or _new_cost_agg()
            for field in cost_fields:
                stats[field] = exact[field]
    return {
        "since_ts": float(since_ts),
        "summary": summary,
        "families": families,
        "model_channels": channels_by_requested_model(
            since_ts,
            precomputed_attempt_rows=(
                model_channel_attempt_rows
                if datetime.fromtimestamp(since_ts, _BJT).strftime("%Y-%m")
                   == datetime.now(_BJT).strftime("%Y-%m")
                else None
            ),
            precomputed_missing_rows=(
                model_channel_missing_rows
                if datetime.fromtimestamp(since_ts, _BJT).strftime("%Y-%m")
                   == datetime.now(_BJT).strftime("%Y-%m")
                else None
            ),
        ),
        "by_channel": by_channel,
        "by_apikey": by_apikey,
    }


def request_totals_by_apikey() -> dict[str, int]:
    """按 API Key 批量返回全历史调用次数，仅用于列表中的“历史 N 次”。"""
    totals: dict[str, int] = {}
    current_path, _ = _current_db_path()
    for _, path in _monthly_log_files():
        if path == current_path:
            conn = _get_conn()
            close_fn = None
        else:
            conn = _open_readonly(path)
            close_fn = conn.close
        try:
            rows = conn.execute(
                """SELECT COALESCE(api_key_name, '?') AS api_key_name, COUNT(*) AS total
                     FROM request_log GROUP BY api_key_name"""
            ).fetchall()
            for row in rows:
                key = str(row["api_key_name"] or "?")
                totals[key] = totals.get(key, 0) + int(row["total"] or 0)
        except Exception as exc:
            raise HistoricalLogError(f"request_totals_by_apikey failed: {exc}") from exc
        finally:
            if close_fn is not None:
                close_fn()
    return totals


# ─── 聚合辅助 ──────────────────────────────────────────────────────

_OVERALL_FIELDS = [
    "total", "success_count", "error_count", "pending_count",
    "total_retries", "retried_requests", "affinity_hits", "cache_eligible_requests",
    "success_with_cache_hit", "success_with_cache_write",
    "total_input_tokens", "total_output_tokens",
    "total_cache_creation", "total_cache_read",
    "sum_connect_ms", "cnt_connect",
    "sum_first_token_ms", "cnt_first_token",
    "sum_total_ms", "cnt_total",
]


def _new_overall_agg() -> dict:
    bucket = {k: 0 for k in _OVERALL_FIELDS}
    bucket.update(_new_cost_agg())
    return bucket


def _accumulate(agg: dict, row) -> None:
    for k in _OVERALL_FIELDS:
        agg[k] = (agg.get(k) or 0) + (row[k] or 0)


def _finalize_overall(agg: dict) -> dict:
    def _avg(s, c):
        return (s / c) if c > 0 else None
    out = {
        "total": agg["total"],
        "success_count": agg["success_count"],
        "error_count": agg["error_count"],
        "pending_count": agg["pending_count"],
        "total_retries": agg["total_retries"],
        "retried_requests": agg["retried_requests"],
        "affinity_hits": agg["affinity_hits"],
        "cache_eligible_requests": agg["cache_eligible_requests"],
        "success_with_cache_hit": agg["success_with_cache_hit"],
        "success_with_cache_write": agg["success_with_cache_write"],
        "total_input_tokens": agg["total_input_tokens"],
        "total_output_tokens": agg["total_output_tokens"],
        "total_cache_creation": agg["total_cache_creation"],
        "total_cache_read": agg["total_cache_read"],
        "avg_connect_ms": _avg(agg["sum_connect_ms"], agg["cnt_connect"]),
        "avg_first_token_ms": _avg(agg["sum_first_token_ms"], agg["cnt_first_token"]),
        "avg_total_ms": _avg(agg["sum_total_ms"], agg["cnt_total"]),
        "cost_ticks": agg["cost_ticks"],
        "actual_cost_ticks": agg["actual_cost_ticks"],
        "estimated_cost_ticks": agg["estimated_cost_ticks"],
        "actual_costed_success": agg["actual_costed_success"],
        "estimated_costed_success": agg["estimated_costed_success"],
        "costed_success": agg["costed_success"],
        "unpriced_success": agg["unpriced_success"],
    }
    out.update(_finalize_tps(agg))
    return out


_GROUP_FIELDS = [
    "total", "success_count", "error_count", "pending_count",
    "total_retries", "retried_requests", "affinity_hits", "cache_eligible_requests",
    "hit_requests", "write_requests",
    "total_prompt_tokens", "total_output_tokens",
    "total_cache_creation", "total_cache_read",
    "sum_connect_ms", "cnt_connect",
    "sum_first_token_ms", "cnt_first_token",
]


def _new_group_agg() -> dict:
    bucket = {k: 0 for k in _GROUP_FIELDS}
    bucket.update(_new_cost_agg())
    return bucket


def _new_cost_agg() -> dict:
    return {
        "cost_ticks": 0,
        "actual_cost_ticks": 0,
        "estimated_cost_ticks": 0,
        "actual_costed_success": 0,
        "estimated_costed_success": 0,
        "costed_success": 0,
        "unpriced_success": 0,
    }


def _add_cost(bucket: dict, ticks: int, rows: int, *, actual: bool) -> None:
    value = max(0, int(ticks or 0))
    count = max(0, int(rows or 0))
    bucket["cost_ticks"] = int(bucket.get("cost_ticks") or 0) + value
    source_key = "actual_cost_ticks" if actual else "estimated_cost_ticks"
    bucket[source_key] = int(bucket.get(source_key) or 0) + value
    source_count_key = (
        "actual_costed_success" if actual else "estimated_costed_success"
    )
    bucket[source_count_key] = int(bucket.get(source_count_key) or 0) + count
    bucket["costed_success"] = int(bucket.get("costed_success") or 0) + count


def _add_unpriced(bucket: dict, rows: int) -> None:
    bucket["unpriced_success"] = int(bucket.get("unpriced_success") or 0) + max(
        0, int(rows or 0)
    )


def _add_service_tier(bucket: dict, service_tier: str | None) -> None:
    tier = str(service_tier or "").strip().lower()
    if not tier:
        return
    counts = bucket.setdefault("service_tier_counts", {})
    counts[tier] = int(counts.get(tier) or 0) + 1


def _accumulate_group(agg: dict, row) -> None:
    for k in _GROUP_FIELDS:
        agg[k] = (agg.get(k) or 0) + (row[k] or 0)


def _finalize_group(agg: dict) -> dict:
    out = dict(agg)
    out["avg_connect_ms"] = (
        out["sum_connect_ms"] / out["cnt_connect"] if out["cnt_connect"] > 0 else None
    )
    out["avg_first_token_ms"] = (
        out["sum_first_token_ms"] / out["cnt_first_token"] if out["cnt_first_token"] > 0 else None
    )
    out.update(_finalize_tps(agg))
    return out


# ─── reasoning effort 提取 ──────────────────────────────────────

# budget_tokens → effort 映射（与 cc_mimicry._budget_to_effort 保持一致，
# 即老大之前定的"默认提一档"策略：16384→max, 8192→xhigh, 2048→high, 其余→medium）
def _budget_to_effort_for_log(budget) -> str:
    try:
        b = int(budget)
    except (TypeError, ValueError):
        return "max"
    if b >= 16384:
        return "max"
    if b >= 8192:
        return "xhigh"
    if b >= 2048:
        return "high"
    return "medium"



# ─── Fast mode 提取 ──────────────────────────────────────────────

_FAST_MODE_BETA = "fast-mode-2026-02-01"


def _split_beta_tokens(value) -> list[str]:
    if not value:
        return []
    if isinstance(value, (list, tuple, set)):
        out: list[str] = []
        for item in value:
            out.extend(_split_beta_tokens(item))
        return out
    return [x.strip() for x in str(value).split(",") if x.strip()]


def _get_header(headers: dict | None, name: str) -> str | None:
    if not isinstance(headers, dict):
        return None
    name_l = name.lower()
    for k, v in headers.items():
        if str(k).lower() == name_l:
            return str(v)
    return None


def extract_fast_mode(
    body: dict | None,
    ingress_protocol: str = "anthropic",
    headers: dict | None = None,
) -> bool:
    """Return whether the downstream explicitly requested accelerated routing.

    Anthropic Fast mode is represented by ``speed=fast`` plus the
    ``fast-mode-2026-02-01`` beta header.  OpenAI-family acceleration is
    ``service_tier=priority`` (Fast) or ``service_tier=ultrafast``.  The summary
    column remains boolean for schema compatibility; ``actual_service_tier``
    preserves the exact tier observed from the upstream response.
    """
    if isinstance(body, dict):
        if body.get("_parrot_wants_fast_mode") is True:
            return True
        if str(body.get("speed") or "").strip().lower() == "fast":
            return True
        if str(body.get("service_tier") or "").strip().lower() in {
            "priority", "ultrafast",
        }:
            return True
        for key in (
            "betas", "anthropic_beta", "anthropic-beta", "anthropic_betas",
            "_parrot_downstream_betas",
        ):
            if _FAST_MODE_BETA in set(_split_beta_tokens(body.get(key))):
                return True

    for key in ("anthropic-beta", "anthropic_beta"):
        if _FAST_MODE_BETA in set(_split_beta_tokens(_get_header(headers, key))):
            return True

    return False


def update_pending_fast_mode_from_upstream(
    request_id: str | RequestLogHandle,
    upstream_body: dict | str | bytes | bytearray | None,
    upstream_headers: dict | None = None,
    *,
    dispatch_metadata: UpstreamDispatchMetadata | None = None,
) -> bool | None:
    """Sync the summary Fast badge from the actual upstream wire payload.

    ``request_detail.request_body`` deliberately remains the sanitized downstream
    request.  Only ``request_log.fast_mode`` is refreshed, so candidate failover
    can replace a previous candidate's forced mode with the mode actually used by
    the next candidate.

    Returns the detected state, or ``None`` when the payload is not a JSON object
    and therefore cannot authoritatively replace the current summary value.
    """
    if dispatch_metadata is not None:
        enabled = dispatch_metadata.fast_mode
        update_pending(request_id, fast_mode=1 if enabled else 0)
        return enabled

    payload = upstream_body
    if isinstance(payload, (bytes, bytearray)):
        try:
            payload = bytes(payload).decode("utf-8")
        except Exception:
            return None
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except Exception:
            return None
    if not isinstance(payload, dict):
        return None

    enabled = extract_fast_mode(payload, headers=upstream_headers)
    update_pending(request_id, fast_mode=1 if enabled else 0)
    return enabled


def record_upstream_dispatch(
    request_id: str | RequestLogHandle,
    attempt_id: int | RowLogHandle | None,
    request_body: Any = None,
    upstream_headers: dict | None = None,
    *,
    dispatch_metadata: UpstreamDispatchMetadata | None = None,
    dispatched_at: float | None = None,
) -> bool | None:
    """Persist adjacent Fast-badge and retry-dispatch facts in one transaction.

    This narrow API is used only where both facts become authoritative at the
    same pre-send boundary (Responses WS create frames). HTTP retains separate
    build, route, and physical-dispatch visibility points.
    """

    request = _request_handle(request_id)
    retry = (
        _row_handle(attempt_id, table="retry_chain", request=request)
        if attempt_id is not None else None
    )
    different_db = bool(retry is not None and retry.db != request.db)

    payload: dict[str, Any] | None = None
    if dispatch_metadata is not None:
        enabled: bool | None = bool(dispatch_metadata.fast_mode)
    else:
        payload = _outbound_payload(request_body)
        enabled = (
            extract_fast_mode(payload, headers=upstream_headers)
            if payload is not None else None
        )

    if different_db:
        # Compatibility fallback for synthetic/pre-handle callers. Production
        # RowLogHandles share the request DB and take the one-transaction path.
        if enabled is not None:
            update_pending(request, fast_mode=1 if enabled else 0)
        try:
            mark_retry_attempt_dispatch(
                retry,
                payload if payload is not None else request_body,
                dispatch_metadata=dispatch_metadata,
                dispatched_at=dispatched_at,
            )
        except Exception:
            pass
        return enabled

    with _write_lock:
        conn = _get_conn_for_ref(request.db)
        changed = False
        if enabled is not None:
            conn.execute(
                "UPDATE request_log SET fast_mode=? WHERE request_id=?",
                (1 if enabled else 0, request.request_id),
            )
            changed = True
        if retry is not None:
            if not conn.in_transaction:
                conn.execute("BEGIN")
            # The former two-call sequence treated the Fast update as required
            # but dispatch diagnostics as best effort. A savepoint preserves that
            # recovery behavior while the successful path uses one commit.
            conn.execute("SAVEPOINT upstream_dispatch")
            try:
                dispatch_changed = _mark_retry_attempt_dispatch_locked(
                    conn,
                    retry,
                    payload if payload is not None else request_body,
                    dispatch_metadata,
                    dispatched_at,
                )
            except Exception:
                conn.execute("ROLLBACK TO upstream_dispatch")
                conn.execute("RELEASE upstream_dispatch")
            else:
                conn.execute("RELEASE upstream_dispatch")
                changed = dispatch_changed or changed
        if changed:
            conn.commit()
        elif conn.in_transaction:
            conn.rollback()
    return enabled


def extract_reasoning_effort(body: dict, ingress_protocol: str = "anthropic") -> str | None:
    """从请求 body 中提取归一化的思考强度。

    返回小写字符串（如 low / medium / high / xhigh / max）或 None（未开启思考）。
    不做枚举硬校验——未来新增档位（如 ultra）能自动透传。

    Anthropic 入口：
      1. output_config.effort（显式指定，最高优先）
      2. thinking.type=enabled/adaptive + budget_tokens → _budget_to_effort 推断
      3. thinking.type=disabled / 无 thinking → None
    OpenAI chat 入口：
      1. reasoning_effort（顶层字段）
    OpenAI responses / responses_ws 入口：
      1. reasoning.effort
    """
    if not isinstance(body, dict):
        return None

    if ingress_protocol == "anthropic":
        # 优先看 output_config.effort（客户端显式指定）
        oc = body.get("output_config")
        if isinstance(oc, dict):
            eff = oc.get("effort")
            if isinstance(eff, str) and eff.strip():
                return eff.strip().lower()
        # 其次看 thinking 字段
        t = body.get("thinking")
        if isinstance(t, dict):
            ttype = t.get("type")
            if ttype in ("enabled", "adaptive"):
                # 有 budget_tokens → 推断档位
                bt = t.get("budget_tokens")
                if bt is not None:
                    return _budget_to_effort_for_log(bt)
                # enabled 但没指定 budget → 默认 max
                return "max"
            # disabled / 其他 → 未开启思考
        return None

    if ingress_protocol == "chat":
        # OpenAI chat: 顶层 reasoning_effort
        eff = body.get("reasoning_effort")
        if isinstance(eff, str) and eff.strip():
            return eff.strip().lower()
        return None

    if ingress_protocol in ("responses", "responses_ws"):
        # OpenAI responses: reasoning.effort
        reasoning = body.get("reasoning")
        if isinstance(reasoning, dict):
            eff = reasoning.get("effort")
            if isinstance(eff, str) and eff.strip():
                return eff.strip().lower()
        return None

    return None


# ─── 上游模型观测（降级 / 安全审查）────────────────────────────────


def _upstream_observation(
    response_body: Any,
    outbound_model: Any,
    *,
    channel_key: str = "",
    channel_type: str = "",
    upstream_protocol: str = "",
    response_signals: model_reroute.ResponseModelSignals | None = None,
    http_header_model: str | None = None,
) -> tuple[str | None, str | None, str | None]:
    """Return (effective model, safety review JSON, model conflict JSON).

    Only OpenAI OAuth and OpenAI-protocol API channels are observed. A dated
    snapshot name on an API channel is a normal answer, and other providers
    (xAI, Cursor, Claude) routinely answer with their own resolved model — reading
    those as a "reroute" would flag ordinary traffic as a downgrade.

    Auxiliary to billing: any extraction failure must never break log writing,
    so this swallows every exception and degrades to "no observation".
    """
    try:
        if not model_reroute.observes_channel(channel_key, channel_type, upstream_protocol):
            return None, None, None
    except Exception:
        return None, None, None
    try:
        # Independent, pre-truncation evidence is authoritative even when empty.
        # Old callers keep the body-only path; logging/body switches do not own
        # these small model/safety facts.
        signals = (response_signals if response_signals is not None
                   else model_reroute.extract_response_signals(response_body))
    except Exception:
        return None, None, None
    conflict_json = None
    try:
        if model_reroute.is_openai_oauth_channel(channel_key):
            conflict = model_reroute.model_conflict(signals, http_header_model)
            if conflict:
                conflict_json = json.dumps(conflict, ensure_ascii=False, separators=(",", ":"))
        actual = model_reroute.resolve_actual_model(
            outbound_model=outbound_model, signals=signals,
            http_header_model=http_header_model,
        )
    except Exception:
        actual = None
    try:
        review_json = model_reroute.encode_safety_review(signals.safety_review)
    except Exception:
        review_json = None
    return (None if conflict_json else actual), review_json, conflict_json


def _notify_upstream_observation(
    request_id: str | RequestLogHandle,
    *,
    actual_model: str | None,
    final_channel_key: str,
    final_channel_type: str,
    outbound_model: str,
    model_signal_conflict: str | None = None,
) -> None:
    """Emit a model change/conflict alert for one persisted observation.

    Only the alert for an actual reroute on an OpenAI OAuth channel is sent;
    ``model_reroute.notify_reroute`` owns that decision plus the mute/throttle
    rules. Notification is auxiliary, so every failure is swallowed here.
    """
    if not actual_model and not model_signal_conflict:
        return
    try:
        handle = _request_handle(request_id)
        conn = _get_conn_for_ref(handle.db)
        row = conn.execute(
            "SELECT api_key_name, requested_model FROM request_log WHERE request_id=?",
            (handle.request_id,),
        ).fetchone()
        api_key_name = str(row["api_key_name"] or "") if row is not None else ""
        requested_model = str(row["requested_model"] or "") if row is not None else ""
        model_reroute.on_log_observation({
            "request_id": handle.request_id,
            "api_key_name": api_key_name,
            "requested_model": requested_model,
            "final_model": outbound_model,
            "upstream_actual_model": actual_model,
            "model_signal_conflict": model_signal_conflict,
            "final_channel_key": final_channel_key,
            "final_channel_type": final_channel_type,
        })
    except Exception as exc:
        print(f"[log_db] reroute notify failed: {type(exc).__name__}: {exc}")


def record_upstream_model_observation(
    request_id: str | RequestLogHandle,
    *,
    actual_model: str | None = None,
    safety_review: str | None = None,
) -> bool:
    """Persist the effective-upstream-model and safety-review facts for one row.

    Narrow by design: ``finish_success`` / ``finish_error`` enumerate the columns
    they update, so this hook refreshes only these two facts and cannot clobber
    the rest of the summary row. Returns True when a row was updated.
    """
    handle = _request_handle(request_id)
    with _write_lock:
        conn = _get_conn_for_ref(handle.db)
        cur = conn.execute(
            "UPDATE request_log SET upstream_actual_model=?, safety_review=? "
            "WHERE request_id=?",
            (actual_model, safety_review, handle.request_id),
        )
        changed = bool(cur.rowcount)
        conn.commit()
        if _request_handles.get(handle.request_id) == handle:
            _release_request_handle(handle.request_id)
        return changed
