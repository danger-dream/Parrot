"""主调度：筛选 → 亲和 → 评分排序。

返回一个按尝试顺序排好的候选列表 [(Channel, resolved_model), ...]。
调用方（failover）顺序尝试，直到成功发首包或全部失败。
"""

from __future__ import annotations

from dataclasses import dataclass
import math
import time
from typing import Optional

from . import auth, affinity, channel_state, concurrency, config, cooldown, fingerprint, load_balancing, model_mapping, model_state, quota_errors, scorer
from . import error_rules, errors
from .channel import registry
from .channel.base import Channel
from .protocols.matrix import (
    DEFAULT_MATRIX,
    ProtocolGuardError,
    RoutePlan,
    capabilities_for_channel,
    extract_request_features,
)
from .protocols.runtime import retry_body_without_encrypted_content
from .oauth import quota_recovery
from .openai import compaction_owner
from .openai.transform.guard import GuardError


class ScheduleResult:
    """调度结果，包含候选序列与亲和相关元数据。"""

    def __init__(self, candidates: list[tuple[Channel, str]],
                 fp_query: Optional[str], affinity_hit: bool,
                 client_key: Optional[str] = None,
                 saturated: Optional[list[tuple[Channel, str]]] = None,
                 route_plans: Optional[dict[tuple[str, str], RoutePlan]] = None,
                 guard_errors: Optional[list[str]] = None,
                 exclusions: Optional[list[dict]] = None,
                 bound_channel_key: Optional[str] = None,
                 encrypted_content_count: int = 0,
                 call_choices: Optional[dict] = None,
                 reasoning_error: bool = False):
        self.candidates = candidates
        self.fp_query = fp_query         # 本次请求计算得到的查询指纹（可用于后续事件记录）
        self.affinity_hit = affinity_hit
        self.client_key = client_key     # client-level affinity key（failover 写入用）
        # 仅精确 fingerprint/session 绑定可证明 encrypted_content owner。
        # client-level soft affinity 绝不写入这个字段。
        self.bound_channel_key = bound_channel_key
        # 没有精确 owner 时不能保留任何账号密文；failover 依据该标记给所有
        # 候选发送清理后的临时副本，而不是直接拒绝请求。
        self.encrypted_content_count = max(0, int(encrypted_content_count or 0))
        # 并发饱和（in_flight >= max）的候选：正常 candidates 全部失败后，
        # failover 会把 saturated 作为"可排队等位"的备选集。
        self.saturated: list[tuple[Channel, str]] = saturated or []
        self.route_plans: dict[tuple[str, str], RoutePlan] = route_plans or {}
        self.guard_errors: list[str] = guard_errors or []
        self.guard_error: Optional[str] = self.guard_errors[0] if self.guard_errors else None
        # 仅供内部日志/告警使用，不回显给 API 客户端。每项代表一个原本支持
        # requested_model、但在调度筛选中被排除的渠道。
        self.exclusions: list[dict] = exclusions or []
        # (channel key, upstream id) -> model-registry choice: the effort and
        # thinking that candidate must be sent with. Empty when the registry is off.
        self.call_choices: dict = call_choices or {}
        self.reasoning_error = reasoning_error

    def exclusion_summary(self, limit: int = 12) -> str:
        parts: list[str] = []
        for item in self.exclusions[:max(0, int(limit))]:
            channel = str(item.get("channel") or "?")
            reason = str(item.get("reason") or "unknown")
            detail = str(item.get("detail") or "").strip()
            parts.append(f"{channel}={reason}{f'({detail})' if detail else ''}")
        remaining = len(self.exclusions) - len(parts)
        if remaining > 0:
            parts.append(f"+{remaining} more")
        return "; ".join(parts) or "no model-supporting channels"

    def route_plan_for(self, ch: Channel, model: str) -> Optional[RoutePlan]:
        return self.route_plans.get((getattr(ch, "key", ""), model))

    def __bool__(self) -> bool:
        return bool(self.candidates) or bool(self.saturated)


