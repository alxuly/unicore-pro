"""The first screen: the big UNICORE letters, what is connected (model, project, memory), how to go on, what to type.

A panel above the dialogue while the session has no conversation yet; it disappears with the first message. It is
drawn, not written into the dialogue: nothing of it is copied, exported or sent to the model. When an earlier
session of this project exists, Enter in the still-empty input opens it (the /resume preview).
"""
import datetime
import os
import threading

from .terminal_ui import cells

LETTERS = {
    'U': ('██╗   ██╗', '██║   ██║', '██║   ██║', '██║   ██║', '╚██████╔╝', ' ╚═════╝ '),
    'N': ('███╗   ██╗', '████╗  ██║', '██╔██╗ ██║', '██║╚██╗██║', '██║ ╚████║', '╚═╝  ╚═══╝'),
    'I': ('██╗', '██║', '██║', '██║', '██║', '╚═╝'),
    'C': (' ██████╗', '██╔════╝', '██║     ', '██║     ', '╚██████╗', ' ╚═════╝'),
    'O': (' ██████╗ ', '██╔═══██╗', '██║   ██║', '██║   ██║', '╚██████╔╝', ' ╚═════╝ '),
    'R': ('██████╗ ', '██╔══██╗', '██████╔╝', '██╔══██╗', '██║  ██║', '╚═╝  ╚═╝'),
    'E': ('███████╗', '██╔════╝', '█████╗  ', '██╔══╝  ', '███████╗', '╚══════╝'),
}
BANNER = tuple(''.join(LETTERS[ch][row] for ch in 'UNICORE') for row in range(6))
BANNER_WIDTH = cells(BANNER[0])
EXAMPLES = ('Почему падают тесты?', 'Объясни, как устроен проект', 'Найди и исправь ошибку в …')


# ------------------------------------------------------------------------------------------------ data

def last_session(tui):
    """(title, when, messages) of the newest earlier session with a conversation, or None. Cached per run."""
    if '_last_session' in tui.__dict__:
        return tui._last_session
    found = None
    try:
        store = getattr(tui.agent, 'store', None)
        if store is not None:
            from .session_catalog import discover_sessions
            from .sessions_picker import titles, _when
            state = store.path.parent
            rows = [row for row in discover_sessions(state, project=tui.project, limit=8).rows
                    if row.session_id != tui.session_id and row.selection is not None]
            names = titles(state, [row.session_id for row in rows])
            for row in rows:
                title, count = names.get(row.session_id, ('', 0))
                if count:
                    when, day = _when(row.updated_at, datetime.date.today())
                    found = (title, (day.lower() + ', ' + when) if day in ('Сегодня', 'Вчера') else when, count)
                    break
    except Exception:  # noqa: BLE001 - the first screen never fails because of the catalog
        found = None
    tui._last_session = found
    return found


def can_continue(tui):
    """Enter in an empty input on the first screen opens the latest earlier session."""
    if tui.agent is None or tui.state.busy or tui.pending is not None or tui.picker is not None:
        return False
    if tui.__dict__.get('_turns_sent') or tui._message_count() != 1:
        return False                 # this session already has a conversation (also after /clear or a resume)
    blocker = getattr(tui, 'navigation_blocker', None)
    if callable(blocker) and blocker():
        return False
    return last_session(tui) is not None


def _git_facts(tui):
    """(inside git, branch) — two cheap calls off the interface thread; None until known."""
    facts = tui.__dict__.get('_welcome_git')
    if facts is not None:
        return facts if facts != 'pending' else None
    tui._welcome_git = 'pending'

    def work():
        try:
            from .changes_view import _run
            inside, _ = _run(tui.project, ['rev-parse', '--is-inside-work-tree'], check=False, timeout=2)
            branch = ''
            if inside.strip() == 'true':
                branch, _ = _run(tui.project, ['symbolic-ref', '--short', '-q', 'HEAD'], check=False, timeout=2)
            tui._welcome_git = (inside.strip() == 'true', branch.strip())
        except Exception:  # noqa: BLE001
            tui._welcome_git = (None, '')
        dispatch = getattr(tui, '_dispatch', None)
        if callable(dispatch) and hasattr(tui, 'app'):
            dispatch(tui.app.invalidate)
    threading.Thread(target=work, name='unicore-welcome-git', daemon=True).start()
    return None


def visible(tui):
    """While the session has no conversation: no message sent, none replayed, no answer on screen."""
    if tui.__dict__.get('_turns_sent') or not hasattr(tui, 'app'):
        return False
    text = tui.state.transcript
    if 'Вы › ' in text or '[unicore] › ' in text or '◆ Продолжение сессии' in text:
        return False
    return True


# ------------------------------------------------------------------------------------------------ drawing

