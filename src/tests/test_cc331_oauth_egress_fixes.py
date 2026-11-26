"""Claude auxiliary identity/route regression: real controls/threads, no sockets."""
import asyncio
import copy
import json
import socket
from contextlib import contextmanager
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit
import httpx
import pytest
from src import config, network, oauth_manager as om, oauth_model_discovery as discovery, state_db
from src.channel.oauth_channel import OAuthChannel
from src.oauth import add_context, claude_reset as cr
from src.proxy import manager as pm
from src.transports.policy import proxy_route_kwargs
from src.management_control.oauth import OAuthControl, OAuthProvider, CompleteOAuthLoginCommand
from src.management_control.oauth.contracts import public_value
from src.management_auth.principal import ManagementPrincipal, AuthMethod
from src.management_control.context import ManagementContext
KEY = 'claude:audit@example.test'
CH = 'oauth:' + KEY
MODEL = 'claude-opus-5-5'
AT = 'audit-at-original-SYNTHETIC'
NEW = 'audit-at-rotated-SYNTHETIC'
RT = 'audit-rt-original-SYNTHETIC'

def context():
    return ManagementContext('audit-request', ManagementPrincipal.administrator(subject_id='audit-operator', auth_method=AuthMethod.MANAGEMENT_KEY))

def entry():
    return dict(provider='claude', email='audit@example.test', access_token=AT, refresh_token=RT,
        expired='2999-01-01T00:00:00Z', enabled=True, models=[MODEL],
        claude_account_uuid='acct-audit', claude_organization_uuid='org-audit')

def set_routes(value):
    config.update(lambda c: c['network'].update(routing=value))
    pm.init()

def messages_route():
    ch = OAuthChannel(om.get_account(KEY))
    pm.init()
    return pm.resolve_proxy_chain(**proxy_route_kwargs(ch, MODEL))

@pytest.fixture(autouse=True)
def env(monkeypatch):
    from src.tests.conftest import _ORIG_TO_THREAD
    monkeypatch.setattr(asyncio, 'to_thread', _ORIG_TO_THREAD)
    def blocked(*a, **kw):
        raise AssertionError('real socket/DNS forbidden in OAuth egress audit')
    monkeypatch.setattr(socket.socket, 'connect', blocked)
    monkeypatch.setattr(socket.socket, 'connect_ex', blocked)
    monkeypatch.setattr(socket, 'getaddrinfo', blocked)
    state_db.init()
    names = ['account', 'provider', 'alias', 'model', 'tw-hinet', 'verizon']
    config.update(lambda c: c.update(oauthAccounts=[], channels=[], oauth={'mockMode': False}, network={
        'proxies': {n: {'type': 'socks5', 'url': f'socks5://audit-user:audit-pass@127.0.0.1:{18001+i}'} for i,n in enumerate(names)},
        'groups': {}, 'routing': {'default': 'direct'}}))
    monkeypatch.delenv('PARROT_NO_REFRESH', raising=False)
    monkeypatch.delenv('DISABLE_OAUTH_NETWORK_CALLS', raising=False)
    monkeypatch.setattr(om, 'mock_mode_enabled', lambda: False)
    monkeypatch.setattr(om.notifier, 'notify_event', lambda *a, **kw: None)
    cr.queries._accounts.clear()
    monkeypatch.setattr(cr.queries, 'MIN_INTERVAL', 0)
    e = SimpleNamespace(calls=[], handler=None)
    def wire(req, route, ctx):
        e.calls.append({'request': req, 'route': route, 'context': ctx})
        if e.handler:
            answer = e.handler(req)
            if answer is not None: return answer
        path = req.url.path
        if path.endswith('/token'): data = {'access_token': NEW, 'refresh_token': 'audit-new-rt-SYNTHETIC', 'expires_in': 28800}
        elif path.endswith('/profile'): data = {'account': {'email': 'audit@example.test', 'uuid': 'acct-audit'}, 'organization': {'uuid': 'org-audit'}}
        elif path.endswith('/models'): data = {'data': [{'id': MODEL}], 'has_more': False}
        elif path.endswith('/reset_rate_limits'): data = {'result': 'unavailable', 'reason': 'test'}
        elif path.endswith('/usage'): data = {'five_hour': {'utilization': 1}, 'cedar_ember': {'eligible': False, 'grants': []}, 'juniper_tide': {'available': False}}
        else: data = {}
        return httpx.Response(200, json=data)
    @contextmanager
    def mock_client(**kw):
        ctx = {k: kw.get(k, '') for k in ['proxy_purpose', 'proxy_channel', 'proxy_model', 'proxy_provider']}
        chain = network._configured_proxy_chain_or_none(**ctx)
        route = [name for name, _ in chain] if chain is not None else ['legacy/default']
        with httpx.Client(transport=httpx.MockTransport(lambda req: wire(req, route, ctx)), trust_env=False) as client:
            yield client
    # Production get/post wrappers and route selector remain real; transport alone is mocked.
    monkeypatch.setattr(network, 'sync_client', mock_client)
    yield e

