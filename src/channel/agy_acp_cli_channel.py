"""AgyAcpCliChannel: Parrot channel targeting agy CLI 1.6.4-compatible requests.

Parrot issues upstream requests directly (no `agy` child process, no ACP stdio).
Focus: client compatibility (tool_choice, generation params, system prompt modes,
multimodal roles/order, alias routing) and session/transport reliability.
"""
from __future__ import annotations

import asyncio
import contextvars
import json
import math
import re
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Optional

from src import channel_state, config, cooldown, json_bytes, model_state, oauth_manager
from src.antigravity import DispatchGuardError, continuation, quota as ag_quota
from src.channel.base import Channel, ChannelDisplay, UpstreamRequest, build_dispatch_metadata
from src.oauth import antigravity as ag_provider
from src.oauth_ids import account_key as _account_key
from src.providers import antigravity_codec

from . import agy_native, agy_transport
from .agy_profile import format_user_request, native_tools_wrapper, sanitize_acp_value

BACKEND_TAG = "agy-acp-cli"
PROTOCOL_NAME = "openai-responses"

INBOUND_HARNESS_UA: contextvars.ContextVar[str] = contextvars.ContextVar("agy_acp_inbound_harness_ua", default="")

_NON_AGENT_UA_PREFIXES = (
    "mozilla/", "curl/", "wget/", "python-requests/", "python-urllib/", "python-httpx/", "httpx/",
    "node-fetch/", "postmanruntime/", "axios/", "go-http-client/", "java/", "okhttp/", "node/",
)

_UA_ALIAS_MAP = {
    "codex_cli_rs": "codex-cli",
    "codex_cli": "codex-cli",
    "claude_cli": "claude-cli",
    "claude-code": "claude-cli",
}


def parse_harness_user_agent(raw_ua: str) -> Optional[tuple[str, str]]:
    """Map an inbound harness User-Agent to (name, version) using official clientInfo rules."""
    ua = (raw_ua or "").strip()
    if not ua:
        return None
    low = ua.lower()
    if low.startswith(_NON_AGENT_UA_PREFIXES):
        return None

    m = re.match(r"^([A-Za-z][A-Za-z0-9_.+-]*)/([^\s;()]+)", ua)
    if m:
        raw_name, raw_ver = m.group(1), m.group(2)
    else:
        m2 = re.match(r"^([A-Za-z][A-Za-z0-9_.+-]{1,40})$", ua)
        if not m2:
            return None
        raw_name, raw_ver = m2.group(1), ""

    name_clean = sanitize_acp_value(_UA_ALIAS_MAP.get(raw_name.lower(), raw_name.lower()))
    ver_raw = re.sub(r"[^A-Za-z0-9.\-]+", "-", raw_ver).strip("-")
    if not ver_raw or not any(ch.isdigit() for ch in ver_raw):
        ver_clean = "unknown"
    else:
        ver_clean = sanitize_acp_value(ver_raw, is_version=True)
    return name_clean, ver_clean


def _entry_enabled_models(entry: dict) -> list[dict]:
    out: list[dict] = []
    for item in entry.get("models") or []:
        if isinstance(item, dict):
            r = str(item.get("real") or "").strip()
            a = str(item.get("alias") or r).strip()
        else:
            r = a = str(item or "").strip()
        if r and a:
            out.append({"real": r, "alias": a})
    return out


def _project_id_of(account: dict) -> str:
    pid = str(account.get("project_id") or account.get("projectId") or "").strip()
    if pid:
        return pid
    cat = account.get("account_model_catalog") or {}
    pid = str(cat.get("projectId") or "").strip() if isinstance(cat, dict) else ""
    return pid


def _is_tool_choice_none(payload: dict, gemini_tool_config: Optional[dict]) -> bool:
    tc = payload.get("tool_choice")
    if isinstance(tc, str) and tc.strip().lower() == "none":
        return True
    fcc = (gemini_tool_config or {}).get("functionCallingConfig") or {}
    if str(fcc.get("mode") or "").upper() == "NONE":
        return True
    return False


