from copy import deepcopy
import json

import httpx

import pytest

from serein.chat_trimming import trim_dialogue
from test_chat_archive import rows
from test_kelivo_archive import snapshot as kelivo_context
from test_rikkahub_archive import REMINDER
from test_public_settings import configure, deployment


def msg(role, content, **fields):
    return {'role': role, 'content': content, **fields}


SYSTEM = msg('system', 'system instructions')
DEVELOPER = msg('developer', 'developer instructions')
OLD = [msg('user', 'old question'), msg('assistant', 'old answer')]
CURRENT = msg('user', 'current question')
TOOL_CALL = msg('assistant', None, tool_calls=[
    {'id': 'call-1', 'type': 'function', 'function': {'name': 'lookup', 'arguments': '{}'}}])
TOOL_RESULT = msg('tool', 'synthetic result', tool_call_id='call-1')


def test_trim_preserves_instructions_and_keeps_tool_turn_whole():
    tail = [CURRENT, TOOL_CALL, TOOL_RESULT]
    original = [SYSTEM, DEVELOPER, *OLD, *tail]
    assert trim_dialogue(original, 1) == [SYSTEM, DEVELOPER, *tail]
    assert original == [SYSTEM, DEVELOPER, *OLD, *tail]
    assert trim_dialogue(original, 2) is original


def test_interleaved_instruction_keeps_the_whole_containing_turn():
    another = [msg('user', 'another'), DEVELOPER, msg('assistant', 'other answer')]
    assert trim_dialogue([SYSTEM, *OLD, *another, CURRENT], 1) == [SYSTEM, *another, CURRENT]


def test_trim_does_not_create_orphan_tool_results():
    messages = [OLD[0], TOOL_CALL, CURRENT, TOOL_RESULT]
    assert trim_dialogue(messages, 1) == messages


def capture(monkeypatch):
    payloads = []
    async def complete(model, body, **options):
        payloads.append(deepcopy(body))
        if options.get('responses'):
            return {'status': 'completed', 'output': [
                {'type': 'message', 'role': 'assistant', 'content': [{'type': 'output_text', 'text': 'answer'}]}]}
        return {'choices': [{'message': msg('assistant', 'answer')}]}
    monkeypatch.setattr('serein.api.chat.complete', complete)
    return payloads


@pytest.mark.parametrize('endpoint,field', [('chat/completions', 'messages'), ('responses', 'input')])
def test_gateway_switch_and_client_trim_are_independent(deployment, monkeypatch, endpoint, field):
    settings, client = deployment
    assert configure(client).status_code == 200
    upstream = client.get('/v1/settings').json()['upstream']
    assert upstream['context_trim_enabled'] is False and upstream['context_keep_turns'] == 20
    payloads = capture(monkeypatch)
    user = {**CURRENT, 'id': 'current-message'}
    history = [SYSTEM, *OLD, user]
    opts = {'memory': False, 'window_id': 'test-window'}
    def send(messages, **extra):
        client.post('/v1/' + endpoint, json={field: messages, 'serein': opts, **extra}).raise_for_status()
    send(history)
    assert payloads[-1][field] == history
    saved = rows(settings)
    assert [r['text'] for r in saved] == ['current question', 'answer']

    # Shortened or summarized client history is accepted even with trimming off.
    summarized = [SYSTEM, msg('system', 'client summary'), user]
    send(summarized)
    assert payloads[-1][field] == summarized
    assert 'serein' not in payloads[-1]
    assert rows(settings) == saved

    # Gateway clipping does not change archive identity or re-import old history.
    client.patch('/v1/settings', json={'upstream': {'context_trim_enabled': True,
                                                        'context_keep_turns': 1}}).raise_for_status()
    send(history)
    assert payloads[-1][field] == [SYSTEM, user]
    assert rows(settings) == saved
    send(summarized)
    assert payloads[-1][field] == summarized
    assert rows(settings) == saved
    send([*summarized[:-1], {**user, 'id': 'new-message'}])
    assert [r['text'] for r in rows(settings)] == ['current question', 'answer'] * 2


def test_native_state_and_opaque_items_are_not_trimmed(deployment, monkeypatch):
    _, client = deployment
    configure(client, context_trim_enabled=True, context_keep_turns=1).raise_for_status()
    payloads = capture(monkeypatch)
    history = [*OLD, CURRENT]
    for items, extra in [(history, {'previous_response_id': 'resp_old'}),
                         (history, {'conversation': {'id': 'conv_old'}}),
                         ([OLD[0], {'type': 'reasoning', 'id': 'rs_1', 'summary': []},
                           {'type': 'function_call_output', 'call_id': 'call_1', 'output': 'x'}, CURRENT], {})]:
        client.post('/v1/responses', json={'input': items, **extra}).raise_for_status()
        assert payloads[-1]['input'] == items
        assert all(payloads[-1][k] == val for k, val in extra.items())


