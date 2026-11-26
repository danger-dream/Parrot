import copy
import json
import re
from pathlib import Path

import httpx
import pytest

from src.tests._isolation import isolate
isolate()
from src.tests.test_cc_model_profiles import channel, fake_credentials
from src.tests.test_cc331_protocol_fixes import native
from src.transform import cc_mimicry as cc


def cch_value(body):
    block, _ = cc.split_downstream_billing_block(body.get('system'))
    match = re.search(r'cch=([0-9a-f]{5})', block['text']) if block else None
    return match[1] if match else None


@pytest.mark.asyncio
@pytest.mark.parametrize('mode', ['dynamic', 'disabled', 'static'])
@pytest.mark.parametrize('auth', ['oauth', 'api_key', 'compatible'])
@pytest.mark.parametrize('version', ['2.1.280', '2.1.331'])
async def test_native_existing_cch_always_matches_final_body(fake_credentials, monkeypatch, mode, auth, version):
    monkeypatch.setattr(cc, 'load_config', lambda: {'cch_mode': mode, 'cch_static_value': 'abcde'})
    body = native(version=version, entrypoint='sdk-cli' if version == '2.1.280' else 'cli')
    body['metadata'] = {'user_id': 'downstream identity to replace'}
    body['messages'][0]['content'] = 'literal cch=00000 must remain text'
    req = await channel(auth, body['model']).build_upstream_request(copy.deepcopy(body), body['model'])
    wire = json.loads(req.body)
    assert wire['metadata'] != body['metadata']
    assert cch_value(wire) == cc.compute_cch(wire, legacy_drop_fallbacks=version == '2.1.280')
    assert 'literal cch=00000' in json.dumps(wire['messages'])
    assert req.headers['User-Agent'].startswith(f'claude-cli/{version} ')
    assert req.headers['X-Stainless-Package-Version'] == ('0.112.1' if version == '2.1.280' else '0.128.0')
    assert req.headers['X-Stainless-Runtime-Version'] == ('v26.3.0' if version == '2.1.280' else 'v26.12.1')


@pytest.mark.asyncio
@pytest.mark.parametrize('mode', ['dynamic', 'disabled', 'static'])
async def test_generated_billing_keeps_configured_mode(fake_credentials, monkeypatch, mode):
    monkeypatch.setattr(cc, 'load_config', lambda: {'cch_mode': mode, 'cch_static_value': 'abcde'})
    body = {'model': 'claude-opus-5-5', 'messages': [{'role': 'user', 'content': 'hello'}]}
    req = await channel('oauth', body['model']).build_upstream_request(body, body['model'])
    wire = json.loads(req.body)
    assert cch_value(wire) == (None if mode == 'disabled' else 'abcde' if mode == 'static' else cc.compute_cch(wire))


@pytest.mark.asyncio
async def test_native_header_identity_is_bounded_and_attempt_headers_are_local(fake_credentials):
    body = native(version='2.1.280', entrypoint='sdk-cli')
    supplied = {'user-agent': 'claude-cli/2.1.280 (external, sdk-cli)',
                'x-claude-code-session-id': '11111111-1111-4111-8111-111111111111',
                'x-stainless-package-version': '0.112.1', 'x-stainless-runtime-version': 'v24.8.0',
                'x-stainless-os': 'MacOS', 'x-stainless-arch': 'arm64',
                'x-stainless-retry-count': '8', 'authorization': 'downstream-only-secret'}
    cc.capture_cc_headers(body, httpx.Headers(supplied))
    req = await channel('oauth', body['model']).build_upstream_request(body, body['model'])
    assert req.headers['X-Stainless-Runtime-Version'] == 'v24.8.0'
    assert req.headers['X-Stainless-OS'] == 'MacOS'
    assert req.headers['X-Stainless-Arch'] == 'arm64'
    assert req.headers['X-Stainless-Retry-Count'] == '0'
    assert 'downstream-only-secret' not in str(req.headers)
    bad = native(version='2.1.280', entrypoint='sdk-cli')
    cc.capture_cc_headers(bad, {**supplied, 'x-stainless-runtime-version': 'v24\r\nsecret: leak'})
    bad_req = await channel('oauth', bad['model']).build_upstream_request(bad, bad['model'])
    assert bad_req.headers['X-Stainless-Runtime-Version'] == 'v26.3.0'


@pytest.mark.asyncio
async def test_native_sdk_header_claim_does_not_override_a_different_billing_identity(fake_credentials):
    body = native(version='2.1.331', entrypoint='cli')
    cc.capture_cc_headers(body, httpx.Headers({
        'user-agent': 'claude-cli/2.1.280 (external, sdk-cli)',
        'x-claude-code-session-id': '11111111-1111-4111-8111-111111111111',
        'x-stainless-package-version': '0.112.1'}))
    req = await channel('oauth', body['model']).build_upstream_request(body, body['model'])
    assert req.headers['X-Stainless-Package-Version'] == '0.128.0'


@pytest.mark.asyncio
@pytest.mark.parametrize('mode', ['dynamic', 'disabled', 'static'])
async def test_mounted_original_corpus_signatures_with_actual_channel(fake_credentials, monkeypatch, mode):
    corpus = Path('/opt/src-space/rev/cc-rev/corpus/v2.1.331-full')
    if not corpus.is_dir():
        pytest.skip('local original CC corpus is not mounted')
    monkeypatch.setattr(cc, 'load_config', lambda: {'cch_mode': mode, 'cch_static_value': 'abcde'})
    samples = signed = 0
    for path in sorted(corpus.glob('bodies*/*.bin')):
        try:
            body = json.loads(path.read_bytes())
        except (ValueError, UnicodeError):
            continue
        if not isinstance(body, dict) or 'messages' not in body:
            continue
        samples += 1
        headers = dict((k.lower(), v.strip()) for k, sep, v in
                       (line.partition(':') for line in path.with_suffix('.headers.txt').read_text().splitlines()) if sep)
        auth = 'oauth' if cc.OAUTH_BETA in headers.get('anthropic-beta', '') else 'api_key'
        source = copy.deepcopy(body)
        cc.capture_cc_headers(source, headers)
        req = await channel(auth, body['model']).build_upstream_request(source, body['model'])
        wire = json.loads(req.body)
        if value := cch_value(body):
            signed += 1
            assert value == cc.compute_cch(body), path.name
            assert cch_value(wire) == cc.compute_cch(wire), str(path.relative_to(corpus))
        for field in ('messages', 'tools'):
            assert wire.get(field) == body.get(field), (str(path.relative_to(corpus)), field)
    assert (samples, signed) == (83, 74)