def _build_cli_tools(gemini_tools: Optional[list], mode: str) -> list[dict]:
    """Build the `tools` list for the upstream request according to toolsMode.

    Returns an empty list [] when no tools should be sent (caller then omits 'tools').
    """
    native = native_tools_wrapper()
    user_decls: list[dict] = []
    for grp in gemini_tools or []:
        if not isinstance(grp, dict):
            continue
        decls = grp.get("functionDeclarations") or grp.get("function_declarations") or []
        if isinstance(decls, list):
            user_decls.extend(d for d in decls if isinstance(d, dict) and str(d.get("name") or "").strip())

    if mode == "native_only":
        return native
    if mode == "client_only":
        if not user_decls:
            return []  # Never send a tool declaration when client has zero tools.
        return [{"functionDeclarations": user_decls}]
    # merge (default): official native declarations + client extras not colliding with native names
    if not user_decls:
        return native
    existing = {d["name"]: d for d in native[0].get("functionDeclarations", []) if isinstance(d, dict) and "name" in d}
    for d in user_decls:
        name = str(d.get("name") or "").strip()
        if name and name not in existing:
            existing[name] = d
    return [{"functionDeclarations": list(existing.values())}]


def _allowed_names_subset(gemini_tools: list[dict], names: list[str]) -> list[dict]:
    """Restrict declarations to allowed names while preserving group structure."""
    allow = set(names)
    out = []
    for grp in gemini_tools or []:
        decls = [d for d in (grp.get("functionDeclarations") or []) if str(d.get("name") or "") in allow]
        if decls:
            out.append({"functionDeclarations": decls})
    return out


def _resolve_tools_and_tool_config(payload: dict, gemini: dict, mode: str) -> tuple[list[dict], Optional[dict]]:
    """Return (tools_list, toolConfig_dict_or_None) honoring client tool_choice."""
    gemini_tools = gemini.get("tools") or []
    raw_tool_config = gemini.get("toolConfig")

    if _is_tool_choice_none(payload, raw_tool_config):
        return [], None

    tools_list = _build_cli_tools(gemini_tools, mode)

    # Build explicit functionCallingConfig from client tool_choice if present and compatible with sent tools.
    tool_config_out = None
    fcc_in = (raw_tool_config or {}).get("functionCallingConfig") or {}
    mode_in = str(fcc_in.get("mode") or "").upper()
    allowed_in = fcc_in.get("allowedFunctionNames") or []

    if mode_in in ("ANY", "AUTO") or allowed_in:
        sent_names = {d["name"] for grp in tools_list for d in grp.get("functionDeclarations", []) if isinstance(d, dict) and "name" in d}
        if allowed_in:
            valid_allowed = [str(n) for n in allowed_in if str(n) in sent_names]
            if valid_allowed:
                # Narrow declarations in client_only / merge to explicitly allowed tools when force-required
                if mode_in == "ANY" and tools_list:
                    # Keep declarations consistent with allowedFunctionNames subset
                    kept = _allowed_names_subset(tools_list, valid_allowed)
                    if kept:
                        tools_list = kept
                        sent_names = set(valid_allowed)
                tool_config_out = {"functionCallingConfig": {"mode": mode_in or "ANY", "allowedFunctionNames": valid_allowed}}
            else:
                # Allowed names do not intersect any sendable tool: do not emit impossible toolConfig
                if mode_in == "ANY":
                    # Force-specific tool that we did not send -> fall back to omitting tools to avoid false advertising
                    tools_list = []
                    tool_config_out = None
        elif mode_in == "ANY":
            if tools_list:
                all_names = [n for n in sorted(sent_names)]
                tool_config_out = {"functionCallingConfig": {"mode": "ANY", "allowedFunctionNames": all_names}}
            else:
                # client_only with required tool_choice but zero tools: omit tools so model won't hallucinate calls
                tools_list = []
        elif mode_in == "AUTO":
            if not tools_list:
                tool_config_out = None
    return tools_list, tool_config_out


