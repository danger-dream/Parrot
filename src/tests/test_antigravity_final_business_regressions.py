"""Isolated regressions for AG validation, endpoint witnesses and history replay."""
from __future__ import annotations

import asyncio
import copy
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
import json
import threading
import time

import httpx
import pytest

from src import config, cooldown, image_catalog, oauth_manager as om, state_db, upstream
from src.antigravity import DispatchGuardError, quota, request_context as ctx, images, opaque_replay
from src.channel import registry
from src.channel.antigravity_oauth_channel import AntigravityOAuthChannel
from src.oauth import antigravity as ag, quota_recovery, quota_reset_timer
from src.oauth.antigravity_summary_cache import QuotaTarget
from src.openai import images_openai_compat as compat
from src.tests.conftest import _ORIG_TO_THREAD
from src.tests.test_antigravity_oauth import _import_modules, _setup, _add_ag_account
from src.tests.test_antigravity_request_context import MODEL, channel, attempt
from src.tests.test_antigravity_history_chain import complete, labels
from src.tests.test_antigravity_account_switch_ids import configure, identifiers
from src.tests.test_antigravity_reset import scene, LOAD, CLAIM, SUMMARY
from src.tests.test_cc331_runtime_fixes import setup_runtime
from src.tests.test_images_unified import ref, b64
import server




CHALLENGE = {"error": {"code": 403, "status": "PERMISSION_DENIED", "message": "account review",
  "details": [{"@type": "type.googleapis.com/google.rpc.ErrorInfo", "reason": "VALIDATION_REQUIRED"}]}}

HEADERS = {"authorization": "Bearer audit-internal-key"}


@pytest.fixture(autouse=True)
def clean():
    state_db.init()
    ctx.clear_for_tests()
    cooldown.clear_all()
    om._DUE_QUOTA_REFRESH_AT.clear()
    quota_reset_timer._timers.clear()
    yield
    ctx.clear_for_tests()
    cooldown.clear_all()


def live_ag():
    _setup(_import_modules())
    def mutate(cfg):
        cfg['oauth']['mockMode'] = False
        cfg['antigravityOAuth']['tlsFingerprint'] = {'enabled': False, 'profile': 'chrome131'}
        cfg['quotaMonitor']['enabled'] = False
    config.update(mutate)


def patch_account(key, **updates):
    config.update(lambda cfg: next(a for a in cfg['oauthAccounts'] if om.get_account_key(a) == key).update(updates))


def freeze(key, model=MODEL):
    sk = om.account_state_key(om.get_account(key))
    quota.apply_request_429(sk, model, CHALLENGE, account_key=key, expected_state_key=sk, http_status=403)
    assert quota.is_account_validation_blocked(key)


def future(seconds=3600):
    return (datetime.now(timezone.utc)+timedelta(seconds=seconds)).isoformat()


def http_reply(url, payload, status=200):
    return httpx.Response(status, json=payload, request=httpx.Request('POST', url))


def capture_wire(monkeypatch, *, catalog=None, challenge_at=''):
    calls = []
    def dispatch(url, **kwargs):
        trace = kwargs.get('extensions', {}).get('trace')
        if trace:
            trace('http11.send_request_headers.started', {})
        rpc = url.rsplit(':',1)[-1]
        calls.append((rpc, url, kwargs.get('proxy_channel', '')))
        if rpc == challenge_at:
            return http_reply(url, CHALLENGE, 403)
        if rpc == 'loadCodeAssist':
            return http_reply(url, {'cloudaicompanionProject':'proj-state', 'paidTier':{'availableCredits':[
                {'creditType':ag.CREDIT_TYPE,'creditAmount':'10','minimumCreditAmountForUsage':'1'}]}})
        if rpc == 'retrieveUserQuotaSummary':
            return http_reply(url, {'groups':[]})
        if rpc == 'fetchAvailableModels':
            return http_reply(url, {'models': catalog if catalog is not None else {MODEL:{'model':'MODEL_PLACEHOLDER_M437'}}})
        if url == ag.token_url():
            return http_reply(url, {'access_token':'rotated-synthetic-token','expires_in':3600})
        pytest.fail(f'unexpected mock endpoint: {url}')
    monkeypatch.setattr(ag.network, 'post_sync', dispatch)
    return calls


def candidate_response(text='answer'):
    return {'response':{'candidates':[{'content':{'role':'model','parts':[{'text':text}]},'finishReason':'STOP'}],
                        'usageMetadata':{'promptTokenCount':2,'candidatesTokenCount':3,'totalTokenCount':5}}}


@pytest.mark.parametrize('configured_prod, explicit', [(None, False), ('https://legacy-slot-override.invalid', False),
                                                       ('https://legacy-slot-override.invalid', True)])