@dataclass(frozen=True)
class RouteFailure:
    status: int
    code: str
    message: str
    retry_after: int | None = None
    notify: bool = False

    @property
    def headers(self):
        if self.retry_after:
            return {"Retry-After": str(self.retry_after)}
        return errors.NO_RETRY_HEADERS if errors.is_non_retryable_http_status(self.status) else None


def queue_failure(seconds: float) -> RouteFailure:
    message = (f"Parrot is busy: local channel queue timed out after {seconds:.0f}s."
               if seconds > 0 else "Parrot is busy: local channel capacity is full.")
    return RouteFailure(429, "local_queue_timeout", message)


def route_failure(result: ScheduleResult, model: str, *, unknown: bool = False) -> RouteFailure:
    """Public facts only. Channel identities and exclusion details stay in diagnostics."""
    if result.guard_error:
        return RouteFailure(400, "invalid_request_error", f"Request cannot be safely routed: {result.guard_error}")
    if unknown:
        return RouteFailure(404, "model_not_found", f"Unknown model: {model}", notify=True)
    now = int(time.time() * 1000)
    ruled = error_rules.unavailable_response(result.exclusions, model, now_ms=now)
    if ruled:
        return RouteFailure(ruled["status"], ruled["category"], ruled["message"], ruled["retryAfter"])
    pauses = [x for x in result.exclusions if x.get("reason") == "cooldown"]
    if pauses:
        deadlines = [x["until"] for x in pauses if isinstance(x.get("until"), int) and x["until"] > now]
        wait = math.ceil((min(deadlines) - now) / 1000) if deadlines else None
        if wait and all(x.get("quota") for x in pauses):
            message = f"Upstream quota for {model} is exhausted. Earliest reset: {error_rules.format_reset_at(min(deadlines))}."
            return RouteFailure(429, "quota_exhausted", message, wait)
        message = f"Upstream channels for {model} are paused."
        if wait:
            message += f" Earliest retry in {wait}s."
        return RouteFailure(503, "channel_cooldown", message, wait, notify=True)
    return RouteFailure(503, "upstream_unavailable", f"No available upstream channels for model: {model}", notify=True)


def client_error_kind(result: ScheduleResult, body: dict, *, unknown: bool = False) -> str:
    """Only local, unambiguous causes count; a channel outage is not a client error."""
    reasons = {item.get("reason") for item in result.exclusions}
    reasons.discard("api_key_channel_denied")
    if result.guard_error:
        if reasons <= {"reasoning_unsupported"} and (reasons or getattr(result, "reasoning_error", False)):
            return "reasoning"
    elif unknown and not reasons and not body.get("_parrot_model_alias"):
        return "unknown_model"
    return ""


