"""The office's executors under the input, the way Claude Code shows its agents.

While the office works, every executor has one line: what it is, what it is doing right now in plain words
(«правит calc.py», «ищет «add»»), how many steps and how long. ↓ from the input moves onto that list, ↑/↓ choose,
Enter (or a click) opens the executor: its task, every step it took with the result, and what it reported. The
list stays reachable after the answer too: ↓ in the empty input brings it back until the next message.

Display only. The lines come from the office lanes (ultra_lanes.LaneBoard) and from each executor's own session
history in the session store — local data the person may see. Nothing here talks to a model or runs a tool.
"""
import json
import time

from .terminal_ui import cells, clean, fit

READ_EVERY = 0.7                  # seconds between reads of one executor's history
STEPS_SHOWN = 60
ICONS = {'run': '◐', 'ok': '✓', 'done': '✓', 'warn': '?', 'fail': '✗'}
NOW = {'Чтение': 'читает', 'Список файлов': 'смотрит файлы', 'Поиск': 'ищет', 'Правка': 'правит',
       'Новый файл': 'создаёт', 'Перезапись файла': 'перезаписывает', 'Команда': 'запускает',
       'Фоновая команда': 'запускает в фоне', 'Вывод фоновой команды': 'смотрит вывод', 'Веб-страница': 'читает страницу',
       'Поиск в сети': 'ищет в сети', 'История': 'перечитывает историю', 'План': 'обновляет план'}


# ------------------------------------------------------------------ what one executor did

def _messages(tui, ident, limit=160):
    store = getattr(getattr(tui, 'agent', None), 'store', None)
    if store is None:
        return []
    try:
        with store._lock:
            rows = store._db.execute('SELECT body FROM v2_messages WHERE session_id=? ORDER BY seq DESC LIMIT ?',
                                     (ident, limit)).fetchall()
    except Exception:  # noqa: BLE001 - display only
        return []
    out = []
    for (body,) in reversed(rows):
        try:
            out.append(json.loads(body))
        except (TypeError, ValueError):
            pass
    return out


def history(tui, ident):
    """{'steps': [(mark, line)], 'running': line or '', 'report': text} of one executor, read at most every
    READ_EVERY seconds."""
    cache = tui.__dict__.setdefault('_agent_reads', {})
    hit = cache.get(ident)
    now = time.monotonic()
    if hit is not None and now - hit[0] < READ_EVERY:
        return hit[1]
    from .tool_labels import intent_line, result_mark
    messages = _messages(tui, ident)
    results = {m.get('tool_call_id'): m.get('content') for m in messages if m.get('role') == 'tool'}
    steps, running, report = [], '', ''
    for message in messages:
        if message.get('role') != 'assistant':
            continue
        calls = message.get('tool_calls') or []
        for call in calls:
            function = call.get('function') if isinstance(call, dict) else None
            if not isinstance(function, dict):
                continue
            try:
                arguments = json.loads(function.get('arguments') or '{}')
            except (TypeError, ValueError):
                arguments = {}
            line = clean(intent_line(function.get('name'), arguments)[0])
            if call.get('id') in results:
                mark = result_mark(results[call.get('id')])
                failed, extra = mark.startswith(' ✗'), mark[2:].strip()
                steps.append(('✗' if failed else '✓', line + ((' — ' if failed else ' ') + extra if extra else '')))
            else:
                steps.append(('◐', line))
                running = line
        content = message.get('content')
        if not calls and isinstance(content, str) and content.strip():
            report = clean(content).strip()
    value = {'steps': steps[-STEPS_SHOWN:], 'count': len(steps), 'running': running, 'report': report}
    cache[ident] = (now, value)
    return value


def doing(line):
    """«Правка · calc.py» → «правит calc.py»: a step as what the executor does right now."""
    verb, _, rest = line.partition(' · ')
    word = NOW.get(verb)
    if word is None:
        return line[:1].lower() + line[1:] if line else ''
    return word + (' ' + rest if rest else '')


def _plural(number, forms):
    tail = number % 100
    if 11 <= tail <= 14:
        return forms[2]
    return forms[0] if number % 10 == 1 else forms[1] if 2 <= number % 10 <= 4 else forms[2]