@dataclass
class _SessionMeta:
    # Request identity, counters, retry ownership and history all belong to Parrot.
    acl_written: bool = False
    user_ts: dict[int, datetime] = field(default_factory=dict)
    last_used: float = field(default_factory=time.monotonic)
    acl_lock: asyncio.Lock = field(default_factory=asyncio.Lock)


def _apply_prompt(request: dict, mode: str, meta: _SessionMeta) -> None:
    parts = request.get('systemInstruction', {}).get('parts', [])
    client = '\n'.join(p['text'] for p in parts if p.get('text')).strip()
    system = client if client and mode == 'replace' else '<identity>You are a coding assistant. Use only tools available in this session.</identity>'
    system_parts = [{'text': system}]
    request['systemInstruction'] = {'role': 'user', 'parts': system_parts}
    marker = f'<HARNESS_SYSTEM_INSTRUCTIONS>\n{client}\n</HARNESS_SYSTEM_INSTRUCTIONS>' if client else ''
    pending = marker if mode == 'user_wrapper' else ''
    if marker and mode == 'append_system':
        system_parts.append({'text': marker})

    # The codec has already grouped tool calls and selected the provider-specific
    # result role. Only decorate actual user turns, without reordering images.
    turn = 0
    for content in request['contents']:
        parts = content['parts']
        if content['role'] != 'user' or any('functionResponse' in p for p in parts):
            continue
        turn += 1
        stamp = meta.user_ts.setdefault(turn, datetime.now().astimezone())
        texts = [p for p in parts if 'text' in p]
        if not texts and pending:
            texts = [{'text': ''}]
            parts.extend(texts)
        if not texts:
            continue
        first, last = texts[0], texts[-1]
        if first['text'].startswith('<USER_REQUEST>\n'):
            if pending:
                first['text'] = first['text'].replace('<USER_REQUEST>\n', '<USER_REQUEST>\n' + pending + '\n', 1)
        else:
            prefix, suffix = format_user_request('\0', stamp).split('\0')
            first['text'] = prefix + (pending + '\n' if pending else '') + first['text']
            last['text'] += suffix
        pending = ''
    if pending:
        system_parts.append({'text': pending})


