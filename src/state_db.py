"""Compatibility-named public facade for the unified :class:`StateStore`.

There is no database connection, SQL, or file path exposed here.  The module
keeps the established domain API while all state ownership and persistence live
in one StateStore instance.
"""
from __future__ import annotations
import json
import os
import threading
import time
from contextlib import contextmanager
from typing import Any, Iterable

from . import config
from .state_store import StateStore, validate_distinct_paths

_store: StateStore | None = None
_init_lock = threading.Lock()
_migration_report: dict[str, Any] | None = None

def _paths() -> tuple[str, str, str]:
    cfg = config.get()
    old = str(cfg.get("stateDbPath") or "state.db")
    legacy = old if os.path.isabs(old) else os.path.join(config.DATA_DIR, old)
    def resolve(name: str, default: str) -> str:
        value = str(cfg.get(name) or default)
        return value if os.path.isabs(value) else os.path.join(config.DATA_DIR, value)
    return resolve("runtimeStatePath", "runtime-cache.json"), resolve("durableStatePath", "durable-state.json"), legacy

def get_store() -> StateStore:
    if _store is None: raise RuntimeError("state store not started")
    return _store

def _manifest_path(runtime: str) -> str:
    return os.path.join(os.path.dirname(os.path.abspath(runtime)), "state-migration.json")


def _read_manifest(path: str) -> dict[str, Any] | None:
    try:
        with open(path, "r", encoding="utf-8") as handle:
            value = json.load(handle)
        return value if isinstance(value, dict) and value.get("version") == 2 else None
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        print(f"[state_store] migration manifest ignored ({path}): {exc}")
        return None