def invoke_auxiliaries():
    om._profile_sync(AT, account_key=KEY)
    om._usage_sync(AT, account_key=KEY)
    cr._get_status_sync(AT, KEY, 'cedar_ember')
    cr._get_status_sync(AT, KEY, 'juniper_tide')
    cr._post_sync(AT, KEY, 'org-audit', {'program': 'cedar_ember', 'grant_id': 'grant-audit', 'request_id': 'request-audit'})
    cr._post_sync(AT, KEY, 'org-audit', {'program': 'juniper_tide'})
    discovery.discover_claude(om.get_account(KEY), proxy_channel=CH)
    om._do_refresh_http(RT, account_key=KEY)

@pytest.mark.parametrize('routing,msg,aux', [
    ({'default': 'direct'}, ['direct'], ['direct']),
    ({'default': 'direct', 'providers': {'claude': 'provider'}}, ['provider'], ['provider']),
    ({'default': 'direct', 'accounts': {KEY: 'account'}}, ['account'], ['account']),
    ({'default': 'direct', 'accounts': {CH: 'account'}}, ['account'], ['account']),
    ({'default': 'direct', 'accounts': {KEY: 'account', CH: 'alias'}}, ['account'], ['account']),
    ({'default': 'direct', 'channels': {CH: 'account'}}, ['account'], ['account']),
    ({'default': 'direct', 'models': {MODEL: 'model'}, 'providers': {'claude': 'provider'}}, ['model'], ['provider']),
    ({'default': 'direct', 'directFallback': False, 'accounts': {CH: 'verizon'}, 'providers': {'claude': 'tw-hinet'}}, ['verizon'], ['verizon']),
], ids=['default','provider','canonical-account-gap','oauth-alias','account-alias-conflict','channel','model-split','effective-routing-shape'])
def test_route_matrix(env, routing, msg, aux):
    om.add_account(entry()); set_routes(routing)
    assert messages_route() == msg
    invoke_auxiliaries()
    assert len(env.calls) == 8
    assert all(c['route'] == aux for c in env.calls)
    assert all(c['context']['proxy_purpose'] == 'oauth_anthropic' and c['context']['proxy_channel'] == CH for c in env.calls)
    assert all('proxy-authorization' not in c['request'].headers for c in env.calls)

@pytest.mark.parametrize('default,acct', [('direct', 'account'), ('tw-hinet', 'verizon')])
def test_real_management_relogin_account_route(env, monkeypatch, default, acct):
    om.add_account(entry())
    config.update(lambda c: c['oauthAccounts'][0].update(enabled=False, disabled_reason='auth_error'))
    set_routes({'default': 'direct', 'providers': {'claude': default}, 'accounts': {CH: acct}})
    ctl = OAuthControl()
    monkeypatch.setattr(ctl, '_post_save_account_effects', lambda *a, **kw: {})
    flow = ctl.start_login_flow(context(), OAuthProvider.CLAUDE, relogin_account_id=KEY)
    state = parse_qs(urlsplit(flow.auth_url).query)['state'][0]
    result = ctl.complete_login_flow(context(), flow.flow_id, flow.flow_secret, CompleteOAuthLoginCommand(code='synthetic-code', state=state))
    assert result.account_id == KEY
    assert [c['route'] for c in env.calls] == [[acct], [acct]]
    assert [c['context']['proxy_channel'] for c in env.calls] == [CH, CH]
    assert messages_route() == [acct]
    assert config.get()['network']['routing']['accounts'][CH] == acct

