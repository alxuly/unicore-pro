"""«Мысли» in the full-screen interface: the button on the top bar, the floating panel, the ticker.

The logic (facts, digests, schedule, storage) is in thoughts.py; this file only draws and routes input.
"""
import time

from .terminal_ui import cells
from .thoughts import GROUPS, interval_label, parse_interval

MONTHS = ('янв', 'фев', 'мар', 'апр', 'мая', 'июн', 'июл', 'авг', 'сен', 'окт', 'ноя', 'дек')
OFF_NOTICE = ('«Мысли» выключены в этом запуске: Office, управляемая копия, --no-thoughts или нет модели. '
              'Сводки пишутся только в обычной полноэкранной сессии.')


def when(stamp, now=None):
    local, today = time.localtime(stamp), time.localtime(now if now is not None else time.time())
    clock = time.strftime('%H:%M', local)
    if local[:3] == today[:3]:
        return clock
    return str(local.tm_mday) + ' ' + MONTHS[local.tm_mon - 1] + ' ' + clock


def digest_lines(digest, now=None):
    """(style, text) lines of one digest for the panel."""
    tag = 'сводка агента' if digest['source'] == 'model' else 'сводка из фактов'
    lines = [('head', '◆ ' + when(digest['t'], now) + '  ·  ' + tag + (' · ' + digest['note'] if digest.get('note') else ''))]
    for key, title in GROUPS:
        items = digest['groups'].get(key) or []
        if items:
            lines.append(('group', '  ' + title))
            lines += [('item', '    • ' + item) for item in items]
    if digest.get('thought'):
        lines.append(('thought', '  ✦ мысль агента (предложение, не факт): ' + digest['thought']))
    return lines


def panel_lines(controller, now=None):
    if controller is None:
        return [('note', OFF_NOTICE)]
    every = interval_label(controller.schedule.interval)
    if not controller.enabled:
        state = 'сводки выключены · /thoughts on — включить'
    elif controller.writing:
        state = 'пишется сводка…'
    else:
        left = controller.next_in()
        state = 'следующая проверка через ' + (interval_label(max(60, round(left / 60) * 60)) if left >= 60 else str(int(left)) + ' с')
    lines = [('note', 'Каждые ' + every + ', только если что-то произошло · ' + state)]
    digests = controller.digests()
    if not digests:
        lines += [('', ''),
                  ('item', 'Здесь появятся короткие сводки о работе агента:'),
                  ('item', '  Сделано — файлы, команды, задачи, что не вышло;'),
                  ('item', '  Узнал — что он запомнил, новые скиллы и правила;'),
                  ('item', '  Предлагаю — его предложения;'),
                  ('item', '  В фоне — что идёт в фоне и в Workflow.'),
                  ('', ''),
                  ('note', 'Первая — через ' + every + ' после начала работы, если за это время что-то произошло. '
                           'Пока агент простаивает, сводки не пишутся и модель не вызывается.'),
                  ('note', 'Кнопка «Сводка сейчас» или /thoughts now — написать сразу.')]
        return lines
    for digest in digests:
        lines.append(('', ''))
        lines += digest_lines(digest, now)
    return lines