async def test_legacy_prod_literal_uses_daily_on_wire(monkeypatch, configured_prod, explicit):
    live_ag()
    if configured_prod:
        config.update(lambda cfg: cfg['antigravityOAuth'].update(apiBaseUrl=configured_prod))
    key = _add_ag_account(om, base_url='https://cloudcode-pa.googleapis.com', models=[MODEL])
    explicit_base = ag.API_ENDPOINT if explicit else None
    patch_account(key, request_base_url=explicit_base)
    account = om.get_account(key)
    assert account['request_base_url'] == explicit_base
    expected = explicit_base or ag.DAILY_API_ENDPOINT
    assert ag.effective_request_base_url(account) == expected
    assert ag.load_code_assist_url(account).startswith(expected+'/')
    assert ag.retrieve_user_quota_summary_url(account).startswith(expected+'/')
    witness = QuotaTarget.from_account(account)
    assert witness.base_url == expected and witness.load_url.startswith(expected+'/')
    calls = capture_wire(monkeypatch)
    await om.fetch_usage_snapshot(key)
    assert (await om.refresh_account_models(key))['action'] == 'updated'
    assert [x[0] for x in calls] == ['loadCodeAssist','retrieveUserQuotaSummary','fetchAvailableModels']
    assert all(x[1].startswith(expected+'/') for x in calls)
    assert (await AntigravityOAuthChannel(om.get_account(key)).build_upstream_request({'model':MODEL, 'input':'hi'},MODEL)).url.startswith(expected+'/')


async def test_real_model_sync_is_not_quota_silent_but_skips_frozen(monkeypatch):
    from src import model_pricing
    async def no_external_metadata(): return {}
    monkeypatch.setattr(model_pricing, "refresh_metadata_after_model_sync", no_external_metadata)
    live_ag()
    healthy = _add_ag_account(om, email='healthy@example.test')
    frozen = _add_ag_account(om, email='frozen@example.test')
    freeze(frozen)
    calls = capture_wire(monkeypatch)
    out = {r['account_key']:r['action'] for r in await om.oauth_model_sync_once()}
    assert out == {healthy:'updated',frozen:'skipped:validation_required'}
    second = await om.oauth_model_sync_once()
    assert [r['action'] for r in second] == ['skipped:validation_required']
    assert [x[0] for x in calls] == ['fetchAvailableModels']
    assert all(x[2] == 'oauth:'+healthy for x in calls)


async def test_empty_catalog_keeps_pause_but_skips_recovery_io(monkeypatch):
    live_ag()
    config.update(lambda cfg: cfg['quotaMonitor'].update(enabled=True,intervalSeconds=60))
    old = 'gemini-4-removed'
    key = _add_ag_account(om, email='removed@example.test', models=[old])
    sk = om.account_state_key(om.get_account(key))
    cooldown.record_quota_pause(sk, old, json.dumps({'error': {'code':quota.CATALOG_PAUSE,'baseUrl':ag.DAILY_API_ENDPOINT}}),
                                cooldown_until=state_db.now_ms()+3600_000)
    calls = capture_wire(monkeypatch, catalog={})
    result = await om.refresh_account_models(key)
    acc = om.get_account(key)
    assert result['action'] == 'updated' and result['models'] == 0
    assert not acc['models'] and acc['account_model_catalog']['antigravityCatalogComplete']
    assert not ag.model_at_generation_endpoint(acc, old)
    assert om._quota_pause_scope(key, acc) == (False, False)
    await om.quota_monitor_once(scheduled=True)
    assert [x[0] for x in calls] == ['fetchAvailableModels']
    assert cooldown.get_exact_state(sk, old) is not None


@pytest.mark.parametrize('path', ['text','image-http','image-ls'])
async def test_business_token_lock_rechecks_validation(path, monkeypatch):
    monkeypatch.delenv("PARROT_NO_REFRESH", raising=False)
    live_ag()
    key = _add_ag_account(om, email='queue@example.test', expired=future(-100), models=[MODEL])
    registry.rebuild_from_config()
    ch = registry.get_channel('oauth:'+key)
    assert isinstance(ch, AntigravityOAuthChannel)
    if path == 'image-ls':
        ch.tls_fingerprint = ag.DEFAULT_TLS_PROFILE
    calls = capture_wire(monkeypatch)
    monkeypatch.setattr(asyncio, 'to_thread', _ORIG_TO_THREAD)  # preserve actual worker/lock semantics
    sk = om.account_state_key(om.get_account(key))
    lock = om._get_refresh_lock(sk)
    entered = threading.Event()
    original_lock = om._get_refresh_lock
    class Waiter:
        def __enter__(self):
            entered.set()
            return lock.__enter__()
        def __exit__(self, *args):
            return lock.__exit__(*args)
    monkeypatch.setattr(om, '_get_refresh_lock', lambda n: Waiter() if n == sk else original_lock(n))
    if path == 'text':
        job = ch.build_upstream_request({'model':MODEL, 'input':'hi'}, MODEL)
    else:
        source = next(s for s in image_catalog.sources() if s.key == ch.key)
        parsed = compat._ParsedRequest(model=source.model, prompt='test')
        job = images.request(source, parsed, prompt='test', n=1, action='generate', cfg={})
    lock.acquire()
    task = asyncio.create_task(job)
    try:
        assert await asyncio.to_thread(entered.wait, 3), 'foreground did not reach token lock'
        assert not calls
        freeze(key)
    finally:
        lock.release()
    with pytest.raises(DispatchGuardError) as e:
        await asyncio.wait_for(task, timeout=5)
    assert e.value.code == 'antigravity_validation_required'
    assert not calls
    assert om.get_account(key)['access_token'] != 'rotated-synthetic-token'
    # Management diagnostics remain explicit exceptions.
    assert await om.force_refresh(key) == 'rotated-synthetic-token'
    assert [x[1] for x in calls] == [ag.token_url()]