def skip_no_route_log(requested_model: str, result: ScheduleResult, *, model_never_supported: bool) -> bool:
    """Skip only an unknown model or one whose every source is explicitly disabled."""
    if result or result.guard_error:
        return False

    from .model_registry import runtime as model_registry
    from .model_registry.offers import collect
    from .model_registry.resolver import resolve

    try:
        cfg = config.get()
        channels = {ch.key: ch for ch in registry.all_channels()}
        unified = model_registry.current()
        found = resolve(unified, requested_model) if unified is not None else None
        if unified is not None:
            offers = list(unified.models[found.model].offers) if found else []
        else:
            offers = [offer for offer in collect(cfg)
                      if requested_model in (offer.name, offer.wire)]
        by_source: dict[str, list] = {}
        for offer in offers:
            by_source.setdefault(offer.source, []).append(offer)
        for ch in channels.values():
            wire = model_registry.serves(ch, requested_model)
            if wire and ch.key not in by_source:
                by_source[ch.key] = []
        if not by_source:
            return model_never_supported

        reasons = {item.get("channel"): item.get("reason") for item in result.exclusions}
        for key, source_offers in by_source.items():
            ch = channels.get(key)
            if ch is None:
                return False
            reason = reasons.get(key)
            if reason not in (None, "disabled", "global_model_disabled",
                              "source_model_disabled", "resolved_model_disabled"):
                return False
            if not ch.enabled or reason == "global_model_disabled":
                continue
            if reason == "disabled":
                return False
            model_id = found.model if found else requested_model
            if not model_state.is_global_enabled(model_id, cfg, source_key=key):
                continue
            if source_offers:
                disabled = all(
                    any(not model_state.is_source_enabled(key, name, cfg) for name in (
                        (offer.wire,) if key.startswith("oauth:") else
                        (model_id, requested_model, offer.name, offer.wire)
                    )) for offer in source_offers
                )
            else:
                wire = model_registry.serves(ch, requested_model)
                disabled = any(not model_state.is_source_enabled(key, name, cfg)
                               for name in (requested_model, wire) if name)
            if not disabled:
                return False
        return True
    except Exception:
        return False


# ─── 筛选 ─────────────────────────────────────────────────────────

