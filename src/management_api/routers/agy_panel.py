"""AGY-only configuration projection. No probes, credential fields or URL input."""
from collections import defaultdict
from typing import Literal
from uuid import uuid4

from fastapi import APIRouter, Depends, Response
from pydantic import BaseModel, ConfigDict, Field

from src import channel_state, config, cooldown, log_db, state_db
from src.antigravity.quota import catalog_source, normalize_quota_info
from src.channel.agy_acp_cli_channel import _entry_enabled_models
from src.channel.agy_proxies import proxies
from src.management_auth import Capability
from src.management_control import ManagementError, ManagementErrorCode as Code
from src.management_control.channels import ChannelControl
from src.management_control.channels.list_stats import month_start
from src.management_control.context import audit_record
from src.management_control.oauth.usage_sections import build_usage_sections, raw_usage
from src.management_control.stats_cache import STATS_CACHE, snapshot_key
from src.oauth_ids import account_key
from ..dependencies import get_management_runtime, require_capability

router = APIRouter(prefix='/agy-channels', dependencies=[Depends(require_capability(Capability.READ))])
BACKEND = 'agy-acp-cli'


class Strict(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True, str_strip_whitespace=True)


class Mapping(Strict):
    real: str = Field(max_length=160, pattern=r'^[a-zA-Z0-9][a-zA-Z0-9_.:-]*$')
    alias: str = Field(max_length=160, pattern=r'^[\w-][\w./:+-]*$')


class Draft(Strict):
    name: str = Field(max_length=80, pattern=r'^[\w-][\w. -]*$')
    revision: str | None = Field(default=None, pattern=r'^chrev_[0-9a-f]{32}$')
    accountEmail: str = Field(min_length=1, max_length=320)
    proxyId: str = Field(max_length=256)
    models: list[Mapping] = Field(min_length=1, max_length=128)
    toolsMode: Literal['client_only', 'native_only', 'merge']
    systemPromptMode: Literal['append_system', 'user_wrapper', 'replace']
    enabled: bool


def accounts(cfg):
    # The transport resolves by exact email, not by project. Never imply it
    # can select the second of two projects sharing the same address.
    groups = defaultdict(list)
    for account in cfg['oauthAccounts']:
        if (account.get('provider') or '').strip().lower() == 'antigravity' and account.get('email'):
            groups[account['email']].append(account)
    return {mail: rows[0] if len(rows) == 1 else None for mail, rows in groups.items()}


def available(account):
    return bool(account and account.get('enabled', True) and not account.get('disabled_reason'))


def account_data(email, account, pauses):
    if account is None:
        return {'email': email, 'available': False, 'ambiguous': True}
    key = account_key(account)
    row = state_db.quota_load(key) or {}
    sections = build_usage_sections('antigravity', row, None)
    quota = []
    for section in sections:
        for item in section['items']:
            if item['remaining_percent'] is not None or item['remaining'] is not None or item['resets_at']:
                quota.append({'group': section['title'], 'window': item['label'],
                              'remainingPercent': item['remaining_percent'], 'credits': item['remaining'],
                              'reset': item['resets_at']})
    catalog = account.get('account_model_catalog') or {}
    models = {}
    for record in catalog.get('models') or []:
        mid = record.get('id') or record.get('model')
        if mid:
            source = catalog_source(catalog, catalog.get('antigravityGenerationBaseUrl'), mid)
            models[mid] = normalize_quota_info(source.get('quotaInfo') or record.get('quotaInfo'))
    for mid in account.get('models') or []:
        if isinstance(mid, str):
            models.setdefault(mid, {})
    block = raw_usage(row).get('antigravity') or {}
    return {'email': email, 'available': available(account), 'models': models,
            'quotaDisabled': account.get('disabled_reason') == 'quota',
            'quota': quota, 'fetchedAt': row.get('fetched_at'), 'stale': bool(block.get('quota_groups_stale')),
            'cooldowns': pauses['oauth:' + key]}