@pytest.mark.parametrize('rpc', ['fetchAvailableModels','retrieveUserQuotaSummary'])
async def test_control_plane_challenge_freezes_before_recovery(monkeypatch, rpc):
    live_ag()
    config.update(lambda cfg: cfg['quotaMonitor'].update(enabled=True))
    key = _add_ag_account(om, email='challenge@example.test', models=[MODEL])
    if rpc == 'retrieveUserQuotaSummary':
        om.set_disabled_by_quota(key, None, observation={'source':'antigravity_account_quota','reason':'INSUFFICIENT_G1_CREDITS_BALANCE'})
    calls = capture_wire(monkeypatch, challenge_at=rpc)
    if rpc == 'fetchAvailableModels':
        result = (await om.oauth_model_sync_once())[0]
        assert result['action'] == 'skipped:validation_required'
        patch_account(key, last_model_sync_attempt=future(-1000))
        assert (await om.oauth_model_sync_once())[0]['action'] == 'skipped:validation_required'
        assert [x[0] for x in calls] == [rpc]
    else:
        result = await om.quota_monitor_once(scheduled=True)
        assert result['challenge@example.test'] == 'skipped:validation_required'
        assert not om.get_account(key)['enabled']
        assert state_db.quota_antigravity_summary(key)['error'] == 'validationRequired'
        # An explicit read still reaches upstream, but must not undo the freeze.
        usage = await om.fetch_usage_snapshot(key)
        assert usage['antigravity']['available'] is True
        assert om.evaluate_and_toggle_by_usage(key, usage)['action'] == 'skipped:validation_required'
    assert quota.is_account_validation_blocked(key)


def test_frozen_claim_plan_and_execution_never_send(scene):
    plan = scene.plan()
    freeze(scene.key)
    assert scene.get()['snapshot']['bankedResets'][0]['blockedReason'] == 'accountPaused'
    assert scene.plan()['reason'] == 'accountPaused'
    denied = scene.execute(plan)
    assert denied.status_code == 400 and denied.json()['error']['code'] == 'INVALID_OPERATION_STATE'
    assert scene.paths() == [LOAD, SUMMARY]
    # Explicit diagnostic read is still available; it does not unfreeze.
    assert scene.refresh()['queryStatus'] == 'success'
    assert scene.paths() == [LOAD, SUMMARY, LOAD, SUMMARY]
    assert quota.is_account_validation_blocked(scene.key)


@pytest.mark.parametrize('stream', [False, True])
async def test_namespace_history_replay_matches_wire_name(m, monkeypatch, stream):
    ch = await channel(m, monkeypatch)
    body = {'model':MODEL, '_api_key_name':'tenant','stream':stream,'store':False,
            'input':'read a file','tools':[{'type':'namespace','name':'fs','tools':[{'type':'function','name':'read','parameters':{'type':'object'}}]}]}
    one = await ch.build_upstream_request(body, MODEL)
    output = await complete(ch, one, [{'functionCall':{'id':'file-call','name':'fs__read','args':{'file':'example'}}}], stream=stream)
    call = output['output'][0]
    assert call['name'] == 'read' and call['namespace'] == 'fs'
    two = await ch.build_upstream_request({**body,'input':[{'role':'user','content':body['input']},call,
                          {'type':'function_call_output','call_id':call['call_id'],'output':'file result'}]}, MODEL)
    reader = two.translator_ctx['antigravity_stream'].identity_request_body
    assert reader['input'][1]['name'] == 'fs__read'
    assert labels(one)['cascade_id'] == labels(two)['cascade_id']


@pytest.mark.parametrize('stream', [False, True])
async def test_anthropic_semantic_tool_args_keep_history(m, monkeypatch, stream):
    ch = await channel(m, monkeypatch)
    user = {'role':'user','content':'run local fixture'}
    base = {'model':MODEL,'_api_key_name':'tenant','stream':stream,'max_tokens':100,'messages':[user]}
    one = await ch.build_upstream_request(base, MODEL, ingress_protocol='anthropic')
    output = await complete(ch, one, [{'functionCall':{'id':'arg-call','name':'local','args':{'z':1,'a':2}}}], stream=stream)
    call = output['output'][0]
    two = await ch.build_upstream_request({**base,'messages':[user,{'role':'assistant','content':[
                 {'type':'tool_use','id':call['call_id'],'name':call['name'],'input':json.loads(call['arguments'])}]},
                 {'role':'user','content':[{'type':'tool_result','tool_use_id':call['call_id'],'content':'done'}]}]}, MODEL, ingress_protocol='anthropic')
    reader = two.translator_ctx['antigravity_stream'].identity_request_body
    assert json.loads(reader['input'][1]['arguments']) == json.loads(call['arguments'])
    assert reader['input'][1]['arguments'] != call['arguments']
    assert labels(one)['cascade_id'] == labels(two)['cascade_id']