def test_recall_is_still_injected_on_current_user_and_never_archived(deployment, monkeypatch):
    settings, client = deployment
    configure(client, context_trim_enabled=True, context_keep_turns=1).raise_for_status()
    monkeypatch.setattr('serein.configured_models.memory_ready', lambda _: True)
    monkeypatch.setattr('serein.application.Services.recall', lambda *a, **k: {
        'selected_refs': [], 'context': 'SYNTHETIC_RECALL', 'cards': []})
    payloads = capture(monkeypatch)
    client.post('/v1/chat/completions', json={'messages': [SYSTEM, *OLD, CURRENT],
        'serein': {'memory': True}}).raise_for_status()
    forwarded = payloads[-1]['messages']
    assert forwarded[0] == SYSTEM and len(forwarded) == 2
    assert 'SYNTHETIC_RECALL' in forwarded[-1]['content']
    assert forwarded[-1]['content'].endswith(CURRENT['content'])
    assert [r['text'] for r in rows(settings)] == ['current question', 'answer']


def test_stream_uses_trimmed_send_without_changing_original_archive(deployment, monkeypatch):
    settings, client = deployment
    configure(client, context_trim_enabled=True, context_keep_turns=1).raise_for_status()
    original = httpx.AsyncClient
    forwarded = []
    def receive(req):
        forwarded.append(json.loads(req.content))
        return httpx.Response(200, text='data: {"choices":[{"index":0,"delta":{"content":"answer"}}]}\n\ndata: [DONE]\n\n')
    monkeypatch.setattr(httpx, 'AsyncClient', lambda **kw: original(transport=httpx.MockTransport(receive), **kw))
    response = client.post('/v1/chat/completions', json={
        'messages': [SYSTEM, *OLD, CURRENT], 'stream': True})
    assert response.status_code == 200 and '[DONE]' in response.text
    assert forwarded[0]['messages'] == [SYSTEM, CURRENT]
    assert [r['text'] for r in rows(settings)] == ['current question', 'answer']


def test_resume_material_and_its_original_anchor_are_preserved(deployment, monkeypatch):
    _, client = deployment
    configure(client, context_trim_enabled=True, context_keep_turns=1).raise_for_status()
    client.patch('/v1/settings', json={'features': {'resume': True}}).raise_for_status()
    monkeypatch.setattr('serein.chat_resume.load_context', lambda *args: ('frozen resume material', 1))
    payloads = capture(monkeypatch)
    initial = [SYSTEM, *OLD, msg('user', '/resume continue')]
    client.post('/v1/chat/completions', json={'messages': initial}).raise_for_status()
    returned = payloads[-1]['messages']
    assert returned[:-1] == initial[:-1]
    assert 'frozen resume material' in returned[-1]['content'] and '/resume' not in returned[-1]['content']
    follow = [*initial, msg('assistant', 'answer'), CURRENT]
    client.post('/v1/chat/completions', json={'messages': follow}).raise_for_status()
    returned = payloads[-1]['messages']
    assert len(returned) == len(follow)
    assert 'frozen resume material' in returned[-3]['content']
    assert returned[-1] == CURRENT


def test_already_trimmed_clients_do_not_backfill_sliding_history(deployment, monkeypatch):
    settings, client = deployment
    configure(client, context_trim_enabled=True).raise_for_status()
    payloads = capture(monkeypatch)
    history = [msg(role, f'{role} {i}') for i in range(50) for role in ('user', 'assistant')]
    window = [SYSTEM, *history[-28:], CURRENT]
    client.post('/v1/chat/completions', json={'messages': window}).raise_for_status()
    more = [SYSTEM, *window[3:], msg('assistant', 'answer'), msg('user', 'next question')]
    client.post('/v1/chat/completions', json={'messages': more}).raise_for_status()
    assert [p['messages'] for p in payloads] == [window, more]
    assert [r['text'] for r in rows(settings)] == ['current question', 'answer', 'next question', 'answer']


@pytest.mark.parametrize('context', [REMINDER, kelivo_context()])
def test_standalone_client_context_is_not_removed_or_archived(deployment, monkeypatch, context):
    settings, client = deployment
    configure(client, context_trim_enabled=True, context_keep_turns=1).raise_for_status()
    payloads = capture(monkeypatch)
    history = [SYSTEM, *OLD, msg('user', context), CURRENT]
    client.post('/v1/chat/completions', json={'messages': history}).raise_for_status()
    assert payloads[-1]['messages'][-2:] == history[-2:]
    assert [r['text'] for r in rows(settings)] == ['current question', 'answer']
