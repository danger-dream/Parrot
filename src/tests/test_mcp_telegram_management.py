"""MCP Telegram edits vs. concurrent management requests; no Telegram transport."""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from src import config, log_db
from src.management_api.dependencies import get_management_context
from src.management_api.routers import mcp
from src.management_auth import Capability
from src.management_control import ManagementError, ManagementErrorCode
from src.management_control.mcp import MCPControl
from src.mcp import catalog, policy
from src.telegram import states, ui
from src.telegram.menus import apikey_menu, mcp_menu
from src.tests.test_management_apikey_api import build_app, session_headers
from src.tests.test_management_apikey_control import context
from src.tests.test_tg_contract_channels_support import MenuTransport


BASE = '/api/management/v1'
KEY = BASE + '/api-keys/reader'


@pytest.fixture
def editing(tmp_path, monkeypatch):
    # Keep page 2 valid even if the edited key disappears.
    keys = {f'other-{i}': {'key': f'test-secret-{i}'} for i in range(5)}
    keys['reader'] = {'key': 'test-reader', 'allowMcp': True, 'mcpTools': ['web_fetch']}
    app, runtime, control, store, _ = build_app(tmp_path, initial_config={
        'apiKeys': keys, 'mcp': {'enabled': True, 'tools': {'web_fetch': True}},
    })
    monkeypatch.setattr(apikey_menu, '_CONTROL', control)
    monkeypatch.setattr(config, 'get', store.get)
    monkeypatch.setattr(states, '_states', {})
    monkeypatch.setattr(apikey_menu, '_schedule_detail_stats', lambda *a, **kw: None)
    monkeypatch.setattr(apikey_menu, '_schedule_list_stats', lambda *a, **kw: None)
    tg = MenuTransport()
    monkeypatch.setattr(ui, 'api', tg)
    short = apikey_menu._short_of('reader')

    def click(payload, message=123):
        assert apikey_menu.handle_callback(42, message, 'cb', payload.format(key=short))

    try:
        with TestClient(app, headers=session_headers(runtime)) as client:
            click('ak:mt:{key}:2')
            assert '☑ 网页抓取' in str(tg.calls[-1])
            yield client, click, tg.calls
    finally:
        runtime.close()


@pytest.mark.parametrize('edit', ['ak:mtg:{key}:0', 'ak:mtc:{key}'])
def test_tg_stale_tools_cannot_restore_web_revocation(editing, edit):
    client, click, calls = editing
    assert policy.allowed_tools('reader') == ['web_fetch']
    revision = client.get(KEY).json()['data']['revision']
    changed = client.patch(KEY, json={'mcpTools': ['web_search']}, headers={'If-Match': revision})
    assert changed.status_code == 200 and not policy.tool_allowed('reader', 'web_fetch')
    click(edit)
    click('ak:mts:{key}')
    current = client.get(KEY).json()['data']
    assert current['mcpTools'] == ['web_search']
    assert current['revision'] == changed.json()['data']['revision']
    assert not policy.tool_allowed('reader', 'web_fetch')
    assert '未保存' in calls[-2]['payload']['text']
    assert '☑ 网络搜索' in str(calls[-1]) and '☐ 网页抓取' in str(calls[-1])
    # Explicit edits from the refreshed snapshot can still be saved normally.
    click('ak:mtg:{key}:1')
    click('ak:mts:{key}')
    assert policy.allowed_tools('reader') == ['web_search', 'web_fetch']
    assert 'ak:page:2' in str(calls[-1])
    assert states.get_state(42) is None


@pytest.mark.parametrize('finish', ['ak:mts:{key}', 'ak:mtx:{key}'])
def test_tg_removed_key_returns_to_original_list_page(editing, finish):
    client, click, calls = editing
    revision = client.get(KEY).json()['data']['revision']
    assert client.delete(KEY, headers={'If-Match': revision}).status_code == 204
    click(finish)
    assert states.get_state(42) is None
    assert 'API Key 管理' in calls[-1]['payload']['text']
    assert 'ak:page:2' in str(calls[-1]) and 'other-4' in str(calls[-1])
    assert client.get(KEY).status_code == 404


def test_tg_older_message_cannot_modify_or_cancel_current_draft(editing):
    _, click, calls = editing
    click('ak:mt:{key}:2', message=124)
    click('ak:mtc:{key}')
    click('ak:mtx:{key}')
    current = states.get_state(42)
    assert current and current['data']['checked'] == ['web_fetch']
    assert 'API Key 管理' in calls[-1]['payload']['text']


def test_tg_unversioned_draft_fails_closed(editing):
    _, click, calls = editing
    states.set_state(42, apikey_menu._MCP_STATE, {
        'name': 'reader', 'checked': [], 'page': 2, 'message_id': 123,
    })
    click('ak:mts:{key}')
    assert calls[-1]['payload']['text'] == '会话已过期'
    assert policy.allowed_tools('reader') == ['web_fetch']


def test_tg_tool_breakdown_includes_all_calls(monkeypatch):
    by_tool = [{'toolName': name, 'calls': 4 if name == 'web_fetch' else 5}
               for name in catalog.TOOL_NAMES]
    total = sum(row['calls'] for row in by_tool)
    summary = {'calls': total, 'success': total, 'byTool': by_tool}
    monkeypatch.setattr(mcp_menu._CONTROL, 'summary', lambda *a, **kw: summary)
    main, _ = mcp_menu._main_text_and_kb(42)
    logs = mcp_menu._render_list([], page=1, pages=1, summary=summary)
    for row in by_tool:
        tool, count = row['toolName'], row['calls']
        assert f'{mcp_menu._tool_icon(tool)} {count}' in main
        assert f'{mcp_menu._tool_label(tool)} {count}' in logs


def test_mcp_log_body_requires_same_capability_before_storage_and_http(tmp_path, monkeypatch):
    app, runtime, *_ = build_app(tmp_path)
    app.include_router(mcp.router, prefix=BASE)
    reads = []

    def detail(call_id):
        reads.append(call_id)
        return {'call_id': call_id, 'result_body': 'stored'}

    monkeypatch.setattr(log_db, 'mcp_call_detail', detail)
    control = MCPControl()
    url = BASE + '/mcp/logs/example/result'
    try:
        with TestClient(app) as client:
            reader = context(Capability.READ)
            app.dependency_overrides[get_management_context] = lambda: reader
            assert client.get(url).status_code == 403
            with pytest.raises(ManagementError) as denied:
                control.result_body(reader, 'example')
            assert denied.value.code == ManagementErrorCode.CAPABILITY_DENIED
            assert not reads
            body_reader = context(Capability.LOG_BODY_READ)
            app.dependency_overrides[get_management_context] = lambda: body_reader
            result = client.get(url)
            assert result.status_code == 200
            assert result.json()['data']['body'] == control.result_body(body_reader, 'example')['body'] == 'stored'
    finally:
        runtime.close()