def test_each_completed_branch_can_continue_same_cascade():
    base = {'input':'first'}
    first = attempt(anchor='')
    reply = {'role':'assistant','content':'answer'}
    ctx.complete_response(first, {'status':'completed','output':[reply]}, request_body=base)
    a = {'input':[{'role':'user','content':'first'},reply,{'role':'user','content':'branch a'}]}
    b = {'input':[{'role':'user','content':'first'},reply,{'role':'user','content':'branch b'}]}
    one = attempt(anchor='',chain_query=ctx.history_chain_query(a))
    two = attempt(anchor='',chain_query=ctx.history_chain_query(b))
    assert first.cascade == one.cascade == two.cascade and (one.round,two.round)==(1,2)
    answers = [{'role':'assistant','content':'answer a'},{'role':'assistant','content':'answer b'}]
    ctx.complete_response(one, {'status':'completed','output':[answers[0]]},request_body=a)
    ctx.complete_response(two, {'status':'completed','output':[answers[1]]},request_body=b)
    tails = [attempt(anchor='',chain_query=ctx.history_chain_query({'input':s['input']+[r,{'role':'user','content':'next'}]}))
             for s,r in zip([a,b],answers)]
    assert tails[0].cascade == one.cascade and tails[1].cascade == two.cascade


@pytest.mark.parametrize('previous',[False,True],ids=['raw-full-history','previous-response-id'])
async def test_account_switch_strips_opaque_signatures_and_remaps_pairs(monkeypatch, previous):
    configure()
    seen = []
    SIG='opaque-signed-thought-from-upstream-a'
    TOOL_SIG='opaque-signed-tool-from-upstream-a'
    def dispatch(req):
        wire = json.loads(req.content)
        account = req.headers['authorization']
        seen.append((account,wire))
        parts = ([{'text':'redacted local summary','thought':True,'thoughtSignature':SIG},
                 {'functionCall':{'id':'native-call-a','name':'look','args':{}},'thoughtSignature':TOOL_SIG}]
                 if account.endswith('fake-a') else [{'text':'complete'}])
        return httpx.Response(200,json={'response':{'candidates':[{'content':{'role':'model','parts':parts},'finishReason':'STOP'}]}})
    base = {'model':MODEL,'stream':False,'store':previous,'include':['reasoning.encrypted_content'],'tools':[{'type':'function','name':'look','parameters':{'type':'object'}}]}
    first = {'role':'user','content':'read a mock fixture'}
    async with httpx.AsyncClient(transport=httpx.MockTransport(dispatch)) as mock:
        upstream.set_client(mock)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app),base_url='http://test') as local:
            r = await local.post('/v1/responses',headers=HEADERS,json={**base,'input':[first]})
            assert r.status_code==200,r.text
            output = r.json()['output']
            call = next(i for i in output if i['type']=='function_call')
            fco = {'type':'function_call_output','call_id':call['call_id'],'output':'mock result'}
            if previous:
                assert r.json()['store'] is True
                follow = {'previous_response_id':r.json()['id'],'input':[fco]}
            else:
                follow = {'input':[first,*output,fco]}
            # First repeat on A: preserve the raw wire pair and signature.
            same = await local.post('/v1/responses', headers=HEADERS, json={**base, **follow})
            assert same.status_code == 200, same.text
            if previous:
                opaque_replay.clear_for_tests()  # Exercise durable Store provenance.
            om.set_enabled('antigravity:a@example.test:project-a',False,'user')
            registry.rebuild_from_config()
            for _ in range(2):
                r2 = await local.post('/v1/responses', headers=HEADERS, json={**base, **follow})
                assert r2.status_code == 200, r2.text
    assert [account for account, _ in seen] == ['Bearer fake-a'] * 2 + ['Bearer fake-b'] * 2
    assert identifiers(seen[0][1]) != identifiers(seen[2][1])
    a_parts, *bs = [[p for obj in wire['request']['contents'] for p in obj['parts']] for _, wire in seen[1:]]
    assert TOOL_SIG in {p.get('thoughtSignature') for p in a_parts}
    if previous:
        assert SIG in {p.get('thoughtSignature') for p in a_parts}
    assert next(p['functionCall']['id'] for p in a_parts if 'functionCall' in p) == 'native-call-a'
    local_ids = []
    for parts in bs:
        assert {SIG, TOOL_SIG}.isdisjoint(p.get('thoughtSignature') for p in parts)
        call = next(p for p in parts if 'functionCall' in p)
        result = next(p for p in parts if 'functionResponse' in p)
        assert call['thoughtSignature'] == 'skip_thought_signature_validator'
        assert call['functionCall']['id'] == result['functionResponse']['id'] != 'native-call-a'
        local_ids.append(call['functionCall']['id'])
    assert local_ids[0] == local_ids[1]


