"""Switch commit/cancellation regressions; only synthetic accounts and loopback I/O.

Run through src/tests/isolated_pytest.py. Events select an otherwise valid thread
interleaving; the real domain transactions, persistence and guards remain active.
"""
from __future__ import annotations

import copy
import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event

import pytest

from src import config, oauth_manager as om, state_db
from src.channel import registry
from src.management_control import ManagementError, ManagementErrorCode
from src.management_control.observability.common import telegram_context
from src.management_control.oauth import OAuthControl
from src.management_control.oauth.models import UpdateOAuthAccountCommand
from src.management_control.system.settings import SettingsControl
from src.oauth import antigravity as ag, antigravity_reset as reset
from src.tests.test_antigravity_channel_switch import _ag_account
from src.tests.test_antigravity_reset import CLAIM, LOAD, scene  # noqa: F401


def _close():
    config.update(lambda c: c['antigravityOAuth'].update(enabled=False))


@pytest.fixture
def sandbox():
    before = copy.deepcopy(config.get())
    state_db.init()
    try:
        config.update(lambda c: c.update(oauthAccounts=[], channels=[],
            antigravityOAuth={**c['antigravityOAuth'], 'enabled': True}))
        yield
    finally:
        config.update(lambda c: (c.clear(), c.update(copy.deepcopy(before))))
        registry.rebuild_from_config()


@pytest.mark.parametrize('action', ['add', 'replace', 'enable', 'legacy_enable'])
def test_close_wins_before_account_commit(sandbox, monkeypatch, action):
    ctrl = OAuthControl()
    ctx = telegram_context('tg:42')
    account = dict(_ag_account('race@example.test'), enabled=False)
    if action != 'add':
        om.add_account(account)
        account = copy.deepcopy(om.get_account(om.get_account_key(account)))
    key = om.get_account_key(account)
    before_accounts = copy.deepcopy(config.get()['oauthAccounts'])
    before_order = copy.deepcopy(config.get().get('loadBalancing'))
    reached = Event()
    name = {'add': 'add_account_if_absent', 'replace': 'replace_exact_identity_conditional',
            'enable': 'update_account_conditional', 'legacy_enable': 'set_enabled'}[action]
    original = getattr(ctrl.backend, name)

    def signalled(*args, **kwargs):
        reached.set()
        return original(*args, **kwargs)

    monkeypatch.setattr(ctrl.backend, name, signalled)
    if action == 'add':
        operation = lambda: ctrl.add_account_entry(ctx, account, defer_post_save=True)
    elif action == 'replace':
        operation = lambda: ctrl.replace_account_entry(ctx, key, dict(account, access_token='synthetic-new'),
                                                       expected_account=account, defer_post_save=True)
    elif action == 'enable':
        operation = lambda: ctrl.update_account(ctx, key, UpdateOAuthAccountCommand(enabled=True))
    else:
        operation = lambda: ctrl.set_account_enabled(ctx, key, True)
    with ThreadPoolExecutor(max_workers=1) as pool:
        with config.serialized_updates():
            future = pool.submit(operation)
            assert reached.wait(3), 'worker must pass admission before the switch closes'
            SettingsControl().update_channel_switches(ctx, {'antigravityOAuthEnabled': False})
        with pytest.raises(ManagementError) as caught:
            future.result(timeout=5)
    assert caught.value.code is ManagementErrorCode.INVALID_OPERATION_STATE
    assert config.get()['oauthAccounts'] == before_accounts
    assert config.get().get('loadBalancing') == before_order
    disk = json.loads(Path(config.CONFIG_PATH).read_text())
    assert disk['antigravityOAuth']['enabled'] is False
    assert disk['oauthAccounts'] == before_accounts


def test_off_preserves_local_management_and_other_providers(sandbox):
    account = _ag_account()
    om.add_account(account)
    key = om.get_account_key(account)
    ctrl = OAuthControl()
    ctx = telegram_context('tg:42')
    _close()
    # Editing an already-enabled account locally must not implicitly enable it,
    # nor be rejected merely because the channel itself is unavailable.
    ctrl.update_account(ctx, key, UpdateOAuthAccountCommand(display_name='local rename', max_concurrent=3))
    ctrl.clear_affinity(ctx, key)
    ctrl.clear_errors(ctx, key)
    assert om.get_account(key)['enabled'] is True
    ctrl.set_account_enabled(ctx, key, False)
    assert om.get_account(key)['maxConcurrent'] == 3
    assert om.get_account(key)['enabled'] is False
    assert ctrl.get_account(ctx, key).account.available is False
    other = dict(_ag_account('other@example.test'), provider='claude', type='claude')
    assert ctrl.add_account_entry(ctx, other, defer_post_save=True)['status'] == 'added'


