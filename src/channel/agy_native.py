"""Connect the CLI envelope to Parrot's Antigravity request and response codecs."""
from __future__ import annotations

from dataclasses import dataclass

from .. import cache_hints
from ..antigravity import argon, fixed_thinking, generation_policy, request_context
from ..antigravity.opaque_replay import ReplayScope
from ..oauth import antigravity as provider
from ..openai.transform import anthropic_to_responses, chat_to_responses, guard, responses_to_chat
from ..providers import antigravity_codec as codec, registry, remote_image
from .oauth_helpers import request_api_key_name


def model_metadata(account: dict, model: str) -> dict:
    # Source-scoped records take precedence. Older manual catalogs have no sources.
    metadata = provider.generation_model_metadata(account, model)
    if metadata:
        return metadata
    for item in (account.get('account_model_catalog') or {}).get('models', []):
        if item.get('id') == model and 'antigravitySources' not in item:
            return {k: item[k] for k in ('modelEnum', 'modelProvider', 'thinkingLevel', 'maxOutputTokens') if k in item}
    return {}


@dataclass
class Prepared:
    payload: dict
    gemini: dict
    context: dict
    identity: request_context.RequestIdentity


async def prepare(channel, body: dict, model: str, ingress: str, account: dict, metadata: dict) -> Prepared:
    principal = request_api_key_name(body)
    scope = ReplayScope(principal, channel.state_key, channel.base_url)
    logical = request_context.context_of(body)
    ctx = {'ingress': ingress, 'upstream_protocol': 'openai-responses', 'model_for_response': model,
           'antigravity_used_credits': False, 'antigravity_stream_requested': True}
    parent = ''
    store = namespace = None
    if ingress in ('chat', 'responses'):
        body = await remote_image.prepare_antigravity_images(body)
    if ingress == 'responses':
        parent = body.get('previous_response_id') or ''
        payload, namespace = codec.prepare_responses_request(body, api_key_name=principal, opaque_scope=scope)
        payload = await remote_image.prepare_antigravity_images(payload)
        # The native Store persists replay provenance only for the logical OAuth key.
        store = dict(api_key_name=principal, channel_key=f'oauth:{channel.account_key}',
                     parent_id=parent or None, current_input_items=responses_to_chat.resolve_current_input_items(body))
    elif ingress == 'chat':
        guard.guard_chat_to_responses(body)
        payload = chat_to_responses.translate_request(body)
        opts = body.get('stream_options')
        ctx.update(response_translator='chat_to_responses',
                   include_usage=isinstance(opts, dict) and bool(opts.get('include_usage')))
    elif ingress == 'anthropic':
        payload = anthropic_to_responses.translate_request(body, target_model=model, codex_oauth=False,
                                                            allow_reasoning_effort=True)
        cache_hints.apply_anthropic_cache_to_openai_payload(
            body, payload, model=model, api_key_name=principal, client_ip=body.get('_parrot_client_ip'))
        ctx.update(response_translator='anthropic_to_responses', request_body=body,
                   antigravity_anthropic_reasoning_bridge=True)
    else:
        raise ValueError(f'Unsupported AGY ingress: {ingress!r}')

    payload['model'] = model
    catalog = provider.generation_endpoint_models(account)
    thinking = None
    if fixed_thinking.family(model, catalog_models=catalog, metadata=metadata):
        thinking = fixed_thinking.thinking_config(model, body, ingress, metadata=metadata, catalog_models=catalog)
    elif argon.is_argon(model):
        thinking = argon.thinking_config(model, body, ingress)
    if thinking is not None:
        # The real model key carries the tier. Don't convert it a second time into a budget.
        payload['reasoning'] = {'summary': 'auto' if thinking['includeThoughts'] else 'none'}
    payload = await remote_image.prepare_antigravity_images(payload, tool_outputs=True)
    payload = registry.filter_request_payload(channel, payload, protocol='openai-responses')
    gemini = codec.responses_to_gemini(payload, opaque_scope=scope, namespace_tool_map=namespace)
    generation = gemini.setdefault('generationConfig', {})
    if thinking is not None:
        generation['thinkingConfig'] = thinking
    cap = generation_policy.max_output_tokens(metadata)
    generation['maxOutputTokens'] = min(generation.get('maxOutputTokens') or cap, cap)

    # Keep sessions separate across aliases' channels, even for the same OAuth owner.
    # For implicit threading match the full user/assistant/tool history, not
    # per-turn system metadata. The actual prompt and Store input stay intact.
    history = {'input': payload.get('input')}
    if isinstance(history['input'], list):
        history['input'] = [item for item in history['input']
                            if not isinstance(item, dict) or item.get('role') not in ('system', 'developer')]
    rounds, steps = request_context.history_progress(payload)
    execution, user_turn = request_context.history_execution_info(payload)
    identity = request_context.next_attempt(
        logical, principal=principal, account=f'{channel.state_key}\0{channel.key}', base_url=channel.base_url,
        model=model, anchor=logical.anchor, previous_response_id=parent,
        model_enum=metadata.get('modelEnum', ''), model_provider=metadata.get('modelProvider', ''),
        chain_query=request_context.history_chain_query(history, ingress=ingress, namespace_tool_map=namespace),
        history_rounds=rounds, history_steps=steps, history_execution=execution, is_user_turn=user_turn)
    if store is not None:
        store['antigravity_identity'] = identity
    ctx['antigravity_stream'] = codec.GeminiStreamToResponses(
        model=model, request_body=body if ingress == 'responses' else payload, identity_request_body=history,
        identity_ingress=ingress, namespace_tool_map=namespace, opaque_scope=scope,
        local_store_context=store, request_identity=identity)
    return Prepared(payload, gemini, ctx, identity)