@pytest.mark.parametrize('rule',['none','retry-then-next'])
async def test_validation_rejection_precedes_error_rules(rule):
    from src.error_rule_catalog import cond, group, retry
    configure()
    if rule != 'none':
        config.update(lambda cfg: cfg.update(errorRules={'enabled': True,'rules':[{
          'id':'temporary-retry','name':'temporary retry','category':'upstream_busy',
          'when':group('all',cond('status','in',values=['403'])), 'steps':[retry(0,1)], 'final':'next'}]}))
    seen=[]
    def dispatch(req):
        account=req.headers['authorization']
        seen.append(account)
        if account.endswith('fake-a'):
            return httpx.Response(403,json=CHALLENGE)
        return httpx.Response(200,json=candidate_response())
    async with httpx.AsyncClient(transport=httpx.MockTransport(dispatch)) as mock:
        upstream.set_client(mock)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app),base_url='http://test') as local:
            r=await local.post('/v1/responses',headers=HEADERS,json={'model':MODEL,'input':'verify','store':False})
            assert r.status_code==200,r.text
    assert seen == ['Bearer fake-a', 'Bearer fake-b']
    assert quota.is_account_validation_blocked('antigravity:a@example.test:project-a')


async def test_postcommit_validation_freezes_without_stream_replay():
    configure()
    calls=[]
    def sse(payload): return ('data: '+json.dumps(payload)+'\n\n').encode()
    class Stream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield sse({'response':{'candidates':[{'content':{'role':'model','parts':[{'text':'visible prefix'}]}}]}})
            await asyncio.sleep(0)
            yield sse({'response':CHALLENGE})
    def dispatch(req):
        calls.append(req.headers['authorization'])
        if len(calls)==1:
            return httpx.Response(200,headers={'content-type':'text/event-stream'},stream=Stream())
        return httpx.Response(200,json=candidate_response())
    async with httpx.AsyncClient(transport=httpx.MockTransport(dispatch)) as mock:
        upstream.set_client(mock)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app),base_url='http://test') as local:
            r=await local.post('/v1/responses',headers=HEADERS,json={'model':MODEL,'input':'stream fixture','stream':True,'store':False})
            assert r.status_code==200 and 'visible prefix' in r.text and 'VALIDATION_REQUIRED' in r.text,r.text
            assert calls == ['Bearer fake-a']
            assert quota.is_account_validation_blocked('antigravity:a@example.test:project-a')
            r=await local.post('/v1/responses',headers=HEADERS,json={'model':MODEL,'input':'next unrelated','store':False})
            assert r.status_code==200,r.text
    assert calls == ['Bearer fake-a', 'Bearer fake-b']


async def test_late_401_cannot_refresh_frozen_account(monkeypatch):
    configure()
    monkeypatch.delenv('PARROT_NO_REFRESH',raising=False)
    config.update(lambda c: c['oauth'].update(mockMode=False))
    calls=capture_wire(monkeypatch)
    seen=[]
    def dispatch(req):
        account=req.headers['authorization']
        seen.append(account)
        if account.endswith('fake-a'):
            freeze('antigravity:a@example.test:project-a')
            return httpx.Response(401,json={'error':{'status':'UNAUTHENTICATED','code':401}})
        return httpx.Response(200,json=candidate_response())
    async with httpx.AsyncClient(transport=httpx.MockTransport(dispatch)) as mock:
        upstream.set_client(mock)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app),base_url='http://test') as local:
            r=await local.post('/v1/responses',headers=HEADERS,json={'model':MODEL,'input':'401 fixture','store':False})
            assert r.status_code==200,r.text
    assert not calls
    assert seen==['Bearer fake-a','Bearer fake-b']


@pytest.mark.parametrize('case', ['http403', 'wrapped-http403', 'envelope403', 'local-freeze'])
async def test_images_lifecycle_validation_as_candidate(case,monkeypatch):
    configure()
    a='antigravity:a@example.test:project-a'
    b='antigravity:b@example.test:project-b'
    imodel='gemini-3.1-flash-image'
    def change(cfg):
        cfg['images']['enabled']=True
        cfg['apiKeys']['audit']['allowImages']=True
    config.update(change)
    registry.rebuild_from_config()
    calls=[]
    @asynccontextmanager
    async def client(**kwargs):
        account=kwargs['proxy_channel'].removeprefix('oauth:')
        if account==a and case=='local-freeze':
            freeze(a,imodel)
        def dispatch(req):
            calls.append(account)
            if account==a and case=='http403':
                return httpx.Response(403,json=CHALLENGE)
            if account == a and case == 'wrapped-http403':
                return httpx.Response(403, json={'response': CHALLENGE})
            if account==a and case=='envelope403':
                return httpx.Response(200,json={'response':CHALLENGE})
            assert account==b
            return httpx.Response(200,json={'response':{'candidates':[{'content':{'parts':[{'inlineData':{'mimeType':'image/png','data':b64()}}]}}]}})
        async with httpx.AsyncClient(transport=httpx.MockTransport(dispatch)) as mock:
            yield mock
    monkeypatch.setattr(images.network,'async_client',client)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app),base_url='http://test') as local:
        r=await local.post('/v1/images/generations',headers=HEADERS,json={'model':imodel,'prompt':'image fixture'})
    if case in {'http403', 'wrapped-http403'}:
        assert r.status_code==200 and calls==[a,b],r.text
        assert quota.is_account_validation_blocked(a)
    elif case=='envelope403':
        assert r.status_code==502 and r.json()['error']['code']=='VALIDATION_REQUIRED' and calls==[a],r.text
        assert quota.is_account_validation_blocked(a)
    else:
        assert r.status_code == 200 and calls == [b], r.text
        assert r.json()['parrot']['upstream_calls'] == 1
        assert quota.is_account_validation_blocked(a)