def _filter_candidates(requested_model: str,
                       ingress_protocol: str = "anthropic",
                       body: Optional[dict] = None,
                       diagnostics: Optional[list[dict]] = None,
                       bound_channel_key: Optional[str] = None,
                       portable_body: Optional[dict] = None,
                       api_key_name: Optional[str] = None,
                       model_plan=None,
                       call_choices: Optional[dict] = None,
                       ) -> tuple[list[tuple[Channel, str]], list[tuple[Channel, str]], dict[tuple[str, str], RoutePlan], list[str]]:
    """返回 (available, saturated, route_plans)：
       available = 可立即尝试的候选；
       saturated = 其它条件 OK 但当前并发满的候选（作为排队备选）。
    """
    request_body = body or {}
    # Feature extraction walks the complete request structure.  Compute each
    # request shape once; the candidate loop only selects the matching result.
    request_features = extract_request_features(ingress_protocol, request_body)
    if portable_body is None or portable_body is request_body:
        portable_features = request_features
    else:
        portable_features = extract_request_features(ingress_protocol, portable_body)

    available: list[tuple[Channel, str]] = []
    saturated: list[tuple[Channel, str]] = []
    route_plans: dict[tuple[str, str], RoutePlan] = {}
    guard_errors: list[str] = []
    excluded = diagnostics if diagnostics is not None else []
    if model_plan is not None and model_plan.error and model_plan.model:
        guard_errors.append(model_plan.error)
    incompatible = []
    for ch in registry.all_channels():
        if not auth.channel_allowed(api_key_name, ch.key):
            excluded.append({"channel": ch.key, "reason": "api_key_channel_denied"})
            continue
        if model_plan is not None:
            # The registry already applied global, per-source and allowlist switches.
            choice = model_plan.choices.get(ch.key)
            if choice is None:
                if ch.key in model_plan.rejected:
                    excluded.append({"channel": ch.key, "reason": model_plan.rejected[ch.key]})
                continue
            resolved = choice.offer.wire
            if call_choices is not None:
                call_choices[(ch.key, resolved)] = choice
        else:
            try:
                resolver = getattr(ch, "resolve_request_model", None)
                resolved = (resolver(requested_model, request_body, ingress_protocol)
                            if callable(resolver) else ch.supports_model(requested_model))
            except GuardError as exc:
                guard_errors.append(exc.message)
                excluded.append({"channel": ch.key, "reason": "protocol_guard", "detail": exc.message})
                continue
            if resolved is None:
                continue
            if not model_state.is_global_enabled(requested_model, source_key=ch.key):
                excluded.append({"channel": ch.key, "reason": "global_model_disabled"})
                continue
            if not model_state.is_source_enabled(ch.key, requested_model):
                excluded.append({"channel": ch.key, "reason": "source_model_disabled"})
                continue
            if any(
                not model_state.is_global_enabled(model, source_key=ch.key)
                or not model_state.is_source_enabled(ch.key, model)
                for model in model_mapping.request_model_names(request_body, resolved)
                if model != requested_model
            ):
                excluded.append({"channel": ch.key, "reason": "resolved_model_disabled"})
                continue
            from .model_registry import runtime as model_registry
            choice, rejection = model_registry.legacy_choice(ch, resolved, request_body, ingress_protocol)
            if rejection:
                incompatible.append(rejection)
                excluded.append({"channel": ch.key, "reason": "reasoning_unsupported"})
                continue
            if choice and call_choices is not None:
                call_choices[(ch.key, resolved)] = choice
        cooldown_key = ch.key
        if getattr(ch, "custom_backend", "") == "agy-acp-cli":
            if not ch.account_available(resolved):
                excluded.append({"channel": ch.key, "reason": "disabled_reason", "detail": "Bound OAuth account or model unavailable"})
                continue
            if cooldown.is_blocked(ch.state_key, resolved):
                cooldown_key = ch.state_key
        blocked = cooldown.is_blocked(cooldown_key, resolved)
        trial = None
        if (not ch.enabled or ch.disabled_reason or blocked) and request_body.get("generate") is not False:
            _, trial = quota_recovery.route(ch, resolved)
        if not ch.enabled and trial is None:
            excluded.append({"channel": ch.key, "reason": "disabled"})
            continue
        if ch.disabled_reason and trial is None:
            excluded.append({
                "channel": ch.key,
                "reason": "disabled_reason",
                "detail": str(ch.disabled_reason)[:240],
            })
            continue
        ch_protocol = getattr(ch, "protocol", "anthropic")
        # EC belongs to the exact bound channel.  For every other candidate,
        # Matrix must plan the portable request shape that failover will actually
        # send, not reject the candidate based on another account's opaque state.
        features = request_features
        if portable_body is not None and ch.key != bound_channel_key:
            features = portable_features
        try:
            from .search_native_tools import validate_candidate
            validate_candidate(request_body, ingress_protocol, ch)
            route_plan = DEFAULT_MATRIX.plan(
                ingress_protocol,
                ch_protocol,
                features=features,
                capabilities=capabilities_for_channel(ch),
            )
        except ProtocolGuardError as exc:
            guard_errors.append(exc.reason)
            excluded.append({
                "channel": ch.key,
                "reason": "protocol_guard",
                "detail": str(exc.reason)[:240],
            })
            continue
        route_plans[(ch.key, resolved)] = route_plan
        if blocked and trial is None:
            state = cooldown.get_state(cooldown_key, resolved) or {}
            until = state.get("cooldown_until")
            if until == -1:
                detail = "permanent"
            elif quota_errors.is_zhipu_plan_excluded_message(
                    state.get("last_error_message")):
                # 说清是"套餐不含"而不是普通限流，便于从错误信息直接看出原因。
                detail = f"plan-excluded until={until}"
            else:
                detail = f"until={until}"
            item = {
                "channel": ch.key,
                "reason": "cooldown",
                "detail": detail,
            }
            if isinstance(until, int) and until > 0:
                item["until"] = until
                if state.get("rule_id"):
                    item["rule"] = state["rule_id"]
                elif quota_errors.active_quota_cooldown(state):
                    item["quota"] = True
            excluded.append(item)
            continue
        if concurrency.is_saturated(channel_state.effect_key(ch)):
            excluded.append({"channel": ch.key, "reason": "saturated"})
            saturated.append((ch, resolved))
            continue
        available.append((ch, resolved))
    if incompatible and not route_plans and not guard_errors:
        guard_errors.append(incompatible[0])
    return available, saturated, route_plans, guard_errors