class AgyAcpCliChannel(Channel):
    """Parrot channel issuing agy CLI 1.6.4-profiled requests directly to Google."""

    type = "oauth"
    provider = "antigravity"
    protocol = PROTOCOL_NAME
    cc_mimicry = False
    upstream_stream_only = True

    def __init__(self, entry: dict):
        self.custom_backend = BACKEND_TAG
        self.name = str(entry.get("name") or "agy-acp-cli").strip()
        self.key = f"api:{self.name}"
        self.display_name = f"{self.name} (CLI-ACP)" if entry.get("show_tag", True) else self.name
        self.entry = dict(entry)
        self.enabled = bool(entry.get("enabled", True))
        self.disabled_reason = entry.get("disabled_reason")
        try:
            self.max_concurrent = int(entry.get("maxConcurrent", 0) or 0)
        except (TypeError, ValueError):
            self.max_concurrent = 0

        self.fallback_host_name = sanitize_acp_value(str(entry.get("clientInfoName") or entry.get("hostName") or "omp"))
        self.fallback_host_version = sanitize_acp_value(str(entry.get("clientInfoVersion") or entry.get("hostVersion") or "19.8.14"), is_version=True)
        self.follow_harness_ua = bool(entry.get("followHarnessUA", True))
        self.host_name = self.fallback_host_name
        self.host_version = self.fallback_host_version
        self.host_path = f"{self.host_name}/{self.host_version}"

        self.tools_mode = str(entry.get("toolsMode") or "merge")  # merge | client_only | native_only
        self.system_prompt_mode = str(entry.get("systemPromptMode") or "append_system")  # append_system | user_wrapper | replace
        self.proxy = str(entry.get("proxy") or "").strip()
        self.proxy_id = str(entry.get("proxyId") or "").strip()
        try:
            self.max_sessions = max(16, min(4096, int(entry.get("maxSessions") or 256)))
        except (TypeError, ValueError):
            self.max_sessions = 256

        self.default_base_url = str(entry.get("baseUrl") or "").rstrip("/")

        self.account_email = str(entry.get("accountEmail") or "").strip()
        self.email = self.account_email
        self.account_key: Optional[str] = None
        self.state_key: Optional[str] = None
        self.project_id = ""
        self.base_url = self.default_base_url
        self.account_bound = False

        self._models_entries = _entry_enabled_models(entry)
        self.models = list(self._models_entries)
        self.model = ""
        self.tls_fingerprint = None

        self._conv_pool: dict[str, _SessionMeta] = {}
        self._conv_lock = asyncio.Lock()
        if self.account_email:
            try:
                self._resolve_target_account()
            except ValueError:
                pass
            else:
                # During a reload the registry still holds the previous channel.
                # Retain its bounded state and locks only for this exact binding.
                from .registry import get_channel
                old = get_channel(self.key)
                if (isinstance(old, AgyAcpCliChannel) and old.account_bound
                        and (old.state_key, old.base_url, old.project_id) == (self.state_key, self.base_url, self.project_id)):
                    self._conv_pool = old._conv_pool
                    self._conv_lock = old._conv_lock

    # ---------------- Model & account resolution ----------------

    def _available_models_wire(self) -> list[str]:
        return list(dict.fromkeys(m["real"] for m in self._models_entries))

    def list_client_models(self) -> list[str]:
        return list(dict.fromkeys(m["alias"] for m in self._models_entries))

    def supports_model(self, requested_model: str) -> Optional[str]:
        """Resolve ONLY explicitly configured client-facing aliases (avoid hijacking bare model names)."""
        req = str(requested_model or "").strip()
        if not req:
            return None
        for m in self._models_entries:
            if req == m["alias"]:
                return m["real"]
        return None

    def supports_media_model(self, kind: str, requested_model: str) -> bool:
        return False

    def resolve_request_model(self, requested_model: str, body: dict, ingress: str) -> Optional[str]:
        return self.supports_model(requested_model)

    def _resolve_target_account(self) -> tuple[str, dict]:
        from src import config as _cfg
        cfg = _cfg.get()
        for acc in cfg.get("oauthAccounts") or []:
            if str(acc.get("provider") or "").strip().lower() != "antigravity":
                continue
            if str(acc.get("email") or "") == self.account_email:
                if not acc.get("enabled", True):
                    raise ValueError(f"AgyAcpCliChannel {self.name}: bound OAuth account {self.account_email!r} is disabled")
                if acc.get("disabled_reason"):
                    raise ValueError(
                        f"AgyAcpCliChannel {self.name}: bound OAuth account {self.account_email!r} "
                        f"has disabled_reason={acc.get('disabled_reason')}"
                    )
                ak = _account_key(acc)
                self.account_key = ak
                self.email = self.account_email
                self.project_id = _project_id_of(acc)
                self.state_key = oauth_manager.account_state_key(acc)
                self.base_url = self._endpoint(acc)
                self.account_bound = True
                return ak, acc
        raise ValueError(f"AgyAcpCliChannel {self.name}: antigravity OAuth account {self.account_email!r} not found")

    def _dispatch_proxy(self) -> str:
        if not self.proxy_id:
            return self.proxy
        from .agy_proxies import proxies
        selected = proxies(config.get()).get(self.proxy_id)
        if not selected:
            raise DispatchGuardError(400, "invalid_request_error", "Bound AGY proxy is no longer available")
        return selected[1]

    def _endpoint(self, account: dict) -> str:
        return self.default_base_url or ag_provider.effective_request_base_url(account)

    def account_available(self, model: str) -> bool:
        if not self.account_bound or not ag_provider.is_oauth_enabled() or channel_state.is_deleted(self.state_key):
            return False
        live = oauth_manager.get_account(self.account_key)
        # AGY has its own explicitly selected aliases. Never widen them to all OAuth models.
        return bool(live and live.get('enabled', True) and not live.get('disabled_reason')
                    and self.project_id and _project_id_of(live) == self.project_id
                    and oauth_manager.account_state_key(live) == self.state_key
                    and self._endpoint(live) == self.base_url
                    and model not in (live.get('disabledModels') or [])
                    and ag_provider.model_at_generation_endpoint(live, model))

    def _guard_dispatch(self, model: str, requested: tuple[str, ...], metadata: dict) -> None:
        if not self.account_available(model):
            raise DispatchGuardError(400, 'invalid_request_error', 'Bound OAuth account, project or model unavailable')
        ag_quota.guard_account_validation(self.account_key)
        for name in (model, *requested):
            if name and not (model_state.is_global_enabled(name, source_key=self.key)
                             and model_state.is_source_enabled(self.key, name)):
                raise DispatchGuardError(400, 'invalid_request_error', 'Model disabled for this channel', param='model')
        if agy_native.model_metadata(oauth_manager.get_account(self.account_key), model) != metadata:
            raise DispatchGuardError(400, 'invalid_request_error', 'Model metadata changed before dispatch', param='model')
        if cooldown.is_blocked(self.state_key, model) or cooldown.is_blocked(self.key, model):
            raise DispatchGuardError(429, 'rate_limit_error', 'Bound OAuth account is cooling down', code='agy_cooldown')

    async def build_media_headers(self) -> dict[str, str]:
        return {}

    def resolve_host_path_for_current_request(self) -> tuple[str, str, str]:
        name, ver = self.fallback_host_name, self.fallback_host_version
        if self.follow_harness_ua:
            parsed = parse_harness_user_agent(INBOUND_HARNESS_UA.get(""))
            if parsed is not None:
                name, ver = parsed
        return name, ver, f"{name}/{ver}"

    async def _get_or_create_meta(self, trajectory: str) -> _SessionMeta:
        async with self._conv_lock:
            meta = self._conv_pool.get(trajectory)
            if meta is None:
                meta = self._conv_pool[trajectory] = _SessionMeta()
            meta.last_used = time.monotonic()
            if len(self._conv_pool) > self.max_sessions:
                for key in sorted(self._conv_pool, key=lambda k: self._conv_pool[k].last_used):
                    if key != trajectory and not self._conv_pool[key].acl_lock.locked():
                        del self._conv_pool[key]
                        if len(self._conv_pool) <= self.max_sessions:
                            break
            return meta

    async def build_upstream_request(
        self, requested_body: dict, resolved_model: str, *, ingress_protocol: str = "responses",
    ) -> UpstreamRequest:
        if not self.account_bound:
            self._resolve_target_account()
        live = oauth_manager.get_account(self.account_key)
        if not live:
            raise DispatchGuardError(400, 'invalid_request_error', 'Bound OAuth account unavailable')
        metadata = agy_native.model_metadata(live, resolved_model)
        requested = tuple(str(requested_body.get(k) or '') for k in ('model', '_client_visible_model'))

        def validate():
            self._guard_dispatch(resolved_model, requested, metadata)

        validate()
        prepared = await agy_native.prepare(self, requested_body, resolved_model, ingress_protocol, live, metadata)
        validate()
        access_token = await oauth_manager.ensure_channel_token(self)
        validate()
        identity = prepared.identity
        meta = await self._get_or_create_meta(identity.trajectory)
        _, _, host_path = self.resolve_host_path_for_current_request()
        gemini = prepared.gemini
        # Native wrapping normalizes tool schemas, signatures, IDs and roles. It
        # removes the output cap for some families; AGY honors the client's cap.
        cap = gemini['generationConfig']['maxOutputTokens']
        envelope = antigravity_codec.wrap_cloud_code(
            gemini, model=resolved_model, project_id=self.project_id, stream=True, request_identity=identity)
        request = envelope['request']
        # Only client declarations pass through the provider's schema converter.
        # Merge the built-in definitions afterwards, preserving their constraints.
        tools, tool_config = _resolve_tools_and_tool_config(prepared.payload, request, self.tools_mode)
        for field_name, value in (('tools', tools), ('toolConfig', tool_config)):
            if value:
                request[field_name] = value
            else:
                request.pop(field_name, None)
        request.setdefault('generationConfig', {})['maxOutputTokens'] = cap
        labels = request.setdefault('labels', {})
        if not labels:
            labels.update(cascade_id=identity.cascade, root_cascade_id=identity.cascade,
                          trajectory_id=identity.trajectory, request_id=f'{identity.trajectory}-{identity.round}',
                          last_step_index=str(identity.step - 1))
        labels['trajectory_source'] = 'CORTEX_TRAJECTORY_SOURCE_CLI'
        _apply_prompt(request, self.system_prompt_mode, meta)
        url = f'{self.base_url}/{ag_provider.API_VERSION}:streamGenerateContent?alt=sse'
        headers = self._build_headers(access_token, host_path=host_path)
        body_bytes = json_bytes.dumps_utf8(envelope, separators=(',', ':'))

        @asynccontextmanager
        async def _stream_hook(req, _factory):
            from .middleware import watch_client_disconnect
            watch_client_disconnect()
            proxy_val = self._dispatch_proxy()
            cancel_event = asyncio.Event()
            total = int((config.get().get('timeouts') or {}).get('total', 600))
            deadline = time.monotonic() + total

            def open_hop(physical):
                remaining = math.ceil(deadline - time.monotonic())
                if remaining <= 0:
                    raise TimeoutError('AGY total timeout before continuation')
                return agy_transport.open_agy_stream(
                    physical, account_key=self.account_key, timeout_sec=remaining,
                    proxy=proxy_val, cancel_event=cancel_event,
                )

            try:
                async with meta.acl_lock:
                    if not meta.acl_written:
                        validate()
                        acl_body = json_bytes.dumps_utf8({'trajectoryId': identity.trajectory}, separators=(',', ':'))
                        acl = _SimpleReq('POST', f'{self.base_url}/{ag_provider.API_VERSION}:writeTrajectoryAcls',
                                         list(headers.items()), acl_body)
                        async with agy_transport.open_agy_stream(
                            acl, acl_request=None, account_key=self.account_key, timeout_sec=min(20, total),
                            proxy=proxy_val, cancel_event=cancel_event,
                        ) as resp:
                            data = b''.join([chunk async for chunk in resp.aiter_bytes()])
                            if not 200 <= resp.status_code < 300:
                                import httpx
                                yield httpx.Response(resp.status_code, headers=dict(resp.headers), content=data)
                                return
                            meta.acl_written = True
                # ACL belongs to the trajectory, not to each continuation hop.
                async with continuation.guarded_continuation_context(req, open_hop, validate) as resp:
                    yield resp
            finally:
                cancel_event.set()

        return UpstreamRequest(
            method="POST",
            url=url,
            headers=headers,
            body=body_bytes,
            dynamic_tool_map=None,
            translator_ctx=prepared.context,
            dispatch_metadata=build_dispatch_metadata(envelope, "openai-responses", headers),
            stream_context_hook=_stream_hook,
        )

    def _build_headers(self, access_token: str, *, host_path: Optional[str] = None) -> dict[str, str]:
        ua = (
            f"antigravity/cli/1.6.4 (aidev_client; os_type=linux; arch=amd64; cl=1051926885; "
            f"auth_method=consumer; host_path={host_path or self.host_path})"
        )
        return {
            "user-agent": ua,
            "authorization": f"Bearer {access_token}",
            "content-type": "application/json",
            "x-aicode-account-track": "consumer",
            "accept-encoding": "gzip",
        }

    async def restore_response(self, chunk: bytes, dynamic_map: Optional[dict] = None) -> bytes:
        return chunk

    def display(self) -> ChannelDisplay:
        return ChannelDisplay(
            key=self.key,
            type="api",
            display_name=self.display_name,
            enabled=self.enabled,
            disabled_reason=self.disabled_reason,
            models=list(self.models),
        )


class _SimpleReq:
    """Minimal request object compatible with agy_transport.open_agy_stream."""

    def __init__(self, method: str, url: str, headers: list[list[str]], body: bytes):
        self.method = method
        self.url = url
        self.headers = {str(k): str(v) for k, v in headers}
        self.content = body
        self.extensions: dict = {}