def _write_manifest(path: str, value: dict[str, Any]) -> None:
    directory = os.path.dirname(path) or "."
    temp = path + f".{os.getpid()}.{threading.get_ident()}.tmp"
    encoded = (json.dumps(value, ensure_ascii=False, sort_keys=True,
                          separators=(",", ":")) + "\n").encode()
    try:
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(encoded); handle.flush(); os.fsync(handle.fileno())
        with open(temp, "r", encoding="utf-8") as handle:
            if json.load(handle) != value: raise RuntimeError("manifest verification mismatch")
        os.replace(temp, path); os.chmod(path, 0o600)
        dfd = os.open(directory, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try: os.fsync(dfd)
        finally: os.close(dfd)
    finally:
        try: os.unlink(temp)
        except FileNotFoundError: pass


def migration_report() -> dict[str, Any] | None:
    return json.loads(json.dumps(_migration_report)) if _migration_report else None


def _verified_snapshot_generations(runtime: str, durable: str) -> dict[str, int]:
    verified: dict[str, int] = {}
    for kind, path in (("runtime", runtime), ("durable", durable)):
        generations = []
        for candidate in (path, path + ".bak"):
            try: generations.append(StateStore.read_snapshot(candidate, kind)[0])
            except Exception: pass
        if generations: verified[kind] = max(generations)
    return verified


def init() -> None:
    global _store, _migration_report
    with _init_lock:
        if _store is not None and _store.health()["started"]: return
        runtime, durable, legacy = _paths()
        manifest_path = _manifest_path(runtime)
        artifacts = StateStore.artifact_paths(runtime, durable, manifest_path)
        artifacts.update({"stateDbPath": legacy, "stateDbWal": legacy + "-wal",
                          "stateDbShm": legacy + "-shm", "stateDbJournal": legacy + "-journal"})
        validate_distinct_paths(artifacts)
        for path in (runtime, durable):
            parent = os.path.dirname(os.path.abspath(path)) or "."
            if not os.path.exists(parent): os.makedirs(parent, mode=0o700, exist_ok=True)
            if not os.path.isdir(parent) or not os.access(parent, os.W_OK | os.X_OK):
                raise PermissionError(
                    f"state path parent is not writable: {parent}; mount DATA_DIR writable "
                    "or grant the Parrot process access to the custom absolute path")
        store = StateStore(runtime, durable, manifest_path=manifest_path)
        store.start()
        try:
            from .state_migration import LegacyUnavailable, inspect_with_recovery, source_fingerprint, content_revision
            manifest = _read_manifest(manifest_path)
            verified = _verified_snapshot_generations(runtime, durable)
            try:
                current = source_fingerprint(legacy)
            except LegacyUnavailable as exc:
                if not verified: raise
                _migration_report = {"status": "source-unavailable", "path": legacy, "error": str(exc)}
                print(f"[state_store] legacy source unavailable; retaining verified JSON; path={legacy} error={exc}")
                _store = store
                return
            recorded = (manifest or {}).get("snapshot_generations") or {}
            snapshots_cover_manifest = bool(recorded and all(
                kind in verified and isinstance(generation, int) and verified[kind] >= generation
                for kind, generation in recorded.items()))
            unchanged = bool(manifest and snapshots_cover_manifest and
                             content_revision(manifest.get("source", {})) == content_revision(current))
            if unchanged:
                _migration_report = {"status": "unchanged", "source": current,
                                     "manifest": manifest_path}
            else:
                report = inspect_with_recovery(legacy, config.DATA_DIR)
                _migration_report = report
                status = report["status"]
                if verified and status in {"backup", "rebuilt-empty"}:
                    # Historical backups are initialization-only. A failed changed
                    # source must remain pending and can never roll verified JSON back.
                    print(f"[state_store] changed legacy source is unusable; retaining verified JSON; "
                          f"path={legacy} reason={report.get('corrupt_reason')}")
                elif verified and status == "missing":
                    value = {"schema": "parrot-state-migration", "version": 2,
                             "source": report["source"], "status": "snapshot-only-missing-source",
                             "snapshot_generations": verified, "completed_at": int(time.time())}
                    _write_manifest(manifest_path, value)
                    print(f"[state_store] legacy source missing; retained verified JSON generations={verified}")
                else:
                    generations = store.install_migration(report["state"])
                    value = {"schema": "parrot-state-migration", "version": 2,
                             "source": report["source"], "status": status,
                             "snapshot_generations": generations, "completed_at": int(time.time())}
                    if report.get("backup"):
                        value["backup"] = report["backup"]
                        value["corrupt_reason"] = report.get("corrupt_reason")
                    _write_manifest(manifest_path, value)
                    print(f"[state_store] installed legacy revision {report['source']['revision'][:12]} "
                          f"status={status} generations={generations}")
            _store = store
        except BaseException:
            store.close()
            raise

def flush(*, strict: bool = False) -> bool: return get_store().flush(strict=strict)
def checkpoint(*, mode: str = "TRUNCATE", strict: bool = False) -> tuple[int, int, int]:
    """Deprecated SQLite-shaped compatibility shim; flush verified JSON."""
    get_store().flush(strict=strict)
    return (0, 0, 0)
def online_backup(destination: str, *, verify: bool = True) -> str:
    raise NotImplementedError(
        "online_backup() retired with SQLite state; copy verified runtime/durable "
        "JSON snapshots and state-migration.json instead")
def health() -> dict[str, Any]: return get_store().health()
def close() -> bool:
    global _store
    if _store is None: return True
    try: return _store.close()
    finally: _store = None

def now_ms() -> int: return int(time.time() * 1000)
@contextmanager
def optional_write_timeout(timeout_ms: int = 100):
    # Historical callers used this before state initialization; keep it optional.
    if _store is None:
        yield
    else:
        with _store.optional_write_timeout(timeout_ms): yield

def _key(*parts: Any) -> str: return "\x1f".join(str(p) for p in parts)
def _get(domain: str, key: str): return get_store().get(domain, key)
def _all(domain: str): return get_store().values(domain)
def _mut(domain: str, fn, *, strict: bool | None=None): return get_store()._mutate(domain, fn, strict=strict)

COMPOSITE_KEY_FLAG = "oauth_composite_key_v1"
COMPOSITE_KEY_VERSION = "1"
def schema_meta_get(key: str) -> str | None:
    row=_get("schema_meta",key); return row.get("value") if row else None
def schema_meta_delete(key:str)->None:_mut("schema_meta",lambda d:d.pop(key,None))
def schema_meta_set(key: str,value: str)->None:
    _mut("schema_meta",lambda d:d.__setitem__(key,{"key":key,"value":value}))
def composite_key_migration_done()->bool:return schema_meta_get("oauth_composite_key_v1")=="1"
def openai_workspace_key_migration_done()->bool:return schema_meta_get("openai_workspace_key_v1")=="1"
def openai_workspace_key_migration_scope_done(scope_key:str)->bool:return schema_meta_get(f"openai_workspace_key_v2:{scope_key}")=="1"

def network_check_save(row:dict[str,Any])->None:
    key=str(row.get("key") or ""); val={"key":key,"label":str(row.get("label") or key),"category":str(row.get("category") or "other"),"ok":1 if row.get("ok") else 0,"detail":str(row.get("detail") or ""),"latency_ms":row.get("latency_ms"),"checked_at":int(row.get("checked_at") or now_ms())}
    _mut("network_check_status",lambda d:d.__setitem__(key,val))
def network_check_load(key:str):return _get("network_check_status",key)
def network_check_load_all():return sorted(_all("network_check_status"),key=lambda r:(r.get("category",""),r.get("key","")))
def network_check_delete(key:str)->None:_mut("network_check_status",lambda d:d.pop(key,None))
def network_check_delete_stale(live_keys:set[str])->None:_mut("network_check_status",lambda d:[d.pop(k,None) for k in list(d) if k not in live_keys])

def xai_video_job_save(request_id:str,*,channel_key:str,api_key_name:str,model:str,ttl_seconds:int,state_key:str|None=None)->None:
    ts=now_ms(); exp=ts+max(1,int(ttl_seconds))*1000
    def op(d):
        for k,r in list(d.items()):
            if int(r.get("expires_at") or 0)<=ts:d.pop(k,None)
        d[request_id]={"request_id":request_id,"channel_key":channel_key,"api_key_name":api_key_name,"model":model,"state_key":state_key,"created_at":ts,"expires_at":exp}
    _mut("xai_video_jobs",op,strict=True)
def xai_video_job_load(request_id:str):
    row=_get("xai_video_jobs",request_id)
    if row and int(row.get("expires_at") or 0)>now_ms():return row
    if row:xai_video_job_delete(request_id)
    return None
def xai_video_job_delete(request_id:str|None=None)->None:_mut("xai_video_jobs",lambda d:d.pop(request_id,None) if request_id else d.clear(),strict=True)
def xai_video_job_cleanup(now:int|None=None)->int:
    cutoff=int(now if now is not None else now_ms())
    def op(d):
        keys=[k for k,r in d.items() if int(r.get("expires_at") or 0)<=cutoff]
        for k in keys:d.pop(k,None)
        return len(keys)
    return _mut("xai_video_jobs",op,strict=True)

def perf_save(channel_key:str,model:str,stats:dict[str,Any])->None:
    row={"channel_key":channel_key,"model":model,"total_requests":int(stats.get("total_requests",0)),"success_count":int(stats.get("success_count",0)),"recent_requests":int(stats.get("recent_requests",0)),"recent_success_count":int(stats.get("recent_success_count",0)),"avg_connect_ms":float(stats.get("avg_connect_ms",0)),"avg_first_byte_ms":float(stats.get("avg_first_byte_ms",0)),"avg_total_ms":float(stats.get("avg_total_ms",0)),"last_updated":int(stats.get("last_updated",now_ms()))}
    if stats.get("recent_outcomes") is not None:row["recent_outcomes"]=str(stats["recent_outcomes"])
    _mut("performance_stats",lambda d:d.__setitem__(_key(channel_key,model),row))
def perf_load(channel_key:str,model:str):return _get("performance_stats",_key(channel_key,model))
def perf_load_all():return _all("performance_stats")
def perf_delete(channel_key:str|None=None,model:str|None=None)->None:
    _mut("performance_stats",lambda d:[d.pop(k,None) for k,r in list(d.items()) if channel_key is None or (r.get("channel_key")==channel_key and (model is None or r.get("model")==model))])

def _rename_rows(domain:str,old:str,new:str,*,replace_conflicts:bool=False)->None:
    def op(d):
        moving=[(k,r) for k,r in list(d.items()) if r.get("channel_key")==old]
        for k,r in moving:
            nr=dict(r);nr["channel_key"]=new
            nk=_key(new,nr["model"]) if domain in ("performance_stats","channel_errors") else k
            if nk == k or replace_conflicts or nk not in d:d[nk]=nr
            if nk != k:d.pop(k,None)
    _mut(domain,op)
def perf_rename_channel(old_key:str,new_key:str)->None:
    if old_key!=new_key:_rename_rows("performance_stats",old_key,new_key,replace_conflicts=True)

def error_save(channel_key:str,model:str,error_count:int,cooldown_until:int|None,message:str|None,*,rule_id:str|None=None)->None:
    row={"channel_key":channel_key,"model":model,"error_count":error_count,"cooldown_until":cooldown_until,"last_error_message":message,"last_error_at":now_ms()}
    if rule_id:row["rule_id"]=rule_id
    _mut("channel_errors",lambda d:d.__setitem__(_key(channel_key,model),row))
def error_load(channel_key:str,model:str):return _get("channel_errors",_key(channel_key,model))
def error_load_all():return _all("channel_errors")
def error_delete(channel_key:str|None=None,model:str|None=None)->None:
    _mut("channel_errors",lambda d:[d.pop(k,None) for k,r in list(d.items()) if channel_key is None or (r.get("channel_key")==channel_key and (model is None or r.get("model")==model))])
def error_delete_models(channel_key:str,models:list[str])->None:
    wanted=set(models)
    _mut("channel_errors",lambda d:[d.pop(k,None) for k,r in list(d.items()) if r.get("channel_key")==channel_key and r.get("model") in wanted])
def error_rename_channel(old_key:str,new_key:str)->None:
    if old_key!=new_key:_rename_rows("channel_errors",old_key,new_key,replace_conflicts=True)

def affinity_upsert(fingerprint:str,channel_key:str,model:str,last_used:int|None=None,prompt_cache_key:str|None=None)->None:
    ts=last_used if last_used is not None else now_ms()
    def op(d):
        old=d.get(fingerprint); row=dict(old or {"fingerprint":fingerprint,"created_at":ts,"prompt_cache_key":None});row.update(channel_key=channel_key,model=model,last_used=ts)
        if prompt_cache_key is not None:row["prompt_cache_key"]=prompt_cache_key
        d[fingerprint]=row
    _mut("cache_affinities",op)
def affinity_touch(fingerprint:str,last_used:int|None=None)->None:
    ts=last_used if last_used is not None else now_ms();_mut("cache_affinities",lambda d:d.get(fingerprint,{}).__setitem__("last_used",ts) if fingerprint in d else None)
def affinity_load(fingerprint:str):return _get("cache_affinities",fingerprint)
def affinity_load_all():return _all("cache_affinities")
def affinity_delete(fingerprint:str|None=None)->None:_mut("cache_affinities",lambda d:d.pop(fingerprint,None) if fingerprint else d.clear())
def affinity_delete_by_channel(channel_key:str)->None:_delete_by_channel("cache_affinities",channel_key)
def affinity_delete_stale_channels(live_keys:Iterable[str])->None:_delete_stale("cache_affinities",live_keys)
def affinity_rename_channel(old_key:str,new_key:str)->None:
    if old_key!=new_key:_rename_rows("cache_affinities",old_key,new_key)
def affinity_cleanup(ttl_ms:int,*,cutoff_ms:int|None=None)->int:return _cleanup("cache_affinities",cutoff_ms if cutoff_ms is not None else now_ms()-ttl_ms)

def client_affinity_upsert(client_key:str,channel_key:str,model:str,last_used:int|None=None)->None:
    ts=last_used if last_used is not None else now_ms()
    def op(d):
        row=dict(d.get(client_key) or {"client_key":client_key,"created_at":ts});row.update(channel_key=channel_key,model=model,last_used=ts);d[client_key]=row
    _mut("client_affinities",op)
def client_affinity_load_all():return _all("client_affinities")
def client_affinity_delete(client_key:str|None=None)->None:_mut("client_affinities",lambda d:d.pop(client_key,None) if client_key else d.clear())
def client_affinity_delete_by_channel(channel_key:str)->None:_delete_by_channel("client_affinities",channel_key)
def client_affinity_delete_stale_channels(live_keys:Iterable[str])->None:_delete_stale("client_affinities",live_keys)
def client_affinity_rename_channel(old_key:str,new_key:str)->None:
    if old_key!=new_key:_rename_rows("client_affinities",old_key,new_key)
def client_affinity_cleanup(ttl_ms:int,*,cutoff_ms:int|None=None)->int:return _cleanup("client_affinities",cutoff_ms if cutoff_ms is not None else now_ms()-ttl_ms)
def _delete_by_channel(domain,key):_mut(domain,lambda d:[d.pop(k,None) for k,r in list(d.items()) if r.get("channel_key")==key])
def _delete_stale(domain,live):
    live=set(live);_mut(domain,lambda d:[d.pop(k,None) for k,r in list(d.items()) if r.get("channel_key") not in live])
def _cleanup(domain,cutoff):
    def op(d):
        keys=[k for k,r in d.items() if int(r.get("last_used") or 0)<cutoff]
        for k in keys:d.pop(k,None)
        return len(keys)
    return _mut(domain,op)

def provider_usage_load(account_id:str):return _get("api_provider_usage_cache",account_id)
def provider_usage_load_all():return _all("api_provider_usage_cache")
def provider_usage_set_fetched_at(account_id:str,fetched_at:int)->None:
    _mut("api_provider_usage_cache",lambda d:d.get(account_id,{}).__setitem__("fetched_at",fetched_at) if account_id in d else None)
def provider_usage_save_success(account_id:str,adapter_id:str,snapshot:dict,retry_after:int|None=None)->None:
    row={"account_id":account_id,"adapter_id":adapter_id,"snapshot_json":json.dumps(snapshot,ensure_ascii=False,separators=(",",":")),"fetched_at":now_ms(),"last_error":None,"error_at":None,"retry_after":retry_after};_mut("api_provider_usage_cache",lambda d:d.__setitem__(account_id,row))
def provider_usage_save_error(account_id:str,adapter_id:str,error:str,retry_after:int|None=None)->None:
    def op(d):
        row=dict(d.get(account_id) or {"account_id":account_id,"snapshot_json":None,"fetched_at":None});row.update(adapter_id=adapter_id,last_error=str(error)[:160],error_at=now_ms(),retry_after=retry_after);d[account_id]=row
    _mut("api_provider_usage_cache",op)
def provider_usage_delete(account_id:str)->None:_mut("api_provider_usage_cache",lambda d:d.pop(account_id,None))

_QUOTA_COLUMNS = ("account_key","email","fetched_at","last_passive_update_at","five_hour_util","five_hour_reset","seven_day_util","seven_day_reset","thirty_day_util","thirty_day_reset","sonnet_util","sonnet_reset","opus_util","opus_reset","fable_util","fable_reset","extra_used","extra_limit","extra_util","raw_data","codex_primary_used_pct","codex_primary_reset_sec","codex_primary_reset_at","codex_primary_window_min","codex_secondary_used_pct","codex_secondary_reset_sec","codex_secondary_reset_at","codex_secondary_window_min","codex_primary_over_secondary_pct","codex_window_observations","codex_rate_limits","codex_credits_has_credits","codex_credits_unlimited","codex_credits_balance","codex_rate_limit_reached_type","codex_active_observed_at","codex_credits_observed_at","codex_rate_limit_reached_at","codex_usage_failed_at","codex_wham_reached_type","codex_wham_reached_at","codex_wham_gate_retired","claude_window_observations")
_QUOTA_COLUMNS += ("antigravity_summary",)
def _quota_defaults(row:dict[str,Any])->dict[str,Any]:return {column:row.get(column) for column in _QUOTA_COLUMNS}

def _quota_display_email(account_key:str)->str:
    if ":" not in account_key:return account_key
    provider,identity=account_key.split(":",1)
    return identity.split(":",1)[0] if provider in {"openai","xai"} and ":" in identity else identity
def quota_load(account_key_or_email:str):
    exact=_get("oauth_quota_cache",account_key_or_email)
    if exact:return exact
    email=account_key_or_email.split(":",1)[1] if ":" in account_key_or_email else account_key_or_email
    rows=[r for r in _all("oauth_quota_cache") if r.get("email")==email]
    return rows[0] if len(rows)==1 else None
def quota_load_all():return _all("oauth_quota_cache")
def quota_set_observation_times(account_key:str,*,last_passive_update_at:int|None=None,fetched_at:int|None=None,codex_window_observations:str|None=None)->None:
    """Explicit maintenance interface used when correcting observation clocks."""
    def op(d):
        row=d.get(account_key)
        if row is None:return
        if last_passive_update_at is not None:row["last_passive_update_at"]=last_passive_update_at
        if fetched_at is not None:
            row["fetched_at"]=fetched_at
            if row.get("codex_active_observed_at") is not None:row["codex_active_observed_at"]=fetched_at
        if codex_window_observations is not None:row["codex_window_observations"]=codex_window_observations
    _mut("oauth_quota_cache",op)
def _quota_write(account_key:str, operation, *, expected_state_key:str|None=None):
    from . import channel_state
    with channel_state.mutation_lock:
        source=expected_state_key or f"oauth:{account_key}"; target=channel_state.resolve(source)
        if channel_state.is_deleted(source) or channel_state.is_deleted(target): return None
        resolved=target[len("oauth:"):] if target.startswith("oauth:") else account_key
        return _mut("oauth_quota_cache",lambda d:operation(d,resolved))

def _quota_wham_block(raw_data: str | None) -> dict:
    try:
        payload = json.loads(raw_data or "{}")
        block = payload.get("openai") if isinstance(payload, dict) else None
        return block if isinstance(block, dict) else {}
    except (TypeError, ValueError):
        return {}


def _quota_merge_wham_refusal(row: dict, block: dict, observed_at: int) -> None:
    """Remember explicit field observations; omitted/invalid fields are not clears."""
    if block.get("source") != "wham_usage":
        return
    kind = block.get("rate_limit_reached_type")
    if not kind and block.get("rate_limit_reached_type_explicit_null") is not True:
        return
    previous_at = row.get("codex_wham_reached_at")
    if (previous_at is None or observed_at > previous_at
            or (observed_at == previous_at and kind)):
        row["codex_wham_reached_type"] = kind or None
        row["codex_wham_reached_at"] = observed_at


def _quota_remember_wham_refusal(row: dict) -> None:
    # Lazy compatibility for caches written before the independent field clock.
    observed = row.get("codex_active_observed_at")
    if observed is None:
        observed = row.get("fetched_at") or 0
    _quota_merge_wham_refusal(row, _quota_wham_block(row.get("raw_data")), int(observed))


def quota_openai_refusal(row: dict, usage: dict | None = None) -> str | None:
    """Select the latest explicit refusal/clear, with refusal winning clock ties."""
    effective = dict(row)
    _quota_remember_wham_refusal(effective)
    if usage is not None:
        block = usage.get("openai") or {}
        observed = block.get("quota_observed_at")
        _quota_merge_wham_refusal(effective, block, int(observed if observed is not None else now_ms()))
    active_at = effective.get("codex_wham_reached_at")
    passive_at = row.get("codex_rate_limit_reached_at")
    if passive_at is None:
        passive_at = row.get("last_passive_update_at") or 0
    passive = row.get("codex_rate_limit_reached_type")
    if passive and (active_at is None or passive_at >= active_at):
        return passive
    return effective.get("codex_wham_reached_type")


def quota_retire_openai_wham_gate(account_key: str, expected: dict) -> bool:
    """Retire only the exact cache evaluated by the caller, never a newer gate."""
    def op(d, target):
        row = d.get(target)
        if row is None or dict(row) != expected:
            return False
        row["codex_wham_gate_retired"] = True
        return True
    return bool(_quota_write(account_key, op))


def quota_antigravity_summary(account_key: str) -> dict | None:
    # No email fallback: another project/account cannot supply a reset observation.
    return (_get("oauth_quota_cache", account_key) or {}).get("antigravity_summary")


def _merge_antigravity_summary(row: dict, observed: dict, *, replaces_usage: bool = False) -> bool:
    previous = row.get("antigravity_summary") or {}
    if previous.get("started_ns", 0) > observed["started_ns"]:
        return False
    value = dict(observed)
    value["usage_scope"] = value["scope"] if replaces_usage else previous.get("usage_scope")
    if not value.get("snapshot") and previous.get("scope") == value["scope"]:
        value["snapshot"] = previous.get("snapshot")
    row["antigravity_summary"] = value
    return True


def quota_save_antigravity_status(account_key: str, observed: dict, *, expected_state_key: str, email: str) -> bool:
    """Publish a reset observation without replacing routing/credit usage facts."""
    def op(data, target):
        row = dict(data.get(target) or {"account_key": target, "email": email})
        if not _merge_antigravity_summary(row, observed):
            return False
        data[target] = row
        return True
    return bool(_quota_write(account_key, op, expected_state_key=expected_state_key))


def quota_save(account_key:str,data:dict[str,Any],*,email:str|None=None,expected_state_key:str|None=None)->bool|None:
    cols=("five_hour_util","five_hour_reset","seven_day_util","seven_day_reset","thirty_day_util","thirty_day_reset","sonnet_util","sonnet_reset","opus_util","opus_reset","fable_util","fable_reset","extra_used","extra_limit","extra_util","raw_data")
    def op(d,target):
        row=_quota_defaults(dict(d.get(target) or {}))
        if target.startswith("antigravity:") and (observed := data.get("antigravity_summary")):
            # A delayed monitor read must not roll back groups or reset state.
            if not _merge_antigravity_summary(row, observed, replaces_usage=True):
                return False
        active_at = data.get("codex_active_observed_at")
        if active_at is None:
            active_at = data.get("fetched_at", now_ms())
        active_at = int(active_at)
        if target.startswith("openai:"):
            _quota_remember_wham_refusal(row)
            _quota_merge_wham_refusal(row, _quota_wham_block(data.get("raw_data")), active_at)
            # A slow earlier request may add a missing explicit field, but must
            # not replace a later snapshot/gate with its older windows or flags.
            previous_at = row.get("codex_active_observed_at")
            if previous_at is not None and active_at < previous_at:
                d[target] = row
                return
            row["codex_wham_gate_retired"] = False
        if target.startswith("claude:") and int(data.get("fetched_at", now_ms())) < int(row.get("fetched_at") or 0):
            return
        updates={k:data.get(k) for k in cols}
        if target.startswith(("openai:", "claude:")):
            # A partial active read is not evidence that an omitted window
            # recovered. Keep its last known value/deadline for recovery checks,
            # unless a full OpenAI WHAM response omits a retired/zero-use window.
            incoming_raw = None
            if target.startswith("openai:") and isinstance(updates.get("raw_data"), str):
                try:
                    parsed_raw = json.loads(updates["raw_data"])
                    incoming_raw = parsed_raw if isinstance(parsed_raw, dict) else None
                except (TypeError, ValueError):
                    incoming_raw = None
            if incoming_raw is not None:
                from .oauth.openai import is_stale_omitted_openai_window
            for window in ("five_hour", "seven_day", "thirty_day", "sonnet", "opus", "fable"):
                if updates.get(f"{window}_util") is None:
                    if (
                        incoming_raw is not None
                        and window in ("five_hour", "seven_day", "thirty_day")
                        and is_stale_omitted_openai_window(row, window, raw=incoming_raw, now_s=active_at / 1000.0)
                    ):
                        updates[f"{window}_util"] = None
                        updates[f"{window}_reset"] = None
                        continue
                    updates.pop(f"{window}_util", None)
                    updates.pop(f"{window}_reset", None)
        if target.startswith("claude:"):
            from .oauth import claude_quota_cache
            claude_quota_cache.merge_active(row, updates, {**data, "fetched_at": active_at})
        if target.startswith("claude:") and isinstance(updates.get("raw_data"), str) and row.get("raw_data"):
            try:
                prev_raw = json.loads(row["raw_data"])
                next_raw = json.loads(updates["raw_data"])
                if isinstance(prev_raw, dict) and isinstance(next_raw, dict):
                    changed = False
                    for rkey in ("cedar_ember", "juniper_tide"):
                        if isinstance(prev_raw.get(rkey), dict) and not isinstance(next_raw.get(rkey), dict):
                            next_raw[rkey] = prev_raw[rkey]
                            changed = True
                    prev_queries = prev_raw.get("claude_reset_queries")
                    next_queries = next_raw.get("claude_reset_queries")
                    if isinstance(prev_queries, dict):
                        if not isinstance(next_queries, dict):
                            next_raw["claude_reset_queries"] = prev_queries
                            changed = True
                        else:
                            merged_queries = {**prev_queries, **next_queries}
                            if merged_queries != next_queries:
                                next_raw["claude_reset_queries"] = merged_queries
                                changed = True
                    if changed:
                        updates["raw_data"] = json.dumps(next_raw, ensure_ascii=False)
            except (TypeError, ValueError):
                pass
        row.update({"account_key":target,"email":email or _quota_display_email(target),"fetched_at":int(data.get("fetched_at",now_ms()))})
        row.update(updates)
        if target.startswith("openai:") or row.get("codex_window_observations"):
            row["codex_active_observed_at"]=active_at
        if target.startswith("openai:"):
            row["codex_usage_failed_at"]=None
        d[target]=row
        return True if target.startswith("antigravity:") else None
    return _quota_write(account_key,op,expected_state_key=expected_state_key)


def quota_record_openai_usage_failure(account_key:str, *, started_at:int,
                                      expected_state_key:str)->None:
    """Mark a failed usage read without replacing its last successful snapshot."""
    def op(d,target):
        row=d.get(target)
        if not row or not target.startswith("openai:"):
            return
        # An older failed request cannot make a newer successful read stale.
        if int(row.get("codex_active_observed_at") or 0)>started_at:
            return
        row["codex_usage_failed_at"]=max(int(row.get("codex_usage_failed_at") or 0),started_at)
    _quota_write(account_key,op,expected_state_key=expected_state_key)


def quota_invalidate_openai_reset_observations(account_key:str, *, before_ms:int,
                                               refreshed_windows:set[str],
                                               expected_state_key:str)->None:
    """Discard reset-before evidence only; preserve concurrent/newer samples."""
    from .oauth import openai as provider
    def op(d,target):
        row=d.get(target)
        if not row:return
        observed=int(row.get("last_passive_update_at") or 0)
        raw={f"{name}_{suffix}":row.get(f"codex_{name}_{suffix}")
             for name in ("primary","secondary")
             for suffix in ("used_pct","reset_sec","reset_at","window_min")}
        try:stored=json.loads(row.get("codex_window_observations") or "{}")
        except (TypeError,ValueError):stored={}
        windows={**provider.codex_snapshot_window_observations(raw,observed_at=observed),
                 **provider.sanitize_codex_window_observations(stored)}
        removed={key:item for key,item in windows.items()
                 if key in refreshed_windows and item["observed_at"]<=before_ms}
        raw_semantics=provider.codex_snapshot_window_map(raw)
        for key,item in removed.items():
            windows.pop(key)
            if raw_semantics.get(item["raw_name"])==key:
                for suffix in ("used_pct","reset_sec","reset_at","window_min"):
                    row[f"codex_{item['raw_name']}_{suffix}"]=None
        row["codex_window_observations"]=json.dumps(windows,separators=(",",":"),sort_keys=True)
        try:limits=json.loads(row.get("codex_rate_limits") or "[]")
        except (TypeError,ValueError):limits=[]
        limits=provider.merge_codex_rate_limits((limits,observed))
        for family in limits:
            if family.get("limit_id")!="codex":continue
            for item in removed.values():
                name=item["raw_name"];window=family.get(name) or {}
                if window.get("observed_at",observed)<=before_ms:family.pop(name,None)
        row["codex_rate_limits"]=json.dumps(limits,separators=(",",":"),sort_keys=True)
    _quota_write(account_key,op,expected_state_key=expected_state_key)


def quota_delete(value:str)->None:
    from . import channel_state
    with channel_state.mutation_lock:
        def op(d):
            if ":" in value:
                d.pop(value,None)
                if value.startswith("openai:"):d.pop(value.split(":",1)[1],None)
            else:
                for k,r in list(d.items()):
                    if r.get("email")==value:d.pop(k,None)
        _mut("oauth_quota_cache",op)
def quota_patch_passive(account_key:str,patch:dict,*,email:str|None=None,expected_state_key:str|None=None)->None:
    safe={k:v for k,v in patch.items() if k in {"five_hour_util","five_hour_reset","seven_day_util","seven_day_reset","fable_util","fable_reset"}}
    if not safe:return
    def op(d,target):
        row=_quota_defaults(dict(d.get(target) or {"account_key":target,"email":email or _quota_display_email(target),"fetched_at":0}))
        observed = now_ms()
        if target.startswith("claude:"):
            from .oauth import claude_quota_cache
            claude_quota_cache.merge_passive(row, safe, observed)
        else:
            row.update(safe)
        row["last_passive_update_at"]=observed
        d[target]=row
    _quota_write(account_key,op,expected_state_key=expected_state_key)
def quota_save_openai_snapshot(account_key:str,snap:dict,normalized:dict|None=None,*,email:str|None=None,expected_state_key:str|None=None)->None:
    from .oauth import openai as provider
    if normalized is None:normalized=provider.normalize_codex_snapshot(snap)
    fetched=int(snap.get("fetched_at") or now_ms()); now=fetched//1000
    def reset(sec):return None if sec is None else time.strftime("%Y-%m-%dT%H:%M:%SZ",time.gmtime(now+max(0,int(sec))))
    mapping=(("five_hour_util","five_hour_util",False),("five_hour_reset","five_hour_reset_sec",True),("seven_day_util","seven_day_util",False),("seven_day_reset","seven_day_reset_sec",True),("thirty_day_util","thirty_day_util",False),("thirty_day_reset","thirty_day_reset_sec",True))
    raw=(("codex_primary_used_pct","primary_used_pct"),("codex_primary_reset_sec","primary_reset_sec"),("codex_primary_reset_at","primary_reset_at"),("codex_primary_window_min","primary_window_min"),("codex_secondary_used_pct","secondary_used_pct"),("codex_secondary_reset_sec","secondary_reset_sec"),("codex_secondary_reset_at","secondary_reset_at"),("codex_secondary_window_min","secondary_window_min"),("codex_primary_over_secondary_pct","primary_over_secondary_pct"))
    def op(d,target):
        row=_quota_defaults(dict(d.get(target) or {"account_key":target}))
        previous_passive=int(row.get("last_passive_update_at") or 0)
        # Freeze legacy clocks before any partial snapshot changes the row age.
        if row.get("codex_active_observed_at") is None:
            row["codex_active_observed_at"]=int(row.get("fetched_at") or 0)
        try:existing=json.loads(row.get("codex_window_observations") or "{}")
        except (TypeError,ValueError):existing={}
        legacy=provider.codex_snapshot_window_observations({key:row.get(col) for col,key in raw},observed_at=previous_passive)
        existing={**legacy,**provider.sanitize_codex_window_observations(existing)}
        try:credit_times=json.loads(row.get("codex_credits_observed_at") or "{}")
        except (TypeError,ValueError):credit_times={}
        if not isinstance(credit_times,dict):credit_times={}
        for key in ("has_credits","unlimited","balance"):
            if row.get(f"codex_credits_{key}") is not None:credit_times.setdefault(key,previous_passive)
        if row.get("codex_rate_limit_reached_at") is None:
            row["codex_rate_limit_reached_at"]=previous_passive
        row.update(account_key=target,email=email or _quota_display_email(target),fetched_at=fetched,last_passive_update_at=fetched)
        for col,key,is_reset in mapping:
            if key in normalized:row[col]=reset(normalized.get(key)) if is_reset else normalized.get(key)
        for col,key in raw:
            if snap.get(key) is not None:row[col]=snap.get(key)
        try:existing_limits=json.loads(row.get("codex_rate_limits") or "[]")
        except (TypeError,ValueError):existing_limits=[]
        merged_limits=provider.merge_codex_rate_limits((existing_limits,previous_passive),(snap.get("rate_limits"),fetched))
        row["codex_rate_limits"]=json.dumps(merged_limits,ensure_ascii=False,separators=(",",":"),sort_keys=True)
        credits=snap.get("credits")
        if isinstance(credits,dict):
            for key in ("has_credits","unlimited","balance"):
                if credits.get(key) is not None and fetched>=credit_times.get(key,0):
                    row[f"codex_credits_{key}"]=str(credits[key]) if key=="balance" else bool(credits[key])
                    credit_times[key]=fetched
        row["codex_credits_observed_at"]=json.dumps(credit_times,separators=(",",":"),sort_keys=True)
        if snap.get("rate_limit_reached_type") is not None and fetched>=row["codex_rate_limit_reached_at"]:
            row["codex_rate_limit_reached_type"]=str(snap["rate_limit_reached_type"])
            row["codex_rate_limit_reached_at"]=fetched
        incoming=provider.codex_snapshot_window_observations(snap,observed_at=fetched)
        merged=provider.merge_codex_window_observations(existing,incoming)
        row["codex_window_observations"]=json.dumps(merged,ensure_ascii=False,separators=(",",":"),sort_keys=True)
        d[target]=row
    _quota_write(account_key,op,expected_state_key=expected_state_key)

def quota_rename_account_key(old_key:str,new_key:str,*,email:str|None=None)->int:
    if old_key==new_key:return 0
    from . import channel_state
    with channel_state.mutation_lock:
        if channel_state.is_deleted(f"oauth:{old_key}") or channel_state.is_deleted(f"oauth:{new_key}"): return 0
        def op(d):
            old=d.pop(old_key,None)
            if not old:return 0
            target=dict(d.get(new_key) or {});target.update(old);target["account_key"]=new_key
            if email is not None:target["email"]=email
            d[new_key]=target;return 1
        return _mut("oauth_quota_cache",op)
def run_composite_key_migration(email_to_key:dict[str,str])->dict[str,Any]:
    if composite_key_migration_done():return {"skipped":True,"reason":"flag already set","migrated_quota_rows":0,"migrated_channel_rows":0}
    quota_rows=0;channel_rows=0
    for email,new_account in email_to_key.items():
        quota_rows+=quota_rename_account_key(email,new_account,email=email)
        old_channel=f"oauth:{email}";new_channel=f"oauth:{new_account}"
        before=sum(r.get("channel_key")==old_channel for domain in (perf_load_all(),error_load_all(),affinity_load_all(),client_affinity_load_all()) for r in domain)
        rename_runtime_channel_state(old_channel,new_channel)
        channel_rows+=before
    # Bare-email rows not represented by live config are legacy orphans.
    for row in quota_load_all():
        orphan = str(row.get("account_key") or "")
        if ":" not in orphan and orphan not in email_to_key:
            # Delete the exact storage key. Public quota_delete(email) deliberately
            # retains its email-wide semantics for user-requested cleanup.
            _mut("oauth_quota_cache", lambda d, key=orphan: d.pop(key, None))
    schema_meta_set(COMPOSITE_KEY_FLAG,COMPOSITE_KEY_VERSION)
    return {"skipped":False,"migrated_quota_rows":quota_rows,"migrated_channel_rows":channel_rows}
def run_openai_workspace_key_migration(old_to_new:dict[str,dict[str,str]],*,scope_key:str|None=None)->dict[str,Any]:
    flag=f"openai_workspace_key_v2:{scope_key}" if scope_key else "openai_workspace_key_v1"
    if schema_meta_get(flag)=="1":return {"skipped":True,"reason":"mapping scope already migrated","quota_rows":0,"channel_rows":0}
    quota_rows=0;channel_rows=0
    for old,spec in old_to_new.items():
        new=spec.get("new") or old
        quota_rows+=quota_rename_account_key(old,new,email=spec.get("email"))
        old_channel=f"oauth:{old}";new_channel=f"oauth:{new}"
        before=sum(r.get("channel_key")==old_channel for domain in (perf_load_all(),error_load_all(),affinity_load_all(),client_affinity_load_all()) for r in domain)
        rename_runtime_channel_state(old_channel,new_channel);channel_rows+=before
    schema_meta_set(flag,"1");return {"skipped":False,"quota_rows":quota_rows,"channel_rows":channel_rows}

def rename_runtime_channel_state(old_channel_key:str,new_channel_key:str,*,old_account_key:str|None=None,new_account_key:str|None=None,email:str|None=None)->None:
    domains=("performance_stats","channel_errors","cache_affinities","client_affinities","oauth_quota_cache")
    def op(data):
        if old_channel_key!=new_channel_key:
            for domain in domains[:4]:
                bucket=data[domain]
                for key,row in list(bucket.items()):
                    if row.get("channel_key")!=old_channel_key:continue
                    moved=dict(row);moved["channel_key"]=new_channel_key
                    target=_key(new_channel_key,moved["model"]) if domain in ("performance_stats","channel_errors") else key
                    bucket[target]=moved
                    if target != key:bucket.pop(key,None)
        if old_account_key and new_account_key and old_account_key!=new_account_key:
            bucket=data["oauth_quota_cache"];row=bucket.pop(old_account_key,None)
            if row:
                target=dict(bucket.get(new_account_key) or {});target.update(row);target["account_key"]=new_account_key
                if email is not None:target["email"]=email
                bucket[new_account_key]=target
    get_store()._mutate_many(domains,op,strict=False)

def codex_identity_tombstone_load(owner_digest:str):return _get("codex_identity_tombstones",owner_digest)
def codex_identity_tombstone_load_all():return _all("codex_identity_tombstones")
def codex_identity_tombstones_claim(rows:list[dict[str,Any]])->list[dict[str,Any]]:
    """Atomically claim multiple configured Codex identities with one durable write."""
    normalized=[]
    for raw in rows:
        owner=str(raw.get("owner_digest") or "")
        installation=str(raw.get("installation_id") or "")
        if not owner.startswith("sha256:") or not installation:
            raise ValueError("invalid Codex identity tombstone")
        normalized.append({
            "owner_digest":owner,
            "installation_id":installation,
            "generation_version":int(raw.get("generation_version") or 0),
            "created_at":str(raw.get("created_at") or ""),
        })
    if not normalized:
        return []
    def op(d):
        result=[]
        for candidate in normalized:
            owner=candidate["owner_digest"]
            installation=candidate["installation_id"]
            old=d.get(owner)
            if old:
                if old.get("installation_id")!=installation:
                    raise ValueError("Codex owner tombstone installation conflict")
                result.append(old)
                continue
            for row in d.values():
                if row.get("owner_digest")!=owner and row.get("installation_id")==installation:
                    raise ValueError("Codex installation is already bound to another owner")
            row=dict(candidate)
            d[owner]=row
            result.append(row)
        return result
    return _mut("codex_identity_tombstones",op,strict=True)
def codex_identity_tombstone_claim(owner_digest:str,installation_id:str,generation_version:int,*,created_at:str)->dict:
    """Atomically claim the one installation allowed for a canonical OAuth owner."""
    owner=str(owner_digest or ""); installation=str(installation_id or "")
    if not owner.startswith("sha256:") or not installation:raise ValueError("invalid Codex identity tombstone")
    def op(d):
        old=d.get(owner)
        if old:
            if old.get("installation_id")!=installation:raise ValueError("Codex owner tombstone installation conflict")
            return old
        for row in d.values():
            if row.get("owner_digest")!=owner and row.get("installation_id")==installation:
                raise ValueError("Codex installation is already bound to another owner")
        row={"owner_digest":owner,"installation_id":installation,"generation_version":int(generation_version),"created_at":str(created_at or "")}
        d[owner]=row;return row
    return _mut("codex_identity_tombstones",op,strict=True)
def codex_identity_tombstone_delete(owner_digest:str)->bool:
    return bool(_mut("codex_identity_tombstones",lambda d:d.pop(owner_digest,None) is not None,strict=True))

# Usage stamps are informational; refreshing one per request would rewrite the
# whole durable snapshot for every Codex request.
_TOUCH_INTERVAL_MS=3600_000
def _recently_used(old:dict,field:str,ts:int)->bool:
    return 0<=ts-int(old.get(field) or 0)<_TOUCH_INTERVAL_MS

def _codex_logical_key(owner_digest:str,principal_digest:str,anchor_digest:str)->str:
    return _key(owner_digest,principal_digest,anchor_digest)
def codex_logical_session_load(owner_digest:str,principal_digest:str,anchor_digest:str):
    return _get("codex_logical_sessions",_codex_logical_key(owner_digest,principal_digest,anchor_digest))
def codex_logical_session_load_all():return _all("codex_logical_sessions")
def codex_logical_session_resolve(candidate:dict[str,Any])->dict:
    """Atomic insert-if-absent for one durable logical-session mapping."""
    owner=str(candidate.get("owner_digest") or ""); principal=str(candidate.get("downstream_principal_digest") or ""); anchor=str(candidate.get("downstream_anchor_digest") or "")
    if not all(value.startswith("sha256:") for value in (owner,principal,anchor)):
        raise ValueError("Codex logical-session keys must be digests")
    key=_codex_logical_key(owner,principal,anchor); ts=now_ms()
    def op(d):
        old=d.get(key)
        if old:
            if _recently_used(old,"last_used_at",ts):return dict(old)
            row=dict(old);row["last_used_at"]=ts;d[key]=row;return row
        row=dict(candidate);row["last_used_at"]=ts;d[key]=row;return row
    return _mut("codex_logical_sessions",op,strict=True)
def codex_logical_session_advance_window(owner_digest:str,principal_digest:str,anchor_digest:str,*,expected_window_number:int,context_window_id:str)->dict:
    key=_codex_logical_key(owner_digest,principal_digest,anchor_digest); ts=now_ms()
    def op(d):
        old=d.get(key)
        if not old:raise KeyError("Codex logical session not found")
        if int(old.get("window_number") or 0)!=int(expected_window_number):raise ValueError("Codex logical-session window CAS conflict")
        row=dict(old);row["window_number"]=int(expected_window_number)+1;row["context_window_id"]=context_window_id;row["last_used_at"]=ts;d[key]=row;return row
    return _mut("codex_logical_sessions",op,strict=True)
def codex_logical_session_delete_owner(owner_digest:str)->int:
    def op(d):
        keys=[key for key,row in d.items() if row.get("owner_digest")==owner_digest]
        for key in keys:d.pop(key,None)
        return len(keys)
    return _mut("codex_logical_sessions",op,strict=True)

def codex_compaction_confirm_and_advance_window(owner_digest:str,principal_digest:str,anchor_digest:str,*,expected_window_number:int,context_window_id:str,model:str,logical_session_id:str,refs:list[tuple[str,str]])->dict:
    """Atomically mark a confirmed compaction response and advance its window once."""
    session_key=_codex_logical_key(owner_digest,principal_digest,anchor_digest)
    ref_keys=[_key(compaction_id,content_digest) for compaction_id,content_digest in refs]
    if not ref_keys:raise ValueError("confirmed compaction requires at least one reference")
    ts=now_ms()
    def op(data):
        sessions=data["codex_logical_sessions"]; owners=data["codex_compaction_owners"]
        old=sessions.get(session_key)
        if not old:raise KeyError("Codex logical session not found")
        if old.get("owner_digest")!=owner_digest or old.get("session_id")!=logical_session_id:
            raise ValueError("confirmed compaction logical-session scope conflict")
        rows=[]
        for ref_key in ref_keys:
            row=owners.get(ref_key)
            if not row:raise KeyError("confirmed compaction owner row not found")
            if row.get("owner_identity")!=owner_digest:
                raise ValueError("confirmed compaction owner scope conflict")
            if row.get("logical_session_id")!=logical_session_id:
                raise ValueError("confirmed compaction logical-session scope conflict")
            if row.get("model")!=model:
                raise ValueError("confirmed compaction model scope conflict")
            rows.append(row)
        if all(row.get("window_advanced_to") is not None for row in rows):
            return {"advanced":False,"logical_session":dict(old)}
        if int(old.get("window_number") or 0)!=int(expected_window_number):
            raise ValueError("Codex logical-session window CAS conflict")
        advanced=dict(old)
        advanced["window_number"]=int(expected_window_number)+1
        advanced["context_window_id"]=context_window_id
        advanced["last_used_at"]=ts
        sessions[session_key]=advanced
        for ref_key,row in zip(ref_keys,rows):
            marked=dict(row)
            marked["window_advanced_from"]=int(expected_window_number)
            marked["window_advanced_to"]=int(expected_window_number)+1
            marked["window_advanced_at"]=ts
            owners[ref_key]=marked
        return {"advanced":True,"logical_session":advanced}
    return get_store()._mutate_many(("codex_logical_sessions","codex_compaction_owners"),op,strict=True)

def compaction_owner_load(compaction_id:str,content_digest:str):return _get("codex_compaction_owners",_key(compaction_id,content_digest))
def compaction_owner_upsert(compaction_id:str,content_digest:str,owner_key:str,owner_identity:str,*,used_at:int|None=None,compatible_identities:set[str]|None=None,model:str|None=None,logical_session_id:str|None=None)->dict:
    ts=used_at if used_at is not None else now_ms(); key=_key(compaction_id,content_digest)
    def op(d):
        old=d.get(key)
        if old and old.get("owner_identity")!=owner_identity and old.get("owner_identity") not in (compatible_identities or set()):raise ValueError("compaction owner conflict")
        if old and model and old.get("model") and old.get("model")!=model:raise ValueError("compaction model scope conflict")
        if old and logical_session_id and old.get("logical_session_id") and old.get("logical_session_id")!=logical_session_id:raise ValueError("compaction logical-session scope conflict")
        row=dict(old or {"compaction_id":compaction_id,"content_digest":content_digest,"created_at":ts});row.update(owner_key=owner_key,owner_identity=owner_identity,last_used=ts)
        if model:row["model"]=model
        if logical_session_id:row["logical_session_id"]=logical_session_id
        if old and _recently_used(old,"last_used",ts) and {**row,"last_used":old.get("last_used")}==old:return dict(old)
        d[key]=row;return row
    return _mut("codex_compaction_owners",op,strict=True)
def compaction_owner_delete_owner(owner_identity:str)->int:
    def op(d):
        keys=[key for key,row in d.items() if row.get("owner_identity")==owner_identity]
        for key in keys:d.pop(key,None)
        return len(keys)
    return _mut("codex_compaction_owners",op,strict=True)

# Zhipu reset/key intents are durable; pending/unknown is never permission to replay.
def zhipu_action_load(key: str):
    return _get("zhipu_actions", key)


def _durable_action_cas(domain: str, key: str, row: dict, *, expected: dict | None) -> bool:
    def op(data):
        if data.get(key) != expected:
            return False
        data[key] = dict(row)
        return True
    return _mut(domain, op, strict=True)


def zhipu_action_save(key: str, row: dict, *, expected: dict | None) -> bool:
    return _durable_action_cas("zhipu_actions", key, row, expected=expected)


def antigravity_reset_load(key: str) -> dict | None:
    return _get("antigravity_reset_operations", key)


def antigravity_reset_save(key: str, row: dict, *, expected: dict | None) -> bool:
    return _durable_action_cas("antigravity_reset_operations", key, row, expected=expected)


def antigravity_reset_history(owner: str) -> list[dict]:
    rows = [action for row in _all("antigravity_reset_operations") if row.get("owner") == owner
            for action in row.get("actions", [])]
    return sorted(rows, key=lambda row: row["startedAt"], reverse=True)[:50]


def zhipu_action_history(owner: str) -> list[dict]:
    return [row for row in _all("zhipu_actions") if row.get("owner") == owner]


# The last Qoder daily-credits claim per account; the campaign itself dedupes claims.
_QODER_CHECKIN_FIELDS = frozenset({
    "business_date", "status", "credit", "until", "at", "source", "error_kind", "error_status", "realm",
})

def qoder_identity_load(key: str):
    return _get("qoder_identities", key)


def qoder_identity_save(key: str, row: dict) -> dict:
    value = {name: row[name] for name in ("token", "type", "code", "expires", "retry_at", "format_version") if name in row}
    def op(data):
        data[key] = value
        # Expired tickets are no longer reusable; bound disk growth as profiles/routes change.
        now = time.time()
        for old, record in list(data.items()):
            if old != key and max(record.get("expires", 0), record.get("retry_at", 0)) < now - 86400:
                data.pop(old, None)
        return value
    return _mut("qoder_identities", op, strict=True)


def qoder_checkin_load(key: str):
    return _get("qoder_checkins", key)

def qoder_checkin_save(key: str, row: dict) -> dict:
    value = {name: row[name] for name in _QODER_CHECKIN_FIELDS if name in row}
    def op(data):
        data[key] = value
        return value
    return _mut("qoder_checkins", op, strict=True)

def qoder_checkin_forget(key: str) -> None:
    _mut("qoder_checkins", lambda data: data.pop(key, None), strict=True)

# WorkBuddy action intents/results are durable, never quota-cache observations.
_WORKBUDDY_ACTION_FIELDS = frozenset({
    "id", "owner", "action", "business_date", "activity_id", "attempt_id", "attempt",
    "actor", "source", "credential_generation", "confirmed_at", "created_at", "updated_at",
    "status", "phase", "code", "http_status", "awarded_credits", "balance_updated", "reconciled",
})

def workbuddy_action_load(key: str):
    return _get("workbuddy_actions", key)

def workbuddy_action_begin(key: str, row: dict, *, retry_failed: bool = False) -> dict:
    value = {name: value for name, value in row.items() if name in _WORKBUDDY_ACTION_FIELDS}
    def op(data):
        old = data.get(key)
        if old and not (retry_failed and old.get("status") in {"failed", "rejected"}):
            return {"created": False, "record": dict(old)}
        value.update(id=key, status="pending", phase="prepared",
                     attempt=int((old or {}).get("attempt") or 0) + 1)
        data[key] = value
        return {"created": True, "record": value}
    return _mut("workbuddy_actions", op, strict=True)

def workbuddy_action_finish(key: str, attempt_id: str, fields: dict) -> dict:
    patch = {name: value for name, value in fields.items() if name in {
        "status", "phase", "code", "http_status", "awarded_credits", "balance_updated", "reconciled"}}
    if patch.get("status") not in {"succeeded", "already_done", "not_eligible", "activity_inactive", "failed", "rejected", "unknown"}:
        raise ValueError("invalid WorkBuddy action result")
    def op(data):
        old = data.get(key)
        if not old or old.get("attempt_id") != attempt_id:
            raise ValueError("WorkBuddy action generation conflict")
        value = dict(old, **patch, updated_at=now_ms())
        data[key] = value
        return value
    return _mut("workbuddy_actions", op, strict=True)

def workbuddy_action_history(owner: str, *, limit: int | None = 50) -> list[dict]:
    values = [row for row in _all("workbuddy_actions") if row.get("owner") == owner]
    ordered = sorted(values, key=lambda row: row.get("created_at", 0), reverse=True)
    return ordered if limit is None else ordered[:max(1, min(limit, 200))]

def workbuddy_action_cleanup(before_ms: int) -> int:
    def op(data):
        keys = [key for key, row in data.items() if row.get("action") == "checkin"
                and row.get("status") not in {"pending", "unknown"} and row.get("updated_at", 0) < before_ms]
        for key in keys:
            data.pop(key, None)
        return len(keys)
    return _mut("workbuddy_actions", op, strict=True)

def claude_reset_operation_load(key: str):
    return _get("claude_reset_operations", key)


def claude_reset_operation_save(key: str, value: dict) -> None:
    # Only non-secret operation metadata is accepted; Token/config storage is separate.
    allowed = {"program", "operation_id", "request_id", "grant_id", "created_at",
               "weekly_resets_at", "status", "response", "grant_remaining"}
    row = {k: v for k, v in value.items() if k in allowed}
    _mut("claude_reset_operations", lambda data: data.__setitem__(key, row), strict=True)


def quota_patch_claude_reset_status(account_key: str, blocks: dict, *, expected_state_key: str) -> None:
    """Strong card reads omit spend: patch only the two raw status blocks."""
    def op(data, target):
        row = dict(data.get(target) or {"account_key": target, "email": _quota_display_email(target)})
        try:
            raw = json.loads(row.get("raw_data") or "{}")
        except (TypeError, ValueError):
            raw = {}
        if not isinstance(raw, dict):
            raw = {}
        for name in ("cedar_ember", "juniper_tide"):
            if name in blocks and (isinstance(blocks[name], dict) or not isinstance(raw.get(name), dict)):
                raw[name] = blocks[name]
        if isinstance(blocks.get("claude_reset_queries"), dict):
            previous = raw.get("claude_reset_queries")
            raw["claude_reset_queries"] = {**(previous if isinstance(previous, dict) else {}), **blocks["claude_reset_queries"]}
        row["raw_data"] = json.dumps(raw, ensure_ascii=False)
        data[target] = row
    _quota_write(account_key, op, expected_state_key=expected_state_key)


# Explicit durable interfaces used by updater/checker/status monitor.
def updater_load()->dict:
    row=_get("app_self_update","1") or {}
    row.pop("id",None); row["stage"]=row.get("stage") or "idle"
    return row
def updater_save(fields:dict[str,Any])->None:
    def op(d):row=dict(d.get("1") or {"id":1});row.update(fields);row["updated_at"]=int(fields.get("updated_at",time.time()));d["1"]=row
    _mut("app_self_update",op,strict=True)
def update_state_load(repo:str):return _get("app_update_state",repo)
def update_state_save(repo:str,row:dict[str,Any])->None:_mut("app_update_state",lambda d:d.__setitem__(repo,{**row,"repo":repo,"checked_at":int(time.time())}),strict=True)
def status_seen_load(provider:str)->set[str]:return {r["update_id"] for r in _all("status_seen_updates") if r.get("provider")==provider}
def status_seen_mark(provider:str,update_id:str,incident_id:str,status:str|None)->None:
    key=_key(provider,update_id);_mut("status_seen_updates",lambda d:d.setdefault(key,{"provider":provider,"update_id":update_id,"incident_id":incident_id,"status":status,"seen_at":int(time.time())}),strict=True)
def status_muted_load_all()->list[dict]:return sorted(_all("status_muted_incidents"),key=lambda r:r.get("muted_at",0),reverse=True)
def status_muted_save(provider:str,incident_id:str,name:str="")->None:
    key=_key(provider,incident_id);_mut("status_muted_incidents",lambda d:d.__setitem__(key,{"provider":provider,"incident_id":incident_id,"name":name or "","muted_at":int(time.time())}),strict=True)
def status_muted_delete(provider:str,incident_id:str)->None:_mut("status_muted_incidents",lambda d:d.pop(_key(provider,incident_id),None),strict=True)
def status_muted_cleanup(live_ids_by_provider:dict[str,set[str]])->int:
    def op(d):
        keys=[k for k,r in d.items() if r.get("provider") in live_ids_by_provider and r.get("incident_id") not in live_ids_by_provider[r["provider"]]]
        for k in keys:d.pop(k,None)
        return len(keys)
    return _mut("status_muted_incidents",op,strict=True)


# Telegram callback payloads (see telegram.callback_store). Saving touches one
# record; pruning peeks at every record without copying it and only drops keys.
def tg_callback_load(domain: str, key: str):
    return _get(domain, key)
def tg_callback_save(domain: str, key: str, row: dict) -> None:
    _mut(domain, lambda data: data.__setitem__(key, row))
def tg_callback_prune(domain: str, limit: int, cutoff: float | None = None) -> None:
    def prune(data):
        items = data.peek_items() if hasattr(data, "peek_items") else data.items()
        ages = {key: value.get("at", 0) for key, value in items}
        stale = [key for key, at in ages.items() if cutoff is not None and at < cutoff]
        rest = sorted((key for key in ages if key not in set(stale)), key=ages.get)
        stale += rest[:max(0, len(rest) - limit)]
        for key in stale:
            data.pop(key, None)
    _mut(domain, prune)
# The last published model grouping, compared on each rebuild to report drift.
def model_registry_snapshot_load() -> dict | None:
    return _get("model_registry", "snapshot")
def model_registry_snapshot_save(row: dict) -> None:
    _mut("model_registry", lambda data: data.__setitem__("snapshot", row), strict=True)
def qoder_refresh_load(key: str):
    return _get("qoder_refresh", key)


def qoder_refresh_save(key: str, row: dict):
    return _mut("qoder_refresh", lambda data: data.__setitem__(key, row), strict=True)