# ─── 亲和匹配 ─────────────────────────────────────────────────────

def _apply_affinity(candidates: list[tuple[Channel, str]],
                    fp_query: Optional[str],
                    client_key: Optional[str] = None,
                    ) -> tuple[list[tuple[Channel, str]], bool]:
    """尝试把亲和绑定的渠道顶到首位。

    优先使用 fingerprint 亲和（精确会话级别）。
    若 fp_query 为 None 或未命中，回退到 client-level soft affinity。

    返回 (新 candidates, 是否亲和命中)。
    """
    if len(candidates) <= 1:
        return candidates, False

    # 1. 尝试 fingerprint 亲和
    bound = affinity.get(fp_query) if fp_query else None
    source = "fp"  # 记录命中来源

    # 2. 回退到 client-level soft affinity
    if not bound and client_key:
        bound = affinity.client_get(client_key)
        source = "client"

    if not bound:
        return candidates, False

    # 在当前候选列表中找到绑定目标
    bound_idx: Optional[int] = None
    for i, (ch, model) in enumerate(candidates):
        if ch.key == bound["channel_key"] and model == bound["model"]:
            bound_idx = i
            break

    if bound_idx is None:
        # 绑定目标当前不在候选（禁用/冷却/删除），保留绑定让下次恢复时命中
        return candidates, False

    # 命中：只要绑定目标当前仍在候选列表里，就把它顶到首位。
    # 负载均衡算法负责“亲和不可用时选谁接班”；亲和负责“原渠道还能用就继续用”。
    if bound_idx != 0:
        candidates = list(candidates)
        candidates.insert(0, candidates.pop(bound_idx))
    if source == "fp" and fp_query:
        affinity.touch(fp_query)
    return candidates, True


# ─── 主入口 ───────────────────────────────────────────────────────