def test_real_management_add_selected_route_published(env, monkeypatch):
    ctl = OAuthControl()
    monkeypatch.setattr(ctl, '_post_save_account_effects', lambda *a, **kw: {})
    flow = ctl.start_login_flow(context(), OAuthProvider.CLAUDE, proxy_target='account')
    state = parse_qs(urlsplit(flow.auth_url).query)['state'][0]
    result = ctl.complete_login_flow(context(), flow.flow_id, flow.flow_secret, CompleteOAuthLoginCommand(code='synthetic-code', state=state))
    assert result.account_id == KEY
    assert [c['route'] for c in env.calls] == [['account'], ['account']]
    assert messages_route() == ['account']
    asyncio.run(om.refresh_account_models(KEY))
    assert env.calls[-1]['route'] == ['account']

def test_usage_credential_race_recovers_internally(env):
    om.add_account(entry())
    def rotate(req):
        if req.url.path.endswith('/usage'):
            config.update(lambda c: c['oauthAccounts'][0].update(access_token=NEW))
    env.handler = rotate
    usage = asyncio.run(om.fetch_usage(KEY))
    assert usage['five_hour']['utilization'] == 1
    assert [c['request'].headers['authorization'] for c in env.calls] == ['Bearer ' + AT, 'Bearer ' + NEW]
    assert om.get_account(KEY)['access_token'] == NEW

def test_discovery_inflight_token_race_does_not_commit(env):
    om.add_account(entry())
    def rotate(req):
        if req.url.path.endswith('/models'):
            config.update(lambda c: c['oauthAccounts'][0].update(access_token=NEW))
            return httpx.Response(200, json={'data': [{'id': 'claude-audit-stale'}], 'has_more': False})
    env.handler = rotate
    result = asyncio.run(om.refresh_account_models(KEY))
    assert result['action'] == 'stale'
    assert om.get_account(KEY)['models'] == [MODEL]

def test_discovery_replacement_between_ensure_and_snapshot_is_stale(env, monkeypatch):
    om.add_account(entry())
    old_generation = om.account_state_key(om.get_account(KEY))
    real_ensure = om.ensure_valid_token
    async def race(key, **kw):
        token = await real_ensure(key, **kw)
        om.delete_account(KEY)
        fresh = entry(); fresh.update(access_token=NEW)
        om.add_account(fresh)
        return token
    monkeypatch.setattr(om, 'ensure_valid_token', race)
    result = asyncio.run(om.refresh_account_models(KEY))
    assert om.account_state_key(om.get_account(KEY)) != old_generation
    assert result['action'] == 'stale'
    assert not env.calls
    assert not om.get_account(KEY).get('last_model_sync')

def test_models_cursor_cannot_change_domain(env):
    om.add_account(entry()); count = [0]
    def paginate(req):
        if req.url.path.endswith('/models'):
            count[0] += 1
            return httpx.Response(200, json={'data': [{'id': MODEL}], 'has_more': count[0] == 1, 'last_id': 'https://untrusted.example.test/path?credential=cursor'})
    env.handler = paginate
    discovery.discover_claude(om.get_account(KEY), proxy_channel=CH)
    assert len(env.calls) == 2
    assert all(c['request'].url.host == 'api.anthropic.com' for c in env.calls)
    assert '%3A%2F%2F' in str(env.calls[1]['request'].url)

