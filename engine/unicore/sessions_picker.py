"""/sessions as a person expects it (like OpenCode): the conversations by their first message, newest first,
grouped by day; type to filter, ↑/↓ to move, Enter opens at once, Ctrl+N starts a new one, Esc closes.

Only local metadata is read (the session catalog and the first few stored messages); nothing reaches the model.
Opening still goes through the same safety checks as before (navigation_blocker, prepare_navigation).
"""
import datetime
import json
import sqlite3
from pathlib import Path

from .terminal_ui import cells, clean
from .history_replay import MARKER, INTERNAL, _text

TITLE_CELLS = 60
MONTHS = ('янв', 'фев', 'мар', 'апр', 'мая', 'июн', 'июл', 'авг', 'сен', 'окт', 'ноя', 'дек')


def short_title(text, limit=72):
    """A session name from its first message: the first line of prose, not a pasted log, code or JSON."""
    lines = [line.strip() for line in str(text or '').splitlines()]
    fenced, chosen = False, ''
    for line in lines:
        if line.startswith('```'):
            fenced = not fenced
            continue
        if fenced or not line or line[:1] in '{[<' or line.startswith(('$ ', '>>> ', 'Traceback')):
            continue
        chosen = line
        break
    chosen = ' '.join((chosen or ' '.join(str(text or '').split())).split())
    return chosen if len(chosen) <= limit else chosen[:limit - 1].rstrip() + '…'


def titles(state_dir, session_ids):
    """{sid: (title, user_messages)} from the first stored messages; read-only, bounded."""
    result = {}
    path = Path(state_dir) / 'sessions.sqlite3'
    if not session_ids or not path.is_file():
        return result
    db = sqlite3.connect('file:' + str(path) + '?mode=ro', uri=True, timeout=2)
    try:
        for sid in session_ids:
            title, count = '', 0
            for (body,) in db.execute('SELECT substr(body,1,8192) FROM v2_messages WHERE session_id=? ORDER BY seq LIMIT 40', (sid,)):
                try:
                    message = json.loads(body)
                except ValueError:
                    continue
                if not isinstance(message, dict) or message.get('role') != 'user':
                    continue
                text = _text(message.get('content')).strip()
                if MARKER in text:
                    text = text.split(MARKER, 1)[1].strip()
                if not text or text.startswith(INTERNAL):
                    continue
                count += 1
                if not title:
                    title = short_title(text, limit=400)      # the screens shorten it to their width
            result[sid] = (title, count)
    finally:
        db.close()
    return result


def _when(stamp, today):
    try:
        moment = datetime.datetime.fromisoformat(stamp).astimezone()
    except (TypeError, ValueError):
        return '', 'Раньше'
    day = moment.date()
    if day == today:
        return moment.strftime('%H:%M'), 'Сегодня'
    if day == today - datetime.timedelta(days=1):
        return moment.strftime('%H:%M'), 'Вчера'
    if (today - day).days < 7:
        return '%d %s %s' % (day.day, MONTHS[day.month - 1], moment.strftime('%H:%M')), 'На этой неделе'
    return '%d %s %d' % (day.day, MONTHS[day.month - 1], day.year), 'Раньше'


def _fit(text, width):
    text = clean(text)
    if cells(text) <= width:
        return text + ' ' * (width - cells(text))
    out = ''
    for char in text:
        if cells(out + char) > width - 1:
            break
        out += char
    return out + '…' + ' ' * (width - 1 - cells(out))


def entries(rows, names, current, today=None):
    """[(sid or None, kind, text, when)] in display order; kind: head | row | off."""
    today = today or datetime.date.today()
    out, group = [], None
    for row in rows:
        title, count = names.get(row.session_id, ('', 0))
        if count == 0 and row.session_id != current:
            continue                                   # a launch that never got a task
        label = getattr(row, 'label', None)
        name = label or title or ('Новая сессия' if row.session_id == current else 'Без названия')
        when, section = _when(row.updated_at, today)
        if section != group:
            out.append((None, 'head', section, '', False))
            group = section
        kind = 'row' if (row.selection is not None or row.session_id == current) else 'off'
        mark = getattr(row, 'recoverable', False) and row.session_id != current
        out.append((row.session_id, kind, name, when, mark))
    return out