async def test_image_route_change_rejects_old_endpoint(monkeypatch):
    configure()
    key = 'antigravity:a@example.test:project-a'
    new_base = 'https://new-route.invalid'
    source = next(s for s in image_catalog.sources() if s.key == 'oauth:'+key)
    parsed = compat._ParsedRequest(model=source.model, prompt='test')
    seen = []
    @asynccontextmanager
    async def client(**kwargs):
        # Simulate a config update while the async proxy client is being acquired.
        patch_account(key, request_base_url=new_base)
        assert ag.effective_request_base_url(om.get_account(key)) == new_base
        def dispatch(req):
            seen.append(str(req.url))
            return httpx.Response(200,json={'response':{'candidates':[{'content':{'parts':[
                {'inlineData':{'mimeType':'image/png','data':b64()}}]}}]}})
        async with httpx.AsyncClient(transport=httpx.MockTransport(dispatch)) as transport:
            yield transport
    monkeypatch.setattr(images.network, 'async_client', client)
    with pytest.raises(DispatchGuardError, match='endpoint changed'):
        await images.request(source, parsed, prompt=parsed.prompt, n=1, action='generate', cfg={})
    assert not seen


async def test_hot_config_cannot_split_one_quota_target(monkeypatch):
    live_ag()
    key = _add_ag_account(om, base_url=ag.API_ENDPOINT, models=[MODEL])
    patch_account(key, request_base_url=None)
    start = ag.effective_request_base_url(om.get_account(key))
    end = 'https://new-route.invalid'
    wire = capture_wire(monkeypatch)
    original = ag.load_code_assist_url
    blocked, ready = threading.Event(), threading.Event()
    target_builds = 0
    def load_url(account=None, **kwargs):
        nonlocal target_builds
        target_builds += 1
        if target_builds == 2:  # First uses a before-token failure witness; second binds the actual wire.
            blocked.set()
            assert ready.wait(3)
        return original(account, **kwargs)
    monkeypatch.setattr(ag, 'load_code_assist_url', load_url)
    monkeypatch.setattr(asyncio, 'to_thread', _ORIG_TO_THREAD)
    task = asyncio.create_task(asyncio.to_thread(lambda: asyncio.run(om.fetch_usage_snapshot(key))))
    try:
        assert await asyncio.to_thread(blocked.wait, 3)
        assert not wire
        config.update(lambda cfg: cfg['antigravityOAuth'].update(dailyApiBaseUrl=end))
    finally:
        ready.set()
    await asyncio.wait_for(task,timeout=5)
    assert [call[1] for call in wire] == [start+'/v1internal:loadCodeAssist', start+'/v1internal:retrieveUserQuotaSummary']


@pytest.mark.parametrize('stream',[False,True])
async def test_chat_mixed_text_and_function_replays_visible_history(stream):
    configure()
    om.set_enabled('antigravity:b@example.test:project-b',False,'user')
    registry.rebuild_from_config()
    seen=[]
    def dispatch(req):
        seen.append(json.loads(req.content))
        parts=([{'text':'before '}, {'functionCall':{'id':'chat-native','name':'look','args':{'q':1}}},
                {'text':'after'}] if len(seen)==1 else [{'text':'next'}])
        reply={'response':{'candidates':[{'content':{'role':'model','parts':parts},'finishReason':'STOP'}]}}
        if stream:
            return httpx.Response(200,headers={'content-type':'text/event-stream'},content='data: '+json.dumps(reply)+'\n\n')
        return httpx.Response(200,json=reply)
    body={'model':MODEL,'stream':stream,'messages':[{'role':'user','content':'run fixture'}],
          'tools':[{'type':'function','function':{'name':'look','parameters':{'type':'object'}}}]}
    async with httpx.AsyncClient(transport=httpx.MockTransport(dispatch)) as mock:
        upstream.set_client(mock)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app),base_url='http://test') as local:
            r=await local.post('/v1/chat/completions',headers=HEADERS,json=body)
            assert r.status_code==200,r.text
            if stream:
                frames=[json.loads(line[6:]) for line in r.text.splitlines() if line.startswith('data: {')]
                deltas=[c.get('delta') or {} for frame in frames for c in frame.get('choices',[])]
                combined={'role':'assistant', 'content':''.join(d.get('content') or '' for d in deltas),
                          'tool_calls':[{'id':'','type':'function','function':{'name':'','arguments':''}}]}
                for delta in deltas:
                    for piece in delta.get('tool_calls') or []:
                        assert piece['index']==0
                        function=piece.get('function') or {}
                        item=combined['tool_calls'][0]
                        item['id']+=piece.get('id') or ''
                        item['function']['name']+=function.get('name') or ''
                        item['function']['arguments']+=function.get('arguments') or ''
            else:
                combined=r.json()['choices'][0]['message']
            assert combined['content']=='before after' and combined['tool_calls'][0]['id']=='chat-native'
            r2=await local.post('/v1/chat/completions',headers=HEADERS,json={**body,'messages':[
                *body['messages'],combined,{'role':'tool','tool_call_id':'chat-native','content':'done'}]})
            assert r2.status_code==200,r2.text
    assert len(seen)==2 and identifiers(seen[0])[0] == identifiers(seen[1])[0]