def schedule(body: dict, api_key_name: str, client_ip: str,
             ingress_protocol: str = "anthropic",
             fp_query: Optional[str] = None) -> ScheduleResult:
    """对下游请求做调度，返回候选尝试顺序。

    `ingress_protocol`（anthropic/chat/responses）决定筛候选时的家族过滤。
    `fp_query` 允许调用方提供已算好的亲和查询指纹；未提供时对 anthropic 入口
    按原逻辑用 messages 列表计算；其他入口本版本不算（MS-7 接入）。
    """
    requested_model = body.get("model")
    if not requested_model:
        return ScheduleResult([], None, False)

    if fp_query is None and ingress_protocol == "anthropic":
        fp_query = fingerprint.fingerprint_query(
            api_key_name, client_ip, body.get("messages") or [],
        )

    client_key = affinity.make_client_key(api_key_name, client_ip, requested_model)
    from .model_registry import runtime as model_registry
    model_plan = model_registry.plan(requested_model, body, ingress_protocol, api_key_name)
    exact_bound = affinity.get(fp_query) if fp_query else None
    bound_channel_key: Optional[str] = None
    if isinstance(exact_bound, dict):
        candidate_key = str(exact_bound.get("channel_key") or "")
        bound_model = str(exact_bound.get("model") or "")
        owner_channel = registry.get_channel(candidate_key) if candidate_key else None
        if model_plan is not None:
            owner_choice = model_plan.choices.get(candidate_key)
            owner_resolved_model = owner_choice.offer.wire if owner_choice else None
        else:
            try:
                resolver = getattr(owner_channel, "resolve_request_model", None)
                owner_resolved_model = (
                    resolver(requested_model, body, ingress_protocol) if callable(resolver)
                    else owner_channel.supports_model(requested_model) if owner_channel else None
                )
            except Exception:
                owner_resolved_model = None
        if owner_resolved_model and owner_resolved_model == bound_model:
            bound_channel_key = candidate_key

    # A complete Codex compaction is indivisible opaque owner state.  Unlike
    # ordinary reasoning EC it must never enter the portable/stripping path.
    compaction_refs = compaction_owner.complete_refs(body)
    portable_body: Optional[dict] = None
    if compaction_refs:
        encrypted_content_count = 0
    else:
        portable_body, encrypted_content_count = retry_body_without_encrypted_content(body, preserve_anthropic=True)
        if encrypted_content_count <= 0:
            portable_body = None

    exclusions: list[dict] = []
    call_choices: dict = {}
    candidates, saturated, route_plans, guard_errors = _filter_candidates(
        requested_model,
        ingress_protocol,
        body=body,
        diagnostics=exclusions,
        bound_channel_key=bound_channel_key,
        portable_body=portable_body,
        api_key_name=api_key_name,
        model_plan=model_plan,
        call_choices=call_choices,
    )
    if compaction_refs:
        eligible_channels = [ch for ch, _ in candidates + saturated]
        try:
            owner = compaction_owner.select_owner(
                compaction_refs,
                eligible_channels,
                exact_channel_key=bound_channel_key,
                live_channels=registry.all_channels(),
            )
        except compaction_owner.CompactionRouteError as exc:
            guard_errors.append(str(exc))
            return ScheduleResult(
                [], fp_query, False,
                client_key=client_key,
                guard_errors=guard_errors,
                exclusions=exclusions,
                encrypted_content_count=0,
            )
        owner_available = [(ch, model) for ch, model in candidates if ch is owner]
        owner_saturated = [(ch, model) for ch, model in saturated if ch is owner]
        if not owner_available and not owner_saturated:
            guard_errors.append(
                "compaction_owner_unavailable: the recorded or bootstrap OpenAI OAuth owner is unavailable"
            )
            return ScheduleResult(
                [], fp_query, False,
                client_key=client_key,
                guard_errors=guard_errors,
                exclusions=exclusions,
                encrypted_content_count=0,
            )
        candidates, saturated = owner_available, owner_saturated
        bound_channel_key = owner.key
        route_plans = {
            key: plan for key, plan in route_plans.items() if key[0] == owner.key
        }

    if not candidates and not saturated:
        # A planned route passed all protocol checks before the cooldown check.
        # Other channels' guard failures are diagnostics, not a client error.
        return ScheduleResult(
            [], fp_query, False,
            client_key=client_key,
            reasoning_error=bool(model_plan and model_plan.model and model_plan.error),
            guard_errors=[] if route_plans else guard_errors,
            exclusions=exclusions,
            bound_channel_key=bound_channel_key,
            encrypted_content_count=encrypted_content_count,
        )

    cfg = config.get()
    mode = (cfg.get("channelSelection") or "smart").lower()

    if mode == "smart":
        candidates = scorer.sort_by_score(candidates)
        saturated = scorer.sort_by_score(saturated)
    elif mode == "priority":
        candidates = load_balancing.sort_candidates_by_priority(
            candidates, cfg, requested_model=requested_model,
        )
        saturated = load_balancing.sort_candidates_by_priority(
            saturated, cfg, requested_model=requested_model,
        )
    # "order" 模式：按注册表原始顺序（config 中定义的顺序）

    candidates, affinity_hit = _apply_affinity(candidates, fp_query,
                                               client_key=client_key)

    if call_choices:
        def adapted(pair):
            choice = call_choices.get((pair[0].key, pair[1]))
            return choice is not None and choice.adapted

        previous = candidates[0] if candidates else None
        candidates.sort(key=adapted)
        saturated.sort(key=adapted)
        if candidates and candidates[0] != previous:
            affinity_hit = False

    return ScheduleResult(candidates, fp_query, affinity_hit,
                          client_key=client_key, saturated=saturated,
                          route_plans=route_plans, guard_errors=guard_errors,
                          exclusions=exclusions,
                          bound_channel_key=bound_channel_key,
                          encrypted_content_count=encrypted_content_count,
                          call_choices=call_choices)