def test_on_allows_add_replace_and_enable(sandbox):
    ctrl = OAuthControl()
    ctx = telegram_context('tg:42')
    account = dict(_ag_account(), enabled=False)
    assert ctrl.add_account_entry(ctx, account, defer_post_save=True)['status'] == 'added'
    key = om.get_account_key(account)
    current = copy.deepcopy(om.get_account(key))
    assert ctrl.replace_account_entry(ctx, key, dict(current, access_token='synthetic-new'),
        expected_account=current, defer_post_save=True)['status'] == 'replaced'
    ctrl.update_account(ctx, key, UpdateOAuthAccountCommand(enabled=True))
    assert om.get_account(key)['enabled'] is True
    assert om.get_account(key)['access_token'] == 'synthetic-new'


@pytest.mark.parametrize('disabled', [False, True])
def test_unconditional_replace_preserves_domain_signature(sandbox, monkeypatch, disabled):
    """Legacy/TG replacement keeps two positional args and still maps cancellation."""
    ctrl = OAuthControl()
    account = _ag_account()
    key = om.get_account_key(account)
    called = []
    result = {'status': 'identity_conflict'}

    def replace(target, entry):
        called.append((target, entry))
        if disabled:
            raise ag.AntigravityOAuthDisabledError(ag.ANTIGRAVITY_DISABLED_MESSAGE)
        return result

    monkeypatch.setattr(om, 'replace_exact_identity', replace)
    if disabled:
        with pytest.raises(ManagementError) as caught:
            ctrl.replace_account_entry(telegram_context('tg:42'), key, account, defer_post_save=True)
        assert caught.value.code is ManagementErrorCode.INVALID_OPERATION_STATE
    else:
        assert ctrl.replace_account_entry(telegram_context('tg:42'), key, account,
                                          defer_post_save=True) is result
    assert called == [(key, account)]


def test_close_between_usage_rpcs_preserves_snapshot(scene):
    assert scene.refresh()['queryStatus'] == 'success'
    before = copy.deepcopy(state_db.quota_antigravity_summary(scene.key))
    scene.calls.clear()

    def load_and_close():
        _close()
        return 200, {'cloudaicompanionProject': scene.project}, {}

    scene.hooks[LOAD] = load_and_close
    response = scene.post('/actions/refresh-status')
    assert response.status_code == 400, response.text
    assert response.json()['error']['code'] == 'INVALID_OPERATION_STATE'
    assert scene.paths() == [LOAD]
    assert state_db.quota_antigravity_summary(scene.key) == before
    assert scene.get()['queryStatus'] == 'success'


@pytest.mark.parametrize('phase', ['token', 'summary'])
@pytest.mark.asyncio
async def test_manager_switch_cancellation_preserves_snapshot(scene, monkeypatch, phase):
    assert scene.refresh()['queryStatus'] == 'success'
    before = copy.deepcopy(state_db.quota_antigravity_summary(scene.key))
    scene.calls.clear()
    if phase == 'token':
        async def cancel_token(*args, **kwargs):
            _close()
            ag.require_oauth_enabled()
        monkeypatch.setattr(om, 'ensure_valid_token', cancel_token)
    else:
        def load_and_close():
            _close()
            return 200, {'cloudaicompanionProject': scene.project}, {}
        scene.hooks[LOAD] = load_and_close
    with pytest.raises(ag.AntigravityOAuthDisabledError):
        await om.fetch_usage(scene.key)
    assert scene.paths() == ([] if phase == 'token' else [LOAD])
    assert state_db.quota_antigravity_summary(scene.key) == before


def test_close_before_claim_is_rejected_and_can_replan(scene, monkeypatch):
    plan = scene.plan()
    assert plan['available'] is True
    original = reset._save

    def close_after_durable_intent(key, journal, previous):
        original(key, journal, previous)
        if journal['actions'][-1]['status'] == 'pending':
            _close()

    scene.calls.clear()
    with monkeypatch.context() as patch:
        patch.setattr(reset, '_save', close_after_durable_intent)
        response = scene.execute(plan)
    assert response.status_code == 200, response.text
    result = response.json()['data']
    assert CLAIM not in scene.paths()
    assert result['status'] == 'rejected'
    assert result['reason'] is None  # not a fabricated upstream network failure
    assert result['finishedAt'] is not None
    assert result['quotaUpdate'] == result['catalogUpdate'] == result['recovery'] == 'notAttempted'
    assert scene.get()['actions'][0]['status'] == 'rejected'
    config.update(lambda c: c['antigravityOAuth'].update(enabled=True))
    again = scene.plan()
    assert again['available'] is True
    assert scene.execute(again).json()['data']['status'] == 'succeeded'
    assert scene.paths().count(CLAIM) == 1


def test_close_after_claim_dispatch_does_not_authorize_replay(scene):
    plan = scene.plan()

    def lose_reply_and_close():
        _close()
        return None, {}, {}

    scene.hooks[CLAIM] = lose_reply_and_close
    scene.calls.clear()
    response = scene.execute(plan)
    assert response.status_code == 200, response.text
    assert scene.paths().count(CLAIM) == 1
    assert response.json()['data']['status'] == 'uncertain'
    config.update(lambda c: c['antigravityOAuth'].update(enabled=True))
    assert scene.plan()['available'] is False
