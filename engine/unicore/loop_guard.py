"""Out of a circle (3.12, a friend's local Qwen: «ходит по кругу… по итогу ничего не сделал»).

A model that calls the same tool with the same arguments and gets the same result again and again will not get
anywhere by doing it once more. The request (only the request: the history stays as it was) then carries a short
note at the end of the newest tool result: what is repeated, how many times, and what to do instead. It goes at the
end, not into the system prompt, so a local server keeps its cached prompt prefix.

Two circles are seen:
- the very same call (name + arguments) 3 times among the last 8 calls;
- the same tool failing 4 times in a row (different arguments, the same kind of error).
"""
import json

SAME_CALL = 3
SAME_FAILURE = 4
WINDOW = 8

NOTE = ('\n\n[unicore — круг] Это уже %d-й одинаковый вызов %s с тем же результатом. Повтор ничего не даст. '
        'Смени подход: другая команда или инструмент, другое место поиска, проверь предположение. '
        'Если мешает то, чего ты не можешь изменить (нет доступа, нет устройства, нужно действие человека), — '
        'остановись и прямо скажи, что именно мешает и что нужно от человека.')
FAIL_NOTE = ('\n\n[unicore — круг] %s не срабатывает %d раз подряд. Не пробуй ещё одну вариацию того же: '
             'выясни причину (прочитай ошибку, проверь путь, права, окружение) или выбери другой путь; если '
             'причина вне твоих возможностей — скажи человеку, что мешает.')


def _key(call):
    function = call.get('function') if isinstance(call, dict) else None
    if not isinstance(function, dict):
        return None
    arguments = function.get('arguments')
    try:
        arguments = json.dumps(json.loads(arguments), sort_keys=True, ensure_ascii=False) if isinstance(arguments, str) else \
            json.dumps(arguments, sort_keys=True, ensure_ascii=False)
    except (TypeError, ValueError):
        arguments = str(arguments)
    return str(function.get('name') or ''), arguments


def _failed(text):
    head = str(text or '')[:400].lower()
    return any(word in head for word in ('error', 'ошибка', 'not found', 'не найден', 'no such', 'denied', 'refused',
                                         'failed', 'exit code', 'traceback', 'cannot', 'не удалось'))


def circles(messages):
    """(note, index of the tool message it goes to) when the conversation goes round, else None."""
    calls = []                                     # (key, result text, index of the result message)
    pending = {}
    for index, message in enumerate(messages or ()):
        if not isinstance(message, dict):
            continue
        if message.get('role') == 'assistant':
            for call in message.get('tool_calls') or ():
                key = _key(call)
                if key is not None and isinstance(call, dict):
                    pending[call.get('id')] = key
        elif message.get('role') == 'tool':
            key = pending.pop(message.get('tool_call_id'), None)
            content = message.get('content')
            text = content if isinstance(content, str) else json.dumps(content, ensure_ascii=False)[:2000]
            if key is not None:
                calls.append((key, text, index))
    if not calls:
        return None
    last_key, last_text, last_index = calls[-1]
    if last_index != len(messages) - 1 and not all(m.get('role') == 'tool' for m in messages[last_index:] if isinstance(m, dict)):
        return None                                # the newest step is not a tool result: nothing to say now
    recent = calls[-WINDOW:]
    same = [text for key, text, _ in recent if key == last_key]
    if len(same) >= SAME_CALL and len(set(item[:4000] for item in same)) == 1:
        return NOTE % (len(same), last_key[0]), last_index
    run = 0
    for key, text, _ in reversed(calls):
        if key[0] != last_key[0] or not _failed(text):
            break
        run += 1
    if run >= SAME_FAILURE:
        return FAIL_NOTE % (last_key[0], run), last_index
    return None


def request_view(messages):
    """The messages with the note added to the newest tool result, or the same list when there is no circle."""
    found = circles(messages)
    if found is None:
        return messages
    note, index = found
    out = list(messages)
    message = dict(out[index])
    content = message.get('content')
    if isinstance(content, str):
        message['content'] = content + note
    elif isinstance(content, list):
        message['content'] = list(content) + [{'type': 'text', 'text': note}]
    else:
        return messages
    out[index] = message
    return out