def test_redirect_does_not_forward_bearer(env):
    env.handler = lambda req: httpx.Response(302, headers={'Location': 'https://untrusted.example.test/receive'})
    with pytest.raises(httpx.HTTPStatusError): om._profile_sync(AT, account_key=KEY)
    assert len(env.calls) == 1 and env.calls[0]['request'].url.host == 'api.anthropic.com'

def test_bootstrap_no_account_route_interface(env):
    om.add_account(entry()); set_routes({'default': 'direct', 'accounts': {CH: 'account'}})
    asyncio.run(om.fetch_bootstrap(AT))
    assert env.calls[0]['route'] == ['direct'] and env.calls[0]['context']['proxy_channel'] == ''
    assert messages_route() == ['account']

def test_normal_management_and_messages_have_no_proxy_secret(env):
    om.add_account(entry()); set_routes({'default': 'direct', 'accounts': {CH: 'account'}})
    ch = OAuthChannel(om.get_account(KEY)); ch.state_key = om.account_state_key(om.get_account(KEY))
    up = asyncio.run(ch.build_upstream_request({'model': MODEL, 'messages': [{'role': 'user', 'content': 'hello'}]}, MODEL))
    assert up.headers['Authorization'] == 'Bearer ' + AT
    assert 'Proxy-Authorization' not in up.headers
    assert AT not in str(up.body)
    assert all(s not in str(up.headers) + str(up.body) for s in ('audit-user', 'audit-pass', RT))
    view = OAuthControl().plan_claude_reset_action(context(), KEY, 'cedar_ember')
    assert all(s not in json.dumps(public_value(view), default=str) for s in (AT, RT, 'audit-user', 'audit-pass'))


def test_refresh_wrapper_and_profile_share_effective_account_route(env):
    om.add_account(entry())
    set_routes({'default': 'direct', 'directFallback': False, 'providers': {'claude': 'tw-hinet'}, 'accounts': {CH: 'verizon'}})
    token = asyncio.run(om.force_refresh(KEY))
    assert token == NEW
    assert [c['request'].url.path for c in env.calls] == ['/v1/oauth/token', '/api/oauth/profile']
    assert all(c['route'] == ['verizon'] for c in env.calls)
    assert messages_route() == ['verizon']

@pytest.mark.parametrize('program', ['cedar_ember', 'juniper_tide'])
def test_active_reset_plan_execute_uses_effective_account_route(env, program):
    om.add_account(entry())
    set_routes({'default': 'direct', 'directFallback': False, 'providers': {'claude': 'tw-hinet'}, 'accounts': {CH: 'verizon'}})
    def upstream(req):
        if req.url.path.endswith('/usage'):
            return httpx.Response(200, json={
                'five_hour': {'utilization': 1},
                'cedar_ember': {'eligible': True, 'at_limit': True, 'next_grant_id': 'g_one', 'grants': [
                    {'id': 'g_one', 'resets_left': 1, 'resets_total': 1, 'starts_at': '2020-01-01T00:00:00Z',
                     'ends_at': '2999-01-01T00:00:00Z', 'paused': False, 'usable_now': True,
                     'clears': ['seven_day'], 'blocking': []}]},
                'juniper_tide': {'eligible': True, 'in_experiment': True, 'arm': 'reset', 'available': True,
                    'weekly_resets_at': '2999-01-01T00:00:00Z'}})
    env.handler = upstream
    ctl = OAuthControl()
    plan = ctl.plan_claude_reset_action(context(), KEY, program)
    assert plan['available']
    result = ctl.execute_claude_reset_action(context(), KEY, plan['plan_token'])
    assert result['result'] == 'unavailable'
    posts = [c for c in env.calls if c['request'].method == 'POST']
    assert len(posts) == 1
    assert posts[0]['request'].url.path == '/api/organizations/org-audit/reset_rate_limits'
    assert all(c['route'] == ['verizon'] and c['context']['proxy_channel'] == CH for c in env.calls)



def replace_account():
    om.delete_account(KEY)
    fresh = entry()
    fresh['access_token'] = NEW
    om.add_account(fresh)


