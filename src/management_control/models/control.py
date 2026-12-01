"""Unified model-center query and state use cases.

This control is transport-neutral and owns no persistent cache. Management API
and Telegram receive the same lifecycle instance from ``ManagementControls``.
Existing specialist controls remain authoritative for their domains.
"""

from __future__ import annotations

import base64
import copy
import hashlib
import json
from dataclasses import dataclass, replace
from enum import Enum
from typing import Any, Mapping

from src import config, model_mapping, model_metadata, model_names, model_state
from src.model_registry import runtime as model_registry
from src.cooldown import ACCOUNT_SCOPE, is_account_restriction
from src.management_control.auxiliary.media import (
    AntigravityMediaControl,
    ImageControl,
    VideoControl,
    XaiMediaControl,
    oauth_media_restrictions,
)
from src.management_control.channels.service import ChannelControl
from src.management_control.context import AuditSink, ManagementContext
from src.management_control.errors import ErrorField, ManagementError, ManagementErrorCode
from src.management_control.mapping.control import MappingControl
from src.management_control.oauth.control import OAuthControl
from src.management_control.operations import ManagementOperation, OperationStore
from src.management_control.routing_account_ids import oauth_channel_key_from_account_id
from src.oauth import pause_display

from .upstream_sync import UpstreamSync
from .common import (
    DomainControl,
    ModelKind,
    ModelOwnerRef,
    ModelSourceType,
    stable_revision,
)


class ModelStatus(str, Enum):
    ENABLED = "enabled"
    DISABLED = "disabled"
    VISIBLE = "visible"
    HIDDEN = "hidden"


@dataclass(frozen=True, slots=True)
class ModelSourceRef:
    type: ModelSourceType
    id: str


@dataclass(frozen=True, slots=True)
class ModelIdentity:
    kind: ModelKind
    model_id: str
    provider: str | None = None
    owner: ModelOwnerRef | None = None


@dataclass(frozen=True, slots=True)
class ModelFilters:
    kinds: tuple[ModelKind, ...] = ()
    text: str | None = None
    source: ModelSourceRef | None = None
    statuses: tuple[ModelStatus, ...] = ()


@dataclass(frozen=True, slots=True)
class ModelSourceView:
    type: ModelSourceType
    id: str
    label: str
    provider: str
    outbound_model: str
    source_enabled: bool
    container_enabled: bool
    effective_routable: bool
    effective_metadata: Mapping[str, Any]
    value_source: Mapping[str, str]
    constrained_by: Mapping[str, tuple[str, ...]]
    unavailable_reason: str | None = None
    enabled_override: bool = False
    restrictions: tuple[dict, ...] | None = None


@dataclass(frozen=True, slots=True)
class ModelView:
    resource_key: str
    identity: ModelIdentity
    model_id: str
    aliases: tuple[str, ...]
    global_enabled: bool | None
    visible: bool | None
    common_metadata: Mapping[str, Any]
    sources: tuple[ModelSourceView, ...]
    editable: bool
    revision: str

    def available_in(self, source: ModelSourceRef | None = None) -> bool:
        """Effective availability in this query, independent of discovery visibility."""
        return self.identity.kind in (ModelKind.CHAT, ModelKind.IMAGE, ModelKind.VIDEO) and any(
            row.effective_routable and (self.global_enabled is True or row.enabled_override)
            for row in self.sources
            if source is None or source.type is ModelSourceType.GLOBAL
            or (row.type is source.type and row.id == source.id)
        )


@dataclass(frozen=True, slots=True)
class ModelPage:
    items: tuple[ModelView, ...]
    page: int
    page_size: int
    total: int
    has_next: bool
    revision: str


class ModelSelectionMode(str, Enum):
    IDS = "ids"
    FILTER = "filter"


@dataclass(frozen=True, slots=True)
class ModelSelection:
    mode: ModelSelectionMode
    model_ids: tuple[str, ...] = ()
    filters: ModelFilters | None = None
    excluded_model_ids: tuple[str, ...] = ()


class ModelStateField(str, Enum):
    ENABLED = "enabled"
    VISIBLE = "visible"


@dataclass(frozen=True, slots=True)
class ModelStateTarget:
    field: ModelStateField
    value: bool


@dataclass(frozen=True, slots=True)
class ModelStateItemResult:
    model_id: str
    status: str


@dataclass(frozen=True, slots=True)
class ModelStateResult:
    items: tuple[ModelStateItemResult, ...]
    revision: str


def _resource_key(identity: ModelIdentity) -> str:
    owner = identity.owner
    payload = {
        "kind": identity.kind.value,
        "modelId": identity.model_id,
        "provider": identity.provider,
        "owner": None if owner is None else {"type": owner.type.value, "id": owner.id},
    }
    digest = hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    ).digest()[:18]
    return "mdl_" + base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")


