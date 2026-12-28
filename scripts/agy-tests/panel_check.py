"""Run via stdin with python3 in a --network none test container, no data mounts."""
import asyncio
import hashlib
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import time

import httpx

work = TemporaryDirectory()
os.environ['ANTHROPIC_PROXY_DATA_DIR'] = work.name
os.environ['ANTHROPIC_PROXY_CONFIG'] = str(Path(work.name) / 'config.json')
account = {'provider':'antigravity', 'email':'example@example.invalid', 'project_id':'example',
           'access_token':'fake-access-secret', 'refresh_token':'fake-refresh-secret',
           'models':['gemini-3-flash'], 'enabled':True}
proxy = 'socks5://example:fake-password@127.0.0.1:11080'
Path(os.environ['ANTHROPIC_PROXY_CONFIG']).write_text(json.dumps({
    'apiKeys':{'ordinary':'ordinary-test-only'}, 'oauthAccounts':[account],
    'network':{'proxies':{'branch':{'type':'socks5','url':proxy}}},
    'management':{'webUi':{'enabled':True}},
}))
import server
from src import config, state_db, log_db, cooldown
from src.antigravity import DispatchGuardError
from src.channel import registry
from src.channel.agy_proxies import proxies
from src.oauth_ids import account_key


async def check():
    files = json.loads(Path('/usr/local/share/parrot/source-manifest.json').read_text())['files']
    for path in ('server.py','src/webui/index.html','src/webui/agy-panel.css','src/webui/agy-panel.js',
                 'src/management_api/routers/agy_panel.py','src/channel/agy_proxies.py'):
        assert hashlib.sha256((Path('/app') / path).read_bytes()).hexdigest() == files[path]['sha256']
    state_db.init()
    config.bootstrap_and_migrate()
    log_db.init()
    registry.install_config_reload_hook()
    key = account_key(account)
    state_db.quota_save(key, {'raw_data':json.dumps({'antigravity':{'quota_groups':[
        {'display_name':'Example','buckets':[{'window':'5h','remaining_fraction':0.42}]}]}})},email=account['email'])
    until = int(time.time()*1000)+600000
    cooldown.record_quota_pause('oauth:'+key,'gemini-3-flash','fake-error-secret',cooldown_until=until)
    for rid in ['success','failure']:
        row = log_db.insert_pending(rid,'127.0.0.1','ordinary','alias',False,1,0,{}, {})
        if rid == 'success':
            log_db.finish_success(row,'api:sample','oauth','gemini-3-flash')
        else:
            log_db.finish_error(row,'test',final_channel_key='api:sample',final_channel_type='oauth',final_model='gemini-3-flash',http_status=503)
    assert server._initialize_management_runtime(server.app)
    root = 'https://testserver'
    prefix = '/api/management/v1'
    path = prefix + '/agy-channels'
    payload = {'name':'sample','accountEmail':account['email'],'toolsMode':'client_only',
               'systemPromptMode':'append_system','models':[{'real':'gemini-3-flash','alias':'alias'}],
               'proxyId':'named:branch','enabled':True}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app),base_url=root) as c:
        assert (await c.get('/ui/')).text.count('/ui/agy-panel.js') == 1
        assert 'AGY 渠道' in (await c.get('/ui/agy-panel.js')).text
        assert (await c.get(path)).status_code == 401
        assert (await c.post(path,json=payload,headers={'Authorization':'Bearer ordinary-test-only'})).status_code == 401
        c.headers['Origin'] = root
        login = await c.post(prefix+'/auth/sessions',json={'grantType':'managementKey','sessionTransport':'cookie',
                                                         'managementKey':config.management_settings()['managementKey']})
        assert login.status_code == 201, login.status_code
        assert (await c.post(path,json=payload,headers={'Origin':'https://other.invalid'})).status_code == 403
        for extra in [{'baseUrl':'https://example.invalid'}, {'proxyId':'http://example.invalid'},
                      {'proxy':proxy}, {'accountEmail':'unknown@example.invalid'}, {'path':'/tmp/test'}]:
            denied = await c.post(path,json=payload | extra)
            assert denied.status_code in (400,422), denied.status_code
            assert 'fake-password' not in denied.text
        assert (await c.post(path,json=payload)).status_code == 200
        live = registry.get_channel('api:sample')
        assert live.account_bound and live.supports_model('alias') == 'gemini-3-flash'
        stored = json.loads(Path(config.path()).read_text())['channels'][0]
        assert stored['proxyId'] == 'named:branch' and 'proxy' not in stored
        assert proxies(config.get())[stored['proxyId']][1] == proxy
        rotated = proxy.replace('fake-password', 'fake-rotated')
        config.update(lambda cfg: cfg['network']['proxies']['branch'].update(url=rotated))
        assert live._dispatch_proxy() == rotated
        config.update(lambda cfg: cfg['network']['proxies'].pop('branch'))
        try:
            live._dispatch_proxy()
        except DispatchGuardError:
            pass
        else:
            raise AssertionError('missing proxy did not block dispatch')
        config.update(lambda cfg: cfg['network']['proxies'].update(branch={'type':'socks5','url':proxy}))
        async def read():
            r = await c.get(path)
            assert r.status_code == 200, r.status_code
            assert 'fake-' not in r.text and 'socks5://' not in r.text
            return r.json()
        result = await read()
        item, acc = result['channels'][0], result['accounts'][0]
        assert item['requests'] == 2 and item['errors'] == 1 and item['errorRate'] == 0.5
        assert acc['quota'][0]['remainingPercent'] == 42 and acc['cooldowns'][0]['until'] == until
        payload.update(revision=item['revision'], toolsMode='native_only',systemPromptMode='replace')
        assert (await c.post(path,json=payload)).status_code == 200
        assert registry.get_channel('api:sample').tools_mode == 'native_only'
        assert (await c.post(path,json=payload)).status_code == 409
        def legacy(cfg):
            entry = cfg['channels'][0]
            entry.pop('proxyId')
            entry['proxy'] = proxy
        config.update(legacy)
        item = (await read())['channels'][0]
        assert item['proxyId'] == 'keep'
        payload.update(revision=item['revision'], proxyId='keep')
        assert (await c.post(path,json=payload)).status_code == 200
        assert config.get()['channels'][0]['proxy'] == proxy
        payload.update(revision=(await read())['channels'][0]['revision'],proxyId='')
        assert (await c.post(path,json=payload)).status_code == 200
        assert 'proxy' not in config.get()['channels'][0]
    print('PASS: manifest/WebUI, session/401/403, input boundary, create/edit/reload/409, proxy reference/legacy/redaction, 2 requests/50% errors, 42% quota + cooldown')
    await server._close_management_runtime(server.app)
    state_db.close()


asyncio.run(check())