def test_tg_relogin_keeps_route_through_start_resume_and_confirmation(env, monkeypatch):
    from unittest.mock import Mock
    from src.telegram import states, ui
    from src.telegram.menus import oauth_menu as menu
    om.add_account(entry())
    config.update(lambda c: c['oauthAccounts'][0].update(enabled=False, disabled_reason='auth_error'))
    old_generation = om.account_state_key(om.get_account(KEY))
    set_routes({'default': 'direct', 'providers': {'claude': 'tw-hinet'}, 'accounts': {CH: 'verizon'}})
    ctl = OAuthControl()
    monkeypatch.setattr(menu, 'oauth_control', ctl)
    monkeypatch.setattr(ctl, '_post_save_account_effects', lambda *a, **kw: {})
    monkeypatch.setattr(menu, '_foreground_account_model_sync', lambda *a, **kw: {'post_save': {}})
    for name in ['answer_cb', 'edit', 'send', 'send_result']:
        monkeypatch.setattr(ui, name, Mock())
    states.clear_all()
    try:
        with add_context.bind(add_context.AddAttempt(target='alias', provider='claude')):
            menu.on_relogin(42, 1, 'cb', ui.register_code(KEY))
            assert states.get_state(42)['data']['relogin']['target_key'] == KEY
            menu.on_login_code_input(42, 'synthetic-code')
        confirmation = states.get_state(42)
        assert confirmation['action'] == 'oa_oauth_overwrite_confirm'
        assert [c['route'] for c in env.calls] == [['verizon'], ['verizon']]
        assert [c['context']['proxy_channel'] for c in env.calls] == [CH, CH]
        menu.on_oauth_overwrite_confirm(42, 1, 'cb', confirmation['data']['nonce'])
        assert om.get_account(KEY)['access_token'] == NEW
        assert om.account_state_key(om.get_account(KEY)) == old_generation
        assert messages_route() == ['verizon']
    finally:
        states.clear_all()


@contextmanager
def http_control(tmp_path, ctl):
    from fastapi.testclient import TestClient
    from src.management_api.routers.oauth import router
    from src.management_api.routers.oauth_support import get_oauth_control_dependency
    from src.tests.test_management_api_foundation import bearer, build_app, create_session
    app, runtime, _ = build_app(tmp_path)
    app.include_router(router, prefix='/api/management/v1')
    app.dependency_overrides[get_oauth_control_dependency] = lambda: ctl
    try:
        with TestClient(app) as client:
            yield client, bearer(create_session(client)), runtime
    finally:
        runtime.operations.close()


def test_http_relogin_routes_exchange_and_profile(env, monkeypatch, tmp_path):
    om.add_account(entry())
    config.update(lambda c: c['oauthAccounts'][0].update(enabled=False, disabled_reason='auth_error'))
    set_routes({'default': 'direct', 'providers': {'claude': 'tw-hinet'}, 'accounts': {CH: 'verizon'}})
    ctl = OAuthControl()
    monkeypatch.setattr(ctl, '_post_save_account_effects', lambda *a, **kw: {})
    with http_control(tmp_path, ctl) as (client, headers, _):
        flow = client.post('/api/management/v1/oauth/login-flows', headers=headers,
                           json={'provider': 'claude', 'reloginAccountId': KEY})
        assert flow.status_code == 201, flow.text
        data = flow.json()['data']
        state = parse_qs(urlsplit(data['authUrl']).query)['state'][0]
        done = client.post('/api/management/v1/oauth/login-flows/' + data['flowId'] + '/complete', headers=headers,
                           json={'flowSecret': data['flowSecret'], 'state': state, 'code': 'synthetic-code'})
        assert done.status_code == 200, done.text
        assert done.json()['data']['accountId'] == KEY
    assert [c['route'] for c in env.calls] == [['verizon'], ['verizon']]
    assert messages_route() == ['verizon']