@pytest.mark.parametrize('stream',[False,True])
async def test_responses_image_part_alias_keeps_history(m, monkeypatch, stream):
    ch=await channel(m,monkeypatch)
    body={'model':MODEL,'input':[{'role':'user','content':'give a mock picture with caption'}],
          'stream':stream,'store':False,'_api_key_name':'tenant'}
    one=await ch.build_upstream_request(body,MODEL)
    output=await complete(ch,one,[{'inlineData':{'mimeType':'image/png','data':b64()}},
                                   {'text':'caption'}],stream=stream)
    same={**body,'input':[*body['input'],*output['output'],{'role':'user','content':'next exact'}]}
    two=await ch.build_upstream_request(same,MODEL)
    assert labels(one)['cascade_id']==labels(two)['cascade_id'] and 'inlineData' in two.body.decode()
    changed=copy.deepcopy(same)
    for item in changed['input']:
        if isinstance(item.get('content'),list):
            for part in item['content']:
                if part.get('type')=='output_image':
                    part['type']='input_image'
    third=await ch.build_upstream_request(changed,MODEL)
    assert labels(one)['cascade_id'] == labels(third)['cascade_id'] and 'inlineData' in third.body.decode()
    assert json.loads(two.body)['request']['contents']==json.loads(third.body)['request']['contents']


async def test_manual_model_refresh_does_not_join_frozen_background_flight(monkeypatch):
    live_ag()
    key = _add_ag_account(om, email='flight@example.test')
    entered, release = threading.Event(), threading.Event()
    wire = []
    dispatches = 0

    def dispatch(url, **kwargs):
        nonlocal dispatches
        assert url.endswith('fetchAvailableModels')
        dispatches += 1
        if dispatches == 1:
            entered.set()
            assert release.wait(5)
        kwargs['extensions']['trace']('http11.send_request_headers.started', {})
        wire.append(url)
        return http_reply(url, {'models': {MODEL: {'model': 'MODEL_PLACEHOLDER_M437'}}})

    monkeypatch.setattr(ag.network, 'post_sync', dispatch)
    monkeypatch.setattr(asyncio, 'to_thread', _ORIG_TO_THREAD)
    bg = asyncio.create_task(om.oauth_model_sync_once())
    ui = None
    try:
        assert await asyncio.to_thread(entered.wait, 3)
        freeze(key)
        ui = asyncio.create_task(om.refresh_account_models(key))
        # A genuinely separate manual flight can finish before the queued
        # automatic transport is released; the old shared key times out.
        assert (await asyncio.wait_for(asyncio.shield(ui), 2))['action'] == 'updated'
    finally:
        release.set()
        assert (await asyncio.wait_for(bg, 5))[0]['action'] == 'skipped:validation_required'
        if ui is not None:
            await asyncio.wait_for(ui, 5)
    assert len(wire) == 1


@pytest.mark.parametrize('native', [False, True])
async def test_business_token_validation_rechecked_at_last_send(monkeypatch, native):
    from src.transports import go_tls

    live_ag()
    monkeypatch.delenv('PARROT_NO_REFRESH', raising=False)
    key = _add_ag_account(om, expired=future(-3600), models=[MODEL])
    registry.rebuild_from_config()
    ch = registry.get_channel('oauth:' + key)
    config.update(lambda cfg: cfg['antigravityOAuth'].update(tlsFingerprint={
        'enabled': native, 'profile': ag.DEFAULT_TLS_PROFILE,
    }))
    sent = []

    def physical(*args, **kwargs):
        freeze(key)
        if native:
            kwargs['extensions']['parrot_before_native_handoff']()
        else:
            kwargs['extensions']['trace']('http11.send_request_headers.started', {})
        sent.append(args)
        return http_reply(ag.token_url(), {'access_token': 'unexpected-rotation', 'expires_in': 3600})

    monkeypatch.setattr(go_tls, 'request_sync', physical)
    monkeypatch.setattr(ag.network, 'post_sync', physical)
    with pytest.raises(DispatchGuardError) as denied:
        await ch.build_upstream_request({'model': MODEL, 'input': 'waiting'}, MODEL)
    assert denied.value.code == 'antigravity_validation_required' and not sent


def test_claim_rechecks_freeze_immediately_before_http_send(scene, monkeypatch):
    from src.tests.test_antigravity_reset import _ok

    plan = scene.plan()
    original = ag.network.post_sync

    def late_freeze(url, **kwargs):
        if url.endswith(CLAIM):
            freeze(scene.key)
        return original(url, **kwargs)

    monkeypatch.setattr(ag.network, 'post_sync', late_freeze)
    result = _ok(scene.execute(plan))
    assert result['status'] == 'rejected' and result['reason'] == 'validationRequired'
    assert scene.paths() == [LOAD, SUMMARY, LOAD, SUMMARY]


