"""Inline audio must reach native generateContent as media, not as text."""

import asyncio
import copy
import json

import pytest

from src.channel.gemini_api_channel import GeminiApiChannel
from src.openai.transform.guard import GuardError
from src.protocols import matrix
from src.providers import gemini_codec


MODEL = 'gemini-4-neon'
AUDIO = {'type': 'input_audio', 'input_audio': {'format': 'wav', 'data': 'UklGRg=='}}


def _channel():
    return GeminiApiChannel({
        'name': 'audio-test', 'baseUrl': 'https://example.invalid', 'apiKey': 'test',
        'protocol': 'gemini', 'models': [{'real': MODEL, 'alias': MODEL}],
    })


def _body(*parts):
    return {'model': MODEL, 'input': [{'role': 'user', 'content': list(parts)}]}


@pytest.mark.parametrize('ingress', ['responses', 'chat'])
def test_inline_audio_route_and_wire_order(ingress):
    channel = _channel()
    body = _body(
        {'type': 'input_text', 'text': 'before'},
        {'type': 'input_image', 'image_url': 'data:image/png;base64,AQID'},
        AUDIO,
        {'type': 'input_text', 'text': 'after'},
        {'type': 'input_audio', 'audio_url': 'data:audio/mp3;base64,BAUG'},
    )
    if ingress == 'chat':
        body['messages'] = body.pop('input')
        for part in body['messages'][0]['content']:
            if part['type'] == 'input_text':
                part['type'] = 'text'
            elif part['type'] == 'input_image':
                part.update(type='image_url', image_url={'url': part['image_url']})
    original = copy.deepcopy(body)
    features = matrix.extract_request_features(ingress, body)
    for caps in (None, matrix.capabilities_for_channel(channel)):
        plan = matrix.DEFAULT_MATRIX.plan(ingress, 'gemini', features, caps)
        assert 'responses_to_gemini' in plan.required_transforms
    req = asyncio.run(channel.build_upstream_request(body, MODEL, ingress_protocol=ingress))
    assert json.loads(req.body)['contents'] == [{'role': 'user', 'parts': [
        {'text': 'before'}, {'inlineData': {'mimeType': 'image/png', 'data': 'AQID'}},
        {'inlineData': {'mimeType': 'audio/wav', 'data': 'UklGRg=='}}, {'text': 'after'},
        {'inlineData': {'mimeType': 'audio/mpeg', 'data': 'BAUG'}},
    ]}]
    assert original == body


def test_top_level_audio_and_replayed_audio_in_history(monkeypatch):
    from src.openai import store
    monkeypatch.setattr(store, 'is_enabled', lambda: True)
    monkeypatch.setattr(store, 'expand_history', lambda *a, **kw: _body(AUDIO)['input'])
    body = {'model': MODEL, 'previous_response_id': 'prev', 'input': [
        {'type': 'input_audio', 'audio_url': 'data:audio/x-wav;base64,AQID'},
    ]}
    req = asyncio.run(_channel().build_upstream_request(body, MODEL))
    assert json.loads(req.body)['contents'][0]['parts'] == [
        {'inlineData': {'mimeType': 'audio/wav', 'data': 'UklGRg=='}},
        {'inlineData': {'mimeType': 'audio/wav', 'data': 'AQID'}},
    ]


@pytest.mark.parametrize('part', [
    {'audio_url': 'https://example.invalid/test.wav'},
    {'audio_url': 'data:text/plain;base64,AQID'},
    {'audio_url': 'data:audio/wav;base64,'},
    {'input_audio': {'file_id': 'file_1'}},
    {'input_audio': {'format': 'wav', 'data': ''}},
    {'input_audio': {'format': 'wav', 'data': 'not base64'}},
    {'input_audio': {'format': 'not-a-codec', 'data': 'AAAA'}},
])
def test_bad_audio_never_silently_disappears(part):
    body = _body({'type': 'input_text', 'text': 'keep'}, {'type': 'input_audio', **part})
    with pytest.raises(GuardError) as exc:
        asyncio.run(_channel().build_upstream_request(body, MODEL))
    assert exc.value.status == 400 and exc.value.scope == 'candidate'


@pytest.mark.parametrize('item', [
    {'role': 'developer', 'content': [AUDIO]},
    {'role': 'assistant', 'content': [AUDIO]},
    {'type': 'function_call_output', 'call_id': 'c', 'output': [AUDIO]},
])
def test_unsupported_audio_positions_are_not_serialized_as_text(item):
    body = {'model': MODEL, 'input': [item]}
    with pytest.raises(matrix.ProtocolGuardError, match='audio'):
        matrix.DEFAULT_MATRIX.plan('responses', 'gemini', matrix.extract_request_features('responses', body))
    with pytest.raises(GuardError, match='audio'):
        gemini_codec.responses_to_gemini(body)