def _palette(tui):
    p = tui.ui.palette

    def rgb(value):
        return [int(v) for v in value.split(';')]

    def mix(a, b, share):
        a, b = rgb(p[a]), rgb(p[b])
        return '#' + ''.join(f'{round(x + (y - x) * share):02x}' for x, y in zip(a, b))
    hexed = {key: mix(key, key, 0) for key in ('background', 'text', 'accent', 'dim')}
    return hexed, mix


def _card(width, rows, border, fill):
    """A box of `width` cells: [(style, text), ...] per content row; returns a list of fragment rows."""
    inner = width - 4
    top = [(border, '╭' + '─' * (width - 2) + '╮')]
    bottom = [(border, '╰' + '─' * (width - 2) + '╯')]
    body = []
    for row in rows:
        used = sum(cells(text) for _, text in row)
        if used > inner:
            row, used = _cut(row, inner), inner
        body.append([(border, '│'), (fill, ' ')] + [(fill + ' ' + style, text) for style, text in row]
                    + [(fill, ' ' * (inner - used) + ' '), (border, '│')])
    return [top] + body + [bottom]


def _cut(row, room):
    out, used = [], 0
    for style, text in row:
        if used >= room:
            break
        piece = text
        while cells(piece) > room - used:
            piece = piece[:-1]
        if piece != text and piece:
            piece = piece[:-1] + '…'
        out.append((style, piece))
        used += cells(piece)
    return out


CHROME_ROWS = 11      # top bar with its edges, the strip, the input with its frame, the bottom line, one dialogue row


def _layout(tui):
    """The richest variant of the first screen that fits the window: big letters and cards are the first to go.
    What a command printed into the still-empty dialogue (/status, /help) keeps its rows: the screen shrinks for
    it, and steps aside entirely when the two do not fit together."""
    size = tui.app.output.get_size()
    width = max(20, min(size.columns - 8, 118))
    printed = tui.state.transcript.strip('\n')
    needed = min(printed.count('\n') + 2, size.rows) if printed else 0
    room = max(0, size.rows - CHROME_ROWS - needed)
    # The big letters stay as long as they fit: the cards, the examples and the keys give way first.
    variants = ((True, True, True, True), (True, False, True, True), (True, False, False, True), (True, False, False, False),
                (False, True, True, True), (False, False, True, True), (False, False, False, True), (False, False, False, False))
    for big, cards, examples, keys in variants:
        lines = _lines(tui, width, big=big, cards=cards, examples=examples, keys=keys)
        if len(lines) <= room:
            return lines
    return []


def _click(tui, text):
    """A click puts `text` into the input (nothing is sent: Enter does that)."""
    def handler(mouse_event):
        from prompt_toolkit.mouse_events import MouseEventType
        if mouse_event.event_type != MouseEventType.MOUSE_UP:
            return NotImplemented
        if tui.pending is None and tui.picker is None:
            tui.editor.text = text
            tui.editor.buffer.cursor_position = len(text)
            tui.focus_input()
        return None
    return handler


def fragments(tui):
    lines = _layout(tui)
    result = []
    for number, parts in enumerate(lines):
        if number:
            result.append(('', '\n'))
        result += [tuple(part) for part in parts]
    tui._welcome_rows = len(lines)
    return result