@pytest.mark.parametrize('stream', [False, True])
async def test_opaque_replay_same_endpoint_and_hot_endpoint_change(m, monkeypatch, stream):
    ch = await channel(m, monkeypatch)
    body = {'model': MODEL, '_api_key_name': 'tenant', 'store': False, 'stream': stream,
            'input': [{'role': 'user', 'content': 'tool fixture'}]}
    first = await ch.build_upstream_request(body, MODEL)
    output = await complete(ch, first, [
        {'text': 'mock thinking', 'thought': True, 'thoughtSignature': 'original-reasoning-signature'},
        {'functionCall': {'id': 'provider-native-id', 'name': 'lookup', 'args': {'x': 1}},
         'thoughtSignature': 'original-tool-signature'},
    ], stream=stream)
    follow = {**body, 'input': [*body['input'], *output['output'],
                               {'type': 'function_call_output', 'call_id': 'provider-native-id', 'output': 'ok'}]}

    def fields(request):
        parts = [part for turn in json.loads(request.body)['request']['contents'] for part in turn['parts']]
        call = next(part['functionCall']['id'] for part in parts if 'functionCall' in part)
        answer = next(part['functionResponse']['id'] for part in parts if 'functionResponse' in part)
        signs = {part['thoughtSignature'] for part in parts if 'thoughtSignature' in part}
        return call, answer, signs

    a1 = await ch.build_upstream_request(follow, MODEL)
    assert fields(a1) == ('provider-native-id', 'provider-native-id',
                          {'original-tool-signature', 'original-reasoning-signature'})
    # Only the route changed; do not bind native IDs to account alone.
    new_base = 'https://new-generation.example.invalid'
    patch_account(ch.account_key, request_base_url=new_base, account_model_catalog={})
    moved = AntigravityOAuthChannel(om.get_account(ch.account_key))
    b1 = await moved.build_upstream_request(follow, MODEL)
    b2 = await moved.build_upstream_request(follow, MODEL)
    call, answer, signs = fields(b1)
    assert call == answer != 'provider-native-id'
    assert signs == {'skip_thought_signature_validator'} and fields(b1) == fields(b2)
    assert json.loads(a1.body)['request']['sessionId'] != json.loads(b1.body)['request']['sessionId']

@pytest.mark.parametrize('ingress', ['chat', 'anthropic'])
async def test_protocol_bridge_preserves_local_tool_signature_when_client_only_echoes_id(m, monkeypatch, ingress):
    ch = await channel(m, monkeypatch)
    user = {'role': 'user', 'content': 'use tool'}
    body = {'model': MODEL, 'messages': [user], '_api_key_name': 'tenant', 'max_tokens': 100}
    first = await ch.build_upstream_request(body, MODEL, ingress_protocol=ingress)
    output = await complete(ch, first, [
        {'functionCall': {'id': 'bridge-tool-id', 'name': 'lookup', 'args': {'z': 1, 'b': 2}},
         'thoughtSignature': 'bridge-tool-signature'},
    ])
    call = output['output'][0]
    if ingress == 'chat':
        history = [{'role': 'assistant', 'tool_calls': [
            {'type': 'function', 'id': call['call_id'],
             'function': {'name': 'lookup', 'arguments': call['arguments']}}]},
            {'role': 'tool', 'tool_call_id': call['call_id'], 'content': 'done'}]
    else:
        history = [{'role': 'assistant', 'content': [
            {'type': 'redacted_thinking', 'data': 'bridge-tool-signature'},
            {'type': 'tool_use', 'id': call['call_id'], 'name': 'lookup', 'input': json.loads(call['arguments'])},
        ]}, {'role': 'user', 'content': [{'type': 'tool_result', 'tool_use_id': call['call_id'], 'content': 'done'}]}]
    again = await ch.build_upstream_request({**body, 'messages': [user, *history]}, MODEL, ingress_protocol=ingress)
    parts = [part for turn in json.loads(again.body)['request']['contents'] for part in turn['parts']]
    assert not any(part.get('thought') for part in parts)
    assert next(part['thoughtSignature'] for part in parts if 'functionCall' in part) == 'bridge-tool-signature'
    assert next(part['functionCall']['id'] for part in parts if 'functionCall' in part) == 'bridge-tool-id'
    assert next(part['functionResponse']['id'] for part in parts if 'functionResponse' in part) == 'bridge-tool-id'


def test_quota_recheck_ignores_other_route_but_keeps_current_image_pause():
    live_ag()
    image_model = 'gemini-3.1-flash-image'
    key = _add_ag_account(om, models=[MODEL])
    account = om.get_account(key)
    state_key = om.account_state_key(account)
    base = ag.effective_request_base_url(account)

    def pause(model, route):
        cooldown.record_quota_pause(state_key, model,
            json.dumps({'error': {'code': quota.CATALOG_PAUSE, 'baseUrl': route}}),
            cooldown_until=state_db.now_ms() + 3600_000)

    pause(MODEL, 'https://former-route.example.invalid')
    assert not quota_recovery.needs_model_recheck(account, key)
    pause(image_model, base)
    assert quota_recovery.needs_model_recheck(account, key)
    patch_account(key, imageModels=[])
    assert not quota_recovery.needs_model_recheck(om.get_account(key), key)
    assert cooldown.get_exact_state(state_key, MODEL) and cooldown.get_exact_state(state_key, image_model)
