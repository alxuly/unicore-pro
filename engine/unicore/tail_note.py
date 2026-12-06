"""Notes that change during a session go next to the person's latest message, never into the system prompt (6.12, a
friend's review: a local server reuses its cache only for a byte-identical prefix, so a growing counter in the system
prompt made llama.cpp read the whole conversation again on every message — ~200 s at 1M; now only what follows the
person's latest message is read again).

attach(messages, text) → a new list (the history is not changed): the text is added to the person's latest message
(tool results stay exactly what the tools returned); with no message of the person, a system note is not changed.
"""


def attach(messages, text):
    if not text or not messages:
        return messages
    index = next((i for i in range(len(messages) - 1, 0, -1)
                  if isinstance(messages[i], dict) and messages[i].get('role') == 'user'), None)
    if index is None:
        return messages
    view = list(messages)
    last = view[index]
    if isinstance(last.get('content'), str):
        view[index] = dict(last, content=last['content'] + '\n\n' + text)
    elif isinstance(last.get('content'), list):
        view[index] = dict(last, content=list(last['content']) + [{'type': 'text', 'text': text}])
    else:
        return messages
    return view
