"""Build a smaller upstream dialogue without rewriting client evidence."""
from bisect import bisect_right

from .chat_archive import original
from .chat_context import ClientContext


def trim_dialogue(messages, keep_turns):
    """Prefer whole user-led turns; return unchanged on unsafe boundaries.

    System/developer messages and standalone client context are protected.
    An interleaved protected message also keeps its containing turn.
    """
    roles = {'system', 'developer', 'user', 'assistant', 'tool'}
    if any(m.get('role') not in roles or 'function_call' in m for m in messages):
        return messages
    starts, standalone_context = [], set()
    for i, message in enumerate(messages):
        if message['role'] != 'user' or ClientContext._message_has_tool_protocol(message):
            continue
        if original(message)['text']:
            starts.append(i)
        else:
            standalone_context.add(i)
    if len(starts) <= keep_turns:
        return messages
    first = starts[0]
    cut = starts[-keep_turns]
    # A client/provider can supply an assistant prefill or an orphan tool
    # before the first user. Never join a new turn to that prefix.
    if any(m['role'] not in ('system', 'developer') for m in messages[:first]):
        return messages
    for i in range(first, cut):
        if i in standalone_context or messages[i]['role'] in ('system', 'developer'):
            cut = starts[bisect_right(starts, i) - 1]
            break
    if cut == first:
        return messages
    # A user role is not necessarily a transaction boundary for tool clients.
    # Only clip when every retained result can still see its preceding call.
    calls = set()
    for message in messages[cut:]:
        if message['role'] == 'tool' or message.get('tool_call_id'):
            call_id = message.get('tool_call_id')
            if not isinstance(call_id, str) or call_id not in calls:
                return messages
        if isinstance(message.get('content'), list) and any(
                isinstance(part, dict) and part.get('type') in ('tool_result', 'tool_use')
                for part in message['content']):
            return messages
        raw_calls = message.get('tool_calls')
        if raw_calls is not None and not isinstance(raw_calls, list):
            return messages
        for call in raw_calls or ():
            if not isinstance(call, dict) or not isinstance(call.get('id'), str) or not call['id'] or call['id'] in calls:
                return messages
            calls.add(call['id'])
    return messages[:first] + messages[cut:]
