"""Show a resumed session's conversation on screen, as it looked: your messages, the answers, the steps.

Only what was already stored is drawn; nothing is sent to the model. Internal notes the interface added
to the model's context (imports, reminders, tool output) are not shown as "your" words.
"""
import json

from .transcript_style import strip_bold

MARKER = 'NEXT EXPLICIT USER TASK (takes precedence over archive):\n'
INTERNAL = ('Note from [unicore]', '[unicore] note', 'SYSTEM NOTE', '<system', 'Context summary', 'CONTEXT SUMMARY')
SHOWN = 80          # messages (the newest); older ones stay in /history and export


def _text(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return '\n'.join(part.get('text', '') for part in content if isinstance(part, dict) and part.get('type') == 'text')
    return ''


VERBS = {'write_file': 'Новый файл', 'edit_file': 'Правка', 'read_file': 'Чтение', 'run_command': 'Команда',
         'list_files': 'Список файлов', 'search': 'Поиск', 'grep': 'Поиск', 'glob': 'Поиск файлов',
         'web_search': 'Поиск в сети', 'web_fetch': 'Страница', 'delegate_tasks': 'Исполнители'}
QUIET = ('update_plan', 'memory', 'user_model_update', 'self_rules', 'skill_manage')


def _step(call, results=None):
    """The step line of a stored tool call, in the look of a live one: ✓ or ✗ from its stored result."""
    function = call.get('function') or {}
    name = function.get('name') or '?'
    if name in QUIET:
        return None
    try:
        args = json.loads(function.get('arguments') or '{}')
    except ValueError:
        args = {}
    target = ''
    if isinstance(args, dict):
        for key in ('path', 'command', 'query', 'pattern', 'url', 'goal'):
            if isinstance(args.get(key), str) and args[key].strip():
                target = ' '.join(args[key].split())[:70]
                break
    line = VERBS.get(name, name) + (' · ' + target if target else '')
    result = (results or {}).get(call.get('id'))
    if result is None:
        return '  ▸ ' + line                      # no stored outcome: the neutral look
    from .tool_labels import result_mark
    from .transcript_style import step_line
    mark = result_mark(result)
    detail = mark[2:].strip()
    return step_line('✓' if mark.startswith(' ✓') else '✗', line, (' · ' + detail.lstrip('· ')) if detail else '')


def lines(messages, marks=None):
    """The transcript text of stored messages (newest SHOWN), plus how many were left out.
    `marks` (a set) receives the indexes of the lines that are steps, not text."""
    results = {m.get('tool_call_id'): _text(m.get('content')) for m in messages
               if isinstance(m, dict) and m.get('role') == 'tool' and m.get('tool_call_id')}
    visible = [m for m in messages if isinstance(m, dict) and m.get('role') in ('user', 'assistant')]
    skipped = max(0, len(visible) - SHOWN)
    out, labelled = [], False
    for message in visible[skipped:]:
        text = _text(message.get('content')).strip()
        if message['role'] == 'assistant':
            text = strip_bold(text)
        if message['role'] == 'user':
            if MARKER in text:
                text = text.split(MARKER, 1)[1].strip()
            if not text or text.startswith(INTERNAL):
                continue
            if out and out[-1] != '':
                out.append('')
            out.append('Вы › ' + text.replace('\n', '\n     '))
            out.append('')
            labelled = False
            continue
        steps = [step for step in (_step(call, results) for call in message.get('tool_calls') or () if isinstance(call, dict)) if step]
        if text:
            if not labelled:
                out.append('[unicore] › ' + text)
                labelled = True
            else:
                if out and out[-1] != '':
                    out.append('')
                out.append(text)
        elif steps and not labelled:
            out.append('[unicore] › ')
            labelled = True
        if marks is not None:
            marks.update(range(len(out), len(out) + len(steps)))
        out.extend(steps)
    return out, skipped


def replay(tui, messages, session_id):
    note = getattr(getattr(tui, 'args', None), '_resume_model_note', None)
    if note:
        tui.args._resume_model_note = None
    marks = set()
    body, skipped = lines(messages, marks)
    if not body:
        return False
    head = '◆ Продолжение сессии ' + str(session_id)[:12] + (' · показаны последние сообщения, всего скрыто: ' + str(skipped)
                                                            if skipped else '') + ' · модель не вызывалась' + (
        '\n◆ Сессия открыта на своей модели: ' + note + ' (с ней она создана). Сменить: /models — разговор перейдёт в новую сессию.' if note else '')
    tui.state.gap(1)
    tui.state.append(head + '\n', note=True)
    tui.state.gap(1)
    while body and not body[-1]:
        body.pop()
    run, drawn = [], None
    for number, line in enumerate(body + [None]):          # runs of step lines carry the interface's mark
        mine = number in marks
        if line is None or (run and mine != drawn):
            tui.state.append('\n'.join(run) + '\n', ui=bool(drawn))
            run = []
        if line is not None:
            run.append(line)
            drawn = mine
    tui.state.gap(1)
    tui._refresh_transcript()
    return True