@router.get('')
def panel(response: Response):
    response.headers['Cache-Control'] = 'no-store'
    cfg = config.get()
    options = proxies(cfg)
    pauses = defaultdict(list)
    for item in cooldown.active_entries():
        pauses[item['channel_key']].append({'model': item['model'], 'until': item['cooldown_until']})
    since = month_start()
    month = STATS_CACHE.get(snapshot_key('month', since), lambda: log_db.stats_period_snapshot(since))['by_channel']
    channels = []
    for entry in cfg['channels']:
        if entry.get('customBackend') != BACKEND:
            continue
        key = 'api:' + entry['name']
        stats = month.get(key, {})
        total = stats.get('total', 0)
        errors = stats.get('error_count', 0)
        proxy_id = entry.get('proxyId') or ('keep' if entry.get('proxy') else '')
        channels.append({
            'name': entry['name'], 'revision': ChannelControl._revision(entry),
            'enabled': bool(entry.get('enabled', True)), 'accountEmail': entry.get('accountEmail'),
            'models': _entry_enabled_models(entry), 'toolsMode': entry.get('toolsMode') or 'merge',
            'systemPromptMode': entry.get('systemPromptMode') or 'append_system',
            'proxyId': proxy_id if proxy_id in options or proxy_id == 'keep' else 'missing',
            'requests': total, 'errors': errors, 'errorRate': errors / total if total else None,
            'cooldowns': pauses[key],
        })
    return {'channels': channels, 'accounts': [account_data(mail, a, pauses) for mail, a in accounts(cfg).items()],
            'proxies': [{'id': k, 'name': label} for k, (label, _) in options.items()]}


@router.post('', dependencies=[Depends(require_capability(Capability.SECRETS_WRITE))])
def save(draft: Draft, response: Response, context=Depends(require_capability(Capability.WRITE)),
         runtime=Depends(get_management_runtime)):
    response.headers['Cache-Control'] = 'no-store'
    key = 'api:' + draft.name
    if len({m.alias for m in draft.models}) != len(draft.models):
        raise ManagementError(Code.VALIDATION_FAILED, '客户端别名不能重复。')

    def mutate(cfg):
        current = next((c for c in cfg['channels'] if c.get('name') == draft.name), None)
        if draft.revision is None:
            if current:
                raise ManagementError(Code.RESOURCE_CONFLICT, '渠道名已使用，请换一个名称。')
            current = {'type': 'api', 'name': draft.name, 'generationId': uuid4().hex,
                       'protocol': 'openai-responses', 'customBackend': BACKEND}
            cfg['channels'].append(current)
        elif (not current or current.get('customBackend') != BACKEND
              or ChannelControl._revision(current) != draft.revision):
            raise ManagementError(Code.REVISION_CONFLICT, '渠道已变更，请返回列表刷新后再编辑。')
        account = accounts(cfg).get(draft.accountEmail)
        if not available(account) and (draft.enabled or draft.accountEmail != current.get('accountEmail')):
            raise ManagementError(Code.VALIDATION_FAILED, '请选择可用的 Antigravity 账号。')
        options = proxies(cfg)
        if draft.proxyId in options:
            current['proxyId'] = draft.proxyId
            current.pop('proxy', None)
        elif draft.proxyId != 'keep' or not current.get('proxy'):
            raise ManagementError(Code.VALIDATION_FAILED, '代理不存在，请刷新后重新选择。')
        current.update(draft.model_dump(exclude={'revision', 'proxyId'}))

    with config.serialized_updates():
        if channel_state.is_retired_source(key):
            raise ManagementError(Code.RESOURCE_CONFLICT, '此渠道名已停用，请换一个名称。')
        config.update(mutate)
    runtime.audit_sink.record(audit_record(context, action='channel.update' if draft.revision else 'channel.create',
                                           target=key, result='succeeded'))
    return {'name': draft.name}