def _lines(tui, width, big, cards, examples, keys):
    colors, mix = _palette(tui)
    text, accent, dim = colors['text'], colors['accent'], colors['dim']
    from .terminal_ui import role_colors
    role = role_colors(getattr(tui.ui, 'shown_theme', tui.ui.theme), text, dim)
    ok, warn, info = role['ok'], role['ask'], role['info']
    card_bg = 'bg:' + mix('background', 'text', 0.05)
    border = card_bg + ' ' + mix('background', 'text', 0.24)
    pill = 'bg:' + mix('background', 'accent', 0.22)
    lines = []

    def line(*parts):
        lines.append(list(parts))

    from . import __version__
    if big and width >= BANNER_WIDTH + 2:
        line(('', ''))
        for number, row in enumerate(BANNER):
            share = 0.62 - 0.62 * number / (len(BANNER) - 1)       # pale at the top, the full accent at the bottom
            color = mix('accent', 'text', share)
            shade = mix('background', 'accent', 0.45)
            parts, run, kind = [], '', None
            for char in row:
                mine = 'letter' if char == '█' else 'shade'
                if mine != kind and run:
                    parts.append((color if kind == 'letter' else shade, run))
                    run = ''
                kind, run = mine, run + char
            if run:
                parts.append((color if kind == 'letter' else shade, run))
            line(*parts)
        line((dim, '[unicore] ' + __version__ + ' · агент для кода в терминале · помнит вас и проект, сам зовёт исполнителей'))
    else:
        line((accent, '▍ [unicore] ' + __version__), (dim, ' · агент для кода в терминале'))
    line(('', ''))

    profile = getattr(getattr(getattr(tui, 'agent', None), 'provider', None), 'profile', None)
    model_rows = [[(dim, 'Модель')]]
    if profile is not None:
        free = 'integrate.api.nvidia.com' in (profile.base_url or '')
        model_rows.append([(f'{text} bold', profile.model.split('/')[-1])])
        model_rows.append([(ok, 'окно ' + str(profile.context_window // 1024) + 'k' + (' · бесплатно' if free else '') + ' · F4')])
    else:
        model_rows += [[(warn, 'не подключена')], [(dim, '/models')]]
    facts = _git_facts(tui)
    project = os.path.basename(tui.project.rstrip('/\\')) or tui.project
    project_rows = [[(dim, 'Проект')], [(f'{text} bold', project + (' · git ' + facts[1] if facts and facts[1] else ''))]]
    summary = getattr(tui, '_diff_summary', None)
    if facts is None:
        project_rows.append([(dim, 'проверяю git…')])
    elif facts[0] is False:
        project_rows.append([(warn, 'не под git: /doctor+ поможет')])
    elif summary:
        project_rows.append([(warn, 'изменено файлов: %d · /diff' % summary[0])])
    else:
        project_rows.append([(ok, 'без изменений с коммита')])
    memory = getattr(getattr(tui, 'terminal', None), 'memory', None)
    memory_rows = [[(dim, 'Память')]]
    if memory is not None:
        user, own, skills = len(memory.snapshot['user']), len(memory.snapshot['project']), len(memory.index)
        memory_rows.append([(f'{text} bold', 'о вас %d · о проекте %d' % (user, own))])
        memory_rows.append([(dim, 'скиллов %d · /memory' % skills)])
    else:
        memory_rows += [[(dim, 'выключена в этом запуске')], [(dim, '')]]
    gap = 2
    if cards and width >= 66:
        each = (width - 2 * gap) // 3
        boxes = [_card(each, rows, border, card_bg) for rows in (model_rows, project_rows, memory_rows)]
        for row in range(len(boxes[0])):
            parts = []
            for index, box in enumerate(boxes):
                if index:
                    parts.append(('', ' ' * gap))
                parts += box[row]
            line(*parts)
    else:
        for rows in (model_rows, project_rows, memory_rows):
            line(*([(dim, rows[0][0][1].ljust(8))] + [part for row in rows[1:] for part in (row + [('', '  ')])]))
    line(('', ''))

    if cards:
        line((dim, 'Начать'))
    previous = last_session(tui) if can_continue(tui) else None
    actions = []
    if previous is not None:
        title, when, count = previous
        title = title if cells(title) <= 54 else title[:53] + '…'
        actions.append(('Enter', 'Продолжить «' + title + '»', when + ' · сообщений: ' + str(count), True))
    actions += [('/new', 'Новая задача с чистого листа', '', False),
                ('/doctor', 'Проверить модель, ключ, связь и git', '', False),
                ('/models', 'Сменить модель: OpenAI, свой сервер, локальная; облако — HOST', '', False)]
    for key, what, note, primary in actions:
        style = pill if primary else ''
        key_style = (accent if primary else info)        # a command: something to type or click
        body = [(style + ' ' + key_style, ' ' + key.ljust(9)), (style, what)]
        if note:
            body.append((style + ' ' + dim, '   ' + note))
        used = sum(cells(t) for _, t in body)
        if used > width:
            body, used = _cut(body, width), width
        if primary:
            body.append((style, ' ' * max(1, min(width, 96) - used)))
        elif key.startswith('/'):
            body = [(part[0], part[1], _click(tui, key)) for part in body]     # a click types the command
        line(*body)
    if examples:
        line(('', ''))
        line((dim, 'Можно просто написать, например:'))
        chips, used = [], 0
        for example in EXAMPLES:
            piece = ' ' + example + ' '
            if used + cells(piece) + 2 > width:
                break
            if chips:
                chips.append(('', '  '))
            chips.append((pill, piece, _click(tui, example.rstrip('…'))))      # a click types the example
            used += cells(piece) + 2
        line(*chips)
    if keys:
        line(('', ''))
        pairs = ('Enter', 'отправить'), ('Shift+Enter', 'строка'), ('/', 'команды'), ('@', 'файл'), ('Esc Esc', 'откат'), ('Ctrl-C', 'стоп'), ('Ctrl-Q', 'выход')
        parts, used = [], 0
        for index, (key, what) in enumerate(pairs):
            piece = (3 if index else 0) + cells(key) + 1 + cells(what)
            if used + piece > width:
                break                                   # whole keys only: the rest are in /help
            if index:
                parts.append((dim, ' · '))
            parts += [(info, key), (dim, ' ' + what)]
            used += piece
        line(*parts)
    return lines


def height(tui):
    if not visible(tui):
        return 0
    return len(_layout(tui))