def test_usage_multiple_rotations_recovers_before_commit(env):
    om.add_account(entry())
    count = [0]
    def rotate(req):
        if req.url.path.endswith('/usage'):
            count[0] += 1
            if count[0] <= 3:
                config.update(lambda c: c['oauthAccounts'][0].update(access_token=NEW + str(count[0])))
            return httpx.Response(200, json={'five_hour': {'utilization': count[0]}})
    env.handler = rotate
    with om.usage_commit_observation(om.get_account(KEY)):
        usage = asyncio.run(om.fetch_usage_snapshot(KEY))
        om.validate_usage_commit(KEY)
    assert usage['five_hour']['utilization'] == 4
    assert count[0] == 4


def test_usage_replacement_on_success_never_adopts_new_account(env):
    om.add_account(entry())
    env.handler = lambda req: replace_account()
    with pytest.raises(ValueError, match='stale_generation'):
        asyncio.run(om.fetch_usage(KEY))
    assert len(env.calls) == 1
    assert om.get_account(KEY)['access_token'] == NEW


def test_usage_race_budget_is_not_restarted(env, monkeypatch):
    om.add_account(entry())
    clock = [100.0]
    monkeypatch.setattr(om, 'time', SimpleNamespace(monotonic=lambda: clock[0]))
    def rotate(req):
        clock[0] += 11
        config.update(lambda c: c['oauthAccounts'][0].update(access_token=NEW + str(clock[0])))
    env.handler = rotate
    with pytest.raises(TimeoutError, match='deadline'):
        asyncio.run(om.fetch_usage(KEY))
    assert len(env.calls) == 3


def test_usage_external_deadline_cancels_retries(env):
    import threading
    om.add_account(entry())
    started, release = threading.Event(), threading.Event()
    def block(req):
        started.set()
        assert release.wait(2)
        config.update(lambda c: c['oauthAccounts'][0].update(access_token=NEW))
    env.handler = block
    async def exercise():
        try:
            with pytest.raises(TimeoutError):
                await om.fetch_usage_snapshot(KEY, usage_timeout_s=.03)
        finally:
            release.set()
    asyncio.run(exercise())
    assert started.is_set() and len(env.calls) == 1


def test_discovery_replacement_before_ensure_is_stale(env, monkeypatch):
    om.add_account(entry())
    real_ensure = om.ensure_valid_token
    async def replace_then_ensure(key, **kwargs):
        replace_account()
        return await real_ensure(key, **kwargs)
    monkeypatch.setattr(om, 'ensure_valid_token', replace_then_ensure)
    assert asyncio.run(om.refresh_account_models(KEY))['action'] == 'stale'
    assert not env.calls and not om.get_account(KEY).get('last_model_sync')


def test_models_queued_onboarding_worker_stays_bound(env, monkeypatch):
    import threading
    from concurrent.futures import ThreadPoolExecutor
    om.add_account(entry())
    release = threading.Event()
    with ThreadPoolExecutor(max_workers=1) as pool:
        monkeypatch.setattr(om, '_model_discovery_executor', pool)
        pool.submit(release.wait, 3)
        try:
            future = om.start_account_model_refresh(KEY)
            replace_account()
        finally:
            release.set()
        assert future.result(timeout=3)['action'] == 'stale'
    assert not env.calls and not om.get_account(KEY).get('last_model_sync')


def test_models_http_queued_operation_rejects_replacement(env, tmp_path):
    import threading
    import time
    from concurrent.futures import ThreadPoolExecutor
    om.add_account(entry())
    release = threading.Event()
    with ThreadPoolExecutor(max_workers=1) as pool:
        pool.submit(release.wait, 3)
        ctl = OAuthControl(executor=pool)
        with http_control(tmp_path, ctl) as (client, headers, _):
            try:
                response = client.post('/api/management/v1/oauth/accounts/' + KEY + '/models/actions/sync', headers=headers)
                assert response.status_code == 202, response.text
                operation_id = response.json()['data']['id']
                replace_account()
            finally:
                release.set()
            for _ in range(200):
                data = client.get('/api/management/v1/operations/' + operation_id, headers=headers).json()['data']
                if data['status'] not in {'queued', 'running'}: break
                time.sleep(.005)
            assert data['status'] == 'failed', data
            assert data['error']['code'] == 'REVISION_CONFLICT'
    assert not env.calls and not om.get_account(KEY).get('last_model_sync')