class SessionsPicker:
    def __init__(self, tui, rows, names):
        self.tui = tui
        self.all = entries(rows, names, tui.session_id)
        self.rows = {row.session_id: row for row in rows}
        self.query = ''
        self.index = 0
        self._move_to_selectable(0, 1)
        item = self.selected()
        if item is not None and item[0] == tui.session_id:      # start on the newest *other* conversation
            self.move(1)
            if self.selected() is None or self.selected()[0] == tui.session_id:
                self._move_to_selectable(0, 1)

    def shown(self):
        query = self.query.casefold().strip()
        if not query:
            return self.all
        out, head = [], None
        for item in self.all:
            if item[1] == 'head':
                head = item
                continue
            if query in item[2].casefold() or (item[0] or '').startswith(query):
                if head is not None:
                    out.append(head)
                    head = None
                out.append(item)
        return out

    def _move_to_selectable(self, start, step):
        items = self.shown()
        index = start
        while 0 <= index < len(items):
            if items[index][1] != 'head':
                self.index = index
                return True
            index += step
        return False

    def move(self, step):
        self._move_to_selectable(self.index + step, step)

    def selected(self):
        items = self.shown()
        if 0 <= self.index < len(items) and items[self.index][1] != 'head':
            return items[self.index]
        return None

    def fragments(self):
        items = self.shown()
        if not items:
            return [('class:hint', '  Ничего не найдено.\n' if self.query else '  Прошлых сессий в этом проекте пока нет.\n')]
        inner = min(96, self.tui.app.output.get_size().columns - 4) - 6     # the dialog's inside: rows fill it
        width = max(20, inner - 22)
        out = []
        for number, (sid, kind, text, when, recover) in enumerate(items):
            if kind == 'head':
                out.append(('class:sessions.head', ('\n' if number else '') + ' ' + text + '\n'))
                continue
            current = sid == self.tui.session_id
            mark = '● ' if current else '  '
            style = 'class:sessions.selected' if number == self.index else ('class:sessions.off' if kind == 'off' else 'class:sessions.row')
            right = ('текущая · ' if current else 'разбор · ' if recover else '') + when
            line = ' ' + mark + _fit(text, width) + '  ' + right.rjust(18) + ' '
            out.append((style, line))
            out.append(('', '\n'))
        return out

    def cursor_line(self):
        line = 0
        for number, item in enumerate(self.shown()[:self.index]):
            line += 2 if (item[1] == 'head' and number) else 1
        return line


def open_sessions(tui, result, names):
    """Build and show the picker (on the interface thread)."""
    from prompt_toolkit.layout import HSplit, Window
    from prompt_toolkit.layout.controls import FormattedTextControl
    from prompt_toolkit.layout.dimension import Dimension
    from prompt_toolkit.widgets import TextArea, Label
    from prompt_toolkit.key_binding import KeyBindings
    from prompt_toolkit.data_structures import Point
    from .tui import button, dialog

    rows = list(result.rows) if result is not None else []
    picker = SessionsPicker(tui, rows, names)
    search = TextArea(multiline=False, height=1, prompt=' Поиск: ')
    control = FormattedTextControl(picker.fragments, focusable=False,
                                   get_cursor_position=lambda: Point(0, picker.cursor_line()))
    def listing_height():
        used = sum(1 + (1 if item[1] == 'head' and number else 0) for number, item in enumerate(picker.shown()))
        return Dimension(min=3, preferred=min(18, max(3, used)), max=18)     # a short list, a short window
    listing = Window(control, height=listing_height, wrap_lines=False)

    def changed(_=None):
        picker.query = search.text
        picker.index = 0
        picker._move_to_selectable(0, 1)
        tui.app.invalidate()
    search.buffer.on_text_changed += changed

    def open_selected():
        if tui.picker is not modal or tui.pending is not None:
            return
        item = picker.selected()
        if item is None:
            return
        sid = item[0]
        if sid == tui.session_id:
            tui.close_theme_picker(); tui.notice('Эта сессия уже открыта.'); return
        row = picker.rows.get(sid)
        if row is not None and row.selection is None and getattr(row, 'classification', '') != 'child':
            tui.continue_on_this_model(sid); return
        if row is None or row.selection is None:
            tui.notice('Эту сессию здесь не открыть: она создана в офисе HOST или в другом формате — откройте её из HOST.'); return
        tui.open_session_now(row.selection)

    keys = KeyBindings()
    keys.add('up')(lambda event: (picker.move(-1), tui.app.invalidate()))
    keys.add('down')(lambda event: (picker.move(1), tui.app.invalidate()))
    keys.add('pageup')(lambda event: ([picker.move(-1) for _ in range(8)], tui.app.invalidate()))
    keys.add('pagedown')(lambda event: ([picker.move(1) for _ in range(8)], tui.app.invalidate()))
    keys.add('enter')(lambda event: open_selected())
    keys.add('c-n')(lambda event: tui.preview_new_session())
    search.control.key_bindings = keys

    hint = Label('↑/↓ выбрать · Enter открыть · печатайте для поиска · Ctrl+N новая · Esc закрыть', style='class:hint')
    modal = dialog(title='Сессии · ' + Path(tui.project).name, body=HSplit([search, listing, hint]), preferred_width=96,
                   buttons=[button('Открыть', handler=open_selected), button('Новая', handler=tui.preview_new_session),
                            button('Закрыть', handler=tui.close_theme_picker)], with_background=True)
    tui.sessions_picker = picker
    tui.search_modal = modal
    tui.search_input = search
    tui.picker = modal
    tui._picker_floats = modal      # over the conversation, like the model menu
    tui.app.layout.focus(search)
    tui.app.invalidate()
    return picker
