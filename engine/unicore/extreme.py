"""/extreme — the most out of the model by working smarter, not longer (3.12).

RAGE (rage.py) buys quality with size: the longest answers, long waits, 120 steps. EXTREME is about how the work is
done, and it costs little: a switch (settings.json 'extreme', kept between starts), shown next to RAGE.

Context
- Old bulky tool results leave the request: outputs older than the last KEEP_RECENT results and longer than
  BULKY characters are cut to their head and tail with a note (the model calls the tool again when it needs them).
  Request-only: the saved history keeps everything (/rewind, the reviewer and the journal see the full outputs).
- Compaction starts earlier: at EARLY_COMPACT % of the window unless the person set a lower threshold (or turned it
  off: that stays off).
Memory
- The memory block is anchored next to the latest message sooner (anchor_share ANCHOR_SHARE instead of the
  default), so long sessions keep what was learned in view.
- The background review reads every turn with typed words, not only turns with tools, praise or corrections.
Work
- A request-only note: consult memory and skills first, batch independent read-only tool calls in one reply,
  search before reading, read the needed ranges, never re-read an unchanged file, verify with targeted checks,
  answer briefly. Fewer requests: each request resends the whole context.
Permissions are not touched.
"""
from __future__ import annotations

KEEP_RECENT = 6          # the newest tool results stay whole
BULKY = 1600             # characters: a longer old result is cut
HEAD, TAIL = 500, 300    # what stays of a cut result
EARLY_COMPACT = 60       # % of the window
ANCHOR_SHARE = 0.2       # share of the window from which memory is anchored next to the latest message

NOTE = """# EXTREME MODE — work at full efficiency (fewer requests, cleaner context, better memory use)
- First check what you already know: the memory block above, memory_search for this task's keywords, skill_view
  for a matching skill. Follow the project's recorded conventions and commands.
- Plan the minimal set of steps. Put independent read-only tool calls (search, read, list) into ONE reply —
  every extra request resends the whole context.
- Search before reading; read only the ranges you need; never re-read a file you have not changed since reading.
- Change code with precise edits, then verify with the narrowest check that proves it (the affected tests, the
  build), and fix until it passes. No speculative rewrites.
- When you learn something durable (a command that works, a convention, a pitfall), save it to memory once.
- Answer briefly: the result, how it was verified, what is left."""


def is_on() -> bool:
    from . import runtime_settings
    return bool(runtime_settings.get('extreme'))


def note(_profile=None):
    return NOTE if is_on() else None


def threshold(configured):
    """The compaction threshold to use: earlier in EXTREME, never on when the person turned it off."""
    if configured is None or not is_on():
        return configured
    return min(int(configured), EARLY_COMPACT)


def anchor_share(default):
    return min(default, ANCHOR_SHARE) if is_on() else default


def _text(message):
    content = message.get('content')
    return content if isinstance(content, str) else None


def elide(messages):
    """The request view with old bulky tool results cut to head and tail; the same list when nothing changes."""
    if not is_on():
        return messages
    tools = [index for index, message in enumerate(messages) if message.get('role') == 'tool']
    old = tools[:-KEEP_RECENT] if len(tools) > KEEP_RECENT else []
    changed = None
    for index in old:
        text = _text(messages[index])
        if text is None or len(text) <= BULKY:
            continue
        if changed is None:
            changed = list(messages)
        hidden = len(text) - HEAD - TAIL
        changed[index] = dict(messages[index], content=text[:HEAD] + '\n…[EXTREME: ' + str(hidden) + ' символов старого '
                              'вывода убраны из запроса ради контекста; вызовите инструмент снова, если они нужны]…\n'
                              + text[-TAIL:])
    return changed if changed is not None else messages


def badge(_tui=None):
    return ' EXTREME ' if is_on() else None


def command(tui, arguments: str) -> bool:
    from . import runtime_settings
    word = (arguments or '').strip().lower()
    if word in ('', 'toggle'):
        target = not is_on()
    elif word in ('on', 'вкл', '1'):
        target = True
    elif word in ('off', 'выкл', '0'):
        target = False
    else:
        tui.notice('/extreme — включить или выключить; /extreme on · /extreme off.')
        return False
    try:
        runtime_settings.set_value('extreme', target)
    except (ValueError, OSError) as exc:
        tui.notice('EXTREME не переключён: ' + str(exc))
        return False
    if target:
        tui.notice('EXTREME включён: старые большие выводы инструментов убираются из запроса (история целиком на месте), '
                   'сжатие начинается с ' + str(EARLY_COMPACT) + '% окна, память держится рядом с последним сообщением, '
                   'разбор после ответа читает каждый ход, а модель работает экономно: сначала память и навыки, '
                   'независимые чтения одним ходом, точечные правки и проверки. Разрешения не меняются. Вместе с /rage '
                   'тоже можно. /extreme — выключить.')
    else:
        tui.notice('EXTREME выключен.')
    app = getattr(tui, 'app', None)
    if app is not None:
        app.invalidate()
    return True