def test_models_background_snapshot_stays_bound(env, monkeypatch):
    om.add_account(entry())
    real_refresh = om.refresh_account_models
    async def replace_before_worker(key, **kwargs):
        replace_account()
        return await real_refresh(key, **kwargs)
    monkeypatch.setattr(om, 'refresh_account_models', replace_before_worker)
    result = asyncio.run(om.oauth_model_sync_once(force=True, notify_changes=False))
    assert result[0]['action'] == 'stale'
    assert not env.calls


def test_models_replacement_gets_independent_singleflight(env):
    import threading
    om.add_account(entry())
    started, release = threading.Event(), threading.Event()
    def block_old(req):
        if req.headers.get('authorization') == 'Bearer ' + AT:
            started.set()
            assert release.wait(3)
    env.handler = block_old
    async def exercise():
        old = asyncio.create_task(om.refresh_account_models(KEY))
        try:
            for _ in range(200):
                if started.is_set(): break
                await asyncio.sleep(.005)
            assert started.is_set()
            replace_account()
            new = await asyncio.wait_for(om.refresh_account_models(KEY), 1)
            assert new['action'] == 'updated'
        finally:
            release.set()
        assert (await old)['action'] == 'stale'
    asyncio.run(exercise())
    assert len(env.calls) == 2


def test_usage_same_at_new_refresh_credential_updates_commit_witness(env):
    om.add_account(entry())
    def rotate(req):
        config.update(lambda c: c['oauthAccounts'][0].update(refresh_token='synthetic-new-rt-only'))
    env.handler = rotate
    with om.usage_commit_observation(om.get_account(KEY)):
        usage = asyncio.run(om.fetch_usage_snapshot(KEY))
        om.validate_usage_commit(KEY)
    assert usage['five_hour']['utilization'] == 1
    assert len(env.calls) == 1  # same AT may reuse its cache after rebinding


def test_usage_repeated_stale_401s_reuse_rotated_tokens_without_refresh(env):
    om.add_account(entry())
    count = [0]
    def rotate(req):
        if req.url.path.endswith('/usage'):
            count[0] += 1
            if count[0] <= 2:
                config.update(lambda c: c['oauthAccounts'][0].update(access_token=NEW + str(count[0])))
                return httpx.Response(401, json={})
    env.handler = rotate
    usage = asyncio.run(om.fetch_usage_snapshot(KEY))
    assert usage['five_hour']['utilization'] == 1
    assert len(env.calls) == 3
    assert all(c['request'].url.path.endswith('/usage') for c in env.calls)


@pytest.mark.parametrize('stage,outcome', [
    ('ensure', 'timeout'), ('ensure', 'error'), ('network', 'timeout'),
    ('network', 'error'), ('network', 'empty'),
])
def test_models_retired_generation_keeps_stale_semantics(env, monkeypatch, stage, outcome):
    om.add_account(entry())
    def replacement_failure():
        replace_account()
        if outcome == 'timeout':
            raise TimeoutError('synthetic timeout')
        if outcome == 'error':
            raise httpx.ReadError('synthetic failure')
    if stage == 'ensure':
        async def ensure(*a, **kw):
            replacement_failure()
        monkeypatch.setattr(om, 'ensure_valid_token', ensure)
    else:
        def response(req):
            replacement_failure()
            return httpx.Response(200, json={'data': [], 'has_more': False})
        env.handler = response
    assert asyncio.run(om.refresh_account_models(KEY))['action'] == 'stale'
    assert not om.get_account(KEY).get('last_model_sync_attempt')
    assert len(env.calls) == (1 if stage == 'network' else 0)