class ThoughtsUI:
    """Owned by the full-screen terminal (composition: a few calls from tui.py, everything else here)."""

    def __init__(self, tui, controller):
        self.tui, self.controller = tui, controller
        self.dialog = None
        self.text = None
        self._task = None
        if controller is not None:
            controller.on_change = self._changed

    # ------------------------------------------------------------------ top bar

    def chip(self):
        """Fragments of the button after the model name: ' ◇ Мысли ' and an unread count. Empty when off."""
        if self.controller is None:
            return []
        unread = self.controller.unread()
        handler = self._mouse
        if self.is_open():
            return [('class:topbar', ' ', handler), ('class:topbar.warn', ' ◆ Мысли ', handler)]
        if self.controller.writing:
            return [('class:topbar', '  ', handler), ('class:topbar.live', '◈', handler), ('class:topbar.text', ' Мысли… ', handler)]
        if unread:
            return [('class:topbar', '  ', handler), ('class:topbar.live', '◆', handler), ('class:topbar.text', ' Мысли ', handler),
                    ('class:topbar.warn', ' ' + str(min(unread, 99)) + ' ', handler), ('class:topbar', ' ', handler)]
        return [('class:topbar', '  ', handler), ('class:topbar.live', '◇', handler), ('class:topbar.dim', ' Мысли ', handler)]

    def chip_width(self):
        return sum(cells(fragment[1]) for fragment in self.chip())

    def _mouse(self, mouse_event):
        from prompt_toolkit.mouse_events import MouseEventType
        if mouse_event.event_type == MouseEventType.MOUSE_UP:
            self.toggle()
            return None
        return NotImplemented

    # ------------------------------------------------------------------ panel

    def is_open(self):
        return self.dialog is not None and self.tui.picker is self.dialog

    def toggle(self):
        if self.is_open():
            self.tui.close_theme_picker()
        elif self.tui.pending is None and self.tui.picker is None:
            self.open()

    def open(self):
        if self.controller is None:
            self.tui.notice(OFF_NOTICE)
            return True
        from prompt_toolkit.widgets import TextArea
        from prompt_toolkit.layout.dimension import Dimension
        from .tui import button, dialog
        def height():          # as tall as the digests need, never taller than the screen allows
            rows = self.tui.app.output.get_size().rows if hasattr(self.tui, 'app') else 40
            room = max(4, rows - 12)
            columns = self.tui.app.output.get_size().columns if hasattr(self.tui, 'app') else 100
            inner = max(20, min(96, columns) - 6)
            wanted = sum(1 + cells(line) // inner for line in self.text.text.split('\n')) + 1 if self.text is not None else 6
            return Dimension(min=min(4, room), preferred=min(room, wanted), max=room)
        self.text = TextArea(read_only=True, scrollbar=True, wrap_lines=True, focusable=True, lexer=_PanelLexer(self),
                             height=height)
        self._styles = []
        self.refresh()
        close = button('Закрыть', handler=self.tui.close_theme_picker)
        now = button('Сводка сейчас', handler=self.write_now)
        self.dialog = dialog(title='Мысли · сводки о работе агента', body=self.text, preferred_width=96,
                             buttons=[close, now], with_background=False)
        self.tui.picker_kind = 'thoughts'
        self.tui.picker = self.dialog
        self.tui._picker_floats = self.dialog
        self.controller.mark_seen()
        self.tui.app.layout.focus(self.text)
        self.tui.app.invalidate()
        return True

    def refresh(self):
        if self.text is None:
            return
        lines = panel_lines(self.controller)
        text = '\n'.join(text for _, text in lines)
        if text == self.text.text:
            return
        self._styles = [style for style, _ in lines]
        position = self.text.buffer.cursor_position
        self.text.text = text
        self.text.buffer.cursor_position = min(position, len(text))

    def write_now(self):
        if self.controller is None:
            return
        self.controller.force()
        self.refresh()
        self.tui.app.invalidate()

    def _changed(self, outcome):
        def show():
            if outcome == 'nothing' and self.controller.forced_run:
                self.tui.notice('«Мысли»: с прошлой сводки ничего не произошло — новая не написана, модель не вызывалась.')
            if self.is_open():
                self.controller.mark_seen()
                self.refresh()
            self.tui.app.invalidate()
        self.tui._dispatch(show)

    # ------------------------------------------------------------------ command, ticker

    def command(self, arguments=''):
        argument = ' '.join(str(arguments).split()).lower()
        if self.controller is None:
            self.tui.notice(OFF_NOTICE)
            return True
        if not argument:
            return self.open()
        if argument in ('now', 'сейчас'):
            self.controller.force()
            busy = bool(getattr(getattr(self.tui, 'state', None), 'busy', False))
            self.tui.notice(('Сводка будет написана, как только агент освободится' if busy else 'Пишу сводку')
                            + '; результат — в «Мыслях» (F7 или «◇ Мысли» вверху).')
            return True
        if argument in ('off', 'выкл'):
            self.controller.set_enabled(False)
            self.tui.notice('«Мысли» выключены: сводки не пишутся, модель для них не вызывается. /thoughts on — включить.')
            return True
        if argument in ('on', 'вкл'):
            self.controller.set_enabled(True)
            self.tui.notice('«Мысли» включены: сводка каждые ' + interval_label(self.controller.schedule.interval) + ', если что-то произошло.')
            return True
        if argument.split()[0] in ('every', 'каждые'):
            try:
                seconds = parse_interval(argument.partition(' ')[2])
            except ValueError as exc:
                self.tui.notice(str(exc))
                return True
            self.controller.set_interval(seconds)
            self.tui.notice('Сводка — каждые ' + interval_label(seconds) + ', если что-то произошло.')
            return True
        self.tui.notice('/thoughts · /thoughts now · /thoughts every 15m · /thoughts off · /thoughts on')
        return True

    def busy(self):
        return bool(self.tui.state.busy or self.tui.pending is not None)

    def start(self, loop):
        if self.controller is None:
            return
        import asyncio

        async def ticker():
            while True:
                await asyncio.sleep(1.0)
                try:
                    started = self.controller.tick(self.busy())
                except Exception:  # noqa: BLE001 - digests never break the interface
                    started = False
                if started:
                    self.tui.app.invalidate()
                elif self.is_open():
                    self.refresh()
                    self.tui.app.invalidate()
        self._task = loop.create_task(ticker())

    def turn_started(self, text):
        if self.controller is not None:
            self.controller.turn_started(text)

    def stop(self):
        if self._task is not None:
            self._task.cancel()
        if self.controller is not None:
            try:
                self.controller.close()
            except Exception:  # noqa: BLE001
                pass


class _PanelLexer:
    """Styles panel lines by kind (heading, group, bullet, the agent's own thought)."""

    STYLES = {'head': 'class:header', 'group': 'class:transcript.strong', 'item': '', 'thought': 'class:transcript.note class:thought.italic',
              'note': 'class:hint'}

    def __new__(cls, owner):
        from prompt_toolkit.lexers import Lexer

        class PanelLexer(Lexer):
            def lex_document(self, document):
                lines = document.lines

                def line(number):
                    styles = getattr(owner, '_styles', [])
                    kind = styles[number] if number < len(styles) else ''
                    return [(cls.STYLES.get(kind, ''), lines[number])] if number < len(lines) else []
                return line
        return PanelLexer()