def steps_text(count):
    return '%d %s' % (count, _plural(count, ('шаг', 'шага', 'шагов')))


def clock(seconds):
    seconds = max(0, int(seconds))
    return '%d с' % seconds if seconds < 60 else '%d:%02d' % (seconds // 60, seconds % 60)


# ------------------------------------------------------------------ the list under the input

def board(tui):
    """The lanes of the current (or just finished) turn, oldest first; [] when the office did not work in it."""
    lanes = tui.__dict__.get('_lanes')
    if lanes is None or not lanes.lanes or lanes.turn != getattr(tui, '_turn_started', None):
        return []
    return list(lanes.lanes.items())


def available(tui):
    return bool(board(tui))


def focused(tui):
    at = tui.__dict__.get('_agents_at')
    rows = board(tui)
    if at is None or not rows:
        return None
    return min(at, len(rows) - 1)


def visible(tui):
    return bool(getattr(tui.state, 'busy', False)) or focused(tui) is not None


def status(tui, ident, lane):
    """What one executor is doing now, or how it ended — short and in plain words."""
    seen = history(tui, ident)
    if lane['tone'] == 'run':
        if seen['running']:
            return doing(seen['running'])
        if not seen['count']:
            return 'знакомится с задачей'
        return 'думает над следующим шагом'
    state = lane['state']
    if state == 'лимит шагов':
        return 'упёрся в лимит шагов' + (' · прислал, что успел' if seen['report'] else '')
    report = seen['report'].split('\n', 1)[0].strip(' #*-') if lane['tone'] in ('ok', 'done') else ''
    if report.startswith('[Лимит шагов'):
        report = ''
    return state + (' · ' + report if report else '')


def _tree_room(tui):
    """Two lines per executor (name, then «╰ what it does») when the window is tall enough, else one."""
    try:
        size = tui.app.output.get_size()
    except Exception:  # noqa: BLE001 - tests and the first frame
        return True
    return size.rows >= 30 and size.columns >= 60


def rows(tui, width):
    """Fragment rows in the shape of Claude Code's agent workflow (29.11):

        ◐ Workflow · 3 агента · 1 из 3 готово                      ↓ — посмотреть
        ├─ 1 Исполнитель  calc.py                    5 шагов · 1:12
        │  ╰ правит calc.py
        └─ 2 Проверяющий  tests                      ✓ 3 шага · 0:40
           ╰ Готово · тесты проходят

    The newest 5 executors (the chosen one always among them); one line each on a small window."""
    lanes = board(tui)
    if not lanes:
        return []
    at = focused(tui)
    finished = sum(lane['tone'] in ('ok', 'done') for _, lane in lanes)
    failed = sum(lane['tone'] == 'fail' for _, lane in lanes)
    running = sum(lane['tone'] == 'run' for _, lane in lanes)
    now = time.monotonic()
    spinner = '◐◓◑◒'[int(now * 4) % 4] if running else ('✓' if not failed else '!')
    head = ' ' + spinner + ' Workflow · ' + str(len(lanes)) + ' ' + _plural(len(lanes), ('агент', 'агента', 'агентов'))
    head += (' · ' + str(finished) + ' из ' + str(len(lanes)) + ' готово') if running or failed else ' · все готовы'
    if failed:
        head += ' · ' + str(failed) + ' ' + _plural(failed, ('остановился', 'остановились', 'остановились'))
    # 2.12 «нельзя посмотреть, что делают агенты»: on a tall window the tree is open from the start.
    expanded = at is not None or tui.__dict__.get('_agents_open', _tree_room(tui))
    toggle = _toggler(tui)
    if not expanded:
        # Folded (the default): one line — who works and how far, like Claude Code's «N agents» before ctrl+o.
        hint = ' Ctrl+O — развернуть '
        chips = []
        for _, lane in lanes:
            mark = {'ok': '✓', 'done': '✓', 'fail': '✗', 'run': '◐'}.get(lane['tone'], '·')
            chips.append(_role(lane) + ' ' + mark)
        room = max(0, width - cells(head) - cells(hint) - 4)
        summary = fit('  ' + ' · '.join(chips), room).rstrip() if room > 8 else ''
        gap = max(1, width - cells(head) - cells(summary) - cells(hint))
        return [[('class:agents.head', head, toggle), ('class:agents.right', summary, toggle),
                 ('class:agents.pad', ' ' * gap, toggle), ('class:agents.hint', hint, toggle)]]
    hint = ('↑↓ выбрать · Enter — открыть · Esc — к вводу ' if at is not None else '↓ — выбрать · Ctrl+O — свернуть ')
    out = [[('class:agents.head', head, toggle), ('class:agents.pad', ' ' * max(1, width - cells(head) - cells(hint)), toggle),
            ('class:agents.hint', hint, toggle)]]
    shown = 5
    start = 0
    if len(lanes) > shown:
        start = len(lanes) - shown if at is None else min(max(0, at - 2), len(lanes) - shown)
    tall = _tree_room(tui)
    role_width = max(cells(_role(lane)) for _, lane in lanes)
    stop = min(len(lanes), start + shown)
    if start:
        out.append([('class:agents.sep', ' ├─ '), ('class:agents.right', '… ещё ' + str(start) + ' выше')])
    for index in range(start, stop):
        ident, lane = lanes[index]
        chosen = index == at
        last = index == len(lanes) - 1
        seen = history(tui, ident)
        seconds = (lane.get('ended') or now) - lane.get('started', now)
        done_mark = {'ok': '✓ ', 'done': '✓ ', 'fail': '✗ '}.get(lane['tone'], '')
        right = ' ' + done_mark + (steps_text(seen['count']) + ' · ' if seen['count'] else '') + clock(seconds) + ' '
        branch = ' └─ ' if last else ' ├─ '
        name = _role(lane).ljust(role_width) + '  '
        target = fit(lane['lane'] or '—', min(30, max(10, width // 4))).rstrip()
        what = status(tui, ident, lane)
        handler = _clicker(tui, index)
        tone = lane['tone']
        mark = 'class:agents.' + ('sel' if chosen else 'mark.' + tone)
        if tall:
            gap = max(1, width - cells(branch) - cells(name) - cells(target) - cells(right))
            out.append([('class:agents.sep', branch, handler),
                        ('class:agents.' + ('sel' if chosen else 'role'), name, handler),
                        ('class:agents.' + ('sel' if chosen else 'target'), target, handler),
                        ('class:agents.' + ('sel' if chosen else 'pad'), ' ' * gap, handler),
                        ('class:agents.' + ('sel' if chosen else 'right'), right, handler)])
            stem = '    ' if last else ' │  '
            icon = ICONS.get(tone, '·') + ' ' if tone == 'run' else ''
            line = fit(icon + what, max(6, width - cells(stem) - 4)).rstrip()
            out.append([('class:agents.sep', stem, handler), (mark, '╰ ', handler),
                        ('class:agents.' + ('sel' if chosen else 'now.' + tone), line, handler)])
        else:
            room = max(6, width - cells(branch) - cells(name) - cells(target) - 4 - cells(right))
            short = fit(what, room).rstrip()
            gap = max(1, width - cells(branch) - cells(name) - cells(target) - 3 - cells(short) - cells(right))
            out.append([('class:agents.sep', branch, handler),
                        ('class:agents.' + ('sel' if chosen else 'role'), name, handler),
                        ('class:agents.' + ('sel' if chosen else 'target'), target, handler),
                        ('class:agents.' + ('sel' if chosen else 'sep'), ' · ', handler),
                        ('class:agents.' + ('sel' if chosen else 'now.' + tone), short, handler),
                        ('class:agents.' + ('sel' if chosen else 'pad'), ' ' * gap, handler),
                        ('class:agents.' + ('sel' if chosen else 'right'), right, handler)])
    if stop < len(lanes):
        out.append([('class:agents.sep', ' └─ '), ('class:agents.right', '… ещё ' + str(len(lanes) - stop) + ' ниже')])
    return out


def _role(lane):
    from .ultra_lanes import ROLE_LABELS
    return str(lane.get('number', '')) + ' ' + ROLE_LABELS.get(lane['role'], 'Исполнитель')


def toggle(tui):
    """Ctrl+O or a click on the head line: the office's tree unfolds / folds."""
    tui._agents_open = not tui.__dict__.get('_agents_open', _tree_room(tui))
    if not tui._agents_open:
        tui._agents_at = None
    tui.app.invalidate()


def _toggler(tui):
    def handler(mouse_event):
        from prompt_toolkit.mouse_events import MouseEventType
        if mouse_event.event_type != MouseEventType.MOUSE_UP:
            return NotImplemented
        toggle(tui)
        return None
    return handler


def _clicker(tui, index):
    def handler(mouse_event):
        from prompt_toolkit.mouse_events import MouseEventType
        if mouse_event.event_type != MouseEventType.MOUSE_UP:
            return NotImplemented
        tui._agents_at = index
        open_detail(tui, index)
        return None
    return handler


def height(tui):
    return len(rows(tui, 80)) if visible(tui) else 0


# ------------------------------------------------------------------ keys

def bind(tui, keys, editor_focus):
    """↓ at the bottom of the input onto the list; ↑/↓, Enter, Esc on it. Registered after the input's own arrows,
    so these win while they apply."""
    from prompt_toolkit.filters import Condition

    def at_bottom():
        document = tui.editor.buffer.document
        return (document.cursor_position_row >= document.line_count - 1 and tui.__dict__.get('_prompt_at') is None
                and tui.editor.buffer.complete_state is None)
    enter_list = editor_focus & Condition(lambda: focused(tui) is None and available(tui) and at_bottom())
    on_list = editor_focus & Condition(lambda: focused(tui) is not None)

    @keys.add('down', filter=enter_list)
    def to_list(event):
        tui._agents_at = 0
        tui._agents_open = True
        tui.app.invalidate()

    @keys.add('down', filter=on_list)
    def next_agent(event):
        tui._agents_at = min(focused(tui) + 1, len(board(tui)) - 1)

    @keys.add('up', filter=on_list)
    def previous_agent(event):
        at = focused(tui)
        tui._agents_at = at - 1 if at else None

    @keys.add('enter', filter=on_list)
    def open_agent(event):
        open_detail(tui, focused(tui))

    @keys.add('escape', filter=on_list)
    def leave_list(event):
        tui._agents_at = None

    def typed(_buffer):
        tui._agents_at = None          # typing goes on in the input: the list lets go
    tui.editor.buffer.on_text_changed += typed


# ------------------------------------------------------------------ one executor, opened

def detail_lines(tui, ident, lane):
    """(style, text) lines of the opened executor."""
    seen = history(tui, ident)
    child = getattr(tui.state, 'children', {}).get(ident, {})
    now = time.monotonic()
    seconds = (lane.get('ended') or now) - lane.get('started', now)
    lines = [('title', _role(lane) + (' · ' + lane['lane'] if lane['lane'] else '')),
             ('state.' + lane['tone'], ICONS.get(lane['tone'], '·') + ' ' + status(tui, ident, lane) + ' · '
              + clock(seconds) + (' · ' + steps_text(seen['count']) if seen['count'] else '')
              + (' · ' + child['who'] if child.get('who') and child.get('who') != 'исполнитель' else '')),
             ('', '')]
    goal = clean(child.get('goal', '')).strip()
    if goal:
        lines += [('head', 'Задача')] + [('body', '  ' + part) for part in goal.split('\n') if part.strip()] + [('', '')]
    lines.append(('head', 'Шаги' + (' · ' + str(seen['count']) if seen['count'] else '')))
    if seen['steps']:
        if seen['count'] > len(seen['steps']):
            lines.append(('dim', '  … ещё ' + str(seen['count'] - len(seen['steps'])) + ' раньше'))
        from .transcript_style import step_line
        for mark, line in seen['steps']:
            lines.append(('step.' + {'✓': 'ok', '✗': 'fail'}.get(mark, 'run'), step_line(mark, line)))
    else:
        lines.append(('dim', '  ещё ни одного — читает задачу'))
    if seen['report']:
        lines += [('', ''), ('head', 'Итог' if lane['tone'] != 'run' else 'Последнее, что написал')]
        lines += [('body', '  ' + part) for part in seen['report'].split('\n')]
    return lines


class _DetailLexer:
    def __init__(self, panel):
        self.panel = panel

    def lex_document(self, document):
        styles = self.panel.styles

        def get_line(number):
            text = document.lines[number] if number < len(document.lines) else ''
            style = styles[number] if number < len(styles) else ''
            return [('class:agent.' + style if style else '', text)]
        return get_line

    def invalidation_hash(self):
        return id(self.panel.styles)


class _Detail:
    def __init__(self, tui, ident):
        self.tui, self.ident, self.styles, self.text, self.dialog = tui, ident, [], None, None

    def lane(self):
        lanes = dict(board(self.tui))
        return lanes.get(self.ident)

    def refresh(self):
        lane = self.lane()
        if lane is None or self.text is None:
            return
        lines = detail_lines(self.tui, self.ident, lane)
        text = '\n'.join(line for _, line in lines)
        if text != self.text.text:
            self.styles = [style for style, _ in lines]
            position = self.text.buffer.cursor_position
            follow = bool(self.text.text) and position >= len(self.text.text) - 1     # at the end: follow new steps
            self.text.text = text
            self.text.buffer.cursor_position = len(text) if follow else min(position, len(text))

    def tick(self):
        if self.tui.picker is not self.dialog:
            return
        self.refresh()
        self.tui.app.invalidate()
        loop = getattr(self.tui, 'loop', None)
        if loop is not None and not loop.is_closed():
            loop.call_later(READ_EVERY, self.tick)


def open_detail(tui, index):
    lanes = board(tui)
    if index is None or not lanes or tui.pending is not None or tui.picker is not None:
        return False
    ident, lane = lanes[min(index, len(lanes) - 1)]
    from prompt_toolkit.widgets import TextArea
    from prompt_toolkit.layout.dimension import Dimension
    from .tui import dialog
    panel = _Detail(tui, ident)

    def tall():
        rows_ = tui.app.output.get_size().rows if hasattr(tui, 'app') else 40
        room = max(6, rows_ - 10)
        wanted = (panel.text.text.count('\n') + 2) if panel.text is not None else 12
        return Dimension(min=min(6, room), preferred=min(room, wanted), max=room)
    panel.text = TextArea(read_only=True, scrollbar=True, wrap_lines=True, focusable=True, lexer=_DetailLexer(panel),
                          height=tall)
    panel.refresh()
    panel.dialog = dialog(title='Исполнитель ' + str(lane.get('number', '')), body=panel.text, preferred_width=100,
                          with_background=False)
    tui.picker_kind = 'agent'
    tui.picker = panel.dialog
    tui._picker_floats = panel.dialog
    tui.app.layout.focus(panel.text)
    panel.tick()
    tui.app.invalidate()
    return True


def styles(rgb_text, rgb_dim, accent, bg, blend, ok, bad, dlg_bg, dlg_text):
    """Style rules for the list and the opened executor (merged into tui._build_style)."""
    select = blend('background', 'accent', 0.24)
    return {
        'agents.head': f'{accent} bold', 'agents.hint': rgb_dim, 'agents.pad': '', 'agents.role': rgb_text,
        'agents.target': f'{rgb_text} bold', 'agents.sep': rgb_dim, 'agents.right': rgb_dim,
        'agents.mark.run': accent, 'agents.mark.ok': ok, 'agents.mark.done': ok, 'agents.mark.warn': rgb_dim,
        'agents.mark.fail': bad,
        'agents.now.run': rgb_text, 'agents.now.ok': rgb_dim, 'agents.now.done': rgb_dim, 'agents.now.warn': rgb_dim,
        'agents.now.fail': bad,
        'agents.sel': f'bg:{select} {rgb_text}',
        'agent.title': f'bg:{dlg_bg} {accent} bold', 'agent.head': f'bg:{dlg_bg} {dlg_text} bold',
        'agent.body': f'bg:{dlg_bg} {dlg_text}', 'agent.dim': f'bg:{dlg_bg} {rgb_dim}',
        'agent.state.run': f'bg:{dlg_bg} {accent}', 'agent.state.ok': f'bg:{dlg_bg} {ok}',
        'agent.state.done': f'bg:{dlg_bg} {ok}', 'agent.state.warn': f'bg:{dlg_bg} {rgb_dim}',
        'agent.state.fail': f'bg:{dlg_bg} {bad}',
        'agent.step.ok': f'bg:{dlg_bg} {dlg_text}', 'agent.step.fail': f'bg:{dlg_bg} {bad}',
        'agent.step.run': f'bg:{dlg_bg} {accent}',
    }
