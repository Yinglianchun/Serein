"""Adapt native Messages to the shared chat pipeline without translating its wire protocol."""
import json
from copy import deepcopy

import httpx
from fastapi import HTTPException

MESSAGES_PATHS = ('/v1/messages', '/anthropic/v1/messages', '/anthropic/v1/models')


def _image_part(block):
    source = block.get('source')
    if isinstance(source, dict):
        url = source.get('url') if source.get('type') == 'url' else None
        if source.get('type') == 'base64' and all(
            isinstance(source.get(k), str) for k in ('media_type', 'data')
        ):
            url = f"data:{source['media_type']};base64,{source['data']}"
        if isinstance(url, str) and url:
            return {'type': 'image_url', 'image_url': {'url': url}, '_native_image': block}
    return block


def dialogue(body, context):
    rows = body.get('messages')
    if not isinstance(rows, list) or not rows:
        raise HTTPException(400, 'messages must be a nonempty list')
    if type(body.get('max_tokens')) is not int or body['max_tokens'] < 1:
        raise HTTPException(400, 'max_tokens must be a positive integer')
    system = body.get('system')
    if system is not None and not (
        isinstance(system, str) or isinstance(system, list)
        and all(isinstance(block, dict) and block.get('type') == 'text'
                and isinstance(block.get('text'), str) for block in system)
    ):
        raise HTTPException(400, 'system must contain text')
    messages = [{'role': 'system', 'content': system}] if system else []
    for row in rows:
        if not isinstance(row, dict) or row.get('role') not in ('assistant', 'user'):
            raise HTTPException(400, 'Messages roles must be user or assistant')
        role, content = row['role'], row.get('content')
        if isinstance(content, str):
            messages.append({'role': role, 'content': content})
            continue
        if not isinstance(content, list) or any(not isinstance(part, dict) for part in content):
            raise HTTPException(400, 'Each message must contain text or content blocks')
        if role == 'assistant':
            canonical = context._anthropic_response_body_to_openai_message({'content': content}) or {'role': 'assistant'}
            canonical['_serein_anthropic_content'] = content
            messages.append(canonical)
            continue
        parts = []
        for part in content:
            if part.get('type') == 'tool_result':
                if parts:
                    messages.append({'role': 'user', 'content': parts})
                    parts = []
                messages.append({'role': 'tool', 'tool_call_id': part.get('tool_use_id'),
                                 'content': part.get('content', ''), '_native_tool_result': part})
            else:
                parts.append(_image_part(part) if part.get('type') == 'image' else part)
        if parts or not content:
            messages.append({'role': 'user', 'content': parts})
    return messages


def wire_request(model, original, prepared, context):
    body = {k: deepcopy(v) for k, v in original.items() if k not in ('messages', 'system', 'serein')}
    body.update(model=model['model'], messages=[])
    systems = []
    for row in prepared:
        role, content = row['role'], row.get('content')
        if role == 'system':
            systems.extend(content if isinstance(content, list) else [{'type': 'text', 'text': content}] if content else [])
            continue
        if role == 'assistant':
            blocks = row.get('_serein_anthropic_content')
            if blocks is None:
                blocks = context._openai_message_to_anthropic_content(row)
        elif role == 'tool':
            role = 'user'
            blocks = [row['_native_tool_result']]
        else:
            blocks = ([{'type': 'text', 'text': content}] if isinstance(content, str) and content else
                      [part.get('_native_image', part) for part in content] if isinstance(content, list) else [])
        if not blocks:
            continue
        if body['messages'] and body['messages'][-1]['role'] == role:
            body['messages'][-1]['content'].extend(deepcopy(blocks))
        else:
            body['messages'].append({'role': role, 'content': deepcopy(blocks)})
    if systems:
        body['system'] = deepcopy(systems)
    context._apply_anthropic_prompt_cache(body, model)
    headers = {'x-api-key': model.get('api_key', ''), 'anthropic-version': model.get('anthropic_version') or '2023-06-01'}
    if model.get('anthropic_beta'):
        headers['anthropic-beta'] = model['anthropic_beta']
    return model['base_url'] + '/messages', headers, body


def _event_frame(event):
    return f"event: {event['type']}\ndata: {json.dumps(event, ensure_ascii=False)}\n\n".encode()


async def messages_stream(response, client, converter, context, completed, observation):
    state = {'message': {'role': 'assistant', 'content': '', 'reasoning_content': ''}, 'tool_calls_by_index': {}}
    data = []
    try:
        async for line in response.aiter_lines():
            if line.startswith('data:'):
                data.append(line[5:].lstrip(' '))
            if line or not data:
                continue
            payload = '\n'.join(data)
            data.clear()
            event = json.loads(payload)
            if not isinstance(event, dict) or not isinstance(event.get('type'), str):
                raise ValueError('Invalid Messages stream event')
            kind = event['type']
            if kind == 'message_stop':
                completed(context._build_stream_assistant_message(state))
                yield _event_frame(event)
                return
            if kind == 'error':
                break
            converted = converter.convert(event)
            if converted:
                for choice in converted.get('choices', []):
                    if choice.get('index', 0) == 0:
                        context._merge_stream_message_delta(state, choice.get('delta', {}))
            yield _event_frame(event)
        observation.finish('failed', reason='upstream_stream_incomplete')
        yield _event_frame({'type': 'error', 'error': {'type': 'api_error', 'message': 'Upstream stream did not complete'}})
    except (httpx.HTTPError, ValueError, KeyError, TypeError):
        observation.finish('failed', reason='upstream_stream_interrupted')
        yield _event_frame({'type': 'error', 'error': {'type': 'api_error', 'message': 'Upstream stream did not complete'}})
    finally:
        observation.finish('interrupted', reason='stream_not_completed')
        await response.aclose()
        await client.aclose()