def _string_list(value: Any) -> list[str]:
    if not isinstance(value, (list, tuple)):
        return []
    return list(dict.fromkeys(
        item.strip() for item in value if isinstance(item, str) and item.strip()
    ))


class ModelCenterControl(DomainControl):
    def __init__(
        self,
        *,
        mapping: MappingControl | None = None,
        oauth: OAuthControl | None = None,
        channels: ChannelControl | None = None,
        images: ImageControl | None = None,
        videos: VideoControl | None = None,
        xai_media: XaiMediaControl | None = None,
        antigravity_media: AntigravityMediaControl | None = None,
        operations: OperationStore | None = None,
        audit_sink: AuditSink | None = None,
    ) -> None:
        super().__init__(audit_sink=audit_sink)
        self._mapping = mapping or MappingControl(audit_sink=audit_sink, operation_store=operations)
        self._oauth = oauth or OAuthControl(audit_sink=audit_sink)
        self._channels = channels or ChannelControl(audit_sink=audit_sink)
        self._images = images or ImageControl(audit_sink=audit_sink)
        self._videos = videos or VideoControl(audit_sink=audit_sink)
        self._xai_media = xai_media or XaiMediaControl(audit_sink=audit_sink)
        self._antigravity_media = antigravity_media or AntigravityMediaControl(
            audit_sink=audit_sink,
        )
        self._operations = operations
        self._upstream_sync = UpstreamSync(self)

    @property
    def mapping(self) -> MappingControl:
        return self._mapping

    @property
    def oauth(self) -> OAuthControl:
        return self._oauth

    @property
    def channels(self) -> ChannelControl:
        return self._channels

    @property
    def images(self) -> ImageControl:
        return self._images

    @property
    def videos(self) -> VideoControl:
        return self._videos

    @property
    def xai_media(self) -> XaiMediaControl:
        return self._xai_media

    @property
    def antigravity_media(self) -> AntigravityMediaControl:
        return self._antigravity_media

    @property
    def operations(self) -> OperationStore:
        if self._operations is None:
            raise ManagementError(ManagementErrorCode.SERVICE_NOT_READY)
        return self._operations

    @staticmethod
    def _binding_view(
        model_id: str, *, scope_key: str | None, outbound_model: str | None,
    ) -> tuple[dict[str, Any], dict[str, str], dict[str, tuple[str, ...]]]:
        try:
            binding = model_metadata.resolve_binding(
                model_id, scope_key=scope_key, outbound_model=outbound_model,
            )
        except Exception:
            binding = None
        if binding is None:
            return {}, {}, {}
        return (
            dict(binding.metadata),
            dict(getattr(binding, "value_source", {}) or {}),
            {
                key: tuple(value)
                for key, value in (
                    getattr(binding, "constrained_by", {}) or {}
                ).items()
            },
        )

    @staticmethod
    def _common_metadata(model_id: str) -> dict[str, Any]:
        try:
            common, _ = model_metadata.get_override_fields(model_id)
        except Exception:
            return {}
        return common

    def _chat_views(self, cfg: Mapping[str, Any]) -> list[ModelView]:
        by_model: dict[str, list[ModelSourceView]] = {}
        aliases_by_target: dict[str, list[str]] = {}
        state = model_state.state_snapshot(cfg)
        api_disabled = {
            source: set(values)
            for source, values in state["apiSourceDisabledModels"].items()
        }

        for entry in cfg.get("channels") or ():
            if not isinstance(entry, Mapping):
                continue
            name = str(entry.get("name") or "").strip()
            if not name:
                continue
            source_id = f"api:{name}"
            provider = str(entry.get("providerId") or "").strip()
            if not provider:
                provider = "claude" if str(entry.get("protocol") or "anthropic") == "anthropic" else "openai"
            container_enabled = bool(entry.get("enabled", True)) and not bool(entry.get("disabled_reason"))
            for raw_model in entry.get("models") or ():
                if isinstance(raw_model, Mapping):
                    outbound = str(raw_model.get("real") or "").strip()
                    model_id = str(raw_model.get("alias") or outbound).strip()
                else:
                    outbound = str(raw_model or "").strip()
                    model_id = outbound
                if not model_id or not outbound:
                    continue
                api_names = {model_id}
                model_id = model_registry.model_of(source_id, outbound) or model_id
                api_names.add(model_id)
                source_enabled = not api_names & api_disabled.get(source_id, set())
                global_enabled = model_state.is_global_enabled(model_id, cfg, source_key=source_id)
                metadata, value_source, constrained = self._binding_view(
                    model_id, scope_key=source_id, outbound_model=outbound,
                )
                by_model.setdefault(model_id, []).append(ModelSourceView(
                    type=ModelSourceType.API, id=source_id, label=name, provider=provider,
                    outbound_model=outbound, source_enabled=source_enabled,
                    container_enabled=container_enabled,
                    effective_routable=global_enabled and source_enabled and container_enabled,
                    enabled_override=model_state.has_source_enable_override(source_id, model_id, cfg),
                    effective_metadata=metadata, value_source=value_source,
                    constrained_by=constrained,
                ))

        entries = {}
        for row in self._oauth.backend.cooldown_entries():
            key = str(row.get("channel_key") or "")
            if key.startswith("oauth:"):
                entries.setdefault(key, []).append(row)
        now_ms = self._oauth.backend.now_ms()
        for account in self._oauth.backend.list_accounts():
            if not isinstance(account, dict):
                continue
            try:
                account_id = self._oauth.backend.account_id(account)
                provider = self._oauth.backend.provider_of(account)
                selection = self._oauth.backend.account_model_selection(account)
            except Exception:
                continue
            if not account_id:
                continue
            if provider == "qoder" and model_registry.current() is None:
                from src.oauth.qoder.catalog import model_aliases
                for outbound, alias in model_aliases(selection.get("records") or []).items():
                    if outbound in selection.get("models", ()):
                        aliases_by_target.setdefault(outbound, []).append(alias)
            label = str(account.get("label") or account_id)
            ag_channel_disabled = False
            if provider == "antigravity":
                from src.oauth import antigravity as ag_provider
                ag_channel_disabled = not ag_provider.is_oauth_enabled(cfg)
            container_enabled = (
                bool(account.get("enabled", True))
                and not bool(account.get("disabled_reason"))
                and not ag_channel_disabled
            )
            disabled = set(selection.get("disabled_models") or ())
            # The public ZCode catalog is not an account's entitlement. Keep
            # every catalog row visible, but use the same eligibility as routing.
            zhipu_effective = set(selection.get("effective_models") or ()) if provider == "zhipu" else None
            scope_key = oauth_channel_key_from_account_id(account_id)
            pause = self._oauth.backend.cooldown_state(scope_key, ACCOUNT_SCOPE)
            pause_active = bool(pause and (pause.get("cooldown_until") or 0) > self._oauth.backend.now_ms())
            account_restricted = pause_active and is_account_restriction(provider, pause)
            account_paused = pause_active and not account_restricted
            exact = pause_display.exact_entries(provider, entries.get(scope_key, ()))
            account_gates = (pause_display.account_restriction(provider, account),
                             pause_display.runtime_restriction(provider, exact.get(ACCOUNT_SCOPE) or {}, now_ms=now_ms))
            for outbound in selection.get("models") or ():
                outbound = str(outbound or "").strip()
                if not outbound:
                    continue
                model_id = model_registry.model_of(scope_key, outbound) or model_names.public_id(provider, outbound)
                source_enabled = outbound not in disabled
                global_enabled = model_state.is_global_enabled(model_id, cfg, source_key=scope_key)
                metadata, value_source, constrained = self._binding_view(
                    model_id, scope_key=scope_key, outbound_model=outbound,
                )
                by_model.setdefault(model_id, []).append(ModelSourceView(
                    type=ModelSourceType.OAUTH, id=account_id, label=label, provider=provider,
                    outbound_model=outbound, source_enabled=source_enabled,
                    container_enabled=container_enabled,
                    effective_routable=global_enabled and source_enabled and container_enabled
                        and not account_restricted and not account_paused
                        and (zhipu_effective is None or outbound in zhipu_effective),
                    enabled_override=model_state.has_source_enable_override(scope_key, model_id, cfg),
                    effective_metadata=metadata, value_source=value_source,
                    constrained_by=constrained,
                    restrictions=tuple(fact for fact in (*account_gates, pause_display.runtime_restriction(
                        provider, exact.get(model_names.canonical_id(provider, outbound)) or {}, now_ms=now_ms,
                    )) if fact),
                    unavailable_reason="channel_disabled" if ag_channel_disabled else (
                        "account_restricted" if account_restricted else (
                            "account_paused" if account_paused else (
                                "model_key_missing" if not (account.get("model_key") or account.get("project_key_id")) else
                                "entitlement_" + str(account.get("entitlement") or "unknown")
                            ) if zhipu_effective is not None and outbound not in zhipu_effective and source_enabled else None
                        )
                    ),
                ))

        for alias, target in model_mapping.get_global_map().items():
            aliases_by_target.setdefault(target, []).append(alias)
        views: list[ModelView] = []
        hidden = set(state["hiddenModels"])
        disabled = set(state["disabledModels"])
        for model_id, sources in by_model.items():
            identity = ModelIdentity(ModelKind.CHAT, model_id)
            views.append(ModelView(
                resource_key=_resource_key(identity), identity=identity, model_id=model_id,
                aliases=tuple(sorted(set(aliases_by_target.get(model_id, ())), key=str.casefold)),
                global_enabled=model_id not in disabled, visible=model_id not in hidden,
                common_metadata=self._common_metadata(model_id),
                sources=tuple(sorted(sources, key=lambda item: (item.type.value, item.id))),
                editable=True, revision="",
            ))
        return views

    @staticmethod
    def _media_view(
        *, kind: ModelKind, provider: str, owner: ModelOwnerRef, model_id: str,
        editable: bool,
    ) -> ModelView:
        identity = ModelIdentity(kind, model_id, provider=provider, owner=owner)
        return ModelView(
            resource_key=_resource_key(identity), identity=identity, model_id=model_id,
            aliases=(), global_enabled=None, visible=None, common_metadata={}, sources=(),
            editable=editable, revision="",
        )

    def _media_views(self, cfg: Mapping[str, Any]) -> list[ModelView]:
        views: list[ModelView] = []
        from src import image_catalog, oauth_manager
        accounts = {oauth_manager.get_account_key(a): a for a in cfg.get("oauthAccounts") or ()}
        facts_by_source = {}

        def media_facts(id, kind, model):
            key = id, kind, model
            if key not in facts_by_source:
                facts_by_source[key] = (oauth_media_restrictions(accounts[id], kind, dict(cfg), model=model) if id in accounts else ())
            return facts_by_source[key]

        by_model = {}
        for row in image_catalog.sources(dict(cfg)):
            source_type = ModelSourceType.API if row.key.startswith("api:") else ModelSourceType.OAUTH
            source_id = row.key if source_type is ModelSourceType.API else row.key[6:]
            metadata, value_source, constrained = self._binding_view(
                row.model, scope_key=row.key, outbound_model=row.upstream,
            )
            by_model.setdefault(row.model, []).append(ModelSourceView(
                type=source_type, id=source_id, label=row.label, provider=row.provider,
                outbound_model=row.upstream, source_enabled=row.source_enabled,
                container_enabled=row.enabled, effective_routable=row.available,
                enabled_override=model_state.has_source_enable_override(row.key, row.model, cfg),
                restrictions=media_facts(source_id, "image", row.upstream) if source_type is ModelSourceType.OAUTH else None,
                unavailable_reason=row.unavailable_reason or (
                    '图片模型或本来源已停用，请在模型中心启用。' if not row.available else None),
                effective_metadata=metadata, value_source=value_source, constrained_by=constrained,
            ))
        # Configured/reserved models stay visible to administrators, but lack
        # source availability unless a real account/channel supplies them.
        from src import media_config
        for values in media_config.model_map('image', dict(cfg)).values():
            for model in values: by_model.setdefault(model, [])
        mapping = model_mapping.get_global_map()
        hidden = set(model_state.state_snapshot(cfg)["hiddenModels"])
        for model, sources in by_model.items():
            identity = ModelIdentity(ModelKind.IMAGE, model)
            views.append(ModelView(
                resource_key=_resource_key(identity), identity=identity, model_id=model,
                aliases=tuple(sorted(alias for alias, real in mapping.items() if real == model)),
                global_enabled=model_state.is_global_enabled(model, cfg), visible=model not in hidden,
                common_metadata=self._common_metadata(model), sources=tuple(sources), editable=True, revision="",
            ))

        videos = {}
        for provider, values in media_config.model_map('video', dict(cfg)).items():
            for model in values: videos.setdefault(model, (provider, []))
        for row in image_catalog.sources(dict(cfg), kind='video'):
            videos.setdefault(row.model, (row.provider, []))[1].append(ModelSourceView(
                type=ModelSourceType.OAUTH, id=row.key[6:], label=row.label, provider=row.provider,
                outbound_model=row.upstream, source_enabled=row.source_enabled, container_enabled=row.enabled,
                effective_routable=row.available, unavailable_reason=row.unavailable_reason,
                restrictions=media_facts(row.key[6:], 'video', row.upstream),
                enabled_override=model_state.has_source_enable_override(row.key, row.model, cfg),
                effective_metadata={}, value_source={}, constrained_by={}))
        for model, (provider, sources) in videos.items():
            identity = ModelIdentity(ModelKind.VIDEO, model)
            views.append(ModelView(resource_key=_resource_key(identity), identity=identity, model_id=model,
                aliases=tuple(sorted(alias for alias, real in mapping.items() if real == model)),
                global_enabled=model_state.is_global_enabled(model, cfg), visible=model not in hidden,
                common_metadata={}, sources=tuple(sources), editable=False, revision=''))

        return views

    @staticmethod
    def _revision_payload(view: ModelView) -> dict[str, Any]:
        identity = view.identity
        return {
            "resourceKey": view.resource_key,
            "identity": {
                "kind": identity.kind.value, "modelId": identity.model_id,
                "provider": identity.provider,
                "owner": None if identity.owner is None else (
                    identity.owner.type.value, identity.owner.id
                ),
            },
            "aliases": view.aliases, "globalEnabled": view.global_enabled,
            "visible": view.visible, "commonMetadata": dict(view.common_metadata),
            "sources": [
                {
                    "type": source.type.value, "id": source.id,
                    "label": source.label,
                    "outbound": source.outbound_model,
                    "sourceEnabled": source.source_enabled,
                    "enabledOverride": source.enabled_override,
                    "containerEnabled": source.container_enabled,
                    "metadata": dict(source.effective_metadata),
                    "valueSource": dict(source.value_source),
                    "constrainedBy": dict(source.constrained_by),
                }
                for source in view.sources
            ],
            "editable": view.editable,
        }

    def _all_views(self) -> tuple[list[ModelView], str]:
        cfg = config.get()
        media = self._media_views(cfg)
        image_ids = {item.model_id for item in media if item.identity.kind is ModelKind.IMAGE}
        from src.image_catalog import is_image_name
        chat = [item for item in self._chat_views(cfg) if item.model_id not in image_ids
                and not (is_image_name(item.model_id) and all(source.provider == "antigravity" for source in item.sources))]
        values = chat + media
        values.sort(key=lambda item: (
            {ModelKind.CHAT: 0, ModelKind.IMAGE: 1, ModelKind.VIDEO: 2}[item.identity.kind],
            item.model_id.casefold(), (item.identity.provider or "").casefold(),
            "" if item.identity.owner is None else item.identity.owner.type.value,
            "" if item.identity.owner is None else (item.identity.owner.id or ""),
        ))
        revision = stable_revision([self._revision_payload(item) for item in values])
        return [replace(item, revision=revision) for item in values], revision

    def _source_exists(self, values: list[ModelView], source: ModelSourceRef) -> bool:
        if source.type is ModelSourceType.GLOBAL:
            return not source.id
        for item in values:
            if any(row.type is source.type and row.id == source.id for row in item.sources):
                return True
            owner = item.identity.owner
            if owner is not None and owner.type is source.type and owner.id == source.id:
                return True
        # A real container can have an empty catalog (new account or failed
        # discovery). It must remain openable so the user can synchronize it.
        if source.type is ModelSourceType.OAUTH:
            return self._oauth.backend.get_account_exact(source.id) is not None
        if source.type is ModelSourceType.API:
            return any(f"api:{entry.get('name')}" == source.id for entry in config.get().get("channels") or ())
        return False

    @staticmethod
    def _source_matches(item: ModelView, source: ModelSourceRef) -> bool:
        if source.type is ModelSourceType.GLOBAL:
            owner = item.identity.owner
            return item.identity.kind in (ModelKind.CHAT, ModelKind.IMAGE) or (
                owner is not None and owner.type is ModelSourceType.GLOBAL
            )
        if any(row.type is source.type and row.id == source.id for row in item.sources):
            return True
        owner = item.identity.owner
        return owner is not None and owner.type is source.type and owner.id == source.id

    @staticmethod
    def _status_matches(item: ModelView, filters: ModelFilters) -> bool:
        if not filters.statuses:
            return True
        if item.identity.kind not in (ModelKind.CHAT, ModelKind.IMAGE):
            return False
        enabled = item.available_in(filters.source)
        checks = {
            ModelStatus.ENABLED: enabled, ModelStatus.DISABLED: not enabled,
            ModelStatus.VISIBLE: item.visible is True, ModelStatus.HIDDEN: item.visible is False,
        }
        return any(checks[value] for value in filters.statuses)

    def _filtered_views(self, values: list[ModelView], filters: ModelFilters) -> list[ModelView]:
        if filters.source is not None:
            source = filters.source
            if source.type is ModelSourceType.GLOBAL and source.id:
                raise self._validation("sourceId", "NOT_ALLOWED", "global source does not accept sourceId")
            if source.type is not ModelSourceType.GLOBAL and not source.id:
                raise self._validation("sourceId", "REQUIRED", "sourceId is required")
            if not self._source_exists(values, source):
                raise ManagementError(ManagementErrorCode.RESOURCE_NOT_FOUND)
        kinds = set(filters.kinds)
        needle = " ".join((filters.text or "").strip().casefold().split())
        result: list[ModelView] = []
        for item in values:
            if kinds and item.identity.kind not in kinds:
                continue
            if filters.source is not None and not self._source_matches(item, filters.source):
                continue
            if needle:
                text = " ".join((
                    item.model_id, *item.aliases,
                    *(source.outbound_model for source in item.sources),
                    *(str(source.effective_metadata.get("name") or "") for source in item.sources),
                    *(source.label for source in item.sources),
                )).casefold()
                if needle not in text:
                    continue
            if not self._status_matches(item, filters):
                continue
            result.append(item)
        return result

    def list_models(
        self,
        context: ManagementContext | None = None,
        *,
        filters: ModelFilters | None = None,
        page: int = 1,
        page_size: int = 50,
    ) -> ModelPage:
        self._read(context)
        if page < 1:
            raise self._validation("page", "OUT_OF_RANGE", "page must be at least 1")
        if page_size < 1 or page_size > 200:
            raise self._validation("pageSize", "OUT_OF_RANGE", "pageSize must be between 1 and 200")
        filters = filters or ModelFilters()
        values, revision = self._all_views()
        values = self._filtered_views(values, filters)
        # Stable sort over the canonical name order, BEFORE pagination. Keep
        # unavailable models manageable, but never let them displace live ones.
        # A source-filtered list uses that source, not another account's state.
        values.sort(key=lambda item: (
            {ModelKind.CHAT: 0, ModelKind.IMAGE: 1, ModelKind.VIDEO: 2}[item.identity.kind],
            item.identity.kind in (ModelKind.CHAT, ModelKind.IMAGE) and not item.available_in(filters.source),
        ))
        start = (page - 1) * page_size
        return ModelPage(
            items=tuple(values[start:start + page_size]), page=page, page_size=page_size,
            total=len(values), has_next=start + page_size < len(values), revision=revision,
        )

    def get_model(
        self, context: ManagementContext | None, resource_key: str,
    ) -> ModelView:
        self._read(context)
        key = str(resource_key or "").strip()
        values, _ = self._all_views()
        matches = [item for item in values if item.resource_key == key]
        if len(matches) != 1:
            raise ManagementError(ManagementErrorCode.RESOURCE_NOT_FOUND)
        return matches[0]

    def presentation(self, context: ManagementContext | None, views, *, detail: bool = False,
                     source: ModelSourceRef | None = None) -> dict[str, dict]:
        """Round 3: TG list/detail facts beyond ModelView (see presentation.py)."""
        self._read(context)
        from .presentation import present
        return present(self, context, list(views), detail=detail, source=source)

    @staticmethod
    def _chat_by_id(values: list[ModelView]) -> dict[str, ModelView]:
        return {item.model_id: item for item in values if item.identity.kind in (ModelKind.CHAT, ModelKind.IMAGE)}

    def _selection_models(
        self, values: list[ModelView], selection: ModelSelection,
    ) -> list[str]:
        chat = self._chat_by_id(values)
        if selection.mode is ModelSelectionMode.IDS:
            raw = list(selection.model_ids)
            if not raw or len(raw) > 10_000:
                raise self._validation("modelIds", "SIZE", "modelIds must contain 1 to 10000 items")
            model_ids = list(dict.fromkeys(str(value or "").strip() for value in raw))
            if any(not value for value in model_ids):
                raise self._validation("modelIds", "EMPTY", "modelIds must not contain empty values")
            missing = [value for value in model_ids if value not in chat]
            if missing:
                if any(item.model_id in missing for item in values):
                    raise ManagementError(ManagementErrorCode.UNSUPPORTED_VALUE)
                raise ManagementError(ManagementErrorCode.RESOURCE_NOT_FOUND)
            return model_ids
        if selection.mode is not ModelSelectionMode.FILTER or selection.filters is None:
            raise self._validation("selection", "INVALID", "filter selection requires filters")
        matched = self._filtered_views(values, selection.filters)
        if any(item.identity.kind not in (ModelKind.CHAT, ModelKind.IMAGE) for item in matched):
            raise ManagementError(ManagementErrorCode.UNSUPPORTED_VALUE)
        excluded = {str(value or "").strip() for value in selection.excluded_model_ids}
        return [item.model_id for item in matched if item.model_id not in excluded]

    def set_state(
        self,
        context: ManagementContext | None,
        *,
        scope: ModelSourceRef | None,
        selection: ModelSelection,
        target: ModelStateTarget,
        expected_revision: str | None,
    ) -> ModelStateResult:
        actual = self._write(context)
        if target.field is ModelStateField.VISIBLE and scope is not None:
            raise ManagementError(ManagementErrorCode.UNSUPPORTED_VALUE)
        if scope is not None and scope.type not in {ModelSourceType.OAUTH, ModelSourceType.API}:
            raise self._validation("scope.type", "UNSUPPORTED_SCOPE", "state scope must be oauth or api")
        statuses: list[ModelStateItemResult] = []

        with config.serialized_updates():
            values, current_revision = self._all_views()
            self._check_revision(expected_revision, current_revision, required=True)
            if scope is not None and not self._source_exists(values, scope):
                raise ManagementError(ManagementErrorCode.RESOURCE_NOT_FOUND)
            selected_models = self._selection_models(values, selection)
            if not selected_models:
                raise self._validation("selection", "EMPTY", "selection resolved to no models")
            chat = self._chat_by_id(values)
            for model_id in selected_models:
                view = chat[model_id]
                if scope is None:
                    before = view.visible if target.field is ModelStateField.VISIBLE else (
                        view.global_enabled or (not target.value and any(row.enabled_override for row in view.sources))
                    )
                else:
                    source_view = next(
                        (row for row in view.sources if row.type is scope.type and row.id == scope.id),
                        None,
                    )
                    if source_view is None:
                        raise self._validation("modelIds", "CROSS_SCOPE", "model is not in selected source")
                    before = source_view.source_enabled
                unchanged = before is target.value
                if scope is not None:
                    unchanged = unchanged and source_view.enabled_override is target.value
                statuses.append(ModelStateItemResult(
                    model_id=model_id,
                    status="unchanged" if unchanged else "updated",
                ))

            def mutate(cfg: dict[str, Any]) -> None:
                if scope is None:
                    if target.field is ModelStateField.VISIBLE:
                        model_state.set_visible_in_config(cfg, selected_models, target.value)
                    else:
                        model_state.set_global_enabled_in_config(cfg, selected_models, target.value)
                    return
                if scope.type is ModelSourceType.API:
                    model_state.set_api_source_enabled_in_config(
                        cfg, scope.id, selected_models, target.value,
                    )
                    return
                account = next((
                    item for item in cfg.get("oauthAccounts") or ()
                    if isinstance(item, dict) and self._oauth.backend.account_id(item) == scope.id
                ), None)
                if account is None:
                    raise ManagementError(ManagementErrorCode.RESOURCE_NOT_FOUND)
                provider = self._oauth.backend.provider_of(account)
                disabled = self._oauth.backend.account_disabled_models(account)
                source_key = oauth_channel_key_from_account_id(scope.id)
                upstream_ids = {
                    wire for model_id in selected_models
                    for wire in (model_registry.wires_of(source_key, model_id)
                                 or [model_names.upstream_id(provider, model_id)])
                }
                if target.value:
                    disabled.difference_update(upstream_ids)
                else:
                    disabled.update(upstream_ids)
                field = "cursor_disabled_models" if provider == "cursor" else "disabledModels"
                account[field] = sorted(disabled)
                model_state.set_source_enable_override_in_config(
                    cfg, oauth_channel_key_from_account_id(scope.id), selected_models, target.value,
                )

            with config.observe_reload_failures() as reload_failures:
                config.update(mutate, skip_if_unchanged=True)

        if reload_failures:
            self._audit(actual, "model_center.state.update", "runtime", "saved_reload_unconfirmed")
            message = "配置已保存，运行时重载未确认；请刷新状态，勿重放旧操作"
            raise ManagementError(
                ManagementErrorCode.DEPENDENCY_UNAVAILABLE, message,
                fields=(ErrorField(
                    path="runtime", code="SAVED_RELOAD_UNCONFIRMED", message=message,
                ),),
                retryable=False,
            )
        _, new_revision = self._all_views()
        target_name = "global" if scope is None else f"{scope.type.value}:{scope.id}"
        self._audit(actual, "model_center.state.update", target_name, "succeeded")
        return ModelStateResult(tuple(statuses), new_revision)

    def registry_overview(self, context: ManagementContext | None) -> tuple[model_registry.Overview, str]:
        """Unified naming: pending ids, merge suggestions, manual rules and per-model default effort."""
        self._read(context)
        cfg = config.get()
        return model_registry.overview(cfg), stable_revision(model_registry.admin_revision(cfg))

    def global_default_effort(self, context: ManagementContext | None) -> str:
        """The current global default reasoning effort (TG 「跟随全局（…）」)."""
        self._read(context)
        return model_registry.global_default_effort(config.get())

    def set_registry_enabled(
        self,
        context: ManagementContext | None,
        *,
        enabled: bool,
        expected_revision: str | None,
    ) -> str:
        actual = self._write(context)
        with config.serialized_updates():
            cfg = config.get()
            self._check_revision(expected_revision, stable_revision(model_registry.admin_revision(cfg)), required=True)
            with config.observe_reload_failures() as reload_failures:
                saved = config.update(lambda current: model_registry.write_enabled(current, enabled), skip_if_unchanged=True)
            revision = stable_revision(model_registry.admin_revision(saved))
        if reload_failures:
            self._audit(actual, "model_center.registry.enabled", "registry", "saved_reload_unconfirmed")
            message = "配置已保存，运行时重载未确认；请刷新状态，勿重放旧操作"
            raise ManagementError(
                ManagementErrorCode.DEPENDENCY_UNAVAILABLE, message,
                fields=(ErrorField(path="runtime", code="SAVED_RELOAD_UNCONFIRMED", message=message),),
                retryable=False,
            )
        self._audit(actual, "model_center.registry.enabled", "registry", "succeeded")
        return revision

    def replace_registry_rules(
        self,
        context: ManagementContext | None,
        *,
        rules: list[Mapping[str, Any]],
        dismissed: list[str],
        expected_revision: str | None,
    ) -> str:
        actual = self._write(context)
        try:
            clean = model_registry.normalize_rules(rules)
        except ValueError as exc:
            raise self._validation(str(exc), "INVALID_RULE", "rule type or field is missing or malformed") from None
        return self._registry_write(
            actual, expected_revision, "model_center.registry.rules",
            lambda cfg: model_registry.write_rules(cfg, clean, dismissed),
        )

    def set_default_effort(
        self,
        context: ManagementContext | None,
        *,
        model_id: str,
        effort: str | None,
        expected_revision: str | None,
    ) -> str:
        actual = self._write(context)
        registry = model_registry.current()
        if registry is None or model_id not in registry.models:
            raise ManagementError(ManagementErrorCode.RESOURCE_NOT_FOUND)
        from src.model_registry.names import EFFORTS
        if effort is not None and effort not in EFFORTS:
            raise self._validation("effort", "UNSUPPORTED_EFFORT", "effort must be one of " + ", ".join(EFFORTS))
        return self._registry_write(
            actual, expected_revision, "model_center.registry.default_effort",
            lambda cfg: model_registry.write_default_effort(cfg, model_id, effort),
        )

    def _registry_write(self, actual: ManagementContext, expected_revision: str | None, action: str, mutate) -> str:
        with config.serialized_updates():
            cfg = config.get()
            if not model_registry.enabled(cfg):
                raise ManagementError(ManagementErrorCode.UNSUPPORTED_VALUE, "统一模型名未开启")
            self._check_revision(expected_revision, stable_revision(model_registry.admin_revision(cfg)), required=True)
            with config.observe_reload_failures() as reload_failures:
                config.update(mutate, skip_if_unchanged=True)
        if reload_failures:
            self._audit(actual, action, "registry", "saved_reload_unconfirmed")
            message = "配置已保存，运行时重载未确认；请刷新状态，勿重放旧操作"
            raise ManagementError(
                ManagementErrorCode.DEPENDENCY_UNAVAILABLE, message,
                fields=(ErrorField(path="runtime", code="SAVED_RELOAD_UNCONFIRMED", message=message),),
                retryable=False,
            )
        self._audit(actual, action, "registry", "succeeded")
        return stable_revision(model_registry.admin_revision())

    def start_upstream_sync(
        self,
        context: ManagementContext | None,
        source: ModelSourceRef | None = None,
        *,
        sources: tuple[ModelSourceRef, ...] | None = None,
        progress_sink=None,
    ) -> ManagementOperation:
        return self._upstream_sync.start(self._write(context), source, sources, progress_sink)

    def sync_source_models(
        self, context: ManagementContext | None, source: ModelSourceRef,
    ) -> ManagementOperation:
        return self.start_upstream_sync(context, source)

    def clear_model_errors(
        self,
        context: ManagementContext | None,
        *,
        source: ModelSourceRef,
        model_id: str,
    ) -> None:
        actual = self._write(context)
        model = str(model_id or "").strip()
        if not model:
            raise self._validation("modelId", "EMPTY", "modelId is required")
        if source.type is ModelSourceType.OAUTH:
            self._oauth.clear_model_error(actual, source.id, model)
            return
        if source.type is ModelSourceType.API:
            self._channels.clear_model_errors(actual, source.id, model)
            return
        raise self._validation("source.type", "UNSUPPORTED_SCOPE", "source must be oauth or api")
